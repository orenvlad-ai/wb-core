"""Offline timing, owner and one-shot boundaries of the registry startup wait."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apps import github_release_runner as runner
from apps.hosted_runtime_deploy_barrier_protection_smoke import OP, SHA, owner
from ci import github_release_runner as entry
from ci import runtime_readiness as startup

TARGET = json.loads((ROOT / 'artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json').read_text())


class StartupTests(unittest.TestCase):
    def setUp(self):
        from apps.hosted_runtime_deploy_barrier_protection_smoke import ProtectionTests
        fixture = ProtectionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.held()
        fixture.claim()
        self.root = fixture.runtime
        self.initial = owner.start(self.root, OP, SHA)
        self.payload = dict(runner.runtime_readback_payload(TARGET, SHA), target_dir=str(self.root))
        self.marker = self.root / '.wb-core-runtime-sha'
        self.marker.write_text(SHA)
        self.metadata = self.root / '.wb-core-deploy.json'
        self.metadata.write_text(json.dumps(dict(commit=SHA, deployment_complete=True)))
        self.now = 0
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(time, 'monotonic', side_effect=lambda: self.now))
        stack.enter_context(patch.object(time, 'sleep', side_effect=lambda n: setattr(self, 'now', self.now + n)))
        self.service = stack.enter_context(patch.object(subprocess, 'run'))
        self.pid = stack.enter_context(patch.object(subprocess, 'check_output', return_value='32'))
        self.listener = stack.enter_context(patch.object(startup, 'owned_loopback_listener', return_value=True))
        self.login = stack.enter_context(patch.object(urllib.request, 'urlopen'))
        stack.enter_context(patch.object(owner, '_save', side_effect=AssertionError('owner write')))

    def wait(self, operation=OP):
        startup._wait(self.payload, str(self.root), operation, startup.STARTUP_WAIT_SECONDS)

    def test_slow_start_then_login_refusal(self):
        self.listener.side_effect = lambda pid, port: self.now >= 68
        self.login.side_effect = [urllib.error.URLError(ConnectionRefusedError()), MagicMock()]
        self.wait()
        self.assertEqual(self.now, 70)
        self.listener.assert_called_with(32, 8765)
        self.login.assert_called_with(self.payload['urls'][0], timeout=5)
        self.assertEqual(owner.load(self.root), self.initial)

    def test_cold_start_after_previous_deadline(self):
        self.listener.side_effect = lambda pid, port: self.now >= 133
        self.wait()
        self.assertEqual(self.now, 134)
        self.login.assert_called_once_with(self.payload['urls'][0], timeout=5)
        self.assertEqual(owner.load(self.root), self.initial)

    def test_pid_change_during_extended_wait_is_fatal(self):
        self.listener.return_value = False
        self.pid.side_effect = lambda *a, **kw: '32' if self.now < 120 else '33'
        with self.assertRaisesRegex(RuntimeError, 'registry or owner changed'):
            self.wait()
        self.assertEqual(self.now, 120)
        self.login.assert_not_called()

    def test_slow_response_keeps_canonical_timeout_and_verdict(self):
        for error in (TimeoutError(), urllib.error.URLError(TimeoutError()),
                      urllib.error.HTTPError(self.payload['urls'][0], 503, 'unavailable', {}, None)):
            with self.subTest(error=type(error).__name__):
                self.now = 0

                def slow_response(url, timeout):
                    self.now += timeout
                    raise error

                self.login.side_effect = slow_response
                with patch.object(entry, 'prepare_deploy_ownership'), \
                        patch.object(entry, 'wait_for_startup', side_effect=lambda *_: self.wait()), \
                        patch.object(runner, 'runtime_readback', side_effect=runner.RunnerError('canonical')) as full, \
                        patch.object(runner, 'main', side_effect=lambda: (
                            runner.prepare_deploy_ownership(OP), runner.runtime_readback(TARGET, SHA))):
                    with self.assertRaisesRegex(runner.RunnerError, 'canonical'):
                        entry.main()
                    full.assert_called_once_with(TARGET, SHA)
                self.assertEqual(self.now, 5)

    def test_unavailable_listener_or_login_is_bounded(self):
        for bound in (False, True):
            self.now = 0
            self.listener.return_value = bound
            self.login.side_effect = urllib.error.URLError(ConnectionRefusedError())
            with self.assertRaises(TimeoutError):
                self.wait()
            self.assertEqual(self.now, 180)

    def test_real_failure_or_restart(self):
        self.service.side_effect = subprocess.CalledProcessError(3, 'systemctl')
        with self.assertRaises(subprocess.CalledProcessError):
            self.wait()
        self.assertEqual(self.now, 0)
        self.service.side_effect = None
        self.pid.side_effect = ['32', '33']
        self.listener.return_value = False
        with self.assertRaisesRegex(RuntimeError, 'registry or owner changed'):
            self.wait()
        self.assertEqual(self.now, 2)

    def test_wrong_owner_or_markers_fail_before_wait(self):
        with self.assertRaisesRegex(RuntimeError, 'same active deploy'):
            self.wait('foreign')
        for marker, value in [(self.metadata, '{"commit":"bad","deployment_complete":true}'),
                              (self.metadata, json.dumps(dict(commit=SHA, deployment_complete=False))),
                              (self.marker, 'b' * 40)]:
            initial = marker.read_text()
            marker.write_text(value)
            with self.assertRaisesRegex(RuntimeError, 'deployment identity'):
                self.wait()
            marker.write_text(initial)
        self.service.assert_not_called()
        self.login.assert_not_called()
        self.assertEqual(self.now, 0)

    def test_drift_during_startup(self):
        self.listener.return_value = False
        with patch.object(owner, 'require_owner', side_effect=[self.initial, dict(self.initial, fingerprint='drift')]):
            with self.assertRaisesRegex(RuntimeError, 'registry or owner changed'):
                self.wait()
        self.assertEqual(self.now, 2)


class RunnerTests(unittest.TestCase):
    def test_single_ssh_and_no_retry_after_transport_failure(self):
        with patch.dict(os.environ, WB_CORE_HOSTED_RUNTIME_SSH_IDENTITY_FILE='fixture',
                        WB_CORE_HOSTED_RUNTIME_SSH_OPTIONS='-o StrictHostKeyChecking=yes'), \
                patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('ssh', 195)) as run:
            with self.assertRaisesRegex(runner.RunnerError, 'deploy-startup-readback-failed'):
                startup.wait_for_startup(TARGET, SHA, OP)
        run.assert_called_once()
        args, kwargs = run.call_args
        self.assertEqual(args[0][-2:], [TARGET['ssh_destination'], 'python3 -B -'])
        self.assertEqual(kwargs['timeout'], 195)
        self.assertTrue(kwargs['input'].endswith(f', {OP!r}, 180)\n'))
        compile(kwargs['input'], '<startup>', 'exec')
        self.assertIn(repr(OP), kwargs['input'])

    def test_real_deploy_exact_order_and_failure_boundaries(self):
        from apps import registry_upload_http_entrypoint_hosted_runtime as hosted

        def run():
            runner.prepare_deploy_ownership(OP)
            return runner.deploy_exact(1, 'f' * 40, SHA, operation=OP)

        def transport(cmd, **options):
            if cmd[1:] == ['apps/registry_upload_http_entrypoint_hosted_runtime.py', 'deploy']:
                self.assertEqual(options['env']['WB_CORE_RELEASE_OPERATION_ID'], OP)
                events.append('deploy')
            else:
                self.assertEqual(cmd, ['finish'])
                events.append('finish')

        for failure in ('wait', 'canonical', None):
            events = []

            def record(name):
                def check(target, sha, *args):
                    self.assertEqual((target, sha), (TARGET, SHA))
                    self.assertEqual(args, (OP,) if name == 'wait' else ())
                    events.append(name)
                    if name == failure:
                        raise runner.RunnerError('blocked')
                return check

            with patch.object(runner, 'main', side_effect=run), patch.object(runner, 'configure_ssh'), \
                    patch.object(entry, 'prepare_deploy_ownership') as claim, \
                    patch.object(entry, 'wait_for_startup', side_effect=record('wait')), \
                    patch.object(runner, 'runtime_readback', side_effect=record('canonical')), \
                    patch.object(runner, 'trusted_main_sha', return_value=SHA), \
                    patch.object(hosted, '_remote_shell_command', return_value=['finish']), \
                    patch.object(subprocess, 'run', side_effect=transport):
                if failure:
                    with self.assertRaisesRegex(runner.RunnerError, 'blocked'):
                        entry.main()
                else:
                    self.assertEqual(entry.main(), SHA)
                claim.assert_called_once_with(OP)
            steps = ['deploy', 'wait', 'canonical', 'finish']
            self.assertEqual(events, steps[:steps.index(failure) + 1] if failure else steps)


if __name__ == '__main__':
    unittest.main()
