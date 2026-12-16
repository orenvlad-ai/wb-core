"""Read the existing full-cycle journal. Never prepare, dispatch or replay work."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path

from packages.application import business_data_cycle_dispatch as dispatch
from packages.application.business_data_cycle_wakeup import instant, slot_receipt
from packages.application.business_data_schedule_profile import read_private
from packages.application.ready_publication import digest
from packages.application.sheet_vitrina_v1_cycle import ACTIVE, CycleReceiptStore, STAGES
from packages.business_time import current_business_date_iso

FINISHED = {"complete", "degraded"}
FAILED = {"failed", "interrupted"}
JOURNAL_ERRORS = (OSError, RuntimeError, KeyError, TypeError, IndexError, ValueError, AttributeError, OverflowError)


class CheckMismatch(ValueError):
    """Definitive evidence that a publisher row is ineligible for this slot."""


def _receipt_run(receipt, slot, now):
    """The receipt start is admission. Only the first stage proves execution."""
    status = receipt["status"]
    if (receipt["business_date"] != current_business_date_iso(slot)
            or receipt["cycle_id"] != digest(receipt["request_key"]).removeprefix("sha256:")[:32]
            or receipt["trigger_kind"] not in {"manual", "scheduled"}
            or instant(receipt["slot_utc"]) < slot
            or receipt.get("rollover") or receipt.get("recovery_as_of_date")):
        raise CheckMismatch("wrong cycle epoch")
    if (status not in ACTIVE | FINISHED | FAILED
            or tuple(stage["stage"] for stage in receipt["stages"]) != STAGES
            or status in FINISHED and any(stage["status"] not in FINISHED for stage in receipt["stages"])):
        raise ValueError("incomplete stage list")
    first = receipt["stages"][0]
    started = first.get("started_at")
    if started:
        entered = instant(started)
        if (first["status"] not in FINISHED | FAILED | {"running"}
                or not instant(receipt["slot_utc"]) <= instant(receipt["started_at"]) <= entered <= now
                or current_business_date_iso(entered) != receipt["business_date"]):
            raise ValueError("inconsistent cycle stage")
    elif status not in FAILED and (status != "accepted" or first["status"] != "pending"):
        raise ValueError("incomplete cycle journal")
    finished = receipt.get("finished_at")
    if finished and not instant(started or receipt["started_at"]) <= instant(finished) <= now:
        raise ValueError("inconsistent finish time")
    if status in FINISHED and not (started and finished):
        raise ValueError("incomplete cycle result")
    return dict(cycle_id=receipt["cycle_id"], status=status, first_stage_at=started,
                finished_at=finished, failed_stage=receipt.get("current_stage") if status in FAILED else None)


def _missing_slot(runtime, slot_utc):
    # A lost index, inaccessible directory, or unconfirmed POST is *not*
    # evidence of a missed start. Inspect only bounded calendar pointers.
    transport = dispatch._read_record(runtime)
    if transport:
        identity = dispatch._decode(transport["dispatch_id"])
        if identity["schema"] == 1 and identity["slot"] == slot_utc:
            if (transport["phase"] == "terminal"
                    and transport["last_status"] in {"not_accepted", "expired_not_accepted"}):
                return {"status": "refused"}
            raise ValueError("cycle acceptance not reconciled")
    store = CycleReceiptStore(runtime, lambda: "")
    with os.scandir(store.root):  # Distinguish an empty journal from an unavailable one.
        index = read_private(store.root / "latest-scheduled.json", optional=True)
        if index is None:
            index = read_private(store.root / "latest.json", optional=True)
        if index:
            latest = store.read(index["cycle_id"])
            if not latest or (latest["slot_utc"] == slot_utc and latest["trigger_kind"] == "scheduled"):
                raise ValueError("missing scheduled index")
    return {"status": "absent"}


def morning_run(runtime: Path, slot: datetime, now: datetime) -> dict:
    slot_utc = slot.astimezone(timezone.utc).isoformat()
    try:
        receipt = slot_receipt(runtime, slot_utc)
        if receipt is None:
            return _missing_slot(runtime, slot_utc)
        if receipt["trigger_kind"] != "scheduled" or receipt["request_key"].startswith("manual-cycle:"):
            raise ValueError("wrong scheduled index")
        return _receipt_run(receipt, slot, now)
    except JOURNAL_ERRORS:
        return {"status": "unknown"}


def completed_check_run(runtime: Path, cycle_id: str, slot: datetime, checked: datetime, morning: dict):
    """Require a finished same-day full run, including for a later recovery."""
    if not morning.get("status") or morning["status"] == "unknown":
        return None
    try:
        receipt = CycleReceiptStore(runtime, lambda: "").read(cycle_id)
        if not receipt:
            return None
        if receipt["cycle_id"] != cycle_id:
            raise CheckMismatch("wrong check cycle")
        if (receipt["trigger_kind"] == "scheduled" and instant(receipt["slot_utc"]) == slot
                and morning["status"] == "absent"):
            return None  # The slot index itself is still missing.
        run = _receipt_run(receipt, slot, checked)
    except CheckMismatch:
        raise
    except JOURNAL_ERRORS:
        return None  # Incomplete evidence, keep the same pending check.
    if run["status"] not in FINISHED:
        raise CheckMismatch("cycle has no final result")
    if cycle_id == morning.get("cycle_id"):
        if morning["status"] not in FINISHED:
            raise CheckMismatch("morning result not confirmed")
    else:
        # A separate attempt cannot stand in for the 05:00 start. Only a
        # later completed recovery can supersede a fault or a missed start.
        earliest = slot + timedelta(minutes=15)
        if morning.get("finished_at"):
            earliest = instant(morning["finished_at"])
        elif morning["status"] in FAILED | {"refused"}:
            earliest = slot
        elif morning["status"] in ACTIVE and morning.get("first_stage_at"):
            raise CheckMismatch("morning cycle still active")
        if (instant(run["first_stage_at"]) < earliest
                or (morning["status"] not in FAILED | FINISHED | {"refused"}
                    and instant(run["first_stage_at"]) == earliest)):
            raise CheckMismatch("recovery predates morning outcome")
    return run
