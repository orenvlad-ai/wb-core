"""Durable WB publication worker with mandatory readback reconciliation."""

from __future__ import annotations

from typing import Any, Mapping

from packages.adapters.wb_autoanswers import (
    WbAnswerWritePort,
    WbAutoanswersHttpError,
    WbAutoanswersTransportError,
)
from packages.application import wb_autoanswers_followups as followups
from packages.application.wb_autoanswers_runtime import AutoanswersRepository, AutoanswersRuntimeError


def _readback_answer(detail: Mapping[str, Any] | None) -> str | None:
    if not detail:
        return None
    answer = detail.get("answer")
    if isinstance(answer, Mapping):
        return str(answer.get("text") or "") or None
    return str(answer or "") or None


class AutoanswersPublicationWorker:
    def __init__(
        self,
        *,
        repository: AutoanswersRepository,
        transport: WbAnswerWritePort,
        worker_id: str,
    ) -> None:
        self.repository = repository
        self.transport = transport
        self.worker_id = worker_id

    def run_once(self) -> dict[str, Any] | None:
        claimed = self.repository.claim_publication_job(worker_id=self.worker_id)
        if claimed is None:
            return None
        key = str(claimed["publication_key"])
        if claimed["action"] == "readback":
            return self.readback(claimed)

        if claimed.get("parent_feedback_id"):
            try:
                followups.refresh_parents(self.repository, self.transport, feedback_id=claimed["feedback_id"],
                                          parent_id=claimed["parent_feedback_id"])
            except (followups.FollowupError, WbAutoanswersHttpError, WbAutoanswersTransportError) as exc:
                code = exc.code if isinstance(exc, followups.FollowupError) else followups.MISSING
                return self.repository.record_publication_preflight_failure(
                    key, worker_id=self.worker_id, error_code=code,
                    retry_after_seconds=(getattr(exc, "retry_after_seconds", None) or 120) if code == followups.MISSING else None,
                )

        # The local unanswered observation can be old (or an operator can have
        # answered since sync). Fail closed on a fresh official detail GET.
        try:
            detail = self.transport.fetch_detail(str(claimed["feedback_id"]))
        except (WbAutoanswersHttpError, WbAutoanswersTransportError) as exc:
            retryable = not isinstance(exc, WbAutoanswersHttpError) or exc.status_code == 429 or exc.status_code >= 500
            return self.repository.record_publication_preflight_failure(
                key, worker_id=self.worker_id,
                error_code=f"wb_preflight_http_{exc.status_code}" if isinstance(exc, WbAutoanswersHttpError) else "wb_preflight_transport",
                retry_after_seconds=(getattr(exc, "retry_after_seconds", None) or 60) if retryable else None,
            )
        if detail is None:
            return self.repository.record_publication_preflight_failure(
                key, worker_id=self.worker_id, error_code="wb_preflight_detail_missing", retry_after_seconds=60,
            )
        if str(detail.get("id") or "") != str(claimed["feedback_id"]):
            return self.repository.record_publication_preflight_failure(
                key, worker_id=self.worker_id, error_code="wb_preflight_identity_mismatch",
            )
        observed = self.repository.upsert_feedback(detail, source_stream="publication_preflight", run_kind="detail_readback")
        reason = (
            "external_answer_present" if observed["has_external_answer"] or observed["officially_processed_without_answer"]
            else "stale_content_version" if observed["content_version_hash"] != str(claimed["content_version_hash"])
            else None
        )
        if reason:
            return self.repository.record_publication_preflight_failure(key, worker_id=self.worker_id, error_code=reason)

        if detail.get("childFeedbackId"):
            return self.repository.record_publication_preflight_failure(
                key, worker_id=self.worker_id, error_code=followups.SUPERSEDED,
            )
        # begin_publication_write is the last durable OFF/invariant gate.  From
        # this point any transport exception is ambiguous and can only read back.
        try:
            attempt = self.repository.begin_publication_write(key, worker_id=self.worker_id)
        except AutoanswersRuntimeError as exc:
            if exc.code not in {followups.SUPERSEDED, followups.STALE, followups.INVALID, followups.MISSING}:
                raise
            return self.repository.record_publication_preflight_failure(key, worker_id=self.worker_id, error_code=exc.code)
        try:
            status = self.transport.create_answer(
                feedback_id=str(attempt["feedback_id"]), text=str(attempt["exact_reply"])
            )
            outcome = "http_response"
        except WbAutoanswersHttpError as exc:
            status = exc.status_code
            outcome = "http_error_ambiguous"
        except WbAutoanswersTransportError:
            status = None
            outcome = "transport_ambiguous"
        self.repository.record_publication_transport(
            key,
            attempt_id=str(attempt["attempt_id"]),
            outcome=outcome,
            http_status=status,
            worker_id=self.worker_id,
        )
        return {"publication_key": key, "state": "publish_pending_readback", "write_attempted": True}

    def readback(self, claimed: Mapping[str, Any]) -> dict[str, Any]:
        key = str(claimed["publication_key"])
        try:
            detail = self.transport.fetch_detail(str(claimed["feedback_id"]))
        except WbAutoanswersHttpError as exc:
            if exc.status_code == 429 or exc.status_code >= 500:
                return self.repository.record_publication_readback_retry(
                    key,
                    error_code=f"wb_readback_http_{exc.status_code}",
                    retry_after_seconds=max(300, exc.retry_after_seconds or 0),
                    worker_id=self.worker_id, lease_until=claimed["lease_until"],
                )
            stored = self.repository.record_publication_readback(
                key, answer_text=None, worker_id=self.worker_id, lease_until=claimed["lease_until"],
                failure_code=f"wb_readback_http_{exc.status_code}",
            )
            return {"publication_key": key, "state": stored["state"], "write_attempted": False}
        except WbAutoanswersTransportError:
            return self.repository.record_publication_readback_retry(
                key,
                error_code="wb_readback_transport",
                retry_after_seconds=300,
                worker_id=self.worker_id, lease_until=claimed["lease_until"],
            )
        failure = None
        if detail and str(detail.get("id") or "") != str(claimed["feedback_id"]):
            failure = "wb_readback_identity_mismatch"
        elif detail and detail.get("state") == "wbRu" and not _readback_answer(detail):
            failure = "wb_processed_without_answer"
        stored = self.repository.record_publication_readback(
            key,
            answer_text=None if failure else _readback_answer(detail),
            wb_detail=None if failure == "wb_readback_identity_mismatch" else detail,
            failure_code=failure,
            worker_id=self.worker_id, lease_until=claimed["lease_until"],
        )
        return {"publication_key": key, "state": stored["state"], "write_attempted": False}
