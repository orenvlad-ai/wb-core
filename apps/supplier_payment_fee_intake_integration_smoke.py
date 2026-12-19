"""Exercise a real statement import, physical receipt and the scheduled supplier queue on one disposable store."""
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps import supplier_payment_fees_apply_smoke as fees
from apps import warehouse_ff_acceptance_form_smoke as form
from packages.application import operator_supplier_financial as financial
from packages.application import operator_supplier_processing as processing
from packages.application import operator_warehouse_documents as warehouse
from packages.application import supplier_preparation_intents as intents
from packages.application.operator_supplier_shipments import readonly
from packages.application.warehouse_functional_lock import warehouse_functional_job_lock
from packages.application.wb_supplies import WbSuppliesBlock


class FeeAndIntake(fees.FeeFixture):
    seed_payment = fees.Fees.seed_payment

    def setUp(self):
        self.enterContext(patch.object(form, "SHIPMENT", "INV-1"))
        extract = fees.fixture.extract
        def statement(data, filename):
            text, details, warnings = extract(data, filename)
            return (text.replace("Документ № RUBFEE-1", "100201 02").replace(
                "комиссия банка", "комиссия за перевод"), details, warnings)
        self.enterContext(patch.object(fees.fixture, "extract", statement))
        with patch.object(fees.fixture, "seed", self.seed):
            super().setUp()

    def seed(self, root):
        rt, self.surface = form._fixture(root.parent, with_payment=False)
        detail = rt.load_supplier_shipment(form.SHIPMENT)
        header = dict(detail["header"], invoice_no=form.SHIPMENT, invoice_date="2026-05-01",
                      contract_date="2026-05-01", supplier_name="TEST SUPPLIER LTD",
                      customer_name="TEST CUSTOMER", product_amount_total=100, extras_amount_total=0,
                      invoice_amount_total=100, declared_invoice_total=100)
        line = dict(detail["lines"][0], unit_price=10, amount=100, invoice_price_yuan_snapshot=10,
                    reference_purchase_price_yuan_snapshot=10)
        rt.save_supplier_shipment(header=header, lines=[line])
        with closing(fees._connect(rt.db_path)) as conn:
            form.evidence.documents(conn, form.SHIPMENT)
            conn.execute("""UPDATE sheet_vitrina_v1_supplier_shipments
                SET cny_payment_currency_rub_cost='', cny_bank_fee_rub='', cny_calculation_status=''
                WHERE shipment_id=?""", (form.SHIPMENT,))
            conn.commit()
        entry = fees.fixture.RegistryUploadHttpEntrypoint(runtime_dir=rt.runtime_dir, runtime=rt)
        entry.cny_ledger_block.pdf_text_extractor = fees.fixture.extract
        entry.supplier_financial_documents_block.pdf_text_extractor = fees.fixture.extract
        return rt, entry

    def prepare(self):
        with warehouse_functional_job_lock(self.rt.runtime_dir):
            result = WbSuppliesBlock(runtime=self.rt).reconcile_functional_ff_state()
        return result["supplier_preparation"]

    def replay(self):
        with warehouse_functional_job_lock(self.rt.runtime_dir):
            warehouse.drain(self.rt, timestamp_factory=lambda: form.NOW)

    def scenario(self, *, quantity, prepare_first):
        sid, ui = form.SHIPMENT, self.surface
        self.assertEqual(ui.china_acceptance_form(sid)["checklist"]["status"], "review")
        with self.assertRaises(form.FfPoolSurfaceError) as blocked:
            ui.supplier_shipment_source(sid)
        self.assertEqual(blocked.exception.code, "supplier_bank_fee_incomplete")
        receipt = self.run_action("apply", self.run_action("preview"))["readback"]
        self.assertEqual(receipt["state"], "applied")
        self.assertIsNone(financial._IMPORT_CHECK.get())
        source = ui.china_acceptance_form(sid)
        self.assertEqual(source["bank_fee_status"], "confirmed")
        payload = form._payload(ui)
        payload["rows"] = [dict(nm_id=form.NM_ID, accepted_quantity=quantity, comment="verified")]
        preview = ui.accept_china_form(payload, actor="operator")
        request_id = preview["request_id"]
        # 100 CNY x 10 RUB/CNY + 1000 RUB freight + 500 RUB duty + 0.01 RUB bank fee.
        expected = (Decimal("2500.01") * quantity / 10).quantize(Decimal("0.01"), rounding="ROUND_HALF_UP")
        norm = preview["preview"]["summary"]["capital_normalization"]
        self.assertEqual(Decimal(norm["canonical_total_rub"]), expected)
        with self.assertRaises(form.FfPoolSurfaceError) as wrong_route:
            ui.confirm_document(request_id, overhead_confirmation_guard=lambda *_: self.fail("wrong route"))
        self.assertEqual(wrong_route.exception.code, "overhead_request_required")
        attempts = [self.prepare()] if prepare_first else []
        posted = ui.confirm_document(request_id)
        self.assertTrue(posted["acceptance"]["physical_applied"], posted["acceptance"])
        attempts.append(self.prepare())
        self.replay()
        self.assertEqual(ui.confirm_document(request_id)["document"], posted["document"])
        attempts.append(self.prepare())
        self.replay()
        attempts.append(self.prepare())
        final = self.run_action("readback")["readback"]
        self.assertEqual((final["state"], final["document_id"]), ("applied", receipt["document_id"]))
        self.assertEqual(len(self.rt.list_supplier_bank_operation_assignments()), 1)
        with closing(readonly(self.rt.db_path)) as conn:
            stock = conn.execute("""SELECT quantity_delta, json_extract(line.raw_json, '$.cost_snapshot.capital_delta_rub')
                FROM sheet_vitrina_v1_ff_stock_operation_lines line
                JOIN sheet_vitrina_v1_ff_stock_operations receipt USING(operation_id)
                WHERE receipt.source_object_id=?""", (sid,)).fetchall()
            layer = conn.execute("""SELECT qty, line_total_cost_rub FROM sheet_vitrina_v1_supplier_ff_cost_layer_lines
                WHERE supplier_shipment_id=?""", (sid,)).fetchall()
            for rows in (stock, layer):
                self.assertEqual([(r[0], Decimal(str(r[1]))) for r in rows], [(quantity, expected)])
            intent = conn.execute(f"SELECT * FROM {intents.TABLE} WHERE shipment_id=?", (sid,)).fetchone()
            self.assertEqual([stage["status"] for stage in attempts],
                             ["queued"] + ["no_op"] * (len(attempts) - 1),
                             [[r.get("error") for r in stage["requests"]] for stage in attempts])
            self.assertEqual(intent["status"], "delivered")
            self.assertTrue(intent["queue_id"])
            coverage = json.loads(intent["document_coverage_json"])
            self.assertEqual(coverage[receipt["document_id"]]["queue_id"], intent["queue_id"])

            # The publisher resolves the immutable fee operation by its original supplier queue.
            scope = conn.execute(f"""SELECT operation_id FROM {financial.SCOPES}
                WHERE parent_operation_id=? AND shipment_id=? AND intent_kind='supplier'""",
                (receipt["financial_operation"], sid)).fetchall()
            self.assertEqual(len(scope), 1)
            operation = processing.operation(conn, scope[0][0])
            self.assertTrue(processing.current(conn, operation), "fee operation lost after physical receipt")
            self.assertFalse(processing.superseded(conn, operation))
            queue = conn.execute(f"SELECT * FROM {processing.QUEUE} WHERE queue_id=?", (intent["queue_id"],)).fetchone()
            bound = operation["intent"]
            self.assertEqual(queue["source_revision"], f"supplier-preparation:{bound['revision']}:{bound['source_fingerprint']}")
            for field in ("affected_nm_ids_json", "effective_date"):
                self.assertEqual(queue[field], bound[field])

    def test_probable_match_with_wrong_purpose_cannot_enter_cost(self):
        block = self.entry.supplier_financial_documents_block
        original = block.pdf_text_extractor
        def wrong_amount(data, filename):
            text, details, warnings = original(data, filename)
            return text.replace("100.00 CNY", "250.00 CNY"), details, warnings
        self.enterContext(patch.object(block, "pdf_text_extractor", wrong_amount))
        statement = self.payments.statement(self.request["payment_id"], block,
            body=b"%PDF-1.4 synthetic small-rub mismatch", filename="wrong-purpose.pdf")
        self.entry.handle_supplier_financial_document_confirm_import_request(
            statement["bank_order_id"], statement["document_id"],
            selected_operation_ids=[statement["groups"][0]["logical_fee_id"]],
            expected_source_sha256=statement["source_sha256"], expected_target_revision=statement["target_revision"])
        self.assertEqual(len(self.rt.list_supplier_bank_operation_assignments()), 1)
        plan = self.surface.china_acceptance_form(form.SHIPMENT)["checklist"]
        self.assertEqual(next(i for i in plan["items"] if i["key"] == "bank")["status"], "blocked")
        with self.assertRaises(form.FfPoolSurfaceError):
            self.surface.accept_china_form(form._payload(self.surface), actor="operator")

    def test_statement_then_full_receipt_then_cycle(self):
        self.scenario(quantity=10, prepare_first=False)

    def test_statement_then_partial_receipt_then_cycle(self):
        self.scenario(quantity=4, prepare_first=False)

    def test_cycle_before_confirmation(self):
        self.scenario(quantity=10, prepare_first=True)


if __name__ == "__main__":
    unittest.main()
