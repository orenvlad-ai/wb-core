"""Checklist evidence, exception scope, immutable acceptance and later fees in disposable stores."""
from contextlib import closing, contextmanager
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps import supplier_ff_checklist_fixture as facts
from apps import supplier_ff_bank_fees_smoke as fees
from apps import warehouse_ff_acceptance_form_smoke as form
from packages.application import operator_warehouse_documents as operator
from packages.application import supplier_preparation_intents as intents
from packages.application.ff_pool_documents import REQUESTS_TABLE
from packages.application.ff_pool_documents_xlsx import CHINA_SHEET, XLSX_CONTENT_TYPE
from packages.application.ff_pool_surfaces import FfPoolSurfaceError
from packages.application.our_wb_costs import OurWbCostBlock
from packages.application.supplier_ff_checklist import MANUAL_EXPENSE, SHIPMENTS
from packages.application.supplier_ff_checklist_bank import TRANSFER, CONTROL

SID = form.SHIPMENT
STATEMENT = SID + "_bank"
ANCHOR = SID + "_payment"
DOCS, LINES = facts.DOCS, facts.LINES
PAYMENTS = "sheet_vitrina_v1_cny_documents"


class Checklist(TestCase):
    def seed(self, *, paid=True):
        self.rt, self.ui = form._fixture(Path(self.enterContext(TemporaryDirectory())), with_payment=paid)
        self.costs = OurWbCostBlock(runtime=self.rt)

    @contextmanager
    def sql(self, *, changed=False):
        with closing(sqlite3.connect(self.rt.db_path)) as c:
            c.row_factory = sqlite3.Row
            if changed:
                before = intents.begin_source_change(c, [SID])
            yield c
            if changed:
                intents.finish_source_change(c, before)
            c.commit()

    def read(self):
        return self.ui.china_acceptance_form(SID)

    def plan(self):
        return self.read()["checklist"]

    def item(self, key):
        return next(i for i in self.plan()["items"] if i["key"] == key)

    def preview(self, **overrides):
        return self.ui.accept_china_form({**form._payload(self.ui), **overrides}, actor="author")

    def amount(self, result):
        return Decimal(result["preview"]["summary"]["capital_normalization"]["canonical_total_rub"])

    def assert_rejected(self, fn, code=None):
        with self.assertRaises(FfPoolSurfaceError) as raised:
            fn()
        if code:
            self.assertEqual(raised.exception.code, code)

    def assert_no_post(self):
        with self.sql() as c:
            self.assertFalse(c.execute("SELECT 1 FROM sheet_vitrina_v1_ff_stock_operations WHERE source_object_id=?", (SID,)).fetchone())
            self.assertFalse(c.execute(f"SELECT actual_ff_acceptance_date FROM {SHIPMENTS} WHERE shipment_id=?", (SID,)).fetchone()[0])
            if operator.exists(c):
                self.assertFalse(c.execute(f"SELECT 1 FROM {operator.TABLE}").fetchone())

    def add(self, c, key, value=90, *, code="02", number="100", day=facts.DAY, kind=TRANSFER):
        row = facts.bank_row(kind, key, value, ANCHOR, code=code, number=number, day=day)
        facts._expense(c, SID, STATEMENT, key, kind, value, raw=row,
                       position=1 + c.execute(f"SELECT COUNT(*) FROM {LINES}").fetchone()[0])

    def change(self, c, *, key=STATEMENT, **values):
        row = json.loads(c.execute(f"SELECT raw_json FROM {LINES} WHERE line_id=?", (key,)).fetchone()[0])
        c.execute(f"UPDATE {LINES} SET raw_json=? WHERE line_id=?", (json.dumps({**row, **values}), key))

    def test_ordinary_get_is_readonly_and_same_receipt_replays(self):
        self.seed()
        with self.sql() as c:
            before = c.execute("PRAGMA data_version").fetchone()[0]
            plan = self.plan()
            self.assertEqual(self.plan(), plan)
            self.assertEqual(c.execute("PRAGMA data_version").fetchone()[0], before)
        self.assertEqual((plan["status"], len(plan["items"])), ("ok", 7))
        self.assertEqual([i["status"] for i in plan["items"]], ["ok"] * 7)
        self.assertTrue(all(not case["required"] for case in plan["exceptions"]))
        self.assertTrue(all(d["url"].startswith("/v1/") for i in plan["items"] for d in i["documents"]))
        preview = self.preview()
        self.assertEqual(self.amount(preview), 12600)
        alias = self.preview(request_id="form:alias")
        self.assertEqual(preview["request_id"], alias["request_id"])
        posted = self.ui.confirm_document(alias["request_id"], actor="reader")
        self.assertTrue(posted["acceptance"]["physical_applied"])
        self.assertEqual(self.ui.confirm_document("form:alias")["document"], posted["document"])
        self.assert_rejected(self.read, "supplier_shipment_already_accepted")
        self.assertTrue(self.ui.china_acceptance_form(SID, history=True)["accepted"])
        with self.sql() as c:
            self.assertEqual(c.execute(f"SELECT COUNT(*) FROM {operator.TABLE}").fetchone()[0], 1)

    def test_manual_expense_cannot_be_added_at_any_intake_step(self):
        self.seed()
        expenses = [dict(amount_rub="1000", basis="logistics")]
        self.assert_rejected(lambda: self.preview(expenses=expenses), "supplier_manual_expense")
        data, name = self.ui.china_template(SID, facility_id=form.FACILITY)
        self.assert_rejected(lambda: self.ui.accept_china_workbook(
            request_id="xlsx:expense", business_date=form.SOURCE_DAY, shipment_id=SID, workbook_bytes=data,
            filename=name, content_type=XLSX_CONTENT_TYPE, expenses=expenses, actor="operator"), "supplier_manual_expense")
        preview = self.preview()
        rid = preview["request_id"]
        with self.sql() as c:
            c.execute(f"""UPDATE {REQUESTS_TABLE} SET request_payload_json=json_set(
                request_payload_json,'$.expenses',json(?)) WHERE request_id=?""", (json.dumps(expenses), rid))
        status = self.ui.request_status(rid)
        self.assertFalse(status["confirm_allowed"])
        self.assertEqual(status["confirmation_block_reason_ru"], MANUAL_EXPENSE)
        self.assert_rejected(lambda: self.ui.confirm_document(rid), "supplier_manual_expense")
        self.assert_no_post()

    def test_xlsx_regular_allowed_but_not_a_bypass_for_review(self):
        from openpyxl import load_workbook
        self.seed()
        data, name = self.ui.china_template(SID, facility_id=form.FACILITY)
        workbook = load_workbook(BytesIO(data))
        workbook[CHINA_SHEET]["E6"] = 10
        workbook[CHINA_SHEET]["H6"] = 10
        buf = BytesIO()
        workbook.save(buf)
        def upload():
            return self.ui.accept_china_workbook(request_id="xlsx:standard", business_date=form.SOURCE_DAY,
                shipment_id=SID, workbook_bytes=buf.getvalue(), filename=name, content_type=XLSX_CONTENT_TYPE, actor="operator")
        result = upload()
        self.assertTrue(result["confirm_allowed"], result.get("error"))
        self.assertEqual(self.amount(result), 12600)
        with self.sql() as c:
            self.change(c, operation_code="17")
        self.assert_rejected(upload, "checklist_confirmation_required")
        self.assert_rejected(lambda: self.ui.confirm_document(result["request_id"]), "supplier_source_revision_changed")
        self.assert_no_post()

    def test_two_missing_services_need_separate_explicit_reasons(self):
        self.seed()
        with self.sql(changed=True) as c:
            c.execute(f"DELETE FROM {LINES} WHERE financial_document_id=?", (STATEMENT,))
            c.execute(f"DELETE FROM {DOCS} WHERE document_id=?", (STATEMENT,))
        plan = self.plan()
        self.assertEqual(plan["status"], "review", self.item("bank"))
        decisions = facts.decisions(plan)
        self.assertEqual([r["action"] for r in decisions], ["no_charge", "no_charge"])
        for invalid in ([], decisions[:1], [decisions[0]]*2, [dict(decisions[0], comment="\t "), decisions[1]],
                        [dict(decisions[0], action="accept"), decisions[1]], [dict(decisions[0], amount=0), decisions[1]],
                        [dict(decisions[0], id="foreign"), decisions[1]], None):
            self.assert_rejected(lambda: self.preview(checklist_decisions=invalid))
        self.assert_no_post()
        result = self.preview(checklist_decisions=decisions)
        self.assertEqual(self.amount(result), 12500)
        self.assertEqual(len(result["preview"]["summary"]["checklist"]["decisions"]), 2)
        self.assertTrue(self.ui.confirm_document(result["request_id"])["acceptance"]["physical_applied"])
        with self.sql() as c:
            self.assertEqual(c.execute(f"SELECT COUNT(*) FROM {LINES} WHERE financial_document_id=?", (STATEMENT,)).fetchone()[0], 0)
            self.assertFalse(c.execute("SELECT 1 FROM sheet_vitrina_v1_supplier_payment_fee_confirmations").fetchone())

    def test_copies_never_finish_code_16_and_parts_on_other_dates_do(self):
        self.seed()
        with self.sql() as c:
            self.change(c, operation_code="16")
            self.add(c, "copy", code="16")
        self.assertEqual(self.item("bank")["status"], "blocked")
        self.assert_rejected(self.preview)
        with self.sql() as c:
            self.add(c, "second", code="16", day="2026-09-02")
            self.add(c, "third", code="16", number="104")
        plan = self.plan()
        self.assertEqual(plan["status"], "ok", self.item("bank"))
        self.assertFalse(any(case["required"] for case in plan["exceptions"]))
        self.assertEqual(self.amount(self.preview()), 12780)
        with self.sql() as c:
            self.change(c, key="copy", bank_document_number="")
            self.change(c, bank_document_number="")
        self.assertEqual(self.item("bank")["status"], "blocked")
        self.assert_no_post()

    def test_missing_goods_or_unresolved_sku_still_has_seven_items(self):
        self.seed()
        for change in ("UPDATE sheet_vitrina_v1_supplier_shipment_lines SET internal_nm_id=NULL",
                       "DELETE FROM sheet_vitrina_v1_supplier_shipment_lines"):
            with self.sql() as c:
                c.execute(change + " WHERE line_type='product'")
            self.assertEqual(len(self.plan()["items"]), 7)
            self.assertEqual(self.item("invoice")["status"], "blocked")
            self.assertEqual(self.plan()["status"], "blocked")
        self.assert_no_post()

    def test_distinct_accounts_are_not_proven_copies(self):
        self.seed()
        with self.sql() as c:
            self.add(c, "another")
            self.change(c, account_number="1" * 20, account_currency="RUB")
            self.change(c, key="another", account_number="2" * 20, account_currency="RUB")
        self.assertEqual(self.item("bank")["status"], "blocked")

    def test_original_amounts_before_rounding_and_distribution(self):
        self.seed()
        other = "zzz_other"
        order = self.rt.load_supplier_shipment(SID)
        self.rt.save_supplier_shipment(header=dict(order["header"], shipment_id=other, invoice_no="OTHER"),
            lines=[dict(row, line_id="other-" + row["line_id"]) for row in order["lines"]])
        with self.sql() as c:
            distribution = dict(revision=1, lines=[
                dict(shipment_id=SID, invoice_no=order["header"]["invoice_no"], amount_cny="1000", purpose="settlement"),
                dict(shipment_id=other, invoice_no="OTHER", amount_cny="1000", purpose="settlement")])
            c.execute(f"UPDATE {PAYMENTS} SET parsed_payload_json=?,cny_amount='2000' WHERE document_id=?",
                      (json.dumps({"invoice_distribution": distribution}), ANCHOR))
            c.execute("""UPDATE sheet_vitrina_v1_cny_ledger_operations SET cny_delta='-2000',rub_value_delta='-22000',
                allocation_revision=1 WHERE source_document_id=?""", (ANCHOR,))
            for key, amount in ((STATEMENT, "180.01"), (STATEMENT+"_control", "20.00")):
                self.change(c, key=key, amount=amount, amount_in_purpose_cny="2000")
                c.execute(f"UPDATE {LINES} SET amount=?, amount_rub=? WHERE line_id=?", (amount, amount, key))
        before = self.read()
        self.assertEqual(self.item("bank")["status"], "ok", self.item("bank"))
        self.assertEqual(self.item("settlement")["status"], "ok", self.item("settlement"))
        for original in ("180.02", "280.02"):
            with self.sql() as c:
                c.execute(f"UPDATE {LINES} SET amount=?,amount_rub=? WHERE line_id=?", (original, original, STATEMENT))
            self.assertNotEqual(before["source_revision"], self.read()["source_revision"])
            self.assertEqual(self.item("bank")["status"], "blocked")
        self.assert_no_post()

    def test_mixed_and_multiple_require_confirmation_and_never_allow_lone_16(self):
        self.seed()
        with self.sql() as c:
            self.add(c, "extra", value=14, number="104")
        plan = self.plan()
        self.assertEqual(plan["status"], "review")
        self.assertEqual(len(facts.decisions(plan)), 1)
        self.assert_rejected(lambda: self.preview(checklist_decisions=[]), "checklist_confirmation_required")
        self.assertEqual(self.amount(self.preview()), 12614)
        with self.sql() as c:
            self.change(c, operation_code="16")
        plan = self.plan()
        self.assertEqual(plan["status"], "review")
        decisions = facts.decisions(plan)
        extra = next(c for c in plan["exceptions"] if not c["required"] and c["entries"][0]["id"] == "extra")
        decisions.append(dict(id=extra["id"], action="exclude", comment="Иной платёж"))
        self.assert_rejected(lambda: self.preview(checklist_decisions=decisions))
        self.assert_no_post()

    def test_old_statement_prefix_and_conflicts(self):
        self.seed()
        with self.sql() as c:
            self.change(c, operation_code="", payment_purpose="01.09.2026 100 02 комиссия за перевод")
        self.assertEqual(self.plan()["status"], "ok")
        for changes in [dict(operation_code="16"), dict(payment_purpose="01.09.2026 999 02"),
                        dict(ambiguous_anchors=[dict(document_id="other")]), dict(matched_anchor_document_id="other"),
                        dict(amount_in_purpose_cny="8000", matched_anchor_amount_cny="1000", purpose="settlement"), dict(amount="NaN"),
                        dict(operation_code="", payment_purpose="платёж № 02 от 16 сентября")]:
            with self.subTest(changes=changes):
                with self.sql() as c:
                    row = facts.bank_row(TRANSFER, STATEMENT, 90, ANCHOR)
                    row.update(payment_purpose="01.09.2026 100 02 комиссия за перевод")
                    row.update(changes)
                    c.execute(f"UPDATE {LINES} SET raw_json=? WHERE line_id=?", (json.dumps(row), STATEMENT))
                self.assertEqual(self.item("bank")["status"], "blocked")
        self.assert_no_post()

    def test_missing_code_rereads_only_digest_verified_bank_source(self):
        import hashlib
        from packages.application import supplier_financial_documents as docs
        self.seed()
        body = b"%PDF-1.4 fixture"
        digest = hashlib.sha256(body).hexdigest()
        path = Path("supplier_financial_sources") / "sha256" / digest[:2] / digest / "source.pdf"
        pdf = self.rt.runtime_dir / path
        pdf.parent.mkdir(parents=True)
        pdf.write_bytes(body)
        with self.sql() as c:
            self.change(c, operation_code="")
            c.execute(f"UPDATE {DOCS} SET stored_file_path=?,file_sha256=? WHERE document_id=?", (str(path), digest, STATEMENT))
        row = facts.bank_row(TRANSFER, STATEMENT, 90, ANCHOR, code="")
        row.update(payment_purpose="01.09.2026 100 02 комиссия за перевод")
        with patch.object(docs, "extract_pdf_text_layer", return_value=("statement", {}, [])) as extractor, \
                patch.object(docs, "_parse_vtb_bank_fee_statement", return_value=({"fee_rows": [row]}, [], [])):
            self.assertEqual(self.plan()["status"], "ok")
            extractor.assert_called_once()
            preview = self.preview()
            pdf.write_bytes(body + b" changed")
            self.assertEqual(self.item("bank")["status"], "blocked")
            self.assert_rejected(lambda: self.ui.confirm_document(preview["request_id"]), "supplier_source_revision_changed")
        self.assert_no_post()

    def test_partial_statement_unallocated_service_blocks_only_its_transfer(self):
        self.seed()
        for anchor, status in (("other", "ok"), (ANCHOR, "blocked")):
            with self.sql() as c:
                row = facts.bank_row(TRANSFER, "not-added", 15, anchor, number="104")
                row.update(operation_status="new", import_allowed=True)
                n = dict(statement_import=dict(import_status="confirmed_partial", matched_fee_rows=[row]))
                c.execute(f"UPDATE {DOCS} SET normalized_parse_json=? WHERE document_id=?", (json.dumps(n), STATEMENT))
            self.assertEqual(self.item("bank")["status"], status)

    def test_immutable_exception_and_exact_late_fee_only(self):
        self.seed(paid=False)
        with self.sql() as c:
            fees._paid(c)
        plan = self.plan()
        case = next(i for i in plan["exceptions"] if not i["required"] and i["entries"][0]["id"] == "statement-rub")
        decision = dict(id=case["id"], action="exclude", comment="  Расход другого заказа  ")
        preview = self.preview(checklist_decisions=[decision])
        self.assertEqual(self.amount(preview), 12522)
        rid = preview["request_id"]
        self.assertEqual(self.ui.request_status(rid)["preview"]["summary"]["checklist"]["decisions"][0]["comment"], "Расход другого заказа")
        posted = self.ui.confirm_document(rid, actor="warehouse")
        self.assertTrue(posted["acceptance"]["physical_applied"], posted.get("acceptance", {}).get("reason_code"))
        fees._drain(self.rt)
        history = self.ui.china_acceptance_form(SID, history=True)
        self.assertEqual(Decimal(history["receipt_summary"]["canonical_total_rub"]), 12522)
        self.assertEqual(history["receipt_summary"]["accepted_quantity"], 10)
        self.assertEqual(history["receipt_summary"]["expected_quantity"], 10)
        saved = history["checklist"]["decisions"][0]
        self.assertEqual((saved["actor"], saved["confirmed_by"], saved["accepted_at"]), ("author", "warehouse", history["accepted_at"]))
        self.assertNotIn("receipt_review", self.costs.materialize_supplier_ff_cost_layer(SID))
        with self.sql() as c:
            fees._fee(c, "late", 75)
        review = self.costs.materialize_supplier_ff_cost_layer(SID)["receipt_review"]
        self.assertEqual([Decimal(review[k]) for k in ("booked_bank_fee_rub", "current_bank_fee_rub")], [22, 97], review)
        self.assertEqual(self.ui.china_acceptance_form(SID, history=True), history)
        with self.sql() as c:
            self.change(c, key="statement-rub", bank_document_number="999")
            booked = c.execute("""SELECT line_total_cost_rub FROM sheet_vitrina_v1_supplier_ff_cost_layer_lines
                WHERE supplier_shipment_id=?""", (SID,)).fetchone()[0]
            self.assertEqual(booked, 12522)
        changed = self.costs.materialize_supplier_ff_cost_layer(SID)["receipt_review"]
        self.assertIn("receipt_fee_basis_changed", changed["blockers"])

    def test_overlapping_statement_with_identical_semantic_id(self):
        self.seed(paid=False)
        with self.sql() as c:
            fees._paid(c)
            facts._document(c, SID, "earlier", "bank_fee_statement", "B1", 18, {})
            raw = c.execute(f"SELECT raw_json FROM {LINES} WHERE line_id='statement-rub'").fetchone()[0]
            facts._expense(c, SID, "earlier", "repeated", CONTROL, 18, raw=json.loads(raw))
        self.assertEqual(self.plan()["status"], "ok", self.item("bank"))
        self.assertEqual(self.amount(self.preview()), 12540)
        with self.sql() as c:
            self.change(c, key="repeated", matched_anchor_document_id="different")
        self.assertEqual(self.item("bank")["status"], "blocked")

    def test_late_copy_never_counts_as_a_new_charge(self):
        self.seed(paid=False)
        with self.sql() as c:
            fees._paid(c)
        preview = self.preview()
        self.assertTrue(self.ui.confirm_document(preview["request_id"])["acceptance"]["physical_applied"])
        fees._drain(self.rt)
        for key, value, expected in (("late-copy", 18, 40), ("late", 75, 115)):
            with self.sql() as c:
                fees._fee(c, key, value)
            result = self.costs.materialize_supplier_ff_cost_layer(SID)
            self.assertFalse(result["materialized"])
            review = result["receipt_review"]
            self.assertEqual([Decimal(review[k]) for k in ("booked_bank_fee_rub", "current_bank_fee_rub")], [40, expected], review)
            self.assertFalse(review["blockers"], review)

    def test_cny_17_with_separate_vat_needs_two_confirmations(self):
        self.seed(paid=False)
        with self.sql() as c:
            fees._ledger(c, "payment", "supplier_cny_payment", "supplier_payment_out", 1000, 11000)
            for index, category in enumerate((TRANSFER, CONTROL, "currency_control_vat"), start=1):
                key = "cny-" + str(index)
                fees._ledger(c, key, "bank_fee", "transfer_fee", index, 11 * index)
                fees._fee(c, key, index, currency="CNY")
                row = facts.bank_row(category, key, index, "payment", code="17", currency="CNY", number=str(500 + index))
                row["cny_ledger_natural_key"] = key
                c.execute(f"UPDATE {LINES} SET category=?,raw_json=? WHERE line_id=?", (category, json.dumps(row), key))
                c.execute("""UPDATE sheet_vitrina_v1_supplier_bank_operation_assignments SET raw_json=?
                          WHERE semantic_operation_id=?""", (json.dumps(row), key))
        plan = self.plan()
        self.assertEqual(plan["status"], "review", self.item("bank"))
        self.assertEqual(len(facts.decisions(plan)), 2)
        self.assertEqual(self.amount(self.preview()), 12566)
        with self.sql() as c:
            self.change(c, key="cny-2", vat_semantics="vat_included")
        self.assertEqual(self.item("bank")["status"], "blocked")

    def test_combined_route_and_partial_shipment_need_one_scoped_decision(self):
        self.seed()
        with self.sql(changed=True) as c:
            c.execute(f"UPDATE {DOCS} SET route='Guangzhou -> Пограничный' WHERE document_number='L0'")
            c.execute(f"UPDATE {DOCS} SET parse_status='excluded' WHERE document_number='L1'")
        plan = self.plan()
        self.assertEqual(plan["status"], "review", self.item("logistics"))
        self.assertEqual([d["action"] for d in facts.decisions(plan)], ["combined"])
        self.assert_rejected(lambda: self.preview(checklist_decisions=[]), "checklist_confirmation_required")
        result = self.preview(rows=[dict(nm_id=form.NM_ID, accepted_quantity=4, comment="Часть в пути")])
        self.assertEqual(self.amount(result), Decimal("5039.60"))
        self.assertTrue(self.ui.confirm_document(result["request_id"])["acceptance"]["physical_applied"])
        summary = self.ui.china_acceptance_form(SID, history=True)["receipt_summary"]
        self.assertEqual((summary["accepted_quantity"], summary["expected_quantity"]), (4, 10))
        self.assertEqual(Decimal(summary["canonical_total_rub"]), Decimal("5039.60"))

    def test_tampered_decision_in_saved_preview_cannot_be_signed(self):
        self.seed()
        with self.sql() as c:
            self.change(c, operation_code="17")
        result = self.preview()
        with self.sql() as c:
            c.execute(f"""UPDATE {REQUESTS_TABLE} SET preview_manifest_json=json_set(
                preview_manifest_json,'$.checklist.decisions[0].comment','замена') WHERE request_id=?""", (result["request_id"],))
        self.assert_rejected(lambda: self.ui.confirm_document(result["request_id"]), "supplier_source_revision_changed")
        self.assert_no_post()

    def test_customs_and_packing_drift_never_post(self):
        self.seed()
        preview = self.preview()
        with self.sql() as c:
            c.execute(f"UPDATE {DOCS} SET normalized_parse_json=json_set(normalized_parse_json,'$.total_quantity',11) WHERE document_type='packing_list'")
        self.assertEqual(self.item("packing")["status"], "blocked")
        self.assert_rejected(lambda: self.ui.confirm_document(preview["request_id"]), "supplier_source_revision_changed")
        with self.sql() as c:
            c.execute(f"UPDATE {DOCS} SET normalized_parse_json=json_remove(normalized_parse_json,'$.import_duty_2010_rub') WHERE document_type='customs_declaration'")
        self.assertIn("2010", self.item("customs")["messages"][0])
        self.assert_no_post()

    def test_duplicate_payment_across_orders_changes_revision_and_blocks_confirm(self):
        self.seed()
        with self.sql() as c:
            c.execute(f"UPDATE {PAYMENTS} SET document_number='27',file_sha256=? WHERE document_id=?", ("a"*64, ANCHOR))
        before = self.read()["source_revision"]
        preview = self.preview()
        with self.sql() as c:
            c.execute(f"""INSERT INTO {PAYMENTS}(document_id,source_order_id,document_type,source,natural_key,
                uploaded_at,created_at,updated_at,operation_date,status,currency,cny_amount,document_number,file_sha256)
                SELECT 'other','different',document_type,source,'other',uploaded_at,created_at,updated_at,
                       operation_date,status,currency,cny_amount,document_number,? FROM {PAYMENTS} WHERE document_id=?""", ("b"*64, ANCHOR))
        self.assertNotEqual(before, self.read()["source_revision"])
        self.assertEqual(self.item("settlement")["status"], "blocked")
        self.assert_rejected(lambda: self.ui.confirm_document(preview["request_id"]), "supplier_source_revision_changed")
        with self.sql() as c:
            c.execute(f"UPDATE {PAYMENTS} SET document_number='28', file_sha256=? WHERE document_id='other'", ("sha256:"+"a"*64,))
        self.assertEqual(self.item("settlement")["status"], "blocked")
        with self.sql() as c:
            c.execute(f"UPDATE {PAYMENTS} SET status='excluded' WHERE document_id='other'")
        self.assertEqual(before, self.read()["source_revision"])
        self.assert_no_post()


if __name__ == "__main__":
    main()
