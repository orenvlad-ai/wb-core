"""Durable processing worker that invokes the frozen Node pipeline."""

from __future__ import annotations

from typing import Any

from packages.adapters.wb_autoanswers import WbFeedbackReadPort, WbAutoanswersHttpError, WbAutoanswersTransportError
from packages.application import wb_autoanswers_followups as followups
from packages.application.wb_autoanswers_failures import (
    provider_cost_uncertain, transient_provider_failure,
)

from packages.application.wb_autoanswers_media import AutoanswersMediaProcessor
from packages.application.wb_autoanswers_node_bridge import (
    NodeAutoanswersBridge,
    NodeBoundaryError,
    build_frozen_raw_input,
    is_unspecified_missing_kit_input,
)
from packages.application.wb_autoanswers_runtime import OWNER_REVIEW_ERRORS, AutoanswersRepository, AutoanswersRuntimeError
from packages.contracts.wb_autoanswers import (
    PROCESSING_KIND_INSTALLATION_RETURN,
    PROCESSING_KIND_RATING_ONLY_TEMPLATE,
    PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE,
)


class AutoanswersProcessingWorker:
    def __init__(
        self,
        *,
        repository: AutoanswersRepository,
        bridge: NodeAutoanswersBridge,
        media_processor: AutoanswersMediaProcessor,
        worker_id: str,
        draft_reader: WbFeedbackReadPort | None = None,
    ) -> None:
        self.draft_reader = draft_reader
        self.repository = repository
        self.bridge = bridge
        self.media_processor = media_processor
        self.worker_id = worker_id

    def run_once(
        self,
        *,
        execution_mode: str = "live",
        fixture_scenario: str | None = None,
    ) -> dict[str, Any] | None:
        claimed = self.repository.claim_processing_job(worker_id=self.worker_id)
        if claimed is None:
            return None
        key = str(claimed["processing_key"])
        local_clarification = False
        try:
            # Recheck the exact enable/policy epoch for every processing kind,
            # including the zero-cost deterministic path.  A claim made before
            # an OFF/downgrade transition must not complete under stale policy.
            self.repository.assert_processing_execution_allowed(key)
            history, history_sha = {}, None
            parent_id = claimed.get("parent_feedback_id")
            if parent_id:
                try:
                    if self.draft_reader:
                        followups.refresh_parents(self.repository, self.draft_reader,
                                                  feedback_id=claimed["feedback_id"], parent_id=parent_id)
                    history, history_sha = self.repository.followup_history(claimed["feedback_id"])
                    if not history_sha:
                        raise followups.FollowupError(followups.STALE)
                except (followups.FollowupError, WbAutoanswersHttpError, WbAutoanswersTransportError) as exc:
                    code = exc.code if isinstance(exc, followups.FollowupError) else followups.MISSING
                    if code == followups.MISSING and claimed["attempts"] < 3:
                        self.repository.record_processing_retry(
                            key, error_code=code, worker_id=self.worker_id,
                            retry_after_seconds=getattr(exc, "retry_after_seconds", None) or 120,
                        )
                        return {"processing_key": key, "state": "retryable_error", "error_code": code, "model_calls": 0}
                    self.repository.record_processing_terminal(key, error_code=code, worker_id=self.worker_id)
                    return {"processing_key": key, "state": "terminal_error", "error_code": code, "model_calls": 0}
            if str(claimed.get("processing_kind") or "") == PROCESSING_KIND_RATING_ONLY_TEMPLATE:
                stored = self.repository.complete_rating_only_template(key, worker_id=self.worker_id, history_sha256=history_sha)
                return {
                    "processing_key": key,
                    "state": stored["state"],
                    "route": stored["final_route"],
                    "cost_usd": 0.0,
                    "model_calls": 0,
                    "processing_kind": PROCESSING_KIND_RATING_ONLY_TEMPLATE,
                }
            if str(claimed.get("processing_kind") or "") in {PROCESSING_KIND_SAFE_PUBLIC_TEMPLATE, PROCESSING_KIND_INSTALLATION_RETURN}:
                stored = self.repository.complete_safe_public_template(
                    key,
                    worker_id=self.worker_id,
                )
                return {
                    "processing_key": key,
                    "state": stored["state"],
                    "route": stored["final_route"],
                    "cost_usd": 0.0,
                    "model_calls": 0,
                    "processing_kind": claimed["processing_kind"],
                }
            media = self.media_processor.process(
                feedback_id=str(claimed["feedback_id"]),
                content_version=int(claimed["content_version"]),
            )
            if bool(media.get("media_uncertain")):
                stored = self.repository.complete_media_uncertainty(
                    key,
                    uncertainty=media.get("uncertainty") or [],
                    worker_id=self.worker_id,
                )
                return {
                    "processing_key": key,
                    "state": stored["state"],
                    "regeneration_required": True,
                    "model_calls": 0,
                }
            self.repository.assert_processing_execution_allowed(key)
            detail = self.repository.get_feedback(str(claimed["feedback_id"]))
            if detail is None:
                raise AutoanswersRuntimeError("feedback not found", code="feedback_not_found")
            raw_input = build_frozen_raw_input(detail, processing_key=key, history=history)
            local_clarification = is_unspecified_missing_kit_input(raw_input)
            if not local_clarification:
                if claimed.get("requires_draft_approval"):
                    # A budget pause may outlast the snapshot approved by the
                    # operator. Check this exact WB review again after media.
                    try:
                        current = self.draft_reader.fetch_detail(str(claimed["feedback_id"])) if self.draft_reader else None
                    except Exception:
                        current = None
                    try:
                        self.repository.mark_provider_call_started(key, worker_id=self.worker_id, draft_wb_detail=current)
                    except AutoanswersRuntimeError as exc:
                        if exc.code != "DRAFT_WB_RECHECK_REQUIRED":
                            raise
                        self.repository.record_processing_terminal(key, error_code=exc.code, worker_id=self.worker_id)
                        return {"processing_key": key, "state": "needs_review", "error_code": exc.code, "model_calls": 0}
                else:
                    self.repository.mark_provider_call_started(key, worker_id=self.worker_id)
            node = self.bridge.run(
                processing_key=key,
                raw_input=raw_input,
                execution_mode=execution_mode,
                fixture_scenario=fixture_scenario,
                reservation_usd=claimed.get("role_budget_usd"),
            )
            self.repository.append_node_audit(key, node.get("audit") or [])
            pipeline = node["pipeline"]
            result = pipeline["result"]
            if result.get("publication_action") == "skip":
                stored = self.repository.complete_skip(
                    key,
                    reason=str(result.get("skip_reason") or "prefilter_skip"),
                    worker_id=self.worker_id,
                )
                return {"processing_key": key, "state": stored["state"], "model_calls": 0}
            actual_cost = pipeline.get("estimated_cost_usd") or 0
            self.repository.settle_budget(key, actual_cost_usd=actual_cost,
                                          provider_call_succeeded=not local_clarification)
            if not local_clarification:
                self.repository.record_provider_success()
            pipeline_result = dict(result)
            if (node.get("verified") or {}).get("execution"):
                pipeline_result["execution"] = dict(node["verified"]["execution"])
            if node.get("boundary_adapter"):
                pipeline_result["server_boundary_adapter"] = dict(
                    node["boundary_adapter"]
                )
            stored = self.repository.complete_generation(
                key,
                result={
                    "final_route": result.get("route"),
                    "final_reply": result.get("final_reply"),
                    "case_code": result.get("case_code"),
                    "followup_history_sha256": history_sha,
                    "pipeline_result": pipeline_result,
                    "usage": pipeline.get("usage") or {},
                    "hard_gates_passed": True,
                    "fallback_used": result.get("outcome") == "fallback",
                    "media_uncertain": bool(media.get("media_uncertain")),
                    "node_contract_valid": True,
                },
                worker_id=self.worker_id,
            )
            return {
                "processing_key": key,
                "state": stored["state"],
                "route": stored["final_route"],
                "cost_usd": float(actual_cost),
                "model_calls": int(pipeline.get("model_calls_this_run") or 0),
            }
        except NodeBoundaryError as exc:
            if local_clarification:
                # A local Node failure cannot establish provider spend, quota
                # health or a shared provider cooldown.
                if exc.retryable:
                    self.repository.record_processing_retry(key, error_code=exc.code,
                                                           retry_after_seconds=60, worker_id=self.worker_id)
                else:
                    self.repository.record_processing_terminal(key, error_code=exc.code, worker_id=self.worker_id)
                return {"processing_key": key, "state": "retryable_error" if exc.retryable else "terminal_error",
                        "error_code": exc.code, "model_calls": 0}
            if exc.partial_cost_usd > 0:
                self.repository.record_failed_processing_usage(
                    key,
                    actual_cost_usd=exc.partial_cost_usd,
                    usage=exc.partial_usage,
                    role_calls=exc.partial_role_calls,
                    error_code=exc.code,
                    worker_id=self.worker_id,
                )
            if exc.code in OWNER_REVIEW_ERRORS:
                self.repository.record_processing_terminal(
                    key, error_code=exc.code, worker_id=self.worker_id, diagnostics=exc.diagnostics,
                )
                return {"processing_key": key, "state": "needs_review", "error_code": exc.code,
                        "model_calls": exc.partial_role_calls, "cost_usd": exc.partial_cost_usd}
            if transient_provider_failure(exc.code):
                delay = self.repository.record_provider_failure(
                    error_code=exc.code, retry_after_seconds=exc.retry_after_seconds,
                )
                uncertain_cost = exc.provider_cost_uncertain or (
                    exc.partial_cost_usd <= 0 and provider_cost_uncertain(exc.code)
                )
                stored = self.repository.record_processing_boundary_failure(
                    key,
                    error_code=exc.code,
                    worker_id=self.worker_id,
                    diagnostics=exc.diagnostics,
                    max_attempts=2,
                    cost_uncertain=uncertain_cost,
                    retry_after_seconds=delay,
                )
                return {
                    "processing_key": key,
                    "state": stored["state"],
                    "error_code": stored["last_error_code"],
                    "bounded_retry": stored["state"] == "retryable_error",
                    "uncertainty_accounting": "conservative_upper_bound" if uncertain_cost else "confirmed_failure_usage_only",
                    "model_calls": 0,
                }
            if exc.retryable:
                self.repository.record_processing_retry(
                    key,
                    error_code=exc.code,
                    retry_after_seconds=60,
                    worker_id=self.worker_id,
                )
            else:
                self.repository.record_processing_terminal(key, error_code=exc.code, worker_id=self.worker_id)
            raise
        except AutoanswersRuntimeError as exc:
            if exc.code in {
                "master_switch_off",
                "emergency_force_off",
                "enable_epoch_stale",
                "policy_epoch_stale",
                "manual_pause",
            }:
                self.repository.record_processing_retry(
                    key,
                    error_code=exc.code,
                    retry_after_seconds=60,
                    worker_id=self.worker_id,
                )
            else:
                if exc.code in {"reservation_missing", "stale_content_version"}:
                    recovered = self.repository.recover_completed_node_result(
                        key,
                        actor_id=self.worker_id,
                    )
                    if recovered is not None:
                        return {
                            "processing_key": key,
                            "state": recovered["state"],
                            "route": recovered["final_route"],
                            "cost_usd": float(recovered.get("actual_cost_usd") or 0),
                            "model_calls": 0,
                            "recovered_from_audit": True,
                        }
                    try:
                        queued = self.repository.schedule_safe_public_recovery(
                            key,
                            error_code=exc.code,
                            actor_id=self.worker_id,
                        )
                    except AutoanswersRuntimeError:
                        # A content version can become stale between claim and
                        # recovery.  Never convert that obsolete version into a
                        # current public answer, and do not mask the original
                        # processing boundary with a second recovery exception.
                        self.repository.record_processing_terminal(
                            key,
                            error_code=exc.code,
                            worker_id=self.worker_id,
                        )
                        raise exc
                    return {
                        "processing_key": key,
                        "state": queued["state"],
                        "error_code": exc.code,
                        "safe_public_recovery": True,
                        "model_calls": 0,
                    }
                self.repository.record_processing_terminal(key, error_code=exc.code, worker_id=self.worker_id)
            raise
