"""Forward WB receipt valuation. Stock always belongs to the official snapshot.

An unloading notice and the final acceptance describe the same units. Keep a
short register in the immutable warehouse version (including zero balances).
It separates the opening capital from the surviving weight of each receipt.
It is not a second quantity ledger and never changes a closed day.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json

from packages.application.shared_sku_cost_sources import capture_wb_component


REGISTER = "wb_receipt_valuation_v1"
ESTIMATE = "wb_receipt_wac_estimate"


def _units(value):
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    if not number.is_finite() or number < 0 or number != int(number):
        return None
    return int(number)


def receipt_goods(goods):
    """Cap per barcode, then compare ONE target with the SKU-level journal."""
    grouped = defaultdict(list)
    for row in goods:
        grouped[row["nm_id"]].append(row)
    result = []
    for nm, rows in grouped.items():
        counts = [(_units(r["quantity"]), _units(r["accepted_quantity"])) for r in rows]
        seen = set()
        for row, pair in zip(rows, counts):
            barcode = str(row.get("barcode") or "").strip()
            if barcode and (barcode, pair) in seen:
                raise ValueError(f"duplicate WB receipt barcode row for nmId {nm}")
            seen.add((barcode, pair))
        if any(q is None or a is None for q, a in counts):
            result.append({"nm_id": nm, "unconfirmed_quantity": True})
        elif len(rows) == 1:
            result.append(rows[0])
        else:
            result.append({"nm_id": nm, "quantity": sum(q for q, _ in counts),
                           "accepted_quantity": sum(min(q, a) for q, a in counts),
                           "barcode_rows": rows})
    return result


def _instant(value):
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if stamp.tzinfo is not None:
            return stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except ValueError:
        pass
    return ""


def _price_only(event, nm, lots):
    """Only a reprice of an identified, still represented receipt is safe."""
    kind, source, quantity, proof_json = event
    if kind != "wb_final_acceptance" or _units(quantity) != 0:
        return False
    try:
        proof = json.loads(proof_json)
    except (TypeError, ValueError):
        return False
    if not isinstance(proof, dict) or not isinstance(proof.get("supply_id"), str):
        return False
    sid = proof["supply_id"]
    lot = lots.get(sid)
    return bool(lot and lot["closed"] and lot["priced"] and lot["accepted"]
                and source == f"{sid}:{nm}" and proof.get("cost_source_correction") is True
                and _units(proof.get("accepted_quantity_delta")) == 0
                and _units(proof.get("previously_posted_accepted_quantity"))
                == _units(proof.get("cumulative_accepted_quantity")) == lot["accepted"])


def _opening_rows(conn, version, observations, active):
    """Pin the last complete version before the first actual receipt.

    A later FF debit is not a safe anchor. Several SKUs of one supply share
    the same read. A price revision can be recovered from the corresponding
    live lot. A movement, fee, or untracked correction remains a hard fence.
    """
    by_version = defaultdict(list)
    anchors = {}
    for nm, lots in observations.items():
        stamps = [_instant(lot["fact_at"]) for lot in lots.values() if not lot.get("supplement")]
        start = min(stamps, default="")
        if start and start not in anchors:
            anchors[start] = conn.execute(
                "SELECT v.version_id,v.business_effective_date FROM sheet_vitrina_v1_warehouse_wb_snapshots s "
                "JOIN sheet_vitrina_v1_warehouse_functional_versions v USING(version_id) "
                "WHERE v.status='good' AND julianday(s.fetched_at)<julianday(?) AND v.rowid<=(SELECT rowid FROM "
                "sheet_vitrina_v1_warehouse_functional_versions WHERE version_id=?) "
                "ORDER BY s.fetched_at DESC,v.rowid DESC LIMIT 1", (start, version)).fetchone()
        elif not start and start not in anchors:
            anchors[start] = conn.execute(
                "SELECT version_id,business_effective_date FROM sheet_vitrina_v1_warehouse_functional_versions "
                "WHERE version_id=? AND status='good'", (version,)).fetchone()
        if anchors[start]:
            by_version[tuple(anchors[start])].append(nm)
    openings = {}
    for (key, day), ids in by_version.items():
        proof = capture_wb_component(None, day=day, nm_ids=ids, version_id=key, connection=conn)
        for row in proof["rows"]:
            nm = row["nm_id"]
            if row["status"] != "available":
                continue
            if key != version:
                events = conn.execute(
                    "SELECT e.event_type,e.source_id,e.quantity,e.provenance_json "
                    "FROM sheet_vitrina_v1_warehouse_functional_events e "
                    "JOIN sheet_vitrina_v1_warehouse_functional_versions v USING(version_id) "
                    "WHERE e.nm_id=? AND v.rowid>(SELECT rowid FROM sheet_vitrina_v1_warehouse_functional_versions "
                    "WHERE version_id=?)", (nm, key))
                tracked = active.get(str(nm), {}).get("lots", {})
                if any(not _price_only(event, nm, tracked) for event in events):
                    continue
            openings[nm] = {"version": key, "quantity": row["quantity"], "capital": row["capital_rub"],
                            "quality": row["quality"], "snapshot": proof["source"]["snapshot_id"]}
    return openings


def _opening_state(opening):
    return {"opening": opening, "quantity": opening["quantity"], "observed": opening["quantity"],
            "capital": opening["capital"], "lots": {},
            "uncertain": opening["quality"] == ESTIMATE}


def _scale(state, target):
    """An observed withdrawal removes the same fraction of every WAC layer."""
    quantity = Decimal(state["quantity"])
    ratio = Decimal(target) / quantity
    state["capital"] = str(Decimal(state["capital"]) * ratio)
    if state.get("fees") and state["observed"]:
        state["fees"] = str(Decimal(state["fees"]) * target / state["observed"])
    if growth := state.get("growth"):
        parts = _growth_parts(growth)
        for part in parts:
            for key in ("capital", "weight"):
                if part[key] is not None:
                    part[key] = str(Decimal(part[key]) * ratio)
                elif not target:
                    part[key] = "0"
        _store_growth(state, parts, growth.get("pending", ()))
    for row in state["lots"].values():
        row["weight"] = str(Decimal(row["weight"]) * ratio)
    state["quantity"] = Decimal(target)


def _price(state):
    if state.get("growth", {}).get("capital", "0") is None:
        return None
    capital = Decimal(state["capital"])
    known = state["quantity"]
    for lot in state["lots"].values():
        if not lot["unit"]:
            known -= Decimal(lot["weight"])
        else:
            capital += Decimal(lot["weight"]) * Decimal(lot["unit"])
    # A price-less confirmation may lead a still unchanged snapshot.
    # Never add its units to the denominator without the capital.
    if known != state["quantity"] and known != state["observed"]:
        return None
    return capital / known if known > 0 and capital > 0 else None


def _reclassified_weight(layers, observations):
    # A reduction of a matched supplement is authorized by an ordinary
    # increase in this same publication. The sold share must not reappear.
    sold, increase = Decimal(0), 0
    for sid, obs in observations.items():
        if obs["accepted"] is None:
            continue
        prior = layers.get(sid, {"accepted": 0, "weight": "0"})
        delta = obs["accepted"] - prior["accepted"]
        if not obs.get("supplement"):
            increase += max(delta, 0)
        elif delta < 0:
            sold += -delta * (prior["accepted"] - Decimal(prior["weight"])) / prior["accepted"]
    return min(sold / increase, Decimal(1)) if increase else Decimal(0)


def advance(state, observations, quantity, *, stamp=None):
    """Apply cumulative receipt changes once, irrespective of closing order.

    The official count can lead or lag the receipt. While the two disagree
    the reference pool stays distinct from the physical count. If an exit
    and an intake straddle one sample their order cannot be inferred. The
    periodic price is then explicitly a management estimate.
    """
    layers = state["lots"]
    state["quantity"] = Decimal(state["quantity"])
    before = state["quantity"]
    old = int(state["observed"])
    quantity = int(quantity)
    # If an old balance vanishes in the same sample as a new acceptance,
    # the zero cannot prove that the new units already appeared and sold.
    if not quantity and old and before and any(
            (o["accepted"] or 0) > layers.get(sid, {}).get("accepted", 0)
            for sid, o in observations.items()):
        _scale(state, 0)
        old = 0
        before = Decimal(0)
    revised = False
    sold_share = _reclassified_weight(layers, observations)
    for sid, obs in sorted(observations.items()):
        if obs["accepted"] is None:
            continue
        prior = layers.get(sid, {"accepted": 0, "weight": "0"})
        delta = obs["accepted"] - prior["accepted"]
        weight = Decimal(prior["weight"])
        if delta < 0:
            # A revision can remove only this receipt's retained part.
            if weight != prior["accepted"] and not obs.get("supplement"):
                state["uncertain"] = True
            delta = -weight if not obs["accepted"] else weight * delta / prior["accepted"]
        elif sold_share and not obs.get("supplement"):
            delta *= 1 - sold_share
        elif (delta and prior.get("closed") and obs["closed"] and prior["accepted"]
              and weight < prior["accepted"] and quantity - old != delta):
            # A corrected closed receipt is not a new unloading. Restore
            # only its unsold share unless we see the entire new increment.
            delta = weight * delta / prior["accepted"]
            state["uncertain"] = True
        revised |= bool(delta)
        state["quantity"] += delta
        # If a previously evidenced unit is temporarily unavailable, it
        # still values the same accepted part provisionally. Never extend
        # this fallback to a new quantity.
        unit = obs["unit"] or (prior.get("unit") if prior["accepted"] == obs["accepted"] else None)
        layers[sid] = {"accepted": obs["accepted"], "weight": str(weight + delta),
                       "unit": unit, "closed": obs["closed"],
                       "revision": obs["revision"], "priced": obs["priced"]}
    if quantity < old and state["quantity"] > 0:
        if not revised and before == old:
            _scale(state, quantity)
        elif quantity < state["quantity"]:
            state["uncertain"] = True
            _scale(state, quantity)
    if revised and before != old and quantity != state["quantity"]:
        state["uncertain"] = True
    if quantity == 0 and not state["quantity"]:
        state["uncertain"] = False
    state["observed"] = quantity
    # A coefficient can be fractional after a correction to a partially
    # depleted layer. Serialize it as a decimal, never a float.
    unit = _price(state)
    state["quantity"] = str(state["quantity"])
    complete = all(not lot["accepted"] or (lot["closed"] and lot["priced"]) for lot in layers.values())
    reasons = []
    if any(not row["closed"] for sid, row in layers.items() if sid not in observations) or any(
            o["accepted"] is None for o in observations.values()):
        reasons.append("receipt_evidence_incomplete")
    if not complete:
        reasons.append("receipt_not_final")
    if Decimal(state["quantity"]) != quantity:
        reasons.append("receipt_snapshot_difference")
    if state["uncertain"]:
        reasons.append("receipt_movement_order_unknown")
    # A leading snapshot does not prove a new receipt. Only offer an
    # estimate for a uniquely bounded, priced pending part. Never persist
    # that inferred weight alongside the future cumulative acceptance.
    excess = quantity - Decimal(state["quantity"])
    pending = [o for o in observations.values() if not o["closed"]]
    provisional = unit
    if excess > 0 and pending:
        if len(pending) == 1 and pending[0]["unit"] and pending[0].get("packed") is not None and (
                excess <= pending[0]["packed"] - pending[0]["accepted"]):
            if unit or not Decimal(state["quantity"]):
                provisional = Decimal(pending[0]["unit"])
                unit = ((unit or 0) * Decimal(state["quantity"]) + excess * provisional) / quantity
        elif any(not o["unit"] for o in pending):
            unit = provisional = None
    state.pop("leading", None)
    if stamp and excess > 0 and _units(excess):
        # Keep the component before fees, outside the accepted quantities.
        state["leading"] = {"at": stamp, "gross": int(excess),
                            "unit": str(provisional) if provisional else None}
    if unit and quantity:
        unit += Decimal(state.get("fees", "0")) / quantity
        if unit <= 0:
            unit = None
    if quantity and unit is None:
        reasons.append("receipt_price_missing")
    return unit, reasons


def _base(conn, version):
    # A targeted supplier-only replay copies WB unchanged and links its base.
    seen = set()
    while version not in seen:
        seen.add(version)
        row = conn.execute("SELECT version_kind,source_watermarks_json "
                           "FROM sheet_vitrina_v1_warehouse_functional_versions "
                           "WHERE version_id=? AND status='good'", (version,)).fetchone()
        if row is None:
            break
        marks = json.loads(row[1])
        if row[0] != "targeted_supplier_replay":
            return version, marks.get(REGISTER, {})
        version = marks.get("base_version_id")
    raise ValueError("wb_receipt_base_version_missing")


def _quantity(snapshot, item, nm):
    # Missing rows are not proof of zero, nor is a partially delivered page.
    keys = ("quantity", "in_way_to_client", "in_way_from_client")
    parts = [_units(item.get(k)) for k in keys] if item else []
    if (not snapshot["pagination_complete"] or not parts or None in parts
            or (nm not in snapshot["requested_nm_ids"] and str(nm) not in snapshot["requested_nm_ids"])
            or sum(parts) != _units(item.get("wb_contour_quantity"))):
        raise ValueError("wb_receipt_snapshot_scope_missing")
    return sum(parts)


def _supplements(events, active, wanted):
    untracked = set()
    for event in events:
        if event["event_type"] != "wb_doprinato_forward":
            continue
        nm = event["nm_id"]
        sid = "additional:" + event["source_id"]
        prior = active.get(str(nm), {}).get("lots", {}).get(sid, {})
        count = prior.get("accepted", 0)
        target = count + int(Decimal(event["quantity"]))
        if target < 0:
            # A legacy supplement was already carried by the opening WAC.
            # Its removal and its replacement stay together in the journal.
            untracked.add(nm)
            continue
        capital = count * Decimal(prior.get("unit", "0")) + Decimal(event["capital_rub"])
        wanted[nm][sid] = {
            "accepted": target, "supplement": True, "revision": event["source_fingerprint"],
            "unit": str(capital / target) if target else prior["unit"],
            "closed": True, "priced": True,
        }
    for nm in untracked:
        active.pop(str(nm), None)
        wanted.pop(nm, None)


def _growth_parts(growth):
    # A single increase (also the original register format) needs no array.
    if not growth:
        return []
    return growth.get("parts") or [{k: v for k, v in growth.items() if k != "pending"}]


def _store_growth(state, parts, pending):
    if not parts:
        state.pop("growth", None)
        return
    if len(parts) == 1:
        growth = parts[0]
    else:
        growth = {"start": parts[0]["start"], "end": parts[-1]["end"], "parts": parts,
                  "gross": sum(p["gross"] for p in parts),
                  "weight": str(sum(Decimal(p["weight"]) for p in parts)),
                  "capital": (str(sum(Decimal(p["capital"]) for p in parts))
                              if all(p["capital"] is not None for p in parts) else None)}
    if pending:
        growth["pending"] = sorted(pending)
    state["growth"] = growth


def _record_growth(state, added, price, stamp):
    # This temporary amount is part of the opening capital, not a second
    # receipt. Keep its remaining weight in case a movement prevents use of
    # the snapshot preceding the late document.
    growth = state.get("growth", {})
    parts = _growth_parts(growth)
    capital = added * price if price is not None else None
    parts.append({"start": stamp, "end": stamp, "gross": added,
                  "weight": str(added), "capital": str(capital) if capital is not None else None})
    _store_growth(state, parts, growth.get("pending", ()))
    if capital is not None:
        state["capital"] = str(Decimal(state["capital"]) + capital)


def _before_withdrawal(state):
    """A leading snapshot must participate in the next withdrawal in full.

    A partial acceptance can leave some observed units outside the model.
    Retain just the provisional capital previously attributed to those units
    so that a later confirmation replaces their surviving share.
    """
    leading = state.pop("leading")
    price = Decimal(leading["unit"]) if leading["unit"] else None
    _record_growth(state, leading["gross"], price, leading["at"])
    state["growth"]["pending"] = sorted(sid for sid, lot in state["lots"].items() if not lot["closed"])
    state.update(quantity=str(state["observed"]), uncertain=True)


def _replace_growth(state, growth, receipts):
    """A movement intervened. Keep today's quantities, expenses and prices.

    Only the surviving part of the provisional increase can be attributed
    to a late receipt. A match based on quantities alone stays provisional.
    """
    parts = _growth_parts(growth)
    for sid, obs in sorted(receipts.items(), key=lambda pair: (_instant(pair[1]["fact_at"]), pair[0])):
        prior = state["lots"].get(sid, {"accepted": 0, "weight": "0"})
        accepted, weight = prior["accepted"], Decimal(prior["weight"])
        stamp = _instant(obs["fact_at"])
        # Withdrawals between snapshots affect only the earlier increases.
        # Match the earliest eligible units, carrying their own survival
        # ratio through partial notices and through later withdrawals.
        for part in parts:
            if accepted >= (obs["accepted"] or 0):
                break
            if not part["gross"] or stamp > part["end"]:
                continue
            covered = min(part["gross"], obs["accepted"] - accepted)
            retained = Decimal(part["weight"]) * covered / part["gross"]
            if part["capital"] is not None:
                capital = Decimal(part["capital"]) * covered / part["gross"]
                part["capital"] = str(Decimal(part["capital"]) - capital)
                state["capital"] = str(Decimal(state["capital"]) - capital)
            weight += retained
            accepted += covered
            part["gross"] -= covered
            part["weight"] = str(Decimal(part["weight"]) - retained)
        if accepted > prior["accepted"]:
            state["lots"][sid] = {"accepted": accepted, "weight": str(weight), "closed": False}
    pending = set(growth.get("pending", ())).difference(receipts)
    pending.update(sid for sid, obs in receipts.items() if not obs["closed"])
    _store_growth(state, [p for p in parts if p["gross"]], pending)
    state["uncertain"] = True


def _price_revisions(state, nm, lots, changed):
    """Keep the cumulative ledger distinct from the surviving stock effect."""
    for sid in lots:
        event = changed.get((nm, sid))
        if not event:
            continue
        proof = event["provenance"]
        posted = int(Decimal(proof["previously_posted_accepted_quantity"]))
        if not posted:
            continue
        prior = state["lots"].get(sid)
        if prior is None:
            # A prior journal entry absent from this generation cannot
            # contribute all of its original quantity a second time. A
            # verified zero at the start proves the old pool was exhausted.
            if state["opening"]["quantity"]:
                state["uncertain"] = True
            prior = {"accepted": posted, "weight": "0", "closed": True}
            state["lots"][sid] = prior
        if not Decimal(event["quantity"]) and prior["accepted"] == posted:
            retained = Decimal(prior["weight"]) / posted
            proof["current_pool_retained_ratio"] = str(retained)
            proof["current_pool_capital_delta_rub"] = str(Decimal(event["capital_rub"]) * retained)


def calculate(conn, capture, previous, observations, items, events, seeds):
    """Prepare forward-only WB prices while leaving the journal untouched."""
    version = capture.get("base_active_version_id")
    if not version:
        return {}
    version, active = _base(conn, version)
    changed = {(e["nm_id"], e["provenance"]["supply_id"]): e for e in events
               if e["event_type"] == "wb_final_acceptance"}
    wanted = defaultdict(dict)
    for nm, lots in observations.items():
        for sid, obs in lots.items():
            if obs["watch"] or (nm, sid) in changed:
                wanted[nm][sid] = obs
    _supplements(events, active, wanted)
    # Two deliveries can already be visible before the first receipt for a
    # SKU arrives. Record the increase from a verified opening as soon as
    # it appears, without changing the ordinary published carry price.
    unseen = {}
    for nm, item in items.items():
        if str(nm) in active or nm in wanted:
            continue
        prior = previous.get(("wb", nm))
        if (prior and prior.wac is None) or (not prior and nm not in seeds):
            continue
        quantity = _units(item.get("wb_contour_quantity"))
        if quantity and quantity > (prior.quantity if prior else 0):
            unseen[nm] = {}
    for nm, opening in _opening_rows(conn, version, unseen, active).items():
        active[str(nm)] = {**_opening_state(opening), "settled": True}
    saved, decisions = {}, {}
    # Historical price-only corrections are not arrival dates. In particular
    # they must not predate the explicit zero preceding a new receipt.
    revisions = {pair for pair, event in changed.items()
                 if not Decimal(event["quantity"])
                 and Decimal(event["provenance"]["previously_posted_accepted_quantity"]) > 0}
    anchors = {nm: {sid: obs for sid, obs in lots.items() if (nm, sid) not in revisions}
               for nm, lots in wanted.items() if str(nm) not in active}
    undated = set()
    overlapping = {}
    for key, state in active.items():
        nm = int(key)
        if state.get("settled") and not wanted.get(nm):
            # Withdrawals reduce every retained receipt. A confirmed
            # physical zero exhausts the whole settled pool.
            qty = _quantity(capture["wb_snapshot"], items.get(nm), nm)
            if qty:
                if qty < state["observed"]:
                    _scale(state, qty)
                elif qty > state["observed"]:
                    prior = previous.get(("wb", nm))
                    price = prior.wac if prior else seeds[nm].wb_unit_cost
                    if price is None:
                        continue
                    _record_growth(state, qty - state["observed"], price,
                                   _instant(capture["wb_snapshot"]["fetched_at"]))
                state.update(quantity=str(qty), observed=qty)
                saved[key] = state
            continue
        if state.get("leading") and _quantity(capture["wb_snapshot"], items.get(nm), nm) < state["observed"]:
            _before_withdrawal(state)
        fresh = {sid: obs for sid, obs in wanted.get(nm, {}).items()
                 if sid not in state["lots"] and not obs.get("supplement") and (nm, sid) not in revisions}
        if fresh and state.get("growth"):
            # An open partial receipt may coexist with an unrelated, older
            # increase whose document has not yet arrived.
            growth = state["growth"]
            # A snapshot may already have incorporated this newly reported
            # receipt. Recover the *composition* before it, not a blended
            # opening price which would erase every older receipt's share.
            stamps = [_instant(o["fact_at"]) for o in fresh.values()]
            if not all(stamps):
                # A calendar date alone cannot determine the order. If
                # today's delta cannot be the full arrival, tentatively use
                # the last proven balance before the unassigned increases.
                increase = _quantity(capture["wb_snapshot"], items.get(nm), nm) - state["observed"]
                if sum(o["accepted"] or 0 for o in fresh.values()) > max(0, increase):
                    anchors[nm] = {"growth": {"fact_at": growth["start"]}}
                    undated.add(nm)
                    overlapping[nm] = fresh
            elif min(stamps) <= growth["end"]:
                eligible = {sid: o for sid, o in fresh.items() if _instant(o["fact_at"]) <= growth["end"]}
                anchors[nm] = overlapping[nm] = eligible
        if (fresh and state["observed"] and Decimal(state["quantity"]) > state["observed"]
                and all(lot["closed"] and lot["priced"] for lot in state["lots"].values())):
            # A snapshot catching up with both receipts is not a withdrawal
            # between the two. Scale only if the old shortfall persists.
            incoming = sum(o["accepted"] or 0 for o in fresh.values())
            observed = _quantity(capture["wb_snapshot"], items.get(nm), nm)
            if incoming and observed <= state["observed"] + incoming:
                _scale(state, state["observed"])
                state["uncertain"] = True
        for sid in state["lots"]:
            if sid in observations.get(nm, {}):
                wanted[nm][sid] = observations[nm][sid]
        wanted.setdefault(nm, {})
    openings = _opening_rows(conn, version, anchors, active)
    saved_registers = {}
    for nm, lots in wanted.items():
        quantity = _quantity(capture["wb_snapshot"], items.get(nm), nm)
        line = previous.get(("wb", nm))
        state = active.get(str(nm))
        opening = openings.get(nm)
        if state and opening and opening["version"] != version:
            key = opening["version"]
            if key not in saved_registers:
                saved_registers[key] = _base(conn, key)[1]
            earlier = saved_registers[key].get(str(nm))
            if earlier is None and state["opening"] == opening:
                earlier = {**_opening_state(opening), "settled": True}
            # Comparing receipt weights alone misses a withdrawal when
            # neither version has identified lots yet. Only pure growth
            # can be rewound to the pre-receipt composition.
            if (earlier and earlier.get("settled") and earlier["opening"] == state["opening"]
                    and quantity >= state["observed"]
                    and Decimal(state["quantity"]) - Decimal(earlier["quantity"])
                    == state["growth"]["gross"] - earlier.get("growth", {}).get("gross", 0)
                    and earlier["lots"].keys() == state["lots"].keys()
                    and all(lot["accepted"] == state["lots"][sid]["accepted"]
                            and Decimal(lot["weight"]) == Decimal(state["lots"][sid]["weight"])
                            for sid, lot in earlier["lots"].items())):
                # The earlier capital may itself include a previous delivery
                # still awaiting confirmation. Keep its unmatched share and
                # the latest verified prices of the identified receipts.
                state.update({field: earlier[field] for field in ("capital", "quantity", "observed")})
                state.pop("growth", None)
                if "growth" in earlier:
                    state["growth"] = earlier["growth"]
                overlapping.pop(nm, None)
        if state and state.get("growth"):
            # Match new documents and increments of earlier partial receipts
            # together so the same share cannot be used twice in one sync.
            pending = {sid: lots[sid] for sid in state["growth"].get("pending", ()) if sid in lots}
            candidates = {**pending, **overlapping.get(nm, {})}
            if candidates:
                _replace_growth(state, state.pop("growth"), candidates)
        if nm in undated:
            state["uncertain"] = True
        if state is None:
            # Keep the stricter dedicated initial-intake proof for an unknown
            # existing balance or a first FBO with no approved opening seed.
            if (line and line.wac is None) or (not line and nm not in seeds):
                continue
            revision = any(Decimal(changed[nm, sid]["provenance"]["previously_posted_accepted_quantity"]) > 0
                           for sid in lots if (nm, sid) in changed)
            if not opening or (revision and opening["quantity"]):
                # A previous price cannot be used as a weight if the opening
                # may already contain these receipts.
                keep = line and (line.quantity == quantity or all(v["unit"] for v in lots.values()))
                decisions[nm] = line.wac if keep else None, {"reasons": ["receipt_opening_unproved"]}
                continue
            if any(not _instant(obs.get("fact_at")) for obs in anchors[nm].values()):
                # An undated, delayed source can only use a matching new
                # increase. Otherwise the old weight would be counted twice.
                if sum(obs["accepted"] or 0 for obs in anchors[nm].values()) != quantity - opening["quantity"]:
                    keep = line and (line.quantity == quantity or all(x["unit"] for x in lots.values()))
                    decisions[nm] = line.wac if keep else None, {"reasons": ["receipt_start_unknown"]}
                    continue
            state = _opening_state(opening)
        _price_revisions(state, nm, lots, changed)
        unit, reasons = advance(state, lots, quantity, stamp=_instant(capture["wb_snapshot"]["fetched_at"]))
        evidence = {"opening_version": state["opening"]["version"], "model_quantity": state["quantity"],
                    "official_quantity": quantity, "reasons": reasons, "lots": state["lots"]}
        decisions[nm] = unit, evidence
        state["settled"] = not reasons or reasons == ["receipt_movement_order_unknown"]
        if quantity or not state["settled"]:
            saved[str(nm)] = state
    if saved:
        capture["watermarks"][REGISTER] = saved
    return decisions


def record_fees(watermarks, updates):
    """A late expense is applied by its owner after the receipt calculation."""
    for effect in updates:
        state = watermarks.get(REGISTER, {}).get(str(effect["nm_id"]))
        if state is not None and effect["status"] == "posted":
            saved = json.loads(effect["snapshot_json"])
            # This amount was applied to the *official* pool. Multiplying
            # its unit delta by the model quantity would change the invoice
            # whenever the confirmation and snapshot are out of sync.
            delta = Decimal(saved["after_capital_rub"]) - Decimal(saved["before_capital_rub"])
            state["fees"] = str(Decimal(state.get("fees", "0")) + delta)
