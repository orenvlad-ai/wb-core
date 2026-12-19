"""Synthetic invoice, packing list, duty and fee facts for disposable warehouse tests."""
from decimal import Decimal
import hashlib
import json

DAY = "2026-09-01"
NOW = DAY + "T12:00:00Z"
DOCS = "sheet_vitrina_v1_supplier_financial_documents"
LINES = "sheet_vitrina_v1_supplier_financial_expense_lines"
ROUTES = ("Guangzhou (КНР) -> Suifenhe (КНР)", "Suifenhe (КНР) -> Пограничный (РФ)", "Пограничный -> Москва")


def _hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


def _document(conn, sid, key, kind, number, total, normalized, route=""):
    conn.execute(f"""INSERT INTO {DOCS}(document_id,supplier_order_id,document_type,original_filename,
        stored_file_path,file_content_type,file_sha256,uploaded_at,updated_at,parse_status,document_number,
        document_date,currency,total_amount,total_amount_rub,route,normalized_parse_json)
        VALUES(?,?,?,'fixture','mock','application/pdf',?,?,?,'parsed',?,?,'RUB',?,?,?,?)""",
        (key, sid, kind, _hash(key), NOW, NOW, number, DAY, str(total), str(total), route, json.dumps(normalized)))


def _expense(conn, sid, doc, key, category, n, *, duty=False, raw=None, position=1):
    conn.execute(f"""INSERT INTO {LINES}(line_id,financial_document_id,supplier_order_id,sort_order,category,
        amount,amount_rub,currency,status,included_in_customs_total,raw_json)
        VALUES(?,?,?,?,?,?,?,'RUB','parsed',?,?)""",
        (key, doc, sid, position, category, str(n), str(n), int(duty), json.dumps(raw or {})))


def documents(conn, sid, *, freight=1000, duties=500):
    invoice, qty = conn.execute("""SELECT invoice_no,product_qty_total FROM sheet_vitrina_v1_supplier_shipments
        WHERE shipment_id=?""", (sid,)).fetchone()
    conn.execute("""UPDATE sheet_vitrina_v1_supplier_shipments SET source_file_sha256=?
                    WHERE shipment_id=?""", (_hash(sid), sid))
    for table, key in ((LINES, "financial_document_id"), (DOCS, "document_id")):
        conn.execute(f"""DELETE FROM {table} WHERE {key} IN
            (SELECT document_id FROM {DOCS} WHERE supplier_order_id=? AND parse_status!='excluded'
            AND document_type IN ('logistics_invoice','customs_declaration','packing_list'))""", (sid,))
    _document(conn, sid, sid+"_pack", "packing_list", invoice, 0,
              dict(document_number=invoice, total_quantity=qty, line_items=[dict(total_qty=qty)]))
    for i, (route, value) in enumerate(zip(ROUTES, [Decimal(str(freight)) - 2, 1, 1])):
        doc = sid+"_logistics" + (str(i) if i else "")
        _document(conn, sid, doc, "logistics_invoice", "L" + str(i), value, {}, route)
        _expense(conn, sid, doc, doc+"_line", "logistics", value)
    categories = {"customs_fee_1010": "1", "import_duty_2010": "1", "import_vat_5010": str(Decimal(str(duties)) - 2)}
    doc = sid+"_customs"
    _document(conn, sid, doc, "customs_declaration", "DT1", duties,
              dict(total_customs_payments_rub=duties, **{k+"_rub": v for k, v in categories.items()}))
    for i, (category, value) in enumerate(categories.items()):
        _expense(conn, sid, doc, doc + "_" + category, category, value, duty=True, position=i + 1)


def bank_row(kind, key, amount, anchor, *, code="02", number="100", day=DAY, currency="RUB"):
    return dict(fee_category=kind, operation_date=day, bank_document_number=number,
                operation_code=code, matched_anchor_document_id=anchor, confidence="strong",
                semantic_operation_id=key, currency=currency, amount=amount)


def split_fee(conn, sid):
    doc = sid + "_bank"
    payment = sid + "_payment"
    row = bank_row("bank_transfer_fee", doc, 90, payment)
    conn.execute(f"UPDATE {LINES} SET amount=90,amount_rub=90,raw_json=? WHERE line_id=?", (json.dumps(row), doc))
    _expense(conn, sid, doc, doc+"_control", "currency_control_fee", 10, position=2,
             raw=bank_row("currency_control_fee", doc + "_control", 10, payment, number="101"))


def seed_credits(conn, sid, credits):
    from packages.application.supplier_invoice_versions import ALLOCATIONS
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {ALLOCATIONS}(
        source_key,shipment_id,operation_id,source_limit_cny,amount_cny,amount_rub)""")
    for row in credits:
        conn.execute(f"INSERT INTO {ALLOCATIONS} VALUES(?,?,?,?,?,?)", (
            row["source_key"], sid, "revision", row["amount_cny"], row["amount_cny"], row.get("amount_rub", "0")))


def decisions(plan):
    return [dict(id=case["id"], action=case["actions"][0]["value"], comment="Проверено по документам")
            for case in plan["exceptions"] if case["required"]]
