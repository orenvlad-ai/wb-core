"""Dated, roster-bound WB review counts shared by the window and History readers."""
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace

from packages.application.card_rating import normalize_rating_star_groups, rating_from_stars
from packages.application.web_vitrina_window_read_context import active_window_read_context


FIRST_DAY = "2026-10-05"
TOTAL_ROW = "TOTAL|avg_card_rating"
HISTORY_FILE = "rating_star_history_v1.json"


def rating_star_history_path(runtime_dir):
    return Path(runtime_dir) / HISTORY_FILE


def _distinct_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key in rating history")
    return result


def _report_end(day):
    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()


def _scope_totals(groups):
    return [sum(item["stars"][i] for item in groups.values()) for i in range(5)]


def _decode_history(raw):
    if len(raw) > 16 * 1024 * 1024:
        raise ValueError("rating history exceeds size limit")
    document = json.loads(raw, object_pairs_hook=_distinct_keys)
    if not isinstance(document, dict) or document.get("contract") != "rating_star_history_v1":
        raise ValueError("invalid rating history contract")
    days = document.get("days")
    if not isinstance(days, dict) or not days or min(days) != FIRST_DAY:
        raise ValueError("invalid rating history start")
    previous = date.fromisoformat(FIRST_DAY) - timedelta(days=1)
    for day, record in sorted(days.items()):
        current = date.fromisoformat(day)
        if current != previous + timedelta(days=1) or current.isoformat() != day:
            raise ValueError("non-contiguous rating history")
        previous = current
        if not isinstance(record, dict) or record.get("report_end") != _report_end(day):
            raise ValueError("invalid rating report end")
        measured = datetime.fromisoformat(record["observed_at"].replace("Z", "+00:00"))
        if measured.utcoffset() is None or measured.date() < current - timedelta(days=1):
            raise ValueError("invalid rating observation time")
        groups = normalize_rating_star_groups(record.get("groups"))
        if not groups or groups != record.get("groups") or any("|" in key for key in groups):
            raise ValueError("invalid rating history roster or star counts")
        account = record.get("account_stars")
        if (not isinstance(account, list) or len(account) != 5
                or any(type(x) is not int or x < 0 for x in account) or account != _scope_totals(groups)):
            raise ValueError("rating groups do not reconcile to the dated WB account proof")
    return document


def load_rating_star_history(path):
    return _decode_history(Path(path).read_bytes())


def history_days(runtime_dir, dates):
    if not any(day >= FIRST_DAY for day in dates):
        return {}
    path = rating_star_history_path(runtime_dir)
    context = active_window_read_context()
    if context is not None:
        raw = context.read_file_once(path)
    else:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raw = None
    if raw is None:
        return {}
    days = _decode_history(raw)["days"]
    return {day: days[day] for day in dates if day in days}


def rating_presentation(day, observed_at, stars, *, stale=False, period=None):
    value = rating_from_stars(stars)
    if stars is None:
        reason = "Нет подтверждённого распределения оценок WB для этого состава товаров."
    else:
        reason = (f"Накопленные оценки WB по {_report_end(day)} включительно. "
                  f"Сумма звёзд делится на количество оценок ({sum(stars)}).")
    if period:
        reason += f" Период запроса WB: {period['start']} — {period['end']}."
    if observed_at:
        reason += f" Наблюдение источника: {observed_at}."
    if stale:
        reason += " Использовано последнее подтверждённое наблюдение этой даты."
    return value, {"source": "wb_item_rating_star_counts", "source_as_of_date": day,
        "source_observed_at": observed_at, "source_request_period": period, "state": "unavailable" if value is None else "unconfirmed" if stale else "available",
        "tone": "warning" if stale else "neutral", "reason": reason, "quality_reason": reason,
        "quality_state": "missing" if stars is None else "undefined" if value is None else "stale" if stale else "exact",
        "completeness_state": "unknown_scope" if stars is None else "complete",
        "missing_sku_count": None if stars is None else 0}


def rating_history_cell(day, observed_at, stars):
    from packages.application.web_vitrina_view_model import _build_cell
    from packages.application.web_vitrina_compact_table import CELL_FIELDS
    from packages.application.web_vitrina_gravity_table_adapter import _renderer_id
    value, presentation = rating_presentation(day, observed_at, stars)
    cell = asdict(_build_cell(SimpleNamespace(id="date:"+day, value_type="decimal"),
        {"format": "rating", "values_by_date": {day: "" if value is None else value},
         "presentation_by_date": {day: presentation}}))
    cell["renderer_id"] = _renderer_id(cell_kind=cell["cell_kind"], formatter_id=cell["formatter_id"])
    return [cell[key] for key in CELL_FIELDS]


def dated_rating_results(runtime_dir, dates, total_presentation):
    """Historical authority is immutable. Forward results retain the source-day roster."""
    archive = history_days(runtime_dir, dates)
    result = {}
    for day in dates:
        if day in archive:
            observation = archive[day]
            groups = observation["groups"]
            expected = {key: item["nm_ids"] for key, item in groups.items()}
            measured = observation["observed_at"]
            stale = False
            period = None
        else:
            observation = total_presentation.get(day, {})
            if day < FIRST_DAY and not observation.get("rating_star_groups"):
                continue
            groups = normalize_rating_star_groups(observation.get("rating_star_groups"))
            expected = observation.get("rating_requested_groups") or {}
            if observation.get("rating_report_end") != _report_end(day) or not isinstance(expected, dict):
                groups, expected = {}, {}
            measured = observation.get("source_observed_at", "")
            stale = observation.get("rating_stale") is True or observation.get("quality_state") == "stale"
            period = observation.get("source_request_period")
        verified = {key: entry for key, entry in groups.items() if entry["nm_ids"] == expected.get(key)}
        scope = {key: rating_presentation(day, measured, entry["stars"], stale=stale, period=period)
                 for key, entry in verified.items()}
        complete = bool(expected) and set(verified) == set(expected)
        if observation.get("rating_formula") == "sellerRating.current":
            scope[None] = observation.get("seller_rating"), observation
        else:
            scope[None] = rating_presentation(day, measured, _scope_totals(verified) if complete else None, stale=stale, period=period)
        result[day] = scope
    return result


def apply_rating_total(rows, dates, results):
    projected = []
    for row in rows:
        if row.row_id != TOTAL_ROW:
            projected.append(row)
            continue
        values, presentation = dict(row.values_by_date), dict(row.presentation_by_date)
        for day in dates:
            if day in results:
                value, presentation[day] = results[day][None]
                values[day] = "" if value is None else value
        projected.append(replace(row, values_by_date=values, presentation_by_date=presentation))
    return projected
