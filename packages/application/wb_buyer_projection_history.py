"""Read the already bound historical buyer input without silently restating it."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import json
import sqlite3
from typing import Any

KEYS = ("buyer_wallet_price_rub", "buyer_nonwallet_price_rub", "effective_nonwallet_discount")


def preserved_historical_projection(runtime: Any, business_date: str, requested_nm_ids: list[int]):
    with sqlite3.connect(f"file:{runtime.db_path}?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only=ON")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "wb_buyer_authenticated_projection_inputs" in tables:
            rows = connection.execute("SELECT cutoff_at,payload_json FROM wb_buyer_authenticated_projection_inputs WHERE business_date=?", (business_date,)).fetchall()
            if rows:
                _, serialized = max(rows, key=lambda row: datetime.fromisoformat(row[0].replace("Z", "+00:00")))
                projection = json.loads(serialized)
                projection["diagnostics"]["historical_policy"] = "preserve_latest_frozen_day_input"
                return projection
        if "sheet_vitrina_v1_ready_snapshots" not in tables:
            return None
        snapshots = connection.execute("SELECT plan_json FROM sheet_vitrina_v1_ready_snapshots ORDER BY refreshed_at DESC").fetchall()
    for (serialized,) in snapshots:
        plan = json.loads(serialized)
        dates = plan.get("date_columns", [])
        if business_date not in dates:
            continue
        sheets = plan.get("sheets", [])
        data = next((sheet for sheet in sheets if sheet.get("sheet_name") == "DATA_VITRINA"), None)
        if data is None:
            continue
        index = 2 + dates.index(business_date)
        cells = {str(row[1]): row[index] for row in data.get("rows", []) if len(row) > index}
        if not any(row_id.endswith("|buyer_wallet_price_rub") for row_id in cells):
            continue
        presentations = plan.get("metadata", {}).get("server_cell_presentation", {})
        items, attempts, times = [], {}, {}
        metric_coverage = {key: {"covered_count": 0, "fresh_count": 0, "requested_count": len(requested_nm_ids)} for key in KEYS}
        for nm_id in requested_nm_ids:
            values = {key: cells.get(f"SKU:{nm_id}|{key}") for key in KEYS}
            values = {key: value if type(value) in {int, float} else None for key, value in values.items()}
            if values[KEYS[0]] is None or values[KEYS[1]] is None:
                continue
            item = {"nm_id": nm_id, **values, "measured_at": "", "price_measured_at": "", "discount_measured_at": "",
                    "authenticated_spp": None, "account_identity": "unverified", "currency": "RUB",
                    "metric_observations": {}}
            for key in KEYS:
                saved = deepcopy(presentations.get(f"SKU:{nm_id}|{key}", {}).get(business_date, {}))
                facts = saved.get("metric_observations", [])
                fact = dict(facts[0]) if len(facts) == 1 else {}
                measured = str(fact.get("measured_at") or saved.get("source_observed_at") or "")
                # A legacy scalar cannot prove which of several equal raw
                # observations supplied its time. Leave that time unknown.
                fact.update({"measured_at": measured, "fresh_in_slot": None,
                             "state": "historical_published" if values[key] is not None else "missing"})
                item["metric_observations"][key] = fact
                item["discount_measured_at" if key == KEYS[2] else "price_measured_at"] = measured
                metric_coverage[key]["covered_count"] += int(values[key] is not None)
                if key == KEYS[0]:
                    item["measured_at"] = measured
                for attempt in saved.get("latest_attempts", []):
                    if attempt.get("nm_id") == nm_id:
                        attempts[str(nm_id)] = str(attempt.get("reason") or "")
                        times[str(nm_id)] = str(attempt.get("measured_at") or "")
            items.append(item)
        covered = {item["nm_id"] for item in items}
        missing = [nm_id for nm_id in requested_nm_ids if nm_id not in covered]
        return {"snapshot_date": business_date,
                "kind": "success" if items and all(c["covered_count"] == len(requested_nm_ids) for c in metric_coverage.values()) else "incomplete" if items else "empty",
                "requested_count": len(requested_nm_ids), "covered_count": len(items), "missing_nm_ids": missing, "items": items,
                "diagnostics": {"projection_policy": "legacy_published_cells_preserved_v1",
                    "historical_policy": "preserve_published_day_explicit_restatement_required",
                    "first_run_business_date": business_date, "first_observed_business_date": business_date if items else "",
                    "slot_started_at": "", "cutoff_at": "", "metric_coverage": metric_coverage,
                    "latest_attempt_reason_by_nm_id": attempts, "latest_attempt_measured_at_by_nm_id": times,
                    "historical_published_presentation_by_row_id": {
                        row_id: deepcopy(dated.get(business_date, {})) for row_id, dated in presentations.items()
                        if row_id.split("|", 1)[-1] in {*KEYS, "avg_effective_nonwallet_discount"}}}}
    return None
