"""Immutable projections registered by the first successful day comparison."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
import json

from packages.application.day_publication import TABLE, closing_cycle
from packages.application.day_publication_retention import ctr_aggregate
from packages.application.ready_publication import ReadyPublicationConflict, readonly
from packages.application.web_vitrina_history_compiler import digest


def sealed(conn, day):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
        return []
    return [json.loads(row[0]) for row in conn.execute(
        f'SELECT seal FROM {TABLE} WHERE day=? AND seal IS NOT NULL', (day,))]


def preserve_source(conn, day, key):
    """Do not refetch a delivered input to repair publication or another gap."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
        return False
    for raw, seal in conn.execute(f'SELECT body,seal FROM {TABLE} WHERE day=?', (day,)):
        if seal:
            if key in json.loads(seal)['sources']:
                return True
            continue
        accepted = json.loads(raw)['accepted']
        if key in accepted['coverage']:
            gap = accepted['gaps'].get(key)
            if gap and gap['state'] in {'exhausted', 'unrecoverable'}:
                return True
            # A dependent calculation can be waiting on a second source.
            # Coverage of this input is independent of that calculation.
            if not gap and key in accepted['sources']:
                return True
    return False


def raw_signature(plan, day, row_ids, *, cleared=()):
    """Keep raw operands and their presentation, not the whole two-date Ready.

    Some group/derived rows only exist after projection. They are additionally
    checked at History commit and never inferred from a raw store total.
    """
    rows = {}
    for sheet in plan['sheets']:
        if sheet['sheet_name'] != 'DATA_VITRINA':
            continue
        column = sheet['header'].index(day)
        for row in sheet['rows']:
            if row[1] in row_ids:
                if row[1] in rows:
                    raise ReadyPublicationConflict('day_duplicate_row')
                rows[row[1]] = '' if row[1] in cleared else row[column]
    metadata = plan['metadata']
    presentation = metadata.get('server_cell_presentation', {})
    return digest([rows, {rid: presentation[rid][day] for rid in row_ids
                          if rid not in cleared and day in presentation.get(rid, {})}])


def _protected(conn, day, *, losses_only=False, sealed_only=False, projected=(), ctr=None):
    """Closed rows and the last accepted rows lost by a partial observation."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
        return {}
    result = {}
    for raw, closed in conn.execute(f'SELECT body,seal IS NOT NULL FROM {TABLE} WHERE day=?', (day,)):
        body = json.loads(raw)
        if closed:
            if not losses_only:
                result.update(body['accepted']['cells'])
        elif not sealed_only:
            for rid, item in body['retained'].items():
                if rid in body['accepted']['cells'] or rid in projected:
                    continue
                if ctr is not None and ctr_aggregate(rid):
                    ctr[rid] = item.get('ctr_scope'), body
                result[rid] = item['cell']
    return result


def _ready_cleared(day, previous, meta, ctr):
    """The build and CAS allow exactly the same blanks, never an arbitrary replacement.

    The retained cell and the preceding raw Ready are independent donors.
    Both must belong to the selection accepted for this retry.
    """
    from packages.application.day_publication_projection import ctr_day_scopes, ctr_scopes
    cleared = set()
    if not ctr or not (owner := closing_cycle(day)):
        return cleared
    # The journal, not the candidate's mutable metadata, determines which
    # rows must be blank. Only the active unsealed main observation qualifies.
    main = next((body for _, body in ctr.values() if body.get('part') == 'main'
                 and body.get('operation_id') == owner), None)
    before = ctr_scopes(previous.get('metadata', {}).get('sku_catalog_scopes'), day)
    if not main:
        # Preparation can lose its catalog binding after collecting the plan.
        # A conflicting candidate can veto a carry-forward, never authorize a
        # deletion. Unknown or unchanged selections keep ordinary protection.
        proposed = ctr_scopes(meta.get('sku_catalog_scopes'), day)
        unbound = set()
        for rid, (origin, body) in ctr.items():
            prefix = rid.partition('|')[0]
            if body.get('part') != 'main' or prefix not in proposed:
                continue
            if prefix not in before and not origin:
                unbound.add(rid)
            elif proposed[prefix] != before.get(prefix, origin):
                raise ReadyPublicationConflict('day_ctr_binding_changed')
        if unbound and previous:
            # A legacy receipt cannot bind the old operands to a known new
            # selection. Only an actual numeric carry-forward is at risk.
            from packages.application.day_publication_projection import _values
            from packages.application.day_publication_retention import _number
            raw = _values(previous, day)
            if any(_number(raw.get(rid)) for rid in unbound):
                raise ReadyPublicationConflict('day_ctr_binding_changed')
        return cleared
    accepted = main['accepted']
    scope = accepted['catalog'].get('day_scope', {})
    current = ctr_day_scopes(scope, day)
    for rid, (origin, body) in ctr.items():
        prefix = rid.partition('|')[0]
        if body is not main or prefix not in current:
            continue
        if not current[prefix] or current[prefix] != before.get(prefix) or origin and current[prefix] != origin:
            cleared.add(rid)
    if cleared:
        publication = meta.get('day_publication', {})
        catalog = meta.get('sku_catalog_scopes', {})
        if (publication.get('day') != day or publication.get('parts', {}).get('main') != accepted['revision']
                or catalog.get('day_scopes', {}).get(day) != scope or ctr_scopes(catalog, day) != current):
            raise ReadyPublicationConflict('day_ctr_binding_changed')
    return cleared


def _position_projection(presentation, previous, day, affected):
    """Bind and remove the extra projection identically at build and CAS.
    The underlying mean and every sealed field keep their raw signatures.
    """
    from packages.application.web_vitrina_weighted_position import ANCHOR, RETAINED_POSITION, frozen_positions
    if affected:
        frozen = frozen_positions(day, previous)
        presentation.setdefault(ANCHOR, {}).setdefault(day, {})[RETAINED_POSITION] = frozen
    elif day in presentation.get(ANCHOR, {}):
        presentation[ANCHOR][day].pop(RETAINED_POSITION, None)


def preserve_ready(conn, expected, plan, *, sealed_only=False):
    """Carry forward only protected fields of the exact previous dated Ready."""
    from packages.application.day_publication_retention import FUNNEL, SEARCH, RETAINED, dependencies, ready_losses, unproven
    from packages.application.web_vitrina_weighted_position import ANCHOR, RETAINED_POSITION
    day = expected.as_of_date
    ctr = {}
    protected = _protected(conn, day, sealed_only=sealed_only, ctr=ctr)
    rows = set(protected)
    if not rows and not sealed_only:
        return plan
    previous = json.loads(expected.plan_json) if expected.plan_json else {}
    suppressed = _ready_cleared(day, previous, plan.metadata or {}, ctr)
    closed = ANCHOR in rows and (sealed_only or ANCHOR in _protected(conn, day, sealed_only=True))
    anchor = (plan.metadata or {}).get('server_cell_presentation', {}).get(ANCHOR, {}).get(day, {})
    fallback = set(suppressed)
    if sealed_only and day in plan.date_columns:
        from packages.application.day_publication_projection import ctr_scopes
        excluded = set()
        if previous and closing_cycle(day):
            before = ctr_scopes(previous.get('metadata', {}).get('sku_catalog_scopes'), day)
            current = ctr_scopes((plan.metadata or {}).get('sku_catalog_scopes'), day)
            changed = {p for p, scope in current.items() if not scope or before.get(p) != scope}
            excluded = {r[1] for s in plan.sheets if s.sheet_name == 'DATA_VITRINA' for r in s.rows
                        if ctr_aggregate(r[1]) and r[1].partition('|')[0] in changed}
        issues = ready_losses(plan, previous, day, excluded=excluded)
        if issues or day in (plan.metadata or {}).get(RETAINED, {}):
            # A partial source refresh inherits yesterday's metadata, including
            # a failed attempt. Rebuild only this date from the actual receipts.
            meta = dict(plan.metadata)
            markers = dict(meta.pop(RETAINED, {}))
            markers.pop(day, None)
            if issues:
                markers[day] = issues
            if markers:
                meta[RETAINED] = markers
            plan = replace(plan, metadata=meta)
        if issues:
            fallback = {r[1] for s in plan.sheets if s.sheet_name == 'DATA_VITRINA'
                        for r in s.rows if unproven(r[1], issues)}
            suppressed = {rid for rid in fallback - rows if rid in excluded or not any(
                issues.get(k, {}).get('report') for k in dependencies(rid))}
            rows.update(fallback)
    if day in plan.date_columns:
        from packages.application.day_publication_projection import MEAN, bind
        if not sealed_only and any(rid.endswith('|' + MEAN) for rid in protected):
            protected = _protected(conn, day, losses_only=True)
        plan = bind(plan, previous, day, protected, sealed_only=sealed_only)
    affected = (not {FUNNEL, SEARCH}.isdisjoint((plan.metadata or {}).get(RETAINED, {}).get(day, {}))
                and any(r[1] == ANCHOR for sheet in plan.sheets if sheet.sheet_name == 'DATA_VITRINA'
                        for r in sheet.rows))
    if not rows and RETAINED_POSITION not in anchor and not affected:
        return plan
    values = {}
    if previous:
        source = next(s for s in previous['sheets'] if s['sheet_name'] == 'DATA_VITRINA')
        index = source['header'].index(day)
        values = {r[1]: r[index] for r in source['rows'] if r[1] in rows and r[1] not in suppressed}
    sheets = []
    for sheet in plan.sheets:
        if sheet.sheet_name == 'DATA_VITRINA':
            column = sheet.header.index(day)
            copied = []
            for row in sheet.rows:
                if row[1] in values or row[1] in fallback:
                    row = list(row)
                    row[column] = values.get(row[1], '')
                copied.append(row)
            sheet = replace(sheet, rows=copied)
        sheets.append(sheet)
    metadata = dict(plan.metadata)
    prior = previous.get('metadata', {}).get('server_cell_presentation', {})
    if prior or metadata.get('server_cell_presentation') or affected:
        presentation = deepcopy(metadata.get('server_cell_presentation', {}))
        for rid in rows:
            if rid not in suppressed and day in prior.get(rid, {}):
                presentation.setdefault(rid, {})[day] = dict(prior[rid][day])
            elif rid in presentation:
                presentation[rid].pop(day, None)
        if not closed:
            _position_projection(presentation, previous, day, affected)
        metadata['server_cell_presentation'] = presentation
    return replace(plan, sheets=sheets, metadata=metadata)


def preserve_history(runtime, unit, *, store=None, old=None, business_day=None, deadline=None):
    """Protect also computed rows which are not raw Ready operands."""
    from packages.application.day_publication_projection import projected_warnings
    from packages.application.day_publication_retention import _CTR_SCOPES, incompatible_ctr
    ctr = {}
    with readonly(runtime.db_path) as conn:
        rows = _protected(conn, unit['date'], projected=projected_warnings(unit), ctr=ctr)
    if ctr:
        day = unit['date']
        closing = business_day and day == (date.fromisoformat(business_day) - timedelta(days=1)).isoformat()
        previous = None
        if not closing:
            # Archive and preview retain the original dated-object protection.
            prior_day = (old or {}).get('rolling14', {}).get('business_date') or business_day
            if old and day in old['days'] and prior_day and day < prior_day:
                from packages.application.owned_history_native_ack import _object
                previous = _object(store, day, old['days'][day], store.day_catalogs(old)[day], deadline or float('inf'))
        scopes = unit.get(_CTR_SCOPES, {})
        skipped = incompatible_ctr(unit, previous)
        for rid, (origin, _) in ctr.items():
            # An archived prefix keeps its published roster on rollover.
            # Unmarked legacy archives still use the original checks above.
            prefix = rid.partition('|')[0]
            if rid in skipped or (closing or prefix in scopes) and (not origin or origin != scopes.get(prefix)):
                rows.pop(rid)
    if not rows or not unit['accepted_ready_available']:
        return unit
    from packages.application.fulfillment_capital import KEYS
    from packages.application.fulfillment_history import protect_past, verify
    def capital(rid):
        key = rid.partition('|')[2]
        return key in KEYS or key.startswith(('own_capital_', 'total_own_capital_', 'avg_own_capital_'))
    if any(capital(rid) for rid in rows):
        if not old or unit['date'] not in old['days'] or unit['date'] >= business_day:
            raise ReadyPublicationConflict('day_capital_target_unproven')
        # The new basis has no authority over an accepted date. Use 0296's
        # retained-object path for its entire slice, including membership,
        # unit prices, partial values, derived totals and the dated seal.
        unit = protect_past(store, old, dict(unit, cells=dict(unit['cells']),
            fulfillment={'state': 'missing', 'reason': 'day_publication_preserved'}),
            business_day=business_day, deadline=deadline)
        verify(unit)
        rows = {rid: cell for rid, cell in rows.items() if not capital(rid)}
    provenance = dict(unit.get('source_metric_provenance', {}))
    cells = dict(unit['cells'])
    for rid in set(unit['members']) & rows.keys():
        cells[rid] = rows[rid]['fields']
        if rows[rid]['provenance'] is None:
            provenance.pop(rid, None)
        else:
            provenance[rid] = rows[rid]['provenance']
    result = dict(unit, cells=cells)
    hidden = dict(unit.get('verification_rows', {}))
    if old and unit['date'] in old['days'] and set(rows).difference(unit['members']):
        from packages.application.owned_history_native_ack import _object
        d = unit['date']
        previous = _object(store, d, old['days'][d], store.day_catalogs(old)[d], deadline)
        for rid in set(rows).difference(unit['members']):
            if rid in hidden or rid in previous.get('verification_rows', {}):
                hidden[rid] = rows[rid]
    if hidden:
        result['verification_rows'] = hidden
    if provenance or 'source_metric_provenance' in unit:
        result['source_metric_provenance'] = provenance
    return result


def check_ready(conn, day, encoded, previous=None):
    protections = sealed(conn, day)
    ctr = {}
    losses = set(_protected(conn, day, losses_only=True, ctr=ctr))
    if not protections and not (losses and previous is not None):
        return
    if encoded is None:
        raise ReadyPublicationConflict('day_closed')
    plan = json.loads(encoded)
    if losses and previous is not None:
        from packages.application.day_publication_retention import RETAINED, FUNNEL, SEARCH
        from packages.application.web_vitrina_weighted_position import ANCHOR
        before = json.loads(previous)
        meta = plan['metadata']
        cleared = _ready_cleared(day, before, meta, ctr)
        if ANCHOR in losses:
            issues = meta.get(RETAINED, {}).get(day, {})
            cells = before['metadata'].setdefault('server_cell_presentation', {})
            _position_projection(cells, before, day, not {FUNNEL, SEARCH}.isdisjoint(issues))
        protections.append(dict(rows=losses, raw=raw_signature(before, day, losses, cleared=cleared)))
    for seal in protections:
        if raw_signature(plan, day, set(seal['rows'])) != seal['raw']:
            raise ReadyPublicationConflict('day_closed:' + day)


def check_history(runtime, store, edition, current_id, deadline):
    """Under the existing writer lock, also covers reused pending objects."""
    from packages.application.day_publication_readback import history_projection
    from packages.application.owned_history_native_ack import _object
    from packages.application.owned_history_worker_capability import HistoryDelegationError
    before = store.edition(current_id) if current_id else {}
    changed = [day for day, ref in edition['days'].items() if before.get('days', {}).get(day) != ref]
    with readonly(runtime.db_path) as conn:
        protected = {day: seals for day in changed if (seals := sealed(conn, day))}
    if not protected:
        return
    catalog = store.read_catalog(edition['catalog'])
    for day, seals in protected.items():
        unit = _object(store, day, edition['days'][day], store.day_catalogs(edition)[day], deadline)
        cells = history_projection(catalog, unit)
        for seal in seals:
            if (not unit['accepted_ready_available'] or not set(seal['rows']) <= cells.keys()
                    or digest({rid: cells.get(rid) for rid in seal['rows']}) != seal['content']):
                raise HistoryDelegationError('history_dated_object_corrupt')
