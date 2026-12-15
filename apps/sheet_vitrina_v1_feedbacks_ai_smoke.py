"""Smoke-check feedbacks AI prompt storage and analyze routes."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import threading
from typing import Any, Mapping
from urllib import error, request as urllib_request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.adapters.registry_upload_http_entrypoint import (  # noqa: E402
    DEFAULT_SHEET_FEEDBACKS_AI_ANALYZE_PATH,
    DEFAULT_SHEET_FEEDBACKS_AI_PROMPT_PATH,
    DEFAULT_SHEET_OPERATOR_UI_PATH,
    DEFAULT_SHEET_PLAN_PATH,
    DEFAULT_SHEET_STATUS_PATH,
    DEFAULT_UPLOAD_PATH,
    build_registry_upload_http_server,
)
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint  # noqa: E402
from packages.application.sheet_vitrina_v1_feedbacks_ai import (  # noqa: E402
    CATEGORY_LABELS,
    STARTER_PROMPT,
    SheetVitrinaV1FeedbacksAiBlock,
    analysis_json_schema,
)
from packages.contracts.registry_upload_http_entrypoint import RegistryUploadHttpEntrypointConfig  # noqa: E402

NOW = datetime(2026, 4, 29, 9, 0, tzinfo=timezone.utc)


class FakeAiProvider:
    def __init__(self, *, fail: bool = False, models_fail: bool = False) -> None:
        self.fail = fail
        self.models_fail = models_fail
        self.calls: list[dict[str, Any]] = []

    def list_models(self) -> list[str]:
        if self.models_fail:
            raise RuntimeError("models endpoint unavailable in fixture")
        return ["gpt-6.3-astra", "gpt-5.5", "gpt-5.4-mini", "gpt-5", "gpt-5-mini"]

    def analyze_batch(
        self,
        *,
        prompt: str,
        model: str,
        rows: list[Mapping[str, Any]],
        schema: Mapping[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        self.calls.append(
            {
                "prompt_length": len(prompt),
                "model": model,
                "row_count": len(rows),
                "schema_type": schema.get("type"),
                "rows": [dict(row) for row in rows],
            }
        )
        if self.fail:
            return [{"feedback_id": "unexpected", "complaint_fit": "yes"}], {"model": "fake"}
        results = []
        for index, row in enumerate(rows):
            fit = "yes" if index == 0 else ("review" if index == 1 else "no")
            category = "profanity" if fit == "yes" else ("not_about_product" if fit == "review" else "other")
            confidence = "high" if fit == "yes" else ("medium" if fit == "review" else "low")
            results.append(
                {
                    "feedback_id": str(row["feedback_id"]),
                    "complaint_fit": fit,
                    "complaint_fit_label": {"yes": "Да", "review": "Проверить", "no": "Нет"}[fit],
                    "category": category,
                    "category_label": {
                        "profanity": "Нецензурная лексика",
                        "not_about_product": "Отзыв не относится к товару",
                        "other": "Другое",
                    }[category],
                    "reason": {
                        "yes": "В отзыве присутствует нецензурная лексика, что нарушает правила публикации отзывов.",
                        "review": "Просим проверить отзыв: покупатель описывает доставку/получение заказа, а не свойства товара.",
                        "no": "Жалобу не подавать: отзыв содержит обычную претензию к товару.",
                    }[fit],
                    "confidence": confidence,
                    "confidence_label": {"high": "Высокая", "medium": "Средняя", "low": "Низкая"}[confidence],
                    "evidence": "фрагмент",
                }
            )
        return results, {"model": model, "response_id": "fake-response"}


def main() -> None:
    _assert_wb_category_schema_and_prompt()
    with TemporaryDirectory(prefix="sheet-vitrina-feedbacks-ai-") as tmp:
        runtime_dir = Path(tmp) / "runtime"
        fake_provider = FakeAiProvider()
        block = SheetVitrinaV1FeedbacksAiBlock(
            runtime_dir=runtime_dir,
            provider=fake_provider,
            now_factory=lambda: NOW,
            min_analyze_interval_seconds=0,
        )
        initial = block.get_prompt()
        if initial.get("status") != "missing" or not initial.get("starter_prompt"):
            raise AssertionError(f"initial prompt must expose missing status and starter prompt: {initial}")
        if initial.get("model") != "gpt-6.3-astra" or "gpt-5.5" not in (initial.get("available_models") or []):
            raise AssertionError(f"initial prompt must expose default model and discovered models: {initial}")
        if initial.get("preferred_models", [None])[0] != "gpt-6.3-astra" or initial.get("model_discovery_status") != "available":
            raise AssertionError(f"initial prompt must expose preferred/discovery metadata: {initial}")
        if (initial.get("analysis_limits") or {}).get("max_rows_per_run") != 3:
            raise AssertionError(f"initial prompt must expose AI row cap, got: {initial}")
        try:
            block.save_prompt({"prompt": ""})
        except ValueError:
            pass
        else:
            raise AssertionError("empty prompt must be rejected")
        try:
            block.save_prompt({"prompt": "Разбери отзывы по правилам.", "model": "not-a-model"})
        except ValueError as exc:
            if "model is not available" not in str(exc):
                raise AssertionError(f"invalid model must fail clearly, got: {exc}") from exc
        else:
            raise AssertionError("invalid model must be rejected")
        saved = block.save_prompt({"prompt": "Разбери отзывы по правилам.", "model": "gpt-5.5"})
        if saved.get("status") != "ready" or saved.get("prompt") != "Разбери отзывы по правилам." or saved.get("model") != "gpt-5.5":
            raise AssertionError(f"saved prompt payload mismatch: {saved}")
        analysis = block.analyze({"rows": _rows()})
        if analysis.get("contract_name") != "sheet_vitrina_v1_feedbacks_ai_analysis":
            raise AssertionError(f"analysis contract mismatch: {analysis}")
        if [item["complaint_fit"] for item in analysis["results"]] != ["yes", "review", "no"]:
            raise AssertionError(f"analysis result order/mapping mismatch: {analysis}")
        if analysis["results"][0]["category_label"] != "Нецензурная лексика":
            raise AssertionError(f"category label mismatch: {analysis}")
        if analysis["results"][1]["category_label"] != "Отзыв не относится к товару" or "Опишите ситуацию" not in initial["starter_prompt"]:
            raise AssertionError(f"WB category/prompt semantics mismatch: {analysis} {initial}")
        if not analysis["results"][0]["reason"].startswith("В отзыве присутствует"):
            raise AssertionError(f"yes/review reason must be ready complaint text: {analysis}")
        if fake_provider.calls[-1]["model"] != "gpt-5.5" or analysis["meta"]["model"] != "gpt-5.5":
            raise AssertionError(f"selected model must be passed to provider and metadata: {fake_provider.calls} {analysis}")
        provider_rows = fake_provider.calls[-1]["rows"]
        if provider_rows[1].get("review_tags") != ["Плохое качество"] or provider_rows[1].get("tag_source") != "official_wb_api":
            raise AssertionError(f"review_tags must be normalized and passed to provider, got: {provider_rows}")
        try:
            block.analyze({"rows": _rows() + [_extra_row()]})
        except ValueError as exc:
            if "at most 3 items" not in str(exc):
                raise AssertionError(f"AI row cap must surface clearly, got: {exc}") from exc
        else:
            raise AssertionError("AI row cap must reject too many rows")

        fallback = SheetVitrinaV1FeedbacksAiBlock(
            runtime_dir=runtime_dir / "fallback",
            provider=FakeAiProvider(models_fail=True),
            now_factory=lambda: NOW,
            min_analyze_interval_seconds=0,
        )
        fallback_prompt = fallback.get_prompt()
        if fallback_prompt.get("model_discovery_status") != "fallback" or fallback_prompt.get("available_models")[:3] != ["gpt-6.3-astra", "gpt-5-mini", "gpt-5"]:
            raise AssertionError(f"models endpoint failure must expose safe fallback allowlist: {fallback_prompt}")

        failing = SheetVitrinaV1FeedbacksAiBlock(
            runtime_dir=runtime_dir,
            provider=FakeAiProvider(fail=True),
            now_factory=lambda: NOW,
            min_analyze_interval_seconds=0,
        )
        try:
            failing.analyze({"rows": _rows()[:1]})
        except Exception as exc:
            if "unexpected feedback_id" not in str(exc):
                raise AssertionError(f"invalid provider output must be surfaced clearly, got: {exc}") from exc
        else:
            raise AssertionError("invalid provider output must fail")

        bad_reason = SheetVitrinaV1FeedbacksAiBlock(
            runtime_dir=runtime_dir / "bad-reason",
            provider=BadReasonProvider(),
            now_factory=lambda: NOW,
            min_analyze_interval_seconds=0,
        )
        bad_reason.save_prompt({"prompt": STARTER_PROMPT, "model": "gpt-5.5"})
        try:
            bad_reason.analyze({"rows": _rows()[:1]})
        except Exception as exc:
            if "non-actionable complaint description" not in str(exc):
                raise AssertionError(f"bad reason text must fail clearly, got: {exc}") from exc
        else:
            raise AssertionError("bad reason text must be rejected")

        old_category = SheetVitrinaV1FeedbacksAiBlock(
            runtime_dir=runtime_dir / "old-category",
            provider=OldCategoryProvider(),
            now_factory=lambda: NOW,
            min_analyze_interval_seconds=0,
        )
        old_category.save_prompt({"prompt": STARTER_PROMPT, "model": "gpt-5.5"})
        try:
            old_category.analyze({"rows": _rows()[:1]})
        except Exception as exc:
            if "invalid category" not in str(exc):
                raise AssertionError(f"old category ids must fail clearly, got: {exc}") from exc
        else:
            raise AssertionError("old internal category id must be rejected")

        tag_contradiction = SheetVitrinaV1FeedbacksAiBlock(
            runtime_dir=runtime_dir / "tag-contradiction",
            provider=TagContradictionProvider(),
            now_factory=lambda: NOW,
            min_analyze_interval_seconds=0,
        )
        tag_contradiction.save_prompt({"prompt": STARTER_PROMPT, "model": "gpt-5.5"})
        try:
            tag_contradiction.analyze({"rows": [_rows()[1]]})
        except Exception as exc:
            if "contradicts review_tags" not in str(exc):
                raise AssertionError(f"tag contradiction must fail clearly, got: {exc}") from exc
        else:
            raise AssertionError("reason that says text is absent while tags exist must be rejected")

        entrypoint = RegistryUploadHttpEntrypoint(
            runtime_dir=runtime_dir,
            now_factory=lambda: NOW,
            feedbacks_ai_block=block,
        )
        config = RegistryUploadHttpEntrypointConfig(
            host="127.0.0.1",
            port=_reserve_free_port(),
            upload_path=DEFAULT_UPLOAD_PATH,
            sheet_plan_path=DEFAULT_SHEET_PLAN_PATH,
            sheet_refresh_path="/v1/sheet-vitrina-v1/refresh",
            sheet_status_path=DEFAULT_SHEET_STATUS_PATH,
            sheet_operator_ui_path=DEFAULT_SHEET_OPERATOR_UI_PATH,
            runtime_dir=runtime_dir,
        )
        server = build_registry_upload_http_server(config, entrypoint=entrypoint)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{config.port}"
            prompt_status, prompt_payload = _get_json(f"{base_url}{DEFAULT_SHEET_FEEDBACKS_AI_PROMPT_PATH}")
            if prompt_status != 200 or prompt_payload.get("status") != "ready":
                raise AssertionError(f"GET prompt route mismatch: {prompt_status} {prompt_payload}")
            empty_status, empty_payload = _post_json(f"{base_url}{DEFAULT_SHEET_FEEDBACKS_AI_PROMPT_PATH}", {"prompt": ""})
            if empty_status != 422 or "prompt" not in str(empty_payload.get("error") or ""):
                raise AssertionError(f"empty prompt route must return 422, got: {empty_status} {empty_payload}")
            invalid_model_status, invalid_model_payload = _post_json(
                f"{base_url}{DEFAULT_SHEET_FEEDBACKS_AI_PROMPT_PATH}",
                {"prompt": "ok", "model": "bad-model"},
            )
            if invalid_model_status != 422 or "model" not in str(invalid_model_payload.get("error") or ""):
                raise AssertionError(f"invalid model route must return 422, got: {invalid_model_status} {invalid_model_payload}")
            analyze_status, analyze_payload = _post_json(f"{base_url}{DEFAULT_SHEET_FEEDBACKS_AI_ANALYZE_PATH}", {"rows": _rows()})
            if analyze_status != 200 or len(analyze_payload.get("results") or []) != 3:
                raise AssertionError(f"AI analyze route mismatch: {analyze_status} {analyze_payload}")
            if analyze_payload.get("meta", {}).get("model") != "gpt-5.5":
                raise AssertionError(f"AI analyze route must expose selected model, got: {analyze_payload}")
            capped_status, capped_payload = _post_json(
                f"{base_url}{DEFAULT_SHEET_FEEDBACKS_AI_ANALYZE_PATH}",
                {"rows": _rows() + [_extra_row()]},
            )
            if capped_status != 422 or "at most 3 items" not in str(capped_payload.get("error") or ""):
                raise AssertionError(f"AI analyze route must reject too many rows, got: {capped_status} {capped_payload}")
        finally:
            server.shutdown()
            thread.join(timeout=5)

    print("sheet-vitrina-v1-feedbacks-ai-smoke passed")


def _assert_wb_category_schema_and_prompt() -> None:
    old_categories = {
        "too_little_information",
        "product_quality_claim",
        "wb_delivery_or_pickup_point",
        "wrong_product_or_media",
        "competitor_suspicion",
        "profanity_or_insult",
        "links_contacts_ads",
    }
    expected_categories = {
        "competitor_review",
        "other",
        "not_about_product",
        "spam_ad_text",
        "profanity",
        "political_context",
        "threats_insults",
        "unrelated_media",
        "obscene_media",
        "spam_ad_media",
    }
    if set(CATEGORY_LABELS) != expected_categories:
        raise AssertionError(f"category enum must match WB categories exactly: {CATEGORY_LABELS}")
    if old_categories & set(CATEGORY_LABELS):
        raise AssertionError(f"old internal categories must not remain: {CATEGORY_LABELS}")
    schema = analysis_json_schema()
    result_schema = schema["properties"]["results"]["items"]["properties"]
    if set(result_schema["category"]["enum"]) != expected_categories:
        raise AssertionError(f"schema category enum mismatch: {result_schema['category']['enum']}")
    if set(result_schema["category_label"]["enum"]) != set(CATEGORY_LABELS.values()):
        raise AssertionError(f"schema category labels must be exact WB labels: {result_schema['category_label']['enum']}")
    forbidden_text = [
        "too_little_information",
        "product_quality_claim",
        "wb_delivery_or_pickup_point",
        "wrong_product_or_media",
        "Недостаточно данных =",
        "Претензия к товару =",
        "Доставка, ПВЗ или логистика WB =",
    ]
    if any(fragment in STARTER_PROMPT for fragment in forbidden_text):
        raise AssertionError("starter prompt must not present old categories as selectable categories")
    if "Опишите ситуацию" not in STARTER_PROMPT or "reason = готовый короткий текст" not in STARTER_PROMPT:
        raise AssertionError("starter prompt must define reason as WB complaint description text")
    if "category=other" not in STARTER_PROMPT or "Недостаточно данных" not in STARTER_PROMPT:
        raise AssertionError("starter prompt must force weak/empty cases into WB category other")
    for fragment in ("review_tags", "отзыв НЕ пустой", "тег: Плохое качество", "товарный тег"):
        if fragment not in STARTER_PROMPT:
            raise AssertionError(f"starter prompt must explain WB review tags, missing {fragment!r}")


class BadReasonProvider(FakeAiProvider):
    def analyze_batch(
        self,
        *,
        prompt: str,
        model: str,
        rows: list[Mapping[str, Any]],
        schema: Mapping[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return [
            {
                "feedback_id": str(rows[0]["feedback_id"]),
                "complaint_fit": "yes",
                "complaint_fit_label": "Да",
                "category": "other",
                "category_label": "Другое",
                "reason": "Недостаточно данных.",
                "confidence": "low",
                "confidence_label": "Низкая",
                "evidence": "",
            }
        ], {"model": model, "response_id": "bad-reason"}


class OldCategoryProvider(FakeAiProvider):
    def analyze_batch(
        self,
        *,
        prompt: str,
        model: str,
        rows: list[Mapping[str, Any]],
        schema: Mapping[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return [
            {
                "feedback_id": str(rows[0]["feedback_id"]),
                "complaint_fit": "yes",
                "complaint_fit_label": "Да",
                "category": "product_quality_claim",
                "category_label": "Претензия к товару",
                "reason": "Просим проверить отзыв: покупатель описывает получение заказа, а не свойства товара.",
                "confidence": "medium",
                "confidence_label": "Средняя",
                "evidence": "фрагмент",
            }
        ], {"model": model, "response_id": "old-category"}


class TagContradictionProvider(FakeAiProvider):
    def analyze_batch(
        self,
        *,
        prompt: str,
        model: str,
        rows: list[Mapping[str, Any]],
        schema: Mapping[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return [
            {
                "feedback_id": str(rows[0]["feedback_id"]),
                "complaint_fit": "no",
                "complaint_fit_label": "Нет",
                "category": "other",
                "category_label": "Другое",
                "reason": "Жалобу не подавать: отзыв без текста и описания.",
                "confidence": "low",
                "confidence_label": "Низкая",
                "evidence": "",
            }
        ], {"model": model, "response_id": "tag-contradiction"}


def _rows() -> list[dict[str, Any]]:
    return [
        {
            "feedback_id": "fb-1",
            "created_at": "2026-04-29T07:00:00Z",
            "rating": 1,
            "text": "Мат и оскорбления",
            "pros": "",
            "cons": "",
            "nm_id": 123,
            "product_name": "Товар",
            "supplier_article": "A-1",
            "is_answered": False,
            "answer_text": "",
        },
        {
            "feedback_id": "fb-2",
            "created_at": "2026-04-28T07:00:00Z",
            "rating": 2,
            "text": "",
            "review_tags": ["плохое качество", "Плохое качество"],
            "tag_source": "official_wb_api",
            "pros": "",
            "cons": "",
            "nm_id": 124,
            "product_name": "Товар",
            "supplier_article": "A-2",
            "is_answered": False,
            "answer_text": "",
        },
        {
            "feedback_id": "fb-3",
            "created_at": "2026-04-27T07:00:00Z",
            "rating": 3,
            "text": "Не подошёл размер",
            "pros": "",
            "cons": "Размер",
            "nm_id": 125,
            "product_name": "Товар",
            "supplier_article": "A-3",
            "is_answered": True,
            "answer_text": "Ответ",
        },
    ]


def _extra_row() -> dict[str, Any]:
    return {
        "feedback_id": "fb-4",
        "created_at": "2026-04-26T07:00:00Z",
        "rating": 4,
        "text": "Нейтральный отзыв",
        "pros": "",
        "cons": "",
        "nm_id": 126,
        "product_name": "Товар",
        "supplier_article": "A-4",
        "is_answered": False,
        "answer_text": "",
    }


def _reserve_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _get_json(url: str) -> tuple[int, dict[str, Any]]:
    request = urllib_request.Request(url, method="GET", headers={"Accept": "application/json"})
    return _send_json(request)


def _post_json(url: str, payload: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib_request.Request(
        url,
        method="POST",
        headers={"Accept": "application/json", "Content-Type": "application/json; charset=utf-8"},
        data=body,
    )
    return _send_json(request)


def _send_json(request: urllib_request.Request) -> tuple[int, dict[str, Any]]:
    try:
        with urllib_request.urlopen(request, timeout=10) as response:
            return int(response.status), json.loads(response.read().decode("utf-8"))
    except error.HTTPError as exc:
        return int(exc.code), json.loads(exc.read().decode("utf-8"))


if __name__ == "__main__":
    main()
