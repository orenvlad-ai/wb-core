"""The real supplier dialog, HTTP preview, confirmation and receipt history in a disposable runtime."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import re
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps import ff_pool_surfaces_browser_smoke as ff
from apps import warehouse_ff_acceptance_form_smoke as form
from apps.supplier_ff_checklist_fixture import LINES
from packages.application.supplier_preparation_intents import begin_source_change, finish_source_change


@contextmanager
def server(root):
    runtime, surface = form._fixture(root)
    config = ff.RegistryUploadHttpEntrypointConfig(
        host="127.0.0.1", port=ff._reserve_free_port(),
        upload_path=ff.DEFAULT_UPLOAD_PATH, sheet_plan_path=ff.DEFAULT_SHEET_PLAN_PATH,
        sheet_refresh_path="/v1/sheet-vitrina-v1/refresh", sheet_status_path=ff.DEFAULT_SHEET_STATUS_PATH,
        sheet_operator_ui_path=ff.DEFAULT_SHEET_OPERATOR_UI_PATH, runtime_dir=runtime.runtime_dir,
    )
    entrypoint = ff.RegistryUploadHttpEntrypoint(
        runtime_dir=runtime.runtime_dir, runtime=runtime, activated_at_factory=lambda: form.NOW)
    entrypoint.ff_pool_surface = surface
    http = ff.build_registry_upload_http_server(config, entrypoint=entrypoint)
    thread = Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        yield runtime, f"http://127.0.0.1:{config.port}{ff.DEFAULT_SHEET_SUPPLIER_UI_PATH}?embedded=operator"
    finally:
        http.shutdown()
        http.server_close()
        thread.join(5)


def change_code(runtime, code):
    with sqlite3.connect(runtime.db_path) as conn:
        conn.row_factory = sqlite3.Row
        before = begin_source_change(conn, [form.SHIPMENT])
        result = conn.execute(f"UPDATE {LINES} SET raw_json=json_set(raw_json,'$.operation_code',?) WHERE line_id=?",
                              (code, form.SHIPMENT + "_bank"))
        assert result.rowcount == 1
        # Opening the operator card also indexes the statement in the assignment table.
        conn.execute("""UPDATE sheet_vitrina_v1_supplier_bank_operation_assignments
                        SET raw_json=json_set(raw_json,'$.operation_code',?) WHERE semantic_operation_id=?""",
                     (code, form.SHIPMENT + "_bank"))
        finish_source_change(conn, before)


def run(browser, runtime, url):
    page = browser.new_page(viewport={"width": 1280, "height": 850})
    page.set_default_timeout(10000)
    errors, requests, responses = [], [], []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("request", lambda r: requests.append(r) if r.method == "POST" and
            (r.url.endswith("/form/preview") or r.url.endswith("/confirm")) else None)
    page.on("response", lambda r: responses.append(r) if r.status >= 400 else None)
    page.goto(url)
    page.locator(f'#shipmentRows tr[data-row="{form.SHIPMENT}"]').click()
    page.get_by_role("tab", name="Состав поставки").click()
    modal = page.locator("#guidedAcceptanceModal")
    checks = page.locator("#guidedAcceptanceChecklist")
    bank = checks.locator('[data-check="bank"]')
    confirm = page.locator("#guidedAcceptanceConfirm")
    close = page.locator("#guidedAcceptanceClose")
    status = page.locator("#guidedAcceptanceStatus")
    trigger = page.locator("#guidedAcceptanceButton")

    def capture(name):
        if dest := os.environ.get("SUPPLIER_CHECKLIST_SCREENSHOTS"):
            page.screenshot(path=str(Path(dest) / (name + ".png")))

    def open_form():
        trigger.click()
        expect(checks.locator("[data-check]")).to_have_count(7)
        expect(close).to_be_enabled()
        assert modal.evaluate("el => el.scrollWidth <= el.clientWidth + 1")

    try:
        open_form()
        expect(confirm).to_be_enabled()
        expect(checks).to_contain_text("7 из 7")
        capture("complete")
        bank.locator("summary").first.click()
        bank.locator(".ff-check-optional summary").click()
        bank.get_by_role("button", name="Исключить…").first.click()
        dialog = page.locator("dialog.ff-check-dialog")
        expect(dialog).to_contain_text("Будет исключено")
        dialog.get_by_role("button", name="Отмена").click()
        assert not requests
        close.click()

        # Old drafts must remain visible and inert until explicitly acknowledged.
        draft_key = "wb-core:guided-ff-acceptance:" + form.SHIPMENT + ":draft"
        page.evaluate("key => localStorage.setItem(key, JSON.stringify({expenses:['100','0','0']}))", draft_key)
        open_form()
        expect(confirm).to_be_disabled()
        expect(page.locator("#guidedOldAmounts")).to_contain_text("100 ₽")
        page.locator("#guidedAcceptanceMode").select_option("FBO")
        close.click()
        open_form()
        expect(confirm).to_be_disabled()
        expect(page.locator("#guidedOldAmounts")).to_contain_text("100 ₽")
        page.locator("#guidedOldClear").click()
        expect(confirm).to_be_enabled()
        page.locator("#guidedAcceptanceMode").select_option("FBS")
        close.click()
        assert page.evaluate("key => JSON.parse(localStorage.getItem(key)).expenses", draft_key) == []
        assert not requests

        change_code(runtime, "16")
        page.set_viewport_size({"width": 390, "height": 844})
        open_form()
        expect(confirm).to_be_disabled()
        expect(bank).to_contain_text("вторая уникальная часть")
        expect(bank.locator("button")).to_have_count(0)
        capture("blocked")
        close.click()

        change_code(runtime, "17")
        page.set_viewport_size({"width": 1280, "height": 850})
        open_form()
        expect(confirm).to_be_disabled()
        button = bank.get_by_role("button", name="Подтвердить исключение")
        button.click()
        reason = dialog.locator("textarea")
        reason.fill("   ")
        ok = dialog.get_by_role("button", name="Подтвердить", exact=True)
        expect(ok).to_be_disabled()
        note = "В выписке код 17. Проверено по документу <img src=x onerror=alert(1)>"
        reason.fill(note)
        capture("exception")
        ok.click()
        expect(confirm).to_be_enabled()
        expect(checks.locator("img")).to_have_count(0)
        close.click()
        open_form()
        expect(confirm).to_be_disabled()
        expect(bank).not_to_contain_text(note)
        assert not requests
        button.click()
        reason.fill(note)
        ok.click()
        page.locator("#guidedAcceptanceDate").fill(form.SOURCE_DAY)
        page.locator("#guidedAcceptanceFacility").select_option(form.FACILITY)
        page.locator("#guidedAcceptanceDiscrepancies").check()
        page.locator('[data-quantity="accepted_quantity"]').fill("4")
        page.locator("[data-comment]").fill("В первой машине четыре штуки")
        confirm.click()
        expect(status).to_contain_text("Документ ещё не проведён", timeout=30000)
        assert len(requests) == 1
        payload = requests[0].post_data_json
        decision, = payload["checklist_decisions"]
        assert decision["comment"] == note and decision["action"] == "accept"
        assert set(decision) == {"id", "action", "comment"}
        assert "checklist" not in payload
        expect(checks).to_contain_text(note)
        expect(checks).to_contain_text(re.compile(r"12\s600,00\s₽"))
        actual = checks.locator(".ff-check-receipt")
        amount = re.compile(r"4 из 10 шт\. · 5\s040,00\s₽")
        expect(actual).to_contain_text(amount)
        close.click()
        trigger.click()
        expect(status).to_contain_text("Документ ещё не проведён")
        expect(checks).to_contain_text(note)
        assert len(requests) == 1
        change_code(runtime, "16")
        confirm.click()
        edit = page.locator("#guidedAcceptanceEdit")
        expect(edit).to_be_visible()
        expect(status).to_contain_text("заново")
        expect(confirm).to_be_disabled()
        assert len(requests) == 2 and len(responses) == 1
        refusal = responses.pop()
        assert refusal.status in (409, 422) and refusal.json()["code"] == "supplier_source_revision_changed"
        close.click()
        trigger.click()
        expect(edit).to_be_visible()
        edit.click()
        expect(bank).to_contain_text("вторая уникальная часть")
        expect(confirm).to_be_disabled()
        expect(bank).not_to_contain_text(note)
        close.click()
        assert len(requests) == 2
        old_id = payload["request_id"]
        requests.clear()
        change_code(runtime, "17")
        open_form()
        button.click()
        reason.fill(note)
        ok.click()
        confirm.click()
        expect(status).to_contain_text("Документ ещё не проведён", timeout=30000)
        assert len(requests) == 1 and requests[0].post_data_json["request_id"] != old_id
        confirm.evaluate("el => { el.click(); el.click(); }")
        expect(status).to_contain_text("Документ сохранён", timeout=30000)
        assert len(requests) == 2 and requests[-1].url.endswith("/confirm")
        assert requests[-1].post_data_json == {"confirm": True}
        close.click()
        page.locator("#guidedAcceptanceHistory").click()
        expect(checks).to_contain_text(note)
        expect(checks.locator("small").first).to_contain_text("06.09.2026, 16:00:00 (Тбилиси)")
        expect(actual).to_contain_text(amount)
        expect(checks.locator("img, button")).to_have_count(0)
        expect(confirm).to_be_hidden()
        capture("history")
        assert not errors, errors
        assert not responses, [(r.status, r.url) for r in responses]
    except Exception:
        print("Receipt status", status.text_content(), [(r.status, r.url) for r in responses], errors)
        capture("failed")
        raise
    finally:
        page.close()


def main():
    with TemporaryDirectory(prefix="supplier-checks-") as directory, server(Path(directory)) as args:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                run(browser, *args)
            finally:
                browser.close()
    print("supplier_ff_checklist_browser_smoke: OK")


if __name__ == "__main__":
    main()
