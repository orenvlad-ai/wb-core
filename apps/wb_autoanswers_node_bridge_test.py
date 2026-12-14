#!/usr/bin/env python3
"""Free Python↔Node contract checks; no OpenAI call is possible in fixture mode."""

from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from packages.application.wb_autoanswers_node_bridge import (
    NodeAutoanswersBridge,
    NodeBoundaryError,
    build_frozen_raw_input,
)
from packages.contracts.wb_autoanswers import EVALUATION_SIGNATURE, PROMPT_BUNDLE_VERSION


class NodeBridgeTest(unittest.TestCase):
    def bridge(self) -> NodeAutoanswersBridge:
        return NodeAutoanswersBridge(env={**os.environ, "WB_AUTOANSWERS_TEST_MODE": "1"})

    def test_noframe_gap_crosses_bridge_and_server_policy_without_chat(self) -> None:
        from packages.application.wb_autoanswers_owner_policy import apply_owner_policy

        raw = {"ingestion_id": "noframe-gap", "review_id": "noframe-gap", "review_version": "1",
               "rating": 2, "text": "Стекло не по размеру, меньше экрана", "pros": "", "cons": "",
               "seller_article": "No Frame Clean iPhone 15 / 16", "nm_id": None,
               "media": {"photos": [], "video": {"present": False}}}
        data = self.bridge().run(processing_key="noframe-gap|1|1.4.2", raw_input=raw,
                                 execution_mode="fixture", fixture_scenario="noframe_gap")
        pipeline = data["pipeline"]
        self.assertEqual(pipeline["model_calls_this_run"], 1)
        self.assertGreater(pipeline["estimated_cost_usd"], 0)
        result = pipeline["result"]
        self.assertEqual(result["outcome"], "ready")
        self.assertEqual(result["route"], "public_only")
        self.assertIsNone(result["case_code"])
        self.assertIn("No Frame (без рамок)", result["final_reply"])
        transformed = apply_owner_policy(feedback_id="noframe-gap", rating=2, content_json=raw,
                                         result={"final_route": result["route"], "final_reply": result["final_reply"]})
        self.assertEqual(transformed["final_route"], "public_only")
        self.assertEqual(transformed["final_reply"], result["final_reply"])

    def test_frozen_identity_verification(self) -> None:
        result = self.bridge().verify()
        self.assertEqual(result["verified"]["artifact_count"], 28)

    def test_local_missing_kit_reply_needs_no_provider_key_and_scope_mismatch_cannot_call_provider(self) -> None:
        raw = {"ingestion_id":"local-kit", "review_id":"local-kit", "review_version":"1", "rating":1,
               "text":"", "pros":"", "cons":"", "wb_tags":["неполный комплект"],
               "media":{"photos":[],"video":{"present":False}}}
        environment = {k:v for k,v in os.environ.items() if k != "OPENAI_API_KEY"}
        bridge = NodeAutoanswersBridge(env=environment)
        result = bridge.run(processing_key="local-kit|1|1.4.2",raw_input=raw,execution_mode="live")
        self.assertEqual(result["pipeline"]["model_calls_this_run"], 0)
        self.assertEqual(result["pipeline"]["result"]["route"], "public_only")
        self.assertIsNone(result["pipeline"]["result"]["case_code"])
        with patch("packages.application.wb_autoanswers_node_bridge.is_unspecified_missing_kit_input",return_value=True):
            with self.assertRaises(NodeBoundaryError) as raised:
                bridge.run(processing_key="local-kit|1|1.4.2",raw_input={**raw,"text":"Пришло разбитое стекло"},execution_mode="live")
            self.assertEqual(raised.exception.code, "LOCAL_POLICY_SCOPE_MISMATCH")

    def test_fixture_pipeline_crosses_versioned_json_boundary(self) -> None:
        raw = {
            "ingestion_id": "python-node-1",
            "review_id": "python-node-1",
            "review_version": "1",
            "rating": 3,
            "text": "После установки остались небольшие пузыри",
            "pros": "",
            "cons": "",
            "seller_article": "(Anti-Spy) iPhone 14 Pro",
            "nm_id": 428849827,
            "media": {"photos": [], "video": {"present": False}},
        }
        data = self.bridge().run(
            processing_key="python-node-1|1|1.4.2",
            raw_input=raw,
            execution_mode="fixture",
            fixture_scenario="public_only",
        )
        pipeline = data["pipeline"]
        self.assertEqual(pipeline["result"]["route"], "public_only")
        self.assertEqual(pipeline["result"]["versions"]["classifier_prompt"], PROMPT_BUNDLE_VERSION)
        self.assertGreater(len(data["audit"]), 0)

    def test_empty_five_star_skips_before_role_call(self) -> None:
        raw = {
            "ingestion_id": "empty-five",
            "review_id": "empty-five",
            "review_version": "1",
            "rating": 5,
            "text": "",
            "pros": "",
            "cons": "",
            "media": {"photos": [], "video": {"present": False}},
        }
        data = self.bridge().run(
            processing_key="empty-five|1|1.4.2",
            raw_input=raw,
            execution_mode="fixture",
            fixture_scenario="public_only",
        )
        self.assertEqual(data["pipeline"]["result"]["outcome"], "skipped")
        self.assertEqual(data["pipeline"]["model_calls_this_run"], 0)

    def test_content_bearing_tags_and_photo_bypass_only_empty_prefilter(self) -> None:
        variants = {
            "tags": {
                "tags": ["Красивый цвет"],
                "media": [],
            },
            "photo": {
                "tags": [],
                "media": [
                    {
                        "kind": "photo",
                        "fetch_status": "downloaded",
                        "stable_full_url": "https://cdn.example/photo.jpg",
                        "stable_preview_url": "",
                    }
                ],
            },
        }
        for name, evidence in variants.items():
            with self.subTest(name=name):
                detail = {
                    "id": f"content-{name}",
                    "createdDate": "2026-07-20T00:00:00Z",
                    "productValuation": 5,
                    "text": "",
                    "pros": "",
                    "cons": "",
                    "tags": evidence["tags"],
                    "content_version": 1,
                    "productDetails": {
                        "nm_id": 428849827,
                        "supplier_article": "(Anti-Spy) iPhone 14 Pro",
                        "product_name": "Товар",
                    },
                    "answer": {"text": ""},
                    "media": evidence["media"],
                }
                raw = build_frozen_raw_input(
                    detail,
                    processing_key=f"content-{name}|1|1.4.2",
                )
                data = self.bridge().run(
                    processing_key=f"content-{name}|1|1.4.2",
                    raw_input=raw,
                    execution_mode="fixture",
                    fixture_scenario="public_only",
                )
                self.assertNotEqual(data["pipeline"]["result"]["outcome"], "skipped")
                self.assertEqual(
                    data["boundary_adapter"]["contract"],
                    "content_bearing_prefilter_adapter_v1",
                )
                self.assertFalse(data["boundary_adapter"]["frozen_bundle_changed"])

    def test_server_adapter_embeds_downloaded_photo_and_marks_unknown_sku(self) -> None:
        with TemporaryDirectory() as directory:
            photo = Path(directory) / "photo.jpg"
            photo.write_bytes(b"not-a-real-image-but-bounded")
            detail = {
                "id": "unknown",
                "createdDate": "2026-07-20T00:00:00Z",
                "productValuation": 2,
                "text": "Не подошло",
                "pros": "",
                "cons": "",
                "tags": [],
                "content_version": 1,
                "productDetails": {
                    "nm_id": 999999999,
                    "supplier_article": "UNKNOWN-SKU",
                    "product_name": "Неизвестный товар",
                },
                "answer": {"text": ""},
                "media": [
                    {
                        "kind": "photo",
                        "fetch_status": "downloaded",
                        "local_path": str(photo),
                        "source_full_url": "https://cdn.example/photo.jpg?temporary=1",
                        "source_preview_url": "",
                    }
                ],
            }
            raw = build_frozen_raw_input(detail, processing_key="unknown|1|1.4.2")
            self.assertTrue(raw["media"]["photos"][0]["local_ref"].startswith("data:image/jpeg;base64,"))
            self.assertEqual(raw["seller_article"], "UNKNOWN-SKU")
            self.assertNotIn("line", raw)
            self.assertEqual(EVALUATION_SIGNATURE[:7], "sha256:")

    def test_manual_edit_runs_untouched_frozen_final_guard(self) -> None:
        safe = self.bridge().guard_final(
            review_id="manual-1",
            review_version=1,
            route="public_only",
            case_code=None,
            reply="Здравствуйте. Понимаем, что небольшие пузыри после установки портят впечатление.",
            primary_issue=None,
        )
        self.assertTrue(safe["passed"], safe["errors"])
        unsafe = self.bridge().guard_final(
            review_id="manual-2",
            review_version=1,
            route="seller_chat",
            case_code="WB-A123",
            reply="Напишите в чат продавца по коду WB-A123 и приложите фото доказательств.",
            primary_issue="SERVICE_GUARANTEE",
        )
        self.assertFalse(unsafe["passed"])
        self.assertTrue(unsafe["errors"])

    def test_partial_provider_usage_crosses_failed_node_boundary(self) -> None:
        runner = Path(__file__).resolve().parent / "fixtures" / "wb_autoanswers_node_partial_error.mjs"
        bridge = NodeAutoanswersBridge(runner_path=runner, env=os.environ)
        with self.assertRaises(NodeBoundaryError) as raised:
            bridge.run(
                processing_key="partial|1|1.4.2",
                raw_input={"review_id": "partial", "review_version": "1"},
            )
        self.assertEqual(raised.exception.code, "OPENAI_OUTPUT_NOT_JSON")
        self.assertEqual(raised.exception.partial_cost_usd, 0.03125)
        self.assertEqual(raised.exception.partial_role_calls, 1)
        self.assertEqual(
            raised.exception.partial_usage["classifier"]["input_tokens"],
            100,
        )

    def test_invalid_child_json_exposes_only_digest_diagnostics(self) -> None:
        runner = (
            Path(__file__).resolve().parent
            / "fixtures"
            / "wb_autoanswers_node_opaque_exit.mjs"
        )
        bridge = NodeAutoanswersBridge(runner_path=runner, env=os.environ)
        with self.assertRaises(NodeBoundaryError) as raised:
            bridge.run(
                processing_key="opaque|1|1.4.2",
                raw_input={"review_id": "opaque", "review_version": "1"},
            )
        self.assertEqual(raised.exception.code, "node_process_exit_1")
        self.assertTrue(raised.exception.retryable)
        self.assertEqual(raised.exception.diagnostics["returncode"], 1)
        self.assertGreater(raised.exception.diagnostics["stderr_bytes"], 0)
        self.assertEqual(len(raised.exception.diagnostics["stderr_sha256"]), 64)
        self.assertNotIn("stderr_text", raised.exception.diagnostics)
        self.assertNotIn("stderr_raw", raised.exception.diagnostics)


if __name__ == "__main__":
    unittest.main(verbosity=2)
