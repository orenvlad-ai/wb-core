"""Phase-1 web-vitrina read contract built from the existing ready snapshot seam."""

from __future__ import annotations

from packages.application.sheet_vitrina_v1_card_rating import extend_metrics_with_card_rating, include_card_rating_rows

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
import math
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Mapping

from packages.application.own_product_capital import OwnProductCapitalBlock
from packages.application.inventory_cost_blend import (
    INVENTORY_COST_BLEND_EFFECTIVE_DATE,
)
from packages.application.inventory_planning_read_model import InventoryPlanningReadModel
from packages.application.fbs_snapshot_cost import fingerprint as inventory_fingerprint
from packages.application.inventory_quantity import POLICY_VERSION as INVENTORY_POLICY_VERSION
from packages.application.web_vitrina_official_fbs import (
    apply_current_official_fbs_estimate,
    build_current_official_fbs_estimate,
    restore_materialized_official_fbs_estimates,
)
from packages.application.web_vitrina_management_history import restore_rows as restore_management_history
from packages.application.web_vitrina_management_history import (
    recalculate_current_rows, dated_parameters, recalculate_yesterday_rows, yesterday_date,
    corrected_proxy_dates, recalculate_corrected_unit_margin_rows,
)
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.calculation_parameters_v4 import (
    ProxyV4Parameters,
    calculate_proxy_v4_margin_per_unit,
    load_proxy_v4_parameters_for_date,
)
from packages.application.sheet_vitrina_v1_archived_metrics import (
    ARCHIVED_ONLY_SOURCE_KEYS,
    ARCHIVED_PUBLIC_METRIC_KEYS,
    active_refresh_summary as _active_refresh_summary,
)
from packages.application.sheet_vitrina_v1_buyout_percent import (
    BUYOUT_PERCENT_METRIC_KEY,
    LEGACY_AVG_BUYOUT_PERCENT_METRIC_KEY,
    aggregate_buyout_percent,
    buyout_snapshot_is_mature,
    extend_metrics_with_buyout_percent,
    load_buyout_percent_snapshot_metrics,
)
from packages.application import sheet_vitrina_v1_cycle_spp as cycle_spp
from packages.application.sheet_vitrina_v1_authenticated_buyer import (
    AUTHENTICATED_SPP_METRIC_KEY,
    AVG_EFFECTIVE_DISCOUNT_METRIC_KEY,
    EFFECTIVE_DISCOUNT_METRIC_KEY,
    discount_windows,
    extend_metrics_with_authenticated_buyer,
    visible_authenticated_buyer_metrics, HIDDEN_BUYER_ROWS,
)
from packages.application.sheet_vitrina_v1_onec_stocks import extend_metrics_with_onec_stock_metrics
from packages.application.sheet_vitrina_v1_incident_stocks import (
    extend_metrics_with_incident_stock_metrics,
)
from packages.application.sheet_vitrina_v1_inventory_planning import (
    COMBINED_TOTAL_ALIAS_KEY,
    apply_fbs_last_good_presentation,
    apply_fbs_unavailable_presentation,
    extend_rows_with_inventory_planning,
)
from packages.application.sheet_vitrina_v1_inventory_history import (
    read_inventory_history_window,
)
from packages.application.sheet_vitrina_v1_breakglass_last_good import (
    apply_breakglass_last_good_overlay,
)
from packages.application.web_vitrina_fbs_lifecycle_last_good import (
    load_owner_paused_fallback,
)
from packages.application.sheet_vitrina_v1_our_wb_costs import extend_metrics_with_our_wb_cost_metrics
from packages.application.sheet_vitrina_v1_proxy_v4 import (
    PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY,
    PROXY_V4_MARGIN_PCT_METRIC_KEY,
    PROXY_V4_PROFIT_RUB_METRIC_KEY,
    PROXY_V4_TOTAL_MARGIN_PER_UNIT_RUB_METRIC_KEY,
    PROXY_V4_TOTAL_MARGIN_PCT_METRIC_KEY,
    extend_metrics_with_proxy_v4,
)
from packages.application.sheet_vitrina_v1_own_product_capital import (
    OWN_PRODUCT_CAPITAL_METRIC_KEYS,
    OWN_PRODUCT_CAPITAL_SKU_METRIC_KEYS,
    OWN_PRODUCT_CAPITAL_TOTAL_METRIC_KEYS,
    extend_metrics_with_own_product_capital_metrics,
)
from packages.application.sheet_vitrina_v1_live_plan import (
    _own_product_capital_cell_presentation,
)
from packages.application.sheet_vitrina_v1_sku_actions import (
    extend_metrics_with_sku_action_metrics,
)
from packages.application.sheet_vitrina_v1_weighted_seller_price import (
    extend_metrics_with_weighted_seller_price,
)
from packages.application.wb_incident_policy import get_policy_state, policy_badge
from packages.application import web_vitrina_weighted_position as search_position
from packages.application.warehouse_business_projection import (
    apply_warehouse_business_projection_overlay,
)
from packages.application.sheet_vitrina_v1_temporal_policy import (
    effective_source_temporal_policies,
)
from packages.business_time import (
    CANONICAL_BUSINESS_TIMEZONE_NAME,
    current_business_date_iso,
    default_business_as_of_date,
    to_business_datetime,
)
from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item, MetricV2Item
from packages.contracts.sheet_vitrina_v1 import SheetVitrinaV1Envelope, SheetVitrinaWriteTarget
from packages.contracts.web_vitrina_contract import (
    WebVitrinaContractCapabilities,
    WebVitrinaContractMeta,
    WebVitrinaContractRow,
    WebVitrinaContractSchema,
    WebVitrinaContractSchemaColumn,
    WebVitrinaContractSchemaFilter,
    WebVitrinaContractSchemaSort,
    WebVitrinaContractStatusSummary,
    WebVitrinaContractV1,
)

WEB_VITRINA_CONTRACT_NAME = "web_vitrina_contract"
WEB_VITRINA_CONTRACT_VERSION = "v1"
WEB_VITRINA_READ_MODEL = "persisted_ready_snapshot"
WEB_VITRINA_PERIOD_READ_MODEL = "persisted_ready_snapshot_window"
WEB_VITRINA_SOURCE_SHEET_NAME = "DATA_VITRINA"
WEB_VITRINA_PERIOD_PLAN_VERSION = "delivery_contract_v1__web_vitrina_period_window_v1"
WEB_VITRINA_DEFAULT_PERIOD_DAYS = 14


def _effective_web_vitrina_metrics(metrics: list[MetricV2Item]) -> list[MetricV2Item]:
    """Keep the lightweight catalog and the full row builder in lockstep."""
    effective = visible_authenticated_buyer_metrics(
        extend_metrics_with_authenticated_buyer(
            extend_metrics_with_buyout_percent(
                extend_metrics_with_weighted_seller_price(
                    extend_metrics_with_sku_action_metrics(
                        extend_metrics_with_incident_stock_metrics(
                            extend_metrics_with_own_product_capital_metrics(
                                extend_metrics_with_proxy_v4(
                                    extend_metrics_with_our_wb_cost_metrics(
                                        extend_metrics_with_onec_stock_metrics(extend_metrics_with_card_rating(metrics))
                                    )
                                )
                            )
                        )
                    )
                )
            )
        )
    )
    effective = [m for m in effective if m.metric_key != search_position.WEIGHTED]
    for index, metric in enumerate(effective):
        if metric.metric_key == search_position.MEAN and metric.scope == "TOTAL":
            weighted = replace(metric, metric_key=search_position.WEIGHTED, label_ru=search_position.LABEL,
                               calc_ref="aggregate:weighted_avg:position_avg:orderCount")
            return [*effective[:index + 1], weighted, *effective[index + 1:]]
    return effective


FUNNEL_SECTION_LABEL = "Воронка"
FUNNEL_VIEW_METRIC_KEY = "view_count"
FUNNEL_TOTAL_VIEW_METRIC_KEY = "total_view_count"
FUNNEL_OPEN_CARD_METRIC_KEY = "open_card_count"
FUNNEL_TOTAL_OPEN_CARD_METRIC_KEY = "total_open_card_count"
FUNNEL_CTR_METRIC_KEY = "ctr"
FUNNEL_CTR_LABEL = "CTR в воронке"
FUNNEL_OPEN_CARD_LABEL = "Открытия карточки в воронке"
FUNNEL_DUPLICATE_VIEW_METRIC_KEYS = {"openCount", "total_openCount"}
@dataclass(frozen=True)
class _ScopeDescriptor:
    scope_kind: str
    scope_key: str
    scope_label: str
    group: str | None
    nm_id: int | None


@dataclass(frozen=True)
class _PeriodDateBinding:
    requested_date: str
    snapshot_as_of_date: str
    column_date: str
    missing: bool = False
    covering_snapshot: SheetVitrinaV1Envelope | None = None

    @property
    def storage_key(self) -> str:
        if self.covering_snapshot is not None:
            return self.snapshot_as_of_date + "|" + self.covering_snapshot.snapshot_id
        return self.snapshot_as_of_date


class SheetVitrinaV1WebVitrinaBlock:
    """Project a stable, grid-library-agnostic contract from the existing ready snapshot."""

    def __init__(
        self,
        *,
        runtime: RegistryUploadDbBackedRuntime,
        now_factory: Callable[[], datetime] | None = None,
        proxy_v4_parameters_resolver: Callable[[str], ProxyV4Parameters | None] | None = None,
        fbs_inventory_snapshot=None,
        dated_cell_context=None,
        lifecycle_quality_resolver=None,
        group_blocks=False,
    ) -> None:
        self.runtime = runtime
        self.group_blocks = group_blocks
        self.reporting_groups = []
        # Opt-in compiler context; ordinary HTTP reads retain their range rules.
        self.dated_cell_context = dated_cell_context
        self.lifecycle_quality_resolver = lifecycle_quality_resolver
        self._fbs_inventory_snapshot = fbs_inventory_snapshot
        self.now_factory = now_factory or (lambda: datetime.now(timezone.utc))
        self.proxy_v4_parameters_resolver = proxy_v4_parameters_resolver or (
            lambda business_date: load_proxy_v4_parameters_for_date(
                runtime=self.runtime,
                effective_date=business_date,
            )
        )

    @property
    def fbs_inventory_snapshot(self):
        if self._fbs_inventory_snapshot is not None:
            return self._fbs_inventory_snapshot
        from packages.application.fbs_accounting_runtime import load_inventory
        return load_inventory(self.runtime.runtime_dir, now=self.now_factory())

    @fbs_inventory_snapshot.setter
    def fbs_inventory_snapshot(self, value):
        self._fbs_inventory_snapshot = value

    def list_readable_dates(
        self,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        descending: bool = False,
    ) -> list[str]:
        try:
            exact_ready_dates = self.runtime.list_sheet_vitrina_ready_snapshot_dates_any_bundle(
                date_from=date_from,
                date_to=date_to,
            )
        except ValueError:
            return []
        default_visible_snapshot = _load_default_visible_snapshot(
            runtime=self.runtime,
            default_as_of_date=default_business_as_of_date(self.now_factory()),
        )
        return _merge_readable_dates(
            exact_ready_dates=exact_ready_dates,
            default_visible_snapshot=default_visible_snapshot,
            business_week_dates=_default_business_period_dates(self.now_factory()),
            date_from=date_from,
            date_to=date_to,
            descending=descending,
        )

    def list_materialized_readable_dates(
        self,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        descending: bool = False,
    ) -> list[str]:
        try:
            exact_ready_dates = self.runtime.list_sheet_vitrina_ready_snapshot_dates(
                date_from=date_from,
                date_to=date_to,
            )
        except ValueError:
            return []
        default_visible_snapshot = _load_default_visible_snapshot(
            runtime=self.runtime,
            default_as_of_date=default_business_as_of_date(self.now_factory()),
        )
        return _merge_readable_dates(
            exact_ready_dates=exact_ready_dates,
            default_visible_snapshot=default_visible_snapshot,
            business_week_dates=[],
            date_from=date_from,
            date_to=date_to,
            descending=descending,
        )

    def list_readable_dates_metadata(self, *, descending: bool = False) -> list[str]:
        """Same shell calendar as the full read without decoding snapshot rows."""
        default_columns = self.runtime.list_default_sheet_vitrina_ready_date_columns(
            default_as_of_date=default_business_as_of_date(self.now_factory()),
        )
        return _merge_readable_dates(
            exact_ready_dates=(
                self.runtime.list_sheet_vitrina_ready_snapshot_dates_any_bundle()
                + default_columns
            ),
            default_visible_snapshot=None,
            business_week_dates=_default_business_period_dates(self.now_factory()),
            date_from=None,
            date_to=None,
            descending=descending,
        )

    def metric_catalog_metadata(self) -> list[MetricV2Item]:
        """The complete authorized metric definitions without reading table rows."""
        return _effective_web_vitrina_metrics(self.runtime.load_current_state().metrics_v2)

    def build(
        self,
        *,
        page_route: str,
        read_route: str,
        as_of_date: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        output_row_ids: frozenset[str] | None = None,
        _verification_rows: bool = False,
    ) -> WebVitrinaContractV1:
        now = self.now_factory()
        fbs_lifecycle_fallback = load_owner_paused_fallback(
            self.runtime.runtime_dir
        )
        lifecycle_quality_resolver = (
            fbs_lifecycle_fallback.resolve
            if fbs_lifecycle_fallback is not None
            else self.lifecycle_quality_resolver
        )
        current_state = self.runtime.load_current_state()
        from packages.application.vitrina_catalog import catalog_read_mode, reporting_config
        if catalog_read_mode() == 'unified':
            config, _ = reporting_config(self.runtime.db_path, current_state.config_v2, canonical_groups=True)
            current_state = replace(current_state, config_v2=config)
        if self.group_blocks:
            from packages.application.vitrina_catalog import reporting_config, reporting_groups
            from packages.application.web_vitrina_window_read_context import borrowed_operational_connection
            conn = borrowed_operational_connection(self.runtime.db_path)
            if conn is None:
                raise ValueError('group_blocks_requires_pinned_context')
            self.reporting_groups = reporting_groups(conn)
            if self.reporting_groups:
                config, reporting = reporting_config(self.runtime.db_path, current_state.config_v2, canonical_groups=True)
                keys = {g['group_key'] for g in self.reporting_groups}
                if any(x.group not in keys for x in config):
                    raise ValueError('reporting_group_identity_unmapped')
                current_state = replace(current_state, config_v2=config)
        from packages.application.fulfillment_capital import Basis, KEYS, OTHER, TOTAL_KEYS, apply_capital, seal
        requested = output_row_ids
        if self.group_blocks and output_row_ids is not None and any(
            rid.startswith("GROUP:") and rid.endswith("|total_our_wb_unit_cost_rub") for rid in output_row_ids
        ):
            # Even a one-group request needs the native template and dated
            # SKU costs before the provisional intake can complete its weight.
            output_row_ids = output_row_ids.union(
                {"TOTAL|total_our_wb_unit_cost_rub"},
                (f"SKU:{item.nm_id}|our_wb_unit_cost_rub" for item in current_state.config_v2 if item.enabled))
        if self.group_blocks and output_row_ids is not None and any(
            rid.startswith("GROUP:") and rid.partition("|")[2] in (
                FUNNEL_CTR_METRIC_KEY, FUNNEL_TOTAL_OPEN_CARD_METRIC_KEY, FUNNEL_TOTAL_VIEW_METRIC_KEY)
            for rid in output_row_ids
        ):
            # Group rows are built from TOTAL templates and individual SKU
            # observations. Keep both through period selection and normalization
            # even when this page has no day policies or visible SKU rows.
            output_row_ids = output_row_ids.union(
                (f"TOTAL|{key}" for key in (FUNNEL_TOTAL_OPEN_CARD_METRIC_KEY, FUNNEL_TOTAL_VIEW_METRIC_KEY)),
                (f"SKU:{item.nm_id}|{key}" for item in current_state.config_v2 if item.enabled
                 for key in (FUNNEL_OPEN_CARD_METRIC_KEY, FUNNEL_VIEW_METRIC_KEY)))
        if output_row_ids is not None and any(k.split("|")[-1] in KEYS for k in output_row_ids):
            # A one-row window needs the same five dated operands as a full day.
            output_row_ids = output_row_ids.union(
                (f"SKU:{item.nm_id}|{key}" for item in current_state.config_v2 for pair in OTHER for key in pair),
                ("TOTAL|" + key for key in TOTAL_KEYS))
        if output_row_ids is not None:
            from packages.application.day_capital_sources import with_wb_quantities
            output_row_ids = with_wb_quantities(output_row_ids)
        source_row_ids = (
            _window_source_row_ids(output_row_ids, current_state.config_v2)
            if output_row_ids is not None else None
        )
        _validate_period_request(as_of_date=as_of_date, date_from=date_from, date_to=date_to)
        read_model = WEB_VITRINA_READ_MODEL
        source_status_snapshot_as_of_date = ""
        if date_from and date_to:
            default_visible_snapshot = _load_default_visible_snapshot(
                runtime=self.runtime,
                default_as_of_date=default_business_as_of_date(now),
            )
            snapshot, period_date_bindings = _build_period_snapshot(
                runtime=self.runtime,
                date_from=date_from,
                date_to=date_to,
                default_visible_snapshot=default_visible_snapshot,
                source_row_ids=source_row_ids,
                output_row_ids=output_row_ids,
                dated_cell_context=self.dated_cell_context,
            )
            from packages.application.web_vitrina_window_read_context import active_window_read_context
            window_status_loader = None
            if output_row_ids is not None and active_window_read_context() is not None:
                status_cache: dict[tuple[str, bool], Any] = {}

                def window_status_loader(*, as_of_date: str, current_bundle_only: bool = False) -> Any:
                    key = (as_of_date, current_bundle_only)
                    if key not in status_cache:
                        status_cache[key] = _window_refresh_status_metadata(
                            self.runtime, as_of_date=as_of_date,
                            current_bundle_only=current_bundle_only,
                        )
                    return status_cache[key]

            refreshed_at = _resolve_period_refreshed_at(
                runtime=self.runtime,
                period_date_bindings=period_date_bindings,
                status_loader=window_status_loader,
            )
            period_refresh_summary = _resolve_period_refresh_summary(
                runtime=self.runtime,
                period_date_bindings=period_date_bindings,
                status_loader=window_status_loader,
            )
            source_status_snapshot_as_of_date = _last_materialized_snapshot_as_of_date(period_date_bindings)
            data_sheet_row_count = len(snapshot.sheets[0].rows) if snapshot.sheets else 0
            read_model = WEB_VITRINA_PERIOD_READ_MODEL
            buyout_source_dates = [
                binding.column_date
                for binding in period_date_bindings
                if not binding.missing
            ]
        else:
            if as_of_date:
                snapshot = self.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=as_of_date)
            else:
                snapshot = _load_default_visible_snapshot(
                    runtime=self.runtime,
                    default_as_of_date=default_business_as_of_date(now),
                )
                if snapshot is None:
                    raise ValueError("sheet_vitrina_v1 ready snapshot missing: no readable snapshots are materialized")
            refresh_status = self.runtime.load_sheet_vitrina_refresh_status(as_of_date=snapshot.as_of_date)
            refreshed_at = refresh_status.refreshed_at
            period_refresh_summary = _active_refresh_summary(refresh_status)
            source_status_snapshot_as_of_date = snapshot.as_of_date
            data_sheet_row_count = refresh_status.sheet_row_counts.get(WEB_VITRINA_SOURCE_SHEET_NAME, 0)
            buyout_source_dates = list(snapshot.date_columns)
        snapshot = apply_warehouse_business_projection_overlay(
            self.runtime,
            snapshot=snapshot,
        )
        auto_update_state = self.runtime.load_sheet_vitrina_auto_update_state()
        manual_state = self.runtime.load_sheet_vitrina_manual_operator_state()
        load_window_status = _resolve_latest_load_window_status(
            runtime=self.runtime,
            now=now,
            status_loader=window_status_loader if date_from and date_to else None,
        )
        data_sheet = _require_data_sheet(snapshot)
        day_coverage = (snapshot.metadata or {}).get("metric_completeness_by_date", {})
        if day_coverage and output_row_ids is not None:
            from packages.application.metric_completeness import coverage_operands
            output_row_ids = coverage_operands(day_coverage, output_row_ids)

        config_by_nm_id = {
            int(item.nm_id): item
            for item in current_state.config_v2
        }
        effective_metrics = _effective_web_vitrina_metrics(current_state.metrics_v2)
        metrics_by_key = {
            str(item.metric_key): item
            for item in effective_metrics
        }
        presentation_arguments: dict[str, Any] = {}
        if lifecycle_quality_resolver is not None:
            presentation_arguments["lifecycle_quality_resolver"] = (
                lifecycle_quality_resolver
            )
        server_cell_presentation = _read_time_warehouse_cell_presentation(
            runtime=self.runtime,
            now=now,
            snapshot=snapshot,
            enabled_config=[item for item in current_state.config_v2 if item.enabled],
            displayed_metrics=effective_metrics,
            **presentation_arguments,
        )
        row_updated_at_by_id = _resolve_row_updated_at_by_id(
            snapshot, fallback_updated_at=refreshed_at,
        )
        window_operands = (
            _window_compact_operands(
                data_sheet.rows, date_columns=snapshot.date_columns,
                row_updated_at_by_id=row_updated_at_by_id,
                server_cell_presentation=server_cell_presentation,
            ) if output_row_ids is not None else None
        )
        from packages.application.management_inventory_history import legacy_wb_operands
        for row_id, cells in legacy_wb_operands(snapshot).items():
            for day, operand in cells.items():
                server_cell_presentation.setdefault(row_id, {}).setdefault(day, {})['legacy_wb_operand'] = operand
        rows = _normalize_rows(
            data_sheet.rows,
            date_columns=snapshot.date_columns,
            config_by_nm_id=config_by_nm_id,
            metrics_by_key=metrics_by_key,
            row_updated_at_by_id=row_updated_at_by_id,
            server_cell_presentation=server_cell_presentation,
            row_ids=(
                _window_normalized_row_ids(output_row_ids)
                if output_row_ids is not None else None
            ),
        )
        if output_row_ids is None or any(
            row_id.endswith("|" + metric)
            for row_id in output_row_ids
            for metric in (
                PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY,
                PROXY_V4_TOTAL_MARGIN_PER_UNIT_RUB_METRIC_KEY,
            )
        ):
            rows = _include_proxy_v4_unit_margin_rows(
            rows,
            runtime=self.runtime,
            date_columns=snapshot.date_columns,
            enabled_config=[item for item in current_state.config_v2 if item.enabled],
            sku_metric=metrics_by_key[PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY],
            total_metric=metrics_by_key[
                PROXY_V4_TOTAL_MARGIN_PER_UNIT_RUB_METRIC_KEY
            ],
            parameters_for_date=self.proxy_v4_parameters_resolver,
            output_row_ids=output_row_ids,
            window_operands=window_operands,
            preserve_materialized_sku_rows=self.dated_cell_context is not None,
            )
        buyout_weights = {}
        if output_row_ids is None or any(
            row_id.endswith("|" + BUYOUT_PERCENT_METRIC_KEY)
            for row_id in output_row_ids
        ):
            rows = _include_buyout_percent_rows(
            rows,
            runtime=self.runtime,
            date_columns=snapshot.date_columns,
            source_snapshot_dates=buyout_source_dates,
            enabled_config=[item for item in current_state.config_v2 if item.enabled],
            metric=metrics_by_key[BUYOUT_PERCENT_METRIC_KEY],
            current_business_date=date.fromisoformat(current_business_date_iso(now)),
            output_row_ids=output_row_ids,
            weights=buyout_weights,
            )
        inventory_planning_model = InventoryPlanningReadModel(
            db_path=self.runtime.db_path
        )
        from packages.application.web_vitrina_window_read_context import active_window_read_context
        planning_options = (
            {"business_date": current_business_date_iso(now)}
            if active_window_read_context() is not None else {}
        )
        inventory_planning = (
            inventory_planning_model.current(
                lifecycle_quality_resolver=lifecycle_quality_resolver,
                **planning_options,
            )
            if lifecycle_quality_resolver is not None
            else inventory_planning_model.current(**planning_options)
        )
        inventory_current_date = str(
            (inventory_planning.get("wb") or {}).get("snapshot_date") or ""
        )
        history_arguments: dict[str, Any] = {}
        if lifecycle_quality_resolver is not None:
            history_arguments["lifecycle_quality_resolver"] = (
                lifecycle_quality_resolver
            )
        from packages.application.management_inventory_history import read_management_inventory_history
        inventory_history = read_management_inventory_history(
            self.runtime.db_path, runtime_dir=self.runtime.runtime_dir, plan=snapshot,
            current_date=inventory_current_date, **history_arguments,
        )
        if self.dated_cell_context is not None:
            inventory_history = {**inventory_history,
                "facilities": list(self.dated_cell_context["facilities"])}
        rows = extend_rows_with_inventory_planning(
            rows,
            planning=inventory_planning,
            history=inventory_history,
            date_columns=list(snapshot.date_columns),
            enabled_config=[item for item in current_state.config_v2 if item.enabled],
            output_row_ids=output_row_ids,
            legacy_wb_history_present=(
                self.dated_cell_context["legacy_wb_present"]
                if self.dated_cell_context is not None else
                _window_legacy_wb_history_present(window_operands, snapshot.date_columns)
                if window_operands is not None else None
            ),
            force_catalog=(self.dated_cell_context is not None
                           and self.dated_cell_context["inventory_catalog_present"]),
            catalog_scope_keys=(tuple(self.dated_cell_context["history_scope_keys"])
                                if self.dated_cell_context is not None else ()),
            catalog_scope_identities=(self.dated_cell_context["history_scope_identities"]
                                      if self.dated_cell_context is not None else None),
        )
        rows = apply_breakglass_last_good_overlay(
            rows,
            db_path=self.runtime.db_path,
            date_columns=snapshot.date_columns,
        )
        if fbs_lifecycle_fallback is not None:
            if fbs_lifecycle_fallback.has_last_good:
                rows = apply_fbs_last_good_presentation(
                    rows,
                    reason_ru=fbs_lifecycle_fallback.reason_ru,
                    last_good_at=fbs_lifecycle_fallback.last_good_at,
                    source_as_of_date=fbs_lifecycle_fallback.source_as_of_date,
                )
            else:
                rows = apply_fbs_unavailable_presentation(
                    rows,
                    reason_ru=fbs_lifecycle_fallback.reason_ru,
                )
        from packages.application.fbs_accounting_runtime import load as load_accounting, load_management_inventory
        accounting_book, _ = load_accounting(self.runtime.runtime_dir)
        management_book_mode = accounting_book is not None and self._fbs_inventory_snapshot is None
        today = current_business_date_iso(now)
        accounting_metadata = dict(snapshot.metadata or {})
        bases = {day: Basis.missing(day, "missing_book")
                 for day in accounting_metadata.get("fbs_accounting_bindings", {})
                 if self._fbs_inventory_snapshot is None and day in snapshot.date_columns and day <= today}
        if management_book_mode:
            bases = {day: Basis.missing(day) for day in snapshot.date_columns
                     if accounting_book["effective_date"] <= day <= today
                     and (accounting_book["active"] or day < today)}
            inventory_snapshot = load_management_inventory(self.runtime.runtime_dir, snapshot, now=now,
                current=accounting_book, bases=bases, db_path=self.runtime.db_path,
                dated=inventory_history["dates"].get(today))
        else:
            inventory_snapshot = self.fbs_inventory_snapshot
        rows = restore_materialized_official_fbs_estimates(
            rows,
            presentation=dict(snapshot.metadata or {}).get("server_cell_presentation", {}),
        )
        rows = restore_management_history(
            rows, presentation=dict(snapshot.metadata or {}).get("server_cell_presentation", {}),
            business_date=current_business_date_iso(now),
        )
        if management_book_mode:
            from packages.application.fbs_accounting_historical_history import restore_revision_rows
            rows=restore_revision_rows(rows,runtime=self.runtime,plan=snapshot,
                inventory_history=inventory_history, business_date=today, bases=bases)
        if current_business_date_iso(now) in snapshot.date_columns:
            if inventory_snapshot is not None:
                rows = inventory_snapshot.apply_rows(rows, business_date=current_business_date_iso(now))
                current_estimate = {"available": True}
            elif not management_book_mode:
                current_estimate = build_current_official_fbs_estimate(
                    self.runtime.db_path, nm_ids=[item.nm_id for item in current_state.config_v2 if item.enabled], now=now,
                )
                rows = apply_current_official_fbs_estimate(
                    rows, estimate=current_estimate, compact_operands=window_operands,
                )
            else:
                current_estimate = {"available": False}
            import sqlite3
            from packages.application.web_vitrina_window_read_context import borrowed_operational_connection
            borrowed = borrowed_operational_connection(self.runtime.db_path)
            with (borrowed if borrowed is not None else sqlite3.connect(self.runtime.db_path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                if borrowed is None:
                    conn.execute('PRAGMA query_only=ON')
                parameters = dated_parameters(conn, current_business_date_iso(now)) if current_estimate.get('available') else None
            if not management_book_mode and (
                output_row_ids is None or any(
                    "proxy_" in row_id.split("|", 1)[-1]
                    for row_id in output_row_ids
                )
            ):
                rows = recalculate_current_rows(rows, business_date=current_business_date_iso(now), parameters=parameters,
                    original_presentation=dict(snapshot.metadata or {}).get('server_cell_presentation', {}),
                    snapshot_id=snapshot.snapshot_id, output_row_ids=output_row_ids,
                    window_operands=window_operands)
        yesterday = yesterday_date(current_business_date_iso(now))
        if yesterday in snapshot.date_columns and not management_book_mode:
            import sqlite3
            from packages.application.web_vitrina_window_read_context import borrowed_operational_connection
            borrowed = borrowed_operational_connection(self.runtime.db_path)
            with (borrowed if borrowed is not None else sqlite3.connect(self.runtime.db_path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                if borrowed is None:
                    conn.execute('PRAGMA query_only=ON')
                previous_parameters = dated_parameters(conn, yesterday)
            rows = recalculate_yesterday_rows(rows, business_date=current_business_date_iso(now),
                parameters=previous_parameters, original_presentation=dict(snapshot.metadata or {}).get('server_cell_presentation', {}),
                snapshot_id=snapshot.snapshot_id, output_row_ids=output_row_ids,
                window_operands=window_operands)
        corrected_dates = corrected_proxy_dates(rows, compact_operands=window_operands)
        if corrected_dates:
            import sqlite3
            from packages.application.web_vitrina_window_read_context import borrowed_operational_connection
            borrowed = borrowed_operational_connection(self.runtime.db_path)
            with (borrowed if borrowed is not None else sqlite3.connect(self.runtime.db_path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                if borrowed is None:
                    conn.execute('PRAGMA query_only=ON')
                corrected_parameters = {day: dated_parameters(conn, day) for day in corrected_dates}
            rows = recalculate_corrected_unit_margin_rows(
                rows, parameters=corrected_parameters,
                compact_operands=window_operands,
            )
        from packages.application.sheet_vitrina_v1_inventory_planning import restore_finalized_inventory_history
        rows = restore_finalized_inventory_history(rows, history=inventory_history,
                                                  current_date=current_business_date_iso(now))
        rows = include_card_rating_rows(rows, config=current_state.config_v2,
            dates=snapshot.date_columns, metrics=metrics_by_key)
        rows = _apply_funnel_operator_presentation(rows, date_columns=snapshot.date_columns)
        from packages.application.metric_completeness import aggregate_counters
        rows = aggregate_counters(
            rows, dates=snapshot.date_columns, compact_operands=window_operands,
        )
        discounts = discount_windows(rows, snapshot.date_columns,
            (snapshot.metadata or {}).get("sku_catalog_scopes"), (snapshot.metadata or {}).get("day_sources_v1") or {})
        rows = _include_authenticated_discount_total_row(
            rows, date_columns=snapshot.date_columns,
            metric=metrics_by_key[AVG_EFFECTIVE_DISCOUNT_METRIC_KEY],
            window_operands=window_operands,
            discount_by_day=discounts,
        )
        from packages.application.rating_star_history import TOTAL_ROW, apply_rating_total, dated_rating_results
        rating_results = {}
        if output_row_ids is None or any(r.endswith("|avg_card_rating") for r in output_row_ids):
            rating_results = dated_rating_results(self.runtime.runtime_dir, snapshot.date_columns,
                (dict(snapshot.metadata or {}).get("server_cell_presentation") or {}).get(TOTAL_ROW, {}))
            rows = apply_rating_total(rows, snapshot.date_columns, rating_results)
        if self.group_blocks and self.reporting_groups:
            from packages.application.web_vitrina_group_blocks import include_group_rows, accepted_source_statuses, accepted_cost_basis
            from packages.application.calculation_parameters import CalculationParametersBlock
            # Native history uses one row template for every date. A move of
            # the last SKU must not delete the group's earlier rows or create
            # cells in unrelated, never-used groups on a day with no evidence.
            group_keys = None
            if self.dated_cell_context is not None:
                group_keys = {item.group for item in current_state.config_v2 if item.enabled}
                group_keys.update(move["previous_group"] for row in reporting["items"]
                                  for move in row.get("group_history", []))
            rows = include_group_rows(rows, groups=self.reporting_groups, catalog_group_keys=group_keys,
                window_operands=window_operands, discount_by_day=discounts,
                catalog_scopes=dict(snapshot.metadata or {}).get("sku_catalog_scopes"),
                config=[x for x in current_state.config_v2 if x.enabled], metrics=metrics_by_key,
                formulas={x.formula_id: x for x in current_state.formulas_v2},
                dates=snapshot.date_columns, runtime=self.runtime, today=current_business_date_iso(now),
                parameters3=CalculationParametersBlock(runtime=self.runtime).parameters_for_date,
                parameters4=self.proxy_v4_parameters_resolver, quality_resolver=lifecycle_quality_resolver,
                cost_basis=accepted_cost_basis(self.runtime, dict(snapshot.metadata or {}), snapshot.date_columns),
                rating_results=rating_results,
                source_statuses=(dict(snapshot.metadata or {}).get('group_source_statuses', [])
                    if date_from and date_to else [status for day in snapshot.date_columns
                        for status in accepted_source_statuses(snapshot, column_date=day)]))
        if output_row_ids is None or any(r.endswith("|" + search_position.WEIGHTED) for r in output_row_ids):
            rows = search_position.include_weighted_positions(
                rows, dates=snapshot.date_columns, config=[x for x in current_state.config_v2 if x.enabled],
                catalog_scopes=(snapshot.metadata or {}).get("sku_catalog_scopes"), compact=window_operands,
            )
        from packages.application.fbs_accounting_degraded import apply_degraded_rows
        rows = apply_degraded_rows(rows,
            presentation=dict(snapshot.metadata or {}).get('server_cell_presentation', {}))
        from packages.application.web_vitrina_official_fbs import restore_frozen_wb_components
        rows = restore_frozen_wb_components(rows,
            presentation=dict(snapshot.metadata or {}).get('server_cell_presentation', {}))
        if (management_book_mode and current_business_date_iso(now) in snapshot.date_columns
                and (inventory_snapshot is None or inventory_snapshot.payload().get("quality") == "unavailable")):
            rows = restore_materialized_official_fbs_estimates(rows,
                presentation=dict(snapshot.metadata or {}).get('server_cell_presentation', {}), quantity_only=True)
            # The accounting book can withhold valuation, but does not own the
            # independently proven official declared FBS quantity.
            quantity = build_current_official_fbs_estimate(
                self.runtime.db_path, nm_ids=[item.nm_id for item in current_state.config_v2 if item.enabled],
                now=now, quantity_only=True,
            )
            rows = apply_current_official_fbs_estimate(rows, estimate=quantity, compact_operands=window_operands)
        group_members = {}
        if management_book_mode and self.group_blocks and self.reporting_groups:
            from packages.application.web_vitrina_official_fbs import restore_official_quantity_groups
            from packages.application.web_vitrina_group_blocks import published_group_membership
            quantity_scopes = (snapshot.metadata or {}).get("sku_catalog_scopes")
            for quantity_day in snapshot.date_columns:
                quantity_groups, quantity_members = published_group_membership(
                    catalog_scopes=quantity_scopes,
                    groups=self.reporting_groups, config=[x for x in current_state.config_v2 if x.enabled],
                    dates=[quantity_day])
                group_members.update(quantity_members)
                # Before the dated catalog, published_group_membership returns
                # today's config. A later SKU is not a missing historical asset.
                basis = bases.get(quantity_day)
                if (basis and basis.data and quantity_members[quantity_day] is not None
                        and quantity_day not in (quantity_scopes or {}).get("group_membership_by_date", {})):
                    group_members[quantity_day] = [item for item in quantity_members[quantity_day]
                        if str(item.nm_id) in basis.data["rows"]]
                if quantity_members[quantity_day] is not None:
                    rows = restore_official_quantity_groups(rows, groups=quantity_groups,
                        config=quantity_members[quantity_day], metrics=metrics_by_key,
                        runtime=self.runtime, day=quantity_day, catalog_scopes=quantity_scopes)
        if bases:
            from packages.application.fbs_accounting_degraded import degraded_dates
            for day, cell in degraded_dates(accounting_metadata.get("server_cell_presentation", {})).items():
                if day in bases:
                    bases[day] = Basis.missing(day, cell["reason_code"])
        from packages.application.day_capital_sources import apply_wb_estimates
        rows, bases = apply_wb_estimates(rows, metadata=snapshot.metadata or {}, bases=bases, group_members=group_members)
        rows, capital_proofs = apply_capital(rows, bases=bases, group_members=group_members)
        from packages.application.ads_spend_presentation import verified_presentation
        from packages.application.ads_spend_verification import verified_days
        from packages.application.ready_publication import readonly
        from packages.application.wb_incident_policy import canonical_seller_id
        with readonly(self.runtime.db_path) as spend_conn:
            proofs = verified_days(spend_conn, canonical_seller_id(), snapshot.date_columns)
        rows = verified_presentation(rows, proofs)
        from packages.application.vitrina_fbo_intake_cost import apply_rows as apply_intake_cost
        intake_dates = [
            day for day in snapshot.date_columns
            if day != current_business_date_iso(now) or (management_book_mode and inventory_snapshot is not None)
        ]
        if management_book_mode:
            rows = apply_intake_cost(rows, runtime=self.runtime, metadata=snapshot.metadata or {},
                                     dates=intake_dates)
            from packages.application.vitrina_last_known_cost import display_closed_costs
            rows = display_closed_costs(rows, snapshot.metadata or {}, intake_dates)
        if day_coverage:
            from packages.application.metric_completeness import apply_day_coverage
            rows = apply_day_coverage(rows, by_date=day_coverage, today=current_business_date_iso(now),
                                      compact_operands=window_operands, buyout_by_date=buyout_weights)
            from packages.application.web_vitrina_group_blocks import check_funnel_aggregates
            rows = check_funnel_aggregates(rows, day_coverage, (snapshot.metadata or {}).get("sku_catalog_scopes") or {})
        if buyout_weights:
            rows = _label_buyout_estimates(rows, buyout_weights)
        from packages.application.day_publication_projection import apply_retained
        rows = apply_retained(rows, snapshot.metadata)
        from packages.application.web_vitrina_wb_districts import add_wb_districts
        with readonly(self.runtime.db_path) as stock_conn:
            rows = add_wb_districts(rows, conn=stock_conn, planning=inventory_planning.get("wb") or {}, now=now)
        from packages.application.vitrina_catalog import filter_visible_rows
        visible_rows = filter_visible_rows(self.runtime.db_path, rows)
        if not _verification_rows:
            rows = visible_rows
        if requested is not None:
            rows = [row for row in rows if row.row_id in requested]
        if capital_proofs:
            visible = {row.row_id for row in rows}
            for day, proof in capital_proofs.items():
                expected = proof.pop("expected")
                capital_proofs[day] = seal(proof, {k: v for k, v in expected.items() if k in visible})
        source_temporal_policies = effective_source_temporal_policies(snapshot.source_temporal_policies)
        current_incident_policy = get_policy_state(
            self.runtime,
            snapshot_date=current_business_date_iso(now),
        )

        projection_metadata = deepcopy(dict(snapshot.metadata or {}).get("warehouse_business_projection") or {})
        projection_metadata.pop("dated_group_ids", None)
        projection_metadata.pop("hidden_row_ids", None)
        if _verification_rows:
            projection_metadata["hidden_row_ids"] = sorted(
                {r.row_id for r in rows} - {r.row_id for r in visible_rows})
        if self.group_blocks and len(snapshot.date_columns) == 1:
            # The table has one current group label, but its totals use the
            # roster published for each date. Bind the latter to the day unit.
            from packages.application.web_vitrina_view_model import _group_id
            day = snapshot.date_columns[0]
            proof = (snapshot.metadata or {}).get("sku_catalog_scopes") or {}
            roster = proof.get("group_membership_by_date", {}).get(day)
            dated = proof.get("day_scopes", {}).get(day, {})
            if (dated.get("business_date") == day and dated.get("scope_version")
                    and not dated.get("unmapped_nm_ids") and roster and roster == dated.get("group_membership")):
                projection_metadata["dated_group_ids"] = {
                    str(n): _group_id(g) for n, g in roster.items() if g}
        if capital_proofs:
            projection_metadata["fulfillment"] = capital_proofs
        if inventory_snapshot is not None and current_business_date_iso(now) in snapshot.date_columns:
            candidate = inventory_snapshot.payload()
            projection_metadata["fbs_inventory_candidate"] = {
                "candidate_only": candidate["candidate_only"], "date": candidate["date"], "version_id": candidate["version_id"],
                "source": candidate["source"],
            }
        return WebVitrinaContractV1(
            contract_name=WEB_VITRINA_CONTRACT_NAME,
            contract_version=WEB_VITRINA_CONTRACT_VERSION,
            page_route=page_route,
            read_route=read_route,
            meta=WebVitrinaContractMeta(
                snapshot_id=snapshot.snapshot_id,
                bundle_version=current_state.bundle_version,
                as_of_date=snapshot.as_of_date,
                business_timezone=CANONICAL_BUSINESS_TIMEZONE_NAME,
                date_columns=list(snapshot.date_columns),
                temporal_slots=list(snapshot.temporal_slots),
                generated_at=_to_utc_timestamp(now),
                refreshed_at=refreshed_at,
                row_count=len(rows),
                incident_policy_badge=policy_badge(current_incident_policy),
                incident_projection_quality=_incident_projection_quality_badge(
                    snapshot,
                    refreshed_at=refreshed_at,
                ),
                warehouse_business_projection=projection_metadata,
                inventory_history_version=inventory_fingerprint({
                    "policy": INVENTORY_POLICY_VERSION,
                    "dates": {day: {"finalization": value.get("finalization_digest", ""),
                                    "capture": value.get("source_digest", "")}
                              for day, value in inventory_history.get("dates", {}).items()}}),
            ),
            status_summary=WebVitrinaContractStatusSummary(
                refresh_status=str(period_refresh_summary["status"]),
                refresh_status_label=str(period_refresh_summary["label"]),
                refresh_status_tone=str(period_refresh_summary["tone"]),
                refresh_status_reason=str(period_refresh_summary["reason"]),
                read_model=read_model,
                source_sheet_name=WEB_VITRINA_SOURCE_SHEET_NAME,
                bundle_version=current_state.bundle_version,
                activated_at=current_state.activated_at,
                refreshed_at=refreshed_at,
                business_now=to_business_datetime(now).replace(microsecond=0).isoformat(),
                current_business_date=current_business_date_iso(now),
                default_as_of_date=default_business_as_of_date(now),
                source_status_snapshot_as_of_date=source_status_snapshot_as_of_date,
                last_auto_run_status=auto_update_state.last_run_status or "never",
                last_auto_run_started_at=auto_update_state.last_run_started_at,
                last_auto_run_finished_at=auto_update_state.last_run_finished_at,
                last_successful_auto_update_at=auto_update_state.last_successful_auto_update_at,
                last_successful_manual_refresh_at=manual_state.last_successful_manual_refresh_at,
                last_successful_manual_load_at=manual_state.last_successful_manual_load_at,
                source_policy_counts=_count_values(source_temporal_policies),
                source_count=len(source_temporal_policies),
                data_sheet_row_count=data_sheet_row_count or len(rows),
                refresh_outcome_counts=dict(period_refresh_summary["counts"]),
                load_window_status=load_window_status,
            ),
            schema=_build_schema(snapshot),
            rows=rows,
            capabilities=WebVitrinaContractCapabilities(
                sortable=True,
                filterable=True,
                exportable=False,
                read_only=True,
                grid_library_agnostic=True,
                thin_page_shell=True,
            ),
        )


def _read_time_warehouse_cell_presentation(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    now: datetime,
    snapshot: SheetVitrinaV1Envelope,
    enabled_config: list[ConfigV2Item],
    displayed_metrics: list[MetricV2Item],
    lifecycle_quality_resolver: Callable[
        [str, Iterable[int] | None], Mapping[str, Any]
    ]
    | None = None,
) -> dict[str, dict[str, dict[str, str]]]:
    """Revalidate the active warehouse date before serving persisted UI state.

    Ready snapshots remain immutable historical evidence, but their presentation
    metadata must not keep a certified/green interpretation after a mutable
    supplier source changed and targeted replay is queued or failed.  Only the
    current functional business date is revalidated; closed dates continue to
    use their exact persisted version instead of current evidence.
    """

    snapshot_metadata = dict(getattr(snapshot, "metadata", {}) or {})
    raw_presentation = snapshot_metadata.get("server_cell_presentation")
    presentation: dict[str, dict[str, dict[str, str]]] = (
        deepcopy(raw_presentation) if isinstance(raw_presentation, Mapping) else {}
    )
    business_date = current_business_date_iso(now)
    if business_date not in {str(value) for value in snapshot.date_columns}:
        return presentation

    from packages.application.web_vitrina_window_read_context import active_window_read_context
    capital = OwnProductCapitalBlock(
        runtime=runtime,
        **({"timestamp_factory": lambda: now.isoformat()}
           if active_window_read_context() is not None else {}),
    )
    cutover_date = capital.functional_warehouse_cutover_date()
    if not cutover_date or business_date < cutover_date:
        return presentation

    frozen_config = _frozen_snapshot_warehouse_config(
        snapshot=snapshot,
        current_enabled_config=enabled_config,
        business_date=business_date,
    )
    lookup_arguments: dict[str, Any] = {}
    if lifecycle_quality_resolver is not None:
        lookup_arguments["lifecycle_quality_resolver"] = (
            lifecycle_quality_resolver
        )
    exact_state = capital.load_daily_metric_lookup(
        business_date,
        requested_nm_ids=[item.nm_id for item in frozen_config],
        revalidate_current_sources=True,
        **lookup_arguments,
    )

    # A persisted warning or implicit green state is only valid for the frozen
    # source fingerprint.  Clear the active date for canonical warehouse rows,
    # then rebuild it from the same centralized presentation function used by
    # the heavy publisher.  Unrelated metrics and closed dates are untouched.
    for row_id in list(presentation):
        metric_key = str(row_id).split("|", 1)[1] if "|" in str(row_id) else ""
        by_date = presentation.get(row_id)
        if metric_key not in set(OWN_PRODUCT_CAPITAL_METRIC_KEYS) or not isinstance(by_date, dict):
            continue
        by_date.pop(business_date, None)
        if not by_date:
            presentation.pop(row_id, None)

    coverage_by_date = snapshot_metadata.get("warehouse_history_coverage")
    published_version_id = ""
    if isinstance(coverage_by_date, Mapping):
        published_coverage = coverage_by_date.get(business_date)
        if isinstance(published_coverage, Mapping):
            published_version_id = str(
                published_coverage.get("functional_version_id") or ""
            )
    loaded_version_ids = {
        str(state.get("_warehouse_version_id") or "")
        for state in exact_state.values()
        if str(state.get("_warehouse_version_id") or "")
    }
    loaded_version_is_active = bool(exact_state) and all(
        bool(state.get("_warehouse_version_is_active"))
        for state in exact_state.values()
    )
    if (
        not published_version_id
        or loaded_version_ids != {published_version_id}
        or not loaded_version_is_active
    ):
        reason = (
            "Исторические данные отсутствуют: числовое значение витрины и текущая "
            "функциональная версия склада ещё не опубликованы одним согласованным "
            "снимком. Старое значение скрыто до targeted publication."
        )
        metric_keys = {
            item.metric_key
            for item in displayed_metrics
            if item.metric_key in set(OWN_PRODUCT_CAPITAL_METRIC_KEYS)
        }
        for item in frozen_config:
            for metric_key in metric_keys & set(OWN_PRODUCT_CAPITAL_SKU_METRIC_KEYS):
                presentation.setdefault(f"SKU:{item.nm_id}|{metric_key}", {})[
                    business_date
                ] = {
                    "state": "unavailable",
                    "tone": "neutral",
                    "reason": reason,
                    "source": "WebCore",
                }
        for metric_key in metric_keys & set(OWN_PRODUCT_CAPITAL_TOTAL_METRIC_KEYS):
            presentation.setdefault(f"TOTAL|{metric_key}", {})[business_date] = {
                "state": "unavailable",
                "tone": "neutral",
                "reason": reason,
                "source": "WebCore",
            }
        return presentation

    revalidated = _own_product_capital_cell_presentation(
        enabled_config=frozen_config,
        displayed_metrics=displayed_metrics,
        temporal_slots=[
            SimpleNamespace(
                slot_key="read_time_current",
                slot_label="read_time_current",
                column_date=business_date,
            )
        ],
        live_sources=SimpleNamespace(
            slot_lookups={
                "read_time_current": SimpleNamespace(
                    own_product_capital_lookup=exact_state,
                    own_product_capital_cutover_date=cutover_date,
                )
            }
        ),
    )
    for row_id, by_date in revalidated.items():
        presentation.setdefault(row_id, {}).update(by_date)
    return presentation


def _frozen_snapshot_warehouse_config(
    *,
    snapshot: SheetVitrinaV1Envelope,
    current_enabled_config: list[ConfigV2Item],
    business_date: str | None = None,
) -> list[ConfigV2Item]:
    """Recover the SKU scope frozen into a ready warehouse snapshot."""

    current_by_nm_id = {int(item.nm_id): item for item in current_enabled_config}
    scope_by_date = dict(getattr(snapshot, "metadata", {}) or {}).get(
        "warehouse_nm_ids_by_date"
    )
    restricted_scope: set[int] | None = None
    if isinstance(scope_by_date, Mapping) and business_date in scope_by_date:
        raw_scope = scope_by_date.get(business_date)
        if isinstance(raw_scope, list):
            restricted_scope = {
                int(value)
                for value in raw_scope
                if str(value).strip().isdigit() and int(value) > 0
            }
    frozen: dict[int, ConfigV2Item] = {}
    for row_order, row in enumerate(_require_data_sheet(snapshot).rows, start=1):
        row_id = str(row[1] or "").strip() if len(row) > 1 else ""
        if "|" not in row_id:
            continue
        scope_token, metric_key = row_id.split("|", 1)
        if (
            not scope_token.startswith("SKU:")
            or metric_key not in set(OWN_PRODUCT_CAPITAL_METRIC_KEYS)
        ):
            continue
        try:
            nm_id = int(scope_token.split(":", 1)[1])
        except ValueError:
            continue
        if restricted_scope is not None and nm_id not in restricted_scope:
            continue
        frozen.setdefault(
            nm_id,
            current_by_nm_id.get(nm_id)
            or ConfigV2Item(
                nm_id=nm_id,
                enabled=True,
                display_name=_label_prefix(str(row[0] or "")) or str(nm_id),
                group="",
                display_order=row_order,
            ),
        )
    if restricted_scope is not None:
        return list(frozen.values())
    return list(frozen.values()) or list(current_enabled_config)


def _validate_period_request(
    *,
    as_of_date: str | None,
    date_from: str | None,
    date_to: str | None,
) -> None:
    normalized_as_of_date = str(as_of_date or "").strip()
    normalized_date_from = str(date_from or "").strip()
    normalized_date_to = str(date_to or "").strip()
    if normalized_as_of_date and (normalized_date_from or normalized_date_to):
        raise ValueError("as_of_date is mutually exclusive with date_from/date_to")
    if bool(normalized_date_from) != bool(normalized_date_to):
        raise ValueError("date_from and date_to must be provided together")
    if not normalized_date_from:
        return
    start = date.fromisoformat(normalized_date_from)
    end = date.fromisoformat(normalized_date_to)
    if end < start:
        raise ValueError("date_to must be >= date_from")


def _build_period_snapshot(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    date_from: str,
    date_to: str,
    default_visible_snapshot: SheetVitrinaV1Envelope | None,
    source_row_ids: frozenset[str] | None = None,
    output_row_ids: frozenset[str] | None = None,
    dated_cell_context=None,
) -> tuple[SheetVitrinaV1Envelope, list[_PeriodDateBinding]]:
    period_date_bindings = _resolve_period_date_bindings(
        runtime=runtime,
        date_from=date_from,
        date_to=date_to,
        default_visible_snapshot=default_visible_snapshot,
    )
    selected_dates = [binding.requested_date for binding in period_date_bindings]
    snapshots_by_as_of_date: dict[str, SheetVitrinaV1Envelope] = {}
    if default_visible_snapshot is not None:
        snapshots_by_as_of_date[default_visible_snapshot.as_of_date] = default_visible_snapshot
    for binding in period_date_bindings:
        if binding.missing:
            continue
        snapshots_by_as_of_date.setdefault(
            binding.storage_key,
            binding.covering_snapshot
            or runtime.load_sheet_vitrina_ready_snapshot_any_bundle(as_of_date=binding.snapshot_as_of_date),
        )
    materialized_bindings = [binding for binding in period_date_bindings if not binding.missing]
    from packages.application.day_publication_projection import KEY as retained_key
    retained = {}
    day_coverage = {}
    closed_costs = {}
    accounting_targets = {}
    for binding in materialized_bindings:
        source = snapshots_by_as_of_date[binding.storage_key]
        metadata = source.metadata or {}
        # A retained date can live in a new snapshot while its immutable
        # accounting presentation still belongs to the original publication.
        day = binding.requested_date
        accounting_targets[day] = metadata.get("fbs_accounting_targets", {}).get(
            day, metadata.get("ready_publication_target"))
        if binding.requested_date == binding.column_date:
            if quotes := metadata.get("daily_closed_costs", {}).get(day):
                closed_costs[day] = deepcopy(quotes)
            if calculation := (source.metadata or {}).get(retained_key, {}).get(binding.column_date):
                retained[binding.column_date] = calculation
            coverage = (source.metadata or {}).get("metric_completeness_by_date", {})
            if binding.column_date in coverage:
                day_coverage[binding.column_date] = coverage[binding.column_date]
    if not materialized_bindings and dated_cell_context is None:
        raise ValueError("web_vitrina period window has no materialized row template")
    if source_row_ids is not None and output_row_ids is not None:
        if day_coverage:
            from packages.application.metric_completeness import coverage_operands
            source_row_ids = source_row_ids | coverage_operands(day_coverage, output_row_ids)
        source_row_ids = _window_discovered_source_row_ids(
            source_row_ids, output_row_ids,
            snapshots=snapshots_by_as_of_date.values(),
        )
        source_row_ids = _window_counter_source_row_ids(
            source_row_ids, output_row_ids,
            period_date_bindings=period_date_bindings,
            snapshots_by_as_of_date=snapshots_by_as_of_date,
        )
    template_sheets = _period_template_sheets(
        snapshots_by_as_of_date=snapshots_by_as_of_date,
        materialized_bindings=materialized_bindings,
        default_visible_snapshot=default_visible_snapshot,
    )
    template_sheet = template_sheets[0]
    template_rows = (
        [list(row) for row in dated_cell_context["template_rows"]]
        if dated_cell_context is not None else
        _merge_period_template_rows(template_sheets, source_row_ids=source_row_ids)
    )
    value_maps = {
        binding.requested_date: _extract_snapshot_values_by_row_id(
            _require_data_sheet(snapshots_by_as_of_date[binding.storage_key]),
            expected_date=binding.column_date,
            source_row_ids=source_row_ids,
        )
        for binding in period_date_bindings
        if not binding.missing
    }
    combined_presentation = _merge_period_server_cell_presentation(
        period_date_bindings=period_date_bindings,
        snapshots_by_as_of_date=snapshots_by_as_of_date,
        template_rows=template_rows,
        source_row_ids=source_row_ids,
    )

    from packages.application.web_vitrina_group_blocks import accepted_source_statuses
    group_source_statuses = [status for binding in materialized_bindings
        for status in accepted_source_statuses(snapshots_by_as_of_date[binding.storage_key],
            column_date=binding.column_date, requested_date=binding.requested_date)]

    catalog_scopes = {"mode": "legacy", "mode_by_date": {}, "catalog_versions_by_date": {},
                      "working_nm_ids_by_date": {}, "unknown_assortment_nm_ids_by_date": {}, "working_metrics_by_date": {},
                      "group_membership_by_date": {}, "groups_by_date": {}, "day_scopes": {}}
    for binding in materialized_bindings:
        proof = dict(snapshots_by_as_of_date[binding.storage_key].metadata or {}).get("sku_catalog_scopes") or {}
        day = binding.requested_date
        catalog_scopes["mode_by_date"][day] = proof.get("mode", "legacy")
        if proof.get("mode") == "unified":
            catalog_scopes["mode"] = "unified"
        if proof.get("catalog_version"):
            catalog_scopes["catalog_versions_by_date"][day] = proof["catalog_version"]
            # Covering data does not establish an assortment or group on another date.
            if binding.column_date == day:
                for key in ("working_metrics_by_date", "working_nm_ids_by_date", "unknown_assortment_nm_ids_by_date", "group_membership_by_date", "groups_by_date", "day_scopes"):
                    if day in proof.get(key, {}):
                        catalog_scopes[key][day] = proof[key][day]

    combined_rows: list[list[Any]] = []
    for row in template_rows:
        row_id = str(row[1] or "").strip()
        if not row_id:
            continue
        combined_row = [row[0], row_id]
        for snapshot_date in selected_dates:
            values_by_row_id = value_maps.get(snapshot_date)
            if values_by_row_id is None:
                combined_row.append(None)
                continue
            combined_row.append(values_by_row_id.get(row_id))
        combined_rows.append(combined_row)

    return SheetVitrinaV1Envelope(
        plan_version=WEB_VITRINA_PERIOD_PLAN_VERSION,
        snapshot_id=f"{date_from}__{date_to}__web_vitrina_period_window_v1__ready",
        as_of_date=date_to,
        date_columns=selected_dates,
        temporal_slots=[
            _build_period_temporal_slot(snapshot_date)
            for snapshot_date in selected_dates
        ],
        source_temporal_policies={},
        sheets=[
            SheetVitrinaWriteTarget(
                sheet_name=WEB_VITRINA_SOURCE_SHEET_NAME,
                write_start_cell=template_sheet.write_start_cell,
                write_rect=template_sheet.write_rect,
                clear_range=template_sheet.clear_range,
                write_mode=template_sheet.write_mode,
                partial_update_allowed=template_sheet.partial_update_allowed,
                header=[template_sheet.header[0], template_sheet.header[1], *selected_dates],
                rows=combined_rows,
                row_count=len(combined_rows),
                column_count=2 + len(selected_dates),
            )
        ],
        metadata={
            "server_cell_presentation": combined_presentation,
            **({"daily_closed_costs": closed_costs} if closed_costs else {}),
            **({retained_key: retained} if retained else {}),
            **({"metric_completeness_by_date": day_coverage} if day_coverage else {}),
            "group_source_statuses": group_source_statuses,
            "sku_catalog_scopes": catalog_scopes,
            "day_sources_v1": {
                b.requested_date: deepcopy(snapshots_by_as_of_date[b.storage_key].metadata["day_sources_v1"][b.requested_date])
                for b in materialized_bindings if b.column_date == b.requested_date
                and b.requested_date in ((snapshots_by_as_of_date[b.storage_key].metadata or {}).get("day_sources_v1") or {})
            },
            "fbs_accounting_bindings": {
                binding.requested_date: dict(snapshots_by_as_of_date[binding.storage_key].metadata or {})
                    .get("fbs_accounting_bindings", {})[binding.requested_date]
                for binding in period_date_bindings
                if not binding.missing and binding.requested_date in
                    dict(snapshots_by_as_of_date[binding.storage_key].metadata or {}).get("fbs_accounting_bindings", {})
            },
            "fbs_accounting_targets": accounting_targets,
            "incident_projection_quality_by_date": _merge_period_incident_projection_quality(
                period_date_bindings=period_date_bindings,
                snapshots_by_as_of_date=snapshots_by_as_of_date,
            ),
            "warehouse_history_coverage": _merge_period_warehouse_history_coverage(
                period_date_bindings=period_date_bindings,
                snapshots_by_as_of_date=snapshots_by_as_of_date,
            ),
            "warehouse_nm_ids_by_date": {
                binding.requested_date: sorted(
                    _warehouse_nm_ids_in_snapshot(
                        snapshots_by_as_of_date[binding.storage_key]
                    )
                )
                for binding in period_date_bindings
                if not binding.missing
            },
        },
    ), period_date_bindings


def _window_source_row_ids(
    output_row_ids: frozenset[str], config: Iterable[ConfigV2Item],
) -> frozenset[str]:
    """Retain the exact raw operands needed by derived TOTAL and date cells.

    The source sheets are still read whole, but only these rows become dated
    contract rows. Aggregators continue to see every enabled SKU operand.
    """
    included = set(output_row_ids)
    if any(r.startswith("GROUP:") and r.endswith("|avg_card_rating") for r in output_row_ids):
        included.add("TOTAL|avg_card_rating")
    parsed = [row_id.split("|", 1) for row_id in output_row_ids if "|" in row_id]
    # An estimated SKU price is displayed only if this exact proxy used it.
    included.update(scope + "|proxy_profit_4_rub" for scope, metric in parsed
                    if scope.startswith("SKU:") and metric == "our_wb_unit_cost_rub")
    selected_proxy = [(scope, metric) for scope, metric in parsed if "proxy_" in metric]
    all_proxy_scopes = any(scope == "TOTAL" or scope.startswith("GROUP:")
                           for scope, _ in selected_proxy)
    selected_sku_proxy_scopes = {scope for scope, _ in selected_proxy if scope.startswith("SKU:")}
    spp_totals = {metric for _, metric in parsed if metric in cycle_spp.TOTALS}
    included.update("TOTAL|" + metric for metric in spp_totals)
    need_discount_total = any(metric == AVG_EFFECTIVE_DISCOUNT_METRIC_KEY for _, metric in parsed)
    if need_discount_total:
        included.add(f"TOTAL|{AVG_EFFECTIVE_DISCOUNT_METRIC_KEY}")
    need_position = any(metric == search_position.WEIGHTED for _, metric in parsed)
    if need_position:
        included.add("TOTAL|" + search_position.MEAN)
    need_planning = any(
        metric.startswith(("inventory_", "total_inventory_"))
        or metric in {"stock_total", "total_stock_total"}
        for _, metric in parsed
    )
    need_v4_marker = any(
        metric == PROXY_V4_TOTAL_MARGIN_PER_UNIT_RUB_METRIC_KEY and scope == "TOTAL"
        for scope, metric in selected_proxy
    )
    economics_operands = {
        "orderSum", "orderCount", "ads_sum", "our_wb_unit_cost_rub",
        "stock_total", "proxy_profit_3_rub", "proxy_profit_4_rub",
    }
    for item in config:
        if not item.enabled:
            continue
        scope = f"SKU:{item.nm_id}"
        if all_proxy_scopes or scope in selected_sku_proxy_scopes:
            included.update(f"{scope}|{metric}" for metric in economics_operands)
        if need_v4_marker:
            # This persisted marker suppresses the legacy additive TOTAL.
            included.add(f"{scope}|{PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY}")
        if need_position:
            included.update(f"{scope}|{metric}" for metric in search_position.OPERANDS)
        included.update(f"{scope}|{cycle_spp.TOTALS[metric]}" for metric in spp_totals)
        if need_discount_total:
            included.add(f"{scope}|{EFFECTIVE_DISCOUNT_METRIC_KEY}")
        if need_planning:
            included.add(f"{scope}|{COMBINED_TOTAL_ALIAS_KEY}")
    for scope in selected_sku_proxy_scopes:
        included.update(f"{scope}|{metric}" for metric in economics_operands)
    if need_planning:
        included.add(f"TOTAL|total_{COMBINED_TOTAL_ALIAS_KEY}")
    if f"TOTAL|{PROXY_V4_TOTAL_MARGIN_PER_UNIT_RUB_METRIC_KEY}" in output_row_ids:
        included.add("TOTAL|total_proxy_profit_4_rub")
    for row_id in output_row_ids:
        if "|" not in row_id:
            continue
        scope, metric = row_id.split("|", 1)
        if metric == FUNNEL_CTR_METRIC_KEY:
            numerator = (
                FUNNEL_TOTAL_OPEN_CARD_METRIC_KEY if scope == "TOTAL"
                else FUNNEL_OPEN_CARD_METRIC_KEY
            )
            denominator = (
                FUNNEL_TOTAL_VIEW_METRIC_KEY if scope == "TOTAL"
                else FUNNEL_VIEW_METRIC_KEY
            )
            included.update((f"{scope}|{numerator}", f"{scope}|{denominator}"))
    return frozenset(included)


def _window_normalized_row_ids(output_row_ids: frozenset[str]) -> frozenset[str]:
    """Only displayed rows and same-scope CTR operands become contract rows."""
    included = set(output_row_ids)
    for metric in cycle_spp.TOTALS:
        if any(r.endswith("|" + metric) for r in output_row_ids):
            included.add("TOTAL|" + metric)
    if any(r.endswith("|" + AVG_EFFECTIVE_DISCOUNT_METRIC_KEY) for r in output_row_ids):
        included.add(f"TOTAL|{AVG_EFFECTIVE_DISCOUNT_METRIC_KEY}")
    if any(r.startswith("GROUP:") and r.endswith("|avg_card_rating") for r in output_row_ids):
        included.add("TOTAL|avg_card_rating")
    if any(r.endswith("|" + search_position.WEIGHTED) for r in output_row_ids):
        included.add("TOTAL|" + search_position.MEAN)
    from packages.application.vitrina_economics import METRICS as PROXY_METRICS
    for row_id in output_row_ids:
        if "|" not in row_id:
            continue
        scope, metric = row_id.split("|", 1)
        if scope.startswith("SKU:") and metric in PROXY_METRICS:
            # Current-day Proxy may create this output row from a raw anchor;
            # keep at most this scope's two anchors, never all SKU outputs.
            included.update((f"{scope}|orderSum", f"{scope}|our_wb_unit_cost_rub"))
        if metric != FUNNEL_CTR_METRIC_KEY:
            continue
        numerator = FUNNEL_TOTAL_OPEN_CARD_METRIC_KEY if scope == "TOTAL" else FUNNEL_OPEN_CARD_METRIC_KEY
        denominator = FUNNEL_TOTAL_VIEW_METRIC_KEY if scope == "TOTAL" else FUNNEL_VIEW_METRIC_KEY
        included.update((f"{scope}|{numerator}", f"{scope}|{denominator}"))
    return frozenset(included)


def _window_discovered_source_row_ids(
    source_row_ids: frozenset[str], output_row_ids: frozenset[str], *,
    snapshots: Iterable[SheetVitrinaV1Envelope],
) -> frozenset[str]:
    """Include every dated raw SKU operand, even outside today's config."""
    parsed = [row_id.split("|", 1) for row_id in output_row_ids if "|" in row_id]
    need_proxy_total = any(scope == "TOTAL" and "proxy_" in metric for scope, metric in parsed)
    need_v4_marker = f"TOTAL|{PROXY_V4_TOTAL_MARGIN_PER_UNIT_RUB_METRIC_KEY}" in output_row_ids
    need_discount = any(metric == AVG_EFFECTIVE_DISCOUNT_METRIC_KEY for _, metric in parsed)
    need_planning = any(
        metric.startswith(("inventory_", "total_inventory_"))
        or metric in {"stock_total", "total_stock_total"}
        for _, metric in parsed
    )
    needed_metrics: set[str] = set()
    if need_proxy_total:
        needed_metrics.update({
            "orderSum", "orderCount", "ads_sum", "our_wb_unit_cost_rub",
            "stock_total", "proxy_profit_3_rub", "proxy_profit_4_rub",
        })
    if need_v4_marker:
        needed_metrics.add(PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY)
    needed_metrics.update(cycle_spp.TOTALS[key] for _, key in parsed if key in cycle_spp.TOTALS)
    if need_discount:
        needed_metrics.add(EFFECTIVE_DISCOUNT_METRIC_KEY)
    if need_planning:
        needed_metrics.add(COMBINED_TOTAL_ALIAS_KEY)
    if not needed_metrics:
        return source_row_ids
    included = set(source_row_ids)
    for snapshot in snapshots:
        for row in _require_data_sheet(snapshot).rows:
            row_id = str(row[1] or "") if len(row) > 1 else ""
            if row_id.startswith("SKU:") and row_id.split("|", 1)[-1] in needed_metrics:
                included.add(row_id)
    return frozenset(included)


def _window_counter_source_row_ids(
    source_row_ids: frozenset[str], output_row_ids: frozenset[str], *,
    period_date_bindings: list[_PeriodDateBinding],
    snapshots_by_as_of_date: Mapping[str, SheetVitrinaV1Envelope],
) -> frozenset[str]:
    """Keep compact dated SKU evidence needed by selected TOTAL/GROUP quality."""
    included = set(source_row_ids)
    aggregate_ids = [
        row_id for row_id in output_row_ids
        if row_id.startswith(("TOTAL|", "GROUP:"))
    ]
    if not aggregate_ids:
        return source_row_ids
    for binding in period_date_bindings:
        if binding.missing:
            continue
        presentation = (
            dict(snapshots_by_as_of_date[binding.storage_key].metadata or {})
            .get("server_cell_presentation") or {}
        )
        for row_id in aggregate_ids:
            cell = (presentation.get(row_id) or {}).get(binding.column_date) or {}
            if not isinstance(cell, Mapping):
                continue
            evidence = cell.get("evidence") or {}
            if not isinstance(evidence, Mapping) or not isinstance(evidence.get("applicable_scope"), list):
                evidence = cell.get("metric_scope_evidence") or {}
            if (not isinstance(evidence, Mapping)
                    or evidence.get("operand_date") != binding.column_date):
                continue
            scopes = [str(item) for item in evidence.get("applicable_scope") or []
                      if str(item).startswith("SKU:")]
            if row_id.startswith("GROUP:"):
                group = row_id.split("|", 1)[0]
                scopes = [scope for scope in scopes
                          if scope in (evidence.get("group_scopes") or {}).get(group, [])]
            for scope in scopes:
                included.update(
                    f"{scope}|{key}" for key in evidence.get("sku_metric_keys") or []
                )
    return frozenset(included)


def _window_compact_operands(
    rows: list[list[Any]], *, date_columns: list[str],
    row_updated_at_by_id: Mapping[str, str],
    server_cell_presentation: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Keep raw selected source cells without constructing dated contract rows."""
    result: dict[str, dict[str, Any]] = {}
    for raw in rows:
        if len(raw) < 2:
            continue
        row_id = str(raw[1] or "").strip()
        if not row_id or row_id in result:
            continue
        result[row_id] = {
            "label": str(raw[0] or ""),
            "values_by_date": {
                day: raw[index] if index < len(raw) else ""
                for index, day in enumerate(date_columns, start=2)
            },
            "presentation_by_date": {
                str(day): dict(cell) for day, cell in
                (server_cell_presentation.get(row_id) or {}).items()
                if isinstance(cell, Mapping)
            },
            "row_last_updated_at": str(row_updated_at_by_id.get(row_id) or ""),
        }
    return result


def _window_legacy_wb_history_present(
    operands: Mapping[str, Mapping[str, Any]], dates: list[str],
) -> bool:
    metric_keys = {COMBINED_TOTAL_ALIAS_KEY, f"total_{COMBINED_TOTAL_ALIAS_KEY}"}
    return any(
        row_id.split("|", 1)[-1] in metric_keys
        and any(item["values_by_date"].get(day) not in {None, ""} for day in dates)
        for row_id, item in operands.items()
    )


def _merge_period_incident_projection_quality(
    *,
    period_date_bindings: list[_PeriodDateBinding],
    snapshots_by_as_of_date: Mapping[str, SheetVitrinaV1Envelope],
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for binding in period_date_bindings:
        if binding.missing:
            continue
        snapshot = snapshots_by_as_of_date[binding.storage_key]
        quality_by_date = dict(getattr(snapshot, "metadata", {}) or {}).get(
            "incident_projection_quality_by_date"
        )
        if not isinstance(quality_by_date, Mapping):
            continue
        quality = quality_by_date.get(binding.column_date)
        if isinstance(quality, Mapping):
            result[binding.requested_date] = deepcopy(dict(quality))
    return result


def _incident_projection_quality_badge(
    snapshot: SheetVitrinaV1Envelope,
    *,
    refreshed_at: str,
) -> dict[str, Any]:
    quality_by_date = dict(getattr(snapshot, "metadata", {}) or {}).get(
        "incident_projection_quality_by_date"
    )
    if not isinstance(quality_by_date, Mapping):
        return {}
    provisional = {
        str(column_date): dict(quality)
        for column_date, quality in quality_by_date.items()
        if isinstance(quality, Mapping)
        and str(quality.get("state") or "") == "provisional_received_rows"
    }
    if not provisional:
        return {}
    dates = sorted(provisional)
    accepted_items = sum(
        int(quality.get("accepted_item_count") or 0)
        for quality in provisional.values()
    )
    accepted_rows = sum(
        int(quality.get("accepted_warehouse_row_count") or 0)
        for quality in provisional.values()
    )
    return {
        "active": True,
        "state": "provisional_received_rows",
        "label": "Снимок:",
        "snapshot_at": refreshed_at,
        "detail": (
            "Рассчитано по полученному снимку, полнота WB не подтверждена. "
            f"Даты: {', '.join(dates)}; обработано items: {accepted_items}; "
            f"warehouse rows: {accepted_rows}."
        ),
        "dates": dates,
        "accepted_item_count": accepted_items,
        "accepted_warehouse_row_count": accepted_rows,
    }


def _merge_period_warehouse_history_coverage(
    *,
    period_date_bindings: list[_PeriodDateBinding],
    snapshots_by_as_of_date: Mapping[str, SheetVitrinaV1Envelope],
) -> dict[str, dict[str, Any]]:
    """Carry each exact numeric warehouse version into a period envelope."""

    result: dict[str, dict[str, Any]] = {}
    for binding in period_date_bindings:
        if binding.missing:
            continue
        snapshot = snapshots_by_as_of_date[binding.storage_key]
        coverage_by_date = dict(getattr(snapshot, "metadata", {}) or {}).get(
            "warehouse_history_coverage"
        )
        if not isinstance(coverage_by_date, Mapping):
            continue
        coverage = coverage_by_date.get(binding.column_date)
        if isinstance(coverage, Mapping):
            result[binding.requested_date] = deepcopy(dict(coverage))
    return result


def _warehouse_nm_ids_in_snapshot(snapshot: SheetVitrinaV1Envelope) -> set[int]:
    """Return the warehouse SKU scope owned by one immutable source snapshot."""

    result: set[int] = set()
    for row in _require_data_sheet(snapshot).rows:
        row_id = str(row[1] or "").strip() if len(row) > 1 else ""
        if "|" not in row_id:
            continue
        scope_token, metric_key = row_id.split("|", 1)
        if (
            not scope_token.startswith("SKU:")
            or metric_key not in set(OWN_PRODUCT_CAPITAL_METRIC_KEYS)
        ):
            continue
        try:
            nm_id = int(scope_token.split(":", 1)[1])
        except ValueError:
            continue
        if nm_id > 0:
            result.add(nm_id)
    return result


def _merge_period_server_cell_presentation(
    *,
    period_date_bindings: list[_PeriodDateBinding],
    snapshots_by_as_of_date: Mapping[str, SheetVitrinaV1Envelope],
    template_rows: list[list[Any]],
    source_row_ids: frozenset[str] | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Preserve exact-date warehouse explanations in a multi-day read."""

    result: dict[str, dict[str, dict[str, Any]]] = {}
    canonical_row_ids = {
        str(row[1] or "")
        for row in template_rows
        if len(row) > 1
        and "|" in str(row[1] or "")
        and str(row[1] or "").split("|", 1)[1] in set(OWN_PRODUCT_CAPITAL_METRIC_KEYS)
    }
    for binding in period_date_bindings:
        if binding.missing:
            for row_id in canonical_row_ids:
                result.setdefault(row_id, {})[binding.requested_date] = {
                    "state": "unavailable",
                    "tone": "neutral",
                    "reason": (
                        "Исторические данные отсутствуют: exact-date ready snapshot этой "
                        "бизнес-даты не материализован. Нулевое значение не предполагается."
                    ),
                    "source": "WebCore",
                }
            continue
        snapshot = snapshots_by_as_of_date[binding.storage_key]
        raw = dict(getattr(snapshot, "metadata", {}) or {}).get(
            "server_cell_presentation"
        )
        if not isinstance(raw, Mapping):
            continue
        for row_id, by_date in raw.items():
            if source_row_ids is not None and str(row_id) not in source_row_ids:
                continue
            if not isinstance(by_date, Mapping):
                continue
            presentation = by_date.get(binding.column_date)
            if isinstance(presentation, Mapping):
                result.setdefault(str(row_id), {})[binding.requested_date] = {
                    str(key): deepcopy(value) for key, value in presentation.items()
                }
    return result


def _period_template_sheets(
    *,
    snapshots_by_as_of_date: Mapping[str, SheetVitrinaV1Envelope],
    materialized_bindings: list[_PeriodDateBinding],
    default_visible_snapshot: SheetVitrinaV1Envelope | None,
) -> list[SheetVitrinaWriteTarget]:
    preferred_snapshot_keys: list[str] = []
    if default_visible_snapshot is not None:
        preferred_snapshot_keys.append(default_visible_snapshot.as_of_date)
    preferred_snapshot_keys.extend(
        binding.storage_key
        for binding in reversed(materialized_bindings)
        if binding.snapshot_as_of_date
    )
    preferred_snapshot_keys.extend(
        binding.storage_key
        for binding in materialized_bindings
        if binding.snapshot_as_of_date
    )

    seen: set[str] = set()
    sheets: list[SheetVitrinaWriteTarget] = []
    for snapshot_key in preferred_snapshot_keys:
        if not snapshot_key or snapshot_key in seen or snapshot_key not in snapshots_by_as_of_date:
            continue
        seen.add(snapshot_key)
        sheets.append(_require_data_sheet(snapshots_by_as_of_date[snapshot_key]))
    if not sheets:
        raise ValueError("web_vitrina period window has no materialized row template")
    return sheets


def _merge_period_template_rows(
    template_sheets: list[SheetVitrinaWriteTarget],
    *, source_row_ids: frozenset[str] | None = None,
) -> list[list[Any]]:
    rows_by_id: dict[str, list[Any]] = {}
    for sheet in template_sheets:
        for row in sheet.rows:
            row_id = str(row[1] or "").strip() if len(row) > 1 else ""
            if not row_id or row_id in rows_by_id or (source_row_ids is not None and row_id not in source_row_ids):
                continue
            rows_by_id[row_id] = list(row[:2])
    return list(rows_by_id.values())


def _resolve_period_date_bindings(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    date_from: str,
    date_to: str,
    default_visible_snapshot: SheetVitrinaV1Envelope | None,
) -> list[_PeriodDateBinding]:
    start = date.fromisoformat(date_from)
    end = date.fromisoformat(date_to)
    expected_dates = [
        (start + timedelta(days=offset)).isoformat()
        for offset in range((end - start).days + 1)
    ]
    exact_ready_dates = set(
        runtime.list_sheet_vitrina_ready_snapshot_dates_any_bundle(
            date_from=date_from,
            date_to=date_to,
        )
    )
    readable_dates = set(exact_ready_dates)
    if default_visible_snapshot is not None:
        readable_dates.update(
            _merge_readable_dates(
                exact_ready_dates=[],
                default_visible_snapshot=default_visible_snapshot,
                business_week_dates=[],
                date_from=date_from,
                date_to=date_to,
                descending=False,
            )
        )
    period_date_bindings: list[_PeriodDateBinding] = []
    default_visible_date_set = (
        {str(value) for value in default_visible_snapshot.date_columns}
        if default_visible_snapshot is not None
        else set()
    )
    for requested_date in expected_dates:
        if requested_date in exact_ready_dates:
            period_date_bindings.append(
                _PeriodDateBinding(
                    requested_date=requested_date,
                    snapshot_as_of_date=requested_date,
                    column_date=requested_date,
                )
            )
            continue
        if default_visible_snapshot is not None and requested_date in default_visible_date_set:
            period_date_bindings.append(
                _PeriodDateBinding(
                    requested_date=requested_date,
                    snapshot_as_of_date=default_visible_snapshot.as_of_date,
                    column_date=requested_date,
                )
            )
            continue
        # An interrupted daily publication can leave the exact column in an
        # older two-day plan without an outer snapshot key for that date.
        try:
            covering = runtime.load_sheet_vitrina_ready_snapshot_covering_date_any_bundle(
                column_date=requested_date,
            )
        except ValueError:
            covering = None
        from packages.application.web_vitrina_management_history import has_complete_recovery
        if (covering is not None and requested_date in covering.date_columns
            and has_complete_recovery(covering.metadata, requested_date)):
            period_date_bindings.append(
                _PeriodDateBinding(
                    requested_date=requested_date,
                    snapshot_as_of_date=covering.as_of_date,
                    column_date=requested_date,
                    covering_snapshot=covering,
                )
            )
            continue
        period_date_bindings.append(
            _PeriodDateBinding(
                requested_date=requested_date,
                snapshot_as_of_date="",
                column_date=requested_date,
                missing=True,
            )
        )
    return period_date_bindings


def _extract_snapshot_values_by_row_id(
    data_sheet: SheetVitrinaWriteTarget,
    *,
    expected_date: str,
    source_row_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    try:
        column_index = data_sheet.header.index(expected_date)
    except ValueError as exc:
        raise ValueError(
            f"ready snapshot DATA_VITRINA does not contain expected date column {expected_date}"
        ) from exc
    values_by_row_id: dict[str, Any] = {}
    for row in data_sheet.rows:
        row_id = str(row[1] or "").strip() if len(row) > 1 else ""
        if not row_id or (source_row_ids is not None and row_id not in source_row_ids):
            continue
        values_by_row_id[row_id] = row[column_index] if column_index < len(row) else None
    return values_by_row_id


def _window_refresh_status_metadata(
    runtime: RegistryUploadDbBackedRuntime, *, as_of_date: str,
    current_bundle_only: bool,
) -> Any:
    """Read the exact persisted STATUS semantics without decoding DATA_VITRINA.

    The V3 chunk consumes rows only; its internal contract still carries the
    legacy status fields. Select the small STATUS sheet and header metadata
    from the already pinned ready record, using the same status reducer.
    """
    import json
    from packages.application.registry_upload_db_backed_runtime import (
        _derive_sheet_vitrina_refresh_semantic_summary,
    )
    from packages.application.web_vitrina_window_read_context import borrowed_operational_connection

    borrowed = borrowed_operational_connection(runtime.db_path)
    if borrowed is None:
        raise ValueError("window status requires a pinned operational read")
    with borrowed as conn:
        bundle_clause = (
            "AND s.bundle_version=(SELECT bundle_version FROM registry_upload_current_state WHERE slot=1)"
            if current_bundle_only else ""
        )
        row = conn.execute(
            "SELECT s.as_of_date,s.refreshed_at,"
            "json_extract(s.plan_json,'$.source_temporal_policies'),"
            "json_extract(s.plan_json,'$.temporal_slots'),"
            "(SELECT json_extract(sheet.value,'$.rows') "
            "FROM json_each(s.plan_json,'$.sheets') sheet "
            "WHERE json_extract(sheet.value,'$.sheet_name')='STATUS' LIMIT 1) "
            "FROM sheet_vitrina_v1_ready_snapshots s WHERE s.as_of_date=? "
            + bundle_clause
            + " ORDER BY s.activated_at DESC,s.refreshed_at DESC,s.bundle_version DESC LIMIT 1",
            (as_of_date,),
        ).fetchone()
    if row is None:
        raise ValueError(f"sheet_vitrina_v1 ready snapshot missing: as_of_date={as_of_date}")
    try:
        policies = json.loads(row[2] or "{}")
        slots = json.loads(row[3] or "[]")
        status_rows = json.loads(row[4]) if row[4] is not None else None
    except json.JSONDecodeError as exc:
        raise ValueError("sheet_vitrina_v1 ready status metadata is invalid") from exc
    if not isinstance(policies, dict) or not isinstance(slots, list) or (
        status_rows is not None and not isinstance(status_rows, list)
    ):
        raise ValueError("sheet_vitrina_v1 ready status metadata is invalid")
    status_plan = SimpleNamespace(
        source_temporal_policies=policies,
        sheets=(
            [SimpleNamespace(sheet_name="STATUS", rows=status_rows)]
            if status_rows is not None else []
        ),
    )
    semantic = _derive_sheet_vitrina_refresh_semantic_summary(status_plan)
    return SimpleNamespace(
        as_of_date=str(row[0]), refreshed_at=str(row[1]),
        temporal_slots=[
            SimpleNamespace(**item) for item in slots if isinstance(item, Mapping)
        ],
        semantic_status=semantic["status"], semantic_label=semantic["label"],
        semantic_tone=semantic["tone"], semantic_reason=semantic["reason"],
        source_outcomes=semantic["sources"],
    )


def _resolve_period_refreshed_at(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    period_date_bindings: list[_PeriodDateBinding],
    status_loader: Callable[..., Any] | None = None,
) -> str:
    loader = status_loader or runtime.load_sheet_vitrina_refresh_status_any_bundle
    refreshed_values = [
        loader(as_of_date=snapshot_as_of_date).refreshed_at
        for snapshot_as_of_date in sorted(
            {
                binding.snapshot_as_of_date
                for binding in period_date_bindings
                if not binding.missing and binding.snapshot_as_of_date
            }
        )
    ]
    if not refreshed_values:
        return ""
    return max(refreshed_values)


def _resolve_period_refresh_summary(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    period_date_bindings: list[_PeriodDateBinding],
    status_loader: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    loader = status_loader or runtime.load_sheet_vitrina_refresh_status_any_bundle
    statuses = [
        loader(as_of_date=snapshot_as_of_date)
        for snapshot_as_of_date in sorted(
            {
                binding.snapshot_as_of_date
                for binding in period_date_bindings
                if not binding.missing and binding.snapshot_as_of_date
            }
        )
    ]
    active_summaries = [_active_refresh_summary(item) for item in statuses]
    counts = {"success": 0, "warning": 0, "error": 0}
    for item in active_summaries:
        if item["status"] in counts:
            counts[item["status"]] += 1
    missing_count = sum(1 for binding in period_date_bindings if binding.missing)
    if any(item["status"] == "error" for item in active_summaries):
        status = "error"
        reason = (
            f"В выбранном периоде {counts['error']} snapshot с ошибками; "
            f"ещё {counts['warning']} требуют внимания."
        )
    elif any(item["status"] == "warning" for item in active_summaries) or missing_count:
        status = "warning"
        reason = f"В выбранном периоде {counts['warning']} snapshot требуют внимания; {missing_count} дат пока без ready snapshot."
    else:
        status = "success"
        reason = f"Все {len(statuses)} snapshot в выбранном периоде подтверждены без warning/error."
    label = "Успешно" if status == "success" else ("Ошибка" if status == "error" else "Внимание")
    return {
        "status": status,
        "label": label,
        "tone": status,
        "reason": reason,
        "counts": {**counts, "missing": missing_count},
    }


def _resolve_latest_load_window_status(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    now: datetime,
    status_loader: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    yesterday_closed_date = default_business_as_of_date(now)
    today_current_date = current_business_date_iso(now)
    window_label = (
        f"today_current={today_current_date}; "
        f"yesterday_closed={yesterday_closed_date}; "
        f"tz={CANONICAL_BUSINESS_TIMEZONE_NAME}"
    )
    try:
        refresh_status = (
            status_loader(as_of_date=yesterday_closed_date, current_bundle_only=True)
            if status_loader is not None else
            runtime.load_sheet_vitrina_refresh_status(as_of_date=yesterday_closed_date)
        )
    except ValueError as exc:
        return {
            "status": "warning",
            "label": "Нужно загрузить",
            "tone": "warning",
            "reason": f"Последняя загрузка для окна {window_label} ещё не materialized: {exc}",
            "refreshed_at": "",
            "snapshot_as_of_date": yesterday_closed_date,
            "today_current_date": today_current_date,
            "yesterday_closed_date": yesterday_closed_date,
            "business_timezone": CANONICAL_BUSINESS_TIMEZONE_NAME,
            "counts": {"success": 0, "warning": 1, "error": 0},
        }
    slot_today = _refresh_status_temporal_slot_date(refresh_status, "today_current") or today_current_date
    slot_yesterday = _refresh_status_temporal_slot_date(refresh_status, "yesterday_closed") or yesterday_closed_date
    active_summary = _active_refresh_summary(refresh_status)
    reason = str(active_summary["reason"] or "").strip()
    return {
        "status": str(active_summary["status"] or "warning"),
        "label": str(active_summary["label"] or ""),
        "tone": str(active_summary["tone"] or active_summary["status"] or "warning"),
        "reason": f"Последняя загрузка для окна {window_label}: {reason}" if reason else f"Последняя загрузка для окна {window_label}.",
        "refreshed_at": str(refresh_status.refreshed_at or ""),
        "snapshot_as_of_date": str(refresh_status.as_of_date or yesterday_closed_date),
        "today_current_date": slot_today,
        "yesterday_closed_date": slot_yesterday,
        "business_timezone": CANONICAL_BUSINESS_TIMEZONE_NAME,
        "counts": dict(active_summary["counts"]),
    }


def _refresh_status_temporal_slot_date(refresh_status: Any, slot_key: str) -> str:
    for slot in getattr(refresh_status, "temporal_slots", []) or []:
        if str(getattr(slot, "slot_key", "") or "") == slot_key:
            return str(getattr(slot, "column_date", "") or "")
    return ""


def _load_default_visible_snapshot(
    *,
    runtime: RegistryUploadDbBackedRuntime,
    default_as_of_date: str,
) -> SheetVitrinaV1Envelope | None:
    try:
        return runtime.load_sheet_vitrina_ready_snapshot(as_of_date=default_as_of_date)
    except ValueError:
        try:
            return runtime.load_sheet_vitrina_ready_snapshot()
        except ValueError:
            return None


def _merge_readable_dates(
    *,
    exact_ready_dates: list[str],
    default_visible_snapshot: SheetVitrinaV1Envelope | None,
    business_week_dates: list[str],
    date_from: str | None,
    date_to: str | None,
    descending: bool,
) -> list[str]:
    readable_dates = {str(item) for item in exact_ready_dates if item}
    if default_visible_snapshot is not None:
        readable_dates.update(str(item) for item in default_visible_snapshot.date_columns if item)
    readable_dates.update(str(item) for item in business_week_dates if item)
    filtered_dates = sorted(
        snapshot_date
        for snapshot_date in readable_dates
        if (not date_from or snapshot_date >= date_from)
        and (not date_to or snapshot_date <= date_to)
    )
    if descending:
        filtered_dates.reverse()
    return filtered_dates


def _default_business_period_dates(now: datetime) -> list[str]:
    today = date.fromisoformat(current_business_date_iso(now))
    return [
        (today - timedelta(days=offset)).isoformat()
        for offset in range(WEB_VITRINA_DEFAULT_PERIOD_DAYS - 1, -1, -1)
    ]


def _last_materialized_snapshot_as_of_date(bindings: list[_PeriodDateBinding]) -> str:
    values = [
        binding.snapshot_as_of_date
        for binding in bindings
        if not binding.missing and binding.snapshot_as_of_date
    ]
    return values[-1] if values else ""


def _build_period_temporal_slot(snapshot_date: str):
    from packages.contracts.sheet_vitrina_v1 import SheetVitrinaV1TemporalSlot

    return SheetVitrinaV1TemporalSlot(
        slot_key=f"period_window:{snapshot_date}",
        slot_label=snapshot_date,
        column_date=snapshot_date,
    )


def _require_data_sheet(snapshot: SheetVitrinaV1Envelope) -> SheetVitrinaWriteTarget:
    data_sheet = next((item for item in snapshot.sheets if item.sheet_name == WEB_VITRINA_SOURCE_SHEET_NAME), None)
    if data_sheet is None:
        raise ValueError(f"ready snapshot {snapshot.as_of_date} does not contain {WEB_VITRINA_SOURCE_SHEET_NAME}")
    return data_sheet


def _normalize_rows(
    rows: list[list[Any]],
    *,
    date_columns: list[str],
    config_by_nm_id: Mapping[int, ConfigV2Item],
    metrics_by_key: Mapping[str, MetricV2Item],
    row_updated_at_by_id: Mapping[str, str],
    server_cell_presentation: Mapping[str, Any] | None = None,
    row_ids: frozenset[str] | None = None,
) -> list[WebVitrinaContractRow]:
    normalized: list[WebVitrinaContractRow] = []
    for row_order, row in enumerate(rows, start=1):
        if len(row) < 2:
            continue
        row_id = str(row[1] or "").strip()
        if not row_id or "|" not in row_id or (row_ids is not None and row_id not in row_ids):
            continue
        scope_token, metric_key = row_id.split("|", 1)
        if metric_key in ARCHIVED_PUBLIC_METRIC_KEYS or metric_key in HIDDEN_BUYER_ROWS:
            continue
        metric = metrics_by_key.get(metric_key)
        scope = _parse_scope(scope_token, row_label=str(row[0] or ""), config_by_nm_id=config_by_nm_id)
        values_by_date = {
            column_date: row[index]
            for index, column_date in enumerate(date_columns, start=2)
        }
        normalized.append(
            WebVitrinaContractRow(
                row_id=row_id,
                row_order=row_order,
                scope_kind=scope.scope_kind,
                scope_key=scope.scope_key,
                scope_label=scope.scope_label,
                metric_key=metric_key,
                metric_label=metric.label_ru if metric is not None else metric_key,
                row_last_updated_at=str(row_updated_at_by_id.get(row_id) or ""),
                section=metric.section if metric is not None else "",
                group=scope.group,
                nm_id=scope.nm_id,
                format=metric.format if metric is not None else None,
                values_by_date=values_by_date,
                presentation_by_date={
                    str(column_date): dict(presentation)
                    for column_date, presentation in (
                        (server_cell_presentation or {}).get(row_id, {})
                    ).items()
                    if isinstance(presentation, Mapping)
                },
            )
        )
    return normalized


def _include_authenticated_discount_total_row(
    rows: list[WebVitrinaContractRow],
    *,
    date_columns: list[str],
    metric: MetricV2Item,
    window_operands: Mapping[str, Mapping[str, Any]] | None = None,
    discount_by_day=None,
) -> list[WebVitrinaContractRow]:
    """Expose the existing SKU facts as a mean even in pre-catalog ready snapshots."""
    result = list(rows)
    source_rows = [
        row for row in result
        if row.scope_kind == "SKU" and row.metric_key == EFFECTIVE_DISCOUNT_METRIC_KEY
    ]
    represented = {row.row_id for row in source_rows}
    compact_sources = [
        operand for row_id, operand in (window_operands or {}).items()
        if row_id.startswith("SKU:")
        and row_id.endswith("|" + EFFECTIVE_DISCOUNT_METRIC_KEY)
        and row_id not in represented
    ]
    values_by_date: dict[str, Any] = {}
    row_id = f"TOTAL|{AVG_EFFECTIVE_DISCOUNT_METRIC_KEY}"
    existing = next((row for row in result if row.row_id == row_id), None)
    presentation = dict(existing.presentation_by_date) if existing is not None else {}
    discounts = None
    for column_date in date_columns:
        if column_date in (discount_by_day or {}):
            from packages.application.web_vitrina_group_blocks import discount_operands, dated_discount_average
            if discounts is None:
                discounts = discount_operands(source_rows, window_operands)
            values_by_date[column_date], presentation[column_date] = dated_discount_average(
                discounts, discount_by_day[column_date], column_date, presentation.get(column_date, {}))
            continue
        numeric = [
            value for row in source_rows
            if (value := _numeric_value(row.values_by_date.get(column_date))) is not None
        ]
        numeric.extend(
            value for operand in compact_sources
            if (value := _numeric_value(operand["values_by_date"].get(column_date))) is not None
        )
        values_by_date[column_date] = sum(numeric) / len(numeric) if numeric else ""
    total = WebVitrinaContractRow(
        row_id=row_id,
        row_order=existing.row_order if existing is not None else len(result) + 1,
        scope_kind="TOTAL",
        scope_key="TOTAL",
        scope_label="ИТОГО",
        metric_key=AVG_EFFECTIVE_DISCOUNT_METRIC_KEY,
        metric_label=metric.label_ru,
        row_last_updated_at=max(
            [*(row.row_last_updated_at for row in source_rows if row.row_last_updated_at),
             *(str(item.get("row_last_updated_at") or "") for item in compact_sources
               if item.get("row_last_updated_at"))],
            default="",
        ),
        section=metric.section,
        group=None,
        nm_id=None,
        format=metric.format,
        values_by_date=values_by_date,
        presentation_by_date=presentation,
    )
    if existing is not None:
        result[result.index(existing)] = total
    else:
        total_indexes = [index for index, row in enumerate(result) if row.scope_kind == "TOTAL"]
        result.insert(total_indexes[-1] + 1 if total_indexes else 0, total)
    return result


def _include_proxy_v4_unit_margin_rows(
    rows: list[WebVitrinaContractRow],
    *,
    runtime: RegistryUploadDbBackedRuntime,
    date_columns: list[str],
    enabled_config: list[ConfigV2Item],
    sku_metric: MetricV2Item,
    total_metric: MetricV2Item,
    parameters_for_date: Callable[[str], ProxyV4Parameters | None],
    output_row_ids: frozenset[str] | None = None,
    window_operands: Mapping[str, Mapping[str, Any]] | None = None,
    preserve_materialized_sku_rows: bool = False,
) -> list[WebVitrinaContractRow]:
    """Complete the additive V4 unit-margin pair from exact read-side operands."""

    target_keys = {
        PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY,
        PROXY_V4_TOTAL_MARGIN_PER_UNIT_RUB_METRIC_KEY,
    }
    canonical_dates = {day for row in rows if row.metric_key in target_keys
        for day, cell in row.presentation_by_date.items()
        if cell.get("calculation_contract") == "catalog_economics_v1"
        and cell.get("source_as_of_date") == day}
    for row_id, operand in (window_operands or {}).items():
        if row_id.split("|", 1)[-1] not in target_keys:
            continue
        canonical_dates.update(
            day for day, cell in (operand.get("presentation_by_date") or {}).items()
            if cell.get("calculation_contract") == "catalog_economics_v1"
            and cell.get("source_as_of_date") == day
        )
    # A recursive legacy-only projection keeps the original compact operands.
    # Canonical evidence outside its narrowed date range must not recurse again.
    canonical_dates.intersection_update(date_columns)
    if canonical_dates:
        legacy_dates = [day for day in date_columns if day not in canonical_dates]
        if not legacy_dates:
            return rows
        projected = _include_proxy_v4_unit_margin_rows(
            [replace(row, presentation_by_date={d: c for d, c in row.presentation_by_date.items()
                     if d not in canonical_dates}) if row.metric_key in target_keys else row
             for row in rows],
            runtime=runtime, date_columns=legacy_dates, enabled_config=enabled_config,
            sku_metric=sku_metric, total_metric=total_metric, parameters_for_date=parameters_for_date,
            output_row_ids=output_row_ids, window_operands=window_operands,
            preserve_materialized_sku_rows=preserve_materialized_sku_rows)
        originals = {row.row_id: row for row in rows if row.metric_key in target_keys}
        restored = []
        for row in projected:
            original = originals.pop(row.row_id, None)
            if original is not None:
                row = replace(row, values_by_date={**row.values_by_date, **{
                    d: original.values_by_date.get(d) for d in canonical_dates}},
                    presentation_by_date={**row.presentation_by_date, **{
                    d: c for d, c in original.presentation_by_date.items() if d in canonical_dates}})
            restored.append(row)
        restored.extend(originals.values())
        return restored
    original_by_id = {row.row_id: row for row in rows}
    result = [row for row in rows if row.metric_key not in target_keys]
    source_by_scope_metric = {
        (row.scope_key, row.metric_key): row
        for row in result
    }
    def source(scope: str, metric: str) -> Any:
        return source_by_scope_metric.get((scope, metric)) or (window_operands or {}).get(f"{scope}|{metric}")

    def field(item: Any, name: str) -> Any:
        return item.get(name) if isinstance(item, Mapping) else getattr(item, name) if item is not None else None
    daily_cost_by_date: dict[str, dict[int, dict[str, Any]]] = {}
    parameters_by_date: dict[str, ProxyV4Parameters | None] = {}
    for column_date in date_columns:
        try:
            daily_cost_by_date[column_date] = runtime.load_our_wb_cost_daily_state(
                as_of_date=column_date
            )
        except Exception as exc:
            from packages.application.web_vitrina_window_read_context import (
                WindowReadContextError, active_window_read_context,
            )
            import sqlite3
            if active_window_read_context() is not None and isinstance(
                exc, (WindowReadContextError, sqlite3.Error)
            ):
                raise
            daily_cost_by_date[column_date] = {}
        try:
            parameters_by_date[column_date] = parameters_for_date(column_date)
        except Exception:
            from packages.application.web_vitrina_window_read_context import active_window_read_context
            if active_window_read_context() is not None:
                raise
            parameters_by_date[column_date] = None

    aggregate_inputs_by_date: dict[str, list[tuple[float, float]]] = {
        column_date: [] for column_date in date_columns
    }
    aggregate_invalid_by_date = {column_date: False for column_date in date_columns}
    sku_rows: list[WebVitrinaContractRow] = []
    sku_updated_at_values: list[str] = []
    for config in sorted(enabled_config, key=lambda item: item.display_order):
        scope_key = f"SKU:{config.nm_id}"
        profit_row = source(scope_key, PROXY_V4_PROFIT_RUB_METRIC_KEY)
        order_count_row = source(scope_key, "orderCount")
        order_sum_row = source(scope_key, "orderSum")
        existing = original_by_id.get(
            f"{scope_key}|{PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY}"
        )
        values_by_date: dict[str, Any] = {}
        updated_at_values = [
            value
            for value in (
                existing.row_last_updated_at if existing is not None else "",
                field(profit_row, "row_last_updated_at") or "",
                field(order_count_row, "row_last_updated_at") or "",
            )
            if value
        ]
        for column_date in date_columns:
            profit = _numeric_value(
                field(profit_row, "values_by_date").get(column_date)
                if profit_row is not None
                else None
            )
            raw_order_count = _numeric_value(
                field(order_count_row, "values_by_date").get(column_date)
                if order_count_row is not None
                else None
            )
            raw_order_sum = _numeric_value(
                field(order_sum_row, "values_by_date").get(column_date)
                if order_sum_row is not None
                else None
            )
            daily_state = daily_cost_by_date[column_date].get(int(config.nm_id), {})
            coverage = (
                daily_state.get("daily_profit_coverage")
                if isinstance(daily_state, Mapping)
                else None
            )
            state, expected_qty = _proxy_v4_unit_margin_expected_qty(
                business_date=column_date,
                raw_order_count=raw_order_count,
                coverage=coverage,
                parameters=parameters_by_date[column_date],
            )
            margin = (
                calculate_proxy_v4_margin_per_unit(
                    proxy_profit_4=profit,
                    expected_buyout_qty=expected_qty,
                )
                if state == "eligible"
                else None
            )
            values_by_date[column_date] = "" if margin is None else float(margin)
            if margin is not None and profit is not None and expected_qty is not None:
                aggregate_inputs_by_date[column_date].append((profit, expected_qty))
            elif state not in {"uncovered", "nonpositive"} and any(
                value is not None and value > 0
                for value in (raw_order_sum, raw_order_count, profit)
            ):
                aggregate_invalid_by_date[column_date] = True
            calculated_at = (
                str(daily_state.get("calculated_at") or "")
                if isinstance(daily_state, Mapping)
                else ""
            )
            if calculated_at and column_date < INVENTORY_COST_BLEND_EFFECTIVE_DATE:
                updated_at_values.append(calculated_at)

        sku_updated_at_values.extend(updated_at_values)
        if output_row_ids is not None and (
            f"{scope_key}|{PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY}" not in output_row_ids
        ):
            continue
        sku_row = (
            replace(
                existing,
                metric_label=sku_metric.label_ru,
                row_last_updated_at=max(updated_at_values, default=""),
                section=sku_metric.section,
                group=config.group,
                nm_id=config.nm_id,
                format=sku_metric.format,
                values_by_date=values_by_date,
            )
            if existing is not None
            else WebVitrinaContractRow(
                row_id=f"{scope_key}|{PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY}",
                row_order=len(result) + len(sku_rows) + 2,
                scope_kind="SKU",
                scope_key=scope_key,
                scope_label=config.display_name,
                metric_key=PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY,
                metric_label=sku_metric.label_ru,
                row_last_updated_at=max(updated_at_values, default=""),
                section=sku_metric.section,
                group=config.group,
                nm_id=config.nm_id,
                format=sku_metric.format,
                values_by_date=values_by_date,
            )
        )
        sku_rows.append(sku_row)

    total_values_by_date: dict[str, Any] = {}
    for column_date in date_columns:
        if aggregate_invalid_by_date[column_date]:
            total_values_by_date[column_date] = ""
            continue
        eligible = aggregate_inputs_by_date[column_date]
        margin = calculate_proxy_v4_margin_per_unit(
            proxy_profit_4=(sum(item[0] for item in eligible) if eligible else None),
            expected_buyout_qty=(sum(item[1] for item in eligible) if eligible else None),
        )
        total_values_by_date[column_date] = "" if margin is None else float(margin)

    total_row_id = f"TOTAL|{PROXY_V4_TOTAL_MARGIN_PER_UNIT_RUB_METRIC_KEY}"
    existing_total = original_by_id.get(total_row_id)
    total_updated_at = max(
        (value for value in sku_updated_at_values if value),
        default=(existing_total.row_last_updated_at if existing_total is not None else ""),
    )
    total_row = (
        replace(
            existing_total,
            metric_label=total_metric.label_ru,
            row_last_updated_at=total_updated_at,
            section=total_metric.section,
            format=total_metric.format,
            values_by_date=total_values_by_date,
        )
        if existing_total is not None
        else WebVitrinaContractRow(
            row_id=total_row_id,
            row_order=len(result) + 1,
            scope_kind="TOTAL",
            scope_key="TOTAL",
            scope_label="ИТОГО",
            metric_key=PROXY_V4_TOTAL_MARGIN_PER_UNIT_RUB_METRIC_KEY,
            metric_label=total_metric.label_ru,
            row_last_updated_at=total_updated_at,
            section=total_metric.section,
            group=None,
            nm_id=None,
            format=total_metric.format,
            values_by_date=total_values_by_date,
        )
    )
    _insert_metric_row_after(
        result,
        total_row,
        scope_key="TOTAL",
        metric_key=PROXY_V4_TOTAL_MARGIN_PCT_METRIC_KEY,
    )
    if preserve_materialized_sku_rows:
        # The canonical history catalog also contains inactive historical SKUs.
        # Keep their exact selected-day materialized cells; never borrow values
        # from the catalog day or recalculate them with current enabled config.
        regenerated = {row.row_id for row in sku_rows}
        sku_rows.extend(
            row for row in original_by_id.values()
            if row.scope_kind == "SKU"
            and row.metric_key == PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY
            and row.row_id not in regenerated
        )
    for sku_row in sku_rows:
        _insert_metric_row_after(
            result,
            sku_row,
            scope_key=sku_row.scope_key,
            metric_key=PROXY_V4_MARGIN_PCT_METRIC_KEY,
        )
    return result


def _proxy_v4_unit_margin_expected_qty(
    *,
    business_date: str,
    raw_order_count: float | None,
    coverage: Any,
    parameters: ProxyV4Parameters | None,
) -> tuple[str, float | None]:
    if parameters is None or raw_order_count is None:
        return "missing", None
    if business_date >= INVENTORY_COST_BLEND_EFFECTIVE_DATE:
        expected_qty = float(raw_order_count) * float(parameters.buyout_rate)
        if not math.isfinite(expected_qty) or expected_qty <= 0:
            return "nonpositive", None
        return "eligible", expected_qty
    if not isinstance(coverage, Mapping):
        return "missing", None
    sales_revenue = _numeric_value(coverage.get("sales_revenue_rub"))
    covered_revenue = _numeric_value(coverage.get("covered_sales_revenue_rub"))
    uncovered_revenue = _numeric_value(coverage.get("uncovered_sales_revenue_rub"))
    if (
        sales_revenue is not None
        and sales_revenue > 0
        and covered_revenue is not None
        and covered_revenue <= 0
        and uncovered_revenue is not None
        and uncovered_revenue > 0
    ):
        return "uncovered", None
    sales_orders = _numeric_value(coverage.get("sales_order_count"))
    covered_orders = _numeric_value(coverage.get("covered_sales_order_count"))
    covered_units = _numeric_value(coverage.get("covered_sales_units"))
    covered_cogs = _numeric_value(coverage.get("covered_sales_cogs_rub"))
    required = (
        sales_revenue,
        covered_revenue,
        sales_orders,
        covered_orders,
        covered_units,
        covered_cogs,
    )
    if any(value is None for value in required) or any(
        value <= 0 for value in required if value is not None
    ):
        return "missing", None
    order_share = min(max(float(covered_orders) / float(sales_orders), 0.0), 1.0)
    expected_qty = (
        float(raw_order_count)
        * order_share
        * float(parameters.buyout_rate)
    )
    if not math.isfinite(expected_qty) or expected_qty <= 0:
        return "nonpositive", None
    return "eligible", expected_qty


def _insert_metric_row_after(
    rows: list[WebVitrinaContractRow],
    row: WebVitrinaContractRow,
    *,
    scope_key: str,
    metric_key: str,
) -> None:
    indexes = [
        index
        for index, item in enumerate(rows)
        if item.scope_key == scope_key and item.metric_key == metric_key
    ]
    if indexes:
        rows.insert(indexes[-1] + 1, row)
        return
    scope_indexes = [
        index for index, item in enumerate(rows) if item.scope_key == scope_key
    ]
    rows.insert(scope_indexes[-1] + 1 if scope_indexes else len(rows), row)


def _label_buyout_estimates(rows, weights):
    estimates = {d: pairs for d, pairs in weights.items()
                 if pairs and all(p.get("agreement") is not None for p in pairs.values())}
    if not estimates:
        return rows
    result = []
    for row in rows:
        if row.metric_key != BUYOUT_PERCENT_METRIC_KEY:
            result.append(row)
            continue
        cells = dict(row.presentation_by_date)
        for day, pairs in estimates.items():
            if row.values_by_date.get(day) in (None, ""):
                continue
            agreement = next(iter(pairs.values()))["agreement"]
            percent = f"{agreement:.2%}".replace(".", ",")
            reason = (f"Расчётный выкуп. Совпадение известных заказов за день {percent}. "
                      f"В расчёте {len(pairs)} карточек с заказами.")
            prior = cells.get(day, {})
            if prior.get("completeness_state") in ("partial", "unknown_scope") and prior.get("quality_reason"):
                reason += " " + prior["quality_reason"]
            cells[day] = dict(prior, state="unconfirmed", tone="warning", quality_state="management_estimate",
                              quality_label="Расчётный выкуп", quality_reason=reason, reason=reason)
        result.append(replace(row, presentation_by_date=cells))
    return result


def _include_buyout_percent_rows(
    rows: list[WebVitrinaContractRow],
    *,
    runtime: RegistryUploadDbBackedRuntime,
    date_columns: list[str],
    source_snapshot_dates: list[str],
    enabled_config: list[ConfigV2Item],
    metric: MetricV2Item,
    current_business_date: date,
    output_row_ids: frozenset[str] | None = None,
    weights: dict | None = None,
) -> list[WebVitrinaContractRow]:
    """Complete SKU rows and derive the paired daily TOTAL from exact-date source truth."""

    result = [
        row
        for row in rows
        if row.metric_key != LEGACY_AVG_BUYOUT_PERCENT_METRIC_KEY
    ]
    rows_by_id = {row.row_id: row for row in result}
    metrics_by_nm_id = load_buyout_percent_snapshot_metrics(
        runtime=runtime,
        snapshot_dates=[
            snapshot_date
            for snapshot_date in source_snapshot_dates
            if buyout_snapshot_is_mature(
                snapshot_date=snapshot_date,
                today=current_business_date,
            )
        ],
        nm_ids=[item.nm_id for item in enabled_config],
        require_mature_capture=True, include_estimates=True,
    )

    total_values_by_date: dict[str, Any] = {}
    total_captured_at_values: list[str] = []
    if weights is not None:
        for nm, dated in metrics_by_nm_id.items():
            for day, observation in dated.items():
                if observation.order_count is not None:
                    weights.setdefault(day, {})[str(nm)] = dict(
                        order_count=float(observation.order_count),
                        value=float(observation.buyout_percent) if observation.buyout_percent is not None else None,
                        origin="observed", captured_at=observation.captured_at,
                        agreement=float(observation.agreement) if observation.agreement is not None else None)
    for column_date in date_columns:
        if not buyout_snapshot_is_mature(
            snapshot_date=column_date,
            today=current_business_date,
        ):
            total_values_by_date[column_date] = ""
            continue
        date_metrics = [
            by_day[column_date] for by_day in metrics_by_nm_id.values() if column_date in by_day
        ]
        aggregation = aggregate_buyout_percent(
            (
                (snapshot_metrics.buyout_percent, snapshot_metrics.order_count)
                if snapshot_metrics is not None
                else (None, None)
            )
            for snapshot_metrics in date_metrics
        )
        total_values_by_date[column_date] = (
            float(aggregation.value)
            if aggregation.value is not None
            else ""
        )
        if aggregation.value is not None:
            total_captured_at_values.extend(
                snapshot_metrics.captured_at
                for snapshot_metrics in date_metrics
                if snapshot_metrics is not None and snapshot_metrics.captured_at
            )

    total_row_id = f"TOTAL|{BUYOUT_PERCENT_METRIC_KEY}"
    existing_total = rows_by_id.get(total_row_id)
    total_row = WebVitrinaContractRow(
        row_id=total_row_id,
        row_order=(existing_total.row_order if existing_total is not None else len(result) + 1),
        scope_kind="TOTAL",
        scope_key="TOTAL",
        scope_label="ИТОГО",
        metric_key=BUYOUT_PERCENT_METRIC_KEY,
        metric_label=metric.label_ru,
        row_last_updated_at=max(
            [
                value
                for value in [
                    existing_total.row_last_updated_at if existing_total is not None else "",
                    *total_captured_at_values,
                ]
                if value
            ],
            default="",
        ),
        section=metric.section,
        group=None,
        nm_id=None,
        format=metric.format,
        values_by_date=total_values_by_date,
    )
    if existing_total is not None:
        result[result.index(existing_total)] = total_row
    else:
        total_indexes = [
            index
            for index, row in enumerate(result)
            if row.scope_kind == "TOTAL"
        ]
        result.insert(total_indexes[-1] + 1 if total_indexes else 0, total_row)
    rows_by_id[total_row_id] = total_row

    for config in sorted(enabled_config, key=lambda item: item.display_order):
        row_id = f"SKU:{config.nm_id}|{BUYOUT_PERCENT_METRIC_KEY}"
        if output_row_ids is not None and row_id not in output_row_ids:
            continue
        existing = rows_by_id.get(row_id)
        values_by_date = (
            dict(existing.values_by_date)
            if existing is not None
            else {column_date: "" for column_date in date_columns}
        )
        captured_at_values: list[str] = []
        source_values = metrics_by_nm_id.get(int(config.nm_id), {})
        for column_date in date_columns:
            # Persisted ready rows are never trusted for this metric. Immature
            # dates and mature dates without exact authoritative evidence are
            # blanked even when an old snapshot contains 0 or a non-zero value.
            values_by_date[column_date] = ""
            if not buyout_snapshot_is_mature(
                snapshot_date=column_date,
                today=current_business_date,
            ):
                continue
            snapshot_metrics = source_values.get(column_date)
            if snapshot_metrics is None or snapshot_metrics.buyout_percent is None:
                continue
            captured_at_values.append(snapshot_metrics.captured_at)
            values_by_date[column_date] = float(snapshot_metrics.buyout_percent)

        if existing is not None:
            replacement = replace(
                existing,
                values_by_date=values_by_date,
                row_last_updated_at=(
                    max(
                        [
                            value
                            for value in [
                                existing.row_last_updated_at,
                                *captured_at_values,
                            ]
                            if value
                        ],
                        default="",
                    )
                ),
            )
            result[result.index(existing)] = replacement
            rows_by_id[row_id] = replacement
            continue
        added = WebVitrinaContractRow(
            row_id=row_id,
            row_order=len(result) + 1,
            scope_kind="SKU",
            scope_key=f"SKU:{config.nm_id}",
            scope_label=config.display_name,
            metric_key=BUYOUT_PERCENT_METRIC_KEY,
            metric_label=metric.label_ru,
            row_last_updated_at=max(
                (value for value in captured_at_values if value),
                default="",
            ),
            section=metric.section,
            group=config.group,
            nm_id=config.nm_id,
            format=metric.format,
            values_by_date=values_by_date,
        )
        scope_row_indexes = [
            index
            for index, row in enumerate(result)
            if row.scope_key == added.scope_key
        ]
        if scope_row_indexes:
            result.insert(scope_row_indexes[-1] + 1, added)
        else:
            result.append(added)
        rows_by_id[row_id] = added
    return result


def _apply_funnel_operator_presentation(
    rows: list[WebVitrinaContractRow],
    *,
    date_columns: list[str],
) -> list[WebVitrinaContractRow]:
    rows_by_scope_metric: dict[tuple[str, str], WebVitrinaContractRow] = {
        (row.scope_key, row.metric_key): row
        for row in rows
    }
    inserted_ctr_row_ids: set[str] = set()
    presented: list[WebVitrinaContractRow] = []

    for row in rows:
        if _is_funnel_duplicate_view_row(row):
            continue
        if row.row_id in inserted_ctr_row_ids:
            continue

        if _is_funnel_view_row(row):
            presented.append(row)
            ctr_row = _build_funnel_ctr_row(
                row,
                rows_by_scope_metric=rows_by_scope_metric,
                date_columns=date_columns,
            )
            if ctr_row is not None:
                presented.append(ctr_row)
                inserted_ctr_row_ids.add(ctr_row.row_id)
            continue

        if _is_funnel_ctr_row(row):
            ctr_row = _build_funnel_ctr_row(
                row,
                rows_by_scope_metric=rows_by_scope_metric,
                date_columns=date_columns,
            )
            if ctr_row is not None:
                presented.append(ctr_row)
                inserted_ctr_row_ids.add(ctr_row.row_id)
            continue

        if _is_funnel_open_card_row(row):
            presented.append(replace(row, metric_label=FUNNEL_OPEN_CARD_LABEL))
            continue

        presented.append(row)

    return [
        replace(row, row_order=index)
        for index, row in enumerate(presented, start=1)
    ]


def _is_funnel_row(row: WebVitrinaContractRow) -> bool:
    return row.section == FUNNEL_SECTION_LABEL


def _is_funnel_duplicate_view_row(row: WebVitrinaContractRow) -> bool:
    return _is_funnel_row(row) and row.metric_key in FUNNEL_DUPLICATE_VIEW_METRIC_KEYS


def _is_funnel_view_row(row: WebVitrinaContractRow) -> bool:
    if not _is_funnel_row(row):
        return False
    if row.scope_kind == "TOTAL":
        return row.metric_key == FUNNEL_TOTAL_VIEW_METRIC_KEY
    return row.metric_key == FUNNEL_VIEW_METRIC_KEY


def _is_funnel_open_card_row(row: WebVitrinaContractRow) -> bool:
    if not _is_funnel_row(row):
        return False
    if row.scope_kind == "TOTAL":
        return row.metric_key == FUNNEL_TOTAL_OPEN_CARD_METRIC_KEY
    return row.metric_key == FUNNEL_OPEN_CARD_METRIC_KEY


def _is_funnel_ctr_row(row: WebVitrinaContractRow) -> bool:
    if not _is_funnel_row(row):
        return False
    if row.scope_kind == "TOTAL":
        return row.metric_key == FUNNEL_CTR_METRIC_KEY
    return row.metric_key == FUNNEL_CTR_METRIC_KEY


def _display_funnel(row, day):
    pair = row.presentation_by_date.get(day, {}).get("funnel_pair", {})
    return pair.get("display", pair.get("comparable", True))


def _build_funnel_ctr_row(
    template_row: WebVitrinaContractRow,
    *,
    rows_by_scope_metric: Mapping[tuple[str, str], WebVitrinaContractRow],
    date_columns: list[str],
) -> WebVitrinaContractRow | None:
    if template_row.scope_kind == "TOTAL":
        numerator_key = FUNNEL_TOTAL_OPEN_CARD_METRIC_KEY
        denominator_key = FUNNEL_TOTAL_VIEW_METRIC_KEY
        metric_key = FUNNEL_CTR_METRIC_KEY
    else:
        numerator_key = FUNNEL_OPEN_CARD_METRIC_KEY
        denominator_key = FUNNEL_VIEW_METRIC_KEY
        metric_key = FUNNEL_CTR_METRIC_KEY

    numerator_row = rows_by_scope_metric.get((template_row.scope_key, numerator_key))
    denominator_row = rows_by_scope_metric.get((template_row.scope_key, denominator_key))
    if numerator_row is None or denominator_row is None:
        return None

    values_by_date = {
        column_date: _funnel_ctr_value(
            numerator=numerator_row.values_by_date.get(column_date),
            denominator=denominator_row.values_by_date.get(column_date),
        ) if _display_funnel(numerator_row, column_date) else ""
        for column_date in date_columns
    }

    return WebVitrinaContractRow(
        row_id=f"{template_row.scope_key}|{metric_key}",
        row_order=template_row.row_order,
        scope_kind=template_row.scope_kind,
        scope_key=template_row.scope_key,
        scope_label=template_row.scope_label,
        metric_key=metric_key,
        metric_label=FUNNEL_CTR_LABEL,
        presentation_by_date={day: {"funnel_pair": info["funnel_pair"], "source_as_of_date": day}
                              for day, info in numerator_row.presentation_by_date.items() if "funnel_pair" in info},
        row_last_updated_at=numerator_row.row_last_updated_at or denominator_row.row_last_updated_at,
        section=FUNNEL_SECTION_LABEL,
        group=template_row.group,
        nm_id=template_row.nm_id,
        format="percent",
        values_by_date=values_by_date,
    )


def _funnel_ctr_value(*, numerator: Any, denominator: Any) -> Any:
    numerator_value = _numeric_value(numerator)
    denominator_value = _numeric_value(denominator)
    if numerator_value is None or denominator_value in (None, 0):
        return ""
    return round(float(numerator_value) / float(denominator_value), 6)


def _numeric_value(value: Any) -> float | None:
    if value in ("", None):
        return None
    if isinstance(value, bool):
        return None
    number: float
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    try:
        number = float(str(value).strip().replace(",", "."))
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _parse_scope(
    scope_token: str,
    *,
    row_label: str,
    config_by_nm_id: Mapping[int, ConfigV2Item],
) -> _ScopeDescriptor:
    if scope_token == "TOTAL":
        return _ScopeDescriptor(
            scope_kind="TOTAL",
            scope_key="TOTAL",
            scope_label="ИТОГО",
            group=None,
            nm_id=None,
        )

    if scope_token.startswith("GROUP:"):
        group_name = scope_token.split(":", 1)[1]
        return _ScopeDescriptor(
            scope_kind="GROUP",
            scope_key=scope_token,
            scope_label=group_name,
            group=group_name,
            nm_id=None,
        )

    if scope_token.startswith("SKU:"):
        raw_nm_id = scope_token.split(":", 1)[1]
        nm_id = None
        try:
            nm_id = int(raw_nm_id)
        except ValueError:
            nm_id = None
        config_item = config_by_nm_id.get(nm_id) if nm_id is not None else None
        return _ScopeDescriptor(
            scope_kind="SKU",
            scope_key=scope_token,
            scope_label=(config_item.display_name if config_item is not None else _label_prefix(row_label)),
            group=(config_item.group if config_item is not None else None),
            nm_id=nm_id,
        )

    return _ScopeDescriptor(
        scope_kind="OTHER",
        scope_key=scope_token,
        scope_label=_label_prefix(row_label),
        group=None,
        nm_id=None,
    )


def _resolve_row_updated_at_by_id(
    snapshot: SheetVitrinaV1Envelope,
    *,
    fallback_updated_at: str,
) -> dict[str, str]:
    metadata = dict(getattr(snapshot, "metadata", {}) or {})
    raw_values = metadata.get("row_last_updated_at_by_row_id")
    if isinstance(raw_values, Mapping):
        resolved = {
            str(row_id): str(updated_at)
            for row_id, updated_at in raw_values.items()
            if str(row_id) and str(updated_at)
        }
        for row_id, updated_at in _fallback_row_updated_at_by_id(
            snapshot,
            fallback_updated_at=fallback_updated_at,
        ).items():
            resolved.setdefault(row_id, updated_at)
        return resolved
    return _fallback_row_updated_at_by_id(snapshot, fallback_updated_at=fallback_updated_at)


def _fallback_row_updated_at_by_id(
    snapshot: SheetVitrinaV1Envelope,
    *,
    fallback_updated_at: str,
) -> dict[str, str]:
    row_updated_at: dict[str, str] = {}
    for sheet in snapshot.sheets:
        if sheet.sheet_name != WEB_VITRINA_SOURCE_SHEET_NAME:
            continue
        for row in sheet.rows:
            row_id = str(row[1] or "").strip() if len(row) > 1 else ""
            if row_id:
                row_updated_at[row_id] = fallback_updated_at
    return row_updated_at


def _build_schema(snapshot: SheetVitrinaV1Envelope) -> WebVitrinaContractSchema:
    temporal_slot_by_date = {
        slot.column_date: slot.slot_key
        for slot in snapshot.temporal_slots
    }
    columns = [
        WebVitrinaContractSchemaColumn(
            column_id="row_order",
            label="№",
            kind="identity",
            value_type="integer",
            sortable=True,
            filterable=False,
        ),
        WebVitrinaContractSchemaColumn(
            column_id="scope_kind",
            label="Тип",
            kind="dimension",
            value_type="string",
            sortable=True,
            filterable=True,
        ),
        WebVitrinaContractSchemaColumn(
            column_id="scope_key",
            label="Ключ объекта",
            kind="dimension",
            value_type="string",
            sortable=True,
            filterable=True,
        ),
        WebVitrinaContractSchemaColumn(
            column_id="scope_label",
            label="Объект",
            kind="dimension",
            value_type="string",
            sortable=True,
            filterable=True,
        ),
        WebVitrinaContractSchemaColumn(
            column_id="group",
            label="Группа",
            kind="dimension",
            value_type="string_or_null",
            sortable=True,
            filterable=True,
        ),
        WebVitrinaContractSchemaColumn(
            column_id="nm_id",
            label="SKU",
            kind="dimension",
            value_type="integer_or_null",
            sortable=True,
            filterable=True,
        ),
        WebVitrinaContractSchemaColumn(
            column_id="metric_key",
            label="Ключ метрики",
            kind="dimension",
            value_type="string",
            sortable=True,
            filterable=True,
        ),
        WebVitrinaContractSchemaColumn(
            column_id="metric_label",
            label="Метрика",
            kind="dimension",
            value_type="string",
            sortable=True,
            filterable=True,
        ),
        WebVitrinaContractSchemaColumn(
            column_id="section",
            label="Раздел",
            kind="dimension",
            value_type="string",
            sortable=True,
            filterable=True,
        ),
    ]
    columns.extend(
        WebVitrinaContractSchemaColumn(
            column_id=f"date:{column_date}",
            label=column_date,
            kind="temporal_value",
            value_type="number_or_blank",
            sortable=True,
            filterable=False,
            column_date=column_date,
            temporal_slot_key=temporal_slot_by_date.get(column_date),
        )
        for column_date in snapshot.date_columns
    )

    filters = [
        WebVitrinaContractSchemaFilter(
            filter_id="scope_kind",
            field="scope_kind",
            label="Тип",
            operators=["eq", "in"],
        ),
        WebVitrinaContractSchemaFilter(
            filter_id="group",
            field="group",
            label="Группа",
            operators=["eq", "in"],
        ),
        WebVitrinaContractSchemaFilter(
            filter_id="nm_id",
            field="nm_id",
            label="SKU",
            operators=["eq", "in"],
        ),
        WebVitrinaContractSchemaFilter(
            filter_id="section",
            field="section",
            label="Раздел",
            operators=["eq", "in"],
        ),
        WebVitrinaContractSchemaFilter(
            filter_id="metric_key",
            field="metric_key",
            label="Ключ метрики",
            operators=["eq", "in"],
        ),
    ]

    sorts = [
        WebVitrinaContractSchemaSort(
            sort_id="row_order",
            field="row_order",
            label="Порядок",
            directions=["asc", "desc"],
            default_direction="asc",
        ),
        WebVitrinaContractSchemaSort(
            sort_id="scope_label",
            field="scope_label",
            label="Объект",
            directions=["asc", "desc"],
        ),
        WebVitrinaContractSchemaSort(
            sort_id="metric_label",
            field="metric_label",
            label="Метрика",
            directions=["asc", "desc"],
        ),
    ]
    sorts.extend(
        WebVitrinaContractSchemaSort(
            sort_id=f"date:{column_date}",
            field=f"date:{column_date}",
            label=column_date,
            directions=["asc", "desc"],
        )
        for column_date in snapshot.date_columns
    )

    return WebVitrinaContractSchema(
        row_identity_fields=["row_id"],
        columns=columns,
        filters=filters,
        sorts=sorts,
    )


def _count_values(items: Mapping[str, str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for value in items.values():
        counts[value] = counts.get(value, 0) + 1
    return counts


def _label_prefix(value: str) -> str:
    return str(value).split(": ", 1)[0] if ": " in str(value) else str(value)


def _to_utc_timestamp(value: datetime) -> str:
    return (
        value.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
