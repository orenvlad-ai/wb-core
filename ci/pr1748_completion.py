"""Finish the installed tax calendar from PR 1748 under the original, still held 0297 window."""
from __future__ import annotations

import inspect
import json
import subprocess

from ci import post_merge_release_recovery as r
from ci.installed_release_completion import InstalledRelease
# Same maintenance window and baseline as 1746. Keep its read-only file, formula,
# worker, 1C retirement, owner audit and timer checks with the new exact bindings.
from ci.pr1746_completion import _live

RUN = 49672904667
JOB = 153002447183
PR = 1748
MERGE = 'ee32b1d76dd54da5584d1446035fc8af69830995'
OWNER = 'release-v3-56b2e4ff40f778d238993900cd917746'
STARTED = 'sha256:2b194ec3c89d4a1126c36bcc1bbf5697e70884e90a95870be6898b70758cf3df'
PREPARED = 'sha256:82cc6042c17ddff138a1df37200e5fd298d6af3932f0e460210438bada208b38'
WINDOW = 'wbc-0297-20261215-1809utc'
BASELINE = 'sha256:e357eff21565a290bfde92d006818cd136b7f9fdf14363ebc6a06c3220e0d2b4'
METADATA = 'cbe0da6801b5ad994cb6be8aa9e2b535ccde5d7db5e0c5f939e37c44a8c63380'
JOB_LOG = 'e68798f1bf2dde53d28762a6f0d66600c372705d5747c26aea5cc9335164c34c'
GATE_PLAN = 'd64e3ffa790a7381b814bb309d0f1f37e2d2cef4686eca367ddf86ff4861a4b1'
OLD_EPOCH = 'wbc0069k16-reviewed-native-v1:24507925bd2df0dd6b3f3abd72e0219fbf315e09be6f48c121205980dcb06115'
EPOCH = 'wbc0069k16-reviewed-native-v1:f4613c8bc23e5f04e486e8cd9c703cf92c72d0591e270645d7e66b2b958ced05'
SOURCE = dict(schema='wb-core.release-receipt/v3', state='blocked', reason='deploy-readback-failed',
              release_kind='live_runtime', deployed_sha=None, pull_request=PR, gate_run_id=49665543922,
              base_sha='f14b1cab320cfbed80ee75d8084dd09fa9b482b2',
              head_sha='9c6c2ff3cd7ad996dce557849a9c532814f7855c', merge_sha=MERGE, operation_id=OWNER)
STAGES = ['canonical-runtime-readback', 'tax-source-formula-and-held-owner-readback',
          'native-owner-finish', 'terminal-readback-and-receipt']
BINDING = dict(operation_id=OWNER, expected_sha=MERGE, window_id=WINDOW, baseline_fingerprint=BASELINE)
REMOVED = 'apps/onec_stocks_block_live_smoke.py'
CONTRACT = 'artifacts/registry_upload_http_entrypoint/input/web_vitrina_history_runtime.json'
CHANGED = (
    'artifacts/registry_upload_http_entrypoint/input/web_vitrina_history_runtime.json',
    'artifacts/registry_upload_http_entrypoint/nginx/public_route_allowlist.json',
    'artifacts/registry_upload_http_entrypoint/systemd/wb-core-web-vitrina-finished-snapshot.service',
    'packages/adapters/registry_upload_http_entrypoint.py',
    'packages/adapters/templates/sheet_vitrina_v1_operator.html',
    'packages/adapters/templates/sheet_vitrina_v1_operator_policy.js',
    'packages/adapters/templates/sheet_vitrina_v1_settings.html',
    'packages/application/calculation_parameters.py',
    'packages/application/calculation_parameters_v4.py',
    'packages/application/management_tax.py',
    'packages/application/operator_policy.py',
    'packages/application/operator_policy_history.py',
    'packages/application/partner_report.py',
    'packages/application/partner_report_tax.py',
    'packages/application/ready_publication.py',
    'packages/application/registry_upload_http_entrypoint.py',
    'packages/application/warehouse_fbs_material_rematerialization.py',
    'packages/application/warehouse_functional_economics_backfill.py',
    'packages/application/wb_finance_daily.py',
    'packages/application/wb_finance_weekly.py',
    'packages/application/web_vitrina_history_live_adapter.py',
    'packages/application/web_vitrina_management_history.py',
)
FILES = CHANGED + (
    'packages/application/business_data_deploy_protection.py',
    'packages/application/business_data_maintenance_pause.py',
    'packages/application/business_data_formula_resume.py',
    'packages/application/wb_buyer_cycle_stage.py',
    'apps/secondary_worker_deploy.py', 'apps/search_cluster_cleaner_release_probe.py',
    'artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json',
)


def require(condition, reason):
    if not condition:
        raise r.RecoveryError('pr1748-' + reason)


ATTEMPTS = (
    (153001500031, 153001608066, 153001609239, 'skipped', '3623344364693513b909f510d6b0ca32d38bc21159f0ddc290b5c3ab2fe95736'),
    (153002313566, JOB, 153002445743, 'failure', '84ed766a3686304dc633e0692097e00e855908911b4343767c6273d9cf0e15f6'),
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
    require({p for p in paths if p.startswith(('packages/', 'artifacts/'))} == set(CHANGED),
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
    require(target.target_id == 'wb_core_eu_hosted_runtime_active' and target.target_dir == '/opt/wb-core-runtime/app'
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
