"""Read back PR 1779 after its startup timeout and finish only its exact original deploy owner."""
from __future__ import annotations

import inspect
import json
import subprocess

from ci import post_merge_release_recovery as r
from ci.installed_release_completion import InstalledRelease
from ci.pr1746_completion import CONTRACT, REMOVED, _live
from ci.runtime_readiness import wait_for_startup


PR = 1779
RUN = 50541432918
ROUTE = 155949940808
JOB = 155950096577
REPO_JOB = 155950097703
MERGE = '1a0ce40f1074bb751b54ce7cd1450e0b1385443b'
OWNER = 'release-v3-ddfec55a10b9d0bc79decd85ffab7620'
STARTED = 'sha256:03d6eb3d4f64dd15e44599d0e396b61a7b3ee4d4e60e3ae1309de55d5f1fd50e'
PREPARED = 'sha256:fb68e4a4ac8221ea566470cb4b1576cefd85cb1ce19716c951da490ec73f2cf8'
WINDOW = 'wbc-0312-cost-1779-20261219'
BASELINE = 'sha256:58a7530137829ef41c7c0e2932250061710037d9f0751ec7ef9782e2564e22b5'
METADATA = '4a0972788500ef3d1a12a2f5cd4695bc2f50f64dc1862d994f83bb34ff328d67'
JOB_LOG = '7a1b3364e790e8593d91f82ac5f275ec6c20e63130cbe783864a018f8b6367b2'
ROUTE_LOG = '638c33a5cecea08ec243a0e34f5e80039e25fb6810096f2062f680a6b32a4e0b'
GATE_PLAN = '683b100df6700fdc317328822e5cb84592d6327b9e3460857c4e3b4c5d1e958e'
OLD_EPOCH = 'wbc0069k16-reviewed-native-v1:928c870b0f68f6a1ba12d049b6cd1d9f13ae4c1b7104756c882091f24c0ab7a5'
EPOCH = 'wbc0069k16-reviewed-native-v1:7dba80c40dcd9716c9072b6f67a937edb1130ed20351bc34724c1b5356165a3f'
PID = 4029059
INVOCATION = '652b12adabee4dc18d4e7e242a33d461'
SOURCE = dict(schema='wb-core.release-receipt/v3', state='blocked', reason='deploy-startup-readback-failed',
              release_kind='live_runtime', deployed_sha=None, pull_request=PR, gate_run_id=50535992209,
              base_sha='d3d99847d8822dd50a2477e85c4ed3f3855c3352',
              head_sha='966d9f63a299ee24b08ab9dd72e23ce0a773114d', merge_sha=MERGE, operation_id=OWNER)
STAGES = ['startup-and-canonical-runtime-readback', 'installed-files-formula-and-held-owner-readback',
          'native-owner-finish', 'terminal-readback-and-receipt']
BINDING = dict(operation_id=OWNER, expected_sha=MERGE, window_id=WINDOW, baseline_fingerprint=BASELINE)
CHANGED = (
    'apps/fbo_intake_reconciliation_smoke.py',
    'apps/fbs_accounting_backdated_documents_smoke.py',
    'apps/fbs_accounting_historical_history_smoke.py',
    'apps/fbs_accounting_historical_publication_smoke.py',
    'apps/fbs_accounting_historical_revision_smoke.py',
    'apps/fbs_accounting_historical_stages_smoke.py',
    'apps/ff_pool_fbs_lifecycle_smoke.py',
    'apps/ff_pool_surfaces_browser_smoke.py',
    'apps/operator_supplier_financial_processing_smoke.py',
    'apps/operator_supplier_processing_smoke.py',
    'apps/operator_supplier_shipments_browser_smoke.py',
    'apps/operator_supplier_shipments_smoke.py',
    'apps/sheet_vitrina_v1_cycle_smoke.py',
    'apps/sku_catalog_iframe_browser_checks.py',
    'apps/supplier_ff_bank_fees_smoke.py',
    'apps/supplier_ff_checklist_browser_smoke.py',
    'apps/supplier_ff_checklist_fixture.py',
    'apps/supplier_ff_checklist_logistics_smoke.py',
    'apps/supplier_ff_checklist_smoke.py',
    'apps/supplier_financial_source_migration.py',
    'apps/supplier_financial_source_migration_smoke.py',
    'apps/supplier_payment_fee_intake_integration_smoke.py',
    'apps/vitrina_daily_sales_history_smoke.py',
    'apps/vitrina_daily_sales_smoke.py',
    'apps/warehouse_ff_acceptance_form_smoke.py',
    'apps/wb_autoanswers_activation.py',
    'apps/wb_finance_daily_smoke.py',
    'apps/web_vitrina_history_rolling14_smoke.py',
    'artifacts/registry_upload_http_entrypoint/input/web_vitrina_history_runtime.json',
    'artifacts/registry_upload_http_entrypoint/systemd/wb-core-web-vitrina-finished-snapshot.service',
    'ci/checks.json',
    'docs/modules/34_MODULE__SUPPLIER_SHIPMENTS_BLOCK.md',
    'packages/adapters/registry_upload_http_entrypoint.py',
    'packages/adapters/templates/sheet_vitrina_v1_supplier.html',
    'packages/adapters/templates/sheet_vitrina_v1_supplier_ff_checklist.js',
    'packages/application/fbo_intake_evidence.py',
    'packages/application/fbo_intake_reporting.py',
    'packages/application/ff_pool_documents.py',
    'packages/application/ff_pool_surfaces.py',
    'packages/application/operator_supplier_cost_proof.py',
    'packages/application/operator_warehouse_documents.py',
    'packages/application/registry_upload_db_backed_runtime.py',
    'packages/application/registry_upload_http_entrypoint.py',
    'packages/application/supplier_ff_bank_fees.py',
    'packages/application/supplier_ff_checklist.py',
    'packages/application/supplier_ff_checklist_bank.py',
    'packages/application/supplier_ff_checklist_logistics.py',
    'packages/application/supplier_shipments.py',
    'packages/application/vitrina_daily_sales.py',
    'packages/application/wb_finance_daily.py',
    'packages/application/web_vitrina_history_live_adapter.py',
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
        raise r.RecoveryError('pr1779-' + reason)


def verify_attempts(client, run):
    """Bind the one automatic attempt and the exact route, deploy and skipped repository job."""
    require(run.get('id') == RUN and run.get('event') == 'workflow_run'
            and type(run.get('run_attempt')) is int and run['run_attempt'] == 1
            and run.get('head_sha') == SOURCE['base_sha'] and run.get('head_branch') == 'main'
            and all((run.get(k) or {}).get('full_name') == r.REPOSITORY for k in ('repository', 'head_repository')),
            'release-identity')
    data = client.get(f'/actions/runs/{RUN}/attempts/1/jobs?per_page=100')
    jobs = data.get('jobs') or []
    require(data.get('total_count') == len(jobs) == 3 and all(
        j.get('run_id') == RUN and type(j.get('run_attempt')) is int and j['run_attempt'] == 1
        and j.get('status') == 'completed'
        and j.get('head_sha') == SOURCE['base_sha'] for j in jobs)
        and {(j.get('id'), j.get('name'), j.get('conclusion')) for j in jobs} == {
            (ROUTE, 'Route successful exact PR Gate plan', 'success'),
            (JOB, 'One-shot deployed release', 'failure'),
            (REPO_JOB, 'One-shot repository release', 'skipped')}, 'attempt-jobs')
    log = client.request('GET', f'/actions/jobs/{ROUTE}/logs', raw=True)
    require(r.digest(log) == ROUTE_LOG and b'"deploy_required": true' in log
            and f"GATE_RUN_ID: {SOURCE['gate_run_id']}".encode() in log, 'route-log')


def validate_original_receipt(value):
    require(value == SOURCE, 'original-receipt')
    return dict(value)


def prove_job(raw, gate, job):
    require(gate == SOURCE['gate_run_id'] and job == 'One-shot deployed release'
            and r.digest(raw) == JOB_LOG, 'job-identity')
    text = raw.decode('utf-8-sig')
    anchors = [f'GATE_RUN_ID: {gate}', '"phase": "before_complete"', '"phase": "after_complete"',
               '"reason": "deploy-startup-readback-failed"']
    require(all(text.count(a) == 1 for a in anchors)
            and [text.index(a) for a in anchors] == sorted(text.index(a) for a in anchors)
            and OWNER in text and MERGE in text, 'job-stages')
    return dict(stage='startup-readback-after-complete-install', job_name=job, job_id=JOB, job_log_sha256=JOB_LOG)


def evidence(client):
    proof = r.collect_evidence(client, RUN)
    plan = proof['gate_plan']
    require(proof['original_receipt'] == SOURCE and plan['plan_sha256'] == GATE_PLAN
            and len(plan['commands']) == 289, 'gate-receipt-binding')
    require(len(set(CHANGED)) == len(CHANGED) == 51 and sorted(plan['changed_paths']) == list(CHANGED),
            'installed-file-coverage')
    return proof


def installed_hashes():
    def blob(path):
        return subprocess.check_output(['git', 'show', MERGE + ':' + path], cwd=r.ROOT)

    contract = json.loads(blob(CONTRACT))
    hashes = contract['formula_code_hashes']
    require(len(hashes) == 100 and contract['formula_epoch'] == EPOCH
            and 'wbc0069k16-reviewed-native-v1:' + r.digest(r.canonical_bytes(hashes)) == EPOCH,
            'formula-contract')
    result = {path: r.digest(blob(path)) for path in sorted(set(FILES).union(hashes))}
    require(all(result[path] == digest for path, digest in hashes.items()), 'formula-sources')
    return result


def _window(runtime, live):
    """Read the exact original timer split and running process without touching either."""
    import subprocess
    from packages.application import business_data_deploy_protection as deploy
    owner = live['owner']
    state = deploy._binding(runtime, owner)
    timers = {name: unit for name, unit in state['baseline']['units'].items() if name.endswith('.timer')}
    pairs = [(unit['is_enabled'], unit['is_active']) for unit in timers.values()]
    if (len(pairs) != 18 or pairs.count(('enabled', 'active')) != 12
            or pairs.count(('disabled', 'inactive')) != 6 or deploy.load(runtime) != owner):
        raise RuntimeError('pr1779-original-timers-or-owner')
    live['original_timers'] = dict(zip(timers, pairs))
    live['registry_invocation'] = subprocess.check_output(
        ['systemctl', 'show', '--property=InvocationID', '--value', 'wb-core-registry-http.service'],
        text=True, timeout=5).strip()
    return live


def read_state(target):
    require(target.target_id == 'wb_core_eu_hosted_runtime_active' and target.ssh_destination == 'wb-core-eu-root'
            and target.target_dir == '/opt/wb-core-runtime/app'
            and target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR'] == '/opt/wb-core-runtime/state'
            and target.environment_file == '/opt/wb-ai/.env', 'target')
    state = r.collect_prestate(target, MERGE, require_incomplete=False)
    require(state['metadata_sha256'] == METADATA and state['main_pid'] == PID, 'metadata-or-process')
    code = installed_hashes()
    runtime = target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR']
    script = ('import sys, json\nfrom pathlib import Path\nsys.dont_write_bytecode = True\n'
              + f'sys.path.insert(0, {target.target_dir!r})\n' + inspect.getsource(_live) + '\n' + inspect.getsource(_window)
              + f'\nlive = _live(Path({target.target_dir!r}), Path({runtime!r}), Path({target.environment_file!r}), '
                f'{BINDING!r}, {STARTED!r}, {PREPARED!r}, {code!r}, {REMOVED!r}, {OLD_EPOCH!r}, {EPOCH!r})'
              + f'\nprint(json.dumps(_window(Path({runtime!r}), live)))')
    live = r._run_remote_json(target, script)
    owner = live['owner']
    require(live['registry_invocation'] == INVOCATION and live['file_count'] == len(code)
            and live['files_fingerprint'] == 'sha256:' + r.digest(r.canonical_bytes(code)), 'installed-readback')
    require(owner['phase'] in {'mutation_started', 'complete'}
            and all(owner.get(k) == v for k, v in BINDING.items()), 'original-owner')
    config = json.loads(r.TARGET_FILE.read_text())
    if owner['phase'] == 'mutation_started':
        require(owner['fingerprint'] == STARTED, 'started-owner')
        wait_for_startup(config, MERGE, OWNER)
    r.release.runtime_readback(config, MERGE)
    require(r.collect_prestate(target, MERGE, require_incomplete=False) == state, 'runtime-changed')
    return dict(runtime=state, live=live)


def run(client, target, mode, fingerprint_value=None):
    return InstalledRelease(RUN, SOURCE, STARTED, STAGES, {}, read_state, evidence, fresh_claim_required=True).run(
        client, target, mode, fingerprint_value)
