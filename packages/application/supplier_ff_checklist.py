"""Prospective China receipt checks. All evidence is read in the caller's SQL snapshot."""
from collections import Counter
from datetime import date
from decimal import Decimal
from fractions import Fraction
import json
import re
import unicodedata
from urllib.parse import quote

from packages.application import supplier_invoice_versions as versions
from packages.application import supplier_payment_parts as parts
from packages.application.cny_ledger import supplier_payment_allocation
from packages.application.supplier_ff_checklist_bank import check_bank, originals, validate_retained
from packages.application.supplier_invoice_settlement import amount
from packages.application.supplier_payment_parts import obj
from packages.application.warehouse_functional import (
    WarehouseFunctionalError, _counted_cny_operation, _decimal_conserves, _supplier_cost_allocations,
)


TITLES = {
    "invoice": "Инвойс фабрики", "packing": "Упаковочный лист", "settlement": "Расчёт с фабрикой",
    "bank": "Комиссии банка", "customs": "Таможня", "logistics": "Логистика", "cost": "Себестоимость",
}
CUSTOMS = {"customs_fee_1010": "1010", "import_duty_2010": "2010", "import_vat_5010": "5010"}
DOCS = "sheet_vitrina_v1_supplier_financial_documents"
LINES = "sheet_vitrina_v1_supplier_financial_expense_lines"
SHIPMENTS = "sheet_vitrina_v1_supplier_shipments"
FILES = "/v1/sheet-vitrina-v1/supply/supplier-shipments/"
VALID = {"parsed", "confirmed"}
DATA_ERRORS = (ArithmeticError, TypeError, AttributeError, KeyError, IndexError, ValueError, WarehouseFunctionalError)
MANUAL_EXPENSE = "Добавьте расход по документу в карточке поставки. Накладные расходы ФФ оформляются отдельно."


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _file(document):
    sid = document.get("bank_order_id") or document["supplier_order_id"]
    key = document["document_id"]
    url = FILES + quote(sid, safe="") + "/financial-documents/" + quote(key, safe="") + "/file"
    label = document.get("document_number") or document.get("original_filename") or "Документ"
    return dict(id=key, label=str(label)[:140], url=url)


def _digest(document):
    return str(document.get("file_sha256") or "").strip().lower().removeprefix("sha256:")


def _peers(conn, doc):
    kind = doc["document_type"]
    # A second upload in another card is never independent proof of the same expense.
    return [dict(row) for row in conn.execute(f"""
        SELECT d.* FROM {DOCS} d JOIN {SHIPMENTS} s ON s.shipment_id=d.supplier_order_id
        WHERE d.document_type=? AND d.parse_status!='excluded' AND COALESCE(s.archived_at,'')=''
        AND ((d.file_sha256<>'' AND replace(lower(trim(d.file_sha256)),'sha256:','')=?) OR
             (d.document_number<>'' AND d.document_number=? AND (?='customs_declaration' OR
              (d.document_date=? AND d.vendor=?)))) ORDER BY d.document_id""",
        (kind, _digest(doc), doc["document_number"], kind,
         doc.get("document_date"), doc.get("vendor")))]


def _other_payments(conn, operands):
    """Use original bank facts, never the invoice's share or net amount after an advance."""
    matches = []
    for doc in operands["cny_documents"]:
        if doc["document_type"] != parts.PAYMENT or doc["status"] != "posted":
            continue
        matches.extend(tuple(r) for r in conn.execute("""
            SELECT document_id,source_order_id,operation_date,document_number,currency,cny_amount,file_sha256,status
            FROM sheet_vitrina_v1_cny_documents WHERE document_type=? AND status!='excluded' AND document_id<>?
            AND ((trim(document_number)<>'' AND trim(document_number)=? AND operation_date=? AND currency=?
                    AND CAST(cny_amount AS NUMERIC)=CAST(? AS NUMERIC))
                OR (trim(file_sha256)<>'' AND replace(lower(trim(file_sha256)),'sha256:','')=?))
            ORDER BY document_id""", (
                parts.PAYMENT, doc["document_id"], str(doc.get("document_number") or "").strip(), doc["operation_date"],
                doc["currency"], doc.get("bank_amount_cny", doc["cny_amount"]), _digest(doc))))
    return matches


def _credits(conn, header):
    keys = [v["source_key"] for v in header.get("invoice_credits", [])]
    if not keys or not versions.exists(conn, versions.ALLOCATIONS):
        return []
    placeholders = ",".join("?" for _ in keys)
    return [dict(row) for row in conn.execute(f"""
        SELECT * FROM {versions.ALLOCATIONS} WHERE source_key IN ({placeholders}) ORDER BY source_key,shipment_id""", keys)]


def _trade_invoice(conn, header):
    if not header.get("invoice_document_id"):
        return None
    row = conn.execute("""SELECT document_type,number,document_date,status,source_shipment_id,file_sha256
        FROM sheet_vitrina_v1_trade_documents WHERE document_id=?""", (header["invoice_document_id"],)).fetchone()
    return dict(row) if row else None


def input_digest(conn, operands):
    """Cover fields absent from the legacy pricing hash, including the other owners' shares."""
    from packages.application.ff_pool_surfaces import _fingerprint

    header = operands["shipments"][0]
    related = []
    for doc in operands["financial_documents"]:
        if doc["parse_status"] != "excluded" and doc["document_type"] in {
                "packing_list", "customs_declaration", "logistics_invoice"}:
            for peer in _peers(conn, doc):
                if peer["supplier_order_id"] != header["shipment_id"]:
                    lines = [dict(r) for r in conn.execute(f"SELECT * FROM {LINES} WHERE financial_document_id=? ORDER BY line_id",
                                                           (peer["document_id"],))]
                    owner = conn.execute(f"""SELECT invoice_no,product_qty_total,product_amount_total,invoice_amount_total
                        FROM {SHIPMENTS} WHERE shipment_id=?""", (peer["supplier_order_id"],)).fetchone()
                    related.append((peer, lines, tuple(owner)))
    owners = sorted({r["shipment_id"] for doc in operands["cny_documents"] for r in parts.lines(doc)})
    targets = [tuple(r) for sid in owners for r in conn.execute(
        f"SELECT shipment_id,invoice_no,archived_at FROM {SHIPMENTS} WHERE shipment_id=?", (sid,))]
    return _fingerprint({
        "header": {k: header.get(k) for k in ("invoice_no", "invoice_date", "source_file_sha256", "invoice_document_id",
                                              "match_status", "declared_invoice_total", "actual_shipment_date")},
        "lines": operands["shipment_lines"], "documents": operands["financial_documents"],
        "expenses": operands["financial_expense_lines"], "related": related, "targets": targets,
        "credit_owners": _credits(conn, header), "other_payments": _other_payments(conn, operands),
        "original_bank_fees": originals(conn, operands), "trade_invoice": _trade_invoice(conn, header),
    })


def _invoice(conn, header, lines):
    linked = _trade_invoice(conn, header)
    if linked:
        _require(linked["document_type"] == "invoice" and linked["status"] == "active"
                 and linked["number"] in (None, "", header["invoice_no"])
                 and linked["document_date"] in (None, "", header["invoice_date"])
                 and linked["source_shipment_id"] in (None, "", header["shipment_id"]),
                 "Сверьте статус и принадлежность действующего инвойса фабрики.")
    _require(str(header.get("invoice_no") or "").strip() and header.get("invoice_date")
             and header.get("currency") in {"RMB", "CNY"} and (linked or header.get("source_file_sha256")),
             "Нет действующего инвойса с номером и датой.")
    date.fromisoformat(header["invoice_date"])
    products = [r for r in lines if r["line_type"] == "product"]
    qty = amount(header["product_qty_total"], precision=Decimal(1), positive=True)
    value = amount(header["product_amount_total"], positive=True)
    total = amount(header["invoice_amount_total"], positive=True)
    extra = amount(header["extras_amount_total"])
    _require(products and all(r.get("internal_nm_id") and r.get("currency") in {"RMB", "CNY"} for r in products),
             "Уточните сопоставление товаров и валюту действующего инвойса.")
    _require(products and sum(amount(r["qty"], precision=Decimal(1), positive=True) for r in products) == qty,
             "Количество товаров расходится с итогом инвойса.")
    _require(all(amount(r["amount"], positive=True) == Decimal(str(r["unit_price"])) * Decimal(str(r["qty"]))
                 for r in products) and sum(amount(r["amount"]) for r in products) == value
             and sum(amount(r["amount"]) for r in lines if r["line_type"] == "extra") == extra
             and value + extra == total and header.get("match_status") != "checksum_error"
             and (header.get("declared_invoice_total") in (None, "") or amount(header["declared_invoice_total"]) == total),
             "Итог инвойса не сходится со стоимостью товаров и дополнительных строк.")
    return f"№{header['invoice_no']} от {header['invoice_date']} · {int(qty)} шт. · {total:.2f} CNY."


def _packing(conn, header, docs):
    _require(docs, "Нет действующего упаковочного листа.")
    _require(len(docs) == 1 and docs[0]["parse_status"] in VALID,
             "Проверьте действующую версию упаковочного листа.")
    doc = docs[0]
    parsed = obj(doc, "normalized_parse")
    number = str(parsed.get("document_number") or doc.get("document_number") or "").strip()
    _require(number and number.casefold() == str(header["invoice_no"]).casefold()
             and str(doc.get("document_number") or number).casefold() == number.casefold()
             and len(_peers(conn, doc)) == 1, "Уточните принадлежность упаковочного листа к этому инвойсу.")
    quantity = amount(parsed.get("total_quantity"), precision=Decimal(1), positive=True)
    lines = parsed.get("line_items") or []
    _require(not lines or sum(amount(r.get("total_qty"), precision=Decimal(1), positive=True) for r in lines) == quantity,
             "Сумма строк упаковочного листа расходится с его итогом.")
    _require(quantity == amount(header.get("product_qty_total")),
             f"Лист содержит {int(quantity)} шт., в инвойсе {header.get('product_qty_total')} шт.")
    return f"Количество по всему инвойсу совпадает · {int(quantity)} шт."


def _settlement(conn, operands, card):
    header = operands["shipments"][0]
    sid = header["shipment_id"]
    readiness = card["payment_readiness"]
    _require(readiness["complete"], "Расчёт с фабрикой не закрыт. " + (
        f"Осталось {readiness['remaining']:.2f} CNY." if readiness.get("remaining")
        else "Сверьте оплату и зачёты с действующим инвойсом."))
    credits = header.get("invoice_credits", [])
    credit_rows = _credits(conn, header)
    _require(len({r["source_key"] for r in credits}) == len(credits), "Зачёт учтён дважды.")
    for credit in credits:
        rows = [r for r in credit_rows if r["source_key"] == credit["source_key"]]
        own = [r for r in rows if r["shipment_id"] == sid]
        _require(len(own) == 1 and own[0]["operation_id"] == header["invoice_correction_id"]
                 and credit["kind"] in {"compensation", "supplier_advance"}
                 and amount(own[0]["amount_cny"]) == amount(credit["amount_cny"], positive=True)
                 and amount(own[0]["amount_rub"]) == amount(credit.get("amount_rub", 0))
                 and all(amount(r["source_limit_cny"]) == amount(own[0]["source_limit_cny"]) for r in rows)
                 and sum(amount(r["amount_cny"]) for r in rows) <= amount(own[0]["source_limit_cny"]),
                 "Не подтверждены доли зачёта или его рублёвая оценка.")
    payments = [r for r in operands["cny_documents"] if r["document_type"] == parts.PAYMENT and r["status"] == "posted"]
    _require(not _other_payments(conn, operands), "Повтор банковского перевода. Сверьте документы и доли поставок.")
    paid = Decimal(0)
    for doc in payments:
        split = parts.lines(doc)
        whole = amount(doc.get("bank_amount_cny", doc["cny_amount"]), positive=True)
        if split:
            _require(len(parts.owners(doc)) == len(split)
                     and sum(amount(r["amount_cny"], positive=True) for r in split) == whole
                     and all(conn.execute(f"""SELECT 1 FROM {SHIPMENTS} WHERE shipment_id=? AND invoice_no=?
                                AND COALESCE(archived_at,'')=''""", (r["shipment_id"], r["invoice_no"])).fetchone()
                             for r in split), "Доли общего платежа не сходятся с банковским документом.")
        _require(doc["currency"] == "CNY" and doc.get("operation_date"), "Проверьте валюту и дату перевода.")
        date.fromisoformat(doc["operation_date"])
        payment = supplier_payment_allocation(doc)
        applied = amount(payment["settlement_cny"] if payment else doc["cny_amount"], positive=True)
        journal = [r for r in operands["cny_operations"] if r["operation_type"] == "supplier_payment_out"
                   and r["source_document_id"] == doc["document_id"]]
        _require(len(journal) == 1 and _counted_cny_operation(journal[0], document=doc)
                 and -Decimal(str(journal[0]["cny_delta"])) == applied
                 and journal[0]["operation_date"] == doc["operation_date"]
                 and Decimal(str(journal[0]["rub_value_delta"])) < 0,
                 "Сумма перевода или его рублёвая оценка не подтверждена журналом.")
        advances = [r for r in operands["cny_operations"] if r["operation_type"] == "supplier_advance_out"
                    and r["source_document_id"] == doc["document_id"]]
        if payment or advances:
            _require(payment and len(advances) == 1 and _counted_cny_operation(advances[0], document=doc)
                     and -Decimal(str(advances[0]["cny_delta"])) == amount(payment["advance_cny"])
                     and Decimal(str(advances[0]["rub_value_delta"])) < 0,
                     "Аванс не подтверждён отдельной строкой валютного журнала.")
        paid += applied
    offset = sum((amount(c["amount_cny"]) for c in credits), Decimal(0))
    _require(paid + offset == amount(header["invoice_amount_total"]), "Переводы и зачёты не равны итогу инвойса.")
    return f"Оплачено по этой поставке {paid:.2f} CNY. Зачтено {offset:.2f} CNY."


def _customs_values(doc, lines):
    normalized = obj(doc, "normalized_parse")
    _require(doc["parse_status"] in VALID and doc.get("document_number") and doc.get("document_date")
             and doc.get("currency") == "RUB", "Проверьте статус, номер, дату и валюту декларации.")
    date.fromisoformat(doc["document_date"])
    _require(all(normalized.get(field) in (None, "", doc[key]) for field, key in (
        ("document_number", "document_number"), ("declaration_number", "document_number"),
        ("document_date", "document_date"), ("declaration_date", "document_date"))),
        "Дата или номер декларации расходится с документом.")
    _require(all(r["category"] in CUSTOMS for r in lines), "Не все расходы декларации распознаны.")
    values = {}
    for category, code in CUSTOMS.items():
        rows = [r for r in lines if r["category"] == category]
        _require(len(rows) == 1 and normalized.get(category + "_rub") not in ("", None)
                 and rows[0].get("amount_rub") not in ("", None),
                 f"Нужна одна подтверждённая сумма {code} в декларации и в расходах.")
        row = rows[0]
        value = amount(normalized[category + "_rub"])
        _require(row["currency"] == "RUB" and row["status"] in VALID and row["included_in_customs_total"]
                 and row["supplier_order_id"] == doc["supplier_order_id"]
                 and value == amount(row["amount_rub"]) == amount(row["amount"]),
                 f"Расход {code} не сходится с декларацией.")
        values[category] = value
    _require(sum(values.values()) == amount(doc["total_amount_rub"]) == amount(normalized["total_customs_payments_rub"])
             and all(amount(n) == sum(values.values()) for n in
                     (doc.get("total_amount"), normalized.get("total_amount"), normalized.get("total_amount_rub"))
                     if n not in (None, "")),
             "Сбор, пошлина и НДС не сходятся с суммой декларации.")
    return values


def _customs(conn, docs, expenses):
    from packages.application.supplier_shared_document_allocation import (
        MARKER, allocate_shared_document, is_allocated_document,
    )

    _require(docs, "Нет действующей декларации на товары.")
    values = Counter()
    seen = set()
    for doc in docs:
        _require(doc["document_number"] not in seen, "Повтор декларации. Уточните действующую версию.")
        seen.add(doc["document_number"])
        lines = [r for r in expenses if r["financial_document_id"] == doc["document_id"]]
        values.update(_customs_values(doc, lines))
        normalized = obj(doc, "normalized_parse")
        peers = _peers(conn, doc)
        if MARKER not in normalized:
            _require(len(peers) == 1, "Декларация используется повторно. Проверьте доли поставок.")
            continue
        marker = normalized[MARKER]
        expected = allocate_shared_document(
            {"normalized_parse": marker["source_normalized_parse"], "expense_lines": marker["source_expense_lines"]},
            source_sha256=marker["source_sha256"], source_filename=marker["source_filename"], owners=marker["owners"])
        _require(len(peers) == len(expected), "Не все части общей декларации найдены.")
        owners = set()
        for peer in peers:
            content = obj(peer, "normalized_parse")
            _require(peer["document_number"] == doc["document_number"] and peer["document_date"] == doc["document_date"]
                     and _digest(peer) == _digest(doc)
                     and is_allocated_document({**peer, "file_sha256": _digest(peer), "normalized_parse": content})
                     and all(content[MARKER][k] == marker[k] for k in ("source_normalized_parse", "source_expense_lines", "owners"))
                     and all(marker["source_normalized_parse"].get(k) in (None, "", doc["document_date"])
                             for k in ("declaration_date", "document_date")),
                     "Нет подтверждённого распределения общей декларации.")
            owner = content[MARKER]["owner"]
            shipment = conn.execute(f"""SELECT invoice_no,product_qty_total,product_amount_total,invoice_amount_total
               FROM {SHIPMENTS} WHERE shipment_id=?""", (peer["supplier_order_id"],)).fetchone()
            basis = marker["owners"][owner]
            _require(shipment and shipment["invoice_no"] == owner
                     and amount(shipment["product_qty_total"]) == amount(basis["quantity"])
                     and amount(shipment["product_amount_total"]) == amount(basis["invoice_value_cny"])
                     and amount(shipment["invoice_amount_total"]) == amount(basis["invoice_total_cny"]),
                     "Поставка в распределении декларации расходится с инвойсом.")
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM {LINES} WHERE financial_document_id=?", (peer["document_id"],))]
            actual = _customs_values(peer, rows)
            _require(owner not in owners and all(value == amount(expected[owner]["normalized_parse"][key + "_rub"])
                                                 for key, value in actual.items()),
                     "Доли платежей по общей декларации не сходятся с исходными суммами.")
            owners.add(owner)
    return values


def _decisions(cases, decisions):
    from packages.application.ff_pool_surfaces import FfPoolSurfaceError

    by_id = {case["id"]: case for case in cases}
    selected = {}
    invalid = FfPoolSurfaceError("invalid_checklist_decision", "Укажите отдельное решение и причину для каждого исключения.")
    if not isinstance(decisions, list) or len(decisions) > len(cases) or len(by_id) != len(cases):
        raise invalid
    for row in decisions:
        if (not isinstance(row, dict) or set(row) != {"id", "action", "comment"}
                or not all(isinstance(v, str) for v in row.values())):
            raise invalid
        key = row["id"]
        reason = row["comment"].strip()
        if (key not in by_id or key in selected or row["action"] not in {a["value"] for a in by_id[key]["actions"]}
                or not reason or len(reason) > 1000 or not any(c.isalnum() for c in reason)
                or any(unicodedata.category(c) in {"Cs", "Cc", "Cf"} and c not in "\r\n\t" for c in reason)):
            raise invalid
        selected[key] = {**row, "comment": reason}
    if any(c["required"] and c["id"] not in selected for c in cases):
        raise FfPoolSurfaceError("checklist_confirmation_required",
                                 "Подтвердите каждое отклонение с комментарием или дождитесь документов.")
    excluded = {entry["id"] for key, row in selected.items() if row["action"] == "exclude"
                for entry in by_id[key]["entries"]}
    return [selected[k] for k in sorted(selected)], excluded


def _verified_preview(conn, operands, card, bank, excluded, preview):
    """Reuse native pricing and hashes, with an explicit policy local to this receipt."""
    from packages.application.supplier_ff_bank_fees import receipt_policy
    from packages.application.ff_pool_surfaces import _PinnedSupplierCostSources
    from packages.application.our_wb_costs import OurWbCostBlock

    policy = receipt_policy(operands, card, bank, excluded)
    if policy:
        validate_retained(bank, excluded)
        sources = _PinnedSupplierCostSources(conn, receipt_fee_policy=policy)
        sid = operands["shipments"][0]["shipment_id"]
        preview = OurWbCostBlock(runtime=sources).preview_supplier_ff_cost_layer(sid)
    proof = preview["source_status"].get("bank_fee")
    _require(proof and not proof["blockers"], "Сверьте оплаты и привязку всех списаний к валютному журналу.")
    _require(sum(op["rub"] for op in bank["operations"] if op["line_id"] not in excluded) == Decimal(proof["total_rub"]),
             "Сумма уникальных комиссий расходится с распределением в карточке.")
    return preview


def _verify_cost(operands, card, bank, excluded, preview, duties, freight):
    proof = preview["source_status"]["bank_fee"]
    _require(not card["blockers"] and not preview["source_status"]["missing_reasons"]
             and preview["reconciliation_status"] == "ok", "Не подтверждена стоимость по всем товарным строкам.")
    expected = {}
    for op in bank["operations"]:
        expected[op["component"]] = ("bank_fee", op["rub"])
    for op in operands["cny_operations"]:
        if op["operation_type"] == "supplier_payment_out":
            expected["cny_operation:" + op["operation_id"]] = ("supplier_payment", -Decimal(str(op["rub_value_delta"])))
    for credit in operands["shipments"][0].get("invoice_credits", []):
        if credit["kind"] == "supplier_advance":
            expected[credit["source_key"]] = ("supplier_payment", amount(credit["amount_rub"]))
    docs = {r["document_id"]: r["document_type"] for r in operands["financial_documents"]
            if r["parse_status"] != "excluded"}
    for r in operands["financial_expense_lines"]:
        kind = docs.get(r["financial_document_id"])
        if kind in {"customs_declaration", "logistics_invoice"} and amount(r["amount_rub"]):
            expected["expense_line:" + r["line_id"]] = (
                r["category"] if kind == "customs_declaration" else "logistics", amount(r["amount_rub"]))
    # The card must contain each source on every relevant product, even for a charge
    # explicitly removed from this receipt. No exception repairs a missing allocation.
    controls = {r["source_component_id"]: (r["component_key"], Decimal(r["source_amount_rub"]))
                for r in card["component_controls"] if r["conserved"]}
    _require(len(controls) == len(card["component_controls"]) and controls == expected,
             "Не все подтверждённые расходы распределены по товарным строкам ровно один раз.")
    allocated = Counter()
    for line in card["lines"]:
        components = line["components"]
        _require(len(components) == len(expected) and {r["source_component_id"] for r in components} == set(expected),
                 "Отсутствует распределение расхода на товар или одна строка учтена повторно.")
        for row in components:
            allocated[row["source_component_id"]] += Decimal(row["amount_rub"])
    _require(all(_decimal_conserves(allocated[k], value) for k, (_, value) in expected.items()),
             "Распределение между товарами не сходится с суммой документа.")
    goods = sum(v for k, v in expected.values() if k == "supplier_payment")
    fees = sum(op["rub"] for op in bank["operations"] if op["line_id"] not in excluded)
    total = goods + fees + sum(duties.values()) + freight
    header = operands["shipments"][0]
    products = {r["line_id"]: r for r in operands["shipment_lines"] if r["line_type"] == "product"}
    invoice = Fraction(str(header["invoice_amount_total"]))
    extra = Fraction(str(header["extras_amount_total"]))
    quantity = Fraction(str(header["product_qty_total"]))
    weights = {}
    if header.get("invoice_correction_id"):
        weights = {k: Fraction(str(v["purchase_weight_numerator"])) for k, v in products.items()}
    actual = Fraction(0)
    seen_lines = set()
    for row in preview["lines"]:
        key = row["supplier_line_id"]
        product = products[key]
        ratio = Fraction(product["qty"]) / quantity
        value = Fraction(str(product["amount"]))
        basis = weights[key] / sum(weights.values()) if weights else (value + ratio * extra) / invoice
        assigned = Fraction(goods) * basis + ratio * Fraction(sum(duties.values()) + freight)
        assigned += Fraction(fees) * value / (invoice - extra)
        subtotal = Fraction(row.get("exact_total_fraction") or row["exact_total_rub"])
        _require(key not in seen_lines and row["nm_id"] == product["internal_nm_id"]
                 and row["qty"] == product["qty"] and assigned == subtotal,
                 "Себестоимость товарной строки не сходится с распределением документов.")
        actual += subtotal
        seen_lines.add(key)
    _require(goods == Decimal(proof["payment_total_rub"]) and fees == Decimal(proof["total_rub"])
             and len(preview["lines"]) == len(card["lines"]) and actual == Fraction(total),
             "Стоимость товаров и расходы в рублях не сходятся с итогом по строкам приёмки.")
    return f"По всему инвойсу {total:.2f} ₽, включая комиссии {fees:.2f} ₽."


def _item(key):
    return dict(key=key, title=TITLES[key], status="ok", messages=[], documents=[])


def _block(item, message):
    item["status"] = "blocked"
    item["messages"].append(message)


def _check(item, function, *args):
    try:
        value = function(*args)
    except DATA_ERRORS as exc:
        message = str(exc) if isinstance(exc, ValueError) and re.search("[а-я]", str(exc)) else ""
        _block(item, message or "Не подтверждены обязательные реквизиты или сумма. Проверьте документ.")
        return None
    if isinstance(value, str):
        item["messages"].append(value)
    return value


def inspect(conn, operands, preview, *, runtime_dir, decisions=None, source_error=""):
    """Return a display plan and a checked, full-invoice preview. No arithmetic is delegated to the client."""
    from packages.application.supplier_ff_checklist_logistics import logistics_check
    from packages.application.ff_pool_surfaces import _fingerprint

    header = operands["shipments"][0]
    sid = header["shipment_id"]
    card = _supplier_cost_allocations(operands).get(sid, {})
    items = {key: _item(key) for key in TITLES}
    documents = [d for d in operands["financial_documents"] if d["parse_status"] != "excluded"]

    def select(key, kind):
        docs = [d for d in documents if d["document_type"] == kind]
        items[key]["documents"] = [_file(d) for d in docs]
        return docs

    def expenses(docs):
        ids = {d["document_id"] for d in docs}
        return [line for line in operands["financial_expense_lines"] if line["financial_document_id"] in ids]

    if header.get("source_file_path") or header.get("invoice_document_id"):
        items["invoice"]["documents"] = [dict(id=header.get("invoice_document_id") or sid,
            label=header["invoice_no"] or "Инвойс", url=FILES + quote(sid, safe="") + "/invoice")]
    _check(items["invoice"], _invoice, conn, header, operands["shipment_lines"])
    _check(items["packing"], _packing, conn, header, select("packing", "packing_list"))
    _check(items["settlement"], _settlement, conn, operands, card)
    select("bank", "bank_fee_statement")
    bank = check_bank(operands, card, runtime_dir=runtime_dir, conn=conn)
    items["bank"].update(messages=bank["messages"], status="blocked" if bank["errors"] else "ok")
    customs = select("customs", "customs_declaration")
    duties = _check(items["customs"], _customs, conn, customs, expenses(customs))
    if duties:
        items["customs"]["messages"] = [f"{CUSTOMS[k]} · {duties[k]:.2f} ₽" for k in CUSTOMS]
    freight = select("logistics", "logistics_invoice")
    logistics = logistics_check(freight, expenses(freight), runtime_dir=runtime_dir, conn=conn)
    items["logistics"].update(status=logistics["status"], messages=logistics["messages"])
    cases = bank["exceptions"] + logistics["exceptions"]
    chosen, excluded = _decisions(cases, decisions) if decisions is not None else ([], set())
    for case in cases:
        item = items[case["key"]]
        for entry in case["entries"]:
            if case["key"] == "bank":
                entry["excluded"] = entry["id"] in excluded
        if case["required"] and item["status"] != "blocked":
            item["status"] = "review" if decisions is None else "ok"
    if source_error:
        _block(items["cost"], source_error)
    if preview and not bank["errors"] and items["settlement"]["status"] != "blocked":
        preview = _check(items["bank"], _verified_preview, conn, operands, card, bank, excluded, preview)
    if not preview or any(item["status"] == "blocked" for item in items.values()):
        _block(items["cost"], "До сверки всех оснований итоговая себестоимость не подтверждена.")
    else:
        from packages.application.supplier_ff_bank_fees import without_repeated_loads
        projected = without_repeated_loads(operands, bank["duplicates"])
        if projected is not operands:
            card = _supplier_cost_allocations(projected)[sid]
        _check(items["cost"], _verify_cost, projected, card, bank, excluded, preview, duties, amount(logistics["total_rub"]))
    status = max((item["status"] for item in items.values()), key=("ok", "review", "blocked").index)
    return dict(status=status, items=list(items.values()), exceptions=cases, decisions=chosen,
                fingerprint=_fingerprint({"v": 1, "operands": input_digest(conn, operands),
                                          "routes": logistics["fingerprint"]})), preview


def checked_preview(conn, *, shipment, lines, preview, checklist, runtime_dir, inspect_only,
                    expected_revision, decisions):
    from packages.application.ff_pool_surfaces import FfPoolSurfaceError, _fingerprint
    from packages.application.operator_supplier_cost_proof import supplier_cost_operands

    if not inspect_only and not isinstance(decisions, list):
        raise FfPoolSurfaceError("invalid_checklist_decision", "Ожидается список решений по чек-листу.")
    try:
        operands = supplier_cost_operands(conn, shipment["shipment_id"])
        plan, result = inspect(conn, operands, preview, runtime_dir=runtime_dir,
                               decisions=None if inspect_only else decisions)
    except FfPoolSurfaceError:
        raise
    except DATA_ERRORS as exc:
        if not inspect_only:
            raise FfPoolSurfaceError("supplier_checklist_blocked",
                "Не удалось сверить исходные данные. Проверьте документы и распределение.", http_status=409) from exc
        plan, result = unavailable(), None
    revision = _fingerprint({"shipment": shipment, "lines": lines, "cost_inputs_hash": (preview or {}).get("inputs_hash"),
                             "checklist": plan["fingerprint"]})
    if expected_revision is not None and revision != expected_revision:
        raise FfPoolSurfaceError("supplier_source_revision_changed",
                                 "Поставка или её стоимость изменились. Откройте приёмку заново.", http_status=409)
    if not inspect_only and plan["status"] != "ok":
        blocked = next(item for item in plan["items"] if item["status"] == "blocked")
        raise FfPoolSurfaceError("supplier_checklist_blocked", blocked["title"] + ". " + blocked["messages"][0],
                                 details={"checklist": plan}, http_status=409)
    checklist.update(plan)
    return revision, result


def unavailable():
    items = [_item(key) for key in TITLES]
    for item in items:
        _block(item, "Исходные данные повреждены. Проверьте документы и распределение в карточке.")
    return dict(status="blocked", items=items, exceptions=[], decisions=[], fingerprint="")


def history_for_shipment(conn, shipment_id):
    from packages.application.ff_pool_surfaces import FfPoolSurfaceError
    from packages.application.ff_pool_documents import _fingerprint
    from packages.application.operator_warehouse_documents import exists, TABLE

    header = conn.execute(f"SELECT actual_ff_acceptance_date FROM {SHIPMENTS} WHERE shipment_id=? AND COALESCE(archived_at,'')=''",
                          (shipment_id,)).fetchone()
    if not header:
        raise FfPoolSurfaceError("supplier_shipment_not_found", "Поставка не найдена.", http_status=404)
    result = {"shipment_id": shipment_id, "accepted": bool(header[0]), "checklist": None}
    if not exists(conn):
        return result
    row = conn.execute(f"""SELECT request_id,source_json,source_digest,accepted_at,actor FROM {TABLE}
        WHERE json_extract(source_json,'$.document_kind')='china_acceptance'
        AND json_extract(source_json,'$.source_id')=?""", (shipment_id,)).fetchone()
    if not row:
        return result
    source = json.loads(row["source_json"])
    if _fingerprint(source) != row["source_digest"]:
        raise FfPoolSurfaceError("operator_source_changed", "Подтверждённый источник изменился.", http_status=409)
    plan = source["manifest"].get("checklist")
    if plan:
        from packages.application.ff_pool_documents import _normalize_acceptance_capital
        allocations = source["manifest"]["allocations"]
        result["receipt_summary"] = {
            "canonical_total_rub": _normalize_acceptance_capital(allocations)["canonical_total_rub"],
            "accepted_quantity": sum(r["accepted_quantity"] for r in allocations),
            "expected_quantity": sum(r["expected_quantity"] for r in allocations),
        }
        for decision in plan["decisions"]:
            author = source.get("preview_actor") or row["actor"]
            decision.update(actor=author, accepted_at=row["accepted_at"])
            if author != row["actor"]:
                decision["confirmed_by"] = row["actor"]
        result.update(checklist=plan, request_id=row["request_id"], actor=row["actor"], accepted_at=row["accepted_at"])
    return result


def recheck_guided(surface, request, manifest, *, conn=None, cost_snapshot=None, accepted_legacy=False):
    """Re-read the approved plan before source commit and again before the warehouse transaction."""
    from packages.application.ff_pool_documents import (
        FfPoolDocumentError, DocumentIdentity, _document_request_identity, _sha256,
    )
    from packages.application.ff_pool_documents_xlsx import _set_accepted_capital
    from packages.application.ff_pool_surfaces import FfPoolSurfaceError

    source = request["source_id"]
    saved = json.loads(request["request_payload_json"])
    if not saved.get("checklist") and accepted_legacy:
        # A pre-upgrade irrevocable operator acceptance already owns its effect.
        return surface.supplier_shipment_source(source, connection=conn, cost_snapshot=cost_snapshot)
    shown = json.loads(request["preview_manifest_json"] or "{}") or {}
    if saved.get("expenses") or manifest.get("expenses") or shown.get("expenses"):
        raise FfPoolDocumentError("supplier_manual_expense", MANUAL_EXPENSE)
    changed = FfPoolDocumentError("supplier_source_revision_changed",
                                  "Комплект, решение или сумма изменились. Откройте приёмку заново.")
    identity = DocumentIdentity(**{k: request[k] for k in DocumentIdentity.__dataclass_fields__})
    raw = bytes(request["source_file_blob"] or b"")
    if (not saved.get("checklist") or saved["checklist"] != manifest.get("checklist")
            or shown and any(shown.get(k) != saved.get(k) for k in ("checklist", "allocations", "facility_id"))
            or request["source_sha256"] != _sha256(raw)
            or _document_request_identity(identity, request["document_kind"], saved, request["source_sha256"],
                                          request["template_fingerprint"]) != request["request_identity"]):
        raise changed
    live = {}
    try:
        shipment, lines, revision = surface.supplier_shipment_source(
            source, connection=conn, cost_snapshot=cost_snapshot, checklist=live,
            decisions=saved["checklist"]["decisions"], expected_revision=saved.get("source_revision"))
        if live != saved["checklist"]:
            raise changed
        source_lines = {line["nm_id"]: line for line in lines}
        allocations = [dict(row) for row in manifest["allocations"]]
        if len(allocations) != len(lines) or {r["nm_id"] for r in allocations} != set(source_lines):
            raise changed
        _set_accepted_capital(allocations, source_lines)
        if allocations != saved["allocations"] or allocations != manifest["allocations"]:
            raise changed
    except (FfPoolSurfaceError, ArithmeticError, KeyError, TypeError) as exc:
        raise changed from exc
    return shipment, lines, revision
