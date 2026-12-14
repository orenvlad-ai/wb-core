"""Offline acceptance for the exact installed PR 1733 and its retained owner."""
from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ci import post_merge_release_recovery as recovery
from ci import pr1733_completion as case


class Comments:
    def __init__(self):
        self.rows = []

    def get(self, path):
        assert path == '/issues/1733/comments?per_page=100&page=1'
        return deepcopy(self.rows)

    def post(self, path, payload):
        assert path == '/issues/1733/comments'
        self.rows.append(dict(payload, user={'id': 41898282, 'login': 'github-actions[bot]'},
                              performed_via_github_app={'slug': 'github-actions'}))


class LiveChecks(unittest.TestCase):
    def test_rejects_unconfirmed_external_readback(self):
        target = SimpleNamespace(target_id='wb_core_eu_hosted_runtime_active', target_dir='/opt/wb-core-runtime/app',
                                 runtime_env={'REGISTRY_UPLOAD_RUNTIME_DIR': '/opt/wb-core-runtime/state'},
                                 environment_file='/opt/wb-ai/.env')
        with patch.object(recovery, 'collect_prestate', return_value={}), \
                patch.object(recovery.release, 'runtime_readback', side_effect=RuntimeError('readback failed')), \
                patch.object(recovery, '_run_remote_json') as reader:
            with self.assertRaisesRegex(RuntimeError, 'readback failed'):
                case.read_state(target)
            reader.assert_not_called()

    def test_held_window_audit_and_workload_policy(self):
        from apps import search_cluster_cleaner_release_probe as cleaner, secondary_worker_deploy as workers
        from packages.application import business_data_deploy_protection as deploy
        from packages.application import business_data_maintenance_pause as pause, wb_buyer_cycle_stage as buyer

        with TemporaryDirectory() as tmp, ExitStack() as stack:
            directory = Path(tmp)
            owner = dict(case.BINDING, phase='mutation_started', fingerprint=case.STARTED)
            snapshot = dict(quiet=True, admission={'idle': True}, units={'example.timer': {'is_active': 'inactive', 'is_enabled': 'disabled'}}, controls={'policy': 'unchanged'})
            events = [dict(operation_id=case.OWNER, window_id=case.WINDOW, event=event,
                           fingerprint=fingerprint, expected_sha=sha) for event, fingerprint, sha in (
                              ('deploy_prepared', case.PREPARED, ''), ('deploy_mutation_started', case.STARTED, case.MERGE))]
            audit = directory / pause.AUDIT_FILENAME
            audit.write_text('\n'.join(json.dumps(row) for row in events))
            policy = dict(mode='cycle', budget_seconds=2400, reserve_seconds=9600)
            stack.enter_context(patch.object(deploy, 'load', return_value=owner))
            stack.enter_context(patch.object(deploy, '_binding', return_value={'baseline': deepcopy(snapshot), 'hold_readback': deepcopy(snapshot)}))
            stack.enter_context(patch.object(deploy, '_clients', return_value=(None, lambda: snapshot)))
            stack.enter_context(patch.object(buyer, 'load_policy', return_value=policy))
            stack.enter_context(patch.object(cleaner, 'check', return_value={'ok': True, 'settings_source': 'dedicated',
                                                                           'worker': 'maintenance'}))
            worker = stack.enter_context(patch.object(workers, 'reconcile', return_value={}))
            def read(code=None):
                return case._live(directory, directory, directory / 'env', case.BINDING, case.STARTED, case.PREPARED, code or {})
            self.assertEqual(read()['owner'], owner)
            worker.assert_called_once_with(directory, case.OWNER, case.MERGE, action='after_complete', app_dir=directory)
            for target, field, change, reason in (
                    (owner, 'operation_id', 'other', 'original-owner'), (owner, 'fingerprint', 'other', 'owner-audit'),
                    (snapshot, 'quiet', False, 'held-controls'),
                    (snapshot['units']['example.timer'], 'is_active', 'active', 'held-pairs'),
                    (policy, 'mode', 'legacy', 'buyer-policy')):
                with self.subTest(field=field), patch.dict(target, {field: change}), self.assertRaisesRegex(RuntimeError, reason):
                    read()
            audit.write_text(json.dumps(events[0]))
            with self.assertRaisesRegex(RuntimeError, 'owner-audit'):
                read()
            (directory / 'module.py').write_text('changed')
            with self.assertRaisesRegex(RuntimeError, 'installed-source'):
                read({'module.py': '0' * 64})


class ExactCompletionTests(unittest.TestCase):
    def test_exact_identity_and_single_registered_run(self):
        self.assertIs(recovery.installed_completion(case.RUN), case)
        self.assertIsNone(recovery.installed_completion(case.RUN + 1))
        self.assertEqual(recovery._validate_original_receipt(case.SOURCE, release_run_id=case.RUN), case.SOURCE)
        for key in case.SOURCE:
            with self.subTest(field=key), self.assertRaises(recovery.RecoveryError):
                recovery._validate_original_receipt(dict(case.SOURCE, **{key: 'different'}), release_run_id=case.RUN)
        with self.assertRaises(recovery.RecoveryError):
            case.prove_job(b'unrelated', case.SOURCE['gate_run_id'], 'One-shot deployed release')

    def test_original_gate_fingerprint_and_binding(self):
        source = case.SOURCE
        self.assertEqual(recovery.release.operation_id(source['gate_run_id'], case.PR,
            source['base_sha'], source['head_sha'], case.GATE_PLAN), case.OWNER)
        self.assertEqual(len(set(case.CLEANER_FILES)), 13)
        self.assertIn('packages/application/search_cluster_cleaner_daily_auto.py', case.FILES)
        self.assertIn('packages/adapters/templates/sheet_vitrina_v1_keyword_cleaner.js', case.FILES)
        plan = dict(plan_sha256=case.GATE_PLAN, changed_paths=list(case.CLEANER_FILES))
        proof = dict(original_receipt=source, gate_plan=plan)
        with patch.object(recovery, 'collect_evidence', return_value=proof):
            self.assertEqual(case.evidence(None), proof)
            plan['changed_paths'].pop()
            with self.assertRaisesRegex(recovery.RecoveryError, 'installed-file-coverage'):
                case.evidence(None)
        with patch.object(recovery, 'collect_evidence', return_value={
                'original_receipt': case.SOURCE, 'gate_plan': {'plan_sha256': '0' * 64}}):
            with self.assertRaisesRegex(recovery.RecoveryError, 'gate-receipt-binding'):
                case.evidence(None)


class OneShotFinishTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.client = Comments()
        self.owner = dict(case.BINDING, phase='mutation_started', fingerprint=case.STARTED)
        self.state = {'live': {'owner': self.owner, 'cleaner': {'worker': 'maintenance'}},
                      'runtime': {'metadata_sha256': 'a' * 64}}
        self.stack.enter_context(patch.object(case, 'evidence', return_value={'failure': {'job_id': case.JOB}}))
        self.stack.enter_context(patch.object(recovery, 'prove_repo_only_descendant', return_value={'sha': 'd' * 40}))
        self.reader = self.stack.enter_context(patch.object(case, 'read_state', side_effect=lambda _: deepcopy(self.state)))
        self.finish = self.stack.enter_context(patch.object(recovery, '_finish_deploy_protection'))

    def test_finish_once_and_reread_same_operation(self):
        preview = recovery.build_preview(self.client, case.RUN, None)
        self.assertEqual(self.client.rows, [])
        self.assertEqual(preview['stages'], ['canonical-runtime-readback', 'search-cpm-source-and-held-owner-readback',
                                             'native-owner-finish', 'terminal-readback-and-receipt'])
        self.assertTrue({'merge', 'sync', 'metadata-cas', 'restart', 'activation', 'business-write',
                         'owner-switch', 'resume'}.issubset(preview['forbidden_stages']))
        def native_finish(target, source):
            self.assertEqual(source, case.SOURCE)
            self.owner.update(phase='complete', fingerprint='sha256:' + 'f' * 64)
        self.finish.side_effect = native_finish
        token = preview['preview_fingerprint']
        receipt = recovery.apply_recovery(self.client, preview, token, None)
        self.assertEqual(receipt['deployed_sha'], case.MERGE)
        self.assertEqual(receipt['final_readback']['live']['owner']['phase'], 'complete')
        self.assertEqual(recovery.existing_recovery_readback(self.client, case.RUN, token, None)['state'], 'complete')
        self.finish.assert_called_once_with(None, case.SOURCE)
        self.assertEqual(len(self.client.rows), 3)
        self.client.rows[0]['user']['id'] = 1
        with self.assertRaisesRegex(recovery.RecoveryError, 'untrusted-release-marker'):
            recovery.existing_recovery_readback(self.client, case.RUN, token, None)

    def test_unconfirmed_finish_cannot_be_submitted_twice(self):
        preview = recovery.build_preview(self.client, case.RUN, None)
        self.finish.side_effect = TimeoutError
        token = preview['preview_fingerprint']
        self.assertEqual(recovery.apply_recovery(self.client, preview, token, None)['state'], 'ambiguous')
        self.assertEqual(recovery.existing_recovery_readback(self.client, case.RUN, token, None)['state'], 'ambiguous')
        self.finish.assert_called_once()

    def test_source_or_prestate_drift_stops_before_finish(self):
        preview = recovery.build_preview(self.client, case.RUN, None)
        self.state['live']['cleaner']['worker'] = 'changed'
        with self.assertRaisesRegex(recovery.RecoveryError, 'preview-fingerprint'):
            recovery.apply_recovery(self.client, preview, preview['preview_fingerprint'], None)
        self.assertEqual(self.client.rows, [])
        self.finish.assert_not_called()


if __name__ == '__main__':
    unittest.main()
