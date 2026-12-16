"""Read the existing full-cycle journal. Never prepare, dispatch or replay work."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path

from packages.application import business_data_cycle_dispatch as dispatch
from packages.application.business_data_cycle_wakeup import instant, slot_receipt
from packages.application.business_data_schedule_profile import read_private
from packages.application.ready_publication import canonical, digest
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
            or (receipt["trigger_kind"] == "manual") != receipt["request_key"].startswith("manual-cycle:")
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
                admitted_at=receipt["started_at"],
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
        if receipt["trigger_kind"] != "scheduled":
            raise ValueError("wrong scheduled index")
        return _receipt_run(receipt, slot, now)
    except JOURNAL_ERRORS:
        return {"status": "unknown"}


def _eligible(run, slot, morning):
    """A separate attempt must follow the morning outcome or the missed-start deadline."""
    status = morning.get("status")
    if not status or status == "unknown":
        return False
    if run["cycle_id"] == morning.get("cycle_id"):
        return status in FINISHED
    entered = instant(run["first_stage_at"])
    if morning.get("finished_at"):
        return entered >= instant(morning["finished_at"])
    if status in FAILED:
        # A dead owner may leave no finish time and no first stage. An earlier
        # manual run cannot recover a scheduled admission that came after it.
        lower = morning.get("first_stage_at") or morning.get("admitted_at")
        return bool(lower and entered > instant(lower))
    if status == "refused":
        return entered >= slot
    if status in ACTIVE and morning.get("first_stage_at"):
        return False
    return entered > slot + timedelta(minutes=15)


def _manual_index(store, marker):
    # A lookup hint only. The full terminal receipt must still validate.
    identity = [marker[k] for k in ("day", "operation_id", "revision", "sequence", "confirmed_at")]
    return store.root / ("manual-confirmation-" + digest(canonical(identity)).removeprefix("sha256:") + ".index")


def index_manual_receipt(store, receipt):
    """Keep a bounded lookup per exact confirmation even when latest.json advances."""
    if receipt.get("trigger_kind") != "manual" or receipt.get("status") not in FINISHED:
        return
    marker = (receipt.get("day_publication") or {}).get("main")
    if not marker or not marker.get("confirmed_at") or marker.get("reason") != "":
        return
    from packages.application.web_vitrina_snapshot_admission import _atomic
    path = _manual_index(store, marker)
    # Written before the terminal receipt. A crash must not displace the
    # previous valid receipt. An unfinished receipt can never grant green.
    previous = []
    try:
        index = read_private(path, optional=True) or {}
        for identity in index.get("cycles", [])[:2]:
            prior = store.read(identity)
            if (prior and prior["status"] in FINISHED and prior["cycle_id"] != receipt["cycle_id"]
                    and _manual_index(store, prior["day_publication"]["main"]) == path):
                previous.append(identity)
                break
    except JOURNAL_ERRORS:
        pass
    _atomic(path, {"cycles": [receipt["cycle_id"], *previous]})


def _completed_recovery(runtime, row, slot, now, owner_end, morning):
    """Only a finished, eligible successor can carry the original owner's exact seal."""
    proof = row["confirmation"]
    if not proof or instant(proof["confirmed_at"]) < owner_end:
        return None
    store = CycleReceiptStore(runtime, lambda: "")
    # Read bounded pointers only. Never dispatch or replay an interrupted job.
    candidates = []
    try:
        index = read_private(_manual_index(store, {**row, "confirmed_at": proof["confirmed_at"]}),
                             optional=True) or {}
        for identity in index.get("cycles", [])[:2]:
            try:
                record = store.read(identity)
                if record and identity == record["cycle_id"] and record["trigger_kind"] == "manual":
                    candidates.append(record)
            except JOURNAL_ERRORS:
                continue
    except JOURNAL_ERRORS:
        pass
    try:
        latest = read_private(store.root / "latest.json", optional=True)
        if latest:
            candidates.append(store.read(latest["cycle_id"]))
    except JOURNAL_ERRORS:
        pass
    tick = slot
    while tick <= now:
        try:
            candidates.append(slot_receipt(runtime, tick.astimezone(timezone.utc).isoformat()))
        except JOURNAL_ERRORS:
            pass
        tick += timedelta(hours=3)
    runs = []
    for receipt in candidates:
        try:
            if not receipt or receipt["status"] not in FINISHED:
                continue
            marker = receipt["day_publication"]["main"]
            if (marker["reason"] != "" or type(marker["sequence"]) is not int or any(marker[k] != row[k] for k in
                    ("day", "operation_id", "revision", "sequence"))
                    or marker["confirmed_at"] != proof["confirmed_at"]):
                continue
            run = _receipt_run(receipt, slot, now)
            if (run["cycle_id"] != (row["recovery_origin"] or row)["operation_id"]
                    and _eligible(run, slot, morning) and instant(run["first_stage_at"]) >= owner_end
                    and instant(run["finished_at"]) >= instant(proof["confirmed_at"])):
                runs.append(run)
        except JOURNAL_ERRORS:
            continue
    return min(runs, key=lambda run: instant(run["finished_at"]), default=None)


def publication_run(runtime, row, slot, now):
    """Bind the original publisher admission, including after a source retry."""
    origin = row["recovery_origin"] or row
    receipt = CycleReceiptStore(runtime, lambda: "").read(origin["operation_id"])
    if not receipt or receipt["status"] not in FINISHED | FAILED:
        return None
    run = _receipt_run(receipt, slot, now)
    if (run["cycle_id"] != origin["operation_id"]
            or instant(receipt["slot_utc"]) != instant(origin["planned_at"])
            or instant(receipt["started_at"]) != instant(origin["started_at"])):
        raise CheckMismatch("wrong publication admission")
    # A lost post-commit receipt write can leave the pre-History marker.
    # Its revision must agree, but its sequence may legitimately be older.
    marker = receipt.get("day_publication", {}).get("main", {})
    if marker.get("operation_id"):
        sequence = marker["sequence"]
        if (marker.get("day") != row["day"] or marker["operation_id"] != run["cycle_id"]
                or marker.get("revision") != origin["revision"] or type(sequence) is not int
                or not 0 < sequence <= row["sequence"]):
            raise CheckMismatch("wrong publication revision")
        if sequence == row["sequence"] and (marker["reason"] != row["reason"]
                or marker["confirmed_at"] != (row["confirmation"] or {}).get("confirmed_at")):
            raise CheckMismatch("conflicting publication outcome")
    if run["status"] in FAILED or receipt["trigger_kind"] == "manual":
        # A successful early manual check seals the data but cannot certify
        # a scheduled start. A later cycle inherits the seal's operation_id.
        morning = morning_run(runtime, slot, now)
        if morning["status"] == "unknown":
            return None
        if run["status"] in FAILED or not _eligible(run, slot, morning):
            end = run["finished_at"] or run["first_stage_at"]
            return _completed_recovery(runtime, row, slot, now, instant(end), morning) if end else None
    return run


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
    if not _eligible(run, slot, morning):
        raise CheckMismatch("recovery predates morning outcome")
    return run
