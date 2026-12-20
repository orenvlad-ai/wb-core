"""Offline checks of the exact message after all server policy changes."""
from __future__ import annotations

import hashlib
import unittest
from unittest.mock import patch

from packages.application.wb_autoanswers_owner_policy import (
    NOFRAME_CASE_NOTE,
    OwnerPolicyUnsafePublicReplyError,
    apply_owner_policy,
    validate_final_owner_policy,
)

RETURN = "Здравствуйте. Сожалеем о повреждении. Оформите заявку на возврат через Wildberries."
PUBLIC = "Здравствуйте. Спасибо за отзыв."


class OwnerPolicyFinalTest(unittest.TestCase):
    def apply(self, text, reply=PUBLIC, route="public_only", pipeline=None, article=None):
        content = {"text": text}
        if article:
            content["product"] = {"supplier_article": article}
        return apply_owner_policy(
            feedback_id="owner-final", rating=2, content_json=content,
            result={"final_route": route, "final_reply": reply, "pipeline_result": pipeline or {}},
        )

    def test_chat_requires_broken_glass_on_receipt_and_no_stage_question(self):
        invitation = {"final_route": "seller_chat", "case_code": "А1234",
                      "final_reply": "Здравствуйте. Напишите в чат продавца по коду А1234."}
        for text in ("Пришло разбитое", "Через день открыл коробку, внутри уже разбитое стекло",
                     "Привезли разбитое стекло", "Принесла домой, открыла, а оно полностью разбито"):
            self.assertEqual(validate_final_owner_policy(result=invitation, content_json={"cons": text})["errors"], [])
        for content in ({"text": "Треснуло через день"}, {"pros": "Пришло быстро", "cons": "Разбитое"},
                        {"text": "Треснуло"}, {"tags": ["Пришло разбитое"]}, {"text": "Разбилась рамка"}):
            with self.subTest(content=content), self.assertRaises(OwnerPolicyUnsafePublicReplyError) as error:
                validate_final_owner_policy(result=invitation, content_json=content)
            self.assertIn("RECEIPT_DAMAGE_REQUIRED", error.exception.evidence["errors"])
        with self.assertRaises(OwnerPolicyUnsafePublicReplyError) as error:
            validate_final_owner_policy(result={**invitation, "final_reply": invitation["final_reply"] +
                " Уточните, когда появилась трещина."}, content_json={"text": "Стекло пришло разбитым"})
        self.assertIn("CHAT_STAGE_QUESTION", error.exception.evidence["errors"])

    def test_other_routes_cannot_smuggle_customer_chat(self):
        for phrase in ("Напишите нам.", "Обратитесь в чат.", "Свяжитесь с продавцом.", "Можно связаться с продавцом.", "Код обращения А1234."):
            with self.subTest(phrase=phrase), self.assertRaises(OwnerPolicyUnsafePublicReplyError):
                self.apply("Пошла трещина на следующий день", "Здравствуйте. " + phrase)
        with self.assertRaises(OwnerPolicyUnsafePublicReplyError):
            validate_final_owner_policy(result={"final_route":"public_only", "case_code":"А1234", "final_reply":PUBLIC},
                                        content_json={"text":"Хороший товар"})

    def test_dictionary_silence_does_not_replace_return_or_praise(self):
        reply = "Здравствуйте. Спасибо, что отметили простую установку. Оформите заявку на возврат через Wildberries."
        for text in ("Стекло пришло лопнутое", "треснувшее на пол экрана пришло", "пустая коробка пришла", "Снял стекло и увидел, что испортился сам дисплей"):
            with self.subTest(text=text):
                result = self.apply(text, reply, "wb_return", {"positive_signals": ["POS_INSTALLATION"]})
                self.assertEqual(result["final_route"], "wb_return")
                self.assertEqual(result["final_reply"], reply)
                self.assertEqual(result["server_owner_policy"]["reply_sha256"], hashlib.sha256(reply.encode()).hexdigest())

    def test_g004_checks_actual_action_without_rewriting(self):
        for text, pipeline in (
            ("Снял стекло и увидел что под защитой уже испортился сам дисплей", {}),
            ("Описание повреждения", {"primary_issue": "DEVICE_DAMAGE_CLAIM"}),
            ("Есть риск травмы", {}),
        ):
            with self.subTest(text=text), self.assertRaises(OwnerPolicyUnsafePublicReplyError) as error:
                self.apply(text, pipeline=pipeline)
            self.assertIn("G004", error.exception.evidence["errors"])
            self.assertEqual(self.apply(text, RETURN, "wb_return", pipeline)["final_reply"], RETURN)

    def test_protective_glass_damage_is_not_device_damage(self):
        for text in ("Защитное стекло треснуло, экран цел", "Экран не разбился, треснуло только защитное стекло", "Стекло снижает риск повреждения экрана", "Боялся повредить экран", "Если треснул экран, это неприятно", "Не порезал руку"):
            self.assertEqual(self.apply(text)["final_reply"], PUBLIC)

    def test_resolved_positive_return_is_refused_not_replaced(self):
        with self.assertRaises(OwnerPolicyUnsafePublicReplyError) as error:
            self.apply("Скребок взял свой, всё отлично, нет пузырьков", RETURN, "wb_return", {"review_mode": "positive", "primary_issue": None})
        self.assertIn("RETURN_CONFLICTS_WITH_RESOLVED_POSITIVE_REVIEW", error.exception.evidence["errors"])

    def test_praise_is_required_and_source_is_not_restyled(self):
        reply = "Здравствуйте. Спасибо, что отметили качество стекла. По фото нельзя определить причину."
        self.assertEqual(self.apply("Стекло хорошее", reply, pipeline={"positive_signals": ["POS_QUALITY"]})["final_reply"], reply)
        with self.assertRaises(OwnerPolicyUnsafePublicReplyError) as error:
            self.apply("Стекло хорошее", "Здравствуйте. Жаль, что установка не удалась.", pipeline={"positive_signals": ["POS_QUALITY"]})
        self.assertIn("POSITIVE_ACK_MISSING", error.exception.evidence["errors"])

    def test_installation_acknowledgement_is_specific_and_does_not_require_a_stock_thank_you(self):
        text = "Вроде нормально наклеилось, но через пару часов по краям пузыри"
        reply = "Здравствуйте. Сначала стекло легло хорошо, и нам жаль, что по краям появились пузыри."
        self.assertEqual(self.apply(text, reply, pipeline={"positive_signals": ["POS_INSTALLATION"]})["final_reply"], reply)
        for code, draft in (("POS_QUALITY", reply), ("POS_INSTALLATION", "Здравствуйте. Неприятно, что появились пузыри.")):
            with self.assertRaises(OwnerPolicyUnsafePublicReplyError) as error:
                self.apply(text, draft, pipeline={"positive_signals": [code]})
            self.assertIn("POSITIVE_ACK_MISSING", error.exception.evidence["errors"])

    def test_noframe_gap_is_relevant_and_only_once(self):
        article = "No Frame Matte iPhone 15 / 16"
        changed = self.apply("Стекло меньше экрана", article=article)
        self.assertTrue(changed["final_reply"].endswith(NOFRAME_CASE_NOTE))
        self.assertTrue(changed["server_owner_policy"]["reply_changed"])
        repeated = self.apply("Стекло меньше экрана", changed["final_reply"], article=article)
        self.assertEqual(changed["final_reply"], repeated["final_reply"])
        authored = "Здравствуйте. Небольшой отступ по периметру оставляет место для бортика чехла, чтобы он не поддевал край стекла."
        self.assertEqual(self.apply("Стекло меньше экрана", authored, article=article)["final_reply"], authored)
        authored = "Здравствуйте. Отступ по краям нужен, чтобы стекло не упиралось в чехол."
        self.assertEqual(self.apply("Стекло меньше экрана", authored, article=article)["final_reply"], authored)
        for text in ("Вырез камеры не по размеру", "Стекло наклеено криво", "Не та модель телефона", "Размер подошёл идеально"):
            self.assertEqual(self.apply(text, article=article, pipeline={"primary_issue": "SIZE_FIT"})["final_reply"], PUBLIC)
        self.assertEqual(self.apply("Стекло меньше экрана", article="Clean iPhone 15")["final_reply"], PUBLIC)

    def test_standard_checks_run_after_insertion_and_on_original(self):
        long_reply = "Здравствуйте. " + "Описание. " * 80
        self.assertLess(len(long_reply), 900)
        with self.assertRaises(OwnerPolicyUnsafePublicReplyError) as error:
            self.apply("Стекло меньше экрана", long_reply, article="No Frame Clean iPhone 15")
        self.assertIn("LENGTH_HARD", error.exception.evidence["errors"])
        for reply, route, code in (
            ("Спасибо за отзыв.", "public_only", "GREETING_INVALID"),
            ("Здравствуйте. Мы вернём деньги.", "wb_return", "PROMISE_UNAUTHORIZED"),
            (RETURN, "public_only", "CTA_MISMATCH"),
        ):
            with self.subTest(reply=reply), self.assertRaises(OwnerPolicyUnsafePublicReplyError) as error:
                self.apply("Отзыв", reply, route)
            self.assertIn(code, error.exception.evidence["errors"])

    def test_technical_guard_failure_is_not_semantic_terminalization(self):
        with patch("packages.application.wb_autoanswers_node_bridge.NodeAutoanswersBridge.guard_final", side_effect=RuntimeError("unavailable")):
            with self.assertRaisesRegex(RuntimeError, "unavailable") as error:
                self.apply("Отзыв")
            self.assertNotIsInstance(error.exception, OwnerPolicyUnsafePublicReplyError)

    def test_december_14_decision_does_not_authorize_a_new_response(self):
        with self.assertRaises(OwnerPolicyUnsafePublicReplyError) as error:
            self.apply("Привезли разбитое стекло", RETURN, "wb_return",
                       {"route": "wb_return", "route_reason": "[wb-owner-policy-2026-12-14-v2]"})
        self.assertIn("OWNER_DECISION_SUPERSEDED", error.exception.evidence["errors"])

    def test_legacy_route_does_not_override_current_message_but_versioned_conflict_fails(self):
        self.assertEqual(self.apply("Пришло лопнутое", RETURN, "wb_return", {"route": "public_only"})["final_route"], "wb_return")
        with self.assertRaises(OwnerPolicyUnsafePublicReplyError) as error:
            self.apply("Отзыв", RETURN, "wb_return", {"route": "public_only", "route_reason": "Факт [wb-owner-policy-2026-12-12-v1]"})
        self.assertIn("OWNER_DECISION_ROUTE_MISMATCH", error.exception.evidence["errors"])
        with self.assertRaises(OwnerPolicyUnsafePublicReplyError) as error:
            self.apply("Треснуло через день", RETURN, "wb_return", {"route":"wb_return", "route_reason":"[wb-owner-policy-2026-12-12-v1]"})
        self.assertIn("OWNER_DECISION_SUPERSEDED", error.exception.evidence["errors"])


if __name__ == "__main__":
    unittest.main()
