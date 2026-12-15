"""Eligibility for scheduled WB complaints. No I/O or seller-side effects."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Mapping

POLICY_VERSION = "wb-complaints-v3"
EXPANDED_LIMIT = 2
BASES = ("direct", "different_model", "no_product", "none")
GROUP_LABELS = {"standard": "Основной", "expanded": "Расширенный"}
TEXT_CATEGORIES = ("threats_insults", "profanity", "spam_ad_text", "not_about_product")
CONTENT_FIELDS = (
    "feedback_id", "created_at", "product_valuation", "nm_id", "supplier_article",
    "product_name", "text", "pros", "cons", "review_tags", "pros_tags", "cons_tags",
    "photo_count", "video_count", "excluded_from_rating", "rating_exclusion_reasons",
    "has_newer_feedback", "is_followup",
)


def prompt_key(prompt: str) -> str:
    return hashlib.sha256(prompt.encode()).hexdigest()


def content_key(row: Mapping[str, Any]) -> str:
    # An answer by the seller may legitimately appear between the two API reads.
    data = {key: row.get(key) for key in CONTENT_FIELDS}
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def prefilter(row: Mapping[str, Any]) -> str:
    if not row.get("feedback_id"):
        return "missing_feedback_id"
    if row.get("has_newer_feedback"):
        return "superseded_feedback"
    if row.get("excluded_from_rating") is True:
        return "already_excluded_from_rating"
    if not any(str(row.get(k) or "").strip() for k in ("text", "pros", "cons")):
        return "tags_or_media_only" if row.get("review_tags") or row.get("photo_count") or row.get("video_count") else "rating_only"
    return ""


def _normal(value: Any) -> str:
    return " ".join(str(value or "").split())


# A title is a current description, not the full compatibility list at purchase.
# Only ask WB to compare two explicit models. Never assert incompatibility.
_PHONE = re.compile(
    r"(?:(?<!\w)(?:iphone|айфон[а-я]*|на|для)|/)\s*(1[0-9])\s*"
    r"(про\s*макс|pro\s*max|про|pro|плюс|plus|mini|мини|[еe])?(?!\w)", re.I
)
_LOCATION = r"(?:внутри(?:\s+(?:упаковки|коробки|пакета))?|в\s+(?:упаковке|коробке|пакете|комплекте))"
_ABSENT = r"(?:(?:нету?|не\s+было)\s+(?:самого\s+)?(?:товара|стекла)|(?:самого\s+)?(?:товара|стекла)\s+(?:нету?|не\s+было))"
_EMPTY = re.compile(
    r"(?:^|[.,!?:…—])\s*(?:(?:а|но|мне|просто|вот|вообще|только|пришл[аои]?|получил[аи]?|приехал[аои]?)\s+)*"
    r"(?P<fact>пуст(?:ая|ую|ой|ым)\s+(?:коробк[ау]|упаковк[ау]|пакет)|"
    r"(?:коробка|упаковка|пакет)\s+(?:был[аио]?\s+)?пуст(?:ая|ой|а|о)|"
    rf"{_LOCATION}\s+{_ABSENT}|{_ABSENT}\s+{_LOCATION}|"
    r"самого\s+(?:стекла|товара)\s+(?:нету?|не\s+было)|(?:нету?|не\s+было)\s+самого\s+(?:стекла|товара))"
    r"(?:\s+(?:пришл[аои]?|приехал[аои]?))?\s*(?=$|[.,!?:…—]|[^\w\s-])", re.I
)


def _buyer_text(row):
    return " ".join(_normal(row.get(k)) for k in ("text", "pros", "cons"))


def _missing_product(row, quote):
    # The complete clause must establish absence. "У стекла нет покрытия"
    # contains "стекла нет" and still describes a product in the buyer's hands.
    if re.search(
        r"\b(?:не\s+(?:был[ао]?\s+)?пуст|думал|оказал|наш[её]л|прошл|другой\s+заказ|"
        r"накле|установил|тресн|разби|оскол|пузыр|маленьк|тонк|качество\s+стекла|"
        r"второе\s+стекло|из\s+двух|только\s+одн|на\s+месте|стекло\s+(?:есть|было|целое|пришло))",
        _buyer_text(row), re.I
    ):
        return False
    for key in ("text", "pros", "cons"):
        field = _normal(row.get(key))
        if quote in field and any(match["fact"] in quote for match in _EMPTY.finditer(field)):
            return True
    return False


def _model_context(row, quote):
    text = _buyer_text(row)
    return (different_model(row, quote) and _models(text) == _models(quote)
            and not re.search(r"\b(?:обеща|написа|указа|заявлен|описани|карточк|что\s+подходит|"
                              r"не\s+на\s+1\d|прошл|предыдущ|сравнен|раньше|прислал|выслал)", text, re.I))


def _models(text):
    aliases = {"про": "pro", "промакс": "promax", "мини": "mini", "плюс": "plus", "е": "e"}
    models = set()
    for number, variant in _PHONE.findall(text):
        value = "".join(variant.casefold().split())
        models.add((number, aliases.get(value, value)))
    return models


def different_model(row, quote):
    title = _normal(row.get("product_name"))
    claimed, listed = _models(quote), _models(title)
    if len(claimed) != 1 or not listed or not re.search(r"iphone|айфон", title, re.I):
        return False
    number, variant = next(iter(claimed))
    # A bare generation, time, size, or incidental number is ambiguous.
    if not variant and not re.search(r"(?:iphone|айфон[а-я]*)\s*" + number + r"\b", quote, re.I):
        return False
    if re.search(r"(?<!\d)" + number + r"(?!\d)", title):
        # "17 Pro / Pro Max" and "17 Pro и 17 Pro Max" may share the
        # generation or brand. Do not infer a mismatch in a compound title.
        if (not variant or not any(n == number for n, _ in listed)
                or re.search(r"[/,;|+&()]|\b(?:и|или)\b", title, re.I)
                or title.count(number) > 1):
            return False
    return claimed.isdisjoint(listed)


def _quoted(row, value):
    quote = _normal(value).strip('«»"')
    if len(quote) >= 3 and any(quote in _normal(row.get(k)) for k in ("text", "pros", "cons")):
        return quote
    return ""


def selection_group(result):
    if (result.get("basis") == "direct" and result.get("complaint_fit") == "yes"
            and result.get("confidence") == "high"):
        return "standard"
    return "expanded"


def _neutral_request(row, basis, quote):
    if basis == "different_model":
        return (f'В отзыве указано «{quote}». Название товара на карточке — «{_normal(row.get("product_name"))}». '
                'Просим проверить, относится ли оценка к модели на этой карточке.')
    if basis == "no_product":
        return f'Покупатель пишет «{quote}». Просим проверить, есть ли в отзыве оценка самого товара.'
    return ""


def decision_blocker(row: Mapping[str, Any], result: Mapping[str, Any]) -> str:
    """Same checks after both model calls and again on the fresh WB row."""
    if reason := prefilter(row):
        return reason
    if {result.get("feedback_id"), result.get("initial_feedback_id")} != {row["feedback_id"]}:
        return "wrong_feedback"
    if result.get("veto") is not False:
        return "unverified_description"
    if (result.get("complaint_fit") not in {"yes", "review"} or result.get("initial_fit") not in {"yes", "review"}
            or result.get("confidence") not in {"medium", "high"}
            or result.get("initial_confidence") not in {"medium", "high"}):
        return "not_confirmed"
    if result.get("category") != result.get("initial_category"):
        return "category_disagreement"
    basis = result.get("basis")
    if basis != result.get("initial_basis") or basis not in BASES or basis == "none":
        return "basis_disagreement"
    category = result.get("category")
    quote = _quoted(row, result.get("evidence"))
    if not quote:
        return "unverified_quote"
    first_quote = _quoted(row, result.get("initial_evidence"))
    if not first_quote or not (quote in first_quote or first_quote in quote):
        return "evidence_disagreement"
    if basis == "direct":
        if category == "not_about_product" and _models(_buyer_text(row)) and re.search(
                r"iphone|айфон", _normal(row.get("product_name")), re.I):
            return "model_basis_required"
        # The same missing item cannot consume a standard slot under
        # "different product". Independent abuse or spam is still actionable.
        if category == "not_about_product" and any(
            fact["fact"] in q or q in fact["fact"]
            for k in ("text", "pros", "cons") for fact in _EMPTY.finditer(_normal(row.get(k)))
            for q in (first_quote, quote)
        ):
            return "no_product_basis_required"
        if category not in TEXT_CATEGORIES or "yes" not in (result["complaint_fit"], result["initial_fit"]):
            return "unsupported_evidence"
    elif basis == "different_model":
        if category != "not_about_product" or not all(_model_context(row, q) for q in (first_quote, quote)):
            return "model_not_distinct"
    elif basis == "no_product":
        if category != "other" or not all(_missing_product(row, q) for q in (first_quote, quote)):
            return "absence_not_explicit"
    if result.get("selection_group") != selection_group(result):
        return "invalid_selection_group"
    reason = _normal(result.get("reason"))
    neutral = _neutral_request(row, basis, quote)
    if neutral and reason != neutral:
        return "unverified_description"
    if f"«{quote}»" not in reason or len(reason) > 300 or "не подавать" in reason.casefold():
        return "unverified_description"
    if re.search(r"(?:\+?\d[ ().-]*){10,}|\S+@\S+\.\w+", reason):
        return "contact_in_description"
    return ""


def paired_result(row, initial, final):
    result = {
        **final, "basis": final.get("basis", "none"), "initial_basis": initial.get("basis", "none"),
        "initial_fit": initial.get("complaint_fit"), "initial_category": initial.get("category"),
        "initial_confidence": initial.get("confidence"), "initial_evidence": initial.get("evidence"),
        "policy": POLICY_VERSION, "content_key": content_key(row),
        "initial_feedback_id": initial.get("feedback_id"),
        "veto": any("не подавать" in _normal(r.get("reason")).casefold() for r in (initial, final)),
    }
    result["selection_group"] = selection_group(result)
    neutral = _neutral_request(row, result["basis"], _quoted(row, result.get("evidence")))
    if neutral:
        result["reason"] = neutral
    return result


def priority(result):
    return (result["selection_group"] == "expanded",
            (*TEXT_CATEGORIES, "other").index(result["category"]))


def validate_selection(selection, row):
    """Older queued selections remain immutable. Never send an unverified one."""
    identity = row["feedback_id"]
    result = selection.get("ai_by_id", {}).get(identity) or {}
    if result.get("policy") != POLICY_VERSION or result.get("content_key") != content_key(row):
        return "complaint_selection_stale"
    return decision_blocker(row, result)
