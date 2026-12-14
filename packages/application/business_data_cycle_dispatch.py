"""One fixed, dormant full-cycle transport. IDs prove identity, never ownership.

Preparation/status are read-only. The sole launcher journals before its one POST;
unknown transport outcomes require the same readback, including after rollover.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import date, datetime, timezone
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from zoneinfo import ZoneInfo

from packages.application import business_data_schedule_profile as profile

PATH = '/v1/business-data-cycle/dispatch'
BASE_URL = 'http://127.0.0.1:8765'
APP = Path('/opt/wb-core-runtime/app')
RUNTIME = Path('/opt/wb-core-runtime/state')
HISTORY_CONTRACT = Path('artifacts/registry_upload_http_entrypoint/input/web_vitrina_history_runtime.json')
RECORD = '.business-data-cycle-dispatch.json'
OCCUPIED_TICK = '.business-data-cycle-occupied-tick.json'
READBACK_TICK = '.business-data-cycle-readback-tick.json'
LOCK = '.business-data-cycle-dispatch.lock'
MAXIMUM = 16384
TERMINAL = {'complete', 'degraded', 'failed', 'interrupted'}
CHECKPOINT_REQUEST = re.compile(r'auto-t2-([a-f0-9]{32})')


def selected(runtime):
    return profile.load_selector(Path(runtime).resolve()) is not None


def legacy_refusal(runtime):
    if not selected(runtime):
        return None
    return {'status': 'cycle_managed', 'accepted': False, 'source_effects_started': False,
            'profile_id': profile.PROFILE_ID, 'message': 'This producer is managed by the full 3h cycle.'}


def require_source_dispatch(runtime):
    """Only an actual live same-process cycle lease exempts canonical stages."""
    if not selected(runtime):
        return
    from packages.application.business_data_heavy_admission import current_heavy_owner
    owner = current_heavy_owner(Path(runtime).resolve())
    if owner is None or owner.operation != 'cycle':
        raise RuntimeError('source producer is managed by the selected full 3h cycle')


def latest_slot(now: datetime) -> str:
    if now.tzinfo is None:
        raise ValueError('cycle dispatch requires an aware server clock')
    local = now.astimezone(ZoneInfo('Asia/Yekaterinburg'))
    return local.replace(hour=local.hour // 3 * 3, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'))


def _digest(value):
    return 'sha256:' + hashlib.sha256(_canonical(value).encode()).hexdigest()


def _encode(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def _secret():
    # Same session-signing boundary as the fixed authenticated HTTP adapter.
    value = os.environ.get('WB_CORE_WEB_AUTH_SESSION_SECRET', '').strip()
    if not value:
        raise RuntimeError('cycle dispatch requires configured web authentication')
    return value.encode()


def _identity(runtime):
    if Path(runtime).resolve() != RUNTIME or Path(__file__).resolve().parents[2] != APP:
        raise RuntimeError('cycle dispatch requires the fixed deployed app/runtime')
    from packages.application.finance_backup_handoff import _safe_file
    sha = _safe_file(APP / '.wb-core-runtime-sha', maximum=128).decode().strip()
    if re.fullmatch('[0-9a-f]{40}', sha) is None:
        raise RuntimeError('cycle dispatch deployed identity is invalid')
    return sha


def history_config():
    from packages.application.finance_backup_handoff import _safe_file
    from packages.application.sheet_vitrina_v1_cycle import CycleHistoryConfig
    contract = APP / HISTORY_CONTRACT
    value = json.loads(_safe_file(contract, maximum=65536))
    return CycleHistoryConfig(candidate_root=Path(value['candidate_root']), runtime_contract=contract,
                              formula_epoch=value['formula_epoch'], budget_seconds=240, max_recomputes=31)


def _decode(dispatch_id):
    if not isinstance(dispatch_id, str) or len(dispatch_id) > 2048 or dispatch_id.count('.') != 1:
        raise ValueError('invalid cycle dispatch identity')
    body, signature = dispatch_id.split('.')
    expected = _encode(hmac.digest(_secret(), body.encode(), 'sha256'))
    if not hmac.compare_digest(signature, expected):
        raise ValueError('invalid cycle dispatch signature')
    try:
        value = json.loads(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)))
    except (ValueError, UnicodeError) as exc:
        raise ValueError('invalid cycle dispatch envelope') from exc
    fields = {'schema', 'profile', 'deployed_sha', 'slot', 'history', 'request_key', 'request_fingerprint', 'cycle_id'}
    schema = value.get('schema') if isinstance(value, dict) else None
    manual = schema in {2, 3}
    optional_fields = ({'manual_request_id', 'recovery_as_of_date'} if schema == 3
                       else {'manual_request_id'} if schema == 2 else set())
    if (not isinstance(value, dict) or set(value) != fields | optional_fields
            or schema not in {1, 2, 3} or value['profile'] != profile.fingerprint(profile.PROFILE)
            or re.fullmatch('[0-9a-f]{40}', str(value['deployed_sha'])) is None
            or re.fullmatch('[0-9a-f]{32}', str(value['cycle_id'])) is None):
        raise ValueError('invalid fixed cycle dispatch envelope')
    if manual and value['request_key'] != _manual_key(value['manual_request_id']):
        raise ValueError('invalid manual cycle request binding')
    if schema == 3:
        _canonical_recovery_date(value['recovery_as_of_date'])
    return value


def _canonical_recovery_date(value):
    if not isinstance(value, str):
        raise ValueError('recovery date must be canonical YYYY-MM-DD')
    try:
        normalized = date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise ValueError('recovery date must be canonical YYYY-MM-DD') from exc
    if normalized != value:
        raise ValueError('recovery date must be canonical YYYY-MM-DD')
    return normalized


def _manual_key(request_id):
    if not isinstance(request_id, str) or re.fullmatch(r'[a-z0-9][a-z0-9_-]{7,63}', request_id) is None:
        raise ValueError('manual request ID must be 8-64 lowercase letters, digits, hyphens or underscores')
    return 'manual-cycle:' + request_id


def _readiness(runtime):
    if not selected(runtime):
        return {'status': 'legacy_profile', 'accepted': False}
    readiness = profile.activation_readiness(Path(runtime))
    states = profile.effective_core(Path(runtime))
    if not readiness['ready'] or states[profile.WAREHOUSE_TIMER][0] != 'enabled':
        return {'status': 'blocked', 'accepted': False, 'blockers': readiness['blockers'] or ['master_owner_disabled']}
    return None


def prepare_manual(runtime, now, request_id, recovery_as_of_date=None):
    """Read-only explicit full-cycle request; no scheduled-slot claim or clock override."""
    key = _manual_key(request_id)
    sha = _identity(runtime)
    from packages.application.sheet_vitrina_v1_cycle import CycleReceiptStore
    store = CycleReceiptStore(runtime, lambda: '')
    cycle_id = hashlib.sha256(key.encode()).hexdigest()[:32]
    prior = store.read(cycle_id)
    if prior is not None:
        # A repeated operation remains the SAME operation after deploy/rollover,
        # including failure. Return its original signed identity and provenance.
        identity = prior.get('dispatch_id')
        value = _decode(identity)
        if prior.get('trigger_kind') != 'manual' or value.get('manual_request_id') != request_id:
            raise RuntimeError('manual cycle receipt identity changed')
        if value.get('recovery_as_of_date') != recovery_as_of_date:
            raise RuntimeError('manual cycle request date conflicts with its original identity')
        return readback(runtime, identity)
    refusal = _readiness(runtime)
    if refusal:
        return refusal
    if recovery_as_of_date is not None:
        from packages.application.sheet_vitrina_v1_cycle import validate_recovery_as_of_date
        recovery_as_of_date = validate_recovery_as_of_date(recovery_as_of_date, now=now)
    config = history_config()
    slot = latest_slot(now)
    identity_kwargs = {'recovery_as_of_date': recovery_as_of_date} if recovery_as_of_date is not None else {}
    _, request_fp, cycle_id, _ = store._request_identity(
        request_key=key, slot_utc=slot, config=config, **identity_kwargs)
    scope = dict(schema=3 if recovery_as_of_date is not None else 2,
                 profile=profile.fingerprint(profile.PROFILE), deployed_sha=sha,
                 slot=slot, history=config.fingerprint(), request_key=key,
                 request_fingerprint=request_fp, cycle_id=cycle_id, manual_request_id=request_id)
    if recovery_as_of_date is not None:
        scope['recovery_as_of_date'] = recovery_as_of_date
    body = _encode(_canonical(scope).encode())
    return {'status': 'prepared', 'accepted': False, 'dispatch_id': body + '.' + _encode(hmac.digest(_secret(), body.encode(), 'sha256'))}


def prepare(runtime, now):
    """Bounded metadata and diagnostics; observing a debt never launches it."""
    from packages.application.business_data_cycle_wakeup import diagnostics
    result = _prepare(runtime, now)
    wakeup = diagnostics(runtime, now)
    return {**result, 'maintenance_wakeup': wakeup} if wakeup else result


def _prepare(runtime, now):
    """No lock, directory, receipt, constructor or source acceptance."""
    sha = _identity(runtime)
    refusal = _readiness(runtime)
    if refusal:
        return refusal
    from packages.application.business_data_cycle_wakeup import policy, catchup_slot
    refusal = policy(runtime, now)
    if refusal:
        return {'status': refusal, 'accepted': False, 'source_effects_started': False}
    if catchup_slot(runtime, now):
        from packages.application.business_data_heavy_admission import heavy_admission_status
        from packages.application.finance_backup_handoff import cycle_backup_priority
        if not heavy_admission_status(runtime)['idle']:
            return {'status': 'busy', 'accepted': False, 'source_effects_started': False}
        if cycle_backup_priority(runtime, now=now)['priority']:
            return {'status': 'backup_priority', 'accepted': False, 'source_effects_started': False}
    config = history_config()
    slot = latest_slot(now)
    scope = {'schema': 1, 'profile': profile.fingerprint(profile.PROFILE), 'deployed_sha': sha,
             'slot': slot, 'history': config.fingerprint()}
    key = 'selected-cycle:' + hashlib.sha256(_canonical(scope).encode()).hexdigest()
    from packages.application.sheet_vitrina_v1_cycle import CycleReceiptStore, CycleConflict
    store = CycleReceiptStore(runtime, lambda: '')
    try:
        prior = store.matching(request_key=key, slot_utc=slot, config=config)
    except CycleConflict:
        return {'status': 'blocked', 'accepted': False, 'blockers': ['slot_owned_by_another_contract']}
    if prior is not None and prior['request_key'] != key:
        # A deploy in an already owned slot must not journal a fresh uncertain
        # identity. Wait for a future slot; never attach the old request's ACK.
        return {'status': 'blocked', 'accepted': False, 'blockers': ['slot_owned_by_another_deployed_request']}
    if prior is None:
        from packages.application.wb_buyer_cycle_stage import load_policy
        if load_policy(runtime)['mode'] == 'cycle':
            observed = profile.read_private(Path(runtime) / OCCUPIED_TICK, optional=True) or {}
            previous = store.scheduled_cycle_at_boundary(slot)
            reason = 'previous_cycle_occupied_tick'
            if not previous and observed.get('slot_utc') == slot:
                previous = observed['cycle_id']
                reason = observed.get('reason', reason)
            if not previous:
                probe = profile.read_private(Path(runtime) / READBACK_TICK, optional=True) or {}
                if probe.get('slot_utc') == slot:
                    worker = store.read(probe['cycle_id'])
                    if (worker and worker['slot_utc'] < slot and worker['status'] == 'interrupted'
                            and not worker.get('finished_at')):
                        previous = probe['cycle_id']
                        reason = 'previous_cycle_end_unknown_at_tick'
            if previous:
                return {'status': 'wait_next_slot', 'accepted': False, 'source_effects_started': False,
                        'reason': reason, 'slot_utc': slot, 'blocking_cycle_id': previous}
    _, request_fp, cycle_id, _ = store._request_identity(request_key=key, slot_utc=slot, config=config)
    scope.update(request_key=key, request_fingerprint=request_fp, cycle_id=cycle_id)
    body = _encode(_canonical(scope).encode())
    identity = body + '.' + _encode(hmac.digest(_secret(), body.encode(), 'sha256'))
    return {'status': 'prepared', 'accepted': False, 'dispatch_id': identity}


def readback(runtime, dispatch_id):
    _identity(runtime)
    value = _decode(dispatch_id)
    from packages.application.sheet_vitrina_v1_cycle import CycleReceiptStore
    receipt = CycleReceiptStore(runtime, lambda: '').read(value['cycle_id'])
    if receipt is None:
        return {'status': 'unknown', 'accepted': None, 'dispatch_id': dispatch_id}
    if receipt['request_key'] != value['request_key'] or receipt['request_fingerprint'] != value['request_fingerprint']:
        raise RuntimeError('cycle dispatch receipt identity changed')
    if value['schema'] in {2, 3} and (receipt.get('dispatch_id') != dispatch_id or receipt.get('trigger_kind') != 'manual'):
        raise RuntimeError('manual cycle dispatch receipt differs')
    if value['schema'] == 3 and receipt.get('recovery_as_of_date') != value['recovery_as_of_date']:
        raise RuntimeError('manual cycle recovery date receipt differs')
    receipt_fields = ('cycle_id', 'request_key', 'request_fingerprint', 'job_id', 'status', 'current_stage',
                      'error_code', 'trigger_kind', 'slot_utc', 'business_date', 'started_at', 'finished_at')
    if value['schema'] == 3:
        receipt_fields += ('recovery_as_of_date',)
    return {'status': receipt['status'], 'accepted': True, 'dispatch_id': dispatch_id,
            'receipt': {key: receipt.get(key) for key in receipt_fields}}


def _still_current(entrypoint, value):
    # Called only inside canonical acceptance serialization, after actual EX.
    recovery_date_ok = True
    if value['schema'] == 3:
        from packages.application.sheet_vitrina_v1_cycle import validate_recovery_as_of_date
        try:
            recovery_date_ok = validate_recovery_as_of_date(
                value['recovery_as_of_date'], now=entrypoint.now_factory()
            ) == value['recovery_as_of_date']
        except (TypeError, ValueError):
            recovery_date_ok = False
    return (recovery_date_ok
            and value['deployed_sha'] == _identity(entrypoint.runtime.runtime_dir)
            and value['history'] == history_config().fingerprint()
            and selected(entrypoint.runtime.runtime_dir)
            and value['slot'] == latest_slot(entrypoint.now_factory()))


def readback_fenced(entrypoint, dispatch_id):
    """Absent+expired proof shares actual acceptance EX, without provisioning it."""
    runtime = Path(entrypoint.runtime.runtime_dir).resolve()
    value = _decode(dispatch_id)
    from packages.application.business_data_heavy_admission import LOCK_FILENAME, _private_descriptor
    def observe():
        # Take the server clock before reading liveness. The receipt then proves
        # that the earlier worker occupied this tick even if it dies immediately.
        tick = latest_slot(entrypoint.now_factory())
        result = readback(runtime, dispatch_id)
        receipt = result.get('receipt') or {}
        if (result['accepted'] is True and result['status'] in {'accepted', 'running'}
                and receipt.get('trigger_kind') == 'scheduled' and receipt['slot_utc'] < tick
                and datetime.fromisoformat(receipt['started_at']) <= datetime.fromisoformat(tick)):
            result['occupied_slot_utc'] = tick
        elif result['status'] == 'interrupted' and receipt.get('trigger_kind') == 'scheduled' and not receipt.get('finished_at'):
            result['unknown_finish_observed_slot'] = tick
        return result

    with entrypoint.operator_jobs._lock:
        fd = None
        try:
            try:
                fd = _private_descriptor(runtime / LOCK_FILENAME, create=False)
            except (OSError, RuntimeError):
                # Missing is not never-created: a locked inode may have been
                # removed/replaced. Read exact ACK if present; absence is unknown.
                return observe()
            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return observe()  # absent remains unknown
            result = observe()
            if result['accepted'] is None and not _still_current(entrypoint, value):
                # Recheck after all bounded metadata reads, while EX still held.
                # A replacement pathname must never inherit old-inode authority.
                try:
                    actual = (runtime / LOCK_FILENAME).lstat()
                    observed = os.fstat(fd)
                except OSError:
                    return result
                if (not stat.S_ISREG(actual.st_mode) or actual.st_mode & 0o077
                        or (actual.st_dev, actual.st_ino) != (observed.st_dev, observed.st_ino)):
                    return result
                return {'status': 'expired_not_accepted', 'accepted': False, 'dispatch_id': dispatch_id}
            return result
        finally:
            if fd is not None:
                os.close(fd)


def dispatch(entrypoint, payload):
    if not isinstance(payload, dict) or set(payload) != {'dispatch_id'}:
        raise ValueError('only a server-issued cycle dispatch identity is accepted')
    runtime = entrypoint.runtime.runtime_dir
    value = _decode(payload['dispatch_id'])
    prior = readback(runtime, payload['dispatch_id'])
    if prior['accepted'] is True:
        return prior
    manual = value['schema'] in {2, 3}
    current = (prepare_manual(runtime, entrypoint.now_factory(), value['manual_request_id'],
                              **({'recovery_as_of_date': value['recovery_as_of_date']} if value['schema'] == 3 else {})) if manual
               else prepare(runtime, entrypoint.now_factory()))
    if current.get('dispatch_id') != payload['dispatch_id']:
        return {'status': 'not_accepted', 'accepted': False, 'reason': current['status'], 'dispatch_id': payload['dispatch_id']}
    def admission_guard():
        from packages.application.business_data_cycle_wakeup import policy
        recovery = CHECKPOINT_REQUEST.fullmatch(value.get('manual_request_id', ''))
        if recovery:
            # Recheck under the canonical exclusive admission, before accepting any work.
            from packages.application.cycle_checkpoint_recovery import eligible
            if value['schema'] != 2 or not eligible(runtime, recovery[1], entrypoint.now_factory()):
                return False
        return (_still_current(entrypoint, value)
                and (manual or policy(runtime, entrypoint.now_factory, expected_slot=value['slot']) is None))
    start_kwargs = {'recovery_as_of_date': value['recovery_as_of_date']} if value['schema'] == 3 else {}
    def start():
        return entrypoint._start_sheet_cycle_job(request_key=value['request_key'], slot_utc=value['slot'],
            history_config=history_config(), _dispatch_guard=admission_guard,
            _dispatch_id=payload['dispatch_id'], **start_kwargs)
    result = start()
    if not manual and (result.get('status') == 'heavy_busy' or result.get('single_flight')):
        from packages.application.wb_buyer_cycle_stage import load_policy
        if load_policy(runtime)['mode'] == 'cycle':
            # The first admission was positively refused before any source or
            # receipt write. Both job and heavy locks have left their scopes.
            # One retry in the same journaled POST preserves unknown-POST rules.
            time.sleep(1)
            prior = readback(runtime, payload['dispatch_id'])
            if prior['accepted'] is True:
                return prior
            if admission_guard():
                result = start()
    # Actual acceptance is proved by the canonical receipt, not a matching job name.
    proof = readback(runtime, payload['dispatch_id'])
    if proof['accepted'] is True:
        return proof
    if result.get('accepted') is False or result.get('single_flight'):
        return {'status': 'not_accepted', 'accepted': False, 'dispatch_id': payload['dispatch_id'], 'reason': result.get('status', 'busy')}
    return proof


def _read_record(runtime):
    try:
        fd = os.open(runtime / RECORD, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > MAXIMUM:
            raise RuntimeError('cycle transport record exceeds private bound')
        result = json.loads(os.read(fd, MAXIMUM + 1))
    finally:
        os.close(fd)
    if (not isinstance(result, dict) or set(result) != {'schema', 'dispatch_id', 'phase', 'last_status'}
            or result['schema'] != 1 or result['phase'] not in {'uncertain', 'accepted', 'terminal'}
            or not isinstance(result['last_status'], str) or len(result['last_status']) > 128):
        raise RuntimeError('cycle transport record is invalid')
    _decode(result['dispatch_id'])
    return result


def _write_record(runtime, value):
    raw = _canonical(value).encode()
    if len(raw) > MAXIMUM:
        raise RuntimeError('cycle transport record exceeds bound')
    fd, name = tempfile.mkstemp(prefix=RECORD + '.', dir=runtime)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, runtime / RECORD)
        directory = os.open(runtime, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextmanager
def _launcher_lock(runtime):
    # Only the selected accepted launcher provisions its one private lock.
    fd = os.open(runtime / LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise RuntimeError('cycle launcher lock is unsafe')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _request(method, dispatch_id=None, *, manual_request_id=None, recovery_as_of_date=None):
    from urllib.request import Request, urlopen
    from urllib.parse import urlencode
    from apps.sheet_vitrina_v1_auto_refresh_tick import _build_web_auth_cookie
    url = BASE_URL + PATH
    data = None
    if manual_request_id is not None:
        _manual_key(manual_request_id)
        if method != 'GET' or dispatch_id is not None:
            raise ValueError('manual preparation requires a read-only request')
        query = {'manual_request_id': manual_request_id}
        if recovery_as_of_date is not None:
            query['recovery_as_of_date'] = _canonical_recovery_date(recovery_as_of_date)
        url += '?' + urlencode(query)
    elif recovery_as_of_date is not None:
        raise ValueError('recovery date requires a manual request ID')
    elif method == 'POST':
        data = _canonical({'dispatch_id': dispatch_id}).encode()
    elif dispatch_id:
        url += '?' + urlencode({'dispatch_id': dispatch_id})
    request = Request(url, data=data, method=method, headers={'Cookie': _build_web_auth_cookie(os.environ), 'Content-Type': 'application/json'})
    with urlopen(request, timeout=15) as response:
        raw = response.read(MAXIMUM + 1)
    if len(raw) > MAXIMUM:
        raise RuntimeError('cycle dispatch response exceeds bound')
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise RuntimeError('cycle dispatch response is invalid')
    return value


def manual_status(runtime, request_id):
    """Same-operation readback, including uncertain pre-acceptance transport."""
    _identity(runtime)
    _manual_key(request_id)
    record = _read_record(Path(runtime))
    if record and _decode(record['dispatch_id']).get('manual_request_id') == request_id:
        if record['phase'] == 'terminal' and record['last_status'] == 'not_accepted':
            return {'status': 'not_accepted', 'accepted': False, 'dispatch_id': record['dispatch_id']}
        return _request('GET', record['dispatch_id'])
    # The one local transport record may now belong to another manual request.
    # Recover this operation by its stable canonical receipt ID and read back
    # its original signed identity; never ask prepare to recreate a dated request.
    key = _manual_key(request_id)
    cycle_id = hashlib.sha256(key.encode()).hexdigest()[:32]
    from packages.application.sheet_vitrina_v1_cycle import CycleReceiptStore
    prior = CycleReceiptStore(runtime, lambda: '').read(cycle_id)
    if prior is not None:
        identity = prior.get('dispatch_id')
        value = _decode(identity)
        if (value['schema'] not in {2, 3} or value.get('manual_request_id') != request_id
                or value.get('request_key') != key or value.get('cycle_id') != cycle_id
                or prior.get('cycle_id') != cycle_id or prior.get('trigger_kind') != 'manual'):
            raise RuntimeError('manual cycle receipt identity changed')
        return _request('GET', identity)
    return _request('GET', manual_request_id=request_id)


def _remember_occupied_tick(runtime, slot_utc, cycle_id, reason='previous_cycle_occupied_tick'):
    from packages.application.business_data_write_barrier import _atomic_write_private_json
    proof = {'slot_utc': slot_utc, 'cycle_id': cycle_id, 'reason': reason}
    path = runtime / OCCUPIED_TICK
    if profile.read_private(path, optional=True) != proof:
        _atomic_write_private_json(path, proof)


def _launcher_calendar_tick():
    return latest_slot(datetime.now(timezone.utc))


def _read_previous(runtime, identity, *, scheduled):
    from packages.application.wb_buyer_cycle_stage import load_policy
    from packages.application.business_data_write_barrier import _atomic_write_private_json
    value = _decode(identity)
    if value['schema'] != 1 or load_policy(runtime)['mode'] != 'cycle':
        return _request('GET', identity)
    path = runtime / READBACK_TICK
    previous = profile.read_private(path, optional=True) or {}
    unresolved = previous.get('slot_utc') if previous.get('cycle_id') == value['cycle_id'] else None
    at_risk_tick = unresolved
    if scheduled:
        # Persist the co-located launcher's tick before GET. It survives a lost
        # reply or process death until the same operation has a known outcome.
        probe = {'cycle_id': value['cycle_id'], 'slot_utc': _launcher_calendar_tick()}
        if probe != previous:
            _atomic_write_private_json(path, probe)
        if not unresolved or unresolved == probe['slot_utc']:
            at_risk_tick = probe['slot_utc']
        else:
            # A prior lost reply may concern an older tick. Check the same
            # host's canonical worker before GET can lose its liveness proof.
            from packages.application.sheet_vitrina_v1_cycle import CycleReceiptStore
            store = CycleReceiptStore(runtime, lambda: '')
            if store.scheduled_cycle_at_boundary(probe['slot_utc']) == value['cycle_id']:
                at_risk_tick = probe['slot_utc']
    result = _request('GET', identity)
    if result.get('dispatch_id') != identity or result.get('accepted') is None:
        return result
    if (scheduled or unresolved) and result.get('occupied_slot_utc'):
        _remember_occupied_tick(runtime, result['occupied_slot_utc'], value['cycle_id'])
    elif at_risk_tick and result.get('unknown_finish_observed_slot'):
        # The server bounds the probe if the host clock moved backwards.
        tick = min(at_risk_tick, result['unknown_finish_observed_slot'])
        if tick > value['slot']:
            _remember_occupied_tick(runtime, tick, value['cycle_id'], 'previous_cycle_end_unknown_at_tick')
    if scheduled or unresolved:
        _atomic_write_private_json(path, {})
    return result


def launch(runtime, *, expected_slot=None, manual_request_id=None, recovery_as_of_date=None):
    """Fixed launcher; a maintenance wakeup may bind its one exact debt slot."""
    runtime = Path(runtime).resolve()
    _identity(runtime)
    recovery = None
    if manual_request_id is not None:
        _manual_key(manual_request_id)
        recovery = CHECKPOINT_REQUEST.fullmatch(manual_request_id)
        if expected_slot is not None and not recovery:
            raise ValueError('manual launch cannot select a scheduled slot')
        if recovery_as_of_date is not None:
            recovery_as_of_date = _canonical_recovery_date(recovery_as_of_date)
    elif recovery_as_of_date is not None:
        raise ValueError('recovery date requires a manual request ID')
    if not selected(runtime):
        raise RuntimeError('selected cycle launcher cannot dispatch the legacy profile')
    if expected_slot is not None and latest_slot(datetime.fromisoformat(expected_slot)) != expected_slot:
        raise ValueError('maintenance launch requires an exact fixed UTC slot')
    try:
        with _launcher_lock(runtime):
            record = _read_record(runtime)
            if recovery:
                if (not record or record['phase'] == 'uncertain'
                        or _decode(record['dispatch_id'])['cycle_id'] != recovery[1]):
                    return {'status':'superseded', 'accepted':False, 'source_effects_started':False}
            if record and manual_request_id is not None:
                recorded = _decode(record['dispatch_id'])
                if (recorded.get('manual_request_id') == manual_request_id
                        and recorded.get('recovery_as_of_date') != recovery_as_of_date):
                    return {'status': 'request_conflict', 'accepted': False,
                            'dispatch_id': record['dispatch_id'], 'reason': 'manual_request_date_changed'}
            if record and record['phase'] != 'terminal':
                # Resolve this same operation first. Unknown/active never
                # authorizes another slot or resend of the old POST.
                try:
                    result = _read_previous(runtime, record['dispatch_id'], scheduled=manual_request_id is None)
                except Exception:
                    return {'status': 'unknown', 'accepted': None, 'dispatch_id': record['dispatch_id']}
                if result.get('dispatch_id') != record['dispatch_id']:
                    raise RuntimeError('cycle transport readback differs')
                terminal = (result.get('accepted') is True and result.get('status') in TERMINAL) or (
                    result.get('accepted') is False and result.get('status') == 'expired_not_accepted')
                phase = 'terminal' if terminal else ('accepted' if result.get('accepted') is True else 'uncertain')
                record = dict(record, phase=phase, last_status=result.get('status', 'unknown'))
                _write_record(runtime, record)
                if not terminal:
                    if manual_request_id is not None and _decode(record['dispatch_id']).get('manual_request_id') != manual_request_id:
                        return {'status': 'blocked_by_previous_cycle', 'accepted': False,
                                'blocking_status': result.get('status'), 'blocking_dispatch_id': record['dispatch_id']}
                    return result
                # A positively terminal old operation must not consume the
                # sole next 3h timer invocation. Prepare once below, then at
                # most one POST for a different server-issued slot identity.
            prepared = (_request('GET', manual_request_id=manual_request_id,
                                 **({'recovery_as_of_date': recovery_as_of_date}
                                    if recovery_as_of_date is not None else {})) if manual_request_id is not None
                        else _request('GET'))
            if manual_request_id is not None and (prepared.get('dispatch_id') is not None or prepared.get('accepted') is True):
                value = _decode(prepared.get('dispatch_id'))
                if (value['schema'] not in {2, 3} or value['manual_request_id'] != manual_request_id
                        or value.get('recovery_as_of_date') != recovery_as_of_date):
                    raise RuntimeError('manual preparation differs from requested operation')
            if prepared.get('status') != 'prepared':
                if manual_request_id is None and prepared.get('reason') == 'previous_cycle_occupied_tick':
                    _remember_occupied_tick(runtime, prepared['slot_utc'], prepared['blocking_cycle_id'])
                return prepared
            identity = prepared['dispatch_id']
            value = _decode(identity)
            if expected_slot is not None and value['slot'] != expected_slot:
                # A delayed GET must not turn recovery into a new calendar tick.
                return {'status': 'wait_next_slot', 'accepted': False, 'source_effects_started': False,
                        'reason': 'prepared_slot_differs_from_maintenance_debt', 'expected_slot': expected_slot}
            if record and record['dispatch_id'] == identity:
                if manual_request_id is not None and record['phase'] == 'terminal' and record['last_status'] == 'not_accepted':
                    return {'status': 'not_accepted', 'accepted': False, 'dispatch_id': identity}
                return _request('GET', identity)
            # Durable write precedes send; process death before send is conservatively uncertain.
            record = {'schema': 1, 'dispatch_id': identity, 'phase': 'uncertain', 'last_status': 'unknown'}
            _write_record(runtime, record)
            try:
                result = _request('POST', identity)
            except Exception:
                return {'status': 'unknown', 'accepted': None, 'dispatch_id': identity}
            if result.get('dispatch_id') != identity:
                raise RuntimeError('cycle transport acceptance identity differs')
            known_noaccept = result.get('accepted') is False and result.get('status') == 'not_accepted'
            terminal = known_noaccept or (result.get('accepted') is True and result.get('status') in TERMINAL)
            phase = 'terminal' if terminal else ('accepted' if result.get('accepted') is True else 'uncertain')
            _write_record(runtime, dict(record, phase=phase, last_status=result.get('status', 'unknown')))
            return result
    except BlockingIOError:
        return {'status': 'busy', 'accepted': False, 'source_effects_started': False}
