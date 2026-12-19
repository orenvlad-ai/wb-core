"""Check each service on each payment before a China receipt. Never write the cash journal."""
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
import hashlib
from pathlib import Path
import re

from packages.application.supplier_financial_documents import (
    _extract_statement_operation_number, _statement_amount_in_purpose, _statement_fee_category,
)
from packages.application.supplier_payment_parts import FEE, PAYMENT, obj


TRANSFER = "bank_transfer_fee"
CONTROL = "currency_control_fee"
VAT = "currency_control_vat"
SERVICES = {TRANSFER: "Комиссия за перевод", CONTROL: "Валютный контроль"}
VOUCHER = re.compile(r"^\s*(\d{2}\.\d{2}\.\d{4})\s+(\d+)\s+(\d{2})\b")


def _single(*values):
    candidates = {str(v).strip() for v in values if v is not None and str(v).strip()}
    if len(candidates) > 1:
        raise ValueError("В строке выписки расходятся реквизиты операции или перевода.")
    return next(iter(candidates), "")


def _amount(value):
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0:
            raise ValueError
        return number
    except (ArithmeticError, ValueError):
        raise ValueError("Не подтверждена сумма банковской операции.") from None


def _read_pdf(document, runtime_dir):
    """Read only the verified, server-owned attachment. Never accept an operator path."""
    from packages.application.supplier_financial_documents import extract_pdf_text_layer, _parse_vtb_bank_fee_statement

    if runtime_dir is None:
        return []
    root = Path(runtime_dir).resolve()
    digest = str(document.get("file_sha256") or "").lower().removeprefix("sha256:")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        return []
    path = (root / str(document.get("stored_file_path") or "")).resolve()
    shared = root / "supplier_financial_sources" / "sha256" / digest[:2] / digest / "source.pdf"
    if not path.is_relative_to(root / "supplier_financial_documents" / "files") and path != shared:
        return []
    if not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
        return []
    content = path.read_bytes()
    if not content.startswith(b"%PDF-") or hashlib.sha256(content).hexdigest() != digest:
        return []
    text, _, _ = extract_pdf_text_layer(content, filename="statement.pdf")
    return _parse_vtb_bank_fee_statement(text)[0]["fee_rows"]


def _operation_code(row, raw, purpose, document, cache, runtime_dir):
    day = row.get("operation_date")
    number = row.get("bank_document_number")

    def read(item, text):
        code = str(item.get("operation_code") or "").strip()
        match = VOUCHER.match(text)
        if match:
            stamp, doc_no, source_code = match.groups()
            if (day and datetime.strptime(stamp, "%d.%m.%Y").date().isoformat() != day
                    or number and str(number) != doc_no):
                raise ValueError("Дата или номер списания расходится с исходной строкой выписки.")
            code = _single(code.zfill(2) if code else "", source_code)
        return code.zfill(2) if code else ""

    code = _single(read(row, purpose), read(raw, ""))
    if not code:
        def match(items):
            return _single(*(read(item, item.get("payment_purpose", "")) for item in items
                             if (item.get("operation_date") == day and day
                                 and item.get("bank_document_number") == number and number
                                 and item.get("currency") == row.get("currency")
                                 and _amount(item.get("amount")) == _amount(row.get("bank_amount", row.get("amount")))
                                 and item.get("fee_category") == row.get("fee_category"))))

        normalized = obj(document, "normalized_parse")
        code = match([*(normalized.get("fee_rows") or []),
                      *((normalized.get("statement_import") or {}).get("matched_fee_rows") or [])])
        if not code:
            key = document["document_id"]
            if key not in cache:
                try:
                    cache[key] = _read_pdf(document, runtime_dir)
                except (ValueError, OSError, KeyError, RuntimeError):
                    cache[key] = []
            code = match(cache[key])
    if not re.fullmatch(r"\d{2}", code):
        raise ValueError("Не распознан код операции. Откройте выписку и уточните реквизиты.")
    return code


def _service(charge, row, purpose):
    category = _single(charge.get("category"), row.get("fee_category"))
    parsed = _statement_fee_category(purpose)
    # Older CNY rows classify 'НДС от операции Комиссия за ВК' as the service itself.
    if category == CONTROL and re.search(r"ндс\s+(?:от операции|за вк)", purpose, re.I):
        return VAT
    if category not in (TRANSFER, CONTROL, VAT) or parsed in (TRANSFER, CONTROL, VAT) and parsed != category:
        raise ValueError("Не подтверждён вид комиссии. Сверьте назначение и категорию в выписке.")
    return category


def _operation(charge, *, statement, assignments, payments, fee_docs, operations, cache, runtime_dir):
    raw = obj(charge, "raw")
    row = raw.get("row") or raw
    purpose = str(row.get("payment_purpose") or charge.get("description") or "")
    semantic = _single(row.get("semantic_operation_id"), raw.get("semantic_operation_id"))
    assignment = assignments.get(semantic, {})
    assigned_raw = obj(assignment, "raw")
    assigned = assigned_raw.get("row") or assigned_raw
    _single(row.get("bank_document_number"), assigned.get("bank_document_number"))
    _single(row.get("operation_date"), assigned.get("operation_date"))
    _single(row.get("fee_category"), assigned.get("fee_category"))
    account = _single(*(r.get("account_number") for r in (row, raw, assigned, assigned_raw)))
    account_currency = _single(*(r.get("account_currency") for r in (row, raw, assigned, assigned_raw)))
    _single(semantic, assigned_raw.get("semantic_operation_id"), assigned.get("semantic_operation_id"))
    if assignment and assignment["supplier_order_id"] != charge["supplier_order_id"]:
        raise ValueError("Одно списание связано с разными выписками или поставками.")
    anchor = _single(raw.get("matched_anchor_document_id"), row.get("matched_anchor_document_id"),
                     assigned.get("matched_anchor_document_id"), assigned_raw.get("matched_anchor_document_id"))
    candidates = [doc for doc in payments.values() if anchor and anchor in {
        doc["document_id"], doc.get("linked_financial_document_id")}]
    if len(candidates) != 1:
        raise ValueError("Нет однозначной привязки к переводу.")
    payment = candidates[0]
    number = _single(payment.get("document_number"), row.get("matched_anchor_operation_number"),
                     row.get("operation_number"), raw.get("matched_anchor_operation_number"),
                     _extract_statement_operation_number(purpose))
    amount = _amount(charge.get("amount"))
    currency = _single(charge.get("currency"), row.get("currency"), assigned.get("currency"))
    if currency == "RUB":
        purpose_amount = _statement_amount_in_purpose(purpose)
        if purpose_amount is not None and purpose_amount != _amount(payment.get("bank_amount_cny", payment["cny_amount"])):
            raise ValueError("Сумма в назначении комиссии расходится с суммой валютного перевода.")
    if (not amount and not charge.get("invoice_zero_fee_rub")
            or charge.get("supplier_order_id") != statement["supplier_order_id"]
            or charge.get("status") not in {"parsed", "confirmed"}
            or statement.get("parse_status") not in {"parsed", "confirmed"}
            or any(v not in (None, "", "strong", "probable") for v in (
                raw.get("match_confidence"), row.get("confidence"), assigned.get("confidence"),
                assigned.get("match_confidence")))
            or any(_amount(v) != amount for v in (row.get("amount"), assigned.get("amount"))
                   if v not in (None, ""))
            or any(_amount(v) != _amount(payment.get("bank_amount_cny", payment["cny_amount"]))
                   for evidence in (row, assigned, raw, assigned_raw)
                   for v in (evidence.get("matched_anchor_amount_cny"), evidence.get("amount_in_purpose_cny"))
                   if v not in (None, ""))
            or row.get("ambiguous_anchors") or assigned.get("ambiguous_anchors")):
        raise ValueError(f"Проверьте сумму, валюту и привязку списания к переводу №{number}.")
    if currency == "CNY":
        key = raw.get("cny_ledger_natural_key")
        matches = [doc for doc in fee_docs if key and doc["natural_key"] == key]
        if len(matches) != 1:
            raise ValueError("Не найдена единственная рублёвая оценка комиссии в юанях.")
        fee_doc = matches[0]
        op = operations.get(fee_doc["document_id"])
        if (not op or op["operation_type"] != "transfer_fee"
                or _amount(fee_doc["cny_amount"]) != amount
                or -Decimal(str(op["cny_delta"])) != amount
                or obj(fee_doc, "parsed_payload").get("matched_anchor_document_id") not in (None, "", anchor)):
            raise ValueError("Комиссия в юанях расходится с валютным журналом.")
        rub = _amount(-Decimal(str(op["rub_value_delta"])))
        component = "cny_operation:" + op["operation_id"]
    elif currency == "RUB" and _amount(charge.get("amount_rub")) == amount:
        component = "expense_line:" + charge["line_id"]
        rub = amount
    else:
        raise ValueError("Валюта или рублёвая сумма комиссии не подтверждена.")
    kind = _service(charge, row, purpose)
    code = _operation_code(row, raw, purpose, statement, cache, runtime_dir)
    _single(code, *(str(r["operation_code"]).strip().zfill(2) for r in (assigned, assigned_raw) if r.get("operation_code")))
    bank_number = str(row.get("bank_document_number") or "").strip()
    day = str(row.get("operation_date") or "")
    if not bank_number or not day or date.fromisoformat(day).isoformat() != day:
        raise ValueError("Не хватает реквизитов для проверки повтора банковской операции.")
    # No file hash, row index, upload period or parser-generated identifier in the
    # physical key. The same voucher can span several dates and amounts.
    key = (day, bank_number, currency, _amount(row.get("bank_amount", amount)))
    return dict(key=key, semantic=semantic, day=day, bank_number=bank_number, kind=kind, code=code,
                account=account, account_currency=account_currency,
                payment_id=payment["document_id"], amount=amount, currency=currency, rub=rub,
                component=component, document_id=statement["document_id"], line_id=charge["line_id"],
                vat_included=raw.get("vat_semantics", row.get("vat_semantics")) == "vat_included")


def _entry(operation):
    amount = operation["rub"]
    label = (f"Списание №{operation['bank_number']} от {operation['day']}"
             if operation["bank_number"] else "Списание")
    if operation["kind"] == VAT:
        label += " · НДС"
    if operation["currency"] == "CNY":
        label += f" · {operation['amount']} CNY"
    return dict(id=operation["line_id"], document_id=operation["document_id"],
                label=label + " · код " + operation["code"], amount_rub=str(amount))


def _case(title, *, action, label, entries, found, required=True):
    key = entries[0]["id"] if action == "exclude" else title
    identity = hashlib.sha256((action + "|" + key).encode()).hexdigest()[:24]
    return dict(id="bank-" + identity, key="bank", title=title, required=required,
                expected="Одно списание 02 или минимум две уникальные части 16.",
                found=found, entries=entries, actions=[dict(value=action, label=label)])


def _evaluate(title, rows, issues, cases, messages):
    fees = [r for r in rows if r["kind"] != VAT]
    if not fees:
        if rows:
            issues.append(title + " — найден только НДС, самой комиссии нет.")
            return
        cases.append(_case(title, action="no_charge", label="Банк не взимал комиссию",
                           entries=[], found="Списаний нет. Если выписка ещё ожидается, приёмку отложите."))
        messages.append(title + " — списаний нет.")
        return
    if len(fees) < len(rows) and any(r["vat_included"] for r in fees):
        issues.append(title + " — НДС уже включён, проверьте отдельное списание налога.")
        return
    codes = {row["code"] for row in fees}
    total = sum(r["rub"] for r in rows)
    found = f"Код {', '.join(sorted(codes))}, списаний {len(fees)}, всего {total:.2f} ₽."
    messages.append(title + " — " + found)
    entries = [_entry(r) for r in rows]
    if codes == {"16"} and len(fees) < 2:
        issues.append(title + " — нужна вторая уникальная часть комиссии 16.")
        return
    if not ((codes == {"02"} and len(fees) == 1 or codes == {"16"} and len(fees) >= 2)
            and len(fees) == len(rows)):
        cases.append(_case(title, action="accept", label="Подтвердить нестандартный комплект",
                           found=found, entries=entries))
    for entry in entries:
        cases.append(_case(title, action="exclude", label="Исключить это списание из стоимости поставки",
                           required=False, found=entry["label"], entries=[entry]))


def originals(conn, operands):
    """Recover original amounts before invoice_sources applies largest-remainder rounding."""
    import json

    statements = {d["document_id"] for d in operands["financial_documents"]
                  if d["document_type"] == "bank_fee_statement" and d["parse_status"] != "excluded"}
    selected = {r["line_id"] for r in operands["financial_expense_lines"] if r["financial_document_id"] in statements}
    if not selected:
        return {}, {}, []
    charges, assignments = {}, {}
    # The same statement may span many orders. Only a repeated bank transaction
    # (not the PDF digest or the date alone) links two independent invoice cards.
    native = [dict(r) for r in conn.execute("""
        SELECT l.* FROM sheet_vitrina_v1_supplier_financial_expense_lines l
        JOIN sheet_vitrina_v1_supplier_financial_documents d ON d.document_id=l.financial_document_id
        WHERE d.document_type='bank_fee_statement' AND d.parse_status!='excluded' AND l.status!='excluded'
        ORDER BY l.line_id""")]
    ids, keys, related = set(), set(), []
    for line in native:
        try:
            raw = json.loads(line["raw_json"] or "{}")
            row = raw.get("row") or raw
            semantic = raw.get("semantic_operation_id") or row.get("semantic_operation_id")
            day, number = row.get("operation_date"), str(row.get("bank_document_number") or "").strip()
            key = (day, number, line["currency"], _amount(line["amount"])) if day and number else None
            if line["line_id"] in selected:
                charges[line["line_id"]] = line
                if semantic:
                    ids.add(semantic)
                if key:
                    keys.add(key)
            else:
                related.append((semantic, key, line["line_id"]))
        except (KeyError, ValueError, TypeError, AttributeError):
            # An unusable original of this shipment is caught by _verify_original.
            continue
    if ids:
        marks = ",".join("?" for _ in ids)
        assignments = {r["semantic_operation_id"]: dict(r) for r in conn.execute(f"""
            SELECT * FROM sheet_vitrina_v1_supplier_bank_operation_assignments
            WHERE semantic_operation_id IN ({marks}) ORDER BY semantic_operation_id""", sorted(ids))}
    return charges, assignments, [identity for semantic, key, identity in related if semantic in ids or key in keys]


def _verify_original(charge, statement, operation, sources, payment):
    original, assignments, _ = sources
    line = original[charge["line_id"]]
    source = obj(line, "raw")
    assignment = assignments.get(operation["semantic"], {})
    assigned = obj(assignment, "raw")
    rows = (source, source.get("row") or {}, assigned, assigned.get("row") or {})
    amount = _amount(line.get("amount"))
    payment_amount = _amount(payment.get("bank_amount_cny", payment["cny_amount"]))
    if (line["supplier_order_id"] != statement.get("bank_order_id", statement["supplier_order_id"])
            or amount != operation["key"][3]
            or operation["currency"] == "RUB" and _amount(line.get("amount_rub")) != amount
            or assignment and assignment["supplier_order_id"] != line["supplier_order_id"]
            or any(_amount(v) != amount for r in rows for v in (r.get("amount"), r.get("bank_amount"),
                        r.get("amount_rub") if operation["currency"] == "RUB" else None,
                        r.get("debit_rub" if operation["currency"] == "RUB" else "debit_cny"))
                   if v not in (None, ""))
            or any(_amount(v) != payment_amount for r in rows
                   for v in (r.get("amount_in_purpose_cny"), r.get("matched_anchor_amount_cny")) if v not in (None, ""))):
        raise ValueError("До распределения сумма комиссии или перевода расходится с исходной выпиской.")


def check_bank(operands, card, *, runtime_dir, conn):
    payments = {row["document_id"]: row for row in operands["cny_documents"]
                if row["document_type"] == PAYMENT and row["status"] == "posted"}
    fee_docs = [row for row in operands["cny_documents"]
                if row["document_type"] == FEE and row["status"] == "posted"]
    operations = {op["source_document_id"]: op for op in operands["cny_operations"]
                  if op["operation_type"] == "transfer_fee"}
    statements = {d["document_id"]: d for d in operands["financial_documents"]
                  if d["document_type"] == "bank_fee_statement" and d["parse_status"] != "excluded"}
    assignments = {r["semantic_operation_id"]: r for r in operands["bank_operation_assignments"]
                   if r["financial_document_id"] in statements}
    charges = [r for r in operands["financial_expense_lines"] if r["financial_document_id"] in statements
               and r.get("status") != "excluded"]
    messages, issues, cases = [], [], []
    sources = originals(conn, operands)
    if sources[2]:
        issues.append("Списание уже связано с другой поставкой. Сверьте распределение.")
    by_key, by_id, cache = {}, {}, {}
    duplicates = {}
    # Prefer the statement referenced by an assignment if a later overlapping
    # upload carries the same semantic id. It must still agree on the physical debit.
    assigned_docs = {a["financial_document_id"] for a in assignments.values()}
    for row in sorted(charges, key=lambda r: r["financial_document_id"] not in assigned_docs):
        try:
            item = _operation(row, statement=statements[row["financial_document_id"]],
                              assignments=assignments, payments=payments, fee_docs=fee_docs, operations=operations,
                              cache=cache, runtime_dir=runtime_dir)
            _verify_original(row, statements[row["financial_document_id"]], item, sources, payments[item["payment_id"]])
            previous = by_key.get(item["key"]) or by_id.get(item["semantic"])
            if previous:
                previous["account"] = _single(previous["account"], item["account"])
                previous["account_currency"] = _single(previous["account_currency"], item["account_currency"])
                fields = ("key", "payment_id", "amount", "rub", "kind", "currency", "code")
                if any(item[k] != previous[k] for k in fields):
                    raise ValueError("У повтора банковского списания расходятся реквизиты или привязки.")
                duplicates[item["line_id"]] = previous["line_id"]
                if item["semantic"]:
                    by_id[item["semantic"]] = previous
                messages.append(_entry(item)["label"] + " — повтор не учитывается.")
                continue
            assigned = assignments.get(item["semantic"])
            if assigned and assigned["financial_document_id"] != item["document_id"]:
                raise ValueError("Выписка не совпадает с подтверждённой привязкой списания.")
            by_key[item["key"]] = item
            if item["semantic"]:
                by_id[item["semantic"]] = item
        except (ValueError, ArithmeticError, KeyError, TypeError, AttributeError) as exc:
            issues.append(str(exc) if isinstance(exc, ValueError) and re.search("[а-я]", str(exc))
                          else "Проверьте дату и сумму списания в выписке.")
    if set(assignments) - set(by_id):
        issues.append("Уточните привязку банковской операции, для неё нет расхода в выписке.")
    anchors = {key for p in payments.values()
               for key in (p["document_id"], p.get("linked_financial_document_id")) if key}
    for document in statements.values():
        try:
            statement = obj(document, "normalized_parse").get("statement_import") or {}
            for row in statement.get("matched_fee_rows") or []:
                targets = {row.get("matched_anchor_document_id")}
                targets.update(a.get("document_id") for a in row.get("ambiguous_anchors") or [])
                if not anchors.intersection(targets):
                    continue
                if row.get("semantic_operation_id") in by_id:
                    continue
                if (row.get("operation_status") in ("new", "needs_review") or row.get("already_imported") is False
                        or statement.get("import_status") == "confirmed_partial" and not row.get("already_imported")):
                    issues.append("В выписке есть нераспределённая комиссия по этому переводу. Уточните привязку.")
        except (TypeError, ValueError, AttributeError):
            issues.append("Не удалось сверить привязки всех строк банковской выписки.")
    grouped = defaultdict(list)
    for item in by_key.values():
        kind = CONTROL if item["kind"] == VAT else item["kind"]
        grouped[item["payment_id"], kind].append(item)
    if duplicates and not issues:
        from packages.application.supplier_ff_bank_fees import without_repeated_loads
        from packages.application.warehouse_functional import _supplier_cost_allocations
        card = _supplier_cost_allocations(without_repeated_loads(operands, duplicates))[operands["shipments"][0]["shipment_id"]]
    blocks = {p["payment_document_id"]: p for p in card.get("payment_fee_blocks", []) if not p["future"]}
    if not payments:
        messages.append("Фактических переводов нет. Зачёт аванса не образует нового перевода.")
    for payment_id, payment in payments.items():
        block = blocks.get(payment_id, {})
        label = f"Перевод №{payment.get('document_number') or block.get('payment_number')} от {payment['operation_date']}"
        if block.get("evidence_source") in ("ambiguous_assignment", "legacy_ambiguous"):
            issues.append(label + " — привязка комиссии неоднозначна.")
        if block.get("zero_fee_confirmation") and any(k[0] == payment_id for k in grouped):
            issues.append(label + " — есть и комиссия, и подтверждение её отсутствия.")
        for kind, service in SERVICES.items():
            _evaluate(label + " · " + service, grouped.get((payment_id, kind), []), issues, cases, messages)
    if len({case["id"] for case in cases}) != len(cases):
        issues.append("Нельзя однозначно определить перевод. Проверьте номера и даты платежей.")
    if issues:
        cases = []
    return dict(messages=issues + messages, errors=issues, exceptions=cases,
                operations=list(by_key.values()), duplicates=duplicates)


def validate_retained(bank, excluded):
    retained = [row for row in bank["operations"] if row["line_id"] not in excluded]
    for item in retained:
        peers = [r for r in retained if r["payment_id"] == item["payment_id"] and r["kind"] == item["kind"]]
        if item["code"] == "16" and len(peers) == 1:
            raise ValueError("После исключения осталась одна часть комиссии 16. Нужна вторая часть.")
        if item["kind"] == VAT and not any(r["kind"] == CONTROL and r["payment_id"] == item["payment_id"]
                                           for r in retained):
            raise ValueError("НДС нельзя включить без самой комиссии за валютный контроль.")
