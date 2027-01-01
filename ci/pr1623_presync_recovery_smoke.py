"""Offline proof of exact pre-sync admission and single canonical continuation."""
from __future__ import annotations

from contextlib import ExitStack, redirect_stdout
from copy import deepcopy
import io
import json
import runpy
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ci import pr1623_presync_recovery as c
from ci import post_merge_release_recovery as r
from ci.post_merge_release_recovery_smoke import CommentsClient
from packages.application import business_data_deploy_protection as deploy
from packages.application import business_data_held_formula as formula


def failure_log(release_run_id=c.RUN):
    case=c._profile(release_run_id);profile=case['PROFILE']
    command = 'python3 ci/github_release_runner.py run --workflow-run-id "$GATE_RUN_ID" --output "$RUNNER_TEMP/release-receipt.json"'
    return ('##[group]Run ' + command + '\n' + command + '\nshell: /usr/bin/bash -e {0}\nenv:\n'
        f'  GATE_RUN_ID: {profile["gate_run_id"]}\n##[endgroup]\n'
        f'line {case.get("ADAPTER_LINE", 1208)}, in deploy_current_checkout\n'
        'run_stage("root-storage-preflight", root_storage_commands["preflight"],\n'
        'allow_transport_reconciliation=False)\n'
        + json.dumps(dict(stage='root-storage-preflight',ok=False,alerts=[dict(available_bytes=case['AVAILABLE'],
            required_reserve_bytes=case['RESERVE'],code='storage_reserve_breach',role=case['ROLE'])])) + '\n'
        + json.dumps(dict(phase='prepared', fingerprint=case['OWNER'], baseline=case['BASELINE'], operation=profile['operation_id']))
        + "\nsubprocess.CalledProcessError: Command ['ssh'] returned non-zero exit status 3.\n").encode()


class RecoveryTests(unittest.TestCase):
    def test_exact_failure_and_native_stage_order(self):
        log = failure_log()
        self.assertEqual(c.prove_failure(log, c.PROFILE['gate_run_id'], 'job')['exit_status'], 3)
        # Candidate Gate checkouts are shallow. Exercise the actual checked-out
        # adapter's ordering with a bounded historical Git fixture; the recovery
        # workflow itself fetches full history and proves the real fixed refs.
        adapter = (ROOT / c.CODE_PATHS[0]).read_text()
        def historical_git(args):
            if args[0] == 'diff':
                self.assertEqual(args[2:4], [c.PREVIOUS, c.PROFILE['merge_sha']])
                return SimpleNamespace(stdout='')
            self.assertEqual(args, ['show', c.PROFILE['merge_sha'] + ':' + c.CODE_PATHS[0]])
            return SimpleNamespace(stdout=adapter)
        def historical_blob(args, **kwargs):
            self.assertEqual(args[:2], ['git', 'show'])
            ref, path = args[2].split(':', 1)
            self.assertEqual(ref, c.PREVIOUS); self.assertIn(path, c.CODE_PATHS)
            return SimpleNamespace(stdout=(ROOT / path).read_bytes())
        with patch.object(r, '_git', side_effect=historical_git), patch.object(subprocess, 'run', side_effect=historical_blob):
            self.assertEqual(set(c.source_proof()), set(c.CODE_PATHS))
        with patch.object(r, '_git', return_value=SimpleNamespace(stdout='changed guard')):
            with self.assertRaises(r.RecoveryError): c.source_proof()
        adapter = adapter.replace('run_stage("sync", rsync_plan)', 'run_stage("sync", changed_plan)')
        with patch.object(r, '_git', side_effect=historical_git):
            with self.assertRaises(ValueError): c.source_proof()
        self.assertEqual(r._prove_failed_stage(log, c.PROFILE['gate_run_id'], 'job', release_run_id=c.RUN)['stage'],
                         'root-storage-preflight-before-owner-start')
        for before, after in [(b'1208', b'1268'), (b'exit status 3', b'exit status 255'),
                (c.OWNER.encode(), b'wrong'), (b'26843545600', b'1'), (b'prepared', b'mutation_started'),
                (str(c.PROFILE['gate_run_id']).encode(), b'77')]:
            with self.subTest(after=after), self.assertRaises(r.RecoveryError):
                c.prove_failure(log.replace(before, after), c.PROFILE['gate_run_id'], 'job')
        with self.assertRaises(r.RecoveryError):
            c.prove_failure(log + b"subprocess.CalledProcessError: returned non-zero exit status 3.", c.PROFILE['gate_run_id'], 'job')

    def test_owner_proof_executes_only_reads_and_preserves_formula_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'guard'; path.write_bytes(b'exact')
            owner = dict(operation_id=c.PROFILE['operation_id'], phase='prepared', expected_sha='', fingerprint=c.OWNER)
            state = dict(window_id=c.WINDOW, baseline_fingerprint=c.BASELINE)
            current = dict(quiet=True, admission={'idle': True})
            expected = dict(app_dir=directory, runtime_dir=directory, env_file='env', operation=c.PROFILE['operation_id'],
                phases=['prepared'], expected_sha='', window=c.WINDOW, baseline=c.BASELINE,
                owner_fingerprint=c.OWNER, code_hashes={'guard': r.digest(b'exact')})
            def execute():
                output = io.StringIO()
                with redirect_stdout(output): exec(c.owner_script(expected), {})
                return json.loads(output.getvalue())
            with patch.object(deploy, 'load', return_value=owner), patch.object(deploy, '_binding', return_value=state), \
                 patch.object(deploy, '_clients', return_value=(None, lambda: current, lambda: {})), \
                 patch.object(formula, 'unchanged') as unchanged, patch.object(subprocess, 'run', side_effect=AssertionError('unexpected command')):
                self.assertTrue(execute()['quiet']); unchanged.assert_called_once()
                for obj, key, value in [(owner, 'operation_id', 'other'), (owner, 'phase', 'mutation_started'),
                        (owner, 'expected_sha', c.PROFILE['merge_sha']), (owner, 'fingerprint', 'drift'),
                        (state, 'window_id', 'other'), (state, 'baseline_fingerprint', 'drift'),
                        (current, 'quiet', False), (current['admission'], 'idle', False)]:
                    old = obj[key]; obj[key] = value
                    with self.subTest(key=key), self.assertRaises(SystemExit): execute()
                    obj[key] = old
                unchanged.side_effect = RuntimeError('native formula proof refused')
                with self.assertRaises(RuntimeError): execute()
                unchanged.side_effect = None
                path.write_bytes(b'changed')
                with self.assertRaises(SystemExit): execute()

    def fixture(self, stack, *, release_run_id=c.RUN):
        case=c._profile(release_run_id);profile=case['PROFILE']
        self.client = CommentsClient()
        original = {**profile, 'schema': r.release.RECEIPT_SCHEMA, 'state': 'blocked'}
        self.proof = dict(original_receipt=original, failure={'stage': 'exact'})
        self.runner = dict(trusted_main_sha='f' * 40, target_merge_sha=profile['merge_sha'])
        self.prestate = dict(metadata={'commit': case['PREVIOUS'], 'deployment_complete': True},
            metadata_sha256='old', main_pid=123, finance_pilot={'write_mode': 'readonly'})
        self.final = {**self.prestate, 'metadata': {'commit': profile['merge_sha'], 'deployment_complete': True}}
        self.target = SimpleNamespace(target_id='wb_core_eu_hosted_runtime_active')
        def mock(obj, name, **kwargs): return stack.enter_context(patch.object(obj, name, **kwargs))
        mock(c, 'evidence', return_value=self.proof)
        mock(c, 'source_proof', return_value={'code': 'exact'})
        self.owner = mock(c, 'collect_owner', return_value={'owner': 'exact'})
        self.storage = mock(c, 'storage_preflight', return_value={'ok': True})
        self.main = mock(r, 'prove_repo_only_descendant', return_value=self.runner)
        self.readback = mock(r, 'collect_prestate', side_effect=lambda t, sha, **kw: deepcopy(self.prestate if sha == case['PREVIOUS'] else self.final))
        self.finish = mock(r, '_finish_deploy_protection', return_value={})
        self.deploy = mock(c, 'canonical_deploy')
        return c.build_preview(self.client, self.target, release_run_id=release_run_id)

    def test_one_deploy_exact_completion_and_repeat_readback(self):
        with ExitStack() as stack:
            preview = self.fixture(stack)
            result = c.run(self.client, self.target, 'apply', preview['preview_fingerprint'])
            self.assertEqual(result['state'], 'complete')
            self.deploy.assert_called_once(); self.finish.assert_called_once()
            self.assertEqual(c.run(self.client, self.target, 'apply', preview['preview_fingerprint'])['state'], 'complete')
            self.deploy.assert_called_once(); self.assertEqual(self.finish.call_count, 2)

    def test_stale_preview_and_failed_capacity_never_claim(self):
        with ExitStack() as stack:
            preview = self.fixture(stack)
            self.prestate['main_pid'] = 124
            with self.assertRaises(r.RecoveryError): c.run(self.client, self.target, 'apply', preview['preview_fingerprint'])
            self.assertFalse(self.client.values); self.deploy.assert_not_called()
            self.storage.side_effect = r.RecoveryError('root reserve')
            with self.assertRaises(r.RecoveryError): c.build_preview(self.client, self.target)
            self.assertFalse(self.client.values)

    def test_claim_survives_deploy_failure_no_replay_or_finish(self):
        with ExitStack() as stack:
            preview = self.fixture(stack)
            self.deploy.side_effect = subprocess.CalledProcessError(255, ['canonical'])
            result = c.run(self.client, self.target, 'apply', preview['preview_fingerprint'])
            self.assertEqual(result['state'], 'ambiguous')
            self.readback.side_effect = r.RecoveryError('metadata incomplete')
            for _ in range(2):
                self.assertEqual(c.run(self.client, self.target, 'apply', preview['preview_fingerprint'])['state'], 'ambiguous')
            self.deploy.assert_called_once(); self.finish.assert_not_called()

    def test_terminal_gap_only_finishes_and_receipts_without_deploy_replay(self):
        for gap in ('before-finish', 'before-receipt'):
            with self.subTest(gap=gap), ExitStack() as stack:
                preview = self.fixture(stack)
                if gap == 'before-finish':
                    self.finish.side_effect = RuntimeError('lost before finish')
                else:
                    publish = r._publish_once
                    def lose_receipt(client, pr, marker, payload):
                        if payload['state'] == 'complete': raise RuntimeError('lost before receipt')
                        return publish(client, pr, marker, payload)
                    lost = stack.enter_context(patch.object(r, '_publish_once', side_effect=lose_receipt))
                self.assertEqual(c.run(self.client, self.target, 'apply', preview['preview_fingerprint'])['state'], 'ambiguous')
                self.finish.side_effect = None
                if gap == 'before-receipt': lost.side_effect = publish
                before_finish = self.finish.call_count
                # A preview with an existing claim never finishes the owner.
                self.assertEqual(c.run(self.client, self.target, 'preview', '')['state'], 'reviewable')
                self.assertEqual(self.finish.call_count, before_finish)
                self.assertEqual(c.run(self.client, self.target, 'apply', preview['preview_fingerprint'])['state'], 'complete')
                self.deploy.assert_called_once()

    def test_completed_markers_with_changed_finance_cannot_finish(self):
        with ExitStack() as stack:
            preview = self.fixture(stack)
            self.finish.side_effect = RuntimeError('gap')
            self.assertEqual(c.run(self.client, self.target, 'apply', preview['preview_fingerprint'])['state'], 'ambiguous')
            self.finish.reset_mock(); self.finish.side_effect = None
            self.final['finance_pilot'] = {'write_mode': 'changed'}
            self.assertEqual(c.run(self.client, self.target, 'apply', preview['preview_fingerprint'])['state'], 'ambiguous')
            self.finish.assert_not_called(); self.deploy.assert_called_once()

    def test_drift_after_claim_refuses_deploy_and_final_main_refuses_finish(self):
        with ExitStack() as stack:
            preview = self.fixture(stack)
            real_publish = r._publish_once
            def publish(*args):
                real_publish(*args); self.prestate['main_pid'] = 124
            stack.enter_context(patch.object(r, '_publish_once', side_effect=publish))
            self.assertEqual(c.run(self.client, self.target, 'apply', preview['preview_fingerprint'])['state'], 'ambiguous')
            self.deploy.assert_not_called(); self.finish.assert_not_called()
        with ExitStack() as stack:
            preview = self.fixture(stack)
            def drift(**kwargs): self.main.return_value = {**self.runner, 'trusted_main_sha': 'e' * 40}
            self.deploy.side_effect = drift
            self.assertEqual(c.run(self.client, self.target, 'apply', preview['preview_fingerprint'])['state'], 'ambiguous')
            self.deploy.assert_called_once(); self.finish.assert_not_called()

    def test_canonical_adapter_exact_checkout_identity_and_cleanup(self):
        calls = []
        def local_git(args):
            if args[0] == 'clone': (Path(args[-1]) / '.git').mkdir(parents=True)
            return SimpleNamespace(stdout=c.PROFILE['merge_sha'])
        with patch.object(r, '_git', side_effect=local_git) as git, patch.object(subprocess, 'run', side_effect=lambda args, **kw: calls.append((args, kw))):
            c.canonical_deploy()
        self.assertEqual(git.call_args_list[0].args[0][:3], ['clone', '--shared', '--no-checkout'])
        self.assertEqual(git.call_args_list[1].args[0][-3:], ['checkout', '--detach', c.PROFILE['merge_sha']])
        self.assertEqual(len(calls), 1)
        args, kwargs = calls[0]
        self.assertEqual(args[1:], ['apps/registry_upload_http_entrypoint_hosted_runtime.py', 'deploy'])
        for key, value in [('WB_CORE_RELEASE_PR', '1623'), ('WB_CORE_RELEASE_HEAD', c.PROFILE['head_sha']),
                ('WB_CORE_RELEASE_OPERATION_ID', c.PROFILE['operation_id']), ('WB_CORE_RELEASE_DEFER_DEPLOY_OWNER_FINISH', 'true')]:
            self.assertEqual(kwargs['env'][key], value)
        self.assertNotEqual(kwargs['cwd'], r.ROOT)
        self.assertEqual(kwargs['env']['WB_CORE_HOSTED_RUNTIME_TARGET_FILE'], str(kwargs['cwd'] / c.TARGET_RELATIVE))
        self.assertTrue(Path(kwargs['env']['WB_CORE_HOSTED_RUNTIME_TARGET_FILE']).is_absolute())
        self.assertFalse(kwargs['cwd'].exists())

    def test_new_lane_is_repo_only_and_registered(self):
        from ci.select_checks import build_plan_from_paths
        paths = ['ci/pr1623_presync_recovery.py', 'ci/pr1623_presync_recovery_smoke.py',
            'ci/post_merge_release_recovery.py', 'ci/checks.json', 'docs/runbooks/release_recovery.md']
        plan = build_plan_from_paths(pull_request=1, base=c.PROFILE['merge_sha'], head='f' * 40,
            paths=paths, file_exists=lambda sha, p: (ROOT / p).exists())
        self.assertEqual(plan['release_kind'], 'repo_only')
        self.assertIn(['python3', 'ci/pr1623_presync_recovery_smoke.py'], plan['commands'])

    def test_real_local_clone_uses_old_exact_head_and_never_copies_git_file(self):
        real_run = subprocess.run
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            def git(*args):
                return real_run(['git', *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
            git('init', '-q'); git('config', 'user.email', 'fixture@example.invalid'); git('config', 'user.name', 'Fixture')
            (repo / 'payload').write_text('original')
            target_file = repo / c.TARGET_RELATIVE
            target_file.parent.mkdir(parents=True)
            target_file.write_text('{"target":"original-exact"}')
            git('add', '.'); git('commit', '-qm', 'original'); exact = git('rev-parse', 'HEAD')
            (repo / 'payload').write_text('later repo-only runner')
            target_file.write_text('{"target":"later"}')
            git('commit', '-qam', 'runner')
            calls = []
            def run(args, **kwargs):
                if args[0] == 'git': return real_run(args, **kwargs)
                checkout = kwargs['cwd']
                self.assertTrue((checkout / '.git').is_dir())
                self.assertEqual((checkout / 'payload').read_text(), 'original')
                selected_target = Path(kwargs['env']['WB_CORE_HOSTED_RUNTIME_TARGET_FILE'])
                self.assertEqual(selected_target, checkout / c.TARGET_RELATIVE)
                self.assertEqual(json.loads(selected_target.read_text()), {'target': 'original-exact'})
                self.assertEqual(real_run(['git', 'rev-parse', 'HEAD'], cwd=checkout,
                    capture_output=True, check=True, text=True).stdout.strip(), exact)
                calls.append(checkout)
                raise subprocess.CalledProcessError(1, args)
            with patch.object(r, 'ROOT', repo), patch.dict(c.PROFILE, merge_sha=exact), patch.object(subprocess, 'run', side_effect=run):
                with self.assertRaises(subprocess.CalledProcessError): c.canonical_deploy()
            self.assertEqual(len(calls), 1); self.assertFalse(calls[0].exists())
            self.assertEqual((repo / 'payload').read_text(), 'later repo-only runner')


class Pr1626StorageRefusalTests(unittest.TestCase):
    RUN=45514713724
    PR=1626
    def fixture(self,stack):
        return RecoveryTests.fixture(self,stack,release_run_id=self.RUN)

    def test_exact_failure_cannot_admit_other_run_role_or_owner(self):
        case=c._profile(self.RUN);profile=case['PROFILE'];raw=failure_log(self.RUN)
        self.assertEqual(c.prove_failure(raw,profile['gate_run_id'],'job',release_run_id=self.RUN)['exit_status'],3)
        self.assertEqual(r._prove_failed_stage(raw,profile['gate_run_id'],'job',release_run_id=self.RUN)['stage'],
            'root-storage-preflight-before-owner-start')
        for before,after in [(json.dumps(case['ROLE']).encode(), b'"unexpected-role"'),(str(case['RESERVE']).encode(),b'1'),
                (str(case['AVAILABLE']).encode(),b'2'),
                (case['OWNER'].encode(),c.OWNER.encode()),(case['BASELINE'].encode(),c.BASELINE.encode()),
                (b'prepared',b'mutation_started'),(b'exit status 3',b'exit status 255'),
                (b'allow_transport_reconciliation=False',b'allow_transport_reconciliation=True'),
                (str(profile['gate_run_id']).encode(),str(c.PROFILE['gate_run_id']).encode())]:
            with self.subTest(after=after),self.assertRaises(r.RecoveryError):
                c.prove_failure(raw.replace(before,after),profile['gate_run_id'],'job',release_run_id=self.RUN)
        for raw,gate,run in [(raw,profile['gate_run_id'],c.RUN),
                (failure_log(),c.PROFILE['gate_run_id'],self.RUN),(raw,profile['gate_run_id'],1)]:
            with self.subTest(run=run),self.assertRaises(r.RecoveryError):c.prove_failure(raw,gate,'job',release_run_id=run)

    def test_one_canonical_deploy_uses_original_identity_and_correct_issue(self):
        with ExitStack() as stack:
            preview=self.fixture(stack)
            self.assertEqual(preview['release_run_id'],self.RUN)
            self.assertEqual(preview['recovery_case'],f'pr{self.PR}-proven-unentered-presync')
            with patch.object(r,'_publish_once',wraps=r._publish_once) as publish:
                result=c.run(self.client,self.target,'apply',preview['preview_fingerprint'],release_run_id=self.RUN)
                self.assertEqual(result['state'],'complete')
                self.assertEqual([call.args[1] for call in publish.call_args_list],[self.PR,self.PR])
            self.deploy.assert_called_once_with(release_run_id=self.RUN)
            self.finish.assert_called_once_with(self.target,self.proof['original_receipt'])
            self.assertEqual(c.run(self.client,self.target,'apply',preview['preview_fingerprint'],release_run_id=self.RUN)['state'],'complete')
            self.deploy.assert_called_once()

    def test_uncertain_existing_claim_has_no_deploy_replay(self):
        with ExitStack() as stack:
            preview=self.fixture(stack);self.deploy.side_effect=subprocess.CalledProcessError(255,['canonical'])
            self.assertEqual(c.run(self.client,self.target,'apply',preview['preview_fingerprint'],release_run_id=self.RUN)['state'],'ambiguous')
            self.readback.side_effect=r.RecoveryError('incomplete runtime')
            self.assertEqual(c.run(self.client,self.target,'apply',preview['preview_fingerprint'],release_run_id=self.RUN)['state'],'ambiguous')
            self.deploy.assert_called_once_with(release_run_id=self.RUN);self.finish.assert_not_called()

    def test_stale_prestate_and_storage_refusal_cannot_claim(self):
        with ExitStack() as stack:
            preview=self.fixture(stack);self.prestate['main_pid']=124
            with self.assertRaises(r.RecoveryError):c.run(self.client,self.target,'apply',preview['preview_fingerprint'],release_run_id=self.RUN)
            self.assertFalse(self.client.values);self.deploy.assert_not_called()
            self.storage.side_effect=r.RecoveryError('backup reserve still breached')
            with self.assertRaises(r.RecoveryError):c.build_preview(self.client,self.target,release_run_id=self.RUN)
            self.assertFalse(self.client.values)

    def test_canonical_checkout_and_environment_bind_original_merge(self):
        case=c._profile(self.RUN);profile=case['PROFILE'];calls=[]
        def git(args):
            if args[0]=='clone':(Path(args[-1])/'.git').mkdir(parents=True)
            return SimpleNamespace(stdout=profile['merge_sha'])
        with patch.object(r,'_git',side_effect=git),patch.object(subprocess,'run',side_effect=lambda args,**kw:calls.append((args,kw))):
            c.canonical_deploy(release_run_id=self.RUN)
        self.assertEqual(len(calls),1);args,kwargs=calls[0]
        self.assertEqual(args[1:],['apps/registry_upload_http_entrypoint_hosted_runtime.py','deploy'])
        self.assertEqual(kwargs['env']['WB_CORE_RELEASE_PR'],str(self.PR))
        self.assertEqual(kwargs['env']['WB_CORE_RELEASE_OPERATION_ID'],profile['operation_id'])
        self.assertEqual(kwargs['env']['WB_CORE_RELEASE_HEAD'],profile['head_sha'])
        self.assertEqual(kwargs['env']['WB_CORE_RELEASE_DEFER_DEPLOY_OWNER_FINISH'],'true')
        self.assertEqual(kwargs['env']['WB_CORE_HOSTED_RUNTIME_TARGET_FILE'],str(kwargs['cwd']/c.TARGET_RELATIVE))
        self.assertTrue(Path(kwargs['env']['WB_CORE_HOSTED_RUNTIME_TARGET_FILE']).is_absolute())



class Pr1635StorageRefusalTests(Pr1626StorageRefusalTests):
    RUN = 45797154129
    PR = 1635

    def test_backup_refusals_are_not_interchangeable(self):
        previous_run = Pr1626StorageRefusalTests.RUN
        for source, target in ((self.RUN, previous_run), (previous_run, self.RUN)):
            gate = c._profile(target)['PROFILE']['gate_run_id']
            with self.subTest(source=source, target=target), self.assertRaises(r.RecoveryError):
                r._prove_failed_stage(failure_log(source), gate, 'job', release_run_id=target)


class Pr1665StorageRefusalTests(Pr1635StorageRefusalTests):
    RUN = 46873618315
    PR = 1665

    def test_immutable_backup_refusal_before_sync(self):
        case = c._profile(self.RUN)
        self.assertEqual(case['ROLE'], 'backup')
        self.assertNotIn('SOURCE_CHANGES', case)
        with self.assertRaises(r.RecoveryError):
            c.prove_failure(failure_log(self.RUN).replace(b'line 1209', b'line 1208'),
                            case['PROFILE']['gate_run_id'], 'job', release_run_id=self.RUN)


class Pr1811StorageRefusalTests(Pr1635StorageRefusalTests):
    RUN = 53211290872
    PR = 1811

    def fixture(self, stack):
        preview = super().fixture(stack)
        def trusted_comments(path):
            return [dict(body=body, user={'id': 41898282, 'login': 'github-actions[bot]'},
                         performed_via_github_app={'slug': 'github-actions'}) for body in self.client.values]
        self.client.get = trusted_comments
        return preview

    def test_untrusted_release_markers_refused(self):
        for marker in (r._claim_marker('op'), r._receipt_marker('op')):
            with self.assertRaisesRegex(r.RecoveryError, 'pr1811-untrusted-release-marker'):
                r._matching_comments(CommentsClient([marker + '\n```json\n{}\n```']), self.PR, marker)

    def test_late_identical_or_uncertain_claim_never_authorizes_deploy(self):
        for race in (True, False):
            with ExitStack() as stack:
                preview = self.fixture(stack)
                original = r._publish_once
                def publish(client, pr, marker, payload, **kwargs):
                    if race:
                        original(client, pr, marker, payload)
                    else:
                        client.ambiguous_post = True
                    original(client, pr, marker, payload, **kwargs)
                with patch.object(r, '_publish_once', side_effect=publish), \
                        self.assertRaisesRegex(r.RecoveryError, 'already-present|comment-ambiguous'):
                    c.run(self.client, self.target, 'apply', preview['preview_fingerprint'], release_run_id=self.RUN)
                self.deploy.assert_not_called()
                self.finish.assert_not_called()

    def test_exact_refusal_on_backup_before_owner_start(self):
        case = c._profile(self.RUN)
        self.assertEqual(case['ROLE'], 'backup')
        self.assertNotIn('SOURCE_CHANGES', case)
        with self.assertRaises(r.RecoveryError):
            c.prove_failure(failure_log(self.RUN).replace(b'line 1230', b'line 1209'),
                            case['PROFILE']['gate_run_id'], 'job', release_run_id=self.RUN)

    def test_canonical_checkout_and_environment_bind_original_merge(self):
        profile = c._profile(self.RUN)['PROFILE']
        def git(args):
            if args[0] == 'clone':
                checkout = Path(args[-1])
                (checkout / '.git').mkdir(parents=True)
                target = checkout / c.TARGET_RELATIVE
                target.parent.mkdir(parents=True)
                target.write_text('{"target_id":"exact"}')
            return SimpleNamespace(stdout=profile['merge_sha'])
        for fail in (False, True):
            calls = []
            def wait(*args):
                calls.append(('wait', args))
                if fail:
                    raise TimeoutError()
            with patch.object(r, '_git', side_effect=git), \
                    patch.object(subprocess, 'run', side_effect=lambda *a, **kw: calls.append(('deploy', a, kw))), \
                    patch('ci.runtime_readiness.wait_for_startup', side_effect=wait), \
                    patch.object(r.release, 'runtime_readback', side_effect=lambda *a: calls.append(('read', a))):
                if fail:
                    with self.assertRaises(TimeoutError):
                        c.canonical_deploy(release_run_id=self.RUN)
                else:
                    c.canonical_deploy(release_run_id=self.RUN)
            self.assertEqual([v[0] for v in calls], ['deploy', 'wait'] + ([] if fail else ['read']))
            _, args, kw = calls[0]
            self.assertEqual(args[0][1:], ['apps/registry_upload_http_entrypoint_hosted_runtime.py', 'deploy'])
            self.assertEqual(kw['env']['WB_CORE_RELEASE_OPERATION_ID'], profile['operation_id'])
            self.assertEqual(kw['env']['WB_CORE_RELEASE_PR'], '1811')
            self.assertEqual(kw['env']['WB_CORE_RELEASE_HEAD'], profile['head_sha'])
            self.assertEqual(kw['env']['WB_CORE_RELEASE_DEFER_DEPLOY_OWNER_FINISH'], 'true')
            self.assertEqual(kw['env']['WB_CORE_HOSTED_RUNTIME_TARGET_FILE'], str(kw['cwd'] / c.TARGET_RELATIVE))
            expected = ({'target_id': 'exact'}, profile['merge_sha'])
            self.assertEqual(calls[1][1], (*expected, profile['operation_id']))
            if not fail:
                self.assertEqual(calls[2][1], expected)


class Pr1679StorageRefusalTests(Pr1665StorageRefusalTests):
    RUN = 47289240476
    PR = 1679


class Pr1672StorageRefusalTests(Pr1665StorageRefusalTests):
    RUN = 47056466695
    PR = 1672


class Pr1656StorageRefusalTests(Pr1626StorageRefusalTests):
    RUN = 46611740739
    PR = 1656

    def test_root_failure_at_exact_stage_only(self):
        case = c._profile(self.RUN)
        self.assertEqual(case['ROLE'], 'root')
        self.assertNotIn('SOURCE_CHANGES', case)
        gate = case['PROFILE']['gate_run_id']
        raw = failure_log(self.RUN)
        for before, after in [(b'line 1209', b'line 1208'), (b'"root"', b'"backup"')]:
            with self.subTest(after=after), self.assertRaises(r.RecoveryError):
                c.prove_failure(raw.replace(before, after), gate, 'job', release_run_id=self.RUN)


class Pr1648StorageRefusalTests(Pr1626StorageRefusalTests):
    RUN = 46407514675
    PR = 1648

    def test_profile_is_closed_to_old_cases_and_exact_adapter_line(self):
        case = c._profile(self.RUN)
        gate = case['PROFILE']['gate_run_id']
        raw = failure_log(self.RUN)
        for prior in (c.RUN, Pr1626StorageRefusalTests.RUN, Pr1635StorageRefusalTests.RUN):
            with self.subTest(prior=prior), self.assertRaises(r.RecoveryError):
                r._prove_failed_stage(failure_log(prior), gate, 'job', release_run_id=self.RUN)
        with self.assertRaises(r.RecoveryError):
            c.prove_failure(raw.replace(b'line 1209', b'line 1208'), gate, 'job', release_run_id=self.RUN)

    def test_exact_source_transition_and_final_owner_hashes(self):
        case = c._profile(self.RUN)
        path, transition = next(iter(case['SOURCE_CHANGES'].items()))
        adapter = (ROOT / c.CODE_PATHS[0]).read_text()
        def git(args):
            return SimpleNamespace(stdout=path + '\n' if args[0] == 'diff' else adapter)
        blobs = {'previous': b'reviewed previous', 'merge': b'reviewed merge'}
        fixture_case = deepcopy(case)
        fixture_case['SOURCE_CHANGES'][path] = {name: r.digest(blob) for name, blob in blobs.items()}
        def show(args, **kwargs):
            revision, file = args[2].split(':', 1)
            return SimpleNamespace(stdout=blobs['merge' if revision == case['PROFILE']['merge_sha'] else 'previous']
                                   if file == path else b'unchanged')
        with patch.dict(c.PRESYNC_PROFILES, {self.RUN: fixture_case}), patch.object(r, '_git', side_effect=git), \
             patch.object(subprocess, 'run', side_effect=show):
            old_hashes = c.source_proof(release_run_id=self.RUN)
            self.assertEqual(old_hashes[path], fixture_case['SOURCE_CHANGES'][path]['previous'])
            for name in ('previous', 'merge'):
                previous = blobs[name]
                blobs[name] = b'unreviewed source'
                with self.subTest(source=name), self.assertRaises(r.RecoveryError):
                    c.source_proof(release_run_id=self.RUN)
                blobs[name] = previous
        with patch.object(r, '_git', return_value=SimpleNamespace(stdout=path + '\napps/root_storage_policy.py\n')):
            with self.assertRaises(r.RecoveryError): c.source_proof(release_run_id=self.RUN)
        forbidden_case = deepcopy(case)
        forbidden = r.RUNTIME_GUARD_PATHS[0]
        forbidden_case['SOURCE_CHANGES'] = {forbidden: transition}
        with patch.dict(c.PRESYNC_PROFILES, {self.RUN: forbidden_case}), \
             patch.object(r, '_git', return_value=SimpleNamespace(stdout=forbidden + '\n')):
            with self.assertRaises(r.RecoveryError): c.source_proof(release_run_id=self.RUN)
        target = SimpleNamespace(target_dir='/app', runtime_env={'REGISTRY_UPLOAD_RUNTIME_DIR': '/state'}, environment_file='/env')
        with patch.object(c, 'owner_script', side_effect=lambda value: value), patch.object(r, '_run_remote_json', side_effect=lambda target, value: value):
            for complete, finishing in ((False, False), (True, False), (False, True)):
                owner = c.collect_owner(target, {path: transition['previous']}, complete=complete,
                                        finishing=finishing, release_run_id=self.RUN)
                self.assertEqual(owner['code_hashes'][path], transition['merge' if complete or finishing else 'previous'])


class NestedCleanerTests(unittest.TestCase):
    RUN = 45800208191

    def test_exact_job_and_parent_artifact(self):
        import zipfile
        n = r.nested_cleaner_evidence(self.RUN)

        source = {**n.profile['PROFILE'], 'state': 'blocked'}
        operation = r.recovery_operation_id(n.original_run, source)
        finance = {'write_mode': 'example'}
        claim = dict(state='claimed', operation_id=operation, source=source,
                     preview_fingerprint=n.preview, finance_acceptance=finance)
        marker = r._claim_marker(operation)
        body = marker + '\n```json\n' + json.dumps(claim) + '\n```'
        comment = dict(id=n.claim_comment, user=dict(login='github-actions[bot]', id=41898282),
                       performed_via_github_app=dict(slug='github-actions'), body=body)
        run = dict(id=n.run, name='Post-merge Release Recovery', path='.github/workflows/release-recovery.yml',
                   event='workflow_dispatch', run_attempt=1, head_sha=n.runner, head_branch='main',
                   status='completed', conclusion='failure', repository={'full_name': r.REPOSITORY},
                   head_repository={'full_name': r.REPOSITORY})
        receipt = dict(schema=r.RECOVERY_SCHEMA, state='ambiguous', operation_id=operation, source=source,
                       preview_fingerprint=n.preview, reason='CalledProcessError',
                       recovery='readback-only; never repeat canonical deploy')
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as archive:
            archive.writestr('recovery-receipt.json', json.dumps(receipt))
        raw_archive = buf.getvalue()
        artifact = dict(id=n.artifact, workflow_run={'id': n.run}, name=f'release-recovery-{n.original_run}-{n.run}',
                        expired=False, digest='sha256:' + r.digest(raw_archive))
        failed = dict(id=n.job, name='Proven post-merge deploy-tail recovery', status='completed', conclusion='failure',
                      steps=[dict(name='Validate evidence and preview or continue only the proven tail', conclusion='failure')])
        gate = source['gate_run_id']
        log = ('{"status": "skipped_maintenance", "reason": "skipped_maintenance"}\n'
               'line 30, in _listener_ready\nRuntimeError: cleaner listener not ready for before_complete\n'
               f'line {n.adapter_line}, in deploy_current_checkout\n'
               'run_stage("readback",cleaner_precomplete_probe_command,allow_transport_reconciliation=False)\n'
               f"subprocess.CalledProcessError: Command {source['operation_id']} apps/search_cluster_cleaner_release_probe.py"
               f" --phase before_complete --expected-sha {source['merge_sha']} returned non-zero exit status 1.\n").encode()
        payload = {f'/actions/runs/{n.run}': run,
                   f'/actions/runs/{n.run}/artifacts?per_page=100': {'artifacts': [artifact]},
                   f'/actions/runs/{n.run}/jobs?filter=latest&per_page=100': {'jobs': [failed]},
                   f'/issues/comments/{n.claim_comment}': comment, f"/issues/{source['pull_request']}/comments?per_page=100&page=1": [comment]}
        data = {f'/actions/artifacts/{n.artifact}/zip': raw_archive, f'/actions/jobs/{n.job}/logs': log}
        def read(method, path, *, raw):
            self.assertEqual((method, raw), ('GET', True))
            return data[path]
        client = SimpleNamespace(repository=r.REPOSITORY, get=payload.__getitem__, request=read)
        with patch.object(c, 'evidence', return_value={'original_receipt': source, 'failure': {'stage':'pre-sync'}}) as parent, \
                patch.object(n, 'archive_sha', r.digest(raw_archive)), patch.object(n, 'log_sha', r.digest(log)), \
                patch.object(n, 'finance_sha', r.digest(r.canonical_bytes(finance))):
            proof=r.collect_evidence(client, n.run)
            self.assertEqual(proof['failure']['parent_run'], n.original_run)
            parent.assert_called_once_with(client, release_run_id=n.original_run)
            self.assertEqual(r._prove_failed_stage(log, gate, 'Proven post-merge deploy-tail recovery', release_run_id=n.run)['exit_status'], 1)
            for record, key, bad in ((run,'event','workflow_run'), (run,'run_attempt',2), (run,'head_sha','other'),
                    (artifact,'digest','sha256:other'), (artifact['workflow_run'],'id',n.original_run),
                    (failed,'id',n.job+1), (failed['steps'][0],'name','other'), (comment['user'],'login','other'),
                    (comment,'body',body.replace(n.preview,'wrong')), (comment,'body',body.replace('example','drift')),
                    (data,f'/actions/jobs/{n.job}/logs',log+b'exit status 255'),
                    (data,f'/actions/artifacts/{n.artifact}/zip',raw_archive+b'other')):
                old=record[key]
                with self.subTest(key=key), self.assertRaises(r.RecoveryError):
                    record[key]=bad
                    r.collect_evidence(client,n.run)
                record[key]=old
            for bad in (log.replace(b'before_complete',b'after_complete'),log.replace(str(n.adapter_line).encode(),b'1290'),
                        log.replace(b'exit status 1',b'exit status 255'),log+b'subprocess.CalledProcessError: Command X'):
                with patch.object(n,'log_sha',r.digest(bad)),self.assertRaises(r.RecoveryError):
                    n.prove_job(bad,gate,'Proven post-merge deploy-tail recovery')

    def test_one_cas_and_no_activation_or_restart(self):
        from apps.registry_upload_http_entrypoint_hosted_runtime import load_hosted_runtime_target
        from ci import post_merge_release_recovery_smoke as g
        n = r.nested_cleaner_evidence(self.RUN)
        target=load_hosted_runtime_target(r.TARGET_FILE)
        built=r.build_stage_commands(target,n.profile['PROFILE']['merge_sha'],'a'*64,123,release_run_id=n.run)
        self.assertNotIn('activation',built)
        self.assertNotIn('normal_activation_tail',built)
        self.assertIn('--phase before_complete',built['cleaner_precomplete_probe'][-1])
        for probe, owner_drift in ((0,False),(1,False),(0,True)):
            v=g.preview()
            v['release_run_id']=n.run
            owner={'owner':{'phase':'mutation_started'}}
            v['existing_started_owner']=owner
            activation={'status':'skipped_maintenance','reason':'skipped_maintenance'}
            v['activation_completion_proof']=activation
            client=g.CommentsClient()
            calls, originals=g.patch_apply(cleaner_status=probe,value=v)
            try:
                with ExitStack() as stack:
                    def mock(obj,key,**kw):
                        return stack.enter_context(patch.object(obj,key,**kw))
                    mock(r,'collect_existing_started_owner',return_value=owner)
                    mock(r,'_resume_started_deploy_protection',return_value=[])
                    mock(r,'collect_completed_activation',return_value=activation)
                    mock(r,'_protect_deploy_command',side_effect=lambda t,s,cmd: cmd)
                    finish=mock(r,'_finish_deploy_protection',return_value={'ok':True})
                    mock(n,'verify_finance')
                    check_owner=mock(n,'verify_owner')
                    mock(n,'verify_before',side_effect=r.RecoveryError('owner drift') if owner_drift else None)
                    result=r.apply_recovery(client,v,g.FINGERPRINT,target)
                    with self.assertRaises(r.RecoveryError):
                        r.apply_recovery(client,v,g.FINGERPRINT,target)
                    ok=not probe and not owner_drift
                    self.assertEqual(result['state'],'complete' if ok else 'ambiguous')
                    self.assertEqual(calls.count('completion'),int(ok))
                    self.assertEqual(finish.call_count,int(ok))
                    self.assertEqual(check_owner.call_count,2*int(ok))
                    self.assertNotIn('activation',calls)
                    self.assertNotIn('restart',calls)
            finally:
                g.restore_apply(originals)

    def test_consumed_nested_claim_only_reads_the_completion_and_finishes_its_owner(self):
        n = r.nested_cleaner_evidence(self.RUN)

        source = n.profile['PROFILE']
        operation = r.recovery_operation_id(n.run, source)
        fingerprint = 'a' * 64
        client = CommentsClient()
        claim = dict(operation_id=operation, state='claimed', source=source, preview_fingerprint=fingerprint)
        r._publish_once(client, source['pull_request'], r._claim_marker(operation), claim)
        finance = {'write_mode': 'example'}
        evidence = dict(original_receipt=source, recovery_case=r.RecoveryCase.STORAGE_TAIL.value)
        with ExitStack() as stack:
            def mock(obj, name, **kwargs):
                return stack.enter_context(patch.object(obj, name, **kwargs))
            mock(r, 'collect_evidence', return_value=evidence)
            mock(r, 'prove_repo_only_descendant', return_value={})
            current = mock(r, 'collect_prestate')
            stage = mock(r, '_run_stage', side_effect=AssertionError('A consumed claim cannot execute a stage'))
            mock(n, 'finance_sha', new=r.digest(r.canonical_bytes(finance)))
            owner = mock(n, 'verify_owner')
            finish = mock(r, '_finish_deploy_protection', return_value={'finished': True})
            def read():
                return r.existing_recovery_readback(client, n.run, fingerprint, None)['state']
            current.side_effect = r.RecoveryError('incomplete')
            self.assertEqual(read(), 'ambiguous')
            current.side_effect = None
            current.return_value = {'finance_pilot': {'write_mode':'changed'}}
            self.assertEqual(read(), 'ambiguous')
            with tempfile.TemporaryDirectory() as directory, ExitStack() as cli:
                output = Path(directory, 'receipt.json')
                cli.enter_context(patch.dict(r.os.environ, GITHUB_TOKEN='synthetic'))
                cli.enter_context(patch.object(r.release, 'GitHub', return_value=client))
                cli.enter_context(patch.object(r.release, 'configure_ssh'))
                cli.enter_context(patch.object(sys, 'argv', [
                    str(Path(r.__file__)), 'apply', '--release-run-id', str(n.run),
                    '--preview-fingerprint', fingerprint, '--output', str(output),
                ]))
                with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as result:
                    runpy.run_path(r.__file__, run_name='__main__')
                self.assertEqual(result.exception.code, 2)
                self.assertEqual(json.loads(output.read_text())['state'], 'ambiguous')
            current.return_value = {'finance_pilot': finance}
            owner.side_effect = r.RecoveryError('owner changed')
            self.assertEqual(read(), 'ambiguous')
            finish.assert_not_called()
            owner.side_effect = None
            self.assertEqual(read(), 'complete')
            owner.assert_called_with(None, complete=True)
            self.assertEqual(read(), 'complete')
            self.assertEqual(len(client.values), 2)
            stage.assert_not_called()


    def test_original_owner_finance_and_scope(self):
        n = r.nested_cleaner_evidence(self.RUN)
        actual={'phase':'mutation_started','fingerprint':n.started_owner}
        started={'owner':actual,'quiet':True,'baseline_unit_changes':{}}
        finance={'example':'exact'}
        with patch.object(n,'finance_sha',r.digest(r.canonical_bytes(finance))), \
                patch.object(n,'verify_owner',return_value=actual),patch.object(c,'storage_preflight') as gate:
            n.verify_before(None,{'finance_pilot':finance},started)
            gate.assert_called_once()
            for state, owner in (({},started),(finance,None),(finance,{**started,'quiet':False}),
                                 (finance,{**started,'baseline_unit_changes':{'timer':'changed'}})):
                with self.assertRaises(r.RecoveryError):
                    n.verify_before(None,{'finance_pilot':state},owner)
            gate.assert_called_once()



class Pr1672NestedCleanerTests(NestedCleanerTests):
    RUN = 47058091824


if __name__ == '__main__':
    unittest.main()
