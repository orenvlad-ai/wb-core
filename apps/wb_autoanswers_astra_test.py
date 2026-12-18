"""Offline upgrade and paid-boundary regression tests for the WB server bot."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from apps.wb_autoanswers_runtime_test import MutableClock, feedback, successful_result
from packages.application.wb_autoanswers_node_bridge import NodeBoundaryError, _live_provider_failure
from packages.application.wb_autoanswers_runtime import (
    AutoanswersRepository, DEFAULT_POLICY_VERSION, LEGACY_OWNER_V5, OWNER_DECISION_REVISION, iso_utc,
)
from packages.application.wb_autoanswers_worker import AutoanswersProcessingWorker


class AstraTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.clock = MutableClock()
        self.repo = AutoanswersRepository(runtime_dir=Path(folder.name), now_factory=self.clock, env={})
        self.repo.update_settings(master_enabled=True, mode="auto_all", hourly_cap_usd="5",
                                  daily_cap_usd="25", monthly_cap_usd="500", actor_id="admin")

    def enqueue(self, name):
        item = feedback(name, text="Треснуло на третий день использования")
        item["photoLinks"] = []
        self.repo.upsert_feedback(item, source_stream="unanswered", run_kind="steady")
        return self.repo.enqueue_processing(name, trigger_source="steady_sync", actor_id="sync")["processing_key"]

    def approve(self, name):
        key = self.enqueue(name)
        self.repo.claim_processing_job(worker_id="a")
        self.repo.settle_budget(key, actual_cost_usd=".10")
        self.repo.complete_generation(key, result=successful_result("wb_return"), worker_id="a")
        return key

    def test_upgrade_does_not_send_old_return_or_change_mode_limits_or_history(self):
        key = self.approve("legacy")
        before = self.repo.settings()
        with self.repo.transaction() as db:
            db.execute("DELETE FROM sheet_vitrina_v1_wb_autoanswers_schema_migrations WHERE version=12")
            db.execute("""UPDATE sheet_vitrina_v1_wb_autoanswers_settings SET
                        policy_version=?,max_reservation_per_review_usd='0.10'""", (LEGACY_OWNER_V5,))
            db.execute("""UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET policy_version=?,
                        result_json='{}' WHERE processing_key=?""", (LEGACY_OWNER_V5, key))
        self.repo.ensure_schema()
        self.repo.ensure_schema()
        after = self.repo.settings()
        self.assertEqual(after.policy_version, DEFAULT_POLICY_VERSION)
        self.assertEqual(after.max_reservation_per_review_usd, 2)
        for field in ("master_enabled", "mode", "policy_epoch", "enable_epoch", "hourly_cap_usd",
                      "daily_cap_usd", "monthly_cap_usd"):
            self.assertEqual(getattr(before, field), getattr(after, field))
        self.assertIsNone(self.repo.claim_publication_job(worker_id="p"))
        record = self.repo.get_feedback("legacy")
        self.assertEqual(record["publications"][0]["last_error_code"], "owner_final_validation_invalid")
        self.assertEqual(record["ai_jobs"][0]["state"], "needs_review")
        with closing(self.repo._connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sheet_vitrina_v1_wb_publication_attempts").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM sheet_vitrina_v1_wb_autoanswers_audit_events "
                                        "WHERE event_type='owner_policy_v6_activated'").fetchone()[0], 1)

    def test_normalization_equivalent_text_cannot_bypass_final_verification(self):
        key = self.approve("altered")
        with self.repo.transaction() as db:
            db.execute("""UPDATE sheet_vitrina_v1_wb_publication_jobs SET exact_reply=replace(exact_reply,' ','  ')
                        WHERE processing_key=?""", (key,))
        self.assertIsNone(self.repo.claim_publication_job(worker_id="p"))
        record = self.repo.get_feedback("altered")
        self.assertEqual(record["publications"][0]["last_error_code"], "owner_final_validation_invalid")

    def run_error(self, code, uncertain=False, diagnostics=None):
        bridge, media = Mock(), Mock()
        media.process.return_value = {"media_uncertain": False}
        def provider(**kwargs):
            self.assertEqual(kwargs["reservation_usd"], 2)
            self.repo.update_settings(hourly_cap_usd=".50", actor_id="admin")
            raise NodeBoundaryError("fixture", code=code, partial_cost_usd=.04, partial_role_calls=1,
                                    provider_cost_uncertain=uncertain, diagnostics=diagnostics)
        bridge.run.side_effect = provider
        return AutoanswersProcessingWorker(repository=self.repo, worker_id="a", bridge=bridge, media_processor=media).run_once()

    def test_partial_failure_uses_original_reservation_after_limit_change(self):
        key = self.enqueue("partial")
        code, uncertain = _live_provider_failure("OPENAI_RESPONSE_INVALID", "missing usage")
        self.assertTrue(uncertain)
        self.assertEqual(self.run_error(code, uncertain)["state"], "retryable_error")
        with closing(self.repo._connect()) as db:
            hold = db.execute("SELECT upper_bound_usd FROM sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts "
                              "WHERE processing_key=?", (key,)).fetchone()
            self.assertEqual(float(hold[0]), 2)
            self.assertEqual(float(db.execute("SELECT actual_cost_usd FROM sheet_vitrina_v1_wb_autoanswers_failed_cost_events "
                                              "WHERE processing_key=?", (key,)).fetchone()[0]), .04)

    def test_review_journal_keeps_bounded_codes_without_provider_or_buyer_text(self):
        key = self.enqueue("diagnostics")
        checks = [{"status": "rewrite", "violations": ["ISSUE_OMITTED", "hidden text"],
                   "guards": ["CTA_MISMATCH", None, {}], "description": "hidden text"}] * 4
        self.run_error("OWNER_PIPELINE_INVALID", diagnostics={
            "stage": "fallback_selection", "decision": OWNER_DECISION_REVISION, "cause": "NO_APPROVED_FALLBACK",
            "checks": checks, "prompt": "hidden text"})
        with closing(self.repo._connect()) as db:
            payload = db.execute("SELECT details_json FROM sheet_vitrina_v1_wb_autoanswers_audit_events "
                                 "WHERE aggregate_id=? AND event_type='processing_needs_review'", (key,)).fetchone()[0]
        self.assertNotIn("hidden text", payload)
        self.assertEqual(json.loads(payload)["owner_failure"], {
            "stage": "fallback_selection", "decision": OWNER_DECISION_REVISION, "cause": "NO_APPROVED_FALLBACK",
            "checks": [{"status": "rewrite", "guards": ["CTA_MISMATCH"], "violations": ["ISSUE_OMITTED"]}] * 3,
        })

    def test_no_technical_recovery_for_semantic_refusal(self):
        self.enqueue("conflict")
        self.assertEqual(self.run_error("OWNER_PIPELINE_INVALID")["state"], "needs_review")
        self.repo.save_sync_cursor("wb_feedback_full_unanswered_inventory", cursor={
            "completed_at": iso_utc(self.clock()), "coverage_confirmed": True, "remote_count_at_start": 1, "remote_count_at_end": 1, "feedback_ids": ["conflict"]}, successful=True)
        self.repo.recover_unanswered_inventory(actor_id="recovery")
        row = self.repo.get_feedback("conflict")
        self.assertEqual(row["publications"], [])
        self.assertEqual(row["ai_jobs"][0]["state"], "needs_review")
        self.assertIsNone(self.repo.claim_processing_job(worker_id="bg"))


if __name__ == "__main__":
    unittest.main()
