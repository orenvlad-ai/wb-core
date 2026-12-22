"""Eligibility for scheduled WB complaints. No I/O or seller-side effects."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
import re
from typing import Any, Mapping

POLICY_VERSION = "wb-complaints-v5"
STARS = (1, 2, 3)
MEDIA_CATEGORIES = {"unrelated_media", "obscene_media", "spam_ad_media"}
CATEGORY_LABELS = {
    "competitor_review": "Отзыв оставили конкуренты",
    "other": "Другое",
    "not_about_product": "Отзыв не относится к товару",
    "spam_ad_text": "Спам-реклама в тексте",
    "profanity": "Нецензурная лексика",
    "political_context": "Отзыв с политическим контекстом",
    "threats_insults": "Угрозы, оскорбления",
    "unrelated_media": "Фото или видео не имеет отношения к товару",
    "obscene_media": "Нецензурное содержимое в фото или видео",
    "spam_ad_media": "Спам-реклама на фото или видео",
}

CONTENT_FIELDS = (
    "feedback_id", "created_at", "product_valuation", "nm_id", "supplier_article",
    "product_name", "text", "pros", "cons", "review_tags", "pros_tags", "cons_tags",
    "photo_count", "video_count", "excluded_from_rating", "rating_exclusion_reasons",
    "has_newer_feedback", "is_followup", "media_key", "media_fingerprints", "order_status",
)


NO_COMPLAINT_REASON_PHRASES = (
    "не подавать", "не следует подавать жалобу", "не надо подавать жалобу",
    "нет оснований для жалобы", "оснований для жалобы нет", "не является основанием для жалобы",
    "жалоба не нужна", "не нужно подавать", "не стоит подавать",
)


def reason_says_no_complaint(reason: str) -> bool:
    text = _normal(reason).casefold()
    return any(phrase in text for phrase in NO_COMPLAINT_REASON_PHRASES)


def prompt_key(prompt: str) -> str:
    return hashlib.sha256(prompt.encode()).hexdigest()


def content_key(row: Mapping[str, Any]) -> str:
    # An answer by the seller may legitimately appear between the two API reads.
    data = {key: row.get(key) for key in CONTENT_FIELDS}
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def prefilter(row: Mapping[str, Any]) -> str:
    if not row.get("feedback_id"):
        return "missing_feedback_id"
    if row.get("product_valuation") not in STARS:
        return "rating_out_of_scope"
    if row.get("has_newer_feedback"):
        return "superseded_feedback"
    if row.get("excluded_from_rating") is True:
        return "already_excluded_from_rating"
    if not has_media(row) and not any(_normal(row.get(k)) for k in ("text", "pros", "cons")):
        return "tags_only" if row.get("review_tags") else "rating_only"
    return ""


def _normal(value: Any) -> str:
    return " ".join(str(value or "").split())


def has_media(row):
    return bool(row.get("photo_count") or row.get("video_count"))


def with_context(rows):
    """Only reviews in this window. No names, personal identifiers or order numbers."""
    grouped = {}
    for row in rows:
        text = " ".join(_normal(row.get(k)) for k in ("text", "pros", "cons"))
        key = re.sub(r"[\W_]+", " ", text.casefold()).strip()
        if len(key) < 4:
            continue
        try:
            stamp = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                continue
        except (AttributeError, KeyError, ValueError):
            continue
        grouped.setdefault(key, []).append((stamp.timestamp(), row))
    contexts = {}
    for group in grouped.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda pair: pair[0])
        start = 0
        for stamp, row in group:
            while stamp - group[start][0] > 120:
                start += 1
            related = []
            for n in range(start, len(group)):
                other_time, other = group[n]
                if other_time - stamp > 120 or len(related) == 8:
                    break
                if other["feedback_id"] == row["feedback_id"] or other.get("nm_id") == row.get("nm_id"):
                    continue
                related.append({
                    "nm_id": other.get("nm_id"), "product": _normal(other.get("product_name"))[:240],
                    "seconds": round(other_time - stamp, 1), "rating": other.get("product_valuation"),
                    "order_status": other.get("order_status"),
                    "same_order_time": bool(other.get("_order_time") and other["_order_time"] == row.get("_order_time")),
                })
            contexts[row["feedback_id"]] = related
    return [dict(row, same_text_on_other_cards=contexts.get(row["feedback_id"], [])) for row in rows]


def analysis_key(row):
    # A new related review can change a prior negative decision.
    return prompt_key(json.dumps([content_key(row), row.get("same_text_on_other_cards", [])], sort_keys=True))


def decision_blocker(row, result):
    """Check evidence and integrity. No confidence threshold or second model vote."""
    if reason := prefilter(row):
        return reason
    if result.get("feedback_id") != row["feedback_id"]:
        return "wrong_feedback"
    if result.get("complaint_fit") != "yes":
        return "no_violation"
    if result.get("category") not in CATEGORY_LABELS or result.get("category_label") != CATEGORY_LABELS[result["category"]]:
        return "unknown_category"
    reason = _normal(result.get("reason"))
    if not 12 <= len(reason) <= 300 or reason_says_no_complaint(reason):
        return "unverified_description"
    if re.search(r"(?:\+?\d[ ().-]*){10,}|\S+@\S+", reason):
        return "contact_in_description"
    quote = _normal(result.get("evidence")).strip('«»"')
    fields = [_normal(row.get(k)) for k in ("text", "pros", "cons")]
    # A longer verbatim excerpt can support a shorter, still verbatim quotation.
    excerpts = re.findall(r'«([^«»]+)»|"([^"]+)"', reason)
    quoted = [left or right for left, right in excerpts]
    if quote and (not any(quote in field for field in fields)
                  or (quote not in reason and not any(part in quote for part in quoted))):
        return "unverified_quote"
    if any(not any(part in field for field in fields) for part in quoted):
        return "unverified_quote"
    visual = bool(_normal(result.get("visual")) and row.get("media_key") and has_media(row))
    if has_media(row) and not visual:
        return "missing_media_evidence"
    if result["category"] in MEDIA_CATEGORIES:
        if not visual:
            return "missing_media_evidence"
    elif not quote:
        return "unverified_quote"
    return ""


def validate_selection(selection, row):
    """Never widen an older, already accepted operation or submit a changed review."""
    result = selection.get("ai_by_id", {}).get(row["feedback_id"]) or {}
    if result.get("policy") != POLICY_VERSION or result.get("content_key") != content_key(row):
        return "complaint_selection_stale"
    return decision_blocker(row, result)
