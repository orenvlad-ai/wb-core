"""Isolated Chromium regression for an operator with a saved 1C preference."""

from pathlib import Path
import sys

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.sheet_vitrina_v1_operator_ui_persistence_smoke import (
    DEFAULT_FACTORY_ORDER_CALCULATE_PATH, DEFAULT_SHEET_OPERATOR_UI_PATH,
    DEFAULT_WB_REGIONAL_CALCULATE_PATH, LocalOperatorFixtureServer, STORAGE_KEY,
)


def _assert_retired_stock_selection(context, base_url: str) -> None:
    page = context.new_page()
    requests = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda request: requests.append(request.url))
    page.goto(base_url + DEFAULT_SHEET_OPERATOR_UI_PATH, wait_until="domcontentloaded")
    assert page.locator('input[name="stockFfSource"][value="manual_excel"]').is_checked()
    page.evaluate(
        "(key) => localStorage.setItem(key, JSON.stringify({version: 1, stock_ff_source: 'onec_ff_stock'}))",
        STORAGE_KEY,
    )
    page.reload(wait_until="domcontentloaded")
    page.click('[data-tab-button="factory-order"]')
    page.click('[data-supply-mode-button="calculations"]')
    page.click('details:has(> [data-supply-section-button="factory"]) > summary')
    page.click('[data-supply-section-button="factory"]')
    assert page.locator("#stockFfSelectionRequired").is_visible()
    assert page.locator("#stockFfManualPanel").is_hidden()
    assert page.locator("#stockFfLedgerPanel").is_hidden()
    assert not page.locator('input[name="stockFfSource"]:checked').count()
    assert not page.locator('input[value="onec_ff_stock"]').count()
    if not page.locator("#legacyFactoryOrderDetails").evaluate("(el) => el.open"):
        page.click("#legacyFactoryOrderDetails > summary")
    page.click("#calculateFactoryOrderButton")
    warning = "Выберите источник остатков ФФ для нового расчёта."
    assert warning in page.locator("#factoryMessage").inner_text()
    page.click('[data-supply-section-button="regional"]')
    assert page.locator("#stockFfSelectionRequired").is_visible()
    page.click("#calculateRegionalSupplyButton")
    assert warning in page.locator("#regionalMessage").inner_text()
    page.reload(wait_until="domcontentloaded")
    assert not page.locator('input[name="stockFfSource"]:checked').count()
    assert not any(path in url for url in requests for path in (
        "/stock-ff/onec", DEFAULT_FACTORY_ORDER_CALCULATE_PATH, DEFAULT_WB_REGIONAL_CALCULATE_PATH,
    ))
    page.check('input[name="stockFfSource"][value="ff_stock_ledger"]')
    page.reload(wait_until="domcontentloaded")
    assert page.locator('input[name="stockFfSource"][value="ff_stock_ledger"]').is_checked()
    assert page.locator("#stockFfSelectionRequired").is_hidden()
    assert page.locator("#stockFfManualPanel").is_hidden()
    assert page.locator("#stockFfLedgerPanel").is_visible()
    page.click('[data-supply-section-button="regional"]')
    payloads = []
    def record(route):
        payloads.append(route.request.post_data_json)
        route.fulfill(status=422, json={"error": "offline"})
    page.route("**" + DEFAULT_WB_REGIONAL_CALCULATE_PATH, record)
    page.route("**" + DEFAULT_FACTORY_ORDER_CALCULATE_PATH, record)
    with page.expect_request("**" + DEFAULT_WB_REGIONAL_CALCULATE_PATH):
        page.click("#calculateRegionalSupplyButton")
    if not page.locator('[data-supply-section-button="factory"]').is_visible():
        page.click('details:has(> [data-supply-section-button="factory"]) > summary')
    page.click('[data-supply-section-button="factory"]')
    if not page.locator("#legacyFactoryOrderDetails").evaluate("(el) => el.open"):
        page.click("#legacyFactoryOrderDetails > summary")
    with page.expect_request("**" + DEFAULT_FACTORY_ORDER_CALCULATE_PATH):
        page.click("#calculateFactoryOrderButton")
    assert [v["stock_ff_source"] for v in payloads] == ["ff_stock_ledger", "ff_stock_ledger"]
    assert not any("/stock-ff/onec" in url for url in requests)
    assert not errors, errors
    context.close()


def main():
    with LocalOperatorFixtureServer() as base_url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context()
            context.set_default_timeout(8000)
            context.route("**/*", lambda route: (
                route.continue_() if route.request.url.startswith(base_url + "/") else route.abort()
            ))
            _assert_retired_stock_selection(context, base_url)
        finally:
            browser.close()
    print("No implicit substitution. Both forms require explicit selection.")


if __name__ == "__main__":
    main()
