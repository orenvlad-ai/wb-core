"""Capture, refresh once, and verify the two existing secondary service owners."""

import argparse
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.application.secondary_worker_release import CLEANER, COMPLAINTS, UNITS
from packages.application.business_data_deploy_protection import require_owner, load as load_deploy_owner
from packages.application.feedback_complaints_dispatch import isolated
from packages.application.search_cluster_cleaner_store import CleanerStore
from packages.application.storage_registry import StoreRegistry


def unit_state(unit):
    fields = 'Id,LoadState,ActiveState,SubState,UnitFileState,MainPID,InvocationID'
    result = subprocess.run(['systemctl', 'show', unit, '--property=' + fields],
                            capture_output=True, text=True, timeout=15)
    state = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    load = state.get('LoadState')
    active = state.get('ActiveState')
    if (result.returncode not in ({0, 4} if load == 'not-found' else {0})
            or state.get('Id') != unit or load not in {'loaded', 'not-found', 'masked'}
            or active not in {'active', 'inactive'}):
        raise RuntimeError('secondary service state is ambiguous: ' + unit)
    if active == 'active':
        if (load != 'loaded' or not state.get('UnitFileState') or state.get('SubState') != 'running'
                or not re.fullmatch('[0-9a-f]{32}', state.get('InvocationID', ''))
                or int(state.get('MainPID') or 0) <= 0):
            raise RuntimeError('secondary service has no live invocation: ' + unit)
    elif state.get('MainPID') != '0' or state.get('SubState') != 'dead':
        raise RuntimeError('secondary service is not stopped: ' + unit)
    return state


def release_dir(runtime, operation, sha):
    if not operation or not re.fullmatch('[0-9a-f]{40}', sha):
        raise RuntimeError('secondary worker release identity missing')
    key = hashlib.sha256((operation + '/' + sha).encode()).hexdigest()
    return runtime / '.secondary-worker-releases' / key


def create_once(path, value):
    """An existing (even incomplete) intent can never grant a second submit."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, 'w') as out:
        json.dump(value, out, sort_keys=True)
        out.flush()
        os.fsync(out.fileno())
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return True


def capture(runtime, operation, sha):
    directory = release_dir(runtime, operation, sha)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for parent in (directory.parent, runtime):
        fd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    path = directory / 'before.json'
    baseline = dict(operation=operation, sha=sha, units={unit: unit_state(unit) for unit in UNITS})
    if not create_once(path, baseline) and json.loads(path.read_text()) != baseline:
        raise RuntimeError('secondary worker baseline changed; read back the original release')


def capture_shell(runtime, operation, sha):
    # Before rsync the installed checkout can predate both the helper and units.
    source = ('import os, re, json, subprocess, hashlib\nfrom pathlib import Path\n'
              + 'UNITS = ' + repr(UNITS) + '\n'
              + '\n'.join(inspect.getsource(f) for f in (unit_state, release_dir, create_once, capture))
              + f'\ncapture(Path({str(runtime)!r}), {operation!r}, {sha!r})')
    return '/usr/bin/python3 -c ' + shlex.quote(source)


def owner_active(runtime, unit):
    if unit == COMPLAINTS:
        return isolated(runtime)
    from packages.application.search_cluster_cleaner_web import stage_e_config_path
    store = CleanerStore(StoreRegistry(runtime), admission_dir=stage_e_config_path().parent)
    return store.audit_source_descriptor()['mode'] == 'local'


def check_marker(app_dir, sha, complete):
    marker = (app_dir / '.wb-core-runtime-sha').read_text().strip()
    metadata = json.loads((app_dir / '.wb-core-deploy.json').read_text())
    if marker != sha or metadata.get('commit') != sha or metadata.get('deployment_complete') is not complete:
        raise RuntimeError('secondary worker release markers disagree')


def check_skipped(unit, before, current):
    # A not-yet-installed unit becomes an installed, disabled unit on first deploy.
    if (current['ActiveState'] != 'inactive' or current['LoadState'] != 'loaded'
            or current.get('UnitFileState') != ('disabled' if before['LoadState'] == 'not-found'
                                                else before.get('UnitFileState'))):
        if (before['LoadState'] == 'masked' and current == before):
            return
        raise RuntimeError('inactive secondary service changed: ' + unit)


def verify_started(runtime, unit, before, sha, *, timeout=30):
    deadline = time.monotonic() + timeout
    while True:
        current = unit_state(unit)
        if current.get('UnitFileState') != before.get('UnitFileState') or current['ActiveState'] != 'active':
            raise RuntimeError('secondary service stopped or enablement changed: ' + unit)
        identity = dict(sha=sha, invocation=current['InvocationID'], pid=int(current['MainPID']))
        try:
            published = json.loads((runtime / ('.startup-' + unit + '.json')).read_text())
        except FileNotFoundError:
            published = None
        if (identity['invocation'] != before['InvocationID'] and published == identity
                and current == unit_state(unit) and owner_active(runtime, unit)):
            return identity
        if time.monotonic() >= deadline:
            raise RuntimeError('secondary service exact startup unconfirmed: ' + unit)
        time.sleep(0.25)


def reconcile(runtime, operation, sha, *, action, app_dir=ROOT):
    update = action == 'update'
    complete = action == 'after_complete'
    check_marker(app_dir, sha, complete)
    if not operation and not update:
        owner = load_deploy_owner(runtime)
        if owner and owner['expected_sha'] == sha and owner['phase'] in {'mutation_started', 'complete'}:
            operation = owner['operation_id']
        else:
            raise RuntimeError('readback requires the exact original deploy operation')
    directory = release_dir(runtime, operation, sha)
    baseline = json.loads((directory / 'before.json').read_text())
    if (baseline['operation'] != operation or baseline['sha'] != sha or set(baseline['units']) != set(UNITS)):
        raise RuntimeError('secondary worker release baseline mismatch')
    if update:
        # Reject a known problem with either owner before submitting to the first.
        for unit, before in baseline['units'].items():
            current = unit_state(unit)
            if before['ActiveState'] == 'inactive':
                check_skipped(unit, before, current)
            elif not owner_active(runtime, unit):
                raise RuntimeError('running secondary service lacks dedicated ownership: ' + unit)
            elif not (directory / (unit + '.json')).exists() and before != current:
                raise RuntimeError('secondary service changed before refresh: ' + unit)
    result = {}
    for unit in UNITS:
        before = baseline['units'][unit]
        current = unit_state(unit)
        if before['ActiveState'] == 'inactive':
            check_skipped(unit, before, current)
            result[unit] = 'inactive'
            continue
        if not owner_active(runtime, unit):
            raise RuntimeError('running secondary service lacks dedicated ownership: ' + unit)
        intent = directory / (unit + '.json')
        expected = dict(operation=operation, sha=sha, invocation=before['InvocationID'])
        if update and not intent.exists():
            if os.environ.get('WB_CORE_RELEASE_OPERATION_ID') != operation:
                raise RuntimeError('secondary restart requires the current release operation')
            require_owner(runtime, operation=operation, expected_sha=sha)
            check_marker(app_dir, sha, False)
            if current != before:
                raise RuntimeError('secondary service changed before refresh: ' + unit)
            if create_once(intent, expected):
                # try-restart cannot start a service stopped between the read and submit.
                try:
                    subprocess.run(['systemctl', 'try-restart', unit], check=True, timeout=230)
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                    pass  # Only exact process readback can settle this request.
        if json.loads(intent.read_text()) != expected:
            raise RuntimeError('secondary service restart intent mismatch: ' + unit)
        result[unit] = verify_started(runtime, unit, before, sha)
    check_marker(app_dir, sha, complete)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('update', 'before_complete', 'after_complete'))
    parser.add_argument('--runtime-dir', type=Path, required=True)
    parser.add_argument('--operation', required=True)
    parser.add_argument('--expected-sha', required=True)
    args = parser.parse_args()
    print(json.dumps(reconcile(args.runtime_dir, args.operation, args.expected_sha, action=args.action), sort_keys=True))


if __name__ == '__main__':
    main()
