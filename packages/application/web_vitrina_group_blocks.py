"""Group the final dated SKU operands with the native TOTAL semantics.

No provider calls, no proportionate allocation of account-only values. The
caller pins the native read context; membership is today's reporting registry.
"""
from dataclasses import replace
from packages.application import vitrina_daily_sales as daily_sales
from datetime import date
from types import SimpleNamespace
import math
import json
import zlib

from packages.application import promo_observations as promo
from packages.application.sheet_vitrina_v1_live_plan import _MetricEvaluator, TemporalLiveSources
from packages.application.sheet_vitrina_v1_buyout_percent import (
    BUYOUT_PERCENT_METRIC_KEY, aggregate_buyout_percent, load_buyout_percent_snapshot_metrics,
    buyout_snapshot_is_mature,
)
from packages.application import sheet_vitrina_v1_cycle_spp as spp
from packages.application.sheet_vitrina_v1_authenticated_buyer import (
    AVG_EFFECTIVE_DISCOUNT_METRIC_KEY, EFFECTIVE_DISCOUNT_METRIC_KEY, discount_windows,
)
from packages.application.sheet_vitrina_v1_card_rating import TOTAL_METRIC_KEY as RATING_TOTAL, SKU_METRIC_KEY as RATING_SKU
from packages.application.own_product_capital import OWN_PRODUCT_CAPITAL_STAGES, own_stage_metric_key
from packages.application.web_vitrina_window_read_context import borrowed_operational_connection

UNALLOCATED_METRICS = frozenset({'fin_storage_fee_total'})
PROXY_TOTALS = {
    'total_proxy_profit_3_rub': (3, 'profit'),
    'proxy_margin_3_pct_total': (3, 'margin'),
    'total_proxy_profit_4_rub': (4, 'profit'),
    'proxy_margin_4_pct_total': (4, 'margin'),
    'proxy_margin_per_unit_rub_total': (4, 'per_unit'),
}
CTR_LABEL = 'Открытия / показы выдачи, %'
CTR_REASON = ('Отношение открытий карточки к показам в выдаче по одному составу SKU. '
              'Открытия по прямым ссылкам и артикулам не входят в показы выдачи, '
              'поэтому значение может превышать 100%.')


def accepted_source_statuses(snapshot, *, column_date, requested_date=None):
    """Carry the accepted STATUS slot onto the requested dated evaluator slot."""
    slot_keys = {slot.slot_key for slot in snapshot.temporal_slots
                 if slot.column_date == column_date}
    result = []
    for sheet in snapshot.sheets:
        if sheet.sheet_name != 'STATUS':
            continue
        for row in sheet.rows:
            values = dict(zip(sheet.header, row))
            source, separator, slot = str(values.get('source_key') or '').partition('[')
            if not separator or slot.removesuffix(']') not in slot_keys:
                continue
            result.append({'source_key': source, 'kind': str(values.get('kind') or ''),
                           'temporal_slot': requested_date or column_date})
    return result


def numeric(value):
    if isinstance(value, bool) or value in ('', None):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def accepted_number(row, day):
    if row is None or row.presentation_by_date.get(day, {}).get('state') == 'unavailable':
        return None
    return numeric(row.values_by_date.get(day))


def accepted_order_price_lookup(rows, members, day):
    accepted = {(row.nm_id, row.metric_key): row for row in rows}
    result = {}
    for item in members:
        pair_rows = {key: accepted.get((item.nm_id, key)) for key in ('orderSum', 'orderCount')}
        # Check absence before numeric normalization: invalid or unavailable
        # present values must remain a blocking pair in the native formula.
        if any(row is not None and row.values_by_date.get(day) not in (None, '')
               for row in pair_rows.values()):
            result[item.nm_id] = {key: accepted_number(row, day) for key, row in pair_rows.items()}
    return result


def input_incomplete(presentation):
    return (presentation.get('state') == 'unavailable'
            or presentation.get('quality_state') in {'missing', 'partial', 'stale', 'historical_repair_required'}
            or presentation.get('completeness_state') in {'partial', 'unknown_scope'}
            or (presentation.get('missing_sku_count') is None and 'missing_sku_count' in presentation)
            or bool(presentation.get('missing_sku_count')))


def accepted_cost_basis(runtime, metadata, dates):
    """Read only exact READY-bound immutable presentation blobs, never latest."""
    from packages.application.fbs_accounting_runtime import path, SOURCE
    from packages.application.fbs_snapshot_cost import fingerprint
    from packages.application.web_vitrina_window_read_context import active_window_read_context
    context = active_window_read_context()
    if context is None:
        raise ValueError('group_cost_basis_requires_pinned_context')
    bindings = metadata.get('fbs_accounting_bindings', {})
    needed = [day for day in dates if day in bindings]
    if not needed:
        return {}
    conn = context.borrow_book(path(runtime.runtime_dir))
    if conn is None:
        raise ValueError('group_cost_basis_bound_book_missing')
    result = {}
    for day in needed:
        binding = bindings[day]
        target = metadata.get('fbs_accounting_targets', {}).get(day, metadata.get('ready_publication_target'))
        if (not target or binding.get('ready_target') != target or binding.get('date') != day
                or binding.get('source') != SOURCE):
            raise ValueError('group_cost_basis_ready_binding_mismatch')
        row = conn.execute('SELECT payload FROM accounting_revisions WHERE version=?',
                           (binding['book_version'],)).fetchone()
        if row is None:
            raise ValueError('group_cost_basis_bound_revision_missing')
        index = json.loads(row[0])
        blob_digest = index.get('presentations', {}).get(day)
        blob = conn.execute('SELECT payload FROM accounting_blobs WHERE digest=?', (blob_digest,)).fetchone()
        if blob is None:
            raise ValueError('group_cost_basis_bound_presentation_missing')
        payload = json.loads(zlib.decompress(blob[0]))
        if (fingerprint(payload) != blob_digest or payload.get('date') != day
                or payload.get('version_id') != binding.get('presentation_version')
                or payload.get('quality') != binding.get('quality')
                or index.get('effective_date') != binding.get('effective_date')):
            raise ValueError('group_cost_basis_bound_presentation_mismatch')
        # Native shared-cost books name the admitted capital `capital_rub`.
        # The evaluator/repair internal basis uses `capital`; normalize once,
        # without substituting displayed WB/FF overlays or inferred weights.
        result[day] = {int(nm): {**value.get('shared_cost', {}),
            'capital': value.get('shared_cost', {}).get('capital_rub'),
            'presentation_version': payload['version_id'], 'presentation_digest': blob_digest,
            'book_version': binding['book_version']} for nm, value in payload.get('rows', {}).items()}
    return result


class AcceptedGroupEvaluator(_MetricEvaluator):
    """Resolve existing SKU observations, never recalculate an unobserved SKU."""
    def __init__(self, *, rows, cost_basis=None, **kwargs):
        self.cost_basis = cost_basis or {}
        super().__init__(**kwargs)
        self.accepted = {(r.nm_id, r.metric_key): r for r in rows if r.scope_kind == 'SKU'}
        self.operand_proofs = {}
        self.visited_operands = set()
        self.aggregation_evidence = {}

    def resolve_sku(self, key, nm_id, slot):
        if (key != 'ads_sum' and key in self.ads_dependent_metrics
                and self._partial_ads_slot(slot)
                and self.resolve_sku('ads_sum', nm_id, slot) is None):
            return None
        row = self.accepted.get((nm_id, key))
        if row is not None:
            self.visited_operands.add((nm_id, key))
            return accepted_number(row, slot)
        metric = self.metrics_by_key.get(key)
        # TOTAL ratio/formula dependencies refer to TOTAL aliases. Resolve their
        # underlying SKU operand, not a sum of already calculated percentages.
        if metric and metric.calc_type == 'metric' and metric.calc_ref != key:
            return self.resolve_sku(metric.calc_ref, nm_id, slot)
        self.visited_operands.add((nm_id, key))
        return None

    def resolve_total(self, key, slot):
        cached = self.operand_proofs.get((slot, key))
        if (slot, key) in self.total_cache:
            self.visited_operands.update(cached or ())
            return self.total_cache[(slot, key)]
        before = self.visited_operands
        self.visited_operands = set()
        try:
            if key == 'weighted_price_seller_discounted':
                for item in self.enabled_config:
                    for operand in ('orderSum', 'orderCount'):
                        self.resolve_sku(operand, item.nm_id, slot)
            if key in PROXY_TOTALS:
                version, output = PROXY_TOTALS[key]
                result = self._accepted_proxy(version, slot)[output]
            elif key == 'total_our_wb_unit_cost_rub':
                result = self._accepted_cost(slot)
            elif key == 'total_our_wb_cost_confirmed_share_pct':
                result = self._accepted_cost(slot, confirmed_share=True)
            elif key == 'ctr':
                result = self._accepted_ctr(slot)
            else:
                definition = self.metrics_by_key.get(key)
                # A direct SKU scalar has no implicit TOTAL sum semantics.
                # In particular, source percentages must never be added.
                if (definition and definition.scope == 'SKU' and definition.calc_type == 'metric'
                        and definition.calc_ref == key
                        and (definition.format in {'percent', 'rating', 'rub_per_unit'}
                             or 'unit_cost' in key or 'price' in key)):
                    result = None
                else:
                    result = super().resolve_total(key, slot)
            self.total_cache[(slot, key)] = result
            visited = set(self.visited_operands)
            self.operand_proofs[(slot, key)] = visited
        finally:
            before.update(self.visited_operands)
            self.visited_operands = before
        return result

    def _accepted_proxy(self, version, slot):
        # The final SKU profit is already calculated by the dated native/managed
        # projection. Requiring a fresh private WAC here changes its cohort.
        parameters = self._proxy_parameters(slot) if version == 3 else self._proxy_v4_parameters(slot)
        rate = numeric(getattr(parameters, 'buyout_rate', None))
        eligible, missing = [], []
        for item in self.enabled_config:
            nm = item.nm_id
            profit = self.resolve_sku(f'proxy_profit_{version}_rub', nm, slot)
            revenue = self.resolve_sku('orderSum', nm, slot)
            quantity = self.resolve_sku('orderCount', nm, slot)
            ads = self.resolve_sku('ads_sum', nm, slot)
            if (profit is None or revenue is None or quantity is None or ads is None
                    or min(revenue, quantity, ads) < 0 or (quantity == 0 and revenue != 0)):
                missing.append(nm)
                continue
            eligible.append((nm, profit, revenue, quantity))
        self.aggregation_evidence[(slot, version)] = {
            'eligible_nm_ids': [x[0] for x in eligible], 'missing_nm_ids': missing,
            'parameter_version': getattr(parameters, 'version_id', None), 'buyout_rate': rate}
        profit = sum(x[1] for x in eligible) if eligible else None
        revenue = sum(x[2] for x in eligible) * rate if rate is not None and rate > 0 else None
        quantity = sum(x[3] for x in eligible) * rate if rate is not None and rate > 0 else None
        return {'profit': profit, 'margin': profit / revenue if profit is not None and revenue else None,
                'per_unit': profit / quantity if profit is not None and quantity else None}

    def _accepted_cost(self, slot, *, confirmed_share=False):
        # The accounting presentation retains the actual WB/FF_FBS/FF_FBO
        # basis of this accepted WAC. Public stage cells may be a later overlay.
        capital = quantity = confirmed = 0.0
        included, missing = [], []
        for item in self.enabled_config:
            nm = item.nm_id
            cost = self.resolve_sku('our_wb_unit_cost_rub', nm, slot)
            basis = self.cost_basis.get(slot, {}).get(nm, {})
            q, c = numeric(basis.get('quantity')), numeric(basis.get('capital'))
            row = self.accepted.get((nm, 'our_wb_unit_cost_rub'))
            cell_version = row.presentation_by_date.get(slot, {}).get('source_version_id') if row else None
            if (q is None or c is None or q < 0 or c < 0 or (q == 0 and c != 0)
                    or not basis.get('source_digest') or not basis.get('presentation_digest')
                    or (cell_version is not None and cell_version != basis.get('presentation_version'))):
                missing.append(nm)
                continue
            if q == 0:
                continue
            if cost is None or not math.isclose(cost, c / q, rel_tol=1e-9, abs_tol=1e-9):
                missing.append(nm)
                continue
            share = self.resolve_sku('our_wb_cost_confirmed_share_pct', nm, slot) if confirmed_share else None
            if confirmed_share and (share is None or not 0 <= share <= 1):
                missing.append(nm)
                continue
            if confirmed_share:
                confirmed += q * share
            included.append(nm)
            quantity += q
            capital += c
        self.aggregation_evidence[(slot, 'confirmed_cost' if confirmed_share else 'cost')] = {
            'eligible_nm_ids': included, 'missing_nm_ids': missing,
            'basis': 'accepted_bound_shared_cost_capital_over_quantity',
            'input_digests': sorted({self.cost_basis[slot][nm]['presentation_digest'] for nm in included})}
        return (confirmed if confirmed_share else capital) / quantity if quantity > 0 else None

    def _accepted_ctr(self, slot):
        pairs, missing = [], []
        incompatible = False
        for item in self.enabled_config:
            opens = self.resolve_sku('open_card_count', item.nm_id, slot)
            views = self.resolve_sku('view_count', item.nm_id, slot)
            if opens is None and views is None:
                missing.append(item.nm_id)
                continue
            # Each component sum includes every available value. Dropping a
            # one-sided observation here would silently change one of them.
            inputs = [self.accepted.get((item.nm_id, key)) for key in ('open_card_count', 'view_count')]
            details = [r.presentation_by_date.get(slot, {}) if r else {} for r in inputs]
            proof = details[0].get('funnel_pair')
            if (opens is None or views is None or opens < 0 or views < 0
                    or any(p.get('source_as_of_date', slot) != slot for p in details)
                    or proof is not None and (
                        not isinstance(proof, dict) or proof.get('display', proof.get('comparable')) is not True
                        or proof.get('api_opens', opens) != opens or proof.get('bot_opens', opens) != opens
                        or proof.get('views', views) != views)):
                missing.append(item.nm_id)
                incompatible = True
                continue
            pairs.append((item.nm_id, opens, views))
        denominator = sum(x[2] for x in pairs)
        self.aggregation_evidence[(slot, 'ctr')] = {
            'eligible_nm_ids': [x[0] for x in pairs], 'missing_nm_ids': missing,
            'zero_denominator': not incompatible and bool(pairs) and denominator == 0}
        return sum(x[1] for x in pairs) / denominator if not incompatible and denominator > 0 else None

    def _complete_share_inputs(self, stages, slot, field):
        lookup = self._slot_lookups(slot).own_product_capital_lookup
        for item in self.enabled_config:
            for stage in stages:
                self.resolve_sku(own_stage_metric_key(stage, 'qty'), item.nm_id, slot)
                self.resolve_sku(own_stage_metric_key(stage, 'confirmed_share_pct' if field == 'confirmed_qty' else 'cost_coverage_pct'), item.nm_id, slot)
        return all(numeric(lookup.get(item.nm_id, {}).get(own_stage_metric_key(stage, "qty"))) is not None
                   and (numeric(lookup[item.nm_id][own_stage_metric_key(stage, "qty")]) <= 0
                        or numeric(lookup[item.nm_id].get(own_stage_metric_key(stage, field))) is not None)
                   for item in self.enabled_config for stage in stages)

    def _aggregate_own_stage_confirmed_share(self, stage, slot):
        return super()._aggregate_own_stage_confirmed_share(stage, slot) if self._complete_share_inputs([stage], slot, "confirmed_qty") else None

    def _aggregate_own_stage_cost_coverage(self, stage, slot):
        return super()._aggregate_own_stage_cost_coverage(stage, slot) if self._complete_share_inputs([stage], slot, "cost_covered_qty") else None

    def _aggregate_own_product_capital_confirmed_share(self, slot):
        return super()._aggregate_own_product_capital_confirmed_share(slot) if self._complete_share_inputs(OWN_PRODUCT_CAPITAL_STAGES, slot, "confirmed_qty") else None


def _confirmed_funnel_inputs(row, day, info, by_id, context, catalog):
    from packages.application.day_sources import funnel_roster, matches_funnel_scope
    from packages.application.metric_day_evidence import ORDERS, SELLER, ids
    scope = context.get("day_scope") or {}
    dated = catalog.get("day_scopes", {}).get(day) or {}
    version = catalog.get("catalog_versions_by_date", {}).get(day, catalog.get("catalog_version"))
    roster = ids(scope.get("applicable_nm_ids"))
    group = row.scope_kind == "GROUP"
    members = {n for n in context["fact_nm_ids"] if context["groups"].get(str(n)) == row.group} if group else None
    if (not roster or funnel_roster(dated, day, members=members) != roster or version != context.get("catalog_version")
            or dated.get("scope_version") != context.get("scope_version")
            or dated.get("group_membership") != context.get("groups")):
        return False
    if group:
        roster &= members
    labels = {f"SKU:{n}" for n in roster}
    if group and labels != set(info.get("calculation_scope", [])):
        return False
    # Equal ratios can conceal different sums. Equal sums can in turn
    # conceal a different set of measured SKU, especially optional ones.
    included = None
    for key, source in (("open_card_count", ORDERS), ("view_count", SELLER)):
        if row.metric_key not in ("ctr", "total_" + key):
            continue
        total = by_id.get(f"{row.scope_key}|total_{key}")
        cell = total.presentation_by_date.get(day, {}) if total else {}
        if cell.get("completeness_state") != "complete" or cell.get("source_as_of_date", day) != day:
            return False
        if not matches_funnel_scope(cell, day, key, labels):
            return False
        facts = context["sources"][source]["facts"]
        confirmed = {n: fact["value"] for n in roster
                     if isinstance(fact := facts.get(str(n), {}).get(key), dict) and fact.get("value") is not None}
        displayed = {}
        for n in roster:
            sku = by_id.get(f"SKU:{n}|{key}")
            value = accepted_number(sku, day)
            if value is None:
                continue
            detail = sku.presentation_by_date.get(day, {})
            if detail.get("source_as_of_date", day) != day or value < 0:
                return False
            if row.metric_key == "ctr" and key == "open_card_count" and "funnel_pair" in detail:
                pair = detail["funnel_pair"]
                if (not isinstance(pair, dict) or pair.get("comparable", pair.get("display")) is not True
                        or pair.get("display", True) is not True
                        or pair.get("api_opens", value) != value or pair.get("bot_opens", value) != value
                        or "views" in pair and pair["views"] != accepted_number(by_id.get(f"SKU:{n}|view_count"), day)):
                    return False
            displayed[n] = value
        if not displayed or confirmed != displayed or sum(displayed.values()) != accepted_number(total, day):
            return False
        if included is not None and included != displayed.keys():
            return False
        included = displayed.keys()
    return (not group or row.metric_key != "ctr"
            or included == set(info.get("aggregation_evidence", {}).get("eligible_nm_ids", [])))


def check_funnel_aggregates(rows, by_date, catalog):
    """Only downgrade a positive day check. Never replace or reweight displayed inputs."""
    from packages.application.metric_day_evidence import ORDERS, SELLER
    by_id = {r.row_id: r for r in rows}
    result = list(rows)
    for index, row in enumerate(rows):
        if (row.scope_kind not in ("TOTAL", "GROUP")
                or row.metric_key not in ("ctr", "total_open_card_count", "total_view_count")):
            continue
        source = ORDERS if row.metric_key == "total_open_card_count" else SELLER
        cells = dict(row.presentation_by_date)
        for day, info in cells.items():
            context = by_date.get(day, {})
            if (not info.get("metric_day_rule") or info.get("completeness_state") != "complete"
                    or numeric(row.values_by_date.get(day)) is None
                    or not context.get("sources", {}).get(source, {}).get("scalar_observation")):
                continue
            if not _confirmed_funnel_inputs(row, day, info, by_id, context, catalog):
                reason = "Состав товаров, открытия или показы не совпадают с подтверждениями за день."
                cells[day] = dict(info, completeness_state="unknown_scope", missing_sku_count=None,
                                  state="unconfirmed", quality_state="partial", tone="warning",
                                  quality_reason=reason, reason=reason)
        result[index] = replace(row, presentation_by_date=cells)
    return result


def published_group_membership(*, catalog_scopes, groups, config, dates):
    """Use a publication's exact group roster; unknown history stays unknown."""
    from packages.application.vitrina_catalog import catalog_read_mode
    from packages.application.vitrina_economics import EFFECTIVE_DATE
    proof = catalog_scopes or {}
    require_published = catalog_read_mode() == 'unified'
    by_date = {}
    known_groups = {group['group_key']: dict(group) for group in groups}
    for day in dates:
        mode = proof.get('mode_by_date', {}).get(day, proof.get('mode'))
        dated = proof.get('day_scopes', {}).get(day)
        if mode != 'unified' and not require_published and (not dated or day < EFFECTIVE_DATE):
            by_date[day] = list(config)
            continue
        roster = proof.get('group_membership_by_date', {}).get(day)
        if not isinstance(roster, dict) or (dated and dated.get('unmapped_nm_ids')):
            by_date[day] = None
            continue
        for group in proof.get('groups_by_date', {}).get(day, []):
            known_groups.setdefault(group['group_key'], dict(group))
        # All WB identities remain catalogued. If a proof refers to an identity
        # absent from that catalog, do not silently publish a smaller group.
        if not set(roster) <= {str(item.nm_id) for item in config}:
            by_date[day] = None
            continue
        by_date[day] = [replace(item, group=roster[str(item.nm_id)]) for item in config if str(item.nm_id) in roster]
    ordered = sorted(known_groups.values(), key=lambda group: (group.get('display_order', 0), group['group_key']))
    return ordered, by_date


def _buyer_group_provenance(operands, *, selected_ids, day, group_key, covered=None):
    """Fold the exact dated SKU proofs using the published group denominator."""
    by_nm = {row.nm_id: row for row in operands if row.nm_id in selected_ids}
    proofs = {nm: row.presentation_by_date.get(day, {}).get("source_provenance", {}) for nm, row in by_nm.items()}
    bindings = sorted({str(proof.get("frozen_input_digest")) for proof in proofs.values() if proof.get("frozen_input_digest")})
    bound = bool(selected_ids) and len(bindings) == 1 and all(proofs.get(nm, {}).get("frozen_input_digest") == bindings[0] for nm in selected_ids)
    if covered is None:
        covered = {nm for nm, row in by_nm.items() if accepted_number(row, day) is not None}
    slot_starts = {str(proof.get("slot_started_at")) for proof in proofs.values() if proof.get("slot_started_at")}
    fresh_known = bound and len(slot_starts) == 1
    facts, attempts, states, metric_states = [], [], [], []
    fresh = 0
    for nm in sorted(selected_ids):
        proof = proofs.get(nm, {})
        nm_facts = proof.get("metric_observations", []) if nm in covered else []
        facts.extend({**fact, "nm_id": nm} for fact in nm_facts)
        fresh += int(nm in covered and any(fact.get("fresh_in_slot") is True for fact in nm_facts))
        attempts.extend(proof.get("latest_attempts", []))
        states.extend(proof.get("current_slot_item_states", []))
        metric_states.extend(proof.get("current_slot_metric_states", []))
    unvisited = sorted({nm for proof in proofs.values() for nm in proof.get("unvisited_nm_ids", []) if nm in selected_ids})
    return {"source_key": "wb_buyer_authenticated", "business_date": day,
        "metric_key": EFFECTIVE_DISCOUNT_METRIC_KEY, "scope_kind": "GROUP", "group_key": group_key,
        "account_identity": "unverified", "business_completeness_mode": "shadow",
        "requested_count": len(selected_ids), "daily_covered_count": len(covered),
        "fresh_in_slot_count": fresh if fresh_known else None,
        "slot_started_at": next(iter(slot_starts)) if fresh_known else "",
        "slot_state": "partial" if unvisited or any(state.get("state") != "observed" for state in (metric_states or states))
            or (fresh_known and fresh < len(selected_ids)) else "complete" if fresh_known or metric_states or states else "unknown",
        "frozen_input_digest": bindings[0] if bound else "", "frozen_input_digests": bindings,
        "source_binding_state": "exact" if bound else "unknown",
        "metric_observations": facts, "latest_attempts": attempts,
        "current_slot_item_states": states, "current_slot_metric_states": metric_states, "unvisited_nm_ids": unvisited}


def discount_operands(rows, compact=None, source=EFFECTIVE_DISCOUNT_METRIC_KEY):
    """A compact window can request an average without displaying any SKU rows."""
    by_nm = {r.nm_id: r for r in rows if r.scope_kind == "SKU" and r.metric_key == source}
    for key, operand in (compact or {}).items():
        scope, _, metric = key.partition("|")
        if metric == source and scope.startswith("SKU:") and scope[4:].isdigit():
            nm = int(scope[4:])
            if nm not in by_nm:
                by_nm[nm] = SimpleNamespace(nm_id=nm, values_by_date=operand["values_by_date"],
                                            presentation_by_date=operand.get("presentation_by_date", {}))
    return by_nm


def spp_group_average(by_nm, total_cell, day, group, members):
    proof = total_cell.get("source_provenance", {})
    roster = proof.get("members")
    if members is None or not isinstance(roster, list) or proof.get("business_date") != day:
        return "", dict(state="unavailable", completeness_state="unknown_scope", missing_sku_count=None)
    selected = {item.nm_id for item in members}.intersection(roster)
    used = [by_nm[n] for n in sorted(selected) if accepted_number(by_nm.get(n), day) is not None]
    missing = len(selected) - len(used)
    estimates = sum(r.presentation_by_date.get(day, {}).get("quality_state") == "spp_estimate" for r in used)
    retained = any(r.presentation_by_date.get(day, {}).get("quality_state") == "spp_retained" for r in used)
    reason = f"Среднее по {len(used)} из {len(selected)} SKU группы. Расчётных значений {estimates}."
    if retained:
        reason += " Включены более ранние замеры за день."
    uncertain = estimates or retained or missing
    return (sum(accepted_number(r, day) for r in used) / len(used) if used else ""), dict(
        source=proof["source_key"], group_key=group, source_as_of_date=day,
        calculation_scope=[f"SKU:{n}" for n in sorted(selected)],
        completeness_state="partial" if missing else "complete", missing_sku_count=missing,
        state="unavailable" if not used else "unconfirmed" if uncertain else "available",
        tone="warning" if uncertain else "neutral",
        quality_state="missing" if not used else "spp_estimate" if estimates else "spp_retained" if retained else "exact",
        reason=reason, quality_reason=reason)


def dated_discount_average(by_nm, scope, day, store, *, group=None, members=None):
    """Use one denominator for the value, missing count and table provenance."""
    def unavailable():
        reason = "Состав товаров для СПП или его версия на дату требуют сверки."
        return "", dict(state="unavailable", tone="warning", quality_state="missing",
                        reason=reason, quality_reason=reason, completeness_state="unknown_scope",
                        missing_sku_count=None, calculation_scope=[])
    if scope is None or (group is not None and members is None):
        return unavailable()
    ids = scope.members if group is None else sorted(set(scope.members) & {item.nm_id for item in members})
    if scope.receipt is not None and scope.receipt["response_complete"]:
        key = "TOTAL" if group is None else "GROUP:" + group
        signed = scope.receipt["calculations"].get(key + "|" + AVG_EFFECTIVE_DISCOUNT_METRIC_KEY)
        if signed and (signed["covered_nm_ids"] != list(ids)
                       or signed["input_versions"].get("scope_version") != scope.scope_version):
            return unavailable()
    operands = [by_nm[n] for n in ids if n in by_nm]
    available = {n: v for n in ids if (v := accepted_number(by_nm.get(n), day)) is not None}
    conflicts = set()
    if scope.receipt is not None:
        for nm, number in list(available.items()):
            fact = scope.receipt.get("facts", {}).get(str(nm), {}).get(EFFECTIVE_DISCOUNT_METRIC_KEY, {})
            if (fact.get("latest_valid") is not True or fact.get("source_value") != number
                    or not scope.matches_projection(by_nm[nm].presentation_by_date.get(day, {}), day, [nm])):
                conflicts.add(nm)
                del available[nm]
    value = sum(available.values()) / len(available) if available else ""
    missing = set(ids) - available.keys()
    unknown = store.get("completeness_state") == "unknown_scope" if group is None else False
    for row in operands:
        detail = row.presentation_by_date.get(day, {})
        if input_incomplete(detail):
            missing.add(row.nm_id)
        unknown |= (detail.get("completeness_state") == "unknown_scope"
                    or "missing_sku_count" in detail and detail["missing_sku_count"] is None)
    cell = dict(store) if group is None else dict(group_key=group, source="native_reporting_group_v1")
    proof = dict(cell.get("source_provenance") or {})
    unchanged = (group is None and proof.get("requested_count") == len(ids)
                 and proof.get("daily_covered_count") == len(available))
    if not unchanged:
        bound = [row for row in operands if row.nm_id not in conflicts]
        proof.update(_buyer_group_provenance(bound, selected_ids=set(ids), day=day, group_key=group,
                                            covered=set(available)))
        if group is None:
            proof.pop("group_key")
            proof["scope_kind"] = "TOTAL"
        for key in ("fresh_in_slot_count", "slot_state", "frozen_input_digest", "metric_observations",
                    "current_slot_metric_states", "current_slot_item_states", "latest_attempts"):
            if key in cell or key in ("fresh_in_slot_count", "slot_state", "frozen_input_digest"):
                cell[key] = proof[key]
    proof.update(scope.proof(ids), business_date=day, requested_count=len(ids), daily_covered_count=len(available))
    reason = f"Среднее доступных дневных скидок по {len(available)} из {len(ids)} SKU."
    if unchanged and cell.get("quality_reason") and not cell.get("aggregation_evidence"):
        reason += " " + cell["quality_reason"]
    if group is not None and proof.get("fresh_in_slot_count") is not None:
        reason += f" Новое измерение окна: {proof['fresh_in_slot_count']}/{len(ids)} SKU."
    partial = bool(missing) or unknown
    if scope.receipt is not None:
        proof.update(response_complete=scope.receipt["response_complete"], source_version=scope.receipt["version"],
                     observation_version=scope.receipt["observation_version"])
        if not proof["response_complete"]:
            reason += " Полнота исходного ответа по магазину не подтверждена."
            partial = True
    if group is None:
        cell["metric_scope_evidence"] = dict(operand_date=day, applicable_scope=proof["calculation_scope"],
            sku_metric_keys=[EFFECTIVE_DISCOUNT_METRIC_KEY], missing_scope=[f"SKU:{n}" for n in sorted(missing)])
    cell.update(scope.proof(ids), source_as_of_date=day, source_provenance=proof,
                requested_count=len(ids), daily_covered_count=len(available),
                aggregation_evidence={"missing_nm_ids": sorted(missing)},
                missing_sku_count=None if unknown else len(missing),
                completeness_state="unknown_scope" if unknown else "partial" if partial else "complete",
                state="unavailable" if value == "" else "unconfirmed" if partial else "available",
                quality_state="missing" if value == "" else "partial" if partial else "exact",
                tone="warning" if partial else "neutral", reason=reason, quality_reason=reason)
    return value, cell


def include_group_rows(rows, *, groups, config, metrics, formulas, dates,
                       runtime, today, parameters3, parameters4, quality_resolver=None, source_statuses=(), cost_basis=None,
                       rating_results=None, catalog_scopes=None, catalog_group_keys=None, window_operands=None,
                       discount_by_day=None):
    totals = [row for row in rows if row.scope_kind == 'TOTAL']
    # Replace any pre-existing legacy GROUP projections with this single path.
    result = [row for row in rows if row.scope_kind != 'GROUP']
    groups, published_members = published_group_membership(
        catalog_scopes=catalog_scopes, groups=groups, config=config, dates=dates)
    if discount_by_day is None:
        discount_by_day = discount_windows(rows, dates, catalog_scopes)
    discounts = discount_operands(rows, window_operands) if discount_by_day else {}
    spp_operands = {key: discount_operands(rows, window_operands, source=key) for key in spp.TOTALS.values()}
    discount_by_day = dict(discount_by_day)
    for day, scope in discount_by_day.items():
        membership = (catalog_scopes or {}).get("day_scopes", {}).get(day, {}).get("group_membership")
        if (not isinstance(membership, dict)
                or membership != (catalog_scopes or {}).get("group_membership_by_date", {}).get(day)
                or scope and any(not membership.get(str(n)) for n in scope.members)):
            discount_by_day[day] = None
    conn = borrowed_operational_connection(runtime.db_path)
    if conn is None:
        raise ValueError('group_blocks_requires_pinned_context')
    # Native group shares weight the final dated stage quantities. The same
    # native aggregate receives the final SKU confirmed/coverage observations;
    # no source replays or lazy write-capable legacy capital reader are invoked.
    own = {day: {} for day in dates}
    for row in rows:
        if row.scope_kind != 'SKU':
            continue
        for day in dates:
            value = accepted_number(row, day)
            own[day].setdefault(row.nm_id, {})[row.metric_key] = value
    for day in dates:
        for values in own[day].values():
            for stage in OWN_PRODUCT_CAPITAL_STAGES:
                qty = values.get(own_stage_metric_key(stage, 'qty'))
                for share, count in [('confirmed_share_pct', 'confirmed_qty'), ('cost_coverage_pct', 'cost_covered_qty')]:
                    ratio = values.get(own_stage_metric_key(stage, share))
                    values[own_stage_metric_key(stage, count)] = qty * ratio if qty is not None and ratio is not None else None
    mature = [day for day in dates if buyout_snapshot_is_mature(snapshot_date=day, today=date.fromisoformat(today))]
    buyout = load_buyout_percent_snapshot_metrics(runtime=runtime, snapshot_dates=mature,
        nm_ids=[x.nm_id for x in config], require_mature_capture=True, include_estimates=True)
    for group in groups:
        key = group['group_key']
        members_by_day = {day: ([item for item in members if item.group == key] if members is not None else None)
                          for day, members in published_members.items()}
        if catalog_group_keys is not None:
            if key not in catalog_group_keys:
                continue
        elif not any(members for members in members_by_day.values()) and all(members is not None for members in members_by_day.values()):
            continue
        base_evaluators = {}
        def evaluator_for(selected, group_rows):
            lookups = {day: SimpleNamespace(column_date=day, our_wb_cost_lookup={},
                own_product_capital_lookup=own[day], fin_storage_fee_total=None,
                order_price_lookup=accepted_order_price_lookup(group_rows, selected, day)) for day in dates}
            return AcceptedGroupEvaluator(rows=group_rows, cost_basis=cost_basis, enabled_config=selected,
                metrics_by_key=metrics, formulas_by_id=formulas,
                live_sources=TemporalLiveSources([], [SimpleNamespace(**s) for s in source_statuses], lookups, {}),
                proxy_parameters_resolver=parameters3, proxy_v4_parameters_resolver=parameters4)
        working_evaluators = {}
        for total in totals:
            metric = total.metric_key
            values, presentation = {}, {}
            for day in dates:
                if catalog_group_keys is not None and members_by_day[day] == []:
                    values[day] = ""
                    presentation[day] = {"group_key": key, "calculation_scope": []}
                    continue
                unknown_group_scope = members_by_day[day] is None
                if metric in spp.TOTALS:
                    values[day], presentation[day] = spp_group_average(
                        spp_operands[spp.TOTALS[metric]], total.presentation_by_date.get(day, {}),
                        day, key, members_by_day[day])
                    continue
                if metric == AVG_EFFECTIVE_DISCOUNT_METRIC_KEY and day in discount_by_day:
                    values[day], presentation[day] = dated_discount_average(
                        discounts, discount_by_day[day], day, total.presentation_by_date.get(day, {}),
                        group=key, members=members_by_day[day])
                    continue
                selected = members_by_day[day] or []
                selected_ids = {item.nm_id for item in selected}
                group_rows = [row for row in rows if row.scope_kind == 'SKU' and row.nm_id in selected_ids]
                if day not in base_evaluators:
                    base_evaluators[day] = evaluator_for(selected, group_rows)
                evaluator = base_evaluators[day]
                from packages.application.cycle_catalog_scopes import WORKING_FUNNEL_METRICS
                unknown_working_scope = False
                scope_proof = catalog_scopes or {}
                use_dated = (scope_proof.get('mode_by_date', {}).get(day, scope_proof.get('mode')) == 'unified'
                             or scope_proof.get('working_metrics_by_date', {}).get(day) is True)
                if use_dated and (metric in WORKING_FUNNEL_METRICS or metric == 'ctr'):
                    dated = catalog_scopes.get('day_scopes', {}).get(day, {})
                    roster = dated.get('applicable_nm_ids', catalog_scopes.get('working_nm_ids_by_date', {}).get(day))
                    unknown_working_scope = (roster is None or bool(dated.get('unmapped_nm_ids'))
                                             or bool(catalog_scopes.get('unknown_assortment_nm_ids_by_date', {}).get(day)))
                    if not unknown_working_scope:
                        selected_ids.intersection_update(roster)
                        selected = [item for item in selected if item.nm_id in selected_ids]
                        group_rows = [row for row in group_rows if row.nm_id in selected_ids]
                        if day not in working_evaluators:
                            working = selected
                            working_evaluators[day] = AcceptedGroupEvaluator(rows=group_rows, cost_basis=cost_basis,
                                enabled_config=working, metrics_by_key=metrics, formulas_by_id=formulas,
                                live_sources=base_evaluators[day].live_sources,
                                proxy_parameters_resolver=parameters3, proxy_v4_parameters_resolver=parameters4)
                        evaluator = working_evaluators[day]
                if metric == daily_sales.TOTAL:
                    value, details = daily_sales.ready_group(day, None if unknown_group_scope else selected_ids, group_rows)
                    values[day] = "" if value is None else value
                    presentation[day] = {**details, "source": "native_reporting_group_v1", "group_key": key,
                        "calculation_scope": [f"SKU:{x.nm_id}" for x in selected]}
                    continue
                if not unknown_group_scope and metric == RATING_TOTAL and day in (rating_results or {}):
                    from packages.application.rating_star_history import rating_presentation
                    proof = rating_results[day].get(key)
                    value, details = proof if proof is not None else rating_presentation(day, "", None)
                    values[day] = "" if value is None else value
                    presentation[day] = {**details, 'group_key': key}
                    continue
                evaluator.visited_operands.clear()
                operand_key = metric.removeprefix('total_')
                operands = [r for r in group_rows if r.metric_key == operand_key]
                numeric_operands = [accepted_number(r, day) for r in operands]
                if unknown_group_scope:
                    value, reason = None, 'Состав группы в принятой публикации на дату не подтверждён.'
                elif unknown_working_scope:
                    value, reason = None, 'Исторический состав рабочего ассортимента требует сверки.'
                elif metric in promo.TOTALS:
                    source = promo.TOTALS[metric]
                    operands = [r for r in group_rows if r.metric_key == source]
                    snapshot = {r.nm_id: {source: accepted_number(r, day),
                        "promo_candidate_count": r.presentation_by_date.get(day, {}).get("promo_candidate_count")}
                        for r in operands if not input_incomplete(r.presentation_by_date.get(day, {}))}
                    value, proof = promo.aggregate(metric, selected_ids, snapshot)
                    evaluator.aggregation_evidence[(day, metric)] = proof
                    reason = ("Одна лучшая цена на товар с предложением WB." if metric == promo.AVERAGE
                              else "Сумма подтверждённых значений по товарам группы.")
                elif metric in UNALLOCATED_METRICS:
                    value, reason = None, 'Нет подтверждённого распределения по группам.'
                elif metric == BUYOUT_PERCENT_METRIC_KEY:
                    pairs = [buyout.get(x.nm_id, {}).get(day) for x in selected]
                    value = aggregate_buyout_percent((p.buyout_percent, p.order_count) if p else (None, None) for p in pairs).value if day in mature else None
                    reason = 'Выкуп: взвешенный итог наблюдений группы; незрелая дата не подтверждена.'
                elif metric in {AVG_EFFECTIVE_DISCOUNT_METRIC_KEY, RATING_TOTAL}:
                    source = EFFECTIVE_DISCOUNT_METRIC_KEY if metric == AVG_EFFECTIVE_DISCOUNT_METRIC_KEY else RATING_SKU
                    operands = [r for r in group_rows if r.metric_key == source]
                    available = [v for r in operands if (v := accepted_number(r, day)) is not None]
                    value = sum(available) / len(available) if available else None
                    evaluator.aggregation_evidence[(day, metric)] = {'missing_nm_ids': sorted(selected_ids - {r.nm_id for r in operands if accepted_number(r, day) is not None})}
                    reason = f'Среднее доступных наблюдений группы: {len(available)} из {len(selected)} SKU.'
                elif operand_key.startswith('inventory_') or operand_key in {'stock_total', 'stock_wb_total'}:
                    # The final inventory overlay has already applied typed,
                    # finalized/current semantics to every SKU/facility cell.
                    available = [v for v in numeric_operands if v is not None]
                    value = sum(available) if available else None
                    missing_inventory = {x.nm_id for x in selected} - {r.nm_id for r in operands if accepted_number(r, day) is not None}
                    evaluator.aggregation_evidence[(day, metric)] = {'missing_nm_ids': sorted(missing_inventory),
                        'eligible_nm_ids': sorted({r.nm_id for r in operands if accepted_number(r, day) is not None})}
                    reason = 'Сумма доступных окончательных дневных складских наблюдений членов группы; неполные входы не равны нулю.'
                elif metric in metrics:
                    evaluator.visited_operands.clear()
                    value = evaluator.resolve_total(metric, day)
                    operands = [evaluator.accepted[k] for k in evaluator.visited_operands if k in evaluator.accepted]
                    reason = CTR_REASON if metric == 'ctr' else 'Нативный итог по составу группы в принятой публикации и окончательным дневным SKU-операндам.'
                    evidence_key = PROXY_TOTALS[metric][0] if metric in PROXY_TOTALS else 'cost' if metric == 'total_our_wb_unit_cost_rub' else 'confirmed_cost' if metric == 'total_our_wb_cost_confirmed_share_pct' else 'ctr' if metric == 'ctr' else None
                    evidence = evaluator.aggregation_evidence.get((day, evidence_key), {})
                    if evidence.get('missing_nm_ids'):
                        reason += ' Итог по доступным согласованным входам; неизвестные вклады не равны нулю.'
                    if metric == 'total_our_wb_unit_cost_rub' and value is None:
                        reason += ' Нет сохранённого согласованного количества и капитала для веса себестоимости.'
                else:
                    value, reason = None, 'Для этой метрики нет подтверждённого распределения по группам.'
                values[day] = '' if value is None else float(value)
                affected = [r.presentation_by_date.get(day, {}) for r in operands]
                aggregation = evaluator.aggregation_evidence.get((day, PROXY_TOTALS[metric][0] if metric in PROXY_TOTALS else 'cost' if metric == 'total_our_wb_unit_cost_rub' else 'confirmed_cost' if metric == 'total_our_wb_cost_confirmed_share_pct' else 'ctr' if metric == 'ctr' else metric), {})
                partial_ads = metric in evaluator.ads_dependent_metrics and evaluator._partial_ads_slot(day)
                missing_members = set(aggregation.get('missing_nm_ids', []))
                if metric in metrics and metric not in UNALLOCATED_METRICS:
                    missing_members.update(nm for nm, key in evaluator.visited_operands if (nm, key) not in evaluator.accepted)
                missing_members.update(r.nm_id for r in operands if accepted_number(r, day) is None)
                missing_members.update(r.nm_id for r in operands if input_incomplete(r.presentation_by_date.get(day, {})))
                unknown_scope = unknown_group_scope or unknown_working_scope or any(p.get('completeness_state') == 'unknown_scope'
                    or ('missing_sku_count' in p and p['missing_sku_count'] is None) for p in affected)
                partial = bool(missing_members) or partial_ads or unknown_scope
                preliminary = any(p.get('state') == 'unconfirmed' or p.get('quality_state') in {'preliminary', 'management_estimate'} for p in affected)
                uncertain = partial or preliminary
                inherited_reasons = list(dict.fromkeys(str(p.get('quality_reason') or p.get('reason') or '')
                    for p in affected if input_incomplete(p) or (
                        metric in {'total_promo_participation', 'total_promo_count_by_price', 'avg_promo_entry_price_best'}
                        and p.get('state') == 'unconfirmed'
                        and p.get('observation_quality') == 'historical_composite_observation_only')))
                reason = ' '.join([reason, *[r for r in inherited_reasons if r][:3]])
                undefined = value is None and aggregation.get('zero_denominator', False)
                if undefined and metric == promo.AVERAGE:
                    reason = "По полной выгрузке WB предложений нет."
                elif undefined:
                    reason += ' Нулевой знаменатель: отношение не определено; это не отсутствие числителя.'
                presentation[day] = {'state': 'unavailable' if value is None else 'unconfirmed' if uncertain else 'available',
                    'tone': 'neutral' if value is None else 'warning' if uncertain else 'neutral',
                    'quality_state': 'unallocated' if metric in UNALLOCATED_METRICS else 'undefined' if undefined else 'missing' if value is None else 'partial' if partial else 'preliminary' if preliminary else 'exact',
                    'source': 'native_reporting_group_v1', 'source_as_of_date': day,
                    'completeness_state': 'unknown_scope' if unknown_scope else 'partial' if partial else 'complete',
                    'missing_sku_count': None if unknown_scope else len(missing_members),
                    'reason': reason, 'quality_reason': reason,
                    'group_key': key, 'aggregation_evidence': aggregation, 'calculation_scope': [f'SKU:{x.nm_id}' for x in evaluator.enabled_config]}
                if metric == AVG_EFFECTIVE_DISCOUNT_METRIC_KEY and any(
                        row.presentation_by_date.get(day, {}).get("source_provenance") for row in operands):
                    proof = _buyer_group_provenance(operands, selected_ids=selected_ids, day=day, group_key=key)
                    freshness = (f" Новое измерение окна: {proof['fresh_in_slot_count']}/{proof['requested_count']} SKU."
                                 if proof['fresh_in_slot_count'] is not None else " Свежесть окна по сохранённым входам не подтверждена.")
                    presentation[day].update({"source_provenance": proof,
                        "daily_covered_count": proof["daily_covered_count"], "requested_count": proof["requested_count"],
                        "fresh_in_slot_count": proof["fresh_in_slot_count"], "slot_state": proof["slot_state"],
                        "frozen_input_digest": proof["frozen_input_digest"],
                        "reason": reason + freshness, "quality_reason": reason + freshness})
            result.append(replace(total, row_id=f'GROUP:{key}|{metric}', scope_kind='GROUP',
                scope_key=f'GROUP:{key}', scope_label=group['label'], group=key, nm_id=None,
                row_order=len(result)+1, metric_label=CTR_LABEL if metric == 'ctr' else total.metric_label,
                values_by_date=values, presentation_by_date=presentation))
    return result
