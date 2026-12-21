"""Published SPP. Raw observations keep their own source, calendar day and time."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
import json
import sqlite3
from statistics import median
from types import SimpleNamespace

from packages.application import wb_buyer_authenticated_observations as auth
from packages.application.sheet_vitrina_v1_cycle_guest import SOURCE as GUEST_SOURCE

GUEST = "guest_spp"
COMBINED = "combined_spp"
TOTALS = {"avg_" + key: key for key in (GUEST, COMBINED)}
KEYS = (GUEST, COMBINED, *TOTALS)
WINDOW = 5
MIN_DAYS = 3


def _pair(guest, observed, context):
    """Same SKU, batch, destination, seller quote and variant, within five minutes."""
    value = observed.get("effective_nonwallet_discount")
    if (value is None or not all(context)
            or (observed.get("profile_reference"), observed.get("auth_run_reference")) != context
            or observed.get("status") != "observed" or observed.get("reader_lifecycle_status") != "clean"
            or not guest.get("zone") or guest["zone"] != observed.get("zone")
            or guest["sizes"] != sorted(observed["seller_size_ids"])
            or guest["seller_at"] != observed.get("seller_measured_at")
            or guest["base"] != observed.get("seller_discounted_price_rub")
            or abs((auth._timestamp(guest["measured_at"]) -
                    auth._timestamp(observed["measured_at"])).total_seconds()) > auth.MAX_SELLER_SKEW_SECONDS):
        return None
    return round(value - guest["value"], 6)


def _inputs(runtime, day):
    start = (date.fromisoformat(day) - timedelta(days=WINDOW)).isoformat()
    scope = auth.current_buyer_projection_scope() or {}
    cutoff = scope.get("cutoff_at")
    actual_slot = scope.get("slot_started_at") if scope.get("business_date") == day else None
    with auth._connect(runtime) as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='wb_buyer_guest_observations'").fetchone():
            return {}
        rows = con.execute("""SELECT g.nm_id,g.business_date,g.payload_json,g.saved_at,g.slot_key,
                s.slot_utc,s.profile_reference,s.auth_reference,a.payload_json
            FROM wb_buyer_guest_observations g JOIN wb_buyer_cycle_slots s USING(slot_key)
            LEFT JOIN wb_buyer_authenticated_observations a
                ON a.run_id=g.run_id AND a.nm_id=g.nm_id AND a.business_date=g.business_date AND a.status='observed'
            WHERE g.business_date BETWEEN ? AND ? AND s.business_date=g.business_date
            ORDER BY g.business_date DESC,s.slot_utc DESC""", (start, day)).fetchall()
    current, history = {}, defaultdict(list)
    attempted = set()
    latest = ""
    context = ("", "")
    for nm, when, raw, saved_at, key, slot, owner, login, paired in rows:
        if cutoff and auth._timestamp(saved_at) > auth._timestamp(cutoff):
            continue
        if when == day:
            attempted.add(nm)
        if when == day and not latest:
            latest, context = slot, (owner, login)
        fact = json.loads(raw)
        if fact.get("value") is None:
            continue
        if when == day:
            current.setdefault(nm, dict(fact, slot=slot, reference=f"{key}:{nm}"))
        elif paired and (owner, login) == context:
            obs = json.loads(paired)
            delta = _pair(fact, obs, context)
            if delta is not None:
                history[nm].append((when, fact["zone"], fact["sizes"], delta))
    # Prior-day data is a dated hint only, never a value in today's rows,
    # mean, calibration or coverage. Search the indexed history only for gaps.
    hints = {}
    if attempted - current.keys() and all(context):
        with auth._connect(runtime) as con:
            for nm in attempted - current.keys():
                row = con.execute("""SELECT business_date, measured_at, payload_json
                    FROM wb_buyer_authenticated_observations
                    WHERE nm_id=? AND business_date<? AND status='observed'
                      AND json_extract(payload_json,'$.profile_reference')=?
                      AND json_extract(payload_json,'$.auth_run_reference')=?
                      AND json_extract(payload_json,'$.effective_nonwallet_discount') IS NOT NULL
                    ORDER BY measured_at DESC,run_id DESC LIMIT 1""", (nm, day, *context)).fetchone()
                if row:
                    hints[nm] = dict(day=row[0], measured_at=row[1],
                                     value=json.loads(row[2])["effective_nonwallet_discount"])
    return dict(guests=current, history=dict(history), slot=actual_slot or latest, hints=hints)


def collect(runtime, day):
    try:
        return _inputs(runtime, day)
    except (sqlite3.Error, OSError, TypeError, ValueError, KeyError, AttributeError, OverflowError):
        # Guest data cannot prevent publication of the independent buyer input.
        return {"unavailable": True}


def _in_slot(at, slot):
    if not (at and slot):
        return False
    return timedelta(0) <= auth._timestamp(at) - auth._timestamp(slot) < timedelta(hours=3)


def choose(item, guest, history, slot):
    """A newer guest slot wins over an old daily auth value. A tie always goes to auth."""
    value = getattr(item, "effective_nonwallet_discount", None)
    measured = getattr(item, "discount_measured_at", "") or getattr(item, "measured_at", "")
    fresh = _in_slot(measured, slot) if slot else None
    guest_fresh = guest and _in_slot(guest["measured_at"], slot)
    if value is not None and (fresh or not guest_fresh and
                              (not guest or not measured or auth._timestamp(measured) >= auth._timestamp(guest["slot"]))):
        return dict(value=value, kind="authenticated", measured_at=measured, fresh=fresh,
                    reference=getattr(item, "discount_observation_reference", ""))
    if not guest:
        return {}
    days = defaultdict(list)
    for day, zone, sizes, delta in history:
        if zone and zone == guest["zone"] and sizes == guest["sizes"]:
            days[day].append(delta)
    # Give a day with eight observations the same weight as a day with one.
    deltas = {day: median(values) for day, values in days.items()}
    adjustment = round(median(deltas.values()), 6) if len(deltas) >= MIN_DAYS else None
    if adjustment is not None and not 0 <= guest["value"] + adjustment <= 1:
        adjustment = None
    return dict(value=round(guest["value"] + (adjustment or 0), 6),
                kind="corrected" if adjustment is not None else "guest", measured_at=guest["measured_at"],
                guest=guest["value"], reference=guest["reference"], adjustment=adjustment,
                daily_deltas=deltas, fresh=bool(guest_fresh), zone_known=bool(guest["zone"]))


def bind(live_sources, slots, inputs):
    for slot in slots:
        lookup = live_sources.slot_lookups[slot.slot_key]
        saved = inputs.get(slot.column_date, {})
        guests = saved.get("guests", {})
        result = {}
        for nm in set(guests) | set(lookup.authenticated_buyer_lookup):
            guest = guests.get(nm, {})
            if guest:
                guest = dict(guest, fresh=_in_slot(guest["measured_at"], saved["slot"]))
            picked = choose(lookup.authenticated_buyer_lookup.get(nm), guest,
                            saved.get("history", {}).get(nm, ()), saved.get("slot"))
            result[nm] = SimpleNamespace(guest_spp=guest.get("value"), combined_spp=picked.get("value"),
                                         evidence={GUEST: guest, COMBINED: picked})
        lookup.spp_observations = result
        lookup.spp_hints = saved.get("hints", {})


def describe(fact, metric):
    at = fact["measured_at"]
    if metric == GUEST:
        return f'Гость WB, цена без кошелька {fact["price"]:g} ₽, цена продавца {fact["base"]:g} ₽. Замер {at}.'
    if fact["kind"] == "authenticated":
        return f"СПП с авторизацией. Замер {at}."
    label = f'Гость WB {fact["guest"] * 100:.2f}%. '
    if fact["adjustment"] is None:
        label += "Без поправки. Недостаточно сопоставимых замеров или поправка неприменима."
    else:
        label += f'Поправка {fact["adjustment"] * 100:+.2f} п. п. Медиана за {len(fact["daily_deltas"])} дн.'
    return label + f" Замер {at}."


def presentation(rows, slots, evaluator):
    result = {}
    for slot in slots:
        lookup = evaluator.live_sources.slot_lookups[slot.slot_key].spp_observations
        for row in rows:
            rid = row[1]
            scope, metric = rid.split("|", 1)
            if metric not in KEYS:
                continue
            key = TOTALS.get(metric, metric)
            members = ([int(scope[4:])] if scope.startswith("SKU:") else
                       [item.nm_id for item in evaluator.config_for_metric(metric, slot.slot_key) or []])
            facts = [lookup[nm].evidence[key] for nm in members
                     if nm in lookup and lookup[nm].evidence[key]]
            if not facts:
                if metric == COMBINED and scope.startswith("SKU:"):
                    hint = evaluator.live_sources.slot_lookups[slot.slot_key].spp_hints.get(members[0])
                    if hint:
                        day = date.fromisoformat(hint["day"]).strftime("%d.%m.%y")
                        label = f'{hint["value"] * 100:.2f}% · {day}'.replace(".", ",", 1)
                        reason = f'Свежей СПП нет. Последний замер с авторизацией {hint["measured_at"]}. В расчёты за эту дату не входит.'
                        result.setdefault(rid, {})[slot.column_date] = dict(
                            state="unavailable", tone="warning", source=COMBINED, source_as_of_date=hint["day"],
                            quality_state="spp_previous", quality_label=label, reason=reason, quality_reason=reason)
                continue
            estimated = sum(f.get("kind") in ("guest", "corrected") for f in facts)
            reason = (describe(facts[0], key) if scope.startswith("SKU:") else
                      f"Среднее по {len(facts)} из {len(members)} SKU. Расчётных значений {estimated}.")
            retained = sum(f.get("fresh") is False for f in facts)
            if retained:
                reason += f" В текущем окне пропуск. Сохранено более ранних замеров за день — {retained}."
            source = GUEST_SOURCE if key == GUEST else COMBINED
            evidence = dict(source_key=source, business_date=slot.column_date, metric_key=key,
                            covered_count=len(facts), estimated_count=estimated, requested_count=len(members))
            if scope.startswith("SKU:"):
                evidence["observation"] = facts[0]
            else:
                evidence["members"] = members
            result.setdefault(rid, {})[slot.column_date] = dict(
                source=source, source_as_of_date=slot.column_date, source_provenance=evidence,
                source_observed_at=max(f["measured_at"] for f in facts),
                quality_state="spp_estimate" if estimated else "spp_retained" if retained else "exact",
                state="unconfirmed" if estimated or retained else "available",
                tone="warning" if estimated or retained else "neutral",
                quality_reason=reason, reason=reason, missing_sku_count=len(members) - len(facts),
                completeness_state="complete" if len(facts) == len(members) else "partial")
    return result
