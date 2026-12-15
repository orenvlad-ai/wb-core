"""One dated management tax on sales less returns, shared by Finance, Partner and Vitrina.

The schedule belongs to this WebCore business, like the V3/V4 parameters.
It is independent of WB settlement fields and of any particular SKU or operator.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from packages.business_time import current_business_date_iso

TABLE = "sheet_vitrina_v1_management_tax_parameter_versions"
KIND = "management_tax"
INITIAL = (("2025-12-29", "6.00"), ("2026-12-01", "8.00"))
HUNDRED = Decimal(100)


@dataclass(frozen=True)
class Rate:
    start: str
    percent: Decimal

    def public(self):
        return {"effective_from": self.start, "rate_pct": str(self.percent)}


@dataclass(frozen=True)
class Calendar:
    rates: tuple[Rate, ...]
    revision: int

    def at(self, day: str) -> Rate | None:
        return next((rate for rate in reversed(self.rates) if rate.start <= day), None)

    def public(self, today: str):
        active = self.at(today)
        return {"rates": [r.public() for r in self.rates], "revision": self.revision,
                "current": active.public() if active else None, "business_date": today,
                "next_date": (date.fromisoformat(today) + timedelta(days=1)).isoformat()}

    def partner(self, parameters):
        return {**parameters, "tax_rate_pct": str(self.rates[0].percent),
                "tax_effective_from": self.rates[0].start,
                "tax_rate_changes": [r.public() for r in self.rates[1:]]}


def initialize(runtime):
    """The WebCore service installs the shared calendar once.

    Offline tools opening a pre-upgrade archive retain its native versions.
    No report GET, legacy importer or historical replay initializes policy.
    """
    from contextlib import closing
    from packages.application.operator_policy import exists, readonly
    from packages.application.ready_publication import ensure_material_revisions
    from packages.application.registry_upload_db_backed_runtime import _connect
    with closing(readonly(runtime.db_path)) as reader:
        if exists(reader, TABLE):
            require_calendar(reader)
            return
    with closing(_connect(runtime.db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_schema(conn)
        ensure_material_revisions(conn)


def ensure_schema(conn):
    """Only the runtime schema owner calls this. Never create tables on report reads."""
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE}(
        revision INTEGER PRIMARY KEY, version_id TEXT NOT NULL UNIQUE,
        effective_date TEXT NOT NULL, rate_pct TEXT NOT NULL,
        created_at TEXT NOT NULL, created_by TEXT NOT NULL
    )""")
    for event in ("UPDATE", "DELETE"):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS management_tax_no_{event.lower()}
            BEFORE {event} ON {TABLE} BEGIN SELECT RAISE(ABORT,'immutable tax revision'); END""")
    if not conn.execute(f"SELECT 1 FROM {TABLE} LIMIT 1").fetchone():
        conn.executemany(f"INSERT INTO {TABLE} VALUES(?,?,?,?,?,?)", [
            (i, "initial_" + start, start, pct, "", "initial")
            for i, (start, pct) in enumerate(INITIAL, 1)
        ])


def _rate(start, percent):
    if not isinstance(start, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", start):
        raise ValueError("Укажите дату начала ставки.")
    try:
        date.fromisoformat(start)
    except ValueError as exc:
        raise ValueError("Проверьте дату начала ставки.") from exc
    if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", str(percent)):
        raise ValueError("Укажите ставку с точностью до сотых процента.")
    value = Decimal(str(percent))
    if not 0 <= value <= HUNDRED:
        raise ValueError("Ставка должна быть от 0 до 100%.")
    return Rate(start, value.quantize(Decimal(".01")))


def calendar(conn) -> Calendar | None:
    # Standalone legacy readers may open pre-migration images.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
        return None
    by_date = {}
    revision = 0
    for revision, start, pct in conn.execute(
        f"SELECT revision,effective_date,rate_pct FROM {TABLE} ORDER BY revision"
    ):
        by_date[start] = _rate(start, pct)
    if not by_date:
        raise ValueError("История налоговых ставок отсутствует.")
    return Calendar(tuple(by_date[key] for key in sorted(by_date)), revision)


def require_calendar(conn) -> Calendar:
    result = calendar(conn)
    if result is None:
        raise ValueError("Единые ставки налога ещё не загружены.")
    return result


def for_proxy(conn, day, parameters):
    """Keep the source-version identity for native publication receipts."""
    if parameters is None:
        return None
    schedule = calendar(conn)
    rate = schedule.at(day) if schedule else None
    if rate is None or parameters.tax_rate == rate.percent / HUNDRED:
        return parameters
    return replace(parameters, tax_rate=rate.percent / HUNDRED)


def _check_retained(params, rate):
    if params and rate and params.included_expense_rate - params.tax_rate + rate.percent / HUNDRED >= 1:
        raise ValueError("С учётом налога общие расходы витрины должны быть меньше 100%.")


def validate_new_parameters(conn, kind, params, block):
    """A later expense change must respect all scheduled rates in its interval."""
    from packages.application.operator_policy import NATIVE
    schedule = calendar(conn)
    if schedule is None:
        return
    start = params.effective_date
    end = conn.execute(
        f"SELECT MIN(effective_date) FROM {NATIVE[kind]} WHERE block_key=? AND effective_date>?",
        (block, start),
    ).fetchone()[0]
    active = schedule.at(start)
    if kind == "legacy_proxy" and active and params.tax_rate != active.percent / HUNDRED:
        raise ValueError("Ставка изменилась. Обновите параметры расчёта.")
    _check_retained(params, active)
    for rate in schedule.rates:
        if start < rate.start and (end is None or rate.start < end):
            _check_retained(params, rate)


def _validate_expenses(conn, schedule, rate):
    # V3 and V4 require a positive retained share for their costing models.
    from packages.application import calculation_parameters as v3, calculation_parameters_v4 as v4
    from packages.application.operator_policy import NATIVE, exists
    until = next((r.start for r in schedule.rates if r.start > rate.start), None)
    for kind, block, parse, fallback in (
        ("legacy_proxy", v3.PROXY_BLOCK_KEY, v3._parameters_from_row, v3.DEFAULT_PROXY_PARAMETERS),
        ("proxy_v4_tax", v4.PROXY_V4_BLOCK_KEY, v4._parameters_from_row, None),
    ):
        table = NATIVE[kind]
        params = fallback
        if exists(conn, table):
            row = conn.execute(
                f"SELECT * FROM {table} WHERE block_key=? AND effective_date<=? "
                "ORDER BY effective_date DESC,revision DESC,created_at DESC LIMIT 1",
                (block, rate.start),
            ).fetchone()
            if row is not None:
                params = parse(row)
            # Only the latest revision per future date will be effective.
            seen = set()
            for future in conn.execute(
                f"SELECT * FROM {table} WHERE block_key=? AND effective_date>? "
                "AND (? IS NULL OR effective_date<?) ORDER BY effective_date,revision DESC,created_at DESC",
                (block, rate.start, until, until),
            ):
                if future["effective_date"] not in seen:
                    _check_retained(parse(future), rate)
                    seen.add(future["effective_date"])
        _check_retained(params, rate)


def _validated(conn, schedule, today, body):
    if set(body) != {"effective_from", "rate_pct", "base_revision"}:
        raise ValueError("Проверьте поля ставки.")
    if type(body["base_revision"]) is not int or body["base_revision"] != schedule.revision:
        raise ValueError("Ставки изменились. Обновите историю и проверьте данные.")
    rate = _rate(body["effective_from"], body["rate_pct"])
    if rate.start <= today:
        raise ValueError("Выберите будущую дату. Ставки за начавшиеся периоды защищены.")
    old = schedule.at(rate.start)
    if old and old.percent == rate.percent:
        raise ValueError("Эта ставка уже действует на выбранную дату.")
    _validate_expenses(conn, schedule, rate)
    return rate


def prepare(conn, today, body):
    from packages.application.operator_policy import current_native
    rate = _validated(conn, require_calendar(conn), today, body)
    return {"payload": body, "effective_date": rate.start, "confirmation_date": today,
            "before": current_native(conn, KIND, rate.start)}


def save_accepted(conn, entry, operation_id):
    """Commit schedule, actor-bound receipt and exact source readback atomically.

    No heavy materialization is needed. Only future dates can change. Consumers
    resolve them at their own operation date, including during the next cycle.
    """
    from packages.application import operator_policy as policy
    row = conn.execute(f"SELECT * FROM {policy.TABLE} WHERE operation_id=?", (operation_id,)).fetchone()
    command = policy.command_from_row(row)
    old = require_calendar(conn)
    rate = _validated(conn, old, current_business_date_iso(entry.now_factory()), command.source["payload"])
    conn.execute(f"INSERT INTO {TABLE} VALUES(?,?,?,?,?,?)",
                 (old.revision + 1, operation_id, rate.start, str(rate.percent), row["accepted_at"], command.actor))
    policy.bind_native(conn, command, identity=operation_id, effective_date=rate.start)
    if require_calendar(conn).at(rate.start) != rate:
        raise ValueError("Не удалось подтвердить новую ставку.")
    native = policy.binding(conn, operation_id)
    proof = {"consumer": "management_tax_schedule_v1", "readback_verified": True,
             "exact_version": operation_id, "rate": rate.public()}
    policy._record_publication(conn, command, native, proof, row["accepted_at"])


def _amount(value: Any) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("missing amount") from exc
    if not result.is_finite():
        raise ValueError("invalid amount")
    return result


def finance_tax(schedule: Calendar, start: str, end: str, metrics, daily_rows):
    """Use signed operations from this report only. Old weeks lack daily detail."""
    revenue = _amount(metrics.get("net_revenue"))
    gross = _amount(metrics.get("revenue_before_returns"))
    refunds = _amount(metrics.get("returns_amount"))
    if gross - refunds != revenue:
        raise ValueError("gross_net_mismatch")
    bases: dict[Rate, Decimal] = {}
    if daily_rows is not None and not isinstance(daily_rows, (list, tuple)):
        raise ValueError("invalid_daily_rows")
    if daily_rows:
        seen = set()
        total_sales = total_returns = Decimal(0)
        for row in daily_rows:
            if not isinstance(row, Mapping):
                raise ValueError("invalid_daily_row")
            day = row.get("operation_date")
            amount = _amount(row.get("net_revenue_rub"))
            sales = _amount(row.get("sales_revenue_rub"))
            returns = _amount(row.get("returns_revenue_rub"))
            total_sales += sales
            total_returns += returns
            if sales - returns != amount:
                raise ValueError("daily_revenue_mismatch")
            if not day and sales == returns == 0:
                continue
            if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day or day in seen:
                raise ValueError("operation_date_unknown")
            seen.add(day)
            rate = schedule.at(day)
            if rate is None:
                raise ValueError("rate_missing")
            bases[rate] = bases.get(rate, Decimal(0)) + amount
        if (total_sales, total_returns) != (gross, refunds):
            raise ValueError("daily_gross_mismatch")
    if not bases:
        # Pre-day-detail weekly archives use a single rate for the entire
        # reporting interval. Missing evidence in newer projections is unsafe.
        if (gross or refunds) and metrics.get("profit_method_version") != (
            "wb_finance_profit_attributed_capitalization_v3_signed_deductions"
        ):
            raise ValueError("daily_breakdown_required")
        rate = schedule.at(start)
        if rate is None or rate != schedule.at(end) or (daily_rows and revenue):
            raise ValueError("daily_breakdown_required")
        bases[rate] = revenue
    if sum(bases.values()) != revenue:
        raise ValueError("report_revenue_mismatch")
    total = Decimal(0)
    parts = []
    for rate, amount in sorted(bases.items(), key=lambda item: item[0].start):
        subtotal = amount * rate.percent / HUNDRED
        total += subtotal
        parts.append({**rate.public(), "base_rub": str(amount), "tax_rub": str(subtotal)})
    return total, parts


def enrich_period(period, schedule, start, end):
    """Compute after-tax metrics on read, preserving original Finance evidence."""
    metrics = period.get("metrics")
    if not metrics:
        return
    from packages.application.wb_finance_weekly import _money_text, _ratio
    metrics.update(management_tax=None, profit_after_tax=None, margin_after_tax_pct=None)
    period["tax_breakdown"] = []
    if not schedule:
        period["tax_status"] = "schedule_missing"
        return
    try:
        revenue = _amount(metrics.get("net_revenue"))
        coverage = period.get("cost_coverage") or {}
        if not isinstance(coverage, Mapping):
            raise ValueError("invalid_coverage")
        rows = coverage.get("tax_daily_rows", coverage.get("daily_rows"))
        tax, parts = finance_tax(schedule, start, end, metrics, rows)
    except (ValueError, InvalidOperation):
        period["tax_status"] = "tax_base_unconfirmed"
        return
    period.update(tax_breakdown=parts, tax_status="calculated")
    metrics["management_tax"] = _money_text(tax)
    if metrics.get("profit_after_cogs") not in (None, ""):
        try:
            profit = _amount(metrics["profit_after_cogs"]) - tax
        except ValueError:
            return
        metrics.update(profit_after_tax=_money_text(profit),
                       margin_after_tax_pct=_money_text(_ratio(profit, revenue)))
