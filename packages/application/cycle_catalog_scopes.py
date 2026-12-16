"""Pinned, dated SKU scopes with a reversible legacy/shadow/unified reader.

There is no switch here that can enable a new source closing policy: each
family needs a reviewed readiness/empty-response contract first.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
from typing import Any

APPROVED_CLOSURE_FAMILIES: tuple[str, ...] = ()
# Commercial orders, money and buyouts always retain their full fact scope.
WORKING_FUNNEL_METRICS = frozenset({
    'total_view_count', 'total_open_card_count', 'total_openCount',
    'avg_addToCartConversion', 'total_cartCount', 'avg_cartToOrderConversion',
    'total_addToWishlistCount', 'avg_effective_nonwallet_discount',
})


@dataclass(frozen=True)
class CycleCatalogScopes:
    version: str | None
    mode: str
    facts: tuple[int, ...]
    visible: tuple[int, ...]
    working_by_date: dict[str, tuple[int, ...]]
    closure: tuple[int, ...]
    buyout_confirmation: tuple[int, ...]
    settings_by_date: dict[str, dict[int, dict[str, Any]]]
    unresolved_by_date: dict[str, tuple[int, ...]]
    rows: tuple = ()
    groups: tuple = ()
    error: str | None = None
    retained_by_date: dict = field(default_factory=dict)

    @property
    def collection_version(self):
        """Purchase prices and display preferences are not source request operands.

        Re-derive still takes new material pins and the ordinary publication CAS.
        Unexpected columns, mapping edits, stock flags and group changes stay guarded.
        """
        if self.version is None:
            return None
        items = []
        for row in self.rows:
            item = {k: v for k, v in row.items() if k not in ('purchase_price_yuan', 'updated_at', 'visible_in_table', 'tags')}
            # The projected membership timeline already appears on the item.
            # Its raw copy can contain obsolete rules, never cycle inputs.
            raw = json.loads(item.pop('catalog_settings_json', None) or '{}')
            for field in ('assortment_history', 'visible_in_table', 'tags'):
                raw.pop(field, None)
            item['catalog_settings_json'] = raw
            items.append(item)
        return _digest([self.mode, items, self.groups])

    def config(self, purpose, day=None, *, selected_ids=None):
        from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item
        if selected_ids is None:
            selected_ids = (self.facts if purpose == 'full' else self.visible if purpose == 'visible'
                            else self.working_by_date.get(day, ()))
        selected = set(selected_ids)
        settings = self.settings_by_date.get(day, {})
        return [ConfigV2Item(row['nm_id'], True, row.get('nomenclature_name') or str(row['nm_id']),
                            settings.get(row['nm_id'], {}).get('product_type') or row.get('product_type') or 'other', index)
                for index, row in enumerate(self.rows, 1) if row.get('nm_id') in selected]

    def request_config(self, configured):
        """Never clip an independently observed operation to a surviving directory row."""
        from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item
        known = {item.nm_id for item in configured}
        extra = {nm for values in self.retained_by_date.values() for nm in values} - known
        start = max((item.display_order for item in configured), default=0)
        return [*configured, *(ConfigV2Item(nm, True, str(nm), 'other', start + index)
                               for index, nm in enumerate(sorted(extra), 1))]

    def later_creations(self, day):
        """An explicit creation date is independent of missing history or a disabled SKU."""
        from packages.application.sku_catalog import business_day
        entries = self.settings_by_date[day]
        facts = set(self.facts)
        later = []
        for row in self.rows:
            if row.get('nm_id') not in facts or row['nm_id'] in entries:
                continue
            try:
                if business_day(row.get('pending_from')) > day:
                    later.append(row['nm_id'])
            except ValueError:
                continue  # Unknown history never proves a later creation.
        return sorted(later)

    def with_request_facts(self, initial):
        """Preserve evidence seen before collection even if a new cache replaces it."""
        combined = {}
        for day in initial.keys() & self.retained_by_date.keys():
            previous = initial[day]
            current = self.retained_by_date.get(day, {})
            combined[day] = {**current, **{
                nm: _merge_observations(facts, current.get(nm, {})) for nm, facts in previous.items()}}
        result = _RetainedFacts({**self.retained_by_date, **combined})
        result.observer_unavailable = any(getattr(f, 'observer_unavailable', False)
                                          for f in (self.retained_by_date, initial))
        return replace(self, retained_by_date=result)

    def day_scope(self, day, observations=None):
        """Dated operands for consumers. A response can extend, never shrink, the roster.

        Observations are indexed by integer nm_id, then orders/wb_stock/fbs_stock.
        A movement alone identifies a candidate but does not prove stock or an order.
        """
        entries = self.settings_by_date[day]
        retained = self.retained_by_date.get(day, {})
        observations = observations or {}
        if not all(_valid_id(nm) for nm in observations):
            raise ValueError('invalid_day_fact_identity')
        candidates = sorted(set(entries) | set(retained) | set(observations) | (set(self.closure) - set(self.facts)))
        membership, groups, decisions = {}, {}, {}
        ordered, pending, unknown, unmapped, required, reconcile = [], [], [], [], [], []
        for nm in candidates:
            values = entries.get(nm)
            if values is None:
                # Operations on a card missing from the directory still count.
                # Its group and historical mapping cannot be asserted.
                values = {'in_assortment': None, 'assortment_state': 'unmapped'}
                unmapped.append(nm)
            else:
                groups[str(nm)] = values['product_type']
            state = values['assortment_state']
            membership[str(nm)] = state
            if state == 'pending':
                pending.append(nm)
            if state == 'unknown':
                unknown.append(nm)
            supplied = observations.get(nm, {})
            for source in ('orders', 'wb_stock', 'fbs_stock'):
                observation = supplied.get(source, {})
                if observation.get('business_date', day) != day:
                    raise ValueError('day_fact_date_mismatch')
                if observation.get('observed_at') and source != 'orders':
                    from packages.business_time import business_date_from_timestamp
                    if business_date_from_timestamp(observation['observed_at']) != day:
                        raise ValueError('day_fact_date_mismatch')
            facts = _merge_observations(retained.get(nm, {}), supplied)
            if 'orders' in observed_stock_or_order(facts)['positive_sources']:
                ordered.append(nm)
            decision = obligation(values, facts)
            decisions[str(nm)] = decision
            if decision['state'] == 'required':
                required.append(nm)
            elif decision['state'] == 'requires_reconciliation':
                reconcile.append(nm)
        working = list(self.working_by_date[day])
        applicable = sorted(set(working) | set(required))
        identities = {str(row['nm_id']): row.get('item_id') for row in self.rows if row.get('nm_id') in entries}
        result = dict(business_date=day, candidate_nm_ids=candidates, item_ids=identities,
                      group_membership=groups, assortment_state=membership,
                      working_nm_ids=working, pending_nm_ids=pending, unknown_assortment_nm_ids=unknown,
                      unmapped_nm_ids=unmapped, ordered_nm_ids=ordered, applicable_nm_ids=applicable,
                      auto_required_nm_ids=required, auto_reconciliation_nm_ids=reconcile,
                      auto_obligation=decisions)
        # This version is for roster checks, not a source/metric/publication receipt.
        # Purchaser price, display preferences, tags and later moves are irrelevant.
        mappings = {str(row['nm_id']): [row.get(k) for k in (
            'barcode', 'barcodes_json', 'vendor_code', 'our_sku', 'is_active', 'is_hidden')]
            for row in self.rows if row.get('nm_id') in entries}
        result['scope_version'] = _digest([self.mode, result, mappings])
        return result

    def public(self, observations_by_date=None):
        days = {day: self.day_scope(day, (observations_by_date or {}).get(day)) for day in self.settings_by_date}
        return {
            'catalog_version': self.version, 'mode': self.mode,
            **({'fbs_observer_unavailable': True}
               if getattr(self.retained_by_date, 'observer_unavailable', False) else {}),
            'fact_nm_ids': list(self.facts), 'visible_nm_ids': list(self.visible),
            'working_nm_ids_by_date': {day: data['working_nm_ids'] for day, data in days.items()},
            'group_membership_by_date': {day: data['group_membership'] for day, data in days.items()},
            'groups_by_date': {day: [dict(group) for group in self.groups] for day in days},
            'legacy_closure_nm_ids': list(self.closure),
            'buyout_confirmation_nm_ids': list(self.buyout_confirmation),
            'unresolved_nm_ids_by_date': {day: list(ids) for day, ids in self.unresolved_by_date.items()},
            'unknown_assortment_nm_ids_by_date': {day: data['unknown_assortment_nm_ids'] for day, data in days.items()},
            'day_scopes': days,
            # A later creation may explain an all-zero row in a wider request.
            # It must never change the earlier day's roster or scope version.
            'later_creations_by_date': {day: self.later_creations(day) for day in days},
            'approved_closure_families': list(APPROVED_CLOSURE_FAMILIES),
            'error': self.error,
        }


def _digest(value):
    return 'sha256:' + hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _valid_id(nm):
    return type(nm) is int and nm > 0


def compare_day_scope(pinned, current):
    """Compare two day_scope() results. A missing proof never authenticates a day."""
    before = set((pinned or {}).get('candidate_nm_ids', ()))
    after = set((current or {}).get('candidate_nm_ids', ()))
    known = bool(pinned and current and before and after and pinned.get('scope_version')
                 and current.get('scope_version') and pinned.get('business_date') == current.get('business_date')
                 and not current.get('unmapped_nm_ids') and not current.get('unknown_assortment_nm_ids'))
    return dict(current=known and pinned == current, added_nm_ids=sorted(after - before),
                removed_nm_ids=sorted(before - after), scope_known=known)


def build_scopes(snapshot, *, legacy_config, registry_config, dates, mode='shadow'):
    legacy = tuple(sorted({int(item.nm_id) for item in legacy_config}))
    confirmation = tuple(sorted({int(item.nm_id) for item in registry_config if item.enabled}))
    if snapshot is None:
        return CycleCatalogScopes(None, mode, legacy, legacy, {}, legacy, confirmation, {}, {})
    def ids(rows):
        return tuple(sorted({int(row['nm_id']) for row in rows
                             if type(row.get('nm_id')) is int and row['nm_id'] > 0}))
    valid = [row for row in snapshot.items if _valid_id(row.get('nm_id'))]
    if any(row.get('nm_id') is not None and not _valid_id(row.get('nm_id')) for row in snapshot.items):
        raise ValueError('sku_catalog_invalid_identity')
    if len(valid) != len({row['nm_id'] for row in valid}):
        raise ValueError('sku_catalog_ambiguous_identity')
    settings, unresolved, working = {}, {}, {}
    for day in sorted(set(dates)):
        entries = settings[day] = {}
        for row in valid:
            values = snapshot.settings_on(row, day)
            member = values.get('in_assortment')
            if row.get('pending_from') and row['pending_from'] > day and member is None:
                continue  # A future creation alone is not a candidate for yesterday.
            state = ('included' if member is True else 'excluded' if member is False
                     else 'pending' if values.get('assortment_state') == 'pending' else 'unknown')
            entries[row['nm_id']] = {'in_assortment': member, 'assortment_state': state,
                                     'product_type': values.get('product_type') or row.get('product_type') or 'other'}
        working[day] = tuple(sorted(nm for nm, v in entries.items() if v['in_assortment'] is True))
        unresolved[day] = tuple(sorted(nm for nm, v in entries.items() if v['assortment_state'] == 'unknown'))
    return CycleCatalogScopes(snapshot.version, mode, ids(snapshot.select('full')),
        ids(snapshot.select('visible')), working, legacy, confirmation, settings, unresolved, tuple(snapshot.items), tuple(snapshot.groups))


def load_cycle_scopes(db_path, *, legacy_config, registry_config, dates, observed_at=None, runtime_dir=None):
    mode = os.environ.get('WBC_SKU_CATALOG_CYCLE_MODE', 'shadow')
    if mode not in {'legacy', 'shadow', 'unified'}:
        raise ValueError('sku_catalog_cycle_mode_not_admitted:' + mode)
    if mode == 'legacy':
        return build_scopes(None, legacy_config=legacy_config, registry_config=registry_config, dates=dates, mode=mode)
    from packages.application.sku_catalog import read_catalog_snapshot, business_day
    dates = tuple(business_day(day) for day in dates)
    from packages.application.ready_publication import readonly
    # Read and release before external calls. A single version supplies both dates.
    with readonly(db_path) as conn:
        snapshot = read_catalog_snapshot(conn)
        retained = _retained_facts(conn, dates, observed_at, runtime_dir) if observed_at is not None else {}
    if mode == 'unified':
        full_ids = [row.get('nm_id') for row in snapshot.items if row.get('nm_id') is not None]
        if any(type(nm) is not int or nm <= 0 for nm in full_ids) or len(set(full_ids)) != len(full_ids):
            raise ValueError('sku_catalog_unified_identity_incomplete')
        expected = {item.nm_id for item in legacy_config} | {item.nm_id for item in registry_config if item.enabled}
        missing = sorted(expected - set(full_ids))
        if missing:
            raise ValueError('sku_catalog_unmapped_legacy_ids:' + ','.join(map(str, missing)))
    scopes = build_scopes(snapshot, legacy_config=legacy_config, registry_config=registry_config, dates=dates, mode=mode)
    return replace(scopes, retained_by_date=retained)


def recheck_day_scope(conn, pinned, *, observed_at, observations=None, legacy_config=(), runtime_dir=None):
    """Use the caller's transaction, including immediately before a conditional write.

    Supply the same source proofs as for day_scope(), revalidated by the caller.
    This function checks identity and applicability only, never completeness.
    """
    from packages.application.sku_catalog import read_catalog_snapshot, business_day, catalog_read_mode
    if not conn.in_transaction or not pinned or catalog_read_mode() == 'legacy':
        return compare_day_scope(pinned, None)
    day = business_day(pinned['business_date'])
    fresh = build_scopes(read_catalog_snapshot(conn), legacy_config=legacy_config, registry_config=(),
                         dates=[day], mode=catalog_read_mode())
    fresh = replace(fresh, retained_by_date=_retained_facts(conn, [day], observed_at, runtime_dir))
    return compare_day_scope(pinned, fresh.day_scope(day, observations))


def dated_order_rosters(db_path, days):
    """Positive order identities frozen on the original day, independent of D+6.

    Old Ready plans may have no such proof. Returning no entry for them leaves
    the existing capture contract intact and does not claim a zero-order day.
    """
    from packages.application.ready_publication import readonly, TABLE
    result = {}
    with readonly(db_path) as conn:
        for day in days:
            row = conn.execute(f"""
                SELECT json_extract(plan_json, ?) FROM {TABLE} WHERE as_of_date=?
                ORDER BY activated_at DESC, refreshed_at DESC, bundle_version DESC LIMIT 1
            """, ('$.metadata.sku_catalog_scopes.day_scopes."' + day + '"', day)).fetchone()
            if row and row[0]:
                proof = json.loads(row[0])
                if proof.get('business_date') != day or not proof.get('scope_version'):
                    raise ValueError('order_roster_date_or_version_unknown')
                ordered = proof['ordered_nm_ids']
                if not all(_valid_id(nm) for nm in ordered) or not set(ordered) <= set(proof['candidate_nm_ids']):
                    raise ValueError('order_roster_identity_unknown')
                result[day] = ordered
    return result


def observed_stock_or_order(observations):
    """Positive evidence is existential. A verified omission is never numeric."""
    positive, missing = [], []
    for source in ('wb_stock', 'fbs_stock', 'orders'):
        item = observations.get(source, {})
        value = item.get('value')
        numeric = (item.get('known') is True and item.get('row_present') is True
                   and type(value) in (int, float) and math.isfinite(value) and value >= 0)
        if numeric and value > 0:
            positive.append(source)
        elif not numeric:
            missing.append(source)
    state = 'positive' if positive else 'undetermined' if missing else 'zero_in_retained_observations'
    return {'state': state, 'positive_sources': positive, 'missing_or_unconfirmed_sources': missing}


def _confirmed_inactive(source, item):
    # "complete" covers all channels or all applicable warehouses and sizes
    # throughout the business day. A single snapshot never supplies that proof.
    if item.get('known') is not True or item.get('day_coverage') != 'complete':
        return False
    if item.get('row_present') is True:
        return type(item.get('value')) in (int, float) and item['value'] == 0
    return (source in ('orders', 'fbs_stock') and item.get('row_present') is False
            and item.get('value') is None and item.get('verified_absence') is True)


def obligation(settings, observations):
    """Project stock-or-order applicability only, independent of metric policy."""
    member = settings.get('in_assortment')
    if member is False:
        return {'state': 'not_required', 'reason': 'outside_working_assortment'}
    if member is not True and settings.get('assortment_state') not in ('pending', 'unmapped'):
        return {'state': 'requires_reconciliation', 'reason': 'catalog_history_unknown'}
    active = observed_stock_or_order(observations)['positive_sources']
    if active:
        return {'state': 'required', 'reason': 'positive_' + active[0]}
    if all(_confirmed_inactive(key, observations.get(key, {})) for key in ('wb_stock', 'fbs_stock', 'orders')):
        return {'state': 'not_required', 'reason': 'confirmed_zero_stock_and_orders'}
    return {'state': 'requires_reconciliation', 'reason': 'observation_coverage_unknown'}


def confirmed_wb_quantities(payload, day, now):
    """Positive physical quantities on the report date. Never infer absence from this slot."""
    from packages.business_time import business_date_from_timestamp, business_date_iso
    if not payload or payload.get("kind") != "success" or payload.get("snapshot_date") != day:
        return {}
    fetched = payload.get("fetched_at")
    # Today-only web API snapshots carry their real observation time. A CSV
    # historical report carries the date of its column, not today's download.
    if fetched:
        try:
            if business_date_from_timestamp(fetched) != day or datetime.fromisoformat(fetched) > now:
                return {}
        except (TypeError, ValueError):
            return {}
    elif day >= business_date_iso(now):
        return {}  # A live observation without its timestamp is unproven.
    values = {}
    seen = set()
    for item in payload.get("items", ()):
        row = item if isinstance(item, dict) else vars(item)
        nm, value = row.get("nm_id"), row.get("stock_total")
        if not _valid_id(nm) or nm in seen:
            return {}
        seen.add(nm)
        if type(value) in (int, float) and math.isfinite(value) and value > 0 and int(value) == value:
            values[nm] = dict(known=True, row_present=True, value=value, business_date=day,
                              evidence="stocks", observed_at=fetched, day_coverage="observations_only")
    return values


class _RetainedFacts(dict):
    observer_unavailable = False


def _retained_facts(conn, dates, now, runtime_dir=None):
    """Query existing accepted operands. Never infer a complete day from these rows."""
    from packages.application.wb_fbs_warehouse_registry import dated_stock_observations
    from packages.application.official_wb_physical_read import read_official_wb_day_observations

    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    result = _RetainedFacts({day: {} for day in dates})
    for day, facts in result.items():
        # Requests can predate a directory update. Do not restrict the integrity-
        # checked observation readers to the identities that survived the update.
        for name, readings in (
            ('wb_stock', read_official_wb_day_observations(conn, day=day, nm_ids=None, now=now)),
            ('fbs_stock', dated_stock_observations(conn, business_date=day, nm_ids=None, include_candidates=True)),
        ):
            for nm, rows in readings.items():
                evidence = [row for row in rows if datetime.fromisoformat(row['observed_at']) <= now]
                if evidence and _valid_id(nm):
                    facts.setdefault(nm, {})[name] = dict(
                        known=True, row_present=True, value=max(row['value'] for row in evidence),
                        value_semantics='maximum_confirmed_observation', day_coverage='observations_only',
                        evidence=evidence)

        if 'temporal_source_slot_snapshots' in tables:
            for source, role, raw in conn.execute("""
                    SELECT source_key, snapshot_role, payload_json FROM temporal_source_slot_snapshots
                    WHERE source_key IN ('sales_funnel_history','stocks') AND snapshot_date=?
                    AND snapshot_role IN ('accepted_current_snapshot','accepted_closed_day_snapshot')
                    AND julianday(captured_at)<=julianday(?)""", (day, now.isoformat())):
                payload = json.loads(raw)
                if source == 'stocks':
                    for nm, proof in confirmed_wb_quantities(payload, day, now).items():
                        facts[nm] = _merge_observations(facts.get(nm, {}), {'wb_stock': proof})
                    continue
                if (payload.get('kind') != 'success' or payload.get('date_from') != day
                        or payload.get('date_to') != day or (payload.get('diagnostics') or {}).get('zero_fill_applied')):
                    continue
                for row in payload.get('items', ()):
                    nm, value = row.get('nm_id'), row.get('value')
                    if (row.get('date') == day and row.get('metric') == 'orderCount' and _valid_id(nm)
                            and type(value) in (int, float) and math.isfinite(value) and value > 0):
                        facts.setdefault(nm, {})['orders'] = dict(
                            known=True, row_present=True, value=value, evidence=role, day_coverage='observations_only')

        if {'sheet_vitrina_v1_warehouse_functional_events', 'sheet_vitrina_v1_warehouse_functional_versions'} <= tables:
            for nm, in conn.execute("""
                    SELECT DISTINCT e.nm_id FROM sheet_vitrina_v1_warehouse_functional_events e
                    JOIN sheet_vitrina_v1_warehouse_functional_versions v USING(version_id)
                    WHERE e.business_date=? AND v.status='good'""", (day,)):
                if _valid_id(nm):
                    facts.setdefault(nm, {})['movement'] = True

    _add_fbs_orders(conn, result, now)
    # Same optional, local observer as the buyer priority calculation. It can
    # add candidates only. Its absence never certifies a day without orders.
    if runtime_dir is not None:
        path = Path(runtime_dir) / 'fbs_observer' / 'observations.sqlite3'
        if path.is_file():
            # The optional observer has its own writer. Never keep the main
            # writer waiting for it, or admit half of a failed observer scan.
            for attempt in range(2):
                captured = {d: {} for d in result}
                try:
                    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro',
                                                 uri=True, timeout=0.025)) as observer:
                        observer.execute('PRAGMA query_only=ON')
                        _add_fbs_orders(observer, captured, now)
                except (sqlite3.Error, OSError):
                    if attempt:
                        result.observer_unavailable = True
                    continue
                for day, rows in captured.items():
                    for nm, incoming in rows.items():
                        result[day][nm] = _merge_observations(result[day].get(nm, {}), incoming)
                break
    return result


def _add_fbs_orders(conn, result, now):
    from packages.application.wb_fbs_orders import OBSERVATIONS_TABLE
    from packages.business_time import CANONICAL_BUSINESS_TIMEZONE, business_date_iso
    if not result or not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                     (OBSERVATIONS_TABLE,)).fetchone():
        return
    start = datetime.fromisoformat(min(result)).replace(tzinfo=CANONICAL_BUSINESS_TIMEZONE)
    for nm, created, observed in conn.execute(f"""
            SELECT nm_id, source_created_at, observed_at FROM {OBSERVATIONS_TABLE}
            WHERE is_zero_order=0 AND observed_at>=?""",
            (start.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S'),)):
        try:
            creation = datetime.fromisoformat(created)
            observation = datetime.fromisoformat(observed)
            day = business_date_iso(creation)
            if day in result and _valid_id(nm) and creation <= observation <= now:
                result[day].setdefault(nm, {}).setdefault('orders', dict(
                    known=True, row_present=True, value=1, value_semantics='at_least_one',
                    evidence='fbs_order', day_coverage='observations_only'))
        except (TypeError, ValueError):
            continue  # Undated evidence cannot establish this day's activity.


def _merge_observations(retained, incoming):
    """A late missing row or a zero at the end of the day cannot erase activity."""
    positive = observed_stock_or_order(retained)['positive_sources']
    return {**retained, **incoming, **{key: retained[key] for key in positive}}


def shadow_completeness(scopes, live_sources, *, db_path=None):
    """Diagnostic only; never saves closure receipts or authorizes a refetch."""
    result = {}
    if db_path is not None and not scopes.retained_by_date:
        from packages.application.ready_publication import readonly
        with readonly(db_path) as conn:
            scopes = replace(scopes, retained_by_date=_retained_facts(
                conn, scopes.settings_by_date, datetime.now(timezone.utc)))
    from packages.domain.finance_daily_report import FIN_FIELDS, validate_finance_daily_projection
    from packages.application.sheet_vitrina_v1_live_plan import _payload_diagnostics
    fields = {
        'sales_funnel_history': ('history_lookup', ('orderCount', 'orderSum', 'openCount', 'cartCount')),
        'stocks': ('stocks_lookup', ('stock_total',)),
        'seller_funnel_snapshot': ('seller_funnel_lookup', ('view_count', 'open_card_count', 'ctr')),
        'web_source_snapshot': ('web_lookup', ('views_current', 'ctr_current', 'orders_current', 'position_avg')),
        'fin_report_daily': ('fin_lookup', ('fin_buyout_rub', *[key for key in FIN_FIELDS if key != 'fin_buyout_rub'])),
        'ads_compact': ('ads_compact_lookup', ('ads_sum', 'ads_views', 'ads_clicks', 'ads_orders')),
    }
    def cell(row, key):
        present = key in row if isinstance(row, dict) else hasattr(row, key)
        value = row.get(key) if isinstance(row, dict) else getattr(row, key, None)
        return {'present': present, 'value': value}

    for slot in live_sources.temporal_slots:
        lookups = live_sources.slot_lookups[slot.slot_key]
        statuses = {status.source_key: status for status in live_sources.statuses if status.temporal_slot == slot.slot_key}
        finance_proof = None
        finance_payload = getattr(lookups, 'fin_report_daily_result', None)
        report = _payload_diagnostics(finance_payload).get('finance_report')
        if isinstance(report, dict):
            try:
                finance_proof = validate_finance_daily_projection(finance_payload,
                    expected_date=slot.column_date, expected_nm_ids=report.get('roster_nm_ids', []))
            except (TypeError, ValueError):
                pass  # A dense projection without a valid receipt proves no source operations.
        day = {}
        entries = scopes.settings_by_date.get(slot.column_date, {})
        retained = scopes.retained_by_date.get(slot.column_date, {})
        orders = getattr(lookups, 'history_lookup', {})
        order_status = statuses.get('sales_funnel_history')
        positive_wb = getattr(lookups, 'positive_wb_stock', {})
        candidates = set(entries) | set(retained) | (set(scopes.closure) - set(scopes.facts) if scopes.version else set())
        if entries or scopes.version:
            candidates.update(nm for nm in orders if _valid_id(nm) and (
                nm not in scopes.facts or (cell(orders[nm], 'orderCount')['value'] or 0) > 0))
            candidates.update(finance_proof['observed_activity_nm_ids'] if finance_proof else ())
            candidates.update(positive_wb)
        for nm in sorted(candidates):
            settings = entries.get(nm, {'assortment_state': 'unmapped'})
            order_cell = cell(orders.get(nm, {}), 'orderCount')
            observations = _merge_observations(retained.get(nm, {}), {'orders': {
                'known': bool(order_status and order_status.kind in ('success', 'incomplete')
                              and order_status.column_date == slot.column_date),
                'row_present': nm in orders, 'metric_present': order_cell['present'],
                'value': order_cell['value'], 'day_coverage': 'observations_only',
            }})
            if nm in positive_wb:
                observations = _merge_observations(observations, {'wb_stock': positive_wb[nm]})
            for source in ('wb_stock', 'fbs_stock'):
                observations.setdefault(source, {'known': False, 'row_present': False,
                    'value': None, 'day_coverage': 'unknown', 'evidence': []})
            family_results = {}
            for source, (lookup_name, keys) in fields.items():
                lookup = getattr(lookups, lookup_name, {})
                status = statuses.get(source)
                cells = {key: cell(lookup[nm], key) if nm in lookup else {'present': False, 'value': None} for key in keys}
                primary_row = None
                row_kind = 'observed_row' if nm in lookup else 'missing_row'
                if source == 'fin_report_daily':
                    row_kind = 'projection_origin_unknown' if nm in lookup else 'missing_row'
                    if finance_proof and nm in finance_proof['observed_activity_nm_ids']:
                        primary_row, row_kind = True, 'observed_activity'
                    elif finance_proof and nm in finance_proof['no_activity_nm_ids']:
                        primary_row, row_kind = False, 'proven_no_activity_projection'
                family_results[source] = {
                    'source_state': status.kind if status else 'unavailable',
                    'source_report_date': (status.snapshot_date or status.date or status.date_from or None) if status else None,
                    'source_temporal_policy': status.temporal_policy if status else None,
                    'row_present': nm in lookup, 'row_kind': row_kind,
                    'primary_row_present': primary_row,
                    'metric': keys[0], 'metric_present': cells[keys[0]]['present'],
                    'value': cells[keys[0]]['value'], 'metrics': cells,
                    'no_activity_proven': row_kind == 'proven_no_activity_projection',
                    'readiness_contract': 'pending_owner_decision',
                    'missing_row_semantics': 'unapproved',
                    'affects_closure': False,
                }
            day[str(nm)] = {**obligation(settings, observations),
                            'observed_stock_or_order': observed_stock_or_order(observations),
                            'observations': observations, 'families': family_results}
        result[slot.column_date] = day
    return {'catalog_version': scopes.version, 'approved_closure_families': [], 'by_date': result}
