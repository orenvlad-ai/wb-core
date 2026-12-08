"""Publish the receipt of the already completed PR1692 owner from exact readback."""
from __future__ import annotations

import json
import shlex
import subprocess

from ci import post_merge_release_recovery as r

RUN = r.PR1692_RUN
PROFILE = r.CLEANER_PROFILES[RUN]
PR = PROFILE['pull_request']
MERGE = PROFILE['merge_sha']
OWNER = PROFILE['operation_id']
WINDOW = 'wbc0242-0248-0250-20261208-1822'
BASELINE = 'sha256:006d7e3ce235306d537d09fa45468b37e12712e561492368e072577fe6fedbfe'
STARTED = 'sha256:eefb51586a9c2b23164275a9e8b8a0ec04b1f5843d4f575e788a5e2f7bfc6220'
ORIGINAL_RECEIPT = '1b820dc73b4a35453a6ef157dd6ba3f57eb9b6ee5526c3b4b63b9535efa4931f'
GATE_PLAN = 'e551ed94ecc183bf8fbffdabaf02ba2cf71536e803cffb450e48f01affdd8e51'
JOB_LOG = 'dd927456b3628bbddd0af64e91e3f2c902952e4c240417d2ba444e32cd3aaf44'
CODE = ('apps/search_cluster_cleaner_release_probe.py', 'apps/secondary_worker_deploy.py',
        'packages/application/business_data_deploy_protection.py',
        'packages/application/business_data_maintenance_pause.py',
        'packages/application/business_data_held_formula.py',
        'apps/change_registry_observer.py', 'packages/application/feedback_complaints_dispatch.py',
        'packages/application/search_cluster_cleaner_store.py', 'packages/application/business_data_formula_resume.py')
PRIOR_RUNNER = 'ae01504a15781f3e8302f1c67c49452acc391875'
FINGERPRINT = 'ff9abb466dd72be5d4c66ad3e209c8a943446d3bd3957e50a3f53b8cb053e6b2'
HELD_PLAN = 'sha256:9e517825e44ba3c9469dc3cd162f9e9c459a3f45265602d8d886d2f2c3938ca6'
UNIT = 'wb-core-feedbacks-auto-complaints-tick.service'
UNIT_BEFORE = '0ed8b34fcfac09b071de1820cd9e01257cdc6e15'
PREVIEW_RUN = (48172562547, 'success', 16221004249, '7d62e245b118ebdb061deaf15c68d2d690e73157c82861b6ddff456f9591a44f')
APPLY_RUN = (48172815494, 'failure', 16223347260, '2d1b5a902b74790d031a7ab6a8ed1aace22d12f24c75145cf071c150b4ecd30d')


def require(condition, reason):
    if not condition:
        raise r.RecoveryError('pr1692-' + reason)


def prove_job(raw, gate, job_name):
    require(gate == PROFILE['gate_run_id'] and job_name == 'One-shot deployed release'
            and r.digest(raw) == JOB_LOG, 'failed-job-evidence')
    log = raw.decode('utf-8-sig')
    anchors = ('{"status": "skipped_maintenance", "reason": "skipped_maintenance"}',
               'line 35, in _listener_ready', 'RuntimeError: cleaner listener not ready for before_complete',
               'line 1311, in deploy_current_checkout',
               'run_stage("readback",cleaner_precomplete_probe_command,allow_transport_reconciliation=False)',
               'subprocess.CalledProcessError: Command ')
    require(all(log.count(a) == 1 for a in anchors)
            and [log.index(a) for a in anchors] == sorted(log.index(a) for a in anchors), 'failed-stage')
    line = log.split(anchors[-1], 1)[1].splitlines()[0]
    require(all(s in line for s in (OWNER, MERGE, 'apps/search_cluster_cleaner_release_probe.py --phase before_complete',
                                     'returned non-zero exit status 1.')), 'failed-command')
    return dict(stage='cleaner-before-complete', job_name=job_name, job_log_sha256=JOB_LOG, exit_status=1)


def legacy_owners_source(target):
    return f'''
import sys
from pathlib import Path
sys.path.insert(0, {target.target_dir!r})
from packages.application.feedback_complaints_dispatch import execution_mode
from packages.application.search_cluster_cleaner_store import CleanerStore
from packages.application.search_cluster_cleaner_web import stage_e_config_path
from packages.application.storage_registry import StoreRegistry
runtime = Path({target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR']!r})
store = CleanerStore(StoreRegistry(runtime), admission_dir=stage_e_config_path().parent)
if (execution_mode(runtime) != 'legacy' or store.separated
        or store.audit_source_descriptor() != dict(owner='operational', mode='legacy')):
    raise SystemExit(40)
'''


def post_workers(target):
    phase = "after_complete"
    from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
    runtime = target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR']
    results = []
    for name, args in (
        ('cleaner', ['apps/search_cluster_cleaner_release_probe.py', '--phase', phase]),
        ('secondary', ['apps/secondary_worker_deploy.py', phase, '--operation', OWNER]),
    ):
        script = shlex.join(['/usr/bin/python3', *args, '--expected-sha', MERGE, '--runtime-dir', runtime])
        command = hosted._remote_shell_command(target, 'cd ' + shlex.quote(target.target_dir) + ' && ' + script)
        result = r._run_stage(command)
        require(result.returncode == 0, name + '-' + phase)
        value = json.loads(result.stdout)
        if name == 'cleaner':
            require(value.get('ok') is True and value.get('phase') == phase and value.get('sha') == MERGE
                    and value.get('settings_source') == 'operational' and value.get('listener') == 'auth_protected'
                    and value.get('worker') == 'maintenance',
                    'cleaner-legacy-readback')
        else:
            require(value == {'wb-core-feedbacks-complaints-worker.service': 'inactive',
                              'wb-core-search-cluster-cleaner.service': 'inactive'}, 'secondary-inactive-readback')
        results.append(dict(stage=name + '-' + phase, stdout_sha256=r.digest(result.stdout.encode())))
    return results


def claim_record(preview):
    return dict(schema=r.RECOVERY_SCHEMA, state='claimed', operation_id=preview['operation_id'],
                preview_fingerprint=preview['preview_fingerprint'], preview=preview)


def final_state(target, preview):
    before = preview['prestate']
    value = dict(before['metadata'], deployment_complete=True)
    raw = (json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':')) + '\n').encode()
    expected = dict(before, metadata=value, metadata_sha256=r.digest(raw))
    state = r.collect_prestate(target, MERGE, require_incomplete=False)
    require(before['metadata']['deployment_complete'] is False and expected == state, 'complete-readback-drift')
    return state


def artifact(client, profile):
    run_id, conclusion, artifact_id, archive_sha = profile
    run = client.get(f'/actions/runs/{run_id}')
    require((run['id'], run['head_sha'], run['head_branch'], run['event'], run['run_attempt'], run['path'],
             run['status'], run['conclusion']) == (run_id, PRIOR_RUNNER, 'main', 'workflow_dispatch', 1,
             '.github/workflows/release-recovery.yml', 'completed', conclusion)
            and all(run[key]['full_name'] == r.REPOSITORY for key in ('repository', 'head_repository')), 'artifact-run')
    entries = client.get(f'/actions/runs/{run_id}/artifacts?per_page=100')['artifacts']
    require(len(entries) == 1, 'artifact-count')
    item = entries[0]
    require((item['id'], item['name'], item['workflow_run']['id'], item['expired'], item['digest']) ==
            (artifact_id, f'release-recovery-{RUN}-{run_id}', run_id, False, 'sha256:' + archive_sha), 'artifact-identity')
    archive = client.request('GET', f'/actions/artifacts/{artifact_id}/zip', raw=True)
    require(r.digest(archive) == archive_sha, 'archive-sha')
    files = r._zip_files(archive, 'pr1692-original-recovery')
    require(set(files) == {'recovery-receipt.json'}, 'artifact-members')
    return json.loads(files['recovery-receipt.json'])


def comment(client, comment_id, marker, expected):
    # The issue-wide check independently requires the sole authenticated Actions marker.
    record = client.get(f'/issues/comments/{comment_id}')
    require(record.get('id') == comment_id and record.get('issue_url') == f'https://api.github.com/repos/{r.REPOSITORY}/issues/{PR}'
            and r._comment_payload(record['body'], marker) == expected
            and r._matching_comments(client, PR, marker) == [expected], 'original-comment')


def historical_preview(client, target):
    evidence = r.collect_evidence(client, RUN)
    original = evidence['original_receipt']
    operation = r.recovery_operation_id(RUN, original)
    preview = artifact(client, PREVIEW_RUN)
    require(preview['mode'] == 'preview' and preview['state'] == 'reviewable' and preview['release_run_id'] == RUN
            and preview['operation_id'] == operation and preview['preview_fingerprint'] == r.preview_fingerprint(preview) == FINGERPRINT
            and preview['source']['original_receipt_sha256'] == evidence['original_receipt_sha256'] == ORIGINAL_RECEIPT
            and preview['source']['gate_plan_sha256'] == evidence['gate_plan']['plan_sha256'] == GATE_PLAN
            and preview['failure'] == evidence['failure']
            and preview['target'] == dict(target_id=target.target_id, target_dir=target.target_dir, ssh_destination=target.ssh_destination),
            'reviewed-preview')
    require(artifact(client, APPLY_RUN) == dict(schema=r.RECOVERY_SCHEMA, state='ambiguous', operation_id=operation,
            source=preview['source'], preview_fingerprint=FINGERPRINT, reason='remote-readback-failed-1'), 'ambiguous-receipt')
    comment(client, 7532317942, f'<!-- {r.release.RECEIPT_MARKER} operation={OWNER} -->', original)
    comment(client, 7532797249, r._claim_marker(operation), claim_record(preview))
    return preview


def runner_proof(client, preview):
    prior = preview['runner']
    require(prior['trusted_main_sha'] == PRIOR_RUNNER and prior['target_merge_sha'] == MERGE
            and prior['intervening_release_kind'] == 'repo_only', 'historical-runner')
    current = r.prove_repo_only_descendant(client, PROFILE)
    require(current['intervening_release_kind'] == 'repo_only'
            and r._git(['merge-base', '--is-ancestor', PRIOR_RUNNER, current['trusted_main_sha']], check=False).returncode == 0
            and all(commit in current['intervening_commits'] for commit in prior['intervening_commits']),
            'trusted-descendant')
    return current


def read_held_plan(runtime, app, env, directory, prior_units_hash):
    """Run on the installed app. Return only proof identities, never raw controls."""
    from packages.application import business_data_deploy_protection as deploy
    from packages.application import business_data_formula_resume as formula
    from packages.application import business_data_maintenance_pause as pause
    actual = deploy.load(runtime)
    if not actual or (actual['phase'], actual['operation_id'], actual['expected_sha'],
                      actual['window_id'], actual['baseline_fingerprint']) != ('complete', OWNER, MERGE, WINDOW, BASELINE):
        raise RuntimeError('original terminal owner required')
    state = deploy._binding(runtime, actual)
    systemd, reader, activity = deploy._clients(runtime, env, include_activity_reader=True)
    plan = formula.preview(runtime, operation_id=OWNER, window_id=WINDOW, expected_sha=MERGE,
                           app_dir=app, unit_directory=directory, target_kind=formula.COMPLAINTS_TARGET,
                           systemd=systemd, activity_reader=activity)
    current = reader()
    units = {unit: dict(configuration=pause._unit_fingerprint(value), enabled=value['is_enabled'], active=value['is_active'])
             for unit, value in current['units'].items()}
    changes = {unit: dict(before=pause._unit_fingerprint(old), after=units[unit]['configuration'])
               for unit, old in state['baseline']['units'].items() if pause._unit_fingerprint(old) != units[unit]['configuration']}
    delta = plan['delta']
    if (plan['fingerprint'] != HELD_PLAN or plan['authority']['owner'] != actual
            or current['quiet'] is not True or current['admission']['idle'] is not True
            or current['controls'] != state['baseline']['controls'] or pause.fingerprint(units) != prior_units_hash
            or delta['unit'] != UNIT or delta['formula_delta'] is not None or delta['preceding_formula_claim'] is not None
            or changes != {UNIT: dict(before=delta['old_unit_digest'], after=delta['new_unit_digest'])}
            or deploy.load(runtime) != actual or deploy._binding(runtime, actual) != state):
        raise RuntimeError('terminal held readback drift')
    return dict(fingerprint=plan['fingerprint'], owner_fingerprint=actual['fingerprint'], delta=delta,
                metadata_sha256=plan['authority']['metadata_sha256'], main_pid=plan['authority']['registry_main_pid'])


def terminal_owner(target, preview, final):
    import inspect

    def git_sha(commit, path):
        return r.digest(subprocess.check_output(['git', 'show', f'{commit}:{path}'], cwd=r.ROOT))

    contract = {key: git_sha(MERGE, key) for key in CODE}
    units_hash = 'sha256:' + r.digest(r.canonical_bytes(preview['existing_started_owner']['units']))
    script = (f'import hashlib, json, sys\nfrom pathlib import Path\napp=Path({target.target_dir!r})\n'
              f'for path, digest in {contract!r}.items():\n'
              '    if hashlib.sha256((app/path).read_bytes()).hexdigest()!=digest: raise SystemExit(40)\n'
              + legacy_owners_source(target) + '\n'
              + '\n'.join(f'{k}={v!r}' for k,v in dict(OWNER=OWNER, MERGE=MERGE, WINDOW=WINDOW, BASELINE=BASELINE,
                                                      UNIT=UNIT, HELD_PLAN=HELD_PLAN).items()) + '\n'
              + inspect.getsource(read_held_plan) + '\n'
              + f'print(json.dumps(read_held_plan(runtime, app, Path({target.environment_file!r}), '
                f'Path({target.systemd_unit_directory!r}), {units_hash!r})))')
    proof = r._run_remote_json(target, script)
    rel = 'artifacts/registry_upload_http_entrypoint/systemd/' + UNIT
    delta = proof['delta']
    require(proof['fingerprint'] == HELD_PLAN and proof['metadata_sha256'] == final['metadata_sha256']
            and proof['main_pid'] == final['main_pid'] and delta['unit'] == UNIT
            and delta['old_fragment_sha256'] == git_sha(UNIT_BEFORE, rel) and delta['installed_fragment_sha256'] == git_sha(MERGE, rel)
            and delta['formula_delta'] is None and delta['preceding_formula_claim'] is None
            and preview['existing_started_owner']['baseline_unit_changes'] ==
                {UNIT: dict(before=delta['old_unit_digest'], after=delta['new_unit_digest'])}, 'terminal-plan')
    return proof


def terminal_readback(client, target, *, publish, fingerprint=None):
    if publish:
        require(fingerprint == FINGERPRINT, 'reviewed-fingerprint')
    preview = historical_preview(client, target)
    runner = runner_proof(client, preview)
    operation = preview['operation_id']
    final = final_state(target, preview)
    intent = dict(state='before', operation_id=operation, preview_fingerprint=FINGERPRINT, owner=OWNER,
                  metadata_sha256=final['metadata_sha256'])
    comment(client, 7532811649, r._phase_marker(operation, 'original-owner-finish'), intent)
    held = terminal_owner(target, preview, final)
    workers = post_workers(target)
    r.release.runtime_readback(json.loads(r.TARGET_FILE.read_text()), MERGE)
    require(final_state(target, preview) == final and terminal_owner(target, preview, final) == held
            and runner_proof(client, preview) == runner, 'changed-during-readback')
    receipt = dict(schema=r.RECOVERY_SCHEMA, state='complete', operation_id=operation,
        source=preview['source'], preview_fingerprint=FINGERPRINT, finance_acceptance=final['finance_pilot']['write_mode'],
        final_readback=final, worker_readbacks=preview['worker_readbacks'] + workers,
        completed_stages=preview['stages'], terminal_held_proof=held)
    marker = r._receipt_marker(operation)
    existing = r._matching_comments(client, PR, marker)
    require(existing in ([], [receipt]), 'receipt-drift')
    if not publish:
        return dict(schema=r.RECOVERY_SCHEMA, state='reviewable', mode='terminal-readback-preview', release_run_id=RUN,
                    preview_fingerprint=FINGERPRINT, operation_id=operation, runner=runner, verified_receipt=receipt)
    if not existing:
        r._publish_once(client, PR, marker, receipt)
    return receipt
