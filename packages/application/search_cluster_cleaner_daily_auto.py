"""Discover new search CPMs before scheduled and owner-selected batches. No ad or minus writes here."""

from collections import Counter
from contextlib import contextmanager
from datetime import timezone, timedelta
import json
import os
from pathlib import Path
import tempfile
import time

from packages.application import search_cluster_cleaner_onboarding as onboarding
from packages.application.search_cluster_cleaner_authority import CleanerAuthority, DAILY_PRODUCT_TYPES, _atomic
from packages.application.search_cluster_cleaner_batch_eligibility import eligibility_rows
from packages.contracts.search_cluster_cleaner import CleanerError, Profile, digest
from packages.domain.search_cluster_card_semantics import project_card, PROJECTION_VERSION


def _require(ok, reason):
    if not ok:
        raise CleanerError(reason, 'Автоподключение требует проверки', 409)


def _extension(adapter, cleaner, generation, target, card, batch, policy_id):
    """Materialise the ordinary immutable single-SKU packet outside the DB."""
    directory = adapter.admission_dir
    config = onboarding._json(directory / 'stage-e-config.json')
    base_hash = onboarding.sha(onboarding.private_bytes(Path(config['approved_package_path'])))
    projection = project_card(card, require_subject=True)
    stamp = cleaner.clock()
    profile = Profile.parse(dict(projection, nm_id=target.nm_id, version=1,
                                 source='daily-search-cpm', verified_at=stamp))
    provenance = dict(target=target.key, batch_id=batch, policy_id=policy_id)
    evidence = dict(cards=[dict(card, card_digest='sha256:' + digest(card))])
    extension_id = 'daily-' + digest([cleaner.key, generation, provenance, adapter.runtime_sha, evidence])[:50]
    parent = directory / 'extensions'
    parent.mkdir(mode=0o700, exist_ok=True)
    _require(not parent.is_symlink() and not parent.stat().st_mode & 0o077, 'sku_admission_permissions')
    location = parent / extension_id
    _require(not location.is_symlink(), 'sku_admission_permissions')
    if not location.exists():
        with tempfile.TemporaryDirectory(dir=parent, prefix='.daily-') as tmp:
            staging = Path(tmp)
            _atomic(staging / 'cards.json', evidence)
            package = dict(schema=onboarding.SCHEMA, extension_id=extension_id,
                           seller_id=cleaner.account.seller_id, account_scope=cleaner.account.account_scope,
                           generation=generation, owner_username=cleaner.owner_username,
                           base_package_sha256=base_hash, runtime_sha=adapter.runtime_sha,
                           rules_version=cleaner.rules_version, rules_digest=cleaner.rules_digest,
                           projection_version=PROJECTION_VERSION, profiles=[profile.as_dict()],
                           card_source_sha256=onboarding.sha(onboarding.private_bytes(staging / 'cards.json')),
                           approved_at=stamp, provenance=provenance)
            _atomic(staging / 'extension.json', package)
            staging.rename(location)
            fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    _require(onboarding._json(location / 'cards.json') == evidence
             and onboarding._json(location / 'extension.json')['provenance'] == provenance, 'packet_changed')
    return dict(mode='admit_profiles', extension_id=extension_id,
                extension_sha256=onboarding.sha(onboarding.private_bytes(location / 'extension.json')))


def _submit(adapter, request, operation, check, guard):
    """One submit. A lost answer can only be resolved by the same readback."""
    before = adapter.readback(request, operation)
    if before['state'] == 'applied':
        return
    _require(before['state'] == 'not_submitted', 'onboarding_ambiguous')
    preview = adapter.preview(request, operation)
    check()
    try:
        adapter.apply(request, operation, preview, admission_guard=guard)
    except Exception:
        # Even a transport failure after the first claim may have published it.
        if adapter.readback(request, operation)['state'] != 'applied':
            raise
    else:
        _require(adapter.readback(request, operation)['state'] == 'applied', 'onboarding_ambiguous')


def skip_unsubmitted_daily(coordinator, job):
    """Skip only a frozen auto pair with a proven unsent, unclaimed child.

    A restart sees either the original job or the released run, finished child
    and advanced parent together. An ambiguous write always retains its queue.
    """
    from packages.application.search_cluster_cleaner import batch_child_id
    from packages.contracts.search_cluster_cleaner import Target
    app = coordinator.cleaner
    batch_id, index = job.get('batch_id'), job.get('batch_index')
    stage = job.get('stage')
    before_scan = stage in {'fetching', 'scan_ready'}
    before_write = stage in {'write_previewing', 'write_ready'}
    if (not batch_id or type(index) is not int or job.get('adopted') or job.get('can_recheck')
            or not (before_scan or before_write or stage in {'classifying', 'prepare_ready', 'prepare_previewed'})
            or bool(job.get('write_run_id')) != before_write or job['job_id'] != batch_child_id(batch_id, index)):
        return False
    target = Target(job['advert_id'], job['nm_id'])
    with app.store.transaction(timeout_ms=30000) as c:
        slot = c.execute("SELECT details FROM cleaner_daily_occurrences WHERE account=? AND batch_id=? "
                         "AND state='batch_queued'", (app.key, batch_id)).fetchone()
        parent_row = c.execute("SELECT facts FROM cleaner_events WHERE account=? AND kind LIKE 'self_service_batch_%' "
                               "AND json_extract(facts,'$.batch_id')=? ORDER BY sequence DESC LIMIT 1",
                               (app.key, batch_id)).fetchone()
        child_row = c.execute("SELECT facts FROM cleaner_events WHERE account=? AND kind LIKE 'self_service_%' "
                              "AND json_extract(facts,'$.job_id')=? ORDER BY sequence DESC LIMIT 1",
                              (app.key, job['job_id'])).fetchone()
        if not parent_row or not child_row:
            return False
        parent, child = json.loads(parent_row[0]), json.loads(child_row[0])
        if parent.get('daily_occurrence'):
            if not slot or target.key not in json.loads(slot['details']).get('onboarding', {}).get('managed', []):
                return False
        else:
            from packages.application.search_cluster_cleaner_authority import manual_batch_policy
            if not manual_batch_policy(c, app.key, child):
                return False
        if (parent['state'] not in {'queued','running','retry_wait'}
                or parent['current_index'] != index or str(index) in parent['item_updates']
                or not 0 <= index < len(parent['items']) or child.get('stage', 'fetching') != stage
                or child.get('state', 'queued') not in {'queued','running','waiting'} or child.get('can_recheck')
                or any(child.get(k) != job.get(k) for k in ('batch_id','batch_index','scan_run_id','write_run_id'))
                or any(parent['items'][index][k] != job[k] or child[k] != job[k] for k in ('advert_id','nm_id'))):
            return False
        scan = job['scan_run_id']
        write = job.get('write_run_id')
        run = c.execute('SELECT kind,trigger,state,targets FROM cleaner_runs WHERE account=? AND run_id=?',
                        (app.key, scan)).fetchone()
        prepared = c.execute("SELECT run_id FROM cleaner_events WHERE account=? AND kind='manual_apply_prepared' "
                             "AND json_extract(facts,'$.scan_run_id')=?", (app.key, scan)).fetchall()
        if (not run or run['kind'] != 'scan' or run['trigger'] != 'manual_exact'
                or run['state'] != ('queued' if before_scan else 'complete')
                or [t['target'] for t in json.loads(run['targets'])] != [target.key]
                or [r['run_id'] for r in prepared] != ([write] if write else [])
                or c.execute("SELECT 1 FROM cleaner_write_operations WHERE account=? AND run_id=?",
                             (app.key, scan)).fetchone()):
            return False
        if before_scan or before_write:
            # The existing proof also handles a restored write. Every prior
            # preparation must be cancelled with zero sends and a matching
            # recovery receipt. Any pending readback forbids release.
            phase = 'write' if write else 'scan'
            op = coordinator.operation_id(job['job_id'], phase, 0 if write else int(job.get('scan_attempt') or 0))
            if not app._exact_manual_run_unclaimed(c, write or scan, op, target):
                return False
            c.execute("UPDATE cleaner_runs SET state='stopped',phase='finished',scan_finished_at=?,"
                      "reason='manual_not_submitted' WHERE account=? AND run_id=?",
                      (app.clock(), app.key, write or scan))
            app._event(c, 'run_finished', dict(state='stopped', reason='manual_not_submitted'), run_id=write or scan)
        reason = dict(stage='finished', error_code='daily_permission_lost',
                      error='Утрачен допуск к чистке. Записи по этой паре не было.')
        app._event(c, 'self_service_finished', dict(child, **reason, state='failed', authority_wait_reason=None),
                   run_id=scan)
        parent['item_updates'][str(index)] = dict(**reason, state='partial', job_id=job['job_id'])
        app._event(c, 'self_service_batch_stage', dict(parent, state='running', stage='next_target',
                                                       current_index=index+1, error=None, error_code=None))
        return True


class CampaignOnboarding:
    """One worker-only admission path for a schedule or a durable owner selection."""

    def __init__(self, adapter):
        self.adapter = adapter

    def _current(self, scheduler, item):
        from packages.application.search_cluster_cleaner_daily import policy_ready
        cleaner = scheduler.cleaner
        _require(scheduler._deployment_ready() and scheduler._ready()
                 and policy_ready(cleaner.store.registry.runtime_dir)[0], 'deployment_blocked')
        if 'manual_plan' in item:
            auth = CleanerAuthority(self.adapter.admission_dir, cleaner.store)
            policy = auth.manual_policy(auth._read(auth.path), cleaner, scheduler.generation, item['actor'])
            _require(policy['policy_id'] == item['manual_plan']['policy_id'], 'manual_grant_required')
            auth.require_actor(item['actor'])
            with cleaner.store.read() as conn:
                event = conn.execute(
                    "SELECT facts FROM cleaner_events WHERE account=? AND kind LIKE 'self_service_batch_%' "
                    "AND json_extract(facts,'$.batch_id')=? ORDER BY sequence DESC LIMIT 1",
                    (cleaner.key, item['batch_id'])).fetchone()
            batch = json.loads(event[0]) if event else {}
            _require(batch.get('preparation') == item['manual_plan'] and not batch.get('daily_occurrence')
                     and batch.get('actor_authority') == 'configured_owner' and batch['actor'] == item['actor']
                     and batch['generation'] == scheduler.generation and batch['account_key'] == cleaner.key
                     and batch['state'] == 'queued' and batch['stage'] == 'preparing', 'batch_authority_mismatch')
            return
        with cleaner.store.read() as conn:
            schedule = conn.execute(
                'SELECT * FROM cleaner_daily_schedules WHERE account=? AND schedule_id=?',
                (cleaner.key, item['schedule_id'])).fetchone()
            pending = conn.execute(
                'SELECT state FROM cleaner_daily_occurrences WHERE account=? AND batch_id=?',
                (cleaner.key, item['batch_id'])).fetchone()
            _require(pending and pending['state'] == 'pending' and scheduler._bound(item, schedule)
                     and schedule['actor_authority'] == 'configured_owner', 'schedule_changed')

    def _admit(self, scheduler, item, auth, rights, source, target, row, sku, deadline):
        from apps.search_cluster_cleaner_stage_e import fetch_current_card
        cleaner, generation = scheduler.cleaner, scheduler.generation
        policy = auth.daily_policy(rights, cleaner, generation)

        def validate():
            _require(time.monotonic() < deadline, 'time_limit')
            self._current(scheduler, item)
            current = auth._read(auth.path)
            _require(current == rights and auth.daily_policy(current, cleaner, generation) == policy,
                     'authority_revision_conflict')
            _require(auth.daily_catalog_item(cleaner.key, target.nm_id) == sku, 'catalog_changed')

        @contextmanager
        def guard():
            with auth._lock():
                validate()
                yield

        def check():
            validate()
            actual, members = source.refresh_target(target)
            _require(actual.key == target.key and not actual.unsupported_reason and actual.status == 9
                     and members == (target.nm_id,) and source.search_only(actual), 'target_changed')

        check()
        time.sleep(0.7)
        card = fetch_current_card(target.nm_id)
        _require(str(card.get('nm_id')) == str(target.nm_id), 'card_identity')
        projection = project_card(card, require_subject=True)
        _require(DAILY_PRODUCT_TYPES[sku['product_type']] == (projection['kind'], projection['frame']),
                 'catalog_group_mismatch')
        if row['reason'] == 'profile_required':
            _require(not row['admitted'], 'profile_conflict')
            request = _extension(self.adapter, cleaner, generation, target, card,
                                 item['batch_id'], policy['policy_id'])
            _submit(self.adapter, request, request['extension_id'], check, guard)
        else:
            # Preserve verified compatibility exceptions in older SKU profiles.
            from apps.search_cluster_cleaner_stage_e import _package
            directory = self.adapter.admission_dir
            path = Path(onboarding._json(directory/'stage-e-config.json')['approved_package_path'])
            context = onboarding.load_context(_package(path, cleaner.account, generation), directory,
                                              package_path=path, cleaner=cleaner, generation=generation)
            _require(project_card(context.cards[target.nm_id]) == projection, 'current_card_drift')

        check()
        _require(eligibility_rows(cleaner, generation, [target])[0]['eligible'], 'profile_conflict')
        with cleaner.store.read() as conn:
            profile = cleaner._profile(conn, target.nm_id)
        _require(profile and (profile.category, profile.kind, profile.frame) ==
                 (projection['category'], projection['kind'], projection['frame'])
                 and set(projection['models']).issubset(profile.models), 'profile_conflict')
        return auth.grant_daily_pair(cleaner, generation, target, expected=rights, sku=sku,
                                     fingerprint=profile.semantic_fingerprint, batch_id=item['batch_id'], recheck=validate)

    def select(self, scheduler, item, source, active, rows):
        cleaner, generation = scheduler.cleaner, scheduler.generation
        plan = dict(item).get('manual_plan')
        selected = set(plan['targets']) if plan else None
        auth = CleanerAuthority(self.adapter.admission_dir, cleaner.store)
        if not auth.path.exists():
            return rows, {}
        rights = auth._read(auth.path)
        if 'daily_onboarding' not in rights:
            return rows, {}
        indexed = {(r['advert_id'], r['nm_id']): r for r in rows}
        issues = {}
        candidates = []
        by_campaign = Counter(t.advert_id for t in active)
        by_sku = Counter(t.nm_id for t in active)
        catalog = {}
        for target in active:
            if selected is not None and target.key not in selected:
                continue
            row = indexed[target.advert_id, target.nm_id]
            grant = rights['grants'].get(target.key)
            if grant and 'daily_origin' not in grant and row['eligible']:
                if grant.get('revoked') is not False or grant.get('rules_version') != cleaner.rules_version or not (
                        type(grant.get('expires_at')) in (int, float) and grant['expires_at'] > auth.clock()):
                    issues[target.key] = 'dispatch_authority_revoked'
                continue
            try:
                _require(not target.unsupported_reason and by_campaign[target.advert_id] == 1
                         and source.search_only(target), 'not_single_search')
                if plan:
                    policy = auth.manual_policy(rights, cleaner, generation, item['actor'])
                    _require(policy['policy_id'] == plan['policy_id'], 'manual_grant_required')
                else:
                    _require(json.loads(item['details']).get('authority') == 'configured_owner', 'schedule_changed')
                    auth.daily_policy(rights, cleaner, generation)
                if grant is not None:
                    _require(row['eligible'] and 'daily_origin' in grant, 'permission_conflict')
                    continue
                _require(target.key not in rights.get('daily_excluded', []), 'permission_conflict')
                _require(by_sku[target.nm_id] == 1, 'duplicate_sku')
                _require(row['eligible'] or row['reason'] == 'profile_required', 'profile_conflict')
                with cleaner.store.read() as conn:
                    # Do not turn an omitted old permission into a new one.
                    _require(not conn.execute('SELECT 1 FROM cleaner_run_targets JOIN cleaner_runs USING(run_id) '
                                              'WHERE account=? AND target=? LIMIT 1',
                                              (cleaner.key, target.key)).fetchone(), 'prior_work')
                    for table in ('cleaner_target_holds', 'cleaner_baselines', 'cleaner_observations', 'cleaner_write_operations'):
                        _require(not conn.execute(f'SELECT 1 FROM {table} WHERE account=? AND target=? LIMIT 1',
                                                  (cleaner.key, target.key)).fetchone(), 'prior_work')
                catalog[target.key] = auth.daily_catalog_item(cleaner.key, target.nm_id)
                candidates.append(target)
            except Exception as exc:
                issues[target.key] = getattr(exc, 'code', 'eligibility_unknown')
        if candidates:
            deadline = time.monotonic() + 120
            day = scheduler.now().astimezone(timezone(timedelta(hours=3))).date()
            # Rotate across slots so a long queue of bad cards cannot starve later SKUs.
            candidates.sort(key=lambda t: digest([item['batch_id'], t.key]))
            try:
                activity = source.daily_activity(candidates, day)
            except Exception:
                activity = {}
            for t in candidates:
                status = activity.get(t.key)
                if status != 'active':
                    issues[t.key] = 'waiting_activity' if status == 'waiting' else 'statistics_unavailable'
                    continue
                try:
                    rights = self._admit(scheduler, item, auth, rights, source, t,
                                         indexed[t.advert_id, t.nm_id], catalog[t.key], deadline)
                except Exception as exc:
                    issues[t.key] = getattr(exc, 'code', 'onboarding_unavailable')

        # Rebuild from the same production eligibility function after publication.
        # A retry of the same slot reports its durable grants, never fresh activity.
        rows = eligibility_rows(cleaner, generation, active)
        final = auth._read(auth.path)
        joined, managed = [], []
        for row in rows:
            key = f"{row['advert_id']}:{row['nm_id']}"
            if selected is not None and key not in selected:
                continue
            grant = final['grants'].get(key, {})
            if 'daily_origin' in grant:
                try:
                    auth.daily_policy(final, cleaner, generation)
                    with auth.permit(final, key, daily=not plan, actor=item['actor'] if plan else None,
                                     manual_policy_id=plan['policy_id'] if plan else None):
                        pass
                    if row['eligible'] and key not in issues:
                        managed.append(key)
                        if grant['daily_origin']['batch_id'] == item['batch_id']:
                            joined.append(key)
                except CleanerError as exc:
                    issues[key] = exc.code
            if not grant or not row['eligible']:
                issues.setdefault(key, row['reason'] or 'permission_missing')
            elif grant.get('revoked') is not False:
                issues[key] = 'dispatch_authority_revoked'
            if key in issues:
                row.update(eligible=False, reason=issues[key])
        if selected is not None:
            for key in selected.difference(managed):
                issues.setdefault(key, 'target_changed')
        waiting = sum(reason == 'waiting_activity' for reason in issues.values())
        return rows, dict(onboarding=dict(connected=len(joined), waiting=waiting, review=len(issues)-waiting,
                                         targets=joined, managed=managed, issues=issues))


DailyOnboarding = CampaignOnboarding  # Existing scheduler integrations.
