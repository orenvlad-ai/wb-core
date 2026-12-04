"""Observe both native stock sources for a saved nomenclature sync operation."""
from contextlib import closing
from datetime import datetime, timezone

from packages.application.business_data_cycle_dispatch import selected
from packages.application.business_data_heavy_admission import require_heavy_owner
from packages.application.official_fbs_stock_read import read_complete_official_fbs_stock
from packages.application.ready_publication import readonly
from packages.application.warehouse_stocks import WarehouseStocksBlock
from packages.application.wb_fbs_warehouse_registry import WbFbsWarehouseRegistry
from packages.business_time import current_business_date_iso


def read_source(runtime, key, accepted_at):
    require_heavy_owner(runtime.runtime_dir)
    if key == "wb":
        owner = WarehouseStocksBlock(runtime=runtime)
        payload = owner._fetch_wb_stock_snapshot(owner._opening_nomenclature_request())
        data = payload["data"]
        if not data.get("pagination_complete") or not data.get("fetched_at"):
            raise ValueError("wb_stock_snapshot_incomplete")
        return {"observed_at": data["fetched_at"], "source_digest": data["raw_rows_digest"],
                "quantities": {str(i["nm_id"]): i["quantity"] for i in payload["canonical_items"]}}

    # The selected cycle already owns the official source capture. A second
    # generation would invalidate its earlier stages. Wait for its new readback.
    owner = WbFbsWarehouseRegistry(db_path=runtime.db_path, runtime_dir=runtime.runtime_dir)
    model = owner.read_model() if selected(runtime.runtime_dir) else owner.collect()
    attempt = model.get("latest_attempt") or {}
    generation = model.get("source_generation") or {}
    if not generation.get("complete") or attempt.get("run_id") != generation.get("generation_id"):
        raise ValueError("fbs_latest_generation_incomplete")
    now = datetime.now(timezone.utc)
    with readonly(runtime.db_path) as conn:
        stock = read_complete_official_fbs_stock(conn, universe=None, day=current_business_date_iso(now),
                                                 now=now, generation_id=generation["generation_id"])
    timestamp = stock["captured_at"]
    if datetime.fromisoformat(timestamp.replace("Z", "+00:00")) < datetime.fromisoformat(accepted_at.replace("Z", "+00:00")):
        raise ValueError("fbs_waiting_for_next_official_generation")
    return {"observed_at": timestamp, "source_digest": stock["generation_digest"],
            "generation_id": stock["generation_id"],
            "quantities": {str(nm): {facility: str(qty) for facility, qty in values["facilities"].items()}
                           for nm, values in stock["skus"].items()}}


def observe(runtime, row, sources, *, on_progress):
    from packages.application import operator_nomenclature as operator
    import json
    with closing(operator.readonly(runtime.db_path)) as conn:
        last = {}
        previous = conn.execute(f"""SELECT external_json FROM {operator.TABLE}
            WHERE action='wb_sync' AND operation_id!=? AND external_json!='{{}}'
            ORDER BY accepted_at DESC,operation_id DESC""", (row["operation_id"],))
        for record in previous:
            for key, saved in json.loads(record[0]).get("native_result", {}).get("sources", {}).items():
                if saved.get("status") == "ok" and key not in last:
                    last[key] = saved
            if "wb" in last and "fbs" in last:
                break
    for key in ("wb", "fbs"):
        if sources.get(key, {}).get("status") == "ok":
            continue
        try:
            observed = read_source(runtime, key, row["accepted_at"])
            sources[key] = {**observed, "status": "ok"}
        except Exception as exc:
            sources[key] = {**last.get(key, {}), "status": "unavailable",
                            "error": operator_error(exc)}
        on_progress()
    return all(sources.get(key, {}).get("status") == "ok" for key in ("wb", "fbs"))


def operator_error(exc):
    from packages.application.supplier_shipments import _safe_barcode_error
    return _safe_barcode_error(exc)
