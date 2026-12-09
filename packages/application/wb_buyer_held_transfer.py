"""Exact, local-only buyer ownership transfer inside an existing HELD pause.

This administrative operation never grants ordinary writer admission. Native
restore/barrier locks exclude resume and native procedure/heavy EX locks exclude
all admitted writers, including the collector. A SQLite PREPARED receipt and its
reconciliation commit before the atomic owner file (the ownership commit point).
After an interrupted call, read the same operation and resume that operation;
never infer success from its bookkeeping alone. No timer or external calls.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat

from apps.business_data_maintenance import _ExclusiveRestoreLock
from packages.application import business_data_maintenance_pause as pause
from packages.application import business_data_write_barrier as barrier
from packages.application import business_data_schedule_profile as schedule
from packages.application import business_data_deploy_protection as deploy
from packages.application import business_data_heavy_admission as heavy
from packages.application import business_data_procedure_admission as admission
from packages.application import wb_buyer_cycle_stage as stage

TABLE = 'wb_buyer_held_transfers'
SCHEMA = 'wb_buyer_held_transfer_v1'
SOURCE_TABLES = ('wb_buyer_authenticated_runs', 'wb_buyer_authenticated_observations',
                 'wb_buyer_authenticated_catalog_batches', 'wb_buyer_cycle_legacy_progress')
TARGET_RELATIVE = 'artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json'
TRANSFER_FIELDS = {'window_id', 'baseline_fingerprint', 'expected_owner', 'owner',
                   'expected_policy_fingerprint', 'expected_sha', 'actor', 'budget_seconds', 'reserve_seconds'}


def _policy(root):
    # Validate semantics and the exact bytes independently; absence means legacy.
    stage.load_policy(root)
    path = root / stage.POLICY
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, schedule.fingerprint({'policy_absent': True})
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 65536:
            raise RuntimeError('buyer policy must be a bounded private regular file')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise RuntimeError('buyer policy exceeds bound')
        return json.loads(raw), 'sha256:' + hashlib.sha256(raw).hexdigest()
    finally:
        os.close(fd)


def policy_fingerprint(runtime):
    return _policy(Path(runtime.runtime_dir).resolve())[1]


def _binding(root, request):
    deploy.assert_releasable(root)
    state = pause.load_state(root)
    current = barrier.barrier_status(root)
    if (not state or state['phase'] != 'held' or state['window_id'] != request['window_id']
            or state['baseline_fingerprint'] != request['baseline_fingerprint']
            or state.get('plan_fingerprint') != request['baseline_fingerprint']
            or current.get('active') is not True or current.get('phase') != 'held'
            or current.get('window_kind') != 'maintenance_pause'
            or current.get('hold_confirmed') is not True
            or current.get('window_id') != request['window_id']
            or current.get('plan_fingerprint') != request['baseline_fingerprint']):
        raise RuntimeError('buyer transfer requires the exact original held window')
    return state, current


def _deployment(app, expected_sha):
    from packages.application.business_data_formula_resume import _bytes
    marker = _bytes(app / '.wb-core-runtime-sha', 256)
    raw = _bytes(app / '.wb-core-deploy.json', 16384)
    metadata = json.loads(raw)
    if (marker.decode().strip() != expected_sha
            or metadata.get('schema_version') != 'wb_core_deploy_metadata_v2'
            or metadata.get('commit') != expected_sha or metadata.get('deployment_complete') is not True):
        raise RuntimeError('buyer transfer deployed revision is unproven')
    return schedule.fingerprint({'marker': marker.decode(), 'metadata': metadata})


@contextmanager
def _writers_excluded(root):
    """Existing private lock inodes only; no ContextVar/lease admission bypass."""
    fds = []
    try:
        for name in (admission.LOCK_FILENAME, heavy.LOCK_FILENAME):
            fd = heavy._private_descriptor(root / name, create=False)
            fds.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('buyer transfer refused: live admitted writer or collector') from None
        yield
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _source(con):
    digest = hashlib.sha256()
    for name in SOURCE_TABLES:
        digest.update(name.encode())
        columns = list(con.execute(f'PRAGMA table_info({name})'))
        # The cycle-owned import table is legitimately absent before first use.
        # Existing historical buyer facts are never treated as absent/empty.
        if not columns and name == 'wb_buyer_cycle_legacy_progress':
            continue
        primary = [row[1] for row in sorted(columns, key=lambda row: row[5]) if row[5]]
        if not primary:
            raise RuntimeError('buyer transfer source schema is absent')
        order = ','.join('"' + name.replace('"', '""') + '"' for name in primary)
        for row in con.execute(f'SELECT * FROM {name} ORDER BY {order}'):
            digest.update(json.dumps(list(row), separators=(',', ':'), ensure_ascii=False).encode())
            digest.update(b'\n')
    return 'sha256:' + digest.hexdigest()


def installed_target(app):
    """Resolve only the canonical installed contract; never caller-supplied paths."""
    from packages.application.business_data_formula_resume import _bytes
    from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
    raw = _bytes(app / TARGET_RELATIVE)
    target = json.loads(raw)
    if (not all(target.get(key) == value for key, value in (
            ('target_id', 'wb_core_eu_hosted_runtime_active'), ('target_status', 'active'),
            ('target_role', 'primary_live'), ('target_lifecycle', 'current_live')))
            or target.get('target_dir') != str(app)):
        raise RuntimeError('buyer transfer requires the canonical installed target')
    runtime_raw = (target.get('runtime_env') or {}).get('REGISTRY_UPLOAD_RUNTIME_DIR')
    env_raw = target.get('environment_file')
    if not isinstance(runtime_raw, str) or not isinstance(env_raw, str):
        raise RuntimeError('buyer transfer target paths are absent')
    root, env_file = Path(runtime_raw), Path(env_raw)
    if (not root.is_absolute() or not env_file.is_absolute()
            or root != root.resolve() or env_file != env_file.resolve()):
        raise RuntimeError('buyer transfer target paths are not canonical')
    runtime = RegistryUploadDbBackedRuntime(root)
    if not runtime.db_path.is_file():
        raise RuntimeError('buyer transfer operational source is absent')
    return runtime, env_file, 'sha256:' + hashlib.sha256(raw).hexdigest()


def capture_prestate(runtime, *, request, operation_id, app_dir):
    """One read-only snapshot format for preview and native locked comparison."""
    app = Path(app_dir).resolve()
    actual, env_file, target_fingerprint = installed_target(app)
    if (actual.runtime_dir.resolve() != Path(runtime.runtime_dir).resolve()
            or actual.db_path.resolve() != Path(runtime.db_path).resolve()):
        raise RuntimeError('buyer transfer installed runtime target changed')
    root = actual.runtime_dir.resolve()
    state, held = _binding(root, request)
    schedule.assert_no_partial_transition(root)
    from packages.application.business_data_formula_resume import assert_no_partial_transition
    assert_no_partial_transition(root)
    selector = schedule.load_selector(root)
    if selector is None:
        raise RuntimeError('buyer transfer requires the selected calendar')
    deployment = _deployment(app, request['expected_sha'])
    policy, policy_digest = _policy(root)
    with stage.connect(actual) as con:
        con.execute('BEGIN')
        source = _source(con)
    return dict(request={key: request[key] for key in TRANSFER_FIELDS}, operation_id=operation_id,
        app_dir=str(app), env_file=str(env_file), target_fingerprint=target_fingerprint,
        runtime_dir=str(root), db_path=str(actual.db_path.resolve()), deployment_fingerprint=deployment,
        deploy_owner_fingerprint=schedule.fingerprint(deploy.load(root)),
        pause_fingerprint=schedule.fingerprint(state), barrier_fingerprint=schedule.fingerprint(held),
        selector_fingerprint=schedule.fingerprint(selector), source_fingerprint=source,
        current_owner=(policy or {'mode': 'legacy'})['mode'], policy_fingerprint=policy_digest)


def _policy_bytes_fingerprint(policy):
    return 'sha256:' + hashlib.sha256((barrier._canonical_json(policy) + '\n').encode()).hexdigest()


def _read_receipt(con, operation_id):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
        return None
    row = con.execute(f'SELECT receipt_json FROM {TABLE} WHERE operation_id=?', (operation_id,)).fetchone()
    if row is None:
        return None
    value = json.loads(row[0])
    schedule.signed(value, SCHEMA)
    if value['request']['operation_id'] != operation_id or value.get('phase') not in {'prepared', 'committed'}:
        raise RuntimeError('buyer transfer receipt identity/phase differs')
    return value


def _save(con, receipt):
    receipt['fingerprint'] = schedule.fingerprint({k: v for k, v in receipt.items() if k != 'fingerprint'})
    con.execute(f'INSERT INTO {TABLE}(operation_id,receipt_json) VALUES(?,?) '
                'ON CONFLICT(operation_id) DO UPDATE SET receipt_json=excluded.receipt_json',
                (receipt['request']['operation_id'], json.dumps(receipt, sort_keys=True)))


def transfer_status(runtime, operation_id):
    """Read-only observation, including commit-before-receipt crashes/supersession."""
    barrier._validate_identifier(operation_id, label='operation_id')
    root = Path(runtime.runtime_dir).resolve()
    with stage.connect(runtime) as con:
        for _ in range(3):
            receipt = _read_receipt(con, operation_id)
            policy, current_fingerprint = _policy(root)
            if _read_receipt(con, operation_id) == receipt:
                break
        else:
            raise RuntimeError('buyer transfer readback changed; observe the same operation again')
    status = 'not_found'
    if receipt:
        if policy == receipt['policy_after']:
            status = 'committed' if receipt['phase'] == 'committed' else 'policy_committed_receipt_pending'
        elif receipt['phase'] == 'committed':
            status = 'superseded'
        elif current_fingerprint == receipt['request']['expected_policy_fingerprint']:
            status = 'prepared'
        else:
            status = 'diverged'
    return {'operation_id': operation_id, 'status': status,
            'current_owner': (policy or {'mode': 'legacy'})['mode'],
            'current_policy_fingerprint': current_fingerprint, 'receipt': receipt}


def transfer(runtime, *, expected_owner, owner, window_id, baseline_fingerprint,
             operation_id, actor, expected_policy_fingerprint, expected_sha, app_dir,
             systemd, activity_reader, budget_seconds=stage.DEFAULT_BUDGET_SECONDS,
             reserve_seconds=stage.DEFAULT_RESERVE_SECONDS, proc_root=Path('/proc'),
             now=stage.utc_now, fault=lambda event: None, expected_source_fingerprint=None,
             recover_only=False, expected_prestate=None, expected_receipt_fingerprint=None):
    """Perform/recover one exact CAS; reverse is a new operation with a new CAS.

    A completed old operation is observation-only, even after a reverse. If the
    original pause was opened after a PREPARED crash, recovery fails closed: its
    original held authority is gone. No stale receipt can reapply the old owner.
    """
    root = Path(runtime.runtime_dir).resolve()
    app = Path(app_dir).resolve()
    operation_id = barrier._validate_identifier(operation_id, label='operation_id')
    window_id = barrier._validate_identifier(window_id, label='window_id')
    actor = barrier._validate_actor(actor)
    barrier._validate_fingerprint(baseline_fingerprint)
    barrier._validate_fingerprint(expected_policy_fingerprint)
    if expected_source_fingerprint is not None:
        barrier._validate_fingerprint(expected_source_fingerprint)
    if expected_owner not in {'legacy', 'cycle'} or owner not in {'legacy', 'cycle'} or owner == expected_owner:
        raise ValueError('buyer transfer requires opposite explicit expected and target owners')
    if re.fullmatch(r'[0-9a-f]{40}', expected_sha) is None:
        raise ValueError('buyer transfer requires exact deployed SHA')
    for value, limit in ((budget_seconds, 3600), (reserve_seconds, 10800)):
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= limit:
            raise ValueError('invalid buyer transfer budget')
    request = dict(operation_id=operation_id, window_id=window_id, baseline_fingerprint=baseline_fingerprint,
        actor=actor, expected_owner=expected_owner, owner=owner, expected_policy_fingerprint=expected_policy_fingerprint,
        expected_sha=expected_sha, app_dir=str(app), runtime_dir=str(root), db_path=str(Path(runtime.db_path).resolve()),
        budget_seconds=budget_seconds, reserve_seconds=reserve_seconds)
    if expected_source_fingerprint is not None:
        request['expected_source_fingerprint'] = expected_source_fingerprint
    with _ExclusiveRestoreLock(root), barrier._BarrierLock(root):
        # Idempotent terminal retry never acquires fresh mutation authority.
        with stage.connect(runtime) as con:
            prior = _read_receipt(con, operation_id)
        if recover_only and prior is None:
            raise RuntimeError('buyer transfer recovery requires an existing exact receipt')
        if prior and prior['request'] != request:
            raise RuntimeError('buyer transfer operation request changed')
        if prior and prior['phase'] == 'committed':
            return transfer_status(runtime, operation_id)
        if prior:
            if not recover_only:
                raise RuntimeError('buyer transfer already prepared; readback only, explicit recovery required')
            if prior['fingerprint'] != expected_receipt_fingerprint:
                raise RuntimeError('buyer transfer recovery receipt fingerprint changed')
            if expected_source_fingerprint is not None and not prior.get('approved_prestate'):
                raise RuntimeError('buyer transfer recovery lacks its approved prestate')
        original_state, original_barrier = _binding(root, request)
        schedule.assert_no_partial_transition(root)
        from packages.application.business_data_formula_resume import assert_no_partial_transition
        assert_no_partial_transition(root)
        selector = schedule.load_selector(root)
        if selector is None:
            raise RuntimeError('buyer transfer requires the selected calendar')
        deployment = _deployment(app, expected_sha)
        quiet = pause.readback(root, systemd=systemd, activity_reader=activity_reader, proc_root=proc_root)
        if quiet.get('quiet') is not True:
            raise RuntimeError('buyer transfer requires fresh complete quiet proof')
        pause._unchanged(original_state, quiet)
        with _writers_excluded(root):
            if _binding(root, request) != (original_state, original_barrier):
                raise RuntimeError('buyer transfer held authority changed')
            before, before_fingerprint = _policy(root)
            if not prior and (before_fingerprint != expected_policy_fingerprint
                              or (before or {'mode': 'legacy'})['mode'] != expected_owner):
                raise RuntimeError('buyer transfer exact policy CAS failed')
            # Re-read every approved authority inside all native exclusions,
            # before schema provisioning or any other mutation. The approved
            # bytes of this pause incarnation cannot be replaced by a re-hold.
            approved_prestate = prior.get('approved_prestate') if prior else expected_prestate
            if approved_prestate is not None:
                actual = capture_prestate(runtime, request=request, operation_id=operation_id, app_dir=app)
                expected = dict(approved_prestate)
                if prior:
                    expected['source_fingerprint'] = prior['source_after']
                    if before == prior['policy_after']:
                        expected['current_owner'] = prior['policy_after']['mode']
                        expected['policy_fingerprint'] = _policy_bytes_fingerprint(prior['policy_after'])
                if actual != expected:
                    raise RuntimeError('buyer transfer exact approved prestate changed')
            with stage.connect(runtime) as con:
                con.execute('BEGIN')
                if prior:
                    if (prior['deployment_fingerprint'] != deployment
                            or prior['selector_fingerprint'] != schedule.fingerprint(selector)
                            or prior['pause_fingerprint'] != schedule.fingerprint(original_state)
                            or prior['barrier_fingerprint'] != schedule.fingerprint(original_barrier)
                            or prior['source_after'] != _source(con)):
                        raise RuntimeError('buyer transfer prepared evidence changed; no replay')
                elif expected_source_fingerprint is not None and _source(con) != expected_source_fingerprint:
                    raise RuntimeError('buyer transfer source prestate CAS failed')
            # Schema provisioning is local/idempotent and has no source effect.
            stage.ensure_queue(runtime)
            with stage.connect(runtime, True) as con:
                con.execute(f'CREATE TABLE IF NOT EXISTS {TABLE}(operation_id TEXT PRIMARY KEY,receipt_json TEXT NOT NULL)')
                con.execute('BEGIN IMMEDIATE')
                pending = [json.loads(row[0]) for row in con.execute(f'SELECT receipt_json FROM {TABLE}')]
                if any(item['phase'] == 'prepared' and item['request']['operation_id'] != operation_id
                       and item['request']['window_id'] == window_id for item in pending):
                    raise RuntimeError('another prepared buyer transfer requires exact recovery')
                if prior is None:
                    instant = stage.stamp(now())
                    source_before = _source(con)
                    if expected_source_fingerprint is not None and source_before != expected_source_fingerprint:
                        raise RuntimeError('buyer transfer source prestate CAS failed')
                    reconciled = stage._reconcile_running_runs(con, instant)
                    if owner == 'cycle':
                        stage._import_legacy_progress(con, instant)
                    transition = con.execute('INSERT INTO wb_buyer_cycle_transitions(changed_at,mode,reconciled_runs_json) VALUES(?,?,?)',
                        (instant.isoformat(), owner, json.dumps(reconciled))).lastrowid
                    target = dict(schema=1, mode=owner, profile=schedule.fingerprint(schedule.PROFILE),
                        budget_seconds=budget_seconds, reserve_seconds=reserve_seconds,
                        held_transfer_operation_id=operation_id, held_transfer_request=schedule.fingerprint(request))
                    receipt = dict(schema_version=SCHEMA, request=request, phase='prepared',
                        prepared_at=instant.isoformat(), policy_before=before, policy_after=target,
                        source_before=source_before, source_after=_source(con), reconciliation=reconciled,
                        transition_id=transition, deployment_fingerprint=deployment,
                        selector_fingerprint=schedule.fingerprint(selector),
                        pause_fingerprint=schedule.fingerprint(original_state),
                        barrier_fingerprint=schedule.fingerprint(original_barrier))
                    if approved_prestate is not None:
                        receipt['approved_prestate'] = approved_prestate
                    _save(con, receipt)
                else:
                    receipt = prior
                    if (receipt['deployment_fingerprint'] != deployment
                            or receipt['selector_fingerprint'] != schedule.fingerprint(selector)
                            or receipt['pause_fingerprint'] != schedule.fingerprint(original_state)
                            or receipt['barrier_fingerprint'] != schedule.fingerprint(original_barrier)
                            or receipt['source_after'] != _source(con)):
                        raise RuntimeError('buyer transfer prepared evidence changed; no replay')
            fault('prepared')
            current, current_fingerprint = _policy(root)
            if current != receipt['policy_after']:
                if current_fingerprint != expected_policy_fingerprint:
                    raise RuntimeError('buyer transfer prepared policy CAS failed')
                barrier._atomic_write_private_json(root / stage.POLICY, receipt['policy_after'])
            fault('policy_committed')
            if _policy(root)[0] != receipt['policy_after']:
                raise RuntimeError('buyer transfer owner commit readback failed')
            with stage.connect(runtime, True) as con:
                receipt.update(phase='committed', committed_at=stage.stamp(now()).isoformat())
                _save(con, receipt)
            if _binding(root, request) != (original_state, original_barrier):
                raise RuntimeError('buyer transfer changed original held window')
            return transfer_status(runtime, operation_id)
