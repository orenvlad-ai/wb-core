"""Exact PR1711 activation continuation after the independently completed schema recovery.

Run from clean reviewed origin/main using the canonical hosted target and the
original masked failure log. Preview is read-only. Apply binds its fingerprint
to an exclusive server-side claim and one-shot phase intents. Existing claims
permit readback only; no phase, installer, schema migration or sync is replayed.
The original release SHA, owner and held maintenance window remain unchanged.
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import re
import sys
import shlex
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
from ci import post_merge_release_recovery as r

TAIL_MERGE = '16b47f864a9ae8bca809450d9483558e1c329003'
TAIL_OWNER = 'release-v3-c733744f1b5489d4323f765da751fcc7'
TAIL_RUN = 48980589118
TAIL_GATE = 48980420779


def _tail_require(ok, reason):
    if not ok:
        raise r.RecoveryError('pr1711-tail-' + reason)


def _tail_command(target, argv):
    return hosted._remote_shell_command(
        target, 'cd ' + shlex.quote(target.target_dir) + ' && ' + shlex.join(argv))


def _tail_worker_command(target, phase):
    return _tail_command(target, ['/usr/bin/python3', 'apps/secondary_worker_deploy.py',
        phase, '--runtime-dir', target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR'],
        '--operation', TAIL_OWNER, '--expected-sha', TAIL_MERGE])


def _tail_cleaner_command(target, phase):
    # hosted's convenience builder reads local git HEAD. A repo-only recovery
    # commit is newer than the installed SHA; pin the exact original SHA here.
    return _tail_command(target, ['/usr/bin/python3', 'apps/search_cluster_cleaner_release_probe.py',
        '--phase', phase, '--expected-sha', TAIL_MERGE, '--runtime-dir',
        target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR']])



def wait_registry_after_restart(target, previous_pid):
    """Bounded read-only readiness after the single already submitted restart."""
    script = """import sys,json,time,subprocess,urllib.error,urllib.parse
from pathlib import Path
sys.dont_write_bytecode=True
sys.path.insert(0,'/opt/wb-core-runtime/app')
from packages.application import business_data_deploy_protection as deploy
from packages.application import business_data_maintenance_pause as pause
from apps.business_data_maintenance import SystemdClient,RuntimeScheduleClient,_read_env_file,_build_web_auth_cookie
from ci.loopback_listener_proof import owned_loopback_listener
"""
    script += 'expected='+repr(dict(operation=TAIL_OWNER,sha=TAIL_MERGE,old_pid=previous_pid,
                                   loopback=target.loopback_base_url))+'\n'
    script += """
runtime=Path('/opt/wb-core-runtime/state')
env=_read_env_file(Path('/opt/wb-ai/.env'))
client=RuntimeScheduleClient(base_url=env.get('BUSINESS_DATA_MAINTENANCE_BASE_URL') or expected['loopback'],cookie=_build_web_auth_cookie(env),timeout_seconds=5)
systemd=SystemdClient()
end=time.monotonic()+180
while time.monotonic()<end:
    owner=deploy.require_owner(runtime,expected['operation'],expected['sha'])
    pid=int(subprocess.check_output(['systemctl','show','--property=MainPID','--value','wb-core-registry-http.service'],text=True).strip())
    if pid>0 and pid!=expected['old_pid'] and owned_loopback_listener(pid,urllib.parse.urlparse(expected['loopback']).port):
        try:
            quiet=pause.readback(runtime,systemd=systemd,activity_reader=lambda:client._request(pause.ACTIVITY_PATH))
        except (urllib.error.URLError,ConnectionRefusedError,TimeoutError):
            quiet=None
        except RuntimeError as exc:
            if not str(exc).startswith(('HTTP 502 ','HTTP 503 ')):raise
            quiet=None
        if quiet is not None:
            if quiet.get('quiet') is not True:raise RuntimeError('restarted registry is not quiet')
            state=pause.load_state(runtime)
            if quiet['controls']!=state['baseline']['controls']:raise RuntimeError('restarted controls changed')
            current=int(subprocess.check_output(['systemctl','show','--property=MainPID','--value','wb-core-registry-http.service'],text=True).strip())
            if current==pid and deploy.require_owner(runtime,expected['operation'],expected['sha'])==owner:
                print(json.dumps(dict(stage='registry-ready-readback',main_pid=pid,quiet=True),sort_keys=True))
                break
    time.sleep(min(1,max(0,end-time.monotonic())))
else:raise RuntimeError('registry readiness timeout after one restart')
"""
    result = r._run_stage(hosted._remote_shell_command(target,
        'cd /opt/wb-core-runtime/app && python3 -B -'), input_text=script, timeout=220)
    _tail_require(result.returncode == 0, 'registry-readiness-after-restart')
    value = json.loads(result.stdout)
    _tail_require(value.get('quiet') is True and int(value.get('main_pid') or 0)>0
                  and value['main_pid'] != previous_pid, 'registry-readiness-proof')
    return value


def _tail_secondary_pristine_remote(runtime, operation, sha, expected_hash):
    import hashlib
    import json
    from pathlib import Path
    from apps import secondary_worker_deploy as workers
    directory = workers.release_dir(Path(runtime), operation, sha)
    raw = (directory / 'before.json').read_bytes()
    before = json.loads(raw)
    if (hashlib.sha256(raw).hexdigest() != expected_hash
            or before.get('operation') != operation or before.get('sha') != sha
            or set(before.get('units', {})) != set(workers.UNITS)
            or {p.name for p in directory.iterdir()} != {'before.json'}):
        raise RuntimeError('original secondary baseline or unentered update is unproven')
    # Native update performs the live unit/owner checks and O_EXCL restart claims.
    return {'baseline_sha256': expected_hash, 'restart_intents_absent': True}


def _tail_secondary_pristine(target, expected_hash):
    script = ('import sys,json\nsys.dont_write_bytecode=True\n'
        + f'sys.path.insert(0,{target.target_dir!r})\n'
        + inspect.getsource(_tail_secondary_pristine_remote)
        + '\nprint(json.dumps(_tail_secondary_pristine_remote('
        + repr(target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR']) + ', '
        + repr(TAIL_OWNER) + ', ' + repr(TAIL_MERGE) + ', ' + repr(expected_hash) + ')))')
    return r._run_remote_json(target, script)


def pr1711_tail_after_prepare(*, target, target_document, source, original_owner,
                             secondary_baseline_sha256, once, verify_context):
    """Return complete tail evidence; raise on failure, leaving claim/owner held.

    `original_owner` is the entire immutable owner object from reviewed preview.
    `secondary_baseline_sha256` hashes the ORIGINAL pre-sync before.json.
    `once(name, action)` returns action()'s dict and persists its phase receipt.
    `verify_context(name)` is a required read-only exact-profile proof callback.
    The caller publishes the parent receipt only after this function returns.
    """
    _tail_require((source.get('pull_request'), source.get('gate_run_id'),
                   source.get('merge_sha'), source.get('operation_id')) ==
                  (1711, TAIL_GATE, TAIL_MERGE, TAIL_OWNER), 'source-identity')
    _tail_require(source.get('original_operation_id', TAIL_OWNER) == TAIL_OWNER,
                  'source-original-operation')
    _tail_require((target.target_id, target.target_dir, target.environment_file,
                   target.runtime_env.get('REGISTRY_UPLOAD_RUNTIME_DIR'),
                   target.service_name, target.restart_command) ==
                  ('wb_core_eu_hosted_runtime_active', '/opt/wb-core-runtime/app',
                   '/opt/wb-ai/.env', '/opt/wb-core-runtime/state',
                   'wb-core-registry-http.service', 'systemctl restart wb-core-registry-http.service'),
                  'target-identity')
    _tail_require((original_owner.get('operation_id'), original_owner.get('expected_sha'),
                   original_owner.get('phase')) == (TAIL_OWNER, TAIL_MERGE, 'mutation_started'),
                  'original-owner')
    _tail_require(all(target_document.get(key) == getattr(target, key) for key in
                      ('target_dir', 'ssh_destination', 'service_name', 'loopback_base_url', 'public_base_url')),
                  'external-readback-target')

    def context(phase):
        verify_context(phase)
        proof = r.collect_existing_started_owner(target, source)
        _tail_require(proof is not None and proof['owner'] == original_owner and proof['quiet'],
                      'held-owner-drift-' + phase)

    def protected(command):
        return r._protect_deploy_command(target, source, command)

    stages = []

    def mutate(name, command, *, timeout=180, input_text=None):
        context(name)
        def action():
            result = r._run_stage(protected(command), input_text=input_text, timeout=timeout)
            if result.returncode != 0:
                raise r.RecoveryError(f'pr1711-{name}-failed-{result.returncode}')
            return {'stage': name, 'stdout_sha256': r.digest(result.stdout.encode())}
        result = once(name, action)
        stages.append(result)
        return result

    context('after-prepare-before-tail')
    _tail_secondary_pristine(target, secondary_baseline_sha256)
    # prepare-deploy may itself restart registry in its finally block. Capture
    # the comparison PID NOW, after its successful return, never from preview.
    before = r.collect_prestate(target, TAIL_MERGE, require_incomplete=True)
    commands = r.build_stage_commands(target, TAIL_MERGE, before['metadata_sha256'],
                                      int(before['main_pid']))
    managed = hosted._build_managed_systemd_commands(target)
    storage = hosted._build_root_storage_policy_commands(target)
    nginx = hosted._build_nginx_public_routes_command(target, target_file=r.TARGET_FILE, dry_run=False)
    required = (managed['preflight'], managed['install'], managed['daemon_reload'],
                managed['reconcile'], storage['status'], storage['status_artifact_readback'], nginx)
    _tail_require(all(required), 'canonical-builders-incomplete')
    stages.append(r._must_succeed('auth-preflight', protected(commands['auth'])))
    stages.append(r._must_succeed('systemd-barrier-preflight', protected(managed['preflight'])))
    for name, command in (
        ('systemd-install', managed['install']),
        ('daemon-reload', managed['daemon_reload']),
        ('nginx', nginx),
        ('registry-http-restart', hosted._remote_shell_command(target,
            'cd ' + shlex.quote(target.target_dir) + ' && ' + target.restart_command)),
        ('systemd-reconcile', managed['reconcile']),
    ):
        mutate(name, command)
        if name == 'registry-http-restart':
            stages.append(wait_registry_after_restart(target, int(before['main_pid'])))

    context('secondary-worker-update')
    _tail_secondary_pristine(target, secondary_baseline_sha256)
    def update_secondary_once():
        try:
            result = r._run_stage(protected(_tail_worker_command(target, 'update')), timeout=600)
            code = result.returncode
        except subprocess.TimeoutExpired:
            code = None
        if code not in (0, 255, None):
            raise r.RecoveryError(f'pr1711-secondary-update-failed-{code}')
        # Readback only even on transport uncertainty; never a second update.
        evidence = r._must_succeed('secondary-before-complete',
                                  protected(_tail_worker_command(target, 'before_complete')))
        return {'stage': 'secondary-worker-update', 'returncode': code, 'readback': evidence}
    stages.append(once('secondary-worker-update', update_secondary_once))
    stages.append(r._must_succeed('root-storage-readback', protected(storage['status_artifact_readback'])))
    stages.append(r._bounded_status_readback(protected(commands['status'])))
    stages.append(r._must_succeed('auth-readback', protected(commands['auth'])))

    restarted = r.collect_prestate(target, TAIL_MERGE, require_incomplete=True)
    old = dict(before); new = dict(restarted)
    for key in ('main_pid', 'pilot_pid'):
        old.pop(key, None); new.pop(key, None)
    _tail_require(r.canonical_bytes(old) == r.canonical_bytes(new)
                  and int(restarted['main_pid']) > 0
                  and restarted['main_pid'] != before['main_pid'], 'post-restart-drift')
    # CRITICAL: build the CAS with the NEW live PID and unchanged metadata bytes.
    commands = r.build_stage_commands(target, TAIL_MERGE, restarted['metadata_sha256'],
                                      int(restarted['main_pid']))
    mutate('change-registry-activation', commands['activation'])
    activation = r.collect_completed_activation(protected(commands['activation_readback']))
    stages.append({'stage': 'activation-skipped-maintenance', 'proof': activation})
    stages.append(r._must_succeed('cleaner-before-complete',
                                 protected(_tail_cleaner_command(target, 'before_complete'))))
    stages.append(r._must_succeed('secondary-before-complete',
                                 protected(_tail_worker_command(target, 'before_complete'))))
    context('metadata-completion')
    fresh = r.collect_prestate(target, TAIL_MERGE, require_incomplete=True)
    _tail_require(r.canonical_bytes(fresh) == r.canonical_bytes(restarted), 'pre-cas-drift')

    def complete_once():
        try:
            result = r._run_stage(protected(commands['completion']),
                input_text=commands['completion_input'], timeout=90)
            code = result.returncode
        except subprocess.TimeoutExpired:
            code = None
        # Both successful and uncertain CAS require exact readback; no replay.
        final = r.collect_prestate(target, TAIL_MERGE, require_incomplete=False)
        expected = dict(fresh['metadata'], deployment_complete=True)
        _tail_require(final['metadata'] == expected and final['main_pid'] == fresh['main_pid'],
                      'completion-metadata-or-pid-drift')
        old = dict(fresh); new = dict(final)
        for key in ('metadata', 'metadata_sha256'):
            old.pop(key, None); new.pop(key, None)
        _tail_require(r.canonical_bytes(old) == r.canonical_bytes(new), 'completion-readback-drift')
        return {'stage': 'metadata-completion', 'returncode': code, 'final_readback': final}
    completion = once('metadata-completion', complete_once)
    stages.append(completion)
    context('after-complete-readback')
    stages.append(r._must_succeed('cleaner-after-complete',
                                 protected(_tail_cleaner_command(target, 'after_complete'))))
    stages.append(r._must_succeed('secondary-after-complete',
                                 protected(_tail_worker_command(target, 'after_complete'))))
    external_runtime_readback(target, target_document)
    context('owner-finish')
    stages.append(once('owner-finish', lambda: r._finish_deploy_protection(target, source)))
    return {'state': 'complete', 'source': source, 'completed_stages': stages,
            'final_readback': completion['final_readback'], 'maintenance_resumed': False}

TARGET_REL = 'artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json'
TARGET_DIGEST = '838f5eca1c95170aa8a02a2e723b8a3e4dd6fa7a3b5839473b79c7f8a1699e1f'
FAILURE_DIGEST = '934ee5e4fc4a08a244abcb36530d6dd386393d1e63f928c0420eeadbb53fa613'
OWNER_DIGEST = 'sha256:f9eddd7d1fee985469b4498b8274b4125b1fcd6f770e2e102c24c939499e7e7d'
BASELINE_DIGEST = 'sha256:9e6282bdc1562214455745f97f2acb3d66f551d90646adadc1067bf59fb4694a'
METADATA_DIGEST = '9008b41af7c35161a9a6496eb7df584f9af923b8312a66e8b6638bd3a1dd568b'
SECONDARY_DIGEST = 'b3663a372d9cf236eb86bb30963a64419fbf47ee0001282cbbfe84a77f023b01'
POLICY_OLD = 'e17d2ef770daef2cc9b733e24ff897450e7e9f2683379a0e968e2f2395ed2bce'
POLICY_PREPARE = '17d5ff150a3ea25835adfa928f24fdb5972b9e03de182a8ab673d2898561f711'
SNAPSHOT = 'sha256:6b47c9d493d13a6550718ed1c094b64860711d8042ca673b6a7ac1f18e5a1b54'
WINDOW = 'wbc0268-1711-astra-20261212'
PHASES = ('systemd-install', 'daemon-reload', 'nginx', 'registry-http-restart',
          'systemd-reconcile', 'secondary-worker-update',
          'change-registry-activation', 'metadata-completion', 'owner-finish')
SCHEMA = 'wb-core.pr1711-activation-recovery/v1'


def _git(*arguments):
    return subprocess.check_output(['git', *arguments], cwd=ROOT, text=True).strip()


def local_provenance():
    head = _git('rev-parse', 'HEAD')
    _tail_require(head == _git('rev-parse', 'origin/main') and head != TAIL_MERGE,
                  'requires-reviewed-origin-main')
    _tail_require(not _git('status', '--porcelain'), 'requires-clean-worktree')
    subprocess.run(['git', 'merge-base', '--is-ancestor', TAIL_MERGE, head], cwd=ROOT, check=True)
    paths = _git('diff', '--name-only', TAIL_MERGE, head).splitlines()
    _tail_require(paths and all(p.startswith(('ci/', 'docs/')) for p in paths), 'runtime-source-diff')
    _tail_require(_git('show', head + ':ci/pr1711_activation_recovery.py') ==
                  Path(__file__).read_text().strip(), 'runner-not-in-reviewed-main')
    return {'head': head, 'paths': paths, 'runner_sha256': r.digest(Path(__file__).read_bytes())}


def failure_evidence(path):
    raw = path.read_bytes()
    _tail_require(r.digest(raw) == FAILURE_DIGEST, 'failure-evidence-digest')
    text = raw.decode('utf-8')
    _tail_require('storage producer destination root is not registered: '
                  'autoanswers_first_schema:wb_autoanswers_schema_v12' in text, 'failure-stage')
    last = text.rstrip().splitlines()[-1]
    start = last.find('{')
    _tail_require(start >= 0, 'failure-receipt-missing')
    prefix = last[:start].strip()
    _tail_require(not prefix or re.fullmatch(r'\d{4}-\d{2}-\d{2}T[0-9:.]+Z', prefix),
                  'failure-receipt-prefix')
    receipt = json.loads(last[start:])
    _tail_require((receipt.get('pull_request'), receipt.get('gate_run_id'),
                   receipt.get('merge_sha'), receipt.get('operation_id'), receipt.get('state')) ==
                  (1711, TAIL_GATE, TAIL_MERGE, TAIL_OWNER, 'blocked'), 'failure-receipt-identity')
    return receipt


def runtime_manifest():
    result = {}
    for row in _git('ls-tree', '-r', TAIL_MERGE).splitlines():
        fields, relative = row.split('\t', 1)
        mode, kind, blob = fields.split()
        if (relative.startswith(('apps/', 'packages/', 'artifacts/registry_upload_http_entrypoint/',
                                 'artifacts/finance_liquidity_cash/pilot/'))
                or relative == 'ci/loopback_listener_proof.py'):
            _tail_require(kind == 'blob' and mode in ('100644', '100755'), 'runtime-source-type')
            result[relative] = blob
    _tail_require(len(result) > 100 and TARGET_REL in result, 'runtime-source-manifest')
    return result


def command_plan(target):
    """Pure command construction, with every mutation pinned before preview."""
    built = r.build_stage_commands(target, TAIL_MERGE, METADATA_DIGEST, 1)
    managed = hosted._build_managed_systemd_commands(target)
    storage = hosted._build_root_storage_policy_commands(target)
    plan = {
        'systemd-install': managed['install'], 'daemon-reload': managed['daemon_reload'],
        'nginx': hosted._build_nginx_public_routes_command(target, target_file=ROOT/TARGET_REL, dry_run=False),
        'registry-http-restart': hosted._remote_shell_command(target,
            'cd ' + shlex.quote(target.target_dir) + ' && ' + target.restart_command),
        'systemd-reconcile': managed['reconcile'],
        'secondary-worker-update': _tail_worker_command(target, 'update'),
        'change-registry-activation': built['activation'],
        'metadata-completion': built['completion'],
        'cleaner-before': _tail_cleaner_command(target, 'before_complete'),
        'cleaner-after': _tail_cleaner_command(target, 'after_complete'),
        'secondary-before': _tail_worker_command(target, 'before_complete'),
        'secondary-after': _tail_worker_command(target, 'after_complete'),
        'barrier-preflight': managed['preflight'], 'storage-readback': storage['status_artifact_readback'],
        'auth': built['auth'], 'status': built['status'],
    }
    for name, argv in plan.items():
        _tail_require(argv and argv[0] == 'ssh' and argv[-2] == target.ssh_destination
                      and isinstance(argv[-1], str), 'command-transport-' + name)
        # Syntax-only shell parsing locally; no command is executed.
        subprocess.run(['/bin/sh', '-n'], input=argv[-1], text=True, check=True,
                       capture_output=True)
    return {name: r.digest(r.canonical_bytes(argv)) for name, argv in sorted(plan.items())}


# The following helpers are sent as reviewed inline Python over the existing
# hosted transport. No copy of source, policy, units or database is installed.
def _server_private(path, optional=False):
    import json
    import stat
    if not path.exists():
        if optional and not path.is_symlink():
            return None
        raise RuntimeError('required recovery evidence is missing')
    st = path.lstat()
    if (path.is_symlink() or not stat.S_ISREG(st.st_mode) or st.st_uid != 0
            or st.st_mode & 0o077):
        raise RuntimeError('private recovery evidence permissions drifted')
    return json.loads(path.read_bytes())


def _server_durable(path, value):
    import json
    import os
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as handle:
        handle.write(json.dumps(value, sort_keys=True, separators=(',', ':')).encode())
        handle.flush()
        os.fsync(handle.fileno())
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _archive_identity(runtime, base):
    import hashlib
    import stat
    from packages.application import root_storage_policy as storage
    registered = storage.storage_destination_root('autoanswers_first_schema',relative_root='wb_autoanswers_schema_v11')
    paths = [runtime, registered/'pr1711']
    if registered != runtime/'backups'/'wb_autoanswers_schema_v11' or base not in paths:
        raise RuntimeError('unregistered snapshot destination')
    directory = base/'backups'/'wb_autoanswers_schema_v12'
    filename='registry_upload_runtime__pre_autoanswers_v12__streamed.sqlite3.zst'
    archive=directory/filename
    info=directory/(filename+'.manifest.json')
    if (directory.resolve()!=directory or sorted(p.name for p in directory.iterdir()) != [archive.name, info.name]
            or archive.stat().st_size != 272695014
            or hashlib.sha256(info.read_bytes()).hexdigest() !=
            '9aff054f4a99f312fd6577508c6303fd13e8c608d615cfe0ca51879051a9d52a'):
        raise RuntimeError('archive layout mismatch')
    for item in (directory, archive, info):
        st = item.lstat()
        if (item.is_symlink() or st.st_uid != 0 or st.st_mode & 0o077 or
                (item!=directory and (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1))):
            raise RuntimeError('archive ownership drift')
    return [directory.stat().st_dev, directory.stat().st_ino, archive.stat().st_ino, info.stat().st_ino]


def _archive(action, manifest, payload):
    import hashlib
    import json
    import os
    from pathlib import Path
    from packages.application import business_data_deploy_protection as deploy
    from packages.application import root_storage_policy as storage
    runtime=Path('/opt/wb-core-runtime/state')
    claim=runtime/'.pr1711-snapshot-location-claim.json'
    receipt=runtime/'.pr1711-snapshot-location.json'
    backups=runtime/'backups'
    source=backups/'wb_autoanswers_schema_v12'
    parent=backups/'wb_autoanswers_schema_v11'
    base=parent/'pr1711'
    dest=base/'backups'/source.name
    if action=='archive-readback' or claim.exists():
        from packages.application import wb_autoanswers_runtime as aa
        recorded=_server_private(claim,optional=True)
        result=_server_private(receipt,optional=True)
        view=dict(state='readback-only', claim=recorded,receipt=result,source=source.exists(),dest=dest.exists())
        if recorded is None:
            return dict(view, outcome='unclaimed' if not result and source.exists() and not dest.exists() else 'drift')
        plan=recorded['plan']
        digest=hashlib.sha256(json.dumps(plan,sort_keys=True).encode()).hexdigest()
        if (digest!=recorded.get('fingerprint') or plan['operation']!=TAIL_OWNER or plan['merge']!=TAIL_MERGE
                or plan['source']!=str(source) or plan['destination']!=str(dest) or source.exists()==dest.exists()
                or source.is_symlink() or dest.is_symlink()):
            return dict(view,outcome='drift')
        actual=base if dest.exists() else runtime
        identity=_archive_identity(runtime,actual)
        checked=aa._verified_compressed_schema_backup_status(actual,verify_bytes=True)
        if (identity!=plan['identity'] or checked!=plan['prestate']['backup']
                or checked['snapshot_sha256']!=SNAPSHOT or (result is not None and
                (not dest.exists() or result!=dict(state='archived',fingerprint=digest,operation=TAIL_OWNER,
                                                 identity=identity,location=str(base),backup=checked)))):
            return dict(view,outcome='drift')
        outcome=('confirmed' if result else 'moved-receipt-missing') if dest.exists() else 'not-moved'
        return dict(view,outcome=outcome,identity=identity,backup=checked)
    proof=_server_profile(manifest,full_backup=True)
    ident=_archive_identity(runtime,runtime)
    if (proof['secondary_entries']!=['before.json'] or (runtime/'.pr1711-activation-recovery').exists()
            or receipt.exists() or receipt.is_symlink() or parent.resolve()!=parent or list(parent.iterdir())
            or parent.stat().st_dev!=ident[0] or proof['prepared']['pre_migration']['versions']!=list(range(1,12))):
        raise RuntimeError('archive state changed')
    status=storage.collect_root_storage_status()
    roles=status['storage_registry']
    entry=dict(role='backup',path=str(source/proof['backup']['latest_filename']),size_bytes=272695014,
               device=ident[0],reason='no_registered_destination_root')
    if (status['unregistered_large_root_files'] or roles['unregistered_destination_violations']!=[entry]
            or roles['alerts']!=[dict(code='unregistered_large_storage_destination',severity='critical',count=1)]
            or any(x['reserve_breached'] for x in roles['roles'].values())):
        raise RuntimeError('expected only unregistered schema-v12 artifact')
    # This retains the exact source schema 11 under its registered owner. Only
    # directory metadata is new. All data and manifest inodes must survive.
    storage.admit_root_write(owner='autoanswers_first_schema',destination=dest,
                             predicted_output_bytes=65536)
    plan=dict(operation=TAIL_OWNER, merge=TAIL_MERGE, prestate=proof, identity=ident, source=str(source),
              destination=str(dest), source_schema=11, registry_owner='autoanswers_first_schema')
    fingerprint=hashlib.sha256(json.dumps(plan,sort_keys=True).encode()).hexdigest()
    if action=='archive-preview':
        return dict(state='preview',fingerprint=fingerprint,plan=plan)
    if action!='archive-apply' or payload.get('fingerprint')!=fingerprint:
        raise RuntimeError('wrong location fingerprint')
    with deploy._locked(runtime):
        deploy.require_owner(runtime,TAIL_OWNER,TAIL_MERGE)
        if _server_profile(manifest)!=proof or list(parent.iterdir()) or _archive_identity(runtime,runtime)!=ident:
            raise RuntimeError('snapshot prestate changed')
        _server_durable(claim,dict(plan=plan,fingerprint=fingerprint))
        base.mkdir(mode=0o700)
        dest.parent.mkdir(mode=0o700)
        os.rename(source,dest)
        for path in (dest.parent,base,parent,backups):
            fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    from packages.application import wb_autoanswers_runtime as aa
    if (source.exists() or _archive_identity(runtime,base)!=ident
            or aa._verified_compressed_schema_backup_status(base,verify_bytes=True)!=proof['backup']):
        raise RuntimeError('snapshot placement not confirmed')
    deploy.require_owner(runtime,TAIL_OWNER,TAIL_MERGE)
    result=dict(state='archived',fingerprint=fingerprint,operation=TAIL_OWNER,identity=ident,
                location=str(base),backup=proof['backup'])
    _server_durable(receipt,result)
    return result


def _server_profile(manifest, full_backup=False, allow_complete=False):
    import hashlib
    import json
    import os
    from pathlib import Path
    import sqlite3
    import stat
    from decimal import Decimal
    from packages.application import business_data_deploy_protection as deploy
    from packages.application import wb_autoanswers_runtime as autoanswers
    app = Path('/opt/wb-core-runtime/app')
    runtime = Path('/opt/wb-core-runtime/state')
    for relative, blob in manifest.items():
        path = app / relative
        st = path.lstat()
        if (path.resolve() != path or not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022):
            raise RuntimeError('installed source ownership or path drift')
        raw = path.read_bytes()
        if hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest() != blob:
            raise RuntimeError('installed runtime source drift: ' + relative)
    done_path = runtime / '.pr1711-prepare-result.json'
    done = _server_private(done_path)
    before_claim = _server_private(runtime / '.pr1711-prepare-claim.json')
    backup = done.get('backup') or {}
    if (done.get('status') != 'prepared' or done.get('operation') != TAIL_OWNER
            or done.get('metadata') != METADATA_DIGEST or done.get('policy') != POLICY_PREPARE
            or not re.fullmatch('[0-9a-f]{64}', str(done.get('fingerprint') or ''))
            or before_claim.get('operation') != TAIL_OWNER
            or before_claim.get('fingerprint') != done['fingerprint']
            or before_claim.get('inventory') != done.get('pre_migration')
            or before_claim.get('source_sha256') != SNAPSHOT.removeprefix('sha256:')
            or backup.get('count') != 1 or backup.get('format') != 'zstd'
            or backup.get('integrity_check') != 'ok' or backup.get('snapshot_sha256') != SNAPSHOT):
        raise RuntimeError('prepared schema evidence is not exact')
    archive_base=runtime
    placement=_server_private(runtime/'.pr1711-snapshot-location.json',optional=True)
    if placement is not None:
        from datetime import datetime
        from packages.application import root_storage_policy as storage
        latest=storage.read_root_storage_status_artifact()
        collected=datetime.fromisoformat(latest['status']['collected_at'].replace('Z','+00:00'))
        if (not latest['ok'] or not latest['fresh'] or
                collected.timestamp() <= (runtime/'.pr1711-snapshot-location.json').stat().st_mtime):
            raise RuntimeError('fresh healthy post-archive storage report required')
        archive_base=runtime/'backups'/'wb_autoanswers_schema_v11'/'pr1711'
        if (placement.get('operation')!=TAIL_OWNER or placement.get('backup')!=backup
                or placement.get('location')!=str(archive_base) or (runtime/'backups'/'wb_autoanswers_schema_v12').exists()
                or placement.get('identity')!=_archive_identity(runtime,archive_base)):
            raise RuntimeError('archive receipt mismatch')
    native = autoanswers._verified_compressed_schema_backup_status(archive_base, verify_bytes=full_backup)
    if native != backup:
        raise RuntimeError('compressed schema backup drift')
    archive_root = archive_base / 'backups' / 'wb_autoanswers_schema_v12'
    for name in (native['latest_filename'], native['manifest_filename']):
        path = archive_root / name
        if path.is_symlink() or path.resolve().parent != archive_root.resolve():
            raise RuntimeError('compressed backup path drift')
    owner = deploy.load(runtime)
    if (not owner or owner['operation_id'] != TAIL_OWNER or owner['expected_sha'] != TAIL_MERGE
            or owner['window_id'] != WINDOW or owner['baseline_fingerprint'] != BASELINE_DIGEST
            or owner['phase'] not in (('mutation_started', 'complete') if allow_complete else ('mutation_started',))):
        raise RuntimeError('exact original owner is unavailable')
    if owner['phase'] == 'mutation_started' and owner['fingerprint'] != OWNER_DIGEST:
        raise RuntimeError('original owner fingerprint changed')
    deploy._binding(runtime, owner)
    from packages.application import business_data_maintenance_pause as pause
    state = pause.load_state(runtime)
    _, quiet_reader = deploy._clients(runtime, '/opt/wb-ai/.env')
    quiet = quiet_reader()
    if (quiet.get('quiet') is not True or quiet['controls'] != state['baseline']['controls']
            or set(quiet['units']) != set(state['baseline']['units'])):
        raise RuntimeError('maintenance window is not quiet with original controls')
    for name, unit in quiet['units'].items():
        if name.endswith('.timer') and (unit['is_active'] != 'inactive' or unit['is_enabled'] != 'disabled'):
            raise RuntimeError('maintenance timer drift')
    raw = (app / '.wb-core-deploy.json').read_bytes()
    metadata = json.loads(raw)
    if ((app / '.wb-core-runtime-sha').read_text().strip() != TAIL_MERGE
            or metadata.get('commit') != TAIL_MERGE
            or metadata.get('deployment_complete') not in ((False, True) if allow_complete else (False,))):
        raise RuntimeError('deployment metadata identity drift')
    if metadata.get('deployment_complete') is False and hashlib.sha256(raw).hexdigest() != METADATA_DIGEST:
        raise RuntimeError('incomplete metadata bytes changed')
    secondary = runtime / '.secondary-worker-releases' / hashlib.sha256((TAIL_OWNER+'/'+TAIL_MERGE).encode()).hexdigest()
    if hashlib.sha256((secondary/'before.json').read_bytes()).hexdigest() != SECONDARY_DIGEST:
        raise RuntimeError('original secondary baseline changed')
    with sqlite3.connect((runtime/'wb_autoanswers_runtime.sqlite3').as_uri()+'?mode=ro', uri=True) as con:
        con.execute('PRAGMA query_only=ON')
        versions = [row[0] for row in con.execute('SELECT version FROM sheet_vitrina_v1_wb_autoanswers_schema_migrations ORDER BY version')]
        settings = list(con.execute('SELECT master_enabled,mode,policy_version,hourly_cap_usd,daily_cap_usd,monthly_cap_usd,max_reservation_per_review_usd FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1').fetchone())
        counts = [con.execute('SELECT count(*) FROM sheet_vitrina_v1_wb_'+table).fetchone()[0]
                  for table in ('autoanswer_jobs', 'publication_jobs', 'feedbacks')]
    old = done['pre_migration']
    if (versions != list(range(1, 13)) or settings[:2] != old['settings'][:2]
            or settings[2] != autoanswers.DEFAULT_POLICY_VERSION
            or settings[3:6] != old['settings'][3:6]
            or Decimal(settings[6]) != autoanswers._astra_reservation(Decimal(settings[3]))
            or counts != old['rows']):
        raise RuntimeError('prepared schema or business rows changed')
    policy = app/'artifacts/registry_upload_http_entrypoint/root_storage_policy_v1.json'
    if hashlib.sha256(policy.read_bytes()).hexdigest() != POLICY_OLD:
        raise RuntimeError('temporary prepare policy was not restored')
    return dict(owner=owner, prepared=done, prepared_sha256=hashlib.sha256(done_path.read_bytes()).hexdigest(),
                metadata=metadata, metadata_sha256=hashlib.sha256(raw).hexdigest(),
                secondary_entries=sorted(p.name for p in secondary.iterdir()),
                schema=dict(versions=versions, settings=settings, rows=counts),
                backup=native, policy_sha256=POLICY_OLD,
                source_manifest_sha256=hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest())


def _server_dispatch(action, manifest, payload):
    import hashlib
    import json
    import os
    from pathlib import Path
    import stat
    from packages.application import business_data_deploy_protection as deploy
    runtime = Path('/opt/wb-core-runtime/state')
    if action.startswith('archive-'):
        return _archive(action,manifest,payload)
    directory = runtime / '.pr1711-activation-recovery'
    if directory.exists() or directory.is_symlink():
        st = directory.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o077:
            raise RuntimeError('activation journal directory drift')
    if action == 'inspect':
        return _server_profile(manifest, full_backup=payload.get('full_backup', False),
                               allow_complete=payload.get('allow_complete', False))
    if action == 'journal':
        claim = _server_private(directory/'claim.json', optional=True)
        phases = {}
        if directory.exists():
            for path in sorted(directory.glob('phase-*.json')):
                phases[path.name] = _server_private(path)
        return dict(claim=claim, phases=phases, claimed_directory=directory.exists(),
                    result=_server_private(directory/'result.json', optional=True))
    with deploy._locked(runtime):
        owner = deploy.load(runtime)
        if not owner or owner['operation_id'] != TAIL_OWNER or owner['expected_sha'] != TAIL_MERGE:
            raise RuntimeError('activation journal owner changed')
        deploy._binding(runtime, owner)
        if action == 'claim':
            if owner['phase'] != 'mutation_started' or directory.exists():
                raise RuntimeError('activation continuation already claimed')
            if _server_profile(manifest) != payload['profile']:
                raise RuntimeError('activation claim prestate changed')
            directory.mkdir(mode=0o700)
            fd = os.open(runtime, os.O_RDONLY | os.O_DIRECTORY)
            try: os.fsync(fd)
            finally: os.close(fd)
            _server_durable(directory/'claim.json', payload)
            return {'claimed': payload['fingerprint']}
        claim = _server_private(directory/'claim.json')
        if claim['fingerprint'] != payload['fingerprint']:
            raise RuntimeError('activation phase fingerprint changed')
        if action in ('before', 'after'):
            phase = payload['phase']
            if phase not in PHASES:
                raise RuntimeError('unknown activation phase')
            index = PHASES.index(phase)
            prefix = f'phase-{index:02d}-{phase}-'
            if action == 'before':
                if owner['phase'] != 'mutation_started':
                    raise RuntimeError('activation phase lacks active owner')
                for prior_index, prior in enumerate(PHASES[:index]):
                    _server_private(directory/f'phase-{prior_index:02d}-{prior}-after.json')
                _server_durable(directory/(prefix+'before.json'), payload)
            else:
                prior = _server_private(directory/(prefix+'before.json'))
                if prior['fingerprint'] != payload['fingerprint']:
                    raise RuntimeError('activation prior phase changed')
                _server_durable(directory/(prefix+'after.json'), payload)
            return {'phase': phase, 'state': action}
        if action == 'result':
            if owner['phase'] != 'complete':
                raise RuntimeError('owner completion is unproven')
            for index, phase in enumerate(PHASES):
                _server_private(directory/f'phase-{index:02d}-{phase}-after.json')
            _server_durable(directory/'result.json', payload)
            return {'state': 'complete'}
        raise RuntimeError('unsupported activation journal action')


def remote_profile(target, action, manifest, payload=None):
    constants = ('TAIL_MERGE', 'TAIL_OWNER', 'METADATA_DIGEST', 'OWNER_DIGEST',
                 'BASELINE_DIGEST', 'POLICY_OLD', 'POLICY_PREPARE', 'SNAPSHOT',
                 'WINDOW', 'SECONDARY_DIGEST', 'PHASES')
    script = 'import sys,json,re\nsys.dont_write_bytecode=True\nsys.path.insert(0,"/opt/wb-core-runtime/app")\n'
    script += '\n'.join(name+'='+repr(globals()[name]) for name in constants)+'\n'
    script += '\n'.join(inspect.getsource(fn) for fn in
                        (_server_private, _server_durable, _archive_identity, _archive, _server_profile, _server_dispatch))
    script += '\nprint(json.dumps(_server_dispatch('+repr(action)+','+repr(manifest)+','+repr(payload or {})+'),sort_keys=True))\n'
    completed = subprocess.run(hosted._remote_shell_command(target,
        'cd /opt/wb-core-runtime/app && python3 -B -'), input=script, text=True,
        capture_output=True, check=False, timeout=1200 if (payload or {}).get('full_backup') else 120)
    if completed.returncode:
        raise r.RecoveryError('pr1711-profile-'+action+'-failed-'+str(completed.returncode))
    value = json.loads(completed.stdout)
    _tail_require(isinstance(value, dict), 'remote-profile-shape')
    return value


def external_runtime_readback(target, target_document):
    """Canonical Release Runner proof using hosted transport on the local Mac."""
    expected = r.release.runtime_readback_payload(target_document, TAIL_MERGE)
    script = '''import json,subprocess,urllib.request,urllib.parse
from pathlib import Path
'''+r.remote_source()+'\nexpected='+repr(expected)+'''
root=Path(expected['target_dir'])
commit=(root/'.wb-core-runtime-sha').read_text().strip()
metadata=json.loads((root/'.wb-core-deploy.json').read_text())
if commit!=expected['expected_commit'] or metadata.get('commit')!=commit or metadata.get('deployment_complete') is not True:raise RuntimeError('runtime completion mismatch')
for service in expected['services']:subprocess.run(['systemctl','is-active','--quiet',service],check=True)
pid=int(subprocess.check_output(['systemctl','show','--property=MainPID','--value',expected['main_service']],text=True).strip())
if pid<=0 or not owned_loopback_listener(pid,urllib.parse.urlparse(expected['main_loopback']).port):raise RuntimeError('runtime listener mismatch')
for url in expected['urls']:
    with urllib.request.urlopen(url,timeout=10) as response:
        if response.status!=200:raise RuntimeError('runtime health mismatch')
print(json.dumps(dict(commit=commit,services=expected['services'],urls=expected['urls']),sort_keys=True))
'''
    proof = r._run_remote_json(target, script)
    _tail_require(proof.get('commit') == TAIL_MERGE, 'external-runtime-readback')
    return proof


def preview(target, provenance, source, manifest, commands):
    journal = remote_profile(target, 'journal', manifest)
    if journal['claimed_directory'] or journal['claim'] is not None or journal['phases'] or journal['result'] is not None:
        return {'state': 'readback-only', 'journal': journal}
    profile = remote_profile(target, 'inspect', manifest, {'full_backup': True})
    _tail_require(profile['secondary_entries'] == ['before.json'], 'secondary-update-already-entered')
    prestate = r.collect_prestate(target, TAIL_MERGE, require_incomplete=True)
    owner = r.collect_existing_started_owner(target, source)
    _tail_require(owner and owner['owner'] == profile['owner'] and owner['quiet'], 'preview-owner')
    storage = hosted._build_root_storage_policy_commands(target)
    r._must_succeed('storage-capacity-preview', storage['preflight'])
    # Do not claim until the normal safety timer has also published the
    # post-placement healthy inventory. A stale status leaves preview read-only.
    r._must_succeed('storage-artifact-preview', storage['status_artifact_readback'])
    value = {'schema': SCHEMA, 'state': 'preview', 'release_run_id': TAIL_RUN,
             'source': source, 'runner': provenance, 'profile': profile,
             'prestate': prestate, 'owner_proof': owner, 'commands': commands,
             'manifest_sha256': r.digest(r.canonical_bytes(manifest)), 'phases': list(PHASES)}
    value['fingerprint'] = r.digest(r.canonical_bytes(value))
    return value


def readback(target, target_document, manifest):
    journal = remote_profile(target, 'journal', manifest)
    try:
        profile = remote_profile(target, 'inspect', manifest, {'allow_complete': True})
        result = {'schema': SCHEMA, 'state': 'readback-only', 'operation': TAIL_OWNER,
                  'journal': journal, 'profile': profile, 'maintenance_resumed': False}
        if profile['metadata']['deployment_complete'] is True:
            if not journal['claim']:
                raise r.RecoveryError('pr1711-complete-runtime-without-claim')
            before_cas = journal['claim']['prestate']['metadata']
            _tail_require(profile['metadata'] == dict(before_cas, deployment_complete=True),
                          'completed-metadata-drift')
            phases = journal['phases']
            for index, phase in enumerate(PHASES[:PHASES.index('metadata-completion')]):
                _tail_require(f'phase-{index:02d}-{phase}-after.json' in phases, 'missing-completed-phase')
            for phase in ('cleaner', 'secondary'):
                command = (_tail_cleaner_command if phase == 'cleaner' else _tail_worker_command)(target, 'after_complete')
                r._must_succeed(phase+'-after-complete', command)
            final = r.collect_prestate(target, TAIL_MERGE, require_incomplete=False)
            result['external_readback'] = external_runtime_readback(target, target_document)
            result['final_readback'] = final
            if profile['owner']['phase'] == 'complete':
                result['state'] = 'complete' if journal['result'] else 'complete-receipt-unpublished'
            else:
                result['state'] = 'complete-runtime-owner-held'
        return result
    except Exception as exc:
        return {'schema': SCHEMA, 'state': 'readback-unproven', 'operation': TAIL_OWNER,
                'journal': journal, 'live_proof_error': getattr(exc, 'reason', type(exc).__name__),
                'maintenance_resumed': False}


def apply(target, target_document, provenance, source, manifest, commands, fingerprint):
    fresh = preview(target, provenance, source, manifest, commands)
    if fresh['state'] == 'readback-only':
        return readback(target, target_document, manifest)
    _tail_require(fingerprint and fresh['fingerprint'] == fingerprint, 'preview-fingerprint-changed')
    hosted._ensure_target_allows_mutation(target, action='deploy', dry_run=False)
    remote_profile(target, 'claim', manifest, fresh)
    prepared = fresh['profile']['prepared_sha256']
    def verify_context(phase):
        _tail_require(local_provenance() == provenance and command_plan(target) == commands,
                      'local-runner-or-commands-changed')
        current = remote_profile(target, 'inspect', manifest, {'allow_complete': True})
        _tail_require(current['prepared_sha256'] == prepared
                      and current['owner'] == fresh['profile']['owner'], 'context-prepared-owner-drift')
    def once(phase, action):
        remote_profile(target, 'before', manifest, {'fingerprint': fingerprint, 'phase': phase})
        outcome = action()
        remote_profile(target, 'after', manifest, {'fingerprint': fingerprint, 'phase': phase, 'outcome': outcome})
        return outcome
    try:
        outcome = pr1711_tail_after_prepare(target=target, target_document=target_document,
            source=source, original_owner=fresh['profile']['owner'],
            secondary_baseline_sha256=SECONDARY_DIGEST, once=once, verify_context=verify_context)
        result = {'schema': SCHEMA, 'state': 'complete', 'operation': TAIL_OWNER,
                  'fingerprint': fingerprint, 'runner': provenance, 'outcome': outcome}
        remote_profile(target, 'result', manifest, result)
        return result
    except Exception as exc:
        # No cleanup, cancellation, continuation, restart or CAS retry here.
        return {'schema': SCHEMA, 'state': 'ambiguous', 'operation': TAIL_OWNER,
                'fingerprint': fingerprint, 'reason': getattr(exc, 'reason', type(exc).__name__),
                'maintenance_resumed': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('preview', 'apply', 'readback','archive-preview','archive-apply','archive-readback'))
    parser.add_argument('--fingerprint')
    parser.add_argument('--failure', type=Path, required=True)
    parser.add_argument('--target', type=Path, required=True)
    args = parser.parse_args()
    provenance = local_provenance()
    source = failure_evidence(args.failure)
    _tail_require(args.target.resolve() == (ROOT/TARGET_REL).resolve()
                  and r.digest(args.target.read_bytes()) == TARGET_DIGEST, 'target-file')
    target = hosted.load_hosted_runtime_target(args.target)
    target_document = json.loads(args.target.read_bytes())
    manifest = runtime_manifest()
    commands = command_plan(target)
    if args.action.startswith('archive-'):
        if args.action=='archive-apply':
            hosted._ensure_target_allows_mutation(target,action='deploy',dry_run=False)
        result=remote_profile(target,args.action,manifest,{'fingerprint':args.fingerprint,'full_backup':True})
    elif args.action == 'readback':
        result = readback(target, target_document, manifest)
    elif args.action == 'preview':
        result = preview(target, provenance, source, manifest, commands)
    else:
        result = apply(target, target_document, provenance, source, manifest, commands, args.fingerprint)
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get('state') in ('preview', 'archived', 'complete', 'readback-only', 'complete-receipt-unpublished') else 2


if __name__ == '__main__':
    raise SystemExit(main())
