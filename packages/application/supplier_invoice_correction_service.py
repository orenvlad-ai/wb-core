"""WebCore preview, immutable version and receipt for a pre-dispatch correction."""
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from uuid import uuid4

from openpyxl import Workbook

from packages.application.cny_ledger import _supplier_advances
from packages.application.registry_upload_db_backed_runtime import _nomenclature_item_to_dict, _sku_group_to_dict
from packages.application.supplier_invoice_correction import build_candidate, staged_invoice
from packages.application.supplier_invoice_settlement import amount, commercial_totals
from packages.application.supplier_shipment_invoice_revision import PREFIX, connect, digest, snapshot
from packages.application.supplier_shipment_status import supplier_business_today
from packages.application.warehouse_functional import _counted_cny_operation

VERSIONS = PREFIX + "supplier_invoice_correction_versions"
ALLOCATIONS = PREFIX + "supplier_invoice_credit_allocations"


def _exists(conn, name):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _versions(conn, shipment_id):
    if not _exists(conn, VERSIONS):
        return []
    return [dict(row) for row in conn.execute(
        f"SELECT operation_id,effective_date,created_at,actor,reason,after_json FROM {VERSIONS} "
        "WHERE shipment_id=? ORDER BY rowid DESC", (shipment_id,))]


def _catalog(conn):
    return [_nomenclature_item_to_dict(row) for row in conn.execute(
        f"SELECT * FROM {PREFIX}nomenclature_items WHERE is_active=1 ORDER BY item_id")]


def _guard(conn, before):
    header = before["header"]
    if (header.get("archived_at") or header.get("actual_shipment_date") or header.get("actual_ff_acceptance_date")
            or header.get("historical_status_exception") or header.get("expenses_complete")
            or header.get("order_status") in {"accepted_ff", "in_transit", "archived"}
            or any(before["historical_guards"].values())):
        raise ValueError("Заказ уже отгружен, закрыт или имеет складские движения. Проверьте документы отгрузки и приёмки.")
    if before["document"]["status"] != "active" or before["document"]["document_type"] != "invoice":
        raise ValueError("Заказ не связан с действующим инвойсом")
    count = conn.execute(f"SELECT count(*) FROM {PREFIX}supplier_shipments WHERE invoice_document_id=? AND archived_at IS NULL",
                         (header["invoice_document_id"],)).fetchone()[0]
    if count != 1:
        raise ValueError("Один документ связан с несколькими заказами")


def _paid(before):
    protected = before["protected"]
    documents = {r["document_id"]: r for r in protected["cny_documents"]}
    paid = Decimal(0)
    counted_documents = set()
    for op in protected["cny_ledger_operations"]:
        if op["operation_type"] == "supplier_payment_out":
            if not _counted_cny_operation(op, document=documents.get(op["source_document_id"])):
                raise ValueError("Не подтверждён связанный платёж в CNY")
            counted_documents.add(op["source_document_id"])
            paid += abs(Decimal(str(op["cny_delta"])))
    for doc in documents.values():
        if (doc["source_order_id"] == before["header"]["shipment_id"] and doc["document_type"] == "supplier_cny_payment"
                and doc["status"] == "posted" and doc["document_id"] not in counted_documents):
            linked = [op for op in protected["cny_ledger_operations"] if op["source_document_id"] == doc["document_id"]]
            if not linked or not all(op["operation_type"] == "supplier_advance_out" and _counted_cny_operation(op, document=doc) for op in linked):
                raise ValueError("Проведённый платёж ещё не сверён с регистром CNY")
    cache = before["header"].get("cny_paid_amount")
    if cache is not None and str(cache).strip() and Decimal(str(cache)) != paid:
        raise ValueError("Реестр и регистр оплат расходятся. Дождитесь сверки CNY.")
    return paid


def _check_credit_date(conn, source_key, shipment_id, day):
    # A new target allocation lasts until its next revision. A later change on
    # another order may free an amount which was still consumed on this day.
    if not _exists(conn, VERSIONS):
        return
    rows = conn.execute(f"""WITH editions AS (
        SELECT v.shipment_id,v.effective_date,v.rowid AS seq,
               (SELECT json_extract(c.value,'$.amount_cny') FROM json_each(v.after_json,'$.credits') c
                 WHERE json_extract(c.value,'$.source_key')=?) AS cny,
               (SELECT json_extract(c.value,'$.amount_rub') FROM json_each(v.after_json,'$.credits') c
                 WHERE json_extract(c.value,'$.source_key')=?) AS rub
        FROM {VERSIONS} v WHERE v.shipment_id<>?
    ), changes AS (
        SELECT *,lag(cny) OVER w AS old_cny,lag(rub) OVER w AS old_rub FROM editions
        WINDOW w AS (PARTITION BY shipment_id ORDER BY effective_date,seq)
    ) SELECT 1 FROM changes WHERE effective_date>? AND (cny IS NOT old_cny OR rub IS NOT old_rub) LIMIT 1""",
        (source_key, source_key, shipment_id, day))
    if rows.fetchone():
        raise ValueError("На более позднюю дату есть изменение этого зачёта по другому заказу. Проверьте дату и остаток.")


def _existing_file(runtime, relative, checksum):
    root = runtime.runtime_dir.resolve()
    path = (root / str(relative or "")).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("Исходный файл инвойса недоступен. Восстановите документ до корректировки.")
    content = path.read_bytes()
    if sha256(content).hexdigest() != checksum:
        raise ValueError("Контрольная сумма исходного документа изменилась")
    return content


def _credits(conn, before, claims, source_sha, effective_date):
    header = before["header"]
    result = []
    for item in claims:
        refs = tuple(sorted(set(str(ref).strip().upper() for ref in item.get("source_invoices", []))))
        if not refs or header["invoice_no"].upper() in refs:
            raise ValueError("Укажите исходный инвойс для каждого зачёта")
        owners = []
        for ref in refs:
            orders = conn.execute(f"SELECT shipment_id FROM {PREFIX}supplier_shipments "
                                  "WHERE upper(invoice_no)=? AND archived_at IS NULL AND supplier_name=? "
                                  "AND contract_no=? AND contract_date=?",
                                  (ref, header["supplier_name"], header["contract_no"], header["contract_date"])).fetchall()
            if len(orders) != 1:
                raise ValueError(f"Нет однозначного заказа {ref} по этому поставщику и договору")
            owners.append(orders[0][0])
        money = amount(item["amount_cny"], positive=True)
        if item["kind"] == "supplier_advance":
            if len(owners) != 1:
                raise ValueError("Для аванса требуется ровно один исходный заказ")
            ops = [dict(row) for row in conn.execute(f"SELECT * FROM {PREFIX}cny_ledger_operations WHERE source_order_id=? AND operation_type='supplier_advance_out'", owners)]
            docs = [dict(row) for row in conn.execute(f"SELECT * FROM {PREFIX}cny_documents WHERE source_order_id=?", owners)]
            candidates = [row for row in _supplier_advances(docs, ops) if row["status"] == "unapplied"
                          and row["supplier_name"] == header["supplier_name"] and row["contract_no"] == header["contract_no"]
                          and row["contract_date"] == header["contract_date"]]
            if len(candidates) != 1:
                raise ValueError(f"Для {refs[0]} не найден однозначный подтверждённый аванс")
            source = candidates[0]
            if source["operation_date"] > effective_date:
                raise ValueError("Исходный аванс ещё не существовал на дату зачёта")
            key = "advance/" + source["operation_id"]
            limit = amount(source["amount_cny"])
            rub = amount(source["rub_carrying_value"])
        elif item["kind"] == "compensation":
            if not source_sha:
                raise ValueError("Для компенсации приложите подтверждающий инвойс фабрики")
            key = "claim/" + digest([header["supplier_name"], header["contract_no"], owners])
            limit, rub = money, Decimal(0)
        else:
            raise ValueError("Неизвестный вид зачёта")
        _check_credit_date(conn, key, header["shipment_id"], effective_date)
        own = None
        spent = []
        if _exists(conn, ALLOCATIONS):
            own = conn.execute(f"SELECT amount_cny,amount_rub,source_limit_cny FROM {ALLOCATIONS} WHERE source_key=? AND shipment_id=?",
                               (key, header["shipment_id"])).fetchone()
            spent = list(conn.execute(f"SELECT amount_cny,amount_rub,source_limit_cny FROM {ALLOCATIONS} "
                                      "WHERE source_key=? AND shipment_id<>?", (key, header["shipment_id"])))
        if any(amount(row["source_limit_cny"]) != limit for row in spent):
            raise ValueError("Изменилась подтверждённая сумма источника зачёта")
        available = limit - sum((amount(row["amount_cny"]) for row in spent), Decimal(0))
        if money > available or any(row["source_key"] == key for row in result):
            raise ValueError("Зачёт уже распределён или превышает доступный остаток")
        rub_left = rub - sum((amount(row["amount_rub"]) for row in spent), Decimal(0))
        if rub_left < 0 or available <= 0:
            raise ValueError("Остаток источника зачёта не сходится")
        own_cny, own_rub = (amount(own[0]), amount(own[1])) if own else (Decimal(0), Decimal(0))
        if own and amount(own[2]) != limit:
            raise ValueError("Ранее зачтённая сумма источника изменилась")
        if own_cny > available or own_rub > rub_left or (own_cny == available and own_rub != rub_left):
            raise ValueError("Оценка ранее зачтённого аванса расходится с регистром CNY. Требуется сверка.")
        if money <= own_cny:
            carried = (own_rub * money / own_cny).quantize(Decimal("0.01"), rounding="ROUND_HALF_UP")
        else:
            carried = own_rub + ((rub_left - own_rub) * (money-own_cny) / (available-own_cny)).quantize(
                Decimal("0.01"), rounding="ROUND_HALF_UP")
        result.append({"kind": item["kind"], "source_key": key, "source_invoices": refs,
                       "amount_cny": str(money), "amount_rub": str(carried),
                       "source_limit_cny": str(limit), "evidence_sha": source_sha})
    return result


def _plan(conn, runtime, sid, request, *, upload=None):
    before = snapshot(conn, sid, historical=True)
    _guard(conn, before)
    versions = _versions(conn, sid)
    prior = json.loads(versions[0]["after_json"]) if versions else {}
    header = before["header"]
    original = _existing_file(runtime, header["source_file_path"], header["source_file_sha256"])
    document = before["document"]
    if (document["file_path"], document["file_sha256"]) != (header["source_file_path"], header["source_file_sha256"]):
        _existing_file(runtime, document["file_path"], document["file_sha256"])
    day = date.fromisoformat(request["effective_date"]).isoformat()
    if not max(header["invoice_date"], versions[0]["effective_date"] if versions else "") <= day <= supplier_business_today():
        raise ValueError("Дата корректировки должна быть в пределах действующей версии и сегодняшнего дня")
    reason = str(request.get("reason") or "").strip()
    if not 1 <= len(reason) <= 1000:
        raise ValueError("Укажите основание корректировки (до 1000 знаков)")
    original_footer = {}
    if not versions:
        from packages.application.supplier_invoice_parser import parse_supplier_invoice_xlsx
        original_footer = parse_supplier_invoice_xlsx(original, filename=header["source_filename"], for_correction=True).get("factory_settlement") or {}
    if original_footer.get("error"):
        raise ValueError(original_footer["error"])
    catalog = _catalog(conn)
    if upload:
        file, parsed, footer = upload
        if "lines" in request:
            raise ValueError("Для изменения данных подписанного файла выберите ручной способ")
        rows = parsed["lines"]
        if not footer and (prior.get("credits") or amount(prior.get("settlement", {}).get("freight_cny", 0)) or not versions):
            if (prior.get("credits") or original_footer.get("credits") or original_footer.get("error")
                    or amount(prior.get("settlement", {}).get("freight_cny", 0)) or amount(original_footer.get("freight_cny", 0))):
                raise ValueError("В новом файле не распознан блок ранее согласованных зачётов. Сверьте оригинал или используйте ручную корректировку с сохранением зачётов.")
        claims = footer.get("credits", [])
        freight = footer.get("freight_cny", "0")
        gross = parsed["summary"]["declared_invoice_total"]
        net = footer.get("net_before_payments_cny")
        source_sha = file["source_file_sha256"]
        source = {"filename": file["source_filename"], "path": file["source_file_path"], "sha256": source_sha,
                  "mode": "upload"}
    else:
        supplied = request["lines"]
        if not isinstance(supplied, list) or any(not isinstance(r, dict) for r in supplied):
            raise ValueError("Неверный список строк")
        allowed = {"line_type", "barcode", "model_raw", "qty", "unit_price"}
        if any(set(r) - allowed for r in supplied):
            raise ValueError("Ручная форма содержит неподдерживаемые поля")
        rows = supplied
        claims = prior.get("credits", [])
        if not versions:
            claims = original_footer.get("credits", [])
            freight = original_footer.get("freight_cny", "0")
        else:
            freight = prior["settlement"]["freight_cny"]
        source_sha = prior.get("factory_evidence_sha") or header["source_file_sha256"]
        gross = net = None
        source = {"mode": "manual", "factory_evidence_sha": source_sha}
    credits = _credits(conn, before, claims, source_sha, day)
    prior_credits = {row["source_key"]: row for row in prior.get("credits", [])}
    for credit in credits:
        previous = prior_credits.get(credit["source_key"], {})
        credit["effective_date"] = (previous.get("effective_date") or prior.get("effective_date")
                                    if previous.get("amount_cny") == credit["amount_cny"] else day)
    groups = [_sku_group_to_dict(row) for row in conn.execute(f"SELECT * FROM {PREFIX}sku_groups")]
    from packages.application.supplier_shipments import DEFAULT_SKU_GROUPS
    existing_groups = {row["group_key"] for row in groups}
    groups.extend({**group, "is_active": True} for group in DEFAULT_SKU_GROUPS if group["group_key"] not in existing_groups)
    candidate = build_candidate(sku_groups=groups, shipment=before, proposed=rows, catalog=catalog, credits=credits, freight=freight,
                                paid=_paid(before), declared_gross=gross, declared_net=net)
    old_settlement = prior.get("settlement", {})
    candidate["previous_settlement"] = commercial_totals(goods=header["invoice_amount_total"], quantity=header["product_qty_total"],
        freight=old_settlement.get("freight_cny", original_footer.get("freight_cny", 0)),
        credits=prior.get("credits", original_footer.get("credits", [])), paid=_paid(before))
    candidate["previous_product_qty"] = header["product_qty_total"]
    candidate.update({"reason": reason, "effective_date": day, "credits": credits,
                      "source": source, "factory_evidence_sha": source_sha})
    if not candidate["changes"] and prior and prior["settlement"] == candidate["settlement"] and source == prior["source"]:
        raise ValueError("В инвойсе нет изменений")
    return before, candidate


def _view(candidate):
    return {key: candidate[key] for key in ("changes", "settlement", "previous_settlement", "previous_product_qty",
                                            "product_qty_total", "credits", "effective_date", "reason") if key in candidate}


def correction_model(runtime, sid):
    with closing(connect(runtime.db_path)) as conn:
        conn.execute("BEGIN")
        before = snapshot(conn, sid, historical=True)
        guard_error = ""
        try:
            _guard(conn, before)
        except ValueError as exc:
            guard_error = str(exc)
        versions = _versions(conn, sid)
        return {"guard_error": guard_error, "catalog": [{"barcode": r["barcode"], "name": r["nomenclature_name"], "nm_id": r["nm_id"],
                             "price": r["purchase_price_yuan"]} for r in _catalog(conn) if r["barcode"] and not guard_error],
                "lines": sorted(before["lines"], key=lambda r: r["sort_order"]),
                "business_today": supplier_business_today(),
                "versions": [{k: v[k] for k in ("operation_id", "effective_date", "actor","reason","created_at")} for v in versions]}


def version_file(runtime, sid, token, edition):
    if edition not in {"before", "after"}:
        raise ValueError("Неизвестная версия файла")
    with closing(connect(runtime.db_path)) as conn:
        if not _exists(conn, VERSIONS):
            raise ValueError("Версия не найдена")
        row = conn.execute(f"SELECT before_json,after_json FROM {VERSIONS} WHERE operation_id=? AND shipment_id=?", (token, sid)).fetchone()
        if not row:
            raise ValueError("Версия не найдена")
        if edition == "before":
            header = json.loads(row["before_json"])["header"]
            evidence = {"path": header["source_file_path"], "sha256": header["source_file_sha256"], "filename": header["source_filename"]}
        else:
            evidence = json.loads(row["after_json"])["active_file"]
    return _existing_file(runtime, evidence["path"], evidence["sha256"]), Path(evidence["filename"]).name


def preview(runtime, sid, request, actor):
    with closing(connect(runtime.db_path)) as conn:
        conn.execute("BEGIN")
        header = conn.execute(f"SELECT * FROM {PREFIX}supplier_shipments WHERE shipment_id=?", (sid,)).fetchone()
        if not header:
            raise ValueError("Заказ не найден")
        upload = staged_invoice(runtime, conn, request["upload_id"], dict(header)) if request.get("upload_id") else None
        before, candidate = _plan(conn, runtime, sid, request, upload=upload)
    token = uuid4().hex
    now = datetime.now(timezone.utc)
    runtime.save_supplier_confirmation_preview(token=token, confirmation_type="operator_invoice_revision",
        supplier_order_id=sid, subject_id=actor, target_revision=digest(before), source_sha256=digest(candidate),
        payload={"request": request}, created_at=now.isoformat().replace("+00:00", "Z"), expires_at=(now+timedelta(hours=2)).isoformat().replace("+00:00", "Z"))
    return {"preview_id": token, **_view(candidate)}


def _manual_file(before, candidate):
    book = Workbook()
    sheet = book.active
    sheet.title = "Корректировка"
    header = before["header"]
    for label, value in (("Invoice No.", header["invoice_no"]), ("Invoice Date", header["invoice_date"]),
                         ("Contract No.", header["contract_no"]), ("Contract Date", header["contract_date"]),
                         ("Дата корректировки", candidate["effective_date"]), ("Основание", candidate["reason"])):
        sheet.append([label, value])
    sheet.append(["NO.", "MODELS", "NAME & SPECIFICATION", "Barcode", "QTY", "U.PRICE (RMB)", "AMOUNT (RMB)"])
    for index, row in enumerate(candidate["lines"], start=1):
        sheet.append([index, row["model_raw"], row["product_type"], row["barcode"],
                      row["qty"], row["unit_price"], row["amount"]])
    sheet.append(["合计", None, None, None, None, None, candidate["invoice_amount_total"]])
    summary = book.create_sheet("Взаиморасчёты")
    for label, key in (("Товар с упаковкой", "goods_cny"), ("Компенсация", "compensation_cny"),
                       ("Закупочная стоимость", "purchase_cny"), ("Перенесённый аванс", "supplier_advance_cny"),
                       ("Оплачено по заказу", "paid_cny"), ("Остаток к оплате", "balance_cny")):
        summary.append([label, float(candidate["settlement"][key])])
    for worksheet in book:
        for row in worksheet:
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
    content = BytesIO()
    book.save(content)
    return content.getvalue()


def _ensure_versions(conn):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {VERSIONS}(
        operation_id TEXT PRIMARY KEY,shipment_id TEXT NOT NULL,created_at TEXT NOT NULL,
        effective_date TEXT NOT NULL,actor TEXT NOT NULL,reason TEXT NOT NULL,
        before_json TEXT NOT NULL,after_json TEXT NOT NULL,preparation_revision INTEGER)""")
    conn.execute(f"CREATE INDEX IF NOT EXISTS supplier_invoice_correction_order ON {VERSIONS}(shipment_id,effective_date)")
    for event in ("UPDATE", "DELETE"):
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS supplier_invoice_version_no_{event.lower()} "
                     f"BEFORE {event} ON {VERSIONS} BEGIN SELECT RAISE(ABORT,'immutable invoice correction'); END")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {ALLOCATIONS}(
        source_key TEXT NOT NULL,shipment_id TEXT NOT NULL,operation_id TEXT NOT NULL,
        source_limit_cny TEXT NOT NULL,amount_cny TEXT NOT NULL,amount_rub TEXT NOT NULL,
        PRIMARY KEY(source_key,shipment_id))""")

    # Financial exclusions can commit before their deferred CNY preparation.
    # Guard the source transaction itself, including native physical deletion.
    linked = f"""EXISTS(SELECT 1 FROM {ALLOCATIONS} a
        JOIN {PREFIX}cny_ledger_operations op ON a.source_key='advance/'||op.operation_id
        JOIN {PREFIX}cny_documents doc ON doc.document_id=op.source_document_id
        WHERE doc.linked_financial_document_id=OLD.document_id)"""
    for event, suffix in (("DELETE", "delete"), ("UPDATE", "update")):
        changed = "" if event == "DELETE" else """ AND (
            NEW.parse_status IS NOT OLD.parse_status OR NEW.file_sha256 IS NOT OLD.file_sha256
            OR NEW.supplier_order_id IS NOT OLD.supplier_order_id OR NEW.total_amount_rub IS NOT OLD.total_amount_rub
            OR NEW.document_date IS NOT OLD.document_date OR NEW.total_amount IS NOT OLD.total_amount)"""
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS supplier_used_advance_financial_{suffix}
            BEFORE {event} ON {PREFIX}supplier_financial_documents WHEN {linked}{changed}
            BEGIN SELECT RAISE(ABORT,'Сначала освободите зачтённый аванс'); END""")


def _encoded(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _post_lines(conn, sid, candidate, catalog, now, actor):
    from packages.application.supplier_shipments import _apply_price_conformity_checks
    rows = _apply_price_conformity_checks(candidate["lines"], catalog, checked_at=now, mode="manual_recheck", actor=actor,
                                          default_currency="RMB")
    line_table = PREFIX + "supplier_shipment_lines"
    fields = {col["name"] for col in conn.execute(f"PRAGMA table_info({line_table})")}
    conn.execute(f"DELETE FROM {line_table} WHERE shipment_id=?", (sid,))
    for row in rows:
        raw = dict(row.get("raw") or {})
        if "purchase_weight_numerator" in row:
            raw["correction_purchase_weight"] = row["purchase_weight_numerator"]
        stored = {k: v for k, v in row.items() if k in fields}
        stored.update(shipment_id=sid, manual_override=0, raw_json=_encoded(raw),
                      price_conformity_context_json=_encoded(row.get("price_conformity_context") or {}))
        columns = tuple(stored)
        conn.execute(f"INSERT INTO {line_table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                     tuple(stored[k] for k in columns))


def _save_evidence(runtime, sid, token, before, candidate, upload):
    import os
    from tempfile import NamedTemporaryFile
    root = runtime.runtime_dir.resolve()
    # Both document download routes reference the same retained immutable bytes.
    if upload:
        file = upload[0]
        material = (root / file["source_file_path"]).read_bytes()
        if sha256(material).hexdigest() != file["source_file_sha256"]:
            raise ValueError("Изменился исходный XLSX")
        filename = Path(file["source_filename"]).name
    else:
        material = _manual_file(before, candidate)
        filename = "WebCore-" + token[:12] + ".xlsx"
    sha = sha256(material).hexdigest()
    target = root / "supplier_invoices" / "files" / sid / "revisions" / sha / filename
    if not target.resolve().is_relative_to(root):
        raise ValueError("Некорректный путь к инвойсу")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if sha256(target.read_bytes()).hexdigest() != sha:
            raise ValueError("Конфликт сохранённого файла инвойса")
    else:
        with NamedTemporaryFile(dir=target.parent, delete=False) as handle:
            tmp = Path(handle.name)
            try:
                handle.write(material)
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
        descriptor = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return {"filename": filename, "path": str(target.relative_to(root)), "sha256": sha}


def _receipt(conn, sid, token):
    from packages.application.supplier_preparation_intents import TABLE
    if not _exists(conn, VERSIONS):
        return None
    row = conn.execute(f"SELECT * FROM {VERSIONS} WHERE shipment_id=? AND operation_id=?", (sid, token)).fetchone()
    if row is None:
        return None
    state = "pending"
    if _exists(conn, TABLE):
        intent = conn.execute(f"SELECT * FROM {TABLE} WHERE shipment_id=?", (sid,)).fetchone()
        if intent and intent["revision"] == row["preparation_revision"]:
            state = intent["status"]
            if state == "delivered" and intent["queue_id"]:
                queue = conn.execute(f"SELECT status FROM {PREFIX}warehouse_targeted_recalc_queue WHERE queue_id=?",
                                     (intent["queue_id"],)).fetchone()
                state = queue[0] if queue else "pending"
        elif intent:
            state = "superseded"
    from packages.application import operator_supplier_shipments as receipts
    if _exists(conn, receipts.TABLE):
        record = conn.execute(f"SELECT * FROM {receipts.TABLE} WHERE shipment_id=? AND request_id=? AND action='invoice_correction'",
                              (sid, token)).fetchone()
        if record:
            receipt = receipts.public(conn, dict(record))
            if receipt["processing"].get("complete"):
                state = "completed"
            elif state == "complete":
                state = "awaiting_publication"
            elif receipt["state"] == "needs_attention" and state != "superseded":
                state = "needs_attention"
    if state == "complete":
        state = "awaiting_publication"
    return {"operation_id": token, "source_saved": True, "recalculation": state, "actor": row["actor"],
            **_view(json.loads(row["after_json"]))}


def status(runtime, sid, token):
    with closing(connect(runtime.db_path)) as conn:
        conn.execute("BEGIN")
        return _receipt(conn, sid, token) or {"operation_id": token, "source_saved": False}


def confirm(runtime, sid, token, actor, *, display_actor=None):
    from packages.application.supplier_preparation_intents import TABLE, begin_source_change, finish_source_change
    from packages.application.supplier_shipment_invoice_revision import update
    from packages.application.warehouse_functional_lock import warehouse_functional_write_lock
    from packages.application.storage_registry import StoreRegistry

    existing = status(runtime, sid, token)
    if existing["source_saved"]:
        return existing
    draft = runtime.load_supplier_confirmation_preview(token)
    now = datetime.now(timezone.utc)
    if (not draft or draft["confirmation_type"] != "operator_invoice_revision" or draft["supplier_order_id"] != sid
            or draft["subject_id"] != actor or datetime.fromisoformat(draft["expires_at"]) <= now):
        raise ValueError("Предпросмотр устарел или принадлежит другому пользователю")
    request = draft["payload"]["request"]
    with warehouse_functional_write_lock(runtime.runtime_dir, timeout_seconds=30):
        with closing(connect(runtime.db_path, readonly=False)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = _receipt(conn, sid, token)
            if previous:
                return previous
            if StoreRegistry(runtime.runtime_dir).resolve("operational") != runtime.db_path:
                raise ValueError("Поколение базы изменилось")
            header = conn.execute(f"SELECT * FROM {PREFIX}supplier_shipments WHERE shipment_id=?", (sid,)).fetchone()
            upload = staged_invoice(runtime, conn, request["upload_id"], dict(header)) if request.get("upload_id") else None
            before, candidate = _plan(conn, runtime, sid, request, upload=upload)
            if digest(before) != draft["target_revision"] or digest(candidate) != draft["source_sha256"]:
                raise ValueError("С момента просмотра изменились заказ, справочник, зачёт или платёж. Сравните ещё раз.")
            _ensure_versions(conn)
            from packages.application import operator_supplier_shipments as receipts
            operator = {"request_id": token, "action": "invoice_correction", "shipment_id": sid,
                        "payload_digest": digest(candidate), "request_scope": actor, "actor": display_actor or actor,
                        "expected_source": receipts.digest(receipts.capture(conn, sid))}
            receipts.before_write(conn, sid, operator)
            supplier_before = begin_source_change(conn, [sid])
            next_revision = int(operator["before_intent"].get("revision", 0)) + 1
            source = _save_evidence(runtime, sid, token, before, candidate, upload)
            stamp = now.isoformat().replace("+00:00", "Z")
            _post_lines(conn, sid, candidate, _catalog(conn), stamp, display_actor or actor)
            totals = {key: candidate[key] for key in ("product_qty_total", "product_amount_total", "extras_amount_total",
                                                      "invoice_amount_total", "declared_invoice_total")}
            update(conn, PREFIX + "supplier_shipments", "shipment_id", sid,
                   {**totals, "updated_at": stamp, "expenses_complete": 0, "match_status": "all_matched",
                    "source_filename": source["filename"], "source_file_path": source["path"], "source_file_sha256": source["sha256"]})
            metadata = json.loads(before["document"]["parsed_metadata_json"] or "{}")
            metadata.update(totals)
            update(conn, PREFIX+"trade_documents", "document_id", header["invoice_document_id"],
                   {"amount_total": totals["invoice_amount_total"], "updated_at": stamp, "file_original_name": source["filename"],
                    "file_path": source["path"], "file_sha256": source["sha256"], "parsed_metadata_json": _encoded(metadata)})
            candidate["active_file"] = source
            conn.execute(f"INSERT INTO {VERSIONS} VALUES (?,?,?,?,?,?,?,?,?)", (token, sid, stamp, candidate["effective_date"],
                         display_actor or actor, candidate["reason"], _encoded(before), _encoded(candidate), next_revision))
            conn.execute(f"DELETE FROM {ALLOCATIONS} WHERE shipment_id=?", (sid,))
            for credit in candidate["credits"]:
                conn.execute(f"INSERT INTO {ALLOCATIONS} VALUES (?,?,?,?,?,?)", (credit["source_key"], sid, token,
                             credit["source_limit_cny"], credit["amount_cny"], credit["amount_rub"]))
            finish_source_change(conn, supplier_before)
            intent = conn.execute(f"SELECT revision FROM {TABLE} WHERE shipment_id=?", (sid,)).fetchone()
            if not intent or intent[0] != next_revision:
                raise ValueError("Не записана очередь пересчёта корректировки")
            receipts.record_saved(conn, sid, operator)
    return status(runtime, sid, token)
