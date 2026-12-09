#!/usr/bin/env python3
"""Held buyer-owner handoff on real flocks/SQLite, offline systemd and buyer."""
from __future__ import annotations

from contextlib import contextmanager, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import fcntl
import io
import json
import multiprocessing
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps import business_data_schedule_profile_smoke as calendar
from apps import wb_buyer_cycle_control as control
from apps.production_apply_contract import AdapterError
from apps.business_data_maintenance import _ExclusiveRestoreLock
from apps.wb_buyer_cycle_stage_smoke import Seller
from packages.application import business_data_heavy_admission as heavy
from packages.application import business_data_maintenance_pause as pause
from packages.application import business_data_procedure_admission as admission
from packages.application import business_data_write_barrier as barrier
from packages.application import wb_buyer_cycle_stage as stage
from packages.application import wb_buyer_held_transfer as held
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.wb_buyer_authenticated_observations import (
    append_observation, begin_run, classify_observation, finish_run,
)

WINDOW = 'spp-held-test-window'
OP = 'buyer-transfer-001'
ACTOR = 'owner delegate'
SLOT = datetime(2026, 12, 9, 10, tzinfo=timezone.utc)
NOW = SLOT + timedelta(minutes=45)
ROSTER = list(range(1, 98))
OBSERVED = ROSTER[:17]
SHA = 'a' * 40
ADAPTER = 'wb_buyer_held_transfer_v1'
FORK = multiprocessing.get_context('fork')


@contextmanager
def child(target):
    process = FORK.Process(target=target)
    process.start()
    try:
        yield process
    finally:
        if process.is_alive():
            process.terminate()
        process.join(5)
        if process.is_alive():
            process.kill()
            process.join(5)
        process.close()


def observed(nm_id, at, auth='login-a'):
    return dict(nm_id=nm_id, status='observed', wallet_price=390, normal_price=400,
                currency='RUB', measured_at=at.isoformat(), session_status='authenticated_surface',
                authenticated_session_proof=True, auth_run_reference=auth, profile_reference='profile-a')


class HeldBuyerTests(unittest.TestCase):
    def setUp(self):
        self.root, self.systemd, self.readers = self.enterContext(calendar.fixture())
        calendar.apply(self.root, self.systemd, self.readers,
                       calendar.reviewed(self.root, self.systemd, self.readers))
        self.runtime = RegistryUploadDbBackedRuntime(self.root)
        sqlite3.connect(self.runtime.db_path).close()
        self.seed('legacy-partial', NOW - timedelta(minutes=5), ROSTER, OBSERVED)
        self.seed('legacy-interrupted', NOW - timedelta(hours=3), [701, 702], [701], interrupted=True)
        self.hold_args = dict(window_id=WINDOW, actor=ACTOR, reason='isolated handoff', **self.readers)
        pause.pause(self.root, **self.hold_args)
        state = pause.load_state(self.root)
        self.app = self.root.parent / 'app'
        self.app.mkdir()
        (self.app / '.wb-core-runtime-sha').write_text(SHA + '\n')
        (self.app / '.wb-core-deploy.json').write_text(json.dumps(
            dict(schema_version='wb_core_deploy_metadata_v2', commit=SHA, deployment_complete=True)))
        self.request = dict(operation_id=OP, window_id=WINDOW, actor=ACTOR,
                            expected_owner='legacy', owner='cycle', expected_sha=SHA, app_dir=self.app,
                            expected_policy_fingerprint=held.policy_fingerprint(self.runtime),
                            baseline_fingerprint=state['baseline_fingerprint'], **self.readers)
        self.boundary = self.snapshot_boundary()
        self.source = self.observations()
        self.calls = list(self.systemd.calls)

    def seed(self, name, at, roster, accepted, *, interrupted=False):
        begin_run(self.runtime, run_id=name, started_at=at.isoformat(),
                  requested_nm_ids=roster, catalog_slot_id=name + '-slot')
        for nm in accepted:
            append_observation(self.runtime, run_id=name, observation=classify_observation(
                nm_id=nm, buyer=observed(nm, at), seller=None))
        if not interrupted:
            finish_run(self.runtime, run_id=name, finished_at=at.isoformat(), status='partial',
                       remaining_nm_ids=[nm for nm in roster if nm not in accepted])

    def snapshot_boundary(self):
        names = (pause.STATE_FILENAME, pause.AUDIT_FILENAME, pause.POLICY_FILENAME,
                 barrier.STATE_FILENAME, barrier.AUDIT_FILENAME, stage.schedule.SELECTOR_FILENAME)
        return {name: (self.root / name).read_bytes() for name in names}

    def rows(self, sql):
        with stage.connect(self.runtime) as conn:
            return [tuple(row) for row in conn.execute(sql)]

    def observations(self):
        return self.rows('SELECT * FROM wb_buyer_authenticated_observations ORDER BY run_id,nm_id')

    def transfer(self, **overrides):
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('outbound network')), \
             patch.object(subprocess, 'Popen', side_effect=AssertionError('external process')):
            return held.transfer(self.runtime, now=lambda: NOW, **{**self.request, **overrides})

    def status(self, operation=OP):
        return held.transfer_status(self.runtime, operation)

    def assert_held(self):
        self.assertEqual(self.snapshot_boundary(), self.boundary)
        self.assertEqual(self.systemd.calls, self.calls)
        self.assertTrue(pause.readback(self.root, **self.readers)['quiet'])
        self.assertEqual(barrier.barrier_status(self.root)['phase'], 'held')
        with self.assertRaises(admission.MaintenanceAdmissionBlocked):
            with admission.admitted_write(self.root):
                self.fail('ordinary writer entered held window')

    def test_bound_identity_and_quiet_service_before_first_effect(self):
        fingerprint = 'sha256:' + 'f' * 64
        for stale in (dict(window_id='other-test-window'), dict(baseline_fingerprint=fingerprint),
                      dict(expected_policy_fingerprint=fingerprint), dict(expected_sha='b' * 40),
                      dict(actor=''), dict(operation_id='!'), dict(expected_owner='cycle')):
            with self.subTest(stale=stale), self.assertRaises((RuntimeError, ValueError)):
                self.transfer(**stale)
            self.assertEqual(self.status()['status'], 'not_found')
        service = self.systemd.states['wb-core-buyer-authenticated-collect.service']
        before = deepcopy(service)
        service.update(is_active='active')
        service['properties'].update(MainPID='517', SubState='running')
        with self.assertRaises((RuntimeError, ValueError)):
            self.transfer()
        service.clear()
        service.update(before)
        self.assertEqual(self.status()['status'], 'not_found')
        self.assertEqual(self.rows("SELECT status FROM wb_buyer_authenticated_runs WHERE run_id='legacy-interrupted'"),
                         [('running',)])
        self.assertEqual(self.observations(), self.source)
        self.assertEqual(stage.load_policy(self.root)['mode'], 'legacy')
        self.assert_held()

    def test_live_writer_heavy_and_restore_lock_each_exclude_transfer(self):
        for name, mode in [(admission.LOCK_FILENAME, fcntl.LOCK_SH), (heavy.LOCK_FILENAME, fcntl.LOCK_EX)]:
            with self.subTest(name=name), (self.root / name).open('rb') as locked:
                fcntl.flock(locked, mode)
                with self.assertRaises((RuntimeError, ValueError, BlockingIOError)):
                    self.transfer()
        with _ExclusiveRestoreLock(self.root), self.assertRaises(RuntimeError):
            self.transfer()
        self.assertEqual(self.status()['status'], 'not_found')
        self.assertEqual(self.observations(), self.source)
        self.assertEqual(stage.load_policy(self.root)['mode'], 'legacy')
        self.assert_held()

    def control_cli(self, *arguments):
        command = ['buyer-control', '--runtime-dir', str(self.root), *arguments]
        with patch.object(sys, 'argv', command), redirect_stdout(io.StringIO()) as out:
            code = control.main()
        self.assertEqual(code, 0, out.getvalue())
        return json.loads(out.getvalue())

    def test_recovery_cli_requires_prior_reviewed_prepared_receipt(self):
        from apps import wb_buyer_held_transfer_apply as adapter
        with self.launcher_fixture(), patch.object(adapter, '_clients', side_effect=AssertionError('unreviewed recovery')):
            with self.assertRaises((RuntimeError, ValueError)):
                self.control_cli('recover-held', '--operation-id', OP,
                                 '--receipt-fingerprint', 'sha256:' + 'b' * 64)
            self.assertEqual(self.control_cli('held-status', '--operation-id', OP)['status'], 'not_found')
            self.kill_at('prepared')
            native = self.status()['receipt']
            self.assertNotIn('expected_source_fingerprint', native['request'])
            with self.assertRaises((RuntimeError, ValueError)):
                self.control_cli('recover-held', '--operation-id', OP, '--receipt-fingerprint', native['fingerprint'])
        self.assertEqual(self.status()['status'], 'prepared')
        self.assertEqual(stage.load_policy(self.root)['mode'], 'legacy')
        self.assert_held()

    @contextmanager
    def launcher_fixture(self):
        from apps import production_apply_launcher as launcher
        from apps import wb_buyer_held_transfer_apply as adapter

        installed = self.app.resolve()
        target_file = installed / 'artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json'
        target_file.parent.mkdir(parents=True)
        env = installed.parent / 'wb.env'
        env.write_text('')
        target_file.write_text(json.dumps(dict(
            target_status='active', target_role='primary_live', target_lifecycle='current_live',
            target_id='wb_core_eu_hosted_runtime_active', target_dir=str(installed),
            environment_file=str(env), runtime_env={'REGISTRY_UPLOAD_RUNTIME_DIR': str(self.root.resolve())})))
        keys = ('window_id', 'baseline_fingerprint', 'expected_owner', 'owner',
                'expected_policy_fingerprint', 'expected_sha', 'actor')
        request = {k: self.request[k] for k in keys}
        request.update(budget_seconds=2400, reserve_seconds=9600)
        def execute(action, **options):
            return launcher.execute(action=action, adapter_name=ADAPTER, operation_id=OP,
                                    request=request, **options)
        clients = self.systemd, None, self.readers['activity_reader']
        scan = pause._writer_processes
        with patch.object(pause, '_writer_processes', side_effect=lambda _: scan(self.readers['proc_root'])), \
             patch.object(adapter, 'ROOT', installed), patch.object(adapter, '_clients', return_value=clients), \
             patch.object(subprocess, 'Popen', side_effect=AssertionError('external process')), \
             patch.object(socket.socket, 'connect', side_effect=AssertionError('outbound network')):
            yield execute

    def test_adapter_registration_without_operation_leaves_owner_and_data_unchanged(self):
        # A fresh interpreter performs registry import, discovery and selection only.
        db_before = self.runtime.db_path.read_bytes()
        names = sorted(path.name for path in self.root.iterdir())
        probe = """from apps.production_apply_adapters import ADAPTERS
import sys
name = sys.argv[1]
assert name in tuple(ADAPTERS)
assert 'apps.wb_buyer_held_transfer_apply' not in sys.modules
assert ADAPTERS[name] is not None
"""
        subprocess.run([sys.executable, '-B', '-c', probe, ADAPTER], cwd=ROOT, check=True,
                       env={**os.environ, 'REGISTRY_UPLOAD_RUNTIME_DIR': str(self.root)}, timeout=15)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), names)
        self.assertEqual(self.runtime.db_path.read_bytes(), db_before)
        self.assertEqual(self.status()['status'], 'not_found')
        self.assertEqual(stage.load_policy(self.root)['mode'], 'legacy')
        self.assert_held()

    def test_launcher_preview_single_apply_readback_and_repeat(self):
        db_before = self.runtime.db_path.read_bytes()
        with self.launcher_fixture() as execute:
            self.assertEqual(execute('readback')['state'], 'not_submitted')
            plan = execute('preview')
            self.assertEqual(plan['state'], 'preview')
            self.assertEqual(self.runtime.db_path.read_bytes(), db_before)
            self.assertEqual(stage.load_policy(self.root)['mode'], 'legacy')
            bindings = dict(expected_prestate=plan['prestate_sha256'], expected_candidate=plan['candidate_sha256'])
            applied = execute('apply', **bindings)
            self.assertEqual(applied['state'], 'applied')
            self.assertEqual(execute('readback')['readback'], applied['readback'])
            with self.assertRaisesRegex(AdapterError, 'prior-submit-readback-only'):
                execute('apply', **bindings)
        self.assertEqual(self.status()['current_owner'], 'cycle')
        self.assertEqual(self.rows('SELECT mode FROM wb_buyer_cycle_transitions'), [('cycle',)])
        self.assertEqual(self.observations(), self.source)
        self.assert_held()

    def test_launcher_drift_after_preview_blocks_before_submit(self):
        from apps.production_apply_launcher import ApplyError

        with self.launcher_fixture() as execute:
            plan = execute('preview')
            self.seed('another-finished-batch', NOW, [810], [810])
            with self.assertRaisesRegex(ApplyError, 'candidate-or-prestate-drift'):
                execute('apply', expected_prestate=plan['prestate_sha256'],
                        expected_candidate=plan['candidate_sha256'])
            self.assertEqual(execute('readback')['state'], 'not_submitted')
        self.assertEqual(stage.load_policy(self.root)['mode'], 'legacy')
        self.assert_held()

    def test_launcher_source_changes_between_review_and_native_write(self):
        original_schema = self.rows("SELECT name, sql FROM sqlite_master ORDER BY name")
        native_transfer = held.transfer
        def change_after_checks(*args, **options):
            self.seed('late-committed-batch', NOW, [811], [811])
            return native_transfer(*args, **options)
        with self.launcher_fixture() as execute:
            plan = execute('preview')
            with patch.object(held, 'transfer', side_effect=change_after_checks) as write:
                result = execute('apply', expected_prestate=plan['prestate_sha256'],
                                 expected_candidate=plan['candidate_sha256'])
                self.assertEqual(result['reason'], 'submit-ambiguous-readback-only')
                self.assertEqual(result['readback']['native_status'], 'not_found')
                self.assertEqual(write.call_count, 1)
            self.assertEqual(execute('readback')['state'], 'not_submitted')
        self.assertEqual(self.status()['status'], 'not_found')
        self.assertEqual(self.rows("SELECT name, sql FROM sqlite_master ORDER BY name"), original_schema)
        self.assertEqual(stage.load_policy(self.root)['mode'], 'legacy')
        self.assert_held()

    def test_same_window_held_again_invalidates_review_before_any_write(self):
        original_schema = self.rows("SELECT name, sql FROM sqlite_master ORDER BY name")
        original_pause = pause.load_state(self.root)
        native_transfer = held.transfer

        def rehold(*args, **options):
            pause.pause(self.root, **self.hold_args)
            current = pause.load_state(self.root)
            self.assertEqual(current['window_id'], original_pause['window_id'])
            self.assertEqual(current['baseline_fingerprint'], original_pause['baseline_fingerprint'])
            self.assertNotEqual(current['held_at'], original_pause['held_at'])
            return native_transfer(*args, **options)

        with self.launcher_fixture() as execute:
            plan = execute('preview')
            with patch.object(held, 'transfer', side_effect=rehold) as submit:
                execute('apply', expected_prestate=plan['prestate_sha256'],
                        expected_candidate=plan['candidate_sha256'])
                self.assertEqual(submit.call_count, 1)
            self.assertEqual(execute('readback')['state'], 'not_submitted')
        self.assertEqual(self.rows("SELECT name, sql FROM sqlite_master ORDER BY name"), original_schema)
        self.assertEqual(self.observations(), self.source)
        self.assertEqual(stage.load_policy(self.root)['mode'], 'legacy')
        self.assertTrue(pause.readback(self.root, **self.readers)['quiet'])

    def test_launcher_ambiguous_reply_reads_committed_operation_without_resubmit(self):
        from apps.production_apply_launcher import ADAPTERS, AmbiguousSubmit

        adapter = ADAPTERS[ADAPTER]
        submit = adapter.apply
        def disconnected(*args):
            submit(*args)
            raise AmbiguousSubmit('fixture-lost-reply')
        with self.launcher_fixture() as execute:
            plan = execute('preview')
            bindings = dict(expected_prestate=plan['prestate_sha256'], expected_candidate=plan['candidate_sha256'])
            with patch.object(adapter, 'apply', side_effect=disconnected) as count:
                result = execute('apply', **bindings)
                self.assertEqual(result['reason'], 'submit-ambiguous-readback-only')
                self.assertEqual(result['state'], 'applied')
                self.assertEqual(execute('readback')['readback'], result['readback'])
                with self.assertRaisesRegex(AdapterError, 'prior-submit-readback-only'):
                    execute('apply', **bindings)
                self.assertEqual(count.call_count, 1)
        self.assertEqual(self.status()['current_owner'], 'cycle')
        self.assertEqual(self.observations(), self.source)
        self.assert_held()

    def test_concurrent_first_submits_cannot_recover_each_other(self):
        ready, release = FORK.Event(), FORK.Event()
        native = held.transfer
        with self.launcher_fixture() as execute:
            plan = execute('preview')
            bindings = dict(expected_prestate=plan['prestate_sha256'], expected_candidate=plan['candidate_sha256'])

            def delayed(*args, **kwargs):
                ready.set()
                if not release.wait(10):
                    raise TimeoutError('timed out waiting for the prepared receipt')
                return native(*args, **kwargs)

            def second_submit():
                with patch.object(held, 'transfer', side_effect=delayed):
                    result = execute('apply', **bindings)
                    self.assertEqual(result['readback']['native_status'], 'prepared')

            with child(second_submit) as pending:
                try:
                    self.assertTrue(ready.wait(5))
                    self.interrupt_registered_transfer(execute, 'prepared')
                finally:
                    release.set()
                pending.join(10)
                self.assertEqual(pending.exitcode, 0)
            self.assertEqual((self.status()['status'], self.status()['current_owner']), ('prepared', 'legacy'))
            self.recover()
            self.assertEqual(execute('readback')['state'], 'applied')

    def test_launcher_interruption_needs_explicit_receipt_bound_recovery(self):
        native = held.transfer
        def interrupt(phase):
            if phase == 'prepared':
                raise ConnectionError('simulated disconnect after DB commit')
        def submit(*args, **options):
            return native(*args, **options, fault=interrupt)
        with self.launcher_fixture() as execute:
            plan = execute('preview')
            bindings = dict(expected_prestate=plan['prestate_sha256'], expected_candidate=plan['candidate_sha256'])
            with patch.object(held, 'transfer', side_effect=submit) as write:
                result = execute('apply', **bindings)
                self.assertEqual((result['state'], result['reason']),
                                 ('ambiguous', 'submit-ambiguous-readback-only'))
                self.assertEqual(execute('readback')['readback']['native_status'], 'prepared')
                with self.assertRaisesRegex(AdapterError, 'prior-submit-readback-only'):
                    execute('apply', **bindings)
                self.assertEqual(write.call_count, 1)
            seen = self.control_cli('held-status', '--operation-id', OP)
            self.assertEqual(seen['current_owner'], 'legacy')
            self.assertTrue(seen['receipt']['request']['expected_source_fingerprint'].startswith('sha256:'))
            with self.assertRaises((ValueError, RuntimeError)):
                self.control_cli('recover-held', '--operation-id', OP,
                                 '--receipt-fingerprint', 'sha256:' + '0' * 64)
            self.assertEqual(self.status(), seen)
            self.control_cli('recover-held', '--operation-id', OP,
                             '--receipt-fingerprint', seen['receipt']['fingerprint'])
            recovered = self.control_cli('held-status', '--operation-id', OP)
            self.assertEqual((recovered['status'], recovered['current_owner']), ('committed', 'cycle'))
            self.assertEqual(execute('readback')['state'], 'applied')
        self.assertEqual(self.rows('SELECT mode FROM wb_buyer_cycle_transitions'), [('cycle',)])
        self.assertEqual(self.observations(), self.source)
        self.assert_held()

    def test_exact_replay_and_explicit_reverse(self):
        self.transfer()
        status = self.status()
        self.assertEqual((status['status'], status['current_owner']), ('committed', 'cycle'))
        self.assertEqual((stage.load_policy(self.root)['budget_seconds'], stage.load_policy(self.root)['reserve_seconds']),
                         (2400, 9600))
        self.assertEqual(stage.legacy_refusal(self.root), {'status':'cycle_managed', 'source_effects_started': False})
        self.assert_held()
        self.assertEqual(self.observations(), self.source)
        self.assertEqual(self.rows("SELECT nm_id FROM wb_buyer_cycle_legacy_progress WHERE run_id='legacy-partial' "
                                  "AND json_extract(payload_json,'$.status')='observed' ORDER BY nm_id"),
                         [(nm,) for nm in OBSERVED])
        self.assertEqual(len(self.rows("SELECT nm_id FROM wb_buyer_cycle_legacy_progress WHERE run_id='legacy-partial' "
                                       "AND json_extract(payload_json,'$.reason')='legacy_unvisited_tail'")), 80)
        self.assertEqual(self.rows("SELECT remaining_nm_ids_json FROM wb_buyer_authenticated_catalog_batches "
                                  "WHERE run_id='legacy-interrupted'"), [('[702]',)])
        self.assertEqual(self.rows('SELECT count(*) FROM wb_buyer_authenticated_publications'), [(0,)])
        with self.assertRaises((RuntimeError, ValueError)):
            self.transfer(actor='different delegate')
        self.transfer()
        self.assertEqual(self.status(), status)
        self.assertEqual(self.rows('SELECT mode FROM wb_buyer_cycle_transitions'), [('cycle',)])
        self.transfer(expected_owner='cycle', owner='legacy', operation_id='buyer-reverse-001',
                      expected_policy_fingerprint=held.policy_fingerprint(self.runtime))
        self.assertEqual(self.status('buyer-reverse-001')['current_owner'], 'legacy')
        self.assertEqual(self.status()['status'], 'superseded')
        self.assertEqual(self.transfer()['status'], 'superseded')
        self.assertEqual(self.rows('SELECT mode FROM wb_buyer_cycle_transitions ORDER BY id'), [('cycle',), ('legacy',)])
        self.assertEqual(self.observations(), self.source)
        self.assert_held()

    def test_status_spanning_commit_returns_consistent_policy_and_receipt(self):
        original = held._policy
        committed = False
        def read_then_commit(root):
            nonlocal committed
            before = original(root)
            if not committed:
                committed = True
                self.transfer()
            return before
        with patch.object(held, '_policy', read_then_commit):
            overlapping = self.status()
        self.assertEqual((overlapping['status'], overlapping['current_owner']), ('committed', 'cycle'))
        self.assertEqual(overlapping, self.status())
        self.assert_held()

    def kill_at(self, phase):
        def crash(observed_phase):
            if observed_phase == phase:
                os._exit(77)
        with child(lambda: self.transfer(fault=crash)) as process:
            process.join(10)
            self.assertEqual(process.exitcode, 77)

    def interrupt_registered_transfer(self, execute, point):
        plan = execute('preview')
        native = held.transfer

        def stop(phase):
            if phase == point:
                os._exit(77)

        def apply():
            with patch.object(held, 'transfer', side_effect=lambda *a, **kw: native(*a, **kw, fault=stop)):
                execute('apply', expected_prestate=plan['prestate_sha256'],
                        expected_candidate=plan['candidate_sha256'])

        with child(apply) as process:
            process.join(10)
            self.assertEqual(process.exitcode, 77)

    def recover(self):
        receipt = self.status()['receipt']
        return self.control_cli('recover-held', '--operation-id', OP,
                                '--receipt-fingerprint', receipt['fingerprint'])

    def check_recovery(self, point, pending, owner):
        with self.launcher_fixture() as execute:
            self.interrupt_registered_transfer(execute, point)
            result = self.status()
            self.assertEqual((result['status'], result['current_owner']), (pending, owner))
            self.assertEqual(self.observations(), self.source)
            self.assert_held()
            with self.assertRaises((RuntimeError, ValueError)):
                self.transfer(actor='different delegate')
            with self.assertRaises((RuntimeError, ValueError)):
                self.transfer(operation_id='different-transfer')
            self.recover()
        self.assertEqual(self.status()['status'], 'committed')
        self.assertEqual(self.observations(), self.source)
        self.assertEqual(self.rows('SELECT mode FROM wb_buyer_cycle_transitions'), [('cycle',)])
        self.assert_held()

    def test_recover_after_batch_accounting_before_owner_write(self):
        self.check_recovery('prepared', 'prepared', 'legacy')

    def test_recover_after_owner_write_before_final_receipt(self):
        self.check_recovery('policy_committed', 'policy_committed_receipt_pending', 'cycle')

    def test_source_drift_after_interruption_refuses_stale_recovery(self):
        with self.launcher_fixture() as execute:
            self.interrupt_registered_transfer(execute, 'prepared')
            self.seed('later-batch', NOW, [801], [801])
            changed_source = self.observations()
            with self.assertRaises((RuntimeError, ValueError)):
                self.recover()
        self.assertEqual(self.observations(), changed_source)
        self.assertEqual(stage.load_policy(self.root)['mode'], 'legacy')
        self.assert_held()

    def test_recovery_after_explicit_restore_never_changes_owner(self):
        next_window = 'next-spp-test-window'
        with self.launcher_fixture() as execute:
            self.interrupt_registered_transfer(execute, 'prepared')
            self.assertEqual(self.status()['current_owner'], 'legacy')
            result = pause.resume(self.root, **self.hold_args)
            self.assertTrue(result['exact_prior_state_restored'])
            with self.assertRaises((RuntimeError, ValueError)):
                self.recover()
            self.assertFalse(barrier.barrier_status(self.root)['active'])
            self.assertEqual(stage.load_policy(self.root)['mode'], 'legacy')
            self.assertEqual(self.observations(), self.source)
            pause.pause(self.root, **{**self.hold_args, 'window_id': next_window})
            with self.assertRaises((RuntimeError, ValueError)):
                self.recover()
        baseline = pause.load_state(self.root)['baseline_fingerprint']
        result = self.transfer(operation_id='next-spp-transfer', window_id=next_window,
                               baseline_fingerprint=baseline)
        self.assertEqual((result['status'], result['current_owner']), ('committed', 'cycle'))
        self.assertEqual(self.observations(), self.source)
        self.assertEqual(barrier.barrier_status(self.root)['window_id'], next_window)

    def test_native_restore_barrier_and_concurrent_apply_during_transfer(self):
        entered, release = FORK.Event(), FORK.Event()
        def park(phase):
            if phase == 'prepared':
                entered.set()
                if not release.wait(10):
                    raise TimeoutError('missing stand release')
        with child(lambda: self.transfer(fault=park)) as worker:
            self.assertTrue(entered.wait(5))
            try:
                with self.assertRaises(RuntimeError):
                    pause.resume(self.root, **self.hold_args)
                with self.assertRaises(RuntimeError):
                    self.transfer(operation_id='competing-transfer')
                with (self.root / barrier.LOCK_FILENAME).open('rb') as guard:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(self.status('competing-transfer')['status'], 'not_found')
                self.assertEqual(stage.load_policy(self.root)['mode'], 'legacy')
            finally:
                release.set()
            worker.join(10)
            self.assertEqual(worker.exitcode, 0)
        self.assertEqual(self.status()['status'], 'committed')
        self.assert_held()

    def cycle_after_resume(self, *, auth, slot):
        self.transfer()
        pause.resume(self.root, **self.hold_args)
        at = slot + timedelta(minutes=45)
        reads = []
        def buyer(ids, **_options):
            reads.extend(ids)
            return [observed(nm, at, auth) for nm in ids]
        with heavy.heavy_admitted(self.root, operation='cycle'):
            result = stage.collect_cycle_stage(self.runtime, cycle_id='cycle-offline',
                slot_utc=slot.isoformat(), business_date='2026-12-09', requested_nm_ids=ROSTER,
                priority_nm_ids=[], auth_run_reference=auth, profile_reference='profile-a',
                buyer_read=buyer, seller_source=Seller(), now=lambda: at)
        self.assertEqual(result['status'], 'complete')
        return sorted(reads)

    def test_same_slot_same_session_credits_only_saved_observations(self):
        self.assertEqual(self.cycle_after_resume(auth='login-a', slot=SLOT), ROSTER[17:])

    def test_same_slot_new_session_remeasures(self):
        self.assertEqual(self.cycle_after_resume(auth='login-b', slot=SLOT), ROSTER)

    def test_new_slot_same_session_remeasures(self):
        self.assertEqual(self.cycle_after_resume(auth='login-a', slot=SLOT+timedelta(hours=3)), ROSTER)


if __name__ == '__main__':
    unittest.main()
