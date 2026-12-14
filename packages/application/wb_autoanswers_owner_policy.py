"""Versioned server owner-policy above the immutable WB bundle v1.4.2."""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
import re
import unicodedata
from typing import Any, Mapping, Sequence


OWNER_POLICY_VERSION = "owner-policy-2026-12-12-v6"
OWNER_DECISION_REVISION = "wb-owner-policy-2026-12-14-v2"
OWNER_POLICY_CONTRACT = "wb_autoanswers_owner_policy_v1"
OWNER_POLICY_PATH = (
    Path(__file__).resolve().parents[1]
    / "contracts"
    / "wb_autoanswers_owner_policy_v1.json"
)
OWNER_POLICY_UNSAFE_PUBLIC_REPLY_CODE = "owner_policy_unsafe_public_reply"


class OwnerPolicyUnsafePublicReplyError(RuntimeError):
    """Typed semantic refusal for one composed public reply.

    Configuration, identity and template failures intentionally remain ordinary
    ``RuntimeError`` instances so callers cannot mistake an invariant failure
    for a safely terminalizable per-review outcome.
    """

    code = OWNER_POLICY_UNSAFE_PUBLIC_REPLY_CODE

    def __init__(self, message: str, *, evidence: Mapping[str, Any]) -> None:
        super().__init__(message)
        self.evidence = dict(evidence)


@lru_cache(maxsize=1)
def _policy() -> dict[str, Any]:
    value = json.loads(OWNER_POLICY_PATH.read_text(encoding="utf-8"))
    if (
        value.get("contract") != OWNER_POLICY_CONTRACT
        or value.get("policy_version") != OWNER_POLICY_VERSION
        or value.get("decision_revision") != OWNER_DECISION_REVISION
        or value.get("source_bundle_version") != "1.4.2"
        or value.get("route") != "public_only"
        or value.get("openai_calls") != 0
    ):
        raise RuntimeError("WB Autoanswers owner-policy identity mismatch")
    return value


def _normalize(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).lower().replace("ё", "е")
    text = re.sub(r"[^0-9a-zа-я]+", " ", text, flags=re.IGNORECASE)
    return " ".join(text.split())


def _tokens(value: Any) -> list[str]:
    return _normalize(value).split()


def _has_phrase(text: str, phrases: Sequence[Any]) -> bool:
    padded = f" {_normalize(text)} "
    return any(f" {_normalize(phrase)} " in padded for phrase in phrases if _normalize(phrase))


def _has_stem(tokens: Sequence[str], stems: Sequence[Any]) -> bool:
    normalized = tuple(_normalize(stem) for stem in stems if _normalize(stem))
    return any(token.startswith(normalized) for token in tokens) if normalized else False


def _content_text(content_json: Any, *, include_tags: bool = True) -> str:
    if isinstance(content_json, Mapping):
        content = dict(content_json)
    else:
        try:
            content = json.loads(str(content_json or "{}"))
        except (TypeError, json.JSONDecodeError):
            content = {}
    if not isinstance(content, Mapping):
        return ""
    surfaces: list[str] = [str(content.get(key) or "") for key in ("text", "pros", "cons")]
    tags = content.get("tags") if include_tags else None
    if isinstance(tags, list):
        surfaces.extend(str(item or "") for item in tags)
    elif tags:
        surfaces.append(str(tags))
    return ". ".join(part.strip() for part in surfaces if part.strip())


def _clauses(text: str) -> list[str]:
    return [part for part in re.split(r"[.!?;:\n]+", str(text or "")) if _normalize(part)]


def _stage_segments(text: str) -> list[str]:
    return [
        segment
        for clause in _clauses(text)
        for segment in re.split(r"\b(?=через\b|спустя\b|потом\b|позже\b|но\b)", clause, flags=re.IGNORECASE)
        if _normalize(segment)
    ]


def _affirmative_damage_words(text: str, stems: Sequence[Any]) -> bool:
    """Damage must be asserted, not merely named or negated in a clause."""

    damage_word = re.compile(
        r"(?:трес\w*|трещ\w*|потрес\w*|разб(?:ил|ит|ив|ь)\w*|"
        r"бит(?:ый|ая|ое|ые|ого|ую|ым|ом|о)?|лоп(?:нул|нула|нуло|нули|а[ею]\w*)|"
        r"скол(?:[аоеыу]\w*|ол\w*|от\w*)?|скалыва\w*|откол\w*|"
        r"крош\w*|осып\w*|посып\w*|сып\w*|развал\w*|трусг\w*|труск\w*)"
    )
    for clause in _clauses(text):
        words = _tokens(clause)
        for index, word in enumerate(words):
            if not _has_stem([word], stems) or not damage_word.fullmatch(word):
                continue
            if any(token in {"не", "без", "нет"} for token in words[max(0, index - 2):index]):
                continue
            following = words[index + 1:index + 4]
            if following[:1] == ["нет"] or following[:2] == ["не", "было"]:
                continue
            return True
    return False


def _same_clause_stems(text: str, left: Sequence[Any], right: Sequence[Any]) -> bool:
    return any(
        _has_stem(_tokens(clause), left) and _has_stem(_tokens(clause), right)
        for clause in _clauses(text)
    )


def _same_clause_stem_phrase(text: str, stems: Sequence[Any], phrases: Sequence[Any]) -> bool:
    return any(
        _has_stem(_tokens(clause), stems) and _has_phrase(clause, phrases)
        for clause in _clauses(text)
    )


def _has_negated_stem(words: Sequence[str], stems: Sequence[Any]) -> bool:
    for index, word in enumerate(words):
        if _has_stem([word], stems) and "не" in words[max(0, index - 3) : index]:
            return True
    return False


def _phrase_ranges(words: Sequence[str], phrases: Sequence[Any]) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for phrase in phrases:
        phrase_words = _tokens(phrase)
        if not phrase_words:
            continue
        for index in range(0, len(words) - len(phrase_words) + 1):
            if list(words[index : index + len(phrase_words)]) == phrase_words:
                ranges.append((index, index + len(phrase_words) - 1))
    return ranges


def _persistent_visual(text: str, signals: Mapping[str, Any]) -> bool:
    for clause in _clauses(text):
        words = _tokens(clause)
        if not _has_stem(words, signals.get("persistent_visual_stems") or []):
            continue
        if _has_stem(words, ["салфет", "тряпк"]) and not _has_stem(
            words, ["экран", "покрыт"]
        ):
            continue
        if (
            _has_stem(words, signals.get("persistence_stems") or [])
            or _has_negated_stem(words, signals.get("persistence_negative_stems") or [])
            or _has_phrase(clause, signals.get("persistence_phrases") or [])
            or _has_stem(words, ["полос", "пятн", "полосил"])
        ):
            return True
    return False


def _sensor_failure(text: str, signals: Mapping[str, Any]) -> bool:
    if _has_phrase(text, signals.get("sensor_phrases") or []):
        return True
    for clause in _clauses(text):
        words = _tokens(clause)
        if not _has_stem(words, signals.get("sensor_subject_stems") or []):
            continue
        if _has_stem(words, signals.get("sensor_degradation_stems") or []) or _has_negated_stem(
            words, signals.get("sensor_negative_stems") or []
        ):
            return True
    return False


def _arrival_damage(text: str, signals: Mapping[str, Any]) -> bool:
    for clause in _stage_segments(text):
        words = _tokens(clause)
        arrival_indexes = [
            index
            for index, word in enumerate(words)
            if _has_stem([word], signals.get("arrival_stems") or [])
        ]
        damage_indexes = [
            index
            for index, word in enumerate(words)
            if _has_stem([word], signals.get("arrival_damage_stems") or [])
            and (
                _affirmative_damage_words(word, signals.get("breakage_stems") or [])
                or bool(re.fullmatch(r"(?:слом\w*|неисправ\w*|повреж\w*|(?:по)?царап\w*|брак\w*)", word))
            )
            and not any(token in {"не", "без", "нет"} for token in words[max(0, index - 2):index])
            and words[index + 1:index + 2] != ["нет"]
            and words[index + 1:index + 3] != ["не", "было"]
        ]
        if _has_phrase(clause, signals.get("arrival_phrases") or []) and damage_indexes:
            return True
        product_indexes = [
            index
            for index, word in enumerate(words)
            if _has_stem([word], signals.get("arrival_product_stems") or [])
        ]
        for arrival_index in arrival_indexes:
            arrival_word = words[arrival_index]
            for damage_index in damage_indexes:
                if abs(arrival_index - damage_index) > 3:
                    continue
                if arrival_word.startswith("получ"):
                    previous_is_device = arrival_index > 0 and _has_stem(
                        [words[arrival_index - 1]], ["телефон", "экран", "стекл"]
                    )
                    product_nearby = any(
                        abs(arrival_index - product_index) <= 4
                        for product_index in product_indexes
                    )
                    if previous_is_device or not product_nearby:
                        continue
                return True
    return False


def _installation_breakage(text: str, signals: Mapping[str, Any]) -> bool:
    stage = r"(?:во время|при|в процессе)\s+(?:\w+\s+){0,2}(?:установк\w*|наклейк\w*|наклеиван\w*|поклейк\w*)|пока\s+устанавливал\w*"
    for segment in _stage_segments(text):
        normalized = _normalize(segment)
        if not _affirmative_damage_words(segment, signals.get("breakage_stems") or []):
            continue
        denied_during = bool(re.search(
            rf"(?:{stage}).{{0,30}}не\s+(?:трес|трещ|разб|скол|лоп|повреж)"
            rf"|(?:{stage}).{{0,45}}(?:трещин|скол|поврежден).{{0,15}}(?:нет|не\s+было)", normalized
        ))
        during = not denied_during and bool(re.search(
            rf"(?:трес|трещ|разб|скол|лоп|повреж).{{0,45}}(?:{stage})"
            rf"|(?:{stage}).{{0,45}}(?:трес|трещ|разб|скол|лоп|повреж)",
            normalized,
        ))
        at_first_inspection = bool(re.search(
            r"(?:перв\w*\s+осмотр|сразу\s+после\s+(?:наклей|поклей|установк)).{0,70}до\s+(?:начала\s+)?(?:использован\w*|эксплуатац\w*)",
            normalized,
        ))
        if during or at_first_inspection:
            return True
    return False


def _failed_installation_remedy(text: str, signals: Mapping[str, Any]) -> bool:
    normalized = _normalize(text)
    if not _has_stem(_tokens(text), signals.get("installation_result_stems") or []) and not re.search(
        r"не\s+(?:не\s+)?клеил", normalized
    ):
        return False
    concessive = re.sub(
        r"(?:как\s+бы|сколько(?:\s+бы)?)\s+н[ие]\s+(?:пытал|пробовал)\w*",
        " пытался ", normalized,
    )
    attempts = re.sub(
        r"\bне\s+(?:пробовал|пытал|приподнимал|разглаживал(?!\w*(?:ся|сь)\b)|протирал|очищал)\w*"
        r"(?:\s+(?:приподнимат|разглаживат|протират|очищат|выдавливат|убират)\w*)?",
        " ", concessive,
    )
    if re.search(
        r"(?:пытал|пробовал)\w* (?:поддеть и |снять и )?переклеить.{0,110}"
        r"пузыр\w* (?:выгнать|убрать|разгладить) не (?:могу|получилось)", attempts,
    ):
        return True
    if re.search(r"сколько\s+ни\s+пытайся.{0,100}(?:не\s+прикле|не\s+фиксир|ничего\s+не\s+получ)", attempts):
        return True
    return bool(re.search(
        r"(?:пробовал|пытал|приподнимал|разглаживал|протирал|очищал|выждал|выдавливал|убирал|приглаживал)"
        r".{0,140}(?:не помог|остал|сохранил|все равно|по прежнему|не получ(?:ил|илось|ается|ить)|без результата)"
        r"|(?:не помог|остал|сохранил|все равно|по прежнему|без результата)"
        r".{0,140}(?:после|пробовал|пытал|приподнимал|разглаживал|протирал|очищал)",
        attempts,
    ))


def _discarded_installation_result(text: str) -> bool:
    normalized = _normalize(text)
    if not re.search(r"не\s+прикле\w*|откле\w*|не\s+держ\w*|пузыр\w*", normalized):
        return False
    source = str(text or "").lower()
    for action in re.finditer(r"\b(?:выбросил[аи]?|выкинул[аи]?|утилизировал[аи]?|выброшен\w*)\b", source):
        clause_before = re.split(r"[.!?;:\n]", source[:action.start()])[-1]
        clause_after = re.split(r"[.!?;:\n]", source[action.end():], maxsplit=1)[0]
        if re.search(r"\bесли\b|\bне(?:\s+\w+){0,2}\s*$", clause_before):
            continue
        if re.match(r"\s*бы\b", clause_after):
            continue
        nearby = source[max(0, action.start() - 90):action.start()]
        direct = re.search(r"\bстекл\w*\s*$", nearby) or re.match(r"\s*стекл\w*\b", source[action.end():])
        plural = re.search(r"\b(?:оба|обе|их|его)\s*$", nearby) and re.search(r"\bстекл\w*\b", nearby)
        if direct or plural:
            return True
    return False


def _installed_dust_without_sticker(text: str) -> bool:
    normalized = _normalize(text)
    return bool(
        re.search(r"пылинк|соринк", normalized)
        and re.search(r"под.{0,30}(?:наклеенн|установленн|стекл)", normalized)
        and re.search(
            r"(?:стикер|наклейк).{0,25}(?:нет|не положили)"
            r"|(?:нет|не положили).{0,25}(?:стикер|наклейк)",
            normalized,
        )
    )


def _opened_or_incomplete(text: str, signals: Mapping[str, Any]) -> bool:
    if _has_phrase(text, signals.get("missing_phrases") or []):
        return True
    for clause in _clauses(text):
        words = _tokens(clause)
        if _has_stem(words, signals.get("packaging_stems") or []) and _has_stem(
            words, signals.get("opened_stems") or []
        ):
            return True
        component_indexes = [
            index
            for index, word in enumerate(words)
            if _has_stem([word], signals.get("kit_component_stems") or [])
        ]
        for _start, end in _phrase_ranges(words, signals.get("missing_leads") or []):
            if any(end < index <= end + 2 for index in component_indexes):
                return True
    return False


def _wrong_item_or_variant(text: str, signals: Mapping[str, Any]) -> bool:
    if _has_phrase(text, signals.get("wrong_variant_phrases") or []):
        return True
    words = _tokens(text)
    if all(_has_stem(words, [stem]) for stem in signals.get("wrong_item_stems") or []):
        return True
    if _has_stem(words, signals.get("matte_stems") or []) and _has_stem(
        words, signals.get("gloss_stems") or []
    ) and (
        _has_stem(words, signals.get("model_order_stems") or [])
        or _has_stem(words, signals.get("model_arrival_stems") or [])
        or "вместо" in words
    ):
        return True
    if _has_stem(words, signals.get("wrong_insert_stems") or []) and _has_stem(
        words, signals.get("wrong_insert_failure_stems") or []
    ):
        return True
    numbers = {
        match.group(1)
        for match in re.finditer(r"\b(1[0-9]|2[0-9])(?:про|pro)?\b", _normalize(text))
    }
    return bool(
        len(numbers) >= 2
        and _has_stem(words, signals.get("model_order_stems") or [])
        and _has_stem(words, signals.get("model_arrival_stems") or [])
    )


def _fit_mismatch(text: str, signals: Mapping[str, Any]) -> bool:
    if _has_phrase(text, signals.get("fit_phrases") or []):
        return True
    for clause in _clauses(text):
        words = _tokens(clause)
        subject = _has_stem(words, signals.get("fit_subject_stems") or [])
        direct_failure = _has_negated_stem(
            words, signals.get("fit_failure_stems") or []
        ) or _has_stem(words, ["перекрыв"])
        size_indexes = [
            index
            for index, word in enumerate(words)
            if _has_stem([word], signals.get("fit_size_stems") or [])
        ]
        reference_indexes = [
            index
            for index, word in enumerate(words)
            if _has_stem([word], signals.get("fit_reference_stems") or [])
        ]
        temporal_indexes = [
            index
            for index, word in enumerate(words)
            if _has_stem([word], ["дн", "сут", "час", "недел", "месяц"])
        ]
        size_mismatch = any(
            abs(size_index - reference_index) <= 4
            and not any(abs(size_index - temporal_index) <= 2 for temporal_index in temporal_indexes)
            for size_index in size_indexes
            for reference_index in reference_indexes
        )
        missing_cutout = _has_stem(words, ["вырез"]) and _has_phrase(
            clause, ["нет", "нету", "не было"]
        )
        measured_gap = _has_stem(words, ["расстояни", "зазор"]) and "мм" in words
        if subject and (direct_failure or size_mismatch or missing_cutout or measured_gap):
            return True
    return False


def _explicit_positive_impact(text: str, signals: Mapping[str, Any]) -> bool:
    impact_stems = signals.get("impact_stems") or []
    negations = {_normalize(item) for item in signals.get("impact_negations") or []}
    for clause in _clauses(text):
        words = _tokens(clause)
        for index, word in enumerate(words):
            if not _has_stem([word], impact_stems):
                continue
            if any(token in negations for token in words[max(0, index - 3) : index]):
                continue
            return True
    return False


def classify_return_guard(content_json: Any) -> dict[str, Any]:
    """Return deterministic semantic evidence, not a single keyword match."""

    policy = _policy()
    signals = dict(policy.get("semantic_signals") or {})
    text = _content_text(content_json)
    normalized = _normalize(text)
    words = _tokens(text)
    reasons: list[str] = []

    breakage = _affirmative_damage_words(text, signals.get("breakage_stems") or [])
    if _arrival_damage(text, signals):
        reasons.append("received_or_pre_use_damage")
    if _installation_breakage(text, signals):
        reasons.append("installation_breakage_before_use")
    if _failed_installation_remedy(text, signals):
        reasons.append("failed_installation_remedy")
    if _discarded_installation_result(text):
        reasons.append("installation_remedy_unavailable")
    if _installed_dust_without_sticker(text):
        reasons.append("installed_dust_without_sticker")
    mechanism_text = re.sub(r"\bне\s+слом\w*", " ", normalized)
    if re.search(
        r"(?:механизм|язычок|аппликатор|платформа|установщик|фиксатор).{0,55}(?:заеда|слом|не\s+работа|не\s+фиксир|не\s+двига|не\s+поддава|не\s+вытягива)"
        r"|(?:заеда|слом|не\s+работа|не\s+фиксир|не\s+двига|не\s+поддава|не\s+вытягива).{0,55}(?:механизм|язычок|аппликатор|платформа|установщик|фиксатор)",
        mechanism_text,
    ):
        reasons.append("installation_mechanism_failure")

    if _same_clause_stems(
        text,
        signals.get("pre_use_component_stems") or [],
        signals.get("pre_use_damage_stems") or [],
    ):
        reasons.append("pre_use_component_damage")
    if _opened_or_incomplete(text, signals):
        reasons.append("opened_or_incomplete")
    if _wrong_item_or_variant(text, signals):
        reasons.append("wrong_item_or_variant")
    if _fit_mismatch(text, signals):
        reasons.append("physical_fit_mismatch")

    if _persistent_visual(text, signals) or _has_phrase(
        normalized, signals.get("uneven_coating_phrases") or []
    ):
        reasons.append("persistent_visual_or_coating_defect")
    if _sensor_failure(text, signals):
        reasons.append("persistent_sensor_or_camera_failure")

    partial_privacy = _has_phrase(normalized, signals.get("partial_privacy_phrases") or [])
    if not partial_privacy and _has_phrase(
        normalized, signals.get("privacy_absence_phrases") or []
    ):
        reasons.append("privacy_effect_fully_absent")
    if _has_phrase(normalized, signals.get("device_or_injury_phrases") or []):
        reasons.append("device_damage_or_injury")

    dangerous_edge = breakage and any(
        _affirmative_damage_words(clause, signals.get("breakage_stems") or [])
        and (
            _has_stem(_tokens(clause), signals.get("large_stems") or [])
            or _has_stem(_tokens(clause), signals.get("danger_stems") or [])
        )
        for clause in _clauses(text)
    )
    if dangerous_edge:
        reasons.append("large_or_dangerous_chip")

    hard_reasons = sorted(set(reasons))
    return {
        "hard_return": bool(hard_reasons),
        "hard_return_reasons": hard_reasons,
        "post_use_breakage": bool(
            breakage
            and "received_or_pre_use_damage" not in hard_reasons
            and not hard_reasons
        ),
        "explicit_impact": _explicit_positive_impact(text, signals),
        "partial_privacy_only": bool(partial_privacy and not hard_reasons),
        "semantic_text_sha256": hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
    }


def _remove_unfortunately(text: str) -> str:
    value = re.sub(r"\s*,?\s*к\s+сожалению\s*,?\s*", " ", text, flags=re.IGNORECASE)
    value = re.sub(r"\s+([,.!?;:])", r"\1", value)
    value = re.sub(r"([,.!?;:])(?=[А-ЯA-Z])", r"\1 ", value)
    return " ".join(value.split())


def normalize_unfortunately(reply: str) -> tuple[str, str]:
    """Legacy utility retained for compatibility, not called after approval.

    The final policy validates the authored message without restyling it.
    """

    policy = _policy()
    rules = dict(policy.get("unfortunately") or {})
    text = str(reply or "").strip()
    folded = _normalize(text)
    exact = _normalize(rules.get("exact_phrase") or "к сожалению")
    empathy = rules.get("empathy_phrases") or []
    occurrences = len(re.findall(r"\bк\s+сожалению\b", text, flags=re.IGNORECASE))
    if _has_phrase(folded, empathy) and occurrences:
        return _remove_unfortunately(text), "removed_double_empathy"
    if occurrences > 1:
        kept = False

        def replace(match: re.Match[str]) -> str:
            nonlocal kept
            if not kept:
                kept = True
                return match.group(0)
            return ""

        limited = re.sub(r"\bк\s+сожалению\b", replace, text, flags=re.IGNORECASE)
        limited = re.sub(r",\s*,", ",", limited)
        return " ".join(limited.split()), "limited_to_one"
    if occurrences:
        return text, "preserved_existing"
    if _has_phrase(folded, empathy):
        return text, "skipped_empathy_present"

    contexts = rules.get("limitation_contexts") or []
    markers = rules.get("limitation_markers") or []
    for context in contexts:
        normalized_context = _normalize(context)
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            normalized_sentence = _normalize(sentence)
            if not (
                _has_phrase(normalized_sentence, [normalized_context])
                and _has_phrase(normalized_sentence, markers)
            ):
                continue
            pattern = re.compile(rf"\b{re.escape(str(context))}\b", flags=re.IGNORECASE)
            enriched, count = pattern.subn(
                lambda match: f"{match.group(0)}, {exact},",
                text,
                count=1,
            )
            if count:
                return enriched, "inserted_limitation"
    return text, "unchanged"


def forbidden_public_reply_patterns(reply: str) -> list[str]:
    return [
        str(pattern)
        for pattern in _policy().get("forbidden_reply_patterns") or []
        if re.search(str(pattern), reply, flags=re.IGNORECASE)
    ]


NOFRAME_CASE_NOTE = (
    "В линейке No Frame (без рамок) небольшой отступ по краям предусмотрен для совместимости "
    "с чехлом, чтобы его бортик не поддевал стекло."
)


def _explain_noframe_gap(content_json: Any, pipeline: Mapping[str, Any], reply: str) -> tuple[str, bool]:
    try:
        content = content_json if isinstance(content_json, Mapping) else json.loads(content_json or "{}")
    except (ValueError, TypeError):
        return reply, False
    if not isinstance(content, Mapping):
        return reply, False
    product = content.get("product") or {}
    if not isinstance(product, Mapping):
        return reply, False
    article = product.get("supplier_article") or content.get("seller_article") or ""
    if not re.fullmatch(r"No Frame (?:Clean|Matte|Anti-Spy) iPhone [0-9 /A-Za-z]+", article):
        return reply, False
    text = _normalize(_content_text(content))
    # SIZE_FIT also covers the wrong model, camera cutout and skewed placement.
    # A classification label alone cannot justify the perimeter explanation.
    explicit_gap = re.search(
        r"не доходит до (?:кра|рам)|не (?:закрывает|покрывает) (?:весь |полностью )?экран|"
        r"не по размеру|меньше (?:чем |экрана)|маленьк\w* (?:для|на) |"
        r"(?:больш|огромн|заметн)\w* (?:зазор|отступ)|(?:остается|остаются) (?:зазор|отступ)",
        text,
    )
    if not explicit_gap:
        return reply, False
    # Do not explain a camera cutout, installation skew or model mismatch away.
    mismatch_only = re.search(r"вырез|камер|перекос|смещ|криво|не (?:та|тот|ту) модел", text)
    perimeter = re.search(r"кра[яйе]|периметр|зазор|отступ|покрывает|закрывает", text)
    oversized = re.search(r"больше (?:самого )?(?:экрана|телефона)|выступает за|вылезает за|слишком (?:широк|больш)", text)
    if oversized or (mismatch_only and not perimeter):
        return reply, False
    explained = re.search(
        r"(?:отступ|зазор|кра[яйе]|меньше).{0,180}(?:чехо?л|бортик)|"
        r"(?:чехо?л|бортик).{0,180}(?:отступ|зазор|поддев|кра[яйе])",
        _normalize(reply),
    )
    if explained:
        return reply, False
    return f"{reply} {NOFRAME_CASE_NOTE}", True


def _device_damage_or_injury(text: str) -> bool:
    """Positive safety evidence only; absence is never proof of a safe device."""
    for clause in re.split(r"[,.!?;:\n]+", str(text or "")):
        normalized = _normalize(clause)
        for match in re.finditer(
            r"(?:треснул\w*|разбил\w*|испортил\w*|повредил\w*|поврежден(?:а|о|ы)?\b|поцарапал\w*)"
            r"(?:\s+(?:сам|самого|основной|основного|уже|весь|самый)){0,3}\s+(?:экран|дисплей|телефон|устройств)\w*|"
            r"(?:экран|дисплей|телефон|устройств)\w*(?:\s+(?:сам|уже|тоже|также|полностью)){0,3}"
            r"\s+(?:треснул\w*|разбил\w*|испортил\w*|повредил\w*|поврежден(?:а|о|ы)?\b|поцарапал\w*)", normalized,
        ):
            before = normalized[max(0, match.start() - 30):match.start()]
            if not re.search(r"\b(?:не|без|чтобы не|может|если|мог|могло|могла)\s*$", before):
                return True
        if re.search(r"(?<!не )\b(?:порезал|порезала)\s+(?:руку|палец)|(?:есть )?риск травмы", normalized):
            if not re.search(r"(?:нет|без|отсутствует)\s+риска?\s+травмы", normalized):
                return True
    return False


def validate_final_owner_policy(*, result: Mapping[str, Any], content_json: Any) -> dict[str, Any]:
    """Validate the actual composed message with the standard offline Node guard.

    The classifier and writer own semantic decisions. This boundary preserves
    their answer, rejects explicit conflicts and never fabricates an alternative.
    Infrastructure failures remain ordinary exceptions, not semantic refusals.
    """
    from packages.application.wb_autoanswers_node_bridge import NodeAutoanswersBridge

    reply = str(result.get("final_reply") or "").strip()
    route = str(result.get("final_route") or "")
    pipeline = result.get("pipeline_result") or {}
    if not isinstance(pipeline, Mapping):
        raise ValueError("owner-policy requires a pipeline_result object")
    # The boundary schema rejects overlong input before returning guard errors.
    # Treat that known text violation as semantic, not infrastructure failure.
    if len(reply.encode("utf-16-le")) // 2 > 900:
        guard = {"passed": False, "errors": ["LENGTH_HARD"], "reply": reply}
    else:
        guard = NodeAutoanswersBridge(timeout_seconds=30).guard_final(
            review_id=str(pipeline.get("review_id") or "owner-policy"),
            review_version=str(pipeline.get("review_version") or "1"),
            route=route,
            case_code=result.get("case_code"),
            reply=reply,
            primary_issue=pipeline.get("primary_issue"),
            composed=True,
            review_text=_content_text(content_json, include_tags=False),
        )
    errors = list(guard["errors"])
    if not guard["passed"] and not errors:
        errors.append("FINAL_GUARD_FAILED")
    if guard["reply"] != reply:
        errors.append("FINAL_GUARD_REPLY_MISMATCH")
    safety_issue = pipeline.get("primary_issue") in {"DEVICE_DAMAGE_CLAIM", "INJURY_CLAIM"}
    safety_issue = safety_issue or any(
        isinstance(issue, Mapping) and issue.get("code") in {"DEVICE_DAMAGE_CLAIM", "INJURY_CLAIM"}
        for issue in pipeline.get("issues") or []
    )
    if (safety_issue or _device_damage_or_injury(_content_text(content_json))) and route != "wb_return":
        errors.append("G004")
    positives = pipeline.get("positive_signals") or []
    if positives and not re.search(r"спасибо|благодар|рады|радует|приятно|отметили|оценили", reply, re.IGNORECASE):
        errors.append("POSITIVE_ACK_MISSING")
    # The immutable pipeline route may be historical; it is not a second
    # decision. Only the versioned pre-writing decision can contradict a route.
    reason = str(pipeline.get("route_reason") or "")
    if "[wb-owner-policy-2026-12-12-v1]" in reason:
        errors.append("OWNER_DECISION_SUPERSEDED")
    if f"[{OWNER_DECISION_REVISION}]" in reason or "[wb-owner-policy-2026-12-12-v1]" in reason:
        if pipeline.get("route") != route:
            errors.append("OWNER_DECISION_ROUTE_MISMATCH")
    if route == "wb_return" and pipeline.get("review_mode") == "positive" and not pipeline.get("primary_issue"):
        errors.append("RETURN_CONFLICTS_WITH_RESOLVED_POSITIVE_REVIEW")
    matched = forbidden_public_reply_patterns(reply) if route == "public_only" else []
    if matched:
        errors.append("OWNER_PUBLIC_FORBIDDEN")
    evidence = {
        "contract": OWNER_POLICY_CONTRACT,
        "policy_version": OWNER_POLICY_VERSION,
        "decision_revision": OWNER_DECISION_REVISION,
        "source_route": route,
        "publication_route": route,
        "reply_sha256": hashlib.sha256(reply.encode("utf-8")).hexdigest(),
        "semantic_text_sha256": hashlib.sha256(_normalize(_content_text(content_json)).encode("utf-8")).hexdigest(),
        "matched_forbidden_patterns": matched,
        "errors": sorted(set(errors)),
        "validator": "standard_node_guard_final_and_owner_policy",
    }
    if errors:
        raise OwnerPolicyUnsafePublicReplyError(
            "WB Autoanswers final composed reply failed owner-policy validation", evidence=evidence,
        )
    return evidence


def apply_owner_policy(
    *,
    feedback_id: str,
    rating: int,
    content_json: Any,
    result: Mapping[str, Any],
) -> dict[str, Any]:
    """Preserve the authored decision and validate the exact composed reply."""

    _policy()
    stored = dict(result)
    source_route = str(stored.get("final_route") or "").strip()
    source_reply = str(stored.get("final_reply") or "").strip()
    if not source_route or not source_reply:
        raise ValueError("owner-policy requires final_route and final_reply")
    decision = classify_return_guard(content_json)
    route = source_route
    reply = source_reply
    template_id: str | None = None
    reason = "source_decision_preserved"
    if source_route == "wb_return":
        reason = "independent_hard_return_preserved" if decision["hard_return"] else "source_return_preserved_no_dictionary_veto"

    reply, case_note_added = _explain_noframe_gap(content_json, stored.get("pipeline_result") or {}, reply)
    # A previously approved sentence is not restyled after validation.
    unfortunately_action = "preserved_source"
    stored["final_route"] = route
    stored["final_reply"] = reply
    final_validation = validate_final_owner_policy(result=stored, content_json=content_json)
    stored["server_owner_policy"] = {
        "contract": OWNER_POLICY_CONTRACT,
        "policy_version": OWNER_POLICY_VERSION,
        "decision_revision": OWNER_DECISION_REVISION,
        "source_bundle_version": "1.4.2",
        "source_route": source_route,
        "source_reply_sha256": hashlib.sha256(source_reply.encode("utf-8")).hexdigest(),
        "publication_route": route,
        "reply_sha256": final_validation["reply_sha256"],
        "final_validation": final_validation,
        "reply_changed": source_reply != reply,
        "reason": reason,
        "hard_return_reasons": decision["hard_return_reasons"],
        "post_use_breakage": decision["post_use_breakage"],
        "explicit_impact": decision["explicit_impact"],
        "template_id": template_id,
        "unfortunately_action": unfortunately_action,
        "noframe_case_note_added": case_note_added,
        "operator_handoff": False,
        "model_calls": 0,
    }
    return stored
