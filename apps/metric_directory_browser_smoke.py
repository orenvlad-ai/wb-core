"""Two synthetic operators on one loopback fixture. No marketplace connections."""
from pathlib import Path
from importlib.util import find_spec
import os
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright, expect
from apps.sheet_vitrina_v1_settings_sources_sessions_browser_smoke import _launch_chromium
from apps.sheet_vitrina_v1_web_vitrina_browser_smoke import LocalWebVitrinaFixtureServer, _set_metric_display_status
from apps.fbo_notifications_ui_http_smoke import NotificationFixture
from packages.adapters import registry_upload_http_entrypoint as http
from packages.application.search_campaign_alerts import SearchCampaignAlerts


def shot(page, name):
    folder = os.getenv("WBC_METRIC_SCREENSHOTS")
    if folder:
        page.screenshot(path=str(Path(folder) / (name + ".png")))


def current_user(handler, config):
    admin = handler.headers.get("X-Test-Role") == "admin"
    return dict(username="test_admin" if admin else "test_operator", role="admin" if admin else "operator",
                allowed_sections=["settings", "vitrina", "supply"] + (["ads", "sku_management"] if admin else []),
                display_name="Test", manage_users=admin)


@patch.dict(os.environ, {"SELLER_PORTAL_CANONICAL_SUPPLIER_ID": ""})
def run():
    fixture = LocalWebVitrinaFixtureServer(with_ready_snapshot=True, ready_days=2)
    with fixture as base, sync_playwright() as pw, \
            patch.object(http, "_web_auth_config", return_value={"configured": True, "enabled": True}), \
            patch.object(http, "_authenticated_web_user", side_effect=current_user):
        notifications = NotificationFixture()
        fixture.entrypoint.handle_fbo_notifications_request = notifications.notifications
        browser = _launch_chromium(pw)
        errors = []
        interruptions = []
        test_alerts = None

        def context(role):
            ctx = browser.new_context(viewport={"width": 1200, "height": 880}, extra_http_headers={"X-Test-Role": role})
            def route_request(route):
                url = route.request.url
                if not url.startswith(base + "/"):
                    return route.abort()
                if url == base + http.DEFAULT_SHEET_ADS_SKUS_PATH:
                    return route.fulfill(json={
                        "contract_name": "sheet_vitrina_v1_ads_skus",
                        "rows": [dict(nm_id=123, our_sku="TEST-123", display_name="Clean",
                                      campaign_count=0, status="no_campaigns")],
                    })
                if "/v1/sheet-vitrina-v1/ads/" in url:
                    return route.fulfill(json={"items": []})
                if role == "admin" and test_alerts is not None and url.endswith("/sources-sessions?scope=alerts"):
                    decision = {"status": "required", "at": 1} if test_alerts else {"status": "confirmed", "at": 3}
                    return route.fulfill(json={"notifications": test_alerts * 2, "decisions": {"buyer": decision}})
                if role == "admin" and interruptions and url.endswith(http.DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH):
                    return route.fulfill(status=503, json={"error": interruptions.pop()})
                return route.continue_()
            ctx.route("**/*", route_request)
            ctx.set_default_timeout(12000)
            ctx.on("page", lambda p: p.on("pageerror", lambda exc: errors.append(str(exc))))
            return ctx

        owner, colleague = context("admin"), context("operator")
        settings = base + http.DEFAULT_SETTINGS_UI_PATH + "?embedded=1"
        vitrina = base + http.DEFAULT_SHEET_WEB_VITRINA_UI_PATH
        metrics = '[data-settings-tab-button="metrics"]'
        notices = '[data-settings-group-button="notifications"]'
        page, other, table = owner.new_page(), colleague.new_page(), owner.new_page()
        for p in (page, other):
            p.goto(settings)
            p.locator(metrics).click()
            expect(p.locator("#mt-body .name").first).to_be_visible()
        assert not page.locator("#mt-archive").is_disabled()
        expect(other.locator("#mt-archive")).to_be_disabled()
        expect(other.locator('[data-field="group"]').first).to_be_disabled()
        expect(other.locator('[data-field="display"]').first).to_be_enabled()
        expect(page.locator('#wbc-mt2 [role="tab"]')).to_have_count(2)
        shot(page, "01-list")
        page.locator("#mt-all").check()
        total = int(page.locator("#mt-n").inner_text())
        assert total > 12
        expect(page.locator("#mt-selected")).to_contain_text(f"Выбрано {total} ")
        page.locator("#mt-next").click()
        expect(page.locator("[data-pick]").first).to_be_checked()
        page.locator("#mt-action").select_option("display")
        page.locator("#mt-value").select_option("hidden")
        page.locator("#mt-apply").click()
        expect(page.locator("#mt-edit")).to_contain_text(f"Выбрано {total} ")
        shot(page, "02-batch")
        page.locator("#mt-close").click()
        page.locator("#mt-clear").click()
        page.locator("#mt-group").select_option("search")
        page.locator("#mt-find").fill("views_current")
        expect(page.locator("#mt-body .name")).to_have_count(1)
        pick = page.locator("[data-pick]")
        name = page.locator("#mt-body .name")
        tip = page.locator("#mt-tip")
        name.hover()
        expect(tip).to_be_visible()
        page.locator("#mt-list").hover()
        expect(tip).to_be_hidden()
        pick.check()
        # The batch bar moves the checkbox. Deliver its mouseout after keyboard focus.
        pick.hover()
        pick.press("Tab")
        expect(name).to_be_focused()
        expect(tip).to_be_visible()
        page.locator("#mt-list").hover()
        expect(tip).to_be_visible()
        expect(tip).to_have_text("Поисковая аналитика · данные WB за дату.")
        page.keyboard.press("Enter")
        expect(page.locator("#mt-box")).to_be_visible()
        expect(tip).to_be_hidden()
        shot(page, "03-card")
        page.keyboard.press("Escape")
        expect(page.locator("[data-pick]")).to_be_checked()
        expect(page.locator("#mt-find")).to_have_value("views_current")
        expect(page.locator("#mt-body .name")).to_be_focused()

        def confirm():
            page.locator('#mt-actions .pri').click()
            expect(page.locator("#mt-box")).not_to_be_visible()

        page.locator("#mt-body [data-field=rule]").select_option("stock")
        confirm()
        page.reload()
        expect(page.locator('#mt-n')).to_have_text(str(total))
        page.locator("#mt-rules").click()
        shot(page, "04-rules")
        page.locator("[data-linked=stock]").click()
        expect(page.locator("#mt-edit li")).to_have_count(1)
        page.keyboard.press("Escape")
        page.locator("#mt-new").click()
        page.locator("#mt-name").fill("Правило оператора")
        page.locator("#mt-condition").select_option("stock")
        page.locator("#mt-actions .pri").click()
        expect(page.locator("#mt-edit")).to_contain_text("Выбрано")
        confirm()
        page.locator("#mt-list").click()
        page.locator("#mt-find").fill("total_stock_total")
        page.locator("#mt-body .name").focus()
        expect(page.locator("#mt-tip")).to_contain_text("на складах WB + доступный остаток FBS")
        shot(page, "09-stock-tooltip")
        promo_id = "pair::avg_promo_entry_price_best::promo_entry_price_best"
        page.locator("#mt-find").fill("avg_promo_entry_price_best")
        page.locator("#mt-body [data-field=display]").select_option("hidden")
        confirm()
        page.locator("#mt-find").fill("orderCount")
        page.locator("#mt-body [data-field=display]").select_option("hidden")
        confirm()
        page.reload()
        page.locator("#mt-find").fill("orderCount")
        expect(page.locator("#mt-body [data-field=display]")).to_have_value("hidden")
        other.locator("#mt-find").fill("orderCount")
        expect(other.locator("#mt-body [data-field=display]")).to_have_value("shown")

        def quick():
            table.goto(vitrina)
            table.locator("[data-metrics-settings-open]").click()
            table.locator("[data-metric-list-filter]").select_option("all")
            return table.locator('[data-metric-config-row][data-total-metric-key="total_orderCount"] [data-metric-display-select]')

        def check_absent_promo():
            table.wait_for_function("() => !state.metricPresentation.serverConfig.dirty")
            values = table.evaluate("""async id => {
              const view = state.metricPresentation;
              const remote = await fetch(metricPresentationUserConfigPath(), {headers: personalConfigRequestHeaders()});
              const local = JSON.parse(localStorage.getItem(view.storageKey));
              return [view.logicalById.has(id), local.presentation.display[id],
                      (await remote.json()).config.presentation.display[id]];
            }""", promo_id)
            assert values == [False, "hidden", "hidden"], values

        expect(quick()).to_have_value("hidden")
        check_absent_promo()
        # Migrate a legacy preference while both scopes are absent, then return to the full pair.
        assert table.evaluate("""id => {
          const [, total, sku] = id.split("::");
          const options = [total, sku].map((value, i) => ({value, label:value, scope_group_id:i ? "sku" : "total"}));
          const full = buildMetricPresentationModel({filter_surface:{controls:[{control_id:"metric", options}]}});
          const legacy = normalizePersistedMetricPresentation({version:3, scopes:{
            total:{display:{[total]:"hidden"}}, sku:{display:{[sku]:"shown"}}
          }});
          const outside = savedMetricsOutsidePage(state.metricPresentation, legacy);
          const display = Object.fromEntries(Object.entries(outside.display).sort());
          const restored = alignPersistedMetricScopes(full, {version:5, presentation:{display}});
          const edited = alignPersistedMetricScopes(full, {version:5, presentation:{display:{...display,[id]:"collapsed"}}});
          const order = mergeMetricPageOrder(["a", id, "b"], ["b","a","c"]);
          return restored.presentation.display[id] === "hidden" && Object.keys(restored.presentation.display).length === 1
            && edited.presentation.display[id] === "collapsed" && order.join() === ["b",id,"a","c"].join();
        }""", promo_id)
        # Older merged catalogs still contain the retired seller average alongside the weighted row.
        assert table.evaluate("""() => {
          const options = ["avg_price_seller_discounted", "weighted_price_seller_discounted", "price_seller_discounted"]
            .map((value,i) => ({value, label:value, scope_group_id:i === 2 ? "sku" : "total"}));
          const model = buildMetricPresentationModel({filter_surface:{controls:[{control_id:"metric", options}]}});
          return model.logicalById.has("pair::weighted_price_seller_discounted::price_seller_discounted")
            && metricExcluded("avg_price_seller_discounted") && metricExcluded("advertising_bid_change_rub")
            && !metricExcluded("ads_bid_search") && !metricExcluded("effective_nonwallet_discount")
            && webVitrinaMetricCaption("total_promo_participation", "old") === "Подходят по цене, SKU";
        }""")
        def collapsed_saved(response):
            # On first open the legacy migrations can save a different revision in parallel.
            if (not response.ok or response.request.method != "POST" or
                    not response.url.endswith(http.DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH)):
                return False
            view = response.request.post_data_json["config"]["presentation"]
            return view["display"].get("pair::total_orderCount::orderCount") == "collapsed"
        with table.expect_response(collapsed_saved):
            _set_metric_display_status(table, scope_id="total", metric_key="total_orderCount", status="collapsed")
        check_absent_promo()
        # A directory change during auto-migration wins over the old, unedited projection.
        for version, expand in ((3, False), (5, False), (3, True), (5, True)):
            probe = colleague.new_page()
            writes = []

            def snapshot(value, revision):
                if version == 3:
                    config = {"version": 3, "scopes": {"total": {"display": {"total_orderSum": value}}}}
                else:
                    config = {"version": 5, "presentation": {"display": {"pair::total_orderSum::orderSum": value}}}
                return dict(status="ok", revision=revision, config=config)

            def concurrent_view(route):
                if route.request.method == "GET":
                    return route.fulfill(json=snapshot("hidden", 1))
                writes.append(route.request.post_data_json)
                if len(writes) == 1:
                    if expand:
                        probe.evaluate("""() => {
                          const page = state.composition;
                          page.filter_surface.controls.find(c => c.control_id === "metric").options.push(
                            {value:"orderSum", label:"orderSum", scope_group_id:"sku"});
                          initializeMetricPresentation(page, {preserveExistingPresentation:true});
                          setMetricDisplayStatusForScope("total", "total_orderCount", "collapsed");
                          persistMetricPresentation();
                        }""")
                    return route.fulfill(status=409, json=dict(status="conflict", current=snapshot("shown", 2)))
                return route.fulfill(json=dict(status="ok", revision=3, config=writes[-1]["config"]))

            probe.route("**" + http.DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH, concurrent_view)
            probe.goto(vitrina)
            probe.wait_for_function("() => state.metricPresentation.serverConfig.revision === 3")
            assert [w["base_revision"] for w in writes] == [1, 2]
            first, retry = (w["config"]["presentation"]["display"] for w in writes)
            assert first["total::total_orderSum"] == "hidden"
            assert retry["pair::total_orderSum::orderSum" if expand else "total::total_orderSum"] == "shown", version
            if expand:
                assert retry["pair::total_orderCount::orderCount"] == "collapsed"
            probe.close()
        page.locator("#mt-body [data-field=display]").select_option("shown")
        expect(page.locator("#mt-feedback")).to_contain_text("изменил")
        page.reload()
        page.locator("#mt-find").fill("avg_promo_entry_price_best")
        expect(page.locator("#mt-body [data-field=display]")).to_have_value("hidden")
        shot(page, "10-retained-promo")
        page.locator("#mt-find").fill("orderCount")
        expect(page.locator("#mt-body [data-field=display]")).to_have_value("collapsed")
        # This fixture serves orderSum as TOTAL-only. The directory knows both sides.
        page.locator("#mt-find").fill("total_orderSum")
        page.locator("#mt-body [data-field=display]").select_option("hidden")
        confirm()
        quick()
        narrow = table.locator('[data-metric-config-row][data-total-metric-key="total_orderSum"] [data-metric-display-select]')
        expect(narrow).to_have_value("hidden")
        with table.expect_response(lambda r: r.ok and r.request.method == "POST"
                and r.url.endswith(http.DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH)
                and r.request.post_data_json["config"]["presentation"]["display"].get("total::total_orderSum") == "collapsed"):
            _set_metric_display_status(table, scope_id="total", metric_key="total_orderSum", status="collapsed")
        page.reload()
        page.locator("#mt-find").fill("total_orderSum")
        expect(page.locator("#mt-body [data-field=display]")).to_have_value("collapsed")
        page.locator("#mt-find").fill("orderCount")
        page.locator("#mt-all").check()
        page.locator("#mt-archive").click()
        expect(page.locator("#mt-edit")).to_contain_text("всех пользователей")
        confirm()
        interruptions.append("once")
        expect(quick()).to_have_count(0)
        interruptions.extend(["offline", "offline"])
        expect(quick()).to_have_count(0)
        expect(table.locator("[data-metric-config-row]").first).to_be_visible()
        assert not interruptions
        with patch("packages.application.metric_directory.archived_keys", side_effect=RuntimeError("fixture archive")):
            table.reload()
            expect(table.get_by_text("Не удалось проверить архив метрик", exact=True)).to_be_visible()
        page.locator("#mt-goto").click()
        expect(page.locator("#mt-body .name")).to_have_count(1)
        shot(page, "05-archive")
        page.locator("#mt-body .name").click()
        page.locator("#mt-actions .danger").click()
        expect(page.locator("#mt-title")).to_contain_text("Вернуть")
        confirm()
        expect(quick()).to_have_value("collapsed")
        table.keyboard.press("Escape")
        page.locator("#mt-view").select_option("")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        shot(page, "06-mobile")
        page.set_viewport_size({"width": 1200, "height": 880})
        page.locator(notices).click()
        other.locator(notices).click()
        expect(page.locator("#mt-channels")).to_contain_text("Ожидает подключения")
        expect(other.locator("#mt-channels")).not_to_contain_text("Рекламные кампании")
        shot(page, "07-notifications")
        fbo = page.get_by_role("switch", name="Поставки FBO")
        expect(fbo).to_be_checked()
        with page.expect_response(lambda r: r.url.endswith(http.NOTIFICATION_PREFS_PATH) and r.request.method == "POST"):
            fbo.uncheck()
        page.reload()
        expect(fbo).not_to_be_checked()
        expect(other.get_by_role("switch", name="Поставки FBO")).to_be_checked()
        expect(table.locator("[data-notification-dot]")).to_be_hidden()
        if find_spec("packages.application.wb_bot_status"):
            from apps.wb_bot_status_smoke import event
            from packages.application.wb_bot_status import project
            stale = owner.new_page()
            stale.goto(settings)
            stale.locator(notices).click()
            stale_bot = stale.get_by_role("switch", name="Боты WB")
            expect(stale_bot).to_be_checked()
            bot = page.get_by_role("switch", name="Боты WB")
            expect(page.locator("#botAlertsEnabled")).to_have_count(1)
            expect(bot).to_be_checked()
            def toggle_fbo():
                with page.expect_response(lambda r: r.url.endswith(http.NOTIFICATION_PREFS_PATH) and r.request.method == "POST"):
                    fbo.click()
                expect(page.locator("#mt-channels")).not_to_have_attribute("inert", "")
            toggle_fbo()
            toggle_fbo()
            with stale.expect_response(lambda r: r.url.endswith(http.NOTIFICATION_PREFS_PATH) and r.status == 409):
                stale_bot.uncheck()
            expect(stale_bot).to_be_checked()
            stale.reload()
            expect(stale_bot).to_be_checked()
            stale.close()
            login = project([event(1, access="login_required")])["alerts"]
            assert len(login) == 1
            test_alerts = login
            table.reload()
            expect(table.locator("[data-notification-id]")).to_have_count(1)
            table.locator("[data-notification-bell]").click()
            table.keyboard.press("Escape")
            expect(table.locator("[data-notification-dot]")).to_be_visible()
            login[:] = project([event(1, access="login_required"), event(2, access="two_factor_required")])["alerts"]
            table.reload()
            expect(table.locator("[data-notification-id]")).to_have_count(1)
            expect(table.locator("[data-notification-dot]")).to_be_visible()
            with page.expect_response(lambda r: r.url.endswith(http.NOTIFICATION_PREFS_PATH) and r.request.method == "POST"):
                bot.uncheck()
            page.reload()
            expect(bot).not_to_be_checked()
            expect(other.get_by_role("switch", name="Боты WB")).to_be_checked()
            table.reload()
            expect(table.locator("[data-notification-feedback]")).to_contain_text("Нет уведомлений")
            expect(table.locator("[data-notification-id]")).to_have_count(0)
            with page.expect_response(lambda r: r.url.endswith(http.NOTIFICATION_PREFS_PATH) and r.request.method == "POST"):
                bot.check()
            expect(table.locator("[data-notification-id]")).to_have_count(1)
            login.clear()
            table.reload()
            expect(table.locator("[data-notification-feedback]")).to_contain_text("Нет уведомлений")
        os.environ["SELLER_PORTAL_CANONICAL_SUPPLIER_ID"] = "test"
        feed = SearchCampaignAlerts("test", fixture.entrypoint.runtime.runtime_dir)
        feed.accept(checked_at="2026-12-14T16:00:00+04:00", complete=True, expected_ids=[123],
                    rows=[dict(nm_id=123, name="Clean", wb=4, fbs=0, orders=0, active_search=False, in_assortment=True)])
        table.reload()
        expect(table.locator("[data-notification-dot]")).to_be_visible()
        table.locator("[data-notification-bell]").click()
        expect(table.locator("[data-notification-id]")).to_have_count(1)
        expect(table.locator("[data-notification-dot]")).to_be_hidden()
        table.get_by_text("Показать товары", exact=True).click()
        expect(table.locator("#notification-products")).to_contain_text("123 · Clean")
        expect(table.locator("#notification-products")).to_be_visible()
        expect(table.locator("[data-ads-panel]")).to_be_hidden()
        shot(table, "08-ads-fixture")
        table.get_by_text("Закрыть список", exact=True).click()
        expect(table.locator('[data-ads-open-sku="123"]')).to_contain_text("нет кампаний")
        expect(table.locator("[data-ads-error]")).to_have_text("")
        notifications.states["42000001"] = "reserved"
        notifications.states["42000002"] = "shortage"
        with page.expect_response(lambda r: r.url.endswith(http.NOTIFICATION_PREFS_PATH) and r.request.method == "POST"):
            fbo.check()
        page.reload()
        expect(fbo).to_be_checked()
        expect(page.get_by_role("switch", name="Рекламные кампании")).to_be_checked()
        table.reload()
        expect(table.locator("[data-notification-id]")).to_have_count(2)
        expect(table.locator('[data-notification-id="fbo:42000002"]')).to_have_count(1)
        expect(table.locator('[data-notification-id="fbo:42000001"]')).to_have_count(0)
        assert not errors, errors
        browser.close()
    print("metric_directory_browser_smoke OK")


if __name__ == "__main__":
    run()
