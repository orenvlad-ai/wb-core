#!/usr/bin/env python3
"""Playwright E2E for the isolated Finance cash UI using only synthetic data."""

from __future__ import annotations

import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import threading
import time
from unittest.mock import patch

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.adapters.finance_liquidity_auth import FixtureFinanceAuth  # noqa: E402
from packages.adapters.finance_liquidity_http import (  # noqa: E402
    FinanceHttpApp,
    build_finance_http_server,
)
from packages.application.finance_liquidity_cash import (  # noqa: E402
    FinanceCashService,
    bootstrap_finance_cash_store,
)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _operation(index: int) -> tuple[str, str]:
    return (f"browser-operation-{index}", f"browser-key-{index}")


def _field(page: object, name: str) -> object:
    return page.locator(f'[data-dialog-content] [name="{name}"]')


def _submit(page: object) -> None:
    kind = page.locator('[data-dialog-content]').get_attribute('data-kind')
    page.locator("[data-dialog-submit]").click()
    try:
        expect(page.locator("[data-dialog]")).to_be_hidden()
    except AssertionError as caught:
        raise AssertionError(
            f"dialog submit failed: {page.locator('[data-error]').inner_text()}"
        ) from caught
    if kind in {'opening', 'income', 'expense', 'transfer', 'reconcile', 'reverse', 'replace-opening', 'transfer-transition'}:
        _close_accepted_receipt(page)


def _close_accepted_receipt(page: object) -> None:
    """Check the latest native command without a blocking dialog."""
    assert page.locator('dialog.ff-operation-popup[open]').count() == 0
    dialog = page.locator('[data-cash-operator-receipt]')
    expect(dialog.locator('[data-ff-operation-receipt]')).to_have_attribute(
        'data-ff-operation-receipt', page._finance_receipt_identity)
    expect(dialog.locator('.ff-operation-check')).to_be_visible()
    dialog.get_by_role('button', name='Закрыть', exact=True).click()
    expect(dialog).to_be_hidden()


def _open(page: object, action: str) -> None:
    if action in {"income", "expense", "transfer", "reconcile"} and page.locator(f'[data-action="{action}"]').is_disabled():
        page.locator("[data-accounts] .account-card", has_text="Тестовая касса A").click()
        page.locator('[data-account-select]').select_option("")
    page.locator(f'[data-action="{action}"]').click()
    expect(page.locator("[data-dialog]")).to_be_visible()
    expect(page.locator("[data-dialog] [data-instance-label]")).to_have_text(
        "ТЕСТОВАЯ БАЗА · ИЗОЛИРОВАННЫЕ ДАННЫЕ"
    )


def _create_cash(page: object, name: str, responsible: str) -> None:
    _open(page, "new-cash")
    _field(page, "name").fill(name)
    _field(page, "responsible_name").fill(responsible)
    _submit(page)
    expect(page.locator("[data-accounts]", has_text=name)).to_be_visible()


def _opening(page: object, account_name: str, amount: str, comment: str) -> None:
    _open(page, "opening")
    _field(page, "target_account_id").select_option(label=account_name)
    _field(page, "occurred_at").fill("2026-09-21T10:00")
    _field(page, "amount").fill(amount)
    _field(page, "opening_evidence_ref").fill(comment)
    _submit(page)


def main() -> None:
    with TemporaryDirectory(prefix="finance-liquidity-browser-") as temporary:
        evidence_dir = Path(
            os.environ.get("FINANCE_LIQUIDITY_EVIDENCE_DIR", temporary)
        ).resolve()
        evidence_dir.mkdir(parents=True, exist_ok=True)
        database = Path(temporary) / "finance.sqlite"
        bootstrap_finance_cash_store(database)
        service = FinanceCashService(database)
        category_operation, category_key = _operation(1)
        service.create_category(
            {"name": "Тестовая статья расхода", "direction": "expense"},
            "fixture-admin",
            category_operation,
            category_key,
        )
        income_operation, income_key = _operation(2)
        service.create_category(
            {"name": "Тестовая статья поступления", "direction": "income"},
            "fixture-admin",
            income_operation,
            income_key,
        )
        actor = {
            "fixture-admin": {
                "username": "fixture-admin",
                "role": "admin",
                "capabilities": ["finance_admin", "finance_operate", "finance"],
            }
        }
        auth = FixtureFinanceAuth.__new__(FixtureFinanceAuth)
        auth.actors = actor
        port = _free_port()
        base_url = f"http://127.0.0.1:{port}"
        app = FinanceHttpApp(
            service,
            auth,
            read_enabled=True,
            write_enabled=True,
            csrf_secret="browser-fixture-csrf",
            static_dir=ROOT / "packages/adapters/finance_liquidity_static",
            allowed_origin=base_url,
            business_runtime_dir=Path(temporary),
            instance_label="ТЕСТОВАЯ БАЗА · ИЗОЛИРОВАННЫЕ ДАННЫЕ",
            store_id="finance-liquidity-pilot",
            store_mode="isolated_test",
        )
        server = build_finance_http_server("127.0.0.1", port, app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1440, "height": 1080}, color_scheme="dark", timezone_id="Asia/Yekaterinburg")
                page = context.new_page()
                console_errors: list[str] = []
                lost_response_seen = {"value": False}
                expected_validation_seen = {"value": False}
                submitted_posts: list[tuple[str, str]] = []
                operation_readbacks: list[str] = []
                operation_responses: list[tuple[str, int]] = []

                def observe_request(request: object) -> None:
                    if request.method in {'POST', 'PATCH'} and any('/v1/finance/'+part in request.url for part in ('documents', 'transfers', 'cash-reconciliations')):
                        page._finance_receipt_identity = request.header_value('x-operation-id')
                    if request.method == "POST" and request.url.endswith("/post"):
                        submitted_posts.append((request.url, request.header_value("x-operation-id") or ""))
                    if request.method == "GET" and "/v1/finance/operations/" in request.url:
                        operation_readbacks.append(request.url)

                page.on("request", observe_request)

                def observe_response(response: object) -> None:
                    if (
                        response.request.method == "GET"
                        and "/v1/finance/operations/" in response.url
                    ):
                        operation_responses.append((response.url, response.status))

                page.on("response", observe_response)
                page.on(
                    "console",
                    lambda message: console_errors.append(message.text)
                    if message.type == "error" and not lost_response_seen["value"] and not expected_validation_seen["value"]
                    else None,
                )
                page.context.add_cookies(
                    [{"name": "finance_fixture_session", "value": "fixture-admin", "url": base_url}]
                )
                page.goto(f"{base_url}/finance/?embedded=1", wait_until="networkidle")
                expect(page.locator("main > [data-instance-label]")).to_have_text(
                    "ТЕСТОВАЯ БАЗА · ИЗОЛИРОВАННЫЕ ДАННЫЕ"
                )
                expect(page.locator("[data-session-state]")).to_contain_text("Операции доступны")
                expect(page.locator("[data-accounts] .account-card")).to_have_count(3)

                _create_cash(page, "Тестовая касса A", "Тестовый оператор")
                _opening(page, "Тестовая касса A · Тестовый оператор", "1000,00", "Пересчитано с ответственным")
                try:
                    expect(page.locator("[data-accounts]", has_text="1\u202f000,00")).to_be_visible()
                except AssertionError as caught:
                    raise AssertionError(
                        f"opening balance did not render: accounts={page.locator('[data-accounts]').inner_text()!r}; error={page.locator('[data-error]').inner_text()!r}; session={page.locator('[data-session-state]').inner_text()!r}"
                    ) from caught
                _create_cash(page, "Тестовая касса B", "Тестовый оператор")
                _opening(page, "Тестовая касса B · Тестовый оператор", "0,00", "Подтверждено ответственным")

                expect(page.locator("[data-settings-groups] .settings-entry")).to_have_count(6)
                _open(page, "new-group")
                _field(page, "name").fill("Синтетическая группа")
                _submit(page)
                new_group = page.locator("[data-settings-groups] .settings-entry", has_text="Синтетическая группа")
                expect(new_group).to_be_visible()
                custom_category = next(item for item in service.list_categories() if item["name"] == "Тестовая статья расхода")
                group_id = next(item["group_id"] for item in service.list_category_groups()["groups"] if item["name"] == "Синтетическая группа")
                page.locator(f'[data-directory="categories:{custom_category["category_id"]}:set_group"]').click()
                _field(page, "group_id").select_option(group_id)
                _submit(page)
                expect(page.locator("[data-notice]")).to_contain_text("Изменение сохранено")
                _open(page, "expense")
                expect(page.locator('[data-dialog] optgroup[label="Синтетическая группа"] option')).to_have_text("Тестовая статья расхода")
                page.screenshot(path=evidence_dir / "cash-grouped-expense.png")
                page.locator('[data-dialog] [value="cancel"]').first.click()
                new_group = page.locator("[data-settings-groups] .settings-entry", has_text="Синтетическая группа")
                new_group.locator('[data-directory$=":archive"]').click()
                _submit(page)
                _open(page, "expense")
                expect(page.locator('[data-dialog] optgroup[label="Без группы"] option', has_text="Тестовая статья расхода")).to_have_count(1)
                page.screenshot(path=evidence_dir / "cash-archived-group-fallback.png")
                page.locator('[data-dialog] [value="cancel"]').first.click()
                plain_view = context.new_page()
                plain_view.route("**/v1/finance/category-groups", lambda route: route.fulfill(status=200, content_type="application/json", body='{"contract":"finance_cash_v1","data":{"enabled":false,"groups":[]}}'))
                plain_view.goto(f"{base_url}/finance/?embedded=1", wait_until="networkidle")
                expect(plain_view.locator('[data-action="new-group"]')).to_be_hidden()
                expect(plain_view.locator("[data-settings-groups]")).to_contain_text("после обновления справочника")
                plain_view.locator("[data-accounts] .account-card", has_text="Тестовая касса A").click()
                _open(plain_view, "expense")
                expect(plain_view.locator('[data-dialog] optgroup[label="Без группы"] option', has_text="Тестовая статья расхода")).to_have_count(1)
                plain_view.close()

                _open(page, "expense")
                _field(page, "source_account_id").select_option(label="Тестовая касса A · Тестовый оператор")
                _field(page, "category_id").select_option(label="Тестовая статья расхода")
                _field(page, "occurred_at").fill("2026-09-21T11:00")
                _field(page, "amount").fill("1200,00")
                _field(page, "purpose").fill("Личная оплата сотрудника")
                page.locator("[data-dialog-save-draft]").click()
                expect(page.locator("[data-dialog]")).to_be_hidden()
                failed_expense = page.locator(".history-row", has_text="Личная оплата сотрудника")
                expected_validation_seen["value"] = True
                failed_expense.locator("[data-post-draft]").click()
                expect(page.locator("[data-error]")).to_contain_text("добавьте пояснение")
                expect(failed_expense).to_contain_text("Черновик")
                failed_expense.locator("[data-edit-draft]").click()
                _field(page, "negative_balance_explanation").fill("Личное авансирование, требуется разбор")
                _submit(page)
                failed_expense.locator("[data-post-draft]").click()
                expect(failed_expense).to_contain_text("Проведено")
                _close_accepted_receipt(page)
                expect(page.locator("[data-attention]")).to_contain_text("Отрицательный остаток")
                expect(page.locator("[data-accounts]", has_text="требуется разбор")).to_be_visible()

                _open(page, "income")
                _field(page, "incoming_basis").select_option("categorized")
                _field(page, "target_account_id").select_option(label="Тестовая касса A · Тестовый оператор")
                _field(page, "category_id").select_option(label="Тестовая статья поступления")
                _field(page, "occurred_at").fill("2026-09-21T11:10")
                _field(page, "amount").fill("1500,00")
                _field(page, "purpose").fill("Тестовый приход")
                page.locator("[data-dialog-save-draft]").click()
                expect(page.locator("[data-dialog]")).to_be_hidden()
                draft = page.locator(".history-row", has_text="Тестовый приход")
                expect(draft).to_contain_text("Черновик")
                draft.locator("[data-post-draft]").click()
                # Posting refreshes the history asynchronously; wait for its
                # committed state rather than rejecting a still-pending reload.
                expect(draft).to_contain_text("Проведено")
                _close_accepted_receipt(page)
                expect(draft).to_contain_text("+1\u202f500,00")
                expect(failed_expense).to_contain_text("−1\u202f200,00")

                _open(page, "transfer")
                _field(page, "source_account_id").select_option(label="Тестовая касса A · Тестовый оператор")
                _field(page, "target_account_id").select_option(label="Тестовая касса B · Тестовый оператор")
                _field(page, "occurred_at").fill("2026-09-21T11:20")
                _field(page, "amount").fill("1500,00")
                _field(page, "purpose").fill("Перевод без подтверждения получателя")
                _field(page, "transfer_mode").select_option("instant")
                page.locator("[data-dialog-save-draft]").click()
                expect(page.locator("[data-dialog]")).to_be_hidden()
                lost_transfer = page.locator(".history-row", has_text="Перевод без подтверждения получателя")
                expect(lost_transfer).to_contain_text("Черновик")
                lost_transfer.locator("[data-post-draft]").click()
                expect(page.locator("[data-error]")).to_contain_text("Для этой операции добавьте пояснение")
                expect(lost_transfer).to_contain_text("Черновик")
                lost_transfer.locator("[data-edit-draft]").click()
                _field(page, "negative_balance_explanation").fill("Личное авансирование, требуется разбор")
                _submit(page)
                lost_response_status: list[int] = []
                lost_response_body: list[str] = []
                lost_response_operation_ids: list[str] = []

                def lose_post_response(route: object) -> None:
                    response = route.fetch()
                    lost_response_status.append(response.status)
                    lost_response_body.append(response.text())
                    lost_response_operation_ids.append(route.request.header_value("x-operation-id") or "")
                    lost_response_seen["value"] = True
                    route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body="<html><body>incomplete response</body></html>",
                    )

                page.route("**/v1/finance/documents/*/post", lose_post_response, times=1)
                posts_before_lost_response = len(submitted_posts)
                try:
                    with page.expect_request(
                        lambda request: request.method == "POST" and request.url.endswith("/post")
                    ) as lost_post_request, page.expect_response(
                        lambda response: response.request.method == "GET"
                        and "/v1/finance/operations/" in response.url
                        and response.status == 200
                    ) as lost_readback_response:
                        lost_transfer.locator("[data-post-draft]").click()
                except PlaywrightTimeoutError as caught:
                    pending_transfers = [
                        item
                        for item in service.list_documents()
                        if item["document_type"] == "transfer"
                    ]
                    raise AssertionError(
                        "lost-response readback timed out: "
                        f"post_status={lost_response_status!r}; "
                        f"post_body={lost_response_body!r}; "
                        f"post_operation_ids={lost_response_operation_ids!r}; "
                        f"submitted_posts={submitted_posts[posts_before_lost_response:]!r}; "
                        f"readback_requests={operation_readbacks!r}; "
                        f"readback_responses={operation_responses!r}; "
                        f"notice={page.locator('[data-notice]').inner_text()!r}; "
                        f"error={page.locator('[data-error]').inner_text()!r}; "
                        f"transfers={pending_transfers!r}"
                    ) from caught
                expect(page.locator("[data-notice]")).to_contain_text("Результат операции подтверждён")
                if not lost_response_seen["value"]:
                    raise AssertionError(f"invalid-response route did not run: {page.locator('[data-error]').inner_text()}")
                if lost_post_request.value.header_value("x-operation-id") != lost_response_operation_ids[0]:
                    raise AssertionError("lost-response route intercepted a different operation")
                if not lost_readback_response.value.url.endswith(
                    "/" + lost_response_operation_ids[0]
                ):
                    raise AssertionError("lost-response readback used a different operation")
                pending_transfers = [item for item in service.list_documents() if item["document_type"] == "transfer"]
                if not pending_transfers or pending_transfers[-1]["status"] != "posted":
                    raise AssertionError(f"invalid-response post did not become durable: {lost_response_status} {lost_response_body} {pending_transfers}")
                if lost_response_status != [200] or not lost_response_operation_ids[0]:
                    raise AssertionError(f"invalid-response post was not forwarded successfully: {lost_response_status}")
                if len(submitted_posts) != posts_before_lost_response + 1:
                    raise AssertionError(f"ambiguous response retried the write: {submitted_posts}")
                expected_readback = f"/v1/finance/operations/{lost_response_operation_ids[0]}"
                if not any(expected_readback in url for url in operation_readbacks):
                    raise AssertionError(f"same-operation readback was not requested: {operation_readbacks}")
                transfers = [item for item in service.list_documents() if item["document_type"] == "transfer"]
                if len(transfers) != 1 or transfers[0]["status"] != "posted":
                    raise AssertionError(f"invalid response created duplicate or missed transfer: {transfers}")

                _close_accepted_receipt(page)
                _open(page, "income")
                _field(page, "incoming_basis").select_option("categorized")
                _field(page, "target_account_id").select_option(label="Тестовая касса A · Тестовый оператор")
                _field(page, "category_id").select_option(label="Тестовая статья поступления")
                _field(page, "occurred_at").fill("2026-09-21T11:21")
                _field(page, "amount").fill("1500,00")
                _field(page, "purpose").fill("Похожее поступление требует решения")
                page.locator("[data-dialog-save-draft]").click()
                expect(page.locator("[data-dialog]")).to_be_hidden()
                duplicate_draft = page.locator(".history-row", has_text="Похожее поступление требует решения")
                duplicate_response_status: list[int] = []
                duplicate_operation_ids: list[str] = []

                def lose_duplicate_response(route: object) -> None:
                    response = route.fetch()
                    duplicate_response_status.append(response.status)
                    duplicate_operation_ids.append(route.request.header_value("x-operation-id") or "")
                    route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body="<html><body>incomplete duplicate response</body></html>",
                    )

                page.route("**/v1/finance/documents/*/post", lose_duplicate_response, times=1)
                stalled_readbacks: list[str] = []

                def stall_first_operation_readback(route: object) -> None:
                    stalled_readbacks.append(route.request.url)
                    # Keep the route pending beyond the UI deadline. Chromium's
                    # AbortController fires independently of this test callback.
                    time.sleep(6)
                    try:
                        route.continue_()
                    except PlaywrightError:
                        # The expected abort can dispose the pending route first.
                        pass

                page.route(
                    "**/v1/finance/operations/*",
                    stall_first_operation_readback,
                    times=1,
                )
                posts_before_duplicate_response = len(submitted_posts)
                readbacks_before_duplicate_response = len(operation_readbacks)
                with page.expect_response(
                    lambda response: response.request.method == "GET"
                    and "/v1/finance/operations/" in response.url
                    and response.status == 200
                ) as duplicate_operation_readback:
                    with page.expect_request(
                        lambda request: request.method == "POST"
                        and request.url.endswith("/post")
                    ) as duplicate_post_request:
                        duplicate_draft.locator("[data-post-draft]").click()
                duplicate_readback_payload = duplicate_operation_readback.value.json()
                expect(page.locator("[data-notice]")).to_contain_text("требует вашего решения")
                if duplicate_post_request.value.header_value("x-operation-id") != duplicate_operation_ids[0]:
                    raise AssertionError("duplicate-response route intercepted a different operation")
                expect(page.locator("[data-notice]")).to_contain_text("Деньги пока не изменены")
                expect(duplicate_draft).to_contain_text("Черновик")
                if duplicate_response_status != [409] or not duplicate_operation_ids[0]:
                    raise AssertionError(f"duplicate action was not durably recorded: {duplicate_response_status}")
                if len(submitted_posts) != posts_before_duplicate_response + 1:
                    raise AssertionError(f"duplicate action retried the write: {submitted_posts}")
                duplicate_readback = f"/v1/finance/operations/{duplicate_operation_ids[0]}"
                duplicate_readback_requests = operation_readbacks[
                    readbacks_before_duplicate_response:
                ]
                if (
                    duplicate_operation_readback.value.url != f"{base_url}{duplicate_readback}"
                    or duplicate_readback_payload.get("data", {}).get("operation_id")
                    != duplicate_operation_ids[0]
                    or duplicate_readback_payload.get("data", {}).get("action_required")
                    != "duplicate_confirmation"
                ):
                    raise AssertionError(
                        f"duplicate action readback was not the durable decision: "
                        f"{duplicate_operation_readback.value.url} {duplicate_readback_payload}"
                    )
                if stalled_readbacks != [f"{base_url}{duplicate_readback}"]:
                    raise AssertionError(
                        f"first same-operation readback was not stalled: {stalled_readbacks}"
                    )
                if duplicate_readback_requests != [
                    f"{base_url}{duplicate_readback}",
                    f"{base_url}{duplicate_readback}",
                ]:
                    raise AssertionError(
                        "readback timeout did not retry the exact same operation: "
                        f"{duplicate_readback_requests}"
                    )
                if not any(duplicate_readback in url for url in operation_readbacks):
                    raise AssertionError(f"duplicate action did not read back its operation: {operation_readbacks}")

                _close_accepted_receipt(page)
                lost_transfer.locator("[data-reverse]").click()
                _field(page, "occurred_at").fill("2026-09-21T11:22")
                _field(page, "reason").fill("Тестовая отмена перевода")
                _submit(page)
                transfer_correction = page.locator(".history-row", has_text="Тестовая отмена перевода")
                expect(transfer_correction).to_contain_text("Отмена перевода")
                expect(transfer_correction).to_contain_text("Тестовая касса B → Тестовая касса A")
                expect(transfer_correction).to_contain_text("Связано с исходной операцией")
                expect(transfer_correction.locator("[data-reverse]")).to_have_count(0)

                _open(page, "transfer")
                _field(page, "source_account_id").select_option(label="Тестовая касса A · Тестовый оператор")
                _field(page, "target_account_id").select_option(label="Тестовая касса B · Тестовый оператор")
                _field(page, "occurred_at").fill("2026-09-21T11:30")
                _field(page, "amount").fill("50,00")
                _field(page, "purpose").fill("Тестовый перевод в пути")
                _field(page, "transfer_mode").select_option("two_phase")
                _field(page, "negative_balance_explanation").fill("Личное авансирование, требуется разбор")
                _submit(page)
                transit = page.locator(".history-row", has_text="Тестовый перевод в пути")
                expect(transit).to_contain_text("В пути")
                transit.locator('[data-transfer-transition$=":complete"]').click()
                _field(page, "occurred_at").fill("2026-09-21T11:40")
                _submit(page)
                expect(transit).to_contain_text("Проведено")

                page.locator('[data-history-filters] [name="type"]').select_option("opening")
                page.locator('[data-history-filters]').get_by_role("button", name="Показать").click()
                opening = page.locator(
                    ".history-row", has_text="Тестовая касса A"
                ).locator("[data-replace-opening]")
                expect(opening).to_be_visible()
                opening.click()
                _field(page, "occurred_at").fill("2026-09-21T10:00")
                _field(page, "amount").fill("1100,00")
                _field(page, "reason").fill("Уточнили после пересчёта")
                _submit(page)
                expect(page.locator("[data-notice]")).to_contain_text("заменён")
                expect(page.locator(".history-row", has_text="Заменяет прежний начальный остаток")).to_be_visible()
                opening_correction = page.locator(
                    ".history-row", has_text="Исправление начального остатка: Уточнили после пересчёта"
                )
                expect(opening_correction).to_be_visible()
                expect(opening_correction).to_contain_text("−1\u202f000,00")
                expect(opening_correction.locator("[data-replace-opening]")).to_have_count(0)
                expect(page.locator("[data-history]")).not_to_contain_text("Opening reversal:")

                _create_cash(page, "Тестовая касса C", "Тестовый оператор")
                _opening(
                    page,
                    "Тестовая касса C · Тестовый оператор",
                    "-100,00",
                    "Отрицательный остаток подтверждён",
                )
                negative_opening = page.locator(
                    ".history-row", has_text="Тестовая касса C"
                )
                expect(negative_opening).to_contain_text("−100,00")
                negative_opening.locator("[data-replace-opening]").click()
                _field(page, "occurred_at").fill("2026-09-21T10:01")
                _field(page, "amount").fill("-90,00")
                _field(page, "reason").fill("Уточнили отрицательный остаток")
                _submit(page)
                negative_opening_correction = page.locator(
                    ".history-row",
                    has_text="Исправление начального остатка: Уточнили отрицательный остаток",
                )
                expect(negative_opening_correction).to_be_visible()
                expect(negative_opening_correction).to_contain_text("+100,00")

                page.locator('[data-history-filters] [name="type"]').select_option("")
                page.locator('[data-history-filters]').get_by_role("button", name="Показать").click()
                expense_reverse = failed_expense.locator("[data-reverse]")
                expect(expense_reverse).to_be_visible()
                expense_reverse.click()
                _field(page, "occurred_at").fill("2026-09-21T12:00")
                _field(page, "reason").fill("Тестовое исправление")
                _submit(page)
                expect(page.locator("[data-notice]")).to_contain_text("Исправление создано")
                expense_correction = page.locator(".history-row", has_text="Тестовое исправление")
                expect(expense_correction).to_contain_text("+1\u202f200,00")
                expect(expense_correction).to_contain_text("Связано с исходной операцией")
                expect(expense_correction.locator("[data-reverse]")).to_have_count(0)
                draft.locator("[data-reverse]").click()
                _field(page, "occurred_at").fill("2026-09-21T12:01")
                _field(page, "reason").fill("Тестовое исправление прихода")
                _submit(page)
                income_correction = page.locator(".history-row", has_text="Тестовое исправление прихода")
                expect(income_correction).to_contain_text("−1\u202f500,00")
                expect(income_correction.locator("[data-reverse]")).to_have_count(0)

                before_reconciliation = service.get_account(transfers[0]["source_account_id"])["balance_minor"]
                _open(page, "reconcile")
                _field(page, "account_id").select_option(label="Тестовая касса A · Тестовый оператор")
                _field(page, "week_ending").fill("2026-09-21")
                _field(page, "actual_amount").fill("1,00")
                page.locator("[data-dialog-submit]").click()
                expect(page.locator("[data-error]")).to_contain_text("Опишите причину расхождения")
                expect(page.locator("[data-dialog]")).to_be_visible()
                _field(page, "comment").fill("Нужна проверка наличных по смене")
                _submit(page)
                expect(page.locator("[data-attention]")).to_contain_text("Расхождение при сверке")
                expect(page.locator("[data-reconciliations]")).to_contain_text("Расчётный:")
                expect(page.locator("[data-reconciliations]")).to_contain_text("Фактический: 1,00")
                expect(page.locator("[data-reconciliations]")).to_contain_text("Зафиксировано:")
                expect(page.locator("[data-reconciliations]")).to_contain_text("ЕКТ")
                after_reconciliation = service.get_account(transfers[0]["source_account_id"])["balance_minor"]
                if before_reconciliation != after_reconciliation:
                    raise AssertionError("reconciliation changed money")

                _open(page, "income")
                _field(page, "target_account_id").select_option(label="Тестовая касса A · Тестовый оператор")
                _field(page, "occurred_at").fill("2026-09-21T14:00")
                _field(page, "amount").fill("10,00")
                _submit(page)
                funding_doc = next(item for item in service.list_documents() if item["funding_kind"] == "owner_funding")
                funding_entries = service.get_document(funding_doc["document_id"])["transactions"][0]["entries"]
                assert {entry["ledger_account_id"] for entry in funding_entries} == {
                    f"asset:{funding_doc['target_account_id']}", "system:owner_funding:RUB"
                }
                expect(page.locator("[data-history]")).to_contain_text("Пополнение собственными средствами")

                _open(page, "income")
                expect(_field(page, "incoming_basis")).to_have_value("owner_funding")
                expect(_field(page, "category_id")).to_be_hidden()
                _field(page, "target_account_id").select_option(label="Тестовая касса A · Тестовый оператор")
                _field(page, "occurred_at").fill("2026-09-21T14:02")
                _field(page, "amount").fill("5,00")
                _field(page, "purpose").fill("Тест смены основания")
                page.locator("[data-dialog-save-draft]").click()
                changed_basis = page.locator(".history-row", has_text="Тест смены основания")
                expect(changed_basis).to_contain_text("Черновик")
                changed_basis.locator("[data-edit-draft]").click()
                expect(_field(page, "incoming_basis")).to_have_value("owner_funding")
                _field(page, "incoming_basis").select_option("categorized")
                _field(page, "category_id").select_option(label="Тестовая статья поступления")
                _submit(page)
                basis_draft = next(item for item in service.list_documents() if item["purpose"] == "Тест смены основания")
                assert basis_draft["funding_kind"] is None and basis_draft["category_id"]
                changed_basis.locator("[data-edit-draft]").click()
                expect(_field(page, "incoming_basis")).to_have_value("categorized")
                _field(page, "new_counterparty_name").fill("Скрытый контрагент")
                _field(page, "incoming_basis").select_option("owner_funding")
                expect(_field(page, "category_id")).to_be_hidden()
                _submit(page)
                basis_draft = next(item for item in service.list_documents() if item["purpose"] == "Тест смены основания")
                assert basis_draft["funding_kind"] == "owner_funding" and basis_draft["category_id"] is None and basis_draft["counterparty_id"] is None
                assert all(item["name"] != "Скрытый контрагент" for item in service.list_counterparties())

                _open(page, "expense")
                _field(page, "source_account_id").select_option(label="Тестовая касса A · Тестовый оператор")
                _field(page, "category_id").select_option(label="Прочие расходы")
                _field(page, "occurred_at").fill("2026-09-21T14:05")
                _field(page, "amount").fill("1,00")
                _field(page, "purpose").fill("   ")
                page.locator("[data-dialog-submit]").click()
                expect(page.locator("[data-error]")).to_contain_text("напишите комментарий")
                expect(page.locator("[data-dialog]")).to_be_visible()
                page.get_by_role("button", name="Отмена").click()
                expect(page.locator("[data-dialog]")).to_be_hidden()

                expect(page.locator("[data-history]")).not_to_contain_text("Нет данных")
                _open(page, "transfer")
                expect(_field(page, "transfer_mode")).to_have_value("instant")
                page.screenshot(path=evidence_dir / "cash-transfer-dialog.png", full_page=True)
                page.get_by_role("button", name="Отмена").click()
                expect(page.locator("[data-dialog]")).to_be_hidden()
                page.screenshot(path=evidence_dir / "cash-desktop.png", full_page=True)
                page.locator("[data-settings-link]").click()
                expect(page.locator("[data-settings-audit]")).to_contain_text("Начальное добавление")
                expect(page.locator("[data-settings-audit]")).not_to_contain_text("audit_seed_")
                page.screenshot(path=evidence_dir / "cash-settings-audit.png", full_page=True)
                mobile_context = browser.new_context(viewport={"width": 390, "height": 844}, color_scheme="dark", timezone_id="Pacific/Honolulu")
                mobile = mobile_context.new_page()
                mobile.context.add_cookies(
                    [{"name": "finance_fixture_session", "value": "fixture-admin", "url": base_url}]
                )
                mobile.goto(f"{base_url}/finance/?embedded=1", wait_until="networkidle")
                expect(mobile.locator("[data-accounts]")).to_contain_text("Тестовая касса A")
                mobile.screenshot(path=evidence_dir / "cash-mobile.png", full_page=True)
                mobile.close()
                mobile_context.close()

                from packages.adapters.registry_upload_http_entrypoint import _render_sheet_vitrina_web_vitrina_ui

                def shell_html(grants: list[str]) -> str:
                    with patch.dict(os.environ, {"FINANCE_LIQUIDITY_ENABLED": "1", "FINANCE_LIQUIDITY_READ_ENABLED": "1"}, clear=False):
                        return _render_sheet_vitrina_web_vitrina_ui(
                            read_path="/v1/sheet-vitrina-v1/web-vitrina",
                            operator_path="/sheet-vitrina-v1/operator",
                            refresh_path="/v1/sheet-vitrina-v1/refresh",
                            job_path="/v1/sheet-vitrina-v1/job",
                            role="admin", allowed_sections=grants,
                        )

                allowed_shell = shell_html(["vitrina", "settings", "finance_admin"])
                denied_shell = shell_html(["vitrina", "settings"])

                def shell_route(route: object) -> None:
                    url = route.request.url
                    body = denied_shell if "denied=1" in url else allowed_shell
                    route.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)

                shell = context.new_page()
                shell.set_viewport_size({"width": 1365, "height": 768})
                shell.route("**/sheet-vitrina-v1/vitrina*", shell_route)
                shell.route("**/sheet-vitrina-v1/settings*", lambda route: route.fulfill(status=200, content_type="text/html", body="<h1>Настройки</h1>"))
                shell.goto(f"{base_url}/sheet-vitrina-v1/vitrina", wait_until="domcontentloaded")
                finance_button = shell.locator('[data-unified-tab-button="finance"]')
                expect(finance_button).to_be_visible()
                finance_button.click()
                expect(finance_button).to_have_attribute("aria-selected", "true")
                expect(shell.locator('[data-unified-tab-panel="finance"]')).to_be_visible()
                finance_frame = shell.frame_locator('[data-finance-embed-frame]')
                expect(finance_frame.locator("[data-instance-label]").first).to_have_text("ТЕСТОВАЯ БАЗА · ИЗОЛИРОВАННЫЕ ДАННЫЕ")
                expect(finance_frame.locator("[data-accounts] .account-card")).to_have_count(6)
                expect(finance_frame.locator('[data-action="income"]')).to_be_disabled()
                expect(finance_frame.locator("[data-account-operations-hint]")).to_contain_text("Выберите кассу")
                frame_box = shell.locator('[data-finance-embed-frame]').bounding_box()
                assert frame_box and frame_box["y"] + frame_box["height"] <= 768
                finance_frame.locator('[data-action="opening"]').click()
                opening_choices = finance_frame.locator('[data-dialog-content] [name="target_account_id"] option')
                assert opening_choices.count() == 4
                assert all("Тестовая касса A" not in label for label in opening_choices.all_inner_texts())
                expect(finance_frame.locator("[data-dialog-actions], .dialog-actions")).to_be_in_viewport()
                actions_box = finance_frame.locator(".dialog-actions").bounding_box()
                assert actions_box and 0 <= actions_box["y"] and actions_box["y"] + actions_box["height"] <= 768
                shell.screenshot(path=evidence_dir / "cash-shell-opening-dialog.png")
                finance_frame.get_by_role("button", name="Отмена").click()
                uninitialized_card = finance_frame.locator("[data-accounts] .account-card", has_text="Касса Владислав")
                uninitialized_card.click()
                expect(finance_frame.locator('[data-action="income"]')).to_be_disabled()
                finance_frame.locator('[data-action="opening"]').click()
                expect(finance_frame.locator('[name="target_account_id"]')).to_have_value(uninitialized_card.get_attribute("data-account-id"))
                finance_frame.get_by_role("button", name="Отмена").click()
                vlad_opening = service.create_document({
                    "document_type": "opening", "target_account_id": "cash_vladislav",
                    "amount": "345.67", "occurred_at": "2026-09-21T10:00:00Z",
                    "opening_evidence_type": "manual_confirmation",
                }, "fixture-admin", *_operation(9001))
                service.post_document(vlad_opening["document_id"], {"base_revision": vlad_opening["revision"]}, "fixture-admin", *_operation(9002))
                finance_frame.locator('[data-action="reload"]').click()
                hidden_card = finance_frame.locator('[data-accounts] .account-card', has_text="Касса Владислав")
                expect(hidden_card.locator(".balance")).to_have_text("—")
                expect(hidden_card.locator(".balance-note")).to_contain_text("Остаток скрыт")
                hidden_card.click()
                expect(finance_frame.locator('[data-action="income"]')).to_be_enabled()
                expect(finance_frame.locator('[data-action="expense"]')).to_be_enabled()
                shell.screenshot(path=evidence_dir / "cash-shell-vlad-hidden-balance.png", full_page=True)
                cash_card = finance_frame.locator("[data-accounts] .account-card", has_text="Тестовая касса A")
                cash_card.focus()
                cash_card.press("Enter")
                expect(cash_card).to_have_attribute("aria-pressed", "true")
                expect(finance_frame.locator("[data-account-operations-title]")).to_contain_text("Тестовая касса A")
                for action in ("expense", "income"):
                    finance_frame.locator(f'[data-action="{action}"]').click()
                    if action == "income":
                        finance_frame.locator('[name="incoming_basis"]').select_option("categorized")
                    expect(finance_frame.locator(".dialog-actions")).to_be_in_viewport()
                    actions_box = finance_frame.locator(".dialog-actions").bounding_box()
                    assert actions_box and 0 <= actions_box["y"] and actions_box["y"] + actions_box["height"] <= 768
                    assert finance_frame.locator(".dialog-scroll").evaluate("node => node.scrollHeight > node.clientHeight")
                    shell.screenshot(path=evidence_dir / f"cash-shell-{action}-dialog.png")
                    finance_frame.get_by_role("button", name="Отмена").click()
                finance_frame.locator('[data-action="transfer"]').click()
                expect(finance_frame.locator('[name="source_account_id"]')).to_have_value(cash_card.get_attribute("data-account-id"))
                expect(finance_frame.locator('[name="target_account_id"]')).to_have_value("")
                finance_frame.get_by_role("button", name="Отмена").click()
                expect(shell.locator('.shell-header [data-unified-tab-button="settings"]')).to_be_visible()
                shell.screenshot(path=evidence_dir / "cash-shell-finance.png", full_page=True)
                shell.locator('.shell-header [data-unified-tab-button="settings"]').click()
                expect(shell.locator('[data-unified-tab-panel="settings"]')).to_be_visible()
                expect(shell.frame_locator('[data-settings-embed-frame]').get_by_role("heading", name="Настройки")).to_be_visible()
                shell.screenshot(path=evidence_dir / "cash-shell-navigation.png", full_page=True)
                shell.goto(f"{base_url}/finance/", wait_until="domcontentloaded")
                expect(shell).to_have_url(f"{base_url}/sheet-vitrina-v1/vitrina?tab=finance")
                expect(shell.locator('[data-unified-tab-button="finance"]')).to_have_attribute("aria-selected", "true")
                shell.goto(f"{base_url}/sheet-vitrina-v1/vitrina?denied=1", wait_until="domcontentloaded")
                expect(shell.locator('[data-unified-tab-button="finance"]')).to_have_count(0)
                expect(shell.locator('[data-finance-embed-frame]')).not_to_have_attribute("src", "/finance/?embedded=1")
                shell.close()

                mobile_shell_context = browser.new_context(viewport={"width": 390, "height": 700}, color_scheme="dark")
                mobile_shell = mobile_shell_context.new_page()
                mobile_shell_context.add_cookies([{"name": "finance_fixture_session", "value": "fixture-admin", "url": base_url}])
                mobile_shell.route("**/sheet-vitrina-v1/vitrina*", shell_route)
                mobile_shell.goto(f"{base_url}/sheet-vitrina-v1/vitrina?tab=finance", wait_until="domcontentloaded")
                expect(mobile_shell.locator('[data-unified-tab-button="finance"]')).to_have_attribute("aria-selected", "true")
                expect(mobile_shell.frame_locator('[data-finance-embed-frame]').locator("[data-finance-app]")).to_be_visible()
                assert mobile_shell.locator('[data-unified-tab-panel="finance"]').bounding_box()["width"] <= 390
                mobile_frame = mobile_shell.frame_locator('[data-finance-embed-frame]')
                mobile_frame.locator('[data-action="opening"]').click()
                expect(mobile_frame.locator(".dialog-actions")).to_be_in_viewport()
                mobile_actions_box = mobile_frame.locator(".dialog-actions").bounding_box()
                assert mobile_actions_box and 0 <= mobile_actions_box["y"] and mobile_actions_box["y"] + mobile_actions_box["height"] <= 700
                mobile_shell.screenshot(path=evidence_dir / "cash-shell-mobile-opening-dialog.png")
                mobile_frame.get_by_role("button", name="Отмена").click()
                mobile_frame.locator("[data-accounts] .account-card", has_text="Тестовая касса A").click()
                for action in ("expense", "income"):
                    mobile_frame.locator(f'[data-action="{action}"]').click()
                    if action == "income":
                        mobile_frame.locator('[name="incoming_basis"]').select_option("categorized")
                    assert mobile_frame.locator(".dialog-scroll").evaluate("node => node.scrollHeight > node.clientHeight")
                    mobile_actions_box = mobile_frame.locator(".dialog-actions").bounding_box()
                    assert mobile_actions_box and 0 <= mobile_actions_box["y"] and mobile_actions_box["y"] + mobile_actions_box["height"] <= 700
                    mobile_shell.screenshot(path=evidence_dir / f"cash-shell-mobile-{action}-dialog.png")
                    mobile_frame.get_by_role("button", name="Отмена").click()
                mobile_shell.screenshot(path=evidence_dir / "cash-shell-mobile.png", full_page=True)
                mobile_shell_context.close()
                context.close()
                browser.close()
                if console_errors:
                    raise AssertionError(f"browser console errors: {console_errors}")
        finally:
            server.shutdown()
            server.server_close()
    print("finance_liquidity_browser_smoke: ok")


if __name__ == "__main__":
    main()
