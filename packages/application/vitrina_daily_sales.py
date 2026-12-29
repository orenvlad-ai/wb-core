"""Informational WB gross sales without valuation. No closure or retry policy."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import sqlite3

from packages.application.vitrina_daily_sales_receipt import file_versions
from packages.application.sheet_vitrina_v1_our_wb_costs import (
    SALES_WITHOUT_COST_RUB_METRIC_KEY as SKU,
    TOTAL_SALES_WITHOUT_COST_RUB_METRIC_KEY as TOTAL,
)

CONTRACT = "wb_daily_sales_coverage_v1"
METRICS = {SKU, TOTAL}
# WB also labels these settlements «Продажа». Only a pair of explicit
# zeros proves that no sale units or gross sales belong in the breakdown.
ZERO_UNIT_SETTLEMENTS = (
    "Компенсация скидки по программе лояльности",
    "Возмещение за выдачу и возврат товаров на ПВЗ",
    "Коррекция компенсации скидки по программе лояльности",
    "Корректировка эквайринга",
)
REASONS = {
    "canonical_cost_table_missing": "Нет данных о складской себестоимости.",
    "canonical_cost_non_positive": "Нет положительной себестоимости на дату продажи.",
    "canonical_nm_id_unresolved": "В отчёте нет корректного артикула WB.",
    "operation_date_missing": "В отчёте нет даты операции.",
    "finance_identity_ambiguous": "Артикул соответствует нескольким товарам.",
    "finance_identity_unresolved": "Не удалось определить товар по артикулу.",
    "canonical_cost_exact_date_missing": "Нет себестоимости на дату продажи.",
    "wb_cost_coverage_incomplete": "Недостаточно данных для оценки товара на складе WB.",
}
MESSAGES = {
    "waiting": "Ожидается дневной отчёт WB.",
    "stale": "Расчёт устарел. Ожидается проверка новой версии.",
    "error": "Дневной расчёт неполон или не прошёл проверку.",
    "scope": "Нет подтверждённой разбивки для выбранных товаров.",
    "unknown": "Есть продажи с нераспознанным артикулом. Разбивка неполная.",
    "legacy": "В этой версии расчёта нет точных сумм по товарам.",
}


def fingerprint(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode()).hexdigest()


# Short-lived, read-only evidence from the cycle's existing Finance pass.
# Never persisted as a new closure condition or accepted from an HTTP caller.
_ADMISSION = ContextVar("daily_sales_admission", default=None)


@contextmanager
def publication_scope(evidence=None):
    token = _ADMISSION.set(evidence or {})
    try:
        yield
    finally:
        _ADMISSION.reset(token)


def _binding(block, row):
    return fingerprint([str(block.db_path.resolve()), block.seller_id, row["report_day"],
        row["pointer_batch"], row["pointer_hash"], row["pointer_count"], row["batch_id"],
        row["content_hash"], row["raw_row_count"], row["status"], row["aggregate_batch"],
        row["aggregate_hash"], row["aggregate_count"], row["classifier_version"], row["formula_version"],
        row["allocation_dependency_hash"], row["cost_source_hash"], row["cost_state_hash"],
        row["metrics_json"], row["coverage_json"]])


def source_files(runtime_dir):
    from packages.application.fbs_accounting_runtime import path as book_path
    from packages.application.storage_registry import StoreRegistry
    registry = StoreRegistry(runtime_dir)
    manifest = registry.load()
    databases = {registry.resolve(name, manifest=manifest) for name in ("operational", "finance_raw")}
    return str(registry.manifest_path), sorted(map(str, databases)), str(book_path(runtime_dir))


def source_stamp(runtime_dir):
    """A change alarm, never a substitute for Finance's semantic checks.

    Include the actual raw generation (which can be separate), valuation
    book and SQLite journals. Only the digest crosses the worker boundary.
    """
    try:
        return fingerprint(file_versions(*source_files(runtime_dir)))
    except (OSError, ValueError, RuntimeError):
        return None


def begin_admission(block):
    if _ADMISSION.get() is not None and not block.shared_cost_is_candidate:
        return source_stamp(block.runtime_dir)


def remember_admission(block, rows, checks, before):
    scope = _ADMISSION.get()
    if scope is None:
        return
    scope.clear()
    if not before or before != source_stamp(block.runtime_dir):
        return
    scope["_sources"] = before
    for row, admitted in zip(rows, checks):
        scope[row["report_day"]] = _binding(block, row) if admitted else ""


def current_admission():
    return _ADMISSION.get() or {}


def admission_for(block):
    admission = current_admission()
    if admission.get("_sources") and admission["_sources"] == begin_admission(block):
        return admission
    return {}


def _amount(value):
    if isinstance(value, str) and "_" in value:
        raise ValueError("invalid gross sales")
    result = Decimal(str(value))
    if not result.is_finite() or result < 0 or result > 10**14:
        raise ValueError("invalid gross sales")
    return result


def _units(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid sold quantity")
    return value


def legacy_invalid(detail):
    # The old writer discarded all items at the first zero-quantity sale.
    return isinstance(detail, dict) and len(detail) == 1 and detail.get("invalid") is True


class SalesBreakdown:
    """Collect alongside actual daily cost resolution, never infer from a net movement."""

    def __init__(self):
        self.buckets = defaultdict(lambda: [0, Decimal(0)])

    def observe(self, row, nm_id, resolution, revenue, qty):
        if resolution.get("status") != "resolved":
            reason = str(resolution.get("reason") or "canonical_cost_missing")
        elif (resolution.get("quality") == "management_estimate"
              or resolution.get("valuation_time_precision") == "date_only_frozen"):
            reason = "estimated"
        else:
            reason = "covered"
        code = str(row.get("vendorCode") or nm_id or row.get("sku") or "")[:100]
        bucket = self.buckets[(nm_id, code, reason)]
        bucket[0] += qty
        bucket[1] += revenue

    def finish(self, rows, batch, cost_state):
        # The general finance parser tolerates absent numeric fields. They are
        # not evidence of a zero-valued sale for this diagnostic.
        try:
            for row in rows:
                if str(row.get("docTypeName") or "").casefold() == "продажа":
                    qty = _amount(row.get("quantity"))
                    gross = _amount(row.get("retailPriceWithDisc"))
                    if qty == gross == 0 and row.get("sellerOperName") in ZERO_UNIT_SETTLEMENTS:
                        continue
                    if not qty or qty != int(qty):
                        return {"version": CONTRACT, "invalid": True}
        except (ValueError, InvalidOperation):
            return {"version": CONTRACT, "invalid": True}
        items = [[nm, code, reason, units, format(amount, "f")]
                 for (nm, code, reason), (units, amount) in sorted(self.buckets.items())]
        return {"version": CONTRACT, "items": items,
                "digest": fingerprint([CONTRACT, batch, cost_state, items])}


def _reconcile(items, metrics, coverage):
    gross = covered = missing = estimated = Decimal(0)
    units = uncovered = 0
    seen = set()
    for nm, code, reason, count, rub in items:
        if (not all(isinstance(v, str) for v in (nm, code, reason)) or not reason
                or not _units(count) or (nm, code, reason) in seen):
            raise ValueError("invalid daily item")
        seen.add((nm, code, reason))
        amount = _amount(rub)
        units += count
        gross += amount
        if reason in ("covered", "estimated"):
            covered += amount
            if reason == "estimated":
                estimated += amount
        else:
            missing += amount
            uncovered += count
    return (units == metrics["sales_qty"] and uncovered == coverage["uncovered_sales_units"]
            and gross == _amount(metrics["revenue_before_returns"])
            and missing == _amount(metrics[SKU]) and covered == _amount(coverage["covered_sales_revenue_rub"])
            and estimated == _amount(coverage["estimated_sales_revenue_rub"]))


def _complete_batch(block, reader, row):
    prefix = block._raw_pointer_table(reader).removesuffix("wb_finance_daily_pointers")
    raw = reader.execute(f"""SELECT content_hash,row_count,terminal_status
        FROM {prefix}wb_finance_daily_batches
        WHERE seller_id=? AND report_day=? AND batch_id=?""",
        (block.seller_id, row["report_day"], row["pointer_batch"])).fetchone()
    return bool(raw and tuple(raw) == (row["pointer_hash"], row["pointer_count"], 204)
                and row["pointer_count"] and row["week_start"] == row["week_end"] == row["report_day"]
                and row["formula_version"] is not None)


def recheck_legacy_sales(block, reader, row):
    """Recover a lost split only from the accepted raw rows and exact COGS decisions."""
    from packages.application.wb_finance_daily import _source_hash
    day = row["report_day"]
    coverage = json.loads(row["coverage_json"])
    if not legacy_invalid(coverage.get("vitrina_sales")) or not _complete_batch(block, reader, row):
        return None
    rows = [json.loads(item[0]) for item in reader.execute(
        """SELECT raw_json FROM wb_finance_daily_current_rows
            WHERE seller_id=? AND week_start=? AND week_end=? ORDER BY report_id,rrd_id""",
        (block.seller_id, day, day))]
    if len(rows) != row["raw_row_count"] or _source_hash(rows) != row["content_hash"]:
        return None
    sales = SalesBreakdown()
    cogs = block._calculate_cogs(reader, rows, date.fromisoformat(day), daily_sales=sales)
    if not (cogs["cost_state_hash"] == row["cost_state_hash"] == coverage["cost_state_hash"]):
        return None
    detail = sales.finish(rows, row["batch_id"], row["cost_state_hash"])
    if not detail.get("invalid") and not _reconcile(detail["items"], json.loads(row["metrics_json"]), coverage):
        return None
    coverage["vitrina_sales"] = detail
    return json.dumps(coverage, ensure_ascii=False, sort_keys=True)


def _fact(row):
    metrics = json.loads(row["metrics_json"])
    coverage = json.loads(row["coverage_json"])
    amount, units = _amount(metrics[SKU]), _units(coverage["uncovered_sales_units"])
    if (coverage["cost_state_hash"] != row["cost_state_hash"]
            or amount != _amount(coverage["uncovered_sales_revenue_rub"])
            or units != _units(metrics["units_without_cost"])
            or units + _units(coverage["covered_sales_units"]) != _units(metrics["sales_qty"])
            or amount + _amount(coverage["covered_sales_revenue_rub"]) != _amount(metrics["revenue_before_returns"])
            or _amount(coverage["estimated_sales_revenue_rub"]) != _amount(metrics["sales_with_estimated_cost_rub"])
            or coverage["profit_coverage_status"] != metrics["profit_coverage_status"]
            or metrics["profit_coverage_status"] not in ("complete", "partial", "estimated")
            or (units and metrics["profit_coverage_status"] != "partial")):
        return {"status": "error"}
    detail = coverage.get("vitrina_sales") or {}
    if isinstance(detail, dict) and detail.get("invalid"):
        return {"status": "stale" if legacy_invalid(detail) else "error"}
    items = None
    try:
        if (detail.get("version") == CONTRACT and _reconcile(detail["items"], metrics, coverage)
                and detail.get("digest") == fingerprint(
                    [CONTRACT, row["batch_id"], row["cost_state_hash"], detail["items"]])):
            items = detail["items"]
    except (ArithmeticError, TypeError, ValueError, KeyError, AttributeError):
        pass  # A missing SKU split cannot suppress an independently verified shop total.
    # Before this extension Finance kept counts per problem SKU, including
    # returns, but no exact SKU roubles. Preserve only the proven sale counts.
    legacy = []
    if items is None:
        try:
            legacy = [[str(r.get("nm_id") or ""), str(r.get("sku") or "")[:100],
                       str(r["reason"]), _units(r["sales_qty"]), None]
                      for r in coverage["problem_skus"] if r["sales_qty"]]
            if sum(i[3] for i in legacy) != units:
                legacy = []
        except (TypeError, KeyError, AttributeError, ValueError):
            legacy = []
    groups = defaultdict(list)
    for item in items or legacy:
        groups[item[0]].append(item)
    unknown = any(not nm.isdigit() or nm.startswith("0") for nm in groups)
    version = fingerprint([CONTRACT, row["report_day"], row["batch_id"], row["content_hash"],
        row["raw_row_count"], row["formula_version"], row["classifier_version"],
        row["cost_state_hash"], row["cost_source_hash"], row["status"], items, legacy, str(amount), units])
    return {"status": "accepted", "version": version, "batch": row["batch_id"],
            "report_preliminary": row["status"] == "loaded_preliminary",
            "amount": str(amount), "units": units, "items": items,
            "legacy": legacy, "groups": dict(groups), "unknown": unknown,
            "estimated": coverage["estimated_sales_revenue_rub"]}


def _admit(block, reader, row, dependency, snapshot, admission):
    if row["status"] == "waiting" and not row["pointer_batch"]:
        return {"status": "waiting"}
    if row["status"] not in ("completed", "loaded_preliminary"):
        return {"status": "error"}
    day = row["report_day"]
    if not _complete_batch(block, reader, row):
        return {"status": "stale"}
    if day in admission:
        if admission[day] != _binding(block, row):
            return {"status": "stale"}
    elif not block.projection_current(reader, row, dependency, snapshot):
        return {"status": "stale"}
    # The cost-source fingerprint includes every actual raw row and its bytes.
    fact = _fact(row)
    if fact["status"] == "accepted":
        fact["checked"] = admission.get(day) or _binding(block, row)
    return fact


def load_days(block, dates):
    """Writer only. Reuse Finance admission on a single operational + raw snapshot."""
    days = sorted(set(dates))
    if not days:
        return {}
    error = {"status": "error"}
    try:
        admission = admission_for(block)
        with closing(block._connect_daily_read(pin_cost=False)) as reader:
            reader.execute("BEGIN")
            rows = block.projection_rows(reader, dates=days)
            pointers = {r[0] for r in reader.execute(
                f"SELECT report_day FROM {block._raw_pointer_table(reader)} "
                "WHERE seller_id=? AND report_day BETWEEN ? AND ?",
                (block.seller_id, days[0], days[-1]))}
            result = {day: {"status": "stale" if day in pointers else "waiting"} for day in days}
            if not rows:
                return result
            from packages.application.canonical_wb_cost_resolver import CanonicalChannelCostSnapshot
            dependency = snapshot = None
            unchecked = [r for r in rows if r["report_day"] not in admission and r["pointer_batch"]]
            if unchecked:
                dependency = block._allocation_dependency_hash(reader, date.fromisoformat(days[0]))
                # An expired day often binds yesterday's allocation universe.
                # projection_current rejects that before touching valuation.
                # Any potentially current row still requires full revalidation.
                if any(r["allocation_dependency_hash"] == dependency for r in unchecked):
                    from packages.procedure_journal import span
                    with span("history_inputs", "daily_valuation"):
                        block._pin_active_cost()
                        snapshot = CanonicalChannelCostSnapshot.from_connection(reader)
            for row in rows:
                try:
                    result[row["report_day"]] = _admit(block, reader, row, dependency, snapshot, admission)
                except (ValueError, TypeError, ArithmeticError, KeyError, AttributeError, sqlite3.Error):
                    result[row["report_day"]] = error
            return result
    except Exception:
        # A failure of this optional read must never reject a READY publication.
        return dict.fromkeys(days, error)


def cell(fact, day, members=None):
    """None means shop. An empty or unknown group must never inherit its total."""
    status = fact.get("status", "waiting")
    evidence = {"contract": CONTRACT, "day": day, "status": status}
    amount = units = None
    note = MESSAGES.get(status, "")
    if status == "accepted":
        items = fact["items"]
        scope = None if members is None else set(map(str, members))
        unknown = fact.get("unknown", False)
        estimate = False
        if scope is None:
            selected = items or fact.get("legacy", [])
        elif "groups" in fact:
            selected = [item for nm in sorted(scope) for item in fact["groups"].get(nm, ())]
        else:
            selected = [item for item in items or [] if item[0] in scope]
        problems = [item for item in selected if item[2] not in ("estimated", "covered")]
        if scope is None:
            amount, units = float(fact["amount"]), fact["units"]
            if items is None:
                note = MESSAGES["legacy"]
            elif unknown:
                note = MESSAGES["unknown"]
            estimate = _amount(fact["estimated"]) > 0
        elif not scope or items is None:
            note = MESSAGES["scope"]
        elif unknown:
            note = MESSAGES["unknown"]
        else:
            amount = float(sum((_amount(item[4]) for item in problems), Decimal(0)))
            units = sum(item[3] for item in problems)
        estimate = estimate or fact.get("scope_estimated", False) or any(item[2] == "estimated" for item in selected)
        evidence.update(version=fact["version"], batch=fact["batch"], amount=amount, units=units,
            estimated=estimate, preliminary=fact["report_preliminary"],
            issues=[{"nm_id": nm, "sku": code, "units": qty, "rub": rub,
                     "reason": REASONS.get(reason, "Не удалось подобрать себестоимость на дату продажи.")}
                    for nm, code, reason, qty, rub in problems])
        if amount is None:
            status = "scope"
        elif amount > 0 or units:
            status = "missing_cost"
        elif note:
            status = "partial"
        elif estimate or fact["report_preliminary"]:
            status = "preliminary"
        else:
            status = "covered"
    evidence.update(status=status, note=note)
    reason = " ".join(part for part in (
        f"Без себестоимости — {units} шт." if units is not None else "",
        "Часть продаж оценена предварительно." if evidence.get("estimated") else "",
        "Отчёт предварительный." if evidence.get("preliminary") else "", note) if part)
    presentation = {"source": CONTRACT, "source_as_of_date": day,
        "state": "unavailable" if amount is None else "available",
        "tone": "warning" if status in ("missing_cost", "partial", "error", "stale", "scope") else "neutral",
        "reason": reason, "source_provenance": evidence}
    return amount, presentation


def bind_slots(runtime, live_sources, slots, config):
    """Exactly one local Finance read per derivation, outside source collection."""
    try:
        from packages.application.wb_finance_daily import daily_block_from_env
        facts = load_days(daily_block_from_env(runtime.runtime_dir), [s.column_date for s in slots])
    except Exception:
        facts = {s.column_date: {"status": "error"} for s in slots}
    ids = frozenset(x.nm_id for x in config)
    for slot in slots:
        lookup = live_sources.slot_lookups.get(slot.slot_key)
        if lookup is not None:
            lookup.daily_sales = facts[slot.column_date]
            lookup.daily_sales_roster = ids


def plan_presentation(rows, slots, evaluator):
    result = {}
    for row in rows:
        scope, key = row[1].split("|", 1)
        if key not in METRICS:
            continue
        for slot in slots:
            members = None if scope == "TOTAL" else [scope.removeprefix("SKU:")]
            _, details = evaluator.sales_cell(slot.slot_key, members)
            result.setdefault(row[1], {})[slot.column_date] = details
    return result


def ready_group(day, members, rows):
    """Fold only SKU evidence from the dated READY publication, never the shop amount."""
    proofs = {str(row.nm_id): row.presentation_by_date.get(day, {}).get("source_provenance", {})
              for row in rows if row.metric_key == SKU}
    scope = sorted(map(str, members)) if members is not None else []
    values = [proofs.get(nm, {}) for nm in scope]
    if (not values or any(item.get("contract") != CONTRACT or item.get("day") != day for item in values)
            or len({item.get("version") for item in values}) != 1):
        result = cell({"status": "scope"}, day)
    elif any(item.get("amount") is None for item in values):
        status = next(item["status"] for item in values if item.get("amount") is None)
        result = cell({"status": status}, day)
        result[1]["source_provenance"]["issues"] = [i for v in values for i in v.get("issues", ())]
    else:
        issues = [issue for v in values for issue in v.get("issues", ())]
        fact = {**values[0], "status": "accepted", "report_preliminary": values[0]["preliminary"],
                "items": [[i["nm_id"], i["sku"], i["reason"], i["units"], i["rub"]] for i in issues]}
        if any(v["estimated"] for v in values):
            fact["scope_estimated"] = True
        result = cell(fact, day, scope)
        result[1]["source_provenance"]["issues"] = issues
    result[1]["source_provenance"]["members"] = scope
    return result
