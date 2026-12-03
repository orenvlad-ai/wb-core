"""Manager and agent revise a synthetic order through the production service."""
from datetime import timedelta, date
import json
from decimal import Decimal
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps.supplier_invoice_revision_smoke import fixture
from packages.application import supplier_invoice_correction_service as correction
from packages.application import supplier_invoice_versions as versions
from packages.application.supplier_invoice_settlement import commercial_totals
from packages.application.supplier_shipment_invoice_revision import connect


def expect_failure(message, fn):
    try:
        fn()
    except ValueError as exc:
        assert message.casefold() in str(exc).casefold(), exc
    else:
        raise AssertionError("Expected rejection: " + message)


def check(root):
    _, runtime, parsed, _ = fixture(root, invoice_date="2026-01-01")
    stamp = "2026-01-01T00:00:00Z"
    for index, row in enumerate(parsed["lines"]):
        if row["line_type"] == "product":
            runtime.save_nomenclature_item({
                "item_id": "item_" + str(index), "nm_id": index + 1, "is_active": True,
                "barcode": row["barcode"], "nomenclature_name": row["model_raw"],
                "product_type": "no_frame_clean", "match_key": row["barcode"],
                "purchase_price_yuan": row["unit_price"], "created_at": stamp, "updated_at": stamp,
            })
    sid = "sup_test"
    model = correction.correction_model(runtime, sid)
    today = model["business_today"]
    lines = [{k: r[k] for k in ("line_type", "barcode", "model_raw", "qty", "unit_price")} for r in model["lines"]]
    original_qty = sum(r["qty"] for r in lines if r["line_type"] == "product")
    removed = lines.pop(1)
    lines[0]["qty"] += 4
    request = {"lines": lines, "reason": "Factory confirmation", "effective_date": today}
    expect_failure("платёж", lambda: correction.preview(runtime, sid, request, "manager"))
    with sqlite3.connect(runtime.db_path) as conn:
        conn.execute("UPDATE sheet_vitrina_v1_cny_documents SET status='excluded' WHERE document_id='payment_test'")
    pending = correction.preview(runtime, sid, request, "manager")
    another = correction.preview(runtime, sid, request, "agent")
    expect_failure("пользователю", lambda: correction.confirm(runtime, sid, pending["preview_id"], "agent"))
    original = (root / "old.xlsx").read_bytes()
    (root / "old.xlsx").write_bytes(original + b"changed")
    expect_failure("Контрольная сумма", lambda: correction.confirm(runtime, sid, pending["preview_id"], "manager"))
    (root / "old.xlsx").write_bytes(original)
    saved = correction.confirm(runtime, sid, pending["preview_id"], "manager")
    assert saved["source_saved"] and saved["product_qty_total"] == original_qty - removed["qty"] + 4
    assert correction.confirm(runtime, sid, pending["preview_id"], "manager") == saved
    expect_failure("измен", lambda: correction.confirm(runtime, sid, another["preview_id"], "agent"))
    with connect(runtime.db_path) as conn:
        old = versions.effective_version(conn, sid, (date.fromisoformat(today)-timedelta(days=1)).isoformat())
        assert old["totals"]["product_qty_total"] == original_qty
        assert versions.effective_version(conn, sid, today)["id"] == pending["preview_id"]
        assert conn.execute("SELECT count(*) FROM sheet_vitrina_v1_operator_supplier_receipts WHERE action='invoice_correction'").fetchone()[0] == 1
    restored = correction.preview(runtime, sid, {**request, "lines": [*lines, removed]}, "agent")
    assert correction.confirm(runtime, sid, restored["preview_id"], "agent")["product_qty_total"] == original_qty + 4
    assert correction.version_file(runtime, sid, pending["preview_id"], "before")[0] == original
    assert correction.version_file(runtime, sid, pending["preview_id"], "after")[0].startswith(b"PK")
    with sqlite3.connect(runtime.db_path) as conn:
        conn.execute("UPDATE sheet_vitrina_v1_supplier_shipments SET actual_shipment_date=? WHERE shipment_id=?", (today,sid))
    model = correction.correction_model(runtime, sid)
    assert model["guard_error"] and len(model["versions"]) == 2
    expect_failure("отгружен", lambda: correction.preview(runtime, sid, request, "agent"))
    totals = commercial_totals(goods=120, quantity=10, freight=0, paid=20, credits=[
        {"kind": "compensation", "amount_cny": "30"}, {"kind": "supplier_advance", "amount_cny": "10"}])
    assert Decimal(totals["purchase_cny"]) == 90 and Decimal(totals["balance_cny"]) == 60


def check_credit_controls():
    from packages.application.supplier_invoice_correction import _product_weights
    from packages.application.supplier_financial_documents import build_supplier_payment_readiness
    products = [{"line_type":"product", "barcode":"a", "qty":2, "amount":20},
                {"line_type":"product", "barcode":"b", "qty":1, "amount":20},
                {"line_type":"extra", "amount":6}]
    _product_weights(products, Decimal(9))
    assert [Decimal(r["purchase_weight_numerator"]) / r["purchase_weight_denominator"] for r in products[:2]] == [18,19]
    totals = commercial_totals(goods=100, quantity=10, freight=0, paid=0, credits=[{"kind":"supplier_advance","amount_cny":100}])
    ready = build_supplier_payment_readiness({"invoice_amount_total":100,"currency":"CNY","invoice_settlement":totals})
    assert ready["complete"] and ready["ratio"] == 1 and ready["remaining"] == 0
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(f"CREATE TABLE {versions.VERSIONS}(operation_id,shipment_id,effective_date,after_json)")
        for day, claims in [("2026-01-01",[{"source_key":"advance/test","amount_cny":"100.00","amount_rub":"1251.00"}]),
                            ("2026-01-03",[])]:
            conn.execute(f"INSERT INTO {versions.VERSIONS} VALUES(?,?,?,?)",(day,"one",day,json.dumps({"credits":claims})))
        expect_failure("позднюю дату", lambda: correction._check_credit_date(conn,"advance/test","two","2026-01-02"))
        correction._check_credit_date(conn,"advance/test","two","2026-01-03")


def check_revaluation_rollback(root):
    from apps.supplier_payment_advance_smoke import fixture as advance_fixture, allocate
    from apps.cny_ledger_smoke import _save_conversion, _save_payment
    from packages.application.cny_preparation_intents import TABLE
    runtime, ledger = advance_fixture(root, opening="200")
    _save_conversion(runtime, document_id="old-fx", operation_datetime="2026-07-01T10:00:00Z",
                     cny_amount="100", rub_amount="2100")
    allocate(runtime, ledger)
    operations = runtime.list_cny_ledger_operations()
    advance = next(op for op in operations if op["operation_type"] == "supplier_advance_out")
    with sqlite3.connect(runtime.db_path) as conn:
        correction._ensure_versions(conn)
        conn.execute(f"INSERT INTO {versions.ALLOCATIONS} VALUES (?,?,?,?,?,?)", (
            "advance/" + advance["operation_id"], "new-order", "test", "25", "25", str(abs(Decimal(advance["rub_value_delta"])))))
        original_request = conn.execute(f"SELECT * FROM {TABLE}").fetchall()
    opening = next(doc["document_id"] for doc in runtime.list_cny_documents() if doc["document_type"] == "opening_balance")
    for identity in (opening, "old-fx", "balance"):
        before = runtime.load_cny_document(identity)
        expect_failure("аванс", lambda: ledger.delete_document(identity))
        assert runtime.load_cny_document(identity) == before
        assert runtime.list_cny_ledger_operations() == operations
        with sqlite3.connect(runtime.db_path) as conn:
            assert conn.execute(f"SELECT * FROM {TABLE}").fetchall() == original_request
    from apps.supplier_payment_advance_smoke import source, HEADER
    source(runtime, {**HEADER, "shipment_id": "independent", "invoice_no": "other", "invoice_amount_total": 10,
                     "declared_invoice_total": 10, "product_amount_total": 10, "product_qty_total": 1},
           [{"line_id":"other-product", "line_type":"product", "internal_nm_id":102, "qty":1,
             "unit_price":10, "amount":10, "match_status":"matched"}])
    _save_payment(runtime, "later", "independent", "2026-07-04T10:00:00Z", "3")
    replay = ledger.replay_ledger(reason="later independent payment")
    assert replay["status"] == "ok", replay
    assert any(op["source_document_id"] == "later" and op["status"] == "posted" for op in runtime.list_cny_ledger_operations())


if __name__ == "__main__":
    with TemporaryDirectory() as temp:
        check_revaluation_rollback(temp)
    check_credit_controls()
    with TemporaryDirectory() as temp:
        check(Path(temp))
    print("supplier_invoice_correction_smoke: OK")
