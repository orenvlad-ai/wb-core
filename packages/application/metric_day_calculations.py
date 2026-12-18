"""Check published day calculations using the qualified operands, never display cells."""
from decimal import Decimal, localcontext
from math import isclose

from packages.application.day_capital_sources import COST, PROOF, SOURCE, STAGES
from packages.application.day_sources import covered_cost, funnel_roster
from packages.application.metric_day_evidence import (
    ADS, BIDS, BUYER, CAPITAL, FBS, FINANCE, ORDERS, SEARCH, SELLER, STOCK, STORAGE, WB, ids, instant, number,
)
from packages.application.metric_directory_catalog import INVENTORY_FBS_TOTAL_KEY, RATIOS
from packages.application.ready_publication import canonical, digest
from packages.application.sheet_vitrina_v1_own_product_capital import own_stage_metric_key as stage_key
from packages.application.sheet_vitrina_v1_weighted_seller_price import observed_order_price, uses_order_price
from packages.application.vitrina_economics import number as decimal_number


def _matched(value, expected):
    return number(value) and number(expected) and isclose(value, expected, rel_tol=0, abs_tol=1e-6)


def _capital_amount(rows, field):
    """Unit costs are weighted by verified quantities, never averaged by SKU."""
    if field == COST:
        stages = ("WB", "FF")
    elif field.startswith("own_capital_"):
        stages = (field[len("own_capital_"):].removesuffix("_unit_cost_rub")
                  .removesuffix("_capital_rub").removesuffix("_qty"),)
    else:
        stages = STAGES
    qty = sum(decimal_number(row[stage_key(s, "qty")]) for row in rows for s in stages)
    capital = sum(decimal_number(row[stage_key(s, "capital_rub")]) for row in rows for s in stages)
    value = qty if field.endswith("_qty") else capital if field.endswith("_capital_rub") else capital / qty if qty else None
    return (float(value) if value is not None else None), int(qty)


def capital_facts(receipt):
    """Admit only the bound six-stage book, including its original SKU digest."""
    binding = receipt.get("binding")
    if (not isinstance(binding, dict) or binding.get("date") != receipt["column_date"]
            or binding.get("source") != SOURCE or binding.get("quality") in (None, "unavailable")
            or not binding.get("book_version") or not binding.get("presentation_version")
            or any(receipt.get(k) for k in ("issues", "incomplete_stages", "unconfirmed_intake",
                                           "unresolved_cost_nm_ids", "missing_nm_ids"))):
        return {}
    rows = receipt["expected_sku"]
    lookup = {int(nm): row for nm, row in rows.items()}
    initial = digest(canonical(lookup))
    if (not lookup or set(rows) != set(map(str, lookup)) or ids(receipt["requested_nm_ids"]) != set(lookup)
            or ids(receipt["received_nm_ids"]) != set(lookup)
            or digest(canonical(dict(receipt, version=initial))) != receipt["version"]
            or not receipt["preliminary"].keys() <= rows.keys()):
        return {}
    result = {}
    with localcontext() as ctx:
        ctx.prec = 50
        for nm, row in rows.items():
            if any(not covered_cost(*(row[stage_key(stage, k)] for k in ("qty", "capital_rub", "unit_cost_rub")))
                   for stage in STAGES):
                return {}
            basis = receipt["preliminary"].get(nm)
            if basis is not None and (basis.get("basis") != PROOF or not basis.get("supply_revisions")
                    or basis.get("unconfirmed_intake") or any(basis.get(k) != binding[k] for k in (
                        "date", "book_version", "presentation_version"))
                    or not covered_cost(basis["quantity"], basis["capital_rub"], basis["management_value"])
                    or decimal_number(basis["wb_quantity"]) != decimal_number(row[stage_key("WB", "qty")])
                    or decimal_number(basis["wb_unit_cost"]) != decimal_number(row[stage_key("WB", "unit_cost_rub")])
                    or decimal_number(basis["management_value"]) != decimal_number(row[COST])):
                return {}
            result[nm] = {}
            for key, value in row.items():
                check, qty = _capital_amount([row], key)
                if not (check is None and value is None) and (
                        decimal_number(value) is None or not _matched(float(value), check)):
                    return {}
                result[nm][key] = dict(value=check, quantity=qty, origin="observed",
                    fully_valued=True, reconciled=True, preliminary=binding["quality"] == "preliminary",
                    basis=PROOF if basis else binding["presentation_version"])
    return result


def _capital(proof, key, scope, members):
    receipt = proof.sources[CAPITAL]
    field = key.removeprefix("total_").removeprefix("avg_")
    if any(field not in receipt["facts"].get(str(n), {}) for n in members):
        return None
    with localcontext() as ctx:
        ctx.prec = 50
        value, _ = _capital_amount([receipt["expected_sku"][str(n)] for n in members], field)
    if scope == "TOTAL":
        expected = decimal_number(receipt["expected_totals"].get(key))
        if expected is None or not _matched(float(expected), value):
            return None
    return value


def _amount(proof, source, nm, field):
    if proof.issue(source, nm):
        return None
    fact = proof.fact(source, nm, field)
    value = fact.get("value")
    if (number(value) and (fact.get("origin") == "observed"
            or fact.get("origin") == "verified_zero" and value == 0)):
        return value
    return None


def _stock_sum(proof, source, nm, field):
    if field == "stock_total":
        operands = [_amount(proof, STOCK, nm, WB), _amount(proof, FBS, nm, INVENTORY_FBS_TOTAL_KEY)]
    elif field == INVENTORY_FBS_TOTAL_KEY:
        operands = [_amount(proof, FBS, nm, name) for name in proof.facilities]
    else:
        return _amount(proof, source, nm, field)
    return sum(operands) if operands and all(map(number, operands)) else None


def _bound_observation(proof, source, row_id, members, result):
    """0308 signs the whole receipt. Its own nested values name the observation, not that signature."""
    receipt = proof.sources[source]
    scope, key = row_id.split("|", 1)
    sku = scope.startswith("SKU:")
    field = key if sku else key.removeprefix("total_").removeprefix("avg_")
    selected = set(members) - (proof.ad_exclusions if source == ADS else set())
    if source == BUYER and not sku and proof.buyer_applicable is not None:
        selected &= proof.buyer_applicable
    if not selected or not isinstance(result, dict) or not selected <= proof.covered[source]:
        return None
    versions = {source: receipt["observation_version"]}
    if field == "stock_total":
        versions[FBS] = receipt.get("fbs_version")
    if scope.startswith("GROUP:") or source == BUYER and not sku and proof.buyer_applicable is not None:
        versions["scope_version"] = proof.scope_version
    if source == ADS and receipt.get("verification_version"):
        versions["verification_version"] = receipt["verification_version"]
    value = result.get("value")
    origin = result.get("source_origin", result.get("origin")) if sku else result.get("origin")
    if (not all(versions.values()) or result.get("input_versions") != versions
            or result.get("complete", True) is not True or result.get("column_date", proof.day) != proof.day
            or result.get("source_as_of_date", proof.day) != proof.day or result.get("source_key", source) != source
            or "source_versions" in result
            or not number(value) or not number(result.get("source_value")) or value != result["source_value"]
            or origin != ("zero" if value == 0 else "value")
            or not sku and ids(result.get("covered_nm_ids")) != selected
            or not instant(result.get("observed_at"))):
        return None
    if key == STORAGE:
        if source == FINANCE and scope == "TOTAL" and result.get("seller_level") is True:
            return value  # The seller charge was reconciled independently by _finance_reconciled.
        return None
    facts = [proof.fact(source, n, field) for n in selected]
    times = [instant(f.get("observed_at")) for f in facts]
    if not all(times) or min(times) != instant(result["observed_at"]):
        return None
    if source in (STOCK, FBS):
        if any(f.get("latest_complete") is not True or f.get("quantity_complete") is not True for f in facts):
            return None
        amounts = [_stock_sum(proof, source, n, field) for n in selected]
    else:
        amounts = [_amount(proof, source, n, field) for n in selected]
    if not all(map(number, amounts)):
        return None
    if source == FINANCE:
        # Preserve cents while accepting the producer's binary floating point sum.
        exact = sum(Decimal(str(v)) for v in amounts)
        return value if value == sum(amounts) or Decimal(str(value)) == exact else None
    expected = sum(amounts) / len(amounts) if source == BUYER else sum(amounts)
    return value if _matched(value, expected) else None


def _dated_funnel_members(proof, members):
    """Intersect the published working roster with the store or group."""
    dated = proof.scope
    active = (n for n in members if proof.activity[n] == "active")
    roster = funnel_roster(dated, proof.day, members=members, active=active)
    if (not roster or not roster <= proof.catalog or dated.get("scope_version") != proof.scope_version
            or dated.get("group_membership") != proof.groups):
        return []
    # Inactivity waives an absent pair. It does not remove measured opens
    # or views (even zero), or excuse just one missing side of a pair.
    return [n for n in members if n in roster and (
        proof.activity[n] != "inactive" or proof.fact(ORDERS, n, "open_card_count") or proof.fact(SELLER, n, "view_count"))]


def _dated_search_members(proof, members):
    """Keep every reported row, even for excluded or inactive cards."""
    covered = proof.covered[SEARCH]
    absent = set(members) - covered
    if not absent:
        return members
    dated, receipt = proof.scope, proof.sources[SEARCH]
    if (not dated or dated.get("business_date") != proof.day or dated.get("scope_version") != proof.scope_version
            or dated.get("group_membership") != proof.groups or ids(dated.get("candidate_nm_ids")) != proof.catalog
            or receipt.get("response_complete") is not True or ids(receipt.get("requested_nm_ids")) != proof.catalog
            or ids(receipt.get("received_nm_ids")) != covered or ids(receipt.get("missing_nm_ids")) != proof.catalog - covered):
        return []
    # Only a whole missing row can be optional. Unknown activity on a
    # working or pending card still requires the corresponding observation.
    for n in absent:
        member = proof.members.get(str(n))
        if member != "out" and (member not in ("in", "new") or proof.activity[n] != "inactive"):
            return []
    return [n for n in members if n in covered]


def _from_operands(proof, source, key, members, *, dated_funnel=False):
    """Some sources carry SKU operands only. Derive a check, never a published value."""
    metric = key.removeprefix("avg_").removesuffix("_total")
    # Orders of a SKU without ad activity still contribute to shop/group DRR.
    all_members = members
    if source == ADS:
        members = [n for n in members if n not in proof.ad_exclusions]
    if not dated_funnel and source in (ORDERS, SELLER) and key not in (
            "orderCount", "orderSum", "total_orderCount", "total_orderSum", "weighted_price_seller_discounted"):
        members = [n for n in members if proof.members.get(str(n)) in ("in", "new")
                   and proof.activity[n] != "inactive"]
    if not members:
        return None
    if metric in RATIOS:
        a, b = RATIOS[metric]
        def operand(n, field):
            src = (SELLER if field == "view_count" else ADS if field.startswith("ads_") else ORDERS)
            return _amount(proof, src, n, field)
        numerators = [operand(n, a) for n in members]
        denominators = [operand(n, b) for n in (all_members if metric == "ads_drr" else members)]
        if dated_funnel and metric == "ctr" and any(
                proof.fact(SELLER, n, a).get("comparable") is not True
                or _amount(proof, SELLER, n, a) != top or proof.fact(SELLER, n, b).get("origin") != "observed"
                for n, top in zip(members, numerators)):
            return None
        if all(number(x) and x >= 0 for x in numerators + denominators):
            divisor = sum(denominators)
            return sum(numerators) / divisor if divisor else None
        return None
    if source == ORDERS and key in ("weighted_price_seller_discounted", "total_orderCount", "total_orderSum"):
        if not proof.orders_known:
            return None
        lookup = {n: {name: _amount(proof, ORDERS, n, name) for name in ("orderCount", "orderSum")}
                  for n in members}
        price, missing, invalid = observed_order_price(lookup, members)
        if missing or invalid:
            return None
        if key == "weighted_price_seller_discounted":
            return price if uses_order_price(proof.day) else None
        return sum(row[key.removeprefix("total_")] for row in lookup.values())
    if source == SEARCH and key in ("weighted_search_position", "avg_ctr_current"):
        position = key == "weighted_search_position"
        weights = (ORDERS, "orderCount") if position else (SEARCH, "views_current")
        top = bottom = 0
        for n in members:
            q = _amount(proof, weights[0], n, weights[1])
            value = _amount(proof, SEARCH, n, "position_avg" if position else "ctr_current")
            if not number(q) or q < 0 or int(q) != q:
                return None
            if q:
                if not number(value) or value < 0 or position and not value:
                    return None
                top += q * value
                bottom += q
        # The search table publishes 0 for an all-zero numeric series.
        # An empty selection or an absent operand is not such a series.
        if not position and not bottom and all(
                _amount(proof, SEARCH, n, field) == 0 and proof.fact(SEARCH, n, field).get("origin") == "observed"
                for n in members for field in ("views_current", "ctr_current", "orders_current")):
            return 0.0
        return top / bottom if bottom else None
    if source == BIDS and key == "avg_ads_bid_search":
        members = [n for n in members if proof.fact(BIDS, n, "ads_bid_search").get("campaign") is True]
    values = [_amount(proof, source, n, key.removeprefix("total_").removeprefix("avg_")) for n in members]
    if not values or not all(map(number, values)):
        return None
    if key in ("avg_position_avg", "avg_ads_bid_search"):
        positive = [v for v in values if v > 0]
        return sum(positive) / len(positive) if positive else None
    if key in ("total_open_card_count", "total_cartCount", "total_addToWishlistCount",
               "total_view_count", "total_views_current", "total_orders_current"):
        return sum(values)
    return None


def dated_calculation(proof, source, spec, row_id, members, result):
    if (not proof.known or not proof.scope_version or not members
            or any(proof.issue(key) for key in spec["sources"])):
        return {}
    if source == CAPITAL:
        if proof.issue(CAPITAL) or spec["scope"] == "economic":
            return {}
        value = _capital(proof, spec["key"], row_id.split("|", 1)[0], members)
    elif proof.sources[source].get("scalar_observation") or source == BIDS or (
            source == ADS and spec["inputs"]):
        if result:
            return {}  # Never work around a conflicting or incomplete supplied calculation.
        # The registry defines SKU ctr. The table derives both aggregate
        # CTRs from the same two dated sums, independently of SKU ratios.
        dated_funnel = (row_id.startswith(("TOTAL|", "GROUP:")) and source in (ORDERS, SELLER)
                        and spec["key"] in ("ctr", "total_open_card_count", "total_view_count"))
        if dated_funnel:
            members = _dated_funnel_members(proof, members)
        elif source == SEARCH and spec["scope"] == "active":
            members = _dated_search_members(proof, members)
        value = _from_operands(proof, source, spec["key"], members, dated_funnel=dated_funnel)
    else:
        value = _bound_observation(proof, source, row_id, members, result)
    if not number(value):
        return {}
    evidence = dict(value=value, origin="calculated", complete=True, column_date=proof.day,
                    covered_nm_ids=list(members),
                    source_versions={key: proof.sources[key]["version"] for key in [*spec["sources"], source]})
    if source == CAPITAL:
        binding = proof.sources[CAPITAL]["binding"]
        evidence.update(fully_valued=True, reconciled=True, preliminary=binding["quality"] == "preliminary",
                        basis=binding["presentation_version"])
    return evidence
