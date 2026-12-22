"""Explicit repair of late WB observations and dependent management cells.

The two previews have different targets. Recovery can only insert missing
observations. Publication reads accepted inputs and never edits READY plans.
"""
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import sqlite3
import time
from types import SimpleNamespace

from apps.production_apply_contract import AmbiguousSubmit
from apps.web_vitrina_web_source_publication import (
    WebSourcePublicationAdapter, digest, durable_json, readonly,
)
from packages.application import sheet_vitrina_v1_buyout_percent as buyout
from packages.application import calculation_parameters_v4 as v4
from packages.application.web_vitrina_source_history_repair import BUYOUT_MODE as MODE, project_estimates
from packages.business_time import current_business_date_iso

OBSERVATION = buyout.BUYOUT_OBSERVATION_SOURCE_KEY


def _dates(days, today):
    if (not 1 <= len(days) <= 31 or days != sorted(set(days))
            or any(date.fromisoformat(d).isoformat() != d or d < buyout.ESTIMATED_BUYOUT_FROM
                   or d >= today for d in days)):
        raise ValueError("buyout-repair-date-scope")


def collect_reports(rosters, *, source=None, wait=time.sleep):
    """Fetch once before preview. Never hit WB during submit or readback."""
    from packages.adapters.sf_period_block import HttpBackedSfPeriodSource
    from packages.contracts.sf_period_block import SfPeriodRequest
    source = source or HttpBackedSfPeriodSource()
    today = current_business_date_iso(datetime.now(timezone.utc))
    _dates(sorted(rosters), today)
    result = {}
    for day, ids in sorted(rosters.items()):
        if (not ids or ids != sorted(set(ids)) or any(type(n) is not int or n <= 0 for n in ids)
                or not buyout.buyout_snapshot_is_mature(snapshot_date=day, today=date.fromisoformat(today))):
            raise ValueError("buyout-repair-request-invalid")
        if result:
            wait(22)
        report = source.fetch(SfPeriodRequest(snapshot_type="sf_period", snapshot_date=day, nm_ids=ids))
        result[day] = report
    return result


def _reader(db, conn):
    def load(*, source_key, snapshot_date):
        row = conn.execute("SELECT captured_at,payload_json FROM temporal_source_snapshots "
                           "WHERE source_key=? AND snapshot_date=?", (source_key, snapshot_date)).fetchone()
        return (json.loads(row[1]), row[0]) if row else (None, None)
    # No lazy schema creation, registry fallback or use of today's roster.
    return SimpleNamespace(db_path=db, load_temporal_source_snapshot=load,
                           load_current_state=lambda: SimpleNamespace(config_v2=[]))


def _observation(day, ids, report, orders, now):
    additional = report.get("additionalErrors")
    if isinstance(additional, dict) and set(additional) == {"errors"}:
        additional = additional["errors"]
    if report.get("error") or report.get("errorText") or additional:
        raise ValueError("buyout-repair-error-envelope")
    stamp = datetime.fromisoformat(report["observation"]["source_observed_at"])
    if (not stamp.tzinfo or stamp > now or report.get("snapshot_date") != day
            or report["observation"].get("batch_count") != 1 or report["requested_nm_ids"] != ids
            or report["observation"]["requested_nm_ids"] != ids or ids != sorted(set(ids))
            or not set(map(int, orders["order_counts"])) <= set(ids)
            or not set(orders.get("expected_nm_ids", ())) <= set(ids)):
        raise ValueError("buyout-repair-unbound-response")
    at = stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    items = []
    for row in report["data"]["products"]:
        nm = row["product"]["nmId"]
        selected = row["statistic"]["selected"]
        qty = selected["orderCount"]
        rate = selected["conversions"]["buyoutPercent"]
        if (selected["period"] != {"start": day, "end": day}
                or type(qty) is not int or qty < 0 or type(rate) not in (int, float) or not 0 <= rate <= 100):
            raise ValueError("buyout-repair-invalid-pair")
        items.extend(dict(date=day, nm_id=nm, metric=k, value=v)
                     for k, v in (("orderCount", qty), ("buyoutPercent", rate / 100)))
    payload = dict(kind="success", date_from=day, date_to=day, items=items, count=len(items),
                   requested_nm_ids=ids, order_scope_version=orders["version"], observation_only=True,
                   source="sf_period", source_sha256=digest(report))
    pairs = buyout.estimate_pairs(day, orders, payload, at, observation=True)
    if not pairs:
        raise ValueError("buyout-repair-insufficient-agreement")
    return dict(captured_at=at, payload=payload, agreement=str(next(iter(pairs.values())).agreement))


class BuyoutObservationRecovery:
    """Append only the exact, explicitly reviewed missing dates under a held pause."""

    @staticmethod
    def target(request, operation_id):
        from apps.production_apply_launcher import validate_operation
        if validate_operation(operation_id) != operation_id:
            raise ValueError("buyout-repair-operation-id")
        runtime, db = WebSourcePublicationAdapter().target(request)
        return runtime, db, runtime / "evidence" / (operation_id + ".buyout-before.json")

    def build(self, request, db, conn):
        now = datetime.now(timezone.utc)
        days = request["dates"]
        _dates(days, current_business_date_iso(now))
        reports = request["reports"]
        rosters = request["audited_nm_ids_by_date"]
        if (sorted(reports) != days or sorted(rosters) != days or digest(reports) != request["source_sha256"]):
            raise ValueError("buyout-repair-report-drift")
        runtime = _reader(db, conn)
        proposed = {}
        for day in days:
            orders = buyout.original_order_scope(runtime, day)
            if (runtime.load_temporal_source_snapshot(source_key=OBSERVATION, snapshot_date=day)[0] is not None
                    or buyout.management_buyout_day(runtime, day, orders)):
                raise ValueError("buyout-repair-already-covered")
            proposed[day] = _observation(day, rosters[day], reports[day], orders, now)
        return dict(request_sha256=digest(request), rows=proposed,
                    before={d: [None, r["payload"]["order_scope_version"]] for d, r in proposed.items()})

    def preview(self, request, operation_id):
        _, db, journal = self.target(request, operation_id)
        if journal.exists():
            plan = json.loads(journal.read_text())
            if plan["request_sha256"] != digest(request):
                raise ValueError("buyout-repair-operation-reused")
        else:
            with readonly(db) as conn:
                plan = self.build(request, db, conn)
        return dict(operation_id=operation_id, target=str(db), candidate=plan,
                    scope=dict(source=OBSERVATION, agreement={d: r["agreement"] for d, r in plan["rows"].items()}),
                    prestate_sha256=digest(plan["before"]), candidate_sha256=digest(plan),
                    recovery=dict(kind="insert-only-observations", path=str(journal)))

    def apply(self, request, operation_id, preview):
        from apps.web_vitrina_source_history_repair import WebSourceHistoryRepairAdapter
        runtime, db, journal = self.target(request, operation_id)
        try:
            with WebSourceHistoryRepairAdapter().admission(request, runtime), closing(
                    sqlite3.connect(db.as_uri() + "?mode=rw", uri=True, timeout=30)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                if journal.exists() or self.target(request, operation_id) != (runtime, db, journal):
                    raise ValueError("buyout-repair-submit-drift")
                plan = self.build(request, db, conn)
                if digest(plan) != preview["candidate_sha256"]:
                    raise ValueError("buyout-repair-cas-drift")
                journal.parent.mkdir(mode=0o700, exist_ok=True)
                durable_json(journal, plan)
                conn.executemany("INSERT INTO temporal_source_snapshots "
                                 "(source_key,snapshot_date,captured_at,payload_json) VALUES (?,?,?,?)",
                                 [(OBSERVATION, d, r["captured_at"], json.dumps(r["payload"], allow_nan=False))
                                  for d, r in plan["rows"].items()])
            return dict(operation_id=operation_id, disposition="submitted")
        except Exception:
            if journal.exists():
                raise AmbiguousSubmit("buyout-repair-readback-required") from None
            raise

    def readback(self, request, operation_id):
        _, db, journal = self.target(request, operation_id)
        if not journal.exists():
            return dict(operation_id=operation_id, state="not_submitted")
        plan = json.loads(journal.read_text())
        with readonly(db) as conn:
            reader = _reader(db, conn)
            days = request["dates"]
            ok = (plan.get("request_sha256") == digest(request) and bool(days)
                  and sorted(plan.get("rows", {})) == sorted(plan.get("before", {})) == days
                  and sorted(request["reports"]) == days and all(
                      reader.load_temporal_source_snapshot(source_key=OBSERVATION, snapshot_date=d)
                      == (r["payload"], r["captured_at"])
                      and r["payload"]["source_sha256"] == digest(request["reports"][d])
                      and plan["before"][d] == [None, r["payload"]["order_scope_version"]]
                      and buyout.original_order_scope(reader, d)["version"] == r["payload"]["order_scope_version"]
                      for d, r in plan["rows"].items()))
        return dict(operation_id=operation_id, state="applied" if ok else "ambiguous")


def _proxy_operand(reader, day):
    # Reconstruct the eligible week at D. Late reports may be recovered today.
    # Keep the exact expenses, tax and SKU operands used on D.
    old = v4.load_proxy_v4_parameters_for_date(runtime=reader, effective_date=day)
    if old is None:
        raise ValueError("buyout-repair-missing-dated-proxy")
    as_of = date.fromisoformat(day)
    for start, end in reversed(buyout.three_closed_week_keys(as_of)):
        if (start < buyout.ESTIMATED_BUYOUT_FROM or end < old.source_window_to
                or date.fromisoformat(end) > buyout.trusted_buyout_cutoff(as_of)):
            continue
        days = [(date.fromisoformat(start) + timedelta(days=n)).isoformat() for n in range(7)]
        week = buyout.management_buyout_week(reader, days)
        if week["status"] != "ready":
            continue
        if end == old.source_window_to and (not old.buyout_dates
                or not set(old.buyout_dates) < set(week["included_dates"])):
            break
        return old, week
    raise ValueError("buyout-repair-no-newer-week")


def accepted_reports(request):
    _, db = WebSourcePublicationAdapter().target(request)
    today = current_business_date_iso(datetime.now(timezone.utc))
    days = request["dates"]
    _dates(days, today)
    daily, proxy = set(request["buyout_dates"]), set(request["proxy_dates"])
    if daily | proxy != set(days) or sorted(request["audited_nm_ids_by_date"]) != days:
        raise ValueError("buyout-repair-scope-mismatch")
    reports = {}
    with readonly(db) as conn:
        reader = _reader(db, conn)
        for day in days:
            data = reports[day] = {}
            if day in daily:
                orders = buyout.original_order_scope(reader, day)
                pairs = buyout.management_buyout_day(reader, day, orders)
                if (not pairs or not buyout.buyout_snapshot_is_mature(
                        snapshot_date=day, today=date.fromisoformat(today))):
                    raise ValueError("buyout-repair-missing-report")
                data.update(pairs=pairs, version=orders["version"])
            if day in proxy:
                data["proxy"] = _proxy_operand(reader, day)
    authority = {k: request[k] for k in ("runtime_sha", "storage_manifest_sha256",
                                         "runtime_contract_sha256", "supplier_identity_sha256")}
    authority.update(kind=MODE, request_sha256=digest(request),
                     accepted_report_sha256_by_date={d: digest(r) for d, r in reports.items()})
    authority["proxy_weeks"] = {
        d: {k: r["proxy"][1][k] for k in ("week_start", "week_end", "covered_day_count", "weighted_average_pct",
                                          "included_dates", "order_count_weight")}
        for d, r in reports.items() if "proxy" in r}
    return authority, reports
