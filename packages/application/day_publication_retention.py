"""Keep dated observations and their projections together on rolling refresh.

The compiler can be invalidated by a new formula, a roster or another date.
None of those events is a receipt for replacing an already published report.
"""
from __future__ import annotations

from datetime import date, timedelta
import json
import math

from packages.application.day_sources import BUYER, FUNNEL, IMPRESSIONS, SEARCH, AD_VALUES, morning, stamp
from packages.application.vitrina_economics import METRICS as PROXY, TOTALS as PROXY_TOTALS
from packages.application.ready_publication import ReadyPublicationConflict, TABLE, canonical, digest, readonly
from packages.business_time import business_date_iso

BUYOUT = 'buyoutPercent'
RETAINED = 'publication_retention_by_date'
_CTR_SCOPES = 'publication_ctr_scopes'
_SCOPED_ADS = 'reviewed_ads_replacement'
_REPRICED = 'retained_proxy_pricing_v1'
_INPUTS = ('orderCount', 'orderSum', 'ads_sum')
_FUNNEL_TOTALS = ('|total_open_card_count', '|total_view_count')
_FIELDS = {
    FUNNEL: ('orderCount', 'orderSum', 'open_card_count', 'cartCount', 'addToWishlistCount'),
    IMPRESSIONS: ('view_count',),
    SEARCH: ('views_current', 'orders_current', 'ctr_current', 'position_avg'),
    'ads_compact': AD_VALUES,
}

# Publication dependencies only. The formulas stay in the native evaluator.
_SOURCES = {field: source for source, fields in _FIELDS.items() for field in fields}
_SOURCES[BUYOUT] = BUYOUT
_PROXY = {key.removeprefix('total_') for key in (*PROXY, *PROXY_TOTALS)}
_OPERANDS = {
    'ctr': ('open_card_count', 'view_count'),
    'addToCartConversion': ('cartCount', 'open_card_count'),
    'cartToOrderConversion': ('orderCount', 'cartCount'),
    'weighted_price_seller_discounted': ('orderCount', 'orderSum'),
    'weighted_search_position': ('orderCount', 'position_avg'),
    'ads_cpc': ('ads_sum', 'ads_clicks'), 'ads_ctr': ('ads_clicks', 'ads_views'),
    'ads_cr': ('ads_orders', 'ads_clicks'),
    'ads_drr_total': ('ads_sum', 'orderSum'), 'ads_drr': ('ads_sum', 'orderSum'),
    'ads_drr_attributed_total': ('ads_sum', 'ads_sum_price'),
    'ads_drr_attributed': ('ads_sum', 'ads_sum_price'),
    **{key: ('orderCount', 'orderSum', 'ads_sum') for key in _PROXY},
}


def _field(rid):
    return rid.partition('|')[2].removeprefix('total_').removeprefix('avg_')


def _operands(rid):
    field = _field(rid)
    if field == 'ctr_current' and not rid.startswith('SKU:'):
        return ('ctr_current', 'views_current')
    return _OPERANDS.get(field, (field,) if field in _SOURCES else ())


def dependencies(rid):
    return tuple(dict.fromkeys(_SOURCES[k] for k in _operands(rid)))


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _witness(day, source, receipt):
    at = stamp(receipt.get('source_observed_at'))
    if (receipt.get('source_key') == source and receipt.get('column_date') == day
            and receipt.get('source_as_of_date') == day and receipt.get('version')
            and receipt.get('response_complete') is True and receipt.get('fresh') is True
            and not receipt.get('preview') and at and at >= morning(day)):
        return dict(version=receipt['version'], observed_at=at.isoformat(),
                    content=digest(canonical(receipt.get('sku_values', {}))))


def _conflicts(source, receipt, values):
    """Compare SKU identities, not just totals. API cart and open counts
    must be operands from one report, even if the bot has a plausible sum.
    """
    columns = receipt.get('sku_values') or {}
    conflicts = set()
    if source == FUNNEL and 'openCount' in columns and columns['openCount'] != columns.get('open_card_count'):
        conflicts.add('open_card_count')
    for field in _FIELDS[source]:
        column = columns.get(field, {})
        for nm, actual in values.get(field, {}).items():
            expected = column.get(nm)
            if not _number(actual):
                continue
            if not _number(expected) or not math.isclose(actual, expected, rel_tol=0, abs_tol=1e-7):
                conflicts.add(field)
    return conflicts


def unproven(rid, issues):
    """Without a dated predecessor suppress only conflicting inputs and dependants."""
    for source in dependencies(rid):
        if source not in issues:
            continue
        item = issues[source]
        if item['report'] or not set(item['fields']).isdisjoint(_operands(rid)):
            return True
    return False


def _sku_values(rows):
    values = {}
    for rid, value in rows.items():
        prefix, _, field = rid.partition('|')
        if prefix.startswith('SKU:') and field in _SOURCES:
            values.setdefault(field, {})[prefix[4:]] = value
    return values


def ready_losses(plan, previous, day, *, excluded=()):
    """A failed retry cannot supersede the earlier exact-day Ready column.

    Leave the attempt's own receipts intact for completeness and recovery.
    Carry only compact identifiers of the report whose values are displayed.
    """
    meta = plan.metadata or {}
    raw = meta.get('day_sources_v1', {}).get(day, {})
    prior = previous.get('metadata', {})
    old = prior.get('day_sources_v1', {}).get(day, {})
    saved = prior.get(RETAINED, {}).get(day, {})
    if not (old or saved or raw):
        return {}
    sheet = next(s for s in plan.sheets if s.sheet_name == 'DATA_VITRINA')
    index = sheet.header.index(day)
    values = {r[1]: r[index] for r in sheet.rows}
    sku = _sku_values(values)
    lost = set()
    if previous:
        original = next(s for s in previous['sheets'] if s['sheet_name'] == 'DATA_VITRINA')
        before = original['header'].index(day)
        for row in original['rows']:
            if row[1] not in excluded and _number(row[before]) and values.get(row[1]) in (None, ''):
                lost.add(row[1])
    issues = {}
    for source, fields in _FIELDS.items():
        baseline = saved[source]['report'] if source in saved else _witness(day, source, old.get(source, {}))
        receipt = raw.get(source, {})
        current = _witness(day, source, receipt)
        if not current and baseline:
            reason = 'report_incomplete'
        elif current and baseline and stamp(current['observed_at']) < stamp(baseline['observed_at']):
            reason = 'report_older'
        elif current and baseline and current['version'] == baseline['version'] and current != baseline:
            reason = 'report_version_conflict'
        elif current and (baseline or source == FUNNEL) and (conflicts := _conflicts(source, receipt, sku)):
            issues[source] = dict(reason='operands_mismatch', report=baseline, fields=sorted(conflicts))
            continue
        elif baseline and any(rid.partition('|')[2].removeprefix('total_') in fields for rid in lost):
            reason = 'observation_missing'
        else:
            continue
        issues[source] = dict(reason=reason, report=baseline)
    return issues


def ads_operands(rows):
    """Pin the SKU observations, including the denominator. Keep blanks distinct from zero."""
    return {rid: float(value) for rid, value in rows.items() if rid.startswith('SKU:')
            and rid.partition('|')[2] in (*AD_VALUES, 'orderSum', 'orderCount') and _number(value)}


def _proxy_values(rows, *, inputs):
    """History can add empty structural rows. Zero is a measured value."""
    return {rid: float(value) for rid, value in rows.items() if _number(value) and (
        rid.startswith('SKU:') and rid.partition('|')[2] in (_INPUTS if inputs else PROXY)
        or not inputs and rid.startswith('TOTAL|') and rid.partition('|')[2] in PROXY_TOTALS)}


def _signature(day, values, buyout_rate):
    rate = float(buyout_rate)
    return dict(rate=rate, digest=digest(canonical(
        [day, rate, _proxy_values(values, inputs=True), _proxy_values(values, inputs=False)])))


def reprice_retained(plan, conn, book, previous_json):
    """Price the accepted orders, not the failed retry's observations.

    The first protection pass has restored the original inputs AND their old
    dependent projections. Rebind prices after that pass, before coverage and
    the final seal checks. Never make a missing input or rejected report fresh.
    """
    from dataclasses import asdict, replace
    from packages.application.vitrina_last_known_cost import DAILY_FROM, bind_closed_costs
    from packages.application.vitrina_economics import project_catalog_economics
    from packages.application.web_vitrina_management_history import data_sheet, dated_parameters
    day, meta = plan.as_of_date, plan.metadata or {}
    issues = meta.get(RETAINED, {}).get(day, {})
    affected = {k: issues[k].get('report') for k in (FUNNEL, 'ads_compact') if k in issues}
    if (day < DAILY_FROM or day not in plan.date_columns or not affected or not all(affected.values())
            or not previous_json or not book or not book.get('active') or book.get('publication_error')):
        return plan
    bound = bind_closed_costs(plan, book, {day}, connection=conn)
    total = 'TOTAL|total_proxy_profit_4_rub'
    old = meta.get('server_cell_presentation', {}).get(total, {}).get(day, {}).get('evidence', {})
    if not (bound.metadata.get('daily_closed_costs', {}).get(day) or old.get('closed_cost_dates')
            or old.get('preliminary_scope') or old.get('missing_scope')):
        return plan
    original = data_sheet(json.loads(previous_json))
    previous_index = original['header'].index(day)
    prior = _proxy_values({r[1]: r[previous_index] for r in original['rows']}, inputs=True)
    parameters = dated_parameters(conn, day)
    if not parameters or not parameters[1]:
        return plan
    payload = asdict(bound)
    idx = data_sheet(payload)['header'].index(day)
    before = {r[1]: r[idx] for r in data_sheet(payload)['rows']}
    if not prior or prior != _proxy_values(before, inputs=True):
        return plan
    revised = project_catalog_economics(payload, day=day, parameters=parameters)
    sheet = data_sheet(revised)
    after = {r[1]: r[idx] for r in sheet['rows']}
    # Price recovery never permits the loss of an accepted projection.
    if (not _number(after.get(total))
            or _proxy_values(before, inputs=False).keys() - _proxy_values(after, inputs=False).keys()):
        return plan
    final = revised['metadata']
    coverage = final['catalog_economics_coverage'][day]['4']
    # A previously priced SKU may move from quote to intake to exact, never
    # in reverse. An older reporting day is also a loss of price evidence.
    for scope in coverage['eligible_scope']:
        if not _number(before.get(scope + '|proxy_profit_4_rub')):
            continue
        was = old.get('closed_cost_dates', {}).get(scope)
        now = coverage.get('closed_cost_dates', {}).get(scope)
        if now and (not was or now < was):
            return plan
        if scope in coverage.get('preliminary_scope', ()) and not was and scope not in old.get('preliminary_scope', ()):
            return plan
    final.setdefault(_REPRICED, {})[day] = _signature(day, after, parameters[1].buyout_rate)
    return replace(plan, metadata=final, sheets=[
        replace(s, rows=sheet['rows'], row_count=len(sheet['rows'])) if s.sheet_name == 'DATA_VITRINA'
        else s for s in plan.sheets])


def _priced_groups(before, after, groups, rate):
    """Groups are compiled from the verified SKU rows and do not exist in Ready."""
    keys = {k for k in before.keys() | after.keys() if k.startswith('GROUP:') and _field(k) in _PROXY}
    if not keys:
        return True
    if not groups or any(_number(before.get(k)) and not _number(after.get(k)) for k in keys):
        return False
    for prefix in {k.partition('|')[0] for k in keys}:
        members = ['SKU:' + nm + '|' for nm, group in groups.items()
                   if group == 'group:' + prefix[6:] and _number(after.get('SKU:' + nm + '|proxy_profit_4_rub'))]
        if any(not _number(after.get(s + key)) for s in members for key in _INPUTS):
            return False
        profit = sum(after[s + 'proxy_profit_4_rub'] for s in members) if members else None
        revenue = sum(after[s + 'orderSum'] for s in members) * rate
        quantity = sum(after[s + 'orderCount'] for s in members) * rate
        expected = (profit, profit / revenue if revenue else None, profit / quantity if quantity else None)
        for metric, value in zip(PROXY_TOTALS, expected):
            key = prefix + '|' + metric
            if key not in keys:
                continue
            actual = after.get(key)
            if value is None:
                if actual not in (None, ''):
                    return False
            elif not _number(actual) or not math.isclose(actual, value, rel_tol=1e-12, abs_tol=1e-8):
                return False
    return True


def _same_priced_inputs(previous, unit, proof):
    """Even a genuine Ready witness cannot license changed or swapped inputs."""
    if (not isinstance(proof, dict) or not _number(proof.get('rate')) or proof['rate'] <= 0
            or previous.get('dated_group_ids') != unit.get('dated_group_ids')):
        return False
    before, after = ({k: obj['cells'][k][0] for k in obj['members']} for obj in (previous, unit))
    raw = _proxy_values(before, inputs=True)
    return (bool(raw) and raw == _proxy_values(after, inputs=True)
            and _proxy_values(before, inputs=False).keys() <= _proxy_values(after, inputs=False).keys()
            and proof == _signature(unit['date'], after, proof['rate'])
            and _priced_groups(before, after, unit.get('dated_group_ids'), proof['rate']))


def _ads_evidence(conn, day, key, marker):
    """The marker alone grants nothing. Check both persisted images in this snapshot."""
    if not marker or not marker.get('archive_object') or marker.get('kind') != 'incomplete' or key[1] != day:
        return None
    row = conn.execute(f"""SELECT p.inputs_json,p.after_digest,s.plan_json FROM
        sheet_vitrina_v1_ready_publications p JOIN {TABLE} s USING(bundle_version,as_of_date)
        WHERE p.operation_id=? AND p.attempt_id='1' AND p.kind='retained_ads_observation'
        AND p.state='complete' AND p.book_required=0 AND p.ready_required=1
        AND p.bundle_version=? AND p.as_of_date=?""", (marker.get('operation_id'), *key)).fetchone()
    if not row or row[1] != digest(row[2]):
        return None
    proof = json.loads(row[0])
    source = conn.execute("""SELECT * FROM temporal_source_slot_snapshots WHERE source_key='ads_compact'
        AND snapshot_date=? AND snapshot_role='accepted_closed_day_snapshot'""", (day,))
    record = source.fetchone()
    if (record and proof.get('day') == day and proof.get('archive_object') == marker['archive_object']
            and proof.get('source_sha256') == digest(canonical(dict(zip((c[0] for c in source.description), record))))):
        return proof


def ready_evidence(runtime, day, key):
    """Same binding and snapshot as the compiler. Never load another day's source."""
    from packages.application.day_publication_projection import ctr_scopes
    if not key:
        return {}, {}
    with readonly(runtime.db_path) as conn:
        row = conn.execute(f"""SELECT json_extract(plan_json, ?, ?, '$.metadata.sku_catalog_scopes', ?, ?) FROM {TABLE}
            WHERE bundle_version=? AND as_of_date=?""",
            (f'$.metadata.{RETAINED}."{day}"', f'$.metadata.day_sources_v1."{day}"',
             f'$.metadata.ads_partial_publications."{day}"', f'$.metadata.{_REPRICED}."{day}"', *key)).fetchone()
        if not row:
            raise ReadyPublicationConflict('day_ready_binding_missing')
        issues, reports, catalog, marker, pricing = json.loads(row[0])
        proof = _ads_evidence(conn, day, key, marker)
    reports = reports or {}
    reports.pop(_REPRICED, None)
    if key[1] == day and pricing:
        reports[_REPRICED] = pricing
    reports.pop(_SCOPED_ADS, None)
    if proof:
        reports[_SCOPED_ADS] = proof
    reports.pop(_CTR_SCOPES, None)
    if scopes := ctr_scopes(catalog or {}, day):
        reports[_CTR_SCOPES] = scopes
    return issues or {}, reports


def ctr_aggregate(rid):
    return rid.startswith(('GROUP:', 'TOTAL|')) and rid.endswith(('|ctr', *_FUNNEL_TOTALS))


def incompatible_ctr(unit, previous=None, *, require_binding=False):
    """A deliberate blank or a different roster is not a missing observation."""
    cells = unit['cells']
    scopes = unit.get(_CTR_SCOPES, {})
    old = (previous or {}).get(_CTR_SCOPES, {})
    before = (previous or {}).get('dated_group_ids', {})
    after = unit.get('dated_group_ids', {})
    def roster(mapping, prefix):
        group = 'group:' + prefix.partition(':')[2]
        return {n for n, g in mapping.items() if prefix == 'TOTAL' or g == group}

    excluded = set()
    for prefix in {rid.partition('|')[0] for rid in unit['members'] if ctr_aggregate(rid)}:
        rid = prefix + '|ctr'
        operands = [prefix + key for key in _FUNNEL_TOTALS]
        if prefix in scopes and (require_binding or prefix in old):
            # A legacy edition cannot prove which of the group's members
            # contributed. Never stamp its sums with a new working selection.
            changed = old.get(prefix) != scopes[prefix]
        else:
            # A legacy object only proves the dated group, not its active subset.
            changed = before and after and roster(before, prefix) != roster(after, prefix)
        optional = (after and prefix not in scopes and all(
            k in cells and cells[k][0] in (None, '') and cells[k][11:13] == ['complete', 0]
            for k in (rid, *operands)))
        if changed or optional or prefix in scopes and scopes[prefix] is None:
            excluded.update((rid, *operands))
        elif rid in cells and cells[rid][0] in ('', None) and cells[rid][8] == 'undefined':
            excluded.add(rid)
    return excluded


def _restore(unit, previous, retained):
    """Restore all 16 fields, including zero, text, quality and counters.
    Preserve the old provenance only for rows actually restored.
    """
    provenance = dict(unit.get('source_metric_provenance', {}))
    old_provenance = previous.get('source_metric_provenance', {})
    from packages.application.day_publication_projection import projected_warnings
    # Restoring an old complete cell would hide a failed refresh or attach
    # the old value to a group whose roster changed.
    for rid in retained.keys() - projected_warnings(unit):
        unit['cells'][rid] = previous['cells'][rid]
        prefix = rid.partition('|')[0]
        if rid.endswith('|ctr') and prefix in previous.get(_CTR_SCOPES, {}):
            unit.setdefault(_CTR_SCOPES, {})[prefix] = previous[_CTR_SCOPES][prefix]
        if rid in old_provenance:
            provenance[rid] = old_provenance[rid]
        else:
            provenance.pop(rid, None)
    if provenance or 'source_metric_provenance' in unit:
        unit['source_metric_provenance'] = provenance
    quality = unit.get('source_metric_quality')
    if quality:
        # A matching source proof for the discarded candidate must never
        # attest retained values. The dated roster is still valid.
        for source in (SEARCH, IMPRESSIONS):
            if any(source in dependencies(rid) for rid in retained):
                quality['sources'].pop(source, None)


def _changed_operands(common, prior, current, refreshed, first):
    """Only an observed change of this SKU's own input can justify a revision."""
    changed = {}
    conflicts = set()
    for rid in common:
        prefix, _, field = rid.partition('|')
        source = _SOURCES.get(field)
        if (not prefix.startswith('SKU:') or (source not in refreshed and source not in first)
                or not _number(current[rid][0]) or prior[rid][0] == current[rid][0]):
            continue
        # A legacy edition has no recorded report version. A first receipt
        # can fill a gap only if it agrees with all existing SKU observations.
        if source in first and prior[rid][0] not in (None, ''):
            conflicts.add(source)
        changed.setdefault(field, set()).add(prefix[4:])
    return {k: v for k, v in changed.items() if _SOURCES[k] not in conflicts}, conflicts


def _affected(rid, changed, previous, unit, *, rejecting=False):
    ids = set().union(*(changed.get(field, ()) for field in _operands(rid)))
    if not ids:
        return False
    prefix = rid.partition('|')[0]
    if prefix.startswith('SKU:'):
        return prefix[4:] in ids
    if prefix == 'TOTAL':
        return True
    # The current catalog label is not a dated roster. A correction in a
    # different group must not re-run this group's ratios or counters.
    group = 'group:' + prefix.partition(':')[2]
    def members(obj):
        return {nm for nm, key in obj.get('dated_group_ids', {}).items() if key == group}
    roster, incoming = members(previous), members(unit)
    if rejecting:
        # A rejected SKU can affect either end of a changed mapping. An
        # unknown mapping cannot establish independence for a group.
        return (bool(ids & (roster | incoming)) or any(
            nm not in obj.get('dated_group_ids', {}) for obj in (previous, unit) for nm in ids))
    return bool(roster & ids) and roster == incoming


def _discount_losses(previous, unit, common, report):
    """A recompile can lose a historical mean when the eligible roster contracts.
    Recover only a published set of observations, never a new buyer receipt.
    """
    from packages.application.sheet_vitrina_v1_authenticated_buyer import (
        AVG_EFFECTIVE_DISCOUNT_METRIC_KEY as mean, EFFECTIVE_DISCOUNT_METRIC_KEY as metric)
    day = unit['date']
    prior, current = previous['cells'], unit['cells']
    old = previous.get('source_metric_provenance', {})
    incoming = unit.get('source_metric_provenance', {})
    lost_means = [rid for rid in common if rid.endswith('|' + mean) and rid.startswith(('TOTAL|', 'GROUP:'))
                  and _number(prior[rid][0]) and (current[rid][0] in (None, '') or (
                      _number(current[rid][0]) and current[rid][0] == prior[rid][0]
                      and old.get(rid) and not incoming.get(rid)))]
    if not lost_means:
        return set()
    binding = report.get('projection_binding', {})
    applicable = report.get('buyer_applicable_nm_ids')
    if 'buyer_applicable_nm_ids' in report and (
            not isinstance(applicable, list) or not all(type(n) is int and n > 0 for n in applicable)
            or len(set(applicable)) != len(applicable)):
        return set()
    if any(report.get(k, value) != value for k, value in (
            ('column_date', day), ('source_as_of_date', day), ('source_key', BUYER))):
        return set()

    def sample(item):
        return item.get('observation_reference'), stamp(item.get('measured_at'))

    def context(item):
        return tuple(item.get(k) for k in ('profile_reference', 'auth_run_reference', 'frozen_input_digest'))

    def matching(rid, proof, group):
        # GROUP proofs identify their SKU observations, but older editions
        # store the profile and authenticated session only on the SKU rows.
        observations = proof.get('metric_observations', [])
        digest = proof.get('frozen_input_digest')
        if (not observations or not digest or proof.get('source_key') != BUYER
                or proof.get('business_date') != day or proof.get('metric_key') != metric
                or proof.get('daily_covered_count') != len(observations)
                or group and proof.get('group_key') != group):
            return set()
        expected = {sample(item): item.get('nm_id') for item in observations}
        if len(expected) != len(observations):
            return set()
        seen, missing, covered = set(), set(), set()
        identity = None
        for sku in constituents:
            nm = sku.split('|')[0][4:]
            if group:
                membership = [obj.get('dated_group_ids', {}).get(nm) == 'group:' + group
                              for obj in (previous, unit)]
                if membership[0] != membership[1]:
                    return set()
                if not membership[0]:
                    continue
            was, now = prior.get(sku, [None])[0], current.get(sku, [None])[0]
            if not _number(was) and not _number(now):
                continue
            before, after = old.get(sku, {}), incoming.get(sku, {})
            facts = before.get('metric_observations', [])
            if (sku not in common or not _number(was) or len(facts) != 1 or not all(context(before))
                    or before.get('frozen_input_digest') != digest):
                return set()
            key = sample(facts[0])
            if (not all(key) or business_date_iso(key[1]) != day or key not in expected or key in seen
                    or group and str(expected[key]) != nm):
                return set()
            identity = identity or context(before)
            for detail in (before, after):
                if detail and (context(detail) != identity or detail.get('business_date') != day
                        or detail.get('metric_key') != metric or detail.get('source_key') != BUYER):
                    return set()
            fact = report.get('facts', {}).get(nm, {}).get(metric, {})
            if fact and (context(fact)[:2] != identity[:2] or fact.get('value') != was
                         or (fact.get('observation_reference'), stamp(fact.get('observed_at'))) != key):
                return set()
            seen.add(key)
            covered.add(int(nm))
            samples = [sample(item) for item in after.get('metric_observations', [])]
            if samples and samples != [key]:
                return set()
            if now in (None, ''):
                missing.add(sku)
            elif now != was or not samples:
                return set()
        if seen != expected.keys() or len(missing) == len(seen):
            return set()
        if applicable is not None:
            # An old Ready can still name all 72 requests. A narrower
            # projection may keep exactly the 66 original contributors.
            groups = unit.get('dated_group_ids', {})
            selected = {n for n in applicable if not group or groups.get(str(n)) == 'group:' + group}
            requested = {item.get('nm_id') for item in proof.get('latest_attempts', [])}
            if selected != covered and not (selected == requested and covered <= requested
                                            and len(requested) == proof.get('requested_count')):
                return set()
        for detail in (proof, incoming.get(rid) or {}, binding):
            if (detail.get('business_date', day) != day or detail.get('source_key', BUYER) != BUYER
                    or detail.get('metric_key', metric) != metric
                    or any(v != identity[i] for i, v in enumerate(context(detail)) if v is not None)):
                return set()
        return {rid, *missing}

    losses = set()
    constituents = {k for k in (*unit['members'], *previous['members'])
                    if k.startswith('SKU:') and k.endswith('|' + metric)}
    for rid in lost_means:
        losses.update(matching(rid, old.get(rid, {}), rid.split('|')[0].partition(':')[2]))
    return losses


def protect_rolling(store, old, unit, *, business_day, deadline, issues, reports):
    from packages.application.owned_history_native_ack import _object
    day = unit['date']
    if day >= business_day:
        return unit
    yesterday = (date.fromisoformat(business_day) - timedelta(days=1)).isoformat()
    archived = day < yesterday
    scopes = reports.get(_CTR_SCOPES, {})
    if scopes and not archived and any(map(ctr_aggregate, unit['members'])):
        unit[_CTR_SCOPES] = dict(scopes)
    witnesses = {key: proof for key in _FIELDS
                 if (proof := _witness(day, key, reports.get(key, {}))) and key not in issues}
    if witnesses:
        unit['publication_reports'] = witnesses
    if not old or day not in old['days'] or old.get('rolling14', {}).get('business_date', business_day) <= day:
        # A previous intraday preview is not a closed observation.
        return unit
    ref = old['days'][day]
    previous = _object(store, day, ref, store.day_catalogs(old)[day], deadline or float('inf'))
    if not previous['accepted_ready_available']:
        return unit
    if not unit['accepted_ready_available']:
        raise ReadyPublicationConflict('day_ready_disappeared')
    # An explicit cost/supplier backfill grants no authority over a report.
    # Only a matching, later observation of that source can revise old inputs.
    if archived and _CTR_SCOPES in previous:
        unit[_CTR_SCOPES] = dict(previous[_CTR_SCOPES])
    current, prior = unit['cells'], previous['cells']
    members, saved = set(unit['members']), set(previous['members'])
    rejected = {k: item['reason'] for k, item in issues.items()}
    earlier = previous.get('publication_reports', {})
    refreshed = set()
    sku = _sku_values({rid: current[rid][0] for rid in members})
    for key in _FIELDS:
        before, report = earlier.get(key), witnesses.get(key)
        if before and not report:
            rejected.setdefault(key, 'report_incomplete')
        elif report and before and stamp(report['observed_at']) < stamp(before['observed_at']):
            rejected[key] = 'report_older'
        elif report and before and report['version'] == before['version'] and report != before:
            rejected[key] = 'report_version_conflict'
        elif report and _conflicts(key, reports[key], sku):
            rejected[key] = 'operands_mismatch'
        elif report and before and report['content'] != before['content'] and (
                stamp(report['observed_at']) > stamp(before['observed_at'])):
            refreshed.add(key)
    # Visibility and retirement are owned by the catalog. A structural row
    # absent from a different edition is not a measurement of a missing value.
    common = members & saved
    if not archived:
        common -= incompatible_ctr(unit, previous, require_binding=True)
    for rid in common:
        sources = dependencies(rid)
        if not sources or not _number(prior[rid][0]):
            continue
        field = rid.partition('|')[2].removeprefix('total_')
        if current[rid][0] in (None, '') and (field == BUYOUT or field in _FIELDS.get(sources[0], ())):
            # A single rejected weight may drop every buyout cell. A partial
            # replacement is equally unsafe: keep the entire dated slice.
            rejected.setdefault(sources[0], 'buyout_weights_unproven' if field == BUYOUT else 'observation_missing')
    # One explicitly reviewed intraday -> closed partial observation. This is
    # never a complete witness and cannot replace an earlier complete report.
    proof = reports.get(_SCOPED_ADS)
    if (archived and proof and proof['archive_object'] == ref and proof['day'] == day
            and 'ads_compact' not in earlier and 'ads_compact' not in witnesses and 'ads_compact' not in rejected
            and proof['before'] == digest(canonical(ads_operands({k: v[0] for k, v in prior.items()})))
            and proof['after'] == digest(canonical(ads_operands({k: v[0] for k, v in current.items()})))):
        refreshed.add('ads_compact')
    first = witnesses.keys() - earlier.keys() - rejected.keys() if archived else set()
    changes, conflicts = _changed_operands(common, prior, current, refreshed - rejected.keys(), first)
    for key in conflicts:
        rejected[key] = 'historical_recalculation'
    for source in rejected:
        witnesses.pop(source, None)
        if source in earlier:
            witnesses[source] = earlier[source]
    if witnesses:
        unit['publication_reports'] = witnesses
    else:
        unit.pop('publication_reports', None)
    repriced = _same_priced_inputs(previous, unit, reports.get(_REPRICED))
    diagnostics = {}
    for rid in common:
        sources = dependencies(rid)
        if not sources:
            continue
        reason = next((rejected[k] for k in sources if k in rejected), None)
        if _field(rid) in _PROXY:
            if reason and not repriced:
                diagnostics[rid] = reason
            continue
        if not reason and _number(prior[rid][0]) and current[rid][0] in (None, ''):
            reason = 'observation_missing'
        if (not reason and archived and BUYOUT not in sources and prior[rid] != current[rid]
                and not _affected(rid, changes, previous, unit)):
            reason = 'historical_recalculation'
        if reason:
            diagnostics[rid] = reason
    # A change to another operand does not license the use of a rejected
    # input. Equal totals can conceal swapped weights and different profits.
    discarded = {}
    for rid in diagnostics:
        prefix, _, field = rid.partition('|')
        if prefix.startswith('SKU:') and field in _SOURCES and prior[rid][0] != current[rid][0]:
            discarded.setdefault(field, set()).add(prefix[4:])
    for rid in common - diagnostics.keys():
        if discarded and _affected(rid, discarded, previous, unit, rejecting=True):
            diagnostics[rid] = 'operands_mismatch'
            continue
        # Some editions carry only an aggregate operand for the projection.
        if _field(rid) not in _OPERANDS:
            continue
        prefix = rid.partition('|')[0] + '|'
        for key in _operands(rid):
            operand = prefix + (key if prefix.startswith('SKU:') else 'total_' + key)
            if operand in diagnostics and prior[operand][0] != current[operand][0]:
                diagnostics[rid] = diagnostics[operand]
                break
    if archived:
        for rid in _discount_losses(previous, unit, common, reports.get(BUYER, {})):
            diagnostics[rid] = 'observation_missing'
    if not diagnostics:
        return unit
    _restore(unit, previous, diagnostics)
    unit['publication_retention'] = dict(date=day, reasons=diagnostics)
    return unit
