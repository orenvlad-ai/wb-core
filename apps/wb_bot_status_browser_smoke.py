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
    def reply(route):
        required = {item["bot"] for item in items}
        decisions = {key: {"at": len(history), "status": "required" if key in required else "confirmed"}
                     for key in ("seller", "buyer")}
        route.fulfill(json={"notifications": items + items, "decisions": decisions})
    context.route("**/sources-sessions?scope=alerts", reply)
    first, second = context.new_page(), context.new_page()
    for page in (first, second):
        page.goto(server.base_url + "/offline")
        expect(page.locator(".notification-item")).to_have_count(2)
        page.wait_for_function("!document.querySelector('[data-notification-dot]').hidden")
    first.locator("[data-notification-bell]").click()
    expect(second.locator("[data-notification-dot]")).to_have_js_property("hidden", False)
    first.keyboard.press("Escape")
    expect(first.locator("[data-notification-dot]")).to_have_js_property("hidden", False)
    history.append(event(2, access="two_factor_required"))
    items[:] = bot.project(history)["alerts"]
    second.reload()
    expect(second.locator(".notification-item")).to_have_count(2)
    expect(second.locator("[data-notification-dot]")).to_have_js_property("hidden", False)
    second.locator("[data-notification-bell]").click()
    state = _sources_payload("2026-12-16T18:00:00Z")
    state["bots"]["buyer"].update(access="login_required", needs_login=True)
    second.route("**/sources-sessions?scope=login", lambda r: r.fulfill(json=state))
    viewer = dict(status="awaiting_human", running=True, viewer_available=True, run_id="buyer-current")
    launches = []
    def opened(route):
        launches.append(route.request.url)
        route.fulfill(json=viewer)
    second.route("**" + http.DEFAULT_WB_BUYER_RECOVERY_START_PATH, opened)
    second.route("**" + http.DEFAULT_WB_BUYER_RECOVERY_STATUS_PATH + "*", lambda r: r.fulfill(json=viewer))
    second.locator('[data-notification-id="' + items[1]["id"] + '"] button').click()
    expect(second.locator("#buyerViewerFrame")).to_be_visible()
    assert len(launches) == 1 and not second.locator("#sellerViewerDialog").is_visible()
    history.append(dict(event(3, access="valid"), manual=True))
    items[:] = bot.project(history)["alerts"]
    first.reload()
    expect(first.locator(".notification-item")).to_have_count(1)
    expect(first.locator("[data-notification-dot]")).to_have_js_property("hidden", False)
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


def seller_surfaces(browser):
    from packages.adapters.seller_portal_login_surface import surface
    from types import SimpleNamespace
    page = browser.new_page()
    page.route("**/*", lambda route: route.abort())
    offline = SimpleNamespace(url="https://seller.wildberries.ru/search-analytics/my-search-queries", locator=page.locator)
    menu = "<nav>Поисковые запросы Период Артикул Переходы</nav>"
    report = "<main><h1>Мои поисковые запросы</h1> Период Артикул Переходы</main>"
    table = "<input type=search><table><tr><td>Введите код из СМС</td></tr></table>"
    cases = [
        (menu, "unverified_page"), (menu + report, "report"), (menu + report + table, "report"),
        (menu + table, "unverified_page"), ("<div hidden>" + report + "</div>", "unverified_page"),
        (report + "<form>Введите код<input inputmode=numeric></form>", "two_factor_required"),
        ("<form>Введите номер телефона<input type=tel></form>", "login_page"),
        ("<div role=dialog>Подтвердите, что вы не робот <button>ОК</button></div>", "security_challenge"),
        ("<div>Доступ запрещён</div>", "access_denied"),
    ]
    for html, expected in cases:
        page.set_content(html)
        result = surface(offline)
        assert result == expected, (html, result, expected)
    page.close()
    print("Seller surfaces in isolated Chromium", len(cases))


def screens(browser, server, destination=None):
    from apps import seller_portal_relogin_session as seller, wb_buyer_chrome_price as chrome
    from apps.sheet_vitrina_v1_web_vitrina_browser_smoke import LocalWebVitrinaFixtureServer
    from packages.application.registry_upload_http_entrypoint import SellerPortalRecoveryController
    from packages.application import wb_login as login
    from packages.application.business_data_heavy_admission import heavy_admitted
    from datetime import datetime, timedelta, timezone
    import threading
    from unittest.mock import patch
    fixture = LocalWebVitrinaFixtureServer(with_ready_snapshot=False, now=datetime(2026, 12, 17, 7, 53, 11, tzinfo=timezone.utc))
    from apps.metric_directory_browser_smoke import current_user
    with fixture as base, patch.object(http, "_web_auth_config", return_value={"configured": True, "enabled": True}), \
         patch.object(http, "_authenticated_web_user", side_effect=current_user):
        entry, root = fixture.entrypoint, fixture.runtime_dir
        state = root / "seller"
        state.mkdir()
        config = seller.ReloginSessionConfig(state_dir=state, storage_state_path=state / "saved.json",
                                             canonical_supplier_id="correct")
        config.storage_state_path.write_text('{"cookies":[]}')
        seller._write_status(config, {"run_id": "previous", "status": "stopped"})
        entry.seller_portal_recovery = SellerPortalRecoveryController(config_factory=lambda: config)
        calls = []
        errors = []
        ready = threading.Event()
        page = browser.new_page(viewport={"width": 1150, "height": 800}, extra_http_headers={"X-Test-Role":"admin"})
        page.set_default_timeout(7500)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
        path = base + DEFAULT_SETTINGS_UI_PATH + "#sources-sessions"
        frame = page.frame_locator("[data-settings-embed-frame]")
        panel = frame.locator("#sourcesSessionsGroupPanel")

        def save(name):
            if destination:
                panel.screenshot(path=destination / (name + ".png"))

        def read_seller(*args, **kwargs):
            calls.append("seller")
            assert ready.wait(timeout=6)
            return dict(ok=True, status="ok", reason="valid", checked_at=fixture.now.isoformat(),
                        supplier_context={"current_supplier_id":"correct"})

        def reader(_root, command, **kwargs):
            assert "check-login" in command and "read-batch" not in command
            calls.append("buyer")
            row = dict(nm_id=1, authenticated_session_proof=True, session_checked_at=fixture.now.isoformat(),
                       status="access_confirmed")
            return json.dumps(row) + "\n" + json.dumps({"event":"cycle_context_final"}), 0

        def record(key, access, *, delta=0):
            login.record(root, key, access, (fixture.now + timedelta(seconds=delta)).isoformat(),
                         login.profile(entry, key), "fixture")

        with patch.object(seller, "probe_storage_state", side_effect=read_seller), \
             patch.object(chrome, "run_inherited_reader", side_effect=reader), \
             patch.object(chrome, "_generation_without_probe", return_value={"auth_run_reference":"a","profile_reference":"b"}):
            # Stale confirmations, a real busy lease and two different working
            # reads. No fresh price or completed publication is required.
            folder = root / "sheet-vitrina-cycles"
            folder.mkdir(exist_ok=True)
            reads = {"seller":"2026-12-17T07:26:20Z", "buyer":"2026-12-17T07:23:57Z"}
            receipt = dict(trigger_kind="scheduled", slot_utc="2026-12-17T07:00:00Z",
                           status="degraded", stages=[], business_date="2026-12-17",
                           wb_bots={key:dict(result="partial", last_success=stamp) for key,stamp in reads.items()})
            (folder / ("c"*32 + ".json")).write_text(json.dumps(receipt))
            with heavy_admitted(root, operation="cycle"):
                for key in reads:
                    record(key, "valid", delta=-800)
                with page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith("?scope=login")):
                    page.goto(path, wait_until="domcontentloaded")
                expect(panel.locator(".wb-check:visible")).to_have_text(["Ожидаем проверки"] * 2)
                expect(panel.locator(".wb-session:visible")).to_have_text([
                    "Последний успешный сеанс · 17.12.2026, 11:26",
                    "Последний успешный сеанс · 17.12.2026, 11:23"])
                assert not panel.locator(".wb-valid:visible,button:visible").count()
                assert not calls and not login.alerts(root)["notifications"]
                save("10-busy")
                print("Busy cycle, 2 expired confirmations, 2 last read times, no probes, no login requests")
            record("seller", "unknown", delta=-100)
            record("buyer", "valid", delta=-400)
            page.goto(path, wait_until="domcontentloaded")
            expect(panel).to_be_visible()
            expect(panel.locator("#sellerSourceBadge")).to_be_hidden()
            panel.evaluate("() => window.dispatchEvent(new Event('focus'))")
            assert seller._read_status(config.status_path)["status"] == "stopped"
            ready.set()
            try:
                expect(panel.locator(".wb-valid:visible")).to_have_count(2, timeout=10000)
            except AssertionError:
                print("Fixture requests", calls, login.cards(entry), errors)
                raise
            assert sorted(calls) == ["buyer","seller"], calls
            save("01-confirmed")
            page.reload(wait_until="domcontentloaded")
            expect(panel.locator(".wb-valid:visible")).to_have_count(2)
            frame.locator('[data-settings-group-button="notifications"]').click()
            frame.locator("[data-system-group]").click()
            frame.locator('[data-settings-group-button="sources-sessions"]').click()
            expect(panel.locator(".wb-valid:visible")).to_have_count(2)
            assert sorted(calls) == ["buyer","seller"], calls
            assert not panel.locator("button:visible").count()
            # New interpreter reads durable facts, without copying state into memory.
            import subprocess
            recovered = subprocess.check_output([sys.executable, "-c",
                "import sys;from packages.application.wb_login import read;print(read(sys.argv[1],'seller')['access'])", str(root)])
            assert recovered.strip() == b"valid"
            fixture.now += timedelta(seconds=2)
            record("seller","login_required")
            record("buyer","two_factor_required")
            page.reload(wait_until="domcontentloaded")
            expect(panel.locator(".wb-login:visible")).to_have_count(2)
            expect(panel.locator(".wb-login:visible")).to_have_text(["Требуется вход"] * 2)
            assert not panel.locator(".wb-valid:visible").count()
            save("02-login")
            # Go through the complete shell and embedded settings page.
            # Trap all viewer traffic. No real start, browser or SMS.
            viewer = dict(run_id="seller-test", running=True, viewer_owned=True,
                          viewer_available=True, status="awaiting_login")
            starts = []
            def open_fixture(route):
                starts.append(route.request.url)
                route.fulfill(json=viewer)
            page.route("**" + http.DEFAULT_SELLER_PORTAL_RECOVERY_START_PATH, open_fixture)
            page.route("**" + http.DEFAULT_WB_BUYER_RECOVERY_START_PATH, open_fixture)
            page.route("**" + http.DEFAULT_SELLER_PORTAL_RECOVERY_STATUS_PATH + "*", lambda r: r.fulfill(json=viewer))
            page.route("**" + http.DEFAULT_WB_BUYER_RECOVERY_STATUS_PATH + "*", lambda r: r.fulfill(json=viewer))
            page.route("**" + http.DEFAULT_SELLER_PORTAL_VIEWER_PREFIX + "*", lambda r: r.fulfill(body="WB fixture"))
            page.route("**" + http.DEFAULT_WB_BUYER_VIEWER_PREFIX + "*", lambda r: r.fulfill(body="WB fixture"))
            alert_id = next(item["id"] for item in login.alerts(root)["notifications"] if item["bot"] == "seller")
            page.locator("[data-notification-bell]").click()
            page.locator('[data-notification-id="' + alert_id + '"] button').click()
            expect(frame.locator("#sellerViewerFrame")).to_be_visible()
            assert len(starts) == 1 and not frame.locator("#buyerViewerDialog").is_visible()
            fixture.now += timedelta(seconds=2)
            record("seller","valid")
            record("seller","login_required", delta=-1)
            record("buyer","unknown")
            viewer.update(status="completed", running=False)
            expect(frame.locator("#sellerViewerDialog")).to_be_hidden()
            expect(panel.locator("#sellerSourceBadge")).to_be_visible()
            expect(page.locator('[data-notification-id="' + alert_id + '"]')).to_have_count(0)
            expect(page.locator(".notification-item")).to_have_count(1)
            print("Seller bell -> nested settings -> viewer -> automatic close -> only buyer incident retained")
            expect(panel.locator("#buyerAction")).to_be_visible()
            save("03-recovered")
            page.set_viewport_size({"width":375,"height":750})
            assert panel.evaluate("el=>el.scrollWidth <= el.clientWidth")
            save("04-mobile")
            fixture.now += timedelta(seconds=2)
            record("seller","unknown")
            page.reload(wait_until="domcontentloaded")
            expect(panel.locator("#buyerAction")).to_be_visible()
            expect(panel.locator("#sellerSourceBadge")).to_be_hidden()
            expect(panel.locator("#sellerAction")).to_be_hidden()
            expect(panel.locator("#sellerSession")).to_contain_text("11:26")
            save("05-unknown")
            viewer.update(run_id="buyer-test", running=True, status="awaiting_human")
            panel.locator("#buyerAction").click()
            expect(frame.locator("#buyerViewerFrame")).to_be_visible()
            assert len(starts) == 2 and starts[-1].endswith(http.DEFAULT_WB_BUYER_RECOVERY_START_PATH)
            expect(panel.locator("#buyerSourceBadge")).to_be_hidden()
            expect(page.locator(".notification-item")).to_have_count(1)
            fixture.now += timedelta(seconds=2)
            record("buyer", "valid")
            viewer.update(status="completed", running=False)
            expect(frame.locator("#buyerViewerDialog")).to_be_hidden()
            expect(panel.locator("#buyerSourceBadge")).to_be_visible()
            expect(page.locator(".notification-item")).to_have_count(0)
            expect(page.locator("[data-notification-dot]")).to_have_js_property("hidden", True)
            expect(panel.locator("#sellerSourceCheck")).to_be_visible()
            save("11-buyer-recovered")
            print("Buyer card -> manual step -> automatic close -> no alerts, seller still inconclusive")
            # The confirmed recovery closes the request even if the profile
            # changes before the next render. It cannot prove the new profile.
            def refresh():
                with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("?scope=login")):
                    panel.evaluate("() => window.dispatchEvent(new Event('focus'))")
                page.evaluate("() => window.dispatchEvent(new Event('focus'))")

            with heavy_admitted(root, operation="cycle"):
                fixture.now += timedelta(seconds=2)
                for key in reads:
                    record(key, "login_required")
                refresh()
                expect(panel.locator(".wb-login:visible")).to_have_count(2)
                expect(page.locator(".notification-item")).to_have_count(2)
                fixture.now += timedelta(seconds=2)
                for key in reads:
                    record(key, "valid")
                with patch.object(login, "profile", side_effect=lambda _, key: "" if key == "seller" else "new"):
                    refresh()
                    expect(page.locator(".notification-item")).to_have_count(0)
                    expect(panel.locator(".wb-check:visible")).to_have_count(2)
                    expect(panel.locator(".wb-session:visible")).to_have_count(2)
                    assert not panel.locator(".wb-valid:visible,button:visible").count()
                    assert sorted(calls) == ["buyer", "seller"]
                    save("16-profile-changed")
                print("Both incidents resolved before profile loss/change, no false badge or extra probes")
            assert not errors, errors
            page.close()
            print("Stopped run -> background access -> automatic screen update -> F5 -> return -> new process", calls)


def polling(browser, base, destination):
    from packages.application import wb_login
    from tempfile import TemporaryDirectory
    from datetime import datetime, timezone, timedelta
    with TemporaryDirectory() as directory:
        root = Path(directory)
        markup, path = alerts_path(["settings"])
        body = markup[markup.index('<div class="operational-notifications"'):].split("</header>")[0]
        js = (Path(http.__file__).parent / "templates/sheet_vitrina_v1_fbo_notifications.js").read_text()
        prefs = "/fixture-prefs"
        config = dict(user_config_key="polling", notification_prefs_path=prefs, wb_bot_notifications_path=path,
                      settings_path=DEFAULT_SETTINGS_UI_PATH)
        style = "".join(re.findall(r"<style>.*?</style>", markup, re.S))
        html = style + body + "<script>const WEB_VITRINA_CONFIG=" + json.dumps(config) + ";" + js + "</script>"
        page = browser.new_page()
        page.clock.install()
        page.clock.pause_at(datetime.now(timezone.utc) + timedelta(seconds=1))
        calls = []
        error = False
        def route(request):
            url = request.request.url
            if url == base + "/bell":
                return request.fulfill(content_type="text/html; charset=utf-8", body=html)
            calls.append(url)
            if url == base + prefs:
                return request.fulfill(json={"channels":{"bots":True}, "values":{"bots":True}})
            if url == base + path:
                if error:
                    return request.fulfill(status=503, json={})
                return request.fulfill(json=wb_login.alerts(root))
            return request.abort()
        page.route("**/*", route)
        page.goto(base + "/bell")
        count = page.locator("[data-notification-count]")
        dot = page.locator("[data-notification-dot]")
        expect(count).to_have_text("Требуют действия · 0")
        initial = len(calls)
        wb_login.record(root, "seller", "login_required", at(1), "s", "source")
        page.clock.fast_forward(30001)
        expect(count).to_have_text("Требуют действия · 1")
        expect(dot).to_have_js_property("hidden", False)
        assert calls[initial:] == [base + path], calls
        page.locator("[data-notification-bell]").click()
        expect(dot).to_have_js_property("hidden", True)
        page.keyboard.press("Escape")
        expect(dot).to_have_js_property("hidden", False)
        wb_login.record(root, "seller", "two_factor_required", at(2), "s", "source")
        wb_login.record(root, "seller", "unknown", at(3), "s", "source")
        page.reload()
        expect(count).to_have_text("Требуют действия · 1")
        expect(dot).to_have_js_property("hidden", False)
        error = True
        page.clock.fast_forward(30001)
        expect(page.locator("[data-notification-feedback]")).to_contain_text("Не удалось")
        expect(count).to_have_text("Требуют действия · 1")
        error = False
        wb_login.record(root, "buyer", "security_challenge", at(4), "b", "source")
        page.evaluate("window.dispatchEvent(new Event('online'))")
        expect(count).to_have_text("Требуют действия · 2")
        if destination:
            page.locator("[data-notification-bell]").click()
            page.locator("[data-notification-panel]").screenshot(path=destination / "06-bell.png")
            page.keyboard.press("Escape")
        else:
            expect(dot).to_have_js_property("hidden", False)
        page.evaluate("Object.defineProperty(document, 'hidden', {value:true, configurable:true})")
        before = len(calls)
        page.clock.fast_forward(90000)
        assert len(calls) == before
        wb_login.record(root, "seller", "valid", at(5), "s", "recovery")
        wb_login.record(root, "seller", "login_required", at(4), "s", "late")
        page.evaluate("delete document.hidden; document.dispatchEvent(new Event('visibilitychange'))")
        expect(count).to_have_text("Требуют действия · 1")
        expect(page.locator(".notification-item")).to_contain_text("Покупатель")
        # Registration just after a poll, followed by one failed status GET.
        # Waiting a second full interval would cost 60 s plus latency.
        wb_login.record(root, "seller", "login_required", at(6), "s", "source")
        error = True
        before = len(calls)
        page.clock.fast_forward(30001)
        expect(page.locator("[data-notification-feedback]")).to_contain_text("Не удалось обновить уведомления WB")
        expect(count).to_have_text("Требуют действия · 1")
        error = False
        page.clock.fast_forward(5000)
        expect(count).to_have_text("Требуют действия · 2", timeout=2000)
        assert calls[before:] == [base + path] * 2
        page.close()
        print("Bell: 30000ms virtual worst phase, one status GET, read/code/error/reconnect/hidden/tab return OK")


def mixed_bell(browser, base, destination=None):
    """A slow FBO or ads response must not occupy the WB poll or hide its dot."""
    from datetime import datetime, timedelta, timezone
    from packages.application import wb_login
    from tempfile import TemporaryDirectory
    import sqlite3

    markup, path = alerts_path(["settings", "supply", "ads"])
    body = markup[markup.index('<div class="operational-notifications"'):].split("</header>")[0]
    style = "".join(re.findall(r"<style>.*?</style>", markup, re.S))
    code = (Path(http.__file__).parent / "templates/sheet_vitrina_v1_fbo_notifications.js").read_text()
    config = dict(user_config_key="test-owner", notification_prefs_path="/prefs", wb_bot_notifications_path=path,
                  allowed_tabs=["ads", "factory-order"], fbo_notifications_path="/fbo",
                  wb_bot_preferences_path="/prefs?scope=bots", settings_path=DEFAULT_SETTINGS_UI_PATH)
    html = style + body + "<script>const WEB_VITRINA_CONFIG=" + json.dumps(config) + ";" + code + "</script>"
    with TemporaryDirectory() as folder:
        root = Path(folder)
        db = sqlite3.connect(root / "warehouse.sqlite")
        db.execute("CREATE TABLE stock(id)")
        db.execute("BEGIN EXCLUSIVE")
        db.execute("INSERT INTO stock VALUES (1)")
        blocked, requests, errors = {}, [], []
        enabled, permitted = True, True
        bad_preference = None
        override = None
        slow = True
        hold_bots = False
        fbo, ads = [], []
        ads_scope, ads_failed, ads_enabled, ads_allowed = "owner-shop", False, True, True
        ads_at = "2026-12-17T11:15:00+04:00"
        ads_status = 200
        hold_prefs = False
        def respond(route):
            nonlocal hold_prefs
            url = route.request.url
            if url.startswith(base + "/view"):
                return route.fulfill(body=html, content_type="text/html; charset=utf-8")
            requests.append(url)
            if url == base + path:
                if hold_bots:
                    blocked["wb"] = route
                    return
                return route.fulfill(json=override if override is not None else wb_login.alerts(root))
            if url == base + "/prefs?scope=bots":
                if bad_preference is not None:
                    return route.fulfill(status=bad_preference, json={"channels":{}, "values":{}})
                return route.fulfill(json={"channels":{"bots":permitted},"values":{"bots":enabled}})
            if url == base + "/prefs":
                if hold_prefs:
                    hold_prefs = False
                    blocked["prefs"] = route
                    route.request.frame.evaluate("document.body.dataset.held = 'yes'")
                    return
                if slow and "ads" in route.request.frame.url:
                    blocked["ads"] = route
                    return
                prefs = dict(channels={"ads": ads_allowed, "fbo": True}, values={"fbo": True, "ads": ads_enabled})
                if ads_allowed and ads_enabled:
                    prefs["ads_scope"] = ads_scope
                    if ads_failed:
                        prefs["ads_unavailable"] = True
                    else:
                        prefs.update(ads=ads, ads_checked_at=ads_at)
                return route.fulfill(status=ads_status, json=prefs if ads_status == 200 else {})
            if url == base + "/fbo":
                if slow:
                    blocked["fbo"] = route
                    return
                return route.fulfill(json={"notifications": fbo})
            return route.abort()

        def check(page, number, visible):
            expect(page.locator("[data-notification-panel]")).to_be_hidden()
            expect(page.locator(".notification-item")).to_have_count(number)
            expect(page.locator("[data-notification-dot]")).to_have_js_property("hidden", not visible)
            if visible:
                expect(page.locator("[data-notification-dot]")).to_be_visible()

        def pulse(page):
            with page.expect_response(base + path) as result:
                page.clock.fast_forward(30001)
            result.value.body()

        def record(key, access, hour):
            wb_login.record(root, key, access, at(hour), key, "source")

        pages = []
        for kind in ("ads", "fbo"):
            page = browser.new_page(viewport={"width":900, "height":550})
            pages.append(page)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(4000)
            page.clock.install()
            page.clock.pause_at(datetime.now(timezone.utc) + timedelta(seconds=1))
            page.route("**/*", respond)
            with page.expect_response(base + path):
                page.goto(base + "/view-" + kind, wait_until="domcontentloaded")
            check(page, 0, False)
        assert set(blocked) == {"ads", "fbo"}
        before = len(requests)
        record("seller", "login_required", 1)
        record("buyer", "login_required", 1)
        original = wb_login.alerts(root)
        for page in pages:
            pulse(page)
            check(page, 2, True)
        assert requests[before:] == [base + path] * 2, requests[before:]
        assert db.in_transaction and not errors
        db.rollback()
        db.close()
        print("Closed bell, slow ads and FBO simultaneously, exclusive warehouse lock, 2 active pages, 30s + response")
        slow = False
        for route in blocked.values():
            respond(route)
        page, other = pages
        other.close()
        bell = page.locator("[data-notification-bell]")
        bell.click()
        page.keyboard.press("Escape")
        check(page, 2, True)
        if destination:
            bell.screenshot(path=destination / "07-closed-two.png")

        def reload():
            with page.expect_response(base + path):
                page.reload(wait_until="domcontentloaded")

        bad_preference = 200
        with page.expect_response(base + path):
            page.evaluate("window.dispatchEvent(new Event('focus'))")
        check(page, 2, True)
        bad_preference = 503
        override = {"notifications":[]}
        reload()
        check(page, 2, True)
        bad_preference = override = None
        record("seller", "two_factor_required", 2)
        record("seller", "unknown", 3)
        record("buyer", "unknown", 3)
        reload()
        check(page, 2, True)
        for override in ({}, {"notifications":[]}, {"notifications":original["notifications"][:1]},
                         {"notifications":[], "unavailable":["buyer"],
                          "decisions":{"buyer":{"status":"confirmed","at":1}, "seller":{"status":"unknown"}}}):
            pulse(page)
            check(page, 2, True)
        reload()
        check(page, 2, True)
        override = None
        record("buyer", "valid", 4)
        record("buyer", "two_factor_required", 2)
        with page.expect_response(base + path):
            page.evaluate("window.dispatchEvent(new Event('online'))")
        check(page, 1, True)
        expect(page.locator(".notification-item")).to_contain_text("Продавец WB")
        if destination:
            bell.screenshot(path=destination / "08-closed-one.png")
        override = original
        pulse(page)
        check(page, 1, True)
        override = None
        record("seller", "valid", 5)
        confirmed = wb_login.alerts(root)
        pulse(page)
        check(page, 0, False)
        if destination:
            bell.screenshot(path=destination / "09-closed-zero.png")
        # A pending GET must not swallow recovery from the settings iframe.
        record("buyer", "login_required", 5)
        pulse(page)
        check(page, 1, True)
        old = wb_login.alerts(root)
        page.evaluate("""() => {
          const frame = document.createElement('iframe');
          frame.setAttribute('data-settings-embed-frame','');
          document.body.appendChild(frame);
        }""")
        hold_bots = True
        before = requests.count(base + path)
        page.clock.fast_forward(30001)
        page.wait_for_function("document.querySelector('iframe').contentWindow != null")
        record("buyer", "valid", 6)
        page.evaluate("""() => window.dispatchEvent(new MessageEvent('message', {
          origin:location.origin, source:document.querySelector('[data-settings-embed-frame]').contentWindow,
          data:{type:'wbc_login_finished'}
        }))""")
        assert requests.count(base + path) == before + 1
        hold_bots = False
        blocked.pop("wb").fulfill(json=old)
        check(page, 0, False)
        assert requests.count(base + path) == before + 2
        print("Recovery during delayed WB GET: immediately re-read once, no concurrent requests")
        record("seller", "login_required", 6)
        pulse(page)
        check(page, 1, True)
        override = confirmed
        pulse(page)
        check(page, 1, True)
        override = None
        # A failure to read both campaign snapshots is HTTP 200 without ads.
        # The seller still needs login. Keep the action count and SKU count.
        def focus():
            with page.expect_response(base + "/prefs") as response:
                page.evaluate("window.dispatchEvent(new Event('focus'))")
            response.value.body()

        count = page.locator("[data-notification-count]")
        ad = page.locator("[data-notification-id=ads]")
        date = "Проверено 17.12.2026 в 11:15 · Тбилиси"
        item = dict(id="ads", type="ads", reason_revision="1", title="У 3 SKU нет активной кампании в поиске",
                    detail=date, rows=[dict(nm_id=123, name="private-row")])
        ads.append(item)
        focus()
        check(page, 2, True)
        ads_failed = True
        focus()
        expect(page.locator("[data-notifications]")).to_contain_text("Не удалось")
        expect(count).to_have_text("Требуют действия · 2")
        expect(ad).to_contain_text("У 3 SKU")
        expect(ad).to_contain_text(date)
        bell.click()
        expect(ad).to_contain_text("Не удалось")
        if destination:
            page.locator("[data-notification-panel]").screenshot(path=destination / "17-ads-outage.png")
        page.keyboard.press("Escape")
        reload()
        expect(ad).to_contain_text(date)
        check(page, 2, True)
        assert not page.evaluate("JSON.stringify([localStorage,sessionStorage]).includes('private-row')")
        for outcome in ("empty", "disabled", "forbidden", "shop", "principal"):
            ads_failed = False
            focus()
            expect(ad).to_have_count(1)
            expect(ad).not_to_contain_text("Не удалось")
            ads_failed = outcome != "empty"
            if outcome == "empty":
                ads.clear()
            ads_enabled, ads_allowed = outcome != "disabled", outcome != "forbidden"
            ads_scope = "other-shop" if outcome == "shop" else "owner-shop"
            ads_status = 412 if outcome == "principal" else 200
            focus()
            check(page, 1, True)
            expect(count).to_have_text("Требуют действия · 1")
            expect(ad).to_have_count(0)
            ads_enabled = ads_allowed = ads_failed = True
            ads_scope, ads_status = "owner-shop", 200
            ads[:] = [item]
            focus()
            expect(page.locator("[data-notification-feedback]")).to_contain_text("Не удалось")
            check(page, 1, True)
        print("Ads outage, retained date, 2 actions, 3 SKU, F5, accepted empty, disabled, rights, shop, principal: OK")
        ads_failed = False
        # A newer GET can serve an older backup, even as the first read after F5.
        notices = page.locator("[data-notifications]")
        recent = dict(item, detail="Проверено 17.12.2026 в 14:30 · Тбилиси")
        older = dict(item, detail="Проверено 17.12.2026 в 11:30 · Тбилиси")
        for active in (False, True):
            ads_scope = "active-shop" if active else "empty-shop"
            ads_at = "2026-12-17T14:30:00.123456+04:00"
            ads[:] = [recent] if active else []
            focus()
            expect(notices).not_to_contain_text("Не удалось")
            check(page, 1 + int(active), True)
            ads_at = "2026-12-17T11:30:00+04:00"
            ads[:] = [] if active else [older]
            for step in (focus, reload):
                step()
                expect(notices).to_contain_text("Не удалось")
                check(page, 1 + int(active), True)
                expect(count).to_have_text("Требуют действия · " + str(1 + int(active)))
                expect(ad).to_have_count(int(active))
                if active:
                    expect(ad).to_contain_text("14:30")
                    expect(ad.locator("button")).to_be_disabled()
            ads_failed = True
            focus()
            check(page, 1 + int(active), True)
            ads_failed = False
            ads_at = "2026-12-17T10:30:00.123455Z"  # one microsecond older
            focus()
            check(page, 1 + int(active), True)
            ads_at = "2026-12-17T11:30:00Z"  # 15:30 in Tbilisi
            ads[:] = [] if active else [dict(item, detail="Проверено в 15:30")]
            focus()
            expect(notices).not_to_contain_text("Не удалось")
            check(page, 2 - int(active), True)
        print("Ads backup: accepted empty and active retained through F5, older result, outage and recovery: OK")
        ads_scope, ads_at = "owner-shop", "2026-12-17T11:15:00+04:00"
        ads[:] = [item]
        page.evaluate("""document.body.insertAdjacentHTML('beforeend',
            '<button data-unified-tab-button="sku-management"></button>' +
            '<button data-sku-management-subtab="ads"></button><div data-sku-management-subpanel="ads"></div>')""")
        products = page.locator("#notification-products")
        open_list = ad.locator("button")

        # The click itself re-reads preferences. Neither an older backup nor
        # a change of shop may open rows for the previously displayed action.
        with page.expect_response(base + "/prefs"):
            bell.click()
        expect(open_list).to_be_enabled()
        ads_at = "2026-12-17T10:00:00+04:00"
        ads[:] = [dict(item, detail="Проверено в 10:00")]
        open_list.click()
        expect(open_list).to_be_disabled()
        expect(ad).to_contain_text(date)
        expect(products).to_have_count(0)
        ads_at = "2026-12-17T11:15:00+04:00"
        ads[:] = [item]
        focus()
        expect(open_list).to_be_enabled()
        ads_scope, ads_at = "other-shop", "2026-12-17T10:00:00+04:00"
        ads[:] = [dict(item, detail="Проверено в 10:00")]
        open_list.click()
        expect(ad).to_contain_text("10:00")
        expect(products).to_have_count(0)
        open_list.click()
        expect(products).to_contain_text("10:00")
        ads_scope, ads_at = "owner-shop", "2026-12-17T11:15:00+04:00"
        ads[:] = [item]
        focus()
        expect(products).to_have_count(0)
        print("Product access rechecked on click, scope change discards prior list and timestamp: OK")

        def delay(action):
            nonlocal hold_prefs
            hold_prefs = True
            page.evaluate("delete document.body.dataset.held")
            action()
            expect(page.locator("body")).to_have_attribute("data-held", "yes")

        def release(status, payload=None):
            with page.expect_response(base + "/prefs") as old:
                blocked.pop("prefs").fulfill(status=status, json=payload or {
                    "channels": {"ads": True, "fbo": True}, "values": {}, "ads_scope": "owner-shop",
                    "ads": [dict(item, title="Старый список")], "ads_checked_at": "2026-12-17T10:00:00+04:00"})
            old.value.body()
            page.clock.run_for(20)

        def refresh():
            page.evaluate("window.dispatchEvent(new Event('focus'))")

        for old_action, status in ((open_list.click, 200), (refresh, 503)):
            with page.expect_response(base + "/prefs"):
                bell.click()
            expect(open_list).to_be_enabled()
            delay(old_action)
            open_list.click()
            expect(products).to_contain_text("У 3 SKU")
            release(status)
            expect(products).to_contain_text("У 3 SKU")
            products.locator("button").click()
            expect(products).to_have_count(0)
        # A failed newer product request must not hide a pending access denial.
        with page.expect_response(base + "/prefs"):
            bell.click()
        for status, payload in ((200, {"channels": {"fbo": True}, "values": {}}),
                                (200, {"channels": {"ads": True, "fbo": True}, "values": {"ads": False}}),
                                (412, {"error": "user_config_principal_changed"})):
            delay(refresh)
            ads_status = 503
            open_list.click()
            expect(ad).to_contain_text("Не удалось")
            if status == 200:
                with page.expect_response(base + "/fbo"):
                    release(status, payload)
            else:
                release(status, payload)
            expect(ad).to_have_count(0)
            assert not page.evaluate("sessionStorage.getItem('wbc:ads:last:v1')")
            ads_status = 200
            focus()
            expect(open_list).to_be_enabled()
        open_list.click()
        expect(products).to_contain_text("У 3 SKU")
        bad_preference = 412
        with page.expect_response(lambda r: r.url == base + "/prefs?scope=bots" and r.status == 412):
            delay(refresh)
        expect(products).to_have_count(0)
        expect(ad).to_have_count(0)
        release(200)
        expect(ad).to_have_count(0)
        bad_preference = None
        print("Delayed HTTP 200/412 denials with 503, FBO, overlapping product clicks, principal change: OK")
        fbo.append(dict(id="supply", type="shortage", reason_revision="1"))
        reload()
        check(page, 3, True)
        bell.click()
        page.keyboard.press("Escape")
        check(page, 3, True)
        record("seller", "valid", 7)
        pulse(page)
        check(page, 2, False)
        for row in (fbo[0], ads[0]):
            row["reason_revision"] = "2"
            reload()
            check(page, 2, True)
            bell.click()
            page.keyboard.press("Escape")
            check(page, 2, False)
        record("buyer", "login_required", 8)
        pulse(page)
        check(page, 3, True)
        ads[0]["reason_revision"] = "3"
        reload()
        expect(page.locator("[data-notification-id=ads]")).to_have_count(1)
        record("buyer", "valid", 9)
        pulse(page)
        check(page, 2, True)
        bell.click()
        page.keyboard.press("Escape")
        check(page, 2, False)
        record("seller", "login_required", 10)
        pulse(page)
        check(page, 3, True)
        for enabled, permitted in ((False, True), (True, False)):
            previous = requests.count(base + path)
            with page.expect_response(base + "/prefs?scope=bots"):
                page.reload(wait_until="domcontentloaded")
            check(page, 2, False)
            page.clock.fast_forward(61000)
            assert requests.count(base + path) == previous
        enabled = permitted = True
        reload()
        check(page, 3, True)
        for bad_preference in (403, 503):
            with page.expect_response(base + "/prefs?scope=bots"):
                page.reload(wait_until="domcontentloaded")
            check(page, 2, False)
        bad_preference = None
        reload()
        check(page, 3, True)
        assert not errors, errors
        page.close()
        print("Two requests, read, F5, OTP, uncertain, partial responses, reconnect, stale snapshots, 2/1/0, FBO+ads, off/no rights: OK")


def main(destination=None):
    with _SettingsServer() as server, sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        try:
            seller_surfaces(browser)
            screens(browser, server, destination)
            check_alerts(browser, server)
            polling(browser, server.base_url, destination)
            mixed_bell(browser, server.base_url, destination)
        finally:
            browser.close()
    print("WB settings, permissions, notification ownership, revision, deep link and read state: OK")


if __name__ == "__main__":
    main()
