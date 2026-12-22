"""End-to-end local complaint selection with synthetic reviews. No seller or OpenAI I/O."""
import base64
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.sync_api import sync_playwright
from apps import seller_portal_feedbacks_complaint_submit as submit
from apps import seller_portal_feedbacks_complaints_scout as scout
from apps.seller_portal_feedbacks_complaint_dry_run_plan_smoke import launch_complaint_test_browser
from apps.seller_portal_feedbacks_complaints_status_sync import _apply_status_updates
from apps.seller_portal_feedbacks_complaints_status_sync_smoke import _record
from apps.sheet_vitrina_v1_feedbacks_auto_complaints_smoke import FakeFeedbacksBlock, _row
from packages.adapters.openai_feedbacks_ai import OpenAiFeedbacksAnalysisProvider
from packages.application import feedback_complaints_policy as policy
from packages.application import sheet_vitrina_v1_feedbacks_ai as ai
from packages.application import sheet_vitrina_v1_feedbacks_complaints as complaints
from packages.application.sheet_vitrina_v1_feedbacks import (
    SheetVitrinaV1FeedbacksBlock, SheetVitrinaV1FeedbacksError, _normalize_feedback_row, read_complaint_window,
)
from packages.adapters.wb_feedbacks import WbFeedbacksHttpStatusError, WbFeedbacksTransportError, _extract_feedback_rows
from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import _attempt_counters
from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import SheetVitrinaV1FeedbacksAutoComplaintsBlock

NOW = datetime(2026, 5, 8, 8, tzinfo=timezone.utc)
MODEL = "gpt-6.3-astra"


def feedback(identity, **kw):
    return {**_row(identity, "2026-05-08T06:01:00Z", 1), "text": "На куртке разошёлся шов", **kw}


class Provider:
    def __init__(self):
        self.batches = []

    def list_models(self):
        return [MODEL, "gpt-5.5"]

    def analyze_batch(self, *, prompt, model, rows, schema):
        assert model == MODEL and schema == ai.analysis_json_schema(visual=any(r.get("_images") for r in rows))
        self.batches.append(rows)
        results = []
        for row in rows:
            assert "answer_text" not in row and "initial_fit" not in row
            key = row["feedback_id"]
            quote = "посторонняя цитата" if key == "invented" else row["text"]
            result = dict(feedback_id=key, send=key != "negative", quote=quote, category="not_about_product",
                          reason=f'Просим сверить «{quote}» с названием товара.')
            if row.get("_images"):
                result.update(visual="Посторонний предмет", category="unrelated_media",
                              reason="На фото посторонний предмет. Просим проверить вложение.")
            results.append(result)
        return list(reversed(results)), {"model": MODEL}


class Complaints(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.provider = Provider()
        self.ai = ai.SheetVitrinaV1FeedbacksAiBlock(runtime_dir=self.root, provider=self.provider,
            min_analyze_interval_seconds=0)
        self.ai.save_prompt({"prompt": ai.STARTER_PROMPT, "model": MODEL})
        self.source = FakeFeedbacksBlock([])
        self.complaints = complaints.SheetVitrinaV1FeedbacksComplaintsBlock(runtime_dir=self.root)
        self.block = SheetVitrinaV1FeedbacksAutoComplaintsBlock(runtime_dir=self.root, feedbacks_block=self.source,
            feedbacks_ai_block=self.ai, complaints_block=self.complaints, now_factory=lambda: NOW, sleep_fn=lambda _: None)

    def test_model_and_read_only_preset(self):
        provider = OpenAiFeedbacksAnalysisProvider()
        payload = provider._build_payload(model=MODEL, rows=[], prompt="test", schema=ai.analysis_json_schema(), include_temperature=True)
        self.assertEqual(payload["reasoning"], {"effort": "medium"})
        self.assertNotIn("temperature", payload)
        self.assertFalse(payload["store"])
        store = self.ai.prompt_store
        original = json.dumps(dict(updated_at=ai.LEGACY_PRESET_DATE, model="gpt-5.5", prompt="legacy"))
        store.path.write_text(original)
        with patch.object(ai, "LEGACY_PRESET_SHA256", policy.prompt_key("legacy")):
            before = self.ai.get_prompt()
            self.assertEqual((before["model"], before["prompt"]), (MODEL, ai.STARTER_PROMPT))
            self.assertEqual(store.path.read_text(), original)
            self.ai.save_prompt({"prompt": "legacy", "model": "gpt-5.5"})
            self.assertEqual(store.read().model, "gpt-5.5")
            self.assertFalse(store.read().upgraded)

    def test_binary_decision_and_negative_cache(self):
        rows = [feedback("yes"), feedback("negative"), feedback("invented"),
                feedback("superseded", has_newer_feedback=True), feedback("excluded", excluded_from_rating=True),
                feedback("tags", text="", review_tags=["Плохое качество"]), feedback("outside", product_valuation=4)]
        counts = Counter()
        results = self.block._analyze_rows(rows, counts)
        self.assertEqual([r["feedback_id"] for r in results], ["yes"])
        self.assertEqual(len(self.provider.batches), 1)
        self.assertEqual(counts, dict(unverified_quote=1, already_excluded_from_rating=1, superseded_feedback=1,
                                      tags_only=1, rating_out_of_scope=1, no_violation=1))
        self.block._analyze_rows([rows[1]], counts)
        self.assertEqual(len(self.provider.batches), 1)
        self.assertEqual(counts["unchanged_negative"], 1)
        self.block._analyze_rows([dict(rows[1], pros="уточнение")], counts)
        self.ai.save_prompt({"prompt": "custom", "model": MODEL})
        self.block._analyze_rows([rows[1]], counts)
        self.assertEqual(len(self.provider.batches), 3)
        frozen = {"ai_by_id": {"yes": results[0]}}
        self.assertFalse(policy.validate_selection(frozen, dict(rows[0], answer_text="Спасибо")))
        for changes in (dict(text="Товар"), dict(nm_id=1), dict(excluded_from_rating=True), dict(review_tags=["Брак"])):
            self.assertTrue(policy.validate_selection(frozen, dict(rows[0], **changes)))
        for changes in (dict(policy="wb-complaints-v4"), dict(complaint_fit="review"), dict(reason="Не подавать жалобу"),
                        dict(category_label="Другая причина"), dict(reason="Номер для связи +79991234567")):
            self.assertTrue(policy.validate_selection({"ai_by_id":{"yes":dict(results[0], **changes)}}, rows[0]))

    def test_all_selected_and_manual_contract(self):
        self.source.rows = [feedback(str(i), product_valuation=1+i%3) for i in range(24)]
        requests = []
        def fake_submit(payload):
            ids = payload["feedback_ids"]
            requests.append(payload)
            return {"aggregate": {"submitted_count": len(ids)}, "rows": [
                {"feedback_id": key, "submitted": True, "submit_clicked": True} for key in ids]}
        self.complaints.submit_runner = fake_submit
        self.block.store.save_schedules([{"id":"daily", "enabled":True, "hard_cap_per_run": 5}])
        schedule = self.block.store.read()["schedules"][0]
        self.block._start_run(schedule, trigger_source="scheduled", due_at=NOW, async_run=False)
        run = self.block.list_runs()["runs"][0]
        self.assertEqual(run["submitted_count"], 24, run)
        self.assertEqual(requests[0]["feedback_ids"], [str(i) for i in range(24)])
        self.assertEqual(requests[0]["stars"], [1,2,3])
        self.assertEqual(requests[0]["max_submit"], 24)
        self.assertFalse(run["hard_cap_reached"])
        frozen = complaints.dispatch.ComplaintDispatch(self.root).selection(requests[0]["run_id"])
        self.assertEqual(complaints._validate_submit_selected_payload(requests[0], frozen=frozen)["max_submit"],24)
        for changed in (dict(stars=[1,2,3,4]), dict(max_submit=25), dict(feedback_ids=["unselected"])):
            with self.assertRaises(ValueError):
                complaints._validate_submit_selected_payload(dict(requests[0], **changed), frozen=frozen)
        with self.assertRaises(ValueError):
            complaints._validate_submit_selected_payload(requests[0])

    def test_large_selected_window_uses_durable_operation(self):
        ids = [f"generated-review-{i:05d}" for i in range(700)]
        self.source.rows = [feedback(k, text="Комментарий покупателя " * 4) for k in ids]
        def accept(payload):
            frozen = complaints.dispatch.ComplaintDispatch(self.root).selection(payload["run_id"])
            checked = complaints._validate_submit_selected_payload(payload, frozen=frozen)
            self.assertEqual(checked["feedback_ids"], ids)
            self.assertEqual(checked["max_submit"], len(ids))
            return {"aggregate": {"submitted_count": len(ids)}, "rows": [
                {"feedback_id": key, "submitted": True, "submit_clicked": True} for key in ids]}
        self.complaints.submit_runner = accept
        self.block.store.save_schedules([{"id":"daily", "enabled":True}])
        self.block._start_run(self.block.store.read()["schedules"][0], trigger_source="scheduled",
                              due_at=NOW, async_run=False)
        run = self.block.list_runs()["runs"][0]
        self.assertEqual(run["submitted_count"], len(ids), run.get("sanitized_error_message"))

    def test_old_job_without_an_accepted_version_is_not_expanded(self):
        with patch.object(self.block.store, "update_run", side_effect=lambda k,v:v):
            for source in ({}, {"dispatch_schedule":{"selection_policy":"wb-complaints-v4"}}):
                result = self.block._run_locked("legacy", {}, source, hard_cap=5, storage_state_path="")
                self.assertEqual(result["blocker_reason"], "old_complaint_policy")
        self.assertFalse(self.source.calls)

    def test_evidence_required_and_related_context(self):
        rows = [feedback("negative", nm_id=1, order_status="buyout", _order_time="first"),
                feedback("also", nm_id=2, order_status="buyout", _order_time="second"),
                feedback("distant", nm_id=3, created_at="2026-05-08T06:03:02Z")]
        self.block._analyze_rows(rows[:1], Counter())
        result = self.block._analyze_rows(rows, Counter())
        self.assertEqual(len(result),2)
        seen = self.provider.batches[-1]
        self.assertEqual(len(seen),3)  # new cross-card context invalidates cached rejection
        self.assertEqual(seen[0]["same_text_on_other_cards"][0]["nm_id"],2)
        self.assertFalse(seen[0]["same_text_on_other_cards"][0]["same_order_time"])
        self.assertFalse(seen[2]["same_text_on_other_cards"])
        self.assertTrue(all("_order_time" not in row for row in seen))
        with self.assertRaisesRegex(Exception, "invalid binary"):
            ai._validated_results([{"feedback_id":"yes","send":"false"}],expected_rows=[feedback("yes")])

    def test_media_only_review_and_fresh_attachment_binding(self):
        link = "https://mow-feedback-uuid-01-cdn-01.geobasket.ru/a.webp"
        original = {"id":"photo","productValuation":1,"photoLinks":[{"fullSize":link}],
                    "excludedFromRating":{"isExcluded":False},"productDetails":{"nmId":123}}
        row = _normalize_feedback_row(original, complaint_input=True)
        public = _normalize_feedback_row(original)
        self.assertNotIn("geobasket",json.dumps(public))
        from packages.adapters import wb_feedbacks_media as media
        image = base64.b64decode("UklGRhoAAABXRUJQVlA4TA4AAAAvAUAAAAcQEf0PRET/Aw==")
        with patch.object(media, "_read", return_value=image):
            chosen = self.block._analyze_rows([row], Counter())
        self.assertEqual(len(chosen),1)
        self.assertNotIn("image_url",json.dumps(chosen))
        self.assertNotIn(link,json.dumps(chosen))
        self.assertEqual(chosen[0]["category"],"unrelated_media")
        for category in ("threats_insults", "profanity", "spam_ad_text", "other"):
            unsupported = dict(chosen[0], category=category, category_label=policy.CATEGORY_LABELS[category],
                               reason="Здесь содержатся угрозы продавцу, просим проверить отзыв.")
            self.assertEqual(policy.decision_blocker(row, unsupported), "unverified_quote")
        snap = {"ai_by_id":{"photo":chosen[0]}}
        self.assertEqual(policy.validate_selection(snap,public),"")
        changed = _normalize_feedback_row(dict(original,photoLinks=[{"fullSize":link+"2.webp"}]))
        self.assertEqual(policy.validate_selection(snap,changed),"complaint_selection_stale")
        record = dict(chosen[0], visual="")
        self.assertTrue(policy.decision_blocker(row,record))
        # Requests to the operator API cannot supply images or initiate URL fetching.
        self.ai.analyze({"rows":[dict(public, text="На куртке разошёлся шов", _images=["untrusted"], _wb_media=link)]})
        self.assertNotIn("_images", self.provider.batches[-1][0])

    def test_unsupported_media_isolated_and_bounded(self):
        from packages.adapters import wb_feedbacks_media as media
        row = _normalize_feedback_row({"id":"bad","productValuation":2, "text":"Чужой товар",
            "photoLinks":[{"fullSize":"https://example.invalid/a.webp"}]}, complaint_input=True)
        counts = Counter()
        with patch.object(media.request,"build_opener",side_effect=AssertionError("untrusted domain")):
            chosen = self.block._analyze_rows([row,feedback("valid")],counts)
        self.assertEqual(counts["media_unavailable"],1)
        self.assertEqual([r["feedback_id"] for r in chosen],["valid"])
        with patch.object(media, "_read",return_value=b"#EXTM3U\n#EXT-X-KEY:METHOD=AES-128\nseg.ts\n#EXT-X-ENDLIST"):
            with self.assertRaises(media.MediaUnavailable):
                media._frames("https://videofeedback09.wbbasket.ru/a.m3u8", 42)

    def test_partial_media_failure_does_not_advance_success(self):
        from packages.adapters import wb_feedbacks_media as media, openai_feedbacks_ai as provider
        from packages.application import sheet_vitrina_v1_feedbacks_auto_complaints as auto
        row = feedback("image", photo_count=1, media_key="key")
        self.block.store.save_schedules([{"id":"daily", "enabled":True}])
        sent = []
        def submit_batch(payload):
            sent.extend(payload["feedback_ids"])
            return {"aggregate":{"submitted_count":1}, "rows":[{"feedback_id":"ok","submitted":True}]}
        self.complaints.submit_runner = submit_batch
        self.source.rows = [row]
        self.block._start_run(self.block.store.read()["schedules"][0], trigger_source="scheduled",
                              due_at=NOW, async_run=False)
        first = self.block.list_runs()["runs"][0]
        self.assertEqual(first["blocker_reason"], "media_unavailable")
        self.assertFalse(self.block.store.read()["schedules"][0]["last_success_at"])
        self.assertFalse(sent)
        # A different failure between two media reads must not erase the
        # original lower bound before the very first success.
        self.block.now_factory = lambda: NOW + timedelta(days=1)
        with patch.object(self.source, "build", side_effect=ValueError("incomplete source")):
            self.block._start_run(self.block.store.read()["schedules"][0], trigger_source="scheduled",
                                  due_at=NOW + timedelta(days=1), async_run=False)
        self.assertEqual(self.block.store.read()["schedules"][0]["last_status"], "window_fetch_failed")
        self.source.rows.append(feedback("ok"))
        self.block.now_factory = lambda: NOW + timedelta(days=2)
        original = self.provider.analyze_batch
        def classify(**kwargs):
            if kwargs["rows"][0].get("_images"):
                provider._check_image_error(400, {"error":{"code":"invalid_image_format"}})
            return original(**kwargs)
        with patch.object(auto,"load_images",return_value=[{"type":"input_image"}]), \
             patch.object(self.provider,"analyze_batch",side_effect=classify):
            self.block._start_run(self.block.store.read()["schedules"][0], trigger_source="scheduled",
                                  due_at=NOW + timedelta(days=2), async_run=False)
        self.assertEqual(sent, ["ok"])
        self.assertFalse(self.block.store.read()["schedules"][0]["last_success_at"])
        with patch.object(media, "_read", return_value=b"RIFF0000WEBPimage"):
            with self.assertRaisesRegex(media.MediaUnavailable, "format"):
                media.load_images(media.ReviewMedia(("test",), ""), photo_count=1, video_count=0)
        with patch.object(auto,"load_images",return_value=[{"type":"input_image"}]), \
             patch.object(self.provider,"analyze_batch",side_effect=provider.OpenAiFeedbacksAnalysisError("API unavailable")):
            with self.assertRaisesRegex(ai.SheetVitrinaV1FeedbacksAiError, "API unavailable"):
                self.block._analyze_rows([row], Counter())

    def test_rate_limit_between_media_including_rejected_first_image(self):
        from packages.adapters import openai_feedbacks_ai as provider
        from packages.application import sheet_vitrina_v1_feedbacks_auto_complaints as auto
        self.ai.min_analyze_interval_seconds = 3.0
        clock = [100.0]
        self.block.sleep_fn = lambda seconds: clock.append(clock[-1] + seconds)
        rows = [feedback(k, text="", photo_count=1, media_key=k) for k in ("bad", "ok")]
        original = self.provider.analyze_batch
        def analyze(**kwargs):
            if kwargs["rows"][0]["feedback_id"] == "bad":
                raise provider.OpenAiFeedbacksImageError("bad image")
            return original(**kwargs)
        with patch.object(ai.time, "monotonic", side_effect=lambda:clock[-1]), \
             patch.object(self.provider, "analyze_batch", side_effect=analyze), \
             patch.object(auto,"load_images",return_value=[{"type":"input_image"}]):
            results = self.block._analyze_rows(rows, Counter())
        self.assertEqual([item["feedback_id"] for item in results], ["ok"])
        self.assertEqual(clock, [100.0,103.0])

    def test_extended_retry_reads_bounded_contiguous_windows(self):
        self.block.store.save_schedules([{"id":"daily", "enabled":True}])
        schedule = dict(self.block.store.read()["schedules"][0], last_success_at="2026-01-01T00:00:00Z")
        self.block._start_run(schedule, trigger_source="scheduled", due_at=NOW, async_run=False)
        periods = [(datetime.fromisoformat(p["date_from"]), datetime.fromisoformat(p["date_to"])) for p in self.source.calls]
        self.assertEqual(len(periods), 3)
        self.assertTrue(all((b-a).days < 62 for a,b in periods))
        self.assertTrue(all(a[1]+timedelta(days=1) == b[0] for a,b in zip(periods,periods[1:])))
        self.assertEqual(periods[-1][1].date(), NOW.date())

    def test_video_frames_are_bound_to_one_id_only(self):
        from packages.adapters import wb_feedbacks_media as media
        refs = media.ReviewMedia((), "https://videofeedback09.wbbasket.ru/a.m3u8")
        frame = b"\xff\xd8image\xff\xd9"
        with patch.object(media, "_read",side_effect=[b"#EXTM3U\nseg.ts\n#EXT-X-ENDLIST",b"segments"]), \
             patch.object(media.subprocess, "run", return_value=SimpleNamespace(stdout=frame*3)) as run:
            images = media.load_images(refs,photo_count=0,video_count=1)
        self.assertEqual(len(images),3)
        self.assertNotIn("https",str(run.call_args))
        payload = OpenAiFeedbacksAnalysisProvider()._build_payload(prompt="prompt",model=MODEL,
            rows=[{"feedback_id":"one","_images":images}],schema=ai.analysis_json_schema(visual=True),
            include_temperature=True)
        content = payload["input"][1]["content"]
        self.assertNotIn("base64",content[0]["text"])
        self.assertIn("feedback_id=one",content[1]["text"])
        self.assertEqual(content[2:],images)

    def test_transient_read_restarts_both_streams_never_a_write(self):
        source = Mock()
        block = SheetVitrinaV1FeedbacksBlock(source=source, now_factory=lambda: NOW)
        delays = []
        def read():
            return read_complaint_window(block, sleep_fn=delays.append, date_from="2026-05-08",
                                         date_to="2026-05-08", stars=[1, 2], is_answered="all")
        source.fetch_feedbacks.side_effect = [
            [{"id": "stale", "createdDate": "2026-05-08T06:01:00Z", "productValuation": 1}],
            WbFeedbacksHttpStatusError(500, ""), WbFeedbacksTransportError("WB feedbacks API transport failed: timeout"),
            [], [],
        ]
        self.assertEqual(read()["rows"], [])
        self.assertEqual(delays, [2, 5])
        self.assertEqual({c.kwargs["is_answered"] for c in source.fetch_feedbacks.call_args_list[-2:]}, {False, True})
        for error, expected in ((WbFeedbacksHttpStatusError(403, ""), 1),
                                (WbFeedbacksTransportError("bad data"), 1),
                                (WbFeedbacksHttpStatusError(503, ""), 3)):
            source.reset_mock()
            source.fetch_feedbacks.side_effect = error
            with self.assertRaises(SheetVitrinaV1FeedbacksError):
                read()
            self.assertEqual(source.fetch_feedbacks.call_count, expected)
        for error in (TimeoutError(), ConnectionResetError()):
            source.reset_mock()
            source.fetch_feedbacks.side_effect = [error, [], []]
            self.assertEqual(read()["rows"], [])
            self.assertEqual(source.fetch_feedbacks.call_count, 3)
        self.assertEqual(_extract_feedback_rows({"data": {"feedbacks": []}}), [])
        for bad in ({"data": {"unexpected": "oops"}}, {"feedbacks": [{}, None]}, {"items": ""}):
            with self.assertRaises(WbFeedbacksTransportError):
                _extract_feedback_rows(bad)
        raw = dict(id="same", text="Отзыв", createdDate="2026-05-08T06:01:00Z", productValuation=1,
                   excludedFromRating={"isExcluded": False})
        source.fetch_feedbacks.side_effect = [[raw], [dict(raw, answer={"text": "Ответ"})]]
        self.assertEqual(len(read()["rows"]), 1)
        for changed in (dict(text="Исправлен"), dict(excludedFromRating={"isExcluded": True})):
            source.fetch_feedbacks.side_effect = [[raw], [dict(raw, **changed)]]
            with self.assertRaisesRegex(ValueError, "conflicting"):
                read()
        with patch.object(block, "build", return_value={"rows": [], "meta": {"truncated": True}}):
            with self.assertRaises(ValueError):
                read()

    def test_auto_to_journal_and_wb_decision_after_a_stale_target(self):
        # Only the classification provider, API and seller portal are fixtures.
        # Use the actual frozen selection, guards, journal and status reconciler.
        from apps import seller_portal_feedbacks_complaint_dry_run_plan as dry
        rows = [feedback("stale"), feedback("negative"), feedback("variant-live",
                text="Пришло обычное стекло вместо антишпиона", product_name="Стекло антишпион iPhone 17 Pro",
                nm_id=12345678, excluded_from_rating=False)]
        self.source.rows = rows
        self.block.store.save_schedules([{"id": "daily", "enabled": True}])
        schedule = self.block.store.read()["schedules"][0]
        rows.append(feedback("unresolved"))
        refreshed = FakeFeedbacksBlock([dict(rows[0], text="Изменился"), rows[2], rows[3]])
        def modal(config, candidates, api_rows, journal, *, run_id):
            if config.target_feedback_id == "unresolved":
                return {"candidate_results": [dict(feedback_id="unresolved", submit_clicked=False,
                        blocker="ambiguous_feedback_row", target_row_unresolved=True)]}
            self.assertEqual([r["feedback_id"] for r in api_rows], ["variant-live"])
            self.assertEqual(config.target_feedback_id, "variant-live")
            self.assertEqual(candidates[0]["ai"]["policy"], policy.POLICY_VERSION)
            receipt = dict(feedback_id=config.target_feedback_id, submit_clicked=True, submit_success=True,
                           selected_category=ai.CATEGORY_LABELS["not_about_product"], submit_result="submitted")
            journal.create_or_update(submit.journal_record_for_submit(
                api_rows[0], candidates[0], receipt, status="waiting_response", run_id=run_id))
            return {"candidate_results": [receipt]}
        with patch.object(dry, "SheetVitrinaV1FeedbacksBlock", return_value=refreshed), \
             patch.object(submit, "LOCAL_OUTPUT_ROOT", self.root), \
             patch.object(submit, "collect_matching_rows", return_value={"ui": {"rows": []}}), \
             patch.object(submit, "submit_modals_for_candidates", side_effect=modal) as clicks, \
             patch.object(self.complaints, "_run_status_sync", return_value={}) as sync, \
             patch.object(submit, "analyze_feedback_rows", side_effect=AssertionError("unexpected new analysis")):
            self.block._start_run(schedule, trigger_source="scheduled", due_at=NOW, async_run=False)
        result = self.block.list_runs()["runs"][0]
        self.assertEqual((result["error_count"], result["submit_confirmed_count"]), (2, 1), result)
        self.assertEqual([call.args[0].target_feedback_id for call in clicks.call_args_list], ["variant-live", "unresolved"])
        sync.assert_called_once()
        self.assertFalse(self.block.store.read()["schedules"][0]["last_success_at"])
        self.assertEqual(len(refreshed.calls), 3)
        for request in refreshed.calls:
            self.assertEqual((request["date_from"], request["date_to"], request["is_answered"]),
                             ("2026-05-08", "2026-05-08", "all"))
        audit = result["selection_audit"]
        self.assertNotIn("cases", audit)
        self.assertEqual([audit[k] for k in ("analyzed", "media")], [4,0])
        cases = self.block.get_run(result["run_id"])["run"]["selection_audit"]["cases"]
        self.assertEqual({r["feedback_id"]: r["result"] for r in cases},
                         {"negative": "no_violation", "variant-live": "send", "stale": "send", "unresolved": "send"})
        self.assertNotIn("стекло", json.dumps(cases, ensure_ascii=False))
        journal = self.complaints.journal
        summary = complaints._summary(journal.list_records())
        self.assertEqual(summary["by_category"][ai.CATEGORY_LABELS["not_about_product"]]["waiting_response"], 1)
        response = {"session": {"live_supplier_context": {"supplier_id": "seller"}}}
        _apply_status_updates(response, journal, journal.list_records(), {"answered": {"rows": [
            {"feedback_id": "variant-live", "decision_label": "approved"}]}}, run_id="wb", strict_identity=True)
        summary = complaints._summary(journal.list_records())
        self.assertNotIn("by_selection", summary)
        self.assertEqual(summary["by_category"][ai.CATEGORY_LABELS["not_about_product"]]["satisfied"], 1)
        self.assertEqual(summary["waiting_response"], 0)

    def test_distinct_skip_counts(self):
        counts = _attempt_counters([{"action": "already_journaled_confirmed"}, {"action": "skipped_due_to_wb_ui_unavailable_or_not_actionable"}],
                                   selected_count=0, submit_report={})
        self.assertEqual(counts["skipped_existing_confirmed_count"], 1)
        self.assertEqual(counts["skipped_other_count"], 1)

    def test_audit_retained_when_nothing_was_selected(self):
        self.source.rows = [feedback("negative"), feedback("old", has_newer_feedback=True)]
        self.block.store.save_schedules([{"id": "daily", "enabled": True}])
        schedule = self.block.store.read()["schedules"][0]
        self.block._start_run(schedule, trigger_source="scheduled", due_at=NOW, async_run=False)
        result = self.block.list_runs()["runs"][0]
        self.assertEqual(result["status"], "no_ai_candidates")
        self.assertEqual(result["selection_audit"]["analyzed"], 1)
        self.assertEqual(result["reason_counts"], {"superseded_feedback": 1, "no_violation": 1})

    def test_guard_failure_stops_checkpoint(self):
        self.source.rows = [feedback("verified")]
        self.block.store.save_schedules([{"id":"daily", "enabled":True}])
        schedule = self.block.store.read()["schedules"][0]
        def run(config):
            self.assertTrue(config.require_frozen_selection)
            return dict(run_id="fixture", session={"ok": True}, navigation={"success": False},
                        final_conclusion="no_submit_clicked", candidates=[{"feedback_id":"verified"}], errors=[])
        with patch("apps.seller_portal_feedbacks_complaint_submit.run_submit", side_effect=run), \
             patch("apps.seller_portal_feedbacks_complaint_submit.LOCAL_OUTPUT_ROOT", self.root):
            self.block._start_run(schedule, trigger_source="scheduled", due_at=NOW, async_run=False)
        result = self.block.list_runs()["runs"][0]
        self.assertEqual(result["status"], "error", result)
        self.assertEqual(result["error_count"], 1)
        self.assertEqual(result["blocker_reason"], "complaint_navigation_failed")
        self.assertFalse(self.block.store.read()["schedules"][0]["last_success_at"])
        self.assertFalse(self.complaints.journal.list_records())
        for report in ({"final_conclusion":"source_error"}, {"ui":{"submit_ui":{"blocker":"not found"}}},
                       {"final_conclusion":"no_submit_clicked"}, {"errors":[{"stage":"api_feedbacks"}]}):
            self.assertEqual(complaints._submit_selected_row_result("verified", report)["status"], "error")

    def test_category_substitution_never_reaches_send(self):
        category = "Нецензурная лексика"
        candidate = {"feedback_id": "key", "ai": {"category_label": category, "reason": "Цитата"}}
        for offered in (["Другое"], [category]):
            with patch.multiple(submit, to_dry_run_config=lambda _: None, config_from_dry_run=lambda *a, **k: None,
                    resolve_feedback_actionability=lambda *a, **k: {"actionable_row_found": True},
                    click_open_row_menu_complaint_action=lambda _: {"ok": True}, _wait_settle=lambda *a: None,
                    extract_complaint_modal_state=lambda _: {"opened": True, "categories": offered},
                    submit_button_state=lambda *a: {}, detect_complaint_success_state=lambda _: {},
                    click_complaint_category=lambda *a: {"ok": True, "label": "Другое"},
                    close_modal_without_submit=lambda _: "escape"):
                modal = submit.submit_one_candidate(None, SimpleNamespace(dry_run=False), candidate,
                    feedback("key"), {}, self.complaints.journal, run_id="fixture")
            self.assertFalse(modal["submit_clicked"])
            self.assertEqual(modal["close_method"], "escape")
            report = {"candidates": [dict(candidate, modal=modal, skip_reason=modal["blocker"])]}
            self.assertEqual(complaints._submit_selected_row_result("key", report)["status"], "error")

    def test_same_label_but_unchanged_selected_control(self):
        with sync_playwright() as playwright:
            browser = launch_complaint_test_browser(playwright)
            page = browser.new_page()
            page.set_content("""<section role="dialog">
                <label><input type="radio" name="reason" checked>Другое</label>
                <label onclick="event.preventDefault()"><input id="wanted" type="radio" name="reason">Нецензурная лексика</label>
                <textarea data-wb-core-description-field="1">Цитата</textarea>
                <button onclick="window.sends++">Отправить</button></section><script>window.sends = 0;</script>""")
            category = "Нецензурная лексика"
            args = (page, "Отправить", category, "Цитата")
            self.assertEqual(submit.click_complaint_category(page, category)["label"], category)
            self.assertFalse(submit.click_final_complaint_submit(*args)["ok"])
            page.evaluate("document.querySelector('#wanted').checked = true")
            self.assertTrue(submit._complaint_form_action(*args, click=False)["ok"])
            page.evaluate("document.querySelector('#wanted').checked = false")
            self.assertFalse(submit.click_final_complaint_submit(*args)["ok"])
            page.evaluate("document.querySelector('#wanted').checked = true")
            page.locator("textarea").fill("Другой текст")
            self.assertFalse(submit.click_final_complaint_submit(*args)["ok"])
            self.assertEqual(page.evaluate("window.sends"), 0)
            page.locator("textarea").fill("Цитата")
            self.assertTrue(submit.click_final_complaint_submit(*args)["ok"])
            self.assertEqual(page.evaluate("window.sends"), 1)
            browser.close()

    def test_acknowledgement_bound_to_originating_request(self):
        url = "https://seller-reviews.wildberries.ru/ns/fa-seller-api/reviews-ext-seller-portal/api/v2/feedbacks/complaints"
        def proof(identity="key", description="quote", endpoint=url, method="PATCH", error=False, status=200):
            body = {"feedbackId": identity, "feedbackComplaint": {"explanation": description}}
            request = SimpleNamespace(post_data=json.dumps(body), method=method)
            response = SimpleNamespace(url=endpoint, status=status, request=request)
            return submit._acknowledged_feedback(response, {"error": error}, target_feedback_id="key",
                                                 intended_description="quote")
        self.assertEqual(proof(), "key")
        for changes in (dict(identity="other"), dict(description="changed"), dict(endpoint=url + "/unrelated"),
                        dict(method="GET"), dict(error=True), dict(error=None), dict(status=400)):
            self.assertEqual(proof(**changes), "")

    def test_exact_identity_before_opening_a_menu(self):
        from apps.seller_portal_feedbacks_complaint_dry_run_plan import find_visible_actionable_row
        api = feedback("target-A", nm_id=12345678)
        fields = {"review_datetime": "08.05.2026 в 10:00", "rating": 1, "nm_id": "12345678"}
        expected = dict(fields, feedback_id=api["feedback_id"], cursor_verified=True)
        foreign = dict(fields, hidden_feedback_id="foreign-B", text_snippet="Чужой текст")
        right = dict(fields, hidden_feedback_id="target-A", text_snippet=api["text"])
        no_id = dict(fields, text_snippet=api["text"])
        conflict = dict(right, identity_cells=[{"data-review-id": "foreign-B"}])
        def resolve(rows, cursor=expected):
            return find_visible_actionable_row(api, rows, expected_ui=cursor)["row"]
        self.assertIs(resolve([foreign, right]), right)
        self.assertIs(resolve([no_id]), no_id)
        for rows in ([foreign], [dict(fields, text_snippet="Чужой текст")], [conflict], [right, conflict],
                     [right, right.copy()], [no_id, no_id.copy()], [dict(right, identity_incomplete=True)]):
            self.assertFalse(resolve(rows), rows)
        self.assertFalse(resolve([right], foreign))
        self.assertFalse(resolve([no_id], fields))
        self.assertFalse(resolve([dict(no_id, text_snippet="Не " + api["text"])]))
        self.assertFalse(resolve([dict(no_id, text_snippet=api["text"] + " и другое")]))
        self.assertFalse(resolve([dict(no_id, nm_id="87654321", supplier_article="one")],
                                 dict(expected, supplier_article="one")))
        api.update(text="Не подходит", cons="Толщина")
        self.assertTrue(resolve([dict(no_id, text_snippet="Недостатки: Толщина Комментарий: Не подходит")]))
        self.assertFalse(resolve([dict(no_id, text_snippet="Недостатки: Толщина Комментарий: Подходит")]))

    def test_resolver_never_opens_a_collected_row(self):
        from contextlib import ExitStack
        from apps import seller_portal_feedbacks_actionable_resolver as resolver
        from apps.seller_portal_feedbacks_matching_replay import match_one_api_row
        api = feedback("target-A")
        stale = {"hidden_feedback_id": "target-A", "dom_scout_id": "stale"}
        fresh = dict(stale, dom_scout_id="current")
        wrong = dict(stale, hidden_feedback_id="foreign", text_snippet=api["text"])
        self.assertNotEqual(match_one_api_row(api, [wrong])["match_status"], "exact")
        for search in (True, False):
            for unique in (True, False):
                rows = [fresh] if unique else [fresh, dict(fresh, dom_scout_id="duplicate")]
                scans = [[], [], rows, [fresh]]
                with ExitStack() as ctx:
                    for name in ("_wait_settle", "_wait_for_feedback_rows", "open_seller_portal_feedback_status_tab",
                                 "apply_target_filters", "apply_article_search_for_candidate"):
                        ctx.enter_context(patch.object(resolver, name, return_value={"ok": search if name.startswith("apply_article") else True}))
                    ctx.enter_context(patch.object(resolver, "extract_visible_feedback_rows",
                                                   side_effect=lambda *a, **k: scans.pop(0) if scans else rows))
                    scroll = ctx.enter_context(patch.object(resolver, "scroll_feedback_list", return_value={"changed": False}))
                    ctx.enter_context(patch.object(resolver, "clear_article_search"))
                    menu = ctx.enter_context(patch.object(resolver, "confirm_and_maybe_draft", return_value={}))
                    resolver.resolve_in_tab(None, None, api, expected_ui={}, tab_label="Есть ответ",
                                            preferred_category="", description_text="")
                    self.assertEqual(scroll.call_count, 1)
                    if unique:
                        self.assertEqual(menu.call_args.args[2]["row"]["dom_scout_id"], "current")
                        self.assertEqual("article_search" in menu.call_args.args[2]["locator_strategy"], search)
                    else:
                        menu.assert_not_called()

    def test_article_first_and_disabled_action_is_terminal(self):
        from contextlib import ExitStack
        from apps import seller_portal_feedbacks_actionable_resolver as resolver
        api = feedback("target-A", created_at="2026-05-07T23:10:00Z")
        self.assertEqual(resolver.feedback_filter_date_range(None, api, expected_ui={}), ("2026-05-08",) * 2)
        config = resolver.ActionableResolverConfig("2026-05-07", "2026-05-08", (1, 2), "all", 100, 100, False)
        with ExitStack() as ctx:
            for name in ("_wait_settle", "_wait_for_feedback_rows", "open_seller_portal_feedback_status_tab",
                         "apply_target_filters", "apply_article_search_for_candidate", "_click_safe_row_menu"):
                ctx.enter_context(patch.object(resolver, name, return_value={"ok": True}))
            unrelated = {"match": {"match_status": "ambiguous", "match_score": 0.52},
                         "row": {}, "visible_rows_checked": 1}
            ctx.enter_context(patch.object(resolver, "find_exact_visible_dom_row", side_effect=[
                unrelated, {"match": {"match_status": "exact"}, "visible_rows_checked": 1,
                            "row": {"hidden_feedback_id": "target-A", "dom_scout_id": "fresh"}}]))
            ctx.enter_context(patch.object(resolver, "extract_open_row_menu_state", return_value={
                "complaint_action_found": True, "complaint_action_disabled": True}))
            ctx.enter_context(patch.object(resolver, "_safe_escape"))
            scroll = ctx.enter_context(patch.object(resolver, "scroll_feedback_list"))
            result = resolver.resolve_feedback_actionability(None, config, api)
            self.assertEqual(len(result["attempts"]), 1)
            self.assertTrue(result["search_used"])
            self.assertTrue(result["complaint_action_disabled"])
            scroll.assert_not_called()

    def test_filtered_response_proves_target_outside_initial_cursor(self):
        from apps import seller_portal_feedbacks_actionable_resolver as resolver
        api = feedback("target-A", nm_id=12345678, created_at=NOW.isoformat())
        ui = {}
        page = Mock()
        item = {"id": "target-A", "createdDate": int(NOW.timestamp() * 1000),
                "productInfo": {"wbArticle": 12345678}, "valuation": 1, "feedbackInfo": {"feedbackText": api["text"]}}
        response = Mock(ok=True, url=resolver.SELLER_PORTAL_FEEDBACKS_ENDPOINT + "?search=12345678")
        response.request.method = "GET"
        response.json.return_value = {"data": {"feedbacks": [item]}}
        with resolver.observe_filtered_target(page, api, ui):
            observe = page.on.call_args.args[1]
            observe(Mock(url="https://example.invalid/feedbacks"))
            self.assertFalse(ui)
            observe(response)
            self.assertEqual(ui["feedback_id"], "target-A")
            visible = {"review_datetime": ui["review_datetime"], "rating": 1, "nm_id": 12345678,
                       "text_snippet": api["text"], "dom_scout_id": "live"}
            self.assertEqual(resolver.find_exact_dom_row(api, [visible], expected_ui=ui)["row"], visible)
            response.json.return_value = {"data": {"feedbacks": [item, item]}}
            observe(response)
            self.assertFalse(resolver.find_exact_dom_row(api, [visible], expected_ui=ui)["row"])
        page.remove_listener.assert_called_once()

    def test_cursor_conflicts_and_explicit_wb_tags(self):
        from apps import seller_portal_feedbacks_actionable_resolver as resolver
        from apps import seller_portal_feedbacks_complaint_dry_run_plan as dry
        api = feedback("a", text="Пустая коробка", nm_id=12345678, created_at=NOW.isoformat(),
                       review_tags=["Плохое качество"])
        item = {"id": "a", "createdDate": int(NOW.timestamp() * 1000),
                "productInfo": {"wbArticle": api["nm_id"]}, "valuation": 1,
                "feedbackInfo": {"feedbackText": api["text"], "badReasons": api["review_tags"]}}
        row = {"review_datetime": "08.05.2026 в 13:00", "nm_id": "12345678", "dom_scout_id": "live",
               "text_snippet": "Минусы: Плохое качество Комментарий: Пустая коробка",
               "comment_snippet": api["text"], "cons_snippet": "Плохое качество"}
        page = Mock()
        response = Mock(ok=True, url=resolver.SELLER_PORTAL_FEEDBACKS_ENDPOINT)
        response.request.method = "GET"
        def resolve(ui, visible=row):
            return resolver.find_exact_dom_row(api, [visible], expected_ui=ui)["row"]
        chip = dict(item, feedbackInfo={"feedbackText": api["text"], "badReasons": [{"name": "Плохое качество"}]})
        for values, ok in (([item], True), ([chip], True), ([dict(item, feedbackInfo={"feedbackText": api["text"]})], False),
                           ([dict(item, valuation=2)], False), ([dict(item, feedbackInfo={"feedbackText": "Всё в порядке"}),
                            dict(item, id="b")], False), ([item, dict(item, id="b")], False)):
            candidates = [{"feedback_id": "a", "selected_for_dry_run": True}]
            dry.apply_exact_matches(candidates, [api],
                [resolver.seller_portal_network_feedback_to_ui_row(v, is_answered=False) for v in values])
            initial = dry.expected_ui_for_filter_aware_resolver(candidates[0])
            self.assertEqual(bool(resolve(initial)), ok)
            cursor = {}
            with resolver.observe_filtered_target(page, api, cursor):
                response.json.return_value = {"data": {"feedbacks": values}}
                page.on.call_args.args[1](response)
            self.assertEqual(bool(resolve(cursor)), ok)
        self.assertTrue(resolve(cursor, dict(row, hidden_feedback_id="a")))
        # A different ID on the initial page remains a conflict when the
        # requested review first appears on the next, filtered list page.
        candidates = [{"feedback_id": "a", "selected_for_dry_run": True}]
        dry.apply_exact_matches(candidates, [api],
            [resolver.seller_portal_network_feedback_to_ui_row(dict(item, id="b"), is_answered=False)])
        cursor = dry.expected_ui_for_filter_aware_resolver(candidates[0])
        self.assertNotIn("feedback_id", cursor)
        with resolver.observe_filtered_target(page, api, cursor):
            response.json.return_value = {"data": {"feedbacks": [item]}}
            page.on.call_args.args[1](response)
        self.assertFalse(resolve(cursor))
        self.assertTrue(resolve(cursor, dict(row, hidden_feedback_id="a")))
        for error in (True, False):
            cursor = {}
            with resolver.observe_filtered_target(page, api, cursor):
                observe = page.on.call_args.args[1]
                response.json.return_value = {"error": error, "data": {"feedbacks": [item]}}
                observe(response)
                self.assertEqual(bool(resolve(cursor)), not error)
                response.json.return_value = {"data": {"feedbacks": [dict(item, id="b")]}}
                observe(response)
                self.assertFalse(resolve(cursor))

    def test_article_search_can_bind_anonymous_portal_row_in_chromium(self):
        from apps import seller_portal_feedbacks_actionable_resolver as resolver
        api = feedback("test-id", nm_id=12345678, created_at=NOW.isoformat(),
                       text="Пришло обычное стекло вместо антишпиона")
        endpoint = resolver.SELLER_PORTAL_FEEDBACKS_ENDPOINT.replace("/v2/", "/v3/")
        item = {"id": api["feedback_id"], "createdDate": int(NOW.timestamp() * 1000),
                "productInfo": {"wbArticle": api["nm_id"]}, "valuation": 1, "feedbackInfo": {"feedbackText": api["text"]}}
        html = """<input type="search" placeholder="Поиск по Артикулам WB">
            <table><tr data-testid="Base-table-row" role="button" hidden><td>08.05.2026 в 13:00</td>
            <td><button>12345678</button></td><td><div class="Feedback-text-block__text-wrapper">
            Комментарий: Пришло обычное стекло вместо антишпиона</div></td><td><button>Меню</button></td></tr></table>
            <style>td{height:40px;min-width:180px}</style>
            <script>document.querySelector('input').onkeydown=async e=>{if(e.key==='Enter'){
              await fetch('ENDPOINT?search='+e.target.value).then(r=>r.json())
              document.querySelector('tr').hidden=false}}</script>""".replace("ENDPOINT", endpoint)
        def serve(route):
            if route.request.url == endpoint + "?search=12345678":
                route.fulfill(json={"data": {"feedbacks": [item]}})
            else:
                route.fulfill(content_type="text/html; charset=utf-8", body=html)
        with sync_playwright() as playwright:
            browser = launch_complaint_test_browser(playwright)
            page = browser.new_page()
            page.route("**/*", serve)
            page.goto("https://seller-reviews.wildberries.ru/test")
            ui = {}
            with resolver.observe_filtered_target(page, api, ui):
                self.assertTrue(resolver.apply_article_search_for_candidate(page, api)["ok"])
                page.locator("tr").wait_for(state="visible", timeout=3000)
                self.assertEqual(ui["feedback_id"], api["feedback_id"])
                self.assertTrue(resolver.find_exact_visible_dom_row(page, api, expected_ui=ui)["row"])
                page.locator("td div").evaluate("el => el.textContent='Комментарий: Не пришло обычное стекло вместо антишпиона'")
                self.assertFalse(resolver.find_exact_visible_dom_row(page, api, expected_ui=ui)["row"])
            browser.close()

    def test_anonymous_image_requires_visible_matching_wb_attachment(self):
        from apps import seller_portal_feedbacks_complaint_dry_run_plan as dry
        from apps import seller_portal_feedbacks_actionable_resolver as resolver
        link = "https://mow-feedback-uuid-01-cdn-01.geobasket.ru/review/a.webp"
        api = _normalize_feedback_row({"id":"photo","productValuation":1,"createdDate":NOW.isoformat(),
            "photoLinks":[{"fullSize":link}],"productDetails":{"nmId":12345678}})
        network = {"id":"photo", "createdDate":int(NOW.timestamp()*1000), "valuation":1,
                   "productInfo":{"wbArticle":12345678}, "feedbackInfo":{"photos":[link]}}
        cursor = {}
        dry.bind_cursor_evidence(api,[resolver.seller_portal_network_feedback_to_ui_row(network,is_answered=False)],cursor)
        self.assertTrue(cursor.get("cursor_verified"))
        changed = dict(network, feedbackInfo={"photos":[{"fullSize": link.replace("a.webp", "b.webp")}]})
        conflict = {}
        dry.bind_cursor_evidence(api,[resolver.seller_portal_network_feedback_to_ui_row(changed,is_answered=False)],conflict)
        self.assertTrue(conflict.get("identity_incomplete"))
        with sync_playwright() as pw:
            browser = launch_complaint_test_browser(pw)
            page = browser.new_page()
            page.route("**/*", lambda route: route.abort())
            page.set_content(f"""<table><tr data-testid="Base-table-row" role="button">
                <td>08.05.2026 в 13:00</td><td><button>12345678</button></td>
                <td><button aria-label="1 из 5">1 из 5</button></td>
                <td><img width="48" height="48" src="{link}"></td><td><button>Меню</button></td>
                </tr></table>""")
            row = scout.extract_visible_feedback_rows(page, max_rows=10)[0]
            self.assertNotIn(link, json.dumps(row))
            def match(visible, ui=cursor):
                return dry.find_visible_actionable_row(api,[visible],expected_ui=ui)["row"]
            self.assertTrue(match(row), (row,cursor))
            for change in (dict(media_fingerprints=[]), dict(media_fingerprints=["other"]),
                           dict(rating=""), dict(nm_id="87654321"), dict(text_snippet="Другая строка")):
                self.assertFalse(match(dict(row, **change)))
            self.assertFalse(match(row,conflict))
            self.assertFalse(match(row,dict(cursor,anonymous_conflict=True)))
            self.assertFalse(match(row,dict(cursor,has_review_media=False)))
            page.locator("img").evaluate("el => el.src = el.src.replace('a.webp', 'b.webp')")
            self.assertFalse(page.locator("tr").evaluate("el => el.__wbCoreSameFeedback()"))
            browser.close()

    def test_recycled_row_and_direct_tab_redirects(self):
        from apps import seller_portal_feedbacks_complaint_dry_run_plan as plan
        with sync_playwright() as playwright:
            browser = launch_complaint_test_browser(playwright)
            page = browser.new_page()
            page.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8",
                body="<h1>Отзывы</h1>Ждут ответа · Есть ответ"))
            with patch.object(plan, "_wait_settle"), patch.object(plan, "_wait_for_feedback_rows"):
                page.goto("https://seller.wildberries.ru/feedbacks/answered")
                with patch.object(page, "goto"):
                    def opened():
                        return plan.open_seller_portal_feedback_status_tab(page, plan.FEEDBACKS_ANSWERED_TAB_LABEL)["ok"]
                    self.assertTrue(opened())
                    page.set_content("Войти по номеру телефона")
                    self.assertFalse(opened())
                page.goto("https://example.invalid/feedbacks/feedbacks-tab/answered")
                with patch.object(page, "goto"):
                    self.assertFalse(opened())
            page.set_content("""<table><tr data-testid="Base-table-row" role="button">
              <td data-feedback-id="target-A">Комментарий покупателя о защитном стекле</td>
              <td><button onclick="window.count++">Меню</button></td></tr></table>
              <style>td{height:40px;min-width:180px}</style><script>window.count=0</script>""")
            def read():
                rows = scout.extract_visible_feedback_rows(page, max_rows=20)
                self.assertEqual(len(rows), 1)
                return rows[0]
            first = read()
            self.assertEqual(first["identity_cells"], [{"data-feedback-id": "target-A"}])
            page.locator("td").first.evaluate("el => el.dataset.feedbackId='other-B'")
            self.assertFalse(scout._click_safe_row_menu(page, first["dom_scout_id"])["ok"])
            second = read()
            page.locator("td").first.evaluate("el => el.textContent='Комментарий заменён во время работы с отзывами'")
            self.assertFalse(scout._click_safe_row_menu(page, second["dom_scout_id"])["ok"])
            current = read()
            self.assertFalse(scout._click_safe_row_menu(page, first["dom_scout_id"])["ok"])
            self.assertTrue(scout._click_safe_row_menu(page, current["dom_scout_id"])["ok"])
            self.assertEqual(page.evaluate("window.count"), 1)
            browser.close()

    def test_direct_navigation_and_strict_receipts(self):
        with sync_playwright() as playwright:
            browser = launch_complaint_test_browser(playwright)
            page = browser.new_page()
            page.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body="<h1>Отзывы</h1>Ждут ответа · Есть ответ"))
            report = scout.navigate_to_feedbacks_questions(page, SimpleNamespace(start_url=scout.DEFAULT_START_URL, timeout_ms=1000))
            self.assertEqual(report["method"], "reviews_list")
            page.set_content("<h1>Отзывы</h1> Войти по номеру телефона")
            self.assertFalse(scout._reviews_list_ready(page))
            page.set_content("""<table><tbody><tr data-testid="Base-table-row" role="button">
              <td data-feedback-id="wb_abc-deF12">Телефон, артикул 12345678</td>
              <td>Причина</td><td>Другое</td><td>Отзыв клиента</td><td data-column="status">Отклонена</td></tr></tbody></table>
              <style>td {height:35px;min-width:85px}</style>""")
            parsed = scout.extract_visible_complaint_rows(page, max_rows=10)
            browser.close()
        self.assertEqual(len(parsed), 1)
        row = parsed[0]
        self.assertEqual(row["hidden_ids"]["feedback_id"], "wb_abc-deF12")
        self.assertEqual(row["decision_label"], "rejected")
        spoof = scout.parse_complaint_candidate({"text": "Отзыв\nОдобрена\nРешение\nЗапрошены сведения"})
        self.assertEqual(spoof["decision_label"], "")
        self.assertEqual(scout._guess_decision("Не одобрена"), "")
        self.assertEqual(scout._guess_decision("Отказ от заказа"), "")
        self.assertEqual(scout._extract_feedback_id({}, [], "feedbackId=wb_abc-deF12"), "")
        journal = self.complaints.journal
        journal.create_or_update(_record("wb_abc-deF12", "Отзыв клиента", "Другое"))
        unknown = dict(row, decision_label="")
        from packages.application.feedback_complaints_dispatch import ComplaintDeferred
        from packages.application.feedback_complaints_readback import exact_fresh_confirmation
        receipt = dict(run_id="fresh", finished_at="now", readback_contract="seller_feedback_exact_v1",
            session={"ok": True, "live_supplier_context": {"supplier_id": "seller"}},
            my_complaints={"success": True, "answered": {"rows": [unknown]}})
        with self.assertRaises(ComplaintDeferred):
            exact_fresh_confirmation(receipt, feedback_id="wb_abc-deF12", seller_id="seller", request_id="fresh")
        report = {"session":{"live_supplier_context":{"supplier_id":"seller"}}}
        _apply_status_updates(report, journal, journal.list_records(), {"answered":{"rows":[unknown]},
                              "pending":{"rows":[row]}}, run_id="duplicate", strict_identity=True)
        self.assertEqual(report["aggregate"]["statuses_updated"], 0)
        self.assertEqual(report["aggregate"]["ambiguous_targets"], 1)
        for observed in ([unknown], [dict(row, hidden_ids={}, identity_cells=[], data_attributes={})], [row, dict(row, decision_label="approved")], [row]):
            report = {"session":{"live_supplier_context":{"supplier_id":"seller"}}}
            _apply_status_updates(report, journal, journal.list_records(), {"answered":{"rows":observed}},
                                  run_id="check", strict_identity=True)
            self.assertEqual(report["aggregate"]["statuses_updated"], int(observed == [row]))
        self.assertEqual(journal.list_records()[0]["complaint_status"], "rejected")


if __name__ == "__main__":
    main()
