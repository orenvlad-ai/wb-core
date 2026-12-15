"""Archive-first promo campaign storage and interval-based replay."""

from __future__ import annotations

from dataclasses import asdict
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
from dataclasses import dataclass
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import re
import shutil
import time
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from openpyxl import load_workbook

from packages.application.promo_metric_truth import (
    HEADER_NM_ID,
    HEADER_PLAN_PRICE,
    PromoCandidateRow,
    PromoEligibilityEvaluation,
    evaluate_candidate_rows, checked_plan_price, InvalidOfferPrice,
    find_workbook_data_sheet,
    header_index_from_row,
    iter_workbook_plan_rows,
    parse_float,
    parse_int,
)
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.contracts.promo_live_source import (
    PromoLiveSourceIncomplete,
    PromoLiveSourceItem,
    PromoLiveSourceSuccess,
)
from packages.contracts.promo_xlsx_collector_block import PromoMetadata


PROMO_CAMPAIGN_ARCHIVE_DIRNAME = "promo_campaign_archive"
ARCHIVE_RECORD_FILENAME = "archive_record.json"
ARCHIVE_METADATA_FILENAME = "metadata.json"
ARCHIVE_WORKBOOK_FILENAME = "workbook.xlsx"
ARCHIVE_WORKBOOK_INSPECTION_FILENAME = "workbook_inspection.json"
ARCHIVE_NORMALIZED_ROWS_FILENAME = "campaign_rows.jsonl"
ARCHIVE_NORMALIZED_ROWS_MANIFEST_FILENAME = "campaign_rows_manifest.json"
NORMALIZED_CAMPAIGN_ROWS_SCHEMA_VERSION = "promo_campaign_rows_v1"
BUSINESS_TIMEZONE = ZoneInfo("Asia/Yekaterinburg")
PRICES_SOURCE_KEY = "prices_snapshot"
PRICES_ACCEPTED_CURRENT_ROLE = "accepted_current_snapshot"
ARTIFACT_VALIDATION_SCHEMA_VERSION = "promo_artifact_validation_v1"
ARTIFACT_STATE_COMPLETE = "complete"
ARTIFACT_STATE_INCOMPLETE = "incomplete"
ARTIFACT_STATE_STALE = "stale"
ARTIFACT_STATE_CORRUPTED = "corrupted"
ARTIFACT_STATE_MISSING_WORKBOOK = "missing_workbook"
ARTIFACT_STATE_METADATA_ONLY = "metadata_only"
ARTIFACT_STATE_WORKBOOK_WITHOUT_METADATA = "workbook_without_metadata"
ARTIFACT_STATE_AMBIGUOUS_DATE = "ambiguous_date"
ARTIFACT_STATE_UNUSABLE = "unusable"
ARTIFACT_STATE_ENDED_WITHOUT_DOWNLOAD = "ended_without_download"
ARTIFACT_STATE_ANNOUNCED_WITHOUT_LIST = "announced_without_list"
ARTIFACT_REASON_METADATA_ONLY_ENDED_WITHOUT_DOWNLOAD = "metadata_only_ended_without_download"
ARTIFACT_REASON_ANNOUNCED_WITHOUT_LIST = "same_day_announcement_without_product_list"
ARTIFACT_REASON_METADATA_ONLY_TRUE_ARTIFACT_LOSS = "metadata_only_true_artifact_loss"
ARTIFACT_STATES = (
    ARTIFACT_STATE_COMPLETE,
    ARTIFACT_STATE_INCOMPLETE,
    ARTIFACT_STATE_STALE,
    ARTIFACT_STATE_CORRUPTED,
    ARTIFACT_STATE_MISSING_WORKBOOK,
    ARTIFACT_STATE_METADATA_ONLY,
    ARTIFACT_STATE_WORKBOOK_WITHOUT_METADATA,
    ARTIFACT_STATE_AMBIGUOUS_DATE,
    ARTIFACT_STATE_UNUSABLE,
    ARTIFACT_STATE_ENDED_WITHOUT_DOWNLOAD,
    ARTIFACT_STATE_ANNOUNCED_WITHOUT_LIST,
)


@dataclass(frozen=True)
class PromoCampaignArchiveRecord:
    archive_key: str
    archive_dir: str
    metadata_fingerprint: str
    workbook_fingerprint: str | None
    workbook_present: bool
    workbook_path: str | None
    workbook_inspection_path: str | None
    collected_at: str
    downloaded_at: str | None
    metadata: PromoMetadata


@dataclass(frozen=True)
class PromoCampaignArchiveSyncSummary:
    scanned_promo_dirs: int = 0
    created_records: int = 0
    updated_records: int = 0
    unchanged_records: int = 0

    def to_note(self) -> str:
        return (
            f"archive_scanned={self.scanned_promo_dirs}; "
            f"archive_created={self.created_records}; "
            f"archive_updated={self.updated_records}; "
            f"archive_unchanged={self.unchanged_records}"
        )


@dataclass(frozen=True)
class DailyPriceTruthResolution:
    price_by_nm_id: dict[int, float]
    source_note: str
    captured_at: str | None = None
    fingerprint: str | None = None


@dataclass(frozen=True)
class PromoCampaignArtifactValidation:
    archive_key: str
    campaign_id: str | None
    promo_id: int | None
    period_id: int | None
    normalized_artifact_key: str | None
    artifact_state: str
    validation_failure_reason: str | None
    expected_workbook_path: str | None
    actual_candidate_paths: list[str]
    metadata_exists: bool
    workbook_exists: bool
    coverage_dates: dict[str, str | None]
    date_confidence: str | None
    temporal_classification: str | None
    export_kind: str | None
    file_size: int | None
    file_mtime: int | None
    checksum_or_fingerprint: str | None
    workbook_required: bool
    non_materializable_reason: str | None
    ui_status: str | None
    ui_status_confidence: str | None
    ui_status_raw_labels: list[str]
    download_action_state: str | None
    download_action_evidence: str | None
    status_evidence_sources: list[str]
    ui_loaded_success: bool
    campaign_identity_match: bool
    manifest_status: str | None
    manifest_status_confidence: str | None
    manifest_downloadability: str | None
    manifest_match_confidence: str | None
    manifest_decision: str | None
    manifest_evidence_sources: list[str]
    manifest_participation_status: str | None

    @property
    def is_complete(self) -> bool:
        return self.artifact_state == ARTIFACT_STATE_COMPLETE

    @property
    def is_expected_non_materializable(self) -> bool:
        return self.artifact_state in {
            ARTIFACT_STATE_ENDED_WITHOUT_DOWNLOAD,
            ARTIFACT_STATE_ANNOUNCED_WITHOUT_LIST,
        }

    def to_diagnostic(self) -> dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "promo_id": self.promo_id,
            "period_id": self.period_id,
            "normalized_artifact_key": self.normalized_artifact_key,
            "artifact_state": self.artifact_state,
            "validation_failure_reason": self.validation_failure_reason,
            "expected_workbook_path": self.expected_workbook_path,
            "actual_candidate_paths": list(self.actual_candidate_paths),
            "metadata_exists": self.metadata_exists,
            "workbook_exists": self.workbook_exists,
            "coverage_dates": dict(self.coverage_dates),
            "date_confidence": self.date_confidence,
            "temporal_classification": self.temporal_classification,
            "export_kind": self.export_kind,
            "file_size": self.file_size,
            "file_mtime": self.file_mtime,
            "checksum_or_fingerprint": self.checksum_or_fingerprint,
            "workbook_required": self.workbook_required,
            "non_materializable_reason": self.non_materializable_reason,
            "ui_status": self.ui_status,
            "ui_status_confidence": self.ui_status_confidence,
            "ui_status_raw_labels": list(self.ui_status_raw_labels),
            "download_action_state": self.download_action_state,
            "download_action_evidence": self.download_action_evidence,
            "status_evidence_sources": list(self.status_evidence_sources),
            "ui_loaded_success": self.ui_loaded_success,
            "campaign_identity_match": self.campaign_identity_match,
            "manifest_status": self.manifest_status,
            "manifest_status_confidence": self.manifest_status_confidence,
            "manifest_downloadability": self.manifest_downloadability,
            "manifest_match_confidence": self.manifest_match_confidence,
            "manifest_decision": self.manifest_decision,
            "manifest_evidence_sources": list(self.manifest_evidence_sources),
            "manifest_participation_status": self.manifest_participation_status,
        }


def promo_campaign_archive_root(runtime_dir: Path) -> Path:
    return runtime_dir / PROMO_CAMPAIGN_ARCHIVE_DIRNAME


def promo_campaign_rows_archive_path(archive_dir: Path) -> Path:
    return archive_dir / ARCHIVE_NORMALIZED_ROWS_FILENAME


def promo_campaign_rows_manifest_path(archive_dir: Path) -> Path:
    return archive_dir / ARCHIVE_NORMALIZED_ROWS_MANIFEST_FILENAME


def promo_campaign_has_normalized_rows(record: PromoCampaignArchiveRecord) -> bool:
    return _normalized_row_archive_failure_reason(record) is None


def load_promo_campaign_archive(runtime_dir: Path) -> list[PromoCampaignArchiveRecord]:
    archive_root = promo_campaign_archive_root(runtime_dir)
    if not archive_root.exists():
        return []
    records: list[PromoCampaignArchiveRecord] = []
    for record_path in sorted(archive_root.glob(f"*/{ARCHIVE_RECORD_FILENAME}")):
        payload = json.loads(record_path.read_text(encoding="utf-8"))
        metadata_payload = payload.get("metadata", {})
        records.append(
            PromoCampaignArchiveRecord(
                archive_key=str(payload.get("archive_key", "") or ""),
                archive_dir=str(payload.get("archive_dir", "") or record_path.parent),
                metadata_fingerprint=str(payload.get("metadata_fingerprint", "") or ""),
                workbook_fingerprint=_normalize_optional_text(payload.get("workbook_fingerprint")),
                workbook_present=bool(payload.get("workbook_present", False)),
                workbook_path=_normalize_optional_text(payload.get("workbook_path")),
                workbook_inspection_path=_normalize_optional_text(payload.get("workbook_inspection_path")),
                collected_at=str(payload.get("collected_at", "") or ""),
                downloaded_at=_normalize_optional_text(payload.get("downloaded_at")),
                metadata=PromoMetadata(**metadata_payload),
            )
        )
    return records


def resolve_reusable_campaign(
    *,
    archive_root: Path,
    metadata: PromoMetadata,
) -> PromoCampaignArchiveRecord | None:
    matches: list[PromoCampaignArchiveRecord] = []
    for record in load_promo_campaign_archive(archive_root.parent):
        workbook_path = Path(record.workbook_path) if record.workbook_path else None
        if not record.workbook_present or workbook_path is None or not workbook_path.exists():
            continue
        if _record_matches_live_metadata(record=record, metadata=metadata):
            matches.append(record)
    if not matches:
        return None
    matches.sort(
        key=lambda record: (
            record.downloaded_at or "",
            record.collected_at,
            record.archive_key,
        ),
        reverse=True,
    )
    return matches[0]


def validate_promo_campaign_artifact(
    record: PromoCampaignArchiveRecord,
    *,
    requested_slot_date: date | None = None,
    deep_workbook_check: bool = False,
) -> PromoCampaignArtifactValidation:
    archive_dir = Path(record.archive_dir)
    archive_key = record.archive_key or archive_dir.name
    metadata_path = archive_dir / ARCHIVE_METADATA_FILENAME
    record_workbook_path = Path(record.workbook_path) if record.workbook_path else None
    expected_workbook_path = archive_dir / ARCHIVE_WORKBOOK_FILENAME
    actual_candidate_paths = _candidate_workbook_paths(
        archive_dir=archive_dir,
        record_workbook_path=record_workbook_path,
        expected_workbook_path=expected_workbook_path,
    )
    workbook_path = _resolve_record_workbook_path(
        record_workbook_path=record_workbook_path,
        expected_workbook_path=expected_workbook_path,
    )
    workbook_exists = bool(workbook_path and workbook_path.exists())
    file_size = _file_size(workbook_path) if workbook_exists else None
    file_mtime = _file_mtime(workbook_path) if workbook_exists else None
    checksum_or_fingerprint = record.workbook_fingerprint
    if workbook_exists and not checksum_or_fingerprint and workbook_path is not None:
        checksum_or_fingerprint = _sha256_path(workbook_path)
    normalized_rows_reason = _normalized_row_archive_failure_reason(record)
    normalized_rows_available = normalized_rows_reason is None

    state = ARTIFACT_STATE_COMPLETE
    reason: str | None = None
    workbook_required = not normalized_rows_available
    non_materializable_reason: str | None = None
    metadata_exists = metadata_path.exists()
    ended_without_download = _metadata_indicates_ended_without_download(record.metadata)
    announced_without_list = (
        requested_slot_date is not None
        and _metadata_indicates_announced_without_list(record.metadata)
        and _observation_date(record.metadata.collected_at) == requested_slot_date
    )
    coverage_dates = {
        "promo_start_at": record.metadata.promo_start_at,
        "promo_end_at": record.metadata.promo_end_at,
    }

    if not metadata_exists:
        state = ARTIFACT_STATE_WORKBOOK_WITHOUT_METADATA if workbook_exists else ARTIFACT_STATE_INCOMPLETE
        reason = "metadata_sidecar_missing"
    elif not record.metadata.promo_start_at or not record.metadata.promo_end_at:
        state = ARTIFACT_STATE_AMBIGUOUS_DATE
        reason = "coverage_dates_missing"
    elif not _record_dates_parseable(record):
        state = ARTIFACT_STATE_AMBIGUOUS_DATE
        reason = "coverage_dates_unparseable"
    elif str(record.metadata.period_parse_confidence or "") != "high":
        state = ARTIFACT_STATE_AMBIGUOUS_DATE
        reason = "coverage_dates_not_high_confidence"
    elif requested_slot_date is not None and not _record_covers_date_safe(record, requested_slot_date):
        state = ARTIFACT_STATE_STALE
        reason = "coverage_does_not_include_requested_slot"
    elif not record_workbook_path:
        if announced_without_list:
            state = ARTIFACT_STATE_ANNOUNCED_WITHOUT_LIST
            reason = ARTIFACT_REASON_ANNOUNCED_WITHOUT_LIST
            workbook_required = False
            non_materializable_reason = "announced_without_list"
        elif ended_without_download:
            state = ARTIFACT_STATE_ENDED_WITHOUT_DOWNLOAD
            reason = ARTIFACT_REASON_METADATA_ONLY_ENDED_WITHOUT_DOWNLOAD
            workbook_required = False
            non_materializable_reason = "ended_without_download"
        elif normalized_rows_available:
            state = ARTIFACT_STATE_COMPLETE
            workbook_required = False
        else:
            state = ARTIFACT_STATE_METADATA_ONLY
            reason = ARTIFACT_REASON_METADATA_ONLY_TRUE_ARTIFACT_LOSS
    elif _normalized_path(record_workbook_path) != _normalized_path(expected_workbook_path):
        state = ARTIFACT_STATE_STALE
        reason = "workbook_path_mismatch"
    elif not workbook_exists:
        if announced_without_list and not record.workbook_present:
            state = ARTIFACT_STATE_ANNOUNCED_WITHOUT_LIST
            reason = ARTIFACT_REASON_ANNOUNCED_WITHOUT_LIST
            workbook_required = False
            non_materializable_reason = "announced_without_list"
        elif ended_without_download:
            state = ARTIFACT_STATE_ENDED_WITHOUT_DOWNLOAD
            reason = ARTIFACT_REASON_METADATA_ONLY_ENDED_WITHOUT_DOWNLOAD
            workbook_required = False
            non_materializable_reason = "ended_without_download"
        elif normalized_rows_available:
            state = ARTIFACT_STATE_COMPLETE
            workbook_required = False
        else:
            state = (
                ARTIFACT_STATE_MISSING_WORKBOOK
                if record.workbook_present
                else ARTIFACT_STATE_METADATA_ONLY
            )
            reason = "workbook_file_missing" if record.workbook_present else ARTIFACT_REASON_METADATA_ONLY_TRUE_ARTIFACT_LOSS
    elif file_size is None or file_size <= 0:
        state = ARTIFACT_STATE_CORRUPTED
        reason = "workbook_file_empty"
    else:
        inspection_reason = _workbook_inspection_failure_reason(record)
        if inspection_reason:
            state = ARTIFACT_STATE_CORRUPTED
            reason = inspection_reason

    if state == ARTIFACT_STATE_COMPLETE and requested_slot_date is not None:
        observed_date = _observation_date(record.downloaded_at)
        if observed_date is None or observed_date > requested_slot_date:
            state = ARTIFACT_STATE_STALE
            reason = ("workbook_observation_time_unproven" if observed_date is None else
                      "workbook_observed_after_requested_slot")

    if (
        state == ARTIFACT_STATE_COMPLETE
        and deep_workbook_check
        and workbook_path is not None
        and workbook_exists
    ):
        workbook_reason = (
            "workbook_fingerprint_mismatch"
            if record.workbook_fingerprint and _sha256_path(workbook_path) != record.workbook_fingerprint
            else _workbook_open_failure_reason(workbook_path)
        )
        if workbook_reason:
            state = ARTIFACT_STATE_CORRUPTED
            reason = workbook_reason

    return PromoCampaignArtifactValidation(
        archive_key=archive_key,
        campaign_id=_campaign_identity(record) if archive_key else None,
        promo_id=record.metadata.promo_id,
        period_id=record.metadata.period_id,
        normalized_artifact_key=archive_key,
        artifact_state=state,
        validation_failure_reason=reason,
        expected_workbook_path=str(expected_workbook_path),
        actual_candidate_paths=actual_candidate_paths,
        metadata_exists=metadata_exists,
        workbook_exists=workbook_exists,
        coverage_dates=coverage_dates,
        date_confidence=record.metadata.period_parse_confidence,
        temporal_classification=record.metadata.temporal_classification,
        export_kind=record.metadata.export_kind,
        file_size=file_size,
        file_mtime=file_mtime,
        checksum_or_fingerprint=checksum_or_fingerprint,
        workbook_required=workbook_required,
        non_materializable_reason=non_materializable_reason,
        ui_status=record.metadata.ui_status,
        ui_status_confidence=record.metadata.ui_status_confidence,
        ui_status_raw_labels=list(record.metadata.ui_status_raw_labels),
        download_action_state=record.metadata.download_action_state,
        download_action_evidence=record.metadata.download_action_evidence,
        status_evidence_sources=list(record.metadata.status_evidence_sources),
        ui_loaded_success=record.metadata.ui_loaded_success,
        campaign_identity_match=record.metadata.campaign_identity_match,
        manifest_status=record.metadata.manifest_status,
        manifest_status_confidence=record.metadata.manifest_status_confidence,
        manifest_downloadability=record.metadata.manifest_downloadability,
        manifest_match_confidence=record.metadata.manifest_match_confidence,
        manifest_decision=record.metadata.manifest_decision,
        manifest_evidence_sources=list(record.metadata.manifest_evidence_sources),
        manifest_participation_status=record.metadata.manifest_participation_status,
    )


def audit_promo_campaign_archive(
    runtime_dir: Path,
    *,
    snapshot_date: str | None = None,
    max_examples: int = 20,
    deep_workbook_check: bool = False,
) -> dict[str, Any]:
    archive_root = promo_campaign_archive_root(runtime_dir)
    slot_date = date.fromisoformat(snapshot_date) if snapshot_date else None
    records = load_promo_campaign_archive(runtime_dir)
    validations = [
        validate_promo_campaign_artifact(
            record,
            requested_slot_date=slot_date if slot_date and _record_covers_date_safe(record, slot_date) else None,
            deep_workbook_check=deep_workbook_check,
        )
        for record in records
    ]
    known_dirs = {_normalized_path(Path(record.archive_dir)) for record in records}
    if archive_root.exists():
        for archive_dir in sorted(path for path in archive_root.iterdir() if path.is_dir()):
            if _normalized_path(archive_dir) in known_dirs:
                continue
            validations.append(_validate_orphan_archive_dir(archive_dir))
    state_counts = _artifact_state_counts(validations)
    failures = [validation for validation in validations if not validation.is_complete]
    expected_non_materializable = [validation for validation in validations if validation.is_expected_non_materializable]
    metadata_only_true_artifact_loss_count = sum(
        1
        for validation in validations
        if validation.validation_failure_reason == ARTIFACT_REASON_METADATA_ONLY_TRUE_ARTIFACT_LOSS
    )
    normalized_row_archive_count = sum(1 for record in records if promo_campaign_has_normalized_rows(record))
    covering_validations = (
        [
            validation
            for record, validation in zip(records, validations)
            if slot_date is not None and _record_covers_date_safe(record, slot_date)
        ]
        if slot_date is not None
        else []
    )
    return {
        "artifact_validation_schema_version": ARTIFACT_VALIDATION_SCHEMA_VERSION,
        "archive_root": str(archive_root),
        "snapshot_date": snapshot_date,
        "record_count": len(records),
        "archive_dir_count": len(list(archive_root.iterdir())) if archive_root.exists() else 0,
        "artifact_state_counts": state_counts,
        "complete_artifact_count": state_counts.get(ARTIFACT_STATE_COMPLETE, 0),
        "incomplete_artifact_count": len(failures),
        "validation_failed_count": len(failures),
        "validated_workbook_usable_count": state_counts.get(ARTIFACT_STATE_COMPLETE, 0),
        "normalized_row_archive_count": normalized_row_archive_count,
        "normalized_row_archive_missing_count": max(0, len(records) - normalized_row_archive_count),
        "ended_without_download_count": state_counts.get(ARTIFACT_STATE_ENDED_WITHOUT_DOWNLOAD, 0),
        "metadata_only_true_artifact_loss_count": metadata_only_true_artifact_loss_count,
        "non_materializable_expected_count": len(expected_non_materializable),
        "ui_status_counts": _validation_field_counts(validations, "ui_status"),
        "download_action_state_counts": _validation_field_counts(validations, "download_action_state"),
        "covering_campaign_count": len(covering_validations),
        "covering_artifact_state_counts": _artifact_state_counts(covering_validations),
        "failure_examples": [
            validation.to_diagnostic()
            for validation in failures[:max(0, int(max_examples))]
        ],
    }


_ARCHIVE_OWNER = ContextVar("promo_archive_owner", default=None)


@contextmanager
def promo_archive_fence(runtime_dir):
    """One local source owner; acquire before any dependent SQLite writer."""
    root = Path(runtime_dir).resolve()
    if _ARCHIVE_OWNER.get() == root:
        yield
        return
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".promo-archive.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        token = _ARCHIVE_OWNER.set(root)
        try:
            yield
        finally:
            _ARCHIVE_OWNER.reset(token)


def promo_archive_manifest(runtime_dir):
    """Actual bytes and file set, not the diagnostic row-count fingerprint."""
    archive = promo_campaign_archive_root(Path(runtime_dir))
    paths = {p.resolve() for p in archive.glob("*/*") if p.is_file()}
    for record in load_promo_campaign_archive(Path(runtime_dir)):
        for value in (record.workbook_path, record.workbook_inspection_path):
            if value:
                paths.add(Path(value).resolve())
    return {str(p): _sha256_path(p) if p.is_file() else None for p in sorted(paths)}


def sync_promo_campaign_archive(runtime_dir: Path) -> PromoCampaignArchiveSyncSummary:
    with promo_archive_fence(runtime_dir):
        return _sync_promo_campaign_archive(runtime_dir)


def _sync_promo_campaign_archive(runtime_dir: Path) -> PromoCampaignArchiveSyncSummary:
    runs_root = runtime_dir / "promo_xlsx_collector_runs"
    archive_root = promo_campaign_archive_root(runtime_dir)
    archive_root.mkdir(parents=True, exist_ok=True)
    summary = PromoCampaignArchiveSyncSummary()
    if not runs_root.exists():
        return summary
    created = 0
    updated = 0
    unchanged = 0
    scanned = 0
    for metadata_path in sorted(runs_root.glob("*/promos/*/metadata.json")):
        scanned += 1
        changed = _sync_archive_record_from_metadata(
            metadata_path=metadata_path,
            archive_root=archive_root,
        )
        if changed == "created":
            created += 1
        elif changed == "updated":
            updated += 1
        else:
            unchanged += 1
    for record in load_promo_campaign_archive(runtime_dir):
        if not record.workbook_path:
            continue
        workbook_path = Path(record.workbook_path)
        if not workbook_path.exists() or promo_campaign_has_normalized_rows(record):
            continue
        if _ensure_normalized_campaign_rows_archive(record=record, workbook_path=workbook_path):
            updated += 1
    return PromoCampaignArchiveSyncSummary(
        scanned_promo_dirs=scanned,
        created_records=created,
        updated_records=updated,
        unchanged_records=unchanged,
    )


def materialize_promo_result_from_archive(
    *,
    runtime_dir: Path,
    snapshot_date: str,
    requested_nm_ids: Iterable[int],
    sync_summary: PromoCampaignArchiveSyncSummary | None = None,
    trace_run_dir: str | None = None,
    detail_prefix: str | None = None,
    diagnostics: dict[str, Any] | None = None,
    price_truth: DailyPriceTruthResolution | None = None,
    identity_run_summary: Path | None = None,
) -> PromoLiveSourceSuccess | PromoLiveSourceIncomplete:
    # Keep a positive coverage proof even for replays that do not request timing diagnostics.
    if diagnostics is None:
        diagnostics = {}
    if sync_summary is None:
        sync_phase = _start_promo_diag_phase(diagnostics, "archive_sync")
        sync_state = sync_promo_campaign_archive(runtime_dir)
        _finish_promo_diag_phase(diagnostics, sync_phase, status="success")
    else:
        sync_state = sync_summary

    archive_lookup_phase = _start_promo_diag_phase(diagnostics, "archive_lookup")
    archive_root = promo_campaign_archive_root(runtime_dir)
    requested = sorted({int(nm_id) for nm_id in requested_nm_ids})
    slot_date = date.fromisoformat(snapshot_date)
    records = load_promo_campaign_archive(runtime_dir)
    covering = [record for record in records if _record_covers_date_safe(record, slot_date)]
    discovery = _complete_identity_discovery(runtime_dir, snapshot_date, capture_run_summary=identity_run_summary)
    discovery_excluded = [
        record for record in covering
        if discovery is not None
        and record.metadata.promo_id not in discovery[0]
        and _observation_time(record.metadata.collected_at) is not None
        and _observation_time(record.metadata.collected_at) <= discovery[2]
        and not record.workbook_present
        and not promo_campaign_has_normalized_rows(record)
        and _metadata_indicates_announced_without_list(record.metadata)
    ]
    validated_covering = [record for record in covering if record not in discovery_excluded]
    validation_pairs = [
        (
            record,
            validate_promo_campaign_artifact(
                record,
                requested_slot_date=slot_date,
                deep_workbook_check=True,
            ),
        )
        for record in validated_covering
    ]
    usable = [
        record
        for record, validation in validation_pairs
        if validation.is_complete
    ]
    validation_pairs, superseded_metadata_only_artifacts = _drop_superseded_metadata_only_records(
        validation_pairs
    )
    failed_artifacts = [
        (record, validation)
        for record, validation in validation_pairs
        if not validation.is_complete
    ]
    expected_non_materializable_artifacts = [
        (record, validation)
        for record, validation in failed_artifacts
        if validation.is_expected_non_materializable
    ]
    fatal_artifact_failures = [
        (record, validation)
        for record, validation in failed_artifacts
        if not validation.is_expected_non_materializable
    ]
    missing_artifacts = [record for record, _validation in fatal_artifact_failures]
    _apply_artifact_validation_diagnostics(
        diagnostics=diagnostics,
        validations=[validation for _record, validation in validation_pairs],
        snapshot_date=snapshot_date,
    )
    _set_promo_diag_counter(diagnostics, "campaign_count", len(records), overwrite=False)
    _set_promo_diag_counter(diagnostics, "current_promo_count", len(covering))
    _set_promo_diag_counter(diagnostics, "requested_count", len(requested))
    _set_promo_diag_counter(diagnostics, "covering_campaigns", len(covering))
    _set_promo_diag_counter(diagnostics, "announcement_placeholders_excluded_by_discovery", len(discovery_excluded))
    if discovery_excluded and diagnostics is not None:
        diagnostics["announcement_discovery_evidence"] = {
            "run_summary": discovery[1],
            "absent_promo_ids": sorted({record.metadata.promo_id for record in discovery_excluded}),
        }
    _set_promo_diag_counter(diagnostics, "usable_campaigns", len(usable))
    _set_promo_diag_counter(diagnostics, "materializable_campaigns", len(usable))
    _set_promo_diag_counter(
        diagnostics,
        "superseded_metadata_only_artifact_count",
        len(superseded_metadata_only_artifacts),
    )
    _set_promo_diag_counter(diagnostics, "archive_hit_count", len(usable))
    _set_promo_diag_counter(diagnostics, "archive_miss_count", len(missing_artifacts))
    _set_promo_diag_counter(diagnostics, "fatal_missing_artifact_count", len(fatal_artifact_failures))
    _set_promo_diag_counter(
        diagnostics,
        "excluded_non_materializable_campaign_count",
        len(expected_non_materializable_artifacts),
    )
    _set_promo_diag_fingerprint(
        diagnostics,
        "promo_archive_fingerprint",
        _archive_records_fingerprint(covering),
    )
    _set_promo_diag_fingerprint(
        diagnostics,
        "workbook_metadata_fingerprint",
        _record_field_fingerprint(usable, "metadata_fingerprint"),
    )
    _set_promo_diag_fingerprint(
        diagnostics,
        "workbook_file_fingerprint",
        _record_field_fingerprint(usable, "workbook_fingerprint"),
    )
    _set_promo_diag_fingerprint(
        diagnostics,
        "workbook_file_size_total",
        _workbook_file_size_total(usable),
    )
    _set_promo_diag_fingerprint(
        diagnostics,
        "workbook_file_mtime_max",
        _workbook_file_mtime_max(usable),
    )
    _set_promo_diag_fingerprint(
        diagnostics,
        "normalized_campaign_rows_fingerprint",
        _record_normalized_rows_fingerprint(usable),
    )
    _set_promo_diag_counter(
        diagnostics,
        "normalized_campaign_row_archive_count",
        sum(1 for record in usable if promo_campaign_has_normalized_rows(record)),
    )
    _finish_promo_diag_phase(diagnostics, archive_lookup_phase, status="success")

    metadata_phase = _start_promo_diag_phase(diagnostics, "metadata_validation")
    metadata_valid_count = sum(1 for record in records if record.metadata.promo_start_at and record.metadata.promo_end_at)
    _set_promo_diag_counter(diagnostics, "metadata_valid_count", metadata_valid_count)
    _set_promo_diag_counter(diagnostics, "metadata_invalid_count", max(0, len(records) - metadata_valid_count))
    _finish_promo_diag_phase(diagnostics, metadata_phase, status="success")

    common = dict(
        snapshot_date=snapshot_date,
        date_from=snapshot_date,
        date_to=snapshot_date,
        requested_count=len(requested),
        trace_run_dir=trace_run_dir or str(archive_root),
        current_promos=len(covering),
        current_promos_downloaded=len(usable),
        current_promos_blocked=len(missing_artifacts),
        future_promos=0,
        skipped_past_promos=0,
        ambiguous_promos=0,
        current_download_export_kinds=sorted(
            {
                str(record.metadata.export_kind)
                for record in usable
                if record.metadata.export_kind
            }
        ),
    )

    detail_parts = [
        "archive_mode=interval_replay",
        sync_state.to_note(),
        f"covering_campaigns={len(covering)}",
        f"usable_campaigns={len(usable)}",
        f"materializable_campaigns={len(usable)}",
        f"excluded_non_materializable_campaigns={len(expected_non_materializable_artifacts)}",
        f"announcement_placeholders_excluded_by_discovery={len(discovery_excluded)}",
        f"fatal_missing_artifacts={len(missing_artifacts)}",
        f"artifact_validation_schema={ARTIFACT_VALIDATION_SCHEMA_VERSION}",
    ]
    if detail_prefix:
        detail_parts.insert(0, detail_prefix)
    if superseded_metadata_only_artifacts:
        detail_parts.append(
            "superseded_metadata_only_artifacts_ignored="
            + ",".join(
                record.archive_key
                for record, _validation in superseded_metadata_only_artifacts[:8]
            )
        )
    if expected_non_materializable_artifacts:
        detail_parts.append(
            "expected_non_materializable_artifacts="
            + ",".join(record.archive_key for record, _validation in expected_non_materializable_artifacts[:8])
        )
        detail_parts.append(
            "expected_non_materializable_reasons="
            + ",".join(
                sorted(
                    {
                        str(validation.validation_failure_reason or validation.artifact_state)
                        for _record, validation in expected_non_materializable_artifacts
                    }
                )
            )
        )
    if discovery_excluded:
        detail_parts.append(f"complete_identity_discovery={discovery[1]}")

    if missing_artifacts:
        missing_keys = ",".join(record.archive_key for record in missing_artifacts[:8])
        failure_reasons = ",".join(
            sorted(
                {
                    str(validation.validation_failure_reason or validation.artifact_state)
                    for _record, validation in fatal_artifact_failures
                }
            )
        )
        _set_promo_diag_counter(diagnostics, "candidate_row_count", 0)
        _set_promo_diag_counter(diagnostics, "eligible_row_count", 0)
        _set_promo_diag_counter(diagnostics, "accepted_row_count", 0)
        _set_promo_diag_counter(diagnostics, "covered_count", 0)
        _set_promo_diag_counter(diagnostics, "skipped_row_count", len(requested))
        _set_promo_diag_counter(diagnostics, "price_truth_missing_count", None)
        _set_promo_diag_counter(diagnostics, "price_truth_available_count", None)
        _finish_source_payload_build_phase(diagnostics, status="incomplete", note_kind="missing_campaign_artifacts")
        return PromoLiveSourceIncomplete(
            kind="incomplete",
            covered_count=0,
            items=[],
            missing_nm_ids=requested,
            detail="; ".join(
                detail_parts
                + [
                    f"missing_campaign_artifacts={missing_keys}",
                    f"artifact_validation_failed={failure_reasons}",
                ]
            ),
            diagnostics=_snapshot_promo_diagnostics(diagnostics),
            **common,
        )

    candidate_rows_by_nm_id: dict[int, list[PromoCandidateRow]] = {
        nm_id: []
        for nm_id in requested
    }

    if covering and not usable:
        excluded_keys = ",".join(record.archive_key for record, _validation in expected_non_materializable_artifacts[:8])
        excluded_reasons = ",".join(
            sorted(
                {
                    str(validation.validation_failure_reason or validation.artifact_state)
                    for _record, validation in expected_non_materializable_artifacts
                }
            )
        )
        _set_promo_diag_counter(diagnostics, "candidate_row_count", 0)
        _set_promo_diag_counter(diagnostics, "eligible_row_count", 0)
        _set_promo_diag_counter(diagnostics, "accepted_row_count", 0)
        _set_promo_diag_counter(diagnostics, "covered_count", 0)
        _set_promo_diag_counter(diagnostics, "skipped_row_count", len(requested))
        _set_promo_diag_counter(diagnostics, "price_truth_missing_count", None)
        _set_promo_diag_counter(diagnostics, "price_truth_available_count", None)
        _finish_source_payload_build_phase(
            diagnostics,
            status="incomplete",
            note_kind="only_expected_non_materializable_artifacts",
        )
        return PromoLiveSourceIncomplete(
            kind="incomplete",
            covered_count=0,
            items=[],
            missing_nm_ids=requested,
            detail="; ".join(
                detail_parts
                + [
                    "no_materializable_campaign_artifacts=true",
                    f"expected_non_materializable_artifacts={excluded_keys}",
                    f"expected_non_materializable_reasons={excluded_reasons}",
                ]
            ),
            diagnostics=_snapshot_promo_diagnostics(diagnostics),
            **common,
        )
    workbook_phase = _start_promo_diag_phase(diagnostics, "workbook_inspection")
    candidate_row_count = 0
    try:
        for record in usable:
            candidate_row_count += _merge_archive_candidate_rows(
                candidate_rows_by_nm_id=candidate_rows_by_nm_id,
                record=record,
                requested_nm_ids=requested,
                campaign_identity=_campaign_identity(record),
            )
        for candidates in candidate_rows_by_nm_id.values():
            if len(candidates) > 1:
                evaluate_candidate_rows(candidate_rows=candidates, price_seller_discounted=None)
    except InvalidOfferPrice:
        _finish_promo_diag_phase(diagnostics, workbook_phase, status="incomplete")
        return PromoLiveSourceIncomplete(
            kind="incomplete", covered_count=0, items=[], missing_nm_ids=requested,
            detail="invalid_promo_offer_price", diagnostics=_snapshot_promo_diagnostics(diagnostics), **common)
    _set_promo_diag_counter(diagnostics, "candidate_row_count", candidate_row_count)
    _finish_promo_diag_phase(diagnostics, workbook_phase, status="success")
    detail_parts.append(f"requested_candidate_rows={candidate_row_count}")

    requested_nm_ids_with_candidates = sorted(
        nm_id
        for nm_id, candidate_rows in candidate_rows_by_nm_id.items()
        if candidate_rows
    )
    if not requested_nm_ids_with_candidates:
        _set_promo_diag_counter(diagnostics, "eligible_row_count", 0)
        _set_promo_diag_counter(diagnostics, "accepted_row_count", len(requested))
        _set_promo_diag_counter(diagnostics, "covered_count", len(requested))
        _set_promo_diag_counter(diagnostics, "skipped_row_count", len(requested))
        _set_promo_diag_counter(diagnostics, "price_truth_missing_count", 0)
        _set_promo_diag_counter(diagnostics, "price_truth_available_count", 0)
        _finish_source_payload_build_phase(diagnostics, status="success", note_kind="no_covering_campaign_rows")
        return PromoLiveSourceSuccess(
            kind="success",
            covered_count=len(requested),
            items=_build_zero_items(snapshot_date=snapshot_date, requested_nm_ids=requested),
            detail="; ".join(
                detail_parts
                + [
                    "daily_price_source=not_needed",
                    "no_covering_campaign_rows_for_requested_nm_ids=true",
                ]
            ),
            diagnostics=_snapshot_promo_diagnostics(diagnostics),
            **common,
        )

    price_truth_phase = _start_promo_diag_phase(diagnostics, "price_truth_lookup")
    if price_truth is None:
        price_truth = _load_daily_price_truth(
            runtime_dir=runtime_dir,
            snapshot_date=snapshot_date,
            requested_nm_ids=requested_nm_ids_with_candidates,
        )
    _set_promo_diag_fingerprint(diagnostics, "accepted_price_truth_date", snapshot_date if price_truth.price_by_nm_id else None)
    _set_promo_diag_fingerprint(diagnostics, "accepted_price_truth_version", price_truth.captured_at)
    _set_promo_diag_fingerprint(diagnostics, "accepted_price_truth_fingerprint", price_truth.fingerprint)
    _finish_promo_diag_phase(
        diagnostics,
        price_truth_phase,
        status="success" if price_truth.price_by_nm_id else "missing",
        note_kind="accepted_price_truth" if price_truth.price_by_nm_id else "missing_price_truth",
    )
    detail_parts.append(price_truth.source_note)
    missing_price_truth_nm_ids = sorted(
        nm_id
        for nm_id in requested_nm_ids_with_candidates
        if nm_id not in price_truth.price_by_nm_id
    )

    materialized_items: list[PromoLiveSourceItem] = []
    truthful_zero_no_candidate_nm_ids: list[int] = []
    truthful_zero_ineligible_nm_ids: list[int] = []
    eligible_nm_ids: list[int] = []
    eligible_row_count = 0
    price_join_phase = _start_promo_diag_phase(diagnostics, "price_truth_join")
    for nm_id in requested:
        candidate_rows = candidate_rows_by_nm_id[nm_id]
        item, evaluation = _build_item_from_candidate_rows(
            snapshot_date=snapshot_date,
            nm_id=nm_id,
            candidate_rows=candidate_rows,
            price_seller_discounted=price_truth.price_by_nm_id.get(nm_id),
        )
        materialized_items.append(item)
        if not candidate_rows:
            truthful_zero_no_candidate_nm_ids.append(nm_id)
        elif evaluation.eligible_campaign_identities:
            eligible_nm_ids.append(nm_id)
            eligible_row_count += len(evaluation.eligible_campaign_identities)
        elif nm_id not in missing_price_truth_nm_ids:
            truthful_zero_ineligible_nm_ids.append(nm_id)
    _set_promo_diag_counter(diagnostics, "eligible_row_count", eligible_row_count)
    _set_promo_diag_counter(diagnostics, "price_truth_available_count", len(price_truth.price_by_nm_id))
    _set_promo_diag_counter(diagnostics, "price_truth_missing_count", len(missing_price_truth_nm_ids))
    _set_promo_diag_counter(
        diagnostics,
        "skipped_row_count",
        len(truthful_zero_no_candidate_nm_ids) + len(truthful_zero_ineligible_nm_ids) + len(missing_price_truth_nm_ids),
    )
    _finish_promo_diag_phase(diagnostics, price_join_phase, status="success")

    detail_parts.extend(
        _promo_metric_coverage_detail_parts(
            eligible_nm_ids=eligible_nm_ids,
            truthful_zero_no_candidate_nm_ids=truthful_zero_no_candidate_nm_ids,
            truthful_zero_ineligible_nm_ids=truthful_zero_ineligible_nm_ids,
            missing_price_truth_nm_ids=missing_price_truth_nm_ids,
        )
    )
    archive_keys = ",".join(record.archive_key for record in usable[:8])
    if missing_price_truth_nm_ids:
        _set_promo_diag_counter(diagnostics, "accepted_row_count", 0)
        _set_promo_diag_counter(diagnostics, "covered_count", len(requested) - len(missing_price_truth_nm_ids))
        _finish_source_payload_build_phase(diagnostics, status="incomplete", note_kind="missing_price_truth")
        return PromoLiveSourceIncomplete(
            kind="incomplete",
            covered_count=len(requested) - len(missing_price_truth_nm_ids),
            items=materialized_items,
            missing_nm_ids=missing_price_truth_nm_ids,
            detail="; ".join(
                detail_parts
                + [
                    "daily_price_truth_required=true",
                    "missing_daily_price_truth_nm_ids="
                    + ",".join(str(nm_id) for nm_id in missing_price_truth_nm_ids),
                    f"archive_keys={archive_keys}",
                ]
            ),
            diagnostics=_snapshot_promo_diagnostics(diagnostics),
            **common,
        )
    _set_promo_diag_counter(diagnostics, "accepted_row_count", len(requested))
    _set_promo_diag_counter(diagnostics, "covered_count", len(requested))
    _finish_source_payload_build_phase(diagnostics, status="success")
    return PromoLiveSourceSuccess(
        kind="success",
        covered_count=len(requested),
        items=materialized_items,
        detail="; ".join(detail_parts + [f"archive_keys={archive_keys}"]),
        diagnostics=_snapshot_promo_diagnostics(diagnostics),
        **common,
    )


def _apply_artifact_validation_diagnostics(
    *,
    diagnostics: dict[str, Any] | None,
    validations: list[PromoCampaignArtifactValidation],
    snapshot_date: str,
) -> None:
    if diagnostics is None:
        return
    state_counts = _artifact_state_counts(validations)
    failures = [validation for validation in validations if not validation.is_complete]
    true_failures = [validation for validation in failures if not validation.is_expected_non_materializable]
    expected_non_materializable = [
        validation
        for validation in validations
        if validation.is_expected_non_materializable
    ]
    missing_workbook_count = (
        state_counts.get(ARTIFACT_STATE_MISSING_WORKBOOK, 0)
        + state_counts.get(ARTIFACT_STATE_METADATA_ONLY, 0)
    )
    ui_status_counts = _validation_field_counts(validations, "ui_status")
    download_action_state_counts = _validation_field_counts(validations, "download_action_state")
    ended_without_download_count = state_counts.get(ARTIFACT_STATE_ENDED_WITHOUT_DOWNLOAD, 0)
    metadata_only_true_artifact_loss_count = sum(
        1
        for validation in validations
        if validation.validation_failure_reason == ARTIFACT_REASON_METADATA_ONLY_TRUE_ARTIFACT_LOSS
    )
    diagnostics["artifact_validation_schema_version"] = ARTIFACT_VALIDATION_SCHEMA_VERSION
    diagnostics["artifact_state_counts"] = state_counts
    diagnostics["ui_status_counts"] = ui_status_counts
    diagnostics["download_action_state_counts"] = download_action_state_counts
    diagnostics["missing_campaign_artifacts"] = [
        validation.to_diagnostic()
        for validation in failures[:20]
    ]
    diagnostics["fatal_missing_artifacts"] = [
        validation.to_diagnostic()
        for validation in true_failures[:20]
    ]
    diagnostics["expected_non_materializable_artifacts"] = [
        validation.to_diagnostic()
        for validation in expected_non_materializable[:20]
    ]
    diagnostics["artifact_validation_summary"] = {
        "schema_version": ARTIFACT_VALIDATION_SCHEMA_VERSION,
        "snapshot_date": snapshot_date,
        "covering_campaign_count": len(validations),
        "complete_artifact_count": state_counts.get(ARTIFACT_STATE_COMPLETE, 0),
        "incomplete_artifact_count": len(failures),
        "true_validation_failed_count": len(true_failures),
        "fatal_missing_artifact_count": len(true_failures),
        "true_artifact_loss_count": metadata_only_true_artifact_loss_count,
        "validated_workbook_usable_count": state_counts.get(ARTIFACT_STATE_COMPLETE, 0),
        "materializer_usable_count": state_counts.get(ARTIFACT_STATE_COMPLETE, 0),
        "materializable_campaigns": state_counts.get(ARTIFACT_STATE_COMPLETE, 0),
        "excluded_non_materializable_campaigns": len(expected_non_materializable),
        "validation_failed_count": len(failures),
        "workbook_missing_count": missing_workbook_count,
        "metadata_only_count": state_counts.get(ARTIFACT_STATE_METADATA_ONLY, 0),
        "workbook_without_metadata_count": state_counts.get(ARTIFACT_STATE_WORKBOOK_WITHOUT_METADATA, 0),
        "corrupted_count": state_counts.get(ARTIFACT_STATE_CORRUPTED, 0),
        "ambiguous_date_count": state_counts.get(ARTIFACT_STATE_AMBIGUOUS_DATE, 0),
        "ended_without_download_count": ended_without_download_count,
        "metadata_only_true_artifact_loss_count": metadata_only_true_artifact_loss_count,
        "non_materializable_expected_count": len(expected_non_materializable),
        "ui_status_counts": ui_status_counts,
        "download_action_state_counts": download_action_state_counts,
    }
    _set_promo_diag_counter(
        diagnostics,
        "validated_workbook_usable_count",
        state_counts.get(ARTIFACT_STATE_COMPLETE, 0),
    )
    _set_promo_diag_counter(
        diagnostics,
        "materializer_usable_count",
        state_counts.get(ARTIFACT_STATE_COMPLETE, 0),
    )
    _set_promo_diag_counter(diagnostics, "validation_failed_count", len(failures))
    _set_promo_diag_counter(diagnostics, "workbook_missing_count", missing_workbook_count)
    _set_promo_diag_counter(
        diagnostics,
        "metadata_only_count",
        state_counts.get(ARTIFACT_STATE_METADATA_ONLY, 0),
    )
    _set_promo_diag_counter(
        diagnostics,
        "workbook_without_metadata_count",
        state_counts.get(ARTIFACT_STATE_WORKBOOK_WITHOUT_METADATA, 0),
    )
    _set_promo_diag_counter(
        diagnostics,
        "corrupted_count",
        state_counts.get(ARTIFACT_STATE_CORRUPTED, 0),
    )
    _set_promo_diag_counter(
        diagnostics,
        "ambiguous_date_count",
        state_counts.get(ARTIFACT_STATE_AMBIGUOUS_DATE, 0),
    )
    _set_promo_diag_counter(
        diagnostics,
        "ended_without_download_count",
        ended_without_download_count,
    )
    _set_promo_diag_counter(
        diagnostics,
        "metadata_only_true_artifact_loss_count",
        metadata_only_true_artifact_loss_count,
    )
    _set_promo_diag_counter(
        diagnostics,
        "true_artifact_loss_count",
        metadata_only_true_artifact_loss_count,
    )
    _set_promo_diag_counter(
        diagnostics,
        "fatal_missing_artifact_count",
        len(true_failures),
    )
    _set_promo_diag_counter(
        diagnostics,
        "excluded_non_materializable_campaign_count",
        len(expected_non_materializable),
    )
    _set_promo_diag_counter(
        diagnostics,
        "non_materializable_expected_count",
        len(expected_non_materializable),
    )
    _set_promo_diag_counter(
        diagnostics,
        "complete_artifact_count",
        state_counts.get(ARTIFACT_STATE_COMPLETE, 0),
    )
    _set_promo_diag_counter(diagnostics, "incomplete_artifact_count", len(failures))


def _drop_superseded_metadata_only_records(
    validation_pairs: list[tuple[PromoCampaignArchiveRecord, PromoCampaignArtifactValidation]],
) -> tuple[
    list[tuple[PromoCampaignArchiveRecord, PromoCampaignArtifactValidation]],
    list[tuple[PromoCampaignArchiveRecord, PromoCampaignArtifactValidation]],
]:
    complete_keys = {
        key
        for record, validation in validation_pairs
        for key in [_superseded_campaign_key(record)]
        if key is not None and validation.is_complete
    }
    if not complete_keys:
        return validation_pairs, []

    retained: list[tuple[PromoCampaignArchiveRecord, PromoCampaignArtifactValidation]] = []
    superseded: list[tuple[PromoCampaignArchiveRecord, PromoCampaignArtifactValidation]] = []
    for record, validation in validation_pairs:
        key = _superseded_campaign_key(record)
        if (
            key in complete_keys
            and _is_pending_metadata_only_duplicate(record=record, validation=validation)
        ):
            superseded.append((record, validation))
            continue
        retained.append((record, validation))
    return retained, superseded


def _is_pending_metadata_only_duplicate(
    *,
    record: PromoCampaignArchiveRecord,
    validation: PromoCampaignArtifactValidation,
) -> bool:
    if validation.is_complete:
        return False
    if record.metadata.period_id is not None:
        return False
    if validation.artifact_state not in {
        ARTIFACT_STATE_METADATA_ONLY,
        ARTIFACT_STATE_MISSING_WORKBOOK,
    }:
        return False
    return validation.validation_failure_reason in {
        ARTIFACT_REASON_METADATA_ONLY_TRUE_ARTIFACT_LOSS,
        "workbook_file_missing",
    }


def _superseded_campaign_key(record: PromoCampaignArchiveRecord) -> tuple[Any, ...] | None:
    if record.metadata.promo_id is None:
        return None
    return (
        int(record.metadata.promo_id),
        _normalize_archive_compare_text(record.metadata.promo_title),
        str(record.metadata.promo_start_at or ""),
        str(record.metadata.promo_end_at or ""),
        _normalize_archive_compare_text(record.metadata.source_tab),
        _normalize_archive_compare_text(record.metadata.source_filter_code),
    )


def _normalize_archive_compare_text(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().casefold())


def _sync_archive_record_from_metadata(
    *,
    metadata_path: Path,
    archive_root: Path,
) -> str:
    promo_dir = metadata_path.parent
    metadata = PromoMetadata(**json.loads(metadata_path.read_text(encoding="utf-8")))
    archive_key = _archive_key(metadata)
    archive_dir = archive_root / archive_key
    archive_dir.mkdir(parents=True, exist_ok=True)

    existing_record = _load_archive_record(archive_dir / ARCHIVE_RECORD_FILENAME)
    if (existing_record is not None
            and _metadata_has_qualified_dates(existing_record.metadata)
            and not _metadata_has_qualified_dates(metadata)):
        # A failed later drawer capture cannot prove that a previously known
        # campaign stopped covering its interval. Keep that operand, including
        # its missing-workbook failure; the failed observation remains in runs.
        # Replaying retained runs also repairs an archive already downgraded
        # to null dates, without deleting evidence or inventing price rows.
        return "unchanged"
    workbook_src = promo_dir / "workbook.xlsx"
    inspection_src = promo_dir / "workbook_inspection.json"
    workbook_present = workbook_src.exists()
    workbook_fingerprint = _sha256_path(workbook_src) if workbook_present else None

    archive_workbook_path = archive_dir / ARCHIVE_WORKBOOK_FILENAME
    archive_inspection_path = archive_dir / ARCHIVE_WORKBOOK_INSPECTION_FILENAME
    record_changed = existing_record is None

    if workbook_present:
        if (
            existing_record is None
            or existing_record.workbook_fingerprint != workbook_fingerprint
            or not archive_workbook_path.exists()
        ):
            shutil.copy2(workbook_src, archive_workbook_path)
            record_changed = True
        if inspection_src.exists():
            if not archive_inspection_path.exists() or archive_inspection_path.read_bytes() != inspection_src.read_bytes():
                shutil.copy2(inspection_src, archive_inspection_path)
                record_changed = True
    elif existing_record and existing_record.workbook_present and existing_record.workbook_path:
        archive_workbook_path = Path(existing_record.workbook_path)
        if existing_record.workbook_inspection_path:
            archive_inspection_path = Path(existing_record.workbook_inspection_path)
        workbook_fingerprint = existing_record.workbook_fingerprint
    else:
        archive_workbook_path = archive_dir / ARCHIVE_WORKBOOK_FILENAME
        archive_inspection_path = archive_dir / ARCHIVE_WORKBOOK_INSPECTION_FILENAME

    normalized_metadata = _normalize_metadata_for_archive(
        metadata=metadata,
        workbook_path=archive_workbook_path if archive_workbook_path.exists() else None,
    )
    metadata_fingerprint = _metadata_fingerprint(normalized_metadata)
    if existing_record is None or existing_record.metadata_fingerprint != metadata_fingerprint:
        record_changed = True

    archive_metadata_path = archive_dir / ARCHIVE_METADATA_FILENAME
    metadata_payload = asdict(normalized_metadata)
    existing_metadata_bytes = archive_metadata_path.read_bytes() if archive_metadata_path.exists() else None
    new_metadata_bytes = json.dumps(metadata_payload, ensure_ascii=False, indent=2).encode("utf-8")
    if existing_metadata_bytes != new_metadata_bytes:
        archive_metadata_path.write_bytes(new_metadata_bytes)
        record_changed = True

    record = PromoCampaignArchiveRecord(
        archive_key=archive_key,
        archive_dir=str(archive_dir),
        metadata_fingerprint=metadata_fingerprint,
        workbook_fingerprint=workbook_fingerprint,
        workbook_present=bool(archive_workbook_path.exists()),
        workbook_path=str(archive_workbook_path) if archive_workbook_path.exists() else None,
        workbook_inspection_path=(
            str(archive_inspection_path)
            if archive_inspection_path.exists()
            else None
        ),
        collected_at=normalized_metadata.collected_at,
        downloaded_at=(
            normalized_metadata.collected_at if workbook_src.exists() else (
                existing_record.downloaded_at if existing_record is not None else None
            )
        ),
        metadata=normalized_metadata,
    )
    if archive_workbook_path.exists() and workbook_fingerprint:
        record_changed = (
            _ensure_normalized_campaign_rows_archive(
                record=record,
                workbook_path=archive_workbook_path,
            )
            or record_changed
        )
    record_payload = json.dumps(asdict(record), ensure_ascii=False, indent=2).encode("utf-8")
    record_path = archive_dir / ARCHIVE_RECORD_FILENAME
    existing_record_bytes = record_path.read_bytes() if record_path.exists() else None
    if existing_record_bytes != record_payload:
        record_path.write_bytes(record_payload)
        record_changed = True

    if existing_record is None:
        return "created"
    if record_changed:
        return "updated"
    return "unchanged"


def _load_archive_record(record_path: Path) -> PromoCampaignArchiveRecord | None:
    if not record_path.exists():
        return None
    payload = json.loads(record_path.read_text(encoding="utf-8"))
    return PromoCampaignArchiveRecord(
        archive_key=str(payload.get("archive_key", "") or ""),
        archive_dir=str(payload.get("archive_dir", "") or record_path.parent),
        metadata_fingerprint=str(payload.get("metadata_fingerprint", "") or ""),
        workbook_fingerprint=_normalize_optional_text(payload.get("workbook_fingerprint")),
        workbook_present=bool(payload.get("workbook_present", False)),
        workbook_path=_normalize_optional_text(payload.get("workbook_path")),
        workbook_inspection_path=_normalize_optional_text(payload.get("workbook_inspection_path")),
        collected_at=str(payload.get("collected_at", "") or ""),
        downloaded_at=_normalize_optional_text(payload.get("downloaded_at")),
        metadata=PromoMetadata(**payload.get("metadata", {})),
    )


def _normalize_metadata_for_archive(
    *,
    metadata: PromoMetadata,
    workbook_path: Path | None,
) -> PromoMetadata:
    payload = asdict(metadata)
    if workbook_path is not None and workbook_path.exists():
        payload["saved_path"] = str(workbook_path)
        payload["saved_filename"] = workbook_path.name
    return PromoMetadata(**payload)


def _ensure_normalized_campaign_rows_archive(
    *,
    record: PromoCampaignArchiveRecord,
    workbook_path: Path,
) -> bool:
    try:
        rows, manifest = _build_normalized_campaign_rows_archive(
            record=record,
            workbook_path=workbook_path,
        )
    except Exception:
        return False

    archive_dir = Path(record.archive_dir)
    rows_path = promo_campaign_rows_archive_path(archive_dir)
    manifest_path = promo_campaign_rows_manifest_path(archive_dir)
    rows_payload = "".join(
        json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
        for row in rows
    ).encode("utf-8")
    manifest_payload = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    changed = False
    if not rows_path.exists() or rows_path.read_bytes() != rows_payload:
        rows_path.write_bytes(rows_payload)
        changed = True
    if not manifest_path.exists() or manifest_path.read_bytes() != manifest_payload:
        manifest_path.write_bytes(manifest_payload)
        changed = True
    return changed


def _build_normalized_campaign_rows_archive(
    *,
    record: PromoCampaignArchiveRecord,
    workbook_path: Path,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    workbook = load_workbook(filename=str(workbook_path), read_only=False, data_only=True)
    try:
        sheet, header_row_index = find_workbook_data_sheet(workbook)
        header = list(
            next(
                sheet.iter_rows(
                    min_row=header_row_index,
                    max_row=header_row_index,
                    values_only=True,
                )
            )
        )
        header_index = header_index_from_row(header)
        for required in (HEADER_NM_ID, HEADER_PLAN_PRICE):
            if required not in header_index:
                raise ValueError(f"promo workbook missing required header: {required}")
        column_signature = _json_fingerprint(
            [str(value).strip() for value in header if value not in (None, "")]
        )
        source_run_id = _source_run_id(record.metadata.trace_run_dir)
        rows: list[dict[str, Any]] = []
        for row_index, row in enumerate(
            sheet.iter_rows(min_row=header_row_index + 1, values_only=True),
            start=header_row_index + 1,
        ):
            nm_id = parse_int(row[header_index[HEADER_NM_ID]])
            if nm_id is None:
                continue
            plan_price = checked_plan_price(row[header_index[HEADER_PLAN_PRICE]])
            rows.append(
                {
                    "schema_version": NORMALIZED_CAMPAIGN_ROWS_SCHEMA_VERSION,
                    "campaign_id": _campaign_identity(record),
                    "promo_id": record.metadata.promo_id,
                    "period_id": record.metadata.period_id,
                    "campaign_title": record.metadata.promo_title,
                    "start_date": record.metadata.promo_start_at,
                    "end_date": record.metadata.promo_end_at,
                    "sku": nm_id,
                    "nm_id": nm_id,
                    "plan_price": float(plan_price),
                    "workbook_fingerprint": record.workbook_fingerprint,
                    "workbook_row_index": row_index,
                    "collected_at": record.metadata.collected_at,
                    "source_run_id": source_run_id,
                    "source_trace_run_dir": record.metadata.trace_run_dir,
                }
            )
        manifest = {
            "schema_version": NORMALIZED_CAMPAIGN_ROWS_SCHEMA_VERSION,
            "archive_key": record.archive_key,
            "campaign_id": _campaign_identity(record),
            "promo_id": record.metadata.promo_id,
            "period_id": record.metadata.period_id,
            "campaign_title": record.metadata.promo_title,
            "start_date": record.metadata.promo_start_at,
            "end_date": record.metadata.promo_end_at,
            "workbook_fingerprint": record.workbook_fingerprint,
            "metadata_fingerprint": record.metadata_fingerprint,
            "row_count": len(rows),
            "column_signature": column_signature,
            "columns": [str(value).strip() for value in header if value not in (None, "")],
            "collected_at": record.metadata.collected_at,
            "source_run_id": source_run_id,
            "source_trace_run_dir": record.metadata.trace_run_dir,
        }
        return rows, manifest
    finally:
        workbook.close()


def _normalized_row_archive_failure_reason(record: PromoCampaignArchiveRecord) -> str | None:
    archive_dir = Path(record.archive_dir)
    rows_path = promo_campaign_rows_archive_path(archive_dir)
    manifest_path = promo_campaign_rows_manifest_path(archive_dir)
    if not rows_path.exists() or not manifest_path.exists():
        return "normalized_campaign_rows_missing"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return "normalized_campaign_rows_manifest_corrupted"
    if not isinstance(manifest, dict):
        return "normalized_campaign_rows_manifest_not_object"
    if manifest.get("schema_version") != NORMALIZED_CAMPAIGN_ROWS_SCHEMA_VERSION:
        return "normalized_campaign_rows_schema_mismatch"
    if record.workbook_fingerprint and manifest.get("workbook_fingerprint") != record.workbook_fingerprint:
        return "normalized_campaign_rows_workbook_fingerprint_mismatch"
    if record.metadata_fingerprint and manifest.get("metadata_fingerprint") != record.metadata_fingerprint:
        return "normalized_campaign_rows_metadata_fingerprint_mismatch"
    try:
        row_count = int(manifest.get("row_count"))
    except (TypeError, ValueError):
        return "normalized_campaign_rows_count_invalid"
    if row_count < 0:
        return "normalized_campaign_rows_count_invalid"
    try:
        actual_count = 0
        with rows_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    payload = json.loads(line)
                    if not isinstance(payload, dict):
                        return "normalized_campaign_rows_not_object"
                    if payload.get("schema_version") != NORMALIZED_CAMPAIGN_ROWS_SCHEMA_VERSION:
                        return "normalized_campaign_rows_schema_mismatch"
                    actual_count += 1
    except Exception:
        return "normalized_campaign_rows_corrupted"
    if actual_count != row_count:
        return "normalized_campaign_rows_count_mismatch"
    return None


def _source_run_id(trace_run_dir: str | None) -> str | None:
    text = str(trace_run_dir or "").strip()
    if not text:
        return None
    return Path(text).name


def _record_covers_date(record: PromoCampaignArchiveRecord, slot_date: date) -> bool:
    if not record.metadata.promo_start_at or not record.metadata.promo_end_at:
        return False
    start_date = date.fromisoformat(record.metadata.promo_start_at[:10])
    end_date = date.fromisoformat(record.metadata.promo_end_at[:10])
    return start_date <= slot_date <= end_date


def _record_covers_date_safe(record: PromoCampaignArchiveRecord, slot_date: date) -> bool:
    try:
        return _record_covers_date(record, slot_date)
    except Exception:
        return False


def _record_dates_parseable(record: PromoCampaignArchiveRecord) -> bool:
    try:
        if not record.metadata.promo_start_at or not record.metadata.promo_end_at:
            return False
        date.fromisoformat(record.metadata.promo_start_at[:10])
        date.fromisoformat(record.metadata.promo_end_at[:10])
    except Exception:
        return False
    return True


def _metadata_has_qualified_dates(metadata: PromoMetadata) -> bool:
    if metadata.period_parse_confidence != "high":
        return False
    try:
        return datetime.fromisoformat(metadata.promo_start_at) < datetime.fromisoformat(metadata.promo_end_at)
    except (TypeError, ValueError):
        return False


def proven_archive_replay_omissions(prior: Any, replay: Any, snapshot_date: str) -> list[int]:
    """Reject only an exhaustive old replay contradicted by dated missing material.

    Transient failures, opaque snapshots and already-included campaign identities
    do not establish an omission. This is a read-only comparison, not retraction.
    """
    if (getattr(prior, "kind", None) != "success" or getattr(replay, "kind", None) != "incomplete"
            or getattr(prior, "snapshot_date", None) != snapshot_date
            or getattr(replay, "snapshot_date", None) != snapshot_date):
        return []
    wanted = {"archive_mode", "archive_keys", "usable_campaigns"}
    fields: dict[str, str] = {}
    for part in str(getattr(prior, "detail", "")).split(";"):
        if "=" not in part:
            continue
        key, value = (piece.strip() for piece in part.split("=", 1))
        if key in wanted:
            if key in fields:
                return []
            fields[key] = value
    if fields.get("archive_mode") != "interval_replay" or set(fields) != wanted:
        return []
    try:
        count = int(fields["usable_campaigns"])
        keys = fields["archive_keys"].split(",") if fields["archive_keys"] else []
        matches = [re.fullmatch(r"([1-9]\d*)__(?:[1-9]\d*|pending)__[\w-]+", key) for key in keys]
        if count != len(keys) or len(set(keys)) != count or not all(matches):
            return []
        if getattr(prior, "current_promos_downloaded", None) != count:
            return []
        prior_ids = {int(match.group(1)) for match in matches}
        day = date.fromisoformat(snapshot_date)
    except (TypeError, ValueError):
        return []
    proven = set()
    diagnostics = getattr(replay, "diagnostics", None) or {}
    if not isinstance(diagnostics, dict) or not isinstance(diagnostics.get("fatal_missing_artifacts"), list):
        return []
    for failure in diagnostics["fatal_missing_artifacts"]:
        if not isinstance(failure, dict):
            continue
        promo_id = failure.get("promo_id")
        if type(promo_id) is not int or promo_id <= 0 or promo_id in prior_ids:
            continue
        if failure.get("date_confidence") != "high" or failure.get("validation_failure_reason") not in {
            ARTIFACT_REASON_METADATA_ONLY_TRUE_ARTIFACT_LOSS, "workbook_file_missing",
            "workbook_observed_after_requested_slot", "workbook_observation_time_unproven",
        }:
            continue
        coverage = failure.get("coverage_dates") or {}
        try:
            start = date.fromisoformat(coverage["promo_start_at"][:10])
            end = date.fromisoformat(coverage["promo_end_at"][:10])
        except (KeyError, TypeError, ValueError):
            continue
        if start <= day <= end:
            proven.add(promo_id)
    return sorted(proven)


def _candidate_workbook_paths(
    *,
    archive_dir: Path,
    record_workbook_path: Path | None,
    expected_workbook_path: Path,
) -> list[str]:
    candidates: list[Path] = []
    if record_workbook_path is not None:
        candidates.append(record_workbook_path)
    candidates.append(expected_workbook_path)
    if archive_dir.exists():
        candidates.extend(sorted(archive_dir.glob("*.xlsx")))
    seen: set[str] = set()
    result: list[str] = []
    for path in candidates:
        normalized = _normalized_path(path)
        if normalized in seen:
            continue
        seen.add(normalized)
        if path.exists() or path == expected_workbook_path or path == record_workbook_path:
            result.append(str(path))
    return result[:8]


def _resolve_record_workbook_path(
    *,
    record_workbook_path: Path | None,
    expected_workbook_path: Path,
) -> Path | None:
    if record_workbook_path is not None and record_workbook_path.exists():
        return record_workbook_path
    if expected_workbook_path.exists():
        return expected_workbook_path
    return record_workbook_path


def _file_size(path: Path | None) -> int | None:
    try:
        return int(path.stat().st_size) if path is not None else None
    except OSError:
        return None


def _file_mtime(path: Path | None) -> int | None:
    try:
        return int(path.stat().st_mtime) if path is not None else None
    except OSError:
        return None


def _workbook_inspection_failure_reason(record: PromoCampaignArchiveRecord) -> str | None:
    if not record.workbook_inspection_path:
        return None
    inspection_path = Path(record.workbook_inspection_path)
    if not inspection_path.exists():
        return "workbook_inspection_missing"
    try:
        payload = json.loads(inspection_path.read_text(encoding="utf-8"))
    except Exception:
        return "workbook_inspection_corrupted"
    if not isinstance(payload, dict):
        return "workbook_inspection_not_object"
    return None


def _workbook_open_failure_reason(workbook_path: Path) -> str | None:
    workbook = None
    try:
        workbook = load_workbook(filename=str(workbook_path), read_only=True, data_only=True)
        find_workbook_data_sheet(workbook)
    except Exception:
        return "workbook_unusable"
    finally:
        if workbook is not None:
            workbook.close()
    return None


def _artifact_state_counts(
    validations: list[PromoCampaignArtifactValidation],
) -> dict[str, int]:
    counts = {state: 0 for state in ARTIFACT_STATES}
    for validation in validations:
        state = validation.artifact_state or ARTIFACT_STATE_UNUSABLE
        counts[state] = counts.get(state, 0) + 1
    return counts


def _validation_field_counts(
    validations: list[PromoCampaignArtifactValidation],
    field_name: str,
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for validation in validations:
        value = str(getattr(validation, field_name, None) or "unknown")
        counts[value] = counts.get(value, 0) + 1
    return counts


def _validate_orphan_archive_dir(archive_dir: Path) -> PromoCampaignArtifactValidation:
    metadata_path = archive_dir / ARCHIVE_METADATA_FILENAME
    expected_workbook_path = archive_dir / ARCHIVE_WORKBOOK_FILENAME
    workbook_exists = expected_workbook_path.exists()
    metadata_payload: dict[str, Any] = {}
    if metadata_path.exists():
        try:
            raw_payload = json.loads(metadata_path.read_text(encoding="utf-8"))
            metadata_payload = raw_payload if isinstance(raw_payload, dict) else {}
        except Exception:
            metadata_payload = {}
    if not metadata_path.exists() and workbook_exists:
        state = ARTIFACT_STATE_WORKBOOK_WITHOUT_METADATA
        reason = "archive_record_and_metadata_missing"
    elif metadata_path.exists() and not workbook_exists:
        state = ARTIFACT_STATE_METADATA_ONLY
        reason = "archive_record_and_workbook_missing"
    else:
        state = ARTIFACT_STATE_INCOMPLETE
        reason = "archive_record_missing"
    file_size = _file_size(expected_workbook_path) if workbook_exists else None
    file_mtime = _file_mtime(expected_workbook_path) if workbook_exists else None
    checksum = _sha256_path(expected_workbook_path) if workbook_exists and file_size else None
    return PromoCampaignArtifactValidation(
        archive_key=archive_dir.name,
        campaign_id=None,
        promo_id=_safe_int_or_none(metadata_payload.get("promo_id")),
        period_id=_safe_int_or_none(metadata_payload.get("period_id")),
        normalized_artifact_key=archive_dir.name,
        artifact_state=state,
        validation_failure_reason=reason,
        expected_workbook_path=str(expected_workbook_path),
        actual_candidate_paths=_candidate_workbook_paths(
            archive_dir=archive_dir,
            record_workbook_path=None,
            expected_workbook_path=expected_workbook_path,
        ),
        metadata_exists=metadata_path.exists(),
        workbook_exists=workbook_exists,
        coverage_dates={
            "promo_start_at": _normalize_optional_text(metadata_payload.get("promo_start_at")),
            "promo_end_at": _normalize_optional_text(metadata_payload.get("promo_end_at")),
        },
        date_confidence=_normalize_optional_text(metadata_payload.get("period_parse_confidence")),
        temporal_classification=_normalize_optional_text(metadata_payload.get("temporal_classification")),
        export_kind=_normalize_optional_text(metadata_payload.get("export_kind")),
        file_size=file_size,
        file_mtime=file_mtime,
        checksum_or_fingerprint=checksum,
        workbook_required=True,
        non_materializable_reason=None,
        ui_status=_normalize_optional_text(metadata_payload.get("ui_status")),
        ui_status_confidence=_normalize_optional_text(metadata_payload.get("ui_status_confidence")),
        ui_status_raw_labels=_normalize_text_list(metadata_payload.get("ui_status_raw_labels")),
        download_action_state=_normalize_optional_text(metadata_payload.get("download_action_state")),
        download_action_evidence=_normalize_optional_text(metadata_payload.get("download_action_evidence")),
        status_evidence_sources=_normalize_text_list(metadata_payload.get("status_evidence_sources")),
        ui_loaded_success=bool(metadata_payload.get("ui_loaded_success", False)),
        campaign_identity_match=bool(metadata_payload.get("campaign_identity_match", False)),
        manifest_status=_normalize_optional_text(metadata_payload.get("manifest_status")),
        manifest_status_confidence=_normalize_optional_text(metadata_payload.get("manifest_status_confidence")),
        manifest_downloadability=_normalize_optional_text(metadata_payload.get("manifest_downloadability")),
        manifest_match_confidence=_normalize_optional_text(metadata_payload.get("manifest_match_confidence")),
        manifest_decision=_normalize_optional_text(metadata_payload.get("manifest_decision")),
        manifest_evidence_sources=_normalize_text_list(metadata_payload.get("manifest_evidence_sources")),
        manifest_participation_status=_normalize_optional_text(metadata_payload.get("manifest_participation_status")),
    )


def _safe_int_or_none(value: object) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _metadata_indicates_ended_without_download(metadata: PromoMetadata) -> bool:
    drawer_evidence = (
        str(metadata.ui_status or "") == "ended"
        and str(metadata.ui_status_confidence or "") == "high"
        and str(metadata.download_action_state or "") in {"absent", "disabled"}
        and bool(metadata.ui_loaded_success)
        and bool(metadata.campaign_identity_match)
    )
    timeline_sources = set(metadata.timeline_evidence_sources or [])
    timeline_evidence = (
        str(metadata.timeline_classification_decision or "") == "timeline_non_materializable_expected"
        and str(metadata.timeline_status or "") == "ended"
        and str(metadata.timeline_status_confidence or "") == "high"
        and metadata.drawer_opened is False
        and str(metadata.drawer_skip_reason or "") == "timeline_ended_non_materializable"
        and "timeline_status_label" in timeline_sources
        and "timeline_title" in timeline_sources
        and "timeline_period_text" in timeline_sources
    )
    manifest_sources = set(metadata.manifest_evidence_sources or [])
    manifest_evidence = (
        str(metadata.manifest_decision or "") == "drawer_avoid_manifest_non_materializable"
        and str(metadata.manifest_status or "") == "ended"
        and str(metadata.manifest_status_confidence or "") == "high"
        and str(metadata.manifest_downloadability or "") == "not_available"
        and str(metadata.manifest_match_confidence or "") == "high"
        and metadata.drawer_opened is False
        and str(metadata.drawer_skip_reason or "") == "manifest_ended_non_materializable"
        and "manifest_title_exact" in manifest_sources
        and "manifest_period_exact" in manifest_sources
        and "manifest_participation_status" in manifest_sources
        and "manifest_end_date_elapsed" in manifest_sources
    )
    return drawer_evidence or timeline_evidence or manifest_evidence


def _observation_date(value: str | None) -> date | None:
    observed = _observation_time(value)
    return observed.date() if observed is not None else None


def _observation_time(value: str | None) -> datetime | None:
    try:
        observed = datetime.fromisoformat(str(value or ""))
        if observed.tzinfo is None:
            return None
        return observed.astimezone(BUSINESS_TIMEZONE)
    except ValueError:
        return None


def _metadata_indicates_announced_without_list(metadata: PromoMetadata) -> bool:
    """A loaded, identified WB announcement says its product list does not exist yet."""
    status_text = " ".join(str(metadata.promo_status or "").lower().split())
    return (
        metadata.promo_id is not None
        and metadata.period_id is None
        and str(metadata.ui_status or "") == "future"
        and str(metadata.ui_status_confidence or "") == "high"
        and "акция запланирована" in status_text
        and "список товаров появится ближе к старту акции" in status_text
        and str(metadata.download_action_state or "") == "absent"
        and "footer_label" in set(metadata.status_evidence_sources or [])
        and bool(metadata.ui_loaded_success)
        and bool(metadata.campaign_identity_match)
    )


def _complete_identity_discovery(runtime_dir: Path, snapshot_date: str, *, capture_run_summary: Path | None = None) -> tuple[set[int], str, datetime] | None:
    """Latest exact-day collector with every visible campaign identity resolved.

    A partial workbook result is allowed; a partial identity enumeration is not.
    This proves a placeholder was absent, never that another missing workbook is safe.
    """
    runs_root = runtime_dir / "promo_xlsx_collector_runs"
    later_seen_ids: set[int] = set()
    later_summaries: list[dict[str, Any]] = []
    if capture_run_summary is not None:
        exact = capture_run_summary.resolve()
        if exact.parent.parent.resolve() != runs_root.resolve() or not exact.parent.name.startswith(snapshot_date + "__") or exact.name != "run_summary.json":
            return None
        paths = [exact]
    else:
        paths = sorted(runs_root.glob(f"{snapshot_date}__*/run_summary.json"), reverse=True)
    for summary_path in paths:
        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            if Path(str(summary.get("run_dir") or "")).resolve() != summary_path.parent.resolve():
                continue
            started_at = _observation_time(summary.get("started_at"))
            if started_at is None or started_at.date() != date.fromisoformat(snapshot_date):
                continue
            promos = summary.get("promos")
            if isinstance(promos, list):
                later_seen_ids.update(
                    item["promo_id"] for item in promos
                    if isinstance(item, dict) and type(item.get("promo_id")) is int and item["promo_id"] > 0
                )
            later_summaries.append(summary)
            if summary.get("status") not in {"success", "partial"}:
                continue
            count = summary.get("timeline_candidates_found")
            if type(count) is not int or count <= 0 or not isinstance(promos, list):
                continue
            if len(promos) != count or summary.get("card_confirmed_count") != count:
                continue
            if summary.get("blocked_before_card_count") != 0:
                continue
            hydration = summary.get("hydration_attempts")
            if not isinstance(hydration, list) or not any(
                item.get("hydrated_success") is True and item.get("timeline_count") == count
                for item in hydration if isinstance(item, dict)
            ):
                continue
            ids = [item.get("promo_id") for item in promos if isinstance(item, dict)]
            if len(ids) != count or any(type(promo_id) is not int or promo_id <= 0 for promo_id in ids):
                continue
            if any(
                not isinstance(item.get("metadata"), dict)
                or item["metadata"].get("campaign_identity_match") is not True
                or item["metadata"].get("ui_loaded_success") is not True
                for item in promos
            ):
                continue
            if len(set(ids)) != count:
                continue
            unresolved_later = [
                later for later in later_summaries[:-1]
                if any(isinstance(item, dict) and item.get("promo_id") is None for item in later.get("promos") or [])
            ]
            baseline = {item.get("timeline_block_index"): item for item in promos}
            if unresolved_later and (len(baseline) != count or any(type(index) is not int for index in baseline)):
                continue
            # A later failed drawer may be preserved only when its unidentified
            # timeline card is the same independently identified, already-ended
            # card from this complete exact-day observation.  A changed roster,
            # title, index or another unresolved card invalidates the proof.
            later_safe = True
            for later in unresolved_later:
                later_promos = later.get("promos")
                if (not isinstance(later_promos, list) or len(later_promos) != count
                        or later.get("timeline_candidates_found") != count):
                    later_safe = False
                    break
                later_by_index = {item.get("timeline_block_index"): item for item in later_promos if isinstance(item, dict)}
                if len(later_by_index) != count or set(later_by_index) != set(baseline):
                    later_safe = False
                    break
                for index, item in later_by_index.items():
                    before = baseline[index]
                    if item.get("promo_title") != before.get("promo_title"):
                        later_safe = False
                        break
                    later_id = item.get("promo_id")
                    if later_id is not None and later_id != before.get("promo_id"):
                        later_safe = False
                        break
                    if later_id is None:
                        before_metadata = before.get("metadata") or {}
                        try:
                            before_end = date.fromisoformat(str(before_metadata.get("promo_end_at") or "")[:10])
                        except ValueError:
                            before_end = None
                        later_metadata = item.get("metadata") or {}
                        if (before_metadata.get("period_parse_confidence") != "high"
                                or later_metadata.get("period_parse_confidence") != "high"
                                or later_metadata.get("promo_start_at") != before_metadata.get("promo_start_at")
                                or later_metadata.get("promo_end_at") != before_metadata.get("promo_end_at")
                                or before_end is None or before_end >= date.fromisoformat(snapshot_date)):
                            later_safe = False
                            break
                if not later_safe:
                    break
            if not later_safe:
                continue
            return set(ids) | later_seen_ids, str(summary_path), started_at
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
    return None


def _normalize_text_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text:
            result.append(text)
    return result


def _record_matches_live_metadata(
    *,
    record: PromoCampaignArchiveRecord,
    metadata: PromoMetadata,
) -> bool:
    if metadata.promo_id is not None and record.metadata.promo_id != metadata.promo_id:
        return False
    comparable_fields = (
        "promo_title",
        "promo_period_text",
        "promo_start_at",
        "promo_end_at",
        "period_parse_confidence",
        "temporal_classification",
        "promo_status",
        "promo_status_text",
        "eligible_count",
        "participating_count",
        "excluded_count",
        "source_tab",
        "source_filter_code",
    )
    return all(
        getattr(record.metadata, field_name) == getattr(metadata, field_name)
        for field_name in comparable_fields
    )


def _merge_archive_candidate_rows(
    *,
    candidate_rows_by_nm_id: dict[int, list[PromoCandidateRow]],
    record: PromoCampaignArchiveRecord,
    requested_nm_ids: Iterable[int],
    campaign_identity: str,
) -> int:
    workbook_path = Path(record.workbook_path) if record.workbook_path else None
    if workbook_path is not None and workbook_path.exists():
        return _merge_archive_workbook_rows(
            candidate_rows_by_nm_id=candidate_rows_by_nm_id,
            workbook_path=workbook_path,
            requested_nm_ids=requested_nm_ids,
            campaign_identity=campaign_identity,
        )
    return _merge_archive_normalized_rows(
        candidate_rows_by_nm_id=candidate_rows_by_nm_id,
        record=record,
        requested_nm_ids=requested_nm_ids,
        campaign_identity=campaign_identity,
    )


def _merge_archive_normalized_rows(
    *,
    candidate_rows_by_nm_id: dict[int, list[PromoCandidateRow]],
    record: PromoCampaignArchiveRecord,
    requested_nm_ids: Iterable[int],
    campaign_identity: str,
) -> int:
    rows_path = promo_campaign_rows_archive_path(Path(record.archive_dir))
    requested = {int(nm_id) for nm_id in requested_nm_ids}
    row_count = 0
    with rows_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            payload = json.loads(line)
            if not isinstance(payload, dict):
                continue
            if payload.get("schema_version") != NORMALIZED_CAMPAIGN_ROWS_SCHEMA_VERSION:
                continue
            nm_id = parse_int(payload.get("nm_id") or payload.get("sku"))
            if nm_id is None or nm_id not in requested:
                continue
            plan_price = checked_plan_price(payload.get("plan_price"))
            candidate_rows_by_nm_id.setdefault(nm_id, []).append(
                PromoCandidateRow(
                    nm_id=nm_id,
                    campaign_identity=campaign_identity,
                    plan_price=plan_price,
                )
            )
            row_count += 1
    return row_count


def _merge_archive_workbook_rows(
    *,
    candidate_rows_by_nm_id: dict[int, list[PromoCandidateRow]],
    workbook_path: Path,
    requested_nm_ids: Iterable[int],
    campaign_identity: str,
) -> int:
    requested = {int(nm_id) for nm_id in requested_nm_ids}
    workbook = load_workbook(filename=str(workbook_path), read_only=False, data_only=True)
    row_count = 0
    try:
        sheet, header_row_index = find_workbook_data_sheet(workbook)
        for row in iter_workbook_plan_rows(
            sheet=sheet,
            header_row_index=header_row_index,
            requested_nm_ids=requested,
        ):
            candidate_rows_by_nm_id.setdefault(row.nm_id, []).append(
                PromoCandidateRow(
                    nm_id=row.nm_id,
                    campaign_identity=campaign_identity,
                    plan_price=row.plan_price,
                )
            )
            row_count += 1
    finally:
        workbook.close()
    return row_count


def _load_daily_price_truth(
    *,
    runtime_dir: Path,
    snapshot_date: str,
    requested_nm_ids: Iterable[int],
) -> DailyPriceTruthResolution:
    runtime = RegistryUploadDbBackedRuntime(runtime_dir=runtime_dir)
    payload, captured_at = runtime.load_temporal_source_slot_snapshot(
        source_key=PRICES_SOURCE_KEY,
        snapshot_date=snapshot_date,
        snapshot_role=PRICES_ACCEPTED_CURRENT_ROLE,
    )
    from packages.application.ready_publication import consume_source
    consume_source(source_key=PRICES_SOURCE_KEY, snapshot_date=snapshot_date)
    if _is_exact_prices_payload(payload, snapshot_date):
        note = "daily_price_source=prices_snapshot.accepted_current_snapshot"
        if captured_at:
            note = f"{note}; daily_price_captured_at={captured_at}"
        price_by_nm_id = _extract_price_by_nm_id(
            payload=payload,
            requested_nm_ids=requested_nm_ids,
        )
        return DailyPriceTruthResolution(
            price_by_nm_id=price_by_nm_id,
            source_note=note,
            captured_at=captured_at,
            fingerprint=_json_fingerprint(price_by_nm_id) if price_by_nm_id else None,
        )

    return DailyPriceTruthResolution(
        price_by_nm_id={},
        source_note="daily_price_source=missing",
    )


def _extract_price_by_nm_id(
    *,
    payload: object,
    requested_nm_ids: Iterable[int],
) -> dict[int, float]:
    requested = {int(nm_id) for nm_id in requested_nm_ids}
    price_by_nm_id: dict[int, float] = {}
    for item in list(getattr(payload, "items", []) or []):
        nm_id = getattr(item, "nm_id", None)
        price = getattr(item, "price_seller_discounted", None)
        if not isinstance(nm_id, int) or nm_id not in requested:
            continue
        if not isinstance(price, (int, float)):
            continue
        price_by_nm_id[nm_id] = float(price)
    return price_by_nm_id


def _is_exact_prices_payload(payload: object | None, snapshot_date: str) -> bool:
    if payload is None:
        return False
    if str(getattr(payload, "snapshot_date", "") or "") != snapshot_date:
        return False
    items = getattr(payload, "items", None)
    return isinstance(items, list)


def _campaign_identity(record: PromoCampaignArchiveRecord) -> str:
    if record.metadata.promo_id is not None and record.metadata.period_id is not None:
        return f"{record.metadata.promo_id}:{record.metadata.period_id}"
    if record.metadata.promo_id is not None:
        return str(record.metadata.promo_id)
    return record.archive_key


def _build_zero_items(
    *,
    snapshot_date: str,
    requested_nm_ids: Iterable[int],
) -> list[PromoLiveSourceItem]:
    return [
        PromoLiveSourceItem(
            snapshot_date=snapshot_date,
            nm_id=nm_id,
            promo_count_by_price=0.0,
            promo_entry_price_best=0.0,
            promo_participation=0.0,
            promo_candidate_count=0.0,
        )
        for nm_id in sorted({int(nm_id) for nm_id in requested_nm_ids})
    ]


def _build_item_from_candidate_rows(
    *,
    snapshot_date: str,
    nm_id: int,
    candidate_rows: list[PromoCandidateRow],
    price_seller_discounted: float | None,
) -> tuple[PromoLiveSourceItem, PromoEligibilityEvaluation]:
    evaluation = evaluate_candidate_rows(
        candidate_rows=candidate_rows,
        price_seller_discounted=price_seller_discounted,
    )
    return (
        PromoLiveSourceItem(
            snapshot_date=snapshot_date,
            nm_id=nm_id,
            promo_count_by_price=round(evaluation.promo_count_by_price, 6),
            promo_entry_price_best=round(evaluation.promo_entry_price_best, 6),
            promo_participation=round(evaluation.promo_participation, 6),
            promo_candidate_count=round(evaluation.promo_candidate_count, 6),
        ),
        evaluation,
    )


def _promo_metric_coverage_detail_parts(
    *,
    eligible_nm_ids: list[int],
    truthful_zero_no_candidate_nm_ids: list[int],
    truthful_zero_ineligible_nm_ids: list[int],
    missing_price_truth_nm_ids: list[int],
) -> list[str]:
    return [
        f"promo_metric_eligible_nm_ids={_format_nm_id_sample(eligible_nm_ids)}",
        (
            "promo_metric_truthful_zero_no_candidate_nm_ids="
            f"{_format_nm_id_sample(truthful_zero_no_candidate_nm_ids)}"
        ),
        (
            "promo_metric_truthful_zero_ineligible_nm_ids="
            f"{_format_nm_id_sample(truthful_zero_ineligible_nm_ids)}"
        ),
        (
            "promo_metric_missing_price_truth_nm_ids="
            f"{_format_nm_id_sample(missing_price_truth_nm_ids)}"
        ),
    ]


def _format_nm_id_sample(nm_ids: list[int], *, limit: int = 20) -> str:
    unique = sorted({int(nm_id) for nm_id in nm_ids})
    if not unique:
        return ""
    sample = ",".join(str(nm_id) for nm_id in unique[:limit])
    if len(unique) > limit:
        sample = f"{sample},...(+{len(unique) - limit})"
    return sample


def _start_promo_diag_phase(
    diagnostics: dict[str, Any] | None,
    phase_key: str,
) -> dict[str, Any] | None:
    if diagnostics is None:
        return None
    return {
        "phase_key": phase_key,
        "started_at": _diag_now_iso(),
        "started_perf": time.perf_counter(),
    }


def _finish_promo_diag_phase(
    diagnostics: dict[str, Any] | None,
    phase: dict[str, Any] | None,
    *,
    status: str,
    note_kind: str | None = None,
    error_kind: str | None = None,
) -> None:
    if diagnostics is None or phase is None:
        return
    item = {
        "phase_key": str(phase.get("phase_key") or ""),
        "started_at": str(phase.get("started_at") or ""),
        "finished_at": _diag_now_iso(),
        "duration_ms": max(0, int(round((time.perf_counter() - float(phase.get("started_perf") or time.perf_counter())) * 1000))),
        "status": status,
    }
    if note_kind:
        item["note_kind"] = note_kind
    if error_kind:
        item["error_kind"] = error_kind
    diagnostics.setdefault("phase_summary", []).append(item)


def _finish_source_payload_build_phase(
    diagnostics: dict[str, Any] | None,
    *,
    status: str,
    note_kind: str | None = None,
) -> None:
    phase = _start_promo_diag_phase(diagnostics, "source_payload_build")
    _finish_promo_diag_phase(diagnostics, phase, status=status, note_kind=note_kind)


def _set_promo_diag_counter(
    diagnostics: dict[str, Any] | None,
    key: str,
    value: Any,
    *,
    overwrite: bool = True,
) -> None:
    if diagnostics is None:
        return
    counters = diagnostics.setdefault("counters", {})
    if not isinstance(counters, dict):
        return
    if overwrite or key not in counters or counters.get(key) is None:
        counters[key] = value


def _set_promo_diag_fingerprint(
    diagnostics: dict[str, Any] | None,
    key: str,
    value: Any,
) -> None:
    if diagnostics is None:
        return
    fingerprints = diagnostics.setdefault("fingerprints", {})
    if not isinstance(fingerprints, dict):
        return
    fingerprints[key] = value


def _snapshot_promo_diagnostics(diagnostics: dict[str, Any] | None) -> dict[str, Any]:
    if diagnostics is None:
        return {}
    return dict(diagnostics)


def _archive_records_fingerprint(records: list[PromoCampaignArchiveRecord]) -> str | None:
    payload = [
        {
            "archive_key": record.archive_key,
            "metadata_fingerprint": record.metadata_fingerprint,
            "workbook_fingerprint": record.workbook_fingerprint,
            "workbook_present": record.workbook_present,
        }
        for record in records
    ]
    return _json_fingerprint(payload) if payload else None


def _record_field_fingerprint(records: list[PromoCampaignArchiveRecord], field_name: str) -> str | None:
    values = [
        str(getattr(record, field_name, "") or "")
        for record in records
        if str(getattr(record, field_name, "") or "").strip()
    ]
    return _json_fingerprint(sorted(values)) if values else None


def _record_normalized_rows_fingerprint(records: list[PromoCampaignArchiveRecord]) -> str | None:
    values: list[str] = []
    for record in records:
        manifest_path = promo_campaign_rows_manifest_path(Path(record.archive_dir))
        if not manifest_path.exists():
            continue
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        values.append(
            "|".join(
                [
                    str(record.archive_key),
                    str(payload.get("metadata_fingerprint") or ""),
                    str(payload.get("workbook_fingerprint") or ""),
                    str(payload.get("row_count") or 0),
                    str(payload.get("column_signature") or ""),
                ]
            )
        )
    return _json_fingerprint(sorted(values)) if values else None


def _workbook_file_size_total(records: list[PromoCampaignArchiveRecord]) -> int | None:
    total = 0
    seen = False
    for record in records:
        path = Path(record.workbook_path) if record.workbook_path else None
        if path is None or not path.exists():
            continue
        seen = True
        total += path.stat().st_size
    return total if seen else None


def _workbook_file_mtime_max(records: list[PromoCampaignArchiveRecord]) -> int | None:
    mtimes: list[int] = []
    for record in records:
        path = Path(record.workbook_path) if record.workbook_path else None
        if path is None or not path.exists():
            continue
        mtimes.append(int(path.stat().st_mtime))
    return max(mtimes) if mtimes else None


def _json_fingerprint(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _diag_now_iso() -> str:
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


def _metadata_fingerprint(metadata: PromoMetadata) -> str:
    stable_payload = {
        "promo_id": metadata.promo_id,
        "period_id": metadata.period_id,
        "promo_title": metadata.promo_title,
        "promo_period_text": metadata.promo_period_text,
        "promo_start_at": metadata.promo_start_at,
        "promo_end_at": metadata.promo_end_at,
        "period_parse_confidence": metadata.period_parse_confidence,
        "temporal_classification": metadata.temporal_classification,
        "promo_status": metadata.promo_status,
        "promo_status_text": metadata.promo_status_text,
        "eligible_count": metadata.eligible_count,
        "participating_count": metadata.participating_count,
        "excluded_count": metadata.excluded_count,
        "source_tab": metadata.source_tab,
        "source_filter_code": metadata.source_filter_code,
        "export_kind": metadata.export_kind,
        "ui_status": metadata.ui_status,
        "ui_status_confidence": metadata.ui_status_confidence,
        "ui_status_raw_labels": metadata.ui_status_raw_labels,
        "download_action_state": metadata.download_action_state,
        "download_action_evidence": metadata.download_action_evidence,
        "status_evidence_sources": metadata.status_evidence_sources,
        "ui_loaded_success": metadata.ui_loaded_success,
        "campaign_identity_match": metadata.campaign_identity_match,
        "collector_ui_schema_version": metadata.collector_ui_schema_version,
        "timeline_status": metadata.timeline_status,
        "timeline_status_confidence": metadata.timeline_status_confidence,
        "timeline_status_raw_labels": metadata.timeline_status_raw_labels,
        "timeline_evidence_sources": metadata.timeline_evidence_sources,
        "timeline_period_text": metadata.timeline_period_text,
        "timeline_goods_count": metadata.timeline_goods_count,
        "timeline_autoaction_marker": metadata.timeline_autoaction_marker,
        "timeline_classification_decision": metadata.timeline_classification_decision,
        "drawer_opened": metadata.drawer_opened,
        "drawer_open_reason": metadata.drawer_open_reason,
        "drawer_skip_reason": metadata.drawer_skip_reason,
        "timeline_classifier_schema_version": metadata.timeline_classifier_schema_version,
        "manifest_schema_version": metadata.manifest_schema_version,
        "manifest_source": metadata.manifest_source,
        "manifest_campaign_id": metadata.manifest_campaign_id,
        "manifest_promo_id": metadata.manifest_promo_id,
        "manifest_title": metadata.manifest_title,
        "manifest_period_text": metadata.manifest_period_text,
        "manifest_status": metadata.manifest_status,
        "manifest_status_confidence": metadata.manifest_status_confidence,
        "manifest_downloadability": metadata.manifest_downloadability,
        "manifest_downloadability_confidence": metadata.manifest_downloadability_confidence,
        "manifest_match_confidence": metadata.manifest_match_confidence,
        "manifest_decision": metadata.manifest_decision,
        "manifest_evidence_sources": metadata.manifest_evidence_sources,
        "manifest_drawer_skip_reason": metadata.manifest_drawer_skip_reason,
        "manifest_drawer_required_reason": metadata.manifest_drawer_required_reason,
        "manifest_participation_status": metadata.manifest_participation_status,
    }
    raw = json.dumps(stable_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _archive_key(metadata: PromoMetadata) -> str:
    promo_part = str(metadata.promo_id) if metadata.promo_id is not None else "pending"
    period_part = str(metadata.period_id) if metadata.period_id is not None else "pending"
    return f"{promo_part}__{period_part}__{_slugify(metadata.promo_title)}"


def _slugify(value: str) -> str:
    normalized = re.sub(r"[^\w]+", "-", str(value or "").lower(), flags=re.UNICODE)
    normalized = normalized.strip("-")
    normalized = re.sub(r"-{2,}", "-", normalized)
    return normalized or "pending"


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalized_path(path: Path) -> str:
    try:
        return str(path.resolve(strict=False))
    except OSError:
        return str(path)


def _normalize_optional_text(value: object) -> str | None:
    text = str(value or "").strip()
    return text or None
