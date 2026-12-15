"""Eligibility for scheduled WB complaints. No I/O or seller-side effects."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Mapping

POLICY_VERSION = "wb-complaints-v2"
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


def decision_blocker(row: Mapping[str, Any], result: Mapping[str, Any]) -> str:
    """A second opinion must stand on its own against this exact buyer text."""
    if reason := prefilter(row):
        return reason
    if result.get("feedback_id") != row["feedback_id"]:
        return "wrong_feedback"
    if result.get("complaint_fit") != "yes" or result.get("confidence") != "high":
        return "not_confirmed"
    if result.get("category") not in TEXT_CATEGORIES:
        return "unsupported_evidence"
    quote = _normal(result.get("evidence")).strip("«»\"")
    reason = _normal(result.get("reason"))
    if len(quote) < 3 or not any(quote in _normal(row.get(k)) for k in ("text", "pros", "cons")):
        return "unverified_quote"
    if f"«{quote}»" not in reason or len(reason) > 300 or "не подавать" in reason.casefold():
        return "unverified_description"
    if re.search(r"(?:\+?\d[ ().-]*){10,}|\S+@\S+\.\w+", reason):
        return "contact_in_description"
    return ""


def priority(result: Mapping[str, Any]) -> int:
    return TEXT_CATEGORIES.index(result["category"])


def validate_selection(selection, row):
    """Older queued selections remain immutable. Never send an unverified one."""
    identity = row["feedback_id"]
    result = selection.get("ai_by_id", {}).get(identity) or {}
    if result.get("policy") != POLICY_VERSION or result.get("content_key") != content_key(row):
        return "complaint_selection_stale"
    return decision_blocker(row, result)
