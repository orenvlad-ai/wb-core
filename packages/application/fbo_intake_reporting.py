"""Operation-only management estimates for dated, identified initial FBO sales."""

from datetime import date, datetime
from decimal import DecimalException, localcontext
import json
import re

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


def _later_debit(conn, nm, sid, qty, day, at, lots, events):
    """Bind the dated transit row to the immutable physical and accounting debit."""
    from packages.application import fbo_dispatch_valuation as valuation, fbo_supply_lifecycle as owner

    key = f"wb_supply_debit:supply:{sid}"
    op = "fbod_" + owner.digest(key)[:32]
    aggregate = dict(conn.execute(
        "SELECT operation_type,source_type,source_key,source_object_id,source_object_label,"
        f"business_effective_date,created_at,diagnostics_json FROM {owner.AGGREGATE} WHERE operation_id=?",
        (op,)).fetchone())
    native = dict(conn.execute(f"SELECT * FROM {owner.OPERATIONS_TABLE} WHERE operation_id=?", (op,)).fetchone())
    posted = datetime.fromisoformat(aggregate["created_at"])
    previous = dict(conn.execute(f"SELECT operation_id,created_at FROM {owner.AGGREGATE} WHERE operation_id IN ("
                                 + ",".join("?" for _ in lots) + ")",
                                 tuple(lot["dispatch_operation_id"] for lot in lots)))
    debits = {f"{lot['supply_id']}:{nm}": datetime.fromisoformat(previous[lot["dispatch_operation_id"]])
              for lot in lots}
    metadata = json.loads(native["metadata_json"])
    diagnostics = json.loads(aggregate["diagnostics_json"])
    composition = metadata["composition"]
    if (len(previous) != len(lots)
            or any(date.fromisoformat(e["business_date"]) > date.fromisoformat(day)
                   or not debits[e["source_id"]] <= datetime.fromisoformat(e["created_at"])
                   <= datetime.fromisoformat(e["published_at"]) < posted
                   for e in events)
            or posted > datetime.fromisoformat(at) or business_date_from_timestamp(aggregate["created_at"]) != day
            or aggregate["operation_type"] != "auto_writeoff" or aggregate["source_type"] != "wb_supply"
            or aggregate["source_key"] != key or aggregate["business_effective_date"] != day
            or aggregate["source_object_id"] != sid or aggregate["source_object_label"] != sid
            or native["posted_at"] != aggregate["created_at"] or native["business_date"] != day
            or native["operation_type"] != "wb_supply_dispatch" or native["source_type"] != "wb_supply"
            or native["source_system"] != owner.CONTRACT or native["source_id"] != key
            or diagnostics["contract"] != owner.CONTRACT or metadata["supply_id"] != sid
            or diagnostics["origin"] != metadata["origin"] or diagnostics["composition"] != composition
            or any(type(units) is not int or units <= 0 for units in composition.values())
            or composition[str(nm)] != qty or native["source_revision"] != owner.digest(composition)):
        raise ValueError("unconfirmed_later_fbo_debit")
    movements = conn.execute(f"SELECT nm_id,facility_id,pool,quantity_delta,metadata_json FROM {owner.LINES_TABLE} "
                             "WHERE operation_id=? ORDER BY line_no", (op,)).fetchall()
    if (len(movements) != len(composition) or {str(r[0]): -r[3] for r in movements} != composition
            or any(r[1] != metadata["origin"]["facility_id"] or r[2] != "FBO" for r in movements)):
        raise ValueError("unconfirmed_later_fbo_movement")
    physical = [json.loads(r[4]) for r in movements]
    verified = valuation.resolve(conn, op, physical)
    value = json.loads(conn.execute(f"SELECT valuation_json FROM {valuation.TABLE} WHERE operation_id=?", (op,)).fetchone()[0])
    line, = [r for r in verified["lines"] if r["nm_id"] == nm]
    if (value["business_date"] != day or not value["document_manifest_digest"]
            or line["facility_id"] != metadata["origin"]["facility_id"] or line["quantity_delta"] != -qty):
        raise ValueError("unconfirmed_later_fbo_valuation")
    return op, line["wac_rub"]


def _transit_amount(value):
    # Warehouse balances serialize fixed-point decimals. Reject invalid syntax
    # before Decimal accepts underscores or expands an untrusted exponent.
    if not re.fullmatch(r"[0-9]{1,160}(?:[.][0-9]{1,160})?", str(value)):
        raise ValueError("invalid_transit_decimal")
    return amount(value)


def _transit_count(value):
    number = _transit_amount(value)
    if number > 2**63 - 1:
        raise ValueError("invalid_transit_units")
    return count(number)


def _physical_zero_transit(row, nm, packed):
    if (row.get("reservation_only", False) is not False or row.get("reservation_status")
            or _transit_amount(row.get("reservation_quantity", 0)) != 0
            or row.get("physical_movement", True) is not True or row.get("non_stock_audit")
            or row.get("blockers") or row.get("cost_blockers") or row.get("synthetic_zero_cost")
            or row.get("unconfirmed_quantity")):
        return False
    if "barcode_rows" not in row:
        return True
    lines, seen, total = row["barcode_rows"], set(), 0
    if not isinstance(lines, list) or not lines:
        return False
    for item in lines:
        barcode = item["barcode"].strip()
        if (not barcode or barcode in seen or type(item["nm_id"]) is not int or item["nm_id"] != nm
                or item.get("unconfirmed_quantity") or _transit_amount(item["accepted_quantity"]) != 0):
            return False
        seen.add(barcode)
        total += _transit_count(item["quantity"])
    return total == packed


def _closed_sale_origin(conn, day, source, nm, lots, events):
    """Explain one later debit without adding it to the accepted sales ceiling."""
    closed = {lot["supply_id"] for lot in lots}
    if (len(closed) != len(lots) or {e["source_id"] for e in events} != {f"{sid}:{nm}" for sid in closed}
            or not has_tables(conn, ("warehouse_business_operations", "ff_pool_movement_lines",
                                     "ff_stock_operations", "ff_pool_dispatch_valuations", "ff_stock_operation_lines"))):
        return None
    at, version = source["fetched_at"], source["version_id"]
    balance, = conn.execute(
        f"SELECT b.quantity,b.cost_covered_quantity,b.capital_rub,b.wac_rub,b.quality,b.provenance_json,"
        f"v.source_watermarks_json FROM {P}warehouse_functional_balances b "
        f"JOIN {P}warehouse_functional_versions v USING(version_id) "
        "WHERE b.version_id=? AND b.warehouse_key='ff_to_wb' AND b.nm_id=? AND v.status='good' "
        "AND v.business_effective_date=? AND v.published_at=?", (version, nm, day, source["published_at"]))
    row, = json.loads(balance[5], parse_float=str)["source_records"]
    receipts = json.loads(balance[6]).get("wb_receipt_valuation_v1", {})
    sid, qty = row["supply_id"], _transit_count(row["packed_quantity"])
    if (not re.fullmatch(r"[1-9][0-9]*", sid) or sid in closed or row["wb_supply_id"] != sid
            or row["status_id"] != 6 or _transit_amount(row["accepted_quantity"]) != 0
            or not _physical_zero_transit(row, nm, qty)
            or date.fromisoformat(row["business_date"]) > date.fromisoformat(day)
            or business_date_from_timestamp(at) != day or datetime.fromisoformat(at) > datetime.fromisoformat(source["published_at"])
            or row["formula"] != "max(packed-accepted,0)" or row["cost_freshness"] != "current"
            or row.get("missing_cost_components") or row.get("downstream_cost_status")
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", row["source_revision"])
            or not re.fullmatch(r"[0-9a-f]{64}", row["downstream_cost_layer_fingerprint"])
            or balance[4] != "supply_specific_downstream_cost"
            or any(_transit_count(q) != qty for q in (row["flow_quantity"], row["cost_covered_quantity"], balance[0], balance[1]))
            or not isinstance(receipts, dict) or str(nm) in receipts):
        return None
    with localcontext() as ctx:
        ctx.prec = 28
        pre = _transit_amount(row["ff_wac_at_ledger_debit_rub"]) + _transit_amount(row["downstream_pre_acceptance_addon_rub"])
        capital = qty * pre
        if (_transit_amount(row["wb_paid_acceptance_addon_rub"]) or _transit_amount(row["pre_acceptance_unit_cost_rub"]) != pre
                or _transit_amount(row["flow_capital_rub"]) != capital or _transit_amount(balance[2]) != capital
                or _transit_amount(balance[3]) != capital / qty):
            return None
    op, price = _later_debit(conn, nm, sid, qty, row["business_date"], at, lots, events)
    if (row.get("dispatch_operation_id", op) != op or row.get("nm_id", nm) != nm
            or _transit_amount(row.get("dispatch_unit_price_rub", price)) != _transit_amount(price)):
        return None
    # Reuse every opening, FBS, debit, valuation and conservation check. The
    # zero-accepted dispatch is evidence only, never a price or a sale offer.
    extra = dict(row, dispatch_operation_id=op, dispatch_unit_price_rub=price)
    origin = initial_dispatches(conn, nm, [*lots, extra], at)
    if origin:
        return {**origin, "unaccepted_transit": fingerprint([version, nm, row, events])}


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
    closed_only = not origin
    if closed_only and any(lot["status_id"] != 5 or lot.get("closed_dispatch_verified") is not True for lot in lots):
        return {}
    events = acceptance_events(conn, nm, source["published_at"], include_posting_times=closed_only)
    if not origin:
        try:
            origin = _closed_sale_origin(conn, day, source, nm, lots, events)
        except (*INVALID, DecimalException):
            return {}
        if not origin:
            return {}
    transit = [] if closed_only else _records(conn, version, nm, "ff_to_wb")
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
    return {} if closed_only and len(result) != len(lots) else result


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


def resolve_sale(index, totals, row, missing, *, office_evidence=None):
    day, nm, sid = _sale_key(row)
    offer = index.get(day, {}).get(nm, {}).get(sid)
    if not offer:
        return missing
    try:
        identity = movement_key(row)
    except INVALID:
        return missing
    office = str(row.get("officeName") or "").strip()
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
            or (OFFICE_CHANNEL.get(office) != "FBO"
                and (office or office_evidence is None or not office_evidence(row, offer)))
            or identity not in offer["sales"] or totals.get(identity) != 1):
        return missing
    digest = fingerprint([METHOD, missing["source_digest"], nm, day, sid, offer])
    return {**missing, "status": "resolved", "reason": "", "unit_cost_rub": offer["unit_cost_rub"],
            "quality": "management_estimate", "projection_quality": "management_estimate",
            "selection_method": METHOD, "canonical_source_version": offer["version"],
            "canonical_source_date": day, "canonical_source_identity": f"{METHOD}:{day}:{nm}:{sid}:{digest}",
            "source_digest": digest, "supply_id": sid, "exact_cost_missing_reason": missing["reason"],
            "channel": "WB", "pool": "FBO", "source_table": "warehouse_functional_balances"}
