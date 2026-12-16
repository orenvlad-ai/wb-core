"""Offline acceptance for the exact installed PR 1751 and its retained owner."""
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
from ci import pr1751_completion as case


class Comments:
    def __init__(self):
        self.rows = []

    def get(self, path):
        assert path == '/issues/1751/comments?per_page=100&page=1'
        return deepcopy(self.rows)

    def post(self, path, payload):
        assert path == '/issues/1751/comments'
        self.rows.append(dict(payload, user={'id': 41898282, 'login': 'github-actions[bot]'},
                              performed_via_github_app={'slug': 'github-actions'}))


class LiveChecks(unittest.TestCase):
    def test_rejects_unconfirmed_external_readback(self):
        target = SimpleNamespace(target_id='wb_core_eu_hosted_runtime_active', ssh_destination='wb-core-eu-root',
                                 target_dir='/opt/wb-core-runtime/app',
                                 runtime_env={'REGISTRY_UPLOAD_RUNTIME_DIR': '/opt/wb-core-runtime/state'},
                                 environment_file='/opt/wb-ai/.env')
        with patch.object(recovery, 'collect_prestate', return_value={'metadata_sha256': case.METADATA}), \
                patch.object(recovery.release, 'runtime_readback', side_effect=RuntimeError('readback failed')), \
                patch.object(recovery, '_run_remote_json') as reader:
            with self.assertRaisesRegex(RuntimeError, 'readback failed'):
                case.read_state(target)
            reader.assert_not_called()


class AttemptProofTests(unittest.TestCase):
    def setUp(self):
        repo = {'full_name': recovery.REPOSITORY}
        self.run = dict(id=case.RUN, event='workflow_run', run_attempt=2, head_sha=case.SOURCE['base_sha'],
                        head_branch='main', repository=repo, head_repository=repo)
        self.jobs, self.logs, attempts = {}, {}, []
        for attempt, (route, deploy, other, outcome) in enumerate((
                (153056918931, 153057028415, 153057028413, 'skipped'),
                (153057896382, 153058034624, 153058034396, 'failure')), 1):
            log = b'GATE_RUN_ID: 49682627880' + (b'"reason": "draft-pr"' if attempt == 1 else b'"deploy_required": true')
            self.logs[f'/actions/jobs/{route}/logs'] = log
            attempts.append((route, deploy, other, outcome, recovery.digest(log)))
            self.jobs[f'/actions/runs/{case.RUN}/attempts/{attempt}/jobs?per_page=100'] = dict(
                total_count=3, jobs=[dict(id=job, run_id=case.RUN, run_attempt=attempt,
                    head_sha=case.SOURCE['base_sha'], name=name, status='completed', conclusion=result)
                    for job, name, result in (
                        (route, 'Route successful exact PR Gate plan', 'success'),
                        (deploy, 'One-shot deployed release', outcome),
                        (other, 'One-shot repository release', 'skipped'))])
        self.assertEqual([row[:4] for row in case.ATTEMPTS], [row[:4] for row in attempts])
        self.client = SimpleNamespace(get=self.jobs.__getitem__, request=lambda method, path, raw: self.logs[path])
        mock = patch.object(case, 'ATTEMPTS', attempts)
        mock.start()
        self.addCleanup(mock.stop)

    def test_two_routes_one_install_only(self):
        case.verify_attempts(self.client, self.run)
        for key, bad in [('run_attempt', 3), ('id', case.RUN + 1), ('event', 'workflow_dispatch'),
                         ('head_sha', case.MERGE), ('head_branch', 'other'), ('repository', {})]:
            with self.subTest(field=key), self.assertRaisesRegex(recovery.RecoveryError, 'release-identity'):
                case.verify_attempts(self.client, dict(self.run, **{key: bad}))
        for attempt, data in enumerate(self.jobs.values(), 1):
            for row in data['jobs']:
                with self.subTest(job=row['name'], attempt=attempt), patch.dict(row, conclusion='cancelled'), \
                        self.assertRaisesRegex(recovery.RecoveryError, 'attempt-jobs'):
                    case.verify_attempts(self.client, self.run)
        for path in self.logs:
            with patch.dict(self.logs, {path: self.logs[path] + b'drift'}), \
                    self.assertRaisesRegex(recovery.RecoveryError, 'route-log'):
                case.verify_attempts(self.client, self.run)


class ExactCompletionTests(unittest.TestCase):
    def test_contract_and_sources_bound_to_installed_merge(self):
        # Simulate the immutable git blobs, independently of the Gate checkout depth.
        hashes = {'packages/file%d.py' % n: recovery.digest(b'formula') for n in range(70)}
        epoch = 'wbc0069k16-reviewed-native-v1:' + recovery.digest(recovery.canonical_bytes(hashes))
        contract = dict(formula_epoch=epoch, formula_code_hashes=hashes)
        blobs = {case.CONTRACT: recovery.canonical_bytes(contract)}

        def read(args, cwd):
            self.assertEqual(args[:2], ['git', 'show'])
            self.assertTrue(args[2].startswith(case.MERGE + ':'))
            return blobs.get(args[2].split(':', 1)[1], b'formula')

        with patch.object(case, 'EPOCH', epoch), patch.object(case.subprocess, 'check_output', side_effect=read):
            self.assertEqual(set(case.installed_hashes()), set(hashes).union(case.FILES))
            blobs['packages/file1.py'] = b'wrong'
            with self.assertRaisesRegex(recovery.RecoveryError, 'formula-sources'):
                case.installed_hashes()
            contract['formula_epoch'] = case.OLD_EPOCH
            blobs[case.CONTRACT] = recovery.canonical_bytes(contract)
            with self.assertRaisesRegex(recovery.RecoveryError, 'formula-contract'):
                case.installed_hashes()

    def test_exact_identity_and_single_registered_run(self):
        self.assertIs(recovery.installed_completion(case.RUN), case)
        self.assertIsNone(recovery.installed_completion(case.RUN + 1))
        self.assertEqual(recovery._validate_original_receipt(case.SOURCE, release_run_id=case.RUN), case.SOURCE)
        for key in case.SOURCE:
            with self.subTest(field=key), self.assertRaises(recovery.RecoveryError):
                recovery._validate_original_receipt(dict(case.SOURCE, **{key: 'different'}), release_run_id=case.RUN)
        with self.assertRaises(recovery.RecoveryError):
            case.prove_job(b'unrelated', case.SOURCE['gate_run_id'], 'One-shot deployed release')

    def test_exact_job_and_stages(self):
        raw = ('"phase": "before_complete" "phase": "after_complete" "reason": "deploy-readback-failed" '
               + case.OWNER + ' ' + case.MERGE).encode()
        job = 'One-shot deployed release'
        with patch.object(case, 'JOB_LOG', recovery.digest(raw)):
            self.assertEqual(case.prove_job(raw, 49682627880, job)['job_id'], 153058034624)
            for payload, gate in [(raw + b'!', 49682627880), (raw, 49682627881)]:
                with self.assertRaisesRegex(recovery.RecoveryError, 'job-identity'):
                    case.prove_job(payload, gate, job)
        bad = raw.replace(b'before_complete', b'after_complete')
        with patch.object(case, 'JOB_LOG', recovery.digest(bad)), self.assertRaisesRegex(recovery.RecoveryError, 'job-stages'):
            case.prove_job(bad, 49682627880, job)

    def test_original_gate_fingerprint_and_binding(self):
        source = case.SOURCE
        self.assertEqual(recovery.release.operation_id(source['gate_run_id'], case.PR,
            source['base_sha'], source['head_sha'], case.GATE_PLAN), case.OWNER)
        self.assertEqual(len(set(case.CHANGED)), 4)
        self.assertIn('packages/application/management_tax.py', case.FILES)
        self.assertIn('packages/application/business_data_formula_resume.py', case.FILES)
        plan = dict(plan_sha256=case.GATE_PLAN, changed_paths=list(case.TESTS + case.CHANGED))
        proof = dict(original_receipt=source, gate_plan=plan)
        with patch.object(recovery, 'collect_evidence', return_value=proof):
            self.assertEqual(case.evidence(None), proof)
            plan['changed_paths'].append('apps/unexpected.py')
            with self.assertRaisesRegex(recovery.RecoveryError, 'installed-file-coverage'):
                case.evidence(None)
            plan['changed_paths'] = list(case.TESTS + case.CHANGED[:-1])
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
        self.assertEqual(preview['stages'], ['canonical-runtime-readback', 'personal-ui-formula-and-held-owner-readback',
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

    def test_lost_response_after_success_read_back_only(self):
        def finish_then_lose_response(target, source):
            self.owner.update(phase='complete', fingerprint='sha256:' + 'f' * 64)
            raise TimeoutError
        self.finish.side_effect = finish_then_lose_response
        preview = recovery.build_preview(self.client, case.RUN, None)
        token = preview['preview_fingerprint']
        result = recovery.apply_recovery(self.client, preview, token, None)
        self.assertEqual(result['state'], 'complete')
        self.assertEqual(result['source'], case.SOURCE)
        self.assertEqual(recovery.existing_recovery_readback(self.client, case.RUN, token, None)['state'], 'complete')
        self.finish.assert_called_once()

    def test_wrong_preview_or_changed_owner_cannot_start(self):
        preview = recovery.build_preview(self.client, case.RUN, None)
        with self.assertRaisesRegex(recovery.RecoveryError, 'preview-fingerprint'):
            recovery.apply_recovery(self.client, preview, '0' * 64, None)
        self.owner['phase'] = 'complete'
        with self.assertRaisesRegex(recovery.RecoveryError, 'initial-owner-not-started'):
            recovery.apply_recovery(self.client, preview, preview['preview_fingerprint'], None)
        self.assertEqual(self.client.rows, [])
        self.finish.assert_not_called()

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
