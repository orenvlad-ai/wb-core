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


@dataclass(frozen=True)
class BuyoutPercentSnapshotValue:
    value: float
    captured_at: str


@dataclass(frozen=True)
class BuyoutPercentSnapshotMetrics:
    buyout_percent: Decimal | None
    order_count: Decimal | None
    captured_at: str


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

    A persisted snapshot proves completion only when its capture business date
    is at least six calendar days after the snapshot date and the exact payload
    covers every required confirmation SKU. Fetch and confirmation scopes may
    differ so the stored official payload retains reporting-only observations;
    the default remains the previous strict same-scope contract.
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
    # The delayed response cannot supply its own expected roster. Keep the
    # legacy guard and extend each date only by its own proven order IDs.
    by_date = {day: set(confirmation_nm_ids) | set((ordered_nm_ids_by_date or {}).get(day, ()))
               for day in inspected_dates}
    requested_nm_ids = sorted(set(requested_nm_ids).union(*by_date.values()))
    confirmation_nm_ids = sorted(set().union(*by_date.values()))
    proof_dates: list[str] = []
    unavailable: list[str] = []
    requested_dates: list[str] = []
    dated = {}
    for snapshot_date in inspected_dates:
        needed = by_date[snapshot_date]
        if independent_orders:
            orders = original_order_scope(runtime, snapshot_date)
            dated[snapshot_date] = orders
            needed = set(orders["ordered_nm_ids"])
            # The independently retained dated catalog is an additional lower
            # bound. A partial D+1 response cannot erase a proven order.
            pinned = set((ordered_nm_ids_by_date or {}).get(snapshot_date, ()))
            if not pinned <= needed:
                orders.update(complete=False, state="dated_roster_conflict")
            if not orders["complete"]:
                unavailable.append(snapshot_date)
                continue
            requested_nm_ids = sorted(set(requested_nm_ids) | needed)
            if not needed:
                orders.update(received_nm_ids=[], requested_nm_ids=[])
                proof_dates.append(snapshot_date)
                continue
        payload, captured_at = runtime.load_temporal_source_snapshot(
            source_key=BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY if independent_orders else SALES_FUNNEL_HISTORY_SOURCE_KEY,
            snapshot_date=snapshot_date,
        )
        if mature_buyout_capture_proof(
            payload=payload,
            captured_at=captured_at,
            snapshot_date=snapshot_date,
            enabled_nm_ids=needed,
            require_positive_orders=independent_orders,
        ) and (not independent_orders or _matches_origin(payload, orders)):
            if independent_orders:
                orders["requested_nm_ids"] = _item_value(payload, "requested_nm_ids")
                _record_buyout(orders, payload, captured_at, snapshot_date)
            proof_dates.append(snapshot_date)
        else:
            requested_dates.append(snapshot_date)

    if not requested_dates and unavailable:
        return MatureBuyoutCaptureResult("partial", business_date.isoformat(), trusted_cutoff.isoformat(),
            inspected_dates, (), (), tuple(unavailable), tuple(proof_dates), len(requested_nm_ids), len(confirmation_nm_ids),
            "Independent order roster missing or incomplete.", dated)
    if not requested_dates:
        return MatureBuyoutCaptureResult(
            status="already_captured",
            business_date=business_date.isoformat(),
            trusted_cutoff=trusted_cutoff.isoformat(),
            inspected_dates=inspected_dates,
            requested_dates=(),
            saved_dates=(),
            failed_dates=(),
            proof_dates=tuple(proof_dates),
            requested_nm_id_count=len(requested_nm_ids),
            confirmation_nm_id_count=len(confirmation_nm_ids),
            detail="Persisted mature capture proof already covers the bounded window.", dated_orders=dated,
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
    failed_dates = list(unavailable)
    for snapshot_date in requested_dates:
        exact_payload = exact_payloads.get(snapshot_date)
        if independent_orders:
            proof = dated[snapshot_date]
            proof["requested_nm_ids"] = requested_nm_ids
            _record_buyout(proof, exact_payload, captured_at, snapshot_date)
        if exact_payload is None or not buyout_snapshot_has_enabled_sku_coverage(
            exact_payload,
            snapshot_date=snapshot_date,
            enabled_nm_ids=set(dated[snapshot_date]["ordered_nm_ids"]) if independent_orders else by_date[snapshot_date],
            require_positive_orders=independent_orders,
        ) or (independent_orders and not dated[snapshot_date]["complete"]):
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
        failed_dates=tuple(failed_dates),
        proof_dates=tuple(proof_dates),
        requested_nm_id_count=len(requested_nm_ids),
        confirmation_nm_id_count=len(confirmation_nm_ids),
        detail=(
            "Authoritative mature exact-date payload persisted for the required confirmation scope."
            if not failed_dates
            else "Official payload did not fully cover every required confirmation SKU for all requested dates."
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

    if payload is None or not captured_at:
        return False
    try:
        capture_business_date = date.fromisoformat(
            business_date_from_timestamp(str(captured_at))
        )
    except (TypeError, ValueError):
        return False
    if capture_business_date < date.fromisoformat(snapshot_date) + timedelta(
        days=BUYOUT_PERCENT_MATURITY_DAYS
    ):
        return False
    return buyout_snapshot_has_enabled_sku_coverage(
        payload,
        snapshot_date=snapshot_date,
        enabled_nm_ids={int(nm_id) for nm_id in enabled_nm_ids},
        require_positive_orders=require_positive_orders,
    )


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
        # A new dated proof with an incomplete roster cannot fall back to today's membership.
        if require_mature_capture and orders.get("dated") and (not orders["complete"] or not orders["ordered_nm_ids"]):
            continue
        payload, captured_at, _source_key = resolve_buyout_percent_snapshot(
            runtime=runtime, snapshot_date=snapshot_date, orders=orders,
        )
        if require_mature_capture and not mature_buyout_capture_proof(
            payload=payload,
            captured_at=captured_at,
            snapshot_date=snapshot_date,
            enabled_nm_ids=(orders["ordered_nm_ids"] if orders["complete"] else
                            _current_confirmation_nm_ids(runtime) | set(orders["ordered_nm_ids"])),
            require_positive_orders=orders["complete"],
        ):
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


def build_three_closed_week_buyout_reference(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    today: date,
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
            if not mature_buyout_capture_proof(
                payload=payload,
                captured_at=captured_at,
                snapshot_date=snapshot_date,
                enabled_nm_ids=_confirmation_scope(orders, enabled_nm_ids),
                require_positive_orders=orders["complete"],
            ):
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
    return {
        "key": "buyout_percent_three_closed_weeks",
        "label": CONFIRMED_BUYOUT_LABEL_RU,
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
    confirmation_nm_ids = _confirmation_scope(orders, () if orders["complete"] else _current_confirmation_nm_ids(runtime))
    overlay_payload, overlay_captured_at = runtime.load_temporal_source_snapshot(
        source_key=BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY,
        snapshot_date=snapshot_date,
    )
    if confirmation_nm_ids and _matches_origin(overlay_payload, orders) and mature_buyout_capture_proof(
        payload=overlay_payload,
        captured_at=overlay_captured_at,
        snapshot_date=snapshot_date,
        enabled_nm_ids=confirmation_nm_ids, require_positive_orders=orders["complete"],
    ):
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
        selected = _confirmation_scope(orders, confirmation_nm_ids)
        if orders.get("dated"):
            digest_rows.append([snapshot_date, {"original_orders": orders}])
        if overlay is not None and selected and _matches_origin(overlay[0], orders) and mature_buyout_capture_proof(
            payload=overlay[0],
            captured_at=overlay[1],
            snapshot_date=snapshot_date,
            enabled_nm_ids=selected, require_positive_orders=orders["complete"],
        ):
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
    if value in {None, ""}:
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


def _matches_origin(payload, orders):
    bound = _item_value(payload, "order_scope_version")
    return not bound or (orders["complete"] and orders["version"] == bound)


def _record_buyout(proof, payload, at, day):
    from packages.application.ready_publication import canonical, digest
    received = _snapshot_metrics_by_nm_id(_successful_snapshot_items(payload), snapshot_date=day)
    needed = set(proof["ordered_nm_ids"]) | {n for n, r in received.items() if r.get(ORDER_COUNT_METRIC_KEY, 0) > 0}
    proof.update(buyout_observed_at=at, received_nm_ids=sorted(received),
                 missing_buyout_nm_ids=sorted(nm for nm in needed
                     if not received.get(nm, {}).get(ORDER_COUNT_METRIC_KEY)
                     or BUYOUT_PERCENT_METRIC_KEY not in received.get(nm, {})),
                 buyout_version=digest(canonical([proof["version"], at,
                     {str(n): {k: str(v) for k, v in row.items()} for n, row in received.items()}])))
    proof["buyout_complete"] = proof["complete"] and mature_buyout_capture_proof(
        payload=payload, captured_at=at, snapshot_date=day, enabled_nm_ids=needed, require_positive_orders=True)


def original_order_scope(runtime, day):
    """The accepted D+1 slot is independent of the D+6 overlay and of today's registry."""
    from packages.application.day_sources import stamp, morning
    from packages.application.ready_publication import readonly, digest, record_source
    from packages.application.web_vitrina_window_read_context import borrowed_operational_connection

    missing = {"ordered_nm_ids": [], "complete": False, "version": None, "state": "unavailable"}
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
        reading = reader(conn, day=day) if reader else None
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
    expected = set(evidence.get("requested_nm_ids") or [])
    counts = {}
    items = _successful_snapshot_items(data)
    valid = bool(data.get("date_from") == day == data.get("date_to") and expected and
                 data.get("count") == len(items) and evidence.get("batch_count") and clock and clock >= morning(day))
    for item in items:
        if item.get("metric") != ORDER_COUNT_METRIC_KEY:
            continue
        nm, value = item.get("nm_id"), _nonnegative_decimal(item.get("value"))
        if (item.get("date") != day or type(nm) is not int or nm in counts
                or value is None or int(value) != value):
            valid = False
            continue
        counts[nm] = int(value)
    ordered = {nm for nm, count in counts.items() if count}
    absent = set()
    version = digest(row[1]) if row else None
    dated = bool(expected)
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
        if ledger and scope == absent | another and ordered <= another:
            ordered, expected, valid = another, scope, True
            state = "independent"
        elif ledger and valid and absent <= scope - counts.keys() and not another:
            expected = scope
        else:
            valid = False
        version = digest(canonical([version, independent]))
    complete = valid and (state == "independent" or counts.keys() | absent == expected)
    return {"dated": dated, "state": state, "ordered_nm_ids": sorted(ordered), "complete": complete,
            "version": version, "source_observed_at": evidence.get("source_observed_at"),
            "excluded_no_orders": sorted(absent), "expected_nm_ids": sorted(expected),
            "missing_nm_ids": sorted(expected - counts.keys() - absent - ordered)}
