"""Reproduce the paused worker and exercise PR1701 recovery without external writes."""
from contextlib import ExitStack
import hashlib
import subprocess
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps import secondary_worker_deploy_smoke as native
from ci import pr1701_secondary_recovery as fix
from packages.application import feedback_complaints_dispatch as complaints

r = fix.r


class RecoveryTests(TestCase):
    def test_failure_before_restart_and_native_resume(self):
        worker = native.ReleaseTests()
        self.addCleanup(worker.doCleanups)
        worker.setUp()
        root = worker.runtime
        complaints.switch_owner(root, 'paused')
        worker.capture()
        worker.owners[native.deploy.COMPLAINTS] = False
        with self.assertRaisesRegex(RuntimeError, 'lacks dedicated ownership'):
            worker.phase('update')
        self.assertEqual(worker.attempts, [])
        before = native.deploy.release_dir(root, native.OP, native.SHA) / 'before.json'
        digest = hashlib.sha256(before.read_bytes()).hexdigest()
        def check_baseline():
            return fix._live(root, root, native.OP, native.SHA, digest, {}, True)
        with self.assertRaisesRegex(RuntimeError, 'baseline or complaint owner'):
            check_baseline()
        complaints.switch_owner(root, 'isolated')
        worker.owners[native.deploy.COMPLAINTS] = True
        self.assertEqual(check_baseline()['baseline'], digest)
        with patch.object(native.deploy, 'require_owner'):
            worker.phase('update')
            with self.assertRaisesRegex(RuntimeError, 'existing secondary-worker restart intent'):
                check_baseline()
            worker.phase('before_complete')
            worker.mark(True)
            worker.phase('after_complete')
        self.assertEqual(worker.attempts, list(native.deploy.UNITS))

    def test_operation_scope_and_plan(self):
        self.assertEqual(r._validate_original_receipt(fix.SOURCE, release_run_id=fix.RUN), fix.SOURCE)
        with self.assertRaisesRegex(r.RecoveryError, 'original-receipt'):
            r._validate_original_receipt(dict(fix.SOURCE, pull_request=1702), release_run_id=fix.RUN)
        with self.assertRaisesRegex(r.RecoveryError, 'job-log'):
            fix.prove_failure(b'secondary-worker-update', fix.GATE, 'One-shot deployed release')
        owner = dict(operation_id=fix.OWNER, expected_sha=fix.MERGE, window_id=fix.WINDOW,
                     baseline_fingerprint=fix.BASELINE, fingerprint=fix.STARTED, phase='mutation_started')
        held = dict(owner=owner, quiet=True, baseline_unit_changes={}, units={
            str(i)+'.timer': dict(active='inactive', enabled='disabled') for i in range(18)})
        preview = dict(existing_started_owner=held, source={'gate_plan_sha256':fix.PLAN})
        with (patch.object(fix, 'live_proof', return_value={'baseline':'fixture'}),
              patch.object(fix.hosted, '_build_root_storage_policy_commands', return_value={'status_artifact_readback':['disk']}),
              patch.object(r, '_must_succeed')):
            fix.plan(None, preview)
            self.assertEqual(preview['stages'][:2], ['root-storage-readback-before-claim', 'secondary-worker-update'])
            self.assertLess(preview['stages'].index('cleaner-and-secondary-before-complete'),
                            preview['stages'].index('deployment-metadata-cas-complete'))
            self.assertEqual(preview['secondary_baseline'], {'baseline':'fixture'})
            owner['window_id'] = 'foreign'
            with self.assertRaisesRegex(r.RecoveryError, 'original-owner'):
                fix.plan(None, preview)

    def test_ambiguous_update_only_reads_both_workers(self):
        target = SimpleNamespace(target_dir='/app', ssh_destination='fixture', runtime_env={'REGISTRY_UPLOAD_RUNTIME_DIR':'/state'})
        commands = dict(root_storage_readback=['disk'], status=['status'], auth=['auth'])
        with (patch.object(fix, 'verify_held'), patch.object(r, 'collect_existing_started_owner'),
              patch.object(r, '_protect_deploy_command', side_effect=lambda t,s,c:c),
              patch.object(fix, 'live_proof', return_value={'baseline': 'verified'}),
              patch.object(r, '_run_stage', return_value=SimpleNamespace(returncode=255)) as submit,
              patch.object(r, '_must_succeed', side_effect=r.RecoveryError('unconfirmed')) as read):
            with self.assertRaisesRegex(r.RecoveryError, 'worker-prestate-drift'):
                fix.update_workers(target, {'source':{},'secondary_baseline':{}}, commands)
            submit.assert_not_called()
            with self.assertRaisesRegex(r.RecoveryError, 'unconfirmed'):
                fix.update_workers(target, {'source':{},'secondary_baseline':{'baseline':'verified'}}, commands)
            submit.assert_called_once()
            self.assertIn(' update ', submit.call_args.args[0][-1])
            self.assertIn(' before_complete ', read.call_args.args[1][-1])
            submit.side_effect = subprocess.TimeoutExpired('ssh', 600)
            with self.assertRaisesRegex(r.RecoveryError, 'unconfirmed'):
                fix.update_workers(target, {'source':{}, 'secondary_baseline':{'baseline':'verified'}}, commands)
            self.assertEqual(read.call_count, 2)
            submit.side_effect = None
            submit.return_value = SimpleNamespace(returncode=1)
            with self.assertRaisesRegex(r.RecoveryError, 'worker-update-failed-1'):
                fix.update_workers(target, {'source':{}, 'secondary_baseline':{'baseline':'verified'}}, commands)
            self.assertEqual(read.call_count, 2)

    def test_recovery_entrypoint_orders_stages_and_stops_before_cas_on_drift(self):
        target = SimpleNamespace(target_dir='/app', ssh_destination='fixture',
                                 runtime_env={'REGISTRY_UPLOAD_RUNTIME_DIR':'/state'})
        state = dict(metadata_sha256='digest', main_pid=10, finance_pilot={'write_mode':'fixture'})
        preview = dict(release_run_id=fix.RUN, operation_id='recovery', source=fix.SOURCE, prestate=state,
                       runner={'trusted_main_sha':'trusted'}, target={}, existing_started_owner={'id':'same'},
                       secondary_baseline={'baseline':'workers'}, preview_fingerprint='reviewed')
        cmds = {key:[key] for key in ('root_storage_readback','status','auth','activation','completion')}
        cmds['completion_input'] = 'exact input'
        for fail_before_cas in (True, False):
            events = []
            def run_stage(cmd, **kwargs):
                events.append('restart-workers' if ' update ' in cmd[-1] else cmd[-1])
                return SimpleNamespace(returncode=0, stdout='ok')
            def must(stage, cmd, **kwargs):
                events.append(stage)
                if fail_before_cas and stage == 'secondary-before_complete':
                    raise r.RecoveryError('fixture-worker-drift')
                return {'stage':stage}
            def publish(client, pr, marker, payload):
                events.append(payload['state'])
            with self.subTest(fail_before_cas=fail_before_cas), ExitStack() as stack:
                def mock(obj, name, **kwargs):
                    return stack.enter_context(patch.object(obj, name, **kwargs))
                mock(r, '_matching_comments', return_value=[])
                mock(r, '_publish_once', side_effect=publish)
                mock(r, 'build_stage_commands', return_value=cmds)
                mock(r, 'collect_existing_started_owner', return_value=preview['existing_started_owner'])
                mock(r, '_resume_started_deploy_protection', return_value=[])
                mock(r, 'collect_prestate', return_value=state)
                mock(r, 'prove_repo_only_descendant', return_value=preview['runner'])
                mock(r, '_protect_deploy_command', side_effect=lambda t,s,c:c)
                mock(fix, 'verify_held')
                mock(fix, 'live_proof', return_value=preview['secondary_baseline'])
                mock(fix.hosted, '_build_root_storage_policy_commands', return_value={'status':['disk']})
                mock(r, '_bounded_status_readback', return_value={'stage':'status'})
                mock(r, '_must_succeed', side_effect=must)
                mock(r, '_run_stage', side_effect=run_stage)
                mock(r.release, 'runtime_readback', side_effect=lambda *a:events.append('canonical-readback'))
                mock(r, '_finish_deploy_protection', side_effect=lambda *a:events.append('finish-owner'))
                result = r.apply_recovery(None, preview, 'reviewed', target)
            self.assertEqual(events[:3], ['root-storage-readback','claimed','restart-workers'])
            if fail_before_cas:
                self.assertEqual(result['state'], 'ambiguous')
                self.assertNotIn('completion', events)
            else:
                self.assertEqual(result['state'], 'complete')
                self.assertLess(events.index('secondary-before_complete'),events.index('completion'))
                self.assertEqual(events[-5:], ['cleaner-after_complete','secondary-after_complete',
                                               'canonical-readback','finish-owner','complete'])


if __name__ == '__main__':
    main()
