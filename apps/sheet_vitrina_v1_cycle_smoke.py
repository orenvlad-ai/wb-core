"""Offline fixed-cycle faults, real source-free repair and actual worker admission."""
from __future__ import annotations
from contextlib import closing, ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime, timezone, date, timedelta
from pathlib import Path
import json
import os
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from packages.application.sheet_vitrina_v1_cycle import (
    CycleHistoryConfig, CycleReceiptStore, CycleStageFailure, FbsGenerationFailure, CycleConflict,
    StageProof, STAGES, run_cycle, validate_collection, daily_report_proof, validate_recovery_as_of_date,
)
from packages.application.registry_upload_http_entrypoint import (
    RegistryUploadHttpEntrypoint as Entry, SheetVitrinaV1OperatorJobStore,
)
from packages.application.business_data_heavy_admission import heavy_admitted, heavy_admission_status
from packages.application.business_data_procedure_admission import initialize_admission, admission_idle, admitted_write, MaintenanceAdmissionBlocked
from packages.application.web_vitrina_snapshot_admission import ApiJobMarkers, api_jobs_admission
from packages.application.wb_finance_daily import WbFinanceDailyBlock
from packages.application import sheet_vitrina_v1_live_plan as live
from packages.application import operator_fulfillment_services as fulfillment_receipts
from packages.application.sheet_vitrina_v1_cycle_sources import SheetVitrinaCycleSources, CollectedLivePlanSources
from apps import sheet_vitrina_v1_local_derive_smoke as local_fixture
from apps.wb_finance_daily_smoke import _rows, _seed_canonical_cost
from apps import web_vitrina_history_candidate_build as history

NOW = datetime(2026, 9, 29, 9, tzinfo=timezone.utc)
STAMP = NOW.isoformat()
IDENTITY = 'offline-boot:startticks'
SLOT = '2026-09-29T09:00:00+00:00'


def summary():
    return dict(scope_fingerprint='scope', provenance_fingerprint='provenance', bundle_version='bundle',
        business_date='2026-09-29', collection_complete=True, full_scope=True,
        slots=[dict(source_key='stocks', temporal_slot='today_current',
        date='2026-09-29', kind='success', latest_attempt_kind='success', accepted=True,
        accepted_digest='digest', outcome_digest='digest', policy='accepted_complete')])


class CycleFake:
    _start_sheet_cycle_job = Entry._start_sheet_cycle_job
    def __init__(self, root, fail='', blocking=None):
        self.runtime = SimpleNamespace(runtime_dir=root)
        self.now_factory = lambda: NOW
        self.activated_at_factory = lambda: STAMP
        self.operator_jobs = SheetVitrinaV1OperatorJobStore(lambda: STAMP, runtime_dir=root)
        self._sheet_cycle_lock = threading.RLock()
        self.events = []
        self.fail = fail
        self.blocking = blocking
        self.handle = object()
        self.sheet_plan_block = SimpleNamespace(collect_sources=self.collect,
            collected_source_summary=lambda handle: summary(), derive_collected=self.derive)
    def mark(self, stage):
        self.events.append(stage)
        if stage == self.fail:
            raise CycleStageFailure('offline_' + stage)
        if stage == 'api_sources' and self.blocking:
            self.blocking[0].set()
            assert self.blocking[1].wait(5)
        return StageProof({stage + '_version': 'verified'})
    def collect(self, **kwargs):
        assert set(kwargs) == {'as_of_date','log','execution_mode'}
        assert kwargs['execution_mode']=='auto_daily'
        self.mark('api_sources')
        return self.handle
    def derive(self, handle):
        assert handle is self.handle
        self.events.append('derive')
        return 'plan'
    def _cycle_sources(self):return self.sheet_plan_block
    def _cycle_as_of_date(self):return '2026-09-28'
    def _cycle_finance_sources(self):return self.mark('finance_sources')
    def _cycle_fbs_generation(self):return self.mark('fbs_generation')
    def _cycle_warehouse(self, store, receipt, fbs):
        assert fbs
        return self.mark('warehouse')
    def _cycle_daily_projection(self):return self.mark('daily_projection')
    def _cycle_validate_predecessors(self, finance, fbs, material):
        assert finance and fbs
        if self.fail=='source_drift':raise CycleStageFailure('source_drift')
    def _cycle_publish_ready(self, plan):
        assert plan=='plan'
        return {'snapshot_id':'ready'},self.mark('final_ready')
    def _cycle_history(self, config, receipt, ready, *, backfill_dates=(), closed_receipt=None, before_child=None):
        assert ready['snapshot_id']=='ready'
        assert backfill_dates == () and closed_receipt is None
        if before_child is not None:before_child()
        return self.mark('rolling14')


class EmptyClosedFixture:
    """Fault harness only; real finite/source/native paths have separate tests."""
    def __init__(self, adapter):
        self.entry = adapter.collect_sources.__self__
    def collect(self, cycle_id, *, include_retained=True):
        self.entry.mark('closed_sources')
        return {'dates': {}}
    def status(self):return None
    def prepare_retained(self, cycle_id):return ()
    def publication_dates(self):
        self.entry.mark('closed_ready')
        return ()


class CycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        initialize_admission(self.root)
        self.contract=self.root/'offline-contract.json';self.contract.write_text('{}')
        self.config=CycleHistoryConfig(self.root.parent/'offline-history',self.contract,'epoch')
        self.store=CycleReceiptStore(self.root,lambda:STAMP)
        self.identity=patch('packages.application.sheet_vitrina_v1_cycle.process_identity',return_value=IDENTITY)
        self.identity.start();self.addCleanup(self.identity.stop)
        self.closed=patch('packages.application.sheet_vitrina_v1_cycle.ClosedBacklog',EmptyClosedFixture)
        self.closed.start();self.addCleanup(self.closed.stop)
    def owned_history(self, runtime, config):
        with heavy_admitted(runtime.runtime_dir, operation='cycle'):
            return history.build_owned_cycle_history(runtime=runtime,config=config,cycle_owner={},now=NOW)
    def accepted(self, key='slot-request', config=None, slot=SLOT):
        return self.store.accept(request_key=key,slot_utc=slot,config=config or self.config,now=NOW)
    def test_dated_manual_cycle_keeps_backlog_and_runs_all_fresh_stages(self):
        day = '2026-09-25'
        path = self.root / 'sheet-vitrina-closed-backlog.json'
        before = b'private old obligation, including an uncertain source attempt'
        path.write_bytes(before)
        receipt, lock = self.store.accept(request_key='manual-cycle:dated-test-0925', slot_utc=SLOT,
            config=self.config, now=NOW, recovery_as_of_date=day)
        fake = CycleFake(self.root)
        def collect(**kwargs):
            self.assertEqual(kwargs, dict(as_of_date=day, execution_mode='manual_operator', log=log))
            fake.mark('api_sources')
            return fake.handle
        fake.sheet_plan_block.collect_sources = collect
        fake.sheet_plan_block.collected_source_summary = lambda handle, **kwargs: (
            self.assertEqual(kwargs, {'allow_manual_full_scope': True}) or summary())
        original_publish = fake._cycle_publish_ready
        def publish(plan, **kwargs):
            self.assertEqual(kwargs, {'execution_mode': 'manual_operator'})
            return original_publish(plan)
        fake._cycle_publish_ready = publish
        log = lambda _: None
        try:
            with heavy_admitted(self.root, operation='cycle'), patch(
                    'packages.application.sheet_vitrina_v1_cycle.ClosedBacklog', side_effect=AssertionError('old backlog touched')):
                result = run_cycle(fake, self.store, receipt, self.config, log)
        finally:
            lock.close()
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(fake.events, ['api_sources', 'finance_sources', 'fbs_generation', 'warehouse',
            'daily_projection', 'derive', 'final_ready', 'rolling14'])
        self.assertEqual(result['recovery_as_of_date'], day)
        again, lock = self.store.accept(request_key='manual-cycle:dated-test-0925', slot_utc=SLOT,
            config=self.config, now=NOW + timedelta(days=30), recovery_as_of_date=day)
        self.assertIsNone(lock)
        self.assertEqual(again['cycle_id'], result['cycle_id'])
        with self.assertRaises(CycleConflict):
            self.store.matching(request_key='manual-cycle:dated-test-0925', slot_utc=SLOT,
                config=self.config, recovery_as_of_date='2026-09-24')

    def test_recovery_date_bounds_and_fresh_acceptance(self):
        self.assertEqual(validate_recovery_as_of_date('2026-09-16', NOW), '2026-09-16')
        self.assertEqual(validate_recovery_as_of_date('2026-09-27', NOW), '2026-09-27')
        for day in ('2026-09-15', '2026-09-28', '2026-09-29', '20260925', '2026-09-31', '', None):
            with self.subTest(day=day), self.assertRaises(ValueError):
                validate_recovery_as_of_date(day, NOW)
        with self.assertRaisesRegex(ValueError, 'outside_closed_rolling14'):
            self.store.accept(request_key='manual-cycle:expired-test', slot_utc=SLOT,
                config=self.config, now=NOW + timedelta(days=1), recovery_as_of_date='2026-09-16')
        self.assertFalse(list(self.store.root.glob('*.json')))
        with self.assertRaisesRegex(ValueError, 'recovery_requires_manual_cycle'):
            self.store.accept(request_key='scheduled-test', slot_utc=SLOT,
                config=self.config, now=NOW, recovery_as_of_date='2026-09-25')

    def test_unavailable_accounting_only_publishes_retained_closed_facts(self):
        from contextlib import nullcontext
        from packages.application.sheet_vitrina_v1_closed_backlog import ClosedBacklogConflict
        for prior_ready in (False, True):
            with self.subTest(prior_ready=prior_ready):
                receipt, lock = self.accepted(key='retained-'+str(prior_ready),
                    slot='2026-09-29T'+('11' if prior_ready else '10')+':00:00+00:00')
                fake = CycleFake(self.root)
                class Backlog(EmptyClosedFixture):
                    def __init__(self, adapter):
                        super().__init__(adapter)
                        self.value={'dates':{'2026-09-25':dict(state='ready' if prior_ready else 'accepted',
                            sources={'stocks':dict(anchor='accepted',outcome='accepted')})}}
                        fake.backlog=self
                    def status(self):return self.value
                    def collect(self,*args,**kwargs):
                        self.entry.mark('closed_sources');return self.value
                    def prepare_retained(self,*args):
                        self.value['dates']['2026-09-27']=dict(state='accepted',retained_replay={},
                            sources={'sales_funnel_history':dict(anchor='accepted',outcome='accepted')})
                        return ()
                    def retained_replay(self,day):return day=='2026-09-27'
                    def record_ready(self,day):
                        assert day=='2026-09-27'
                        if self.value['dates'][day]['state']!='ready':
                            raise ClosedBacklogConflict('closed_ready_source_not_consumed:sales_funnel_history')
                        return {'date':day}
                    def can_replace_retained_ready(self,day,error):return day=='2026-09-27'
                    def compose(self,handle,day):
                        assert day=='2026-09-27';return handle
                    def merge_retained_ready(self,day,plan):return plan
                    def publication_dates(self):
                        return tuple(sorted(day for day,item in self.value['dates'].items() if item['state']=='ready'))
                def warehouse(*args):
                    fake.mark('warehouse')
                    return StageProof({'fbs_accounting_status':'unavailable'},({'policy':'unavailable'},))
                fake._cycle_warehouse=warehouse
                def dated(plan,*,retained_only=False,expected_business_date=None):
                    self.assertTrue(retained_only)
                    self.assertEqual(expected_business_date, '2026-09-29')
                    fake.events.append('retained_ready')
                    fake.backlog.value['dates']['2026-09-27']['state']='ready'
                    return {},StageProof({'ready':'committed'})
                fake._cycle_publish_dated_ready=dated
                def history(config,receipt,ready,*,backfill_dates,closed_receipt,before_child=None):
                    self.assertEqual(backfill_dates,('2026-09-25','2026-09-27') if prior_ready else ('2026-09-27',))
                    for day in backfill_dates:closed_receipt.value['dates'][day]['state']='acknowledged'
                    return fake.mark('rolling14')
                fake._cycle_history=history
                try:
                    with heavy_admitted(self.root,operation='cycle'), patch(
                            'packages.application.sheet_vitrina_v1_cycle.ClosedBacklog',Backlog), patch(
                            'packages.application.fbs_accounting_degraded.degraded_accounting_scope',return_value=nullcontext()):
                        result=run_cycle(fake,self.store,receipt,self.config,lambda _:None)
                finally:lock.close()
                self.assertEqual(result['status'],'degraded',result)
                self.assertEqual(fake.events.count('retained_ready'),1)
                self.assertEqual(fake.backlog.value['dates']['2026-09-25']['state'],'acknowledged' if prior_ready else 'accepted')
                stage=next(item for item in result['stages'] if item['stage']=='closed_ready')
                self.assertTrue(any(item['policy']=='deferred_accounting_unavailable' for item in stage['warnings']))

    def test_fixed_order_and_no_repeat_after_finish(self):
        receipt,lock=self.accepted();fake=CycleFake(self.root)
        try:
            with heavy_admitted(self.root, operation='cycle'):
                result=run_cycle(fake,self.store,receipt,self.config,lambda _:None)
        finally:lock.close()
        self.assertEqual(fake.events,list(STAGES[:7])+['derive']+list(STAGES[7:]))
        self.assertEqual(result['status'],'complete')
        prior,lock=self.accepted();self.assertIsNone(lock)
        self.assertEqual(prior['cycle_id'],result['cycle_id'])
        # A different key for the same slot cannot repeat completed stages.
        same,lock=self.accepted(key='another-key');self.assertIsNone(lock)
        self.assertEqual(same['cycle_id'],result['cycle_id'])
    def test_every_stage_failure_stops_and_receipt_records_uncertain_boundary(self):
        for fail in STAGES:
            with self.subTest(stage=fail):
                # distinct UTC slot per subtest, no automatic continuation of the first.
                receipt,lock=self.accepted(key=fail,slot=f'2026-09-29T{10+STAGES.index(fail):02}:00:00+00:00')
                fake=CycleFake(self.root,fail)
                try:
                    with heavy_admitted(self.root, operation='cycle'), self.assertRaises(CycleStageFailure):run_cycle(fake,self.store,receipt,self.config,lambda _:None)
                finally:lock.close()
                self.assertEqual(receipt['status'],'failed')
                self.assertEqual(receipt['current_stage'],fail)
                self.assertTrue(all(i['status']=='pending' for i in receipt['stages'][STAGES.index(fail)+1:]))
                self.assertEqual(fake.events.count('warehouse'),int(STAGES.index(fail)>=STAGES.index('warehouse')))
    def test_real_sqlite_lock_diagnostic_survives_reload_without_changing_failure(self):
        db = self.root / 'locked.sqlite3'
        owner = sqlite3.connect(db)
        other = sqlite3.connect(db, timeout=0)
        self.addCleanup(owner.close); self.addCleanup(other.close)
        owner.execute('create table test(value text)'); owner.commit()
        owner.execute('begin immediate')
        receipt, lock = self.accepted()
        fake = CycleFake(self.root)
        def blocked():
            fake.events.append('finance_sources')
            other.execute('insert into test values (?)', ('private-value',))
        fake._cycle_finance_sources = blocked
        try:
            with heavy_admitted(self.root, operation='cycle'), self.assertRaises(sqlite3.OperationalError):
                run_cycle(fake, self.store, receipt, self.config, lambda _:None)
        finally:
            lock.close(); owner.rollback()
        saved = self.store.read(receipt['cycle_id'])
        diagnostic = saved['error_diagnostic']
        self.assertEqual(diagnostic['stage'], 'finance_sources')
        cause = diagnostic['exceptions'][0]
        self.assertEqual(cause['message'], 'database is locked')
        if hasattr(sqlite3, 'SQLITE_BUSY'):
            self.assertEqual(cause['sqlite_errorcode'], sqlite3.SQLITE_BUSY)
        self.assertTrue(any(f['function'] == 'blocked' for f in cause['frames']))
        self.assertNotIn('private-value', json.dumps(saved))
        self.assertEqual(saved['summary']['publication']['status'], 'not_started')
        self.assertNotIn('warehouse', fake.events)
        prior, lease = self.accepted(); self.assertIsNone(lease)
        self.assertEqual(prior['cycle_id'], receipt['cycle_id'])

    def test_http_chain_keeps_status_and_frames_but_never_body_headers_or_url(self):
        from urllib.error import HTTPError
        receipt, lock = self.accepted()
        fake = CycleFake(self.root)
        def failed(*args):
            try:
                raise HTTPError('https://secret-host/?token=private-token', 500,
                    'private-response-body', {'Authorization': 'private-header'}, None)
            except HTTPError as exc:
                raise RuntimeError('private-wrapped-message') from exc
        fake._cycle_warehouse = failed
        try:
            with heavy_admitted(self.root, operation='cycle'), self.assertRaises(RuntimeError):
                run_cycle(fake, self.store, receipt, self.config, lambda _:None)
        finally:
            lock.close()
        saved = self.store.read(receipt['cycle_id'])
        self.assertEqual(saved['error_diagnostic']['exceptions'][1]['http_status'], 500)
        self.assertNotIn('private-', json.dumps(saved))
        self.assertNotIn('secret-host', json.dumps(saved))
        self.assertEqual(saved['summary']['failed_stage'], 'warehouse')

    def test_terminal_summary_distinguishes_publication_from_later_failure(self):
        for index, failure in enumerate((None, 'final_ready', 'rolling14')):
            with self.subTest(failure=failure):
                receipt, lock = self.accepted(key='summary-'+str(index),
                    slot=f'2026-09-29T{10+index:02}:00:00+00:00')
                fake = CycleFake(self.root, failure)
                try:
                    with heavy_admitted(self.root, operation='cycle'):
                        if failure:
                            with self.assertRaises(CycleStageFailure):
                                run_cycle(fake,self.store,receipt,self.config,lambda _:None)
                        else:
                            run_cycle(fake,self.store,receipt,self.config,lambda _:None)
                finally:
                    lock.close()
                saved = self.store.read(receipt['cycle_id'])
                self.assertEqual(saved['summary']['execution'], 'failed' if failure else 'complete')
                self.assertEqual(saved['summary']['publication']['status'],
                    'unknown' if failure == 'final_ready' else 'confirmed')
                self.assertEqual(saved['summary']['duration_ms'], 0)

    def test_diagnostic_failure_never_masks_domain_exception(self):
        receipt, lock = self.accepted(); fake = CycleFake(self.root, 'warehouse')
        try:
            with heavy_admitted(self.root, operation='cycle'), patch(
                    'packages.application.sheet_vitrina_v1_cycle.cycle_error_diagnostic',
                    side_effect=ValueError('broken observer')):
                with self.assertRaisesRegex(CycleStageFailure, 'offline_warehouse'):
                    run_cycle(fake,self.store,receipt,self.config,lambda _:None)
        finally:
            lock.close()
        saved = self.store.read(receipt['cycle_id'])
        self.assertEqual(saved['diagnostic_status'], 'unavailable')
        self.assertEqual(saved['summary']['execution'], 'failed')

    def test_optional_diagnostics_do_not_exceed_existing_receipt_budget(self):
        from packages.application.sheet_vitrina_v1_cycle import _observe_terminal
        receipt, lock = self.accepted()
        try:
            receipt.update(status='failed', finished_at=STAMP)
            # A pre-existing receipt just below the established budget must
            # remain writable even when the optional summary does not fit.
            receipt['padding'] = ''
            size = len(json.dumps(receipt, sort_keys=True, separators=(',', ':'),
                ensure_ascii=False).encode())
            receipt['padding'] = 'x' * (256 * 1024 - size - 10)
            self.store.write(receipt)
            _observe_terminal(receipt, RuntimeError('secret'))
            self.store.write(receipt)
            saved = self.store.read(receipt['cycle_id'])
            self.assertEqual(saved['status'], 'failed')
            self.assertEqual(saved['summary']['execution'], 'failed')
            self.assertEqual(saved['diagnostic_storage'], 'bounded_sidecar')
            self.assertNotIn('secret', json.dumps(saved['error_diagnostic']))
            # A later receipt cannot inherit a stale terminal sidecar.
            receipt.pop('summary', None)
            receipt.pop('error_diagnostic', None)
            # Identical base bytes still belong to a new atomic file revision.
            self.store.write(receipt)
            self.assertNotIn('summary', self.store.read(receipt['cycle_id']))
            from packages.application import sheet_vitrina_v1_cycle as cycle_module
            atomic = cycle_module._atomic
            def failed_evidence(path, value):
                if path.name.endswith('.evidence'):
                    raise OSError('auxiliary storage unavailable')
                return atomic(path, value)
            _observe_terminal(receipt, ValueError('new private body'))
            with patch.object(cycle_module, '_atomic', side_effect=failed_evidence):
                self.store.write(receipt)
            saved = self.store.read(receipt['cycle_id'])
            self.assertNotIn('summary', saved)  # Never resurrect the old sidecar.
            self.assertEqual(saved['status'], 'failed')
        finally:
            lock.close()

    def test_consumed_source_drift_never_derives_or_recollects(self):
        receipt,lock=self.accepted();fake=CycleFake(self.root,'source_drift')
        try:
            with heavy_admitted(self.root, operation='cycle'), self.assertRaises(CycleStageFailure):run_cycle(fake,self.store,receipt,self.config,lambda _:None)
        finally:lock.close()
        self.assertNotIn('derive',fake.events)
        self.assertEqual(fake.events.count('api_sources'),1)

    def test_fbs_quantity_recheck_before_warehouse(self):
        from apps import wb_fbs_complete_snapshot_smoke as fixture
        from packages.application.wb_fbs_warehouse_registry import REGISTRY_RUNS_TABLE, WbFbsWarehouseRegistry

        for index, (mode, retry, succeeds) in enumerate((
            ('stable', False, True), ('amount', True, True), ('twice', True, False),
            ('failed', False, False), ('provenance', False, False),
            ('mixed', False, False), ('midnight', False, False), ('midnight_wait', False, False),
        )):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                db = Path(tmp) / 'operational.sqlite3'
                fixture._seed(db)
                clock = fixture.Clock()
                clock.value = NOW
                registry = WbFbsWarehouseRegistry(db_path=db, runtime_dir=self.root, timestamp_factory=clock,
                    source=fixture.OfficialSource(), catalog_source=fixture.CatalogSource())
                registry.collect()  # A prior good snapshot must never count as the retry.
                # Both collections may start within one second in production.
                registry._now = lambda: clock.value.isoformat().replace('+00:00', 'Z')
                fake = CycleFake(self.root)
                fake.runtime.db_path = db
                fake.now_factory = lambda: clock.value
                fake.wb_fbs_warehouse_registry = registry
                sources = []

                def acquire(**kwargs):
                    condition = 'amount' if mode in ('twice', 'mixed', 'midnight', 'midnight_wait') else mode
                    if sources:
                        self.assertEqual(len(sources), 1)
                        condition = 'amount' if mode == 'twice' else 'stable'
                    registry.source = fixture.ConfirmationSource(condition)
                    registry.catalog_source = fixture.CatalogSource(drift=mode == 'mixed')
                    sources.append(registry.source)
                    try:
                        return Entry._cycle_fbs_generation(fake, **kwargs)
                    finally:
                        if mode == 'midnight':
                            clock.value += timedelta(days=1)

                fake._cycle_fbs_generation = acquire
                receipt, lock = self.accepted(key='quantity-' + mode, slot=f'2026-09-29T{10+index}:00:00+00:00')
                def tick(seconds):
                    clock.value += timedelta(seconds=seconds, days=int(mode == 'midnight_wait'))
                try:
                    with heavy_admitted(self.root, operation='cycle'), patch(
                            'packages.application.sheet_vitrina_v1_cycle.sleep', side_effect=tick):
                        if succeeds:
                            run_cycle(fake, self.store, receipt, self.config, lambda _: None)
                        else:
                            with self.assertRaises(FbsGenerationFailure):
                                run_cycle(fake, self.store, receipt, self.config, lambda _: None)
                finally:
                    lock.close()
                saved = self.store.read(receipt['cycle_id'])
                stage = next(s for s in saved['stages'] if s['stage'] == 'fbs_generation')
                self.assertEqual(len(sources), 1 + retry)
                for source in sources:
                    self.assertEqual(source.calls, {fixture.MOSCOW_WAREHOUSE_ID: 2, fixture.ORENBURG_WAREHOUSE_ID: 2})
                self.assertNotIn('rollover', saved)
                self.assertEqual('fbs_recheck' in stage, retry)
                if retry:
                    self.assertEqual(stage['fbs_recheck']['registry_run_sequence'], 2)
                if mode == 'amount':
                    with closing(sqlite3.connect(db)) as conn:
                        conn.row_factory = sqlite3.Row
                        rejected = dict(conn.execute(
                            f'SELECT * FROM {REGISTRY_RUNS_TABLE} WHERE run_sequence=2').fetchone())
                    self.assertTrue(FbsGenerationFailure(rejected).amount_only())
                    self.assertFalse(FbsGenerationFailure(dict(rejected, error='other; stock sources stable')).amount_only())
                    scope = json.loads(rejected['catalog_scope_json'])
                    scope['generation_diagnostics']['stock_confirmation_count'] += 1
                    rejected['catalog_scope_json'] = json.dumps(scope)
                    self.assertFalse(FbsGenerationFailure(rejected).amount_only())
                self.assertEqual(fake.events.count('api_sources'), 1)
                self.assertEqual(fake.events.count('finance_sources'), 1)
                self.assertEqual(fake.events.count('warehouse'), int(succeeds))
                self.assertEqual(fake.events.count('final_ready'), int(succeeds))
                if succeeds:
                    self.assertEqual(saved['final_versions']['fbs_run_sequence'], str(2 + retry))
                else:
                    self.assertEqual(saved['fbs_failure']['registry_run_sequence'], 2 + retry)
                    self.assertEqual(saved['summary']['publication']['status'], 'not_started')

    def test_fbs_failure_is_sanitized_and_survives_receipt_reload(self):
        secret = 'secret-provider-body'
        proof = {'seller_warehouse_id': 1988668, 'confirmation_complete': False,
                 'first_complete': True, 'reason_codes': ['confirmation_stock_request_failed', secret],
                 'confirmation_digest': secret, 'amount_change_count': True, 'raw_body': secret,
                 'changed_identities':[{'chrt_id':9001, 'nm_id':1235346302, 'raw_body':secret}] * 30}
        latest = {'run_id': 'fbsreg_' + 'a' * 28, 'run_sequence': 3654,
            'error': secret, 'catalog_scope_json': json.dumps({'stability': {'stock_sources_stable': False,
                'catalog_stable': secret}, 'generation_diagnostics': {'reason_codes': [secret, 'stock_sources_unstable'],
                'stock_confirmation_count': 100, 'stock_confirmations': [proof] * 100, 'raw_body': secret}})}
        receipt, lock = self.accepted()
        fake = CycleFake(self.root)
        def failed():
            fake.mark('fbs_generation')
            raise FbsGenerationFailure(latest)
        fake._cycle_fbs_generation = failed
        try:
            with heavy_admitted(self.root, operation='cycle'), self.assertRaises(FbsGenerationFailure):
                run_cycle(fake, self.store, receipt, self.config, lambda _:None)
        finally:
            lock.close()
        reloaded = CycleReceiptStore(self.root, lambda:STAMP).read(receipt['cycle_id'])
        diagnostic = reloaded['fbs_failure']
        self.assertNotIn(secret, json.dumps(reloaded))
        self.assertEqual(diagnostic['registry_run_id'], latest['run_id'])
        self.assertEqual(diagnostic['stability'], {'stock_sources_stable':False})
        self.assertEqual(len(diagnostic['stock_confirmations']), 8)
        self.assertNotIn('amount_change_count', diagnostic['stock_confirmations'][0])
        self.assertEqual(len(diagnostic['stock_confirmations'][0]['changed_identities']), 10)
        self.assertEqual(diagnostic['stock_confirmations'][0]['changed_identities'][0],
                         {'chrt_id':9001, 'nm_id':1235346302})
        stage = next(s for s in reloaded['stages'] if s['stage']=='fbs_generation')
        self.assertEqual(stage['fbs_failure'], diagnostic)
        self.assertEqual(reloaded['error_code'], 'fbs_new_complete_generation_missing')
        self.assertNotIn('warehouse', fake.events)
        self.assertEqual(fake.events.count('fbs_generation'), 1)
        self.assertEqual(FbsGenerationFailure(latest, 'new_generation_missing').diagnostic()['reason_codes'],
                         ['new_generation_missing'])
        self.assertEqual(FbsGenerationFailure(latest, 'generation_binding_mismatch').diagnostic()['reason_codes'],
                         ['generation_binding_mismatch'])
    def test_cycle_lock_blocks_another_os_process(self):
        import subprocess
        receipt,lock=self.accepted()
        script="""import fcntl,sys
with open(sys.argv[1],'rb') as stream:
 try:fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
 except BlockingIOError:print('busy')
 else:print('idle')
"""
        try:
            result=subprocess.check_output([sys.executable,'-c',script,str(self.root/'.sheet-vitrina-cycle.lock')],text=True)
            self.assertEqual(result.strip(),'busy')
        finally:lock.close()
        result=subprocess.check_output([sys.executable,'-c',script,str(self.root/'.sheet-vitrina-cycle.lock')],text=True)
        self.assertEqual(result.strip(),'idle')

    def test_request_payload_conflict_and_lock_owned_until_worker_finally(self):
        receipt,lock=self.accepted()
        try:
            prior,other=self.accepted();self.assertIsNone(other);self.assertEqual(prior['cycle_id'],receipt['cycle_id'])
            with self.assertRaisesRegex(CycleConflict,'cycle_request_conflict'):
                self.accepted(config=replace(self.config,budget_seconds=60))
            with self.assertRaisesRegex(CycleConflict,'cycle_busy'):
                self.accepted(key='new',slot='2026-09-29T18:00:00+00:00')
        finally:lock.close()
        prior,other=self.accepted();self.assertIsNone(other)
        self.assertEqual(prior['status'],'interrupted')
    def test_status_after_dead_owner_is_read_only_and_never_replays(self):
        receipt,lock=self.accepted();receipt['status']='running';receipt['stages'][0]['status']='running'
        self.store.write(receipt);lock.close()
        before=(self.store.root/(receipt['cycle_id']+'.json')).read_bytes()
        with patch('packages.application.sheet_vitrina_v1_cycle.process_identity',return_value=None):
            result=self.store.read(receipt['cycle_id'])
        self.assertEqual(result['status'],'interrupted')
        self.assertEqual((self.store.root/(receipt['cycle_id']+'.json')).read_bytes(),before)
        result,lock=self.accepted();self.assertIsNone(lock)
        self.assertEqual(result['status'],'interrupted')
    def test_atomic_internal_start_and_shared_maintenance_lifetime(self):
        entered,finish=threading.Event(),threading.Event();fake=CycleFake(self.root,blocking=(entered,finish))
        result=fake._start_sheet_cycle_job(request_key='start',slot_utc=SLOT,history_config=self.config)
        self.assertTrue(entered.wait(5));self.assertFalse(admission_idle(self.root)['idle'])
        second=fake._start_sheet_cycle_job(request_key='start',slot_utc=SLOT,history_config=self.config)
        self.assertEqual(second['cycle_id'],result['cycle_id'])
        # Ordinary conflicting refresh is atomically excluded at the shared store gate.
        busy=fake.operator_jobs.start(operation='refresh',runner=lambda _:self.fail('duplicate refresh'))
        self.assertEqual(busy['job_id'],result['job_id'])
        finish.set();fake.operator_jobs._threads[result['job_id']].join(5)
        self.assertTrue(admission_idle(self.root)['idle'])
        self.assertEqual(fake.events.count('api_sources'),1)
        self.assertEqual(self.store.read(result['cycle_id'])['status'],'complete')
    def test_worker_adapter_initialization_failure_terminalizes_receipt_and_releases(self):
        for index,target in enumerate(('adapter','closed')):
            with self.subTest(target=target):
                fake=CycleFake(self.root);key='init-failure-'+target
                slot=f'2026-09-29T{10+index*3:02}:00:00+00:00'
                context=(patch.object(fake,'_cycle_sources',side_effect=RuntimeError('private init detail'))
                    if target=='adapter' else patch('packages.application.sheet_vitrina_v1_cycle.ClosedBacklog',side_effect=RuntimeError('private init detail')))
                with context as constructor:
                    result=fake._start_sheet_cycle_job(request_key=key,slot_utc=slot,history_config=self.config)
                    thread=fake.operator_jobs._threads[result['job_id']];thread.join(5)
                    self.assertFalse(thread.is_alive());self.assertEqual(constructor.call_count,1)
                    receipt=self.store.read(result['cycle_id'])
                    self.assertEqual(receipt['status'],'failed');self.assertEqual(receipt['error_code'],'RuntimeError')
                    self.assertTrue(all(item['status']=='pending' for item in receipt['stages']))
                    self.assertEqual(fake.events,[])
                    self.assertTrue(admission_idle(self.root)['idle']);self.assertTrue(heavy_admission_status(self.root)['idle'])
                    prior=fake._start_sheet_cycle_job(request_key=key,slot_utc=slot,history_config=self.config)
                    self.assertEqual(prior['cycle_id'],receipt['cycle_id']);self.assertEqual(constructor.call_count,1)
                next_fake=CycleFake(self.root)
                next_result=next_fake._start_sheet_cycle_job(request_key='after-'+key,
                    slot_utc=f'2026-09-29T{11+index*3:02}:00:00+00:00',history_config=self.config)
                next_fake.operator_jobs._threads[next_result['job_id']].join(5)
                self.assertEqual(self.store.read(next_result['cycle_id'])['status'],'complete')
                self.assertEqual(next_fake.events.count('api_sources'),1)
    def test_operator_constructor_and_proven_no_start_cancellation_release(self):
        for failure in (RuntimeError,KeyboardInterrupt,SystemExit):
            for method in ('__init__','start'):
                with self.subTest(failure=failure,method=method):
                    fake=CycleFake(self.root)
                    with patch('threading.Thread.'+method,side_effect=failure):
                        with self.assertRaises(failure):fake.operator_jobs.start(operation='cycle',runner=lambda _:None)
                    self.assertTrue(admission_idle(self.root)['idle'])
                    self.assertFalse(fake.operator_jobs.active_job(operations=('cycle',)))
    def test_internal_start_constructor_cancel_terminalizes_accepted_receipt(self):
        for index,failure in enumerate((RuntimeError,KeyboardInterrupt,SystemExit)):
            fake=CycleFake(self.root)
            key='constructor-'+str(index)
            slot=f'2026-09-29T{10+index:02}:00:00+00:00'
            with patch('threading.Thread.__init__',side_effect=failure):
                with self.assertRaises(failure):fake._start_sheet_cycle_job(request_key=key,slot_utc=slot,history_config=self.config)
            receipt,lock=self.accepted(key=key,slot=slot)
            self.assertIsNone(lock);self.assertEqual(receipt['status'],'interrupted')
            self.assertEqual(fake.events,[]);self.assertTrue(admission_idle(self.root)['idle'])

    def test_pause_rejects_before_durable_accept_and_child_admission_failure_is_terminal(self):
        fake=CycleFake(self.root)
        with patch('packages.application.business_data_procedure_admission.barrier_status',return_value={'active':True}):
            with self.assertRaises(MaintenanceAdmissionBlocked):
                fake._start_sheet_cycle_job(request_key='paused',slot_utc=SLOT,history_config=self.config)
        self.assertFalse(self.store.root.exists());self.assertEqual(fake.events,[])
        with patch('packages.application.business_data_procedure_admission.admitted_thread',side_effect=MaintenanceAdmissionBlocked('skipped_maintenance')):
            with self.assertRaises(MaintenanceAdmissionBlocked):
                fake._start_sheet_cycle_job(request_key='child-declined',slot_utc=SLOT,history_config=self.config)
        receipt,lock=self.accepted(key='child-declined')
        self.assertIsNone(lock);self.assertEqual(receipt['status'],'interrupted')
        self.assertFalse(fake.operator_jobs.active_job(operations=('cycle',)))
        self.assertTrue(admission_idle(self.root)['idle']);self.assertEqual(fake.events,[])

    def test_native_spawn_cancellation_preserves_busy_before_and_after_bootstrap(self):
        fake=CycleFake(self.root);bootstrap=threading.Event();finish=threading.Event();entered=threading.Event()
        original_bootstrap=threading.Thread._bootstrap
        original_start=threading.Thread.start
        def gated(thread):
            assert bootstrap.wait(5)
            original_bootstrap(thread)
        def interrupted_start(thread):
            thread._started.wait=lambda timeout=None: (_ for _ in ()).throw(KeyboardInterrupt())
            original_start(thread)
        def work(_):entered.set();assert finish.wait(5);return {}
        with patch('threading.Thread._bootstrap',gated),patch('threading.Thread.start',interrupted_start):
            with self.assertRaises(KeyboardInterrupt):fake.operator_jobs.start(operation='cycle',runner=work)
        active=fake.operator_jobs.active_job(operations=('cycle',));thread=fake.operator_jobs._threads[active['job_id']]
        self.assertFalse(admission_idle(self.root)['idle']);self.assertFalse(thread.is_alive())
        self.assertFalse(heavy_admission_status(self.root)['idle'])
        second=fake.operator_jobs.start(operation='cycle',runner=lambda _:self.fail('second child'))
        self.assertEqual(second['job_id'],active['job_id'])
        bootstrap.set();self.assertTrue(entered.wait(5))
        second=fake.operator_jobs.start(operation='cycle',runner=lambda _:self.fail('second child'))
        self.assertEqual(second['job_id'],active['job_id'])
        finish.set();thread.join(5);self.assertTrue(admission_idle(self.root)['idle'])
        self.assertTrue(heavy_admission_status(self.root)['idle'])
    def test_capture_degradation_never_fabricates_accepted_operands(self):
        value=summary();slot=value['slots'][0]
        for policy in ('accepted_partial','accepted_retained','archive_only','temporal_role_unavailable'):
            slot['policy']=policy
            self.assertTrue(validate_collection(value).warnings)
        slot.update(policy='unavailable',accepted=False,accepted_digest='',kind='missing')
        self.assertTrue(validate_collection(value).warnings)
        slot['accepted_digest']='forged'
        with self.assertRaisesRegex(CycleStageFailure,'collection_accepted_proof_inconsistent'):validate_collection(value)
        slot.update(accepted=True,accepted_digest='forged',policy='accepted_complete')
        with self.assertRaisesRegex(CycleStageFailure,'collection_accepted_digest_changed'):validate_collection(value)
        slot.update(accepted=False,accepted_digest='',policy='unavailable',kind='invented')
        with self.assertRaises(CycleStageFailure):validate_collection(value)
        value['collection_complete']=False
        with self.assertRaisesRegex(CycleStageFailure,'collection_proof_missing'):validate_collection(value)
        value.update(collection_complete=True,full_scope=False)
        with self.assertRaisesRegex(CycleStageFailure,'collection_full_scope_required'):validate_collection(value,require_full_scope=True)
    def test_completed_full_capture_missing_sources_do_not_block_independent_domains(self):
        for failure in ('', 'warehouse'):
            with self.subTest(failure=failure):
                value=summary();value['slots']=[]
                for key,kind in (('spp','missing'),('spp_proxy','closure_exhausted'),
                                 ('stocks','not_available'),('wb_buyer_authenticated','incomplete'),('fin_report_daily','error')):
                    value['slots'].append(dict(source_key=key,temporal_slot='today_current',date='2026-09-29',
                        kind=kind,latest_attempt_kind=kind,accepted=False,accepted_digest='',outcome_digest='absent',policy='unavailable'))
                fake=CycleFake(self.root,fail=failure)
                fake.sheet_plan_block.collected_source_summary=lambda handle:value
                receipt,lock=self.accepted(key='isolated-'+failure,slot=f'2026-09-29T{12 if failure else 9:02}:00:00+00:00')
                try:
                    with heavy_admitted(self.root,operation='cycle'):
                        if failure:
                            with self.assertRaisesRegex(CycleStageFailure,'offline_warehouse'):run_cycle(fake,self.store,receipt,self.config,lambda _:None)
                        else:run_cycle(fake,self.store,receipt,self.config,lambda _:None)
                finally:lock.close()
                self.assertEqual(fake.events.count('api_sources'),1)
                self.assertIn('finance_sources',fake.events);self.assertIn('fbs_generation',fake.events)
                self.assertIn('warehouse',fake.events)
                self.assertEqual(receipt['stages'][1]['status'],'degraded')
                captured=json.loads(receipt['stages'][1]['versions']['source_capture_outcomes'])
                self.assertTrue(all(not slot['accepted'] and not slot['accepted_digest'] for slot in captured))
                if not failure:
                    self.assertEqual(fake.events,list(STAGES[:7])+['derive']+list(STAGES[7:]))
                    self.assertEqual(receipt['status'],'degraded')
                else:self.assertNotIn('derive',fake.events)
    def test_history_delegates_exact_owned_context_and_fixed_dates(self):
        # Completion/FD/terminal predicates live in the actual Linux worker suite.
        # This checks the public canonical factory boundary without constructing
        # an adapter/compiler or granting authority to a fake proof dictionary.
        from packages.application.business_data_heavy_admission import require_heavy_owner
        from types import ModuleType
        runtime=SimpleNamespace(runtime_dir=self.root,db_path=self.root/'db')
        config=replace(self.config,candidate_root=Path(self.tmp.name+'-history').resolve())
        cycle_owner={'job_id':'same-job','cycle_id':'same-cycle'}
        dates=('2026-04-01','2026-04-02');closed=object()
        terminal={'status':'published','edition_id':'exact-edition','completed':True}
        calls=[]
        worker=SimpleNamespace(complete=lambda now,**kwargs:
            (calls.append((now,kwargs)),terminal)[1])
        module=ModuleType('packages.application.owned_history_worker')
        @contextmanager
        def factory(**kwargs):
            self.assertEqual(require_heavy_owner(self.root).operation,'cycle')
            self.assertIs(kwargs['runtime'],runtime);self.assertIs(kwargs['config'],config)
            self.assertIs(kwargs['cycle_owner'],cycle_owner)
            yield worker
        module.owned_history_worker=factory
        with patch.dict(sys.modules,{module.__name__:module}), \
             heavy_admitted(self.root,operation='cycle'):
            result=history.build_owned_cycle_history(runtime=runtime,config=config,
                cycle_owner=cycle_owner,now=NOW,backfill_dates=dates,closed_receipt=closed)
        self.assertIs(result,terminal);self.assertEqual(len(calls),1)
        self.assertIs(calls[0][0],NOW);self.assertIs(calls[0][1]['backfill_dates'],dates)
        self.assertIs(calls[0][1]['closed_receipt'],closed)

    def test_history_delegated_failure_and_actual_owner_guard_propagate(self):
        from types import ModuleType
        runtime=SimpleNamespace(runtime_dir=self.root,db_path=self.root/'db')
        module=ModuleType('packages.application.owned_history_worker')
        entered=[]
        class WorkerTerminalFailure(ValueError):pass
        @contextmanager
        def factory(**kwargs):
            entered.append(kwargs)
            def complete(*args,**kwargs):raise WorkerTerminalFailure('exact-native-drift')
            yield SimpleNamespace(complete=complete)
        module.owned_history_worker=factory
        with patch.dict(sys.modules,{module.__name__:module}):
            with heavy_admitted(self.root,operation='cycle'):
                with self.assertRaisesRegex(WorkerTerminalFailure,'exact-native-drift'):
                    history.build_owned_cycle_history(runtime=runtime,config=self.config,
                        cycle_owner={},now=NOW)
            self.assertEqual(len(entered),1)
            with heavy_admitted(self.root,operation='warehouse'):
                with self.assertRaisesRegex(RuntimeError,'actual owned cycle'):
                    history.build_owned_cycle_history(runtime=runtime,config=self.config,
                        cycle_owner={},now=NOW)
            self.assertEqual(len(entered),1)


class SourceAndAdmissionTests(unittest.TestCase):
    def test_moscow_midnight_rechecks_same_finance_window_and_rejects_real_changes(self):
        from packages.application.sheet_vitrina_v1_cycle import (
            CycleDateRollover, finance_raw_proof)
        clock = [datetime(2026, 12, 28, 20, 58, tzinfo=timezone.utc)]
        first = date(2026, 12, 14)
        with TemporaryDirectory() as temp:
            block = WbFinanceDailyBlock(Path(temp), now_factory=lambda: clock[0])
            block.ensure_schema()
            _seed_canonical_cost(block.db_path)
            block._store_complete_raw(first, _rows(first), 'fixture')
            block.project_pointer(first)
            with closing(sqlite3.connect(block.db_path)) as conn, conn:
                conn.execute('CREATE TABLE sheet_vitrina_v1_warehouse_functional_active(slot,version_id)')
                conn.execute("INSERT INTO sheet_vitrina_v1_warehouse_functional_active VALUES(1,'active')")
            entry = SimpleNamespace(runtime=SimpleNamespace(runtime_dir=Path(temp), db_path=block.db_path),
                wb_finance_daily_block=block, wb_finance_weekly_block=block, now_factory=block.now_factory)
            proof = Entry._cycle_daily_projection(entry)
            self.assertEqual(proof.versions['daily_projection_first'], first.isoformat())
            material = dict(proof.versions, functional_version='active', fbs_book='bound')
            stock = dict(generation_id='stock', generation_digest='digest')
            fbs = dict(fbs_generation='stock', fbs_digest='digest', fbs_business_date='2026-12-29')
            with patch.object(block, '_pin_active_cost', side_effect=AssertionError('raw proof loaded prices')):
                finance = finance_raw_proof(entry)
            clock[0] += timedelta(minutes=5)
            self.assertEqual(block.build_daily_payload()['days'], [])
            check = Entry._cycle_validate_predecessors
            with (patch('packages.application.official_fbs_stock_read.read_complete_official_fbs_stock',
                        return_value=stock),
                  patch('packages.application.fbs_accounting_runtime.load', return_value=(None, 'bound'))):
                with patch.object(block, '_pin_active_cost', wraps=block._pin_active_cost) as pin:
                    check(entry, finance, fbs, material)
                    pin.assert_called_once()
                for changed in (dict(fbs_book='other'), dict(functional_version='other')):
                    with self.assertRaisesRegex(CycleStageFailure, 'cycle_material_version_changed'):
                        check(entry, finance, fbs, {**material, **changed})
                with closing(sqlite3.connect(block.db_path)) as conn, conn:
                    conn.execute("UPDATE wb_finance_daily_aggregates SET metrics_json='{}'")
                with self.assertRaisesRegex(CycleStageFailure, 'cycle_material_version_changed'):
                    check(entry, finance, fbs, material)
                block.project_pointer(first)
                block._record_failure(date(2026, 12, 28), 'waiting', 'new report')
                with self.assertRaisesRegex(CycleStageFailure, 'cycle_material_version_changed'):
                    check(entry, finance, fbs, material)
                clock[0] += timedelta(days=1)
                with self.assertRaises(CycleDateRollover):
                    check(entry, finance, fbs, material)
                block._store_complete_raw(date(2026, 12, 28), _rows(date(2026, 12, 28)), 'new')
                with self.assertRaisesRegex(CycleStageFailure, 'cycle_finance_source_changed'):
                    check(entry, finance, fbs, material)

    def test_daily_provisional_waiting_and_retained_failure_are_truthful_dated_proofs(self):
        day=date(2026,9,28)
        for retained in (False,True):
            with TemporaryDirectory() as temp:
                block=WbFinanceDailyBlock(Path(temp),seller_id='seller-1',now_factory=lambda:NOW)
                block.ensure_schema();_seed_canonical_cost(block.db_path)
                if retained:
                    raw=block._store_complete_raw(day,_rows(day),'sha256:fixture');block.project_pointer(day)
                    provisional=daily_report_proof(block)
                    self.assertEqual(provisional.warnings[0]['status'],'loaded_preliminary')
                    self.assertEqual(provisional.warnings[0]['policy'],'accepted_provisional')
                    self.assertEqual(provisional.warnings[0]['batch_id'],raw['batch_id'])
                block._record_failure(day,'waiting','official not complete')
                waiting=daily_report_proof(block).warnings[0]
                self.assertEqual(waiting['status'],'waiting')
                self.assertEqual(waiting['policy'],'accepted_retained_after_waiting' if retained else 'official_waiting')
                for status in ('error_loading','rate_limited'):
                    block._record_failure(day,status,'fixture failure')
                    self.assertNotIn(day,block.due_days(max_days=14))
                    self.assertEqual(block.repair_visible_projections()['status'],'ok')
                    entry=SimpleNamespace(runtime=SimpleNamespace(runtime_dir=Path(temp)),
                        wb_finance_daily_block=block,now_factory=lambda:NOW)
                    if not retained:
                        with self.assertRaisesRegex(CycleStageFailure,'daily_failed_operand_unavailable'):
                            Entry._cycle_daily_projection(entry)
                        continue
                    proof=Entry._cycle_daily_projection(entry)
                    warning=next(item for item in proof.warnings if item['date']==day.isoformat())
                    self.assertEqual(warning['status'],status)
                    self.assertEqual(warning['projection_status'],status)
                    self.assertEqual(warning['policy'],'accepted_retained_after_failed_attempt')
                    self.assertTrue(warning['accepted']);self.assertFalse(warning['attempted'])
                    self.assertEqual(warning['batch_id'],raw['batch_id'])
                    self.assertEqual(warning['content_hash'],raw['content_hash'])

    def test_daily_fresh_failure_and_backoff_require_retained_operand_before_weekly_effects(self):
        from apps.wb_finance_daily_smoke import _Client
        day=date(2026,9,28)
        for retained in (False,True):
            with TemporaryDirectory() as temp:
                root=Path(temp);block=WbFinanceDailyBlock(root,seller_id='seller-1',now_factory=lambda:NOW)
                block.ensure_schema();_seed_canonical_cost(block.db_path)
                with closing(sqlite3.connect(block.db_path)) as conn,conn:
                    conn.execute("UPDATE wb_finance_daily_config SET initial_day=?",(day.isoformat(),))
                if retained:
                    raw=block._store_complete_raw(day,_rows(day),'sha256:fixture');block.project_pointer(day)
                weekly_events=[]
                weekly=SimpleNamespace(seller_id='seller-1',recover_receipted_split_outbox=lambda:{'status':'clean'},
                    due_tick_week=lambda:None,refresh_recent_spp=lambda:weekly_events.append('spp') or {'status':'ok'})
                entry=SimpleNamespace(runtime=SimpleNamespace(runtime_dir=root,db_path=block.db_path),
                    wb_finance_daily_block=block,wb_finance_weekly_block=weekly)
                with patch('packages.adapters.wb_finance_api.WbFinanceApiClient',return_value=_Client(rate_limited=True)):
                    for index in range(2):  # First attempted failure, then backoff without refetch.
                        if not retained:
                            with self.assertRaisesRegex(CycleStageFailure,'daily_failed_operand_unavailable'):
                                Entry._cycle_finance_sources(entry)
                            self.assertEqual(weekly_events,[])
                            continue
                        proof=Entry._cycle_finance_sources(entry)
                        warning=proof.warnings[0]
                        self.assertEqual(warning['status'],'rate_limited')
                        self.assertEqual(warning['policy'],'accepted_retained_after_failed_attempt')
                        self.assertEqual(warning['attempted'],index==0)
                        self.assertEqual(warning['batch_id'],raw['batch_id'])
                self.assertEqual(len(weekly_events),2 if retained else 0)

    def test_daily_pointer_batch_mismatch_is_not_waiting_or_retained_success(self):
        with TemporaryDirectory() as temp:
            block=WbFinanceDailyBlock(Path(temp),seller_id='seller-1',now_factory=lambda:NOW)
            block.ensure_schema();_seed_canonical_cost(block.db_path);day=date(2026,9,28)
            block._store_complete_raw(day,_rows(day),'sha256:fixture');block.project_pointer(day)
            block._record_failure(day,'waiting','fixture waiting')
            with closing(sqlite3.connect(block.db_path)) as conn,conn:
                conn.execute("UPDATE wb_finance_daily_pointers SET content_hash='foreign'")
            with self.assertRaisesRegex(CycleStageFailure,'daily_accepted_operand_invalid'):
                daily_report_proof(block)

    def test_daily_proof_uses_canonical_split_raw_store(self):
        from apps.wb_finance_daily_smoke import _split_backup_contract
        original=WbFinanceDailyBlock.build_daily_payload
        observed=[]
        def read(block, **kwargs):
            payload=original(block, **kwargs)
            observed.append(daily_report_proof(block,payload=payload))
            return payload
        with patch.object(WbFinanceDailyBlock,'build_daily_payload',read):
            _split_backup_contract()
        self.assertTrue(observed)
        self.assertEqual(observed[-1].warnings[0]['policy'],'accepted_provisional')
        self.assertTrue(observed[-1].warnings[0]['batch_id'])

    def test_daily_readback_cannot_bind_old_metrics_to_a_new_equal_count_batch(self):
        with TemporaryDirectory() as temp:
            block=WbFinanceDailyBlock(Path(temp),seller_id='seller-1',now_factory=lambda:NOW)
            block.ensure_schema();_seed_canonical_cost(block.db_path);day=date(2026,9,28)
            block._store_complete_raw(day,_rows(day),'sha256:before');block.project_pointer(day)
            payload=block.build_daily_payload()
            changed=_rows(day);changed[0]['quantity']=int(changed[0]['quantity'])+3
            block._store_complete_raw(day,changed,'sha256:after')
            with self.assertRaisesRegex(CycleStageFailure,'daily_accepted_operand_invalid'):
                daily_report_proof(block,payload=payload)
            block.project_pointer(day)
            self.assertNotEqual(payload['days'][0]['metrics'],block.build_daily_payload()['days'][0]['metrics'])
            with self.assertRaisesRegex(CycleStageFailure,'daily_accepted_operand_invalid'):
                daily_report_proof(block,payload=payload)

    def test_daily_canonical_backlog_attempt_outside_visible14_keeps_dated_raw_binding(self):
        with TemporaryDirectory() as temp:
            block=WbFinanceDailyBlock(Path(temp),seller_id='seller-1',now_factory=lambda:NOW)
            block.ensure_schema();_seed_canonical_cost(block.db_path);day=date(2026,9,28)
            raw=block._store_complete_raw(day,_rows(day),'sha256:backlog')
            block.now_factory=lambda:NOW+timedelta(days=15)
            attempt=block.project_pointer(day)
            self.assertEqual(attempt['status'],'completed')
            self.assertEqual(block.build_daily_payload()['days'],[])
            proof=daily_report_proof(block,attempts=[attempt])
            item=json.loads(proof.versions['daily_report_proofs'])[0]
            self.assertEqual(item['date'],day.isoformat());self.assertEqual(item['batch_id'],raw['batch_id'])
            self.assertEqual(item['projection_status'],'outside_visible14');self.assertTrue(item['accepted'])

    def test_bound_canonical_finance_attempts_once_and_records_only_small_receipts(self):
        events=[]
        daily=SimpleNamespace(tick=lambda client,max_days:events.append(('daily',max_days)) or
            {'status':'ok','recovered':[],'days':[{'report_day':'2026-09-28','status':'waiting'}]})
        weekly=SimpleNamespace(
            recover_receipted_split_outbox=lambda:events.append('recovery') or {'status':'clean'},
            due_tick_week=lambda:('from','to'),
            sync_week=lambda start,end,client:events.append(('weekly',start,end)) or
                {'status':'completed','storage_outbox':{'batch_id':'batch','event_id':'event','sequence_no':7,'raw':'not-retained'}},
            refresh_recent_spp=lambda:events.append('spp') or {'status':'ok'})
        with TemporaryDirectory() as temp:
            entry=SimpleNamespace(runtime=SimpleNamespace(runtime_dir=Path(temp)),
                wb_finance_daily_block=daily,wb_finance_weekly_block=weekly)
            with patch('packages.adapters.wb_finance_api.WbFinanceApiClient',return_value=object()), \
                 patch('packages.application.sheet_vitrina_v1_cycle.finance_raw_proof',return_value={'daily_raw':'daily','weekly_raw':'weekly'}), \
                 patch('packages.application.sheet_vitrina_v1_cycle.daily_report_proof',return_value=StageProof({'daily_report_proofs':'[]'},
                    ({'source_key':'canonical_finance_daily','status':'waiting','policy':'official_waiting'},))):
                proof=Entry._cycle_finance_sources(entry)
        self.assertEqual(events,[('daily',2),'recovery',('weekly','from','to'),'spp'])
        self.assertEqual(json.loads(proof.versions['finance_outbox_receipt']),
            {'batch_id':'batch','event_id':'event','sequence_no':7})
        self.assertNotIn('not-retained',repr(proof));self.assertEqual(proof.warnings[0]['policy'],'official_waiting')

    def test_bound_fbs_requires_a_new_full_generation_and_never_certifies_last_good(self):
        from apps import wb_fbs_complete_snapshot_smoke as fbs_fixture
        from packages.application.wb_fbs_warehouse_registry import WbFbsWarehouseRegistry
        with TemporaryDirectory() as temp:
            root=Path(temp);db=root/'operational.sqlite3';fbs_fixture._seed(db)
            clock=fbs_fixture.Clock()
            registry=WbFbsWarehouseRegistry(db_path=db,runtime_dir=db.parent,timestamp_factory=clock,
                source=fbs_fixture.OfficialSource(),catalog_source=fbs_fixture.CatalogSource())
            registry.collect()
            entry=SimpleNamespace(runtime=SimpleNamespace(db_path=db),
                wb_fbs_warehouse_registry=registry,now_factory=lambda:clock.value)
            proof=Entry._cycle_fbs_generation(entry)
            self.assertEqual(proof.versions['fbs_run_sequence'],'2')
            self.assertTrue(proof.versions['fbs_catalog'].startswith('sha256:'))
            self.assertTrue(proof.versions['fbs_mapping'].startswith('sha256:'))
            with patch.object(registry,'collect',return_value={'status':'last_good'}):
                with self.assertRaisesRegex(CycleStageFailure,'fbs_new_complete_generation_missing'):
                    Entry._cycle_fbs_generation(entry)
            bad=WbFbsWarehouseRegistry(db_path=db,runtime_dir=db.parent,timestamp_factory=clock,
                source=fbs_fixture.OfficialSource(),catalog_source=fbs_fixture.CatalogSource(drift=True))
            entry.wb_fbs_warehouse_registry=bad
            with self.assertRaisesRegex(CycleStageFailure,'fbs_new_complete_generation_missing'):
                Entry._cycle_fbs_generation(entry)

    def test_fbs_catalog_hash_retains_original_scope_and_excludes_only_diagnostics(self):
        from apps import wb_fbs_complete_snapshot_smoke as fixture
        from packages.application.wb_fbs_warehouse_registry import WbFbsWarehouseRegistry, _complete_source_generation
        from packages.application.ready_publication import readonly, canonical, digest
        with TemporaryDirectory() as temp:
            db = Path(temp) / 'operational.sqlite3'
            fixture._seed(db)
            clock = fixture.Clock()
            registry = WbFbsWarehouseRegistry(db_path=db, runtime_dir=db.parent, timestamp_factory=clock,
                source=fixture.OfficialSource(), catalog_source=fixture.CatalogSource())
            registry.collect()
            entry = SimpleNamespace(runtime=SimpleNamespace(db_path=db),
                wb_fbs_warehouse_registry=registry, now_factory=lambda:clock.value)
            proof = Entry._cycle_fbs_generation(entry)
            with readonly(db) as conn:
                scope = dict(_complete_source_generation(conn)['catalog_scope'])
            self.assertIn('generation_diagnostics', scope)
            del scope['generation_diagnostics']
            self.assertEqual(proof.versions['fbs_catalog'], digest(canonical(scope)))
            def with_changed_diagnostics(conn):
                generation = _complete_source_generation(conn)
                generation['catalog_scope']['generation_diagnostics'] = {'arbitrary':'different operational metadata'}
                return generation
            with patch('packages.application.wb_fbs_warehouse_registry._complete_source_generation',
                side_effect=with_changed_diagnostics):
                changed = Entry._cycle_fbs_generation(entry)
            self.assertEqual(changed.versions['fbs_catalog'], proof.versions['fbs_catalog'])

    def test_partial_new_fbs_never_reads_stale_last_good_across_business_midnight(self):
        from apps import wb_fbs_complete_snapshot_smoke as fixture
        from packages.application.wb_fbs_warehouse_registry import WbFbsWarehouseRegistry
        for current_hour in (17, 19):
            with self.subTest(hour=current_hour), TemporaryDirectory() as temp:
                db = Path(temp) / 'operational.sqlite3'
                fixture._seed(db)
                clock = fixture.Clock()
                clock.value = datetime(2026, 10, 8, 16, 42, tzinfo=timezone.utc)
                prior = WbFbsWarehouseRegistry(db_path=db, runtime_dir=db.parent, timestamp_factory=clock,
                    source=fixture.OfficialSource(), catalog_source=fixture.CatalogSource()).collect()
                clock.value = datetime(2026, 10, 8, current_hour, 16, tzinfo=timezone.utc)
                source = fixture.ConfirmationSource('amount')
                registry = WbFbsWarehouseRegistry(db_path=db, runtime_dir=db.parent, timestamp_factory=clock,
                    source=source, catalog_source=fixture.CatalogSource())
                entry = SimpleNamespace(runtime=SimpleNamespace(db_path=db),
                    wb_fbs_warehouse_registry=registry, now_factory=lambda:clock.value)
                with patch('packages.application.official_fbs_stock_read.read_complete_official_fbs_stock',
                    side_effect=ValueError('official_snapshot_not_fresh_current_day')) as reader:
                    with self.assertRaises(FbsGenerationFailure) as raised:
                        Entry._cycle_fbs_generation(entry)
                reader.assert_not_called()
                diagnostic = raised.exception.diagnostic()
                self.assertEqual(diagnostic['registry_run_sequence'], 2)
                self.assertNotEqual(diagnostic['registry_run_id'], prior['source_generation']['generation_id'])
                self.assertIn('stock_amount_changed', diagnostic['reason_codes'])
                self.assertFalse(diagnostic['stability']['stock_sources_stable'])
                self.assertEqual(source.calls, {fixture.MOSCOW_WAREHOUSE_ID:2, fixture.ORENBURG_WAREHOUSE_ID:2})
                with patch.object(registry, 'collect', return_value={'status':'last_good'}), \
                    patch('packages.application.official_fbs_stock_read.read_complete_official_fbs_stock') as reader:
                    with self.assertRaises(FbsGenerationFailure) as unchanged:
                        Entry._cycle_fbs_generation(entry)
                    self.assertEqual(unchanged.exception.diagnostic()['reason_codes'], ['new_generation_missing'])
                    reader.assert_not_called()

    def test_owned_summary_copies_and_real_source_failure_policy(self):
        case=local_fixture.LocalDeriveTests();case.setUp()
        try:
            handle=case.sources.collect_sources(**case.kwargs)
            proof=case.sources.collected_source_summary(handle)
            self.assertTrue(all(item['accepted_digest'] for item in proof['slots']))
            proof['slots'].clear()
            self.assertEqual(len(case.sources.collected_source_summary(handle)['slots']),2)
            self.assertTrue(all('payload' not in slot and 'items' not in slot for slot in case.sources.collected_source_summary(handle)['slots']))
            with self.assertRaises(ValueError):case.sources.collected_source_summary(CollectedLivePlanSources())
        finally:case.doCleanups()
    def test_actual_partial_ad_contract_and_partial_finance_fail_closed(self):
        # Use the production candidate predicate via the owned summary, not hand-authored accepted=True.
        case=local_fixture.LocalDeriveTests();case.setUp()
        try:
            handle=case.sources.collect_sources(**case.kwargs)
            collected=case.sources._owned_collection(handle).sources
            status,payload=next(iter(collected.slots.values()))
            status=replace(status,source_key='ads_compact',kind='incomplete',column_date='2026-09-28',snapshot_date='2026-09-28',covered_count=1)
            data=SimpleNamespace(kind='incomplete',temporal_snapshot_acceptable=True,snapshot_date='2026-09-28',diagnostics=dict(partial_observation_contract='ads_partial_observed_v1',
                completeness_state='partial',zero_fill_applied=False,source_date='2026-09-28',source_observed_at=STAMP,
                observed_campaign_ids=[1],dated_roster_state='unqualified'))
            collected.slots={('offline',):(status,data)}
            collected.effects['collection_diagnostics']['source_slots']=[dict(source_key=status.source_key,
                slot_kind=status.temporal_slot,requested_date=status.column_date,origin='upstream_fetch')]
            proof=case.sources.collected_source_summary(handle)
            self.assertTrue(validate_collection(proof).warnings)
            data.snapshot_date='2026-09-27'
            with self.assertRaisesRegex(CycleStageFailure,'payload_date_mismatch'):
                validate_collection(case.sources.collected_source_summary(handle))
            data.snapshot_date='2026-09-28'
            data.diagnostics['zero_fill_applied']=True
            with self.assertRaises(CycleStageFailure):validate_collection(case.sources.collected_source_summary(handle))
            data.diagnostics['zero_fill_applied']=False
            data.kind='success'
            data.diagnostics['pagination']={'complete':False,'terminal_status':200}
            collected.slots={('offline',):(replace(status,source_key='fin_report_daily',kind='success',diagnostics=data.diagnostics),data)}
            collected.effects['collection_diagnostics']['source_slots'][0]['source_key']='fin_report_daily'
            with self.assertRaisesRegex(CycleStageFailure,'unproved_success_payload'):
                validate_collection(case.sources.collected_source_summary(handle))
        finally:case.doCleanups()
    def test_dated_full_manual_retries_exhaustion_and_publishes_native_partial_history(self):
        from apps import sheet_vitrina_v1_closed_backlog_smoke as full_fixture
        from packages.application.web_vitrina_history_live_adapter import update_live_history
        case = full_fixture.BacklogTests(); case.setUp()
        try:
            day = full_fixture.DAYS[0]
            # A newer normal Ready stays the default after old-date publication.
            case.publish(case.main())
            case.pending(day, state=live.CLOSURE_STATE_EXHAUSTED, attempt_count=9,
                last_attempt_at=full_fixture.STAMP)
            counter = case.counters['seller_funnel_block']
            counter.request_dates.clear()
            handle = case.sources.collect_sources(as_of_date=day, execution_mode='manual_operator')
            self.assertEqual(counter.request_dates.count(day), 1)
            self.assertFalse(case.sources.collected_source_summary(handle)['full_scope'])
            observed = case.sources.collected_source_summary(handle, allow_manual_full_scope=True)
            self.assertTrue(validate_collection(observed, require_full_scope=True).versions)
            plan = case.publish(handle)
            self.assertEqual(plan.as_of_date, day)
            self.assertEqual(case.runtime.load_sheet_vitrina_ready_snapshot().as_of_date, '2026-04-19')
            self.assertNotIn('onec_stocks', {slot['source_key'] for slot in observed['slots']})
            self.assertFalse(any(slot['policy'] == 'archive_only' for slot in observed['slots']))
            adapter, store, config = case.native()
            result = update_live_history(adapter=adapter, runtime=case.runtime, store=store, rolling14=True)
            self.assertEqual(result['status'], 'published', result)
            self.assertIn(day, store.edition()['days'])
            # Full manual still refuses omitted or selector-limited sources.
            sources = case.sources._owned_collection(handle).sources
            sources.effects['collection_diagnostics']['source_slots'].pop(0)
            with self.assertRaisesRegex(CycleStageFailure, 'collection_capture_incomplete|collection_full_scope_incomplete'):
                case.sources.collected_source_summary(handle, allow_manual_full_scope=True)
        finally:
            case.doCleanups()

    def test_real_full_capture_missing_spp_and_partial_stock_display_publish_truthful_error(self):
        from apps import sheet_vitrina_v1_closed_backlog_smoke as full_fixture
        case=full_fixture.BacklogTests();case.setUp()
        try:
            # Canonical main capture, all groups and original dates, no selector.
            stock=case.counters['stocks_block']
            def partial(request):
                stock.request_dates.append(request.snapshot_date)
                return SimpleNamespace(result=SimpleNamespace(kind='incomplete',snapshot_date=request.snapshot_date,
                    temporal_snapshot_acceptable=False,requested_count=len(request.nm_ids),covered_count=1,
                    missing_nm_ids=list(request.nm_ids[1:]),items=[SimpleNamespace(nm_id=request.nm_ids[0],stock_total=7)],
                    detail='fixture_partial_stock'))
            with patch.object(case.counters['spp_block'],'execute',side_effect=RuntimeError('private provider response')) as spp, \
                 patch.object(stock,'execute',side_effect=partial):
                handle=case.main()
            source_summary=case.sources.collected_source_summary(handle)
            proof=validate_collection(source_summary,require_full_scope=True)
            self.assertTrue(proof.warnings)
            self.assertEqual(spp.call_count,1)  # yesterday current-only rollover never fetches.
            self.assertEqual(len(source_summary['slots']),26)
            self.assertNotIn('onec_stocks', {r['source_key'] for r in source_summary['slots']})
            self.assertNotIn('spp_proxy', {r['source_key'] for r in source_summary['slots']})
            self.assertNotIn('private provider',str(proof))
            stock_slot=next(slot for slot in source_summary['slots'] if slot['source_key']=='stocks' and slot['temporal_slot']=='yesterday_closed')
            self.assertFalse(stock_slot['accepted']);self.assertTrue(stock_slot['payload_present'])
            self.assertEqual(stock_slot['payload_kind'],'incomplete')
            counts={key:list(counter.request_dates) for key,counter in case.counters.items()}
            entry=Entry(runtime_dir=case.runtime.runtime_dir,runtime=case.runtime,now_factory=lambda:full_fixture.NOW,
                activated_at_factory=lambda:full_fixture.STAMP,refreshed_at_factory=lambda:full_fixture.STAMP)
            with patch.object(case.sources,'collect_sources',side_effect=AssertionError('second full capture')), \
                 patch.object(case.block,'build_plan',side_effect=AssertionError('publication recollects')):
                plan=case.sources.derive_collected(handle)
                versions,published=entry._cycle_publish_ready(plan)
            self.assertEqual(versions['ready_semantic_status'],'error')
            self.assertEqual(published.warnings[0]['semantic_status'],'error')
            entry._cycle_verify_ready(versions)
            self.assertEqual(counts,{key:list(counter.request_dates) for key,counter in case.counters.items()})
            self.assertFalse(any(slot['accepted'] for slot in source_summary['slots'] if slot['source_key']=='spp'))
            # A completed capture cannot silently omit a canonical source slot.
            case.sources._owned_collection(handle).sources.effects['collection_diagnostics']['source_slots'].pop(0)
            with self.assertRaisesRegex(CycleStageFailure,'collection_capture_incomplete|collection_full_scope_incomplete'):
                case.sources.collected_source_summary(handle)
        finally:case.doCleanups()
    def test_source_free_daily_repair_reads_current_cost_and_no_fetch(self):
        with TemporaryDirectory() as temp:
            root=Path(temp);block=WbFinanceDailyBlock(root,seller_id='seller-1',now_factory=lambda:NOW)
            block.ensure_schema();_seed_canonical_cost(block.db_path)
            day=date(2026,9,28);block._store_complete_raw(day,_rows(day),'sha256:fixture');block.project_pointer(day)
            before=block.build_daily_payload()['days'][-1]['metrics']['cogs']
            with sqlite3.connect(block.db_path) as conn:
                conn.execute("UPDATE sheet_vitrina_v1_warehouse_wb_daily_cost SET wac_rub='222',fingerprint='changed' WHERE nm_id=101")
            with patch.object(block,'sync_day',side_effect=AssertionError('repair fetch')), \
                 patch('packages.adapters.wb_finance_api.WbFinanceApiClient',side_effect=AssertionError('repair creates client')):
                result=block.repair_visible_projections()
            self.assertEqual(result['status'],'ok')
            self.assertNotEqual(result['days'][-1]['metrics']['cogs'],before)
            self.assertEqual(result['days'][-1]['status'],'loaded_preliminary')
    def test_publication_only_tail_uses_exact_receipt_and_never_builds_sources(self):
        from apps.sheet_vitrina_v1_onec_zero_stock_empty_bucket_smoke import TARGET_DATE
        from packages.application import ready_publication as publication
        case=local_fixture.LocalDeriveTests();case.setUp()
        try:
            entry=Entry(runtime_dir=case.runtime.runtime_dir,runtime=case.runtime,
                now_factory=lambda:local_fixture.NOW,activated_at_factory=lambda:'2026-05-20T08:02:00Z',
                refreshed_at_factory=lambda:'2026-05-20T08:02:00Z')
            entry.sheet_plan_block=case.block
            handle=case.sources.collect_sources(**case.kwargs)
            plan=case.sources.derive_collected(handle)
            with patch.object(case.block,'build_plan',side_effect=AssertionError('full recollection')):
                versions,proof=entry._cycle_publish_ready(plan)
            self.assertEqual(versions['publication_operation_id'],proof.versions['publication_operation_id'])
            entry._cycle_verify_ready(versions)
            with patch.object(entry,'_publish_sheet_refresh_plan',return_value={'status':'error','semantic_status':'error'}), \
                 patch.object(entry,'_cycle_verify_ready',side_effect=AssertionError('unproved publication verified')):
                with self.assertRaisesRegex(CycleStageFailure,'final_ready_publication_unproven'):
                    entry._cycle_publish_ready(plan)
            with closing(sqlite3.connect(case.runtime.db_path)) as conn,conn:
                conn.execute("UPDATE sheet_vitrina_v1_ready_snapshots SET plan_json=json_set(plan_json,'$.metadata.other_owner','changed')")
            with self.assertRaisesRegex(CycleStageFailure,'cycle_ready_receipt_changed'):
                entry._cycle_verify_ready(versions)
        finally:case.doCleanups()

    def test_exact_owner_marker_exemption_and_other_actor_block(self):
        with TemporaryDirectory() as temp,patch('packages.application.web_vitrina_snapshot_admission.process_identity',return_value=IDENTITY):
            root=Path(temp);initialize_admission(root);markers=ApiJobMarkers(root)
            own=markers.start('cycle-1','cycle')
            owner={'pid':os.getpid(),'identity':IDENTITY,'job_id':'cycle-1','operation':'cycle'}
            self.assertEqual(api_jobs_admission(root),'busy')
            self.assertEqual(api_jobs_admission(root,cycle_owner=owner),'unknown')
            with admitted_write(root):
                self.assertEqual(api_jobs_admission(root,cycle_owner=owner),'idle')
                self.assertEqual(api_jobs_admission(root,cycle_owner={**owner,'job_id':'wrong'}),'busy')
                other=markers.start('refresh-2','refresh')
                self.assertEqual(api_jobs_admission(root,cycle_owner=owner),'busy');markers.finish(other)
            markers.finish(own)


class BoundWarehouseTests(unittest.TestCase):
    def test_owned_handler_runs_all_tails_once_and_checks_exact_journal(self):
        self._owned_handler_case()

    def test_known_unavailable_accounting_has_exact_degraded_generation_proof(self):
        self._owned_handler_case(unavailable=True)

    def test_historical_valuation_gap_preserves_degraded_receipt_and_skips_all_cost_tails(self):
        self._owned_handler_case(unavailable=True, historical_unavailable=True)

    def _owned_handler_case(self, unavailable=False, historical_unavailable=False):
        from packages.application.warehouse_update_journal import WarehouseUpdateJournal, PHASES
        from packages.application.storage_registry import StoreRegistry
        from unittest.mock import Mock
        with TemporaryDirectory() as temp:
            root=Path(temp);db=StoreRegistry(root).resolve('operational')
            with sqlite3.connect(db) as conn:
                conn.execute('CREATE TABLE sheet_vitrina_v1_warehouse_functional_active(slot INTEGER,version_id TEXT)')
                conn.execute('CREATE TABLE sheet_vitrina_v1_warehouse_wb_snapshots(snapshot_id TEXT,version_id TEXT,pagination_complete INTEGER,raw_rows_digest TEXT,snapshot_date TEXT)')
                conn.execute('CREATE TABLE sheet_vitrina_v1_nomenclature_items(item_id,nm_id,is_active,is_hidden,updated_at)')
                conn.execute("INSERT INTO sheet_vitrina_v1_nomenclature_items VALUES('fixture',101,1,0,'today')")
                from packages.application.stock_catalog_scope import read_stock_catalog_scope, active_catalog_digest
                fbs_scope = active_catalog_digest(read_stock_catalog_scope(conn))
            entry=Entry.__new__(Entry)
            entry.runtime=SimpleNamespace(runtime_dir=root,db_path=db,finalize_completed_wb_transit_cost_recalculations=Mock(return_value={}))
            entry.activated_at_factory=lambda:STAMP
            entry.now_factory=lambda:NOW
            entry.warehouse_update_journal=WarehouseUpdateJournal(db_path=db,runtime_dir=root,timestamp_factory=lambda:STAMP)
            entry.wb_supplies_block=SimpleNamespace(sync_functional_sources=Mock(return_value={'sync':{'run_id':'supply'}}),
                collect_all_due_transit_costs=Mock(return_value={}),reconcile_functional_ff_state=Mock(return_value={}))
            entry.our_wb_cost_block=SimpleNamespace(materialize_wb_supply_cost_layers=Mock(return_value=1))
            entry.calculation_parameters_block=SimpleNamespace(prepare_functional_economics_backup=Mock(return_value={}),
                process_pending_targeted_recalculations=Mock(return_value={'request_count':0}),
                publish_current_functional_economics=Mock(return_value={'plan_fingerprint':'economics'}))
            entry.wb_finance_weekly_block=SimpleNamespace(seller_id='canonical',recalculate_stale_cost_weeks=Mock(return_value={'status':'applied','fingerprint':'weekly-cost'}))
            def apply(plan,**kwargs):
                with sqlite3.connect(db) as conn:
                    conn.execute("INSERT INTO sheet_vitrina_v1_warehouse_functional_active VALUES(1,'functional')")
                    conn.execute("INSERT INTO sheet_vitrina_v1_warehouse_wb_snapshots VALUES('fbo','functional',1,'fbo-digest','2026-09-29')")
                return {'active_version':{'version_id':'functional'}}
            valuation={'status':'partial','missing':[{'nm_id':101,'reason':'wb_cost_unavailable'}],
                'provisional':[{'nm_id':102}],
                'pending_ff_dispatches':[{'supply_id':'11','quantity':15,'facility_id':'facility-b',
                                          'reason':'insufficient_fbo_stock'}]}
            entry.warehouse_functional_block=SimpleNamespace(build_sync_plan=Mock(return_value={'plan_fingerprint':'plan','diff':{},'wb_valuation':valuation}),
                apply_plan=Mock(side_effect=apply),record_failed_sync=Mock())
            entry.inventory_planning=SimpleNamespace(current=lambda:{})
            store=CycleReceiptStore(root,lambda:STAMP);store.root.mkdir()
            receipt=dict(cycle_id='a'*32,status='running',slot_utc=SLOT,business_date='2026-09-29',stages=[{'stage':'warehouse','status':'running'}])
            accounting={'status':'published','ready_obligation':'complete','version':'book','operation_id':'book-ready'}
            publication={'status':'published','accounting_version':'book','operation_id':'book-ready'}
            book={'state':{'periods':{'2026-09-29':{'snapshot':{'id':'fbs','digest':'fbs-digest'}}}}}
            if unavailable:
                book = {'active': True, 'publication_error': {'reason': 'incomplete_period_cannot_close'},
                        'state': {'periods': {'2026-09-28': {'status': 'open', 'quality': 'incomplete'}}}}
            from packages.application.fbs_accounting_runtime import FbsAccountingUnavailable
            failure = FbsAccountingUnavailable(version='book', blocked_date='2026-09-28') if unavailable else None
            historical_failure = None
            blocker = {'business_date': '2026-09-29', 'reason': 'wb_cost_coverage_incomplete',
                'source': {'version_id': 'archived-wb'}, 'source_digest': 'sha256:' + 'a' * 64,
                'missing_by_nm_id': {'101': {'quantity': 4, 'reason': 'wb_cost_coverage_incomplete'}}}
            if historical_unavailable:
                from packages.application.fbs_accounting_historical_stages import HistoricalArchivedWbValuationUnavailable
                historical_failure = HistoricalArchivedWbValuationUnavailable(book_version='book', blocker=blocker)
            # This fixture exercises ordinary publication without a historical
            # cohort; the owned handler still consults the historical path first.
            with patch('packages.application.fbs_accounting_historical_cycle.refresh',return_value=None,side_effect=historical_failure) as historical_refresh, \
                 patch('packages.application.fbs_accounting_runtime.refresh',return_value=accounting,side_effect=failure) as refresh, \
                 patch('packages.application.fbs_accounting_runtime.load',return_value=(book,'book')), \
                 patch('packages.application.fbs_accounting_runtime.current_publication_receipt',return_value=publication) as publication_read, \
                 patch('packages.application.operator_warehouse_documents.drain',return_value={'request_ids':['receipt-1']}) as operator_drain, \
                 patch('packages.application.operator_warehouse_documents.reconcile',return_value={}) as operator_reconcile, \
                 patch('packages.application.operator_fulfillment_services.reconcile',wraps=fulfillment_receipts.reconcile) as fulfillment_reconcile, \
                 heavy_admitted(root, operation='cycle'):
                proof=entry._cycle_warehouse(store,receipt,{'fbs_generation':'fbs','fbs_digest':'fbs-digest',
                    'fbs_active_scope': fbs_scope})
            self.assertEqual(proof.versions['fbs_book'],'book')
            if unavailable:
                self.assertEqual(proof.versions['fbs_accounting_status'], 'unavailable')
                self.assertEqual(proof.versions['fbs_accounting_blocked_date'], '2026-09-28')
                self.assertNotIn('weekly_cost_fingerprint', proof.versions)
                self.assertEqual([w['policy'] for w in proof.warnings],
                    ['unavailable_costs_dependents_skipped', 'insufficient_fbo_stock'])
                operator_reconcile.assert_not_called()
                fulfillment_reconcile.assert_not_called()
                publication_read.assert_not_called()
                entry.wb_finance_weekly_block.recalculate_stale_cost_weeks.assert_not_called()
                entry.calculation_parameters_block.publish_current_functional_economics.assert_not_called()
                run_id = proof.versions['warehouse_run']
                with sqlite3.connect(db) as conn:
                    result = json.loads(conn.execute('SELECT result_json FROM sheet_vitrina_v1_warehouse_update_runs WHERE run_id=?', (run_id,)).fetchone()[0])
                if historical_unavailable:
                    refresh.assert_not_called()
                    self.assertEqual(result['fbs_snapshot_accounting']['historical_valuation_blocker'], blocker)
                with patch('packages.application.fbs_accounting_runtime.load', return_value=(book, 'changed-book')):
                    with self.assertRaisesRegex(CycleStageFailure, 'invalidation_unproven'):
                        entry._cycle_unavailable_accounting_proof(receipt, run_id, result)
                for change, restore in (
                    ("UPDATE sheet_vitrina_v1_warehouse_functional_active SET version_id='other'", "UPDATE sheet_vitrina_v1_warehouse_functional_active SET version_id='functional'"),
                    ("UPDATE sheet_vitrina_v1_warehouse_wb_snapshots SET pagination_complete=0", "UPDATE sheet_vitrina_v1_warehouse_wb_snapshots SET pagination_complete=1"),
                    ("UPDATE sheet_vitrina_v1_warehouse_wb_snapshots SET snapshot_date='2026-09-28'", "UPDATE sheet_vitrina_v1_warehouse_wb_snapshots SET snapshot_date='2026-09-29'"),
                    ("UPDATE sheet_vitrina_v1_warehouse_update_phases SET status='success' WHERE phase_key='dependent_replay_economics'", "UPDATE sheet_vitrina_v1_warehouse_update_phases SET status='skipped' WHERE phase_key='dependent_replay_economics'"),
                ):
                    with sqlite3.connect(db) as conn: conn.execute(change)
                    with patch('packages.application.fbs_accounting_runtime.load', return_value=(book, 'book')):
                        with self.assertRaisesRegex(CycleStageFailure, 'generation_or_journal_changed'):
                            entry._cycle_unavailable_accounting_proof(receipt, run_id, result)
                    with sqlite3.connect(db) as conn: conn.execute(restore)
                return
            self.assertEqual(proof.warnings, (
                {'source_key':'warehouse_valuation','policy':'cost_unavailable','nm_id':'101','date':'2026-09-29'},
                {'source_key':'warehouse_valuation','policy':'provisional_fbs_valuation','nm_id':'102','date':'2026-09-29'},
                {'source_key':'fbo_supply_lifecycle','policy':'insufficient_fbo_stock','supply_id':'11',
                 'quantity':'15','facility_id':'facility-b','date':'2026-09-29'}))
            historical_refresh.assert_called_once()
            self.assertIs(historical_refresh.call_args.args[0], entry.runtime)
            historical_refresh.call_args.kwargs['before_capture'](NOW)
            self.assertEqual(refresh.call_count,1)
            publication_read.assert_called_once_with(entry.runtime)
            operator_drain.assert_called_once_with(entry.runtime)
            fulfillment_reconcile.assert_called_once_with(entry.runtime,seller_id='canonical',now=NOW)
            operator_reconcile.assert_called_once_with(entry.runtime,request_ids=['receipt-1'],
                finance_receipt={'status':'applied','fingerprint':'weekly-cost','accounting_version':'book',
                    'accounting_version_before':'book','accounting_version_unchanged':True},
                economics_receipt={'plan_fingerprint':'economics','accounting_publication':publication})
            self.assertEqual(entry.wb_finance_weekly_block.recalculate_stale_cost_weeks.call_count,1)
            self.assertEqual(entry.calculation_parameters_block.publish_current_functional_economics.call_count,1)
            self.assertEqual(entry.warehouse_functional_block.build_sync_plan.call_count,1)
            self.assertEqual(entry.warehouse_functional_block.apply_plan.call_count,1)
            with closing(sqlite3.connect(db)) as conn:
                rows=conn.execute('SELECT run_id,status FROM sheet_vitrina_v1_warehouse_update_runs').fetchall()
                self.assertEqual(rows,[(receipt['stages'][0]['durable_ref'],'success')])
                phases=conn.execute('SELECT phase_key,status FROM sheet_vitrina_v1_warehouse_update_phases').fetchall()
                self.assertEqual(set(phases),{(name,'success') for name in PHASES})


if __name__=='__main__':unittest.main()
