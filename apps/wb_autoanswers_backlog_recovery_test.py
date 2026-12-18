#!/usr/bin/env python3
"""Safety and idempotency checks for the exact T0 recovery runner."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from apps.wb_autoanswers_backlog_recovery import (
    _fingerprint,
    _archive_original_job,
    _set_generated_and_enqueue,
    _classify_action,
    _open,
    RecoveryPacedReadPort,
    apply_plan,
    build_plan,
    capture_t0_manifest,
    fetch_remote_evidence,
    reconcile_readback,
)
from apps.wb_autoanswers_runtime_test import MutableClock, feedback, successful_result
from apps.wb_autoanswers_publication_test import FakeWbTransport
from packages.application.wb_autoanswers_publication import AutoanswersPublicationWorker
from packages.adapters.wb_autoanswers import FeedbackPage, WbAutoanswersHttpError
from packages.application.wb_autoanswers_runtime import (
    DEFAULT_POLICY_VERSION,
    OWNER_REVIEW_ERRORS,
    OWNER_REVIEW_DRAFT,
    AutoanswersRuntimeError,
    iso_utc,
    PREVIOUS_POLICY_VERSION,
    AutoanswersRepository,
    SCHEMA_VERSION,
    canonical_json,
    content_projection,
    sha256_text,
    safe_public_template,
    final_reply_hash,
)


class FakeSource:
    def __init__(
        self,
        details: dict[str, dict],
        *,
        unanswered: list[str] | None = None,
        count_override: int | None = None,
    ) -> None:
        self.details = details
        self.unanswered = list(unanswered if unanswered is not None else details)
        self.count_override = count_override

    def fetch_feedbacks_page(self, **kwargs: object) -> FeedbackPage:
        skip = int(kwargs["skip"])
        take = int(kwargs["take"])
        rows = [self.details[key] for key in self.unanswered[skip : skip + take]]
        return FeedbackPage(rows=rows, take=take, skip=skip, has_more=skip + take < len(self.unanswered))

    def fetch_archive_page(self, *, take: int, skip: int) -> FeedbackPage:
        return FeedbackPage(rows=[], take=take, skip=skip, has_more=False)

    def fetch_detail(self, feedback_id: str) -> dict | None:
        return dict(self.details[feedback_id])

    def count_unanswered(self) -> int:
        return len(self.unanswered) if self.count_override is None else self.count_override


class BacklogRecoveryTest(unittest.TestCase):
    def prepare_safe_public_cohort(self, runtime_dir: Path, *, historical_template: bool = True) -> tuple:
        clock = MutableClock()
        repo = AutoanswersRepository(runtime_dir=runtime_dir, now_factory=clock, env={})
        repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        # Recreate the historical pre-promotion cohort with its actual policy
        # identity; today's complete invitation is intentionally auto-promoted.
        with repo.transaction() as conn:
            conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswers_settings SET policy_version=? WHERE singleton=1", (PREVIOUS_POLICY_VERSION,))
        detail = feedback("safe-public", text="Очень понравился товар")
        detail["productValuation"] = 5
        repo.upsert_feedback(detail, source_stream="unanswered", run_kind="steady")
        job = repo.enqueue_processing("safe-public", trigger_source="steady_sync", actor_id="sync")
        repo.claim_processing_job(worker_id="ai")
        repo.settle_budget(job["processing_key"], actual_cost_usd="0")
        repo.complete_generation(job["processing_key"], result=successful_result(
            "seller_chat", final_reply="Здравствуйте. Напишите в чат продавца по коду А1234.", case_code="А1234",
        ), worker_id="ai")
        if historical_template:
            # Seed an actual *past* v4 template recovery. Current recovery must
            # not recreate this rating-only semantic replacement or approve it.
            selected = safe_public_template("safe-public", 5)
            reply = selected["reply"]
            with repo.transaction() as conn:
                previous = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?", (job["processing_key"],)).fetchone()
                _archive_original_job(conn, previous, reason="seller_chat_safe_public_policy_v4", at=clock())
                legacy_result = successful_result("public_only", final_reply=reply,
                    pipeline_result={"route": "public_only", "publication_action": "draft", "recovery_source": "seller_chat_safe_public_transform"},
                    server_policy_recovery={"contract": "wb_autoanswers_safe_public_policy_v1", "source_route": "seller_chat",
                        "source_reply_sha256": previous["final_reply_sha256"], "template_id": selected["template_id"],
                        "template_policy_version": selected["template_policy_version"], "publication_route": "public_only",
                        "publication_reply_sha256": final_reply_hash(reply), "operator_handoff": False, "model_calls": 0})
                conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state='approved',final_route='public_only',case_code=NULL,final_reply=?,final_reply_sha256=?,result_json=?,review_reasons_json='[]' WHERE processing_key=?",
                             (reply, final_reply_hash(reply), canonical_json(legacy_result), job["processing_key"]))
                adopted = dict(conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?", (job["processing_key"],)).fetchone())
                repo._create_publication_job(conn, job=adopted, reply=reply, reply_sha=final_reply_hash(reply),
                    request_source="automatic", requested_by=None, mode_at_enqueue="auto_all", manual_edit_revision=None, at=clock())
        backup = runtime_dir / "backups" / f"wb_autoanswers_schema_v{SCHEMA_VERSION}" / "verified.sqlite3"
        backup.parent.mkdir(parents=True)
        with sqlite3.connect(repo.db_path) as source, sqlite3.connect(backup) as target:
            source.backup(target)
        source = FakeSource({"safe-public": detail})
        manifest = capture_t0_manifest(source)
        remote, details = fetch_remote_evidence(source, manifest)
        with _open(runtime_dir, read_only=True) as conn:
            plan = build_plan(conn, runtime_dir=runtime_dir, manifest=manifest, remote=remote)
        self.assertEqual(plan["target_actions"][0]["action"], "rebind_publication" if historical_template else "safe_public_transform")
        with patch("apps.wb_autoanswers_backlog_recovery._now", clock):
            applied = apply_plan(runtime_dir, manifest=manifest, remote=remote, details=details,
                                 expected_fingerprint=plan["plan_fingerprint"], actor="test", approval_reference="approved-exact-cohort")
        self.assertEqual(applied["wb_posts_by_runner"], 0)
        return repo, clock, detail, manifest, source

    def test_legacy_seller_without_context_keeps_original_for_manual_review(self):
        with TemporaryDirectory() as directory:
            repo, _clock, _detail, _manifest, _source = self.prepare_safe_public_cohort(Path(directory), historical_template=False)
            detail = repo.get_feedback("safe-public")
            job = detail["ai_jobs"][0]
            self.assertEqual(job["state"], "needs_review")
            self.assertEqual(job["final_route"], "seller_chat")
            self.assertEqual(job["final_reply"], "Здравствуйте. Напишите в чат продавца по коду А1234.")
            self.assertEqual(job["case_code"], "А1234")
            self.assertTrue(job["hard_gates_passed"])  # retain historical evidence; state gates publication
            self.assertEqual(json.loads(job["review_reasons_json"]), ["recovered_decision_requires_review"])
            self.assertEqual(detail["publications"], [])
            self.assertNotIn("server_owner_policy", json.loads(job["result_json"]))
            self.assertIsNone(repo.claim_publication_job(worker_id="publisher"))
            with _open(Path(directory), read_only=True) as conn:
                original = dict(conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswer_job_revisions").fetchone())
                self.assertEqual(original["final_reply"], job["final_reply"])
                self.assertEqual(original["actual_cost_usd"], job["actual_cost_usd"])

    def test_only_current_verified_clean_pair_can_be_automatically_recovered(self):
        for changed in (None, "whitespace", "old_version", "old_revision", "hash", "guard", "media", "regeneration", "fallback", "owner_error"):
            with self.subTest(changed=changed), TemporaryDirectory() as directory:
                repo = AutoanswersRepository(runtime_dir=Path(directory), env={})
                repo.update_settings(master_enabled=True, mode="draft_only", actor_id="admin")
                raw = feedback("verified-recovery", text="Спасибо, всё понравилось")
                repo.upsert_feedback(raw, source_stream="unanswered", run_kind="steady")
                job = repo.enqueue_processing("verified-recovery", trigger_source="steady_sync", actor_id="sync")
                repo.claim_processing_job(worker_id="ai")
                repo.settle_budget(job["processing_key"], actual_cost_usd="0.01")
                reply = "Здравствуйте.\nСпасибо  за отзыв." if changed == "whitespace" else "Здравствуйте. Спасибо за отзыв."
                repo.complete_generation(job["processing_key"], result=successful_result(final_reply=reply), worker_id="ai")
                with repo.transaction() as conn:
                    before = dict(conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?", (job["processing_key"],)).fetchone())
                    result = json.loads(before["result_json"])
                    if changed == "old_version": before["policy_version"] = "owner-policy-2026-08-08-v5"
                    if changed == "old_revision": result["server_owner_policy"]["final_validation"].pop("decision_revision")
                    if changed == "hash": result["server_owner_policy"]["reply_sha256"] = "0" * 64
                    if changed == "guard": result["server_owner_policy"]["final_validation"]["errors"] = ["G004"]
                    if changed == "media": before["media_uncertain"] = 1
                    if changed == "regeneration": before["regeneration_required"] = 1
                    if changed == "fallback": before["fallback_used"] = 1
                    if changed == "owner_error": before["last_error_code"] = "OWNER_PIPELINE_INVALID"
                    before["result_json"] = canonical_json(result)
                    conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET policy_version=?,result_json=?,media_uncertain=?,regeneration_required=?,fallback_used=?,last_error_code=? WHERE processing_key=?",
                        (before["policy_version"],before["result_json"],before["media_uncertain"],before["regeneration_required"],before["fallback_used"],before["last_error_code"],before["processing_key"]))
                    feedback_row = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id='verified-recovery'").fetchone()
                    state = _set_generated_and_enqueue(repo, conn, job=before, feedback=feedback_row,
                        route=before["final_route"], reply=before["final_reply"], policy_epoch=before["policy_epoch"],
                        actor="recovery", at=repo._now(), source="existing_valid_generation")
                stored = repo.get_feedback("verified-recovery")
                self.assertEqual(state, "approved" if changed in (None, "whitespace") else "needs_review")
                self.assertEqual(len(stored["publications"]), 1 if changed in (None, "whitespace") else 0)
                self.assertEqual(stored["generated_reply"], before["final_reply"])
                for flag in ("media_uncertain", "regeneration_required", "fallback_used"):
                    self.assertEqual(stored["ai_jobs"][0][flag], before[flag])
                if changed == "owner_error":
                    self.assertEqual(stored["ai_jobs"][0]["last_error_code"], before["last_error_code"])
                self.assertEqual(stored["ai_jobs"][0]["actual_cost_usd"], before["actual_cost_usd"])

    def prepare_owner_failure(self, path, code):
        clock = MutableClock()
        repo = AutoanswersRepository(runtime_dir=path, now_factory=clock, env={})
        repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        raw = feedback("untouched", text="Привезли разбитое стекло" if code == "OWNER_PIPELINE_INVALID" else "Хороший товар")
        raw.update(pros="", photoLinks=[])
        repo.upsert_feedback(raw, source_stream="unanswered", run_kind="steady")
        key = repo.enqueue_processing("untouched", trigger_source="steady_sync", actor_id="sync")["processing_key"]
        repo.claim_processing_job(worker_id="ai")
        repo.record_failed_processing_usage(key, actual_cost_usd=".03", usage={}, error_code=code,
                                            role_calls=1 if code == "OWNER_DECISION_MISSING" else 7, worker_id="ai")
        repo.record_processing_terminal(key, error_code=code, worker_id="ai")
        backup = path / "backups" / f"wb_autoanswers_schema_v{SCHEMA_VERSION}" / "verified.sqlite3"
        backup.parent.mkdir(parents=True)
        with sqlite3.connect(repo.db_path) as source, sqlite3.connect(backup) as target:
            source.backup(target)
        port = FakeSource({"untouched": raw})
        manifest = capture_t0_manifest(port)
        remote, details = fetch_remote_evidence(port, manifest)
        remote["captured_at"] = iso_utc(clock())
        kwargs = dict(manifest=manifest, remote=remote, replacement_policy=OWNER_REVIEW_DRAFT)
        return clock, repo, key, kwargs, details

    def test_explicit_owner_failures_recover_to_review_once_never_to_publication(self):
        for code in ("OWNER_DECISION_MISSING", "OWNER_PIPELINE_INVALID"):
            with self.subTest(code=code), TemporaryDirectory() as directory:
                path = Path(directory)
                clock, repo, key, kwargs, details = self.prepare_owner_failure(path, code)
                with _open(path, read_only=True) as conn:
                    plan = build_plan(conn, runtime_dir=path, **kwargs)
                self.assertEqual(plan["action_counts"], {"queue_owner_review_draft": 1})
                args = dict(**kwargs, details=details, expected_fingerprint=plan["plan_fingerprint"],
                            actor="operator", approval_reference="approved exact draft")
                with patch("apps.wb_autoanswers_backlog_recovery._now", clock):
                    self.assertFalse(apply_plan(path, **args)["idempotent"])
                    self.assertTrue(apply_plan(path, **args)["idempotent"])
                self.assertEqual(repo.claim_processing_job(worker_id="ai")["attempts"], 2)
                repo.settle_budget(key, actual_cost_usd=".04")
                route = "seller_chat" if code == "OWNER_PIPELINE_INVALID" else "public_only"
                repo.complete_generation(key, result=successful_result(route), worker_id="ai")
                stored = repo.get_feedback("untouched")
                job = stored["ai_jobs"][0]
                self.assertEqual(job["state"], "needs_review")
                self.assertIn("owner_failure_draft_requires_approval", json.loads(job["review_reasons_json"]))
                self.assertEqual(float(job["actual_cost_usd"]), .07)
                self.assertEqual(stored["publications"], [])
                self.assertIsNone(repo.claim_publication_job(worker_id="pub"))
                with _open(path, read_only=True) as conn, self.assertRaises(RuntimeError):
                    build_plan(conn, runtime_dir=path, **kwargs)
                with self.assertRaises(AutoanswersRuntimeError):
                    repo.approve_for_publication(key, actor_id="human")
                for stale_hash in (None, "outdated", sha256_text(job["final_reply"] + " ")):
                    with self.assertRaisesRegex(AutoanswersRuntimeError, "reviewed draft changed"):
                        repo.approve_for_publication(key, actor_id="human", confirmed=True, expected_reply_sha256=stale_hash)
                self.assertFalse(repo.get_feedback("untouched")["publications"])
                repo.approve_for_publication(key, actor_id="human", confirmed=True,
                                             expected_reply_sha256=sha256_text(job["final_reply"]))
                pub = repo.get_feedback("untouched")["publications"][0]
                self.assertEqual(pub["request_source"], "review_approval")
                self.assertEqual(pub["exact_reply"], job["final_reply"])

    def test_owner_draft_rechecks_wb_after_budget_wait_before_provider(self):
        from packages.application.wb_autoanswers_worker import AutoanswersProcessingWorker
        for change in ("answer", "edited", "processed", "missing", "transport", "unchanged"):
            with self.subTest(change=change), TemporaryDirectory() as directory:
                path = Path(directory)
                clock, repo, key, kwargs, details = self.prepare_owner_failure(path, "OWNER_DECISION_MISSING")
                with _open(path, read_only=True) as conn:
                    plan = build_plan(conn, runtime_dir=path, **kwargs)
                with patch("apps.wb_autoanswers_backlog_recovery._now", clock):
                    apply_plan(path, **kwargs, details=details, expected_fingerprint=plan["plan_fingerprint"],
                               actor="operator", approval_reference="exact drafts")
                clock.advance(3600)
                raw = dict(details["untouched"])
                if change == "answer":
                    raw["answer"] = {"text": "Ответ продавца", "state": "wbRu"}
                elif change == "edited":
                    raw["text"] = "Изменённый отзыв"
                elif change == "processed":
                    raw["state"] = "wbRu"
                reader, media, bridge = Mock(), Mock(), Mock()
                reader.fetch_detail.return_value = None if change == "missing" else raw
                if change == "transport":
                    reader.fetch_detail.side_effect = TimeoutError()
                media.process.return_value = {"media_uncertain": False}
                bridge.run.return_value = {"audit": [], "pipeline": {
                    "result": {"route": "public_only", "final_reply": "Здравствуйте. Спасибо за отзыв."},
                    "estimated_cost_usd": .04, "model_calls_this_run": 3,
                }}
                worker = AutoanswersProcessingWorker(repository=repo, worker_id="ai", bridge=bridge,
                                                     media_processor=media, draft_reader=reader)
                result = worker.run_once()
                reader.fetch_detail.assert_called_once_with("untouched")
                self.assertEqual(result["state"], "needs_review")
                if change == "unchanged":
                    bridge.run.assert_called_once()
                else:
                    bridge.run.assert_not_called()
                    self.assertEqual(result["error_code"], "DRAFT_WB_RECHECK_REQUIRED")
                    self.assertEqual(float(repo.get_feedback("untouched")["ai_jobs"][0]["actual_cost_usd"]), .03)
                self.assertIsNone(repo.claim_publication_job(worker_id="pub"))
                self.assertIsNone(repo.claim_processing_job(worker_id="retry"))

    def test_owner_draft_rejects_ambiguous_or_changed_evidence(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            clock, repo, key, kwargs, details = self.prepare_owner_failure(path, "OWNER_DECISION_MISSING")
            with _open(path, read_only=True) as conn:
                plan = build_plan(conn, runtime_dir=path, **kwargs)
                remote = kwargs["remote"]
                for change in ({"answer_present": True}, {"processed_without_answer": True},
                               {"content_hash": "changed"}, {"listed_unanswered": False}):
                    invalid = dict(remote, t0_details=[dict(remote["t0_details"][0], **change)])
                    with self.assertRaises(RuntimeError):
                        build_plan(conn, runtime_dir=path, **dict(kwargs, remote=invalid))
            args = dict(**kwargs, details=details, expected_fingerprint=plan["plan_fingerprint"],
                        actor="operator", approval_reference="exact drafts")
            clock.advance(301)
            with patch("apps.wb_autoanswers_backlog_recovery._now", clock), self.assertRaisesRegex(RuntimeError, "fresh WB"):
                apply_plan(path, **args)
            with repo.transaction() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswers_backlog_recovery_runs").fetchone()[0], 0)
                conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET manual_started=1 WHERE processing_key=?", (key,))
            kwargs["remote"]["captured_at"] = iso_utc(clock())
            with patch("apps.wb_autoanswers_backlog_recovery._now", clock), self.assertRaises(RuntimeError):
                apply_plan(path, **args)
            self.assertIsNone(repo.claim_processing_job(worker_id="ai"))

    def test_current_review_errors_are_preserved_without_requeue_or_reset(self):
        codes = sorted(OWNER_REVIEW_ERRORS | {"owner_policy_unsafe_public_reply", "OWNER_FUTURE_REVIEW_ERROR"})
        for code in codes:
            with self.subTest(code=code), TemporaryDirectory() as directory:
                path = Path(directory)
                clock = MutableClock()
                repo = AutoanswersRepository(runtime_dir=path, now_factory=clock, env={})
                repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
                raw = feedback("review-only", text="Нужно разобраться с замечанием")
                repo.upsert_feedback(raw, source_stream="unanswered", run_kind="steady")
                job = repo.enqueue_processing("review-only", trigger_source="steady_sync", actor_id="sync")
                repo.claim_processing_job(worker_id="ai")
                repo.settle_budget(job["processing_key"], actual_cost_usd="0.03")
                repo.record_processing_terminal(job["processing_key"], error_code=code, worker_id="ai")
                with repo.transaction() as conn:
                    conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state='needs_review',review_reasons_json=?,regeneration_required=1,regeneration_reason='owner_review' WHERE processing_key=?",
                                 (canonical_json([code]),job["processing_key"]))
                before = repo.get_feedback("review-only")["ai_jobs"][0]
                backup = path / "backups" / f"wb_autoanswers_schema_v{SCHEMA_VERSION}" / "verified.sqlite3"
                backup.parent.mkdir(parents=True)
                with sqlite3.connect(repo.db_path) as source, sqlite3.connect(backup) as target:
                    source.backup(target)
                port = FakeSource({"review-only":raw})
                manifest = capture_t0_manifest(port)
                remote, details = fetch_remote_evidence(port, manifest)
                with _open(path,read_only=True) as conn:
                    plan = build_plan(conn,runtime_dir=path,manifest=manifest,remote=remote)
                self.assertEqual(plan["target_actions"][0]["action"], "preserve_review")
                with patch("apps.wb_autoanswers_backlog_recovery._now",clock):
                    applied = apply_plan(path,manifest=manifest,remote=remote,details=details,expected_fingerprint=plan["plan_fingerprint"],actor="test",approval_reference="bounded-recovery")
                    replay = apply_plan(path,manifest=manifest,remote=remote,details=details,expected_fingerprint=plan["plan_fingerprint"],actor="test",approval_reference="bounded-recovery")
                self.assertEqual(applied["wb_posts_by_runner"],0)
                self.assertTrue(replay["idempotent"])
                stored = repo.get_feedback("review-only")
                self.assertEqual(stored["ai_jobs"][0],before)
                self.assertEqual(stored["publications"],[])
                self.assertIsNone(repo.claim_processing_job(worker_id="worker"))
                self.assertIsNone(repo.claim_publication_job(worker_id="publisher"))
                with _open(path,read_only=True) as conn:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswer_job_revisions").fetchone()[0],0)

    def test_review_errors_take_precedence_over_other_recovery_shortcuts(self):
        for code in OWNER_REVIEW_ERRORS | {"owner_policy_unsafe_public_reply", "OWNER_FUTURE_REVIEW_ERROR"}:
            for overlay in ({}, {"final_route":"seller_chat"}, {"final_reply_sha256":"a"*64,"hard_gates_passed":1,"node_contract_valid":1}, {"publication_key":"existing"}):
                row = {"processing_key":"key","last_error_code":code,**overlay}
                self.assertEqual(_classify_action(row,answer_present=False,audited_complete=True),"preserve_review")
        self.assertEqual(_classify_action({"processing_key":"key","last_error_code":"UNKNOWN_ERROR"},answer_present=False,audited_complete=False),"preserve_review")
        self.assertEqual(_classify_action({"processing_key":"key","last_error_code":"stale_content_version"},answer_present=False,audited_complete=False),"safe_public_recovery")

    @staticmethod
    def emulate_legacy_provenance(repo: AutoanswersRepository) -> dict:
        stored = repo.get_feedback("safe-public")
        job, publication = stored["ai_jobs"][0], stored["publications"][0]
        result = json.loads(job["result_json"])
        metadata = result.pop("server_policy_recovery")
        for key in ("publication_route", "publication_reply_sha256", "template_policy_version"):
            metadata.pop(key)
        result["server_policy_transform"] = metadata
        with repo.transaction() as conn:
            conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET result_json=? WHERE processing_key=?", (canonical_json(result), job["processing_key"]))
        return publication

    def test_historical_template_and_provenance_repair_do_not_create_semantic_approval(self) -> None:
        for legacy in (False, True):
            with self.subTest(legacy=legacy), TemporaryDirectory() as directory:
                runtime_dir = Path(directory)
                repo, clock, detail, manifest, source = self.prepare_safe_public_cohort(runtime_dir)
                events = []
                class Transport(FakeWbTransport):
                    def create_answer(self, *, feedback_id, text):
                        events.append("POST")
                        return super().create_answer(feedback_id=feedback_id, text=text)
                    def fetch_detail(self, feedback_id):
                        events.append("GET")
                        return super().fetch_detail(feedback_id)
                transport = Transport()
                transport.current_details["safe-public"] = detail
                worker = AutoanswersPublicationWorker(repository=repo, transport=transport, worker_id="publisher")
                before = repo.get_feedback("safe-public")
                with _open(runtime_dir, read_only=True) as conn:
                    revision_before = dict(conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswer_job_revisions").fetchone())
                if legacy:
                    original_publication = self.emulate_legacy_provenance(repo)
                    self.assertIsNone(worker.run_once())
                    self.assertEqual(events, [])
                    blocked = repo.get_feedback("safe-public")["publications"][0]
                    self.assertEqual(blocked["state"], "needs_review")
                    self.assertEqual(blocked["attempts"], 0)
                    remote, details = fetch_remote_evidence(source, manifest)
                    with _open(runtime_dir, read_only=True) as conn:
                        plan = build_plan(conn, runtime_dir=runtime_dir, manifest=manifest, remote=remote)
                    self.assertEqual(plan["target_actions"][0]["action"], "repair_safe_public_provenance")
                    self.assertIsNotNone(plan["target_actions"][0]["safe_public_provenance_repair"]["revision_sha256"])
                    with patch("apps.wb_autoanswers_backlog_recovery._now", clock):
                        apply_plan(runtime_dir, manifest=manifest, remote=remote, details=details,
                                   expected_fingerprint=plan["plan_fingerprint"], actor="test", approval_reference="approved-repair-exact-cohort")
                        replay = apply_plan(runtime_dir, manifest=manifest, remote=remote, details=details,
                                            expected_fingerprint=plan["plan_fingerprint"], actor="test", approval_reference="approved-repair-exact-cohort")
                    self.assertTrue(replay["idempotent"])
                    self.assertEqual(transport.write_calls, [])
                    repaired = repo.get_feedback("safe-public")["publications"][0]
                    for key in ("publication_key", "exact_reply", "normalized_reply_sha256"):
                        self.assertEqual(repaired[key], original_publication[key])
                stored = repo.get_feedback("safe-public")
                job, publication = stored["ai_jobs"][0], stored["publications"][0]
                self.assertEqual(job["attempts"], before["ai_jobs"][0]["attempts"])
                with _open(runtime_dir, read_only=True) as conn:
                    self.assertEqual(dict(conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswer_job_revisions").fetchone()), revision_before)
                result = json.loads(job["result_json"])
                self.assertNotIn("server_owner_policy", result)
                self.assertNotIn("server_policy_transform", result)
                self.assertEqual(result["server_policy_recovery"]["publication_reply_sha256"], publication["normalized_reply_sha256"])
                transport.readbacks = [{**detail, "answer": {"text": publication["exact_reply"]}}]
                self.assertIsNone(worker.run_once())
                self.assertEqual(events, [])
                self.assertEqual(transport.write_calls, [])
                self.assertEqual(job["state"], "needs_review")
                self.assertEqual(publication["state"], "needs_review")
                self.assertEqual(publication["attempts"], 0)

    def test_legacy_provenance_repair_rejects_forgery_and_write_evidence(self) -> None:
        for forged in ("template", "source_hash", "case_code", "reply", "revision", "write_marker", "attempts", "lease"):
            with self.subTest(forged=forged), TemporaryDirectory() as directory:
                runtime_dir = Path(directory)
                repo, _clock, _detail, manifest, source = self.prepare_safe_public_cohort(runtime_dir)
                publication = self.emulate_legacy_provenance(repo)
                stored = repo.get_feedback("safe-public")["ai_jobs"][0]
                result = json.loads(stored["result_json"])
                with repo.transaction() as conn:
                    if forged == "template": result["server_policy_transform"]["template_id"] = "forged"
                    if forged == "source_hash": result["server_policy_transform"]["source_reply_sha256"] = "f" * 64
                    if forged == "case_code": result["case_code"] = "А1234"
                    if forged == "reply": result["final_reply"] = "Здравствуйте. Напишите в чат с продавцом."
                    if forged == "revision": conn.execute("DELETE FROM sheet_vitrina_v1_wb_autoanswer_job_revisions")
                    if forged == "write_marker": conn.execute("UPDATE sheet_vitrina_v1_wb_publication_jobs SET write_started_at='2026-07-20T12:00:00Z'")
                    if forged == "attempts": conn.execute("UPDATE sheet_vitrina_v1_wb_publication_jobs SET attempts=1")
                    if forged == "lease": conn.execute("UPDATE sheet_vitrina_v1_wb_publication_jobs SET lease_owner='active-worker'")
                    conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET result_json=? WHERE processing_key=?", (canonical_json(result), stored["processing_key"]))
                remote, _details = fetch_remote_evidence(source, manifest)
                with _open(runtime_dir, read_only=True) as conn:
                    with self.assertRaisesRegex(RuntimeError, "invalid deterministic safe-public provenance|ambiguous prior WB write"):
                        build_plan(conn, runtime_dir=runtime_dir, manifest=manifest, remote=remote)
                self.assertEqual(repo.get_feedback("safe-public")["publications"][0]["publication_key"], publication["publication_key"])

    def prepare_return_question(self, runtime_dir: Path, *, missing_kit: bool = False):
        clock = MutableClock()
        repo = AutoanswersRepository(runtime_dir=runtime_dir, now_factory=clock, env={})
        repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
        detail = feedback("generic-return", text="Как можно оформить возврат?")
        detail.update(pros="", photoLinks=None, productValuation=1)
        if missing_kit:
            detail.update(text="", bables=["брак", "плохое качество", "неполный комплект"])
        repo.upsert_feedback(detail, source_stream="unanswered", run_kind="steady")
        job = repo.enqueue_processing("generic-return", trigger_source="steady_sync", actor_id="sync")
        repo.claim_processing_job(worker_id="ai")
        repo.settle_budget(job["processing_key"], actual_cost_usd="0.05014125")
        repo.complete_generation(job["processing_key"], worker_id="ai", result=successful_result(
            "wb_return" if missing_kit else "wb_support",
            final_reply="Здравствуйте. Оформите заявку на возврат через Wildberries." if missing_kit else "Здравствуйте. Обратитесь в поддержку Wildberries по заказу.",
            case_code=None, fallback_used=True, usage={"api_calls":{"total":7}},
            pipeline_result={"primary_issue":"MISSING_PARTS" if missing_kit else "WB_REFUND_STATUS","outcome":"fallback","model_call_count":7}))
        backup = runtime_dir / "backups" / f"wb_autoanswers_schema_v{SCHEMA_VERSION}" / "verified.sqlite3"
        backup.parent.mkdir(parents=True)
        with sqlite3.connect(repo.db_path) as source, sqlite3.connect(backup) as target:
            source.backup(target)
        source = FakeSource({"generic-return":detail})
        manifest = capture_t0_manifest(source)
        remote, details = fetch_remote_evidence(source, manifest)
        return repo, clock, detail, source, manifest, remote, details, backup

    def test_explicit_return_question_replacement_retains_cost_audit_and_posts_once(self):
        with TemporaryDirectory() as directory:
            runtime_dir = Path(directory)
            repo,clock,detail,source,manifest,remote,details,_backup = self.prepare_return_question(runtime_dir)
            original = repo.get_feedback("generic-return")["ai_jobs"][0]
            with _open(runtime_dir,read_only=True) as conn:
                with self.assertRaisesRegex(RuntimeError,"semantic fallback"):
                    build_plan(conn,runtime_dir=runtime_dir,manifest=manifest,remote=remote)
                plan = build_plan(conn,runtime_dir=runtime_dir,manifest=manifest,remote=remote,replacement_policy="generic_return_question_v1")
            self.assertEqual(plan["target_actions"][0]["action"],"replace_generic_return_question")
            self.assertEqual(plan["provider_call_count"],0)
            with patch("apps.wb_autoanswers_backlog_recovery._now",clock):
                apply_plan(runtime_dir,manifest=manifest,remote=remote,details=details,expected_fingerprint=plan["plan_fingerprint"],actor="test",approval_reference="owner-generic-rule",replacement_policy="generic_return_question_v1")
                replay=apply_plan(runtime_dir,manifest=manifest,remote=remote,details=details,expected_fingerprint=plan["plan_fingerprint"],actor="test",approval_reference="owner-generic-rule",replacement_policy="generic_return_question_v1")
            self.assertTrue(replay["idempotent"])
            stored=repo.get_feedback("generic-return")
            replaced,pub=stored["ai_jobs"][0],stored["publications"][0]
            for field in ("processing_key","attempts","actual_cost_usd"):
                self.assertEqual(replaced[field],original[field])
            result=json.loads(replaced["result_json"])
            self.assertEqual(result["usage"],json.loads(original["result_json"])["usage"])
            self.assertNotIn("server_policy_transform",result)
            self.assertIn("в разделе покупок",pub["exact_reply"])
            self.assertNotIn("чат", pub["exact_reply"])
            self.assertIsNone(replaced["case_code"])
            with _open(runtime_dir,read_only=True) as conn:
                revision=dict(conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswer_job_revisions").fetchone())
                self.assertEqual(revision["result_json"],original["result_json"])
                self.assertEqual(revision["actual_cost_usd"],"0.05014125")
            events=[]
            class Transport(FakeWbTransport):
                def create_answer(self,*,feedback_id,text):
                    events.append("POST");return super().create_answer(feedback_id=feedback_id,text=text)
                def fetch_detail(self,feedback_id):
                    events.append("GET");return super().fetch_detail(feedback_id)
            transport=Transport();transport.current_details["generic-return"]=detail
            transport.readbacks=[{**detail,"answer":{"text":pub["exact_reply"]}}]
            worker=AutoanswersPublicationWorker(repository=repo,transport=transport,worker_id="publisher")
            self.assertEqual(worker.run_once()["state"],"publish_pending_readback")
            self.assertEqual(worker.run_once()["state"],"published")
            self.assertIsNone(worker.run_once())
            self.assertEqual(events,["GET","POST","GET"])

    def test_return_question_replacement_rejects_drift_manual_leases_and_other_fallbacks(self):
        for changed in ("reason","status","lease","manual","error","hash","result","publication","identity"):
            with self.subTest(changed=changed),TemporaryDirectory() as directory:
                runtime_dir=Path(directory)
                repo,clock,detail,source,manifest,remote,details,_backup=self.prepare_return_question(runtime_dir)
                original=repo.get_feedback("generic-return")["ai_jobs"][0]
                with _open(runtime_dir,read_only=True) as conn:
                    plan=build_plan(conn,runtime_dir=runtime_dir,manifest=manifest,remote=remote,replacement_policy="generic_return_question_v1")
                with repo.transaction() as conn:
                    if changed in {"reason","status"}:
                        raw=dict(detail);raw["cons"]="Пришло разбитое" if changed=="reason" else "Возврат одобрен, деньги не пришли"
                        conn.execute("UPDATE sheet_vitrina_v1_wb_feedbacks SET raw_json=?",(canonical_json(raw),))
                    if changed=="identity":
                        raw=dict(detail);raw["id"]="other"
                        conn.execute("UPDATE sheet_vitrina_v1_wb_feedbacks SET raw_json=?",(canonical_json(raw),))
                    if changed=="lease":conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET lease_owner='worker'")
                    if changed=="manual":conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET manual_started=1")
                    if changed=="error":conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET last_error_code='OPENAI_AUTH'")
                    if changed=="hash":conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET final_reply_sha256='forged'")
                    if changed=="result":
                        result=json.loads(original["result_json"]);result["pipeline_result"]["primary_issue"]="DEFECT_OUT_OF_BOX"
                        conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET result_json=?",(canonical_json(result),))
                    if changed=="publication":
                        repo._create_publication_job(conn,job=original,reply=original["final_reply"],reply_sha=original["final_reply_sha256"],request_source="automatic",requested_by=None,mode_at_enqueue="auto_all",manual_edit_revision=None,at=clock())
                with patch("apps.wb_autoanswers_backlog_recovery._now",clock):
                    with self.assertRaises(RuntimeError):
                        apply_plan(runtime_dir,manifest=manifest,remote=remote,details=details,expected_fingerprint=plan["plan_fingerprint"],actor="test",approval_reference="owner-generic-rule",replacement_policy="generic_return_question_v1")

    def test_future_return_question_node_generation_public_only_publishes_once(self):
        import os
        from packages.application.wb_autoanswers_worker import AutoanswersProcessingWorker
        from packages.application.wb_autoanswers_node_bridge import NodeAutoanswersBridge
        class NoopMedia:
            def process(self, **kwargs):
                return {"media_uncertain":False}
        with TemporaryDirectory() as directory:
            clock=MutableClock()
            repo=AutoanswersRepository(runtime_dir=Path(directory),now_factory=clock,env={})
            repo.update_settings(master_enabled=True,mode="auto_all",actor_id="admin")
            detail=feedback("future-return",text="Как вернуть деньги?")
            detail.update(pros="",photoLinks=None,productValuation=1)
            repo.upsert_feedback(detail,source_stream="unanswered",run_kind="steady")
            repo.enqueue_processing("future-return",trigger_source="steady_sync",actor_id="sync")
            worker=AutoanswersProcessingWorker(repository=repo,bridge=NodeAutoanswersBridge(env={**os.environ,"WB_AUTOANSWERS_TEST_MODE":"1"}),media_processor=NoopMedia(),worker_id="ai")
            generated=worker.run_once(execution_mode="fixture",fixture_scenario="generic_return_question")
            self.assertEqual(generated["state"],"approved")
            stored=repo.get_feedback("future-return")
            self.assertEqual(stored["ai_jobs"][0]["final_route"],"public_only")
            self.assertFalse(stored["ai_jobs"][0]["fallback_used"])
            transport=FakeWbTransport();transport.current_details["future-return"]=detail
            transport.readbacks=[{**detail,"answer":{"text":stored["publications"][0]["exact_reply"]}}]
            publisher=AutoanswersPublicationWorker(repository=repo,transport=transport,worker_id="pub")
            self.assertEqual(publisher.run_once()["state"],"publish_pending_readback")
            self.assertEqual(publisher.run_once()["state"],"published")
            self.assertIsNone(publisher.run_once())
            self.assertEqual(len(transport.write_calls),1)

    def test_registered_return_question_operation_has_one_submit_and_bound_readback(self):
        from apps.wb_autoanswers_recovery_apply import execute
        with TemporaryDirectory() as directory:
            runtime_dir=Path(directory)
            repo,clock,detail,source,manifest,remote,details,backup=self.prepare_return_question(runtime_dir)
            request={"manifest":manifest,"approval_reference":"owner-generic-rule","recovery_reference":str(backup),"replacement_policy":"generic_return_question_v1"}
            envelope={"action":"preview","operation_id":"synthetic-return-replacement","request":request,"expected_runtime_sha":"a"*40,"actor":"test"}
            with patch("apps.wb_autoanswers_backlog_recovery._deployed_runtime_evidence",return_value={"deployed_sha":"a"*40}),patch("apps.wb_autoanswers_backlog_recovery._now",clock):
                preview=execute(envelope,runtime_dir=runtime_dir,env_file=runtime_dir/"unused",source=source)
                envelope.update(action="apply",expected_prestate=preview["prestate_sha256"],expected_candidate=preview["candidate_sha256"])
                self.assertEqual(execute(envelope,runtime_dir=runtime_dir,env_file=runtime_dir/"unused",source=source)["disposition"],"submitted")
                self.assertEqual(execute(envelope,runtime_dir=runtime_dir,env_file=runtime_dir/"unused",source=source)["disposition"],"already_applied")
                envelope["action"]="readback"
                self.assertEqual(execute(envelope,runtime_dir=runtime_dir,env_file=runtime_dir/"unused",source=source)["state"],"applied")
                envelope["request"]={**request,"replacement_policy":"forged"}
                with self.assertRaisesRegex(ValueError,"operation-request-mismatch"):
                    execute(envelope,runtime_dir=runtime_dir,env_file=runtime_dir/"unused",source=source)

    def test_missing_kit_replacement_preserves_paid_history_and_publishes_exactly_once(self):
        from apps.wb_autoanswers_recovery_apply import execute
        with TemporaryDirectory() as directory:
            runtime_dir = Path(directory)
            repo,clock,detail,source,manifest,remote,details,backup = self.prepare_return_question(runtime_dir, missing_kit=True)
            original = repo.get_feedback("generic-return")["ai_jobs"][0]
            request = {"manifest": manifest, "approval_reference": "owner-missing-kit-rule",
                       "recovery_reference": str(backup), "replacement_policy": "unspecified_missing_kit_v1"}
            envelope = {"action": "preview", "operation_id": "synthetic-missing-kit-replacement",
                        "request": request, "expected_runtime_sha": "a"*40, "actor": "test"}
            with patch("apps.wb_autoanswers_backlog_recovery._deployed_runtime_evidence", return_value={"deployed_sha":"a"*40}), patch("apps.wb_autoanswers_backlog_recovery._now", clock):
                preview = execute(envelope,runtime_dir=runtime_dir,env_file=runtime_dir/"unused",source=source)
                self.assertEqual(preview["scope"]["actions"][0]["action"], "replace_unspecified_missing_kit")
                envelope.update(action="apply",expected_prestate=preview["prestate_sha256"],expected_candidate=preview["candidate_sha256"])
                self.assertEqual(execute(envelope,runtime_dir=runtime_dir,env_file=runtime_dir/"unused",source=source)["disposition"], "submitted")
                envelope["action"] = "readback"
                self.assertEqual(execute(envelope,runtime_dir=runtime_dir,env_file=runtime_dir/"unused",source=source)["state"], "applied")
            stored = repo.get_feedback("generic-return")
            job, publication = stored["ai_jobs"][0], stored["publications"][0]
            for field in ("processing_key", "attempts", "actual_cost_usd"):
                self.assertEqual(job[field], original[field])
            self.assertEqual(json.loads(job["result_json"])["usage"], json.loads(original["result_json"])["usage"])
            self.assertFalse(job["fallback_used"])
            self.assertIn("Если из-за отсутствующих принадлежностей", publication["exact_reply"])
            self.assertNotIn("чат", publication["exact_reply"])
            self.assertIsNone(job["case_code"])
            with _open(runtime_dir,read_only=True) as conn:
                self.assertEqual(conn.execute("SELECT result_json FROM sheet_vitrina_v1_wb_autoanswer_job_revisions").fetchone()[0], original["result_json"])
            transport = FakeWbTransport(); transport.current_details["generic-return"] = detail
            transport.readbacks = [{**detail, "answer": {"text": publication["exact_reply"]}}]
            publisher = AutoanswersPublicationWorker(repository=repo,transport=transport,worker_id="pub")
            self.assertEqual(publisher.run_once()["state"], "publish_pending_readback")
            self.assertEqual(publisher.run_once()["state"], "published")
            self.assertIsNone(publisher.run_once())
            self.assertEqual(len(transport.write_calls), 1)

    def test_future_missing_kit_uses_zero_cost_policy_and_automatic_publication(self):
        import os
        from packages.application.wb_autoanswers_worker import AutoanswersProcessingWorker
        from packages.application.wb_autoanswers_node_bridge import NodeAutoanswersBridge
        class NoopMedia:
            def process(self, **kwargs): return {"media_uncertain": False}
        for rating in (1, 5):
            with self.subTest(rating=rating), TemporaryDirectory() as directory:
                repo = AutoanswersRepository(runtime_dir=Path(directory),env={})
                repo.update_settings(master_enabled=True,mode="auto_all",actor_id="admin")
                detail = feedback("future-kit", text="")
                detail.update(pros="",cons="",photoLinks=None,productValuation=rating,bables=["неполный комплект", "брак"])
                repo.upsert_feedback(detail,source_stream="unanswered",run_kind="steady")
                repo.enqueue_processing("future-kit",trigger_source="steady_sync",actor_id="sync")
                # An expired cooldown is still durable failure history. A local
                # reply must not claim that the provider has recovered.
                repo.save_sync_cursor("wb_autoanswers_provider_pause",cursor={"failures":3,"until":"2020-01-01T00:00:00Z","error_code":"OPENAI_HTTP_429"},successful=False)
                before_pause = repo.provider_pause_status()
                worker = AutoanswersProcessingWorker(repository=repo,bridge=NodeAutoanswersBridge(env={**os.environ,"WB_AUTOANSWERS_TEST_MODE":"1"}),media_processor=NoopMedia(),worker_id="ai")
                result = worker.run_once(execution_mode="fixture",fixture_scenario="generic_return_question")
                self.assertEqual((result["state"],result["model_calls"],result["cost_usd"]), ("approved",0,0))
                self.assertEqual(repo.provider_pause_status(), before_pause)
                with _open(Path(directory),read_only=True) as conn:
                    self.assertIsNone(conn.execute("SELECT last_successful_ai_call_at FROM sheet_vitrina_v1_wb_autoanswers_runtime_state").fetchone()[0])
                    self.assertIsNone(conn.execute("SELECT provider_call_started_at FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations").fetchone()[0])
                stored = repo.get_feedback("future-kit")
                self.assertEqual(stored["ai_jobs"][0]["final_route"], "public_only")
                transport = FakeWbTransport(); transport.current_details["future-kit"] = detail
                transport.readbacks = [{**detail,"answer":{"text":stored["publications"][0]["exact_reply"]}}]
                publisher = AutoanswersPublicationWorker(repository=repo,transport=transport,worker_id="pub")
                self.assertEqual(publisher.run_once()["state"], "publish_pending_readback")
                self.assertEqual(publisher.run_once()["state"], "published")
                self.assertIsNone(publisher.run_once())
                self.assertEqual(len(transport.write_calls), 1)

    def test_missing_kit_replacement_rejects_other_class_or_changed_content(self):
        for change in ("other_class", "text", "manual", "publication"):
            with self.subTest(change=change), TemporaryDirectory() as directory:
                runtime_dir = Path(directory)
                repo,clock,detail,source,manifest,remote,details,_backup = self.prepare_return_question(runtime_dir,missing_kit=change != "other_class")
                if change == "text":
                    changed = {**detail,"cons":"Самого стекла не было"}
                    repo.upsert_feedback(changed,source_stream="unanswered",run_kind="steady")
                if change == "manual":
                    with repo.transaction() as conn: conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET manual_started=1")
                if change == "publication":
                    with repo.transaction() as conn:
                        job = dict(conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs").fetchone())
                        repo._create_publication_job(conn,job=job,reply=job["final_reply"],reply_sha=job["final_reply_sha256"],request_source="automatic",requested_by=None,mode_at_enqueue="auto_all",manual_edit_revision=None,at=clock())
                with _open(runtime_dir,read_only=True) as conn:
                    with self.assertRaises(RuntimeError):
                        build_plan(conn,runtime_dir=runtime_dir,manifest=manifest,remote=remote,replacement_policy="unspecified_missing_kit_v1")

    def test_local_kit_failure_does_not_create_provider_uncertainty_or_cooldown(self):
        from packages.application.wb_autoanswers_worker import AutoanswersProcessingWorker
        from packages.application.wb_autoanswers_node_bridge import NodeBoundaryError
        class NoopMedia:
            def process(self, **kwargs): return {"media_uncertain": False}
        class FailedLocalBridge:
            def run(self, **kwargs): raise NodeBoundaryError("local timeout",code="node_timeout",retryable=True)
        with TemporaryDirectory() as directory:
            repo = AutoanswersRepository(runtime_dir=Path(directory),env={})
            repo.update_settings(master_enabled=True,mode="auto_all",actor_id="admin")
            detail = feedback("failed-kit",text="")
            detail.update(pros="",cons="",photoLinks=None,bables=["неполный комплект"])
            repo.upsert_feedback(detail,source_stream="unanswered",run_kind="steady")
            repo.enqueue_processing("failed-kit",trigger_source="steady_sync",actor_id="sync")
            before = repo.provider_pause_status()
            worker = AutoanswersProcessingWorker(repository=repo,bridge=FailedLocalBridge(),media_processor=NoopMedia(),worker_id="ai")
            self.assertEqual(worker.run_once()["state"], "retryable_error")
            self.assertEqual(repo.provider_pause_status(), before)
            with _open(Path(directory),read_only=True) as conn:
                self.assertIsNone(conn.execute("SELECT provider_call_started_at FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations").fetchone()[0])
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts").fetchone()[0], 0)

    def test_recovery_gets_are_paced_and_retry_429_with_server_delay(self) -> None:
        class Clock:
            def __init__(self) -> None:
                self.now = 0.0
                self.sleeps: list[float] = []

            def monotonic(self) -> float:
                return self.now

            def sleep(self, seconds: float) -> None:
                self.sleeps.append(seconds)
                self.now += seconds

        class RateLimitedSource(FakeSource):
            def __init__(self) -> None:
                super().__init__({"paced": feedback("paced", text="Отзыв")})
                self.detail_calls = 0

            def fetch_detail(self, feedback_id: str) -> dict | None:
                self.detail_calls += 1
                if self.detail_calls == 1:
                    raise WbAutoanswersHttpError(
                        429,
                        "limited",
                        retry_after_seconds=2,
                    )
                return super().fetch_detail(feedback_id)

        clock = Clock()
        source = RateLimitedSource()
        paced = RecoveryPacedReadPort(
            source,
            request_interval_seconds=0.5,
            max_rate_limit_retries=2,
            retry_seconds=1.0,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )

        self.assertEqual(paced.fetch_detail("paced")["id"], "paced")
        self.assertEqual(source.detail_calls, 2)
        self.assertEqual(paced.count_unanswered(), 1)
        self.assertEqual(clock.sleeps, [2.0, 0.5])

    def test_recovery_get_429_retry_budget_is_bounded(self) -> None:
        class Clock:
            def __init__(self) -> None:
                self.now = 0.0
                self.sleeps: list[float] = []

            def monotonic(self) -> float:
                return self.now

            def sleep(self, seconds: float) -> None:
                self.sleeps.append(seconds)
                self.now += seconds

        class ExhaustedSource(FakeSource):
            def __init__(self) -> None:
                super().__init__({"limited": feedback("limited", text="Отзыв")})
                self.detail_calls = 0

            def fetch_detail(self, feedback_id: str) -> dict | None:
                self.detail_calls += 1
                raise WbAutoanswersHttpError(429, "limited", retry_after_seconds=1)

        clock = Clock()
        source = ExhaustedSource()
        paced = RecoveryPacedReadPort(
            source,
            max_rate_limit_retries=1,
            max_retry_after_seconds=30,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )

        with self.assertRaises(WbAutoanswersHttpError):
            paced.fetch_detail("limited")
        self.assertEqual(source.detail_calls, 2)
        self.assertEqual(clock.sleeps, [1.0])

    def test_planned_apply_resumes_after_its_own_detail_upsert_prefix(self) -> None:
        with TemporaryDirectory() as directory:
            runtime_dir = Path(directory)
            repo = AutoanswersRepository(runtime_dir=runtime_dir, env={})
            repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
            with repo.transaction() as conn:
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_autoanswers_settings SET policy_version=?",
                    (PREVIOUS_POLICY_VERSION,),
                )
            backup_dir = runtime_dir / "backups" / f"wb_autoanswers_schema_v{SCHEMA_VERSION}"
            backup_dir.mkdir(parents=True)
            with sqlite3.connect(repo.db_path) as source_db:
                with sqlite3.connect(backup_dir / "verified.sqlite3") as target_db:
                    source_db.backup(target_db)
            details = {
                name: feedback(name, text=f"Отзыв {name}")
                for name in ("resume-a", "resume-b")
            }
            manifest = {
                "contract": "wb_autoanswers_t0_manifest_v1",
                "captured_at": "2026-08-01T12:00:00Z",
                "items": [
                    {
                        "feedback_id": feedback_id,
                        "wb_detail_content_hash": sha256_text(
                            canonical_json(content_projection(detail))
                        ),
                    }
                    for feedback_id, detail in details.items()
                ],
            }
            manifest["manifest_sha256"] = _fingerprint(manifest)
            remote, fetched_details = fetch_remote_evidence(FakeSource(details), manifest)
            with _open(runtime_dir, read_only=True) as conn:
                plan = build_plan(
                    conn,
                    runtime_dir=runtime_dir,
                    manifest=manifest,
                    remote=remote,
                )

            original_upsert = AutoanswersRepository.upsert_feedback
            call_count = 0

            def fail_after_first_upsert(
                instance: AutoanswersRepository,
                raw: dict,
                **kwargs: object,
            ) -> dict:
                nonlocal call_count
                call_count += 1
                if call_count == 2:
                    raise RuntimeError("simulated process interruption")
                return original_upsert(instance, raw, **kwargs)

            with patch.object(
                AutoanswersRepository,
                "upsert_feedback",
                new=fail_after_first_upsert,
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated process interruption"):
                    apply_plan(
                        runtime_dir,
                        manifest=manifest,
                        remote=remote,
                        details=fetched_details,
                        expected_fingerprint=plan["plan_fingerprint"],
                        actor="test",
                        approval_reference="test-human-gate",
                    )
            with sqlite3.connect(repo.db_path) as conn:
                self.assertEqual(
                    conn.execute(
                        "SELECT state FROM sheet_vitrina_v1_wb_autoanswers_backlog_recovery_runs"
                    ).fetchone()[0],
                    "planned",
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM sheet_vitrina_v1_wb_feedbacks"
                    ).fetchone()[0],
                    1,
                )
            resumed = apply_plan(
                runtime_dir,
                manifest=manifest,
                remote=remote,
                details=fetched_details,
                expected_fingerprint=plan["plan_fingerprint"],
                actor="test",
                approval_reference="test-human-gate",
            )
            self.assertEqual(resumed["status"], "applied")
            self.assertFalse(resumed["idempotent"])
            self.assertEqual(repo.settings().policy_version, DEFAULT_POLICY_VERSION)
            self.assertEqual(len(repo.get_feedback("resume-a")["ai_jobs"]), 1)
            self.assertEqual(len(repo.get_feedback("resume-b")["ai_jobs"]), 1)

    def test_exact_manifest_reuses_evidence_transforms_chat_and_is_resumable(self) -> None:
        with TemporaryDirectory() as directory:
            runtime_dir = Path(directory)
            clock = MutableClock()
            repo = AutoanswersRepository(runtime_dir=runtime_dir, now_factory=clock, env={})
            repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
            with repo.transaction() as conn:
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_autoanswers_settings SET policy_version=?",
                    (PREVIOUS_POLICY_VERSION,),
                )

            details = {
                name: feedback(name, text=f"Отзыв {name}")
                for name in (
                    "publication",
                    "rating-publication",
                    "seller",
                    "audited",
                    "stale",
                    "missing",
                )
            }
            details["missing"]["text"] = ""
            details["missing"]["pros"] = ""
            details["missing"]["cons"] = ""
            details["missing"]["photoLinks"] = []
            details["missing"]["productValuation"] = 5

            repo.upsert_feedback(details["publication"], source_stream="unanswered", run_kind="steady")
            repo.enqueue_processing("publication", trigger_source="steady_sync", actor_id="sync")
            publication = repo.claim_processing_job(worker_id="worker")
            self.assertEqual(publication["feedback_id"], "publication")
            repo.settle_budget(publication["processing_key"], actual_cost_usd="0")
            repo.complete_generation(
                publication["processing_key"],
                result=successful_result("public_only"),
                worker_id="worker",
            )
            repo.upsert_feedback(
                details["rating-publication"],
                source_stream="unanswered",
                run_kind="steady",
            )
            repo.enqueue_processing(
                "rating-publication", trigger_source="steady_sync", actor_id="sync"
            )
            rating_publication = repo.claim_processing_job(worker_id="worker")
            self.assertEqual(rating_publication["feedback_id"], "rating-publication")
            repo.settle_budget(rating_publication["processing_key"], actual_cost_usd="0")
            repo.complete_generation(
                rating_publication["processing_key"],
                result=successful_result("rating_only_template"),
                worker_id="worker",
            )
            repo.upsert_feedback(details["seller"], source_stream="unanswered", run_kind="steady")
            repo.enqueue_processing("seller", trigger_source="steady_sync", actor_id="sync")
            seller = repo.claim_processing_job(worker_id="worker")
            self.assertEqual(seller["feedback_id"], "seller")
            repo.settle_budget(seller["processing_key"], actual_cost_usd="0")
            seller_result = successful_result("seller_chat")
            seller_result["final_reply"] = "Здравствуйте. Напишите в чат продавца по коду А1234."
            seller_result["case_code"] = "А1234"
            seller_result["pipeline_result"] = {"review_id": "seller", "review_version": "1", "review_mode": "positive", "primary_issue": None, "positive_signals": ["POS_GENERAL"]}
            repo.complete_generation(
                seller["processing_key"],
                result=seller_result,
                worker_id="worker",
            )
            repo.upsert_feedback(details["audited"], source_stream="unanswered", run_kind="steady")
            repo.enqueue_processing("audited", trigger_source="steady_sync", actor_id="sync")
            audited = repo.claim_processing_job(worker_id="worker")
            self.assertEqual(audited["feedback_id"], "audited")
            repo.mark_provider_call_started(audited["processing_key"], worker_id="worker")
            audited_reply = "Здравствуйте. Спасибо за отзыв. Ваше замечание учтено."
            repo.append_node_audit(
                audited["processing_key"],
                [
                    {"type": "route_guard", "payload": {"final_route": "public_only"}},
                    {
                        "type": "job_complete",
                        "payload": {
                            "outcome": "ready",
                            "model_call_count": 3,
                            "cost": {"total_usd": 0.02},
                            "final_reply": audited_reply,
                        },
                    },
                ],
            )
            repo.settle_budget(audited["processing_key"], actual_cost_usd="0.02")
            repo.record_processing_terminal(
                audited["processing_key"],
                error_code="reservation_missing",
                worker_id="worker",
            )
            repo.upsert_feedback(details["stale"], source_stream="unanswered", run_kind="steady")
            repo.enqueue_processing("stale", trigger_source="steady_sync", actor_id="sync")
            stale = repo.claim_processing_job(worker_id="worker")
            self.assertEqual(stale["feedback_id"], "stale")
            repo.record_processing_terminal(
                stale["processing_key"],
                error_code="stale_content_version",
                worker_id="worker",
            )

            with repo.transaction() as conn:
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state='needs_review',last_error_code='policy_epoch_stale' WHERE processing_key=?",
                    (publication["processing_key"],),
                )
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_publication_jobs SET state='needs_review',last_error_code='policy_epoch_stale' WHERE processing_key=?",
                    (publication["processing_key"],),
                )
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state='needs_review',last_error_code='policy_epoch_stale' WHERE processing_key=?",
                    (rating_publication["processing_key"],),
                )
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_publication_jobs SET state='needs_review',last_error_code='policy_epoch_stale' WHERE processing_key=?",
                    (rating_publication["processing_key"],),
                )

            backup_dir = runtime_dir / "backups" / f"wb_autoanswers_schema_v{SCHEMA_VERSION}"
            backup_dir.mkdir(parents=True)
            with sqlite3.connect(repo.db_path) as source:
                with sqlite3.connect(backup_dir / "verified.sqlite3") as target:
                    source.backup(target)

            items = []
            for feedback_id, detail in details.items():
                items.append(
                    {
                        "feedback_id": feedback_id,
                        "wb_detail_content_hash": sha256_text(canonical_json(content_projection(detail))),
                    }
                )
            manifest = {
                "contract": "wb_autoanswers_t0_manifest_v1",
                "captured_at": "2026-08-01T12:00:00Z",
                "items": items,
            }
            manifest["manifest_sha256"] = _fingerprint(manifest)
            source = FakeSource(details)
            remote, fetched_details = fetch_remote_evidence(source, manifest)
            with _open(runtime_dir, read_only=True) as conn:
                plan = build_plan(
                    conn,
                    runtime_dir=runtime_dir,
                    manifest=manifest,
                    remote=remote,
                )
            self.assertTrue(plan["coverage_confirmed"])
            self.assertEqual(plan["expected_feedback_count"], 6)
            self.assertEqual(plan["action_counts"]["rebind_publication"], 2)
            self.assertEqual(plan["action_counts"]["safe_public_transform"], 1)
            self.assertEqual(plan["action_counts"]["recover_audited_generation"], 1)
            self.assertEqual(plan["action_counts"]["safe_public_recovery"], 1)
            self.assertEqual(plan["action_counts"]["ingest_and_generate"], 1)

            applied = apply_plan(
                runtime_dir,
                manifest=manifest,
                remote=remote,
                details=fetched_details,
                expected_fingerprint=plan["plan_fingerprint"],
                actor="test",
                approval_reference="test-human-gate",
            )
            self.assertEqual(applied["status"], "applied")
            self.assertEqual(applied["wb_posts_by_runner"], 0)
            self.assertEqual(applied["provider_calls_by_runner"], 0)
            replay = apply_plan(
                runtime_dir,
                manifest=manifest,
                remote=remote,
                details=fetched_details,
                expected_fingerprint=plan["plan_fingerprint"],
                actor="test",
                approval_reference="test-human-gate",
            )
            self.assertTrue(replay["idempotent"])

            self.assertEqual(repo.settings().policy_version, DEFAULT_POLICY_VERSION)
            seller_stored = repo.get_feedback("seller")
            self.assertEqual(seller_stored["route"], "seller_chat")
            self.assertEqual(seller_stored["generated_reply"], seller_result["final_reply"])
            self.assertEqual(seller_stored["ai_jobs"][0]["state"], "needs_review")
            self.assertEqual(len(seller_stored["publications"]), 0)
            audited_stored = repo.get_feedback("audited")
            self.assertEqual(audited_stored["generated_reply"], audited_reply)
            self.assertEqual(len(audited_stored["publications"]), 0)
            self.assertEqual(audited_stored["ai_jobs"][0]["state"], "needs_review")
            self.assertIn("recovered_decision_requires_review", json.loads(audited_stored["ai_jobs"][0]["review_reasons_json"]))
            rating_stored = repo.get_feedback("rating-publication")["ai_jobs"][0]
            self.assertEqual(rating_stored["final_route"], "public_only")
            rating_result = json.loads(rating_stored["result_json"])
            self.assertEqual(rating_result["final_route"], "public_only")
            self.assertEqual(
                rating_result["server_policy_rebind"]["source_route"],
                "rating_only_template",
            )
            stale_stored = repo.get_feedback("stale")["ai_jobs"][0]
            self.assertEqual(stale_stored["state"], "queued")
            self.assertEqual(stale_stored["processing_kind"], "safe_public_template")
            missing_stored = repo.get_feedback("missing")["ai_jobs"][0]
            self.assertEqual(missing_stored["processing_kind"], "rating_only_template")

            answered_details = {
                feedback_id: {**detail, "answer": {"text": f"Ответ {feedback_id}"}}
                for feedback_id, detail in details.items()
            }
            answered_source = FakeSource(answered_details, unanswered=[])
            answered_remote, answer_payloads = fetch_remote_evidence(answered_source, manifest)
            database_before = repo.db_path.read_bytes()
            pending = reconcile_readback(
                runtime_dir,
                manifest=manifest,
                remote=answered_remote,
                details=answer_payloads,
                actor="test",
            )
            self.assertEqual(pending["status"], "pending")
            self.assertTrue(pending["read_only"])
            self.assertEqual(repo.db_path.read_bytes(), database_before)

            # Ordinary publication detail GETs (or an explicitly authorized
            # target sync) persist external answers; query-only readback never
            # manufactures that DB/API reconciliation evidence.
            for detail in answer_payloads.values():
                repo.upsert_feedback(
                    detail,
                    source_stream="publication_detail_readback",
                    run_kind="detail_readback",
                )
            database_before = repo.db_path.read_bytes()
            readback = reconcile_readback(
                runtime_dir,
                manifest=manifest,
                remote=answered_remote,
                details=answer_payloads,
                actor="test",
            )
            self.assertEqual(readback["status"], "reconciled")
            self.assertTrue(readback["full_unanswered_zero"])
            self.assertEqual(readback["t0_answered_detail_get"], 6)
            self.assertFalse(any(readback["local_zero_tail"].values()))
            self.assertEqual(repo.db_path.read_bytes(), database_before)

    def test_capture_and_plan_fail_closed_on_remote_inventory_drift(self) -> None:
        details = {name: feedback(name, text=f"Отзыв {name}") for name in ("a", "b")}
        manifest = capture_t0_manifest(FakeSource(details))
        self.assertEqual(manifest["contract"], "wb_autoanswers_t0_manifest_v1")
        self.assertEqual(len(manifest["items"]), 2)
        self.assertEqual(
            manifest["manifest_sha256"],
            _fingerprint({key: value for key, value in manifest.items() if key != "manifest_sha256"}),
        )
        with self.assertRaisesRegex(RuntimeError, "count changed"):
            capture_t0_manifest(FakeSource(details, count_override=3))

        with TemporaryDirectory() as directory:
            runtime_dir = Path(directory)
            repo = AutoanswersRepository(runtime_dir=runtime_dir, env={})
            repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
            backup_dir = runtime_dir / "backups" / f"wb_autoanswers_schema_v{SCHEMA_VERSION}"
            backup_dir.mkdir(parents=True)
            with sqlite3.connect(repo.db_path) as source:
                with sqlite3.connect(backup_dir / "verified.sqlite3") as target:
                    source.backup(target)
            remote, _ = fetch_remote_evidence(
                FakeSource(details, count_override=3), manifest
            )
            with _open(runtime_dir, read_only=True) as conn:
                plan = build_plan(
                    conn,
                    runtime_dir=runtime_dir,
                    manifest=manifest,
                    remote=remote,
                )
            self.assertFalse(plan["coverage_confirmed"])

    def test_completed_node_evidence_does_not_mix_invocations_and_recovery_is_atomic(self) -> None:
        with TemporaryDirectory() as directory:
            repo = AutoanswersRepository(runtime_dir=Path(directory), env={})
            repo.update_settings(master_enabled=True, mode="auto_all", actor_id="admin")
            detail = feedback("audited-atomic", text="Нужен ответ")
            repo.upsert_feedback(detail, source_stream="unanswered", run_kind="steady")
            job = repo.enqueue_processing(
                "audited-atomic", trigger_source="steady_sync", actor_id="sync"
            )
            repo.claim_processing_job(worker_id="worker")
            reply = "Здравствуйте. Спасибо за отзыв. Ваше замечание учтено."
            repo.append_node_audit(
                job["processing_key"],
                [
                    {"type": "route_guard", "payload": {"final_route": "public_only"}},
                    {
                        "type": "job_complete",
                        "payload": {
                            "outcome": "ready",
                            "model_call_count": 3,
                            "final_reply": reply,
                        },
                    },
                ],
            )
            repo.append_node_audit(
                job["processing_key"],
                [{"type": "route_guard", "payload": {"final_route": "seller_chat"}}],
            )
            repo.record_processing_terminal(
                job["processing_key"], error_code="reservation_missing", worker_id="worker"
            )
            recovered = repo.recover_completed_node_result(
                job["processing_key"], actor_id="recovery"
            )
            self.assertIsNotNone(recovered)
            self.assertEqual(recovered["state"], "needs_review")
            self.assertEqual(json.loads(recovered["review_reasons_json"]), ["recovered_decision_requires_review"])
            self.assertEqual(recovered["final_route"], "public_only")
            self.assertEqual(recovered["final_reply"], reply)
            self.assertEqual(len(repo.get_feedback("audited-atomic")["publications"]), 0)
            self.assertIsNone(repo.claim_publication_job(worker_id="publisher"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
