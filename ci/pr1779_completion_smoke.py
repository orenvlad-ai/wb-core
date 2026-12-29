"""Offline acceptance for the installed releases after a startup timeout and their retained owners."""
from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
import io
import json
from pathlib import Path
from zipfile import ZipFile
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ci import post_merge_release_recovery as recovery
if __name__ == '__main__' and sys.argv[1:] == ['--pr1804']:
    sys.argv.pop()
    from ci import pr1804_completion as case
    FILE_COUNT, COMMAND_COUNT, FORMULA_COUNT = 15, 221, 105
else:
    from ci import pr1779_completion as case
    FILE_COUNT, COMMAND_COUNT, FORMULA_COUNT = 51, 289, 100


class Comments:
    def __init__(self):
        self.rows = []

    def get(self, path):
        assert path == f'/issues/{case.PR}/comments?per_page=100&page=1'
        return deepcopy(self.rows)

    def post(self, path, payload):
        assert path == f'/issues/{case.PR}/comments'
        self.rows.append(dict(payload, user={'id': 41898282, 'login': 'github-actions[bot]'},
                              performed_via_github_app={'slug': 'github-actions'}))


class LiveChecks(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.target = SimpleNamespace(target_id='wb_core_eu_hosted_runtime_active', ssh_destination='wb-core-eu-root',
                                      target_dir='/opt/wb-core-runtime/app',
                                      runtime_env={'REGISTRY_UPLOAD_RUNTIME_DIR': '/opt/wb-core-runtime/state'},
                                      environment_file='/opt/wb-ai/.env')
        self.owner = dict(case.BINDING, phase='mutation_started', fingerprint=case.STARTED)
        self.state = dict(metadata_sha256=case.METADATA, main_pid=case.PID)
        files = {'fixture': recovery.digest(b'fixture')}
        self.live = dict(owner=self.owner, registry_invocation=case.INVOCATION, file_count=1,
                         files_fingerprint='sha256:' + recovery.digest(recovery.canonical_bytes(files)))
        self.stack.enter_context(patch.object(case, 'installed_hashes', return_value=files))
        self.prestate = self.stack.enter_context(patch.object(recovery, 'collect_prestate', return_value=self.state))
        self.remote = self.stack.enter_context(patch.object(recovery, '_run_remote_json', return_value=self.live))
        self.startup = self.stack.enter_context(patch.object(case, 'wait_for_startup'))
        self.canonical = self.stack.enter_context(patch.object(recovery.release, 'runtime_readback'))

    def test_started_waits_before_readback_complete_only_reads_back(self):
        order = []
        self.startup.side_effect = lambda *args: order.append('startup')
        self.canonical.side_effect = lambda *args: order.append('canonical')
        self.assertEqual(case.read_state(self.target), dict(runtime=self.state, live=self.live))
        self.assertEqual(order, ['startup', 'canonical'])
        script = self.remote.call_args[0][1]
        compile(script, '<offline readback>', 'exec')
        for value in (*case.BINDING.values(), case.PREPARED, case.STARTED, case.OLD_EPOCH, case.EPOCH):
            self.assertIn(value, script)
        self.owner.update(phase='complete', fingerprint='sha256:' + 'f' * 64)
        case.read_state(self.target)
        self.assertEqual(order, ['startup', 'canonical', 'canonical'])
        config = json.loads(recovery.TARGET_FILE.read_text())
        self.startup.assert_called_once_with(config, case.MERGE, case.OWNER)
        self.canonical.assert_called_with(config, case.MERGE)
        self.assertEqual(self.prestate.call_count, 4)
        self.prestate.assert_called_with(self.target, case.MERGE, require_incomplete=False)

    def test_startup_and_canonical_failures_stop(self):
        self.startup.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            case.read_state(self.target)
        self.canonical.assert_not_called()
        self.startup.side_effect = None
        self.canonical.side_effect = RuntimeError('readback failed')
        with self.assertRaisesRegex(RuntimeError, 'readback failed'):
            case.read_state(self.target)
        self.canonical.side_effect = None
        self.prestate.side_effect = [self.state, dict(self.state, main_pid=case.PID + 1)]
        with self.assertRaisesRegex(recovery.RecoveryError, 'runtime-changed'):
            case.read_state(self.target)

    def test_wrong_target_owner_window_invocation_or_file_manifest_blocks(self):
        for data in (vars(self.target), self.state, self.live, self.owner):
            for key in data:
                if key == 'owner':
                    continue
                replacement = {'REGISTRY_UPLOAD_RUNTIME_DIR': 'wrong'} if key == 'runtime_env' else 'wrong'
                with self.subTest(key=key), patch.dict(data, {key: replacement}), \
                        self.assertRaises(recovery.RecoveryError):
                    case.read_state(self.target)
        self.startup.assert_not_called()
        self.canonical.assert_not_called()

    def test_exact_timer_pairs_and_stable_owner(self):
        from packages.application import business_data_deploy_protection as deploy
        units = {f'{n}.timer': dict(is_enabled='enabled' if n < 12 else 'disabled',
                                   is_active='active' if n < 12 else 'inactive') for n in range(18)}
        with patch.object(deploy, '_binding', return_value={'baseline': {'units': units}}), \
                patch.object(deploy, 'load', return_value=self.owner) as load, \
                patch.object(case.subprocess, 'check_output', return_value=case.INVOCATION) as systemctl:
            self.assertEqual(len(case._window(None, self.live)['original_timers']), 18)
            with patch.dict(units['12.timer'], is_enabled='enabled'), \
                    self.assertRaisesRegex(RuntimeError, 'original-timers-or-owner'):
                case._window(None, self.live)
            load.return_value = dict(self.owner, operation_id='different')
            with self.assertRaisesRegex(RuntimeError, 'original-timers-or-owner'):
                case._window(None, self.live)
            systemctl.assert_called_once()


class AttemptProofTests(unittest.TestCase):
    def setUp(self):
        release = recovery.release
        self.gate = case.SOURCE['gate_run_id']
        repo = {'full_name': recovery.REPOSITORY}
        parent, head = case.SOURCE['base_sha'], case.SOURCE['head_sha']
        self.runner = dict(id=case.RUN, name=recovery.RELEASE_WORKFLOW, path=recovery.RELEASE_WORKFLOW_PATH,
                           event='workflow_run', run_attempt=1, head_sha=parent, status='completed', conclusion='failure',
                           head_branch='main', repository=repo, head_repository=repo)
        self.jobs = dict(total_count=3, jobs=[dict(id=job, run_id=case.RUN, run_attempt=1, head_sha=parent,
            status='completed', name=name, conclusion=result) for job, name, result in (
                (case.ROUTE, 'Route successful exact PR Gate plan', 'success'),
                (case.JOB, 'One-shot deployed release', 'failure'),
                (case.REPO_JOB, 'One-shot repository release', 'skipped'))])
        self.jobs['jobs'][1]['steps'] = [dict(conclusion='failure', name=(
            'Admit once, merge expected head once, deploy exact merge once, emit one receipt'))]
        self.route = f'/actions/jobs/{case.ROUTE}/logs'
        self.job = f'/actions/jobs/{case.JOB}/logs'
        archive = io.BytesIO()
        with ZipFile(archive, 'w') as z:
            z.writestr('release-receipt.json', json.dumps(case.SOURCE))
        self.logs = {
            self.route: f'GATE_RUN_ID: {self.gate} "deploy_required": true'.encode(),
            self.job: (f'GATE_RUN_ID: {self.gate} "phase": "before_complete" "phase": "after_complete" '
                       f'"reason": "deploy-startup-readback-failed" {case.OWNER} {case.MERGE}').encode(),
            '/actions/artifacts/123/zip': archive.getvalue(),
        }
        comments = Comments()
        recovery._publish_once(comments, case.PR, f'<!-- {release.RECEIPT_MARKER} operation={case.OWNER} -->', case.SOURCE)
        self.comment = comments.rows[0]
        run = f'/actions/runs/{case.RUN}'
        data = {
            run: self.runner, run + '/attempts/1/jobs?per_page=100': self.jobs,
            run + '/jobs?filter=latest&per_page=100': self.jobs,
            run + '/artifacts?per_page=100': dict(artifacts=[dict(id=123, name=f'release-receipt-{self.gate}')]),
            f'/pulls/{case.PR}': dict(merged=True, state='closed', base=dict(repo=repo, ref='main'),
                                     head=dict(repo=repo, sha=head), merge_commit_sha=case.MERGE),
            f'/git/commits/{case.MERGE}': dict(parents=[dict(sha=parent)]),
            f'/issues/{case.PR}/comments?per_page=100&page=1': comments.rows,
        }
        self.client = SimpleNamespace(repository=recovery.REPOSITORY, get=data.__getitem__,
                                      request=lambda method, path, raw: self.logs[path])
        gate_run = dict(name=release.WORKFLOW_NAME, path=release.WORKFLOW_PATH, event='pull_request', run_attempt=1,
                        head_sha=head, status='completed', conclusion='success')
        self.plan = dict(pull_request=case.PR, base_sha=parent, head_sha=head, release_kind='live_runtime',
                         plan_sha256=case.GATE_PLAN, changed_paths=list(case.CHANGED), commands=[['test']] * COMMAND_COUNT)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(release, 'collect_plan', return_value=(gate_run, self.plan)))
        self.stack.enter_context(patch.object(release, 'successful_jobs', return_value=True))
        self.stack.enter_context(patch.object(case, 'JOB_LOG', recovery.digest(self.logs[self.job])))
        self.stack.enter_context(patch.object(case, 'ROUTE_LOG', recovery.digest(self.logs[self.route])))

    def test_exact_release_evidence_and_trusted_receipt_comment(self):
        proof = case.evidence(self.client)
        self.assertEqual(proof['original_receipt'], case.SOURCE)
        self.assertEqual(proof['failure']['job_id'], case.JOB)
        self.assertEqual(proof['failure']['stage'], 'startup-readback-after-complete-install')
        for key in ('user', 'performed_via_github_app'):
            with self.subTest(key=key), patch.dict(self.comment, {key: {}}), \
                    self.assertRaisesRegex(recovery.RecoveryError, 'untrusted-release-marker'):
                case.evidence(self.client)

    def test_one_automatic_attempt_and_one_installer_only(self):
        for key, bad in [('run_attempt', 2), ('run_attempt', True), ('id', case.RUN + 1), ('event', 'workflow_dispatch'),
                         ('head_sha', case.MERGE), ('head_branch', 'other'), ('repository', {}), ('head_repository', {})]:
            with self.subTest(field=key), patch.dict(self.runner, {key: bad}), \
                    self.assertRaisesRegex(recovery.RecoveryError, 'release-identity'):
                case.evidence(self.client)
        for row in self.jobs['jobs']:
            for field, bad in [('id', 1), ('conclusion', 'cancelled'), ('run_attempt', True),
                               ('run_attempt', 2), ('head_sha', case.MERGE)]:
                with self.subTest(job=row['name'], field=field), patch.dict(row, {field: bad}), \
                        self.assertRaisesRegex(recovery.RecoveryError, 'attempt-jobs'):
                    case.evidence(self.client)
        for path in [self.route, self.job]:
            with patch.dict(self.logs, {path: self.logs[path] + b'drift'}), self.assertRaises(recovery.RecoveryError):
                case.evidence(self.client)

    def test_requires_before_after_and_then_startup_timeout(self):
        raw = self.logs[self.job]
        for bad in (raw + b'"phase": "after_complete"', raw.replace(b'before_complete', b'other'),
                    raw.replace(b'after_complete', b'other'), raw.replace(b'GATE_RUN_ID:', b'other'),
                    raw.replace(b'deploy-startup-readback-failed', b'deploy-readback-failed'),
                    raw.replace(b'after_complete', b'both').replace(b'before_complete', b'after_complete')
                    .replace(b'both', b'before_complete')):
            with patch.object(case, 'JOB_LOG', recovery.digest(bad)), patch.dict(self.logs, {self.job: bad}), \
                    self.assertRaisesRegex(recovery.RecoveryError, 'job-stages'):
                case.evidence(self.client)

    def test_all_files_and_commands_required(self):
        self.assertEqual(len(set(case.CHANGED)), FILE_COUNT)
        self.assertTrue(set(case.CHANGED).issubset(case.FILES))
        for key, value in [('commands', self.plan['commands'][:-1]), ('changed_paths', list(case.CHANGED[:-1])),
                           ('changed_paths', list(case.CHANGED) + ['apps/unexpected.py']), ('plan_sha256', '0' * 64)]:
            with self.subTest(key=key), patch.dict(self.plan, {key: value}), self.assertRaises(recovery.RecoveryError):
                case.evidence(self.client)


class ExactCompletionTests(unittest.TestCase):
    def test_contract_and_sources_bound_to_installed_merge(self):
        # Simulate the immutable git blobs, independently of the Gate checkout depth.
        hashes = {'packages/file%d.py' % n: recovery.digest(b'formula') for n in range(FORMULA_COUNT)}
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
        self.assertEqual(preview['stages'], ['startup-and-canonical-runtime-readback',
                                             'installed-files-formula-and-held-owner-readback',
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

    def test_retained_claim_stays_readback_only_when_intent_page_is_stale(self):
        preview = recovery.build_preview(self.client, case.RUN, None)
        self.finish.side_effect = TimeoutError
        token = preview['preview_fingerprint']
        self.assertEqual(recovery.apply_recovery(self.client, preview, token, None)['state'], 'ambiguous')
        rows = deepcopy(self.client.rows)
        self.assertEqual(len(rows), 2)
        requests = []
        original = self.client.get

        def stale_fourth_get(path):
            requests.append(path)
            return original(path)[:1] if len(requests) == 4 else original(path)

        with patch.object(self.client, 'get', side_effect=stale_fourth_get):
            result = recovery.existing_recovery_readback(self.client, case.RUN, token, None)
            self.assertEqual(result['reason'], 'existing-claim-readback-only')
        with patch.object(self.client, 'get', side_effect=[rows, [], [], []]), \
                self.assertRaisesRegex(recovery.RecoveryError, 'observed-claim-missing'):
            recovery.existing_recovery_readback(self.client, case.RUN, token, None)
        retained = recovery.build_preview(self.client, case.RUN, None)
        with patch.object(self.client, 'get', return_value=[]), \
                self.assertRaisesRegex(recovery.RecoveryError, 'observed-claim-missing'):
            recovery.apply_recovery(self.client, retained, token, None)
        self.assertEqual(self.client.rows, rows)
        self.finish.assert_called_once()

    def test_preexisting_identical_marker_cannot_grant_a_new_finish(self):
        preview = recovery.build_preview(self.client, case.RUN, None)
        self.finish.side_effect = TimeoutError
        token = preview['preview_fingerprint']
        recovery.apply_recovery(self.client, preview, token, None)
        rows = deepcopy(self.client.rows)
        # The first three stale reads hide both markers. Each internal
        # pre-publication check must reject an identical marker once visible.
        with patch.object(self.client, 'get', side_effect=[[], [], [], rows]), \
                self.assertRaisesRegex(recovery.RecoveryError, 'marker-already-present'):
            recovery.apply_recovery(self.client, preview, token, None)
        self.client.rows.clear()
        with patch.object(self.client, 'get', side_effect=[[], [], [], [], rows[:1], rows]), \
                self.assertRaisesRegex(recovery.RecoveryError, 'marker-already-present'):
            recovery.apply_recovery(self.client, preview, token, None)
        self.finish.assert_called_once()

    def test_lost_response_publishing_claim_or_intent_never_allows_submit(self):
        preview = recovery.build_preview(self.client, case.RUN, None)
        token = preview['preview_fingerprint']
        original = self.client.post
        for lost in (1, 2):
            self.client.rows.clear()

            def post_then_timeout(path, payload):
                original(path, payload)
                if len(self.client.rows) == lost:
                    raise TimeoutError

            with self.subTest(marker=lost), patch.object(self.client, 'post', side_effect=post_then_timeout), \
                    self.assertRaisesRegex(recovery.RecoveryError, 'comment-ambiguous'):
                recovery.apply_recovery(self.client, preview, token, None)
            self.assertEqual(recovery.existing_recovery_readback(self.client, case.RUN, token, None)['state'], 'ambiguous')
            self.assertEqual(len(self.client.rows), lost)
        self.finish.assert_not_called()

    def test_source_or_prestate_drift_stops_before_finish(self):
        preview = recovery.build_preview(self.client, case.RUN, None)
        self.state['live']['cleaner']['worker'] = 'changed'
        with self.assertRaisesRegex(recovery.RecoveryError, 'preview-fingerprint'):
            recovery.apply_recovery(self.client, preview, preview['preview_fingerprint'], None)
        self.assertEqual(self.client.rows, [])
        self.finish.assert_not_called()


if __name__ == '__main__':
    unittest.main()
