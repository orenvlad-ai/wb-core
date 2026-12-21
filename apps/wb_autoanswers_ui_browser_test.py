#!/usr/bin/env python3
"""Read-only browser acceptance for compact autoanswers UI behavior."""

from __future__ import annotations

import base64
from copy import deepcopy
import json
from pathlib import Path
import unittest

from playwright.sync_api import Error as PlaywrightError, sync_playwright

from apps.sheet_vitrina_v1_web_vitrina_browser_smoke import LocalWebVitrinaFixtureServer
from apps.wb_autoanswers_production_ui_flow import _json_get
from apps.wb_autoanswers_runtime_test import MutableClock, feedback, successful_result
from apps.wb_autoanswers_publication_test import FakeWbTransport
from packages.application.wb_autoanswers_publication import AutoanswersPublicationWorker
from packages.application.wb_autoanswers_runtime import final_reply_hash, iso_utc, sha256_text


class _FakeJsonResponse:
    def __init__(self, *, status: int, payload: object) -> None:
        self.status = status
        self._payload = payload

    def json(self) -> object:
        return self._payload


class _FakeRequest:
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def get(self, *_args: object, **_kwargs: object) -> object:
        outcome = self.outcomes[self.calls]
        self.calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class _FakeContext:
    def __init__(self, outcomes: list[object]) -> None:
        self.request = _FakeRequest(outcomes)


def _route_unrelated_warehouse_options(route: object) -> None:
    """Keep Autoanswers UI acceptance isolated from a live WB warehouse GET."""

    route.fulfill(
        status=200,
        content_type="application/json; charset=utf-8",
        body=json.dumps(
            {
                "snapshot_date": "2026-08-01",
                "fetched_at": "2026-08-01T00:00:00Z",
                "pagination_complete": True,
                "raw_rows_digest": "sha256:fixture",
                "options": [],
            }
        ),
    )


class AutoanswersUiBrowserTest(unittest.TestCase):
    def test_status_waits_for_settings_and_review_table_stays_readable(self) -> None:
        fixture = LocalWebVitrinaFixtureServer(with_ready_snapshot=False)
        with fixture as base_url, sync_playwright() as playwright:
            settings = fixture.entrypoint.handle_sheet_feedbacks_autoanswers_settings_request()
            settings["settings"].update(master_enabled=True, mode="auto_all", force_off=False)
            settings["lifecycle"] = dict(desired=True, actual=True, lifecycle_state="running", drift_status="matched")
            settings["runtime"]["progress"].update(
                stop_reason="no_eligible_jobs",
                last_confirmed_publication_at="2026-07-20T11:59:00Z",
                live_backlog=dict(verified=True, fresh=True, unresolved=0, regular=0, overdue=0, blocked=0,
                                  unconfirmed_publications=[dict(feedback_id="old", supplier_article="Old", age_seconds=4600000)]),
            )
            rows = [
                dict(id="sent", productDetails=dict(product_name="Полное название", supplier_article="(Matte) iPhone 15 / 16"),
                     text="Короткий отзыв", pros="Красиво", cons="Сложно", productValuation=4, has_photo=True,
                     createdDate="2026-07-20T10:00:00Z", processing_status="generated", publication_status="published",
                     generated_reply="Черновик", answer=dict(text="Ответ на WB. " * 35)),
                dict(id="rating", wb_processed_without_answer=True, processing_status="synced"),
                dict(id="pending", publication_status="publish_pending_readback", processing_status="approved"),
                dict(id="check", priority_unanswered=True, processing_status="terminal_error",
                     error="owner_policy_unsafe_public_reply", text="<svg>" + "x" * 250),
            ]
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 800}, timezone_id="UTC")
            errors, reads = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/supply/wb-warehouses/exclusion-options", _route_unrelated_warehouse_options)
            page.route("**/feedbacks/local?*", lambda route: route.fulfill(json=dict(
                contract_name="sheet_vitrina_v1_feedbacks_local", items=rows, total=len(rows))))
            page.route("**/feedbacks/autoanswers/settings", lambda route: reads.append(route))
            page.goto(base_url + "/sheet-vitrina-v1/vitrina?tab=feedbacks", wait_until="domcontentloaded")
            table = page.locator(".autoanswers-table")
            table.wait_for()
            badge = page.locator("[data-autoanswers-master-status]")
            self.assertEqual(badge.inner_text(), "Проверяем статус…")
            self.assertEqual(badge.get_attribute("aria-busy"), "true")
            spinner = badge.locator(".inventory-balance-progress-spinner")
            self.assertTrue(spinner.is_visible())
            self.assertEqual(spinner.evaluate("e => getComputedStyle(e).animationName"), "inventory-balance-spin")
            self.assertEqual(page.locator("[data-autoanswers-unresolved]").inner_text(), "—")
            reads[0].fulfill(status=503, json={"error": "unavailable"})
            page.locator("[data-autoanswers-master-status].is-error").wait_for()
            self.assertEqual(badge.inner_text(), "Не удалось проверить статус")
            self.assertFalse(spinner.is_visible())
            with page.expect_request("**/feedbacks/autoanswers/settings"):
                page.locator("[data-autoanswers-refresh]").click()
            self.assertTrue(spinner.is_visible())
            reads[1].fulfill(json=settings)
            page.locator("[data-autoanswers-master-status].is-on").wait_for()
            self.assertEqual(badge.inner_text(), "Работает")
            self.assertEqual(badge.get_attribute("aria-busy"), "false")
            self.assertFalse(spinner.is_visible())
            self.assertTrue(all(r.request.method == "GET" for r in reads))
            self.assertEqual(page.locator("[data-autoanswers-last-reply]").inner_text(), "11:59")
            self.assertEqual(page.locator("[data-autoanswers-unresolved]").inner_text(), "0")
            self.assertFalse(page.locator("[data-autoanswers-escalations]").is_visible())
            presentations = page.evaluate("""() => {
                const server = state.feedbacks.server;
                const status = overrides => autoanswersServiceStatus(server, {...server.lifecycle, ...overrides}, {});
                return [
                    status({business_mode:"manual"}), status({business_mode:"draft_only"}),
                    status({lifecycle_state:"off", desired:false, actual:false}),
                    status({lifecycle_state:"suspended_by_master", actual:false}),
                    status({lifecycle_state:"starting", actual:false}),
                    status({lifecycle_state:"unconfirmed", drift_status:"unknown", actual:false}),
                    status({stop_reason:"worker_unavailable"}),
                    status({stop_reason:"daily_budget_reached"}),
                    status({lifecycle_state:"running", actual:false})
                ];
            }""")
            self.assertEqual(presentations, [
                ["Ручной режим", "off"], ["Только черновики", "off"], ["Автоответы выключены", "off"],
                ["Обновления приостановлены", "paused"], ["Запускаем автоответы…", "checking"],
                ["Проверяем статус…", "checking"], ["Обработчик не отвечает", "error"],
                ["Исчерпан дневной лимит", "paused"], ["Нет данных о работе службы", "error"],
            ])
            self.assertNotIn("Old", page.locator(".autoanswers-workspace").inner_text())
            self.assertEqual(table.locator(".autoanswers-row-status").all_inner_texts(),
                             ["Опубликован", "Обработано WB", "Сверяем с WB", "Проверить"])
            self.assertNotIn("Черновик", table.inner_text())
            self.assertNotIn("Полное название", table.inner_text())
            self.assertIn("15 / 16", table.inner_text())
            self.assertIn("Плюсы", table.inner_text())
            self.assertIn("Минусы", table.inner_text())
            self.assertEqual(table.locator(".autoanswers-review-text svg").count(), 0)
            for width in (1440, 1024, 921, 760, 390, 320):
                page.set_viewport_size(dict(width=width, height=850))
                self.assertTrue(page.locator("[data-autoanswers-result]").evaluate("e => e.scrollWidth <= e.clientWidth + 1"), width)
                self.assertTrue(page.locator(".autoanswers-workspace").evaluate("e => e.scrollWidth <= e.clientWidth + 1"), width)
                self.assertTrue(table.locator(".autoanswers-answer-text").evaluate(
                    "e => e.clientWidth >= e.scrollWidth && e.clientHeight >= e.scrollHeight"), width)
                if width > 920:
                    self.assertTrue(table.locator(".autoanswers-answer-text").evaluate(
                        """e => e.offsetWidth > e.closest('tr').querySelector('[data-label="Отзыв"]').offsetWidth"""))
                    self.assertTrue(table.locator(".autoanswers-row-status").evaluate_all(
                        "nodes => nodes.every(e => e.clientWidth >= e.scrollWidth && e.offsetHeight < 31)"))
            page.locator("[data-feedbacks-answer-filters] > summary").click()
            page.locator('[data-autoanswers-filter="rating"]').select_option("4")
            with page.expect_request("**/feedbacks/local?*rating=4"):
                page.locator("[data-autoanswers-apply]").click()
            with page.expect_request("**/feedbacks/local?*") as reset:
                page.locator("[data-autoanswers-reset]").click()
            self.assertNotIn("rating=", reset.value.url)
            self.assertEqual(errors, [])
            browser.close()

    def test_live_backlog_colors_require_fresh_confirmed_count(self) -> None:
        cases = [
            ({"verified": True, "fresh": True, "unresolved": 0}, "success", "без ответа 0"),
            ({"verified": True, "fresh": True, "unresolved": 0, "observed_count": 1, "answered_via_followup": 1,
              "awaiting_followup": 0}, "success", "ответили на дополнение · 1"),
            ({"verified": True, "fresh": True, "unresolved": 1}, "warning", "без ответа 1"),
            ({"verified": True, "fresh": True, "unresolved": 8, "blocked": 8, "oldest_wb_seconds": 316800,
              "expires_in_seconds": 2,
              "blocked_cases": [{"feedback_id": "unanswered", "supplier_article": "<svg>Стекло",
                                 "age_seconds": 316800, "reason": "OWNER_DECISION_MISSING", "has_draft": False}]},
             "warning", "без ответа 8"),
            ({"verified": True, "fresh": True, "unresolved": 10}, "warning", "без ответа 10"),
            ({"verified": True, "fresh": True, "unresolved": 11}, "error", "без ответа 11"),
            ({"verified": True, "fresh": False, "unresolved": 0}, "unknown", "данные сверки устарели"),
            ({"verified": False, "fresh": True, "unresolved": 0}, "unknown", "ещё не подтверждено"),
            ({"verified": True, "fresh": True, "unresolved": None}, "unknown", "ещё не подтверждено"),
            ({"verified": True, "fresh": True}, "unknown", "ещё не подтверждено"),
        ]
        current = cases[0][0]
        fixture = LocalWebVitrinaFixtureServer(with_ready_snapshot=True)
        with fixture as base_url:
            base_payload = fixture.entrypoint.handle_sheet_feedbacks_autoanswers_settings_request()
            def route_settings(route: object) -> None:
                payload = deepcopy(base_payload)
                payload["runtime"]["progress"]["live_backlog"] = current
                payload["runtime"]["progress"]["stop_reason"] = "review_required"
                payload["settings"].update(master_enabled=True, mode="auto_all", force_off=False)
                payload["lifecycle"] = {"lifecycle_state": "running", "drift_status": "matched",
                                        "business_mode": "auto_all", "desired": True, "actual": True}
                route.fulfill(status=200, content_type="application/json; charset=utf-8", body=json.dumps(payload, ensure_ascii=False))
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                context.route("**/v1/sheet-vitrina-v1/feedbacks/autoanswers/settings", route_settings)
                context.route("**/v1/sheet-vitrina-v1/supply/wb-warehouses/exclusion-options", _route_unrelated_warehouse_options)
                page = context.new_page()
                try:
                    for current, tone, text in cases:
                        with self.subTest(live=current):
                            page.goto(base_url + "/sheet-vitrina-v1/vitrina?tab=feedbacks", wait_until="domcontentloaded")
                            node = page.locator("[data-autoanswers-live-backlog]")
                            page.wait_for_function("""([tone, text]) => {
                                const node = document.querySelector('[data-autoanswers-live-backlog]');
                                return node && node.dataset.backlogTone === tone && node.textContent.includes(text);
                            }""", arg=[tone, text])
                            page.locator("[data-feedbacks-queue-details] > summary").click()
                            self.assertIn(text, node.inner_text())
                            self.assertEqual(page.locator("[data-autoanswers-unresolved]").inner_text(),
                                             "—" if tone == "unknown" else str(current["unresolved"]))
                            review = page.locator("[data-autoanswers-review-queue]")
                            self.assertFalse(review.is_visible())
                            self.assertEqual(page.locator("[data-autoanswers-show-review]").is_visible(), bool(current.get("blocked_cases")))
                            if current.get("blocked_cases"):
                                self.assertEqual("Работает", page.locator("[data-autoanswers-master-status]").inner_text())
                                self.assertEqual("8", page.locator("[data-autoanswers-blocked]").inner_text())
                                page.locator("[data-autoanswers-show-review]").click()
                                self.assertIn("Не подтверждена версия правил", review.inner_text())
                                self.assertIn("Нет черновика", review.inner_text())
                                self.assertEqual(review.locator("svg").count(), 0)
                                self.assertEqual(review.locator("button").get_attribute("data-autoanswers-open"), "unanswered")
                            colors = node.evaluate("""node => {
                                const css = getComputedStyle(node);
                                const palette = getComputedStyle(document.documentElement);
                                const tone = node.dataset.backlogTone;
                                const token = tone === 'unknown' ? '--muted' : '--' + (tone === 'error' ? 'error' : tone) + '-text';
                                return {actual: css.color, expected: palette.getPropertyValue(token).trim(), borderWidth: css.borderLeftWidth};
                            }""")
                            # Resolve the CSS variable through an element so its
                            # normalized browser color can be compared directly.
                            expected_color = page.evaluate("""color => {
                                const node = document.createElement('span');
                                node.style.color = color; document.body.appendChild(node);
                                const result = getComputedStyle(node).color; node.remove(); return result;
                            }""", colors["expected"])
                            self.assertEqual(colors["actual"], expected_color)
                            self.assertEqual(colors["borderWidth"], "4px")
                            if tone == "unknown":
                                self.assertNotIn("без ответа 0", node.inner_text())
                            if current.get("blocked_cases"):
                                page.wait_for_function("""() => document.querySelector(
                                    '[data-autoanswers-live-backlog]').dataset.backlogTone === 'unknown'""", timeout=5000)
                                self.assertFalse(review.is_visible())
                                self.assertIn("Сверка WB устарела", page.locator("[data-autoanswers-checked]").inner_text())
                                self.assertEqual("—", page.locator("[data-autoanswers-unresolved]").inner_text())
                                self.assertEqual("Работает", page.locator("[data-autoanswers-master-status]").inner_text())
                finally:
                    browser.close()

    def test_original_links_to_the_actual_reply_without_offering_a_duplicate(self):
        fixture = LocalWebVitrinaFixtureServer(with_ready_snapshot=True)
        with fixture as base_url:
            repo = fixture.entrypoint.autoanswers_repository
            repo.update_settings(master_enabled=True, mode="manual", actor_id="local_operator")
            parent = feedback("old-message", text="Есть пузырьки")
            child = dict(feedback("new-message", text="К утру всё ровно", answer="Рады, что пузырьки исчезли."),
                         parentFeedbackId=parent["id"])
            for raw in (parent, child):
                repo.upsert_feedback(raw, source_stream="fixture", run_kind="steady")
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    page = browser.new_page(viewport={"width": 1280, "height": 850})
                    page.route("**/v1/sheet-vitrina-v1/supply/wb-warehouses/exclusion-options", _route_unrelated_warehouse_options)
                    page.goto(base_url + "/sheet-vitrina-v1/vitrina?tab=feedbacks", wait_until="domcontentloaded")
                    parent_row = page.locator(".autoanswers-table tr").filter(has_text="Есть пузырьки")
                    parent_row.wait_for()
                    self.assertEqual(parent_row.locator(".autoanswers-row-status").inner_text(), "Есть ответ")
                    self.assertIn("Ответили на дополнение", parent_row.inner_text())
                    self.assertEqual(parent_row.locator("[data-autoanswers-copy]").count(), 0)
                    parent_row.locator('[data-autoanswers-open="old-message"]').click()
                    dialog = page.locator("[data-autoanswers-detail-dialog][open]")
                    dialog.wait_for()
                    self.assertIn("Ответили на дополнение", dialog.inner_text())
                    self.assertNotIn("Сгенерировать ответ", dialog.inner_text())
                    dialog.get_by_text("Открыть дополнение").click()
                    dialog.get_by_text("Рады, что пузырьки исчезли.").wait_for()
                    dialog.get_by_text("Открыть исходный отзыв").click()
                    dialog.get_by_text("Ответили на дополнение").wait_for()
                finally:
                    browser.close()

    def test_unconfirmed_case_opens_read_only_from_queue_even_when_inventory_expires(self) -> None:
        fixture = LocalWebVitrinaFixtureServer(with_ready_snapshot=True)
        with fixture as base_url:
            repo = fixture.entrypoint.autoanswers_repository
            clock = MutableClock()
            repo.now_factory = clock
            repo.update_settings(master_enabled=True, mode="auto_all", actor_id="local_operator")
            raw = feedback("lost-123")
            raw["productDetails"]["supplierArticle"] = "Matte iPhone 17"
            repo.upsert_feedback(raw, source_stream="unanswered", run_kind="steady")
            repo.enqueue_processing(raw["id"], trigger_source="steady_sync", actor_id="sync")
            job = repo.claim_processing_job(worker_id="ai")
            repo.complete_generation(job["processing_key"], result=successful_result(), worker_id="ai")
            transport = FakeWbTransport()
            transport.current_details[raw["id"]] = raw
            worker = AutoanswersPublicationWorker(repository=repo, transport=transport, worker_id="pub")
            worker.run_once()
            worker.run_once()
            clock.advance(86400)
            repo.upsert_feedback(feedback("waiting"), source_stream="unanswered", run_kind="steady")
            clock.advance(3600)
            repo.upsert_feedback(feedback("recent"), source_stream="unanswered", run_kind="steady")
            repo.save_sync_cursor("wb_feedback_full_unanswered_inventory", cursor={
                "coverage_confirmed": True, "completed_at": iso_utc(clock()),
                "remote_count_at_start": 3, "remote_count_at_end": 3, "feedback_ids": ["lost-123", "recent", "waiting"],
            }, successful=True)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                page = browser.new_page(viewport={"width": 1280, "height": 850})
                page.route("**/v1/sheet-vitrina-v1/supply/wb-warehouses/exclusion-options", _route_unrelated_warehouse_options)
                page.goto(base_url + "/sheet-vitrina-v1/vitrina?tab=feedbacks", wait_until="domcontentloaded")
                box = page.locator("[data-autoanswers-escalations]")
                page.locator("[data-autoanswers-master-status][aria-busy=false]").wait_for()
                self.assertFalse(box.is_visible())
                self.assertNotIn("от суток", page.locator("[data-autoanswers-master-status]").inner_text())
                page.locator("[data-feedbacks-queue-details] > summary").click()
                box.wait_for()
                live = page.locator("[data-autoanswers-live-backlog]")
                for text in ("без ответа 3", "до часа 1", "ждут от часа 1", "требуют разбора 1", "1 дн. 1 ч", "1 ч 0 мин"):
                    self.assertIn(text, live.inner_text())
                clock.advance(901)
                page.set_viewport_size({"width": 390, "height": 844})
                page.reload(wait_until="domcontentloaded")
                page.locator("[data-feedbacks-queue-details] > summary").click()
                box.wait_for()
                self.assertIn("сверки устарели", live.inner_text())
                self.assertNotIn("до часа 1", live.inner_text())
                self.assertIn("Повторная отправка заблокирована", box.inner_text())
                box.get_by_role("button", name="Matte iPhone 17", exact=False).click()
                case = page.locator("[data-autoanswers-case]")
                case.wait_for()
                self.assertIn("lost-123", case.inner_text())
                self.assertIn("HTTP 204", case.inner_text())
                self.assertIn("поддержку WB", case.inner_text())
                self.assertEqual(page.locator("[data-autoanswers-approve], [data-autoanswers-publish]").count(), 0)
                self.assertEqual(len(transport.write_calls), 1)
                browser.close()

    def test_production_json_get_retries_only_transient_connection_reset(self) -> None:
        context = _FakeContext(
            [
                PlaywrightError("read ECONNRESET"),
                _FakeJsonResponse(status=200, payload={"ok": True}),
            ]
        )
        self.assertEqual(
            _json_get(context, "https://example.invalid/read-only", label="fixture", retry_delay_seconds=0),
            {"ok": True},
        )
        self.assertEqual(context.request.calls, 2)

        http_failure = _FakeContext([_FakeJsonResponse(status=500, payload={"error": "failed"})])
        with self.assertRaisesRegex(AssertionError, "expected HTTP 200"):
            _json_get(
                http_failure,
                "https://example.invalid/read-only",
                label="fixture",
                retry_delay_seconds=0,
            )
        self.assertEqual(http_failure.request.calls, 1)

        non_transient = _FakeContext([PlaywrightError("certificate rejected")])
        with self.assertRaisesRegex(PlaywrightError, "certificate rejected"):
            _json_get(
                non_transient,
                "https://example.invalid/read-only",
                label="fixture",
                retry_delay_seconds=0,
            )
        self.assertEqual(non_transient.request.calls, 1)

        exhausted = _FakeContext([PlaywrightError("read ECONNRESET")] * 3)
        with self.assertRaisesRegex(PlaywrightError, "ECONNRESET"):
            _json_get(
                exhausted,
                "https://example.invalid/read-only",
                label="fixture",
                retry_delay_seconds=0,
            )
        self.assertEqual(exhausted.request.calls, 3)

    def test_open_error_badge_refreshes_after_external_lifecycle_recovery(self) -> None:
        fixture = LocalWebVitrinaFixtureServer(with_ready_snapshot=True)
        with fixture as base_url:
            repository = fixture.entrypoint.autoanswers_repository
            repository.update_settings(
                master_enabled=True,
                mode="auto_all",
                actor_id="local_operator",
            )
            base_payload = (
                fixture.entrypoint.handle_sheet_feedbacks_autoanswers_settings_request()
            )
            error_payload = deepcopy(base_payload)
            error_payload["lifecycle"] = {
                "desired": True,
                "actual": False,
                "lifecycle_state": "error",
                "drift_status": "blocked",
                "stop_reason": "worker_error",
                "last_error": "publication_already_exists",
                "components": {
                    "worker": {
                        "desired": True,
                        "actual": False,
                        "drift_status": "blocked",
                    },
                    "readonly_sync": {
                        "desired": True,
                        "actual": True,
                        "drift_status": "matched",
                    },
                },
            }
            running_payload = deepcopy(base_payload)
            running_payload["runtime"]["progress"].update(
                stop_reason="no_eligible_jobs",
                live_backlog={"verified": True, "fresh": True, "unresolved": 0},
            )
            running_payload["lifecycle"] = {
                "desired": True,
                "actual": True,
                "lifecycle_state": "running",
                "drift_status": "matched",
                "stop_reason": "",
                "last_error": "",
                "components": {
                    "worker": {
                        "desired": True,
                        "actual": True,
                        "drift_status": "matched",
                    },
                    "readonly_sync": {
                        "desired": True,
                        "actual": True,
                        "drift_status": "matched",
                    },
                },
                "runtime_schedule": {
                    "last_scheduler_tick_at": "2026-07-25T10:00:00Z",
                },
            }
            settings_requests = 0

            def route_settings(route: object) -> None:
                nonlocal settings_requests
                settings_requests += 1
                route.fulfill(
                    status=200,
                    content_type="application/json; charset=utf-8",
                    body=(
                        json.dumps(
                            error_payload if settings_requests == 1 else running_payload,
                            ensure_ascii=False,
                        )
                    ),
                )

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                context.route(
                    "**/v1/sheet-vitrina-v1/feedbacks/autoanswers/settings",
                    route_settings,
                )
                context.route(
                    "**/v1/sheet-vitrina-v1/supply/wb-warehouses/exclusion-options",
                    _route_unrelated_warehouse_options,
                )
                page = context.new_page()
                page.goto(
                    base_url + "/sheet-vitrina-v1/vitrina?tab=feedbacks",
                    wait_until="domcontentloaded",
                )
                status = page.locator("[data-autoanswers-master-status]")
                status.wait_for()
                status.locator("span", has_text="Ошибка обработки отзывов").wait_for()
                self.assertEqual(status.get_attribute("aria-busy"), "false")
                page.wait_for_function(
                    """() => document.querySelector('[data-autoanswers-master-status]').textContent === 'Работает'""",
                    timeout=7000,
                )
                self.assertGreaterEqual(settings_requests, 2)
                browser.close()

    def test_review_card_only_offers_the_displayed_draft_with_distinct_hashes(self) -> None:
        fixture = LocalWebVitrinaFixtureServer(with_ready_snapshot=True)
        with fixture as base_url:
            repo = fixture.entrypoint.autoanswers_repository
            clock = MutableClock()
            repo.now_factory = clock
            repo.update_settings(master_enabled=True, mode="draft_only", actor_id="local_operator")
            ids = ["no-draft", "with-draft"]
            answer = "Здравствуйте.\nСпасибо  за отзыв."
            for name in ids:
                repo.upsert_feedback(feedback(name), source_stream="unanswered", run_kind="steady")
                key = repo.enqueue_processing(name, trigger_source="steady_sync", actor_id="sync")["processing_key"]
                repo.claim_processing_job(worker_id="worker")
                if name == "no-draft":
                    repo.record_processing_terminal(key, error_code="OWNER_PIPELINE_INVALID", worker_id="worker")
                else:
                    repo.settle_budget(key, actual_cost_usd=".03")
                    repo.complete_generation(key, result=successful_result(final_reply=answer), worker_id="worker")
            repo.save_sync_cursor("wb_feedback_full_unanswered_inventory", cursor={
                "coverage_confirmed": True, "completed_at": iso_utc(clock()), "feedback_ids": ids,
                "remote_count_at_start": 2, "remote_count_at_end": 2,
            }, successful=True)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                page = browser.new_page(viewport={"width": 1280, "height": 850})
                page.route("**/v1/sheet-vitrina-v1/supply/wb-warehouses/exclusion-options", _route_unrelated_warehouse_options)
                page.goto(base_url + "/sheet-vitrina-v1/vitrina?tab=feedbacks", wait_until="domcontentloaded")
                page.locator("[data-autoanswers-show-review]").click()
                page.locator('[data-autoanswers-review-queue] [data-autoanswers-open="no-draft"]').click()
                dialog = page.locator("[data-autoanswers-detail-dialog][open]")
                dialog.wait_for()
                self.assertEqual(dialog.locator("[data-autoanswers-approve]").count(), 0)
                page.keyboard.press("Escape")
                page.locator('.autoanswers-table [data-autoanswers-open="with-draft"]').click()
                button = dialog.locator("[data-autoanswers-approve]")
                button.wait_for(timeout=6000)
                displayed = dialog.locator("[data-autoanswers-manual-reply]").input_value()
                self.assertNotEqual(sha256_text(displayed), final_reply_hash(displayed))
                self.assertEqual(button.get_attribute("data-review-sha"), sha256_text(displayed))
                self.assertEqual(button.get_attribute("data-publication-sha"), final_reply_hash(displayed))
                self.assertFalse(repo.get_feedback("with-draft")["publications"])
                browser.close()

    def test_technical_spoiler_names_not_run_checks_before_generation(self) -> None:
        fixture = LocalWebVitrinaFixtureServer(with_ready_snapshot=True)
        with fixture as base_url:
            repository = fixture.entrypoint.autoanswers_repository
            repository.update_settings(master_enabled=True, mode="manual", actor_id="local_operator")
            repository.upsert_feedback(
                feedback("browser-not-generated", text="Отзыв ещё не отправлялся в AI"),
                source_stream="steady",
                run_kind="steady",
            )
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.goto(
                    base_url + "/sheet-vitrina-v1/vitrina?tab=feedbacks",
                    wait_until="domcontentloaded",
                )
                page.locator('[data-feedbacks-subpanel="server-reviews"]:not([hidden])').wait_for()
                page.wait_for_function("document.querySelectorAll('[data-autoanswers-open]').length === 1")
                page.locator("[data-autoanswers-open]").click()
                dialog = page.locator("[data-autoanswers-detail-dialog][open]")
                dialog.wait_for()
                dialog.locator(".autoanswers-technical summary").click()
                expanded = dialog.locator("[data-autoanswers-detail-body]").inner_text()
                for marker in (
                    "AI ещё не запускался",
                    "JSON contract: не запускался",
                    "Hard gates: не запускались",
                    "Fallback: не применялся",
                    "Media uncertainty: не проверялась",
                ):
                    self.assertIn(marker, expanded)
                self.assertEqual(dialog.locator("[data-autoanswers-generate]").count(), 1)
                self.assertEqual(dialog.locator("[data-autoanswers-publish]").count(), 0)
                browser.close()

    def test_current_queued_job_suppresses_duplicate_manual_generation(self) -> None:
        fixture = LocalWebVitrinaFixtureServer(with_ready_snapshot=True)
        with fixture as base_url:
            repository = fixture.entrypoint.autoanswers_repository
            repository.update_settings(master_enabled=True, mode="manual", actor_id="local_operator")
            outcome = repository.upsert_feedback(
                feedback("browser-current-queued", text="Отзыв уже поставлен в очередь"),
                source_stream="steady",
                run_kind="steady",
            )
            repository.enqueue_manual_processing(
                "browser-current-queued",
                content_version=outcome["content_version"],
                actor_id="local_operator",
            )
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.goto(
                    base_url + "/sheet-vitrina-v1/vitrina?tab=feedbacks",
                    wait_until="domcontentloaded",
                )
                page.locator('[data-feedbacks-subpanel="server-reviews"]:not([hidden])').wait_for()
                page.wait_for_function("document.querySelectorAll('[data-autoanswers-open]').length === 1")
                page.locator("[data-autoanswers-open]").click()
                dialog = page.locator("[data-autoanswers-detail-dialog][open]")
                dialog.wait_for()
                self.assertIn("В очереди", dialog.locator("[data-autoanswers-detail-body]").inner_text())
                self.assertEqual(dialog.locator("[data-autoanswers-generate]").count(), 0)
                self.assertEqual(dialog.locator("[data-autoanswers-publish]").count(), 0)
                browser.close()

    def test_limits_modal_context_focus_readback_and_immutable_run_cap(self) -> None:
        fixture = LocalWebVitrinaFixtureServer(with_ready_snapshot=True)
        with fixture as base_url:
            repository = fixture.entrypoint.autoanswers_repository
            # Synthetic native source account for this layout fixture. The
            # limits write below retains its actual command in the native TX;
            # convenient fake lifecycle flags never prove execution.
            from packages.application.change_registry_observer import ChangeRegistryReadSurface
            from packages.application import operator_autoanswers_settings as operator
            fixture.entrypoint.change_registry_read_surface=ChangeRegistryReadSurface(repository.runtime_dir,seller_id='autoanswers-ui-fixture')
            preview = repository.preview_mode_transition(
                "draft_only",
                actor_id="local_operator",
                run_max_usd="0.50",
            )
            applied = repository.apply_mode_transition(
                "draft_only",
                actor_id="local_operator",
                preview_id=preview["preview_id"],
            )
            run_id = applied["sweep"]["transition_run_id"]
            with repository.transaction() as conn:
                repository._set_stop_reason(  # noqa: SLF001 - UI pause fixture
                    conn,
                    "daily_budget_reached",
                    at=fixture.now,
                )

            posted: list[dict[str, object]] = []

            def settings_payload() -> dict[str, object]:
                payload = (
                    fixture.entrypoint.handle_sheet_feedbacks_autoanswers_settings_request()
                )
                payload["lifecycle"] = {
                    "desired": True,
                    "actual": True,
                    "lifecycle_state": "running",
                    "drift_status": "matched",
                    "components": {
                        "worker": {
                            "desired": True,
                            "actual": True,
                            "drift_status": "matched",
                        },
                        "readonly_sync": {
                            "desired": True,
                            "actual": True,
                            "drift_status": "matched",
                        },
                    },
                }
                payload["runtime"]["progress"]["stop_reason"] = (
                    "daily_budget_reached"
                )
                payload["budget"]["daily_used_and_reserved_usd"] = payload[
                    "settings"
                ]["daily_cap_usd"]
                return payload

            def route_settings(route: object) -> None:
                if route.request.method == "POST":
                    body = route.request.post_data_json
                    posted.append(dict(body))
                    command=operator.command(body,actor='local_operator',account='autoanswers-ui-fixture')
                    repository.update_settings(
                        operator_command=command,
                        expected_policy_epoch=body['expected_policy_epoch'],
                        expected_settings_revision=body['expected_settings_revision'],
                        hourly_cap_usd=body["hourly_cap_usd"],
                        daily_cap_usd=body["daily_cap_usd"],
                        monthly_cap_usd=body["monthly_cap_usd"],
                        max_paid_reviews_per_hour=body[
                            "max_paid_reviews_per_hour"
                        ],
                        global_paid_review_concurrency=body[
                            "global_paid_review_concurrency"
                        ],
                        max_inflight_role_calls=body["max_inflight_role_calls"],
                        max_materialized_processing_jobs=body[
                            "max_materialized_processing_jobs"
                        ],
                        actor_id="local_operator",
                    )
                    payload = settings_payload()
                    payload["confirmed_limits"] = {
                        key: payload["settings"][key]
                        for key in (
                            "hourly_cap_usd",
                            "daily_cap_usd",
                            "monthly_cap_usd",
                            "max_paid_reviews_per_hour",
                            "global_paid_review_concurrency",
                            "max_inflight_role_calls",
                            "max_materialized_processing_jobs",
                        )
                    }
                    payload['acceptance']=operator.read(fixture.entrypoint,command)
                    payload["mutation_status"] = "confirmed"
                else:
                    payload = settings_payload()
                route.fulfill(
                    status=200,
                    content_type="application/json; charset=utf-8",
                    body=json.dumps(payload, ensure_ascii=False),
                )

            page_errors: list[str] = []
            console_errors: list[str] = []
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                # This fixture does not own the global WB session monitoring service.
                context.route("**/sources-sessions?scope=alerts", lambda route: route.fulfill(json={"notifications": []}))
                context.route(
                    "**/v1/sheet-vitrina-v1/feedbacks/autoanswers/settings",
                    route_settings,
                )
                context.route(
                    "**/v1/sheet-vitrina-v1/supply/wb-warehouses/exclusion-options",
                    _route_unrelated_warehouse_options,
                )
                page = context.new_page()
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                page.on(
                    "console",
                    lambda message: console_errors.append(message.text)
                    if message.type == "error"
                    else None,
                )
                page.goto(
                    base_url + "/sheet-vitrina-v1/vitrina?tab=feedbacks",
                    wait_until="domcontentloaded",
                )
                page.locator("[data-autoanswers-increase-limit]").wait_for()
                self.assertEqual(page.locator("[data-autoanswers-master-status]").inner_text(), "Исчерпан дневной лимит")
                page.locator("[data-autoanswers-increase-limit]").click()
                modal = page.locator("[data-autoanswers-limits-modal]:not([hidden])")
                modal.wait_for()
                daily_input = modal.locator(
                    '[data-autoanswers-setting="daily_cap_usd"]'
                )
                self.assertTrue(daily_input.evaluate("node => node === document.activeElement"))
                daily_context = modal.locator(
                    '[data-autoanswers-limit-current="daily_cap_usd"]'
                ).inner_text()
                self.assertIn("Израсходовано и зарезервировано", daily_context)
                self.assertIn("текущий лимит", daily_context)
                self.assertIn("новый лимит", daily_context)
                run_cap_text = modal.locator(
                    "[data-autoanswers-active-run-cap]"
                ).inner_text()
                self.assertIn("$0.50", run_cap_text)
                self.assertIn(run_id, run_cap_text)
                modal_style = modal.locator(".autoanswers-limits-modal").evaluate(
                    "node => ({background: getComputedStyle(node).backgroundColor, opacity: getComputedStyle(node).opacity})"
                )
                # The dialog is an operator-modal-card using --ui-surface (#141519).
                self.assertEqual(modal_style["background"], "rgb(20, 21, 25)")
                self.assertEqual(modal_style["opacity"], "1")

                daily_input.fill("6")
                modal.locator("[data-autoanswers-save-limits]").click()
                page.wait_for_function(
                    """() => {
                      const node = document.querySelector('[data-autoanswers-limits-result]');
                      return node && node.textContent.includes('Сохранено и подтверждено сервером');
                    }"""
                )
                self.assertEqual(repository.settings().daily_cap_usd, 6.0)
                self.assertEqual(
                    repository.reconciliation_status()["run_max_usd"],
                    "0.50000000",
                )
                self.assertEqual(len(posted), 1)
                self.assertTrue(
                    str(posted[0]["expected_settings_revision"]).startswith(
                        "sha256:"
                    )
                )
                self.assertEqual(
                    posted[0]["expected_policy_epoch"],
                    repository.settings().policy_epoch,
                )
                self.assertEqual(page_errors, [])
                self.assertEqual(console_errors, [])
                browser.close()

    def test_compact_detail_autogrow_full_answer_copy_media_and_narrow_layout(self) -> None:
        fixture = LocalWebVitrinaFixtureServer(with_ready_snapshot=True)
        with fixture as base_url:
            repository = fixture.entrypoint.autoanswers_repository
            repository.update_settings(master_enabled=True, mode="manual", actor_id="local_operator")
            row = feedback("browser-autoanswers", text="Отзыв с подробным описанием установки")
            row["pros"] = ""
            row["cons"] = ""
            row["bables"] = []
            row["photoLinks"].append(
                {
                    "fullSize": "https://cdn.example/photo-2.jpg",
                    "miniSize": "https://cdn.example/photo-2-mini.jpg",
                }
            )
            row["video"] = {"link": "https://videofeedback01.wbbasket.ru/master.m3u8"}
            outcome = repository.upsert_feedback(row, source_stream="steady", run_kind="steady")
            media_root = Path(fixture.runtime_dir) / "wb_autoanswers_media" / "browser" / "1"
            media_root.mkdir(parents=True)
            photo_path = media_root / "photo.png"
            preview_path = media_root / "preview.png"
            frame_path = media_root / "frame.jpg"
            pixel = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
            )
            photo_path.write_bytes(pixel)
            preview_path.write_bytes(pixel)
            frame_path.write_bytes(b"\xff\xd8\xffframe")
            repository.update_media_result(
                feedback_id=row["id"],
                content_version=outcome["content_version"],
                kind="photo",
                ordinal=0,
                fetch_status="downloaded",
                local_path=str(photo_path),
                sha256="a" * 64,
                mime_type="image/png",
                byte_size=photo_path.stat().st_size,
            )
            repository.update_media_result(
                feedback_id=row["id"],
                content_version=outcome["content_version"],
                kind="photo",
                ordinal=1,
                fetch_status="downloaded",
                local_path=str(photo_path),
                sha256="e" * 64,
                mime_type="image/png",
                byte_size=photo_path.stat().st_size,
            )
            repository.update_media_result(
                feedback_id=row["id"],
                content_version=outcome["content_version"],
                kind="video",
                ordinal=0,
                fetch_status="frames_extracted",
                local_path=str(media_root / "master.m3u8"),
                sha256="b" * 64,
                mime_type="application/vnd.apple.mpegurl",
                byte_size=100,
                preview={
                    "local_path": str(preview_path),
                    "sha256": "c" * 64,
                    "mime_type": "image/png",
                    "byte_size": preview_path.stat().st_size,
                },
            )
            repository.replace_video_frames(
                feedback_id=row["id"],
                content_version=outcome["content_version"],
                frames=[
                    {
                        "local_path": str(frame_path),
                        "sha256": "d" * 64,
                        "mime_type": "image/jpeg",
                        "byte_size": frame_path.stat().st_size,
                    }
                ],
            )
            job = repository.enqueue_manual_processing(
                row["id"], content_version=outcome["content_version"], actor_id="local_operator"
            )
            repository.claim_processing_job(worker_id="browser-fixture")
            repository.settle_budget(job["processing_key"], actual_cost_usd="0.0123")
            repository.complete_generation(
                job["processing_key"],
                result=successful_result("public_only", final_reply=(
                    "Здравствуйте. Спасибо, что так подробно описали установку стекла и поделились "
                    "фотографиями. Рады, что автоматический бокс помог аккуратно совместить стекло с экраном. "
                    "Особенно приятно читать, что инструкция была понятной и вам удалось справиться с наклейкой "
                    "самостоятельно. Надеемся, что пользоваться телефоном с новым стеклом будет удобно. Пусть "
                    "оно долго сохраняет гладкость и прозрачность и бережёт экран от царапин. Благодарим за ваш "
                    "выбор."
                )),
                worker_id="browser-fixture",
            )

            page_errors: list[str] = []
            console_errors: list[str] = []
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1440, "height": 900})
                # This fixture does not own the global WB session monitoring service.
                context.route("**/sources-sessions?scope=alerts", lambda route: route.fulfill(json={"notifications": []}))
                context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base_url)
                context.route(
                    "**/v1/sheet-vitrina-v1/supply/wb-warehouses/exclusion-options",
                    _route_unrelated_warehouse_options,
                )
                page = context.new_page()
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                page.on(
                    "console",
                    lambda message: console_errors.append(message.text) if message.type == "error" else None,
                )
                page.goto(base_url + "/sheet-vitrina-v1/vitrina?tab=feedbacks", wait_until="domcontentloaded")
                page.locator('[data-feedbacks-subpanel="server-reviews"]:not([hidden])').wait_for()
                page.wait_for_function(
                    "document.querySelectorAll('[data-autoanswers-open]').length === 1"
                )
                normal_pause = page.evaluate(
                    """() => processOperationalPresentation({
                      desired: true,
                      actual: false,
                      lifecycle_state: "error",
                      drift_status: "blocked",
                      stop_reason: "hourly_budget_reached",
                      last_error: "worker oneshot exited"
                    })"""
                )
                self.assertEqual(
                    normal_pause,
                    {"label": "Работает · штатная пауза", "tone": "warning"},
                )
                backlog = page.locator("[data-autoanswers-backlog]")
                self.assertEqual(backlog.count(), 1)
                self.assertTrue(backlog.is_disabled())

                answer_box = page.locator(".autoanswers-answer-box")
                before_text = answer_box.inner_text()
                box_metrics = answer_box.evaluate(
                    "node => ({height: node.getBoundingClientRect().height, overflowY: getComputedStyle(node).overflowY, background: getComputedStyle(node).backgroundColor, color: getComputedStyle(node).color})"
                )
                self.assertGreater(box_metrics["height"], 90)
                self.assertEqual(box_metrics["overflowY"], "visible")
                self.assertGreater(answer_box.bounding_box()["width"], page.locator('td[data-label="Отзыв"]').bounding_box()["width"])
                self.assertTrue(answer_box.evaluate("el => el.clientHeight >= el.scrollHeight"))
                self.assertNotEqual(box_metrics["background"], "rgb(248, 250, 252)")
                self.assertNotEqual(box_metrics["color"], "rgb(0, 0, 0)")
                page.locator("[data-feedbacks-queue-details] > summary").click()
                page.locator("[data-autoanswers-run-details] > summary").click()
                queue_metrics = page.locator("[data-autoanswers-queue-metrics]")
                self.assertEqual(queue_metrics.locator(".autoanswers-queue-metric").count(), 27)
                self.assertIn("Начальный состав", queue_metrics.inner_text())
                self.assertIn("Добавлено после старта", queue_metrics.inner_text())
                self.assertEqual(page.locator("[data-autoanswers-progress-bars] .autoanswers-progress-row").count(), 2)
                self.assertEqual(page.locator("[data-autoanswers-content-progress-bars] .autoanswers-progress-row").count(), 2)
                self.assertEqual(page.locator("[data-autoanswers-progress-card]").count(), 2)
                all_card = page.locator('[data-autoanswers-progress-card="all"]')
                content_card = page.locator('[data-autoanswers-progress-card="content-bearing"]')
                self.assertIn("Все отзывы", all_card.inner_text())
                self.assertIn("Отзывы с содержанием", content_card.inner_text())
                self.assertIn("1 из 1", content_card.inner_text())
                card_styles = page.evaluate(
                    """() => {
                      const all = document.querySelector('[data-autoanswers-progress-card="all"]');
                      const content = document.querySelector('[data-autoanswers-progress-card="content-bearing"]');
                      return {
                        gap: content.getBoundingClientRect().top - all.getBoundingClientRect().bottom,
                        allBackground: getComputedStyle(all).backgroundColor,
                        contentBackground: getComputedStyle(content).backgroundColor,
                        allBorder: getComputedStyle(all).borderColor,
                        contentBorder: getComputedStyle(content).borderColor
                      };
                    }"""
                )
                self.assertGreaterEqual(card_styles["gap"], 14)
                self.assertTrue(
                    card_styles["allBackground"] != card_styles["contentBackground"]
                    or card_styles["allBorder"] != card_styles["contentBorder"]
                )
                page.locator("[data-autoanswers-copy]").click()
                page.get_by_role("button", name="Скопировано").wait_for()
                self.assertEqual(answer_box.inner_text(), before_text)
                self.assertEqual(page.evaluate("navigator.clipboard.readText()"), before_text)

                page.locator("[data-autoanswers-open]").click()
                dialog = page.locator("[data-autoanswers-detail-dialog][open]")
                dialog.wait_for()
                self.assertEqual(page.locator(".autoanswers-technical").count(), 2)
                self.assertEqual(page.locator("[data-autoanswers-limits]").count(), 1)
                technical = dialog.locator("[data-autoanswers-detail-technical]")
                self.assertEqual(technical.count(), 1)
                self.assertFalse(technical.evaluate("node => node.open"))
                visible = dialog.locator("[data-autoanswers-detail-body]").inner_text()
                for marker in ("Товар", "Фото и видео покупателя", "Ответ Wildberries", "Готовый ответ", "Статус"):
                    self.assertIn(marker, visible)
                for omitted in ("Плюсы:", "Минусы:", "Теги:", "Route:", "JSON contract", "Audit trail"):
                    self.assertNotIn(omitted, visible)
                self.assertEqual(dialog.locator('.autoanswers-media-item[alt="Фото покупателя"]').count(), 2)
                self.assertEqual(dialog.locator(".autoanswers-media-item").count(), 3)
                media_items = dialog.locator(".autoanswers-media-item")
                media_items.first.wait_for(state="visible")
                page.wait_for_function(
                    "node => node.complete && node.naturalWidth > 0",
                    arg=media_items.first.element_handle(),
                )
                self.assertGreater(media_items.first.evaluate("node => node.naturalWidth"), 0)
                self.assertEqual(media_items.first.get_attribute("loading"), None)

                editor = dialog.locator("[data-autoanswers-manual-reply]")
                initial = editor.evaluate("node => ({client: node.clientHeight, scroll: node.scrollHeight})")
                self.assertGreaterEqual(initial["client"] + 2, initial["scroll"])
                editor.fill(("Длинный проверочный текст ответа. " * 30).strip())
                grown = editor.evaluate("node => ({client: node.clientHeight, scroll: node.scrollHeight})")
                self.assertGreaterEqual(grown["client"] + 2, grown["scroll"])

                technical.locator("summary").click()
                expanded = dialog.locator("[data-autoanswers-detail-body]").inner_text()
                for marker in ("Route:", "JSON contract", "Audit trail", "Hard gates"):
                    self.assertIn(marker, expanded)

                page.set_viewport_size({"width": 390, "height": 844})
                width = dialog.evaluate("node => node.getBoundingClientRect().width")
                self.assertLessEqual(width, 390)
                overflow = page.evaluate(
                    """() => ({
                      documentWidth: document.documentElement.scrollWidth,
                      viewportWidth: document.documentElement.clientWidth,
                      widest: Array.from(document.querySelectorAll('body *'))
                        .map(node => { const rect = node.getBoundingClientRect(); return {tag: node.tagName, cls: node.className || '', left: rect.left, right: rect.right, width: rect.width, scroll: node.scrollWidth}; })
                        .filter(item => item.right > document.documentElement.clientWidth + 1 || item.width > document.documentElement.clientWidth + 1 || item.scroll > document.documentElement.clientWidth + 1)
                        .sort((a, b) => Math.max(b.right, b.width, b.scroll) - Math.max(a.right, a.width, a.scroll))
                        .slice(0, 8)
                    })"""
                )
                self.assertLessEqual(
                    overflow["documentWidth"],
                    overflow["viewportWidth"] + 1,
                    overflow["widest"],
                )
                self.assertEqual(page_errors, [])
                self.assertEqual(console_errors, [])
                browser.close()

if __name__ == "__main__":
    unittest.main(verbosity=2)
