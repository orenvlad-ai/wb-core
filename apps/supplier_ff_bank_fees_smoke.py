"""Check invoice-level bank amounts and the China receipt boundary in disposable stores."""

from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps import warehouse_ff_acceptance_form_smoke as guided
from apps import supplier_ff_checklist_fixture as evidence
from apps import supplier_payment_advance_smoke as advance
from apps import supplier_payment_distribution_smoke as split
from packages.application import operator_warehouse_documents as operations
from packages.application import supplier_preparation_intents as intents
from packages.application.supplier_preparation_intents import drain_supplier_preparation_intents
from packages.application.ff_pool_surfaces import FfPoolSurfaceError
from packages.application.our_wb_costs import OurWbCostBlock
from packages.application.supplier_financial_documents import supplier_payment_fee_fingerprint
from packages.application.warehouse_functional_lock import warehouse_functional_job_lock


def _ledger(conn, doc_id, doc_type, kind, cny, rub):
    conn.execute("""INSERT INTO sheet_vitrina_v1_cny_documents(
        document_id,source_order_id,document_type,source,natural_key,uploaded_at,created_at,updated_at,
        operation_date,status,currency,cny_amount) VALUES(?,?,?,'test',?,?,?,?,?,'posted','CNY',?)""",
        (doc_id, guided.SHIPMENT, doc_type, doc_id, guided.NOW, guided.NOW, guided.NOW, guided.SOURCE_DAY, str(cny)))
    conn.execute("""INSERT INTO sheet_vitrina_v1_cny_ledger_operations(
        operation_id,source_document_id,source_order_id,operation_type,operation_date,sequence_key,
        cny_delta,rub_value_delta,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,'posted',?,?)""",
        ("op-" + doc_id, doc_id, guided.SHIPMENT, kind, guided.SOURCE_DAY, doc_id,
         str(-cny), str(-rub), guided.NOW, guided.NOW))


def _fee(conn, key, amount, *, currency="RUB", shipment=guided.SHIPMENT, anchor="payment"):
    factory, conn.row_factory = conn.row_factory, sqlite3.Row
    before = intents.begin_source_change(conn, [shipment])
    category = "bank_transfer_fee" if currency == "CNY" else "currency_control_fee"
    row = evidence.bank_row(category, key, amount, anchor, currency=currency, number="102" if currency == "CNY" else "103")
    if currency == "CNY":
        row["cny_ledger_natural_key"] = "transfer"
    payload = json.dumps(row)
    conn.execute("""INSERT INTO sheet_vitrina_v1_supplier_financial_documents(
        document_id,supplier_order_id,document_type,original_filename,stored_file_path,file_content_type,
        file_sha256,uploaded_at,updated_at,parse_status) VALUES(?,?,'bank_fee_statement','synthetic',
        'mock','application/pdf',?,?,?,'confirmed')""", (key, shipment, key, guided.NOW, guided.NOW))
    conn.execute("""INSERT INTO sheet_vitrina_v1_supplier_financial_expense_lines(
        line_id,financial_document_id,supplier_order_id,sort_order,category,amount,currency,amount_rub,status,raw_json)
        VALUES(?,?,?,1,?,?,?,?,'confirmed',?)""",
        (key, key, shipment, category, amount, currency, amount if currency == "RUB" else None, payload))
    conn.execute("""INSERT INTO sheet_vitrina_v1_supplier_bank_operation_assignments
        (semantic_operation_id,source_sha256,logical_fee_id,supplier_order_id,financial_document_id,assigned_at,raw_json)
        VALUES(?,?,?,?,?,?,?)""", (key, key, key, shipment, key, guided.NOW, payload))
    intents.finish_source_change(conn, before)
    conn.row_factory = factory


def _paid(conn):
    _ledger(conn, "payment", "supplier_cny_payment", "supplier_payment_out", 1000, 11000)
    _ledger(conn, "transfer", "bank_fee", "transfer_fee", 2, 22)
    _fee(conn, "statement-cny", 2, currency="CNY")
    _fee(conn, "statement-rub", 18)
    conn.execute("UPDATE sheet_vitrina_v1_supplier_shipments SET cny_bank_fee_rub='22',cny_paid_amount='1000' WHERE shipment_id=?",
                 (guided.SHIPMENT,))


def _zero(conn, shipment, anchor):
    conn.row_factory = sqlite3.Row
    payment = dict(conn.execute("SELECT * FROM sheet_vitrina_v1_cny_documents WHERE document_id=?", (anchor,)).fetchone())
    conn.execute("""INSERT INTO sheet_vitrina_v1_supplier_payment_fee_confirmations(
        confirmation_id,supplier_order_id,payment_document_id,payment_fingerprint,confirmation_type,status,reason,
        actor,created_at,updated_at) VALUES(?,?,?,?,'zero_fee','active','checked','operator',?,?)""",
        (anchor, shipment, anchor, supplier_payment_fee_fingerprint(payment), guided.NOW, guided.NOW))


def _drain(runtime):
    with warehouse_functional_job_lock(runtime.runtime_dir):
        operations.drain(runtime, timestamp_factory=lambda: guided.NOW)


class BankFees(TestCase):
    def _fixture(self, *, with_payment=False):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        runtime, surface = guided._fixture(Path(directory.name), with_payment=with_payment)
        return runtime, surface, OurWbCostBlock(runtime=runtime, timestamp_factory=lambda: guided.NOW)

    def _assert_not_posted(self, rt):
        with sqlite3.connect(rt.db_path) as conn:
            self.assertFalse(conn.execute("""SELECT 1 FROM sheet_vitrina_v1_ff_stock_operations
                WHERE source_object_id=?""", (guided.SHIPMENT,)).fetchone())
            self.assertFalse(conn.execute("""SELECT 1 FROM sheet_vitrina_v1_supplier_ff_cost_layers
                WHERE supplier_shipment_id=?""", (guided.SHIPMENT,)).fetchone())
            self.assertFalse(conn.execute("""SELECT 1 FROM sheet_vitrina_v1_ff_pool_documents
                WHERE source_id=?""", (guided.SHIPMENT,)).fetchone())

    def _assert_receipt(self, rt, surface, expected):
        preview = surface.accept_china_form(guided._payload(surface), actor="operator")
        self.assertEqual(D(preview["preview"]["summary"]["capital_normalization"]["canonical_total_rub"]), expected)
        request = preview["request_id"]
        result = surface.confirm_document(request)
        self.assertTrue(result["acceptance"]["physical_applied"], result)
        _drain(rt)
        self.assertEqual(surface.confirm_document(request)["document"], result["document"])
        _drain(rt)
        with sqlite3.connect(rt.db_path) as conn:
            self.assertEqual(conn.execute("""SELECT qty, line_total_cost_rub FROM sheet_vitrina_v1_supplier_ff_cost_layer_lines
                WHERE supplier_shipment_id=?""", (guided.SHIPMENT,)).fetchall(), [(10, expected)])
            amounts = conn.execute("""SELECT json_extract(line.raw_json,'$.cost_snapshot.capital_delta_rub')
                FROM sheet_vitrina_v1_ff_stock_operation_lines line JOIN sheet_vitrina_v1_ff_stock_operations receipt
                USING(operation_id) WHERE receipt.source_object_id=?""", (guided.SHIPMENT,)).fetchall()
            self.assertEqual([D(row[0]) for row in amounts], [expected])

    def test_same_sku_two_prices_cannot_double_the_receipt(self):
        rt, surface, costs = self._fixture()
        with sqlite3.connect(rt.db_path) as conn:
            _paid(conn)
        payload = guided._payload(surface)
        detail = rt.load_supplier_shipment(guided.SHIPMENT)
        first = dict(detail["lines"][0], qty=5, amount=225, unit_price=45)
        second = dict(first, line_id="second", amount=675, unit_price=135, sort_order=2)
        rt.save_supplier_shipment(header=detail["header"], lines=[first, second])
        preview = costs.preview_supplier_ff_cost_layer(guided.SHIPMENT)
        self.assertEqual([row["line_total_cost_rub"] for row in preview["lines"]], [3785, 8755])
        self.assertEqual(preview["weighted_avg_ff_unit_cost_rub"], 1254)
        self.assertEqual(D(preview["source_status"]["bank_fee"]["accepted_rub"]), 40)
        for _ in range(2):
            with self.assertRaises(FfPoolSurfaceError) as error:
                surface.accept_china_form(payload, actor="operator")
            self.assertEqual(error.exception.code, "ambiguous_supplier_cost_rows")
        self._assert_not_posted(rt)

    def test_no_journal_blocks_cash_header_and_approximation(self):
        rt, surface, costs = self._fixture()
        for blank in (False, True):
            if blank:
                with sqlite3.connect(rt.db_path) as conn:
                    conn.execute("""UPDATE sheet_vitrina_v1_supplier_shipments SET cny_payment_currency_rub_cost='',
                        cny_paid_amount='',cny_bank_fee_rub='',approx_yuan_rate=11 WHERE shipment_id=?""", (guided.SHIPMENT,))
            preview = costs.preview_supplier_ff_cost_layer(guided.SHIPMENT)
            self.assertEqual(preview["component_status"]["bank_fee_rub"], "missing")
            self.assertIn("supplier_bank_fee_incomplete", preview["source_status"]["missing_reasons"])
            self.assertEqual(surface.china_acceptance_form(guided.SHIPMENT)["checklist"]["status"], "blocked")
            with self.assertRaises(FfPoolSurfaceError) as error:
                surface.supplier_shipment_source(guided.SHIPMENT)
            self.assertEqual(error.exception.code, "supplier_bank_fee_incomplete")
        self._assert_not_posted(rt)

    def test_surplus_cannot_manufacture_more_bank_charges(self):
        from packages.application.ff_pool_documents import _assert_supplier_quantities, FfPoolDocumentError

        rt, surface, costs = self._fixture()
        with sqlite3.connect(rt.db_path) as conn:
            _paid(conn)
        payload = guided._payload(surface)
        payload["rows"] = [dict(nm_id=guided.NM_ID, accepted_quantity=11, comment="surplus")]
        with self.assertRaises(FfPoolSurfaceError) as error:
            surface.accept_china_form(payload, actor="operator")
        self.assertEqual(error.exception.code, "supplier_receipt_surplus")
        with self.assertRaises(ValueError):
            costs.preview_supplier_ff_cost_layer(guided.SHIPMENT, accepted_quantities_by_nm={guided.NM_ID: 11})
        from io import BytesIO
        from openpyxl import load_workbook
        from packages.application.ff_pool_documents_xlsx import (
            CHINA_SHEET, XLSX_CONTENT_TYPE, FfPoolXlsxError, parse_china_acceptance_workbook,
        )
        template, filename = surface.china_template(guided.SHIPMENT, facility_id=guided.FACILITY)
        book = load_workbook(BytesIO(template))
        book[CHINA_SHEET]["E6"] = 11
        book[CHINA_SHEET]["H6"] = 11
        buffer = BytesIO()
        book.save(buffer)
        _, lines, revision = surface.supplier_shipment_source(guided.SHIPMENT, checklist={}, inspect_only=True)
        with self.assertRaises(FfPoolXlsxError) as invalid:
            parse_china_acceptance_workbook(
                buffer.getvalue(), filename=filename, content_type=XLSX_CONTENT_TYPE,
                facilities=surface.china_acceptance_form(guided.SHIPMENT)["facilities"],
                shipment_lines=lines, source_revision=revision,
            )
        self.assertEqual(invalid.exception.details[0]["code"], "supplier_receipt_surplus")
        for expected in (10, 11):
            with self.assertRaises(FfPoolDocumentError):
                _assert_supplier_quantities({"allocations": [dict(payload["rows"][0], expected_quantity=expected)]}, lines)
        self._assert_not_posted(rt)

    def test_revalued_payment_overrides_obsolete_cash_header(self):
        rt, surface, costs = self._fixture()
        with sqlite3.connect(rt.db_path) as conn:
            _paid(conn)
            conn.execute("UPDATE sheet_vitrina_v1_cny_ledger_operations SET rub_value_delta='-11001' WHERE operation_type='supplier_payment_out'")
        status = costs.preview_supplier_ff_cost_layer(guided.SHIPMENT)["source_status"]
        self.assertEqual(status["payment_header_rub"], 11000)
        self.assertEqual(D(status["bank_fee"]["payment_total_rub"]), 11001)
        self._assert_receipt(rt, surface, 12541)

    def test_currency_evidence_per_invoice_line(self):
        rt, surface, costs = self._fixture()
        with sqlite3.connect(rt.db_path) as conn:
            _paid(conn)
        self.assertEqual(D(surface.supplier_shipment_source(guided.SHIPMENT)[1][0]["capital_rub"]), 12540)
        detail = rt.load_supplier_shipment(guided.SHIPMENT)
        first = dict(detail["lines"][0], qty=5, amount=225, unit_price=45)
        second = dict(first, line_id="second", internal_nm_id=guided.NM_ID + 1, amount=675, unit_price=135, sort_order=2)
        rt.save_supplier_shipment(header=detail["header"], lines=[first, second])
        preview = costs.preview_supplier_ff_cost_layer(guided.SHIPMENT)
        proof = preview["source_status"]["bank_fee"]
        self.assertEqual(proof["status"], "confirmed", proof)
        self.assertEqual([D(proof["by_line_rub"][line["line_id"]]) for line in (first, second)], [10, 30])
        self.assertEqual([line["line_total_cost_rub"] for line in preview["lines"]], [3785, 8755])
        self.assertEqual(preview["reconciliation_status"], "ok")

    def test_missing_zero_conflicts_and_unvalued_cny(self):
        rt, surface, costs = self._fixture()
        with sqlite3.connect(rt.db_path) as conn:
            _ledger(conn, "payment", "supplier_cny_payment", "supplier_payment_out", 1000, 11000)
        self.assertEqual(surface.china_acceptance_form(guided.SHIPMENT)["checklist"]["status"], "review")
        with self.assertRaises(FfPoolSurfaceError) as failure:
            surface.supplier_shipment_source(guided.SHIPMENT)
        self.assertEqual(failure.exception.code, "supplier_bank_fee_incomplete")
        with sqlite3.connect(rt.db_path) as conn:
            _zero(conn, guided.SHIPMENT, "payment")
        preview = costs.preview_supplier_ff_cost_layer(guided.SHIPMENT)
        self.assertEqual(preview["component_status"]["bank_fee_rub"], "confirmed_zero")
        self.assertEqual(D(surface.supplier_shipment_source(guided.SHIPMENT)[1][0]["capital_rub"]), 12500)
        with sqlite3.connect(rt.db_path) as conn:
            _fee(conn, "statement-cny", 2, currency="CNY")
            _ledger(conn, "transfer", "bank_fee", "transfer_fee", 2, 0)
        self.assertEqual(surface.china_acceptance_form(guided.SHIPMENT)["checklist"]["status"], "blocked")
        with self.assertRaises(FfPoolSurfaceError):
            surface.supplier_shipment_source(guided.SHIPMENT)
        with sqlite3.connect(rt.db_path) as conn:
            conn.execute("UPDATE sheet_vitrina_v1_cny_ledger_operations SET rub_value_delta='-22' WHERE operation_type='transfer_fee'")
            _fee(conn, "statement-rub", 18)
            _fee(conn, "rescan", 18)
            conn.execute("UPDATE sheet_vitrina_v1_supplier_financial_expense_lines SET raw_json=(SELECT raw_json FROM sheet_vitrina_v1_supplier_financial_expense_lines WHERE line_id='statement-rub') WHERE line_id='rescan'")
        self.assertEqual(surface.china_acceptance_form(guided.SHIPMENT)["checklist"]["status"], "blocked")
        with self.assertRaises(FfPoolSurfaceError) as error:
            surface.supplier_shipment_source(guided.SHIPMENT)
        self.assertIn("duplicate_fee_operation", error.exception.details["blockers"])

    def test_revaluation_between_preview_and_physical_post(self):
        rt, surface, _ = self._fixture()
        with sqlite3.connect(rt.db_path) as conn:
            _paid(conn)
        payload = guided._payload(surface)
        with sqlite3.connect(rt.db_path) as conn:
            conn.execute("UPDATE sheet_vitrina_v1_cny_ledger_operations SET rub_value_delta='-21' WHERE operation_type='transfer_fee'")
        with self.assertRaises(FfPoolSurfaceError) as stale:
            surface.accept_china_form(payload, actor="operator")
        self.assertEqual(stale.exception.code, "supplier_source_revision_changed")
        preview = surface.accept_china_form(guided._payload(surface), actor="operator")
        with patch.object(operations, "try_post"):
            surface.confirm_document(preview["request_id"])
        with sqlite3.connect(rt.db_path) as conn:
            conn.execute("UPDATE sheet_vitrina_v1_supplier_bank_operation_assignments SET raw_json=json_set(raw_json,'$.confidence','weak')")
        _drain(rt)
        receipt = operations.read_acceptance(rt.db_path, preview["request_id"])
        self.assertFalse(receipt["physical_applied"])
        self.assertEqual(receipt["reason_code"], "supplier_source_revision_changed")

    def test_preparation_keeps_one_admission_across_receipt_and_storno(self):
        from packages.application.ff_pool_documents import DocumentIdentity, FfPoolDocumentService

        shipment = guided.SHIPMENT
        for phase in ("pending", "interrupted", "delivered"):
            with self.subTest(phase=phase):
                rt, surface, _ = self._fixture(with_payment=True)

                def snapshot():
                    with sqlite3.connect(rt.db_path) as conn:
                        conn.row_factory = sqlite3.Row
                        current = intents.receipt_intent(conn, shipment)
                        self.assertTrue(intents._request_source_matches(conn, current))
                        return current

                def prepare(**kwargs):
                    return drain_supplier_preparation_intents(rt, shipment_ids=[shipment], **kwargs)["status"]

                def interrupt(stage, _request):
                    if stage == "before_ack":
                        raise RuntimeError("synthetic failure before acknowledgement")

                original = snapshot()
                bank = shipment + "_bank"
                self.assertIn(bank, json.loads(original["document_ids_json"]))
                if phase == "interrupted":
                    self.assertEqual(prepare(inject_failure=interrupt), "pending")
                    self.assertTrue(snapshot()["prepared_at"])
                if phase == "delivered":
                    self.assertEqual(prepare(), "queued")
                before = snapshot()
                preview = surface.accept_china_form(guided._payload(surface), actor="operator")
                posted = surface.confirm_document(preview["request_id"])
                self.assertTrue(posted["acceptance"]["physical_applied"])
                _drain(rt)
                self.assertEqual(surface.confirm_document(preview["request_id"])["document"], posted["document"])
                actual = snapshot()
                for key in ("revision", "source_fingerprint", "document_ids_json", "affected_nm_ids_json", "effective_date"):
                    self.assertEqual(actual[key], original[key])
                if phase == "delivered":
                    self.assertEqual(actual, before)
                else:
                    self.assertEqual(actual["status"], "pending")
                    self.assertIsNone(actual["prepared_at"])
                    self.assertIsNone(actual["error"])
                    self.assertIsNone(intents.ensure_explicit_document_continuation(rt, shipment, bank))
                    self.assertEqual(prepare(), "queued")
                delivered = snapshot()
                self.assertEqual(delivered["revision"], original["revision"])
                self.assertTrue(delivered["queue_id"])
                self.assertEqual(intents.ensure_explicit_document_continuation(rt, shipment, bank)["queue_id"], delivered["queue_id"])
                self.assertEqual(prepare(), "no_op")
                with sqlite3.connect(rt.db_path) as conn:
                    conn.row_factory = sqlite3.Row
                    for field, value in (("order_status", "in_transit"), ("actual_ff_acceptance_date", None), ("invoice_no", "other")):
                        conn.execute(f"UPDATE sheet_vitrina_v1_supplier_shipments SET {field}=? WHERE shipment_id=?", (value, shipment))
                        self.assertFalse(intents._request_source_matches(conn, delivered))
                        conn.rollback()
                if phase == "pending":
                    service = FfPoolDocumentService(db_path=rt.db_path, runtime_dir=rt.runtime_dir,
                        timestamp_factory=lambda: guided.NOW, resume=False, bootstrap=False)
                    target = posted["document"]["document_id"]
                    identity = DocumentIdentity(request_id="receipt:recover", source_system="operator_ui",
                        source_type="guided_acceptance_recovery", source_id=target, source_revision="sha256:" + "e" * 64,
                        idempotency_epoch=1, actor="operator", business_date=guided.SOURCE_DAY)
                    undo = service.accept_preview(identity=identity, document_kind="storno", manifest={"target_document_id": target})
                    self.assertEqual(service.post(undo["request_id"])["state"], "complete")
                    self.assertEqual(snapshot(), delivered)
                    self.assertEqual(intents.ensure_explicit_document_continuation(rt, shipment, bank)["queue_id"], delivered["queue_id"])
                    self.assertEqual(prepare(), "no_op")

    def test_preparation_rejects_unrelated_changes_and_rolls_back_the_receipt(self):
        rt, surface, _ = self._fixture(with_payment=True)
        preview = surface.accept_china_form(guided._payload(surface), actor="operator")
        with sqlite3.connect(rt.db_path) as conn:
            conn.row_factory = sqlite3.Row
            before = intents.receipt_intent(conn, guided.SHIPMENT)
            conn.execute("""CREATE TRIGGER alter_source AFTER UPDATE OF actual_ff_acceptance_date
                ON sheet_vitrina_v1_supplier_shipments BEGIN
                    UPDATE sheet_vitrina_v1_supplier_shipments SET invoice_no='unrelated' WHERE shipment_id=NEW.shipment_id;
                END""")
        receipt = surface.confirm_document(preview["request_id"])["acceptance"]
        self.assertFalse(receipt["physical_applied"], receipt)
        self.assertEqual(receipt["reason_code"], "supplier_source_revision_changed")
        with sqlite3.connect(rt.db_path) as conn:
            conn.row_factory = sqlite3.Row
            self.assertEqual(intents.receipt_intent(conn, guided.SHIPMENT), before)
            self.assertTrue(intents._request_source_matches(conn, before))
        self._assert_not_posted(rt)

    def test_change_after_preflight_is_rejected_inside_writer(self):
        from packages.application.ff_pool_documents import WarehouseRecoveryRegistry

        rt, surface, _ = self._fixture()
        with sqlite3.connect(rt.db_path) as conn:
            _paid(conn)
        preview = surface.accept_china_form(guided._payload(surface), actor="operator")
        original = WarehouseRecoveryRegistry.prepare_t1

        def change_fee(registry, **kwargs):
            recovery = original(registry, **kwargs)
            with sqlite3.connect(rt.db_path) as conn:
                conn.execute("UPDATE sheet_vitrina_v1_cny_ledger_operations SET rub_value_delta='-28' WHERE operation_type='transfer_fee'")
            return recovery

        with patch.object(WarehouseRecoveryRegistry, "prepare_t1", change_fee):
            receipt = surface.confirm_document(preview["request_id"])["acceptance"]
        self.assertFalse(receipt["physical_applied"], receipt)
        self.assertEqual(receipt["reason_code"], "supplier_source_revision_changed")
        with sqlite3.connect(rt.db_path) as conn:
            self.assertFalse(conn.execute("""SELECT 1 FROM sheet_vitrina_v1_ff_stock_operations
                WHERE source_object_id=?""", (guided.SHIPMENT,)).fetchone())

    def test_late_charges_do_not_replace_or_repost(self):
        rt, surface, costs = self._fixture()
        with sqlite3.connect(rt.db_path) as conn:
            _paid(conn)
        preview = surface.accept_china_form(guided._payload(surface), actor="operator")
        request_id = preview["request_id"]
        self.assertEqual(D(preview["preview"]["summary"]["capital_normalization"]["canonical_total_rub"]), 12540)
        posted = surface.confirm_document(request_id)
        self.assertTrue(posted["acceptance"]["physical_applied"])
        with self.assertRaisesRegex(ValueError, "differs from the posted receipt"):
            costs.materialize_supplier_ff_cost_layer(
                guided.SHIPMENT, accepted_quantities_by_nm={guided.NM_ID: 10},
                accepted_capital_cents_by_nm={guided.NM_ID: 1254001},
            )
        with sqlite3.connect(rt.db_path) as conn:
            _fee(conn, "late", 75)
        self.assertEqual(costs.materialize_supplier_ff_cost_layer(guided.SHIPMENT)["status"], "awaiting_guided_replay")
        _drain(rt)
        with sqlite3.connect(rt.db_path) as conn:
            conn.execute("UPDATE sheet_vitrina_v1_supplier_financial_expense_lines SET amount_rub=1500 WHERE category='logistics'")
        for _ in range(2):
            result = costs.materialize_supplier_ff_cost_layer(guided.SHIPMENT)
            self.assertFalse(result["materialized"])
            review = result["receipt_review"]
            self.assertEqual(review["reason"], "late_supplier_cost_change")
            self.assertEqual([D(review[k]) for k in ("booked_bank_fee_rub", "current_bank_fee_rub")], [40, 115])
            self.assertEqual(surface.confirm_document(request_id)["document"], posted["document"])
        with sqlite3.connect(rt.db_path) as conn:
            layers = conn.execute("""SELECT line_total_cost_rub FROM sheet_vitrina_v1_supplier_ff_cost_layer_lines
                WHERE supplier_shipment_id=?""", (guided.SHIPMENT,)).fetchall()
            self.assertEqual(layers, [(12540,)])
            receipts = conn.execute("""SELECT json_extract(line.raw_json,'$.cost_snapshot.capital_delta_rub')
                FROM sheet_vitrina_v1_ff_stock_operation_lines line JOIN sheet_vitrina_v1_ff_stock_operations receipt
                USING(operation_id) WHERE receipt.source_object_id=?""", (guided.SHIPMENT,)).fetchall()
            self.assertEqual([D(row[0]) for row in receipts], [12540])

    def test_legacy_layer_and_late_freight(self):
        rt, surface, costs = self._fixture(with_payment=True)
        preview = surface.accept_china_form(guided._payload(surface), actor="operator")
        surface.confirm_document(preview["request_id"])
        _drain(rt)
        with sqlite3.connect(rt.db_path) as conn:
            # Simulate an old receipt that has no record of individual bank amounts.
            conn.execute("""UPDATE sheet_vitrina_v1_supplier_ff_cost_layers SET source_status_json='{}'
                WHERE supplier_shipment_id=?""", (guided.SHIPMENT,))
        doc = dict(document_id="late-shipping", supplier_order_id=guided.SHIPMENT, document_type="logistics_invoice",
                   document_date=guided.DAY, parse_status="confirmed", total_amount_rub=12, uploaded_at=guided.NOW, updated_at=guided.NOW)
        expense = dict(line_id="late-freight", amount=12, amount_rub=12, currency="RUB", category="logistics", status="confirmed")
        rt.save_supplier_financial_document(document=doc, expense_lines=[expense])
        result = drain_supplier_preparation_intents(rt, shipment_ids=[guided.SHIPMENT])
        self.assertEqual(result["status"], "queued", result)
        receipt = result["requests"][0]["supplier_ff_receipt"]
        self.assertEqual(receipt["receipt_review"]["reason"], "legacy_receipt_basis_unverified")
        self.assertFalse(receipt["materialized"])
        self.assertEqual(drain_supplier_preparation_intents(rt, shipment_ids=[guided.SHIPMENT])["status"], "no_op")
        self.assertEqual(costs.preview_supplier_ff_cost_layer(guided.SHIPMENT)["lines"][0]["line_total_cost_rub"], 12612)
        with sqlite3.connect(rt.db_path) as conn:
            self.assertEqual(conn.execute("""SELECT line_total_cost_rub FROM sheet_vitrina_v1_supplier_ff_cost_layer_lines
                WHERE supplier_shipment_id=?""", (guided.SHIPMENT,)).fetchall(), [(12600,)])
            self.assertEqual(conn.execute("""SELECT capital_rub FROM sheet_vitrina_v1_own_capital_events
                WHERE event_id LIKE 'cost_payment:financial_expense:late-shipping:%'""").fetchall(), [("12",)])

    def test_partial_quantity_and_frozen_allocation(self):
        rt, surface, costs = self._fixture()
        with sqlite3.connect(rt.db_path) as conn:
            _paid(conn)
        payload = guided._payload(surface, "split")
        payload["rows"] = [dict(nm_id=guided.NM_ID, accepted_quantity=9, quantity_fbs=6, quantity_fbo=3, comment="shortage")]
        preview = surface.accept_china_form(payload, actor="operator")
        surface.confirm_document(preview["request_id"])
        _drain(rt)
        with sqlite3.connect(rt.db_path) as conn:
            status, amount = conn.execute("""SELECT source_status_json,line_total_cost_rub
                FROM sheet_vitrina_v1_supplier_ff_cost_layer_lines JOIN sheet_vitrina_v1_supplier_ff_cost_layers
                USING(layer_id) WHERE sheet_vitrina_v1_supplier_ff_cost_layers.supplier_shipment_id=?""", (guided.SHIPMENT,)).fetchone()
        self.assertEqual(amount, 11286)
        self.assertEqual(D(json.loads(status)["bank_fee"]["accepted_rub"]), 36)
        result = costs.materialize_supplier_ff_cost_layer(guided.SHIPMENT)
        self.assertNotIn("receipt_review", result)
        self.assertFalse(result["materialized"])
        with sqlite3.connect(rt.db_path) as conn:
            conn.execute("UPDATE sheet_vitrina_v1_supplier_financial_expense_lines SET amount_rub=amount_rub+12 WHERE category='logistics'")
        review = costs.materialize_supplier_ff_cost_layer(guided.SHIPMENT)["receipt_review"]
        self.assertEqual([D(review[key]) for key in ("booked_bank_fee_rub", "current_bank_fee_rub")], [36, 36])
        self.assertEqual([D(review[key]) for key in ("booked_invoice_bank_fee_rub", "current_invoice_bank_fee_rub")], [40, 40])
        with sqlite3.connect(rt.db_path) as conn:
            _fee(conn, "another-statement", 10)
        review = costs.materialize_supplier_ff_cost_layer(guided.SHIPMENT)["receipt_review"]
        self.assertEqual([D(review[key]) for key in ("booked_bank_fee_rub", "current_bank_fee_rub")], [36, 45])
        self.assertEqual([D(review[key]) for key in ("booked_invoice_bank_fee_rub", "current_invoice_bank_fee_rub")], [40, 50])

    def test_advance_not_another_payment(self):
        with TemporaryDirectory() as directory:
            rt, ledger = advance.fixture(directory)
            advance.allocate(rt, ledger)
            with sqlite3.connect(rt.db_path) as conn:
                _zero(conn, "order", "advance")
                _fee(conn, "fee", 17, shipment="order", anchor="balance")
            preview = OurWbCostBlock(runtime=rt).preview_supplier_ff_cost_layer("order")
            proof = preview["source_status"]["bank_fee"]
            self.assertEqual(proof["status"], "confirmed", proof)
            self.assertEqual(D(proof["total_rub"]), 17)
            paid = D(rt.load_supplier_shipment("order")["header"]["cny_payment_currency_rub_cost"])
            self.assertEqual(D(str(preview["lines"][0]["line_total_cost_rub"])).quantize(D(".01")), paid + 17)

    def test_advance_credit_carries_no_new_commission(self):
        from packages.application import supplier_invoice_versions as versions
        from packages.application.supplier_invoice_settlement import commercial_totals

        for cny, rub, paid, expected in [(1000, 12000, 0, 13500), (200, 2400, 800, 12718)]:
            rt, surface, costs = self._fixture()
            detail = rt.load_supplier_shipment(guided.SHIPMENT)
            credit = {"kind": "supplier_advance", "source_key": "advance/previous",
                      "amount_cny": str(cny), "amount_rub": str(rub)}
            after = {key: detail["header"][key] for key in versions.TOTALS}
            after.update(
                lines=[{**detail["lines"][0], "purchase_weight_numerator": 900, "purchase_weight_denominator": 1}, detail["lines"][1]],
                credits=[credit], settlement=commercial_totals(goods=900, quantity=10, freight=100, paid=paid, credits=[credit]),
            )
            with sqlite3.connect(rt.db_path) as conn:
                conn.row_factory = sqlite3.Row
                before = intents.begin_source_change(conn, [guided.SHIPMENT])
                conn.execute(f"CREATE TABLE {versions.VERSIONS}(operation_id,shipment_id,effective_date,after_json)")
                conn.execute(f"INSERT INTO {versions.VERSIONS} VALUES(?,?,?,?)",
                             ("revision", guided.SHIPMENT, guided.SOURCE_DAY, json.dumps(after)))
                evidence.seed_credits(conn, guided.SHIPMENT, [credit])
                conn.execute("""UPDATE sheet_vitrina_v1_supplier_shipments SET cny_payment_currency_rub_cost=?,
                    cny_paid_amount=?,cny_bank_fee_rub='0' WHERE shipment_id=?""",
                    ("8800" if paid else "", str(paid) if paid else "", guided.SHIPMENT))
                intents.finish_source_change(conn, before)
                if paid:
                    _ledger(conn, "payment", "supplier_cny_payment", "supplier_payment_out", 800, 8800)
                    _fee(conn, "statement-rub", 18)
            preview = costs.preview_supplier_ff_cost_layer(guided.SHIPMENT)
            proof = preview["source_status"]["bank_fee"]
            self.assertEqual(proof["status"], "confirmed" if paid else "confirmed_zero", proof)
            self.assertEqual(D(proof["applied_advance_rub"]), rub)
            self.assertEqual(D(proof["payment_total_rub"]), rub + (8800 if paid else 0))
            self.assertEqual(D(proof["total_rub"]), 18 if paid else 0)
            self._assert_receipt(rt, surface, expected)

    def _corrected_invoice(self, extras):
        from packages.application import supplier_invoice_versions as versions
        from packages.application.supplier_invoice_correction import _product_weights
        from packages.application.supplier_invoice_settlement import commercial_totals

        rt, surface, costs = self._fixture()
        detail = rt.load_supplier_shipment(guided.SHIPMENT)
        code = "4600000000059"
        rt.save_nomenclature_item(dict(item_id="form-sku-two", is_active=True, our_sku="SKU-2",
            nm_id=guided.NM_ID + 1, barcode=code, nomenclature_name="SKU 2", purchase_price_yuan=135,
            created_at=guided.NOW, updated_at=guided.NOW))
        paid = 600 + extras
        header = dict(detail["header"], cny_payment_currency_rub_cost=str(paid * 10), cny_paid_amount=str(paid),
                      cny_bank_fee_rub="0", extras_amount_total=extras, invoice_amount_total=900 + extras,
                      declared_invoice_total=900 + extras)
        first = dict(detail["lines"][0], qty=5, amount=225, unit_price=45)
        second = dict(first, line_id="two", sort_order=2, internal_nm_id=guided.NM_ID + 1,
                      internal_name="SKU 2", internal_sku="SKU-2", barcode=code, amount=675, unit_price=135)
        lines = [first, second]
        if extras:
            lines.append(dict(first, line_type="extra", line_id="packaging", sort_order=3, internal_nm_id=None,
                              barcode="", qty=1, amount=extras, unit_price=extras, match_status="extra"))
        rt.save_supplier_shipment(header=header, lines=lines)
        credits = [dict(kind="supplier_advance", source_key="advance/previous", amount_cny="200", amount_rub="2000"),
                   dict(kind="compensation", source_key="claim/previous", amount_cny="100")]
        _product_weights(lines, 100)
        after = {key: header[key] for key in versions.TOTALS}
        after.update(lines=lines, credits=credits, settlement=commercial_totals(
            goods=900 + extras, quantity=10, freight=0, paid=paid, credits=credits))
        with sqlite3.connect(rt.db_path) as conn:
            conn.execute(f"CREATE TABLE {versions.VERSIONS}(operation_id,shipment_id,effective_date,after_json)")
            conn.execute(f"INSERT INTO {versions.VERSIONS} VALUES(?,?,?,?)",
                         ("revision", guided.SHIPMENT, guided.SOURCE_DAY, json.dumps(after)))
            for table in ("expense_lines", "documents"):
                conn.execute(f"DELETE FROM sheet_vitrina_v1_supplier_financial_{table} WHERE supplier_order_id=?",
                             (guided.SHIPMENT,))
            evidence.seed_credits(conn, guided.SHIPMENT, credits)
            _ledger(conn, "payment", "supplier_cny_payment", "supplier_payment_out", paid, paid * 10)
            _fee(conn, "statement-rub", 40)
        return rt, surface, costs

    def test_corrected_invoice_uses_card_allocations_once(self):
        from contextlib import closing
        from packages.application.operator_supplier_cost_proof import numerical_supplier_state
        from packages.application.operator_supplier_shipments import readonly

        # Five units each. The 100 CNY rebate and any packaging apply by piece.
        for extras, quantities, prices in [(0, (5, 5), (1760, 6280)), (0, (5, 0), (1760, 6280)),
                                           (200, (5, 5), (2760, 7280)), (200, (3, 2), (2760, 7280))]:
            with self.subTest(extras=extras, quantities=quantities):
                rt, surface, costs = self._corrected_invoice(extras)
                with closing(readonly(rt.db_path)) as conn:
                    _, card = numerical_supplier_state(conn, guided.SHIPMENT)
                expected = {line["line_id"]: sum(D(c["amount_rub"]) for c in line["components"]
                            if c["component_key"] in ("supplier_payment", "bank_fee")) for line in card["lines"]}
                self.assertEqual(tuple(expected.values()), prices)
                preview = costs.preview_supplier_ff_cost_layer(guided.SHIPMENT)
                self.assertEqual({r["supplier_line_id"]: r["line_total_cost_rub"] for r in preview["lines"]}, expected)
                self.assertEqual(preview["common_expense_pool_rub"], 0)
                self.assertEqual(preview["reconciliation_status"], "ok")
                accepted = {guided.NM_ID + i: qty for i, qty in enumerate(quantities)}
                subset = {nm: (qty, D(prices[i]) * qty / 5) for i, (nm, qty) in enumerate(accepted.items()) if qty}
                total = sum(row[1] for row in subset.values())
                fees = sum(D(fee) * qty / 5 for fee, qty in zip((10, 30), quantities))
                partial = costs.preview_supplier_ff_cost_layer(guided.SHIPMENT, accepted_quantities_by_nm=accepted)
                self.assertEqual({r["nm_id"]: (r["qty"], r["line_total_cost_rub"]) for r in partial["lines"]}, subset)
                self.assertEqual(partial["reconciliation_status"], "ok")
                # The arithmetic assertions above isolate payments. The actual receipt
                # also needs the three invoices and declaration (1 RUB per unit).
                with sqlite3.connect(rt.db_path) as conn:
                    conn.row_factory = sqlite3.Row
                    before = intents.begin_source_change(conn, [guided.SHIPMENT])
                    evidence.documents(conn, guided.SHIPMENT, freight=5, duties=5)
                    intents.finish_source_change(conn, before)
                subset = {nm: (qty, cost + qty) for nm, (qty, cost) in subset.items()}
                source = surface.china_acceptance_form(guided.SHIPMENT)
                payload = dict(request_id="form:corrected", shipment_id=guided.SHIPMENT,
                    checklist_decisions=evidence.decisions(source["checklist"]),
                    source_revision=source["source_revision"], business_date=guided.SOURCE_DAY,
                    facility_id=guided.FACILITY, mode="FBO" if quantities[1] else "FBS",
                    rows=[dict(nm_id=nm, accepted_quantity=qty, comment="shortage" if qty < 5 else "")
                          for nm, qty in accepted.items()])
                receipt = surface.accept_china_form(payload, actor="operator")
                self.assertEqual(D(receipt["preview"]["summary"]["capital_normalization"]["canonical_total_rub"]), total + sum(quantities))
                posted = surface.confirm_document(receipt["request_id"])
                self.assertTrue(posted["acceptance"]["physical_applied"], posted["acceptance"]["reason_code"])
                _drain(rt)
                self.assertEqual(surface.confirm_document(receipt["request_id"])["document"], posted["document"])
                _drain(rt)
                with sqlite3.connect(rt.db_path) as conn:
                    rows = conn.execute("""SELECT nm_id,qty,line_total_cost_rub FROM sheet_vitrina_v1_supplier_ff_cost_layer_lines
                        WHERE supplier_shipment_id=? ORDER BY nm_id""", (guided.SHIPMENT,)).fetchall()
                    self.assertEqual(rows, [(nm, *values) for nm, values in subset.items()])
                    movements = conn.execute("""SELECT nm_id,quantity_delta,json_extract(line.raw_json,'$.cost_snapshot.capital_delta_rub')
                        FROM sheet_vitrina_v1_ff_stock_operation_lines line JOIN sheet_vitrina_v1_ff_stock_operations receipt
                        USING(operation_id) WHERE receipt.source_object_id=? ORDER BY nm_id""", (guided.SHIPMENT,)).fetchall()
                    self.assertEqual([(nm, qty, D(rub)) for nm, qty, rub in movements], rows)
                    status, = conn.execute("""SELECT source_status_json FROM sheet_vitrina_v1_supplier_ff_cost_layers
                        WHERE supplier_shipment_id=?""", (guided.SHIPMENT,)).fetchall()
                proof = json.loads(status[0])["bank_fee"]
                self.assertEqual(D(proof["accepted_rub"]), fees)
                self.assertEqual(D(proof["accepted_payment_rub"]), total - fees)
                self.assertEqual(D(proof["payment_total_rub"]), 8000 + 10 * extras)
                self.assertEqual(D(proof["applied_advance_rub"]), 2000)
                self.assertEqual(D(proof["total_rub"]), 40)

    def test_round_half_up_only_at_receipt_total(self):
        cases = [
            # Two half-kopecks in a complete receipt share one residual penny.
            (0, (5, 0), (1000.10, 2050.47), "3285.285", ["3285.29"]),
            (0, (5, 5), (1000.10, 2050.47), "11090.57", ["3285.29", "7805.28"]),
            # A repeating payment share and 3/5 accepted, exactly 379807 / 200 RUB.
            (280, (3, 0), (5, 5), "1899.035", ["1899.04"]),
            # Two partial recurring shares with an exact half-kopeck total.
            (37, (1, 4), (5, 5), "5566.205", ["390.02", "5176.19"]),
            # Ordinary invoice, split across logistics and customs.
            (None, (5,), (1000.10, 2050.05), "7045.075", ["7045.08"]),
        ]
        for extras, quantities, amounts, exact, booked in cases:
            with self.subTest(extras=extras, quantities=quantities):
                if extras is None:
                    rt, surface, costs = self._fixture()
                    with sqlite3.connect(rt.db_path) as conn:
                        for table in ("expense_lines", "documents"):
                            conn.execute(f"DELETE FROM sheet_vitrina_v1_supplier_financial_{table} WHERE supplier_order_id=?",
                                         (guided.SHIPMENT,))
                        _paid(conn)
                else:
                    rt, surface, costs = self._corrected_invoice(extras)
                if extras in (280, 37):
                    with sqlite3.connect(rt.db_path) as conn:
                        conn.execute("""UPDATE sheet_vitrina_v1_cny_ledger_operations SET rub_value_delta=?
                                        WHERE operation_type='supplier_payment_out'""",
                                     ("-8800.20" if extras == 280 else "-6370.31",))
                with sqlite3.connect(rt.db_path) as conn:
                    conn.row_factory = sqlite3.Row
                    before = intents.begin_source_change(conn, [guided.SHIPMENT])
                    evidence.documents(conn, guided.SHIPMENT, freight=amounts[0], duties=amounts[1])
                    intents.finish_source_change(conn, before)
                accepted = {guided.NM_ID + i: qty for i, qty in enumerate(quantities)}
                source = surface.china_acceptance_form(guided.SHIPMENT)
                payload = dict(checklist_decisions=evidence.decisions(source["checklist"]), request_id="form:half", shipment_id=guided.SHIPMENT, source_revision=source["source_revision"],
                               business_date=guided.SOURCE_DAY, facility_id=guided.FACILITY, mode="FBO",
                               rows=[dict(nm_id=nm, accepted_quantity=qty, comment="checked") for nm, qty in accepted.items()])
                receipt = surface.accept_china_form(payload, actor="operator")
                normalization = receipt["preview"]["summary"]["capital_normalization"]
                self.assertEqual(D(normalization["canonical_total_rub"]), sum(map(D, booked)), normalization)
                self.assertEqual(D(normalization["exact_total_rub"]), D(exact))
                partial = costs.preview_supplier_ff_cost_layer(guided.SHIPMENT, accepted_quantities_by_nm=accepted)
                self.assertEqual(sum(D(line["exact_total_rub"]) for line in partial["lines"]), D(exact))
                if extras == 37:
                    from io import BytesIO
                    from openpyxl import load_workbook
                    from packages.application.ff_pool_documents import _normalize_acceptance_capital
                    from packages.application.ff_pool_documents_xlsx import (
                        CHINA_SHEET, XLSX_CONTENT_TYPE, parse_china_acceptance_workbook,
                    )
                    template, filename = surface.china_template(guided.SHIPMENT, facility_id=guided.FACILITY)
                    book = load_workbook(BytesIO(template))
                    for i, qty in enumerate(quantities, start=6):
                        for column, value in [(5, qty), (7, qty), (8, 0)]:
                            book[CHINA_SHEET].cell(row=i, column=column, value=value)
                    stream = BytesIO()
                    book.save(stream)
                    _, lines, revision = surface.supplier_shipment_source(guided.SHIPMENT, checklist={}, inspect_only=True)
                    manifest = parse_china_acceptance_workbook(
                        stream.getvalue(), filename=filename, content_type=XLSX_CONTENT_TYPE,
                        facilities=source["facilities"], shipment_lines=lines, source_revision=revision,
                    )
                    xlsx = _normalize_acceptance_capital(manifest["allocations"])
                    self.assertEqual(D(xlsx["exact_total_rub"]), D(exact))
                    self.assertEqual(xlsx["canonical_total_rub"], normalization["canonical_total_rub"])
                result = surface.confirm_document(receipt["request_id"])
                self.assertTrue(result["acceptance"]["physical_applied"], result["acceptance"]["reason_code"])
                _drain(rt)
                self.assertEqual(surface.confirm_document(receipt["request_id"])["document"], result["document"])
                _drain(rt)
                with sqlite3.connect(rt.db_path) as conn:
                    layers = conn.execute("""SELECT line_total_cost_rub FROM sheet_vitrina_v1_supplier_ff_cost_layer_lines
                        WHERE supplier_shipment_id=? ORDER BY nm_id""", (guided.SHIPMENT,)).fetchall()
                    movements = conn.execute("""SELECT json_extract(line.raw_json,'$.cost_snapshot.capital_delta_rub')
                        FROM sheet_vitrina_v1_ff_stock_operation_lines line JOIN sheet_vitrina_v1_ff_stock_operations receipt
                        USING(operation_id) WHERE receipt.source_object_id=? ORDER BY nm_id""", (guided.SHIPMENT,)).fetchall()
                for rows in (layers, movements):
                    self.assertEqual([D(str(row[0])) for row in rows], list(map(D, booked)))

    def test_equal_remainders_use_nm_id_across_different_prices(self):
        from packages.application.ff_pool_documents import _normalize_acceptance_capital
        from packages.application.ff_pool_documents_xlsx import build_china_acceptance_form_manifest

        # Every unit gets the same third of a kopeck in addition to its price.
        prices = (100000, 10000, 1000, 100, 10, 1)
        manifest = build_china_acceptance_form_manifest(
            shipment_lines=[dict(nm_id=i, sku=str(i), barcode=str(i), quantity=3, capital_rub=str(3 * p + D(".01")))
                            for i, p in enumerate(prices, 1)],
            source_revision="sha256:" + "b" * 64, facility_id="fac_one", mode="FBO",
            facilities=[dict(facility_id="fac_one", active=True, code="ONE", name="One")],
            rows=[dict(nm_id=i, accepted_quantity=1, comment="shortage") for i in range(1, 7)],
        )
        result = _normalize_acceptance_capital(manifest["allocations"])
        self.assertEqual(result["canonical_total_cents"], 11111102)
        self.assertEqual(result["residual_owner_nm_ids"], [1, 2])

    def test_corrected_invoice_rejects_changed_weights_and_mismatched_products(self):
        from packages.application import supplier_invoice_versions as versions
        from packages.application.ff_pool_documents import WarehouseRecoveryRegistry

        rt, surface, costs = self._corrected_invoice(0)
        with sqlite3.connect(rt.db_path) as conn:
            evidence.documents(conn, guided.SHIPMENT)
        source = surface.china_acceptance_form(guided.SHIPMENT)
        payload = dict(checklist_decisions=evidence.decisions(source["checklist"]), request_id="form:changed", shipment_id=guided.SHIPMENT, source_revision=source["source_revision"],
                       business_date=guided.SOURCE_DAY, facility_id=guided.FACILITY, mode="FBO")
        preview = surface.accept_china_form(payload, actor="operator")
        original = WarehouseRecoveryRegistry.prepare_t1

        def change_weight(registry, **kwargs):
            recovery = original(registry, **kwargs)
            with sqlite3.connect(rt.db_path) as conn:
                conn.execute(f"""UPDATE {versions.VERSIONS} SET after_json=json_set(after_json,
                    '$.lines[0].purchase_weight_numerator', '1800', '$.lines[1].purchase_weight_numerator', '6200')""")
            return recovery

        with patch.object(WarehouseRecoveryRegistry, "prepare_t1", change_weight):
            receipt = surface.confirm_document(preview["request_id"])["acceptance"]
        self.assertFalse(receipt["physical_applied"])
        self.assertEqual(receipt["reason_code"], "supplier_source_revision_changed")
        with sqlite3.connect(rt.db_path) as conn:
            conn.execute(f"UPDATE {versions.VERSIONS} SET after_json=json_set(after_json, '$.lines[0].qty', 4)")
        proof = costs.preview_supplier_ff_cost_layer(guided.SHIPMENT)["source_status"]["bank_fee"]
        self.assertIn("payment_allocation_mismatch", proof["blockers"])
        self.assertEqual(surface.china_acceptance_form(guided.SHIPMENT)["checklist"]["status"], "blocked")
        with self.assertRaises(FfPoolSurfaceError):
            surface.supplier_shipment_source(guided.SHIPMENT)
        self._assert_not_posted(rt)

    def test_shared_document_projection(self):
        with TemporaryDirectory() as directory:
            rt, entry = split.seed(directory)
            ledger = entry.cny_ledger_block
            service = split.PaymentDistributions(ledger)
            draft = service.stage(split.FILE, "payment.pdf", split.ACTOR, "INV-1")
            doc = draft["document_id"]
            split.fund(ledger)
            parts = [("INV-1", "73.00"), ("INV-2", "27.00")]
            service.save(doc, split.instruction(service.read(doc), "allocate", parts), split.ACTOR)
            for body in (split.STATEMENT, b"%PDF small-rub"):
                preview = service.statement(doc, entry.supplier_financial_documents_block, body=body, filename="sample.pdf")
                entry.handle_supplier_financial_document_confirm_import_request(
                    preview["bank_order_id"], preview["document_id"],
                    selected_operation_ids=[preview["groups"][0]["logical_fee_id"]],
                    expected_source_sha256=preview["source_sha256"], expected_target_revision=preview["target_revision"],
                )
            ledger.replay_ledger(reason="test")
            costs = OurWbCostBlock(runtime=rt)
            proof = [costs.preview_supplier_ff_cost_layer(sid)["source_status"]["bank_fee"] for sid, _ in parts]
            self.assertEqual([row["blockers"] for row in proof], [["payment_incomplete"]] * 2, proof)
            # Three individual CNY valuations (30, 50, 90 kopecks) and one RUB penny.
            # 73% rounds to 22 + 37 + 66 + 1. The other invoice owns the remaining 45.
            self.assertEqual([D(row["total_rub"]) for row in proof], [D("1.26"), D("0.45")])
            with sqlite3.connect(rt.db_path) as conn:
                for sid, amount in parts:
                    conn.execute("""UPDATE sheet_vitrina_v1_supplier_shipments SET invoice_amount_total=?,
                        declared_invoice_total=?,product_amount_total=? WHERE shipment_id=?""", (amount, amount, amount, sid))
                    conn.execute("""UPDATE sheet_vitrina_v1_supplier_shipment_lines SET amount=?,unit_price=?
                        WHERE shipment_id=?""", (amount, amount, sid))
            receipts = [costs.preview_supplier_ff_cost_layer(sid) for sid, _ in parts]
            self.assertEqual([r["component_status"]["bank_fee_rub"] for r in receipts], ["confirmed", "confirmed"])
            self.assertEqual([D(str(r["lines"][0]["line_total_cost_rub"])) for r in receipts],
                             [D("731.26"), D("270.45")])
            # A payment revision can move every kopeck off the secondary invoice.
            with sqlite3.connect(rt.db_path) as conn:
                conn.execute("UPDATE sheet_vitrina_v1_supplier_shipments SET invoice_amount_total=120 WHERE shipment_id='INV-1'")
            penny = [("INV-1", "99.99"), ("INV-2", "0.01")]
            service.save(doc, split.instruction(service.read(doc), "penny-revision", penny), split.ACTOR)
            ledger.replay_ledger(reason="test-penny")
            with sqlite3.connect(rt.db_path) as conn:
                conn.execute("UPDATE sheet_vitrina_v1_supplier_shipments SET invoice_amount_total=0.01 WHERE shipment_id='INV-2'")
                conn.execute("UPDATE sheet_vitrina_v1_supplier_shipment_lines SET amount=0.01,unit_price=0.01 WHERE shipment_id='INV-2'")
            secondary = costs.preview_supplier_ff_cost_layer("INV-2")
            self.assertEqual(secondary["component_status"]["bank_fee_rub"], "confirmed_zero", secondary)
            self.assertNotEqual(receipts[1]["inputs_hash"], secondary["inputs_hash"])


if __name__ == "__main__":
    main()
