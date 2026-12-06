"""Integration smoke-check для split refresh/read в sheet_vitrina_v1."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
from urllib import error, parse as urllib_parse, request as urllib_request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.adapters.registry_upload_http_entrypoint import (
    DEFAULT_SHEET_JOB_PATH,
    DEFAULT_SHEET_LOAD_PATH,
    DEFAULT_SHEET_PLAN_PATH,
    DEFAULT_SHEET_REFRESH_PATH,
    DEFAULT_SHEET_STATUS_PATH,
    DEFAULT_SHEET_OPERATOR_UI_PATH,
    DEFAULT_UPLOAD_PATH,
    build_registry_upload_http_server,
)
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
from packages.application.sheet_vitrina_v1_live_plan import (
    SheetVitrinaV1LivePlanBlock,
    TEMPORAL_ROLE_ACCEPTED_CURRENT,
)
from packages.contracts.registry_upload_http_entrypoint import RegistryUploadHttpEntrypointConfig
from packages.contracts.stocks_block import StocksItem, StocksSuccess

INPUT_BUNDLE_FIXTURE = (
    ROOT / "artifacts" / "registry_upload_http_entrypoint" / "input" / "registry_upload_bundle__fixture.json"
)
FIXTURE_BUNDLE = json.loads(INPUT_BUNDLE_FIXTURE.read_text(encoding="utf-8"))
PROBE_NM_ID = next(int(item["nm_id"]) for item in FIXTURE_BUNDLE["config_v2"] if item["enabled"])
ACTIVATED_AT = "2026-04-13T12:00:03Z"
REFRESHED_AT = "2026-04-13T12:05:00Z"
AS_OF_DATE = "2026-04-12"
TODAY_CURRENT_DATE = "2026-04-13"
MATURE_BUYOUT_BOUNDARY_DATE = "2026-04-07"
SERVER_NOW = datetime(2026, 4, 13, 8, 0, tzinfo=timezone.utc)
CURRENT_ONLY_SOURCE_KEYS = {"prices_snapshot", "ads_bids", "card_rating"}
ACCEPTED_CURRENT_CAPTURED_AT = "2026-04-12T15:05:00Z"


class CountingBlock:
    def __init__(self, source_key: str) -> None:
        self.source_key = source_key
        self.request_dates: list[str] = []

    def execute(self, request: object) -> SimpleNamespace:
        request_date = _request_date(request)
        self.request_dates.append(request_date)
        if self.source_key == "stocks":
            # A successful stock snapshot covers the authoritative catalog,
            # including zero-activity identities, not only the probe SKU.
            nm_ids = request.nm_ids
            return SimpleNamespace(result=StocksSuccess(
                kind="success", snapshot_date=request_date, count=len(nm_ids),
                items=[StocksItem(nm_id, 7, 7, 0, 0, 0, 0, 0) for nm_id in nm_ids],
                warehouse_granularity_complete=False,
            ))
        if self.source_key == "fin_report_daily":
            from apps.finance_daily_report_contract_smoke import Fixtures, row
            # Exercise the real finance adapter and proof validator with a full
            # requested roster and terminal 204 after the observed report page.
            with TemporaryDirectory(prefix="refresh-read-finance-") as directory:
                payload = Fixtures(Path(directory)).run(
                    [row(index + 1, nm_id, rrDate=request_date)
                     for index, nm_id in enumerate(request.nm_ids)],
                    roster=request.nm_ids, snapshot_date=request_date,
                )
            return SimpleNamespace(result=payload)
        payload = SimpleNamespace(
            kind="success",
            items=_build_items(self.source_key),
            snapshot_date=request_date,
            date=request_date,
            date_from=request_date,
            date_to=request_date,
            detail=f"{self.source_key} synthetic success for {request_date}",
            storage_total=None,
        )
        return SimpleNamespace(result=payload)


class OnecCountingBlock:
    source_key = "onec_stocks"

    def __init__(self) -> None:
        self.request_dates: list[str] = []

    def execute(self, request: object) -> SimpleNamespace:
        request_date = _request_date(request)
        self.request_dates.append(request_date)
        payload = SimpleNamespace(
            kind="success",
            items=[
                SimpleNamespace(
                    nm_id=PROBE_NM_ID,
                    stage_name=stage_key,
                    canonical_stage_code=stage_key,
                    qty=1.0,
                    unit_cost_rub=1.0,
                    cost_total_rub=1.0,
                )
                for stage_key in ("CHINA_TO_FF", "FF_STOCK", "FF_TO_WB", "WB_STOCK")
            ],
            snapshot_date=request_date,
            date=request_date,
            date_from=request_date,
            date_to=request_date,
            detail=f"onec_stocks synthetic success for refresh/read split smoke {request_date}",
            item_count=1,
            stage_count=1,
        )
        return SimpleNamespace(result=payload)


class _NoopClosedDayWebSourceSync:
    def ensure_closed_day_snapshot(self, *, source_key: str, snapshot_date: str) -> None:
        return


def _build_items(source_key: str) -> list[SimpleNamespace]:
    if source_key == "seller_funnel_snapshot":
        return [SimpleNamespace(nm_id=PROBE_NM_ID, view_count=11, open_card_count=3)]
    if source_key == "web_source_snapshot":
        return [SimpleNamespace(nm_id=PROBE_NM_ID, views_current=7, ctr_current=0.21, orders_current=2)]
    if source_key == "sales_funnel_history":
        return [SimpleNamespace(nm_id=PROBE_NM_ID, add_to_cart_count=5, orders_count=2)]
    if source_key == "prices_snapshot":
        return [SimpleNamespace(nm_id=PROBE_NM_ID, price_seller=219.0, price_seller_discounted=199.0)]
    if source_key == "card_rating":
        return [SimpleNamespace(nm_id=PROBE_NM_ID, card_rating=4.75, card_rating_raw="4.75", observed_at=REFRESHED_AT)]
    if source_key == "ads_bids":
        return [SimpleNamespace(nm_id=PROBE_NM_ID, ads_bid_search=12.0, ads_bid_recommendations=9.0)]
    if source_key in {"sf_period", "spp", "ads_compact"}:
        return [SimpleNamespace(nm_id=PROBE_NM_ID)]
    return []


def main() -> None:
    bundle = dict(FIXTURE_BUNDLE)
    with TemporaryDirectory(prefix="sheet-vitrina-refresh-read-split-") as tmp:
        runtime_dir = Path(tmp) / "runtime"
        runtime = RegistryUploadDbBackedRuntime(runtime_dir=runtime_dir)
        # Stock collection owns the full nomenclature scope, independently of
        # the reporting bundle. Seed this fixture's catalog rather than bypass
        # the current unknown/empty-catalog guard in the live source adapter.
        for item in bundle["config_v2"]:
            if item["enabled"]:
                runtime.save_nomenclature_item({
                    "item_id": f"fixture-{item['nm_id']}", "nm_id": int(item["nm_id"]),
                    "our_sku": f"fixture-{item['nm_id']}", "is_active": True,
                    "created_at": ACTIVATED_AT, "updated_at": ACTIVATED_AT,
                })
        _seed_prior_accepted_current_snapshots(runtime)
        entrypoint = RegistryUploadHttpEntrypoint(
            runtime_dir=runtime_dir,
            runtime=runtime,
            activated_at_factory=lambda: ACTIVATED_AT,
            refreshed_at_factory=lambda: REFRESHED_AT,
            now_factory=lambda: SERVER_NOW,
        )
        counters = _build_counting_blocks()
        entrypoint.sheet_plan_block = SheetVitrinaV1LivePlanBlock(
            runtime=runtime,
            now_factory=lambda: SERVER_NOW,
            closed_day_web_source_sync=_NoopClosedDayWebSourceSync(),
            **counters,
        )

        port = _reserve_free_port()
        config = RegistryUploadHttpEntrypointConfig(
            host="127.0.0.1",
            port=port,
            upload_path=DEFAULT_UPLOAD_PATH,
            sheet_plan_path=DEFAULT_SHEET_PLAN_PATH,
            sheet_refresh_path=DEFAULT_SHEET_REFRESH_PATH,
            sheet_status_path=DEFAULT_SHEET_STATUS_PATH,
            sheet_operator_ui_path=DEFAULT_SHEET_OPERATOR_UI_PATH,
            runtime_dir=runtime_dir,
        )
        server = build_registry_upload_http_server(config, entrypoint=entrypoint)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            upload_url = f"http://127.0.0.1:{config.port}{config.upload_path}"
            plan_url = f"http://127.0.0.1:{config.port}{config.sheet_plan_path}"
            load_url = f"http://127.0.0.1:{config.port}{DEFAULT_SHEET_LOAD_PATH}"
            operator_ui_url = f"http://127.0.0.1:{config.port}{config.sheet_operator_ui_path}?embedded_tab=vitrina"

            operator_ui_status, operator_ui_html = _get_text(operator_ui_url)
            if operator_ui_status != 200:
                raise AssertionError(f"operator UI must return 200, got {operator_ui_status}")
            if (
                "Обновление данных" not in operator_ui_html
                or "Загрузить данные" not in operator_ui_html
                or "Legacy Google Sheets" not in operator_ui_html
                or "архивирован" not in operator_ui_html
            ):
                raise AssertionError("operator UI must expose the expected operator controls")
            if (
                "Ручная загрузка данных" not in operator_ui_html
                or "Лог" not in operator_ui_html
                or "Последняя удачная загрузка" not in operator_ui_html
                or "Legacy Google Sheets" not in operator_ui_html
            ):
                raise AssertionError("operator UI must keep the compact manual/log chrome")
            if "Скачать лог" not in operator_ui_html or "max-height: 420px" not in operator_ui_html:
                raise AssertionError("operator UI must expose log download control and fixed-height log viewport")
            if "Автообновления" not in operator_ui_html or "Часовой пояс" not in operator_ui_html:
                raise AssertionError("operator UI must expose the compact auto-update block")
            if (
                "Автоцепочка" not in operator_ui_html
                or "Последний автозапуск" not in operator_ui_html
                or "Статус последнего автозапуска" not in operator_ui_html
                or "Последнее успешное автообновление" not in operator_ui_html
            ):
                raise AssertionError("operator UI must expose auto-update labels in Russian")
            if "Снимок пока не подготовлен." not in operator_ui_html:
                raise AssertionError("operator UI must keep the Russian empty-state helper text")
            if (
                "UTC yesterday" in operator_ui_html
                or "server-side refresh" in operator_ui_html
                or "Ready snapshot пока не materialized." in operator_ui_html
            ):
                raise AssertionError("operator UI must not keep the stale explanatory date subtitle")
            operator_ui_config = _extract_operator_ui_config(operator_ui_html)
            if operator_ui_config["refresh_path"] != config.sheet_refresh_path:
                raise AssertionError("operator UI must point to the existing refresh endpoint")
            if operator_ui_config["load_path"] != DEFAULT_SHEET_LOAD_PATH:
                raise AssertionError("operator UI must point to the existing load endpoint")
            if operator_ui_config["status_path"] != config.sheet_status_path:
                raise AssertionError("operator UI must point to the cheap status endpoint")
            if operator_ui_config["job_path"] != DEFAULT_SHEET_JOB_PATH:
                raise AssertionError("operator UI must point to the operator job endpoint")
            refresh_url = f"http://127.0.0.1:{config.port}{operator_ui_config['refresh_path']}"
            status_url = (
                f"http://127.0.0.1:{config.port}{operator_ui_config['status_path']}"
                f"?{urllib_parse.urlencode({'as_of_date': AS_OF_DATE})}"
            )

            upload_status, upload_payload = _post_json(upload_url, bundle)
            if upload_status != 200 or upload_payload["status"] != "accepted":
                raise AssertionError(f"fixture upload must be accepted, got {upload_status} {upload_payload}")

            missing_load_status, missing_load_payload = _post_json(load_url, {"as_of_date": AS_OF_DATE})
            if missing_load_status != 410 or missing_load_payload.get("status") != "archived":
                raise AssertionError(f"legacy load must be archived before refresh, got {missing_load_status} {missing_load_payload}")
            if any(block.request_dates for block in counters.values()):
                raise AssertionError("archived load path must not trigger heavy source blocks")

            missing_status, missing_payload = _get_json(f"{plan_url}?{urllib_parse.urlencode({'as_of_date': AS_OF_DATE})}")
            if missing_status != 422 or "ready snapshot missing" not in str(missing_payload.get("error", "")):
                raise AssertionError("cheap read endpoint must report missing ready snapshot before refresh")

            pre_refresh_status, pre_refresh_payload = _get_json(status_url)
            if pre_refresh_status != 422 or "ready snapshot missing" not in str(pre_refresh_payload.get("error", "")):
                raise AssertionError("cheap status endpoint must report missing ready snapshot before refresh")
            _assert_server_context(pre_refresh_payload.get("server_context") or {})
            if pre_refresh_payload.get("manual_context") != _expected_manual_context():
                raise AssertionError("cheap status endpoint must expose empty manual timestamps before refresh")

            refresh_status, refresh_payload = _post_json(refresh_url, {"as_of_date": AS_OF_DATE})
            if refresh_status != 200:
                raise AssertionError(f"refresh endpoint must return 200, got {refresh_status}")
            if refresh_payload["status"] != "success":
                raise AssertionError("refresh endpoint must report success")
            if refresh_payload["refreshed_at"] != REFRESHED_AT:
                raise AssertionError("refresh_result refreshed_at mismatch")
            if refresh_payload["as_of_date"] != AS_OF_DATE:
                raise AssertionError("refresh_result as_of_date mismatch")
            if refresh_payload["date_columns"] != [AS_OF_DATE, TODAY_CURRENT_DATE]:
                raise AssertionError("refresh_result date_columns mismatch")
            refresh_diagnostics = refresh_payload.get("refresh_diagnostics") or {}
            if refresh_diagnostics.get("execution_mode") != "manual_operator":
                raise AssertionError("refresh_result must expose manual refresh diagnostics")
            if refresh_diagnostics.get("as_of_date") != AS_OF_DATE:
                raise AssertionError("refresh diagnostics must expose the effective as_of_date")
            required_phases = {
                "resolve_effective_date",
                "load_registry_state",
                "build_plan_total",
                "current_web_source_sync",
                "load_live_sources_total",
                "materialize_data_vitrina",
                "materialize_status",
                "save_ready_snapshot",
                "save_operator_state",
                "job_finalize",
            }
            actual_phases = {
                str(item.get("phase_key") or "")
                for item in refresh_diagnostics.get("phase_summary") or []
                if isinstance(item, dict)
            }
            if not required_phases.issubset(actual_phases):
                raise AssertionError(f"refresh diagnostics missing required phases: {required_phases - actual_phases}")
            _assert_server_context(refresh_payload["server_context"])
            refresh_manual_context = refresh_payload.get("manual_context") or {}
            if refresh_manual_context.get("last_successful_manual_refresh_at") != "2026-04-13T17:05:00+05:00":
                raise AssertionError("refresh_result must expose the updated manual refresh timestamp")
            if refresh_manual_context.get("last_successful_manual_load_at") != "":
                raise AssertionError("refresh_result must keep manual load timestamp empty")
            refresh_manual_result = refresh_manual_context.get("last_manual_refresh_result") or {}
            if refresh_manual_result.get("technical_status") != "success":
                raise AssertionError("refresh_result must persist technical refresh completion")
            if refresh_manual_result.get("semantic_status") != "warning":
                source_statuses = [
                    (str(item.get("source_key") or ""), str(item.get("status") or ""))
                    for item in refresh_payload.get("source_outcomes") or []
                    if isinstance(item, dict)
                ]
                raise AssertionError(
                    "refresh_result must persist semantic warning for preserved sources, "
                    f"got {refresh_manual_context}, source_statuses={source_statuses}"
                )
            if refresh_manual_context.get("last_manual_load_result") is not None:
                raise AssertionError("refresh_result must not invent a manual load result")
            if [slot["slot_key"] for slot in refresh_payload["temporal_slots"]] != [
                "yesterday_closed",
                "today_current",
            ]:
                raise AssertionError("refresh_result temporal_slots mismatch")
            _assert_counting_calls(counters)

            status_after_refresh, status_payload = _get_json(status_url)
            if status_after_refresh != 200:
                raise AssertionError(f"status endpoint must return 200 after refresh, got {status_after_refresh}")
            if status_payload["snapshot_id"] != refresh_payload["snapshot_id"]:
                raise AssertionError("status endpoint must return persisted refresh metadata")
            if status_payload["refreshed_at"] != REFRESHED_AT:
                raise AssertionError("status endpoint refreshed_at mismatch")
            if status_payload["sheet_row_counts"] != refresh_payload["sheet_row_counts"]:
                raise AssertionError("status endpoint row counts must match refresh result")
            if status_payload["status"] != "warning" or status_payload.get("technical_status") != "success":
                raise AssertionError(f"status endpoint must separate semantic warning from technical success, got {status_payload}")
            if status_payload["date_columns"] != [AS_OF_DATE, TODAY_CURRENT_DATE]:
                raise AssertionError("status endpoint must expose both materialized dates")
            _assert_server_context(status_payload["server_context"])
            if status_payload.get("manual_context") != refresh_payload.get("manual_context"):
                raise AssertionError("status endpoint must expose the same manual refresh timestamp after refresh")

            plan_status, plan_payload = _get_json(f"{plan_url}?{urllib_parse.urlencode({'as_of_date': AS_OF_DATE})}")
            if plan_status != 200:
                raise AssertionError(f"plan read endpoint must return 200 after refresh, got {plan_status}")
            if plan_payload["snapshot_id"] != refresh_payload["snapshot_id"]:
                raise AssertionError("read endpoint must return the persisted ready snapshot")
            if plan_payload["date_columns"] != [AS_OF_DATE, TODAY_CURRENT_DATE]:
                raise AssertionError("plan endpoint must expose both materialized dates")
            plan_diagnostics = (plan_payload.get("metadata") or {}).get("refresh_diagnostics") or {}
            if plan_diagnostics.get("duration_ms") is None:
                raise AssertionError("ready snapshot metadata must persist refresh duration diagnostics")
            source_slots = {
                (str(item.get("source_key") or ""), str(item.get("slot_kind") or "")): item
                for item in plan_diagnostics.get("source_slots") or []
                if isinstance(item, dict)
            }
            if source_slots[("prices_snapshot", "yesterday_closed")].get("origin") != "current_rollover":
                raise AssertionError("diagnostics must classify prices yesterday_closed as current_rollover")
            if source_slots[("stocks", "today_current")].get("origin") != "not_supported":
                raise AssertionError("diagnostics must classify stocks today_current as not_supported")
            if not plan_diagnostics.get("source_summary"):
                raise AssertionError("ready snapshot metadata must persist per-source diagnostics summary")
            if any(
                block.request_dates != _expected_request_dates(block.source_key)
                for block in counters.values()
            ):
                raise AssertionError("cheap read endpoint must not trigger heavy source blocks after refresh")
            status_sheet = next(sheet for sheet in plan_payload["sheets"] if sheet["sheet_name"] == "STATUS")
            status_rows = {row[0]: row for row in status_sheet["rows"]}
            if status_rows["stocks[yesterday_closed]"][1] != "success":
                raise AssertionError("stocks yesterday_closed must materialize historical closed-day data")
            if status_rows["stocks[today_current]"][1] != "not_available":
                raise AssertionError("stocks today_current must stay truthfully non-required")
            if status_rows["prices_snapshot[yesterday_closed]"][1] != "success":
                raise AssertionError("prices yesterday_closed must materialize the prior accepted current snapshot")
            if "accepted_closed_from_prior_current_snapshot" not in str(status_rows["prices_snapshot[yesterday_closed]"][10]):
                raise AssertionError("prices yesterday_closed must explain accepted-current rollover semantics")
            if status_rows["prices_snapshot[today_current]"][1] != "success":
                raise AssertionError("prices today_current must materialize current data")
            if status_rows["ads_bids[yesterday_closed]"][1] != "success":
                raise AssertionError("ads_bids yesterday_closed must materialize the prior accepted current snapshot")
            if "accepted_closed_from_prior_current_snapshot" not in str(status_rows["ads_bids[yesterday_closed]"][10]):
                raise AssertionError("ads_bids yesterday_closed must explain accepted-current rollover semantics")
            if status_rows["ads_bids[today_current]"][1] != "success":
                raise AssertionError("ads_bids today_current must materialize current data")
            if status_rows["onec_stocks[yesterday_closed]"][1] != "success":
                raise AssertionError("1C yesterday_closed must materialize from a date-specific 1C request")
            if status_rows["onec_stocks[yesterday_closed]"][3] != AS_OF_DATE:
                raise AssertionError("1C yesterday_closed must keep matching date lineage")
            if status_rows["onec_stocks[today_current]"][1] != "success":
                raise AssertionError("1C today_current must materialize current stock-capital snapshot")
            if status_rows["onec_stocks[today_current]"][3] != TODAY_CURRENT_DATE:
                raise AssertionError("1C today_current must keep matching date lineage")
            if status_rows["seller_funnel_snapshot[yesterday_closed]"][1] != "success":
                raise AssertionError("dual-day source must materialize yesterday_closed")
            if status_rows["seller_funnel_snapshot[today_current]"][1] != "success":
                raise AssertionError("dual-day source must materialize today_current")
            data_sheet = next(sheet for sheet in plan_payload["sheets"] if sheet["sheet_name"] == "DATA_VITRINA")
            if data_sheet["header"] != ["label", "key", AS_OF_DATE, TODAY_CURRENT_DATE]:
                raise AssertionError("DATA_VITRINA plan header must contain yesterday + today")
            data_rows = {row[1]: row for row in data_sheet["rows"]}
            if data_rows[f"SKU:{PROBE_NM_ID}|price_seller_discounted"][2:] != [189.0, 199.0]:
                raise AssertionError(
                    "DATA_VITRINA must keep prior accepted price in yesterday_closed and current price in today_current"
                )
            if data_rows[f"SKU:{PROBE_NM_ID}|ads_bid_search"][2:] != [10.0, 12.0]:
                raise AssertionError(
                    "DATA_VITRINA must keep prior accepted ads bid in yesterday_closed and current bid in today_current"
                )

            archived_load_status, archived_load_payload = _post_json(load_url, {"as_of_date": AS_OF_DATE})
            if archived_load_status != 410 or archived_load_payload.get("status") != "archived":
                raise AssertionError(f"legacy load must stay archived after refresh, got {archived_load_status} {archived_load_payload}")
            if any(
                block.request_dates != _expected_request_dates(block.source_key)
                for block in counters.values()
            ):
                raise AssertionError("archived load must not trigger heavy source blocks after refresh")

            print(f"legacy_load_archived_before_refresh: ok -> {missing_load_status}")
            print(f"operator_page: ok -> {config.sheet_operator_ui_path}")
            print(f"refresh_endpoint: ok -> {refresh_payload['snapshot_id']}")
            print(f"status_endpoint: ok -> {status_payload['snapshot_id']}")
            print(f"cheap_read_endpoint: ok -> {plan_payload['snapshot_id']}")
            print(f"legacy_load_archived_after_refresh: ok -> {archived_load_status}")
            print("smoke-check passed")
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()


def _build_counting_blocks() -> dict[str, CountingBlock]:
    return {
        "web_source_block": CountingBlock("web_source_snapshot"),
        "seller_funnel_block": CountingBlock("seller_funnel_snapshot"),
        "sales_funnel_history_block": CountingBlock("sales_funnel_history"),
        "prices_snapshot_block": CountingBlock("prices_snapshot"),
        "card_rating_block": CountingBlock("card_rating"),
        "sf_period_block": CountingBlock("sf_period"),
        "spp_block": CountingBlock("spp"),
        "ads_bids_block": CountingBlock("ads_bids"),
        "stocks_block": CountingBlock("stocks"),
        "onec_stocks_block": OnecCountingBlock(),
        "ads_compact_block": CountingBlock("ads_compact"),
        "fin_report_daily_block": CountingBlock("fin_report_daily"),
    }


def _seed_prior_accepted_current_snapshots(runtime: RegistryUploadDbBackedRuntime) -> None:
    runtime.save_temporal_source_slot_snapshot(
        source_key="prices_snapshot",
        snapshot_date=AS_OF_DATE,
        snapshot_role=TEMPORAL_ROLE_ACCEPTED_CURRENT,
        captured_at=ACCEPTED_CURRENT_CAPTURED_AT,
        payload=SimpleNamespace(
            kind="success",
            snapshot_date=AS_OF_DATE,
            items=[SimpleNamespace(nm_id=PROBE_NM_ID, price_seller=209.0, price_seller_discounted=189.0)],
        ),
    )
    runtime.save_temporal_source_slot_snapshot(
        source_key="ads_bids",
        snapshot_date=AS_OF_DATE,
        snapshot_role=TEMPORAL_ROLE_ACCEPTED_CURRENT,
        captured_at=ACCEPTED_CURRENT_CAPTURED_AT,
        payload=SimpleNamespace(
            kind="success",
            snapshot_date=AS_OF_DATE,
            items=[SimpleNamespace(nm_id=PROBE_NM_ID, ads_bid_search=10.0, ads_bid_recommendations=7.0)],
        ),
    )


def _request_date(request: object) -> str:
    for field in ("snapshot_date", "date", "date_to"):
        value = getattr(request, field, None)
        if isinstance(value, str) and value:
            return value
    raise AssertionError("synthetic source request must carry a date field")


def _assert_counting_calls(counters: dict[str, CountingBlock]) -> None:
    expected_by_source = {
        "web_source_snapshot": [AS_OF_DATE, TODAY_CURRENT_DATE],
        "seller_funnel_snapshot": [AS_OF_DATE, TODAY_CURRENT_DATE],
        "sales_funnel_history": [MATURE_BUYOUT_BOUNDARY_DATE, AS_OF_DATE, TODAY_CURRENT_DATE],
        "prices_snapshot": [TODAY_CURRENT_DATE],
        "card_rating": [TODAY_CURRENT_DATE],
        "sf_period": [AS_OF_DATE, TODAY_CURRENT_DATE],
        "spp": [TODAY_CURRENT_DATE],
        "ads_bids": [TODAY_CURRENT_DATE],
        "stocks": [AS_OF_DATE],
        "onec_stocks": [AS_OF_DATE, TODAY_CURRENT_DATE],
        "ads_compact": [AS_OF_DATE, TODAY_CURRENT_DATE],
        "fin_report_daily": [AS_OF_DATE, TODAY_CURRENT_DATE],
    }
    for block in counters.values():
        expected = expected_by_source[block.source_key]
        if block.request_dates != expected:
            raise AssertionError(
                f"{block.source_key} request_dates mismatch: expected {expected}, got {block.request_dates}"
            )


def _expected_request_dates(source_key: str) -> list[str]:
    if source_key == "sales_funnel_history":
        return [MATURE_BUYOUT_BOUNDARY_DATE, AS_OF_DATE, TODAY_CURRENT_DATE]
    if source_key in CURRENT_ONLY_SOURCE_KEYS or source_key == "spp":
        return [TODAY_CURRENT_DATE]
    if source_key == "stocks":
        return [AS_OF_DATE]
    return [AS_OF_DATE, TODAY_CURRENT_DATE]


def _run_load_harness(endpoint_url: str, as_of_date: str) -> dict[str, object]:
    return json.loads(
        subprocess.check_output(
            [
                "node",
                str(ROOT / "apps" / "sheet_vitrina_v1_registry_upload_trigger_harness.js"),
                "--mode",
                "load_only",
                "--scriptPath",
                str(ROOT / "gas" / "sheet_vitrina_v1" / "RegistryUploadTrigger.gs"),
                "--endpointUrl",
                endpoint_url,
                "--asOfDate",
                as_of_date,
            ],
            cwd=ROOT,
            text=True,
        )
    )


def _post_json(url: str, payload: object) -> tuple[int, object]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib_request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib_request.urlopen(req) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _get_json(url: str) -> tuple[int, object]:
    req = urllib_request.Request(url, method="GET")
    try:
        with urllib_request.urlopen(req) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _get_text(url: str) -> tuple[int, str]:
    req = urllib_request.Request(url, method="GET")
    try:
        with urllib_request.urlopen(req) as response:
            return response.status, response.read().decode("utf-8")
    except error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def _extract_operator_ui_config(html: str) -> dict[str, object]:
    match = re.search(
        r'<script id="sheet-vitrina-v1-operator-config" type="application/json">(.*?)</script>',
        html,
        re.DOTALL,
    )
    if match is None:
        raise AssertionError("operator UI config script is missing")
    return json.loads(match.group(1))


def _assert_server_context(server_context: dict[str, object]) -> None:
    if server_context.get("business_timezone") != "Asia/Yekaterinburg":
        raise AssertionError(f"server_context business timezone mismatch: {server_context}")
    if server_context.get("business_now") != "2026-04-13T13:00:00+05:00":
        raise AssertionError(f"server_context business_now mismatch: {server_context}")
    if server_context.get("default_as_of_date") != AS_OF_DATE or server_context.get("today_current_date") != TODAY_CURRENT_DATE:
        raise AssertionError(f"server_context business dates mismatch: {server_context}")
    if server_context.get("daily_refresh_business_time") != "11:00, 20:00 Asia/Yekaterinburg":
        raise AssertionError(f"server_context runtime business schedule mismatch: {server_context}")
    if server_context.get("daily_refresh_systemd_oncalendar") != "*-*-* *:00,10,20,30,40,50:00":
        raise AssertionError(f"server_context systemd tick mismatch: {server_context}")
    if server_context.get("daily_auto_schedule_mode") != "runtime_managed_json_schedule":
        raise AssertionError(f"server_context schedule mode mismatch: {server_context}")
    if server_context.get("daily_auto_schedule_source") != "runtime_json":
        raise AssertionError(f"server_context schedule source mismatch: {server_context}")
    if server_context.get("daily_auto_schedule_editable") is not True or server_context.get("daily_auto_schedule_blocker") != "":
        raise AssertionError(f"server_context schedule mutability mismatch: {server_context}")
    schedules = server_context.get("daily_auto_schedules")
    if not isinstance(schedules, list) or [item.get("local_time_hhmm") for item in schedules] != ["11:00", "20:00"]:
        raise AssertionError(f"server_context schedules mismatch: {server_context}")
    if any(item.get("trigger_kind") != "runtime_json_schedule" or item.get("editable") is not True for item in schedules):
        raise AssertionError(f"server_context schedule row mutability mismatch: {server_context}")
    if not server_context.get("next_auto_run_at"):
        raise AssertionError(f"server_context must expose next_auto_run_at: {server_context}")
    for required in (
        "last_auto_run_status",
        "last_auto_run_time",
        "last_auto_run_at",
        "last_auto_success_at",
        "last_auto_error_at",
        "last_auto_error_summary",
        "last_auto_job_id",
    ):
        if required not in server_context:
            raise AssertionError(f"server_context missing {required}: {server_context}")


def _expected_manual_context(
    *,
    refresh_at: str = "",
    load_at: str = "",
    refresh_result: dict[str, object] | None = None,
    load_result: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "last_successful_manual_refresh_at": refresh_at,
        "last_successful_manual_load_at": load_at,
        "last_manual_refresh_result": refresh_result,
        "last_manual_load_result": load_result,
    }


def _reserve_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _load_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
