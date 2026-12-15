"""Recover a previously unknown initial WB pool only from its own final FBO receipts."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
import json

from packages.application.fbo_intake_evidence import (
    INVALID, P, acceptance_events, amount, coverage, initial_dispatches, settled_layer, verified_unit,
)
from packages.application.fbs_snapshot_cost import fingerprint
from packages.application.fbo_intake_sales import read_movements, withdrawals
from packages.application.vitrina_fbo_intake_cost import PROOF, _lots

GAP = "fbo_intake_discrepancy"
RECOVERY = "initial_fbo_settlement"


def _sales_record(movements, nm):
    # Store only the immutable source pointer and SKU totals, never customer IDs.
    result = {}
    for day, item in movements.items():
        if "sold" in item:
            result[day] = item
            continue
        sold = {}
        for movement in item["sales"]:
            if movement["nm"] == str(nm) and not movement["return"]:
                sid = movement["sid"]
                sold[sid] = sold.get(sid, 0) + movement["units"]
        result[day] = {"batch": item["batch"], "source": item["source"], "sold": sold}
    return result


def _through_yesterday(runtime_dir, nm, day, layers, previous=None):
    first = min(r["business_date"] for r in layers.values())
    yesterday = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    moves = read_movements(runtime_dir, first, yesterday, [nm], previous=previous)
    prefix = withdrawals(moves, nm, first, yesterday, layers)
    if prefix is None or any(qty > layers[sid]["accepted_quantity"]
                             for sid, qty in prefix.get(yesterday, {}).items()):
        return None
    return _sales_record(moves, nm), prefix, yesterday


def _covered_peaks(highs, sold, through, layers):
    # The time of exit from WB is unknown. Reserve documented sales against
    # every intra-day maximum, even when a prior report is corrected later.
    return all(amount(high) + sum(sold.get(min(day, through), {}).values()) <= sum(
        r["accepted_quantity"] for r in layers.values() if r["business_date"] <= day)
        for day, high in highs.items())


def carry_settlement(previous, layers, quantity, delta, target, *, runtime_dir, day, events=()):
    """Retain the origin after pricing. Reopen it on a correction or unexplained excess."""
    if not previous:
        return True
    for prior in previous.provenance.get("source_records", []):
        if RECOVERY not in prior:
            continue
        proof = prior[RECOVERY]
        register = dict(proof["layers"])
        added = 0
        for event in events:
            if event["nm_id"] != previous.nm_id or Decimal(event["quantity"]) == 0:
                continue
            if event["event_type"] != "wb_final_acceptance" or Decimal(event["quantity"]) <= 0:
                return False
            sid = event["provenance"]["supply_id"]
            current = layers.get(sid)
            if not current or sid in register or current.get("cost_freshness") != "current":
                return False
            try:
                receipt = {**current, "closed_dispatch_verified": True}
                confirmed = settled_layer(previous.nm_id, receipt, [event])
            except INVALID:
                return False
            register[sid] = confirmed
            added += confirmed["accepted_quantity"]
        if delta != added:
            return False
        sales = _through_yesterday(runtime_dir, previous.nm_id, day, register, proof["sales"])
        if sales is None:
            return False
        evidence, sold, through = sales
        ceiling = proof["accepted_quantity"] + delta - sum(sold.get(through, {}).values())
        if quantity > ceiling or not _covered_peaks(proof["highs"], sold, through, proof["layers"]):
            return False
        for sid, source in proof["layers"].items():
            current = layers.get(sid)
            if (not current or current.get("cost_freshness") != "current"
                    or amount(current["accepted_quantity"]) != source["accepted_quantity"]):
                return False
        target[RECOVERY] = {**proof, "remaining_limit": int(ceiling), "sales": evidence, "layers": register,
                            "accepted_quantity": int(proof["accepted_quantity"] + delta)}
        target[PROOF] = prior[PROOF]
    return True


def track_intake(record, previous, quantity, day, layers):
    previous_records = (previous.provenance.get("source_records") or []) if previous else []
    prior = next((r[GAP] for r in previous_records if r.get(GAP)), {})
    lots = _lots(record.get(PROOF))
    if not lots:
        if prior:
            record[GAP] = {**prior, "verification": "awaiting_refresh", "wb_quantity": int(quantity)}
        return
    accepted, ceiling = coverage(lots)
    sids = sorted(lot["supply_id"] for lot in lots)
    if not prior and previous_records:
        # Upgrade the immediately preceding pre-monitoring balance on first read.
        old = previous_records[0]
        prior_lots = _lots(old.get(PROOF))
        if prior_lots and previous.quantity > coverage(prior_lots)[0]:
            prior = {"first_date": old["snapshot_date"], "peak_quantity": int(previous.quantity),
                     "first_unmatched": int(previous.quantity) - coverage(prior_lots)[0]}
    peak = max(int(quantity), prior.get("peak_quantity", 0))
    if peak > accepted or prior or all(lot["status_id"] == 5 for lot in lots):
        record[GAP] = {**prior, "supply_ids": sids, "first_date": prior.get("first_date", day),
                       "first_unmatched": prior.get("first_unmatched", max(0, peak - accepted)),
                       "confirmed_quantity": accepted, "dispatch_ceiling": ceiling, "wb_quantity": int(quantity),
                       "peak_quantity": peak, "unmatched_quantity": max(0, int(quantity) - accepted),
                       "unreconciled_peak": max(0, peak - accepted), "verification": "awaiting_final_receipts"}
    if all(lot["status_id"] == 5 for lot in lots):
        record["final_intake_layers"] = {sid: layers.get(sid) for sid in sids}


def _inputs(conn, nm, lots, at, staged, runtime_dir, day_now):
    origin = initial_dispatches(conn, nm, lots, at, settling=True)
    if not origin:
        return None
    events = acceptance_events(conn, nm, at, staged)
    if {e["source_id"] for e in events} != {f"{lot['supply_id']}:{nm}" for lot in lots}:
        return None
    layers = {lot["supply_id"]: settled_layer(nm, lot, events) for lot in lots}
    sales = _through_yesterday(runtime_dir, nm, day_now, layers)
    if sales is None:
        return None
    movements, sold, yesterday = sales
    # Check intra-day highs too. A later sale must not 'repair' an unexplained surplus.
    highs = {}
    for day, qty in conn.execute(
            f"SELECT s.snapshot_date,b.quantity FROM {P}warehouse_functional_balances b "
            f"JOIN {P}warehouse_wb_snapshots s USING(version_id) JOIN {P}warehouse_functional_versions v USING(version_id) "
            "WHERE b.warehouse_key='wb' AND b.nm_id=? AND v.status='good' AND v.published_at<=?",
            (nm, at)):
        highs[day] = max(highs.get(day, 0), amount(qty))
    if not _covered_peaks(highs, sold, yesterday, layers):
        return None
    return {**origin, "layers": layers, "sold": sum(sold.get(yesterday, {}).values()),
            "sales": movements, "highs": {d: str(q) for d, q in highs.items()}}


def _restore(conn, line, daily, snapshot, staged, runtime_dir):
    record, = line.provenance["source_records"]
    lots = _lots(record.get(PROOF))
    if not lots or not record.get("final_intake_layers"):
        return line
    accepted, limit = coverage(lots)
    if (accepted != limit or max(line.quantity, record.get(GAP, {}).get("peak_quantity", 0)) > accepted
            or record["snapshot_id"] != snapshot["snapshot_id"]):
        return line
    nm = line.nm_id
    inputs = _inputs(conn, nm, lots, snapshot["fetched_at"], staged, runtime_dir, snapshot["snapshot_date"])
    if not inputs or line.quantity + inputs["sold"] > accepted:
        return line
    layers = inputs["layers"]
    for lot in lots:
        sid = lot["supply_id"]
        current = record["final_intake_layers"][sid]
        if (current["source_revision"] != lot["source_revision"]
                or verified_unit(lot, current)[1] != amount(layers[sid]["unit_cost_rub"])):
            return line
    # Reuse the official periodic WAC. Never average all accepted goods together:
    # stock between receipts may already have been sold.
    first = min(r["business_date"] for r in layers.values())
    day = date.fromisoformat(first)
    end = date.fromisoformat(snapshot["snapshot_date"])
    by_day = {r["as_of_date"]: r for r in daily if r["nm_id"] == nm}
    if day > end:
        return line
    while day <= end:
        key = day.isoformat()
        row = by_day[key]
        p = row["provenance"]
        if (p["snapshot_carried_forward"] or p.get("opening_cost") or p.get("initial_valuation_anchor")
                or (key == first and amount(p["previous_snapshot_quantity"]) != 0)
                or amount(row["wac_rub"]) <= 0
                or amount(row["quantity"]) > sum(r["accepted_quantity"] for r in layers.values()
                                                   if r["business_date"] <= key)):
            return line
        day += timedelta(days=1)
    if amount(row["quantity"]) != line.quantity or row["provenance"]["snapshot_id"] != snapshot["snapshot_id"]:
        return line
    settled = {k: v for k, v in record.items() if k not in (GAP, "missing_cost_reason")}
    # The candidate is not among the committed snapshots read by _inputs yet.
    # Preserve this high for later daily corrections without changing the DB fence.
    highs = dict(inputs["highs"])
    highs[end.isoformat()] = str(max(line.quantity, amount(highs.get(end.isoformat(), 0))))
    settled[RECOVERY] = {"origin_snapshot_id": snapshot["snapshot_id"], "remaining_limit": accepted - inputs["sold"],
                         "inputs_digest": fingerprint(inputs), "daily_fingerprint": row["fingerprint"],
                         "accepted_quantity": accepted, "layers": layers, "sales": inputs["sales"],
                         "highs": highs}
    return replace(line, capital=line.quantity * amount(row["wac_rub"]), cost_covered_quantity=line.quantity,
                   quality="periodic_snapshot_wac", provenance={**line.provenance, "source_records": [settled]})


def restore(conn, lines, daily, snapshot, staged, unmatched, runtime_dir):
    blocked = {row["nm_id"] for row in unmatched}
    result = []
    for line in lines:
        if (line.warehouse_key == "wb" and line.wac is None and line.quantity > 0
                and line.nm_id not in blocked and line.quality == "wb_cost_unavailable"):
            try:
                line = _restore(conn, line, daily, snapshot, staged, runtime_dir)
                if line.wac is None:
                    line = _first_discrepancy(conn, line, snapshot)
            except INVALID:
                pass  # No change to either the physical quantity or its missing cost.
        result.append(line)
    return result


def _first_discrepancy(conn, line, snapshot):
    """Recover the original mismatch even if it predates this monitor."""
    record, = line.provenance["source_records"]
    if GAP not in record or not record[GAP].get("supply_ids"):
        return line
    gap = record[GAP]
    if record.get("final_intake_layers") and conn.execute(
            f"SELECT 1 FROM {P}fbo_forward_cost_effects WHERE nm_id=? AND status='posted' LIMIT 1",
            (line.nm_id,)).fetchone():
        gap = {**gap, "verification": "posted_fee_reconciliation_required"}
        record = {**record, "missing_cost_reason": "fbo_posted_fee_reconciliation_required"}
    if gap.get("first_snapshot_id"):
        return replace(line, provenance={**line.provenance, "source_records": [{**record, GAP: gap}]})
    for qty, raw in conn.execute(
            f"SELECT b.quantity,b.provenance_json FROM {P}warehouse_functional_balances b "
            f"JOIN {P}warehouse_functional_versions v USING(version_id) WHERE b.warehouse_key='wb' "
            "AND b.nm_id=? AND v.status='good' AND v.published_at<=? ORDER BY v.effective_at,v.created_at",
            (line.nm_id, snapshot["fetched_at"])):
        prior, = json.loads(raw)["source_records"]
        old_lots = _lots(prior.get(PROOF))
        if sorted(lot["supply_id"] for lot in old_lots) != gap["supply_ids"]:
            continue
        accepted = coverage(old_lots)[0]
        if amount(qty) > accepted:
            gap = {**gap, "first_date": prior["snapshot_date"], "first_unmatched": int(amount(qty)) - accepted,
                   "first_snapshot_id": prior["snapshot_id"], "peak_quantity": max(int(amount(qty)), gap["peak_quantity"])}
            gap["unreconciled_peak"] = max(0, gap["peak_quantity"] - gap["confirmed_quantity"])
            break
    return replace(line, provenance={**line.provenance, "source_records": [{**record, GAP: gap}]})


def validate_settlements(conn, plan, runtime_dir):
    """Recheck evidence outside the normal warehouse digest under the publication write lock."""
    for line in plan["lines"]:
        for r in line["provenance"].get("source_records", []):
            if RECOVERY in r and r[RECOVERY]["origin_snapshot_id"] == plan["wb_snapshot"]["snapshot_id"]:
                inputs = _inputs(conn, line["nm_id"], _lots(r[PROOF]), r["fetched_at"], plan["new_events"],
                                 runtime_dir, plan["wb_snapshot"]["snapshot_date"])
                if not inputs or fingerprint(inputs) != r[RECOVERY]["inputs_digest"]:
                    from packages.application.warehouse_functional import WarehouseFunctionalError
                    raise WarehouseFunctionalError("FBO settlement evidence changed before publication")
            elif RECOVERY in r:
                saved = r[RECOVERY]
                sales = _through_yesterday(runtime_dir, line["nm_id"], plan["wb_snapshot"]["snapshot_date"],
                                           saved["layers"], saved["sales"])
                if sales is None or sales[0] != saved["sales"]:
                    from packages.application.warehouse_functional import WarehouseFunctionalError
                    raise WarehouseFunctionalError("FBO daily sales changed before publication")
