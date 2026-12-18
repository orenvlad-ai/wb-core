#!/usr/bin/env python3
"""A disposable operator queue and accounting book, exercised through the launcher."""
from datetime import timedelta
import json
from pathlib import Path
import socket
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps import operator_ff_overhead_smoke as fixture
from apps import production_apply_launcher as launcher
from packages.application import fbs_overhead_presentation as presentation
from packages.application import ff_pool_overhead_apply as adapter


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = Path(self.enterContext(TemporaryDirectory())).resolve()
        app = self.sandbox / 'app'
        app.mkdir()
        (app / '.wb-core-runtime-sha').write_text('a' * 40)
        self.enterContext(patch.object(adapter, 'APP', app))
        f = self.f = fixture.NativeCompletionTests()
        self.addCleanup(f.doCleanups)
        with patch.object(fixture, 'TemporaryDirectory',
                          side_effect=lambda **kw: TemporaryDirectory(dir=self.sandbox, **kw)):
            f.setUp()
        f.open_book()
        self.enterContext(patch.object(adapter, '_now', side_effect=lambda: f.now))
        self.enterContext(patch.object(presentation, 'capture_current', side_effect=self.capture))
        self.operation_id = 'expense-fixture'
        self.request = dict(hostname=socket.gethostname(), runtime_dir=str(f.root), runtime_sha='a' * 40,
            storage_manifest_sha256=adapter.StoreRegistry(f.root).load().manifest_sha256,
            facility_id='A', facility_name='Синтетический FF', category='other', scope='both',
            amount_rub='90.00', comment='Учёт затрат за прошлый период [fixture-source]',
            source_key='fixture-source', business_date='2026-09-08')

    def capture(self, *args, **kwargs):
        f = self.f
        image = fixture.capture(f.now.date().isoformat(), rows=[('A',1,1000,'100')], fbo=[('A',1,2000,'200')])
        image['captured_at'] = image['quantity_snapshot']['captured_at'] = f.stamp()
        return image

    def execute(self, action, preview=None, *, operation_id=None, **fields):
        return launcher.execute(action=action, adapter_name='ff_pool_overhead_v1',
            operation_id=operation_id or self.operation_id, request={**self.request, **fields},
            expected_prestate=preview['prestate_sha256'] if preview else '',
            expected_candidate=preview['candidate_sha256'] if preview else '')

    def assert_no_writes(self):
        self.assertEqual(self.f.counts(), (0, 0))
        with sqlite3.connect(self.f.runtime.db_path) as conn:
            self.assertFalse(conn.execute(f'SELECT 1 FROM {fixture.REQUESTS_TABLE}').fetchone())
        self.assertFalse((self.f.root / 'evidence' / 'ff-pool-overhead').exists())

    def test_source_then_post_then_publication(self):
        f = self.f
        preview = self.execute('preview')
        f.now += timedelta(seconds=2)
        self.assertEqual(preview, self.execute('preview'))
        self.assertEqual(preview['scope']['allocation_preview']['denominator_quantity'], 3000)
        self.assertEqual(self.execute('readback')['state'], 'not_submitted')
        self.assert_no_writes()
        result = self.execute('apply', preview)
        self.assertEqual(result['state'], 'applied', result)
        receipt = result['readback']
        self.assertTrue(receipt['source_confirmed'])
        self.assertEqual(receipt['operator_state'], 'accepted')
        self.assertFalse(receipt['posted'] or receipt['completed'])
        self.assertIsNone(self.execute('apply', preview)['submit'])
        self.assertEqual(f.counts(), (1, 0))
        f.drain()
        posted = self.execute('readback')['readback']
        self.assertTrue(posted['posted'])
        self.assertFalse(posted['completed'])
        fixture.AcceptanceTests.mark_native_publications(f)
        self.assertEqual(fixture.AcceptanceTests.reconcile(f)['processed_count'], 0)
        self.assertFalse(self.execute('readback')['readback']['completed'])
        f.publish(f.prepare())
        self.assertEqual(fixture.AcceptanceTests.reconcile(f)['processed_count'], 1)
        final = self.execute('readback')['readback']
        self.assertTrue(final['completed'])
        self.assertTrue(final['pool_totals_match_preview'])
        self.assertEqual(final['document_id'], posted['document_id'])
        self.assertEqual(final['allocation']['pool_allocations_rub'], {'FBS':'30', 'FBO':'60'})
        f.now += timedelta(days=1)
        self.assertEqual(self.execute('readback')['readback'], final)
        self.assertEqual(f.counts(), (1, 1))

    def test_native_cycle_publication_and_finance(self):
        from packages.application.wb_finance_weekly import WbFinanceWeeklyBlock
        f = self.f
        self.payment_request()
        f.finance = WbFinanceWeeklyBlock(f.root, seller_id='canonical', now_factory=lambda: f.now)
        f.finance.ensure_schema()
        self.execute('apply', self.execute('preview'))
        f.drain()
        with fixture.warehouse_functional_job_lock(f.root):
            block, plan = f.functional_plan()
            block.apply_plan(plan, confirm_fingerprint=plan['plan_fingerprint'], backup_dir=f.root / 'backups')
        f.publish(f.prepare())
        self.assertFalse(self.execute('readback')['readback']['completed'])
        with fixture.warehouse_functional_job_lock(f.root):
            self.assertEqual(f.complete(*f.proof_inputs())['processed_count'], 1)
        result = self.execute('readback')['readback']
        self.assertTrue(result['completed'])
        self.assertEqual(result['allocation']['pool_allocations_rub'], {'FBS': '90'})
        self.assertEqual(result['finance_status'], 'complete')
        self.assertEqual(result['economics_status'], 'complete')
        self.assertEqual(f.counts(), (1, 1))

    def test_maintenance_forbids_even_a_draft(self):
        fixture.AcceptanceTests.hold_for_cancellation(self.f)
        preview = self.execute('preview')
        self.assertTrue(preview['scope']['write_barrier'])
        with self.assertRaisesRegex(adapter.AdapterError, 'maintenance_active'):
            self.execute('apply', preview)
        self.assert_no_writes()
        fixture.AcceptanceTests.resume_after_cancellation(self.f)
        with self.assertRaisesRegex(launcher.ApplyError, 'drift'):
            self.execute('apply', preview)
        self.assert_no_writes()

    def test_cancelled_source_cannot_be_resubmitted(self):
        preview = self.execute('preview')
        request_id = self.execute('apply', preview)['readback']['request_id']
        fixture.AcceptanceTests.hold_for_cancellation(self.f)
        fixture.AcceptanceTests.cancel(self.f, request_id)
        result = self.execute('readback')
        self.assertEqual(result['state'], 'failed')
        self.assertEqual(result['readback']['operator_state'], 'cancelled')
        self.assertFalse(result['readback']['posted'])
        fixture.AcceptanceTests.resume_after_cancellation(self.f)
        with self.assertRaisesRegex(launcher.ApplyError, 'operation-not-ready'):
            self.execute('apply', preview)
        self.assertEqual(self.f.counts(), (1, 0))

    def test_target_scope_day_exact_inputs_and_no_drift(self):
        for fields in [dict(actor='operator'), dict(hostname='other.fixture.invalid'),
                       dict(runtime_sha='b' * 40), dict(storage_manifest_sha256='sha256:' + 'c' * 64),
                       dict(facility_name='Другая площадка'), dict(category='unknown'), dict(scope='ALL'),
                       dict(comment='Нет ключа'), dict(comment='Повтор  пробела [fixture-source]'),
                       dict(invoice_number='123'), dict(amount_rub='1.1'), dict(amount_rub='0.00'),
                       dict(amount_rub='-1.00'), dict(amount_rub=90), dict(business_date='2026-09-07')]:
            with self.subTest(fields=fields), self.assertRaises(adapter.AdapterError):
                self.execute('preview', **fields)
        preview = self.execute('preview')
        with self.assertRaisesRegex(launcher.ApplyError, 'drift'):
            self.execute('apply', preview, amount_rub='90.01')
        with sqlite3.connect(self.f.runtime.db_path) as conn:
            conn.execute(f'UPDATE {fixture.BALANCES_TABLE} SET quantity=3')
        with self.assertRaisesRegex(launcher.ApplyError, 'drift'):
            self.execute('apply', preview)
        self.assert_no_writes()

    def test_expense_basis_includes_category_prefix(self):
        maximum = 1000 - len('Прочие: ')
        self.request['comment'] = self.request['comment'].ljust(maximum, 'я')
        with self.assertRaisesRegex(adapter.AdapterError, 'expense_basis_too_long'):
            self.execute('preview', comment=self.request['comment'] + 'я')
        self.assert_no_writes()
        self.execute('apply', self.execute('preview'))
        self.f.drain()
        self.assertTrue(self.execute('readback')['readback']['posted'])
        with sqlite3.connect(self.f.runtime.db_path) as conn:
            basis = conn.execute(f'SELECT basis FROM {adapter.native.EXPENSE_LINES_TABLE}').fetchone()[0]
            self.assertEqual(basis, 'Прочие: ' + self.request['comment'])
            self.assertEqual(len(basis), 1000)

    def test_accounting_midnight_between_draft_and_confirmation(self):
        # At 19 UTC the facility in Moscow is still on the previous accounting day.
        self.f.now = self.f.now.replace(hour=19)
        with self.assertRaisesRegex(adapter.AdapterError, 'not_current_day'):
            self.execute('preview')
        self.f.now -= timedelta(seconds=1)
        preview = self.execute('preview')
        original = fixture.FfPoolSurface.confirm_document

        def midnight(*args, **kwargs):
            self.f.now += timedelta(seconds=1)
            return original(*args, **kwargs)

        with patch.object(fixture.FfPoolSurface, 'confirm_document', midnight):
            result = self.execute('apply', preview)
        self.assertEqual(result['state'], 'ambiguous')
        self.assertFalse(result['readback']['source_confirmed'])
        self.assertEqual(self.f.counts(), (0, 0))

    def test_lost_confirmation_reply_and_duplicate_source(self):
        preview = self.execute('preview')
        original = fixture.FfPoolSurface.confirm_document

        def lost(*args, **kwargs):
            original(*args, **kwargs)
            raise TimeoutError()

        with patch.object(fixture.FfPoolSurface, 'confirm_document', lost):
            result = self.execute('apply', preview)
        self.assertEqual(result['reason'], 'submit-ambiguous-readback-only')
        self.assertTrue(result['readback']['source_confirmed'])
        self.assertFalse(result['readback']['posted'])
        self.assertIsNone(self.execute('apply', preview)['submit'])
        with self.assertRaisesRegex(adapter.AdapterError, 'operation_request_conflict'):
            self.execute('readback', amount_rub='10.00')
        with self.assertRaisesRegex(adapter.AdapterError, 'source_already_seen'):
            self.execute('preview', operation_id='duplicate-fixture', amount_rub='10.00')
        self.assertEqual(self.f.counts(), (1, 0))

    def test_unconfirmed_draft_never_resubmitted(self):
        preview = self.execute('preview')
        with patch.object(fixture.FfPoolSurface, 'confirm_document', side_effect=TimeoutError()):
            result = self.execute('apply', preview)
        self.assertEqual(result['state'], 'ambiguous')
        self.assertEqual(result['readback']['operator_state'], 'unconfirmed')
        with self.assertRaisesRegex(launcher.ApplyError, 'operation-not-ready'):
            self.execute('apply', preview)
        with self.assertRaises(fixture.FfPoolSurfaceError) as blocked:
            self.f.surface.confirm_document(self.operation_id)
        self.assertEqual(blocked.exception.code, 'manual_source_guard_required')
        self.assertEqual(self.f.counts(), (0, 0))

    def payment_request(self, fingerprint='sha256:' + 'd' * 64):
        from packages.application.fulfillment_services import _ensure_schema
        payments = adapter.payments
        with sqlite3.connect(self.f.runtime.db_path) as conn:
            conn.row_factory = sqlite3.Row
            _ensure_schema(conn)
            payments.ensure_schema(conn)
        self.request.update(scope='FBS', category='fbs_order_processing',
            invoice_number='123456', payment_fingerprint=fingerprint,
            comment=f'[fixture-source] Обработка FBS по счёту №123456, платёж {fingerprint}')

    def test_processing_requires_fbs_and_payment_identity(self):
        with self.assertRaisesRegex(adapter.AdapterError, 'payment_reference_required'):
            self.execute('preview', category='fbs_order_processing', scope='FBS')
        self.payment_request()
        for scope in ('FBO', 'both'):
            with self.subTest(scope=scope), self.assertRaisesRegex(adapter.AdapterError, 'invalid_expense_scope'):
                self.execute('preview', scope=scope)
        with self.assertRaisesRegex(adapter.AdapterError, 'expense_basis_too_long'):
            self.execute('preview', comment=self.request['comment'].ljust(1001 - len('Обработка FBS-заказов: '), 'я'))
        self.assert_no_writes()

    def test_confirmed_manual_payment_reserves_pdf_across_both_entry_points(self):
        from apps import fulfillment_payment_proof_smoke as proof_fixture
        text = fixture._fixture('wb_bank_0401060.txt').replace('SYN-101', '123456')
        pdf = fixture._render_pdf(text, title='manual-payment', x_offset=0)
        parsed = adapter.payments.parse_russian_payment_order_pdf(pdf, filename='manual.pdf')
        self.assertTrue(parsed['posting_eligible'])
        self.assertEqual(parsed['invoice_reference']['number'], '123456')
        fingerprint = parsed['payment_fingerprint']
        self.payment_request(fingerprint)
        self.request['amount_rub'] = parsed['amount']
        f = self.f
        accepted = self.execute('apply', self.execute('preview'))['readback']
        self.assertTrue(accepted['source_confirmed'])
        with sqlite3.connect(f.runtime.db_path) as conn:
            source = json.loads(conn.execute(f'SELECT source_json FROM {adapter.operator.TABLE}').fetchone()[0])
            self.assertEqual(source['manifest']['manual_payment_reference'],
                             dict(invoice_number='123456', payment_fingerprint=fingerprint))
            self.assertEqual(source['manifest']['payment_evidence'], {})
            self.assertFalse(source['source_sha256'])
            with self.assertRaisesRegex(ValueError, 'already_used_for_overhead'):
                adapter.payments._assert_available(conn, fingerprint, 'another-upload')
        for phase in ('accepted', 'posted'):
            with self.subTest(phase=phase), self.assertRaises(fixture.FfPoolSurfaceError) as rejected:
                f.surface.accept_pool_overhead_preview(
                    {**f.payload, 'request_id':'pdf-' + phase, 'amount_rub':'', 'scope':'FBS'},
                    actor='fixture', source_bytes=pdf, filename='renamed.pdf', content_type='application/pdf')
            self.assertEqual(rejected.exception.code, 'overhead_payment_duplicate')
            self.assertEqual(rejected.exception.details['request_id'], accepted['request_id'])
            f.drain()
        self.assertTrue(self.execute('readback')['readback']['posted'])
        self.assertEqual(f.counts(), (1, 1))
        runtime, block = proof_fixture.fixture(f.root)
        upload = proof_fixture.upload(block)
        with self.assertRaisesRegex(ValueError, 'already_used_for_overhead'):
            adapter.payments.preview(runtime, upload, pdf, filename='payment.pdf', expected_invoice_number='123456')
        with sqlite3.connect(f.runtime.db_path) as conn:
            for table in (adapter.native.OVERHEAD_PAYMENT_EVIDENCE_TABLE,
                          adapter.payments.PREVIEWS, adapter.payments.CONFIRMATIONS):
                self.assertFalse(conn.execute(f'SELECT 1 FROM {table}').fetchone())

    def test_guard_rechecks_payment_after_draft(self):
        self.payment_request()
        preview = self.execute('preview')
        self.assertEqual(preview['scope']['allocation_preview']['pool_allocations_rub'], {'FBS':'90'})
        original = fixture.FfPoolSurface.confirm_document

        def competing(*args, **kwargs):
            with sqlite3.connect(self.f.runtime.db_path) as conn:
                conn.execute(f'INSERT INTO {adapter.payments.PREVIEWS} VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    ('op', 'file', self.request['payment_fingerprint'], 'digest', 'preview', '{}', '{}',
                     'fixture.pdf', b'%PDF-fixture', self.f.stamp(), 'fixture'))
            return original(*args, **kwargs)

        with patch.object(fixture.FfPoolSurface, 'confirm_document', competing):
            receipt = self.execute('apply', preview)
        self.assertEqual(receipt['state'], 'ambiguous')
        self.assertFalse(receipt['readback']['source_confirmed'])
        with sqlite3.connect(self.f.runtime.db_path) as conn:
            self.assertIsNone(adapter.operator.confirmed_manual_payment(conn, self.request['payment_fingerprint']))
        with self.assertRaises(fixture.FfPoolSurfaceError) as blocked:
            self.f.surface.confirm_document(self.operation_id)
        self.assertEqual(blocked.exception.code, 'manual_payment_guard_required')
        with self.assertRaisesRegex(adapter.AdapterError, 'payment_already_seen'):
            self.execute('preview', operation_id='duplicate-payment')
        self.assertEqual(self.f.counts(), (0, 0))

    def test_duplicate_invoice_and_fingerprint_in_manual_sources(self):
        self.payment_request()
        self.execute('apply', self.execute('preview'))
        for invoice, fp in [('123456', 'sha256:' + 'e' * 64), ('888888', self.request['payment_fingerprint'])]:
            with self.subTest(invoice=invoice), self.assertRaisesRegex(adapter.AdapterError, 'invoice_already_seen'):
                self.execute('preview', operation_id='other-operation', source_key='other-source',
                    invoice_number=invoice, payment_fingerprint=fp, comment=f'[other-source] Счёт №{invoice}, {fp}')
        self.assertEqual(self.f.counts(), (1, 0))

    def test_posted_payment_cannot_be_relabelled_as_other_expense(self):
        self.payment_request()
        owner = self.execute('apply', self.execute('preview'))['readback']['request_id']
        self.f.drain()
        self.assertEqual(self.f.counts(), (1, 1))
        fp = self.request.pop('payment_fingerprint')
        self.request.pop('invoice_number')
        self.request.update(category='other', source_key='another-source')
        self.operation_id = 'another-expense'
        notes = (self.request['comment'].replace('fixture-source', 'another-source'),
                 '[another-source] Расход по счёту №123456',
                 '[another-source] Обработка FBS по счёту №123456_от_08.09.2026.pdf, ПП №7',
                 '[another-source] Обработка FBS по счёту N123456, ПП №7',
                 '[another-source] Услуги invoice123456.pdf, ПП №7',
                 '[another-source] PDF ' + fp[7:].upper())
        for index, note in enumerate(notes):
            reason = 'invoice_already_seen' if index else 'payment_reference_required'
            with self.subTest(note=note), self.assertRaisesRegex(adapter.AdapterError, reason):
                self.execute('preview', comment=note)
        for index, note in enumerate(notes):
            with self.subTest(note=note):
                # A browser draft has no structured reference. Its final
                # confirmation must still see the original payment owner.
                identity = f'ordinary-{index}'
                self.f.preview(request_id=identity, scope='FBS', category='other', comment=note)
                with self.assertRaises(fixture.FfPoolSurfaceError) as rejected:
                    self.f.surface.confirm_document(identity)
                self.assertEqual(rejected.exception.code, 'overhead_payment_duplicate')
                self.assertEqual(rejected.exception.details['request_id'], owner)
        self.f.drain()
        self.assertEqual(self.f.counts(), (1, 1))

    def test_only_exact_confirmed_adapter_source_key_is_reserved(self):
        self.request['comment'] = '[fixture-source] Расход по записке [other-tag]'
        owner = self.execute('apply', self.execute('preview'))['readback']['request_id']
        self.f.drain()
        with self.assertRaisesRegex(adapter.AdapterError, 'source_already_seen'):
            self.execute('preview', operation_id='another-expense', source_key='another-source',
                         comment='[another-source] Та же записка [fixture-source]')
        self.f.preview(request_id='duplicate-tag', comment='Иное назначение [fixture-source]')
        with self.assertRaises(fixture.FfPoolSurfaceError) as rejected:
            self.f.surface.confirm_document('duplicate-tag')
        self.assertEqual(rejected.exception.code, 'overhead_source_duplicate')
        self.assertEqual(rejected.exception.details['request_id'], owner)
        self.assertEqual(self.f.counts(), (1, 1))
        # A similar key or unrelated bracketed text does not identify this source.
        self.f.preview(request_id='unrelated-tag', comment='[fixture-source-more] [other-tag]')
        self.f.surface.confirm_document('unrelated-tag')
        self.assertEqual(self.f.counts(), (2, 1))

    def test_payment_mark_requires_matching_fields_even_before_any_claim(self):
        fp = 'sha256:' + 'd' * 64
        for mark in (fp, fp.upper(), 'платёж ' + fp[7:], 'payment_fingerprint=' + fp[7:]):
            with self.subTest(mark=mark), self.assertRaisesRegex(adapter.AdapterError, 'payment_reference_required'):
                self.execute('preview', comment='[fixture-source] Счёт №123456, ' + mark)
        other = 'sha256:' + 'e' * 64
        with self.assertRaisesRegex(adapter.AdapterError, 'payment_reference_required'):
            self.execute('preview', comment=f'[fixture-source] Счёт №123456, {fp}, {other}',
                         payment_fingerprint=other, invoice_number='123456')
        self.assert_no_writes()
        self.payment_request(fp)
        self.request.update(category='other', comment=self.request['comment'] + ' PDF ' + 'a' * 64)
        self.execute('apply', self.execute('preview'))
        self.f.drain()
        self.assertEqual(self.f.counts(), (1, 1))

    def test_ordinary_comment_first_blocks_later_structured_payment(self):
        self.payment_request()
        self.f.preview(request_id='ordinary-first', category='other',
                       comment='Ручная запись ' + self.request['payment_fingerprint'].upper())
        self.f.surface.confirm_document('ordinary-first')
        self.f.drain()
        with self.assertRaisesRegex(adapter.AdapterError, 'invoice_already_seen'):
            self.execute('preview')
        self.assertEqual(self.f.counts(), (1, 1))

    def test_invoice_only_first_blocks_later_structured_payment(self):
        self.request['comment'] = '[fixture-source] Услуги Invoice_123456_от_08.09.pdf, PDF ' + 'a' * 64
        self.execute('apply', self.execute('preview'))
        self.f.drain()
        self.payment_request()
        with self.assertRaisesRegex(adapter.AdapterError, 'invoice_already_seen'):
            self.execute('preview', operation_id='another-expense', source_key='another-source',
                         comment=self.request['comment'].replace('fixture-source', 'another-source'))
        self.assertEqual(self.f.counts(), (1, 1))

    def test_different_invoice_allowed_when_old_number_is_part_of_sku_or_key(self):
        self.payment_request()
        self.execute('apply', self.execute('preview'))
        self.f.drain()
        for token in ('SKU_123456', '[different_123456_tag]'):
            self.assertFalse(adapter.operator.invoice_in_text('123456', token))
        self.assertTrue(adapter.operator.invoice_in_text('123456', 'Услуги за 123456, PDF'))
        fp = 'sha256:' + 'e' * 64
        self.operation_id = 'different-expense'
        self.request.update(source_key='different_123456_tag', invoice_number='888888', payment_fingerprint=fp,
            comment=f'[different_123456_tag] Счёт №888888 за SKU_123456, платёж {fp}')
        self.execute('apply', self.execute('preview'))
        self.f.drain()
        self.assertTrue(self.execute('readback')['readback']['posted'])
        self.assertEqual(self.f.counts(), (2, 2))

    def test_short_invoice_needs_explicit_context_and_other_file_hash_is_allowed(self):
        for text in ('N123456', '№123456_от_08.09.pdf', 'Счёт123456', 'файл_invoice123456.pdf'):
            with self.subTest(text=text):
                self.assertTrue(adapter.operator.invoice_in_text('123456', text))
        for text in ('счёт №1234560', 'Invoice0123456.pdf', 'N123456A', 'SKU123456', '№123456-1'):
            with self.subTest(text=text):
                self.assertFalse(adapter.operator.invoice_in_text('123456', text))
        self.payment_request()
        self.request['invoice_number'] = '8'
        original = self.request['comment']
        with self.assertRaisesRegex(adapter.AdapterError, 'payment_reference_required'):
            self.execute('preview', comment=original.replace('счёту №123456', 'дате 8.09'))
        self.request['comment'] = original.replace('№123456', '№8')
        self.execute('apply', self.execute('preview'))
        self.f.preview(request_id='related-expense', comment='Расход по счёту № 8')
        with self.assertRaises(fixture.FfPoolSurfaceError) as rejected:
            self.f.surface.confirm_document('related-expense')
        self.assertEqual(rejected.exception.code, 'overhead_payment_duplicate')
        self.f.preview(request_id='unrelated-expense',
                       comment='Счёт №80, ПП №8 от 8.09 на 8 руб., файл sha256:' + 'f' * 64)
        self.f.surface.confirm_document('unrelated-expense')
        self.assertEqual(self.f.counts(), (2, 0))


if __name__ == '__main__':
    unittest.main()
