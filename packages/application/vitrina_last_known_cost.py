"""Read-only, same-SKU last-known cost estimates for bounded Vitrina history.

Only immutable, closed shared-cost days in the active accounting book are
eligible. The projection adds dated management-estimate cells to a ready plan;
it never projects quantities, capital, or TOTAL weighted unit cost.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
from typing import Any

from packages.application.fbs_accounting_runtime import load as load_book
from packages.application.fbs_snapshot_cost import fingerprint
from packages.application.shared_sku_cost import _validate as validate_shared_day
from packages.application.web_vitrina_management_history import SOURCE, data_sheet, digest

COST = "our_wb_unit_cost_rub"
DAILY_FROM = "2026-12-25"
DAILY_METHOD = "daily_previous_closed_wb_ff_v1"
PRICE_GAPS = frozenset({
    "wb_cost_coverage_incomplete", "no_inventory_weight_for_shared_cost",
    "shared_cost_exact_date_missing", "shared_cost_sku_missing",
    "component_capital_not_covered", "component_row_missing",
})


def _business_date(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("last_known_cost_date_invalid")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("last_known_cost_date_invalid")
    return value


def _positive_finite(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() and number > 0 else None


def previous_closed_cost(periods, *, effective_date, day, nm, reason, validated=None):
    """One reporting quote, never a new book price. Periods belong to one pinned book.

    Finance supplies an already validated immutable snapshot. The Ready builder
    passes a set to validate each selected raw period once per build.
    """
    if (reason not in PRICE_GAPS or day < max(DAILY_FROM, effective_date)
            or not nm.isdecimal() or int(nm) <= 0 or str(int(nm)) != nm):
        return None
    target = periods.get(day, {})
    if target.get("reason") or (target and target.get("business_date") != day):
        return None
    for prior in sorted(periods, reverse=True):
        if not effective_date <= prior < day:
            continue
        period = periods[prior]
        row = period.get("rows", {}).get(nm)
        if (period.get("business_date") != prior or period.get("status") != "closed"
                or period.get("reason") or not period.get("version_id") or not row
                or row.get("status") != "resolved" or str(row.get("nm_id")) != nm):
            continue
        if validated is not None and prior not in validated:
            validate_shared_day(period)
            validated.add(prior)
        # Frozen snapshots use mapping proxies, including nested components.
        data = json.loads(json.dumps(dict(row), default=dict))
        digest = data.pop("source_digest", None)
        unit = _positive_finite(data.get("unit_cost_rub"))
        if not unit or fingerprint(data) != digest:
            continue
        return {"method": DAILY_METHOD, "quality": "management_estimate", "nm_id": nm,
                "target_date": day, "reason": reason, "unit_cost_rub": format(unit, "f"),
                "source_as_of_date": prior, "source_day_version_id": period["version_id"],
                "source_digest": digest}
    return None


def bind_closed_costs(plan, book, days, *, connection=None):
    """Pin proxy operands separately from inventory, including when a date is absent."""
    from packages.application.web_vitrina_management_history import INVENTORY_SOURCE
    from packages.application.day_capital_sources import bound_capital
    meta = plan.metadata if plan.metadata is not None else {}
    sources = dict(meta.get("day_sources_v1", {}))
    rebound = False
    pinned = dict(meta.get("daily_closed_costs", {}))
    validated = set()
    for day in sorted(days):
        if day < DAILY_FROM or day not in plan.date_columns:
            continue
        pinned.pop(day, None)
        if (not book or not book.get("active") or book.get("publication_error")
                or day < book["effective_date"]):
            continue
        periods = book["shared_days"]
        period = periods.get(day)
        display = book["presentations"].get(day)
        binding = meta.get("fbs_accounting_bindings", {}).get(day)
        capital = sources.get(day, {}).get("own_product_capital")
        if period or display or binding:
            if (not period or period.get("reason") or not display or display.get("pending_documents")
                    or not binding or binding.get("source") != INVENTORY_SOURCE
                    or not binding.get("book_version") or binding.get("date") != day
                    or display["date"] != day or display["quality"] == "unavailable"
                    or display["version_id"] != binding.get("presentation_version")
                    or display["shared_cost_version"] != period["version_id"]):
                continue
            # A historical book refresh can invalidate the previous intake
            # binding without changing the shipment. Recheck it before pricing.
            if capital and capital.get("binding") != binding:
                if connection is None or not capital.get("binding") or not capital.get("fresh"):
                    continue
                capital = bound_capital(connection, day, capital, binding, book)
                sources[day] = {**sources[day], "own_product_capital": capital}
                rebound = True
            if capital and not capital.get("fresh"):
                continue
        sheet = next((s for s in plan.sheets if s.sheet_name == "DATA_VITRINA"), None)
        if not sheet:
            continue
        idx = plan.date_columns.index(day) + 2
        quotes = {}
        for row in sheet.rows:
            scope, _, metric = row[1].partition("|")
            if (not scope.startswith("SKU:") or metric != "orderCount" or len(row) <= idx
                    or not _positive_finite(row[idx])):
                continue
            nm = scope[4:]
            exact = period["rows"].get(nm) if period else None
            if exact and exact.get("status") != "missing":
                continue
            reason = exact.get("reason") if exact else (
                "shared_cost_sku_missing" if period else "shared_cost_exact_date_missing")
            quote = previous_closed_cost(periods, effective_date=book["effective_date"],
                day=day, nm=nm, reason=reason, validated=validated)
            if quote:
                quotes[nm] = quote
        if quotes:
            selection = {"binding": binding, "items": quotes}
            # An operator's archived column may have no daily source receipts.
            # Check the same intake proof before using an older quote. Carry
            # only the price evidence, never invent a warehouse observation.
            if binding and capital is None and connection is not None:
                try:
                    checked = bound_capital(connection, day, {"requested_nm_ids": []}, binding, book)
                except (KeyError, ValueError, TypeError, ArithmeticError):
                    continue
                if not checked.get("fresh"):
                    continue
                if checked.get("preliminary"):
                    selection["intake"] = {k: checked[k] for k in ("binding", "fresh", "preliminary")}
            pinned[day] = selection
    if rebound:
        meta = {**meta, "day_sources_v1": sources}
    if pinned or "daily_closed_costs" in meta:
        meta = {**meta, "daily_closed_costs": pinned}
    return replace(plan, metadata=meta) if meta is not plan.metadata else plan


def proxy_quote(meta, day, scope, cell):
    from packages.application.fbo_forward_cost_consumers import effects_for_day
    from packages.application.web_vitrina_management_history import INVENTORY_SOURCE
    nm = scope.removeprefix("SKU:")
    source = meta.get("daily_closed_costs", {}).get(day, {})
    quote = source.get("items", {}).get(nm)
    binding = meta.get("fbs_accounting_bindings", {}).get(day)
    if not quote:
        return None
    try:
        prior = _business_date(quote.get("source_as_of_date"))
    except ValueError:
        return None
    if (day < DAILY_FROM or binding != source.get("binding")
            or quote.get("method") != DAILY_METHOD or quote.get("target_date") != day
            or quote.get("nm_id") != nm or not quote.get("source_digest")
            or not quote.get("source_day_version_id") or prior >= day
            or quote.get("quality") != "management_estimate" or quote.get("reason") not in PRICE_GAPS
            or not _positive_finite(quote.get("unit_cost_rub"))
            or effects_for_day(meta.get("fbo_forward_cost_epochs", []), nm, day)):
        return None
    if binding:
        if (cell.get("source") != INVENTORY_SOURCE or cell.get("source_as_of_date") != day
                or cell.get("candidate_only") is not False or cell.get("state") != "unavailable"
                or cell.get("management_value") not in ("", None)
                or not binding.get("presentation_version")
                or cell.get("source_version_id") != binding["presentation_version"]):
            return None
    elif cell or quote["reason"] != "shared_cost_exact_date_missing":
        return None
    return quote


def estimate_label(quote):
    return f'Оценка по цене WB+ФФ этого артикула за {quote["source_as_of_date"]}.'


def display_closed_costs(rows, metadata, dates):
    """Label only an empty SKU cell after all inventory and group calculations."""
    pinned = metadata.get("daily_closed_costs", {})
    if not pinned:
        return rows
    eligible = pinned.keys() & set(dates)
    result = []
    for row in rows:
        if row.scope_kind == "SKU" and row.metric_key == COST:
            scope = row.row_id.partition("|")[0]
            for day in eligible:
                if row.values_by_date.get(day) not in ("", None):
                    continue
                proof = metadata["server_cell_presentation"].get(scope + "|proxy_profit_4_rub", {}).get(day, {})
                original = row.presentation_by_date.get(day, {})
                quote = proxy_quote(metadata, day, scope, original)
                if not quote or proof.get("evidence", {}).get("closed_cost") != quote:
                    continue
                unit = quote["unit_cost_rub"]
                detail = original.get("reason") or ""
                if detail.startswith("Оценка недоступна: нет согласованных данных."):
                    detail = "Точная цена на дату отчёта недоступна."
                reason = " ".join(filter(None, [estimate_label(quote), detail]))
                cell = {**{k: original[k] for k in ("completeness_state", "missing_sku_count", "quality_reason")
                           if k in original},
                        "source": DAILY_METHOD, "source_as_of_date": quote["source_as_of_date"],
                        "target_date": day, "source_provenance": quote, "management_value": unit,
                        "tone": "warning", "state": "unconfirmed", "quality_state": "management_estimate",
                        "quality_label": "Управленческая оценка", "reason": reason}
                row = replace(row, values_by_date={**row.values_by_date, day: float(unit)},
                              presentation_by_date={**row.presentation_by_date, day: cell})
        result.append(row)
    return result


def capture_source(runtime_dir: str | Path, *, dates: list[str], bundle_version: str) -> dict[str, Any]:
    """Capture same-SKU costs as of each requested date from closed book days.

    The canonical loader verifies the full revision and immutable blob digests
    in the isolated accounting store. The enclosing book version is not
    included in source identity, so an unrelated current-day revision cannot
    change the digest of unchanged historical choices.
    """
    requested = sorted(set(_business_date(day) for day in dates))
    if not requested or len(requested) > 31 or not isinstance(bundle_version, str) or not bundle_version:
        raise ValueError("last_known_cost_scope_invalid")
    book, _current_book_version = load_book(runtime_dir)
    if book is None or book.get('active') is not True:
        raise ValueError('last_known_cost_accounting_book_inactive')
    max_day = requested[-1]
    error = book.get('publication_error') or {}
    if not isinstance(error, dict):
        raise ValueError('last_known_cost_publication_error_invalid')
    invalid_from = error.get('invalid_from_date')
    if invalid_from is not None:
        _business_date(invalid_from)
    effective_date = _business_date(book['effective_date'])
    shared_days: dict[str, tuple[str, dict[str, Any]]] = {}
    for raw_day, period in sorted(book['shared_days'].items()):
        day = _business_date(raw_day)
        if day > max_day or day < effective_date or (invalid_from and day >= invalid_from):
            continue
        if period.get('business_date') != day or period.get('status') != 'closed':
            continue
        try:
            validate_shared_day(period)
        except Exception as exc:
            raise ValueError('last_known_cost_shared_day_invalid') from exc
        shared_days[day] = (fingerprint(period), period)

    costs_by_date: dict[str, dict[str, Any]] = {}
    choices: dict[str, Any] = {}
    for target_day in requested:
        available_days = [day for day in shared_days if day <= target_day]
        sku_ids = sorted({str(nm) for day in available_days
                          for nm in shared_days[day][1].get("rows", {})}, key=int)
        chosen: dict[str, Any] = {}
        for nm_id in sku_ids:
            for source_day in reversed(available_days):
                blob_digest, period = shared_days[source_day]
                row = period.get("rows", {}).get(nm_id)
                if not isinstance(row, dict) or row.get("status") != "resolved":
                    continue
                # Treat malformed per-row evidence as unusable; never chain an
                # estimate from this module or substitute another SKU.
                expected_row_digest = fingerprint({k: v for k, v in row.items() if k != "source_digest"})
                if row.get("source_digest") != expected_row_digest:
                    continue
                unit_cost = _positive_finite(row.get("unit_cost_rub"))
                if unit_cost is None:
                    continue
                candidate = {
                    "management_value": format(unit_cost, "f"),
                    "source_as_of_date": source_day,
                    "source_day_version_id": period.get("version_id"),
                    "source_digest": row["source_digest"],
                    "source_book_blob_digest": blob_digest,
                    "source_row_status": "resolved",
                }
                chosen[f"SKU:{nm_id}|{COST}"] = candidate
                break
        costs_by_date[target_day] = chosen
        choices[target_day] = chosen

    source_identity = {"source_kind": "last_known_as_of", "dates": requested,
                       "bundle_version": bundle_version, "choices": choices}
    return {**source_identity,
            "snapshot_id": "last-known-cost:" + digest(source_identity),
            "costs_by_date": costs_by_date}


def project_costs(plan: dict[str, Any], *, dates: list[str], source: dict[str, Any],
                  operation_id: str) -> dict[str, Any]:
    """Fill only blank SKU cost cells with their captured same-SKU source."""
    requested = sorted(set(_business_date(day) for day in dates))
    if (not requested or source.get("source_kind") != "last_known_as_of"
            or source.get("dates") != requested or not isinstance(operation_id, str) or not operation_id):
        raise ValueError("last_known_cost_source_scope_invalid")
    working = json.loads(json.dumps(plan, ensure_ascii=False))
    sheet = data_sheet(working)
    rows = {str(row[1]): row for row in sheet.get("rows", []) if isinstance(row, list) and len(row) > 1}
    costs_by_date = source.get("costs_by_date")
    if not isinstance(costs_by_date, dict):
        raise ValueError("last_known_cost_choices_invalid")
    presentation = working.setdefault("metadata", {}).setdefault("server_cell_presentation", {})
    changes, remaining = [], []
    for day in requested:
        if day not in sheet.get("header", []):
            continue
        index = sheet["header"].index(day)
        choices = costs_by_date.get(day, {})
        if not isinstance(choices, dict):
            raise ValueError("last_known_cost_choices_invalid")
        for row_id in sorted(key for key in rows if key.startswith("SKU:") and key.endswith("|" + COST)):
            row = rows[row_id]
            before = row[index] if len(row) > index else ""
            if before not in ("", None):
                continue
            candidate = choices.get(row_id)
            if candidate is None:
                remaining.append({"date": day, "row_id": row_id, "reason": "no_prior_or_same_closed_resolved_cost"})
                continue
            source_day = _business_date(candidate.get("source_as_of_date"))
            number = _positive_finite(candidate.get("management_value"))
            if source_day > day or number is None:
                remaining.append({"date": day, "row_id": row_id, "reason": "invalid_last_known_cost_candidate"})
                continue
            value = float(number)
            while len(row) <= index:
                row.append("")
            reason = (f"Управленческая оценка: последняя известная себестоимость этого SKU "
                      f"из закрытого дня {source_day}; складские остатки не оценивались.")
            provenance = {
                "source": SOURCE,
                "state": "unconfirmed",
                "tone": "warning",
                "quality_state": "management_estimate",
                "quality_label": "Управленческая оценка",
                "reason": reason,
                "quality_reason": reason,
                "management_value": format(number, "f"),
                "source_as_of_date": source_day,
                "target_date": day,
                "source_snapshot_id": source.get("snapshot_id"),
                "source_bundle_version": source.get("bundle_version"),
                "source_day_version_id": candidate.get("source_day_version_id"),
                "source_digest": candidate.get("source_digest"),
                "source_book_blob_digest": candidate.get("source_book_blob_digest"),
                "operation_id": operation_id,
                "evidence": {"selection_method": "latest_same_sku_closed_resolved_on_or_before_target",
                             "source_row_status": "resolved"},
            }
            row[index] = value
            presentation.setdefault(row_id, {})[day] = provenance
            changes.append({"date": day, "row_id": row_id, "before": before,
                            "after": value, "provenance": provenance})
    return {"plan": working, "changes": changes, "remaining": remaining}


class ApprovedEstimateCostSnapshot:
    """Pinned reporting overlay; never writes or invents inventory/book facts."""

    def __init__(self, exact, cells, intake=None):
        self.exact = exact
        self.cells = json.loads(json.dumps(cells))
        self.intake = intake or {}
        self.version_id = fingerprint({'exact': exact.version_id, 'approved_estimates': self.cells,
                                       **({'intake': self.intake} if self.intake else {})})

    def __getattr__(self, name):
        return getattr(self.exact, name)

    def metadata(self):
        policies = {}
        if self.cells:
            policies['management_estimate_policy'] = 'explicit_applied_same_sku_closed_cost_v1'
        if self.intake:
            policies['fbo_sale_estimate_policy'] = 'dated_initial_fbo_sale_v1'
        return {**self.exact.metadata(), 'version_id': self.version_id, **policies}

    def resolve(self, *, nm_id, operation_date):
        resolved = self.exact.resolve(nm_id=nm_id, operation_date=operation_date)
        if resolved.get('status') == 'resolved':
            return resolved
        if resolved.get('reason') == 'wb_cost_coverage_incomplete':
            offers = self.intake.get(operation_date.isoformat(), {}).get(str(nm_id))
            if offers:
                # Pin every eligible giId in both the weekly handoff and daily source
                # hash. Only an individual sale can select its own offer.
                return {**resolved, 'source_digest': fingerprint([resolved['source_digest'], offers])}
        # Do not override invalid identity, invalidated books or unresolved
        # exact-day components. Only a genuinely absent day/SKU is eligible.
        if resolved.get('reason') not in {'shared_cost_exact_date_missing', 'shared_cost_sku_missing'}:
            return resolved
        cell = self.cells.get(str(nm_id), {}).get(operation_date.isoformat())
        if cell is None:
            return resolved
        return {**resolved, 'status': 'resolved', 'reason': '',
                'unit_cost_rub': cell['management_value'],
                'quality': 'management_estimate', 'projection_quality': 'management_estimate',
                'selection_method': 'explicit_applied_same_sku_closed_cost',
                'canonical_source_date': cell['source_as_of_date'],
                'canonical_source_version': cell['source_day_version_id'],
                'canonical_source_identity': cell['operation_id'] + ':' + fingerprint(cell),
                'source_digest': fingerprint(cell)}


def _approved_cost_cell(periods, *, nm, day, cell, invalid_from=None):
    """Revalidate an explicitly applied estimate against its closed source."""
    if not isinstance(cell, dict) or (invalid_from and day >= invalid_from):
        return False
    source_day = cell.get('source_as_of_date', '')
    evidence = cell.get('evidence')
    if (cell.get('source') != SOURCE or cell.get('quality_state') != 'management_estimate'
            or cell.get('target_date') != day or not cell.get('operation_id')
            or not str(cell.get('source_snapshot_id', '')).startswith('last-known-cost:')
            or not isinstance(evidence, dict)
            or evidence.get('selection_method') != 'latest_same_sku_closed_resolved_on_or_before_target'
            or not isinstance(source_day, str) or source_day > day or source_day not in periods):
        return False
    period = periods[source_day]
    row = period['rows'].get(nm)
    amount = _positive_finite(cell.get('management_value'))
    return (period['status'] == 'closed' and row is not None and row['status'] == 'resolved'
            and cell.get('source_day_version_id') == period['version_id']
            and cell.get('source_digest') == row['source_digest']
            and amount is not None and amount == _positive_finite(row['unit_cost_rub']))


def restore_revision_cost_estimates(rows, *, plan, book, day, business_date, bundle_version):
    """Keep approved past SKU cost estimates when the native revision has none.

    Called only after the source-validated historical inventory overlay. Exact
    native costs, quantities, capital, TOTAL and economics retain their owners.
    """
    if day >= business_date:
        return rows
    periods = book['shared_days']
    invalid_from = (book.get('publication_error') or {}).get('invalid_from_date')
    presentation = dict(plan.metadata or {}).get('server_cell_presentation', {})
    result = []
    for row in rows:
        cell = presentation.get(row.row_id, {}).get(day, {})
        if (row.scope_kind == 'SKU' and row.metric_key == COST and day in row.values_by_date
                and row.values_by_date[day] in ('', None)
                and isinstance(cell, dict)
                and cell.get('source_bundle_version') == bundle_version
                and _approved_cost_cell(periods, nm=str(row.nm_id), day=day, cell=cell, invalid_from=invalid_from)
                and cell['source_as_of_date'] >= book['effective_date']
                and cell.get('source_book_blob_digest') == fingerprint(periods[cell['source_as_of_date']])):
            row = replace(row, values_by_date={**row.values_by_date, day: float(cell['management_value'])},
                presentation_by_date={**row.presentation_by_date, day: dict(cell)})
        result.append(row)
    return result


def approved_reporting_snapshot(exact, conn, *, runtime_dir=None):
    """Read only applied Vitrina estimates, and revalidate their closed source."""
    if exact is None:
        return None
    from packages.application.web_vitrina_management_history import load_presentations
    from packages.application.dependency_proof import check_deadline
    check_deadline()
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'registry_upload_current_state', 'sheet_vitrina_v1_ready_snapshots'} <= tables:
        return exact
    state = conn.execute('SELECT bundle_version FROM registry_upload_current_state WHERE slot=1').fetchone()
    if state is None or not exact._days:
        return exact
    cells = load_presentations(conn, bundle_version=state[0], dates=None, cost_only=True)
    approved = {}
    for key, by_date in cells.items():
        check_deadline()
        if not key.startswith('SKU:') or not key.endswith('|' + COST):
            continue
        nm = key[4:].split('|')[0]
        for day, cell in by_date.items():
            check_deadline()
            if _approved_cost_cell(exact._days, nm=nm, day=day, cell=cell,
                                   invalid_from=getattr(exact, 'invalid_from_date', None)):
                approved.setdefault(nm, {})[day] = cell
    return _reporting_overlay(exact, approved, conn, runtime_dir)


def _reporting_overlay(exact, approved, conn, runtime_dir):
    from packages.application.fbo_intake_reporting import dated_supplies
    intake = dated_supplies(exact, conn, runtime_dir) if runtime_dir else {}
    return ApprovedEstimateCostSnapshot(exact, approved, intake) if approved or intake else exact
