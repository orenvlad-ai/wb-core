"""Real SQLite/History receipts and a new cycle owner after an interruption."""
from contextlib import closing
from datetime import timedelta
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import day_publication_inputs_smoke as bridge, day_publication_smoke as fixture
from apps import web_vitrina_owned_history_worker as child
from packages.application import day_publication as pub, owned_history_worker as worker
from packages.application.day_cycle_recovery import CycleRecovery
from packages.application.day_publication import READY_FIELDS, status
from packages.application.sheet_vitrina_v1_cycle import CycleReceiptStore

DAY = fixture.DAY
ID = 'a' * 32


def switch_then_crash(path, content):
    fixture._atomic(path, content)
    if path.name == 'CURRENT.json':
        raise TimeoutError('after switch')


class PointerIdentityTests(unittest.TestCase):
    def test_creation_seconds_keep_pointer_stable_without_losing_other_fences(self):
        def identity(**kwargs):
            values = dict(st_dev=3, st_ino=7, st_mtime_ns=17, st_ctime_ns=33)
            with patch.object(Path, 'stat', return_value=SimpleNamespace(**{**values, **kwargs})), patch.object(
                    fixture.reads, 'read_json', return_value={'current': 'one'}):
                return fixture.reads._pointer(Path('history'))['identity']

        self.assertNotEqual(identity(), identity(st_ctime_ns=34))  # Linux
        original = identity(st_birthtime=11.5)
        self.assertEqual(original, identity(st_birthtime=11.5, st_ctime_ns=34))
        self.assertEqual(original, identity(st_birthtime_ns=11_500_000_000))
        for change in (dict(st_birthtime=12), dict(st_mtime_ns=18), dict(st_ino=8), dict(st_dev=4)):
            self.assertNotEqual(original, identity(**{'st_birthtime': 11.5, **change}))


class RestartTests(unittest.TestCase):
    def setUp(self):
        f = self.f = fixture.PublicationTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.store = CycleReceiptStore(f.runtime.runtime_dir, lambda: fixture.STAMP)
        self.store.root.mkdir(parents=True, exist_ok=True)
        self.config = SimpleNamespace(candidate_root=f.root, fingerprint=lambda: 'bound')
        self.entry = SimpleNamespace(runtime=f.runtime, now_factory=lambda:f.now,
            day_publication_inputs=lambda c, d, part:f.data[part])
        self.ready = {k:f.versions[k] for k in READY_FIELDS}
        self.previous = dict(cycle_id=ID, history_config_fingerprint='bound',
            business_date='2026-12-14', status='complete', final_versions=f.versions,
            stages=[dict(stage='final_ready',status='complete'), dict(stage='rolling14',status='complete')])
        self.owner = dict(cycle_id='b' * 32, history_config_fingerprint='bound',
            business_date='2026-12-14', status='running', owner_pid=0,
            process_identity='unused', stages=[])

    def restart(self):
        return CycleRecovery(self.entry, self.store, self.owner, self.config)

    def intent(self, part='main', ready='publish-A', history=True):
        service = self.f.service
        body = service.observe(DAY, part, operation_id=ID, planned_at=fixture.STAMP, started_at=fixture.STAMP)
        body = service.intent(body, 'ready', operation_id=ready)
        if history:
            body = service.intent(body, 'history', operation_id=ID, ready=self.ready)
        return body['pending']

    def start_history(self):
        for part in pub.PARTS:
            self.intent(part=part, history=False)
        self.previous.update(job_id='original', status='failed', final_versions=self.ready.copy())
        self.previous['day_publication'] = pub.cycle_evidence(self.entry, self.previous, self.config, history=True)
        self.store.write(self.previous)
        with pub.reserve_history(self.previous):
            self.assertIsNone(pub.history_operation({'job_id':'other'}))
            claim = pub.history_operation({'job_id':'original'})
        self.assertIsNone(pub.history_operation({'job_id':'original'}))
        self.assertEqual(set(claim['claims']), set(pub.PARTS))
        return claim

    def publish_bound(self, claim):
        f = self.f
        original = f.history._commit_rolling
        with fixture.readonly(f.runtime.db_path) as conn:
            fence = fixture.reads._native_fence(conn, f.runtime)
        anchor = dict(day_operation=claim, window_to=self.previous['business_date'],
            base=f.history._current()['current'], fence=fence,
            vector=dict(epoch='context', dates={DAY:fixture.digest('B')}))

        def commit(edition, base, *args):
            fixture.reads.bind_history_operation(f.runtime, f.history, edition, base, anchor)
            return original(edition, base, *args)

        with patch.object(f.history, '_commit_rolling', side_effect=commit):
            f.publish(fixture.sample(), 'B')

    def test_switch_before_receipt_is_verified_once_for_both_parts(self):
        claim = self.start_history()
        self.publish_bound(claim)
        pointer = self.f.history._current()
        self.assertNotEqual(pointer['previous'], pointer['current'])
        with patch.object(CycleRecovery, 'deliver', side_effect=AssertionError('duplicate')) as send:
            for hour in (8,11,14,17,20):
                self.f.now = self.f.now.replace(hour=hour, minute=3)
                self.assertEqual(self.restart().run(DAY),
                    dict(main='confirmed',finance='confirmed') if hour == 8 else {})
                self.assertFalse(pub.unresolved(self.f.runtime, DAY))
                self.assertEqual(self.f.history._current(), pointer)
            send.assert_not_called()
        for part in pub.PARTS:
            row = status(self.f.runtime, DAY, part)
            self.assertEqual(row['versions'], self.f.versions)
            self.assertIn('T08:03:', row['confirmed_at'])

    def test_foreign_owner_or_operation_cannot_adopt_the_same_content(self):
        claim = self.start_history()
        claim['claims']['main'] = claim['claims']['finance']
        self.publish_bound(claim)
        run = self.restart()
        main = status(self.f.runtime,DAY,'main')['pending']
        self.assertIsNone(run.readback(main))
        self.assertIsNone(fixture.reads.history_operation_versions(self.f.history.root,
            status(self.f.runtime,DAY,'finance')['pending'], 'c'*32,
            fixture.reads._pointer(self.f.history.root)))
        # Even a copied final proof for an identical payload cannot override
        # a conflicting commitment on this newly published edition.
        self.store.write(dict(self.previous, final_versions=self.f.versions))
        self.assertIsNone(run.readback(main))
        self.assertEqual(run.run(DAY), dict(main='delivery_outcome_unknown', finance='confirmed'))
        self.assertTrue(pub.unresolved(self.f.runtime, DAY))

    def test_unbound_pointer_change_does_not_prove_this_operation(self):
        self.start_history()
        self.f.publish(fixture.sample(),'B')
        self.assertEqual(self.restart().run(DAY), {p:'delivery_outcome_unknown' for p in pub.PARTS})
        self.assertTrue(pub.unresolved(self.f.runtime, DAY))

    def allow_history_recovery(self):
        self.intent(history=False)
        self.previous.update(status='failed',final_versions={})
        self.previous['stages'][1]['status']='pending'
        self.store.write(self.previous)
        run = self.restart()
        row = run.service._resolve(status(self.f.runtime,DAY,'main'), run.readback)
        self.assertEqual(row['reason'],'history_not_started')
        self.owner.update(job_id='repair')
        self.store.write(self.owner)

    def test_interrupted_between_recovery_reservation_and_dispatch(self):
        self.allow_history_recovery()
        run = self.restart()
        with self.assertRaises(KeyboardInterrupt):
            run.service.recover(DAY, 'main', versions={}, readback=run.readback, limit=2,
                deliver=Mock(side_effect=KeyboardInterrupt), cycle_owner=self.owner['cycle_id'])
        op = status(self.f.runtime, DAY, 'main')['pending']
        with patch('packages.application.sheet_vitrina_v1_cycle.process_identity', return_value='unused'):
            self.assertIsNone(run.readback(op))
        self.store.write(dict(self.owner, status='interrupted'))
        self.owner['cycle_id'] = 'c'*32
        self.assertEqual(self.restart().run(DAY), dict(main='delivery_absent'))
        self.assertFalse(pub.unresolved(self.f.runtime, DAY))
        self.assertEqual(status(self.f.runtime,DAY,'main')['absent'],op)

    def test_recovery_writer_switch_before_reply(self):
        self.allow_history_recovery()

        def write(**kw):
            claim = pub.history_operation(kw['cycle_owner'])
            self.publish_bound(claim)
            raise KeyboardInterrupt

        with patch.object(CycleRecovery, '_owner', return_value={'job_id':'repair'}), patch(
                'apps.web_vitrina_history_candidate_build.build_owned_cycle_history', side_effect=write):
            with self.assertRaises(KeyboardInterrupt):
                self.restart().run(DAY)
        saved = self.store.read(self.owner['cycle_id'])
        op = status(self.f.runtime,DAY,'main')['pending']
        item = saved['day_recovery'][op['operation_id']]
        self.assertNotIn('versions', item)
        self.assertEqual(item['intent'], worker.fingerprint(op))
        saved.update(status='interrupted')
        self.store.write(saved)
        self.owner['cycle_id'] = 'c'*32
        with patch.object(CycleRecovery, 'deliver', side_effect=AssertionError('duplicate')):
            self.assertEqual(self.restart().run(DAY), dict(main='confirmed'))
        self.assertFalse(pub.unresolved(self.f.runtime, DAY))

    def test_terminal_after_both_publications_before_receipt_projection(self):
        self.intent()
        self.intent(part='finance')
        self.store.write(self.previous)
        with patch.object(CycleRecovery,'deliver',side_effect=AssertionError('duplicate')):
            self.assertEqual(self.restart().run(DAY), dict(main='confirmed', finance='confirmed'))
            result=status(self.entry.runtime, DAY, 'main')
            self.assertTrue(result['confirmed_at'])
            self.assertEqual(self.restart().run(DAY),{})
            self.assertEqual(status(self.entry.runtime, DAY, 'main'),result)

    def test_lost_owner_proof_or_different_version_cannot_retry(self):
        op=self.intent()
        self.assertIsNone(self.restart().readback(op))
        for override in (dict(history_config_fingerprint='other'), dict(business_date='2026-12-15'),
                         dict(final_versions=dict(self.f.versions,publication_operation_id='other'))):
            self.store.write({**self.previous, **override})
            self.assertIsNone(self.restart().readback(op))
            self.assertIn('pending',status(self.entry.runtime,DAY,'main'))

    def retained_transition(self):
        from packages.application.sheet_vitrina_v1_cycle import CycleHistoryConfig
        from packages.application.business_data_cycle_dispatch import HISTORY_CONTRACT
        source = json.loads((Path(__file__).resolve().parents[1] / HISTORY_CONTRACT).read_text())
        source['candidate_root'] = str(self.f.root)
        # Reproduce the exact historical pair. A later change is never retry authority.
        for key in ('cycle_daily_proof_transition', 'retained_proxy_cost_transition', 'cycle_resources_transition', 'closed_cost_estimates_transition',
                    'reviewed_quote_scope_transition', 'reviewed_daily_estimates_transition',
                    'retained_ads_correction_transition'):
            previous = source.pop(key)
            source['formula_epoch'] = previous['from']
            source['formula_code_hashes'].update(previous['previous_hashes'])
        transition = source['retained_accounting_target_transition']
        prior = dict(source, formula_epoch=transition['from'],
                     formula_code_hashes={**source['formula_code_hashes'], **transition['previous_hashes']})
        del prior['retained_accounting_target_transition']
        path = self.f.root / 'contract.json'
        def install(data):
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
            return CycleHistoryConfig(self.f.root, path, data['formula_epoch'], budget_seconds=240)
        self.config = install(prior)
        self.previous['history_config_fingerprint'] = self.config.fingerprint()
        self.previous['stages'][-1].update(status='failed', error_code='history_completion_portion_failed')
        self.previous['error_code'] = 'history_completion_portion_failed'
        self.start_history()
        self.config = install(source)
        self.owner['history_config_fingerprint'] = self.config.fingerprint()
        return status(self.f.runtime, DAY, 'finance')['pending']

    def test_failed_history_across_retained_transition_proves_only_absence(self):
        op = self.retained_transition()
        run = self.restart()
        self.assertNotEqual(self.owner['history_config_fingerprint'], self.previous['history_config_fingerprint'])
        self.assertEqual(run.readback(op), dict(operation=op, terminal=True, outcome='absent'))
        with patch.object(run, '_owner', side_effect=RuntimeError('no sender')), patch.object(run, 'deliver') as send:
            run.run(DAY)
            send.assert_not_called()
        self.assertFalse(pub.unresolved(self.f.runtime, DAY))
        for part in pub.PARTS:
            row = status(self.f.runtime, DAY, part)
            self.assertEqual(row['reason'], 'delivery_absent')
            self.assertFalse(row.get('confirmed_at'))
            self.assertEqual([a['target'] for a in run.service.due(DAY, part)], ['history'])

    def test_prior_contract_is_not_general_retry_or_confirmation_authority(self):
        from dataclasses import replace
        from packages.application.web_vitrina_snapshot_admission import process_identity
        op = self.retained_transition()
        run = self.restart()
        running = dict(status='running', owner_pid=os.getpid(), process_identity=process_identity(os.getpid()))
        proof = self.previous['day_publication']['finance']
        for change in (running, dict(status='complete'), dict(day_publication={}),
                       dict(day_publication={'finance': dict(proof, history_intent='other')}),
                       dict(day_publication={'finance': dict(proof, revision='other')}),
                       dict(day_publication={'finance': dict(proof, confirmed_at=fixture.STAMP)}),
                       dict(stages=[dict(self.previous['stages'][-1], versions=self.f.versions)]),
                       dict(stages=[]), dict(history_config_fingerprint='other'),
                       dict(final_versions=self.f.versions), dict(final_versions={}),
                       dict(final_versions=dict(self.ready, snapshot_id='other'))):
            with self.subTest(fields=list(change)):
                self.store.write({**self.previous, **change})
                self.assertIsNone(run.readback(op))
        self.store.write(self.previous)
        other = replace(self.config, budget_seconds=239)
        altered = dict(self.owner, history_config_fingerprint=other.fingerprint())
        self.assertIsNone(CycleRecovery(self.entry, self.store, altered, other).readback(op))
        path = self.config.runtime_contract
        raw = path.read_text()
        for mutation in ('other field', 'hash', 'format'):
            changed = json.loads(raw)
            if mutation == 'other field':
                changed['reserve_bytes'] += 1
            elif mutation == 'hash':
                prior = changed['retained_accounting_target_transition']['previous_hashes']
                prior[next(iter(prior))] = '0' * 64
            path.write_text(json.dumps(changed, ensure_ascii=False, indent=2) + ('\n' if mutation != 'format' else ''))
            altered = dict(self.owner, history_config_fingerprint=self.config.fingerprint())
            self.assertIsNone(CycleRecovery(self.entry, self.store, altered, self.config).readback(op))
        path.write_text(raw)
        before = op['before']
        for key in before:
            with patch('packages.application.day_cycle_recovery.destination', return_value={**before, key:'changed'}):
                self.assertIsNone(run.readback(op))
        self.assertIsNotNone(run.readback(op))
        self.f.publish(fixture.sample(), 'B')
        self.assertIsNone(run.readback(op))
        self.assertTrue(pub.unresolved(self.f.runtime, DAY))
        self.assertFalse(status(self.f.runtime, DAY, 'finance').get('confirmed_at'))

    def test_ready_crash_after_commit_requests_only_history(self):
        op=self.intent(history=False)
        self.previous.update(status='failed',final_versions={})
        self.previous['stages'][1]['status']='pending'
        self.store.write(self.previous)
        run=self.restart()
        probe=run.readback(op)
        self.assertTrue(probe['history_not_started'])
        self.assertEqual(probe['versions'],self.ready)
        previous=status(self.entry.runtime,DAY,'main')
        body=run.service._resolve(previous,run.readback)
        self.assertEqual(body['reason'],'history_not_started')
        self.assertEqual(body['absent']['target'],'history')
        self.assertIsNone(self.restart().readback(op))

    def test_superseded_result_never_confirms(self):
        self.intent()
        self.store.write(self.previous)
        self.f.publish(fixture.sample(),'different')
        with patch.object(CycleRecovery,'deliver',side_effect=AssertionError('duplicate')):
            self.restart().run(DAY)
        self.assertNotIn('confirmed_at',status(self.entry.runtime,DAY,'main'))

    def test_inflight_is_not_a_negative_ack(self):
        op=self.intent(history=False)
        self.previous.update(status='failed',final_versions={})
        self.store.write(self.previous)
        with closing(sqlite3.connect(self.f.runtime.db_path)) as c, c:
            c.execute("UPDATE sheet_vitrina_v1_ready_publications SET state='prepared' WHERE operation_id='publish-A'")
        self.assertIsNone(self.restart().readback(op))

    def test_no_effect_requires_terminal_same_destination(self):
        op=self.intent(ready='not-written',history=False)
        self.previous.update(status='failed',final_versions={})
        self.store.write(self.previous)
        self.assertEqual(self.restart().readback(op)['outcome'],'absent')
        self.f.publish(fixture.sample(),'advanced')
        self.assertIsNone(self.restart().readback(op))


class ReadyTransactionTests(unittest.TestCase):
    """Unified two-SKU day. Only the 21 finance cells are complete."""
    def setUp(self):
        f = self.f = bridge.BridgeTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.enterContext(patch.dict(os.environ,WBC_SKU_CATALOG_CYCLE_MODE='unified'))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = SimpleNamespace(candidate_root=self.root, fingerprint=lambda:'bound')
        self.entry = bridge.RegistryUploadHttpEntrypoint(f.runtime.runtime_dir, runtime=f.runtime, now_factory=lambda:f.now)
        f.values = {rid:v for rid,v in f.values.items() if '|fin_' in rid or '|total_fin_' in rid}
        self.receipt = dict(cycle_id=ID,job_id='first-job',history_config_fingerprint='bound',
            business_date=bridge.TODAY,status='failed',slot_utc=bridge.STAMP,started_at=bridge.STAMP,
            stages=[dict(stage='final_ready',status='failed'),dict(stage='rolling14',status='pending')],
            final_versions={})
        self.store = CycleReceiptStore(f.runtime.runtime_dir, lambda:bridge.STAMP)
        self.store.root.mkdir(parents=True, exist_ok=True)
        self.owner = dict(cycle_id='b'*32,job_id='repair',history_config_fingerprint='bound',
            business_date=bridge.TODAY,status='running',owner_pid=0,process_identity='unused',stages=[])

    def restart(self):
        return CycleRecovery(self.entry, self.store, self.owner, self.config)

    def publish(self, plan):
        saved = bridge.save_ready_fixture(self.f.runtime, current_state=self.f.state, plan=plan,
            refreshed_at=bridge.TODAY+'T01:02:00Z')
        return {k:getattr(saved,k) for k in READY_FIELDS}

    def prepare_then_fail(self):
        with pub.reserve_ready(bridge.DAY,'first',self.entry,self.receipt,self.config), patch(
                'packages.application.ready_publication.replace_ready',side_effect=RuntimeError('after intent')):
            with self.assertRaisesRegex(RuntimeError, 'after intent'):
                self.publish(self.f.plan())
        self.store.write(self.receipt)
        with fixture.readonly(self.f.runtime.db_path) as conn:
            self.assertEqual([tuple(row) for row in conn.execute('''SELECT operation_id,state,ready_required,
                book_required FROM sheet_vitrina_v1_ready_publications''')],[('first','prepared',1,0)])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM sheet_vitrina_v1_ready_snapshots').fetchone()[0],0)
        body = status(self.f.runtime, bridge.DAY, 'finance')
        self.assertEqual(len(body['accepted']['cells']),21)
        self.assertEqual(status(self.f.runtime, bridge.DAY,'main')['reason'], 'metric_coverage_incomplete')
        return body

    def test_rolled_back_ready_is_proven_absent_and_never_resent_without_admission(self):
        initial = self.prepare_then_fail()
        with patch.object(CycleRecovery, 'deliver', side_effect=AssertionError('duplicate')) as send:
            for hour in (8,11,14,17,20):
                self.f.now = self.f.now.replace(hour=hour)
                self.assertEqual(self.restart().run(bridge.DAY), dict(finance='delivery_absent'))
                self.assertFalse(pub.unresolved(self.f.runtime, bridge.DAY))
                row = status(self.f.runtime,bridge.DAY,'finance')
                self.assertEqual(row['absent'],initial['pending'])
                self.assertEqual(row['attempts']['ready']['outcome'],'absent')
                self.assertNotIn('confirmed_at', row)
            send.assert_not_called()

    def test_prepared_with_live_writer_book_or_drift_is_not_absent(self):
        initial = self.prepare_then_fail()
        run = self.restart()
        op = initial['pending']
        self.store.write(dict(self.receipt,status='running', owner_pid=0,process_identity='live'))
        with patch('packages.application.sheet_vitrina_v1_cycle.process_identity',return_value='live'):
            self.assertIsNone(run.readback(op))
        self.store.write(self.receipt)
        negative = run.readback(op)
        self.assertTrue(negative['prepared_ready'])
        for change in ('book_required=1', "attempt_id='2',book_required=0",
                       "attempt_id='1',expected_digest='changed'"):
            self.f.execute_sql('UPDATE sheet_vitrina_v1_ready_publications SET '+change)
            self.assertIsNone(run.readback(op))
        with self.assertRaisesRegex(pub.DayChanged, 'day_prepared_ready_changed'):
            run.service._record_readback(initial, negative)
        self.assertTrue(pub.unresolved(self.f.runtime,bridge.DAY))

    def test_admitted_repair_replaces_only_missing_ready_then_requests_history(self):
        self.prepare_then_fail()
        self.f.now += timedelta(hours=3)
        self.store.write(self.owner)

        def recover(plan, *, expected_business_date):
            self.assertEqual(expected_business_date,bridge.TODAY)
            return self.publish(plan), None

        with patch.object(CycleRecovery, '_owner', return_value={'job_id':'repair'}), patch.object(
                self.entry,'_cycle_publish_dated_ready',side_effect=recover) as send, patch(
                'packages.application.sheet_vitrina_v1_cycle.process_identity',return_value='unused'):
            self.assertEqual(self.restart().run(bridge.DAY),dict(finance='history_not_started'))
            send.assert_called_once()
        row = status(self.f.runtime,bridge.DAY,'finance')
        self.assertEqual(row['absent']['target'],'history')
        self.assertNotIn('confirmed_at',row)
        self.assertFalse(pub.unresolved(self.f.runtime,bridge.DAY))
        with fixture.readonly(self.f.runtime.db_path) as conn:
            self.assertEqual([tuple(r) for r in conn.execute('''SELECT operation_id,state
                FROM sheet_vitrina_v1_ready_publications ORDER BY state''')],
                [(row['absent']['ready']['publication_operation_id'],'complete'), ('first','prepared')])

    def test_repair_interrupted_in_second_ready_transaction(self):
        self.prepare_then_fail()
        self.f.now += timedelta(hours=3)
        self.store.write(self.owner)
        with patch.object(CycleRecovery, '_owner', return_value={'job_id':'repair'}), patch.object(
                self.entry,'_cycle_publish_dated_ready',side_effect=lambda plan, **_: self.publish(plan)), patch(
                'packages.application.ready_publication.replace_ready',side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.restart().run(bridge.DAY)
        op = status(self.f.runtime,bridge.DAY,'finance')['pending']
        self.assertEqual(op['cycle_owner'],self.owner['cycle_id'])
        self.assertNotEqual(op['operation_id'],'first')
        self.store.write(dict(self.owner,status='interrupted'))
        self.owner = dict(self.owner,cycle_id='c'*32,job_id='following')
        self.f.now += timedelta(hours=3)
        self.assertEqual(self.restart().run(bridge.DAY),dict(finance='delivery_absent'))
        self.assertFalse(pub.unresolved(self.f.runtime,bridge.DAY))
        row = status(self.f.runtime,bridge.DAY,'finance')
        self.assertEqual(row['absent'],op)
        self.assertEqual(row['attempts']['ready']['count'],1)
        self.assertFalse(row['attempts']['ready']['exhausted'])

    def test_native_worker_crash_between_current_and_pending_unlink(self):
        f = self.f
        with pub.reserve_ready(bridge.DAY,'first',self.entry,self.receipt,self.config):
            self.receipt['final_versions'] = self.publish(f.plan())
        self.receipt['stages'][0].update(status='complete')
        self.receipt['stages'][1].update(status='failed')
        self.receipt['day_publication'] = pub.cycle_evidence(self.entry,self.receipt,self.config,history=True)
        self.store.write(self.receipt)
        with pub.reserve_history(self.receipt):
            claim = pub.history_operation({'job_id':'first-job'})
        self.assertEqual(set(claim['claims']),{'finance'})
        contract_path = self.root/'contract.json'
        contract_path.write_text(json.dumps(dict(candidate_root=str(self.root),formula_epoch='fixture',
            formula_code_hashes={'apps/web_vitrina_owned_history_worker.py':worker.file_digest(Path(child.__file__))})))
        cap = dict(runtime_dir=str(f.runtime.runtime_dir),candidate_root=str(self.root),
            runtime_contract=str(contract_path),runtime_contract_digest=worker.file_digest(contract_path),
            formula_epoch='fixture',inner_seconds=60,max_recomputes=31,
            now=f.now.isoformat(),source=worker.source_binding(f.runtime.runtime_dir),
            anchor=None,mode='capture',invocation='fixture-capture',owner_kind='cycle',day_operation=claim)
        # The portable test runs the actual child body, without Linux inherited FDs.
        with patch.object(child,'_bound'):
            cap['anchor'] = child.execute(cap)['anchor']
            cap.update(mode='portion',invocation='fixture-portion')
            with patch('packages.application.web_vitrina_history_store._atomic',side_effect=switch_then_crash):
                with self.assertRaisesRegex(TimeoutError,'after switch'):
                    child.execute(cap)
        history = bridge.HistoryStore(self.root/'history')
        pending = history.root/'PENDING.json'
        proof = pending.read_bytes()
        current = fixture.reads._pointer(history.root)
        self.assertEqual(history.edition()['day_delivery']['claim'],claim)
        target = json.loads((self.root/'proofs'/'owned-portion-fixture-portion.json').read_bytes())
        verified = fixture.verified_derived_state(history,cap['anchor'],target,time.monotonic()+20)
        self.assertTrue(verified['terminal'])
        foreign = dict(cap['anchor'],day_operation=dict(claim,cycle_id='c'*32))
        with self.assertRaisesRegex(fixture.HistoryDelegationError,'history_readback_current_superseded'):
            fixture.verified_derived_state(history,foreign,target,time.monotonic()+20)
        with patch.object(CycleRecovery,'deliver',side_effect=AssertionError('duplicate')) as send:
            for hour in (8,11,14,17,20):
                f.now = f.now.replace(hour=hour)
                self.assertEqual(self.restart().run(bridge.DAY), dict(finance='confirmed') if hour == 8 else {})
                self.assertFalse(pub.unresolved(f.runtime,bridge.DAY))
                self.assertEqual(fixture.reads._pointer(history.root), current)
                self.assertEqual(pending.read_bytes(),proof)
            send.assert_not_called()
        self.assertNotIn('confirmed_at',status(f.runtime,bridge.DAY,'main'))
        child.settle_published_checkpoint(history, current['pointer']['current'], time.monotonic()+20)
        self.assertFalse(pending.exists())


if __name__ == '__main__':
    unittest.main()
