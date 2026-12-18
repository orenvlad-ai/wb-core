"""Offline, one disposable Chromium page on an isolated snapshot fixture."""
from dataclasses import replace
import json
from pathlib import Path
import sys
from unittest.mock import patch

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.vitrina_day_indicator_smoke import at, cycle, finish, verified
from apps.sheet_vitrina_v1_settings_sources_sessions_browser_smoke import _launch_chromium
from apps.web_vitrina_snapshot_pilot_smoke import LocalWebVitrinaFixtureServer, PERIODS, _prepare, _url
from packages.application.vitrina_day_indicator import observe, record_check


def main(directory=None):
    server = LocalWebVitrinaFixtureServer(with_ready_snapshot=True, ready_days=31, snapshot_pilot=True)
    with server as base, sync_playwright() as driver, patch(
            "packages.application.sheet_vitrina_v1_cycle.process_identity", return_value="offline"):
        _prepare(server)
        root = server.runtime_dir
        run = cycle(root, at("05:00", 13), first=at("05:01", 13))
        finish(root, run, at("08:00", 13))
        record_check(root, verified(at("08:00", 13), "main", run), now=at("08:00", 13))
        current = cycle(root, at("05:00"), first=at("05:01"))
        observe(root, at("08:00"))
        # The installed base can route this new test ahead of its browser prerequisite.
        browser = _launch_chromium(driver)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base+"/") else route.abort())
        page.goto(_url(base, *PERIODS[0], pilot=True), wait_until="domcontentloaded")
        page.wait_for_selector("[data-table-summary-updated]", timeout=20000)
        button = page.locator("[data-day-indicator]")
        tip = page.locator("#day-tooltip")
        dialog = page.locator("#day-dialog")
        metrics = {}
        def capture(name):
            if directory:
                box = button.bounding_box()
                page.screenshot(path=directory / (name + ".png"), clip={
                    "x": max(0, box["x"]-200), "y": max(0, box["y"]-40), "width": 950, "height": 170})
        def refresh(right):
            with page.expect_response("**/web-vitrina/day-indicator"):
                page.evaluate("window.dispatchEvent(new Event('online'))")
            page.wait_for_function("""color => document.querySelector('[data-day-indicator]')
                                   .style.getPropertyValue('--day-finance') === color""", arg=right)
        for width in (1440, 1024, 390):
            page.set_viewport_size({"width": width, "height": 900})
            layout = button.evaluate("""node => {
              const box = x => x.getBoundingClientRect();
              const q = key => document.querySelector('['+key+']');
              const rect=box(node), summary=box(q('data-table-summary-line')), range=box(q('data-history-toggle'));
              const style = getComputedStyle(node);
              return {width:rect.width, height:rect.height, before:summary.left-rect.right,
                after:range.left-summary.right, center:rect.top+rect.height/2-summary.top-summary.height/2,
                border:style.border, filters:getComputedStyle(q('data-filters-toggle')).border,
                metrics:getComputedStyle(q('data-metrics-settings-open')).border,
                fill:style.backgroundImage, contents:node.textContent, children:node.childElementCount};
            }""")
            metrics[width] = layout
            print(width, layout, flush=True)
            assert (layout["width"], layout["height"], layout["center"]) == (16, 10, 0)
            assert not layout["contents"] and not layout["children"]
            assert layout["border"] == layout["filters"] == layout["metrics"]
            assert layout["before"] == layout["after"] > 0
            assert layout["fill"].count("70%") == 2 and "166, 169, 175" in layout["fill"]
        page.set_viewport_size({"width": 1440, "height": 900})
        expected = ["Основные · 12 декабря — данные полные", "Финансы WB · 13 декабря — ожидаем до 18:00"]
        for x in (2, 12):
            button.hover(position={"x": x, "y": 4})
            tip.wait_for(state="visible")
            assert tip.inner_text().splitlines() == expected, tip.inner_text()
            assert tip.locator("div").count() == 2
            capture("hover")
            page.mouse.move(0, 0)
            tip.wait_for(state="hidden")
        button.click()
        assert dialog.is_visible() and dialog.locator("h3").all_text_contents() == expected
        assert all(s in dialog.inner_text() for s in ("12.12.2026", "13.12.2026", "ready-3", "history-9"))
        page.keyboard.press("Escape")
        dialog.wait_for(state="hidden")
        record_check(root, verified(at("08:01")), now=at("08:01"))
        refresh("#29B474")
        fill = button.evaluate("node => getComputedStyle(node).backgroundImage")
        assert fill.count("41, 180, 116") == 2, fill
        button.blur()
        capture("green")
        finish(root, current, at("08:39"))
        partial = replace(verified(at("08:39"), "main", current), status="partial", publication=None,
                          reason="не хватает данных поиска", details="2 из 72 SKU", missing_nm_ids=(2180551818, 2180606822))
        record_check(root, partial, now=at("08:39"))
        record_check(root, replace(verified(at("08:40"), revision=2), status="critical", publication=None,
                                   reason="расхождение сумм"), now=at("08:40"))
        refresh("#EB5757")
        button.focus()
        page.keyboard.press("Enter")
        assert all(s in dialog.inner_text() for s in ("не хватает данных поиска", "2180551818", "2180606822",
                                                       "2 из 72 SKU", "расхождение сумм"))
        if directory:
            dialog.screenshot(path=directory / "details.png")
            (directory / "layout.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2))
        dialog.get_by_text("Закрыть").click()
        assert not dialog.is_visible() and not errors, errors
        browser.close()
        print("day indicator browser OK")


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else None)
