"""Independent planning order for an own FBS fulfillment facility."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import math
import re
from typing import Any, Mapping
from uuid import uuid4

from packages.application import sku_catalog
from packages.application.fbs_demand_history import load_daily_fbs_demand, estimate_fbs_demand
from packages.application.official_fbs_stock_read import current_official_fbs_facilities
from packages.application.factory_order_recommendation_export import (
    build_factory_order_recommendation,
)
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.sales_funnel_history_block import SalesFunnelHistoryBlock
from packages.application.supply_calculation_registry import (
    build_fbs_fulfillment_order_calculation_evidence,
)
from packages.business_time import current_business_date_iso
from packages.contracts.fbs_fulfillment_order import (
    DEFAULT_SALES_HISTORY_DAYS,
    INBOUND_SCOPE_ALL_ACTIVE,
    INBOUND_SCOPE_SELECTED_FACILITY,
    INBOUND_SCOPES,
    MOSCOW_CITY,
    SALES_HISTORY_MODE_CUSTOM_PERIOD,
    SALES_HISTORY_MODE_LAST_N_DAYS,
    SALES_HISTORY_MODES,
    FbsFulfillmentOrderResult,
    FbsFulfillmentOrderRow,
    FbsFulfillmentOrderSettings,
    FbsFulfillmentOrderStatus,
    FbsFulfillmentOrderSummary,
)
from packages.contracts.supplier_shipments import (
    LINE_TYPE_PRODUCT,
    MATCH_STATUSES_WITH_AUTHORITATIVE_NM_ID,
    ORDER_STATUS_IN_TRANSIT,
    ORDER_STATUS_PRODUCTION,
)


DEFAULTS = {
    "inbound_scope": INBOUND_SCOPE_SELECTED_FACILITY,
    "production_days": 30,
    "factory_to_target_ff_days": 30,
    "ff_safety_days": 15,
    "order_cycle_days": 14,
    "order_batch_qty": 250,
    "sales_history_mode": SALES_HISTORY_MODE_LAST_N_DAYS,
    "sales_avg_period_days": DEFAULT_SALES_HISTORY_DAYS,
    "excluded_nm_ids": [],
}
NATIONAL_DEMAND_SCOPE = "facility_fbs_orders"
WB_STOCK_USED = False
_WEIGHT_COEFFICIENT = 0.08593
_VOLUME_DIVISOR = 204.38


class FbsFulfillmentOrderBlock:
    def __init__(
        self,
        *,
        runtime: RegistryUploadDbBackedRuntime,
        sales_funnel_history_block: SalesFunnelHistoryBlock | None = None,
        now_factory: callable | None = None,
        timestamp_factory: callable | None = None,
        observer_db_path: Path | None = None,
    ) -> None:
        self.runtime = runtime
        self.now_factory = now_factory or _default_now_factory
        self.timestamp_factory = timestamp_factory or _default_timestamp_factory
        # Retain the former constructor argument for callers without invoking
        # its national sales source. Warehouse demand is independent analytics.
        self.observer_db_path = observer_db_path or runtime.runtime_dir / "fbs_observer" / "observations.sqlite3"

    def _demand_history(self, planning, active_skus, report_date):
        mappings = {}
        for facility in planning.get("facilities", []):
            source = facility.get("stock_source") or {}
            if source.get("seller_warehouse_id") is not None:
                mappings[int(source["seller_warehouse_id"])] = str(facility["facility_id"])
        return load_daily_fbs_demand(self.observer_db_path, report_date=report_date,
            nm_ids=[nm for nm, _ in active_skus], warehouse_facility_map=mappings)

    def build_status(self, *, excluded_nm_ids: list[int] | None = None) -> FbsFulfillmentOrderStatus:
        excluded = _parse_excluded_nm_ids([] if excluded_nm_ids is None else excluded_nm_ids)
        eligible_skus = self._load_active_skus()
        active_skus = _selected_skus(eligible_skus, excluded)
        planning = current_official_fbs_facilities(
            self.runtime.db_path, requested_nm_ids=[nm_id for nm_id, _ in active_skus],
            now=self.now_factory(), planning_max_age_seconds=72 * 3600,
        )
        facilities = self._facility_readiness(planning, active_skus)
        # One short supplier snapshot per status, shared by all facilities.
        # Close it before reading demand history. A calculation still consults
        # its own current inputs and never reuses a previous status.
        shipments = ()
        if facilities:
            from packages.application.web_vitrina_window_read_context import (
                active_window_read_context, window_read_context,
            )
            # Keep the generation authority used by the normal supplier
            # readers. If a manifest switched since the stock read, refuse to
            # combine those facilities with shipments from another generation.
            registry = getattr(self.runtime, "store_registry", None)
            with (window_read_context(self.runtime.db_path, store_registry=registry)
                  if active_window_read_context() is None else nullcontext()):
                shipments = tuple(self._active_inbound())
        for facility in facilities:
            inbound = self._remaining_inbound(
                selected_facility_id=str(facility["facility_id"]),
                active_skus=active_skus,
                inbound_scope=INBOUND_SCOPE_SELECTED_FACILITY,
                facilities=planning.get("facilities", []),
                shipments=shipments,
            )
            facility["remaining_active_inbound_qty"] = inbound["total_quantity"]
            facility["remaining_active_inbound_shipment_count"] = inbound[
                "included_shipment_count"
            ]
        coverage = self._demand_history(planning, active_skus, date.fromisoformat(current_business_date_iso(self.now_factory()))).coverage
        last_result = self.runtime.load_fbs_fulfillment_order_result_state()
        any_executable = any(
            bool(facility.get("calculation_enabled")) for facility in facilities
        )
        return FbsFulfillmentOrderStatus(
            status=(
                "ready"
                if any_executable
                else "blocked"
                if facilities
                else "unavailable"
            ),
            active_sku_count=len(eligible_skus),
            national_demand_scope=NATIONAL_DEMAND_SCOPE,
            wb_stock_used=WB_STOCK_USED,
            facilities=tuple(facilities),
            sales_history_coverage={
                **coverage,
                "exact_date_snapshot_count": coverage.get("complete_day_count", 0),
            },
            defaults=dict(DEFAULTS),
            last_result=last_result,
            sku_catalog=tuple(self._sku_catalog(eligible_skus)),
            readiness_scope={"excluded_nm_ids": list(excluded), "included_nm_ids": [nm for nm, _ in active_skus]},
        )

    def calculate(self, payload: Mapping[str, Any]) -> FbsFulfillmentOrderResult:
        settings = _parse_settings(payload)
        current_business_date = date.fromisoformat(
            current_business_date_iso(self.now_factory())
        )
        report_date = (
            date.fromisoformat(settings.report_date_override)
            if settings.report_date_override
            else current_business_date
        )
        if report_date > current_business_date:
            raise ValueError("Дата расчёта не может быть в будущем")

        active_skus = (self._load_active_skus(report_date)
                       if sku_catalog.unified_readers() else self._load_active_skus())
        if not active_skus:
            raise ValueError("Нет active SKU для расчёта")
        active_skus = _selected_skus(active_skus, settings.excluded_nm_ids)
        planning = current_official_fbs_facilities(
            self.runtime.db_path, requested_nm_ids=[nm_id for nm_id, _ in active_skus],
            now=self.now_factory(), planning_max_age_seconds=72 * 3600,
        )
        readiness = self._facility_readiness(planning, active_skus)
        selected = next(
            (
                facility
                for facility in readiness
                if facility["facility_id"] == settings.target_facility_id
            ),
            None,
        )
        if selected is None:
            raise ValueError("Выбранный целевой фулфилмент не существует или не active")
        if not selected["calculation_enabled"]:
            reasons = "; ".join(selected["blockers"])
            raise ValueError(
                f"Расчёт для {selected['name']} заблокирован: {reasons}"
            )

        history_from, history_to = _resolve_sales_window(settings, report_date)
        history = self._demand_history(planning, active_skus, report_date)
        order_counts_by_nm = {nm: list(history.samples(str(selected["facility_id"]), nm).items()) for nm, _ in active_skus}
        if settings.sales_history_mode == SALES_HISTORY_MODE_LAST_N_DAYS and history.complete_dates:
            history_from = date.fromisoformat(history.complete_dates[0])
        inbound = self._remaining_inbound(
            selected_facility_id=str(selected["facility_id"]),
            active_skus=active_skus,
            inbound_scope=settings.inbound_scope,
            facilities=planning.get("facilities", []),
        )
        inbound_by_nm = {
            int(key): float(value)
            for key, value in dict(inbound["quantity_by_nm_id"]).items()
        }
        selected_sku_values = {
            int(item["nm_id"]): item for item in selected["sku_values"]
        }
        horizon_days = (
            settings.production_days
            + settings.factory_to_target_ff_days
            + settings.ff_safety_days
            + settings.order_cycle_days
        )
        warnings: list[str] = []
        rows: list[FbsFulfillmentOrderRow] = []
        unavailable_demand: list[int] = []
        for nm_id, sku_comment in active_skus:
            samples = history.samples(str(selected["facility_id"]), nm_id)
            window_values = [value for day, value in samples.items() if history_from.isoformat() <= day <= history_to.isoformat() and value is not None]
            requested_days = settings.sales_avg_period_days or (history_to - history_from).days + 1
            demand = estimate_fbs_demand(samples, report_date=report_date,
                sales_avg_period_days=requested_days,
                date_from=history_from if settings.sales_history_mode == SALES_HISTORY_MODE_CUSTOM_PERIOD else None,
                date_to=history_to)
            if demand.daily_demand is None:
                unavailable_demand.append(nm_id)
            if demand.warning:
                warnings.append(f"nmId {nm_id}: {demand.warning}")
            available = int(selected_sku_values[nm_id]["available"])
            inbound_qty = float(inbound_by_nm.get(nm_id, 0.0))
            target_qty = demand.daily_demand * horizon_days if demand.daily_demand is not None else None
            coverage_qty = float(available) + inbound_qty
            shortage_qty = max(target_qty - coverage_qty, 0.0) if target_qty is not None else None
            recommended = (
                int(
                    math.ceil(shortage_qty / settings.order_batch_qty)
                    * settings.order_batch_qty
                )
                if shortage_qty is not None and shortage_qty > 0
                else 0 if shortage_qty is not None else None
            )
            rows.append(
                FbsFulfillmentOrderRow(
                    nm_id=nm_id,
                    sku_comment=sku_comment,
                    recommended_order_qty=recommended,
                    national_daily_demand=demand.daily_demand,
                    target_qty=target_qty,
                    coverage_qty=coverage_qty,
                    shortage_qty=shortage_qty,
                    selected_facility_physical_fbs=None,
                    selected_facility_reserved_fbs=None,
                    selected_facility_available_fbs=available,
                    remaining_active_inbound_qty=inbound_qty,
                    demand_estimation_mode="complete_fbs_history_backfill",
                    sales_history_mode=settings.sales_history_mode,
                    sales_avg_period_days=(
                        settings.sales_avg_period_days
                        if settings.sales_history_mode
                        == SALES_HISTORY_MODE_LAST_N_DAYS
                        else None
                    ),
                    sales_date_from=history_from.isoformat(),
                    sales_date_to=history_to.isoformat(),
                    sales_calendar_day_count=len(demand.used_dates) + len(demand.excluded_dates) + len(demand.incomplete_dates),
                    used_trading_day_count=len(demand.used_dates),
                    excluded_day_count=len(demand.excluded_dates) + len(demand.incomplete_dates),
                    included_sales_dates=demand.used_dates,
                    excluded_sales_dates=demand.excluded_dates + demand.incomplete_dates,
                    baseline_daily_sales=demand.baseline_daily_sales,
                    valid_day_threshold=demand.valid_day_threshold,
                    raw_window_daily_demand=(sum(window_values) / len(window_values) if window_values else None),
                    demand_warning=demand.warning,
                    demand_notes=demand.notes,
                    facility_daily_demand=demand.daily_demand,
                    demand_available=demand.daily_demand is not None,
                    incomplete_sales_dates=demand.incomplete_dates,
                )
            )
        if unavailable_demand:
            warnings.append("Нет достоверного спроса для nmId: " + ", ".join(map(str, unavailable_demand)) + "; эти товары исключены из рекомендации к заказу.")
        if planning.get("warning"):
            warnings.append(str(planning["warning"]))

        total_qty = sum(row.recommended_order_qty for row in rows if row.recommended_order_qty is not None)
        used_counts = [row.used_trading_day_count for row in rows]
        summary = FbsFulfillmentOrderSummary(
            total_qty=total_qty,
            estimated_weight=round(total_qty * _WEIGHT_COEFFICIENT, 2),
            estimated_volume=round(
                total_qty * _WEIGHT_COEFFICIENT / _VOLUME_DIVISOR,
                2,
            ),
            sales_calendar_day_count=(history_to - history_from).days + 1,
            used_trading_days_min=min(used_counts, default=0),
            used_trading_days_max=max(used_counts, default=0),
        )
        sales_window = {
            "mode": settings.sales_history_mode,
            "requested_last_n_days": (
                settings.sales_avg_period_days
                if settings.sales_history_mode == SALES_HISTORY_MODE_LAST_N_DAYS
                else None
            ),
            "requested_date_from": settings.sales_date_from,
            "requested_date_to": settings.sales_date_to,
            "actual_date_from": history_from.isoformat(),
            "actual_date_to": history_to.isoformat(),
            "inclusive": True,
            "calendar_day_count": (history_to - history_from).days + 1,
            "outside_window_samples_used": settings.sales_history_mode == SALES_HISTORY_MODE_LAST_N_DAYS,
            "source_coverage": history.coverage,
            "unknown_nm_ids": unavailable_demand,
            "used_trading_days_min": summary.used_trading_days_min,
            "used_trading_days_max": summary.used_trading_days_max,
        }
        result = FbsFulfillmentOrderResult(
            status="partial" if unavailable_demand else "success",
            calculation_id=uuid4().hex,
            calculated_at=self.timestamp_factory(),
            report_date=report_date.isoformat(),
            target_facility_id=str(selected["facility_id"]),
            target_facility_name=str(selected["name"]),
            national_demand_scope=NATIONAL_DEMAND_SCOPE,
            wb_stock_used=WB_STOCK_USED,
            horizon_days=horizon_days,
            settings=settings,
            sales_window=sales_window,
            facility_readiness=dict(selected),
            inbound_coverage=inbound,
            summary=summary,
            rows=rows,
            warnings=tuple(dict.fromkeys(warnings)),
        )
        export_bytes, export_filename = self._build_export(result)
        evidence = build_fbs_fulfillment_order_calculation_evidence(
            runtime=self.runtime,
            result=asdict(result),
            order_count_samples_by_nm=order_counts_by_nm,
            planning_inventory=planning,
            inbound_coverage=inbound,
        )
        self.runtime.save_fbs_fulfillment_order_result_state(
            calculated_at=result.calculated_at,
            payload=asdict(result),
            evidence=evidence,
            export_bytes=export_bytes,
            export_filename=export_filename,
            export_content_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
        )
        return result

    def download_recommendation(self, *, calculation_id: str | None = None) -> tuple[bytes, str]:
        if calculation_id is None:
            result = self.runtime.load_fbs_fulfillment_order_result_state()
            if not result:
                raise ValueError("Результат FBS-расчёта ещё не подготовлен")
            calculation_id = str(result.get("calculation_id") or "")
        elif not isinstance(calculation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", calculation_id):
            raise ValueError("Некорректный ID FBS-расчёта")
        record = self.runtime.load_supply_calculation_registry_record(calculation_id)
        if not record or record.get("calculation_type") != "fbs_fulfillment_order" or not record.get("download_available"):
            raise ValueError("Excel указанного FBS-расчёта недоступен")
        body, filename, _ = self.runtime.load_supply_calculation_registry_export(
            calculation_id
        )
        return body, filename

    def _facility_readiness(
        self,
        planning: Mapping[str, Any],
        active_skus: list[tuple[int, str]],
    ) -> list[dict[str, Any]]:
        requested = {nm_id for nm_id, _ in active_skus}
        facilities: list[dict[str, Any]] = []
        for raw in planning.get("facilities") or []:
            if not isinstance(raw, Mapping) or not bool(raw.get("active")):
                continue
            sku_values = [
                dict(item)
                for item in raw.get("sku_values") or []
                if isinstance(item, Mapping) and int(item.get("nm_id") or 0) in requested
            ]
            by_nm_id = {int(item["nm_id"]): item for item in sku_values}
            inapplicable_nm_ids = sorted(
                nm_id
                for nm_id in requested
                if nm_id in by_nm_id
                and str(by_nm_id[nm_id].get("state") or "") == "inapplicable"
            )
            missing_nm_ids = sorted(
                nm_id
                for nm_id in requested
                if nm_id not in by_nm_id
                or str(by_nm_id[nm_id].get("state") or "") == "missing"
                or by_nm_id[nm_id].get("available") is None
                if nm_id not in inapplicable_nm_ids
            )
            blockers: list[str] = []
            if raw.get("source_blocker"):
                blockers.append(str(raw["source_blocker"]))
            elif missing_nm_ids:
                blockers.append("В официальном снимке отсутствуют активные товары: "
                                + ", ".join(str(item) for item in missing_nm_ids))
            if inapplicable_nm_ids:
                blockers.append(
                    "SKU явно неприменимы к выбранному FBS facility: "
                    + ", ".join(str(item) for item in inapplicable_nm_ids)
                )
            facilities.append(
                {
                    "facility_id": str(raw.get("facility_id") or ""),
                    "code": str(raw.get("code") or ""),
                    "name": str(raw.get("name") or ""),
                    "city": str(raw.get("city") or ""),
                    "active": True,
                    "stock_source": dict(raw.get("stock_source") or {}),
                    "source_blocker": str(raw.get("source_blocker") or ""),
                    "available": sum(int(item["available"]) for item in sku_values) if not missing_nm_ids and not inapplicable_nm_ids and not raw.get("source_blocker") else None,
                    "sku_values": sku_values,
                    "missing_official_stock_nm_ids": missing_nm_ids,
                    "inapplicable_nm_ids": inapplicable_nm_ids,
                    "calculation_enabled": not blockers,
                    "blockers": blockers,
                    "wb_stock_used": False,
                    "lifecycle_used": False,
                }
            )
        return facilities

    def _active_inbound(self):
        for shipment in self.runtime.list_supplier_shipments():
            status = str(shipment.get("order_status") or "")
            if status in {ORDER_STATUS_PRODUCTION, ORDER_STATUS_IN_TRANSIT}:
                detail = self.runtime.load_supplier_shipment(str(shipment.get("shipment_id") or ""))
                yield shipment, status, detail

    def _remaining_inbound(
        self,
        *,
        selected_facility_id: str,
        active_skus: list[tuple[int, str]],
        inbound_scope: str,
        facilities: list[dict[str, Any]],
        shipments=None,
    ) -> dict[str, Any]:
        active_nm_ids = {nm_id for nm_id, _ in active_skus}
        totals: dict[int, float] = {}
        evidence_rows: list[dict[str, Any]] = []
        moscow_id = next((str(f["facility_id"]) for f in facilities
            if str(f.get("city") or "").strip() == MOSCOW_CITY or str(f.get("name") or "").strip() == "FF Москва"), "")
        unassigned_count = 0
        explicit_other_count = 0
        unassigned_quantity = 0.0
        explicit_other_quantity = 0.0
        for shipment, status, detail in (self._active_inbound() if shipments is None else shipments):
            explicit_target = str(shipment.get("target_facility_id") or "").strip()
            if not explicit_target:
                unassigned_count += 1
            elif explicit_target != selected_facility_id:
                explicit_other_count += 1
            if not detail:
                continue
            shipment_qty = 0.0
            quantity_by_nm: dict[int, float] = {}
            for line in detail.get("lines") or []:
                if line.get("line_type") != LINE_TYPE_PRODUCT:
                    continue
                if str(line.get("match_status") or "") not in MATCH_STATUSES_WITH_AUTHORITATIVE_NM_ID:
                    continue
                try:
                    nm_id = int(line.get("internal_nm_id"))
                    quantity = float(line.get("qty"))
                except (TypeError, ValueError):
                    continue
                if nm_id not in active_nm_ids or quantity <= 0:
                    continue
                quantity_by_nm[nm_id] = quantity_by_nm.get(nm_id, 0.0) + quantity
                shipment_qty += quantity
            if not explicit_target:
                unassigned_quantity += shipment_qty
            elif explicit_target != selected_facility_id:
                explicit_other_quantity += shipment_qty
            effective_target = explicit_target or moscow_id
            include_shipment = (
                inbound_scope == INBOUND_SCOPE_ALL_ACTIVE
                or effective_target == selected_facility_id
            )
            if not include_shipment:
                continue
            if shipment_qty > 0:
                for nm_id, quantity in quantity_by_nm.items():
                    totals[nm_id] = totals.get(nm_id, 0.0) + quantity
                evidence_rows.append(
                    {
                        "shipment_id": str(shipment.get("shipment_id") or ""),
                        "order_status": status,
                        "target_facility_id": effective_target,
                        "target_assignment_source": (
                            "explicit" if explicit_target else "default_fbs_moscow"
                        ),
                        "remaining_quantity": shipment_qty,
                        "quantity_by_nm_id": quantity_by_nm,
                    }
                )
        return {
            "selected_facility_id": selected_facility_id,
            "scope": inbound_scope,
            "scope_label": (
                "Все активные заказы фабрике"
                if inbound_scope == INBOUND_SCOPE_ALL_ACTIVE
                else "Только для выбранного ФФ"
            ),
            "quantity_by_nm_id": totals,
            "total_quantity": sum(totals.values()),
            "included_shipments": evidence_rows,
            "included_shipment_count": len(evidence_rows),
            "unassigned_target_active_count": unassigned_count,
            "unassigned_target_excluded_count": (
                0 if inbound_scope == INBOUND_SCOPE_ALL_ACTIVE or selected_facility_id == moscow_id else unassigned_count
            ),
            "unassigned_target_included_count": (
                unassigned_count if inbound_scope == INBOUND_SCOPE_ALL_ACTIVE or selected_facility_id == moscow_id else 0
            ),
            "unassigned_target_eligible_quantity": unassigned_quantity,
            "unassigned_target_included": inbound_scope == INBOUND_SCOPE_ALL_ACTIVE or selected_facility_id == moscow_id,
            "legacy_null_target_fallback_moscow_count": unassigned_count if selected_facility_id == moscow_id else 0,
            "explicit_other_facility_active_count": explicit_other_count,
            "explicit_other_facility_excluded_count": (
                0 if inbound_scope == INBOUND_SCOPE_ALL_ACTIVE else explicit_other_count
            ),
            "explicit_other_facility_included_count": (
                explicit_other_count
                if inbound_scope == INBOUND_SCOPE_ALL_ACTIVE
                else 0
            ),
            "explicit_other_facility_eligible_quantity": explicit_other_quantity,
            "explicit_other_facility_included": (
                inbound_scope == INBOUND_SCOPE_ALL_ACTIVE
            ),
            "active_statuses": [ORDER_STATUS_PRODUCTION, ORDER_STATUS_IN_TRANSIT],
            "accepted_or_inactive_excluded": True,
        }

    def _load_active_skus(self, day=None) -> list[tuple[int, str]]:
        if sku_catalog.unified_readers():
            day = day or current_business_date_iso(self.now_factory())
            return [(r["nm_id"], r["display_name"]) for r in sku_catalog.load_sku_rows(self.runtime, "working", day)]
        state = self.runtime.load_current_state()
        enabled = sorted(
            (item for item in state.config_v2 if item.enabled),
            key=lambda item: item.display_order,
        )
        return [(int(item.nm_id), str(item.display_name)) for item in enabled]

    def _sku_catalog(self, active_skus: list[tuple[int, str]]) -> list[dict[str, Any]]:
        """Metadata never expands the existing recommendation eligibility scope."""
        if sku_catalog.unified_readers():
            labels = {r["nm_id"]: r["group_name"] for r in sku_catalog.load_sku_rows(self.runtime, "full")}
            return [{"nm_id": nm, "name": name, "category": labels.get(nm, "")} for nm, name in active_skus]
        labels = {}
        for group in self.runtime.list_sku_groups():
            label = str(group.get("label") or group["group_key"])
            for alias in [group["group_key"], label, *(group.get("aliases") or [])]:
                labels[str(alias).casefold()] = label
        nomenclature = {}
        eligible = {nm_id for nm_id, _ in active_skus}
        for item in self.runtime.list_nomenclature_items():
            if type(item.get("nm_id")) is int and item["nm_id"] in eligible:
                nomenclature.setdefault(item["nm_id"], []).append(item)
        config = {int(item.nm_id): item for item in self.runtime.load_current_state().config_v2 if item.enabled}
        result = []
        for nm_id, name in active_skus:
            candidates = nomenclature.get(nm_id, [])
            current = [item for item in candidates if item.get("is_active") and not item.get("is_hidden")]
            candidates = current or candidates
            # Category enrichment must not pick an arbitrary duplicate identity.
            canonical_category = candidates[0].get("product_type") if len(candidates) == 1 else None
            category = str(canonical_category or getattr(config.get(nm_id), "group", "") or "Без категории")
            result.append({"nm_id": nm_id, "name": name, "category": labels.get(category.casefold(), category)})
        return result

    def _build_export(
        self,
        result: FbsFulfillmentOrderResult,
    ) -> tuple[bytes, str]:
        filename = (
            "sheet-vitrina-v1-fbs-fulfillment-order-"
            f"{result.target_facility_id}-{result.report_date}.xlsx"
        )
        return (
            build_factory_order_recommendation(
                rows=(
                    (item.nm_id, item.sku_comment, item.recommended_order_qty)
                    for item in result.rows if item.recommended_order_qty is not None
                ),
                total_quantity=result.summary.total_qty,
                estimated_weight=result.summary.estimated_weight,
                estimated_volume=result.summary.estimated_volume,
                nomenclature_items=self.runtime.list_nomenclature_items(active_only=True),
            ),
            filename,
        )


def _parse_settings(payload: Mapping[str, Any]) -> FbsFulfillmentOrderSettings:
    mode = str(payload.get("sales_history_mode") or SALES_HISTORY_MODE_LAST_N_DAYS)
    if mode not in SALES_HISTORY_MODES:
        raise ValueError("Режим истории должен быть last_n_days или custom_period")
    sales_days = (
        _positive_int(
            payload.get("sales_avg_period_days", DEFAULT_SALES_HISTORY_DAYS),
            "Количество последних дней",
        )
        if mode == SALES_HISTORY_MODE_LAST_N_DAYS
        else None
    )
    date_from = _optional_iso_date(payload.get("sales_date_from"), "Дата начала")
    date_to = _optional_iso_date(payload.get("sales_date_to"), "Дата окончания")
    if mode == SALES_HISTORY_MODE_CUSTOM_PERIOD:
        if not date_from or not date_to:
            raise ValueError(
                "Для произвольного периода обязательны дата начала и дата окончания"
            )
        if date_from > date_to:
            raise ValueError("Дата начала периода не может быть позже даты окончания")
    else:
        date_from = None
        date_to = None
    return FbsFulfillmentOrderSettings(
        target_facility_id=str(payload.get("target_facility_id") or "").strip(),
        inbound_scope=_inbound_scope(payload.get("inbound_scope")),
        production_days=_positive_int(
            payload.get("production_days", DEFAULTS["production_days"]),
            "Срок производства",
        ),
        factory_to_target_ff_days=_positive_int(
            payload.get(
                "factory_to_target_ff_days",
                DEFAULTS["factory_to_target_ff_days"],
            ),
            "Срок фабрика → выбранный ФФ",
        ),
        ff_safety_days=_nonnegative_int(
            payload.get("ff_safety_days", DEFAULTS["ff_safety_days"]),
            "Страховой запас ФФ",
        ),
        order_cycle_days=_positive_int(
            payload.get("order_cycle_days", DEFAULTS["order_cycle_days"]),
            "Цикл заказа",
        ),
        order_batch_qty=_positive_int(
            payload.get("order_batch_qty", DEFAULTS["order_batch_qty"]),
            "Производственная партия",
        ),
        sales_history_mode=mode,
        sales_avg_period_days=sales_days,
        sales_date_from=date_from,
        sales_date_to=date_to,
        report_date_override=_optional_iso_date(
            payload.get("report_date_override"),
            "Дата расчёта",
        ),
        excluded_nm_ids=_parse_excluded_nm_ids(payload.get("excluded_nm_ids", [])),
    )


def _parse_excluded_nm_ids(value: Any) -> tuple[int, ...]:
    if not isinstance(value, list) or any(type(nm_id) is not int or nm_id <= 0 for nm_id in value):
        raise ValueError("Исключённые SKU должны быть списком положительных целых nmId")
    return tuple(sorted(set(value)))


def _selected_skus(active_skus: list[tuple[int, str]], excluded: tuple[int, ...]) -> list[tuple[int, str]]:
    unknown = set(excluded) - {nm_id for nm_id, _ in active_skus}
    if unknown:
        raise ValueError("Исключённые SKU отсутствуют в доступном каталоге: " + ", ".join(map(str, sorted(unknown))))
    selected = [(nm, name) for nm, name in active_skus if nm not in excluded]
    if active_skus and not selected:
        raise ValueError("Выберите хотя бы один SKU для расчёта")
    return selected


def _inbound_scope(value: Any) -> str:
    normalized = str(value or INBOUND_SCOPE_SELECTED_FACILITY).strip()
    if normalized not in INBOUND_SCOPES:
        raise ValueError(
            "Охват заказов фабрике должен быть selected_facility или all_active"
        )
    return normalized


def _resolve_sales_window(
    settings: FbsFulfillmentOrderSettings,
    report_date: date,
) -> tuple[date, date]:
    latest_closed = report_date - timedelta(days=1)
    if settings.sales_history_mode == SALES_HISTORY_MODE_LAST_N_DAYS:
        assert settings.sales_avg_period_days is not None
        return (
            latest_closed - timedelta(days=settings.sales_avg_period_days - 1),
            latest_closed,
        )
    date_from = date.fromisoformat(str(settings.sales_date_from))
    date_to = date.fromisoformat(str(settings.sales_date_to))
    if date_to > latest_closed:
        raise ValueError(
            "Дата окончания произвольного периода должна быть раньше даты расчёта; "
            "будущие и незакрытые даты недопустимы"
        )
    return date_from, date_to


def _positive_int(value: Any, label: str) -> int:
    try:
        result = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} должен быть целым числом") from exc
    if result <= 0:
        raise ValueError(f"{label} должен быть больше нуля")
    return result


def _nonnegative_int(value: Any, label: str) -> int:
    try:
        result = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} должен быть целым числом") from exc
    if result < 0:
        raise ValueError(f"{label} не может быть отрицательным")
    return result


def _optional_iso_date(value: Any, label: str) -> str | None:
    normalized = str(value or "").strip()
    if not normalized:
        return None
    try:
        return date.fromisoformat(normalized).isoformat()
    except ValueError as exc:
        raise ValueError(f"{label} должна быть датой YYYY-MM-DD") from exc


def _default_now_factory() -> datetime:
    return datetime.now(timezone.utc)


def _default_timestamp_factory() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
