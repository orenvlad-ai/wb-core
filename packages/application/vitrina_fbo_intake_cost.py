"""Display-only valuation of initial WB stock during a uniquely identified FBO intake."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
import json
import zlib

from packages.application.fbs_inventory_presentation import COST, SOURCE
from packages.application.fbs_snapshot_cost import fingerprint
from packages.application.ready_publication import readonly

TOTAL = "TOTAL|total_" + COST
FIRST_DAY = "2026-12-09"
PROOF = "vitrina_initial_fbo_intake_v1"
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
            "completed_at": run["completed_at"], "active_supply_ids": ids} if ids else None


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


def intake_witness(nm_id, capture, frozen_costs):
    """Freeze display evidence from the same capture as the WB balance, including fully unloaded lots."""
    from packages.application.warehouse_stocks import _normalized_wb_record, _validated_wb_goods
    from packages.application.warehouse_functional import _supply_revision
    witness = None
    try:
        latest_sync = capture["watermarks"]["wb_supplies"]["max"]
        fetched = capture["wb_snapshot"]["fetched_at"]
        receipt = capture.get("vitrina_fbo_list_receipt")
        if (not receipt or latest_sync != receipt["started_at"]
                or not datetime.fromisoformat(latest_sync) <= datetime.fromisoformat(receipt["completed_at"])
                <= datetime.fromisoformat(fetched)):
            return None
        active = set(receipt["active_supply_ids"])
        if not active.issubset({str(row.get("supply_id") or "") for row in capture["wb_supplies"]}):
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
            counts = [(Decimal(str(g["accepted_quantity"])), Decimal(str(g["quantity"]))) for g in lines]
            if any(not a.is_finite() or not p.is_finite() or a != int(a) or p != int(p)
                   or not 0 <= a <= p for a, p in counts):
                return None
            accepted = sum(a for a, _ in counts)
            if not accepted:
                continue
            supply = str(record.get("wb_supply_id") or "")
            if not supply or witness or status != 4:
                return None
            if str(record["supply_id"]) != supply:
                return None
            wac = frozen_costs.get((supply, nm_id))
            if wac is None or not wac.is_finite() or wac <= 0:
                return None
            witness = {"supply_id": supply, "status_id": status, "accepted_quantity": str(accepted),
                       "packed_quantity": str(sum(p for _, p in counts)), "ff_wac_at_ledger_debit_rub": str(wac),
                       "source_revision": _supply_revision(raw), "observed_at": raw["last_enriched_at"],
                       "list_observation_id": receipt["observation_id"]}
        if witness:
            relevant_ops = {op["operation_id"]: op for op in capture["ff_operations"]
                            if op.get("source_type") in ("wb_supply", "wb_supply_targeted_reconciliation")
                            and str(op.get("source_object_id")) == witness["supply_id"]}
            lines = [line for line in capture["ff_lines"] if line["operation_id"] in relevant_ops
                     and int(line["nm_id"]) == nm_id and Decimal(str(line["quantity_delta"])) != 0]
            if (len(lines) != 1 or -Decimal(str(lines[0]["quantity_delta"])) != Decimal(witness["packed_quantity"])
                    or datetime.fromisoformat(relevant_ops[lines[0]["operation_id"]]["created_at"])
                    > datetime.fromisoformat(fetched)):
                return None
            witness["dispatch_operation_id"] = lines[0]["operation_id"]
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
    return witness


def _legacy_witness(conn, version, nm):
    balance = conn.execute(f"SELECT provenance_json FROM {BALANCES} "
                           "WHERE version_id=? AND warehouse_key='ff_to_wb' AND nm_id=?", (version, nm)).fetchone()
    if not balance:
        return None
    lines = json.loads(balance[0]).get("source_records", [])
    if len(lines) == 1 and fingerprint([version, nm, lines[0]]) in REVIEWED_TRANSIT_ROWS:
        return lines[0]
    return None


def _witness(conn, version, nm, wb, day):
    source = wb["source"]
    if (wb.get("reason") != "wb_cost_coverage_incomplete" or source.get("version_id") != version
            or source.get("snapshot_date") != day or not wb.get("quantity")):
        return None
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
    if (record.get("missing_cost_reason") != "initial_wb_fbo_source_unresolved"
            or record.get("snapshot_id") != source.get("source_snapshot_id")
            or record.get("fetched_at") != source.get("fetched_at") or record.get("snapshot_date") != day):
        return None
    witness = record[PROOF] if PROOF in record else _legacy_witness(conn, version, nm)
    if not witness or not witness.get("ff_wac_at_ledger_debit_rub"):
        return None
    cost = Decimal(witness["ff_wac_at_ledger_debit_rub"])
    if (not cost.is_finite() or cost <= 0 or witness.get("status_id") != 4
            or not witness.get("supply_id") or not witness.get("source_revision")
            or not 0 < wb["quantity"] <= Decimal(witness["accepted_quantity"]) <= Decimal(witness["packed_quantity"])):
        return None
    return cost, witness["supply_id"], witness["source_revision"]


def estimate_cells(conn, shared, wb, day):
    if (shared.get("business_date") != day or wb.get("business_date") != day or shared.get("reason")
            or not wb.get("authority_complete") or not wb.get("version_id")
            or shared["source"].get("wb_source_digest") != wb.get("source_digest")
            or shared["source"].get("wb_version_id") != wb["version_id"]):
        return {}
    official = {str(row["nm_id"]): row for row in wb["rows"]}
    if set(official) != set(shared["rows"]):
        return {}
    result, supplies = {}, set()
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
                complete = False
                continue
            stock = official[nm]
            proof = _witness(conn, wb["version_id"], int(nm), stock, day)
            if proof is None:
                complete = False
                continue
            cost, supply, revision = proof
            qty = Decimal(stock["quantity"])
            capital = qty * cost
            for k in ("FF_FBS","FF_FBO"):
                qty += Decimal(parts[k]["quantity"])
                capital += Decimal(parts[k]["capital_rub"])
            total_qty += qty
            total_capital += capital
            result[f"SKU:{nm}|{COST}"] = (capital / qty, {supply: revision})
            supplies.add((supply, revision))
        if result and complete:
            result[TOTAL] = (total_capital / total_qty, dict(sorted(supplies)))
    return result


def _blob(conn, digest):
    row = conn.execute("SELECT payload FROM accounting_blobs WHERE digest=?", (digest,)).fetchone()
    if not row:
        raise ValueError("missing_bound_intake_cost_blob")
    payload = json.loads(zlib.decompress(row[0]))
    if fingerprint(payload) != digest:
        raise ValueError("changed_bound_intake_cost_blob")
    return payload


def apply_rows(rows, *, runtime, metadata, dates):
    """Last display step, after economics and groups. Use the Ready-bound book for each day."""
    from packages.application.fbs_accounting_runtime import path, readonly_book_connection
    from packages.application.web_vitrina_window_read_context import active_window_read_context

    targets = {r.row_id: r for r in rows if r.row_id == TOTAL or
               (r.scope_kind == "SKU" and r.metric_key == COST)}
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
                    and cell.get("state") == "unavailable" and cell.get("source_version_id") == binding.get("presentation_version")}
        if eligible:
            needed[day] = eligible
    if not needed:
        return rows
    context = active_window_read_context()
    connection = (nullcontext(context.borrow_book(path(runtime.runtime_dir))) if context
                  else readonly_book_connection(runtime.runtime_dir))
    changed = {}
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
                projected = estimate_cells(conn, shared, wb, day)
            except (KeyError, ValueError, TypeError, InvalidOperation, zlib.error):
                # This optional estimate cannot authorize a value with incomplete operands.
                continue
            for key in eligible & projected.keys():
                value, receipts = projected[key]
                row = changed.get(key, targets[key])
                label = "Предварительно, по поставке № " + ", ".join(sorted(receipts))
                cell = {**row.presentation_by_date[day], "source": PROOF, "state": "unconfirmed",
                        "tone": "warning", "quality_label": label, "management_value": str(value),
                        "reason": label + ". Стоимость отгрузки с ФФ до завершения приёмки WB.",
                        "source_provenance": {"source": PROOF, "book_version": binding["book_version"],
                                              "warehouse_version": wb["version_id"], "supply_revisions": receipts}}
                changed[key] = replace(row, values_by_date={**row.values_by_date, day: float(value)},
                                       presentation_by_date={**row.presentation_by_date, day: cell})
    return [changed.get(r.row_id, r) for r in rows] if changed else rows
