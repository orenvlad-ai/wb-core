"""Bind yesterday's visible Proxy 4 projection to the dated inputs on one read."""
from collections import defaultdict
from decimal import Decimal
from sqlite3 import DatabaseError

from packages.application import vitrina_economics as economics
from packages.application.day_capital_sources import COST, SOURCE, preliminary_cost
from packages.application.fbo_forward_cost_consumers import load_effects, order_cost_basis
from packages.application.metric_day_calculations import _amount
from packages.application.metric_day_evidence import ADS, CAPITAL, ORDERS, Evidence, _mapping, ids, number
from packages.application.ready_publication import canonical, digest
from packages.application.vitrina_economics import number as decimal_value
from packages.application.web_vitrina_management_history import dated_parameters


def _versions(proof):
    return {s: proof.sources.get(s, {}).get("version") for s in (ORDERS, ADS, CAPITAL)}


def _values(profit, revenue, quantity):
    return profit, profit / revenue if revenue else None, profit / quantity if quantity else None


def _cell(cells, day, row):
    return _mapping(_mapping(cells.get(row)).get(day))


def _matches(cell, day, value, preliminary):
    return (cell.get("source") == economics.SOURCE and cell.get("target_date") == day
            and cell.get("source_as_of_date") == day and cell.get("calculation_contract") == "catalog_economics_v1"
            and cell.get("state") == "unconfirmed" and cell.get("candidate_only") is not True
            and cell.get("completeness_state") in (None, "complete")
            and cell.get("quality_state") == ("preliminary" if preliminary else "management_estimate")
            and (not preliminary or cell.get("quality_label") == "Предварительно")
            and (decimal_value(cell.get("management_value")) == value if value is not None
                 else cell.get("management_value") == ""))


def _checked_sku(proof, nm, meta, cells, parameters, effects):
    day, scope = proof.day, f"SKU:{nm}"
    capital = proof.sources[CAPITAL]
    count = decimal_value(_amount(proof, ORDERS, nm, "orderCount"))
    amount = decimal_value(_amount(proof, ORDERS, nm, "orderSum"))
    ads = decimal_value(_amount(proof, ADS, nm, "ads_sum"))
    if None in (count, amount, ads) or proof.issue(CAPITAL, nm):
        return None
    cost = decimal_value(capital["expected_sku"][str(nm)][COST])
    estimate = capital["preliminary"].get(str(nm))
    if count or estimate:
        cell = _cell(cells, day, scope + "|" + COST)
        if cell.get("candidate_only") is not False:
            return None
        if estimate:
            if (preliminary_cost(meta, day, scope, cell) != estimate or estimate.get("unconfirmed_intake")
                    or cell.get("management_value") not in (None, "")):
                return None
        elif (cell.get("source") != SOURCE or cell.get("source_as_of_date") != day
              or cell.get("source_version_id") != capital["binding"]["presentation_version"]
              or cell.get("state") != "unconfirmed" or decimal_value(cell.get("management_value")) != cost
              or cell.get("quality_state") != "preliminary" or not cell.get("quality_label")):
            return None
        if cost is None or cost <= 0:
            return None
    operands = dict(order_count=count, order_sum=amount, ads_sum=ads, cost=cost)
    basis = order_cost_basis(effects, nm_id=nm, day=day, count=count, order_sum=amount,
                             current_cost=cost, version=4, parameters=parameters)
    if basis.get("reason") or basis.get("precision_pending"):
        return None
    result = economics.calculate(dict(operands, cost=basis["cost"]), parameters, version=4, day=day)
    if not result["available"]:
        return None
    row = [_cell(cells, day, scope + "|" + key) for key in economics.METRICS]
    inactive = not count and not ads and all(c.get("daily_pool_state") == "inactive" for c in row)
    values = _values(result["profit"], result["revenue"], result["quantity"])
    for cell, value in zip(row, values):
        evidence = _mapping(cell.get("evidence"))
        used = _mapping(evidence.get("operands"))
        if (evidence.get("operand_date") != day or evidence.get("parameter_version") != parameters.version_id
                or evidence.get("partial_operands") or evidence.get("forward_cost_segments") != basis.get("evidence")
                or not operands.keys() <= used.keys() or any(decimal_value(used[k]) != v for k, v in operands.items()
                                                            if k != "cost" or count)):
            return None
        if inactive:
            if (cell.get("state") != "unavailable" or cell.get("management_value") != ""
                    or cell.get("source") != economics.SOURCE or cell.get("candidate_only") is True
                    or cell.get("calculation_contract") != "catalog_economics_v1"
                    or cell.get("source_as_of_date") != day or cell.get("target_date") != day):
                return None
        elif (not _matches(cell, day, value, bool(estimate)) or evidence.get("intake_cost") != estimate
              or (count or ads) and cell.get("daily_pool_state") != "active"):
            return None
    return dict(profit=result["profit"], revenue=result["revenue"], quantity=result["quantity"],
                preliminary=bool(estimate) and not inactive, inactive=inactive)


def _total(cells, day, rows, coverage, values):
    eligible = sorted(f"SKU:{n}" for n, r in rows.items() if not r["inactive"])
    inactive = sorted(f"SKU:{n}" for n, r in rows.items() if r["inactive"])
    preliminary = sorted(f"SKU:{n}" for n, r in rows.items() if r["preliminary"])
    expected = dict(eligible_scope=eligible, missing_scope={}, partial_scope=[], inactive_scope=inactive,
                    applicable_scope=eligible, pool_count=len(eligible), catalog_count=len(rows),
                    included_count=len(eligible), operand_date=day)
    if preliminary:
        expected["preliminary_scope"] = preliminary
    if coverage != expected:
        return False
    for key, value in zip(economics.TOTALS, values):
        cell = _cell(cells, day, "TOTAL|" + key)
        if (not _matches(cell, day, value, bool(preliminary)) or cell.get("evidence") != expected
                or cell.get("completeness_state") != "complete" or cell.get("missing_sku_count") != 0):
            return False
    return True


def _bind(conn, context, meta):
    proof = Evidence(context)
    day = proof.day
    if (not proof.known or not proof.scope_version or not proof.orders_known
            or not proof.sources.get(ORDERS, {}).get("scalar_observation")
            or not proof.sources.get(ADS, {}).get("sealed_observation")
            or not proof.sources.get(CAPITAL, {}).get("expected_sku")
            or any(proof.issue(s) for s in (ORDERS, ADS, CAPITAL))):
        return {}
    raw = meta["day_sources_v1"][day]
    if (meta["fbs_accounting_bindings"][day] != proof.sources[CAPITAL]["binding"]
            or any(raw[s].get("version") != version for s, version in _versions(proof).items())):
        return {}
    selected = dated_parameters(conn, day)
    if not selected or not selected[1] or not selected[1].version_id:
        return {}
    parameters, effects = selected[1], load_effects(conn)
    cells = meta["server_cell_presentation"]
    coverage = meta["catalog_economics_coverage"][day]["4"]
    rows, scopes = {}, defaultdict(list)
    for nm in sorted(proof.catalog):
        scopes[f"SKU:{nm}"].append(nm)
        scopes["GROUP:" + proof.groups[str(nm)]].append(nm)
        scopes["TOTAL"].append(nm)
        row = _checked_sku(proof, nm, meta, cells, parameters, effects)
        if row:
            rows[nm] = row
    accepted = {}
    for scope, members in scopes.items():
        if any(n not in rows for n in members):
            continue
        # The projection adds Decimal amounts in sorted SKU:... order.
        active = [rows[n] for n in sorted(members, key=str) if not rows[n]["inactive"]]
        values = _values(*(sum((row[key] for row in active), Decimal(0))
                           for key in ("profit", "revenue", "quantity")))
        if scope == "TOTAL" and not _total(cells, day, rows, coverage, values):
            continue
        sku = scope.startswith("SKU:")
        if not active and scope != "TOTAL":
            values = (None, None, None)
        keys = economics.METRICS if sku else economics.TOTALS
        accepted[scope] = dict(members=members, preliminary=any(r["preliminary"] for r in active),
                               values={k: float(v) if v is not None else None for k, v in zip(keys, values)})
    if not accepted:
        return {}
    packet = dict(day=day, scope_version=proof.scope_version, source_versions=_versions(proof),
                  parameter_version=parameters.version_id, parameter_digest=digest(canonical(parameters.public())),
                  buyout_rate=float(parameters.buyout_rate), scopes=accepted)
    return dict(packet, version=digest(canonical(packet)))


def proxy_evidence(conn, context, meta):
    if conn is None or not meta.get("catalog_economics_coverage"):
        return {}
    try:
        return _bind(conn, context, meta)
    except (ArithmeticError, AttributeError, DatabaseError, LookupError, TypeError, ValueError):
        # A missing dated parameter set or a broken cell invalidates Proxy alone.
        return {}


def recheck_proxy(conn, context, meta):
    previous = context.get("proxy_v4")
    if previous and previous != proxy_evidence(conn, context, meta):
        return dict(context, proxy_v4={})
    return context


def checked_scopes(proof, packet):
    if (not proof.known or not proof.orders_known or any(proof.issue(s) for s in (ORDERS, ADS, CAPITAL))
            or not isinstance(packet, dict) or packet.get("day") != proof.day
            or packet.get("scope_version") != proof.scope_version or packet.get("source_versions") != _versions(proof)
            or not packet.get("parameter_version") or not packet.get("parameter_digest")
            or packet.get("version") != digest(canonical({k: v for k, v in packet.items() if k != "version"}))):
        return {}
    return _mapping(packet.get("scopes"))


def group_matches(packet, scope, info):
    """The renderer emits its own dated cohort and parameter identity for group rows."""
    rows = packet["scopes"]
    members = set(rows[scope]["members"])
    eligible = {n for n in members if rows[f"SKU:{n}"]["values"][economics.METRICS[0]] is not None}
    used = _mapping(info.get("aggregation_evidence"))
    return (info.get("source") == "native_reporting_group_v1" and info.get("source_as_of_date") == packet["day"]
            and used.get("parameter_version") == packet["parameter_version"]
            and number(used.get("buyout_rate")) and used["buyout_rate"] == packet["buyout_rate"]
            and ids(used.get("eligible_nm_ids")) == eligible and ids(used.get("missing_nm_ids")) == members - eligible)


def calculation(proof, row_id, members):
    scope, key = row_id.split("|", 1)
    row = proof.proxy_v4.get(scope, {})
    value = row.get("values", {}).get(key)
    if row.get("members") != sorted(members) or not number(value):
        return {}
    return dict(value=value, origin="calculated", complete=True, column_date=proof.day, covered_nm_ids=list(members),
                source_versions=_versions(proof), preliminary=row["preliminary"], fully_valued=True, reconciled=True,
                basis=proof.sources[CAPITAL]["binding"]["presentation_version"])
