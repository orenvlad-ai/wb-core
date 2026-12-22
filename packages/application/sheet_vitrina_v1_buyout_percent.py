"""Read-side buyout-percent projection over accepted sales-funnel snapshots."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import sqlite3
from typing import Any, Callable, Iterable, Mapping, Sequence

from packages.application.registry_upload_db_backed_runtime import (
    RegistryUploadDbBackedRuntime,
)
from packages.application.sales_funnel_history_block import SalesFunnelHistoryBlock
from packages.business_time import (
    CANONICAL_BUSINESS_TIMEZONE_NAME,
    business_date_from_timestamp,
    current_business_date_iso,
)
from packages.contracts.registry_upload_bundle_v1 import MetricV2Item
from packages.contracts.sales_funnel_history_block import (
    SalesFunnelHistoryItem,
    SalesFunnelHistoryRequest,
    SalesFunnelHistorySuccess,
)


SALES_FUNNEL_HISTORY_SOURCE_KEY = "sales_funnel_history"
BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY = (
    "sales_funnel_history_buyout_confirmation_v1"
)
# Observations can supply an estimate, never a strict confirmation.
BUYOUT_OBSERVATION_SOURCE_KEY = "sales_funnel_history_buyout_observation_v1"
BUYOUT_PERCENT_METRIC_KEY = "buyoutPercent"
LEGACY_AVG_BUYOUT_PERCENT_METRIC_KEY = "avg_buyoutPercent"
ORDER_COUNT_METRIC_KEY = "orderCount"
BUYOUT_PERCENT_LABEL_RU = "Процент выкупа"
CONFIRMED_BUYOUT_LABEL_RU = "Расчётный выкуп (подтверждённый)"
BUYOUT_PERCENT_AGGREGATION_RULE = (
    "SUM(buyoutPercent * orderCount) / SUM(orderCount)"
)
BUYOUT_PERCENT_MATURITY_DAYS = 6
BUYOUT_PERCENT_UPSTREAM_DEPTH_DAYS = 7
# First affected Monday. Previously accepted closed weeks stay frozen.
ESTIMATED_BUYOUT_FROM = "2026-12-07"
MIN_ORDER_AGREEMENT = Decimal("0.95")
MIN_BUYOUT_DAYS = 4


@dataclass(frozen=True)
class BuyoutPercentSnapshotValue:
    value: float
    captured_at: str


@dataclass(frozen=True)
class BuyoutPercentSnapshotMetrics:
    buyout_percent: Decimal | None
    order_count: Decimal | None
    captured_at: str
    agreement: Decimal | None = None


@dataclass(frozen=True)
class BuyoutPercentAggregation:
    value: Decimal | None
    order_count_weight: Decimal
    included_pair_count: int


@dataclass(frozen=True)
class MatureBuyoutCaptureResult:
    status: str
    business_date: str
    trusted_cutoff: str
    inspected_dates: tuple[str, ...]
    requested_dates: tuple[str, ...]
    saved_dates: tuple[str, ...]
    failed_dates: tuple[str, ...]
    proof_dates: tuple[str, ...]
    requested_nm_id_count: int
    confirmation_nm_id_count: int
    detail: str
    dated_orders: dict | None = None
    observed_dates: tuple[str, ...] = ()
    estimated_dates: tuple[str, ...] = ()

    def public(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "business_date": self.business_date,
            "trusted_cutoff": self.trusted_cutoff,
            "maturity_days": BUYOUT_PERCENT_MATURITY_DAYS,
            "upstream_depth_days": BUYOUT_PERCENT_UPSTREAM_DEPTH_DAYS,
            "inspected_dates": list(self.inspected_dates),
            "requested_dates": list(self.requested_dates),
            "saved_dates": list(self.saved_dates),
            "observed_dates": list(self.observed_dates),
            "estimated_dates": list(self.estimated_dates),
            "failed_dates": list(self.failed_dates),
            "proof_dates": list(self.proof_dates),
            "requested_nm_id_count": self.requested_nm_id_count,
            "confirmation_nm_id_count": self.confirmation_nm_id_count,
            "detail": self.detail,
            "dated_orders": self.dated_orders,
        }


def trusted_buyout_cutoff(today: date) -> date:
    """Return the inclusive D-6 business-date maturity boundary."""

    return today - timedelta(days=BUYOUT_PERCENT_MATURITY_DAYS)


def buyout_snapshot_is_mature(*, snapshot_date: str, today: date) -> bool:
    return date.fromisoformat(snapshot_date) <= trusted_buyout_cutoff(today)


def capture_mature_buyout_percent_snapshots(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    sales_funnel_history_block: SalesFunnelHistoryBlock,
    enabled_nm_ids: Iterable[int],
    required_confirmation_nm_ids: Iterable[int] | None = None,
    ordered_nm_ids_by_date: Mapping[str, Iterable[int]] | None = None,
    now: datetime,
    captured_at_factory: Callable[[], str] | None = None,
    independent_orders: bool = False,
) -> MatureBuyoutCaptureResult:
    """Capture only the newly mature D-6 boundary plus bounded D-7 catch-up.

    Independent confirmation requires the original dated SKU quantities.
    Missing original coverage still permits a separate, unconfirmed observation
    while the response is obtainable. It cannot certify its own denominator.
    """

    business_date = date.fromisoformat(current_business_date_iso(now))
    trusted_cutoff = trusted_buyout_cutoff(business_date)
    requested_nm_ids = sorted({int(nm_id) for nm_id in enabled_nm_ids})
    confirmation_nm_ids = sorted(
        {
            int(nm_id)
            for nm_id in (
                required_confirmation_nm_ids
                if required_confirmation_nm_ids is not None
                else requested_nm_ids
            )
        }
    )
    unexpected_confirmation_nm_ids = set(confirmation_nm_ids) - set(requested_nm_ids)
    if unexpected_confirmation_nm_ids:
        raise ValueError(
            "required confirmation SKU targets must be a subset of fetched SKU targets"
        )
    if not independent_orders and (not requested_nm_ids or not confirmation_nm_ids):
        return MatureBuyoutCaptureResult(
            status="skipped",
            business_date=business_date.isoformat(),
            trusted_cutoff=trusted_cutoff.isoformat(),
            inspected_dates=(),
            requested_dates=(),
            saved_dates=(),
            failed_dates=(),
            proof_dates=(),
            requested_nm_id_count=len(requested_nm_ids),
            confirmation_nm_id_count=len(confirmation_nm_ids),
            detail="No fetch or confirmation SKU targets.",
        )

    earliest_fetchable = business_date - timedelta(
        days=BUYOUT_PERCENT_UPSTREAM_DEPTH_DAYS
    )
    inspected_dates = tuple(
        _iter_iso_dates(earliest_fetchable.isoformat(), trusted_cutoff.isoformat())
    )
    pinned = {day: set((ordered_nm_ids_by_date or {}).get(day, ())) for day in inspected_dates}
    by_date = {day: set(confirmation_nm_ids) | pinned[day] for day in inspected_dates}
    dated = {}
    if independent_orders:
        for day in inspected_dates:
            orders = dated[day] = original_order_scope(runtime, day)
            needed = set(orders["ordered_nm_ids"])
            if not pinned[day] <= needed:
                orders.update(complete=False, state="dated_roster_conflict")
            # Even without a complete D+1 roster, collect the bounded late
            # report for all known candidates. These IDs never prove coverage.
            by_date[day] = needed | pinned[day]
            if not orders["complete"]:
                by_date[day].update(orders.get("expected_nm_ids", ()))
                orders["buyout_complete"] = False
    requested_nm_ids = sorted(set(requested_nm_ids).union(*by_date.values()))
    confirmation_nm_ids = sorted(set().union(*by_date.values()))
    proof_dates: list[str] = []
    unavailable: list[str] = []
    estimated: list[str] = []
    requested_dates: list[str] = []
    prior_estimates = {}
    for snapshot_date in inspected_dates:
        needed = by_date[snapshot_date]
        orders = dated.get(snapshot_date)
        if independent_orders and orders["complete"] and not needed:
            orders.update(received_nm_ids=[], requested_nm_ids=[])
            proof_dates.append(snapshot_date)
            continue
        if not independent_orders or orders["complete"]:
            payload, captured_at = runtime.load_temporal_source_snapshot(
                source_key=BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY if independent_orders else SALES_FUNNEL_HISTORY_SOURCE_KEY,
                snapshot_date=snapshot_date,
            )
            if _confirmed_capture(payload, captured_at, snapshot_date, orders, needed):
                if independent_orders:
                    orders["requested_nm_ids"] = _item_value(payload, "requested_nm_ids")
                    _record_buyout(orders, payload, captured_at, snapshot_date)
                proof_dates.append(snapshot_date)
                continue
        if independent_orders:
            observation, at = runtime.load_temporal_source_snapshot(
                source_key=BUYOUT_OBSERVATION_SOURCE_KEY, snapshot_date=snapshot_date)
            estimate = estimate_pairs(snapshot_date, orders, observation, at, observation=True)
            if estimate:
                # Retry D+6 differences on D+7. A worse response must never
                # discard yesterday's usable pairs or outrank a confirmation.
                prior_estimates[snapshot_date] = observation, at, estimate
                if (set(orders["ordered_nm_ids"]) <= estimate.keys()
                        and business_date_from_timestamp(at) == business_date.isoformat()):
                    _use_estimate(orders, snapshot_date, observation, at, estimate)
                    estimated.append(snapshot_date)
                    continue
            elif not orders["complete"] and _reusable_observation(
                    observation, at, snapshot_date, orders, requested_nm_ids):
                orders["requested_nm_ids"] = _item_value(observation, "requested_nm_ids")
                _record_buyout(orders, observation, at, snapshot_date)
                unavailable.append(snapshot_date)
                continue
        requested_dates.append(snapshot_date)

    if not requested_dates and unavailable:
        return MatureBuyoutCaptureResult("partial", business_date.isoformat(), trusted_cutoff.isoformat(),
            inspected_dates, (), (), tuple(unavailable), tuple(proof_dates), len(requested_nm_ids), len(confirmation_nm_ids),
            "Independent order roster missing or incomplete.", dated, observed_dates=tuple(sorted(unavailable+estimated)), estimated_dates=tuple(estimated))
    if not requested_dates:
        return MatureBuyoutCaptureResult(
            status="already_captured", observed_dates=tuple(estimated), estimated_dates=tuple(estimated),
            business_date=business_date.isoformat(),
            trusted_cutoff=trusted_cutoff.isoformat(),
            inspected_dates=inspected_dates,
            requested_dates=(),
            saved_dates=(),
            failed_dates=(),
            proof_dates=tuple(proof_dates),
            requested_nm_id_count=len(requested_nm_ids),
            confirmation_nm_id_count=len(confirmation_nm_ids),
            detail="Mature observations already cover the bounded window.", dated_orders=dated,
        )

    if not requested_nm_ids:
        return MatureBuyoutCaptureResult("partial", business_date.isoformat(), trusted_cutoff.isoformat(),
            inspected_dates, (), (), tuple(requested_dates), tuple(proof_dates), 0, 0,
            "The original order roster is unavailable.", dated)
    result = sales_funnel_history_block.execute(
        SalesFunnelHistoryRequest(
            snapshot_type=SALES_FUNNEL_HISTORY_SOURCE_KEY,
            date_from=requested_dates[0],
            date_to=requested_dates[-1],
            nm_ids=requested_nm_ids,
        )
    ).result
    exact_payloads = split_sales_funnel_success_payload_by_date(result)
    captured_at = (
        captured_at_factory()
        if captured_at_factory is not None
        else now.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    saved_dates: list[str] = []
    observed_dates = unavailable + estimated
    failed_dates = list(unavailable)
    for snapshot_date in requested_dates:
        exact_payload = exact_payloads.get(snapshot_date)
        if independent_orders:
            proof = dated[snapshot_date]
            proof["requested_nm_ids"] = requested_nm_ids
            age = (date.fromisoformat(business_date_from_timestamp(captured_at)) -
                   date.fromisoformat(snapshot_date)).days
            if not BUYOUT_PERCENT_MATURITY_DAYS <= age <= BUYOUT_PERCENT_UPSTREAM_DEPTH_DAYS:
                # Midnight can pass during the fetch. Never backfill an
                # expired day through the regular D+6/D+7 path.
                proof.update(buyout_complete=False, state="outside_capture_window")
                failed_dates.append(snapshot_date)
                continue
            _record_buyout(proof, exact_payload, captured_at, snapshot_date)
            if not proof["buyout_complete"]:
                prior = prior_estimates.get(snapshot_date)
                valid = _valid_observation(exact_payload, captured_at, snapshot_date, requested_nm_ids)
                candidate = {**vars(exact_payload), "observation_only": True,
                             "order_scope_version": proof["version"], "requested_nm_ids": requested_nm_ids,
                             "roster_conflict": proof["state"] == "dated_roster_conflict"} if valid else None
                estimate = estimate_pairs(snapshot_date, proof, candidate, captured_at, observation=True)
                if prior and (not estimate or not prior[2].keys() <= estimate.keys()
                              or _agreement(estimate) < _agreement(prior[2])):
                    _use_estimate(proof, snapshot_date, *prior)
                    observed_dates.append(snapshot_date)
                    estimated.append(snapshot_date)
                    continue
                if valid and (estimate or (not proof["complete"] and not proof["weight_mismatch_nm_ids"])):
                    runtime.save_temporal_source_snapshot(
                        source_key=BUYOUT_OBSERVATION_SOURCE_KEY, snapshot_date=snapshot_date,
                        captured_at=captured_at, payload=candidate)
                    observed_dates.append(snapshot_date)
                if estimate:
                    proof["estimated_agreement"] = str(_agreement(estimate))
                    estimated.append(snapshot_date)
                    continue
                failed_dates.append(snapshot_date)
                continue
        elif exact_payload is None or not buyout_snapshot_has_enabled_sku_coverage(
            exact_payload, snapshot_date=snapshot_date, enabled_nm_ids=by_date[snapshot_date],
        ):
            failed_dates.append(snapshot_date)
            continue
        runtime.save_temporal_source_snapshot(
            source_key=BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY if independent_orders else SALES_FUNNEL_HISTORY_SOURCE_KEY,
            snapshot_date=snapshot_date,
            captured_at=captured_at,
            payload=({**vars(exact_payload), "order_scope_version": dated[snapshot_date]["version"],
                      "requested_nm_ids": requested_nm_ids}
                     if independent_orders else exact_payload),
        )
        saved_dates.append(snapshot_date)

    return MatureBuyoutCaptureResult(
        status="captured" if not failed_dates else "partial", dated_orders=dated,
        business_date=business_date.isoformat(),
        trusted_cutoff=trusted_cutoff.isoformat(),
        inspected_dates=inspected_dates,
        requested_dates=tuple(requested_dates),
        saved_dates=tuple(saved_dates),
        observed_dates=tuple(sorted(observed_dates)), estimated_dates=tuple(sorted(estimated)),
        failed_dates=tuple(sorted(failed_dates)),
        proof_dates=tuple(proof_dates),
        requested_nm_id_count=len(requested_nm_ids),
        confirmation_nm_id_count=len(confirmation_nm_ids),
        detail=(
            "Mature buyout available. Estimates are separate from strict confirmations."
            if not failed_dates
            else "The original order roster or its exact mature buyout weights remain unconfirmed."
        ),
    )


def mature_buyout_capture_proof(
    *,
    payload: Any,
    captured_at: str | None,
    snapshot_date: str,
    enabled_nm_ids: Iterable[int],
    require_positive_orders: bool = False,
) -> bool:
    """Prove that an exact snapshot was captured no earlier than its D-6 boundary."""

    if payload is None or _item_value(payload, "observation_only") or not _mature_at(snapshot_date, captured_at):
        return False
    return buyout_snapshot_has_enabled_sku_coverage(
        payload,
        snapshot_date=snapshot_date,
        enabled_nm_ids={int(nm_id) for nm_id in enabled_nm_ids},
        require_positive_orders=require_positive_orders,
    )


def _mature_at(snapshot_date, captured_at):
    if not captured_at:
        return False
    try:
        capture_business_date = date.fromisoformat(
            business_date_from_timestamp(str(captured_at))
        )
    except (TypeError, ValueError):
        return False
    return buyout_snapshot_is_mature(snapshot_date=snapshot_date, today=capture_business_date)


def extend_metrics_with_buyout_percent(
    metrics: Iterable[MetricV2Item],
) -> list[MetricV2Item]:
    """Make the existing official-api SKU metric effective in the public catalog."""

    existing = list(metrics)
    result: list[MetricV2Item] = []
    found = False
    for metric in existing:
        if metric.metric_key == LEGACY_AVG_BUYOUT_PERCENT_METRIC_KEY:
            result.append(
                replace(
                    metric,
                    enabled=False,
                    show_in_data=False,
                )
            )
            continue
        if metric.metric_key != BUYOUT_PERCENT_METRIC_KEY:
            result.append(metric)
            continue
        found = True
        result.append(
            replace(
                metric,
                enabled=True,
                scope="SKU",
                show_in_data=True,
                format="percent",
            )
        )
    if not found:
        result.append(
            MetricV2Item(
                metric_key=BUYOUT_PERCENT_METRIC_KEY,
                enabled=True,
                scope="SKU",
                label_ru=BUYOUT_PERCENT_LABEL_RU,
                calc_type="metric",
                calc_ref=BUYOUT_PERCENT_METRIC_KEY,
                show_in_data=True,
                format="percent",
                display_order=610,
                section="Воронка",
            )
        )
    return result


def load_buyout_percent_snapshot_values(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    snapshot_dates: Sequence[str],
    nm_ids: Iterable[int] | None = None,
) -> dict[int, dict[str, BuyoutPercentSnapshotValue]]:
    """Read official normalized buyoutPercent values from exact-date snapshots."""

    metrics_by_nm_id = load_buyout_percent_snapshot_metrics(
        runtime=runtime,
        snapshot_dates=snapshot_dates,
        nm_ids=nm_ids,
    )
    return {
        nm_id: {
            snapshot_date: BuyoutPercentSnapshotValue(
                value=float(metrics.buyout_percent),
                captured_at=metrics.captured_at,
            )
            for snapshot_date, metrics in values_by_date.items()
            if metrics.buyout_percent is not None
        }
        for nm_id, values_by_date in metrics_by_nm_id.items()
        if any(metrics.buyout_percent is not None for metrics in values_by_date.values())
    }


def load_buyout_percent_snapshot_metrics(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    snapshot_dates: Sequence[str],
    nm_ids: Iterable[int] | None = None,
    require_mature_capture: bool = False,
    include_estimates: bool = False,
) -> dict[int, dict[str, BuyoutPercentSnapshotMetrics]]:
    """Read valid buyoutPercent/orderCount pairs from exact-date snapshots."""

    requested_nm_ids = (
        {int(nm_id) for nm_id in nm_ids}
        if nm_ids is not None
        else None
    )
    values: dict[int, dict[str, BuyoutPercentSnapshotMetrics]] = {}
    for snapshot_date in dict.fromkeys(str(item) for item in snapshot_dates):
        orders = original_order_scope(runtime, snapshot_date)
        if include_estimates and require_mature_capture and snapshot_date >= ESTIMATED_BUYOUT_FROM:
            for nm_id, metric in management_buyout_day(runtime, snapshot_date, orders).items():
                values.setdefault(nm_id, {})[snapshot_date] = metric
            continue
        # A new dated proof with an incomplete roster cannot fall back to today's membership.
        if require_mature_capture and orders.get("dated") and (not orders["complete"] or not orders["ordered_nm_ids"]):
            continue
        payload, captured_at, _source_key = resolve_buyout_percent_snapshot(
            runtime=runtime, snapshot_date=snapshot_date, orders=orders,
        )
        if require_mature_capture and not _confirmed_capture(
                payload, captured_at, snapshot_date, orders,
                () if orders["complete"] else _current_confirmation_nm_ids(runtime)):
            continue
        for nm_id, metrics in _snapshot_metrics_by_nm_id(
            _successful_snapshot_items(payload),
            snapshot_date=snapshot_date,
            requested_nm_ids=(None if require_mature_capture and orders["complete"]
                              else requested_nm_ids),
        ).items():
            values.setdefault(nm_id, {})[snapshot_date] = BuyoutPercentSnapshotMetrics(
                buyout_percent=metrics.get(BUYOUT_PERCENT_METRIC_KEY),
                order_count=metrics.get(ORDER_COUNT_METRIC_KEY),
                captured_at=str(captured_at or ""),
            )
    return values


def _agreement(estimate):
    return next(iter(estimate.values())).agreement


def _use_estimate(orders, day, report, at, estimate):
    orders["requested_nm_ids"] = _item_value(report, "requested_nm_ids")
    _record_buyout(orders, report, at, day)
    orders["estimated_agreement"] = str(_agreement(estimate))


def order_agreement(orders, late):
    """Match units per SKU, so opposite revisions never cancel each other."""
    if (not orders.get("known_weights_valid") or orders.get("state") == "dated_roster_conflict"
            or set(orders.get("excluded_no_orders", ())).intersection(n for n, q in late.items() if q)):
        return None
    early = orders["order_counts"]
    total = max(sum(early.values()), sum(late.values()))
    if not total:
        return None
    matched = sum(min(early.get(str(n), 0), q) for n, q in late.items())
    return Decimal(matched) / Decimal(total)


def estimate_pairs(day, orders, payload, at, *, observation):
    """Validate one exact, mature report; take both operands from that same report."""
    if day < ESTIMATED_BUYOUT_FROM or not orders.get("version") or not _mature_at(day, at):
        return {}
    if observation:
        if (_item_value(payload, "observation_only") is not True or _item_value(payload, "roster_conflict")
                or _item_value(payload, "order_scope_version") != orders["version"]):
            return {}
        requested = _item_value(payload, "requested_nm_ids")
        if (not isinstance(requested, (list, tuple)) or not requested
                or any(type(n) is not int or n <= 0 for n in requested)
                or len(set(requested)) != len(requested)
                or not set(orders["ordered_nm_ids"]) <= set(requested)):
            return {}
    else:
        # Pre-transition reports have no separate request list. Only allow
        # identities actually present in the original accepted report.
        requested = [int(n) for n in orders["order_counts"]]
        if _item_value(payload, "observation_only"):
            return {}
    if not _valid_observation(payload, at, day, requested):
        return {}
    pairs = _snapshot_metrics_by_nm_id(_successful_snapshot_items(payload), snapshot_date=day)
    counts = {n: row[ORDER_COUNT_METRIC_KEY] for n, row in pairs.items()}
    agreement = order_agreement(orders, counts)
    if agreement is None or agreement < MIN_ORDER_AGREEMENT:
        return {}
    return {n: BuyoutPercentSnapshotMetrics(row[BUYOUT_PERCENT_METRIC_KEY], counts[n], at, agreement)
            for n, row in pairs.items() if counts[n] > 0}


def management_buyout_day(runtime, day, orders):
    """One selection shared by daily, group and weekly management results."""
    payload, at, _ = resolve_buyout_percent_snapshot(runtime=runtime, snapshot_date=day, orders=orders)
    if not orders.get("known_weights_valid"):
        return {}
    if _confirmed_capture(payload, at, day, orders, () if orders["complete"] else _current_confirmation_nm_ids(runtime)):
        rows = _snapshot_metrics_by_nm_id(_successful_snapshot_items(payload), snapshot_date=day)
        if (all(ORDER_COUNT_METRIC_KEY in row for row in rows.values())
                and order_agreement(orders, {n: r[ORDER_COUNT_METRIC_KEY] for n, r in rows.items()}) == 1):
            return {n: BuyoutPercentSnapshotMetrics(row.get(BUYOUT_PERCENT_METRIC_KEY),
                                                     row[ORDER_COUNT_METRIC_KEY], at)
                    for n, row in rows.items()}
    report, stamp = runtime.load_temporal_source_snapshot(
        source_key=BUYOUT_OBSERVATION_SOURCE_KEY, snapshot_date=day)
    estimated = estimate_pairs(day, orders, report, stamp, observation=True)
    return estimated or estimate_pairs(day, orders, payload, at, observation=False)


def aggregate_buyout_percent(
    pairs: Iterable[tuple[Any, Any]],
) -> BuyoutPercentAggregation:
    """Return the orderCount-weighted normalized fraction for valid pairs only."""

    weighted_sum = Decimal("0")
    order_count_sum = Decimal("0")
    included_pair_count = 0
    for raw_buyout_percent, raw_order_count in pairs:
        buyout_percent = _fraction(raw_buyout_percent)
        order_count = _positive_decimal(raw_order_count)
        if buyout_percent is None or order_count is None:
            continue
        weighted_sum += buyout_percent * order_count
        order_count_sum += order_count
        included_pair_count += 1
    return BuyoutPercentAggregation(
        value=(weighted_sum / order_count_sum if order_count_sum > 0 else None),
        order_count_weight=order_count_sum,
        included_pair_count=included_pair_count,
    )


def three_closed_week_keys(today: date) -> list[tuple[str, str]]:
    """Return the last three complete Monday-Sunday windows before today."""

    last_closed_sunday = today - timedelta(days=today.weekday() + 1)
    return [
        (
            (last_closed_sunday - timedelta(days=(2 - index) * 7 + 6)).isoformat(),
            (last_closed_sunday - timedelta(days=(2 - index) * 7)).isoformat(),
        )
        for index in range(3)
    ]


def management_buyout_week(runtime, days):
    metrics = load_buyout_percent_snapshot_metrics(
        runtime=runtime, snapshot_dates=days, require_mature_capture=True, include_estimates=True)
    included, estimated, pairs = [], [], []
    for day in days:
        rows = [series[day] for series in metrics.values()
                if day in series and series[day].order_count and series[day].buyout_percent is not None]
        if rows:
            included.append(day)
            if any(row.agreement is not None for row in rows):
                estimated.append(day)
            pairs.extend((row.buyout_percent, row.order_count) for row in rows)
    ready = len(included) >= MIN_BUYOUT_DAYS
    result = _buyout_week_result(week_start=days[0], week_end=days[-1],
        status="ready" if ready else "partial", aggregation=aggregate_buyout_percent(pairs if ready else []),
        covered_day_count=len(included), missing_dates=sorted(set(days)-set(included)), invalid_dates=[])
    result.update(included_dates=included, estimated_dates=estimated, required_day_count=MIN_BUYOUT_DAYS)
    if ready:
        result["_pairs"] = pairs
    return result


def build_three_closed_week_buyout_reference(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    today: date,
    include_estimates: bool = False,
) -> dict[str, Any]:
    """Build fail-closed weekly and combined confirmed-buyout references."""

    week_keys = three_closed_week_keys(today)
    trusted_cutoff = trusted_buyout_cutoff(today)
    try:
        current_state = runtime.load_current_state()
    except ValueError:
        current_state = None
    enabled_nm_ids = {
        int(item.nm_id)
        for item in (current_state.config_v2 if current_state is not None else ())
        if item.enabled
    }
    combined_pairs: list[tuple[Decimal | None, Decimal | None]] = []
    available_snapshot_dates: list[str] = []
    week_results: list[dict[str, Any]] = []
    ready_week_ranges: list[tuple[str, str]] = []
    for week_start, week_end in week_keys:
        week_dates = list(_iter_iso_dates(week_start, week_end))
        week_pairs: list[tuple[Decimal | None, Decimal | None]] = []
        missing_dates: list[str] = []
        invalid_dates: list[str] = []
        immature = date.fromisoformat(week_end) > trusted_cutoff
        if immature:
            week_results.append(
                _buyout_week_result(
                    week_start=week_start,
                    week_end=week_end,
                    status="immature",
                    aggregation=aggregate_buyout_percent(()),
                    covered_day_count=0,
                    missing_dates=[],
                    invalid_dates=[],
                )
            )
            continue

        if include_estimates and week_start >= ESTIMATED_BUYOUT_FROM:
            week = management_buyout_week(runtime, week_dates)
            week_results.append(week)
            available_snapshot_dates.extend(week["included_dates"])
            if week["status"] == "ready":
                ready_week_ranges.append((week_start, week_end))
                combined_pairs.extend(week.pop("_pairs"))
            continue
        for snapshot_date in week_dates:
            orders = original_order_scope(runtime, snapshot_date)
            if orders.get("dated") and not orders["complete"]:
                invalid_dates.append(snapshot_date)
                continue
            if orders["complete"] and not orders["ordered_nm_ids"]:
                available_snapshot_dates.append(snapshot_date)
                continue
            payload, captured_at, _source_key = resolve_buyout_percent_snapshot(
                runtime=runtime, snapshot_date=snapshot_date, orders=orders,
            )
            if payload is None:
                missing_dates.append(snapshot_date)
                continue
            if not _confirmed_capture(payload, captured_at, snapshot_date, orders, enabled_nm_ids):
                invalid_dates.append(snapshot_date)
                continue
            available_snapshot_dates.append(snapshot_date)
            metrics_by_nm_id = _snapshot_metrics_by_nm_id(
                _successful_snapshot_items(payload),
                snapshot_date=snapshot_date,
                requested_nm_ids=None if orders["complete"] else _confirmation_scope(orders, enabled_nm_ids),
            )
            week_pairs.extend(
                (
                    metrics.buyout_percent,
                    metrics.order_count,
                )
                for metrics in (
                    BuyoutPercentSnapshotMetrics(
                        buyout_percent=values.get(BUYOUT_PERCENT_METRIC_KEY),
                        order_count=values.get(ORDER_COUNT_METRIC_KEY),
                        captured_at=str(captured_at or ""),
                    )
                    for values in metrics_by_nm_id.values()
                )
            )

        aggregation = aggregate_buyout_percent(week_pairs)
        if missing_dates:
            status = "missing"
        elif invalid_dates or aggregation.value is None:
            status = "partial"
        else:
            status = "ready"
            combined_pairs.extend(week_pairs)
            ready_week_ranges.append((week_start, week_end))
        week_results.append(
            _buyout_week_result(
                week_start=week_start,
                week_end=week_end,
                status=status,
                aggregation=aggregation if status == "ready" else aggregate_buyout_percent(()),
                covered_day_count=(
                    len(week_dates) - len(missing_dates) - len(invalid_dates)
                ),
                missing_dates=missing_dates,
                invalid_dates=invalid_dates,
            )
        )

    aggregation = aggregate_buyout_percent(combined_pairs)
    weighted_average = aggregation.value
    included_sku_day_count = aggregation.included_pair_count
    order_count_sum = aggregation.order_count_weight
    ready_week_count = len(ready_week_ranges)
    status = (
        "ready"
        if ready_week_count == len(week_keys) and weighted_average is not None
        else "partial"
        if ready_week_count > 0 and weighted_average is not None
        else "unavailable"
    )
    pending_week_ranges = [
        (str(item["week_start"]), str(item["week_end"]))
        for item in week_results
        if item["status"] != "ready"
    ]
    contributing_text = "; ".join(
        f"{week_start} — {week_end}" for week_start, week_end in ready_week_ranges
    )
    pending_text = "; ".join(
        f"{week_start} — {week_end}" for week_start, week_end in pending_week_ranges
    )
    calculated = include_estimates and any("included_dates" in w for w in week_results)
    return {
        "key": "buyout_percent_three_closed_weeks",
        "label": "Расчётный выкуп" if calculated else CONFIRMED_BUYOUT_LABEL_RU,
        "status": status,
        "weighted_average_pct": (
            _decimal_text(weighted_average * Decimal("100"))
            if weighted_average is not None
            else None
        ),
        "date_from": week_keys[0][0],
        "date_to": week_keys[-1][1],
        "weeks": week_results,
        "ready_week_count": ready_week_count,
        "required_week_count": len(week_keys),
        "contributing_week_ranges": [list(item) for item in ready_week_ranges],
        "pending_week_ranges": [list(item) for item in pending_week_ranges],
        "business_timezone": CANONICAL_BUSINESS_TIMEZONE_NAME,
        "maturity_days": BUYOUT_PERCENT_MATURITY_DAYS,
        "trusted_cutoff": trusted_cutoff.isoformat(),
        "source_key": SALES_FUNNEL_HISTORY_SOURCE_KEY,
        "confirmation_overlay_source_key": BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY,
        "source_store": "temporal_source_snapshots",
        "value_metric": BUYOUT_PERCENT_METRIC_KEY,
        "weight_metric": ORDER_COUNT_METRIC_KEY,
        "aggregation_rule": BUYOUT_PERCENT_AGGREGATION_RULE,
        "included_sku_day_count": included_sku_day_count,
        "order_count_weight": _decimal_text(order_count_sum),
        "available_snapshot_day_count": len(available_snapshot_dates),
        "available_snapshot_dates": available_snapshot_dates,
        "status_message": (
            "Выкуп по числу заказов. Учитываем недели с четырьмя и более днями после ожидания 6 дней. "
            + " · ".join(f"{w['week_start']} — {w['week_end']} ({w['covered_day_count']}/7)"
                         for w in week_results) if calculated else
            f"Расчёт по {ready_week_count} из {len(week_keys)} подтверждённых недель"
            + (f": {contributing_text}." if contributing_text else ".")
            + (
                f" Не включены: {pending_text}; их ячейки остаются «—»."
                if pending_text
                else ""
            )
            + f" Используются только данные возрастом не менее {BUYOUT_PERCENT_MATURITY_DAYS} дней."
            if weighted_average is not None
            else (
                "Итог не опубликован: среди трёх последних закрытых недель нет ни одной "
                f"полностью подтверждённой данными возрастом не менее {BUYOUT_PERCENT_MATURITY_DAYS} дней."
            )
        ),
    }


def resolve_buyout_percent_snapshot(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    snapshot_date: str,
    orders=None,
) -> tuple[Any | None, str | None, str]:
    """Select a complete mature buyout overlay, otherwise the original snapshot.

    The overlay confirms the dated order roster. Legacy reads retain their original selection.  It is never a replacement for the broader sales-funnel
    snapshot used by other consumers.
    """

    orders = orders if orders is not None else original_order_scope(runtime, snapshot_date)
    overlay_payload, overlay_captured_at = runtime.load_temporal_source_snapshot(
        source_key=BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY,
        snapshot_date=snapshot_date,
    )
    if _confirmed_capture(overlay_payload, overlay_captured_at, snapshot_date, orders,
                          () if orders["complete"] else _current_confirmation_nm_ids(runtime)):
        return (
            overlay_payload,
            overlay_captured_at,
            BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY,
        )
    payload, captured_at = runtime.load_temporal_source_snapshot(
        source_key=SALES_FUNNEL_HISTORY_SOURCE_KEY,
        snapshot_date=snapshot_date,
    )
    return payload, captured_at, SALES_FUNNEL_HISTORY_SOURCE_KEY


def buyout_source_payload_digest(
    runtime: RegistryUploadDbBackedRuntime,
    *,
    date_from: str,
    date_to: str,
) -> str:
    """Digest the resolver's source selection without changing legacy bytes.

    With no valid overlay this is byte-for-byte the prior V4 digest payload:
    ``[[snapshot_date, decoded_original_payload], ...]``.  A selected overlay
    gets an explicit wrapper so only its affected historical dates receive a
    new fingerprint.
    """

    with sqlite3.connect(f"file:{runtime.db_path}?mode=ro", uri=True) as conn:
        conn.execute("PRAGMA query_only=ON")
        original_rows = {
            str(row[0]): json.loads(str(row[1]))
            for row in conn.execute(
                """
                SELECT snapshot_date,payload_json
                FROM temporal_source_snapshots
                WHERE source_key=? AND snapshot_date>=? AND snapshot_date<=?
                """,
                (SALES_FUNNEL_HISTORY_SOURCE_KEY, date_from, date_to),
            )
        }
        overlay_rows = {
            str(row[0]): (json.loads(str(row[1])), str(row[2]))
            for row in conn.execute(
                """
                SELECT snapshot_date,payload_json,captured_at
                FROM temporal_source_snapshots
                WHERE source_key=? AND snapshot_date>=? AND snapshot_date<=?
                """,
                (BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY, date_from, date_to),
            )
        }
    confirmation_nm_ids = _current_confirmation_nm_ids(runtime)
    digest_rows: list[list[Any]] = []
    for snapshot_date in _iter_iso_dates(date_from, date_to):
        overlay = overlay_rows.get(snapshot_date)
        orders = original_order_scope(runtime, snapshot_date)
        if orders.get("dated"):
            # The existing version already hashes all original quantities.
            # Keep the digest of an unchanged, valid choice byte-compatible.
            digest_rows.append([snapshot_date, {"original_orders": {
                key: value for key, value in orders.items() if key not in {"order_counts", "known_weights_valid"}}}])
        if overlay is not None and _confirmed_capture(overlay[0], overlay[1], snapshot_date, orders, confirmation_nm_ids):
            digest_rows.append(
                [
                    snapshot_date,
                    {
                        "source_key": BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY,
                        "captured_at": overlay[1],
                        "payload": overlay[0],
                    },
                ]
            )
        elif snapshot_date in original_rows:
            digest_rows.append([snapshot_date, original_rows[snapshot_date]])
    body = json.dumps(
        digest_rows,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(body).hexdigest()


def _current_confirmation_nm_ids(
    runtime: RegistryUploadDbBackedRuntime,
) -> set[int]:
    try:
        state = runtime.load_current_state()
    except ValueError:
        return set()
    return {int(item.nm_id) for item in state.config_v2 if item.enabled}


def _buyout_week_result(
    *,
    week_start: str,
    week_end: str,
    status: str,
    aggregation: BuyoutPercentAggregation,
    covered_day_count: int,
    missing_dates: list[str],
    invalid_dates: list[str],
) -> dict[str, Any]:
    return {
        "week_start": week_start,
        "week_end": week_end,
        "status": status,
        "weighted_average_pct": (
            _decimal_text(aggregation.value * Decimal("100"))
            if aggregation.value is not None
            else None
        ),
        "included_sku_day_count": aggregation.included_pair_count,
        "order_count_weight": _decimal_text(aggregation.order_count_weight),
        "covered_day_count": covered_day_count,
        "required_day_count": 7,
        "missing_dates": list(missing_dates),
        "invalid_dates": list(invalid_dates),
    }


def _successful_snapshot_items(payload: Any) -> list[Any]:
    if payload is None:
        return []
    result = _item_value(payload, "result")
    candidate = result if result is not None else payload
    if _item_text(candidate, "kind") != "success":
        return []
    items = _item_value(candidate, "items")
    return list(items) if isinstance(items, (list, tuple)) else []


def _snapshot_metrics_by_nm_id(
    items: Iterable[Any],
    *,
    snapshot_date: str,
    requested_nm_ids: set[int] | None = None,
) -> dict[int, dict[str, Decimal]]:
    by_nm_id: dict[int, dict[str, Decimal]] = {}
    for item in items:
        if _item_text(item, "date") != snapshot_date:
            continue
        nm_id = _item_int(item, "nm_id")
        metric = _item_text(item, "metric")
        if (
            nm_id is None
            or (requested_nm_ids is not None and nm_id not in requested_nm_ids)
            or metric not in {BUYOUT_PERCENT_METRIC_KEY, ORDER_COUNT_METRIC_KEY}
        ):
            continue
        value = (
            _fraction(_item_value(item, "value"))
            if metric == BUYOUT_PERCENT_METRIC_KEY
            else _nonnegative_decimal(_item_value(item, "value"))
        )
        if value is not None:
            by_nm_id.setdefault(nm_id, {})[metric] = value
    return by_nm_id


def buyout_snapshot_has_enabled_sku_coverage(
    payload: Any,
    *,
    snapshot_date: str,
    enabled_nm_ids: set[int],
    require_positive_orders: bool = False,
) -> bool:
    if not enabled_nm_ids:
        return False
    if require_positive_orders:
        items = _successful_snapshot_items(payload)
        identities = [(_item_int(i, "nm_id"), _item_text(i, "metric")) for i in items]
        if len(set(identities)) != len(items) or any(_item_text(i, "date") != snapshot_date for i in items):
            return False
        # New orders in the late report are also part of the denominator.
        enabled_nm_ids = enabled_nm_ids | {nm for nm, fields in
            _snapshot_metrics_by_nm_id(items, snapshot_date=snapshot_date).items()
            if fields.get(ORDER_COUNT_METRIC_KEY, 0) > 0}
    metrics_by_nm_id = _snapshot_metrics_by_nm_id(
        _successful_snapshot_items(payload),
        snapshot_date=snapshot_date,
        requested_nm_ids=enabled_nm_ids,
    )
    if set(metrics_by_nm_id) != enabled_nm_ids:
        return False
    for metrics in metrics_by_nm_id.values():
        order_count = metrics.get(ORDER_COUNT_METRIC_KEY)
        if order_count is None or order_count != int(order_count) or (require_positive_orders and not order_count):
            return False
        if order_count > 0 and metrics.get(BUYOUT_PERCENT_METRIC_KEY) is None:
            return False
    return True


def split_sales_funnel_success_payload_by_date(
    payload: Any,
) -> dict[str, SalesFunnelHistorySuccess]:
    if _item_text(payload, "kind") != "success":
        return {}
    items_by_date: dict[str, list[SalesFunnelHistoryItem]] = {}
    for item in _successful_snapshot_items(payload):
        snapshot_date = _item_text(item, "date")
        nm_id = _item_int(item, "nm_id")
        metric = _item_text(item, "metric")
        value = _finite_decimal(_item_value(item, "value"))
        if not snapshot_date or nm_id is None or not metric or value is None:
            continue
        items_by_date.setdefault(snapshot_date, []).append(
            SalesFunnelHistoryItem(
                date=snapshot_date,
                nm_id=nm_id,
                metric=metric,
                value=float(value),
            )
        )
    return {
        snapshot_date: SalesFunnelHistorySuccess(
            kind="success",
            date_from=snapshot_date,
            date_to=snapshot_date,
            count=len(items),
            items=sorted(items, key=lambda item: (item.nm_id, item.metric)),
        )
        for snapshot_date, items in sorted(items_by_date.items())
    }


def _item_value(item: Any, field: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(field)
    return getattr(item, field, None)


def _item_text(item: Any, field: str) -> str:
    return str(_item_value(item, field) or "")


def _item_int(item: Any, field: str) -> int | None:
    value = _item_value(item, field)
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _finite_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _fraction(value: Any) -> Decimal | None:
    parsed = _finite_decimal(value)
    return parsed if parsed is not None and Decimal("0") <= parsed <= Decimal("1") else None


def _positive_decimal(value: Any) -> Decimal | None:
    parsed = _finite_decimal(value)
    return parsed if parsed is not None and parsed > 0 else None


def _nonnegative_decimal(value: Any) -> Decimal | None:
    parsed = _finite_decimal(value)
    return parsed if parsed is not None and parsed >= 0 else None


def _iter_iso_dates(date_from: str, date_to: str) -> Iterable[str]:
    current = date.fromisoformat(date_from)
    end = date.fromisoformat(date_to)
    while current <= end:
        yield current.isoformat()
        current += timedelta(days=1)


def _decimal_text(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _confirmation_scope(orders, legacy):
    if orders["complete"]:
        return set(orders["ordered_nm_ids"])
    if orders.get("dated"):
        return set()
    return set(legacy) | set(orders["ordered_nm_ids"])


def _weight_mismatches(orders, received):
    """A late report can supply a rate, never a new weight for a known SKU."""
    counts = orders["order_counts"]
    return sorted(nm for nm, metrics in received.items()
                  if ORDER_COUNT_METRIC_KEY in metrics and (orders["complete"] or str(nm) in counts)
                  and metrics[ORDER_COUNT_METRIC_KEY] != counts.get(str(nm), 0))


def _confirmed_capture(payload, at, day, orders, legacy):
    """One decision for storage, retry, day/week readers and the source digest."""
    needed = _confirmation_scope(orders, legacy) if orders else legacy
    if orders:
        bound = _item_value(payload, "order_scope_version")
        if bound and (not orders["complete"] or bound != orders["version"]
                      or not needed <= set(_item_value(payload, "requested_nm_ids") or [])):
            return False
    strict = bool(orders and orders["complete"])
    if not mature_buyout_capture_proof(payload=payload, captured_at=at, snapshot_date=day,
                                      enabled_nm_ids=needed, require_positive_orders=strict):
        return False
    # A legacy roster may be incomplete, but its known per-SKU counts
    # still rule out a conflicting late weight in a new calculation.
    return not orders or not _weight_mismatches(orders, _snapshot_metrics_by_nm_id(
        _successful_snapshot_items(payload), snapshot_date=day))


def _valid_observation(payload, at, day, requested):
    items = _successful_snapshot_items(payload)
    ids = {_item_int(item, "nm_id") for item in items}
    return bool(ids and ids <= set(requested) and _mature_at(day, at)
                and all(type(_item_value(item, "nm_id")) is int for item in items)
                and all(_item_value(payload, name) in (None, day) for name in ("date_from", "date_to"))
                and _item_value(payload, "count") in (None, len(items))
                and all(_item_text(item, "date") == day for item in items)
                and len({(_item_int(item, "nm_id"), _item_text(item, "metric")) for item in items}) == len(items)
                and buyout_snapshot_has_enabled_sku_coverage(payload, snapshot_date=day, enabled_nm_ids=ids))


def _reusable_observation(payload, at, day, orders, requested):
    # A complete response to the same request avoids duplicate traffic. It
    # does not establish that the request itself covered the original day.
    return (_item_value(payload, "observation_only") is True
            and _item_value(payload, "order_scope_version") == orders["version"]
            and set(requested) <= {_item_int(item, "nm_id") for item in _successful_snapshot_items(payload)}
            and _valid_observation(payload, at, day, _item_value(payload, "requested_nm_ids") or [])
            and not _weight_mismatches(orders, _snapshot_metrics_by_nm_id(
                _successful_snapshot_items(payload), snapshot_date=day)))


def _record_buyout(proof, payload, at, day):
    from packages.application.ready_publication import canonical, digest
    received = _snapshot_metrics_by_nm_id(_successful_snapshot_items(payload), snapshot_date=day)
    needed = set(proof["ordered_nm_ids"]) | {n for n, r in received.items() if r.get(ORDER_COUNT_METRIC_KEY, 0) > 0}
    proof.update(buyout_observed_at=at, received_nm_ids=sorted(received),
                 weight_mismatch_nm_ids=_weight_mismatches(proof, received),
                 missing_buyout_nm_ids=sorted(nm for nm in needed
                     if not received.get(nm, {}).get(ORDER_COUNT_METRIC_KEY)
                     or BUYOUT_PERCENT_METRIC_KEY not in received.get(nm, {})),
                 buyout_version=digest(canonical([proof["version"], at,
                     {str(n): {k: str(v) for k, v in row.items()} for n, row in received.items()}])))
    proof["buyout_complete"] = proof["complete"] and _confirmed_capture(payload, at, day, proof, ())


def original_order_scope(runtime, day):
    """The accepted D+1 slot is independent of the D+6 overlay and of today's registry."""
    from packages.application.day_sources import stamp, morning
    from packages.application.ready_publication import readonly, digest, record_source
    from packages.application.web_vitrina_window_read_context import borrowed_operational_connection

    missing = {"ordered_nm_ids": [], "order_counts": {}, "complete": False, "version": None, "state": "unavailable"}
    if not getattr(runtime, "db_path", None) or not runtime.db_path.exists():
        return missing
    role = "accepted_closed_day_snapshot"
    connection = borrowed_operational_connection(runtime.db_path)
    with connection if connection is not None else readonly(runtime.db_path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        row = None
        if "temporal_source_slot_snapshots" in tables:
            row = conn.execute("SELECT captured_at, payload_json FROM temporal_source_slot_snapshots "
                               "WHERE source_key=? AND snapshot_date=? AND snapshot_role=?",
                               (SALES_FUNNEL_HISTORY_SOURCE_KEY, day, role)).fetchone()
            record_source(source_key=SALES_FUNNEL_HISTORY_SOURCE_KEY, snapshot_date=day, snapshot_role=role, row=row)
        reader = getattr(runtime, "day_source_reader", None)
        # The default reader contributes only ad and stock evidence. Avoid
        # scanning the campaign ledger for each historical buyout operand.
        from packages.application.day_source_reader import read_day_evidence
        reading = reader(conn, day=day) if reader and reader is not read_day_evidence else None
        independent = reading.order_scope if reading and reading.date == day and reading.version else {}
        if not row and not independent and "temporal_source_snapshots" in tables:
            # Earlier, manually accepted overlays carry no order_scope_version.
            # A newly bound overlay must never become legacy after losing D+1.
            for source in (SALES_FUNNEL_HISTORY_SOURCE_KEY, BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY):
                backup = conn.execute("SELECT captured_at,payload_json FROM temporal_source_snapshots "
                                      "WHERE source_key=? AND snapshot_date=?", (source, day)).fetchone()
                if backup:
                    raw = json.loads(backup[1])
                    if raw.get("order_scope_version") or (raw.get("diagnostics") or {}).get("requested_nm_ids"):
                        return dict(missing, dated=True, state="lost_original")
    data = json.loads(row[1]) if row else {}
    evidence = data.get("diagnostics") or {}
    clock = stamp(evidence.get("source_observed_at"))
    requested = evidence.get("requested_nm_ids") or []
    expected = {nm for nm in requested if type(nm) is int and nm > 0}
    counts = {}
    items = _successful_snapshot_items(data)
    valid_items = bool(data.get("kind") == "success" and data.get("date_from") == day == data.get("date_to")
                       and data.get("count") == len(items))
    for item in items:
        if item.get("metric") != ORDER_COUNT_METRIC_KEY:
            continue
        nm, value = item.get("nm_id"), _nonnegative_decimal(item.get("value"))
        if (item.get("date") != day or type(nm) is not int or nm <= 0 or nm in counts
                or value is None or int(value) != value):
            valid_items = False
            continue
        counts[nm] = int(value)
    valid = bool(valid_items and expected and len(expected) == len(requested)
                 and evidence.get("batch_count") and clock and clock >= morning(day))
    counted = {nm for nm, count in counts.items() if count}
    ordered = counted
    absent = set()
    version = digest(row[1]) if row else None
    dated = bool(requested)
    state = "observed" if dated else "legacy" if row else "unavailable"
    if independent:
        from packages.application.ready_publication import canonical
        dated = True
        scope = set(independent.get("expected_nm_ids", []))
        absent = set(independent.get("no_order_nm_ids", []))
        another = set(independent.get("ordered_nm_ids", []))
        # A complete independently dated ledger may also cover a pre-transition D+1.
        ledger = bool(scope and independent.get("date") == day and independent.get("version")
                      and independent.get("complete") is True and not absent & another
                      and all(type(n) is int and n > 0 for n in scope)
                      and expected <= scope and counts.keys() <= scope and not ordered & absent)
        if ledger and scope == absent | another and ordered <= another and (not row or valid_items):
            ordered, expected, valid = another, scope, True
            state = "independent"
        elif ledger and valid and absent <= scope - counts.keys() and not another:
            expected = scope
        else:
            valid = False
        version = digest(canonical([version, independent]))
    # A list of order IDs may prove membership but cannot supply a missing
    # quantity. Only the original date's order facts can weight a late rate.
    complete = valid and (counts.keys() | absent) == expected and ordered == counted
    # A partial but well-formed D+1 response is usable for comparing known
    # quantities. An invalid clock, request, duplicate or conflict is not.
    known_valid = bool(valid_items and counts and (
        not dated or (valid and counts.keys() <= expected and ordered == counted)))
    return {"dated": dated, "state": state, "ordered_nm_ids": sorted(ordered),
            "known_weights_valid": known_valid, "complete": complete,
            "order_counts": {str(nm): count for nm, count in counts.items()},
            "version": version, "source_observed_at": evidence.get("source_observed_at"),
            "excluded_no_orders": sorted(absent), "expected_nm_ids": sorted(expected),
            "missing_nm_ids": sorted(expected - counts.keys() - absent)}
