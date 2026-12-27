"""Reconcile the six stages and the independent WB + FF cost without writing to the book."""
from copy import deepcopy
from decimal import Decimal, localcontext

from packages.application.day_sources import capital_receipt, covered_cost
from packages.application.fbs_inventory_presentation import (
    COST, SOURCE, number, operands, presented_fulfillments,
)
from packages.application.ready_publication import canonical, digest
from packages.application.sheet_vitrina_v1_own_product_capital import (
    OWN_PRODUCT_CAPITAL_STAGES as STAGES, OWN_AVG_COST_RUB_METRIC_KEY,
    OWN_TOTAL_QTY_METRIC_KEY, OWN_TOTAL_CAPITAL_RUB_METRIC_KEY,
    own_stage_metric_key, own_stage_total_metric_key,
)
from packages.application.vitrina_fbo_intake_cost import PROOF, estimate_cells


def _values(stages, shared_cost, *, total=False):
    key = own_stage_total_metric_key if total else own_stage_metric_key
    result = {}
    for stage in STAGES:
        values = stages[stage]
        for field, column in (("qty", "quantity"), ("capital_rub", "capital_rub"), ("unit_cost_rub", "wac_rub")):
            result[key(stage, field)] = values.get(column)
    aggregate = operands(stages.values())
    prefix = "total_" if total else ""
    result.update({prefix + OWN_TOTAL_QTY_METRIC_KEY: aggregate["quantity"],
                   prefix + OWN_TOTAL_CAPITAL_RUB_METRIC_KEY: aggregate["capital_rub"],
                   prefix + OWN_AVG_COST_RUB_METRIC_KEY: aggregate["wac_rub"],
                   prefix + COST: shared_cost})
    return result


def bound_capital(conn, day, base, binding, book):
    """Re-evaluate only the exact selected version. A pending document invalidates the proof."""
    failed = {**base, "response_complete": False, "fresh": False, "reason": "unbound_inventory"}
    display = book.get("presentations", {}).get(day, {})
    shared = book.get("shared_days", {}).get(day, {})
    wb = book.get("wb_days", {}).get(day, {})
    if (not book.get("active") or not binding.get("book_version") or binding.get("source") != SOURCE
            or binding.get("date") != day or binding.get("effective_date") != book.get("effective_date")
            or display.get("date") != day or display.get("version_id") != binding.get("presentation_version")
            or display.get("quality") != binding.get("quality") or display.get("quality") == "unavailable"
            or not shared.get("version_id") or display.get("shared_cost_version") != shared["version_id"]
            or display.get("pending_documents")):
        return {**failed, "reason": "pending_documents" if display.get("pending_documents") else failed["reason"]}
    valuations, issues = {}, {}
    with localcontext() as ctx:
        ctx.prec = 50
        estimate_cells(conn, shared, wb, day, issues=issues, valuations=valuations)
        ff = presented_fulfillments(display)
        requested = set(base["requested_nm_ids"]) | set(map(int, display["rows"]))
        stages, lookup, shared_parts, unresolved = {}, {}, [], []
        for nm, row in display["rows"].items():
            stage = stages[nm] = deepcopy(row["stages"])
            stage["FF"] = ff[nm]
            part = shared["rows"][nm]
            cost = part.get("unit_cost_rub")
            if nm in valuations and nm not in issues:
                proof = valuations[nm]
                quantity = number(proof["wb_quantity"])
                if quantity != number(stage["WB"]["quantity"]) or stage["WB"].get("capital_rub") is not None:
                    raise ValueError("initial_intake_volume_mismatch")
                stage["WB"].update(capital_rub=str(quantity * Decimal(proof["wb_unit_cost"])),
                                   wac_rub=proof["wb_unit_cost"])
                proof.update(date=day, book_version=binding["book_version"],
                             presentation_version=display["version_id"])
                cost = proof["management_value"]
                part = proof
            if part.get("reason") != "no_inventory_weight_for_shared_cost":
                if not covered_cost(part.get("quantity"), part.get("capital_rub"), cost):
                    unresolved.append(int(nm))
                shared_parts.append(part)
            lookup[int(nm)] = _values(stage, cost)
        totals = {s: operands(stage[s] for stage in stages.values()) for s in STAGES}
        pooled = operands(shared_parts)["wac_rub"] if shared_parts and not unresolved else None
        metrics = _values(totals, pooled, total=True)
    result = capital_receipt(day, requested, lookup)
    gaps = {nm: p["unconfirmed_intake"] for nm, p in valuations.items() if p["unconfirmed_intake"]}
    result.update(binding=binding, preliminary={
        nm: p for nm, p in valuations.items() if nm not in issues},
        source_observed_at=display["quantity_snapshot"].get("captured_at"),
        fresh=True, issues=issues, unconfirmed_intake=gaps, unresolved_cost_nm_ids=sorted(unresolved),
        expected_totals=metrics, expected_sku={str(nm): row for nm, row in lookup.items()})
    result["response_complete"] &= not (gaps or issues or unresolved or result["missing_nm_ids"])
    result["version"] = digest(canonical(result))
    return result


def preliminary_cost(metadata, day, scope, cell):
    """Only the same bound, unavailable cell may use the independently witnessed estimate."""
    from packages.application.vitrina_economics import number as decimal_value

    source = metadata.get("day_sources_v1", {}).get(day, {}).get("own_product_capital")
    if source is None:
        source = metadata.get("daily_closed_costs", {}).get(day, {}).get("intake", {})
    binding = metadata.get("fbs_accounting_bindings", {}).get(day, {})
    proof = source.get("preliminary", {}).get(scope.removeprefix("SKU:"), {})
    if (not proof or not source.get("fresh") or binding != source.get("binding")
            or cell.get("source") != SOURCE or cell.get("source_as_of_date") != day
            or cell.get("state") != "unavailable" or cell.get("candidate_only") is True
            or proof.get("date") != day or proof.get("basis") != PROOF or not proof.get("supply_revisions")
            or proof.get("book_version") != binding.get("book_version")
            or proof.get("presentation_version") != binding.get("presentation_version")
            or cell.get("source_version_id") != proof.get("presentation_version")
            or not covered_cost(proof.get("quantity"), proof.get("capital_rub"), proof.get("management_value"))
            or not decimal_value(proof.get("wb_quantity")) or not decimal_value(proof.get("wb_unit_cost"))):
        return None
    return proof


def with_wb_quantities(output_row_ids):
    """Keep the same-scope quantity for a one-row capital or unit cost request."""
    required = set(output_row_ids)
    for row in output_row_ids:
        scope, _, metric = row.partition("|")
        key = own_stage_metric_key if scope.startswith("SKU:") else own_stage_total_metric_key
        if metric in (key("WB", "capital_rub"), key("WB", "unit_cost_rub")):
            required.add(scope + "|" + key("WB", "qty"))
    return frozenset(required)


def apply_wb_estimates(rows, *, metadata, bases, group_members):
    """Supply the missing WB operand before the existing FF + five stages projection.

    The pinned book and its Ready management cells remain unchanged. The later
    display calculation of the pooled unit cost has its own independent basis.
    """
    from dataclasses import replace
    from packages.application.fulfillment_capital import Basis

    updated, dated = {}, dict(bases)
    indexed = {row.row_id: row for row in rows}
    for day, basis in bases.items():
        source = metadata.get("day_sources_v1", {}).get(day, {}).get("own_product_capital", {})
        estimates = source.get("preliminary", {})
        binding = source.get("binding", {})
        if (not basis.data or not estimates or not source.get("fresh") or basis.data.get("date") != day
                or metadata.get("fbs_accounting_bindings", {}).get(day) != binding
                or basis.evidence.get("book_version") != binding.get("book_version")
                or basis.data.get("version_id") != binding.get("presentation_version")):
            continue
        roster = set(basis.data["rows"])
        expected = source["expected_sku"]
        if set(expected) != roster or not estimates.keys() <= roster:
            continue
        members = {"TOTAL": sorted(roster), **{"SKU:" + nm: [nm] for nm in estimates}}
        for item in group_members.get(day) or ():
            members.setdefault("GROUP:" + item.group, []).append(str(item.nm_id))
        q, c, u = (own_stage_metric_key("WB", field) for field in ("qty", "capital_rub", "unit_cost_rub"))
        applied = set()
        for scope, skus in members.items():
            affected = set(skus) & estimates.keys()
            if not affected or not set(skus) <= roster or len(skus) != len(set(skus)):
                continue
            qty = indexed.get(scope + "|" + (q if scope.startswith("SKU:") else "total_" + q))
            if not qty or any(not covered_cost(expected[n][q], expected[n][c], expected[n][u]) for n in skus):
                continue
            count = sum(number(expected[n][q]) for n in skus)
            if not count or number(qty.values_by_date.get(day)) != count:
                continue
            value = sum(number(expected[n][c]) for n in skus)
            gap = bool(affected.intersection(source["unconfirmed_intake"]))
            for field, amount in (("capital_rub", value), ("unit_cost_rub", value / count)):
                key = (own_stage_metric_key if scope.startswith("SKU:") else own_stage_total_metric_key)("WB", field)
                row_id = scope + "|" + key
                row = updated.get(row_id, indexed.get(row_id))
                if not row or row.values_by_date.get(day) not in ("", None):
                    continue
                info = {**row.presentation_by_date.get(day, {}), "source": PROOF, "source_as_of_date": day,
                        "quality_label": "Предварительно", "quality_state": "preliminary", "state": "unconfirmed",
                        "completeness_state": "partial" if gap else "complete", "tone": "warning",
                        "reason": "Стоимость рассчитана по отгрузке с ФФ." +
                                  (" Часть количества при приёмке не сверена." if gap else ""),
                        "source_provenance": {"version": source["version"], "book_version": binding["book_version"],
                                              "estimates": {n: estimates[n] for n in sorted(affected)}}}
                updated[row_id] = replace(row, values_by_date={**row.values_by_date, day: float(amount)},
                                          presentation_by_date={**row.presentation_by_date, day: info})
                applied.update(affected)
        if applied:
            evidence = {**basis.evidence, "preliminary_wb": sorted(applied), "valuation_version": source["version"]}
            if source["unconfirmed_intake"]:
                evidence.update(state="partial", reason="unconfirmed_intake",
                                reasons=[*evidence.get("reasons", []), "unconfirmed_intake"])
            dated[day] = Basis(basis.data, evidence)
    return [updated.get(r.row_id, r) for r in rows], dated
