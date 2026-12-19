"""Imported by sku_catalog_ui_browser_smoke; synthetic local shell checks only."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import threading
from tempfile import TemporaryDirectory
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apps.ff_pool_surfaces_browser_smoke import _reserve_free_port
from apps.sheet_vitrina_v1_settings_sources_sessions_browser_smoke import _launch_chromium
from apps.nomenclature_activation_intents_smoke import fixture
from packages.adapters.registry_upload_http_entrypoint import (
    DEFAULT_NOMENCLATURE_PATH, DEFAULT_SETTINGS_UI_PATH, DEFAULT_SKU_GROUPS_PATH,
    DEFAULT_UPLOAD_PATH, DEFAULT_SHEET_PLAN_PATH, DEFAULT_SHEET_STATUS_PATH,
    DEFAULT_SHEET_OPERATOR_UI_PATH, DEFAULT_BUSINESS_DATA_WRITE_BARRIER_PATH,
    build_registry_upload_http_server,
)
from packages.application.business_data_write_barrier import acquire_barrier, confirm_barrier_hold, barrier_status
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
from packages.contracts.registry_upload_http_entrypoint import RegistryUploadHttpEntrypointConfig

NOW = "2026-12-04T09:00:00Z"


def card_box(page, selector):
    # Playwright bounding_box/click do not scale child coordinates for ancestor
    # CSS zoom. Measure the painted frame and map the native child rectangle.
    return page.evaluate("""selector => {
        const frame = document.querySelector('[data-settings-embed-frame]');
        const rect = frame.getBoundingClientRect(), scale = rect.height / frame.offsetHeight;
        const child = frame.contentDocument.querySelector(selector).getBoundingClientRect();
        return {x:rect.x + child.x*scale, y:rect.y + child.y*scale,
                width:child.width*scale, height:child.height*scale};
    }""", selector)


def assert_visible_card(page, frame):
    page.wait_for_function("""() => {
        const f=document.querySelector('[data-settings-embed-frame]'), r=f.getBoundingClientRect(), scale=r.height/f.offsetHeight;
        const banner=document.querySelector('#wbCoreMaintenanceBarrier');
        const top=banner && !banner.hidden ? Math.max(0,banner.getBoundingClientRect().bottom) : 0;
        return ['#skuCardTitle','#skuCardClose','#skuCardDialog'].every(selector => {
            const b=f.contentDocument.querySelector(selector).getBoundingClientRect();
            return r.y+b.y*scale >= top-1 && r.y+b.bottom*scale <= innerHeight+1;
        });
    }""")
    for selector in ("#skuCardTitle", "#skuCardClose", "#skuCardDialog"):
        box = card_box(page, selector)
        assert box["x"] >= -1 and box["x"]+box["width"] <= page.viewport_size["width"]+1, (selector, box)
    return card_box(page, "#skuCardDialog")


def scroll_state(page, frame):
    return {"outer": page.evaluate("[scrollX, scrollY]"), "inner": frame.locator("body").evaluate("() => [scrollX, scrollY]"),
            "table": frame.locator("#nomenclaturePanel .table-wrap").evaluate("e => e.scrollLeft")}


def assert_close_hit(page):
    close = card_box(page, "#skuCardClose")
    hit = page.evaluate("""point => {
        const frame = document.querySelector('[data-settings-embed-frame]');
        const button = frame.contentDocument.querySelector('#skuCardClose');
        const rect = button.getBoundingClientRect();
        const outer = document.elementFromPoint(point.x, point.y);
        const inner = frame.contentDocument.elementFromPoint(rect.x+rect.width/2, rect.y+rect.height/2);
        return {outer:outer === frame, inner:inner === button, outerId:outer?.id, innerId:inner?.id};
    }""", {"x":close["x"]+close["width"]/2, "y":close["y"]+close["height"]/2})
    assert hit["outer"] and hit["inner"], hit
    return close


def held_card_checks(context, base, runtime, evidence, results):
    # Enter the native barrier on this disposable runtime while a real card is
    # open. No mocked status, injector, visual owner or production pause.
    original_items = runtime.list_nomenclature_items(read_only=True)
    page = context.new_page()
    page.set_viewport_size({"width":1280, "height":800})
    page.goto(base+DEFAULT_SETTINGS_UI_PATH)
    frame = page.frame_locator("[data-settings-embed-frame]")
    trigger = frame.locator("#nomenclatureRows [data-card-item]").nth(20)
    trigger.scroll_into_view_if_needed()
    trigger.click()
    assert_close_hit(page)
    plan = "sha256:"+"1"*64
    acquire_barrier(runtime.runtime_dir, window_id="sku-ui-local-held", window_kind="maintenance_pause",
        plan_fingerprint=plan, approval_reference="synthetic-local-only", actor="sku-ui-fixture", reason="local view-only card regression")
    confirm_barrier_hold(runtime.runtime_dir, window_id="sku-ui-local-held", plan_fingerprint=plan,
        maintenance_state={"schema_version":"business_data_maintenance_pause_v1", "phase":"held", "held_at":NOW,
                           "hold_readback":{"quiet":True, "auto_updates":{"revision":1}}})
    # The real controller refreshes status on visibility return.
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    frame.locator("body").evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
    expect(page.locator("#wbCoreMaintenanceBarrier")).to_be_visible()
    expect(frame.locator("#wbCoreMaintenanceBarrier")).not_to_be_visible()
    for width, height in [(1280,800), (390,330), (1280,600)]:
        page.set_viewport_size({"width":width, "height":height})
        assert_visible_card(page, frame)
        close = assert_close_hit(page)
        banner = page.locator("#wbCoreMaintenanceBarrier").bounding_box()
        assert close["y"] >= banner["y"]+banner["height"], (close, banner)
        if evidence:
            page.screenshot(path=str(evidence/f"sku-card-held-{width}-{height}.png"))
        results.append({"mode":"held", "viewport":[width,height], "banner":banner, "close":close})
        page.mouse.click(close["x"]+close["width"]/2, close["y"]+close["height"]/2)
        expect(frame.locator("#skuCardDialog")).not_to_be_visible()
        assert frame.locator("body").evaluate("() => document.activeElement.dataset.cardItem") == trigger.get_attribute("data-card-item")
        trigger.scroll_into_view_if_needed()
        before = scroll_state(page, frame)
        trigger.click()
        assert_visible_card(page, frame)
        assert_close_hit(page)
        page.keyboard.press("Escape")
        expect(frame.locator("#skuCardDialog")).not_to_be_visible()
        assert scroll_state(page, frame) == before
        assert frame.locator("body").evaluate("() => document.activeElement.dataset.cardItem") == trigger.get_attribute("data-card-item")
        trigger.click()
        page.evaluate("scrollBy(0, -60)")
        assert_visible_card(page, frame)
        assert_close_hit(page)
    # The canonical banner can reflow without a window resize or a new status.
    # Change only this fixture's text scale; its native ResizeObserver remains
    # responsible for publishing reserved height while the real hold stays on.
    page.add_style_tag(content="#wbCoreMaintenanceBarrier {font-size:24px; padding-block:16px;}")
    assert_visible_card(page, frame)
    assert_close_hit(page)
    page.keyboard.press("Escape")
    page.close()
    direct = context.new_page()
    direct.set_viewport_size({"width":390, "height":330})
    direct.goto(base+DEFAULT_SETTINGS_UI_PATH+"?embedded=1")
    expect(direct.locator("#wbCoreMaintenanceBarrier")).to_be_visible()
    trigger = direct.locator("#nomenclatureRows [data-card-item]").nth(20)
    trigger.click()
    direct.wait_for_function("""() => document.querySelector('#skuCardClose').getBoundingClientRect().top
        >= document.querySelector('#wbCoreMaintenanceBarrier').getBoundingClientRect().bottom""")
    assert direct.locator("#skuCardClose").evaluate("e => {const r=e.getBoundingClientRect();return document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)===e}")
    direct.locator("#skuCardClose").click()
    expect(direct.locator("#skuCardDialog")).not_to_be_visible()
    trigger.click()
    direct.keyboard.press("Escape")
    expect(direct.locator("#skuCardDialog")).not_to_be_visible()
    assert direct.evaluate("document.activeElement.dataset.cardItem") == trigger.get_attribute("data-card-item")
    direct.close()
    assert barrier_status(runtime.runtime_dir)["phase"] == "held"
    assert runtime.list_nomenclature_items(read_only=True) == original_items


def run():
    evidence = Path(os.environ["WBC_UI_EVIDENCE"]) if os.environ.get("WBC_UI_EVIDENCE") else None
    if evidence:
        evidence.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="sku-catalog-iframe-") as tmp:
        runtime = fixture(Path(tmp), facilities=0)
        entry = RegistryUploadHttpEntrypoint(runtime_dir=runtime.runtime_dir, runtime=runtime, activated_at_factory=lambda: NOW)
        entry.supplier_shipments_block._ensure_sku_groups_ready()
        runtime.save_nomenclature_items_atomic([
            dict(item_id=f"layout-{i:03}", nm_id=10000+i, barcode=f"46000000{i:05}", product_type="clean",
                 nomenclature_name=f"Clean iPhone {i:03}", match_key=f"clean|test{i}", aliases=[],
                 is_active=False, is_hidden=i >= 76, created_at=NOW, updated_at=NOW) for i in range(97)
        ])
        config = RegistryUploadHttpEntrypointConfig(host="127.0.0.1", port=_reserve_free_port(), upload_path=DEFAULT_UPLOAD_PATH,
            sheet_plan_path=DEFAULT_SHEET_PLAN_PATH, sheet_refresh_path="/v1/sheet-vitrina-v1/refresh",
            sheet_status_path=DEFAULT_SHEET_STATUS_PATH, sheet_operator_ui_path=DEFAULT_SHEET_OPERATOR_UI_PATH, runtime_dir=runtime.runtime_dir)
        server = build_registry_upload_http_server(config, entrypoint=entry)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                browser = _launch_chromium(pw)
                context = browser.new_context()
                errors, external, held_writes = [], [], []
                context.on("page", lambda page: page.on("pageerror", lambda error: errors.append(str(error))))
                def route(request):
                    url = urlparse(request.request.url)
                    if url.hostname not in {"127.0.0.1", "localhost"}:
                        external.append(request.request.url)
                        request.abort()
                    elif barrier_status(runtime.runtime_dir)["active"] and request.request.method != "GET":
                        held_writes.append(request.request.url)
                        request.abort()
                    elif url.path == "/sku-frame-cross-origin":
                        request.fulfill(content_type="text/html", body=f'<iframe title="Cross-origin settings" src="http://localhost:{config.port}{DEFAULT_SETTINGS_UI_PATH}?embedded=1" style="width:100%;height:600px;border:0"></iframe>')
                    elif url.path == DEFAULT_BUSINESS_DATA_WRITE_BARRIER_PATH or url.path.startswith(DEFAULT_NOMENCLATURE_PATH) or url.path.startswith(DEFAULT_SKU_GROUPS_PATH):
                        if url.hostname == "localhost":
                            request.fulfill(response=request.fetch(url=request.request.url.replace("localhost", "127.0.0.1", 1)))
                        else:
                            request.continue_()
                    elif url.path.startswith("/v1/"):
                        request.fulfill(status=200, content_type="application/json", body=json.dumps({"status":"ok", "documents":[], "facilities":[], "jobs":[]}))
                    else:
                        if url.hostname == "localhost":
                            request.fulfill(response=request.fetch(url=request.request.url.replace("localhost", "127.0.0.1", 1)))
                        else:
                            request.continue_()
                context.route("**/*", route)
                results = []
                for width, height in [(1280, 800), (1280, 600), (390, 330)]:
                    page = context.new_page()
                    page.set_viewport_size({"width":width, "height":height})
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(f"http://127.0.0.1:{config.port}" + DEFAULT_SETTINGS_UI_PATH)
                    frame = page.frame_locator("[data-settings-embed-frame]")
                    expect(frame.locator("#skuPageCount")).to_have_text("1–25 из 97 SKU")
                    frame.locator("#skuNextPage").click()
                    expect(frame.locator("#skuPageCount")).to_have_text("26–50 из 97 SKU")
                    trigger = frame.locator("#nomenclatureRows [data-card-item]").nth(20)
                    identity = trigger.get_attribute("data-card-item")
                    trigger.scroll_into_view_if_needed()
                    frame.locator("#nomenclaturePanel .table-wrap").evaluate("e => e.scrollLeft = 40")
                    before = scroll_state(page, frame)
                    assert before["outer"][1] > 0, before
                    trigger.click()
                    expect(frame.locator("#skuCardDialog")).to_be_visible()
                    box = assert_visible_card(page, frame)
                    assert_close_hit(page)
                    assert scroll_state(page, frame) == before
                    frame.locator("#skuCardDialog").evaluate("e => e.scrollTop = 1000")
                    assert_visible_card(page, frame)
                    if evidence:
                        page.screenshot(path=str(evidence/f"sku-card-shell-{width}-{height}.png"))
                    page.keyboard.press("Escape")
                    expect(frame.locator("#skuCardDialog")).not_to_be_visible()
                    assert frame.locator("body").evaluate("() => document.activeElement.dataset.cardItem") == identity
                    assert scroll_state(page, frame) == before
                    expect(frame.locator("#skuPageCount")).to_have_text("26–50 из 97 SKU")
                    trigger.click()
                    assert_visible_card(page, frame)
                    page.evaluate("scrollTo(0, 120)")
                    assert_visible_card(page, frame)
                    page.set_viewport_size({"width":width, "height":max(300, height-120)})
                    assert_visible_card(page, frame)
                    # CSS zoom changes frame coordinates without changing its layout height.
                    page.locator("body").evaluate("e => e.style.zoom = '1.25'")
                    page.evaluate("dispatchEvent(new Event('resize'))")
                    assert_visible_card(page, frame)
                    if evidence:
                        page.screenshot(path=str(evidence/f"sku-card-shell-zoom-{width}-{height}.png"))
                    close = card_box(page, "#skuCardClose")
                    page.mouse.click(close["x"]+close["width"]/2, close["y"]+close["height"]/2)
                    expect(frame.locator("#skuCardDialog")).not_to_be_visible()
                    assert frame.locator("body").evaluate("() => document.activeElement.dataset.cardItem") == identity
                    results.append({"viewport":[width,height], "before":before, "dialog":box})
                    page.close()
                # A directly opened page retains native modal positioning.
                base = f"http://127.0.0.1:{config.port}"
                page = context.new_page()
                page.set_viewport_size({"width":1280, "height":800})
                page.goto(base + DEFAULT_SETTINGS_UI_PATH + "?embedded=1")
                page.locator("#nomenclatureRows [data-card-item]").first.click()
                expect(page.locator("#skuCardDialog")).to_be_visible()
                assert not page.locator("#skuCardDialog").evaluate("e => e.classList.contains('is-viewport-positioned')")
                close = page.locator("#skuCardClose").bounding_box()
                assert close and close["y"] >= 0 and close["y"]+close["height"] <= 800, close
                page.locator("#skuCardClose").click()
                expect(page.locator("#skuCardDialog")).not_to_be_visible()
                page.close()

                # The real settings response permits only same-origin ancestors. Distinguish
                # a browser-enforced refusal from a missing route, HTTP error or timeout.
                page = context.new_page()
                child = f"http://localhost:{config.port}{DEFAULT_SETTINGS_UI_PATH}?embedded=1"
                with page.expect_response(child) as response, page.expect_event(
                    "requestfailed", predicate=lambda req: req.url == child and req.resource_type == "document"
                ) as blocked:
                    page.goto(base + "/sku-frame-cross-origin")
                assert response.value.status == 200
                headers = response.value.headers
                assert headers["x-frame-options"] == "SAMEORIGIN"
                assert "frame-ancestors 'self'" in {v.strip() for v in headers["content-security-policy"].split(";")}
                assert blocked.value.failure == "net::ERR_BLOCKED_BY_RESPONSE", blocked.value.failure
                expect(page.locator('iframe[title="Cross-origin settings"]')).to_have_count(1)
                assert not any(frame.url == child for frame in page.frames)
                page.close()
                held_card_checks(context, f"http://127.0.0.1:{config.port}", runtime, evidence, results)
                assert not errors, errors
                assert not external, external
                assert not held_writes, held_writes
                if evidence:
                    (evidence/"sku-card-shell-results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))
                context.close()
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
    print("sku_catalog_iframe_browser_checks: OK (97 synthetic SKU, native shell, desktop/low/narrow, scroll, focus, Escape/button, reopen, resize, zoom, direct fallback, cross-origin frame blocked, native held banner hit-test and live inset)")
