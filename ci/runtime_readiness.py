"""Bound startup of the registry listener before the unchanged release readback."""
import inspect
import os
import subprocess

from apps import github_release_runner as runner
from ci.loopback_listener_proof import owned_loopback_listener, remote_source


# On a cold start the same registry PID can still be starting after three
# minutes (#1804, first confirmed login at +304s). Bound only the listener
# wait. Service failure, identity changes and the full readback remain strict.
STARTUP_WAIT_SECONDS = 480


def _wait(expected, runtime, operation, seconds):
    """Runs via one read-only SSH session. Only a starting listener may wait."""
    import json
    from pathlib import Path
    import subprocess
    import time
    import urllib.error
    import urllib.parse
    import urllib.request

    deadline = time.monotonic() + seconds
    app = Path(expected['target_dir'])
    sha = expected['expected_commit']
    service = expected['main_service']
    port = urllib.parse.urlparse(expected['main_loopback']).port
    login = expected['urls'][0]
    identity = None
    while time.monotonic() < deadline:
        commit = (app / '.wb-core-runtime-sha').read_text().strip()
        meta = json.loads((app / '.wb-core-deploy.json').read_text())
        if commit != sha or meta.get('commit') != sha or meta.get('deployment_complete') is not True:
            raise RuntimeError('deployment identity changed')
        from packages.application.business_data_deploy_protection import require_owner
        owner = require_owner(runtime, operation, sha)
        if owner is None and identity is None:
            # Legacy profiles without ownership retain the original readback.
            return
        subprocess.run(['systemctl', 'is-active', '--quiet', service], check=True, timeout=5)
        pid = int(subprocess.check_output(
            ['systemctl', 'show', '--property=MainPID', '--value', service], text=True, timeout=5))
        if pid <= 0 or (identity is not None and identity != (pid, owner)):
            raise RuntimeError('registry or owner changed')
        identity = (pid, owner)
        ready = owned_loopback_listener(pid, port)
        # Only a refused local connection proves the login listener has not
        # bound yet. Leave response timeouts and HTTP status to the canonical
        # readback, with its original 10-second timeout and three attempts.
        if ready and urllib.parse.urlparse(login).hostname == '127.0.0.1':
            try:
                with urllib.request.urlopen(login, timeout=5):
                    pass
            except urllib.error.HTTPError as exc:
                exc.close()
            except TimeoutError:
                pass
            except urllib.error.URLError as exc:
                ready = not isinstance(exc.reason, ConnectionRefusedError)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if ready:
            return
        time.sleep(min(2, remaining))
    raise TimeoutError('registry startup deadline')


# Capture trusted sources before the runner checks out the application merge.
_SOURCE = remote_source() + '\n' + inspect.getsource(_wait)


def wait_for_startup(target, merge, operation):
    from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
    if (not str(target.get('ssh_destination') or '').strip()
            or not os.environ.get(hosted.SSH_IDENTITY_FILE_ENV, '').strip()
            or not os.environ.get(hosted.SSH_OPTIONS_ENV, '').strip()):
        raise runner.RunnerError('deploy-readback-contract-invalid')
    expected = runner.runtime_readback_payload(target, merge)
    runtime = target['runtime_env']['REGISTRY_UPLOAD_RUNTIME_DIR']
    script = ('import sys\n' + f"sys.path.insert(0, {expected['target_dir']!r})\n"
              + _SOURCE
              + f'\n_wait({expected!r}, {runtime!r}, {operation!r}, {STARTUP_WAIT_SECONDS})\n')
    command = hosted._ssh_command() + [target['ssh_destination'], 'python3 -B -']
    try:
        subprocess.run(command, input=script, text=True, capture_output=True,
                       timeout=STARTUP_WAIT_SECONDS + 15, check=True)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise runner.RunnerError('deploy-startup-readback-failed') from exc
