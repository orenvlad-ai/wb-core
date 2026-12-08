"""An operator uploads a bank order, recovers its receipt, then verifies both order cards in Chromium."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from playwright.sync_api import expect, sync_playwright
from apps.operator_supplier_shipments_http_smoke import request, server_for, stop
from apps.supplier_payment_distribution_smoke import FILE, STATEMENT, fund, seed
from packages.adapters import registry_upload_http_entrypoint as http


def main():
    with TemporaryDirectory(prefix="invoice-distribution-browser-") as directory:
        rt, entry = seed(directory)
        fund(entry.cny_ledger_block)
        server, thread, base = server_for(entry)
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                page.set_default_timeout(15000)
                page.goto(base + http.DEFAULT_SHEET_OPERATOR_UI_PATH + "?embedded_tab=factory-order")
                page.locator('[data-supply-mode-button="cny-account"]').click()
                with page.expect_file_chooser() as picker:
                    page.get_by_role("button", name="Загрузить PDF", exact=True).click()
                picker.value.set_files({"name": "payment.pdf", "mimeType": "application/pdf", "buffer": FILE})
                dialog = page.get_by_role("dialog", name="Распределение платежа по инвойсам")
                expect(dialog).to_be_visible()
                dialog.get_by_label("Инвойс", exact=True).select_option("INV-1")
                dialog.get_by_label("Сумма, CNY").fill("73")
                dialog.get_by_role("button", name="Добавить инвойс").click()
                dialog.get_by_label("Инвойс", exact=True).last.select_option("INV-2")
                dialog.get_by_label("Сумма, CNY").last.fill("27")
                dialog.get_by_label("Назначение").last.select_option("advance")
                dialog.get_by_role("button", name="Сохранить черновик").click()
                expect(dialog.get_by_role("status")).to_have_text("")
                dialog.get_by_role("button", name="Закрыть").click()
                page.locator("#cnyDistributionsButton").click()
                dialog.get_by_role("button", name="К распределению", exact=False).click()
                expect(dialog.get_by_label("Сумма, CNY").last).to_have_value("27.00")
                original = dialog.get_by_role("link", name="Открыть оригинал ПП").get_attribute("href")
                assert page.request.get(base + original).body() == FILE
                did = original.split("/")[-2]
                posts = []

                def lose_first_confirmation(route):
                    if route.request.method != "POST":
                        route.continue_()
                        return
                    posts.append(route.request.post_data_json["request_id"])
                    assert route.fetch().status == 200
                    route.abort("failed")

                pattern = "**/distributions/" + did
                page.route(pattern, lose_first_confirmation)
                dialog.get_by_role("button", name="Провести платёж").click()
                expect(dialog).to_contain_text("Списание подтверждено")
                assert len(posts) == 1
                page.unroute(pattern)
                dialog.get_by_label("Разобрать выписку").set_input_files(
                    {"name": "statement.pdf", "mimeType": "application/pdf", "buffer": STATEMENT}
                )
                group = dialog.get_by_role("checkbox")
                expect(group).to_have_count(1)
                expect(group).not_to_be_checked()
                group.check()
                dialog.get_by_role("button", name="Подтвердить выбранные комиссии").click()
                expect(dialog).to_contain_text("INV-1 —")
                for sid, amount in (("INV-1", "73.00"), ("INV-2", "27.00")):
                    page.goto(
                        base
                        + http.DEFAULT_SHEET_SUPPLIER_UI_PATH
                        + "?embedded=operator&shipment_id="
                        + sid
                        + "&tab=financial"
                    )
                    row = (
                        page.locator("tr")
                        .filter(has=page.get_by_role("button", name="Всё распределение"))
                        .first
                    )
                    row.locator("summary").filter(has_text="Распределение").click()
                    expect(row).to_contain_text("По инвойсу " + sid + " — " + amount)
                    row.get_by_role("button", name="Всё распределение").click()
                    expect(dialog).to_contain_text("Списание подтверждено")
                    assert (
                        page.request.get(
                            base
                            + dialog.get_by_role("link", name="Открыть оригинал ПП").get_attribute("href")
                        ).body()
                        == FILE
                    )
                    dialog.get_by_role("button", name="Закрыть").click()
                browser.close()
            restricted = {"username": "factory", "role": "supplier", "allowed_sections": []}
            with (
                patch.object(http, "_web_auth_config", return_value={"configured": True, "enabled": True}),
                patch.object(http, "_authenticated_web_user", return_value=restricted),
            ):
                assert request(base, http.DEFAULT_CNY_DISTRIBUTIONS_PATH + "/" + did)[0] == 403
        finally:
            stop(server, thread)
    print("Chromium: shared original, two invoices, statement fees, request recovery and permissions OK")


if __name__ == "__main__":
    main()
