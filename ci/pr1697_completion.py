"""Exact completion of PR1697 after the trusted final runtime read failed.

All deploy stages already completed. This profile may only read the installed
release, finish its native owner idempotently, and publish a separate receipt.
"""
from __future__ import annotations

import inspect
import json
import subprocess

from ci import post_merge_release_recovery as r

RUN = 48292555958
JOB = 148263705718
PR = 1697
MERGE = '69d9b9a1080e82009516d65a1f45878fa15af2eb'
OWNER = 'release-v3-292c97879c445417030f6512f9f03f55'
STARTED = 'sha256:b667b72d9288d9a1030da1f5d2f405d8165ba9b6290d090043582d23324feeac'
WINDOW = 'wbc0242-module-review-20261209-0947'
BASELINE = 'sha256:c501b719718cdf0b94644f326c02534a66e09d205e3a4eff7bf28c5c9fbfd714'
JOB_LOG = '67a49a7297c338fc68b33548009cdc0ae2389b67da8113d666a25ce4806bfcd7'
GATE_PLAN = '3d11c0d9b7fac22fb37dec836a882c5de8f93aa49eb79737199c76ba4affe57a'
SOURCE = dict(schema='wb-core.release-receipt/v3', state='blocked', reason='deploy-readback-failed',
    release_kind='live_runtime', deployed_sha=None, pull_request=PR, gate_run_id=48290474266,
    base_sha='c53771dd546cc3e161028817da900f8783fec6be', head_sha='23ec0cf8079a1eaf8798dfd7d0dee2a21c9bb693',
    merge_sha=MERGE, operation_id=OWNER)
ORIGINAL = dict(release_run_id=48282719392, gate_run_id=48282159814,
    merge_sha=SOURCE['base_sha'], operation_id='release-v3-39d9a6972b8f62bdcc790546abf95743',
    prepared_fingerprint='sha256:be3bee8a202154a561c37c18d68f90407fa971f7c61de62db478a6f19f1d5a3f',
    cancelled_fingerprint='sha256:c69a907e0cf49134d169cfba073aa5c95129faf4ad0b169f69f67c5d8e171989')
STAGES = ['canonical-runtime-readback', 'complete-markers-services-finance-readback',
    'fresh-storage-and-authoritative-owner-readback', 'native-owner-finish', 'terminal-readback-and-receipt']


def require(condition, reason):
    if not condition:
        raise r.RecoveryError('pr1697-' + reason)


def validate_original_receipt(value):
    require(value == SOURCE, 'original-receipt')
    return dict(value)


def prove_job(raw, gate, job):
    require(gate == SOURCE['gate_run_id'] and job == 'One-shot deployed release'
            and r.digest(raw) == JOB_LOG, 'job-identity')
    # The immutable job includes successful before/after-complete cleaner
    # evidence and canonical adapter success before the final Runner refusal.
    text = raw.decode('utf-8-sig')
    anchors = ('"phase": "before_complete"', '"phase": "after_complete"',
               '"reason": "deploy-readback-failed"')
    require(all(anchor in text for anchor in anchors)
            and [text.index(anchor) for anchor in anchors] == sorted(text.index(anchor) for anchor in anchors)
            and OWNER in text and MERGE in text, 'job-stages')
    return dict(stage='trusted-runtime-readback-after-complete-install', job_name=job,
                job_id=JOB, job_log_sha256=JOB_LOG)


def evidence(client):
    result = r.collect_evidence(client, RUN)
    require(result['original_receipt'] == SOURCE and result['gate_plan']['plan_sha256'] == GATE_PLAN,
            'gate-receipt-binding')
    return result


def _live(runtime, app, env, code):
    """Installed-code reads only; no CLI journal or persistent status output."""
    import hashlib
    import json
    import stat
    from pathlib import Path

    def require(value, reason):
        if not value:
            raise RuntimeError('pr1697-live-' + reason)

    def sources():
        for relative, digest in code.items():
            path = app / relative
            value = path.lstat()
            require(path.resolve(strict=True) == path and stat.S_ISREG(value.st_mode)
                    and value.st_uid == 0 and not value.st_mode & 0o022
                    and hashlib.sha256(path.read_bytes()).hexdigest() == digest, 'source')

    sources()
    from packages.application import business_data_deploy_protection as deploy
    from packages.application import business_data_maintenance_pause as pause
    from packages.application import business_data_schedule_profile as schedule
    from packages.application.root_storage_policy import load_policy, collect_root_storage_status
    from packages.application.search_cluster_cleaner_storage_registration import registered_cleaner_store
    from packages.application.search_cluster_cleaner_store import CleanerStore
    from packages.application.storage_registry import StoreRegistry
    from packages.application.wb_buyer_cycle_stage import load_policy as buyer_policy
    from apps.search_cluster_cleaner_release_probe import check as cleaner_check
    from apps.secondary_worker_deploy import reconcile as secondary_check

    owner = deploy.load(runtime)
    require(owner is not None and owner['phase'] in {'mutation_started', 'complete'}
            and owner['operation_id'] == OWNER and owner['expected_sha'] == MERGE
            and owner['window_id'] == WINDOW and owner['baseline_fingerprint'] == BASELINE, 'owner')
    if owner['phase'] == 'mutation_started':
        require(owner['fingerprint'] == STARTED, 'started-owner')
    state = deploy._binding(runtime, owner)
    _, reader = deploy._clients(runtime, env)
    current = reader()
    require(current.get('quiet') is True and current['admission']['idle'] is True
            and current['controls'] == state['baseline']['controls'], 'quiet-controls')
    units = {unit: dict(configuration=pause._unit_fingerprint(value), enabled=value['is_enabled'], active=value['is_active'])
             for unit, value in sorted(current['units'].items())}
    require(units.keys() == state['baseline']['units'].keys()
            and all(value['configuration'] == pause._unit_fingerprint(state['baseline']['units'][unit])
                    for unit, value in units.items()), 'held-unit-source')
    cancelled = schedule.read_private(runtime / ('.business-data-held-cancel-' + ORIGINAL['operation_id'] + '.json'))
    schedule.signed(cancelled, 'held_deploy_legacy_cancellation_v1')
    require(set(cancelled) == {'schema_version', 'owner', 'fingerprint'}, 'cancellation-fields')
    old = cancelled['owner']
    require(old['phase'] == 'cancelled' and old['operation_id'] == ORIGINAL['operation_id']
            and old['expected_sha'] == '' and old['fingerprint'] == ORIGINAL['cancelled_fingerprint']
            and old['fingerprint'] == deploy._fingerprint(old)
            and old['window_id'] == WINDOW and old['baseline_fingerprint'] == BASELINE, 'original-cancellation')
    audit = [json.loads(line) for line in (runtime / pause.AUDIT_FILENAME).read_text().splitlines() if line.strip()]
    prior = [row for row in audit if row.get('operation_id') == ORIGINAL['operation_id']]
    require([row['event'] for row in prior] == ['deploy_prepared', 'deploy_cancelled']
            and [row['fingerprint'] for row in prior] == [ORIGINAL['prepared_fingerprint'], ORIGINAL['cancelled_fingerprint']]
            and all(row['expected_sha'] == '' and row['window_id'] == WINDOW for row in prior), 'original-audit')
    events = [row for row in audit if row.get('operation_id') == OWNER]
    require([row['event'] for row in events] == ['deploy_prepared', 'deploy_mutation_started'] +
            (['deploy_complete'] if owner['phase'] == 'complete' else [])
            and events[1]['fingerprint'] == STARTED and events[-1]['fingerprint'] == owner['fingerprint']
            and all(row['window_id'] == WINDOW for row in events), 'owner-audit')
    policy = buyer_policy(runtime)
    require(policy['mode'] == 'legacy' and policy['budget_seconds'] == 2400
            and policy['reserve_seconds'] == 9600, 'buyer-owner-preserved')
    disk = collect_root_storage_status(policy=load_policy())
    require(disk['policy_sha256'] == 'sha256:3bf98ced418bf7432c148b42c099dbfd3bedacce6247a463330e177e16ccd937'
            and not disk['alerts'] and not disk['unregistered_large_root_files']
            and disk['storage_registry']['ok'] is True, 'fresh-storage')
    roles = disk['storage_registry']['roles']
    require(set(roles) == {'root', 'backup', 'generation', 'warehouse_backup'}
            and all(row['identity_ok'] and not row['reserve_breached']
                    and row['required_reserve_bytes'] >= 0 and row['available_bytes'] >= row['required_reserve_bytes']
                    for row in roles.values()), 'fresh-storage-roles')
    admission = Path('/var/lib/wb-core/search-cluster-cleaner-admission')
    store = CleanerStore(StoreRegistry(runtime), admission_dir=admission)
    selected = store.path
    require(registered_cleaner_store(selected, runtime=runtime, admission_dir=admission), 'authoritative-cleaner')
    identity = selected.stat()
    require(selected.name == 'cleaner-shadow-3d4fce612d89478187d4a4f80d5fbe12.sqlite3'
            and (identity.st_dev, identity.st_ino, identity.st_size) == (2049, 880491, 960126976), 'cleaner-inode')
    selected_rows = [row for row in disk['large_root_files'] if row.get('path') == str(selected)]
    require(len(selected_rows) == 1 and selected_rows[0]['registered'] is True
            and selected_rows[0]['owner'] == 'search_cluster_cleaner_active_store'
            and selected_rows[0]['classification'] == 'essential_bounded_business_writer'
            and (selected_rows[0]['device'], selected_rows[0]['inode'], selected_rows[0]['size_bytes'])
                == (identity.st_dev, identity.st_ino, identity.st_size), 'cleaner-inventory')
    wal = Path(str(selected) + '-wal')
    require(not wal.is_symlink() and (not wal.exists() or wal.stat().st_size == 0), 'cleaner-pending-wal')
    cleaner = cleaner_check(phase='after_complete', expected_sha=MERGE, runtime_dir=runtime, app_dir=app)
    require(cleaner['ok'] and cleaner['settings_source'] == 'dedicated' and cleaner['worker'] == 'maintenance', 'cleaner-readiness')
    workers = secondary_check(runtime, OWNER, MERGE, action='after_complete', app_dir=app)
    after = selected.stat()
    require((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            == (identity.st_dev, identity.st_ino, identity.st_size, identity.st_mtime_ns)
            and not wal.is_symlink() and (not wal.exists() or wal.stat().st_size == 0), 'cleaner-changed')
    require(deploy.load(runtime) == owner and deploy._binding(runtime, owner) == state, 'owner-changed')
    sources()
    return dict(owner=owner, cancellation_fingerprint=cancelled['fingerprint'], units=units,
                controls=current['controls'], buyer_policy=policy, cleaner=cleaner, workers=workers,
                storage=dict(policy_sha256=disk['policy_sha256'], selected_device=identity.st_dev,
                    selected_inode=identity.st_ino, selected_size_bytes=identity.st_size, selected_wal_bytes=0,
                    selected_owner='search_cluster_cleaner_active_store',
                    roles={role: dict(identity_ok=True, reserve_mode=value['reserve_mode']) for role, value in roles.items()}),
                source_hashes=code)


def _code_hashes():
    from apps.cleaner_storage_presync_transition import PACKAGE_PATHS, NATIVE_PATHS
    paths = set(PACKAGE_PATHS) | set(NATIVE_PATHS) | {
        'apps/search_cluster_cleaner_release_probe.py', 'apps/secondary_worker_deploy.py',
        'packages/application/feedback_complaints_dispatch.py', 'packages/application/secondary_worker_release.py',
        'packages/application/wb_buyer_cycle_stage.py', 'ci/loopback_listener_proof.py',
        'artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json'}
    return {path: r.digest(subprocess.check_output(['git', 'show', MERGE + ':' + path], cwd=r.ROOT)) for path in sorted(paths)}


def read_state(target):
    require(target.target_id == 'wb_core_eu_hosted_runtime_active'
            and target.target_dir == '/opt/wb-core-runtime/app'
            and target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR'] == '/opt/wb-core-runtime/state', 'target')
    runtime = r.collect_prestate(target, MERGE, require_incomplete=False)
    # The exact canonical external probe must really pass in this GitHub run.
    r.release.runtime_readback(json.loads(r.TARGET_FILE.read_text()), MERGE)
    script = ('import json, sys\nsys.dont_write_bytecode=True\nfrom pathlib import Path\n' + f'sys.path.insert(0,{target.target_dir!r})\n'
        + '\n'.join(f'{key}={value!r}' for key, value in dict(OWNER=OWNER, MERGE=MERGE, STARTED=STARTED,
            WINDOW=WINDOW, BASELINE=BASELINE, ORIGINAL=ORIGINAL).items()) + '\n' + inspect.getsource(_live)
        + f'\nprint(json.dumps(_live(Path({target.runtime_env["REGISTRY_UPLOAD_RUNTIME_DIR"]!r}), '
          f'Path({target.target_dir!r}), Path({target.environment_file!r}), {_code_hashes()!r}), sort_keys=True))')
    live = r._run_remote_json(target, script)
    require(runtime == r.collect_prestate(target, MERGE, require_incomplete=False), 'runtime-changed-during-readback')
    return dict(runtime=runtime, live=live)


def stable_state(state):
    live = dict(state['live'])
    owner = live.pop('owner')
    live['owner_identity'] = {key: owner[key] for key in ('operation_id', 'expected_sha', 'window_id', 'baseline_fingerprint')}
    return dict(runtime=state['runtime'], live=live)


def fingerprint(preview):
    return r.digest(r.canonical_bytes({key: value for key, value in preview.items() if key != 'preview_fingerprint'}))


def completion_receipt(operation, preview_fingerprint, final, runner):
    return dict(schema=r.RECOVERY_SCHEMA, state='complete', operation_id=operation, source=SOURCE,
        original_cancelled_release=ORIGINAL, preview_fingerprint=preview_fingerprint, deployed_sha=MERGE,
        completed_stages=STAGES, final_readback=final, runner=runner)


def preview(client, target):
    proof = evidence(client)
    runner = r.prove_repo_only_descendant(client, SOURCE)
    state = read_state(target)
    require(state['live']['owner']['phase'] == 'mutation_started', 'initial-owner-not-started')
    value = dict(schema=r.RECOVERY_SCHEMA, mode='preview', state='reviewable', release_run_id=RUN,
        operation_id=r.recovery_operation_id(RUN, SOURCE), source=SOURCE, original_cancelled_release=ORIGINAL,
        failure=proof['failure'], runner=runner, prestate=state, stages=STAGES,
        forbidden_stages=['merge', 'sync', 'metadata-cas', 'restart', 'activation', 'business-write', 'owner-switch', 'resume'])
    value['preview_fingerprint'] = fingerprint(value)
    return value


def run(client, target, mode, fingerprint_value=None):
    require(mode in {'preview', 'apply'}, 'mode')
    evidence(client)
    operation = r.recovery_operation_id(RUN, SOURCE)
    claims = r._matching_comments(client, PR, r._claim_marker(operation))
    receipts = r._matching_comments(client, PR, r._receipt_marker(operation))
    intent_marker = r._phase_marker(operation, 'native-owner-finish')
    intents = r._matching_comments(client, PR, intent_marker)
    if not claims:
        require(not receipts and not intents, 'orphan-receipt-or-intent')
        value = preview(client, target)
        if mode == 'preview':
            return value
        require(value['preview_fingerprint'] == fingerprint_value, 'preview-fingerprint')
        claim = dict(schema=r.RECOVERY_SCHEMA, state='claimed', operation_id=operation,
            source=SOURCE, preview_fingerprint=fingerprint_value, preview=value)
        r._publish_once(client, PR, r._claim_marker(operation), claim)
    else:
        require(len(claims) == 1 and claims[0].get('schema') == r.RECOVERY_SCHEMA
                and claims[0].get('state') == 'claimed' and claims[0].get('source') == SOURCE
                and claims[0].get('operation_id') == operation, 'existing-claim')
        claim = claims[0]
        value = claim['preview']
        require(value.get('source') == SOURCE and value.get('original_cancelled_release') == ORIGINAL
                and value.get('release_run_id') == RUN and value.get('operation_id') == operation
                and fingerprint(value) == value.get('preview_fingerprint') == claim['preview_fingerprint'], 'retained-preview')
        if mode == 'apply':
            require(fingerprint_value == claim['preview_fingerprint'], 'existing-fingerprint')
    runner = r.prove_repo_only_descendant(client, SOURCE)
    require(runner == value['runner'], 'runner-drift')
    current = read_state(target)
    require(stable_state(current) == stable_state(value['prestate']), 'prestate-drift')
    intent = dict(schema=r.RECOVERY_SCHEMA, state='before', operation_id=operation,
        preview_fingerprint=claim['preview_fingerprint'], original_operation_id=OWNER,
        expected_sha=MERGE, started_owner_fingerprint=STARTED,
        metadata_sha256=value['prestate']['runtime']['metadata_sha256'])
    require(intents in ([], [intent]), 'finish-intent-conflict')
    if receipts:
        require(intents == [intent] and len(receipts) == 1
                and current['live']['owner']['phase'] == 'complete'
                and receipts[0] == completion_receipt(operation, claim['preview_fingerprint'], current, runner), 'existing-receipt')
        if mode == 'preview':
            return dict(value, mode='existing-complete-readback-preview', current_owner_phase='complete')
        return dict(receipts[0], fresh_readback=current)
    if mode == 'preview':
        return dict(value, mode='existing-claim-readback-preview', current_owner_phase=current['live']['owner']['phase'])
    # A durable intent permits only this first submit. A crash before submit or
    # lost response with a still-started owner remains readback-only forever.
    if current['live']['owner']['phase'] != 'complete':
        if intents:
            return dict(schema=r.RECOVERY_SCHEMA, state='ambiguous', operation_id=operation,
                source=SOURCE, preview_fingerprint=fingerprint_value,
                reason='existing-finish-intent-readback-only', recovery='readback-only')
        r._publish_once(client, PR, intent_marker, intent)
        try:
            r._finish_deploy_protection(target, SOURCE)
        except Exception:
            settled = read_state(target)
            if settled['live']['owner']['phase'] != 'complete':
                return dict(schema=r.RECOVERY_SCHEMA, state='ambiguous', operation_id=operation,
                    source=SOURCE, preview_fingerprint=fingerprint_value, reason='native-finish-unconfirmed', recovery='readback-only')
    else:
        require(intents == [intent], 'complete-owner-without-finish-intent')
    final = read_state(target)
    require(final['live']['owner']['phase'] == 'complete'
            and stable_state(final) == stable_state(value['prestate'])
            and r.prove_repo_only_descendant(client, SOURCE) == runner, 'terminal-readback')
    receipt = completion_receipt(operation, fingerprint_value, final, runner)
    r._publish_once(client, PR, r._receipt_marker(operation), receipt)
    return receipt
