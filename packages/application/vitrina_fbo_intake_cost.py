"""Management-only valuation of initial WB stock from verified FBO dispatches."""

from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
import json
import zlib

from packages.application.fbs_inventory_presentation import COST, SOURCE
from packages.application.fbs_snapshot_cost import fingerprint
from packages.application.ready_publication import readonly

TOTAL = "TOTAL|total_" + COST
FIRST_DAY = "2026-12-09"
PROOF = "vitrina_initial_fbo_intake_v1"
RECHECK = "vitrina_fbo_recheck_dispatches"
BALANCES = "sheet_vitrina_v1_warehouse_functional_balances"


# The old warehouse schema retained only the unfinished quantity in transit.
# These content hashes bind the six independently reconciled pre-release rows
# (both historical days and their published revisions). Old generic transit
# balances cannot establish that another fully unloaded lot did not exist.
REVIEWED_TRANSIT_ROWS = frozenset({
    "sha256:498dfa55d40276e3f7856a95662a1454df7964bd6bbec336a22818d46d25a3b0",
    "sha256:babef710c3b8b8db101c6e9933f5052a66c8d3d3747030697612cd485883efd9",
    "sha256:9722923cd44e823621d7868cb257246f8bc50951dce3e15935f18e2f631ecaff",
    "sha256:304a3eadb866755069321c451c207d37b6f56dbb7efa3d0594059e7674c5f20b",
    "sha256:ed6afd49ff2a018c2a27d1a1b01064eeae30a1d4c6096c04bc0a127afa538168",
    "sha256:3df217eb31c401760a04c482cc78e8d704f7227182b71b574069566cf6b03a7b",
})


def capture_list_receipt(conn):
    """Read the latest list run and its complete active slice in the warehouse capture transaction."""
    from packages.application.wb_supplies import UNFILTERED_COMPLETE_LIST
    runs = "sheet_vitrina_v1_wb_supplies_sync_runs"
    lifecycle = "sheet_vitrina_v1_ff_stock_wb_supply_lifecycle"
    if conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN (?,?)",
                    (runs, lifecycle)).fetchone()[0] != 2:
        return None
    run = conn.execute(f"SELECT * FROM {runs} ORDER BY started_at DESC,run_id DESC LIMIT 1").fetchone()
    if (not run or run["mode"] != "incremental_refresh" or run["status"] != "success"
            or run["phase"] != "completed" or run["failed_enrich"] != 0 or run["may_have_more"] != 0
            or run["offset"] != 0 or run["pages_fetched"] != 1 or not 0 < run["raw_fetched"] < run["run_limit"]
            or not run["completed_at"] or run["last_error"]):
        return None
    try:
        logs = json.loads(run["logs_json"] or "[]")
        if {"at": run["completed_at"], "message": UNFILTERED_COMPLETE_LIST} not in logs:
            return None
    except (TypeError, ValueError):
        return None
    observation = run["run_id"] + ":complete-active-slice"
    ids = [row[0] for row in conn.execute(
        f"SELECT supply_id FROM {lifecycle} WHERE last_observation_id=? AND last_observation_at=? "
        "AND last_seen_complete_snapshot_at=? AND lifecycle_state='active_seen' ORDER BY supply_id",
        (observation, run["started_at"], run["started_at"]))]
    return {"observation_id": observation, "started_at": run["started_at"],
            "completed_at": run["completed_at"], "active_supply_ids": ids}


def _closed_other_goods(raw, record, goods):
    """Verify a sealed final manifest when a later refresh of an unrelated old supply failed."""
    from packages.application.wb_goods_identity import goods_hash
    listing = json.loads(raw["raw_list_json"])
    detail = json.loads(raw["raw_detail_json"])
    if (not goods or str(listing.get("supplyID") or "") != str(record["wb_supply_id"])
            or listing.get("statusID") != 5 or detail.get("statusID") != 5
            or not listing.get("updatedDate") or listing["updatedDate"] != detail.get("updatedDate")
            or datetime.fromisoformat(listing["updatedDate"]) > datetime.fromisoformat(raw["last_enriched_at"])
            or any(goods_hash(payload) != raw.get(key) for payload, key in (
                (listing, "raw_list_hash"), (detail, "raw_detail_hash"), (record["raw_goods"], "raw_goods_hash")))):
        return False
    packed = [Decimal(str(g["quantity"])) for g in goods]
    accepted = [Decimal(str(g["accepted_quantity"])) for g in goods]
    return (all(q.is_finite() and q == int(q) and q > 0 for q in packed)
            and packed == accepted and sum(packed) == detail.get("quantity") == detail.get("acceptedQuantity"))


def _fresh_goods(raw, latest_sync, snapshot_at):
    if (raw.get("enrichment_status") != "ok" or raw.get("enrichment_error")
            or not latest_sync or raw.get("last_list_synced_at") != latest_sync):
        return False
    enriched = datetime.fromisoformat(raw["last_enriched_at"])
    listed = datetime.fromisoformat(latest_sync)
    captured = datetime.fromisoformat(snapshot_at)
    return listed <= enriched <= captured and captured - listed <= timedelta(hours=3)


# The pre-upgrade physical rows did not carry intake evidence. These five
# digests bind the reconciled Dec 11–13 WB source AND the entire same-version
# transit slice, including both independent dispatches on the last day.
REVIEWED_PHYSICAL_ROWS = frozenset({
    "sha256:f3d3af1d771d3cdbbe89f41d7170a5fbbef82cc31897ce3cb291c9ba0921df57",
    "sha256:861ad4d07102cf59e2fc813ca6c1e4c558b426b1af9176e9bc1ffac3fb0a3daa",
    "sha256:befb07ef1166b61662b9a8d2af1ad71a025ba7dccec67216f683cb18a2621403",
    "sha256:158b8c8efbb90bb9a878e004f00d8181033a08a31bbdc5f775f8a3614bdc4c44",
    "sha256:d773fbc5ac316ef20d4d97c6cac6ab233c8f96d401577a9c5f9f3e33c12511ce",
})
INTAKE_REASONS = {"initial_wb_fbo_source_unresolved", "initial_physical_wb_cost_unproved"}


def _reviewed_lots(version, nm, record, lines):
    if (record.get("missing_cost_reason") == "initial_wb_fbo_source_unresolved"
            and len(lines) == 1 and fingerprint([version, nm, lines[0]]) in REVIEWED_TRANSIT_ROWS):
        return lines
    if fingerprint([version, nm, record, lines]) in REVIEWED_PHYSICAL_ROWS:
        return lines
    return []


def _lots(proof):
    # Accept the original single-lot shape and the new complete set.
    return proof.get("lots", [proof]) if proof else []


def _previous_lots(nm, capture, previous, transit):
    records = previous.get("source_records", [])
    if len(records) != 1 or (records[0].get("missing_cost_reason") not in INTAKE_REASONS
                             and "initial_fbo_settlement" not in records[0]):
        return {}
    record = records[0]
    lots = (_lots(record[PROOF]) if PROOF in record else
            _reviewed_lots(capture.get("base_active_version_id"), nm, record, transit.get("source_records", [])))
    if record.get(PROOF) is None and RECHECK in record:
        lots = record[RECHECK]
    return {lot["supply_id"]: lot for lot in lots}


def _confirmed_lot(nm, lot, prior, posted, events):
    """A closing intake must continue a known dispatch and reconcile with actual warehouse receipts."""
    sid = lot["supply_id"]
    if not prior or prior.get("status_id") not in (4, 5):
        return False
    key = (f"{sid}:{nm}", nm)
    quantity = posted.get(key, {}).get("quantity", Decimal(0))
    for event in events:
        if (event.get("event_type") == "wb_final_acceptance"
                and (event["source_id"], event["nm_id"]) == key):
            quantity += Decimal(event["quantity"])
    return quantity == Decimal(lot["accepted_quantity"])


def _dispatch_price(line, replayed):
    """Require the verified ledger line, retaining price digits lost in the capital/quantity ratio."""
    from packages.application.warehouse_functional import _ff_ledger_line_cost_snapshot
    snapshot = _ff_ledger_line_cost_snapshot(line)
    if not snapshot or snapshot["unit_cost_rub"] != replayed:
        return None
    raw = line.get("raw") or json.loads(line["raw_json"])
    price = Decimal(str(raw["cost_snapshot"]["unit_cost_rub"]))
    return price if price.is_finite() and price > 0 else None


def intake_provenance(nm_id, capture, frozen_costs, *, previous, transit, posted, events):
    """Keep a previously observed dispatch constraint through a failed refresh, never a display price."""
    witness = intake_witness(nm_id, capture, frozen_costs, previous=previous, transit=transit,
                             posted=posted, events=events)
    result = {PROOF: witness}
    if witness is None and previous:
        try:
            prior = _previous_lots(nm_id, capture, previous, transit or {})
            if prior:
                result[RECHECK] = list(prior.values())
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
    return result


def intake_witness(nm_id, capture, frozen_costs, *, previous=None, transit=None, posted=None, events=()):
    """Capture the full initial intake set, never a selection by best-fit quantity."""
    from packages.application.warehouse_stocks import _is_doprinato, _normalized_wb_record, _validated_wb_goods
    from packages.application.warehouse_functional import _supply_revision
    lots = {}
    try:
        latest_sync = capture["watermarks"]["wb_supplies"]["max"]
        fetched = capture["wb_snapshot"]["fetched_at"]
        receipt = capture.get("vitrina_fbo_list_receipt")
        if (not receipt or latest_sync != receipt["started_at"]
                or not datetime.fromisoformat(latest_sync) <= datetime.fromisoformat(receipt["completed_at"])
                <= datetime.fromisoformat(fetched)
                or datetime.fromisoformat(fetched) - datetime.fromisoformat(latest_sync) > timedelta(hours=3)):
            return None
        active = set(receipt["active_supply_ids"])
        if not active.issubset({str(row.get("supply_id") or "") for row in capture["wb_supplies"]}):
            return None
        prior = _previous_lots(nm_id, capture, previous or {}, transit or {})
        # A new delivery cannot retroactively price an existing unknown opening.
        if previous is not None and not prior:
            return None
        for raw in capture["wb_supplies"]:
            record = _normalized_wb_record(raw)
            status = int(record.get("status_id") or 0)
            if status not in (3, 4, 5, 6):
                continue
            if status != 5 and not _fresh_goods(raw, latest_sync, fetched):
                return None
            if status in (3, 4) and record["supply_id"] not in active:
                return None
            goods = _validated_wb_goods(record)
            lines = [g for g in goods if g["nm_id"] == nm_id]
            if status == 5 and (raw.get("enrichment_status") != "ok" or raw.get("enrichment_error")):
                if lines or not _closed_other_goods(raw, record, goods):
                    return None
            if not lines:
                continue
            if _is_doprinato(record) or int(raw["status_id"]) != status:
                return None
            counts = [(Decimal(str(g["accepted_quantity"])), Decimal(str(g["quantity"]))) for g in lines]
            if any(not a.is_finite() or not p.is_finite() or a != int(a) or p != int(p)
                   or not 0 <= a <= p for a, p in counts):
                return None
            accepted = sum(a for a, _ in counts)
            if not accepted:
                continue
            supply = str(record.get("wb_supply_id") or "")
            if (not supply or supply in lots or status not in (4, 5)
                    or str(record["supply_id"]) != supply):
                return None
            wac = frozen_costs.get((supply, nm_id))
            if wac is None or not wac.is_finite() or wac <= 0:
                return None
            lot = {"supply_id": supply, "status_id": status, "accepted_quantity": str(accepted),
                   "packed_quantity": str(sum(p for _, p in counts)), "ff_wac_at_ledger_debit_rub": str(wac),
                   "source_revision": _supply_revision(raw), "observed_at": raw["last_enriched_at"],
                   "list_observation_id": receipt["observation_id"]}
            old = prior.get(supply)
            if status == 5:
                if supply in active or not _confirmed_lot(nm_id, lot, old, posted or {}, events):
                    return None
                # A sealed manifest can stop refreshing once it leaves the active slice.
                if not _fresh_goods(raw, latest_sync, fetched) and not (
                        old["status_id"] == 5 and old["source_revision"] == lot["source_revision"]
                        and old["observed_at"] == lot["observed_at"]):
                    return None
                lot["closed_dispatch_verified"] = True
            elif old and old["status_id"] == 5:
                return None
            relevant_ops = {op["operation_id"]: op for op in capture["ff_operations"]
                            if op.get("source_type") in ("wb_supply", "wb_supply_targeted_reconciliation")
                            and str(op.get("source_object_id")) == supply}
            lines = [line for line in capture["ff_lines"] if line["operation_id"] in relevant_ops
                     and int(line["nm_id"]) == nm_id and Decimal(str(line["quantity_delta"])) != 0]
            if (len(lines) != 1 or -Decimal(str(lines[0]["quantity_delta"])) != Decimal(lot["packed_quantity"])
                    or datetime.fromisoformat(relevant_ops[lines[0]["operation_id"]]["created_at"])
                    > datetime.fromisoformat(fetched)):
                return None
            lot["dispatch_operation_id"] = lines[0]["operation_id"]
            price = _dispatch_price(lines[0], wac)
            if price is None:
                return None
            lot["dispatch_unit_price_rub"] = str(price)
            if old:
                same_cost = (Decimal(old["dispatch_unit_price_rub"]) == price if "dispatch_unit_price_rub" in old
                             else Decimal(old["ff_wac_at_ledger_debit_rub"]) == wac)
                if (not same_cost or Decimal(old["packed_quantity"]) != Decimal(lot["packed_quantity"])
                        or old.get("dispatch_operation_id", lot["dispatch_operation_id"]) != lot["dispatch_operation_id"]):
                    return None
            lots[supply] = lot
        if not lots or not prior.keys() <= lots.keys():
            return None
        ordered = [lots[sid] for sid in sorted(lots)]
        return ordered[0] if len(ordered) == 1 else {"lots": ordered}
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation):
        return None


def _legacy_lots(conn, version, nm, record):
    balance = conn.execute(f"SELECT provenance_json FROM {BALANCES} "
                           "WHERE version_id=? AND warehouse_key='ff_to_wb' AND nm_id=?", (version, nm)).fetchone()
    if not balance:
        return []
    return _reviewed_lots(version, nm, record, json.loads(balance[0]).get("source_records", []))


def _source_lots(conn, version, nm, wb, day, *, balance=None):
    source = wb["source"]
    if (wb.get("reason") != "wb_cost_coverage_incomplete" or source.get("version_id") != version
            or source.get("snapshot_date") != day or not wb.get("quantity")):
        return None
    history = balance is not None
    if balance is None:
        balance = conn.execute(f"SELECT quantity,wac_rub,cost_covered_quantity,quality,provenance_json "
                               f"FROM {BALANCES} WHERE version_id=? AND nm_id=? AND warehouse_key='wb'",
                               (version, nm)).fetchone()
    if (not balance or balance[1] is not None or Decimal(balance[2]) != 0
            or Decimal(balance[0]) != wb["quantity"] or balance[3] != "wb_cost_unavailable"):
        return None
    records = json.loads(balance[4]).get("source_records", [])
    if len(records) != 1:
        return None
    record = records[0]
    if ((history and record.get("source") != "official_wb_snapshot")
            or record.get("missing_cost_reason") not in INTAKE_REASONS
            or record.get("snapshot_id") != source.get("source_snapshot_id")
            or record.get("fetched_at") != source.get("fetched_at") or record.get("snapshot_date") != day):
        return None
    native = PROOF in record
    lots = _lots(record[PROOF]) if native else _legacy_lots(conn, version, nm, record)
    if not lots:
        return None
    costs, revisions, operations = set(), {}, set()
    accepted = Decimal(0)
    for lot in lots:
        sid = lot["supply_id"]
        status = lot["status_id"]
        price = Decimal(lot.get("dispatch_unit_price_rub", lot["ff_wac_at_ledger_debit_rub"]))
        count, packed = Decimal(lot["accepted_quantity"]), Decimal(lot["packed_quantity"])
        if (not sid or sid in revisions or not lot["source_revision"]
                or not price.is_finite() or price <= 0
                or status not in (4, 5) or (status == 5 and lot.get("closed_dispatch_verified") is not True)
                or not count.is_finite() or not packed.is_finite()
                or not 0 < count <= packed or count != int(count) or packed != int(packed)):
            return None
        if native:
            if (len(lots) > 1 or status == 5) and "dispatch_unit_price_rub" not in lot:
                return None
            operation = lot.get("dispatch_operation_id")
            if not operation or operation in operations:
                return None
            operations.add(operation)
        accepted += count
        costs.add(price)
        revisions[sid] = lot["source_revision"]
    return native, lots, costs, revisions, accepted


def _observations(lots, fetched):
    """A cumulative receipt identifies a single, immutable dispatch throughout the replay."""
    if len({lot["list_observation_id"] for lot in lots}) != 1:
        return None
    result = {}
    for lot in lots:
        observed = datetime.fromisoformat(lot["observed_at"])
        closed = lot["status_id"] == 5
        if (not lot["list_observation_id"] or observed > fetched or
                (not closed and fetched - observed > timedelta(hours=3))):
            return None
        result[lot["supply_id"]] = {
            "accepted": int(Decimal(lot["accepted_quantity"])), "closed": closed,
            "unit": lot["dispatch_unit_price_rub"], "priced": True, "revision": lot["source_revision"],
            "operation": lot["dispatch_operation_id"], "sent": int(Decimal(lot["packed_quantity"])),
            "observed": observed,
        }
    return result


def _continuous(before, after):
    if not before.keys() <= after.keys():
        return False
    for sid, new in after.items():
        old = before.get(sid)
        if not old:
            if new["closed"]:  # A sealed lot needs its original open receipt.
                return False
            continue
        if (new["operation"] != old["operation"] or new["sent"] != old["sent"]
                or Decimal(new["unit"]) != Decimal(old["unit"]) or new["observed"] < old["observed"]
                or new["accepted"] < old["accepted"]
                or (new["accepted"] != old["accepted"] and new["revision"] == old["revision"])
                or (old["closed"] and (not new["closed"] or new["accepted"] != old["accepted"]))):
            return False
    return True


@dataclass(frozen=True)
class _Step:
    version: str
    day: str
    fetched: datetime
    quantity: int
    receipts: dict
    closed: bool


def _receipt_step(conn, version, day, nm, cache, evidence):
    from packages.application.fbo_intake_evidence import count
    from packages.business_time import business_date_from_timestamp

    key = (version, nm)
    if key not in cache:
        row = conn.execute(
            f"SELECT b.quantity,b.wac_rub,b.cost_covered_quantity,b.quality,b.provenance_json,"
            f"CASE WHEN json_valid(v.source_watermarks_json) THEN json_extract(v.source_watermarks_json,'$.wb_snapshot') "
            f"END FROM {BALANCES} b "
            "JOIN sheet_vitrina_v1_warehouse_functional_versions v USING(version_id) "
            "WHERE b.version_id=? AND b.nm_id=? AND b.warehouse_key='wb'", (version, nm)).fetchone()
        cache[key] = tuple(row) if row else ()
    balance = cache[key]
    evidence.append(fingerprint(balance))
    if not balance:
        return None
    mark = json.loads(balance[5])
    if (not mark["snapshot_id"] or not mark["digest"] or mark["pagination_complete"] is not True
            or business_date_from_timestamp(mark["fetched_at"]) != day):
        return None
    quantity = count(balance[0])
    source = {"version_id": version, "snapshot_date": day, "source_snapshot_id": mark["snapshot_id"],
              "fetched_at": mark["fetched_at"]}
    stock = {"source": source, "reason": "wb_cost_coverage_incomplete", "quantity": quantity}
    checked = _source_lots(conn, version, nm, stock, day, balance=balance)
    if not checked:
        return None
    native, lots, _, _, accepted = checked
    if not native or quantity > accepted:
        return None
    fetched = datetime.fromisoformat(mark["fetched_at"])
    receipts = _observations(lots, fetched)
    if receipts:
        return _Step(version, day, fetched, quantity, receipts, all(r["closed"] for r in receipts.values()))


def _supplier_copy(conn, version, base, cache):
    """A supplier correction republishes the complete base WB roster and snapshot verbatim."""
    key = ("supplier_copy", version, base)
    if key not in cache:
        sizes = conn.execute(f"""
            SELECT count(*), count(b.nm_id),
                   (SELECT count(*) FROM {BALANCES} WHERE version_id=? AND warehouse_key='wb')
            FROM {BALANCES} a LEFT JOIN {BALANCES} b
            ON b.version_id=? AND b.warehouse_key='wb' AND b.nm_id=a.nm_id
               AND (a.quantity,a.wac_rub,a.capital_rub,a.cost_covered_quantity,a.quality,a.certified,
                    a.wb_quantity,a.wb_in_way_to_client,a.wb_in_way_from_client,a.provenance_json)
                IS (b.quantity,b.wac_rub,b.capital_rub,b.cost_covered_quantity,b.quality,b.certified,
                    b.wb_quantity,b.wb_in_way_to_client,b.wb_in_way_from_client,b.provenance_json)
            WHERE a.version_id=? AND a.warehouse_key='wb'
        """, (base, base, version)).fetchone()
        cache[key] = None
        if sizes[0] and sizes[0] == sizes[1] == sizes[2]:
            snapshot = conn.execute("""
                WITH pair AS (SELECT * FROM sheet_vitrina_v1_warehouse_wb_snapshots WHERE version_id IN (?,?))
                SELECT a.snapshot_id,b.snapshot_id,b.raw_rows_digest FROM pair a JOIN pair b
                ON (a.fetched_at,a.snapshot_date,a.requested_nm_ids_json,a.pagination_complete,a.page_count,
                    a.page_offsets_json,a.raw_row_count,a.raw_rows_digest,a.raw_rows_json,a.items_json)
                 IS (b.fetched_at,b.snapshot_date,b.requested_nm_ids_json,b.pagination_complete,b.page_count,
                    b.page_offsets_json,b.raw_row_count,b.raw_rows_digest,b.raw_rows_json,b.items_json)
                WHERE a.version_id=? AND b.version_id=? AND a.snapshot_id<>b.snapshot_id
                  AND (SELECT count(*) FROM pair)=2
            """, (version, base, version, base)).fetchone()
            if snapshot:
                cache[key] = (*snapshot, sizes[0])
    return cache[key]


def _verified_steps(conn, nm, wb, candidates, cache, trace):
    """Prove continuity through every publication. Only price-changing steps need raw replay."""
    from packages.application.fbo_intake_evidence import has_tables
    from packages.application.shared_sku_cost_sources import capture_wb_intake

    source = wb["source"]
    if not source.get("published_at") or not has_tables(conn, ("warehouse_functional_versions", "warehouse_wb_snapshots")):
        return None
    versions = conn.execute(
        "SELECT version_id,business_effective_date,published_at,version_kind,"
        "CASE WHEN version_kind='targeted_supplier_replay' AND json_valid(source_watermarks_json) "
        "THEN json_extract(source_watermarks_json,'$.base_version_id') END "
        "FROM sheet_vitrina_v1_warehouse_functional_versions "
        "WHERE cutover_id='warehouse_functional_cutover_v1' AND status='good' "
        "AND julianday(published_at) BETWEEN julianday(?,'-1 day') AND julianday(?) "
        "ORDER BY julianday(published_at) DESC,version_id DESC",
        (FIRST_DAY, source["published_at"]))
    steps = []
    pending_copy, ceiling = None, None
    for version, day, timestamp, kind, base in versions:
        evidence = [version, day, timestamp, kind, base]
        trace.append(evidence)
        published = datetime.fromisoformat(timestamp)
        if (not steps and version != source["version_id"]) or (ceiling and published >= ceiling):
            return None
        # A supplier replay's business date may predate the WB pool. Only a
        # byte-equivalent copy of the immediately preceding version is neutral.
        if pending_copy:
            replay, expected, proof = pending_copy
            if version != expected:
                return None
            copy = _supplier_copy(conn, replay, version, cache)
            proof.append(copy)
            if not copy:
                return None
            pending_copy = None
        if kind == "targeted_supplier_replay":
            if not steps or not isinstance(base, str) or not base or base == version:
                return None
            pending_copy, ceiling = (version, base, evidence), published
            continue
        if not day or day < FIRST_DAY:
            return None
        step = _receipt_step(conn, version, day, nm, cache, evidence)
        if not step or step.fetched > published:
            return None
        ceiling = step.fetched
        # Do not carry a surviving layer over a whole missing business day.
        if steps and (date.fromisoformat(steps[-1].day) - date.fromisoformat(day) > timedelta(days=1)
                      or not _continuous(step.receipts, steps[-1].receipts)):
            return None
        # The same sealed receipts can persist for months. Require positive
        # coverage throughout, but only the two endpoints carry a WAC weight.
        if (len(steps) >= 2 and step.closed and steps[-1].closed and steps[-2].closed
                and step.receipts.keys() == steps[-2].receipts.keys()):
            steps.pop()
        steps.append(step)
        if len({Decimal(r["unit"]) for r in step.receipts.values()}) == 1:
            break
    else:
        return None
    if len(steps) < 2:
        return None
    for step in steps:
        key = (step.version, step.day, candidates)
        if key not in cache:
            snapshot = capture_wb_intake(conn, step.day, candidates, step.version)
            cache[key] = (snapshot["source_digest"], {r["nm_id"]: r for r in snapshot["rows"]})
        digest, rows = cache[key]
        trace.append([step.version, digest])
        stock = rows[nm]
        if (stock["reason"] != "wb_cost_coverage_incomplete" or stock["quantity"] != step.quantity
                or (step is steps[0] and (stock["source"] != source or stock["quantity"] != wb["quantity"]))):
            return None
    return steps


def _mixed_cost(conn, nm, wb, candidates, cache, trace):
    """Rebuild only the dated, initially unpriced pool. Never consult today's active version."""
    from packages.application.warehouse_wb_receipt_cost import advance
    steps = _verified_steps(conn, nm, wb, candidates, cache, trace)
    if not steps:
        return None

    # The last uniform-price observation already includes the surviving old
    # stock. Seed cumulative counters at zero *additional* weight. A final
    # acceptance cannot restore units that have already left the WB pool.
    prior = steps[-1]
    unit = Decimal(next(iter(prior.receipts.values()))["unit"])
    opening = {"opening_version": prior.version, "opening_quantity": prior.quantity, "opening_unit_cost": str(unit)}
    state = None
    for step in reversed(steps[:-1]):
        if state is None or prior.closed:
            state = {"quantity": prior.quantity, "capital": str(prior.quantity * unit),
                     "observed": prior.quantity, "uncertain": bool(state and state["uncertain"]),
                     "lots": {sid: {**lot, "weight": "0"} for sid, lot in prior.receipts.items()}}
        # Only accepted units can change the price. The warehouse arithmetic
        # keeps a lagging stock observation separate from the receipt weights.
        unit, reasons = advance(state, step.receipts, step.quantity)
        if unit is None or not unit.is_finite() or unit <= 0:
            return None
        prior = step
    return unit, {**opening, "method": "initial_fbo_moving_wac_v1", "source_digest": fingerprint(trace),
                  "observations": len(trace) - len(steps), "model_quantity": state["quantity"], "reasons": reasons}


def _witness(conn, version, nm, wb, day, issues, *, candidates, cache, weighted, gaps=None):
    checked = _source_lots(conn, version, nm, wb, day)
    if not checked:
        return None
    native, lots, costs, revisions, accepted = checked
    if len(costs) != 1:
        trace = []
        try:
            result = _mixed_cost(conn, nm, wb, candidates, cache, trace) if native else None
        except (AttributeError, KeyError, ValueError, TypeError, ArithmeticError):
            result = None
        if not result:
            weighted[str(nm)] = {"missing": fingerprint(trace)}
            issues[str(nm)] = "разные цены отгрузки с ФФ, не подтверждена история приёмки по поставкам " + ", ".join(sorted(revisions))
            return None
        unit, weighted[str(nm)] = result
        return unit, revisions
    if not 0 < wb["quantity"] <= accepted:
        from packages.application.fbo_intake_evidence import provisional_gap
        gap = provisional_gap(conn, nm, wb, lots) if native and gaps is not None else None
        if not gap:
            issues[str(nm)] = f"в приёмке подтверждено {accepted} шт. при остатке WB {wb['quantity']} шт"
            return None
        gaps[str(nm)] = gap
    return costs.pop(), revisions


def _candidates(wb):
    return tuple(sorted(row["nm_id"] for row in wb["rows"] if row.get("reason") == "wb_cost_coverage_incomplete"
                        and row.get("quantity")))


def dated_wac_proof(conn, wb, *, cache=None):
    """Pin only mixed-price dependencies. A cache belongs to one read transaction."""
    day = wb.get("business_date")
    if not day or day < FIRST_DAY or not wb.get("authority_complete") or not wb.get("version_id"):
        return None
    candidates = _candidates(wb)
    weighted = {}
    cache = {} if cache is None else cache
    for row in wb["rows"]:
        if row["nm_id"] in candidates:
            _witness(conn, wb["version_id"], row["nm_id"], row, day, {}, candidates=candidates,
                     cache=cache, weighted=weighted)
    return fingerprint(weighted) if weighted else None


def estimate_cells(conn, shared, wb, day, *, issues=None, gaps=None, valuations=None, cache=None):
    issues = {} if issues is None else issues
    gaps = {} if gaps is None else gaps
    if (shared.get("business_date") != day or wb.get("business_date") != day or shared.get("reason")
            or not wb.get("authority_complete") or not wb.get("version_id")
            or shared["source"].get("wb_source_digest") != wb.get("source_digest")
            or shared["source"].get("wb_version_id") != wb["version_id"]):
        return {}
    official = {str(row["nm_id"]): row for row in wb["rows"]}
    if set(official) != set(shared["rows"]):
        return {}
    result, supplies, weighted = {}, {}, {}
    candidates = _candidates(wb)
    cache = {} if cache is None else cache
    complete = True
    with localcontext() as ctx:
        ctx.prec = 50
        total_qty = total_capital = Decimal(0)
        for nm, row in shared["rows"].items():
            if row["status"] == "resolved":
                total_qty += Decimal(row["quantity"])
                total_capital += Decimal(row["capital_rub"])
                continue
            if row["reason"] == "no_inventory_weight_for_shared_cost":
                continue
            parts = {c["component"]: c for c in row["components"]}
            if (row["reason"] != "wb_cost_coverage_incomplete" or parts.keys() != {"WB","FF_FBS","FF_FBO"}
                    or any(parts[k]["status"] != "resolved" for k in ("FF_FBS","FF_FBO"))):
                issues[nm] = "не подтверждена стоимость остатка на WB или ФФ"
                complete = False
                continue
            stock = official[nm]
            proof = _witness(conn, wb["version_id"], int(nm), stock, day, issues,
                             candidates=candidates, cache=cache, weighted=weighted,
                             gaps=gaps if Decimal(parts["FF_FBS"]["quantity"]) == 0 else None)
            if proof is None:
                issues.setdefault(nm, "нет подтверждённой связи остатка WB с отгрузкой с ФФ")
                complete = False
                continue
            cost, revisions = proof
            qty = Decimal(stock["quantity"])
            capital = qty * cost
            for k in ("FF_FBS","FF_FBO"):
                qty += Decimal(parts[k]["quantity"])
                capital += Decimal(parts[k]["capital_rub"])
            total_qty += qty
            total_capital += capital
            result[f"SKU:{nm}|{COST}"] = (capital / qty, revisions)
            if valuations is not None:
                valuations[nm] = {"basis": PROOF, "supply_revisions": revisions, "warehouse_version": wb["version_id"],
                                  "wb_quantity": str(stock["quantity"]), "wb_unit_cost": str(cost),
                                  "quantity": str(qty), "capital_rub": str(capital),
                                  "management_value": str(capital / qty), "unconfirmed_intake": gaps.get(nm),
                                  **({"weighted_intake": weighted[nm]} if nm in weighted else {})}
            if any(sid in supplies and supplies[sid] != rev for sid, rev in revisions.items()):
                issues[nm] = "не совпадают версии одной поставки"
                complete = False
            supplies.update(revisions)
        if result and complete:
            result[TOTAL] = (total_capital / total_qty, dict(sorted(supplies.items())))
    return result


def _blob(conn, digest):
    row = conn.execute("SELECT payload FROM accounting_blobs WHERE digest=?", (digest,)).fetchone()
    if not row:
        raise ValueError("missing_bound_intake_cost_blob")
    payload = json.loads(zlib.decompress(row[0]))
    if fingerprint(payload) != digest:
        raise ValueError("changed_bound_intake_cost_blob")
    return payload


def _group_cost(row, day, shared, display, valuations, eligible, issues):
    """Complete only a native dated group whose missing weights are exactly the verified estimates."""
    cell = row.presentation_by_date.get(day, {})
    evidence = cell.get("aggregation_evidence", {})
    scope = cell.get("calculation_scope", [])
    if (cell.get("source") != "native_reporting_group_v1" or cell.get("source_as_of_date") != day
            or cell.get("group_key") != row.group or cell.get("completeness_state") == "unknown_scope"
            or evidence.get("basis") != "accepted_bound_shared_cost_capital_over_quantity"
            or not scope or len(set(scope)) != len(scope) or any(not s.startswith("SKU:") for s in scope)):
        return None
    members = [s.removeprefix("SKU:") for s in scope]
    missing = set(members) & valuations.keys()
    if (not missing or issues.keys() & set(members)
            or missing != set(map(str, evidence["missing_nm_ids"]))
            or any(f"SKU:{n}|{COST}" not in eligible or valuations[n]["unconfirmed_intake"] for n in missing)):
        return None
    counted, receipts = [], {}
    with localcontext() as ctx:
        ctx.prec = 50
        quantity = capital = Decimal(0)
        for nm in members:
            part = shared["rows"][nm]
            if display["rows"][nm]["shared_cost"] != part:
                return None
            if nm in missing:
                part = valuations[nm]
                receipts.update(part["supply_revisions"])
            elif part["reason"] == "no_inventory_weight_for_shared_cost":
                if Decimal(part["quantity"]) or Decimal(part["capital_rub"]):
                    return None
                continue
            elif part["status"] != "resolved":
                return None
            counted.append(int(nm))
            quantity += Decimal(part["quantity"])
            capital += Decimal(part["capital_rub"])
        if set(map(str, counted)) - missing != set(map(str, evidence["eligible_nm_ids"])):
            return None
        proof = {**evidence, "eligible_nm_ids": counted, "missing_nm_ids": [],
                 "preliminary_nm_ids": sorted(map(int, missing)), "quantity": str(quantity), "capital_rub": str(capital)}
        return capital / quantity, receipts, proof


def apply_rows(rows, *, runtime, metadata, dates):
    """Last display step, after economics and groups. Use the Ready-bound book for each day."""
    from packages.application.fbs_accounting_runtime import path, readonly_book_connection
    from packages.application.web_vitrina_window_read_context import active_window_read_context

    targets = {r.row_id: r for r in rows if r.row_id == TOTAL or
               (r.scope_kind == "SKU" and r.metric_key == COST)}
    groups = {r.row_id: r for r in rows if r.scope_kind == "GROUP" and r.metric_key == "total_" + COST}
    if not targets:
        return rows
    bindings = metadata.get("fbs_accounting_bindings", {})
    needed = {}
    for day in dates:
        binding = bindings.get(day, {})
        target = metadata.get("fbs_accounting_targets", {}).get(day, metadata.get("ready_publication_target"))
        if (day < FIRST_DAY or binding.get("date") != day or binding.get("source") != SOURCE
                or not target or target != binding.get("ready_target")):
            continue
        eligible = {key for key,r in targets.items() if r.values_by_date.get(day) in (None, "")
                    and (cell := r.presentation_by_date.get(day, {})).get("source") == SOURCE
                    and cell.get("source_as_of_date", day) == day
                    and cell.get("state") == "unavailable" and cell.get("source_version_id") == binding.get("presentation_version")}
        if eligible:
            needed[day] = eligible
    if not needed:
        return rows
    context = active_window_read_context()
    connection = (nullcontext(context.borrow_book(path(runtime.runtime_dir))) if context
                  else readonly_book_connection(runtime.runtime_dir))
    changed, cache = {}, {}
    with connection as book, readonly(runtime.db_path) as conn:
        if book is None:
            return rows
        for day, eligible in needed.items():
            binding = bindings[day]
            revision = book.execute("SELECT payload FROM accounting_revisions WHERE version=?",
                                    (binding["book_version"],)).fetchone()
            if not revision:
                continue
            try:
                index = json.loads(revision[0])
                if (not index.get("active") or index.get("publication_error")
                        or index["effective_date"] != binding["effective_date"] or day < index["effective_date"]):
                    continue
                shared = _blob(book, index["shared_days"][day])
                if shared.get("quality") != "incomplete":
                    continue
                wb = _blob(book, index["wb_days"][day])
                display = _blob(book, index["presentations"][day])
                if (display["date"] != day or display["version_id"] != binding["presentation_version"]
                        or display["quality"] != binding["quality"] or display["quality"] == "unavailable"
                        or display["shared_cost_version"] != shared["version_id"] or display.get("pending_documents")):
                    continue
                issues, gaps, valuations = {}, {}, {}
                projected = estimate_cells(conn, shared, wb, day, issues=issues, gaps=gaps, valuations=valuations,
                                           cache=cache)
            except (AttributeError, KeyError, ValueError, TypeError, InvalidOperation, zlib.error):
                # This optional estimate cannot authorize a value with incomplete operands.
                continue
            messages = {f"SKU:{nm}|{COST}": f"Артикул {nm} — {why}." for nm, why in sorted(issues.items())}
            if messages:
                messages[TOTAL] = " ".join(messages.values())
            for key in (eligible & messages.keys()) - projected.keys():
                row = changed.get(key, targets[key])
                cell = {**row.presentation_by_date[day], "reason": messages[key]}
                changed[key] = replace(row, presentation_by_date={**row.presentation_by_date, day: cell})
            aggregations = {}
            weighted = {nm: value["weighted_intake"] for nm, value in valuations.items() if "weighted_intake" in value}
            if weighted:
                for key, group in groups.items():
                    try:
                        result = _group_cost(group, day, shared, display, valuations, eligible, issues)
                    except (AttributeError, KeyError, ValueError, TypeError, ArithmeticError):
                        continue
                    if result:
                        value, receipts, aggregations[key] = result
                        projected[key] = value, receipts
            for key in (eligible & projected.keys()) | aggregations.keys():
                value, receipts = projected[key]
                row = changed.get(key, targets.get(key, groups.get(key)))
                prefix = "по поставке" if len(receipts) == 1 else "по поставкам"
                label = f"Предварительно, {prefix} № " + ", ".join(sorted(receipts))
                residuals = {nm: gap for nm, gap in gaps.items() if key in (TOTAL, f"SKU:{nm}|{COST}")}
                details = []
                weights = {nm: item for nm, item in weighted.items() if key in (TOTAL, f"SKU:{nm}|{COST}")
                           or int(nm) in aggregations.get(key, {}).get("preliminary_nm_ids", [])}
                if weights:
                    details.append("Средневзвешенная стоимость учитывает выбывший товар и прирост приёмки по каждой поставке.")
                for nm, gap in sorted(residuals.items()):
                    label += f". Расхождение по {nm} — {gap['unmatched_quantity']} шт"
                    details.append(f"WB показывает {gap['wb_quantity']} шт., в приёмке подтверждено "
                                   f"{gap['confirmed_quantity']} шт. Предел по отгрузкам — {gap['dispatch_ceiling']} шт.")
                cell = {**row.presentation_by_date[day], "source": PROOF, "state": "unconfirmed",
                        "tone": "warning", "quality_label": label, "management_value": str(value),
                        "reason": " ".join([label + ". Стоимость отгрузки с ФФ до подтверждения себестоимости WB.", *details]),
                        "source_provenance": {"source": PROOF, "book_version": binding["book_version"],
                                              "warehouse_version": wb["version_id"], "supply_revisions": receipts,
                                              **({"weighted_intake": weights} if weights else {}),
                                              **({"unconfirmed_intake": residuals} if residuals else {})}}
                if key in aggregations:
                    cell.update(source="native_reporting_group_v1", quality_state="preliminary",
                                aggregation_evidence=aggregations[key], completeness_state="complete",
                                missing_sku_count=0, quality_reason=cell["reason"])
                changed[key] = replace(row, values_by_date={**row.values_by_date, day: float(value)},
                                       presentation_by_date={**row.presentation_by_date, day: cell})
    return [changed.get(r.row_id, r) for r in rows] if changed else rows
