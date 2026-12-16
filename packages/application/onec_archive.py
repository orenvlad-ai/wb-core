"""Read the original 1C operands, never a current-day substitute.

The registry may replace a Ready plan, promote a different bundle or delete
its versions by cascade. Pin the original order once, copying a plan's bytes
only if an operation would destroy historical evidence.
"""
from __future__ import annotations

import math
import sqlite3

from packages.application.sheet_vitrina_v1_onec_stocks import (
    ONEC_STOCKS_SOURCE_KEY, build_onec_stocks_lookup,
)


def require_writable_source(source_key: str) -> None:
    if source_key == ONEC_STOCKS_SOURCE_KEY:
        raise ValueError("Снимки 1С доступны только для чтения.")


def protect_first_write(conn: sqlite3.Connection) -> None:
    # Repair and undo commands can open an existing store straight into a
    # publication transaction without starting the registry runtime first.
    # Standalone publication stores only have the Ready projection. Only
    # a registry owns the original bundle catalogue and the archive.
    if conn.execute("""
        SELECT 1 FROM sqlite_master WHERE type='table' AND name='registry_upload_versions'
        AND NOT EXISTS (SELECT 1 FROM sqlite_master WHERE name='sheet_vitrina_v1_onec_archive')
    """).fetchone():
        ensure_archive(conn)


def ensure_archive(conn: sqlite3.Connection) -> None:
    # CREATE AS SELECT pins even the winning bundle with NO price. No FK to
    # the registry and no startup read/copy of multi-megabyte plan_jsons.
    conn.execute("""CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_onec_archive AS
        SELECT bundle_version, as_of_date, activated_at, refreshed_at, snapshot_id,
               plan_version, NULL AS original_plan_json, 0 AS replaced,
               bundle_version=(SELECT bundle_version FROM registry_upload_current_state WHERE slot=1) AS was_current
        FROM sheet_vitrina_v1_ready_snapshots""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS onec_original_ready
        ON sheet_vitrina_v1_onec_archive(as_of_date, bundle_version)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_onec_export_skus AS
        SELECT nm_id, display_name, display_order
        FROM registry_upload_config_v2
        WHERE enabled=1 AND bundle_version=(SELECT bundle_version FROM registry_upload_current_state WHERE slot=1)
          AND EXISTS(SELECT 1 FROM sheet_vitrina_v1_onec_archive WHERE was_current=1)""")
    for event in ("UPDATE", "DELETE"):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS onec_preserve_{event.lower()}
            BEFORE {event} ON sheet_vitrina_v1_ready_snapshots
            BEGIN
                UPDATE sheet_vitrina_v1_onec_archive
                SET replaced=1, original_plan_json=CASE
                    WHEN instr(old.plan_json,'onec_') OR instr(old.plan_json,'proxy_profit_2_rub')
                      OR instr(old.plan_json,'proxy_margin_2_pct') OR instr(old.plan_json,'inventory_capital_return_pct')
                    THEN old.plan_json END
                WHERE as_of_date=old.as_of_date AND bundle_version=old.bundle_version AND replaced=0;
            END""")


def _pinned(conn: sqlite3.Connection) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sheet_vitrina_v1_onec_archive'"
    ).fetchone() and conn.execute("SELECT 1 FROM sheet_vitrina_v1_onec_archive LIMIT 1").fetchone())


def original_export_plan(runtime):
    """The exact last plan of the bundle active at retirement, even after rotation."""
    from packages.application.ready_publication import readonly
    from packages.application.registry_upload_db_backed_runtime import _deserialize_sheet_vitrina_plan

    with readonly(runtime.db_path) as conn:
        if _pinned(conn):
            row = conn.execute("""
                SELECT CASE WHEN a.replaced THEN a.original_plan_json ELSE r.plan_json END
                FROM sheet_vitrina_v1_onec_archive a LEFT JOIN sheet_vitrina_v1_ready_snapshots r
                  USING(as_of_date, bundle_version)
                WHERE a.was_current=1 ORDER BY a.as_of_date DESC, a.refreshed_at DESC LIMIT 1
            """).fetchone()
            if not row or not row[0]:
                raise ValueError("В исходной версии нет данных 1С для выгрузки.")
            skus = [(int(nm), name) for nm, name in conn.execute(
                "SELECT nm_id, display_name FROM sheet_vitrina_v1_onec_export_skus ORDER BY display_order, nm_id"
            )]
            return _deserialize_sheet_vitrina_plan(row[0]), skus
    state = runtime.load_current_state(read_only=True)
    skus = [(item.nm_id, item.display_name) for item in sorted(state.config_v2, key=lambda v: v.display_order)
            if item.enabled]
    return runtime.load_sheet_vitrina_ready_snapshot(), skus


def original_plans(conn: sqlite3.Connection, first: str, last: str):
    """All original versions, latest first. A missing value still wins its date."""
    if _pinned(conn):
        yield from conn.execute("""
            SELECT a.as_of_date, a.bundle_version,
                CASE WHEN a.replaced THEN a.original_plan_json ELSE r.plan_json END
            FROM sheet_vitrina_v1_onec_archive a LEFT JOIN sheet_vitrina_v1_ready_snapshots r
              USING(as_of_date, bundle_version)
            WHERE a.as_of_date BETWEEN ? AND ?
            ORDER BY a.as_of_date DESC, a.activated_at DESC, a.refreshed_at DESC, a.bundle_version DESC
        """, (first, last))
    else:
        # Pre-upgrade copies and a clean database loaded from a historical fixture.
        yield from conn.execute("""
            SELECT as_of_date, bundle_version, plan_json FROM sheet_vitrina_v1_ready_snapshots
            WHERE as_of_date BETWEEN ? AND ?
            ORDER BY as_of_date DESC, activated_at DESC, refreshed_at DESC, bundle_version DESC
        """, (first, last))


def historical_prices(conn: sqlite3.Connection, *, first: str, last: str, metric: str):
    """Recover removed rows only for the documented warehouse cutover."""
    from packages.application.our_wb_costs import _extract_snapshot_sku_metric
    from packages.application.registry_upload_db_backed_runtime import _deserialize_sheet_vitrina_plan

    previous = None
    for day, bundle, encoded in original_plans(conn, first, last):
        if day == previous:
            continue
        previous = day
        if not encoded:
            continue
        plan = _deserialize_sheet_vitrina_plan(encoded)
        if plan.as_of_date != day or day not in plan.date_columns:
            continue
        values = _extract_snapshot_sku_metric(plan, column_date=day, metric_key=metric)
        backfill = plan.metadata.get("functional_economics_backfill") or {}
        if (not values and backfill.get("cutover_id") == "warehouse_functional_cutover_v1"
                and metric in backfill.get("archived_metric_keys", ())
                and not any(str(row[1]).endswith("|" + metric) for sheet in plan.sheets
                            if sheet.sheet_name == "DATA_VITRINA" for row in sheet.rows if len(row) > 1)):
            values = _closed_prices(conn, plan, day, metric)
        yield day, bundle, values


def _closed_prices(conn: sqlite3.Connection, plan, day: str, metric: str) -> dict[int, float]:
    """Require the winning plan's own acceptance evidence and original SKU roster."""
    from packages.application.registry_upload_db_backed_runtime import _deserialize_temporal_source_payload

    statuses = [dict(zip(sheet.header, row)) for sheet in plan.sheets if sheet.sheet_name == "STATUS"
                for row in sheet.rows if row and row[0] == "onec_stocks[yesterday_closed]"]
    if len(statuses) != 1:
        return {}
    status = statuses[0]
    if status.get("kind") not in {"success", "incomplete"} or status.get("snapshot_date") != day:
        return {}
    accepted = [part.strip().removeprefix("accepted_at=") for part in str(status.get("note", "")).split(";")
                if part.strip().startswith("accepted_at=")]
    if len(accepted) != 1 or not accepted[0]:
        return {}
    missing = {v.strip() for v in str(status.get("missing_nm_ids", "")).split(",")}
    roster = {str(row[1]).split("|", 1)[0][4:] for sheet in plan.sheets if sheet.sheet_name == "DATA_VITRINA"
              for row in sheet.rows if len(row) > 1 and str(row[1]).startswith("SKU:")} - missing
    row = conn.execute("""SELECT payload_json FROM temporal_source_slot_snapshots
        WHERE source_key=? AND snapshot_date=? AND snapshot_role='accepted_closed_day_snapshot'
          AND captured_at=?""", (ONEC_STOCKS_SOURCE_KEY, day, accepted[0])).fetchone()
    if row is None:
        return {}
    payload = _deserialize_temporal_source_payload(row[0])
    kind = getattr(payload, "kind", None)
    items = getattr(payload, "items", None)
    if (kind not in {"success", "incomplete"} or not isinstance(items, list)
            or getattr(getattr(payload, "meta", None), "date", None) != day
            or any(getattr(item, "date", None) != day for item in items)):
        return {}
    # Old closed captures could be partial. Use only observations from that
    # date. A zero-quantity bucket can still carry an explicit unit price.
    if kind == "incomplete" and not (getattr(payload, "covered_count", 0) > 0
                                    and getattr(payload, "temporal_snapshot_acceptable", True)):
        return {}
    return {nm: round(values[metric], 6) for nm, values in build_onec_stocks_lookup(payload).items()
            if str(nm) in roster and metric in values and math.isfinite(values[metric]) and values[metric] > 0}
