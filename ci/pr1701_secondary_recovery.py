"""Continue the verified PR1701 secondary-worker update under its original held owner."""
from __future__ import annotations

import inspect
import json
import shlex
import subprocess

from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
from ci import post_merge_release_recovery as r

RUN = 48412870508
JOB = 148693085378
GATE = 48382890405
MERGE = '58778c5b1d5293500193693563164c25cd555ecc'
OWNER = 'release-v3-200603e393208c62fe2ad900b8e3f099'
WINDOW = 'wbc0254-spp-attempts-20261209'
BASELINE = 'sha256:c2e03810da9356cb4bd96e3ba4f18e1daed9203a18af8f784d5e9662328ada0e'
STARTED = 'sha256:214e601ac749e13c179e9064fdd54fa97c4f297cffba859aaddeb6dd6f1b72c6'
WORKERS_BEFORE = '1c3bf15450499d58da2cc40a686b97047e34d3b213e9fb8ab771f77bc25f1550'
SOURCE = dict(schema=r.release.RECEIPT_SCHEMA, state='blocked', reason='CalledProcessError',
              release_kind='live_runtime', deployed_sha=None, pull_request=1701, gate_run_id=GATE,
              base_sha='71eb28334f7e6de395ffc809d491137486616902',
              head_sha='a23afb224ad22907f2cf1e306187a03fc6dddfd9', merge_sha=MERGE, operation_id=OWNER)
JOB_LOG = '5006cd73d7d75dbe1f0ed860c6996a1f24b694eb80b6f0e59a74e8660042a22b'
PLAN = 'f5e9730f315193870790770c2d2c39d526f45151c00cd26b0729bd372daf989f'
FILES = ('apps/secondary_worker_deploy.py', 'apps/feedbacks_complaints_worker.py',
         'packages/application/secondary_worker_release.py', 'packages/application/feedback_complaints_dispatch.py',
         'packages/application/business_data_deploy_protection.py', 'apps/search_cluster_cleaner_release_probe.py')


def require(ok, message):
    if not ok:
        raise r.RecoveryError('pr1701-' + message)


def prove_failure(raw, gate, job):
    require(job == 'One-shot deployed release' and gate == GATE and r.digest(raw) == JOB_LOG, 'job-log')
    require(b'RuntimeError: running secondary service lacks dedicated ownership: wb-core-feedbacks-complaints-worker.service' in raw
            and b'run_stage("secondary-worker-update", secondary_commands["update"],' in raw, 'stage')
    return dict(job_id=JOB, stage='secondary-worker-update-before-first-restart', job_log_sha256=JOB_LOG)


def _live(app, runtime, operation, sha, before_hash, file_hashes, pristine):
    import hashlib
    import json
    import stat
    from apps import secondary_worker_deploy as workers
    from packages.application.feedback_complaints_dispatch import execution_mode

    for relative, expected in file_hashes.items():
        path = app / relative
        st = path.lstat()
        if (path.resolve(strict=True) != path or not stat.S_ISREG(st.st_mode) or st.st_uid != 0
                or st.st_mode & 0o022 or hashlib.sha256(path.read_bytes()).hexdigest() != expected):
            raise RuntimeError('secondary-worker installed source changed')
    directory = workers.release_dir(runtime, operation, sha)
    raw = (directory / 'before.json').read_bytes()
    baseline = json.loads(raw)
    if (hashlib.sha256(raw).hexdigest() != before_hash or baseline['operation'] != operation
            or baseline['sha'] != sha or set(baseline['units']) != set(workers.UNITS)
            or execution_mode(runtime) != 'isolated'):
        raise RuntimeError('secondary-worker baseline or complaint owner changed')
    if pristine:
        if {p.name for p in directory.iterdir()} != {'before.json'}:
            raise RuntimeError('existing secondary-worker restart intent')
        for unit, before in baseline['units'].items():
            if workers.unit_state(unit) != before or not workers.owner_active(runtime, unit):
                raise RuntimeError('secondary-worker ownership or process changed')
    return dict(baseline=before_hash, complaints_owner='isolated', source_hashes=file_hashes)


def live_proof(target, *, pristine=True):
    require(target.target_id == 'wb_core_eu_hosted_runtime_active' and target.target_dir == '/opt/wb-core-runtime/app'
            and target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR'] == '/opt/wb-core-runtime/state'
            and target.environment_file == '/opt/wb-ai/.env', 'target')
    hashes = {path: r.digest(subprocess.check_output(['git', 'show', MERGE + ':' + path], cwd=r.ROOT)) for path in FILES}
    script = ('import sys,json\nfrom pathlib import Path\nsys.dont_write_bytecode=True\n'
              + f'sys.path.insert(0,{target.target_dir!r})\n' + inspect.getsource(_live)
              + f'\nprint(json.dumps(_live(Path({target.target_dir!r}), Path({target.runtime_env["REGISTRY_UPLOAD_RUNTIME_DIR"]!r}), '
                f'{OWNER!r}, {MERGE!r}, {WORKERS_BEFORE!r}, {hashes!r}, {pristine!r})))')
    return r._run_remote_json(target, script)


def verify_held(proof):
    owner = (proof or {}).get('owner') or {}
    require((owner.get('operation_id'), owner.get('expected_sha'), owner.get('window_id'),
             owner.get('baseline_fingerprint'), owner.get('phase'), owner.get('fingerprint'))
            == (OWNER, MERGE, WINDOW, BASELINE, 'mutation_started', STARTED), 'original-owner')
    require(proof['quiet'] and not proof['baseline_unit_changes']
            and len([u for u in proof['units'] if u.endswith('.timer')]) == 18
            and all(v['active'] == 'inactive' and v['enabled'] == 'disabled'
                    for u, v in proof['units'].items() if u.endswith('.timer')), 'held-window')


def plan(target, preview):
    verify_held(preview['existing_started_owner'])
    require(preview['source']['gate_plan_sha256'] == PLAN, 'gate-plan')
    preview['secondary_baseline'] = live_proof(target)
    storage = hosted._build_root_storage_policy_commands(target)
    r._must_succeed('root-storage-preview', storage['status_artifact_readback'])
    preview['stages'] = ['root-storage-readback-before-claim', 'secondary-worker-update', 'root-storage-readback',
                         'managed-service-status', 'auth-preflight', 'change-registry-activation-exact-target',
                         'cleaner-and-secondary-before-complete', 'deployment-metadata-cas-complete',
                         'cleaner-and-secondary-after-complete', 'canonical-runtime-and-owner-finish']
    preview['forbidden_stages'] = ['merge', 'rsync', 'dependencies', 'systemd-install', 'main-service-restart',
                                   'nginx', 'owner-switch', 'business-write', 'resume']


def worker_command(target, phase):
    argv = ['/usr/bin/python3', 'apps/secondary_worker_deploy.py', phase, '--runtime-dir',
            target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR'], '--operation', OWNER, '--expected-sha', MERGE]
    return hosted._remote_shell_command(target, 'cd ' + shlex.quote(target.target_dir) + ' && ' + shlex.join(argv))


def cleaner_command(target, phase):
    argv = ['/usr/bin/python3', 'apps/search_cluster_cleaner_release_probe.py', '--phase', phase,
            '--expected-sha', MERGE, '--runtime-dir', target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR']]
    return hosted._remote_shell_command(target, 'cd ' + shlex.quote(target.target_dir) + ' && ' + shlex.join(argv))


def update_workers(target, preview, commands):
    verify_held(r.collect_existing_started_owner(target, preview['source']))
    require(live_proof(target) == preview['secondary_baseline'], 'worker-prestate-drift')
    def guarded(command):
        return r._protect_deploy_command(target, preview['source'], command)
    # Each worker persists its own exclusive restart intent before systemctl.
    # An interrupted transport never leads to another submission by recovery.
    try:
        result = r._run_stage(guarded(worker_command(target, 'update')), timeout=600)
        returncode = result.returncode
    except subprocess.TimeoutExpired:
        returncode = None
    if returncode not in (0, 255, None):
        raise r.RecoveryError(f'pr1701-worker-update-failed-{returncode}')
    if returncode != 0:
        r._must_succeed('both-restarted-workers-readback', worker_command(target, 'before_complete'))
    return [dict(stage='secondary-worker-update', returncode=returncode),
            r._must_succeed('root-storage-readback', commands['root_storage_readback']),
            r._bounded_status_readback(commands['status']),
            r._must_succeed('auth-preflight', commands['auth'])]


def verify_phase(target, phase):
    return [r._must_succeed('cleaner-' + phase, cleaner_command(target, phase)),
            r._must_succeed('secondary-' + phase, worker_command(target, phase))]


def final_readback(target):
    live_proof(target, pristine=False)
    verify_phase(target, 'after_complete')
    r.release.runtime_readback(json.loads(r.TARGET_FILE.read_text()), MERGE)
