"""Immutable FBO evidence. No stock movement, zero-price substitution or receipt creation."""

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
import json

from packages.application.fbs_snapshot_cost import fingerprint

P = "sheet_vitrina_v1_"
INVALID = (AttributeError, KeyError, TypeError, ValueError, InvalidOperation, IndexError, OverflowError)


def amount(x):
    value = Decimal(str(x))
    if not value.is_finite() or value < 0:
        raise ValueError("invalid_fbo_amount")
    return value


def count(x):
    value = amount(x)
    if int(value) != value or value <= 0:
        raise ValueError("invalid_fbo_quantity")
    return int(value)


def has_tables(conn, names):
    needed = {P + name for name in names}
    return len(needed) == conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ("
        + ",".join("?" for _ in needed) + ")", tuple(needed)).fetchone()[0]


def initial_dispatches(conn, nm, lots, at, *, settling=False):
    """Require a complete zero before the first debit, and no alternative outbound source.

    The presentation/warehouse callers already checked the native dated list receipt.
    This stricter proof also includes debits which accepted zero, so a new dispatch
    cannot take over an old unknown opening. Never inspect a later dispatch as evidence.
    """
    from packages.application.shared_sku_cost_sources import capture_wb_component
    from packages.application.current_fbo_supply_close import allocate_capital

    if not has_tables(conn, ("ff_stock_operations", "ff_stock_operation_lines", "ff_pool_dispatch_valuations",
                             "wb_supplies_fbs_order_observations", "warehouse_wb_snapshots",
                             "warehouse_functional_versions", "warehouse_functional_balances",
                             "wb_fbs_stock_snapshot_rows", "wb_fbs_stock_snapshot_runs",
                             "warehouse_unmatched_doprinato", "fbo_forward_cost_effects", "warehouse_opening_cost_map")):
        return None
    by_id = {lot["supply_id"]: lot for lot in lots}
    if not lots or len(by_id) != len(lots):
        return None
    if conn.execute(f"SELECT 1 FROM {P}wb_supplies_fbs_order_observations "
                    "WHERE nm_id=? AND observed_at<=? LIMIT 1", (nm, at)).fetchone():
        return None
    if not settling and conn.execute(f"SELECT 1 FROM {P}fbo_forward_cost_effects WHERE nm_id=? AND requested_at<=? "
                                     "AND status<>'superseded' LIMIT 1", (nm, at)).fetchone():
        return None
    if settling and conn.execute(f"SELECT 1 FROM {P}fbo_forward_cost_effects WHERE nm_id=? "
                                 "AND status NOT IN ('pending','superseded') LIMIT 1", (nm,)).fetchone():
        return None
    runs = conn.execute(
        f"SELECT r.seller_warehouse_id,r.snapshot_at,r.registry_run_id,r.complete,r.status,r.source_digest,"
        f"r.requested_chrt_count,r.dense_row_count,EXISTS(SELECT 1 FROM {P}wb_fbs_stock_snapshot_rows b "
        "WHERE b.run_id=r.run_id AND b.seller_warehouse_id=r.seller_warehouse_id AND b.nm_id=? AND b.amount=0) "
        f"FROM {P}wb_fbs_stock_snapshot_runs r WHERE r.registry_run_id=(SELECT registry_run_id "
        f"FROM {P}wb_fbs_stock_snapshot_runs WHERE snapshot_at<=? ORDER BY snapshot_at DESC,run_sequence DESC LIMIT 1) "
        "ORDER BY r.seller_warehouse_id", (nm, at)).fetchall()
    if not runs or any(r[3] != 1 or r[4] != "success" or not r[5] or r[6] != r[7] or not r[8]
                       or not timedelta(0) <= datetime.fromisoformat(at) - datetime.fromisoformat(r[1]) <= timedelta(hours=3)
                       for r in runs):
        return None
    if (conn.execute(f"SELECT 1 FROM {P}wb_fbs_stock_snapshot_rows b JOIN {P}wb_fbs_stock_snapshot_runs r "
                     "USING(run_id) WHERE b.nm_id=? AND r.snapshot_at<=? AND b.amount<>0 LIMIT 1", (nm, at)).fetchone()
            or any(conn.execute(f"SELECT 1 FROM {P}{table} WHERE nm_id=? AND {stamp}<=? LIMIT 1",
                                (nm, at)).fetchone() for table, stamp in (
                ("warehouse_unmatched_doprinato", "created_at"),
                ("warehouse_opening_cost_map", "created_at")))):
        return None
    moves = conn.execute(
        f"SELECT o.operation_id,o.source_object_id,o.created_at,l.quantity_delta,v.valuation_digest,"
        f"v.valuation_json,o.source_type FROM {P}ff_stock_operation_lines l JOIN {P}ff_stock_operations o USING(operation_id) "
        f"LEFT JOIN {P}ff_pool_dispatch_valuations v USING(operation_id) "
        "WHERE l.nm_id=? AND l.quantity_delta<0 AND o.created_at<=? ORDER BY o.created_at,o.operation_id",
        (nm, at)).fetchall()
    if len(moves) != len(lots) or {r[1] for r in moves} != set(by_id):
        return None
    for op, sid, posted, delta, digest, raw, source_type in moves:
        lot = by_id[sid]
        value = json.loads(raw)
        line, = [r for r in value["lines"] if r["nm_id"] == nm]
        if (source_type not in ("wb_supply", "wb_supply_targeted_reconciliation")
                or op != lot["dispatch_operation_id"] or value["operation_id"] != op
                or value["contract"] != "fbo_dispatch_accounting_valuation_v1" or not value["book_version"]
                or fingerprint(value) != digest or line["pool"] != "FBO"
                or line["quantity_delta"] != delta or -delta != count(lot["packed_quantity"])
                or amount(line["wac_rub"]) != amount(lot["dispatch_unit_price_rub"])
                or datetime.fromisoformat(posted) > datetime.fromisoformat(at)):
            return None
        allocation = allocate_capital(line["before_quantity"], line["before_capital_rub"], -line["quantity_delta"])
        with localcontext() as ctx:
            ctx.prec = 28
            if (amount(lot["ff_wac_at_ledger_debit_rub"]) != Decimal(str(line["capital_delta_rub"])).copy_abs() / count(-delta)
                    or amount(line["wac_rub"]) <= 0):
                return None
        if any(line[k] != v for k, v in allocation.items()):
            return None
    before = conn.execute(
        f"SELECT s.version_id,s.snapshot_date FROM {P}warehouse_wb_snapshots s "
        f"JOIN {P}warehouse_functional_versions v USING(version_id) WHERE s.fetched_at<? "
        "AND v.status='good' AND v.published_at<=? ORDER BY s.fetched_at DESC,v.created_at DESC,s.version_id DESC LIMIT 1",
        (moves[0][2], at)).fetchone()
    if not before:
        return None
    zero = capture_wb_component(None, day=before[1], nm_ids=[nm], version_id=before[0], connection=conn)
    if (not zero["complete"] or zero["rows"][0]["quantity"] != 0
            or zero["rows"][0]["quality"] != "complete_official_wb_zero"):
        return None
    return {"fbs_zero": fingerprint([list(r) for r in runs]), "zero_version": before[0], "zero_snapshot": zero["source"]["snapshot_id"],
            "dispatch_digests": {m[1]: m[4] for m in moves}}


def coverage(lots):
    """The unaccepted part of a closed receipt is never inventory available for pricing."""
    accepted = limit = 0
    for lot in lots:
        qty, sent = count(lot["accepted_quantity"]), count(lot["packed_quantity"])
        if qty > sent or lot["status_id"] not in (4, 5):
            raise ValueError("invalid_fbo_lot")
        accepted += qty
        limit += sent if lot["status_id"] == 4 else qty
    return accepted, limit


def provisional_gap(conn, nm, wb, lots):
    """A disputed residual is estimable ONLY within documented open inbound quantities."""
    try:
        accepted, limit = coverage(lots)
        parts = wb["components"]
        physical, to, back = [amount(parts[k]) for k in ("physical", "to_customer", "from_customer")]
        if (not accepted < wb["quantity"] <= limit or physical + to > accepted
                or physical + to + back != wb["quantity"]
                or any(q != int(q) for q in (physical, to, back))):
            return None
        proof = initial_dispatches(conn, nm, lots, wb["source"]["fetched_at"])
        if not proof:
            return None
        return {**proof, "confirmed_quantity": accepted, "wb_quantity": wb["quantity"],
                "unmatched_quantity": wb["quantity"] - accepted, "dispatch_ceiling": limit}
    except INVALID:
        return None


def verified_unit(lot, row):
    """Verify the supply layer, including separately priced transport and acceptance."""
    from packages.application.warehouse_functional import compose_supply_costs

    if (row["supply_id"] != lot["supply_id"] or row["wb_supply_id"] != lot["supply_id"]
            or row["status_id"] != lot["status_id"] or not row["source_revision"]
            or count(row["packed_quantity"]) != count(lot["packed_quantity"])
            or count(row["accepted_quantity"]) != count(lot["accepted_quantity"])
            or row["cost_freshness"] != "current" or row.get("missing_cost_components")
            or not row["downstream_cost_layer_fingerprint"]
            or amount(row["ff_wac_at_ledger_debit_rub"]) != amount(lot["ff_wac_at_ledger_debit_rub"])):
        raise ValueError("unverified_fbo_cost_layer")
    pre, unit = compose_supply_costs(
        outbound_ff_wac=amount(row["ff_wac_at_ledger_debit_rub"]),
        pre_acceptance_addon=amount(row["downstream_pre_acceptance_addon_rub"]),
        acceptance_addon=amount(row["wb_paid_acceptance_addon_rub"]))
    if pre <= 0 or unit <= 0:
        raise ValueError("missing_fbo_cost")
    return pre, unit


def acceptance_events(conn, nm, published_at, staged=(), *, include_posting_times=False):
    rows = []
    for r in conn.execute(
            f"SELECT e.event_id,e.source_id,e.business_date,e.quantity,e.capital_rub,e.provenance_json,"
            "e.created_at,v.published_at "
            f"FROM {P}warehouse_functional_events e JOIN {P}warehouse_functional_versions v USING(version_id) "
            "WHERE e.nm_id=? AND e.event_type='wb_final_acceptance' AND e.created_at<=? "
            "AND v.status='good' AND v.published_at<=? ORDER BY e.created_at,e.rowid",
            (nm, published_at, published_at)):
        rows.append(dict(event_id=r[0], source_id=r[1], business_date=r[2], quantity=r[3],
                         capital_rub=r[4], provenance=json.loads(r[5])))
        if include_posting_times:
            rows[-1].update(created_at=r[6], published_at=r[7])
    rows.extend(e for e in staged if e["nm_id"] == nm and e["event_type"] == "wb_final_acceptance")
    return rows


def settled_layer(nm, lot, events):
    """Reconcile the delta ledger, including capital-only corrections, to the final manifest."""
    sid = lot["supply_id"]
    rows = [e for e in events if e["source_id"] == f"{sid}:{nm}"]
    if (not rows or lot["status_id"] != 5 or lot["closed_dispatch_verified"] is not True
            or len({e["event_id"] for e in rows}) != len(rows)):
        raise ValueError("missing_fbo_acceptance")
    qty = capital = Decimal(0)
    with localcontext() as ctx:
        ctx.prec = 28  # warehouse ledger precision
        for e in rows:
            layer = e["provenance"]
            dq, dc = Decimal(e["quantity"]), Decimal(e["capital_rub"])
            if (layer["supply_id"] != sid or layer["wb_supply_id"] != sid or layer["status_id"] != 5
                    or e["business_date"] != rows[0]["business_date"]
                    or amount(layer["previously_posted_accepted_quantity"]) != qty
                    or amount(layer["previously_posted_accepted_capital_rub"]) != capital
                    or Decimal(layer["accepted_quantity_delta"]) != dq or dq != int(dq)
                    or Decimal(layer["accepted_capital_delta_rub"]) != dc):
                raise ValueError("broken_fbo_acceptance_chain")
            qty += dq
            capital += dc
            if (amount(layer["cumulative_accepted_quantity"]) != qty
                    or amount(layer["target_accepted_capital_rub"]) != capital):
                raise ValueError("broken_fbo_acceptance_target")
        _, unit = verified_unit(lot, layer)
        if qty != count(lot["accepted_quantity"]) or capital != qty * unit:
            raise ValueError("fbo_acceptance_capital_mismatch")
        return {"unit_cost_rub": str(unit), "business_date": rows[0]["business_date"],
                "event_digest": fingerprint(rows), "accepted_quantity": int(qty)}
