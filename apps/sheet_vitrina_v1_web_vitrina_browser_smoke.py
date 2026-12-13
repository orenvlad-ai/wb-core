"""Browser smoke-check for the live web-vitrina page composition."""

from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.ready_publication_fixture import save_ready_fixture
from packages.adapters.registry_upload_http_entrypoint import (  # noqa: E402
    DEFAULT_SHEET_OPERATOR_UI_PATH,
    DEFAULT_SHEET_PLAN_PATH,
    DEFAULT_SHEET_STATUS_PATH,
    DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
    DEFAULT_SHEET_WEB_VITRINA_UI_PATH,
    DEFAULT_UPLOAD_PATH,
    build_registry_upload_http_server,
)
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime  # noqa: E402
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint  # noqa: E402
from packages.application.sheet_vitrina_v1_weighted_seller_price import (  # noqa: E402
    SELLER_PRICE_DISCOUNTED_METRIC_KEY,
    WEIGHTED_SELLER_PRICE_DISCOUNTED_METRIC_KEY,
)
from packages.contracts.registry_upload_http_entrypoint import RegistryUploadHttpEntrypointConfig  # noqa: E402
from packages.contracts.sheet_vitrina_v1 import (  # noqa: E402
    SheetVitrinaV1Envelope,
    SheetVitrinaV1TemporalSlot,
    SheetVitrinaWriteTarget,
)

BUNDLE_FIXTURE = (
    ROOT / "artifacts" / "registry_upload_http_entrypoint" / "input" / "registry_upload_bundle__fixture.json"
)
NOW = datetime(2026, 4, 21, 15, 0, tzinfo=timezone.utc)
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
UNAVAILABLE_STALE_VALUE_METRIC_KEY = "promo_participation"
EXPECTED_MAIN_TABS = ["Витрина", "Поставки", "Остатки", "Отчёты", "Покупатели", "Управление SKU"]
EXPECTED_SHELL_ACTIONS = ["Финансы", "Журнал операций", "Инструкции", "Настройки", "Выйти"]
WB_CONTOUR_METRIC_LABEL = "Склад WB: весь контур, шт"
CURRENT_WB_STOCK_METRIC_KEY = "inventory_wb_total_qty_v1"
LEGACY_STOCK_METRIC_KEYS = tuple(
    f"{scope}wb_stock_{variant}_qty"
    for scope in ("", "total_")
    for variant in ("fact", "incident", "effective")
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Browser smoke-check the web-vitrina page.")
    parser.add_argument("--base-url", default="", help="Existing base URL, for example http://89.191.226.88")
    parser.add_argument("--as-of-date", default="", help="Optional as_of_date query parameter for historical read-side checks.")
    parser.add_argument(
        "--ignore-https-errors",
        action="store_true",
        help="Ignore TLS validation errors in the browser context.",
    )
    args = parser.parse_args()

    if args.base_url:
        result = run_browser_checks(
            args.base_url.rstrip("/"),
            ignore_https_errors=args.ignore_https_errors,
            as_of_date=args.as_of_date.strip(),
            expected_percent_rows=None,
            expect_cheap_refresh_same_freshness=None,
            expect_data_refresh_changes_freshness=None,
            expected_final_badge_tone=None,
            run_actions=False,
        )
        _print_summary(result)
        return

    with LocalWebVitrinaFixtureServer(with_ready_snapshot=True) as ready_base_url:
        ready_result = run_browser_checks(
            ready_base_url,
            ignore_https_errors=False,
            as_of_date="",
            expected_percent_rows={
                "avg_addToCartConversion#1": "11,50%",
                "avg_addToCartConversion#2": "10,50%",
            },
            expect_cheap_refresh_same_freshness=True,
            expect_data_refresh_changes_freshness=True,
            expected_final_badge_tone="error",
        )
    with LocalWebVitrinaFixtureServer(with_ready_snapshot=False) as error_base_url:
        error_result = run_error_state_check(error_base_url, ignore_https_errors=False)
    _print_summary({
        "base_url": ready_result["base_url"],
        "table_rendered": ready_result["table_rendered"],
        "top_panel": ready_result["top_panel"],
        "table_header": ready_result["table_header"],
        "default_total_first": ready_result["default_total_first"],
        "default_sku_metric_cluster": ready_result["default_sku_metric_cluster"],
        "dynamic_object_label": ready_result["dynamic_object_label"],
        "sku_separators": ready_result["sku_separators"],
        "filter_controls": ready_result["filter_controls"],
        "filter_rail": ready_result["filter_rail"],
        "status_summary": ready_result["status_summary"],
        "auto_schedule_block": ready_result["auto_schedule_block"],
        "activity_surface": ready_result["activity_surface"],
        "activity_metrics_preview": ready_result["activity_metrics_preview"],
        "compact_widths": ready_result["compact_widths"],
        "wb_contour_metric_label": ready_result["wb_contour_metric_label"],
        "percent_formatting": ready_result["percent_formatting"],
        "cost_policy_help_absent": ready_result["cost_policy_help_absent"],
        "operator_screen_layout": ready_result["operator_screen_layout"],
        "unified_tab_navigation": ready_result["unified_tab_navigation"],
        "load_refresh_action": ready_result["load_refresh_action"],
        "table_snapshot_cache": ready_result["table_snapshot_cache"],
        "right_edge_spacer": ready_result["right_edge_spacer"],
        "static_group_labels": ready_result["static_group_labels"],
        "column_visibility": ready_result["column_visibility"],
        "horizontal_overscroll_guard": ready_result["horizontal_overscroll_guard"],
        "operator_link": ready_result["operator_link"],
        "metric_toolbar_removed": ready_result["metric_toolbar_removed"],
        "metric_presentation": ready_result["metric_presentation"],
        "empty_state_after_search": ready_result["empty_state_after_search"],
        "reset_restores_table": ready_result["reset_restores_table"],
        "reset_restores_default_order": ready_result["reset_restores_default_order"],
        "historical_selector_present": ready_result["historical_selector_present"],
        "preset_calendar_sync": ready_result["preset_calendar_sync"],
        "historical_selector_works": ready_result["historical_selector_works"],
        "historical_reset_works": ready_result["historical_reset_works"],
        "stale_history_storage": ready_result["stale_history_storage"],
        "error_state": error_result["error_state"],
    })


class LocalWebVitrinaFixtureServer:
    def __init__(self, *, with_ready_snapshot: bool, now: datetime | None = None,
                 advertise_window_v3: bool = False, ready_days: int = 7,
                 snapshot_pilot: bool = False, history_snapshot: bool = False) -> None:
        self.with_ready_snapshot = with_ready_snapshot
        self.now = now or NOW
        self.advertise_window_v3 = advertise_window_v3
        self.ready_days = ready_days
        self.snapshot_pilot = snapshot_pilot
        self.history_snapshot = history_snapshot
        self.server = None
        self.thread: threading.Thread | None = None
        self.base_url = ""
        self._refresh_counter = 0

    def __enter__(self) -> str:
        bundle = json.loads(BUNDLE_FIXTURE.read_text(encoding="utf-8"))
        self.runtime_dir_obj = TemporaryDirectory(prefix="sheet-vitrina-web-vitrina-browser-")
        runtime_dir = Path(self.runtime_dir_obj.name) / "runtime"
        self.snapshot_pilot_store = runtime_dir / "web_vitrina_pilot.sqlite3"
        self.history_snapshot_store = runtime_dir / "web_vitrina_history"
        runtime = RegistryUploadDbBackedRuntime(runtime_dir=runtime_dir)
        accepted = runtime.ingest_bundle(bundle, activated_at="2026-04-21T15:00:00Z")
        if accepted.status != "accepted":
            raise AssertionError(f"fixture bundle must be accepted, got {accepted}")

        current_state = runtime.load_current_state()
        enabled = [item for item in current_state.config_v2 if item.enabled]
        if self.with_ready_snapshot:
            start_date = datetime(2026, 4, 20, tzinfo=timezone.utc).date() - timedelta(days=self.ready_days - 1)
            for offset in range(self.ready_days):
                snapshot_date = (start_date + timedelta(days=offset)).isoformat()
                save_ready_fixture(runtime,
                    current_state=current_state,
                    refreshed_at=f"{snapshot_date}T15:05:00Z",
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
            seller_portal_recovery_controller=_FixtureSellerPortalRecoveryController(),
            activated_at_factory=lambda: "2026-04-21T15:00:00Z",
            refreshed_at_factory=self._next_refreshed_at,
            now_factory=lambda: self.now,
            sheet_load_runner=_stub_sheet_load_runner,
        )
        self.entrypoint = entrypoint
        self.runtime_dir = runtime_dir
        entrypoint.handle_sheet_refresh_request = lambda as_of_date=None, auto_load=False: _stub_sheet_refresh_request(
            entrypoint,
            runtime,
            as_of_date=as_of_date,
        )
        entrypoint.start_sheet_refresh_job = (
            lambda as_of_date=None, auto_load=False: entrypoint.operator_jobs.start(
                operation="refresh",
                runner=lambda log: _stub_sheet_refresh_request(
                    entrypoint,
                    runtime,
                    as_of_date=as_of_date,
                    log=log,
                ),
            )
        )
        _start_completed_refresh_job(entrypoint, runtime)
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
        self.server = build_registry_upload_http_server(
            config, entrypoint=entrypoint, advertise_window_v3=self.advertise_window_v3,
            snapshot_pilot_store=self.snapshot_pilot_store if self.snapshot_pilot else None,
            history_snapshot_store=self.history_snapshot_store if self.history_snapshot else None,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{config.port}"
        return self.base_url

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)
        self.runtime_dir_obj.cleanup()

    def _next_refreshed_at(self) -> str:
        refreshed_at = self.now + timedelta(minutes=10 + self._refresh_counter)
        self._refresh_counter += 1
        return refreshed_at.replace(microsecond=0).isoformat().replace("+00:00", "Z")


class _FixtureSellerPortalRecoveryController:
    def check_session(self, *, launcher_download_path: str) -> dict[str, object]:
        return {
            "status": "session_valid_canonical",
            "status_label": "Сессия активна",
            "status_tone": "success",
            "summary": "Сохранённая seller-сессия активна, нужный кабинет подтверждён.",
            "instruction": "Восстановление не требуется.",
            "technical_line": "Нужный кабинет: ИП Сагитов В. Р. · supplier canonical-supplier-id",
            "launcher_download_path": launcher_download_path,
            "storage_state_path": "/opt/wb-web-bot/storage_state.json",
        }

    def read_status(self, *, launcher_download_path: str, run_id: str | None = None, with_probe: bool = True) -> dict[str, object]:
        del run_id, with_probe
        return {
            "status": "idle",
            "status_label": "Не запущено",
            "status_tone": "idle",
            "run_status": "idle",
            "run_status_label": "Не запущено",
            "run_status_tone": "idle",
            "summary": "Новый запуск восстановления сейчас не выполняется.",
            "instruction": "Восстановление не требуется.",
            "running": False,
            "can_start": True,
            "can_stop": False,
            "launcher_enabled": False,
            "launcher_ready": False,
            "can_download_launcher": False,
            "launcher_download_path": launcher_download_path,
            "session_status": "session_valid_canonical" if with_probe else "",
            "session_status_label": "Сессия активна" if with_probe else "",
            "session_status_tone": "success" if with_probe else "",
        }

    def start(self, *, replace: bool, launcher_download_path: str) -> dict[str, object]:
        del replace
        return {
            "status": "not_needed",
            "status_label": "Не потребовалось",
            "status_tone": "success",
            "run_status": "not_needed",
            "run_status_label": "Не потребовалось",
            "run_status_tone": "success",
            "summary": "Повторный вход не потребовался.",
            "instruction": "Сессия уже активна.",
            "running": False,
            "run_is_final": True,
            "run_final_status": "not_needed",
            "final_marker": "not_needed",
            "launcher_download_path": launcher_download_path,
            "session_status": "session_valid_canonical",
        }

    def stop(self, *, launcher_download_path: str) -> dict[str, object]:
        return self.read_status(launcher_download_path=launcher_download_path)

    def build_launcher_archive(self, **_: object) -> tuple[bytes, str]:
        return b"", "seller-portal-relogin-macos.zip"


def _trigger_hidden_reset(page: object) -> None:
    page.evaluate(
        """() => {
          const reset = document.querySelector('[data-reset-filters]');
          if (reset) {
            reset.click();
          }
        }"""
    )


def run_browser_checks(
    base_url: str,
    *,
    ignore_https_errors: bool,
    as_of_date: str = "",
    expected_percent_rows: dict[str, str] | None = None,
    expect_cheap_refresh_same_freshness: bool | None = None,
    expect_data_refresh_changes_freshness: bool | None = None,
    expected_final_badge_tone: str | None = None,
    run_actions: bool = True,
) -> dict[str, object]:
    from playwright.sync_api import sync_playwright

    page_url = base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH
    if as_of_date:
        page_url = f"{page_url}?history_mode=explicit&as_of_date={as_of_date}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(
            ignore_https_errors=ignore_https_errors,
            viewport={"width": 1100, "height": 900},
        )
        source_status_detail_urls: list[str] = []

        def route_page_composition(route: object) -> None:
            if "include_source_status=1" in route.request.url:
                source_status_detail_urls.append(route.request.url)
            _route_page_composition_with_delay(route)

        context.route(
            "**/v1/sheet-vitrina-v1/web-vitrina*",
            route_page_composition,
        )
        operator_page = context.new_page()
        operator_link = _check_operator_link(operator_page, base_url)
        page = context.new_page()
        try:
            page.goto(page_url, wait_until="commit")
            page.wait_for_load_state("domcontentloaded")
            top_panel_state = page.evaluate(
                """() => {
                  const header = document.querySelector('[data-table-header]');
                  const progress = document.querySelector('[data-global-progress]');
                  return {
                    top_panel_count: document.querySelectorAll('[data-top-panel]').length,
                    table_header_count: document.querySelectorAll('[data-table-header]').length,
                    status_badge_count: document.querySelectorAll('[data-status-badge]').length,
                    json_connect_count: document.querySelectorAll('[data-open-contract]').length,
                    progress_count: document.querySelectorAll('[data-global-progress]').length,
                    progress_hidden: progress ? !!progress.hidden : null,
                    progress_inside_table_header: !!(header && header.querySelector('[data-global-progress]')),
                    load_button_inside_table_header: !!(header && header.querySelector('[data-load-refresh-button]')),
                    page_meta_inside_table_header: !!(header && header.querySelector('[data-page-meta]'))
                  };
                }"""
            )
            if (
                top_panel_state["top_panel_count"] != 0
                or top_panel_state["table_header_count"] != 1
                or top_panel_state["status_badge_count"] != 0
                or top_panel_state["json_connect_count"] != 0
                or top_panel_state["progress_count"] != 1
                or not top_panel_state["progress_inside_table_header"]
                or not top_panel_state["load_button_inside_table_header"]
                or not top_panel_state["page_meta_inside_table_header"]
            ):
                raise AssertionError(f"source strip controls must live in the table header only, got {top_panel_state}")
            page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
            table_header_layout = _check_table_header_layout(page)
            narrow_table_header_layout = _check_narrow_table_header_layout(page)
            total_rows = page.locator("[data-table-body] tr").count()
            if total_rows <= 0:
                raise AssertionError("web-vitrina table must render at least one row")
            if expected_percent_rows is not None:
                unavailable_cell = page.locator(
                    f'td.cell-history-unavailable[data-metric-key="{UNAVAILABLE_STALE_VALUE_METRIC_KEY}"]'
                    '[data-cell-date="2026-04-20"]'
                )
                if unavailable_cell.count() != 1:
                    raise AssertionError("unavailable stale-value fixture cell must render once")
                if unavailable_cell.inner_text().strip() != "—":
                    raise AssertionError(
                        "unavailable presentation must suppress a persisted numeric value, got "
                        f"{unavailable_cell.inner_text()!r}"
                    )
                if unavailable_cell.locator('span[aria-label="Исторические данные отсутствуют"]').count() != 1:
                    raise AssertionError("unavailable presentation must keep one accessible shared explanation")
                unconfirmed_cell = page.locator(
                    'td[data-presentation-state="unconfirmed"][data-metric-key="our_wb_unit_cost_rub"]'
                    '[data-cell-date="2026-04-20"]'
                )
                if unconfirmed_cell.count() != 1:
                    raise AssertionError("unconfirmed capital fixture cell must render once")
                unconfirmed_style = unconfirmed_cell.evaluate(
                    """node => {
                      const style = getComputedStyle(node);
                      return {
                        background: style.backgroundColor,
                        color: style.color,
                        shadow: style.boxShadow,
                        fontWeight: style.fontWeight,
                        legacyClass: node.classList.contains('cell-server-unconfirmed')
                      };
                    }"""
                )
                if (
                    unconfirmed_style["legacyClass"]
                    or unconfirmed_style["shadow"] != "none"
                    or unconfirmed_style["color"] != "rgb(244, 244, 245)"
                ):
                    raise AssertionError(
                        "unconfirmed cell must keep neutral table styling while retaining metadata, got "
                        f"{unconfirmed_style}"
                    )
                if (
                    "Тест: предварительная себестоимость."
                    not in (unconfirmed_cell.get_attribute("title") or "")
                    or "Тест: предварительная себестоимость."
                    not in (unconfirmed_cell.get_attribute("aria-label") or "")
                ):
                    raise AssertionError("unconfirmed capital tooltip metadata must remain accessible")
                for _index in range(100):
                    collapsed_toggle = page.locator(
                        '[data-metric-anchor-toggle][aria-expanded="false"]'
                    )
                    if collapsed_toggle.count() == 0:
                        break
                    collapsed_toggle.first.click()
                for metric_key in LEGACY_STOCK_METRIC_KEYS:
                    if page.locator(f'[data-metric-key="{metric_key}"]').count():
                        raise AssertionError(
                            f"persisted legacy WB stock row must not render: {metric_key}"
                        )
                wb_stock_cell = page.locator(
                    'td[data-quality-state="inventory_history_partial"]'
                    f'[data-metric-key="{CURRENT_WB_STOCK_METRIC_KEY}"]'
                    '[data-cell-date="2026-04-20"]'
                )
                if (wb_stock_cell.count() != 1 or wb_stock_cell.inner_text().strip() != "15◐"
                        or wb_stock_cell.locator('.inventory-partial-marker').count() != 1):
                    raise AssertionError(
                        "the explicit WB row must retain the historical WB-only value 15 once, "
                        f"got {wb_stock_cell.all_text_contents()}"
                    )
                quality_phrase = "полнота WB не подтверждена"
                if (
                    quality_phrase not in (
                        wb_stock_cell.get_attribute("title") or ""
                    )
                    or quality_phrase
                    not in (wb_stock_cell.get_attribute("aria-label") or "")
                ):
                    raise AssertionError(
                        "current WB stock must expose its historical evidence limit accessibly"
                    )
                combined_cells = page.locator(
                    'td[data-metric-key="stock_total"][data-cell-date="2026-04-20"]'
                )
                if combined_cells.count() == 0 or any(
                    cell.inner_text().strip() != "—"
                    or cell.get_attribute("data-quality-state") != "inventory_planning_history_unavailable"
                    for cell in combined_cells.all()
                ):
                    raise AssertionError("WB-only history must not become a combined WB+FBS total or zero")
                wb_stock_style = wb_stock_cell.evaluate(
                    """node => {
                      const style = getComputedStyle(node);
                      return {
                        background: style.backgroundColor,
                        color: style.color,
                        shadow: style.boxShadow,
                        textDecorationLine: style.textDecorationLine,
                        legacyAdjustedClass: node.classList.contains('cell-incident-adjusted'),
                        legacyProvisionalClass: node.classList.contains('cell-incident-provisional')
                      };
                    }"""
                )
                if (
                    wb_stock_style["legacyAdjustedClass"]
                    or wb_stock_style["legacyProvisionalClass"]
                    or wb_stock_style["shadow"] != "none"
                    or wb_stock_style["textDecorationLine"] != "none"
                    or wb_stock_style["color"] != "rgb(244, 244, 245)"
                ):
                    raise AssertionError(
                        "current WB history must keep neutral styling and accessible metadata: "
                        f"{wb_stock_style}"
                    )
                if page.locator(
                    "[data-vitrina-incident-quality-badge], [data-vitrina-incident-policy-badge]"
                ).count():
                    raise AssertionError(
                        "persisted legacy incident metadata must not restore retired header badges"
                    )
                for _index in range(100):
                    expanded_toggle = page.locator(
                        '[data-metric-anchor-toggle][aria-expanded="true"]'
                    )
                    if expanded_toggle.count() == 0:
                        break
                    expanded_toggle.first.click()
            auto_schedule_block = _check_auto_schedule_block(page)
            activity_collapsible = _check_activity_collapsible_block(page)
            initial_summary_cards = _read_summary_cards(page)
            status_summary = initial_summary_cards.get("status", {})
            details_request_deadline = time.time() + 5
            while not source_status_detail_urls and time.time() < details_request_deadline:
                time.sleep(0.05)
            page.wait_for_selector("[data-loading-source]", timeout=20000)
            source_status_request_count_after_open = len(source_status_detail_urls)
            if source_status_request_count_after_open != 1:
                raise AssertionError(
                    f"opening activity block must auto-load source-status exactly once, got {source_status_detail_urls}"
                )
            latest_details_url = source_status_detail_urls[-1]
            if "include_source_status=1" not in latest_details_url or "as_of_date=" not in latest_details_url:
                raise AssertionError(
                    f"source-status lazy-load must request explicit visible snapshot_as_of_date, got {latest_details_url}"
                )
            if "date_from=" in latest_details_url or "date_to=" in latest_details_url:
                raise AssertionError(
                    f"source-status lazy-load must not use a date window as the snapshot key, got {latest_details_url}"
                )
            if base_url.startswith("http://127.0.0.1") and "as_of_date=2026-04-20" not in latest_details_url:
                raise AssertionError(
                    f"fixture source-status details must use visible snapshot 2026-04-20, got {latest_details_url}"
                )
            page.locator("[data-activity-summary]").click()
            page.locator("[data-activity-summary]").click()
            page.wait_for_selector("[data-loading-source]", timeout=20000)
            if len(source_status_detail_urls) != source_status_request_count_after_open:
                raise AssertionError(
                    f"reopening loaded activity block must not duplicate source-status request, got {source_status_detail_urls}"
                )
            initial_activity_surface = _read_activity_surface(
                page,
                allow_empty_log=expected_percent_rows is None,
            )
            operator_screen_layout = _check_operator_screen_layout(page)
            unified_tab_navigation = _check_unified_tab_navigation(page)
            first_loading_row = (initial_activity_surface["loading"]["rows"] or [None])[0]
            if not isinstance(first_loading_row, dict):
                raise AssertionError(f"activity surface must expose at least one loading row, got {initial_activity_surface}")
            if first_loading_row.get("source") != "Цены и скидки":
                raise AssertionError(f"activity titles must prefer human Russian labels, got {initial_activity_surface}")
            if not first_loading_row.get("today_reason") or not first_loading_row.get("yesterday_reason"):
                raise AssertionError(f"warning/error activity items must explain the reason in Russian, got {initial_activity_surface}")
            if "Цена со скидкой" not in str(first_loading_row.get("metrics") or ""):
                raise AssertionError(f"activity rows must expose Russian metric labels, got {initial_activity_surface}")
            if "POST /api/v2/list/goods/filter" not in str(first_loading_row.get("technical") or ""):
                raise AssertionError(f"activity rows must keep the technical endpoint, got {initial_activity_surface}")
            activity_metrics_preview = _check_activity_metrics_preview(page)
            historical_panel_present = (
                page.locator("[data-history-panel]").count() == 1
                and page.locator("[data-history-toggle]").count() == 1
                and page.locator("[data-history-label]").count() == 1
                and page.locator("[data-history-prev-month]").count() == 1
                and page.locator("[data-history-next-month]").count() == 1
                and page.locator("[data-history-month-label]").count() == 1
                and page.locator("[data-history-calendar]").count() == 1
                and page.locator("[data-history-presets]").count() == 1
                and page.locator("[data-history-date-from]").count() == 1
                and page.locator("[data-history-date-to]").count() == 1
                and page.locator("[data-history-save]").count() == 1
                and page.locator("[data-history-reset]").count() == 1
            )
            if not historical_panel_present:
                raise AssertionError("historical period selector controls must be present on the page")
            initial_history_state = page.evaluate(
                """() => ({
                  label: (document.querySelector('[data-history-label]') || {}).textContent || '',
                  popoverHidden: !!(document.querySelector('[data-history-popover]') || {}).hidden,
                  dateFrom: (document.querySelector('[data-history-date-from]') || {}).value || '',
                  dateTo: (document.querySelector('[data-history-date-to]') || {}).value || ''
                })"""
            )
            if initial_history_state["label"].strip() != "08.04.2026 - 21.04.2026":
                raise AssertionError(f"default compact history label mismatch, got {initial_history_state}")
            if not initial_history_state["popoverHidden"]:
                raise AssertionError(f"history picker popover must be closed by default, got {initial_history_state}")
            if initial_history_state["dateFrom"] != "2026-04-08" or initial_history_state["dateTo"] != "2026-04-21":
                raise AssertionError(f"default history range must be rolling two-week preset ending business today, got {initial_history_state}")
            visible_body_text = page.locator("body").inner_text()
            for forbidden_history_text in (
                "mode:",
                "supported query:",
                "default as_of_date",
                "route state",
                "Открыт period window",
                "Доступно snapshots",
                "В выбранном периоде",
                "grid library",
                "sheet_vitrina_v1",
            ):
                if forbidden_history_text in visible_body_text:
                    raise AssertionError(f"compact picker must not expose technical history text {forbidden_history_text!r}")
            preset_count = page.locator("[data-history-preset]").count()
            if preset_count < 5:
                raise AssertionError(f"historical period presets must be present, got {preset_count}")
            if page.locator("[data-history-mode-badge]").count() != 0:
                raise AssertionError("history panel must not keep the extra Период badge")
            initial_meta = page.locator("[data-page-meta]").inner_text().strip()
            _trigger_hidden_reset(page)
            page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=5000)
            initial_order = _extract_visible_row_order(page)
            if not initial_order:
                raise AssertionError("web-vitrina must expose visible data rows")
            if initial_order[0]["scope_label"].lower() != "итого":
                raise AssertionError(f"default order must start with TOTAL block, got {initial_order[0]}")
            sku_cluster_ok = _has_sku_metric_cluster(initial_order)
            if not sku_cluster_ok:
                raise AssertionError(f"default order must switch to sku->metrics clustering, got {initial_order[:8]}")
            dynamic_object_label = _check_dynamic_object_label(page)
            sku_separators = _check_sku_separators(page)
            right_edge_spacer = _check_right_edge_spacer(page)
            static_group_labels = _check_static_group_labels(page)

            filter_controls = {
                "search_absent": page.locator("[data-filter-control='search']").count() == 0,
                "section": page.locator("[data-filter-control='section']").count() == 1,
                "group": page.locator("[data-filter-control='group']").count() == 1,
                "scope_kind_absent": page.locator("[data-filter-control='scope_kind']").count() == 0,
                "metric_absent": page.locator("[data-metric-manager]").count() == 0
                and page.locator("[data-metric-filter-option]").count() == 0,
                "sort_absent": page.locator("[data-filter-control='sort']").count() == 0,
            }
            if not all(filter_controls.values()):
                raise AssertionError(f"missing filter controls: {filter_controls}")
            filter_rail = _check_filter_rail_and_sku_metric_filter(page)
            table_toolbar = page.evaluate(
                """() => {
                  const toolbar = document.querySelector('[data-table-toolbar]');
                  const header = document.querySelector('[data-table-header]');
                  const tableShell = document.querySelector('[data-table-shell]');
                  const labels = header ? Array.from(header.querySelectorAll('.filter-label')).map((node) => (node.textContent || '').trim()).filter(Boolean) : [];
                  const fieldWidths = header ? Object.fromEntries(Array.from(header.querySelectorAll('.toolbar-field')).map((node) => [
                    (node.querySelector('.filter-label') || {}).textContent ? (node.querySelector('.filter-label').textContent || '').trim() : 'unknown',
                    Math.round(node.getBoundingClientRect().width)
                  ])) : {};
                  const headerText = header ? (header.innerText || '') : '';
                  const rect = header ? header.getBoundingClientRect() : {height: 0};
                  const headerStyle = header ? getComputedStyle(header) : {overflowX: '', overflowY: ''};
                  const beforeTable = !!header && !!tableShell && !!(header.compareDocumentPosition(tableShell) & Node.DOCUMENT_POSITION_FOLLOWING);
                  const logoutLink = document.querySelector('[data-logout-link]');
                  const tablist = document.querySelector('[role="tablist"]');
                  return {
                    oldToolbarCount: document.querySelectorAll('[data-table-toolbar]').length,
                    exists: !!header,
                    beforeTable: beforeTable,
                    labels: labels,
                    fieldWidths: fieldWidths,
                    headerText: headerText,
                    height: Math.round(rect.height),
                    overflowX: headerStyle.overflowX,
                    overflowY: headerStyle.overflowY,
                    oldHeadingCount: Array.from(document.querySelectorAll('h2')).filter((node) => (node.textContent || '').trim() === 'Фильтры и настройки').length,
                    oldPanelTextVisible: (document.body.innerText || '').includes('Search/select/sort и выбор видимых столбцов'),
                    oldResetTextVisible: (document.body.innerText || '').includes('Сбросить фильтры'),
                    forbiddenSortVisible: headerText.includes('Сортировка'),
                    forbiddenScopeVisible: headerText.includes('Scope'),
                    forbiddenSummaryVisible: labels.includes('Итог') || /\\b\\d+\\s+из\\s+\\d+\\s+строк\\b/.test(headerText),
                    logoutText: logoutLink ? (logoutLink.getAttribute('aria-label') || logoutLink.textContent || '').trim() : '',
                    logoutHref: logoutLink ? (logoutLink.getAttribute('href') || '') : '',
                    logoutInTablist: !!(logoutLink && tablist && tablist.contains(logoutLink)),
                    logoutLooksLikeTab: !!(logoutLink && (logoutLink.getAttribute('class') || '').includes('unified-tab-button')),
                    columnManagerVisibleCount: Array.from(document.querySelectorAll('[data-column-manager]')).filter((node) => node.offsetParent !== null).length,
                    columnResetVisibleCount: Array.from(document.querySelectorAll('[data-columns-reset]')).filter((node) => node.offsetParent !== null).length
                  };
                }"""
            )
            expected_toolbar_labels = {"Диапазон"}
            forbidden_toolbar_labels = {"Поиск", "Столбцы", "Сброс"}
            missing_toolbar_labels = expected_toolbar_labels.difference(set(table_toolbar["labels"]))
            if (
                int(table_toolbar["oldToolbarCount"]) != 0
                or not table_toolbar["exists"]
                or not table_toolbar["beforeTable"]
                or table_toolbar["oldHeadingCount"]
                or table_toolbar["oldPanelTextVisible"]
                or table_toolbar["oldResetTextVisible"]
                or table_toolbar["forbiddenSortVisible"]
                or table_toolbar["forbiddenScopeVisible"]
                or "Тип строк" in table_toolbar["headerText"]
                or forbidden_toolbar_labels.intersection(set(table_toolbar["labels"]))
                or table_toolbar["forbiddenSummaryVisible"]
                or table_toolbar["logoutText"] != "Выйти"
                or table_toolbar["logoutHref"] != "/logout"
                or table_toolbar["logoutInTablist"]
                or table_toolbar["logoutLooksLikeTab"]
                or table_toolbar["overflowX"] != "visible"
                or table_toolbar["overflowY"] != "visible"
                or table_toolbar["columnManagerVisibleCount"] != 0
                or table_toolbar["columnResetVisibleCount"] != 0
                or missing_toolbar_labels
            ):
                raise AssertionError(
                    f"table controls must live in compact header without the old toolbar, got {table_toolbar}, missing={missing_toolbar_labels}"
                )
            if table_toolbar["height"] > 78:
                raise AssertionError(f"table compact header must stay compact, got {table_toolbar}")
            compact_widths = _measure_compact_widths(page, strict=expected_percent_rows is not None)
            wb_contour_metric_label = _check_wb_contour_metric_label(page)
            sticky_section_offsets = _check_sticky_section_offsets(page)
            percent_formatting = _check_percent_formatting(page, expected_rows=expected_percent_rows)
            cost_policy_help_absent = _check_cost_policy_help_absent(page)
            load_refresh_action = (
                _check_load_refresh_action(
                    page,
                    previous_summary_cards=initial_summary_cards,
                    previous_activity_surface=initial_activity_surface,
                    expect_freshness_change=expect_data_refresh_changes_freshness,
                    expected_final_badge_tone=expected_final_badge_tone,
                )
                if run_actions
                else {"skipped": "read-only public base-url mode"}
            )
            table_snapshot_cache = (
                _check_table_snapshot_cache(page)
                if run_actions
                else {"skipped": "read-only public base-url mode"}
            )

            metric_toolbar_removed = _check_metric_toolbar_removed(page)
            metric_presentation = _check_metric_presentation_controls(page)

            empty_state_after_search = page.locator("[data-filter-control='search']").count() == 0

            _trigger_hidden_reset(page)
            page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=5000)
            reset_restores_table = page.locator("[data-table-body] tr").count() > 0
            reset_order = _extract_visible_row_order(page)
            reset_restores_default_order = reset_order == initial_order
            if not reset_restores_default_order:
                raise AssertionError(f"reset must restore canonical default order, got {reset_order[:8]}, expected {initial_order[:8]}")

            column_visibility = _check_column_visibility_controls(page)
            horizontal_overscroll_guard = _check_horizontal_overscroll_guard(page)

            initial_query = page.evaluate("() => window.location.search")
            historical_selector_works = False
            historical_reset_works = False
            preset_calendar_sync = False
            if not as_of_date and run_actions:
                page.locator("[data-history-toggle]").click()
                page.wait_for_selector("[data-history-popover]:not([hidden])", timeout=5000)
                compact_popover_state = page.evaluate(
                    """() => {
                      const popover = document.querySelector('[data-history-popover]');
                      const rect = popover ? popover.getBoundingClientRect() : {width: 0, height: 0};
                      return {
                        width: Math.round(rect.width),
                        height: Math.round(rect.height),
                        monthCount: document.querySelectorAll('[data-history-month]').length,
                        monthLabel: (document.querySelector('[data-history-month-label]') || {}).textContent || '',
                        prevVisible: !!document.querySelector('[data-history-prev-month]'),
                        nextVisible: !!document.querySelector('[data-history-next-month]'),
                        dayCount: document.querySelectorAll('[data-history-day]').length
                      };
                    }"""
                )
                if compact_popover_state["monthCount"] != 1 or compact_popover_state["width"] > 380 or compact_popover_state["height"] > 520:
                    raise AssertionError(f"history picker popover must stay compact and one-month, got {compact_popover_state}")
                if not compact_popover_state["prevVisible"] or not compact_popover_state["nextVisible"] or compact_popover_state["dayCount"] < 28:
                    raise AssertionError(f"history picker must expose month navigation and calendar grid, got {compact_popover_state}")
                page.locator("[data-history-preset='week']").click()
                page.wait_for_function(
                    "() => document.querySelector('[data-history-date-from]').value === '2026-04-15' && document.querySelector('[data-history-date-to]').value === '2026-04-21'",
                    timeout=5000,
                )
                preset_calendar_sync = _check_preset_calendar_sync(page)
                page.locator("[data-history-save]").click()
                page.wait_for_function(
                    "() => { const params = new URL(window.location.href).searchParams; return params.get('history_mode') === 'explicit' && params.get('date_from') === '2026-04-15' && params.get('date_to') === '2026-04-21'; }",
                    timeout=5000,
                )
                page.wait_for_function("() => document.querySelector('[data-history-popover]').hidden", timeout=5000)
                page.wait_for_function(
                    "() => document.querySelector('[data-table-shell]') && !document.querySelector('[data-table-shell]').classList.contains('is-hidden')",
                    timeout=20000,
                )
                historical_selector_works = (
                    page.locator("[data-table-body] tr").count() > 0
                    and page.locator('[data-col-id^=\"date:\"]').count() >= 7
                )
                page.locator("[data-history-toggle]").click()
                page.wait_for_selector("[data-history-popover]:not([hidden])", timeout=5000)
                page.locator("[data-history-reset]").click()
                page.wait_for_function(
                    "() => { const params = new URL(window.location.href).searchParams; return !params.has('history_mode') && !params.has('date_from') && !params.has('date_to') && !params.has('as_of_date'); }",
                    timeout=5000,
                )
                page.wait_for_function("() => document.querySelector('[data-history-popover]').hidden", timeout=5000)
                page.wait_for_function(
                    "() => (document.querySelector('[data-history-label]').textContent || '').trim() === '08.04.2026 - 21.04.2026'",
                    timeout=5000,
                )
                page.wait_for_function(
                    "(expected) => document.querySelector('[data-page-meta]').textContent === expected",
                    arg=initial_meta,
                    timeout=5000,
                )
                historical_reset_works = page.locator("[data-table-body] tr").count() > 0 and page.evaluate(
                    "() => window.location.search"
                ) == initial_query
            stale_history_storage = _check_stale_history_storage_ignored(page, base_url) if not as_of_date else {"skipped": "historical as_of_date mode"}
        finally:
            operator_page.close()
            context.close()
            browser.close()

    return {
        "base_url": base_url,
        "as_of_date": as_of_date,
        "table_rendered": total_rows > 0,
        "top_panel": top_panel_state,
        "table_header": table_header_layout,
        "narrow_table_header": narrow_table_header_layout,
        "default_total_first": initial_order[0]["scope_label"].lower() == "итого",
        "default_sku_metric_cluster": sku_cluster_ok,
        "dynamic_object_label": dynamic_object_label,
        "sku_separators": sku_separators,
        "right_edge_spacer": right_edge_spacer,
        "static_group_labels": static_group_labels,
        "filter_controls": filter_controls,
        "filter_rail": filter_rail,
        "table_toolbar": table_toolbar,
        "status_summary": status_summary,
        "auto_schedule_block": auto_schedule_block,
        "activity_collapsible": activity_collapsible,
        "activity_metrics_preview": activity_metrics_preview,
        "summary_cards": initial_summary_cards,
        "activity_surface": initial_activity_surface,
        "compact_widths": compact_widths,
        "wb_contour_metric_label": wb_contour_metric_label,
        "sticky_section_offsets": sticky_section_offsets,
        "percent_formatting": percent_formatting,
        "cost_policy_help_absent": cost_policy_help_absent,
        "operator_screen_layout": operator_screen_layout,
        "unified_tab_navigation": unified_tab_navigation,
        "load_refresh_action": load_refresh_action,
        "table_snapshot_cache": table_snapshot_cache,
        "column_visibility": column_visibility,
        "horizontal_overscroll_guard": horizontal_overscroll_guard,
        "operator_link": operator_link,
        "metric_toolbar_removed": metric_toolbar_removed,
        "metric_presentation": metric_presentation,
        "empty_state_after_search": empty_state_after_search,
        "reset_restores_table": reset_restores_table,
        "reset_restores_default_order": reset_restores_default_order,
        "historical_selector_present": historical_panel_present,
        "preset_calendar_sync": preset_calendar_sync,
        "historical_selector_works": historical_selector_works,
        "historical_reset_works": historical_reset_works,
        "stale_history_storage": stale_history_storage,
    }


def run_error_state_check(base_url: str, *, ignore_https_errors: bool) -> dict[str, object]:
    from playwright.sync_api import sync_playwright

    page_url = base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(ignore_https_errors=ignore_https_errors)
        page = context.new_page()
        try:
            page.goto(page_url, wait_until="commit")
            page.wait_for_function(
                "() => ((document.querySelector('[data-state-title]') || {}).textContent || '').trim() === 'Витрина недоступна'",
                timeout=20000,
            )
            error_title = page.locator("[data-state-title]").inner_text().strip()
            error_body = page.locator("[data-state-body]").inner_text().strip()
        finally:
            context.close()
            browser.close()
    if error_title != "Витрина недоступна":
        raise AssertionError(f"error state title mismatch, got {error_title!r}")
    if "ready snapshot" not in error_body and "period window" not in error_body:
        raise AssertionError(f"error state body mismatch, got {error_body!r}")
    return {
        "error_state": {
            "title": error_title,
            "body": error_body,
        }
    }


def _print_summary(result: dict[str, object]) -> None:
    print("web_vitrina_browser_base_url: ok ->", result["base_url"])
    if result.get("as_of_date"):
        print("web_vitrina_browser_as_of_date: ok ->", result["as_of_date"])
    print("web_vitrina_browser_table: ok ->", result["table_rendered"])
    print("web_vitrina_browser_top_panel: ok ->", result["top_panel"])
    if "table_header" in result:
        print("web_vitrina_browser_table_header: ok ->", result["table_header"])
    print("web_vitrina_browser_status_summary: ok ->", result["status_summary"])
    if "auto_schedule_block" in result:
        print("web_vitrina_browser_auto_schedule: ok ->", result["auto_schedule_block"])
    print("web_vitrina_browser_activity_surface: ok ->", result["activity_surface"])
    if "activity_metrics_preview" in result:
        print("web_vitrina_browser_activity_metrics_preview: ok ->", result["activity_metrics_preview"])
    print("web_vitrina_browser_compact_widths: ok ->", result["compact_widths"])
    if "wb_contour_metric_label" in result:
        print("web_vitrina_browser_wb_contour_metric_label: ok ->", result["wb_contour_metric_label"])
    if "sticky_section_offsets" in result:
        print("web_vitrina_browser_sticky_section: ok ->", result["sticky_section_offsets"])
    print("web_vitrina_browser_percent_formatting: ok ->", result["percent_formatting"])
    if "cost_policy_help_absent" in result:
        print("web_vitrina_browser_cost_policy_help_absent: ok ->", result["cost_policy_help_absent"])
    print("web_vitrina_browser_operator_screen_layout: ok ->", result["operator_screen_layout"])
    if "unified_tab_navigation" in result:
        print("web_vitrina_browser_unified_tabs: ok ->", result["unified_tab_navigation"])
    print("web_vitrina_browser_load_refresh_action: ok ->", result["load_refresh_action"])
    if "table_snapshot_cache" in result:
        print("web_vitrina_browser_table_snapshot_cache: ok ->", result["table_snapshot_cache"])
    print("web_vitrina_browser_right_edge_spacer: ok ->", result["right_edge_spacer"])
    print("web_vitrina_browser_static_group_labels: ok ->", result["static_group_labels"])
    print("web_vitrina_browser_sku_separators: ok ->", result["sku_separators"])
    print("web_vitrina_browser_column_visibility: ok ->", result["column_visibility"])
    print("web_vitrina_browser_horizontal_overscroll_guard: ok ->", result["horizontal_overscroll_guard"])
    print("web_vitrina_browser_operator_link: ok ->", result["operator_link"])
    print("web_vitrina_browser_default_total_first: ok ->", result["default_total_first"])
    print("web_vitrina_browser_default_sku_metric_cluster: ok ->", result["default_sku_metric_cluster"])
    if "dynamic_object_label" in result:
        print("web_vitrina_browser_dynamic_object_label: ok ->", result["dynamic_object_label"])
    print("web_vitrina_browser_filters: ok ->", result["filter_controls"])
    if "filter_rail" in result:
        print("web_vitrina_browser_filter_rail: ok ->", result["filter_rail"])
    if "table_toolbar" in result:
        print("web_vitrina_browser_table_toolbar: ok ->", result["table_toolbar"])
    print("web_vitrina_browser_metric_toolbar_removed: ok ->", result["metric_toolbar_removed"])
    print("web_vitrina_browser_metric_presentation: ok ->", result["metric_presentation"])
    print("web_vitrina_browser_empty_state: ok ->", result["empty_state_after_search"])
    print("web_vitrina_browser_reset: ok ->", result["reset_restores_table"])
    print("web_vitrina_browser_reset_default_order: ok ->", result["reset_restores_default_order"])
    print("web_vitrina_browser_history_selector: ok ->", result["historical_selector_present"], result["historical_selector_works"], result["preset_calendar_sync"])
    print("web_vitrina_browser_history_reset: ok ->", result["historical_reset_works"])
    if "stale_history_storage" in result:
        print("web_vitrina_browser_stale_history_storage: ok ->", result["stale_history_storage"])
    if "error_state" in result:
        error_state = result["error_state"]
        print("web_vitrina_browser_error_state: ok ->", error_state["title"])


def _route_page_composition_with_delay(route: object) -> None:
    time.sleep(0.8)
    route.continue_()


def _check_operator_link(page: object, base_url: str) -> dict[str, str]:
    page.goto(base_url + DEFAULT_SHEET_OPERATOR_UI_PATH, wait_until="domcontentloaded")
    page.wait_for_selector("[data-unified-tab-button='vitrina']", timeout=5000)
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    tabs = page.locator(".unified-tab-strip [data-unified-tab-button]:visible").evaluate_all(
        "nodes => nodes.map(node => ({id: node.getAttribute('data-unified-tab-button') || '', text: (node.textContent || '').trim(), active: node.classList.contains('is-active')}))"
    )
    tab_texts = [item["text"] for item in tabs]
    if tab_texts != EXPECTED_MAIN_TABS:
        raise AssertionError(f"operator route must expose the unified top tabs, got {tabs}")
    shell_actions = page.locator(".shell-actions").evaluate(
        "node => Array.from(node.children).filter(item => item.matches('button, a') && item.getClientRects().length).map(item => (item.getAttribute('aria-label') || item.textContent || '').trim())"
    )
    if shell_actions != EXPECTED_SHELL_ACTIONS:
        raise AssertionError(f"operator route must expose instructions and settings next to logout, got {shell_actions}")
    cleaner_label = page.locator('[data-ads-section="keyword-cleaner"]').text_content().strip()
    if cleaner_label != "Чистка ключей":
        raise AssertionError(f"keyword cleaning must keep its approved label without a trailing dot, got {cleaner_label!r}")
    active_tabs = [item["id"] for item in tabs if item["active"]]
    if active_tabs != ["vitrina"]:
        raise AssertionError(f"operator route must default to the vitrina tab, got {tabs}")
    if page.locator("[data-unified-tab-button]", has_text="Обновление данных").count() != 0:
        raise AssertionError("operator route must not expose a separate Обновление данных tab")
    shared_metric_rows = page.evaluate(
        """() => {
          const rows = Array.from(document.querySelectorAll('[data-table-body] tr.metric-data-row'));
          const heights = rows.map((row) => Math.round(row.getBoundingClientRect().height));
          const costCells = Array.from(document.querySelectorAll(
            'td[data-col-id="metric_label"][data-metric-key="our_wb_unit_cost_rub"],'
            + 'td[data-col-id="metric_label"][data-metric-key="total_our_wb_unit_cost_rub"]'
          ));
          return {
            count: rows.length,
            heights: Array.from(new Set(heights)).sort((left, right) => left - right),
            costCellCount: costCells.length,
            costHelpCount: costCells.reduce(
              (count, cell) => count + cell.querySelectorAll(
                '.metric-cost-policy-anchor, .metric-cost-policy-tooltip, [role="tooltip"]'
              ).length,
              0
            ),
            costFocusTargetCount: costCells.reduce(
              (count, cell) => count + cell.querySelectorAll('button, a[href], [tabindex]').length,
              0
            )
          };
        }"""
    )
    if (
        shared_metric_rows["count"] < 1
        or shared_metric_rows["heights"] != [33]
        or shared_metric_rows["costCellCount"] < 2
        or shared_metric_rows["costHelpCount"] != 0
        or shared_metric_rows["costFocusTargetCount"] != 0
    ):
        raise AssertionError(
            f"operator compatibility route must reuse uniform metric rows without cost help UI, got {shared_metric_rows}"
        )
    shared_updated_timestamp = _check_updated_timestamp(page)
    page.locator("[data-filters-toggle]").click()
    operator_columns = page.evaluate(
        """() => {
          const manager = document.querySelector('[data-column-manager]');
          return {
            visible: !!manager && manager.offsetParent !== null,
            insideRail: !!(manager && manager.closest('[data-filters-rail]')),
            summary: ((manager && manager.querySelector('summary') || {}).textContent || '').trim(),
            controlIds: Array.from(document.querySelectorAll('[data-column-visibility-id]')).map((node) => node.getAttribute('data-column-visibility-id') || '')
          };
        }"""
    )
    if operator_columns != {
        "visible": False,
        "insideRail": True,
        "summary": "",
        "controlIds": ["metric_label", "section", "dates"],
    }:
        raise AssertionError(f"retired Columns control must remain hidden while preserving its stored preference metadata, got {operator_columns}")
    page.locator("[data-filters-close]").click()
    return {
        "route": DEFAULT_SHEET_OPERATOR_UI_PATH,
        "tabs": ", ".join(tab_texts),
        "actions": ", ".join(shell_actions),
        "default_active": active_tabs[0],
        "metric_rows": json.dumps(shared_metric_rows, ensure_ascii=False),
        "updated_timestamp": json.dumps(shared_updated_timestamp, ensure_ascii=False),
        "columns": json.dumps(operator_columns, ensure_ascii=False),
    }


def _check_filter_rail_and_sku_metric_filter(page: object) -> dict[str, object]:
    before = page.evaluate(
        """() => {
          const visible = (node) => {
            if (!node) {
              return false;
            }
            const rect = node.getBoundingClientRect();
            const styles = getComputedStyle(node);
            return rect.width > 2 && rect.height > 2 && styles.visibility !== 'hidden' && styles.display !== 'none';
          };
          const header = document.querySelector('[data-table-header]');
          const toggle = document.querySelector('[data-filters-toggle]');
          const loadStatus = document.querySelector('[data-load-warning]');
          const progress = document.querySelector('[data-global-progress]');
          const loadButton = document.querySelector('[data-load-refresh-button]');
          const rail = document.querySelector('[data-filters-rail]');
          const section = document.querySelector('[data-filter-control="section"]');
          const group = document.querySelector('[data-filter-control="group"]');
          const toggleRect = toggle ? toggle.getBoundingClientRect() : {right: 0, top: 0, bottom: 0};
          const statusRect = loadStatus ? loadStatus.getBoundingClientRect() : {left: 0, top: 0, bottom: 0};
          const buttonRect = loadButton ? loadButton.getBoundingClientRect() : {left: 0, top: 0, bottom: 0};
          const progressRect = progress ? progress.getBoundingClientRect() : {left: 0, top: 0, bottom: 0};
          const loadLeft = loadStatus && !loadStatus.hidden
            ? statusRect.left
            : (progress && !progress.hidden ? progressRect.left : buttonRect.left);
          return {
            headerExists: !!header,
            toggleVisible: visible(toggle),
            toggleText: toggle ? (toggle.textContent || '').trim() : '',
            toggleAriaExpanded: toggle ? toggle.getAttribute('aria-expanded') : '',
            toggleLeftOfLoadCluster: !!toggle && toggleRect.right <= loadLeft + 2,
            railHidden: rail ? !!rail.hidden : null,
            sectionInRail: !!(rail && section && rail.contains(section)),
            groupInRail: !!(rail && group && rail.contains(group)),
            sectionVisibleBeforeOpen: visible(section),
            groupVisibleBeforeOpen: visible(group),
            sectionCount: document.querySelectorAll('[data-filter-control="section"]').length,
            groupCount: document.querySelectorAll('[data-filter-control="group"]').length,
            skuPickerCount: document.querySelectorAll('[data-sku-metric-picker]').length
          };
        }"""
    )
    if (
        not before["headerExists"]
        or not before["toggleVisible"]
        or before["toggleText"] != "Фильтры"
        or before["toggleAriaExpanded"] != "false"
        or not before["toggleLeftOfLoadCluster"]
        or before["railHidden"] is not True
        or not before["sectionInRail"]
        or not before["groupInRail"]
        or before["sectionVisibleBeforeOpen"]
        or before["groupVisibleBeforeOpen"]
        or int(before["sectionCount"]) != 1
        or int(before["groupCount"]) != 1
        or int(before["skuPickerCount"]) != 1
    ):
        raise AssertionError(f"filter button/closed rail layout mismatch, got {before}")

    page.locator("[data-filters-toggle]").click()
    page.wait_for_selector("[data-filters-rail]:not([hidden])", timeout=5000)
    opened = page.evaluate(
        """() => {
          const visible = (node) => {
            if (!node) {
              return false;
            }
            const rect = node.getBoundingClientRect();
            const styles = getComputedStyle(node);
            return rect.width > 2 && rect.height > 2 && styles.visibility !== 'hidden' && styles.display !== 'none';
          };
          const rail = document.querySelector('[data-filters-rail]');
          const section = document.querySelector('[data-filter-control="section"]');
          const group = document.querySelector('[data-filter-control="group"]');
          const picker = document.querySelector('[data-sku-metric-picker]');
          return {
            railHidden: rail ? !!rail.hidden : null,
            toggleAriaExpanded: (document.querySelector('[data-filters-toggle]') || {}).getAttribute?.('aria-expanded') || '',
            sectionVisible: visible(section),
            groupVisible: visible(group),
            pickerVisible: visible(picker),
            sectionLabel: section ? (section.getAttribute('aria-label') || '') : '',
            groupLabel: group ? (group.getAttribute('aria-label') || '') : '',
            summary: ((document.querySelector('[data-sku-metric-summary]') || {}).textContent || '').trim()
          };
        }"""
    )
    if (
        opened["railHidden"]
        or opened["toggleAriaExpanded"] != "true"
        or not opened["sectionVisible"]
        or not opened["groupVisible"]
        or not opened["pickerVisible"]
        or opened["sectionLabel"] != "Секции"
        or opened["groupLabel"] != "Группа"
        or opened["summary"] != "SKU-метрики: все"
    ):
        raise AssertionError(f"opened filter rail mismatch, got {opened}")

    page.locator("[data-sku-metric-toggle]").click()
    page.wait_for_selector("[data-sku-metric-panel]:not([hidden])", timeout=5000)
    default_state = page.evaluate(
        """() => {
          const visible = (node) => {
            if (!node) {
              return false;
            }
            const rect = node.getBoundingClientRect();
            const styles = getComputedStyle(node);
            return rect.width > 2 && rect.height > 2 && styles.visibility !== 'hidden' && styles.display !== 'none';
          };
          const all = document.querySelector('[data-sku-metric-all]');
          const options = Array.from(document.querySelectorAll('[data-sku-metric-option]'));
          const visibleSkuRows = Array.from(document.querySelectorAll('[data-table-body] tr[data-row-kind="sku"]'));
          const visibleTotalRows = Array.from(document.querySelectorAll('[data-table-body] tr[data-row-kind="total"]'));
          const skuMetricKeys = Array.from(new Set(visibleSkuRows.map((row) => {
            const cell = row.querySelector('[data-metric-key]');
            return cell ? (cell.getAttribute('data-metric-key') || '') : '';
          }).filter(Boolean)));
          const totalMetricKeys = Array.from(new Set(visibleTotalRows.map((row) => {
            const cell = row.querySelector('[data-metric-key]');
            return cell ? (cell.getAttribute('data-metric-key') || '') : '';
          }).filter(Boolean)));
          const optionValues = options.map((node) => node.value || node.getAttribute('data-sku-metric-option') || '').filter(Boolean);
          const presentationRows = Array.from(document.querySelectorAll(
            '[data-metric-config-row][data-sku-metric-key]:not(.is-header)'
          )).filter((row) => !!(row.getAttribute('data-sku-metric-key') || ''));
          const nonHiddenPresentationKeys = presentationRows
            .filter((row) => (row.getAttribute('data-metric-display-status') || '') !== 'hidden')
            .map((row) => row.getAttribute('data-sku-metric-key') || '')
            .filter(Boolean);
          const collapsedPresentationKeys = presentationRows
            .filter((row) => (row.getAttribute('data-metric-display-status') || '') === 'collapsed')
            .map((row) => row.getAttribute('data-sku-metric-key') || '')
            .filter(Boolean);
          const hiddenPresentationKeys = presentationRows
            .filter((row) => (row.getAttribute('data-metric-display-status') || '') === 'hidden')
            .map((row) => row.getAttribute('data-sku-metric-key') || '')
            .filter(Boolean);
          const targetMetric = skuMetricKeys.find((key) => optionValues.includes(key)) || optionValues[0] || '';
          const firstOption = document.querySelector('[data-sku-metric-options] > .sku-metric-option');
          const toggle = document.querySelector('[data-sku-metric-toggle]');
          const panel = document.querySelector('[data-sku-metric-panel]');
          const separator = document.querySelector('[data-table-body] tr.sku-separator-row');
          const separatorCell = separator ? separator.querySelector('td') : null;
          const separatorLabel = separator ? separator.querySelector('.sku-separator-label') : null;
          const toggleStyle = toggle ? getComputedStyle(toggle) : null;
          const panelStyle = panel ? getComputedStyle(panel) : null;
          const separatorCellStyle = separatorCell ? getComputedStyle(separatorCell) : null;
          const separatorLabelStyle = separatorLabel ? getComputedStyle(separatorLabel) : null;
          return {
            allChecked: !!(all && all.checked),
            checkedIndividualCount: options.filter((node) => node.checked).length,
            optionCount: options.length,
            firstOptionIsAll: !!(firstOption && firstOption.classList.contains('sku-metric-option-all')),
            optionValues,
            nonHiddenPresentationKeys,
            collapsedPresentationKeys,
            hiddenPresentationKeys,
            selectionModeLabels: Array.from(document.querySelectorAll('[data-sku-metric-mode]')).map((node) => (node.textContent || '').trim()),
            configurePresetVisible: visible(document.querySelector('[data-sku-preset-configure]')),
            skuMetricKeys,
            totalMetricKeys,
            skuRowCount: visibleSkuRows.length,
            totalRowCount: visibleTotalRows.length,
            targetMetric,
            skuMetricToggleBackground: toggleStyle ? toggleStyle.backgroundColor : '',
            skuMetricPanelBackground: panelStyle ? panelStyle.backgroundColor : '',
            separatorRowHeight: separator ? separator.getBoundingClientRect().height : 0,
            separatorCellPaddingTop: separatorCellStyle ? separatorCellStyle.paddingTop : '',
            separatorCellPaddingBottom: separatorCellStyle ? separatorCellStyle.paddingBottom : '',
            separatorLabelLineHeight: separatorLabelStyle ? separatorLabelStyle.lineHeight : '',
            separatorLabelPaddingTop: separatorLabelStyle ? separatorLabelStyle.paddingTop : '',
            separatorLabelPaddingRight: separatorLabelStyle ? separatorLabelStyle.paddingRight : '',
            separatorLabelPaddingBottom: separatorLabelStyle ? separatorLabelStyle.paddingBottom : '',
            separatorLabelPaddingLeft: separatorLabelStyle ? separatorLabelStyle.paddingLeft : '',
            separatorLabelBackground: separatorLabelStyle ? separatorLabelStyle.backgroundColor : '',
            separatorLabelBorderTopWidth: separatorLabelStyle ? separatorLabelStyle.borderTopWidth : '',
            separatorLabelBorderRadius: separatorLabelStyle ? separatorLabelStyle.borderRadius : '',
            separatorLabelFontSize: separatorLabelStyle ? separatorLabelStyle.fontSize : '',
            separatorLabelFontWeight: separatorLabelStyle ? separatorLabelStyle.fontWeight : ''
          };
        }"""
    )
    white_backgrounds = {"rgb(255, 255, 255)", "rgba(255, 255, 255, 1)", "white"}
    label_backgrounds = {"rgba(0, 0, 0, 0)", "transparent"}
    separator_font_size = float(str(default_state["separatorLabelFontSize"]).replace("px", "") or 0)
    separator_line_height = float(str(default_state["separatorLabelLineHeight"]).replace("px", "") or 0)
    separator_padding = [
        float(str(default_state[key]).replace("px", "") or 0)
        for key in (
            "separatorLabelPaddingTop",
            "separatorLabelPaddingRight",
            "separatorLabelPaddingBottom",
            "separatorLabelPaddingLeft",
        )
    ]
    separator_font_weight = int(float(default_state["separatorLabelFontWeight"] or 0))
    if (
        not default_state["allChecked"]
        or int(default_state["checkedIndividualCount"]) != 0
        or int(default_state["optionCount"]) < 2
        or not default_state["firstOptionIsAll"]
        or default_state["optionValues"] != default_state["nonHiddenPresentationKeys"]
        or not set(default_state["skuMetricKeys"]).issubset(set(default_state["optionValues"]))
        or not set(default_state["collapsedPresentationKeys"]).issubset(set(default_state["optionValues"]))
        or set(default_state["hiddenPresentationKeys"]) & set(default_state["optionValues"])
        or not any(label.startswith("Ручной выбор") for label in default_state["selectionModeLabels"])
        or not any(label.startswith("Анализ") for label in default_state["selectionModeLabels"])
        or not default_state["configurePresetVisible"]
        or not default_state["targetMetric"]
        or len(default_state["skuMetricKeys"]) < 2
        or len(default_state["totalMetricKeys"]) < 2
        or int(default_state["skuRowCount"]) <= 0
        or int(default_state["totalRowCount"]) <= 0
        or default_state["skuMetricToggleBackground"] in white_backgrounds
        or default_state["skuMetricPanelBackground"] in white_backgrounds
        or float(default_state["separatorRowHeight"]) <= separator_line_height
        or float(default_state["separatorRowHeight"]) > (
            separator_line_height * 3 + separator_padding[0] + separator_padding[2] + 2
        )
        or default_state["separatorCellPaddingTop"] != "0px"
        or default_state["separatorCellPaddingBottom"] != "0px"
        or any(value <= 0 for value in separator_padding)
        or default_state["separatorLabelBackground"] not in label_backgrounds
        or default_state["separatorLabelBorderTopWidth"] != "0px"
        or default_state["separatorLabelBorderRadius"] != "0px"
        or not (20 <= separator_font_size <= 23)
        or separator_font_weight < 700
    ):
        raise AssertionError(f"SKU metric picker default state mismatch, got {default_state}")

    target_metric = str(default_state["targetMetric"])
    page.evaluate(
        """(metricKey) => {
          const selector = '[data-sku-metric-option="' + CSS.escape(metricKey) + '"]';
          const option = document.querySelector(selector);
          if (!option) {
            throw new Error('missing option ' + metricKey);
          }
          option.click();
        }""",
        target_metric,
    )
    draft_state = page.evaluate(
        """(metricKey) => {
          const selector = '[data-sku-metric-option="' + CSS.escape(metricKey) + '"]';
          const all = document.querySelector('[data-sku-metric-all]');
          const option = document.querySelector(selector);
          return {
            allChecked: !!(all && all.checked),
            targetChecked: !!(option && option.checked),
            checkedIndividualCount: Array.from(document.querySelectorAll('[data-sku-metric-option]')).filter((node) => node.checked).length,
            summary: ((document.querySelector('[data-sku-metric-summary]') || {}).textContent || '').trim()
          };
        }""",
        target_metric,
    )
    if draft_state["allChecked"] or not draft_state["targetChecked"] or int(draft_state["checkedIndividualCount"]) != 1:
        raise AssertionError(f"SKU metric draft selection mismatch, got {draft_state}")

    page.locator("[data-sku-metric-apply]").click()
    page.wait_for_function(
        """(metricKey) => {
          const skuRows = Array.from(document.querySelectorAll('[data-table-body] tr[data-row-kind="sku"]'));
          if (!skuRows.length) {
            return false;
          }
          return skuRows.every((row) => {
            const cell = row.querySelector('[data-metric-key]');
            return cell && (cell.getAttribute('data-metric-key') || '') === metricKey;
          });
        }""",
        arg=target_metric,
        timeout=5000,
    )
    narrowed = page.evaluate(
        """(metricKey) => {
          const metricKeysForKind = (kind) => Array.from(new Set(Array.from(document.querySelectorAll('[data-table-body] tr[data-row-kind="' + kind + '"]')).map((row) => {
            const cell = row.querySelector('[data-metric-key]');
            return cell ? (cell.getAttribute('data-metric-key') || '') : '';
          }).filter(Boolean)));
          const skuRows = Array.from(document.querySelectorAll('[data-table-body] tr[data-row-kind="sku"]'));
          const separators = Array.from(document.querySelectorAll('[data-table-body] tr.sku-separator-row'));
          const separatorsHaveSkuRows = separators.every((row) => {
            const next = row.nextElementSibling;
            return !!next && (next.getAttribute('data-row-kind') || '') === 'sku';
          });
          return {
            summary: ((document.querySelector('[data-sku-metric-summary]') || {}).textContent || '').trim(),
            panelHidden: !!(document.querySelector('[data-sku-metric-panel]') || {}).hidden,
            skuMetricKeys: metricKeysForKind('sku'),
            totalMetricKeys: metricKeysForKind('total'),
            skuRowCount: skuRows.length,
            separatorsHaveSkuRows,
            targetMetric: metricKey
          };
        }""",
        target_metric,
    )
    if (
        narrowed["summary"] != "SKU-метрики: 1"
        or not narrowed["panelHidden"]
        or narrowed["skuMetricKeys"] != [target_metric]
        or set(narrowed["totalMetricKeys"]) != set(default_state["totalMetricKeys"])
        or int(narrowed["skuRowCount"]) >= int(default_state["skuRowCount"])
        or not narrowed["separatorsHaveSkuRows"]
    ):
        raise AssertionError(f"SKU metric filter must narrow only SKU rows and keep total rows full, got {narrowed}")

    page.locator("[data-sku-metric-toggle]").click()
    page.wait_for_selector("[data-sku-metric-panel]:not([hidden])", timeout=5000)
    page.locator("[data-sku-metric-reset]").click()
    page.wait_for_function(
        """(expectedCount) => {
          const keys = new Set(Array.from(document.querySelectorAll('[data-table-body] tr[data-row-kind="sku"] [data-metric-key]'))
            .map((node) => node.getAttribute('data-metric-key') || '')
            .filter(Boolean));
          return keys.size === expectedCount;
        }""",
        arg=len(default_state["skuMetricKeys"]),
        timeout=5000,
    )
    reset = page.evaluate(
        """() => ({
          summary: ((document.querySelector('[data-sku-metric-summary]') || {}).textContent || '').trim(),
          allChecked: !!(document.querySelector('[data-sku-metric-all]') || {}).checked,
          checkedIndividualCount: Array.from(document.querySelectorAll('[data-sku-metric-option]')).filter((node) => node.checked).length,
          skuMetricKeys: Array.from(new Set(Array.from(document.querySelectorAll('[data-table-body] tr[data-row-kind="sku"] [data-metric-key]'))
            .map((node) => node.getAttribute('data-metric-key') || '')
            .filter(Boolean))),
          totalMetricKeys: Array.from(new Set(Array.from(document.querySelectorAll('[data-table-body] tr[data-row-kind="total"] [data-metric-key]'))
            .map((node) => node.getAttribute('data-metric-key') || '')
            .filter(Boolean)))
        })"""
    )
    if (
        reset["summary"] != "SKU-метрики: все"
        or not reset["allChecked"]
        or int(reset["checkedIndividualCount"]) != 0
        or set(reset["skuMetricKeys"]) != set(default_state["skuMetricKeys"])
        or set(reset["totalMetricKeys"]) != set(default_state["totalMetricKeys"])
    ):
        raise AssertionError(f"SKU metric reset must restore full table, got {reset}")

    page.locator("[data-filters-close]").click()
    page.wait_for_function("() => !!document.querySelector('[data-filters-rail]').hidden", timeout=5000)
    return {
        "button": "Фильтры",
        "default": "SKU-метрики: все",
        "target_metric": target_metric,
        "sku_rows_before": default_state["skuRowCount"],
        "sku_rows_filtered": narrowed["skuRowCount"],
        "total_metric_count": len(default_state["totalMetricKeys"]),
        "reset_full": True,
    }


def _check_stale_history_storage_ignored(page: object, base_url: str) -> dict[str, object]:
    if not base_url.startswith("http://127.0.0.1"):
        return {"skipped": "public base-url mode"}
    page.evaluate(
        """async () => {
          const response = await fetch('/v1/sheet-vitrina-v1/web-vitrina?surface=page_composition&history_mode=explicit&date_from=2026-04-20&date_to=2026-04-24&include_table_data=1');
          const payload = await response.json();
          localStorage.setItem('wb-core:sheet-vitrina-v1:web-vitrina:legacy-period:v0', JSON.stringify({
            date_from: '2026-04-20',
            date_to: '2026-04-24',
            preset: 'legacy'
          }));
          localStorage.setItem('wb_core_web_vitrina_legacy_history_range', '2026-04-20..2026-04-24');
          localStorage.setItem('wb-core:sheet-vitrina-v1:web-vitrina:page-state:v1:period', '{broken-json');
          localStorage.setItem('wb_core_web_vitrina_table_snapshot_v1', JSON.stringify({
            version: 1,
            request_key: '/v1/sheet-vitrina-v1/web-vitrina?surface=page_composition',
            saved_at: '2026-04-24T12:00:00Z',
            snapshot_id: 'obsolete-april-no-query-cache',
            as_of_date: '2026-04-24',
            payload: payload
          }));
        }"""
    )
    page.goto(base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH, wait_until="commit")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    state = page.evaluate(
        """() => ({
          label: (document.querySelector('[data-history-label]') || {}).textContent || '',
          dateFrom: (document.querySelector('[data-history-date-from]') || {}).value || '',
          dateTo: (document.querySelector('[data-history-date-to]') || {}).value || '',
          query: window.location.search,
          freshnessBadgeCount: document.querySelectorAll('[data-table-freshness-indicator]').length,
          loadStatusCount: document.querySelectorAll('[data-table-load-status]').length,
          bodyText: document.body ? (document.body.innerText || '') : '',
          cachePresent: !!localStorage.getItem('wb_core_web_vitrina_table_snapshot_v1'),
          legacyPeriodPresent: !!localStorage.getItem('wb-core:sheet-vitrina-v1:web-vitrina:legacy-period:v0'),
          legacyRangePresent: !!localStorage.getItem('wb_core_web_vitrina_legacy_history_range'),
          brokenPeriodPresent: !!localStorage.getItem('wb-core:sheet-vitrina-v1:web-vitrina:page-state:v1:period')
        })"""
    )
    if state["label"].strip() != "08.04.2026 - 21.04.2026":
        raise AssertionError(f"stale browser history storage must not override rolling two-week default, got {state}")
    if state["dateFrom"] != "2026-04-08" or state["dateTo"] != "2026-04-21" or state["query"]:
        raise AssertionError(f"stale/broken history storage must fall back to no-query default, got {state}")
    if "20.04.2026 - 24.04.2026" in state["label"]:
        raise AssertionError(f"legacy April range leaked into history label, got {state}")
    if "20.04.2026 - 24.04.2026" in state["bodyText"] or "2026-04-20..2026-04-24" in state["bodyText"]:
        raise AssertionError(f"legacy April range leaked into rendered page, got {state}")
    if state["cachePresent"] or state["legacyPeriodPresent"] or state["legacyRangePresent"] or state["brokenPeriodPresent"]:
        raise AssertionError(f"obsolete persisted history state must be reset on no-query load, got {state}")
    if state["freshnessBadgeCount"] != 0 or state["loadStatusCount"] != 1:
        raise AssertionError(f"freshness badge must be absent while load-status lamp remains, got {state}")
    return state


def _check_metric_toolbar_removed(page: object) -> dict[str, object]:
    storage_key = "wb-core:sheet-vitrina-v1:web-vitrina:page-state:v1:selected-metrics:v1"
    state_before = page.evaluate(
        """() => {
          const toolbar = document.querySelector('[data-table-toolbar]');
          return {
            labels: toolbar ? Array.from(toolbar.querySelectorAll('.filter-label')).map((node) => (node.textContent || '').trim()).filter(Boolean) : [],
            managerCount: document.querySelectorAll('[data-metric-manager]').length,
            optionCount: document.querySelectorAll('[data-metric-filter-option]').length,
            summaryCount: document.querySelectorAll('[data-metric-summary-label]').length,
            visibleMetricCount: new Set(Array.from(document.querySelectorAll('[data-table-body] [data-metric-key]'))
              .map((node) => node.getAttribute('data-metric-key') || '')
              .filter(Boolean)).size
          };
        }"""
    )
    if (
        "Метрики" in state_before["labels"]
        or int(state_before["managerCount"]) != 0
        or int(state_before["optionCount"]) != 0
        or int(state_before["summaryCount"]) != 0
        or int(state_before["visibleMetricCount"]) < 4
    ):
        raise AssertionError(f"old toolbar metric selector must be absent and non-authoritative, got {state_before}")

    page.evaluate(
        """(key) => window.localStorage.setItem(key, JSON.stringify({
          version: 1,
          selected_metric_keys: ['obsolete_metric_key']
        }))""",
        storage_key,
    )
    page.reload(wait_until="commit")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    state_after = page.evaluate(
        """() => ({
          managerCount: document.querySelectorAll('[data-metric-manager]').length,
          optionCount: document.querySelectorAll('[data-metric-filter-option]').length,
          visibleMetricCount: new Set(Array.from(document.querySelectorAll('[data-table-body] [data-metric-key]'))
            .map((node) => node.getAttribute('data-metric-key') || '')
            .filter(Boolean)).size
        })"""
    )
    if int(state_after["managerCount"]) != 0 or int(state_after["optionCount"]) != 0 or int(state_after["visibleMetricCount"]) < 4:
        raise AssertionError(f"obsolete old metric selector storage must be ignored safely, got {state_after}")
    return {
        "toolbar_metric_label_absent": "Метрики" not in state_before["labels"],
        "old_manager_absent": state_after["managerCount"] == 0,
        "obsolete_storage_ignored": True,
    }


def _check_metric_presentation_controls(page: object) -> dict[str, object]:
    storage_key = "wb-core:sheet-vitrina-v1:web-vitrina:page-state:v1:metric-presentation:v1"
    _trigger_hidden_reset(page)
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=5000)
    trigger = page.locator("[data-metrics-settings-open]")
    modal = page.locator("[data-metrics-presentation]")
    if trigger.count() != 1 or modal.count() != 1:
        raise AssertionError("metric settings must expose one trigger and one modal")
    if modal.get_attribute("hidden") is None:
        raise AssertionError("metric settings modal must start closed")
    if page.locator("details[data-metrics-presentation]").count() or page.locator("[data-metric-sync-from-total]").count():
        raise AssertionError("legacy inline settings and Как Итого must be absent")

    trigger.focus()
    trigger.click()
    page.wait_for_selector("[data-metrics-presentation]:not([hidden])", timeout=5000)
    page.wait_for_timeout(80)
    initial = page.evaluate(
        """() => {
          const modal = document.querySelector('[data-metrics-presentation]');
          const dialog = modal ? modal.querySelector('[role="dialog"]') : null;
          const body = modal ? modal.querySelector('[data-metrics-presentation-body]') : null;
          const table = modal ? modal.querySelector('[data-metrics-config-scope-table]') : null;
          const rows = Array.from(modal ? modal.querySelectorAll('[data-metric-config-row]:not(.is-header)') : []);
          const mapRow = (row) => ({
            logicalId: row.getAttribute('data-logical-metric-id') || '',
            totalKey: row.getAttribute('data-total-metric-key') || '',
            skuKey: row.getAttribute('data-sku-metric-key') || '',
            availability: row.getAttribute('data-metric-availability') || '',
            status: row.getAttribute('data-metric-display-status') || '',
            badge: ((row.querySelector('.metrics-config-scope-badge') || {}).textContent || '').trim(),
            badgeAria: (row.querySelector('.metrics-config-scope-badge') || {}).getAttribute?.('aria-label') || '',
            handleCount: row.querySelectorAll('[data-metric-drag-handle]').length,
            selectOptions: Array.from(row.querySelectorAll('[data-metric-display-select] option')).map((node) => (node.textContent || '').trim())
          });
          const rect = dialog ? dialog.getBoundingClientRect() : {left: 0, top: 0, right: 0, bottom: 0};
          return {
            dialogRole: dialog ? dialog.getAttribute('role') : '',
            ariaModal: dialog ? dialog.getAttribute('aria-modal') : '',
            tableCount: modal ? modal.querySelectorAll('[data-metrics-config-scope-table]').length : 0,
            tableScope: table ? table.getAttribute('data-metrics-config-scope') : '',
            headers: Array.from(table ? table.querySelectorAll('.metrics-config-row.is-header [role="columnheader"]') : []).map((node) => (node.textContent || '').trim()),
            selectionButton: ((table ? table.querySelector('[data-metric-selection-toggle]') : null) || {}).textContent?.trim() || '',
            bulkOptions: Array.from(table ? table.querySelectorAll('[data-metric-bulk-display] option') : []).map((node) => (node.textContent || '').trim()),
            bulkDisabled: !!((table ? table.querySelector('[data-metric-bulk-display]') : null) || {}).disabled,
            summary: ((modal ? modal.querySelector('[data-metrics-presentation-summary]') : null) || {}).textContent?.trim() || '',
            rows: rows.map(mapRow),
            logicalIdsUnique: new Set(rows.map((row) => row.getAttribute('data-logical-metric-id') || '')).size === rows.length,
            focusedClose: !!(modal && document.activeElement && document.activeElement.matches('[data-metrics-settings-close]')),
            bodyScrollable: !!body && body.scrollHeight > body.clientHeight,
            modalInsideViewport: rect.left >= 0 && rect.top >= 0 && rect.right <= innerWidth + 1 && rect.bottom <= innerHeight + 1
          };
        }"""
    )
    rows = initial["rows"]
    if any(
        row[scope_key] in LEGACY_STOCK_METRIC_KEYS
        for row in rows
        for scope_key in ("totalKey", "skuKey")
    ):
        raise AssertionError("legacy stock metrics must remain absent from active metric settings")
    if (
        initial["dialogRole"] != "dialog"
        or initial["ariaModal"] != "true"
        or initial["tableCount"] != 1
        or initial["tableScope"] != "unified"
        or initial["headers"] != ["Метрика", "Группа", "Отображение", "Группы×", "SKU×"]
        or initial["selectionButton"] != "Выбрать"
        or initial["bulkOptions"] != ["Отображение", "Показано", "Свернуто", "Скрыто"]
        or not initial["bulkDisabled"]
        or not initial["logicalIdsUnique"]
        or not initial["focusedClose"]
        or not initial["bodyScrollable"]
        or not initial["modalInsideViewport"]
        or not rows
    ):
        raise AssertionError(f"unified metric modal contract mismatch, got {initial}")
    if any(
        row["handleCount"] != 1
        or row["selectOptions"] != ["Показано", "Свернуто", "Скрыто"]
        or not row["logicalId"]
        or row["availability"] not in {"common", "total", "sku"}
        for row in rows
    ):
        raise AssertionError(f"unified metric rows must be compact and complete, got {rows}")

    common_rows = [row for row in rows if row["availability"] == "common"]
    total_only_rows = [row for row in rows if row["availability"] == "total"]
    sku_only_rows = [row for row in rows if row["availability"] == "sku"]
    if (
        not common_rows
        or not total_only_rows
        or not sku_only_rows
        or any(not row["totalKey"] or not row["skuKey"] or row["badge"] for row in common_rows)
        or any(row["badge"] != "Итого" or row["badgeAria"] != "Доступна для итогов" for row in total_only_rows)
        or any(row["badge"] != "SKU" or row["badgeAria"] != "Доступна только для SKU" for row in sku_only_rows)
    ):
        raise AssertionError(
            "common rows must merge without badges while scope-only rows keep accessible badges, "
            f"common={common_rows}, total_only={total_only_rows}, sku_only={sku_only_rows}"
        )
    if "общих" not in initial["summary"] or "только для итогов" not in initial["summary"] or "только SKU" not in initial["summary"]:
        raise AssertionError(f"modal summary must explain the dynamic logical catalog, got {initial['summary']!r}")

    pairing_safety = page.evaluate(
        """() => {
          const row = (scope, metricKey, label) => ({
            row_kind: scope === 'total' ? 'total' : 'sku',
            section_id: 'section:test',
            values: {
              metric_key: {value: metricKey},
              metric_label: {display_text: label},
              section: {display_text: 'Тест'}
            }
          });
          const payload = {
            filter_surface: {controls: [{
              control_id: 'metric',
              options: [
                {
                  value: 'catalog_same',
                  label: 'Каталожная пара',
                  scope_group_id: 'total',
                  scope_group_label: 'Итого',
                  section_id: 'section:catalog',
                  section_label: 'Каталог'
                },
                {
                  value: 'catalog_same',
                  label: 'Каталожная пара',
                  scope_group_id: 'sku',
                  scope_group_label: 'SKU',
                  section_id: 'section:catalog',
                  section_label: 'Каталог'
                }
              ]
            }]},
            table_surface: {rows: [
              row('total', 'avg_price', 'Цена'),
              row('sku', 'price', 'Цена'),
              row('total', 'same', 'Точная пара'),
              row('sku', 'same', 'Точная пара'),
              row('total', 'total_alpha', 'Неоднозначная'),
              row('sku', 'total_alpha', 'Неоднозначная'),
              row('sku', 'alpha', 'Неоднозначная'),
              row('total', 'total_gamma', 'Обратная неоднозначность'),
              row('total', 'gamma_total', 'Обратная неоднозначность'),
              row('sku', 'gamma', 'Обратная неоднозначность'),
              row('total', 'total_unrelated_one', 'Одинаковый текст'),
              row('sku', 'unrelated_two', 'Одинаковый текст')
            ]}
          };
          const model = buildMetricPresentationModel(payload);
          return model.logicalMetrics.map((record) => ({
            availability: record.availability,
            totalKey: record.totalKey || '',
            skuKey: record.skuKey || ''
          }));
        }"""
    )
    pairing_common = {
        (str(row["totalKey"]), str(row["skuKey"]))
        for row in pairing_safety
        if row["availability"] == "common"
    }
    if pairing_common != {
        ("avg_price", "price"),
        ("same", "same"),
        ("catalog_same", "catalog_same"),
    }:
        raise AssertionError(
            "pairing must use only mutually unique key evidence and never label similarity, "
            f"got {pairing_safety}"
        )
    pairing_keys = {
        (str(row["availability"]), str(row["totalKey"]), str(row["skuKey"]))
        for row in pairing_safety
    }
    expected_scope_only = {
        ("total", "total_alpha", ""),
        ("sku", "", "total_alpha"),
        ("sku", "", "alpha"),
        ("total", "total_gamma", ""),
        ("total", "gamma_total", ""),
        ("sku", "", "gamma"),
        ("total", "total_unrelated_one", ""),
        ("sku", "", "unrelated_two"),
    }
    if not expected_scope_only.issubset(pairing_keys) or len(pairing_safety) != 11:
        raise AssertionError(
            "ambiguous and newly unmatched metrics must remain lossless scope-only rows, "
            f"got {pairing_safety}"
        )

    # The catalog can add metrics with no values in this ready fixture. Exercise
    # both projections of known populated rows, independently of catalog growth.
    fixture_common_rows = [
        row for row in common_rows if row["skuKey"] in {"view_count", "orderCount"}
    ]
    if len(fixture_common_rows) != 2:
        raise AssertionError(f"selection needs both populated TOTAL/SKU fixture pairs, got {fixture_common_rows}")
    initial_counts = _visible_metric_key_counts(page)
    for row in fixture_common_rows:
        if any(initial_counts.get(str(row[key]), 0) <= 0 for key in ("totalKey", "skuKey")):
            raise AssertionError(f"selection fixture pairs must initially render in both scopes: {row}")
    first_common, second_common = fixture_common_rows
    first_id = str(first_common["logicalId"])
    second_id = str(second_common["logicalId"])
    page.locator("[data-metric-selection-toggle]").click()
    page.locator(
        f'[data-metric-selection-checkbox][data-metric-config-key="{_css_attr(first_id)}"]'
    ).check()
    page.locator(
        f'[data-metric-selection-checkbox][data-metric-config-key="{_css_attr(second_id)}"]'
    ).check()
    selection = page.evaluate(
        """() => ({
          button: (document.querySelector('[data-metric-selection-toggle]') || {}).textContent?.trim() || '',
          checked: Array.from(document.querySelectorAll('[data-metric-selection-checkbox]:checked')).map((node) => node.getAttribute('data-metric-config-key') || ''),
          selectedRows: document.querySelectorAll('[data-metric-config-row].is-selected').length,
          bulkDisabled: !!(document.querySelector('[data-metric-bulk-display]') || {}).disabled
        })"""
    )
    if (
        selection["button"] != "Готово"
        or selection["checked"] != [first_id, second_id]
        or selection["selectedRows"] != 2
        or selection["bulkDisabled"]
    ):
        raise AssertionError(f"transient unified multi-select mismatch, got {selection}")
    page.locator("[data-metric-bulk-display]").select_option("hidden")
    if _visible_metric_key_counts(page) != initial_counts:
        raise AssertionError("unsaved bulk metric draft must not change the table")
    page.locator("[data-metrics-settings-save]").click()
    page.wait_for_timeout(200)
    hidden_counts = _visible_metric_key_counts(page)
    for row in (first_common, second_common):
        if hidden_counts.get(str(row["totalKey"]), 0) or hidden_counts.get(str(row["skuKey"]), 0):
            raise AssertionError(f"saved bulk status must apply to both TOTAL/SKU variants, row={row}, counts={hidden_counts}")
    trigger.click()
    page.locator("[data-metric-list-filter]").select_option("all")
    page.locator("[data-metric-selection-toggle]").click()
    for logical_id in (first_id, second_id):
        page.locator(f'[data-metric-selection-checkbox][data-metric-config-key="{_css_attr(logical_id)}"]').check()
    page.locator("[data-metric-bulk-display]").select_option("shown")
    if _visible_metric_key_counts(page) != hidden_counts:
        raise AssertionError("unsaved restore draft must not change the hidden table metrics")
    page.locator("[data-metrics-settings-save]").click()
    page.wait_for_timeout(150)
    restored_counts = _visible_metric_key_counts(page)
    for row in (first_common, second_common):
        if not all(restored_counts.get(str(row[key]),0)>0 for key in ("totalKey","skuKey")):
            raise AssertionError(f"saving the restored bulk status must restore both projections, got {restored_counts}")
    trigger.click()
    page.wait_for_selector("[data-metrics-presentation]:not([hidden])", timeout=5000)

    before_order = page.evaluate(
        "() => Array.from(document.querySelectorAll('[data-metric-config-row]:not(.is-header)')).map((row) => row.getAttribute('data-logical-metric-id') || '')"
    )
    source_selector = (
        f'[data-metric-config-row="{_css_attr(first_id)}"] [data-metric-drag-handle]'
    )
    target_selector = f'[data-metric-config-row="{_css_attr(second_id)}"]'
    _dispatch_html5_drag_after(page, source_selector=source_selector, target_selector=target_selector)
    page.wait_for_timeout(250)
    after_order = page.evaluate(
        "() => Array.from(document.querySelectorAll('[data-metric-config-row]:not(.is-header)')).map((row) => row.getAttribute('data-logical-metric-id') || '')"
    )
    if (
        len(after_order) != len(set(after_order))
        or set(after_order) != set(before_order)
        or not _appears_after(after_order, first_id, second_id)
    ):
        raise AssertionError(f"unified DnD must move one logical row without loss, before={before_order}, after={after_order}")

    page.locator(
        f'[data-metric-config-row="{_css_attr(first_id)}"] [data-metric-display-select]'
    ).select_option("collapsed")
    if _visible_metric_key_counts(page) != restored_counts:
        raise AssertionError("unsaved DnD/status draft must not change the rendered table")
    page.locator("[data-metrics-settings-save]").click()
    page.wait_for_timeout(700)
    persisted = page.evaluate(
        """async (logicalId) => {
          const response = await fetch('/v1/sheet-vitrina-v1/web-vitrina/user-config', {headers: {'Accept': 'application/json'}});
          const payload = response.ok ? await response.json() : {};
          const config = (payload || {}).config || {};
          return {
            version: Number(config.version || 0),
            status: (((config.presentation || {}).display || {})[logicalId] || ''),
            order: ((config.presentation || {}).order || []),
            migration: !!(((config.migrations || {}).unified_presentation_v1))
          };
        }""",
        first_id,
    )
    if (
        persisted["version"] != 5
        or persisted["status"] != "collapsed"
        or persisted["order"] != after_order
        or not persisted["migration"]
    ):
        raise AssertionError(f"unified presentation must persist server-side as v5, got {persisted}")

    trigger.click()
    page.wait_for_selector("[data-metrics-presentation]:not([hidden])", timeout=5000)
    body_scroll_before = page.evaluate(
        """() => {
          const body = document.querySelector('[data-metrics-presentation-body]');
          if (!body) return 0;
          body.scrollTop = Math.min(140, Math.max(0, body.scrollHeight - body.clientHeight));
          return Math.round(body.scrollTop);
        }"""
    )
    page.locator("[data-metric-selection-toggle]").click()
    page.wait_for_timeout(80)
    body_scroll_after = page.evaluate(
        "() => Math.round((document.querySelector('[data-metrics-presentation-body]') || {}).scrollTop || 0)"
    )
    if body_scroll_before <= 0 or body_scroll_after < body_scroll_before - 6:
        raise AssertionError(
            f"modal scroll must survive transient rerender, before={body_scroll_before}, after={body_scroll_after}"
        )

    page.locator(f'[data-metric-config-row="{_css_attr(first_id)}"] [data-metric-display-select]').select_option("shown")
    page.keyboard.press("Escape")
    trigger_focused = page.evaluate(
        "() => document.activeElement === document.querySelector('[data-metrics-settings-open]')"
    )
    if modal.get_attribute("hidden") is None or not trigger_focused:
        raise AssertionError("Escape must close the modal and restore focus to its opener")
    collapsed_counts = _visible_metric_key_counts(page)
    if (
        collapsed_counts.get(str(first_common["totalKey"]), 0)
        or collapsed_counts.get(str(first_common["skuKey"]), 0)
    ):
        raise AssertionError(
            "a collapsed common row must hide both TOTAL/SKU projections before reveal, "
            f"row={first_common}, counts={collapsed_counts}"
        )
    anchor_selector = (
        '[data-metric-anchor-toggle][data-metric-anchor-scope="total"]'
        f'[data-metric-anchor-key="{_css_attr(str(second_common["totalKey"]))}"]'
    )
    anchor = page.locator(anchor_selector).first
    if anchor.count() != 1 or anchor.get_attribute("aria-expanded") != "false":
        raise AssertionError(
            "the nearest previous shown common row must expose the collapsed anchor, "
            f"selector={anchor_selector!r}"
        )
    anchor.click()
    page.wait_for_timeout(700)
    revealed_counts = _visible_metric_key_counts(page)
    if (
        revealed_counts.get(str(first_common["totalKey"]), 0) <= 0
        or revealed_counts.get(str(first_common["skuKey"]), 0) <= 0
        or anchor.get_attribute("aria-expanded") != "true"
        or anchor.inner_text().strip() != "▾"
    ):
        raise AssertionError(
            "one logical anchor must reveal both TOTAL/SKU projections with an icon-only control, "
            f"row={first_common}, counts={revealed_counts}"
        )
    page.reload(wait_until="commit")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    if page.locator("[data-metrics-presentation]").get_attribute("hidden") is None:
        raise AssertionError("modal must remain closed after reload")
    page.locator("[data-metrics-settings-open]").click()
    page.wait_for_selector("[data-metrics-presentation]:not([hidden])", timeout=5000)
    reloaded = page.evaluate(
        """(logicalId) => {
          const row = document.querySelector('[data-metric-config-row="' + CSS.escape(logicalId) + '"]');
          return {
            status: row ? row.getAttribute('data-metric-display-status') || '' : '',
            order: Array.from(document.querySelectorAll('[data-metric-config-row]:not(.is-header)')).map((node) => node.getAttribute('data-logical-metric-id') || ''),
            checkboxCount: document.querySelectorAll('[data-metric-selection-checkbox]').length,
            selectionButton: (document.querySelector('[data-metric-selection-toggle]') || {}).textContent?.trim() || ''
          };
        }""",
        first_id,
    )
    if (
        reloaded["status"] != "collapsed"
        or reloaded["order"] != after_order
        or reloaded["checkboxCount"] != 0
        or reloaded["selectionButton"] != "Выбрать"
    ):
        raise AssertionError(f"unified order/status must survive reload while selection stays transient, got {reloaded}")
    reloaded_revealed_counts = _visible_metric_key_counts(page)
    if (
        reloaded_revealed_counts.get(str(first_common["totalKey"]), 0) <= 0
        or reloaded_revealed_counts.get(str(first_common["skuKey"]), 0) <= 0
    ):
        raise AssertionError(
            "the shared collapsed anchor must remain expanded after reload, "
            f"row={first_common}, counts={reloaded_revealed_counts}"
        )

    page.set_viewport_size({"width": 560, "height": 720})
    narrow = page.evaluate(
        """() => {
          const dialog = document.querySelector('[data-metrics-presentation] [role="dialog"]');
          const body = document.querySelector('[data-metrics-presentation-body]');
          const rect = dialog ? dialog.getBoundingClientRect() : {left: -1, top: -1, right: 99999, bottom: 99999};
          return {
            inside: rect.left >= 0 && rect.top >= 0 && rect.right <= innerWidth + 1 && rect.bottom <= innerHeight + 1,
            bodyScrollable: !!body && body.scrollHeight > body.clientHeight
          };
        }"""
    )
    if not narrow["inside"] or not narrow["bodyScrollable"]:
        raise AssertionError(f"metric settings modal must fit a narrow viewport with internal scroll, got {narrow}")
    page.set_viewport_size({"width": 1280, "height": 720})
    def accept_reset(dialog: object) -> None:
        if dialog.type != "confirm" or "после сохранения" not in dialog.message:
            raise AssertionError(f"metric reset must require its explicit save confirmation, got {dialog.message!r}")
        dialog.accept()
    page.once("dialog", accept_reset)
    page.locator("[data-metrics-settings-reset]").click()
    page.wait_for_timeout(700)
    reset = page.evaluate(
        """(logicalId) => {
          const row = document.querySelector('[data-metric-config-row="' + CSS.escape(logicalId) + '"]');
          return {
            status: row ? row.getAttribute('data-metric-display-status') || '' : '',
            order: Array.from(document.querySelectorAll('[data-metric-config-row]:not(.is-header)')).map((node) => node.getAttribute('data-logical-metric-id') || '')
          };
        }""",
        first_id,
    )
    if reset["status"] != "shown" or reset["order"] != before_order:
        raise AssertionError(f"reset must restore catalog defaults, got {reset}")
    page.locator("[data-metrics-settings-save]").click()
    page.wait_for_timeout(700)
    return {
        "logical_metric_count": len(rows),
        "common_count": len(common_rows),
        "total_only_count": len(total_only_rows),
        "sku_only_count": len(sku_only_rows),
        "server_persistence_v5": True,
        "shared_status": True,
        "shared_order": True,
        "shared_collapsed_anchor": True,
        "pairing_fail_safe": True,
        "selection_transient": True,
        "scroll_preserved": True,
        "keyboard_and_focus": True,
        "narrow_viewport": True,
    }


def _css_attr(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def _dispatch_html5_drag_after(page: object, *, source_selector: str, target_selector: str) -> None:
    page.evaluate(
        """({sourceSelector, targetSelector}) => {
          const source = document.querySelector(sourceSelector);
          const target = document.querySelector(targetSelector);
          if (!source || !target) {
            throw new Error('missing DnD source or target');
          }
          const rect = target.getBoundingClientRect();
          const data = new DataTransfer();
          const eventInit = {
            bubbles: true,
            cancelable: true,
            dataTransfer: data,
            clientX: rect.left + Math.min(Math.max(8, rect.width / 2), Math.max(8, rect.width - 4)),
            clientY: rect.top + Math.max(4, rect.height * 0.75)
          };
          source.dispatchEvent(new DragEvent('dragstart', eventInit));
          target.dispatchEvent(new DragEvent('dragover', eventInit));
          target.dispatchEvent(new DragEvent('drop', eventInit));
          source.dispatchEvent(new DragEvent('dragend', eventInit));
        }""",
        {"sourceSelector": source_selector, "targetSelector": target_selector},
    )


def _set_metric_display_status(page: object, *, scope_id: str, metric_key: str, status: str) -> None:
    modal = page.locator("[data-metrics-presentation]")
    if modal.get_attribute("hidden") is not None:
        page.locator("[data-metrics-settings-open]").click()
    attribute = "data-total-metric-key" if scope_id == "total" else "data-sku-metric-key"
    selector = f'[data-metric-config-row][{attribute}="{_css_attr(metric_key)}"] [data-metric-display-select]'
    if page.locator(selector).count() == 0:
        page.locator("[data-metric-list-filter]").select_option("all")
    if page.locator(selector).count() != 1:
        raise AssertionError(f"missing unique display selector for {scope_id!r}/{metric_key!r}")
    page.locator(selector).select_option(status)
    page.locator("[data-metrics-settings-save]").click()
    page.wait_for_function("() => document.querySelector('[data-metrics-presentation]').hidden", timeout=5000)


def _appears_after(order: list[str], source: str, target: str) -> bool:
    try:
        return order.index(source) > order.index(target)
    except ValueError:
        return False


def _visible_metric_key_counts(page: object) -> dict[str, int]:
    return page.evaluate(
        """() => Array.from(document.querySelectorAll('[data-table-body] [data-metric-key]'))
          .map((node) => node.getAttribute('data-metric-key') || '')
          .filter(Boolean)
          .reduce((acc, key) => {
            acc[key] = (acc[key] || 0) + 1;
            return acc;
          }, {})"""
    )


def _assert_details_open(locator: object, expected: bool, label: str) -> None:
    actual = locator.evaluate("node => !!node.open")
    if actual is not expected:
        raise AssertionError(f"{label}, expected open={expected}, got {actual}")


def _assert_horizontal_overscroll_guard(evidence: dict[str, object]) -> None:
    if evidence["overscrollBehaviorX"] not in {"contain", "none"}:
        raise AssertionError(f"table scroll must keep horizontal overscroll contained, got {evidence}")
    left, right, middle = (evidence[key] for key in ("leftEdge", "rightEdge", "middle"))
    if (
        left["physicalMaxScrollLeft"] <= 4 or right["physicalMaxScrollLeft"] <= 4
        or abs(left["scrollLeft"]) > 1
        or abs(right["scrollLeft"] - right["physicalMaxScrollLeft"]) > 1
        or not 1 < middle["scrollLeft"] < middle["physicalMaxScrollLeft"] - 1
    ):
        raise AssertionError(f"overscroll probe must reach both actual edges and a real interior, got {evidence}")
    near_right = evidence["nearRight"]
    if (not 1 < near_right["scrollLeft"] < near_right["physicalMaxScrollLeft"] - 1
            or abs(near_right["physicalMaxScrollLeft"] - near_right["scrollLeft"] - 2) > 0.5):
        raise AssertionError(f"overscroll probe must reach a still-scrollable near-right position, got {evidence}")
    if (evidence["verticalPrevented"] or evidence["middleLeftPrevented"]
            or evidence["middleRightPrevented"] or evidence["nearRightPrevented"]):
        raise AssertionError(f"overscroll guard must allow vertical and interior horizontal scrolling, got {evidence}")
    if not evidence["leftPrevented"] or not evidence["rightPrevented"]:
        raise AssertionError(f"table scroll must block browser-back overscroll at both edges, got {evidence}")


def _check_horizontal_overscroll_guard(page: object) -> dict[str, object]:
    probe = """async (suppressGuard) => {
      const node = document.querySelector('[data-table-scroll]');
      if (!node) throw new Error('overscroll probe: table scroll node missing');
      const geometry = () => {
        const scrollLeft = node.scrollLeft;
        const scrollTop = node.scrollTop;
        // Independent oracle: native clamping of a far-right request, not the
        // production guard's +1 probe nor a logical-width/scrollbar tolerance.
        Element.prototype.scrollTo.call(node, {left: node.scrollWidth, behavior: 'instant'});
        const physicalMaxScrollLeft = node.scrollLeft;
        Element.prototype.scrollTo.call(node, {left: scrollLeft, top: scrollTop, behavior: 'instant'});
        return {scrollLeft, scrollWidth: node.scrollWidth, clientWidth: node.clientWidth,
          maxScrollLeft: node.scrollWidth - node.clientWidth, physicalMaxScrollLeft};
      };
      const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
      const move = async (position) => {
        let previous = null;
        let actual = geometry();
        for (let attempt = 0; attempt < 20; attempt += 1) {
          const physicalMax = geometry().physicalMaxScrollLeft;
          node.scrollTo({left: position === 'left' ? 0 : position === 'right' ? node.scrollWidth
            : position === 'nearRight' ? physicalMax - 2 : physicalMax / 2, behavior: 'instant'});
          await frame();
          actual = geometry();
          const reached = actual.clientWidth > 0 && actual.physicalMaxScrollLeft > 4 && (
            position === 'left' ? Math.abs(actual.scrollLeft) <= 1 : position === 'right'
              ? Math.abs(actual.scrollLeft - actual.physicalMaxScrollLeft) <= 1
              : position === 'nearRight'
                ? Math.abs(actual.physicalMaxScrollLeft - actual.scrollLeft - 2) <= 0.5
                : actual.scrollLeft > 1 && actual.scrollLeft < actual.physicalMaxScrollLeft - 1);
          if (reached && previous && Object.keys(actual).every(key => actual[key] === previous[key])) {
            return {...actual, settledFrames: attempt + 1};
          }
          previous = actual;
        }
        throw new Error('overscroll probe did not reach stable ' + position + ': ' + JSON.stringify(actual));
      };
      const wheel = (deltaX, deltaY = 0) => {
        const left = node.scrollLeft, top = node.scrollTop;
        const prevented = !node.dispatchEvent(new WheelEvent('wheel', {deltaX, deltaY, cancelable: true}));
        if (node.scrollLeft !== left || node.scrollTop !== top) {
          throw new Error('overscroll guard changed position during synthetic wheel');
        }
        return prevented;
      };
      // Negative control suppresses only the fixture's wheel listeners; CSS and
      // actual scroll geometry stay intact. Always restore the real listener.
      const suppress = event => event.stopImmediatePropagation();
      if (suppressGuard) node.addEventListener('wheel', suppress, {capture: true});
      try {
        const leftEdge = await move('left');
        const leftPrevented = wheel(-120);
        const rightEdge = await move('right');
        const rightPrevented = wheel(120);
        const verticalPrevented = wheel(0, 120);
        const nearRight = await move('nearRight');
        const nearRightPrevented = wheel(120);
        const middle = await move('middle');
        const middleLeftPrevented = wheel(-120);
        const middleRightPrevented = wheel(120);
        await move('right');
        return {overscrollBehaviorX: getComputedStyle(node).overscrollBehaviorX || '',
          leftEdge, rightEdge, middle, leftPrevented, rightPrevented, verticalPrevented,
          nearRight, nearRightPrevented, middleLeftPrevented, middleRightPrevented,
          maxScrollLeft: rightEdge.maxScrollLeft};
      } finally {
        if (suppressGuard) node.removeEventListener('wheel', suppress, {capture: true});
      }
    }"""
    evidence = page.evaluate(probe, arg=False)
    _assert_horizontal_overscroll_guard(evidence)
    unguarded = page.evaluate(probe, arg=True)
    if unguarded["leftPrevented"] or unguarded["rightPrevented"]:
        raise AssertionError(f"overscroll negative control must disable both edge handlers, got {unguarded}")
    try:
        _assert_horizontal_overscroll_guard(unguarded)
    except AssertionError as exc:
        if not str(exc).startswith("table scroll must block browser-back overscroll at both edges"):
            raise
    else:
        raise AssertionError("overscroll probe accepted a missing wheel guard")
    restored = page.evaluate(probe, arg=False)
    _assert_horizontal_overscroll_guard(restored)
    page.evaluate("""() => {
      const node = document.querySelector('[data-table-scroll]');
      if (Object.hasOwn(node, 'scrollWidth')) throw new Error('logical-width regression requires native scrollWidth');
      const nativeWidth = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollWidth').get;
      Object.defineProperty(node, 'scrollWidth', {configurable: true, get() {return nativeWidth.call(this) + 15;}});
    }""")
    try:
        inflated = page.evaluate(probe, arg=False)
        _assert_horizontal_overscroll_guard(inflated)
        if inflated["rightEdge"]["maxScrollLeft"] - inflated["rightEdge"]["physicalMaxScrollLeft"] < 14:
            raise AssertionError(f"logical-width regression did not create the required gap: {inflated}")
        inflated_unguarded = page.evaluate(probe, arg=True)
        try:
            _assert_horizontal_overscroll_guard(inflated_unguarded)
        except AssertionError as exc:
            if not str(exc).startswith("table scroll must block browser-back overscroll at both edges"):
                raise
        else:
            raise AssertionError("logical-width regression accepted a missing wheel guard")
    finally:
        page.evaluate("() => {delete document.querySelector('[data-table-scroll]').scrollWidth;}")
    _assert_horizontal_overscroll_guard(page.evaluate(probe, arg=False))
    return {**restored, "missing_guard_rejected": True, "logical_plus_15": inflated}


def _check_column_visibility_controls(page: object) -> dict[str, object]:
    def assert_retired_editor() -> None:
        manager = page.locator("[data-column-manager]")
        if not manager.is_hidden() or manager.locator("summary").count():
            raise AssertionError("retired column editor must not create a hidden user entry path")

    def restore_section_preference(visible: bool) -> None:
        key = page.evaluate("() => Object.keys(localStorage).find(key => key.endsWith(':section-column-visibility:v1'))")
        if not key:
            raise AssertionError("native table must retain its browser preference namespace")
        page.evaluate("({key,visible}) => localStorage.setItem(key,JSON.stringify({section_visible:visible}))", {"key":key,"visible":visible})
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
        disclosure = page.locator('[data-metric-anchor-toggle][data-metric-anchor-scope="total"][data-metric-anchor-key="total_own_total_product_capital_rub"]')
        if disclosure.get_attribute("aria-expanded") != "true":
            disclosure.click()
        page.wait_for_selector('tr.metric-child-row td[data-metric-key="total_own_avg_product_cost_rub"]', timeout=5000)

    def measure_metric_rows() -> dict[str, object]:
        return page.evaluate(
            """() => {
              const keys = {
                normal: 'total_orderSum',
                parent: 'total_own_total_product_capital_rub',
                child: 'total_own_avg_product_cost_rub',
                cost: 'total_our_wb_unit_cost_rub'
              };
              const measured = Object.fromEntries(Object.entries(keys).map(([kind, metricKey]) => {
                const metricCell = document.querySelector(
                  'td[data-col-id="metric_label"][data-metric-key="' + metricKey + '"]'
                );
                const row = metricCell ? metricCell.closest('tr') : null;
                const valueCell = row ? row.querySelector('td[data-col-id^="date:"]') : null;
                const rowRect = row ? row.getBoundingClientRect() : {top: 0, bottom: 0, height: 0};
                const metricRect = metricCell ? metricCell.getBoundingClientRect() : {top: 0, bottom: 0};
                const valueRect = valueCell ? valueCell.getBoundingClientRect() : {top: 0, bottom: 0};
                return [kind, {
                  metricKey,
                  rowKind: row ? (row.getAttribute('data-row-kind') || '') : '',
                  rowClass: row ? (row.className || '') : '',
                  height: Math.round(rowRect.height),
                  metricVerticalAlign: metricCell ? getComputedStyle(metricCell).verticalAlign : '',
                  valueVerticalAlign: valueCell ? getComputedStyle(valueCell).verticalAlign : '',
                  metricInsideRow: !!metricCell && metricRect.top >= rowRect.top - 1 && metricRect.bottom <= rowRect.bottom + 1,
                  valueInsideRow: !!valueCell && valueRect.top >= rowRect.top - 1 && valueRect.bottom <= rowRect.bottom + 1,
                  metricOverflow: !!metricCell && metricCell.scrollHeight > metricCell.clientHeight + 1,
                  valueOverflow: !!valueCell && valueCell.scrollHeight > valueCell.clientHeight + 1,
                  disclosureCount: row ? row.querySelectorAll('[data-metric-anchor-toggle]').length : 0,
                  hierarchyGuideCount: row ? row.querySelectorAll('[data-metric-child-guide]').length : 0
                }];
              }));
              const allMetricRows = Array.from(document.querySelectorAll(
                '[data-table-body] tr.metric-data-row'
              ));
              const allHeights = allMetricRows.map((row) => Math.round(row.getBoundingClientRect().height));
              measured.allMetricRows = {
                count: allMetricRows.length,
                heights: Array.from(new Set(allHeights)).sort((left, right) => left - right),
                minHeight: allHeights.length ? Math.min(...allHeights) : 0,
                maxHeight: allHeights.length ? Math.max(...allHeights) : 0
              };
              return measured;
            }"""
        )

    def assert_uniform_metric_rows(rows: dict[str, object], label: str) -> None:
        reference = int((rows.get("child") or {}).get("height") or 0)
        if reference != 33:
            raise AssertionError(f"{label}: expanded child row must retain the 33px reference height, got {rows}")
        all_metric_rows = rows.get("allMetricRows") or {}
        if (
            int(all_metric_rows.get("count") or 0) < 1
            or abs(int(all_metric_rows.get("maxHeight") or 0) - reference) > 1
            or abs(int(all_metric_rows.get("minHeight") or 0) - reference) > 1
        ):
            raise AssertionError(f"{label}: every rendered metric row must share the child reference, got {rows}")
        for kind in ("normal", "parent", "child", "cost"):
            row = rows.get(kind) or {}
            if (
                abs(int(row.get("height") or 0) - reference) > 1
                or row.get("rowKind") != "total"
                or "metric-data-row" not in str(row.get("rowClass") or "")
                or row.get("metricVerticalAlign") != "middle"
                or row.get("valueVerticalAlign") != "middle"
                or not row.get("metricInsideRow")
                or not row.get("valueInsideRow")
                or row.get("metricOverflow")
                or row.get("valueOverflow")
            ):
                raise AssertionError(
                    f"{label}: {kind} metric row must match the expanded child reference without clipping, got {rows}"
                )
        if int((rows.get("parent") or {}).get("disclosureCount") or 0) != 1:
            raise AssertionError(f"{label}: capital parent must keep one disclosure control, got {rows}")
        if int((rows.get("child") or {}).get("hierarchyGuideCount") or 0) != 1:
            raise AssertionError(f"{label}: expanded capital child must keep its hierarchy guide, got {rows}")

    _set_metric_display_status(
        page,
        scope_id="total",
        metric_key="total_own_total_product_capital_rub",
        status="shown",
    )
    _set_metric_display_status(
        page,
        scope_id="total",
        metric_key="total_own_avg_product_cost_rub",
        status="collapsed",
    )
    page.wait_for_timeout(700)
    capital_disclosure = page.locator(
        '[data-metric-anchor-toggle][data-metric-anchor-scope="total"]'
        '[data-metric-anchor-key="total_own_total_product_capital_rub"]'
    )
    if capital_disclosure.count() != 1:
        raise AssertionError("Общий товарный капитал must expose one disclosure for its collapsed child")
    if capital_disclosure.get_attribute("aria-expanded") == "true":
        capital_disclosure.click()
        page.wait_for_function(
            """() => document.querySelector(
              '[data-metric-anchor-toggle][data-metric-anchor-scope="total"]'
              + '[data-metric-anchor-key="total_own_total_product_capital_rub"]'
            ).getAttribute('aria-expanded') === 'false'""",
            timeout=5000,
        )
    collapsed_aria = capital_disclosure.get_attribute("aria-label") or ""
    capital_disclosure.focus()
    disclosure_focused = page.evaluate(
        """() => document.activeElement === document.querySelector(
          '[data-metric-anchor-toggle][data-metric-anchor-scope="total"]'
          + '[data-metric-anchor-key="total_own_total_product_capital_rub"]'
        )"""
    )
    capital_disclosure.click()
    page.wait_for_selector(
        'tr.metric-child-row td[data-col-id="metric_label"]'
        '[data-metric-key="total_own_avg_product_cost_rub"]',
        timeout=5000,
    )
    disclosure_state = {
        "collapsed_aria": collapsed_aria,
        "focused": disclosure_focused,
        "expanded": capital_disclosure.get_attribute("aria-expanded"),
        "glyph": capital_disclosure.inner_text().strip(),
    }
    if (
        not disclosure_state["collapsed_aria"].startswith("Показать свернутые метрики:")
        or not disclosure_state["focused"]
        or disclosure_state["expanded"] != "true"
        or disclosure_state["glyph"] != "▾"
    ):
        raise AssertionError(f"capital disclosure must remain focusable, labelled and functional, got {disclosure_state}")

    default_rows = measure_metric_rows()
    assert_uniform_metric_rows(default_rows, "Раздел on")
    default_disclosure_count = page.locator("[data-metric-anchor-toggle]").count()
    assert_retired_editor()
    menu_state = page.evaluate(
        """() => {
          const manager = document.querySelector('[data-column-manager]');
          const controls = Array.from(document.querySelectorAll('[data-column-visibility-id]')).map((node) => ({
            id: node.getAttribute('data-column-visibility-id') || '',
            label: ((node.closest('label') || {}).textContent || '').trim(),
            checked: !!node.checked,
            disabled: !!node.disabled,
            aria: node.getAttribute('aria-label') || ''
          }));
          return {
            managerCount: document.querySelectorAll('[data-column-manager]').length,
            insideFiltersRail: !!(manager && manager.closest('[data-filters-rail]')),
            open: !!(manager && manager.open),
            summary: ((manager && manager.querySelector('summary') || {}).textContent || '').trim(),
            controls,
            resetCount: document.querySelectorAll('[data-columns-reset]').length,
            technicalToggleCount: document.querySelectorAll('[data-column-visibility-id="scope_label"], [data-column-visibility-id="scope_kind"], [data-column-visibility-id="metric_key"], [data-column-visibility-id="row_last_updated_at"], [data-column-visibility-id^="date:"]').length,
            headerIds: Array.from(document.querySelectorAll('[data-table-head] [data-col-id]')).map((node) => node.getAttribute('data-col-id') || '').filter(Boolean),
            sectionBadgeCount: document.querySelectorAll('[data-table-body] [data-col-id="section"] .cell-badge').length
          };
        }"""
    )
    expected_controls = [
        {"id": "metric_label", "label": "Метрика", "checked": True, "disabled": True},
        {"id": "section", "label": "Раздел", "checked": True, "disabled": False},
        {"id": "dates", "label": "Даты", "checked": True, "disabled": True},
    ]
    normalized_controls = [
        {key: item[key] for key in ("id", "label", "checked", "disabled")}
        for item in menu_state["controls"]
    ]
    if (
        menu_state["managerCount"] != 1
        or not menu_state["insideFiltersRail"]
        or menu_state["open"]
        or menu_state["summary"] != ""
        or normalized_controls != expected_controls
        or any(not item["aria"] for item in menu_state["controls"])
        or menu_state["resetCount"] != 0
        or menu_state["technicalToggleCount"] != 0
        or menu_state["headerIds"][:2] != ["metric_label", "section"]
        or not menu_state["sectionBadgeCount"]
    ):
        raise AssertionError(f"bounded column menu must expose exactly Metric/Section/Dates with required states, got {menu_state}")

    page.keyboard.press("Escape")
    if page.locator("[data-column-manager]").evaluate("node => !!node.open"):
        raise AssertionError("column menu must close on Escape")
    assert_retired_editor()
    restore_section_preference(False)
    page.wait_for_function(
        """() => document.querySelectorAll('[data-table-head] [data-col-id="section"]').length === 0
          && document.querySelector('[data-table-shell]').getAttribute('data-section-column-visible') === 'false'""",
        timeout=5000,
    )
    hidden_state = page.evaluate(
        """() => {
          const headers = Array.from(document.querySelectorAll('[data-table-head] [data-col-id]'));
          const metric = headers.find((node) => node.getAttribute('data-col-id') === 'metric_label') || null;
          const firstDate = headers.find((node) => (node.getAttribute('data-col-id') || '').startsWith('date:')) || null;
          const metricRect = metric ? metric.getBoundingClientRect() : {right: 0};
          const dateRect = firstDate ? firstDate.getBoundingClientRect() : {left: 0};
          const disclosure = document.querySelector('[data-metric-anchor-toggle]');
          const storageKey = Object.keys(window.localStorage).find((key) => key.endsWith(':section-column-visibility:v1')) || '';
          return {
            headerIds: headers.map((node) => node.getAttribute('data-col-id') || '').filter(Boolean),
            sectionHeaderCount: document.querySelectorAll('[data-table-head] [data-col-id="section"]').length,
            sectionCellCount: document.querySelectorAll('[data-table-body] [data-col-id="section"]').length,
            sectionBadgeCount: document.querySelectorAll('[data-table-body] .cell-badge').length,
            compactClass: document.querySelector('[data-table-shell]').classList.contains('is-section-hidden'),
            dateGap: Math.round(dateRect.left - metricRect.right),
            disclosureCount: document.querySelectorAll('[data-metric-anchor-toggle]').length,
            disclosureHeight: disclosure ? Math.round(disclosure.getBoundingClientRect().height) : 0,
            disclosureAria: disclosure ? (disclosure.getAttribute('aria-label') || '') : '',
            storageKey,
            storageValue: storageKey ? JSON.parse(window.localStorage.getItem(storageKey) || '{}') : {}
          };
        }"""
    )
    hidden_rows = measure_metric_rows()
    assert_uniform_metric_rows(hidden_rows, "Раздел off")
    if (
        hidden_state["headerIds"][0] != "metric_label"
        or not all(str(column_id).startswith("date:") for column_id in hidden_state["headerIds"][1:])
        or hidden_state["sectionHeaderCount"] != 0
        or hidden_state["sectionCellCount"] != 0
        or hidden_state["sectionBadgeCount"] != 0
        or not hidden_state["compactClass"]
        or abs(int(hidden_state["dateGap"])) > 2
        or hidden_state["disclosureCount"] != default_disclosure_count
        or (default_disclosure_count > 0 and hidden_state["disclosureHeight"] < 18)
        or (default_disclosure_count > 0 and not hidden_state["disclosureAria"])
        or not str(hidden_state["storageKey"]).endswith(":section-column-visibility:v1")
        or hidden_state["storageValue"] != {"section_visible": False}
    ):
        raise AssertionError(
            f"hiding Section must remove only its DOM width and persist browser-locally, got default={default_rows}, hidden={hidden_rows}, state={hidden_state}"
        )

    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    reloaded_capital_disclosure = page.locator(
        '[data-metric-anchor-toggle][data-metric-anchor-scope="total"]'
        '[data-metric-anchor-key="total_own_total_product_capital_rub"]'
    )
    if reloaded_capital_disclosure.count() != 1:
        _set_metric_display_status(
            page,
            scope_id="total",
            metric_key="total_own_total_product_capital_rub",
            status="shown",
        )
        _set_metric_display_status(
            page,
            scope_id="total",
            metric_key="total_own_avg_product_cost_rub",
            status="collapsed",
        )
        page.wait_for_timeout(300)
    if reloaded_capital_disclosure.count() != 1:
        raise AssertionError("capital disclosure must remain available after Section visibility reload")
    if reloaded_capital_disclosure.get_attribute("aria-expanded") != "true":
        reloaded_capital_disclosure.click()
    page.wait_for_selector(
        'tr.metric-child-row td[data-col-id="metric_label"]'
        '[data-metric-key="total_own_avg_product_cost_rub"]',
        timeout=5000,
    )
    if page.locator('[data-table-head] [data-col-id="section"]').count() != 0:
        raise AssertionError("hidden Section must remain hidden after reload")
    assert_retired_editor()
    section_control = page.locator('[data-column-visibility-id="section"]')
    if section_control.is_checked():
        raise AssertionError("column menu must restore the persisted unchecked Section state")
    restore_section_preference(True)
    page.wait_for_function(
        """() => document.querySelectorAll('[data-table-head] [data-col-id="section"]').length === 1
          && document.querySelector('[data-table-shell]').getAttribute('data-section-column-visible') === 'true'""",
        timeout=5000,
    )
    restored_rows = measure_metric_rows()
    assert_uniform_metric_rows(restored_rows, "Раздел restored")
    restored_state = page.evaluate(
        """() => {
          const storageKey = Object.keys(window.localStorage).find((key) => key.endsWith(':section-column-visibility:v1')) || '';
          return {
            headerIds: Array.from(document.querySelectorAll('[data-table-head] [data-col-id]')).map((node) => node.getAttribute('data-col-id') || '').filter(Boolean),
            sectionCellCount: document.querySelectorAll('[data-table-body] [data-col-id="section"]').length,
            sectionBadgeCount: document.querySelectorAll('[data-table-body] [data-col-id="section"] .cell-badge').length,
            compactClass: document.querySelector('[data-table-shell]').classList.contains('is-section-hidden'),
            storageValue: storageKey ? JSON.parse(window.localStorage.getItem(storageKey) || '{}') : {}
          };
        }"""
    )
    if (
        restored_state["headerIds"][:2] != ["metric_label", "section"]
        or restored_state["sectionCellCount"] < 1
        or restored_state["sectionBadgeCount"] < 1
        or restored_state["compactClass"]
        or restored_state["storageValue"] != {"section_visible": True}
    ):
        raise AssertionError(f"restoring Section must return the column and badges without a height jump, got {restored_state}, rows={restored_rows}")
    return {
        "menu": menu_state,
        "disclosure": disclosure_state,
        "default_rows": default_rows,
        "hidden": hidden_state,
        "hidden_rows": hidden_rows,
        "restored": restored_state,
        "restored_rows": restored_rows,
    }


def _check_table_snapshot_cache(page: object) -> dict[str, object]:
    marker = "OLD-CACHE-TABLE-SNAPSHOT"
    page_url = page.url.split("?", 1)[0]
    explicit_period_url = f"{page_url}?history_mode=explicit&date_from=2026-04-15&date_to=2026-04-21"
    cache_page = page.context.new_page()
    try:
        cache_page.goto(explicit_period_url, wait_until="commit")
        cache_page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
        cache_page.wait_for_function(
            """() => {
              const label = (document.querySelector('[data-history-label]') || {}).textContent || '';
              return label.trim() === '15.04.2026 - 21.04.2026' &&
                !window.localStorage.getItem('wb_core_web_vitrina_table_snapshot_v1') &&
                document.querySelectorAll('[data-table-body] tr').length > 0;
            }""",
            timeout=20000,
        )
        initial_state = cache_page.evaluate(
            """() => ({
              query: window.location.search,
              cache_present: !!window.localStorage.getItem('wb_core_web_vitrina_table_snapshot_v1'),
              label: (document.querySelector('[data-history-label]') || {}).textContent || ''
            })"""
        )
        if "history_mode=explicit" not in initial_state["query"]:
            raise AssertionError(f"explicit period URL must carry history_mode marker, got {initial_state}")
        if initial_state["cache_present"]:
            raise AssertionError(f"explicit period must not persist table snapshot cache, got {initial_state}")

        seeded_state = cache_page.evaluate(
            """(marker) => {
              const key = 'wb_core_web_vitrina_table_snapshot_v1';
              window.localStorage.setItem(key, JSON.stringify({
                version: 1,
                request_key: '/v1/sheet-vitrina-v1/web-vitrina?surface=page_composition&history_mode=explicit&date_from=2026-04-15&date_to=2026-04-21',
                saved_at: '2026-04-24T12:00:00Z',
                snapshot_id: 'obsolete-cache-smoke',
                as_of_date: '2026-04-24',
                payload: {
                  composition_name: 'web_vitrina_page_composition',
                  meta: {current_state: 'ready'},
                  table_surface: {
                    table_data_state: 'included',
                    columns: [],
                    groupings: [],
                    rows: [{values: {metric_label: {display_text: marker, value: marker}}, search_text: marker}]
                  }
                }
              }));
              return {
                cache_present: !!window.localStorage.getItem(key)
              };
            }""",
            arg=marker,
        )
        if not seeded_state["cache_present"]:
            raise AssertionError(f"smoke failed to seed fake table snapshot cache, got {seeded_state}")

        cache_page.reload(wait_until="domcontentloaded")
        cache_page.wait_for_function(
            """(marker) => {
              const bodyText = document.body ? (document.body.innerText || '') : '';
              return !bodyText.includes(marker) &&
                !window.localStorage.getItem('wb_core_web_vitrina_table_snapshot_v1') &&
                document.querySelectorAll('[data-table-body] tr').length > 0 &&
                document.querySelectorAll('[data-table-freshness-indicator]').length === 0 &&
                document.querySelectorAll('[data-table-load-status]').length === 1;
            }""",
            arg=marker,
            timeout=20000,
        )
        reload_state = cache_page.evaluate(
            """(marker) => {
              return {
                freshnessBadgeCount: document.querySelectorAll('[data-table-freshness-indicator]').length,
                loadStatusCount: document.querySelectorAll('[data-table-load-status]').length,
                marker_visible: (document.body.innerText || '').includes(marker),
                cache_present: !!window.localStorage.getItem('wb_core_web_vitrina_table_snapshot_v1'),
                row_count: document.querySelectorAll('[data-table-body] tr').length
              };
            }""",
            arg=marker,
        )
        if reload_state["freshnessBadgeCount"] != 0 or reload_state["loadStatusCount"] != 1:
            raise AssertionError(f"freshness badge must be absent while load-status lamp remains, got {reload_state}")
        cache_page.goto(page_url, wait_until="commit")
        cache_page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
        cache_page.wait_for_function(
            """() => {
              return !window.localStorage.getItem('wb_core_web_vitrina_table_snapshot_v1') &&
                !window.location.search &&
                document.querySelectorAll('[data-table-body] tr').length > 0 &&
                document.querySelectorAll('[data-table-freshness-indicator]').length === 0 &&
                document.querySelectorAll('[data-table-load-status]').length === 1;
            }""",
            timeout=20000,
        )
        no_query_state = cache_page.evaluate(
            """() => {
              return {
                query: window.location.search,
                cache_present: !!window.localStorage.getItem('wb_core_web_vitrina_table_snapshot_v1'),
                freshnessBadgeCount: document.querySelectorAll('[data-table-freshness-indicator]').length,
                loadStatusCount: document.querySelectorAll('[data-table-load-status]').length,
                label: (document.querySelector('[data-history-label]') || {}).textContent || ''
              };
            }"""
        )
        if no_query_state["freshnessBadgeCount"] != 0 or no_query_state["loadStatusCount"] != 1:
            raise AssertionError(f"freshness badge must be absent while load-status lamp remains, got {no_query_state}")
        return {
            "cache_disabled_for_explicit_period": not initial_state["cache_present"],
            "seeded_cache_purged_on_reload": not reload_state["cache_present"],
            "stale_marker_visible": reload_state["marker_visible"],
            "freshness_badge_count": reload_state["freshnessBadgeCount"],
            "load_status_count": reload_state["loadStatusCount"],
            "no_query_cache_present": no_query_state["cache_present"],
            "no_query_label": no_query_state["label"],
        }
    finally:
        cache_page.close()


def _check_updated_timestamp(page: object) -> dict[str, object]:
    """Both routes share one update token; incident badges are retired (#983)."""
    payload = page.evaluate(
        """() => {
          const wrapper = document.querySelector('[data-table-snapshot-summary]');
          const summary = document.querySelector('[data-table-summary-line]');
          const updated = document.querySelector('[data-table-summary-updated]');
          const wrapperStyle = wrapper ? getComputedStyle(wrapper) : null;
          const summaryStyle = summary ? getComputedStyle(summary) : null;
          return {
            visible: !!wrapper && !wrapper.hidden && !!summary && !summary.hidden &&
              summary.getBoundingClientRect().width > 0 && !!updated && !updated.hidden,
            grouped: !!wrapper && !!summary && !!updated &&
              wrapper.children.length === 1 && wrapper.contains(summary) && summary.contains(updated),
            transparentWrapper: !!wrapperStyle && parseFloat(wrapperStyle.borderTopWidth) === 0 &&
              wrapperStyle.backgroundColor === 'rgba(0, 0, 0, 0)',
            singlePill: !!summaryStyle && parseFloat(summaryStyle.borderTopWidth) >= 1 &&
              parseFloat(summaryStyle.borderTopLeftRadius) >= 10 && parseInt(summaryStyle.fontWeight, 10) <= 500,
            updatedCount: document.querySelectorAll('[data-table-summary-updated]').length,
            legacyBadgeCount: document.querySelectorAll('[data-vitrina-incident-quality-badge], [data-vitrina-incident-policy-badge]').length,
            text: updated ? updated.textContent.trim() : ''
          };
        }"""
    )
    if (
        not payload["visible"]
        or not payload["grouped"]
        or not payload["transparentWrapper"]
        or not payload["singlePill"]
        or payload["updatedCount"] != 1
        or payload["legacyBadgeCount"] != 0
        or not payload["text"].startswith("обн:")
    ):
        raise AssertionError(f"shared header must show one updated timestamp without legacy badges, got {payload}")
    return payload


def _check_table_header_layout(page: object) -> dict[str, object]:
    _check_updated_timestamp(page)
    payload = page.evaluate(
        """() => {
          const header = document.querySelector('[data-table-header]');
          const pageMeta = header ? header.querySelector('[data-page-meta]') : null;
          const tableMeta = header ? header.querySelector('[data-table-meta]') : null;
          const snapshotSummary = header ? header.querySelector('[data-table-snapshot-summary]') : null;
          const summary = header ? header.querySelector('[data-table-summary-line]') : null;
          const updated = summary ? summary.querySelector('[data-table-summary-updated]') : null;
          const loadStatus = document.querySelector('[data-table-load-status]');
          const loadWarning = header ? header.querySelector('[data-load-warning]') : null;
          const objectLabel = header ? header.querySelector('[data-table-object-label]') : null;
          const progress = header ? header.querySelector('[data-global-progress]') : null;
          const loadButton = header ? header.querySelector('[data-load-refresh-button]') : null;
          const headerControls = header ? header.querySelector('[data-table-header-controls]') : null;
          const leftZone = header ? header.querySelector('.table-heading-left') : null;
          const rightZone = header ? header.querySelector('[data-table-heading-right]') : null;
          const source = header ? header.querySelector('.table-source-kicker') : null;
          const text = header ? (header.innerText || '') : '';
          const metaText = pageMeta ? ((pageMeta.textContent || '').trim()) : '';
          const buttonRect = loadButton ? loadButton.getBoundingClientRect() : {left: 0, right: 0, top: 0, bottom: 0};
          const statusRect = loadStatus ? loadStatus.getBoundingClientRect() : {left: 0, right: 0, top: 0, bottom: 0};
          const headerRect = header ? header.getBoundingClientRect() : {left: 0, right: 0, width: 0};
          const rightRect = rightZone ? rightZone.getBoundingClientRect() : {left: 0, right: 0, width: 0};
          const snapshotRect = snapshotSummary ? snapshotSummary.getBoundingClientRect() : {left: 0, right: 0, width: 0};
          const snapshotStyles = snapshotSummary ? getComputedStyle(snapshotSummary) : null;
          const historyButton = header ? header.querySelector('[data-history-toggle]') : null;
          const historyLabel = header ? header.querySelector('[data-history-label]') : null;
          const historyIcon = header ? header.querySelector('.history-control-icon') : null;
          const sectionSelect = document.querySelector('[data-filters-rail] [data-filter-control="section"]');
          const groupSelect = document.querySelector('[data-filters-rail] [data-filter-control="group"]');
          const measureText = (node, value) => {
            if (!node) {
              return 0;
            }
            const probe = document.createElement('span');
            const styles = getComputedStyle(node);
            probe.style.position = 'fixed';
            probe.style.left = '-9999px';
            probe.style.top = '-9999px';
            probe.style.whiteSpace = 'nowrap';
            probe.style.font = styles.font;
            probe.textContent = value;
            document.body.appendChild(probe);
            const width = probe.getBoundingClientRect().width;
            probe.remove();
            return Math.ceil(width);
          };
          const selectState = (node) => {
            if (!node) {
              return {exists: false};
            }
            const rect = node.getBoundingClientRect();
            const styles = getComputedStyle(node);
            const selectedText = node.options && node.selectedIndex >= 0 ? (node.options[node.selectedIndex].text || '') : '';
            return {
              exists: true,
              visible: rect.width > 2 && rect.height > 2 && styles.visibility !== 'hidden' && styles.display !== 'none',
              text: selectedText,
              width: Math.round(rect.width),
              textWidth: measureText(node, selectedText),
              paddingLeft: Math.round(parseFloat(styles.paddingLeft || '0')),
              paddingRight: Math.round(parseFloat(styles.paddingRight || '0')),
            };
          };
          const historyRect = historyButton ? historyButton.getBoundingClientRect() : {width: 0, right: 0};
          const historyLabelRect = historyLabel ? historyLabel.getBoundingClientRect() : {width: 0, right: 0};
          const historyIconRect = historyIcon ? historyIcon.getBoundingClientRect() : {left: 0, right: 0};
          const forbidden = ['sheet_vitrina_v1', 'Основная web-витрина', 'В выбранном периоде', 'grid library', 'rows:', 'columns:', 'Вчера:', 'Сегодня:', 'TZ:', 'Статус последней загрузки', 'Последняя загрузка', 'Обновлено:', 'Свежесть', 'свеж:', 'today_current', 'yesterday_closed', 'load window'];
          const visibleFilterLabels = Array.from(header ? header.querySelectorAll('.filter-label') : [])
            .filter((node) => {
              const rect = node.getBoundingClientRect();
              const styles = getComputedStyle(node);
              return rect.width > 2 && rect.height > 2 && styles.visibility !== 'hidden' && styles.display !== 'none';
            })
            .map((node) => (node.textContent || '').trim())
            .filter(Boolean);
          return {
            top_panel_count: document.querySelectorAll('[data-top-panel]').length,
            table_header_count: document.querySelectorAll('[data-table-header]').length,
            page_meta_outside_header_count: Array.from(document.querySelectorAll('[data-page-meta]'))
              .filter(node => !node.closest('[data-table-header]')).length,
            table_meta_outside_header_count: Array.from(document.querySelectorAll('[data-table-meta]'))
              .filter(node => !node.closest('[data-table-header]')).length,
            progress_inside_header: !!progress,
            load_button_inside_header: !!loadButton,
            controls_inside_header: !!headerControls,
            left_zone_exists: !!leftZone,
            right_zone_exists: !!rightZone,
            right_zone_anchored: !!rightZone && Math.abs(headerRect.right - rightRect.right) <= 16,
            right_zone_near_button: !!rightZone && !!loadButton && Math.abs(rightRect.right - buttonRect.right) <= 4,
            snapshot_summary_exists: !!snapshotSummary,
            snapshot_summary_visible: !!snapshotSummary && snapshotRect.width > 2,
            snapshot_updated_grouped: !!snapshotSummary && !!summary && !!updated && snapshotSummary.contains(summary) && summary.contains(updated),
            snapshot_group_visual: !!snapshotStyles && ['flex', 'inline-flex'].includes(snapshotStyles.display) && parseFloat(snapshotStyles.borderTopWidth || '0') === 0 && snapshotStyles.backgroundColor === 'rgba(0, 0, 0, 0)',
            snapshot_badge_count: header ? header.querySelectorAll('[data-vitrina-incident-quality-badge]').length : 0,
            updated_token_count: header ? header.querySelectorAll('[data-table-summary-updated]').length : 0,
            summary_separator_count: snapshotSummary ? snapshotSummary.querySelectorAll('.table-summary-separator').length : 0,
            visible_freshness_count: header ? Array.from(header.querySelectorAll('*')).filter(node => {
              const rect = node.getBoundingClientRect();
              const styles = getComputedStyle(node);
              return rect.width > 2 && rect.height > 2 && styles.display !== 'none' && styles.visibility !== 'hidden' && /(?:Свежесть|свеж:)/i.test(node.textContent || '');
            }).length : 0,
            old_toolbar_count: document.querySelectorAll('[data-table-toolbar]').length,
            search_count: document.querySelectorAll('[data-filter-control="search"]').length,
            columns_visible_count: Array.from(document.querySelectorAll('[data-column-manager]')).filter((node) => node.offsetParent !== null).length,
            reset_visible_count: Array.from(document.querySelectorAll('[data-reset-filters]')).filter((node) => node.offsetParent !== null).length,
            source_text: source ? ((source.textContent || '').trim()) : '',
            page_meta: metaText,
            table_meta: tableMeta ? ((tableMeta.textContent || '').trim()) : '',
            summary_text: summary ? ((summary.textContent || '').trim()) : '',
            object_label_text: objectLabel ? ((objectLabel.textContent || '').trim()) : '',
            object_label_hidden: objectLabel ? !!objectLabel.hidden : null,
            title_table_count: Array.from(document.querySelectorAll('h1,h2,h3')).filter((node) => (node.textContent || '').trim() === 'Таблица').length,
            heading_line_order_ok: !!(objectLabel && summary &&
              ((objectLabel.compareDocumentPosition(summary) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0)),
            seller_badge_count: header ? header.querySelectorAll('[data-seller-top-session]').length : 0,
            visible_filter_labels: visibleFilterLabels,
            load_status_text: loadStatus ? (loadStatus.getAttribute('data-load-status-text') || '') : '',
            load_status_title: loadStatus ? (loadStatus.getAttribute('title') || '') : '',
            load_status_visible_text: loadStatus ? ((loadStatus.textContent || '').trim()) : '',
            load_status_dot_count: loadStatus ? loadStatus.querySelectorAll('.table-load-status-dot').length : 0,
            load_status_width: loadStatus ? Math.round(statusRect.width) : 0,
            load_status_hidden: loadStatus ? !!loadStatus.hidden : null,
            diagnostic_status_outside_header: !!loadStatus && !!loadStatus.closest('[data-activity-block]') && !header.contains(loadStatus),
            load_warning_role: loadWarning ? loadWarning.getAttribute('role') : '',
            load_warning_text: loadWarning ? loadWarning.textContent.trim() : '',
            load_warning_hidden: !loadWarning || loadWarning.hidden,
            load_button_text: loadButton ? ((loadButton.textContent || '').trim()) : '',
            load_button_right_aligned: !!loadButton && buttonRect.left > headerRect.left + headerRect.width / 2,
            load_status_inline_left_of_button: !!loadStatus && !loadStatus.hidden && statusRect.right <= buttonRect.left + 2 && Math.abs(((statusRect.top + statusRect.bottom) / 2) - ((buttonRect.top + buttonRect.bottom) / 2)) <= 8,
            freshness_badge_count: header ? header.querySelectorAll('[data-table-freshness-indicator]').length : 0,
            asia_yekaterinburg_in_summary: ((summary ? summary.textContent : '').match(/Asia\\/Yekaterinburg/g) || []).length,
            seconds_in_summary: /\\d{1,2}:\\d{2}:\\d{2}/.test(summary ? (summary.textContent || '') : ''),
            history_control: {
              text: historyLabel ? ((historyLabel.textContent || '').trim()) : '',
              width: Math.round(historyRect.width),
              labelWidth: Math.round(historyLabelRect.width),
              labelScrollWidth: historyLabel ? Math.round(historyLabel.scrollWidth) : 0,
              iconGap: historyIcon ? Math.round(historyIconRect.left - historyLabelRect.right) : 0,
              iconRightInset: historyIcon ? Math.round(historyRect.right - historyIconRect.right) : 0,
            },
            section_control: selectState(sectionSelect),
            group_control: selectState(groupSelect),
            header_text: text,
            forbidden_hits: forbidden.filter((item) => text.includes(item) || metaText.includes(item) || (tableMeta && tableMeta.textContent || '').includes(item))
          };
        }"""
    )
    if payload["top_panel_count"] != 0 or payload["table_header_count"] != 1:
        raise AssertionError(f"source strip must be removed and table header must be unique, got {payload}")
    if payload["page_meta_outside_header_count"] or payload["table_meta_outside_header_count"]:
        raise AssertionError(f"table header meta must not be duplicated outside the header, got {payload}")
    if (
        not payload["progress_inside_header"]
        or not payload["load_button_inside_header"]
        or not payload["controls_inside_header"]
        or not payload["left_zone_exists"]
        or not payload["right_zone_exists"]
        or not payload["right_zone_anchored"]
        or not payload["right_zone_near_button"]
        or not payload["snapshot_summary_exists"]
        or not payload["snapshot_summary_visible"]
        or not payload["snapshot_updated_grouped"]
        or not payload["snapshot_group_visual"]
        or int(payload["snapshot_badge_count"]) != 0
        or int(payload["updated_token_count"]) != 1
        or int(payload["summary_separator_count"]) != 0
        or int(payload["visible_freshness_count"]) != 0
        or int(payload["old_toolbar_count"]) != 0
        or int(payload["search_count"]) != 0
        or int(payload["columns_visible_count"]) != 0
        or int(payload["reset_visible_count"]) != 0
        or payload["source_text"] != ""
        or payload["load_button_text"] != "Загрузить"
        or not payload["load_button_right_aligned"]
        or not payload["diagnostic_status_outside_header"]
        or payload["load_status_hidden"]
        or int(payload["freshness_badge_count"]) != 0
        or payload["object_label_hidden"]
        or payload["object_label_text"] != "Итого"
        or int(payload["seller_badge_count"]) != 0
        or payload["title_table_count"] != 0
        or not payload["heading_line_order_ok"]
    ):
        raise AssertionError(f"source/header controls must be compactly inside the table header, got {payload}")
    if payload["page_meta"] or payload["table_meta"] or payload["forbidden_hits"]:
        raise AssertionError(f"table header must not expose old technical/source text, got {payload}")
    if payload["visible_filter_labels"]:
        raise AssertionError(f"compact header controls must not show field labels, got {payload}")
    if "обн:" not in payload["summary_text"] or "свеж:" in payload["summary_text"].lower():
        raise AssertionError(f"table header summary must expose only the short updated timestamp, got {payload}")
    if int(payload["asia_yekaterinburg_in_summary"]) != 0 or payload["seconds_in_summary"]:
        raise AssertionError(f"compact header timestamps must omit visible timezone and seconds, got {payload}")
    severe_status = payload["load_status_text"] in {"ошибка", "предупреждение"}
    if (payload["load_warning_role"] != "status" or payload["load_warning_hidden"] == severe_status
            or payload["load_warning_text"] != ("Загрузка: " + payload["load_status_text"] if severe_status else "")):
        raise AssertionError(f"header must show actionable load warnings; full status remains in diagnostics, got {payload}")
    if payload["load_status_visible_text"] or int(payload["load_status_dot_count"]) != 1 or int(payload["load_status_width"]) > 32:
        raise AssertionError(f"load status must render as compact icon/lamp without visible text, got {payload}")
    if not str(payload["load_status_title"]).startswith("Загрузка: "):
        raise AssertionError(f"load status lamp must keep textual status in title/aria, got {payload}")
    if str(payload["load_status_text"]) not in {
        "успешно",
        "ошибка",
        "предупреждение",
        "нет данных",
    }:
        raise AssertionError(f"load status must use a short semantic value, got {payload}")
    history_control = payload["history_control"]
    if (
        history_control["text"] != "08.04.2026 - 21.04.2026"
        or int(history_control["labelScrollWidth"]) > int(history_control["labelWidth"]) + 2
        or int(history_control["iconGap"]) < 4
        or int(history_control["iconRightInset"]) < 7
    ):
        raise AssertionError(f"date range control must show the full value with balanced icon spacing, got {payload}")
    for control_name in ("section_control", "group_control"):
        control = payload[control_name]
        available_text_width = int(control["width"]) - int(control["paddingLeft"]) - int(control["paddingRight"])
        if (
            not control.get("exists")
            or not str(control.get("text") or "").startswith("Все ")
            or (
                control.get("visible")
                and (
                    int(control["textWidth"]) > available_text_width + 2
                    or int(control["paddingRight"]) < 22
                )
            )
        ):
            raise AssertionError(f"{control_name} must show its full selected label with chevron padding, got {payload}")
    return payload


def _check_narrow_table_header_layout(page: object) -> dict[str, object]:
    original = page.viewport_size or {"width": 1100, "height": 900}
    results: dict[str, object] = {}
    try:
        for width in (760, 560):
            page.set_viewport_size({"width": width, "height": 900})
            page.wait_for_timeout(120)
            layout = page.evaluate(
                """() => {
                  const header = document.querySelector('[data-table-header]');
                  const left = header && header.querySelector('.table-heading-left');
                  const right = header && header.querySelector('[data-table-heading-right]');
                  const load = header && header.querySelector('[data-load-refresh-button]');
                  const metrics = header && header.querySelector('[data-metrics-settings-open]');
                  const snapshotSummary = header && header.querySelector('[data-table-snapshot-summary]');
                  const updated = header && header.querySelector('[data-table-summary-updated]');
                  const summaryLine = header && header.querySelector('[data-table-summary-line]');
                  const rect = node => node ? node.getBoundingClientRect() : {left: 0, right: 0, top: 0, bottom: 0};
                  const headerRect = rect(header);
                  const leftRect = rect(left);
                  const rightRect = rect(right);
                  const snapshotRect = rect(snapshotSummary);
                  const updatedRect = rect(summaryLine);
                  return {
                    documentWidth: document.documentElement.scrollWidth,
                    viewportWidth: window.innerWidth,
                    leftInside: leftRect.left >= headerRect.left - 1 && leftRect.right <= headerRect.right + 1,
                    rightInside: rightRect.left >= headerRect.left - 1 && rightRect.right <= headerRect.right + 1,
                    wrapped: rightRect.top >= leftRect.bottom - 2,
                    snapshotInside: snapshotRect.left >= headerRect.left - 1 && snapshotRect.right <= headerRect.right + 1,
                    snapshotUpdatedGrouped: !!snapshotSummary && !!summaryLine && !!updated && snapshotSummary.contains(summaryLine) && summaryLine.contains(updated),
                    updatedPillInside: updatedRect.left >= snapshotRect.left - 1 && updatedRect.right <= snapshotRect.right + 1,
                    freshnessVisible: /(?:Свежесть|свеж:)/i.test(header ? (header.innerText || '') : ''),
                    separatorCount: snapshotSummary ? snapshotSummary.querySelectorAll('.table-summary-separator').length : -1,
                    sellerBadgeCount: header ? header.querySelectorAll('[data-seller-top-session]').length : -1,
                    incidentText: ((header && header.querySelector('[data-vitrina-incident-policy-badge]')) || {}).textContent || '',
                    qualityText: ((header && header.querySelector('[data-vitrina-incident-quality-badge]')) || {}).textContent || '',
                    metricsText: metrics ? metrics.textContent.trim() : '',
                    loadVisible: !!load && load.offsetParent !== null
                  };
                }"""
            )
            if (
                int(layout["documentWidth"]) > int(layout["viewportWidth"]) + 1
                or not layout["leftInside"]
                or not layout["rightInside"]
                or not layout["wrapped"]
                or not layout["snapshotInside"]
                or not layout["snapshotUpdatedGrouped"]
                or not layout["updatedPillInside"]
                or layout["incidentText"]
                or layout["qualityText"]
                or layout["freshnessVisible"]
                or int(layout["separatorCount"]) != 0
                or int(layout["sellerBadgeCount"]) != 0
                or layout["metricsText"] != "Метрики"
                or not layout["loadVisible"]
            ):
                raise AssertionError(f"compact Vitrina header must wrap without narrow overflow at {width}px, got {layout}")
            results[str(width)] = layout
    finally:
        page.set_viewport_size(original)
    return results


def _check_operator_screen_layout(page: object) -> dict[str, object]:
    payload = page.evaluate(
        """() => {
          const numbers = value => (value.match(/\\d+(?:\\.\\d+)?/g) || []).map(Number);
          const isDark = value => {
            const rgb = numbers(value);
            return rgb.length >= 3 && rgb[0] < 45 && rgb[1] < 50 && rgb[2] < 60;
          };
          const hasAccentBorder = value => {
            const rgb = numbers(value);
            return rgb.length >= 3 && rgb[0] === 139 && rgb[1] === 92 && rgb[2] === 246;
          };
          const root = document.querySelector('[data-unified-tab-panel="vitrina"]');
          const nodeIndex = selector => {
            const node = root ? root.querySelector(selector) : null;
            if (!node || !root) {
              return -1;
            }
            let current = node;
            while (current && current.parentElement !== root) {
              current = current.parentElement;
            }
            return current ? Array.from(root.children).indexOf(current) : -1;
          };
          const loadButton = document.querySelector('[data-load-refresh-button]');
          const tableHeader = document.querySelector('[data-table-header]');
          const loadButtonStyles = loadButton ? getComputedStyle(loadButton) : null;
          const saveButtons = Array.from(document.querySelectorAll([
            '[data-vitrina-auto-save]',
            '[data-history-save]',
            '[data-feedbacks-range-save]',
            '[data-feedbacks-prompt-save]',
            '[data-feedbacks-auto-save]',
          ].join(',')));
          const headNodes = Array.from(document.querySelectorAll('[data-table-head] th'));
          const headers = headNodes.map(node => (node.textContent || '').trim());
          const headerIds = headNodes.map(node => node.getAttribute('data-col-id') || '');
          return {
            unified_tabs: Array.from(document.querySelectorAll('.unified-tab-strip [data-unified-tab-button]')).filter(node => node.getClientRects().length).map(node => (node.textContent || '').trim()),
            shell_actions: Array.from(document.querySelector('.shell-actions').children).filter(node => node.matches('button, a') && node.getClientRects().length).map(node => (node.getAttribute('aria-label') || node.textContent || '').trim()),
            active_unified_tab: ((document.querySelector('[data-unified-tab-button].is-active') || {}).textContent || '').trim(),
            update_tab_count: Array.from(document.querySelectorAll('[data-unified-tab-button]')).filter(node => (node.textContent || '').trim() === 'Обновление данных').length,
            retry_button_count: document.querySelectorAll('[data-retry-button]').length,
            top_status_badge_count: document.querySelectorAll('[data-status-badge]').length,
            top_panel_count: document.querySelectorAll('[data-top-panel]').length,
            table_header_count: document.querySelectorAll('[data-table-header]').length,
            json_connect_count: document.querySelectorAll('[data-open-contract]').length,
            progress_count: document.querySelectorAll('[data-global-progress]').length,
            metric_settings_button_count: document.querySelectorAll('[data-metrics-settings-open]').length,
            metric_settings_button_inside_table_header: !!(tableHeader && tableHeader.querySelector('[data-metrics-settings-open]')),
            metric_settings_modal_count: document.querySelectorAll('[data-metrics-presentation][role], [data-metrics-presentation] [role="dialog"]').length,
            progress_inside_table_header: !!(tableHeader && tableHeader.querySelector('[data-global-progress]')),
            load_button_inside_table_header: !!(tableHeader && tableHeader.querySelector('[data-load-refresh-button]')),
            page_meta_inside_table_header: !!(tableHeader && tableHeader.querySelector('[data-page-meta]')),
            load_button_text: loadButton ? (loadButton.textContent || '').trim() : '',
            load_button_class: loadButton ? (loadButton.getAttribute('class') || '') : '',
            load_button_bg: loadButtonStyles ? loadButtonStyles.backgroundColor : '',
            load_button_border: loadButtonStyles ? loadButtonStyles.borderTopColor : '',
            load_button_is_dark: loadButtonStyles ? isDark(loadButtonStyles.backgroundColor) : false,
            load_button_filled_highlight: !!loadButtonStyles &&
              ['rgb(185, 165, 255)', 'rgb(201, 186, 255)'].includes(loadButtonStyles.backgroundColor) &&
              loadButtonStyles.borderTopColor === 'rgb(185, 165, 255)' && loadButtonStyles.color === 'rgb(23, 20, 38)',
            load_button_has_accent_border: loadButtonStyles ? hasAccentBorder(loadButtonStyles.borderTopColor) : false,
            save_button_classes: saveButtons.map(node => node.getAttribute('class') || ''),
            headers,
            headerIds,
            order: {
              summary: nodeIndex('[data-summary-grid]'),
              auto: nodeIndex('[data-vitrina-auto-schedule]'),
              metrics: nodeIndex('[data-metrics-presentation]'),
              oldToolbar: nodeIndex('[data-table-toolbar]'),
              history: nodeIndex('[data-history-panel]'),
              table: nodeIndex('[data-table-shell]'),
              filters: nodeIndex('[data-filter-controls]'),
              actions: nodeIndex('[data-activity-block]')
            }
          };
        }"""
    )
    if payload["unified_tabs"] != EXPECTED_MAIN_TABS:
        raise AssertionError(f"web-vitrina must expose the unified top tabs, got {payload}")
    if payload["shell_actions"] != EXPECTED_SHELL_ACTIONS:
        raise AssertionError(f"web-vitrina must expose Instructions and Settings next to logout, got {payload}")
    if payload["active_unified_tab"] != "Витрина" or payload["update_tab_count"] != 0:
        raise AssertionError(f"web-vitrina must default to Vitrina and omit update-data tab, got {payload}")
    if payload["retry_button_count"] != 0:
        raise AssertionError(f"removed refresh button must not be rendered, got {payload}")
    if payload["top_status_badge_count"] != 0 or payload["json_connect_count"] != 0:
        raise AssertionError(f"table header must not render JSON Connect or a permanent status badge, got {payload}")
    if (
        payload["top_panel_count"] != 0
        or payload["table_header_count"] != 1
        or payload["progress_count"] != 1
        or payload["metric_settings_button_count"] != 1
        or not payload["metric_settings_button_inside_table_header"]
        or payload["metric_settings_modal_count"] != 1
        or not payload["progress_inside_table_header"]
        or not payload["load_button_inside_table_header"]
        or not payload["page_meta_inside_table_header"]
    ):
        raise AssertionError(f"source/header controls must live in the table header, got {payload}")
    if payload["load_button_text"] != "Загрузить" or "primary" not in payload["load_button_class"]:
        raise AssertionError(f"load button must be the single primary action, got {payload}")
    if not payload["load_button_filled_highlight"]:
        raise AssertionError(f"load+refresh button must use the shared filled primary highlight and readable ink, got {payload}")
    if not payload["save_button_classes"] or any(
        "primary" in class_name or "secondary" not in class_name for class_name in payload["save_button_classes"]
    ):
        raise AssertionError(f"save buttons must remain neutral secondary actions, got {payload}")
    for forbidden in ("Metric Label", "Sections", "Score Label"):
        if forbidden in payload["headers"]:
            raise AssertionError(f"main table headers must be Russian-only, got {payload['headers']}")
    for expected in ("Раздел", "Метрика"):
        if expected not in payload["headers"]:
            raise AssertionError(f"main table must expose header {expected!r}, got {payload['headers']}")
    if "Обновлено" in payload["headers"] or "row_last_updated_at" in payload["headerIds"]:
        raise AssertionError(f"main table must not expose the row update timestamp column, got {payload}")
    if payload["headerIds"][:2] != ["metric_label", "section"] or not all(str(column_id).startswith("date:") or column_id == "" for column_id in payload["headerIds"][2:]):
        raise AssertionError(f"main table columns must render metric, section, then dates after removing updated column, got {payload}")
    order_values = payload["order"]
    if order_values["auto"] != -1:
        raise AssertionError(
            f"Vitrina must not retain an auto-update control surface, got {payload}"
        )
    expected_order = [order_values[key] for key in ("table", "actions")]
    if any(value < 0 for value in expected_order) or expected_order != sorted(expected_order):
        raise AssertionError(f"web-vitrina blocks must follow the operator screen order, got {payload}")
    if order_values["metrics"] != -1:
        raise AssertionError(f"metric settings must be a top-level modal, not an inline Vitrina block, got {payload}")
    if order_values["oldToolbar"] != -1:
        raise AssertionError(f"old separate filter toolbar must be absent, got {payload}")
    if order_values["history"] != order_values["table"] or order_values["filters"] != -1:
        raise AssertionError(f"history must stay in the compact header; filters belong to their own modal, got {payload}")
    filters_modal = page.locator('[data-filters-rail] [role="dialog"][aria-modal="true"]')
    if filters_modal.count() != 1 or filters_modal.locator('[data-filter-controls]').count() != 1:
        raise AssertionError("Vitrina filters must remain available in one accessible modal dialog")
    return payload


def _check_unified_tab_navigation(page: object) -> dict[str, object]:
    page.locator('[data-unified-tab-button="factory-order"]').click()
    page.wait_for_function(
        """() => {
          const frame = document.querySelector('[data-operator-embed-frame="factory-order"]');
          const panel = document.querySelector('[data-unified-tab-panel="factory-order"]');
          return !!frame && !!panel && !panel.hidden && (frame.getAttribute('src') || '').includes('embedded_tab=factory-order');
        }""",
        timeout=5000,
    )
    factory_dark_layout = _check_embedded_operator_dark_layout(page, "factory-order")
    page.locator('[data-unified-tab-button="reports"]').click()
    page.wait_for_function(
        """() => {
          const frame = document.querySelector('[data-operator-embed-frame="reports"]');
          const panel = document.querySelector('[data-unified-tab-panel="reports"]');
          return !!frame && !!panel && !panel.hidden && (frame.getAttribute('src') || '').includes('embedded_tab=reports');
        }""",
        timeout=5000,
    )
    reports_dark_layout = _check_embedded_operator_dark_layout(page, "reports")
    research_unavailable = _check_retired_research_access(page)
    page.locator('[data-unified-tab-button="vitrina"]').click()
    page.wait_for_function(
        """() => {
          const panel = document.querySelector('[data-unified-tab-panel="vitrina"]');
          const active = document.querySelector('[data-unified-tab-button].is-active');
          return !!panel && !panel.hidden && active && (active.textContent || '').trim() === 'Витрина';
        }""",
        timeout=5000,
    )
    diagnostics_reopened = _check_activity_collapsible_block(page)
    page.wait_for_selector("[data-loading-metrics-toggle]:visible", timeout=20000)
    return {
        "factory_order_embed": True,
        "reports_embed": True,
        "diagnostics_reopened": diagnostics_reopened,
        "factory_order_dark_layout": factory_dark_layout,
        "reports_dark_layout": reports_dark_layout,
        "research_unavailable": research_unavailable,
        "restored_default_tab": True,
    }


def _check_retired_research_access(page: object) -> dict[str, object]:
    control = page.locator('[data-unified-tab-button="research"]')
    if not control.is_hidden() or not control.is_disabled():
        raise AssertionError("retired Research must be hidden and disabled in the shell")
    requests: list[str] = []
    direct = page.context.new_page()
    direct.on("request", lambda request: requests.append(request.url) if "/research" in request.url else None)
    try:
        direct.goto(page.url.split("?")[0] + "?tab=research", wait_until="domcontentloaded")
        direct.wait_for_selector('[data-unified-tab-panel="vitrina"]:visible [data-table-shell]:not(.is-hidden)', timeout=20000)
        if not direct.locator('[data-unified-tab-panel="research"]').is_hidden():
            raise AssertionError("retired Research must remain inaccessible by its old direct URL")
        if direct.locator('[data-unified-tab-button="vitrina"]').get_attribute("aria-selected") != "true":
            raise AssertionError("retired Research direct URL must fall back to the accessible Vitrina")
        if requests:
            raise AssertionError(f"retired Research must not start source reads, got {requests}")
        return {"hidden": True, "disabled": True, "direct_url_blocked": True, "research_requests": requests}
    finally:
        direct.close()


def _check_legacy_research_workflow(page: object) -> dict[str, object]:
    """Retained pre-retirement scenario; never enables a hidden UI path."""
    page.locator('[data-unified-tab-button="research"]').click()
    page.wait_for_function(
        """() => {
          const panel = document.querySelector('[data-unified-tab-panel="research"]');
          const active = document.querySelector('[data-unified-tab-button].is-active');
          const researchPanel = panel ? panel.querySelector('[data-research-panel]') : null;
          const tabs = researchPanel ? researchPanel.querySelector('.research-section-tabs') : null;
          const titleNode = researchPanel ? researchPanel.querySelector('[data-research-section-panel="comparison"] h2') : null;
          const title = titleNode ? titleNode.textContent || '' : '';
          const researchButton = panel ? panel.querySelector('[data-research-calculate]') : null;
          return !!panel && !panel.hidden && active &&
            (active.textContent || '').trim() === 'Исследования' &&
            !!tabs && researchPanel.firstElementChild === tabs &&
            title.trim() === 'Сравнение групп SKU' &&
            (tabs.compareDocumentPosition(titleNode) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0 &&
            !!researchButton;
        }""",
        timeout=5000,
    )
    page.wait_for_function(
        """() => {
          const researchCount = ((document.querySelector('[data-research-sku-summary="research"]') || {}).textContent || '').trim();
          const controlCount = ((document.querySelector('[data-research-sku-summary="control"]') || {}).textContent || '').trim();
          const metricCount = ((document.querySelector('[data-research-metric-summary]') || {}).textContent || '').trim();
          return researchCount.startsWith('Выбрано:') && controlCount.startsWith('Выбрано:') && metricCount.startsWith('Выбрано:');
        }""",
        timeout=10000,
    )
    range_controls = page.evaluate(
        """() => ({
          researchChipCount: document.querySelectorAll('[data-research-promo-filter]').length,
          rangeToggleCount: document.querySelectorAll('[data-research-range-toggle]').length,
          legacyDateInputs: document.querySelectorAll('[data-research-date]').length,
          baselineLabel: (document.querySelector('[data-research-range-label="baseline"]') || {}).textContent || '',
          analysisLabel: (document.querySelector('[data-research-range-label="analysis"]') || {}).textContent || '',
          promotionsLabel: (document.querySelector('[data-research-range-label="promotions"]') || {}).textContent || ''
        })"""
    )
    if (
        range_controls["researchChipCount"] != 2
        or range_controls["rangeToggleCount"] != 3
        or range_controls["legacyDateInputs"] != 0
        or " - " in range_controls["baselineLabel"]
    ):
        raise AssertionError(f"research period controls must be compact range pickers with promo chips, got {range_controls}")
    page.locator('[data-research-range-toggle="baseline"]').click()
    page.wait_for_selector('[data-research-range-popover="baseline"]:not([hidden])', timeout=5000)
    page.locator('[data-research-range-day="baseline"][data-date="2026-04-14"]').click()
    page.wait_for_function(
        """() => document.querySelector('[data-research-calculate]').disabled &&
          ((document.querySelector('[data-research-range-label="baseline"]') || {}).textContent || '').includes('Период не выбран')""",
        timeout=5000,
    )
    page.locator('[data-research-range-day="baseline"][data-date="2026-04-15"]').click()
    page.wait_for_function(
        """() => ((document.querySelector('[data-research-range-label="baseline"]') || {}).textContent || '').includes('14.04.2026') &&
          ((document.querySelector('[data-research-range-label="baseline"]') || {}).textContent || '').includes('15.04.2026')""",
        timeout=5000,
    )
    page.locator('[data-research-range-toggle="analysis"]').click()
    page.wait_for_selector('[data-research-range-popover="analysis"]:not([hidden])', timeout=5000)
    page.locator('[data-research-range-day="analysis"][data-date="2026-04-19"]').click()
    page.locator('[data-research-range-day="analysis"][data-date="2026-04-20"]').click()
    research_flow = page.evaluate(
        """() => {
          const researchChip = document.querySelector('[data-research-promo-filter="research"]');
          const controlChip = document.querySelector('[data-research-promo-filter="control"]');
          if (!researchChip || !controlChip) {
            return {ok: false, reason: 'promo chips missing'};
          }
          const fullResearchBoxes = Array.from(document.querySelectorAll('[data-research-sku="research"]:not(:disabled)'));
          const nonPromoResearchBox = fullResearchBoxes.find(node => !(node.closest('label').textContent || '').includes('товар в акции'));
          if (!nonPromoResearchBox) {
            return {ok: false, reason: 'no non-promo SKU checkbox for filter preservation'};
          }
          nonPromoResearchBox.click();
          const selectedResearch = nonPromoResearchBox.value;
          researchChip.click();
          const activeResearchChip = researchChip.classList.contains('is-active');
          const filteredResearchBoxes = Array.from(document.querySelectorAll('[data-research-sku="research"]'));
          const selectedSummary = (document.querySelector('[data-research-sku-options="research"]') || {}).textContent || '';
          const selectedPreserved = selectedSummary.includes(nonPromoResearchBox.closest('label').querySelector('.research-option-main').textContent || selectedResearch);
          researchChip.click();
          const restoredResearchBoxes = Array.from(document.querySelectorAll('[data-research-sku="research"]:not(:disabled)'));
          controlChip.click();
          const filteredControlBoxes = Array.from(document.querySelectorAll('[data-research-sku="control"]:not(:disabled)'));
          const controlBox = filteredControlBoxes.find(node => node.value !== selectedResearch);
          if (!controlBox) {
            return {ok: false, reason: 'no available promo control checkbox'};
          }
          controlBox.click();
          const selectedControl = controlBox.value;
          researchChip.click();
          const disabledInResearchWhileFilterActive = Array.from(document.querySelectorAll('[data-research-sku="research"]'))
            .some(node => node.value === selectedControl && node.disabled);
          researchChip.click();
          controlChip.click();
          const researchBoxes = Array.from(document.querySelectorAll('[data-research-sku="research"]:not(:disabled)'));
          if (researchBoxes.length < 2) {
            return {ok: false, reason: 'not enough research SKU checkboxes'};
          }
          const disabledInControl = Array.from(document.querySelectorAll('[data-research-sku="control"]'))
            .some(node => node.value === selectedResearch && node.disabled);
          const financeMetricPresent = Array.from(document.querySelectorAll('[data-research-metric]'))
            .some(node => (node.value || '').includes('fin_') || node.value === 'total_fin_buyout_rub');
          return {
            ok: activeResearchChip && selectedPreserved && filteredResearchBoxes.length < fullResearchBoxes.length &&
              restoredResearchBoxes.length === fullResearchBoxes.length &&
              disabledInResearchWhileFilterActive && disabledInControl && !financeMetricPresent,
            activeResearchChip,
            filteredResearchCount: filteredResearchBoxes.length,
            fullResearchCount: fullResearchBoxes.length,
            restoredResearchCount: restoredResearchBoxes.length,
            selectedPreserved,
            disabledInResearchWhileFilterActive,
            disabledInControl,
            financeMetricPresent,
            research: selectedResearch,
            control: selectedControl
          };
        }"""
    )
    if not research_flow.get("ok"):
        raise AssertionError(f"research SKU mutual exclusion / metric filter mismatch, got {research_flow}")
    page.locator("[data-research-calculate]").click()
    page.wait_for_selector("[data-research-result-table] tbody tr", timeout=10000)
    result_grid = page.evaluate(
        """() => {
          const shell = document.querySelector('[data-research-result-grid]');
          const scroll = document.querySelector('[data-research-result-scroll]');
          const headers = Array.from(document.querySelectorAll('[data-research-result-table] th')).map(node => (node.textContent || '').trim());
          return {
            shell: !!shell,
            gridLibrary: shell ? shell.getAttribute('data-grid-library') : '',
            scroll: !!scroll,
            maxScrollLeft: scroll ? Math.max(0, scroll.scrollWidth - scroll.clientWidth) : 0,
            headers
          };
        }"""
    )
    expected_research_headers = {
        "Метрика",
        "Агрегация",
        "Исследуемая · база",
        "Исследуемая · анализ",
        "Δ исследуемая",
        "Δ% исследуемая",
        "Контроль · база",
        "Контроль · анализ",
        "Δ контроль",
        "Δ% контроль",
        "Разница изменений",
        "Покрытие",
    }
    if (
        not result_grid["shell"]
        or result_grid["gridLibrary"] != "@gravity-ui/table"
        or not result_grid["scroll"]
        or result_grid["maxScrollLeft"] <= 0
        or expected_research_headers.difference(set(result_grid["headers"]))
    ):
        raise AssertionError(f"research result must use scrollable table/grid pattern, got {result_grid}")
    page.locator('[data-research-section-tab="promotions"]').click()
    page.wait_for_function(
        """() => {
          const panel = document.querySelector('[data-research-section-panel="promotions"]');
          const active = document.querySelector('[data-research-section-tab].is-active');
          return !!panel && !panel.hidden && active && (active.textContent || '').trim() === 'Акции';
        }""",
        timeout=5000,
    )
    page.locator('[data-research-range-toggle="promotions"]').click()
    page.wait_for_selector('[data-research-range-popover="promotions"]:not([hidden])', timeout=5000)
    page.locator('[data-research-range-day="promotions"][data-date="2026-04-14"]').click()
    page.locator('[data-research-range-day="promotions"][data-date="2026-04-17"]').click()
    page.locator("[data-research-promotions-load]").click()
    page.wait_for_selector("[data-research-promotions-table] tbody tr", timeout=10000)
    promotions_grid = page.evaluate(
        """() => {
          const shell = document.querySelector('[data-research-promotions-grid]');
          const hypothesis = document.querySelector('[data-research-promotions-hypothesis]');
          const table = document.querySelector('[data-research-promotions-table]');
          const headers = Array.from(document.querySelectorAll('[data-research-promotions-table] th')).map(node => (node.textContent || '').trim());
          const firstRow = Array.from(document.querySelectorAll('[data-research-promotions-table] tbody tr:first-child td')).map(node => (node.textContent || '').trim());
          return {
            shell: !!shell,
            gridLibrary: shell ? shell.getAttribute('data-grid-library') : '',
            hypothesisText: hypothesis ? (hypothesis.textContent || '').trim() : '',
            hypothesisVisible: !!hypothesis && hypothesis.getClientRects().length > 0,
            hypothesisBeforeTable: !!hypothesis && !!table &&
              (hypothesis.compareDocumentPosition(table) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0,
            headers,
            rowCount: document.querySelectorAll('[data-research-promotions-table] tbody tr').length,
            firstRow
          };
        }"""
    )
    expected_promotions_headers = {"SKU", "Средняя цена со скидкой", "Медианная цена со скидкой"}
    if (
        not promotions_grid["shell"]
        or promotions_grid["gridLibrary"] != "@gravity-ui/table"
        or "Гипотеза" not in promotions_grid["hypothesisText"]
        or not promotions_grid["hypothesisVisible"]
        or not promotions_grid["hypothesisBeforeTable"]
        or expected_promotions_headers.difference(set(promotions_grid["headers"]))
        or promotions_grid["rowCount"] < 2
        or "₽" not in " ".join(promotions_grid["firstRow"])
    ):
        raise AssertionError(f"research promotions table mismatch, got {promotions_grid}")
    return {"research_promo_filter": research_flow, "research_range_controls": range_controls,
            "research_result_grid": result_grid, "research_promotions_grid": promotions_grid}


def _check_auto_schedule_block(page: object) -> dict[str, object]:
    duplicate_surface = page.locator(
        "[data-vitrina-auto-schedule], [data-vitrina-auto-schedules-body], "
        "[data-vitrina-auto-policy-select], [data-vitrina-auto-save]"
    ).count()
    if duplicate_surface:
        raise AssertionError(
            "Vitrina must not retain a second auto-update control surface"
        )
    return {
        "removed_from_vitrina": True,
        "duplicate_control_count": duplicate_surface,
        "canonical_location": "Настройки → Автообновления",
    }

    # Historical assertions below intentionally remain unreachable while old
    # browser fixtures are being reused; the production surface is proven
    # absent above and its editor is covered by Settings browser acceptance.
    page.wait_for_selector("[data-vitrina-auto-schedule]", timeout=10000)
    collapsed_state = page.evaluate(
        """() => {
          const panel = document.querySelector('[data-vitrina-auto-schedule]');
          const summary = document.querySelector('[data-vitrina-auto-summary]');
          const disclosure = document.querySelector('.auto-schedule-disclosure');
          return {
            open: !!(panel && panel.open),
            summaryText: summary ? (summary.textContent || '').trim() : '',
            disclosureVisible: !!(disclosure && disclosure.getBoundingClientRect().width > 0),
            disclosureLeftOfTitle: !!(disclosure && summary && (disclosure.compareDocumentPosition(summary.querySelector('.auto-schedule-title')) & Node.DOCUMENT_POSITION_FOLLOWING)),
            sameLine: !!(summary && summary.getBoundingClientRect().height <= 44)
          };
        }"""
    )
    if collapsed_state["open"]:
        raise AssertionError(f"auto schedule block must be collapsed on page load, got {collapsed_state}")
    if "Автообновления" not in collapsed_state["summaryText"] or not collapsed_state["disclosureVisible"] or not collapsed_state["disclosureLeftOfTitle"] or not collapsed_state["sameLine"]:
        raise AssertionError(f"auto schedule collapsed header must expose title and disclosure arrow, got {collapsed_state}")
    page.locator("[data-vitrina-auto-summary]").click()
    page.wait_for_function(
        "() => !!(document.querySelector('[data-vitrina-auto-schedule]') || {}).open",
        timeout=5000,
    )
    page.wait_for_function(
        "() => document.querySelectorAll('[data-vitrina-auto-schedules-body] tr').length > 0 && !(document.querySelector('[data-vitrina-auto-schedule-meta]').textContent || '').includes('загружается')",
        timeout=10000,
    )
    payload = page.evaluate(
        """() => {
          const rows = Array.from(document.querySelectorAll('[data-vitrina-auto-schedules-body] tr')).map(row => {
            const cells = Array.from(row.querySelectorAll('td')).map(cell => (cell.textContent || '').trim());
            const timeInput = row.querySelector('[data-vitrina-auto-field="local_time_hhmm"]');
            const enabledInput = row.querySelector('[data-vitrina-auto-field="enabled"]');
            const deleteButton = row.querySelector('[data-vitrina-auto-delete]');
            const runNowButton = row.querySelector('[data-vitrina-auto-run-now]');
            return {
              text: cells.join(' '),
              time: timeInput ? timeInput.value : '',
              timeDisabled: timeInput ? !!timeInput.disabled : null,
              enabled: enabledInput ? !!enabledInput.checked : null,
              enabledDisabled: enabledInput ? !!enabledInput.disabled : null,
              deleteDisabled: deleteButton ? !!deleteButton.disabled : null,
              runNowDisabled: runNowButton ? !!runNowButton.disabled : null
            };
          });
          const warningNode = document.querySelector('[data-vitrina-auto-error]');
          const warningSummary = warningNode ? warningNode.querySelector('[data-vitrina-auto-warning-summary]') : null;
          const warningText = warningNode ? warningNode.querySelector('[data-vitrina-auto-warning-text]') : null;
          const policySelector = document.querySelector('[data-vitrina-auto-policy-select]');
          const policyLabel = document.querySelector('.auto-schedule-policy-label');
          const windowHint = document.querySelector('[data-vitrina-auto-window-hint]');
          const autoPanel = document.querySelector('[data-vitrina-auto-schedule]');
          const policyBar = document.querySelector('[data-vitrina-auto-policy]');
          const actions = document.querySelector('.auto-schedule-actions');
          const tableWrap = document.querySelector('.auto-schedule-table-wrap');
          const policyRect = policyBar ? policyBar.getBoundingClientRect() : null;
          const tableRect = tableWrap ? tableWrap.getBoundingClientRect() : null;
          const selectStyle = policySelector ? window.getComputedStyle(policySelector) : null;
          return {
            title: (document.querySelector('[data-vitrina-auto-schedule] .auto-schedule-title') || {}).textContent || '',
            meta: (document.querySelector('[data-vitrina-auto-schedule-meta]') || {}).textContent || '',
            secondsInMeta: /\\d{1,2}:\\d{2}:\\d{2}/.test((document.querySelector('[data-vitrina-auto-schedule-meta]') || {}).textContent || ''),
            status: (document.querySelector('[data-vitrina-auto-status]') || {}).textContent || '',
            error: (document.querySelector('[data-vitrina-auto-error]') || {}).textContent || '',
            warning: warningNode ? {
              hidden: !!warningNode.hidden,
              open: !!warningNode.open,
              className: warningNode.getAttribute('class') || '',
              backgroundColor: window.getComputedStyle(warningNode).backgroundColor,
              summaryColor: warningSummary ? window.getComputedStyle(warningSummary).color : '',
              summary: warningSummary ? (warningSummary.textContent || '').trim() : '',
              text: warningText ? (warningText.textContent || '').trim() : ''
            } : null,
            addCount: document.querySelectorAll('[data-vitrina-auto-add]').length,
            saveCount: document.querySelectorAll('[data-vitrina-auto-save]').length,
            reloadCount: document.querySelectorAll('[data-vitrina-auto-reload]').length,
            legacyModeCount: document.querySelectorAll('[data-vitrina-auto-mode]').length,
            legacyIntervalCount: document.querySelectorAll('[data-vitrina-auto-interval], [data-vitrina-auto-interval-controls]').length,
            previewChipCount: document.querySelectorAll('[data-vitrina-auto-preview] .auto-schedule-preview-chip, .auto-schedule-preview-chip').length,
            autoPanelButtons: Array.from(autoPanel ? autoPanel.querySelectorAll('button') : []).map(node => (node.textContent || '').trim()).filter(Boolean),
            actionsInsidePolicy: !!(policyBar && actions && policyBar.contains(actions)),
            directBodyActionRows: document.querySelectorAll('.auto-schedule-body > .auto-schedule-actions').length,
            policyToTableGap: policyRect && tableRect ? Math.round(tableRect.top - policyRect.bottom) : null,
            policySelector: policySelector ? {
              label: policyLabel ? (policyLabel.textContent || '').trim() : '',
              value: policySelector.value || '',
              disabled: !!policySelector.disabled,
              options: Array.from(policySelector.options || []).map(option => (option.textContent || '').trim()),
              paddingRight: selectStyle ? Number.parseFloat(selectStyle.paddingRight || '0') : 0
            } : null,
            windowHint: windowHint ? {
              hidden: !!windowHint.hidden,
              text: (windowHint.textContent || '').trim()
            } : null,
            rows
          };
        }"""
    )
    times = [row["time"] for row in payload["rows"] if row.get("time")]
    if payload["title"].strip() != "Автообновления":
        raise AssertionError(f"auto schedule block title mismatch: {payload}")
    if (
        "Часовой пояс: Asia/Yekaterinburg" not in payload["meta"]
        or "Следующий запуск:" not in payload["meta"]
        or "runtime_managed_json_schedule" in payload["meta"]
        or payload["meta"].count("Asia/Yekaterinburg") != 1
        or payload["secondsInMeta"]
    ):
        raise AssertionError(f"auto schedule header must expose operator-readable summary without runtime noise, got {payload}")
    if sorted(times) != ["11:00", "20:00"]:
        raise AssertionError(f"auto schedule block must read current runtime schedule, got {payload}")
    if payload["addCount"] != 1 or payload["saveCount"] != 1 or payload["reloadCount"] != 0 or "Обновить" in payload["autoPanelButtons"]:
        raise AssertionError(f"auto schedule block must expose add/save only and no reload control, got {payload}")
    if not payload["actionsInsidePolicy"] or payload["directBodyActionRows"] != 0 or payload["policyToTableGap"] is None or payload["policyToTableGap"] > 12:
        raise AssertionError(f"auto schedule actions must live in a compact control bar above the table, got {payload}")
    selector = payload.get("policySelector") or {}
    if (
        selector.get("label") != "Настройка расписания"
        or selector.get("value") != "manual"
        or selector.get("options") != ["Ручные настройки", "Каждые 3 часа", "Каждые 4 часа", "Каждые 6 часов"]
        or selector.get("disabled")
        or selector.get("paddingRight", 0) < 30
    ):
        raise AssertionError(f"auto schedule block must expose one padded schedule selector, got {payload}")
    if payload["legacyModeCount"] != 0 or payload["legacyIntervalCount"] != 0 or payload["previewChipCount"] != 0:
        raise AssertionError(f"auto schedule block must not render legacy toggle, interval subcontrol or preview chips, got {payload}")
    if not (payload.get("windowHint") or {}).get("hidden"):
        raise AssertionError(f"manual mode must hide interval window hint, got {payload}")
    if not all(row["enabled"] for row in payload["rows"] if row.get("time")):
        raise AssertionError(f"current auto schedule rows must be enabled, got {payload}")
    if not all(not row["timeDisabled"] and not row["enabledDisabled"] and not row["deleteDisabled"] for row in payload["rows"] if row.get("time")):
        raise AssertionError(f"runtime-managed current rows must be editable in runtime UI, got {payload}")
    if not all(row["runNowDisabled"] is False for row in payload["rows"] if row.get("time")):
        raise AssertionError(f"runtime-managed current rows must expose run-now, got {payload}")
    warning = payload.get("warning") or {}
    if not warning.get("hidden"):
        raise AssertionError(f"runtime schedule warning must stay hidden when schedule is editable, got {payload}")

    page.locator("[data-vitrina-auto-policy-select]").select_option("interval:4")
    page.wait_for_function(
        """() => {
          const selector = document.querySelector('[data-vitrina-auto-policy-select]');
          const hint = document.querySelector('[data-vitrina-auto-window-hint]');
          const times = Array.from(document.querySelectorAll('[data-vitrina-auto-field="local_time_hhmm"]')).map(node => node.value).filter(Boolean);
          return !!selector && selector.value === 'interval:4' && !!hint && !hint.hidden &&
            (hint.textContent || '').trim() === 'Окно автообновлений: 10:00–22:00, Asia/Yekaterinburg.' &&
            times.join('/') === '10:00/14:00/18:00/22:00';
        }""",
        timeout=5000,
    )
    interval_payload = page.evaluate(
        """() => ({
          selectValue: (document.querySelector('[data-vitrina-auto-policy-select]') || {}).value || '',
          hintHidden: !!(document.querySelector('[data-vitrina-auto-window-hint]') || {}).hidden,
          hintCenterDelta: (() => {
            const selector = document.querySelector('[data-vitrina-auto-policy-select]');
            const hint = document.querySelector('[data-vitrina-auto-window-hint]');
            if (!selector || !hint || hint.hidden) return null;
            const selectorRect = selector.getBoundingClientRect();
            const hintRect = hint.getBoundingClientRect();
            return Math.round(Math.abs((selectorRect.top + selectorRect.height / 2) - (hintRect.top + hintRect.height / 2)));
          })(),
          policyToTableGap: (() => {
            const policy = document.querySelector('[data-vitrina-auto-policy]');
            const table = document.querySelector('.auto-schedule-table-wrap');
            if (!policy || !table) return null;
            const policyRect = policy.getBoundingClientRect();
            const tableRect = table.getBoundingClientRect();
            return Math.round(tableRect.top - policyRect.bottom);
          })(),
          actionsInsidePolicy: !!(document.querySelector('[data-vitrina-auto-policy]') && document.querySelector('.auto-schedule-actions') && document.querySelector('[data-vitrina-auto-policy]').contains(document.querySelector('.auto-schedule-actions'))),
          directBodyActionRows: document.querySelectorAll('.auto-schedule-body > .auto-schedule-actions').length,
          addHidden: !!(document.querySelector('[data-vitrina-auto-add]') || {}).hidden,
          reloadCount: document.querySelectorAll('[data-vitrina-auto-reload]').length,
          previewChipCount: document.querySelectorAll('[data-vitrina-auto-preview] .auto-schedule-preview-chip, .auto-schedule-preview-chip').length,
          rowsReadOnly: Array.from(document.querySelectorAll('[data-vitrina-auto-schedules-body] tr')).every(row => {
            const timeInput = row.querySelector('[data-vitrina-auto-field="local_time_hhmm"]');
            const enabledInput = row.querySelector('[data-vitrina-auto-field="enabled"]');
            const deleteButton = row.querySelector('[data-vitrina-auto-delete]');
            return (!timeInput || timeInput.disabled) && (!enabledInput || enabledInput.disabled) && (!deleteButton || deleteButton.disabled);
          })
        })"""
    )
    if (
        interval_payload["selectValue"] != "interval:4"
        or interval_payload["hintHidden"]
        or interval_payload["hintCenterDelta"] is None
        or interval_payload["hintCenterDelta"] > 6
        or interval_payload["policyToTableGap"] is None
        or interval_payload["policyToTableGap"] > 12
        or not interval_payload["actionsInsidePolicy"]
        or interval_payload["directBodyActionRows"] != 0
        or not interval_payload["addHidden"]
        or interval_payload["reloadCount"] != 0
        or interval_payload["previewChipCount"] != 0
        or not interval_payload["rowsReadOnly"]
    ):
        raise AssertionError(f"interval mode must show hint, no add/reload/chips and read-only draft rows, got {interval_payload}")
    page.locator("[data-vitrina-auto-save]").click()
    page.wait_for_function(
        """() => {
          const saveButton = document.querySelector('[data-vitrina-auto-save]');
          const times = Array.from(document.querySelectorAll('[data-vitrina-auto-field="local_time_hhmm"]')).map(node => node.value).filter(Boolean);
          return !!saveButton && !saveButton.disabled && (saveButton.textContent || '').trim() === 'Сохранить' &&
            times.join('/') === '10:00/14:00/18:00/22:00';
        }""",
        timeout=10000,
    )
    page.locator("[data-vitrina-auto-policy-select]").select_option("manual")
    page.wait_for_function(
        """() => {
          const hint = document.querySelector('[data-vitrina-auto-window-hint]');
          const add = document.querySelector('[data-vitrina-auto-add]');
          const firstTime = document.querySelector('[data-vitrina-auto-field="local_time_hhmm"]');
          return !!hint && hint.hidden && !!add && !add.hidden && !!firstTime && !firstTime.disabled;
        }""",
        timeout=5000,
    )

    page.locator("[data-vitrina-auto-add]").click()
    page.wait_for_function(
        "() => Array.from(document.querySelectorAll('[data-vitrina-auto-field=\"local_time_hhmm\"]')).some(node => node.value === '12:00' && !node.disabled)",
        timeout=5000,
    )
    page.locator("[data-vitrina-auto-save]").click()
    page.wait_for_function(
        """() => {
          const saveButton = document.querySelector('[data-vitrina-auto-save]');
          const times = Array.from(document.querySelectorAll('[data-vitrina-auto-field="local_time_hhmm"]')).map(node => node.value).filter(Boolean);
          return !!saveButton && !saveButton.disabled && (saveButton.textContent || '').trim() === 'Сохранить' && times.includes('12:00');
        }""",
        timeout=10000,
    )
    page.locator("[data-vitrina-auto-field=\"local_time_hhmm\"]").last.fill("12:30")
    page.locator("[data-vitrina-auto-save]").click()
    page.wait_for_function(
        """() => {
          const saveButton = document.querySelector('[data-vitrina-auto-save]');
          return !!saveButton && !saveButton.disabled && (saveButton.textContent || '').trim() === 'Сохранить' &&
            Array.from(document.querySelectorAll('[data-vitrina-auto-field="local_time_hhmm"]')).some(node => node.value === '12:30');
        }""",
        timeout=10000,
    )
    return {
        "times": sorted(times),
        "timezone": "Asia/Yekaterinburg",
        "collapsed_by_default": True,
        "controls": {"add": True, "save": True, "reload": False},
        "selector_options": ["Ручные настройки", "Каждые 3 часа", "Каждые 4 часа", "Каждые 6 часов"],
        "runtime_editable": True,
    }


def _check_embedded_operator_dark_layout(page: object, embedded_tab: str) -> dict[str, object]:
    frame = page.frame_locator(f'[data-operator-embed-frame="{embedded_tab}"]')
    frame.locator("body").wait_for(timeout=10000)
    if embedded_tab == "factory-order":
        frame.locator('[data-supply-mode-button="calculations"]').wait_for(timeout=10000)
        frame.locator('[data-supply-mode-button="calculations"]').click()
        frame.locator('[data-supply-section-button="fbs-fulfillment"]').wait_for(timeout=10000)
    elif embedded_tab == "reports":
        frame.locator('[data-report-section-button="wb-finance"]').wait_for(timeout=10000)
        frame.locator('[data-report-section-button="plan"]').click()
        frame.locator('[data-report-section-panel="plan"]').wait_for(timeout=10000)
    else:
        raise AssertionError(f"unsupported embedded operator tab {embedded_tab!r}")
    frame.locator("body").evaluate(
        """(body, embeddedTab) => new Promise((resolve, reject) => {
          const deadline = performance.now() + 1000;
          const waitForSemanticStyle = () => {
            const panel = document.querySelector(`[data-tab-panel="${embeddedTab}"]`);
            const primary = panel ? Array.from(panel.querySelectorAll('.primary-button')).find(node => node.getClientRects().length) : null;
            const border = primary ? getComputedStyle(primary).borderTopColor : '';
            const active = panel ? panel.querySelector('.subsection-button.is-active') : null;
            const activeReady = !!active && getComputedStyle(active).backgroundColor === 'rgb(44, 40, 64)' &&
              getComputedStyle(active).borderTopColor === 'rgb(87, 76, 125)';
            const primaryStyle = primary ? getComputedStyle(primary) : null;
            const primaryReady = (embeddedTab === 'reports' && !primary) ||
              (primaryStyle && (primary.disabled
                ? border === 'rgba(58, 65, 77, 0.7)' && primaryStyle.backgroundColor === 'rgba(31, 34, 42, 0.58)' && primaryStyle.cursor === 'not-allowed'
                : border === 'rgb(185, 165, 255)' && ['rgb(185, 165, 255)', 'rgb(201, 186, 255)'].includes(primaryStyle.backgroundColor) && primaryStyle.color === 'rgb(23, 20, 38)'));
            if (activeReady && primaryReady) {
              resolve();
              return;
            }
            if (performance.now() >= deadline) {
              reject(new Error(`primary action accent style did not stabilize: ${border}`));
              return;
            }
            requestAnimationFrame(waitForSemanticStyle);
          };
          waitForSemanticStyle();
        })""",
        embedded_tab,
    )
    style_probe = """(body, embeddedTab) => {
          const numbers = value => (value.match(/\\d+(?:\\.\\d+)?/g) || []).map(Number);
          const isDark = value => {
            const rgb = numbers(value);
            return rgb.length >= 3 && rgb[0] < 45 && rgb[1] < 50 && rgb[2] < 60;
          };
          const root = document.documentElement;
          const rootStyles = getComputedStyle(root);
          const activePanel = document.querySelector(`[data-tab-panel="${embeddedTab}"]`);
          const visible = selector => activePanel ? Array.from(activePanel.querySelectorAll(selector)).find(node => node.getClientRects().length) : null;
          const block = visible(".block");
          const control = visible("input:not([type='checkbox']), select, .stock-selector-summary");
          const subsectionStrip = activePanel ? activePanel.querySelector(".subsection-strip") : null;
          const activeSubsection = activePanel ? activePanel.querySelector(".subsection-button.is-active") : null;
          const primary = visible(".primary-button");
          const secondary = visible(".secondary-button");
          const card = visible(".dataset-card, .report-card, .plan-report-card, .report-panel .block");
          const tableSurface = visible(".district-table-wrap, .plan-report-table-wrap, .log-viewport");
          const primaryRgb = primary ? numbers(getComputedStyle(primary).backgroundColor) : [];
          const primaryBorderRgb = primary ? numbers(getComputedStyle(primary).borderTopColor) : [];
          const activeSubsectionRgb = activeSubsection ? numbers(getComputedStyle(activeSubsection).backgroundColor) : [];
          const buttonHeights = Array.from(activePanel ? activePanel.querySelectorAll(".action-button") : [])
            .map(node => Math.round(node.getBoundingClientRect().height))
            .filter(Boolean);
          return {
            bodyClass: body.className,
            rootAccent: rootStyles.getPropertyValue("--accent").trim(),
            rootAccentHover: rootStyles.getPropertyValue("--accent-hover").trim(),
            rootAccentActive: rootStyles.getPropertyValue("--accent-active").trim(),
            rootAccentSoft: rootStyles.getPropertyValue("--accent-soft").trim(),
            rootAccentFocus: rootStyles.getPropertyValue("--accent-focus").trim(),
            topTabsHiddenInEmbed: getComputedStyle(document.querySelector(".tab-strip")).display === "none",
            blockBg: block ? getComputedStyle(block).backgroundColor : "",
            cardBg: card ? getComputedStyle(card).backgroundColor : "",
            controlBg: control ? getComputedStyle(control).backgroundColor : "",
            subsectionDisplay: subsectionStrip ? getComputedStyle(subsectionStrip).display : "",
            subsectionBg: subsectionStrip ? getComputedStyle(subsectionStrip).backgroundColor : "",
            activeSubsectionBg: activeSubsection ? getComputedStyle(activeSubsection).backgroundColor : "",
            primaryBg: primary ? getComputedStyle(primary).backgroundColor : "",
            primaryBorder: primary ? getComputedStyle(primary).borderTopColor : "",
            secondaryBg: secondary ? getComputedStyle(secondary).backgroundColor : "",
            tableSurfaceBg: tableSurface ? getComputedStyle(tableSurface).backgroundColor : "",
            blockIsDark: block ? isDark(getComputedStyle(block).backgroundColor) : false,
            cardIsDark: card ? isDark(getComputedStyle(card).backgroundColor) : false,
            controlIsDark: control ? isDark(getComputedStyle(control).backgroundColor) : false,
            primaryDisabled: !!(primary && primary.disabled),
            primaryDisabledStyle: !!primary && primary.disabled && getComputedStyle(primary).backgroundColor === 'rgba(31, 34, 42, 0.58)' &&
              getComputedStyle(primary).borderTopColor === 'rgba(58, 65, 77, 0.7)' && getComputedStyle(primary).cursor === 'not-allowed',
            primaryFilledHighlight: !!primary && ['rgb(185, 165, 255)', 'rgb(201, 186, 255)'].includes(getComputedStyle(primary).backgroundColor) &&
              getComputedStyle(primary).borderTopColor === 'rgb(185, 165, 255)' && getComputedStyle(primary).color === 'rgb(23, 20, 38)',
            primaryIsDark: primaryRgb.length >= 3 && primaryRgb[0] < 45 && primaryRgb[1] < 50 && primaryRgb[2] < 60,
            primaryHasAccentBorder: primaryBorderRgb.length >= 3 && primaryBorderRgb[0] === 139 && primaryBorderRgb[1] === 92 && primaryBorderRgb[2] === 246,
            primaryLooksGreen: primaryRgb.length >= 3 && primaryRgb[1] > primaryRgb[0] && primaryRgb[1] > primaryRgb[2],
            activeSubsectionUsesAccent: activeSubsectionRgb.length >= 3 && activeSubsectionRgb[0] === 44 && activeSubsectionRgb[1] === 40 && activeSubsectionRgb[2] === 64 &&
              !!activeSubsection && getComputedStyle(activeSubsection).borderTopColor === 'rgb(87, 76, 125)' ,
            equalActionButtonHeights: buttonHeights.length === 0 || Math.max(...buttonHeights) - Math.min(...buttonHeights) <= 2,
            buttonHeights,
            staleVitrina2: body.textContent.includes("Витрина 2"),
          };
        }"""
    # Native status can change a button's disabled state during initial mount.
    # Capture the state and its settled colors together rather than checking a
    # previous frame against a later transition.
    for attempt in range(50):
        payload = frame.locator("body").evaluate(style_probe, embedded_tab)
        primary_ready = (payload["primaryDisabledStyle"] if payload["primaryDisabled"]
                         else payload["primaryFilledHighlight"])
        if embedded_tab != "factory-order" or primary_ready:
            break
        page.wait_for_timeout(20)
    for key in ("blockIsDark", "controlIsDark", "equalActionButtonHeights"):
        if not payload.get(key):
            raise AssertionError(f"{embedded_tab} embedded operator dark invariant failed for {key}: {payload}")
    if embedded_tab == "factory-order" and (
        not payload.get("primaryDisabledStyle")
        if payload.get("primaryDisabled") else not payload.get("primaryFilledHighlight")
    ):
        raise AssertionError(f"factory-order primary action must keep the shared enabled/disabled semantic styling, got {payload}")
    if embedded_tab == "reports" and not payload.get("cardIsDark"):
        raise AssertionError(f"reports cards must render dark, got {payload}")
    if embedded_tab == "reports" and not payload.get("activeSubsectionUsesAccent"):
        raise AssertionError(f"reports segmented active state must use violet accent, got {payload}")
    if payload.get("primaryLooksGreen") or payload.get("staleVitrina2"):
        raise AssertionError(f"{embedded_tab} must not use green primary accent or stale label, got {payload}")
    if payload.get("rootAccent") != "#8B5CF6" or payload.get("rootAccentHover") != "#A78BFA" or payload.get("rootAccentActive") != "#7C3AED":
        raise AssertionError(f"{embedded_tab} must use the violet operator accent tokens, got {payload}")
    if payload.get("subsectionDisplay") != "flex":
        raise AssertionError(f"{embedded_tab} subsection selector must remain a horizontal segmented control, got {payload}")
    return payload


def _check_activity_collapsible_block(page: object) -> dict[str, object]:
    page.wait_for_selector("[data-activity-block]", state="attached", timeout=10000)
    collapsed = page.evaluate(
        """() => {
          const panel = document.querySelector('[data-activity-block]');
          const summary = document.querySelector('[data-activity-summary]');
          const disclosure = panel ? panel.querySelector('.activity-disclosure') : null;
          const body = panel ? panel.querySelector('.activity-panel-body') : null;
          const bodyRect = body ? body.getBoundingClientRect() : {width: 0, height: 0};
          const summaryText = summary ? (summary.textContent || '').trim() : '';
          return {
            open: !!(panel && panel.open),
            hidden: !!(panel && panel.hidden) && panel.getClientRects().length === 0,
            titleOnly: summaryText === 'Действия и состояния',
            disclosureVisible: !!(disclosure && disclosure.getBoundingClientRect().width > 0),
            bodyVisible: !!(body && bodyRect.width > 1 && bodyRect.height > 1),
            technicalInHeader: ['ground', 'manual', 'action', 'update summary', 'runtime', 'Grouped manual actions']
              .some((item) => summaryText.includes(item))
          };
        }"""
    )
    if (
        collapsed["open"]
        or not collapsed["hidden"]
        or not collapsed["titleOnly"]
        or collapsed["disclosureVisible"]
        or collapsed["bodyVisible"]
        or collapsed["technicalInHeader"]
    ):
        raise AssertionError(f"activity block must be hidden by default, got {collapsed}")
    page.goto(page.url.split("?")[0] + "?tab=vitrina&diagnostics=1", wait_until="domcontentloaded")
    page.wait_for_function(
        "() => !!(document.querySelector('[data-activity-block]') || {}).open",
        timeout=5000,
    )
    opened = page.evaluate(
        """() => {
          const panel = document.querySelector('[data-activity-block]');
          const body = panel ? panel.querySelector('.activity-panel-body') : null;
          const bodyRect = body ? body.getBoundingClientRect() : {width: 0, height: 0};
          return {
            open: !!(panel && panel.open),
            bodyVisible: !!(body && bodyRect.width > 1 && bodyRect.height > 1),
            sourceStatusButton: ((document.querySelector('[data-source-status-load]') || {}).textContent || '').trim()
          };
        }"""
    )
    if not opened["open"] or not opened["bodyVisible"] or opened["sourceStatusButton"] not in {"Загрузить", "Загрузка…"}:
        raise AssertionError(f"activity block body must open without losing existing content, got {opened}")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    page.wait_for_selector("[data-table-summary-updated]", timeout=20000)
    return {"collapsed": collapsed, "opened": opened}


def _check_load_refresh_action(
    page: object,
    *,
    previous_summary_cards: dict[str, dict[str, str]],
    previous_activity_surface: dict[str, object],
    expect_freshness_change: bool | None,
    expected_final_badge_tone: str | None,
) -> dict[str, object]:
    button = page.locator("[data-load-refresh-button]")
    if button.count() != 1:
        raise AssertionError("load+refresh button must be rendered exactly once")
    previous_freshness_marker = _read_summary_period_marker(page)
    with page.expect_response("**/v1/sheet-vitrina-v1/refresh") as load_response_info:
        button.click()
    load_response = load_response_info.value
    if load_response.request.method != "POST":
        raise AssertionError(f"load+refresh button must use POST /refresh, got {load_response.request.method}")
    page.wait_for_function(
        """() => {
          const progress = document.querySelector('[data-global-progress]');
          const pulse = progress ? progress.querySelector('.top-progress-pulse') : null;
          const rect = progress ? progress.getBoundingClientRect() : {width: 0};
          const pulseStyle = pulse ? getComputedStyle(pulse) : null;
          const trackVisible = Array.from(document.querySelectorAll('.top-progress-track, [data-global-progress-bar]'))
            .some((node) => {
              const style = getComputedStyle(node);
              return style.display !== 'none' && style.visibility !== 'hidden' && node.getBoundingClientRect().width > 0;
            });
	          return !!progress && !!pulse && !progress.hidden && progress.getAttribute('data-progress-state') === 'loading' &&
	            progress.classList.contains('is-loading') && !trackVisible && rect.width <= 32 && !!progress.getAttribute('aria-label') &&
	            pulseStyle.animationName === 'topProgressPulse' && pulseStyle.animationDuration !== '0s';
        }""",
        timeout=5000,
    )
    _wait_for_action_completion(
        page,
        timeout=45000,
        require_enabled_button=True,
    )
    final_lamp = page.evaluate(
        """() => {
          const progress = document.querySelector('[data-global-progress]');
          const lamp = document.querySelector('[data-table-load-status]');
          const dot = lamp ? lamp.querySelector('.table-load-status-dot') : null;
          const lampStyle = lamp ? getComputedStyle(lamp) : null;
          const dotStyle = dot ? getComputedStyle(dot) : null;
          return {
            progressHidden: !!progress && progress.hidden,
            progressLoading: !!progress && progress.classList.contains('is-loading'),
            lampVisible: !!lamp && !lamp.hidden && lamp.getBoundingClientRect().width <= 18,
            lampBorder: lampStyle ? lampStyle.borderTopWidth : '',
            lampBackground: lampStyle ? lampStyle.backgroundColor : '',
            dotBoxShadow: dotStyle ? dotStyle.boxShadow : '',
            dotAnimation: dotStyle ? dotStyle.animationName : ''
          };
        }"""
    )
    if not final_lamp.get("progressHidden") or final_lamp.get("progressLoading"):
        raise AssertionError(f"loading progress must stop after refresh, got {final_lamp}")
    if not final_lamp.get("lampVisible"):
        raise AssertionError(f"final load status must be a compact semantic dot, got {final_lamp}")
    if final_lamp.get("lampBorder") not in {"0px", "0"}:
        raise AssertionError(f"final load status dot must not have an outline, got {final_lamp}")
    if final_lamp.get("dotBoxShadow") != "none" or final_lamp.get("dotAnimation") != "none":
        raise AssertionError(f"final load status dot must be static without extra graphics, got {final_lamp}")
    next_summary_cards = _read_summary_cards(page)
    if expected_final_badge_tone is not None:
        expected_label = _badge_label(expected_final_badge_tone)
        status_card = next_summary_cards.get("status") or {}
        if status_card.get("value") != expected_label:
            raise AssertionError(
                f"status summary must end in truthful {expected_final_badge_tone} state, got {status_card}"
            )
    next_activity_surface = _read_activity_surface(page)
    _assert_page_refresh_card_changed(previous_summary_cards, next_summary_cards, action_name="source refresh")
    next_freshness_marker = _read_summary_period_marker(page)
    freshness_changed = previous_freshness_marker != next_freshness_marker
    if expect_freshness_change is True and not freshness_changed:
        raise AssertionError(
            f"source refresh must advance data freshness in the local fixture, got {previous_freshness_marker} -> {next_freshness_marker}"
        )
    if expect_freshness_change is False and freshness_changed:
        raise AssertionError("source refresh was expected to keep data freshness unchanged")
    if _activity_block_matches(previous_activity_surface["loading"], next_activity_surface["loading"]):
        raise AssertionError(
            f"source refresh must advance loading table/log state, got {previous_activity_surface} -> {next_activity_surface}"
        )
    progress_hidden = page.locator("[data-global-progress]").evaluate("node => node.hidden")
    return {
        "http_status": load_response.status,
        "method": load_response.request.method,
        "page_refresh_before": previous_summary_cards["page_refresh"]["updated_at"],
        "page_refresh_after": next_summary_cards["page_refresh"]["updated_at"],
        "freshness_before": previous_freshness_marker,
        "freshness_after": next_freshness_marker,
        "freshness_changed": freshness_changed,
        "progress_hidden_after": progress_hidden,
        "status_summary": next_summary_cards.get("status", {}),
        "activity_surface": next_activity_surface,
    }


def _read_summary_cards(page: object) -> dict[str, dict[str, str]]:
    _check_updated_timestamp(page)
    legacy_card_count = page.locator(
        "[data-summary-card='page_refresh'], [data-summary-card='status']"
    ).count()
    if legacy_card_count:
        raise AssertionError("updated/status summary must live in the table header, not separate summary cards")
    payload = page.evaluate(
        """() => {
          const node = document.querySelector('[data-table-summary-line]');
          const loadStatusNode = document.querySelector('[data-table-load-status]');
          const updatedNode = node ? node.querySelector('[data-table-summary-updated]') : null;
          const snapshotSummaryNode = document.querySelector('[data-table-snapshot-summary]');
          const trimPrefix = (value, prefix) => {
            const text = String(value || '').trim();
            return text.startsWith(prefix) ? text.slice(prefix.length).trim() : text;
          };
          return {
            hidden: !node || !!node.hidden,
            load_status_hidden: !loadStatusNode || !!loadStatusNode.hidden,
            text: String((node && node.textContent) || '').trim(),
            load_status_text: String((loadStatusNode && loadStatusNode.getAttribute('data-load-status-text')) || '').trim(),
            load_status_title: String((loadStatusNode && loadStatusNode.getAttribute('title')) || '').trim(),
            load_status_visible_text: String((loadStatusNode && loadStatusNode.textContent) || '').trim(),
            load_status_dot_count: loadStatusNode ? loadStatusNode.querySelectorAll('.table-load-status-dot').length : 0,
            updated: trimPrefix(updatedNode ? updatedNode.textContent : '', 'обн:'),
            updated_at: updatedNode ? String(updatedNode.getAttribute('data-table-summary-updated-at') || '').trim() : '',
            snapshot_updated_grouped: !!snapshotSummaryNode && !!node && !!updatedNode && snapshotSummaryNode.contains(node) && node.contains(updatedNode),
            freshness_node_count: document.querySelectorAll('[data-table-summary-freshness], .table-summary-freshness').length,
            separator_count: snapshotSummaryNode ? snapshotSummaryNode.querySelectorAll('.table-summary-separator').length : 0,
            status: String((loadStatusNode && loadStatusNode.getAttribute('data-load-status-text')) || '').trim(),
            status_detail: ''
          };
        }"""
    )
    if payload.get("hidden"):
        raise AssertionError(f"table header summary line must be visible, got {payload}")
    if payload.get("load_status_hidden"):
        raise AssertionError(f"load status must be visible inline with the load button, got {payload}")
    text = str(payload.get("text") or "")
    load_status_text = str(payload.get("load_status_text") or "")
    if (
        "обн:" not in text
        or "свеж:" in text.lower()
        or "Свежесть" in text
        or "Обновлено:" in text
        or "Статус:" in text
        or not payload.get("snapshot_updated_grouped")
        or int(payload.get("freshness_node_count") or 0) != 0
        or int(payload.get("separator_count") or 0) != 0
    ):
        raise AssertionError(f"table header summary must contain one grouped update timestamp without freshness, got {payload}")
    if payload.get("load_status_visible_text") or int(payload.get("load_status_dot_count") or 0) != 1:
        raise AssertionError(f"load status must be an icon-only lamp, got {payload}")
    if not str(payload.get("load_status_title") or "").startswith("Загрузка: "):
        raise AssertionError(f"load status lamp must keep textual status in title/aria, got {payload}")
    if "Статус последней загрузки" in load_status_text or "today_current" in load_status_text or "yesterday_closed" in load_status_text:
        raise AssertionError(f"load status must not expose technical/latest-window wording, got {payload}")
    if text.count("Asia/Yekaterinburg") != 0:
        raise AssertionError(f"table header summary must not show visible timezone, got {text!r}")
    cards = {
        "page_refresh": {
            "label": "Обновлено",
            "value": str(payload.get("updated") or ""),
            "detail": "",
            "updated_at": str(payload.get("updated_at") or ""),
        },
        "status": {
            "label": "Статус",
            "value": str(payload.get("status") or ""),
            "detail": str(payload.get("status_detail") or ""),
            "updated_at": "",
        },
    }
    for required_card_id, required_label in {
        "page_refresh": "Обновлено",
        "status": "Статус",
    }.items():
        card = cards.get(required_card_id)
        if card is None:
            raise AssertionError(f"summary cards must expose {required_card_id!r}, got {cards}")
        if card["label"] != required_label:
            raise AssertionError(f"summary card {required_card_id!r} label mismatch, got {cards}")
    if "freshness" in cards or "rows" in cards:
        raise AssertionError(f"legacy freshness/rows cards must be merged into compact summary strip, got {cards}")
    if "period" in cards:
        raise AssertionError(f"period summary card must not be visible, got {cards}")
    if not cards["page_refresh"]["updated_at"]:
        raise AssertionError(f"page refresh card must expose an exact browser timestamp marker, got {cards['page_refresh']}")
    return cards


def _assert_page_refresh_card_changed(
    previous_summary_cards: dict[str, dict[str, str]],
    next_summary_cards: dict[str, dict[str, str]],
    *,
    action_name: str,
) -> None:
    before = previous_summary_cards["page_refresh"]["updated_at"]
    after = next_summary_cards["page_refresh"]["updated_at"]
    if before == after:
        raise AssertionError(
            f"{action_name} must advance the page refresh marker, got {previous_summary_cards['page_refresh']} -> {next_summary_cards['page_refresh']}"
        )


def _read_summary_period_marker(page: object) -> str:
    marker = page.locator("[data-summary-grid]").evaluate(
        "node => node.getAttribute('data-summary-data-freshness') || node.getAttribute('data-summary-period-detail') || 'unknown'"
    )
    if not marker:
        raise AssertionError("summary grid must keep the non-visible data freshness marker")
    return marker


def _read_activity_surface(page: object, *, allow_empty_log: bool = False) -> dict[str, object]:
    payload = page.evaluate(
        """() => {
          const readLoadingTable = () => {
            const rows = Array.from(document.querySelectorAll('[data-loading-source]')).map(row => ({
              source_key: row.getAttribute('data-loading-source') || '',
              source_group_id: row.getAttribute('data-loading-source-group') || '',
              source: ((row.querySelector('[data-col-id="source"]') || {}).textContent || '').trim(),
              today_status: ((row.querySelector('[data-col-id="today_status"]') || {}).textContent || '').trim(),
              today_reason: ((row.querySelector('[data-col-id="today_reason"]') || {}).textContent || '').trim(),
              yesterday_status: ((row.querySelector('[data-col-id="yesterday_status"]') || {}).textContent || '').trim(),
              yesterday_reason: ((row.querySelector('[data-col-id="yesterday_reason"]') || {}).textContent || '').trim(),
              metrics: ((row.querySelector('[data-col-id="metrics"]') || {}).textContent || '').trim(),
              technical: ((row.querySelector('[data-col-id="technical_endpoint"]') || {}).textContent || '').trim()
            }));
            const headers = Array.from(document.querySelectorAll('[data-loading-table-head] th')).map(node => ({
              id: node.getAttribute('data-col-id') || '',
              label: (node.textContent || '').trim()
            }));
            const groups = Array.from(document.querySelectorAll('[data-loading-group]')).map(node => ({
              group_id: node.getAttribute('data-loading-group') || '',
              text: (node.textContent || '').trim(),
              has_check_button: node.querySelectorAll('[data-check-source-group]').length === 1,
              has_refresh_button: node.querySelectorAll('[data-refresh-source-group]').length === 1,
	              date_value: (node.querySelector('[data-refresh-source-group-date]') || {}).value || '',
	              date_min: (node.querySelector('[data-refresh-source-group-date]') || {}).min || '',
	              date_max: (node.querySelector('[data-refresh-source-group-date]') || {}).max || '',
	              has_session_check: node.querySelectorAll('[data-session-check]').length === 1,
	              has_session_install: node.querySelectorAll('[data-session-install]').length === 1,
	              has_session_recovery_start: node.querySelectorAll('[data-session-recovery-start]').length === 1,
	              has_session_launcher: node.querySelectorAll('[data-session-launcher]').length === 1,
              session_state_in_main: !!node.querySelector('.activity-group-main [data-session-state]'),
              session_state_in_controls: !!node.querySelector('.activity-group-actions [data-session-state]')
            }));
            return {
              source_status_button: ((document.querySelector('[data-source-status-load]') || {}).textContent || '').trim(),
              empty_text: ((document.querySelector('[data-loading-table-empty]') || {}).textContent || '').trim(),
              meta: ((document.querySelector('[data-loading-table-meta]') || {}).textContent || '').trim(),
              subtitle: ((document.querySelector('[data-loading-table-subtitle]') || {}).textContent || '').trim(),
              headers: headers,
              groups: groups,
              rows: rows
            };
          };
          return {
            log: {
              status_label: ((document.querySelector('[data-activity-log-status]') || {}).textContent || '').trim(),
              detail: ((document.querySelector('[data-activity-log-detail]') || {}).textContent || '').trim(),
              body: ((document.querySelector('[data-activity-log-body]') || {}).textContent || '').trim(),
              download_href: (document.querySelector('[data-activity-log-download]') || {}).getAttribute('href') || ''
            },
            loading: readLoadingTable(),
            update_block_present: !!document.querySelector('[data-update-summary-list]')
          };
        }"""
    )
    if (
        not allow_empty_log
        and (not payload["log"]["download_href"] or "job?job_id=" not in payload["log"]["download_href"])
    ):
        raise AssertionError(f"log block must keep a truthful job download path, got {payload}")
    loading_ids = [item["source_key"] for item in payload["loading"]["rows"]]
    if payload.get("update_block_present"):
        raise AssertionError(f"removed update summary block must not be present, got {payload}")
    if not loading_ids and allow_empty_log:
        return payload
    if not loading_ids:
        raise AssertionError(f"loading table must expose source rows, got {payload}")
    group_ids = [item["group_id"] for item in payload["loading"]["groups"]]
    if group_ids != ["wb_api", "webcore_product_capital", "seller_portal_bot", "wb_public_card_bot", "wb_buyer_authenticated", "other_sources"]:
        raise AssertionError(f"loading table must render grouped source headers, got {payload}")
    if not all(item["has_check_button"] and item["has_refresh_button"] for item in payload["loading"]["groups"]):
        raise AssertionError(f"each loading group must expose local check and retry buttons, got {payload}")
    if not all(item["date_value"] for item in payload["loading"]["groups"]):
        raise AssertionError(f"each loading group must expose a default refresh date, got {payload}")
    seller_group = next(item for item in payload["loading"]["groups"] if item["group_id"] == "seller_portal_bot")
    if (
        seller_group["has_session_check"]
        or seller_group["has_session_install"]
        or seller_group["has_session_recovery_start"]
        or seller_group["has_session_launcher"]
        or seller_group["session_state_in_main"]
        or seller_group["session_state_in_controls"]
    ):
        raise AssertionError(f"data monitoring groups must not duplicate session recovery controls, got {payload}")
    public_card_group = next(item for item in payload["loading"]["groups"] if item["group_id"] == "wb_public_card_bot")
    if (
        public_card_group["has_session_check"]
        or public_card_group["has_session_install"]
        or public_card_group["has_session_recovery_start"]
        or public_card_group["has_session_launcher"]
        or public_card_group["session_state_in_main"]
    ):
        raise AssertionError(f"WB public card group must not expose Seller Portal controls, got {payload}")
    header_labels = [item["label"] for item in payload["loading"]["headers"]]
    for expected in ("Источник", "Причина сегодня", "Причина вчера", "Метрики", "Технический endpoint"):
        if expected not in header_labels:
            raise AssertionError(f"loading table missing header {expected!r}, got {payload}")
    return payload


def _check_activity_metrics_preview(page: object) -> dict[str, object]:
    payload = page.evaluate(
        """() => {
          const toggles = Array.from(document.querySelectorAll('[data-loading-metrics-toggle]'));
          const firstToggle = toggles[0] || null;
          const cell = firstToggle ? firstToggle.closest('[data-col-id="metrics"]') : null;
          const list = cell ? cell.querySelector('.activity-metric-list') : null;
          const beforeRect = list ? list.getBoundingClientRect() : {height: 0};
          const beforeText = list ? (list.textContent || '').trim() : '';
          const beforeClass = list ? (list.getAttribute('class') || '') : '';
          return {
            toggleCount: toggles.length,
            buttonText: firstToggle ? (firstToggle.textContent || '').trim() : '',
            beforeHeight: Math.round(beforeRect.height),
            beforeText,
            beforeClass,
            title: list ? (list.getAttribute('title') || '') : ''
          };
        }"""
    )
    if int(payload["toggleCount"]) < 1:
        raise AssertionError(f"loading table must expose compact metrics disclosure for long source lists, got {payload}")
    if not str(payload["buttonText"]).startswith("Показать все"):
        raise AssertionError(f"collapsed metric list must show explicit expand action, got {payload}")
    if "is-expanded" in str(payload["beforeClass"]) or int(payload["beforeHeight"]) > 48:
        raise AssertionError(f"collapsed metric list must stay compact, got {payload}")
    if not payload["title"] or "," not in str(payload["title"]):
        raise AssertionError(f"collapsed metric list must keep the full list in title, got {payload}")
    page.locator("[data-loading-metrics-toggle]").first.click()
    expanded = page.evaluate(
        """() => {
          const list = document.querySelector('.activity-metric-list.is-expanded');
          const toggle = document.querySelector('[data-loading-metrics-toggle]');
          const rect = list ? list.getBoundingClientRect() : {height: 0};
          return {
            expanded: !!list,
            text: list ? (list.textContent || '').trim() : '',
            buttonText: toggle ? (toggle.textContent || '').trim() : '',
            height: Math.round(rect.height)
          };
        }"""
    )
    if not expanded["expanded"] or expanded["buttonText"] != "Скрыть" or int(expanded["height"]) < int(payload["beforeHeight"]):
        raise AssertionError(f"expanded metric list must reveal full list and collapse action, got before={payload}, after={expanded}")
    page.locator("[data-loading-metrics-toggle]").first.click()
    return {"collapsed": payload, "expanded": expanded}


def _wait_for_action_completion(
    page: object,
    *,
    timeout: int,
    require_enabled_button: bool = False,
) -> None:
    conditions = ["!!progress", "progress.hidden"]
    if require_enabled_button:
        conditions.append("!!button")
        conditions.append("!button.disabled")
    page.wait_for_function(
        f"""() => {{
          const progress = document.querySelector('[data-global-progress]');
          const button = document.querySelector('[data-load-refresh-button]');
          return {' && '.join(conditions)};
        }}""",
        timeout=timeout,
    )


def _badge_label(tone: str | None) -> str | None:
    mapping = {
        "success": "успешно",
        "warning": "предупреждение",
        "error": "ошибка",
    }
    if tone is None:
        return None
    return mapping[tone]


def _activity_block_matches(previous_block: dict[str, object], next_block: dict[str, object]) -> bool:
    return (
        previous_block.get("meta") == next_block.get("meta")
        and previous_block.get("subtitle") == next_block.get("subtitle")
        and (
            previous_block.get("items") == next_block.get("items")
            or previous_block.get("rows") == next_block.get("rows")
        )
    )


def _measure_compact_widths(page: object, *, strict: bool) -> dict[str, int]:
    widths = page.locator("[data-table-head] th").evaluate_all(
        """nodes => Object.fromEntries(nodes.map(node => [
          node.getAttribute('data-col-id'),
          Math.round(node.getBoundingClientRect().width)
        ]).filter(item => item[0]))"""
    )
    required = {
        # The canonical cost label is intentionally explicit and reserves room
        # for its keyboard-accessible policy control without widening the
        # sticky column beyond one compact 180 px slot.
        "metric_label": 180,
        "section": 118,
    }
    for hidden_id in ("row_order", "scope_kind", "scope_key", "scope_label", "group", "nm_id", "metric_key", "row_last_updated_at"):
        if hidden_id in widths:
            raise AssertionError(f"{hidden_id} must be hidden from main table render, got {widths}")
    for column_id, max_width in required.items():
        if int(widths.get(column_id, 0)) <= 0:
            raise AssertionError(f"missing width measurement for {column_id!r}: {widths}")
        if strict and int(widths[column_id]) > max_width:
            raise AssertionError(f"{column_id} must stay compact in browser render, got {widths}")
    for column_id in [key for key in widths if key.startswith("date:")]:
        if strict and int(widths[column_id]) > 94:
            raise AssertionError(f"date column must stay narrow in browser render, got {widths}")
    first_visible = next((key for key in widths if key != "header"), "")
    if first_visible != "metric_label":
        raise AssertionError(f"metric_label must be the first visible column, got {widths}")
    return {
        "metric_label": int(widths["metric_label"]),
        "section": int(widths["section"]),
        "date": int(next(widths[key] for key in widths if key.startswith("date:"))),
    }


def _check_wb_contour_metric_label(page: object) -> dict[str, object]:
    layout = page.evaluate(
        """(expectedLabel) => {
          const keys = ['total_own_capital_WB_qty', 'own_capital_WB_qty'];
          const result = {};
          keys.forEach((metricKey) => {
            const cells = Array.from(document.querySelectorAll(
              'td[data-col-id="metric_label"][data-metric-key="' + metricKey + '"]'
            ));
            result[metricKey] = cells.map((cell) => {
              const label = cell.querySelector('.metric-label-text');
              const cellRect = cell.getBoundingClientRect();
              const labelRect = label ? label.getBoundingClientRect() : {left: 0, right: 0, width: 0};
              const style = getComputedStyle(cell);
              const rightInset = Number.parseFloat(style.paddingRight || '0');
              return {
                text: label ? (label.textContent || '').trim() : '',
                cellClientWidth: Math.round(cell.clientWidth),
                cellScrollWidth: Math.round(cell.scrollWidth),
                labelWidth: Math.round(labelRect.width),
                labelLeft: Math.round(labelRect.left),
                labelRight: Math.round(labelRect.right),
                contentRight: Math.round(cellRect.right - rightInset),
                fits: !!label
                  && (label.textContent || '').trim() === expectedLabel
                  && cell.scrollWidth <= cell.clientWidth + 1
                  && labelRect.left >= cellRect.left - 1
                  && labelRect.right <= cellRect.right - rightInset + 1
              };
            });
          });
          const oldLabelCount = Array.from(document.querySelectorAll(
            'td[data-col-id="metric_label"] .metric-label-text, .metrics-config-label'
          )).filter((node) => (node.textContent || '').trim() === 'Склад WB: Количество, шт').length;
          const config = Object.fromEntries(keys.map((metricKey) => {
            const rows = Array.from(document.querySelectorAll(
              '[data-total-metric-key="' + metricKey + '"] .metrics-config-label,'
              + '[data-sku-metric-key="' + metricKey + '"] .metrics-config-label'
            ));
            return [metricKey, rows.map((node) => (node.textContent || '').trim())];
          }));
          return {result, config, oldLabelCount};
        }""",
        WB_CONTOUR_METRIC_LABEL,
    )
    for metric_key in ("total_own_capital_WB_qty", "own_capital_WB_qty"):
        rows = layout["result"].get(metric_key) or []
        if not rows or not all(bool(item.get("fits")) for item in rows):
            raise AssertionError(
                f"{metric_key} must render the exact WB contour label without overflow, got {rows}"
            )
        config_labels = layout["config"].get(metric_key) or []
        if config_labels != [WB_CONTOUR_METRIC_LABEL]:
            raise AssertionError(
                f"{metric_key} must keep the exact label in its scope catalog, got {config_labels}"
            )
    if int(layout["oldLabelCount"]) != 0:
        raise AssertionError(f"legacy ambiguous WB quantity label remains visible: {layout}")
    return layout


def _check_sticky_section_offsets(page: object) -> dict[str, object]:
    payload = page.evaluate(
        """() => {
          const ids = ['metric_label', 'section'];
          const headers = Object.fromEntries(ids.map((id) => {
            const node = document.querySelector('[data-table-head] th[data-col-id="' + id + '"]');
            const style = node ? getComputedStyle(node) : null;
            return [id, {
              exists: !!node,
              position: style ? style.position : '',
              left: style ? Math.round(parseFloat(style.left || '0')) : -1,
              zIndex: style ? Number(style.zIndex || 0) : 0,
              background: style ? style.backgroundColor : ''
            }];
          }));
          const firstRow = document.querySelector('[data-table-body] tr:not(.group-row):not(.sku-separator-row)');
	          const scroll = document.querySelector('[data-table-scroll]');
	          if (scroll) {
	            scroll.scrollLeft = Math.min(420, Math.max(0, scroll.scrollWidth - scroll.clientWidth));
	          }
	          const metricCell = firstRow ? firstRow.querySelector('td[data-col-id="metric_label"]') : null;
	          const sectionCell = firstRow ? firstRow.querySelector('td[data-col-id="section"]') : null;
	          const metricRect = metricCell ? metricCell.getBoundingClientRect() : {left: 0, right: 0, width: 0};
	          const sectionRect = sectionCell ? sectionCell.getBoundingClientRect() : {left: 0, right: 0, width: 0};
	          const sectionCellStyle = sectionCell ? getComputedStyle(sectionCell) : null;
	          const sectionBadge = sectionCell ? sectionCell.querySelector('.cell-badge') : null;
	          const sectionBadgeRect = sectionBadge ? sectionBadge.getBoundingClientRect() : {left: 0};
          const dateHeader = document.querySelector('[data-table-head] th[data-col-id^="date:"]');
          const dateHeaderStyle = dateHeader ? getComputedStyle(dateHeader) : null;
          return {
            headers,
            hiddenObjectHeaderCount: document.querySelectorAll('[data-table-head] th[data-col-id="scope_label"]').length,
	            sectionCell: {
	              exists: !!sectionCell,
	              position: sectionCellStyle ? sectionCellStyle.position : '',
	              left: sectionCellStyle ? Math.round(parseFloat(sectionCellStyle.left || '0')) : -1,
	              zIndex: sectionCellStyle ? Number(sectionCellStyle.zIndex || 0) : 0,
	              background: sectionCellStyle ? sectionCellStyle.backgroundColor : '',
	              textAlign: sectionCellStyle ? sectionCellStyle.textAlign : '',
	              rectLeft: Math.round(sectionRect.left),
	              rectRight: Math.round(sectionRect.right),
	              rectWidth: Math.round(sectionRect.width),
	              badgeOffsetLeft: Math.round(sectionBadgeRect.left - sectionRect.left)
	            },
	            metricCell: {
	              exists: !!metricCell,
	              rectLeft: Math.round(metricRect.left),
	              rectRight: Math.round(metricRect.right),
	              rectWidth: Math.round(metricRect.width)
	            },
	            dateHeaderZIndex: dateHeaderStyle ? Number(dateHeaderStyle.zIndex || 0) : 0
	          };
	        }"""
    )
    headers = payload["headers"]
    if int(payload["hiddenObjectHeaderCount"]) != 0:
        raise AssertionError(f"object column must not render as a visible header, got {payload}")
    for column_id in ("metric_label", "section"):
        header = headers[column_id]
        if not header["exists"] or header["position"] != "sticky":
            raise AssertionError(f"{column_id} header must be sticky, got {payload}")
    if not payload["sectionCell"]["exists"] or payload["sectionCell"]["position"] != "sticky":
        raise AssertionError(f"section body cells must be sticky, got {payload}")
    if int(headers["metric_label"]["left"]) != 0 or int(headers["section"]["left"]) <= int(headers["metric_label"]["left"]):
        raise AssertionError(f"metric must be the first sticky column and section must follow it, got {payload}")
    if int(headers["section"]["zIndex"]) <= int(payload["dateHeaderZIndex"]):
        raise AssertionError(f"section sticky header must render above date headers, got {payload}")
    if not payload["metricCell"]["exists"]:
        raise AssertionError(f"metric body cells must be visible for sticky overlap check, got {payload}")
    if int(payload["sectionCell"]["rectLeft"]) < int(payload["metricCell"]["rectRight"]) - 1:
        raise AssertionError(f"section sticky column overlaps metric column after horizontal scroll, got {payload}")
    if abs(int(payload["sectionCell"]["rectWidth"]) - 96) > 22 or int(payload["metricCell"]["rectWidth"]) < 120:
        raise AssertionError(f"sticky body column widths must stay stable, got {payload}")
    if payload["sectionCell"]["textAlign"] != "left" or int(payload["sectionCell"]["badgeOffsetLeft"]) > 14:
        raise AssertionError(f"section cell content must be left-aligned, got {payload}")
    if payload["sectionCell"]["background"] == "rgba(0, 0, 0, 0)":
        raise AssertionError(f"section sticky cell must have opaque background, got {payload}")
    return payload


def _check_percent_formatting(page: object, *, expected_rows: dict[str, str] | None) -> dict[str, str]:
    percent_rows = page.locator("[data-table-body] tr").evaluate_all(
        """rows => rows
	          .map(row => {
	            const valueNodes = Array.from(row.querySelectorAll('td[data-col-id^="date:"]'));
	            if (!valueNodes.length) {
	              return null;
	            }
	            const valueNode = valueNodes.slice().reverse().find((node) => ((node.getAttribute('title') || node.textContent || '').trim()) !== '—') || valueNodes[valueNodes.length - 1];
	            return {
	              metric_key: (valueNode.getAttribute('data-metric-key') || '').trim(),
	              value: (valueNode.getAttribute('title') || valueNode.textContent || '').trim()
            };
	          })
	          .filter(Boolean)
	          .filter(item => item.metric_key === 'avg_addToCartConversion')"""
    )
    if len(percent_rows) < 2:
        raise AssertionError(f"percent metric rows must be visible in browser smoke, got {percent_rows}")
    first_value = str(percent_rows[0]["value"])
    second_value = str(percent_rows[1]["value"])
    if expected_rows is not None:
        if first_value != expected_rows["avg_addToCartConversion#1"] or second_value != expected_rows["avg_addToCartConversion#2"]:
            raise AssertionError(f"fractional percent rows must render as scaled percents, got {percent_rows}")
    return {
        "first": first_value,
        "second": second_value,
    }


def _check_cost_policy_help_absent(page: object) -> dict[str, object]:
    _set_metric_display_status(
        page,
        scope_id="total",
        metric_key="total_our_wb_unit_cost_rub",
        status="shown",
    )
    page.wait_for_timeout(150)
    state = page.evaluate(
        """() => {
          const keys = ['our_wb_unit_cost_rub', 'total_our_wb_unit_cost_rub'];
          const focusableSelector = 'button, a[href], input, select, textarea, [tabindex]';
          const rows = Object.fromEntries(keys.map((metricKey) => {
            const cells = Array.from(document.querySelectorAll(
              'td[data-col-id="metric_label"][data-metric-key="' + metricKey + '"]'
            ));
            return [metricKey, {
              count: cells.length,
              labels: cells.map((cell) => (cell.textContent || '').trim()),
              questionMarkCount: cells.reduce(
                (count, cell) => count + ((cell.textContent || '').match(/[?]/g) || []).length,
                0
              ),
              focusableCount: cells.reduce(
                (count, cell) => count + cell.querySelectorAll(focusableSelector).length,
                0
              ),
              tooltipRoleCount: cells.reduce(
                (count, cell) => count + cell.querySelectorAll('[role="tooltip"]').length,
                0
              )
            }];
          }));
          return {
            rows,
            legacyWrapCount: document.querySelectorAll('.metric-cost-policy-wrap').length,
            legacyAnchorCount: document.querySelectorAll('.metric-cost-policy-anchor').length,
            legacyTooltipCount: document.querySelectorAll('.metric-cost-policy-tooltip').length,
            policyTextPresent: (document.body.textContent || '').includes('ретроспективная управленческая проекция себестоимости')
          };
        }"""
    )
    for metric_key in ("our_wb_unit_cost_rub", "total_our_wb_unit_cost_rub"):
        row_state = state["rows"].get(metric_key) or {}
        if (
            int(row_state.get("count") or 0) < 1
            or int(row_state.get("questionMarkCount") or 0) != 0
            or int(row_state.get("focusableCount") or 0) != 0
            or int(row_state.get("tooltipRoleCount") or 0) != 0
        ):
            raise AssertionError(f"cost metric help UI must be absent for {metric_key}, got {state}")
    if (
        state["legacyWrapCount"]
        or state["legacyAnchorCount"]
        or state["legacyTooltipCount"]
        or state["policyTextPresent"]
    ):
        raise AssertionError(f"cost policy help markup and copy must be removed, got {state}")
    return state


def _check_right_edge_spacer(page: object) -> dict[str, object]:
    spacer = page.evaluate(
        """() => {
          const headers = Array.from(document.querySelectorAll('[data-table-head] th'));
          const lastHeader = headers[headers.length - 1];
          const previousHeader = headers[headers.length - 2];
          return {
            headerCount: headers.length,
            lastHeaderIsSpacer: !!lastHeader && lastHeader.hasAttribute('data-table-spacer-cell'),
            spacerWidth: lastHeader ? Math.round(lastHeader.getBoundingClientRect().width) : 0,
            previousHeaderId: previousHeader ? (previousHeader.getAttribute('data-col-id') || '') : ''
          };
        }"""
    )
    if not spacer["lastHeaderIsSpacer"] or int(spacer["spacerWidth"]) < 20:
        raise AssertionError(f"table must keep a visible right-edge spacer after the last data column, got {spacer}")
    if not str(spacer["previousHeaderId"]).startswith("date:"):
        raise AssertionError(f"last useful column before the spacer must stay a real date column, got {spacer}")
    return spacer


def _check_static_group_labels(page: object) -> dict[str, object]:
    setup = page.evaluate(
        """() => {
          const scroll = document.querySelector('[data-table-scroll]');
          const rows = Array.from(document.querySelectorAll('[data-table-body] tr.group-row'));
          const labels = rows.map(row => ((row.querySelector('.group-row-label') || {}).textContent || '').trim());
          if (!scroll || rows.length < 2) {
            return {ready: false, labels, reason: 'missing scroll or group rows'};
          }
          const previousHeight = scroll.style.height || '';
          const previousMaxHeight = scroll.style.maxHeight || '';
          scroll.style.height = '120px';
          scroll.style.maxHeight = '120px';
          const targetIndex = Math.min(1, rows.length - 1);
          const target = rows[targetIndex];
          const maxScrollTop = Math.max(0, scroll.scrollHeight - scroll.clientHeight);
          scroll.scrollTop = Math.min(maxScrollTop, Math.max(0, target.offsetTop + 20));
          scroll.dispatchEvent(new Event('scroll', {bubbles: true}));
          return {
            ready: true,
            labels,
            targetIndex,
            scrollTop: scroll.scrollTop,
            maxScrollTop,
            previousHeight,
            previousMaxHeight
          };
        }"""
    )
    page.wait_for_timeout(150)
    payload = page.evaluate(
        """(setup) => {
          const scroll = document.querySelector('[data-table-scroll]');
          const rows = Array.from(document.querySelectorAll('[data-table-body] tr.group-row'));
          const target = rows[setup.targetIndex || 0];
          const cell = target ? target.querySelector('td') : null;
          const label = target ? target.querySelector('.group-row-label') : null;
          const totalGroup = rows.find(row => ((row.querySelector('.group-row-label') || {}).textContent || '').trim() === 'ИТОГО');
          const productGroup = rows.find(row => ((row.querySelector('.group-row-label') || {}).textContent || '').trim() && ((row.querySelector('.group-row-label') || {}).textContent || '').trim() !== 'ИТОГО');
          const totalDataRow = totalGroup ? totalGroup.nextElementSibling : null;
          const productDataRow = productGroup ? productGroup.nextElementSibling : null;
          const totalFirstCell = totalDataRow ? totalDataRow.querySelector('td') : null;
          const productFirstCell = productDataRow ? productDataRow.querySelector('td') : null;
          const header = document.querySelector('[data-table-head] th');
          const table = scroll ? scroll.querySelector('table') : null;
          const scrollRect = scroll ? scroll.getBoundingClientRect() : {left: 0, right: 0, width: 0};
          const labelRect = label ? label.getBoundingClientRect() : {top: 0, bottom: 0, left: 0, width: 0};
          const cellRect = cell ? cell.getBoundingClientRect() : {left: 0, right: 0, width: 0};
          const tableRect = table ? table.getBoundingClientRect() : {width: 0};
          const headerRect = header ? header.getBoundingClientRect() : {bottom: 0};
          const totalRowRect = totalDataRow ? totalDataRow.getBoundingClientRect() : {height: 0};
          const productRowRect = productDataRow ? productDataRow.getBoundingClientRect() : {height: 0};
          const scrollClientWidth = scroll ? scroll.clientWidth : 0;
          const visibleBandLeft = Math.max(cellRect.left, scrollRect.left);
          const visibleBandRight = Math.min(cellRect.right, scrollRect.right);
          const rowClassNames = rows.map(row => row.className || '');
          const rowInlineStyles = rows.map(row => row.getAttribute('style') || '');
          const cellClassNames = rows.map(row => ((row.querySelector('td') || {}).className || ''));
          const cellInlineStyles = rows.map(row => ((row.querySelector('td') || {}).getAttribute ? (row.querySelector('td').getAttribute('style') || '') : ''));
          const cellStyle = cell ? getComputedStyle(cell) : {
            backgroundColor: '',
            pointerEvents: '',
            position: '',
            top: ''
          };
          const labelStyle = label ? getComputedStyle(label) : {backgroundColor: ''};
          const totalCellStyle = totalFirstCell ? getComputedStyle(totalFirstCell) : {paddingTop: '', paddingBottom: '', lineHeight: ''};
          const productCellStyle = productFirstCell ? getComputedStyle(productFirstCell) : {paddingTop: '', paddingBottom: '', lineHeight: ''};
          return {
            ...setup,
            targetLabel: label ? (label.textContent || '').trim() : '',
            labelTop: Math.round(labelRect.top),
            labelBottom: Math.round(labelRect.bottom),
            labelLeft: Math.round(labelRect.left),
            headerBottom: Math.round(headerRect.bottom),
            labelWidth: Math.round(labelRect.width),
            cellWidth: Math.round(cellRect.width),
            cellLeft: Math.round(cellRect.left),
            cellRight: Math.round(cellRect.right),
            tableWidth: Math.round(tableRect.width),
            scrollClientWidth: Math.round(scrollClientWidth),
            scrollLeftEdge: Math.round(scrollRect.left),
            visibleBandWidth: Math.max(0, Math.round(visibleBandRight - visibleBandLeft)),
            cellBackground: cellStyle.backgroundColor,
            labelBackground: labelStyle.backgroundColor,
            cellPosition: cellStyle.position,
            cellTop: cellStyle.top,
            pointerEvents: cellStyle.pointerEvents,
            coversVisibleScrollWidth: Math.max(0, visibleBandRight - visibleBandLeft) >= Math.max(0, scrollClientWidth - 2),
            coversTableWidth: cellRect.width >= Math.max(0, tableRect.width - 2),
            forbiddenRowClass: rowClassNames.some(value => /sticky|fixed/i.test(value)),
            forbiddenCellClass: cellClassNames.some(value => /sticky|fixed/i.test(value)),
            forbiddenRowInlineStyle: rowInlineStyles.some(value => /position\\s*:\\s*(sticky|fixed)/i.test(value)),
            forbiddenCellInlineStyle: cellInlineStyles.some(value => /position\\s*:\\s*(sticky|fixed)/i.test(value)),
            totalDataRowClass: totalDataRow ? (totalDataRow.className || '') : '',
            productDataRowClass: productDataRow ? (productDataRow.className || '') : '',
            totalDataRowHeight: Math.round(totalRowRect.height),
            productDataRowHeight: Math.round(productRowRect.height),
            totalDataRowPaddingTop: totalCellStyle.paddingTop,
            totalDataRowPaddingBottom: totalCellStyle.paddingBottom,
            totalDataRowLineHeight: totalCellStyle.lineHeight,
            productDataRowPaddingTop: productCellStyle.paddingTop,
            productDataRowPaddingBottom: productCellStyle.paddingBottom,
            productDataRowLineHeight: productCellStyle.lineHeight
          };
        }""",
        setup,
    )
    page.evaluate(
        """(setup) => {
          const scroll = document.querySelector('[data-table-scroll]');
          if (!scroll) {
            return;
          }
          scroll.scrollTop = 0;
          scroll.style.height = setup.previousHeight || '';
          scroll.style.maxHeight = setup.previousMaxHeight || '';
        }""",
        setup,
    )
    if not payload.get("ready"):
        return {
            "skipped": "main table now follows metric scope-list order; section/group stays in data columns",
            "labels": payload.get("labels") or [],
            "reason": payload.get("reason") or "",
        }
    labels = [str(item) for item in payload.get("labels") or []]
    if "ИТОГО" not in labels or len([item for item in labels if item and item != "ИТОГО"]) < 1:
        raise AssertionError(f"table must render total and product group labels, got {payload}")
    expected_handoff_label = labels[int(payload["targetIndex"])]
    if payload["targetLabel"] != expected_handoff_label or payload["targetLabel"] == labels[0]:
        raise AssertionError(f"group band target mismatch while scrolling, got {payload}")
    if payload["cellPosition"] in {"sticky", "fixed"}:
        raise AssertionError(f"group rows must scroll as normal rows, got {payload}")
    if payload["forbiddenRowClass"] or payload["forbiddenCellClass"]:
        raise AssertionError(f"group rows must not expose sticky/fixed classes, got {payload}")
    if payload["forbiddenRowInlineStyle"] or payload["forbiddenCellInlineStyle"]:
        raise AssertionError(f"group rows must not expose sticky/fixed inline styles, got {payload}")
    if payload["labelTop"] >= payload["headerBottom"] - 4:
        raise AssertionError(f"group label must scroll away instead of sticking below the table header, got {payload}")
    if payload["cellBackground"] == "rgba(0, 0, 0, 0)":
        raise AssertionError(f"group band must keep its own full-width gray background, got {payload}")
    if payload["labelBackground"] != "rgba(0, 0, 0, 0)" or int(payload["labelWidth"]) <= 0:
        raise AssertionError(f"group label must remain left text on the band, got {payload}")
    if not payload["coversVisibleScrollWidth"] or not payload["coversTableWidth"]:
        raise AssertionError(f"group band must cover the visible scroll area and table width, got {payload}")
    if payload["labelLeft"] < payload["scrollLeftEdge"] - 2 or payload["labelLeft"] > payload["scrollLeftEdge"] + 24:
        raise AssertionError(f"group label must stay aligned to the left edge of the band, got {payload}")
    if payload["totalDataRowClass"] != payload["productDataRowClass"]:
        raise AssertionError(f"TOTAL first data row must use the same row class contract as regular data rows, got {payload}")
    if payload["totalDataRowPaddingTop"] != payload["productDataRowPaddingTop"]:
        raise AssertionError(f"TOTAL first data row must keep normal top padding, got {payload}")
    if payload["totalDataRowPaddingBottom"] != payload["productDataRowPaddingBottom"]:
        raise AssertionError(f"TOTAL first data row must keep normal bottom padding, got {payload}")
    if payload["totalDataRowLineHeight"] != payload["productDataRowLineHeight"]:
        raise AssertionError(f"TOTAL first data row must keep normal line-height, got {payload}")
    if int(payload["totalDataRowHeight"]) < int(payload["productDataRowHeight"]) - 1:
        raise AssertionError(f"TOTAL first data row must not be visually compressed, got {payload}")
    return payload


def _check_sku_separators(page: object) -> dict[str, object]:
    state = page.evaluate(
        """() => {
          const separators = Array.from(document.querySelectorAll('.sku-separator-row'));
          const heights = separators.map((row) => Math.round(row.getBoundingClientRect().height));
          const labels = separators.map((row) => ((row.querySelector('.sku-separator-label') || {}).textContent || '').trim()).filter(Boolean);
          const first = separators[0] || null;
          const firstLabel = first ? first.querySelector('.sku-separator-label') : null;
          const ordinaryMetricLabel = document.querySelector('tr[data-row-kind="total"] .metric-label-text, tr[data-row-kind="sku"] .metric-label-text');
          const separatorFontSize = firstLabel ? parseFloat(getComputedStyle(firstLabel).fontSize) : 0;
          const ordinaryMetricFontSize = ordinaryMetricLabel ? parseFloat(getComputedStyle(ordinaryMetricLabel).fontSize) : 0;
          const separatorLineHeight = firstLabel ? parseFloat(getComputedStyle(firstLabel).lineHeight) : 0;
          const previousKind = first && first.previousElementSibling ? first.previousElementSibling.getAttribute('data-row-kind') : '';
          const nextKind = first && first.nextElementSibling ? first.nextElementSibling.getAttribute('data-row-kind') : '';
          const skuSkuSeparatorCount = separators.filter((row) =>
            row.previousElementSibling &&
            row.nextElementSibling &&
            row.previousElementSibling.getAttribute('data-row-kind') === 'sku' &&
            row.nextElementSibling.getAttribute('data-row-kind') === 'sku' &&
            row.previousElementSibling.getAttribute('data-row-scope-label') !== row.nextElementSibling.getAttribute('data-row-scope-label')
          ).length;
          return {
            count: separators.length,
            minHeight: heights.length ? Math.min(...heights) : 0,
            labels,
            labeledCount: labels.length,
            firstLabel: labels[0] || '',
            separatorFontSize,
            ordinaryMetricFontSize,
            fontRatio: ordinaryMetricFontSize > 0 ? separatorFontSize / ordinaryMetricFontSize : 0,
            separatorLineHeight,
            firstBoundary: previousKind + '->' + nextKind,
            skuSkuSeparatorCount
          };
        }"""
    )
    if (
        int(state["count"]) <= 0
        or float(state["ordinaryMetricFontSize"]) <= 0
        or abs(float(state["separatorFontSize"]) - 2 * float(state["ordinaryMetricFontSize"])) > 0.01
        or abs(float(state["fontRatio"]) - 2.0) > 0.001
        or float(state["minHeight"]) + 0.5 < float(state["separatorLineHeight"])
        or state["firstBoundary"] != "total->sku"
        or int(state["labeledCount"]) != int(state["count"])
        or not state["firstLabel"]
    ):
        raise AssertionError(f"table must render labeled object separator rows from total to SKU and between SKU blocks, got {state}")
    sticky_state = page.evaluate(
        """() => {
          const scroll = document.querySelector('[data-table-scroll]');
          const metricHeader = document.querySelector('[data-table-head] th[data-col-id="metric_label"]');
          const separator = document.querySelector('.sku-separator-row');
          const label = separator ? separator.querySelector('.sku-separator-label') : null;
          if (!scroll || !metricHeader || !separator || !label) {
            return {ok: false, reason: 'missing nodes'};
          }
          const previousWidth = scroll.style.width || '';
          scroll.style.maxHeight = '180px';
          scroll.style.width = '420px';
          const headHeight = document.querySelector('[data-table-head]') ? document.querySelector('[data-table-head]').getBoundingClientRect().height : 0;
          scroll.scrollTop = Math.max(0, separator.offsetTop - headHeight - 4);
          scroll.scrollLeft = 0;
          scroll.dispatchEvent(new Event('scroll'));
          const metricBefore = metricHeader.getBoundingClientRect();
          const labelBefore = label.getBoundingClientRect();
          const beforeLeft = Math.round(labelBefore.left);
          const maxScrollLeft = Math.max(0, scroll.scrollWidth - scroll.clientWidth);
          scroll.scrollLeft = maxScrollLeft;
          scroll.dispatchEvent(new Event('scroll'));
          const metricAfter = metricHeader.getBoundingClientRect();
          const labelAfter = label.getBoundingClientRect();
          const originalText = label.textContent || '';
          const originalTitle = label.getAttribute('title') || '';
          label.textContent = 'SKU ' + 'длинное название '.repeat(12).trim();
          label.title = label.textContent;
          const longStyles = getComputedStyle(label);
          const longLineHeight = parseFloat(longStyles.lineHeight) || 0;
          const longPaddingTop = parseFloat(longStyles.paddingTop) || 0;
          const longPaddingBottom = parseFloat(longStyles.paddingBottom) || 0;
          const longClientWidth = label.clientWidth;
          const longScrollWidth = label.scrollWidth;
          const longClientHeight = label.clientHeight;
          const longScrollHeight = label.scrollHeight;
          const longRowHeight = separator.getBoundingClientRect().height;
          const longLineCount = longLineHeight > 0
            ? Math.round((longClientHeight - longPaddingTop - longPaddingBottom) / longLineHeight)
            : 0;
          const longRect = label.getBoundingClientRect();
          const nextRect = separator.nextElementSibling
            ? separator.nextElementSibling.getBoundingClientRect()
            : null;
          const longRowBottom = separator.getBoundingClientRect().bottom;
          const longTitle = label.getAttribute('title') || '';
          label.textContent = originalText;
          label.title = originalTitle;
          scroll.style.maxHeight = '';
          scroll.style.width = previousWidth;
          return {
            ok: true,
            maxScrollLeft: Math.round(maxScrollLeft),
            beforeLeft,
            afterLeft: Math.round(labelAfter.left),
            afterRight: Math.round(labelAfter.right),
            metricLeft: Math.round(metricAfter.left),
            metricRight: Math.round(metricAfter.right),
            labelWidth: Math.round(labelAfter.width),
            metricWidth: Math.round(metricAfter.width),
            longClientWidth: Math.round(longClientWidth),
            longScrollWidth: Math.round(longScrollWidth),
            longClientHeight: Math.round(longClientHeight),
            longScrollHeight: Math.round(longScrollHeight),
            longRowHeight: Math.round(longRowHeight),
            longLineCount,
            longRight: Math.round(longRect.right),
            nextTop: nextRect ? Math.round(nextRect.top) : 0,
            rowBottom: Math.round(longRowBottom),
            longTitle,
            longOverflow: longStyles.overflow,
            longOverflowWrap: longStyles.overflowWrap,
            longTextOverflow: longStyles.textOverflow,
            longWhiteSpace: longStyles.whiteSpace,
            stickyPosition: getComputedStyle(label).position,
            beforeMetricLeft: Math.round(metricBefore.left)
          };
        }"""
    )
    if (
        not sticky_state.get("ok")
        or int(sticky_state["maxScrollLeft"]) <= 0
        or sticky_state["stickyPosition"] != "sticky"
        or abs(int(sticky_state["beforeLeft"]) - int(sticky_state["afterLeft"])) > 2
        or int(sticky_state["afterLeft"]) < int(sticky_state["metricLeft"]) - 1
        or int(sticky_state["afterRight"]) > int(sticky_state["metricRight"]) + 2
        or int(sticky_state["longScrollWidth"]) > int(sticky_state["longClientWidth"]) + 1
        or int(sticky_state["longScrollHeight"]) > int(sticky_state["longClientHeight"]) + 1
        or int(sticky_state["longLineCount"]) < 2
        or int(sticky_state["longRowHeight"]) <= int(state["separatorLineHeight"])
        or int(sticky_state["longRight"]) > int(sticky_state["metricRight"]) + 2
        or int(sticky_state["nextTop"]) < int(sticky_state["rowBottom"]) - 1
        or sticky_state["longOverflow"] != "visible"
        or sticky_state["longOverflowWrap"] != "anywhere"
        or sticky_state["longTextOverflow"] != "clip"
        or sticky_state["longWhiteSpace"] != "normal"
        or not str(sticky_state["longTitle"]).startswith("SKU ")
    ):
        raise AssertionError(f"SKU separator label must stay sticky inside the metric column and fully wrap long text, got {sticky_state}")
    page.evaluate("() => { const scroll = document.querySelector('[data-table-scroll]'); if (scroll) { scroll.scrollTop = 0; scroll.scrollLeft = 0; scroll.dispatchEvent(new Event('scroll')); } }")
    return {
        "separator_count": int(state["count"]),
        "min_height": int(state["minHeight"]),
        "first_boundary": str(state["firstBoundary"]),
        "sku_sku_separator_count": int(state["skuSkuSeparatorCount"]),
        "first_label": str(state["firstLabel"]),
        "separator_font_size": float(state["separatorFontSize"]),
        "ordinary_metric_font_size": float(state["ordinaryMetricFontSize"]),
        "font_ratio": float(state["fontRatio"]),
        "sticky_after_horizontal_scroll": sticky_state,
    }


def _check_preset_calendar_sync(page: object) -> bool:
    state = page.evaluate(
        """() => {
          const start = document.querySelector('[data-history-day="2026-04-15"]');
          const middle = document.querySelector('[data-history-day="2026-04-18"]');
          const end = document.querySelector('[data-history-day="2026-04-21"]');
          return {
            startEdge: !!start && start.classList.contains('range-edge'),
            middleInRange: !!middle && middle.classList.contains('in-range'),
            endEdge: !!end && end.classList.contains('range-edge')
          };
        }"""
    )
    if not state["startEdge"] or not state["middleInRange"] or not state["endEdge"]:
        raise AssertionError(f"history preset must sync the calendar highlight with the date fields, got {state}")
    return True


def _build_plan(
    *,
    as_of_date: str,
    first_nm_id: int,
    second_nm_id: int,
    first_group: str,
) -> SheetVitrinaV1Envelope:
    first_in_promo = 1 if as_of_date == "2026-04-20" else 0
    second_in_promo = 0
    return SheetVitrinaV1Envelope(
        plan_version="delivery_contract_v1__sheet_scaffold_v1",
        snapshot_id=f"web-vitrina-browser-fixture-{as_of_date}",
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
                write_rect="A1:C37",
                clear_range="A:Z",
                write_mode="overwrite",
                partial_update_allowed=False,
                header=["label", "key", as_of_date],
                rows=[
                    ["Итого: Показы в воронке", "TOTAL|total_view_count", 100],
                    ["Итого: Заказы", "TOTAL|total_orderCount", 12],
                    ["Итого: Сумма заказов", "TOTAL|total_orderSum", 1000],
                    ["Итого: В корзину", "TOTAL|total_cartCount", 18],
                    ["Итого: WAC WB", "TOTAL|total_our_wb_unit_cost_rub", 105],
                    [
                        "Итого: Цена продавца взвеш.",
                        f"TOTAL|{WEIGHTED_SELLER_PRICE_DISCOUNTED_METRIC_KEY}",
                        1031.6666666667,
                    ],
                    [f"SKU A: Показы в воронке", f"SKU:{first_nm_id}|view_count", 60],
                    [f"SKU B: Показы в воронке", f"SKU:{second_nm_id}|view_count", 40],
                    [f"SKU A: Заказы", f"SKU:{first_nm_id}|orderCount", 7],
                    [f"SKU B: Заказы", f"SKU:{second_nm_id}|orderCount", 5],
                    [f"SKU A: Цена продавца", f"SKU:{first_nm_id}|{SELLER_PRICE_DISCOUNTED_METRIC_KEY}", 990],
                    [f"SKU B: Цена продавца", f"SKU:{second_nm_id}|{SELLER_PRICE_DISCOUNTED_METRIC_KEY}", 1090],
                    [f"SKU A: Конверсия в корзину", f"SKU:{first_nm_id}|avg_addToCartConversion", 0.115],
                    [f"SKU B: Конверсия в корзину", f"SKU:{second_nm_id}|avg_addToCartConversion", 0.105],
                    [f"SKU A: Поиск", f"SKU:{first_nm_id}|views_current", 340],
                    [f"SKU B: Поиск", f"SKU:{second_nm_id}|views_current", 280],
                    [f"SKU A: Акция", f"SKU:{first_nm_id}|promo_participation", first_in_promo],
                    [f"SKU B: Акция", f"SKU:{second_nm_id}|promo_participation", second_in_promo],
                    [f"SKU A: WAC WB", f"SKU:{first_nm_id}|our_wb_unit_cost_rub", 100],
                    [f"SKU B: WAC WB", f"SKU:{second_nm_id}|our_wb_unit_cost_rub", 110],
                    ["Итого: Общий товарный капитал", "TOTAL|total_own_total_product_capital_rub", 21000],
                    ["Итого: Средневзвешенная себестоимость", "TOTAL|total_own_avg_product_cost_rub", 105],
                    [f"SKU A: Общий товарный капитал", f"SKU:{first_nm_id}|own_total_product_capital_rub", 10000],
                    [f"SKU B: Общий товарный капитал", f"SKU:{second_nm_id}|own_total_product_capital_rub", 11000],
                    [f"SKU A: Средневзвешенная себестоимость", f"SKU:{first_nm_id}|own_avg_product_cost_rub", 100],
                    [f"SKU B: Средневзвешенная себестоимость", f"SKU:{second_nm_id}|own_avg_product_cost_rub", 110],
                    ["Итого: WB contour", "TOTAL|total_own_capital_WB_qty", 42],
                    [f"SKU A: WB contour", f"SKU:{first_nm_id}|own_capital_WB_qty", 42],
                    ["Итого: Остаток WB", "TOTAL|total_stock_total", 15],
                    ["SKU A: Остаток WB", f"SKU:{first_nm_id}|stock_total", 15],
                    # Retained history proves legacy rows/metadata stay out of active UI.
                    ["Итого: Остаток WB факт", "TOTAL|total_wb_stock_fact_qty", 15],
                    ["Итого: Остаток WB инцидент", "TOTAL|total_wb_stock_incident_qty", 10],
                    ["Итого: Остаток WB effective", "TOTAL|total_wb_stock_effective_qty", 5],
                    [f"SKU A: Остаток WB факт", f"SKU:{first_nm_id}|wb_stock_fact_qty", 15],
                    [f"SKU A: Остаток WB инцидент", f"SKU:{first_nm_id}|wb_stock_incident_qty", 10],
                    [f"SKU A: Остаток WB effective", f"SKU:{first_nm_id}|wb_stock_effective_qty", 5],
                ],
                row_count=36,
                column_count=3,
            ),
            SheetVitrinaWriteTarget(
                sheet_name="STATUS",
                write_start_cell="A1",
                write_rect="A1:K4",
                clear_range="A:Z",
                write_mode="overwrite",
                partial_update_allowed=False,
                header=STATUS_HEADER,
                rows=[
                    [
                        "seller_funnel_snapshot[today_current]",
                        "success",
                        as_of_date,
                        as_of_date,
                        as_of_date,
                        "",
                        "",
                        2,
                        2,
                        "",
                        "",
                    ],
                    [
                        "web_source_snapshot[today_current]",
                        "success",
                        as_of_date,
                        as_of_date,
                        "",
                        as_of_date,
                        as_of_date,
                        2,
                        2,
                        "",
                        "resolution_rule=accepted_prior_current_runtime_cache",
                    ],
                    [
                        "prices_snapshot[today_current]",
                        "error",
                        as_of_date,
                        as_of_date,
                        as_of_date,
                        "",
                        "",
                        2,
                        0,
                        "101,202",
                        "no payload returned",
                    ],
                ],
                row_count=3,
                column_count=len(STATUS_HEADER),
            ),
        ],
        metadata={
            "server_cell_presentation": {
                f"SKU:{first_nm_id}|our_wb_unit_cost_rub": {
                    as_of_date: {
                        "state": "unconfirmed",
                        "tone": "yellow",
                        "reason": "Тест: предварительная себестоимость.",
                        "source": "WebCore",
                    }
                },
                f"SKU:{first_nm_id}|{UNAVAILABLE_STALE_VALUE_METRIC_KEY}": {
                    as_of_date: {
                        "state": "unavailable",
                        "tone": "neutral",
                        "reason": "Тест: numeric value не должен отображаться без доказанного снимка.",
                        "source": "WebCore",
                    }
                },
                f"SKU:{first_nm_id}|wb_stock_fact_qty": {
                    as_of_date: {
                        "state": "",
                        "tone": "neutral",
                        "reason": "Рассчитано по фактически полученным строкам.",
                        "source": "WebCore incident policy",
                        "quality_state": "provisional_received_rows",
                        "quality_label": "Полнота WB не подтверждена",
                        "quality_reason": (
                            "Рассчитано по полученному снимку, полнота WB не подтверждена"
                        ),
                    }
                },
                f"SKU:{first_nm_id}|wb_stock_incident_qty": {
                    as_of_date: {
                        "state": "incident_adjusted",
                        "tone": "blue_violet",
                        "reason": "На выбранном складе получено 10 шт.",
                        "source": "WebCore incident policy",
                        "quality_state": "provisional_received_rows",
                        "quality_label": "Полнота WB не подтверждена",
                        "quality_reason": (
                            "Рассчитано по полученному снимку, полнота WB не подтверждена"
                        ),
                    }
                },
                f"SKU:{first_nm_id}|wb_stock_effective_qty": {
                    as_of_date: {
                        "state": "incident_adjusted",
                        "tone": "blue_violet",
                        "reason": "15 − 10 = 5 шт.",
                        "source": "WebCore incident policy",
                        "quality_state": "provisional_received_rows",
                        "quality_label": "Полнота WB не подтверждена",
                        "quality_reason": (
                            "Рассчитано по полученному снимку, полнота WB не подтверждена"
                        ),
                    }
                },
            },
            "incident_projection_quality_by_date": {
                as_of_date: {
                    "state": "provisional_received_rows",
                    "label_ru": "Полнота WB не подтверждена",
                    "message_ru": (
                        "Рассчитано по полученному снимку, полнота WB не подтверждена"
                    ),
                    "pagination_complete": False,
                    "accepted_item_count": 2,
                    "accepted_warehouse_row_count": 3,
                    "policy_revision": 2,
                    "policy_effective_date": "2026-04-20",
                }
            },
        },
    )


def _reserve_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _extract_visible_row_order(page: object) -> list[dict[str, str]]:
    return page.locator("[data-table-body] tr").evaluate_all(
        """rows => rows
          .map(row => {
            const metricNode = row.querySelector('td[data-col-id="metric_label"]');
            if (!metricNode || !row.hasAttribute('data-row-scope-label')) {
              return null;
            }
            return {
              scope_label: (row.getAttribute('data-row-scope-label') || '').trim(),
              metric_key: (metricNode.getAttribute('data-metric-key') || '').trim(),
              scope_kind: ((row.getAttribute('data-row-kind') || '').toLowerCase() === 'total' ? 'TOTAL' : 'SKU'),
            };
          })
          .filter(Boolean)"""
    )


def _has_sku_metric_cluster(rows: list[dict[str, str]]) -> bool:
    sku_rows = [row for row in rows if row.get("scope_kind") == "SKU"]
    if len(sku_rows) < 2:
        return False
    return (
        sku_rows[0].get("scope_label") == sku_rows[1].get("scope_label")
        and sku_rows[0].get("metric_key") != sku_rows[1].get("metric_key")
    )


def _check_dynamic_object_label(page: object) -> dict[str, object]:
    initial = page.evaluate(
        """() => {
          const label = document.querySelector('[data-table-object-label]');
          const right = document.querySelector('[data-table-heading-right]');
          const metricHeader = document.querySelector('[data-table-head] th[data-col-id="metric_label"]');
          const objectHeader = document.querySelector('[data-table-head] th[data-col-id="scope_label"]');
          const headers = Array.from(document.querySelectorAll('[data-table-head] th[data-col-id]')).map((node) => node.getAttribute('data-col-id'));
          const rightRect = right ? right.getBoundingClientRect() : {left: 0, right: 0};
          const labelRect = label ? label.getBoundingClientRect() : {width: 0};
          return {
            text: label ? (label.textContent || '').trim() : '',
            hidden: label ? !!label.hidden : true,
            title: label ? (label.getAttribute('title') || '') : '',
            firstHeader: headers[0] || '',
            objectHeaderCount: objectHeader ? 1 : 0,
            metricHeaderLeft: metricHeader ? Math.round(parseFloat(getComputedStyle(metricHeader).left || '0')) : -1,
            rightLeft: Math.round(rightRect.left),
            rightRight: Math.round(rightRect.right),
            labelWidth: Math.round(labelRect.width)
          };
        }"""
    )
    if (
        initial["hidden"]
        or initial["text"] != "Итого"
        or initial["firstHeader"] != "metric_label"
        or int(initial["objectHeaderCount"]) != 0
        or int(initial["metricHeaderLeft"]) != 0
    ):
        raise AssertionError(f"dynamic object label must replace the visible object column, got {initial}")
    long_label_layout = page.evaluate(
        """() => {
          const label = document.querySelector('[data-table-object-label]');
          const right = document.querySelector('[data-table-heading-right]');
          if (!label || !right) {
            return {ok: false, reason: 'missing nodes'};
          }
          const before = right.getBoundingClientRect();
          const originalText = label.textContent || '';
          const originalTitle = label.getAttribute('title') || '';
          label.textContent = 'SKU ' + 'очень длинное название товара '.repeat(8).trim();
          label.title = label.textContent;
          const after = right.getBoundingClientRect();
          const labelClientWidth = label.clientWidth;
          const labelScrollWidth = label.scrollWidth;
          label.textContent = originalText;
          label.title = originalTitle;
          return {
            ok: true,
            beforeLeft: Math.round(before.left),
            afterLeft: Math.round(after.left),
            beforeRight: Math.round(before.right),
            afterRight: Math.round(after.right),
            labelClientWidth: Math.round(labelClientWidth),
            labelScrollWidth: Math.round(labelScrollWidth),
            truncated: labelScrollWidth > labelClientWidth + 2
          };
        }"""
    )
    if (
        not long_label_layout.get("ok")
        or abs(int(long_label_layout["beforeLeft"]) - int(long_label_layout["afterLeft"])) > 2
        or abs(int(long_label_layout["beforeRight"]) - int(long_label_layout["afterRight"])) > 2
        or not long_label_layout.get("truncated")
    ):
        raise AssertionError(f"dynamic object label width must not move the right header area, got {long_label_layout}")
    scrolled = page.evaluate(
        """() => {
          const scroll = document.querySelector('[data-table-scroll]');
          const label = document.querySelector('[data-table-object-label]');
          const right = document.querySelector('[data-table-heading-right]');
          const firstSku = Array.from(document.querySelectorAll('[data-table-body] tr[data-row-kind="sku"]'))[0];
          if (!scroll || !label || !firstSku) {
            return {ok: false, reason: 'missing nodes'};
          }
          const rightBefore = right ? right.getBoundingClientRect() : {left: 0, right: 0};
          scroll.style.maxHeight = '180px';
          scroll.scrollTop = Math.max(0, firstSku.offsetTop + 2);
          scroll.dispatchEvent(new Event('scroll'));
          const rightAfter = right ? right.getBoundingClientRect() : {left: 0, right: 0};
          return {
            ok: true,
            text: (label.textContent || '').trim(),
            title: label.getAttribute('title') || '',
            firstSku: firstSku.getAttribute('data-row-scope-label') || '',
            scrollLeftBefore: scroll.scrollLeft,
            rightBeforeLeft: Math.round(rightBefore.left),
            rightAfterLeft: Math.round(rightAfter.left),
            rightBeforeRight: Math.round(rightBefore.right),
            rightAfterRight: Math.round(rightAfter.right)
          };
        }"""
    )
    page.wait_for_timeout(100)
    scrolled_after = page.evaluate(
        """() => {
          const scroll = document.querySelector('[data-table-scroll]');
          const label = document.querySelector('[data-table-object-label]');
          const beforeText = label ? (label.textContent || '').trim() : '';
          if (scroll) {
            scroll.scrollLeft = 160;
            scroll.dispatchEvent(new Event('scroll'));
          }
          return {
            text: label ? (label.textContent || '').trim() : '',
            title: label ? (label.getAttribute('title') || '') : '',
            beforeText
          };
        }"""
    )
    if (
        not scrolled.get("ok")
        or not scrolled.get("firstSku")
        or scrolled_after["text"] != scrolled["firstSku"]
        or scrolled_after["text"] == "Итого"
        or scrolled_after["title"] != scrolled_after["text"]
        or abs(int(scrolled["rightBeforeLeft"]) - int(scrolled["rightAfterLeft"])) > 2
        or abs(int(scrolled["rightBeforeRight"]) - int(scrolled["rightAfterRight"])) > 2
    ):
        raise AssertionError(f"dynamic object label must update to the top visible SKU and ignore horizontal scroll, got {scrolled} / {scrolled_after}")
    page.evaluate("() => { const scroll = document.querySelector('[data-table-scroll]'); if (scroll) { scroll.style.maxHeight = ''; scroll.scrollTop = 0; scroll.scrollLeft = 0; scroll.dispatchEvent(new Event('scroll')); } }")
    return {
        "initial": initial["text"],
        "scrolled": scrolled_after["text"],
        "right_zone_stable_with_long_label": long_label_layout,
        "object_column_absent": True,
    }


def _stub_sheet_load_runner(plan, emit):
    emit(f"load_stub_start snapshot_id={plan.snapshot_id}")
    time.sleep(0.6)
    emit(f"load_stub_finish snapshot_id={plan.snapshot_id}")
    return {
        "status": "success",
        "bridge_kind": "stub",
        "snapshot_id": plan.snapshot_id,
    }


def _stub_sheet_refresh_request(entrypoint, runtime, *, as_of_date=None, log=None):
    emit = log or (lambda _: None)
    plan = runtime.load_sheet_vitrina_ready_snapshot(as_of_date=as_of_date)
    current_state = runtime.load_current_state()
    refreshed_at = entrypoint.refreshed_at_factory()
    emit(f"refresh_stub_start snapshot_id={plan.snapshot_id} refreshed_at={refreshed_at}")
    emit('event=source_step_finish source=seller_funnel_snapshot temporal_slot=today_current endpoint="GET /v1/sales-funnel/daily?date=<YYYY-MM-DD>" kind=success')
    emit('event=source_step_finish source=web_source_snapshot temporal_slot=today_current endpoint="GET /v1/search-analytics/snapshot?date_from=<YYYY-MM-DD>&date_to=<YYYY-MM-DD>" kind=success note="resolution_rule=accepted_prior_current_runtime_cache"')
    emit('event=source_step_finish source=prices_snapshot temporal_slot=today_current endpoint="POST /api/v2/list/goods/filter" kind=error note="no payload returned"')
    refresh_result = save_ready_fixture(runtime,
        current_state=current_state,
        refreshed_at=refreshed_at,
        plan=plan,
    )
    runtime.save_sheet_vitrina_manual_refresh_result(
        result_payload={
            "technical_status": "success",
            "semantic_status": refresh_result.semantic_status,
            "semantic_label": refresh_result.semantic_label,
            "semantic_tone": refresh_result.semantic_tone,
            "semantic_reason": refresh_result.semantic_reason,
            "snapshot_id": refresh_result.snapshot_id,
            "as_of_date": refresh_result.as_of_date,
            "refreshed_at": refresh_result.refreshed_at,
        },
        refreshed_at=refresh_result.refreshed_at,
    )
    emit(f"refresh_stub_finish snapshot_id={refresh_result.snapshot_id} refreshed_at={refresh_result.refreshed_at}")
    payload = asdict(refresh_result)
    payload["server_context"] = entrypoint.build_sheet_server_context()
    payload["manual_context"] = entrypoint.build_sheet_manual_context()
    return payload


def _start_completed_refresh_job(entrypoint, runtime) -> dict[str, object]:
    job_payload = entrypoint.start_sheet_refresh_job()
    job_id = str(job_payload["job_id"])
    while True:
        snapshot = entrypoint.operator_jobs.get(job_id)
        if snapshot["status"] != "running":
            return snapshot


if __name__ == "__main__":
    main()
