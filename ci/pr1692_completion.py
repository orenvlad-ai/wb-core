"""Finish the exact PR1692 installed release under its original held owner."""
from __future__ import annotations

import json
import shlex
import subprocess

from ci import post_merge_release_recovery as r
from ci import pr1623_presync_recovery as prior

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
        'packages/application/search_cluster_cleaner_store.py')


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


def check_owner(target, phases):
    hashes = {p: r.digest(subprocess.check_output(['git', 'show', MERGE + ':' + p], cwd=r.ROOT)) for p in CODE}
    script = prior.owner_script(dict(
        **r._deploy_protection_identity(target, PROFILE), window=WINDOW, baseline=BASELINE,
        phases=phases, owner_fingerprint='', code_hashes=hashes))
    proof = r._run_remote_json(target, script + legacy_owners_source(target))
    owner = proof['owner']
    require(proof['quiet'] is True and proof['window'] == WINDOW and proof['baseline'] == BASELINE
            and owner['operation_id'] == OWNER and owner['expected_sha'] == MERGE and owner['phase'] in phases
            and (owner['phase'] == 'complete' or owner['fingerprint'] == STARTED), 'held-owner')
    return owner['phase']


def probes(target, phase, *, guard):
    from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
    require(phase in ('before_complete', 'after_complete'), 'probe-phase')
    runtime = target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR']
    results = []
    for name, args in (
        ('cleaner', ['apps/search_cluster_cleaner_release_probe.py', '--phase', phase]),
        ('secondary', ['apps/secondary_worker_deploy.py', phase, '--operation', OWNER]),
    ):
        script = shlex.join(['/usr/bin/python3', *args, '--expected-sha', MERGE, '--runtime-dir', runtime])
        command = hosted._remote_shell_command(target, 'cd ' + shlex.quote(target.target_dir) + ' && ' + script)
        if guard:
            command = r._protect_deploy_command(target, PROFILE, command)
        result = r._run_stage(command)
        require(result.returncode == 0, name + '-' + phase)
        value = json.loads(result.stdout)
        if name == 'cleaner':
            require(value.get('ok') is True and value.get('phase') == phase and value.get('sha') == MERGE
                    and value.get('settings_source') == 'operational' and value.get('listener') == 'auth_protected'
                    and value.get('worker') == ('armed' if phase == 'before_complete' else 'maintenance'),
                    'cleaner-legacy-readback')
        else:
            require(value == {'wb-core-feedbacks-complaints-worker.service': 'inactive',
                              'wb-core-search-cluster-cleaner.service': 'inactive'}, 'secondary-inactive-readback')
        results.append(dict(stage=name + '-' + phase, stdout_sha256=r.digest(result.stdout.encode())))
    return results


def extend_preview(target, preview):
    require(target.target_id == 'wb_core_eu_hosted_runtime_active', 'target')
    require(preview['source']['original_receipt_sha256'] == ORIGINAL_RECEIPT
            and preview['source']['gate_plan_sha256'] == GATE_PLAN, 'original-receipt-or-gate')
    check_owner(target, ['mutation_started'])
    require(preview['existing_started_owner']['owner']['fingerprint'] == STARTED, 'original-owner')
    preview['worker_readbacks'] = probes(target, 'before_complete', guard=True)
    index = preview['stages'].index('deployment-metadata-cas-complete')
    preview['stages'][index:index+1] = ['secondary-before-complete', 'deployment-metadata-cas-complete',
        'cleaner-after-complete', 'secondary-after-complete']
    preview['stages'].append('original-deploy-owner-finish')
    preview['forbidden_stages'].extend(['worker-update', 'resume'])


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


def conclude(client, target, preview, receipt=None):
    operation = preview['operation_id']
    final = final_state(target, preview)
    owner_phase = check_owner(target, ['mutation_started', 'complete'])
    post_workers = probes(target, 'after_complete', guard=owner_phase == 'mutation_started')
    r.release.runtime_readback(json.loads(r.TARGET_FILE.read_text()), MERGE)
    phase = r._phase_marker(operation, 'original-owner-finish')
    intent = dict(state='before', operation_id=operation, preview_fingerprint=preview['preview_fingerprint'],
                  owner=OWNER, metadata_sha256=final['metadata_sha256'])
    attempts = r._matching_comments(client, PR, phase)
    require(attempts in ([], [intent]), 'finish-claim')
    require(r.prove_repo_only_descendant(client, PROFILE) == preview['runner'], 'trusted-main-drift')
    if owner_phase == 'mutation_started':
        require(not attempts and receipt is None, 'finish-claimed-readback-only')
        r._publish_once(client, PR, phase, intent)
        check_owner(target, ['mutation_started'])
        try:
            r._finish_deploy_protection(target, PROFILE)
        except (r.RecoveryError, OSError, subprocess.SubprocessError):
            pass  # Only the original owner's terminal readback can settle this request.
    else:
        require(attempts == [intent], 'unclaimed-finish')
    check_owner(target, ['complete'])
    final_state(target, preview)
    result = dict(schema=r.RECOVERY_SCHEMA, state='complete', operation_id=operation,
                  source=preview['source'], preview_fingerprint=preview['preview_fingerprint'],
                  finance_acceptance=final['finance_pilot']['write_mode'], final_readback=final,
                  worker_readbacks=preview['worker_readbacks'] + post_workers, completed_stages=preview['stages'])
    if receipt is not None:
        require(receipt == result, 'receipt-drift')
    else:
        r._publish_once(client, PR, r._receipt_marker(operation), result)
    return result


def ambiguous(preview, error):
    return dict(schema=r.RECOVERY_SCHEMA, state='ambiguous', operation_id=preview['operation_id'],
                source=preview['source'], preview_fingerprint=preview['preview_fingerprint'],
                reason=error.reason if isinstance(error, r.RecoveryError) else type(error).__name__)


def apply(client, target, preview, fingerprint):
    operation = preview['operation_id']
    require(preview['preview_fingerprint'] == fingerprint and r.preview_fingerprint(preview) == fingerprint,
            'preview-fingerprint')
    require(not any(r._matching_comments(client, PR, marker) for marker in (
        r._claim_marker(operation), r._receipt_marker(operation), r._phase_marker(operation, 'original-owner-finish'))),
        'existing-claim')
    require(r.build_preview(client, RUN, target) == preview, 'reviewed-preview-drift')
    before = preview['prestate']
    commands = r.build_stage_commands(target, MERGE, before['metadata_sha256'], before['main_pid'], release_run_id=RUN)
    for name in ('root_storage_readback', 'status', 'auth'):
        r._must_succeed(name, commands[name])
    r._publish_once(client, PR, r._claim_marker(operation), claim_record(preview))
    try:
        require(r.build_preview(client, RUN, target) == preview, 'pre-cas-drift')
        try:
            r._run_stage(r._protect_deploy_command(target, PROFILE, commands['completion']),
                         input_text=legacy_owners_source(target) + commands['completion_input'])
        except (OSError, subprocess.SubprocessError):
            pass
        return conclude(client, target, preview)
    except Exception as exc:
        return ambiguous(preview, exc)


def existing_readback(client, target, fingerprint):
    evidence = r.collect_evidence(client, RUN)
    operation = r.recovery_operation_id(RUN, evidence['original_receipt'])
    claims = r._matching_comments(client, PR, r._claim_marker(operation))
    receipts = r._matching_comments(client, PR, r._receipt_marker(operation))
    if not claims:
        require(not receipts and not r._matching_comments(client, PR, r._phase_marker(operation, 'original-owner-finish')),
                'orphan-marker')
        return None
    require(len(claims) == 1 and len(receipts) <= 1, 'claim-count')
    preview = claims[0].get('preview', {})
    require(claims == [claim_record(preview)] and preview['operation_id'] == operation
            and preview['release_run_id'] == RUN and preview['failure'] == evidence['failure']
            and preview['source']['original_receipt_sha256'] == evidence['original_receipt_sha256'] == ORIGINAL_RECEIPT
            and preview['source']['gate_plan_sha256'] == evidence['gate_plan']['plan_sha256'] == GATE_PLAN
            and r.preview_fingerprint(preview) == preview['preview_fingerprint'] == fingerprint
            and preview['runner'] == r.prove_repo_only_descendant(client, PROFILE)
            and preview['target'] == dict(target_id=target.target_id, ssh_destination=target.ssh_destination,
                                          target_dir=target.target_dir), 'claim-binding')
    try:
        return conclude(client, target, preview, receipts[0] if receipts else None)
    except Exception as exc:
        return ambiguous(preview, exc)
