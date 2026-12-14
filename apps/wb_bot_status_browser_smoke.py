"""Local browser checks. No WB or live WebCore is involved."""
import json
from pathlib import Path
import sys
import re
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.sheet_vitrina_v1_settings_sources_sessions_browser_smoke import (
    _SettingsServer, _launch_chromium, _sources_payload,
    DEFAULT_SOURCES_SESSIONS_PATH, DEFAULT_SETTINGS_UI_PATH,
)
from apps.wb_bot_status_smoke import at, buyer_code_prompt, event, seller_attempt
from packages.application import wb_bot_status as bot
from packages.adapters import registry_upload_http_entrypoint as http


def alerts_path(sections):
    html = http._render_sheet_vitrina_web_vitrina_ui(
        read_path="/read", operator_path="/main", refresh_path="/refresh", job_path="/job",
        role="operator", allowed_sections=sections,
    )
    path = re.search(r'"wb_bot_notifications_path"\s*:\s*"([^"]*)"', html).group(1)
    return html, path


def check_alerts(browser, server):
    for section in ("supply", "vitrina", "prices", "sku_management"):
        assert not alerts_path([section])[1]
    shell, path = alerts_path(["settings"])
    assert path == DEFAULT_SOURCES_SESSIONS_PATH + "?scope=alerts"
    assert alerts_path(["settings", "supply"])[1] == path
    body = shell[shell.index('<div class="operational-notifications"'):].split("</header>")[0]
    code = (Path(http.__file__).parent / "templates/sheet_vitrina_v1_fbo_notifications.js").read_text()
    config = dict(user_config_key="offline", wb_bot_notifications_path=path, settings_path=DEFAULT_SETTINGS_UI_PATH)
    html = body + "<script>const WEB_VITRINA_CONFIG=" + json.dumps(config) + ";" + code + "</script>"
    context = browser.new_context()
    history = [event(1, key="seller", access="login_required"), event(1, access="login_required")]
    items = bot.project(history)["alerts"]
    context.route("**/offline", lambda r: r.fulfill(content_type="text/html; charset=utf-8", body=html))
    context.route("**/sources-sessions?scope=alerts", lambda r: r.fulfill(json={"notifications": items + items}))
    first, second = context.new_page(), context.new_page()
    for page in (first, second):
        page.goto(server.base_url + "/offline")
        expect(page.locator(".notification-item")).to_have_count(2)
        page.wait_for_function("!document.querySelector('[data-notification-dot]').hidden")
    first.locator("[data-notification-bell]").click()
    second.wait_for_function("document.querySelector('[data-notification-dot]').hidden")
    first.keyboard.press("Escape")
    history.append(event(2, access="two_factor_required"))
    items[:] = bot.project(history)["alerts"]
    second.reload()
    expect(second.locator(".notification-item")).to_have_count(2)
    assert second.locator("[data-notification-dot]").get_attribute("hidden") is not None
    second.locator("[data-notification-bell]").click()
    second.locator('[data-notification-id="' + items[1]["id"] + '"] button').click()
    second.wait_for_url("**/*?bot=buyer#sources-sessions")
    expect(second.locator("#buyerSourceCard .wb-info")).to_be_focused()
    history.append(dict(event(3, access="valid"), manual=True))
    items[:] = bot.project(history)["alerts"]
    first.reload()
    expect(first.locator(".notification-item")).to_have_count(1)
    assert first.locator("[data-notification-dot]").get_attribute("hidden") is not None
    history.append(event(4, access="login_required"))
    items[:] = bot.project(history)["alerts"]
    first.reload()
    expect(first.locator(".notification-item")).to_have_count(2)
    first.wait_for_function("!document.querySelector('[data-notification-dot]').hidden")
    history.append(event(5, access="valid", success=at(5)))
    history.append(event(5, access="valid", key="seller", success=at(5)))
    for source, role, retry in RETRIES:
        for hour, kind in ((6, retry), (7, "success"), (8, "closure_exhausted")):
            history.append(seller_attempt(hour, source, role, kind))
            items[:] = bot.project(history)["alerts"]
            first.reload()
            expect(first.locator("[data-notification-count]")).to_have_text("Требуют действия · 0")
            expect(first.locator(".notification-item")).to_have_count(0)
            assert first.locator("[data-notification-dot]").get_attribute("hidden") is not None
    history.append(event(10, access="login_required"))
    items[:] = bot.project(history)["alerts"]
    first.reload()
    expect(first.locator(".notification-item")).to_have_count(1)
    first.wait_for_function("!document.querySelector('[data-notification-dot]').hidden")
    second.evaluate("localStorage.setItem('wbc:bot-notifications:offline', 'off')")
    expect(first.locator(".notification-item")).to_have_count(0)
    context.close()


RETRIES = (("web_source_snapshot", "yesterday_closed", "closure_retrying"),
           ("promo_by_price", "today_current", "closure_rate_limited"))


def screens(browser, server, destination=None):
    page = browser.new_page(viewport={"width": 1080, "height": 840})
    page.set_default_timeout(6000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    state = _sources_payload("2026-12-07T12:10:00Z")
    state["wb_buyer"]["capability"]["checked_at"] = ""
    page.route("**/sources-sessions", lambda r: r.fulfill(json=state))
    day = dict(date="2026-12-07", population=66, wallet=dict(covered=66), discount=dict(covered=66))
    day["required"] = dict(day, complete=True, unresolved=0)
    panel = page.locator("#sourcesSessionsGroupPanel")
    dialog = page.locator("#sourceDetails")
    info = page.locator("#buyerSourceCard .wb-info")

    def capture(name, modal=False):
        if destination:
            if modal:
                page.screenshot(path=destination / (name + ".png"))
            else:
                panel.screenshot(path=destination / (name + ".png"))

    def load(events, check="66/66"):
        state["bots"] = dict(bot.project(events), coverage=day, received=day)
        if page.url == "about:blank":
            page.goto(server.base_url + DEFAULT_SETTINGS_UI_PATH + "#sources-sessions")
        else:
            page.reload()
        page.wait_for_function("s => document.querySelector('#botDay').textContent.includes(s)", arg=check)
        expect(panel.locator("[data-source-card]")).to_have_count(2)
        expect(panel.locator(".wb-login:visible")).to_have_count(len(state["bots"]["alerts"]))
        assert not dialog.is_visible()
        for key in ("seller", "buyer"):
            tile = page.locator("#" + key + "SourceCard")
            card = state["bots"][key]
            assert tile.locator(".wb-valid").is_visible() == (card["access"] == "valid")
            assert tile.locator(".wb-error").is_visible() == card["collection_failed"]
            assert tile.locator(".wb-login").is_visible() == card["needs_login"]
            assert tile.locator("button:visible").count() == 1 + int(card["needs_login"])
            assert "Последний успешный сеанс" in tile.inner_text()
            assert all(text not in tile.inner_text() for text in ("Проверить", "Подробнее", "код", "66", "SKU", "Опубликовано"))

    history = [event(10, key="seller", access="valid", success=at(10)), event(11, access="valid", success=at(11))]
    for e in history:
        for row in e["bots"].values():
            row.update(result="success")
    load(history)
    expect(page.locator("#buyerLast")).to_have_text("07.12, 15:00")
    capture("Норма")
    for source, role, retry in RETRIES:
        steps = history.copy()
        for hour, kind in ((12, retry), (13, "success"), (14, "closure_exhausted")):
            steps.append(seller_attempt(hour, source, role, kind))
            load(steps)
            assert not state["bots"]["alerts"]
            assert page.locator("#sellerResult").is_visible() == (kind != "success")
            assert page.locator("#sellerSourceBadge").is_visible()
            if kind == retry:
                capture("Сбой")
    unknown = dict(event(12), bots={"buyer": bot.buyer_evidence({
        "status": "unavailable", "reason": "buyer_source_RuntimeError", "finished_at": at(12)})})
    load([*history, unknown])
    assert not page.locator("#buyerAction").is_visible()
    assert not page.locator("#buyerSourceBadge").is_visible()
    capture("Не удалось проверить")
    history.append(event(12, access="login_required"))
    load(history)
    capture("Требуется вход")
    load([*history, buyer_code_prompt(13, with_error=True)])
    expect(page.locator("#buyerResult")).to_be_visible()
    expect(page.locator("#buyerAction")).to_be_visible()
    capture("Вход и сбой")
    history.append(buyer_code_prompt(13, with_error=False))
    load(history)
    expect(page.locator("#buyerResult")).to_be_hidden()
    expect(page.locator("#buyerAction")).to_have_text("Требуется вход")
    expect(page.locator("#buyerLast")).to_have_text("07.12, 15:00")
    info.focus()
    page.keyboard.press("Enter")
    expect(dialog).to_be_visible()
    expect(dialog.locator(".wb-close")).to_be_focused()
    expect(dialog.locator("#buyerDetails")).to_be_visible()
    expect(dialog.locator("#sellerDetails")).to_be_hidden()
    capture("Подробности", True)
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(info).to_be_focused()
    page.keyboard.press("Space")
    dialog.locator(".wb-close").click()
    expect(info).to_be_focused()
    info.locator("svg").click()
    expect(dialog).to_be_visible()
    page.mouse.click(4, 4)
    expect(dialog).to_be_hidden()
    page.set_viewport_size({"width": 360, "height": 740})
    capture("Узкий экран")
    page.locator("#buyerSourceCard").click(position={"x": 15, "y": 65})
    expect(dialog).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert dialog.evaluate("d => d.scrollWidth <= d.clientWidth + 1 && d.getBoundingClientRect().right <= innerWidth")
    page.keyboard.press("Escape")
    page.set_viewport_size({"width": 1080, "height": 840})
    state["seller_portal"]["transit_cost"]["coverage"].update(
        overall_status="degraded", last_error_status="response_missing", last_error="private_fixture_value")
    load(history)
    # Synthetic siblings only in this test. No demonstration data is shipped.
    page.evaluate("""() => {
      const grid = document.querySelector(".sources-grid");
      for (let i=3; i<=5; i++) {
        const tile = grid.firstElementChild.cloneNode(true);
        tile.removeAttribute("id");
        tile.querySelectorAll("[id]").forEach(node => node.removeAttribute("id"));
        tile.querySelector(".wb-info").firstChild.textContent = "Тестовый источник " + i;
        grid.appendChild(tile);
      }
    }""")
    cards = panel.locator("[data-source-card]")
    expect(cards).to_have_count(5)
    before = cards.evaluate_all("tiles => tiles.map(t => t.getBoundingClientRect().toJSON())")
    capture("Пять плиток")
    page.locator("#sellerSourceCard").click(position={"x": 16, "y": 66})
    expect(dialog).to_be_visible()
    expect(dialog.locator("#sellerDetails")).to_be_visible()
    assert "private_fixture_value" not in dialog.text_content()
    assert "Нет ответа WB" in dialog.inner_text()
    assert before == cards.evaluate_all("tiles => tiles.map(t => t.getBoundingClientRect().toJSON())")
    capture("Пять плиток с окном", True)
    page.keyboard.press("Escape")
    history.append(event(14, access="valid", success=at(14)))
    load(history)
    expect(page.locator("#buyerLast")).to_have_text("07.12, 18:00")
    assert not state["bots"]["alerts"]
    day["required"].update(complete=None, unresolved=1, unresolved_ids=[11])
    load(history, "Полнота дня неизвестна")
    assert "66/66" not in page.locator("#botDay").text_content()
    info.click()
    page.route("**/sources-sessions", lambda r: r.fulfill(status=503, json={"error": "private_fixture_value"}))
    page.locator("#buyerDetails [data-status-reload]").click()
    expect(page.locator("#buyerSourceError")).to_contain_text("Не удалось обновить")
    assert "private_fixture_value" not in panel.text_content()
    expect(page.locator("#buyerLast")).to_have_text("07.12, 18:00")
    expect(panel.locator(".wb-valid:visible, .wb-login:visible")).to_have_count(0)
    assert not errors, errors
    page.close()


def main(destination=None):
    with _SettingsServer() as server, sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        try:
            screens(browser, server, destination)
            check_alerts(browser, server)
            assert not any(method == "POST" for method, _ in server.calls)
        finally:
            browser.close()
    print("WB settings, permissions, notification ownership, revision, deep link and read state: OK")


if __name__ == "__main__":
    main()
