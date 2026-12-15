"""HTTP integration smoke-check for the phase-1 web-vitrina sibling routes."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import socket
import sys
from tempfile import TemporaryDirectory
import threading
from urllib import error as urllib_error
from urllib import request as urllib_request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.ready_publication_fixture import save_ready_fixture
from packages.adapters.registry_upload_http_entrypoint import (
    DEFAULT_SHEET_OPERATOR_UI_PATH,
    DEFAULT_SHEET_PLAN_PATH,
    DEFAULT_SHEET_RESEARCH_PROMOTIONS_CALCULATE_PATH,
    DEFAULT_SHEET_STATUS_PATH,
    DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE,
    DEFAULT_SHEET_WEB_VITRINA_PERFORMANCE_PATH,
    DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
    DEFAULT_SHEET_WEB_VITRINA_UI_PATH,
    DEFAULT_UPLOAD_PATH,
    build_registry_upload_http_server,
)
from packages.application.web_vitrina_performance import WEB_VITRINA_PERFORMANCE_METRICS
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
from packages.contracts.registry_upload_http_entrypoint import RegistryUploadHttpEntrypointConfig
from packages.contracts.sheet_vitrina_v1 import (
    SheetVitrinaV1Envelope,
    SheetVitrinaV1TemporalSlot,
    SheetVitrinaWriteTarget,
)

BUNDLE_FIXTURE = (
    ROOT / "artifacts" / "registry_upload_http_entrypoint" / "input" / "registry_upload_bundle__fixture.json"
)
NOW = datetime(2026, 4, 20, 9, 0, tzinfo=timezone.utc)
STATUS_HEADER = [
    "source_key",
    "kind",
    "freshness",
    "snapshot_date",
    "date",
    "date_from",
    "date_to",
    "requested_count",
    "covered_count",
    "missing_nm_ids",
    "note",
]


def main() -> None:
    bundle = json.loads(BUNDLE_FIXTURE.read_text(encoding="utf-8"))
    with TemporaryDirectory(prefix="sheet-vitrina-web-vitrina-http-") as tmp:
        runtime_dir = Path(tmp) / "runtime"
        runtime = RegistryUploadDbBackedRuntime(runtime_dir=runtime_dir)
        current_result = runtime.ingest_bundle(bundle, activated_at="2026-04-20T09:00:00Z")
        if current_result.status != "accepted":
            raise AssertionError(f"fixture bundle must be accepted, got {current_result}")

        current_state = runtime.load_current_state()
        enabled = [item for item in current_state.config_v2 if item.enabled]
        start_date = datetime(2026, 4, 14, tzinfo=timezone.utc).date()
        for offset in range(7):
            snapshot_date = (start_date + timedelta(days=offset)).isoformat()
            save_ready_fixture(runtime,
                current_state=current_state,
                refreshed_at=f"{snapshot_date}T09:05:00Z",
                plan=_build_plan(
                    as_of_date=snapshot_date,
                    first_nm_id=enabled[0].nm_id,
                    second_nm_id=enabled[1].nm_id,
                    first_group=enabled[0].group,
                ),
            )

        entrypoint = RegistryUploadHttpEntrypoint(
            runtime_dir=runtime_dir,
            runtime=runtime,
            activated_at_factory=lambda: "2026-04-20T09:00:00Z",
            now_factory=lambda: NOW,
        )
        seeded_job = _start_completed_refresh_job(entrypoint, runtime)
        config = RegistryUploadHttpEntrypointConfig(
            host="127.0.0.1",
            port=_reserve_free_port(),
            upload_path=DEFAULT_UPLOAD_PATH,
            sheet_plan_path=DEFAULT_SHEET_PLAN_PATH,
            sheet_refresh_path="/v1/sheet-vitrina-v1/refresh",
            sheet_status_path=DEFAULT_SHEET_STATUS_PATH,
            sheet_operator_ui_path=DEFAULT_SHEET_OPERATOR_UI_PATH,
            runtime_dir=runtime_dir,
        )
        server = build_registry_upload_http_server(config, entrypoint=entrypoint)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{config.port}"

            rum_metrics = {name: None for name in WEB_VITRINA_PERFORMANCE_METRICS}
            rum_payload = {
                "contract_name": "web_vitrina_performance_v1",
                "envelope_kind": "page_load",
                "viewport_bucket": "standard",
                "metrics": rum_metrics,
                "unavailable_metrics": sorted(rum_metrics),
            }
            rum_status, rum_raw = _post_json(
                f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_PERFORMANCE_PATH}",
                rum_payload,
                origin=base_url,
            )
            if rum_status != 204 or rum_raw:
                raise AssertionError(f"valid RUM envelope must return empty 204, got {rum_status} {rum_raw!r}")
            sensitive_rum = dict(rum_payload)
            sensitive_rum["sku"] = enabled[0].nm_id
            sensitive_status, _ = _post_json(
                f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_PERFORMANCE_PATH}",
                sensitive_rum,
                origin=base_url,
            )
            if sensitive_status != 422:
                raise AssertionError(f"sensitive/unknown RUM field must be rejected, got {sensitive_status}")
            cross_site_status, _ = _post_json(
                f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_PERFORMANCE_PATH}",
                rum_payload,
                origin="https://example.invalid",
            )
            if cross_site_status != 403:
                raise AssertionError(f"cross-site RUM envelope must be rejected, got {cross_site_status}")
            oversized_status, _ = _post_raw_json(
                f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_PERFORMANCE_PATH}",
                b'{"padding":"' + (b"x" * 5000) + b'"}',
                origin=base_url,
            )
            if oversized_status != 413:
                raise AssertionError(f"oversized RUM envelope must be rejected before buffering, got {oversized_status}")

            contract_status, contract_raw = _get_text(f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_READ_PATH}")
            contract_payload = json.loads(contract_raw)
            if contract_status != 200:
                raise AssertionError(f"web-vitrina read route must return 200, got {contract_status}")
            if contract_payload.get("contract_name") != "web_vitrina_contract" or contract_payload.get("contract_version") != "v1":
                raise AssertionError(f"web-vitrina contract identity mismatch, got {contract_payload}")
            if contract_raw.find('"capabilities":') < 0:
                raise AssertionError("web-vitrina contract response must expose root capabilities")
            if contract_raw.find('"capabilities":') > contract_raw.find('"rows":'):
                raise AssertionError("web-vitrina contract must serialize capabilities before heavy rows")
            if contract_payload.get("page_route") != DEFAULT_SHEET_WEB_VITRINA_UI_PATH:
                raise AssertionError(f"web-vitrina page route mismatch, got {contract_payload}")
            if contract_payload.get("read_route") != DEFAULT_SHEET_WEB_VITRINA_READ_PATH:
                raise AssertionError(f"web-vitrina read route mismatch, got {contract_payload}")
            contract_rows = list(contract_payload.get("rows") or [])
            contract_row_count = len(contract_rows)
            if contract_payload.get("meta", {}).get("row_count") != contract_row_count:
                raise AssertionError(f"web-vitrina meta row_count mismatch, got {contract_payload}")
            if contract_payload.get("status_summary", {}).get("data_sheet_row_count") != 4:
                raise AssertionError(f"web-vitrina fixture data row count mismatch, got {contract_payload}")
            if contract_payload.get("status_summary", {}).get("read_model") != "persisted_ready_snapshot":
                raise AssertionError(f"web-vitrina read seam mismatch, got {contract_payload}")
            if contract_payload.get("meta", {}).get("as_of_date") != "2026-04-19":
                raise AssertionError(f"web-vitrina default as_of_date mismatch, got {contract_payload}")
            row_ids = [row["row_id"] for row in contract_rows]
            seeded_row_ids = [
                "TOTAL|total_view_count",
                f"GROUP:{enabled[0].group}|view_count",
                f"SKU:{enabled[0].nm_id}|view_count",
                f"SKU:{enabled[1].nm_id}|orderSum",
            ]
            if any(row_id not in row_ids for row_id in seeded_row_ids):
                raise AssertionError(f"web-vitrina rows mismatch, got {row_ids}")

            period_status, period_payload = _get_json(
                f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_READ_PATH}?history_mode=explicit&date_from=2026-04-18&date_to=2026-04-20"
            )
            if period_status != 200:
                raise AssertionError(f"web-vitrina period route must return 200, got {period_status}")
            if period_payload.get("status_summary", {}).get("read_model") != "persisted_ready_snapshot_window":
                raise AssertionError(f"web-vitrina period read seam mismatch, got {period_payload}")
            if period_payload.get("meta", {}).get("as_of_date") != "2026-04-20":
                raise AssertionError(f"web-vitrina period as_of_date mismatch, got {period_payload}")
            if period_payload.get("meta", {}).get("date_columns") != ["2026-04-18", "2026-04-19", "2026-04-20"]:
                raise AssertionError(f"web-vitrina period date columns mismatch, got {period_payload}")

            original_build = entrypoint.web_vitrina_block.build
            def forbidden_shell_build(**_kwargs):
                raise AssertionError("shell invoked the full contract build")
            entrypoint.web_vitrina_block.build = forbidden_shell_build
            try:
                composition_status, composition_raw, composition_headers = _get_raw(
                    f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_READ_PATH}?surface={DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE}&shell_format=metadata_v2"
                )
            finally:
                entrypoint.web_vitrina_block.build = original_build
            composition_payload = json.loads(composition_raw.decode("utf-8"))
            if composition_status != 200:
                raise AssertionError(f"web-vitrina page composition surface must return 200, got {composition_status}")
            diagnostics = (composition_payload.get("meta") or {}).get("page_composition_diagnostics") or {}
            if diagnostics.get("payload_bytes") != len(composition_raw):
                raise AssertionError(
                    f"payload_bytes must equal the decoded response body length, got {diagnostics} vs {len(composition_raw)}"
                )
            if composition_headers.get("Content-Length") != str(len(composition_raw)):
                raise AssertionError(
                    f"Content-Length must describe the exact reused body, got {composition_headers}"
                )
            if composition_headers.get("Content-Encoding"):
                raise AssertionError("loopback application response must remain logically uncompressed")
            if composition_headers.get("Cache-Control") != "private, no-store":
                raise AssertionError(f"page composition must remain private/no-store, got {composition_headers}")
            server_timing = composition_headers.get("Server-Timing", "")
            if not re.fullmatch(
                r"build;dur=\d+\.\d{3}, encode;dur=\d+\.\d{3}",
                server_timing,
            ):
                raise AssertionError(f"page composition Server-Timing is invalid: {server_timing!r}")
            if composition_payload.get("composition_name") != "web_vitrina_page_composition":
                raise AssertionError(f"web-vitrina page composition identity mismatch, got {composition_payload}")
            if composition_payload.get("response_schema_version") != 2 or composition_payload.get("shell_format") != "metadata_v2":
                raise AssertionError("light shell must be explicitly versioned")
            if composition_payload.get("meta", {}).get("current_state") != "loading":
                raise AssertionError(f"web-vitrina page composition state mismatch, got {composition_payload}")
            if composition_payload.get("table_surface", {}).get("total_row_count") is not None:
                raise AssertionError("shell must not claim a row count before table read")
            if composition_payload.get("meta", {}).get("snapshot_id"):
                raise AssertionError("date-only shell must not claim a business content version")
            composition_table = composition_payload.get("table_surface") or {}
            if composition_table.get("table_data_state") != "deferred":
                raise AssertionError(f"default page composition must defer heavy table rows, got {composition_table}")
            if composition_table.get("rows") or composition_table.get("groupings"):
                raise AssertionError(f"default page composition must not inline table rows/groupings, got {composition_table}")
            if composition_table.get("returned_row_count") != 0:
                raise AssertionError(f"default page composition returned row count mismatch, got {composition_table}")
            composition_payload_bytes = len(composition_raw)
            if composition_payload_bytes > 90000:
                raise AssertionError(f"default page composition payload must stay bounded, got {composition_payload_bytes} bytes")
            composition_meta = composition_payload.get("meta", {})
            for required_meta_key in (
                "snapshot_as_of_date",
                "yesterday_closed_date",
                "today_current_date",
                "visible_date_columns",
                "server_now_business_tz",
                "time_model",
            ):
                if required_meta_key not in composition_meta:
                    raise AssertionError(f"web-vitrina page composition missing time-model meta {required_meta_key!r}: {composition_meta}")
            if composition_meta.get("snapshot_as_of_date") != "2026-04-20":
                raise AssertionError(f"snapshot_as_of_date must point to visible source-status snapshot key, got {composition_meta}")
            if composition_meta.get("visible_date_columns") != [
                "2026-04-07",
                "2026-04-08",
                "2026-04-09",
                "2026-04-10",
                "2026-04-11",
                "2026-04-12",
                "2026-04-13",
                "2026-04-14",
                "2026-04-15",
                "2026-04-16",
                "2026-04-17",
                "2026-04-18",
                "2026-04-19",
                "2026-04-20",
            ]:
                raise AssertionError(f"default page composition must use rolling two-week range ending business today, got {composition_meta}")
            if (composition_payload.get("status_summary") or {}).get("refresh_status") != "pending_table":
                raise AssertionError("shell must defer business freshness until the full table read")
            if composition_meta.get("business_timezone") != "Asia/Yekaterinburg":
                raise AssertionError(f"business timezone mismatch in page time model, got {composition_meta}")
            historical_access = composition_payload.get("historical_access") or {}
            if historical_access.get("current_mode") != "historical_period":
                raise AssertionError(f"web-vitrina historical selector mode mismatch, got {composition_payload}")
            if historical_access.get("selected_date_from") != "2026-04-07" or historical_access.get("selected_date_to") != "2026-04-20":
                raise AssertionError(f"default history range must be rolling two-week period ending business today, got {historical_access}")
            if historical_access.get("default_date_from") != "2026-04-07" or historical_access.get("default_date_to") != "2026-04-20":
                raise AssertionError(f"default history metadata must expose canonical rolling two-week range, got {historical_access}")
            if historical_access.get("default_preset_id") != "two_weeks" or historical_access.get("default_preset_label") != "2 недели":
                raise AssertionError(f"default preset must remain two_weeks / 2 недели, got {historical_access}")
            if historical_access.get("supported_query_mode") != "history_mode_explicit_date_window":
                raise AssertionError(f"web-vitrina historical query mode mismatch, got {historical_access}")
            if [item.get("value") for item in historical_access.get("options") or []] != [
                "2026-04-20",
                "2026-04-19",
                "2026-04-18",
                "2026-04-17",
                "2026-04-16",
                "2026-04-15",
                "2026-04-14",
                "2026-04-13",
                "2026-04-12",
                "2026-04-11",
                "2026-04-10",
                "2026-04-09",
                "2026-04-08",
                "2026-04-07",
            ]:
                raise AssertionError(f"web-vitrina historical selector options mismatch, got {historical_access}")
            if [item.get("preset_id") for item in historical_access.get("preset_options") or []] != [
                "week",
                "two_weeks",
                "month",
                "quarter",
                "year",
            ]:
                raise AssertionError(f"web-vitrina preset options mismatch, got {historical_access}")
            default_presets = [
                item.get("preset_id")
                for item in historical_access.get("preset_options") or []
                if item.get("is_default")
            ]
            if default_presets != ["two_weeks"]:
                raise AssertionError(f"only two_weeks preset must be marked as default, got {historical_access}")
            initial_activity_surface = composition_payload.get("activity_surface") or {}
            initial_loading_table = initial_activity_surface.get("loading_table") or {}
            if initial_loading_table.get("source_status_state") != "not_loaded":
                raise AssertionError(f"initial page composition must not auto-load source details, got {initial_activity_surface}")
            if (
                initial_loading_table.get("rows")
                or initial_loading_table.get("groups")
                or initial_loading_table.get("columns")
            ):
                raise AssertionError(
                    f"initial page composition must keep source-status details lazy/neutral, got {initial_loading_table}"
                )
            if initial_activity_surface.get("upload_summary", {}).get("items"):
                raise AssertionError(
                    f"initial page composition must not expose stale source-status summary items, got {initial_activity_surface}"
                )
            if "не OK" in json.dumps(initial_loading_table, ensure_ascii=False):
                raise AssertionError(f"initial source-status state must not contain false not_ok rows, got {initial_loading_table}")

            full_table_status, full_table_payload = _get_json(
                f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_READ_PATH}?surface={DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE}&include_table_data=1"
            )
            if full_table_status != 200:
                raise AssertionError(f"web-vitrina explicit table-data route must return 200, got {full_table_status}")
            full_table_surface = full_table_payload.get("table_surface") or {}
            if full_table_surface.get("table_data_state") != "included":
                raise AssertionError(f"explicit table-data route must include rows, got {full_table_surface}")
            if (
                len(full_table_surface.get("rows") or []) != contract_row_count
                or full_table_surface.get("returned_row_count") != contract_row_count
            ):
                raise AssertionError(f"explicit table-data row shape mismatch, got {full_table_surface}")
            def metric_keys(payload):
                controls = (payload.get("filter_surface") or {}).get("controls") or []
                metric = next(item for item in controls if item.get("control_id") == "metric")
                return {item["value"] for item in metric["options"] if item["value"] != "__all__"}
            missing_in_shell = metric_keys(full_table_payload) - metric_keys(composition_payload)
            if missing_in_shell:
                raise AssertionError(f"saved metric selection could be truncated before table load: {sorted(missing_in_shell)}")
            legacy_shell_status, legacy_shell = _get_json(
                f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_READ_PATH}?surface={DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE}"
            )
            if legacy_shell_status != 200 or legacy_shell.get("response_schema_version") != 1:
                raise AssertionError("old open tabs must retain the v1 shell")
            if legacy_shell["table_surface"]["total_row_count"] != contract_row_count or legacy_shell["meta"]["current_state"] != "ready":
                raise AssertionError("legacy shell business fields changed")

            compact_status, compact_payload = _get_json(
                f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_READ_PATH}?surface={DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE}&include_table_data=1&table_format=indexed_cells_v2"
            )
            if compact_status != 200 or compact_payload.get("response_schema_version") != 2:
                raise AssertionError("opt-in compact response must explicitly declare schema v2")
            compact_table = compact_payload["table_surface"]
            encoding = compact_table.get("value_encoding") or {}
            expected_fields = (
                "value", "display_text", "cell_kind", "formatter_id", "renderer_id",
                "presentation_state", "presentation_tone", "presentation_reason",
                "quality_state", "quality_label", "quality_reason", "completeness_state",
                "missing_sku_count", "quantity_semantic_kind", "quantity_source_observed_at",
                "inventory_finalization_digest",
            )
            if encoding.get("format") != "indexed_cells_v2" or tuple(encoding.get("fields") or ()) != expected_fields:
                raise AssertionError("compact cell schema drifted")
            column_ids = [column["id"] for column in compact_table["columns"]]
            decoded_rows = []
            for row in compact_table["rows"]:
                decoded_values = {}
                for packed in row["values"]:
                    column_index, *cell_values = packed
                    expanded = cell_values + encoding["defaults"][len(cell_values):]
                    decoded_values[column_ids[column_index]] = dict(zip(expected_fields, expanded))
                decoded_rows.append({**row, "values": decoded_values})
            if decoded_rows != full_table_surface["rows"]:
                raise AssertionError("compact cells lost values, quality, provenance or missing/null semantics")
            if compact_payload["filter_surface"] != full_table_payload["filter_surface"]:
                raise AssertionError("compact table changed filter and saved-metric contract")
            try:
                _get_json(
                    f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_READ_PATH}?surface={DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE}&include_table_data=1&table_format=unknown"
                )
                invalid_format_status = 200
            except urllib_error.HTTPError as exc:
                invalid_format_status = exc.code
            if invalid_format_status != 422:
                raise AssertionError("unknown compact schema must fail explicitly")

            details_status, details_payload = _get_json(
                f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_READ_PATH}?surface={DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE}&include_source_status=1&shell_format=metadata_v2"
            )
            if details_status != 200:
                raise AssertionError(f"web-vitrina source status details route must return 200, got {details_status}")
            details_table = details_payload.get("table_surface") or {}
            if details_table.get("table_data_state") != "deferred" or details_table.get("rows"):
                raise AssertionError(f"source status details route must keep table rows deferred, got {details_table}")

            missing_status, missing_payload = _get_json(
                f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_READ_PATH}?surface={DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE}&include_source_status=1&as_of_date=2099-01-01&shell_format=metadata_v2"
            )
            if missing_status != 200:
                raise AssertionError(f"web-vitrina missing source-status snapshot must return page payload, got {missing_status}")
            missing_loading_table = (missing_payload.get("activity_surface") or {}).get("loading_table") or {}
            if missing_loading_table.get("source_status_state") != "missing_snapshot":
                raise AssertionError(f"missing snapshot must be first-class source-status state, got {missing_payload}")
            if missing_loading_table.get("rows") or missing_loading_table.get("groups"):
                raise AssertionError(f"missing snapshot must not render fake group shells, got {missing_loading_table}")
            if "Снимок за 01.01.2099 не подготовлен" not in str(missing_loading_table.get("empty_message") or ""):
                raise AssertionError(f"missing snapshot message mismatch, got {missing_loading_table}")

            period_composition_status, period_composition_payload = _get_json(
                f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_READ_PATH}?surface={DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE}&date_from=2026-04-18&date_to=2026-04-20"
            )
            if period_composition_status != 200:
                raise AssertionError(f"web-vitrina legacy period page composition must return 200, got {period_composition_status}")
            legacy_history = period_composition_payload.get("historical_access", {})
            if legacy_history.get("selected_date_from") != "2026-04-07" or legacy_history.get("selected_date_to") != "2026-04-20":
                raise AssertionError(f"legacy period query without history_mode must be ignored, got {period_composition_payload}")
            invalid_marker_status, invalid_marker_payload = _get_json(
                f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_READ_PATH}?surface={DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE}&history_mode=legacy&date_from=2026-04-18&date_to=2026-04-20"
            )
            invalid_marker_history = invalid_marker_payload.get("historical_access", {})
            if invalid_marker_status != 200 or invalid_marker_history.get("selected_date_from") != "2026-04-07" or invalid_marker_history.get("selected_date_to") != "2026-04-20":
                raise AssertionError(f"invalid history_mode must be ignored as no-query default, got {invalid_marker_status} {invalid_marker_payload}")
            explicit_period_status, explicit_period_payload = _get_json(
                f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_READ_PATH}?surface={DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE}&history_mode=explicit&date_from=2026-04-18&date_to=2026-04-20"
            )
            if explicit_period_status != 200:
                raise AssertionError(f"web-vitrina explicit period page composition must return 200, got {explicit_period_status}")
            if explicit_period_payload.get("historical_access", {}).get("current_mode") != "historical_period":
                raise AssertionError(f"web-vitrina explicit period page composition mode mismatch, got {explicit_period_payload}")
            if explicit_period_payload.get("historical_access", {}).get("selected_date_from") != "2026-04-18":
                raise AssertionError(f"web-vitrina explicit period selected_date_from mismatch, got {explicit_period_payload}")
            if explicit_period_payload.get("historical_access", {}).get("selected_date_to") != "2026-04-20":
                raise AssertionError(f"web-vitrina explicit period selected_date_to mismatch, got {explicit_period_payload}")
            activity_surface = details_payload.get("activity_surface") or {}
            log_block = activity_surface.get("log_block", {})
            if log_block.get("tone") != "error":
                raise AssertionError(f"web-vitrina log block must surface persisted warning/error fallback, got {activity_surface}")
            if "refresh" not in str(log_block.get("subtitle", "")):
                raise AssertionError(f"web-vitrina log block subtitle mismatch, got {activity_surface}")
            upload_items = activity_surface.get("upload_summary", {}).get("items") or []
            if "update_summary" in activity_surface:
                raise AssertionError(f"web-vitrina activity surface must not expose the removed update block, got {activity_surface}")
            loading_table = activity_surface.get("loading_table", {})
            loading_rows = loading_table.get("rows") or []
            loading_columns = {item.get("id"): item for item in loading_table.get("columns") or []}
            loading_groups = {item.get("group_id"): item for item in loading_table.get("groups") or []}
            if [row.get("source_key") for row in loading_rows] != [item.get("source_key") for item in upload_items]:
                raise AssertionError(f"web-vitrina loading table must follow upload source truth, got {activity_surface}")
            if sorted(loading_groups) != [
                "other_sources",
                "seller_portal_bot",
                "wb_api",
                "wb_buyer_authenticated",
                "webcore_product_capital",
            ]:
                raise AssertionError(f"web-vitrina loading table must expose stable source groups, got {loading_groups}")
            if loading_groups["webcore_product_capital"].get("label") != "WebCore":
                raise AssertionError(f"WebCore product-capital group label mismatch, got {loading_groups}")
            if not loading_groups["seller_portal_bot"].get("session_controls"):
                raise AssertionError(f"seller portal group must expose session controls, got {loading_groups}")
            assert "wb_public_card_bot" not in loading_groups
            row_group_ids = {row.get("source_group_id") for row in loading_rows}
            expected_row_groups = {
                "wb_api",
                "seller_portal_bot",
                "webcore_product_capital",
                "other_sources",
            }
            if not expected_row_groups.issubset(row_group_ids) or not row_group_ids.issubset(
                expected_row_groups | {"wb_buyer_authenticated"}
            ):
                raise AssertionError(f"loading table rows must be grouped by source group, got {loading_rows}")
            if not str((loading_columns.get("today_status") or {}).get("label") or "").startswith("Сегодня: "):
                raise AssertionError(f"web-vitrina loading table today column mismatch, got {loading_table}")
            if not str((loading_columns.get("yesterday_status") or {}).get("label") or "").startswith("Вчера: "):
                raise AssertionError(f"web-vitrina loading table yesterday column mismatch, got {loading_table}")
            for required_column in ("today_reason", "yesterday_reason", "metrics", "technical_endpoint"):
                if required_column not in loading_columns:
                    raise AssertionError(f"web-vitrina loading table missing {required_column}, got {loading_table}")
            endpoint_ids = [item.get("endpoint_id") for item in upload_items]
            if endpoint_ids[0] != "prices_snapshot" or "onec_stocks" in endpoint_ids:
                raise AssertionError(f"upload summary must exclude archived 1C source, got {activity_surface}")
            if [item.get("status_label") for item in upload_items if item.get("endpoint_id") in {"prices_snapshot", "seller_funnel_snapshot", "web_source_snapshot"}] != ["Ошибка", "Успешно", "Успешно"]:
                raise AssertionError(f"persisted upload summary status mismatch, got {activity_surface}")
            if upload_items[0].get("label_ru") != "Цены и скидки" or upload_items[0].get("reason_ru") != "данные не получены":
                raise AssertionError(f"upload summary russian label/reason mismatch, got {activity_surface}")
            first_loading_row = loading_rows[0]
            if first_loading_row.get("source_label") != "Цены и скидки":
                raise AssertionError(f"loading table source label mismatch, got {loading_table}")
            if "Цена со скидкой (₽)" not in (first_loading_row.get("metric_labels") or []):
                raise AssertionError(f"loading table must expose Russian metric labels, got {first_loading_row}")
            if first_loading_row.get("technical_endpoint") != "POST /api/v2/list/goods/filter":
                raise AssertionError(f"loading table technical endpoint mismatch, got {first_loading_row}")
            if details_payload.get("status_badge", {}).get("tone") != "warning":
                raise AssertionError("source details must not present row-derived business status")

            page_status, page_html = _get_text(f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_UI_PATH}")
            if page_status != 200:
                raise AssertionError(f"web-vitrina page route must return 200, got {page_status}")
            for expected in (
                "Web-витрина",
                "Витрина",
                "Поставки",
                "Отчёты",
                "Исследования",
                'data-unified-tab-button="vitrina"',
                'data-unified-tab-button="factory-order"',
                'data-unified-tab-button="reports"',
                'data-unified-tab-button="research"',
                'data-operator-embed-frame="factory-order"',
                'data-operator-embed-frame="reports"',
                "Сравнение групп SKU",
                "Акции",
                "Гипотеза: WB рассчитывает цену входа в акцию",
                "data-research-calculate",
                "data-research-promotions-load",
                DEFAULT_SHEET_RESEARCH_PROMOTIONS_CALCULATE_PATH,
                DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
                DEFAULT_SHEET_OPERATOR_UI_PATH,
                '"page_composition_surface": "page_composition"',
                'url.searchParams.set("surface", WEB_VITRINA_CONFIG.page_composition_surface)',
                '"retired_metric_keys":',
                '"notification_prefs_path": "/v1/sheet-vitrina-v1/settings/notifications"',
                "web_vitrina_page_composition",
                "data-table-header",
                "Загрузить",
                "data-table-load-status",
                "data-table-header-controls",
                "data-filter-controls",
                "data-history-toggle",
                "data-history-label",
                "data-history-popover",
                "data-history-prev-month",
                "data-history-next-month",
                "data-history-month-label",
                "data-history-calendar",
                "data-history-presets",
                "data-history-date-from",
                "data-history-date-to",
                "Сбросить",
                "Сохранить",
                "data-activity-log-body",
                "data-activity-log-download",
                "data-loading-table",
                "data-loading-table-head",
                "data-loading-table-body",
                "Загрузка данных",
                "Повторить сбор",
                "С инцидентами",
                "Снимок:",
                "обн:",
                ">Столбцы</summary>",
                "data-column-visibility-controls",
                ">Метрики</button>",
                "Лог",
            ):
                if expected not in page_html:
                    raise AssertionError(f"web-vitrina page shell must expose {expected!r}")
            if re.search(r'<[^>]+data-seller-top-session(?:=|\s|>)', page_html):
                raise AssertionError("web-vitrina page must not render a top Seller-session badge")
            if re.search(r'<(?:button|a)[^>]+data-session-(?:check|install|recovery-start|launcher)', page_html):
                raise AssertionError("web-vitrina page must not render session/recovery controls")
            if "data-retry-button" in page_html:
                raise AssertionError("web-vitrina page must not render the removed refresh button")
            if "Фильтры и настройки" in page_html or "Search/select/sort и выбор видимых столбцов" in page_html or "Сбросить фильтры" in page_html:
                raise AssertionError("web-vitrina page must not render the former expanded filters/settings block")
            if 'data-unified-tab-button="update"' in page_html or ">Обновление данных</button>" in page_html or "data-update-summary" in page_html:
                raise AssertionError("web-vitrina page must not render the removed update data block")
            if page_html.index("data-loading-table") > page_html.index("data-activity-log-body"):
                raise AssertionError("loading table must be rendered before the secondary log block")

            operator_status, operator_html = _get_text(f"{base_url}{DEFAULT_SHEET_OPERATOR_UI_PATH}")
            if operator_status != 200:
                raise AssertionError(f"operator compat route must return 200, got {operator_status}")
            for expected in (
                'data-unified-tab-button="vitrina"',
                'data-unified-tab-button="factory-order"',
                'data-unified-tab-button="reports"',
                'data-unified-tab-button="research"',
            ):
                if expected not in operator_html:
                    raise AssertionError(f"operator compat route must expose unified token {expected!r}")
            if ">Обновление данных</button>" in operator_html:
                raise AssertionError("operator compat route must not expose the old update-data top tab")

            dated_status, dated_payload = _get_json(
                f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_READ_PATH}?as_of_date=2026-04-19"
            )
            if dated_status != 200 or dated_payload.get("meta", {}).get("as_of_date") != "2026-04-19":
                raise AssertionError(f"web-vitrina read route must honor as_of_date, got {dated_status} {dated_payload}")

            print("web_vitrina_read_route: ok ->", contract_payload["meta"]["snapshot_id"])
            print("web_vitrina_period_route: ok ->", period_payload["meta"]["date_columns"])
            print("web_vitrina_page_composition_surface: ok ->", composition_payload["composition_name"], composition_payload["meta"]["current_state"], composition_payload_bytes)
            print("web_vitrina_history_selector_surface: ok ->", historical_access["current_mode"], historical_access["supported_query_mode"], len(historical_access["options"]))
            print("web_vitrina_activity_surface: ok ->", len(upload_items), activity_surface["log_block"]["status_label"])
            print("web_vitrina_page_route: ok ->", DEFAULT_SHEET_WEB_VITRINA_UI_PATH)
            print("web_vitrina_query_override: ok ->", dated_payload["meta"]["as_of_date"])
        finally:
            server.shutdown()
            thread.join(timeout=5)


def _build_plan(
    *,
    as_of_date: str,
    first_nm_id: int,
    second_nm_id: int,
    first_group: str,
) -> SheetVitrinaV1Envelope:
    return SheetVitrinaV1Envelope(
        plan_version="delivery_contract_v1__sheet_scaffold_v1",
        snapshot_id=f"web-vitrina-http-fixture-{as_of_date}",
        as_of_date=as_of_date,
        date_columns=[as_of_date],
        temporal_slots=[
            SheetVitrinaV1TemporalSlot(
                slot_key="historical_import",
                slot_label="Historical import",
                column_date=as_of_date,
            ),
        ],
        source_temporal_policies={},
        sheets=[
            SheetVitrinaWriteTarget(
                sheet_name="DATA_VITRINA",
                write_start_cell="A1",
                write_rect="A1:C5",
                clear_range="A:Z",
                write_mode="overwrite",
                partial_update_allowed=False,
                header=["label", "key", as_of_date],
                rows=[
                    ["Итого: Показы в воронке", "TOTAL|total_view_count", 100],
                    [f"Группа {first_group}: Показы в воронке", f"GROUP:{first_group}|view_count", 40],
                    [f"SKU A: Показы в воронке", f"SKU:{first_nm_id}|view_count", 20],
                    [f"SKU B: Заказы, шт.", f"SKU:{second_nm_id}|orderSum", 5],
                ],
                row_count=4,
                column_count=3,
            ),
            SheetVitrinaWriteTarget(
                sheet_name="STATUS",
                write_start_cell="A1",
                write_rect="A1:K7",
                clear_range="A:Z",
                write_mode="overwrite",
                partial_update_allowed=False,
                header=STATUS_HEADER,
                rows=[
                    [
                        "seller_funnel_snapshot[yesterday_closed]",
                        "success",
                        "2026-04-19",
                        "2026-04-19",
                        "2026-04-19",
                        "",
                        "",
                        2,
                        2,
                        "",
                        "",
                    ],
                    [
                        "seller_funnel_snapshot[today_current]",
                        "success",
                        "2026-04-20",
                        "2026-04-20",
                        "2026-04-20",
                        "",
                        "",
                        2,
                        2,
                        "",
                        "",
                    ],
                    [
                        "web_source_snapshot[yesterday_closed]",
                        "success",
                        "2026-04-19",
                        "2026-04-19",
                        "",
                        "2026-04-19",
                        "2026-04-19",
                        2,
                        2,
                        "",
                        "",
                    ],
                    [
                        "web_source_snapshot[today_current]",
                        "success",
                        "2026-04-20",
                        "2026-04-20",
                        "",
                        "2026-04-20",
                        "2026-04-20",
                        2,
                        2,
                        "",
                        "resolution_rule=accepted_prior_current_runtime_cache",
                    ],
                    [
                        "prices_snapshot[yesterday_closed]",
                        "success",
                        "2026-04-19",
                        "2026-04-19",
                        "2026-04-19",
                        "",
                        "",
                        2,
                        2,
                        "",
                        "resolution_rule=accepted_closed_current_attempt",
                    ],
                    [
                        "prices_snapshot[today_current]",
                        "error",
                        "2026-04-20",
                        "2026-04-20",
                        "2026-04-20",
                        "",
                        "",
                        2,
                        0,
                        "101,202",
                        "no payload returned",
                    ],
                ],
                row_count=6,
                column_count=len(STATUS_HEADER),
            ),
        ],
    )


def _reserve_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _get_json(url: str) -> tuple[int, dict[str, object]]:
    with urllib_request.urlopen(url) as response:
        return int(response.status), json.loads(response.read().decode("utf-8"))


def _get_raw(url: str) -> tuple[int, bytes, dict[str, str]]:
    with urllib_request.urlopen(url) as response:
        body = response.read()
        return int(response.status), body, dict(response.headers.items())


def _post_json(url: str, payload: object, *, origin: str) -> tuple[int, bytes]:
    return _post_raw_json(
        url,
        json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        origin=origin,
    )


def _post_raw_json(url: str, body: bytes, *, origin: str) -> tuple[int, bytes]:
    request = urllib_request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": origin,
            "Sec-Fetch-Site": "same-origin",
            "X-WB-Web-Vitrina-Performance": "1",
        },
    )
    try:
        with urllib_request.urlopen(request) as response:
            return int(response.status), response.read()
    except urllib_error.HTTPError as exc:
        return int(exc.code), exc.read()


def _get_text(url: str) -> tuple[int, str]:
    with urllib_request.urlopen(url) as response:
        return int(response.status), response.read().decode("utf-8")


def _start_completed_refresh_job(
    entrypoint: RegistryUploadHttpEntrypoint,
    runtime: RegistryUploadDbBackedRuntime,
) -> dict[str, object]:
    job_payload = entrypoint.operator_jobs.start(
        operation="refresh",
        runner=lambda log: _stub_refresh_run(entrypoint, runtime, log=log),
    )
    job_id = str(job_payload["job_id"])
    while True:
        snapshot = entrypoint.operator_jobs.get(job_id)
        if snapshot["status"] != "running":
            return snapshot


def _stub_refresh_run(
    entrypoint: RegistryUploadHttpEntrypoint,
    runtime: RegistryUploadDbBackedRuntime,
    *,
    log,
) -> dict[str, object]:
    plan = runtime.load_sheet_vitrina_ready_snapshot()
    current_state = runtime.load_current_state()
    refreshed_at = entrypoint.refreshed_at_factory()
    log('event=source_step_finish source=seller_funnel_snapshot temporal_slot=today_current endpoint="GET /v1/sales-funnel/daily?date=<YYYY-MM-DD>" kind=success')
    log('event=source_step_finish source=web_source_snapshot temporal_slot=today_current endpoint="GET /v1/search-analytics/snapshot?date_from=<YYYY-MM-DD>&date_to=<YYYY-MM-DD>" kind=success note="resolution_rule=accepted_prior_current_runtime_cache"')
    log('event=source_step_finish source=prices_snapshot temporal_slot=today_current endpoint="POST /api/v2/list/goods/filter" kind=error note="no payload returned"')
    result = save_ready_fixture(runtime,
        current_state=current_state,
        refreshed_at=refreshed_at,
        plan=plan,
    )
    payload = asdict(result)
    payload["server_context"] = entrypoint.build_sheet_server_context()
    payload["manual_context"] = entrypoint.build_sheet_manual_context()
    return payload


if __name__ == "__main__":
    main()
