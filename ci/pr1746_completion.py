"""Finish only the already installed 1C retirement from PR 1746 under its original hold."""
from __future__ import annotations

import inspect
import json
import subprocess

from ci import post_merge_release_recovery as r
from ci.installed_release_completion import InstalledRelease

RUN = 49627555498
JOB = 152839684988
PR = 1746
MERGE = 'af0fa71d362e6df5cefec2b4c832d44094b75a8c'
OWNER = 'release-v3-310cdf1e99cb43e43dcd2763590381b7'
STARTED = 'sha256:c9f4e1c33fb24a0ec3b9f07b380ae81b38b10677699aefb37dca2c49d47dbc28'
PREPARED = 'sha256:d1a127f9b21bca4854660a0058123f03ab576293702d961062a2d4123b0fc6d6'
WINDOW = 'wbc-0297-20261215-1809utc'
BASELINE = 'sha256:e357eff21565a290bfde92d006818cd136b7f9fdf14363ebc6a06c3220e0d2b4'
METADATA = '262da45b97077221ace100af753a4f2fe22dca75e8be2e264492b38db739ccaa'
JOB_LOG = 'f351dc960abc31a201032804668b653482bbf045f7fdbde08c690ddcddcea766'
GATE_PLAN = '54ae80e0755800ef2f1458939c77d93a442e41d274ece9dfb145da91c60a5e40'
OLD_EPOCH = 'wbc0069k16-reviewed-native-v1:24507925bd2df0dd6b3f3abd72e0219fbf315e09be6f48c121205980dcb06115'
EPOCH = 'wbc0069k16-reviewed-native-v1:c515cdb13832ef896bfbda02ffb4fb06f74b9d6cf523bcff49bfc8a7fce073e0'
SOURCE = dict(schema='wb-core.release-receipt/v3', state='blocked', reason='deploy-readback-failed',
              release_kind='live_runtime', deployed_sha=None, pull_request=PR, gate_run_id=49616933858,
              base_sha='7a5eac2f6199cef5a50e7d6866a2fa9b72f76ee0',
              head_sha='6c45da6c37a402aae172e4925237b80ce2cfc3d0', merge_sha=MERGE, operation_id=OWNER)
STAGES = ['canonical-runtime-readback', 'onec-source-formula-and-held-owner-readback',
          'native-owner-finish', 'terminal-readback-and-receipt']
BINDING = dict(operation_id=OWNER, expected_sha=MERGE, window_id=WINDOW, baseline_fingerprint=BASELINE)
REMOVED = 'apps/onec_stocks_block_live_smoke.py'
CONTRACT = 'artifacts/registry_upload_http_entrypoint/input/web_vitrina_history_runtime.json'
CHANGED = (
    CONTRACT,
    'artifacts/registry_upload_http_entrypoint/systemd/wb-core-web-vitrina-finished-snapshot.service',
    'packages/adapters/onec_stocks_block.py',
    'packages/adapters/templates/sheet_vitrina_v1_operator.html',
    'packages/application/canonical_cost_engine.py',
    'packages/application/factory_order_supply.py',
    'packages/application/onec_archive.py',
    'packages/application/our_wb_costs.py',
    'packages/application/ready_publication.py',
    'packages/application/registry_upload_db_backed_runtime.py',
    'packages/application/registry_upload_http_entrypoint.py',
    'packages/application/sheet_vitrina_v1_closed_backlog.py',
    'packages/application/sheet_vitrina_v1_health.py',
    'packages/application/sheet_vitrina_v1_live_plan.py',
    'packages/application/sheet_vitrina_v1_onec_stocks.py',
    'packages/application/sheet_vitrina_v1_source_groups.py',
    'packages/application/sheet_vitrina_v1_temporal_policy.py',
    'packages/application/stock_ff_onec_source.py',
    'packages/application/wb_regional_supply.py',
    'packages/application/webcore_data_mcp.py',
    'packages/application/webcore_ops_diagnostics.py',
    'packages/contracts/factory_order_supply.py',
    'packages/contracts/wb_regional_supply.py',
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
        raise r.RecoveryError('pr1746-' + reason)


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
    require(REMOVED in paths and {p for p in paths if p.startswith(('packages/', 'artifacts/'))} == set(CHANGED),
            'installed-file-coverage')
    return result


def installed_hashes():
    def blob(path):
        return subprocess.check_output(['git', 'show', MERGE + ':' + path], cwd=r.ROOT)

    contract = json.loads(blob(CONTRACT))
    hashes = contract['formula_code_hashes']
    require(len(hashes) == 69 and contract['formula_epoch'] == EPOCH
            and 'wbc0069k16-reviewed-native-v1:' + r.digest(r.canonical_bytes(hashes)) == EPOCH,
            'formula-contract')
    result = {path: r.digest(blob(path)) for path in sorted(set(FILES).union(hashes))}
    require(all(result[path] == digest for path, digest in hashes.items()), 'formula-sources')
    return result


def _live(app, runtime, env, binding, started, prepared, code, removed, old_epoch, epoch):
    """This function is sent verbatim to the canonical target for readback only."""
    import hashlib
    import json
    import stat
    from pathlib import Path

    def check(ok, reason):
        if not ok:
            raise RuntimeError('pr1746-live-' + reason)

    def verify_files():
        check(not (app / removed).exists() and not (app / removed).is_symlink(), 'live-adapter-command')
        for relative, digest in code.items():
            path = app / relative
            info = path.lstat()
            check(path.resolve(strict=True) == path and stat.S_ISREG(info.st_mode) and info.st_uid == 0
                  and not info.st_mode & 0o022 and hashlib.sha256(path.read_bytes()).hexdigest() == digest,
                  'installed-source')

    verify_files()
    from apps.search_cluster_cleaner_release_probe import check as check_cleaner
    from apps.secondary_worker_deploy import reconcile
    from packages.application import business_data_deploy_protection as deploy
    from packages.application import business_data_maintenance_pause as pause
    from packages.application import business_data_formula_resume as formula
    from packages.application.wb_buyer_cycle_stage import load_policy

    owner = deploy.load(runtime)
    check(owner and all(owner[k] == v for k, v in binding.items())
          and owner['phase'] in {'mutation_started', 'complete'}, 'original-owner')
    state = deploy._binding(runtime, owner)
    _, reader = deploy._clients(runtime, env)
    current = reader()
    check(current['quiet'] and current['admission']['ready'] and current['admission']['idle']
          and current['controls'] == state['baseline']['controls'], 'held-controls')
    units = current['units']
    baseline_units = state['baseline']['units']
    check(units.keys() == baseline_units.keys() and all(
        formula._same_unit_configuration(baseline_units[name], unit, original_is_baseline=True)
        for name, unit in units.items() if name != formula.UNIT), 'held-units')
    # The owner is still started. Check the native one-pin proof without resuming or fabricating a completed owner.
    delta = formula._delta(state['baseline'], current, app, Path('/etc/systemd/system'), epoch)
    check(delta['old_epoch'] == old_epoch and delta['new_epoch'] == epoch, 'formula-delta')
    held = state['hold_readback']['units']
    check(held.keys() == units.keys() and all(
        (item['is_enabled'], item['is_active']) == (held[unit]['is_enabled'], held[unit]['is_active'])
        and (not unit.endswith('.timer') or (item['is_enabled'], item['is_active']) == ('disabled', 'inactive'))
        for unit, item in units.items()), 'held-pairs')
    audit = [json.loads(line) for line in (runtime / pause.AUDIT_FILENAME).read_text().splitlines() if line.strip()]
    events = [row for row in audit if row.get('operation_id') == binding['operation_id']]
    sequence = [('deploy_prepared', prepared, ''), ('deploy_mutation_started', started, binding['expected_sha'])]
    if owner['phase'] == 'complete':
        sequence.append(('deploy_complete', owner['fingerprint'], binding['expected_sha']))
    check([(row['event'], row['fingerprint'], row['expected_sha']) for row in events] == sequence
          and events[-1]['fingerprint'] == owner['fingerprint']
          and all(row['window_id'] == binding['window_id'] for row in events), 'owner-audit')
    policy = load_policy(runtime)
    check(policy['mode'] == 'cycle' and policy['budget_seconds'] == 2400 and policy['reserve_seconds'] == 9600,
          'buyer-policy')
    sha = binding['expected_sha']
    cleaner = check_cleaner(phase='after_complete', expected_sha=sha, runtime_dir=runtime, app_dir=app)
    check(cleaner['ok'] and cleaner['settings_source'] == 'dedicated' and cleaner['worker'] == 'maintenance',
          'cleaner')
    workers = reconcile(runtime, binding['operation_id'], sha, action='after_complete', app_dir=app)
    check(len(workers) == 2 and all(isinstance(v, dict) and v.get('sha') == sha for v in workers.values()),
          'secondary-workers')
    check(deploy.load(runtime) == owner and deploy._binding(runtime, owner) == state, 'owner-changed')
    verify_files()
    return dict(owner=owner, controls=pause.fingerprint(current['controls']), buyer_policy=pause.fingerprint(policy),
                held_units={name: [item['is_enabled'], item['is_active']] for name, item in sorted(units.items())},
                cleaner=cleaner, workers=workers, formula_delta=delta, file_count=len(code),
                files_fingerprint=pause.fingerprint(code), live_command_absent=True)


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
