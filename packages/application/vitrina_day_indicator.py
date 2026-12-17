"""Two small, durable projections of yesterday's checks. No business data writes.

The publication owner calls record_check with its *committed* result, including
on recovery. Only that owner compares the two live publications and the catalog.
A cycle receipt (even complete) is never a publication confirmation.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
import fcntl
import logging
import os
from pathlib import Path
import re
import threading
from time import monotonic
from zoneinfo import ZoneInfo

from packages.application.business_data_cycle_wakeup import instant
from packages.application.business_data_schedule_profile import read_private
from packages.application.vitrina_day_journal import (
    FAILED, FINISHED, CheckMismatch, completed_check_run, morning_run,
)
from packages.application.web_vitrina_snapshot_admission import _atomic
from packages.business_time import default_business_as_of_date

TBILISI = ZoneInfo("Asia/Tbilisi")
PARTS = {"main": "Основные", "finance": "Финансы WB"}
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня",
          "июля", "августа", "сентября", "октября", "ноября", "декабря")
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class PublicationConfirmation:
    """One durable conditional confirmation from the publisher, never two reads."""
    confirmation_id: str
    part: str
    as_of_date: str
    cycle_id: str
    revision: int
    snapshot_id: str
    history_edition: str
    current_at_commit: bool


@dataclass(frozen=True)
class DayCheck:
    """One authoritative row ordered by revision within (part, as_of_date).

    reason, details and missing_nm_ids are for the dashboard, never raw
    exceptions, credentials, dispatch envelopes or provider responses.
    """
    part: str
    as_of_date: str
    cycle_id: str
    checked_at: str
    revision: int
    status: str
    source_version: str = ""
    scope_version: str = ""
    rules_version: str = ""
    reason: str = ""
    details: str = ""
    missing_nm_ids: tuple[int, ...] = ()
    publication: PublicationConfirmation | None = None

    def validate(self):
        allowed = {"verified", "partial"} if self.part == "main" else {
            "verified", "waiting", "critical", "resolved"}
        versions = (self.source_version, self.scope_version, self.rules_version)
        if (self.part not in PARTS or self.status not in allowed
                or not all(isinstance(v, str) and len(v) <= 256 for v in versions)
                or type(self.revision) is not int or self.revision <= 0
                or not isinstance(self.cycle_id, str) or not self.cycle_id.strip() or len(self.cycle_id) > 128
                or (self.part == "main" and not re.fullmatch("[0-9a-f]{32}", self.cycle_id))
                or not isinstance(self.reason, str) or len(self.reason) > 100 or "\n" in self.reason or "\r" in self.reason
                or not isinstance(self.details, str) or len(self.details) > 4096
                or len(self.missing_nm_ids) > 4096
                or any(type(n) is not int or n <= 0 or n >= 10**18 for n in self.missing_nm_ids)):
            raise ValueError("invalid day check")
        if self.status == "verified":
            proof = self.publication
            if (not isinstance(proof, PublicationConfirmation)
                    or proof.current_at_commit is not True or self.missing_nm_ids
                    or (proof.part, proof.as_of_date, proof.cycle_id, proof.revision)
                    != (self.part, self.as_of_date, self.cycle_id, self.revision)
                    or not all(v.strip() for v in versions)
                    or not all(isinstance(v, str) and v.strip() and len(v) <= 256
                               for v in (proof.confirmation_id, proof.snapshot_id, proof.history_edition))):
                raise ValueError("missing joint publication confirmation")
        elif self.publication is not None or not self.reason.strip():
            raise ValueError("expected a reason without a confirmation")


def _slot(day):
    return datetime.combine(date.fromisoformat(day) + timedelta(days=1), time(5), TBILISI)


def _new(part, day, previous):
    return dict(part=part, as_of_date=day, scheduled_at=_slot(day).isoformat(),
                previous=previous, run={}, check=None, revision=0, display=None)


def _result(state, color, reason, confirmed_at=None, check=None):
    return dict(displayed_date=state["as_of_date"], color=color, reason=reason,
                confirmed_at=confirmed_at, check=check)


def _check_result(state):
    check = state["check"]
    color = {"verified": "green", "partial": "yellow", "critical": "red"}[check["status"]]
    reason = "данные полные" if color == "green" else check["reason"]
    return _result(state, color, reason, check["checked_at"], check)


def _journal(runtime, state, now):
    slot = instant(state["scheduled_at"])
    if now < slot:
        state["start"] = "pending"
        return
    known = state["run"]
    if known.get("status") in FAILED | FINISHED:
        return  # The canonical terminal receipt for this slot cannot be replayed.
    run = morning_run(runtime, slot, now)
    # Lost access does not revoke a known start, failure or result. A
    # later-delivered timely first stage *does* correct a provisional miss.
    if run["status"] == "absent" and known.get("cycle_id"):
        run = {"status": "unknown"}
    state["journal_unknown"] = run["status"] == "unknown"
    if run["status"] == "unknown":
        if state.get("start") in {None, "pending"}:
            state["start"] = "unknown"
        return
    if run["status"] == "refused":
        state.setdefault("refused_at", now.isoformat())
    if run["status"] in FAILED and not run.get("finished_at"):
        run["observed_at"] = now.isoformat()
    state["run"] = run
    first = run.get("first_stage_at")
    deadline = slot + timedelta(minutes=15)
    if first:
        state["start"] = "on_time" if instant(first) <= deadline else "late"
    elif run["status"] in FAILED:
        state["start"] = "interrupted"
    elif state.get("refused_at"):
        state["start"] = "refused"
    elif now >= deadline:
        state["start"] = "missed"
    else:
        state["start"] = "pending"


def _main(state, now):
    run = state["run"]
    status = run.get("status")
    start = state["start"]
    check = state["check"]
    if check:
        # A partial result from the failed attempt cannot mask a crash.
        if check["status"] == "verified" or status not in FAILED or check["cycle_id"] != run.get("cycle_id"):
            return _check_result(state)
    if status in FAILED:
        return _result(state, "red", "утренний цикл прерван", run.get("finished_at") or run["observed_at"])
    if state.get("refused_at"):
        return _result(state, "red", "отказ в запуске 05:00", state["refused_at"])
    if start in {"missed", "late"}:
        missed = instant(state["scheduled_at"]) + timedelta(minutes=15)
        return _result(state, "red", "пропущен запуск 05:00", missed.isoformat())
    if status in FINISHED:
        return _result(state, "yellow", "сверка публикаций не подтверждена", run["finished_at"])
    if state["previous"] and state["previous"]["color"] != "gray":
        return state["previous"]
    if start == "unknown":
        reason = "старт уточняется"
    elif start == "on_time":
        reason = "идёт первая проверка"
    else:
        reason = "ждём первую проверку"
    return _result(state, "gray", reason)


def _finance(state, now):
    check = state["check"]
    if check and check["status"] in {"verified", "critical"}:
        return _check_result(state)
    slot = instant(state["scheduled_at"])
    if now < slot and state["previous"]:
        return state["previous"]
    due = now >= slot.replace(hour=18)
    reason = check["reason"] if check else ("ждём отчёт WB" if due else "ожидаем до 18:00")
    return _result(state, "yellow" if due else "gray", reason, check=check)


def _accept(state, check, now):
    checked = instant(check.checked_at)
    if (check.as_of_date != state["as_of_date"] or default_business_as_of_date(checked) != check.as_of_date
            or checked > now or check.revision <= state["revision"]):
        return
    if state.get("last_checked_at") and checked < instant(state["last_checked_at"]):
        return
    if check.part == "main":
        if state["check"] and state["check"]["status"] == "verified":
            return
        if checked < instant(state["scheduled_at"]):
            raise ValueError("main check predates morning slot")
    state.update(revision=check.revision, last_checked_at=check.checked_at)
    if check.part == "finance" and state["check"]:
        prior = state["check"]["status"]
        if prior in {"critical", "verified"} and check.status == "waiting":
            return
        if prior == "verified" and check.status == "resolved":
            return
    value = asdict(check)
    value["missing_nm_ids"] = list(check.missing_nm_ids)
    state["pending" if check.part == "main" else "check"] = value


def _confirm_run(runtime, state, submitted):
    # Keep just the newest publisher row when the journal cannot be read.
    # On restart the observer can finish the projection without a new delivery.
    pending = state.get("pending")
    if not pending or state.get("journal_unknown"):
        return
    try:
        run = completed_check_run(runtime, pending["cycle_id"], instant(state["scheduled_at"]),
                                  instant(pending["checked_at"]), state["run"])
    except CheckMismatch:
        if submitted and submitted.revision == pending["revision"]:
            raise
        # A deferred row contradicted by a complete journal is ineligible.
        state.pop("pending")
        return
    if run:
        state["result_run"] = run
        state["check"] = state.pop("pending")


def _evaluate(runtime, part, old, now, check, prior_check=None):
    day = default_business_as_of_date(now)
    if old and old["as_of_date"] > day:
        return old
    rollover = not old or old["as_of_date"] != day
    state = _new(part, day, None) if rollover else dict(old)
    if (rollover and old) or prior_check:
        # Reconstruct only the prior display at the end of its business day.
        # A retry must keep today's clock, pending check and admission intact.
        end = _slot(day) - timedelta(hours=6, microseconds=1)
        prior_day = default_business_as_of_date(end)
        previous = old and old["display"] if rollover else state["previous"]
        prior = old if old and old["as_of_date"] == prior_day else _new(part, prior_day, previous)
        try:
            restored = _evaluate(runtime, part, prior, end, prior_check)
            if prior_check and (restored.get("pending") or restored.get("journal_unknown")):
                state["prior_check_pending"] = True
            if rollover or restored["check"]:
                state["previous"] = restored["display"]
        except CheckMismatch:
            # An ineligible prior recovery cannot block the new date.
            if rollover and old:
                state["previous"] = _evaluate(runtime, part, prior, end, None)["display"]
    if part == "main":
        _journal(runtime, state, now)
    if check:
        _accept(state, check, now)
    if part == "main":
        _confirm_run(runtime, state, check)
    state["display"] = (_main if part == "main" else _finance)(state, now)
    return state


def _path(runtime, part):
    return Path(runtime) / (".vitrina-day-" + part + ".json")


def _update(runtime, part, now, check=None, *, wait=False, publisher=None):
    # Each part is independent. The clock and a publisher callback may run
    # in different processes. Re-read *under* the lock, write only on change.
    runtime = Path(runtime)
    path = _path(runtime, part)
    with path.with_suffix(".lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            # A publisher holds this part. Never stall the other calendar.
            old = read_private(path, optional=True)
            return _public(old) if old else None
        now = now or datetime.now(timezone.utc)
        old = read_private(path, optional=True)
        prior_check = None
        day = default_business_as_of_date(now)
        retry = old and old["as_of_date"] == day and old.get("prior_unavailable")
        if publisher and (not old or old["as_of_date"] < day or retry):
            # A crash may have happened after SQLite COMMIT but before this
            # projection. Restore the prior display and today's clock atomically.
            from packages.application.day_indicator_delivery import load_check
            try:
                prior_check = load_check(publisher, part, _slot(day) - timedelta(hours=6, microseconds=1),
                                         restoring=True)
                retry = False
            except Exception as exc:
                if not retry:
                    LOG.warning("Prior day %s unavailable (%s)", part, type(exc).__name__)
                retry = True
        state = _evaluate(runtime, part, old, now, check, prior_check)
        if state["as_of_date"] == day:
            display = state["display"]
            retry = retry or bool(prior_check and state.pop("prior_check_pending", False))
            if (retry and (display["displayed_date"] != day or display["color"] == "gray"
                           and (part == "main" or now < _slot(day)))):
                state["prior_unavailable"] = True
            else:
                state.pop("prior_unavailable", None)
        if state != old:
            _atomic(path, state)
            fd = os.open(runtime, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return _public(state)


def record_check(runtime, check: DayCheck, *, now=None, wait=True, publisher=None):
    """Project a committed, ordered publisher fact. No HTTP write endpoint."""
    check.validate()
    return _update(runtime, check.part, now, check, wait=wait, publisher=publisher)


def observe(runtime, now=None, *, publisher=None):
    result = {}
    for part in PARTS:
        try:
            result[part] = _update(runtime, part, now, publisher=publisher)
        except Exception:
            LOG.exception("Could not update vitrina day %s", part)
    return result


def read_indicator(runtime):
    """A GET reads just the two atomic, private projections."""
    result = {}
    for part in PARTS:
        try:
            result[part] = _public(read_private(_path(runtime, part)))
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError):
            result[part] = None
    return result


def _short(day):
    parsed = date.fromisoformat(day)
    return f"{parsed.day} {MONTHS[parsed.month-1]}"


def _public(state):
    part = state["part"]
    display = state["display"]
    reason = display["reason"]
    day = display["displayed_date"]
    if state.get("journal_unknown") and state["start"] == "unknown" and day != state["as_of_date"]:
        reason += " · новый старт уточняется"
    run = state["run"]
    check = state["check"] or {}
    return {**display, "part": part, "as_of_date": state["as_of_date"],
            "scheduled_at": state["scheduled_at"], "start": state.get("start"),
            "cycle_id": run.get("cycle_id") if part == "main" else check.get("cycle_id"),
            "first_stage_at": run.get("first_stage_at"), "execution": run.get("status"),
            "failed_stage": run.get("failed_stage"), "journal_unknown": state.get("journal_unknown", False),
            "result_run": state.get("result_run"), "checking_reason": check.get("reason"),
            "tooltip": f"{PARTS[part]} · {_short(day)} — {reason}"}


class DayObserver:
    """One bounded observer on the main HTTP listener, independent of timer holds."""
    def __init__(self, runtime, clock, *, publisher=None):
        self.runtime = runtime
        self.clock = clock
        self.publisher = publisher
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name="vitrina-day", daemon=True)

    def start(self):
        try:
            self.thread.start()
        except RuntimeError:
            # An optional projection must not prevent cycle and dashboard HTTP.
            LOG.exception("Could not start vitrina day observer")

    def run(self):
        next_read = 0
        read_day = None
        while not self.stop.is_set():
            delay = 2.0
            try:
                now = self.clock().astimezone(TBILISI)
                day = default_business_as_of_date(now)
                if self.publisher and (read_day != day or monotonic() >= next_read):
                    # Cycle and retry callbacks normally deliver immediately.
                    # Pick up a lost callback even if only their worker crashed.
                    from packages.application.day_indicator_delivery import deliver_committed
                    deliver_committed(self.publisher, now)
                    next_read = monotonic() + 60
                    read_day = day
                observe(self.runtime, now, publisher=self.publisher)
                for hour, minute in ((5, 0), (5, 15), (18, 0), (23, 0)):
                    deadline = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                    if deadline > now:
                        delay = min(delay, max(.01, (deadline - self.clock()).total_seconds()))
                        break
            except Exception:
                LOG.exception("Vitrina day observer unavailable")
            self.stop.wait(delay)

    def close(self):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join(timeout=5)
