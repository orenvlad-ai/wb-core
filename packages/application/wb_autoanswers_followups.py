"""Resolve WB feedback threads and refresh local history without sending answers."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from typing import Any, Mapping

RATING_REPLY_V1 = "Здравствуйте. Спасибо, что вернулись и обновили оценку товара."
MAX_DEPTH = 12
SUPERSEDED = "superseded_by_followup"
INVALID = "followup_link_invalid"
MISSING = "followup_history_missing"
STALE = "followup_history_changed"


class FollowupError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def links(row: Mapping[str, Any]) -> tuple[str, str]:
    observation = json.loads(row["observation_json"])
    return observation.get("parent_feedback_id") or "", observation.get("child_feedback_id") or ""


def _related_id(conn, row, *, parent: bool) -> str:
    # WB can return either side first. Both lookups use the partial v13 indexes.
    previous, following = links(row)
    direct = previous if parent else following
    reverse = "child_feedback_id" if parent else "parent_feedback_id"
    rows = conn.execute(
        f"""SELECT feedback_id FROM sheet_vitrina_v1_wb_feedbacks
            WHERE json_extract(observation_json,'$.{reverse}')<>''
              AND json_extract(observation_json,'$.{reverse}')=? LIMIT 2""",
        (row["feedback_id"],),
    ).fetchall()
    candidates = {entry["feedback_id"] for entry in rows}
    if direct:
        candidates.add(direct)
    if len(candidates) > 1 or row["feedback_id"] in candidates:
        raise FollowupError(INVALID)
    return next(iter(candidates), "")


def child_id(conn: sqlite3.Connection, row: Mapping[str, Any]) -> str:
    return _related_id(conn, row, parent=False)


def parent_id(conn: sqlite3.Connection, row: Mapping[str, Any]) -> str:
    return _related_id(conn, row, parent=True)


def has_parent(conn: sqlite3.Connection, row: Mapping[str, Any]) -> bool:
    try:
        return bool(parent_id(conn, row))
    except FollowupError:
        return True


def has_child(conn: sqlite3.Connection, row: Mapping[str, Any]) -> bool:
    try:
        return bool(child_id(conn, row))
    except FollowupError:
        return True  # Conflicting links also block sending the old draft.


def _row(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?", (key,)).fetchone()


def _instant(value: str) -> datetime:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise FollowupError(INVALID) from exc
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _verify_pair(conn: sqlite3.Connection, parent, child) -> None:
    if (not parent["nm_id"] or parent["nm_id"] != child["nm_id"]
            or parent_id(conn, child) != parent["feedback_id"]
            or child_id(conn, parent) != child["feedback_id"]
            or (parent["created_at_wb"] and child["created_at_wb"]
                and _instant(child["created_at_wb"]) < _instant(parent["created_at_wb"]))):
        raise FollowupError(INVALID)


def _public_reply(row) -> str | None:
    answer = json.loads(row["observation_json"]).get("answer") or {}
    # Readback of the exact text is sufficient even before a stream refresh.
    if answer.get("state") not in (None, "", "wbRu"):
        return None
    return row["answer_text"] or None


def disposition(conn: sqlite3.Connection, row) -> dict[str, str]:
    """Only the latest verified child can cover its unanswered ancestors."""
    current = row
    visited = {row["feedback_id"]}
    try:
        for _ in range(MAX_DEPTH):
            child = child_id(conn, current)
            if not child:
                if current is row:
                    return {}
                status = "answered_via_followup" if _public_reply(current) else "awaiting_followup"
                return {"followup_status": status, "child_feedback_id": current["feedback_id"]}
            if child in visited:
                raise FollowupError(INVALID)
            visited.add(child)
            nxt = _row(conn, child)
            if nxt is None:
                return {"followup_status": "awaiting_followup", "child_feedback_id": child}
            _verify_pair(conn, current, nxt)
            current = nxt
    except FollowupError:
        pass
    return {"followup_status": INVALID}


def refresh_parents(repository, reader, *, feedback_id: str, parent_id: str) -> None:
    """Worker-side GETs only, outside the processing/publication transactions."""
    seen = {feedback_id}
    while parent_id:
        if parent_id in seen or len(seen) >= MAX_DEPTH:
            raise FollowupError(INVALID)
        seen.add(parent_id)
        raw = reader.fetch_detail(parent_id)
        if not raw:
            raise FollowupError(MISSING)
        if str(raw.get("id") or "") != parent_id or str(raw.get("childFeedbackId") or "") not in ("", feedback_id):
            raise FollowupError(INVALID)
        repository.upsert_feedback(raw, source_stream="followup_history", run_kind="detail_readback")
        feedback_id, parent_id = parent_id, repository.followup_parent_id(parent_id)


def history(conn: sqlite3.Connection, row) -> tuple[dict[str, Any], str | None]:
    """Use WB observations only. No unpublished drafts, buyer identity or media URLs."""
    current = row
    visited = {row["feedback_id"]}
    messages, identity = [], []
    while previous := parent_id(conn, current):
        if previous in visited or len(visited) >= MAX_DEPTH:
            raise FollowupError(INVALID)
        visited.add(previous)
        parent = _row(conn, previous)
        if parent is None:
            raise FollowupError(MISSING)
        _verify_pair(conn, parent, current)
        content = json.loads(parent["content_json"])
        messages.append({**{name: content[name] for name in ("rating", "text", "pros", "cons", "tags")},
                         "public_reply": _public_reply(parent)})
        identity.append((previous, parent["content_version_hash"], parent["content_version"]))
        current = parent
    if not messages:
        return {}, None
    previous_reply = messages[0].pop("public_reply")
    result = {
        "previous_review_version": str(identity[0][2]),
        "previous_review_text": json.dumps(messages[::-1], ensure_ascii=False, sort_keys=True),
        "previous_public_reply": previous_reply,
    }
    digest = hashlib.sha256(json.dumps([identity, result], sort_keys=True).encode()).hexdigest()
    return result, digest
