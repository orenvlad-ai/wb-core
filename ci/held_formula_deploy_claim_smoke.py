#!/usr/bin/env python3
"""Native synthetic pause/owner/formula proof; no production connections."""
from pathlib import Path
import json
import shlex
import sys
import unittest
import subprocess
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.business_data_formula_resume_smoke import FormulaResumeTests, OP
from packages.application import business_data_maintenance_pause as pause
from packages.application import business_data_write_barrier as barrier
from packages.application import business_data_deploy_protection as deploy
from ci import held_formula_deploy_claim as claim


class HeldClaimTests(unittest.TestCase):
    setUp = FormulaResumeTests.setUp

    def claim(self, operation='next-deploy', **kwargs):
        return claim.claim(self.runtime, operation, app_dir=self.app,
            unit_directory=self.units, **self.options, **kwargs)

    def test_claim_retains_exact_proof_without_resume(self):
        before = {name: (self.runtime / name).read_bytes()
            for name in (pause.STATE_FILENAME, barrier.STATE_FILENAME)}
        result = self.claim()
        self.assertEqual(result['phase'], 'prepared')
        self.assertEqual(result['operation_id'], 'next-deploy')
        proof = json.loads((self.runtime / claim.FILENAME).read_text())
        self.assertEqual(proof['plan']['authority']['owner']['operation_id'], OP)
        self.assertEqual(proof['plan']['baseline'], self.baseline)
        self.assertFalse((self.runtime / '.business-data-formula-resume').exists())
        self.assertTrue(pause.readback(self.runtime, **self.options)['quiet'])
        for name, data in before.items():
            self.assertEqual((self.runtime / name).read_bytes(), data)

    def test_foreign_configuration_drift_cannot_claim(self):
        unit = pause.TIMERS[0]
        self.systemd.states[unit]['properties']['AccuracyUSec'] = '19s'
        owner = deploy.load(self.runtime)
        with self.assertRaises(RuntimeError): self.claim()
        self.assertEqual(deploy.load(self.runtime), owner)
        self.assertFalse((self.runtime / claim.FILENAME).exists())

    def test_modified_formula_source_cannot_claim(self):
        path = self.app / 'packages/application/fbs_snapshot_cost.py'
        path.write_bytes(path.read_bytes() + b'\n# unauthorized drift\n')
        with self.assertRaises(RuntimeError): self.claim()
        self.assertEqual(deploy.load(self.runtime)['phase'], 'complete')

    def test_terminal_same_operation_refused(self):
        with self.assertRaisesRegex(RuntimeError, 'terminal'): self.claim(OP)

    def test_orphan_proof_is_not_overwritten(self):
        path = self.runtime / claim.FILENAME
        barrier._atomic_write_private_json(path, {'operation_id': 'other-deploy'})
        before = path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'unconsumed'): self.claim()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(deploy.load(self.runtime)['phase'], 'complete')

    def native_claim(self, operation):
        return deploy.claim(self.runtime, operation,
            quiet_reader=lambda: pause.readback(self.runtime, **self.options),
            formula_context=dict(app_dir=self.app, unit_directory=self.units, **self.options))

    def start_prepared(self, operation, sha):
        from packages.application import business_data_held_formula as held
        kwargs = {}
        if hasattr(held, 'read_claim'):
            kwargs['formula_context'] = dict(app_dir=self.app, unit_directory=self.units, **self.options)
        return deploy.start(self.runtime, operation, sha, **kwargs)

    def test_lost_success_revalidates_same_prepared_without_writes(self):
        expected = self.native_claim('native-A-operation')
        with patch.object(deploy, '_save', side_effect=AssertionError('repeated save')), \
                patch.object(barrier, '_atomic_write_private_json', side_effect=AssertionError('repeated write')):
            self.assertEqual(self.claim(expected['operation_id'], readback_only=True), expected)
            with self.assertRaises(RuntimeError):
                self.claim('foreign-operation', readback_only=True)
        self.assertEqual(deploy.load(self.runtime), expected)

    def test_unsubmitted_or_already_started_claim_is_not_a_lost_success(self):
        with self.assertRaises(RuntimeError):
            self.claim(readback_only=True)
        prepared = self.claim()
        self.start_prepared(prepared['operation_id'], 'b' * 40)
        for readback in (False, True):
            with self.assertRaises(RuntimeError):
                self.claim(readback_only=readback)

    def test_legacy_cancellation_proof_must_be_fresh(self):
        first = self.native_claim('native-A-operation')
        cancelled = deploy.cancel_prepared(self.runtime, first['operation_id'], first['fingerprint'])
        original = (self.runtime / claim.FILENAME).read_bytes()
        path = self.app / 'packages/application/fbs_snapshot_cost.py'
        path.write_bytes(path.read_bytes() + b'\n# drift after cancel\n')
        with self.assertRaises(RuntimeError):
            self.claim('native-B-operation')
        self.assertEqual(deploy.load(self.runtime), cancelled)
        self.assertEqual((self.runtime / claim.FILENAME).read_bytes(), original)

    def test_cancelled_receipt_survives_interrupted_successor_and_later_cancel(self):
        first = self.native_claim('native-A-operation')
        native_cancel = deploy.cancel_prepared(self.runtime, first['operation_id'], first['fingerprint'])
        original = (self.runtime / claim.FILENAME).read_bytes()
        # On old runtime the only copy is the singleton. A controller can die
        # around any durable write: tombstone A, archive A/B, singleton or owner.
        a, b = first['operation_id'], 'native-B-operation'
        paths = [claim._record_path(self.runtime, 'cancel', a), claim._record_path(self.runtime, 'claim', a),
                 claim._record_path(self.runtime, 'claim', b), self.runtime / claim.FILENAME,
                 self.runtime / deploy.FILENAME]
        initial = {p: p.read_bytes() if p.exists() else None for p in paths}
        atomic = barrier._atomic_write_private_json
        from packages.application import business_data_held_formula as held
        if hasattr(held, 'read_claim'):
            # Updated native has its own immutable writer ordering and crash matrix.
            saved = self.claim(b)
            deploy.cancel_prepared(self.runtime, b, saved['fingerprint'])
            with self.assertRaises(RuntimeError):
                self.claim(a)
            return
        for path in paths:
            for after in (False, True):
                with self.subTest(write=path.name, after=after):
                    for file, data in initial.items():
                        if data is None:
                            file.unlink(missing_ok=True)
                        else:
                            file.write_bytes(data)
                    claim._record_path(self.runtime, 'cancel', b).unlink(missing_ok=True)
                    def crash(file, value):
                        if file == path and not after:
                            raise InterruptedError('before write')
                        atomic(file, value)
                        if file == path and after:
                            raise InterruptedError('after write')
                    with patch.object(barrier, '_atomic_write_private_json', side_effect=crash):
                        with self.assertRaises(InterruptedError):
                            self.claim(b)
                    prepared = self.claim(b)
                    self.assertEqual(prepared['operation_id'], b)
                    self.assertEqual(json.loads(claim._record_path(self.runtime, 'claim', a).read_text()), json.loads(original))
                    self.assertEqual(json.loads(claim._record_path(self.runtime, 'cancel', a).read_text())['owner'], native_cancel)
                    self.assertEqual(self.claim(b, readback_only=True), prepared)
                    cancelled_b = deploy.cancel_prepared(self.runtime, b, prepared['fingerprint'])
                    for obsolete in (a, b):
                        with self.assertRaises(RuntimeError):
                            self.claim(obsolete)
                    self.assertEqual(deploy.load(self.runtime), cancelled_b)

    def test_ssh_lost_response_requests_one_readback_with_original_identity(self):
        from ci import github_release_runner as runner
        for err in (subprocess.TimeoutExpired('ssh', 120), subprocess.CalledProcessError(255, 'ssh'),
                    subprocess.CalledProcessError(1, 'ssh')):
            with patch.object(runner.runner, 'configure_ssh'), \
                    patch.object(runner, 'remote_shell', side_effect=lambda **kw: str(kw['readback_only'])) as shell, \
                    patch.object(runner.subprocess, 'run', side_effect=[err, None]):
                if isinstance(err, subprocess.CalledProcessError) and err.returncode == 1:
                    with self.assertRaises(subprocess.CalledProcessError):
                        runner.prepare_deploy_ownership('same-operation')
                    self.assertEqual(shell.call_count, 1)
                else:
                    runner.prepare_deploy_ownership('same-operation')
                    self.assertEqual([c.kwargs['readback_only'] for c in shell.call_args_list], [False, True])
                    self.assertEqual({c.kwargs['operation'] for c in shell.call_args_list}, {'same-operation'})

    def test_cancelled_owner_from_a_closed_window_allows_new_unchanged_pause(self):
        from apps.hosted_runtime_deploy_barrier_protection_smoke import ProtectionTests
        fixture = ProtectionTests('test_prepared_cancel_wins_and_then_sync_start_is_refused')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.held()
        options = dict(systemd=fixture.systemd, activity_reader=fixture.activity,
                       proc_root=fixture.proc, app_dir=fixture.runtime)
        first = claim.claim(fixture.runtime, 'abandoned-release-A', **options)
        deploy.cancel_prepared(fixture.runtime, first['operation_id'], first['fingerprint'])
        self.assertEqual(pause.resume(fixture.runtime, **fixture.options)['status'], 'restored')
        self.assertEqual(pause.pause(fixture.runtime, **dict(fixture.options, window_id='new-independent-window'))['status'], 'held')
        second = claim.claim(fixture.runtime, 'release-new-window', **options)
        self.assertEqual((second['phase'], second['window_id']), ('prepared', 'new-independent-window'))
        deploy.cancel_prepared(fixture.runtime, second['operation_id'], second['fingerprint'])
        with self.assertRaises(RuntimeError):
            claim.claim(fixture.runtime, first['operation_id'], **options)

    def test_new_window_archives_completed_owner_singleton_before_replacing_owner(self):
        from packages.application import business_data_formula_resume as formula
        first = self.native_claim('completed-release-Q')
        op, sha = first['operation_id'], 'b' * 40
        self.start_prepared(op, sha)
        (self.app / '.wb-core-runtime-sha').write_text(sha + '\n')
        (self.app / '.wb-core-deploy.json').write_text(json.dumps(dict(
            schema_version='wb_core_deploy_metadata_v2', commit=sha, deployment_complete=True)))
        deploy.finish(self.runtime, op, sha, app_dir=self.app,
                      registry_reader=lambda: dict(active_state='active', main_pid=42))
        options = {**self.preview_options, 'operation_id': op, 'expected_sha': sha}
        plan = formula.preview(self.runtime, **options)
        formula.apply(self.runtime, reviewed_plan=plan, expected_fingerprint=plan['fingerprint'],
                      actor='fixture', reason='test restore', **self.options)
        self.assertEqual(pause.pause(self.runtime, **dict(self.pause_options, window_id='new-clean-window'))['status'], 'held')
        path = self.runtime / claim.FILENAME
        old_proof = path.read_bytes()
        with patch.object(deploy, '_save', side_effect=InterruptedError('before new owner')):
            with self.assertRaises(InterruptedError):
                self.claim('new-window-release')
        self.assertFalse(path.exists())
        self.assertEqual(json.loads(claim._record_path(self.runtime, 'claim', op).read_text()), json.loads(old_proof))
        self.assertEqual(self.claim('new-window-release')['phase'], 'prepared')

    def test_transport_is_one_quoted_read_proof_and_claim(self):
        command = claim.remote_shell(app_dir="/app 'quoted", runtime_dir='/state',
            env_file='/private/env', operation='next-deploy')
        words = shlex.split(command)
        self.assertEqual(words[:2], ['python3', '-c'])
        compile(words[2], '<bootstrap>', 'exec')
        self.assertNotIn('formula.apply', words[2])


def run():
    result = unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromTestCase(HeldClaimTests))
    if not result.wasSuccessful(): raise AssertionError('held formula deploy claim smoke failed')


if __name__ == '__main__': run()
