"""Pinned, dated SKU scopes with a reversible legacy/shadow/unified reader.

There is no switch here that can enable a new source closing policy: each
family needs a reviewed readiness/empty-response contract first.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Any

APPROVED_CLOSURE_FAMILIES: tuple[str, ...] = ()
# Commercial orders, money and buyouts always retain their full fact scope.
WORKING_FUNNEL_METRICS = frozenset({
    'total_view_count', 'total_open_card_count', 'total_openCount',
    'avg_addToCartConversion', 'total_cartCount', 'avg_cartToOrderConversion',
    'total_addToWishlistCount',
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
    error: str | None = None

    def config(self, purpose, day=None):
        from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item
        selected = set(self.facts if purpose == 'full' else self.visible if purpose == 'visible' else self.working_by_date.get(day, ()))
        return [ConfigV2Item(int(row['nm_id']), True, row.get('nomenclature_name') or str(row['nm_id']),
                            row.get('product_type') or 'other', index)
                for index, row in enumerate(self.rows, 1) if row.get('nm_id') in selected]

    def public(self):
        return {
            'catalog_version': self.version, 'mode': self.mode,
            'fact_nm_ids': list(self.facts), 'visible_nm_ids': list(self.visible),
            'working_nm_ids_by_date': {day: list(ids) for day, ids in self.working_by_date.items()},
            'legacy_closure_nm_ids': list(self.closure),
            'buyout_confirmation_nm_ids': list(self.buyout_confirmation),
            'unresolved_nm_ids_by_date': {day: list(ids) for day, ids in self.unresolved_by_date.items()},
            'unknown_assortment_nm_ids_by_date': {day: sorted(nm for nm, values in entries.items() if values.get('in_assortment') is None) for day, entries in self.settings_by_date.items()},
            'approved_closure_families': list(APPROVED_CLOSURE_FAMILIES),
            'error': self.error,
        }


def build_scopes(snapshot, *, legacy_config, registry_config, dates, mode='shadow'):
    legacy = tuple(sorted({int(item.nm_id) for item in legacy_config}))
    confirmation = tuple(sorted({int(item.nm_id) for item in registry_config if item.enabled}))
    if snapshot is None:
        return CycleCatalogScopes(None, mode, legacy, legacy, {}, legacy, confirmation, {}, {})
    def ids(rows):
        return tuple(sorted({int(row['nm_id']) for row in rows
                             if isinstance(row.get('nm_id'), int) and row['nm_id'] > 0}))
    settings, unresolved, working = {}, {}, {}
    for day in sorted(set(dates)):
        settings[day] = {row['nm_id']: dict(snapshot.settings_on(row, day))
                         for row in snapshot.items if isinstance(row.get('nm_id'), int) and row['nm_id'] > 0}
        working[day] = ids(snapshot.select('working', business_date=day))
        unresolved[day] = tuple(sorted(nm for nm, values in settings[day].items()
                                      if values.get('in_assortment') is None or values.get('completeness_rule') is None))
    return CycleCatalogScopes(snapshot.version, mode, ids(snapshot.select('full')),
        ids(snapshot.select('visible')), working, legacy, confirmation, settings, unresolved, tuple(snapshot.items))


def load_cycle_scopes(db_path, *, legacy_config, registry_config, dates):
    mode = os.environ.get('WBC_SKU_CATALOG_CYCLE_MODE', 'shadow')
    if mode not in {'legacy', 'shadow', 'unified'}:
        raise ValueError('sku_catalog_cycle_mode_not_admitted:' + mode)
    if mode == 'legacy':
        return build_scopes(None, legacy_config=legacy_config, registry_config=registry_config, dates=dates, mode=mode)
    from packages.application.sku_catalog import read_catalog_snapshot
    from packages.application.ready_publication import readonly
    # Read and release before external calls. A single version supplies both dates.
    with readonly(db_path) as conn:
        snapshot = read_catalog_snapshot(conn)
    if mode == 'unified':
        full_ids = [row.get('nm_id') for row in snapshot.items]
        if any(type(nm) is not int or nm <= 0 for nm in full_ids) or len(set(full_ids)) != len(full_ids):
            raise ValueError('sku_catalog_unified_identity_incomplete')
        missing = sorted({item.nm_id for item in legacy_config} - set(full_ids))
        if missing:
            raise ValueError('sku_catalog_unmapped_legacy_ids:' + ','.join(map(str, missing)))
    return build_scopes(snapshot, legacy_config=legacy_config, registry_config=registry_config, dates=dates, mode=mode)


def obligation(settings, observations):
    """Observations are explicit: source -> {known, row_present, value}.

    Missing rows and unknown source coverage never stand in for zero. Positive
    evidence in any one of WB/FBS/orders suffices, even when another is unknown.
    """
    member, rule = settings.get('in_assortment'), settings.get('completeness_rule')
    if member is False:
        return {'state': 'not_required', 'reason': 'outside_working_assortment'}
    if member is None or rule is None:
        return {'state': 'requires_reconciliation', 'reason': 'catalog_history_unknown'}
    if rule == 'never':
        return {'state': 'not_required', 'reason': 'manual_never'}
    if rule == 'always':
        return {'state': 'required', 'reason': 'manual_always'}
    if rule != 'stock_or_order':
        return {'state': 'requires_reconciliation', 'reason': 'rule_unknown'}
    for source in ('wb_stock', 'fbs_stock', 'orders'):
        item = observations.get(source, {})
        if item.get('known') and item.get('row_present') and isinstance(item.get('value'), (int, float)) and item['value'] > 0:
            return {'state': 'required', 'reason': 'positive_' + source}
    if all(observations.get(source, {}).get('known') and observations[source].get('row_present')
           and observations[source].get('value') == 0
           and observations[source].get('day_coverage') == 'complete' for source in ('wb_stock', 'fbs_stock', 'orders')):
        return {'state': 'not_required', 'reason': 'confirmed_zero_stock_and_orders'}
    return {'state': 'requires_reconciliation', 'reason': 'observation_coverage_unknown'}


def shadow_completeness(scopes, live_sources, *, db_path=None):
    """Diagnostic only; never saves closure receipts or authorizes a refetch."""
    result = {}
    stock_observations = {}
    if db_path is not None:
        from packages.application.ready_publication import readonly
        from packages.application.wb_fbs_warehouse_registry import dated_stock_observations
        from packages.application.official_wb_physical_read import read_official_wb_day_observations
        with readonly(db_path) as conn:
            for day in scopes.settings_by_date:
                stock_observations[day] = {
                    'fbs_stock': dated_stock_observations(conn, business_date=day, nm_ids=scopes.facts),
                    'wb_stock': read_official_wb_day_observations(conn, day=day, nm_ids=scopes.facts),
                }
    fields = {
        'sales_funnel_history': ('history_lookup', 'orderCount'),
        'stocks': ('stocks_lookup', 'stock_total'),
        'seller_funnel_snapshot': ('seller_funnel_lookup', None),
        'web_source_snapshot': ('web_lookup', None),
        'fin_report_daily': ('fin_lookup', None),
    }
    def value(row, key):
        return row.get(key) if isinstance(row, dict) else getattr(row, key, None)
    for slot in live_sources.temporal_slots:
        lookups = live_sources.slot_lookups[slot.slot_key]
        statuses = {status.source_key: status for status in live_sources.statuses if status.temporal_slot == slot.slot_key}
        day = {}
        for nm, settings in scopes.settings_by_date.get(slot.column_date, {}).items():
            observations = {}
            for evidence, source, lookup_name, key in (
                    ('wb_stock', 'stocks', 'stocks_lookup', 'stock_total'),
                    ('orders', 'sales_funnel_history', 'history_lookup', 'orderCount')):
                lookup = getattr(lookups, lookup_name)
                status = statuses.get(source)
                observations[evidence] = {'known': bool(status and status.kind == 'success'),
                    'row_present': nm in lookup, 'value': value(lookup[nm], key) if nm in lookup else None}
            for source in ('wb_stock', 'fbs_stock'):
                evidence = stock_observations.get(slot.column_date, {}).get(source, {}).get(nm, [])
                # The maximum is only existential evidence, not a daily balance.
                observations[source] = {'known': bool(evidence), 'row_present': bool(evidence),
                    'value': max((row['value'] for row in evidence), default=None),
                    'value_semantics': 'maximum_confirmed_observation',
                    'day_coverage': 'observations_only' if evidence else 'unknown',
                    'evidence': evidence}
            family_results = {}
            for source, (lookup_name, key) in fields.items():
                lookup = getattr(lookups, lookup_name)
                status = statuses.get(source)
                family_results[source] = {
                    'source_state': status.kind if status else 'unavailable',
                    'source_report_date': (status.snapshot_date or status.date or status.date_from or None) if status else None,
                    'source_temporal_policy': status.temporal_policy if status else None,
                    'row_present': nm in lookup,
                    'value': value(lookup[nm], key) if key and nm in lookup else None,
                    'readiness_contract': 'pending_owner_decision',
                    'missing_row_semantics': 'unapproved',
                    'affects_closure': False,
                }
            day[str(nm)] = {**obligation(settings, observations), 'observations': observations, 'families': family_results}
        result[slot.column_date] = day
    return {'catalog_version': scopes.version, 'approved_closure_families': [], 'by_date': result}
