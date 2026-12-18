"""Closed, zero-cost positive acknowledgements. No provider or Node dependency."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Mapping

CONTRACT = "wb_autoanswers_simple_positive_v1"
TAG_FACTS = {"внешний вид": "appearance", "удобно пользоваться": "use", "хорошее качество": "quality"}
# Full phrases only: punctuation/case/whitespace/yo variants are harmless.
PHRASES = {
    "топ": (), "супер": (), "все отлично": (), "превосходно": (),
    "хорошее стекло": ("quality",), "отличное качество": ("quality",),
    "шикарное стекло": ("quality",), "стекло просто супер": ("quality",),
    "клеить очень удобно": ("installation",),
    "наклеивается легко и быстро": ("installation",),
    "хорошее стекло, легко наклеила сама": ("quality", "installation"),
    "классное стекло за такую цену": ("quality", "price"),
    "отлично спасибо": (), "хорошое стекло": ("quality",),
    "мне очень понравилось": (), "отличное стекло": ("quality",),
    "супер стекло, любимая фирма": ("quality", "brand"),
    "хорошее стекло, легко клеется": ("quality", "installation"),
    "удобно": ("use",), "цена и простота установки супер": ("price", "installation"),
    "классное стекло": ("quality",), "все супер": (),
    "очень качественный продукт": ("quality",),
    "очень хорошо поставилась": ("installation",),
    "хорошие стекла, удобно устанавливать": ("quality", "installation"),
    "отличный, прям точно как я хотел": ("expectations",), "все ок": (),
    "отличное стекло. всем рекомендую": ("quality", "recommendation"),
    "товар супер. доставка быстрая": ("quality", "delivery"),
}
FACTS = {
    "appearance": "внешний вид стекла", "use": "удобство использования",
    "quality": "качество стекла", "installation": "простоту установки",
    "price": "цену", "expectations": "соответствие ожиданиям",
    "delivery": "быструю доставку",
}
TAG_KEYS = ("bables", "bubbles", "badges", "tags", "reviewTags", "review_tags", "chips")


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.casefold().replace("ё", "е")).strip().rstrip(" .!,)👍")


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == []


def select_template(*, feedback: Mapping[str, Any], canonical_media_present: bool = False) -> dict[str, Any] | None:
    """Fail closed on malformed/unknown fields, attachments, tags and any extra text."""
    try:
        content = json.loads(feedback["content_json"])
        raw = json.loads(feedback["raw_json"])
        if not isinstance(content, dict) or not isinstance(raw, dict):
            return None
        if feedback["rating"] != 5 or content.get("rating") != 5:
            return None
        if feedback["has_photo"] or feedback["has_video"] or canonical_media_present:
            return None
        if not any(key in raw for key in ("photoLinks", "photos")) or not any(key in raw for key in ("video", "videos")):
            return None  # absence of attachment knowledge is not proof of no media
        if raw.get("productValuation", raw.get("rating")) != 5:
            return None
        for key in ("photoLinks", "photos", "video", "videos"):
            if key in raw and raw[key] is not None and raw[key] != []:
                return None
        if set(content) - {"text", "pros", "cons", "rating", "product", "tags", "media"}:
            return None
        if content.get("media") != [] or content.get("pros") != "" or content.get("cons") != "":
            return None
        if not isinstance(content.get("text"), str) or not isinstance(content.get("tags"), list):
            return None
        for key, value in raw.items():
            if any(token in key.casefold() for token in ("photo", "video", "media", "attachment", "image", "picture", "file")) and not _empty(value):
                return None
        for key in ("pros", "cons"):
            if not _empty(raw.get(key)):
                return None
        raw_tags = []
        for key in TAG_KEYS:
            values = raw.get(key, [])
            if values is None:
                continue  # WB represents an empty tag list as null.
            if not isinstance(values, list):
                return None
            for value in values:
                if isinstance(value, dict):
                    labels = [v for k, v in value.items() if k in {"name", "label", "text"}]
                    if not labels or any(not isinstance(v, str) or normalize(v) not in TAG_FACTS for v in labels):
                        return None
                    value = labels[0]
                if not isinstance(value, str) or normalize(value) not in TAG_FACTS:
                    return None
                raw_tags.append(normalize(value))
        tags = content["tags"]
        if any(not isinstance(tag, str) or normalize(tag) not in TAG_FACTS for tag in tags):
            return None
        if set(raw_tags) != {normalize(tag) for tag in tags}:
            return None
        text = normalize(content["text"])
        if not isinstance(raw.get("text", ""), str) or normalize(raw.get("text", "")) != text:
            return None
        if text and text not in PHRASES:
            return None
        if not text and not tags:
            return None  # preserve the existing rating_only route
        facts = {TAG_FACTS[normalize(tag)] for tag in tags}
        facts.update(PHRASES.get(text, ()))
        ordered = [value for key, value in FACTS.items() if key in facts]
        joined = ", ".join(ordered[:-1]) + " и " + ordered[-1] if len(ordered) > 1 else "".join(ordered)
        choices = (
            (f"Спасибо, что отметили {joined}.", f"Благодарим за отзыв и за то, что отметили {joined}.", f"Спасибо за отзыв. Приятно, что вы отметили {joined}.")
            if joined else ("Спасибо за отзыв. Рады, что покупка вам понравилась.", "Благодарим за положительный отзыв.", "Спасибо, что поделились впечатлением о покупке.")
        )
        index = int(hashlib.sha256(str(feedback["feedback_id"]).encode()).hexdigest(), 16) % len(choices)
        reply = "Здравствуйте. " + choices[index]
        if "brand" in facts:
            reply += " Приятно, что наша марка вам нравится."
        if "recommendation" in facts:
            reply += " Благодарим за рекомендацию."
        signature_input = {key: feedback[key] for key in ("feedback_id", "content_version", "content_version_hash", "content_json")}
        signature_input.update(contract=CONTRACT, facts=sorted(facts), reply=reply)
        signature = hashlib.sha256(json.dumps(signature_input, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {"route": "public_only", "reply": reply, "template_id": f"simple_positive_{index + 1}", "contract": CONTRACT, "signature": signature}
    except (KeyError, TypeError, ValueError):
        return None
