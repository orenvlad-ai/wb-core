"""Cycle-owned forward-only buyer queue; no scheduler and no publication authority.

Policy is dormant until an explicit owner switch under heavy EX. Transactions
contain only local bookkeeping. A terminal slot is immutable; next slots carry
its debt as priority, never claim to have measured in the original window.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from typing import Any

from packages.application.business_data_heavy_admission import require_heavy_owner
from packages.application import business_data_schedule_profile as schedule
from packages.application.wb_buyer_authenticated_observations import (
    ensure_schema, classify_observation, load_active_requested_nm_ids,
)
from packages.business_time import business_date_from_timestamp, to_business_datetime

POLICY = '.wb-buyer-cycle-policy.json'
DEFAULT_BUDGET_SECONDS = 2400.0
DEFAULT_RESERVE_SECONDS = 9600.0
MAX_BATCH = 40
HUMAN_STEPS = frozenset({"login_required", "two_factor_required", "security_challenge"})


def utc_now():
    return datetime.now(timezone.utc)


def stamp(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('buyer stage requires aware time')
    return value.astimezone(timezone.utc)


def load_policy(runtime_dir):
    value = schedule.read_private(Path(runtime_dir) / POLICY, optional=True)
    if value is None:
        return {'mode': 'legacy', 'budget_seconds': DEFAULT_BUDGET_SECONDS,
                'reserve_seconds': DEFAULT_RESERVE_SECONDS}
    if value.get('schema') != 1 or value.get('mode') not in {'legacy', 'cycle'}:
        raise ValueError('invalid buyer owner policy')
    for field in ('budget_seconds', 'reserve_seconds'):
        number = value.get(field)
        if type(number) not in (int, float) or not math.isfinite(number) or not 0 < number <= (3600 if field == 'budget_seconds' else 10800):
            raise ValueError('invalid buyer stage budget')
    if value.get('profile') != schedule.fingerprint(schedule.PROFILE):
        raise ValueError('buyer calendar profile changed')
    return value


def legacy_refusal(runtime_dir):
    if load_policy(runtime_dir)['mode'] == 'cycle':
        return {'status': 'cycle_managed', 'source_effects_started': False}
    return None


@contextmanager
def connect(runtime, write=False):
    con = sqlite3.connect(f"file:{runtime.db_path}?mode={'rw' if write else 'ro'}", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    if not write:
        con.execute('PRAGMA query_only=ON')
    try:
        with con:
            yield con
    finally:
        con.close()


def ensure_queue(runtime):
    ensure_schema(runtime)
    with connect(runtime, True) as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS wb_buyer_cycle_slots(
          slot_key TEXT PRIMARY KEY, cycle_id TEXT NOT NULL, slot_utc TEXT NOT NULL,
          business_date TEXT NOT NULL, profile TEXT NOT NULL, auth_reference TEXT NOT NULL,
          profile_reference TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
          cutoff TEXT NOT NULL, measurement_deadline TEXT NOT NULL DEFAULT '',
          started_at TEXT NOT NULL, finished_at TEXT NOT NULL DEFAULT '',
          result_json TEXT NOT NULL DEFAULT '{}', next_batch INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS wb_buyer_cycle_queue(
          slot_key TEXT NOT NULL, nm_id INTEGER NOT NULL, priority INTEGER NOT NULL,
          position INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
          reason TEXT NOT NULL DEFAULT '', discount_reason TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
          run_id TEXT NOT NULL DEFAULT '', origin_slot TEXT NOT NULL, last_attempt_at TEXT NOT NULL DEFAULT '',
          actual_attempt_at TEXT NOT NULL DEFAULT '', last_observation_at TEXT NOT NULL DEFAULT '',
          PRIMARY KEY(slot_key,nm_id));
        CREATE TABLE IF NOT EXISTS wb_buyer_cycle_batches(
          run_id TEXT PRIMARY KEY,slot_key TEXT NOT NULL,batch_number INTEGER NOT NULL,
          business_date TEXT NOT NULL,started_at TEXT NOT NULL,requested_nm_ids_json TEXT NOT NULL,
          batch_nm_ids_json TEXT NOT NULL,reconciled_at TEXT NOT NULL DEFAULT '',reason TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS wb_buyer_cycle_probes(
          slot_key TEXT NOT NULL, context_key TEXT NOT NULL, failures INTEGER NOT NULL DEFAULT 0,
          verified_at TEXT NOT NULL DEFAULT '', PRIMARY KEY(slot_key,context_key));
        CREATE TABLE IF NOT EXISTS wb_buyer_cycle_sessions(
          context_key TEXT PRIMARY KEY, paused INTEGER NOT NULL DEFAULT 0,
          notification_count INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '',
          confirmed_at TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS wb_buyer_cycle_legacy_progress(
          slot_utc TEXT NOT NULL,business_date TEXT NOT NULL,nm_id INTEGER NOT NULL,
          run_id TEXT NOT NULL,payload_json TEXT NOT NULL,imported_at TEXT NOT NULL,
          PRIMARY KEY(slot_utc,business_date,nm_id,run_id));
        CREATE TABLE IF NOT EXISTS wb_buyer_cycle_transitions(
          id INTEGER PRIMARY KEY, changed_at TEXT NOT NULL, mode TEXT NOT NULL,
          reconciled_runs_json TEXT NOT NULL);
        """)
        columns = {row[1] for row in con.execute('PRAGMA table_info(wb_buyer_cycle_queue)')}
        for name in ('last_attempt_at', 'actual_attempt_at', 'last_observation_at', 'discount_reason'):
            if name not in columns:
                con.execute(f"ALTER TABLE wb_buyer_cycle_queue ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
        if 'resolved_by_context' not in {r[1] for r in con.execute('PRAGMA table_info(wb_buyer_cycle_sessions)')}:
            con.execute("ALTER TABLE wb_buyer_cycle_sessions ADD COLUMN resolved_by_context TEXT NOT NULL DEFAULT ''")
        if 'measurement_deadline' not in {r[1] for r in con.execute('PRAGMA table_info(wb_buyer_cycle_slots)')}:
            con.execute("ALTER TABLE wb_buyer_cycle_slots ADD COLUMN measurement_deadline TEXT NOT NULL DEFAULT ''")


def _import_legacy_progress(con, at):
    """Copy immutable accepted facts, never infer observation times from a run.

    A calendar slot is derived from the actual measurement timestamp. Unvisited
    legacy tail stays pending in the new queue; same-slot matching-generation
    successes can be credited without repeating the external reader.
    """
    from packages.application.business_data_cycle_dispatch import latest_slot
    day = business_date_from_timestamp(at.isoformat())
    slot = latest_slot(at)
    rows = con.execute("""SELECT o.run_id,o.nm_id,o.payload_json,o.measured_at
        FROM wb_buyer_authenticated_observations o
        JOIN wb_buyer_authenticated_catalog_batches b USING(run_id)
        WHERE o.business_date=? ORDER BY o.measured_at,o.run_id""", (day,)).fetchall()
    runs = con.execute("""SELECT r.run_id,r.started_at,r.requested_nm_ids_json
        FROM wb_buyer_authenticated_runs r JOIN wb_buyer_authenticated_catalog_batches b USING(run_id)
        WHERE r.business_date=?""", (day,)).fetchall()
    for run in runs:
        if latest_slot(stamp(run['started_at'])) != slot:
            continue
        existing = {row['nm_id'] for row in rows if row['run_id'] == run['run_id']}
        for nm in json.loads(run['requested_nm_ids_json']):
            if nm in existing:
                continue
            payload = {'status': 'pending', 'reason': 'legacy_unvisited_tail', 'measured_at': '',
                       'auth_run_reference': '', 'profile_reference': ''}
            con.execute('INSERT OR IGNORE INTO wb_buyer_cycle_legacy_progress VALUES(?,?,?,?,?,?)',
                        (slot, day, nm, run['run_id'], json.dumps(payload), at.isoformat()))
    for row in rows:
        try:
            measured = stamp(row['measured_at'])
        except (TypeError, ValueError):
            continue
        if measured > at or latest_slot(measured) != slot:
            continue
        con.execute('INSERT OR IGNORE INTO wb_buyer_cycle_legacy_progress VALUES(?,?,?,?,?,?)',
                    (slot, day, row['nm_id'], row['run_id'], row['payload_json'], at.isoformat()))


def _credit_legacy_progress(con, slot_key, slot_utc, day, auth_reference, profile_reference):
    if not auth_reference or not profile_reference:
        return
    rows = con.execute('SELECT * FROM wb_buyer_cycle_legacy_progress WHERE slot_utc=? AND business_date=? ORDER BY imported_at,run_id', (slot_utc, day)).fetchall()
    best = {}
    attempts = {}
    for row in rows:
        payload = json.loads(row['payload_json'])
        if payload.get('reason') == 'legacy_unvisited_tail':
            con.execute("UPDATE wb_buyer_cycle_queue SET reason='legacy_unvisited_tail',run_id=? WHERE slot_key=? AND nm_id=? AND state='pending' AND attempts=0 AND run_id=''",
                        (row['run_id'], slot_key, row['nm_id']))
        if (payload.get('auth_run_reference'), payload.get('profile_reference')) != (auth_reference, profile_reference):
            continue
        if payload.get('status') != 'observed':
            if row['nm_id'] not in attempts or payload.get('measured_at', '') > attempts[row['nm_id']][0]:
                attempts[row['nm_id']] = payload.get('measured_at', ''), row['run_id'], payload.get('reason', '')
            continue
        if payload.get('currency') != 'RUB':
            continue
        measured = payload.get('measured_at', '')
        if row['nm_id'] not in best or measured > best[row['nm_id']][0]:
            best[row['nm_id']] = measured, row['run_id'], (payload.get('effective_discount_reason', '') if payload.get('effective_nonwallet_discount') is None else '')
    for nm, (measured, run_id, discount_reason) in best.items():
        con.execute("""UPDATE wb_buyer_cycle_queue SET state='observed',reason='',run_id=?,discount_reason=?,
            last_attempt_at=?,actual_attempt_at=?,last_observation_at=?
            WHERE slot_key=? AND nm_id=? AND state='pending' AND attempts=0""",
                    (run_id, discount_reason, measured, measured, measured, slot_key, nm))
    for nm, (measured, run_id, reason) in attempts.items():
        if nm in best and measured <= best[nm][0]:
            continue
        actual = measured if reason in {'authenticated_price_unavailable', 'authenticated_price_probe_failed'} else ''
        con.execute("""UPDATE wb_buyer_cycle_queue SET reason=?,actual_attempt_at=?,run_id=?
            WHERE slot_key=? AND nm_id=? AND attempts=0""", (reason, actual, run_id, slot_key, nm))


def _reconcile_running_runs(con, at):
    """Bookkeeping only; caller must prove no live producer before entering."""
    runs = con.execute("SELECT * FROM wb_buyer_authenticated_runs WHERE status='running'").fetchall()
    reconciled = []
    for run in runs:
        seen = {r[0] for r in con.execute("SELECT nm_id FROM wb_buyer_authenticated_observations WHERE run_id=? AND (status='observed' OR json_extract(payload_json,'$.reason')='authenticated_price_unavailable')", (run['run_id'],))}
        pending = [nm for nm in json.loads(run['requested_nm_ids_json']) if nm not in seen]
        con.execute("UPDATE wb_buyer_authenticated_runs SET status='partial',finished_at=? WHERE run_id=?", (stamp(at).isoformat(), run['run_id']))
        con.execute('UPDATE wb_buyer_authenticated_catalog_batches SET remaining_nm_ids_json=? WHERE run_id=?', (json.dumps(pending), run['run_id']))
        reconciled.append({'run_id': run['run_id'], 'remaining_nm_ids': pending})
    return reconciled


def switch_owner(runtime, *, mode, budget_seconds=DEFAULT_BUDGET_SECONDS,
                 reserve_seconds=DEFAULT_RESERVE_SECONDS, now=utc_now):
    """EX proves the previous writer exited; reconcile crash debt before switch.

    No timer changes. Both old/new entrypoints check the same atomic selector
    after acquiring EX, eliminating a pre-switch decision/start race.
    """
    root = Path(runtime.runtime_dir).resolve()
    require_heavy_owner(root)
    if mode not in {'legacy', 'cycle'}:
        raise ValueError('invalid buyer owner')
    if mode == 'cycle' and schedule.load_selector(root) is None:
        raise ValueError('buyer cycle requires the selected calendar')
    value = {'schema': 1, 'mode': mode, 'profile': schedule.fingerprint(schedule.PROFILE),
             'budget_seconds': budget_seconds, 'reserve_seconds': reserve_seconds}
    for key in ('budget_seconds', 'reserve_seconds'):
        if type(value[key]) not in (int, float) or not math.isfinite(value[key]) or not 0 < value[key] <= (3600 if key == 'budget_seconds' else 10800):
            raise ValueError('invalid buyer budget')
    ensure_queue(runtime)
    with connect(runtime, True) as con:
        reconciled = _reconcile_running_runs(con, stamp(now()))
        if mode == 'cycle':
            _import_legacy_progress(con, stamp(now()))
        con.execute('INSERT INTO wb_buyer_cycle_transitions(changed_at,mode,reconciled_runs_json) VALUES(?,?,?)',
                    (stamp(now()).isoformat(), mode, json.dumps(reconciled)))
    fd, name = tempfile.mkstemp(prefix=POLICY + '.', dir=root)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, root / POLICY)
        directory = os.open(root, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)
    return dict(value, reconciled_runs=reconciled)


def _slot_expiry(slot):
    from packages.application.business_data_cycle_dispatch import latest_slot
    boundary = stamp(latest_slot(stamp(slot['slot_utc']))) + timedelta(hours=3)
    if slot['measurement_deadline']:
        return stamp(slot['measurement_deadline'])
    return min(stamp(slot['cutoff']), boundary)


def _close_accepted_batches(con, slot, instant, reason):
    """Close unfinished runs proven to belong to this slot's accepted batches."""
    batches = con.execute("""SELECT b.*,r.business_date AS run_date,r.started_at AS run_started,
        r.requested_nm_ids_json AS run_roster,r.status AS run_status
        FROM wb_buyer_cycle_batches b JOIN wb_buyer_authenticated_runs r USING(run_id)
        WHERE b.slot_key=?""", (slot['slot_key'],)).fetchall()
    closed = []
    for batch in batches:
        expected_id = f"buyer-cycle-{slot['slot_key']}-{batch['batch_number']}"
        roster = json.loads(batch['requested_nm_ids_json'])
        proven = (batch['run_id'] == expected_id and batch['business_date'] == batch['run_date'] == slot['business_date']
                  and batch['started_at'] == batch['run_started']
                  and batch['requested_nm_ids_json'] == batch['run_roster']
                  and set(json.loads(batch['batch_nm_ids_json'])) <= set(roster))
        if batch['run_status'] == 'running' and proven:
            con.execute("UPDATE wb_buyer_authenticated_runs SET status='partial',finished_at=? WHERE run_id=? AND status='running'",
                        (instant.isoformat(), batch['run_id']))
            con.execute("UPDATE wb_buyer_cycle_batches SET reconciled_at=?,reason=? WHERE run_id=?",
                        (instant.isoformat(), reason, batch['run_id']))
            closed.append(batch['run_id'])
    return batches, closed


def _reconcile_expired_slots(runtime, *, active_slot_utc, detected_at):
    """Administrative closure under the next accepted cycle's real EX.

    Accepted rows, actual attempt times and publications remain untouched.
    A run may close only with its atomic batch acceptance proof, never by a
    name prefix or a possibly unrelated legacy/catalog run.
    """
    if require_heavy_owner(Path(runtime.runtime_dir)).operation != 'cycle':
        raise RuntimeError('buyer expiry requires the admitted cycle worker')
    instant, active = stamp(detected_at), stamp(active_slot_utc)
    with connect(runtime, True) as con:
        slots = con.execute("SELECT * FROM wb_buyer_cycle_slots WHERE status='collecting'").fetchall()
        for slot in slots:
            if stamp(slot['slot_utc']) >= active or _slot_expiry(slot) > instant:
                continue
            batches, closed = _close_accepted_batches(con, slot, instant, 'cycle_slot_expired')
            jobs = [dict(r) for r in con.execute('SELECT * FROM wb_buyer_cycle_queue WHERE slot_key=? ORDER BY priority DESC,position,nm_id', (slot['slot_key'],))]
            pending = [r['nm_id'] for r in jobs if r['state'] == 'pending']
            from packages.application.business_data_cycle_dispatch import latest_slot
            retry_at = stamp(latest_slot(stamp(slot['slot_utc']))) + timedelta(hours=3)
            result = dict(status='partial',reason='cycle_slot_expired',interrupted=True,
                interruption_detected_at=instant.isoformat(),actual_finished_at_unknown=True,
                reconciled_by_cycle_slot=active_slot_utc,closed_unfinished_run_ids=closed,
                slot_key=slot['slot_key'],cycle_id=slot['cycle_id'],slot_utc=slot['slot_utc'],business_date=slot['business_date'],
                eligible_roster_known=bool(jobs),expected_nm_ids=[r['nm_id'] for r in jobs],pending_nm_ids=pending,
                observed_nm_ids=[r['nm_id'] for r in jobs if r['state']=='observed'],
                unavailable_nm_ids=[r['nm_id'] for r in jobs if r['state']=='unavailable'],
                run_ids=sorted({r['run_id'] for r in jobs if r['run_id']}|{r['run_id'] for r in batches}),
                auth_run_reference=slot['auth_reference'],profile_reference=slot['profile_reference'],
                completeness_policy='shadow',finished_at=instant.isoformat(),
                original_next_retry_at=retry_at.isoformat() if pending else '',next_retry_at='',
                next_retry=('historical_diagnostic_only' if business_date_from_timestamp(instant.isoformat()) != slot['business_date']
                            else 'carried_to_accepted_cycle') if pending else '',
                historical_debt=bool(pending and business_date_from_timestamp(instant.isoformat()) != slot['business_date']) if jobs else None,
                item_states=[dict(nm_id=r['nm_id'],state=r['state'],reason=r['reason'],discount_reason=r['discount_reason'],
                                  attempted_at=r['actual_attempt_at'],last_observation_at=r['last_observation_at'],
                                  origin_slot=r['origin_slot'],run_id=r['run_id']) for r in jobs])
            con.execute("UPDATE wb_buyer_cycle_slots SET status='partial',reason='cycle_slot_expired',finished_at=?,result_json=? WHERE slot_key=? AND status='collecting'",
                        (instant.isoformat(),json.dumps(result,sort_keys=True),slot['slot_key']))


def queue_readback(runtime, *, now=utc_now):
    """Operator diagnostic read; persistent human notices never send messages."""
    with connect(runtime) as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='wb_buyer_cycle_slots'").fetchone():
            return {'slots': [], 'human_attention': []}
        # Status also serves read-only installations whose queue predates the stage deadline.
        columns = {row[1] for row in con.execute('PRAGMA table_info(wb_buyer_cycle_slots)')}
        deadline_column = 'measurement_deadline' if 'measurement_deadline' in columns else "''"
        slots = [dict(row) for row in con.execute(f"""SELECT slot_key,cycle_id,slot_utc,business_date,
            status,reason,cutoff,started_at,finished_at,{deadline_column} AS measurement_deadline,
            CASE WHEN reason='cycle_slot_expired' THEN result_json ELSE '{{}}' END AS result_json
            FROM wb_buyer_cycle_slots ORDER BY slot_utc DESC LIMIT 16""")]
        observed_at = stamp(now())
        for slot in slots:
            result = json.loads(slot.pop('result_json'))
            if slot['reason'] == 'cycle_slot_expired':
                for name in ('actual_finished_at_unknown', 'interruption_detected_at', 'original_next_retry_at',
                             'next_retry', 'next_retry_at', 'historical_debt', 'reconciled_by_cycle_slot'):
                    if name in result:
                        slot[name] = result[name]
            slot['pending_nm_ids'] = [row[0] for row in con.execute("SELECT nm_id FROM wb_buyer_cycle_queue WHERE slot_key=? AND state='pending' ORDER BY priority DESC,position", (slot['slot_key'],))]
            slot['eligible_roster_known'] = bool(con.execute('SELECT 1 FROM wb_buyer_cycle_queue WHERE slot_key=? LIMIT 1', (slot['slot_key'],)).fetchone())
            slot['stored_status'] = slot['status']
            slot['expires_at'] = _slot_expiry(slot).isoformat()
            if slot['status'] == 'collecting' and _slot_expiry(slot) <= observed_at:
                slot.update(status='partial',reason='cycle_slot_expired',interrupted=True,
                            readback_observed_at=observed_at.isoformat(),administrative_closure_pending=True,
                            actual_finished_at_unknown=True,interruption_detected_at='',
                            historical_debt=bool(slot['pending_nm_ids'] and business_date_from_timestamp(observed_at.isoformat()) != slot['business_date']) if slot['eligible_roster_known'] else None)
        notices = [dict(row) for row in con.execute('SELECT context_key,reason,notification_count,confirmed_at FROM wb_buyer_cycle_sessions WHERE paused=1')]
        return {'slots': slots, 'human_attention': notices}


def managed_slot_already_accepted(runtime, observed_at):
    from packages.application.business_data_cycle_dispatch import latest_slot
    instant = stamp(observed_at)
    slot = latest_slot(instant)
    with connect(runtime) as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='wb_buyer_cycle_slots'").fetchone():
            return False
        prior = con.execute('SELECT * FROM wb_buyer_cycle_slots WHERE slot_utc<=? ORDER BY slot_utc DESC LIMIT 1',
                            (slot,)).fetchone()
        if prior is None:
            return False
        if prior['slot_utc'] == slot:
            return True
        # A late stage can use part of the following slot. On rollback, let
        # legacy take the next unused one, including after an uncertain exit.
        end = prior['finished_at']
        if not end and 'measurement_deadline' in prior.keys():
            end = prior['measurement_deadline']
        return bool(end and stamp(prior['started_at']) <= instant and stamp(end) > stamp(slot))


def confirm_session(runtime, *, auth_run_reference, profile_reference, now=utc_now):
    require_heavy_owner(Path(runtime.runtime_dir))
    ensure_queue(runtime)
    if not auth_run_reference or not profile_reference:
        raise ValueError('buyer confirmed generation missing')
    context = json.dumps([auth_run_reference, profile_reference])
    with connect(runtime, True) as con:
        # A completed human login issues a new auth_run_reference on the same
        # durable profile. Keep its predecessor and record which proof resolved it.
        con.execute("""UPDATE wb_buyer_cycle_sessions SET paused=0,confirmed_at=?,resolved_by_context=?
            WHERE paused=1 AND json_extract(context_key,'$[1]')=?""",
                    (stamp(now()).isoformat(), context, profile_reference))


def _key(slot_utc, day):
    return hashlib.sha256(json.dumps([schedule.fingerprint(schedule.PROFILE), slot_utc, day]).encode()).hexdigest()[:32]


def _state(runtime, slot_key):
    with connect(runtime) as con:
        slot = con.execute('SELECT * FROM wb_buyer_cycle_slots WHERE slot_key=?', (slot_key,)).fetchone()
        rows = con.execute('SELECT * FROM wb_buyer_cycle_queue WHERE slot_key=? ORDER BY priority DESC,position,nm_id', (slot_key,)).fetchall()
        return dict(slot), [dict(r) for r in rows]


def collect_cycle_stage(runtime, *, cycle_id, slot_utc, business_date, publication_cutoff=None,
                        requested_nm_ids=None, priority_nm_ids=None, profile_reference=None,
                        auth_run_reference=None, buyer_read=None, buyer_command=None,
                        seller_source=None, guest_read=None, now=utc_now, monotonic=time.monotonic):
    """Give the admitted stage one bounded window, including setup and retries.

    buyer_command is the external-boundary simulator seam. It receives actual
    heavy/procedure FDs and must verify them before reading JSON stdin. Normal
    production uses the same bounded inherited-reader transport for Chrome.
    """
    root = Path(runtime.runtime_dir).resolve()
    if require_heavy_owner(root).operation != 'cycle':
        raise RuntimeError('buyer stage requires the admitted cycle worker')
    entered_monotonic = monotonic()
    started = stamp(now())
    policy = load_policy(root)
    if policy['mode'] != 'cycle':
        return {'status': 'legacy_owned', 'source_effects_started': False}
    if schedule.load_selector(root) is None:
        raise ValueError('buyer stage calendar is not selected')
    if business_date != business_date_from_timestamp(started.isoformat()):
        return {'status': 'saved_input_only', 'source_effects_started': False}
    ensure_queue(runtime)
    _reconcile_expired_slots(runtime, active_slot_utc=slot_utc, detected_at=started)
    slot_key = _key(slot_utc, business_date)
    with connect(runtime) as con:
        prior = con.execute('SELECT * FROM wb_buyer_cycle_slots WHERE slot_key=?', (slot_key,)).fetchone()
        if prior is not None and prior['status'] != 'collecting':
            return json.loads(prior['result_json'])
        if prior is not None:
            saved = con.execute('SELECT nm_id,priority FROM wb_buyer_cycle_queue WHERE slot_key=?', (slot_key,)).fetchall()
            if saved:
                requested_nm_ids = [row['nm_id'] for row in saved]
                priority_nm_ids = [row['nm_id'] for row in saved if row['priority']]
    original_started = stamp(prior['started_at']) if prior else started
    reserve = timedelta(seconds=policy['reserve_seconds'])
    requested_deadline = original_started + timedelta(seconds=policy['budget_seconds'])
    cutoff = stamp(prior['cutoff']) if prior else requested_deadline + reserve
    if publication_cutoff is not None:
        if prior and stamp(publication_cutoff) != cutoff:
            raise ValueError('buyer accepted slot cutoff changed')
        cutoff = stamp(publication_cutoff)
    measurement_deadline = (stamp(prior['measurement_deadline']) if prior and prior['measurement_deadline']
                            else min(requested_deadline, cutoff - reserve))
    next_day = to_business_datetime(original_started).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    measurement_deadline = min(measurement_deadline, stamp(next_day))
    roster = sorted(set(requested_nm_ids if requested_nm_ids is not None else load_active_requested_nm_ids(runtime)))
    if len(roster) > 1000 or any(type(nm) is not int or not 0 < nm < 10**12 for nm in roster):
        raise ValueError('invalid buyer stage roster')
    if priority_nm_ids is None:
        from packages.application.wb_buyer_cycle_priority import load_priority
        priorities = load_priority(runtime, business_date, started, roster)
    else:
        priorities = {'priority_nm_ids': priority_nm_ids, 'by_nm_id': {}, 'mode': 'shadow'}
    priority = set(priorities['priority_nm_ids']) & set(roster)
    # Commit the window and expected queue together before any external probe.
    with connect(runtime, True) as con:
        if prior is None:
            con.execute("""INSERT INTO wb_buyer_cycle_slots(slot_key,cycle_id,slot_utc,business_date,
                profile,auth_reference,profile_reference,status,cutoff,measurement_deadline,started_at)
                VALUES(?,?,?,?,?,?,?,'collecting',?,?,?)""",
                (slot_key, cycle_id, slot_utc, business_date, schedule.fingerprint(schedule.PROFILE),
                 auth_run_reference or '', profile_reference or '', cutoff.isoformat(),
                 measurement_deadline.isoformat(), started.isoformat()))
        elif not prior['measurement_deadline']:
            con.execute('UPDATE wb_buyer_cycle_slots SET measurement_deadline=? WHERE slot_key=?',
                        (measurement_deadline.isoformat(), slot_key))
        # Observation age, not retries, rotates the tail of active SKUs.
        seen = dict(con.execute("SELECT nm_id,MAX(measured_at) FROM wb_buyer_authenticated_observations WHERE business_date=? AND (status='observed' OR json_extract(payload_json,'$.reason') IN ('authenticated_price_unavailable','authenticated_price_probe_failed')) GROUP BY nm_id", (business_date,)))
        attempted = dict(con.execute("SELECT q.nm_id,MAX(q.last_attempt_at) FROM wb_buyer_cycle_queue q JOIN wb_buyer_cycle_slots s USING(slot_key) WHERE s.business_date=? AND s.slot_key<>? GROUP BY q.nm_id", (business_date, slot_key)))
        for nm, when in attempted.items():
            seen[nm] = max(seen.get(nm, ''), when)
        previous = con.execute("""SELECT q.nm_id,q.origin_slot,q.state FROM wb_buyer_cycle_queue q
            JOIN wb_buyer_cycle_slots s USING(slot_key) WHERE s.business_date=? AND s.slot_utc<?
            ORDER BY s.slot_utc""", (business_date, slot_utc))
        origins = {}
        for row in previous:
            if row['state'] == 'pending':
                origins[row['nm_id']] = row['origin_slot']
            else:
                origins.pop(row['nm_id'], None)
        ordered = sorted(roster, key=lambda nm: (seen.get(nm, ''), nm))
        for pos, nm in enumerate(ordered):
            con.execute('INSERT OR IGNORE INTO wb_buyer_cycle_queue(slot_key,nm_id,priority,position,origin_slot) VALUES(?,?,?,?,?)',
                        (slot_key, nm, int(nm in priority), pos, origins.get(nm, slot_utc)))
    budget = max(0.0, (measurement_deadline - max(started, original_started)).total_seconds())
    deadline = entered_monotonic + budget

    def remaining():
        return max(0.0, min(deadline - monotonic(), (measurement_deadline - stamp(now())).total_seconds()))

    def window_stop():
        if business_date_from_timestamp(stamp(now()).isoformat()) != business_date:
            return 'business_day_changed'
        return 'budget_exhausted' if remaining() <= 0 else ''

    from apps import wb_buyer_chrome_price as chrome
    from apps.wb_buyer_authenticated_collect import _sanitize_seller_goods
    context = {}
    if profile_reference is None or auth_run_reference is None:
        context_budget = min(5.0, remaining())
        if prior and context_budget == 0:
            context = {'profile_reference': prior['profile_reference'], 'auth_run_reference': prior['auth_reference']}
        else:
            context = chrome.read_cycle_context(runtime_dir=root, budget_seconds=context_budget)
        profile_reference = context['profile_reference'] if profile_reference is None else profile_reference
        auth_run_reference = context['auth_run_reference'] if auth_run_reference is None else auth_run_reference
    from packages.application import wb_login
    generation = wb_login.buyer_profile(auth_run_reference, profile_reference)
    access = wb_login.read(root, "buyer")
    confirmed = (generation and generation == access.get("confirmed_profile") and not access.get("incident")
                 and access.get("confirmed_at"))
    requested_at = access.get("requested_at", "") if access.get("incident") else ""
    context_key = json.dumps([auth_run_reference, profile_reference])
    with connect(runtime, True) as con:
        if prior is None:
            con.execute('UPDATE wb_buyer_cycle_slots SET auth_reference=?,profile_reference=? WHERE slot_key=?',
                        (auth_run_reference, profile_reference, slot_key))
        elif (prior['auth_reference'], prior['profile_reference']) != (auth_run_reference, profile_reference):
            # Old observations remain immutable. Only outstanding progress for
            # this still-open slot is invalidated; elapsed budget is retained.
            con.execute("""UPDATE wb_buyer_cycle_queue SET state='pending',reason='context_changed',
                attempts=0,run_id='',last_attempt_at='',actual_attempt_at='',last_observation_at='',discount_reason=''
                WHERE slot_key=?""", (slot_key,))
            con.execute('UPDATE wb_buyer_cycle_slots SET auth_reference=?,profile_reference=?,next_batch=next_batch+1 WHERE slot_key=?',
                        (auth_run_reference, profile_reference, slot_key))
        _credit_legacy_progress(con, slot_key, slot_utc, business_date, auth_run_reference, profile_reference)
        con.execute('INSERT OR IGNORE INTO wb_buyer_cycle_sessions(context_key) VALUES(?)', (context_key,))
        # Same-profile revalidation can also settle a pause. Only the cycle
        # owner mutates the queue, and a terminal slot is never reopened.
        if confirmed:
            con.execute("""UPDATE wb_buyer_cycle_sessions SET paused=0,confirmed_at=?,resolved_by_context=?
                WHERE paused=1 AND json_extract(context_key,'$[1]')=?""",
                (confirmed, context_key, profile_reference))
        elif (not access.get("incident") and auth_run_reference and profile_reference and context.get('confirmed_run') == auth_run_reference
                and context.get('profile_reference') == profile_reference):
            con.execute("""UPDATE wb_buyer_cycle_sessions SET paused=0,confirmed_at=?,resolved_by_context=?
                WHERE paused=1 AND context_key<>? AND json_extract(context_key,'$[1]')=?""",
                (stamp(now()).isoformat(), context_key, context_key, profile_reference))
        pause_row = con.execute("""SELECT reason FROM wb_buyer_cycle_sessions
            WHERE paused=1 AND (context_key=? OR (?<>'' AND json_extract(context_key,'$[1]')=?))
            ORDER BY context_key=? DESC LIMIT 1""",
            (context_key, profile_reference, profile_reference, context_key)).fetchone()
        paused = pause_row is not None
        con.execute('INSERT OR IGNORE INTO wb_buyer_cycle_probes(slot_key,context_key) VALUES(?,?)',
                    (slot_key, context_key))
        session_retries, verified_at = con.execute(
            'SELECT failures,verified_at FROM wb_buyer_cycle_probes WHERE slot_key=? AND context_key=?',
            (slot_key, context_key)).fetchone()
    reason = 'human_confirmation_required' if paused else ('session_unavailable' if session_retries >= 2 else '')
    run_ids = []
    consecutive_empty_batches = 0
    notifications = 0

    def quote(ids):
        seller = {}
        try:
            if seller_source is not None:
                from packages.contracts.prices_snapshot_block import PricesSnapshotRequest
                raw = seller_source.fetch(PricesSnapshotRequest(snapshot_type='current', snapshot_date=business_date, nm_ids=ids))
                received_at = stamp(now()).isoformat()
            else:
                transport = chrome.read_cycle_seller(ids, business_date=business_date, runtime_dir=root, budget_seconds=min(15, remaining()))
                raw, received_at = transport['goods'], transport['received_at']
            seller = _sanitize_seller_goods(raw, ids, received_at)
        except Exception:
            pass
        return seller

    from packages.application.sheet_vitrina_v1_cycle_guest import GuestStage
    guest = (GuestStage(runtime, guest_read, slot_key, business_date, roster, now, measurement_deadline)
             if guest_read is not None else None)
    while not reason:
        reason = window_stop()
        if reason:
            break
        slot, jobs = _state(runtime, slot_key)
        pending = sorted((r for r in jobs if r['state'] == 'pending' and r['attempts'] < 2),
                         key=lambda r: (-r['priority'], r['attempts'], r['position'], r['nm_id']))
        if not pending:
            reason = 'attempt_limit' if any(r['state'] == 'pending' for r in jobs) else 'complete'
            break
        ids = [r['nm_id'] for r in pending[:MAX_BATCH]]
        batch = slot['next_batch']
        run_id = f'buyer-cycle-{slot_key}-{batch}'
        with connect(runtime, True) as con:
            admitted_at = stamp(now()).isoformat()
            encoded_roster = json.dumps(roster)
            accepted_run = con.execute("INSERT OR IGNORE INTO wb_buyer_authenticated_runs(run_id,business_date,started_at,status,requested_nm_ids_json) VALUES(?,?,?,'running',?)",
                        (run_id, business_date, admitted_at, encoded_roster))
            if accepted_run.rowcount == 1:
                con.execute('INSERT INTO wb_buyer_cycle_batches(run_id,slot_key,batch_number,business_date,started_at,requested_nm_ids_json,batch_nm_ids_json) VALUES(?,?,?,?,?,?,?)',
                            (run_id, slot_key, batch, business_date, admitted_at, encoded_roster, json.dumps(ids)))
            # Restart observes the accepted batch before retry; committed rows
            # are never requested or counted a second time.
            persisted = {r[0] for r in con.execute('SELECT nm_id FROM wb_buyer_authenticated_observations WHERE run_id=?', (run_id,))}
        ids = [nm for nm in ids if nm not in persisted]
        if not ids:
            with connect(runtime, True) as con:
                con.execute('UPDATE wb_buyer_cycle_slots SET next_batch=next_batch+1 WHERE slot_key=?', (slot_key,))
            continue
        reason = window_stop()
        if reason:
            break
        seller = quote(ids)
        reason = window_stop()
        if reason:
            break
        rows = []

        def authenticated_read():
            nonlocal rows
            if window_stop():
                return
            try:
                if buyer_command is not None:
                    output, code = chrome.run_inherited_reader(root, buyer_command, budget_seconds=remaining(),
                        input_payload={'nm_ids': ids, 'business_date': business_date, 'now': stamp(now()).isoformat(),
                                       'profile_reference': profile_reference, 'auth_run_reference': auth_run_reference})
                    rows = list(chrome._parse_batch_lines(output, ids).values())
                elif buyer_read is not None:
                    rows = buyer_read(ids, budget_seconds=remaining())
                else:
                    rows = chrome.read_prices(ids, runtime_dir=root, budget_seconds=remaining())
            except Exception:
                rows = []

        if guest:
            guest.collect(ids, seller, remaining, during=authenticated_read, run_id=run_id)
        else:
            authenticated_read()
        by_nm = {r['nm_id']: r for r in rows if isinstance(r, dict) and r.get('nm_id') in ids}
        batch_session = ''
        checks = set()
        batch_contexts = {(str(row.get('auth_run_reference', auth_run_reference)), str(row.get('profile_reference', profile_reference))) for row in by_nm.values()}
        context_changed = bool(batch_contexts and batch_contexts != {(auth_run_reference, profile_reference)})
        observations = []
        queue_updates = []
        unbound_pair = False
        for nm in ids:
            row = dict(by_nm.get(nm) or {'nm_id': nm, 'measured_at': stamp(now()).isoformat(),
                       'status': 'price_unavailable', 'reason': 'buyer_reader_failed'})
            row.setdefault('auth_run_reference', auth_run_reference)
            row.setdefault('profile_reference', profile_reference)
            try:
                observed_at = stamp(row.get('measured_at', stamp(now()).isoformat()))
            except (TypeError, ValueError, AttributeError):
                row = {'nm_id': nm, 'status': 'price_unavailable', 'reason': 'invalid_reader_result',
                       'measured_at': stamp(now()).isoformat(), 'profile_reference': profile_reference,
                       'auth_run_reference': auth_run_reference}
                observed_at = stamp(now())
            # A result arriving after the measured window is diagnostic only.
            outside_window = (business_date_from_timestamp(observed_at.isoformat()) != business_date or observed_at >= measurement_deadline
                              or observed_at > stamp(now()) or observed_at < started)
            if outside_window:
                row.update(status='price_unavailable', reason='outside_measurement_window')
            generation_proved = bool(row['auth_run_reference'] and row['profile_reference'])
            if row.get('status') == 'observed' and not generation_proved:
                row.update(status='price_unavailable', reason='buyer_generation_unconfirmed')
                unbound_pair = True
            # A delayed access check cannot borrow the timestamp of a later
            # price. Older readers without a separate field report one instant.
            try:
                checked_time = stamp(row.get("session_checked_at", observed_at))
            except (ValueError, TypeError, AttributeError, OverflowError):
                checked_time = None
                row.pop("session_checked_at", None)
            observation = classify_observation(nm_id=nm, buyer=row, seller=seller.get(nm))
            why = observation["reason"]
            usable = (generation_proved and not context_changed and not outside_window
                      and checked_time is not None and started <= checked_time <= stamp(now()))
            requested = {"buyer_human_login_required": "login_required", "buyer_two_factor_required": "two_factor_required",
                         "buyer_security_challenge": "security_challenge"}.get(why)
            if requested and usable:
                checked = checked_time.isoformat()
                if not requested_at or checked_time >= stamp(requested_at):
                    requested_at = checked
                checks.add((checked, requested))
            elif requested:
                batch_session = batch_session or "session_unavailable"
            elif (usable and row.get("authenticated_session_proof") is True
                    and row.get("session_status") == "authenticated_surface"):
                checked = checked_time.isoformat()
                if not verified_at or checked_time > stamp(verified_at):
                    verified_at = checked
                checks.add((checked, "valid"))
            elif why in {"buyer_recovery_in_progress", "buyer_session_automation_busy"}:
                batch_session = batch_session or "operator_busy"
            elif any(word in why for word in ("login_required", "login_redirect", "session_expired", "session_probe_failed")):
                batch_session = batch_session or "session_unavailable"
            real_card = (row.get('card_attempted') is True or observation['status'] == 'observed') and not outside_window
            terminal = observation['status'] == 'observed' or (real_card and generation_proved and why == 'authenticated_price_unavailable')
            discount_reason = (observation['effective_discount_reason'] if observation['status'] == 'observed'
                               and observation['effective_nonwallet_discount'] is None else '')
            queue_updates.append((nm, observation['status'], terminal, why, discount_reason, observed_at.isoformat() if real_card else ''))
            if real_card and generation_proved:
                observations.append(observation)
        # The reader emits explicit requests immediately. Fold batch evidence
        # by check time too, including test/legacy transports and partial batches.
        for checked, access_state in sorted(checks, key=lambda item: (stamp(item[0]), item[1] in HUMAN_STEPS, item[1])):
            wb_login.observe(root, "buyer", access_state, checked, generation, "source")
            if access_state in HUMAN_STEPS:
                batch_session = access_state
            elif batch_session in HUMAN_STEPS:
                batch_session = ""
        if batch_session in HUMAN_STEPS:
            latest = wb_login.read(root, "buyer")
            if latest.get("confirmed_at") and stamp(latest["confirmed_at"]) > stamp(requested_at):
                batch_session = "session_unavailable"
        with connect(runtime, True) as con:
            for obs in observations:
                raw = json.dumps(obs, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                if len(raw) > 16384:
                    raise ValueError('buyer observation exceeds bound')
                con.execute('INSERT OR IGNORE INTO wb_buyer_authenticated_observations(run_id,nm_id,business_date,measured_at,status,payload_json) VALUES(?,?,?,?,?,?)',
                            (run_id, obs['nm_id'], business_date_from_timestamp(obs['measured_at']), obs['measured_at'], obs['status'], raw))
            batch_attempts = 0
            dispatched_at = stamp(now()).isoformat()
            for nm, observed_status, terminal, why, discount_reason, actual_at in queue_updates:
                if not actual_at:
                    # Dispatch rotates the queue. Only a card check replaces prior evidence.
                    con.execute("""UPDATE wb_buyer_cycle_queue SET last_attempt_at=?,
                        reason=CASE WHEN actual_attempt_at='' THEN ? ELSE reason END,
                        run_id=CASE WHEN actual_attempt_at='' THEN ? ELSE run_id END
                        WHERE slot_key=? AND nm_id=?""", (dispatched_at, why, run_id, slot_key, nm))
                    continue
                batch_attempts += 1
                con.execute("""UPDATE wb_buyer_cycle_queue SET state=?,reason=?,discount_reason=?,attempts=attempts+1,
                    run_id=?,last_attempt_at=?,actual_attempt_at=?,last_observation_at=? WHERE slot_key=? AND nm_id=?""",
                    ('observed' if observed_status == 'observed' else 'unavailable' if terminal else 'pending',
                     why, discount_reason, run_id, dispatched_at, actual_at,
                     actual_at if observed_status == 'observed' else '', slot_key, nm))
            if context_changed:
                con.execute("""UPDATE wb_buyer_cycle_queue SET state='pending',reason='context_changed',discount_reason='',
                    actual_attempt_at='',last_observation_at='' WHERE slot_key=?""", (slot_key,))
            complete = con.execute("SELECT COUNT(*) FROM wb_buyer_cycle_queue WHERE slot_key=? AND state<>'observed'", (slot_key,)).fetchone()[0] == 0
            good_batch = len(observations) == len(ids) and all(o['status'] == 'observed' and o['reader_lifecycle_status'] == 'clean' for o in observations)
            run_status = ('completed' if complete else 'batch_completed') if good_batch else 'partial'
            con.execute("UPDATE wb_buyer_authenticated_runs SET status=?,finished_at=? WHERE run_id=?", (run_status, stamp(now()).isoformat(), run_id))
            con.execute('UPDATE wb_buyer_cycle_slots SET next_batch=next_batch+1 WHERE slot_key=?', (slot_key,))
            con.execute('''UPDATE wb_buyer_cycle_probes SET failures=failures+?,verified_at=?
                WHERE slot_key=? AND context_key=?''',
                (int(batch_session == 'session_unavailable'), verified_at, slot_key, context_key))
            if batch_session in HUMAN_STEPS and not context_changed:
                notification = con.execute("""UPDATE wb_buyer_cycle_sessions SET paused=1,confirmed_at='',
                    resolved_by_context='',reason=?,notification_count=notification_count+1
                    WHERE context_key=? AND paused=0""", (batch_session, context_key))
                notifications += notification.rowcount
                con.execute('UPDATE wb_buyer_cycle_sessions SET paused=1,reason=? WHERE context_key=?', (batch_session, context_key))
        run_ids.append(run_id)
        if batch_attempts:
            consecutive_empty_batches = 0
        else:
            consecutive_empty_batches += 1
        if context_changed:
            auth_run_reference, profile_reference = next(iter(batch_contexts)) if len(batch_contexts) == 1 else ('', '')
            reason = 'context_changed'
        elif batch_session in HUMAN_STEPS or batch_session == 'operator_busy':
            reason = batch_session
        elif unbound_pair:
            reason = 'buyer_generation_unconfirmed'
        elif batch_session:
            session_retries += 1
            if session_retries >= 2:
                reason = batch_session
        elif consecutive_empty_batches >= 2:
            reason = window_stop() or 'buyer_reader_no_progress'
    # Paused login, interrupted account batch or an already credited auth row
    # must not remove any SKU from the independent guest roster.
    if guest and not guest.failed:
        tail = [n for n in sorted(roster, key=lambda n: (n not in priority, n)) if n not in guest.done]
        # A 12 s timeout per card still fits inside the 250 s guest budget
        # for these smaller standalone batches, even after an interrupted stream.
        for position in range(0, len(tail), 18):
            if window_stop() or guest.failed:
                break
            group = tail[position:position + 18]
            guest.collect(group, quote(group), remaining)
    slot, jobs = _state(runtime, slot_key)
    pending = [r['nm_id'] for r in jobs if r['state'] == 'pending']
    if reason == 'budget_exhausted' and jobs and all(r['state'] == 'observed' for r in jobs):
        reason = 'complete'
    status = 'complete' if reason == 'complete' and jobs and all(r['state'] == 'observed' for r in jobs) else 'partial'
    if not jobs:
        reason = 'eligible_roster_unknown'
    with connect(runtime) as con:
        run_ids = sorted({r[0] for r in con.execute('SELECT run_id FROM wb_buyer_authenticated_runs WHERE run_id LIKE ?', (f'buyer-cycle-{slot_key}-%',))} | {r['run_id'] for r in jobs if r['run_id']})
    from packages.application.business_data_cycle_dispatch import latest_slot
    finished = stamp(now())
    next_slot = stamp(latest_slot(finished)) + timedelta(hours=3)
    item_states = [{'nm_id': r['nm_id'], 'state': r['state'], 'reason': r['reason'], 'discount_reason': r['discount_reason'],
                    'attempted_at': r['actual_attempt_at'], 'last_observation_at': r['last_observation_at'],
                    'origin_slot': r['origin_slot'], 'run_id': r['run_id']} for r in jobs]
    result = {'status': status, 'reason': reason, 'slot_key': slot_key, 'cycle_id': slot['cycle_id'],
              'slot_utc': slot_utc, 'business_date': business_date, 'eligible_roster_known': bool(jobs),
              'expected_nm_ids': [r['nm_id'] for r in jobs],
              'priority_nm_ids': sorted(priority), 'pending_nm_ids': pending, 'run_ids': run_ids,
              'unavailable_nm_ids': [r['nm_id'] for r in jobs if r['state'] == 'unavailable'],
              'observed_nm_ids': [r['nm_id'] for r in jobs if r['state'] == 'observed'],
              'started_at': original_started.isoformat(), 'measurement_deadline': measurement_deadline.isoformat(),
              'budget_seconds': budget, 'reserve_seconds': policy['reserve_seconds'],
              'notification_required': notifications > 0, 'completeness_policy': 'shadow',
              'priority_evidence': priorities, 'item_states': item_states, 'auth_run_reference': auth_run_reference,
              'profile_reference': profile_reference,
              'session_checked_at': verified_at if reason != 'context_changed' else '',
              'session_requested_at': requested_at,
              'session_probe_failures': session_retries,
              'operator_attention': {'required': bool(paused or reason in HUMAN_STEPS),
                                     'reason': pause_row[0] if paused else reason if reason in HUMAN_STEPS else '',
                                     'context_key': context_key},
              'next_retry': 'next_calendar_slot' if pending else '',
              'next_retry_at': next_slot.isoformat() if pending else '',
              'historical_debt': bool(pending and business_date_from_timestamp(next_slot.isoformat()) != business_date) if jobs else None,
              'finished_at': finished.isoformat()}
    if guest:
        result['guest'] = guest.summary()
    with connect(runtime, True) as con:
        _, closed = _close_accepted_batches(con, slot, finished, reason)
        result['closed_unfinished_run_ids'] = closed
        con.execute('UPDATE wb_buyer_cycle_slots SET status=?,reason=?,finished_at=?,result_json=? WHERE slot_key=?',
                    (status, reason, result['finished_at'], json.dumps(result, sort_keys=True), slot_key))
    return result
