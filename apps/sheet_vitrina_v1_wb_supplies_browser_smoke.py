"""Browser smoke-check for the WB FBW supplies operator UI."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import threading

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

INPUT_BUNDLE_FIXTURE = (
    ROOT / "artifacts" / "registry_upload_http_entrypoint" / "input" / "registry_upload_bundle__fixture.json"
)

from apps.sheet_vitrina_v1_wb_supplies_http_smoke import (  # noqa: E402
    FakeTransitCostSource,
    FakeWbSuppliesSource,
    MissingTokenSource,
    _reserve_free_port,
)
from apps.sheet_vitrina_v1_settings_sources_sessions_browser_smoke import _launch_chromium  # noqa: E402
from packages.adapters.registry_upload_http_entrypoint import (  # noqa: E402
    DEFAULT_SHEET_OPERATOR_UI_PATH,
    DEFAULT_SHEET_PLAN_PATH,
    DEFAULT_SHEET_STATUS_PATH,
    DEFAULT_SHEET_WEB_VITRINA_UI_PATH,
    DEFAULT_UPLOAD_PATH,
    build_registry_upload_http_server,
)
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime  # noqa: E402
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint  # noqa: E402
from packages.contracts.registry_upload_http_entrypoint import RegistryUploadHttpEntrypointConfig  # noqa: E402


def main() -> None:
    with TemporaryDirectory(prefix="wb-supplies-browser-") as tmp:
        runtime_dir = Path(tmp) / "runtime"
        runtime = RegistryUploadDbBackedRuntime(runtime_dir=runtime_dir)
        runtime.ingest_bundle(json.loads(INPUT_BUNDLE_FIXTURE.read_text(encoding="utf-8")), activated_at="2026-06-08T08:00:00Z")
        port = _reserve_free_port()
        entrypoint = RegistryUploadHttpEntrypoint(
            runtime_dir=runtime_dir,
            runtime=runtime,
            activated_at_factory=lambda: "2026-06-08T08:00:00Z",
        )
        entrypoint.wb_supplies_block.source = MissingTokenSource()
        fake_transit_cost_source = FakeTransitCostSource({"1003": 3333.0})
        entrypoint.wb_supplies_block.transit_cost_source = fake_transit_cost_source
        cfg = RegistryUploadHttpEntrypointConfig(
            host="127.0.0.1",
            port=port,
            upload_path=DEFAULT_UPLOAD_PATH,
            sheet_plan_path=DEFAULT_SHEET_PLAN_PATH,
            sheet_refresh_path="/v1/sheet-vitrina-v1/refresh",
            sheet_status_path=DEFAULT_SHEET_STATUS_PATH,
            sheet_operator_ui_path=DEFAULT_SHEET_OPERATOR_UI_PATH,
            runtime_dir=runtime_dir,
        )
        server = build_registry_upload_http_server(cfg, entrypoint=entrypoint)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{cfg.port}"
            with sync_playwright() as playwright:
                browser = _launch_chromium(playwright)
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                page.goto(f"{base_url}{DEFAULT_SHEET_WEB_VITRINA_UI_PATH}", wait_until="domcontentloaded")
                page.locator("[data-unified-tab-button='factory-order']").click()
                operator_frame = page.frame_locator("iframe[title='Поставки']")
                expect(operator_frame.get_by_role("button", name="Расчёты")).to_be_visible()
                expect(operator_frame.get_by_role("button", name="На WB", exact=True)).to_be_visible()
                expect(operator_frame.get_by_role("button", name="Реестр поставок", exact=True)).to_be_visible()
                operator_frame.get_by_role("button", name="На WB", exact=True).click()

                expect(operator_frame.locator("#wbSuppliesTitle")).to_contain_text("Все поставки")
                expect(operator_frame.get_by_text("Read-only список поставок WB API / FBW Supplies")).to_be_visible()
                expect(operator_frame.get_by_text("WB API / FBW Supplies · read-only")).to_be_visible()
                expect(operator_frame.locator("#wbSuppliesSearchInput")).to_have_attribute("placeholder", "Номер поставки")
                expect(operator_frame.locator("#wbSuppliesWarehouseMenuButton")).to_be_visible()
                expect(operator_frame.locator("#wbSuppliesWarehouseSelect")).to_have_count(0)
                expect(operator_frame.locator(".wb-supplies-district-presets")).to_have_count(0)
                operator_frame.locator("#wbSuppliesWarehouseMenuButton").click()
                expect(operator_frame.locator("#wbSuppliesDistrictPresetList")).to_contain_text("ЦФО")
                expect(operator_frame.locator("#wbSuppliesDistrictPresetList")).to_contain_text("ДВФО/СФО")
                operator_frame.locator("#wbSuppliesWarehouseMenuButton").click()
                expect(operator_frame.locator("#wbSuppliesStatusMenuButton")).to_contain_text("Статусы: все")
                expect(operator_frame.locator("#wbSuppliesSizeFilterSelect")).to_be_visible()
                expect(operator_frame.locator("#wbSuppliesSizeFilterSelect")).to_have_value("main_250")
                expect(operator_frame.locator("#wbSuppliesPageSizeSelect")).to_have_value("20")
                operator_frame.locator('details:has(#wbSuppliesBackfillButton) > summary').click()
                expect(operator_frame.locator("#wbSuppliesBackfillButton")).to_be_visible()
                expect(operator_frame.locator("#wbSuppliesTransitCostButton")).to_have_count(0)
                expect(operator_frame.locator("#wbSuppliesTransitCheckButton")).to_be_visible()
                expect(operator_frame.locator("#wbSuppliesTransitRetryButton")).to_be_visible()
                expect(operator_frame.locator("#wbSuppliesTransitHealth")).to_contain_text("Seller auth")
                expect(operator_frame.locator("#wbSuppliesSupplyDateSortButton")).to_be_visible()
                page_size_options = operator_frame.locator("#wbSuppliesPageSizeSelect option").evaluate_all(
                    "(nodes) => nodes.map((node) => node.value)"
                )
                if page_size_options != ["20", "50", "100"]:
                    raise AssertionError(f"page-size options must be 20/50/100, got {page_size_options}")

                expected_columns = [
                    "Номер и тип",
                    "Дата поставки ↓",
                    "Склад",
                    "Статус",
                    "Добавлено, шт / Упаковано → Принято",
                    "Коэф. приёмки",
                    "Транзит",
                    "Услуги ФФ",
                ]
                actual_columns = operator_frame.locator("#wbSuppliesTableBody").locator("xpath=ancestor::table[1]//thead//th").evaluate_all(
                    "(nodes) => nodes.map((node) => node.textContent.trim())"
                )
                if actual_columns != expected_columns:
                    raise AssertionError(f"WB supplies columns changed: {actual_columns}")
                expect(operator_frame.locator("#wbSuppliesPageButtons")).to_be_visible()
                expect(operator_frame.locator("#wbSuppliesMessage")).to_contain_text("WB_API_TOKEN", timeout=10000)
                if fake_transit_cost_source.calls:
                    raise AssertionError(f"failed initial official sync must not call transit enrichment, got {fake_transit_cost_source.calls}")

                entrypoint.wb_supplies_block.source = FakeWbSuppliesSource()
                operator_frame.locator("#wbSuppliesRefreshButton").click()
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("39265492", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("Склад Шушары → Обухово")
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("11 543,52 ₽")
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("Короб")
                expect(operator_frame.locator("#wbSuppliesTableBody")).not_to_contain_text("boxTypeID 1")
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("1001")
                expect(operator_frame.locator("#wbSuppliesTableBody")).not_to_contain_text("1002")
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("1003")
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("3 333 ₽", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("₽/шт", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).not_to_contain_text("Seller Portal")
                expect(operator_frame.locator("#wbSuppliesMessage")).to_contain_text("Транзитная стоимость: awaiting_recalculation", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTransitHealth")).to_contain_text("Coverage: 1/1", timeout=10000)
                status_classes = operator_frame.locator(".wb-supplies-status-pill").evaluate_all(
                    "(nodes) => Array.from(new Set(nodes.map((node) => Array.from(node.classList).filter((item) => item.startsWith('is-status-')).join(' ')).filter(Boolean))).sort()"
                )
                if "is-status-3" not in status_classes or "is-status-5" not in status_classes:
                    raise AssertionError(f"WB supplies status pills must use distinct official status classes, got {status_classes}")
                if fake_transit_cost_source.calls != [["1003"]]:
                    raise AssertionError(f"refresh click must call transit enrichment after official sync only for 1003, got {fake_transit_cost_source.calls}")
                expect(operator_frame.locator("#wbSuppliesSummary")).to_contain_text("Скрыто размером: 3")
                expect(operator_frame.locator("#wbSuppliesSummary")).to_contain_text("Unknown qty: 2")
                operator_frame.locator("#wbSuppliesTableBody tr", has_text="39265492").click()
                expect(operator_frame.locator("#wbSuppliesDetailPanel")).to_be_visible(timeout=10000)
                expect(operator_frame.locator("#wbSuppliesDetailTitle")).to_contain_text("39265492")
                expect(operator_frame.locator("#wbSuppliesDetailSummary")).to_contain_text("Строк: 2")
                expect(operator_frame.locator("#wbSuppliesDetailSummary")).to_contain_text("Принято: 7 483")
                expect(operator_frame.locator("#wbSuppliesGoodsTableBody")).to_contain_text("2 500")
                operator_frame.locator("#wbSuppliesDetailCloseButton").click()
                expect(operator_frame.locator("#wbSuppliesDetailPanel")).to_be_hidden()

                const_first_row_before = operator_frame.locator("#wbSuppliesTableBody tr").first
                expect(const_first_row_before).to_contain_text("1003")

                def with_late_fee(route):
                    response = route.fetch()
                    payload = response.json()
                    target = next(row for row in payload["rows"] if row["wb_supply_id"] == "39265492")
                    target["late_fulfillment_fees"] = [{
                        "status": "posted", "amount": 31500, "posted": 31500, "posted_skus": 2,
                        "posted_at": "2026-07-06T12:00:00Z", "invoice": "123", "payment_number": "7",
                        "payment_date": "2026-07-05",
                    }]
                    route.fulfill(response=response, json=payload)

                page.route(re.compile(r"/supply/wb-supplies\?"), with_late_fee, times=1)
                operator_frame.locator("#wbSuppliesSupplyDateSortButton").click()
                expect(operator_frame.locator("#wbSuppliesSupplyDateSortArrow")).to_contain_text("↑", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody tr").first).to_contain_text("39265492", timeout=10000)
                fee = operator_frame.locator("tr[data-wb-supply-id='39265492'] .wb-late-fee")
                expect(fee.locator("summary")).to_contain_text("✓ 31 500,00 ₽")
                expect(fee.locator("summary")).to_contain_text("≈ 4,21 ₽/шт")
                fee.locator("summary").click()
                expect(fee).to_contain_text("Платёж № 7")
                expect(fee).to_contain_text("7 483 шт. (принято)")
                expect(operator_frame.locator("#wbSuppliesDetailPanel")).to_be_hidden()
                operator_frame.locator("#wbSuppliesSupplyDateSortButton").click()
                expect(operator_frame.locator("#wbSuppliesSupplyDateSortArrow")).to_contain_text("↓", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody tr").first).to_contain_text("1003", timeout=10000)

                operator_frame.locator("#wbSuppliesSizeFilterSelect").select_option("all")
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("1002", timeout=10000)
                operator_frame.locator("#wbSuppliesSearchInput").fill("1003")
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("1003", timeout=10000)
                operator_frame.locator("#wbSuppliesRefreshButton").click()
                expect(operator_frame.locator("#wbSuppliesSearchInput")).to_have_value("1003", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("1003", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesMessage")).to_contain_text("Транзитная стоимость: awaiting_recalculation, обработано 0, coverage 1/1.", timeout=10000)

                transit_mode = {"kind": ""}

                def fulfill_transit_enrich(route):
                    kind = transit_mode["kind"]
                    candidate_count = 0 if kind == "no_candidates" else 1
                    route.fulfill(
                        status=202,
                        content_type="application/json",
                        body=json.dumps(
                            {
                                "accepted": True,
                                "run_id": "ui-transit-" + kind,
                                "candidate_count": candidate_count,
                                "started_at": "2026-06-28T00:00:00Z",
                                "active_run": {
                                    "run_id": "ui-transit-" + kind,
                                    "status": "success" if kind == "no_candidates" else "queued",
                                    "candidate_count": candidate_count,
                                    "processed_count": 0,
                                    "success_count": 0,
                                    "failed_count": 0,
                                    "session_expired_count": 0,
                                },
                            },
                            ensure_ascii=False,
                        ),
                    )

                def fulfill_transit_status(route):
                    kind = transit_mode["kind"]
                    if kind == "session_expired":
                        run = {
                            "run_id": "ui-transit-session_expired",
                            "status": "session_expired",
                            "candidate_count": 1,
                            "processed_count": 1,
                            "success_count": 0,
                            "failed_count": 0,
                            "not_found_count": 0,
                            "session_expired_count": 1,
                            "last_error": "",
                        }
                    elif kind == "lock_busy":
                        run = {
                            "run_id": "ui-transit-lock_busy",
                            "status": "failed",
                            "candidate_count": 1,
                            "processed_count": 1,
                            "success_count": 0,
                            "failed_count": 1,
                            "not_found_count": 0,
                            "session_expired_count": 0,
                            "last_error": "seller_portal_automation_busy: owner=feedbacks purpose=status_sync run_id=smoke",
                        }
                    else:
                        run = {
                            "run_id": "ui-transit-" + kind,
                            "status": "success",
                            "candidate_count": 0,
                            "processed_count": 0,
                            "success_count": 0,
                            "failed_count": 0,
                            "not_found_count": 0,
                            "session_expired_count": 0,
                            "last_error": "",
                        }
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"run": run}, ensure_ascii=False),
                    )

                page.route(re.compile(".*/transit-cost/enrich$"), fulfill_transit_enrich)
                page.route(re.compile(".*/transit-cost/status\\?.*"), fulfill_transit_status)

                transit_mode["kind"] = "session_expired"
                operator_frame.locator("#wbSuppliesTransitRetryButton").click()
                expect(operator_frame.locator("#wbSuppliesMessage")).to_contain_text(
                    "Стоимость транзита: нужна переавторизация Seller Portal. Восстановите сессию в Настройки → Источники и сессии.",
                    timeout=10000,
                )

                transit_mode["kind"] = "lock_busy"
                operator_frame.locator("#wbSuppliesTransitRetryButton").click()
                expect(operator_frame.locator("#wbSuppliesMessage")).to_contain_text(
                    "Стоимость транзита: lock_busy, другой Seller Portal процесс уже выполняется.",
                    timeout=10000,
                )

                page.unroute(re.compile(".*/transit-cost/enrich$"))
                page.unroute(re.compile(".*/transit-cost/status\\?.*"))
                operator_frame.locator("#wbSuppliesSearchInput").fill("2002")
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("1002", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).not_to_contain_text("1001")
                operator_frame.locator("#wbSuppliesSearchInput").fill("")
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("39265540", timeout=10000)
                operator_frame.locator("#wbSuppliesWarehouseMenuButton").click()
                operator_frame.locator("[data-wb-supplies-district-preset][value='volga']").check()
                expect(operator_frame.locator("#wbSuppliesSummary")).to_contain_text("ФО: ПФО", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("1004", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("1005", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).not_to_contain_text("1003")
                expect(operator_frame.locator("#wbSuppliesTableBody")).not_to_contain_text("39265540")
                operator_frame.locator("[data-wb-supplies-warehouse-action='all']").click()
                expect(operator_frame.locator("#wbSuppliesSummary")).to_contain_text("ФО: все", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("39265540", timeout=10000)
                operator_frame.locator("[data-wb-supplies-warehouse-radio][value='777']").check()
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("39265540", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("Электросталь")
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("9 250")
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("Упаковано 9 250 → Принято 9 237")
                operator_frame.locator("#wbSuppliesStatusMenuButton").click()
                operator_frame.locator("[data-wb-supplies-status-checkbox][value='2']").check()
                expect(operator_frame.locator("#wbSuppliesStatusMenuButton")).to_contain_text("Запланировано", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("Запланировано", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).not_to_contain_text("1001")
                expect(operator_frame.locator("#wbSuppliesTableBody")).not_to_contain_text("39265540")
                operator_frame.locator("#wbSuppliesStatusMenuButton").click()
                operator_frame.locator("#wbSuppliesRefreshButton").click()
                expect(operator_frame.locator("#wbSuppliesStatusMenuButton")).to_contain_text("Запланировано", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("1002", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).not_to_contain_text("1001")
                operator_frame.locator("#wbSuppliesStatusMenuButton").click()
                operator_frame.locator("[data-wb-supplies-status-checkbox][value='5']").check()
                expect(operator_frame.locator("#wbSuppliesStatusMenuButton")).to_contain_text("Статусы: 2", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("1002", timeout=10000)
                expect(operator_frame.locator("#wbSuppliesTableBody")).to_contain_text("39265540", timeout=10000)
                operator_frame.get_by_role("button", name="Расчёты").click()
                expect(operator_frame.locator("#wbSupplyOverlayTitle")).to_contain_text("Учесть WB-поставки")
                expect(operator_frame.locator("#wbSupplyOverlayOptions")).to_contain_text("1003", timeout=10000)
                expect(operator_frame.locator("#wbSupplyOverlayOptions")).not_to_contain_text("1002")
                expect(operator_frame.locator("#wbSupplyOverlayOptions")).not_to_contain_text("статус «Принято» не учитывается")
                expect(operator_frame.locator("#wbSupplyOverlayMessage")).not_to_contain_text("Склад WB не сопоставлен")
                if operator_frame.locator("#wbSupplyOverlayWarningDetails").is_visible():
                    if operator_frame.locator("#wbSupplyOverlayWarningDetails").evaluate("(node) => node.open"):
                        raise AssertionError("overlay warning details must be collapsed by default")
                operator_frame.locator("#wbSupplyOverlaySelectEligibleButton").click()
                expect(operator_frame.locator("#wbSupplyOverlaySummary")).to_contain_text("Выбрано WB-поставок", timeout=10000)
                checked_overlay_count = operator_frame.locator("[data-wb-supply-overlay-checkbox]:checked").count()
                if checked_overlay_count < 1:
                    raise AssertionError("overlay selector must check at least one eligible WB supply")
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)

    print("sheet_vitrina_v1_wb_supplies_browser_smoke: OK")


if __name__ == "__main__":
    main()
