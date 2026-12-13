"""Complete the installed FBO cost formula for the single failed Release Runner #1716."""
from __future__ import annotations

import inspect
import json
import subprocess

from ci import post_merge_release_recovery as r
from ci.installed_release_completion import InstalledRelease

RUN = 49095075297
JOB = 151020164129
PR = 1716
MERGE = '8f5a8055cc5fdce7a340472d3b49882c20e3b1f6'
OWNER = 'release-v3-604654de043395e92b73ce594172e198'
STARTED = 'sha256:f6dd4e25e3b6f0c3c103d999dfe5feab9f31b8eabdef27d8b3a7863b107098cf'
PREPARED = 'sha256:f33476d338e157457c0a27f9ca8695bb74ce238c34eee772b26e1f95e7580d1c'
WINDOW = 'wbc0270-fbo-cost-20261213'
BASELINE = 'sha256:d3d9861ba49a902f72c7a023c72161bc9065ee0b7fd82c181ca82d54193be45c'
JOB_LOG = '8359bc9aa4c8afdfb67f4e5a516945dafe8851cd12e6d2e9a11a821a76c32739'
GATE_PLAN = '46e8ecdb4c9d2d6dc31d9cb8751e6e1d6f51ac72336a67c64d58eac749cffe51'
EPOCHS = ('wbc0069k16-reviewed-native-v1:ec0a983c9b32d7084498dfde597a0eb4407d0ac1322e5ca270fdadc3aeba60f8',
          'wbc0069k16-reviewed-native-v1:504ba66858eeed1ca5632abb6fceed663e1fc8bc97d16d3d2bbcc4d25879fa19')
SOURCE = dict(schema='wb-core.release-receipt/v3', state='blocked', reason='deploy-readback-failed',
              release_kind='live_runtime', deployed_sha=None, pull_request=PR, gate_run_id=49094998201,
              base_sha='035d8a0cc43942e75ae1b620e141c475e510c6d8',
              head_sha='8c89f9e1412348071819304eacb35e8392bc7b04', merge_sha=MERGE, operation_id=OWNER)
STAGES = ['canonical-runtime-readback', 'formula-source-and-held-owner-readback',
          'native-owner-finish', 'terminal-readback-and-receipt']
FILES = ('packages/application/vitrina_fbo_intake_cost.py', 'packages/application/warehouse_functional.py',
         'artifacts/registry_upload_http_entrypoint/input/web_vitrina_history_runtime.json',
         'artifacts/registry_upload_http_entrypoint/systemd/wb-core-web-vitrina-finished-snapshot.service',
         'packages/application/business_data_formula_resume.py',
         'packages/application/business_data_deploy_protection.py',
         'packages/application/business_data_maintenance_pause.py', 'packages/application/wb_buyer_cycle_stage.py',
         'apps/secondary_worker_deploy.py', 'apps/search_cluster_cleaner_release_probe.py')
BINDING = dict(operation_id=OWNER, expected_sha=MERGE, window_id=WINDOW, baseline_fingerprint=BASELINE)


def require(condition, reason):
    if not condition:
        raise r.RecoveryError('pr1716-' + reason)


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


def _live(app, runtime, env, binding, started, prepared, code, epochs):
    """This function is sent verbatim to the canonical target for readback only."""
    import hashlib
    import json
    import stat
    from pathlib import Path

    def check(ok, reason):
        if not ok:
            raise RuntimeError('pr1716-live-' + reason)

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
    from packages.application import business_data_formula_resume as formula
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
    # Only the installed formula pin should differ from the pre-deploy hold.
    # Use the same byte and loaded-unit checks as the separate timer restore.
    delta = formula._delta(state['baseline'], current, app, Path('/etc/systemd/system'), epochs[1])
    check((delta['old_epoch'], delta['new_epoch']) == epochs, 'formula-pins')
    check(units.keys() == baseline_units.keys() and all(
        unit == formula.UNIT or formula._same_unit_configuration(baseline_units[unit], item, original_is_baseline=True)
        for unit, item in units.items()), 'held-units')
    held = state['hold_readback']['units']
    check(all((item['is_enabled'], item['is_active']) ==
              (held[unit]['is_enabled'], held[unit]['is_active']) for unit, item in units.items()), 'held-pairs')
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
                cleaner=cleaner, workers=workers, sources=code, formula_delta=delta)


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
                f'{BINDING!r}, {STARTED!r}, {PREPARED!r}, {code!r}, {EPOCHS!r})))')
    live = r._run_remote_json(target, script)
    require(r.collect_prestate(target, MERGE, require_incomplete=False) == state, 'runtime-changed')
    return dict(runtime=state, live=live)


def run(client, target, mode, fingerprint_value=None):
    return InstalledRelease(RUN, SOURCE, STARTED, STAGES, {}, read_state, evidence).run(
        client, target, mode, fingerprint_value)
