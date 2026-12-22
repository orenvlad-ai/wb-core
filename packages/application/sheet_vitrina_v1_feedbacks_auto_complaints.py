"""Runtime schedules for automatic guarded feedback complaint runs."""

from __future__ import annotations

from packages.application.business_data_procedure_admission import admitted_thread

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import threading
import time
from typing import Any, Callable, Mapping
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apps.seller_portal_automation_guard import (
    SellerPortalAutomationBusy,
    busy_response_payload,
    seller_portal_automation_lock,
    seller_portal_storage_state_path,
    validate_storage_state_path_for_runtime,
)
from packages.application.sheet_vitrina_v1_feedbacks import MAX_WINDOW_DAYS, SheetVitrinaV1FeedbacksBlock, read_complaint_window
from packages.application.sheet_vitrina_v1_feedbacks_ai import AUTO_BATCH_SIZE, SheetVitrinaV1FeedbacksAiBlock
from packages.adapters.wb_feedbacks_media import MediaUnavailable, load_images
from packages.application import operator_feedback_complaint_schedules as operator_schedules
from packages.application import feedback_complaints_dispatch as dispatch
from packages.application import feedback_complaints_policy as policy
from packages.application import operator_complaint_runs as operator_runs
from packages.application.sheet_vitrina_v1_feedbacks_complaints import (
    SUBMIT_JOB_MAX_SUBMIT_HARD_CAP,
    SheetVitrinaV1FeedbacksComplaintsBlock,
)
from packages.business_time import CANONICAL_BUSINESS_TIMEZONE_NAME


CONTRACT_NAME = "sheet_vitrina_v1_feedbacks_auto_complaints"
CONTRACT_VERSION = "v1"
SCHEDULES_CONTRACT_NAME = "sheet_vitrina_v1_feedbacks_auto_complaints_schedules"
RUNS_CONTRACT_NAME = "sheet_vitrina_v1_feedbacks_auto_complaints_runs"
RUN_CONTRACT_NAME = "sheet_vitrina_v1_feedbacks_auto_complaints_run"
TICK_CONTRACT_NAME = "sheet_vitrina_v1_feedbacks_auto_complaints_tick"
DEFAULT_STATE_FILENAME = "sheet_vitrina_v1_feedbacks_auto_complaints.json"
DEFAULT_REPORT_DIRNAME = "feedbacks_auto_complaints"
DEFAULT_TIMEZONE = CANONICAL_BUSINESS_TIMEZONE_NAME
DEFAULT_LOCAL_TIME = "12:00"
DEFAULT_FIRST_LOOKBACK_HOURS = 24
DEFAULT_OVERLAP_HOURS = 24
DEFAULT_HARD_CAP_PER_RUN = min(SUBMIT_JOB_MAX_SUBMIT_HARD_CAP, 10)
ACTIVE_RUN_STATUSES = {"queued", "running"}
SUCCESS_RUN_STATUSES = {"completed", "no_new_feedbacks", "no_low_rating_feedbacks", "no_ai_candidates", "hard_cap_reached"}
NON_RETRYABLE_ATTEMPT_ACTIONS = {"submitted_confirmed"}
RETRYABLE_ATTEMPT_ACTIONS = {"submit_unconfirmed", "safety_rejected", "error"}
CONFIRMED_JOURNAL_STATUSES = {"waiting_response", "satisfied", "rejected"}
FINAL_JOURNAL_STATUSES = {"satisfied", "rejected"}
UNCONFIRMED_JOURNAL_STATUS = "journal_unconfirmed_requires_probe"
SCHEDULE_RUNTIME_FIELDS = {
    "created_at",
    "enabled_since_at",
    "last_run_at",
    "last_success_at",
    "last_due_at",
    "last_status",
    "last_run_id",
    "last_stats",
}


class SheetVitrinaV1FeedbacksAutoComplaintsError(RuntimeError):
    def __init__(self, message: str, *, http_status: int = 500, reason: str = "", status: str = "") -> None:
        self.http_status = http_status
        self.reason = reason
        self.status = status or reason
        super().__init__(message)


class JsonFileFeedbacksAutoComplaintsStore:
    def __init__(self, runtime_dir: Path, *, now_factory: Callable[[], datetime] | None = None, recover_interrupted: bool = True) -> None:
        self.runtime_dir = runtime_dir
        self.path = runtime_dir.resolve() / DEFAULT_STATE_FILENAME
        self.report_root = runtime_dir.resolve() / DEFAULT_REPORT_DIRNAME
        self.now_factory = now_factory or (lambda: datetime.now(timezone.utc))
        self._lock = operator_schedules.NativePromptLock(self.path)
        if recover_interrupted:
            self._mark_interrupted_runs()

    def read(self) -> dict[str, Any]:
        # Writers replace atomically; a current GET needs no file lock creation.
        with self._lock.thread:
            return self._read_unlocked()

    def save_schedules(self, schedules: list[Mapping[str, Any]], *, operator_command: Mapping[str, Any] | None = None) -> dict[str, Any]:
        now = _iso_now(self.now_factory)
        with self._lock:
            payload = self._read_unlocked()
            previous = dict(payload)
            if operator_command:
                existing = operator_schedules.retained(previous, operator_command)
                if existing:
                    return {'replayed':True,'acceptance':operator_schedules.public(existing)}
                if operator_schedules.revision(previous) != operator_command['request']['expected_source_revision']:
                    raise operator_schedules.SourceRejected('complaint_schedules_revision_stale')
                if 'disable_schedule_id' in operator_command['request']:
                    target = operator_command['request']['disable_schedule_id']
                    if not any(item['id']==target for item in payload['schedules']):
                        raise operator_schedules.SourceRejected('complaint_schedules_target_missing')
                    schedules = [dict(item,enabled=False) if item['id']==target else item for item in payload['schedules']]
            existing_by_id = {
                str(item.get("id") or ""): item
                for item in payload.get("schedules", [])
                if isinstance(item, Mapping) and str(item.get("id") or "")
            }
            normalized = [
                _normalize_schedule(
                    _merge_schedule_for_save(item, existing_by_id.get(str(item.get("id") or "").strip()), now=now),
                    now=now,
                    now_factory=self.now_factory,
                )
                for item in schedules
            ]
            ids = [str(item["id"]) for item in normalized]
            if len(ids) != len(set(ids)):
                raise ValueError("schedule ids must be unique")
            payload["schedules"] = normalized
            payload = operator_schedules.prepare(previous,payload,operator_command,accepted_at=now)
            self._write_unlocked(payload)
            if operator_command:
                return {'replayed':False,'acceptance':operator_schedules.public(operator_schedules.retained(payload,operator_command))}
            return self._read_unlocked()

    def add_run(self, run: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            payload = self._read_unlocked()
            normalized = _normalize_run(run)
            payload.setdefault("runs", []).append(normalized)
            self._write_unlocked(payload)
            return normalized

    def update_run(self, run_id: str, patch: Mapping[str, Any]) -> dict[str, Any]:
        normalized_run_id = str(run_id or "").strip()
        with self._lock:
            payload = self._read_unlocked()
            runs = payload.setdefault("runs", [])
            for index, run in enumerate(runs):
                if str(run.get("run_id") or "") != normalized_run_id:
                    continue
                if run.get(operator_runs.META):
                    operator_runs.validate(run)
                    if operator_runs.terminal_valid(run):return run
                    if operator_runs.META in patch or 'operator_native_terminal' in patch:
                        raise ValueError('complaint_run_immutable_proof')
                    if patch.get('status')=='running' and run['status']!='queued':return run
                patch_payload = dict(patch)
                if "events" in patch_payload:
                    existing_events = run.get("events") if isinstance(run.get("events"), list) else []
                    patch_events = patch_payload.get("events") if isinstance(patch_payload.get("events"), list) else []
                    patch_payload["events"] = [*existing_events, *patch_events]
                merged = _normalize_run({**dict(run), **patch_payload})
                report_run=merged
                runs[index] = merged
                self._write_unlocked(payload)
                self._write_run_report(report_run)
                return merged
        raise SheetVitrinaV1FeedbacksAutoComplaintsError(f"auto complaint run not found: {normalized_run_id}", http_status=404)

    def finalize_operator_run(self, result):
        """Native worker owner seals only its exact persisted terminal afterimage.

        The existing full report must already be retained. No current schedule,
        foreign job or generic update_run terminal flag proves completion.
        """
        with self._lock:
            payload=self._read_unlocked()
            for index,current in enumerate(payload['runs']):
                if current['run_id']!=result['run_id']:continue
                operator_runs.validate(current)
                if operator_runs.terminal_valid(current):return current
                if operator_runs.digest(current)!=operator_runs.digest(result):return current
                if current['status'] in ACTIVE_RUN_STATUSES or not current['finished_at']:return current
                sealed=operator_runs.finish(current)
                if not operator_runs.retained_terminal_valid(sealed,self.runtime_dir):return current
                payload['runs'][index]=sealed;self._write_unlocked(payload);return sealed
            raise ValueError('complaint_run_native_owner_afterimage_missing')

    def update_schedule_after_run(self, schedule_id: str, run: Mapping[str, Any]) -> None:
        normalized_schedule_id = str(schedule_id or "").strip()
        if not normalized_schedule_id:
            return
        with self._lock:
            payload = self._read_unlocked()
            schedules = payload.setdefault("schedules", [])
            for index, schedule in enumerate(schedules):
                if str(schedule.get("id") or "") != normalized_schedule_id:
                    continue
                status = str(run.get("status") or "")
                next_run_at = _next_run_at(schedule, self.now_factory())
                patch = {
                    "last_run_at": _safe_text(run.get("finished_at") or run.get("started_at") or run.get("created_at"), 80),
                    "last_due_at": _safe_text(run.get("due_at"), 80),
                    "next_run_at": next_run_at,
                    "last_status": status,
                    "last_run_id": _safe_text(run.get("run_id"), 160),
                    "last_stats": _run_stats(run),
                }
                if status in SUCCESS_RUN_STATUSES:
                    patch["last_success_at"] = _safe_text(run.get("window_to"), 80)
                schedules[index] = _normalize_schedule({**dict(schedule), **patch}, now=_iso_now(self.now_factory), now_factory=self.now_factory)
                self._write_unlocked(payload)
                return

    def get_run(self, run_id: str) -> dict[str, Any]:
        normalized_run_id = str(run_id or "").strip()
        if not normalized_run_id:
            raise ValueError("run_id query parameter is required")
        payload = self.read()
        for run in payload.get("runs", []):
            if isinstance(run, Mapping) and str(run.get("run_id") or "") == normalized_run_id:
                return _normalize_run(run)
        raise SheetVitrinaV1FeedbacksAutoComplaintsError(f"auto complaint run not found: {normalized_run_id}", http_status=404)

    def active_run(self) -> dict[str, Any] | None:
        payload = self.read()
        active = [
            _normalize_run(run)
            for run in payload.get("runs", [])
            if isinstance(run, Mapping) and str(run.get("status") or "") in ACTIVE_RUN_STATUSES
        ]
        if not active:
            return None
        return max(active, key=lambda item: (str(item.get("started_at") or ""), str(item.get("created_at") or "")))

    def non_retryable_attempt_feedback_ids(self) -> set[str]:
        return self._attempt_feedback_ids(NON_RETRYABLE_ATTEMPT_ACTIONS)

    def retryable_attempt_feedback_ids(self) -> set[str]:
        return self._attempt_feedback_ids(RETRYABLE_ATTEMPT_ACTIONS)

    def _attempt_feedback_ids(self, actions: set[str]) -> set[str]:
        payload = self.read()
        ids: set[str] = set()
        for run in payload.get("runs", []):
            if not isinstance(run, Mapping):
                continue
            attempts = run.get("attempts") if isinstance(run.get("attempts"), list) else []
            for attempt in attempts:
                if not isinstance(attempt, Mapping):
                    continue
                action = str(attempt.get("action") or "")
                feedback_id = str(attempt.get("feedback_id") or "").strip()
                if feedback_id and action in actions:
                    ids.add(feedback_id)
        return ids

    def _mark_interrupted_runs(self) -> None:
        if dispatch.execution_mode(self.runtime_dir) != 'legacy':return
        with self._lock:
            payload = self._read_unlocked()
            changed = False
            now = _iso_now(self.now_factory)
            for index, run in enumerate(payload.get("runs", [])):
                if not isinstance(run, Mapping) or str(run.get("status") or "") not in ACTIVE_RUN_STATUSES:
                    continue
                interrupted=_normalize_run({**dict(run),"status":"error",
                    "blocker_reason":"runtime service restarted before auto complaints run finished","finished_at":now})
                # This is a terminal failure, never evidence of provider success.
                payload["runs"][index]=operator_runs.finish(interrupted) if run.get(operator_runs.META) else interrupted
                changed = True
            if changed:
                self._write_unlocked(payload)

    def _read_unlocked(self) -> dict[str, Any]:
        if not self.path.exists():
            return {
                "contract_name": CONTRACT_NAME,
                "contract_version": CONTRACT_VERSION,
                "schedules": [],
                "runs": [],
            }
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SheetVitrinaV1FeedbacksAutoComplaintsError("auto complaints state is not readable") from exc
        if not isinstance(payload, dict):
            raise SheetVitrinaV1FeedbacksAutoComplaintsError("auto complaints state has invalid shape")
        now = _iso_now(self.now_factory)
        schedules = payload.get("schedules") if isinstance(payload.get("schedules"), list) else []
        runs = payload.get("runs") if isinstance(payload.get("runs"), list) else []
        return {
            "contract_name": CONTRACT_NAME,
            "contract_version": CONTRACT_VERSION,
            "updated_at": _safe_text(payload.get("updated_at"), 80),
            "schedules": [_normalize_schedule(item, now=now, now_factory=self.now_factory) for item in schedules if isinstance(item, Mapping)],
            "runs": operator_runs.retain([_normalize_run(item) for item in runs if isinstance(item, Mapping)]),
            operator_schedules.LEDGER: payload.get(operator_schedules.LEDGER,[]),
            operator_schedules.GENERATION: payload.get(operator_schedules.GENERATION,'legacy'),
        }

    def _write_unlocked(self, payload: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        now = _iso_now(self.now_factory)
        schedules = [
            _normalize_schedule(item, now=now, now_factory=self.now_factory)
            for item in payload.get("schedules", [])
            if isinstance(item, Mapping)
        ]
        runs = operator_runs.retain([_normalize_run(item) for item in payload.get("runs", []) if isinstance(item, Mapping)])
        normalized = {
            "contract_name": CONTRACT_NAME,
            "contract_version": CONTRACT_VERSION,
            "updated_at": now,
            "schedules": schedules,
            "runs": runs,
            operator_schedules.LEDGER: payload.get(operator_schedules.LEDGER,[]),
            operator_schedules.GENERATION: payload.get(operator_schedules.GENERATION,'legacy'),
        }
        operator_schedules.atomic_write(self.path,normalized)

    def _write_run_report(self, run: Mapping[str, Any]) -> None:
        run_id = str(run.get("run_id") or "").strip()
        if not run_id:
            return
        run_dir = self.report_root / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        json_path = run_dir / "sheet_vitrina_v1_feedbacks_auto_complaints_run.json"
        md_path = run_dir / "sheet_vitrina_v1_feedbacks_auto_complaints_run.md"
        if run.get(operator_runs.META):operator_schedules.atomic_write(json_path,_normalize_run(run))
        else:json_path.write_text(json.dumps(_normalize_run(run), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        md_path.write_text(_render_run_markdown(run), encoding="utf-8")


class SheetVitrinaV1FeedbacksAutoComplaintsBlock:
    def __init__(
        self,
        *,
        runtime_dir: Path,
        feedbacks_block: SheetVitrinaV1FeedbacksBlock,
        feedbacks_ai_block: SheetVitrinaV1FeedbacksAiBlock,
        complaints_block: SheetVitrinaV1FeedbacksComplaintsBlock,
        store: JsonFileFeedbacksAutoComplaintsStore | None = None,
        now_factory: Callable[[], datetime] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.runtime_dir = runtime_dir
        self.feedbacks_block = feedbacks_block
        self.feedbacks_ai_block = feedbacks_ai_block
        self.complaints_block = complaints_block
        self.now_factory = now_factory or (lambda: datetime.now(timezone.utc))
        self.store = store or JsonFileFeedbacksAutoComplaintsStore(runtime_dir, now_factory=self.now_factory)
        self.sleep_fn = sleep_fn or time.sleep

    def recover_dispatch(self):
        if not dispatch.isolated(self.runtime_dir):return
        dispatch.register(self.runtime_dir, "automatic", self._run_and_persist)
        for run in self.store.read().get("runs", []):
            if run.get("status") in ACTIVE_RUN_STATUSES:
                schedule = run.get("dispatch_schedule") or (run.get(operator_runs.META) or {}).get("schedule")
                if not schedule:
                    schedule = next((item for item in self.store.read()["schedules"] if item["id"] == run.get("schedule_id")), None)
                if schedule:
                    dispatch.ComplaintDispatch(self.runtime_dir).import_accepted(run["run_id"], "automatic", dict(schedule), created_at=run.get("created_at"))

    def build_schedules(self) -> dict[str, Any]:
        payload = self.store.read()
        now = self.now_factory()
        journal_by_id = self._journal_by_feedback_id()
        schedules = [
            _public_schedule({**schedule, "next_run_at": schedule.get("next_run_at") or _next_run_at(schedule, now)})
            for schedule in payload.get("schedules", [])
        ]
        return {
            "contract_name": SCHEDULES_CONTRACT_NAME,
            "contract_version": CONTRACT_VERSION,
            "source_revision": operator_schedules.revision(payload),
            "meta": {
                "storage_path": str(self.store.path),
                "timezone_default": DEFAULT_TIMEZONE,
                "timezone_label_default": "Екатеринбург",
                "hard_cap_default": DEFAULT_HARD_CAP_PER_RUN,
                "generated_at": _iso_now(self.now_factory),
            },
            "schedules": schedules,
            "recent_runs": [
                _public_run(_reconcile_run_with_journal(operator_runs.retained_terminal(run,self.runtime_dir) or run, journal_by_id))
                for run in reversed(payload.get("runs", [])[-10:])
                if isinstance(run, Mapping)
            ],
        }

    def save_schedules(self, payload: Mapping[str, Any], *, operator_command: Mapping[str, Any] | None = None) -> dict[str, Any]:
        schedules = payload.get("schedules")
        if operator_command and 'disable_schedule_id' in operator_command['request']:
            schedules = []
        if not isinstance(schedules, list):
            raise ValueError("schedules must be a JSON array")
        result = self.store.save_schedules([item for item in schedules if isinstance(item, Mapping)],operator_command=operator_command)
        if operator_command:
            return {'contract_name':SCHEDULES_CONTRACT_NAME,'contract_version':CONTRACT_VERSION,**result}
        return self.build_schedules()

    def list_runs(self) -> dict[str, Any]:
        payload = self.store.read()
        journal_by_id = self._journal_by_feedback_id()
        return {
            "contract_name": RUNS_CONTRACT_NAME,
            "queue": dispatch.ComplaintDispatch(self.runtime_dir).status(),
            "contract_version": CONTRACT_VERSION,
            "runs": [
                _public_run(_reconcile_run_with_journal(operator_runs.retained_terminal(run,self.runtime_dir) or run, journal_by_id))
                for run in reversed(payload.get("runs", [])[-50:])
                if isinstance(run, Mapping)
            ],
        }

    def get_run(self, run_id: str) -> dict[str, Any]:
        journal_by_id = self._journal_by_feedback_id()
        run=self.store.get_run(run_id)
        return {
            "contract_name": RUN_CONTRACT_NAME,
            "contract_version": CONTRACT_VERSION,
            "run": _public_run(_reconcile_run_with_journal(operator_runs.retained_terminal(run,self.runtime_dir) or run, journal_by_id), details=True),
        }

    def run_now(self, payload: Mapping[str, Any] | None = None, *, operator_command=None) -> dict[str, Any]:
        payload = payload or {}
        if operator_command:
            bound_scope=operator_runs.RunScope(self.runtime_dir,operator_command.get('actor'),operator_command.get('account'),operator_command.get('account_scope'))
            if operator_runs.command(dict(payload),bound_scope)!=operator_command:raise operator_runs.NotSaved('complaint_run_identity_conflict')
            run=self._start_run({},trigger_source='manual',due_at=self.now_factory(),async_run=True,operator_command=operator_command)
            return operator_runs.public(run,self.runtime_dir)
        schedule_id = str(payload.get("schedule_id") or "").strip()
        schedule = self._schedule_by_id(schedule_id) if schedule_id else _normalize_schedule(
            {
                "id": "manual",
                "enabled": False,
                "local_time_hhmm": DEFAULT_LOCAL_TIME,
                "timezone": DEFAULT_TIMEZONE,
                "hard_cap_per_run": payload.get("hard_cap_per_run") or DEFAULT_HARD_CAP_PER_RUN,
            },
            now=_iso_now(self.now_factory),
            now_factory=self.now_factory,
        )
        max_submit_override = payload.get("max_submit")
        if max_submit_override is not None:
            schedule = _normalize_schedule({**schedule, "hard_cap_per_run": max_submit_override}, now=_iso_now(self.now_factory), now_factory=self.now_factory)
        if max_submit_override is not None or "hard_cap_per_run" in payload:
            schedule = dict(schedule, explicit_limit=schedule["hard_cap_per_run"])
        run = self._start_run(schedule, trigger_source="manual", due_at=self.now_factory(), async_run=True)
        try:
            current_run = self.store.get_run(str(run.get("run_id") or ""))
        except Exception:
            current_run = run
        schedules_payload = self.build_schedules()
        public_run = _public_run(_reconcile_run_with_journal(current_run, self._journal_by_feedback_id()))
        return {
            "contract_name": RUN_CONTRACT_NAME,
            "contract_version": CONTRACT_VERSION,
            "run_id": public_run.get("run_id") or "",
            "status": public_run.get("status") or "",
            "reason": public_run.get("blocker_reason") or "",
            "blocker_reason": public_run.get("blocker_reason") or "",
            "summary": _run_stats(public_run),
            "run": public_run,
            "schedules": schedules_payload.get("schedules", []),
            "recent_runs": schedules_payload.get("recent_runs", []),
        }

    def tick(self, payload: Mapping[str, Any] | None = None, *, async_run: bool = True) -> dict[str, Any]:
        del payload
        now = self.now_factory()
        active = self.store.active_run()
        if active is not None and not dispatch.isolated(self.runtime_dir):
            return {
                "contract_name": TICK_CONTRACT_NAME,
                "contract_version": CONTRACT_VERSION,
                "status": "already_running",
                "started_runs": [],
                "active_run": _public_run(_reconcile_run_with_journal(active, self._journal_by_feedback_id())),
            }
        due = self._due_schedules(now)
        if not due:
            return {
                "contract_name": TICK_CONTRACT_NAME,
                "contract_version": CONTRACT_VERSION,
                "status": "no_due_schedules",
                "started_runs": [],
                "checked_at": _iso_datetime(now),
            }
        started: list[dict[str, Any]] = []
        candidates = due if dispatch.isolated(self.runtime_dir) else due[:1]
        queue_full = False
        for schedule, due_at in candidates:
            try:
                started_run = self._start_run(schedule, trigger_source="scheduled", due_at=due_at, async_run=async_run)
            except ValueError as exc:
                if str(exc) != 'complaint_queue_capacity_exceeded':raise
                queue_full = True
                break
            started.append(_public_run(_reconcile_run_with_journal(started_run, self._journal_by_feedback_id())))
        # Status collection is independent of submissions. Use the existing
        # single-flight queue, including on days with no new eligible feedback.
        sync = {}
        if started and not queue_full and dispatch.isolated(self.runtime_dir) and any(
            record.get("complaint_status") == "waiting_response" for record in self.complaints_block.journal.list_records()
        ):
            try:
                sync = self.complaints_block.sync_status({"requested_by": "daily_complaint_check"})
            except ValueError as exc:
                if str(exc) != "complaint_queue_capacity_exceeded":
                    raise
                sync = {"status": "queue_full"}
        return {
            "contract_name": TICK_CONTRACT_NAME,
            "contract_version": CONTRACT_VERSION,
            "pending_check": sync.get("status") or "",
            "status": "queue_full" if queue_full else "started",
            "reason": "complaint_queue_capacity_exceeded" if queue_full else "",
            "started_runs": started,
            "due_count": len(due),
        }

    def run_due_schedules_sync(self) -> dict[str, Any]:
        return self.tick({}, async_run=False)

    def _start_run(
        self,
        schedule: Mapping[str, Any],
        *,
        trigger_source: str,
        due_at: datetime,
        async_run: bool,
        operator_command=None,
    ) -> dict[str, Any]:
        dispatch.require_send_owner(self.runtime_dir)
        with self.store._lock:
            source=self.store._read_unlocked()
            if dispatch.isolated(self.runtime_dir) and trigger_source == "scheduled":
                prior_due = next((item for item in source['runs'] if item.get('schedule_id')==schedule.get('id') and item.get('due_at')==_iso_datetime(due_at)), None)
                if prior_due:return prior_due
            if operator_command:
                prior=operator_runs.prior(source,operator_command)
                if prior:
                    if dispatch.isolated(self.runtime_dir) and prior.get('status') in ACTIVE_RUN_STATUSES:
                        prior_schedule=(prior.get(operator_runs.META) or {}).get('schedule') or prior.get('dispatch_schedule')
                        dispatch.ComplaintDispatch(self.runtime_dir).import_accepted(prior['run_id'], "automatic", dict(prior_schedule), created_at=prior.get("created_at"))
                    return prior
                if operator_schedules.revision(source)!=operator_command['request']['expected_source_revision']:
                    raise operator_runs.NotSaved('complaint_run_source_revision_stale')
                schedule=next((item for item in source['schedules'] if item['id']==operator_command['request']['schedule_id']),None)
                if schedule is None:raise operator_runs.NotSaved('complaint_run_schedule_missing')
            if not dispatch.isolated(self.runtime_dir):
                active=next((item for item in source['runs'] if item['status'] in ACTIVE_RUN_STATUSES),None)
                if active is not None:
                    if operator_command:raise operator_runs.NotSaved('complaint_run_native_busy')
                    return active
            if operator_command:operator_runs.reserve(source)
            now = _iso_now(self.now_factory)
            run_id = operator_runs.native_id(operator_command) if operator_command else _new_run_id(self.now_factory) + ("_" + uuid4().hex[:8] if dispatch.isolated(self.runtime_dir) else "")
            window = _compute_window(schedule, due_at)
            # Preserve the first window after a partial read, even without a
            # last_success_at, including across a missed daily invocation.
            if not schedule.get("last_success_at") and schedule.get("last_run_id"):
                previous = next((item for item in source["runs"] if item["run_id"] == schedule["last_run_id"]
                                 and item.get("schedule_id") == schedule.get("id")), None)
                if (previous and previous.get("status") not in SUCCESS_RUN_STATUSES
                        and (previous.get("dispatch_schedule") or {}).get("selection_policy") == policy.POLICY_VERSION):
                    prior_start = _parse_iso(previous.get("window_fetch_from") or "")
                    if prior_start and prior_start < _parse_iso_required(window["window_fetch_from"]):
                        window["window_fetch_from"] = previous["window_fetch_from"]
            schedule = dict(schedule, selection_policy=policy.POLICY_VERSION)
            run = {
                "run_id": run_id,
                "schedule_id": "" if not operator_command and trigger_source == "manual" and schedule.get("id") == "manual" else schedule.get("id"),
                "trigger_source": trigger_source,
                "status": "queued",
                "created_at": now,
                "started_at": "",
                "finished_at": "",
                "due_at": _iso_datetime(due_at),
                "timezone": schedule.get("timezone") or DEFAULT_TIMEZONE,
                **window,
                "hard_cap_per_run": schedule.get("explicit_limit", 0),
                "dispatch_schedule": dict(schedule),
                "reason_counts": {},
                "attempts": [],
                "events": [_event("run_queued", "Auto complaints run queued", status="queued", at=now)],
            }
            if operator_command:run=operator_runs.attach(_normalize_run(run),operator_command,dict(schedule))
            try:
                if dispatch.isolated(self.runtime_dir):
                    run = dispatch.ComplaintDispatch(self.runtime_dir).accept_native(run_id, "automatic", dict(schedule), lambda: self.store.add_run(run))
                else:run=self.store.add_run(run)
            except Exception:
                if not operator_command:raise
                # A lost atomic-replace acknowledgment is not a second source
                # write. Read this exact retained native intent under the same
                # lock; only its original handler may launch the native owner.
                committed=operator_runs.prior(self.store._read_unlocked(),operator_command)
                if committed is None:raise
                run=committed
        if not operator_command:self.store.update_schedule_after_run(str(schedule.get("id") or ""), run)
        dispatch.register(self.runtime_dir, "automatic", self._run_and_persist)
        if dispatch.isolated(self.runtime_dir):
            return run
        if async_run:
            thread = admitted_thread(self.runtime_dir, target=dispatch.drain if dispatch.isolated(self.runtime_dir) else self._run_and_persist,
                args=(self.runtime_dir,) if dispatch.isolated(self.runtime_dir) else (run_id, schedule), daemon=True, name=f"feedbacks-auto-complaints-{run_id}")
            thread.start()
        else:
            if dispatch.isolated(self.runtime_dir):dispatch.drain(self.runtime_dir)
            else:self._run_and_persist(run_id, schedule)
        return run

    def _run_and_persist(self, run_id: str, schedule: Mapping[str, Any]) -> None:
        claimed=[]
        try:
            run = self._run(run_id, schedule, on_claim=lambda:claimed.append(True))
        except dispatch.ComplaintDeferred:
            raise
        except Exception as exc:  # pragma: no cover - bounded fallback
            run = self.store.update_run(
                run_id,
                {
                    "status": "error",
                    "blocker_reason": _safe_text(str(exc), 1000),
                    "sanitized_error_message": _safe_text(str(exc), 1000),
                    "finished_at": _iso_now(self.now_factory),
                    "events": [_event("run_error", str(exc), status="error")],
                },
            )
        if claimed and run.get(operator_runs.META):run=self.store.finalize_operator_run(run)
        self.store.update_schedule_after_run(str(schedule.get("id") or ""), run)

    def _run(self, run_id: str, schedule: Mapping[str, Any], *, on_claim=None) -> dict[str, Any]:
        started_at = _iso_now(self.now_factory)
        with self.store._lock:
            current=self.store.get_run(run_id)
            if current.get("status") not in ACTIVE_RUN_STATUSES:return current
            if current.get(operator_runs.META):
                operator_runs.validate(current)
                if current['status'] not in ACTIVE_RUN_STATUSES:return current
                schedule=current[operator_runs.META]['schedule']
            run = self.store.update_run(run_id, {"status": "running", "started_at": started_at, "events": [_event("run_started", "Auto complaints run started", status="running", at=started_at)]})
        if on_claim:on_claim()
        self.store.update_schedule_after_run(str(schedule.get("id") or ""), run)
        hard_cap = max(1, min(DEFAULT_HARD_CAP_PER_RUN, _safe_int(schedule.get("hard_cap_per_run")) or DEFAULT_HARD_CAP_PER_RUN))
        try:
            storage_state_path = seller_portal_storage_state_path()
            validate_storage_state_path_for_runtime(storage_state_path, self.runtime_dir)
            if not dispatch.isolated(self.runtime_dir):
                with seller_portal_automation_lock(runtime_dir=self.runtime_dir, owner=CONTRACT_NAME,
                        purpose="auto_complaints", run_id=run_id,
                        expected_max_seconds=max(600, hard_cap * 180 + 900)) as lock:
                    run = self.store.update_run(run_id, {"automation_lock": lock.public_payload()})
                    return self._run_locked(run_id, schedule, run, hard_cap=hard_cap, storage_state_path=str(storage_state_path))
            return self._run_locked(run_id, schedule, run, hard_cap=hard_cap, storage_state_path=str(storage_state_path))
        except dispatch.ComplaintDeferred as exc:
            self.store.update_run(run_id, {"status": "queued", "blocker_reason": str(exc), "finished_at": ""})
            raise
        except SellerPortalAutomationBusy as exc:
            if dispatch.isolated(self.runtime_dir):
                self.store.update_run(run_id, {"status":"queued", "finished_at":"", "blocker_reason":"seller_portal_automation_busy"})
                raise dispatch.ComplaintDeferred('seller_portal_automation_busy') from exc
            return self.store.update_run(
                run_id,
                _finish_patch(
                    "seller_portal_automation_busy",
                    now_factory=self.now_factory,
                    blocker_reason="seller_portal_automation_busy",
                    reason_counts={"seller_portal_automation_busy": 1},
                    automation_lock=busy_response_payload(exc.lock_payload).get("lock") or {},
                    events=[_event("seller_portal_automation_busy", "Seller Portal automation already running", status="error")],
                ),
            )
        except Exception as exc:
            code = "seller_portal_session_invalid" if "storage_state" in str(exc) or "Seller Portal" in str(exc) else "error"
            if dispatch.isolated(self.runtime_dir) and code == 'seller_portal_session_invalid':
                self.store.update_run(run_id, {"status":"queued", "finished_at":"", "blocker_reason":code})
                raise dispatch.ComplaintDeferred(code) from exc
            return self.store.update_run(
                run_id,
                _finish_patch(
                    code,
                    now_factory=self.now_factory,
                    blocker_reason=code,
                    sanitized_error_message=_safe_text(str(exc), 1000),
                    reason_counts={code: 1},
                    events=[_event(code, str(exc), status="error")],
                ),
            )

    def _run_locked(
        self,
        run_id: str,
        schedule: Mapping[str, Any],
        run: Mapping[str, Any],
        *,
        hard_cap: int,
        storage_state_path: str,
    ) -> dict[str, Any]:
        queue = dispatch.ComplaintDispatch(self.runtime_dir)
        selection = queue.selection(run_id + "_submit") if dispatch.isolated(self.runtime_dir) else None
        if selection is None:
            if dispatch.isolated(self.runtime_dir):
                with queue.connect() as db:
                    has_effects = db.execute("SELECT 1 FROM effects WHERE operation_id=? LIMIT 1", (run_id + "_submit",)).fetchone()
                if has_effects:
                    raise dispatch.ComplaintDeferred('complaint_selection_missing_after_send')
            accepted = run.get("dispatch_schedule") or {}
            if accepted.get("selection_policy") != policy.POLICY_VERSION:
                return self.store.update_run(run_id, _finish_patch(
                    "error", now_factory=self.now_factory, blocker_reason="old_complaint_policy"))
            explicit_limit = int(accepted.get("explicit_limit") or 0)
            window_fetch_from = _parse_iso_required(str(run.get("window_fetch_from") or ""))
            window_to = _parse_iso_required(str(run.get("window_to") or ""))
            date_from = window_fetch_from.astimezone(ZoneInfo(str(run.get("timezone") or DEFAULT_TIMEZONE))).date().isoformat()
            date_to = window_to.astimezone(ZoneInfo(str(run.get("timezone") or DEFAULT_TIMEZONE))).date().isoformat()
            try:
                # A long interruption must not permanently block new reviews
                # at the API date limit. Every subwindow must be complete.
                loaded_rows = []
                start = datetime.fromisoformat(date_from).date()
                end = datetime.fromisoformat(date_to).date()
                while start <= end:
                    stop = min(end, start + timedelta(days=MAX_WINDOW_DAYS - 1))
                    part = read_complaint_window(
                        self.feedbacks_block, sleep_fn=self.sleep_fn,
                        date_from=start.isoformat(), date_to=stop.isoformat(),
                        stars=list(policy.STARS), for_analysis=True, is_answered="all",
                    )
                    loaded_rows.extend(part["rows"])
                    start = stop + timedelta(days=1)
            except Exception as exc:
                return self.store.update_run(
                    run_id,
                    _finish_patch(
                        "window_fetch_failed",
                        now_factory=self.now_factory,
                        blocker_reason="window_fetch_failed",
                        sanitized_error_message=_safe_text(str(exc), 1000),
                        reason_counts={"window_fetch_failed": 1},
                        events=[_event("window_fetch_failed", str(exc), status="error")],
                    ),
                )
            rows = [row for row in loaded_rows if isinstance(row, Mapping) and _row_in_window(row, window_fetch_from, window_to)]
            low_rating_rows = [row for row in rows if _safe_int(row.get("product_valuation")) in policy.STARS]
            if not rows:
                return self.store.update_run(
                    run_id,
                    _finish_patch(
                        "no_new_feedbacks",
                        now_factory=self.now_factory,
                        loaded_feedbacks_count=0,
                        low_rating_feedbacks_count=0,
                        events=[_event("no_new_feedbacks", "No feedbacks in computed window", status="success")],
                    ),
                )
            if not low_rating_rows:
                return self.store.update_run(
                    run_id,
                    _finish_patch(
                        "no_low_rating_feedbacks",
                        now_factory=self.now_factory,
                        loaded_feedbacks_count=len(rows),
                        low_rating_feedbacks_count=0,
                        events=[_event("no_low_rating_feedbacks", "No 1-3 star feedbacks in computed window", status="success")],
                    ),
                )
            reason_counts = Counter()
            selection_audit = {}
            try:
                ai_results = self._analyze_rows(low_rating_rows, reason_counts, audit=selection_audit)
            except Exception as exc:
                return self.store.update_run(
                    run_id,
                    _finish_patch(
                        "ai_parser_failed",
                        now_factory=self.now_factory,
                        loaded_feedbacks_count=len(rows),
                        low_rating_feedbacks_count=len(low_rating_rows),
                        blocker_reason="ai_parser_failed",
                        sanitized_error_message=_safe_text(str(exc), 1000),
                        reason_counts={"ai_parser_failed": 1},
                        events=[_event("ai_parser_failed", str(exc), status="error")],
                    ),
                )
            ai_by_id = {str(item.get("feedback_id") or ""): item for item in ai_results}
            candidate_ids = list(ai_by_id)
            attempts: list[dict[str, Any]] = []
            journal_by_id = {
                str(record.get("feedback_id") or "").strip(): record
                for record in self.complaints_block.journal.list_records()
                if isinstance(record, Mapping) and str(record.get("feedback_id") or "").strip()
            }
            prior_non_retryable_ids = self.store.non_retryable_attempt_feedback_ids()
            prior_retryable_ids = self.store.retryable_attempt_feedback_ids()
            diagnostic_events: list[dict[str, Any]] = []
            selected_ids: list[str] = []
            retry_errors_for_selected = False
            unconfirmed_existing_count = 0
            for feedback_id in candidate_ids:
                if not feedback_id:
                    continue
                journal_record = journal_by_id.get(feedback_id)
                if journal_record is not None:
                    existing = _classify_journal_record(journal_record)
                    if existing["terminal_confirmed"]:
                        attempts.append(
                            _attempt(
                                run_id,
                                feedback_id,
                                action=str(existing["action"]),
                                reason=str(existing["reason"]),
                                ai=ai_by_id.get(feedback_id),
                                complaint_journal_ref=str(existing["complaint_journal_ref"]),
                                evidence_refs=list(existing["evidence_refs"]),
                            )
                        )
                        diagnostic_events.append(
                            _event(
                                "candidate_already_confirmed",
                                f"Already confirmed feedback_id={feedback_id} reason={existing['reason']}",
                                status="skipped",
                            )
                        )
                        continue
                    if existing["retryable"]:
                        retry_errors_for_selected = True
                        diagnostic_events.append(
                            _event(
                                "candidate_retry",
                                f"Retrying feedback_id={feedback_id} after non-terminal journal status={existing['journal_status']}",
                                status="running",
                            )
                        )
                    else:
                        unconfirmed_existing_count += 1
                        attempts.append(
                            _attempt(
                                run_id,
                                feedback_id,
                                action=str(existing["action"]),
                                reason=str(existing["reason"]),
                                ai=ai_by_id.get(feedback_id),
                                complaint_journal_ref=str(existing["complaint_journal_ref"]),
                                evidence_refs=list(existing["evidence_refs"]),
                            )
                        )
                        diagnostic_events.append(
                            _event(
                                "candidate_requires_confirmation_probe",
                                f"Skipped feedback_id={feedback_id} reason={existing['reason']}",
                                status="error",
                            )
                        )
                        continue
                if feedback_id in prior_non_retryable_ids:
                    attempts.append(_attempt(run_id, feedback_id, action="already_confirmed_in_prior_run", reason="already_confirmed_in_prior_run", ai=ai_by_id.get(feedback_id)))
                    diagnostic_events.append(_event("candidate_already_confirmed", f"Skipped feedback_id={feedback_id} reason=already_confirmed_in_prior_run", status="skipped"))
                    continue
                if feedback_id in prior_retryable_ids:
                    diagnostic_events.append(_event("candidate_retry", f"Retrying feedback_id={feedback_id} after retryable prior attempt", status="running"))
                if explicit_limit and len(selected_ids) >= explicit_limit:
                    attempts.append(_attempt(run_id, feedback_id, action="skipped_due_to_hard_cap", reason="skipped_due_to_hard_cap", ai=ai_by_id.get(feedback_id)))
                    diagnostic_events.append(_event("candidate_skipped", f"Skipped feedback_id={feedback_id} reason=skipped_due_to_hard_cap", status="skipped"))
                    continue
                selected_ids.append(feedback_id)
                diagnostic_events.append(_event("candidate_selected", f"Selected feedback_id={feedback_id} for guarded submit", status="running"))
            if not candidate_ids:
                incomplete = bool(reason_counts.get("media_unavailable"))
                return self.store.update_run(
                    run_id,
                    _finish_patch(
                        "error" if incomplete else "no_ai_candidates",
                        blocker_reason="media_unavailable" if incomplete else "",
                        now_factory=self.now_factory,
                        loaded_feedbacks_count=len(rows),
                        low_rating_feedbacks_count=len(low_rating_rows),
                        ai_candidates_count=0,
                        selection_audit=selection_audit,
                        attempts=attempts,
                        reason_counts=dict(reason_counts),
                        events=[_event("media_unavailable", "Retry incomplete media on next pass", status="error")
                                if incomplete else _event("no_ai_candidates", "No verified complaints", status="success")],
                        session={"storage_state_path": storage_state_path, "route_specific_checks": "deferred_to_guarded_submit_if_candidates"},
                    ),
                )
            # Bind the send budget to the complete, unique selection. A continuation
            # may not add a new ID or reuse the budget of an ambiguous submission.
            hard_cap = len(selected_ids)
            if selected_ids or dispatch.isolated(self.runtime_dir):
                selection = queue.freeze_selection(run_id + "_submit", {
                    "policy": policy.POLICY_VERSION, "stars": list(policy.STARS),
                    "selected_ids": selected_ids, "hard_cap": hard_cap,
                    "date_from": date_from, "date_to": date_to,
                    "loaded_count": len(rows), "low_rating_count": len(low_rating_rows),
                    "candidate_count": len(candidate_ids), "filters": dict(reason_counts),
                    "selection_audit": selection_audit,
                    "ai_by_id": {identity: ai_by_id[identity] for identity in selected_ids},
                    "attempts": attempts, "diagnostic_events": diagnostic_events,
                    "retry_errors_for_selected": retry_errors_for_selected,
                    "unconfirmed_existing_count": unconfirmed_existing_count,
                })
        else:
            # No new source fetch or AI analysis can broaden an accepted run.
            selected_ids = list(selection['selected_ids'])
            hard_cap = selection['hard_cap']
            date_from, date_to = selection['date_from'], selection['date_to']
            rows, low_rating_rows = range(selection['loaded_count']), range(selection['low_rating_count'])
            candidate_ids = range(selection['candidate_count'])
            ai_by_id = dict(selection['ai_by_id'])
            attempts = list(selection['attempts'])
            diagnostic_events = list(selection['diagnostic_events'])
            retry_errors_for_selected = selection['retry_errors_for_selected']
            unconfirmed_existing_count = selection['unconfirmed_existing_count']
            reason_counts = Counter(selection.get("filters", {}))
            selection_audit = selection.get("selection_audit")
        pre_submit_attempt_count = len(attempts)
        submit_report: dict[str, Any] = {}
        if selected_ids:
            submit_report = self.complaints_block.run_submit_selected_inline(
                {
                    "run_id": f"{run_id}_submit",
                    "feedback_ids": selected_ids,
                    "date_from": date_from,
                    "date_to": date_to,
                    "stars": selection.get("stars", [1, 2]),
                    "is_answered": "all",
                    "max_api_rows": max(100, len(low_rating_rows)),
                    "max_submit": min(hard_cap, len(selected_ids)),
                    "retry_errors": retry_errors_for_selected,
                    "requested_by": "auto_complaints",
                }
            )
            from packages.application.feedback_complaints_readback import browser_wait_reason
            if dispatch.isolated(self.runtime_dir) and browser_wait_reason(submit_report):
                raise dispatch.ComplaintDeferred(browser_wait_reason(submit_report))
            attempts.extend(_attempts_from_submit_report(run_id, submit_report, ai_by_id=ai_by_id))
        submitted_count = _safe_int(((submit_report.get("aggregate") or {}) if isinstance(submit_report.get("aggregate"), Mapping) else {}).get("submitted_count"))
        pre_submit_attempts = attempts[:pre_submit_attempt_count]
        skipped_count = _safe_int(((submit_report.get("aggregate") or {}) if isinstance(submit_report.get("aggregate"), Mapping) else {}).get("skipped_count")) + sum(1 for item in pre_submit_attempts if str(item.get("action") or "").startswith(("already_", "skipped_", "journal_")))
        error_count = _safe_int(((submit_report.get("aggregate") or {}) if isinstance(submit_report.get("aggregate"), Mapping) else {}).get("error_count"))
        for attempt in attempts:
            reason = str(attempt.get("reason") or "")
            if reason and reason != "submitted_confirmed":
                reason_counts[reason] += 1
        derived_counts = _attempt_counters(attempts, selected_count=len(selected_ids), submit_report=submit_report)
        status_sync_result = submit_report.get("status_sync") if isinstance(submit_report.get("status_sync"), Mapping) else {}
        status = "completed"
        blocker = ""
        if unconfirmed_existing_count:
            status = UNCONFIRMED_JOURNAL_STATUS
            blocker = UNCONFIRMED_JOURNAL_STATUS
        elif error_count:
            if any(str(item.get("action") or "") == "submitted_attempted_unconfirmed" for item in attempts):
                status = "submit_unconfirmed"
                blocker = "submit_unconfirmed"
            else:
                status = "error"
                blocker = str((submit_report.get("errors") or [{}])[0].get("message") if isinstance(submit_report.get("errors"), list) and submit_report.get("errors") else "submit error")
        elif reason_counts.get("media_unavailable"):
            # Successful submissions stay in the journal. Retry unread attachments
            # in the next scheduled window without advancing the success marker.
            status, blocker = "error", "media_unavailable"
        elif reason_counts.get("skipped_due_to_hard_cap"):
            status = "hard_cap_reached"
        if isinstance(status_sync_result, Mapping) and submitted_count and (status_sync_result.get("error") or status_sync_result.get("errors")):
            status = "status_sync_failed"
            blocker = "status_sync_failed"
        return self.store.update_run(
            run_id,
            _finish_patch(
                status,
                now_factory=self.now_factory,
                blocker_reason=blocker,
                loaded_feedbacks_count=len(rows),
                low_rating_feedbacks_count=len(low_rating_rows),
                ai_candidates_count=len(candidate_ids),
                selection_audit=selection_audit,
                submitted_count=submitted_count,
                skipped_count=skipped_count,
                hard_cap_reached=bool(reason_counts.get("skipped_due_to_hard_cap")),
                status_sync_result=status_sync_result,
                reason_counts=dict(reason_counts),
                attempts=attempts,
                **derived_counts,
                session={"storage_state_path": storage_state_path, "route_specific_checks": "guarded_submit_and_status_sync"},
                events=[*diagnostic_events, _event("run_finished", f"Auto complaints run finished with status {status}", status="success" if status in SUCCESS_RUN_STATUSES else "error")],
            ),
        )

    def _analyze_rows(self, rows, counts, *, audit=None):
        """One decision per eligible review. Cache only unchanged negative decisions."""
        by_id = {}
        for row in policy.with_context(rows):
            blocker = policy.prefilter(row)
            if blocker:
                counts[blocker] += 1
                continue
            key = row["feedback_id"]
            if key in by_id:
                raise ValueError("duplicate feedback in complaint window")
            by_id[key] = row

        cache_path = self.runtime_dir / "feedbacks_complaints_negatives.json"
        now = self.now_factory().timestamp()
        cached = {}
        store = getattr(self.feedbacks_ai_block, "prompt_store", None)
        expected = None
        if store is not None:
            preset = store.read()
            expected = (preset.model, policy.prompt_key(preset.prompt))
            try:
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                if data["version"] == policy.POLICY_VERSION and tuple(data["settings"]) == expected:
                    cached = {k: v for k, v in data["negative"].items()
                              if isinstance(v, (float, int)) and 0 <= now - v < 48 * 3600}
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass
            repeated = [k for k, row in by_id.items() if policy.analysis_key(row) in cached]
            for key in repeated:
                del by_id[key]
            if repeated:
                counts["unchanged_negative"] += len(repeated)

        decisions = {}
        settings = None
        cases = []
        media_count = 0

        attempted = False

        def classify(batch):
            nonlocal settings, attempted
            if attempted:
                self.sleep_fn(getattr(self.feedbacks_ai_block, "min_analyze_interval_seconds", 3.0))
            # A rejected image consumes the same local rate limit as a valid one.
            attempted = True
            payload = self.feedbacks_ai_block.analyze({"rows": batch}, automatic=True)
            meta = payload.get("meta") or {}
            current = (meta.get("model"), meta.get("prompt_sha256"))
            if (settings is not None and settings != current) or (expected is not None and expected != current):
                raise ValueError("complaint settings changed during analysis")
            settings = current
            results = payload["results"]
            indexed = {r["feedback_id"]: r for r in results}
            if len(indexed) != len(results) or set(indexed) != {r["feedback_id"] for r in batch}:
                raise ValueError("incomplete complaint analysis")
            decisions.update(indexed)

        text = [r for r in by_id.values() if not policy.has_media(r)]
        for start in range(0, len(text), AUTO_BATCH_SIZE):
            classify(text[start:start + AUTO_BATCH_SIZE])
        # Isolate attachments per review. No evidence can leak across IDs, and
        # an unsupported attachment never downgrades into a text-only decision.
        for key, row in by_id.items():
            if not policy.has_media(row):
                continue
            try:
                images = load_images(row.get("_wb_media"), photo_count=row.get("photo_count", 0),
                                     video_count=row.get("video_count", 0))
                classify([dict(row, _images=images)])
            except MediaUnavailable:
                counts["media_unavailable"] += 1
                cases.append({"feedback_id": key, "nm_id": row.get("nm_id"), "result": "media_unavailable"})
                continue
            media_count += 1

        chosen = []
        model, prompt = settings or expected or ("", "")
        for key, row in by_id.items():
            if key not in decisions:
                continue
            result = decisions[key]
            blocker = policy.decision_blocker(row, result)
            if blocker:
                counts[blocker] += 1
                if result.get("complaint_fit") == "no":
                    cached[policy.analysis_key(row)] = now
            else:
                chosen.append(dict(result, rating=row.get("product_valuation"), review_date=row.get("created_date", ""),
                                   model=model, prompt_sha256=prompt, policy=policy.POLICY_VERSION,
                                   content_key=policy.content_key(row)))
            cases.append({"feedback_id": key, "nm_id": row.get("nm_id", ""), "category": result.get("category"),
                          "result": blocker or "send"})
        if expected and decisions:
            try:
                dispatch.atomic_write_text(cache_path, json.dumps({
                    "version": policy.POLICY_VERSION, "settings": expected, "negative": cached,
                }))
            except OSError:
                counts["negative_cache_unavailable"] += 1
        if audit is not None:
            cases.sort(key=lambda x: x["result"] != "send")
            audit.update(policy=policy.POLICY_VERSION, model=model, prompt_sha256=prompt,
                         analyzed=len(decisions), media=media_count, cases=cases[:100], omitted=max(0, len(cases)-100))
        return chosen

    def _journal_by_feedback_id(self) -> dict[str, Mapping[str, Any]]:
        return {
            str(record.get("feedback_id") or "").strip(): record
            for record in self.complaints_block.journal.list_records()
            if isinstance(record, Mapping) and str(record.get("feedback_id") or "").strip()
        }

    def _schedule_by_id(self, schedule_id: str) -> dict[str, Any]:
        for schedule in self.store.read().get("schedules", []):
            if str(schedule.get("id") or "") == schedule_id:
                return dict(schedule)
        raise SheetVitrinaV1FeedbacksAutoComplaintsError(
            f"auto complaints schedule not found: {schedule_id}",
            http_status=404,
            reason="schedule_not_found",
            status="schedule_not_found",
        )

    def _due_schedules(self, now: datetime) -> list[tuple[dict[str, Any], datetime]]:
        due: list[tuple[dict[str, Any], datetime]] = []
        active = self.store.active_run()
        if active is not None and not dispatch.isolated(self.runtime_dir):
            return []
        source = self.store.read()
        accepted_pairs = {(str(run.get('schedule_id') or ''), str(run.get('due_at') or ''))
            for run in source.get('runs', [])}
        for schedule in source.get("schedules", []):
            if not bool(schedule.get("enabled")):
                continue
            latest_due = _latest_due_at(schedule, now)
            if latest_due is None:
                continue
            if (
                (str(schedule.get('id') or ''), _iso_datetime(latest_due)) in accepted_pairs
                or str(schedule.get('last_due_at') or '') == _iso_datetime(latest_due)
            ):
                continue
            due_cutoff = _parse_iso(str(schedule.get("enabled_since_at") or schedule.get("created_at") or ""))
            if due_cutoff is not None and latest_due < due_cutoff:
                continue
            last_success = _parse_iso(str(schedule.get("last_success_at") or ""))
            if last_success is not None and last_success >= latest_due:
                continue
            due.append((dict(schedule), latest_due))
        due.sort(key=lambda item: item[1])
        return due


def _normalize_schedule(schedule: Mapping[str, Any], *, now: str, now_factory: Callable[[], datetime]) -> dict[str, Any]:
    schedule_id = str(schedule.get("id") or "").strip() or uuid4().hex
    local_time = _normalize_hhmm(schedule.get("local_time_hhmm") or schedule.get("time") or DEFAULT_LOCAL_TIME)
    tz_name = _normalize_timezone(schedule.get("timezone") or DEFAULT_TIMEZONE)
    created_at = _safe_text(schedule.get("created_at") or now, 80)
    enabled = bool(schedule.get("enabled"))
    enabled_since_at = _safe_text(schedule.get("enabled_since_at"), 80)
    if enabled and not enabled_since_at:
        enabled_since_at = now
    if not enabled:
        enabled_since_at = ""
    normalized = {
        "id": _safe_text(schedule_id, 80),
        "enabled": enabled,
        "local_time_hhmm": local_time,
        "timezone": tz_name,
        "timezone_label": "Екатеринбург" if tz_name == DEFAULT_TIMEZONE else tz_name,
        "first_lookback_hours": _bounded_int(schedule.get("first_lookback_hours"), 1, 168, DEFAULT_FIRST_LOOKBACK_HOURS),
        "overlap_hours": _bounded_int(schedule.get("overlap_hours"), 0, 72, DEFAULT_OVERLAP_HOURS),
        "hard_cap_per_run": _bounded_int(schedule.get("hard_cap_per_run"), 1, DEFAULT_HARD_CAP_PER_RUN, DEFAULT_HARD_CAP_PER_RUN),
        "created_at": created_at,
        "updated_at": now,
        "enabled_since_at": enabled_since_at,
        "last_run_at": _safe_text(schedule.get("last_run_at"), 80),
        "last_success_at": _safe_text(schedule.get("last_success_at"), 80),
        "last_due_at": _safe_text(schedule.get("last_due_at"), 80),
        "next_run_at": "",
        "last_status": _safe_text(schedule.get("last_status"), 80),
        "last_run_id": _safe_text(schedule.get("last_run_id"), 160),
        "last_stats": dict(schedule.get("last_stats") or {}) if isinstance(schedule.get("last_stats"), Mapping) else {},
    }
    normalized["next_run_at"] = _next_run_at(normalized, now_factory())
    return normalized


def _merge_schedule_for_save(schedule: Mapping[str, Any], existing: Mapping[str, Any] | None, *, now: str) -> dict[str, Any]:
    """Treat run lifecycle fields as server-owned runtime state, not browser payload."""

    incoming = dict(schedule)
    for field in SCHEDULE_RUNTIME_FIELDS:
        incoming.pop(field, None)
    if not isinstance(existing, Mapping):
        return incoming

    previous = _normalize_schedule(existing, now=_safe_text(existing.get("updated_at") or now, 80), now_factory=lambda: _parse_iso(now) or datetime.now(timezone.utc))
    merged = dict(incoming)
    merged["created_at"] = previous.get("created_at") or now
    was_enabled = bool(previous.get("enabled"))
    will_be_enabled = bool(incoming.get("enabled"))
    if will_be_enabled:
        merged["enabled_since_at"] = previous.get("enabled_since_at") if was_enabled else now
    else:
        merged["enabled_since_at"] = ""
    for field in ("last_run_at", "last_success_at", "last_due_at", "last_status", "last_run_id", "last_stats"):
        merged[field] = previous.get(field)
    return merged


def _normalize_run(run: Mapping[str, Any]) -> dict[str, Any]:
    reason_counts = run.get("reason_counts") if isinstance(run.get("reason_counts"), Mapping) else {}
    attempts = run.get("attempts") if isinstance(run.get("attempts"), list) else []
    events = run.get("events") if isinstance(run.get("events"), list) else []
    status = str(run.get("status") or "queued").strip() or "queued"
    normalized = {
        "run_id": _safe_text(run.get("run_id"), 160),
        "dispatch_schedule": dict(run.get("dispatch_schedule") or {}),
        "schedule_id": _safe_text(run.get("schedule_id"), 100),
        "trigger_source": _safe_text(run.get("trigger_source") or "manual", 40),
        "status": _safe_text(status, 80),
        "blocker_reason": _safe_text(run.get("blocker_reason"), 200),
        "created_at": _safe_text(run.get("created_at"), 80),
        "started_at": _safe_text(run.get("started_at"), 80),
        "finished_at": _safe_text(run.get("finished_at"), 80),
        "due_at": _safe_text(run.get("due_at"), 80),
        "timezone": _safe_text(run.get("timezone") or DEFAULT_TIMEZONE, 80),
        "window_base_from": _safe_text(run.get("window_base_from"), 80),
        "window_fetch_from": _safe_text(run.get("window_fetch_from"), 80),
        "window_to": _safe_text(run.get("window_to"), 80),
        "overlap_hours": _safe_int(run.get("overlap_hours")),
        "hard_cap_per_run": _safe_int(run.get("hard_cap_per_run")),
        "loaded_feedbacks_count": _safe_int(run.get("loaded_feedbacks_count")),
        "low_rating_feedbacks_count": _safe_int(run.get("low_rating_feedbacks_count")),
        "ai_candidates_count": _safe_int(run.get("ai_candidates_count")),
        "eligible_for_submit_count": _safe_int(run.get("eligible_for_submit_count")),
        "submit_attempted_count": _safe_int(run.get("submit_attempted_count")),
        "submit_confirmed_count": _safe_int(run.get("submit_confirmed_count")),
        "already_confirmed_count": _safe_int(run.get("already_confirmed_count")),
        "skipped_existing_confirmed_count": _safe_int(run.get("skipped_existing_confirmed_count")),
        "skipped_existing_unconfirmed_count": _safe_int(run.get("skipped_existing_unconfirmed_count")),
        "skipped_hard_cap_count": _safe_int(run.get("skipped_hard_cap_count")),
        "skipped_other_count": _safe_int(run.get("skipped_other_count")),
        "error_count": _safe_int(run.get("error_count")),
        "submitted_count": _safe_int(run.get("submitted_count")),
        "skipped_count": _safe_int(run.get("skipped_count")),
        "hard_cap_reached": bool(run.get("hard_cap_reached")),
        "status_sync_result": _sanitize_report_mapping(run.get("status_sync_result")),
        "reason_counts": {str(key): _safe_int(value) for key, value in reason_counts.items()},
        "sanitized_error_message": _safe_text(run.get("sanitized_error_message"), 1000),
        "evidence_refs": [_safe_text(item, 260) for item in run.get("evidence_refs", [])] if isinstance(run.get("evidence_refs"), list) else [],
        "automation_lock": _sanitize_report_mapping(run.get("automation_lock")),
        "session": _sanitize_report_mapping(run.get("session")),
        "attempts": [_normalize_attempt(item) for item in attempts if isinstance(item, Mapping)][-200:],
        "events": [_normalize_event(item) for item in events if isinstance(item, Mapping)][-200:],
    }

    # Preserve the digest of terminal operations recorded before selection audits.
    audit = run.get("selection_audit")
    if isinstance(audit, Mapping) and audit.get("policy") == policy.POLICY_VERSION:
        normalized["selection_audit"] = {
            "policy": policy.POLICY_VERSION, "model": _safe_text(audit.get("model"), 120),
            "prompt_sha256": _safe_text(audit.get("prompt_sha256"), 64),
            **{key: _safe_int(audit.get(key)) for key in ("analyzed", "media", "omitted")},
            "cases": [{key: _safe_text(row.get(key), 160) for key in ("feedback_id", "nm_id", "category", "result")}
                      for row in (audit.get("cases") or [])[:100] if isinstance(row, Mapping)],
        }
    elif isinstance(audit, Mapping):
        normalized["selection_audit"] = {
            "policy": _safe_text(audit.get("policy"), 40), "model": _safe_text(audit.get("model"), 120),
            "prompt_sha256": _safe_text(audit.get("prompt_sha256"), 64),
            **{key: _safe_int(audit.get(key)) for key in ("analyzed", "shortlisted", "second_pass", "facts", "omitted")},
            "cases": [
                {key: _safe_text(row.get(key), 100) for key in (
                    "feedback_id", "nm_id", "basis", "category", "first", "confidence",
                    "second", "second_confidence", "verification", "result")}
                for row in (audit.get("cases") or [])[:100] if isinstance(row, Mapping)
            ],
        }
    return operator_runs.normalize(run,normalized)


def _normalize_attempt(attempt: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "run_id": _safe_text(attempt.get("run_id"), 160),
        "feedback_id": _safe_text(attempt.get("feedback_id"), 160),
        "rating": _safe_int(attempt.get("rating")),
        "ai_status": _safe_text(attempt.get("ai_status"), 40),
        "selection_group": _safe_text(attempt.get("selection_group"), 20),
        "selection_basis": _safe_text(attempt.get("selection_basis"), 40),
        "candidate": bool(attempt.get("candidate")),
        "action": _safe_text(attempt.get("action"), 80),
        "reason": _safe_text(attempt.get("reason"), 240),
        "reason_label": _safe_text(attempt.get("reason_label"), 240),
        "complaint_journal_ref": _safe_text(attempt.get("complaint_journal_ref"), 160),
        "created_at": _safe_text(attempt.get("created_at"), 80),
        "updated_at": _safe_text(attempt.get("updated_at"), 80),
        "evidence_refs": list(attempt.get("evidence_refs") or []) if isinstance(attempt.get("evidence_refs"), list) else [],
    }


def _normalize_event(event: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "timestamp": _safe_text(event.get("timestamp"), 80),
        "event": _safe_text(event.get("event"), 120),
        "message": _safe_text(event.get("message"), 1000),
        "status": _safe_text(event.get("status"), 40),
    }


def _public_schedule(schedule: Mapping[str, Any]) -> dict[str, Any]:
    return dict(_normalize_schedule(schedule, now=_safe_text(schedule.get("updated_at") or _iso_datetime(datetime.now(timezone.utc)), 80), now_factory=lambda: datetime.now(timezone.utc)))


def _public_run(run: Mapping[str, Any], *, details: bool = False) -> dict[str, Any]:
    normalized = _normalize_run(run)
    if details:
        return normalized
    compact = dict(normalized)
    if "selection_audit" in compact:
        compact["selection_audit"] = {k: v for k, v in compact["selection_audit"].items() if k != "cases"}
    compact["attempts"] = compact["attempts"][-20:]
    compact["events"] = compact["events"][-20:]
    return compact


def _reconcile_run_with_journal(run: Mapping[str, Any], journal_by_id: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Upgrade legacy skip reasons using current journal evidence without mutating runtime state."""

    normalized = _normalize_run(run)
    attempts: list[dict[str, Any]] = []
    changed = False
    for attempt in normalized["attempts"]:
        action = str(attempt.get("action") or "")
        reason = str(attempt.get("reason") or "")
        feedback_id = str(attempt.get("feedback_id") or "").strip()
        patch: dict[str, Any] = {}
        if feedback_id and (action == "already_journaled" or reason == "existing_journal_feedback_id"):
            record = journal_by_id.get(feedback_id)
            if isinstance(record, Mapping):
                existing = _classify_journal_record(record)
                if existing.get("terminal_confirmed"):
                    patch = {
                        "action": str(existing.get("action") or "already_journaled_confirmed"),
                        "reason": str(existing.get("reason") or "already_journaled_confirmed"),
                        "complaint_journal_ref": str(existing.get("complaint_journal_ref") or ""),
                        "evidence_refs": list(existing.get("evidence_refs") or []),
                    }
                else:
                    patch = {
                        "action": "skipped_existing_unconfirmed",
                        "reason": str(existing.get("reason") or "skipped_existing_unconfirmed"),
                        "complaint_journal_ref": str(existing.get("complaint_journal_ref") or ""),
                        "evidence_refs": list(existing.get("evidence_refs") or []),
                    }
            else:
                patch = {
                    "action": "skipped_existing_unconfirmed",
                    "reason": "journal_reference_missing",
                    "evidence_refs": [],
                }
        elif reason == "already_attempted_feedback_id":
            patch = {"action": "already_confirmed_in_prior_run", "reason": "already_confirmed_in_prior_run"}
        elif reason == "hard_cap_reached":
            patch = {"action": "skipped_due_to_hard_cap", "reason": "skipped_due_to_hard_cap"}
        if patch:
            changed = True
            attempts.append(_normalize_attempt({**attempt, **patch}))
        else:
            attempts.append(_normalize_attempt(attempt))
    if not changed:
        return normalized

    reason_counts: Counter[str] = Counter()
    for attempt in attempts:
        reason = str(attempt.get("reason") or "")
        if reason and reason != "submitted_confirmed":
            reason_counts[reason] += 1
    submitted_from_attempts = sum(1 for attempt in attempts if str(attempt.get("action") or "") == "submitted_confirmed")
    submit_attempted_from_attempts = submitted_from_attempts + sum(
        1 for attempt in attempts if str(attempt.get("action") or "") == "submitted_attempted_unconfirmed"
    )
    selected_count = max(_safe_int(normalized.get("eligible_for_submit_count")), submit_attempted_from_attempts)
    counters = _attempt_counters(
        attempts,
        selected_count=selected_count,
        submit_report={"aggregate": {"error_count": _safe_int(normalized.get("error_count"))}},
    )
    skipped_from_attempts = sum(
        1
        for attempt in attempts
        if str(attempt.get("action") or "").startswith(("already_", "skipped_", "safety_"))
    )
    normalized.update(
        {
            "attempts": attempts,
            "reason_counts": dict(reason_counts),
            "submitted_count": max(_safe_int(normalized.get("submitted_count")), submitted_from_attempts),
            "skipped_count": max(_safe_int(normalized.get("skipped_count")), skipped_from_attempts),
            "hard_cap_reached": bool(normalized.get("hard_cap_reached") or reason_counts.get("skipped_due_to_hard_cap")),
            **counters,
        }
    )
    if counters.get("skipped_existing_unconfirmed_count") and normalized.get("status") == "completed":
        normalized["status"] = UNCONFIRMED_JOURNAL_STATUS
        normalized["blocker_reason"] = UNCONFIRMED_JOURNAL_STATUS
    elif reason_counts.get("skipped_due_to_hard_cap") and normalized.get("status") == "completed":
        normalized["status"] = "hard_cap_reached"
    return normalized


def _sanitize_report_mapping(value: Any, *, depth: int = 0) -> dict[str, Any]:
    if not isinstance(value, Mapping) or depth > 3:
        return {}
    blocked = ("token", "cookie", "secret", "password", "authorization", "header")
    sanitized: dict[str, Any] = {}
    for raw_key, raw_value in value.items():
        key = _safe_text(raw_key, 120)
        lowered = key.lower()
        if not key:
            continue
        if lowered == "storage_state" or any(marker in lowered for marker in blocked):
            continue
        if isinstance(raw_value, Mapping):
            sanitized[key] = _sanitize_report_mapping(raw_value, depth=depth + 1)
        elif isinstance(raw_value, list):
            sanitized[key] = [
                _sanitize_report_mapping(item, depth=depth + 1) if isinstance(item, Mapping) else _safe_text(item, 260)
                for item in raw_value[:50]
            ]
        elif isinstance(raw_value, (int, float, bool)) or raw_value is None:
            sanitized[key] = raw_value
        else:
            sanitized[key] = _safe_text(raw_value, 1000)
    return sanitized


def _compute_window(schedule: Mapping[str, Any], due_at: datetime) -> dict[str, Any]:
    tz_name = str(schedule.get("timezone") or DEFAULT_TIMEZONE)
    tz = ZoneInfo(tz_name)
    window_to = due_at.astimezone(tz)
    last_success = _parse_iso(str(schedule.get("last_success_at") or ""))
    overlap_hours = _bounded_int(schedule.get("overlap_hours"), 0, 72, DEFAULT_OVERLAP_HOURS)
    if last_success is not None:
        base_from = last_success.astimezone(tz)
        fetch_from = base_from - timedelta(hours=overlap_hours)
    else:
        first_hours = _bounded_int(schedule.get("first_lookback_hours"), 1, 168, DEFAULT_FIRST_LOOKBACK_HOURS)
        base_from = window_to - timedelta(hours=first_hours)
        fetch_from = base_from
    return {
        "window_base_from": _iso_datetime(base_from),
        "window_fetch_from": _iso_datetime(fetch_from),
        "window_to": _iso_datetime(window_to),
        "overlap_hours": overlap_hours,
    }


def _latest_due_at(schedule: Mapping[str, Any], now: datetime) -> datetime | None:
    tz_name = str(schedule.get("timezone") or DEFAULT_TIMEZONE)
    local_time = str(schedule.get("local_time_hhmm") or DEFAULT_LOCAL_TIME)
    hour, minute = (int(part) for part in local_time.split(":", 1))
    local_now = now.astimezone(ZoneInfo(tz_name))
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate > local_now:
        candidate -= timedelta(days=1)
    return candidate


def _next_run_at(schedule: Mapping[str, Any], now: datetime) -> str:
    tz_name = str(schedule.get("timezone") or DEFAULT_TIMEZONE)
    local_time = str(schedule.get("local_time_hhmm") or DEFAULT_LOCAL_TIME)
    hour, minute = (int(part) for part in local_time.split(":", 1))
    local_now = now.astimezone(ZoneInfo(tz_name))
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= local_now:
        candidate += timedelta(days=1)
    return _iso_datetime(candidate)


def _finish_patch(status: str, *, now_factory: Callable[[], datetime], **kwargs: Any) -> dict[str, Any]:
    patch = {
        "status": status,
        "finished_at": _iso_now(now_factory),
        "blocker_reason": _safe_text(kwargs.pop("blocker_reason", ""), 200),
        "loaded_feedbacks_count": _safe_int(kwargs.pop("loaded_feedbacks_count", 0)),
        "low_rating_feedbacks_count": _safe_int(kwargs.pop("low_rating_feedbacks_count", 0)),
        "ai_candidates_count": _safe_int(kwargs.pop("ai_candidates_count", 0)),
        "eligible_for_submit_count": _safe_int(kwargs.pop("eligible_for_submit_count", 0)),
        "submit_attempted_count": _safe_int(kwargs.pop("submit_attempted_count", 0)),
        "submit_confirmed_count": _safe_int(kwargs.pop("submit_confirmed_count", 0)),
        "already_confirmed_count": _safe_int(kwargs.pop("already_confirmed_count", 0)),
        "skipped_existing_confirmed_count": _safe_int(kwargs.pop("skipped_existing_confirmed_count", 0)),
        "skipped_existing_unconfirmed_count": _safe_int(kwargs.pop("skipped_existing_unconfirmed_count", 0)),
        "skipped_hard_cap_count": _safe_int(kwargs.pop("skipped_hard_cap_count", 0)),
        "skipped_other_count": _safe_int(kwargs.pop("skipped_other_count", 0)),
        "error_count": _safe_int(kwargs.pop("error_count", 0)),
        "submitted_count": _safe_int(kwargs.pop("submitted_count", 0)),
        "skipped_count": _safe_int(kwargs.pop("skipped_count", 0)),
        "hard_cap_reached": bool(kwargs.pop("hard_cap_reached", False)),
        "status_sync_result": dict(kwargs.pop("status_sync_result", {}) or {}),
        "reason_counts": dict(kwargs.pop("reason_counts", {}) or {}),
        "sanitized_error_message": _safe_text(kwargs.pop("sanitized_error_message", ""), 1000),
        "events": list(kwargs.pop("events", []) or []),
        "attempts": list(kwargs.pop("attempts", []) or []),
    }
    patch.update(kwargs)
    return patch


def _attempt(
    run_id: str,
    feedback_id: str,
    *,
    action: str,
    reason: str,
    ai: Mapping[str, Any] | None = None,
    reason_label: str = "",
    complaint_journal_ref: str = "",
    evidence_refs: list[Any] | None = None,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    ai = ai if isinstance(ai, Mapping) else {}
    return {
        "run_id": run_id,
        "feedback_id": feedback_id,
        "rating": _safe_int(ai.get("rating")),
        "ai_status": _safe_text(ai.get("complaint_fit"), 40),
        "candidate": True,
        "action": action,
        "reason": reason,
        "reason_label": reason_label,
        "complaint_journal_ref": complaint_journal_ref,
        "created_at": now,
        "updated_at": now,
        "evidence_refs": [_safe_text(item, 260) for item in (evidence_refs or [])],
    }


def _attempts_from_submit_report(run_id: str, submit_report: Mapping[str, Any], *, ai_by_id: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    attempts: list[dict[str, Any]] = []
    rows = submit_report.get("rows") if isinstance(submit_report.get("rows"), list) else []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        feedback_id = str(row.get("feedback_id") or "").strip()
        if not feedback_id:
            continue
        if row.get("submitted"):
            action = "submitted_confirmed"
            reason = "submitted_confirmed"
        elif row.get("submit_clicked"):
            action = "submitted_attempted_unconfirmed"
            reason = "submitted_attempted_unconfirmed"
        else:
            if row.get("status") == "error":
                action, reason = "before_submit_failed", _safe_text(row.get("block_reason") or "before_submit_failed", 240)
            else:
                raw_reason = _safe_text(row.get("skip_reason") or row.get("block_reason") or "safety_rejected", 240)
                action, reason = _classify_submit_skip(raw_reason)
        attempts.append(_attempt(run_id, feedback_id, action=action, reason=reason, ai=ai_by_id.get(feedback_id)))
    return attempts


def _classify_submit_skip(raw_reason: str) -> tuple[str, str]:
    normalized = raw_reason.lower()
    if "already_complained_in_wb" in normalized or "уже пожал" in normalized or "жалоба уже" in normalized:
        return "already_confirmed_in_wb", "already_confirmed_in_wb"
    if "hard_cap" in normalized:
        return "skipped_due_to_hard_cap", "skipped_due_to_hard_cap"
    if "session_invalid" in normalized or "automation_busy" in normalized or "storage_state" in normalized:
        return "skipped_due_to_session_or_capability_blocker", raw_reason or "skipped_due_to_session_or_capability_blocker"
    if (
        "not actionable" in normalized
        or "not found" in normalized
        or "safe row menu" in normalized
        or "complaint action is disabled" in normalized
        or "complaint_action_disabled" in normalized
    ):
        return "skipped_due_to_wb_ui_unavailable_or_not_actionable", raw_reason
    return "safety_rejected", raw_reason or "safety_rejected"


def _classify_journal_record(record: Mapping[str, Any]) -> dict[str, Any]:
    status = str(record.get("complaint_status") or "").strip()
    feedback_id = _safe_text(record.get("feedback_id"), 160)
    evidence_refs = _journal_evidence_refs(record)
    confirmed = _journal_record_has_confirmation(record)
    if confirmed:
        return {
            "feedback_id": feedback_id,
            "terminal_confirmed": True,
            "retryable": False,
            "journal_status": status,
            "action": "already_journaled_confirmed",
            "reason": "already_journaled_confirmed",
            "complaint_journal_ref": _safe_text(record.get("complaint_id"), 160),
            "evidence_refs": evidence_refs,
        }
    if status == "error":
        return {
            "feedback_id": feedback_id,
            "terminal_confirmed": False,
            "retryable": True,
            "journal_status": status,
            "action": "journal_error_retry_allowed",
            "reason": "journal_error_retry_allowed",
            "complaint_journal_ref": _safe_text(record.get("complaint_id"), 160),
            "evidence_refs": evidence_refs,
        }
    reason = "journal_only_unconfirmed" if not str(record.get("submit_run_id") or record.get("status_sync_run_id") or "").strip() else "skipped_existing_unconfirmed"
    return {
        "feedback_id": feedback_id,
        "terminal_confirmed": False,
        "retryable": False,
        "journal_status": status,
        "action": "skipped_existing_unconfirmed",
        "reason": reason,
        "complaint_journal_ref": _safe_text(record.get("complaint_id"), 160),
        "evidence_refs": evidence_refs,
    }


def _journal_record_has_confirmation(record: Mapping[str, Any]) -> bool:
    status = str(record.get("complaint_status") or "").strip()
    if status not in CONFIRMED_JOURNAL_STATUSES:
        return False
    submit_result = str(record.get("submit_result") or "").strip()
    if submit_result == "confirmed_success":
        return True
    if status in FINAL_JOURNAL_STATUSES and str(record.get("status_sync_run_id") or "").strip() and str(record.get("last_status_checked_at") or "").strip():
        return True
    if status == "waiting_response" and str(record.get("submitted_at") or "").strip() and str(record.get("submit_run_id") or "").strip():
        return True
    return False


def _journal_evidence_refs(record: Mapping[str, Any]) -> list[str]:
    refs: list[str] = []
    for key, prefix in (
        ("complaint_id", "journal"),
        ("submit_run_id", "submit"),
        ("status_sync_run_id", "status_sync"),
    ):
        value = _safe_text(record.get(key), 160)
        if value:
            refs.append(f"{prefix}:{value}")
    return refs


def _attempt_counters(attempts: list[Mapping[str, Any]], *, selected_count: int, submit_report: Mapping[str, Any]) -> dict[str, int]:
    actions = Counter(str(item.get("action") or "") for item in attempts if isinstance(item, Mapping))
    aggregate = submit_report.get("aggregate") if isinstance(submit_report.get("aggregate"), Mapping) else {}
    error_count = _safe_int(aggregate.get("error_count"))
    submit_attempted = actions.get("submitted_confirmed", 0) + actions.get("submitted_attempted_unconfirmed", 0)
    already_confirmed = (
        actions.get("already_journaled_confirmed", 0)
        + actions.get("already_confirmed_in_wb", 0)
        + actions.get("already_confirmed_in_prior_run", 0)
    )
    skipped_existing_confirmed = already_confirmed
    skipped_existing_unconfirmed = actions.get("skipped_existing_unconfirmed", 0)
    skipped_hard_cap = actions.get("skipped_due_to_hard_cap", 0)
    skipped_other = sum(n for action, n in actions.items()
                        if action.startswith(("skipped_", "safety_"))
                        and action not in {"skipped_existing_unconfirmed", "skipped_due_to_hard_cap"})
    return {
        "eligible_for_submit_count": selected_count,
        "submit_attempted_count": submit_attempted,
        "submit_confirmed_count": actions.get("submitted_confirmed", 0),
        "already_confirmed_count": already_confirmed,
        "skipped_existing_confirmed_count": skipped_existing_confirmed,
        "skipped_existing_unconfirmed_count": skipped_existing_unconfirmed,
        "skipped_hard_cap_count": skipped_hard_cap,
        "skipped_other_count": skipped_other,
        "error_count": error_count,
    }


def _run_stats(run: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "loaded_feedbacks_count": _safe_int(run.get("loaded_feedbacks_count")),
        "low_rating_feedbacks_count": _safe_int(run.get("low_rating_feedbacks_count")),
        "ai_candidates_count": _safe_int(run.get("ai_candidates_count")),
        "eligible_for_submit_count": _safe_int(run.get("eligible_for_submit_count")),
        "submit_attempted_count": _safe_int(run.get("submit_attempted_count")),
        "submit_confirmed_count": _safe_int(run.get("submit_confirmed_count")),
        "already_confirmed_count": _safe_int(run.get("already_confirmed_count")),
        "skipped_existing_confirmed_count": _safe_int(run.get("skipped_existing_confirmed_count")),
        "skipped_existing_unconfirmed_count": _safe_int(run.get("skipped_existing_unconfirmed_count")),
        "skipped_hard_cap_count": _safe_int(run.get("skipped_hard_cap_count")),
        "skipped_other_count": _safe_int(run.get("skipped_other_count")),
        "error_count": _safe_int(run.get("error_count")),
        "submitted_count": _safe_int(run.get("submitted_count")),
        "skipped_count": _safe_int(run.get("skipped_count")),
        "hard_cap_reached": bool(run.get("hard_cap_reached")),
        "blocker_reason": _safe_text(run.get("blocker_reason"), 200),
    }


def _row_in_window(row: Mapping[str, Any], start: datetime, end: datetime) -> bool:
    value = str(row.get("created_at") or "").strip()
    parsed = _parse_iso(value)
    if parsed is None:
        date_value = str(row.get("created_date") or "")
        return bool(date_value and start.date().isoformat() <= date_value <= end.date().isoformat())
    return start <= parsed <= end


def _normalize_hhmm(value: Any) -> str:
    text = str(value or "").strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise ValueError("local_time_hhmm must use HH:mm format")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError as exc:
        raise ValueError("local_time_hhmm must use HH:mm format") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("local_time_hhmm must be a valid 24h time")
    return f"{hour:02d}:{minute:02d}"


def _normalize_timezone(value: Any) -> str:
    text = str(value or "").strip() or DEFAULT_TIMEZONE
    try:
        ZoneInfo(text)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"unsupported timezone: {text}") from exc
    return text


def _bounded_int(value: Any, minimum: int, maximum: int, default: int) -> int:
    parsed = _safe_int(value)
    if parsed <= 0:
        parsed = default
    return max(minimum, min(maximum, parsed))


def _event(event: str, message: str, *, status: str, at: str | None = None) -> dict[str, Any]:
    return {
        "timestamp": at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "event": _safe_text(event, 120),
        "message": _safe_text(message, 1000),
        "status": _safe_text(status, 40),
    }


def _new_run_id(now_factory: Callable[[], datetime]) -> str:
    return "auto_complaints_" + now_factory().astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _iso_now(now_factory: Callable[[], datetime]) -> str:
    return _iso_datetime(now_factory())


def _iso_datetime(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_iso_required(value: str) -> datetime:
    parsed = _parse_iso(value)
    if parsed is None:
        raise ValueError(f"invalid ISO datetime: {value}")
    return parsed


def _safe_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _safe_text(value: Any, limit: int) -> str:
    return str(value or "").replace("\n", " ").replace("\r", " ").strip()[:limit]


def _render_run_markdown(run: Mapping[str, Any]) -> str:
    normalized = _normalize_run(run)
    return "\n".join(
        [
            "# Feedbacks Auto Complaints Run",
            "",
            f"- Run ID: `{normalized['run_id']}`",
            f"- Status: `{normalized['status']}`",
            f"- Window: `{normalized['window_fetch_from']}`..`{normalized['window_to']}`",
            f"- Loaded feedbacks: `{normalized['loaded_feedbacks_count']}`",
            f"- Low-rating feedbacks: `{normalized['low_rating_feedbacks_count']}`",
            f"- AI candidates: `{normalized['ai_candidates_count']}`",
            f"- Submitted: `{normalized['submitted_count']}`",
            f"- Skipped: `{normalized['skipped_count']}`",
            f"- Reason counts: `{json.dumps(normalized['reason_counts'], ensure_ascii=False)}`",
        ]
    ) + "\n"
