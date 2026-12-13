#!/usr/bin/env python3
"""End-to-end contract smoke for the independent own-FBS order planner."""

from __future__ import annotations

from datetime import datetime, timezone
from dataclasses import asdict
import io
import json
import math
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import zipfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.application.factory_order_sales_history import (
    persist_sales_history_result_exact_dates,
)
from packages.application.fbs_fulfillment_order import FbsFulfillmentOrderBlock
from packages.application.inventory_planning_read_model import InventoryPlanningReadModel
from packages.application.ff_pool_cutover import MANIFESTS_TABLE
from packages.application.ff_pool_fbs_lifecycle import CURRENT_TABLE
from packages.application.ff_pool_foundation import (
    BALANCES_TABLE,
    FACILITIES_TABLE,
    FACILITY_PROFILES_TABLE,
    FEATURE_EPOCHS_TABLE,
)
from packages.application.registry_upload_db_backed_runtime import (
    RegistryUploadDbBackedRuntime,
)
from packages.application.simple_xlsx import read_first_sheet_rows
from packages.application.supplier_shipments import SupplierShipmentsBlock
from packages.application.warehouse_functional import ensure_warehouse_functional_schema
from packages.contracts.sales_funnel_history_block import (
    SalesFunnelHistoryItem,
    SalesFunnelHistorySuccess,
)
from packages.contracts.supplier_shipments import (
    ORDER_STATUS_ACCEPTED_FF,
    ORDER_STATUS_IN_TRANSIT,
    ORDER_STATUS_PRODUCTION,
)


INPUT_BUNDLE_FIXTURE = (
    ROOT
    / "artifacts"
    / "registry_upload_http_entrypoint"
    / "input"
    / "registry_upload_bundle__fixture.json"
)
NOW = datetime(2026, 4, 18, 9, 0, tzinfo=timezone.utc)
NOW_TEXT = "2026-04-18T09:00:00Z"
MOSCOW_ID = "ff-moscow"
ORENBURG_ID = "ff-orenburg"


def main() -> int:
    bundle = json.loads(INPUT_BUNDLE_FIXTURE.read_text(encoding="utf-8"))
    with TemporaryDirectory(prefix="fbs-fulfillment-order-") as raw:
        runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(raw) / "runtime")
        runtime.ingest_bundle(bundle, activated_at=NOW_TEXT)
        active_nm_ids = [
            int(item.nm_id)
            for item in runtime.load_current_state().config_v2
            if item.enabled
        ]
        assert len(active_nm_ids) >= 2
        _seed_facilities(runtime, active_nm_ids)
        _seed_sales_history(runtime, active_nm_ids)
        _seed_fbs_demand(runtime, active_nm_ids)
        _assert_target_facility_validation(runtime)
        _seed_shipments(runtime, active_nm_ids)

        block = FbsFulfillmentOrderBlock(
            runtime=runtime,
            now_factory=lambda: NOW,
            timestamp_factory=lambda: NOW_TEXT,
        )
        active_ids = [
            str(row["shipment_id"]) for row in runtime.list_supplier_shipments()
            if row["order_status"] in {ORDER_STATUS_PRODUCTION, ORDER_STATUS_IN_TRANSIT}
        ]
        assert active_ids
        with patch.object(runtime, "list_supplier_shipments", wraps=runtime.list_supplier_shipments) as headers, \
             patch.object(runtime, "load_supplier_shipment", wraps=runtime.load_supplier_shipment) as details:
            status = block.build_status()
        headers.assert_called_once_with()
        from packages.application.web_vitrina_window_read_context import WindowReadContextError
        with patch.object(block, "_load_active_skus", return_value=block._load_active_skus()), \
             patch.object(runtime.store_registry, "resolve", return_value=runtime.db_path.with_name("new-generation.sqlite3")), \
             patch.object(runtime, "list_supplier_shipments") as stale_headers:
            try:
                block.build_status()
            except WindowReadContextError as exc:
                assert "different operational generation" in str(exc)
            else:
                raise AssertionError("Changed supplier generation must interrupt the old stock read")
            stale_headers.assert_not_called()
        assert sorted(call.args[0] for call in details.call_args_list) == sorted(active_ids)
        for facility in status.facilities:
            inbound = block._remaining_inbound(
                selected_facility_id=facility["facility_id"],
                active_skus=block._load_active_skus(),
                inbound_scope="selected_facility", facilities=list(status.facilities),
            )
            assert facility["remaining_active_inbound_qty"] == inbound["total_quantity"]
            assert facility["remaining_active_inbound_shipment_count"] == inbound["included_shipment_count"]
        assert [item["nm_id"] for item in status.sku_catalog] == active_nm_ids
        assert all(item["name"] and item["category"] for item in status.sku_catalog)
        assert status.defaults["excluded_nm_ids"] == []
        canonical_item = {"nm_id": active_nm_ids[0], "is_active": True, "is_hidden": False, "product_type": "canonical_type"}
        with patch.object(runtime, "list_nomenclature_items", return_value=[canonical_item]), patch.object(runtime, "list_sku_groups", return_value=[{"group_key": "canonical_type", "label": "Категория из справочника"}]):
            catalog = block._sku_catalog(block._load_active_skus())
            assert catalog[0]["category"] == "Категория из справочника"
            assert [item["nm_id"] for item in catalog] == active_nm_ids
        with patch.object(runtime, "list_nomenclature_items", return_value=[]):
            fallback_category = block._sku_catalog(block._load_active_skus())[0]["category"]
        with patch.object(runtime, "list_nomenclature_items", return_value=[canonical_item, {**canonical_item, "product_type": "conflicting_type"}]):
            assert block._sku_catalog(block._load_active_skus())[0]["category"] == fallback_category
        wb_state = InventoryPlanningReadModel(db_path=runtime.db_path).current()["wb"]
        assert wb_state["aggregate_only"] is True
        assert wb_state["raw_total"] > 100_000
        facilities = {item["facility_id"]: item for item in status.facilities}
        assert status.wb_stock_used is False
        assert status.defaults["inbound_scope"] == "selected_facility"
        assert facilities[MOSCOW_ID]["calculation_enabled"] is True
        assert facilities[MOSCOW_ID]["available"] == 100 + 200 * (len(active_nm_ids) - 1)
        assert facilities[MOSCOW_ID]["stock_source"]["captured_at"] == NOW_TEXT
        assert facilities[MOSCOW_ID]["remaining_active_inbound_qty"] == 35
        assert facilities[ORENBURG_ID]["calculation_enabled"] is True
        assert facilities[ORENBURG_ID]["available"] == 40 * len(active_nm_ids)
        assert facilities[ORENBURG_ID]["blockers"] == []

        last_n = block.calculate(
            {
                "target_facility_id": MOSCOW_ID,
                "production_days": 10,
                "factory_to_target_ff_days": 5,
                "ff_safety_days": 3,
                "order_cycle_days": 2,
                "order_batch_qty": 50,
                "sales_history_mode": "last_n_days",
                "sales_avg_period_days": 14,
            }
        )
        assert last_n.horizon_days == 20
        assert last_n.settings.inbound_scope == "selected_facility"
        assert last_n.settings.excluded_nm_ids == ()
        assert last_n.sales_window["actual_date_from"] == "2026-04-02"
        assert last_n.sales_window["actual_date_to"] == "2026-04-17"
        assert last_n.sales_window["calendar_day_count"] == 16
        assert last_n.sales_window["outside_window_samples_used"] is True
        rows = {row.nm_id: row for row in last_n.rows}
        first = rows[active_nm_ids[0]]
        second = rows[active_nm_ids[1]]
        assert first.selected_facility_physical_fbs is None
        assert first.selected_facility_reserved_fbs is None
        assert first.selected_facility_available_fbs == 100
        assert first.remaining_active_inbound_qty == 35
        assert second.remaining_active_inbound_qty == 0
        assert first.coverage_qty == 135
        assert first.recommended_order_qty == math.ceil(
            max(first.national_daily_demand * 20 - 135, 0) / 50
        ) * 50
        assert last_n.wb_stock_used is False
        assert "wb" not in last_n.inbound_coverage
        assert last_n.inbound_coverage["unassigned_target_excluded_count"] == 0
        assert last_n.inbound_coverage["legacy_null_target_fallback_moscow_count"] == 1
        assert last_n.inbound_coverage["scope"] == "selected_facility"
        assert last_n.inbound_coverage["total_quantity"] == 35

        all_active = block.calculate(
            {
                "target_facility_id": MOSCOW_ID,
                "inbound_scope": "all_active",
                "production_days": 10,
                "factory_to_target_ff_days": 5,
                "ff_safety_days": 3,
                "order_cycle_days": 2,
                "order_batch_qty": 50,
                "sales_history_mode": "last_n_days",
                "sales_avg_period_days": 14,
            }
        )
        all_rows = {row.nm_id: row for row in all_active.rows}
        assert all_active.settings.inbound_scope == "all_active"
        assert all_active.inbound_coverage["scope"] == "all_active"
        assert all_active.inbound_coverage["total_quantity"] == 535
        assert all_active.inbound_coverage["included_shipment_count"] == 3
        assert all_active.inbound_coverage["unassigned_target_included_count"] == 1
        assert all_active.inbound_coverage[
            "explicit_other_facility_included_count"
        ] == 1
        assert all_active.inbound_coverage["unassigned_target_excluded_count"] == 0
        assert all_active.inbound_coverage[
            "explicit_other_facility_excluded_count"
        ] == 0
        assert all_rows[active_nm_ids[0]].remaining_active_inbound_qty == 535
        assert all_rows[active_nm_ids[0]].recommended_order_qty == math.ceil(
            max(all_rows[active_nm_ids[0]].national_daily_demand * 20 - 635, 0)
            / 50
        ) * 50

        custom = block.calculate(
            {
                "target_facility_id": MOSCOW_ID,
                "production_days": 10,
                "factory_to_target_ff_days": 5,
                "ff_safety_days": 3,
                "order_cycle_days": 2,
                "order_batch_qty": 50,
                "sales_history_mode": "custom_period",
                "sales_date_from": "2026-04-10",
                "sales_date_to": "2026-04-12",
            }
        )
        custom_row = {row.nm_id: row for row in custom.rows}[active_nm_ids[0]]
        assert custom.sales_window["actual_date_from"] == "2026-04-10"
        assert custom.sales_window["actual_date_to"] == "2026-04-12"
        assert custom.summary.sales_calendar_day_count == 3
        assert custom_row.used_trading_day_count == 2
        assert custom_row.excluded_sales_dates == ("2026-04-11",)
        assert custom_row.national_daily_demand == 10
        assert "2026-04-09" not in custom_row.included_sales_dates
        assert "2026-04-13" not in custom_row.included_sales_dates

        orenburg = block.calculate({"target_facility_id": ORENBURG_ID})
        assert orenburg.status == "success"
        assert orenburg.rows[0].national_daily_demand == 5
        assert orenburg.rows[0].remaining_active_inbound_qty == 500
        assert orenburg.inbound_coverage["unassigned_target_excluded_count"] == 1
        for invalid_settings, expected in (
            ({"production_days": 0}, "больше нуля"),
            ({"ff_safety_days": -1}, "не может быть отрицательным"),
            ({"order_batch_qty": 0}, "больше нуля"),
            ({"sales_avg_period_days": 0}, "больше нуля"),
            ({"inbound_scope": "unknown"}, "Охват заказов фабрике"),
        ):
            _expect_error(
                block,
                {"target_facility_id": MOSCOW_ID, **invalid_settings},
                expected,
            )
        _expect_error(
            block,
            {
                "target_facility_id": MOSCOW_ID,
                "sales_history_mode": "custom_period",
                "sales_date_from": "2026-04-10",
            },
            "обязательны",
        )
        _expect_error(
            block,
            {
                "target_facility_id": MOSCOW_ID,
                "sales_history_mode": "custom_period",
                "sales_date_from": "2026-04-12",
                "sales_date_to": "2026-04-10",
            },
            "позже",
        )
        _expect_error(
            block,
            {
                "target_facility_id": MOSCOW_ID,
                "sales_history_mode": "custom_period",
                "sales_date_from": "2026-04-19",
                "sales_date_to": "2026-04-20",
            },
            "раньше даты расчёта",
        )
        unavailable = block.calculate({"target_facility_id": MOSCOW_ID,
            "sales_history_mode": "custom_period", "sales_date_from": "2026-02-01", "sales_date_to": "2026-02-02"})
        assert unavailable.status == "partial"
        assert all(row.recommended_order_qty is None and not row.demand_available for row in unavailable.rows)
        assert unavailable.summary.total_qty == 0

        registry = runtime.list_supply_calculation_registry(
            calculation_type="fbs_fulfillment_order"
        )
        assert registry["pagination"]["total"] == 5
        record = runtime.load_supply_calculation_registry_record(custom.calculation_id)
        assert record is not None
        assert record["calculation_type"] == "fbs_fulfillment_order"
        assert record["evidence"]["contract_name"] == (
            "wb-core.supply-calculation-evidence.fbs-fulfillment-order"
        )
        assert record["evidence"]["target_facility"]["stock_source"]["generation_id"] == "official-g1"
        assert record["evidence"]["target_facility"]["lifecycle_used"] is False
        assert "formula_epoch" not in record["evidence"]["target_facility"]
        assert record["evidence"]["wb_stock_used"] is False
        assert record["evidence"]["target_facility"]["facility_id"] == MOSCOW_ID
        assert record["payload"]["settings"]["inbound_scope"] == "selected_facility"
        assert record["key_settings"]["inbound_scope"] == "selected_facility"
        assert record["evidence"]["settings"]["inbound_scope"] == "selected_facility"
        assert record["evidence"]["coverage"]["inbound"]["scope"] == (
            "selected_facility"
        )
        all_record = runtime.load_supply_calculation_registry_record(
            all_active.calculation_id
        )
        assert all_record is not None
        assert all_record["payload"]["settings"]["inbound_scope"] == "all_active"
        assert all_record["key_settings"]["inbound_scope"] == "all_active"
        assert all_record["evidence"]["coverage"]["inbound"]["scope"] == "all_active"
        assert all_record["evidence"]["result_fingerprint"] != record["evidence"][
            "result_fingerprint"
        ]
        demand = record["evidence"]["demand_basis"]
        assert demand["sales_window"]["mode"] == "custom_period"
        assert demand["sales_window"]["actual_date_from"] == "2026-04-10"
        assert demand["outside_window_samples_used"] is False
        export_bytes, export_name, _ = runtime.load_supply_calculation_registry_export(
            custom.calculation_id
        )
        export_rows = read_first_sheet_rows(export_bytes)
        assert export_name.endswith(".xlsx")
        assert export_rows[0] == [
            "nmId", "SKU description", "Barcode", "Recommended order quantity"
        ]
        assert [row[0] for row in export_rows[1:1 + len(active_nm_ids)]] == [
            str(item.nm_id) for item in custom.rows
        ]
        assert [row[3] for row in export_rows[1:1 + len(active_nm_ids)]] == [
            item.recommended_order_qty for item in custom.rows
        ]
        assert export_rows[-3:] == [
            ["Total quantity", None, None, custom.summary.total_qty],
            ["Estimated weight, kg", None, None, custom.summary.estimated_weight],
            ["Estimated volume, m³", None, None, custom.summary.estimated_volume],
        ]
        all_export_bytes, _, _ = runtime.load_supply_calculation_registry_export(
            all_active.calculation_id
        )
        with zipfile.ZipFile(io.BytesIO(all_export_bytes), "r") as archive:
            assert archive.testzip() is None
            assert 'name="Recommendation"' in archive.read(
                "xl/workbook.xml"
            ).decode("utf-8")
        all_export_rows = read_first_sheet_rows(all_export_bytes)
        assert len(all_export_rows[1:1 + len(active_nm_ids)]) == len(active_nm_ids)
        assert all_export_rows[-3][3] == all_active.summary.total_qty
        assert all_record["payload"]["inbound_coverage"]["total_quantity"] == 535
        # Source incompleteness must affect one SKU only and never become a
        # recommendation of zero units in either the table or exported order.
        from packages.application.wb_fbs_orders import STATUS_CURRENT_TABLE, OBSERVATIONS_TABLE
        with sqlite3.connect(runtime.runtime_dir/"fbs_observer"/"observations.sqlite3") as observer:
            observer.execute(f"UPDATE {STATUS_CURRENT_TABLE} SET supplier_status=NULL,wb_status=NULL WHERE order_id IN (SELECT order_id FROM {OBSERVATIONS_TABLE} WHERE nm_id=? AND warehouse_id=1 AND source_created_at LIKE '2026-04-10%')",(active_nm_ids[0],))
        isolated = block.calculate({"target_facility_id": MOSCOW_ID,
            "sales_history_mode": "custom_period", "sales_date_from": "2026-04-10", "sales_date_to": "2026-04-10"})
        assert isolated.status == "partial"
        isolated_rows = {r.nm_id:r for r in isolated.rows}
        assert isolated_rows[active_nm_ids[0]].recommended_order_qty is None
        assert isolated_rows[active_nm_ids[1]].recommended_order_qty is not None
        body, _, _ = runtime.load_supply_calculation_registry_export(isolated.calculation_id)
        exported = read_first_sheet_rows(body)
        assert str(active_nm_ids[0]) not in [r[0] for r in exported[1:-3] if r]
        assert str(active_nm_ids[1]) in [r[0] for r in exported[1:-3] if r]

        # Exclusions change the operands and saved order, not just its display.
        excluded_id = active_nm_ids[0]
        selected_payload = {**asdict(custom.settings), "excluded_nm_ids": [excluded_id, excluded_id]}
        with patch.object(block, "_demand_history", wraps=block._demand_history) as demand_read:
            selected = block.calculate(selected_payload)
        assert demand_read.call_args.args[1] == [(nm, name) for nm, name in block._load_active_skus() if nm != excluded_id]
        assert selected.settings.excluded_nm_ids == (excluded_id,)
        assert [row.nm_id for row in selected.rows] == [nm for nm in active_nm_ids if nm != excluded_id]
        assert selected.summary.total_qty == sum(row.recommended_order_qty for row in custom.rows if row.nm_id != excluded_id)
        assert selected.inbound_coverage["total_quantity"] == 0
        assert selected.facility_readiness["available"] == 200 * (len(active_nm_ids) - 1)
        assert all(row["nm_id"] != excluded_id for row in selected.facility_readiness["sku_values"])
        selected_record = runtime.load_supply_calculation_registry_record(selected.calculation_id)
        assert selected_record["payload"]["settings"]["excluded_nm_ids"] == [excluded_id]
        assert selected_record["evidence"]["settings"]["excluded_nm_ids"] == [excluded_id]
        assert all(row["nm_id"] != excluded_id for row in selected_record["evidence"]["demand_basis"]["per_sku"])
        body, _ = block.download_recommendation()
        assert [row[0] for row in read_first_sheet_rows(body)[1:-3] if row] == [str(nm) for nm in active_nm_ids if nm != excluded_id]
        assert block.build_status().last_result["settings"]["excluded_nm_ids"] == [excluded_id]
        before = runtime.list_supply_calculation_registry(calculation_type="fbs_fulfillment_order")["pagination"]["total"]
        for value in (None, "all", [True], [str(excluded_id)], [1.5], [-1], [999999999999], active_nm_ids):
            # Invalid selection fails before source reads or replacing the last-good result.
            with patch("packages.application.fbs_fulfillment_order.current_official_fbs_facilities", side_effect=AssertionError("invalid selection read sources")):
                _expect_error(block, {"target_facility_id": MOSCOW_ID, "excluded_nm_ids": value}, "SKU")
            assert runtime.load_fbs_fulfillment_order_result_state()["calculation_id"] == selected.calculation_id
        assert runtime.list_supply_calculation_registry(calculation_type="fbs_fulfillment_order")["pagination"]["total"] == before
        assert {row.nm_id for row in block.calculate({"target_facility_id": MOSCOW_ID}).rows} == set(active_nm_ids)
        # A different operator's newer calculation cannot replace the shown order's Excel.
        body, _ = block.download_recommendation(calculation_id=selected.calculation_id)
        assert [row[0] for row in read_first_sheet_rows(body)[1:-3] if row] == [str(nm) for nm in active_nm_ids if nm != excluded_id]
        for invalid_id in ("", "not-an-id", "f" * 32):
            try:
                block.download_recommendation(calculation_id=invalid_id)
            except ValueError:
                pass
            else:
                raise AssertionError("explicit invalid calculation must never fall back to latest export")
        # Newly eligible but uncollected SKU blocks ALL, not a source-certified subset.
        eligible = block._load_active_skus()
        new_id = 999999999999
        with patch.object(block, "_load_active_skus", return_value=eligible + [(new_id, "New SKU")]):
            all_status = block.build_status()
            assert not next(f for f in all_status.facilities if f["facility_id"] == MOSCOW_ID)["calculation_enabled"]
            scoped = block.build_status(excluded_nm_ids=[new_id])
            assert next(f for f in scoped.facilities if f["facility_id"] == MOSCOW_ID)["calculation_enabled"]
            assert scoped.readiness_scope == {"excluded_nm_ids": [new_id], "included_nm_ids": active_nm_ids}
            assert [item["nm_id"] for item in scoped.sku_catalog] == active_nm_ids + [new_id]
            assert block.calculate({"target_facility_id": MOSCOW_ID, "excluded_nm_ids": [new_id]}).status == "success"
        # Excluding a SKU cannot bypass corruption of the source generation's dense proof.
        from packages.application.wb_fbs_warehouse_registry import STOCK_ROWS_TABLE
        with sqlite3.connect(runtime.db_path) as conn:
            conn.execute(f"""INSERT INTO {STOCK_ROWS_TABLE}
                (run_id,seller_warehouse_id,chrt_id,nm_id,amount,evidence_digest,provenance)
                SELECT run_id,seller_warehouse_id,chrt_id+999999999999,nm_id,amount,evidence_digest,provenance
                FROM {STOCK_ROWS_TABLE} WHERE nm_id=? LIMIT 1""", (excluded_id,))
        blocked = block.build_status(excluded_nm_ids=[excluded_id])
        assert all(not f["calculation_enabled"] and f["source_blocker"] for f in blocked.facilities)

    print("fbs_fulfillment_order_supply_smoke: ok")
    return 0


def _expect_error(
    block: FbsFulfillmentOrderBlock,
    payload: dict[str, object],
    expected: str,
) -> None:
    try:
        block.calculate(payload)
    except ValueError as exc:
        assert expected in str(exc), str(exc)
    else:
        raise AssertionError(f"expected ValueError containing {expected!r}")


def _seed_facilities(
    runtime: RegistryUploadDbBackedRuntime,
    active_nm_ids: list[int],
) -> None:
    with sqlite3.connect(runtime.db_path) as conn:
        ensure_warehouse_functional_schema(conn)
        for nm_id in active_nm_ids:
            if conn.execute(
                "SELECT 1 FROM sheet_vitrina_v1_nomenclature_items "
                "WHERE is_active=1 AND is_hidden=0 AND nm_id=?",
                (nm_id,),
            ).fetchone() is None:
                conn.execute(
                    """INSERT INTO sheet_vitrina_v1_nomenclature_items(
                           item_id,is_active,is_hidden,nm_id,nomenclature_name,
                           product_type,match_key,aliases_json,created_at,updated_at
                       ) VALUES(?,1,0,?,?,?,?,'[]',?,?)""",
                    (
                        f"fbs-smoke-nm-{nm_id}",
                        nm_id,
                        f"FBS Smoke {nm_id}",
                        "fixture",
                        f"fbs-smoke-{nm_id}",
                        NOW_TEXT,
                        NOW_TEXT,
                    ),
                )
        conn.execute(
            f"INSERT INTO {FEATURE_EPOCHS_TABLE}(epoch,writer_enabled,reader_enabled,source_revision,created_at,metadata_json) VALUES(9,1,1,'fbs-smoke',?,'{{}}')",
            (NOW_TEXT,),
        )
        for facility_id, code, name, city in (
            (MOSCOW_ID, "FF-MOSCOW", "FF Москва", "Москва"),
            (ORENBURG_ID, "FF-ORENBURG", "FF Оренбург", "Оренбург"),
        ):
            conn.execute(
                f"INSERT INTO {FACILITIES_TABLE}(facility_id,code,name,active,display_timezone,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (facility_id, code, name, 1, "Asia/Yekaterinburg", NOW_TEXT, NOW_TEXT),
            )
            conn.execute(
                f"INSERT INTO {FACILITY_PROFILES_TABLE}(facility_id,city,future_fields_json,created_at,updated_at) VALUES(?,?,'{{}}',?,?)",
                (facility_id, city, NOW_TEXT, NOW_TEXT),
            )
        for index, nm_id in enumerate(active_nm_ids):
            conn.execute(
                f"""INSERT INTO {BALANCES_TABLE}(
                       facility_id,pool,nm_id,projection_epoch,quantity,capital_rub,wac_rub,
                       source_watermark,updated_at
                   ) VALUES(?,'FBS',?,9,?,'0',NULL,'fbs-smoke',?)""",
                (MOSCOW_ID, nm_id, 100 if index == 0 else 200, NOW_TEXT),
            )
        conn.execute(
            f"""INSERT INTO {MANIFESTS_TABLE}(
                   cutover_id,manifest_digest,deployed_sha,cutover_at,business_date,feature_epoch,
                   aggregate_revision,aggregate_digest,detail_digest,observation_watermark_sequence,
                   observation_watermark_digest,mapping_digest,fbw_origins_digest,
                   control_evidence_digest,non_target_digest,opening_document_id,
                   source_snapshot_digest,created_at,manifest_json
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "cutover-fbs-smoke", "sha256:manifest", "a" * 40, NOW_TEXT,
                "2026-04-18", 9, "fbs-smoke", "sha256:aggregate", "sha256:detail",
                1, "sha256:watermark", "sha256:mapping", "sha256:fbw",
                "sha256:control", "sha256:non-target", "opening-fbs-smoke",
                "sha256:source", NOW_TEXT, "{}",
            ),
        )
        conn.execute(
            f"""INSERT INTO {CURRENT_TABLE}(
                   cutover_id,order_id,state,episode_sequence,source_revision,status_digest,
                   supplier_status,wb_status,facility_id,pool,nm_id,quantity,frozen_wac_rub,
                   debit_event_id,updated_at
               ) VALUES('cutover-fbs-smoke',7001,'reserved',1,'sha256:order','sha256:status',
                        'confirm','waiting',?,'FBS',?,30,'0','',?)""",
            (MOSCOW_ID, active_nm_ids[0], NOW_TEXT),
        )
        conn.execute(
            "INSERT INTO sheet_vitrina_v1_warehouse_functional_active(slot,version_id,updated_at) VALUES(1,'aggregate-only-fbs',?)",
            (NOW_TEXT,),
        )
        aggregate_rows = [
            {
                "nmId": nm_id,
                "warehouseId": -999999,
                "warehouseName": "Склад WB",
                "regionName": "Склад WB",
                "quantity": 100_000 + index,
            }
            for index, nm_id in enumerate(active_nm_ids)
        ]
        conn.execute(
            """INSERT INTO sheet_vitrina_v1_warehouse_wb_snapshots(
                   snapshot_id,version_id,fetched_at,snapshot_date,requested_nm_ids_json,
                   pagination_complete,page_count,page_offsets_json,raw_row_count,raw_rows_digest,
                   raw_rows_json,items_json,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "aggregate-only-fbs",
                "aggregate-only-fbs",
                NOW_TEXT,
                "2026-04-18",
                json.dumps(active_nm_ids),
                1,
                1,
                "[0]",
                len(aggregate_rows),
                "sha256:aggregate-only-fbs",
                json.dumps(aggregate_rows, ensure_ascii=False),
                json.dumps(
                    [
                        {"nm_id": row["nmId"], "quantity": row["quantity"]}
                        for row in aggregate_rows
                    ]
                ),
                NOW_TEXT,
            ),
        )
        conn.commit()
    _seed_official_stock(runtime, active_nm_ids)


def _seed_official_stock(runtime, nm_ids):
    from packages.application.wb_fbs_warehouse_registry import (
        ensure_wb_fbs_warehouse_registry_schema, REGISTRY_RUNS_TABLE, STOCK_RUNS_TABLE,
        STOCK_ROWS_TABLE, WAREHOUSE_MAPPINGS_TABLE, COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
    )
    with sqlite3.connect(runtime.db_path) as conn:
        ensure_wb_fbs_warehouse_registry_schema(conn)
        def insert(table, values):
            conn.execute(f"INSERT INTO {table}({','.join(values)}) VALUES({','.join('?' for _ in values)})", tuple(values.values()))
        warehouses = [dict(facility_id=f, mapping_id="official-"+f, seller_warehouse_id=i)
                      for i, f in enumerate([MOSCOW_ID, ORENBURG_ID], 1)]
        insert(REGISTRY_RUNS_TABLE, dict(run_id="official-g1", status="success", complete=1,
            started_at=NOW_TEXT, completed_at=NOW_TEXT, warehouse_count=2, office_count=2,
            source_digest="official-g1", policy_version=COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
            catalog_scope_json=json.dumps(dict(complete=True, requested_chrt_count=len(nm_ids), active_nm_id_count=len(nm_ids))),
            warehouse_scope_json=json.dumps(dict(complete=True, warehouse_count=2, warehouses=warehouses)), generation_digest="official-g1"))
        for w in warehouses:
            insert(WAREHOUSE_MAPPINGS_TABLE, dict(**w, mapping_digest="official", active=1, created_at=NOW_TEXT, created_by="fixture"))
            run_id="stock-"+w["facility_id"]
            insert(STOCK_RUNS_TABLE, dict(run_id=run_id, registry_run_id="official-g1", seller_warehouse_id=w["seller_warehouse_id"],
                status="success", complete=1, snapshot_at=NOW_TEXT, requested_chrt_count=len(nm_ids), returned_chrt_count=len(nm_ids),
                identity_scope_json="{}", source_digest=run_id, policy_version=COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
                explicit_chrt_count=len(nm_ids), omitted_zero_count=0, dense_row_count=len(nm_ids)))
            for i,nm in enumerate(nm_ids):
                insert(STOCK_ROWS_TABLE, dict(run_id=run_id, seller_warehouse_id=w["seller_warehouse_id"], chrt_id=nm, nm_id=nm,
                    amount=(100 if i==0 else 200) if w["facility_id"]==MOSCOW_ID else 40, evidence_digest="fixture", provenance="explicit_wb_row"))


def _seed_sales_history(
    runtime: RegistryUploadDbBackedRuntime,
    active_nm_ids: list[int],
) -> None:
    items: list[SalesFunnelHistoryItem] = []
    for day in range(1, 18):
        snapshot_date = f"2026-04-{day:02d}"
        for index, nm_id in enumerate(active_nm_ids):
            value = 20.0 + index
            if day in {10, 12}:
                value = 10.0 + index
            elif day == 11:
                value = 1.0
            elif day in {9, 13}:
                value = 1000.0
            items.append(
                SalesFunnelHistoryItem(
                    date=snapshot_date,
                    nm_id=nm_id,
                    metric="orderCount",
                    value=value,
                )
            )
    persist_sales_history_result_exact_dates(
        runtime=runtime,
        payload=SalesFunnelHistorySuccess(
            kind="success",
            date_from="2026-04-01",
            date_to="2026-04-17",
            count=len(items),
            items=items,
        ),
        captured_at=NOW_TEXT,
    )


def _seed_fbs_demand(runtime, active_nm_ids):
    from apps.fbs_demand_history_smoke import seed_observer, receipt
    orders=[]
    oid=0
    for day in range(1,18):
        for index,nm in enumerate(active_nm_ids):
            value=20+index
            if day in {10,12}: value=10+index
            elif day==11: value=1
            elif day in {9,13}: value=40
            for warehouse,count in [(1,value),(2,5)]:
                for _ in range(count):
                    oid+=1
                    orders.append((oid,f"2026-04-{day:02d}",warehouse,nm,"complete","sold",True))
    seed_observer(runtime.runtime_dir/"fbs_observer"/"observations.sqlite3",
        [receipt("2026-04-01","2026-04-18")],orders)


def _assert_target_facility_validation(
    runtime: RegistryUploadDbBackedRuntime,
) -> None:
    runtime.save_supplier_shipment_upload(
        upload_id="target-validation-upload",
        created_at=NOW_TEXT,
        source_filename="target-validation.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        source_file_sha256="sha256:target-validation",
        source_file_path="",
        parser_version="smoke",
        parsed_payload={
            "shipment_date": "2026-04-20",
            "metadata": {},
            "lines": [],
            "warnings": [],
            "errors": [],
        },
    )
    block = SupplierShipmentsBlock(
        runtime=runtime,
        timestamp_factory=lambda: NOW_TEXT,
    )
    options = block.list_shipments()["target_facility_options"]
    assert {item["facility_id"] for item in options} == {MOSCOW_ID, ORENBURG_ID}
    for target, expected in (
        ("", "обязательно выберите целевой фулфилмент"),
        ("inactive-or-missing", "не существует или не active"),
    ):
        try:
            block.create_shipment(
                {
                    "upload_id": "target-validation-upload",
                    "shipment_date": "2026-04-20",
                    "target_facility_id": target,
                }
            )
        except ValueError as exc:
            assert expected in str(exc), str(exc)
        else:
            raise AssertionError("new supplier order target validation must fail closed")


def _seed_shipments(
    runtime: RegistryUploadDbBackedRuntime,
    active_nm_ids: list[int],
) -> None:
    for shipment_id, target_id, quantity, status, line_match_status in (
        ("legacy-null-target", None, 20, ORDER_STATUS_PRODUCTION, "matched"),
        ("explicit-moscow", MOSCOW_ID, 15, ORDER_STATUS_IN_TRANSIT, "matched"),
        ("explicit-orenburg", ORENBURG_ID, 500, ORDER_STATUS_IN_TRANSIT, "matched"),
        ("accepted-moscow", MOSCOW_ID, 400, ORDER_STATUS_ACCEPTED_FF, "matched"),
        ("unmatched-active", MOSCOW_ID, 1000, ORDER_STATUS_PRODUCTION, "unmatched"),
    ):
        runtime.save_supplier_shipment(
            header={
                "shipment_id": shipment_id,
                "created_at": NOW_TEXT,
                "updated_at": NOW_TEXT,
                "shipment_date": "2026-04-20",
                "actual_shipment_date": (
                    "2026-04-20"
                    if status in {ORDER_STATUS_IN_TRANSIT, ORDER_STATUS_ACCEPTED_FF}
                    else ""
                ),
                "actual_ff_acceptance_date": (
                    "2026-04-25" if status == ORDER_STATUS_ACCEPTED_FF else ""
                ),
                "target_facility_id": target_id,
                "target_facility_name": "",
                "order_status": status,
                "invoice_no": shipment_id,
                "invoice_date": "2026-04-17",
                "currency": "RMB",
                "product_qty_total": quantity,
                "product_amount_total": quantity,
                "extras_amount_total": 0,
                "invoice_amount_total": quantity,
                "declared_invoice_total": quantity,
                "match_status": "all_matched",
                "source_filename": shipment_id + ".xlsx",
                "warnings": [],
                "errors": [],
            },
            lines=[
                {
                    "line_id": shipment_id + "-line",
                    "line_type": "product",
                    "sort_order": 1,
                    "source_no": "1",
                    "model_raw": "SKU",
                    "internal_nm_id": active_nm_ids[0],
                    "internal_name": "SKU",
                    "qty": quantity,
                    "unit_price": 1,
                    "amount": quantity,
                    "currency": "RMB",
                    "comment": "",
                    "match_status": line_match_status,
                    "manual_override": False,
                    "raw": {},
                }
            ] + ([
                {
                    "line_id": shipment_id + "-zero-line",
                    "line_type": "product",
                    "sort_order": 2,
                    "source_no": "2",
                    "model_raw": "ZERO",
                    "internal_nm_id": active_nm_ids[0],
                    "internal_name": "ZERO",
                    "qty": 0,
                    "unit_price": 1,
                    "amount": 0,
                    "currency": "RMB",
                    "comment": "",
                    "match_status": "matched",
                    "manual_override": False,
                    "raw": {},
                }
            ] if shipment_id == "explicit-moscow" else []),
        )


if __name__ == "__main__":
    raise SystemExit(main())
