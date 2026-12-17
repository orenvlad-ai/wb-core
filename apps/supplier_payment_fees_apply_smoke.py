"""Synthetic invoice, real native confirmation and durable readback."""
import base64
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import supplier_payment_distribution_smoke as fixture
from apps.production_apply_contract import AdapterError
from apps.production_apply_launcher import execute
from packages.application import supplier_payment_fees_apply as adapter
from packages.application import supplier_financial_documents as docs
from packages.application.operator_supplier_financial import ensure_schema
from packages.application.registry_upload_db_backed_runtime import _connect


class FeeFixture(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        app = base / 'app'
        app.mkdir()
        (app / '.wb-core-runtime-sha').write_text('a' * 40)
        self.enterContext(patch.object(adapter, 'APP', app))
        self.enterContext(patch.object(docs, 'extract_pdf_text_layer', fixture.extract))
        rt, entry = fixture.seed(base / 'state')
        self.rt, self.entry = rt, entry
        with closing(_connect(rt.db_path)) as c:
            ensure_schema(c)
            c.commit()
        fixture.fund(entry.cny_ledger_block)
        self.payments = payments = fixture.PaymentDistributions(entry.cny_ledger_block)
        key = self.seed_payment(payments)
        pdf = b'%PDF-1.4 synthetic small-rub'
        self.request = dict(hostname=socket.gethostname(), runtime_dir=str(rt.runtime_dir),
            runtime_sha='a' * 40, storage_manifest_sha256=rt.store_registry.load().manifest_sha256,
            shipment_id='INV-1', invoice_no='INV-1', payment_id=key, payment_cny='100.00', number='1', date=fixture.DAY,
            amount_rub='0.01', source_sha256=sha256(pdf).hexdigest(), pdf_base64=base64.b64encode(pdf).decode())

    def run_action(self, action, preview=None, **changes):
        p = preview or {}
        return execute(action=action, operation_id='fee-test-operation', adapter_name='supplier_payment_fees_v1',
                       request={**self.request, **changes}, expected_prestate=p.get('prestate_sha256', ''),
                       expected_candidate=p.get('candidate_sha256', ''))


class RelinkBeforeReplay(FeeFixture):
    def seed_payment(self, payments):
        self.entry.cny_ledger_block.upload_document(
            file_bytes=fixture.FILE, uploaded_filename='payment.pdf', source_order_id='INV-2',
            context_order_id='INV-2', manual_payment_date=fixture.DAY, manual_payment_date_actor='operator')
        with closing(_connect(self.rt.db_path)) as c:
            key, = c.execute("SELECT document_id FROM sheet_vitrina_v1_cny_documents WHERE source_order_id='INV-2'").fetchone()
        self.rt.update_cny_document_context(document_id=key, source_order_id='INV-1',
                                             context_order_id='INV-1', updated_at='2026-05-16T00:00:00Z')
        return key

    def test_relinked_before_replay(self):
        with self.assertRaisesRegex(AdapterError, 'ledger'):
            self.run_action('preview')
        self.assertEqual(self.rt.list_supplier_bank_operation_assignments(), [])


class Fees(FeeFixture):
    def seed_payment(self, payments):
        payment = payments.stage(fixture.FILE, 'payment.pdf', fixture.ACTOR, 'INV-1')
        key = payment['document_id']
        payments.save(key, fixture.instruction(payment, 'test-payment-fee', [('INV-1', '100.00')]), fixture.ACTOR)
        return key

    def test_once(self):
        p = self.run_action('preview')
        self.assertNotIn('pdf_base64', str(p))
        self.assertEqual(self.run_action('readback')['state'], 'not_submitted')
        final = self.run_action('apply', p)
        self.assertEqual(final['readback']['state'], 'applied')
        self.assertEqual(final['readback']['lines'], 1)
        self.request.pop('pdf_base64')
        self.assertEqual(self.run_action('readback')['readback'], final['readback'])
        with self.assertRaises(AdapterError):
            self.run_action('readback', source_sha256='f' * 64)
        for changes in (dict(invoice_no='wrong'), dict(payment_id='other'), dict(amount_rub='0.20')):
            with self.subTest(changes=changes), self.assertRaises(AdapterError):
                self.run_action('readback', **changes)
        with patch.object(adapter, 'read_request', return_value={'readback_confirmed': False}):
            self.assertEqual(self.run_action('readback')['state'], 'ambiguous')
        self.assertEqual(len(self.rt.list_supplier_bank_operation_assignments()), 1)

    def test_reject_mismatch(self):
        for change in [dict(amount_rub='0.02'), dict(source_sha256='d'*64), dict(payment_id='another'),
                       dict(number='9'), dict(runtime_sha='d'*40), dict(invoice_no='wrong')]:
            with self.subTest(change=change), self.assertRaises(AdapterError):
                self.run_action('preview', **change)
        self.assertEqual(self.rt.list_supplier_bank_operation_assignments(), [])

    def test_purpose_must_match_payment(self):
        for old, new in [('100.00 CNY', '250.00 CNY'), ('INV-1', 'INV-2')]:
            def changed(data, filename):
                body, meta, warnings = fixture.extract(data, filename)
                return body.replace(old, new), meta, warnings
            with self.subTest(old=old), patch.object(docs, 'extract_pdf_text_layer', changed):
                with self.assertRaisesRegex(AdapterError, 'contradictory_statement'):
                    self.run_action('preview')
            if old == '100.00 CNY':
                with patch.object(docs, 'extract_pdf_text_layer', changed):
                    with self.assertRaisesRegex(AdapterError, 'payment_amount_changed'):
                        self.run_action('preview', payment_cny='250.00')
        self.assertEqual(self.rt.list_supplier_bank_operation_assignments(), [])

    def test_shared_payment_rejected(self):
        key = self.request['payment_id']
        self.payments.save(key, fixture.instruction(self.payments.read(key), 'test-shared-payment',
                           [('INV-1', '20.00'), ('INV-2', '80.00')]), fixture.ACTOR)
        with self.assertRaisesRegex(AdapterError, 'shared_payment'):
            self.run_action('preview')

    def test_missing_journal(self):
        with closing(_connect(self.rt.db_path)) as c:
            c.execute('DELETE FROM sheet_vitrina_v1_cny_ledger_operations WHERE source_document_id=?',
                      (self.request['payment_id'],))
            c.commit()
        with self.assertRaisesRegex(AdapterError, 'ledger'):
            self.run_action('preview')

    def test_zero_fee_confirmed_during_import(self):
        p = self.run_action('preview')
        target = type(self.entry)
        original = target.handle_supplier_financial_document_confirm_import_request
        key = self.request['payment_id']

        def racing_import(ui, *args, **kwargs):
            self.entry.handle_supplier_payment_zero_fee_confirmation_request(
                'INV-1', key, {'reason': 'Подтверждено отсутствие комиссии.'}, actor=fixture.ACTOR)
            return original(ui, *args, **kwargs)

        with patch.object(target, 'handle_supplier_financial_document_confirm_import_request', racing_import):
            result = self.run_action('apply', p)
        self.assertTrue(self.payments.read(key)['zero_fee']['current'])
        self.assertEqual(result['state'], 'ambiguous')
        self.assertEqual(self.rt.list_supplier_bank_operation_assignments(), [])

    def test_changed_expense(self):
        applied = self.run_action('apply', self.run_action('preview'))['readback']
        with closing(_connect(self.rt.db_path)) as c:
            cur = c.execute('UPDATE sheet_vitrina_v1_supplier_financial_expense_lines '
                            'SET amount=5.20,amount_rub=5.20 WHERE financial_document_id=?',
                            (applied['document_id'],))
            self.assertEqual(cur.rowcount, 1)
            c.commit()
        changed = self.run_action('readback')['readback']
        self.assertEqual(changed['state'], 'ambiguous')
        self.assertEqual(changed['reason'], 'source_changed')
        self.assertNotIn('source_confirmed', changed)

    def test_guard(self):
        p = self.run_action('preview')
        with patch.object(adapter, 'barrier_status', return_value={'active': True}):
            with self.assertRaisesRegex(AdapterError, 'paused'):
                adapter.SupplierPaymentFeesAdapter().apply(self.request, 'fee-test-operation', p)
        self.assertEqual(self.run_action('readback')['state'], 'not_submitted')


if __name__ == '__main__':
    unittest.main()
