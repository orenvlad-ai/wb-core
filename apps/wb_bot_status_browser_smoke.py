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
    items = [dict(id=k, type="wb_bot", bot=k, title=k, detail="Войти", reason_revision="a")
             for k in ("seller", "buyer")]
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
    items[1].update(detail="Подтвердить", reason_revision="b")
    second.reload()
    second.wait_for_function("!document.querySelector('[data-notification-dot]').hidden")
    second.locator("[data-notification-bell]").click()
    expect(second.locator(".notification-item")).to_have_count(2)
    second.locator('[data-notification-id="buyer"] button').click()
    second.wait_for_url("**/*?bot=buyer#sources-sessions")
    items.pop()
    first.reload()
    expect(first.locator(".notification-item")).to_have_count(1)
    assert first.locator("[data-notification-dot]").get_attribute("hidden") is not None
    second.evaluate("localStorage.setItem('wbc:bot-notifications:offline', 'off')")
    expect(first.locator(".notification-item")).to_have_count(0)
    context.close()


def screens(browser, server, destination=None):
    page = browser.new_page(viewport={"width": 1366, "height": 840})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    state = _sources_payload("2026-12-14T12:10:00Z")
    page.route("**/sources-sessions", lambda r: r.fulfill(json=state))
    day = dict(date="2026-12-14", population=66, wallet=dict(covered=66), discount=dict(covered=66))
    day["required"] = dict(day, complete=True, unresolved=0)
    state["bots"].update(publication="confirmed", day=day["date"], coverage=day, received=day)
    for key in ("seller", "buyer"):
        state["bots"][key].update(verified_at="2026-12-14T12:04:00Z", last_success="2026-12-14T12:07:00Z")
    state["bots"]["buyer"]["tasks"] = [dict(name="Цены", date=day["date"], covered=66, expected=66, result="success")]
    for name, access, result, action in (
            ("Норма", "valid", "success", ""),
            ("Сбой", "valid", "failed", "Разобрать сбой"),
            ("Проверка", "unknown", "failed", "Проверить вход"),
            ("Нужен код", "two_factor_required", "failed", "Подтвердить вход")):
        card = state["bots"]["buyer"]
        card.update(access=access, result=result)
        card["tasks"][0].update(result=result, covered=66 if result=="success" else 0)
        page.goto(server.base_url + DEFAULT_SETTINGS_UI_PATH + "?state=" + access + result + "#sources-sessions")
        page.wait_for_function("document.querySelector('#botDay').textContent.includes('66/66')")
        expect(page.locator("#sellerSourceCard button:visible")).to_have_count(0)
        expect(page.locator("#buyerSourceCard button:visible")).to_have_count(int(bool(action)))
        if action:
            expect(page.locator("#buyerAction")).to_have_text(action)
        if destination:
            page.locator("#sourcesSessionsGroupPanel").screenshot(path=destination / ("Реализация " + name + ".png"))
    day["required"].update(complete=None, unresolved=1, unresolved_ids=[11])
    page.reload()
    page.wait_for_function("document.querySelector('#botDay').textContent.includes('Полнота дня неизвестна')")
    assert "66/66" not in page.locator("#botDay").inner_text()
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
