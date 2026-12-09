"""Complete the installed warehouse fix for the single failed Release Runner #1699."""
from __future__ import annotations

import inspect
import json
import subprocess

from ci import post_merge_release_recovery as r
from ci.installed_release_completion import InstalledRelease

RUN = 48337684386
JOB = 148423297377
PR = 1699
MERGE = '33bdf79f80792b34863adedf179b6aa8667d9270'
OWNER = 'release-v3-738f1c4cf183b9b6d5b396c06e55ad92'
STARTED = 'sha256:3efd817829d8575637ad9740fb6aaf8c3deec6743797637e51d47816947e408d'
PREPARED = 'sha256:79254086ac63f8f6d5fdaa1f79a434ac6bd64c5bcdd688394db16c27c1b0d561'
WINDOW = 'wbc0254-overhead-release-20261209'
BASELINE = 'sha256:0adc255e69a1f7d597157620f2338298aef5b487e686fa902ccb614f2c0f11d1'
JOB_LOG = '13021d3752393ca2c7c5e006f27f8bae7cfe6be2663312e90f7f278bd7cb9b66'
GATE_PLAN = 'f3aefb2f05742f1d5523786c64758f156b8a4ed673d8839e462ce59e999c2f86'
SOURCE = dict(schema='wb-core.release-receipt/v3', state='blocked', reason='deploy-readback-failed',
              release_kind='live_runtime', deployed_sha=None, pull_request=PR, gate_run_id=48336762090,
              base_sha='0b2bd3499c415ad2fb3467f101f14e35cafbb4f5',
              head_sha='0f99cefd797ff0aa55de2197339f42767c6203bd', merge_sha=MERGE, operation_id=OWNER)
STAGES = ['canonical-runtime-readback', 'warehouse-source-and-held-owner-readback',
          'native-owner-finish', 'terminal-readback-and-receipt']
FILES = ('packages/application/operator_ff_overhead.py', 'packages/application/sku_catalog.py',
         'packages/application/business_data_deploy_protection.py',
         'packages/application/business_data_maintenance_pause.py', 'packages/application/wb_buyer_cycle_stage.py',
         'apps/secondary_worker_deploy.py', 'apps/search_cluster_cleaner_release_probe.py')
BINDING = dict(operation_id=OWNER, expected_sha=MERGE, window_id=WINDOW, baseline_fingerprint=BASELINE)


def require(condition, reason):
    if not condition:
        raise r.RecoveryError('pr1699-' + reason)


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
            raise RuntimeError('pr1699-live-' + reason)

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
