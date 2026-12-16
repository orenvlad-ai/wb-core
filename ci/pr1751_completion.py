"""Finish only the installed personal UI release from PR 1751 under the original, still held 0297 window."""
from __future__ import annotations

import inspect
import json
import subprocess

from ci import post_merge_release_recovery as r
from ci.installed_release_completion import InstalledRelease
# Same maintenance window and baseline as 1746. Keep its read-only file, formula,
# worker, 1C retirement, owner audit and timer checks with the new exact bindings.
from ci.pr1746_completion import FILES as ARCHIVE_FILES, _live
from ci.pr1748_completion import FILES as TAX_FILES

RUN = 49688804199
JOB = 153058034624
PR = 1751
MERGE = '73e2083ddd989899af935a9de704847eeec525a0'
OWNER = 'release-v3-6e0f8cadc869bf9e2a093f24eefed529'
STARTED = 'sha256:fa16a8f14a0409ffa5c8e69a3d74aef6ad2c85c222fd7f85ff3b2aee8f073c0c'
PREPARED = 'sha256:0c6b34ba1a31f2321e228212cad99e7867db9900f730ef91001f08568be2d068'
WINDOW = 'wbc-0297-20261215-1809utc'
BASELINE = 'sha256:e357eff21565a290bfde92d006818cd136b7f9fdf14363ebc6a06c3220e0d2b4'
METADATA = '75795c4442c3b9cc4870a90a5bbaf04b452e0337b10d5e12206d74aa689cc888'
JOB_LOG = 'bad94c45fcba4729a5581085dab125f572fdff0b73ef05fa0d12ce98272111f5'
GATE_PLAN = '4ba192b71e4e529c0554e98205dc275384466c3da1320bb6f0f1792658dc66d7'
OLD_EPOCH = 'wbc0069k16-reviewed-native-v1:24507925bd2df0dd6b3f3abd72e0219fbf315e09be6f48c121205980dcb06115'
EPOCH = 'wbc0069k16-reviewed-native-v1:f4613c8bc23e5f04e486e8cd9c703cf92c72d0591e270645d7e66b2b958ced05'
SOURCE = dict(schema='wb-core.release-receipt/v3', state='blocked', reason='deploy-readback-failed',
              release_kind='live_runtime', deployed_sha=None, pull_request=PR, gate_run_id=49682627880,
              base_sha='09a4a28100a65d08c405d8bc748972aeda1e2bf8',
              head_sha='77791cbd72eb2d87899b9a8fd302fbb37910c160', merge_sha=MERGE, operation_id=OWNER)
STAGES = ['canonical-runtime-readback', 'personal-ui-formula-and-held-owner-readback',
          'native-owner-finish', 'terminal-readback-and-receipt']
BINDING = dict(operation_id=OWNER, expected_sha=MERGE, window_id=WINDOW, baseline_fingerprint=BASELINE)
REMOVED = 'apps/onec_stocks_block_live_smoke.py'
CONTRACT = 'artifacts/registry_upload_http_entrypoint/input/web_vitrina_history_runtime.json'
TESTS = (
    'apps/sheet_vitrina_v1_user_config_smoke.py',
    'apps/web_vitrina_metric_settings_browser_smoke.py',
)
CHANGED = (
    'packages/adapters/templates/sheet_vitrina_v1_web_vitrina.html',
    'packages/application/personal_ui_store.py',
    'packages/application/registry_upload_db_backed_runtime.py',
    'packages/application/registry_upload_http_entrypoint.py',
)
FILES = tuple(sorted(set(ARCHIVE_FILES).union(TAX_FILES, CHANGED)))


def require(condition, reason):
    if not condition:
        raise r.RecoveryError('pr1751-' + reason)


ATTEMPTS = (
    (153056918931, 153057028415, 153057028413, 'skipped', '1d33f9b650e0dee3c06bc3554dd73c3f69a8af9ecf822be38d5c8faf869fd215'),
    (153057896382, JOB, 153058034396, 'failure', '88323d6cf5f925cc3383081e5255302e2885fe6a712d85ba6a87987c246a6c00'),
)


def verify_attempts(client, run):
    """The automatic draft route skipped both releases. Only attempt two deployed."""
    require(run.get('id') == RUN and run.get('event') == 'workflow_run' and run.get('run_attempt') == 2
            and run.get('head_sha') == SOURCE['base_sha'] and run.get('head_branch') == 'main'
            and all((run.get(k) or {}).get('full_name') == r.REPOSITORY for k in ('repository', 'head_repository')),
            'release-identity')
    for attempt, (route, deploy, repo, conclusion, route_hash) in enumerate(ATTEMPTS, 1):
        data = client.get(f'/actions/runs/{RUN}/attempts/{attempt}/jobs?per_page=100')
        jobs = data.get('jobs') or []
        require(data.get('total_count') == len(jobs) == 3 and all(
            j.get('run_id') == RUN and j.get('run_attempt') == attempt and j.get('status') == 'completed'
            and j.get('head_sha') == SOURCE['base_sha'] for j in jobs)
            and {(j.get('id'), j.get('name'), j.get('conclusion')) for j in jobs} == {
                (route, 'Route successful exact PR Gate plan', 'success'),
                (deploy, 'One-shot deployed release', conclusion),
                (repo, 'One-shot repository release', 'skipped')}, 'attempt-jobs')
        log = client.request('GET', f'/actions/jobs/{route}/logs', raw=True)
        marker = b'"reason": "draft-pr"' if attempt == 1 else b'"deploy_required": true'
        require(r.digest(log) == route_hash and marker in log
                and f"GATE_RUN_ID: {SOURCE['gate_run_id']}".encode() in log, 'route-log')


def validate_original_receipt(value):
    require(value == SOURCE, 'original-receipt')
    return dict(value)


def prove_job(raw, gate, job):
    require(gate == SOURCE['gate_run_id'] and job == 'One-shot deployed release'
            and r.digest(raw) == JOB_LOG, 'job-identity')
    text = raw.decode('utf-8-sig')
    anchors = ['"phase": "before_complete"', '"phase": "after_complete"', '"reason": "deploy-readback-failed"']
    require(all(a in text for a in anchors) and [text.index(a) for a in anchors] == sorted(text.index(a) for a in anchors)
            and OWNER in text and MERGE in text, 'job-stages')
    return dict(stage='trusted-runtime-readback-after-complete-install', job_name=job, job_id=JOB, job_log_sha256=JOB_LOG)


def evidence(client):
    result = r.collect_evidence(client, RUN)
    require(result['original_receipt'] == SOURCE and result['gate_plan']['plan_sha256'] == GATE_PLAN, 'gate-receipt-binding')
    paths = result['gate_plan']['changed_paths']
    require(sorted(paths) == sorted(TESTS + CHANGED),
            'installed-file-coverage')
    return result


def installed_hashes():
    def blob(path):
        return subprocess.check_output(['git', 'show', MERGE + ':' + path], cwd=r.ROOT)

    contract = json.loads(blob(CONTRACT))
    hashes = contract['formula_code_hashes']
    require(len(hashes) == 70 and contract['formula_epoch'] == EPOCH
            and 'wbc0069k16-reviewed-native-v1:' + r.digest(r.canonical_bytes(hashes)) == EPOCH,
            'formula-contract')
    result = {path: r.digest(blob(path)) for path in sorted(set(FILES).union(hashes))}
    require(all(result[path] == digest for path, digest in hashes.items()), 'formula-sources')
    return result


def read_state(target):
    require(target.target_id == 'wb_core_eu_hosted_runtime_active' and target.ssh_destination == 'wb-core-eu-root'
            and target.target_dir == '/opt/wb-core-runtime/app'
            and target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR'] == '/opt/wb-core-runtime/state'
            and target.environment_file == '/opt/wb-ai/.env', 'target')
    state = r.collect_prestate(target, MERGE, require_incomplete=False)
    require(state['metadata_sha256'] == METADATA, 'metadata')
    r.release.runtime_readback(json.loads(r.TARGET_FILE.read_text()), MERGE)
    code = installed_hashes()
    runtime = target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR']
    script = ('import sys, json\nfrom pathlib import Path\nsys.dont_write_bytecode = True\n'
              + f'sys.path.insert(0, {target.target_dir!r})\n' + inspect.getsource(_live)
              + f'\nprint(json.dumps(_live(Path({target.target_dir!r}), Path({runtime!r}), Path({target.environment_file!r}), '
                f'{BINDING!r}, {STARTED!r}, {PREPARED!r}, {code!r}, {REMOVED!r}, {OLD_EPOCH!r}, {EPOCH!r})))')
    live = r._run_remote_json(target, script)
    require(r.collect_prestate(target, MERGE, require_incomplete=False) == state, 'runtime-changed')
    return dict(runtime=state, live=live)


def run(client, target, mode, fingerprint_value=None):
    return InstalledRelease(RUN, SOURCE, STARTED, STAGES, {}, read_state, evidence).run(
        client, target, mode, fingerprint_value)
