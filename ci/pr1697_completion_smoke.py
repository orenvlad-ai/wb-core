"""Offline proof that finishing PR 1697 can only acknowledge its installed release."""
from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ci import post_merge_release_recovery as recovery
from ci import pr1697_completion as completion


ORIGINAL = {
    "schema": "wb-core.release-receipt/v3", "state": "blocked", "reason": "deploy-readback-failed",
    "base_sha": "c53771dd546cc3e161028817da900f8783fec6be", "head_sha": "23ec0cf8079a1eaf8798dfd7d0dee2a21c9bb693",
    "merge_sha": "69d9b9a1080e82009516d65a1f45878fa15af2eb", "deployed_sha": None,
    "gate_run_id": 48290474266, "operation_id": "release-v3-292c97879c445417030f6512f9f03f55",
    "pull_request": 1697, "release_kind": "live_runtime",
}


class SourceProofTests(unittest.TestCase):
    def test_only_the_blocked_original_receipt_matches(self):
        self.assertEqual(completion.validate_original_receipt(deepcopy(ORIGINAL)), ORIGINAL)
        for key, value in (
            ("base_sha", ORIGINAL["head_sha"]), ("head_sha", ORIGINAL["merge_sha"]),
            ("merge_sha", ORIGINAL["base_sha"]), ("deployed_sha", ORIGINAL["merge_sha"]),
            ("gate_run_id", 48282159814), ("pull_request", 1696), ("state", "deployed"),
            ("operation_id", "release-v3-" + "0" * 32), ("reason", "failed"),
        ):
            with self.subTest(field=key), self.assertRaises(recovery.RecoveryError):
                completion.validate_original_receipt({**ORIGINAL, key: value})


class CanonicalReadbackTests(unittest.TestCase):
    def test_runner_refusal_and_changed_installed_state_both_block_completion(self):
        target = SimpleNamespace(target_id='wb_core_eu_hosted_runtime_active',
                                 target_dir='/opt/wb-core-runtime/app', environment_file='/example.env',
                                 runtime_env={'REGISTRY_UPLOAD_RUNTIME_DIR': '/opt/wb-core-runtime/state'})
        runtime = {'metadata': {'commit': completion.MERGE, 'deployment_complete': True}}
        with ExitStack() as stack:
            pre = stack.enter_context(patch.object(recovery, 'collect_prestate', return_value=runtime))
            canonical = stack.enter_context(patch.object(recovery.release, 'runtime_readback'))
            remote = stack.enter_context(patch.object(recovery, '_run_remote_json', return_value={'ok': True}))
            stack.enter_context(patch.object(completion, '_code_hashes', return_value={}))
            canonical.side_effect = RuntimeError('deploy-readback-failed')
            with self.assertRaisesRegex(RuntimeError, 'deploy-readback-failed'):
                completion.read_state(target)
            canonical.assert_called_once_with(json.loads(recovery.TARGET_FILE.read_text()), completion.MERGE)
            remote.assert_not_called()
            canonical.side_effect = None
            pre.side_effect = [runtime, {'metadata': {'commit': ORIGINAL['base_sha']}}]
            with self.assertRaisesRegex(RuntimeError, 'runtime-changed-during-readback'):
                completion.read_state(target)
            pre.assert_called_with(target, completion.MERGE, require_incomplete=False)
            compile(remote.call_args.args[1], '<readback>', 'exec')


class NativeFinishTests(unittest.TestCase):
    def test_terminal_owner_requires_installed_markers_and_a_live_registry(self):
        from apps import hosted_runtime_deploy_barrier_protection_smoke as fixture
        from packages.application import business_data_deploy_protection as owner
        from packages.application import business_data_maintenance_pause as pause
        from packages.application import business_data_write_barrier as barrier

        host = fixture.ProtectionTests("test_prepared_cancel_wins_and_then_sync_start_is_refused")
        host.setUp()
        self.addCleanup(host.doCleanups)
        host.held()
        runtime = host.runtime
        op, sha = ORIGINAL["operation_id"], ORIGINAL["merge_sha"]
        owner.claim(runtime, op, quiet_reader=host.quiet)
        owner.start(runtime, op, sha)
        baseline = tuple((runtime / name).read_bytes() for name in (pause.STATE_FILENAME, barrier.STATE_FILENAME))
        commands = host.systemd.calls.copy()
        (runtime / ".wb-core-runtime-sha").write_text(sha)
        metadata = runtime / ".wb-core-deploy.json"
        metadata.write_text(json.dumps({"commit": sha, "deployment_complete": False}))
        service = {"active_state": "active", "main_pid": 73}
        def finish():
            return owner.finish(runtime, op, sha, app_dir=runtime, registry_reader=lambda: service)
        with self.assertRaises(RuntimeError):
            finish()
        metadata.write_text(json.dumps({"commit": sha, "deployment_complete": True}))
        with patch.dict(service, main_pid=0), self.assertRaises(RuntimeError):
            finish()
        self.assertEqual(owner.load(runtime)["phase"], "mutation_started")
        self.assertEqual(finish()["phase"], "complete")
        audit = [json.loads(line) for line in (runtime / pause.AUDIT_FILENAME).read_text().splitlines()]
        self.assertEqual([row["event"] for row in audit if row.get("operation_id") == op],
                         ["deploy_prepared", "deploy_mutation_started", "deploy_complete"])
        self.assertEqual(baseline, tuple((runtime / name).read_bytes() for name in (pause.STATE_FILENAME, barrier.STATE_FILENAME)))
        self.assertEqual(host.systemd.calls, commands)
        self.assertFalse((runtime / ".wb-buyer-cycle-policy.json").exists())


class TrustedComments:
    """The recovery marker is accepted only from the actual Actions app identity."""

    def __init__(self):
        self.rows = []

    def get(self, path):
        assert path == '/issues/1697/comments?per_page=100&page=1'
        return deepcopy(self.rows)

    def post(self, path, payload):
        assert path == '/issues/1697/comments'
        self.rows.append(dict(payload, user={'id': 41898282, 'login': 'github-actions[bot]'},
                              performed_via_github_app={'slug': 'github-actions'}))


class CompletionRunTests(unittest.TestCase):
    def setUp(self):
        self.client = TrustedComments()
        self.target = object()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.trace = []
        self.owner = dict(operation_id=ORIGINAL['operation_id'], expected_sha=ORIGINAL['merge_sha'],
                          window_id=completion.WINDOW, baseline_fingerprint=completion.BASELINE,
                          phase='mutation_started', fingerprint=completion.STARTED)
        self.live = dict(owner=self.owner, buyer_policy={'mode': 'legacy'}, units={'timer': 'inactive'},
                         workers={'service': 'verified'}, storage={'device': 2049, 'inode': 880491})
        self.runtime = dict(metadata_sha256='a' * 64, metadata={'commit': ORIGINAL['merge_sha'], 'deployment_complete': True})
        self.proof = dict(original_receipt=deepcopy(ORIGINAL), gate_plan={'plan_sha256': completion.GATE_PLAN},
                          failure={'stage': 'trusted-runtime-readback-after-complete-install'})
        self.stack.enter_context(patch.object(recovery, 'collect_evidence', return_value=self.proof))
        self.stack.enter_context(patch.object(recovery, 'prove_repo_only_descendant', return_value={'sha': 'd' * 40}))
        self.reader = self.stack.enter_context(patch.object(completion, 'read_state', side_effect=self.read))
        self.finish = self.stack.enter_context(patch.object(recovery, '_finish_deploy_protection', side_effect=self.native))
        for name in ('_claim_deploy_protection', '_resume_started_deploy_protection', '_protect_deploy_command',
                     '_run_remote_json'):
            self.stack.enter_context(patch.object(recovery, name, side_effect=AssertionError(name)))

    def read(self, target):
        self.assertIs(target, self.target)
        self.trace.append(('read', self.owner['phase']))
        return deepcopy(dict(live=self.live, runtime=self.runtime))

    def native(self, target, source):
        self.assertIs(target, self.target)
        self.assertEqual(source, ORIGINAL)
        self.trace.append(('finish', self.owner['phase']))
        self.owner.update(phase='complete', fingerprint='sha256:' + 'e' * 64)

    def run_mode(self, mode, fingerprint=None):
        return completion.run(self.client, self.target, mode, fingerprint)

    def prepare(self):
        preview = self.run_mode('preview')
        self.assertEqual(self.client.rows, [])
        self.finish.assert_not_called()
        return preview['preview_fingerprint']

    def test_finish_once_and_reread_after_a_lost_native_response(self):
        token = self.prepare()
        def accepted_no_response(target, source):
            self.native(target, source)
            raise TimeoutError
        self.finish.side_effect = accepted_no_response
        receipt = self.run_mode('apply', token)
        self.assertEqual(receipt['source'], ORIGINAL)
        self.assertEqual(receipt['deployed_sha'], ORIGINAL['merge_sha'])
        self.assertEqual(receipt['completed_stages'], completion.STAGES)
        self.assertEqual(receipt['final_readback']['live']['owner']['phase'], 'complete')
        self.assertEqual(receipt['original_cancelled_release'], completion.ORIGINAL)
        self.assertEqual(len(self.client.rows), 3)
        self.assertEqual(self.trace[-1], ('read', 'complete'))
        self.assertEqual(self.run_mode('apply', token)['state'], 'complete')
        self.finish.assert_called_once_with(self.target, ORIGINAL)
        self.assertEqual(len(self.client.rows), 3)

    def test_ambiguous_owner_has_no_terminal_receipt(self):
        token = self.prepare()
        self.finish.side_effect = TimeoutError
        result = self.run_mode('apply', token)
        self.assertEqual((result['state'], result['recovery']), ('ambiguous', 'readback-only'))
        self.finish.assert_called_once()
        self.assertEqual(self.trace[-1], ('read', 'mutation_started'))
        self.assertEqual(len(self.client.rows), 2)
        self.assertEqual(self.run_mode('apply', token)['state'], 'ambiguous')
        self.run_mode('preview')
        self.finish.assert_called_once()

    def test_rejects_initial_unknown_or_complete_phase_and_wrong_fingerprint(self):
        for phase in ('prepared', 'cancelled', 'complete', 'unknown'):
            with self.subTest(phase=phase), patch.dict(self.owner, phase=phase), self.assertRaises(recovery.RecoveryError):
                self.run_mode('preview')
        token = self.prepare()
        with self.assertRaises(recovery.RecoveryError):
            self.run_mode('apply', token + 'x')
        self.assertEqual(self.client.rows, [])
        self.finish.assert_not_called()

    def test_readback_drift_before_or_after_finish_blocks_the_receipt(self):
        for field, change in [('workers', {'service': 'down'}), ('units', {'timer': 'active'}),
                              ('storage', {'inode': 9}), ('buyer_policy', {'mode': 'cycle'})]:
            with self.subTest(field=field):
                self.client.rows.clear()
                token = self.prepare()
                first = self.read(self.target)
                changed = deepcopy(first)
                changed['live'][field] = change
                self.reader.side_effect = [first, changed]
                with self.assertRaises(recovery.RecoveryError):
                    self.run_mode('apply', token)
                self.finish.assert_not_called()
                self.assertEqual(len(self.client.rows), 1)
                self.reader.side_effect = self.read
        self.client.rows.clear()
        token = self.prepare()
        def finish_with_drift(target, source):
            self.native(target, source)
            self.runtime['metadata']['deployment_complete'] = False
        self.finish.side_effect = finish_with_drift
        with self.assertRaises(recovery.RecoveryError):
            self.run_mode('apply', token)
        self.finish.assert_called_once()
        self.assertEqual(len(self.client.rows), 2)

    def test_corrupt_or_untrusted_receipt_does_not_confirm_completion(self):
        token = self.prepare()
        self.run_mode('apply', token)
        original = deepcopy(self.client.rows)
        marker = recovery._receipt_marker(recovery.recovery_operation_id(completion.RUN, ORIGINAL))
        correct = recovery._comment_payload(original[-1]['body'], marker)
        for field, wrong in [('deployed_sha', ORIGINAL['base_sha']), ('completed_stages', []),
                             ('schema', 'invalid'), ('final_readback', {}), ('original_cancelled_release', {})]:
            with self.subTest(field=field):
                self.client.rows = deepcopy(original)
                self.client.rows[-1]['body'] = marker + '\n```json\n' + json.dumps({**correct, field: wrong}) + '\n```'
                with self.assertRaises(recovery.RecoveryError):
                    self.run_mode('apply', token)
        self.client.rows = deepcopy(original)
        self.client.rows[-1]['user']['id'] = 1
        with self.assertRaises(recovery.RecoveryError):
            self.run_mode('apply', token)
        self.finish.assert_called_once()

    def test_job_and_gate_evidence_is_required_before_preview(self):
        job = 'One-shot deployed release'
        for gate, name in ((ORIGINAL['gate_run_id'], job), (0, job), (ORIGINAL['gate_run_id'], 'foreign')):
            with self.subTest(gate=gate, name=name), self.assertRaises(recovery.RecoveryError):
                completion.prove_job(b'incomplete run', gate, name)
        with patch.dict(self.proof['gate_plan'], plan_sha256='0' * 64), self.assertRaises(recovery.RecoveryError):
            self.run_mode('preview')
        self.reader.assert_not_called()
        self.finish.assert_not_called()


class LiveEvidenceTests(unittest.TestCase):
    """Exercise the installed readback predicates on local synthetic evidence."""

    def setUp(self):
        from packages.application import business_data_maintenance_pause as pause
        from packages.application import business_data_schedule_profile as schedule

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory()))
        self.audit = self.root / pause.AUDIT_FILENAME
        self.owner = dict(phase='mutation_started', operation_id=completion.OWNER, expected_sha=completion.MERGE,
                          window_id=completion.WINDOW, baseline_fingerprint=completion.BASELINE, fingerprint=completion.STARTED)
        current = self.owner
        original = completion.ORIGINAL
        old = dict(current, phase='cancelled', fingerprint=original['cancelled_fingerprint'],
                   operation_id=original['operation_id'], expected_sha='')
        cancelled = dict(schema_version='held_deploy_legacy_cancellation_v1', owner=old)
        cancelled['fingerprint'] = schedule.fingerprint(cancelled)
        self.events = [dict(old, event='deploy_prepared', fingerprint=original['prepared_fingerprint']),
                       dict(old, event='deploy_cancelled'),
                       dict(current, event='deploy_prepared', expected_sha=''), dict(current, event='deploy_mutation_started')]
        self.write_audit()
        self.units = {'example.timer': dict(is_enabled='disabled', is_active='inactive', properties={'UnitContentDigest': 'abc'})}
        self.current = dict(quiet=True, admission={'idle': True}, controls={}, units=self.units)
        self.buyer = dict(mode='legacy', budget_seconds=2400, reserve_seconds=9600)
        self.roles = {name: dict(identity_ok=True, reserve_breached=False, reserve_mode='fixed',
                                 required_reserve_bytes=8, available_bytes=10)
                      for name in ('root', 'backup', 'warehouse_backup', 'generation')}
        name = 'cleaner-shadow-3d4fce612d89478187d4a4f80d5fbe12.sqlite3'
        class SelectedPath(type(self.root)):
            def stat(self):
                return SimpleNamespace(st_dev=2049, st_ino=880491, st_size=960126976, st_mtime_ns=123)
        selected = SelectedPath(self.root / name)
        self.inventory = dict(path=str(selected), registered=True, owner='search_cluster_cleaner_active_store',
                              classification='essential_bounded_business_writer', device=2049, inode=880491,
                              size_bytes=960126976)
        self.disk = dict(alerts=[], unregistered_large_root_files=[], large_root_files=[self.inventory],
                         policy_sha256='sha256:3bf98ced418bf7432c148b42c099dbfd3bedacce6247a463330e177e16ccd937',
                         storage_registry={'ok': True, 'roles': self.roles})
        self.cleaner = dict(ok=True, worker='maintenance', settings_source='dedicated')
        def provider(name, value):
            return self.stack.enter_context(patch('packages.application.' + name, return_value=value))
        provider('business_data_deploy_protection.load', self.owner)
        provider('business_data_deploy_protection._binding', {'baseline': {'controls': {}, 'units': deepcopy(self.units)}})
        provider('business_data_deploy_protection._clients', (None, lambda: self.current))
        provider('business_data_schedule_profile.read_private', cancelled)
        provider('business_data_deploy_protection._fingerprint', old['fingerprint'])
        provider('wb_buyer_cycle_stage.load_policy', self.buyer)
        provider('root_storage_policy.load_policy', {})
        provider('root_storage_policy.collect_root_storage_status', self.disk)
        provider('storage_registry.StoreRegistry', object())
        provider('search_cluster_cleaner_store.CleanerStore', SimpleNamespace(path=selected))
        provider('search_cluster_cleaner_storage_registration.registered_cleaner_store', True)
        self.stack.enter_context(patch('apps.search_cluster_cleaner_release_probe.check', return_value=self.cleaner))
        self.workers = self.stack.enter_context(patch('apps.secondary_worker_deploy.reconcile', return_value={}))

    def write_audit(self):
        self.audit.write_text(''.join(json.dumps(row) + '\n' for row in self.events))

    def live(self):
        return completion._live(self.root, self.root, self.root / 'env', {})

    def test_actual_refusals_for_live_phase_hold_disk_workers_and_history(self):
        self.assertEqual(self.live()['storage']['selected_inode'], 880491)
        self.workers.assert_called_once_with(self.root, completion.OWNER, completion.MERGE,
                                             action='after_complete', app_dir=self.root)
        faults = ((self.owner, 'operation_id', 'other', 'owner'), (self.owner, 'phase', 'unknown', 'owner'),
                  (self.owner, 'expected_sha', ORIGINAL['base_sha'], 'owner'),
                  (self.owner, 'baseline_fingerprint', '', 'owner'), (self.current, 'quiet', False, 'quiet-controls'),
                  (self.current['admission'], 'idle', False, 'quiet-controls'),
                  (self.units['example.timer']['properties'], 'UnitContentDigest', 'other', 'held-unit-source'),
                  (self.buyer, 'mode', 'cycle', 'buyer-owner-preserved'),
                  (self.disk, 'alerts', ['disk'], 'fresh-storage'), (self.roles['root'], 'available_bytes', 7, 'fresh-storage-roles'),
                  (self.inventory, 'inode', 880492, 'cleaner-inventory'), (self.cleaner, 'worker', 'busy', 'cleaner-readiness'))
        for subject, key, change, reason in faults:
            with self.subTest(key=key, reason=reason), patch.dict(subject, {key: change}):
                with self.assertRaisesRegex(RuntimeError, reason):
                    self.live()
        self.events.pop(1)
        self.write_audit()
        with self.assertRaisesRegex(RuntimeError, 'original-audit'):
            self.live()


if __name__ == '__main__':
    unittest.main()
