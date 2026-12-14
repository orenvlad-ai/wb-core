"""Complete the installed weighted search position formula for the single failed Release Runner #1724."""
from __future__ import annotations

import inspect
import json
import subprocess

from ci import post_merge_release_recovery as r
from ci.installed_release_completion import InstalledRelease

RUN = 49256332570
JOB = 151540680553
PR = 1724
MERGE = 'aa87d0b02a9d699d6897404c4e34978bc62112f0'
OWNER = 'release-v3-d16ad4e9dbe1b329e00aa53e3eb781a7'
STARTED = 'sha256:eac0a320b1f0d3f81693682caa36d4ba5a87561bade9185ecd4479b4fa8c7ac4'
PREPARED = 'sha256:cdad22013a5bff6ba9a83604513bd9ca30919857c10530ee9734b0901a7ecc3b'
WINDOW = 'wbc0273-position-20261214'
BASELINE = 'sha256:0cced49f3c67d3665b71e2ab9a124b1b91c5c931b9c4c1749b4233317fbc5504'
JOB_LOG = '23efbf5e835bbfff213839bbabfb19d218d305c2a931b15efe248a518f2cfe88'
GATE_PLAN = '75dd28e4049eee3238c5bdbe8c8478e87cf3e5866333fe80b3546787ab87b131'
SOURCE = dict(schema='wb-core.release-receipt/v3', state='blocked', reason='deploy-readback-failed',
              release_kind='live_runtime', deployed_sha=None, pull_request=PR, gate_run_id=49253751190,
              base_sha='dfa5cac635112de9e8d0cdbed2384f4886d6c49b',
              head_sha='4221fb29972478d3ce348f0e9ea6c285da39d531', merge_sha=MERGE, operation_id=OWNER)
STAGES = ['canonical-runtime-readback', 'weighted-formula-source-and-held-owner-readback',
          'native-owner-finish', 'terminal-readback-and-receipt']
FILES = ('packages/application/web_vitrina_weighted_position.py',
         'packages/application/web_vitrina_window_v3.py',
         'packages/application/web_vitrina_source_history_repair.py',
         'packages/application/sheet_vitrina_v1_web_vitrina.py',
         'packages/adapters/templates/sheet_vitrina_v1_web_vitrina.html',
         'artifacts/registry_upload_http_entrypoint/input/web_vitrina_history_runtime.json',
         'artifacts/registry_upload_http_entrypoint/systemd/wb-core-web-vitrina-finished-snapshot.service',
         'packages/application/business_data_formula_resume.py',
         'packages/application/business_data_deploy_protection.py',
         'packages/application/business_data_maintenance_pause.py', 'packages/application/wb_buyer_cycle_stage.py',
         'apps/secondary_worker_deploy.py', 'apps/search_cluster_cleaner_release_probe.py')
BINDING = dict(operation_id=OWNER, expected_sha=MERGE, window_id=WINDOW, baseline_fingerprint=BASELINE)


def require(condition, reason):
    if not condition:
        raise r.RecoveryError('pr1724-' + reason)


def verify_attempts(client, run):
    """The first route skipped the draft. Only the second route entered deployment."""
    require(run.get('id') == RUN and run.get('event') == 'workflow_run' and run.get('run_attempt') == 2
            and run.get('head_sha') == SOURCE['base_sha'] and run.get('head_branch') == 'main'
            and all((run.get(k) or {}).get('full_name') == r.REPOSITORY for k in ('repository', 'head_repository')),
            'release-identity')
    for attempt, expected in (
            (1, (151538832241, 151538950880, 151538952305, 'skipped')),
            (2, (151540538267, JOB, 151540678036, 'failure'))):
        route, deploy, repo, conclusion = expected
        data = client.get(f'/actions/runs/{RUN}/attempts/{attempt}/jobs?per_page=100')
        jobs = data.get('jobs') or []
        require(data.get('total_count') == len(jobs) == 3 and all(
            j.get('run_id') == RUN and j.get('run_attempt') == attempt and j.get('status') == 'completed'
            and j.get('head_sha') == SOURCE['base_sha'] for j in jobs)
            and {(j.get('id'), j.get('name'), j.get('conclusion')) for j in jobs} == {
                (route, 'Route successful exact PR Gate plan', 'success'),
                (deploy, 'One-shot deployed release', conclusion),
                (repo, 'One-shot repository release', 'skipped')}, 'attempt-jobs')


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
    from pathlib import Path

    def check(ok, reason):
        if not ok:
            raise RuntimeError('pr1724-live-' + reason)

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
    from packages.application import business_data_formula_resume as formula

    owner = deploy.load(runtime)
    check(owner and all(owner[k] == v for k, v in binding.items())
          and owner['phase'] in {'mutation_started', 'complete'}, 'original-owner')
    state = deploy._binding(runtime, owner)
    _, reader = deploy._clients(runtime, env)
    current = reader()
    check(current['quiet'] and current['admission']['idle']
          and current['controls'] == state['baseline']['controls'], 'held-controls')
    units = current['units']
    epoch = "wbc0069k16-reviewed-native-v1:8e3fddec88bc8d8e5619cd1b283137ebbb52e00e323a5e221c5254d8fccb83fd"
    delta = formula._delta(state["baseline"], current, app, Path("/etc/systemd/system"), epoch)
    check(delta["old_epoch"] == "wbc0069k16-reviewed-native-v1:504ba66858eeed1ca5632abb6fceed663e1fc8bc97d16d3d2bbcc4d25879fa19", "old-epoch")
    baseline_units = state['baseline']['units']
    check(units.keys() == baseline_units.keys() and all(
        formula._same_unit_configuration(baseline_units[unit], item, original_is_baseline=True)
        for unit, item in units.items() if unit != formula.UNIT),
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
    return dict(owner=owner, formula_delta=delta, controls=pause.fingerprint(current['controls']), buyer_policy=pause.fingerprint(policy),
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
