"""First fill for newly admitted search CPMs. Never used for WB readback."""
from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import os

from packages.application.search_cluster_cleaner_authority import (
    CleanerAuthority, is_daily_job, manual_batch_policy,
)
from packages.application.search_cluster_cleaner_onboarding import private_bytes
from packages.contracts.search_cluster_cleaner import CleanerError, canonical, digest

BASIS = 'new_search_cpm_first_fill_v1'


def marker(directory, account, key):
    # Independent of runtime, DB restore, policy renewal and generation changes.
    return directory / ('first-fill-' + digest([account, key]) + '.json')


def closed(directory, account, key, *, archived=False):
    # This may appear after a claim. Never overwrite the claim or reopen it.
    return marker(directory, account, key).with_suffix('.archived' if archived else '.closed')


def _stamp(raw):
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        raise ValueError('WB timestamp without offset')
    return value


def _origin(c, app, generation, key, origin):
    """Bind freshness to first admission, not today's date or the latest retry."""
    batch = origin['batch_id']
    row = c.execute("""SELECT created_at,facts FROM cleaner_events
        WHERE account=? AND kind='self_service_batch_requested'
          AND json_extract(facts,'$.batch_id')=? ORDER BY sequence LIMIT 1""", (app.key, batch)).fetchone()
    if not row:
        return None
    early = json.loads(row['facts'])
    if (early.get('account_key') != app.key or early.get('generation') != generation
            or early.get('actor_authority') != 'configured_owner'
            or early.get('actor') != app.owner_username.strip().casefold()
            or not any(f"{r['advert_id']}:{r['nm_id']}" == key and r['status'] == 'active'
                       for r in early['items'])):
        return None
    if early.get('daily_occurrence'):
        receipt = c.execute('SELECT details FROM cleaner_daily_occurrences WHERE account=? AND batch_id=?',
                            (app.key, batch)).fetchone()
        report = json.loads(receipt[0]).get('onboarding') if receipt else None
    else:
        receipt = c.execute("""SELECT facts FROM cleaner_events WHERE account=?
            AND kind='self_service_batch_stage' AND json_extract(facts,'$.batch_id')=?
            ORDER BY sequence DESC LIMIT 1""", (app.key, batch)).fetchone()
        report = json.loads(receipt[0]).get('onboarding') if receipt else None
    if report and key in report['targets'] and key in report['managed']:
        return _stamp(row['created_at'])
    return None


def _intent(c, policy, key, policy_id):
    app = policy.cleaner
    if not policy.manual_intent(c):
        return False
    scan = policy.run_id
    prepared = c.execute("""SELECT facts FROM cleaner_events
        WHERE account=? AND run_id=? AND kind='manual_apply_prepared'""", (app.key, scan)).fetchone()
    if prepared:
        scan = json.loads(prepared[0])['scan_run_id']
    row = c.execute("""SELECT facts FROM cleaner_events
        WHERE account=? AND run_id=? AND kind='self_service_requested'""", (app.key, scan)).fetchone()
    if not row:
        return False
    job = json.loads(row[0])
    if (job.get('scan_run_id') != scan or f"{job['advert_id']}:{job['nm_id']}" != key
            or job.get('actor_authority') != 'configured_owner'
            or job.get('actor') != app.owner_username.strip().casefold()):
        return False
    if is_daily_job(c, app.key, job):
        return scan, True
    if manual_batch_policy(c, app.key, job) == policy_id:
        return scan, False
    return False


def evidence(c, policy, snapshot, times, *, preparing=None):
    """Re-evaluate on the scan, prepare and final fresh read. Fail closed."""
    from packages.application.search_cluster_cleaner_initial_empty import history
    app, target = policy.cleaner, snapshot.target
    key = target.key
    if (not app.store.separated or not policy.run_id or target.unsupported_reason or target.status != 9
            or snapshot.complete or snapshot.reasons != ('minus_pair_omitted',)
            or snapshot.minus or snapshot.archived or 'excluded' in snapshot.queries.values()
            or not isinstance(times, dict) or 'ended' not in times or times['ended'] is not None):
        return None
    try:
        authority = CleanerAuthority(policy.directory, app.store)
        rights = authority._read(authority.path)
        grant = rights['grants'][key]
        origin = grant['daily_origin']
        active = authority.daily_policy(rights, app, policy.generation)
        if (origin['policy_id'] != active['policy_id'] or grant['revoked'] is not False
                or not authority.clock() < grant['expires_at'] <= active['expires_at']
                or grant['rules_version'] != app.rules_version or key in rights.get('daily_excluded', [])):
            return None
        admitted = _origin(c, app, policy.generation, key, origin)
        created, started, updated = (_stamp(times[k]) for k in ('created', 'started', 'updated'))
        # The timestamps are a freshness gate, not a WB receipt of an empty
        # minus set. An old campaign newly seen by WebCore does not qualify.
        if not admitted or not (admitted - timedelta(days=1) <= created <= started == updated <= admitted):
            return None
        intent = _intent(c, policy, key, active['policy_id'])
        if not intent:
            return None
        scan, daily = intent
        if not daily and active.get('include_manual') is not True:
            return None
        sku = authority.daily_catalog_item(app.key, target.nm_id)
        profile = app._profile(c, target.nm_id)
        settings = app._settings(c)
        if (settings['enabled'] or not settings['baseline_ready'] or settings['generation'] != policy.generation
                or settings['rules_version'] != app.rules_version or not profile
                or profile.semantic_fingerprint != origin['fingerprint']
                or any(origin[k] != sku[k] for k in ('item_id', 'product_type'))
                or c.execute('SELECT 1 FROM cleaner_target_holds WHERE account=? AND target=?',
                             (app.key, key)).fetchone()):
            return None
        proof = dict(basis=BASIS, target=key, origin_batch=origin['batch_id'],
                     origin_digest=digest(origin), created=created.isoformat(), started=started.isoformat(),
                     rules_digest=app.rules_digest, generation=policy.generation)
        if scan != policy.run_id:
            prior = c.execute("""SELECT facts FROM cleaner_events
                WHERE account=? AND run_id=? AND kind='initial_empty_basis'""", (app.key, scan)).fetchone()
            if not prior or json.loads(prior[0]).get('evidence') != proof:
                return None
        path = marker(policy.directory, app.key, key)
        own = preparing or policy.operation
        if os.path.lexists(path):
            if preparing or not own:
                return None
            saved = json.loads(private_bytes(path))
            if saved != dict(operation_id=own, run_id=policy.run_id, token=policy.token, proof=proof):
                return None
            op = c.execute('SELECT run_id,worker_token,worker_generation FROM cleaner_write_operations '
                           'WHERE account=? AND operation_id=?', (app.key, own)).fetchone()
            if not op or tuple(op) != (policy.run_id, policy.token, policy.generation):
                return None
        elif policy.operation:
            return None
        if history(c, app, policy.directory, key, own, automatic=True):
            return None
        return proof
    except (CleanerError, KeyError, TypeError, ValueError, OverflowError):
        return None


@contextmanager
def dispatch_guard(c, source, operation, fresh):
    """Reject drift observed even while waiting for the final write slot."""
    if not fresh.initial_empty_evidence:
        yield
        return
    from packages.application.search_cluster_cleaner_initial_empty import locked
    policy = source.initial_empty_policy
    with locked(policy.directory):
        if fresh.initial_empty_evidence.get('basis') == BASIS:
            valid = (policy.operation == operation and policy.matches_raw(fresh)
                     and evidence(c, policy, *policy.auto_input) == fresh.initial_empty_evidence)
        else:
            valid = not os.path.lexists(closed(policy.directory, policy.cleaner.key, fresh.target.key))
        if not valid:
            raise CleanerError('initial_empty_preflight_drift', 'Начальный допуск изменился', 409)
        yield


def seal(path, record):
    """Caller holds the first-fill lock. A torn record also denies a second send."""
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
        stream.write(canonical(record).encode())
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
