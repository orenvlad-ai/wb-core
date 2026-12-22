"""End-to-end local complaint selection with synthetic reviews. No seller or OpenAI I/O."""
from collections import Counter
from datetime import datetime, timezone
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
        assert model == MODEL and schema == ai.analysis_json_schema()
        verify = prompt.endswith(ai.VERIFY_PROMPT)
        self.batches.append((verify, [row["feedback_id"] for row in rows]))
        results = []
        for row in rows:
            assert "answer_text" not in row and "initial_fit" not in row
            key = row["feedback_id"]
            if key.startswith("variant-"):
                assert not verify and "different_variant" in prompt
                results.append(dict(feedback_id=key, complaint_fit="review", evidence=row["text"],
                    basis="different_variant", category="not_about_product", confidence="medium",
                    reason=f'Просим сверить «{row["text"]}» с названием товара.'))
                continue
            fit = "no" if key == "negative" else ("yes" if verify and key != "uncertain" else "review")
            quote = "посторонняя цитата" if key == "invented" else "На куртке разошёлся шов"
            results.append(dict(feedback_id=key, complaint_fit=fit, evidence=quote, basis="direct",
                confidence="medium" if key.startswith("medium") else ("low" if key == "weak" else "high"),
                category="spam_ad_text" if verify and key == "disagreement" else "not_about_product",
                reason=f"На карточке стекла обсуждается одежда «{quote}»."))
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

    def test_two_pass_and_negative_cache(self):
        raw = _normalize_feedback_row({"id":"excluded","text":"Только доставка", "excludedFromRating":{
            "isExcluded":True,"reasons":["notProduct"]}})
        rows = [feedback(k) for k in ("verified", "negative", "weak", "uncertain", "disagreement", "invented")]
        rows += [raw, feedback("tags", text="", review_tags=["Качество"]), feedback("old", has_newer_feedback=True)]
        counts = Counter()
        results = self.block._analyze_rows(rows, counts)
        self.assertEqual([r["feedback_id"] for r in results], ["verified"])
        self.assertEqual([x for verify, keys in self.provider.batches if verify for x in keys],
                         ["verified", "weak", "uncertain", "disagreement", "invented"])
        self.assertEqual(sum(counts.values()), 8)
        self.assertEqual(counts["category_disagreement"], 1)
        self.assertEqual(counts["unverified_quote"], 1)
        before = len(self.provider.batches)
        self.block._analyze_rows([rows[1]], counts)
        self.assertEqual(len(self.provider.batches), before)
        self.assertEqual(counts["unchanged_negative"], 1)
        self.block._analyze_rows([dict(rows[1], pros="уточнение")], counts)
        self.ai.save_prompt({"prompt": "custom", "model": MODEL})
        self.block._analyze_rows([rows[1]], counts)
        self.assertEqual(len(self.provider.batches), before + 2)
        frozen = {"ai_by_id": {"verified": results[0]}}
        self.assertFalse(policy.validate_selection(frozen, dict(rows[0], answer_text="Спасибо")))
        for changes in (dict(text="Товар"), dict(nm_id=1), dict(excluded_from_rating=True), dict(review_tags=["Брак"])):
            self.assertTrue(policy.validate_selection(frozen, dict(rows[0], **changes)))
        self.assertTrue(policy.validate_selection({}, rows[0]))

    def test_broader_selection_priority_and_quota(self):
        self.source.rows = [feedback(k) for k in ("medium1", "medium2", "medium3", "verified")]
        requests = []
        def fake_submit(payload):
            ids = payload["feedback_ids"]
            requests.append(ids)
            return {"aggregate": {"submitted_count": len(ids)}, "rows": [
                {"feedback_id": key, "submitted": True, "submit_clicked": True} for key in ids]}
        self.complaints.submit_runner = fake_submit
        self.block.store.save_schedules([{"id":"daily", "enabled":True, "hard_cap_per_run": 5}])
        schedule = self.block.store.read()["schedules"][0]
        self.block._start_run(schedule, trigger_source="scheduled", due_at=NOW, async_run=False)
        run = self.block.list_runs()["runs"][0]
        self.assertEqual(requests, [["verified", "medium1", "medium2"]], run)
        self.assertEqual(run["reason_counts"]["expanded_limit"], 1)
        self.assertEqual(run["submitted_count"], 3)
        self.assertEqual({r["selection_group"] for r in run["attempts"]}, {"standard", "expanded"})

    def test_specific_review_grounds_and_evidence(self):
        def evaluate(text, basis, category, product="Защитное стекло iPhone 17 Pro",
                     first=None, second=None, changes=None):
            row = feedback("f", product_name=product, text=text)
            result = dict(feedback_id="f", category=category, confidence="medium", basis=basis, evidence=text,
                          complaint_fit="review", reason=f"Просим проверить «{text}».")
            pair = policy.paired_result(row, {**result, **(first or {})}, {**result, **(second or {})})
            frozen = {"ai_by_id": {"f": pair}}
            return policy.validate_selection(frozen, {**row, **(changes or {})}), pair, row
        model = ("Заказала на 18 про", "different_model", "not_about_product")
        empty = ("В упаковке нет стекла", "no_product", "other")
        for case in (model, empty):
            blocker, result, row = evaluate(*case)
            self.assertFalse(blocker, result)
            self.assertIn(f"«{case[0]}»", result["reason"])
            self.assertEqual(result["selection_group"], "expanded")
            for invalid in ({"complaint_fit":"no"}, {"confidence":"low"}, {"category":"spam_ad_text"},
                            {"basis":"direct"}, {"reason":"Жалобу не подавать"}, {"evidence":"другая фраза"}):
                self.assertTrue(evaluate(*case, first=invalid)[0])
                self.assertTrue(evaluate(*case, second=invalid)[0])
            self.assertTrue(evaluate(*case, changes=dict(excluded_from_rating=True))[0])
        for title in ("Стекло iPhone 17 Pro/18 Pro", "Стекло iPhone 18 Pro", "Защитное стекло"):
            self.assertTrue(evaluate(*model, product=title)[0])
        for text in ("На 18 день треснуло", "Не подошло", "На 17 про"):
            self.assertTrue(evaluate(text, *model[1:])[0])
        for text in ("Пришло битое", "Не было салфеток", "Не пустая коробка", "Сломалось при установке"):
            self.assertTrue(evaluate(text, *empty[1:])[0])
        for text, case, quote in (
            ("Не пустая коробка", empty, "пустая коробка"),
            ("У стекла нет олеофобного покрытия. Упаковка хорошая.", empty, "стекла нет"),
            ("Внутри коробки нет стекла для камеры, а стекло для экрана на месте.", empty, "нет стекла"),
            ("В упаковке нет стекла для камеры", empty, "В упаковке нет стекла"),
            ("В упаковке нет стекла, стекло было в чехле", empty, "В упаковке нет стекла"),
            ("В коробке нет стекла, но второе стекло целое", empty, "нет стекла"),
            ("Самого стекла нет, оно маленькое", empty, "стекла нет"),
            ("Написано, что подходит на 18 про", model, "на 18 про"),
            ("Брала на 18 про, а раньше на 17 про", model, "на 18 про"),
            ("Выслали не на 18 про", model, "на 18 про"),
        ):
            partial = dict(evidence=quote)
            self.assertTrue(evaluate(text, *case[1:], first=partial, second=partial)[0], text)
        self.assertTrue(evaluate("На 13 про", *model[1:], product="Стекло iPhone 13/13 Pro/14/17e")[0])
        self.assertTrue(evaluate("отлично", "direct", "other", second={"complaint_fit":"yes"})[0])
        direct = ("На куртке шов", "direct", "not_about_product")
        self.assertTrue(evaluate(*direct)[0])
        self.assertFalse(evaluate(*direct, first={"complaint_fit":"yes"})[0])
        self.assertFalse(evaluate(*direct, second={"complaint_fit":"yes"})[0])
        self.assertTrue(evaluate(model[0], *direct[1:], first={"complaint_fit":"yes"})[0])
        for title in ("Стекло iPhone 17 Pro / Pro Max", "Стекло iPhone 17 Pro и 17 Pro Max"):
            self.assertTrue(evaluate("Для iPhone 17 Pro Max края отходят", *model[1:], product=title)[0])
        final = {"complaint_fit":"yes", "confidence":"high"}
        self.assertTrue(evaluate(*direct, first={"evidence":"Выдуманная фраза"}, second=final)[0])
        self.assertTrue(evaluate(*direct, first={"evidence":"куртке"},
                                 second=dict(final, evidence="шов", reason="Описание «шов»"))[0])
        for text, quote in (("Пришла пустая коробка", "пустая коробка"), ("В упаковке нет стекла", "нет стекла")):
            high = dict(final, evidence=quote, reason=f"Проверить «{quote}»")
            self.assertEqual(evaluate(text, *direct[1:], first=high, second=high)[0], "no_product_basis_required")
        abuse = dict(final, evidence="вы идиоты", reason="Оскорбление «вы идиоты».")
        blocker, data, _ = evaluate("Пришла пустая коробка, вы идиоты!", "direct", "threats_insults",
                                    first=abuse, second=abuse)
        self.assertFalse(blocker)
        self.assertEqual(data["selection_group"], "standard")
        for text in ("Пришла пустая коробка", "В упаковке нет стекла", "Всё есть, а самого стекла нет"):
            self.assertFalse(evaluate(text, *empty[1:])[0], text)

    def test_selection_in_journal_and_measured_outcomes(self):
        from apps.seller_portal_feedbacks_complaint_dry_run_plan import build_candidate_records
        rows = [feedback("medium1"), feedback("verified")]
        decisions = self.block._analyze_rows(rows, Counter())
        indexed = {r["feedback_id"]: r for r in decisions}
        candidates = build_candidate_records(rows, indexed, list(indexed))
        for row, candidate in zip(rows, candidates):
            record = submit.journal_record_for_submit(row, candidate, {}, status="waiting_response", run_id="fixture")
            self.complaints.journal.create_or_update(record)
        self.complaints.journal.create_or_update(_record("legacy", "старый", "Другое"))
        self.complaints.journal.update_status("medium1", status="satisfied", status_sync_run_id="fixture")
        data = self.complaints.journal.list_records()
        expanded = next(x for x in data if x["feedback_id"] == "medium1")
        self.assertEqual((expanded["selection_group"], expanded["initial_fit"], expanded["selection_model"]),
                         ("expanded", "review", MODEL))
        self.assertEqual(len(expanded["selection_prompt_sha256"]), 64)
        summary = complaints._summary(data)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["by_selection"]["expanded"]["satisfied"], 1)
        self.assertEqual(summary["by_selection"]["standard"]["waiting_response"], 1)
        self.assertEqual(sum(sum(v.values()) for v in summary["by_selection"].values()), 2)

    def test_single_verdict_requires_independent_fact_and_fresh_version(self):
        glass = "Стекло антишпион для iPhone 17 Pro"
        variant = "Пришло обычное глянцевое стекло по цене анти шпиона"
        def check(text, basis, title=glass, **changes):
            row = feedback("id", text=text, product_name=title, excluded_from_rating=False)
            vote = dict(feedback_id="id", complaint_fit="review", evidence=text, basis=basis,
                        category="other" if basis == "no_product" else "not_about_product",
                        confidence="medium", reason=f"Проверьте «{text}».")
            return policy.fact_checked_result(row, {**vote, **changes}), row

        for text, basis in ((variant, "different_variant"), ("В упаковке нет стекла", "no_product"),
                            ("Заказала на 18 про", "different_model")):
            result, row = check(text, basis)
            self.assertIsNotNone(result, text)
            frozen = {"ai_by_id": {"id": result}}
            self.assertEqual((result["verification"], result["selection_group"]), ("fact", "expanded"))
            self.assertFalse(policy.validate_selection(frozen, dict(row, is_answered=True)))
            self.assertTrue(policy.validate_selection(frozen, dict(row, text=text + " Исправлено")))
            for changes in (dict(complaint_fit="no"), dict(confidence="low"), dict(evidence="Чужая цитата"),
                            dict(feedback_id="other"), dict(reason="Жалобу не подавать")):
                self.assertIsNone(check(text, basis, **changes)[0])
            negative = dict(result, reason="Нет оснований для жалобы. Личный опыт покупателя")
            self.assertFalse(policy.fact_checked_result(row, negative))
            for initial, final in ((negative, result), (result, negative)):
                self.assertTrue(policy.decision_blocker(row, policy.paired_result(row, initial, final)))
            for changes in (dict(excluded_from_rating=True), dict(excluded_from_rating=None),
                            dict(is_followup=True), dict(has_newer_feedback=True)):
                self.assertIsNone(policy.fact_checked_result(dict(row, **changes), result))
        for text in ("Антишпион не работает", "Пришло как обычное стекло вместо антишпиона",
                     "Не пришло обычное стекло вместо антишпиона", "Возможно, " + variant,
                     "Как будто " + variant, "В прошлый раз " + variant, variant + "?"):
            self.assertIsNone(check(text, "different_variant")[0], text)
        self.assertFalse(check("Думала, что " + variant + ", но ошиблась", "different_variant", evidence=variant)[0])
        self.assertFalse(check("Пустая коробка. Стекло лежало отдельно", "no_product", evidence="Пустая коробка")[0])
        for title in ("Обычное стекло", "Стекло без антишпиона", "Стекло обычное / антишпион"):
            self.assertIsNone(check(variant, "different_variant", title)[0])
        self.assertIsNone(check("Не заказала на 18 про", "different_model")[0])
        self.assertIsNone(check("В упаковке нет стекла для камеры", "no_product")[0])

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
            self.assertEqual(candidates[0]["ai"]["verification"], "fact")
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
        self.assertEqual([call.args[0].target_feedback_id for call in clicks.call_args_list], ["unresolved", "variant-live"])
        sync.assert_called_once()
        self.assertFalse(self.block.store.read()["schedules"][0]["last_success_at"])
        self.assertEqual(len(refreshed.calls), 3)
        for request in refreshed.calls:
            self.assertEqual((request["date_from"], request["date_to"], request["is_answered"]),
                             ("2026-05-08", "2026-05-08", "all"))
        audit = result["selection_audit"]
        self.assertNotIn("cases", audit)
        self.assertEqual([audit[k] for k in ("analyzed", "shortlisted", "facts", "second_pass")], [4, 3, 1, 2])
        cases = self.block.get_run(result["run_id"])["run"]["selection_audit"]["cases"]
        self.assertEqual({r["feedback_id"]: r["result"] for r in cases},
                         {"negative": "no_violation", "variant-live": "expanded", "stale": "standard", "unresolved": "standard"})
        self.assertNotIn("стекло", json.dumps(cases, ensure_ascii=False))
        journal = self.complaints.journal
        summary = complaints._summary(journal.list_records())
        self.assertEqual(summary["by_verification"]["fact"]["waiting_response"], 1)
        response = {"session": {"live_supplier_context": {"supplier_id": "seller"}}}
        _apply_status_updates(response, journal, journal.list_records(), {"answered": {"rows": [
            {"feedback_id": "variant-live", "decision_label": "approved"}]}}, run_id="wb", strict_identity=True)
        summary = complaints._summary(journal.list_records())
        self.assertEqual(summary["by_basis"]["different_variant"]["satisfied"], 1)
        self.assertEqual(summary["by_category"][ai.CATEGORY_LABELS["not_about_product"]]["satisfied"], 1)
        self.assertEqual(summary["by_verification"]["fact"]["waiting_response"], 0)
        self.assertEqual(summary["by_selection"]["expanded"]["satisfied"], 1)

    def test_distinct_skip_counts(self):
        counts = _attempt_counters([{"action": "already_journaled_confirmed"}, {"action": "skipped_expanded_limit"}],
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
