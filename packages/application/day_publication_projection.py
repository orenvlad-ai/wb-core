"""Display an earlier dated calculation without qualifying the new attempt.

The raw operands, receipts and retry decisions keep their independent values.
Only the final CTR and buyer means can use these dated fallback records.
"""
from dataclasses import replace
from math import isclose

from packages.application.day_sources import BUYER, FUNNEL, IMPRESSIONS, _compare_pair, _ids, _intact, stamp
from packages.application.day_publication_retention import RETAINED, _number, _witness
from packages.application.sheet_vitrina_v1_authenticated_buyer import (
    AVG_EFFECTIVE_DISCOUNT_METRIC_KEY as MEAN, EFFECTIVE_DISCOUNT_METRIC_KEY as DISCOUNT)
from packages.application.web_vitrina_history_compiler import digest
from packages.business_time import business_date_iso

KEY = 'retained_calculations_by_date'
CTR = 'ctr'


def _scope(meta, day):
    catalog = meta.get('sku_catalog_scopes', {})
    dated = catalog.get('day_scopes', {}).get(day, {})
    if (catalog.get('error') or dated.get('business_date') != day or not dated.get('scope_version')
            or dated.get('unmapped_nm_ids') or dated.get('unknown_assortment_nm_ids')
            or dated.get('group_membership') != catalog.get('group_membership_by_date', {}).get(day)):
        return {}
    return dated


def _members(scope, *, buyer_ids=None):
    """An equal count or equal sums cannot establish the same group."""
    if not scope:
        return {}
    groups, items = scope.get('group_membership', {}), scope.get('item_ids', {})
    # A pending SKU may be mandatory for buyer prices before its first
    # funnel observation. Never intersect the two dated selections.
    selection = scope.get('applicable_nm_ids') if buyer_ids is None else buyer_ids
    candidates = scope.get('candidate_nm_ids', [])
    if not _ids(candidates) or not _ids(selection) or not set(selection) <= set(candidates):
        return {}
    selected = set(selection)
    result = {'TOTAL': []}
    for nm in sorted(candidates):
        group, item = groups.get(str(nm)), items.get(str(nm))
        state = scope.get('assortment_state', {}).get(str(nm))
        if not group or not item or (buyer_ids is not None and nm in selected and state not in ('included', 'pending')):
            return {}
        identity = [nm, item, group, nm in selected, state]
        result[f'SKU:{nm}'] = [identity]
        if nm in selected:
            result['TOTAL'].append(identity)
            result.setdefault('GROUP:' + group, []).append(identity)
    return result


def _catalog_key(day, members):
    """Bind the full dated catalog, including candidates outside the aggregate."""
    return digest([day, [v[0] for k, v in members.items() if k.startswith('SKU:')]])


def _row_key(day, prefix, participants, entry):
    identity = [day, prefix, participants]
    if 'omitted_nm_ids' in entry:
        identity.extend([entry.get('paired_nm_ids'), entry['omitted_nm_ids'],
                         entry.get('scope_version'), entry.get('rules_version')])
    return digest(identity)


def ctr_scopes(catalog, day):
    """Only the working selection contributes to a dated funnel aggregate.

    An empty entry is a verified empty selection. An absent entry is unknown.
    """
    if not isinstance(catalog, dict) or (
            catalog.get('mode_by_date', {}).get(day, catalog.get('mode')) != 'unified'
            and catalog.get('working_metrics_by_date', {}).get(day) is not True):
        return {}
    return ctr_day_scopes(_scope(dict(sku_catalog_scopes=catalog), day), day)


def ctr_day_scopes(scope, day):
    """The same per-row identities for the accepted ledger and the Ready reader."""
    from packages.application.day_sources import funnel_roster, seller_selection
    groups = scope.get('group_membership')
    if (not seller_selection(scope, day) or funnel_roster(scope, day) is None
            or not isinstance(groups, dict) or set(groups) != set(scope['assortment_state'])
            or not all(isinstance(g, str) and g for g in groups.values())
            or not isinstance(scope.get('item_ids'), dict)):
        return {}
    members = _members(scope)
    if not members:
        return {}
    prefixes = {'TOTAL', *('GROUP:' + g for g in groups.values())}
    return {prefix: _row_key(day, prefix, ids, {}) if (ids := members.get(prefix)) else None
            for prefix in prefixes}


def _values(previous, day):
    sheet = next(s for s in previous['sheets'] if s['sheet_name'] == 'DATA_VITRINA')
    column = sheet['header'].index(day)
    return {r[1]: r[column] for r in sheet['rows']}


def _failures(meta, day):
    # A retry can keep the old complete receipt next to a failed transport.
    return {s['source_key'] for s in meta.get('day_transport', {}).get(day, ())
            if s.get('column_date') == day and s.get('temporal_slot') == 'yesterday_closed'
            and s.get('kind') and s['kind'] != 'success' and s.get('source_key')}


def _same_total(day, field, amount, labels, values, presentation):
    rid = 'TOTAL|total_' + field
    info = presentation.get(rid, {}).get(day, {})
    evidence = info.get('metric_scope_evidence')
    if values.get(rid) != amount or info.get('source_as_of_date', day) != day:
        return False
    pair = info.get('funnel_pair', {})
    if not isinstance(pair, dict) or pair.get('display', pair.get('comparable', True)) is not True:
        return False
    if evidence is None:
        return True
    return (evidence.get('operand_date') == day and evidence.get('sku_metric_keys') == [field]
            and sorted(evidence.get('applicable_scope', [])) == sorted(labels))


def _sku_verdicts(context, values):
    from packages.application.metric_completeness import evaluate_day
    # Replay only the original CTR policy and its two inputs on the whole
    # snapshot. Inactivity alone cannot override the SKU's actual obligation.
    rules = context['rules']
    keys = {'open_card_count', 'view_count', CTR}
    policies = {k: p for k, p in rules['policies'].items()
                if p.get('levels', {}).get('SKU', {}).get('key') in keys}
    if len(policies) != len(keys):
        return {}
    focused = dict(context, rules=dict(rules, policies=policies))
    return evaluate_day(focused, values=values, today=context['day'])['cells']


def _previous_ctr_proof(context, catalog, raw, values):
    """Only the previous Ready's own day rules can excuse a missing pair."""
    from packages.application.metric_day_evidence import Evidence, _source_receipt
    rules = context.get('rules', {})
    policies = [p for p in rules.get('policies', {}).values()
                if p.get('levels', {}).get('SKU', {}).get('key') == CTR]
    if (not rules.get('version') or len(policies) != 1 or policies[0].get('role') != 'main'
            or policies[0].get('condition') != 'auto'
            or context.get('catalog_version') != catalog.get('catalog_version')):
        return None
    try:
        proof = Evidence(context)
        scope = proof.scope
        if (not proof.known or proof.catalog != set(scope['candidate_nm_ids'])
                or proof.groups != scope['group_membership']
                or any(proof.issue(k) or proof.sources[k] != _source_receipt(raw[k])
                       for k in (FUNNEL, IMPRESSIONS))):
            return None
        return proof, policies[0]['levels'], _sku_verdicts(context, values)
    except (KeyError, TypeError, ValueError, AttributeError):
        # Older snapshots without an evaluable day decision cannot grant an exception.
        return None


def _confirmed_subset(previous, prefix, paired, omitted, amount, reports):
    if not previous:
        return False
    proof, levels, cells = previous
    level, _, group = prefix.partition(':')
    spec = levels.get(level, {})
    if (spec.get('key') != CTR or spec.get('scope') != 'active' or spec.get('gap') != 'verified_ctr'
            or spec.get('inputs') != ['open_card_count', 'view_count'] or set(spec.get('sources', [])) != set(reports)
            or any(proof.activity.get(n) != 'inactive' or proof.members.get(str(n)) not in ('in', 'new')
                   or proof.scope.get('assortment_state', {}).get(str(n)) not in ('included', 'pending')
                   for n in omitted)):
        return False
    # Give the evaluator the complete group, not the subset we want to retain.
    candidates = sorted(n for n in proof.catalog if not group or proof.groups[str(n)] == group)
    for n in candidates:
        for field in ('open_card_count', 'view_count', CTR):
            cell = cells.get(f'SKU:{n}|{field}', {})
            if (cell.get('completeness_state') != 'complete'
                    or n in omitted and cell.get('required') is not False):
                return False
    decision = proof.calculation(spec, prefix + '|ctr', candidates)
    return (decision.get('complete') is True and decision.get('column_date') == proof.day
            and decision.get('source_versions') == {k: r['version'] for k, r in reports.items()}
            and decision.get('covered_nm_ids') == paired and decision.get('value') == amount)


def _ctr(day, previous):
    meta = previous.get('metadata', {})
    if (CTR in meta.get(KEY, {}).get(day, {})
            or not {FUNNEL, IMPRESSIONS}.isdisjoint(meta.get(RETAINED, {}).get(day, {}))
            or not {FUNNEL, IMPRESSIONS}.isdisjoint(_failures(meta, day))):
        # A second failure (including failure of the opposite source) must
        # not take an already split Ready column as a new pair.
        return meta.get(KEY, {}).get(day, {}).get(CTR, {})
    raw = meta.get('day_sources_v1', {}).get(day, {})
    reports = {k: _witness(day, k, raw.get(k, {})) for k in (FUNNEL, IMPRESSIONS)}
    if not all(reports.values()):
        return {}
    api, seller = raw[FUNNEL], raw[IMPRESSIONS]
    values = _values(previous, day)
    presentation = meta.get('server_cell_presentation', {})
    scope = _scope(meta, day)
    context = meta.get('metric_completeness_by_date', {}).get(day, {})
    if context and (context.get('day_scope', scope) != scope or context.get('day', day) != day
                    or context.get('scope_version') != scope.get('scope_version')):
        return {}
    members = _members(scope)
    if not members:
        return {}
    pairs = {}
    absent = set()
    api_values, bot_values = api.get('sku_values', {}), seller.get('sku_values', {})
    api_facts = context.get('sources', {}).get(FUNNEL, {}).get('facts', {})
    bot_facts = context.get('sources', {}).get(IMPRESSIONS, {}).get('facts', {})
    for nm in scope.get('candidate_nm_ids', []):
        rid = f'SKU:{nm}|open_card_count'
        opens = values.get(rid)
        view_rid = f'SKU:{nm}|view_count'
        views = values.get(view_rid)
        check = bot_values.get('open_card_count', {}).get(str(nm))
        pair = _compare_pair(api, seller, nm, opens, check, views)
        cell = presentation.get(rid, {}).get(day, {})
        if (rid in values and view_rid in values and opens in (None, '') and views in (None, '')
                and values.get(f'SKU:{nm}|ctr') in (None, '')
                and not any(str(nm) in columns.get(field, {}) for columns, field in (
                    (api_values, 'openCount'), (api_values, 'open_card_count'),
                    (bot_values, 'view_count'), (bot_values, 'open_card_count')))
                and cell.get('source_as_of_date', day) == day
                and presentation.get(view_rid, {}).get(day, {}).get('source_as_of_date', day) == day
                and seller.get('pairs', {}).get(str(nm)) == cell.get('funnel_pair')
                == _compare_pair(api, seller, nm, None, None, None)):
            absent.add(nm)
            continue
        # A comparable SKU with zero views can still participate in a
        # positive group denominator. Never divide its own row by zero.
        if (not pair['comparable'] or pair['reason'] not in ('', 'opens_without_impressions')
                or cell.get('source_as_of_date', day) != day
                or presentation.get(view_rid, {}).get(day, {}).get('source_as_of_date', day) != day
                or opens != api_values.get('open_card_count', {}).get(str(nm))
                or opens != api_values.get('openCount', {}).get(str(nm), opens)
                or views != bot_values.get('view_count', {}).get(str(nm))
                or api_facts.get(str(nm), {}).get('open_card_count', {}).get('value', opens) != opens
                or bot_facts.get(str(nm), {}).get('view_count', {}).get('value', views) != views
                or any(proof != pair for proof in (cell.get('funnel_pair'), seller.get('pairs', {}).get(str(nm)))
                       if proof is not None)):
            continue
        pairs[nm] = (opens, views)
        # The web table derives CTR even if Ready has no raw ratio row.
        # Mirror that display only after both dated operands have matched.
        ratio = f'SKU:{nm}|ctr'
        if values.get(ratio) in (None, '') and views:
            from packages.application.sheet_vitrina_v1_web_vitrina import _funnel_ctr_value
            values[ratio] = _funnel_ctr_value(numerator=opens, denominator=views)
    # A late order can make an unselected pending SKU mandatory. Check the
    # store and only the groups containing an unverified or unselected card.
    selected = set(scope['applicable_nm_ids'])
    candidates = set(scope['candidate_nm_ids'])
    excluded = {n for n in candidates if scope.get('assortment_state', {}).get(str(n)) == 'excluded'}
    # A contradictory "excluded" flag can never excuse a selected member.
    unchecked = (selected - pairs.keys()) | (selected & excluded) | (candidates - selected - excluded)
    affected = {'GROUP:' + scope['group_membership'][str(n)] for n in unchecked}
    previous_proof = None
    if affected:
        affected.add('TOTAL')
        previous_proof = _previous_ctr_proof(context, meta['sku_catalog_scopes'], raw, values)
        catalog_key = _catalog_key(day, members)
    rows = {}
    for prefix, ids in members.items():
        paired = [n for n, *_ in ids if n in pairs]
        omitted = [n for n, *_ in ids if n not in pairs]
        if not paired or not absent.issuperset(omitted):
            continue
        numerator = sum(pairs[n][0] for n in paired)
        denominator = sum(pairs[n][1] for n in paired)
        if not denominator:
            continue
        if prefix == 'TOTAL':
            labels = {f'SKU:{n}' for n, *_ in ids}
            if (not _same_total(day, 'open_card_count', numerator, labels, values, presentation)
                    or not _same_total(day, 'view_count', denominator, labels, values, presentation)):
                continue
        rid = prefix + '|ctr'
        value = numerator / denominator
        if values.get(rid) not in (None, '') and (
                not _number(values[rid]) or not isclose(values[rid], value, abs_tol=1e-6)):
            continue
        entry = dict(value=value if prefix.startswith('GROUP:') else round(value, 6),
                     opens=numerator, views=denominator)
        if omitted or prefix in affected:
            if not _confirmed_subset(previous_proof, prefix, paired, omitted, value, reports):
                continue
            entry.update(catalog=catalog_key, paired_nm_ids=paired, omitted_nm_ids=omitted,
                         rules_version=context['rules']['version'], scope_version=context['scope_version'])
        entry['scope'] = _row_key(day, prefix, ids, entry)
        rows[rid] = entry
    return dict(reports=reports, rows=rows)


def _buyer_attempt(meta, day):
    # The failed receipt may contain no profile. Bind its actual contents
    # as well as the dated decisions, so a later contradiction cannot reuse it.
    receipt = meta.get('day_sources_v1', {}).get(day, {}).get(BUYER, {})
    return digest([_scope(meta, day), receipt])


def _buyer(day, previous, meta, protected):
    """Only an accepted, published average and its exact accepted SKU proofs.
    A failed buyer retry normally contains no profile. A conflicting one vetoes reuse.
    """
    prior = previous.get('metadata', {})
    scope = _scope(meta, day)
    if not scope or scope != _scope(prior, day):
        return {}
    raw = meta.get('day_sources_v1', {}).get(day, {}).get(BUYER, {})
    if (raw.get('source_key', BUYER) != BUYER
            or raw.get('column_date', day) != day or raw.get('source_as_of_date') not in (None, day)):
        return {}
    before = prior.get('day_sources_v1', {}).get(day, {}).get(BUYER, {})
    saved = prior.get(KEY, {}).get(day, {}).get(MEAN, {})
    if saved and saved.get('attempt') != _buyer_attempt(prior, day):
        return {}
    version = saved.get('version') or before.get('version')
    selected = saved.get('members') or before.get('buyer_applicable_nm_ids')
    if (not version or not selected or raw.get('buyer_applicable_nm_ids', selected) != selected
            or raw.get('scope_version') and raw['scope_version'] != scope['scope_version']
            or raw.get('response_complete') and raw.get('version') != version
            or not saved and not (before.get('response_complete') and before.get('fresh')
                and _intact(before, BUYER, day) and before.get('scope_version') == scope['scope_version'])):
        return {}
    values = _values(previous, day)
    participants = _members(scope, buyer_ids=selected)
    catalog_key = _catalog_key(day, participants)
    binding = raw.get('projection_binding', {})
    def provenance(row):
        return meta.get('server_cell_presentation', {}).get(row, {}).get(day, {}).get('source_provenance') or {}

    def sample(item):
        return item.get('observation_reference'), stamp(item.get('measured_at'))

    rows = {}
    for rid, cell in protected.items():
        if not rid.endswith('|' + MEAN):
            continue
        prefix = rid.partition('|')[0]
        proof = cell.get('provenance') or {}
        value = cell['fields'][0]
        ids = [n for n, *_ in participants.get(prefix, [])]
        if (not ids or not _number(value) or cell['fields'][11:13] != ['complete', 0]
                or proof.get('business_date') != day or proof.get('source_key') != BUYER
                or proof.get('metric_key') != DISCOUNT or proof.get('source_version') != version
                or proof.get('scope_version') != scope['scope_version'] or not proof.get('frozen_input_digest')
                or proof.get('daily_covered_count') != len(ids) or proof.get('response_complete') is not True
                or sorted(proof.get('calculation_scope', [])) != sorted(f'SKU:{n}' for n in ids)):
            continue
        if rid in values and (not _number(values[rid]) or not isclose(values[rid], value, abs_tol=1e-9)):
            continue
        if not saved:
            calc = before.get('calculations', {}).get(rid, {})
            if (calc.get('covered_nm_ids') != ids or not _number(calc.get('value'))
                    or not isclose(calc['value'], value, abs_tol=1e-9)):
                continue
        observations = {sample(item) for item in proof.get('metric_observations', ())}
        if len(observations) != len(ids):
            continue
        samples = []
        for nm in ids:
            sku = f'SKU:{nm}|' + DISCOUNT
            operand = protected.get(sku, {})
            detail = operand.get('provenance') or {}
            old = values.get(sku)
            fact = raw.get('facts', {}).get(str(nm), {}).get(DISCOUNT, {})
            original = before.get('facts', {}).get(str(nm), {}).get(DISCOUNT, {})
            facts = detail.get('metric_observations', [])
            if len(facts) != 1 or sample(facts[0]) not in observations:
                break
            key = sample(facts[0])
            observations.remove(key)
            contexts = (proof, binding, fact, original, before.get('projection_binding', {}),
                        provenance(sku), provenance(rid))
            if (not _number(old) or not operand or operand['fields'][0] != old or operand['fields'][11:13] != ['complete', 0]
                    or detail.get('business_date') != day or detail.get('source_key') != BUYER
                    or detail.get('metric_key') != DISCOUNT
                    or detail.get('frozen_input_digest') != proof['frozen_input_digest']
                    or not all(key) or business_date_iso(key[1]) != day or not saved and not original
                    or any(f and (f.get('value') != old or
                           (f.get('observation_reference'), stamp(f.get('observed_at'))) != key)
                           for f in (original, fact))
                    or any(sample(item) != key for item in provenance(sku).get('metric_observations', ()))
                    or any(data.get('business_date', day) != day or data.get('source_key', BUYER) != BUYER
                           for data in contexts)
                    or any(not detail.get(k) or any(data.get(k) and data[k] != detail[k] for data in contexts)
                           for k in ('profile_reference', 'auth_run_reference', 'frozen_input_digest'))):
                break
            samples.append([nm, old, detail])
        entry = dict(scope=digest([day, prefix, participants[prefix]]), catalog=catalog_key, value=value, version=version,
                     observations=digest([samples, proof]))
        if len(samples) == len(ids) and (not saved or saved.get('rows', {}).get(rid) == entry):
            rows[rid] = entry
    return dict(rows=rows, members=selected, version=version) if rows else {}


def bind(plan, previous, day, protected, *, sealed_only):
    meta = plan.metadata or {}
    dated = meta.get(KEY, {})
    items = {} if sealed_only else dict(dated.get(day, {}))
    if sealed_only:
        issues = meta.get(RETAINED, {}).get(day, {})
        if (not {FUNNEL, IMPRESSIONS}.isdisjoint(issues.keys() | _failures(meta, day))
                and not any(rid.endswith('|ctr') for rid in protected)):
            items[CTR] = _ctr(day, previous)
    elif lost := sorted(rid for rid in protected if rid.endswith('|' + MEAN)):
        raw = meta.get('day_sources_v1', {}).get(day, {}).get(BUYER, {})
        if not raw.get('response_complete') or BUYER in _failures(meta, day):
            items[MEAN] = dict(_buyer(day, previous, meta, protected), lost=lost, attempt=_buyer_attempt(meta, day))
    if items == dated.get(day, {}):
        return plan
    result = dict(meta)
    markers = dict(result.pop(KEY, {}))
    markers.pop(day, None)
    if items:
        markers[day] = items
    if markers:
        result[KEY] = markers
    return replace(plan, metadata=result)


def apply_retained(rows, metadata):
    """After final day checks, before visibility filters. Never assert complete."""
    markers = (metadata or {}).get(KEY)
    if not markers:
        return rows
    result = list(rows)
    for day, saved in markers.items():
        dated = _scope(metadata, day)
        members = {CTR: _members(dated), MEAN: {}}
        if MEAN in saved and saved[MEAN].get('attempt') == _buyer_attempt(metadata, day):
            members[MEAN] = _members(dated, buyer_ids=saved[MEAN].get('members', []))
        catalogs = {metric: _catalog_key(day, members[metric]) for metric in members}
        for index, row in enumerate(result):
            if row.metric_key not in saved or day not in row.values_by_date:
                continue
            entry = saved[row.metric_key].get('rows', {}).get(row.row_id)
            if row.metric_key == MEAN and row.row_id not in saved[MEAN]['lost']:
                continue
            scope = members[row.metric_key].get(row.scope_key)
            exact = (entry and scope and entry['scope'] == _row_key(day, row.scope_key, scope, entry)
                     and (row.metric_key == CTR and 'omitted_nm_ids' not in entry
                          or entry.get('catalog') == catalogs[row.metric_key]))
            value = entry['value'] if exact else ''
            reason = ('Открытия и показы не подтверждены вместе.' if row.metric_key == CTR
                      else 'Нет нового подтверждения скидки покупателя.')
            if exact:
                reason += ' Сохранено прежнее значение за ' + day + '.'
            proof = dict(business_date=day, retained_calculation=row.metric_key,
                         previous=entry if exact else None)
            if exact and row.metric_key == CTR:
                proof['reports'] = saved[CTR]['reports']
            info = dict(state='unconfirmed' if exact else 'unavailable', tone='warning',
                        quality_state='stale' if exact else 'missing', source_as_of_date=day,
                        completeness_state='unknown_scope', missing_sku_count=None,
                        reason=reason, quality_reason=reason, source_provenance=proof)
            result[index] = replace(row, values_by_date={**row.values_by_date, day: value},
                                    presentation_by_date={**row.presentation_by_date, day: info})
    return result


def projected_warnings(unit):
    """Retain the projection's warning in both history protection passes."""
    day = unit['date']
    def marked(rid, fields, proof):
        key = rid.partition('|')[2]
        return (key in (CTR, MEAN) and proof and proof.get('retained_calculation') == key
                and proof.get('business_date') == day and fields[11] == 'unknown_scope')
    rows = {rid for rid, proof in unit.get('source_metric_provenance', {}).items()
            if rid in unit['cells'] and marked(rid, unit['cells'][rid], proof)}
    rows.update(rid for rid, cell in unit.get('verification_rows', {}).items()
                if marked(rid, cell['fields'], cell.get('provenance')))
    return rows
