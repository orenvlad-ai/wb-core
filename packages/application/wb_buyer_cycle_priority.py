"""Dated observations used only to order buyer reads and report shadow completeness."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, time, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3

from packages.application.cycle_catalog_scopes import obligation, observed_stock_or_order
from packages.application.official_wb_physical_read import read_official_wb_day_observations
from packages.application.ready_publication import readonly
from packages.application.sku_catalog import ITEMS, read_catalog_snapshot
from packages.application.wb_fbs_orders import OBSERVATIONS_TABLE
from packages.application.wb_fbs_warehouse_registry import (
    COMPLETE_CATALOG_OMISSION_ZERO_POLICY, REGISTRY_RUNS_TABLE, dated_stock_observations,
)
from packages.business_time import CANONICAL_BUSINESS_TIMEZONE, current_business_date_iso


def _instant(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else None


def _has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def _cached_orders(conn, day, cutoff):
    # Scope and dates come from the accepted native funnel response. An absent SKU
    # has no row even when another SKU has an explicitly measured zero.
    if not _has_table(conn, "temporal_source_slot_snapshots"):
        return {}
    row = conn.execute("""SELECT captured_at,payload_json FROM temporal_source_slot_snapshots
        WHERE source_key='sales_funnel_history' AND snapshot_date=? AND snapshot_role='accepted_current_snapshot'""",
        (day,)).fetchone()
    if not row:
        return {}
    stamp = _instant(row[0])
    if not stamp or stamp > cutoff:
        return {}
    payload = json.loads(row[1])
    diagnostics = payload.get("diagnostics") or {}
    if (payload.get("kind") != "success" or payload.get("date_from") != day or payload.get("date_to") != day
            or diagnostics.get("zero_fill_applied") is True):
        return {}
    values = {}
    for item in payload.get("items", []):
        if item.get("date") != day or item.get("metric") != "orderCount":
            continue
        nm, value = item.get("nm_id"), item.get("value")
        if type(nm) is int and type(value) in (int, float) and math.isfinite(value) and value >= 0:
            values[nm] = value
    return values


def _observed_orders(conn, ids, day_start, cutoff):
    """An official FBS order proves activity before a daily funnel is available."""
    if not ids or not _has_table(conn, OBSERVATIONS_TABLE):
        return set()
    start_text = day_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    result = set()
    # Source timestamps may contain explicit offsets. Use the canonical UTC
    # observation date for the initial bound, then compare aware instants exactly.
    for nm, created, observed in conn.execute(
        f"SELECT nm_id,source_created_at,observed_at FROM {OBSERVATIONS_TABLE} "
        "WHERE nm_id IN (SELECT value FROM json_each(?)) AND observed_at>=? AND is_zero_order=0",
        (json.dumps(ids), start_text),
    ):
        creation, observation = _instant(created), _instant(observed)
        if creation and observation and day_start <= creation <= cutoff and observation <= cutoff:
            result.add(nm)
    return result


def _warehouse_roster(conn, cutoff):
    """Latest dated, complete registry. Older schemas cannot prove a roster."""
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({REGISTRY_RUNS_TABLE})")}
    if not {"warehouse_scope_json", "completed_at", "generation_digest", "policy_version",
            "status", "complete", "source_digest", "run_id"} <= columns:
        return None
    row = conn.execute(f"""SELECT warehouse_scope_json FROM {REGISTRY_RUNS_TABLE}
        WHERE status='success' AND complete=1 AND policy_version=?
        AND generation_digest!='' AND generation_digest=source_digest
        AND julianday(completed_at)<=julianday(?) ORDER BY julianday(completed_at) DESC,run_id DESC LIMIT 1""",
        (COMPLETE_CATALOG_OMISSION_ZERO_POLICY, cutoff.isoformat())).fetchone()
    if not row:
        return None
    try:
        scope = json.loads(row[0])
    except (ValueError, TypeError):
        return None
    if not isinstance(scope, dict) or scope.get("complete") is not True:
        return None
    warehouses = scope.get("warehouses")
    if not isinstance(warehouses, list) or not warehouses or len(warehouses) != scope.get("warehouse_count"):
        return None
    ids = []
    for item in warehouses:
        warehouse = item.get("seller_warehouse_id") if isinstance(item, dict) else None
        if type(warehouse) is not int or warehouse <= 0:
            return None
        ids.append(warehouse)
    return set(ids) if len(ids) == len(set(ids)) else None


def _stock_coverage(observations, roster, start, cutoff):
    # The current calendar window can still receive stock before publication.
    # An observation in one window cannot prove coverage in another.
    seen = set()
    windows = {}
    for row in observations:
        when = _instant(row["observed_at"])
        if when is not None and start <= when <= cutoff:
            slot = int((when - start).total_seconds() // 10800)
            warehouses = windows.setdefault(slot, set())
            warehouse = row.get("seller_warehouse_id")
            if type(warehouse) is int and warehouse > 0:
                warehouses.add(warehouse)
                seen.add(warehouse)
    elapsed = int((cutoff - start).total_seconds() // 10800)
    closed = {(start + timedelta(hours=3 * slot)).isoformat(): windows.get(slot) for slot in range(elapsed)}
    missing_by_window = None
    if roster is not None:
        missing_by_window = {at: sorted(roster - (ids or set())) for at, ids in closed.items()
                             if roster - (ids or set())}
    return {"warehouse_state": ("expected_roster_unknown" if roster is None else
                                "partial" if roster - seen else "all_expected_observed"),
            "observed_warehouse_ids": sorted(seen),
            "missing_warehouse_ids": sorted(roster - seen) if roster is not None else None,
            "windows_without_readings": [at for at, warehouses in closed.items() if warehouses is None],
            "missing_warehouses_by_closed_window": missing_by_window}


def _observation(value):
    return {"known": value is not None, "row_present": value is not None,
            "value": value, "day_coverage": "observations_only" if value is not None else "unknown"}


def load_priority(runtime, business_date, observed_at, requested_nm_ids):
    """Read persisted operands without fetching providers or narrowing the catalog."""
    if current_business_date_iso(observed_at) != business_date:
        raise ValueError("buyer_priority_date_mismatch")
    ids = sorted(set(requested_nm_ids))
    start = datetime.combine(observed_at.astimezone(CANONICAL_BUSINESS_TIMEZONE).date(), time(),
                             tzinfo=CANONICAL_BUSINESS_TIMEZONE)
    with readonly(runtime.db_path) as conn:
        catalog = read_catalog_snapshot(conn) if _has_table(conn, ITEMS) else None
        orders = _cached_orders(conn, business_date, observed_at)
        ordered = _observed_orders(conn, ids, start, observed_at)
        wb = read_official_wb_day_observations(conn, day=business_date, nm_ids=ids, now=observed_at)
        roster = _warehouse_roster(conn, observed_at)
        fbs = dated_stock_observations(conn, business_date=business_date, nm_ids=ids)
    observer_path = Path(runtime.runtime_dir) / "fbs_observer" / "observations.sqlite3"
    if observer_path.is_file():
        uri = observer_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as observer:
            observer.execute("PRAGMA query_only=ON")
            ordered.update(_observed_orders(observer, ids, start, observed_at))
    membership = ({row["nm_id"]: catalog.settings_on(row, business_date) for row in catalog.items}
                  if catalog else {})
    by_nm, shadow, missing, positive, coverage = {}, {}, {}, [], {}
    for nm in ids:
        # One order is existential evidence, not a reconstructed daily quantity.
        order = max(1, orders.get(nm, 0)) if nm in ordered else orders.get(nm)
        inputs = {"orders": _observation(order)}
        for name, source in (("wb_stock", wb), ("fbs_stock", fbs)):
            values = (row["value"] for row in source.get(nm, ())
                      if (stamp := _instant(row["observed_at"])) is not None and stamp <= observed_at)
            inputs[name] = _observation(max(values, default=None))
        coverage[nm] = _stock_coverage(fbs.get(nm, ()), roster, start, observed_at)
        coverage[nm]["wb_windows_without_readings"] = _stock_coverage(
            wb.get(nm, ()), None, start, observed_at)["windows_without_readings"]
        activity = observed_stock_or_order(inputs)
        by_nm[nm] = activity["state"]
        missing[nm] = activity["missing_or_unconfirmed_sources"]
        shadow[nm] = obligation(membership.get(nm, {}), inputs)
        if activity["positive_sources"]:
            positive.append(nm)
    return {"priority_nm_ids": positive, "by_nm_id": by_nm, "shadow_obligation": shadow,
            "missing_sources": missing, "catalog_version": catalog.version if catalog else None,
            "as_of": observed_at.isoformat(), "business_date": business_date,
            "stock_coverage": "retained_warehouse_observations_only",
            "expected_warehouse_ids": sorted(roster) if roster is not None else None,
            "coverage_by_nm_id": coverage}
