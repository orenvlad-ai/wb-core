"""Operation-only management estimates for dated, identified initial FBO sales."""

from datetime import date
from decimal import localcontext
import json

from packages.application.dependency_proof import check_deadline
from packages.application.fbo_intake_evidence import (
    INVALID, P, acceptance_events, amount, count, coverage, has_tables,
    initial_dispatches, settled_layer, verified_unit,
)
from packages.application.fbs_snapshot_cost import fingerprint
from packages.application.fbo_intake_sales import movement_key, read_movements, withdrawals
from packages.application.fbo_forward_cost_consumers import effects_for_day, load_effects
from packages.application.wb_finance_spp import OFFICE_CHANNEL
from packages.business_time import business_date_from_timestamp
from packages.application.shared_sku_cost_sources import capture_wb_component
from packages.application.vitrina_fbo_intake_cost import FIRST_DAY, PROOF, INTAKE_REASONS, _lots

METHOD = "dated_initial_fbo_sale_v1"


def _records(conn, version, nm, stage):
    result = conn.execute(f"SELECT provenance_json FROM {P}warehouse_functional_balances "
                          "WHERE version_id=? AND nm_id=? AND warehouse_key=?", (version, nm, stage)).fetchone()
    return json.loads(result[0])["source_records"] if result else []


def _transit_layer(lot, transit):
    # An open receipt can use only the transport layer already published that day.
    row, = [r for r in transit if r["supply_id"] == lot["supply_id"]]
    remaining = count(lot["packed_quantity"]) - count(lot["accepted_quantity"])
    with localcontext() as ctx:
        ctx.prec = 28
        pre, unit = verified_unit(lot, row)
        if (row["source_revision"] != lot["source_revision"] or count(row["flow_quantity"]) != remaining
                or count(row["cost_covered_quantity"]) != remaining or unit != pre
                or amount(row["pre_acceptance_unit_cost_rub"]) != pre
                or amount(row["flow_capital_rub"]) != pre * remaining):
            raise ValueError("unconfirmed_fbo_transit")
    return {"unit_cost_rub": str(unit), "business_date": row["business_date"],
            "accepted_quantity": count(lot["accepted_quantity"]), "transit_digest": fingerprint(row)}


def _by_supply(conn, day, source, nm, stock):
    version = source["version_id"]
    record, = _records(conn, version, nm, "wb")
    if (record.get("missing_cost_reason") not in INTAKE_REASONS
            or business_date_from_timestamp(source["published_at"]) != day
            or record["snapshot_id"] != source["source_snapshot_id"]
            or record["fetched_at"] != source["fetched_at"] or record["snapshot_date"] != day
            or stock["reason"] != "wb_cost_coverage_incomplete" or not stock["quantity"]):
        return {}
    lots = _lots(record[PROOF])
    _, limit = coverage(lots)
    if not lots or stock["quantity"] > limit:
        return {}
    origin = initial_dispatches(conn, nm, lots, source["fetched_at"])
    if not origin:
        return {}
    events = acceptance_events(conn, nm, source["published_at"])
    transit = _records(conn, version, nm, "ff_to_wb")
    result = {}
    for lot in lots:
        sid = lot["supply_id"]
        if not sid or not lot["source_revision"]:
            continue
        try:
            if lot["status_id"] == 5:
                layer = settled_layer(nm, lot, events)
            else:
                if any(e["source_id"] == f"{sid}:{nm}" for e in events):
                    continue
                layer = _transit_layer(lot, transit)
            if date.fromisoformat(layer["business_date"]) <= date.fromisoformat(day):
                result[sid] = {**layer, "version": version, "source_revision": lot["source_revision"],
                               "origin_digest": fingerprint(origin)}
        except INVALID:
            continue
    return result


def dated_supplies(exact, conn, runtime_dir):
    """Only missing WB valuations in a closed, unchanged book may use this estimate."""
    index = {}
    if not has_tables(conn, ("warehouse_functional_events", "warehouse_functional_balances",
                             "warehouse_functional_versions", "warehouse_wb_snapshots")):
        return index
    effects = None
    invalid = getattr(exact, "invalid_from_date", None)
    for day, period in exact._days.items():
        if (day < FIRST_DAY or (invalid and day >= invalid) or period.get("status") != "closed"
                or period.get("reason") or period.get("quality") != "incomplete"):
            continue
        check_deadline()
        candidates = [nm for nm, row in period["rows"].items()
                      if row["reason"] == "wb_cost_coverage_incomplete"]
        if not candidates:
            continue
        source = period["source"]
        wb = capture_wb_component(None, day=day, nm_ids=[int(nm) for nm in period["rows"]],
                                  version_id=source["wb_version_id"], connection=conn)
        if not wb["authority_complete"] or wb["source_digest"] != source["wb_source_digest"]:
            continue
        official = {str(r["nm_id"]): r for r in wb["rows"]}
        for nm in candidates:
            check_deadline()
            try:
                parts = {p["component"]: p for p in period["rows"][nm]["components"]}
                if (parts.keys() != {"FF_FBS", "FF_FBO", "WB"} or amount(parts["FF_FBS"]["quantity"])
                        or any(parts[k]["status"] != "resolved" for k in ("FF_FBS", "FF_FBO"))):
                    continue
                offers = _by_supply(conn, day, wb["source"], int(nm), official[nm])
                if offers and effects is None:
                    effects = load_effects(conn)
                if offers and not effects_for_day(effects, nm, day):
                    index.setdefault(day, {})[nm] = offers
            except INVALID:
                continue
    if not index:
        return {}
    first = min(layer["business_date"] for skus in index.values() for lots in skus.values() for layer in lots.values())
    days = read_movements(runtime_dir, first, max(index), {nm for skus in index.values() for nm in skus},
                           observed=conn)
    return bind_sales(index, days)


def bind_sales(index, days):
    # One dated prefix across weekly, per-SKU and daily projections. Later sales
    # cannot retroactively invalidate the covered volume of an earlier report.
    bound = {}
    for day, skus in index.items():
        for nm, supplies in skus.items():
            first = min(layer["business_date"] for layer in supplies.values())
            prefix = withdrawals(days, nm, first, day, supplies)
            if not prefix:
                continue
            for sid, offer in supplies.items():
                keys = sorted(r["key"] for r in days[day]["sales"]
                              if r["sid"] == sid and r["nm"] == nm and not r["return"])
                if keys and 0 < prefix[day].get(sid, 0) <= offer["accepted_quantity"]:
                    bound.setdefault(day, {}).setdefault(nm, {})[sid] = {
                        **offer, "sales": keys, "sold_through_day": prefix[day][sid],
                        "prefix_digest": fingerprint({d: days[d]["source"] for d in prefix})}
    return bound


def _sale_key(row):
    nm, sid = str(row.get("nmId") or ""), str(row.get("giId") or "")
    raw_day = str(row.get("rrDate") or row.get("saleDt") or "")[:10]
    return raw_day, nm, sid


def sales_volume(rows, index):
    """Reject the whole overdrawn group, independent of operation ordering."""
    totals = {}
    if index:
        for row in rows:
            day, nm, sid = _sale_key(row)
            if sid not in index.get(day, {}).get(nm, {}) or str(row.get("docTypeName")).casefold() != "продажа":
                continue
            try:
                key = movement_key(row)
                totals[key] = totals.get(key, 0) + 1
            except INVALID:
                continue
    return totals


def resolve_sale(index, totals, row, missing):
    day, nm, sid = _sale_key(row)
    offer = index.get(day, {}).get(nm, {}).get(sid)
    if not offer:
        return missing
    try:
        identity = movement_key(row)
    except INVALID:
        return missing
    if (missing.get("status") != "missing" or missing["reason"] != "wb_cost_coverage_incomplete"
            or str(missing["nm_id"]) != nm or missing["operation_date"] != day
            or any(str(row.get(k) or "").strip().casefold() != "продажа" for k in ("docTypeName", "sellerOperName"))
            or any(str(row.get(k) or "") not in ("", sid) for k in ("supplyId", "supplyID", "gi_id", "giID"))
            or any(str(row.get(k) or "") not in ("", nm) for k in ("nm_id", "nmID"))
            or any(str(row.get(k) or "").strip().casefold() not in ("", "fbo", "fbw", "склад wb")
                   for k in ("deliveryType", "delivery_type", "orderType", "order_type", "deliveryMethod",
                             "channel", "logisticsType", "warehouseType"))
            or any(row.get(k) not in (None, "", 0, False, "0", "false")
                   for k in ("isFbs", "isFBS", "srvDbs", "fbsOrderId", "articleSubstitution"))
            or str(row.get("saleDt") or "")[:10] != day
            or OFFICE_CHANNEL.get(str(row.get("officeName") or "").strip()) != "FBO"
            or identity not in offer["sales"] or totals.get(identity) != 1):
        return missing
    digest = fingerprint([METHOD, missing["source_digest"], nm, day, sid, offer])
    return {**missing, "status": "resolved", "reason": "", "unit_cost_rub": offer["unit_cost_rub"],
            "quality": "management_estimate", "projection_quality": "management_estimate",
            "selection_method": METHOD, "canonical_source_version": offer["version"],
            "canonical_source_date": day, "canonical_source_identity": f"{METHOD}:{day}:{nm}:{sid}:{digest}",
            "source_digest": digest, "supply_id": sid, "exact_cost_missing_reason": missing["reason"],
            "channel": "WB", "pool": "FBO", "source_table": "warehouse_functional_balances"}
