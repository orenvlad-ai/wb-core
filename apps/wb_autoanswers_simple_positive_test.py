"""Closed-list positive processing and final write fence regressions."""
from contextlib import closing
import itertools
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from apps import wb_autoanswers_runtime_test as fixtures
from packages.application.wb_autoanswers_runtime import AutoanswersRepository, AutoanswersRuntimeError, content_projection, content_version_hash
from packages.application.wb_autoanswers_simple_positive import PHRASES, TAG_FACTS, select_template
from packages.application.wb_autoanswers_worker import AutoanswersProcessingWorker


def row(text="", tags=None, **extra):
    raw = fixtures.RuntimeTest.classified_feedback("positive", text=text, tags=tags)
    raw.update(extra)
    return raw


def selected(raw, **extra):
    feedback = dict(feedback_id=raw["id"], content_version=1, content_version_hash=content_version_hash(raw),
                    content_json=json.dumps(content_projection(raw)), raw_json=json.dumps(raw), rating=raw["productValuation"], has_photo=0, has_video=0)
    feedback.update(extra)
    return select_template(feedback=feedback)


class SimplePositiveTest(unittest.TestCase):
    def test_december_praise_requires_a_complete_safe_phrase(self):
        for text in ("Топ", "Супер 👍", "Всё отлично", "Превосходно 👍", "Хорошее стекло",
                     "Отличное качество", "Шикарное стекло", "Стекло просто супер 👍",
                     "Клеить очень удобно", "Наклеивается легко и быстро"):
            with self.subTest(text=text):
                self.assertIsNotNone(selected(row(text)))
                self.assertIsNone(selected(row(text + ", но остался пузырь")))
                self.assertIsNone(selected(row(text, cons="не подошло")))
                self.assertIsNone(selected(row(text, productValuation=4)))
                self.assertIsNone(selected(row(text, photoLinks=[{}])))
        self.assertIn("простоту установки", selected(row("Клеить очень удобно"))["reply"])

    def test_all_tag_combinations_and_phrases(self):
        for count in range(4):
            for tags in itertools.combinations(TAG_FACTS, count):
                for text in ("", *PHRASES):
                    with self.subTest(tags=tags, text=text):
                        result = selected(row(text, list(tags)))
                        if not text and not tags:
                            self.assertIsNone(result)
                            continue
                        self.assertTrue(result["reply"].startswith("Здравствуйте."))
                        self.assertEqual(result, selected(row(text, list(tags))))
                        self.assertNotIn("чат", result["reply"])
                        self.assertEqual(len(result["signature"]), 64)

    def test_full_match_and_unsafe_surfaces(self):
        for raw in (
            row("Быстро трескается стекло."), row("Отличное стекло, но треснуло"),
            row("Не отличное стекло"), row("Отличное стекло?"), row("Отличное стекло", ["брак"]),
            row("Отличное стекло", pros="хорошее"), row("Отличное стекло", cons="трещина"),
            row("Отличное стекло", photoLinks=[{}]), row("Отличное стекло", video={"unknown": True}),
            row("Отличное стекло", attachments=[{}]), row("Отличное стекло", photoLinks=""),
            row("Отличное стекло", fileLinks=[{}]), row("Отличное стекло", tags=[{}]),
            row("Отличное стекло", productValuation=4),
        ):
            with self.subTest(raw=raw): self.assertIsNone(selected(raw))
        self.assertIsNotNone(selected(row("Отличное стекло", bables=None)))
        unknown = row("Отличное стекло")
        del unknown["video"]
        self.assertIsNone(selected(unknown))
        self.assertIsNone(selected(row("Отличное стекло"), has_photo=1))
        self.assertIsNone(selected(row("Отличное стекло"), has_video=1))
        self.assertIsNotNone(selected(row("  ОТЛИЧНОЕ   стекло👍  ")))

    def test_fact_deduplication(self):
        reply = selected(row("Хорошее стекло, легко клеется", ["хорошее качество", "удобно пользоваться", "внешний вид"]))["reply"]
        for fact in ("качество стекла", "простоту установки", "удобство использования", "внешний вид"):
            self.assertEqual(reply.count(fact), 1)

    def test_legacy_unstarted_automatic_job_is_selected_before_reservation(self):
        with TemporaryDirectory() as directory:
            repo = AutoanswersRepository(runtime_dir=Path(directory), now_factory=fixtures.MutableClock(), env={})
            repo.update_settings(master_enabled=True, mode="auto_safe", actor_id="test")
            repo.upsert_feedback(row("Отличное стекло"), source_stream="unanswered", run_kind="steady")
            job = repo.enqueue_processing("positive", trigger_source="t0_backlog_recovery", actor_id="test")
            with repo.transaction() as conn:
                conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET processing_kind='frozen_ai',result_json=NULL WHERE processing_key=?", (job["processing_key"],))
            bridge, media = Mock(), Mock()
            worker = AutoanswersProcessingWorker(repository=repo, bridge=bridge, media_processor=media, worker_id="w")
            self.assertEqual(worker.run_once()["model_calls"], 0)
            bridge.run.assert_not_called(); media.process.assert_not_called()
            with repo.transaction() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswers_audit_events WHERE event_type='simple_positive_selected_before_reservation'").fetchone()[0], 1)
                processing = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?", (job["processing_key"],)).fetchone()
                publication = dict(processing_key=job["processing_key"], feedback_id="positive", content_version=1,
                                   content_version_hash=processing["content_version_hash"], exact_reply=processing["final_reply"],
                                   normalized_reply_sha256=processing["final_reply_sha256"], policy_epoch=processing["policy_epoch"], request_source="automatic")
                repo._assert_publication_invariants(conn, publication)
                parsed = json.loads(processing["result_json"])
                parsed["pipeline_result"] = {}  # even loss of every marker cannot skip the final guard
                conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET result_json=? WHERE processing_key=?", (json.dumps(parsed), job["processing_key"]))
                with self.assertRaisesRegex(AutoanswersRuntimeError, "simple positive final validation"):
                    repo._assert_publication_invariants(conn, publication)

    def test_claim_does_not_convert_manual_attempted_or_unknown_jobs(self):
        for field, value in (("manual_started", 1), ("attempts", 1), ("started_at", "2026-07-20T11:00:00Z"), ("result_json", '{"unknown":true}')):
            with self.subTest(field=field), TemporaryDirectory() as directory:
                repo = AutoanswersRepository(runtime_dir=Path(directory), now_factory=fixtures.MutableClock(), env={})
                repo.update_settings(master_enabled=True, mode="auto_safe", actor_id="test")
                repo.upsert_feedback(row("Отличное стекло"), source_stream="unanswered", run_kind="steady")
                job = repo.enqueue_processing("positive", trigger_source="t0_backlog_recovery", actor_id="test")
                with repo.transaction() as conn:
                    conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET processing_kind='frozen_ai',result_json=NULL WHERE processing_key=?", (job["processing_key"],))
                    conn.execute(f"UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET {field}=? WHERE processing_key=?", (value, job["processing_key"]))
                claimed = repo.claim_processing_job(worker_id="w")
                if claimed:
                    self.assertEqual(claimed["processing_kind"], "frozen_ai")
                with closing(repo._connect()) as conn:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswers_audit_events WHERE event_type='simple_positive_selected_before_reservation'").fetchone()[0], 0)

    def test_worker_no_node_media_or_reservation_and_exact_fence(self):
        with TemporaryDirectory() as directory:
            repo = AutoanswersRepository(runtime_dir=Path(directory), now_factory=fixtures.MutableClock(), env={})
            repo.update_settings(master_enabled=True, mode="auto_safe", actor_id="test")
            repo.upsert_feedback(row("Отличное стекло"), source_stream="unanswered", run_kind="steady")
            repo.save_sync_cursor("wb_feedback_full_unanswered_inventory", cursor={"coverage_confirmed": True, "completed_at": "2026-07-20T12:00:00Z", "remote_count_at_start": 1, "remote_count_at_end": 1, "feedback_ids": ["positive"]})
            admitted = repo.recover_unanswered_inventory(actor_id="test")
            self.assertEqual(admitted["admitted"], 1)
            with closing(repo._connect()) as conn:
                job = dict(conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE feedback_id='positive'").fetchone())
            self.assertEqual(job["trigger_source"], "unanswered_inventory_recovery")
            bridge, media = Mock(), Mock()
            worker = AutoanswersProcessingWorker(repository=repo, bridge=bridge, media_processor=media, worker_id="w")
            result = worker.run_once()
            self.assertEqual(result["model_calls"], 0)
            bridge.run.assert_not_called(); media.process.assert_not_called()
            with closing(repo._connect()) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations").fetchone()[0], 0)
                processing = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?", (job["processing_key"],)).fetchone()
                feedback = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id='positive'").fetchone()
                publication = dict(processing_key=job["processing_key"], feedback_id="positive", content_version=1,
                                   content_version_hash=feedback["content_version_hash"], exact_reply=processing["final_reply"],
                                   normalized_reply_sha256=processing["final_reply_sha256"], policy_epoch=processing["policy_epoch"], request_source="automatic")
                repo._assert_publication_invariants(conn, publication)
                tampered = dict(publication, exact_reply="Здравствуйте. Чужой ответ.")
                from packages.application.wb_autoanswers_runtime import final_reply_hash
                tampered["normalized_reply_sha256"] = final_reply_hash(tampered["exact_reply"])
                with self.assertRaisesRegex(AutoanswersRuntimeError, "simple positive final validation"):
                    repo._assert_publication_invariants(conn, tampered)
                conn.execute("INSERT INTO sheet_vitrina_v1_wb_feedback_media(feedback_id, content_version, kind, ordinal, fetch_status, updated_at) VALUES('positive',1,'photo',0,'pending','2026-07-20')")
                with self.assertRaisesRegex(AutoanswersRuntimeError, "simple positive final validation"):
                    repo._assert_publication_invariants(conn, publication)
                conn.execute("DELETE FROM sheet_vitrina_v1_wb_feedback_media WHERE feedback_id='positive'")
                parsed = json.loads(processing["result_json"])
                parsed["pipeline_result"]["simple_positive_signature"] = "wrong"
                conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET result_json=? WHERE processing_key=?", (json.dumps(parsed), job["processing_key"]))
                with self.assertRaisesRegex(AutoanswersRuntimeError, "simple positive final validation"):
                    repo._assert_publication_invariants(conn, publication)


if __name__ == "__main__": unittest.main()
