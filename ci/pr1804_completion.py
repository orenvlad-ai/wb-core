"""Read back PR 1804 after its startup timeout and finish only its exact original deploy owner."""
from __future__ import annotations

import inspect
import json
import subprocess

from ci import post_merge_release_recovery as r
from ci.installed_release_completion import InstalledRelease
from ci.pr1746_completion import CONTRACT, REMOVED, _live
from ci.runtime_readiness import wait_for_startup


PR = 1804
RUN = 52543065964
ROUTE = 162565584210
JOB = 162565774719
REPO_JOB = 162565775920
MERGE = '34fd946456464dd0d5b042bf964de450a43badd2'
OWNER = 'release-v3-50a0c0e6953bb7ec2054e76392c057ed'
STARTED = 'sha256:ea81e462b958f67aad8f4ab15e7670b9ca71c90f88c4c9629be4f2544459924a'
PREPARED = 'sha256:73f830d5ad9cc18933dbf5556892989d4e9cadd21d469461685fc815cd6bb252'
WINDOW = 'wbc0332-1804-52534018543'
BASELINE = 'sha256:2817f5840ac87da3bb191d560d0e44db5fbed5c877593a7d943a26f6a6052ee2'
METADATA = '7d5465174730ac019c6b183165b56646943eb64df3f832f4a552fac4b95158ac'
JOB_LOG = '0942340049e7bc726c71e8887267d436e4479b0fd18fc89f99335f3d48e7bfc6'
ROUTE_LOG = '7a8eb9cc8a9897010a0528ff3ddcc5e3917c963b86aeddf5c95c02a15d7c3927'
GATE_PLAN = '8db22dc57f4701edb5a2c9e2702fd6b8a17e5056ad0ecd7fc0e16e276b602af0'
OLD_EPOCH = 'wbc0069k16-reviewed-native-v1:01ad4517f5ebf1d85ec442991ea11ae31cdf5ad4d7037fd71b05168cf208fa72'
EPOCH = 'wbc0069k16-reviewed-native-v1:b9aa465e393b27eaa7f8cf800437a9dff335eafd7f89cf98ea759fad8187ce41'
PID = 1452160
INVOCATION = '37dffa4aed294d138fad301ad7501ec1'
SOURCE = dict(schema='wb-core.release-receipt/v3', state='blocked', reason='deploy-startup-readback-failed',
              release_kind='live_runtime', deployed_sha=None, pull_request=PR, gate_run_id=52534018543,
              base_sha='23cea17f11269286ac43e8ff8e565e510cdab087',
              head_sha='1a9e84ea6a0f46ed74b7cb57551ed82b04756f49', merge_sha=MERGE, operation_id=OWNER)
STAGES = ['startup-and-canonical-runtime-readback', 'installed-files-formula-and-held-owner-readback',
          'native-owner-finish', 'terminal-readback-and-receipt']
BINDING = dict(operation_id=OWNER, expected_sha=MERGE, window_id=WINDOW, baseline_fingerprint=BASELINE)
CHANGED = (
    'apps/day_cycle_recovery_smoke.py',
    'apps/historical_receipt_completion_smoke.py',
    'apps/sheet_vitrina_v1_cycle_smoke.py',
    'apps/vitrina_daily_sales_history_smoke.py',
    'apps/vitrina_daily_sales_smoke.py',
    'apps/web_vitrina_history_rolling14_smoke.py',
    'artifacts/registry_upload_http_entrypoint/input/web_vitrina_history_runtime.json',
    'artifacts/registry_upload_http_entrypoint/systemd/wb-core-web-vitrina-finished-snapshot.service',
    'packages/application/historical_receipt_completion.py',
    'packages/application/operator_supplier_history_cycle_material.py',
    'packages/application/registry_upload_http_entrypoint.py',
    'packages/application/sheet_vitrina_v1_cycle.py',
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
        raise r.RecoveryError('pr1804-' + reason)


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
            and len(plan['commands']) == 221, 'gate-receipt-binding')
    require(len(set(CHANGED)) == len(CHANGED) == 15 and sorted(plan['changed_paths']) == list(CHANGED),
            'installed-file-coverage')
    return proof


def installed_hashes():
    def blob(path):
        return subprocess.check_output(['git', 'show', MERGE + ':' + path], cwd=r.ROOT)

    contract = json.loads(blob(CONTRACT))
    hashes = contract['formula_code_hashes']
    require(len(hashes) == 105 and contract['formula_epoch'] == EPOCH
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
        raise RuntimeError('pr1804-original-timers-or-owner')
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
