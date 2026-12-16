"""Project only durable day-publication evidence. No network, collection or replay."""
from __future__ import annotations

import logging
import re

from packages.application import day_publication, vitrina_day_indicator as indicator
from packages.application.business_data_cycle_wakeup import instant
from packages.application.ready_publication import canonical, digest
from packages.application.vitrina_day_journal import publication_run
from packages.business_time import default_business_as_of_date

LOG = logging.getLogger(__name__)
REASONS = {
    "finance_amount_mismatch": "не объяснено расхождение сумм",
    "finance_critical_failure": "сбор финансов остановлен",
    "finance_unreconciled": "ждём сверку отчёта",
    "day_catalog_unproven": "состав товаров не подтверждён",
    "day_requirements_unproven": "обязательные данные не определены",
    "calculation_incomplete": "расчёт неполный",
    "accepted_value_missing": "отсутствует принятое значение",
    "delivery_mismatch": "результаты публикаций различаются",
    "delivery_outcome_unknown": "ждём подтверждение записи",
    "history_not_started": "ждём публикацию истории",
    "ready_not_started": "ждём публикацию витрины",
}


def _identifier(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 256


def _publication(row, cycle_id):
    proof, versions = row["confirmation"], row["versions"]
    ready, history = proof["ready"], proof["history"]
    pin = ready["pin"]
    sources = row["source_versions"]
    if (row["reason"] or not sources or not all(_identifier(k) and _identifier(v) for k, v in sources.items())
            or versions["as_of_date"] != row["day"]
            or any(not _identifier(versions[key]) for key in (
                *day_publication.READY_FIELDS, "history_edition_id", "history_day_binding"))
            or any(side["matches"] is not True or side["different_count"] != 0 or side["rows"] != []
                   for side in (ready, history))
            or not ready["content"] or ready["content"] != history["content"]
            or any(pin[key] != versions[key] for key in ("snapshot_id", "bundle_version", "refreshed_at"))
            or pin["operation_id"] != versions["publication_operation_id"]
            or pin["attempt_id"] != versions["publication_attempt_id"]
            or history["pin"]["pointer"]["current"] != versions["history_edition_id"]
            or history["binding"] != versions["history_day_binding"]
            or not history["proof"] or not history["ref"]):
        raise ValueError("inconsistent joint publication proof")
    return indicator.PublicationConfirmation(
        row["generation"], row["part"], row["day"], cycle_id, row["sequence"],
        pin["snapshot_id"], versions["history_edition_id"], True)


def load_check(runtime, part, now):
    """Only the publisher's conditional commit can supply a verification."""
    day = default_business_as_of_date(now)
    row = day_publication.committed_result(runtime, day, part, timeout=.1)
    if not row:
        return None
    planned, started, accepted = (instant(row[k]) for k in ("planned_at", "started_at", "accepted_at"))
    if ((row["day"], row["part"]) != (day, part)
            or not _identifier(row["operation_id"])
            or not re.fullmatch("[a-f0-9]{32}", row["generation"])
            or not re.fullmatch("[a-f0-9]{64}", row["revision"])
            or default_business_as_of_date(planned) != day
            or not planned <= started <= accepted <= now):
        raise ValueError("invalid day publication identity")
    proof = row["confirmation"]
    checked = instant(proof["confirmed_at"]) if proof is not None else accepted
    if not accepted <= checked <= now:
        raise ValueError("invalid day confirmation time")
    cycle_id = row["operation_id"]
    if part == "main":
        origin = row["recovery_origin"] or row
        run = publication_run(runtime.runtime_dir, row, indicator._slot(day), now)
        if not run:
            return None
        cycle_id = run["cycle_id"]
        finished = instant(run["finished_at"])
        if cycle_id == origin["operation_id"]:
            if row["recovery_origin"] and (cycle_id == row["operation_id"] or started < finished):
                raise ValueError("invalid source recovery")
            if proof is not None and checked < finished:
                raise ValueError("verification predates terminal receipt")
        # An incomplete manifest may have been captured during final_ready.
        # The earliest completed check is the end of the full run.
        checked = max(checked, finished)
    if proof is not None:
        check = indicator.DayCheck(part, day, cycle_id, checked.isoformat(), row["sequence"], "verified",
            digest(canonical(row["source_versions"])), row["scope_version"], row["rules_version"],
            publication=_publication(row, cycle_id))
    else:
        reason = row["reason"]
        if not isinstance(reason, str) or not reason:
            raise ValueError("missing publisher outcome")
        status = "partial" if part == "main" else "waiting"
        if part == "finance" and row["finance_failure"]:
            failure = row["finance_failure"]
            reason, checked = failure["reason"], instant(failure["accepted_at"])
            cycle_id = failure["operation_id"]
            if (reason not in day_publication.FINANCE_CRITICAL or default_business_as_of_date(checked) != day
                    or checked > accepted):
                raise ValueError("invalid unresolved finance failure")
        if part == "finance" and reason in day_publication.FINANCE_CRITICAL:
            status = "critical"
        if reason == "sources_incomplete":
            message = "ждём отчёт WB" if part == "finance" else "данные источников неполные"
        else:
            message = REASONS.get(reason, "сверка не завершена")
        check = indicator.DayCheck(part, day, cycle_id, checked.isoformat(), row["sequence"], status,
                                   reason=message)
    check.validate()
    return check


def deliver_committed(runtime, now):
    """Deliver each side independently. A busy lock or failed read is retried by the observer."""
    results = {}
    for part in day_publication.PARTS:
        try:
            check = load_check(runtime, part, now)
            if check:
                results[part] = indicator.record_check(runtime.runtime_dir, check, now=now,
                                                       wait=False, publisher=runtime)
        except Exception as exc:
            # Never include report rows, raw exceptions or owner credentials.
            LOG.warning("Day indicator %s delivery unavailable (%s)", part, type(exc).__name__)
    return results


def after_publication(entrypoint, *, terminal=False):
    """A projection failure must never change a terminal publication or authorize a retry."""
    try:
        now = entrypoint.now_factory()
        deliver_committed(entrypoint.runtime, now)
        if terminal:
            # Even a crash before the first publication is a journal event.
            indicator.observe(entrypoint.runtime.runtime_dir, now, publisher=entrypoint.runtime)
    except Exception as exc:
        LOG.warning("Day indicator clock unavailable (%s)", type(exc).__name__)
