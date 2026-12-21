#!/usr/bin/env python3
"""Free fake-WB tests for publication idempotency and mandatory readback."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from packages.adapters.wb_autoanswers import WbAutoanswersHttpError, WbAutoanswersTransportError
from packages.application.wb_autoanswers_publication import AutoanswersPublicationWorker
from packages.application.wb_autoanswers_runtime import AutoanswersRepository, AutoanswersRuntimeError, final_reply_hash
from apps.wb_autoanswers_runtime_test import MutableClock, feedback, successful_result


class FakeWbTransport:
    def __init__(self) -> None:
        self.write_calls: list[tuple[str, str]] = []
        self.status: int | Exception = 204
        self.readbacks: list[dict | None | Exception] = []
        self.current_details: dict[str, dict] = {}

    def create_answer(self, *, feedback_id: str, text: str) -> int:
        self.write_calls.append((feedback_id, text))
        if isinstance(self.status, Exception):
            raise self.status
        return self.status

    def fetch_detail(self, feedback_id: str) -> dict | None:
        if not any(item[0] == feedback_id for item in self.write_calls):
            detail = self.current_details.get(feedback_id)
            if isinstance(detail, Exception):
                raise detail
            return detail
        value = self.readbacks.pop(0) if self.readbacks else None
        if isinstance(value, Exception):
            raise value
        return {"id": feedback_id, **value} if isinstance(value, dict) else value


class PublicationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.clock = MutableClock()
        self.env: dict[str, str] = {}
        self.repo = AutoanswersRepository(runtime_dir=Path(self.temp.name), now_factory=self.clock, env=self.env)
        self.transport = FakeWbTransport()
        self.worker = AutoanswersPublicationWorker(
            repository=self.repo, transport=self.transport, worker_id="publication-test"
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def approved(self, feedback_id: str = "publish", *, route: str = "public_only") -> tuple[str, str]:
        self.transport.current_details[feedback_id] = feedback(feedback_id)
        self.repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        outcome = self.repo.upsert_feedback(
            feedback(feedback_id), source_stream="unanswered", run_kind="steady"
        )
        job = self.repo.enqueue_processing(
            feedback_id, trigger_source="steady_sync", actor_id="sync"
        )
        self.repo.claim_processing_job(worker_id="ai")
        stored = self.repo.complete_generation(
            job["processing_key"], result=successful_result(route), worker_id="ai"
        )
        detail = self.repo.get_feedback(feedback_id)
        return stored["processing_key"], detail["publications"][0]["publication_key"]

    @staticmethod
    def empty_feedback(feedback_id: str, *, created_at: str) -> dict:
        row = feedback(feedback_id, text="")
        row["pros"] = ""
        row["cons"] = ""
        row["photoLinks"] = []
        row["productValuation"] = 5
        row["createdDate"] = created_at
        return row

    def manual_reviewed(self, feedback_id: str = "manual", *, route: str = "public_only") -> dict:
        detail = feedback(feedback_id, text="Пришло разбитое стекло") if route == "seller_chat" else feedback(feedback_id)
        self.transport.current_details[feedback_id] = detail
        self.env["WB_CORE_WEB_AUTH_USERNAME"] = "reviewer"
        self.repo.update_settings(master_enabled=True, mode="manual", actor_id="admin")
        self.repo.upsert_feedback(detail, source_stream="unanswered", run_kind="steady")
        job = self.repo.enqueue_manual_processing(feedback_id, content_version=1, actor_id="reviewer")
        self.repo.claim_processing_job(worker_id="ai")
        result = successful_result(route)
        if route == "seller_chat":
            result["final_reply"] = "Здравствуйте. Напишите в чат продавца по коду WB-A123."
            result["case_code"] = "WB-A123"
        stored = self.repo.complete_generation(job["processing_key"], result=result, worker_id="ai")
        reviewed = self.repo.save_manual_reply_review(
            job["processing_key"],
            reply=result["final_reply"],
            guard_passed=True,
            guard_errors=[],
            actor_id="reviewer",
        )
        self.assertIn(stored["state"], {"generated", "needs_review"})
        return reviewed

    def inventory(self, *ids):
        self.repo.save_sync_cursor("wb_feedback_full_unanswered_inventory", cursor={
            "coverage_confirmed": True, "completed_at": self.clock().isoformat(),
            "remote_count_at_start": len(ids), "remote_count_at_end": len(ids), "feedback_ids": list(ids),
        }, successful=True)
        return self.repo.unanswered_inventory_status()

    def observe(self, raw):
        self.transport.current_details[raw["id"]] = raw
        self.repo.upsert_feedback(raw, source_stream="fixture", run_kind="steady")

    def test_older_terminal_error_covered_only_after_confirmed_child_reply(self):
        self.repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        parent = dict(feedback("early", text="Наклеилось нормально, но есть пузыри"), productValuation=3)
        self.observe(parent)
        job = self.repo.enqueue_processing("early", trigger_source="steady_sync", actor_id="sync")
        self.repo.claim_processing_job(worker_id="ai")
        self.repo.record_processing_terminal(job["processing_key"], error_code="POSITIVE_ACK_MISSING", worker_id="ai")
        # The parent observation can lag behind the child by a full sync window.
        follow = dict(feedback("late", text="За ночь пузырьки исчезли, всё идеально"), parentFeedbackId="early")
        self.observe(follow)
        self.assertEqual(self.inventory("early", "late")["awaiting_followup"], 1)
        self.assertEqual(self.repo.get_feedback("early")["followup_status"], "awaiting_followup")
        self.repo.recover_unanswered_inventory(actor_id="tick")
        child = self.repo.claim_processing_job(worker_id="ai")
        self.assertEqual(child["feedback_id"], "late")
        history, sha = self.repo.followup_history("late")
        self.assertIsNone(history["previous_public_reply"])
        self.assertEqual(json.loads(history["previous_review_text"])[0]["rating"], 3)
        reply = "Здравствуйте. Рады, что пузырьки исчезли и стекло легло ровно."
        self.repo.complete_generation(child["processing_key"], worker_id="ai",
                                      result=successful_result(final_reply=reply, followup_history_sha256=sha))
        self.assertTrue(self.worker.run_once()["write_attempted"])
        self.assertEqual(self.inventory("early", "late")["answered_via_followup"], 0)
        self.transport.readbacks = [
            dict(follow, answer={"text": reply, "state": "reviewRequired"}),
            dict(follow, answer={"text": reply, "state": "wbRu"}),
        ]
        self.assertEqual(self.worker.run_once()["state"], "needs_review")
        self.assertEqual(self.repo.get_feedback("late")["answer"]["state"], "reviewRequired")
        self.assertEqual(self.inventory("early")["answered_via_followup"], 0)
        self.assertIsNone(self.worker.run_once())
        self.clock.advance(301)
        verification = self.repo.claim_missing_readback(worker_id="publication-test")
        self.assertEqual(self.worker.readback(verification)["state"], "published")
        self.assertEqual(self.transport.write_calls, [("late", reply)])
        self.assertIsNone(self.worker.run_once())
        summary = self.inventory("early")
        self.assertEqual([summary[k] for k in ("observed_count", "unresolved", "answered_via_followup", "blocked")],
                         [1, 0, 1, 0])
        self.assertEqual(summary["blocked_cases"], [])
        self.assertEqual(self.repo.recover_unanswered_inventory(actor_id="tick")["admitted"], 0)
        original = self.repo.public_feedback("early")
        self.assertEqual(original["followup_status"], "answered_via_followup")
        self.assertFalse(original["answer"]["text"])
        self.assertEqual(original["publications"], [])
        listed = self.repo.list_feedbacks(filters={"unanswered": True})["items"]
        self.assertEqual([(r["id"], r["followup_status"], r["priority_unanswered"]) for r in listed],
                         [("early", "answered_via_followup", False)])

    def test_new_child_link_during_post_is_preserved_without_another_write(self):
        self.approved("old")
        self.assertTrue(self.worker.run_once()["write_attempted"])
        self.transport.readbacks = [dict(feedback("old", answer=self.transport.write_calls[0][1]),
                                         childFeedbackId="during-send")]
        self.assertEqual(self.worker.run_once()["state"], "published")
        self.assertEqual(self.repo.get_feedback("old")["child_feedback_id"], "during-send")
        self.assertEqual(len(self.transport.write_calls), 1)

    def test_arrival_at_preflight_cancels_parent_and_never_starts_post(self):
        self.approved("old")
        self.transport.current_details["old"]["childFeedbackId"] = "update"
        self.assertFalse(self.worker.run_once()["write_attempted"])
        self.assertFalse(self.transport.write_calls)
        self.assertEqual(self.repo.get_feedback("old")["publications"][0]["attempts"], 0)
        self.assertEqual(self.repo.get_feedback("old")["followup_status"], "awaiting_followup")
        self.assertIsNone(self.worker.run_once())

    def test_reverse_link_after_claim_stops_write_under_durable_lock(self):
        self.approved("old")
        claim = self.repo.claim_publication_job(worker_id="pub")
        self.observe(dict(feedback("new"), parentFeedbackId="old"))
        with self.assertRaises(AutoanswersRuntimeError) as error:
            self.repo.begin_publication_write(claim["publication_key"], worker_id="pub")
        self.assertEqual(error.exception.code, "superseded_by_followup")
        self.assertEqual(self.repo.get_feedback("old")["publications"][0]["attempts"], 0)

    def test_ambiguous_parent_post_remains_readback_only_despite_answered_update(self):
        self.approved("old")
        self.transport.status = WbAutoanswersTransportError("timeout")
        self.worker.run_once()
        self.observe(dict(feedback("new", answer="Рады, что получилось."), parentFeedbackId="old"))
        self.assertEqual(self.worker.run_once()["state"], "needs_review")
        self.assertEqual(self.inventory("old")["pending_confirmation"], 1)
        self.assertEqual(self.inventory("old")["answered_via_followup"], 0)
        self.assertIsNone(self.repo.get_feedback("old")["followup_status"])
        self.assertEqual(len(self.transport.write_calls), 1)

    def test_recheck_history_blocks_different_public_advice_before_write(self):
        self.repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        self.observe(dict(feedback("old", answer="Потяните плёнку медленно."), childFeedbackId="new"))
        self.observe(dict(feedback("new", text="Так и делала, но не получилось"), parentFeedbackId="old"))
        job = self.repo.enqueue_processing("new", trigger_source="steady_sync", actor_id="sync")
        self.repo.claim_processing_job(worker_id="ai")
        _, sha = self.repo.followup_history("new")
        self.repo.settle_budget(job["processing_key"], actual_cost_usd=0.04)
        self.repo.complete_generation(job["processing_key"], worker_id="ai",
                                      result=successful_result(followup_history_sha256=sha))
        self.transport.current_details["old"]["answer"]["text"] = "Попробуйте другой способ."
        self.assertFalse(self.worker.run_once()["write_attempted"])
        self.assertEqual(self.repo.get_feedback("new")["error"], "followup_history_changed")
        self.assertFalse(self.transport.write_calls)

        self.assertFalse(self.repo.recover_unanswered_inventory(actor_id="tick").get("followups_recovered"))
        self.inventory("new")
        self.assertEqual(self.repo.recover_unanswered_inventory(actor_id="tick")["followups_recovered"], 1)
        self.assertEqual(self.repo.budget_status()["daily_actual_usd"], 0.04)
        detail = self.repo.get_feedback("new")
        self.assertEqual(detail["ai_revisions"][0]["reason"], "followup_context_recovery")
        self.assertEqual(detail["publications"], [])
        self.assertEqual(self.repo.claim_processing_job(worker_id="ai")["processing_key"], job["processing_key"])
        history, latest = self.repo.followup_history("new")
        self.assertNotEqual(latest, sha)
        self.assertEqual(history["previous_public_reply"], "Попробуйте другой способ.")
        self.repo.settle_budget(job["processing_key"], actual_cost_usd=0.05)
        self.assertAlmostEqual(self.repo.budget_status()["daily_actual_usd"], 0.09)
        self.repo.complete_generation(job["processing_key"], worker_id="ai",
                                      result=successful_result(followup_history_sha256=latest))
        self.transport.current_details["old"]["answer"]["text"] = "Третий вариант."
        self.assertFalse(self.worker.run_once()["write_attempted"])
        self.inventory("new")
        self.assertFalse(self.repo.recover_unanswered_inventory(actor_id="tick").get("followups_recovered"))
        self.assertFalse(self.transport.write_calls)

    def test_pre_upgrade_unsubmitted_draft_recovers_after_parent_is_loaded(self):
        key, _ = self.approved("old-draft")
        self.repo.settle_budget(key, actual_cost_usd=0.03)
        self.observe(dict(feedback("old-draft"), parentFeedbackId="parent"))
        self.assertIsNone(self.worker.run_once())
        self.assertEqual(self.repo.get_feedback("old-draft")["error"], "followup_history_missing")
        self.inventory("old-draft")
        self.assertFalse(self.repo.recover_unanswered_inventory(actor_id="tick").get("followups_recovered"))
        self.observe(feedback("parent", answer="Попробуйте медленнее."))
        self.assertEqual(self.repo.recover_unanswered_inventory(actor_id="tick")["followups_recovered"], 1)
        self.assertEqual(self.repo.claim_processing_job(worker_id="ai")["parent_feedback_id"], "parent")
        self.assertFalse(self.transport.write_calls)

    def test_prior_missing_history_cannot_retry_a_review_only_fallback(self):
        self.repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        self.observe(dict(feedback("new"), parentFeedbackId="old"))
        key = self.repo.enqueue_processing("new", trigger_source="steady_sync", actor_id="sync")["processing_key"]
        self.repo.claim_processing_job(worker_id="ai")
        self.repo.record_processing_retry(key, error_code="followup_history_missing", worker_id="ai", retry_after_seconds=120)
        self.clock.advance(121)
        self.observe(feedback("old"))
        self.repo.claim_processing_job(worker_id="ai")
        _, sha = self.repo.followup_history("new")
        self.repo.settle_budget(key, actual_cost_usd=0.07)
        self.repo.complete_generation(key, worker_id="ai",
                                      result=successful_result(followup_history_sha256=sha, fallback_used=True))
        self.inventory("new")
        self.assertFalse(self.repo.recover_unanswered_inventory(actor_id="tick").get("followups_recovered"))
        self.assertIsNone(self.repo.claim_processing_job(worker_id="ai"))
        self.assertEqual(self.repo.budget_status()["daily_actual_usd"], 0.07)
        self.assertEqual(self.repo.get_feedback("new")["review_reasons"], ["fallback_used"])

    def test_offset_dates_and_single_direction_links_protect_both_drafts(self):
        self.repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        for direction in ("parent", "child"):
            with self.subTest(direction=direction):
                old, new = "old-" + direction, "new-" + direction
                self.observe(dict(feedback(old, text="Были пузыри"), createdDate="2026-07-20T10:00:00+03:00",
                                  childFeedbackId=new if direction == "parent" else ""))
                self.observe(dict(feedback(new, text="Всё отлично"), createdDate="2026-07-20T08:00:00Z",
                                  pros="", photoLinks=[], parentFeedbackId=old if direction == "child" else ""))
                with self.assertRaises(AutoanswersRuntimeError) as exc:
                    self.repo.enqueue_processing(old, trigger_source="steady_sync", actor_id="sync")
                self.assertEqual(exc.exception.code, "superseded_by_followup")
                self.repo.enqueue_processing(new, trigger_source="steady_sync", actor_id="sync")
                claim = self.repo.claim_processing_job(worker_id="ai")
                self.assertEqual(claim["parent_feedback_id"], old)
                self.assertEqual(claim["processing_kind"], "frozen_ai")
                history, sha = self.repo.followup_history(new)
                self.assertIn("Были пузыри", history["previous_review_text"])
                self.repo.settle_budget(claim["processing_key"], actual_cost_usd=0.02)
                self.repo.complete_generation(claim["processing_key"], worker_id="ai",
                                              result=successful_result(followup_history_sha256=sha))
                self.assertTrue(self.worker.run_once()["write_attempted"])
                self.transport.readbacks = [feedback(new, answer=self.transport.write_calls[-1][1])]
                self.assertEqual(self.worker.run_once()["state"], "published")
                self.assertEqual(self.repo.get_feedback(old)["followup_status"], "answered_via_followup")
        self.assertEqual([key for key, _ in self.transport.write_calls], ["new-parent", "new-child"])

    def test_preflight_refreshes_indirect_ancestor_even_when_intermediate_link_is_one_way(self):
        self.repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        self.observe(dict(feedback("one", answer="Первый совет"), childFeedbackId="two"))
        self.observe(feedback("two", answer="Второй совет"))
        self.observe(dict(feedback("three", text="Я уже пробовала"), parentFeedbackId="two"))
        job = self.repo.enqueue_processing("three", trigger_source="steady_sync", actor_id="sync")
        self.repo.claim_processing_job(worker_id="ai")
        history, sha = self.repo.followup_history("three")
        self.assertEqual(json.loads(history["previous_review_text"])[0]["public_reply"], "Первый совет")
        self.assertEqual(history["previous_public_reply"], "Второй совет")
        self.repo.complete_generation(job["processing_key"], worker_id="ai",
                                      result=successful_result(followup_history_sha256=sha))
        self.transport.current_details["one"]["answer"]["text"] = "Изменённый совет"
        self.assertFalse(self.worker.run_once()["write_attempted"])
        self.assertEqual(self.repo.get_feedback("three")["error"], "followup_history_changed")
        self.assertFalse(self.transport.write_calls)

    def test_disagreeing_parents_stop_before_generation(self):
        self.repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        self.observe(dict(feedback("one"), childFeedbackId="child"))
        self.observe(feedback("two"))
        self.observe(dict(feedback("child", text="Всё отлично"), parentFeedbackId="two", pros="", photoLinks=[]))
        self.repo.enqueue_processing("child", trigger_source="steady_sync", actor_id="sync")
        self.assertIsNone(self.repo.claim_processing_job(worker_id="ai"))
        self.assertEqual(self.repo.get_feedback("child")["error"], "followup_link_invalid")
        self.assertFalse(self.transport.write_calls)

    def test_unverified_or_inconsistent_links_cannot_cover_parent(self):
        self.observe(dict(feedback("a"), childFeedbackId="b"))
        child = dict(feedback("b"), parentFeedbackId="a", state="wbRu")
        self.observe(child)
        self.assertEqual(self.inventory("a")["answered_via_followup"], 0)
        self.observe(dict(child, answer={"text": "На проверке", "state": "reviewRequired"}))
        self.assertEqual(self.inventory("a")["answered_via_followup"], 0)
        self.observe(dict(child, answer={"text": "Спасибо"}, productDetails={"nmId": 777}))
        self.assertEqual(self.repo.get_feedback("a")["followup_status"], "followup_link_invalid")
        self.observe(dict(child, answer={"text": "Спасибо"}, childFeedbackId="a"))
        self.assertEqual(self.inventory("a")["answered_via_followup"], 0)

    def test_fresh_preflight_external_answer_and_wbru_never_post(self) -> None:
        for state in ("answer", "wbRu"):
            with self.subTest(state=state):
                name = "preflight-" + state
                self.approved(name)
                current = feedback(name, answer="Ответ оператора" if state == "answer" else "")
                if state == "wbRu": current["state"] = "wbRu"
                self.transport.current_details[name] = current
                result = self.worker.run_once()
                self.assertFalse(result["write_attempted"])
                self.assertEqual(self.transport.write_calls, [])
                self.assertEqual(self.repo.local_unanswered_count(), 0)
    def test_preflight_content_change_and_429_allow_no_duplicate_write(self) -> None:
        self.approved("changed")
        self.transport.current_details["changed"] = feedback("changed", text="Изменённый отзыв")
        self.assertFalse(self.worker.run_once()["write_attempted"])
        self.assertEqual(self.transport.write_calls, [])
        self.approved("limited")
        self.transport.current_details["limited"] = WbAutoanswersHttpError(429, "limited", retry_after_seconds=90)
        first = self.worker.run_once()
        self.assertEqual(first["state"], "approved")
        self.assertFalse(first["write_attempted"])
        self.clock.advance(90)
        self.transport.current_details["limited"] = feedback("limited")
        self.worker.run_once()
        self.worker.run_once()
        self.assertEqual(len(self.transport.write_calls), 1)
    def test_provider_cooldown_does_not_block_ready_publication_or_readback(self) -> None:
        self.approved("ready")
        self.repo.record_provider_failure(error_code="OPENAI_HTTP_429")
        reply = self.repo.get_feedback("ready")["generated_reply"]
        self.transport.readbacks = [feedback("ready", answer=reply)]
        self.assertTrue(self.worker.run_once()["write_attempted"])
        self.assertEqual(self.worker.run_once()["state"], "published")
        self.assertEqual(len(self.transport.write_calls), 1)

    def test_unavailable_readback_isolated_and_next_answer_publishes_once(self) -> None:
        for status in (400, 403, 404, 410):
            with self.subTest(status=status):
                bad, good = f"bad-{status}", f"good-{status}"
                self.approved(bad)
                self.assertTrue(self.worker.run_once()["write_attempted"])
                self.approved(good)
                self.transport.readbacks = [WbAutoanswersHttpError(status, "unavailable")]
                result = self.worker.run_once()
                self.assertEqual(result["state"], "needs_review")
                stored = self.repo.get_feedback(bad)["publications"][0]
                self.assertEqual(stored["last_error_code"], f"wb_readback_http_{status}")
                self.assertEqual(stored["attempts"], 1)
                self.assertIsNotNone(stored["write_started_at"])
                with self.assertRaises(AutoanswersRuntimeError) as refused:
                    self.repo.approve_for_publication(
                        self.repo.get_feedback(bad)["publications"][0]["processing_key"],
                        actor_id="admin", confirmed=True,
                    )
                self.assertEqual(refused.exception.code, "publication_already_started")

                self.assertTrue(self.worker.run_once()["write_attempted"])
                reply = self.repo.get_feedback(good)["generated_reply"]
                self.transport.readbacks = [feedback(good, answer=reply)]
                self.assertEqual(self.worker.run_once()["state"], "published")
                self.clock.advance(600)
                self.assertIsNone(self.worker.run_once())
                self.assertEqual(sum(name == bad for name, _ in self.transport.write_calls), 1)
                self.assertEqual(sum(name == good for name, _ in self.transport.write_calls), 1)

    def test_temporary_readback_failure_leaves_time_for_next_publication(self) -> None:
        self.approved("temporary")
        self.worker.run_once()
        self.approved("next")
        self.transport.readbacks = [WbAutoanswersHttpError(503, "temporary")]
        self.assertEqual(self.worker.run_once()["state"], "retryable_error")
        self.clock.advance(70)
        self.assertTrue(self.worker.run_once()["write_attempted"])
        reply = self.repo.get_feedback("next")["generated_reply"]
        self.transport.readbacks = [feedback("next", answer=reply)]
        self.assertEqual(self.worker.run_once()["state"], "published")
        self.clock.advance(300)
        reply = self.repo.get_feedback("temporary")["generated_reply"]
        self.transport.readbacks = [feedback("temporary", answer=reply)]
        self.assertEqual(self.worker.run_once()["state"], "published")
        self.assertEqual(len(self.transport.write_calls), 2)

    def test_repeated_readback_failures_are_bounded_without_second_post(self) -> None:
        self.approved("outage")
        self.worker.run_once()
        for expected in ("retryable_error", "retryable_error", "needs_review"):
            self.transport.readbacks = [WbAutoanswersHttpError(503, "outage")]
            self.assertEqual(self.worker.run_once()["state"], expected)
            self.clock.advance(301)
        self.assertIsNone(self.worker.run_once())
        self.assertEqual(len(self.transport.write_calls), 1)

        self.clock.advance(86400)
        cases = self.repo.unanswered_inventory_status()["unconfirmed_publications"]
        self.assertEqual([(c["feedback_id"], c["last_error_code"]) for c in cases], [("outage", "wb_readback_http_503")])

    def test_bounded_readback_failures_release_active_sweep_rating_priority(self) -> None:
        self.repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        for name, rating in (("priority-one", 1), ("priority-two", 2)):
            row = feedback(name, text=f"Содержательный отзыв {rating}")
            row["productValuation"] = rating
            self.transport.current_details[name] = row
            self.repo.upsert_feedback(row, source_stream="unanswered", run_kind="steady")
            job = self.repo.enqueue_processing(name, trigger_source="steady_sync", actor_id="sync")
            self.repo.claim_processing_job(worker_id="ai")
            self.repo.complete_generation(job["processing_key"], result=successful_result(), worker_id="ai")
        preview = self.repo.preview_mode_transition("auto_all", actor_id="admin", run_max_usd="1.00")
        self.repo.apply_mode_transition("auto_all", actor_id="admin", preview_id=preview["preview_id"])
        self.repo.reconcile_policy_sweep_once(worker_id="reconcile", batch_size=25)

        self.assertTrue(self.worker.run_once()["write_attempted"])
        self.assertEqual(self.transport.write_calls[0][0], "priority-one")
        for expected in ("retryable_error", "retryable_error", "needs_review"):
            self.transport.readbacks = [WbAutoanswersHttpError(503, "outage")]
            self.assertEqual(self.worker.run_once()["state"], expected)
            if expected == "retryable_error":
                # The earlier rating owns the active bucket until retry exhaustion.
                self.assertIsNone(self.worker.run_once())
                self.clock.advance(301)
        self.repo.reconcile_policy_sweep_once(worker_id="reconcile", batch_size=25)
        self.assertTrue(self.worker.run_once()["write_attempted"])
        self.assertEqual(self.transport.write_calls[1][0], "priority-two")
        reply = self.repo.get_feedback("priority-two")["generated_reply"]
        self.transport.readbacks = [feedback("priority-two", answer=reply)]
        self.assertEqual(self.worker.run_once()["state"], "published")
        self.clock.advance(600)
        self.assertIsNone(self.worker.run_once())
        isolated = self.repo.get_feedback("priority-one")["publications"][0]
        self.assertEqual(isolated["state"], "needs_review")
        self.assertEqual(isolated["attempts"], 1)
        self.assertIsNotNone(isolated["write_started_at"])
        self.assertEqual([name for name, _ in self.transport.write_calls], ["priority-one", "priority-two"])

    def test_204_requires_matching_detail_readback(self) -> None:
        _processing, publication = self.approved()
        reply = self.repo.get_feedback("publish")["generated_reply"]
        self.transport.readbacks = [{"id": "publish", "answer": {"text": reply}}]
        first = self.worker.run_once()
        second = self.worker.run_once()
        self.assertEqual(first["state"], "publish_pending_readback")
        self.assertEqual(second["state"], "published")
        self.assertEqual(len(self.transport.write_calls), 1)
        self.assertEqual(self.repo.get_feedback("publish")["publications"][0]["state"], "published")
        self.assertEqual(self.repo.get_feedback("publish")["answer"]["text"], reply)
        self.assertEqual(self.repo.local_unanswered_count(), 0)

        audit_types = {
            item["event_type"]
            for item in self.repo.get_feedback("publish")["audit"]
        }
        self.assertIn("feedback_publication_readback_observed", audit_types)

    def test_204_missing_readback_goes_to_review_without_second_write(self) -> None:
        self.approved()
        self.transport.readbacks = [None]
        self.worker.run_once()
        result = self.worker.run_once()
        self.assertEqual(result["state"], "needs_review")
        self.assertIsNone(self.worker.run_once())
        self.assertEqual(len(self.transport.write_calls), 1)

    def test_different_or_external_readback_goes_to_review(self) -> None:
        self.approved()
        self.transport.readbacks = [{"answer": {"text": "Ответ другого оператора"}}]
        self.worker.run_once()
        result = self.worker.run_once()
        self.assertEqual(result["state"], "needs_review")
        self.assertEqual(len(self.transport.write_calls), 1)

    def test_ambiguous_timeout_only_reads_back_and_never_repeats_write(self) -> None:
        self.approved()
        reply = self.repo.get_feedback("publish")["generated_reply"]
        self.transport.status = WbAutoanswersTransportError("timeout")
        self.transport.readbacks = [{"answer": {"text": reply}}]
        self.worker.run_once()
        self.worker.run_once()
        self.assertEqual(len(self.transport.write_calls), 1)
        self.assertEqual(self.repo.get_feedback("publish")["processing_status"], "published")

    def test_missing_readback_reconciles_original_post_without_holding_new_work(self) -> None:
        self.approved("lost")
        reply = self.repo.get_feedback("lost")["generated_reply"]
        self.transport.status = WbAutoanswersTransportError("timeout")
        self.worker.run_once()
        self.assertEqual(self.worker.run_once()["state"], "needs_review")
        self.assertIsNone(self.repo.claim_missing_readback(worker_id="recheck"))
        self.clock.advance(301)
        missing = self.repo.claim_missing_readback(worker_id=self.worker.worker_id)
        self.assertIsNone(self.repo.claim_missing_readback(worker_id="another"))
        self.approved("new")
        self.transport.status = 204
        self.assertTrue(self.worker.run_once()["write_attempted"])
        self.transport.readbacks = [feedback("lost", answer=reply)]
        self.assertEqual(self.worker.readback(missing)["state"], "published")
        self.assertEqual([fid for fid, _ in self.transport.write_calls], ["lost", "new"])

    def test_day_old_ambiguous_send_escalates_once_and_only_matching_readback_closes_it(self) -> None:
        self.approved("lost")
        reply = self.repo.get_feedback("lost")["generated_reply"]
        self.transport.status = WbAutoanswersTransportError("timeout")
        self.worker.run_once()
        self.worker.run_once()
        self.clock.advance(86399)
        self.assertFalse(self.repo.unanswered_inventory_status()["unconfirmed_publications"])
        self.clock.advance(1)
        for _ in range(2):
            # Even without a usable inventory, the original incident is actionable.
            live = self.repo.unanswered_inventory_status()
            self.assertFalse(live["fresh"])
            self.assertEqual([case["feedback_id"] for case in live["unconfirmed_publications"]], ["lost"])
            self.assertIsNone(self.worker.run_once())
            self.worker.readback(self.repo.claim_missing_readback(worker_id="publication-test"))
            self.clock.advance(6 * 3600)
        detail = self.repo.get_feedback("lost")
        self.assertEqual(detail["unconfirmed_publication"]["attempts"], 1)
        self.assertEqual(sum(a["event_type"] == "publication_escalated" for a in detail["audit"]), 1)
        self.transport.readbacks = [feedback("lost", answer=reply)]
        self.worker.readback(self.repo.claim_missing_readback(worker_id="publication-test"))
        self.assertFalse(self.repo.unanswered_inventory_status()["unconfirmed_publications"])
        self.assertEqual(self.repo.get_feedback("lost")["processing_status"], "published")
        self.assertEqual(len(self.transport.write_calls), 1)

    def test_buyer_edit_keeps_ambiguous_attempt_and_prevents_a_second_post(self) -> None:
        self.approved("edited")
        self.transport.status = WbAutoanswersTransportError("timeout")
        self.worker.run_once()
        self.worker.run_once()
        self.clock.advance(86400)
        self.repo.upsert_feedback(feedback("edited", text="Дополнение"), source_stream="unanswered", run_kind="steady")
        self.repo.enqueue_processing("edited", trigger_source="steady_sync", actor_id="sync")
        self.assertIsNone(self.repo.claim_processing_job(worker_id="ai"))
        self.assertIsNone(self.worker.run_once())
        detail = self.repo.get_feedback("edited")
        self.assertEqual(detail["content_version"], 2)
        self.assertEqual(detail["unconfirmed_publication"]["content_version"], 1)
        self.assertEqual(detail["ai_jobs"][0]["last_error_code"], "publication_already_started")
        self.assertEqual(detail["ai_jobs"][0]["attempts"], 0)
        self.assertEqual(len(self.transport.write_calls), 1)

    def test_live_and_reclaimed_leases_exclude_late_readbacks(self) -> None:
        self.approved("race")
        self.worker.run_once()
        first = self.repo.claim_publication_job(worker_id="same-worker", lease_seconds=10)
        self.assertIsNone(self.repo.claim_publication_job(worker_id="other"))
        self.clock.advance(11)
        second = self.repo.claim_publication_job(worker_id="same-worker")
        key = first["publication_key"]
        ignored = self.repo.record_publication_readback_retry(
            key, worker_id="same-worker", lease_until=first["lease_until"],
            error_code="wb_readback_http_503", retry_after_seconds=300,
        )
        self.assertTrue(ignored["stale_readback"])
        self.repo.record_publication_readback(
            key, worker_id="same-worker", lease_until=second["lease_until"], answer_text=second["exact_reply"],
        )
        ignored = self.repo.record_publication_readback(
            key, worker_id="same-worker", lease_until=first["lease_until"], answer_text=None,
        )
        self.assertTrue(ignored["stale_readback"])
        self.assertEqual(self.repo.get_feedback("race")["processing_status"], "published")
        self.assertEqual(len(self.transport.write_calls), 1)

    def test_readback_cannot_confirm_an_answer_on_another_review(self) -> None:
        self.approved()
        reply = self.repo.get_feedback("publish")["generated_reply"]
        self.worker.run_once()
        self.transport.readbacks = [feedback("other", answer=reply)]
        self.assertEqual(self.worker.run_once()["state"], "needs_review")
        self.assertEqual(self.repo.get_feedback("publish")["ai_jobs"][0]["last_error_code"], "wb_readback_identity_mismatch")

    def test_readback_429_reconciles_get_only_while_master_off(self) -> None:
        self.approved()
        reply = self.repo.get_feedback("publish")["generated_reply"]
        self.transport.readbacks = [WbAutoanswersHttpError(429, "limited", retry_after_seconds=1), {"answer": {"text": reply}}]
        self.worker.run_once()
        self.repo.update_settings(master_enabled=False, actor_id="admin")
        first_readback = self.worker.run_once()
        self.assertEqual(first_readback["state"], "retryable_error")
        self.clock.advance(301)
        second_readback = self.worker.run_once()
        self.assertEqual(second_readback["state"], "published")
        self.assertEqual(len(self.transport.readbacks), 0)
        self.assertEqual(len(self.transport.write_calls), 1)

    def test_legacy_rating_publication_waits_for_content_through_confirmed_readback(self) -> None:
        self.repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        self.repo.upsert_feedback(
            self.empty_feedback("rating-ready", created_at="2026-07-21T11:00:00Z"),
            source_stream="unanswered",
            run_kind="steady",
        )
        rating_job = self.repo.enqueue_processing(
            "rating-ready", trigger_source="steady_sync", actor_id="sync"
        )
        self.repo.claim_processing_job(worker_id="ai")
        self.repo.complete_rating_only_template(rating_job["processing_key"], worker_id="ai")
        legacy_publication = self.repo.get_feedback("rating-ready")["publications"][0]
        self.assertEqual(legacy_publication["state"], "approved")

        content = feedback("content-first", text="Содержательный отзыв")
        content["createdDate"] = "2026-07-18T10:00:00Z"
        self.repo.upsert_feedback(content, source_stream="archive", run_kind="backfill")
        preview = self.repo.preview_mode_transition(
            "auto_all", actor_id="admin", run_max_usd="1.00"
        )
        self.repo.apply_mode_transition(
            "auto_all", actor_id="admin", preview_id=preview["preview_id"]
        )
        self.repo.reconcile_policy_sweep_once(worker_id="reconcile", batch_size=25)

        # The already-approved empty review is intentionally not claimable in
        # the new run while content still has an automatic next step.
        self.assertIsNone(self.repo.claim_publication_job(worker_id="publication"))
        content_job = self.repo.claim_processing_job(worker_id="ai")
        self.assertEqual(content_job["feedback_id"], "content-first")
        self.repo.settle_budget(content_job["processing_key"], actual_cost_usd="0.01")
        self.repo.complete_generation(
            content_job["processing_key"], result=successful_result(), worker_id="ai"
        )
        content_publication = self.repo.claim_publication_job(worker_id="publication")
        self.assertEqual(content_publication["feedback_id"], "content-first")
        started = self.repo.begin_publication_write(
            content_publication["publication_key"], worker_id="publication"
        )
        self.repo.record_publication_transport(
            content_publication["publication_key"],
            attempt_id=started["attempt_id"],
            outcome="http_response",
            http_status=204,
            worker_id="publication",
        )
        readback = self.repo.claim_publication_job(worker_id="publication")
        self.assertEqual(readback["action"], "readback")
        self.assertEqual(readback["feedback_id"], "content-first")
        self.repo.record_publication_readback(
            readback["publication_key"],
            answer_text=readback["exact_reply"],
            worker_id="publication",
        )

        self.repo.reconcile_policy_sweep_once(worker_id="reconcile", batch_size=25)
        rating_publication = self.repo.claim_publication_job(worker_id="publication")
        self.assertEqual(rating_publication["feedback_id"], "rating-ready")
        self.assertEqual(rating_publication["publication_key"], legacy_publication["publication_key"])

    def test_publication_claim_uses_content_rating_buckets_before_rating_only(self) -> None:
        self.repo.update_settings(
            master_enabled=True,
            mode="manual",
            max_materialized_processing_jobs=20,
            actor_id="admin",
        )
        content_specs = (
            ("content-5", 5, "2026-07-25T10:00:00Z"),
            ("content-2", 2, "2026-07-24T10:00:00Z"),
            ("content-1", 1, "2026-07-20T10:00:00Z"),
            ("content-4", 4, "2026-07-23T10:00:00Z"),
            ("content-3", 3, "2026-07-22T10:00:00Z"),
        )
        for feedback_id, rating, created_at in content_specs:
            row = feedback(feedback_id, text=f"Содержательный отзыв {rating}")
            row["productValuation"] = rating
            row["createdDate"] = created_at
            self.repo.upsert_feedback(
                row,
                source_stream="archive",
                run_kind="backfill",
            )
        self.repo.upsert_feedback(
            self.empty_feedback("rating-only", created_at="2026-07-26T10:00:00Z"),
            source_stream="archive",
            run_kind="backfill",
        )
        preview = self.repo.preview_mode_transition(
            "auto_all",
            actor_id="admin",
            run_max_usd="10.00",
        )
        self.repo.apply_mode_transition(
            "auto_all",
            actor_id="admin",
            preview_id=preview["preview_id"],
        )
        self.repo.reconcile_policy_sweep_once(worker_id="reconcile", batch_size=25)

        expected_content = [f"content-{rating}" for rating in range(1, 6)]
        publication_order: list[str] = []
        for feedback_id in expected_content:
            self.repo.reconcile_policy_sweep_once(
                worker_id="reconcile",
                batch_size=25,
            )
            claimed = self.repo.claim_processing_job(worker_id="ai")
            self.assertEqual(claimed["feedback_id"], feedback_id)
            self.repo.settle_budget(
                claimed["processing_key"],
                actual_cost_usd="0.01",
            )
            self.repo.complete_generation(
                claimed["processing_key"],
                result=successful_result(),
                worker_id="ai",
            )
            publication = self.repo.claim_publication_job(worker_id="publication")
            self.assertEqual(publication["action"], "write")
            publication_order.append(str(publication["feedback_id"]))
            started = self.repo.begin_publication_write(
                publication["publication_key"],
                worker_id="publication",
            )
            self.repo.record_publication_transport(
                publication["publication_key"],
                attempt_id=started["attempt_id"],
                outcome="http_response",
                http_status=204,
                worker_id="publication",
            )
            readback = self.repo.claim_publication_job(worker_id="publication")
            self.assertEqual(readback["action"], "readback")
            self.assertEqual(readback["feedback_id"], feedback_id)
            self.repo.record_publication_readback(
                readback["publication_key"],
                answer_text=readback["exact_reply"],
                worker_id="publication",
            )
        self.assertEqual(publication_order, expected_content)

        self.repo.reconcile_policy_sweep_once(worker_id="reconcile", batch_size=25)
        rating_job = self.repo.claim_processing_job(worker_id="ai")
        self.assertEqual(rating_job["feedback_id"], "rating-only")
        self.repo.complete_rating_only_template(
            rating_job["processing_key"],
            worker_id="ai",
        )
        rating_publication = self.repo.claim_publication_job(worker_id="publication")
        self.assertEqual(rating_publication["feedback_id"], "rating-only")

    def test_off_and_emergency_force_off_block_new_write(self) -> None:
        self.approved()
        self.repo.update_settings(master_enabled=False, actor_id="admin")
        self.assertIsNone(self.worker.run_once())
        self.assertEqual(self.transport.write_calls, [])
        self.repo.update_settings(master_enabled=True, actor_id="admin")
        self.env["WB_AUTOANSWERS_FORCE_OFF"] = "true"
        self.assertIsNone(self.worker.run_once())
        self.assertEqual(self.transport.write_calls, [])

    def test_manual_publication_requires_confirmation_and_is_idempotent(self) -> None:
        reviewed = self.manual_reviewed()
        with self.assertRaisesRegex(AutoanswersRuntimeError, "confirmation"):
            self.repo.approve_for_publication(reviewed["processing_key"], actor_id="reviewer")
        publication = self.repo.approve_for_publication(
            reviewed["processing_key"],
            actor_id="reviewer",
            confirmed=True,
            expected_reply_sha256=reviewed["manual_reply_sha256"],
        )
        self.assertEqual(publication["request_source"], "manual")
        with self.assertRaises((AutoanswersRuntimeError, ValueError)):
            self.repo.approve_for_publication(
                reviewed["processing_key"],
                actor_id="reviewer",
                confirmed=True,
                expected_reply_sha256=reviewed["manual_reply_sha256"],
            )
        self.assertEqual(len(self.repo.get_feedback("manual")["publications"]), 1)

    def test_manual_edit_must_be_guarded_again_and_exact_hash_is_bound(self) -> None:
        reviewed = self.manual_reviewed("edited")
        edited = "Здравствуйте. Благодарим за обратную связь."
        with self.assertRaisesRegex(AutoanswersRuntimeError, "hash"):
            self.repo.approve_for_publication(
                reviewed["processing_key"],
                actor_id="reviewer",
                confirmed=True,
                expected_reply_sha256=final_reply_hash(edited),
            )
        guarded = self.repo.save_manual_reply_review(
            reviewed["processing_key"],
            reply=edited,
            guard_passed=True,
            guard_errors=[],
            actor_id="reviewer",
        )
        publication = self.repo.approve_for_publication(
            reviewed["processing_key"],
            actor_id="reviewer",
            confirmed=True,
            expected_reply_sha256=guarded["manual_reply_sha256"],
        )
        self.assertEqual(publication["normalized_reply_sha256"], final_reply_hash(edited))

    def test_manual_existing_answer_mode_change_permission_and_off_block_write(self) -> None:
        reviewed = self.manual_reviewed("gated")
        publication = self.repo.approve_for_publication(
            reviewed["processing_key"],
            actor_id="reviewer",
            confirmed=True,
            expected_reply_sha256=reviewed["manual_reply_sha256"],
        )
        self.repo.update_settings(master_enabled=False, actor_id="admin")
        self.assertIsNone(self.worker.run_once())
        self.assertEqual(self.transport.write_calls, [])
        self.repo.update_settings(master_enabled=True, mode="manual", actor_id="admin")
        self.env["WB_CORE_WEB_AUTH_USERNAME"] = "another-user"
        self.assertIsNone(self.worker.run_once())
        detail = self.repo.get_feedback("gated")
        self.assertEqual(detail["publications"][0]["state"], "needs_review")
        self.assertEqual(publication["publication_key"], detail["publications"][0]["publication_key"])

    def test_manual_existing_wb_answer_blocks_approval(self) -> None:
        reviewed = self.manual_reviewed("answered")
        self.repo.upsert_feedback(
            feedback("answered", answer="Внешний ответ"), source_stream="detail", run_kind="reconciliation"
        )
        with self.assertRaisesRegex(AutoanswersRuntimeError, "already has an answer"):
            self.repo.approve_for_publication(
                reviewed["processing_key"],
                actor_id="reviewer",
                confirmed=True,
                expected_reply_sha256=reviewed["manual_reply_sha256"],
            )

    def test_official_processed_without_answer_blocks_publication_write(self) -> None:
        self.approved("processed-without-answer")
        self.repo.upsert_feedback(
            {**feedback("processed-without-answer"), "state": "wbRu"},
            source_stream="answered",
            run_kind="reconciliation",
        )

        self.assertIsNone(self.worker.run_once())
        self.assertEqual(self.transport.write_calls, [])
        self.assertEqual(self.repo.operational_status()["claimable_publication_writes"], 0)

    def test_manual_publication_is_quarantined_if_mode_changes_before_write(self) -> None:
        reviewed = self.manual_reviewed("mode-changed")
        self.repo.approve_for_publication(
            reviewed["processing_key"],
            actor_id="reviewer",
            confirmed=True,
            expected_reply_sha256=reviewed["manual_reply_sha256"],
        )
        self.repo.update_settings(mode="draft_only", actor_id="admin")
        self.assertIsNone(self.worker.run_once())
        self.assertEqual(self.transport.write_calls, [])
        self.assertEqual(
            self.repo.get_feedback("mode-changed")["publications"][0]["state"],
            "needs_review",
        )

    def test_legacy_chat_approval_and_manual_edit_cannot_bypass_receipt_evidence(self) -> None:
        reviewed = self.manual_reviewed("manual-no-receipt")
        changed = self.repo.save_manual_reply_review(
            reviewed["processing_key"], reply="Здравствуйте. Напишите нам в чат.",
            guard_passed=True, guard_errors=[], actor_id="reviewer",
        )
        with self.assertRaisesRegex(AutoanswersRuntimeError, "current policy"):
            self.repo.approve_for_publication(changed["processing_key"], actor_id="reviewer", confirmed=True,
                                             expected_reply_sha256=changed["manual_reply_sha256"])
        self.assertEqual(self.repo.get_feedback("manual-no-receipt")["publications"], [])
        with self.assertRaisesRegex(AutoanswersRuntimeError, "current policy"):
            self.repo._validate_reviewed_reply(
                {"final_route":"seller_chat", "case_code":"А1234"},
                {"content_json": '{"text":"Треснуло на второй день"}'},
                "Здравствуйте. Напишите в чат продавца по коду А1234.",
            )

    def test_original_ai_revision_is_required_before_review_approval(self):
        job = self.manual_reviewed("old-revision")
        original = json.loads(job["result_json"])
        original["server_owner_policy"]["final_validation"].pop("decision_revision")
        with self.repo.transaction() as conn:
            conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET result_json=? WHERE processing_key=?",
                         (json.dumps(original), job["processing_key"]))
        with self.assertRaisesRegex(AutoanswersRuntimeError, "current policy"):
            self.repo.approve_for_publication(job["processing_key"], actor_id="reviewer", confirmed=True,
                                             expected_reply_sha256=job["manual_reply_sha256"])
        self.assertEqual(self.repo.get_feedback("old-revision")["publications"], [])

    def test_manual_seller_chat_requires_review_and_exact_single_case_code(self) -> None:
        reviewed = self.manual_reviewed("manual-chat", route="seller_chat")
        publication = self.repo.approve_for_publication(
            reviewed["processing_key"],
            actor_id="reviewer",
            confirmed=True,
            expected_reply_sha256=reviewed["manual_reply_sha256"],
        )
        self.assertEqual(publication["state"], "approved")
        self.transport.readbacks = [{"answer": {"text": reviewed["manual_reply"]}}]
        self.worker.run_once()
        result = self.worker.run_once()
        self.assertEqual(result["state"], "published")
        self.assertEqual(len(self.transport.write_calls), 1)

    def test_duplicate_approval_and_worker_ticks_do_not_duplicate_publication(self) -> None:
        processing, publication = self.approved()
        detail = self.repo.get_feedback("publish")
        self.assertEqual(len(detail["publications"]), 1)
        self.transport.readbacks = [{"answer": {"text": detail["generated_reply"]}}]
        self.worker.run_once()
        self.worker.run_once()
        self.assertIsNone(self.worker.run_once())
        self.assertEqual(len(self.transport.write_calls), 1)

    def test_stale_version_or_external_answer_is_quarantined_before_write(self) -> None:
        self.approved()
        self.repo.upsert_feedback(
            feedback("publish", text="Изменённый отзыв"), source_stream="detail", run_kind="reconciliation"
        )
        self.assertIsNone(self.worker.run_once())
        self.assertEqual(self.transport.write_calls, [])
        self.assertEqual(self.repo.get_feedback("publish")["ai_jobs"][0]["state"], "needs_review")

    def test_safe_recovery_label_never_bypasses_chat_text_or_case_code(self) -> None:
        for case_code, reply in (("", "Здравствуйте. Напишите в чат с продавцом."), ("А1234", "Спасибо за отзыв!")):
            with self.subTest(case_code=case_code):
                processing, publication = self.approved("forged-" + str(len(reply)))
                with self.repo.transaction() as conn:
                    row = conn.execute("SELECT result_json FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?", (processing,)).fetchone()
                    result = json.loads(row["result_json"])
                    result.update(final_reply=reply, case_code=case_code, server_policy_recovery={"contract": "wb_autoanswers_safe_public_policy_v1"})
                    conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET final_reply=?,final_reply_sha256=?,case_code=?,result_json=? WHERE processing_key=?", (reply, final_reply_hash(reply), case_code, json.dumps(result), processing))
                    conn.execute("UPDATE sheet_vitrina_v1_wb_publication_jobs SET exact_reply=?,normalized_reply_sha256=? WHERE publication_key=?", (reply, final_reply_hash(reply), publication))
                self.assertIsNone(self.worker.run_once())
                self.assertEqual(self.transport.write_calls, [])
                self.assertEqual(self.repo.get_feedback("forged-" + str(len(reply)))["publications"][0]["last_error_code"], "chat_invitation_invalid")

    def test_seller_chat_invitation_is_preserved_for_publication_without_operator(self) -> None:
        self.repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        outcome = self.repo.upsert_feedback(feedback("chat", text="Пришло разбитое стекло"), source_stream="unanswered", run_kind="steady")
        job = self.repo.enqueue_processing("chat", trigger_source="steady_sync", actor_id="sync")
        self.repo.claim_processing_job(worker_id="ai")
        result = successful_result("seller_chat")
        result["final_reply"] = "Здравствуйте. Напишите, пожалуйста, в чат продавца по коду А1234."
        result["case_code"] = "А1234"
        stored = self.repo.complete_generation(job["processing_key"], result=result, worker_id="ai")
        self.assertEqual(stored["state"], "approved")
        self.assertEqual(stored["final_route"], "public_only")
        self.assertEqual(stored["case_code"], "А1234")
        self.assertEqual(stored["final_reply"], result["final_reply"])
        publications = self.repo.get_feedback("chat")["publications"]
        self.assertEqual(len(publications), 1)
        self.assertEqual(publications[0]["state"], "approved")
        claimed = self.repo.claim_publication_job(worker_id="publisher")
        begun = self.repo.begin_publication_write(claimed["publication_key"], worker_id="publisher")
        self.assertEqual(begun["exact_reply"], result["final_reply"])

    def test_tampered_chat_metadata_blocks_prewrite(self) -> None:
        self.repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        self.repo.upsert_feedback(feedback("chat-tamper", text="Пришло разбитое стекло"), source_stream="unanswered", run_kind="steady")
        job = self.repo.enqueue_processing("chat-tamper", trigger_source="automatic", actor_id="sync")
        self.repo.claim_processing_job(worker_id="ai")
        self.repo.complete_generation(job["processing_key"], result=successful_result(
            "seller_chat", final_reply="Здравствуйте. Напишите в чат продавца по коду А1234.", case_code="А1234"
        ), worker_id="ai")
        claimed = self.repo.claim_publication_job(worker_id="publisher")
        with self.repo.transaction() as conn:
            conn.execute(
                "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET case_code='А9999' WHERE processing_key=?",
                (job["processing_key"],),
            )
        with self.assertRaisesRegex(AutoanswersRuntimeError, "chat invitation evidence"):
            self.repo.begin_publication_write(claimed["publication_key"], worker_id="publisher")

    def test_reconcile_does_not_readopt_tampered_public_chat_invitation(self) -> None:
        self.repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        self.repo.upsert_feedback(feedback("chat-reconcile", text="Пришло разбитое стекло"), source_stream="unanswered", run_kind="steady")
        job = self.repo.enqueue_processing("chat-reconcile", trigger_source="automatic", actor_id="sync")
        self.repo.claim_processing_job(worker_id="ai")
        self.repo.complete_generation(job["processing_key"], result=successful_result(
            "seller_chat", final_reply="Здравствуйте. Напишите в чат с продавцом по коду А1234.", case_code="А1234"
        ), worker_id="ai")
        with self.repo.transaction() as conn:
            row = conn.execute(
                "SELECT result_json FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (job["processing_key"],),
            ).fetchone()
            result = json.loads(row["result_json"])
            result["server_policy_transform"]["source_route"] = "public_only"
            conn.execute(
                "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET result_json=? WHERE processing_key=?",
                (json.dumps(result, ensure_ascii=False), job["processing_key"]),
            )
        preview = self.repo.preview_mode_transition("auto_safe", actor_id="admin", run_max_usd="1.00")
        self.repo.apply_mode_transition("auto_safe", actor_id="admin", preview_id=preview["preview_id"])
        self.repo.reconcile_policy_sweep_once(worker_id="reconcile")
        detail = self.repo.get_feedback("chat-reconcile")
        self.assertEqual(detail["ai_jobs"][0]["state"], "needs_review")
        self.assertNotEqual(detail["publications"][0]["state"], "approved")


if __name__ == "__main__":
    unittest.main(verbosity=2)
