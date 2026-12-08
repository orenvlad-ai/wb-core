"""Offline release lifecycle tests. No WB, production target or systemd mutations."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
from dataclasses import replace
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps import secondary_worker_deploy as deploy
from packages.application.secondary_worker_release import publish_startup, startup_identity, release_complete

SHA = 'a' * 40
OP = 'offline-code-only-release'


def state(unit, active=False, installed=True):
    return dict(Id=unit, LoadState='loaded' if installed else 'not-found',
                UnitFileState='disabled' if installed else '', ActiveState='active' if active else 'inactive',
                SubState='running' if active else 'dead', MainPID='17' if active else '0',
                InvocationID='1' * 32 if active else '')


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.runtime = Path(stack.enter_context(TemporaryDirectory()))
        self.mark(False)
        self.states = {u: state(u, active=True) for u in deploy.UNITS}
        self.owners = {u: True for u in deploy.UNITS}
        self.attempts = []
        self.after_effect = None
        self.no_effect = False
        stack.enter_context(patch.object(deploy, 'unit_state', side_effect=lambda u: dict(self.states[u])))
        stack.enter_context(patch.object(deploy, 'owner_active', side_effect=lambda runtime, unit: self.owners[unit]))
        stack.enter_context(patch.dict(os.environ, {'WB_CORE_RELEASE_OPERATION_ID': OP}))
        stack.enter_context(patch.object(deploy.subprocess, 'run', side_effect=self.restart))

    def mark(self, complete):
        (self.runtime / '.wb-core-runtime-sha').write_text(SHA)
        (self.runtime / '.wb-core-deploy.json').write_text(json.dumps(dict(commit=SHA, deployment_complete=complete)))

    def capture(self):
        deploy.capture(self.runtime, OP, SHA)

    def phase(self, action):
        return deploy.reconcile(self.runtime, OP, SHA, action=action, app_dir=self.runtime)

    def restart(self, cmd, **kwargs):
        self.assertEqual(cmd[:2], ['systemctl', 'try-restart'])
        unit = cmd[2]
        self.attempts.append(unit)
        if not self.no_effect:
            self.states[unit].update(MainPID='42', InvocationID='2' * 32)
            publish_startup(self.runtime, unit, dict(sha=SHA, pid=42, invocation='2' * 32))
        if self.after_effect:
            raise self.after_effect

    def test_new_install_and_later_code_only_skips_inactive(self):
        self.states = {u: state(u, installed=False) for u in deploy.UNITS}
        self.capture()
        self.states = {u: state(u) for u in deploy.UNITS}
        self.assertEqual(set(self.phase('update').values()), {'inactive'})
        self.mark(True)
        self.assertEqual(set(self.phase('after_complete').values()), {'inactive'})
        self.assertEqual(self.attempts, [])

    def test_both_old_processes_without_receipts_replaced_only_once(self):
        self.capture()
        self.after_effect = subprocess.TimeoutExpired('systemctl', 230)
        self.phase('update')
        self.phase('update')
        self.phase('before_complete')
        self.mark(True)
        self.phase('after_complete')
        self.assertEqual(self.attempts, list(deploy.UNITS))
        self.assertTrue(all(st['UnitFileState'] == 'disabled' for st in self.states.values()))

    def test_disabled_worker_remains_disabled_during_other_refresh(self):
        self.states[deploy.CLEANER] = state(deploy.CLEANER)
        self.capture()
        self.phase('update')
        self.assertEqual(self.attempts, [deploy.COMPLAINTS])

    def test_owner_missing_or_unit_drift_never_grants_start(self):
        self.capture()
        self.owners[deploy.COMPLAINTS] = False
        with self.assertRaisesRegex(RuntimeError, 'lacks dedicated ownership'):
            self.phase('update')
        self.owners[deploy.COMPLAINTS] = True
        self.states[deploy.CLEANER] = state(deploy.CLEANER)
        with self.assertRaisesRegex(RuntimeError, 'changed before refresh'):
            self.phase('update')
        self.assertEqual(self.attempts, [])

    def test_old_or_unconfirmed_process_never_gets_second_restart(self):
        self.capture()
        self.no_effect = True
        self.after_effect = subprocess.CalledProcessError(1, 'systemctl')
        for phase in ('update', 'update', 'before_complete'):
            with patch.object(deploy.time, 'monotonic', side_effect=[0, 31]), self.assertRaisesRegex(RuntimeError, 'unconfirmed'):
                self.phase(phase)
        self.assertEqual(self.attempts, [deploy.CLEANER])

    def test_reject_stale_sha_pid_and_new_invocation_after_confirmation(self):
        self.capture()
        self.phase('update')
        unit = deploy.CLEANER
        for change in (dict(sha='b' * 40), dict(pid=41), dict(invocation='3' * 32)):
            receipt = dict(sha=SHA, pid=42, invocation='2' * 32)
            publish_startup(self.runtime, unit, {**receipt, **change})
            with patch.object(deploy.time, 'monotonic', side_effect=[0, 31]), self.assertRaisesRegex(RuntimeError, 'unconfirmed'):
                self.phase('before_complete')
        self.assertEqual(self.attempts, list(deploy.UNITS))

    def test_release_authority_and_phase_before_any_submit(self):
        self.capture()
        with patch.dict(os.environ, {'WB_CORE_RELEASE_OPERATION_ID': 'wrong'}), self.assertRaisesRegex(RuntimeError, 'current release'):
            self.phase('update')
        with patch.object(deploy, 'require_owner', side_effect=RuntimeError('held owner changed')), self.assertRaisesRegex(RuntimeError, 'held owner'):
            self.phase('update')
        self.mark(True)
        with self.assertRaisesRegex(RuntimeError, 'markers'):
            self.phase('update')
        self.assertEqual(self.attempts, [])

    def test_startup_sha_is_captured_once_and_gates_complaint_queue(self):
        with patch.dict(os.environ, {'INVOCATION_ID': 'c' * 32}):
            identity = startup_identity(self.runtime)
        self.assertEqual(identity, dict(sha=SHA, invocation='c' * 32, pid=os.getpid()))
        self.assertFalse(release_complete(identity, self.runtime))
        self.mark(True)
        self.assertTrue(release_complete(identity, self.runtime))
        (self.runtime / '.wb-core-runtime-sha').write_text('b' * 40)
        self.assertFalse(release_complete(identity, self.runtime))


class InstallerTests(unittest.TestCase):
    def test_persistent_and_runtime_masks_survive_install(self):
        from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
        with TemporaryDirectory() as temp:
            base = Path(temp)
            etc, run = base / 'etc', base / 'run'
            etc.mkdir()
            run.mkdir()
            target = hosted.load_hosted_runtime_target(ROOT / 'artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json')
            target = replace(target, target_dir=str(ROOT), systemd_unit_directory=str(etc),
                             managed_systemd_units=tuple(u for u in target.managed_systemd_units if u.name in deploy.UNITS))
            command = hosted._build_managed_systemd_commands(target)['install'][-1].replace('/run/systemd/system/', str(run) + '/')
            (etc / deploy.CLEANER).symlink_to('/dev/null')
            (run / deploy.COMPLAINTS).symlink_to('/dev/null')
            subprocess.run(['sh', '-c', command], check=True)
            self.assertEqual(os.readlink(etc / deploy.CLEANER), '/dev/null')
            self.assertEqual(os.readlink(run / deploy.COMPLAINTS), '/dev/null')
            self.assertFalse((etc / deploy.COMPLAINTS).exists())

    def test_normal_deploy_reads_back_lost_refresh_or_blocks_completion(self):
        from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
        from packages.application import business_data_deploy_protection as protection
        target = hosted.load_hosted_runtime_target(ROOT / 'artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json')
        target = replace(target, status_command='')
        for verify_fails in (False, True):
            calls = []
            def execute(command):
                shell = command[-1]
                calls.append(shell)
                if 'secondary_worker_deploy.py update ' in shell:
                    raise subprocess.CalledProcessError(255, command)
                if verify_fails and 'secondary_worker_deploy.py before_complete ' in shell:
                    raise subprocess.CalledProcessError(1, command)
            with ExitStack() as stack:
                for name in ('_validate_managed_systemd_units', '_ensure_target_allows_mutation'):
                    stack.enter_context(patch.object(hosted, name))
                stack.enter_context(patch.object(hosted, '_missing_for_deploy', return_value=[]))
                stack.enter_context(patch.object(hosted, '_git_output', return_value=SHA))
                stack.enter_context(patch.object(hosted, '_ssh_command', return_value=['ssh']))
                for name in dir(hosted):
                    if name.startswith('_build_') and name.endswith('_command'):
                        stack.enter_context(patch.object(hosted, name, return_value=['ssh', 'offline', name]))
                stack.enter_context(patch.object(hosted, '_build_deploy_metadata_command',
                    side_effect=lambda target, deployment_complete: ['ssh', 'offline', 'metadata-' + str(deployment_complete)]))
                stack.enter_context(patch.object(hosted, '_build_root_storage_policy_commands', return_value={
                    'status': None, 'status_artifact_readback': None}))
                stack.enter_context(patch.object(hosted, '_build_managed_systemd_commands', return_value={
                    key: None for key in ('install', 'retire', 'daemon_reload', 'enable', 'restart', 'reconcile', 'preflight')}))
                stack.enter_context(patch.object(protection, 'guarded_shell', side_effect=lambda command, **kwargs: command))
                stack.enter_context(patch.object(protection, 'remote_shell', return_value='ownership'))
                stack.enter_context(patch.object(hosted.subprocess, 'run'))
                stack.enter_context(patch.object(hosted, '_run_command', side_effect=execute))
                if verify_fails:
                    with self.assertRaises(subprocess.CalledProcessError):
                        hosted.deploy_current_checkout(target, target_file=None, dry_run=False, allow_dirty=True)
                else:
                    hosted.deploy_current_checkout(target, target_file=None, dry_run=False, allow_dirty=True)
            refresh = next(i for i, cmd in enumerate(calls) if 'secondary_worker_deploy.py update ' in cmd)
            self.assertEqual(sum('secondary_worker_deploy.py update ' in cmd for cmd in calls), 1)
            self.assertIn('secondary_worker_deploy.py before_complete ', calls[refresh + 1])
            self.assertEqual('metadata-True' in calls, not verify_fails)
            if not verify_fails:
                self.assertIn('secondary_worker_deploy.py after_complete ', calls[-1])

    def test_standalone_complaint_cli_inside_unrelated_systemd_invocation(self):
        from apps import feedbacks_complaints_worker as worker
        with TemporaryDirectory() as temp, patch.dict(os.environ, {'INVOCATION_ID': 'e' * 32}), \
                patch.object(sys, 'argv', ['worker', '--runtime-dir', temp, '--once']), \
                patch.object(worker, 'startup_identity', side_effect=AssertionError('foreign unit')):
            worker.main()


if __name__ == '__main__':
    unittest.main()
