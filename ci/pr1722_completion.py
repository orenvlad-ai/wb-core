"""Complete the installed history cache change for the single failed Release Runner #1722."""
from __future__ import annotations

import inspect
import json
import subprocess

from ci import post_merge_release_recovery as r
from ci.installed_release_completion import InstalledRelease

RUN = 49181049944
JOB = 151293860788
PR = 1722
MERGE = 'c4d2b444f2f2a698f66f0736646d141543255736'
OWNER = 'release-v3-d513f7d5d6d86a2d5a0fafc19e8e0f33'
STARTED = 'sha256:60c27ebd77f25dd24b624f5a2941d1311b28491a2dbbfcf5e5b0fb88461585ee'
PREPARED = 'sha256:5a14548c25a09359ce4246a7f014a8252ad986c1388fe826e4f58b5edd4261d2'
WINDOW = 'wbc0272-history-pr1722-20261214'
BASELINE = 'sha256:37864855e82e591f8bb50077a21efc3ed4d84dd9a1de26757f270c345fc80ffe'
JOB_LOG = '3c99e6e4a5e5a50cbe2c383f5eb6c11b8f9430927aaaf886ce4da34360fb7642'
GATE_PLAN = 'aa69b15c83ba54ff5e0544dab3c91cb7f597a92162cf539f514498512209c6ef'
SOURCE = dict(schema='wb-core.release-receipt/v3', state='blocked', reason='deploy-readback-failed',
              release_kind='live_runtime', deployed_sha=None, pull_request=PR, gate_run_id=49180012307,
              base_sha='79439c019cdbb8553d4c6bfa99b021630153bd28',
              head_sha='dbb92a93648303a4aa2465c7b607438bdca6bf88', merge_sha=MERGE, operation_id=OWNER)
STAGES = ['canonical-runtime-readback', 'history-cache-source-and-held-owner-readback',
          'native-owner-finish', 'terminal-readback-and-receipt']
FILES = ('packages/application/web_vitrina_history_read_cache.py',
         'packages/application/web_vitrina_history_store.py',
         'packages/application/web_vitrina_history_http_read.py',
         'packages/adapters/registry_upload_http_entrypoint.py',
         'packages/application/business_data_deploy_protection.py',
         'packages/application/business_data_maintenance_pause.py', 'packages/application/wb_buyer_cycle_stage.py',
         'apps/secondary_worker_deploy.py', 'apps/search_cluster_cleaner_release_probe.py')
BINDING = dict(operation_id=OWNER, expected_sha=MERGE, window_id=WINDOW, baseline_fingerprint=BASELINE)


def require(condition, reason):
    if not condition:
        raise r.RecoveryError('pr1722-' + reason)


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
    return result


def _live(app, runtime, env, binding, started, prepared, code):
    """This function is sent verbatim to the canonical target for readback only."""
    import hashlib
    import json
    import stat

    def check(ok, reason):
        if not ok:
            raise RuntimeError('pr1722-live-' + reason)

    def verify_files():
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
    from packages.application.wb_buyer_cycle_stage import load_policy

    owner = deploy.load(runtime)
    check(owner and all(owner[k] == v for k, v in binding.items())
          and owner['phase'] in {'mutation_started', 'complete'}, 'original-owner')
    state = deploy._binding(runtime, owner)
    _, reader = deploy._clients(runtime, env)
    current = reader()
    check(current['quiet'] and current['admission']['idle']
          and current['controls'] == state['baseline']['controls'], 'held-controls')
    units = current['units']
    baseline_units = state['baseline']['units']
    check(units.keys() == baseline_units.keys() and all(
        pause._unit_fingerprint(item) == pause._unit_fingerprint(baseline_units[unit]) for unit, item in units.items()),
        'held-units')
    held = state['hold_readback']['units']
    check(held.keys() == units.keys() and all(
        (item['is_enabled'], item['is_active']) == (held[unit]['is_enabled'], held[unit]['is_active'])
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
    check(deploy.load(runtime) == owner and deploy._binding(runtime, owner) == state, 'owner-changed')
    verify_files()
    return dict(owner=owner, controls=pause.fingerprint(current['controls']), buyer_policy=pause.fingerprint(policy),
                held_units={name: [item['is_enabled'], item['is_active']] for name, item in sorted(units.items())},
                cleaner=cleaner, workers=workers, sources=code)


def read_state(target):
    require(target.target_id == 'wb_core_eu_hosted_runtime_active' and target.target_dir == '/opt/wb-core-runtime/app'
            and target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR'] == '/opt/wb-core-runtime/state'
            and target.environment_file == '/opt/wb-ai/.env', 'target')
    state = r.collect_prestate(target, MERGE, require_incomplete=False)
    r.release.runtime_readback(json.loads(r.TARGET_FILE.read_text()), MERGE)
    code = {path: r.digest(subprocess.check_output(['git', 'show', MERGE + ':' + path], cwd=r.ROOT)) for path in FILES}
    runtime = target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR']
    script = ('import sys, json\nfrom pathlib import Path\nsys.dont_write_bytecode = True\n'
              + f'sys.path.insert(0, {target.target_dir!r})\n' + inspect.getsource(_live)
              + f'\nprint(json.dumps(_live(Path({target.target_dir!r}), Path({runtime!r}), Path({target.environment_file!r}), '
                f'{BINDING!r}, {STARTED!r}, {PREPARED!r}, {code!r})))')
    live = r._run_remote_json(target, script)
    require(r.collect_prestate(target, MERGE, require_incomplete=False) == state, 'runtime-changed')
    return dict(runtime=state, live=live)


def run(client, target, mode, fingerprint_value=None):
    return InstalledRelease(RUN, SOURCE, STARTED, STAGES, {}, read_state, evidence).run(
        client, target, mode, fingerprint_value)
