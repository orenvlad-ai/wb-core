"""Durable server runtime for WB feedback synchronization and autoanswers.

This module intentionally contains no WB or OpenAI network calls.  It owns the
SQLite source of truth, idempotency, leases, hashes, policy settings and budget
reservations.  Network adapters and workers are separate modules.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import time
from typing import Any, Iterable, Iterator, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from packages.application import wb_autoanswers_followups as followups
from packages.contracts.wb_autoanswers import (
    AUTOANSWERS_CONTRACT_VERSION,
    AUTOANSWER_MODES,
    AUTO_SAFE_ROUTES,
    AUTOMATIC_PRIORITY_INDETERMINATE,
    AUTOMATIC_PRIORITY_RATING_ONLY,
    BACKFILL_FROM_DATE,
    CONTENT_CLASS_CONTENT_BEARING,
    CONTENT_CLASS_INDETERMINATE,
    CONTENT_CLASS_RATING_ONLY,
    EVALUATION_SIGNATURE,
    MODE_AUTO_ALL,
    MODE_AUTO_SAFE,
    MODE_DRAFT_ONLY,
    MODE_MANUAL,
    NODE_BOUNDARY_VERSION,
    PROCESSING_KIND_INSTALLATION_RETURN,
    PROCESSING_KIND_FROZEN_AI,
    PROCESSING_KIND_RATING_ONLY_TEMPLATE,
    PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE,
    PROMPT_BUNDLE_VERSION,
    ROUTE_RATING_ONLY_TEMPLATE,
    STATE_APPROVED,
    STATE_GENERATED,
    STATE_NEEDS_REVIEW,
    STATE_PROCESSING,
    STATE_PUBLISH_PENDING_READBACK,
    STATE_PUBLISHED,
    STATE_PUBLISHING,
    STATE_QUEUED,
    STATE_RETRYABLE_ERROR,
    STATE_SKIPPED,
    STATE_SYNCED,
    STATE_TERMINAL_ERROR,
    AutoanswersSettings,
    assert_transition,
    processing_key,
    publication_key,
    validate_mode,
)
from packages.application.wb_autoanswers_simple_positive import (
    CONTRACT as SIMPLE_POSITIVE_CONTRACT, select_template as select_simple_positive_template,
)
from packages.application.sqlite_contention import connect_sqlite
from packages.application.wb_autoanswers_failures import (
    provider_backoff, provider_cost_uncertain, recoverable_technical_failure,
)
from packages.application.root_storage_policy import (
    admit_root_write,
    predict_sqlite_backup_bytes,
    storage_destination_root,
)
from packages.application.wb_autoanswers_owner_policy import (
    OWNER_DECISION_REVISION,
    OWNER_POLICY_VERSION,
    OwnerPolicyUnsafePublicReplyError,
    apply_owner_policy,
    validate_final_owner_policy,
    classify_return_guard,
)
from packages.application.wb_autoanswers_chat_public import (
    has_chat_public_evidence,
    promote_chat_invitation,
    validate_promoted_chat_invitation,
)


SCHEMA_VERSION = 13  # Partial indexes on WB thread IDs only. No historical job rewrite.
AUTOANSWERS_STORE_SCHEMA_VERSION = 1
# Immutable proof of the one PR1711 pre-v12 snapshot retained under source schema 11.
_PR1711_ARCHIVE_PROOF = {
    "operation": "release-v3-c733744f1b5489d4323f765da751fcc7",
    "merge": "16b47f864a9ae8bca809450d9483558e1c329003",
    "manifest_sha256": "9aff054f4a99f312fd6577508c6303fd13e8c608d615cfe0ca51879051a9d52a",
    "snapshot_sha256": "6b47c9d493d13a6550718ed1c094b64860711d8042ca673b6a7ac1f18e5a1b54",
    "owner_uid": 0,
}
AUTOANSWERS_DB_FILENAME = "wb_autoanswers_runtime.sqlite3"
LEGACY_RUNTIME_DB_FILENAME = "registry_upload_runtime.sqlite3"
AUTOANSWERS_STORE_MANIFEST = "wb_autoanswers_store_migration_v1.json"
AUTOANSWERS_STORE_MIN_HEADROOM_BYTES = 256 * 1024 * 1024
AUTOANSWERS_STORE_COPY_BATCH_SIZE = 1_000
DEFAULT_DAILY_CAP_USD = Decimal("5.00")
DEFAULT_MONTHLY_CAP_USD = Decimal("50.00")
DEFAULT_HOURLY_CAP_USD = Decimal("0.50")
DEFAULT_MAX_PAID_REVIEWS_PER_HOUR = 20
DEFAULT_GLOBAL_PAID_REVIEW_CONCURRENCY = 1
DEFAULT_MAX_INFLIGHT_ROLE_CALLS = 1
DEFAULT_MAX_MATERIALIZED_PROCESSING_JOBS = 5
DEFAULT_WARNING_RATIO = Decimal("0.70")
MIN_OPERATOR_BUDGET_CAP_USD = Decimal("0.01")
MAX_OPERATOR_HOURLY_CAP_USD = Decimal("10.00")
MAX_OPERATOR_DAILY_CAP_USD = Decimal("50.00")
MAX_OPERATOR_MONTHLY_CAP_USD = Decimal("500.00")
MAX_OPERATOR_PAID_REVIEWS_PER_HOUR = 200
MAX_OPERATOR_PAID_REVIEW_CONCURRENCY = 4
MAX_OPERATOR_INFLIGHT_ROLE_CALLS = 8
MAX_OPERATOR_MATERIALIZED_PROCESSING_JOBS = 100
# Provider boundary limits each next role against this job's remaining reservation.
MAX_ASTRA_RESERVATION_USD = Decimal("2.00")
DEFAULT_JOB_RESERVATION_USD = Decimal("0.10")
DEFAULT_ESTIMATED_REVIEW_COST_USD = Decimal("0.12")
OWNER_REVIEW_DRAFT = "owner_failure_review_draft_v1"
OWNER_REVIEW_ERRORS = frozenset({
    "DRAFT_WB_RECHECK_REQUIRED",
    "OWNER_PIPELINE_INVALID", "OWNER_DECISION_MISSING", "OPENAI_INCOMPLETE",
    "ROLE_BUDGET_EXCEEDED", "PIPELINE_DEADLINE", "INPUT_COUNT_INVALID",
})
LEGACY_OWNER_V5 = "owner-policy-2026-08-08-v5"
DEFAULT_POLICY_VERSION = OWNER_POLICY_VERSION
PREVIOUS_POLICY_VERSION = "owner-policy-2026-08-01-v4"
RATING_ONLY_TEMPLATE_POLICY_VERSION = "owner-policy-2026-07-21-v2"
SAFE_PUBLIC_TEMPLATE_POLICY_VERSION = "owner-policy-2026-08-01-v4"
DEFAULT_LEASE_SECONDS = 300
PROCESSING_LEASE_SECONDS = 900  # media, 600s provider deadline and final checks
QUEUE_PROMOTION = timedelta(hours=1)
READBACK_ESCALATION = timedelta(days=1)
# The bound cutoff uses the repository clock. This exception only relaxes
# rating selection, never leases, run membership, retry delays or write guards.
# A long scheduler gap may conceal an hour of waiting before first discovery.
# Only reviews that already existed at resumption and were first observed
# from that point on get this promotion. Preserve first_seen_at for auditing.
_RESUMED_SQL = """(SELECT julianday(json_extract(cursor_json,'$.resumed_at'))
                   FROM sheet_vitrina_v1_wb_sync_state WHERE stream_key='wb_autoanswers_coordinator')"""
OVERDUE_SQL = f"""(CASE WHEN {_RESUMED_SQL} BETWEEN julianday(f.created_at_wb) AND julianday(f.first_seen_at)
                         THEN julianday(f.created_at_wb) ELSE julianday(f.first_seen_at) END <= julianday(?))"""
BUDGET_STOP_REASONS = frozenset({
    "hourly_budget_reached", "daily_budget_reached", "monthly_budget_reached", "paid_reviews_hourly_limit",
})
RECONCILIATION_STALL_THRESHOLD_SECONDS = 15 * 60
RECONCILIATION_ACTION_OUTCOMES = frozenset(
    {
        "generation_queued",
        "regeneration_queued",
        "publication_queued",
        "publication_rebound",
        "inflight_adopted",
    }
)
RECONCILIATION_PRESERVED_OUTCOMES = frozenset(
    {
        "classification_review_required",
        "external_answer_skipped",
        "official_processed_without_answer_skipped",
        "publication_bound_regeneration_preserved",
        "published_preserved",
        "readback_preserved",
        "review_required",
        "review_required_preserved",
        "skipped_preserved",
        "terminal_error_preserved",
    }
)
BACKLOG_PREVIEW_TTL_SECONDS = 900
TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
OFFICIAL_PROCESSED_STATE = "wbRu"
COMPRESSED_SCHEMA_BACKUP_CONTRACT = "wb_autoanswers_compressed_schema_backup_v10"
RATING_ONLY_POLICY_PATH = (
    Path(__file__).resolve().parents[1]
    / "contracts"
    / "wb_autoanswers_rating_only_policy_v2.json"
)
SAFE_PUBLIC_POLICY_PATH = (
    Path(__file__).resolve().parents[1]
    / "contracts"
    / "wb_autoanswers_safe_public_policy_v1.json"
)


class AutoanswersRuntimeError(RuntimeError):
    def __init__(self, message: str, *, code: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(value: datetime | None = None) -> str:
    current = value or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _owner_failure_evidence(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Preserve only controlled diagnostics, never arbitrary provider content."""
    stages = ("input", "classifier", "route", "writer", "validator", "rewrite",
              "fallback_selection", "fallback_check", "final")
    known = frozenset("""
        FACT_UNSUPPORTED ROUTE_MISMATCH CTA_MISMATCH MEDIA_FALSE_CLAIM PROMISE_UNAUTHORIZED
        BUYER_BLAME ISSUE_OMITTED POSITIVE_ORDER GREETING_INVALID STYLE_FORBIDDEN LENGTH_SOFT
        LENGTH_HARD PERSONAL_DATA CASE_CODE_INVALID SEMANTIC_DUPLICATE PRODUCT_CONTEXT_MISUSE
        MULTIPLE_ROUTES POSITIVE_UNGROUNDED EMPTY_FIVE_STAR_REPLIED OTHER
        PUBLIC_FOLLOWUP_QUESTION STYLE_FORBIDDEN_EXCLAMATION STYLE_FORBIDDEN_WRONG_ITEM_WORDING
        RETIRED_INSTALLATION_GUARANTEE SELLER_CHAT_PUBLIC_EVIDENCE_REQUEST CHAT_STAGE_QUESTION
        SELLER_CHAT_INVITATION_MISSING POSITIVE_COVERAGE_MISSING POSITIVE_COVERAGE_DUPLICATE
    """.split())
    result = {"stage": raw.get("stage") if raw.get("stage") in stages else "unknown",
              "decision": OWNER_DECISION_REVISION if raw.get("decision") == OWNER_DECISION_REVISION else "unknown"}
    if raw.get("cause") in (
        "NO_APPROVED_FALLBACK", "APPROVED_FALLBACK_GUARD_FAILED", "JSON_SCHEMA_INVALID", "OWNER_DECISION_MISSING",
        "OWNER_POLICY_CONFLICT", "ROUTE_GUARD_INVARIANT", "POLICY_TEMPLATE_GUARD",
    ):
        result["cause"] = raw["cause"]
    checks = raw.get("checks")
    result["checks"] = []
    for entry in (checks[:3] if isinstance(checks, list) else ()):
        if not isinstance(entry, dict) or entry.get("status") not in ("pass", "rewrite", "fallback"):
            continue
        check = {"status": entry["status"]}
        for key in ("violations", "guards"):
            values = entry.get(key)
            check[key] = [v for v in values[:30] if isinstance(v, str) and v in known] if isinstance(values, list) else []
        result["checks"].append(check)
    return result


def confirmed_inventory_time(cursor: Mapping[str, Any], now: datetime) -> datetime | None:
    """The same completeness contract applies to display and recovery."""
    completed = parse_timestamp(cursor.get("completed_at"))
    ids = cursor.get("feedback_ids")
    if (cursor.get("coverage_confirmed") is not True or cursor.get("active")
            or not completed or completed > now or not isinstance(ids, list)
            or not all(isinstance(key, str) and key.strip() for key in ids)
            or len(ids) != len(set(ids))
            or not all(type(cursor.get(key)) is int and cursor[key] == len(ids)
                       for key in ("remote_count_at_start", "remote_count_at_end"))):
        return None
    return completed


def automatic_admission_order(row: Mapping[str, Any], now: datetime, *, resumed_at: datetime | None = None) -> tuple:
    """Sort persisted WB observations before spending limited queue slots."""
    seen = parse_timestamp(row["first_seen_at"]) or now
    created = parse_timestamp(row["created_at_wb"]) or seen
    rating = AUTOMATIC_PRIORITY_INDETERMINATE
    if row["content_classification"] == CONTENT_CLASS_CONTENT_BEARING and row["rating"] in range(1, 6):
        rating = int(row["rating"])
    elif row["content_classification"] == CONTENT_CLASS_RATING_ONLY:
        rating = AUTOMATIC_PRIORITY_RATING_ONLY
    start = created if resumed_at and created <= resumed_at <= seen else seen
    overdue = start <= now - QUEUE_PROMOTION
    return (not row.get("attempts"), not overdue, created if overdue else now,
            rating, created, row["feedback_id"])


def _automatic_priority_order_sql(
    *, manual_predicate: str | None = None, promote_waiting: bool = True
) -> str:
    """Use one order for automatic admission, preparation and first send.

    A live selection binds one extra cutoff. Preview membership has a stable,
    time-independent order so crossing an hour cannot invalidate a preview.
    """
    retry_predicates = {
        "j.trigger_source='manual_generate'": "j.attempts>0",
        "p.request_source='manual'": "j.attempts>1 OR p.last_error_code IS NOT NULL",
    }
    created = "COALESCE(julianday(f.created_at_wb), julianday(f.first_seen_at))"
    order = []
    if manual_predicate:
        retry = retry_predicates[manual_predicate]
        order.extend([
            f"CASE WHEN {manual_predicate} THEN 0 ELSE 1 END",
            f"CASE WHEN {manual_predicate} THEN {created} END DESC",
            f"CASE WHEN {manual_predicate} THEN f.feedback_id END DESC",
            f"CASE WHEN {retry} THEN 0 ELSE 1 END",
        ])
    if promote_waiting:
        order.append(f"CASE WHEN {OVERDUE_SQL} THEN {created} END ASC NULLS LAST")
    order.extend([
        f"""CASE f.content_classification
              WHEN '{CONTENT_CLASS_CONTENT_BEARING}' THEN 0
              WHEN '{CONTENT_CLASS_INDETERMINATE}' THEN 1 ELSE 2 END""",
        f"""CASE WHEN f.content_classification='{CONTENT_CLASS_CONTENT_BEARING}'
                   AND f.rating BETWEEN 1 AND 5 THEN f.rating ELSE 6 END""",
        f"{created} ASC",
        "f.feedback_id ASC",
    ])
    return ", ".join(order)


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _zstd_decompressed_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    process = subprocess.Popen(
        ["zstd", "--decompress", "--stdout", "--quiet", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdout is not None
    for chunk in iter(lambda: process.stdout.read(1024 * 1024), b""):
        digest.update(chunk)
    _stdout, stderr = process.communicate()
    if process.returncode != 0:
        raise AutoanswersRuntimeError(
            "compressed schema backup decompression failed: "
            + stderr.decode("utf-8", errors="replace").strip(),
            code="schema_backup_failed",
        )
    return digest.hexdigest()


def _verified_compressed_schema_backup_status(
    runtime_dir: Path,
    *,
    verify_bytes: bool,
    required_source_database: str | None = None,
) -> dict[str, Any]:
    backup_dir = runtime_dir / "backups" / f"wb_autoanswers_schema_v{SCHEMA_VERSION}"
    manifests = sorted(backup_dir.glob("*.sqlite3.zst.manifest.json")) if backup_dir.is_dir() else []
    if not manifests:
        return {"count": 0, "latest_filename": None, "integrity_check": None, "sha256": None}
    manifest_path = manifests[-1]
    try:
        metadata = json.loads(manifest_path.read_text(encoding="utf-8"))
        filename = str(metadata.get("compressed_filename") or "")
        if (
            metadata.get("contract") != COMPRESSED_SCHEMA_BACKUP_CONTRACT
            or int(metadata.get("schema_version") or 0) != SCHEMA_VERSION
            or Path(filename).name != filename
            or metadata.get("sqlite_integrity_check") != "ok"
        ):
            raise ValueError("compressed schema backup manifest contract mismatch")
        if (
            required_source_database is not None
            and metadata.get("source_database") != required_source_database
        ):
            raise ValueError("compressed schema backup source database mismatch")
        archive = backup_dir / filename
        if not archive.is_file() or archive.stat().st_size != int(metadata.get("compressed_size") or -1):
            raise ValueError("compressed schema backup archive size mismatch")
        if verify_bytes:
            archive_sha = _sha256_path(archive)
            if archive_sha != str(metadata.get("compressed_sha256") or ""):
                raise ValueError("compressed schema backup archive hash mismatch")
            subprocess.run(
                ["zstd", "--test", "--quiet", str(archive)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=7200,
                check=True,
            )
            if _zstd_decompressed_sha256(archive) != str(metadata.get("snapshot_sha256") or ""):
                raise ValueError("compressed schema backup restore hash mismatch")
    except Exception as exc:
        if isinstance(exc, AutoanswersRuntimeError):
            raise
        raise AutoanswersRuntimeError(
            "compressed pre-schema backup verification failed",
            code="schema_backup_failed",
        ) from exc
    return {
        "count": len(manifests),
        "latest_filename": filename,
        "manifest_filename": manifest_path.name,
        "size_bytes": int(metadata["compressed_size"]),
        "integrity_check": "ok",
        "sha256": f"sha256:{metadata['compressed_sha256']}",
        "snapshot_sha256": f"sha256:{metadata['snapshot_sha256']}",
        "format": "zstd",
    }


def parse_timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalized_reply(value: Any) -> str:
    return " ".join(str(value or "").split()).strip()


def final_reply_hash(value: Any) -> str:
    return sha256_text(normalized_reply(value))


def _automatic_chat_evidence_valid(job: Mapping[str, Any]) -> bool:
    try:
        result = json.loads(str(job["result_json"] or "{}"))
    except (TypeError, ValueError):
        return False
    if not isinstance(result, dict):
        return False
    code = str(job["case_code"] or "")
    if not has_chat_public_evidence(result, code, str(job["final_reply"] or "")):
        return True
    return validate_promoted_chat_invitation(
        result=result, route=str(job["final_route"] or ""),
        reply=str(job["final_reply"] or ""), case_code=code,
    )


def _clean_text(value: Any) -> str:
    return " ".join(str(value or "").replace("\u0000", " ").split()).strip()


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def stable_media_url(value: Any) -> str:
    """Remove query/fragment churn while preserving the media object identity."""

    text = str(value or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    if not parsed.scheme or not parsed.netloc:
        return text.split("?", 1)[0].split("#", 1)[0]
    host = parsed.hostname.lower() if parsed.hostname else parsed.netloc.lower()
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return urlunsplit((parsed.scheme.lower(), host, parsed.path, "", ""))


def _tags(raw: Mapping[str, Any]) -> list[str]:
    values: list[str] = []
    for key in ("bables", "bubbles", "badges", "tags", "reviewTags", "review_tags", "chips"):
        value = raw.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, Mapping):
                    label = _clean_text(item.get("name") or item.get("label") or item.get("text"))
                else:
                    label = _clean_text(item)
                if label:
                    values.append(label)
    return sorted(set(values), key=lambda item: item.casefold())


def media_projection(raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    media: list[dict[str, Any]] = []
    photos = raw.get("photoLinks") or raw.get("photos") or []
    if isinstance(photos, list):
        for ordinal, item in enumerate(photos):
            record = _mapping(item)
            full = str(record.get("fullSize") or record.get("full_size") or record.get("url") or "").strip()
            mini = str(record.get("miniSize") or record.get("mini_size") or record.get("preview") or "").strip()
            media.append(
                {
                    "kind": "photo",
                    "ordinal": ordinal,
                    "stable_full": stable_media_url(full),
                    "stable_preview": stable_media_url(mini),
                    "source_full": full,
                    "source_preview": mini,
                }
            )
    video_value = raw.get("video") or raw.get("videos")
    videos = video_value if isinstance(video_value, list) else [video_value] if video_value else []
    for ordinal, item in enumerate(videos):
        record = _mapping(item)
        link = str(record.get("link") or record.get("url") or "").strip()
        preview = str(record.get("previewImage") or record.get("preview") or "").strip()
        media.append(
            {
                "kind": "video",
                "ordinal": ordinal,
                "stable_full": stable_media_url(link),
                "stable_preview": stable_media_url(preview),
                "source_full": link,
                "source_preview": preview,
                "duration_seconds": _safe_int(record.get("durationSec") or record.get("duration_seconds")),
            }
        )
    return media


def content_projection(raw: Mapping[str, Any]) -> dict[str, Any]:
    product = _mapping(raw.get("productDetails") or raw.get("product"))
    media = media_projection(raw)
    stable_media = [
        {
            "kind": item["kind"],
            "ordinal": item["ordinal"],
            "stable_full": item["stable_full"],
            "stable_preview": item["stable_preview"],
            **(
                {"duration_seconds": item.get("duration_seconds")}
                if item["kind"] == "video"
                else {}
            ),
        }
        for item in media
    ]
    rating = _safe_int(raw.get("productValuation") if raw.get("productValuation") is not None else raw.get("rating"))
    return {
        "text": _clean_text(raw.get("text")),
        "pros": _clean_text(raw.get("pros")),
        "cons": _clean_text(raw.get("cons")),
        "rating": rating,
        "product": {
            "nm_id": _safe_int(product.get("nmId") if product else raw.get("nmId")),
            "supplier_article": _clean_text(product.get("supplierArticle") or raw.get("supplierArticle")),
            "product_name": _clean_text(product.get("productName") or raw.get("productName")),
            "brand_name": _clean_text(product.get("brandName") or raw.get("brandName")),
            "size": _clean_text(product.get("size")),
        },
        "tags": _tags(raw),
        "media": stable_media,
    }


def observation_projection(raw: Mapping[str, Any]) -> dict[str, Any]:
    answer = raw.get("answer")
    answer_record = _mapping(answer)
    answer_text = _clean_text(answer_record.get("text") if answer_record else answer)
    return {
        "answer": {
            "text": answer_text,
            "state": _clean_text(answer_record.get("state")),
            "editable": answer_record.get("editable") if answer_record else None,
        },
        "state": _clean_text(raw.get("state")),
        "was_viewed": raw.get("wasViewed"),
        "order_status": _clean_text(raw.get("orderStatus")),
        "matching_size": _clean_text(raw.get("matchingSize")),
        "return_allowed": raw.get("isAbleReturnProductOrders"),
        "return_date": _clean_text(raw.get("returnProductOrdersDate")),
        "parent_feedback_id": _clean_text(raw.get("parentFeedbackId")),
        "child_feedback_id": _clean_text(raw.get("childFeedbackId")),
    }


def content_version_hash(raw: Mapping[str, Any]) -> str:
    return sha256_text(canonical_json(content_projection(raw)))


def wb_observation_hash(raw: Mapping[str, Any]) -> str:
    return sha256_text(canonical_json(observation_projection(raw)))


def _answer_text(raw: Mapping[str, Any]) -> str:
    return str(observation_projection(raw)["answer"]["text"])


def officially_processed_without_answer(raw: Mapping[str, Any]) -> bool:
    """Return the explicit WB processed disposition without inventing an answer.

    WB's ``isAnswered=true`` stream is a processed inventory: it also contains
    feedback automatically processed without a supplier answer (for example an
    empty rating-only review).  ``state=wbRu`` is the durable observation that
    distinguishes those rows from the actionable unanswered stream.
    """

    return (
        not _answer_text(raw)
        and _clean_text(raw.get("state")) == OFFICIAL_PROCESSED_STATE
    )


def _stored_officially_processed(raw_json: Any) -> bool:
    try:
        raw = json.loads(str(raw_json or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    return isinstance(raw, Mapping) and officially_processed_without_answer(raw)


def _feedback_row_officially_resolved(row: Any) -> bool:
    if row is None:
        return False
    return bool(row["answer_text"]) or _stored_officially_processed(row["raw_json"])


def _feedback_id(raw: Mapping[str, Any]) -> str:
    value = _clean_text(raw.get("id") or raw.get("feedbackId") or raw.get("feedback_id"))
    if not value:
        raise AutoanswersRuntimeError("WB feedback has no id", code="feedback_id_missing")
    return value


def _force_off_from_env(env: Mapping[str, str] | None = None) -> bool:
    source = env if env is not None else os.environ
    return str(source.get("WB_AUTOANSWERS_FORCE_OFF", "")).strip().lower() in TRUE_VALUES


def _money(value: Any) -> Decimal:
    try:
        amount = Decimal(str(value or "0"))
        if not amount.is_finite():
            raise ValueError("money value must be finite")
        return amount.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
    except Exception as exc:
        raise ValueError(f"invalid money value: {value}") from exc


def autoanswers_operator_limits_contract() -> dict[str, Any]:
    """Return the server-owned editable-limit bounds exposed to operators."""

    return {
        "contract_name": "wb_autoanswers_operator_limits_v1",
        "fields": {
            "hourly_cap_usd": {
                "minimum": float(MIN_OPERATOR_BUDGET_CAP_USD),
                "maximum": float(MAX_OPERATOR_HOURLY_CAP_USD),
                "step": 0.01,
            },
            "daily_cap_usd": {
                "minimum": float(MIN_OPERATOR_BUDGET_CAP_USD),
                "maximum": float(MAX_OPERATOR_DAILY_CAP_USD),
                "step": 0.01,
            },
            "monthly_cap_usd": {
                "minimum": float(MIN_OPERATOR_BUDGET_CAP_USD),
                "maximum": float(MAX_OPERATOR_MONTHLY_CAP_USD),
                "step": 0.01,
            },
            "max_paid_reviews_per_hour": {
                "minimum": 1,
                "maximum": MAX_OPERATOR_PAID_REVIEWS_PER_HOUR,
                "step": 1,
            },
            "global_paid_review_concurrency": {
                "minimum": 1,
                "maximum": MAX_OPERATOR_PAID_REVIEW_CONCURRENCY,
                "step": 1,
            },
            "max_inflight_role_calls": {
                "minimum": 1,
                "maximum": MAX_OPERATOR_INFLIGHT_ROLE_CALLS,
                "step": 1,
            },
            "max_materialized_processing_jobs": {
                "minimum": 1,
                "maximum": MAX_OPERATOR_MATERIALIZED_PROCESSING_JOBS,
                "step": 1,
            },
        },
        "relationships": [
            "hourly_cap_usd <= daily_cap_usd <= monthly_cap_usd",
            "global_paid_review_concurrency <= max_materialized_processing_jobs",
            "max_inflight_role_calls <= max_materialized_processing_jobs",
        ],
        "active_run_cap_mutable": False,
    }


def _astra_reservation(hourly: Decimal) -> Decimal:
    # Tiny operator budgets retain the prior micro-budget. The paid boundary
    # must count the prompt first and refuse roles that would overspend.
    if hourly <= DEFAULT_HOURLY_CAP_USD:
        return DEFAULT_JOB_RESERVATION_USD
    return min(hourly, MAX_ASTRA_RESERVATION_USD)


def autoanswers_settings_revision(settings: AutoanswersSettings) -> str:
    """Hash only the complete persisted settings projection."""

    persisted = {
        key: getattr(settings, key)
        for key in (
            "master_enabled",
            "mode",
            "enable_epoch",
            "policy_epoch",
            "enabled_at",
            "daily_cap_usd",
            "monthly_cap_usd",
            "hourly_cap_usd",
            "max_paid_reviews_per_hour",
            "global_paid_review_concurrency",
            "max_inflight_role_calls",
            "max_materialized_processing_jobs",
            "warning_ratio",
            "max_reservation_per_review_usd",
            "policy_version",
            "updated_at",
        )
    }
    encoded = json.dumps(
        persisted,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _autoanswers_settings_from_row(
    row: Mapping[str, Any],
    *,
    env: Mapping[str, str],
) -> AutoanswersSettings:
    force_off = _force_off_from_env(env)
    enabled = bool(row["master_enabled"])
    return AutoanswersSettings(
        master_enabled=enabled,
        force_off=force_off,
        effective_enabled=enabled and not force_off,
        mode=str(row["mode"]),
        enable_epoch=int(row["enable_epoch"]),
        policy_epoch=int(row["policy_epoch"]),
        enabled_at=str(row["enabled_at"]) if row["enabled_at"] else None,
        daily_cap_usd=float(row["daily_cap_usd"]),
        monthly_cap_usd=float(row["monthly_cap_usd"]),
        hourly_cap_usd=float(row["hourly_cap_usd"]),
        max_paid_reviews_per_hour=int(row["max_paid_reviews_per_hour"]),
        global_paid_review_concurrency=int(row["global_paid_review_concurrency"]),
        max_inflight_role_calls=int(row["max_inflight_role_calls"]),
        max_materialized_processing_jobs=int(
            row["max_materialized_processing_jobs"]
        ),
        warning_ratio=float(row["warning_ratio"]),
        max_reservation_per_review_usd=float(
            row["max_reservation_per_review_usd"]
        ),
        policy_version=str(row["policy_version"]),
        updated_at=str(row["updated_at"]),
    )


def _bounded_operator_integer(value: Any, *, label: str, maximum: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label}: укажите целое число от 1 до {maximum}")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            f"{label}: укажите целое число от 1 до {maximum}"
        ) from exc
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{label}: укажите целое число от 1 до {maximum}")
    if isinstance(value, str) and str(parsed) != value.strip().lstrip("+"):
        raise ValueError(f"{label}: укажите целое число от 1 до {maximum}")
    if parsed < 1 or parsed > maximum:
        raise ValueError(f"{label}: допустимо от 1 до {maximum}")
    return parsed


def _progress_percent(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    if numerator >= denominator:
        return 100.0
    return min(99.9, round(100 * max(0, numerator) / denominator, 1))


def _rating_only_policy() -> dict[str, Any]:
    policy = json.loads(RATING_ONLY_POLICY_PATH.read_text(encoding="utf-8"))
    if (
        policy.get("policy_version") != RATING_ONLY_TEMPLATE_POLICY_VERSION
        or policy.get("route") != ROUTE_RATING_ONLY_TEMPLATE
        or policy.get("openai_calls") != 0
    ):
        raise AutoanswersRuntimeError(
            "rating-only policy identity mismatch",
            code="rating_only_policy_mismatch",
        )
    return policy


def rating_only_template(feedback_id: str, rating: int) -> dict[str, Any]:
    normalized_rating = int(rating)
    templates = _rating_only_policy().get("templates") or {}
    choices = templates.get(str(normalized_rating))
    if normalized_rating not in {1, 2, 3, 4, 5} or not isinstance(choices, list) or not choices:
        raise AutoanswersRuntimeError(
            "rating-only template is unavailable",
            code="rating_only_template_missing",
        )
    index = int(hashlib.sha256(str(feedback_id).encode("utf-8")).hexdigest(), 16) % len(choices)
    return {
        "route": ROUTE_RATING_ONLY_TEMPLATE,
        "subcategory": f"rating_{normalized_rating}_empty",
        "template_id": f"rating_{normalized_rating}_empty_v{index + 1}",
        "reply": str(choices[index]),
        "policy_version": DEFAULT_POLICY_VERSION,
        "template_policy_version": RATING_ONLY_TEMPLATE_POLICY_VERSION,
    }


def _safe_public_policy() -> dict[str, Any]:
    policy = json.loads(SAFE_PUBLIC_POLICY_PATH.read_text(encoding="utf-8"))
    if (
        policy.get("policy_version") != SAFE_PUBLIC_TEMPLATE_POLICY_VERSION
        or policy.get("contract") != "wb_autoanswers_safe_public_policy_v1"
        or policy.get("route") != "public_only"
        or policy.get("openai_calls") != 0
    ):
        raise AutoanswersRuntimeError(
            "safe-public policy identity mismatch",
            code="safe_public_policy_mismatch",
        )
    return policy


def safe_public_template(feedback_id: str, rating: int) -> dict[str, Any]:
    """Return a deterministic public acknowledgement with no operator route.

    This server-owned policy is deliberately narrower than the frozen AI
    bundle.  It is used only after an audited seller-chat decision or a
    bounded technical failure, and never promises money, replacement, return,
    compensation or a Wildberries decision.
    """

    normalized_rating = int(rating or 0)
    policy = _safe_public_policy()
    template_group = "positive" if normalized_rating >= 4 else "neutral"
    choices = (policy.get("templates") or {}).get(template_group)
    if not isinstance(choices, list) or not choices:
        raise AutoanswersRuntimeError(
            "safe-public template is unavailable",
            code="safe_public_template_missing",
        )
    index = int(hashlib.sha256(str(feedback_id).encode("utf-8")).hexdigest(), 16) % len(choices)
    reply = str(choices[index]).strip()
    forbidden = [str(item) for item in policy.get("forbidden_patterns") or []]
    if not reply or any(re.search(pattern, reply, flags=re.IGNORECASE) for pattern in forbidden):
        raise AutoanswersRuntimeError(
            "safe-public template violates its policy",
            code="safe_public_template_unsafe",
        )
    return {
        "route": "public_only",
        "template_id": f"safe_public_{template_group}_v{index + 1}",
        "reply": reply,
        "policy_version": DEFAULT_POLICY_VERSION,
        "template_policy_version": SAFE_PUBLIC_TEMPLATE_POLICY_VERSION,
        "openai_calls": 0,
    }


def _content_is_rating_only(content_json: Any) -> bool:
    return classify_feedback_content(content_json) == CONTENT_CLASS_RATING_ONLY


def classify_feedback_content(
    content_json: Any,
    *,
    has_photo: Any = False,
    has_video: Any = False,
    canonical_media_present: bool = False,
) -> str:
    """Classify one current content version conservatively and deterministically.

    Persisted canonical media evidence always wins.  Malformed or contradictory
    content can never enter the zero-cost rating-only route.
    """

    try:
        content = json.loads(str(content_json or "{}"))
    except (TypeError, json.JSONDecodeError):
        return CONTENT_CLASS_INDETERMINATE
    if not isinstance(content, Mapping):
        return CONTENT_CLASS_INDETERMINATE
    if any(_clean_text(content.get(field)) for field in ("text", "pros", "cons")):
        return CONTENT_CLASS_CONTENT_BEARING
    if bool(has_photo) or bool(has_video) or bool(canonical_media_present):
        return CONTENT_CLASS_CONTENT_BEARING

    tags = content.get("tags", [])
    if not isinstance(tags, list):
        return CONTENT_CLASS_INDETERMINATE
    for tag in tags:
        if isinstance(tag, Mapping):
            value = tag.get("name") or tag.get("label") or tag.get("text")
        else:
            value = tag
        if _clean_text(value):
            return CONTENT_CLASS_CONTENT_BEARING

    media = content.get("media", [])
    if not isinstance(media, list):
        return CONTENT_CLASS_INDETERMINATE
    if any(bool(item) for item in media):
        return CONTENT_CLASS_CONTENT_BEARING

    rating = _safe_int(content.get("rating"))
    if rating in {1, 2, 3, 4, 5}:
        return CONTENT_CLASS_RATING_ONLY
    return CONTENT_CLASS_INDETERMINATE


def autoanswers_store_path(runtime_dir: Path) -> Path:
    return Path(runtime_dir) / AUTOANSWERS_DB_FILENAME


def legacy_autoanswers_store_path(runtime_dir: Path) -> Path:
    return Path(runtime_dir) / LEGACY_RUNTIME_DB_FILENAME


def _autoanswers_schema_table_names() -> list[str]:
    names = re.findall(
        r"CREATE TABLE IF NOT EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)",
        _SCHEMA_SQL,
        flags=re.IGNORECASE,
    )
    return list(dict.fromkeys(names))


def _legacy_autoanswers_store_exists(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    uri = f"file:{path.resolve()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as conn:
        conn.execute("PRAGMA query_only=ON")
        row = conn.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE type='table'
              AND name='sheet_vitrina_v1_wb_autoanswers_schema_migrations'
            """
        ).fetchone()
        return row is not None


def ensure_autoanswers_store(runtime_dir: Path) -> dict[str, Any]:
    """Create or migrate the physically isolated Autoanswers SQLite store.

    The legacy tables remain untouched as a rollback source.  A new candidate
    is copied from one read snapshot, fully reconciled by per-table SHA-256,
    integrity-checked, and only then atomically published.
    """

    runtime_dir = Path(runtime_dir)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    store_path = autoanswers_store_path(runtime_dir)
    manifest_path = runtime_dir / AUTOANSWERS_STORE_MANIFEST
    lock_path = runtime_dir / ".wb_autoanswers_store_migration.lock"
    with lock_path.open("a+b") as lock_handle:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            if store_path.is_file() and store_path.stat().st_size > 0:
                return _read_autoanswers_store_manifest(
                    store_path=store_path,
                    manifest_path=manifest_path,
                )
            legacy_path = legacy_autoanswers_store_path(runtime_dir)
            if not _legacy_autoanswers_store_exists(legacy_path):
                return {
                    "status": "new_store",
                    "store_schema_version": AUTOANSWERS_STORE_SCHEMA_VERSION,
                    "database": AUTOANSWERS_DB_FILENAME,
                    "legacy_source": False,
                }
            return _migrate_legacy_autoanswers_store(
                runtime_dir=runtime_dir,
                legacy_path=legacy_path,
                store_path=store_path,
                manifest_path=manifest_path,
            )
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def _migrate_legacy_autoanswers_store(
    *,
    runtime_dir: Path,
    legacy_path: Path,
    store_path: Path,
    manifest_path: Path,
) -> dict[str, Any]:
    table_names = _autoanswers_schema_table_names()
    estimated_bytes = _legacy_autoanswers_allocated_bytes(legacy_path, table_names)
    available_bytes = shutil.disk_usage(runtime_dir).free
    required_bytes = max(
        AUTOANSWERS_STORE_MIN_HEADROOM_BYTES,
        estimated_bytes * 2 + AUTOANSWERS_STORE_MIN_HEADROOM_BYTES,
    )
    if available_bytes < required_bytes:
        raise AutoanswersRuntimeError(
            "insufficient capacity for isolated autoanswers store migration",
            code="autoanswers_store_migration_capacity",
            retryable=False,
        )

    last_change_error: Exception | None = None
    for attempt in range(1, 4):
        candidate_path = runtime_dir / (
            f".{AUTOANSWERS_DB_FILENAME}.migrating.{os.getpid()}.{uuid4().hex}"
        )
        try:
            migration = _copy_legacy_autoanswers_snapshot(
                legacy_path=legacy_path,
                candidate_path=candidate_path,
                table_names=table_names,
            )
            if migration["source_data_version_before"] != migration["source_data_version_after"]:
                raise AutoanswersRuntimeError(
                    "legacy autoanswers store changed during snapshot copy",
                    code="autoanswers_store_migration_source_changed",
                    retryable=True,
                )
            os.chmod(candidate_path, 0o600)
            _fsync_path(candidate_path)
            prepared_at = iso_utc()
            prepared_manifest = {
                "contract_name": "wb_autoanswers_store_migration_v1",
                "status": "prepared",
                "store_schema_version": AUTOANSWERS_STORE_SCHEMA_VERSION,
                "database": AUTOANSWERS_DB_FILENAME,
                "legacy_database": LEGACY_RUNTIME_DB_FILENAME,
                "legacy_retained": True,
                "source_data_version_before": migration["source_data_version_before"],
                "source_data_version_after": migration["source_data_version_after"],
                "estimated_source_bytes": estimated_bytes,
                "candidate_size_bytes": candidate_path.stat().st_size,
                "table_evidence": migration["table_evidence"],
                "integrity_check": migration["integrity_check"],
                "foreign_key_check_rows": migration["foreign_key_check_rows"],
                "attempt": attempt,
                "prepared_at": prepared_at,
            }
            _write_private_json(manifest_path, prepared_manifest)
            os.replace(candidate_path, store_path)
            _fsync_directory(runtime_dir)
            with closing(
                connect_sqlite(
                    store_path,
                    timeout_ms=300_000,
                    priority="background",
                    isolation_level=None,
                )
            ) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            manifest = {
                **prepared_manifest,
                "status": "migrated",
                "rollback": (
                    "run the repo-owned Autoanswers store rollback under the "
                    "deployment quiet window before deploying older code"
                ),
                "isolated_size_bytes": store_path.stat().st_size,
                "created_at": iso_utc(),
            }
            _write_private_json(manifest_path, manifest)
            return manifest
        except AutoanswersRuntimeError as exc:
            candidate_path.unlink(missing_ok=True)
            Path(str(candidate_path) + "-wal").unlink(missing_ok=True)
            Path(str(candidate_path) + "-shm").unlink(missing_ok=True)
            last_change_error = exc
            if not exc.retryable or attempt >= 3:
                raise
            time.sleep(0.25 * attempt)
        except Exception:
            candidate_path.unlink(missing_ok=True)
            Path(str(candidate_path) + "-wal").unlink(missing_ok=True)
            Path(str(candidate_path) + "-shm").unlink(missing_ok=True)
            raise
    assert last_change_error is not None
    raise last_change_error


def _copy_legacy_autoanswers_snapshot(
    *,
    legacy_path: Path,
    candidate_path: Path,
    table_names: Sequence[str],
) -> dict[str, Any]:
    source_uri = f"file:{legacy_path.resolve()}?mode=ro"
    source = sqlite3.connect(source_uri, uri=True, timeout=30, isolation_level=None)
    target = connect_sqlite(
        candidate_path,
        timeout_ms=300_000,
        priority="background",
        isolation_level=None,
    )
    source.row_factory = sqlite3.Row
    target.row_factory = sqlite3.Row
    try:
        source.execute("PRAGMA query_only=ON")
        source.execute("PRAGMA foreign_keys=ON")
        target.execute("PRAGMA journal_mode=DELETE")
        target.execute("PRAGMA foreign_keys=OFF")
        target.executescript(_SCHEMA_SQL)
        source_data_version_before = int(source.execute("PRAGMA data_version").fetchone()[0])
        source.execute("BEGIN")
        target.execute("BEGIN IMMEDIATE")
        table_evidence: dict[str, dict[str, Any]] = {}
        try:
            for table_name in table_names:
                if not _sqlite_table_exists(source, table_name):
                    continue
                source_columns = _sqlite_table_columns(source, table_name)
                target_columns = _sqlite_table_columns(target, table_name)
                columns = [
                    column for column in target_columns if column in source_columns
                ]
                if not columns:
                    continue
                quoted_columns = ",".join(_quote_identifier(column) for column in columns)
                placeholders = ",".join("?" for _ in columns)
                source_cursor = source.execute(
                    f"SELECT {quoted_columns} FROM {_quote_identifier(table_name)} ORDER BY rowid"
                )
                digest = hashlib.sha256()
                row_count = 0
                while True:
                    rows = source_cursor.fetchmany(AUTOANSWERS_STORE_COPY_BATCH_SIZE)
                    if not rows:
                        break
                    tuples = [tuple(row[column] for column in columns) for row in rows]
                    for row in tuples:
                        _update_row_digest(digest, row)
                    target.executemany(
                        f"INSERT INTO {_quote_identifier(table_name)}({quoted_columns}) "
                        f"VALUES({placeholders})",
                        tuples,
                    )
                    row_count += len(tuples)
                table_evidence[table_name] = {
                    "row_count": row_count,
                    "source_sha256": digest.hexdigest(),
                    "columns": columns,
                }
            target.commit()
            source.commit()
        except Exception:
            target.rollback()
            source.rollback()
            raise
        source_data_version_after = int(source.execute("PRAGMA data_version").fetchone()[0])
        if source_data_version_before != source_data_version_after:
            return {
                "source_data_version_before": source_data_version_before,
                "source_data_version_after": source_data_version_after,
                "table_evidence": table_evidence,
                "integrity_check": "not_checked_source_changed",
                "foreign_key_check_rows": -1,
            }

        target.execute("PRAGMA foreign_keys=ON")
        for table_name, evidence in table_evidence.items():
            columns = [str(value) for value in evidence.get("columns") or []]
            quoted_columns = ",".join(_quote_identifier(column) for column in columns)
            digest = hashlib.sha256()
            count = 0
            cursor = target.execute(
                f"SELECT {quoted_columns} FROM {_quote_identifier(table_name)} ORDER BY rowid"
            )
            while True:
                rows = cursor.fetchmany(AUTOANSWERS_STORE_COPY_BATCH_SIZE)
                if not rows:
                    break
                for row in rows:
                    _update_row_digest(
                        digest,
                        tuple(row[column] for column in columns),
                    )
                count += len(rows)
            evidence["target_row_count"] = count
            evidence["target_sha256"] = digest.hexdigest()
            evidence["matching"] = (
                count == int(evidence["row_count"])
                and evidence["target_sha256"] == evidence["source_sha256"]
            )
            if not evidence["matching"]:
                raise AutoanswersRuntimeError(
                    f"autoanswers store migration reconciliation failed for {table_name}",
                    code="autoanswers_store_migration_reconciliation",
                )
        integrity_check = str(target.execute("PRAGMA integrity_check").fetchone()[0])
        foreign_key_rows = target.execute("PRAGMA foreign_key_check").fetchall()
        if integrity_check != "ok" or foreign_key_rows:
            raise AutoanswersRuntimeError(
                "autoanswers store migration integrity check failed",
                code="autoanswers_store_migration_integrity",
            )
        return {
            "source_data_version_before": source_data_version_before,
            "source_data_version_after": source_data_version_after,
            "table_evidence": table_evidence,
            "integrity_check": integrity_check,
            "foreign_key_check_rows": len(foreign_key_rows),
        }
    finally:
        source.close()
        target.close()


def _legacy_autoanswers_allocated_bytes(
    legacy_path: Path,
    table_names: Sequence[str],
) -> int:
    uri = f"file:{legacy_path.resolve()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as conn:
        conn.execute("PRAGMA query_only=ON")
        names = set(table_names)
        names.update(
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name IN ("
                + ",".join("?" for _ in table_names)
                + ")",
                tuple(table_names),
            ).fetchall()
            if str(row[0] or "")
        )
        if not names:
            return 0
        try:
            row = conn.execute(
                "SELECT COALESCE(SUM(pgsize),0) FROM dbstat WHERE name IN ("
                + ",".join("?" for _ in names)
                + ")",
                tuple(sorted(names)),
            ).fetchone()
            return max(0, int(row[0] or 0))
        except sqlite3.DatabaseError:
            return min(legacy_path.stat().st_size, 2 * 1024 * 1024 * 1024)


def _read_autoanswers_store_manifest(
    *,
    store_path: Path,
    manifest_path: Path,
) -> dict[str, Any]:
    legacy_source = legacy_autoanswers_store_path(store_path.parent)
    if not manifest_path.is_file():
        if _legacy_autoanswers_store_exists(legacy_source):
            raise AutoanswersRuntimeError(
                "isolated autoanswers store has no migration manifest",
                code="autoanswers_store_migration_manifest_missing",
                retryable=False,
            )
        return {
            "status": "ready",
            "store_schema_version": AUTOANSWERS_STORE_SCHEMA_VERSION,
            "database": AUTOANSWERS_DB_FILENAME,
            "legacy_source": False,
            "isolated_size_bytes": store_path.stat().st_size,
        }
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AutoanswersRuntimeError(
            "isolated autoanswers store migration manifest is invalid",
            code="autoanswers_store_migration_manifest_invalid",
            retryable=False,
        ) from exc
    if not isinstance(manifest, Mapping):
        raise AutoanswersRuntimeError(
            "isolated autoanswers store migration manifest is invalid",
            code="autoanswers_store_migration_manifest_invalid",
            retryable=False,
        )
    if str(manifest.get("status") or "") == "prepared":
        verification = _verify_autoanswers_store_against_evidence(
            store_path=store_path,
            table_evidence=dict(manifest.get("table_evidence") or {}),
        )
        recovered = {
            **dict(manifest),
            "status": "migrated",
            "created_at": iso_utc(),
            "recovered_after_interruption": True,
            "isolated_size_bytes": store_path.stat().st_size,
            "recovery_verification": verification,
        }
        _write_private_json(manifest_path, recovered)
        manifest = recovered
    if (
        str(manifest.get("contract_name") or "")
        != "wb_autoanswers_store_migration_v1"
        or str(manifest.get("status") or "") != "migrated"
    ):
        raise AutoanswersRuntimeError(
            "isolated autoanswers store migration is not complete",
            code="autoanswers_store_migration_incomplete",
            retryable=False,
        )
    payload: dict[str, Any] = {
        "status": "ready",
        "store_schema_version": AUTOANSWERS_STORE_SCHEMA_VERSION,
        "database": AUTOANSWERS_DB_FILENAME,
        "legacy_source": legacy_source.is_file(),
        "isolated_size_bytes": store_path.stat().st_size,
    }
    payload["migration_contract"] = str(manifest.get("contract_name") or "")
    payload["migration_status"] = str(manifest.get("status") or "")
    payload["migration_created_at"] = str(manifest.get("created_at") or "")
    payload["legacy_retained"] = bool(manifest.get("legacy_retained"))
    return payload


def _verify_autoanswers_store_against_evidence(
    *,
    store_path: Path,
    table_evidence: Mapping[str, Any],
) -> dict[str, Any]:
    uri = f"file:{store_path.resolve()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        for table_name, raw_evidence in sorted(table_evidence.items()):
            evidence = dict(raw_evidence or {})
            columns = [str(value) for value in evidence.get("columns") or []]
            quoted_columns = ",".join(
                _quote_identifier(column) for column in columns
            )
            digest = hashlib.sha256()
            row_count = 0
            cursor = conn.execute(
                f"SELECT {quoted_columns} FROM "
                f"{_quote_identifier(str(table_name))} ORDER BY rowid"
            )
            while True:
                rows = cursor.fetchmany(AUTOANSWERS_STORE_COPY_BATCH_SIZE)
                if not rows:
                    break
                for row in rows:
                    _update_row_digest(
                        digest,
                        tuple(row[column] for column in columns),
                    )
                row_count += len(rows)
            if (
                row_count != int(evidence.get("row_count") or 0)
                or digest.hexdigest() != str(evidence.get("source_sha256") or "")
            ):
                raise AutoanswersRuntimeError(
                    "interrupted autoanswers store migration readback failed",
                    code="autoanswers_store_migration_recovery_mismatch",
                    retryable=False,
                )
        integrity_check = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        foreign_key_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
        if integrity_check != "ok" or foreign_key_rows:
            raise AutoanswersRuntimeError(
                "interrupted autoanswers store migration integrity failed",
                code="autoanswers_store_migration_recovery_integrity",
                retryable=False,
            )
    return {
        "table_count": len(table_evidence),
        "integrity_check": integrity_check,
        "foreign_key_check_rows": len(foreign_key_rows),
    }


def _sqlite_table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
        is not None
    )


def _sqlite_table_columns(
    conn: sqlite3.Connection,
    table_name: str,
) -> list[str]:
    return [
        str(row["name"] if isinstance(row, sqlite3.Row) else row[1])
        for row in conn.execute(
            f"PRAGMA table_info({_quote_identifier(table_name)})"
        ).fetchall()
    ]


def _quote_identifier(value: str) -> str:
    normalized = str(value or "")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", normalized):
        raise ValueError("invalid SQLite identifier")
    return f'"{normalized}"'


def _update_row_digest(digest: Any, row: Sequence[Any]) -> None:
    for value in row:
        if value is None:
            encoded = b"N"
        elif isinstance(value, bytes):
            encoded = b"B" + value
        else:
            encoded = (
                type(value).__name__.encode("ascii", errors="replace")
                + b":"
                + str(value).encode("utf-8")
            )
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)


def _write_private_json(path: Path, payload: Mapping[str, Any]) -> None:
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp")
    descriptor = os.open(
        temp_path,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
        0o600,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(
                dict(payload),
                handle,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        _fsync_directory(path.parent)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def _fsync_path(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class AutoanswersRepository:
    def __init__(
        self,
        *,
        runtime_dir: Path,
        now_factory: Any = utc_now,
        env: Mapping[str, str] | None = None,
        schema_lock_held: bool = False,
    ) -> None:
        self.runtime_dir = Path(runtime_dir)
        self.store_status = ensure_autoanswers_store(self.runtime_dir)
        self.db_path = autoanswers_store_path(self.runtime_dir)
        self.now_factory = now_factory
        self.env = env
        self.ensure_schema(schema_lock_held=schema_lock_held)

    def _now(self) -> datetime:
        value = self.now_factory()
        if not isinstance(value, datetime):
            raise TypeError("now_factory must return datetime")
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _connect(self) -> sqlite3.Connection:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        conn = connect_sqlite(
            self.db_path,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def transaction(self, *, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def ensure_schema(self, *, schema_lock_held: bool = False) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        if self._schema_version_is_applied():
            return
        if schema_lock_held:
            self._ensure_schema_locked()
            return
        lock_path = self.runtime_dir / ".wb_autoanswers_schema.lock"
        with lock_path.open("a+b") as lock_handle:
            os.chmod(lock_path, 0o600)
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                if not self._schema_version_is_applied():
                    self._ensure_schema_locked()
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    def _ensure_schema_locked(self) -> None:
        if not self._schema_version_is_applied():
            self._backup_database_before_first_schema()
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            # sqlite3.executescript otherwise commits an already-open
            # transaction. Start the migration inside the script so
            # all additive DDL plus marker/settings rows are atomic.
            conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_SQL)
            # A complete native v10 already owns its business migration results.
            # The v11 audit guards must not replay legacy job/budget updates.
            legacy_versions = {
                int(row[0])
                for row in conn.execute(
                    "SELECT version FROM sheet_vitrina_v1_wb_autoanswers_schema_migrations "
                    "WHERE version BETWEEN 1 AND 10"
                )
            }
            if legacy_versions != set(range(1, 11)):
                self._migrate_schema_v10(conn)
            applied_at = iso_utc(self._now())
            conn.executemany(
                """
                INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswers_schema_migrations(
                    version,applied_at
                ) VALUES(?,?)
                """,
                [(version, applied_at) for version in range(1, SCHEMA_VERSION + 1)],
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswers_settings(
                    singleton, master_enabled, mode, enable_epoch, policy_epoch, enabled_at,
                    daily_cap_usd, monthly_cap_usd, hourly_cap_usd,
                    max_paid_reviews_per_hour, global_paid_review_concurrency,
                    max_inflight_role_calls, max_materialized_processing_jobs, warning_ratio,
                    max_reservation_per_review_usd, policy_version, updated_at
                ) VALUES(1, 0, ?, 0, 0, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    MODE_DRAFT_ONLY,
                    str(DEFAULT_DAILY_CAP_USD),
                    str(DEFAULT_MONTHLY_CAP_USD),
                    str(DEFAULT_HOURLY_CAP_USD),
                    DEFAULT_MAX_PAID_REVIEWS_PER_HOUR,
                    DEFAULT_GLOBAL_PAID_REVIEW_CONCURRENCY,
                    DEFAULT_MAX_INFLIGHT_ROLE_CALLS,
                    DEFAULT_MAX_MATERIALIZED_PROCESSING_JOBS,
                    str(DEFAULT_WARNING_RATIO),
                    str(DEFAULT_JOB_RESERVATION_USD),
                    DEFAULT_POLICY_VERSION,
                    iso_utc(self._now()),
                ),
            )
            previous = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1"
            ).fetchone()
            if previous["policy_version"] == LEGACY_OWNER_V5:
                reserved = _astra_reservation(_money(previous["hourly_cap_usd"]))
                conn.execute(
                    """UPDATE sheet_vitrina_v1_wb_autoanswers_settings
                       SET policy_version=?, max_reservation_per_review_usd=?, updated_at=?
                       WHERE singleton=1 AND policy_version=?""",
                    (DEFAULT_POLICY_VERSION, str(reserved), applied_at, LEGACY_OWNER_V5),
                )
                self._audit(
                    conn, aggregate_type="settings", aggregate_id="1",
                    event_type="owner_policy_v6_activated", actor_type="migration", actor_id="schema_v12",
                    details={"previous_policy": LEGACY_OWNER_V5, "policy_version": DEFAULT_POLICY_VERSION,
                             "previous_reservation": previous["max_reservation_per_review_usd"],
                             "reservation": str(reserved)}, at=self._now(),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _schema_version_is_applied(self) -> bool:
        if not self.db_path.exists() or self.db_path.stat().st_size == 0:
            return False
        uri = f"file:{self.db_path.resolve()}?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=10)) as conn:
                table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    ("sheet_vitrina_v1_wb_autoanswers_schema_migrations",),
                ).fetchone()
                if table is None:
                    return False
                versions = {
                    int(row[0])
                    for row in conn.execute(
                        """
                        SELECT version
                        FROM sheet_vitrina_v1_wb_autoanswers_schema_migrations
                        WHERE version BETWEEN 1 AND ?
                        """,
                        (SCHEMA_VERSION,),
                    ).fetchall()
                }
                return versions == set(range(1, SCHEMA_VERSION + 1))
        except sqlite3.DatabaseError as exc:
            raise AutoanswersRuntimeError(
                "runtime database is unreadable before autoanswers schema migration",
                code="schema_preflight_failed",
            ) from exc

    def _backup_database_before_first_schema(self) -> Path | None:
        """Create and verify a coherent backup before the first additive schema."""

        if not self.db_path.exists() or self.db_path.stat().st_size == 0:
            return None
        # A historical compressed snapshot cannot prove the current committed
        # state. Every pending v12+ migration requires a fresh coherent raw copy.
        if SCHEMA_VERSION < 12:
            compressed = _verified_compressed_schema_backup_status(self.runtime_dir, verify_bytes=True)
            if int(compressed.get("count") or 0) > 0:
                return (self.runtime_dir / "backups" / f"wb_autoanswers_schema_v{SCHEMA_VERSION}"
                        / str(compressed["latest_filename"]))
        schema_root = f"wb_autoanswers_schema_v{SCHEMA_VERSION}"
        backup_dir = (
            storage_destination_root(
                "autoanswers_first_schema",
                relative_root=schema_root,
            )
            if self.runtime_dir.resolve(strict=False)
            == Path("/opt/wb-core-runtime/state")
            else self.runtime_dir / "backups" / schema_root
        )
        stamp = self._now().strftime("%Y%m%dT%H%M%SZ")
        backup_path = backup_dir / (
            f"registry_upload_runtime__pre_autoanswers_v{SCHEMA_VERSION}__{stamp}__{uuid4().hex[:8]}.sqlite3"
        )
        admit_root_write(
            owner="autoanswers_first_schema",
            destination=backup_path,
            predicted_output_bytes=predict_sqlite_backup_bytes(self.db_path),
        )
        backup_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(backup_dir, 0o700)
        source_uri = f"file:{self.db_path.resolve()}?mode=ro"
        created = False
        try:
            # Never overwrite or remove an older copy, even on a name collision.
            descriptor = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            created = True
            os.close(descriptor)
            with sqlite3.connect(source_uri, uri=True, timeout=60) as source:
                source.execute("PRAGMA query_only=ON")
                with sqlite3.connect(backup_path, timeout=60) as target:
                    source.backup(target)
            os.chmod(backup_path, 0o600)
            with sqlite3.connect(f"file:{backup_path.resolve()}?mode=ro", uri=True, timeout=60) as verify:
                integrity = str(verify.execute("PRAGMA integrity_check").fetchone()[0])
            if integrity != "ok":
                raise sqlite3.DatabaseError(f"backup integrity_check={integrity}")
        except Exception as exc:
            if created:
                backup_path.unlink(missing_ok=True)
            raise AutoanswersRuntimeError(
                "verified backup failed; autoanswers schema was not applied",
                code="schema_backup_failed",
            ) from exc
        return backup_path

    @staticmethod
    def _migrate_schema_v2(conn: sqlite3.Connection) -> None:
        """Widen the persisted mode enum and add manual-review evidence columns."""

        settings_sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='sheet_vitrina_v1_wb_autoanswers_settings'"
        ).fetchone()
        settings_sql = str(settings_sql_row["sql"] or "") if settings_sql_row else ""
        if "'manual'" not in settings_sql:
            conn.execute(
                "ALTER TABLE sheet_vitrina_v1_wb_autoanswers_settings RENAME TO sheet_vitrina_v1_wb_autoanswers_settings_v1"
            )
            conn.execute(
                """
                CREATE TABLE sheet_vitrina_v1_wb_autoanswers_settings(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    master_enabled INTEGER NOT NULL DEFAULT 0 CHECK(master_enabled IN (0,1)),
                    mode TEXT NOT NULL DEFAULT 'draft_only' CHECK(mode IN ('manual','draft_only','auto_safe','auto_all')),
                    enable_epoch INTEGER NOT NULL DEFAULT 0,
                    enabled_at TEXT,
                    daily_cap_usd TEXT NOT NULL,
                    monthly_cap_usd TEXT NOT NULL,
                    warning_ratio TEXT NOT NULL,
                    max_reservation_per_review_usd TEXT NOT NULL,
                    policy_version TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT INTO sheet_vitrina_v1_wb_autoanswers_settings
                SELECT singleton, master_enabled, mode, enable_epoch, enabled_at,
                       daily_cap_usd, monthly_cap_usd, warning_ratio,
                       max_reservation_per_review_usd, policy_version, updated_at
                FROM sheet_vitrina_v1_wb_autoanswers_settings_v1
                """
            )
            conn.execute("DROP TABLE sheet_vitrina_v1_wb_autoanswers_settings_v1")

        def add_column(table: str, column: str, declaration: str) -> None:
            columns = {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if column not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

        job_table = "sheet_vitrina_v1_wb_autoanswer_jobs"
        for name, declaration in (
            ("manual_reply", "TEXT"),
            ("manual_reply_sha256", "TEXT"),
            ("manual_guard_passed", "INTEGER"),
            ("manual_guard_errors_json", "TEXT"),
            ("manual_reviewed_by", "TEXT"),
            ("manual_reviewed_at", "TEXT"),
            ("manual_edit_revision", "INTEGER NOT NULL DEFAULT 0"),
        ):
            add_column(job_table, name, declaration)

        publication_table = "sheet_vitrina_v1_wb_publication_jobs"
        for name, declaration in (
            ("request_source", "TEXT NOT NULL DEFAULT 'automatic'"),
            ("requested_by", "TEXT"),
            ("mode_at_enqueue", "TEXT"),
            ("manual_edit_revision", "INTEGER"),
        ):
            add_column(publication_table, name, declaration)
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_sv1_pub_jobs_one_create_per_version
            ON sheet_vitrina_v1_wb_publication_jobs(feedback_id, content_version)
            """
        )

    @staticmethod
    def _migrate_schema_v3(conn: sqlite3.Connection) -> None:
        """Add media-aware regeneration and resumable policy reconciliation.

        All changes are additive after the v2 mode widening.  Existing
        publication attempts are immutable and are deliberately excluded from
        the migration that quarantines text-only media failures.
        """

        AutoanswersRepository._migrate_schema_v2(conn)

        def add_column(table: str, column: str, declaration: str) -> None:
            columns = {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if column not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

        settings_table = "sheet_vitrina_v1_wb_autoanswers_settings"
        add_column(settings_table, "policy_epoch", "INTEGER NOT NULL DEFAULT 0")

        media_table = "sheet_vitrina_v1_wb_feedback_media"
        for name, declaration in (
            ("preview_local_path", "TEXT"),
            ("preview_sha256", "TEXT"),
            ("preview_mime_type", "TEXT"),
            ("preview_byte_size", "INTEGER"),
            ("expires_at", "TEXT"),
        ):
            add_column(media_table, name, declaration)

        job_table = "sheet_vitrina_v1_wb_autoanswer_jobs"
        for name, declaration in (
            ("policy_epoch", "INTEGER NOT NULL DEFAULT 0"),
            ("media_processing_version", "INTEGER NOT NULL DEFAULT 1"),
            ("regeneration_required", "INTEGER NOT NULL DEFAULT 0"),
            ("regeneration_reason", "TEXT"),
            ("manual_started", "INTEGER NOT NULL DEFAULT 0"),
        ):
            add_column(job_table, name, declaration)

        publication_table = "sheet_vitrina_v1_wb_publication_jobs"
        add_column(publication_table, "policy_epoch", "INTEGER NOT NULL DEFAULT 0")

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswer_job_revisions(
                revision_id TEXT PRIMARY KEY,
                processing_key TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_autoanswer_jobs(processing_key),
                media_processing_version INTEGER NOT NULL,
                previous_state TEXT NOT NULL,
                result_json TEXT,
                final_route TEXT,
                final_reply TEXT,
                final_reply_sha256 TEXT,
                media_uncertain INTEGER,
                actual_cost_usd TEXT NOT NULL DEFAULT '0',
                reason TEXT NOT NULL,
                archived_at TEXT NOT NULL,
                UNIQUE(processing_key, media_processing_version)
            );

            CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_cost_events(
                event_id TEXT PRIMARY KEY,
                processing_key TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_autoanswer_jobs(processing_key),
                media_processing_version INTEGER NOT NULL,
                actual_cost_usd TEXT NOT NULL,
                incurred_at TEXT NOT NULL,
                UNIQUE(processing_key, media_processing_version)
            );

            CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_transition_previews(
                preview_id TEXT PRIMARY KEY,
                target_selector_state TEXT NOT NULL,
                scope_from TEXT NOT NULL,
                scope_to TEXT,
                snapshot_sha256 TEXT NOT NULL,
                counts_json TEXT NOT NULL,
                estimated_cost_usd TEXT NOT NULL,
                budget_json TEXT NOT NULL,
                enable_epoch INTEGER NOT NULL,
                policy_epoch INTEGER NOT NULL,
                created_by TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                consumed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(
                sweep_id TEXT PRIMARY KEY,
                preview_id TEXT,
                policy_epoch INTEGER NOT NULL UNIQUE,
                target_mode TEXT NOT NULL,
                scope_from TEXT NOT NULL,
                scope_to TEXT,
                state TEXT NOT NULL CHECK(state IN ('queued','processing','succeeded','retryable_error','terminal_error')),
                cursor_json TEXT NOT NULL,
                totals_json TEXT NOT NULL,
                progress_json TEXT NOT NULL,
                lease_owner TEXT,
                lease_until TEXT,
                last_error_code TEXT,
                created_by TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_sv1_policy_sweeps_claim
            ON sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(state, lease_until, created_at);
            """
        )
        sweep_table = "sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps"
        add_column(sweep_table, "preview_id", "TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_sv1_policy_sweeps_preview "
            "ON sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(preview_id) "
            "WHERE preview_id IS NOT NULL"
        )

        # Only unpublished, unanswered text-only results are invalidated.  A
        # publication attempt is durable proof that the old aggregate must not
        # be rewritten by this migration.
        conn.execute(
            """
            UPDATE sheet_vitrina_v1_wb_autoanswer_jobs AS j
            SET regeneration_required=1,
                regeneration_reason='media_fetch_failed',
                state='needs_review',
                review_reasons_json='["media_uncertain","regeneration_required"]',
                updated_at=?
            WHERE j.media_uncertain=1
              AND COALESCE(j.regeneration_required,0)=0
              AND j.state<>'published'
              AND NOT EXISTS (
                    SELECT 1 FROM sheet_vitrina_v1_wb_publication_jobs p
                    JOIN sheet_vitrina_v1_wb_publication_attempts a
                      ON a.publication_key=p.publication_key
                    WHERE p.processing_key=j.processing_key
              )
              AND NOT EXISTS (
                    SELECT 1 FROM sheet_vitrina_v1_wb_feedbacks f
                    WHERE f.feedback_id=j.feedback_id AND (
                        COALESCE(f.answer_text,'')<>''
                        OR COALESCE(json_extract(f.raw_json,'$.state'),'')='wbRu'
                    )
              )
            """,
            (iso_utc(),),
        )

    @staticmethod
    def _migrate_schema_v4(conn: sqlite3.Connection) -> None:
        """Add bounded spend control, lazy-run evidence and zero-cost templates."""

        first_application = conn.execute(
            "SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_schema_migrations WHERE version=4"
        ).fetchone() is None
        AutoanswersRepository._migrate_schema_v3(conn)

        def add_column(table: str, column: str, declaration: str) -> None:
            columns = {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if column not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

        settings_table = "sheet_vitrina_v1_wb_autoanswers_settings"
        for name, declaration in (
            ("hourly_cap_usd", f"TEXT NOT NULL DEFAULT '{DEFAULT_HOURLY_CAP_USD}'"),
            ("max_paid_reviews_per_hour", f"INTEGER NOT NULL DEFAULT {DEFAULT_MAX_PAID_REVIEWS_PER_HOUR}"),
            ("global_paid_review_concurrency", f"INTEGER NOT NULL DEFAULT {DEFAULT_GLOBAL_PAID_REVIEW_CONCURRENCY}"),
            ("max_inflight_role_calls", f"INTEGER NOT NULL DEFAULT {DEFAULT_MAX_INFLIGHT_ROLE_CALLS}"),
            ("max_materialized_processing_jobs", f"INTEGER NOT NULL DEFAULT {DEFAULT_MAX_MATERIALIZED_PROCESSING_JOBS}"),
        ):
            add_column(settings_table, name, declaration)

        job_table = "sheet_vitrina_v1_wb_autoanswer_jobs"
        add_column(job_table, "processing_kind", f"TEXT NOT NULL DEFAULT '{PROCESSING_KIND_FROZEN_AI}'")
        add_column(job_table, "transition_run_id", "TEXT")

        publication_table = "sheet_vitrina_v1_wb_publication_jobs"
        add_column(publication_table, "transition_run_id", "TEXT")

        reservation_table = "sheet_vitrina_v1_wb_autoanswers_budget_reservations"
        for name, declaration in (
            ("transition_run_id", "TEXT"),
            ("expires_at", "TEXT"),
            ("provider_call_started_at", "TEXT"),
            ("released_reason", "TEXT"),
            ("settled_at", "TEXT"),
        ):
            add_column(reservation_table, name, declaration)

        preview_table = "sheet_vitrina_v1_wb_autoanswers_transition_previews"
        add_column(preview_table, "run_max_usd", "TEXT")
        add_column(preview_table, "run_max_paid_reviews", "INTEGER")
        add_column(preview_table, "estimated_unit_cost_usd", "TEXT")

        sweep_table = "sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps"
        for name, declaration in (
            ("transition_run_id", "TEXT"),
            ("run_max_usd", "TEXT"),
            ("run_max_paid_reviews", "INTEGER"),
            ("pause_reason", "TEXT"),
        ):
            add_column(sweep_table, name, declaration)

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_budget_adjustments(
                adjustment_id TEXT PRIMARY KEY,
                processing_key TEXT,
                amount_usd TEXT NOT NULL,
                reason TEXT NOT NULL,
                effective_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_failed_cost_events(
                event_id TEXT PRIMARY KEY,
                processing_key TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_autoanswer_jobs(processing_key),
                attempt_number INTEGER NOT NULL,
                transition_run_id TEXT,
                actual_cost_usd TEXT NOT NULL,
                usage_json TEXT NOT NULL,
                role_calls INTEGER NOT NULL,
                error_code TEXT NOT NULL,
                incurred_at TEXT NOT NULL,
                UNIQUE(processing_key, attempt_number)
            );

            CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_runtime_state(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                stop_reason TEXT,
                stop_details_json TEXT NOT NULL DEFAULT '{}',
                last_scheduler_tick_at TEXT,
                last_successful_ai_call_at TEXT,
                last_confirmed_publication_at TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_reconciliation_scope(
                sweep_id TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(sweep_id),
                feedback_id TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_feedbacks(feedback_id),
                content_version_at_preview INTEGER NOT NULL,
                content_version_hash_at_preview TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                PRIMARY KEY(sweep_id,feedback_id)
            );

            CREATE INDEX IF NOT EXISTS idx_sv1_ai_jobs_run_state
            ON sheet_vitrina_v1_wb_autoanswer_jobs(transition_run_id, state, available_at);
            CREATE INDEX IF NOT EXISTS idx_sv1_budget_reservation_expiry
            ON sheet_vitrina_v1_wb_autoanswers_budget_reservations(status, expires_at);
            CREATE INDEX IF NOT EXISTS idx_sv1_failed_cost_incurred
            ON sheet_vitrina_v1_wb_autoanswers_failed_cost_events(incurred_at, transition_run_id);
            CREATE INDEX IF NOT EXISTS idx_sv1_reconciliation_scope_feedback
            ON sheet_vitrina_v1_wb_autoanswers_reconciliation_scope(feedback_id,sweep_id);
            """
        )
        now = iso_utc()
        conn.execute(
            "INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswers_runtime_state(singleton,updated_at) VALUES(1,?)",
            (now,),
        )
        if first_application:
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_settings
                SET hourly_cap_usd=?, max_paid_reviews_per_hour=?,
                    global_paid_review_concurrency=?, max_inflight_role_calls=?,
                    max_materialized_processing_jobs=?, max_reservation_per_review_usd=?,
                    policy_version=?
                WHERE singleton=1
                """,
                (
                    str(DEFAULT_HOURLY_CAP_USD),
                    DEFAULT_MAX_PAID_REVIEWS_PER_HOUR,
                    DEFAULT_GLOBAL_PAID_REVIEW_CONCURRENCY,
                    DEFAULT_MAX_INFLIGHT_ROLE_CALLS,
                    DEFAULT_MAX_MATERIALIZED_PROCESSING_JOBS,
                    str(DEFAULT_JOB_RESERVATION_USD),
                    DEFAULT_POLICY_VERSION,
                ),
            )
        conn.execute(
            "UPDATE sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps "
            "SET transition_run_id=COALESCE(transition_run_id,sweep_id)"
        )
        conn.execute(
            """
            UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
            SET processing_kind=?
            WHERE EXISTS(
                SELECT 1 FROM sheet_vitrina_v1_wb_feedbacks f
                WHERE f.feedback_id=sheet_vitrina_v1_wb_autoanswer_jobs.feedback_id
                  AND f.content_version=sheet_vitrina_v1_wb_autoanswer_jobs.content_version
                  AND COALESCE(json_extract(f.content_json,'$.text'),'')=''
                  AND COALESCE(json_extract(f.content_json,'$.pros'),'')=''
                  AND COALESCE(json_extract(f.content_json,'$.cons'),'')=''
                  AND CAST(json_extract(f.content_json,'$.rating') AS INTEGER) BETWEEN 1 AND 5
            )
            """,
            (PROCESSING_KIND_RATING_ONLY_TEMPLATE,),
        )
        # Preserve the immutable incident row and correct future budget totals
        # with an additive adjustment. A terminal reservation is not evidence
        # of provider usage and must never be counted as actual spend.
        terminal_rows = conn.execute(
            """
            SELECT r.processing_key,r.actual_cost_usd,r.updated_at
            FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations r
            JOIN sheet_vitrina_v1_wb_autoanswer_jobs j USING(processing_key)
            WHERE r.status='settled' AND j.state='terminal_error'
              AND CAST(r.actual_cost_usd AS REAL)>0
              AND CAST(COALESCE(j.actual_cost_usd,'0') AS REAL)=0
            """
        ).fetchall()
        for row in terminal_rows:
            conn.execute(
                """
                INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswers_budget_adjustments(
                    adjustment_id,processing_key,amount_usd,reason,effective_at,created_at
                ) VALUES(?,?,?,?,?,?)
                """,
                (
                    f"v4-terminal-release:{row['processing_key']}",
                    row["processing_key"],
                    str(-_money(row["actual_cost_usd"])),
                    "terminal_reservation_was_not_actual_usage",
                    row["updated_at"],
                    now,
                ),
            )

    @staticmethod
    def _migrate_schema_v5(conn: sqlite3.Connection) -> None:
        """Persist canonical content classification and immutable run taxonomy."""

        first_application = conn.execute(
            "SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_schema_migrations WHERE version=5"
        ).fetchone() is None
        AutoanswersRepository._migrate_schema_v4(conn)

        def add_column(table: str, column: str, declaration: str) -> None:
            columns = {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if column not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

        feedback_table = "sheet_vitrina_v1_wb_feedbacks"
        scope_table = "sheet_vitrina_v1_wb_autoanswers_reconciliation_scope"
        add_column(
            feedback_table,
            "content_classification",
            f"TEXT NOT NULL DEFAULT '{CONTENT_CLASS_INDETERMINATE}'",
        )
        add_column(
            scope_table,
            "content_classification_at_preview",
            f"TEXT NOT NULL DEFAULT '{CONTENT_CLASS_INDETERMINATE}'",
        )
        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_sv1_feedbacks_class_priority
            ON sheet_vitrina_v1_wb_feedbacks(
                content_classification,
                created_at_wb DESC,
                first_seen_at DESC,
                feedback_id DESC
            );
            CREATE INDEX IF NOT EXISTS idx_sv1_scope_class_priority
            ON sheet_vitrina_v1_wb_autoanswers_reconciliation_scope(
                sweep_id,
                content_classification_at_preview,
                ordinal
            );
            """
        )
        conn.execute(
            f"""
            UPDATE {feedback_table} AS f
            SET content_classification = CASE
                WHEN COALESCE(f.has_photo,0)=1 OR COALESCE(f.has_video,0)=1
                  OR EXISTS(
                      SELECT 1 FROM sheet_vitrina_v1_wb_feedback_media m
                      WHERE m.feedback_id=f.feedback_id
                        AND m.content_version=f.content_version
                        AND m.kind IN ('photo','video','video_frame')
                  )
                  THEN '{CONTENT_CLASS_CONTENT_BEARING}'
                WHEN json_valid(f.content_json)=0
                  THEN '{CONTENT_CLASS_INDETERMINATE}'
                WHEN trim(COALESCE(json_extract(f.content_json,'$.text'),''))<>''
                  OR trim(COALESCE(json_extract(f.content_json,'$.pros'),''))<>''
                  OR trim(COALESCE(json_extract(f.content_json,'$.cons'),''))<>''
                  OR (
                    json_type(f.content_json,'$.tags')='array'
                    AND EXISTS(
                      SELECT 1 FROM json_each(json_extract(f.content_json,'$.tags'))
                      WHERE trim(COALESCE(CAST(value AS TEXT),''))<>''
                    )
                  )
                  OR (
                    json_type(f.content_json,'$.media')='array'
                    AND json_array_length(json_extract(f.content_json,'$.media'))>0
                  )
                  THEN '{CONTENT_CLASS_CONTENT_BEARING}'
                WHEN COALESCE(json_type(f.content_json,'$.tags'),'array')<>'array'
                  OR COALESCE(json_type(f.content_json,'$.media'),'array')<>'array'
                  THEN '{CONTENT_CLASS_INDETERMINATE}'
                WHEN CAST(json_extract(f.content_json,'$.rating') AS INTEGER) BETWEEN 1 AND 5
                  THEN '{CONTENT_CLASS_RATING_ONLY}'
                ELSE '{CONTENT_CLASS_INDETERMINATE}'
            END
            """
        )
        conn.execute(
            f"""
            UPDATE {scope_table}
            SET content_classification_at_preview=COALESCE((
                SELECT f.content_classification FROM {feedback_table} f
                WHERE f.feedback_id={scope_table}.feedback_id
                  AND f.content_version={scope_table}.content_version_at_preview
            ),'{CONTENT_CLASS_INDETERMINATE}')
            """
        )
        conn.execute(
            f"""
            UPDATE sheet_vitrina_v1_wb_autoanswer_jobs AS j
            SET processing_kind=CASE
                WHEN EXISTS(
                    SELECT 1 FROM {feedback_table} f
                    WHERE f.feedback_id=j.feedback_id
                      AND f.content_version=j.content_version
                      AND f.content_classification='{CONTENT_CLASS_RATING_ONLY}'
                ) THEN ? ELSE ? END
            WHERE EXISTS(
                SELECT 1 FROM {feedback_table} current_feedback
                WHERE current_feedback.feedback_id=j.feedback_id
                  AND current_feedback.content_version=j.content_version
            )
            """,
            (PROCESSING_KIND_RATING_ONLY_TEMPLATE, PROCESSING_KIND_FROZEN_AI),
        )
        # A v2 zero-cost result for a newly content-bearing review is retained
        # as evidence but may never be published or treated as a current draft.
        conn.execute(
            f"""
            UPDATE sheet_vitrina_v1_wb_autoanswer_jobs AS j
            SET regeneration_required=1,
                regeneration_reason='content_classification_v3_changed',
                state='{STATE_NEEDS_REVIEW}',
                review_reasons_json='["content_classification_v3_changed","regeneration_required"]',
                updated_at=?
            WHERE j.final_route=?
              AND j.state<>'{STATE_PUBLISHED}'
              AND EXISTS(
                  SELECT 1 FROM {feedback_table} f
                  WHERE f.feedback_id=j.feedback_id
                    AND f.content_version=j.content_version
                    AND f.content_classification<>'{CONTENT_CLASS_RATING_ONLY}'
              )
              AND NOT EXISTS(
                  SELECT 1 FROM sheet_vitrina_v1_wb_publication_jobs p
                  JOIN sheet_vitrina_v1_wb_publication_attempts a
                    ON a.publication_key=p.publication_key
                  WHERE p.processing_key=j.processing_key
              )
            """,
            (iso_utc(), ROUTE_RATING_ONLY_TEMPLATE),
        )
        if first_application:
            conn.execute(
                "UPDATE sheet_vitrina_v1_wb_autoanswers_settings SET policy_version=?, updated_at=? WHERE singleton=1",
                (DEFAULT_POLICY_VERSION, iso_utc()),
            )

    @staticmethod
    def _migrate_schema_v6(conn: sqlite3.Connection) -> None:
        """Add immutable conservative holds for provider-cost uncertainty."""

        AutoanswersRepository._migrate_schema_v5(conn)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds(
                hold_id TEXT PRIMARY KEY,
                processing_key TEXT NOT NULL
                    REFERENCES sheet_vitrina_v1_wb_autoanswer_jobs(processing_key),
                transition_run_id TEXT,
                upper_bound_usd TEXT NOT NULL,
                effective_at TEXT NOT NULL,
                reason TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                created_by TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(processing_key)
            );
            CREATE INDEX IF NOT EXISTS idx_sv1_budget_uncertainty_effective
            ON sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds(
                effective_at,
                transition_run_id
            );
            """
        )

    @staticmethod
    def _migrate_schema_v7(conn: sqlite3.Connection) -> None:
        """Add rolling run membership and per-attempt uncertainty evidence."""

        AutoanswersRepository._migrate_schema_v6(conn)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_rolling_admissions(
                admission_id TEXT PRIMARY KEY,
                sweep_id TEXT NOT NULL
                    REFERENCES sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(sweep_id),
                transition_run_id TEXT NOT NULL,
                feedback_id TEXT NOT NULL,
                content_version INTEGER NOT NULL,
                content_version_hash TEXT NOT NULL,
                content_classification TEXT NOT NULL,
                rating INTEGER,
                source_stream TEXT NOT NULL,
                source_sync_run_id TEXT,
                admission_source TEXT NOT NULL,
                version_created_at TEXT NOT NULL,
                admitted_at TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                UNIQUE(sweep_id, feedback_id, content_version),
                FOREIGN KEY(feedback_id, content_version)
                    REFERENCES sheet_vitrina_v1_wb_feedback_versions(feedback_id, content_version)
            );
            CREATE INDEX IF NOT EXISTS idx_sv1_rolling_admissions_run_priority
            ON sheet_vitrina_v1_wb_autoanswers_rolling_admissions(
                transition_run_id,
                content_classification,
                rating,
                admitted_at,
                feedback_id
            );
            CREATE INDEX IF NOT EXISTS idx_sv1_rolling_admissions_feedback
            ON sheet_vitrina_v1_wb_autoanswers_rolling_admissions(
                feedback_id,
                content_version,
                sweep_id
            );

            CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_rolling_state(
                sweep_id TEXT PRIMARY KEY
                    REFERENCES sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(sweep_id),
                cursor_created_at TEXT NOT NULL,
                cursor_feedback_id TEXT NOT NULL,
                cursor_content_version INTEGER NOT NULL,
                last_refresh_at TEXT,
                last_batch_count INTEGER NOT NULL DEFAULT 0,
                refresh_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts(
                uncertainty_id TEXT PRIMARY KEY,
                processing_key TEXT NOT NULL
                    REFERENCES sheet_vitrina_v1_wb_autoanswer_jobs(processing_key),
                attempt_number INTEGER NOT NULL,
                transition_run_id TEXT,
                upper_bound_usd TEXT NOT NULL,
                effective_at TEXT NOT NULL,
                error_code TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(processing_key, attempt_number)
            );
            CREATE INDEX IF NOT EXISTS idx_sv1_provider_uncertainty_effective
            ON sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts(
                effective_at,
                transition_run_id
            );

            CREATE INDEX IF NOT EXISTS idx_sv1_feedback_versions_admission_cursor
            ON sheet_vitrina_v1_wb_feedback_versions(
                created_at,
                feedback_id,
                content_version
            );
            """
        )

    @staticmethod
    def _migrate_schema_v8(conn: sqlite3.Connection) -> None:
        """Add monotonic per-member policy-reconciliation acknowledgements."""

        AutoanswersRepository._migrate_schema_v7(conn)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_reconciliation_acknowledgements(
                sweep_id TEXT NOT NULL
                    REFERENCES sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(sweep_id),
                feedback_id TEXT NOT NULL,
                content_version INTEGER NOT NULL,
                content_version_hash TEXT NOT NULL,
                policy_epoch INTEGER NOT NULL,
                transition_run_id TEXT NOT NULL,
                outcome TEXT NOT NULL,
                outcome_class TEXT NOT NULL
                    CHECK(outcome_class IN ('action','preserved','unchanged')),
                candidate_fingerprint TEXT NOT NULL,
                acknowledged_at TEXT NOT NULL,
                PRIMARY KEY(sweep_id,feedback_id,content_version)
            );
            CREATE INDEX IF NOT EXISTS idx_sv1_reconciliation_ack_sweep_outcome
            ON sheet_vitrina_v1_wb_autoanswers_reconciliation_acknowledgements(
                sweep_id,outcome_class,outcome,acknowledged_at
            );
            """
        )

    @staticmethod
    def _migrate_schema_v9(conn: sqlite3.Connection) -> None:
        """Bound publication lookup work in the operator status aggregate."""

        AutoanswersRepository._migrate_schema_v8(conn)
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_sv1_pub_jobs_processing_key
            ON sheet_vitrina_v1_wb_publication_jobs(processing_key)
            """
        )

    @staticmethod
    def _migrate_schema_v10(conn: sqlite3.Connection) -> None:
        """Add fingerprint-bound backlog-recovery run evidence.

        Policy v4 is intentionally not activated by this migration.  Existing
        production settings remain on v3 until the separately authorized
        canonical recovery runner applies an exact manifest.
        """

        AutoanswersRepository._migrate_schema_v9(conn)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_backlog_recovery_runs(
                recovery_id TEXT PRIMARY KEY,
                contract TEXT NOT NULL,
                manifest_sha256 TEXT NOT NULL,
                plan_fingerprint TEXT NOT NULL UNIQUE,
                pre_change_digest TEXT NOT NULL,
                expected_feedback_count INTEGER NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('planned','applied')),
                evidence_json TEXT NOT NULL,
                actor_id TEXT,
                created_at TEXT NOT NULL,
                applied_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_sv1_backlog_recovery_state
            ON sheet_vitrina_v1_wb_autoanswers_backlog_recovery_runs(
                state,created_at
            );
            """
        )

    def settings(self) -> AutoanswersSettings:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton = 1").fetchone()
        if row is None:
            raise AutoanswersRuntimeError("autoanswers settings missing", code="settings_missing")
        return _autoanswers_settings_from_row(
            row,
            env=self.env,
        )

    def update_settings(
        self,
        *,
        master_enabled: bool | None = None,
        mode: str | None = None,
        daily_cap_usd: Any | None = None,
        monthly_cap_usd: Any | None = None,
        hourly_cap_usd: Any | None = None,
        max_paid_reviews_per_hour: int | None = None,
        global_paid_review_concurrency: int | None = None,
        max_inflight_role_calls: int | None = None,
        max_materialized_processing_jobs: int | None = None,
        warning_ratio: Any | None = None,
        expected_policy_epoch: int | None = None,
        expected_settings_revision: str | None = None,
        actor_id: str,
        operator_command: Mapping[str, Any] | None = None,
        operator_outcome: dict[str, Any] | None = None,
    ) -> AutoanswersSettings:
        actor = _clean_text(actor_id)
        if not actor:
            raise ValueError("actor_id is required")
        from packages.application import operator_autoanswers_settings as operator
        operands = {key: value for key, value in locals().items() if key in operator.FIELDS}
        operator.verify_command(operator_command, actor=actor, operands=operands)
        now = self._now()
        with self.transaction() as conn:
            saved = operator.retained(conn, operator_command)
            if saved is not None:
                if operator_outcome is not None:operator_outcome['replayed']=True
                return _autoanswers_settings_from_row(saved['after'], env=self.env)
            current = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton = 1").fetchone()
            if current is None:
                raise AutoanswersRuntimeError("autoanswers settings missing", code="settings_missing")
            current_settings = _autoanswers_settings_from_row(
                current,
                env=self.env,
            )
            if (
                expected_policy_epoch is not None
                and int(expected_policy_epoch) != current_settings.policy_epoch
            ):
                raise AutoanswersRuntimeError(
                    "Настройки Autoanswers уже изменились. Обновите данные и повторите сохранение.",
                    code="policy_epoch_stale",
                )
            if (
                expected_settings_revision is not None
                and str(expected_settings_revision)
                != autoanswers_settings_revision(current_settings)
            ):
                raise AutoanswersRuntimeError(
                    "Лимиты Autoanswers уже изменились. Обновите данные и повторите сохранение.",
                    code="settings_revision_stale",
                )
            next_master = bool(current["master_enabled"]) if master_enabled is None else bool(master_enabled)
            if next_master and not bool(current["master_enabled"]) and _force_off_from_env(self.env):
                raise AutoanswersRuntimeError(
                    "autoanswers cannot be enabled while emergency force-off is active",
                    code="emergency_force_off",
                )
            next_mode = str(current["mode"]) if mode is None else validate_mode(mode)
            daily = _money(current["daily_cap_usd"] if daily_cap_usd is None else daily_cap_usd)
            monthly = _money(current["monthly_cap_usd"] if monthly_cap_usd is None else monthly_cap_usd)
            hourly = _money(current["hourly_cap_usd"] if hourly_cap_usd is None else hourly_cap_usd)
            paid_per_hour = _bounded_operator_integer(
                current["max_paid_reviews_per_hour"]
                if max_paid_reviews_per_hour is None
                else max_paid_reviews_per_hour,
                label="Платных отзывов в час",
                maximum=MAX_OPERATOR_PAID_REVIEWS_PER_HOUR,
            )
            paid_concurrency = _bounded_operator_integer(
                current["global_paid_review_concurrency"]
                if global_paid_review_concurrency is None
                else global_paid_review_concurrency,
                label="Одновременных платных отзывов",
                maximum=MAX_OPERATOR_PAID_REVIEW_CONCURRENCY,
            )
            role_concurrency = _bounded_operator_integer(
                current["max_inflight_role_calls"]
                if max_inflight_role_calls is None
                else max_inflight_role_calls,
                label="Одновременных role calls",
                maximum=MAX_OPERATOR_INFLIGHT_ROLE_CALLS,
            )
            materialized_limit = _bounded_operator_integer(
                current["max_materialized_processing_jobs"]
                if max_materialized_processing_jobs is None
                else max_materialized_processing_jobs,
                label="Глубина processing queue",
                maximum=MAX_OPERATOR_MATERIALIZED_PROCESSING_JOBS,
            )
            ratio = Decimal(str(current["warning_ratio"] if warning_ratio is None else warning_ratio))
            if (
                hourly < MIN_OPERATOR_BUDGET_CAP_USD
                or hourly > MAX_OPERATOR_HOURLY_CAP_USD
            ):
                raise ValueError(
                    "USD в час: допустимо от 0,01 до "
                    f"{MAX_OPERATOR_HOURLY_CAP_USD:.2f}"
                )
            if (
                daily < MIN_OPERATOR_BUDGET_CAP_USD
                or daily > MAX_OPERATOR_DAILY_CAP_USD
            ):
                raise ValueError(
                    "USD в день: допустимо от 0,01 до "
                    f"{MAX_OPERATOR_DAILY_CAP_USD:.2f}"
                )
            if (
                monthly < MIN_OPERATOR_BUDGET_CAP_USD
                or monthly > MAX_OPERATOR_MONTHLY_CAP_USD
            ):
                raise ValueError(
                    "USD в месяц: допустимо от 0,01 до "
                    f"{MAX_OPERATOR_MONTHLY_CAP_USD:.2f}"
                )
            if daily < hourly or monthly < daily:
                raise ValueError(
                    "Лимиты противоречат друг другу: USD в час ≤ USD в день ≤ USD в месяц"
                )
            if paid_concurrency > materialized_limit:
                raise ValueError(
                    "Глубина processing queue не может быть меньше числа "
                    "одновременных платных отзывов"
                )
            if role_concurrency > materialized_limit:
                raise ValueError(
                    "Глубина processing queue не может быть меньше числа "
                    "одновременных role calls"
                )
            if not ratio.is_finite() or ratio <= 0 or ratio >= 1:
                raise ValueError("warning_ratio must be between 0 and 1")
            epoch = int(current["enable_epoch"])
            policy_epoch = int(current["policy_epoch"])
            enabled_at = current["enabled_at"]
            if next_master and not bool(current["master_enabled"]):
                epoch += 1
                enabled_at = iso_utc(now)
            if next_master != bool(current["master_enabled"]) or next_mode != str(current["mode"]):
                policy_epoch += 1
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_settings
                SET master_enabled=?, mode=?, enable_epoch=?, policy_epoch=?, enabled_at=?,
                    daily_cap_usd=?, monthly_cap_usd=?, hourly_cap_usd=?,
                    max_paid_reviews_per_hour=?, global_paid_review_concurrency=?,
                    max_inflight_role_calls=?, max_materialized_processing_jobs=?,
                    warning_ratio=?, max_reservation_per_review_usd=?, updated_at=?
                WHERE singleton=1
                """,
                (
                    int(next_master), next_mode, epoch, policy_epoch, enabled_at,
                    str(daily), str(monthly), str(hourly), paid_per_hour,
                    paid_concurrency, role_concurrency, materialized_limit,
                    str(ratio), str(_astra_reservation(hourly)), iso_utc(now),
                ),
            )
            if policy_epoch != int(current["policy_epoch"]):
                stale_publications = conn.execute(
                    """
                    SELECT publication_key,processing_key,state
                    FROM sheet_vitrina_v1_wb_publication_jobs
                    WHERE policy_epoch<>? AND write_started_at IS NULL
                      AND state IN (?,?)
                    """,
                    (policy_epoch, STATE_APPROVED, STATE_PUBLISHING),
                ).fetchall()
                for publication in stale_publications:
                    conn.execute(
                        """
                        UPDATE sheet_vitrina_v1_wb_publication_jobs
                        SET state=?, last_error_code='policy_epoch_stale',
                            lease_owner=NULL, lease_until=NULL, updated_at=?
                        WHERE publication_key=?
                        """,
                        (STATE_NEEDS_REVIEW, iso_utc(now), publication["publication_key"]),
                    )
                    conn.execute(
                        """
                        UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                        SET state=?, last_error_code='policy_epoch_stale', updated_at=?
                        WHERE processing_key=? AND state<>?
                        """,
                        (
                            STATE_NEEDS_REVIEW,
                            iso_utc(now),
                            publication["processing_key"],
                            STATE_PUBLISHED,
                        ),
                    )
                    self._audit(
                        conn,
                        aggregate_type="publication_job",
                        aggregate_id=str(publication["publication_key"]),
                        event_type="publication_paused_by_policy_change",
                        actor_type="user",
                        actor_id=actor,
                        details={"policy_epoch": policy_epoch, "mode": next_mode},
                        at=now,
                        previous_state=str(publication["state"]),
                        next_state=STATE_NEEDS_REVIEW,
                    )
            self._audit(
                conn,
                aggregate_type="settings",
                aggregate_id="singleton",
                event_type="settings_updated",
                actor_type="user",
                actor_id=actor,
                details={
                    "master_enabled": next_master,
                    "mode": next_mode,
                    "enable_epoch": epoch,
                    "policy_epoch": policy_epoch,
                    "daily_cap_usd": str(daily),
                    "monthly_cap_usd": str(monthly),
                    "hourly_cap_usd": str(hourly),
                    "max_paid_reviews_per_hour": paid_per_hour,
                    "global_paid_review_concurrency": paid_concurrency,
                    "max_inflight_role_calls": role_concurrency,
                    "max_materialized_processing_jobs": materialized_limit,
                    "warning_ratio": str(ratio),
                },
                at=now,
            )
            after = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1").fetchone()
            saved_settings = _autoanswers_settings_from_row(after, env=self.env)
            operator.record(conn, operator_command, before=current, after=after,
                settings=saved_settings, at=iso_utc(now))
        return saved_settings

    def assert_effective_on(self, *, operation: str) -> AutoanswersSettings:
        settings = self.settings()
        if not settings.effective_enabled:
            reason = "emergency_force_off" if settings.force_off else "master_switch_off"
            raise AutoanswersRuntimeError(
                f"autoanswers is OFF; {operation} is blocked",
                code=reason,
            )
        return settings

    def record_scheduler_tick(self, *, errors: Sequence[Mapping[str, Any]]) -> None:
        now = self._now()
        with self.transaction() as conn:
            current = conn.execute(
                """
                SELECT stop_reason,stop_details_json
                FROM sheet_vitrina_v1_wb_autoanswers_runtime_state
                WHERE singleton=1
                """
            ).fetchone()
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_runtime_state
                SET last_scheduler_tick_at=?, updated_at=? WHERE singleton=1
                """,
                (iso_utc(now), iso_utc(now)),
            )
            if errors:
                code = _clean_text(errors[0].get("code"))
                lower_code = code.casefold()
                reason = (
                    "budget_state_unknown"
                    if code in {"node_timeout", "node_invalid_json"} or code.startswith("node_process_exit_")
                    else "openai_quota_exhausted" if "insufficient_quota" in lower_code
                    else "rate_limited" if "429" in code
                    else "retry_backoff" if bool(errors[0].get("retryable"))
                    else "worker_error"
                )
                # Unknown provider cost and exhausted quota are global paid
                # processing latches.  A later sync/publication error in the
                # same scheduler tick must not accidentally clear or obscure
                # the stronger fail-closed reason.
                current_reason = str(current["stop_reason"] or "") if current is not None else ""
                if current_reason not in {"budget_state_unknown", "openai_quota_exhausted"}:
                    details = {
                        "code": code,
                        "stage": _clean_text(errors[0].get("stage")),
                    }
                    for name in (
                        "wait_ms",
                        "retry_count",
                        "contention_phase",
                    ):
                        value = errors[0].get(name)
                        if value is not None:
                            details[name] = value
                    self._set_stop_reason(
                        conn,
                        reason,
                        details=details,
                        at=now,
                    )
            elif current is not None and str(current["stop_reason"] or "") == "worker_error":
                try:
                    current_details = json.loads(str(current["stop_details_json"] or "{}"))
                except json.JSONDecodeError:
                    current_details = {}
                if (
                    str(current_details.get("code") or "") == "publication_already_exists"
                    and str(current_details.get("stage") or "") in {"", "reconciliation"}
                ):
                    settings = conn.execute(
                        "SELECT policy_epoch FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1"
                    ).fetchone()
                    sweep = (
                        conn.execute(
                            """
                            SELECT sweep_id,transition_run_id
                            FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps
                            WHERE policy_epoch=?
                            ORDER BY created_at DESC
                            LIMIT 1
                            """,
                            (int(settings["policy_epoch"]),),
                        ).fetchone()
                        if settings is not None
                        else None
                    )
                    remaining_conflicts = 1
                    if sweep is not None:
                        remaining_conflicts = int(
                            conn.execute(
                                """
                                SELECT COUNT(*)
                                FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_scope rs
                                JOIN sheet_vitrina_v1_wb_feedbacks f
                                  ON f.feedback_id=rs.feedback_id
                                 AND f.content_version=rs.content_version_at_preview
                                 AND f.content_version_hash=rs.content_version_hash_at_preview
                                JOIN sheet_vitrina_v1_wb_autoanswer_jobs j
                                  ON j.feedback_id=f.feedback_id
                                 AND j.content_version=f.content_version
                                 AND j.bundle_version=?
                                JOIN sheet_vitrina_v1_wb_publication_jobs p
                                  ON p.processing_key=j.processing_key
                                WHERE rs.sweep_id=?
                                  AND COALESCE(f.answer_text,'')=''
                                  AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                                  AND COALESCE(j.policy_epoch,-1)<>?
                                  AND (COALESCE(j.regeneration_required,0)=1
                                       OR COALESCE(j.media_uncertain,0)=1)
                                  AND p.write_started_at IS NULL
                                  AND NOT EXISTS(
                                      SELECT 1
                                      FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_acknowledgements a
                                      WHERE a.sweep_id=?
                                        AND a.feedback_id=f.feedback_id
                                        AND a.content_version=f.content_version
                                        AND a.content_version_hash=f.content_version_hash
                                        AND a.outcome IN (
                                            'review_required_preserved',
                                            'publication_bound_regeneration_preserved'
                                        )
                                  )
                                """,
                                (
                                    PROMPT_BUNDLE_VERSION,
                                    sweep["sweep_id"],
                                    int(settings["policy_epoch"]),
                                    sweep["sweep_id"],
                                ),
                            ).fetchone()[0]
                        )
                    active_reservations = int(
                        conn.execute(
                            """
                            SELECT COUNT(*)
                            FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations
                            WHERE status='reserved'
                            """
                        ).fetchone()[0]
                    )
                    unresolved_uncertainty = len(
                        self._budget_uncertainty_candidates(conn)
                    )
                    if (
                        remaining_conflicts == 0
                        and active_reservations == 0
                        and unresolved_uncertainty == 0
                    ):
                        recovery_details = {
                            "recovered_code": "publication_already_exists",
                            "transition_run_id": str(
                                sweep["transition_run_id"] or sweep["sweep_id"]
                            ),
                            "policy_epoch": int(settings["policy_epoch"]),
                            "clean_scheduler_tick_at": iso_utc(now),
                            "remaining_publication_bound_conflicts": 0,
                            "active_reservations": 0,
                            "unresolved_uncertainty": 0,
                        }
                        self._set_stop_reason(
                            conn,
                            None,
                            details=recovery_details,
                            at=now,
                        )
                        self._audit(
                            conn,
                            aggregate_type="runtime",
                            aggregate_id="singleton",
                            event_type="publication_conflict_worker_latch_reconciled",
                            actor_type="worker",
                            actor_id="scheduler",
                            details=recovery_details,
                            at=now,
                            previous_state="worker_error",
                            next_state="running",
                        )

    def _audit(
        self,
        conn: sqlite3.Connection,
        *,
        aggregate_type: str,
        aggregate_id: str,
        event_type: str,
        actor_type: str,
        actor_id: str,
        details: Mapping[str, Any],
        at: datetime,
        previous_state: str | None = None,
        next_state: str | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO sheet_vitrina_v1_wb_autoanswers_audit_events(
                event_id, aggregate_type, aggregate_id, event_type,
                previous_state, next_state, actor_type, actor_id,
                bundle_version, evaluation_signature, details_json, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                uuid4().hex,
                aggregate_type,
                aggregate_id,
                event_type,
                previous_state,
                next_state,
                actor_type,
                actor_id,
                PROMPT_BUNDLE_VERSION,
                EVALUATION_SIGNATURE,
                canonical_json(dict(details)),
                iso_utc(at),
            ),
        )

    def upsert_feedback(
        self,
        raw: Mapping[str, Any],
        *,
        source_stream: str,
        run_kind: str,
        sync_run_id: str | None = None,
    ) -> dict[str, Any]:
        """Upsert one WB observation while versioning semantic content only.

        ``run_kind`` is either ``backfill`` or ``steady``.  Backfill rows are
        deliberately never auto-enqueued.  A review first observed while the
        persisted master switch is off also stays outside future automatic
        backlogs.  A force-off GET-only process may, however, preserve the
        current automatic enable epoch so the active worker can materialize
        the same unchanged observation after the read-only race.
        """

        if run_kind not in {"backfill", "steady", "reconciliation", "detail_readback"}:
            raise ValueError(f"unsupported sync run_kind: {run_kind}")
        feedback_id = _feedback_id(raw)
        now = self._now()
        content = content_projection(raw)
        observation = observation_projection(raw)
        content_hash = sha256_text(canonical_json(content))
        observation_hash = sha256_text(canonical_json(observation))
        media = media_projection(raw)
        content_classification = classify_feedback_content(
            canonical_json(content),
            has_photo=any(item["kind"] == "photo" for item in media),
            has_video=any(item["kind"] == "video" for item in media),
            canonical_media_present=bool(media),
        )
        product = content["product"]
        created_at_wb = _clean_text(raw.get("createdDate") or raw.get("created_at")) or None
        updated_at_wb = _clean_text(raw.get("updatedDate") or raw.get("updated_at")) or None
        answer_text = str(observation["answer"]["text"])
        processed_without_answer = officially_processed_without_answer(raw)
        officially_resolved = bool(answer_text) or processed_without_answer
        with self.transaction() as conn:
            current = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                (feedback_id,),
            ).fetchone()
            settings = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1"
            ).fetchone()
            if settings is None:
                raise AutoanswersRuntimeError("autoanswers settings missing", code="settings_missing")
            active_sweep = self._active_automatic_sweep(
                conn,
                policy_epoch=int(settings["policy_epoch"]),
            )
            is_new = current is None
            content_changed = is_new or str(current["content_version_hash"]) != content_hash
            observation_changed = is_new or str(current["wb_observation_hash"]) != observation_hash
            reused_content_version: int | None = None
            if content_changed and not is_new:
                reused = conn.execute(
                    """
                    SELECT content_version
                    FROM sheet_vitrina_v1_wb_feedback_versions
                    WHERE feedback_id=? AND content_version_hash=?
                    """,
                    (feedback_id, content_hash),
                ).fetchone()
                if reused is not None:
                    reused_content_version = int(reused["content_version"])
            content_version = (
                1
                if is_new
                else reused_content_version
                if reused_content_version is not None
                else int(current["content_version"]) + int(content_changed)
            )
            automatic_mode = str(settings["mode"]) != MODE_MANUAL
            persistent_automatic_intent = bool(settings["master_enabled"]) and automatic_mode
            effective_on = persistent_automatic_intent and not _force_off_from_env(self.env)
            current_processing_exists = conn.execute(
                "SELECT 1 FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (processing_key(feedback_id, content_version),),
            ).fetchone() is not None
            first_seen = (
                parse_timestamp(current["first_seen_at"])
                if current is not None
                else None
            )
            settings_updated_at = parse_timestamp(settings["updated_at"])
            legacy_current_settings_observation = bool(
                current is not None
                and current["auto_eligible_epoch"] is None
                and first_seen is not None
                and settings_updated_at is not None
                and first_seen > settings_updated_at
            )
            eligible_epoch: int | None = None
            if (
                is_new
                and run_kind == "steady"
                and persistent_automatic_intent
                and not officially_resolved
                and active_sweep is None
            ):
                eligible_epoch = int(settings["enable_epoch"])
            elif current is not None and current["auto_eligible_epoch"] is not None:
                eligible_epoch = int(current["auto_eligible_epoch"])
            elif (
                run_kind == "steady"
                and persistent_automatic_intent
                and active_sweep is None
                and not officially_resolved
                and not current_processing_exists
                and (content_changed or legacy_current_settings_observation)
            ):
                # Upgrade bridge for observations persisted by the pre-fix
                # reader/worker race.  A legacy NULL is adopted only when its
                # first observation is strictly newer than the current
                # settings revision, or when this active observation creates
                # a new semantic content version.  Rows observed while owner
                # OFF/manual precede the later settings revision and keep the
                # capped-history boundary.
                eligible_epoch = int(settings["enable_epoch"])

            first_seen_at = iso_utc(now) if is_new else str(current["first_seen_at"])
            conn.execute(
                """
                INSERT INTO sheet_vitrina_v1_wb_feedbacks(
                    feedback_id, created_at_wb, updated_at_wb, content_version,
                    content_version_hash, wb_observation_hash, content_json,
                    observation_json, raw_json, answer_text, rating, nm_id,
                    supplier_article, product_name, brand_name, has_photo,
                    has_video, source_stream, first_seen_at, last_seen_at,
                    sync_status, auto_eligible_epoch, last_sync_run_id
                    , content_classification
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(feedback_id) DO UPDATE SET
                    created_at_wb=excluded.created_at_wb,
                    updated_at_wb=excluded.updated_at_wb,
                    content_version=excluded.content_version,
                    content_version_hash=excluded.content_version_hash,
                    wb_observation_hash=excluded.wb_observation_hash,
                    content_json=excluded.content_json,
                    observation_json=excluded.observation_json,
                    raw_json=excluded.raw_json,
                    answer_text=excluded.answer_text,
                    rating=excluded.rating,
                    nm_id=excluded.nm_id,
                    supplier_article=excluded.supplier_article,
                    product_name=excluded.product_name,
                    brand_name=excluded.brand_name,
                    has_photo=excluded.has_photo,
                    has_video=excluded.has_video,
                    source_stream=excluded.source_stream,
                    last_seen_at=excluded.last_seen_at,
                    sync_status=excluded.sync_status,
                    auto_eligible_epoch=COALESCE(sheet_vitrina_v1_wb_feedbacks.auto_eligible_epoch, excluded.auto_eligible_epoch),
                    last_sync_run_id=excluded.last_sync_run_id,
                    content_classification=excluded.content_classification
                """,
                (
                    feedback_id,
                    created_at_wb,
                    updated_at_wb,
                    content_version,
                    content_hash,
                    observation_hash,
                    canonical_json(content),
                    canonical_json(observation),
                    canonical_json(dict(raw)),
                    answer_text,
                    content["rating"],
                    product["nm_id"],
                    product["supplier_article"],
                    product["product_name"],
                    product["brand_name"],
                    int(any(item["kind"] == "photo" for item in media)),
                    int(any(item["kind"] == "video" for item in media)),
                    _clean_text(source_stream),
                    first_seen_at,
                    iso_utc(now),
                    STATE_SYNCED,
                    eligible_epoch,
                    sync_run_id,
                    content_classification,
                ),
            )
            if content_changed and reused_content_version is None:
                conn.execute(
                    """
                    INSERT INTO sheet_vitrina_v1_wb_feedback_versions(
                        feedback_id, content_version, content_version_hash,
                        content_json, source_raw_json, created_at
                    ) VALUES(?,?,?,?,?,?)
                    """,
                    (
                        feedback_id,
                        content_version,
                        content_hash,
                        canonical_json(content),
                        canonical_json(dict(raw)),
                        iso_utc(now),
                    ),
                )
            for item in media:
                conn.execute(
                    """
                    INSERT INTO sheet_vitrina_v1_wb_feedback_media(
                        feedback_id, content_version, kind, ordinal,
                        stable_full_url, stable_preview_url, source_full_url,
                        source_preview_url, duration_seconds, fetch_status, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,'pending',?)
                    ON CONFLICT(feedback_id, content_version, kind, ordinal) DO UPDATE SET
                        source_full_url=excluded.source_full_url,
                        source_preview_url=excluded.source_preview_url,
                        duration_seconds=excluded.duration_seconds,
                        updated_at=excluded.updated_at
                    """,
                    (
                        feedback_id,
                        content_version,
                        item["kind"],
                        item["ordinal"],
                        item["stable_full"],
                        item["stable_preview"],
                        item["source_full"],
                        item["source_preview"],
                        item.get("duration_seconds"),
                        iso_utc(now),
                    ),
                )
            if is_new:
                self._audit(
                    conn,
                    aggregate_type="feedback",
                    aggregate_id=feedback_id,
                    event_type="feedback_discovered",
                    actor_type="sync",
                    actor_id=source_stream,
                    details={"run_kind": run_kind, "content_version": content_version},
                    at=now,
                    previous_state="discovered",
                    next_state=STATE_SYNCED,
                )
            elif content_changed or observation_changed:
                self._audit(
                    conn,
                    aggregate_type="feedback",
                    aggregate_id=feedback_id,
                    event_type="feedback_upserted",
                    actor_type="sync",
                    actor_id=source_stream,
                    details={
                        "content_changed": content_changed,
                        "observation_changed": observation_changed,
                        "content_version": content_version,
                    },
                    at=now,
                )
        return {
            "feedback_id": feedback_id,
            "is_new": is_new,
            "content_changed": content_changed,
            "observation_changed": observation_changed,
            "content_version": content_version,
            "content_version_hash": content_hash,
            "content_version_reused": reused_content_version is not None,
            "wb_observation_hash": observation_hash,
            "has_external_answer": bool(answer_text),
            "officially_processed_without_answer": processed_without_answer,
            "content_classification": content_classification,
            "first_seen_at": first_seen_at,
            "created_at_wb": created_at_wb,
            "rating": content["rating"],
            "auto_eligible_epoch": eligible_epoch,
            "auto_enqueue": bool(
                run_kind == "steady"
                and eligible_epoch is not None
                and effective_on
                and automatic_mode
                and active_sweep is None
                and eligible_epoch == int(settings["enable_epoch"])
                and not officially_resolved
                and not current_processing_exists
            ),
        }

    @staticmethod
    def _active_automatic_sweep(
        conn: sqlite3.Connection,
        *,
        policy_epoch: int,
    ) -> sqlite3.Row | None:
        row = conn.execute(
            """
            SELECT *
            FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps
            WHERE policy_epoch=? AND target_mode<>?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (int(policy_epoch), MODE_MANUAL),
        ).fetchone()
        if row is not None and str(row["state"]) == STATE_TERMINAL_ERROR:
            return None
        return row

    def refresh_rolling_admissions(
        self,
        *,
        actor_id: str,
        batch_size: int = 250,
    ) -> dict[str, Any] | None:
        """Append current unanswered content versions to the active automatic run.

        The initial owner-confirmed reconciliation scope remains immutable.
        This cursor scans only version rows created after the run started and
        advances across every scanned row, so restart/replay is bounded and
        idempotent even when rows are answered or superseded before admission.
        """

        settings = self.settings()
        if not settings.effective_enabled or settings.mode == MODE_MANUAL:
            return None
        limit = min(1000, max(1, int(batch_size)))
        now = self._now()
        with self.transaction() as conn:
            sweep = self._active_automatic_sweep(
                conn,
                policy_epoch=settings.policy_epoch,
            )
            if sweep is None:
                return None
            run_id = str(sweep["transition_run_id"] or sweep["sweep_id"])
            state = conn.execute(
                """
                SELECT *
                FROM sheet_vitrina_v1_wb_autoanswers_rolling_state
                WHERE sweep_id=?
                """,
                (sweep["sweep_id"],),
            ).fetchone()
            if state is None:
                cursor_created_at = str(sweep["created_at"])
                cursor_feedback_id = ""
                cursor_content_version = 0
                conn.execute(
                    """
                    INSERT INTO sheet_vitrina_v1_wb_autoanswers_rolling_state(
                        sweep_id,cursor_created_at,cursor_feedback_id,
                        cursor_content_version,last_refresh_at,last_batch_count,
                        refresh_count,created_at,updated_at
                    ) VALUES(?,?,?,?,NULL,0,0,?,?)
                    """,
                    (
                        sweep["sweep_id"],
                        cursor_created_at,
                        cursor_feedback_id,
                        cursor_content_version,
                        iso_utc(now),
                        iso_utc(now),
                    ),
                )
            else:
                cursor_created_at = str(state["cursor_created_at"])
                cursor_feedback_id = str(state["cursor_feedback_id"])
                cursor_content_version = int(state["cursor_content_version"])
            rows = conn.execute(
                """
                SELECT
                    v.feedback_id,
                    v.content_version,
                    v.content_version_hash,
                    v.created_at AS version_created_at,
                    f.content_version AS current_content_version,
                    f.content_version_hash AS current_content_hash,
                    f.content_classification,
                    f.rating,
                    f.answer_text,
                    f.raw_json,
                    f.source_stream,
                    f.last_sync_run_id,
                    f.created_at_wb,
                    f.first_seen_at
                FROM sheet_vitrina_v1_wb_feedback_versions v
                JOIN sheet_vitrina_v1_wb_feedbacks f
                  ON f.feedback_id=v.feedback_id
                WHERE (
                    v.created_at>? OR
                    (
                        v.created_at=? AND (
                            v.feedback_id>? OR
                            (v.feedback_id=? AND v.content_version>?)
                        )
                    )
                )
                ORDER BY v.created_at,v.feedback_id,v.content_version
                LIMIT ?
                """,
                (
                    cursor_created_at,
                    cursor_created_at,
                    cursor_feedback_id,
                    cursor_feedback_id,
                    cursor_content_version,
                    limit,
                ),
            ).fetchall()
            admitted = 0
            admitted_by_class: dict[str, int] = {}
            admitted_by_rating: dict[str, int] = {}
            scope_from = str(sweep["scope_from"] or BACKFILL_FROM_DATE)
            scope_to = str(sweep["scope_to"] or "")
            for row in rows:
                current_exact = (
                    int(row["content_version"]) == int(row["current_content_version"])
                    and str(row["content_version_hash"]) == str(row["current_content_hash"])
                )
                review_date = str(row["created_at_wb"] or row["first_seen_at"] or "")[:10]
                in_date_scope = bool(review_date and review_date >= scope_from)
                if scope_to:
                    in_date_scope = in_date_scope and review_date <= scope_to
                initial_exact = conn.execute(
                    """
                    SELECT 1
                    FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_scope
                    WHERE sweep_id=? AND feedback_id=?
                      AND content_version_at_preview=?
                      AND content_version_hash_at_preview=?
                    """,
                    (
                        sweep["sweep_id"],
                        row["feedback_id"],
                        row["content_version"],
                        row["content_version_hash"],
                    ),
                ).fetchone()
                if (
                    current_exact
                    and in_date_scope
                    and not str(row["answer_text"] or "")
                    and not _stored_officially_processed(row["raw_json"])
                    and initial_exact is None
                ):
                    classification = str(
                        row["content_classification"]
                        or CONTENT_CLASS_INDETERMINATE
                    )
                    evidence = {
                        "content_version_hash": str(row["content_version_hash"]),
                        "content_classification": classification,
                        "rating": row["rating"],
                        "source_stream": str(row["source_stream"] or ""),
                        "source_sync_run_id": row["last_sync_run_id"],
                        "version_created_at": str(row["version_created_at"]),
                        "cursor_contract": "feedback_version_created_at_v1",
                    }
                    inserted = int(
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswers_rolling_admissions(
                                admission_id,sweep_id,transition_run_id,feedback_id,
                                content_version,content_version_hash,content_classification,
                                rating,source_stream,source_sync_run_id,admission_source,
                                version_created_at,admitted_at,evidence_json
                            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                            """,
                            (
                                uuid4().hex,
                                sweep["sweep_id"],
                                run_id,
                                row["feedback_id"],
                                row["content_version"],
                                row["content_version_hash"],
                                classification,
                                row["rating"],
                                str(row["source_stream"] or "unknown"),
                                row["last_sync_run_id"],
                                "rolling_scheduler",
                                row["version_created_at"],
                                iso_utc(now),
                                canonical_json(evidence),
                            ),
                        ).rowcount
                        or 0
                    )
                    if inserted:
                        admitted += 1
                        admitted_by_class[classification] = (
                            admitted_by_class.get(classification, 0) + 1
                        )
                        rating_key = str(row["rating"] or "unknown")
                        admitted_by_rating[rating_key] = (
                            admitted_by_rating.get(rating_key, 0) + 1
                        )
                        conn.execute(
                            """
                            UPDATE sheet_vitrina_v1_wb_feedbacks
                            SET auto_eligible_epoch=?
                            WHERE feedback_id=?
                            """,
                            (settings.enable_epoch, row["feedback_id"]),
                        )
                        self._audit(
                            conn,
                            aggregate_type="rolling_admission",
                            aggregate_id=f"{run_id}:{row['feedback_id']}:{row['content_version']}",
                            event_type="feedback_version_admitted",
                            actor_type="scheduler",
                            actor_id=_clean_text(actor_id),
                            details=evidence,
                            at=now,
                        )
            if rows:
                last = rows[-1]
                cursor_created_at = str(last["version_created_at"])
                cursor_feedback_id = str(last["feedback_id"])
                cursor_content_version = int(last["content_version"])
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_rolling_state
                SET cursor_created_at=?,cursor_feedback_id=?,cursor_content_version=?,
                    last_refresh_at=?,last_batch_count=?,refresh_count=refresh_count+1,
                    updated_at=?
                WHERE sweep_id=?
                """,
                (
                    cursor_created_at,
                    cursor_feedback_id,
                    cursor_content_version,
                    iso_utc(now),
                    admitted,
                    iso_utc(now),
                    sweep["sweep_id"],
                ),
            )
            if admitted:
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps
                    SET state='queued',completed_at=NULL,pause_reason=NULL,updated_at=?
                    WHERE sweep_id=? AND state='succeeded'
                    """,
                    (iso_utc(now), sweep["sweep_id"]),
                )
            return {
                "sweep_id": str(sweep["sweep_id"]),
                "transition_run_id": run_id,
                "scanned": len(rows),
                "admitted": admitted,
                "admitted_by_class": admitted_by_class,
                "admitted_by_rating": admitted_by_rating,
                "last_refresh_at": iso_utc(now),
                "cursor": {
                    "created_at": cursor_created_at,
                    "feedback_id": cursor_feedback_id,
                    "content_version": cursor_content_version,
                },
                "has_more": len(rows) == limit,
            }

    def sync_cursor(self, stream_key: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_sync_state WHERE stream_key=?",
                (_clean_text(stream_key),),
            ).fetchone()
        if row is None:
            return None
        return {
            "stream_key": row["stream_key"],
            "cursor": json.loads(str(row["cursor_json"])),
            "watermark_at": row["watermark_at"],
            "last_success_at": row["last_success_at"],
            "updated_at": row["updated_at"],
        }

    def local_unanswered_count(self) -> int:
        with closing(self._connect()) as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM sheet_vitrina_v1_wb_feedbacks "
                    "WHERE COALESCE(answer_text,'')='' "
                    "AND COALESCE(json_extract(raw_json,'$.state'),'')<>'wbRu'"
                ).fetchone()[0]
            )

    def latest_feedback_id(self, *, sync_run_id: str | None = None) -> str | None:
        clauses: list[str] = []
        params: list[Any] = []
        if sync_run_id:
            clauses.append("last_sync_run_id=?")
            params.append(_clean_text(sync_run_id))
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        with closing(self._connect()) as conn:
            row = conn.execute(
                f"""
                SELECT feedback_id FROM sheet_vitrina_v1_wb_feedbacks
                {where}
                ORDER BY COALESCE(created_at_wb, first_seen_at) DESC, feedback_id DESC
                LIMIT 1
                """,
                params,
            ).fetchone()
        return str(row["feedback_id"]) if row is not None else None

    def operational_status(self) -> dict[str, Any]:
        """Return content-free production evidence for sync and safety gates."""

        with closing(self._connect()) as conn:
            feedback = conn.execute(
                """
                SELECT COUNT(*) AS total,
                       MIN(substr(created_at_wb,1,10)) AS min_created_date,
                       MAX(substr(created_at_wb,1,10)) AS max_created_date,
                       SUM(CASE WHEN COALESCE(answer_text,'')=''
                                      AND COALESCE(json_extract(raw_json,'$.state'),'')<>'wbRu'
                                THEN 1 ELSE 0 END) AS unanswered,
                       SUM(CASE WHEN COALESCE(answer_text,'')=''
                                      AND COALESCE(json_extract(raw_json,'$.state'),'')='wbRu'
                                THEN 1 ELSE 0 END) AS processed_without_answer,
                       SUM(CASE WHEN has_photo=1 THEN 1 ELSE 0 END) AS with_photo,
                       SUM(CASE WHEN has_video=1 THEN 1 ELSE 0 END) AS with_video
                FROM sheet_vitrina_v1_wb_feedbacks
                """
            ).fetchone()
            ai_rows = conn.execute(
                "SELECT state, COUNT(*) AS count FROM sheet_vitrina_v1_wb_autoanswer_jobs GROUP BY state"
            ).fetchall()
            publication_rows = conn.execute(
                "SELECT state, COUNT(*) AS count FROM sheet_vitrina_v1_wb_publication_jobs GROUP BY state"
            ).fetchall()
            cursor_rows = conn.execute(
                "SELECT stream_key, cursor_json, watermark_at, last_success_at, updated_at FROM sheet_vitrina_v1_wb_sync_state ORDER BY stream_key"
            ).fetchall()
            schema_rows = conn.execute(
                "SELECT version, applied_at FROM sheet_vitrina_v1_wb_autoanswers_schema_migrations ORDER BY version"
            ).fetchall()
            regeneration_required = int(
                conn.execute(
                    "SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE regeneration_required=1"
                ).fetchone()[0]
            )
            sweep_rows = conn.execute(
                "SELECT state, COUNT(*) AS count FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps GROUP BY state"
            ).fetchall()
            settings_row = conn.execute(
                "SELECT master_enabled,mode,policy_epoch FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1"
            ).fetchone()
            claimable_ai_jobs = int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM sheet_vitrina_v1_wb_autoanswer_jobs j
                    JOIN sheet_vitrina_v1_wb_feedbacks f
                      ON f.feedback_id=j.feedback_id
                     AND f.content_version=j.content_version
                     AND f.content_version_hash=j.content_version_hash
                    WHERE j.policy_epoch=? AND j.state IN (?,?,?)
                      AND COALESCE(f.answer_text,'')=''
                      AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                      AND (?<>? OR j.trigger_source='manual_generate')
                    """,
                    (
                        int(settings_row["policy_epoch"]),
                        STATE_QUEUED,
                        STATE_PROCESSING,
                        STATE_RETRYABLE_ERROR,
                        str(settings_row["mode"]),
                        MODE_MANUAL,
                    ),
                ).fetchone()[0]
            )
            claimable_publication_writes = int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM sheet_vitrina_v1_wb_publication_jobs p
                    JOIN sheet_vitrina_v1_wb_feedbacks f
                      ON f.feedback_id=p.feedback_id
                     AND f.content_version=p.content_version
                     AND f.content_version_hash=p.content_version_hash
                    WHERE p.policy_epoch=? AND p.write_started_at IS NULL AND p.state IN (?,?)
                      AND COALESCE(f.answer_text,'')=''
                      AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                    """,
                    (int(settings_row["policy_epoch"]), STATE_APPROVED, STATE_PUBLISHING),
                ).fetchone()[0]
            )
            backlog = conn.execute(
                """
                SELECT
                  COUNT(*) AS total,
                  MIN(COALESCE(f.created_at_wb,f.first_seen_at)) AS oldest_created_at,
                  MAX(COALESCE(f.created_at_wb,f.first_seen_at)) AS newest_created_at,
                  SUM(CASE WHEN j.processing_key IS NULL THEN 1 ELSE 0 END) AS not_materialized,
                  SUM(CASE WHEN j.state='needs_review' THEN 1 ELSE 0 END) AS needs_review,
                  SUM(CASE WHEN j.state='terminal_error' THEN 1 ELSE 0 END) AS terminal_error,
                  SUM(CASE WHEN j.final_route='seller_chat' THEN 1 ELSE 0 END) AS seller_chat,
                  SUM(CASE WHEN COALESCE(j.last_error_code,p.last_error_code)='policy_epoch_stale' THEN 1 ELSE 0 END) AS policy_epoch_stale,
                  SUM(CASE WHEN p.state='publish_pending_readback'
                            OR (p.state='retryable_error' AND p.retry_stage='readback')
                           THEN 1 ELSE 0 END) AS readback_pending,
                  SUM(CASE WHEN j.state IN ('queued','processing','retryable_error','approved')
                            OR p.state IN ('approved','publishing','publish_pending_readback')
                           THEN 1 ELSE 0 END) AS active,
                  SUM(CASE WHEN j.processing_kind=? AND j.state IN ('queued','processing')
                           THEN 1 ELSE 0 END) AS safe_recovery_active
                FROM sheet_vitrina_v1_wb_feedbacks f
                LEFT JOIN sheet_vitrina_v1_wb_autoanswer_jobs j
                  ON j.feedback_id=f.feedback_id
                 AND j.content_version=f.content_version
                 AND j.bundle_version=?
                LEFT JOIN sheet_vitrina_v1_wb_publication_jobs p
                  ON p.processing_key=j.processing_key
                WHERE COALESCE(f.answer_text,'')=''
                  AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                """,
                (PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE, PROMPT_BUNDLE_VERSION),
            ).fetchone()
        backup_dir = self.runtime_dir / "backups" / f"wb_autoanswers_schema_v{SCHEMA_VERSION}"
        backups = sorted(backup_dir.glob("*.sqlite3")) if backup_dir.is_dir() else []
        retained = self._retained_pr1711_schema_backup_status(verify_bytes=False)
        compressed = retained if retained is not None else _verified_compressed_schema_backup_status(
            self.runtime_dir,
            verify_bytes=False,
        )
        settings = self.settings()
        return {
            "persistence": {
                **dict(self.store_status),
                "database": self.db_path.name,
                "isolated_from_registry": (
                    self.db_path.name == AUTOANSWERS_DB_FILENAME
                ),
            },
            "settings": {
                "master_enabled": settings.master_enabled,
                "force_off": settings.force_off,
                "effective_enabled": settings.effective_enabled,
                "mode": settings.mode,
                "enable_epoch": settings.enable_epoch,
                "policy_epoch": settings.policy_epoch,
            },
            "feedbacks": {
                "total": int(feedback["total"] or 0),
                "min_created_date": feedback["min_created_date"],
                "max_created_date": feedback["max_created_date"],
                "unanswered": int(feedback["unanswered"] or 0),
                "processed_without_answer": int(
                    feedback["processed_without_answer"] or 0
                ),
                "with_photo": int(feedback["with_photo"] or 0),
                "with_video": int(feedback["with_video"] or 0),
            },
            "ai_jobs": {str(row["state"]): int(row["count"]) for row in ai_rows},
            "publication_jobs": {str(row["state"]): int(row["count"]) for row in publication_rows},
            "claimable_ai_jobs": claimable_ai_jobs,
            "claimable_publication_writes": claimable_publication_writes,
            "full_unanswered_backlog": {
                "total": int(backlog["total"] or 0),
                "oldest_created_at": backlog["oldest_created_at"],
                "newest_created_at": backlog["newest_created_at"],
                "active": int(backlog["active"] or 0),
                "readback_pending": int(backlog["readback_pending"] or 0),
                "safe_recovery_active": int(backlog["safe_recovery_active"] or 0),
                "exact_non_auto_reasons": {
                    "not_materialized": int(backlog["not_materialized"] or 0),
                    "needs_review": int(backlog["needs_review"] or 0),
                    "terminal_error": int(backlog["terminal_error"] or 0),
                    "seller_chat": int(backlog["seller_chat"] or 0),
                    "policy_epoch_stale": int(backlog["policy_epoch_stale"] or 0),
                },
            },
            "regeneration_required": regeneration_required,
            "reconciliation_sweeps": {str(row["state"]): int(row["count"]) for row in sweep_rows},
            "sync_cursors": [
                {
                    "stream_key": str(row["stream_key"]),
                    "cursor": json.loads(str(row["cursor_json"])),
                    "watermark_at": row["watermark_at"],
                    "last_success_at": row["last_success_at"],
                    "updated_at": row["updated_at"],
                }
                for row in cursor_rows
            ],
            "schema_migrations": [dict(row) for row in schema_rows],
            "schema_backup": {
                **(retained or {}),
                "count": len(backups) + int(compressed.get("count") or 0),
                "latest_filename": (
                    backups[-1].name if backups else compressed.get("latest_filename")
                ),
            },
            "progress": self.progress_status(),
        }

    def progress_status(self) -> dict[str, Any]:
        """Build queue and progress evidence entirely from the local database."""

        settings = self.settings()
        live_backlog = self.unanswered_inventory_status()
        provider_pause = self.provider_pause_status()
        now = self._now()
        hour_start = iso_utc(now - timedelta(hours=1))
        with closing(self._connect()) as conn:
            sweep = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            scope_from = str(sweep["scope_from"]) if sweep is not None else BACKFILL_FROM_DATE
            scope_to = str(sweep["scope_to"]) if sweep is not None and sweep["scope_to"] else None
            membership_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_scope WHERE sweep_id=?",
                    (str(sweep["sweep_id"]) if sweep is not None else "",),
                ).fetchone()[0]
            )
            scope_exact = bool(sweep is not None and membership_count > 0)
            progress_policy_epoch = int(sweep["policy_epoch"]) if sweep is not None else settings.policy_epoch
            if scope_exact:
                scope_clause = (
                    "(EXISTS(SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_scope rs "
                    "WHERE rs.sweep_id=? AND rs.feedback_id=f.feedback_id "
                    "AND rs.content_version_at_preview=f.content_version "
                    "AND rs.content_version_hash_at_preview=f.content_version_hash) "
                    "OR EXISTS(SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_rolling_admissions ra "
                    "WHERE ra.transition_run_id=? AND ra.feedback_id=f.feedback_id "
                    "AND ra.content_version=f.content_version "
                    "AND ra.content_version_hash=f.content_version_hash))"
                )
                scope_params: list[Any] = [
                    str(sweep["sweep_id"]),
                    str(sweep["transition_run_id"] or sweep["sweep_id"]),
                ]
            else:
                scope_clause = "substr(COALESCE(f.created_at_wb,f.first_seen_at),1,10)>=?"
                scope_params = [scope_from]
                if scope_to:
                    scope_clause += " AND substr(COALESCE(f.created_at_wb,f.first_seen_at),1,10)<=?"
                    scope_params.append(scope_to)
            if scope_exact:
                grouped_scope_join = (
                    "JOIN ("
                    "SELECT rs.feedback_id,"
                    "rs.content_version_at_preview AS content_version,"
                    "rs.content_version_hash_at_preview AS content_version_hash,"
                    "rs.content_classification_at_preview AS content_classification "
                    "FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_scope rs "
                    "WHERE rs.sweep_id=? "
                    "UNION "
                    "SELECT ra.feedback_id,ra.content_version,"
                    "ra.content_version_hash,ra.content_classification "
                    "FROM sheet_vitrina_v1_wb_autoanswers_rolling_admissions ra "
                    "WHERE ra.transition_run_id=?"
                    ") prs ON prs.feedback_id=f.feedback_id "
                    "AND prs.content_version=f.content_version "
                    "AND prs.content_version_hash=f.content_version_hash"
                )
                grouped_scope_clause = "1=1"
                grouped_join_params: list[Any] = [
                    str(sweep["sweep_id"]),
                    str(sweep["transition_run_id"] or sweep["sweep_id"]),
                ]
                grouped_where_params: list[Any] = []
                grouped_classification = "prs.content_classification"
                grouped_job_version = "prs.content_version"
            else:
                grouped_scope_join = ""
                grouped_scope_clause = scope_clause
                grouped_join_params = []
                grouped_where_params = list(scope_params)
                grouped_classification = "f.content_classification"
                grouped_job_version = "f.content_version"
            row = conn.execute(
                f"""
                SELECT COUNT(*) AS scope_total,
                       SUM(CASE WHEN COALESCE(f.answer_text,'')=''
                                      AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                                THEN 1 ELSE 0 END) AS unanswered,
                       SUM(CASE WHEN COALESCE(f.answer_text,'')=''
                                      AND COALESCE(json_extract(f.raw_json,'$.state'),'')='wbRu'
                                THEN 1 ELSE 0 END) AS official_processed_without_answer,
                       SUM(CASE WHEN COALESCE(f.answer_text,'')<>'' THEN 1 ELSE 0 END) AS wb_answered,
                       SUM(CASE WHEN j.final_reply IS NOT NULL THEN 1 ELSE 0 END) AS system_reply_created,
                       SUM(CASE WHEN COALESCE(f.answer_text,'')=''
                                      AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                                      AND j.final_reply IS NOT NULL THEN 1 ELSE 0 END) AS system_reply_created_unanswered,
                       SUM(CASE WHEN j.final_reply IS NULL THEN 1 ELSE 0 END) AS system_reply_missing,
                       SUM(CASE WHEN COALESCE(f.answer_text,'')=''
                                      AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                                      AND (j.processing_key IS NULL OR COALESCE(j.policy_epoch,-1)<>?)
                                THEN 1 ELSE 0 END) AS awaiting_materialization,
                       SUM(CASE WHEN j.state='queued' THEN 1 ELSE 0 END) AS processing_queue,
                       SUM(CASE WHEN j.state='processing' THEN 1 ELSE 0 END) AS processing_now,
                       SUM(CASE WHEN j.state='processing' AND j.lease_until<=? THEN 1 ELSE 0 END) AS stale_leases,
                       SUM(CASE WHEN j.state='retryable_error' AND j.retry_stage='processing' THEN 1 ELSE 0 END) AS retry_backoff,
                       SUM(CASE WHEN j.state='needs_review' THEN 1 ELSE 0 END) AS needs_review,
                       SUM(CASE WHEN j.state='approved' THEN 1 ELSE 0 END) AS ready_for_publication,
                       SUM(CASE WHEN p.state='approved' THEN 1 ELSE 0 END) AS publication_queue,
                       SUM(CASE WHEN p.state='publish_pending_readback' OR (p.state='retryable_error' AND p.retry_stage='readback') THEN 1 ELSE 0 END) AS readback_pending,
                       SUM(CASE WHEN p.state='published' THEN 1 ELSE 0 END) AS published_confirmed,
                       SUM(CASE WHEN j.state='terminal_error' OR p.state='terminal_error' THEN 1 ELSE 0 END) AS errors,
                       SUM(CASE WHEN j.processing_kind=? THEN 1 ELSE 0 END) AS zero_cost_template_jobs,
                       SUM(CASE WHEN j.completed_at>=? THEN 1 ELSE 0 END) AS completed_last_hour,
                       COUNT(j.processing_key) AS materialized_jobs
                FROM sheet_vitrina_v1_wb_feedbacks f
                LEFT JOIN sheet_vitrina_v1_wb_autoanswer_jobs j
                  ON j.feedback_id=f.feedback_id AND j.content_version=f.content_version
                 AND j.bundle_version=? AND j.policy_epoch=?
                LEFT JOIN sheet_vitrina_v1_wb_publication_jobs p ON p.processing_key=j.processing_key
                WHERE {scope_clause}
                """,
                [
                    progress_policy_epoch,
                    iso_utc(now),
                    PROCESSING_KIND_RATING_ONLY_TEMPLATE,
                    hour_start,
                    PROMPT_BUNDLE_VERSION,
                    progress_policy_epoch,
                    *scope_params,
                ],
            ).fetchone()
            runtime = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_runtime_state WHERE singleton=1"
            ).fetchone()
            runtime_details = (
                json.loads(str(runtime["stop_details_json"] or "{}"))
                if runtime is not None
                else {}
            )
            sweep_cursor = (
                json.loads(str(sweep["cursor_json"] or "{}"))
                if sweep is not None
                else {}
            )
            last_sync = conn.execute(
                "SELECT MAX(last_success_at) FROM sheet_vitrina_v1_wb_sync_state"
            ).fetchone()[0]
            run_spend = conn.execute(
                """
                SELECT
                    (SELECT COALESCE(SUM(CAST(actual_cost_usd AS REAL)),0)
                     FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations
                     WHERE transition_run_id=?)
                    +
                    (SELECT COALESCE(SUM(CAST(actual_cost_usd AS REAL)),0)
                     FROM sheet_vitrina_v1_wb_autoanswers_failed_cost_events
                     WHERE transition_run_id=?) AS actual,
                    (SELECT COALESCE(SUM(CASE WHEN status='reserved' THEN CAST(reserved_usd AS REAL) ELSE 0 END),0)
                     FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations
                     WHERE transition_run_id=?) AS reserved,
                    (SELECT COALESCE(SUM(CAST(upper_bound_usd AS REAL)),0)
                     FROM sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds
                     WHERE transition_run_id=?)
                    +
                    (SELECT COALESCE(SUM(CAST(upper_bound_usd AS REAL)),0)
                     FROM sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts
                     WHERE transition_run_id=?) AS uncertainty
                """,
                (
                    str(sweep["transition_run_id"] or sweep["sweep_id"]) if sweep is not None else "",
                    str(sweep["transition_run_id"] or sweep["sweep_id"]) if sweep is not None else "",
                    str(sweep["transition_run_id"] or sweep["sweep_id"]) if sweep is not None else "",
                    str(sweep["transition_run_id"] or sweep["sweep_id"]) if sweep is not None else "",
                    str(sweep["transition_run_id"] or sweep["sweep_id"]) if sweep is not None else "",
                ),
            ).fetchone()
            prepared_sql = f"""
                COALESCE(f.answer_text,'')<>''
                OR COALESCE(json_extract(f.raw_json,'$.state'),'')='wbRu'
                OR p.state='{STATE_PUBLISHED}' OR (
                    j.final_reply IS NOT NULL
                    AND j.content_version=f.content_version
                    AND j.content_version_hash=f.content_version_hash
                    AND COALESCE(j.regeneration_required,0)=0
                    AND COALESCE(j.media_uncertain,0)=0
                    AND COALESCE(j.fallback_used,0)=0
                    AND COALESCE(j.hard_gates_passed,0)=1
                    AND COALESCE(j.node_contract_valid,0)=1
                    AND j.state<>'{STATE_NEEDS_REVIEW}'
                    AND j.state<>'{STATE_TERMINAL_ERROR}'
                )
            """
            grouped = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS all_total,
                    SUM(CASE WHEN {grouped_classification}=? THEN 1 ELSE 0 END) AS content_total,
                    SUM(CASE WHEN {grouped_classification}=? THEN 1 ELSE 0 END) AS rating_total,
                    SUM(CASE WHEN {grouped_classification}=? THEN 1 ELSE 0 END) AS indeterminate_total,
                    SUM(CASE WHEN {prepared_sql} THEN 1 ELSE 0 END) AS all_prepared,
                    SUM(CASE WHEN {grouped_classification}=? AND ({prepared_sql}) THEN 1 ELSE 0 END) AS content_prepared,
                    SUM(CASE WHEN {grouped_classification}=? AND ({prepared_sql}) THEN 1 ELSE 0 END) AS rating_prepared,
                    SUM(CASE WHEN p.state=? THEN 1 ELSE 0 END) AS all_published,
                    SUM(CASE WHEN {grouped_classification}=? AND p.state=? THEN 1 ELSE 0 END) AS content_published,
                    SUM(CASE WHEN {grouped_classification}=? AND p.state=? THEN 1 ELSE 0 END) AS rating_published,
                    SUM(CASE WHEN {grouped_classification}=? AND j.state=? THEN 1 ELSE 0 END) AS content_needs_review,
                    SUM(CASE WHEN {grouped_classification}=? AND (
                        j.state=? OR j.state=? OR j.state=? OR j.state=? OR
                        p.state=? OR p.state=?
                    ) THEN 1 ELSE 0 END) AS content_active,
                    SUM(CASE WHEN {grouped_classification}=? AND j.completed_at>=? THEN 1 ELSE 0 END) AS content_completed_last_hour,
                    SUM(CASE WHEN COALESCE(f.answer_text,'')<>'' AND COALESCE(p.state,'')<>? THEN 1 ELSE 0 END) AS external_answer,
                    SUM(CASE WHEN {grouped_classification}=? AND COALESCE(f.answer_text,'')<>'' AND COALESCE(p.state,'')<>? THEN 1 ELSE 0 END) AS content_external_answer,
                    SUM(CASE WHEN {grouped_classification}=? AND (
                        COALESCE(j.regeneration_required,0)=1 OR
                        (j.processing_key IS NOT NULL AND j.content_version_hash<>f.content_version_hash)
                    ) THEN 1 ELSE 0 END) AS content_stale_or_regeneration,
                    SUM(CASE WHEN {grouped_classification}=? AND (
                        p.state=? OR (p.state=? AND p.retry_stage='readback')
                    ) THEN 1 ELSE 0 END) AS content_readback_pending
                FROM sheet_vitrina_v1_wb_feedbacks f
                {grouped_scope_join}
                LEFT JOIN sheet_vitrina_v1_wb_autoanswer_jobs j
                  ON j.feedback_id=f.feedback_id AND j.content_version={grouped_job_version}
                 AND j.bundle_version=?
                LEFT JOIN sheet_vitrina_v1_wb_publication_jobs p
                  ON p.processing_key=j.processing_key
                WHERE {grouped_scope_clause}
                """,
                [
                    CONTENT_CLASS_CONTENT_BEARING,
                    CONTENT_CLASS_RATING_ONLY,
                    CONTENT_CLASS_INDETERMINATE,
                    CONTENT_CLASS_CONTENT_BEARING,
                    CONTENT_CLASS_RATING_ONLY,
                    STATE_PUBLISHED,
                    CONTENT_CLASS_CONTENT_BEARING,
                    STATE_PUBLISHED,
                    CONTENT_CLASS_RATING_ONLY,
                    STATE_PUBLISHED,
                    CONTENT_CLASS_CONTENT_BEARING,
                    STATE_NEEDS_REVIEW,
                    CONTENT_CLASS_CONTENT_BEARING,
                    STATE_QUEUED,
                    STATE_PROCESSING,
                    STATE_RETRYABLE_ERROR,
                    STATE_APPROVED,
                    STATE_PUBLISHING,
                    STATE_PUBLISH_PENDING_READBACK,
                    CONTENT_CLASS_CONTENT_BEARING,
                    hour_start,
                    STATE_PUBLISHED,
                    CONTENT_CLASS_CONTENT_BEARING,
                    STATE_PUBLISHED,
                    CONTENT_CLASS_CONTENT_BEARING,
                    CONTENT_CLASS_CONTENT_BEARING,
                    STATE_PUBLISH_PENDING_READBACK,
                    STATE_RETRYABLE_ERROR,
                    *grouped_join_params,
                    PROMPT_BUNDLE_VERSION,
                    *grouped_where_params,
                ],
            ).fetchone()
            rolling_rows = conn.execute(
                """
                SELECT content_classification,rating,COUNT(*) AS count
                FROM sheet_vitrina_v1_wb_autoanswers_rolling_admissions
                WHERE transition_run_id=?
                GROUP BY content_classification,rating
                ORDER BY content_classification,rating
                """,
                (
                    str(sweep["transition_run_id"] or sweep["sweep_id"])
                    if sweep is not None
                    else "",
                ),
            ).fetchall()
            rolling_state = conn.execute(
                """
                SELECT last_refresh_at,last_batch_count,refresh_count
                FROM sheet_vitrina_v1_wb_autoanswers_rolling_state
                WHERE sweep_id=?
                """,
                (str(sweep["sweep_id"]) if sweep is not None else "",),
            ).fetchone()
            current_run_total = int(
                conn.execute(
                    """
                    WITH active_members AS (
                        SELECT
                            rs.feedback_id,
                            rs.content_version_at_preview AS content_version,
                            rs.content_version_hash_at_preview AS content_version_hash
                        FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_scope rs
                        WHERE rs.sweep_id=?
                        UNION
                        SELECT
                            ra.feedback_id,
                            ra.content_version,
                            ra.content_version_hash
                        FROM sheet_vitrina_v1_wb_autoanswers_rolling_admissions ra
                        WHERE ra.transition_run_id=?
                    )
                    SELECT COUNT(*)
                    FROM active_members m
                    JOIN sheet_vitrina_v1_wb_feedbacks f
                      ON f.feedback_id=m.feedback_id
                     AND f.content_version=m.content_version
                     AND f.content_version_hash=m.content_version_hash
                    """,
                    (
                        str(sweep["sweep_id"]) if sweep is not None else "",
                        (
                            str(sweep["transition_run_id"] or sweep["sweep_id"])
                            if sweep is not None
                            else ""
                        ),
                    ),
                ).fetchone()[0]
            )
            outside_current_run = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM sheet_vitrina_v1_wb_feedbacks f
                    WHERE COALESCE(f.answer_text,'')=''
                      AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                      AND NOT (
                        EXISTS(
                            SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_scope rs
                            WHERE rs.sweep_id=? AND rs.feedback_id=f.feedback_id
                              AND rs.content_version_at_preview=f.content_version
                              AND rs.content_version_hash_at_preview=f.content_version_hash
                        )
                        OR EXISTS(
                            SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_rolling_admissions ra
                            WHERE ra.transition_run_id=? AND ra.feedback_id=f.feedback_id
                              AND ra.content_version=f.content_version
                              AND ra.content_version_hash=f.content_version_hash
                        )
                      )
                    """,
                    (
                        str(sweep["sweep_id"]) if sweep is not None else "",
                        (
                            str(sweep["transition_run_id"] or sweep["sweep_id"])
                            if sweep is not None
                            else ""
                        ),
                    ),
                ).fetchone()[0]
            )
            automatic_content_pending = self._automatic_content_pending_count(
                conn,
                transition_run_id=(
                    str(sweep["transition_run_id"] or sweep["sweep_id"])
                    if sweep is not None
                    else None
                ),
                policy_epoch=progress_policy_epoch,
                target_mode=(str(sweep["target_mode"]) if sweep is not None else settings.mode),
            )
            current_priority_bucket = self._automatic_priority_bucket(
                conn,
                transition_run_id=(
                    str(sweep["transition_run_id"] or sweep["sweep_id"])
                    if sweep is not None
                    else None
                ),
                policy_epoch=progress_policy_epoch,
                target_mode=(str(sweep["target_mode"]) if sweep is not None else settings.mode),
            )
            claimable = conn.execute(
                """
                SELECT
                    (
                        SELECT COUNT(*)
                        FROM sheet_vitrina_v1_wb_autoanswer_jobs j
                        JOIN sheet_vitrina_v1_wb_feedbacks f
                          ON f.feedback_id=j.feedback_id
                         AND f.content_version=j.content_version
                         AND f.content_version_hash=j.content_version_hash
                        WHERE j.policy_epoch=?
                          AND j.state IN ('queued','processing','retryable_error')
                          AND COALESCE(f.answer_text,'')=''
                          AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                          AND (
                            j.state<>'retryable_error'
                            OR j.available_at<=?
                          )
                    ) AS ai,
                    (
                        SELECT COUNT(*)
                        FROM sheet_vitrina_v1_wb_publication_jobs p
                        JOIN sheet_vitrina_v1_wb_feedbacks f
                          ON f.feedback_id=p.feedback_id
                         AND f.content_version=p.content_version
                         AND f.content_version_hash=p.content_version_hash
                        WHERE p.policy_epoch=?
                          AND COALESCE(f.answer_text,'')=''
                          AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                          AND (
                            (p.write_started_at IS NULL
                             AND p.state IN ('approved','publishing')
                             AND p.available_at<=?)
                            OR p.state='publish_pending_readback'
                            OR (
                                p.state='retryable_error'
                                AND p.retry_stage='readback'
                                AND p.available_at<=?
                            )
                          )
                    ) AS publication,
                    (
                        SELECT COUNT(*)
                        FROM sheet_vitrina_v1_wb_autoanswer_jobs j
                        WHERE j.transition_run_id=?
                          AND j.completed_at>=?
                          AND j.processing_kind=?
                    ) AS ai_completed_last_hour,
                    (
                        SELECT COUNT(*)
                        FROM sheet_vitrina_v1_wb_publication_jobs p
                        WHERE p.transition_run_id=?
                          AND p.state='published'
                          AND p.updated_at>=?
                    ) AS publications_confirmed_last_hour,
                    (
                        SELECT COUNT(*)
                        FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_acknowledgements a
                        WHERE a.sweep_id=? AND a.acknowledged_at>=?
                    ) AS reconciliation_acknowledged_last_hour
                """,
                (
                    progress_policy_epoch,
                    iso_utc(now),
                    progress_policy_epoch,
                    iso_utc(now),
                    iso_utc(now),
                    (
                        str(sweep["transition_run_id"] or sweep["sweep_id"])
                        if sweep is not None
                        else ""
                    ),
                    hour_start,
                    PROCESSING_KIND_FROZEN_AI,
                    (
                        str(sweep["transition_run_id"] or sweep["sweep_id"])
                        if sweep is not None
                        else ""
                    ),
                    hour_start,
                    str(sweep["sweep_id"]) if sweep is not None else "",
                    hour_start,
                ),
            ).fetchone()
        counters = {key: int(row[key] or 0) for key in row.keys()}
        if sweep is not None and not scope_exact:
            # Schema-v3 sweeps stored an immutable hash/count but not members.
            # Use that exact total and current policy-epoch aggregates without
            # pretending that post-preview history membership is recoverable.
            totals = json.loads(str(sweep["totals_json"] or "{}"))
            legacy_total = int(totals.get("unanswered_total") or counters["scope_total"])
            counters["scope_total"] = legacy_total
            counters["wb_answered"] = counters["published_confirmed"]
            counters["unanswered"] = max(0, legacy_total - counters["wb_answered"])
            counters["system_reply_missing"] = max(
                0, legacy_total - counters["system_reply_created"]
            )
            counters["awaiting_materialization"] = max(
                0, legacy_total - counters["materialized_jobs"]
            )
        grouped_counters = {key: int(grouped[key] or 0) for key in grouped.keys()}
        counters["scope_total"] = grouped_counters["all_total"]
        preparation_done = grouped_counters["all_prepared"]
        remaining = max(0, grouped_counters["all_total"] - preparation_done)
        throughput = counters["completed_last_hour"]
        eta = round(remaining / throughput, 1) if throughput > 0 else None
        stop_reason = str(runtime["stop_reason"] or "") if runtime is not None else ""
        if not settings.effective_enabled:
            stop_reason = "emergency_stop" if settings.force_off else "master_switch_off"
        elif settings.mode == MODE_MANUAL:
            stop_reason = "manual_pause"
        elif stop_reason in {
            "hourly_budget_reached",
            "daily_budget_reached",
            "monthly_budget_reached",
            "run_budget_reached",
            "run_review_limit_reached",
            "run_cap_missing",
            "paid_reviews_hourly_limit",
            "concurrency_limit",
            "openai_quota_exhausted",
            "budget_state_unknown",
            "rate_limited",
            "retry_backoff",
            "worker_error",
        }:
            pass
        elif sweep is not None and sweep["pause_reason"]:
            stop_reason = str(sweep["pause_reason"])
        elif counters["stale_leases"] > 0:
            stop_reason = "stale_lease"
        elif settings.mode != MODE_MANUAL:
            last_tick = parse_timestamp(runtime["last_scheduler_tick_at"] if runtime is not None else None)
            if last_tick is None or last_tick < now - timedelta(minutes=3):
                stop_reason = "worker_unavailable"
            elif int(sweep_cursor.get("reconciliation_remaining") or 0) > 0:
                stop_reason = "reconciliation_in_progress"
            elif current_priority_bucket is not None and int(claimable["ai"] or 0) + int(
                claimable["publication"] or 0
            ) == 0:
                stop_reason = "priority_wait"
        all_total = grouped_counters["all_total"]
        content_total = grouped_counters["content_total"]
        rating_total = grouped_counters["rating_total"]
        all_prepared = grouped_counters["all_prepared"]
        content_prepared = grouped_counters["content_prepared"]
        rating_prepared = grouped_counters["rating_prepared"]
        all_published = grouped_counters["all_published"]
        content_published = grouped_counters["content_published"]
        content_preparation_remaining = max(0, content_total - content_prepared)
        content_publication_remaining = max(0, content_total - content_published)
        content_speed = grouped_counters["content_completed_last_hour"]
        content_eta = (
            round(content_preparation_remaining / content_speed, 1)
            if content_speed > 0
            else None
        )
        admitted_by_class: dict[str, int] = {}
        admitted_by_rating: dict[str, dict[str, int]] = {}
        admitted_total = 0
        for rolling_row in rolling_rows:
            classification = str(
                rolling_row["content_classification"]
                or CONTENT_CLASS_INDETERMINATE
            )
            count = int(rolling_row["count"] or 0)
            rating_key = str(rolling_row["rating"] or "unknown")
            admitted_total += count
            admitted_by_class[classification] = (
                admitted_by_class.get(classification, 0) + count
            )
            admitted_by_rating.setdefault(classification, {})[rating_key] = count
        priority_label = (
            f"content_bearing_{current_priority_bucket}_star"
            if current_priority_bucket is not None
            and 1 <= current_priority_bucket <= 5
            else "indeterminate"
            if current_priority_bucket == AUTOMATIC_PRIORITY_INDETERMINATE
            else "rating_only"
            if current_priority_bucket == AUTOMATIC_PRIORITY_RATING_ONLY
            else None
        )
        if settings.mode == MODE_MANUAL:
            current_operation = "paused_manual"
        elif grouped_counters["content_readback_pending"] > 0:
            current_operation = "content_readback"
        elif grouped_counters["content_active"] > 0:
            current_operation = "content_processing"
        elif automatic_content_pending > 0:
            current_operation = "content_waiting"
        elif rating_total > rating_prepared:
            current_operation = "rating_only_waiting"
        else:
            current_operation = "complete"
        pause_reason = stop_reason or "no_eligible_jobs"
        budget_snapshot = self.budget_status()
        budget_free = (
            budget_snapshot["budget_state"] != "unknown"
            and _money(budget_snapshot["available_hourly_usd"])
            >= _money(settings.max_reservation_per_review_usd)
            and _money(budget_snapshot["available_daily_usd"])
            >= _money(settings.max_reservation_per_review_usd)
            and _money(budget_snapshot["available_monthly_usd"])
            >= _money(settings.max_reservation_per_review_usd)
        )
        last_output_at = max(
            (
                value
                for value in (
                    parse_timestamp(
                        runtime["last_successful_ai_call_at"]
                        if runtime is not None
                        else None
                    ),
                    parse_timestamp(
                        runtime["last_confirmed_publication_at"]
                        if runtime is not None
                        else None
                    ),
                    parse_timestamp(sweep["created_at"] if sweep is not None else None),
                )
                if value is not None
            ),
            default=None,
        )
        output_idle_seconds = (
            max(0, int((now - last_output_at).total_seconds()))
            if last_output_at is not None
            else None
        )
        bucket_since = parse_timestamp(sweep_cursor.get("priority_bucket_since"))
        bucket_age_seconds = (
            max(0, int((now - bucket_since).total_seconds()))
            if bucket_since is not None and current_priority_bucket is not None
            else None
        )
        claimable_total = int(claimable["ai"] or 0) + int(
            claimable["publication"] or 0
        )
        expected_pause = stop_reason in {
            "hourly_budget_reached",
            "daily_budget_reached",
            "monthly_budget_reached",
            "run_budget_reached",
            "run_review_limit_reached",
            "run_cap_missing",
            "paid_reviews_hourly_limit",
            "concurrency_limit",
            "openai_quota_exhausted",
            "budget_state_unknown",
            "rate_limited",
            "retry_backoff",
            "worker_unavailable",
        }
        stall_alerts: list[dict[str, Any]] = []
        if (
            settings.effective_enabled
            and settings.mode != MODE_MANUAL
            and budget_free
            and not expected_pause
            and current_priority_bucket is not None
            and claimable_total == 0
            and output_idle_seconds is not None
            and output_idle_seconds >= RECONCILIATION_STALL_THRESHOLD_SECONDS
        ):
            stall_alerts.append(
                {
                    "code": "automatic_pipeline_stalled",
                    "severity": "error",
                    "idle_seconds": output_idle_seconds,
                    "priority_bucket": priority_label,
                }
            )
            stop_reason = "automatic_pipeline_stalled"
            pause_reason = stop_reason
        if int(sweep_cursor.get("repeated_candidate_batches") or 0) >= 2:
            stall_alerts.append(
                {
                    "code": "reconciliation_candidate_repeat",
                    "severity": "error",
                    "repeat_count": int(
                        sweep_cursor.get("repeated_candidate_batches") or 0
                    ),
                    "candidate_batch_fingerprint": sweep_cursor.get(
                        "candidate_batch_fingerprint"
                    ),
                }
            )
        if (
            bucket_age_seconds is not None
            and bucket_age_seconds >= RECONCILIATION_STALL_THRESHOLD_SECONDS
            and not expected_pause
            and claimable_total == 0
        ):
            stall_alerts.append(
                {
                    "code": "priority_bucket_stalled",
                    "severity": "warning",
                    "bucket_age_seconds": bucket_age_seconds,
                    "priority_bucket": priority_label,
                }
            )
        if str(runtime_details.get("code") or "") == "sqlite_contention_exhausted":
            stall_alerts.append(
                {
                    "code": "sqlite_contention_exhausted",
                    "severity": "error",
                    "stage": runtime_details.get("stage"),
                    "wait_ms": runtime_details.get("wait_ms"),
                    "retry_count": runtime_details.get("retry_count"),
                    "contention_phase": runtime_details.get("contention_phase"),
                }
            )
        all_status = "paused_manual" if settings.mode == MODE_MANUAL else current_operation
        content_status = "paused_manual" if settings.mode == MODE_MANUAL else current_operation
        return {
            **counters,
            "preparation_done": preparation_done,
            "remaining": remaining,
            "preparation_percent": _progress_percent(all_prepared, all_total),
            "publication_percent": _progress_percent(all_published, all_total),
            "all_preparation": {
                "done": all_prepared,
                "total": all_total,
                "remaining": max(0, all_total - all_prepared),
                "percent": _progress_percent(all_prepared, all_total),
                "status": all_status,
                "pause_reason": pause_reason,
            },
            "all_publication": {
                "done": all_published,
                "total": all_total,
                "remaining": max(0, all_total - all_published),
                "percent": _progress_percent(all_published, all_total),
                "status": all_status,
                "pause_reason": pause_reason,
            },
            "content_bearing_preparation": {
                "done": content_prepared,
                "total": content_total,
                "remaining": content_preparation_remaining,
                "percent": _progress_percent(content_prepared, content_total),
                "needs_review": grouped_counters["content_needs_review"],
                "current_operation": current_operation,
                "pause_reason": pause_reason,
                "eta_hours": content_eta,
                "throughput_last_hour": content_speed,
            },
            "content_bearing_publication": {
                "done": content_published,
                "total": content_total,
                "remaining": content_publication_remaining,
                "percent": _progress_percent(content_published, content_total),
                "needs_review": grouped_counters["content_needs_review"],
                "current_operation": current_operation,
                "pause_reason": pause_reason,
                "eta_hours": content_eta,
                "throughput_last_hour": content_speed,
            },
            "content_bearing_total": content_total,
            "rating_only_total": rating_total,
            "indeterminate_total": grouped_counters["indeterminate_total"],
            "content_bearing_remaining": content_preparation_remaining,
            "content_bearing_needs_review": grouped_counters["content_needs_review"],
            "rating_only_remaining": max(0, rating_total - rating_prepared),
            "outside_current_run": outside_current_run,
            "rolling_admission": {
                "initial_membership": membership_count,
                "admitted_since_start": admitted_total,
                "admitted_by_class": admitted_by_class,
                "admitted_by_rating": admitted_by_rating,
                "current_total": current_run_total,
                "last_refresh_at": (
                    rolling_state["last_refresh_at"]
                    if rolling_state is not None
                    else None
                ),
                "last_batch_count": (
                    int(rolling_state["last_batch_count"] or 0)
                    if rolling_state is not None
                    else 0
                ),
                "refresh_count": (
                    int(rolling_state["refresh_count"] or 0)
                    if rolling_state is not None
                    else 0
                ),
                "current_priority_bucket": priority_label,
                "current_priority_rank": current_priority_bucket,
            },
            "reconciliation": {
                "state": str(sweep["state"]) if sweep is not None else None,
                "unique_acknowledged": int(
                    sweep_cursor.get("acknowledged_total") or 0
                ),
                "already_current": int(
                    (json.loads(str(sweep["progress_json"] or "{}")) if sweep is not None else {}).get(
                        "already_current"
                    )
                    or 0
                ),
                "total": int(sweep_cursor.get("membership_total") or current_run_total),
                "remaining": int(
                    sweep_cursor.get("reconciliation_remaining") or 0
                ),
                "action_total": int(sweep_cursor.get("action_total") or 0),
                "preserved_total": int(
                    sweep_cursor.get("preserved_total") or 0
                ),
                "unchanged_total": int(
                    sweep_cursor.get("unchanged_total") or 0
                ),
                "rate_per_minute": float(
                    sweep_cursor.get("rate_per_minute") or 0
                ),
                "eta_minutes": sweep_cursor.get("eta_minutes"),
                "last_progress_at": sweep_cursor.get("last_progress_at"),
                "candidate_batch_fingerprint": sweep_cursor.get(
                    "candidate_batch_fingerprint"
                ),
                "repeated_candidate_batches": int(
                    sweep_cursor.get("repeated_candidate_batches") or 0
                ),
                "priority_bucket_since": sweep_cursor.get(
                    "priority_bucket_since"
                ),
                "bucket_age_seconds": bucket_age_seconds,
            },
            "business_throughput": {
                "new_ai_completions_last_hour": int(
                    claimable["ai_completed_last_hour"] or 0
                ),
                "confirmed_wb_publications_last_hour": int(
                    claimable["publications_confirmed_last_hour"] or 0
                ),
                "reconciliation_acknowledged_last_hour": int(
                    claimable["reconciliation_acknowledged_last_hour"] or 0
                ),
            },
            "claimable_ai_jobs": int(claimable["ai"] or 0),
            "claimable_publication_jobs": int(claimable["publication"] or 0),
            "output_idle_seconds": output_idle_seconds,
            "stall_alerts": stall_alerts,
            "stop_details": runtime_details,
            "external_answer": grouped_counters["external_answer"],
            "content_bearing_external_answer": grouped_counters["content_external_answer"],
            "content_bearing_stale_or_regeneration": grouped_counters["content_stale_or_regeneration"],
            "automatic_content_pending": automatic_content_pending,
            "current_operation": current_operation,
            "effective_mode": settings.mode if settings.effective_enabled else "off",
            "policy_epoch": settings.policy_epoch,
            "scope": {"from": scope_from, "to": scope_to},
            "scope_membership_exact": scope_exact,
            "transition_run_id": (
                str(sweep["transition_run_id"] or sweep["sweep_id"])
                if sweep is not None
                else None
            ),
            "run_actual_usd": float(run_spend["actual"] or 0),
            "run_active_reserved_usd": float(run_spend["reserved"] or 0),
            "run_uncertainty_hold_usd": float(run_spend["uncertainty"] or 0),
            "throughput_last_hour": throughput,
            "eta_hours": eta,
            "live_backlog": live_backlog,
            "provider_pause": provider_pause,
            "stop_reason": (
                "provider_cooldown" if provider_pause["active"]
                else "review_required" if live_backlog["blocked_cases"] and live_backlog["blocked"] == live_backlog["unresolved"]
                    and stop_reason in {None, "", "no_eligible_jobs"}
                else "unresolved_work" if live_backlog["fresh"] and live_backlog["unresolved"] and stop_reason in {None, "", "no_eligible_jobs"}
                else stop_reason or "no_eligible_jobs"
            ),
            "last_sync_at": last_sync,
            "last_scheduler_tick_at": runtime["last_scheduler_tick_at"] if runtime is not None else None,
            "last_successful_ai_call_at": runtime["last_successful_ai_call_at"] if runtime is not None else None,
            "last_confirmed_publication_at": runtime["last_confirmed_publication_at"] if runtime is not None else None,
        }

    def _retained_pr1711_schema_backup_status(self, *, verify_bytes: bool) -> dict[str, Any] | None:
        """Read one historical restore point; never grant migration backup admission."""

        primary = self.runtime_dir / "backups" / "wb_autoanswers_schema_v12"
        receipt_path = self.runtime_dir / ".pr1711-snapshot-location.json"
        if (SCHEMA_VERSION != 12 or primary.exists() or primary.is_symlink()
                or (not receipt_path.exists() and not receipt_path.is_symlink())
                or not self._schema_version_is_applied()):
            return None
        try:
            def require(ok: bool) -> None:
                if not ok:
                    raise ValueError("retained PR1711 schema backup proof drift")

            registered = storage_destination_root(
                "autoanswers_first_schema", relative_root="wb_autoanswers_schema_v11",
            )
            require(registered == self.runtime_dir / "backups" / "wb_autoanswers_schema_v11")
            base = registered / "pr1711"
            directory = base / "backups" / "wb_autoanswers_schema_v12"
            filename = "registry_upload_runtime__pre_autoanswers_v12__streamed.sqlite3.zst"
            archive = directory / filename
            manifest = directory / (filename + ".manifest.json")
            claim_path = self.runtime_dir / ".pr1711-snapshot-location-claim.json"
            directories = [self.runtime_dir, self.runtime_dir / "backups", registered,
                           base, base / "backups", directory]
            files = [receipt_path, claim_path, archive, manifest]
            def path_identity(path: Path, info: os.stat_result) -> tuple:
                identity = (info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode))
                if path in files:
                    identity += (info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                                 info.st_mode, info.st_uid, info.st_gid, info.st_nlink)
                return identity

            observed = {}
            for path in directories + files:
                info = path.lstat()
                require(not path.is_symlink() and path.resolve() == path)
                require(stat.S_ISDIR(info.st_mode) if path in directories else stat.S_ISREG(info.st_mode))
                if path in files or path in (base, base / "backups", directory):
                    require(info.st_uid == _PR1711_ARCHIVE_PROOF["owner_uid"] and info.st_mode & 0o077 == 0)
                if path in files:
                    require(info.st_nlink == 1)
                observed[path] = path_identity(path, info)
            require(sorted(p.name for p in directory.iterdir()) == [archive.name, manifest.name])
            receipt = json.loads(receipt_path.read_bytes())
            claim = json.loads(claim_path.read_bytes())
            plan = claim["plan"]
            fingerprint = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
            identity = [directory.stat().st_dev, directory.stat().st_ino,
                        archive.stat().st_ino, manifest.stat().st_ino]
            require(claim["fingerprint"] == fingerprint and plan["identity"] == identity)
            require(plan["operation"] == _PR1711_ARCHIVE_PROOF["operation"]
                    and plan["merge"] == _PR1711_ARCHIVE_PROOF["merge"]
                    and plan["source_schema"] == 11 and plan["registry_owner"] == "autoanswers_first_schema"
                    and plan["source"] == str(primary) and plan["destination"] == str(directory)
                    and plan["prestate"]["prepared"]["pre_migration"]["versions"] == list(range(1, 12)))
            raw_manifest = manifest.read_bytes()
            require(hashlib.sha256(raw_manifest).hexdigest() == _PR1711_ARCHIVE_PROOF["manifest_sha256"])
            metadata = json.loads(raw_manifest)
            require(metadata["schema_version"] == 12 and metadata["source_database"] == AUTOANSWERS_DB_FILENAME
                    and metadata["snapshot_filename"] == archive.stem
                    and metadata["snapshot_sha256"] == _PR1711_ARCHIVE_PROOF["snapshot_sha256"])
            checked = _verified_compressed_schema_backup_status(
                base, verify_bytes=verify_bytes, required_source_database=AUTOANSWERS_DB_FILENAME,
            )
            require(checked == plan["prestate"]["backup"] and checked["count"] == 1
                    and checked["snapshot_sha256"] == "sha256:" + _PR1711_ARCHIVE_PROOF["snapshot_sha256"])
            require(receipt == {"state": "archived", "fingerprint": fingerprint,
                    "operation": _PR1711_ARCHIVE_PROOF["operation"], "identity": identity,
                    "location": str(base), "backup": checked})
            for path, before in observed.items():
                after = path.lstat()
                require(not path.is_symlink() and path.resolve() == path
                        and before == path_identity(path, after))
                if path in (base, base / "backups", directory):
                    require(after.st_uid == _PR1711_ARCHIVE_PROOF["owner_uid"] and after.st_mode & 0o077 == 0)
            require(sorted(p.name for p in directory.iterdir()) == [archive.name, manifest.name])
            relative = archive.relative_to(self.runtime_dir).as_posix()
            return {**checked, "bytes_verified": verify_bytes, "source_database": AUTOANSWERS_DB_FILENAME,
                    "source_schema_version": 11, "target_schema_version": 12,
                    "archive_relative_path": relative,
                    "manifest_relative_path": manifest.relative_to(self.runtime_dir).as_posix(),
                    "restore_command": f"zstd --decompress --stdout {relative} > {archive.stem}"}
        except Exception as exc:
            raise AutoanswersRuntimeError(
                "retained PR1711 schema backup verification failed", code="schema_backup_failed",
            ) from exc

    def verified_schema_backup_status(self) -> dict[str, Any]:
        retained = self._retained_pr1711_schema_backup_status(verify_bytes=True)
        if retained is not None:
            return retained
        backup_dir = self.runtime_dir / "backups" / f"wb_autoanswers_schema_v{SCHEMA_VERSION}"
        backups = sorted(backup_dir.glob("*.sqlite3")) if backup_dir.is_dir() else []
        if not backups:
            return _verified_compressed_schema_backup_status(
                self.runtime_dir,
                verify_bytes=True,
            )
        latest = backups[-1]
        with sqlite3.connect(f"file:{latest.resolve()}?mode=ro", uri=True, timeout=60) as conn:
            integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        digest = hashlib.sha256()
        with latest.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return {
            "count": len(backups),
            "latest_filename": latest.name,
            "size_bytes": latest.stat().st_size,
            "integrity_check": integrity,
            "sha256": f"sha256:{digest.hexdigest()}",
        }

    def save_sync_cursor(
        self,
        stream_key: str,
        *,
        cursor: Mapping[str, Any],
        watermark_at: str | None = None,
        successful: bool = False,
    ) -> None:
        now = self._now()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO sheet_vitrina_v1_wb_sync_state(
                    stream_key, cursor_json, watermark_at, last_success_at, updated_at
                ) VALUES(?,?,?,?,?)
                ON CONFLICT(stream_key) DO UPDATE SET
                    cursor_json=excluded.cursor_json,
                    watermark_at=COALESCE(excluded.watermark_at, sheet_vitrina_v1_wb_sync_state.watermark_at),
                    last_success_at=COALESCE(excluded.last_success_at, sheet_vitrina_v1_wb_sync_state.last_success_at),
                    updated_at=excluded.updated_at
                """,
                (
                    _clean_text(stream_key),
                    canonical_json(dict(cursor)),
                    watermark_at,
                    iso_utc(now) if successful else None,
                    iso_utc(now),
                ),
            )

    def start_sync_run(self, *, run_kind: str, source_stream: str, cursor: Mapping[str, Any]) -> str:
        run_id = uuid4().hex
        now = self._now()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO sheet_vitrina_v1_wb_sync_runs(
                    sync_run_id, run_kind, source_stream, state, cursor_json,
                    started_at
                ) VALUES(?,?,?,'running',?,?)
                """,
                (run_id, _clean_text(run_kind), _clean_text(source_stream), canonical_json(dict(cursor)), iso_utc(now)),
            )
        return run_id

    def finish_sync_run(
        self,
        sync_run_id: str,
        *,
        state: str,
        discovered_count: int,
        upserted_count: int,
        cursor: Mapping[str, Any],
        error_code: str | None = None,
    ) -> None:
        if state not in {"succeeded", "retryable_error", "terminal_error"}:
            raise ValueError("invalid sync terminal state")
        now = self._now()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_sync_runs
                SET state=?, discovered_count=?, upserted_count=?, cursor_json=?,
                    error_code=?, finished_at=?
                WHERE sync_run_id=?
                """,
                (
                    state,
                    int(discovered_count),
                    int(upserted_count),
                    canonical_json(dict(cursor)),
                    _clean_text(error_code) or None,
                    iso_utc(now),
                    sync_run_id,
                ),
            )

    def enqueue_sync_command(self, *, request_key: str, actor_id: str) -> dict[str, Any]:
        key = _clean_text(request_key)
        if not key:
            raise ValueError("request_key is required")
        now = self._now()
        command_id = sha256_text(f"sync_now|{key}")
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswers_commands(
                    command_id, command_type, request_key, state, actor_id,
                    available_at, attempts, created_at, updated_at
                ) VALUES(?,'sync_now',?,'queued',?,?,0,?,?)
                """,
                (command_id, key, _clean_text(actor_id), iso_utc(now), iso_utc(now), iso_utc(now)),
            )
            row = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_commands WHERE command_id=?",
                (command_id,),
            ).fetchone()
            return dict(row)

    def claim_sync_command(self, *, worker_id: str, lease_seconds: int = DEFAULT_LEASE_SECONDS) -> dict[str, Any] | None:
        now = self._now()
        lease_until = now + timedelta(seconds=max(1, int(lease_seconds)))
        with self.transaction() as conn:
            row = conn.execute(
                """
                SELECT * FROM sheet_vitrina_v1_wb_autoanswers_commands
                WHERE (state IN ('queued','retryable_error') AND available_at<=?)
                   OR (state='processing' AND lease_until<=?)
                ORDER BY created_at, command_id LIMIT 1
                """,
                (iso_utc(now), iso_utc(now)),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_commands
                SET state='processing', lease_owner=?, lease_until=?, attempts=attempts+1, updated_at=?
                WHERE command_id=?
                """,
                (_clean_text(worker_id), iso_utc(lease_until), iso_utc(now), row["command_id"]),
            )
            return dict(
                conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_commands WHERE command_id=?",
                    (row["command_id"],),
                ).fetchone()
            )

    def finish_sync_command(
        self,
        command_id: str,
        *,
        result: Mapping[str, Any] | None = None,
        error_code: str | None = None,
        retry_after_seconds: int | None = None,
    ) -> None:
        now = self._now()
        state = "retryable_error" if retry_after_seconds is not None else "terminal_error" if error_code else "succeeded"
        available_at = now + timedelta(seconds=max(1, int(retry_after_seconds or 0)))
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_commands
                SET state=?, result_json=?, error_code=?, available_at=?,
                    lease_owner=NULL, lease_until=NULL, updated_at=? WHERE command_id=?
                """,
                (
                    state,
                    canonical_json(dict(result or {})),
                    _clean_text(error_code) or None,
                    iso_utc(available_at),
                    iso_utc(now),
                    _clean_text(command_id),
                ),
            )

    def followup_parent_id(self, feedback_id: str) -> str:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                               (feedback_id,)).fetchone()
            if row is None:
                raise followups.FollowupError(followups.MISSING)
            return followups.parent_id(conn, row)

    def followup_history(self, feedback_id: str) -> tuple[dict[str, Any], str | None]:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                               (feedback_id,)).fetchone()
            if row is None:
                raise followups.FollowupError(followups.MISSING)
            if followups.has_child(conn, row):
                raise followups.FollowupError(followups.SUPERSEDED)
            return followups.history(conn, row)

    def _followup_display(self, conn: sqlite3.Connection, row) -> dict[str, str]:
        if _feedback_row_officially_resolved(row) or self._has_unconfirmed_write(conn, row["feedback_id"]):
            return {}
        return followups.disposition(conn, row)

    @staticmethod
    def _simple_positive_template(conn: sqlite3.Connection, feedback: Mapping[str, Any]) -> dict[str, Any] | None:
        if followups.has_parent(conn, feedback):
            return None
        media = conn.execute(
            "SELECT 1 FROM sheet_vitrina_v1_wb_feedback_media WHERE feedback_id=? AND content_version=? LIMIT 1",
            (feedback["feedback_id"], feedback["content_version"]),
        ).fetchone()
        return select_simple_positive_template(feedback=feedback, canonical_media_present=media is not None)

    def enqueue_processing(
        self,
        feedback_id: str,
        *,
        content_version: int | None = None,
        trigger_source: str,
        actor_id: str,
        allow_history: bool = False,
        respect_capacity: bool = False,
    ) -> dict[str, Any]:
        settings = self.assert_effective_on(operation="AI enqueue")
        now = self._now()
        with self.transaction() as conn:
            feedback = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                (_clean_text(feedback_id),),
            ).fetchone()
            if feedback is None:
                raise AutoanswersRuntimeError("feedback not found", code="feedback_not_found")
            if followups.has_child(conn, feedback):
                raise AutoanswersRuntimeError("feedback has a later update", code=followups.SUPERSEDED)
            version = int(content_version or feedback["content_version"])
            if version != int(feedback["content_version"]):
                raise AutoanswersRuntimeError("stale feedback version", code="stale_content_version")
            if _feedback_row_officially_resolved(feedback):
                raise AutoanswersRuntimeError(
                    "WB already has an answer or processed disposition",
                    code="external_answer_present",
                )
            active_sweep = self._active_automatic_sweep(
                conn,
                policy_epoch=settings.policy_epoch,
            )
            transition_run_id: str | None = None
            if active_sweep is not None and _clean_text(trigger_source) != "manual_generate":
                membership = conn.execute(
                    """
                    SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_scope
                    WHERE sweep_id=? AND feedback_id=?
                      AND content_version_at_preview=?
                      AND content_version_hash_at_preview=?
                    """,
                    (
                        active_sweep["sweep_id"],
                        feedback["feedback_id"],
                        version,
                        feedback["content_version_hash"],
                    ),
                ).fetchone()
                if membership is None:
                    raise AutoanswersRuntimeError(
                        "feedback is outside the immutable transition-run scope",
                        code="outside_transition_run_scope",
                    )
                transition_run_id = str(active_sweep["transition_run_id"] or active_sweep["sweep_id"])
            if not allow_history and feedback["auto_eligible_epoch"] != settings.enable_epoch:
                raise AutoanswersRuntimeError(
                    "feedback is outside the current automatic enable epoch",
                    code="historical_backlog_requires_preview",
                )
            key = processing_key(str(feedback["feedback_id"]), version)
            existing = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (key,),
            ).fetchone()
            if existing is None:
                if respect_capacity:
                    depth = conn.execute(
                        "SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE state IN ('queued','processing','retryable_error')",
                    ).fetchone()[0]
                    if depth >= settings.max_materialized_processing_jobs:
                        raise AutoanswersRuntimeError("processing queue at capacity", code="processing_queue_depth_limit")
                processing_kind = (
                    PROCESSING_KIND_RATING_ONLY_TEMPLATE
                    if str(feedback["content_classification"]) == CONTENT_CLASS_RATING_ONLY
                    else PROCESSING_KIND_FROZEN_AI
                )
                positive = self._simple_positive_template(conn, feedback)
                if positive is not None:
                    processing_kind = PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE
                conn.execute(
                    """
                    INSERT INTO sheet_vitrina_v1_wb_autoanswer_jobs(
                        processing_key, feedback_id, content_version,
                        content_version_hash, state, trigger_source,
                        bundle_version, evaluation_signature, policy_version,
                        enable_epoch, policy_epoch, processing_kind, manual_started,
                        transition_run_id, available_at, attempts, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)
                    """,
                    (
                        key,
                        feedback["feedback_id"],
                        version,
                        feedback["content_version_hash"],
                        STATE_QUEUED,
                        _clean_text(trigger_source),
                        PROMPT_BUNDLE_VERSION,
                        EVALUATION_SIGNATURE,
                        settings.policy_version,
                        settings.enable_epoch,
                        settings.policy_epoch,
                        processing_kind,
                        int(_clean_text(trigger_source) == "manual_generate"),
                        transition_run_id,
                        iso_utc(now),
                        iso_utc(now),
                        iso_utc(now),
                    ),
                )
                if positive is not None:
                    conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET result_json=? WHERE processing_key=?",
                                 (canonical_json({"pipeline_result": {"server_policy_contract": SIMPLE_POSITIVE_CONTRACT}}), key))
                self._audit(
                    conn,
                    aggregate_type="processing_job",
                    aggregate_id=key,
                    event_type="processing_enqueued",
                    actor_type="user" if allow_history else "sync",
                    actor_id=_clean_text(actor_id),
                    details={"trigger_source": trigger_source, "allow_history": allow_history},
                    at=now,
                    previous_state=STATE_SYNCED,
                    next_state=STATE_QUEUED,
                )
                existing = conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                    (key,),
                ).fetchone()
            elif allow_history and _clean_text(trigger_source) == "manual_generate":
                # An explicit manual click adopts the one durable aggregate for
                # this exact content version.  It never creates a parallel job,
                # but makes preserved work from an older automatic epoch
                # claimable under the current manual policy.
                if existing["final_reply"]:
                    return dict(existing)
                next_state = (
                    STATE_PROCESSING
                    if str(existing["state"]) == STATE_PROCESSING
                    and parse_timestamp(existing["lease_until"]) is not None
                    and parse_timestamp(existing["lease_until"]) > now
                    else STATE_QUEUED
                )
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                    SET state=?, trigger_source='manual_generate', manual_started=1,
                        enable_epoch=?, policy_epoch=?, policy_version=?, transition_run_id=NULL,
                        available_at=?, last_error_code=NULL,
                        lease_owner=CASE WHEN ?=? THEN lease_owner ELSE NULL END,
                        lease_until=CASE WHEN ?=? THEN lease_until ELSE NULL END,
                        updated_at=?
                    WHERE processing_key=?
                    """,
                    (
                        next_state,
                        settings.enable_epoch,
                        settings.policy_epoch,
                        settings.policy_version,
                        iso_utc(now),
                        next_state,
                        STATE_PROCESSING,
                        next_state,
                        STATE_PROCESSING,
                        iso_utc(now),
                        key,
                    ),
                )
                self._audit(
                    conn,
                    aggregate_type="processing_job",
                    aggregate_id=key,
                    event_type="processing_adopted_for_manual",
                    actor_type="user",
                    actor_id=_clean_text(actor_id),
                    details={
                        "enable_epoch": settings.enable_epoch,
                        "policy_epoch": settings.policy_epoch,
                    },
                    at=now,
                    previous_state=str(existing["state"]),
                    next_state=next_state,
                )
                existing = conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                    (key,),
                ).fetchone()
            return dict(existing)

    def enqueue_manual_processing(
        self,
        feedback_id: str,
        *,
        content_version: int,
        actor_id: str,
    ) -> dict[str, Any]:
        """Idempotently queue one exact current review version after an explicit click."""

        settings = self.assert_effective_on(operation="manual AI enqueue")
        if settings.mode != MODE_MANUAL:
            raise AutoanswersRuntimeError(
                "manual generation is available only in manual mode",
                code="manual_mode_required",
            )
        return self.enqueue_processing(
            feedback_id,
            content_version=content_version,
            trigger_source="manual_generate",
            actor_id=actor_id,
            allow_history=True,
        )

    def request_regeneration(
        self,
        processing_key_value: str,
        *,
        actor_id: str,
        trigger_source: str = "manual_generate",
        transition_run_id: str | None = None,
    ) -> dict[str, Any]:
        """Archive an unpublished media-uncertain result and requeue it once.

        The processing key remains stable for the exact content version.  An
        append-only revision preserves the previous output and cost while
        ``media_processing_version`` makes the new attempt auditable.
        """

        settings = self.assert_effective_on(operation="media-aware regeneration")
        if trigger_source == "manual_generate" and settings.mode != MODE_MANUAL:
            raise AutoanswersRuntimeError("manual mode is required", code="manual_mode_required")
        now = self._now()
        key = _clean_text(processing_key_value)
        with self.transaction() as conn:
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (key,),
            ).fetchone()
            if job is None:
                raise AutoanswersRuntimeError("processing job not found", code="job_not_found")
            feedback = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                (job["feedback_id"],),
            ).fetchone()
            if feedback is None or int(feedback["content_version"]) != int(job["content_version"]):
                raise AutoanswersRuntimeError("stale feedback version", code="stale_content_version")
            if _feedback_row_officially_resolved(feedback):
                raise AutoanswersRuntimeError(
                    "WB already has an answer or processed disposition",
                    code="external_answer_present",
                )
            if str(job["state"]) in {STATE_QUEUED, STATE_PROCESSING, STATE_RETRYABLE_ERROR} and bool(
                job["regeneration_required"]
            ):
                return dict(job)
            publication = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE processing_key=?",
                (key,),
            ).fetchone()
            if publication is not None:
                raise AutoanswersRuntimeError(
                    "publication aggregate already exists; regeneration is blocked",
                    code="publication_already_exists",
                )
            if not bool(job["media_uncertain"]) and not bool(job["regeneration_required"]):
                raise AutoanswersRuntimeError("result does not require regeneration", code="regeneration_not_required")
            media_version = int(job["media_processing_version"] or 1)
            previous_cost = _money(job["actual_cost_usd"])
            reservation = conn.execute(
                "SELECT status,actual_cost_usd FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations WHERE processing_key=?",
                (key,),
            ).fetchone()
            settled_attempt_cost = (
                _money(reservation["actual_cost_usd"])
                if reservation is not None and str(reservation["status"]) == "settled"
                else Decimal(0)
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswer_job_revisions(
                    revision_id, processing_key, media_processing_version,
                    previous_state, result_json, final_route, final_reply,
                    final_reply_sha256, media_uncertain, actual_cost_usd,
                    reason, archived_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    uuid4().hex,
                    key,
                    media_version,
                    str(job["state"]),
                    job["result_json"],
                    job["final_route"],
                    job["final_reply"],
                    job["final_reply_sha256"],
                    int(bool(job["media_uncertain"])),
                    str(previous_cost),
                    "media_aware_regeneration",
                    iso_utc(now),
                ),
            )
            if settled_attempt_cost > 0:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswers_cost_events(
                        event_id, processing_key, media_processing_version,
                        actual_cost_usd, incurred_at
                    ) VALUES(?,?,?,?,?)
                    """,
                    (uuid4().hex, key, media_version, str(settled_attempt_cost), str(job["completed_at"] or iso_utc(now))),
                )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations
                SET reserved_usd=0, actual_cost_usd=0, status='released', updated_at=?
                WHERE processing_key=?
                """,
                (iso_utc(now), key),
            )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_feedback_media
                SET fetch_status='pending', local_path=NULL, sha256=NULL,
                    mime_type=NULL, byte_size=NULL, preview_local_path=NULL,
                    preview_sha256=NULL, preview_mime_type=NULL,
                    preview_byte_size=NULL, uncertainty_code=NULL, updated_at=?
                WHERE feedback_id=? AND content_version=?
                  AND kind IN ('photo','video') AND fetch_status='fetch_failed'
                """,
                (iso_utc(now), job["feedback_id"], job["content_version"]),
            )
            conn.execute(
                "DELETE FROM sheet_vitrina_v1_wb_feedback_media WHERE feedback_id=? AND content_version=? AND kind='video_frame'",
                (job["feedback_id"], job["content_version"]),
            )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                SET state=?, trigger_source=?, enable_epoch=?, policy_epoch=?,
                    policy_version=?, transition_run_id=?,
                    media_processing_version=?, regeneration_required=1,
                    regeneration_reason='media_fetch_failed', manual_started=?,
                    final_route=NULL, case_code=NULL, final_reply=NULL,
                    final_reply_sha256=NULL, result_json=NULL,
                    review_reasons_json='["regeneration_required"]',
                    hard_gates_passed=NULL, fallback_used=NULL,
                    media_uncertain=NULL, node_contract_valid=NULL,
                    lease_owner=NULL, lease_until=NULL, retry_stage=NULL,
                    last_error_code=NULL, approved_by=NULL, approved_at=NULL,
                    manual_reply=NULL, manual_reply_sha256=NULL,
                    manual_guard_passed=NULL, manual_guard_errors_json=NULL,
                    manual_reviewed_by=NULL, manual_reviewed_at=NULL,
                    manual_edit_revision=0, completed_at=NULL,
                    available_at=?, updated_at=?
                WHERE processing_key=?
                """,
                (
                    STATE_QUEUED,
                    _clean_text(trigger_source),
                    settings.enable_epoch,
                    settings.policy_epoch,
                    settings.policy_version,
                    _clean_text(transition_run_id) or None,
                    media_version + 1,
                    int(trigger_source == "manual_generate" or bool(job["manual_started"])),
                    iso_utc(now),
                    iso_utc(now),
                    key,
                ),
            )
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=key,
                event_type="media_regeneration_enqueued",
                actor_type="user" if trigger_source == "manual_generate" else "policy",
                actor_id=_clean_text(actor_id),
                details={"media_processing_version": media_version + 1, "policy_epoch": settings.policy_epoch},
                at=now,
                previous_state=str(job["state"]),
                next_state=STATE_QUEUED,
            )
            return dict(
                conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                    (key,),
                ).fetchone()
            )

    def assert_processing_execution_allowed(self, processing_key_value: str) -> AutoanswersSettings:
        """Recheck mode/version invariants immediately before paid work."""

        settings = self.assert_effective_on(operation="frozen AI invocation")
        with closing(self._connect()) as conn:
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (_clean_text(processing_key_value),),
            ).fetchone()
            if job is None or str(job["state"]) != STATE_PROCESSING:
                raise AutoanswersRuntimeError("processing lease is no longer current", code="processing_lease_stale")
            feedback = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                (job["feedback_id"],),
            ).fetchone()
        if int(job["enable_epoch"] or 0) != settings.enable_epoch:
            raise AutoanswersRuntimeError("processing enable epoch is stale", code="enable_epoch_stale")
        if int(job["policy_epoch"] or 0) != settings.policy_epoch:
            raise AutoanswersRuntimeError("processing policy epoch is stale", code="policy_epoch_stale")
        if settings.mode == MODE_MANUAL and str(job["trigger_source"] or "") != "manual_generate":
            raise AutoanswersRuntimeError("automatic processing is paused in manual mode", code="manual_pause")
        if feedback is None or int(feedback["content_version"]) != int(job["content_version"]):
            raise AutoanswersRuntimeError("stale feedback version", code="stale_content_version")
        if _feedback_row_officially_resolved(feedback):
            raise AutoanswersRuntimeError(
                "WB already has an answer or processed disposition",
                code="external_answer_present",
            )
        return settings

    @staticmethod
    def _period_bounds(now: datetime) -> tuple[str, str]:
        day = now.astimezone(timezone.utc).date().isoformat()
        month = day[:7]
        return day, month

    @staticmethod
    def _attempt_reservation(conn: sqlite3.Connection, key: str, attempt: int) -> Decimal | None:
        # Partial settlement and orphan recovery can already have zeroed
        # reserved_usd. The entry audit is immutable across limit changes.
        row = conn.execute(
            """SELECT json_extract(details_json,'$.reservation_usd')
               FROM sheet_vitrina_v1_wb_autoanswers_audit_events
               WHERE aggregate_id=? AND event_type='provider_call_boundary_entered'
               AND json_extract(details_json,'$.attempt')=? ORDER BY rowid DESC LIMIT 1""",
            (key, attempt),
        ).fetchone()
        return _money(row[0]) if row and row[0] else None

    @staticmethod
    def _budget_uncertainty_candidates(
        conn: sqlite3.Connection,
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT
                r.processing_key,
                r.transition_run_id,
                r.provider_call_started_at,
                r.released_reason,
                r.status AS reservation_status,
                r.reserved_usd,
                r.actual_cost_usd AS reservation_actual_cost_usd,
                r.created_at AS reservation_created_at,
                r.updated_at AS reservation_updated_at,
                j.feedback_id,
                j.content_version,
                j.state AS job_state,
                j.last_error_code,
                j.attempts,
                j.lease_owner,
                j.lease_until,
                j.started_at,
                j.completed_at
            FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations r
            JOIN sheet_vitrina_v1_wb_autoanswer_jobs j
              ON j.processing_key=r.processing_key
            WHERE r.provider_call_started_at IS NOT NULL
              AND r.status='released'
              AND CAST(COALESCE(r.actual_cost_usd,'0') AS REAL)=0
              AND (
                    j.last_error_code IN ('node_timeout','node_invalid_json')
                    OR j.last_error_code LIKE 'node_process_exit_%'
                    OR (
                        r.released_reason='stale_or_orphaned'
                        AND j.state='processing'
                        AND j.last_error_code IS NULL
                        AND j.completed_at IS NULL
                        AND j.lease_owner IS NOT NULL
                        AND j.lease_until IS NOT NULL
                        AND j.lease_until<=r.updated_at
                    )
                  )
              AND NOT EXISTS(
                    SELECT 1
                    FROM sheet_vitrina_v1_wb_autoanswers_cost_events c
                    WHERE c.processing_key=r.processing_key
                  )
              AND NOT EXISTS(
                    SELECT 1
                    FROM sheet_vitrina_v1_wb_autoanswers_failed_cost_events f
                    WHERE f.processing_key=r.processing_key
                  )
              AND NOT EXISTS(
                    SELECT 1
                    FROM sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds h
                    WHERE h.processing_key=r.processing_key
                  )
              AND NOT EXISTS(
                    SELECT 1
                    FROM sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts u
                    WHERE u.processing_key=r.processing_key
                      AND u.attempt_number=j.attempts
                  )
              AND NOT EXISTS(
                    SELECT 1
                    FROM sheet_vitrina_v1_wb_publication_jobs p
                    WHERE p.processing_key=r.processing_key
                  )
            ORDER BY r.provider_call_started_at,r.processing_key
            """
        ).fetchall()
        candidates: list[dict[str, Any]] = []
        for row in rows:
            candidate = dict(row)
            bound = AutoanswersRepository._attempt_reservation(conn, row["processing_key"], int(row["attempts"]))
            if bound:
                candidate["attempt_reservation_usd"] = str(bound)
            candidate["recovery_action"] = (
                "append_hold_and_terminalize_interrupted_processing"
                if str(candidate.get("job_state") or "") == STATE_PROCESSING
                and candidate.get("last_error_code") is None
                else "append_hold_only"
            )
            candidates.append(candidate)
        return candidates

    @staticmethod
    def _budget_reconciliation_run_cap(
        conn: sqlite3.Connection,
    ) -> dict[str, Any]:
        row = conn.execute(
            """
            SELECT sweep_id,transition_run_id,policy_epoch,target_mode,state,
                   run_max_usd,run_max_paid_reviews
            FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps
            ORDER BY created_at DESC
            LIMIT 1
            """
        ).fetchone()
        return dict(row) if row is not None else {}

    def budget_reconciliation_plan(self) -> dict[str, Any]:
        """Build an exact read-only plan for unknown provider-cost boundaries."""

        settings = self.settings()
        with closing(self._connect()) as conn:
            candidates = self._budget_uncertainty_candidates(conn)
            runtime = conn.execute(
                """
                SELECT stop_reason,stop_details_json,updated_at
                FROM sheet_vitrina_v1_wb_autoanswers_runtime_state
                WHERE singleton=1
                """
            ).fetchone()
            active_run_cap = self._budget_reconciliation_run_cap(conn)
        upper_bound = _money(settings.max_reservation_per_review_usd)
        holds = [
            {
                **candidate,
                "upper_bound_usd": candidate.get("attempt_reservation_usd") or str(upper_bound),
                "upper_bound_kind": "conservative_contract_hold_not_actual_cost",
                "effective_at": str(candidate["provider_call_started_at"]),
            }
            for candidate in candidates
        ]
        terminalizations = sum(
            1
            for hold in holds
            if hold["recovery_action"]
            == "append_hold_and_terminalize_interrupted_processing"
        )
        identity = {
            "contract": "wb_autoanswers_budget_reconciliation_v1",
            "policy_epoch": int(settings.policy_epoch),
            "settings_revision": autoanswers_settings_revision(settings),
            "max_reservation_per_review_usd": str(upper_bound),
            "active_run_cap": active_run_cap,
            "runtime_stop_reason": (
                str(runtime["stop_reason"] or "") if runtime is not None else ""
            ),
            "holds": holds,
        }
        plan_fingerprint = "sha256:" + sha256_text(canonical_json(identity))
        return {
            **identity,
            "plan_fingerprint": plan_fingerprint,
            "pre_change_digest": plan_fingerprint,
            "candidate_count": len(holds),
            "expected_affected_records": {
                "uncertainty_holds_inserted": len(holds),
                "processing_jobs_terminalized": terminalizations,
                "audit_events_appended": len(holds) + terminalizations,
                "runtime_state_rows_updated": 1 if holds else 0,
                "provider_calls_created": 0,
                "cost_events_created": 0,
                "wb_writes_created": 0,
            },
            "non_target_invariants": {
                "provider_calls_unchanged": True,
                "cost_events_unchanged": True,
                "wb_writes_unchanged": True,
                "reservation_evidence_unchanged": True,
                "non_target_jobs_unchanged": True,
                "target_job_change_bounded_to_terminal_lifecycle": True,
            },
            "reversibility": {
                "kind": "append_only_hold_and_exact_terminal_lifecycle",
                "backup_required": False,
                "reason": (
                    "The exact reservation/job evidence remains immutable; "
                    "apply appends conservative holds and audit and may "
                    "terminalize only a proven orphaned processing lease. It "
                    "never deletes evidence or asserts actual provider cost."
                ),
            },
            "captured_at": iso_utc(self._now()),
            "runtime": {
                "stop_reason": (
                    str(runtime["stop_reason"] or "") if runtime is not None else ""
                ),
                "stop_details": (
                    json.loads(str(runtime["stop_details_json"] or "{}"))
                    if runtime is not None
                    else {}
                ),
                "updated_at": (
                    str(runtime["updated_at"] or "") if runtime is not None else ""
                ),
            },
        }

    def _applied_budget_reconciliation_readback(
        self,
        conn: sqlite3.Connection,
        *,
        expected_fingerprint: str,
    ) -> dict[str, Any] | None:
        """Return exact prior-apply proof only when no uncertainty remains."""

        if self._budget_uncertainty_candidates(conn):
            return None
        runtime = conn.execute(
            """
            SELECT stop_reason
            FROM sheet_vitrina_v1_wb_autoanswers_runtime_state
            WHERE singleton=1
            """
        ).fetchone()
        if (
            runtime is not None
            and str(runtime["stop_reason"] or "") == "budget_state_unknown"
        ):
            return None
        rows = conn.execute(
            """
            SELECT aggregate_id,details_json,created_at
            FROM sheet_vitrina_v1_wb_autoanswers_audit_events
            WHERE aggregate_type='budget_uncertainty'
              AND event_type='conservative_uncertainty_hold_appended'
            ORDER BY created_at,aggregate_id
            """
        ).fetchall()
        matching: list[sqlite3.Row] = []
        for row in rows:
            try:
                details = json.loads(str(row["details_json"] or "{}"))
            except (TypeError, ValueError):
                continue
            if (
                isinstance(details, Mapping)
                and str(details.get("plan_fingerprint") or "")
                == expected_fingerprint
            ):
                matching.append(row)
        if not matching:
            return None
        hold_ids = [str(row["aggregate_id"]) for row in matching]
        placeholders = ",".join("?" for _ in hold_ids)
        persisted_holds = int(
            conn.execute(
                f"""
                SELECT COUNT(*)
                FROM sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds
                WHERE hold_id IN ({placeholders})
                """,
                hold_ids,
            ).fetchone()[0]
        )
        if persisted_holds != len(hold_ids):
            return None
        terminalized_jobs: list[str] = []
        hold_rows = conn.execute(
            f"""
            SELECT processing_key,evidence_json
            FROM sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds
            WHERE hold_id IN ({placeholders})
            ORDER BY processing_key
            """,
            hold_ids,
        ).fetchall()
        for hold_row in hold_rows:
            try:
                evidence = json.loads(str(hold_row["evidence_json"] or "{}"))
            except (TypeError, ValueError):
                return None
            if (
                str(evidence.get("recovery_action") or "")
                != "append_hold_and_terminalize_interrupted_processing"
            ):
                continue
            key = str(hold_row["processing_key"])
            job = conn.execute(
                """
                SELECT state,last_error_code,lease_owner,lease_until,completed_at
                FROM sheet_vitrina_v1_wb_autoanswer_jobs
                WHERE processing_key=?
                """,
                (key,),
            ).fetchone()
            terminal_audit = conn.execute(
                """
                SELECT 1
                FROM sheet_vitrina_v1_wb_autoanswers_audit_events
                WHERE aggregate_type='processing_job'
                  AND aggregate_id=?
                  AND event_type='provider_boundary_interrupted_terminalized'
                  AND json_extract(details_json,'$.plan_fingerprint')=?
                LIMIT 1
                """,
                (key, expected_fingerprint),
            ).fetchone()
            publication = conn.execute(
                "SELECT 1 FROM sheet_vitrina_v1_wb_publication_jobs WHERE processing_key=? LIMIT 1",
                (key,),
            ).fetchone()
            if (
                job is None
                or str(job["state"] or "") != STATE_TERMINAL_ERROR
                or str(job["last_error_code"] or "")
                != "provider_boundary_interrupted_unknown_result"
                or job["lease_owner"] is not None
                or job["lease_until"] is not None
                or job["completed_at"] is None
                or terminal_audit is None
                or publication is not None
            ):
                return None
            terminalized_jobs.append(key)
        return {
            "hold_count": len(hold_ids),
            "hold_ids": hold_ids,
            "terminalized_job_count": len(terminalized_jobs),
            "terminalized_processing_keys": terminalized_jobs,
            "confirmed_at": max(str(row["created_at"] or "") for row in matching),
        }

    def apply_budget_reconciliation(
        self,
        *,
        expected_fingerprint: str,
        actor_id: str,
    ) -> dict[str, Any]:
        """Append conservative holds; never label an unknown amount as spend."""

        actor = _clean_text(actor_id)
        if not actor:
            raise ValueError("actor_id is required")
        plan = self.budget_reconciliation_plan()
        fingerprint = _clean_text(expected_fingerprint)
        if str(plan["plan_fingerprint"]) != fingerprint:
            with self.transaction() as conn:
                replay = self._applied_budget_reconciliation_readback(
                    conn,
                    expected_fingerprint=fingerprint,
                )
            if replay is not None:
                return {
                    "status": "already_reconciled",
                    "idempotent": True,
                    "plan_fingerprint": fingerprint,
                    "holds_appended": 0,
                    "previous_holds_appended": int(replay["hold_count"]),
                    "affected_records": {
                        "uncertainty_holds_inserted": 0,
                        "processing_jobs_terminalized": 0,
                        "audit_events_appended": 0,
                        "runtime_state_rows_updated": 0,
                        "provider_calls_created": 0,
                        "cost_events_created": 0,
                        "wb_writes_created": 0,
                    },
                    "non_target_invariants_preserved": True,
                    "prior_apply": replay,
                    "budget": self.budget_status(),
                    "readback": self.budget_reconciliation_status(),
                }
            raise AutoanswersRuntimeError(
                "budget reconciliation evidence changed; create a new plan",
                code="budget_reconciliation_stale",
            )
        if not int(plan["candidate_count"]):
            raise AutoanswersRuntimeError(
                "budget reconciliation has no unresolved provider boundary",
                code="budget_reconciliation_evidence_missing",
            )
        if str(plan["runtime"].get("stop_reason") or "") != "budget_state_unknown":
            raise AutoanswersRuntimeError(
                "budget reconciliation cannot clear a different runtime stop reason",
                code="budget_reconciliation_stop_reason_changed",
            )
        now = self._now()
        with self.transaction() as conn:
            current = self._budget_uncertainty_candidates(conn)
            current_settings = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1"
            ).fetchone()
            current_run_cap = self._budget_reconciliation_run_cap(conn)
            current_runtime = conn.execute(
                """
                SELECT stop_reason
                FROM sheet_vitrina_v1_wb_autoanswers_runtime_state WHERE singleton=1
                """
            ).fetchone()
            if current_settings is None:
                raise AutoanswersRuntimeError(
                    "Autoanswers settings are missing",
                    code="settings_missing",
                )
            parsed_settings = _autoanswers_settings_from_row(
                current_settings,
                env=self.env,
            )
            current_holds = [
                {
                    **candidate,
                    "upper_bound_usd": candidate.get("attempt_reservation_usd") or str(
                        _money(parsed_settings.max_reservation_per_review_usd)
                    ),
                    "upper_bound_kind": (
                        "conservative_contract_hold_not_actual_cost"
                    ),
                    "effective_at": str(candidate["provider_call_started_at"]),
                }
                for candidate in current
            ]
            identity = {
                "contract": "wb_autoanswers_budget_reconciliation_v1",
                "policy_epoch": int(parsed_settings.policy_epoch),
                "settings_revision": autoanswers_settings_revision(parsed_settings),
                "max_reservation_per_review_usd": str(
                    _money(parsed_settings.max_reservation_per_review_usd)
                ),
                "active_run_cap": current_run_cap,
                "runtime_stop_reason": (
                    str(current_runtime["stop_reason"] or "")
                    if current_runtime is not None
                    else ""
                ),
                "holds": current_holds,
            }
            current_fingerprint = "sha256:" + sha256_text(
                canonical_json(identity)
            )
            if current_fingerprint != fingerprint:
                raise AutoanswersRuntimeError(
                    "budget reconciliation evidence changed during apply",
                    code="budget_reconciliation_stale",
                )
            if (
                current_runtime is None
                or str(current_runtime["stop_reason"] or "")
                != "budget_state_unknown"
            ):
                raise AutoanswersRuntimeError(
                    "budget reconciliation runtime stop reason changed during apply",
                    code="budget_reconciliation_stop_reason_changed",
                )
            for hold in current_holds:
                hold_id = "uncertainty:" + sha256_text(
                    f"{hold['processing_key']}:{hold['provider_call_started_at']}"
                )
                evidence = {
                    key: hold.get(key)
                    for key in (
                        "provider_call_started_at",
                        "released_reason",
                        "reservation_status",
                        "reserved_usd",
                        "reservation_actual_cost_usd",
                        "reservation_created_at",
                        "reservation_updated_at",
                        "last_error_code",
                        "attempts",
                        "feedback_id",
                        "content_version",
                        "job_state",
                        "lease_owner",
                        "lease_until",
                        "started_at",
                        "completed_at",
                        "recovery_action",
                        "upper_bound_kind",
                    )
                }
                conn.execute(
                    """
                    INSERT INTO sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds(
                        hold_id,processing_key,transition_run_id,upper_bound_usd,
                        effective_at,reason,evidence_json,created_by,created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        hold_id,
                        hold["processing_key"],
                        hold["transition_run_id"],
                        hold["upper_bound_usd"],
                        hold["effective_at"],
                        "provider_boundary_without_usage_readback",
                        canonical_json(evidence),
                        actor,
                        iso_utc(now),
                    ),
                )
                self._audit(
                    conn,
                    aggregate_type="budget_uncertainty",
                    aggregate_id=hold_id,
                    event_type="conservative_uncertainty_hold_appended",
                    actor_type="operator",
                    actor_id=actor,
                    details={
                        "processing_key": hold["processing_key"],
                        "transition_run_id": hold["transition_run_id"],
                        "upper_bound_usd": hold["upper_bound_usd"],
                        "amount_semantics": (
                            "conservative_cap_hold_not_actual_cost"
                        ),
                        "plan_fingerprint": fingerprint,
                    },
                    at=now,
                )
                if (
                    hold["recovery_action"]
                    == "append_hold_and_terminalize_interrupted_processing"
                ):
                    cursor = conn.execute(
                        """
                        UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                        SET state=?,lease_owner=NULL,lease_until=NULL,
                            last_error_code=?,completed_at=?,updated_at=?
                        WHERE processing_key=?
                          AND state='processing'
                          AND last_error_code IS NULL
                          AND completed_at IS NULL
                          AND lease_owner=?
                          AND lease_until=?
                        """,
                        (
                            STATE_TERMINAL_ERROR,
                            "provider_boundary_interrupted_unknown_result",
                            iso_utc(now),
                            iso_utc(now),
                            hold["processing_key"],
                            hold["lease_owner"],
                            hold["lease_until"],
                        ),
                    )
                    if int(cursor.rowcount or 0) != 1:
                        raise AutoanswersRuntimeError(
                            "interrupted provider-boundary job changed during apply",
                            code="budget_reconciliation_stale",
                        )
                    self._audit(
                        conn,
                        aggregate_type="processing_job",
                        aggregate_id=str(hold["processing_key"]),
                        event_type="provider_boundary_interrupted_terminalized",
                        actor_type="operator",
                        actor_id=actor,
                        details={
                            "error_code": (
                                "provider_boundary_interrupted_unknown_result"
                            ),
                            "plan_fingerprint": fingerprint,
                            "provider_call_replayed": False,
                            "wb_post_created": False,
                            "actual_cost_asserted": False,
                            "conservative_hold_id": hold_id,
                        },
                        at=now,
                        previous_state=STATE_PROCESSING,
                        next_state=STATE_TERMINAL_ERROR,
                    )
            unresolved = self._budget_uncertainty_candidates(conn)
            if unresolved:
                raise AutoanswersRuntimeError(
                    "budget uncertainty remains after reconciliation",
                    code="budget_reconciliation_incomplete",
                )
            self._set_stop_reason(
                conn,
                None,
                details={
                    "budget_reconciliation_fingerprint": fingerprint,
                    "conservative_holds_appended": len(current_holds),
                    "interrupted_jobs_terminalized": sum(
                        1
                        for hold in current_holds
                        if hold["recovery_action"]
                        == "append_hold_and_terminalize_interrupted_processing"
                    ),
                },
                at=now,
            )
        return {
            "status": "reconciled",
            "idempotent": False,
            "plan_fingerprint": fingerprint,
            "holds_appended": len(plan["holds"]),
            "affected_records": dict(plan["expected_affected_records"]),
            "non_target_invariants_preserved": True,
            "budget": self.budget_status(),
            "readback": self.budget_reconciliation_status(),
        }

    def budget_reconciliation_status(self) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            holds = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT hold_id,processing_key,transition_run_id,
                           upper_bound_usd,effective_at,reason,created_by,created_at
                    FROM sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds
                    ORDER BY effective_at,hold_id
                    """
                ).fetchall()
            ]
            attempt_holds = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT uncertainty_id,processing_key,attempt_number,
                           transition_run_id,upper_bound_usd,effective_at,
                           error_code,evidence_json,created_at
                    FROM sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts
                    ORDER BY effective_at,uncertainty_id
                    """
                ).fetchall()
            ]
            unresolved = self._budget_uncertainty_candidates(conn)
            terminalized_interruptions = []
            for row in conn.execute(
                    """
                    SELECT
                        a.aggregate_id AS processing_key,
                        a.details_json,
                        a.created_at,
                        j.state AS job_state,
                        j.last_error_code,
                        j.attempts,
                        j.lease_owner,
                        j.lease_until,
                        j.completed_at,
                        j.actual_cost_usd AS job_actual_cost_usd,
                        r.status AS reservation_status,
                        r.actual_cost_usd AS reservation_actual_cost_usd,
                        r.released_reason,
                        r.provider_call_started_at,
                        (SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds h
                         WHERE h.processing_key=a.aggregate_id) AS hold_count,
                        (SELECT COALESCE(SUM(CAST(h.upper_bound_usd AS REAL)),0)
                         FROM sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds h
                         WHERE h.processing_key=a.aggregate_id) AS hold_upper_bound_usd,
                        (SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswers_cost_events c
                         WHERE c.processing_key=a.aggregate_id) AS cost_event_count,
                        (SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswers_failed_cost_events f
                         WHERE f.processing_key=a.aggregate_id) AS failed_cost_event_count,
                        (SELECT COUNT(*) FROM sheet_vitrina_v1_wb_publication_jobs p
                         WHERE p.processing_key=a.aggregate_id) AS publication_job_count
                    FROM sheet_vitrina_v1_wb_autoanswers_audit_events a
                    JOIN sheet_vitrina_v1_wb_autoanswer_jobs j
                      ON j.processing_key=a.aggregate_id
                    LEFT JOIN sheet_vitrina_v1_wb_autoanswers_budget_reservations r
                      ON r.processing_key=a.aggregate_id
                    WHERE a.aggregate_type='processing_job'
                      AND a.event_type='provider_boundary_interrupted_terminalized'
                    ORDER BY a.created_at,a.aggregate_id
                    """
                ).fetchall():
                item = dict(row)
                try:
                    item["details"] = json.loads(str(item.pop("details_json") or "{}"))
                except (TypeError, ValueError):
                    item["details"] = {}
                terminalized_interruptions.append(item)
            runtime = conn.execute(
                "SELECT stop_reason FROM sheet_vitrina_v1_wb_autoanswers_runtime_state WHERE singleton=1"
            ).fetchone()
        return {
            "contract": "wb_autoanswers_budget_reconciliation_v1",
            "holds": holds,
            "hold_count": len(holds),
            "provider_attempt_holds": attempt_holds,
            "provider_attempt_hold_count": len(attempt_holds),
            "total_hold_count": len(holds) + len(attempt_holds),
            "unresolved_count": len(unresolved),
            "unresolved": unresolved,
            "terminalized_interruptions": terminalized_interruptions,
            "terminalized_interruption_count": len(terminalized_interruptions),
            "stop_reason": str(runtime["stop_reason"] or "") if runtime else "",
            "confirmed": not unresolved
            and (runtime is None or str(runtime["stop_reason"] or "") != "budget_state_unknown"),
        }

    def budget_status(self) -> dict[str, Any]:
        settings = self.settings()
        now = self._now()
        day, month = self._period_bounds(now)
        hour_start = iso_utc(now - timedelta(hours=1))
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN substr(COALESCE(settled_at,updated_at),1,10)=? THEN actual_cost_usd ELSE 0 END),0) AS daily_actual,
                    COALESCE(SUM(CASE WHEN substr(COALESCE(settled_at,updated_at),1,7)=? THEN actual_cost_usd ELSE 0 END),0) AS monthly_actual,
                    COALESCE(SUM(CASE WHEN COALESCE(settled_at,updated_at)>=? THEN actual_cost_usd ELSE 0 END),0) AS hourly_actual,
                    COALESCE(SUM(CASE WHEN status='reserved' THEN reserved_usd ELSE 0 END),0) AS active_reserved,
                    COALESCE(SUM(CASE WHEN status='settled' AND CAST(actual_cost_usd AS REAL)>0 AND COALESCE(settled_at,updated_at)>=? THEN 1 ELSE 0 END),0) AS paid_reviews_hour
                FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations
                """,
                (day, month, hour_start, hour_start),
            ).fetchone()
            archived = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN substr(incurred_at,1,10)=? THEN actual_cost_usd ELSE 0 END),0) AS daily_actual,
                    COALESCE(SUM(CASE WHEN substr(incurred_at,1,7)=? THEN actual_cost_usd ELSE 0 END),0) AS monthly_actual,
                    COALESCE(SUM(CASE WHEN incurred_at>=? THEN actual_cost_usd ELSE 0 END),0) AS hourly_actual,
                    COALESCE(SUM(CASE WHEN incurred_at>=? AND CAST(actual_cost_usd AS REAL)>0 THEN 1 ELSE 0 END),0) AS paid_reviews_hour,
                    MAX(incurred_at) AS last_cost_at
                FROM sheet_vitrina_v1_wb_autoanswers_cost_events
                """,
                (day, month, hour_start, hour_start),
            ).fetchone()
            adjustments = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN substr(effective_at,1,10)=? THEN amount_usd ELSE 0 END),0) AS daily_actual,
                    COALESCE(SUM(CASE WHEN substr(effective_at,1,7)=? THEN amount_usd ELSE 0 END),0) AS monthly_actual,
                    COALESCE(SUM(CASE WHEN effective_at>=? THEN amount_usd ELSE 0 END),0) AS hourly_actual,
                    COALESCE(SUM(CASE WHEN substr(effective_at,1,10)=? AND CAST(amount_usd AS REAL)<0 THEN -CAST(amount_usd AS REAL) ELSE 0 END),0) AS daily_unverified,
                    COALESCE(SUM(CASE WHEN substr(effective_at,1,7)=? AND CAST(amount_usd AS REAL)<0 THEN -CAST(amount_usd AS REAL) ELSE 0 END),0) AS monthly_unverified,
                    COALESCE(SUM(CASE WHEN effective_at>=? AND CAST(amount_usd AS REAL)<0 THEN -CAST(amount_usd AS REAL) ELSE 0 END),0) AS hourly_unverified,
                    MAX(effective_at) AS last_adjustment_at
                FROM sheet_vitrina_v1_wb_autoanswers_budget_adjustments
                """,
                (day, month, hour_start, day, month, hour_start),
            ).fetchone()
            failed = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN substr(incurred_at,1,10)=? THEN actual_cost_usd ELSE 0 END),0) AS daily_actual,
                    COALESCE(SUM(CASE WHEN substr(incurred_at,1,7)=? THEN actual_cost_usd ELSE 0 END),0) AS monthly_actual,
                    COALESCE(SUM(CASE WHEN incurred_at>=? THEN actual_cost_usd ELSE 0 END),0) AS hourly_actual,
                    COALESCE(SUM(CASE WHEN incurred_at>=? AND CAST(actual_cost_usd AS REAL)>0 THEN 1 ELSE 0 END),0) AS paid_reviews_hour,
                    MAX(incurred_at) AS last_cost_at
                FROM sheet_vitrina_v1_wb_autoanswers_failed_cost_events
                """,
                (day, month, hour_start, hour_start),
            ).fetchone()
            uncertainty = conn.execute(
                """
                WITH uncertainty_rows AS (
                    SELECT upper_bound_usd,effective_at,created_at
                    FROM sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds
                    UNION ALL
                    SELECT upper_bound_usd,effective_at,created_at
                    FROM sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts
                )
                SELECT
                    COALESCE(SUM(CASE WHEN substr(effective_at,1,10)=? THEN upper_bound_usd ELSE 0 END),0) AS daily_hold,
                    COALESCE(SUM(CASE WHEN substr(effective_at,1,7)=? THEN upper_bound_usd ELSE 0 END),0) AS monthly_hold,
                    COALESCE(SUM(CASE WHEN effective_at>=? THEN upper_bound_usd ELSE 0 END),0) AS hourly_hold,
                    COALESCE(SUM(upper_bound_usd),0) AS all_hold,
                    COUNT(*) AS hold_count,
                    MAX(created_at) AS last_hold_at
                FROM uncertainty_rows
                """,
                (day, month, hour_start),
            ).fetchone()
            unresolved_uncertainty = len(
                self._budget_uncertainty_candidates(conn)
            )
            latest = conn.execute(
                """
                SELECT MAX(updated_at) FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations
                """
            ).fetchone()[0]
        daily_actual = _money(row["daily_actual"]) + _money(archived["daily_actual"]) + _money(failed["daily_actual"]) + _money(adjustments["daily_actual"])
        monthly_actual = _money(row["monthly_actual"]) + _money(archived["monthly_actual"]) + _money(failed["monthly_actual"]) + _money(adjustments["monthly_actual"])
        hourly_actual = _money(row["hourly_actual"]) + _money(archived["hourly_actual"]) + _money(failed["hourly_actual"]) + _money(adjustments["hourly_actual"])
        active_reserved = _money(row["active_reserved"])
        # Historical negative adjustments remove unsupported "actual" labels,
        # but their absolute value remains held against every applicable cap.
        # This keeps the ledger truthful and the budget conservative.
        daily_unverified = _money(adjustments["daily_unverified"])
        monthly_unverified = _money(adjustments["monthly_unverified"])
        hourly_unverified = _money(adjustments["hourly_unverified"])
        daily_uncertainty = _money(uncertainty["daily_hold"])
        monthly_uncertainty = _money(uncertainty["monthly_hold"])
        hourly_uncertainty = _money(uncertainty["hourly_hold"])
        daily = daily_actual + daily_unverified + active_reserved
        monthly = monthly_actual + monthly_unverified + active_reserved
        hourly = hourly_actual + hourly_unverified + active_reserved
        daily += daily_uncertainty
        monthly += monthly_uncertainty
        hourly += hourly_uncertainty
        daily_cap = _money(settings.daily_cap_usd)
        monthly_cap = _money(settings.monthly_cap_usd)
        hourly_cap = _money(settings.hourly_cap_usd)
        ratio = Decimal(str(settings.warning_ratio))
        return {
            "active_reserved_usd": float(active_reserved),
            "hourly_used_and_reserved_usd": float(hourly),
            "daily_used_and_reserved_usd": float(daily),
            "monthly_used_and_reserved_usd": float(monthly),
            "hourly_actual_usd": float(hourly_actual),
            "daily_actual_usd": float(daily_actual),
            "monthly_actual_usd": float(monthly_actual),
            "hourly_unverified_legacy_usd": float(hourly_unverified),
            "daily_unverified_legacy_usd": float(daily_unverified),
            "monthly_unverified_legacy_usd": float(monthly_unverified),
            "hourly_uncertainty_hold_usd": float(hourly_uncertainty),
            "daily_uncertainty_hold_usd": float(daily_uncertainty),
            "monthly_uncertainty_hold_usd": float(monthly_uncertainty),
            "all_time_uncertainty_hold_usd": float(
                _money(uncertainty["all_hold"])
            ),
            "uncertainty_hold_count": int(uncertainty["hold_count"] or 0),
            "unresolved_uncertainty_count": unresolved_uncertainty,
            "budget_state": (
                "unknown"
                if unresolved_uncertainty
                else "conservative_unverified"
                if int(uncertainty["hold_count"] or 0)
                else "confirmed"
            ),
            "hourly_cap_usd": float(hourly_cap),
            "daily_cap_usd": float(daily_cap),
            "monthly_cap_usd": float(monthly_cap),
            "available_hourly_usd": float(max(Decimal(0), hourly_cap - hourly)),
            "available_daily_usd": float(max(Decimal(0), daily_cap - daily)),
            "available_monthly_usd": float(max(Decimal(0), monthly_cap - monthly)),
            "paid_reviews_last_hour": int(row["paid_reviews_hour"] or 0) + int(archived["paid_reviews_hour"] or 0) + int(failed["paid_reviews_hour"] or 0),
            "max_paid_reviews_per_hour": settings.max_paid_reviews_per_hour,
            "warning_ratio": float(ratio),
            "warning": hourly >= hourly_cap * ratio or daily >= daily_cap * ratio or monthly >= monthly_cap * ratio,
            "hard_cap_reached": hourly >= hourly_cap or daily >= daily_cap or monthly >= monthly_cap,
            "updated_at": max(str(latest or ""), str(archived["last_cost_at"] or ""), str(failed["last_cost_at"] or ""), str(adjustments["last_adjustment_at"] or ""), str(uncertainty["last_hold_at"] or "")) or None,
        }

    def _set_stop_reason(
        self,
        conn: sqlite3.Connection,
        reason: str | None,
        *,
        details: Mapping[str, Any] | None = None,
        at: datetime | None = None,
    ) -> None:
        stamp = at or self._now()
        previous = conn.execute(
            "SELECT stop_reason,stop_details_json FROM sheet_vitrina_v1_wb_autoanswers_runtime_state WHERE singleton=1"
        ).fetchone()
        old = previous["stop_reason"] if previous else None
        if old in BUDGET_STOP_REASONS or reason in BUDGET_STOP_REASONS:
            saved = json.loads(previous["stop_details_json"] or "{}") if previous else {}
            since = parse_timestamp(saved.get("waiting_since"))
            if old in BUDGET_STOP_REASONS and old != reason and since:
                self._audit(conn, aggregate_type="runtime", aggregate_id="1", event_type="budget_wait_ended",
                            actor_type="worker", actor_id="scheduler", at=stamp,
                            details={"reason": old, "waiting_since": iso_utc(since),
                                     "seconds": max(0, int((stamp - since).total_seconds()))})
            if reason in BUDGET_STOP_REASONS:
                start = since if old == reason and since else stamp
                details = {**(details or {}), "waiting_since": iso_utc(start)}
                if start == stamp and (reason != old or not since):
                    self._audit(conn, aggregate_type="runtime", aggregate_id="1", event_type="budget_wait_started",
                                actor_type="worker", actor_id="scheduler", at=stamp, details={"reason": reason, **details})
        conn.execute(
            """
            UPDATE sheet_vitrina_v1_wb_autoanswers_runtime_state
            SET stop_reason=?, stop_details_json=?, updated_at=? WHERE singleton=1
            """,
            (_clean_text(reason) or None, canonical_json(dict(details or {})), iso_utc(stamp)),
        )

    def reconcile_stale_reservations(self) -> int:
        """Release reservations that no longer protect an actively leased call."""

        now = self._now()
        with self.transaction() as conn:
            uncertain = int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations AS r
                    WHERE r.status='reserved' AND r.provider_call_started_at IS NOT NULL AND (
                        r.expires_at IS NULL OR r.expires_at<=? OR NOT EXISTS(
                            SELECT 1 FROM sheet_vitrina_v1_wb_autoanswer_jobs j
                            WHERE j.processing_key=r.processing_key AND j.state=?
                              AND j.lease_until IS NOT NULL AND j.lease_until>?
                        )
                    )
                    """,
                    (iso_utc(now), STATE_PROCESSING, iso_utc(now)),
                ).fetchone()[0]
            )
            cursor = conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations AS r
                SET reserved_usd=0, status='released', released_reason='stale_or_orphaned',
                    expires_at=NULL, updated_at=?
                WHERE r.status='reserved' AND (
                    r.expires_at IS NULL OR r.expires_at<=? OR NOT EXISTS(
                        SELECT 1 FROM sheet_vitrina_v1_wb_autoanswer_jobs j
                        WHERE j.processing_key=r.processing_key AND j.state=?
                          AND j.lease_until IS NOT NULL AND j.lease_until>?
                    )
                )
                """,
                (iso_utc(now), iso_utc(now), STATE_PROCESSING, iso_utc(now)),
            )
            released = int(cursor.rowcount or 0)
            if uncertain:
                # The monetary outcome of a process that lost its lease is not
                # provable from local state.  Release the capacity hold as
                # required, but latch paid processing closed until an operator
                # reconciles provider usage.
                self._set_stop_reason(
                    conn,
                    "budget_state_unknown",
                    details={
                        "released_stale_reservations": released,
                        "provider_started_reservations": uncertain,
                    },
                    at=now,
                )
            return released

    def _reserve_budget(
        self,
        conn: sqlite3.Connection,
        *,
        key: str,
        settings: AutoanswersSettings,
        at: datetime,
        expires_at: datetime,
        transition_run_id: str | None,
    ) -> str | None:
        existing = conn.execute(
            "SELECT status FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations WHERE processing_key=?",
            (key,),
        ).fetchone()
        if existing is not None and str(existing["status"]) != "released":
            return None
        day, month = self._period_bounds(at)
        hour_start = iso_utc(at - timedelta(hours=1))
        totals = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN substr(COALESCE(settled_at,updated_at),1,10)=? THEN actual_cost_usd ELSE 0 END),0) + COALESCE(SUM(CASE WHEN status='reserved' THEN reserved_usd ELSE 0 END),0) AS daily_total,
                COALESCE(SUM(CASE WHEN substr(COALESCE(settled_at,updated_at),1,7)=? THEN actual_cost_usd ELSE 0 END),0) + COALESCE(SUM(CASE WHEN status='reserved' THEN reserved_usd ELSE 0 END),0) AS monthly_total,
                COALESCE(SUM(CASE WHEN COALESCE(settled_at,updated_at)>=? THEN actual_cost_usd ELSE 0 END),0) + COALESCE(SUM(CASE WHEN status='reserved' THEN reserved_usd ELSE 0 END),0) AS hourly_total,
                COALESCE(SUM(CASE WHEN status='settled' AND CAST(actual_cost_usd AS REAL)>0 AND COALESCE(settled_at,updated_at)>=? THEN 1 ELSE 0 END),0) AS paid_reviews_hour
            FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations
            """,
            (day, month, hour_start, hour_start),
        ).fetchone()
        archived = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN substr(incurred_at,1,10)=? THEN actual_cost_usd ELSE 0 END),0) AS daily_total,
                COALESCE(SUM(CASE WHEN substr(incurred_at,1,7)=? THEN actual_cost_usd ELSE 0 END),0) AS monthly_total,
                COALESCE(SUM(CASE WHEN incurred_at>=? THEN actual_cost_usd ELSE 0 END),0) AS hourly_total,
                COALESCE(SUM(CASE WHEN incurred_at>=? AND CAST(actual_cost_usd AS REAL)>0 THEN 1 ELSE 0 END),0) AS paid_reviews_hour
            FROM sheet_vitrina_v1_wb_autoanswers_cost_events
            """,
            (day, month, hour_start, hour_start),
        ).fetchone()
        failed = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN substr(incurred_at,1,10)=? THEN actual_cost_usd ELSE 0 END),0) AS daily_total,
                COALESCE(SUM(CASE WHEN substr(incurred_at,1,7)=? THEN actual_cost_usd ELSE 0 END),0) AS monthly_total,
                COALESCE(SUM(CASE WHEN incurred_at>=? THEN actual_cost_usd ELSE 0 END),0) AS hourly_total,
                COALESCE(SUM(CASE WHEN incurred_at>=? AND CAST(actual_cost_usd AS REAL)>0 THEN 1 ELSE 0 END),0) AS paid_reviews_hour
            FROM sheet_vitrina_v1_wb_autoanswers_failed_cost_events
            """,
            (day, month, hour_start, hour_start),
        ).fetchone()
        adjustments = conn.execute(
            """
            SELECT COALESCE(SUM(CASE WHEN substr(effective_at,1,10)=? THEN amount_usd ELSE 0 END),0) AS daily_total,
                   COALESCE(SUM(CASE WHEN substr(effective_at,1,7)=? THEN amount_usd ELSE 0 END),0) AS monthly_total,
                   COALESCE(SUM(CASE WHEN effective_at>=? THEN amount_usd ELSE 0 END),0) AS hourly_total,
                   COALESCE(SUM(CASE WHEN substr(effective_at,1,10)=? AND CAST(amount_usd AS REAL)<0 THEN -CAST(amount_usd AS REAL) ELSE 0 END),0) AS daily_unverified,
                   COALESCE(SUM(CASE WHEN substr(effective_at,1,7)=? AND CAST(amount_usd AS REAL)<0 THEN -CAST(amount_usd AS REAL) ELSE 0 END),0) AS monthly_unverified,
                   COALESCE(SUM(CASE WHEN effective_at>=? AND CAST(amount_usd AS REAL)<0 THEN -CAST(amount_usd AS REAL) ELSE 0 END),0) AS hourly_unverified
            FROM sheet_vitrina_v1_wb_autoanswers_budget_adjustments
            """,
            (day, month, hour_start, day, month, hour_start),
        ).fetchone()
        uncertainty = conn.execute(
            """
            WITH uncertainty_rows AS (
                SELECT upper_bound_usd,effective_at
                FROM sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds
                UNION ALL
                SELECT upper_bound_usd,effective_at
                FROM sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts
            )
            SELECT
                COALESCE(SUM(CASE WHEN substr(effective_at,1,10)=? THEN upper_bound_usd ELSE 0 END),0) AS daily_total,
                COALESCE(SUM(CASE WHEN substr(effective_at,1,7)=? THEN upper_bound_usd ELSE 0 END),0) AS monthly_total,
                COALESCE(SUM(CASE WHEN effective_at>=? THEN upper_bound_usd ELSE 0 END),0) AS hourly_total
            FROM uncertainty_rows
            """,
            (day, month, hour_start),
        ).fetchone()
        reservation = _money(settings.max_reservation_per_review_usd)
        hourly_total = _money(totals["hourly_total"]) + _money(archived["hourly_total"]) + _money(failed["hourly_total"]) + _money(adjustments["hourly_total"]) + _money(adjustments["hourly_unverified"]) + _money(uncertainty["hourly_total"])
        daily_total = _money(totals["daily_total"]) + _money(archived["daily_total"]) + _money(failed["daily_total"]) + _money(adjustments["daily_total"]) + _money(adjustments["daily_unverified"]) + _money(uncertainty["daily_total"])
        monthly_total = _money(totals["monthly_total"]) + _money(archived["monthly_total"]) + _money(failed["monthly_total"]) + _money(adjustments["monthly_total"]) + _money(adjustments["monthly_unverified"]) + _money(uncertainty["monthly_total"])
        for reason, spent, cap in (
            ("hourly_budget_reached", hourly_total, settings.hourly_cap_usd),
            ("daily_budget_reached", daily_total, settings.daily_cap_usd),
            ("monthly_budget_reached", monthly_total, settings.monthly_cap_usd),
        ):
            if spent + reservation > _money(cap):
                self._set_stop_reason(conn, reason, at=at, details={
                    "required_reservation_usd": float(reservation),
                    "available_usd": float(max(Decimal(0), _money(cap) - spent)),
                })
                return reason
        paid_reviews_hour = int(totals["paid_reviews_hour"] or 0) + int(archived["paid_reviews_hour"] or 0) + int(failed["paid_reviews_hour"] or 0)
        if paid_reviews_hour >= settings.max_paid_reviews_per_hour:
            self._set_stop_reason(conn, "paid_reviews_hourly_limit", at=at)
            return "paid_reviews_hourly_limit"
        if transition_run_id:
            sweep = conn.execute(
                "SELECT run_max_usd,run_max_paid_reviews FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps WHERE transition_run_id=?",
                (transition_run_id,),
            ).fetchone()
            if sweep is None or (sweep["run_max_usd"] is None and sweep["run_max_paid_reviews"] is None):
                self._set_stop_reason(conn, "run_cap_missing", at=at)
                return "run_cap_missing"
            run = conn.execute(
                """
                SELECT COALESCE(SUM(CAST(r.actual_cost_usd AS REAL)),0) AS actual,
                       COALESCE(SUM(CASE WHEN r.status='reserved' THEN CAST(r.reserved_usd AS REAL) ELSE 0 END),0) AS reserved,
                       COALESCE(SUM(CASE WHEN r.status='settled' AND CAST(r.actual_cost_usd AS REAL)>0 THEN 1 ELSE 0 END),0) AS paid
                FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations r
                WHERE r.transition_run_id=?
                """,
                (transition_run_id,),
            ).fetchone()
            failed_run = conn.execute(
                """
                SELECT COALESCE(SUM(CAST(actual_cost_usd AS REAL)),0) AS actual,
                       COALESCE(SUM(CASE WHEN CAST(actual_cost_usd AS REAL)>0 THEN 1 ELSE 0 END),0) AS paid
                FROM sheet_vitrina_v1_wb_autoanswers_failed_cost_events
                WHERE transition_run_id=?
                """,
                (transition_run_id,),
            ).fetchone()
            uncertain_run = _money(
                conn.execute(
                    """
                    SELECT
                        (SELECT COALESCE(SUM(upper_bound_usd),0)
                         FROM sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds
                         WHERE transition_run_id=?)
                        +
                        (SELECT COALESCE(SUM(upper_bound_usd),0)
                         FROM sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts
                         WHERE transition_run_id=?)
                    """,
                    (transition_run_id, transition_run_id),
                ).fetchone()[0]
            )
            if sweep["run_max_usd"] is not None and _money(run["actual"]) + _money(failed_run["actual"]) + _money(run["reserved"]) + uncertain_run + reservation > _money(sweep["run_max_usd"]):
                self._set_stop_reason(conn, "run_budget_reached", details={"transition_run_id": transition_run_id}, at=at)
                return "run_budget_reached"
            if sweep["run_max_paid_reviews"] is not None and int(run["paid"] or 0) + int(failed_run["paid"] or 0) >= int(sweep["run_max_paid_reviews"]):
                self._set_stop_reason(conn, "run_review_limit_reached", details={"transition_run_id": transition_run_id}, at=at)
                return "run_review_limit_reached"
        if existing is None:
            conn.execute(
                """
                INSERT INTO sheet_vitrina_v1_wb_autoanswers_budget_reservations(
                    processing_key, reserved_usd, actual_cost_usd, status,
                    transition_run_id, expires_at, provider_call_started_at, released_reason, settled_at,
                    created_at, updated_at
                ) VALUES(?,?,0,'reserved',?,?,NULL,NULL,NULL,?,?)
                """,
                (key, str(reservation), transition_run_id, iso_utc(expires_at), iso_utc(at), iso_utc(at)),
            )
        else:
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations
                SET reserved_usd=?, actual_cost_usd=0, status='reserved', transition_run_id=?,
                    expires_at=?, provider_call_started_at=NULL, released_reason=NULL,
                    settled_at=NULL, created_at=?, updated_at=?
                WHERE processing_key=?
                """,
                (str(reservation), transition_run_id, iso_utc(expires_at), iso_utc(at), iso_utc(at), key),
            )
        return None

    @staticmethod
    def _automatic_content_pending_count(
        conn: sqlite3.Connection,
        *,
        transition_run_id: str | None,
        policy_epoch: int,
        target_mode: str,
    ) -> int:
        """Count scoped content reviews for which automation still has a next step."""

        run_id = _clean_text(transition_run_id)
        if not run_id:
            return 0
        generated_clause = " OR j.state='generated'" if target_mode != MODE_DRAFT_ONLY else ""
        return int(
            conn.execute(
                f"""
                WITH active_members AS (
                    SELECT
                        rs.feedback_id,
                        rs.content_version_at_preview AS content_version,
                        rs.content_version_hash_at_preview AS content_version_hash
                    FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_scope rs
                    WHERE rs.sweep_id=?
                    UNION
                    SELECT
                        ra.feedback_id,
                        ra.content_version,
                        ra.content_version_hash
                    FROM sheet_vitrina_v1_wb_autoanswers_rolling_admissions ra
                    WHERE ra.transition_run_id=?
                )
                SELECT COUNT(*)
                FROM active_members m
                JOIN sheet_vitrina_v1_wb_feedbacks f
                  ON f.feedback_id=m.feedback_id
                 AND f.content_version=m.content_version
                 AND f.content_version_hash=m.content_version_hash
                LEFT JOIN sheet_vitrina_v1_wb_autoanswer_jobs j
                  ON j.feedback_id=f.feedback_id
                 AND j.content_version=f.content_version
                 AND j.bundle_version=?
                LEFT JOIN sheet_vitrina_v1_wb_publication_jobs p
                  ON p.processing_key=j.processing_key
                WHERE f.content_classification=?
                  AND COALESCE(f.answer_text,'')=''
                  AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                  AND (
                    j.processing_key IS NULL
                    OR (
                      (
                        COALESCE(j.regeneration_required,0)=1
                        OR COALESCE(j.media_uncertain,0)=1
                      )
                      AND COALESCE(j.policy_epoch,-1)<>?
                      AND j.state NOT IN ('terminal_error','skipped','published')
                      AND p.publication_key IS NULL
                    )
                    OR (
                      COALESCE(j.policy_epoch,-1)<>?
                      AND j.state NOT IN ('needs_review','terminal_error','skipped','published')
                    )
                    OR j.state IN ('queued','processing','retryable_error','approved','publishing','publish_pending_readback')
                    {generated_clause}
                    OR p.state IN ('approved','publishing','publish_pending_readback')
                    OR (p.state='retryable_error' AND p.retry_stage='readback')
                  )
                """,
                (
                    run_id,
                    run_id,
                    PROMPT_BUNDLE_VERSION,
                    CONTENT_CLASS_CONTENT_BEARING,
                    int(policy_epoch),
                    int(policy_epoch),
                ),
            ).fetchone()[0]
        )

    @staticmethod
    def _automatic_priority_bucket(
        conn: sqlite3.Connection,
        *,
        transition_run_id: str | None,
        policy_epoch: int,
        target_mode: str,
    ) -> int | None:
        """Return the literal next automatic bucket across every pipeline stage."""

        run_id = _clean_text(transition_run_id)
        if not run_id:
            return None
        generated_clause = " OR j.state='generated'" if target_mode != MODE_DRAFT_ONLY else ""
        row = conn.execute(
            f"""
            WITH active_members AS (
                SELECT
                    rs.feedback_id,
                    rs.content_version_at_preview AS content_version,
                    rs.content_version_hash_at_preview AS content_version_hash
                FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_scope rs
                WHERE rs.sweep_id=?
                UNION
                SELECT
                    ra.feedback_id,
                    ra.content_version,
                    ra.content_version_hash
                FROM sheet_vitrina_v1_wb_autoanswers_rolling_admissions ra
                WHERE ra.transition_run_id=?
            )
            SELECT MIN(
                CASE f.content_classification
                    WHEN ? THEN
                        CASE WHEN f.rating BETWEEN 1 AND 5
                             THEN f.rating ELSE ? END
                    WHEN ? THEN ?
                    ELSE ?
                END
            ) AS priority_bucket
            FROM active_members m
            JOIN sheet_vitrina_v1_wb_feedbacks f
              ON f.feedback_id=m.feedback_id
             AND f.content_version=m.content_version
             AND f.content_version_hash=m.content_version_hash
            LEFT JOIN sheet_vitrina_v1_wb_autoanswer_jobs j
              ON j.feedback_id=f.feedback_id
             AND j.content_version=f.content_version
             AND j.bundle_version=?
            LEFT JOIN sheet_vitrina_v1_wb_publication_jobs p
              ON p.processing_key=j.processing_key
            WHERE COALESCE(f.answer_text,'')=''
              AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
              AND (
                j.processing_key IS NULL
                OR (
                  (
                    COALESCE(j.regeneration_required,0)=1
                    OR COALESCE(j.media_uncertain,0)=1
                  )
                  AND COALESCE(j.policy_epoch,-1)<>?
                  AND j.state NOT IN ('terminal_error','skipped','published')
                  AND p.publication_key IS NULL
                )
                OR (
                    COALESCE(j.policy_epoch,-1)<>?
                    AND j.state NOT IN ('needs_review','terminal_error','skipped','published')
                )
                OR j.state IN (
                    'queued','processing','retryable_error','approved',
                    'publishing','publish_pending_readback'
                )
                {generated_clause}
                OR p.state IN ('approved','publishing','publish_pending_readback')
                OR (p.state='retryable_error' AND p.retry_stage='readback')
              )
            """,
            (
                run_id,
                run_id,
                CONTENT_CLASS_CONTENT_BEARING,
                AUTOMATIC_PRIORITY_INDETERMINATE,
                CONTENT_CLASS_INDETERMINATE,
                AUTOMATIC_PRIORITY_INDETERMINATE,
                AUTOMATIC_PRIORITY_RATING_ONLY,
                PROMPT_BUNDLE_VERSION,
                int(policy_epoch),
                int(policy_epoch),
            ),
        ).fetchone()
        if row is None or row["priority_bucket"] is None:
            return None
        return int(row["priority_bucket"])

    def claim_processing_job(self, *, worker_id: str, lease_seconds: int = PROCESSING_LEASE_SECONDS) -> dict[str, Any] | None:
        claim = self._claim_processing_job(worker_id=worker_id, lease_seconds=lease_seconds, free_only=False)
        if isinstance(claim, str) and claim in BUDGET_STOP_REASONS:
            # A second selection is strictly local and cannot reserve funds.
            # Recheck the mode, leases and gates under a new transaction.
            claim = self._claim_processing_job(worker_id=worker_id, lease_seconds=lease_seconds, free_only=True)
        return claim if isinstance(claim, dict) else None

    def _claim_processing_job(self, *, worker_id: str, lease_seconds: int, free_only: bool) -> dict[str, Any] | str | None:
        settings = self.assert_effective_on(operation="AI processing")
        now = self._now()
        provider_pause = self.provider_pause_status()
        lease_until = now + timedelta(seconds=max(1, int(lease_seconds)))
        with self.transaction() as conn:
            uncertain = int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations AS r
                    WHERE r.status='reserved' AND r.provider_call_started_at IS NOT NULL AND (
                        r.expires_at IS NULL OR r.expires_at<=? OR NOT EXISTS(
                            SELECT 1 FROM sheet_vitrina_v1_wb_autoanswer_jobs j
                            WHERE j.processing_key=r.processing_key AND j.state=?
                              AND j.lease_until IS NOT NULL AND j.lease_until>?
                        )
                    )
                    """,
                    (iso_utc(now), STATE_PROCESSING, iso_utc(now)),
                ).fetchone()[0]
            )
            released = int(conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations AS r
                SET reserved_usd=0, status='released', released_reason='stale_or_orphaned',
                    expires_at=NULL, updated_at=?
                WHERE r.status='reserved' AND (
                    r.expires_at IS NULL OR r.expires_at<=? OR NOT EXISTS(
                        SELECT 1 FROM sheet_vitrina_v1_wb_autoanswer_jobs j
                        WHERE j.processing_key=r.processing_key AND j.state=?
                          AND j.lease_until IS NOT NULL AND j.lease_until>?
                    )
                )
                """,
                (iso_utc(now), iso_utc(now), STATE_PROCESSING, iso_utc(now)),
            ).rowcount or 0)
            if uncertain:
                self._set_stop_reason(
                    conn,
                    "budget_state_unknown",
                    details={
                        "released_stale_reservations": released,
                        "provider_started_reservations": uncertain,
                    },
                    at=now,
                )
            if self._has_unquantified_orphan_boundary(conn, now):
                self._set_stop_reason(conn, "budget_state_unknown", details={"orphan_boundary_unquantified": True}, at=now)
            runtime = conn.execute(
                "SELECT stop_reason FROM sheet_vitrina_v1_wb_autoanswers_runtime_state WHERE singleton=1"
            ).fetchone()
            paid_blocked = runtime is not None and str(runtime["stop_reason"] or "") in {
                "budget_state_unknown",
                "openai_quota_exhausted",
            }
            # New quota failures use a durable cooldown and one bounded probe.
            # Historical quota latches require a proved success or ON epoch
            # before recovery clears them; no speculative paid replay.
            if runtime and str(runtime["stop_reason"] or "") == "openai_quota_exhausted" and provider_pause.get("until") and not provider_pause["active"]:
                paid_blocked = False
            paid_blocked = free_only or paid_blocked or bool(provider_pause["active"])
            active_paid = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswer_jobs
                    WHERE state=? AND lease_until>? AND processing_kind=?
                    """,
                    (STATE_PROCESSING, iso_utc(now), PROCESSING_KIND_FROZEN_AI),
                ).fetchone()[0]
            )
            effective_concurrency = min(
                settings.global_paid_review_concurrency,
                settings.max_inflight_role_calls,
            )
            if active_paid >= effective_concurrency:
                self._set_stop_reason(conn, "concurrency_limit", at=now)
                paid_blocked = True
            # Retain stale jobs as review evidence, but remove them from every
            # automatic claim path before applying content priority.  Joining
            # claims to the current content version alone would make these
            # rows invisible without recording why they stopped.
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswer_jobs AS j
                SET state=?, last_error_code='stale_content_version', updated_at=?
                WHERE j.policy_epoch=?
                  AND j.state IN (?,?,?)
                  AND (j.state<>? OR j.lease_until IS NULL OR j.lease_until<=?)
                  AND EXISTS(
                    SELECT 1 FROM sheet_vitrina_v1_wb_feedbacks f
                    WHERE f.feedback_id=j.feedback_id
                      AND (
                        f.content_version<>j.content_version OR
                        f.content_version_hash<>j.content_version_hash
                      )
                  )
                """,
                (
                    STATE_NEEDS_REVIEW,
                    iso_utc(now),
                    settings.policy_epoch,
                    STATE_QUEUED,
                    STATE_PROCESSING,
                    STATE_RETRYABLE_ERROR,
                    STATE_PROCESSING,
                    iso_utc(now),
                ),
            )
            sweep = conn.execute(
                "SELECT sweep_id,transition_run_id,target_mode FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps WHERE policy_epoch=? ORDER BY created_at DESC LIMIT 1",
                (settings.policy_epoch,),
            ).fetchone()
            active_run_id = (
                str(sweep["transition_run_id"] or sweep["sweep_id"])
                if sweep is not None
                else ""
            )
            priority_bucket = self._automatic_priority_bucket(
                conn,
                transition_run_id=active_run_id or None,
                policy_epoch=settings.policy_epoch,
                target_mode=(str(sweep["target_mode"]) if sweep is not None else settings.mode),
            )
            row = conn.execute(
                f"""
                SELECT j.* FROM sheet_vitrina_v1_wb_autoanswer_jobs j
                JOIN sheet_vitrina_v1_wb_feedbacks f
                  ON f.feedback_id=j.feedback_id AND f.content_version=j.content_version
                WHERE (
                    (j.state=? AND j.available_at<=?) OR
                    (j.state=? AND j.lease_until IS NOT NULL AND j.lease_until<=?) OR
                    (j.state=? AND j.retry_stage='processing' AND j.available_at<=?)
                )
                  AND j.policy_epoch=?
                  AND (?=0 OR j.processing_kind<>?)
                  AND COALESCE(f.answer_text,'')=''
                  AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                  AND (? <> ? OR j.trigger_source='manual_generate')
                  AND (j.trigger_source='manual_generate' OR ?='' OR j.transition_run_id=?)
                  AND (
                    j.trigger_source='manual_generate'
                    OR j.attempts>0
                    OR {OVERDUE_SQL}
                    OR ?=''
                    OR ?=1
                    OR (
                        CASE f.content_classification
                          WHEN ? THEN CASE WHEN f.rating BETWEEN 1 AND 5
                                           THEN f.rating ELSE ? END
                          WHEN ? THEN ?
                          ELSE ?
                        END
                    )=?
                  )
                ORDER BY {_automatic_priority_order_sql(
                    manual_predicate="j.trigger_source='manual_generate'",
                )}
                LIMIT 1
                """,
                (
                    STATE_QUEUED,
                    iso_utc(now),
                    STATE_PROCESSING,
                    iso_utc(now),
                    STATE_RETRYABLE_ERROR,
                    iso_utc(now),
                    settings.policy_epoch,
                    int(paid_blocked),
                    PROCESSING_KIND_FROZEN_AI,
                    settings.mode,
                    MODE_MANUAL,
                    active_run_id,
                    active_run_id,
                    iso_utc(now - QUEUE_PROMOTION),
                    active_run_id,
                    int(paid_blocked),
                    CONTENT_CLASS_CONTENT_BEARING,
                    AUTOMATIC_PRIORITY_INDETERMINATE,
                    CONTENT_CLASS_INDETERMINATE,
                    AUTOMATIC_PRIORITY_INDETERMINATE,
                    AUTOMATIC_PRIORITY_RATING_ONLY,
                    priority_bucket,
                    iso_utc(now - QUEUE_PROMOTION),
                ),
            ).fetchone()
            if row is None:
                active_cursor_row = conn.execute(
                    """
                    SELECT cursor_json
                    FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps
                    WHERE policy_epoch=?
                      AND state IN ('queued','processing','retryable_error')
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (settings.policy_epoch,),
                ).fetchone()
                reconciliation_cursor = (
                    json.loads(str(active_cursor_row["cursor_json"] or "{}"))
                    if active_cursor_row is not None
                    else {}
                )
                no_job_reason = (
                    "manual_pause"
                    if settings.mode == MODE_MANUAL
                    else "reconciliation_in_progress"
                    if int(reconciliation_cursor.get("reconciliation_remaining") or 0) > 0
                    else "priority_wait"
                    if priority_bucket is not None
                    else "no_eligible_jobs"
                )
                if not paid_blocked:
                    self._set_stop_reason(conn, no_job_reason, at=now)
                return None
            if int(row["enable_epoch"]) != settings.enable_epoch:
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                    SET state=?, last_error_code='enable_epoch_stale', updated_at=?
                    WHERE processing_key=?
                    """,
                    (STATE_NEEDS_REVIEW, iso_utc(now), row["processing_key"]),
                )
                return None
            if int(row["policy_epoch"] or 0) != settings.policy_epoch:
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                    SET state=?, last_error_code='policy_epoch_stale', updated_at=?
                    WHERE processing_key=?
                    """,
                    (STATE_NEEDS_REVIEW, iso_utc(now), row["processing_key"]),
                )
                return None
            feedback = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                (row["feedback_id"],),
            ).fetchone()
            if feedback is None or int(feedback["content_version"]) != int(row["content_version"]):
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?, last_error_code='stale_content_version', updated_at=? WHERE processing_key=?",
                    (STATE_NEEDS_REVIEW, iso_utc(now), row["processing_key"]),
                )
                return None
            if _feedback_row_officially_resolved(feedback):
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?, last_error_code='external_answer_present', updated_at=? WHERE processing_key=?",
                    (STATE_NEEDS_REVIEW, iso_utc(now), row["processing_key"]),
                )
                return None
            if self._has_unconfirmed_write(conn, row["feedback_id"]):
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?, last_error_code='publication_already_started', "
                    "lease_owner=NULL, lease_until=NULL, updated_at=? WHERE processing_key=?",
                    (STATE_NEEDS_REVIEW, iso_utc(now), row["processing_key"]),
                )
                return None
            if followups.has_child(conn, feedback):
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?, last_error_code=?, "
                    "lease_owner=NULL, lease_until=NULL, updated_at=? WHERE processing_key=?",
                    (STATE_SKIPPED, followups.SUPERSEDED, iso_utc(now), row["processing_key"]),
                )
                return None
            try:
                parent_id = followups.parent_id(conn, feedback)
            except followups.FollowupError as exc:
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?, last_error_code=?, "
                    "lease_owner=NULL, lease_until=NULL, updated_at=? WHERE processing_key=?",
                    (STATE_NEEDS_REVIEW, exc.code, iso_utc(now), row["processing_key"]),
                )
                return None
            if parent_id and row["processing_kind"] in {PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE, PROCESSING_KIND_INSTALLATION_RETURN}:
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?, last_error_code=?, "
                    "lease_owner=NULL, lease_until=NULL, updated_at=? WHERE processing_key=?",
                    (STATE_NEEDS_REVIEW, followups.STALE, iso_utc(now), row["processing_key"]),
                )
                return None
            # Last free choice for never-started automatic jobs materialized by
            # older releases/backlog recovery. Never reinterpret a paid or unknown attempt.
            if (
                str(row["processing_kind"]) == PROCESSING_KIND_FROZEN_AI
                and str(row["state"]) == STATE_QUEUED
                and settings.mode != MODE_MANUAL
                and str(row["trigger_source"]) != "manual_generate"
                and not row["manual_started"] and not row["manual_reply"]
                and not row["manual_edit_revision"]
                and int(row["attempts"]) == 0 and not row["started_at"]
                and not row["lease_owner"] and not row["lease_until"]
                and not row["final_reply"] and not row["final_route"]
                and str(row["result_json"] or "") in {"", "{}"}
                and not row["media_uncertain"] and not row["regeneration_required"]
                and _money(row["actual_cost_usd"]) == 0
                and row["content_version_hash"] == feedback["content_version_hash"]
                and row["policy_version"] == settings.policy_version == DEFAULT_POLICY_VERSION
                and (positive := self._simple_positive_template(conn, feedback)) is not None
                and not conn.execute(
                    "SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations WHERE processing_key=?",
                    (row["processing_key"],),
                ).fetchone()
                and not conn.execute(
                    "SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_cost_events WHERE processing_key=? UNION ALL "
                    "SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_failed_cost_events WHERE processing_key=?",
                    (row["processing_key"], row["processing_key"]),
                ).fetchone()
                and not conn.execute(
                    "SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_audit_events WHERE aggregate_id=? "
                    "AND event_type IN ('processing_claimed','provider_call_boundary_entered','frozen_node_event') LIMIT 1",
                    (row["processing_key"],),
                ).fetchone()
            ):
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET processing_kind=?,result_json=? WHERE processing_key=?",
                    (PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE,
                     canonical_json({"pipeline_result": {"server_policy_contract": SIMPLE_POSITIVE_CONTRACT}}),
                     row["processing_key"]),
                )
                self._audit(
                    conn, aggregate_type="processing_job", aggregate_id=str(row["processing_key"]),
                    event_type="simple_positive_selected_before_reservation", actor_type="deterministic_policy",
                    actor_id=DEFAULT_POLICY_VERSION, at=now,
                    details={"previous_processing_kind": PROCESSING_KIND_FROZEN_AI,
                             "signature": positive["signature"], "model_calls": 0, "reservation_created": False},
                )
                row = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                                   (row["processing_key"],)).fetchone()
            if str(row["processing_kind"] or PROCESSING_KIND_FROZEN_AI) == PROCESSING_KIND_FROZEN_AI:
                budget_stop = self._reserve_budget(
                    conn,
                    key=str(row["processing_key"]),
                    settings=settings,
                    at=now,
                    expires_at=lease_until,
                    transition_run_id=str(row["transition_run_id"]) if row["transition_run_id"] else None,
                )
                if budget_stop:
                    return budget_stop
            previous = str(row["state"])
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                SET state=?, lease_owner=?, lease_until=?, attempts=attempts+1,
                    started_at=COALESCE(started_at,?), updated_at=?, retry_stage=NULL
                WHERE processing_key=?
                """,
                (
                    STATE_PROCESSING,
                    _clean_text(worker_id),
                    iso_utc(lease_until),
                    iso_utc(now),
                    iso_utc(now),
                    row["processing_key"],
                ),
            )
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=str(row["processing_key"]),
                event_type="processing_claimed",
                actor_type="worker",
                actor_id=_clean_text(worker_id),
                details={
                    "lease_until": iso_utc(lease_until),
                    "processing_kind": str(row["processing_kind"] or PROCESSING_KIND_FROZEN_AI),
                    "transition_run_id": row["transition_run_id"],
                },
                at=now,
                previous_state=previous,
                next_state=STATE_PROCESSING,
            )
            claimed = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (row["processing_key"],),
            ).fetchone()
            if not paid_blocked:
                self._set_stop_reason(conn, None, at=now)
            return {
                "parent_feedback_id": parent_id,
                **dict(claimed), "role_budget_usd": float(settings.max_reservation_per_review_usd),
                "requires_draft_approval": self._requires_draft_approval(conn, claimed["processing_key"]),
            }

    def provider_pause_status(self) -> dict[str, Any]:
        saved = self.sync_cursor("wb_autoanswers_provider_pause")
        value = dict((saved or {}).get("cursor") or {})
        until = parse_timestamp(value.get("until"))
        return {**value, "active": bool(until and until > self._now())}

    @staticmethod
    def _has_unconfirmed_write(conn: sqlite3.Connection, feedback_id: str) -> bool:
        # WB accepts an answer for a feedback ID. A buyer edit changes the
        # semantic version, but cannot establish that an earlier POST failed.
        return conn.execute(
            """SELECT 1 FROM sheet_vitrina_v1_wb_publication_jobs
               WHERE feedback_id=? AND state<>'published'
                 AND (write_started_at IS NOT NULL OR attempts>0) LIMIT 1""",
            (feedback_id,),
        ).fetchone() is not None

    def _unconfirmed_publications(self, now: datetime, feedback_id: str | None = None) -> list[dict[str, Any]]:
        """Outstanding single-send incidents survive pauses and stale WB snapshots.

        Keep the original attempt and version visible across edits, outages
        and stale snapshots. Only the feedback ID links it to the current row.
        """
        target = "AND p.feedback_id=?" if feedback_id is not None else ""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""SELECT p.feedback_id, p.write_started_at, p.attempts, p.last_error_code,
                           p.available_at, p.state, f.supplier_article, a.http_status,
                           a.transport_outcome, p.content_version, p.publication_key
                    FROM sheet_vitrina_v1_wb_publication_jobs p
                    JOIN sheet_vitrina_v1_wb_feedbacks f ON f.feedback_id=p.feedback_id
                    JOIN sheet_vitrina_v1_wb_publication_attempts a
                      ON a.publication_key=p.publication_key AND a.attempt_number=p.attempts
                    WHERE p.state IN ('needs_review','publishing','publish_pending_readback','retryable_error')
                      AND p.write_started_at IS NOT NULL AND p.attempts>0 {target}
                      AND COALESCE(f.answer_text,'')=''
                      AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                    ORDER BY p.write_started_at, p.feedback_id""",
                (feedback_id,) if feedback_id is not None else (),
            ).fetchall()
        cases = []
        for row in rows:
            started = parse_timestamp(row["write_started_at"])
            if started is not None and now - started >= READBACK_ESCALATION:
                cases.append({**dict(row), "age_seconds": int((now - started).total_seconds())})
        return cases

    def unanswered_inventory_status(self) -> dict[str, Any]:
        saved = self.sync_cursor("wb_feedback_full_unanswered_inventory")
        cursor = dict((saved or {}).get("cursor") or {})
        now = self._now()
        completed = confirmed_inventory_time(cursor, now)
        ids = cursor.get("feedback_ids")
        verified = completed is not None
        result: dict[str, Any] = {
            "verified": verified, "completed_at": cursor.get("completed_at"),
            "fresh": bool(completed and now - timedelta(minutes=15) <= completed),
            "expires_in_seconds": max(0, int((completed + timedelta(minutes=15) - now).total_seconds())) if completed else 0,
            "observed_count": len(cursor.get("feedback_ids") or []) if verified else None,
            "unresolved": 0, "content_bearing": 0, "rating_only": 0, "indeterminate": 0,
            "missing_job": 0, "technical_error": 0, "policy_error": 0, "needs_review": 0,
            "awaiting_work": 0,
            "regular": 0, "overdue": 0, "blocked": 0, "oldest_wait_seconds": None,
            "oldest_active_seconds": None, "oldest_wb_seconds": None,
            "answered_via_followup": 0, "awaiting_followup": 0,
            "blocked_cases": [], "pending_confirmation": 0,
            "unconfirmed_publications": self._unconfirmed_publications(now),
        }
        if not verified:
            return result
        unavailable = {**result, "verified": False, "fresh": False, "observed_count": None}
        cases = []
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            for offset in range(0, len(ids), 500):
                batch = ids[offset:offset + 500]
                rows = conn.execute(
                    f"""SELECT f.*,j.state AS job_state,j.last_error_code,
                               length(trim(coalesce(j.final_reply,'')))>0 AS has_draft,
                               EXISTS(SELECT 1 FROM sheet_vitrina_v1_wb_publication_jobs p
                                      WHERE p.feedback_id=f.feedback_id
                                        AND (p.write_started_at IS NOT NULL OR p.attempts>0)) AS attempted
                        FROM sheet_vitrina_v1_wb_feedbacks f
                        LEFT JOIN sheet_vitrina_v1_wb_autoanswer_jobs j ON j.feedback_id=f.feedback_id
                          AND j.content_version=f.content_version AND j.content_version_hash=f.content_version_hash
                          AND j.bundle_version=?
                        WHERE f.feedback_id IN ({','.join('?' for _ in batch)})""", (PROMPT_BUNDLE_VERSION, *batch),
                ).fetchall()
                if len(rows) != len(batch):
                    return unavailable
                for row in rows:
                    if _feedback_row_officially_resolved(row):
                        continue
                    status = self._followup_display(conn, row).get("followup_status")
                    if status == "answered_via_followup":
                        result[status] += 1
                        continue
                    if status == "awaiting_followup":
                        result[status] += 1
                    result["unresolved"] += 1
                    created = parse_timestamp(row["created_at_wb"])
                    age = int((now - created).total_seconds()) if created and created <= now else None
                    if age is not None:
                        result["oldest_wb_seconds"] = max(result["oldest_wb_seconds"] or 0, age)
                    if row["attempted"]:
                        result["pending_confirmation"] += 1
                    result[str(row["content_classification"] or CONTENT_CLASS_INDETERMINATE)] += 1
                    state = str(row["job_state"] or "")
                    bucket = "missing_job" if not state else "needs_review" if state == STATE_NEEDS_REVIEW else (
                        "technical_error" if recoverable_technical_failure(str(row["last_error_code"] or "")) else "policy_error"
                    ) if state == STATE_TERMINAL_ERROR else "awaiting_work"
                    result[bucket] += 1
                    seen = parse_timestamp(row["first_seen_at"])
                    wait = max(0, int((now - seen).total_seconds())) if seen else None
                    if wait is not None:
                        result["oldest_wait_seconds"] = max(result["oldest_wait_seconds"] or 0, wait)
                    blocked = (
                        state in {STATE_NEEDS_REVIEW, STATE_TERMINAL_ERROR, STATE_SKIPPED, STATE_PUBLISHED}
                        or row["content_classification"] == CONTENT_CLASS_INDETERMINATE
                    )
                    if blocked:
                        result["blocked"] += 1
                        if result["fresh"] and not row["attempted"]:
                            code = str(row["last_error_code"] or "")
                            cases.append({
                                "feedback_id": row["feedback_id"], "supplier_article": row["supplier_article"],
                                "age_seconds": age, "has_draft": bool(row["has_draft"]),
                                "reason": code if code in OWNER_REVIEW_ERRORS or code in {followups.STALE, followups.INVALID, followups.MISSING} else bucket,
                            })
                    else:
                        if wait is not None:
                            result["oldest_active_seconds"] = max(result["oldest_active_seconds"] or 0, wait)
                        result["overdue" if seen and now - seen >= QUEUE_PROMOTION else "regular"] += 1
        result["blocked_cases"] = sorted(
            cases, key=lambda case: (case["age_seconds"] is None, -(case["age_seconds"] or 0), case["feedback_id"])
        )[:20]
        return result

    def record_provider_failure(self, *, error_code: str, retry_after_seconds: int = 0) -> int:
        """Persist a circuit cooldown shared by every paid processing key."""
        previous = self.provider_pause_status()
        failures = int(previous.get("failures") or 0) + 1
        delay = provider_backoff(failures, max(900, retry_after_seconds) if error_code == "OPENAI_INSUFFICIENT_QUOTA" else retry_after_seconds)
        self.save_sync_cursor(
            "wb_autoanswers_provider_pause",
            cursor={"until": iso_utc(self._now() + timedelta(seconds=delay)),
                    "failures": failures, "error_code": error_code},
            successful=False,
        )
        return delay

    def record_provider_success(self) -> None:
        self.save_sync_cursor("wb_autoanswers_provider_pause", cursor={"failures": 0}, successful=True)

    def _hold_legacy_uncertain_failure(self, conn: sqlite3.Connection, job: Mapping[str, Any], settings: AutoanswersSettings, now: datetime, *, crash: bool = False) -> None:
        """Hold only ambiguous failure evidence; a 429 is never inferred spend."""
        if not crash and not provider_cost_uncertain(str(job["last_error_code"] or "")):
            return
        reservation = conn.execute(
            "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations WHERE processing_key=?",
            (job["processing_key"],),
        ).fetchone()
        if reservation is None or not reservation["provider_call_started_at"]:
            return
        attempt = int(job["attempts"] or 0)
        known = conn.execute(
            """SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts
               WHERE processing_key=? AND attempt_number=?
               UNION ALL SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_failed_cost_events
               WHERE processing_key=? AND attempt_number=? AND (error_code LIKE 'OPENAI_HTTP_4%' OR error_code IN ('OPENAI_INSUFFICIENT_QUOTA','OPENAI_OUTPUT_NOT_JSON','OPENAI_OUTPUT_MISSING'))
               UNION ALL SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds
               WHERE processing_key=? LIMIT 1""",
            (job["processing_key"], attempt, job["processing_key"], attempt, job["processing_key"]),
        ).fetchone()
        if known or str(reservation["status"]) == "settled":
            return
        # Historical attempt totals include explicit 429s. Count only audited
        # ambiguous failures, never multiply a hold by the raw attempts total.
        failure_events = conn.execute(
            """SELECT details_json FROM sheet_vitrina_v1_wb_autoanswers_audit_events
               WHERE aggregate_id=? AND event_type IN ('processing_terminal_error','processing_retry_scheduled')""",
            (job["processing_key"],),
        ).fetchall()
        ambiguous_count = sum(
            provider_cost_uncertain(str(json.loads(row["details_json"]).get("error_code") or ""))
            for row in failure_events
        )
        conn.execute(
            """INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts(
               uncertainty_id,processing_key,attempt_number,transition_run_id,upper_bound_usd,
               effective_at,error_code,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
            ("legacy-technical:" + sha256_text(str(job["processing_key"])), job["processing_key"],
             attempt, job["transition_run_id"],
             str((AutoanswersRepository._attempt_reservation(conn, job["processing_key"], attempt)
                  or _money(settings.max_reservation_per_review_usd)) * max(1, ambiguous_count)),
             reservation["provider_call_started_at"], "provider_worker_crash" if crash else job["last_error_code"],
             canonical_json({"amount_semantics": "conservative_cap_hold_not_actual_cost",
                             "ambiguous_failure_count": max(1, ambiguous_count),
                             "attempts_preserved": attempt, "confirmed_429_excluded": True}), iso_utc(now)),
        )

    @staticmethod
    def _has_unquantified_orphan_boundary(conn: sqlite3.Connection, now: datetime) -> bool:
        """Check the current boundary, independent of prior attempt error/state.

        Partial role usage is not evidence that a later failed role cost zero.
        A crash outside the current WB inventory still blocks paid replay.
        """
        return bool(conn.execute("""SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations r
                LEFT JOIN sheet_vitrina_v1_wb_autoanswer_jobs j ON j.processing_key=r.processing_key
                WHERE r.provider_call_started_at IS NOT NULL AND CAST(COALESCE(r.actual_cost_usd,'0') AS REAL)=0
                  AND ((r.status='reserved' AND NOT (COALESCE(j.state,'')='processing' AND COALESCE(j.lease_until,'')>?))
                    OR (r.status='released' AND (r.released_reason='stale_or_orphaned' OR
                      (r.released_reason='processing_failed_after_usage' AND j.state='processing' AND COALESCE(j.lease_until,'')<=?))))
                  AND NOT EXISTS(SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts u
                    WHERE u.processing_key=r.processing_key AND u.effective_at=r.provider_call_started_at)
                  AND NOT EXISTS(SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds h
                    WHERE h.processing_key=r.processing_key)
                  AND NOT EXISTS(SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_failed_cost_events f
                    WHERE f.processing_key=r.processing_key AND f.attempt_number=j.attempts
                      AND (f.error_code LIKE 'OPENAI_HTTP_4%' OR f.error_code IN ('OPENAI_INSUFFICIENT_QUOTA','OPENAI_OUTPUT_NOT_JSON','OPENAI_OUTPUT_MISSING')))
                LIMIT 1""", (iso_utc(now), iso_utc(now))).fetchone())

    @staticmethod
    def _requires_draft_approval(conn: sqlite3.Connection, key: str) -> bool:
        # Keep the fence across later retries and policy/trigger changes.
        return conn.execute(
            """SELECT 1 FROM sheet_vitrina_v1_wb_autoanswer_job_revisions
               WHERE processing_key=? AND reason=? LIMIT 1""", (key, OWNER_REVIEW_DRAFT)
        ).fetchone() is not None

    @staticmethod
    def _priority_recovery_kind(conn: sqlite3.Connection, job: sqlite3.Row, feedback: Mapping[str, Any], now: datetime) -> str | None:
        """Select a new safe action; never approve a previously rejected reply."""
        key = job["processing_key"]
        if AutoanswersRepository._requires_draft_approval(conn, key):
            return None
        if (job["manual_started"] or job["manual_edit_revision"] or job["approved_by"]
                or job["manual_reply"] or job["lease_owner"] or job["trigger_source"] == "manual_generate"):
            return None
        if conn.execute(
            """SELECT 1 FROM sheet_vitrina_v1_wb_publication_jobs
               WHERE feedback_id=? AND (processing_key=? OR write_started_at IS NOT NULL OR attempts>0) LIMIT 1""",
            (job["feedback_id"], key),
        ).fetchone():
            return None
        reservation = conn.execute(
            "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations WHERE processing_key=?", (key,),
        ).fetchone()
        if reservation is None or reservation["status"] == "reserved":
            return None
        if job["media_uncertain"] or job["regeneration_required"]:
            if (job["state"] != STATE_NEEDS_REVIEW or job["final_reply"] or not job["media_uncertain"]
                    or reservation["status"] != "released" or reservation["provider_call_started_at"]):
                return None
            evidence = conn.execute(
                """SELECT details_json FROM sheet_vitrina_v1_wb_autoanswers_audit_events
                   WHERE aggregate_id=? AND event_type='media_uncertainty_blocked_ai'
                   ORDER BY created_at DESC LIMIT 1""", (key,),
            ).fetchone()
            codes = set(json.loads(evidence[0]).get("uncertainty_codes") or []) if evidence else set()
            if not codes or not codes <= {"media_fetch_failed", "media_timeout", "media_url_expired"}:
                return None
            # Each unsuccessful download is a pre-provider attempt. Space later
            # probes progressively, including across worker or host restarts.
            delays = (300, 1800, 21600, 86400)
            prior_probes = conn.execute(
                """SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswer_job_revisions
                   WHERE processing_key=? AND reason='priority_unanswered_recovery' AND media_uncertain=1""", (key,),
            ).fetchone()[0]
            if prior_probes >= len(delays):
                return None
            delay = delays[prior_probes]
            finished = parse_timestamp(job["completed_at"] or job["updated_at"])
            if finished and now >= finished + timedelta(seconds=delay):
                return PROCESSING_KIND_FROZEN_AI
            return None
        if followups.has_parent(conn, feedback):
            return None  # Standalone recovery templates have no conversation context.
        if reservation["status"] != "settled" or job["processing_kind"] != PROCESSING_KIND_FROZEN_AI:
            return None
        refusal = job["state"] == STATE_TERMINAL_ERROR and job["last_error_code"] == "owner_policy_unsafe_public_reply"
        fallback = (job["state"] == STATE_NEEDS_REVIEW and job["final_route"] == "public_only"
                    and job["hard_gates_passed"] and job["node_contract_valid"] and job["fallback_used"]
                    and not job["case_code"] and not job["last_error_code"]
                    and json.loads(job["review_reasons_json"] or "[]") == ["fallback_used"])
        if not refusal and not fallback:
            return None
        source_hash = job["final_reply_sha256"]
        if refusal:
            refusal_evidence = conn.execute(
                """SELECT json_extract(details_json,'$.source_evidence.source_reply_sha256') FROM sheet_vitrina_v1_wb_autoanswers_audit_events
               WHERE aggregate_id=? AND event_type='owner_policy_unsafe_public_reply_terminalized'
               AND json_extract(details_json,'$.source')='primary_completion'
               AND json_extract(details_json,'$.semantic_error.policy_version')=?
               AND json_extract(details_json,'$.semantic_error.source_route')='public_only'
               AND json_extract(details_json,'$.semantic_error.publication_route')='public_only' ORDER BY rowid DESC LIMIT 1""", (key, LEGACY_OWNER_V5),
            ).fetchone()
            source_hash = refusal_evidence[0] if refusal_evidence else None
        if not source_hash:
            return None
        # Bind the classifier to the most recent completed invocation. Never
        # infer a safe route from rating, an error label, or a missing audit.
        completed = conn.execute(
            """SELECT json_extract(details_json,'$.invocation_id'),json_extract(details_json,'$.event.payload.final_reply'),
                      json_extract(details_json,'$.event.payload.outcome')
               FROM sheet_vitrina_v1_wb_autoanswers_audit_events
               WHERE aggregate_id=? AND event_type='frozen_node_event' AND json_extract(details_json,'$.event.type')='job_complete'
               ORDER BY rowid DESC LIMIT 1""", (key,),
        ).fetchone()
        if (not completed or not completed[0] or not completed[1] or final_reply_hash(completed[1]) != source_hash
                or completed[2] != ("ready" if refusal else "fallback")):
            return None
        evidence = conn.execute(
            """SELECT json_extract(details_json,'$.event.payload.output') FROM sheet_vitrina_v1_wb_autoanswers_audit_events
               WHERE aggregate_id=? AND event_type='frozen_node_event'
                 AND json_extract(details_json,'$.event.type')='role_call'
                 AND json_extract(details_json,'$.event.payload.role')='classifier'
                 AND json_extract(details_json,'$.invocation_id')=? ORDER BY rowid DESC LIMIT 1""",
            (key, completed[0]),
        ).fetchone()
        classification = json.loads(evidence[0]) if evidence and evidence[0] else {}
        if not isinstance(classification, dict):
            return None
        has_media = bool(feedback["has_photo"] or feedback["has_video"])
        if (classification.get("review_id") != job["feedback_id"]
                or str(classification.get("review_version")) != str(job["content_version"])
                or classification.get("risk_flags") != [] or classification.get("seller_investigation_subject") is not False
                or classification.get("publication_action") != "reply"
                or classification.get("media_status") != ("analyzed" if has_media else "none")
                or classification.get("text_image_consistency") not in {"consistent", "unknown", "not_applicable"}):
            return None
        items = classification.get("issues")
        if not isinstance(items, list) or any(not isinstance(item, dict) or not item.get("code") for item in items):
            return None
        issues = {item["code"] for item in items}
        reasons = classify_return_guard(feedback["content_json"])["hard_return_reasons"]
        if (fallback and classification.get("route") == "wb_return" and classification.get("primary_issue") == "BUBBLES_DUST"
                and classification.get("review_mode") == "negative"
                and issues <= {"BUBBLES_DUST", "ADHESION"} and has_media
                and reasons == ["failed_installation_remedy"]):
            return PROCESSING_KIND_INSTALLATION_RETURN
        if (classification.get("route") == "public_only" and not reasons and classification.get("required_evidence") == []
                and issues <= {"IMPACT_BREAKAGE", "SCRATCH_WEAR", "POSITIVE_NO_PROBLEM", "VAGUE_QUALITY",
                               "INSTALL_GENERAL", "BUBBLES_DUST", "ADHESION", "CASE_CONFLICT", "OLEOPHOBIC"}):
            return PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE
        return None

    @staticmethod
    def _requeue_priority_job(conn: sqlite3.Connection, job: sqlite3.Row, kind: str,
                              settings: AutoanswersSettings, run_id: str | None, now: datetime,
                              *, reason: str = "priority_unanswered_recovery") -> None:
        revision = int(job["media_processing_version"] or 1)
        conn.execute(
            """INSERT INTO sheet_vitrina_v1_wb_autoanswer_job_revisions(
               revision_id,processing_key,media_processing_version,previous_state,result_json,final_route,
               final_reply,final_reply_sha256,media_uncertain,actual_cost_usd,reason,archived_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (uuid4().hex, job["processing_key"], revision, job["state"], job["result_json"], job["final_route"],
             job["final_reply"], job["final_reply_sha256"], job["media_uncertain"], job["actual_cost_usd"],
             reason, iso_utc(now)),
        )
        conn.execute(
            """UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state='queued',processing_kind=?,
               enable_epoch=?,policy_epoch=?,policy_version=?,transition_run_id=?,media_processing_version=?,
               completed_at=NULL,available_at=?,updated_at=?,review_reasons_json=NULL,last_error_code=NULL,
               hard_gates_passed=NULL,node_contract_valid=NULL,fallback_used=NULL,case_code=NULL,final_route=NULL,
               final_reply=NULL,final_reply_sha256=NULL,result_json=NULL,media_uncertain=NULL,
               regeneration_required=0,regeneration_reason=NULL,retry_stage=NULL,lease_owner=NULL,lease_until=NULL
               WHERE processing_key=?""",
            (kind, settings.enable_epoch, settings.policy_epoch, settings.policy_version, run_id, revision + 1,
             iso_utc(now), iso_utc(now), job["processing_key"]),
        )

    def _recover_changed_followup(self, conn, job, feedback, settings, run_id, now) -> bool:
        """Replace a stale automatic draft once, only before any WB write.

        Called inside the verified live inventory transaction. Keep the original
        draft, publication proof and spend, including transition-run counters.
        """
        key = job["processing_key"]
        reasons = json.loads(job["review_reasons_json"] or "[]")
        code = job["last_error_code"]
        if reasons and reasons != [followups.STALE]:
            return False
        if code not in {followups.STALE, followups.MISSING} and reasons != [followups.STALE]:
            return False
        if job["fallback_used"]:
            return False
        if (job["manual_started"] or job["manual_reply"] or job["manual_edit_revision"] or job["approved_by"]
                or job["media_uncertain"] or job["regeneration_required"] or job["lease_owner"]
                or job["trigger_source"] == "manual_generate" or self._requires_draft_approval(conn, key)
                or job["policy_epoch"] != settings.policy_epoch or job["enable_epoch"] != settings.enable_epoch
                or self._has_unconfirmed_write(conn, job["feedback_id"])):
            return False
        if conn.execute("SELECT 1 FROM sheet_vitrina_v1_wb_autoanswer_job_revisions "
                        "WHERE processing_key=? AND reason='followup_context_recovery'", (key,)).fetchone():
            return False
        try:
            _, digest = followups.history(conn, feedback)
        except followups.FollowupError:
            return False
        result = json.loads(job["result_json"] or "{}")
        if not digest or digest == result.get("followup_history_sha256"):
            return False
        pub = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE processing_key=?", (key,)).fetchone()
        # A failed history GET can predate a later valid, review-only result.
        # Only the terminal pre-model failure or a quarantined unsent draft qualifies.
        if code == followups.MISSING and not pub and (
                job["state"] != STATE_TERMINAL_ERROR or job["final_reply"] or job["result_json"]):
            return False
        if pub and (pub["request_source"] != "automatic" or pub["state"] != STATE_NEEDS_REVIEW
                    or pub["attempts"] or pub["write_started_at"] or pub["lease_owner"]
                    or pub["last_error_code"] not in {followups.STALE, followups.MISSING} or conn.execute(
                        "SELECT 1 FROM sheet_vitrina_v1_wb_publication_attempts WHERE publication_key=?",
                        (pub["publication_key"],)).fetchone()):
            return False
        budget = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations "
                              "WHERE processing_key=?", (key,)).fetchone()
        if budget:
            if budget["status"] == "reserved" or (budget["provider_call_started_at"] and budget["status"] != "settled"):
                return False
            if _money(budget["actual_cost_usd"]) > 0:
                if conn.execute("SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_failed_cost_events "
                                "WHERE processing_key=? AND attempt_number=?", (key, job["attempts"])).fetchone():
                    return False
                conn.execute(
                    """INSERT INTO sheet_vitrina_v1_wb_autoanswers_failed_cost_events(
                       event_id,processing_key,attempt_number,transition_run_id,actual_cost_usd,usage_json,
                       role_calls,error_code,incurred_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (uuid4().hex, key, job["attempts"], budget["transition_run_id"], budget["actual_cost_usd"],
                     canonical_json(result.get("usage") or {}), int((result.get("pipeline_result") or {}).get("model_call_count") or 0),
                     followups.STALE, budget["settled_at"] or budget["updated_at"]),
                )
            conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations SET status='released',"
                         "reserved_usd=0, actual_cost_usd=0, provider_call_started_at=NULL, updated_at=? WHERE processing_key=?",
                         (iso_utc(now), key))
        if pub:
            self._audit(conn, aggregate_type="processing_job", aggregate_id=key, event_type="unsubmitted_followup_archived",
                        actor_type="recovery", actor_id="inventory", at=now, details={"publication": dict(pub)})
            conn.execute("DELETE FROM sheet_vitrina_v1_wb_publication_jobs WHERE publication_key=? AND attempts=0 "
                         "AND write_started_at IS NULL", (pub["publication_key"],))
        kind = (PROCESSING_KIND_RATING_ONLY_TEMPLATE if feedback["content_classification"] == CONTENT_CLASS_RATING_ONLY
                else PROCESSING_KIND_FROZEN_AI)
        self._requeue_priority_job(conn, job, kind, settings, run_id, now, reason="followup_context_recovery")
        return True

    def recover_unanswered_inventory(self, *, actor_id: str, resumed_at: datetime | None = None) -> dict[str, Any]:
        """Admit/recover bounded work exclusively from a fresh official inventory.

        OFF/manual observations may be admitted by current automatic intent.
        Only evidenced public-only refusals get a new, independently guarded template.
        Historical technical dead ends use the existing zero-cost policy.
        """
        settings = self.settings()
        result: dict[str, Any] = {"admitted": 0, "technical_recovered": 0, "rebound": 0, "crash_recovered": 0}
        if not settings.effective_enabled or settings.mode == MODE_MANUAL:
            return result
        inventory = self.sync_cursor("wb_feedback_full_unanswered_inventory")
        cursor = dict((inventory or {}).get("cursor") or {})
        completed = confirmed_inventory_time(cursor, self._now())
        if not completed or completed < self._now() - timedelta(minutes=15):
            return {**result, "inventory_pending": True}
        ids = list(cursor.get("feedback_ids") or [])
        if not ids:
            return result
        now = self._now()
        with self.transaction() as conn:
            # Re-read intent inside the mutation lock; never undo a concurrent
            # OFF/manual transition on behalf of an earlier scheduler tick.
            current = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1").fetchone()
            if not current or not bool(current["master_enabled"]) or str(current["mode"]) == MODE_MANUAL or int(current["policy_epoch"]) != settings.policy_epoch:
                return result
            sweep = self._active_automatic_sweep(conn, policy_epoch=settings.policy_epoch)
            run_id = str(sweep["transition_run_id"] or sweep["sweep_id"]) if sweep else None
            capacity = settings.max_materialized_processing_jobs - int(conn.execute(
                "SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE state IN ('queued','processing','retryable_error')",
            ).fetchone()[0])
            candidates: list[dict[str, Any]] = []
            for offset in range(0, len(ids), 500):
                batch = ids[offset:offset + 500]
                candidates.extend(dict(row) for row in conn.execute(
                    f"""SELECT f.*,j.processing_key,j.state AS job_state,j.last_error_code,
                           j.attempts,j.manual_started,j.final_reply,j.media_uncertain,j.regeneration_required,j.lease_until,j.content_version_hash AS job_hash,j.policy_epoch AS job_policy_epoch,j.enable_epoch AS job_enable_epoch
                        FROM sheet_vitrina_v1_wb_feedbacks f
                        LEFT JOIN sheet_vitrina_v1_wb_autoanswer_jobs j
                          ON j.feedback_id=f.feedback_id AND j.content_version=f.content_version AND j.bundle_version=?
                        WHERE f.feedback_id IN ({','.join('?' for _ in batch)})""",
                    (PROMPT_BUNDLE_VERSION, *batch),
                ).fetchall())
            if len(candidates) != len(ids):
                return {**result, "inventory_pending": True}
            if resumed_at is None:
                resumed_at = parse_timestamp(conn.execute(
                    "SELECT (SELECT json_extract(cursor_json,'$.resumed_at') FROM sheet_vitrina_v1_wb_sync_state "
                    "WHERE stream_key='wb_autoanswers_coordinator')"
                ).fetchone()[0])
            candidates.sort(key=lambda row: automatic_admission_order(row, now, resumed_at=resumed_at))
            recovered_count = 0
            for row in candidates:
                if recovered_count >= min(25, settings.max_materialized_processing_jobs):
                    break
                if followups.has_child(conn, row):
                    continue
                if _feedback_row_officially_resolved(row) or row["content_classification"] == CONTENT_CLASS_INDETERMINATE:
                    continue
                day = str(row["created_at_wb"] or row["first_seen_at"])[:10]
                if sweep and (day < str(sweep["scope_from"] or BACKFILL_FROM_DATE) or (sweep["scope_to"] and day > str(sweep["scope_to"]))):
                    continue
                key = row["processing_key"]
                consumes_capacity = True
                priority_kind = None
                if key:
                    if row["job_hash"] != row["content_version_hash"] or settings.policy_version != DEFAULT_POLICY_VERSION:
                        continue
                    job = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?", (key,)).fetchone()
                    if row["job_state"] in (STATE_NEEDS_REVIEW, STATE_TERMINAL_ERROR):
                        priority_kind = self._priority_recovery_kind(conn, job, row, now)
                if (key and capacity > 0 and row["job_state"] in (STATE_NEEDS_REVIEW, STATE_TERMINAL_ERROR)
                        and self._recover_changed_followup(conn, job, row, settings, run_id, now)):
                    result["followups_recovered"] = result.get("followups_recovered", 0) + 1
                    event = "followup_context_recovery"
                elif priority_kind:
                    if capacity <= 0:
                        continue
                    self._requeue_priority_job(conn, job, priority_kind, settings, run_id, now)
                    result["priority_recovered"] = result.get("priority_recovered", 0) + 1
                    event = "priority_unanswered_recovered"
                elif key:
                    if row["manual_started"] or row["final_reply"] or row["media_uncertain"] or row["regeneration_required"]:
                        continue
                    if conn.execute("SELECT 1 FROM sheet_vitrina_v1_wb_publication_jobs WHERE processing_key=?", (key,)).fetchone():
                        continue
                    if str(job["trigger_source"]) == "manual_generate":
                        continue
                    state = str(row["job_state"] or "")
                    terminal = state == STATE_TERMINAL_ERROR and recoverable_technical_failure(str(row["last_error_code"] or ""))
                    quota = str(row["last_error_code"] or "") == "OPENAI_INSUFFICIENT_QUOTA"
                    if quota and terminal:
                        runtime = conn.execute("SELECT last_successful_ai_call_at,stop_reason FROM sheet_vitrina_v1_wb_autoanswers_runtime_state WHERE singleton=1").fetchone()
                        successful = parse_timestamp(runtime["last_successful_ai_call_at"]) if runtime else None
                        failed = parse_timestamp(job["completed_at"] or job["updated_at"])
                        if not (row["job_policy_epoch"] != settings.policy_epoch or (successful and failed and successful > failed)):
                            continue
                        if runtime and runtime["stop_reason"] == "openai_quota_exhausted":
                            self._set_stop_reason(conn, None, details={"quota_recovery": "explicit_resume_or_confirmed_provider_success"}, at=now)
                    expired = state == STATE_PROCESSING and bool(parse_timestamp(row["lease_until"]) and parse_timestamp(row["lease_until"]) <= now)
                    outdated = (state in {STATE_QUEUED, STATE_RETRYABLE_ERROR} and
                                (row["job_policy_epoch"] != settings.policy_epoch or row["job_enable_epoch"] != settings.enable_epoch))
                    if not (terminal or expired or outdated):
                        continue
                    if state == STATE_RETRYABLE_ERROR and not (recoverable_technical_failure(str(row["last_error_code"] or "")) or str(row["last_error_code"] or "") in {"master_switch_off", "emergency_force_off", "enable_epoch_stale", "policy_epoch_stale", "manual_pause"}):
                        continue
                    consumes_capacity = terminal
                    if consumes_capacity and capacity <= 0:
                        continue
                    reservation = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations WHERE processing_key=?", (key,)).fetchone()
                    crashed_boundary = expired and bool(reservation and reservation["provider_call_started_at"] and str(reservation["status"]) != "settled")
                    self._hold_legacy_uncertain_failure(conn, job, settings, now, crash=crashed_boundary)
                    kind = PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE if terminal or crashed_boundary else str(job["processing_kind"])
                    if terminal:
                        result["technical_recovered"] += 1
                    elif crashed_boundary:
                        result["crash_recovered"] += 1
                    else:
                        result["rebound"] += 1
                    conn.execute(
                        """UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations SET reserved_usd=0,
                           status=CASE WHEN status='reserved' THEN 'released' ELSE status END,expires_at=NULL,
                           updated_at=? WHERE processing_key=?""", (iso_utc(now), key),
                    )
                    conn.execute(
                        """UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?,processing_kind=?,
                           enable_epoch=?,policy_epoch=?,policy_version=?,transition_run_id=?,available_at=?,
                           completed_at=NULL,lease_owner=NULL,lease_until=NULL,retry_stage=NULL,updated_at=?
                           WHERE processing_key=?""",
                        (STATE_QUEUED, kind, settings.enable_epoch, settings.policy_epoch,
                         settings.policy_version, run_id, iso_utc(now), iso_utc(now), key),
                    )
                    event = "technical_failure_recovered" if terminal else "provider_worker_crash_recovered" if crashed_boundary else "inventory_unanswered_rebound"
                else:
                    if capacity <= 0:
                        continue
                    key = processing_key(str(row["feedback_id"]), int(row["content_version"]))
                    kind = PROCESSING_KIND_RATING_ONLY_TEMPLATE if row["content_classification"] == CONTENT_CLASS_RATING_ONLY else PROCESSING_KIND_FROZEN_AI
                    positive = self._simple_positive_template(conn, row)
                    if positive is not None:
                        kind = PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE
                    conn.execute(
                        """INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswer_jobs(
                           processing_key,feedback_id,content_version,content_version_hash,state,trigger_source,
                           bundle_version,evaluation_signature,policy_version,enable_epoch,policy_epoch,
                           processing_kind,transition_run_id,available_at,attempts,created_at,updated_at)
                           VALUES(?,?,?,?,?,'unanswered_inventory_recovery',?,?,?,?,?,?,?,?,0,?,?)""",
                        (key, row["feedback_id"], row["content_version"], row["content_version_hash"], STATE_QUEUED,
                         PROMPT_BUNDLE_VERSION, EVALUATION_SIGNATURE, settings.policy_version, settings.enable_epoch,
                         settings.policy_epoch, kind, run_id, iso_utc(now), iso_utc(now), iso_utc(now)),
                    )
                    if positive is not None:
                        conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET result_json=? WHERE processing_key=?",
                                     (canonical_json({"pipeline_result": {"server_policy_contract": SIMPLE_POSITIVE_CONTRACT}}), key))
                    result["admitted"] += 1
                    event = "inventory_unanswered_admitted"
                conn.execute("UPDATE sheet_vitrina_v1_wb_feedbacks SET auto_eligible_epoch=? WHERE feedback_id=?", (settings.enable_epoch, row["feedback_id"]))
                if sweep:
                    conn.execute(
                        """INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswers_rolling_admissions(
                           admission_id,sweep_id,transition_run_id,feedback_id,content_version,content_version_hash,
                           content_classification,rating,source_stream,source_sync_run_id,admission_source,
                           version_created_at,admitted_at,evidence_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (uuid4().hex, sweep["sweep_id"], run_id, row["feedback_id"], row["content_version"], row["content_version_hash"],
                         row["content_classification"], row["rating"], "unanswered_full_inventory", row["last_sync_run_id"],
                         "inventory_recovery", row["first_seen_at"], iso_utc(now), canonical_json({"official_inventory_completed_at": cursor["completed_at"]})),
                    )
                self._audit(conn, aggregate_type="processing_job", aggregate_id=str(key), event_type=event,
                            actor_type="recovery", actor_id=actor_id, at=now, previous_state=row["job_state"] or STATE_SYNCED,
                            next_state=STATE_QUEUED, details={"source_error_code": row["last_error_code"], "attempts_preserved": True,
                                "official_inventory_completed_at": cursor["completed_at"], "model_calls": 0})
                capacity -= int(consumes_capacity)
                recovered_count += 1
            runtime = conn.execute("SELECT stop_reason FROM sheet_vitrina_v1_wb_autoanswers_runtime_state WHERE singleton=1").fetchone()
            unquantified_boundary = self._has_unquantified_orphan_boundary(conn, now)
            if unquantified_boundary:
                self._set_stop_reason(conn, "budget_state_unknown", details={"orphan_boundary_unquantified": True}, at=now)
            if runtime and runtime["stop_reason"] == "budget_state_unknown" and not unquantified_boundary and not self._budget_uncertainty_candidates(conn):
                # Capped holds remain in every budget computation. Once all
                # unknown boundaries are quantified they no longer require an
                # indefinite global latch on unrelated paid work.
                self._set_stop_reason(conn, None, details={"uncertainty_quantified": True}, at=now)
                self._audit(conn, aggregate_type="runtime", aggregate_id="singleton", event_type="provider_uncertainty_quantified",
                            actor_type="recovery", actor_id=actor_id, at=now, details={"holds_preserved": True})
        return result

    def mark_provider_call_started(self, processing_key_value: str, *, worker_id: str,
                                   draft_wb_detail: Mapping[str, Any] | None = None) -> None:
        """Persist the exact point after which crash cost may be unknowable."""

        now = self._now()
        with self.transaction() as conn:
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (_clean_text(processing_key_value),),
            ).fetchone()
            reservation = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations WHERE processing_key=?",
                (_clean_text(processing_key_value),),
            ).fetchone()
            if job is None or str(job["state"]) != STATE_PROCESSING:
                raise AutoanswersRuntimeError("processing lease is no longer current", code="processing_lease_stale")
            if reservation is None or str(reservation["status"]) != "reserved":
                raise AutoanswersRuntimeError("budget reservation is not active", code="reservation_missing")
            if self._requires_draft_approval(conn, processing_key_value):
                feedback = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                                        (job["feedback_id"],)).fetchone()
                settings = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1").fetchone()
                if (not isinstance(draft_wb_detail, Mapping) or draft_wb_detail.get("id") != job["feedback_id"]
                        or _answer_text(draft_wb_detail) or officially_processed_without_answer(draft_wb_detail)
                        or content_version_hash(draft_wb_detail) != job["content_version_hash"]
                        or not feedback or _feedback_row_officially_resolved(feedback)
                        or any(job[name] != feedback[name] for name in ("content_version", "content_version_hash"))
                        or any(job[name] != settings[name] for name in ("enable_epoch", "policy_epoch", "policy_version"))
                        or not settings["master_enabled"] or settings["mode"] != MODE_AUTO_ALL
                        or job["attempts"] != 2 or job["lease_owner"] != worker_id or job["manual_started"]
                        or job["manual_edit_revision"] or job["approved_by"] or job["final_reply"]
                        or conn.execute("SELECT 1 FROM sheet_vitrina_v1_wb_publication_jobs WHERE feedback_id=?",
                                        (job["feedback_id"],)).fetchone()):
                    raise AutoanswersRuntimeError("WB draft could not be verified", code="DRAFT_WB_RECHECK_REQUIRED")
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations
                SET provider_call_started_at=COALESCE(provider_call_started_at,?), updated_at=?
                WHERE processing_key=?
                """,
                (iso_utc(now), iso_utc(now), processing_key_value),
            )
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=processing_key_value,
                event_type="provider_call_boundary_entered",
                actor_type="worker",
                actor_id=_clean_text(worker_id),
                details={"reservation_usd": str(reservation["reserved_usd"]), "attempt": int(job["attempts"])},
                at=now,
            )

    def record_processing_retry(
        self,
        processing_key_value: str,
        *,
        error_code: str,
        retry_after_seconds: int,
        worker_id: str,
    ) -> None:
        now = self._now()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (processing_key_value,),
            ).fetchone()
            if row is None:
                raise AutoanswersRuntimeError("processing job not found", code="job_not_found")
            assert_transition(str(row["state"]), STATE_RETRYABLE_ERROR)
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                SET state=?, retry_stage='processing', available_at=?, lease_owner=NULL,
                    lease_until=NULL, last_error_code=?, updated_at=?
                WHERE processing_key=?
                """,
                (
                    STATE_RETRYABLE_ERROR,
                    iso_utc(now + timedelta(seconds=max(1, int(retry_after_seconds)))),
                    _clean_text(error_code),
                    iso_utc(now),
                    processing_key_value,
                ),
            )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations
                SET reserved_usd=0, status='released', expires_at=NULL,
                    released_reason='processing_retry', updated_at=?
                WHERE processing_key=? AND status='reserved'
                """,
                (iso_utc(now), processing_key_value),
            )
            code = _clean_text(error_code)
            lower_code = code.casefold()
            stop_reason = (
                "budget_state_unknown"
                if code == "node_timeout" or code == "node_invalid_json" or code.startswith("node_process_exit_")
                else "openai_quota_exhausted" if "insufficient_quota" in lower_code
                else "rate_limited" if "429" in code
                else "retry_backoff"
            )
            self._set_stop_reason(conn, stop_reason, details={"code": code}, at=now)
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=processing_key_value,
                event_type="processing_retry_scheduled",
                actor_type="worker",
                actor_id=_clean_text(worker_id),
                details={"error_code": error_code, "retry_after_seconds": retry_after_seconds},
                at=now,
                previous_state=str(row["state"]),
                next_state=STATE_RETRYABLE_ERROR,
            )

    def record_processing_boundary_failure(
        self,
        processing_key_value: str,
        *,
        error_code: str,
        worker_id: str,
        diagnostics: Mapping[str, Any] | None = None,
        max_attempts: int = 2,
        cost_uncertain: bool = True,
        retry_after_seconds: int = 0,
    ) -> dict[str, Any]:
        """Conservatively account an opaque provider boundary before retry."""

        code = _clean_text(error_code)
        if not recoverable_technical_failure(code):
            raise ValueError("unsupported opaque boundary failure")
        now = self._now()
        with self.transaction() as conn:
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (_clean_text(processing_key_value),),
            ).fetchone()
            reservation = conn.execute(
                """
                SELECT *
                FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations
                WHERE processing_key=?
                """,
                (_clean_text(processing_key_value),),
            ).fetchone()
            settings = conn.execute(
                """
                SELECT max_reservation_per_review_usd,policy_version
                FROM sheet_vitrina_v1_wb_autoanswers_settings
                WHERE singleton=1
                """
            ).fetchone()
            if job is None:
                raise AutoanswersRuntimeError("processing job not found", code="job_not_found")
            if str(job["state"]) != STATE_PROCESSING:
                raise AutoanswersRuntimeError(
                    "processing job is not active",
                    code="job_not_processing",
                )
            if (
                reservation is None
                or not reservation["provider_call_started_at"]
            ):
                raise AutoanswersRuntimeError(
                    "opaque boundary is missing reservation evidence",
                    code="reservation_missing",
                )
            if settings is None:
                raise AutoanswersRuntimeError("autoanswers settings missing", code="settings_missing")
            attempt = int(job["attempts"] or 0)
            safe_diagnostics = {
                key: value
                for key, value in dict(diagnostics or {}).items()
                if key
                in {
                    "returncode",
                    "stderr_bytes",
                    "stderr_sha256",
                    "stdout_bytes",
                    "stdout_sha256",
                    "raw_output_persisted",
                }
            }
            upper_bound = str(self._attempt_reservation(conn, processing_key_value, attempt)
                              or _money(reservation["reserved_usd"])
                              or _money(settings["max_reservation_per_review_usd"]))
            evidence = {
                "error_code": code,
                "attempt_number": attempt,
                "provider_call_started_at": reservation["provider_call_started_at"],
                "reservation_upper_bound_usd": upper_bound,
                "amount_semantics": "conservative_cap_hold_not_actual_cost",
                "diagnostics": safe_diagnostics,
            }
            if cost_uncertain:
                conn.execute(
                """
                INSERT INTO sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts(
                    uncertainty_id,processing_key,attempt_number,transition_run_id,
                    upper_bound_usd,effective_at,error_code,evidence_json,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                (
                    "provider-attempt:"
                    + sha256_text(f"{processing_key_value}:{attempt}:{code}"),
                    processing_key_value,
                    attempt,
                    reservation["transition_run_id"],
                    upper_bound,
                    reservation["provider_call_started_at"],
                    code,
                    canonical_json(evidence),
                    iso_utc(now),
                ),
            )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations
                SET reserved_usd=0,status='released',expires_at=NULL,
                    released_reason=?,
                    updated_at=?
                WHERE processing_key=?
                """,
                ("provider_boundary_uncertain_attempt" if cost_uncertain else "provider_boundary_confirmed_failure", iso_utc(now), processing_key_value),
            )
            retry = attempt < max(1, int(max_attempts))
            safe_recovery = not retry and str(settings["policy_version"] or "") == DEFAULT_POLICY_VERSION
            next_state = (
                STATE_RETRYABLE_ERROR
                if retry
                else STATE_QUEUED
                if safe_recovery
                else STATE_NEEDS_REVIEW
            )
            next_code = (
                code
                if retry
                else f"{code}_repeated_safe_template_queued"
                if safe_recovery
                else f"{code}_repeated_needs_review"
            )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                SET state=?,retry_stage=?,available_at=?,lease_owner=NULL,
                    lease_until=NULL,last_error_code=?,completed_at=?,
                    processing_kind=CASE WHEN ? THEN ? ELSE processing_kind END,
                    regeneration_required=CASE WHEN ? THEN 0 ELSE regeneration_required END,
                    regeneration_reason=CASE WHEN ? THEN NULL ELSE regeneration_reason END,
                    updated_at=?
                WHERE processing_key=?
                """,
                (
                    next_state,
                    "processing" if retry else None,
                    iso_utc(now + timedelta(seconds=provider_backoff(attempt, retry_after_seconds)))
                    if retry
                    else iso_utc(now),
                    next_code,
                    None if retry or safe_recovery else iso_utc(now),
                    int(safe_recovery),
                    PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE,
                    int(safe_recovery),
                    int(safe_recovery),
                    iso_utc(now),
                    processing_key_value,
                ),
            )
            runtime = conn.execute(
                """
                SELECT stop_reason,stop_details_json
                FROM sheet_vitrina_v1_wb_autoanswers_runtime_state
                WHERE singleton=1
                """
            ).fetchone()
            current_stop = str(runtime["stop_reason"] or "") if runtime else ""
            try:
                current_details = (
                    json.loads(str(runtime["stop_details_json"] or "{}"))
                    if runtime
                    else {}
                )
            except json.JSONDecodeError:
                current_details = {}
            stop_details = {
                "code": next_code,
                "processing_key": processing_key_value,
                "isolated_needs_review": not retry,
            }
            if retry and current_stop in {"", "retry_backoff"}:
                self._set_stop_reason(
                    conn,
                    "retry_backoff",
                    details=stop_details,
                    at=now,
                )
            elif (
                not retry
                and current_stop == "retry_backoff"
                and str(current_details.get("processing_key") or "")
                == processing_key_value
            ):
                self._set_stop_reason(
                    conn,
                    None,
                    details=stop_details,
                    at=now,
                )
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=processing_key_value,
                event_type=(
                    "opaque_boundary_retry_scheduled"
                    if retry
                    else "opaque_boundary_safe_public_queued"
                    if safe_recovery
                    else "opaque_boundary_isolated_needs_review"
                ),
                actor_type="worker",
                actor_id=_clean_text(worker_id),
                details=evidence,
                at=now,
                previous_state=STATE_PROCESSING,
                next_state=next_state,
            )
            return dict(
                conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                    (processing_key_value,),
                ).fetchone()
            )

    def settle_budget(self, processing_key_value: str, *, actual_cost_usd: Any,
                      provider_call_succeeded: bool = True) -> None:
        actual = _money(actual_cost_usd)
        if actual < 0:
            raise ValueError("actual cost cannot be negative")
        now = self._now()
        with self.transaction() as conn:
            reservation = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations WHERE processing_key=?",
                (processing_key_value,),
            ).fetchone()
            if reservation is None:
                raise AutoanswersRuntimeError("budget reservation missing", code="reservation_missing")
            if reservation["status"] == "settled" and _money(reservation["actual_cost_usd"]) != actual:
                raise AutoanswersRuntimeError("settled cost is immutable", code="cost_conflict")
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations
                SET actual_cost_usd=?, reserved_usd=0, status='settled',
                    expires_at=NULL, released_reason=NULL, settled_at=?, updated_at=?
                WHERE processing_key=?
                """,
                (str(actual), iso_utc(now), iso_utc(now), processing_key_value),
            )
            archived_total = _money(
                conn.execute(
                    "SELECT COALESCE(SUM(actual_cost_usd),0) FROM sheet_vitrina_v1_wb_autoanswers_cost_events WHERE processing_key=?",
                    (processing_key_value,),
                ).fetchone()[0]
            )
            failed_total = _money(
                conn.execute(
                    "SELECT COALESCE(SUM(actual_cost_usd),0) FROM sheet_vitrina_v1_wb_autoanswers_failed_cost_events WHERE processing_key=?",
                    (processing_key_value,),
                ).fetchone()[0]
            )
            conn.execute(
                "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET actual_cost_usd=?, updated_at=? WHERE processing_key=?",
                (str(archived_total + failed_total + actual), iso_utc(now), processing_key_value),
            )
            if provider_call_succeeded:
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_autoanswers_runtime_state
                    SET last_successful_ai_call_at=?, updated_at=? WHERE singleton=1
                    """,
                    (iso_utc(now), iso_utc(now)),
                )

    def record_failed_processing_usage(
        self,
        processing_key_value: str,
        *,
        actual_cost_usd: Any,
        usage: Mapping[str, Any],
        role_calls: int,
        error_code: str,
        worker_id: str,
    ) -> None:
        """Account provider-reported role usage even when the pipeline fails."""

        actual = _money(actual_cost_usd)
        if actual <= 0:
            return
        now = self._now()
        with self.transaction() as conn:
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (_clean_text(processing_key_value),),
            ).fetchone()
            if job is None:
                raise AutoanswersRuntimeError("processing job not found", code="job_not_found")
            attempt = max(1, int(job["attempts"] or 0))
            conn.execute(
                """
                INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswers_failed_cost_events(
                    event_id,processing_key,attempt_number,transition_run_id,
                    actual_cost_usd,usage_json,role_calls,error_code,incurred_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                (
                    uuid4().hex,
                    processing_key_value,
                    attempt,
                    job["transition_run_id"],
                    str(actual),
                    canonical_json(dict(usage)),
                    max(0, int(role_calls)),
                    _clean_text(error_code),
                    iso_utc(now),
                ),
            )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations
                SET reserved_usd=0, actual_cost_usd=0, status='released',
                    expires_at=NULL, released_reason='processing_failed_after_usage',
                    updated_at=?
                WHERE processing_key=? AND status='reserved'
                """,
                (iso_utc(now), processing_key_value),
            )
            total = _money(
                conn.execute(
                    """
                    SELECT
                        (SELECT COALESCE(SUM(actual_cost_usd),0)
                         FROM sheet_vitrina_v1_wb_autoanswers_cost_events WHERE processing_key=?)
                        +
                        (SELECT COALESCE(SUM(actual_cost_usd),0)
                         FROM sheet_vitrina_v1_wb_autoanswers_failed_cost_events WHERE processing_key=?)
                    """,
                    (processing_key_value, processing_key_value),
                ).fetchone()[0]
            )
            conn.execute(
                "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET actual_cost_usd=?, updated_at=? WHERE processing_key=?",
                (str(total), iso_utc(now), processing_key_value),
            )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_runtime_state
                SET last_successful_ai_call_at=?, updated_at=? WHERE singleton=1
                """,
                (iso_utc(now), iso_utc(now)),
            )
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=processing_key_value,
                event_type="failed_processing_usage_recorded",
                actor_type="worker",
                actor_id=_clean_text(worker_id),
                details={
                    "attempt": attempt,
                    "actual_cost_usd": str(actual),
                    "role_calls": max(0, int(role_calls)),
                    "error_code": _clean_text(error_code),
                },
                at=now,
            )

    def complete_skip(self, processing_key_value: str, *, reason: str, worker_id: str) -> dict[str, Any]:
        now = self._now()
        with self.transaction() as conn:
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (processing_key_value,),
            ).fetchone()
            if job is None:
                raise AutoanswersRuntimeError("processing job not found", code="job_not_found")
            assert_transition(str(job["state"]), STATE_SKIPPED)
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                SET state=?, last_error_code=?, lease_owner=NULL, lease_until=NULL,
                    completed_at=?, updated_at=? WHERE processing_key=?
                """,
                (STATE_SKIPPED, _clean_text(reason), iso_utc(now), iso_utc(now), processing_key_value),
            )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations
                SET reserved_usd=0, actual_cost_usd=0, status='settled', updated_at=?
                WHERE processing_key=?
                """,
                (iso_utc(now), processing_key_value),
            )
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=processing_key_value,
                event_type="prefilter_skipped",
                actor_type="worker",
                actor_id=_clean_text(worker_id),
                details={"reason": reason},
                at=now,
                previous_state=str(job["state"]),
                next_state=STATE_SKIPPED,
            )
            return dict(
                conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                    (processing_key_value,),
                ).fetchone()
            )

    def complete_rating_only_template(
        self,
        processing_key_value: str,
        *,
        worker_id: str,
        history_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Complete one empty review deterministically without any model call."""

        with closing(self._connect()) as conn:
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (_clean_text(processing_key_value),),
            ).fetchone()
            if job is None:
                raise AutoanswersRuntimeError("processing job not found", code="job_not_found")
            feedback = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                (job["feedback_id"],),
            ).fetchone()
        if str(job["state"]) != STATE_PROCESSING:
            raise AutoanswersRuntimeError("processing job is not claimed", code="job_not_processing")
        if str(job["processing_kind"]) != PROCESSING_KIND_RATING_ONLY_TEMPLATE:
            raise AutoanswersRuntimeError("job is not rating-only", code="processing_kind_mismatch")
        if feedback is None or str(feedback["content_classification"]) != CONTENT_CLASS_RATING_ONLY:
            raise AutoanswersRuntimeError("rating-only input changed", code="stale_content_version")
        selected = rating_only_template(str(job["feedback_id"]), int(feedback["rating"]))
        if history_sha256:
            selected.update(template_id="followup_rating_v1",
                            template_policy_version="followup_rating_v1", reply=followups.RATING_REPLY_V1)
        stored = self.complete_generation(
            processing_key_value,
            result={
                "followup_history_sha256": history_sha256,
                "final_route": selected["route"],
                "final_reply": selected["reply"],
                "case_code": None,
                "pipeline_result": {
                    "route": selected["route"],
                    "subcategory": selected["subcategory"],
                    "template_id": selected["template_id"],
                    "publication_action": "draft",
                    "deterministic": True,
                    "model_calls": 0,
                },
                "usage": {},
                "hard_gates_passed": True,
                "fallback_used": False,
                "media_uncertain": False,
                "node_contract_valid": True,
            },
            worker_id=worker_id,
        )
        now = self._now()
        with self.transaction() as conn:
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=processing_key_value,
                event_type="rating_only_template_completed",
                actor_type="deterministic_policy",
                actor_id=DEFAULT_POLICY_VERSION,
                details={
                    "rating": int(feedback["rating"]),
                    "template_id": selected["template_id"],
                    "model_calls": 0,
                    "actual_cost_usd": "0",
                },
                at=now,
            )
        return stored

    def complete_safe_public_template(
        self,
        processing_key_value: str,
        *,
        worker_id: str,
    ) -> dict[str, Any]:
        """Complete a bounded technical recovery without a provider call."""

        with closing(self._connect()) as conn:
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (_clean_text(processing_key_value),),
            ).fetchone()
            feedback = (
                conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                    (job["feedback_id"],),
                ).fetchone()
                if job is not None
                else None
            )
            positive_marker = bool(job and _mapping(_mapping(json.loads(str(job["result_json"] or "{}"))).get("pipeline_result")).get("server_policy_contract") == SIMPLE_POSITIVE_CONTRACT)
            positive = self._simple_positive_template(conn, feedback) if positive_marker and feedback is not None else None
        if job is None or str(job["state"]) != STATE_PROCESSING:
            raise AutoanswersRuntimeError(
                "safe-public job is not claimed",
                code="job_not_processing",
            )
        recovery_kind = str(job["processing_kind"] or "")
        if recovery_kind not in {PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE, PROCESSING_KIND_INSTALLATION_RETURN}:
            raise AutoanswersRuntimeError(
                "job is not a safe-public recovery",
                code="processing_kind_mismatch",
            )
        if (
            feedback is None
            or int(feedback["content_version"]) != int(job["content_version"])
            or str(feedback["content_version_hash"]) != str(job["content_version_hash"])
            or _feedback_row_officially_resolved(feedback)
        ):
            raise AutoanswersRuntimeError(
                "safe-public input is stale",
                code="stale_content_version",
            )
        if positive_marker and positive is None:
            raise AutoanswersRuntimeError("simple positive evidence changed", code="stale_content_version")
        if positive_marker:
            selected = positive
            contract = SIMPLE_POSITIVE_CONTRACT
        elif recovery_kind == PROCESSING_KIND_INSTALLATION_RETURN:
            if classify_return_guard(feedback["content_json"])["hard_return_reasons"] != ["failed_installation_remedy"]:
                raise AutoanswersRuntimeError("installation evidence changed", code="stale_content_version")
            examples = Path(__file__).resolve().parents[1] / "node/wb_autoanswers_v1_4_2/make_mvp/frozen_bundle/contracts/approved_examples.json"
            approved = next(item for item in json.loads(examples.read_text())["examples"] if item["case_id"] == "C04" and item["route"] == "wb_return")
            selected = {"route": approved["route"], "reply": approved["approved_reply"], "template_id": "C04"}
            contract = "wb_autoanswers_failed_installation_recovery_v1"
        else:
            selected = safe_public_template(str(job["feedback_id"]), int(feedback["rating"] or 0))
            contract = "wb_autoanswers_safe_public_policy_v1"
        stored = self.complete_generation(
            processing_key_value,
            result={
                "final_route": selected["route"],
                "final_reply": selected["reply"],
                "case_code": None,
                "pipeline_result": {
                    "route": selected["route"],
                    "template_id": selected["template_id"],
                    "publication_action": "draft",
                    "deterministic": True,
                    "server_policy_contract": contract,
                    **({"simple_positive_signature": positive["signature"]} if positive_marker else {}),
                    "model_calls": 0,
                },
                "usage": {},
                "hard_gates_passed": True,
                "fallback_used": False,
                "media_uncertain": False,
                "node_contract_valid": True,
            },
            worker_id=worker_id,
        )
        now = self._now()
        with self.transaction() as conn:
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=processing_key_value,
                event_type="installation_return_template_completed" if recovery_kind == PROCESSING_KIND_INSTALLATION_RETURN else "safe_public_template_completed",
                actor_type="deterministic_policy",
                actor_id=DEFAULT_POLICY_VERSION,
                details={
                    "template_id": selected["template_id"],
                    "model_calls": 0,
                    "source_error_code": job["last_error_code"],
                },
                at=now,
            )
        return stored

    def append_node_audit(self, processing_key_value: str, events: Sequence[Mapping[str, Any]]) -> None:
        now = self._now()
        invocation_id = uuid4().hex
        with self.transaction() as conn:
            for index, event in enumerate(events):
                self._audit(
                    conn,
                    aggregate_type="processing_job",
                    aggregate_id=processing_key_value,
                    event_type="frozen_node_event",
                    actor_type="node_pipeline",
                    actor_id=PROMPT_BUNDLE_VERSION,
                    details={
                        "invocation_id": invocation_id,
                        "index": index,
                        "event": dict(event),
                    },
                    at=now,
                )

    def _terminalize_owner_policy_unsafe_reply(
        self,
        conn: sqlite3.Connection,
        *,
        job: Mapping[str, Any],
        error: OwnerPolicyUnsafePublicReplyError,
        actor_id: str,
        source: str,
        at: datetime,
        source_evidence: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist the one terminalizable owner-policy semantic refusal."""

        key = _clean_text(job["processing_key"])
        current = conn.execute(
            "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
            (key,),
        ).fetchone()
        if current is None:
            raise RuntimeError("owner-policy terminalization lost its processing job")
        if str(current["state"]) == STATE_TERMINAL_ERROR:
            if str(current["last_error_code"] or "") != error.code:
                raise RuntimeError("owner-policy terminalization conflicts with terminal evidence")
            return dict(current)
        if conn.execute(
            "SELECT 1 FROM sheet_vitrina_v1_wb_publication_jobs WHERE processing_key=? LIMIT 1",
            (key,),
        ).fetchone() is not None:
            raise RuntimeError("owner-policy terminalization found publication evidence")
        assert_transition(str(current["state"]), STATE_TERMINAL_ERROR)
        reservation = conn.execute(
            "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations WHERE processing_key=?",
            (key,),
        ).fetchone()
        if reservation is not None and str(reservation["status"]) == "reserved":
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations
                SET reserved_usd=0,status='released',expires_at=NULL,
                    released_reason=?,updated_at=?
                WHERE processing_key=? AND status='reserved'
                """,
                (error.code, iso_utc(at), key),
            )
        conn.execute(
            """
            UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
            SET state=?,lease_owner=NULL,lease_until=NULL,last_error_code=?,
                completed_at=COALESCE(completed_at,?),updated_at=?
            WHERE processing_key=?
            """,
            (
                STATE_TERMINAL_ERROR,
                error.code,
                iso_utc(at),
                iso_utc(at),
                key,
            ),
        )
        self._audit(
            conn,
            aggregate_type="processing_job",
            aggregate_id=key,
            event_type="owner_policy_unsafe_public_reply_terminalized",
            actor_type="policy" if source == "primary_completion" else "recovery",
            actor_id=_clean_text(actor_id),
            details={
                "error_code": error.code,
                "source": source,
                "semantic_error": dict(error.evidence),
                "source_evidence": dict(source_evidence or {}),
                "reservation_status": (
                    str(reservation["status"]) if reservation is not None else None
                ),
                "settled_cost_usd": (
                    str(reservation["actual_cost_usd"])
                    if reservation is not None
                    and str(reservation["status"]) == "settled"
                    else None
                ),
                "provider_call_started_at": (
                    reservation["provider_call_started_at"]
                    if reservation is not None
                    else None
                ),
                "publication_jobs": 0,
                "wb_post_attempts": 0,
                "provider_calls_replayed": 0,
            },
            at=at,
            previous_state=str(current["state"]),
            next_state=STATE_TERMINAL_ERROR,
        )
        stored = conn.execute(
            "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
            (key,),
        ).fetchone()
        return dict(stored)

    @staticmethod
    def _completed_node_evidence(
        conn: sqlite3.Connection,
        processing_key_value: str,
    ) -> dict[str, Any] | None:
        rows = conn.execute(
            """
            SELECT rowid,created_at,details_json
            FROM sheet_vitrina_v1_wb_autoanswers_audit_events
            WHERE aggregate_id=? AND event_type='frozen_node_event'
            ORDER BY rowid
            """,
            (_clean_text(processing_key_value),),
        ).fetchall()
        candidates: list[dict[str, Any]] = []
        current_batch = ""
        route: str | None = None
        for row in rows:
            try:
                details = json.loads(str(row["details_json"] or "{}"))
            except json.JSONDecodeError:
                continue
            invocation_id = _clean_text(details.get("invocation_id"))
            try:
                index = int(details.get("index"))
            except (TypeError, ValueError):
                index = -1
            # New events carry an explicit invocation identity.  Legacy events
            # are segmented by their index reset, which preserves the original
            # append order even when multiple attempts share one timestamp.
            batch = invocation_id or current_batch
            if invocation_id:
                if batch != current_batch:
                    current_batch = batch
                    route = None
            elif not current_batch or index == 0:
                current_batch = f"legacy:{row['rowid']}:{row['created_at']}"
                route = None
            event = details.get("event") if isinstance(details.get("event"), Mapping) else {}
            payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
            if event.get("type") == "route_guard" and payload.get("final_route"):
                route = _clean_text(payload.get("final_route"))
            if event.get("type") == "job_complete":
                reply = str(payload.get("final_reply") or "").strip()
                outcome = str(payload.get("outcome") or "")
                if route and reply and outcome in {"ready", "fallback"}:
                    candidates.append(
                        {
                            "invocation_id": current_batch,
                            "route": route,
                            "reply": reply,
                            "reply_sha256": final_reply_hash(reply),
                            "outcome": outcome,
                            "model_call_count": int(payload.get("model_call_count") or 0),
                            "cost": payload.get("cost"),
                        }
                    )
        return candidates[-1] if candidates else None

    def recover_completed_node_result(
        self,
        processing_key_value: str,
        *,
        actor_id: str,
    ) -> dict[str, Any] | None:
        """Reuse an audited completed Node result without another provider call."""

        key = _clean_text(processing_key_value)
        now = self._now()
        with self.transaction() as conn:
            settings_row = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1"
            ).fetchone()
            if settings_row is None:
                raise AutoanswersRuntimeError("autoanswers settings missing", code="settings_missing")
            settings = _autoanswers_settings_from_row(settings_row, env=self.env)
            if settings.policy_version != DEFAULT_POLICY_VERSION:
                return None
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (key,),
            ).fetchone()
            evidence = self._completed_node_evidence(conn, key)
            feedback = (
                conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                    (job["feedback_id"],),
                ).fetchone()
                if job is not None
                else None
            )
            publication = (
                conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE processing_key=?",
                    (key,),
                ).fetchone()
                if job is not None
                else None
            )
            if job is None or evidence is None or feedback is None:
                return None
            if (
                evidence["outcome"] != "ready"
                or int(feedback["content_version"]) != int(job["content_version"])
                or str(feedback["content_version_hash"]) != str(job["content_version_hash"])
                or _feedback_row_officially_resolved(feedback)
                or publication is not None
            ):
                return None
            route = str(evidence["route"])
            reply = str(evidence["reply"])
            result: dict[str, Any] = {
                "final_route": route,
                "final_reply": reply,
                "case_code": None,
                "pipeline_result": {
                    "route": route,
                    "publication_action": "draft",
                    "recovered_from_append_only_audit": True,
                    "model_calls": evidence["model_call_count"],
                },
                "usage": {},
                "hard_gates_passed": True,
                "fallback_used": False,
                "media_uncertain": False,
                "node_contract_valid": True,
            }
            # Append-only recovery has no case code. It must not manufacture a
            # public invitation or turn a legacy generic draft into approval.
            try:
                result = apply_owner_policy(
                    feedback_id=str(job["feedback_id"]),
                    rating=int(feedback["rating"] or 0),
                    content_json=feedback["content_json"],
                    result=result,
                )
            except OwnerPolicyUnsafePublicReplyError as exc:
                return self._terminalize_owner_policy_unsafe_reply(
                    conn,
                    job=job,
                    error=exc,
                    actor_id=actor_id,
                    source="settled_audit_recovery",
                    at=now,
                    source_evidence={
                        "source_invocation_id": evidence["invocation_id"],
                        "source_reply_sha256": evidence["reply_sha256"],
                        "source_model_calls": evidence["model_call_count"],
                    },
                )
            route = str(result["final_route"])
            reply = str(result["final_reply"])
            reply_sha = final_reply_hash(reply)
            # Append-only evidence lacks the complete current classifier context.
            # Preserve the paid draft for a human, never synthesize auto-approval.
            next_state = STATE_NEEDS_REVIEW
            review_reasons = ["recovered_decision_requires_review"]
            if route == "seller_chat":
                review_reasons.append("seller_chat_review_only")
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                SET state=?,enable_epoch=?,policy_epoch=?,policy_version=?,processing_kind=?,
                    final_route=?,case_code=NULL,final_reply=?,final_reply_sha256=?,result_json=?,
                    hard_gates_passed=1,fallback_used=0,media_uncertain=0,node_contract_valid=1,
                    lease_owner=NULL,lease_until=NULL,regeneration_required=0,
                    regeneration_reason=NULL,review_reasons_json=?,last_error_code=NULL,
                    completed_at=?,updated_at=?
                WHERE processing_key=?
                """,
                (
                    next_state,
                    settings.enable_epoch,
                    settings.policy_epoch,
                    settings.policy_version,
                    PROCESSING_KIND_FROZEN_AI,
                    route,
                    reply,
                    reply_sha,
                    canonical_json(result),
                    canonical_json(review_reasons),
                    iso_utc(now),
                    iso_utc(now),
                    key,
                ),
            )
            adopted = dict(job)
            adopted.update(
                {
                    "enable_epoch": settings.enable_epoch,
                    "policy_epoch": settings.policy_epoch,
                    "policy_version": settings.policy_version,
                    "final_route": route,
                    "final_reply": reply,
                    "final_reply_sha256": reply_sha,
                }
            )
            if next_state == STATE_APPROVED:
                self._create_publication_job(
                    conn,
                    job=adopted,
                    reply=reply,
                    reply_sha=reply_sha,
                    request_source="automatic",
                    requested_by=None,
                    mode_at_enqueue=settings.mode,
                    manual_edit_revision=None,
                    at=now,
                )
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=key,
                event_type="node_result_recovered_without_provider_call",
                actor_type="recovery",
                actor_id=_clean_text(actor_id),
                details={
                    "source_invocation_id": evidence["invocation_id"],
                    "source_reply_sha256": evidence["reply_sha256"],
                    "reply_sha256": reply_sha,
                    "route": route,
                    "model_calls_replayed": 0,
                    "source_model_calls": evidence["model_call_count"],
                },
                at=now,
                previous_state=str(job["state"]),
                next_state=next_state,
            )
            stored = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (key,),
            ).fetchone()
            return dict(stored)

    def schedule_safe_public_recovery(
        self,
        processing_key_value: str,
        *,
        error_code: str,
        actor_id: str,
    ) -> dict[str, Any]:
        """Replace a proven non-ambiguous technical dead end with zero-cost work."""

        settings = self.settings()
        if settings.policy_version != DEFAULT_POLICY_VERSION:
            raise AutoanswersRuntimeError(
                "safe-public recovery policy is not active",
                code="safe_public_policy_inactive",
            )
        code = _clean_text(error_code)
        if code not in {"reservation_missing", "stale_content_version", "node_invalid_json_repeated"}:
            raise AutoanswersRuntimeError(
                "technical failure is not safe-template eligible",
                code="safe_public_recovery_ineligible",
            )
        key = _clean_text(processing_key_value)
        now = self._now()
        with self.transaction() as conn:
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (key,),
            ).fetchone()
            feedback = (
                conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                    (job["feedback_id"],),
                ).fetchone()
                if job is not None
                else None
            )
            if job is None or feedback is None:
                raise AutoanswersRuntimeError("processing job not found", code="job_not_found")
            if (
                int(feedback["content_version"]) != int(job["content_version"])
                or str(feedback["content_version_hash"]) != str(job["content_version_hash"])
                or _feedback_row_officially_resolved(feedback)
            ):
                raise AutoanswersRuntimeError("feedback is not current", code="stale_content_version")
            publication = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE processing_key=?",
                (key,),
            ).fetchone()
            if publication is not None:
                raise AutoanswersRuntimeError(
                    "publication evidence must be reconciled first",
                    code="publication_already_exists",
                )
            reservation = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations WHERE processing_key=?",
                (key,),
            ).fetchone()
            if reservation is not None and str(reservation["status"]) == "reserved" and reservation[
                "provider_call_started_at"
            ]:
                raise AutoanswersRuntimeError(
                    "provider outcome is ambiguous",
                    code="provider_boundary_uncertain",
                )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations
                SET reserved_usd=0,status=CASE WHEN status='reserved' THEN 'released' ELSE status END,
                    expires_at=NULL,released_reason=CASE WHEN status='reserved' THEN 'safe_public_recovery' ELSE released_reason END,
                    updated_at=?
                WHERE processing_key=?
                """,
                (iso_utc(now), key),
            )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                SET state=?,processing_kind=?,enable_epoch=?,policy_epoch=?,policy_version=?,
                    trigger_source='bounded_safe_recovery',available_at=?,lease_owner=NULL,
                    lease_until=NULL,retry_stage=NULL,last_error_code=?,completed_at=NULL,
                    regeneration_required=0,regeneration_reason=NULL,updated_at=?
                WHERE processing_key=?
                """,
                (
                    STATE_QUEUED,
                    PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE,
                    settings.enable_epoch,
                    settings.policy_epoch,
                    settings.policy_version,
                    iso_utc(now),
                    code,
                    iso_utc(now),
                    key,
                ),
            )
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=key,
                event_type="safe_public_recovery_queued",
                actor_type="recovery",
                actor_id=_clean_text(actor_id),
                details={"source_error_code": code, "model_calls": 0},
                at=now,
                previous_state=str(job["state"]),
                next_state=STATE_QUEUED,
            )
            return dict(
                conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                    (key,),
                ).fetchone()
            )

    def complete_media_uncertainty(
        self,
        processing_key_value: str,
        *,
        uncertainty: Sequence[Any],
        worker_id: str,
    ) -> dict[str, Any]:
        """Fail closed before any paid AI call when required media is unavailable."""

        now = self._now()
        codes = sorted({_clean_text(item) for item in uncertainty if _clean_text(item)})
        with self.transaction() as conn:
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (processing_key_value,),
            ).fetchone()
            if job is None:
                raise AutoanswersRuntimeError("processing job not found", code="job_not_found")
            if str(job["state"]) != STATE_PROCESSING:
                raise AutoanswersRuntimeError("processing job is not claimed", code="job_not_processing")
            assert_transition(STATE_PROCESSING, STATE_NEEDS_REVIEW)
            reasons = ["media_uncertain", "regeneration_required"]
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                SET state=?, media_uncertain=1, regeneration_required=1,
                    regeneration_reason='media_fetch_failed',
                    review_reasons_json=?, result_json=NULL,
                    final_route=NULL, case_code=NULL, final_reply=NULL,
                    final_reply_sha256=NULL, hard_gates_passed=NULL,
                    fallback_used=NULL, node_contract_valid=NULL,
                    lease_owner=NULL, lease_until=NULL, completed_at=?, updated_at=?
                WHERE processing_key=?
                """,
                (
                    STATE_NEEDS_REVIEW,
                    canonical_json(reasons),
                    iso_utc(now),
                    iso_utc(now),
                    processing_key_value,
                ),
            )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations
                SET reserved_usd=0, actual_cost_usd=0, status='released', updated_at=?
                WHERE processing_key=?
                """,
                (iso_utc(now), processing_key_value),
            )
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=processing_key_value,
                event_type="media_uncertainty_blocked_ai",
                actor_type="worker",
                actor_id=_clean_text(worker_id),
                details={"uncertainty_codes": codes, "model_calls": 0},
                at=now,
                previous_state=STATE_PROCESSING,
                next_state=STATE_NEEDS_REVIEW,
            )
            return dict(
                conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                    (processing_key_value,),
                ).fetchone()
            )

    def complete_generation(
        self,
        processing_key_value: str,
        *,
        result: Mapping[str, Any],
        worker_id: str,
    ) -> dict[str, Any]:
        settings = self.settings()
        reply = str(result.get("final_reply") or "").strip()
        route = _clean_text(result.get("final_route"))
        if not reply or not route:
            raise AutoanswersRuntimeError("AI result misses final_reply/final_route", code="invalid_ai_result")
        hard_gates_passed = bool(result.get("hard_gates_passed"))
        fallback_used = bool(result.get("fallback_used"))
        media_uncertain = bool(result.get("media_uncertain"))
        node_contract_valid = bool(result.get("node_contract_valid"))
        now = self._now()
        with self.transaction() as conn:
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (processing_key_value,),
            ).fetchone()
            if job is None:
                raise AutoanswersRuntimeError("processing job not found", code="job_not_found")
            if str(job["state"]) != STATE_PROCESSING:
                raise AutoanswersRuntimeError("processing job is not claimed", code="job_not_processing")
            feedback = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                (job["feedback_id"],),
            ).fetchone()
            stale = feedback is None or int(feedback["content_version"]) != int(job["content_version"])
            external_answer = _feedback_row_officially_resolved(feedback)
            stored_result = dict(result)
            if (settings.policy_version == DEFAULT_POLICY_VERSION and feedback is not None
                    and job["processing_kind"] != PROCESSING_KIND_RATING_ONLY_TEMPLATE):
                before_policy_route = route
                before_policy_reply_sha = final_reply_hash(reply)
                try:
                    stored_result = apply_owner_policy(
                        feedback_id=str(job["feedback_id"]),
                        rating=int(feedback["rating"] or 0),
                        content_json=feedback["content_json"],
                        result=stored_result,
                    )
                except OwnerPolicyUnsafePublicReplyError as exc:
                    return self._terminalize_owner_policy_unsafe_reply(
                        conn,
                        job=job,
                        error=exc,
                        actor_id=worker_id,
                        source="primary_completion",
                        at=now,
                        source_evidence={
                            "source_route": before_policy_route,
                            "source_reply_sha256": before_policy_reply_sha,
                        },
                    )
                route = str(stored_result["final_route"])
                reply = str(stored_result["final_reply"])
                fallback_used = bool(stored_result.get("fallback_used"))
                owner_evidence = dict(stored_result.get("server_owner_policy") or {})
                self._audit(
                    conn,
                    aggregate_type="processing_job",
                    aggregate_id=processing_key_value,
                    event_type="owner_policy_v6_evaluated",
                    actor_type="policy",
                    actor_id=settings.policy_version,
                    details={
                        "source_route": before_policy_route,
                        "source_reply_sha256": before_policy_reply_sha,
                        "decision_revision": owner_evidence.get("decision_revision"),
                        "publication_route": route,
                        "reply_changed": before_policy_reply_sha != final_reply_hash(reply),
                        "reason": owner_evidence.get("reason"),
                        "hard_return_reasons": owner_evidence.get("hard_return_reasons") or [],
                        "template_id": owner_evidence.get("template_id"),
                        "unfortunately_action": owner_evidence.get("unfortunately_action"),
                        "model_calls": 0,
                    },
                    at=now,
                )
            review_draft = self._requires_draft_approval(conn, processing_key_value)
            if (
                not review_draft and settings.policy_version == DEFAULT_POLICY_VERSION
                and settings.mode in {MODE_AUTO_SAFE, MODE_AUTO_ALL}
                and route == "seller_chat"
            ):
                try:
                    stored_result = promote_chat_invitation(stored_result)
                except ValueError:
                    pass  # Unsafe or incomplete invitation remains review-only.
                else:
                    route = str(stored_result["final_route"])
                    reply = str(stored_result["final_reply"])
                    self._audit(
                        conn, aggregate_type="processing_job", aggregate_id=processing_key_value,
                        event_type="seller_chat_invitation_promoted_to_public",
                        actor_type="policy", actor_id=settings.policy_version,
                        details={"reply_sha256": final_reply_hash(reply), "operator_handoff": False},
                        at=now,
                    )
            result_json = canonical_json(stored_result)
            reply_sha = final_reply_hash(reply)
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                SET state=?, final_route=?, case_code=?, final_reply=?, final_reply_sha256=?,
                    result_json=?, hard_gates_passed=?, fallback_used=?,
                    last_error_code=CASE WHEN last_error_code='followup_history_missing' THEN NULL ELSE last_error_code END,
                    media_uncertain=?, node_contract_valid=?,
                    regeneration_required=?, regeneration_reason=?, lease_owner=NULL,
                    lease_until=NULL, completed_at=?, updated_at=?
                WHERE processing_key=?
                """,
                (
                    STATE_GENERATED,
                    route,
                    _clean_text(stored_result.get("case_code")) or None,
                    reply,
                    reply_sha,
                    result_json,
                    int(hard_gates_passed),
                    int(fallback_used),
                    int(media_uncertain),
                    int(node_contract_valid),
                    int(media_uncertain),
                    "media_fetch_failed" if media_uncertain else None,
                    iso_utc(now),
                    iso_utc(now),
                    processing_key_value,
                ),
            )
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=processing_key_value,
                event_type="generation_completed",
                actor_type="worker",
                actor_id=_clean_text(worker_id),
                details={"route": route, "reply_sha256": reply_sha},
                at=now,
                previous_state=STATE_PROCESSING,
                next_state=STATE_GENERATED,
            )
            review_reasons: list[str] = []
            if review_draft:
                review_reasons.append("owner_failure_draft_requires_approval")
            if not settings.effective_enabled:
                review_reasons.append(
                    "emergency_force_off" if settings.force_off else "master_switched_off_during_processing"
                )
            if feedback is not None:
                try:
                    self._check_followup_context(conn, feedback, stored_result)
                except AutoanswersRuntimeError as exc:
                    review_reasons.append(exc.code)
            if stale:
                review_reasons.append("stale_content_version")
            if external_answer:
                review_reasons.append("external_answer_present")
            if not node_contract_valid:
                review_reasons.append("node_contract_invalid")
            if not hard_gates_passed:
                review_reasons.append("hard_gate_failed")
            if fallback_used:
                review_reasons.append("fallback_used")
            if media_uncertain:
                review_reasons.append("media_uncertain")
                review_reasons.append("regeneration_required")
            if route == "seller_chat":
                review_reasons.append("seller_chat_review_only")

            next_state = STATE_GENERATED
            if review_reasons:
                next_state = STATE_NEEDS_REVIEW
            elif settings.mode in {MODE_MANUAL, MODE_DRAFT_ONLY}:
                next_state = STATE_GENERATED
            elif settings.mode == MODE_AUTO_SAFE:
                next_state = STATE_APPROVED if route in AUTO_SAFE_ROUTES else STATE_NEEDS_REVIEW
                if next_state == STATE_NEEDS_REVIEW:
                    review_reasons.append("route_not_in_auto_safe_allowlist")
            elif settings.mode == MODE_AUTO_ALL:
                next_state = STATE_APPROVED
            if next_state != STATE_GENERATED:
                assert_transition(STATE_GENERATED, next_state)
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                    SET state=?, review_reasons_json=?, updated_at=?
                    WHERE processing_key=?
                    """,
                    (next_state, canonical_json(review_reasons), iso_utc(now), processing_key_value),
                )
                self._audit(
                    conn,
                    aggregate_type="processing_job",
                    aggregate_id=processing_key_value,
                    event_type="publication_policy_decided",
                    actor_type="policy",
                    actor_id=settings.policy_version,
                    details={"mode": settings.mode, "review_reasons": review_reasons},
                    at=now,
                    previous_state=STATE_GENERATED,
                    next_state=next_state,
                )
            if next_state == STATE_APPROVED:
                sweep = conn.execute(
                    """
                    SELECT sweep_id,transition_run_id,target_mode
                    FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps
                    WHERE policy_epoch=?
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (settings.policy_epoch,),
                ).fetchone()
                active_run_id = (
                    str(sweep["transition_run_id"] or sweep["sweep_id"])
                    if sweep is not None
                    else ""
                )
                priority_bucket = self._automatic_priority_bucket(
                    conn,
                    transition_run_id=active_run_id or None,
                    policy_epoch=settings.policy_epoch,
                    target_mode=(
                        str(sweep["target_mode"])
                        if sweep is not None
                        else settings.mode
                    ),
                )
                feedback_bucket = (
                    int(feedback["rating"])
                    if feedback is not None
                    and str(feedback["content_classification"])
                    == CONTENT_CLASS_CONTENT_BEARING
                    and feedback["rating"] is not None
                    and 1 <= int(feedback["rating"]) <= 5
                    else AUTOMATIC_PRIORITY_INDETERMINATE
                    if feedback is not None
                    and str(feedback["content_classification"])
                    in {
                        CONTENT_CLASS_CONTENT_BEARING,
                        CONTENT_CLASS_INDETERMINATE,
                    }
                    else AUTOMATIC_PRIORITY_RATING_ONLY
                )
                enqueue_now = (
                    not active_run_id
                    or str(job["transition_run_id"] or "") != active_run_id
                    or priority_bucket is None
                    or int(job["attempts"]) > 1
                    or feedback_bucket == priority_bucket
                    or (parse_timestamp(feedback["first_seen_at"]) or now) <= now - QUEUE_PROMOTION
                )
                if enqueue_now:
                    self._create_publication_job(
                        conn,
                        job=job,
                        reply=reply,
                        reply_sha=reply_sha,
                        request_source="automatic",
                        requested_by=None,
                        mode_at_enqueue=settings.mode,
                        manual_edit_revision=None,
                        at=now,
                    )
                else:
                    self._audit(
                        conn,
                        aggregate_type="processing_job",
                        aggregate_id=processing_key_value,
                        event_type="publication_enqueue_deferred_by_priority",
                        actor_type="policy",
                        actor_id=settings.policy_version,
                        details={
                            "current_priority_bucket": priority_bucket,
                            "feedback_priority_bucket": feedback_bucket,
                            "transition_run_id": active_run_id,
                        },
                        at=now,
                        previous_state=STATE_APPROVED,
                        next_state=STATE_APPROVED,
                    )
            stored = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (processing_key_value,),
            ).fetchone()
            return dict(stored)

    def record_processing_terminal(
        self,
        processing_key_value: str,
        *,
        error_code: str,
        worker_id: str,
        diagnostics: Mapping[str, Any] | None = None,
    ) -> None:
        final_state = (STATE_NEEDS_REVIEW if error_code in OWNER_REVIEW_ERRORS else STATE_TERMINAL_ERROR)
        details = {"error_code": error_code}
        if final_state == STATE_NEEDS_REVIEW and diagnostics:
            details["owner_failure"] = _owner_failure_evidence(diagnostics)
        now = self._now()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (processing_key_value,),
            ).fetchone()
            if row is None:
                raise AutoanswersRuntimeError("processing job not found", code="job_not_found")
            assert_transition(str(row["state"]), final_state)
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                SET state=?, lease_owner=NULL, lease_until=NULL, last_error_code=?,
                    completed_at=?, updated_at=? WHERE processing_key=?
                """,
                (final_state, _clean_text(error_code), iso_utc(now), iso_utc(now), processing_key_value),
            )
            reservation = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations WHERE processing_key=?",
                (processing_key_value,),
            ).fetchone()
            if reservation and reservation["status"] == "reserved":
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_autoanswers_budget_reservations
                    SET reserved_usd=0, status='released',
                        expires_at=NULL, released_reason='terminal_error_without_usage', updated_at=?
                    WHERE processing_key=?
                    """,
                    (iso_utc(now), processing_key_value),
                )
            code = _clean_text(error_code)
            if (
                code == "node_timeout"
                or code == "node_invalid_json"
                or code.startswith("node_process_exit_")
            ):
                self._set_stop_reason(conn, "budget_state_unknown", details={"code": code}, at=now)
            elif "insufficient_quota" in code.casefold():
                self._set_stop_reason(conn, "openai_quota_exhausted", details={"code": code}, at=now)
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=processing_key_value,
                event_type="processing_needs_review" if final_state == STATE_NEEDS_REVIEW else "processing_terminal_error",
                actor_type="worker",
                actor_id=_clean_text(worker_id),
                details=details,
                at=now,
                previous_state=str(row["state"]),
                next_state=final_state,
            )

    def _create_publication_job(
        self,
        conn: sqlite3.Connection,
        *,
        job: Mapping[str, Any],
        reply: str,
        reply_sha: str,
        request_source: str,
        requested_by: str | None,
        mode_at_enqueue: str,
        manual_edit_revision: int | None,
        at: datetime,
    ) -> str:
        if self._requires_draft_approval(conn, job["processing_key"]) and (
            request_source not in {"manual", "review_approval"} or not requested_by
        ):
            raise AutoanswersRuntimeError("draft requires individual approval", code="owner_draft_requires_approval")
        pub_key = publication_key(str(job["feedback_id"]), int(job["content_version"]), reply_sha)
        conn.execute(
            """
            INSERT OR IGNORE INTO sheet_vitrina_v1_wb_publication_jobs(
                publication_key, processing_key, feedback_id, content_version,
                content_version_hash, exact_reply, normalized_reply_sha256,
                state, available_at, attempts, request_source, requested_by,
                mode_at_enqueue, manual_edit_revision, policy_epoch,
                transition_run_id, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?)
            """,
            (
                pub_key,
                job["processing_key"],
                job["feedback_id"],
                job["content_version"],
                job["content_version_hash"],
                reply,
                reply_sha,
                STATE_APPROVED,
                iso_utc(at),
                _clean_text(request_source),
                _clean_text(requested_by) or None,
                mode_at_enqueue,
                manual_edit_revision,
                int(job["policy_epoch"] or 0),
                dict(job).get("transition_run_id"),
                iso_utc(at),
                iso_utc(at),
            ),
        )
        stored = conn.execute(
            "SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE feedback_id=? AND content_version=?",
            (job["feedback_id"], job["content_version"]),
        ).fetchone()
        if stored is None:
            raise AutoanswersRuntimeError("publication job was not persisted", code="publication_persist_failed")
        if str(stored["publication_key"]) != pub_key:
            raise AutoanswersRuntimeError(
                "a publication already exists for this feedback version",
                code="publication_already_exists",
            )
        return pub_key

    def manual_guard_context(self, processing_key_value: str) -> dict[str, Any]:
        settings = self.assert_effective_on(operation="manual reply validation")
        if settings.mode != MODE_MANUAL:
            raise AutoanswersRuntimeError("manual mode is required", code="manual_mode_required")
        with closing(self._connect()) as conn:
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (_clean_text(processing_key_value),),
            ).fetchone()
            if job is None:
                raise AutoanswersRuntimeError("processing job not found", code="job_not_found")
            feedback = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                (job["feedback_id"],),
            ).fetchone()
        if str(job["state"]) not in {STATE_GENERATED, STATE_NEEDS_REVIEW}:
            raise AutoanswersRuntimeError("job is not ready for review", code="invalid_approval_state")
        if feedback is None or int(feedback["content_version"]) != int(job["content_version"]):
            raise AutoanswersRuntimeError("stale feedback version", code="stale_content_version")
        if str(feedback["content_version_hash"]) != str(job["content_version_hash"]):
            raise AutoanswersRuntimeError("stale feedback hash", code="stale_content_hash")
        if _feedback_row_officially_resolved(feedback):
            raise AutoanswersRuntimeError(
                "WB already has an answer or processed disposition",
                code="external_answer_present",
            )
        if not bool(job["node_contract_valid"]) or not bool(job["hard_gates_passed"]):
            raise AutoanswersRuntimeError("hard gates did not pass", code="hard_gate_failed")
        if bool(job["fallback_used"]) or bool(job["media_uncertain"]):
            raise AutoanswersRuntimeError("uncertain result cannot be published", code="uncertain_result")
        if bool(job["regeneration_required"]):
            raise AutoanswersRuntimeError("media-aware regeneration is required", code="regeneration_required")
        result = json.loads(str(job["result_json"] or "{}"))
        pipeline = result.get("pipeline_result") if isinstance(result.get("pipeline_result"), Mapping) else {}
        return {
            "processing_key": str(job["processing_key"]),
            "feedback_id": str(job["feedback_id"]),
            "content_version": int(job["content_version"]),
            "route": str(job["final_route"] or ""),
            "case_code": str(job["case_code"]) if job["case_code"] else None,
            "primary_issue": str(pipeline.get("primary_issue")) if pipeline.get("primary_issue") else None,
        }

    def save_manual_reply_review(
        self,
        processing_key_value: str,
        *,
        reply: str,
        guard_passed: bool,
        guard_errors: Sequence[str],
        actor_id: str,
    ) -> dict[str, Any]:
        context = self.manual_guard_context(processing_key_value)
        exact_reply = str(reply or "").strip()
        if not exact_reply:
            raise ValueError("reply is required")
        now = self._now()
        digest = final_reply_hash(exact_reply)
        with self.transaction() as conn:
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (processing_key_value,),
            ).fetchone()
            if job is None:
                raise AutoanswersRuntimeError("processing job not found", code="job_not_found")
            if conn.execute(
                "SELECT 1 FROM sheet_vitrina_v1_wb_publication_jobs WHERE feedback_id=? AND content_version=?",
                (job["feedback_id"], job["content_version"]),
            ).fetchone():
                raise AutoanswersRuntimeError("publication is already queued", code="publication_already_exists")
            previous = str(job["state"])
            next_state = previous
            if not guard_passed and previous == STATE_GENERATED:
                next_state = STATE_NEEDS_REVIEW
            revision = int(job["manual_edit_revision"] or 0) + 1
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                SET state=?, manual_reply=?, manual_reply_sha256=?, manual_guard_passed=?,
                    manual_guard_errors_json=?, manual_reviewed_by=?, manual_reviewed_at=?,
                    manual_edit_revision=?, policy_epoch=?, updated_at=?
                WHERE processing_key=?
                """,
                (
                    next_state,
                    exact_reply,
                    digest,
                    int(bool(guard_passed)),
                    canonical_json([_clean_text(item) for item in guard_errors]),
                    _clean_text(actor_id),
                    iso_utc(now),
                    revision,
                    self.settings().policy_epoch,
                    iso_utc(now),
                    processing_key_value,
                ),
            )
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=processing_key_value,
                event_type="manual_reply_guarded",
                actor_type="user",
                actor_id=_clean_text(actor_id),
                details={
                    "reply_sha256": digest,
                    "guard_passed": bool(guard_passed),
                    "guard_errors": list(guard_errors),
                    "manual_edit_revision": revision,
                    "route": context["route"],
                },
                at=now,
                previous_state=previous,
                next_state=next_state,
            )
            stored = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (processing_key_value,),
            ).fetchone()
        return dict(stored)

    @staticmethod
    def _validate_reviewed_reply(job: Mapping[str, Any], feedback: Mapping[str, Any], reply: str) -> None:
        """Old approvals cannot grandfather a superseded seller-chat invitation."""
        route = str(job["final_route"] or "")
        if route == ROUTE_RATING_ONLY_TEMPLATE:
            return
        # A manual edit can change prose, but does not authorize carrying an
        # obsolete decision, case code or unverified route into a new write.
        source = dict(job)
        try:
            result = _mapping(json.loads(str(source.get("result_json") or "{}")))
            proof = _mapping(result.get("server_owner_policy"))
            validated = _mapping(proof.get("final_validation"))
            if source.get("processing_kind") == PROCESSING_KIND_FROZEN_AI and not (
                proof.get("decision_revision") == validated.get("decision_revision") == OWNER_DECISION_REVISION
                and proof.get("policy_version") == validated.get("policy_version") == DEFAULT_POLICY_VERSION
                and validated.get("publication_route") == route and validated.get("errors") == []
                and result.get("final_route") == route and result.get("case_code") == job["case_code"]
                and result.get("final_reply") == source.get("final_reply")
                and validated.get("reply_sha256") == sha256_text(str(source.get("final_reply") or ""))
            ):
                raise AutoanswersRuntimeError("reviewed reply requires current policy", code="owner_final_validation_invalid")
            validate_final_owner_policy(
                result={**result, "final_route": route, "case_code": job["case_code"], "final_reply": reply},
                content_json=feedback["content_json"],
            )
        except (OwnerPolicyUnsafePublicReplyError, TypeError, ValueError) as exc:
            raise AutoanswersRuntimeError("reviewed reply conflicts with current policy",
                                          code="owner_final_validation_invalid") from exc

    def approve_for_publication(
        self,
        processing_key_value: str,
        *,
        actor_id: str,
        confirmed: bool = False,
        expected_reply_sha256: str | None = None,
    ) -> dict[str, Any]:
        settings = self.assert_effective_on(operation="manual publication approval")
        if not confirmed:
            raise AutoanswersRuntimeError("explicit publication confirmation is required", code="confirmation_required")
        now = self._now()
        with self.transaction() as conn:
            job = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
                (processing_key_value,),
            ).fetchone()
            if job is None:
                raise AutoanswersRuntimeError("processing job not found", code="job_not_found")
            if str(job["state"]) not in {STATE_GENERATED, STATE_NEEDS_REVIEW}:
                raise AutoanswersRuntimeError("job cannot be approved", code="invalid_approval_state")
            if self._has_unconfirmed_write(conn, job["feedback_id"]):
                raise AutoanswersRuntimeError(
                    "a started publication can only be reconciled",
                    code="publication_already_started",
                )
            feedback = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                (job["feedback_id"],),
            ).fetchone()
            if feedback is None or int(feedback["content_version"]) != int(job["content_version"]):
                raise AutoanswersRuntimeError("stale feedback version", code="stale_content_version")
            if _feedback_row_officially_resolved(feedback):
                raise AutoanswersRuntimeError(
                    "WB already has an answer or processed disposition",
                    code="external_answer_present",
                )
            if not bool(job["node_contract_valid"]) or not bool(job["hard_gates_passed"]):
                raise AutoanswersRuntimeError("hard gates did not pass", code="hard_gate_failed")
            if bool(job["fallback_used"]) or bool(job["media_uncertain"]):
                raise AutoanswersRuntimeError("uncertain result cannot be published", code="uncertain_result")
            if bool(job["regeneration_required"]):
                raise AutoanswersRuntimeError("media-aware regeneration is required", code="regeneration_required")
            is_manual_mode = settings.mode == MODE_MANUAL
            reply = str((job["manual_reply"] if is_manual_mode else job["final_reply"]) or "")
            reply_sha = str((job["manual_reply_sha256"] if is_manual_mode else job["final_reply_sha256"]) or "")
            if is_manual_mode:
                if not bool(job["manual_guard_passed"]) or not job["manual_reviewed_by"]:
                    raise AutoanswersRuntimeError("manual reply has not passed final guards", code="manual_guard_required")
                if not expected_reply_sha256 or str(expected_reply_sha256) != reply_sha:
                    raise AutoanswersRuntimeError("reviewed reply hash changed", code="manual_reply_hash_mismatch")
            elif expected_reply_sha256 or self._requires_draft_approval(conn, processing_key_value):
                # The processing key survives draft recovery. Confirm the actual
                # displayed text, including whitespace, never a stale open card.
                if expected_reply_sha256 != sha256_text(reply):
                    raise AutoanswersRuntimeError("reviewed draft changed", code="reviewed_reply_changed")
            if not reply or final_reply_hash(reply) != reply_sha:
                raise AutoanswersRuntimeError("reviewed reply hash is invalid", code="publication_reply_hash_mismatch")
            self._check_followup_context(conn, feedback, json.loads(job["result_json"] or "{}"))
            self._validate_reviewed_reply(job, feedback, reply)
            previous = str(job["state"])
            assert_transition(previous, STATE_APPROVED)
            conn.execute(
                "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?, approved_by=?, approved_at=?, updated_at=? WHERE processing_key=?",
                (STATE_APPROVED, _clean_text(actor_id), iso_utc(now), iso_utc(now), processing_key_value),
            )
            pub_key = self._create_publication_job(
                conn,
                job=job,
                reply=reply,
                reply_sha=reply_sha,
                request_source="manual" if is_manual_mode else "review_approval",
                requested_by=_clean_text(actor_id),
                mode_at_enqueue=settings.mode,
                manual_edit_revision=int(job["manual_edit_revision"] or 0) if is_manual_mode else None,
                at=now,
            )
            self._audit(
                conn,
                aggregate_type="processing_job",
                aggregate_id=processing_key_value,
                event_type="manually_approved",
                actor_type="user",
                actor_id=_clean_text(actor_id),
                details={"publication_key": pub_key},
                at=now,
                previous_state=previous,
                next_state=STATE_APPROVED,
            )
            return dict(
                conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE publication_key=?",
                    (pub_key,),
                ).fetchone()
            )

    def claim_missing_readback(self, *, worker_id: str) -> dict[str, Any] | None:
        """Lease one outstanding WB verification without consuming the normal publication slot."""
        now = self._now()
        with self.transaction() as conn:
            row = conn.execute(
                """SELECT p.* FROM sheet_vitrina_v1_wb_publication_jobs p
                   WHERE p.state='needs_review' AND p.last_error_code IN ('readback_answer_missing','readback_answer_moderating')
                     AND p.write_started_at IS NOT NULL AND p.attempts>0 AND p.available_at<=?
                     AND EXISTS(SELECT 1 FROM sheet_vitrina_v1_wb_publication_attempts a
                                WHERE a.publication_key=p.publication_key)
                   ORDER BY p.available_at,p.publication_key LIMIT 1""", (iso_utc(now),),
            ).fetchone()
            if row is None:
                return None
            until = iso_utc(now + timedelta(seconds=DEFAULT_LEASE_SECONDS))
            conn.execute(
                """UPDATE sheet_vitrina_v1_wb_publication_jobs SET state='publish_pending_readback',
                   lease_owner=?,lease_until=?,available_at=?,updated_at=? WHERE publication_key=?""",
                (worker_id, until, until, iso_utc(now), row["publication_key"]),
            )
            return {**dict(row), "state": STATE_PUBLISH_PENDING_READBACK, "lease_owner": worker_id,
                    "lease_until": until, "available_at": until}

    def claim_publication_job(self, *, worker_id: str, lease_seconds: int = DEFAULT_LEASE_SECONDS) -> dict[str, Any] | None:
        """Allow mandatory GET readback while OFF, but never claim a new write."""

        now = self._now()
        lease_until = now + timedelta(seconds=max(1, int(lease_seconds)))
        with self.transaction() as conn:
            stale_writes = conn.execute(
                """
                SELECT p.publication_key,p.processing_key,p.state
                FROM sheet_vitrina_v1_wb_publication_jobs p
                WHERE p.write_started_at IS NULL
                  AND p.state IN (?,?)
                  AND EXISTS(
                    SELECT 1 FROM sheet_vitrina_v1_wb_feedbacks f
                    WHERE f.feedback_id=p.feedback_id
                      AND (
                        f.content_version<>p.content_version OR
                        f.content_version_hash<>p.content_version_hash
                      )
                  )
                """,
                (STATE_APPROVED, STATE_PUBLISHING),
            ).fetchall()
            for stale in stale_writes:
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_publication_jobs
                    SET state=?, last_error_code='stale_content_version',
                        lease_owner=NULL, lease_until=NULL, updated_at=?
                    WHERE publication_key=?
                    """,
                    (STATE_NEEDS_REVIEW, iso_utc(now), stale["publication_key"]),
                )
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                    SET state=?, last_error_code='stale_content_version', updated_at=?
                    WHERE processing_key=?
                    """,
                    (STATE_NEEDS_REVIEW, iso_utc(now), stale["processing_key"]),
                )
                self._audit(
                    conn,
                    aggregate_type="publication_job",
                    aggregate_id=str(stale["publication_key"]),
                    event_type="publication_quarantined",
                    actor_type="worker",
                    actor_id=_clean_text(worker_id),
                    details={"code": "stale_content_version"},
                    at=now,
                    previous_state=str(stale["state"]),
                    next_state=STATE_NEEDS_REVIEW,
                )
            row = conn.execute(
                """
                SELECT * FROM sheet_vitrina_v1_wb_publication_jobs
                WHERE (
                    (state=? AND available_at<=? AND (lease_until IS NULL OR lease_until<=?)) OR
                    (state=? AND retry_stage='readback' AND available_at<=?) OR
                    (state=? AND write_started_at IS NOT NULL AND lease_until<=?)
                )
                ORDER BY created_at, publication_key LIMIT 1
                """,
                (
                    STATE_PUBLISH_PENDING_READBACK,
                    iso_utc(now),
                    iso_utc(now),
                    STATE_RETRYABLE_ERROR,
                    iso_utc(now),
                    STATE_PUBLISHING,
                    iso_utc(now),
                ),
            ).fetchone()
            action = "readback"
            if row is None:
                settings_row = conn.execute(
                    "SELECT master_enabled,mode,policy_epoch FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1"
                ).fetchone()
                if not settings_row or not bool(settings_row["master_enabled"]) or _force_off_from_env(self.env):
                    return None
                sweep = conn.execute(
                    "SELECT sweep_id,transition_run_id,target_mode FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps WHERE policy_epoch=? ORDER BY created_at DESC LIMIT 1",
                    (int(settings_row["policy_epoch"]),),
                ).fetchone()
                active_run_id = (
                    str(sweep["transition_run_id"] or sweep["sweep_id"])
                    if sweep is not None
                    else ""
                )
                priority_bucket = self._automatic_priority_bucket(
                    conn,
                    transition_run_id=active_run_id or None,
                    policy_epoch=int(settings_row["policy_epoch"]),
                    target_mode=(str(sweep["target_mode"]) if sweep is not None else str(settings_row["mode"])),
                )
                if active_run_id and priority_bucket is not None:
                    ready = conn.execute(
                        f"""
                        SELECT j.*
                        FROM sheet_vitrina_v1_wb_autoanswer_jobs j
                        JOIN sheet_vitrina_v1_wb_feedbacks f
                          ON f.feedback_id=j.feedback_id
                         AND f.content_version=j.content_version
                         AND f.content_version_hash=j.content_version_hash
                        WHERE j.state=?
                          AND j.policy_epoch=?
                          AND j.transition_run_id=?
                          AND COALESCE(f.answer_text,'')=''
                          AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                          AND j.final_reply IS NOT NULL
                          AND j.final_reply_sha256 IS NOT NULL
                          AND NOT EXISTS(
                            SELECT 1
                            FROM sheet_vitrina_v1_wb_publication_jobs p
                            WHERE p.processing_key=j.processing_key
                          )
                          AND ({OVERDUE_SQL} OR (
                            CASE f.content_classification
                              WHEN ? THEN CASE WHEN f.rating BETWEEN 1 AND 5
                                               THEN f.rating ELSE ? END
                              WHEN ? THEN ?
                              ELSE ?
                            END
                          )=?)
                        ORDER BY {_automatic_priority_order_sql()}
                        LIMIT 1
                        """,
                        (
                            STATE_APPROVED,
                            int(settings_row["policy_epoch"]),
                            active_run_id,
                            iso_utc(now - QUEUE_PROMOTION),
                            CONTENT_CLASS_CONTENT_BEARING,
                            AUTOMATIC_PRIORITY_INDETERMINATE,
                            CONTENT_CLASS_INDETERMINATE,
                            AUTOMATIC_PRIORITY_INDETERMINATE,
                            AUTOMATIC_PRIORITY_RATING_ONLY,
                            priority_bucket,
                            iso_utc(now - QUEUE_PROMOTION),
                        ),
                    ).fetchone()
                    if ready is not None:
                        self._create_publication_job(
                            conn,
                            job=ready,
                            reply=str(ready["final_reply"]),
                            reply_sha=str(ready["final_reply_sha256"]),
                            request_source="automatic",
                            requested_by=None,
                            mode_at_enqueue=str(settings_row["mode"]),
                            manual_edit_revision=None,
                            at=now,
                        )
                row = conn.execute(
                    f"""
                    SELECT p.* FROM sheet_vitrina_v1_wb_publication_jobs p
                    JOIN sheet_vitrina_v1_wb_autoanswer_jobs j ON j.processing_key=p.processing_key
                    JOIN sheet_vitrina_v1_wb_feedbacks f
                      ON f.feedback_id=p.feedback_id AND f.content_version=p.content_version
                    WHERE (
                        (p.state=? AND p.available_at<=?) OR
                        (p.state=? AND p.write_started_at IS NULL AND p.lease_until<=?)
                    )
                      AND p.policy_epoch=?
                      AND COALESCE(f.answer_text,'')=''
                      AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                      AND (p.request_source='manual' OR ?='' OR p.transition_run_id=?)
                      AND (
                        p.request_source='manual'
                        OR j.attempts>1 OR p.last_error_code IS NOT NULL
                        OR {OVERDUE_SQL}
                        OR ?=''
                        OR (
                            CASE f.content_classification
                              WHEN ? THEN CASE WHEN f.rating BETWEEN 1 AND 5
                                               THEN f.rating ELSE ? END
                              WHEN ? THEN ?
                              ELSE ?
                            END
                        )=?
                      )
                    ORDER BY {_automatic_priority_order_sql(
                        manual_predicate="p.request_source='manual'",
                    )}
                    LIMIT 1
                    """,
                    (
                        STATE_APPROVED,
                        iso_utc(now),
                        STATE_PUBLISHING,
                        iso_utc(now),
                        int(settings_row["policy_epoch"]),
                        active_run_id,
                        active_run_id,
                        iso_utc(now - QUEUE_PROMOTION),
                        active_run_id,
                        CONTENT_CLASS_CONTENT_BEARING,
                        AUTOMATIC_PRIORITY_INDETERMINATE,
                        CONTENT_CLASS_INDETERMINATE,
                        AUTOMATIC_PRIORITY_INDETERMINATE,
                        AUTOMATIC_PRIORITY_RATING_ONLY,
                        priority_bucket,
                        iso_utc(now - QUEUE_PROMOTION),
                    ),
                ).fetchone()
                action = "write"
            if row is None:
                return None
            parent_id = ""
            if action == "write":
                try:
                    parent_id = self._assert_publication_invariants(conn, row)
                except AutoanswersRuntimeError as exc:
                    conn.execute(
                        """
                        UPDATE sheet_vitrina_v1_wb_publication_jobs
                        SET state=?, last_error_code=?, lease_owner=NULL, lease_until=NULL, updated_at=?
                        WHERE publication_key=?
                        """,
                        (STATE_NEEDS_REVIEW, exc.code, iso_utc(now), row["publication_key"]),
                    )
                    conn.execute(
                        "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?, last_error_code=?, updated_at=? WHERE processing_key=?",
                        (STATE_NEEDS_REVIEW, exc.code, iso_utc(now), row["processing_key"]),
                    )
                    self._audit(
                        conn,
                        aggregate_type="publication_job",
                        aggregate_id=str(row["publication_key"]),
                        event_type="publication_quarantined",
                        actor_type="worker",
                        actor_id=_clean_text(worker_id),
                        details={"reason": exc.code},
                        at=now,
                        previous_state=str(row["state"]),
                        next_state=STATE_NEEDS_REVIEW,
                    )
                    return None
                previous = str(row["state"])
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_publication_jobs
                    SET state=?, lease_owner=?, lease_until=?, updated_at=?
                    WHERE publication_key=?
                    """,
                    (STATE_PUBLISHING, _clean_text(worker_id), iso_utc(lease_until), iso_utc(now), row["publication_key"]),
                )
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?, updated_at=? WHERE processing_key=?",
                    (STATE_PUBLISHING, iso_utc(now), row["processing_key"]),
                )
                self._audit(
                    conn,
                    aggregate_type="publication_job",
                    aggregate_id=str(row["publication_key"]),
                    event_type="publication_claimed",
                    actor_type="worker",
                    actor_id=_clean_text(worker_id),
                    details={"lease_until": iso_utc(lease_until)},
                    at=now,
                    previous_state=previous,
                    next_state=STATE_PUBLISHING,
                )
            else:
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_publication_jobs
                    SET state=?, lease_owner=?, lease_until=?, updated_at=?
                    WHERE publication_key=?
                    """,
                    (
                        STATE_PUBLISH_PENDING_READBACK,
                        _clean_text(worker_id),
                        iso_utc(lease_until),
                        iso_utc(now),
                        row["publication_key"],
                    ),
                )
                conn.execute(
                    "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?, updated_at=? WHERE processing_key=?",
                    (STATE_PUBLISH_PENDING_READBACK, iso_utc(now), row["processing_key"]),
                )
            claimed = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE publication_key=?",
                (row["publication_key"],),
            ).fetchone()
            return {**dict(claimed), "action": action, "parent_feedback_id": parent_id}

    def _actor_has_ai_review_permission(self, conn: sqlite3.Connection, actor_id: str) -> bool:
        del conn  # The autoanswers transaction does not own the user directory.
        actor = _clean_text(actor_id)
        if not actor:
            return False
        source = self.env if self.env is not None else os.environ
        configured_admin = _clean_text(source.get("WB_CORE_WEB_AUTH_USERNAME"))
        if configured_admin and actor.casefold() == configured_admin.casefold():
            return True
        auth_enabled = bool(_clean_text(source.get("WB_CORE_WEB_AUTH_SESSION_SECRET")))
        if actor == "local_operator" and not auth_enabled:
            return True
        from packages.application.storage_registry import StoreRegistry
        authority = StoreRegistry(self.runtime_dir)
        try:
            with authority.session(
                "operational", mode="ro", operation="autoanswers_review_authority"
            ) as users:
                if not users.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sheet_vitrina_v1_users'"
                ).fetchone():
                    return False
                row = users.execute(
                    "SELECT is_active, allowed_sections_json FROM sheet_vitrina_v1_users "
                    "WHERE lower(username)=lower(?) LIMIT 1", (actor,)
                ).fetchone()
        except (OSError, ValueError, sqlite3.Error):
            # A stale local copy cannot grant publication while its authority is
            # unavailable, replaced or has a different generation identity.
            return False
        if row is None or not bool(row["is_active"]):
            return False
        try:
            sections = json.loads(str(row["allowed_sections_json"] or "[]"))
        except json.JSONDecodeError:
            return False
        return isinstance(sections, list) and "feedbacks.ai_review" in sections

    @staticmethod
    def _check_followup_context(conn: sqlite3.Connection, feedback, result: Mapping[str, Any]) -> None:
        if followups.has_child(conn, feedback):
            raise AutoanswersRuntimeError("feedback has a later update", code=followups.SUPERSEDED)
        try:
            _, digest = followups.history(conn, feedback)
        except followups.FollowupError as exc:
            raise AutoanswersRuntimeError("invalid followup history", code=exc.code) from exc
        if digest != result.get("followup_history_sha256"):
            raise AutoanswersRuntimeError("feedback history changed", code=followups.STALE)

    def _assert_publication_invariants(self, conn: sqlite3.Connection, publication: Mapping[str, Any]) -> str:
        processing = conn.execute(
            "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE processing_key=?",
            (publication["processing_key"],),
        ).fetchone()
        feedback = conn.execute(
            "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
            (publication["feedback_id"],),
        ).fetchone()
        if processing is None or feedback is None:
            raise AutoanswersRuntimeError("publication aggregate is incomplete", code="publication_incomplete")
        if int(feedback["content_version"]) != int(publication["content_version"]):
            raise AutoanswersRuntimeError("stale feedback version", code="stale_content_version")
        if str(feedback["content_version_hash"]) != str(publication["content_version_hash"]):
            raise AutoanswersRuntimeError("stale feedback hash", code="stale_content_hash")
        if _feedback_row_officially_resolved(feedback):
            raise AutoanswersRuntimeError(
                "WB already has an answer or processed disposition",
                code="external_answer_present",
            )
        if self._has_unconfirmed_write(conn, publication["feedback_id"]):
            raise AutoanswersRuntimeError("prior WB send requires verification", code="publication_already_started")
        if final_reply_hash(publication["exact_reply"]) != str(publication["normalized_reply_sha256"]):
            raise AutoanswersRuntimeError("publication reply hash mismatch", code="publication_reply_hash_mismatch")
        if not bool(processing["node_contract_valid"]) or not bool(processing["hard_gates_passed"]):
            raise AutoanswersRuntimeError("publication hard gates failed", code="hard_gate_failed")
        if bool(processing["fallback_used"]) or bool(processing["media_uncertain"]):
            raise AutoanswersRuntimeError("uncertain result cannot be published", code="uncertain_result")
        if bool(processing["regeneration_required"]):
            raise AutoanswersRuntimeError("media-aware regeneration is required", code="regeneration_required")
        classification = str(
            feedback["content_classification"] or CONTENT_CLASS_INDETERMINATE
        )
        if str(processing["final_route"] or "") == ROUTE_RATING_ONLY_TEMPLATE:
            if classification != CONTENT_CLASS_RATING_ONLY:
                raise AutoanswersRuntimeError(
                    "rating-only publication classification is stale",
                    code="rating_only_classification_mismatch",
                )
        elif str(processing["processing_kind"] or "") == PROCESSING_KIND_RATING_ONLY_TEMPLATE:
            raise AutoanswersRuntimeError(
                "rating-only processing route is invalid",
                code="rating_only_route_mismatch",
            )
        try:
            stored_result = _mapping(json.loads(str(processing["result_json"] or "{}")))
        except (TypeError, ValueError) as exc:
            raise AutoanswersRuntimeError("invalid stored result", code="owner_final_validation_invalid") from exc
        self._check_followup_context(conn, feedback, stored_result)
        positive_pipeline = _mapping(stored_result.get("pipeline_result"))
        request_source = str(publication["request_source"] or "automatic")
        if self._requires_draft_approval(conn, processing["processing_key"]) and (
            request_source not in {"manual", "review_approval"} or not processing["approved_at"]
            or not processing["approved_by"] or processing["approved_by"] != publication["requested_by"]
        ):
            raise AutoanswersRuntimeError("draft requires individual approval", code="owner_draft_requires_approval")
        positive_selection_audit = conn.execute(
            "SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_audit_events WHERE aggregate_id=? "
            "AND (event_type='simple_positive_selected_before_reservation' OR "
            "(event_type='safe_public_template_completed' AND "
            "json_extract(details_json,'$.template_id') GLOB 'simple_positive_*')) LIMIT 1",
            (processing["processing_key"],),
        ).fetchone()
        if (positive_selection_audit and stored_result.get("followup_history_sha256")
                and processing["processing_kind"] == PROCESSING_KIND_FROZEN_AI and conn.execute(
                    "SELECT 1 FROM sheet_vitrina_v1_wb_autoanswer_job_revisions WHERE processing_key=? "
                    "AND reason='followup_context_recovery'", (processing["processing_key"],)).fetchone()):
            positive_selection_audit = None  # The obsolete template belongs to the archived revision.
        if (request_source != "manual" and
                (positive_selection_audit is not None or
                 str(positive_pipeline.get("template_id") or "").startswith("simple_positive_") or
                 positive_pipeline.get("server_policy_contract") == SIMPLE_POSITIVE_CONTRACT or
                 "simple_positive_signature" in positive_pipeline)):
            selected = self._simple_positive_template(conn, feedback)
            if not (
                selected is not None
                and str(processing["processing_kind"]) == PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE
                and str(processing["final_route"]) == selected["route"]
                and str(publication["exact_reply"]) == processing["final_reply"] == stored_result.get("final_reply") == selected["reply"]
                and positive_pipeline.get("server_policy_contract") == SIMPLE_POSITIVE_CONTRACT
                and positive_pipeline.get("simple_positive_signature") == selected["signature"]
                and positive_pipeline.get("template_id") == selected["template_id"]
            ):
                raise AutoanswersRuntimeError("simple positive final validation failed", code="simple_positive_validation_invalid")
        settings = conn.execute(
            "SELECT policy_epoch,policy_version FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1"
        ).fetchone()
        if settings is None or int(publication["policy_epoch"] or 0) != int(settings["policy_epoch"]):
            raise AutoanswersRuntimeError("publication policy epoch is stale", code="policy_epoch_stale")
        if request_source in {"manual", "review_approval"}:
            actor_id = str(publication["requested_by"] or "")
            if not self._actor_has_ai_review_permission(conn, actor_id):
                raise AutoanswersRuntimeError(
                    "publication requester no longer has feedbacks.ai_review",
                    code="review_permission_revoked",
                )
            self._validate_reviewed_reply(processing, feedback, str(publication["exact_reply"] or ""))
        if request_source == "manual":
            settings = conn.execute(
                "SELECT master_enabled, mode FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1"
            ).fetchone()
            if settings is None or not bool(settings["master_enabled"]) or str(settings["mode"]) != MODE_MANUAL:
                raise AutoanswersRuntimeError("manual publication requires current manual mode", code="manual_mode_required")
            if str(publication["mode_at_enqueue"] or "") != MODE_MANUAL:
                raise AutoanswersRuntimeError("manual publication mode evidence is invalid", code="manual_mode_evidence_invalid")
            if not bool(processing["manual_guard_passed"]) or not processing["manual_reviewed_by"]:
                raise AutoanswersRuntimeError("manual final guard evidence is missing", code="manual_guard_required")
            if int(publication["manual_edit_revision"] or 0) != int(processing["manual_edit_revision"] or 0):
                raise AutoanswersRuntimeError("manual reply revision is stale", code="manual_reply_revision_stale")
            if str(processing["manual_reply_sha256"] or "") != str(publication["normalized_reply_sha256"]):
                raise AutoanswersRuntimeError("manual reply hash is stale", code="manual_reply_hash_mismatch")
        if str(processing["final_route"] or "") == "seller_chat":
            reply = str(publication["exact_reply"] or "")
            case_code = str(processing["case_code"] or "")
            if not case_code or reply.count(case_code) != 1:
                raise AutoanswersRuntimeError("seller_chat case code is invalid", code="seller_chat_case_code_invalid")
            if re.search(r"(?:фото|видео|скриншот|этикет|доказатель|материал)", reply, flags=re.IGNORECASE):
                raise AutoanswersRuntimeError(
                    "seller_chat public reply mentions prohibited materials",
                    code="seller_chat_materials_prohibited",
                )
        if request_source == "automatic":
            code = str(processing["case_code"] or "")
            if has_chat_public_evidence(stored_result, code, str(publication["exact_reply"] or "")) and not validate_promoted_chat_invitation(
                result=stored_result,
                route=str(processing["final_route"] or ""),
                reply=str(publication["exact_reply"] or ""),
                case_code=code,
            ):
                raise AutoanswersRuntimeError("public chat invitation evidence is invalid", code="chat_invitation_invalid")
            # Also fence pre-upgrade drafts. This check is write-only, so an
            # earlier POST still proceeds to its mandatory readback unchanged.
            if str(processing["processing_kind"]) == PROCESSING_KIND_FROZEN_AI:
                exact = str(publication["exact_reply"] or "")
                verification = _mapping(stored_result.get("server_owner_policy"))
                validation = _mapping(verification.get("final_validation"))
                if not (
                    settings["policy_version"] == DEFAULT_POLICY_VERSION
                    and verification.get("policy_version") == DEFAULT_POLICY_VERSION
                    and validation.get("policy_version") == DEFAULT_POLICY_VERSION
                    and validation.get("decision_revision") == verification.get("decision_revision") == OWNER_DECISION_REVISION
                    and validation.get("errors") == []
                    and validation.get("reply_sha256") == verification.get("reply_sha256") == sha256_text(exact)
                    and exact == processing["final_reply"] == stored_result.get("final_reply")
                    and stored_result.get("final_route") == processing["final_route"]
                    and validation.get("publication_route") == ("seller_chat" if stored_result.get("server_policy_transform") else processing["final_route"])
                ):
                    raise AutoanswersRuntimeError("unverified final reply", code="owner_final_validation_invalid")
        return followups.parent_id(conn, feedback)

    def record_publication_preflight_failure(self, publication_key_value: str, *, worker_id: str,
                                            error_code: str, retry_after_seconds: int | None = None) -> dict[str, Any]:
        """A failed GET before POST is retryable without creating write evidence."""
        now = self._now()
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE publication_key=?",
                               (publication_key_value,)).fetchone()
            if not row or row["write_started_at"] or row["lease_owner"] != worker_id:
                raise AutoanswersRuntimeError("publication preflight lease changed", code="publication_not_write_ready")
            state = STATE_APPROVED if retry_after_seconds is not None else STATE_NEEDS_REVIEW
            conn.execute(
                """UPDATE sheet_vitrina_v1_wb_publication_jobs SET state=?,last_error_code=?,available_at=?,
                   lease_owner=NULL,lease_until=NULL,updated_at=? WHERE publication_key=?""",
                (state, error_code, iso_utc(now + timedelta(seconds=max(1, retry_after_seconds or 0))),
                 iso_utc(now), publication_key_value),
            )
            conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?,last_error_code=?,updated_at=? WHERE processing_key=?",
                         (state, error_code, iso_utc(now), row["processing_key"]))
            self._audit(conn, aggregate_type="publication_job", aggregate_id=publication_key_value,
                        event_type="publication_preflight_failed", actor_type="worker", actor_id=worker_id,
                        details={"error_code": error_code, "retry_after_seconds": retry_after_seconds, "wb_post_count": 0},
                        at=now, previous_state=str(row["state"]), next_state=state)
            return {"publication_key": publication_key_value, "state": state, "write_attempted": False}

    def begin_publication_write(self, publication_key_value: str, *, worker_id: str) -> dict[str, Any]:
        """Last durable gate immediately before the transport POST."""

        self.assert_effective_on(operation="WB answer write")
        now = self._now()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE publication_key=?",
                (publication_key_value,),
            ).fetchone()
            if row is None:
                raise AutoanswersRuntimeError("publication job not found", code="publication_not_found")
            if (str(row["state"]) != STATE_PUBLISHING or row["write_started_at"]
                    or row["lease_owner"] != _clean_text(worker_id)
                    or (parse_timestamp(row["lease_until"]) or now) <= now):
                raise AutoanswersRuntimeError("publication is not write-ready", code="publication_not_write_ready")
            self._assert_publication_invariants(conn, row)
            attempt_number = int(
                conn.execute(
                    "SELECT COUNT(*) FROM sheet_vitrina_v1_wb_publication_attempts WHERE publication_key=?",
                    (publication_key_value,),
                ).fetchone()[0]
            ) + 1
            attempt_id = uuid4().hex
            conn.execute(
                """
                INSERT INTO sheet_vitrina_v1_wb_publication_attempts(
                    attempt_id, publication_key, attempt_number,
                    request_reply_sha256, transport_outcome, write_started_at,
                    details_json
                ) VALUES(?,?,?,?, 'started', ?, '{}')
                """,
                (attempt_id, publication_key_value, attempt_number, row["normalized_reply_sha256"], iso_utc(now)),
            )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_publication_jobs
                SET write_started_at=?, attempts=attempts+1, updated_at=?
                WHERE publication_key=?
                """,
                (iso_utc(now), iso_utc(now), publication_key_value),
            )
            return {**dict(row), "attempt_id": attempt_id, "attempt_number": attempt_number}

    def record_publication_transport(
        self,
        publication_key_value: str,
        *,
        attempt_id: str,
        outcome: str,
        http_status: int | None,
        worker_id: str,
    ) -> None:
        """Every started write goes to readback, including timeout/429/5xx."""

        now = self._now()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE publication_key=?",
                (publication_key_value,),
            ).fetchone()
            if row is None:
                raise AutoanswersRuntimeError("publication job not found", code="publication_not_found")
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_publication_attempts
                SET transport_outcome=?, http_status=?, write_finished_at=?
                WHERE attempt_id=? AND publication_key=?
                """,
                (_clean_text(outcome), http_status, iso_utc(now), attempt_id, publication_key_value),
            )
            if row["state"] != STATE_PUBLISHING or row["lease_owner"] != _clean_text(worker_id):
                # A recovered GET may already own (or have confirmed) this attempt.
                return
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_publication_jobs
                SET state=?, wb_transport_status=?, lease_owner=NULL, lease_until=NULL,
                    available_at=?, retry_stage='readback', updated_at=?
                WHERE publication_key=?
                """,
                (
                    STATE_PUBLISH_PENDING_READBACK,
                    http_status,
                    iso_utc(now),
                    iso_utc(now),
                    publication_key_value,
                ),
            )
            conn.execute(
                "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?, updated_at=? WHERE processing_key=?",
                (STATE_PUBLISH_PENDING_READBACK, iso_utc(now), row["processing_key"]),
            )
            self._audit(
                conn,
                aggregate_type="publication_job",
                aggregate_id=publication_key_value,
                event_type="wb_write_transport_finished",
                actor_type="worker",
                actor_id=_clean_text(worker_id),
                details={"attempt_id": attempt_id, "outcome": outcome, "http_status": http_status},
                at=now,
                previous_state=STATE_PUBLISHING,
                next_state=STATE_PUBLISH_PENDING_READBACK,
            )

    @staticmethod
    def _owns_readback(row: sqlite3.Row, worker_id: str, lease_until: str | None, now: datetime) -> bool:
        return (
            row["state"] == STATE_PUBLISH_PENDING_READBACK
            and row["lease_owner"] == _clean_text(worker_id)
            and (lease_until is None or lease_until == row["lease_until"])
            and (parse_timestamp(row["lease_until"]) or now) > now
        )

    def record_publication_readback(
        self,
        publication_key_value: str,
        *,
        answer_text: str | None,
        worker_id: str,
        lease_until: str | None = None,
        failure_code: str | None = None,
        wb_detail: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = self._now()
        if failure_code and answer_text:
            raise ValueError("failed readback cannot confirm an answer")
        observed = normalized_reply(answer_text)
        observed_hash = final_reply_hash(observed) if observed else None
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE publication_key=?",
                (publication_key_value,),
            ).fetchone()
            if row is None:
                raise AutoanswersRuntimeError("publication job not found", code="publication_not_found")
            if not self._owns_readback(row, worker_id, lease_until, now):
                return {"publication_key": publication_key_value, "state": row["state"],
                        "write_attempted": False, "stale_readback": True}
            if wb_detail and str(wb_detail.get("id") or "") != row["feedback_id"]:
                raise AutoanswersRuntimeError("readback identity changed", code="wb_readback_identity_mismatch")
            answer_state = _clean_text(_mapping((wb_detail or {}).get("answer")).get("state"))
            if failure_code:
                state = STATE_NEEDS_REVIEW
                error_code = failure_code
                event = "publication_readback_failed"
            elif observed and answer_state and answer_state != OFFICIAL_PROCESSED_STATE:
                state = STATE_NEEDS_REVIEW
                error_code = "readback_answer_moderating"
                event = "publication_readback_moderating"
            elif observed_hash == str(row["normalized_reply_sha256"]):
                state = STATE_PUBLISHED
                error_code = None
                event = "publication_confirmed_by_readback"
            elif observed:
                state = STATE_NEEDS_REVIEW
                error_code = "readback_external_or_different_answer"
                event = "publication_readback_mismatch"
            else:
                state = STATE_NEEDS_REVIEW
                error_code = "readback_answer_missing"
                event = "publication_readback_missing"
            next_check = iso_utc(now)
            if error_code in {"readback_answer_missing", "readback_answer_moderating"}:
                age = now - (parse_timestamp(row["write_started_at"]) or now)
                if age >= READBACK_ESCALATION and not conn.execute(
                    "SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_audit_events "
                    "WHERE aggregate_id=? AND event_type='publication_escalated' LIMIT 1",
                    (publication_key_value,),
                ).fetchone():
                    self._audit(
                        conn, aggregate_type="publication_job", aggregate_id=publication_key_value,
                        event_type="publication_escalated", actor_type="worker", actor_id=_clean_text(worker_id),
                        details={"reason": error_code, "write_started_at": row["write_started_at"],
                                 "attempts": row["attempts"]}, at=now,
                    )
                delay = timedelta(minutes=5) if age < timedelta(hours=1) else timedelta(hours=6)
                next_check = iso_utc(now + delay)
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_publication_jobs
                SET state=?, readback_answer=?, readback_hash=?, last_error_code=?,
                    lease_owner=NULL, lease_until=NULL, retry_stage=NULL, available_at=?, updated_at=?
                WHERE publication_key=?
                """,
                (state, observed, observed_hash, error_code, next_check, iso_utc(now), publication_key_value),
            )
            conn.execute(
                "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?, last_error_code=?, updated_at=? WHERE processing_key=?",
                (state, error_code, iso_utc(now), row["processing_key"]),
            )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_publication_attempts
                SET readback_outcome=?, readback_answer_sha256=?
                WHERE publication_key=? AND attempt_number=(
                    SELECT MAX(attempt_number) FROM sheet_vitrina_v1_wb_publication_attempts WHERE publication_key=?
                )
                """,
                (event, observed_hash, publication_key_value, publication_key_value),
            )
            self._audit(
                conn,
                aggregate_type="publication_job",
                aggregate_id=publication_key_value,
                event_type=event,
                actor_type="worker",
                actor_id=_clean_text(worker_id),
                details={"observed_hash": observed_hash, "matches": state == STATE_PUBLISHED, "error_code": error_code},
                at=now,
                previous_state=str(row["state"]),
                next_state=state,
            )
            if state == STATE_PUBLISHED:
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_autoanswers_runtime_state
                    SET last_confirmed_publication_at=?, updated_at=? WHERE singleton=1
                    """,
                    (iso_utc(now), iso_utc(now)),
                )
            if observed or error_code == "wb_processed_without_answer" or (wb_detail and wb_detail.get("childFeedbackId")):
                feedback = conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                    (row["feedback_id"],),
                ).fetchone()
                if feedback is None:
                    raise AutoanswersRuntimeError(
                        "publication feedback not found",
                        code="feedback_not_found",
                    )
                try:
                    raw = json.loads(str(feedback["raw_json"] or "{}"))
                except (TypeError, ValueError, json.JSONDecodeError):
                    raw = {}
                if not isinstance(raw, dict):
                    raw = {}
                # Persist fresh WB links and moderation in the same leased transaction.
                # Never erase a known answer when a link-only observation arrives.
                for field in ("parentFeedbackId", "childFeedbackId"):
                    if (wb_detail or {}).get(field):
                        raw[field] = wb_detail[field]
                if observed or error_code == "wb_processed_without_answer":
                    answer_record = dict(_mapping((wb_detail or {}).get("answer")))
                    answer_record["text"] = observed
                    raw["answer"] = answer_record
                    if (wb_detail or {}).get("state"):
                        raw["state"] = wb_detail["state"]
                else:
                    observed = feedback["answer_text"]
                if error_code == "wb_processed_without_answer":
                    raw["state"] = "wbRu"
                observation = observation_projection(raw)
                observation_json = canonical_json(observation)
                observation_hash = sha256_text(observation_json)
                observation_changed = (
                    str(feedback["wb_observation_hash"]) != observation_hash
                    or str(feedback["answer_text"] or "") != observed
                )
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_feedbacks
                    SET wb_observation_hash=?, observation_json=?, raw_json=?,
                        answer_text=?, source_stream='publication_readback',
                        last_seen_at=?, sync_status=?
                    WHERE feedback_id=?
                    """,
                    (
                        observation_hash,
                        observation_json,
                        canonical_json(raw),
                        observed,
                        iso_utc(now),
                        STATE_SYNCED,
                        row["feedback_id"],
                    ),
                )
                if observation_changed:
                    self._audit(
                        conn,
                        aggregate_type="feedback",
                        aggregate_id=str(row["feedback_id"]),
                        event_type="feedback_publication_readback_observed",
                        actor_type="worker",
                        actor_id=_clean_text(worker_id),
                        details={
                            "publication_key": publication_key_value,
                            "observed_hash": observed_hash,
                            "matches_publication": state == STATE_PUBLISHED,
                        },
                        at=now,
                    )
            return dict(
                conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE publication_key=?",
                    (publication_key_value,),
                ).fetchone()
            )

    def record_publication_readback_retry(
        self,
        publication_key_value: str,
        *,
        error_code: str,
        retry_after_seconds: int,
        worker_id: str,
        lease_until: str | None = None,
    ) -> dict[str, Any]:
        now = self._now()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE publication_key=?",
                (publication_key_value,),
            ).fetchone()
            if row is None:
                raise AutoanswersRuntimeError("publication job not found", code="publication_not_found")
            if not self._owns_readback(row, worker_id, lease_until, now):
                return {"publication_key": publication_key_value, "state": row["state"],
                        "write_attempted": False, "stale_readback": True}
            failures = int(conn.execute(
                "SELECT COUNT(*) FROM sheet_vitrina_v1_wb_autoanswers_audit_events "
                "WHERE aggregate_type='publication_job' AND aggregate_id=? AND event_type='publication_readback_retry'",
                (publication_key_value,),
            ).fetchone()[0])
            exhausted = failures >= 2
            state = STATE_NEEDS_REVIEW if exhausted else STATE_RETRYABLE_ERROR
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_publication_jobs
                SET state=?, retry_stage=?, last_error_code=?, available_at=?,
                    lease_owner=NULL, lease_until=NULL, updated_at=? WHERE publication_key=?
                """,
                (
                    state,
                    None if exhausted else "readback",
                    _clean_text(error_code),
                    iso_utc(now + timedelta(seconds=max(1, int(retry_after_seconds)))),
                    iso_utc(now),
                    publication_key_value,
                ),
            )
            conn.execute(
                "UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state=?, last_error_code=?, updated_at=? WHERE processing_key=?",
                (state, _clean_text(error_code), iso_utc(now), row["processing_key"]),
            )
            self._audit(
                conn,
                aggregate_type="publication_job",
                aggregate_id=publication_key_value,
                event_type="publication_readback_retry_exhausted" if exhausted else "publication_readback_retry",
                actor_type="worker",
                actor_id=_clean_text(worker_id),
                details={"error_code": error_code, "retry_after_seconds": retry_after_seconds, "failed_readbacks": failures + 1},
                at=now,
                previous_state=str(row["state"]),
                next_state=state,
            )

        return {"publication_key": publication_key_value, "state": state, "write_attempted": False}

    def _backlog_candidates(self, conn: sqlite3.Connection) -> list[tuple[str, int]]:
        rows = conn.execute(
            """
            SELECT f.feedback_id, f.content_version
            FROM sheet_vitrina_v1_wb_feedbacks f
            LEFT JOIN sheet_vitrina_v1_wb_autoanswer_jobs j
              ON j.feedback_id=f.feedback_id AND j.content_version=f.content_version
             AND j.bundle_version=?
            WHERE COALESCE(f.answer_text,'')=''
              AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
              AND COALESCE(f.created_at_wb, f.first_seen_at)>=?
              AND j.processing_key IS NULL
            ORDER BY COALESCE(f.created_at_wb, f.first_seen_at), f.feedback_id
            """,
            (PROMPT_BUNDLE_VERSION, BACKFILL_FROM_DATE),
        ).fetchall()
        return [(str(row["feedback_id"]), int(row["content_version"])) for row in rows]

    def preview_backlog(self, *, actor_id: str) -> dict[str, Any]:
        raise AutoanswersRuntimeError(
            "legacy backlog materialization is disabled; use a capped mode-transition preview",
            code="legacy_backlog_disabled",
        )

    def enqueue_backlog_from_preview(self, preview_id: str, *, actor_id: str) -> dict[str, Any]:
        raise AutoanswersRuntimeError(
            "legacy backlog materialization is disabled; use a capped mode-transition preview",
            code="legacy_backlog_disabled",
        )

    def _transition_snapshot(
        self,
        conn: sqlite3.Connection,
        *,
        scope_from: str,
        scope_to: str | None,
    ) -> tuple[list[dict[str, Any]], str]:
        clauses = [
            "COALESCE(f.answer_text,'')=''",
            "COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'",
            "substr(COALESCE(f.created_at_wb,f.first_seen_at),1,10)>=?",
        ]
        params: list[Any] = [_clean_text(scope_from)]
        if scope_to:
            clauses.append("substr(COALESCE(f.created_at_wb,f.first_seen_at),1,10)<=?")
            params.append(_clean_text(scope_to))
        rows = conn.execute(
            f"""
            SELECT f.feedback_id, f.content_version, f.content_version_hash,
                   f.created_at_wb, f.first_seen_at, f.has_photo, f.has_video,
                   f.rating,
                   f.content_classification,
                   j.processing_key, j.state AS processing_state,
                   j.trigger_source, j.manual_started, j.final_route,
                   j.final_reply, j.final_reply_sha256, j.manual_reply,
                   j.manual_reply_sha256, j.manual_guard_passed,
                   j.hard_gates_passed, j.node_contract_valid,
                   j.fallback_used, j.media_uncertain,
                   j.regeneration_required, j.policy_epoch AS job_policy_epoch,
                   j.updated_at AS job_updated_at,
                   p.publication_key, p.state AS publication_state,
                   p.write_started_at, p.normalized_reply_sha256
            FROM sheet_vitrina_v1_wb_feedbacks f
            LEFT JOIN sheet_vitrina_v1_wb_autoanswer_jobs j
              ON j.feedback_id=f.feedback_id
             AND j.content_version=f.content_version
             AND j.bundle_version=?
            LEFT JOIN sheet_vitrina_v1_wb_publication_jobs p
              ON p.processing_key=j.processing_key
            WHERE {' AND '.join(clauses)}
            ORDER BY {_automatic_priority_order_sql(promote_waiting=False)}
            """,
            [PROMPT_BUNDLE_VERSION, *params],
        ).fetchall()
        projection = [dict(row) for row in rows]
        identity = [
            {
                "feedback_id": row["feedback_id"],
                "content_version": row["content_version"],
                "content_version_hash": row["content_version_hash"],
                "content_classification": row["content_classification"],
                "processing_key": row["processing_key"],
                "processing_state": row["processing_state"],
                "job_updated_at": row["job_updated_at"],
                "publication_key": row["publication_key"],
                "publication_state": row["publication_state"],
            }
            for row in projection
        ]
        return projection, sha256_text(canonical_json(identity))

    @staticmethod
    def _transition_counts(rows: Sequence[Mapping[str, Any]], *, target_mode: str) -> dict[str, int]:
        counts = {
            "unanswered_total": len(rows),
            "content_bearing": 0,
            "rating_only": 0,
            "indeterminate": 0,
            "content_bearing_current_ready": 0,
            "content_bearing_requires_openai": 0,
            "content_bearing_regeneration_required": 0,
            "content_bearing_needs_review": 0,
            "current_ready": 0,
            "zero_cost_templates": 0,
            "requires_openai": 0,
            "needs_generation": 0,
            "needs_regeneration": 0,
            "automatic_publication": 0,
            "expected_wb_writes": 0,
            "maximum_wb_writes": 0,
            "needs_review": 0,
            "expected_wb_writes_content_bearing": 0,
            "expected_wb_writes_rating_only": 0,
            "terminal_error": 0,
            "content_bearing_terminal_error": 0,
        }
        for row in rows:
            classification = str(row.get("content_classification") or CONTENT_CLASS_INDETERMINATE)
            if classification == CONTENT_CLASS_CONTENT_BEARING:
                counts["content_bearing"] += 1
            elif classification == CONTENT_CLASS_RATING_ONLY:
                counts["rating_only"] += 1
            else:
                counts["indeterminate"] += 1
                counts["needs_review"] += 1
                continue
            if classification == CONTENT_CLASS_RATING_ONLY and not row.get("final_reply"):
                counts["zero_cost_templates"] += 1
                counts["needs_generation"] += 1
                if target_mode in {MODE_AUTO_SAFE, MODE_AUTO_ALL}:
                    counts["expected_wb_writes"] += 1
                    counts["expected_wb_writes_rating_only"] += 1
                continue
            if not row.get("processing_key"):
                counts["needs_generation"] += 1
                counts["requires_openai"] += 1
                if classification == CONTENT_CLASS_CONTENT_BEARING:
                    counts["content_bearing_requires_openai"] += 1
                continue
            if bool(row.get("regeneration_required")) or bool(row.get("media_uncertain")):
                counts["needs_regeneration"] += 1
                counts["requires_openai"] += 1
                counts["needs_review"] += 1
                if classification == CONTENT_CLASS_CONTENT_BEARING:
                    counts["content_bearing_requires_openai"] += 1
                    counts["content_bearing_regeneration_required"] += 1
                    counts["content_bearing_needs_review"] += 1
                continue
            valid = bool(row.get("final_reply")) and bool(row.get("hard_gates_passed")) and bool(
                row.get("node_contract_valid")
            ) and not bool(row.get("fallback_used"))
            if row.get("processing_state") == STATE_TERMINAL_ERROR:
                counts["terminal_error"] += 1
                if classification == CONTENT_CLASS_CONTENT_BEARING:
                    counts["content_bearing_terminal_error"] += 1
                continue
            if row.get("processing_state") == STATE_NEEDS_REVIEW and not valid:
                counts["needs_review"] += 1
                if classification == CONTENT_CLASS_CONTENT_BEARING:
                    counts["content_bearing_needs_review"] += 1
                continue
            if not valid:
                if row.get("processing_state") in {
                    STATE_QUEUED,
                    STATE_PROCESSING,
                    STATE_RETRYABLE_ERROR,
                }:
                    counts["needs_generation"] += 1
                    counts["requires_openai"] += 1
                    if classification == CONTENT_CLASS_CONTENT_BEARING:
                        counts["content_bearing_requires_openai"] += 1
                    continue
                counts["needs_generation"] += 1
                counts["requires_openai"] += 1
                if classification == CONTENT_CLASS_CONTENT_BEARING:
                    counts["content_bearing_requires_openai"] += 1
                continue
            counts["current_ready"] += 1
            if classification == CONTENT_CLASS_CONTENT_BEARING:
                counts["content_bearing_current_ready"] += 1
            route = str(row.get("final_route") or "")
            # A human-edited reply is never silently adopted by an automatic
            # transition.  Even prior guard evidence belongs to that explicit
            # manual review flow; the preview must match reconciliation and
            # count it as review-only.
            manual_needs_validation = bool(row.get("manual_reply"))
            auto_allowed = (
                target_mode != MODE_DRAFT_ONLY
                and route != "seller_chat"
                and not manual_needs_validation
                and (target_mode == MODE_AUTO_ALL or route in AUTO_SAFE_ROUTES)
            )
            if auto_allowed:
                counts["automatic_publication"] += 1
                counts["expected_wb_writes"] += 1
                if classification == CONTENT_CLASS_CONTENT_BEARING:
                    counts["expected_wb_writes_content_bearing"] += 1
                else:
                    counts["expected_wb_writes_rating_only"] += 1
            elif target_mode != MODE_DRAFT_ONLY:
                counts["needs_review"] += 1
                if classification == CONTENT_CLASS_CONTENT_BEARING:
                    counts["content_bearing_needs_review"] += 1
        counts["maximum_wb_writes"] = counts["expected_wb_writes"] + (
            counts["requires_openai"]
            if target_mode in {MODE_AUTO_SAFE, MODE_AUTO_ALL}
            else 0
        )
        return counts

    def preview_mode_transition(
        self,
        target_selector_state: str,
        *,
        actor_id: str,
        scope_from: str = BACKFILL_FROM_DATE,
        scope_to: str | None = None,
        run_max_usd: Any | None = None,
        run_max_paid_reviews: int | None = None,
    ) -> dict[str, Any]:
        target = _clean_text(target_selector_state)
        if target not in AUTOANSWER_MODES:
            raise ValueError("transition preview requires an enabled mode")
        if target == MODE_MANUAL:
            raise ValueError("manual mode does not require a history sweep preview")
        try:
            datetime.fromisoformat(_clean_text(scope_from))
            if scope_to:
                datetime.fromisoformat(_clean_text(scope_to))
        except ValueError as exc:
            raise ValueError("scope dates must use YYYY-MM-DD") from exc
        max_usd = _money(run_max_usd) if run_max_usd not in (None, "") else None
        max_reviews = int(run_max_paid_reviews) if run_max_paid_reviews not in (None, "") else None
        if max_usd is None and max_reviews is None:
            raise AutoanswersRuntimeError(
                "a transition run requires max USD or max paid reviews",
                code="run_cap_required",
            )
        if max_usd is not None and max_usd <= 0:
            raise ValueError("run_max_usd must be positive")
        if max_reviews is not None and max_reviews <= 0:
            raise ValueError("run_max_paid_reviews must be positive")
        now = self._now()
        expires = now + timedelta(seconds=BACKLOG_PREVIEW_TTL_SECONDS)
        settings = self.settings()
        with self.transaction() as conn:
            rows, snapshot = self._transition_snapshot(conn, scope_from=scope_from, scope_to=scope_to)
            counts = self._transition_counts(rows, target_mode=target)
            budget = self.budget_status()
            estimated = DEFAULT_ESTIMATED_REVIEW_COST_USD * counts["requires_openai"]
            preview_id = uuid4().hex
            conn.execute(
                """
                INSERT INTO sheet_vitrina_v1_wb_autoanswers_transition_previews(
                    preview_id, target_selector_state, scope_from, scope_to,
                    snapshot_sha256, counts_json, estimated_cost_usd,
                    budget_json, enable_epoch, policy_epoch, created_by,
                    created_at, expires_at, run_max_usd, run_max_paid_reviews,
                    estimated_unit_cost_usd
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    preview_id,
                    target,
                    _clean_text(scope_from),
                    _clean_text(scope_to) or None,
                    snapshot,
                    canonical_json(counts),
                    str(estimated),
                    canonical_json(budget),
                    settings.enable_epoch,
                    settings.policy_epoch,
                    _clean_text(actor_id),
                    iso_utc(now),
                    iso_utc(expires),
                    str(max_usd) if max_usd is not None else None,
                    max_reviews,
                    str(DEFAULT_ESTIMATED_REVIEW_COST_USD),
                ),
            )
        return {
            "contract_version": AUTOANSWERS_CONTRACT_VERSION,
            "policy_version": DEFAULT_POLICY_VERSION,
            "preview_id": preview_id,
            "target_selector_state": target,
            "scope": {"from": _clean_text(scope_from), "to": _clean_text(scope_to) or None},
            "counts": counts,
            "estimated_cost_usd": float(estimated),
            "estimated_unit_cost_usd": float(DEFAULT_ESTIMATED_REVIEW_COST_USD),
            "run_cap": {
                "max_usd": float(max_usd) if max_usd is not None else None,
                "max_paid_reviews": max_reviews,
            },
            "estimated_duration_hours": (
                round(counts["requires_openai"] / max(1, settings.max_paid_reviews_per_hour), 2)
            ),
            "estimated_content_duration_hours": (
                round(
                    counts["content_bearing_requires_openai"]
                    / max(1, settings.max_paid_reviews_per_hour),
                    2,
                )
            ),
            "estimated_full_duration_hours": (
                round(
                    max(counts["content_bearing_requires_openai"], counts["unanswered_total"])
                    / max(1, settings.max_paid_reviews_per_hour),
                    2,
                )
            ),
            "budget": budget,
            "budget_after_estimate": {
                "daily_used_and_reserved_usd": budget["daily_used_and_reserved_usd"] + float(estimated),
                "monthly_used_and_reserved_usd": budget["monthly_used_and_reserved_usd"] + float(estimated),
                "daily_cap_usd": budget["daily_cap_usd"],
                "monthly_cap_usd": budget["monthly_cap_usd"],
            },
            "expires_at": iso_utc(expires),
        }

    def apply_mode_transition(
        self,
        target_selector_state: str,
        *,
        actor_id: str,
        preview_id: str | None = None,
        expected_policy_epoch: int | None = None,
        operator_command: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        target = _clean_text(target_selector_state)
        from packages.application import operator_autoanswers_settings as operator
        operator.verify_command(operator_command, actor=_clean_text(actor_id),
            operands={'expected_policy_epoch':expected_policy_epoch,'preview_id':preview_id}, target=target)
        if target == "off":
            settings = self.update_settings(master_enabled=False, actor_id=actor_id, expected_policy_epoch=expected_policy_epoch, operator_command=operator_command)
            return {"settings": settings, "sweep": None}
        target = validate_mode(target)
        if target == MODE_MANUAL:
            settings = self.update_settings(master_enabled=True, mode=MODE_MANUAL, actor_id=actor_id, expected_policy_epoch=expected_policy_epoch, operator_command=operator_command)
            return {"settings": settings, "sweep": None}
        now = self._now()
        with self.transaction() as conn:
            saved = operator.retained(conn, operator_command)
            if saved is not None:
                sweep = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps WHERE sweep_id=?",
                    (saved['native_binding']['sweep_id'],)).fetchone()
                return {"settings":_autoanswers_settings_from_row(saved['after'],env=self.env),
                    "sweep":self._reconciliation_row(sweep) if sweep else None,"replayed":True}
            if self.settings().force_off:
                raise AutoanswersRuntimeError("WB autoanswers is forced OFF by environment",code="emergency_force_off")
            preview = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_transition_previews WHERE preview_id=?",
                (_clean_text(preview_id),),
            ).fetchone()
            if preview is None:
                raise AutoanswersRuntimeError("mode transition preview is required", code="transition_preview_required")
            if preview["consumed_at"]:
                if operator_command is not None:
                    raise AutoanswersRuntimeError("transition preview already consumed",code="preview_consumed")
                existing = conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps WHERE preview_id=?",
                    (preview["preview_id"],),
                ).fetchone()
                if existing is not None:
                    return {"settings": self.settings(), "sweep": self._reconciliation_row(existing)}
                raise AutoanswersRuntimeError("transition preview already consumed", code="preview_consumed")
            if str(preview["created_by"]) != _clean_text(actor_id):
                raise AutoanswersRuntimeError(
                    "transition preview belongs to another actor",
                    code="preview_actor_mismatch",
                )
            if str(preview["target_selector_state"]) != target:
                raise AutoanswersRuntimeError("transition target changed", code="preview_target_mismatch")
            if parse_timestamp(preview["expires_at"]) <= now:
                raise AutoanswersRuntimeError("transition preview expired", code="preview_expired")
            current = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1"
            ).fetchone()
            if current is None:
                raise AutoanswersRuntimeError("autoanswers settings missing", code="settings_missing")
            if expected_policy_epoch is not None and int(expected_policy_epoch)!=int(current['policy_epoch']):
                raise AutoanswersRuntimeError("mode state changed; create a new preview",code="policy_epoch_stale")
            if int(preview["enable_epoch"]) != int(current["enable_epoch"]) or int(preview["policy_epoch"]) != int(
                current["policy_epoch"]
            ):
                raise AutoanswersRuntimeError("mode state changed; create a new preview", code="preview_epoch_stale")
            rows, snapshot = self._transition_snapshot(
                conn, scope_from=str(preview["scope_from"]), scope_to=preview["scope_to"]
            )
            if snapshot != str(preview["snapshot_sha256"]):
                raise AutoanswersRuntimeError("review scope changed; create a new preview", code="preview_snapshot_stale")
            # A fresh, owner-confirmed capped preview is also the explicit way
            # to continue after the previous run cap while retaining the same
            # automatic mode.  It therefore creates a new policy epoch/run;
            # replaying the *same* consumed preview remains idempotent above.
            next_enable = int(current["enable_epoch"]) + int(not bool(current["master_enabled"]))
            next_policy = int(current["policy_epoch"]) + 1
            enabled_at = current["enabled_at"] or iso_utc(now)
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_settings
                SET master_enabled=1, mode=?, enable_epoch=?, policy_epoch=?,
                    enabled_at=?, updated_at=? WHERE singleton=1
                """,
                (target, next_enable, next_policy, enabled_at, iso_utc(now)),
            )
            counts = json.loads(str(preview["counts_json"]))
            sweep_id = uuid4().hex
            transition_run_id = sweep_id
            conn.execute(
                """
                INSERT INTO sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(
                    sweep_id, preview_id, policy_epoch, target_mode, scope_from, scope_to,
                    state, cursor_json, totals_json, progress_json,
                    created_by, created_at, updated_at, transition_run_id,
                    run_max_usd, run_max_paid_reviews, pause_reason
                ) VALUES(?,?,?,?,?,?,'queued','{}',?,'{}',?,?,?,?,?,?,NULL)
                """,
                (
                    sweep_id,
                    preview["preview_id"],
                    next_policy,
                    target,
                    preview["scope_from"],
                    preview["scope_to"],
                    canonical_json(counts),
                    _clean_text(actor_id),
                    iso_utc(now),
                    iso_utc(now),
                    transition_run_id,
                    preview["run_max_usd"],
                    preview["run_max_paid_reviews"],
                ),
            )
            conn.executemany(
                """
                INSERT INTO sheet_vitrina_v1_wb_autoanswers_reconciliation_scope(
                    sweep_id,feedback_id,content_version_at_preview,
                    content_version_hash_at_preview,ordinal,
                    content_classification_at_preview
                ) VALUES(?,?,?,?,?,?)
                """,
                [
                    (
                        sweep_id,
                        str(row["feedback_id"]),
                        int(row["content_version"]),
                        str(row["content_version_hash"]),
                        ordinal,
                        str(row["content_classification"]),
                    )
                    for ordinal, row in enumerate(rows)
                ],
            )
            conn.execute(
                "UPDATE sheet_vitrina_v1_wb_autoanswers_transition_previews SET consumed_at=? WHERE preview_id=?",
                (iso_utc(now), preview["preview_id"]),
            )
            self._audit(
                conn,
                aggregate_type="settings",
                aggregate_id="singleton",
                event_type="mode_transition_applied",
                actor_type="user",
                actor_id=_clean_text(actor_id),
                details={
                    "mode": target,
                    "policy_epoch": next_policy,
                    "preview_id": preview["preview_id"],
                    "sweep_id": sweep_id,
                    "transition_run_id": transition_run_id,
                    "run_max_usd": preview["run_max_usd"],
                    "run_max_paid_reviews": preview["run_max_paid_reviews"],
                },
                at=now,
            )
            after = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1").fetchone()
            saved_settings = _autoanswers_settings_from_row(after, env=self.env)
            sweep = conn.execute("SELECT * FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps WHERE sweep_id=?",(sweep_id,)).fetchone()
            operator.record(conn, operator_command, before=current, after=after, settings=saved_settings,
                at=iso_utc(now), native_binding=dict(preview_id=preview['preview_id'],sweep_id=sweep_id,
                    transition_run_id=transition_run_id,run_max_usd=preview['run_max_usd'],run_max_paid_reviews=preview['run_max_paid_reviews']))
        return {"settings": saved_settings, "sweep": self._reconciliation_row(sweep)}

    @staticmethod
    def _reconciliation_row(row: Mapping[str, Any]) -> dict[str, Any]:
        result = dict(row)
        result["totals"] = json.loads(str(result.pop("totals_json")))
        result["progress"] = json.loads(str(result.pop("progress_json")))
        result["cursor"] = json.loads(str(result.pop("cursor_json") or "{}"))
        return result

    def reconciliation_status(self, sweep_id: str | None = None) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            if sweep_id:
                row = conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps WHERE sweep_id=?",
                    (_clean_text(sweep_id),),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps ORDER BY created_at DESC LIMIT 1"
                ).fetchone()
        if row is None:
            return None
        return self._reconciliation_row(row)

    @staticmethod
    def _reconciliation_outcome_class(outcome: str) -> str:
        if outcome in RECONCILIATION_ACTION_OUTCOMES:
            return "action"
        if outcome in RECONCILIATION_PRESERVED_OUTCOMES:
            return "preserved"
        return "unchanged"

    @classmethod
    def _acknowledge_reconciliation_member(
        cls,
        conn: sqlite3.Connection,
        *,
        sweep_id: str,
        feedback_id: str,
        content_version: int,
        content_version_hash: str,
        policy_epoch: int,
        transition_run_id: str,
        outcome: str,
        at: datetime,
    ) -> bool:
        fingerprint = "sha256:" + hashlib.sha256(
            canonical_json(
                {
                    "sweep_id": sweep_id,
                    "feedback_id": feedback_id,
                    "content_version": int(content_version),
                    "content_version_hash": content_version_hash,
                    "policy_epoch": int(policy_epoch),
                    "transition_run_id": transition_run_id,
                    "outcome": outcome,
                }
            ).encode("utf-8")
        ).hexdigest()
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswers_reconciliation_acknowledgements(
                sweep_id,feedback_id,content_version,content_version_hash,
                policy_epoch,transition_run_id,outcome,outcome_class,
                candidate_fingerprint,acknowledged_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                sweep_id,
                feedback_id,
                int(content_version),
                content_version_hash,
                int(policy_epoch),
                transition_run_id,
                outcome,
                cls._reconciliation_outcome_class(outcome),
                fingerprint,
                iso_utc(at),
            ),
        )
        return int(cursor.rowcount or 0) == 1

    def _reconcile_feedback_for_policy(
        self,
        *,
        sweep_id: str,
        feedback_id: str,
        content_version: int,
        content_version_hash: str,
        enable_epoch: int,
        policy_epoch: int,
        target_mode: str,
        transition_run_id: str,
        actor_id: str,
    ) -> str:
        now = self._now()
        regeneration_key: str | None = None
        outcome = "unchanged"
        with self.transaction() as conn:
            def acknowledge(name: str, row: Mapping[str, Any] | None = None) -> str:
                self._acknowledge_reconciliation_member(
                    conn,
                    sweep_id=_clean_text(sweep_id),
                    feedback_id=(
                        str(row["feedback_id"]) if row is not None else _clean_text(feedback_id)
                    ),
                    content_version=(
                        int(row["content_version"]) if row is not None else int(content_version)
                    ),
                    content_version_hash=(
                        str(row["content_version_hash"])
                        if row is not None
                        else _clean_text(content_version_hash)
                    ),
                    policy_epoch=policy_epoch,
                    transition_run_id=transition_run_id,
                    outcome=name,
                    at=now,
                )
                return name

            feedback = conn.execute(
                """
                SELECT *
                FROM sheet_vitrina_v1_wb_feedbacks
                WHERE feedback_id=?
                  AND content_version=?
                  AND content_version_hash=?
                """,
                (
                    _clean_text(feedback_id),
                    int(content_version),
                    _clean_text(content_version_hash),
                ),
            ).fetchone()
            if feedback is None:
                return acknowledge("missing")
            job = conn.execute(
                """
                SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs
                WHERE feedback_id=? AND content_version=? AND bundle_version=?
                """,
                (feedback_id, feedback["content_version"], PROMPT_BUNDLE_VERSION),
            ).fetchone()
            publication = (
                conn.execute(
                    "SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE processing_key=?",
                    (job["processing_key"],),
                ).fetchone()
                if job is not None
                else None
            )
            active_policy_row = conn.execute(
                "SELECT policy_version FROM sheet_vitrina_v1_wb_autoanswers_settings WHERE singleton=1"
            ).fetchone()
            active_policy_version = (
                str(active_policy_row["policy_version"] or "")
                if active_policy_row is not None
                else ""
            )
            if _feedback_row_officially_resolved(feedback):
                processed_without_answer = _stored_officially_processed(
                    feedback["raw_json"]
                )
                resolution_code = (
                    "official_processed_without_answer"
                    if processed_without_answer
                    else "external_answer_present"
                )
                if job is not None and str(job["state"]) != STATE_PUBLISHED:
                    conn.execute(
                        """
                        UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                        SET state=?, policy_epoch=?, policy_version=?, last_error_code=?, updated_at=?
                        WHERE processing_key=?
                        """,
                        (
                            STATE_SKIPPED,
                            policy_epoch,
                            DEFAULT_POLICY_VERSION,
                            resolution_code,
                            iso_utc(now),
                            job["processing_key"],
                        ),
                    )
                return acknowledge(
                    "official_processed_without_answer_skipped"
                    if processed_without_answer
                    else "external_answer_skipped",
                    feedback,
                )
            classification = str(
                feedback["content_classification"] or CONTENT_CLASS_INDETERMINATE
            )
            if classification == CONTENT_CLASS_INDETERMINATE:
                if job is None:
                    key = processing_key(str(feedback["feedback_id"]), int(feedback["content_version"]))
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswer_jobs(
                            processing_key, feedback_id, content_version,
                            content_version_hash, state, trigger_source,
                            bundle_version, evaluation_signature, policy_version,
                            enable_epoch, policy_epoch, processing_kind,
                            transition_run_id, review_reasons_json, available_at,
                            attempts, created_at, updated_at
                        ) VALUES(?,?,?,?,?,'policy_reconciliation',?,?,?,?,?,?,?,?,?,0,?,?)
                        """,
                        (
                            key,
                            feedback["feedback_id"],
                            feedback["content_version"],
                            feedback["content_version_hash"],
                            STATE_NEEDS_REVIEW,
                            PROMPT_BUNDLE_VERSION,
                            EVALUATION_SIGNATURE,
                            DEFAULT_POLICY_VERSION,
                            enable_epoch,
                            policy_epoch,
                            PROCESSING_KIND_FROZEN_AI,
                            transition_run_id,
                            canonical_json(["content_classification_indeterminate"]),
                            iso_utc(now),
                            iso_utc(now),
                            iso_utc(now),
                        ),
                    )
                    outcome = "classification_review_required"
                elif str(job["state"]) == STATE_PUBLISHED:
                    return acknowledge("published_preserved", feedback)
                else:
                    publication = conn.execute(
                        "SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE processing_key=?",
                        (job["processing_key"],),
                    ).fetchone()
                    if publication is not None and publication["write_started_at"]:
                        return acknowledge("readback_preserved", feedback)
                    conn.execute(
                        """
                        UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                        SET state=?, enable_epoch=?, policy_epoch=?, policy_version=?,
                            processing_kind=?, transition_run_id=?,
                            review_reasons_json=?, last_error_code='content_classification_indeterminate',
                            updated_at=? WHERE processing_key=?
                        """,
                        (
                            STATE_NEEDS_REVIEW,
                            enable_epoch,
                            policy_epoch,
                            DEFAULT_POLICY_VERSION,
                            PROCESSING_KIND_FROZEN_AI,
                            transition_run_id,
                            canonical_json(["content_classification_indeterminate"]),
                            iso_utc(now),
                            job["processing_key"],
                        ),
                    )
                    if publication is not None:
                        conn.execute(
                            "UPDATE sheet_vitrina_v1_wb_publication_jobs SET state=?, last_error_code='content_classification_indeterminate', updated_at=? WHERE publication_key=?",
                            (STATE_NEEDS_REVIEW, iso_utc(now), publication["publication_key"]),
                        )
                    outcome = "classification_review_required"
            elif job is None:
                key = processing_key(str(feedback["feedback_id"]), int(feedback["content_version"]))
                processing_kind = (
                    PROCESSING_KIND_RATING_ONLY_TEMPLATE
                    if str(feedback["content_classification"]) == CONTENT_CLASS_RATING_ONLY
                    else PROCESSING_KIND_FROZEN_AI
                )
                positive = self._simple_positive_template(conn, feedback)
                if positive is not None:
                    processing_kind = PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE
                conn.execute(
                    """
                    INSERT OR IGNORE INTO sheet_vitrina_v1_wb_autoanswer_jobs(
                        processing_key, feedback_id, content_version,
                        content_version_hash, state, trigger_source,
                        bundle_version, evaluation_signature, policy_version,
                        enable_epoch, policy_epoch, processing_kind,
                        transition_run_id, available_at, attempts,
                        created_at, updated_at
                    ) VALUES(?,?,?,?,?,'policy_reconciliation',?,?,?,?,?,?,?,?,0,?,?)
                    """,
                    (
                        key,
                        feedback["feedback_id"],
                        feedback["content_version"],
                        feedback["content_version_hash"],
                        STATE_QUEUED,
                        PROMPT_BUNDLE_VERSION,
                        EVALUATION_SIGNATURE,
                        DEFAULT_POLICY_VERSION,
                        enable_epoch,
                        policy_epoch,
                        processing_kind,
                        transition_run_id,
                        iso_utc(now),
                        iso_utc(now),
                        iso_utc(now),
                    ),
                )
                if positive is not None:
                    conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET result_json=? WHERE processing_key=?",
                                 (canonical_json({"pipeline_result": {"server_policy_contract": SIMPLE_POSITIVE_CONTRACT}}), key))
                outcome = "generation_queued"
            elif int(job["policy_epoch"] or 0) == policy_epoch:
                return acknowledge("already_reconciled", feedback)
            elif str(job["state"]) == STATE_PUBLISHED:
                return acknowledge("published_preserved", feedback)
            elif publication is not None and publication["write_started_at"]:
                # A possible write is reconciled only by readback; policy
                # transitions must never manufacture a second POST.
                return acknowledge("readback_preserved", feedback)
            elif (
                active_policy_version == DEFAULT_POLICY_VERSION
                and publication is not None
                and not publication["write_started_at"]
                and bool(job["final_reply"])
                and str(job["final_reply_sha256"] or "")
                == str(publication["normalized_reply_sha256"] or "")
                and final_reply_hash(str(publication["exact_reply"] or ""))
                == str(publication["normalized_reply_sha256"] or "")
                and bool(job["hard_gates_passed"])
                and bool(job["node_contract_valid"])
                and not bool(job["fallback_used"])
                and not bool(job["media_uncertain"])
                and str(job["final_route"] or "") != "seller_chat"
                and _automatic_chat_evidence_valid(job)
            ):
                # The immutable reply and zero-write publication evidence can
                # be rebound to the new epoch without another AI call or WB
                # POST.  A rating-only reply whose classification later became
                # content-bearing remains a safe generic acknowledgement, but
                # is relabelled public_only so the current invariant is honest.
                adopted_route = str(job["final_route"] or "")
                if (
                    adopted_route == ROUTE_RATING_ONLY_TEMPLATE
                    and classification != CONTENT_CLASS_RATING_ONLY
                ):
                    adopted_route = "public_only"
                try:
                    adopted_result = json.loads(str(job["result_json"] or "{}"))
                except json.JSONDecodeError:
                    adopted_result = {}
                if not isinstance(adopted_result, dict):
                    adopted_result = {}
                if adopted_route != str(job["final_route"] or ""):
                    adopted_result["server_policy_rebind"] = {
                        "contract": "wb_autoanswers_backlog_recovery_v1",
                        "source_route": str(job["final_route"] or ""),
                        "source_reply_sha256": str(job["final_reply_sha256"] or ""),
                        "publication_route": adopted_route,
                        "reason": "current_content_classification_is_not_rating_only",
                        "operator_handoff": False,
                        "model_calls": 0,
                    }
                    adopted_result["final_route"] = adopted_route
                    adopted_result["final_reply"] = str(job["final_reply"] or "")
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                    SET state=?,enable_epoch=?,policy_epoch=?,policy_version=?,
                        transition_run_id=?,final_route=?,result_json=?,regeneration_required=0,
                        regeneration_reason=NULL,review_reasons_json='[]',
                        last_error_code=NULL,updated_at=?
                    WHERE processing_key=?
                    """,
                    (
                        STATE_APPROVED,
                        enable_epoch,
                        policy_epoch,
                        DEFAULT_POLICY_VERSION,
                        transition_run_id,
                        adopted_route,
                        canonical_json(adopted_result),
                        iso_utc(now),
                        job["processing_key"],
                    ),
                )
                conn.execute(
                    """
                    UPDATE sheet_vitrina_v1_wb_publication_jobs
                    SET state=?,policy_epoch=?,mode_at_enqueue=?,
                        transition_run_id=?,last_error_code=NULL,available_at=?,
                        lease_owner=NULL,lease_until=NULL,updated_at=?
                    WHERE publication_key=?
                    """,
                    (
                        STATE_APPROVED,
                        policy_epoch,
                        target_mode,
                        transition_run_id,
                        iso_utc(now),
                        iso_utc(now),
                        publication["publication_key"],
                    ),
                )
                self._audit(
                    conn,
                    aggregate_type="publication_job",
                    aggregate_id=str(publication["publication_key"]),
                    event_type="publication_rebound_without_new_ai_or_post",
                    actor_type="policy",
                    actor_id=DEFAULT_POLICY_VERSION,
                    details={
                        "policy_epoch": policy_epoch,
                        "reply_sha256": publication["normalized_reply_sha256"],
                        "write_attempts": 0,
                        "provider_calls": 0,
                        "route": adopted_route,
                    },
                    at=now,
                    previous_state=str(publication["state"]),
                    next_state=STATE_APPROVED,
                )
                outcome = "publication_rebound"
            elif str(job["state"]) == STATE_SKIPPED:
                # A frozen prefilter result is already a terminal, zero-cost
                # evaluation for this immutable content/bundle identity.
                # Adopting a new policy epoch must not claim the same key
                # again: its settled reservation is immutable evidence and a
                # second claim would otherwise reach the provider boundary
                # without an active reservation.
                outcome = "skipped_preserved"
            elif (
                str(job["state"]) == STATE_TERMINAL_ERROR
                or (
                    str(job["state"]) == STATE_NEEDS_REVIEW
                    and (
                        publication is not None
                        or not (
                            bool(job["regeneration_required"])
                            or bool(job["media_uncertain"])
                        )
                    )
                )
            ):
                # Human-only and terminal outcomes remain visible but are not
                # automatic work.  Adopting the new run identity must not turn
                # them back into paid generation or hold the rating-only gate.
                outcome = (
                    "review_required_preserved"
                    if str(job["state"]) == STATE_NEEDS_REVIEW
                    else "terminal_error_preserved"
                )
            elif bool(job["regeneration_required"]) or bool(job["media_uncertain"]):
                if publication is None:
                    regeneration_key = str(job["processing_key"])
                    outcome = "regeneration_queued"
                else:
                    # Publication aggregates are immutable evidence for an
                    # exact reply.  They cannot be replaced by regeneration,
                    # so preserve both rows unchanged for explicit review instead of
                    # repeatedly calling request_regeneration(), which must
                    # continue to reject publication-bound jobs.
                    outcome = "publication_bound_regeneration_preserved"
            else:
                ready = (
                    bool(job["final_reply"])
                    and bool(job["hard_gates_passed"])
                    and bool(job["node_contract_valid"])
                    and not bool(job["fallback_used"])
                )
                if ready:
                    route = str(job["final_route"] or "")
                    chat_evidence_valid = _automatic_chat_evidence_valid(job)
                    manual_revalidation = bool(job["manual_reply"])
                    auto_allowed = (
                        target_mode != MODE_DRAFT_ONLY
                        and route != "seller_chat"
                        and chat_evidence_valid
                        and not manual_revalidation
                        and (target_mode == MODE_AUTO_ALL or route in AUTO_SAFE_ROUTES)
                    )
                    next_state = STATE_APPROVED if auto_allowed else (
                        STATE_GENERATED if target_mode == MODE_DRAFT_ONLY else STATE_NEEDS_REVIEW
                    )
                    reasons: list[str] = []
                    if route == "seller_chat":
                        reasons.append("seller_chat_review_only")
                    if not chat_evidence_valid:
                        reasons.append("chat_invitation_invalid")
                    if manual_revalidation:
                        reasons.append("manual_revalidation_required")
                    if target_mode == MODE_AUTO_SAFE and route not in AUTO_SAFE_ROUTES:
                        reasons.append("route_not_in_auto_safe_allowlist")
                    conn.execute(
                        """
                        UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                        SET state=?, enable_epoch=?, policy_epoch=?, policy_version=?, transition_run_id=?, review_reasons_json=?, updated_at=?
                        WHERE processing_key=?
                        """,
                        (next_state, enable_epoch, policy_epoch, DEFAULT_POLICY_VERSION, transition_run_id, canonical_json(reasons), iso_utc(now), job["processing_key"]),
                    )
                    adopted = dict(job)
                    adopted["policy_epoch"] = policy_epoch
                    adopted["transition_run_id"] = transition_run_id
                    if auto_allowed:
                        reply = str(job["final_reply"])
                        reply_sha = str(job["final_reply_sha256"])
                        if publication is None:
                            self._create_publication_job(
                                conn,
                                job=adopted,
                                reply=reply,
                                reply_sha=reply_sha,
                                request_source="automatic",
                                requested_by=None,
                                mode_at_enqueue=target_mode,
                                manual_edit_revision=None,
                                at=now,
                            )
                        elif not publication["write_started_at"] and str(
                            publication["normalized_reply_sha256"]
                        ) == reply_sha:
                            conn.execute(
                                """
                                UPDATE sheet_vitrina_v1_wb_publication_jobs
                                SET state=?, policy_epoch=?, mode_at_enqueue=?,
                                    transition_run_id=?, last_error_code=NULL, available_at=?, updated_at=?
                                WHERE publication_key=?
                                """,
                                (
                                    STATE_APPROVED,
                                    policy_epoch,
                                    target_mode,
                                    transition_run_id,
                                    iso_utc(now),
                                    iso_utc(now),
                                    publication["publication_key"],
                                ),
                            )
                        outcome = "publication_queued"
                    else:
                        if publication is not None and not publication["write_started_at"]:
                            conn.execute(
                                """
                                UPDATE sheet_vitrina_v1_wb_publication_jobs
                                SET state=?, last_error_code='policy_epoch_stale', updated_at=?
                                WHERE publication_key=?
                                """,
                                (STATE_NEEDS_REVIEW, iso_utc(now), publication["publication_key"]),
                            )
                        outcome = "draft_reused" if next_state == STATE_GENERATED else "review_required"
                elif str(job["state"]) in {STATE_QUEUED, STATE_PROCESSING, STATE_RETRYABLE_ERROR}:
                    conn.execute(
                        """
                        UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                        SET enable_epoch=?, policy_epoch=?, policy_version=?, trigger_source=CASE
                              WHEN manual_started=1 THEN trigger_source ELSE 'policy_reconciliation' END,
                            transition_run_id=?,
                            state=CASE WHEN state=? THEN ? ELSE state END,
                            available_at=CASE WHEN state=? THEN ? ELSE available_at END,
                            updated_at=? WHERE processing_key=?
                        """,
                        (
                            enable_epoch,
                            policy_epoch,
                            DEFAULT_POLICY_VERSION,
                            transition_run_id,
                            STATE_RETRYABLE_ERROR,
                            STATE_QUEUED,
                            STATE_RETRYABLE_ERROR,
                            iso_utc(now),
                            iso_utc(now),
                            job["processing_key"],
                        ),
                    )
                    outcome = "inflight_adopted"
                else:
                    conn.execute(
                        """
                        UPDATE sheet_vitrina_v1_wb_autoanswer_jobs
                        SET state=?, enable_epoch=?, policy_epoch=?, policy_version=?, transition_run_id=?, trigger_source='policy_reconciliation',
                            available_at=?, last_error_code=NULL, updated_at=?
                        WHERE processing_key=?
                        """,
                        (STATE_QUEUED, enable_epoch, policy_epoch, DEFAULT_POLICY_VERSION, transition_run_id, iso_utc(now), iso_utc(now), job["processing_key"]),
                    )
                    outcome = "generation_queued"
            self._audit(
                conn,
                aggregate_type="feedback",
                aggregate_id=str(feedback["feedback_id"]),
                event_type="policy_reconciled",
                actor_type="policy",
                actor_id=_clean_text(actor_id),
                details={"policy_epoch": policy_epoch, "mode": target_mode, "outcome": outcome, "transition_run_id": transition_run_id},
                at=now,
            )
            if regeneration_key is None:
                acknowledge(outcome, feedback)
        if regeneration_key:
            self.request_regeneration(
                regeneration_key,
                actor_id=actor_id,
                trigger_source="policy_reconciliation",
                transition_run_id=transition_run_id,
            )
            with self.transaction() as conn:
                self._acknowledge_reconciliation_member(
                    conn,
                    sweep_id=_clean_text(sweep_id),
                    feedback_id=_clean_text(feedback_id),
                    content_version=int(content_version),
                    content_version_hash=_clean_text(content_version_hash),
                    policy_epoch=policy_epoch,
                    transition_run_id=transition_run_id,
                    outcome=outcome,
                    at=now,
                )
        return outcome

    def reconcile_policy_sweep_once(
        self,
        *,
        worker_id: str,
        batch_size: int = 25,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> dict[str, Any] | None:
        settings = self.assert_effective_on(operation="policy reconciliation")
        if settings.mode == MODE_MANUAL:
            return None
        now = self._now()
        lease_until = now + timedelta(seconds=max(1, int(lease_seconds)))
        queue_blocked = False
        paid_blocked = False
        pause_reason: str | None = None
        budget = self.budget_status()
        reservation = _money(settings.max_reservation_per_review_usd)
        if _money(budget["available_hourly_usd"]) < reservation:
            paid_blocked = True
            pause_reason = "hourly_budget_reached"
        elif _money(budget["available_daily_usd"]) < reservation:
            paid_blocked = True
            pause_reason = "daily_budget_reached"
        elif _money(budget["available_monthly_usd"]) < reservation:
            paid_blocked = True
            pause_reason = "monthly_budget_reached"
        elif budget["paid_reviews_last_hour"] >= settings.max_paid_reviews_per_hour:
            paid_blocked = True
            pause_reason = "paid_reviews_hourly_limit"
        with self.transaction() as conn:
            sweep = conn.execute(
                """
                SELECT * FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps
                WHERE policy_epoch=? AND (
                    state IN ('queued','retryable_error') OR
                    (state='processing' AND lease_until<=?)
                ) ORDER BY created_at LIMIT 1
                """,
                (settings.policy_epoch, iso_utc(now)),
            ).fetchone()
            if sweep is None:
                return None
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps
                SET state='processing', lease_owner=?, lease_until=?, updated_at=?
                WHERE sweep_id=?
                """,
                (_clean_text(worker_id), iso_utc(lease_until), iso_utc(now), sweep["sweep_id"]),
            )
            priority_bucket = self._automatic_priority_bucket(
                conn,
                transition_run_id=str(sweep["transition_run_id"] or sweep["sweep_id"]),
                policy_epoch=settings.policy_epoch,
                target_mode=settings.mode,
            )
            outstanding = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*)
                    FROM sheet_vitrina_v1_wb_autoanswer_jobs j
                    JOIN sheet_vitrina_v1_wb_feedbacks f
                      ON f.feedback_id=j.feedback_id AND f.content_version=j.content_version
                    WHERE j.policy_epoch=? AND j.state IN (?,?,?)
                      AND (
                        j.state=?
                        OR {OVERDUE_SQL}
                        OR (
                          CASE f.content_classification
                            WHEN ? THEN CASE WHEN f.rating BETWEEN 1 AND 5
                                             THEN f.rating ELSE ? END
                            WHEN ? THEN ?
                            ELSE ?
                          END
                        )=?
                      )
                    """,
                    (
                        settings.policy_epoch,
                        STATE_QUEUED,
                        STATE_PROCESSING,
                        STATE_RETRYABLE_ERROR,
                        STATE_PROCESSING,
                        iso_utc(now - QUEUE_PROMOTION),
                        CONTENT_CLASS_CONTENT_BEARING,
                        AUTOMATIC_PRIORITY_INDETERMINATE,
                        CONTENT_CLASS_INDETERMINATE,
                        AUTOMATIC_PRIORITY_INDETERMINATE,
                        AUTOMATIC_PRIORITY_RATING_ONLY,
                        priority_bucket,
                    ),
                ).fetchone()[0]
            )
            capacity = max(0, settings.max_materialized_processing_jobs - outstanding)
            if capacity == 0:
                queue_blocked = True
                pause_reason = "processing_queue_depth_limit"
            run_usage = conn.execute(
                """
                SELECT COALESCE(SUM(CAST(actual_cost_usd AS REAL)),0) AS actual,
                       COALESCE(SUM(CASE WHEN status='reserved' THEN CAST(reserved_usd AS REAL) ELSE 0 END),0) AS reserved,
                       COALESCE(SUM(CASE WHEN status='settled' AND CAST(actual_cost_usd AS REAL)>0 THEN 1 ELSE 0 END),0) AS paid
                FROM sheet_vitrina_v1_wb_autoanswers_budget_reservations
                WHERE transition_run_id=?
                """,
                (str(sweep["transition_run_id"] or sweep["sweep_id"]),),
            ).fetchone()
            failed_run_usage = conn.execute(
                """
                SELECT COALESCE(SUM(CAST(actual_cost_usd AS REAL)),0) AS actual,
                       COALESCE(SUM(CASE WHEN CAST(actual_cost_usd AS REAL)>0 THEN 1 ELSE 0 END),0) AS paid
                FROM sheet_vitrina_v1_wb_autoanswers_failed_cost_events
                WHERE transition_run_id=?
                """,
                (str(sweep["transition_run_id"] or sweep["sweep_id"]),),
            ).fetchone()
            uncertainty_run_usage = _money(
                conn.execute(
                    """
                    SELECT
                        (SELECT COALESCE(SUM(upper_bound_usd),0)
                         FROM sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds
                         WHERE transition_run_id=?)
                        +
                        (SELECT COALESCE(SUM(upper_bound_usd),0)
                         FROM sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts
                         WHERE transition_run_id=?)
                    """,
                    (
                        str(sweep["transition_run_id"] or sweep["sweep_id"]),
                        str(sweep["transition_run_id"] or sweep["sweep_id"]),
                    ),
                ).fetchone()[0]
            )
            if sweep["run_max_usd"] is not None and _money(run_usage["actual"]) + _money(failed_run_usage["actual"]) + _money(run_usage["reserved"]) + uncertainty_run_usage + _money(settings.max_reservation_per_review_usd) > _money(sweep["run_max_usd"]):
                paid_blocked = True
                pause_reason = "run_budget_reached"
            if sweep["run_max_paid_reviews"] is not None and int(run_usage["paid"] or 0) + int(failed_run_usage["paid"] or 0) >= int(sweep["run_max_paid_reviews"]):
                paid_blocked = True
                pause_reason = "run_review_limit_reached"
            has_exact_scope = bool(
                conn.execute(
                    "SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_scope WHERE sweep_id=? LIMIT 1",
                    (sweep["sweep_id"],),
                ).fetchone()
            )
            membership_clause = (
                "AND (EXISTS(SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_scope rs "
                "WHERE rs.sweep_id=? AND rs.feedback_id=f.feedback_id "
                "AND rs.content_version_at_preview=f.content_version "
                "AND rs.content_version_hash_at_preview=f.content_version_hash) "
                "OR EXISTS(SELECT 1 FROM sheet_vitrina_v1_wb_autoanswers_rolling_admissions ra "
                "WHERE ra.transition_run_id=? AND ra.feedback_id=f.feedback_id "
                "AND ra.content_version=f.content_version "
                "AND ra.content_version_hash=f.content_version_hash))"
                if has_exact_scope
                else ""
            )
            scope_clause = "AND substr(COALESCE(f.created_at_wb,f.first_seen_at),1,10)<=?" if sweep["scope_to"] else ""
            params: list[Any] = [
                PROMPT_BUNDLE_VERSION,
                sweep["scope_from"],
                sweep["sweep_id"],
                STATE_NEEDS_REVIEW,
                STATE_TERMINAL_ERROR,
                STATE_SKIPPED,
                STATE_PUBLISHED,
                settings.policy_epoch,
                CONTENT_CLASS_CONTENT_BEARING,
                AUTOMATIC_PRIORITY_INDETERMINATE,
                CONTENT_CLASS_INDETERMINATE,
                AUTOMATIC_PRIORITY_INDETERMINATE,
                AUTOMATIC_PRIORITY_RATING_ONLY,
                priority_bucket,
                iso_utc(now - QUEUE_PROMOTION),
                int(queue_blocked),
                int(paid_blocked),
                CONTENT_CLASS_RATING_ONLY,
                CONTENT_CLASS_INDETERMINATE,
                STATE_NEEDS_REVIEW,
                STATE_TERMINAL_ERROR,
            ]
            if has_exact_scope:
                params.extend(
                    [
                        sweep["sweep_id"],
                        str(sweep["transition_run_id"] or sweep["sweep_id"]),
                    ]
                )
            if sweep["scope_to"]:
                params.append(sweep["scope_to"])
            params.extend([settings.policy_epoch, iso_utc(now - QUEUE_PROMOTION)])
            params.append(min(25, max(1, min(int(batch_size), capacity if not queue_blocked else 25))))
            candidates = conn.execute(
                f"""
                SELECT
                    f.feedback_id,
                    f.content_version,
                    f.content_version_hash,
                    j.state AS job_state,
                    j.policy_epoch AS job_policy_epoch
                FROM sheet_vitrina_v1_wb_feedbacks f
                LEFT JOIN sheet_vitrina_v1_wb_autoanswer_jobs j
                  ON j.feedback_id=f.feedback_id AND j.content_version=f.content_version
                 AND j.bundle_version=?
                WHERE substr(COALESCE(f.created_at_wb,f.first_seen_at),1,10)>=?
                  AND NOT EXISTS(
                    SELECT 1
                    FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_acknowledgements a
                    WHERE a.sweep_id=?
                      AND a.feedback_id=f.feedback_id
                      AND a.content_version=f.content_version
                      AND a.content_version_hash=f.content_version_hash
                  )
                  AND (
                    COALESCE(f.answer_text,'')<>''
                    OR COALESCE(json_extract(f.raw_json,'$.state'),'')='wbRu'
                    OR j.state IN (?,?,?,?)
                    OR COALESCE(j.policy_epoch,-1)=?
                    OR (
                      CASE f.content_classification
                        WHEN ? THEN CASE WHEN f.rating BETWEEN 1 AND 5
                                         THEN f.rating ELSE ? END
                        WHEN ? THEN ?
                        ELSE ?
                      END
                    )=?
                    OR {OVERDUE_SQL}
                  )
                  AND (?=0 OR COALESCE(f.answer_text,'')<>''
                       OR COALESCE(json_extract(f.raw_json,'$.state'),'')='wbRu'
                       OR j.final_reply IS NOT NULL)
                  AND (?=0 OR COALESCE(f.answer_text,'')<>''
                       OR COALESCE(json_extract(f.raw_json,'$.state'),'')='wbRu'
                       OR j.final_reply IS NOT NULL
                       OR f.content_classification IN (?,?)
                       OR j.state IN (?,?))
                  {membership_clause}
                  {scope_clause}
                ORDER BY
                  CASE
                    WHEN COALESCE(f.answer_text,'')<>''
                      OR COALESCE(json_extract(f.raw_json,'$.state'),'')='wbRu'
                    THEN 1
                    WHEN COALESCE(j.policy_epoch,-1)=? THEN 2
                    WHEN j.state='needs_review'
                         AND (
                           COALESCE(j.regeneration_required,0)=1
                           OR COALESCE(j.media_uncertain,0)=1
                         )
                         AND NOT EXISTS(
                           SELECT 1
                           FROM sheet_vitrina_v1_wb_publication_jobs action_p
                           WHERE action_p.processing_key=j.processing_key
                         )
                      THEN 0
                    WHEN j.state IN ('needs_review','terminal_error','skipped','published') THEN 1
                    ELSE 0
                  END,
                  {_automatic_priority_order_sql()}
                LIMIT ?
                """,
                params,
            ).fetchall()
        candidate_batch_fingerprint = (
            "sha256:"
            + hashlib.sha256(
                canonical_json(
                    [
                        {
                            "feedback_id": str(candidate["feedback_id"]),
                            "content_version": int(candidate["content_version"]),
                            "content_version_hash": str(candidate["content_version_hash"]),
                            "job_state": candidate["job_state"],
                            "job_policy_epoch": candidate["job_policy_epoch"],
                        }
                        for candidate in candidates
                    ]
                ).encode("utf-8")
            ).hexdigest()
            if candidates
            else None
        )
        outcomes: dict[str, int] = {}
        for candidate in candidates:
            name = self._reconcile_feedback_for_policy(
                sweep_id=str(sweep["sweep_id"]),
                feedback_id=str(candidate["feedback_id"]),
                content_version=int(candidate["content_version"]),
                content_version_hash=str(candidate["content_version_hash"]),
                enable_epoch=settings.enable_epoch,
                policy_epoch=settings.policy_epoch,
                target_mode=settings.mode,
                transition_run_id=str(sweep["transition_run_id"] or sweep["sweep_id"]),
                actor_id=worker_id,
            )
            outcomes[name] = outcomes.get(name, 0) + 1
        with self.transaction() as conn:
            current = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps WHERE sweep_id=?",
                (sweep["sweep_id"],),
            ).fetchone()
            previous_cursor = json.loads(str(current["cursor_json"] or "{}"))
            outcome_rows = conn.execute(
                """
                SELECT outcome,COUNT(*) AS count
                FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_acknowledgements
                WHERE sweep_id=?
                GROUP BY outcome
                ORDER BY outcome
                """,
                (sweep["sweep_id"],),
            ).fetchall()
            progress = {
                str(row["outcome"]): int(row["count"] or 0)
                for row in outcome_rows
            }
            acknowledgement_stats = conn.execute(
                """
                SELECT
                    COUNT(*) AS acknowledged,
                    SUM(CASE WHEN outcome_class='action' THEN 1 ELSE 0 END) AS actions,
                    SUM(CASE WHEN outcome_class='preserved' THEN 1 ELSE 0 END) AS preserved,
                    SUM(CASE WHEN outcome_class='unchanged' THEN 1 ELSE 0 END) AS unchanged,
                    MIN(acknowledged_at) AS first_acknowledged_at,
                    MAX(acknowledged_at) AS last_acknowledged_at
                FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_acknowledgements
                WHERE sweep_id=?
                """,
                (sweep["sweep_id"],),
            ).fetchone()
            membership_stats = conn.execute(
                """
                WITH active_members AS (
                    SELECT
                        rs.feedback_id,
                        rs.content_version_at_preview AS content_version,
                        rs.content_version_hash_at_preview AS content_version_hash
                    FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_scope rs
                    WHERE rs.sweep_id=?
                    UNION
                    SELECT
                        ra.feedback_id,
                        ra.content_version,
                        ra.content_version_hash
                    FROM sheet_vitrina_v1_wb_autoanswers_rolling_admissions ra
                    WHERE ra.transition_run_id=?
                )
                SELECT
                    COUNT(*) AS membership_total,
                    SUM(
                        CASE WHEN EXISTS(
                            SELECT 1
                            FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_acknowledgements a
                            WHERE a.sweep_id=?
                              AND a.feedback_id=m.feedback_id
                              AND a.content_version=m.content_version
                              AND a.content_version_hash=m.content_version_hash
                        )
                        THEN 1 ELSE 0 END
                    ) AS reconciled_total,
                    SUM(
                        CASE WHEN
                            NOT EXISTS(
                                SELECT 1
                                FROM sheet_vitrina_v1_wb_autoanswers_reconciliation_acknowledgements a
                                WHERE a.sweep_id=?
                                  AND a.feedback_id=m.feedback_id
                                  AND a.content_version=m.content_version
                                  AND a.content_version_hash=m.content_version_hash
                            )
                            AND EXISTS(
                                SELECT 1
                                FROM sheet_vitrina_v1_wb_autoanswer_jobs j
                                WHERE j.feedback_id=m.feedback_id
                                  AND j.content_version=m.content_version
                                  AND j.content_version_hash=m.content_version_hash
                                  AND j.bundle_version=?
                                  AND j.policy_epoch=?
                            )
                        THEN 1 ELSE 0 END
                    ) AS already_current
                FROM active_members m
                JOIN sheet_vitrina_v1_wb_feedbacks f
                  ON f.feedback_id=m.feedback_id
                 AND f.content_version=m.content_version
                 AND f.content_version_hash=m.content_version_hash
                """,
                (
                    sweep["sweep_id"],
                    str(sweep["transition_run_id"] or sweep["sweep_id"]),
                    sweep["sweep_id"],
                    sweep["sweep_id"],
                    PROMPT_BUNDLE_VERSION,
                    settings.policy_epoch,
                ),
            ).fetchone()
            already_current = int(membership_stats["already_current"] or 0)
            if already_current:
                progress["already_current"] = already_current
            acknowledged = int(acknowledgement_stats["acknowledged"] or 0)
            previous_acknowledged = int(
                previous_cursor.get("acknowledged_total") or 0
            )
            new_acknowledgements = max(0, acknowledged - previous_acknowledged)
            repeated_batches = (
                int(previous_cursor.get("repeated_candidate_batches") or 0) + 1
                if candidate_batch_fingerprint
                and candidate_batch_fingerprint
                == previous_cursor.get("candidate_batch_fingerprint")
                and new_acknowledgements == 0
                else 0
            )
            remaining_priority_bucket = self._automatic_priority_bucket(
                conn,
                transition_run_id=str(sweep["transition_run_id"] or sweep["sweep_id"]),
                policy_epoch=settings.policy_epoch,
                target_mode=settings.mode,
            )
            membership_total = int(membership_stats["membership_total"] or 0)
            reconciled_total = min(
                membership_total,
                int(membership_stats["reconciled_total"] or 0),
            )
            reconciliation_remaining = max(0, membership_total - reconciled_total)
            state = (
                "queued"
                if reconciliation_remaining > 0
                or queue_blocked
                or remaining_priority_bucket is not None
                else "succeeded"
            )
            previous_observed_at = parse_timestamp(
                previous_cursor.get("observed_at")
            )
            elapsed_minutes = (
                max(
                    1.0 / 60.0,
                    (now - previous_observed_at).total_seconds() / 60.0,
                )
                if previous_observed_at is not None
                else None
            )
            rate_per_minute = (
                round(new_acknowledgements / elapsed_minutes, 3)
                if elapsed_minutes and new_acknowledgements > 0
                else 0.0
            )
            eta_minutes = (
                round(reconciliation_remaining / rate_per_minute, 1)
                if rate_per_minute > 0 and reconciliation_remaining > 0
                else 0.0
                if reconciliation_remaining == 0
                else None
            )
            previous_bucket = previous_cursor.get("priority_bucket")
            bucket_since = (
                previous_cursor.get("priority_bucket_since")
                if previous_bucket == remaining_priority_bucket
                else iso_utc(now)
                if remaining_priority_bucket is not None
                else None
            )
            last_progress_at = (
                iso_utc(now)
                if new_acknowledgements > 0
                else previous_cursor.get("last_progress_at")
            )
            action_count = int(acknowledgement_stats["actions"] or 0)
            previous_action_count = int(previous_cursor.get("action_total") or 0)
            cursor = {
                "last_feedback_id": str(candidates[-1]["feedback_id"]) if candidates else None,
                "materialized_total": reconciled_total,
                "acknowledged_total": acknowledged,
                "action_total": action_count,
                "preserved_total": int(acknowledgement_stats["preserved"] or 0),
                "unchanged_total": int(acknowledgement_stats["unchanged"] or 0),
                "membership_total": membership_total,
                "reconciliation_remaining": reconciliation_remaining,
                "last_progress_at": last_progress_at,
                "last_action_at": (
                    iso_utc(now)
                    if action_count > previous_action_count
                    else previous_cursor.get("last_action_at")
                ),
                "candidate_batch_fingerprint": candidate_batch_fingerprint,
                "repeated_candidate_batches": repeated_batches,
                "rate_per_minute": rate_per_minute,
                "eta_minutes": eta_minutes,
                "queue_depth": outstanding,
                "priority_bucket": remaining_priority_bucket,
                "priority_bucket_since": bucket_since,
                "observed_at": iso_utc(now),
            }
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps
                SET state=?, cursor_json=?, progress_json=?, pause_reason=?, lease_owner=NULL, lease_until=NULL,
                    completed_at=CASE WHEN ?='succeeded' THEN ? ELSE completed_at END,
                    updated_at=? WHERE sweep_id=?
                """,
                (
                    state,
                    canonical_json(cursor),
                    canonical_json(progress),
                    pause_reason,
                    state,
                    iso_utc(now),
                    iso_utc(now),
                    sweep["sweep_id"],
                ),
            )
        return self.reconciliation_status(str(sweep["sweep_id"]))

    def list_feedbacks(
        self,
        *,
        page: int = 1,
        page_size: int = 50,
        filters: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        page_number = max(1, int(page))
        size = min(100, max(1, int(page_size)))
        source = filters or {}
        clauses: list[str] = []
        params: list[Any] = []
        if source.get("unanswered") in {True, "true", "1", 1}:
            clauses.extend(
                [
                    "COALESCE(f.answer_text,'')=''",
                    "COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'",
                ]
            )
        if source.get("rating") not in (None, ""):
            clauses.append("f.rating=?")
            params.append(int(source["rating"]))
        if source.get("route"):
            clauses.append("j.final_route=?")
            params.append(_clean_text(source["route"]))
        if source.get("status"):
            clauses.append("COALESCE(j.state,f.sync_status)=?")
            params.append(_clean_text(source["status"]))
        if source.get("content_classification"):
            classification = _clean_text(source["content_classification"])
            if classification not in {
                CONTENT_CLASS_CONTENT_BEARING,
                CONTENT_CLASS_RATING_ONLY,
                CONTENT_CLASS_INDETERMINATE,
            }:
                raise ValueError("unsupported content classification filter")
            clauses.append("f.content_classification=?")
            params.append(classification)
        system_answer = _clean_text(source.get("system_answer"))
        system_filters = {
            "created": "j.final_reply IS NOT NULL",
            "missing": "j.final_reply IS NULL",
            "awaiting_generation": "(j.processing_key IS NULL OR j.state='queued')",
            "processing": "j.state='processing'",
            "needs_review": "j.state='needs_review'",
            "ready_publication": "j.state='approved'",
            "publication_queue": "p.state IN ('approved','publishing')",
            "published": "p.state='published'",
            "error": "(j.state IN ('retryable_error','terminal_error') OR p.state IN ('retryable_error','terminal_error'))",
        }
        if system_answer:
            if system_answer not in system_filters:
                raise ValueError("unsupported system_answer filter")
            clauses.append(system_filters[system_answer])
        if source.get("sku"):
            clauses.append("(CAST(f.nm_id AS TEXT)=? OR f.supplier_article=?)")
            params.extend([_clean_text(source["sku"]), _clean_text(source["sku"])])
        if source.get("has_photo") in {True, "true", "1", 1}:
            clauses.append("f.has_photo=1")
        if source.get("has_video") in {True, "true", "1", 1}:
            clauses.append("f.has_video=1")
        if source.get("needs_review") in {True, "true", "1", 1}:
            clauses.append("j.state=?")
            params.append(STATE_NEEDS_REVIEW)
        if source.get("published") in {True, "true", "1", 1}:
            clauses.append("j.state=?")
            params.append(STATE_PUBLISHED)
        if source.get("error") in {True, "true", "1", 1}:
            clauses.append("j.state IN (?,?)")
            params.extend([STATE_RETRYABLE_ERROR, STATE_TERMINAL_ERROR])
        if source.get("date_from"):
            clauses.append("substr(COALESCE(f.created_at_wb,f.first_seen_at),1,10)>=?")
            params.append(_clean_text(source["date_from"]))
        if source.get("date_to"):
            clauses.append("substr(COALESCE(f.created_at_wb,f.first_seen_at),1,10)<=?")
            params.append(_clean_text(source["date_to"]))
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        # The native (feedback_id, content_version, ...) indexes bound each
        # latest-row lookup to this feedback's own history. Ranking SELECT *
        # over both complete job tables copied large result/reply blobs twice
        # per page, even when the caller filtered a single SKU or date.
        job_join = """
            LEFT JOIN sheet_vitrina_v1_wb_autoanswer_jobs j ON j.processing_key=(
                SELECT j2.processing_key FROM sheet_vitrina_v1_wb_autoanswer_jobs j2
                WHERE j2.feedback_id=f.feedback_id
                ORDER BY j2.content_version DESC, j2.created_at DESC, j2.processing_key DESC LIMIT 1
            )
        """
        publication_join = """
            LEFT JOIN sheet_vitrina_v1_wb_publication_jobs p ON p.publication_key=(
                SELECT p2.publication_key FROM sheet_vitrina_v1_wb_publication_jobs p2
                WHERE p2.feedback_id=f.feedback_id
                ORDER BY p2.created_at DESC, p2.publication_key DESC LIMIT 1
            )
        """
        join = job_join + publication_join
        # Both joins are one-to-zero-or-one. A count without a job/publication
        # predicate needs no native job read; fixed internal clauses determine
        # which joins its filters require. The displayed page still reads both.
        count_join = (job_join if any("j." in clause for clause in clauses) else "")
        count_join += publication_join if any("p." in clause for clause in clauses) else ""
        with closing(self._connect()) as conn:
            # Count and page must see the same sync, including during a refresh.
            conn.execute("BEGIN")
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM sheet_vitrina_v1_wb_feedbacks f {count_join} {where}",
                    params,
                ).fetchone()[0]
            )
            rows = conn.execute(
                f"""
                SELECT f.*, j.processing_key, j.state AS processing_state,
                       j.final_route, j.final_reply, j.actual_cost_usd,
                       j.attempts AS processing_attempts, j.last_error_code,
                       p.state AS publication_state, p.attempts AS publication_attempts,
                       j.review_reasons_json,
                       CASE WHEN COALESCE(f.answer_text,'')='' AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
                            AND j.content_version=f.content_version AND j.content_version_hash=f.content_version_hash
                            AND (j.state IN ('needs_review','terminal_error','retryable_error','skipped')
                                 OR (j.state='queued' AND j.attempts>0) OR j.attempts>1
                                 OR (p.content_version=f.content_version AND p.last_error_code IS NOT NULL))
                            AND f.feedback_id IN (
                                SELECT value FROM json_each((SELECT cursor_json FROM sheet_vitrina_v1_wb_sync_state
                                  WHERE stream_key='wb_feedback_full_unanswered_inventory'
                                    AND json_extract(cursor_json,'$.coverage_confirmed')=1
                                    AND julianday(json_extract(cursor_json,'$.completed_at'))>=julianday(?)),'$.feedback_ids'))
                         THEN 1 ELSE 0 END AS priority_unanswered
                FROM sheet_vitrina_v1_wb_feedbacks f
                {join} {where}
                ORDER BY priority_unanswered DESC, COALESCE(f.created_at_wb,f.first_seen_at) DESC, f.feedback_id DESC
                LIMIT ? OFFSET ?
                """,
                [iso_utc(self._now() - timedelta(minutes=15)), *params, size, (page_number - 1) * size],
            ).fetchall()
            items = [self._feedback_list_item({**dict(row), **self._followup_display(conn, row)}) for row in rows]
        return {
            "items": items,
            "page": page_number,
            "page_size": size,
            "total": total,
            "has_more": page_number * size < total,
            "filter_hash": sha256_text(canonical_json(dict(sorted((str(key), str(value)) for key, value in source.items())))),
            "next_cursor": (
                f"{page_number + 1}:{sha256_text(canonical_json(dict(sorted((str(key), str(value)) for key, value in source.items()))))[:16]}"
                if page_number * size < total else None
            ),
        }

    @staticmethod
    def _feedback_list_item(row: Mapping[str, Any]) -> dict[str, Any]:
        content = json.loads(str(row["content_json"]))
        observation = json.loads(str(row["observation_json"]))
        return {
            "id": row["feedback_id"],
            "createdDate": row["created_at_wb"],
            "productValuation": row["rating"],
            "text": content["text"],
            "pros": content["pros"],
            "cons": content["cons"],
            "productDetails": content["product"],
            "tags": content["tags"],
            "answer": observation["answer"],
            "wb_processed_without_answer": (
                observation.get("state") == OFFICIAL_PROCESSED_STATE and not observation["answer"]["text"]
            ),
            "wasViewed": observation["was_viewed"],
            "orderStatus": observation["order_status"],
            "content_version": row["content_version"],
            "content_version_hash": row["content_version_hash"],
            "wb_observation_hash": row["wb_observation_hash"],
            "has_photo": bool(row["has_photo"]),
            "has_video": bool(row["has_video"]),
            "content_classification": row.get("content_classification") or CONTENT_CLASS_INDETERMINATE,
            "processing_status": row.get("processing_state") or row["sync_status"],
            "publication_status": row.get("publication_state") or "not_queued",
            "route": row.get("final_route"),
            "generated_reply": row.get("final_reply"),
            "cost_usd": float(row.get("actual_cost_usd") or 0),
            "attempts": int(row.get("processing_attempts") or 0),
            "publication_attempts": int(row.get("publication_attempts") or 0),
            "priority_unanswered": bool(row.get("priority_unanswered")) and row.get("followup_status") != "answered_via_followup",
            "parent_feedback_id": row.get("parent_feedback_id") or observation.get("parent_feedback_id") or None,
            "child_feedback_id": row.get("child_feedback_id") or observation.get("child_feedback_id") or None,
            "followup_status": row.get("followup_status"),
            "review_reasons": json.loads(row.get("review_reasons_json") or "[]"),
            "error": row.get("last_error_code"),
        }

    def get_feedback(self, feedback_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            feedback = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_feedbacks WHERE feedback_id=?",
                (_clean_text(feedback_id),),
            ).fetchone()
            if feedback is None:
                return None
            jobs = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE feedback_id=? ORDER BY content_version DESC, created_at DESC",
                (feedback_id,),
            ).fetchall()
            media = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_feedback_media WHERE feedback_id=? AND content_version=? ORDER BY kind, ordinal",
                (feedback_id, feedback["content_version"]),
            ).fetchall()
            publications = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_wb_publication_jobs WHERE feedback_id=? ORDER BY created_at DESC",
                (feedback_id,),
            ).fetchall()
            revisions = conn.execute(
                """
                SELECT * FROM sheet_vitrina_v1_wb_autoanswer_job_revisions
                WHERE processing_key IN (
                    SELECT processing_key FROM sheet_vitrina_v1_wb_autoanswer_jobs WHERE feedback_id=?
                ) ORDER BY archived_at, revision_id
                """,
                (feedback_id,),
            ).fetchall()
            aggregate_ids = [str(feedback_id)]
            aggregate_ids.extend(str(row["processing_key"]) for row in jobs)
            aggregate_ids.extend(str(row["publication_key"]) for row in publications)
            placeholders = ",".join("?" for _ in aggregate_ids)
            audit = conn.execute(
                f"SELECT * FROM sheet_vitrina_v1_wb_autoanswers_audit_events WHERE aggregate_id IN ({placeholders}) ORDER BY created_at, event_id",
                aggregate_ids,
            ).fetchall()
            merged = {**dict(feedback), **self._followup_display(conn, feedback)}
            try:
                merged["parent_feedback_id"] = followups.parent_id(conn, feedback)
                merged.setdefault("child_feedback_id", followups.child_id(conn, feedback))
            except followups.FollowupError:
                merged["followup_status"] = followups.INVALID
        if jobs:
            latest_job = dict(jobs[0])
            merged.update(
                {
                    "processing_key": latest_job.get("processing_key"),
                    "processing_state": latest_job.get("state"),
                    "final_route": latest_job.get("final_route"),
                    "final_reply": latest_job.get("final_reply"),
                    "actual_cost_usd": latest_job.get("actual_cost_usd"),
                    "processing_attempts": latest_job.get("attempts"),
                    "review_reasons_json": latest_job.get("review_reasons_json"),
                    "last_error_code": latest_job.get("last_error_code"),
                }
            )
        result = self._feedback_list_item(merged)
        if publications:
            cases = self._unconfirmed_publications(self._now(), feedback_id)
            result["unconfirmed_publication"] = cases[0] if cases else None
        result.update(
            {
                "media": [dict(item) for item in media],
                "ai_jobs": [
                    {**dict(item), "review_reply_sha256": sha256_text(item["final_reply"]) if item["final_reply"] else None}
                    for item in jobs
                ],
                "publications": [dict(item) for item in publications],
                "ai_revisions": [dict(item) for item in revisions],
                "audit": [dict(item) for item in audit],
            }
        )
        return result

    def media_asset(
        self,
        feedback_id: str,
        *,
        content_version: int,
        kind: str,
        ordinal: int,
        asset: str = "primary",
    ) -> tuple[Path, str] | None:
        normalized_kind = _clean_text(kind)
        normalized_asset = _clean_text(asset) or "primary"
        if normalized_kind not in {"photo", "video", "video_frame"} or normalized_asset not in {
            "primary",
            "preview",
        }:
            raise ValueError("unsupported media asset")
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT * FROM sheet_vitrina_v1_wb_feedback_media
                WHERE feedback_id=? AND content_version=? AND kind=? AND ordinal=?
                """,
                (_clean_text(feedback_id), int(content_version), normalized_kind, int(ordinal)),
            ).fetchone()
        if row is None:
            return None
        if normalized_asset == "preview":
            path_value = row["preview_local_path"]
            mime = str(row["preview_mime_type"] or "")
        else:
            path_value = row["local_path"]
            mime = str(row["mime_type"] or "")
        if not path_value:
            return None
        root = (self.runtime_dir / "wb_autoanswers_media").resolve()
        path = Path(str(path_value)).resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise AutoanswersRuntimeError("media path escaped private storage", code="media_path_invalid") from exc
        if not path.is_file() or mime not in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
            return None
        return path, mime

    @staticmethod
    def _public_media_row(row: Mapping[str, Any]) -> dict[str, Any]:
        """Expose media state without private paths or signed WB URLs."""

        return {
            "kind": row.get("kind"),
            "ordinal": int(row.get("ordinal") or 0),
            "fetch_status": row.get("fetch_status"),
            "mime_type": row.get("mime_type"),
            "byte_size": row.get("byte_size"),
            "uncertainty_code": row.get("uncertainty_code"),
            "primary_available": bool(row.get("local_path")) and str(row.get("kind")) != "video",
            "preview_available": bool(row.get("preview_local_path")),
            "duration_seconds": row.get("duration_seconds"),
        }

    @staticmethod
    def _redact_public_value(value: Any, *, key: str = "") -> Any:
        """Remove private paths and signed URL queries from technical evidence."""

        normalized_key = key.casefold()
        if "local_path" in normalized_key or normalized_key in {"source_full_url", "source_url"}:
            return "[private]"
        if isinstance(value, Mapping):
            return {
                str(child_key): AutoanswersRepository._redact_public_value(child, key=str(child_key))
                for child_key, child in value.items()
            }
        if isinstance(value, list):
            return [AutoanswersRepository._redact_public_value(child, key=key) for child in value]
        if isinstance(value, str):
            return re.sub(
                r"https://[^\s\"'<>\]\)},]+",
                lambda match: stable_media_url(match.group(0)),
                value,
            )
        return value

    def public_feedback(self, feedback_id: str) -> dict[str, Any] | None:
        result = self.get_feedback(feedback_id)
        if result is None:
            return None
        result["media"] = [self._public_media_row(item) for item in result.get("media") or []]
        for job in result.get("ai_jobs") or []:
            if job.get("result_json"):
                try:
                    job["result_json"] = canonical_json(
                        self._redact_public_value(json.loads(str(job["result_json"])))
                    )
                except json.JSONDecodeError:
                    job["result_json"] = "[invalid technical payload]"
        for event in result.get("audit") or []:
            if event.get("details_json"):
                try:
                    event["details_json"] = canonical_json(
                        self._redact_public_value(json.loads(str(event["details_json"])))
                    )
                except json.JSONDecodeError:
                    event["details_json"] = "[invalid technical payload]"
        return result

    def media_rows(self, feedback_id: str, content_version: int) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM sheet_vitrina_v1_wb_feedback_media
                WHERE feedback_id=? AND content_version=?
                ORDER BY kind, ordinal
                """,
                (_clean_text(feedback_id), int(content_version)),
            ).fetchall()
        return [dict(row) for row in rows]

    def media_canary_candidate(self, kind: str) -> dict[str, Any] | None:
        normalized = _clean_text(kind)
        if normalized not in {"photo", "video"}:
            raise ValueError("media canary kind must be photo or video")
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT f.feedback_id, f.content_version, m.fetch_status
                FROM sheet_vitrina_v1_wb_feedbacks f
                JOIN sheet_vitrina_v1_wb_feedback_media m
                  ON m.feedback_id=f.feedback_id
                 AND m.content_version=f.content_version
                 AND m.kind=?
                WHERE COALESCE(m.source_full_url,'')<>''
                  AND NOT EXISTS(
                    SELECT 1 FROM sheet_vitrina_v1_wb_publication_attempts a
                    JOIN sheet_vitrina_v1_wb_publication_jobs p
                      ON p.publication_key=a.publication_key
                    WHERE p.feedback_id=f.feedback_id
                  )
                ORDER BY CASE m.fetch_status WHEN 'fetch_failed' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END,
                         COALESCE(f.created_at_wb,f.first_seen_at) DESC,
                         f.feedback_id DESC, m.ordinal
                LIMIT 1
                """,
                (normalized,),
            ).fetchone()
        return dict(row) if row is not None else None

    def expire_media_directory(self, directory: Path) -> None:
        """Make TTL cleanup observable so deleted bytes are never treated as downloaded."""

        prefix = str(Path(directory).absolute()) + os.sep
        now = self._now()
        with self.transaction() as conn:
            conn.execute(
                """
                DELETE FROM sheet_vitrina_v1_wb_feedback_media
                WHERE kind='video_frame' AND substr(local_path,1,?)=?
                """,
                (len(prefix), prefix),
            )
            conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_feedback_media
                SET fetch_status='pending', local_path=NULL, sha256=NULL,
                    mime_type=NULL, byte_size=NULL, preview_local_path=NULL,
                    preview_sha256=NULL, preview_mime_type=NULL,
                    preview_byte_size=NULL, uncertainty_code=NULL, updated_at=?
                WHERE kind IN ('photo','video')
                  AND (substr(local_path,1,?)=? OR substr(preview_local_path,1,?)=?)
                """,
                (iso_utc(now), len(prefix), prefix, len(prefix), prefix),
            )

    def update_media_result(
        self,
        *,
        feedback_id: str,
        content_version: int,
        kind: str,
        ordinal: int,
        fetch_status: str,
        local_path: str | None = None,
        sha256: str | None = None,
        mime_type: str | None = None,
        byte_size: int | None = None,
        uncertainty_code: str | None = None,
        preview: Mapping[str, Any] | None = None,
    ) -> None:
        now = self._now()
        with self.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE sheet_vitrina_v1_wb_feedback_media
                SET fetch_status=?, local_path=?, sha256=?, mime_type=?, byte_size=?,
                    preview_local_path=?, preview_sha256=?, preview_mime_type=?,
                    preview_byte_size=?, uncertainty_code=?, updated_at=?
                WHERE feedback_id=? AND content_version=? AND kind=? AND ordinal=?
                """,
                (
                    _clean_text(fetch_status),
                    local_path,
                    sha256,
                    mime_type,
                    byte_size,
                    (preview or {}).get("local_path"),
                    (preview or {}).get("sha256"),
                    (preview or {}).get("mime_type"),
                    (preview or {}).get("byte_size"),
                    _clean_text(uncertainty_code) or None,
                    iso_utc(now),
                    _clean_text(feedback_id),
                    int(content_version),
                    _clean_text(kind),
                    int(ordinal),
                ),
            )
            if cursor.rowcount != 1:
                raise AutoanswersRuntimeError("media row not found", code="media_not_found")

    def replace_video_frames(
        self,
        *,
        feedback_id: str,
        content_version: int,
        frames: Sequence[Mapping[str, Any]],
    ) -> None:
        now = self._now()
        with self.transaction() as conn:
            conn.execute(
                "DELETE FROM sheet_vitrina_v1_wb_feedback_media WHERE feedback_id=? AND content_version=? AND kind='video_frame'",
                (_clean_text(feedback_id), int(content_version)),
            )
            for ordinal, frame in enumerate(frames[:4]):
                conn.execute(
                    """
                    INSERT INTO sheet_vitrina_v1_wb_feedback_media(
                        feedback_id, content_version, kind, ordinal,
                        stable_full_url, stable_preview_url, source_full_url,
                        source_preview_url, local_path, sha256, mime_type,
                        byte_size, fetch_status, updated_at
                    ) VALUES(?,?,'video_frame',?,'','','','',?,?,?,?, 'downloaded',?)
                    """,
                    (
                        _clean_text(feedback_id),
                        int(content_version),
                        ordinal,
                        str(frame["local_path"]),
                        str(frame["sha256"]),
                        str(frame.get("mime_type") or "image/jpeg"),
                        int(frame["byte_size"]),
                        iso_utc(now),
                    ),
                )


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_schema_migrations(
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_settings(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    master_enabled INTEGER NOT NULL DEFAULT 0 CHECK(master_enabled IN (0,1)),
    mode TEXT NOT NULL DEFAULT 'draft_only' CHECK(mode IN ('manual','draft_only','auto_safe','auto_all')),
    enable_epoch INTEGER NOT NULL DEFAULT 0,
    policy_epoch INTEGER NOT NULL DEFAULT 0,
    enabled_at TEXT,
    daily_cap_usd TEXT NOT NULL,
    monthly_cap_usd TEXT NOT NULL,
    hourly_cap_usd TEXT NOT NULL DEFAULT '0.50',
    max_paid_reviews_per_hour INTEGER NOT NULL DEFAULT 20,
    global_paid_review_concurrency INTEGER NOT NULL DEFAULT 1,
    max_inflight_role_calls INTEGER NOT NULL DEFAULT 1,
    max_materialized_processing_jobs INTEGER NOT NULL DEFAULT 5,
    warning_ratio TEXT NOT NULL,
    max_reservation_per_review_usd TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_feedbacks(
    feedback_id TEXT PRIMARY KEY,
    created_at_wb TEXT,
    updated_at_wb TEXT,
    content_version INTEGER NOT NULL,
    content_version_hash TEXT NOT NULL,
    wb_observation_hash TEXT NOT NULL,
    content_json TEXT NOT NULL,
    observation_json TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    answer_text TEXT NOT NULL DEFAULT '',
    rating INTEGER,
    nm_id INTEGER,
    supplier_article TEXT,
    product_name TEXT,
    brand_name TEXT,
    has_photo INTEGER NOT NULL DEFAULT 0,
    has_video INTEGER NOT NULL DEFAULT 0,
    source_stream TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    sync_status TEXT NOT NULL,
    auto_eligible_epoch INTEGER,
    last_sync_run_id TEXT,
    content_classification TEXT NOT NULL DEFAULT 'indeterminate'
);
CREATE INDEX IF NOT EXISTS idx_sv1_feedbacks_parent
    ON sheet_vitrina_v1_wb_feedbacks(json_extract(observation_json,'$.parent_feedback_id'))
    WHERE json_extract(observation_json,'$.parent_feedback_id')<>'';
CREATE INDEX IF NOT EXISTS idx_sv1_feedbacks_child
    ON sheet_vitrina_v1_wb_feedbacks(json_extract(observation_json,'$.child_feedback_id'))
    WHERE json_extract(observation_json,'$.child_feedback_id')<>'';
CREATE INDEX IF NOT EXISTS idx_sv1_feedbacks_created ON sheet_vitrina_v1_wb_feedbacks(created_at_wb DESC, feedback_id DESC);
CREATE INDEX IF NOT EXISTS idx_sv1_feedbacks_unanswered ON sheet_vitrina_v1_wb_feedbacks(answer_text, created_at_wb DESC);
CREATE INDEX IF NOT EXISTS idx_sv1_feedbacks_sku ON sheet_vitrina_v1_wb_feedbacks(nm_id, supplier_article);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_feedback_versions(
    feedback_id TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_feedbacks(feedback_id),
    content_version INTEGER NOT NULL,
    content_version_hash TEXT NOT NULL,
    content_json TEXT NOT NULL,
    source_raw_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(feedback_id, content_version),
    UNIQUE(feedback_id, content_version_hash)
);
CREATE INDEX IF NOT EXISTS idx_sv1_feedback_versions_admission_cursor
ON sheet_vitrina_v1_wb_feedback_versions(created_at,feedback_id,content_version);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_feedback_media(
    feedback_id TEXT NOT NULL,
    content_version INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('photo','video','video_frame')),
    ordinal INTEGER NOT NULL,
    stable_full_url TEXT NOT NULL DEFAULT '',
    stable_preview_url TEXT NOT NULL DEFAULT '',
    source_full_url TEXT NOT NULL DEFAULT '',
    source_preview_url TEXT NOT NULL DEFAULT '',
    duration_seconds INTEGER,
    local_path TEXT,
    sha256 TEXT,
    mime_type TEXT,
    byte_size INTEGER,
    preview_local_path TEXT,
    preview_sha256 TEXT,
    preview_mime_type TEXT,
    preview_byte_size INTEGER,
    expires_at TEXT,
    fetch_status TEXT NOT NULL DEFAULT 'pending',
    uncertainty_code TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(feedback_id, content_version, kind, ordinal),
    FOREIGN KEY(feedback_id, content_version)
      REFERENCES sheet_vitrina_v1_wb_feedback_versions(feedback_id, content_version)
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_sync_runs(
    sync_run_id TEXT PRIMARY KEY,
    run_kind TEXT NOT NULL,
    source_stream TEXT NOT NULL,
    state TEXT NOT NULL,
    cursor_json TEXT,
    discovered_count INTEGER NOT NULL DEFAULT 0,
    upserted_count INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_sync_state(
    stream_key TEXT PRIMARY KEY,
    cursor_json TEXT NOT NULL,
    watermark_at TEXT,
    last_success_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_commands(
    command_id TEXT PRIMARY KEY,
    command_type TEXT NOT NULL CHECK(command_type IN ('sync_now')),
    request_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','processing','succeeded','retryable_error','terminal_error')),
    actor_id TEXT NOT NULL,
    available_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_until TEXT,
    result_json TEXT,
    error_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(command_type, request_key)
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswer_jobs(
    processing_key TEXT PRIMARY KEY,
    feedback_id TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_feedbacks(feedback_id),
    content_version INTEGER NOT NULL,
    content_version_hash TEXT NOT NULL,
    state TEXT NOT NULL,
    trigger_source TEXT NOT NULL,
    bundle_version TEXT NOT NULL,
    evaluation_signature TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    enable_epoch INTEGER NOT NULL,
    policy_epoch INTEGER NOT NULL DEFAULT 0,
    media_processing_version INTEGER NOT NULL DEFAULT 1,
    regeneration_required INTEGER NOT NULL DEFAULT 0,
    regeneration_reason TEXT,
    processing_kind TEXT NOT NULL DEFAULT 'frozen_ai',
    transition_run_id TEXT,
    manual_started INTEGER NOT NULL DEFAULT 0,
    final_route TEXT,
    case_code TEXT,
    final_reply TEXT,
    final_reply_sha256 TEXT,
    result_json TEXT,
    review_reasons_json TEXT,
    hard_gates_passed INTEGER,
    fallback_used INTEGER,
    media_uncertain INTEGER,
    node_contract_valid INTEGER,
    actual_cost_usd TEXT NOT NULL DEFAULT '0',
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_until TEXT,
    retry_stage TEXT,
    last_error_code TEXT,
    approved_by TEXT,
    approved_at TEXT,
    manual_reply TEXT,
    manual_reply_sha256 TEXT,
    manual_guard_passed INTEGER,
    manual_guard_errors_json TEXT,
    manual_reviewed_by TEXT,
    manual_reviewed_at TEXT,
    manual_edit_revision INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    completed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(feedback_id, content_version, bundle_version),
    FOREIGN KEY(feedback_id, content_version)
      REFERENCES sheet_vitrina_v1_wb_feedback_versions(feedback_id, content_version)
);
CREATE INDEX IF NOT EXISTS idx_sv1_ai_jobs_claim ON sheet_vitrina_v1_wb_autoanswer_jobs(state, available_at, lease_until);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_publication_jobs(
    publication_key TEXT PRIMARY KEY,
    processing_key TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_autoanswer_jobs(processing_key),
    feedback_id TEXT NOT NULL,
    content_version INTEGER NOT NULL,
    content_version_hash TEXT NOT NULL,
    exact_reply TEXT NOT NULL,
    normalized_reply_sha256 TEXT NOT NULL,
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_until TEXT,
    write_started_at TEXT,
    wb_transport_status INTEGER,
    readback_answer TEXT,
    readback_hash TEXT,
    last_error_code TEXT,
    retry_stage TEXT,
    request_source TEXT NOT NULL DEFAULT 'automatic',
    requested_by TEXT,
    mode_at_enqueue TEXT,
    manual_edit_revision INTEGER,
    policy_epoch INTEGER NOT NULL DEFAULT 0,
    transition_run_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sv1_pub_jobs_claim ON sheet_vitrina_v1_wb_publication_jobs(state, available_at, lease_until);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sv1_pub_jobs_one_create_per_version ON sheet_vitrina_v1_wb_publication_jobs(feedback_id, content_version);
CREATE INDEX IF NOT EXISTS idx_sv1_pub_jobs_processing_key ON sheet_vitrina_v1_wb_publication_jobs(processing_key);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_publication_attempts(
    attempt_id TEXT PRIMARY KEY,
    publication_key TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_publication_jobs(publication_key),
    attempt_number INTEGER NOT NULL,
    request_reply_sha256 TEXT NOT NULL,
    transport_outcome TEXT NOT NULL,
    http_status INTEGER,
    write_started_at TEXT NOT NULL,
    write_finished_at TEXT,
    readback_outcome TEXT,
    readback_answer_sha256 TEXT,
    details_json TEXT NOT NULL,
    UNIQUE(publication_key, attempt_number)
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_budget_reservations(
    processing_key TEXT PRIMARY KEY REFERENCES sheet_vitrina_v1_wb_autoanswer_jobs(processing_key),
    reserved_usd TEXT NOT NULL,
    actual_cost_usd TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('reserved','settled','released')),
    transition_run_id TEXT,
    expires_at TEXT,
    provider_call_started_at TEXT,
    released_reason TEXT,
    settled_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_backlog_previews(
    preview_id TEXT PRIMARY KEY,
    snapshot_sha256 TEXT NOT NULL,
    candidates_json TEXT NOT NULL,
    candidate_count INTEGER NOT NULL,
    max_estimated_cost_usd TEXT NOT NULL,
    enable_epoch INTEGER NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT,
    run_max_usd TEXT,
    run_max_paid_reviews INTEGER,
    estimated_unit_cost_usd TEXT
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswer_job_revisions(
    revision_id TEXT PRIMARY KEY,
    processing_key TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_autoanswer_jobs(processing_key),
    media_processing_version INTEGER NOT NULL,
    previous_state TEXT NOT NULL,
    result_json TEXT,
    final_route TEXT,
    final_reply TEXT,
    final_reply_sha256 TEXT,
    media_uncertain INTEGER,
    actual_cost_usd TEXT NOT NULL DEFAULT '0',
    reason TEXT NOT NULL,
    archived_at TEXT NOT NULL,
    UNIQUE(processing_key, media_processing_version)
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_cost_events(
    event_id TEXT PRIMARY KEY,
    processing_key TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_autoanswer_jobs(processing_key),
    media_processing_version INTEGER NOT NULL,
    actual_cost_usd TEXT NOT NULL,
    incurred_at TEXT NOT NULL,
    UNIQUE(processing_key, media_processing_version)
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_transition_previews(
    preview_id TEXT PRIMARY KEY,
    target_selector_state TEXT NOT NULL,
    scope_from TEXT NOT NULL,
    scope_to TEXT,
    snapshot_sha256 TEXT NOT NULL,
    counts_json TEXT NOT NULL,
    estimated_cost_usd TEXT NOT NULL,
    budget_json TEXT NOT NULL,
    enable_epoch INTEGER NOT NULL,
    policy_epoch INTEGER NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(
    sweep_id TEXT PRIMARY KEY,
    preview_id TEXT,
    policy_epoch INTEGER NOT NULL UNIQUE,
    target_mode TEXT NOT NULL,
    scope_from TEXT NOT NULL,
    scope_to TEXT,
    state TEXT NOT NULL CHECK(state IN ('queued','processing','succeeded','retryable_error','terminal_error')),
    cursor_json TEXT NOT NULL,
    totals_json TEXT NOT NULL,
    progress_json TEXT NOT NULL,
    lease_owner TEXT,
    lease_until TEXT,
    last_error_code TEXT,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    transition_run_id TEXT,
    run_max_usd TEXT,
    run_max_paid_reviews INTEGER,
    pause_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_sv1_policy_sweeps_claim
ON sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(state, lease_until, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sv1_policy_sweeps_preview
ON sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(preview_id)
WHERE preview_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_budget_adjustments(
    adjustment_id TEXT PRIMARY KEY,
    processing_key TEXT,
    amount_usd TEXT NOT NULL,
    reason TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_failed_cost_events(
    event_id TEXT PRIMARY KEY,
    processing_key TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_autoanswer_jobs(processing_key),
    attempt_number INTEGER NOT NULL,
    transition_run_id TEXT,
    actual_cost_usd TEXT NOT NULL,
    usage_json TEXT NOT NULL,
    role_calls INTEGER NOT NULL,
    error_code TEXT NOT NULL,
    incurred_at TEXT NOT NULL,
    UNIQUE(processing_key, attempt_number)
);
CREATE INDEX IF NOT EXISTS idx_sv1_failed_cost_incurred
ON sheet_vitrina_v1_wb_autoanswers_failed_cost_events(incurred_at, transition_run_id);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds(
    hold_id TEXT PRIMARY KEY,
    processing_key TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_autoanswer_jobs(processing_key),
    transition_run_id TEXT,
    upper_bound_usd TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    reason TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(processing_key)
);
CREATE INDEX IF NOT EXISTS idx_sv1_budget_uncertainty_effective
ON sheet_vitrina_v1_wb_autoanswers_budget_uncertainty_holds(effective_at, transition_run_id);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts(
    uncertainty_id TEXT PRIMARY KEY,
    processing_key TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_autoanswer_jobs(processing_key),
    attempt_number INTEGER NOT NULL,
    transition_run_id TEXT,
    upper_bound_usd TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    error_code TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(processing_key, attempt_number)
);
CREATE INDEX IF NOT EXISTS idx_sv1_provider_uncertainty_effective
ON sheet_vitrina_v1_wb_autoanswers_provider_uncertainty_attempts(effective_at, transition_run_id);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_reconciliation_scope(
    sweep_id TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(sweep_id),
    feedback_id TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_feedbacks(feedback_id),
    content_version_at_preview INTEGER NOT NULL,
    content_version_hash_at_preview TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    content_classification_at_preview TEXT NOT NULL DEFAULT 'indeterminate',
    PRIMARY KEY(sweep_id,feedback_id)
);
CREATE INDEX IF NOT EXISTS idx_sv1_reconciliation_scope_feedback
ON sheet_vitrina_v1_wb_autoanswers_reconciliation_scope(feedback_id,sweep_id);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_rolling_admissions(
    admission_id TEXT PRIMARY KEY,
    sweep_id TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(sweep_id),
    transition_run_id TEXT NOT NULL,
    feedback_id TEXT NOT NULL,
    content_version INTEGER NOT NULL,
    content_version_hash TEXT NOT NULL,
    content_classification TEXT NOT NULL,
    rating INTEGER,
    source_stream TEXT NOT NULL,
    source_sync_run_id TEXT,
    admission_source TEXT NOT NULL,
    version_created_at TEXT NOT NULL,
    admitted_at TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    UNIQUE(sweep_id,feedback_id,content_version),
    FOREIGN KEY(feedback_id,content_version)
      REFERENCES sheet_vitrina_v1_wb_feedback_versions(feedback_id,content_version)
);
CREATE INDEX IF NOT EXISTS idx_sv1_rolling_admissions_run_priority
ON sheet_vitrina_v1_wb_autoanswers_rolling_admissions(
    transition_run_id,content_classification,rating,admitted_at,feedback_id
);
CREATE INDEX IF NOT EXISTS idx_sv1_rolling_admissions_feedback
ON sheet_vitrina_v1_wb_autoanswers_rolling_admissions(feedback_id,content_version,sweep_id);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_rolling_state(
    sweep_id TEXT PRIMARY KEY REFERENCES sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(sweep_id),
    cursor_created_at TEXT NOT NULL,
    cursor_feedback_id TEXT NOT NULL,
    cursor_content_version INTEGER NOT NULL,
    last_refresh_at TEXT,
    last_batch_count INTEGER NOT NULL DEFAULT 0,
    refresh_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_reconciliation_acknowledgements(
    sweep_id TEXT NOT NULL REFERENCES sheet_vitrina_v1_wb_autoanswers_reconciliation_sweeps(sweep_id),
    feedback_id TEXT NOT NULL,
    content_version INTEGER NOT NULL,
    content_version_hash TEXT NOT NULL,
    policy_epoch INTEGER NOT NULL,
    transition_run_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    outcome_class TEXT NOT NULL CHECK(outcome_class IN ('action','preserved','unchanged')),
    candidate_fingerprint TEXT NOT NULL,
    acknowledged_at TEXT NOT NULL,
    PRIMARY KEY(sweep_id,feedback_id,content_version)
);
CREATE INDEX IF NOT EXISTS idx_sv1_reconciliation_ack_sweep_outcome
ON sheet_vitrina_v1_wb_autoanswers_reconciliation_acknowledgements(
    sweep_id,outcome_class,outcome,acknowledged_at
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_runtime_state(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    stop_reason TEXT,
    stop_details_json TEXT NOT NULL DEFAULT '{}',
    last_scheduler_tick_at TEXT,
    last_successful_ai_call_at TEXT,
    last_confirmed_publication_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_wb_autoanswers_audit_events(
    event_id TEXT PRIMARY KEY,
    aggregate_type TEXT NOT NULL,
    aggregate_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    previous_state TEXT,
    next_state TEXT,
    actor_type TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    bundle_version TEXT NOT NULL,
    evaluation_signature TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sv1_autoanswers_audit ON sheet_vitrina_v1_wb_autoanswers_audit_events(aggregate_id, created_at);
CREATE TRIGGER IF NOT EXISTS operator_ai_settings_no_update
BEFORE UPDATE ON sheet_vitrina_v1_wb_autoanswers_audit_events
WHEN OLD.aggregate_type IN ('operator_settings','operator_settings_execution') OR NEW.aggregate_type IN ('operator_settings','operator_settings_execution')
BEGIN SELECT RAISE(ABORT,'immutable_operator_ai_settings'); END;
CREATE TRIGGER IF NOT EXISTS operator_ai_settings_no_delete
BEFORE DELETE ON sheet_vitrina_v1_wb_autoanswers_audit_events
WHEN OLD.aggregate_type IN ('operator_settings','operator_settings_execution')
BEGIN SELECT RAISE(ABORT,'immutable_operator_ai_settings'); END;
"""
