"""Manager and agent revise a synthetic order through the production service."""
from datetime import timedelta, date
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
        assert message in str(exc), exc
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
    assert (root / "old.xlsx").exists()
    totals = commercial_totals(goods=120, quantity=10, freight=0, paid=20, credits=[
        {"kind": "compensation", "amount_cny": "30"}, {"kind": "supplier_advance", "amount_cny": "10"}])
    assert Decimal(totals["purchase_cny"]) == 90 and Decimal(totals["balance_cny"]) == 60


if __name__ == "__main__":
    with TemporaryDirectory() as temp:
        check(Path(temp))
    print("supplier_invoice_correction_smoke: OK")
