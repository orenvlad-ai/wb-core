"""Application-слой HTTP entrypoint для registry upload и sheet_vitrina_v1 operator flow."""

from __future__ import annotations

from packages import procedure_journal as journal_log

from packages.application.sheet_vitrina_v1_card_rating import extend_metrics_with_card_rating

from copy import deepcopy
from functools import wraps

from packages.application.business_data_heavy_admission import (
    HeavyAdmissionBusy, HeavyAdmissionLease, heavy_admitted, require_heavy_owner,
)

import hashlib
import importlib
from io import BytesIO
import json
import os
import re
import sqlite3
import time
import zipfile
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
import shlex
import threading
from typing import Any, Callable, Iterable, Mapping
from uuid import uuid4

from packages.adapters.stocks_block import HttpBackedStocksSource
from packages.application.factory_order_supply import FactoryOrderSupplyBlock
from packages.application.fbs_fulfillment_order import FbsFulfillmentOrderBlock
from packages.application.ff_stock_ledger import FfStockLedgerBlock
from packages.application.ff_inventory_reconciliation import FfInventoryReconciliation
from packages.application.ff_overhead_allocation import FfOverheadAllocation
from packages.application.ff_document_workflow import (
    FfDocumentWorkflow,
    mark_ff_replay_economics,
)
from packages.application.ff_pool_surfaces import FfPoolSurface
from packages.application.ff_wb_supply_origins import FfWbSupplyOriginAssignments
from packages.application.inventory_planning_read_model import InventoryPlanningReadModel
from packages.application.stock_monitor import StockMonitorService
from packages.application.stock_monitor_jobs import StockMonitorJobs
from packages.application.wb_fbs_orders import WbFbsOrdersCollector
from packages.application.wb_fbs_warehouse_registry import WbFbsWarehouseRegistry
from packages.application.fulfillment_services import FulfillmentServicesBlock
from packages.application.our_wb_costs import OurWbCostBlock
from packages.application.own_product_capital import OwnProductCapitalBlock
from packages.application.wb_finance_weekly import block_from_env
from packages.application.wb_finance_daily import daily_block_from_env
from packages.application.partner_report import PartnerReportBlock
from packages.application.promo_live_source import PromoLiveSourceBlock
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.change_registry_writer import (
    SUPPORTED_ACCOUNT_SCOPE as CHANGE_REGISTRY_WRITER_ACCOUNT_SCOPE,
    InternalWriterRegistry,
)
from packages.application.sheet_vitrina_v1_daily_report import SheetVitrinaV1DailyReportBlock
from packages.application.sheet_vitrina_v1_feedbacks import SheetVitrinaV1FeedbacksBlock
from packages.application.sheet_vitrina_v1_feedbacks_ai import SheetVitrinaV1FeedbacksAiBlock
from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import SheetVitrinaV1FeedbacksAutoComplaintsBlock
from packages.application.sheet_vitrina_v1_feedbacks_complaints import SheetVitrinaV1FeedbacksComplaintsBlock
from packages.application.sheet_vitrina_v1_ads import SheetVitrinaV1AdsBlock
from packages.application.search_cluster_cleaner_web import CleanerWeb
from packages.application.wb_prices_management import WbPricesManagementBlock, WbPricesSafetyConfig
from packages.application.wb_spp_tester import WbSppTesterBlock
from packages.application.wb_buyer_session import WbBuyerChromeAuthController, WbBuyerSessionBlock, WbBuyerSessionRecoveryController
from packages.adapters.wb_buyer_chrome_price import WbBuyerChromePriceAdapter
from packages.application.wb_buyer_support import BuyerSupportRepository
from packages.application.wb_buyer_support_pilot import BuyerSupportPilotService
from packages.application.wb_autoanswers_runtime import (
    AutoanswersRepository,
    AutoanswersRuntimeError,
    autoanswers_operator_limits_contract,
    autoanswers_settings_revision,
)
from packages.application.wb_autoanswers_node_bridge import NodeAutoanswersBridge, NodeBoundaryError
from packages.application.sqlite_contention import SQLiteContentionExhausted, is_sqlite_contention_error
from packages.contracts.wb_autoanswers import AUTOANSWER_MODES, AUTOANSWERS_CONTRACT_VERSION
from packages.application.sku_management import SkuManagementBlock
from packages.application.sku_inventory_balance import (
    LiveWbInventoryBalanceApplyAdapter,
    SkuInventoryBalanceBlock,
)
from packages.application.wb_incident_policy import get_policy_state
from packages.application.sheet_vitrina_v1_load_bridge import (
    LEGACY_GOOGLE_SHEETS_ARCHIVE_MESSAGE,
    LegacyGoogleSheetsContourArchivedError,
    legacy_google_sheets_archive_context,
    load_sheet_vitrina_ready_snapshot_via_clasp,
)
from packages.application.sheet_vitrina_v1_plan_report import SheetVitrinaV1PlanReportBlock
from packages.application.sheet_vitrina_v1_research import SheetVitrinaV1ResearchBlock
from packages.application.sheet_vitrina_v1_auto_refresh import (
    DEFAULT_SCHEDULE_MODE as SHEET_AUTO_REFRESH_SCHEDULE_MODE,
    DEFAULT_SCHEDULE_SOURCE as SHEET_AUTO_REFRESH_SCHEDULE_SOURCE,
    DEFAULT_SYSTEMD_ONCALENDAR as SHEET_AUTO_REFRESH_TICK_ONCALENDAR,
    SheetVitrinaV1AutoRefreshSchedulesBlock,
)
from packages.application.sheet_vitrina_v1_stock_report import SheetVitrinaV1StockReportBlock
from packages.application.sheet_vitrina_v1_stock_report import list_active_sku_options
from packages.application.supplier_shipments import SupplierShipmentsBlock
from packages.application.stocks_block import StocksBlock
from packages.application.supplier_shipment_factual_correction import (
    SupplierShipmentFactualCorrectionBlock,
)
from packages.application.supplier_financial_documents import (
    SupplierFinancialDocumentsBlock,
    apply_supplier_order_document_match,
    bank_fee_statement_import_is_complete,
    parse_financial_document_pdf,
)
from packages.application.supplier_customs_breakdown import (
    DT_ANNEX_ITEMS_PARSER_VERSION,
    build_customs_breakdown_xlsx,
    reconcile_customs_accounting_package,
    validate_customs_breakdown_workbook,
)
from packages.application.supplier_expense_allocation import (
    attach_supplier_document_expense_allocations,
    project_supplier_order_expense_allocation,
)
from packages.application.cny_ledger import CnyLedgerBlock
from packages.application.change_registry_observer import (
    ChangeRegistryObserver,
    ChangeRegistryReadSurface,
    DEFAULT_ACCOUNT_SCOPE as CHANGE_REGISTRY_ACCOUNT_SCOPE,
)
from packages.application.change_registry import ChangeRegistryRepository
from packages.application.sheet_vitrina_v1_onec_stocks import (
    ONEC_INVENTORY_CAPITAL_RETURN_PCT_METRIC_KEY,
    ONEC_INVENTORY_CAPITAL_RETURN_PCT_TOTAL_METRIC_KEY,
    ONEC_PROXY_MARGIN_2_PCT_METRIC_KEY,
    ONEC_PROXY_MARGIN_2_PCT_TOTAL_METRIC_KEY,
    ONEC_PROXY_PROFIT_2_RUB_METRIC_KEY,
    ONEC_STOCKS_SOURCE_GROUP_ID,
    ONEC_STOCKS_SOURCE_KEY,
    ONEC_STOCKS_SKU_TOTAL_QTY_METRIC_KEY,
    ONEC_STOCKS_SKU_TOTAL_COST_RUB_METRIC_KEY,
    ONEC_STOCKS_STAGE_KEYS,
    ONEC_STOCKS_TOTAL_QTY_METRIC_KEY,
    ONEC_STOCKS_TOTAL_COST_RUB_METRIC_KEY,
    ONEC_STOCKS_WB_UNIT_COST_RUB_METRIC_KEY,
    ONEC_TOTAL_PROXY_PROFIT_2_RUB_METRIC_KEY,
    extend_metrics_with_onec_stock_metrics,
    onec_stage_metric_key,
    onec_stage_total_metric_key,
)
from packages.application.sheet_vitrina_v1_archived_metrics import (
    ARCHIVED_PUBLIC_METRIC_KEYS,
    RETIRED_REGIONAL_METRIC_KEYS,
    without_retired_regional_rows,
    active_refresh_summary,
    filter_archived_public_metrics,
)
from packages.application.sheet_vitrina_v1_health import (
    build_web_vitrina_health_operator_surface,
    evaluate_web_vitrina_health,
    persist_web_vitrina_health_evaluation,
)
from packages.application.sheet_vitrina_v1_our_wb_costs import (
    OUR_WB_COST_CONFIRMED_SHARE_PCT_METRIC_KEY,
    OUR_WB_PROXY_MARGIN_3_PCT_METRIC_KEY,
    OUR_WB_PROXY_MARGIN_3_PCT_TOTAL_METRIC_KEY,
    OUR_WB_PROXY_PROFIT_3_RUB_METRIC_KEY,
    OUR_WB_TOTAL_PROXY_PROFIT_3_RUB_METRIC_KEY,
    OUR_WB_UNIT_COST_RUB_METRIC_KEY,
    TOTAL_OUR_WB_COST_CONFIRMED_SHARE_PCT_METRIC_KEY,
    TOTAL_OUR_WB_UNIT_COST_RUB_METRIC_KEY,
    extend_metrics_with_our_wb_cost_metrics,
)
from packages.application.sheet_vitrina_v1_proxy_v4 import extend_metrics_with_proxy_v4
from packages.application.proxy_v4_historical_projection import (
    preserve_proxy_v4_historical_cells,
)
from packages.application.sheet_vitrina_v1_own_product_capital import (
    OWN_PRODUCT_CAPITAL_METRIC_KEYS,
    OWN_PRODUCT_CAPITAL_SOURCE_GROUP_ID,
    OWN_PRODUCT_CAPITAL_SOURCE_GROUP_LABEL_RU,
    OWN_PRODUCT_CAPITAL_SOURCE_KEY,
    extend_metrics_with_own_product_capital_metrics,
)
from packages.application.sheet_vitrina_v1_sku_actions import (
    ADVERTISING_BID_CHANGE_RUB_METRIC_KEY,
    SELLER_PRICE_CHANGE_RUB_METRIC_KEY,
    extend_metrics_with_sku_action_metrics,
)
from packages.application.sheet_vitrina_v1_weighted_seller_price import (
    WEIGHTED_SELLER_PRICE_DISCOUNTED_METRIC_KEY,
    WEIGHTED_PRICE_ROW_ID,
    ORDER_PRICE_EFFECTIVE_FROM,
    extend_metrics_with_weighted_seller_price,
    weighted_price_source,
    preserve_seller_price_history,
)
from packages.application.sheet_vitrina_v1_incident_stocks import (
    extend_metrics_with_incident_stock_metrics,
)
from packages.application.sheet_vitrina_v1_temporal_policy import (
    effective_source_temporal_policy,
    reduce_source_temporal_semantics,
    source_nonblocking_slot_reason,
    slot_counts_toward_source_status,
)
from packages.application.sheet_vitrina_v1_source_groups import (
    WEB_VITRINA_SOURCE_GROUP_ORDER,
    WEB_VITRINA_SOURCE_GROUPS,
    WEB_VITRINA_SOURCE_KEY_TO_GROUP,
)
from packages.application import sheet_vitrina_v1_cycle_spp as cycle_spp
from packages.application.sheet_vitrina_v1_authenticated_buyer import (
    SOURCE_KEY as AUTHENTICATED_BUYER_SOURCE_KEY,
    METRIC_KEYS as AUTHENTICATED_BUYER_METRIC_KEYS,
    extend_metrics_with_authenticated_buyer,
    visible_authenticated_buyer_metrics,
)
from packages.application.sheet_vitrina_v1_web_vitrina import SheetVitrinaV1WebVitrinaBlock
from packages.application.web_vitrina_gravity_table_adapter import (
    build_web_vitrina_gravity_table_adapter,
)
from packages.application.web_vitrina_page_composition import (
    build_web_vitrina_page_composition,
    build_web_vitrina_page_shell_composition,
    build_web_vitrina_page_error_composition,
    resolve_web_vitrina_default_period,
)
from packages.application.web_vitrina_view_model import build_web_vitrina_view_model
from packages.application.wb_regional_supply import WbRegionalSupplyBlock
from packages.application.wb_regional_supply_planning import WbRegionalSupplyPlanningBlock
from packages.application.wb_supplies import WbSuppliesBlock
from packages.application.warehouse_stocks import WarehouseStocksBlock
from packages.application.warehouse_functional import (
    WarehouseFunctionalBlock,
    _normalized_wb_record,
    _validated_wb_goods,
    enqueue_warehouse_targeted_recalculation,
)
from packages.application.warehouse_functional_economics_backfill import (
    carry_forward_closed_functional_economics_metadata,
)
from packages.application.warehouse_functional_lock import (
    warehouse_functional_job_lock, warehouse_functional_job_is_busy,
    require_warehouse_job_owner, WarehouseFunctionalBusyError,
)
from packages.application.wb_transit_cost_replay import (
    reconcile_completed_transit_costs,
)
from packages.application.warehouse_recovery_policy import WarehouseRecoveryRegistry
from packages.application.warehouse_functional_maintenance import warehouse_start_is_held
from packages.application.warehouse_update_journal import (
    WarehouseUpdateJournal, WarehouseRequestConflict, validate_warehouse_request,
)
from packages.application.calculation_parameters import CalculationParametersBlock
from packages.application.calculation_parameters_v4 import ProxyV4ParametersBlock
from apps.promo_campaign_archive_gc import run_promo_campaign_archive_light_gc
from packages.business_time import (
    CANONICAL_BUSINESS_TIMEZONE_NAME,
    DAILY_REFRESH_BUSINESS_HOURS,
    current_business_date_iso,
    default_business_as_of_date,
    to_business_datetime,
)
from packages.application.sheet_vitrina_v1_live_plan import (
    BLOCKED_SOURCE_METRIC_KEYS,
    CLOSURE_PENDING_STATES,
    DELIVERY_CONTRACT_VERSION,
    EXECUTION_MODE_AUTO_DAILY,
    EXECUTION_MODE_MANUAL_OPERATOR,
    EXECUTION_MODE_PERSISTED_RETRY,
    HISTORICAL_CLOSED_DAY_SOURCE_KEYS,
    SOURCE_DIAGNOSTIC_SPECS,
    SheetVitrinaV1LivePlanBlock,
    CURRENT_SNAPSHOT_ONLY_SOURCE_KEYS,
    TEMPORAL_SLOT_YESTERDAY_CLOSED,
    TEMPORAL_SLOT_TODAY_CURRENT,
)
from packages.contracts.cost_price_upload import CostPriceUploadResult
from packages.contracts.registry_upload_file_backed_service import RegistryUploadResult
from packages.contracts.sheet_vitrina_v1 import SheetVitrinaV1Envelope, SheetVitrinaWriteTarget
from packages.contracts.supplier_financial_documents import (
    FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED,
    FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED,
    FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW,
    FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED,
    FINANCIAL_DOCUMENT_PARSE_STATUS_PARSE_ERROR,
    FINANCIAL_DOCUMENT_TYPE_BANK_CONTROL_STATEMENT,
    FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT,
    FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION,
    FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION,
    FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE,
    FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE,
    FINANCIAL_DOCUMENT_TYPE_PACKING_LIST,
)
from packages.contracts.cny_ledger import (
    CNY_DOCUMENT_SOURCE_CNY_ACCOUNT,
    CNY_DOCUMENT_SOURCE_SUPPLIER_ORDER,
    CNY_DOCUMENT_STATUS_EXCLUDED,
    CNY_DOCUMENT_STATUS_POSTED,
    CNY_DOCUMENT_TYPE_BANK_FEE,
    CNY_DOCUMENT_TYPE_CONVERSION_PURCHASE,
    CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT,
)
from packages.contracts.supplier_shipments import (
    TRADE_DOCUMENT_TYPE_CONTRACT,
    TRADE_DOCUMENT_TYPE_INVOICE,
)


AUTOANSWERS_OPERATOR_LIMIT_FIELDS = frozenset(
    {
        "hourly_cap_usd",
        "daily_cap_usd",
        "monthly_cap_usd",
        "max_paid_reviews_per_hour",
        "global_paid_review_concurrency",
        "max_inflight_role_calls",
        "max_materialized_processing_jobs",
    }
)


def _autoanswers_confirmed_limits(
    settings: Any,
    requested_fields: Iterable[str],
) -> dict[str, Any]:
    return {
        field: getattr(settings, field)
        for field in sorted(set(requested_fields))
        if field in AUTOANSWERS_OPERATOR_LIMIT_FIELDS
    }


def _timestamp_as_utc(value: str) -> datetime:
    normalized = str(value or "").strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _canonical_semantic_number(value: Any) -> str:
    normalized = str(value if value is not None else "").strip().replace(" ", "").replace(",", ".")
    if not normalized:
        return ""
    try:
        decimal_value = Decimal(normalized)
    except InvalidOperation:
        return normalized
    text = format(decimal_value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _supplier_upload_preview_semantic_key(
    preview: Mapping[str, Any],
) -> tuple[str, str, str, str, str]:
    normalized = dict((preview.get("payload") or {}).get("normalized_parse") or {})
    return (
        str(normalized.get("document_type") or "").strip().lower(),
        str(
            normalized.get("document_number")
            or normalized.get("invoice_number")
            or normalized.get("declaration_number")
            or normalized.get("transfer_application_number")
            or normalized.get("document_title")
            or ""
        ).strip().lower(),
        str(
            normalized.get("operation_date")
            or normalized.get("document_date")
            or normalized.get("invoice_date")
            or normalized.get("quote_date")
            or normalized.get("declaration_date")
            or ""
        ).strip(),
        _canonical_semantic_number(
            normalized.get("cny_amount")
            or normalized.get("transfer_amount")
            or normalized.get("total_amount_rub")
            or normalized.get("total_amount")
            or normalized.get("rub_amount")
            or ""
        ),
        str(normalized.get("currency") or "").strip().upper(),
    )


OperatorLogEmitter = Callable[[str], None]
SheetLoadRunner = Callable[[SheetVitrinaV1Envelope, OperatorLogEmitter], dict[str, Any]]
PromoArtifactGcRunner = Callable[..., dict[str, Any]]
SHEET_OPERATOR_JOB_ID: ContextVar[str] = ContextVar("sheet_vitrina_v1_operator_job_id", default="")
WEB_VITRINA_METRIC_PRESENTATION_CONFIG_KEY = "metric_presentation"
WEB_VITRINA_USER_CONFIG_SCHEMA_VERSION = 2
WEB_VITRINA_METRIC_PRESENTATION_LEGACY_PAYLOAD_VERSION = 3
WEB_VITRINA_METRIC_PRESENTATION_UNIFIED_PAYLOAD_VERSION = 4
WEB_VITRINA_METRIC_PRESENTATION_PAYLOAD_VERSION = 5
WEB_VITRINA_METRIC_DISPLAY_STATUSES = {"shown", "collapsed", "hidden"}
WEB_VITRINA_SKU_METRIC_SELECTION_MODES = {"manual", "preset"}
WEB_VITRINA_SKU_METRIC_PRESET_LIMIT = 40
WEB_VITRINA_SKU_METRIC_PRESET_MEMBER_LIMIT = 500
WEB_VITRINA_SKU_METRIC_HIGHLIGHT_LIMIT = 6
WEB_VITRINA_LOGICAL_METRIC_KEY_LIMIT = 400
SHEET_VITRINA_REFRESH_ROUTE = "/v1/sheet-vitrina-v1/refresh"
SHEET_VITRINA_LOAD_ROUTE = "/v1/sheet-vitrina-v1/load"
SHEET_VITRINA_GROUP_REFRESH_ROUTE = "/v1/sheet-vitrina-v1/web-vitrina/group-refresh"
SHEET_VITRINA_BUSINESS_PROJECTION_STATUS_ROUTE = (
    "/v1/sheet-vitrina-v1/web-vitrina/business-projection/status"
)
SHEET_VITRINA_AUTO_SCHEDULES_ROUTE = "/v1/sheet-vitrina-v1/web-vitrina/auto-schedules"
SHEET_VITRINA_AUTO_SCHEDULES_RUN_NOW_ROUTE = "/v1/sheet-vitrina-v1/web-vitrina/auto-schedules/run-now"
SHEET_VITRINA_SELLER_SESSION_CHECK_ROUTE = "/v1/sheet-vitrina-v1/seller-portal-session/check"
SHEET_VITRINA_SELLER_RECOVERY_START_ROUTE = "/v1/sheet-vitrina-v1/web-vitrina/seller-portal-recovery/start"
SHEET_VITRINA_SELLER_RECOVERY_LAUNCHER_ROUTE = "/v1/sheet-vitrina-v1/seller-portal-recovery/launcher.zip"
SHEET_VITRINA_DAILY_TIMER_NAME = "wb-core-sheet-vitrina-refresh.timer"
SHEET_VITRINA_HEALTH_CANDIDATE_TRIGGER = "web_vitrina_health_candidate"
SHEET_VITRINA_DAILY_AUTO_ACTION = "server-side refresh ready snapshot for website/operator web-vitrina"
SHEET_VITRINA_ACTIVE_JOB_STALE_AFTER_SECONDS = 2 * 60 * 60
SHEET_VITRINA_DAILY_BUSINESS_TIMES = ", ".join(
    f"{hour:02d}:00" for hour in DAILY_REFRESH_BUSINESS_HOURS
)
SUPPLIER_ORDER_REQUIRED_DOCUMENT_TYPES = (
    TRADE_DOCUMENT_TYPE_INVOICE,
    TRADE_DOCUMENT_TYPE_CONTRACT,
    FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE,
    FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE,
    FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION,
    FINANCIAL_DOCUMENT_TYPE_BANK_CONTROL_STATEMENT,
    CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT,
    FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT,
    FINANCIAL_DOCUMENT_TYPE_PACKING_LIST,
)
SUPPLIER_ORDER_LOGISTICS_PACKAGE_DOCUMENT_TYPES = (
    TRADE_DOCUMENT_TYPE_CONTRACT,
    FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION,
    FINANCIAL_DOCUMENT_TYPE_BANK_CONTROL_STATEMENT,
)
SUPPLIER_ORDER_ACCOUNTING_PACKAGE_DOCUMENT_TYPES = (
    TRADE_DOCUMENT_TYPE_INVOICE,
    TRADE_DOCUMENT_TYPE_CONTRACT,
    FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION,
)
SUPPLIER_ORDER_DOCUMENT_LABELS_RU = {
    TRADE_DOCUMENT_TYPE_INVOICE: "Invoice",
    TRADE_DOCUMENT_TYPE_CONTRACT: "Контракт",
    FINANCIAL_DOCUMENT_TYPE_LOGISTICS_QUOTE: "КП логистов",
    FINANCIAL_DOCUMENT_TYPE_LOGISTICS_INVOICE: "Счёт логистов",
    FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION: "ДТ",
    FINANCIAL_DOCUMENT_TYPE_BANK_CONTROL_STATEMENT: "Ведомость банковского контроля",
    FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION: "Оплата поставщику",
    FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT: "Комиссии банка",
    "payment_fee_block": "Комиссии к оплате",
    FINANCIAL_DOCUMENT_TYPE_PACKING_LIST: "Packing list / Упаковочный лист",
    CNY_DOCUMENT_TYPE_CONVERSION_PURCHASE: "Документ конвертации RUB -> CNY",
    CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT: "Оплата поставщику",
    CNY_DOCUMENT_TYPE_BANK_FEE: "Комиссия банка CNY",
}
SHEET_VITRINA_DAILY_AUTO_DESCRIPTION = (
    f"Ежедневно в {SHEET_VITRINA_DAILY_BUSINESS_TIMES} {CANONICAL_BUSINESS_TIMEZONE_NAME}: "
    f"{SHEET_VITRINA_DAILY_AUTO_ACTION}"
)
SHEET_VITRINA_DAILY_TRIGGER_DESCRIPTION = (
    f"{SHEET_VITRINA_DAILY_TIMER_NAME} -> apps/sheet_vitrina_v1_auto_refresh_tick.py -> "
    f"POST {SHEET_VITRINA_REFRESH_ROUTE} (auto_refresh=true) for due runtime schedules"
)
SHEET_VITRINA_RETRY_RUNNER_DESCRIPTION = (
    "Persisted retry runner: дожимает due yesterday_closed для historical/date-period families "
    "и same-day today_current только для WB API current-snapshot-only families; manual refresh такие хвосты не создаёт."
)
WEB_VITRINA_ACTIVITY_TONE_RANK = {
    "error": 0,
    "warning": 1,
    "success": 2,
    "neutral": 3,
}
WEB_VITRINA_ACTIVITY_ITEM_COPY = {
    "card_rating": {"label_ru": "Рейтинг карточки", "description_ru": "Рейтинг продавца WB по магазину и распределение оценок по звёздам в группах."},
    OWN_PRODUCT_CAPITAL_SOURCE_KEY: {
        "label_ru": "WebCore",
        "description_ru": "Наш оплаченный товарный капитал по пяти физическим стадиям.",
    },
    "seller_funnel_snapshot": {
        "label_ru": "Воронка продавца",
        "description_ru": "Показы карточки, открытия и базовая конверсия за дату.",
    },
    "sales_funnel_history": {
        "label_ru": "История продаж",
        "description_ru": "Заказы, выручка и конверсия WB за период.",
    },
    "web_source_snapshot": {
        "label_ru": "Поисковая аналитика",
        "description_ru": "Просмотры, CTR, заказы и средняя позиция в поиске.",
    },
    "prices_snapshot": {
        "label_ru": "Цены и скидки",
        "description_ru": "Текущие цены продавца и скидки по SKU.",
    },
    "sf_period": {
        "label_ru": "Периодная аналитика WB",
        "description_ru": "Рейтинг карточки из воронки WB.",
    },
    "spp": {
        "label_ru": "СПП",
        "description_ru": "Скидка постоянного покупателя на выбранную дату.",
    },
    AUTHENTICATED_BUYER_SOURCE_KEY: {
        "label_ru": "Цены авторизованного покупателя",
        "description_ru": "Цены текущего авторизованного профиля. СПП с авторизацией рассчитана относительно цены продавца после скидки и цены покупателя без WB Кошелька; это не отдельный компонент скидки WB.",
    },
    "ads_bids": {
        "label_ru": "Ставки рекламы",
        "description_ru": "Ставки в поиске и рекомендациях по SKU.",
    },
    "stocks": {
        "label_ru": "Остатки по складам",
        "description_ru": "История остатков и суммарный stock по складам.",
    },
    "ads_compact": {
        "label_ru": "Рекламная статистика",
        "description_ru": "Просмотры, клики, заказы и расход по рекламе.",
    },
    "fin_report_daily": {
        "label_ru": "Финансовый отчёт",
        "description_ru": "Выкупы, доставка, комиссии и хранение за дату.",
    },
    "cost_price": {
        "label_ru": "Себестоимость",
        "description_ru": "Себестоимость из текущего загруженного bundle.",
    },
    "promo_by_price": {
        "label_ru": "Промо и акции",
        "description_ru": "Промо-показатели из browser-collected promo source.",
    },
    "sku_action_events": {
        "label_ru": "Изменения SKU",
        "description_ru": "Подтверждённые операторские изменения цены и ставки.",
    },
}
WEB_VITRINA_SOURCE_METRIC_KEYS = {
    "card_rating": ("avg_card_rating",),
    "seller_funnel_snapshot": (
        "total_view_count",
        "view_count",
        "ctr",
    ),
    "sales_funnel_history": (
        "total_open_card_count", "open_card_count", "total_orderCount",
        "total_orderSum",
        "total_openCount",
        "avg_addToCartConversion",
        "total_cartCount",
        "avg_cartToOrderConversion",
        "total_addToWishlistCount",
        "avg_buyoutPercent",
        "orderCount",
        "orderSum",
        "openCount",
        "addToCartConversion",
        "cartCount",
        "cartToOrderConversion",
        "addToWishlistCount",
        "buyoutPercent",
    ),
    "web_source_snapshot": (
        "total_views_current",
        "avg_ctr_current",
        "total_orders_current",
        "avg_position_avg",
        "views_current",
        "ctr_current",
        "orders_current",
        "position_avg",
    ),
    "prices_snapshot": (
        "avg_price_seller_discounted",
        WEIGHTED_SELLER_PRICE_DISCOUNTED_METRIC_KEY,
        "price_seller_discounted",
        "price_seller",
    ),
    "sf_period": (
        "card_rating",
    ),
    "spp": (
        "avg_spp",
        "spp",
    ),
    AUTHENTICATED_BUYER_SOURCE_KEY: (*AUTHENTICATED_BUYER_METRIC_KEYS, *cycle_spp.KEYS),
    "sku_action_events": (
        SELLER_PRICE_CHANGE_RUB_METRIC_KEY,
        ADVERTISING_BID_CHANGE_RUB_METRIC_KEY,
    ),
    "ads_bids": (
        "avg_ads_bid_search",
        "ads_bid_search",
        "ads_bid_recommendations",
    ),
    "stocks": (
        "total_stock_total",
        "stock_total",
        TOTAL_OUR_WB_UNIT_COST_RUB_METRIC_KEY,
        TOTAL_OUR_WB_COST_CONFIRMED_SHARE_PCT_METRIC_KEY,
        "total_proxy_profit_4_rub", "proxy_margin_4_pct_total", "proxy_margin_per_unit_rub_total",
        OUR_WB_UNIT_COST_RUB_METRIC_KEY,
        OUR_WB_COST_CONFIRMED_SHARE_PCT_METRIC_KEY,
        "proxy_profit_4_rub", "proxy_margin_4_pct", "proxy_margin_per_unit_rub",
    ),
    OWN_PRODUCT_CAPITAL_SOURCE_KEY: OWN_PRODUCT_CAPITAL_METRIC_KEYS,
    "ads_compact": (
        "ads_drr_total",
        "ads_drr_attributed_total",
        "avg_ads_cpc",
        "avg_ads_ctr",
        "avg_ads_cr",
        "total_ads_views",
        "total_ads_clicks",
        "total_ads_atbs",
        "total_ads_orders",
        "total_ads_sum",
        "total_ads_sum_price",
        "ads_drr",
        "ads_drr_attributed",
        "ads_cpc",
        "ads_ctr",
        "ads_cr",
        "ads_views",
        "ads_clicks",
        "ads_atbs",
        "ads_orders",
        "ads_sum",
        "ads_sum_price",
    ),
    "fin_report_daily": (
        "total_fin_buyout_rub",
        "total_fin_delivery_rub",
        "total_fin_commission_wb_portal",
        "total_fin_acquiring_fee",
        "total_fin_loyalty_rub",
        "fin_storage_fee_total",
        "fin_buyout_rub",
        "fin_delivery_rub",
        "fin_commission_wb_portal",
        "fin_acquiring_fee",
        "fin_loyalty_rub",
    ),
    "cost_price": (
        "avg_cost_price_rub",
        "cost_price_rub",
        "proxy_margin_pct_total",
        "total_proxy_profit_rub",
        "proxy_margin_pct",
        "proxy_profit_rub",
    ),
    "promo_by_price": (
        "total_promo_participation",
        "total_promo_count_by_price",
        "avg_promo_entry_price_best",
        "promo_participation",
        "promo_count_by_price",
        "promo_entry_price_best",
    ),
}
WEB_VITRINA_OTHER_SOURCES_DERIVED_METRIC_KEYS = (
    "proxy_margin_pct_total",
    "total_proxy_profit_rub",
    "proxy_margin_pct",
    "proxy_profit_rub",
)


def _heavy_http_method(method):
    """Selected canonical calls acquire before their scans/domain locks/effects."""
    @wraps(method)
    def admitted(self, *args, **kwargs):
        if method.__name__ in {'_run_sheet_auto_update', '_run_sheet_scheduled_auto_update',
                '_run_sheet_refresh', '_run_sheet_source_group_refresh',
                'run_sheet_temporal_closure_retry_cycle', 'handle_warehouse_manual_sync_request'}:
            from packages.application.business_data_cycle_dispatch import legacy_refusal
            managed = legacy_refusal(self.runtime.runtime_dir)
            if managed is not None:
                return managed
        with heavy_admitted(self.runtime.runtime_dir, operation='http_refresh'):
            return method(self, *args, **kwargs)
    return admitted


def _run_heavy_worker(lease, target, *args):
    """Transfer a real lease to its sole worker; no request token grants entry."""
    try:
        with lease.entered():
            return target(*args)
    finally:
        lease.close()


class SellerPortalRecoveryController:
    """Thin wrapper around the repo-owned seller relogin tool."""

    def __init__(
        self,
        *,
        config_factory: Callable[[], Any] | None = None,
        start_runner: Callable[[Any, bool], dict[str, Any]] | None = None,
        status_reader: Callable[..., dict[str, Any]] | None = None,
        stop_runner: Callable[[Any], dict[str, Any]] | None = None,
        launcher_builder: Callable[[Any, str, str], tuple[bytes, str]] | None = None,
    ) -> None:
        self._config_factory = config_factory
        self._start_runner = start_runner
        self._status_reader = status_reader
        self._stop_runner = stop_runner
        self._launcher_builder = launcher_builder

    def _tool(self) -> Any:
        return importlib.import_module("apps.seller_portal_relogin_session")

    def _config(self) -> Any:
        if self._config_factory is not None:
            return self._config_factory()
        tool = self._tool()
        return tool.load_relogin_session_config_from_env()

    def read_status(
        self,
        *,
        launcher_download_path: str,
        run_id: str | None = None,
        with_probe: bool = True,
    ) -> dict[str, Any]:
        config = self._config()
        raw = (
            self._status_reader(config, False, requested_run_id=run_id)
            if self._status_reader is not None
            else self._tool().read_session_status(config, with_probe=False, requested_run_id=run_id)
        )
        running = bool(raw.get("running"))
        if with_probe and not running:
            raw = (
                self._status_reader(config, True, requested_run_id=run_id)
                if self._status_reader is not None
                else self._tool().read_session_status(config, with_probe=True, requested_run_id=run_id)
            )
        return _build_seller_portal_recovery_payload(
            raw,
            config=config,
            launcher_download_path=launcher_download_path,
        )

    def start(
        self,
        *,
        replace: bool,
        launcher_download_path: str,
        viewer_owner: str = "",
        viewer_expires_at: int | None = None,
        request_id: str = "",
    ) -> dict[str, Any]:
        config = self._config()
        raw = (
            self._start_runner(config, replace)
            if self._start_runner is not None
            else self._tool().start_relogin_session(
                config, replace=replace, viewer_owner=viewer_owner, viewer_expires_at=viewer_expires_at,
                request_id=request_id,
            )
        )
        return _build_seller_portal_recovery_payload(
            raw,
            config=config,
            launcher_download_path=launcher_download_path,
        )

    def cancel_request(
        self, *, launcher_download_path: str, request_id: str, viewer_owner: str,
    ) -> dict[str, Any]:
        config = self._config()
        raw = self._tool().request_login_cancel(config, request_id=request_id, viewer_owner=viewer_owner)
        return _build_seller_portal_recovery_payload(
            raw, config=config, launcher_download_path=launcher_download_path,
        )

    def stop(
        self,
        *,
        launcher_download_path: str,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        config = self._config()
        raw = dict(
            (
            self._stop_runner(config)
            if self._stop_runner is not None
            else self._tool().stop_relogin_session(config, requested_run_id=run_id)
            )
            or {}
        )
        return _build_seller_portal_recovery_payload(
            raw,
            config=config,
            launcher_download_path=launcher_download_path,
        )

    def finish(self, *, launcher_download_path: str, run_id: str) -> dict[str, Any]:
        config = self._config()
        raw = self._tool().request_login_finish(config, requested_run_id=run_id)
        return _build_seller_portal_recovery_payload(
            raw, config=config, launcher_download_path=launcher_download_path,
        )

    def check_session(
        self,
        *,
        launcher_download_path: str,
    ) -> dict[str, Any]:
        config = self._config()
        try:
            raw = (
                self._status_reader(config, True)
                if self._status_reader is not None
                else self._tool().read_session_status(config, with_probe=True)
            )
        except Exception as exc:  # pragma: no cover - defensive live probe boundary
            raw = {
                "status": "probe_error",
                "message": str(exc),
                "current_storage_probe": {
                    "ok": False,
                    "status": "seller_portal_session_probe_error",
                    "message": str(exc),
                },
            }
        return _build_seller_portal_session_check_payload(
            raw,
            config=config,
            launcher_download_path=launcher_download_path,
        )

    def build_launcher_archive(
        self,
        *,
        public_status_url: str,
        public_operator_url: str,
    ) -> tuple[bytes, str]:
        config = self._config()
        if self._launcher_builder is not None:
            return self._launcher_builder(config, public_status_url, public_operator_url)
        return self._tool().build_macos_launcher_archive(
            config,
            public_status_url=public_status_url,
            public_operator_url=public_operator_url,
        )


class _EntrypointMaintenanceSchedules:
    """In-process adapter for the audited control plane; avoids self-HTTP deadlocks."""

    def __init__(self, entrypoint: "RegistryUploadHttpEntrypoint") -> None:
        self.entrypoint = entrypoint

    def read_all(self) -> dict[str, dict[str, Any]]:
        return {
            "web_vitrina": self.entrypoint._raw_web_vitrina_auto_schedules(),
            "feedback_complaints": (
                self.entrypoint.handle_sheet_feedbacks_auto_complaints_schedules_request()
            ),
            "spp_status": self.entrypoint.handle_sheet_prices_spp_test_status_request(),
        }

    def disable_all(
        self,
        current: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        # The master hold owns execution through timers/lifecycles.  Runtime
        # schedule JSON remains the authoritative feature intent.
        return self.read_all()

    def restore_selected(
        self,
        baseline: Mapping[str, Mapping[str, Any]],
        *,
        desired: Mapping[str, bool],
    ) -> dict[str, dict[str, Any]]:
        # Resume reads feature-owned desired state; it never rewrites it.
        return self.read_all()

    def restore_legacy_hold(
        self,
        baseline: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        """Restore exact feature schedules rewritten by a policy-v1 hold."""

        web = dict(baseline.get("web_vitrina") or {})
        self.entrypoint.handle_sheet_web_vitrina_auto_schedules_save_request(
            {
                "schedule_policy": dict(web.get("schedule_policy") or {}),
                "schedules": [
                    dict(item)
                    for item in (
                        web.get("schedules")
                        or web.get("effective_schedules")
                        or []
                    )
                    if isinstance(item, Mapping)
                ],
            }
        )
        feedback = dict(baseline.get("feedback_complaints") or {})
        self.entrypoint.handle_sheet_feedbacks_auto_complaints_schedules_save_request(
            {
                "schedules": [
                    dict(item)
                    for item in feedback.get("schedules", [])
                    if isinstance(item, Mapping)
                ]
            }
        )
        return self.read_all()


def _confirmed_auto_updates_update_payload(
    readback: Mapping[str, Any],
    *,
    action: str,
    desired: bool,
    expected_revision: int,
    process_key: str = "",
) -> dict[str, Any]:
    """Return a success payload only for a persisted and runtime-confirmed change."""

    payload = dict(readback)
    revision = int(payload.get("revision") or 0)
    master_desired = bool(payload.get("master_desired"))
    processes = [
        dict(item)
        for item in payload.get("processes", [])
        if isinstance(item, Mapping)
    ]
    selected = next(
        (
            item
            for item in processes
            if str(item.get("process_key") or "") == str(process_key)
        ),
        None,
    )
    if action == "set_master":
        persisted = master_desired == bool(desired)
    else:
        persisted = (
            selected is not None
            and isinstance(selected.get("desired"), bool)
            and bool(selected.get("desired")) == bool(desired)
        )
    if master_desired:
        pending_processes = [
            str(item.get("process_key") or "")
            for item in processes
            if item.get("desired") is True
            and item.get("actual") is False
            and str(item.get("lifecycle_state") or "") == "starting"
            and str(item.get("drift_status") or "") == "matched"
        ]
        runtime_confirmed = not pending_processes and (
            not payload.get("unknown_processes")
            and not payload.get("drift_processes")
            and all(
                isinstance(item.get("desired"), bool)
                and bool(item.get("actual")) == bool(item.get("desired"))
                for item in processes
            )
        )
        lifecycle_readback_confirmed = (
            not payload.get("unknown_processes")
            and not payload.get("drift_processes")
            and all(
                isinstance(item.get("desired"), bool)
                and (
                    bool(item.get("actual")) == bool(item.get("desired"))
                    or str(item.get("process_key") or "") in pending_processes
                )
                for item in processes
            )
        )
    else:
        pending_processes = []
        runtime_confirmed = all(not bool(item.get("actual")) for item in processes)
        lifecycle_readback_confirmed = runtime_confirmed
    revision_advanced = revision > int(expected_revision)
    if not persisted or not lifecycle_readback_confirmed or not revision_advanced:
        raise RuntimeError(
            "auto-updates mutation readback not confirmed: "
            f"persisted={persisted}, lifecycle_readback_confirmed="
            f"{lifecycle_readback_confirmed}, "
            f"revision_advanced={revision_advanced}"
        )
    payload["mutation"] = {
        "status": "pending" if pending_processes else "confirmed",
        "action": action,
        "desired": bool(desired),
        "process_key": str(process_key),
        "expected_revision": int(expected_revision),
        "persisted": True,
        "runtime_readback_confirmed": bool(runtime_confirmed),
        "lifecycle_readback_confirmed": True,
        "pending_processes": pending_processes,
        "confirmed_revision": revision,
        "policy_fingerprint": str(payload.get("policy_fingerprint") or ""),
        "readback_captured_at": str(payload.get("captured_at") or ""),
    }
    return payload


class SheetVitrinaHealthRecoveryConflict(RuntimeError):
    def __init__(
        self,
        reason: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = str(reason)
        self.details = dict(details or {})

    def payload(self) -> dict[str, Any]:
        return {
            "status": "conflict",
            "reason": self.reason,
            "message": str(self),
            "reload_required": True,
            **self.details,
        }


class RegistryUploadHttpEntrypoint:
    """Тонкий entrypoint: ingest/update current truth, heavy refresh и cheap read готового snapshot."""

    def __init__(
        self,
        runtime_dir: Path,
        runtime: RegistryUploadDbBackedRuntime | None = None,
        activated_at_factory: Callable[[], str] | None = None,
        refreshed_at_factory: Callable[[], str] | None = None,
        now_factory: Callable[[], datetime] | None = None,
        sheet_load_runner: SheetLoadRunner | None = None,
        seller_portal_recovery_controller: SellerPortalRecoveryController | None = None,
        feedbacks_block: SheetVitrinaV1FeedbacksBlock | None = None,
        feedbacks_ai_block: SheetVitrinaV1FeedbacksAiBlock | None = None,
        feedbacks_complaints_block: SheetVitrinaV1FeedbacksComplaintsBlock | None = None,
        feedbacks_auto_complaints_block: SheetVitrinaV1FeedbacksAutoComplaintsBlock | None = None,
        autoanswers_repository: AutoanswersRepository | None = None,
        buyer_support_pilot: BuyerSupportPilotService | None = None,
        autoanswers_lifecycle: Any | None = None,
        autoanswers_node_bridge: NodeAutoanswersBridge | None = None,
        ads_block: SheetVitrinaV1AdsBlock | None = None,
        cleaner_web: CleanerWeb | None = None,
        prices_block: WbPricesManagementBlock | None = None,
        spp_tester_block: WbSppTesterBlock | None = None,
        buyer_session_block: WbBuyerSessionBlock | None = None,
        buyer_session_recovery_controller: WbBuyerSessionRecoveryController | WbBuyerChromeAuthController | None = None,
        sku_management_block: SkuManagementBlock | None = None,
        sku_inventory_balance_block: SkuInventoryBalanceBlock | None = None,
        change_registry_read_surface: ChangeRegistryReadSurface | None = None,
        change_registry_observer_factory: Callable[[], ChangeRegistryObserver] | None = None,
        promo_artifact_gc_runner: PromoArtifactGcRunner | None = None,
        day_publication_inputs: Callable | None = None,
        day_publication_recovery=None,
    ) -> None:
        self.runtime = runtime or RegistryUploadDbBackedRuntime(runtime_dir=runtime_dir)
        self.cleaner_web = cleaner_web if cleaner_web is not None else CleanerWeb.from_env(self.runtime.runtime_dir)
        self.activated_at_factory = activated_at_factory or _default_activated_at_factory
        self.refreshed_at_factory = refreshed_at_factory or _default_activated_at_factory
        self.now_factory = now_factory or _default_now_factory
        from packages.application.day_publication_inputs import DayPublicationInputs
        self.day_publication_inputs = (DayPublicationInputs(self.runtime, self.now_factory)
            if day_publication_inputs is None else day_publication_inputs)
        self.day_publication_recovery = day_publication_recovery
        registry_seller_id = str(
            os.environ.get("SELLER_PORTAL_CANONICAL_SUPPLIER_ID") or ""
        ).strip()
        registry_scope = os.environ.get(
            "CHANGE_REGISTRY_ACCOUNT_SCOPE", CHANGE_REGISTRY_ACCOUNT_SCOPE
        ).strip()
        if (
            registry_scope != CHANGE_REGISTRY_ACCOUNT_SCOPE
            or registry_scope != CHANGE_REGISTRY_WRITER_ACCOUNT_SCOPE
        ):
            raise ValueError(
                "CHANGE_REGISTRY_ACCOUNT_SCOPE differs from the repo-owned fixed scope"
            )
        if (
            not registry_seller_id
            and self.runtime.runtime_dir.resolve()
            == Path("/opt/wb-core-runtime/state").resolve()
        ):
            raise RuntimeError(
                "SELLER_PORTAL_CANONICAL_SUPPLIER_ID is required for internal writer registry binding"
            )
        writer_registry = (
            InternalWriterRegistry(
                runtime_dir=self.runtime.runtime_dir,
                seller_id=registry_seller_id,
                account_scope=registry_scope,
                timestamp_factory=self.activated_at_factory,
            )
            if registry_seller_id
            else None
        )
        self.promo_artifact_gc_runner = promo_artifact_gc_runner or run_promo_campaign_archive_light_gc
        self._sheet_cycle_lock = threading.RLock()
        self._health_recovery_lock = threading.RLock()
        from packages.application.sheet_vitrina_v1_cycle_sources import DayProtectedLivePlan
        self.sheet_plan_block = DayProtectedLivePlan(
            runtime=self.runtime,
            promo_live_source_block=PromoLiveSourceBlock(runtime_dir=self.runtime.runtime_dir),
        )
        self.daily_report_block = SheetVitrinaV1DailyReportBlock(
            runtime=self.runtime,
            now_factory=self.now_factory,
        )
        self.stock_report_block = SheetVitrinaV1StockReportBlock(
            runtime=self.runtime,
            now_factory=self.now_factory,
        )
        self.plan_report_block = SheetVitrinaV1PlanReportBlock(
            runtime=self.runtime,
            now_factory=self.now_factory,
        )
        self.wb_finance_weekly_block = block_from_env(self.runtime.runtime_dir)
        self.wb_finance_weekly_block.ensure_schema()
        self.wb_finance_daily_block = daily_block_from_env(self.runtime.runtime_dir)
        self.wb_finance_daily_block.ensure_schema()
        self.partner_report_block = PartnerReportBlock(
            self.runtime.runtime_dir,
            seller_id=self.wb_finance_weekly_block.seller_id,
            now_factory=self.now_factory,
        )
        self.partner_report_block.ensure_schema()
        self.web_vitrina_block = SheetVitrinaV1WebVitrinaBlock(
            runtime=self.runtime,
            now_factory=self.now_factory,
        )
        self.sheet_auto_refresh_schedules_block = SheetVitrinaV1AutoRefreshSchedulesBlock(
            runtime_dir=self.runtime.runtime_dir,
            now_factory=self.now_factory,
        )
        self.research_block = SheetVitrinaV1ResearchBlock(
            runtime=self.runtime,
            web_vitrina_block=self.web_vitrina_block,
            now_factory=self.now_factory,
        )
        self.feedbacks_block = feedbacks_block or SheetVitrinaV1FeedbacksBlock(now_factory=self.now_factory)
        self.autoanswers_repository = autoanswers_repository or AutoanswersRepository(
            runtime_dir=self.runtime.runtime_dir,
            now_factory=self.now_factory,
        )
        self.buyer_support_repository = BuyerSupportRepository(self.runtime.runtime_dir)
        self.buyer_support_pilot = buyer_support_pilot or BuyerSupportPilotService(
            self.runtime.runtime_dir, observation_repository=self.buyer_support_repository)
        self.autoanswers_lifecycle = autoanswers_lifecycle
        self.autoanswers_node_bridge = autoanswers_node_bridge or NodeAutoanswersBridge()
        self.feedbacks_ai_block = feedbacks_ai_block or SheetVitrinaV1FeedbacksAiBlock(
            runtime_dir=self.runtime.runtime_dir,
            now_factory=self.now_factory,
        )
        self.feedbacks_complaints_block = feedbacks_complaints_block or SheetVitrinaV1FeedbacksComplaintsBlock(
            runtime_dir=self.runtime.runtime_dir,
            now_factory=self.now_factory,
        )
        self.feedbacks_auto_complaints_block = feedbacks_auto_complaints_block or SheetVitrinaV1FeedbacksAutoComplaintsBlock(
            runtime_dir=self.runtime.runtime_dir,
            feedbacks_block=self.feedbacks_block,
            feedbacks_ai_block=self.feedbacks_ai_block,
            complaints_block=self.feedbacks_complaints_block,
            now_factory=self.now_factory,
        )
        from packages.application.feedback_complaints_dispatch import bind_entrypoint as bind_complaints_dispatch
        bind_complaints_dispatch(self)
        self.ads_block = ads_block or SheetVitrinaV1AdsBlock(
            runtime=self.runtime,
            runtime_dir=self.runtime.runtime_dir,
            now_factory=self.now_factory,
            timestamp_factory=self.activated_at_factory,
            writer_registry=writer_registry,
            registry_source_surface="ads_bid_change",
        )
        self.prices_block = prices_block or WbPricesManagementBlock(
            runtime=self.runtime,
            runtime_dir=self.runtime.runtime_dir,
            now_factory=self.now_factory,
            timestamp_factory=self.activated_at_factory,
            writer_registry=writer_registry,
            registry_source_surface="prices_upload",
        )
        self.buyer_session_block = (
            buyer_session_block
            or (getattr(spp_tester_block, "buyer_source", None) if spp_tester_block is not None else None)
            or WbBuyerSessionBlock()
        )
        # The visible two-price reader is an isolated source. Numeric SPP jobs
        # retain their existing buyer source until identity and context match.
        self.buyer_price_block = (
            self.buyer_session_block if buyer_session_block is not None
            else WbBuyerSessionBlock(adapter=WbBuyerChromePriceAdapter(runtime_dir=self.runtime.runtime_dir))
        )
        self.spp_tester_block = spp_tester_block or WbSppTesterBlock(
            runtime=self.runtime,
            runtime_dir=self.runtime.runtime_dir,
            buyer_source=self.buyer_session_block,
            now_factory=self.now_factory,
            timestamp_factory=self.activated_at_factory,
            writer_registry=writer_registry,
        )
        self.sheet_load_runner = sheet_load_runner or load_sheet_vitrina_ready_snapshot_via_clasp
        self.operator_jobs = SheetVitrinaV1OperatorJobStore(timestamp_factory=self.activated_at_factory, runtime_dir=self.runtime.runtime_dir)
        self.warehouse_update_journal = WarehouseUpdateJournal(
            db_path=self.runtime.db_path,
            runtime_dir=self.runtime.runtime_dir,
            timestamp_factory=self.activated_at_factory,
        )
        self.seller_portal_recovery = seller_portal_recovery_controller or SellerPortalRecoveryController()
        self.buyer_session_recovery = buyer_session_recovery_controller or WbBuyerChromeAuthController()
        self.factory_order_supply_block = FactoryOrderSupplyBlock(
            runtime=self.runtime,
            now_factory=self.now_factory,
            timestamp_factory=self.activated_at_factory,
        )
        self.fbs_fulfillment_order_block = FbsFulfillmentOrderBlock(
            runtime=self.runtime,
            now_factory=self.now_factory,
            timestamp_factory=self.activated_at_factory,
        )
        self.wb_regional_supply_block = WbRegionalSupplyBlock(
            runtime=self.runtime,
            now_factory=self.now_factory,
            timestamp_factory=self.activated_at_factory,
        )
        self.supplier_shipments_block = SupplierShipmentsBlock(
            runtime=self.runtime,
            timestamp_factory=self.activated_at_factory,
        )
        self.supplier_shipment_factual_correction_block = SupplierShipmentFactualCorrectionBlock(
            runtime=self.runtime,
            timestamp_factory=self.activated_at_factory,
        )
        self.supplier_financial_documents_block = SupplierFinancialDocumentsBlock(
            runtime=self.runtime,
            timestamp_factory=self.activated_at_factory,
        )
        self._supplier_confirmation_lock = threading.RLock()
        self.cny_ledger_block = CnyLedgerBlock(
            runtime=self.runtime,
            timestamp_factory=self.activated_at_factory,
        )
        self.wb_supplies_block = WbSuppliesBlock(
            runtime=self.runtime,
            timestamp_factory=self.activated_at_factory,
        )
        self.fulfillment_services_block = FulfillmentServicesBlock(
            runtime=self.runtime,
            timestamp_factory=self.activated_at_factory,
        )
        self.ff_stock_ledger_block = FfStockLedgerBlock(
            runtime=self.runtime,
            timestamp_factory=self.activated_at_factory,
        )
        self.ff_inventory_reconciliation = FfInventoryReconciliation(
            runtime=self.runtime,
            timestamp_factory=self.activated_at_factory,
        )
        self.ff_overhead_allocation = FfOverheadAllocation(
            runtime=self.runtime,
            timestamp_factory=self.activated_at_factory,
        )
        self.ff_document_workflow = FfDocumentWorkflow(
            runtime=self.runtime,
            inventory=self.ff_inventory_reconciliation,
            overhead=self.ff_overhead_allocation,
            timestamp_factory=self.activated_at_factory,
        )
        self.ff_pool_surface = FfPoolSurface(
            db_path=self.runtime.db_path,
            runtime_dir=self.runtime.runtime_dir,
            timestamp_factory=self.activated_at_factory,
        )
        self.ff_wb_supply_origins = FfWbSupplyOriginAssignments(
            db_path=self.runtime.db_path,
            timestamp_factory=self.activated_at_factory,
        )
        self.wb_fbs_orders = WbFbsOrdersCollector(
            db_path=self.runtime.db_path,
            timestamp_factory=self.activated_at_factory,
        )
        self.wb_fbs_warehouse_registry = WbFbsWarehouseRegistry(
            db_path=self.runtime.db_path, runtime_dir=self.runtime.runtime_dir,
            timestamp_factory=self.activated_at_factory,
            writer_enabled=lambda: bool(
                (
                    self.ff_pool_surface.capabilities(aggregate_revision="").get(
                        "feature"
                    )
                    or {}
                ).get("writer_effective")
            ),
        )
        self.inventory_planning = InventoryPlanningReadModel(db_path=self.runtime.db_path)
        self.stock_monitor = StockMonitorService(runtime=self.runtime, now_factory=self.now_factory)
        self.stock_monitor_jobs = StockMonitorJobs(service=self.stock_monitor, operator_jobs=self.operator_jobs)
        self.warehouse_stocks_block = WarehouseStocksBlock(
            runtime=self.runtime,
            stocks_block=self.factory_order_supply_block.stocks_block,
            ff_stock_ledger_block=self.ff_stock_ledger_block,
            now_factory=self.now_factory,
            timestamp_factory=self.activated_at_factory,
        )
        self.warehouse_functional_block = WarehouseFunctionalBlock(
            runtime=self.runtime,
            stocks_block=StocksBlock(HttpBackedStocksSource(reuse_ttl_seconds=0.0)),
            now_factory=self.now_factory,
            timestamp_factory=self.activated_at_factory,
        )
        from packages.application.management_tax import initialize as initialize_tax
        initialize_tax(self.runtime)
        self.calculation_parameters_block = CalculationParametersBlock(runtime=self.runtime)
        self.proxy_v4_parameters_block = ProxyV4ParametersBlock(
            runtime=self.runtime,
            now_factory=self.now_factory,
        )
        self.our_wb_cost_block = OurWbCostBlock(
            runtime=self.runtime,
            timestamp_factory=self.activated_at_factory,
        )
        self.wb_supplies_block.transit_cost_reconciliation_callback = (
            self._reconcile_completed_transit_costs
        )
        self.own_product_capital_block = OwnProductCapitalBlock(
            runtime=self.runtime,
            timestamp_factory=self.activated_at_factory,
        )
        self.wb_supplies_block.fulfillment_overlay_provider = (
            self.fulfillment_services_block.approved_overlay_by_supply
        )
        self.wb_regional_supply_planning_block = WbRegionalSupplyPlanningBlock(
            runtime=self.runtime,
            source=self.wb_supplies_block.source,
            now_factory=self.now_factory,
            timestamp_factory=self.activated_at_factory,
        )
        self.factory_order_supply_block.wb_supply_district_mapping_provider = (
            self.wb_supplies_block.current_warehouse_district_mapping
        )
        self.wb_regional_supply_block.wb_supply_district_mapping_provider = (
            self.wb_supplies_block.current_warehouse_district_mapping
        )
        sku_prices_block = WbPricesManagementBlock(
            runtime=self.runtime,
            runtime_dir=self.runtime.runtime_dir,
            source=self.prices_block.source,
            now_factory=self.now_factory,
            timestamp_factory=self.activated_at_factory,
            safety_config=WbPricesSafetyConfig(
                write_enabled=True,
                preview_ttl_seconds=self.prices_block.safety.preview_ttl_seconds,
            ),
            writer_registry=writer_registry,
            registry_source_surface="sku_management_price",
        )
        sku_ads_block = SheetVitrinaV1AdsBlock(
            runtime=self.runtime,
            runtime_dir=self.runtime.runtime_dir,
            source=self.ads_block.source,
            now_factory=self.now_factory,
            timestamp_factory=self.activated_at_factory,
            cache_ttl_seconds=self.ads_block.cache_ttl_seconds,
            safety_config=replace(self.ads_block.safety, write_enabled=True),
            writer_registry=writer_registry,
            registry_source_surface="sku_management_bid",
        )
        self.sku_management_block = sku_management_block or SkuManagementBlock(
            runtime=self.runtime,
            runtime_dir=self.runtime.runtime_dir,
            prices_block=sku_prices_block,
            ads_block=sku_ads_block,
            stocks_block=self.factory_order_supply_block.stocks_block,
            sales_history=self.factory_order_supply_block.sales_history,
            now_factory=self.now_factory,
            timestamp_factory=self.activated_at_factory,
        )
        self.sku_inventory_balance_block = (
            sku_inventory_balance_block
            or SkuInventoryBalanceBlock(
                runtime=self.runtime,
                sku_management_block=self.sku_management_block,
                now_factory=self.now_factory,
                timestamp_factory=self.activated_at_factory,
                apply_adapter=(
                    LiveWbInventoryBalanceApplyAdapter(
                        sku_management_block=self.sku_management_block
                    )
                    if writer_registry is not None and registry_seller_id
                    else None
                ),
                manual_pending_registry=(
                    ChangeRegistryRepository(self.runtime.runtime_dir)
                    if registry_seller_id
                    else None
                ),
                writer_registry=writer_registry,
                seller_id=registry_seller_id,
                account_scope=registry_scope,
            )
        )
        self.change_registry_enabled = os.environ.get(
            "CHANGE_REGISTRY_OBSERVER_ENABLED", ""
        ).strip().casefold() in {"1", "true", "yes", "on"}
        self.change_registry_read_surface = change_registry_read_surface
        self.change_registry_observer_factory = change_registry_observer_factory
        if self.change_registry_read_surface is None and registry_seller_id:
            self.change_registry_read_surface = ChangeRegistryReadSurface(
                self.runtime.runtime_dir,
                seller_id=registry_seller_id,
                account_scope=registry_scope,
            )
        if self.change_registry_observer_factory is None and registry_seller_id:
            self.change_registry_observer_factory = lambda: ChangeRegistryObserver(
                self.runtime.runtime_dir,
                seller_id=registry_seller_id,
                account_scope=registry_scope,
            )

        self.operator_jobs.resume_warehouse_pending(
            runtime_dir=self.runtime.runtime_dir, journal=self.warehouse_update_journal,
            runner=self._run_warehouse_manual_sync_job,
        )

    def handle_bundle_payload(self, payload: Mapping[str, Any], *, actor: str | None = None) -> RegistryUploadResult:
        return self.runtime.ingest_bundle(
            payload,
            activated_at=self.activated_at_factory(),
            operator_actor=actor,
        )

    def handle_wb_finance_weekly_request(self) -> dict[str, Any]:
        from packages.application.report_read_sources import request_reader
        return request_reader(self.wb_finance_weekly_block).build_payload()

    def handle_wb_finance_daily_request(self) -> dict[str, Any]:
        from packages.application.report_read_sources import request_reader
        return request_reader(self.wb_finance_daily_block).build_daily_payload(report_read=True)

    def handle_partner_report_options_request(self) -> dict[str, Any]:
        from packages.application.report_read_sources import request_reader
        return request_reader(self.partner_report_block).options()

    def handle_partner_report_settings_save_request(
        self, payload: Mapping[str, Any], *, actor: str, operation_id: str | None = None
    ) -> dict[str, Any]:
        return self.partner_report_block.save_settings(payload, actor=actor, operation_id=operation_id)

    def handle_partner_report_preview_request(
        self, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self.partner_report_block.preview(payload)

    def handle_partner_report_preview_workbook_request(
        self,
        payload: Mapping[str, Any],
    ) -> tuple[bytes, str, dict[str, Any]]:
        return self.partner_report_block.build_preview_workbook(
            payload,
            expected_source_digest=str(payload.get("expected_source_digest") or ""),
        )

    def handle_cost_price_payload(self, payload: Mapping[str, Any], *, actor: str | None = None) -> CostPriceUploadResult:
        return self.runtime.ingest_cost_price_payload(
            payload,
            activated_at=self.activated_at_factory(),
            operator_actor=actor,
        )

    def handle_sheet_plan_request(self, as_of_date: str | None = None) -> dict[str, Any]:
        plan = self.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=as_of_date)
        return asdict(without_retired_regional_rows(plan))

    def handle_sheet_status_request(self, as_of_date: str | None = None) -> dict[str, Any]:
        refresh_status = self.runtime.load_sheet_vitrina_refresh_status(as_of_date=as_of_date)
        payload = asdict(refresh_status)
        active_summary = active_refresh_summary(refresh_status)
        payload["transport_status"] = payload["status"]
        payload["technical_status"] = payload["status"]
        payload["technical_status_label"] = (
            "Успешно" if payload["status"] == "success" else "Ошибка"
        )
        payload["technical_status_tone"] = (
            "success" if payload["status"] == "success" else "error"
        )
        payload["technical_status_reason"] = (
            "Сохранённый снимок прочитан"
            if payload["status"] == "success"
            else "Сохранённый снимок не прочитан"
        )
        payload["technical_semantic_status"] = payload["semantic_status"]
        payload["technical_semantic_label"] = payload["semantic_label"]
        payload["technical_semantic_tone"] = payload["semantic_tone"]
        payload["technical_semantic_reason"] = payload["semantic_reason"]
        payload["technical_source_outcome_counts"] = dict(payload["source_outcome_counts"])
        payload["technical_source_outcomes"] = list(payload["source_outcomes"])
        payload["semantic_status"] = active_summary["status"]
        payload["semantic_label"] = active_summary["label"]
        payload["semantic_tone"] = active_summary["tone"]
        payload["semantic_reason"] = active_summary["reason"]
        payload["source_outcome_counts"] = dict(active_summary["counts"])
        payload["source_outcomes"] = list(active_summary["outcomes"])
        payload["status"] = active_summary["status"]
        payload["status_label"] = active_summary["label"]
        payload["status_reason"] = active_summary["reason"]
        payload["server_context"] = self.build_sheet_server_context()
        payload["manual_context"] = self.build_sheet_manual_context()
        payload["load_context"] = self.build_sheet_load_context()
        return payload

    def handle_sheet_daily_report_request(self) -> dict[str, Any]:
        return self.daily_report_block.build()

    def handle_sheet_stock_report_request(
        self,
        as_of_date: str | None = None,
        sales_avg_period_days: int | str | None = None,
    ) -> dict[str, Any]:
        return self.stock_report_block.build(
            as_of_date=as_of_date,
            sales_avg_period_days=sales_avg_period_days,
        )

    def handle_sheet_plan_report_request(
        self,
        *,
        period: str,
        plan_drr_pct: float,
        h1_buyout_plan_rub: float | None = None,
        h2_buyout_plan_rub: float | None = None,
        q1_buyout_plan_rub: float | None = None,
        q2_buyout_plan_rub: float | None = None,
        q3_buyout_plan_rub: float | None = None,
        q4_buyout_plan_rub: float | None = None,
        as_of_date: str | None = None,
        use_contract_start_date: bool = False,
        contract_start_date: str | None = None,
        annual_plan_evenly_distributed: bool = False,
    ) -> dict[str, Any]:
        return self.plan_report_block.build(
            period=period,
            plan_drr_pct=plan_drr_pct,
            h1_buyout_plan_rub=h1_buyout_plan_rub,
            h2_buyout_plan_rub=h2_buyout_plan_rub,
            q1_buyout_plan_rub=q1_buyout_plan_rub,
            q2_buyout_plan_rub=q2_buyout_plan_rub,
            q3_buyout_plan_rub=q3_buyout_plan_rub,
            q4_buyout_plan_rub=q4_buyout_plan_rub,
            as_of_date=as_of_date,
            use_contract_start_date=use_contract_start_date,
            contract_start_date=contract_start_date,
            annual_plan_evenly_distributed=annual_plan_evenly_distributed,
        )

    def handle_sheet_plan_report_baseline_template_request(self) -> tuple[bytes, str]:
        return self.plan_report_block.build_baseline_template()

    def handle_sheet_plan_report_baseline_status_request(self) -> dict[str, Any]:
        return self.plan_report_block.build_baseline_status()

    def handle_sheet_plan_report_baseline_upload_request(
        self,
        workbook_bytes: bytes,
        *,
        uploaded_filename: str | None = None,
        uploaded_content_type: str | None = None,
        operation_id: str | None = None,
        actor: str = "system",
    ) -> dict[str, Any]:
        return self.plan_report_block.upload_baseline(
            workbook_bytes,
            uploaded_filename=uploaded_filename,
            uploaded_content_type=uploaded_content_type,
            operation_id=operation_id,
            actor=actor,
        )

    def handle_sheet_web_vitrina_request(
        self,
        *,
        page_route: str,
        read_route: str,
        as_of_date: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        return _web_vitrina_contract_response_payload(
            asdict(
                self.web_vitrina_block.build(
                    page_route=page_route,
                    read_route=read_route,
                    as_of_date=as_of_date,
                    date_from=date_from,
                    date_to=date_to,
                )
            )
        )

    def handle_sheet_web_vitrina_business_projection_status_request(
        self,
    ) -> dict[str, Any]:
        from packages.application.warehouse_business_projection import (
            load_warehouse_business_projection_status,
        )

        return load_warehouse_business_projection_status(self.runtime)

    def handle_sheet_web_vitrina_page_composition_request(
        self,
        *,
        page_route: str,
        read_route: str,
        operator_route: str,
        job_path: str = "/v1/sheet-vitrina-v1/job",
        as_of_date: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        include_source_status: bool = False,
        include_table_data: bool = False,
        table_format: str = "legacy",
        shell_format: str = "legacy",
    ) -> dict[str, Any]:
        return build_web_vitrina_page_read(
            runtime=self.runtime, web_vitrina_block=self.web_vitrina_block,
            now_factory=self.now_factory,
            health_surface_factory=self.handle_sheet_web_vitrina_health_request,
            activity_surface_factory=self._build_web_vitrina_activity_surface,
            page_route=page_route, read_route=read_route, operator_route=operator_route,
            job_path=job_path, as_of_date=as_of_date, date_from=date_from, date_to=date_to,
            include_source_status=include_source_status, include_table_data=include_table_data,
            table_format=table_format, shell_format=shell_format,
        )

    def handle_sheet_research_sku_group_comparison_options_request(
        self,
        *,
        page_route: str,
        read_route: str,
    ) -> dict[str, Any]:
        return self.research_block.build_sku_group_comparison_options(
            page_route=page_route,
            read_route=read_route,
        )

    def handle_sheet_research_sku_group_comparison_calculate_request(
        self,
        payload: Mapping[str, Any],
        *,
        page_route: str,
        read_route: str,
    ) -> dict[str, Any]:
        return self.research_block.calculate_sku_group_comparison(
            payload,
            page_route=page_route,
            read_route=read_route,
        )

    def handle_sheet_research_promotions_calculate_request(
        self,
        payload: Mapping[str, Any],
        *,
        page_route: str,
        read_route: str,
    ) -> dict[str, Any]:
        return self.research_block.calculate_promotions(
            payload,
            page_route=page_route,
            read_route=read_route,
        )

    def handle_sheet_feedbacks_request(
        self,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        stars: list[int] | None = None,
        is_answered: str = "all",
    ) -> dict[str, Any]:
        return self.feedbacks_block.build(
            date_from=date_from,
            date_to=date_to,
            stars=stars,
            is_answered=is_answered,
        )

    def handle_sheet_feedbacks_local_request(
        self,
        *,
        page: int = 1,
        page_size: int = 50,
        filters: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = self.autoanswers_repository.list_feedbacks(
            page=page,
            page_size=page_size,
            filters=filters,
        )
        return {
            "contract_name": "sheet_vitrina_v1_feedbacks_local",
            "contract_version": AUTOANSWERS_CONTRACT_VERSION,
            **payload,
        }

    def handle_sheet_feedbacks_detail_request(self, feedback_id: str) -> dict[str, Any]:
        payload = self.autoanswers_repository.public_feedback(feedback_id)
        if payload is None:
            raise KeyError("feedback_not_found")
        return {
            "contract_name": "sheet_vitrina_v1_feedback_detail",
            "contract_version": AUTOANSWERS_CONTRACT_VERSION,
            "feedback": payload,
        }

    def _autoanswers_master_suspension(
        self,
        *,
        require_confirmed: bool,
    ) -> tuple[bool, dict[str, Any]]:
        from apps.business_data_maintenance import POLICY_FILENAME

        path = self.runtime.runtime_dir / POLICY_FILENAME
        if not path.is_file():
            if require_confirmed:
                raise AutoanswersRuntimeError(
                    "global auto-updates owner policy is not confirmed",
                    code="master_policy_unconfirmed",
                )
            return True, {"confirmed": False, "revision": 0}
        try:
            policy = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            if require_confirmed:
                raise AutoanswersRuntimeError(
                    "global auto-updates owner policy cannot be read",
                    code="master_policy_unconfirmed",
                ) from exc
            return True, {"confirmed": False, "revision": 0, "error": str(exc)}
        if not isinstance(policy, Mapping) or "master_desired" not in policy:
            if require_confirmed:
                raise AutoanswersRuntimeError(
                    "global auto-updates owner policy is incomplete",
                    code="master_policy_unconfirmed",
                )
            return True, {"confirmed": False, "revision": 0}
        return not bool(policy.get("master_desired")), {
            "confirmed": True,
            "revision": int(policy.get("revision") or 0),
            "master_desired": bool(policy.get("master_desired")),
        }

    def _autoanswers_lifecycle_controller(self) -> Any:
        if self.autoanswers_lifecycle is None:
            from packages.application.wb_autoanswers_lifecycle import (
                AutoanswersLifecycle,
            )

            self.autoanswers_lifecycle = AutoanswersLifecycle(
                runtime_dir=self.runtime.runtime_dir,
                repository=self.autoanswers_repository,
                now_factory=self.now_factory,
            )
        return self.autoanswers_lifecycle

    def _autoanswers_lifecycle_readback(self, *, _status_observation=None) -> dict[str, Any]:
        suspended, master = self._autoanswers_master_suspension(
            require_confirmed=False
        )
        try:
            controller = self._autoanswers_lifecycle_controller()
            status_kwargs: dict[str, Any] = {"suspended_by_master": suspended}
            if _status_observation is not None:
                from packages.application.wb_autoanswers_lifecycle import AutoanswersLifecycle
                # Injected/foreign controllers retain their existing status API
                # and source ownership. Only this native owner's HTTP read may
                # reuse observations from the identical repository instance.
                if type(controller) is AutoanswersLifecycle and controller.repository is self.autoanswers_repository:
                    status_kwargs["_observation"] = _status_observation
            readback = dict(
                controller.status(**status_kwargs)
            )
        except Exception as exc:
            return {
                "process_key": "autoanswers",
                "control_owner": "feature",
                "control_location": "Отзывы → Отзывы",
                "control_capability": "monitor",
                "desired_source": "autoanswers_feature_settings",
                "actual": False,
                "lifecycle_state": "unconfirmed",
                "drift_status": "unknown",
                "suspended_by_master": suspended,
                "last_error": str(exc),
                "component_states": {},
                "components": {},
                "master_policy": master,
            }
        readback["master_policy"] = master
        if not bool(master.get("confirmed")):
            readback.update(
                {
                    "actual": False,
                    "lifecycle_state": "unconfirmed",
                    "drift_status": "unknown",
                    "last_error": "global auto-updates owner policy is not confirmed",
                }
            )
        return readback

    def handle_sheet_feedbacks_autoanswers_settings_request(self) -> dict[str, Any]:
        settings = self.autoanswers_repository.settings()
        result = {
            "contract_name": "sheet_vitrina_v1_feedback_autoanswers_settings",
            "contract_version": AUTOANSWERS_CONTRACT_VERSION,
            "settings": asdict(settings),
            "settings_revision": autoanswers_settings_revision(settings),
            "limits_contract": autoanswers_operator_limits_contract(),
            "budget": self.autoanswers_repository.budget_status(),
            "selector_state": settings.mode if settings.master_enabled else "off",
            "runtime": self.autoanswers_repository.operational_status(),
            "reconciliation": self.autoanswers_repository.reconciliation_status(),
        }
        from packages.application.wb_autoanswers_lifecycle import AutoanswersStatusObservation
        result["lifecycle"] = self._autoanswers_lifecycle_readback(
            _status_observation=AutoanswersStatusObservation(
                settings=settings, operational=result["runtime"], budget=result["budget"],
                reconciliation=result["reconciliation"],
            )
        )
        return result

    def handle_sheet_feedbacks_autoanswers_settings_update_request(
        self, payload: Mapping[str, Any], *, actor_id: str
    ) -> dict[str, Any]:
        from packages.application import operator_autoanswers_settings as operator
        operator_command=operator.command(payload,actor=actor_id,
            account=str(getattr(self.change_registry_read_surface,'seller_id','') or ''),
            account_scope=str(getattr(self.change_registry_read_surface,'account_scope','') or ''))
        retained=operator.read(self,operator_command)
        if retained is not None:
            return {'acceptance':retained,'mutation_status':'source_saved','replayed':True}
        current = self.autoanswers_repository.settings()
        requested_limit_fields = AUTOANSWERS_OPERATOR_LIMIT_FIELDS.intersection(
            payload.keys()
        )
        limit_only_update = bool(requested_limit_fields) and not any(
            key in payload
            for key in (
                "selector_state",
                "master_enabled",
                "mode",
                "warning_ratio",
            )
        )
        if isinstance(payload.get("expected_policy_epoch"), bool):
            raise ValueError("Ожидаемый policy epoch должен быть целым числом")
        try:
            expected_policy_epoch = int(payload.get("expected_policy_epoch"))
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "Ожидаемый policy epoch должен быть целым числом"
            ) from exc
        if operator_command is None and expected_policy_epoch != int(current.policy_epoch):
            raise AutoanswersRuntimeError(
                "Настройки Autoanswers уже изменились. Обновите данные и повторите сохранение.",
                code="policy_epoch_stale",
            )
        if requested_limit_fields:
            for field in requested_limit_fields:
                if payload.get(field) is None or isinstance(payload.get(field), bool):
                    raise ValueError(
                        "Все редактируемые лимиты должны быть заполнены числами"
                    )
            expected_settings_revision = str(
                payload.get("expected_settings_revision") or ""
            ).strip()
            if not expected_settings_revision:
                raise ValueError(
                    "Не удалось подтвердить версию настроек. Обновите данные и повторите сохранение."
                )
            if operator_command is None and expected_settings_revision != autoanswers_settings_revision(
                current
            ):
                raise AutoanswersRuntimeError(
                    "Лимиты Autoanswers уже изменились. Обновите данные и повторите сохранение.",
                    code="settings_revision_stale",
                )
        # OFF always saves with native epoch CAS even if ON/lifecycle readback
        # is uncertain. Stop reconciliation remains a separate native result.
        explicit_off=payload.get('selector_state')=='off' or payload.get('master_enabled') is False
        suspended_by_master, master_policy = self._autoanswers_master_suspension(
            require_confirmed=not explicit_off
        )
        selector_state = str(payload.get("selector_state") or "").strip()
        reconciliation: Mapping[str, Any] | None = None
        operator_outcome={}
        if selector_state:
            if selector_state != "off" and selector_state not in AUTOANSWER_MODES:
                raise ValueError("unsupported autoanswers selector state")
            if selector_state in {"draft_only", "auto_safe", "auto_all"}:
                if requested_limit_fields:
                    raise ValueError(
                        "Сначала сохраните глобальные лимиты отдельно, затем примените автоматический режим"
                    )
                transition = self.autoanswers_repository.apply_mode_transition(
                    selector_state,
                    actor_id=actor_id,
                    preview_id=str(payload.get("preview_id") or "") or None,
                    expected_policy_epoch=expected_policy_epoch,
                    operator_command=operator_command,
                )
                operator_outcome["replayed"]=transition.get("replayed",False)
                settings = transition["settings"]
                reconciliation = transition["sweep"]
                if not reconciliation or not str(
                    reconciliation.get("transition_run_id") or ""
                ):
                    raise AutoanswersRuntimeError(
                        "transition run readback is missing",
                        code="transition_run_unconfirmed",
                    )
                if (
                    reconciliation.get("run_max_usd") in {None, ""}
                    and reconciliation.get("run_max_paid_reviews") in {None, ""}
                ):
                    raise AutoanswersRuntimeError(
                        "transition run cap readback is missing",
                        code="run_cap_unconfirmed",
                    )
            else:
                master_enabled: bool | None = selector_state != "off"
                mode: str | None = None if selector_state == "off" else selector_state
                settings = self.autoanswers_repository.update_settings(
                    master_enabled=master_enabled,
                    mode=mode,
                    daily_cap_usd=payload.get("daily_cap_usd"),
                    monthly_cap_usd=payload.get("monthly_cap_usd"),
                    hourly_cap_usd=payload.get("hourly_cap_usd"),
                    max_paid_reviews_per_hour=payload.get(
                        "max_paid_reviews_per_hour"
                    ),
                    global_paid_review_concurrency=payload.get(
                        "global_paid_review_concurrency"
                    ),
                    max_inflight_role_calls=payload.get(
                        "max_inflight_role_calls"
                    ),
                    max_materialized_processing_jobs=payload.get(
                        "max_materialized_processing_jobs"
                    ),
                    warning_ratio=payload.get("warning_ratio"),
                    expected_policy_epoch=expected_policy_epoch,
                    expected_settings_revision=(
                        expected_settings_revision
                        if requested_limit_fields
                        else None
                    ),
                    actor_id=actor_id,
                    operator_command=operator_command,
                    operator_outcome=operator_outcome,
                )
        else:
            master_enabled = payload.get("master_enabled") if "master_enabled" in payload else None
            mode = str(payload["mode"]) if "mode" in payload else None
            if mode in {"draft_only", "auto_safe", "auto_all"}:
                raise AutoanswersRuntimeError(
                    "automated mode changes require a confirmed transition preview",
                    code="transition_preview_required",
                )
            settings = self.autoanswers_repository.update_settings(
                master_enabled=master_enabled,
                mode=mode,
                daily_cap_usd=payload.get("daily_cap_usd"),
                monthly_cap_usd=payload.get("monthly_cap_usd"),
                hourly_cap_usd=payload.get("hourly_cap_usd"),
                max_paid_reviews_per_hour=payload.get("max_paid_reviews_per_hour"),
                global_paid_review_concurrency=payload.get("global_paid_review_concurrency"),
                max_inflight_role_calls=payload.get("max_inflight_role_calls"),
                max_materialized_processing_jobs=payload.get("max_materialized_processing_jobs"),
                warning_ratio=payload.get("warning_ratio"),
                expected_policy_epoch=expected_policy_epoch,
                expected_settings_revision=(
                    expected_settings_revision
                    if requested_limit_fields
                    else None
                ),
                actor_id=actor_id,
                operator_command=operator_command,
                operator_outcome=operator_outcome,
            )
        acceptance=operator.read(self,operator_command)
        if operator_command is not None and acceptance is None:
            raise AutoanswersRuntimeError('Native settings command readback missing',code='settings_readback_unconfirmed')
        if operator_outcome.get('replayed'):
            return {'acceptance':acceptance,'mutation_status':'source_saved','replayed':True}
        try:
            # Exact writer return belongs to this commit; a later settings query
            # could observe another actor's CAS and is not this command's proof.
            confirmed_limits = _autoanswers_confirmed_limits(
                settings,
                requested_limit_fields,
            )
            for field, confirmed in confirmed_limits.items():
                requested = payload[field]
                try:
                    matches = float(confirmed) == float(requested)
                except (TypeError, ValueError, OverflowError):
                    matches = False
                if not matches:
                    raise AutoanswersRuntimeError(
                        "Сервер сохранил другое значение лимита. Обновите данные перед повторной попыткой.",
                        code="settings_readback_unconfirmed",
                    )
            if reconciliation is None:
                reconciliation = self.autoanswers_repository.reconciliation_status()
            if limit_only_update:
                # Global limits are consumed from the server-owned settings row on
                # every ordinary worker tick. Restarting the timer here would make
                # a budget edit interrupt the active run and delay exact readback.
                lifecycle = dict(self._autoanswers_lifecycle_readback())
            else:
                try:
                    lifecycle = dict(
                        self._autoanswers_lifecycle_controller().reconcile(
                            suspended_by_master=suspended_by_master,
                            actor=actor_id,
                            reason="feature-owned Autoanswers settings mutation",
                            transition_run_id=(
                                str(reconciliation.get("transition_run_id") or "")
                                if reconciliation
                                else None
                            ),
                        )
                    )
                except Exception as exc:
                    raise AutoanswersRuntimeError(
                        "Autoanswers settings were saved, but runtime lifecycle failed: "
                        + str(exc),
                        code="lifecycle_reconciliation_failed",
                    ) from exc
            lifecycle["master_policy"] = master_policy
            if str(lifecycle.get("drift_status") or "") in {"drift", "unknown"}:
                raise AutoanswersRuntimeError(
                    "Autoanswers lifecycle readback did not confirm timer state",
                    code="lifecycle_readback_unconfirmed",
                )
            mutation_status = (
                "confirmed"
                if str(lifecycle.get("lifecycle_state") or "")
                in {"running", "off", "suspended_by_master"}
                else "pending"
            )
            if acceptance is not None:
                operator.observe(self,operator_command,lifecycle=lifecycle)
                acceptance=operator.read(self,operator_command)
            return {
                **({'acceptance':acceptance} if acceptance is not None else {}),
                "settings": asdict(settings),
                "settings_revision": autoanswers_settings_revision(settings),
                "limits_contract": autoanswers_operator_limits_contract(),
                "confirmed_limits": confirmed_limits,
                "budget": self.autoanswers_repository.budget_status(),
                "selector_state": settings.mode if settings.master_enabled else "off",
                "runtime": self.autoanswers_repository.operational_status(),
                "reconciliation": reconciliation,
                "lifecycle": lifecycle,
                "mutation_status": mutation_status,
            }

        except Exception as exc:
            if operator_command is None:raise
            code=exc.code if isinstance(exc,AutoanswersRuntimeError) else 'native_postcommit_readback_failed'
            operator.observe(self,operator_command,error_code=code)
            return {'acceptance':operator.read(self,operator_command),'mutation_status':'pending',
                'execution_error_code':code}

    def handle_sheet_feedbacks_autoanswers_transition_preview_request(
        self, payload: Mapping[str, Any], *, actor_id: str
    ) -> dict[str, Any]:
        return self.autoanswers_repository.preview_mode_transition(
            str(payload.get("selector_state") or ""),
            actor_id=actor_id,
            scope_from=str(payload.get("scope_from") or "2026-01-01"),
            scope_to=str(payload.get("scope_to") or "") or None,
            run_max_usd=payload.get("run_max_usd"),
            run_max_paid_reviews=payload.get("run_max_paid_reviews"),
        )

    def handle_sheet_feedbacks_autoanswers_sync_request(
        self, payload: Mapping[str, Any], *, actor_id: str
    ) -> dict[str, Any]:
        command = self.autoanswers_repository.enqueue_sync_command(
            request_key=str(payload.get("request_key") or ""),
            actor_id=actor_id,
        )
        return {"accepted": True, "command": command}

    def handle_sheet_feedbacks_autoanswers_backlog_preview_request(self, *, actor_id: str) -> dict[str, Any]:
        return self.autoanswers_repository.preview_backlog(actor_id=actor_id)

    def handle_sheet_feedbacks_autoanswers_backlog_enqueue_request(
        self, payload: Mapping[str, Any], *, actor_id: str
    ) -> dict[str, Any]:
        return self.autoanswers_repository.enqueue_backlog_from_preview(
            str(payload.get("preview_id") or ""), actor_id=actor_id
        )

    def handle_sheet_feedbacks_autoanswers_approve_request(
        self, payload: Mapping[str, Any], *, actor_id: str
    ) -> dict[str, Any]:
        result = self.autoanswers_repository.approve_for_publication(
            str(payload.get("processing_key") or ""),
            actor_id=actor_id,
            confirmed=payload.get("confirmed") is True,
            expected_reply_sha256=str(payload.get("reply_sha256") or "") or None,
        )
        return self._feedback_operator_result(result,'feedback_reply',str(payload.get('processing_key') or ''),actor_id)

    def handle_sheet_feedbacks_autoanswers_generate_request(
        self, payload: Mapping[str, Any], *, actor_id: str
    ) -> dict[str, Any]:
        feedback_id = str(payload.get("feedback_id") or "").strip()
        try:
            content_version = int(payload.get("content_version"))
        except (TypeError, ValueError) as exc:
            raise ValueError("content_version is required") from exc
        job = self.autoanswers_repository.enqueue_manual_processing(
            feedback_id,
            content_version=content_version,
            actor_id=actor_id,
        )
        return self._feedback_operator_result({"accepted":True,"job":job},'feedback_reply',job['processing_key'],actor_id)

    def handle_sheet_feedbacks_autoanswers_regenerate_request(
        self, payload: Mapping[str, Any], *, actor_id: str
    ) -> dict[str, Any]:
        job = self.autoanswers_repository.request_regeneration(
            str(payload.get("processing_key") or ""),
            actor_id=actor_id,
        )
        return self._feedback_operator_result({"accepted":True,"job":job},'feedback_reply',job['processing_key'],actor_id)

    def handle_sheet_feedbacks_media_asset_request(
        self,
        feedback_id: str,
        *,
        content_version: int,
        kind: str,
        ordinal: int,
        asset: str,
    ) -> tuple[Path, str] | None:
        return self.autoanswers_repository.media_asset(
            feedback_id,
            content_version=content_version,
            kind=kind,
            ordinal=ordinal,
            asset=asset,
        )

    def handle_sheet_feedbacks_autoanswers_manual_edit_request(
        self, payload: Mapping[str, Any], *, actor_id: str
    ) -> dict[str, Any]:
        processing_key = str(payload.get("processing_key") or "").strip()
        reply = str(payload.get("reply") or "").strip()
        if not processing_key or not reply:
            raise ValueError("processing_key and reply are required")
        context = self.autoanswers_repository.manual_guard_context(processing_key)
        try:
            guard = self.autoanswers_node_bridge.guard_final(
                review_id=context["feedback_id"],
                review_version=context["content_version"],
                route=context["route"],
                case_code=context["case_code"],
                reply=reply,
                primary_issue=context["primary_issue"],
            )
        except NodeBoundaryError as exc:
            raise AutoanswersRuntimeError(
                "frozen final guard could not validate the edited reply",
                code=f"manual_final_guard_{exc.code}",
            ) from exc
        job = self.autoanswers_repository.save_manual_reply_review(
            processing_key,
            reply=str(guard["reply"]),
            guard_passed=bool(guard["passed"]),
            guard_errors=list(guard["errors"]),
            actor_id=actor_id,
        )
        return self._feedback_operator_result({"accepted":True,"guard":guard,"job":job},'feedback_reply',job['processing_key'],actor_id)

    def handle_sheet_feedbacks_export_request(self, payload: Mapping[str, Any]) -> tuple[bytes, str]:
        return self.feedbacks_block.build_export(payload)

    def handle_sheet_feedbacks_ai_prompt_get_request(self) -> dict[str, Any]:
        return self.feedbacks_ai_block.get_prompt()

    def handle_sheet_feedbacks_ai_prompt_save_request(self, payload: Mapping[str, Any], *, actor: str = '') -> dict[str, Any]:
        from packages.application import operator_feedback_analysis_settings as source
        command = None
        if 'operation_id' in payload:
            scope = source.PromptScope.from_entrypoint(self, actor=actor or 'local_operator')
            command = source.command(payload, actor=scope.actor, account=scope.account, account_scope=scope.account_scope)
        return self.feedbacks_ai_block.save_prompt(payload, operator_command=command)

    def handle_sheet_feedbacks_ai_analyze_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.feedbacks_ai_block.analyze(payload)

    def handle_sheet_feedbacks_complaints_request(self) -> dict[str, Any]:
        return self.feedbacks_complaints_block.build_table()

    def handle_sheet_feedbacks_complaints_sync_status_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.feedbacks_complaints_block.sync_status(payload)

    def handle_sheet_feedbacks_complaints_sync_status_job_request(self, run_id: str) -> dict[str, Any]:
        return self.feedbacks_complaints_block.get_sync_status_job(run_id)

    def handle_sheet_feedbacks_complaints_submit_selected_request(self, payload: Mapping[str, Any], *, actor: str = '') -> dict[str, Any]:
        if actor:
            payload={**dict(payload), 'requested_by':actor,
                'account_id':str(getattr(self.change_registry_read_surface,'seller_id','') or '')}
        result=self.feedbacks_complaints_block.submit_selected(payload)
        if result.get('not_accepted') or (result.get('summary') or {}).get('seller_portal_automation_busy'):return result
        return self._feedback_operator_result(result,'feedback_complaint',str(result.get('run_id') or ''),actor or 'operator_ui')

    def handle_sheet_feedbacks_complaints_submit_job_request(self, run_id: str, *, actor: str = '') -> dict[str, Any]:
        result=self.feedbacks_complaints_block.get_submit_job(run_id,actor=actor,
            account_id=str(getattr(self.change_registry_read_surface,'seller_id','') or '') if actor else '')
        return self._feedback_operator_result(result,'feedback_complaint',run_id,actor or 'operator_ui')

    def handle_sheet_feedbacks_auto_complaints_schedules_request(self) -> dict[str, Any]:
        return self.feedbacks_auto_complaints_block.build_schedules()

    def handle_sheet_feedbacks_auto_complaints_schedules_save_request(self, payload: Mapping[str, Any], *, actor: str = '') -> dict[str, Any]:
        from packages.application import operator_feedback_complaint_schedules as source
        command=None
        if 'operation_id' in payload:
            scope=source.ScheduleScope.from_entrypoint(self,actor=actor or 'local_operator')
            command=source.command(payload,actor=scope.actor,account=scope.account,account_scope=scope.account_scope)
        return self.feedbacks_auto_complaints_block.save_schedules(payload,operator_command=command)

    def handle_sheet_feedbacks_auto_complaints_run_now_request(self, payload: Mapping[str, Any], *, actor: str = '') -> dict[str, Any]:
        from packages.application import operator_complaint_runs as source
        scope=source.RunScope.from_entrypoint(self,actor=actor or 'local_operator')
        command=source.command(payload,scope)
        return self.feedbacks_auto_complaints_block.run_now(payload,operator_command=command)

    def handle_operator_complaint_run_read(self, operation_id: str, *, actor: str = '') -> dict[str, Any]:
        from packages.application import operator_complaint_runs as source
        return source.read(operation_id,source.RunScope.from_entrypoint(self,actor=actor or 'local_operator'))

    def handle_sheet_feedbacks_auto_complaints_runs_request(self) -> dict[str, Any]:
        return self.feedbacks_auto_complaints_block.list_runs()

    def handle_sheet_feedbacks_auto_complaints_run_request(self, run_id: str) -> dict[str, Any]:
        return self.feedbacks_auto_complaints_block.get_run(run_id)

    def handle_sheet_feedbacks_auto_complaints_tick_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.feedbacks_auto_complaints_block.tick(payload)

    def handle_sheet_ads_skus_request(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.ads_block.build_sku_table(params or {})

    def handle_sheet_ads_sku_request(
        self,
        nm_id: int,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.ads_block.build_sku_detail(nm_id, params or {})

    def handle_sheet_ads_bid_preview_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.ads_block.preview_bid_change(payload)

    def _external_operator_result(self,result,domain):
        from packages.application.operator_external_operations import decorate
        return decorate(result,db_path=self.runtime.db_path,scope=self.change_registry_read_surface,domain=domain)

    def _feedback_operator_result(self,result,domain,native_id,actor):
        from packages.application.operator_feedback_operations import FeedbackSurface,decorate
        try:
            return decorate(result,db_path=self.runtime.db_path,scope=FeedbackSurface.from_entrypoint(self,actor=actor),
                domain=domain,native_id=native_id)
        except (ValueError,TypeError,OSError,AttributeError):
            return {**dict(result),'operator_projection':{'status':'not_tracked','reason_code':'native_receipt_unavailable'}}

    def handle_sheet_ads_bid_commit_request(self, payload: Mapping[str, Any], *, actor: str = "") -> dict[str, Any]:
        return self._external_operator_result(self.ads_block.commit_bid_change(payload, actor=actor),'wb_ads')

    def handle_sheet_prices_goods_request(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.prices_block.build_goods_table(params or {})

    def handle_sheet_prices_preview_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.prices_block.preview_changes(payload)

    def handle_sheet_prices_upload_task_request(self, payload: Mapping[str, Any], *, actor: str = "") -> dict[str, Any]:
        return self._external_operator_result(self.prices_block.upload_task(payload, actor=actor),'wb_prices')

    def handle_sheet_prices_upload_task_status_request(self, upload_id: int) -> dict[str, Any]:
        return self._external_operator_result(self.prices_block.get_upload_task(upload_id),'wb_prices')

    def handle_sheet_prices_upload_task_goods_request(
        self,
        upload_id: int,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        params = params or {}
        return self.prices_block.get_upload_task_goods(
            upload_id,
            limit=params.get("limit", 1000),
            offset=params.get("offset", 0),
        )

    def handle_sheet_prices_quarantine_request(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.prices_block.get_quarantine_goods(params or {})

    def _spp_operator_scope(self, *, actor, operator_actor):
        from packages.application.operator_spp_jobs import SppScope
        return SppScope.from_entrypoint(self, native_actor=actor, actor=operator_actor)

    def handle_sheet_prices_spp_test_start_request(self, payload: Mapping[str, Any], *, actor: str = "", operator_actor: str = "") -> dict[str, Any]:
        scope = self._spp_operator_scope(actor=actor, operator_actor=operator_actor)
        return self.spp_tester_block.start(payload, actor=actor, operator_scope=scope)

    def handle_sheet_prices_spp_test_status_request(self, params: Mapping[str, Any] | None = None, *, actor: str = "", operator_actor: str = "") -> dict[str, Any]:
        scope = self._spp_operator_scope(actor=actor, operator_actor=operator_actor)
        # Browser recovery is always read-only, including during maintenance.
        # Native orphan reconciliation remains under the next explicit Start lock.
        if scope or "request_id" in (params or {}):
            return self.spp_tester_block.status(params or {}, reconcile=False, operator_scope=scope)
        from packages.application.business_data_procedure_admission import admitted_status
        return admitted_status(
            self.runtime.runtime_dir,
            live_reader=lambda: self.spp_tester_block.status(params or {}),
            cached_reader=lambda: self.spp_tester_block.status(params or {}, reconcile=False),
        )

    def handle_sheet_prices_spp_test_restore_request(self, payload: Mapping[str, Any], *, actor: str = "", operator_actor: str = "") -> dict[str, Any]:
        scope = self._spp_operator_scope(actor=actor, operator_actor=operator_actor)
        return self.spp_tester_block.restore(payload, actor=actor, operator_scope=scope)

    def handle_sheet_prices_spp_test_history_request(self, params: Mapping[str, Any] | None = None, *, actor: str = "", operator_actor: str = "") -> dict[str, Any]:
        scope = self._spp_operator_scope(actor=actor, operator_actor=operator_actor)
        return self.spp_tester_block.history(params or {}, operator_scope=scope)

    def handle_wb_buyer_access_check_request(self) -> dict[str, Any]:
        if not isinstance(self.buyer_session_recovery, WbBuyerChromeAuthController):
            return self.buyer_price_block.check_session()
        from apps.wb_buyer_chrome_price import read_access
        raw = read_access(runtime_dir=self.runtime.runtime_dir)
        valid = raw.get("authenticated_session_proof") is True and raw.get("status") == "access_confirmed"
        data = {"session_status": "authenticated_surface" if valid else "probe_error",
                "reason": raw.get("reason", ""), "probe_attempts": raw.get("probe_attempts", 1)}
        if data["reason"] not in {"heavy_producer_running", "buyer_session_automation_busy"}:
            checked = self.activated_at_factory()
            self.runtime.save_source_health_status("wb_buyer_access", payload=data, checked_at=checked)
            from packages.application.wb_bot_status import save_access, manual_evidence
            if save_access(self.runtime, "buyer", *manual_evidence("buyer", {"access": {**data, "checked_at": checked}})) is False:
                data["health_persistence_warning"] = "Проверка завершена. Историю проверки сохранить не удалось."
        return data

    def handle_wb_buyer_session_check_request(self) -> dict[str, Any]:
        payload = self.buyer_price_block.check_spp_capability()
        # Completion time is comparable with recovery.finished_at, including
        # checks that end in the same second or fail before a price timestamp.
        checked_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        cached = self.runtime.save_source_health_status(
            "wb_buyer_spp_capability",
            payload={
                "status": str(payload.get("capability_status") or "unknown"),
                "valid": bool(payload.get("capability_valid")),
                "session_status": str(payload.get("status") or "unknown"),
                "session_status_label": str(payload.get("status_label") or ""),
                "session_valid": bool(payload.get("valid")),
                "session_fingerprint": str(payload.get("session_fingerprint") or "")[:64],
                "reason": str((payload.get("price") or {}).get("reason") or payload.get("reason") or "")
                if isinstance(payload.get("price"), Mapping)
                else str(payload.get("reason") or ""),
                "diagnostic_category": str(payload.get("diagnostic_category") or "")[:80],
                "probe_attempts": int(payload.get("probe_attempts") or 1),
                "probe_retry_attempted": bool(payload.get("probe_retry_attempted")),
                "validation_nm_id": payload.get("validation_nm_id"),
                "account_confirmed": bool(payload.get("account_confirmed")),
                "authenticated_buyer_price": (payload.get("price") or {}).get("authenticated_buyer_price") if isinstance(payload.get("price"), Mapping) else None,
                "wallet_price": (payload.get("price") or {}).get("wallet_price") if isinstance(payload.get("price"), Mapping) else None,
                "nonwallet_price": (payload.get("price") or {}).get("nonwallet_price") if isinstance(payload.get("price"), Mapping) else None,
                "variant_context": (payload.get("price") or {}).get("variant_context") if isinstance(payload.get("price"), Mapping) else None,
                "destination_context": (payload.get("price") or {}).get("destination_context") if isinstance(payload.get("price"), Mapping) else None,
                "price_measured_at": (payload.get("price") or {}).get("measured_at") if isinstance(payload.get("price"), Mapping) else None,
                "price_source": (payload.get("price") or {}).get("source_method") if isinstance(payload.get("price"), Mapping) else None,
                "profile_source": "durable_chrome" if isinstance(self.buyer_session_recovery, WbBuyerChromeAuthController) else "legacy_chromium",
            },
            checked_at=checked_at,
        )
        from packages.application.wb_bot_status import save_access, manual_evidence
        if cached.get("reason") not in {"cycle_managed", "heavy_producer_running", "buyer_session_automation_busy"}:
            if save_access(self.runtime, "buyer", *manual_evidence("buyer", {"capability": cached})) is False:
                payload = {**payload, "health_persistence_warning": "Проверка завершена. Историю проверки сохранить не удалось."}
        return {**payload, "capability_checked_at": str(cached.get("checked_at") or checked_at)}

    def handle_wb_buyer_session_recovery_status_request(
        self,
        *,
        launcher_download_path: str,
        run_id: str | None = None,
        with_probe: bool = True,
    ) -> dict[str, Any]:
        from packages.application.business_data_procedure_admission import admitted_status
        def read(probe):
            return self.buyer_session_recovery.read_status(
                launcher_download_path=launcher_download_path, run_id=run_id, with_probe=probe,
            )
        if not with_probe:
            return read(False)
        return admitted_status(self.runtime.runtime_dir, live_reader=lambda: read(True), cached_reader=lambda: read(False))

    def handle_wb_buyer_session_recovery_start_request(
        self,
        *,
        launcher_download_path: str,
        replace: bool = True,
        viewer_owner: str = "",
        viewer_expires_at: int | None = None,
    ) -> dict[str, Any]:
        return self.buyer_session_recovery.start(
            replace=replace,
            launcher_download_path=launcher_download_path,
            viewer_owner=viewer_owner,
            viewer_expires_at=viewer_expires_at,
        )

    def handle_wb_buyer_session_recovery_stop_request(
        self,
        *,
        launcher_download_path: str,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        return self.buyer_session_recovery.stop(launcher_download_path=launcher_download_path, run_id=run_id)

    def handle_wb_buyer_session_recovery_finish_request(
        self,
        *,
        launcher_download_path: str,
        run_id: str,
    ) -> dict[str, Any]:
        return self.buyer_session_recovery.finish(launcher_download_path=launcher_download_path, run_id=run_id)

    def handle_wb_buyer_session_recovery_launcher_request(
        self,
        *,
        public_status_url: str,
        public_operator_url: str,
    ) -> tuple[bytes, str]:
        return self.buyer_session_recovery.build_launcher_archive(
            public_status_url=public_status_url,
            public_operator_url=public_operator_url,
        )

    def handle_sku_management_table_request(self, *, user_key: str) -> dict[str, Any]:
        return self.sku_management_block.build_table(user_key=user_key)

    def handle_sku_management_detail_request(
        self,
        nm_id: int,
        *,
        user_key: str,
    ) -> dict[str, Any]:
        return self.sku_management_block.build_sku_detail(nm_id, user_key=user_key)

    def handle_sku_management_settings_request(self, *, user_key: str) -> dict[str, Any]:
        return self.sku_management_block.get_settings(user_key=user_key)

    def handle_sku_management_settings_save_request(self, payload: Mapping[str, Any], *, user_key: str, actor: str = '') -> dict[str, Any]:
        return self.sku_management_block.save_settings(user_key=user_key, payload=payload, actor=actor)

    def handle_sku_management_price_preview_request(self, payload: Mapping[str, Any], *, actor: str) -> dict[str, Any]:
        return self.sku_management_block.preview_price(payload, actor=actor)

    def handle_sku_management_price_commit_request(self, payload: Mapping[str, Any], *, actor: str) -> dict[str, Any]:
        return self._external_operator_result(self.sku_management_block.commit_price(payload, actor=actor),'sku_prices')

    def handle_sku_management_bid_preview_request(self, payload: Mapping[str, Any], *, actor: str) -> dict[str, Any]:
        return self.sku_management_block.preview_bid(payload, actor=actor)

    def handle_sku_management_bid_commit_request(self, payload: Mapping[str, Any], *, actor: str) -> dict[str, Any]:
        return self._external_operator_result(self.sku_management_block.commit_bid(payload, actor=actor),'sku_ads')

    def handle_sku_management_history_request(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.sku_management_block.history(params or {})

    def handle_change_registry_request(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if self.change_registry_read_surface is None:
            raise ValueError("Change Registry seller scope is not configured")
        values = params or {}
        limit = int(values.get("limit") or 100)
        payload = self.change_registry_read_surface.overview(limit=limit)
        payload["activation"] = {"enabled": bool(self.change_registry_enabled)}
        return payload

    def handle_change_registry_manual_scan_request(
        self, payload: Mapping[str, Any], *, actor: str
    ) -> dict[str, Any]:
        if not self.change_registry_enabled:
            raise ValueError("Change Registry observer is disabled")
        if self.change_registry_observer_factory is None:
            raise ValueError("Change Registry seller scope is not configured")
        client_key = str(payload.get("idempotency_key") or "").strip()
        if client_key and (len(client_key) > 80 or not re.fullmatch(r"[A-Za-z0-9_.:-]+", client_key)):
            raise ValueError("invalid manual scan idempotency_key")
        job_id = (
            "crjob_manual_" + hashlib.sha256(client_key.encode("utf-8")).hexdigest()[:24]
            if client_key
            else ""
        )
        return self.change_registry_observer_factory().submit_manual(
            requested_by=actor,
            job_id=job_id,
        )

    def handle_change_registry_external_request(self, payload: Mapping[str, Any], *, actor: str) -> dict[str, Any]:
        from apps.production_apply_launcher import execute, validate_operation
        from packages.application.change_registry_external import ExternalRegistryAdapter
        import socket
        if self.change_registry_read_surface is None or not actor:
            raise ValueError("Change Registry seller scope is not configured")
        action = str(payload.get("action") or "preview")
        try:
            operation = validate_operation(str(payload.get("operation_id") or ""))
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc
        request = {
            "runtime_dir": str(self.runtime.runtime_dir), "hostname": socket.gethostname(),
            "seller_id": self.change_registry_read_surface.seller_id,
            "account_scope": self.change_registry_read_surface.account_scope,
            "actor": actor, "records": payload.get("records"),
        }
        adapter = ExternalRegistryAdapter()
        try:
            if action == "preview":
                return adapter.preview(request, operation)
            return execute(action=action, adapter_name="change_registry_external_v1", operation_id=operation,
                request=request, expected_prestate=str(payload.get("expected_prestate") or ""),
                expected_candidate=str(payload.get("expected_candidate") or ""))
        except RuntimeError as exc:
            from apps.production_apply_contract import AdapterError
            from apps.production_apply_launcher import ApplyError
            if isinstance(exc, (AdapterError, ApplyError)):
                raise ValueError(str(exc)) from exc
            raise

    def handle_change_registry_annotation_request(
        self, payload: Mapping[str, Any], *, actor: str
    ) -> dict[str, Any]:
        if self.change_registry_read_surface is None:
            raise ValueError("Change Registry seller scope is not configured")
        return self.change_registry_read_surface.annotate(payload, actor=actor)

    def handle_sku_inventory_balance_request(self, *, user_key: str) -> dict[str, Any]:
        return self.sku_inventory_balance_block.latest(user_key=user_key)

    def handle_sku_inventory_balance_calculate_request(
        self,
        payload: Mapping[str, Any],
        *,
        user_key: str,
        actor: str,
    ) -> dict[str, Any]:
        return self.sku_inventory_balance_block.start_calculation_operation(
            payload,
            user_key=user_key,
            actor=actor,
        )

    def handle_sku_inventory_balance_operation_request(
        self,
        operation_id: str,
        *,
        user_key: str,
    ) -> dict[str, Any]:
        return self.sku_inventory_balance_block.get_calculation_operation(
            operation_id,
            user_key=user_key,
        )

    def handle_sku_inventory_balance_settings_save_request(
        self,
        payload: Mapping[str, Any],
        *,
        user_key: str,
        actor: str = '',
    ) -> dict[str, Any]:
        return self.sku_inventory_balance_block.save_settings(payload, user_key=user_key, actor=actor)

    def handle_sku_inventory_balance_calculation_request(
        self,
        calculation_id: str,
    ) -> dict[str, Any]:
        return self.sku_inventory_balance_block.get_calculation(calculation_id)

    def handle_sku_inventory_balance_registry_request(
        self,
        *,
        limit: int = 20,
        user_key: str = "",
    ) -> dict[str, Any]:
        return self.sku_inventory_balance_block.list_registry(limit=limit,user_key=user_key)

    def handle_sku_inventory_balance_override_request(
        self,
        calculation_id: str,
        payload: Mapping[str, Any],
        *,
        actor: str,
    ) -> dict[str, Any]:
        return self.sku_inventory_balance_block.save_override(
            calculation_id,
            payload,
            actor=actor,
        )

    def handle_sku_inventory_balance_workbook_request(
        self,
        calculation_id: str,
    ) -> tuple[bytes, str]:
        return self.sku_inventory_balance_block.build_workbook(calculation_id)

    def handle_sku_inventory_balance_apply_start_request(
        self,
        payload: Mapping[str, Any],
        *,
        actor: str,
        operator_actor: str = '',
    ) -> dict[str, Any]:
        if 'request_id' in payload:
            from packages.application.operator_balance_jobs import BalanceScope
            if BalanceScope.from_entrypoint(self,native_actor=actor,actor=operator_actor or actor) is None:
                from packages.application.sku_inventory_balance import SkuInventoryBalanceError
                raise SkuInventoryBalanceError('Native Balance account is not configured',http_status=409,payload={'code':'balance_apply_scope_required'})
        return self.sku_inventory_balance_block.start_apply(payload, actor=actor,operator_actor=operator_actor)

    def handle_sku_inventory_balance_manual_pending_request(
        self,
        payload: Mapping[str, Any],
        *,
        actor: str,
    ) -> dict[str, Any]:
        return self.sku_inventory_balance_block.start_manual_pending(
            payload, actor=actor
        )

    def handle_sku_inventory_balance_apply_job_request(self, job_id: str = '', *, actor: str = '', operator_actor: str = '', request_id: str = '') -> dict[str, Any]:
        if actor:
            from packages.application.operator_balance_jobs import BalanceScope
            BalanceScope.from_entrypoint(self,native_actor=actor,actor=operator_actor or actor)
        return self.sku_inventory_balance_block.get_apply_job(job_id,actor=actor,operator_actor=operator_actor,request_id=request_id)

    def handle_sku_inventory_balance_apply_resume_request(
        self,
        job_id: str,
        payload: Mapping[str, Any],
        *,
        actor: str,
        operator_actor: str = '',
    ) -> dict[str, Any]:
        self.handle_sku_inventory_balance_apply_job_request(job_id,actor=actor,operator_actor=operator_actor)
        return self.sku_inventory_balance_block.resume_apply(
            job_id,
            actor=actor,
            limit=int(payload.get("limit") or 10),
        )

    def handle_sheet_web_vitrina_auto_schedules_request(self) -> dict[str, Any]:
        from packages.application.business_data_schedule_profile import project_settings
        return project_settings(self.runtime.runtime_dir, self._raw_web_vitrina_auto_schedules())

    def _raw_web_vitrina_auto_schedules(self) -> dict[str, Any]:
        auto_update_state = self.runtime.load_sheet_vitrina_auto_update_state()
        return self.sheet_auto_refresh_schedules_block.build_payload(
            auto_context={
                "last_auto_run_status": auto_update_state.last_run_status or "never",
                "last_auto_run_time": _format_optional_business_timestamp(auto_update_state.last_run_started_at),
                "last_auto_run_finished_at": _format_optional_business_timestamp(auto_update_state.last_run_finished_at),
                "last_successful_auto_update_at": _format_optional_business_timestamp(auto_update_state.last_successful_auto_update_at),
                "last_auto_run_error": auto_update_state.last_run_error or "",
            }
        )

    def handle_sheet_web_vitrina_auto_schedules_save_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        from packages.application.business_data_schedule_profile import project_settings, load_selector
        load_selector(self.runtime.runtime_dir)  # Refuse malformed selector before raw save.
        # Saving remains raw feature intent; cadence projection is read-only.
        return project_settings(self.runtime.runtime_dir, self._save_raw_web_vitrina_auto_schedules(payload))

    def _save_raw_web_vitrina_auto_schedules(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        auto_update_state = self.runtime.load_sheet_vitrina_auto_update_state()
        return self.sheet_auto_refresh_schedules_block.save_schedules(
            payload,
            auto_context={
                "last_auto_run_status": auto_update_state.last_run_status or "never",
                "last_auto_run_time": _format_optional_business_timestamp(auto_update_state.last_run_started_at),
                "last_auto_run_finished_at": _format_optional_business_timestamp(auto_update_state.last_run_finished_at),
                "last_successful_auto_update_at": _format_optional_business_timestamp(auto_update_state.last_successful_auto_update_at),
                "last_auto_run_error": auto_update_state.last_run_error or "",
            },
        )

    def _business_maintenance_schedules(self) -> Any:
        return _EntrypointMaintenanceSchedules(self)

    def handle_business_data_maintenance_activity_request(self) -> dict[str, Any]:
        from packages.application.business_data_procedure_admission import admission_idle
        from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import ACTIVE_RUN_STATUSES
        from packages.contracts.wb_spp_tester import SPP_TEST_ACTIVE_STATUSES
        web = self._raw_web_vitrina_auto_schedules()
        feedback = self.handle_sheet_feedbacks_auto_complaints_schedules_request()
        def intent(payload):
            return {"schedules": [
                {key: value for key, value in item.items() if not key.startswith(("last_", "next_")) and key not in {"updated_at", "created_at", "is_due", "due_at"}}
                for item in payload.get("schedules", []) if isinstance(item, Mapping)
            ], "schedule_policy": payload.get("schedule_policy", {})}
        jobs = self.operator_jobs.maintenance_live_jobs()
        from packages.application.feedback_complaints_dispatch import ComplaintDispatch
        active_complaints = [str(run.get("run_id") or "") for run in feedback.get("recent_runs", [])
                             if str(run.get("status") or "") in ACTIVE_RUN_STATUSES]
        queue = ComplaintDispatch(self.runtime.runtime_dir)
        retained = queue.retained_job_ids(active_complaints)
        jobs.extend({"operation": "feedback_complaints", "job_id": job_id}
                    for job_id in active_complaints if job_id not in retained)
        spp = self.spp_tester_block.status({}, reconcile=False)
        for store in (self.feedbacks_complaints_block.status_sync_jobs, self.feedbacks_complaints_block.submit_jobs):
            with store._lock:
                active = store._active_job(store._read_payload_unlocked())
            if active:
                job_id = str(active.get("run_id") or "")
                if job_id not in queue.retained_job_ids([job_id]):
                    jobs.append({"operation": "feedback_manual", "job_id": job_id})
        spp_job = spp.get("active_job") or spp.get("job") or {}
        if isinstance(spp_job, Mapping) and spp_job.get("status") in SPP_TEST_ACTIVE_STATUSES:
            jobs.append({"operation": "spp", "job_id": str(spp_job.get("job_id") or "")})
        return {"contract_name": "business_data_maintenance_activity_v1", "complete": True,
                "admission_ready": admission_idle(self.runtime.runtime_dir)["ready"],
                "runtime_dir": str(self.runtime.runtime_dir.resolve()), "pid": os.getpid(), "uid": os.geteuid(),
                "jobs": jobs, "feature_intent": {"web_vitrina": intent(web), "feedback": intent(feedback)}}

    def handle_auto_updates_status_request(self) -> dict[str, Any]:
        from apps.business_data_maintenance import (
            SystemdClient,
            maintenance_status,
        )

        status = maintenance_status(
            self.runtime.runtime_dir,
            systemd=SystemdClient(),
            schedules=self._business_maintenance_schedules(),
        )
        return dict(status.get("auto_updates") or {})

    def handle_auto_updates_update_request(
        self,
        payload: Mapping[str, Any],
        *,
        actor: str,
    ) -> dict[str, Any]:
        from apps.business_data_maintenance import (
            SystemdClient,
            maintenance_hold,
            maintenance_restore,
            maintenance_status,
            legacy_hold_preflight,
            update_direct_timer_process_desired_state,
            update_process_desired_state,
        )

        action = str(payload.get("action") or "").strip()
        if isinstance(payload.get("expected_revision"), bool):
            raise ValueError("expected_revision must be an integer")
        try:
            expected_revision = int(payload.get("expected_revision"))
        except (TypeError, ValueError) as exc:
            raise ValueError("expected_revision must be an integer") from exc
        reason = str(payload.get("reason") or "owner Settings action").strip()
        systemd = SystemdClient()
        schedules = self._business_maintenance_schedules()
        current = maintenance_status(
            self.runtime.runtime_dir,
            systemd=systemd,
            schedules=schedules,
        )
        current_auto_updates = dict(current.get("auto_updates") or {})
        current_revision = int(current_auto_updates.get("revision") or 0)
        if current_revision != expected_revision:
            raise RuntimeError(
                f"stale policy revision: expected {expected_revision}, "
                f"current {current_revision}"
            )
        if action == "set_process" or (action == "set_master" and payload.get("desired") is False):
            legacy_hold_preflight(current)
        if action == "set_process":
            process_key = str(payload.get("process_key") or "").strip()
            desired = payload.get("desired")
            if not isinstance(desired, bool):
                raise ValueError("desired must be boolean")
            current_process = next(
                (
                    dict(item)
                    for item in current_auto_updates.get("processes", [])
                    if isinstance(item, Mapping)
                    and str(item.get("process_key") or "") == process_key
                ),
                None,
            )
            if current_process is None:
                raise ValueError(f"unknown auto-update process key: {process_key}")
            if (
                str(current_process.get("control_capability") or "manage")
                != "manage"
            ):
                raise RuntimeError(
                    f"{process_key} is monitoring-only in Settings; manage it in "
                    + str(current_process.get("control_location") or "its feature section")
                )
            if (
                isinstance(current_process.get("desired"), bool)
                and bool(current_process.get("desired")) == bool(desired)
            ):
                raise RuntimeError(
                    f"no-op desired state for {process_key}: already "
                    f"{'ON' if desired else 'OFF'}"
                )
            master_desired = bool(current_auto_updates.get("master_desired"))
            if process_key == "fbs_shadow":
                policy = update_direct_timer_process_desired_state(
                    self.runtime.runtime_dir,
                    systemd=systemd,
                    process_key=process_key,
                    desired=desired,
                    expected_revision=expected_revision,
                    actor=actor,
                    reason=reason,
                )
                status = maintenance_status(
                    self.runtime.runtime_dir,
                    systemd=systemd,
                    schedules=schedules,
                )
                final_readback = dict(status.get("auto_updates") or {})
            else:
                policy = update_process_desired_state(
                    self.runtime.runtime_dir,
                    process_key=process_key,
                    desired=desired,
                    expected_revision=expected_revision,
                    actor=actor,
                    reason=reason,
                )
            if master_desired and process_key != "fbs_shadow":
                from packages.application.warehouse_functional_maintenance import (
                    maintenance_hold as hold_warehouse_timer,
                )

                hold_warehouse_timer(
                    self.runtime.runtime_dir,
                    disable_timer=True,
                )
                held = maintenance_hold(
                    self.runtime.runtime_dir,
                    systemd=systemd,
                    schedules=schedules,
                    actor=actor,
                    reason=reason,
                    expected_revision=int(policy["revision"]),
                )
                restored = maintenance_restore(
                    self.runtime.runtime_dir,
                    systemd=systemd,
                    schedules=schedules,
                    actor=actor,
                    reason=reason,
                    expected_revision=int(
                        (held.get("auto_updates") or {}).get("revision")
                    ),
                )
                final_readback = dict(restored.get("auto_updates") or {})
            elif process_key != "fbs_shadow":
                status = maintenance_status(
                    self.runtime.runtime_dir,
                    systemd=systemd,
                    schedules=schedules,
                )
                final_readback = dict(status.get("auto_updates") or {})
            return _confirmed_auto_updates_update_payload(
                final_readback,
                action=action,
                desired=desired,
                expected_revision=expected_revision,
                process_key=process_key,
            )
        elif action == "set_master":
            desired = payload.get("desired")
            if not isinstance(desired, bool):
                raise ValueError("desired must be boolean")
            if bool(current_auto_updates.get("master_desired")) == bool(desired):
                raise RuntimeError(
                    "no-op master state: global pause is already "
                    + ("off" if desired else "on")
                )
            if desired:
                restored = maintenance_restore(
                    self.runtime.runtime_dir,
                    systemd=systemd,
                    schedules=schedules,
                    actor=actor,
                    reason=reason,
                    expected_revision=expected_revision,
                )
                final_readback = dict(restored.get("auto_updates") or {})
            else:
                from packages.application.warehouse_functional_maintenance import (
                    maintenance_hold as hold_warehouse_timer,
                )

                hold_warehouse_timer(
                    self.runtime.runtime_dir,
                    disable_timer=True,
                )
                held = maintenance_hold(
                    self.runtime.runtime_dir,
                    systemd=systemd,
                    schedules=schedules,
                    actor=actor,
                    reason=reason,
                    expected_revision=expected_revision,
                )
                final_readback = dict(held.get("auto_updates") or {})
            return _confirmed_auto_updates_update_payload(
                final_readback,
                action=action,
                desired=desired,
                expected_revision=expected_revision,
            )
        else:
            raise ValueError("unsupported auto-updates action")

    def handle_sheet_web_vitrina_auto_schedules_run_now_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        from packages.application.business_data_cycle_dispatch import legacy_refusal
        managed = legacy_refusal(self.runtime.runtime_dir)
        if managed is not None:
            return managed
        schedule_id = str(payload.get("schedule_id") or "").strip()
        if not schedule_id:
            schedules_payload = self.sheet_auto_refresh_schedules_block.build_payload()
            enabled = [
                item
                for item in schedules_payload.get("schedules", [])
                if isinstance(item, Mapping) and bool(item.get("enabled", True))
            ]
            if not enabled:
                raise ValueError("no enabled auto refresh schedules")
            schedule_id = str(enabled[0].get("id") or "")
        return self.start_sheet_scheduled_auto_update_job(
            schedule_id=schedule_id,
            due_at="",
            trigger_source="manual_run_now_from_auto_schedule",
        )

    def handle_sheet_web_vitrina_user_config_request(
        self,
        *,
        user_key: str,
        config_key: str = WEB_VITRINA_METRIC_PRESENTATION_CONFIG_KEY,
    ) -> dict[str, Any]:
        normalized_config_key = _normalize_web_vitrina_user_config_key(config_key)
        record = self.runtime.load_sheet_vitrina_user_config(
            user_key=user_key,
            config_key=normalized_config_key,
        )
        if record.get("status") == "ok":
            record = dict(record)
            record["config"] = _sanitize_web_vitrina_metric_presentation_config(record.get("config"))
        return {
            "status": record.get("status") or "missing",
            "config_key": normalized_config_key,
            "schema_version": int(record.get("schema_version") or 0),
            "revision": int(record.get("revision") or 0),
            "updated_at": str(record.get("updated_at") or ""),
            "config": record.get("config"),
            "canonical_store": "server_runtime_user_config",
        }

    def handle_sheet_web_vitrina_user_config_save_request(
        self,
        *,
        user_key: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        normalized_config_key = _normalize_web_vitrina_user_config_key(
            str(payload.get("config_key") or WEB_VITRINA_METRIC_PRESENTATION_CONFIG_KEY)
        )
        expected_revision = _optional_int(payload.get("base_revision"))
        saved = self.runtime.edit_sheet_vitrina_metric_config(
            user_key=user_key,
            schema_version=WEB_VITRINA_USER_CONFIG_SCHEMA_VERSION,
            edit=lambda current: _merge_web_vitrina_metric_config(current, payload.get("config")),
            updated_at=_default_activated_at_factory(),
            expected_revision=expected_revision,
        )
        if saved.get("status") == "conflict":
            current = dict(saved.get("current") or {})
            if current.get("status") == "ok":
                current["config"] = _sanitize_web_vitrina_metric_presentation_config(current.get("config"))
            return {
                "status": "conflict",
                "config_key": normalized_config_key,
                "expected_revision": int(saved.get("expected_revision") or 0),
                "current": current,
                "canonical_store": "server_runtime_user_config",
            }
        return {
            "status": "ok",
            "config_key": normalized_config_key,
            "schema_version": int(saved.get("schema_version") or WEB_VITRINA_USER_CONFIG_SCHEMA_VERSION),
            "revision": int(saved.get("revision") or 0),
            "updated_at": str(saved.get("updated_at") or ""),
            "config": _sanitize_web_vitrina_metric_presentation_config(saved.get("config")),
            "canonical_store": "server_runtime_user_config",
        }

    def handle_sheet_vitrina_users_list_request(self) -> dict[str, Any]:
        return {
            "users": self.runtime.list_sheet_vitrina_users(),
            "canonical_store": "server_runtime_sqlite",
        }

    def load_sheet_vitrina_runtime_user_by_username(self, username: str) -> dict[str, Any] | None:
        return self.runtime.load_sheet_vitrina_user_by_username(username)

    def load_sheet_vitrina_runtime_user(self, user_id: str) -> dict[str, Any] | None:
        return self.runtime.load_sheet_vitrina_user(user_id)

    def handle_sheet_vitrina_user_create_request(self, user: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "user": self.runtime.save_sheet_vitrina_user(user),
            "canonical_store": "server_runtime_sqlite",
        }

    def handle_sheet_vitrina_user_patch_request(
        self,
        user_id: str,
        updates: Mapping[str, Any],
        *,
        updated_at: str,
    ) -> dict[str, Any]:
        return {
            "user": self.runtime.update_sheet_vitrina_user(user_id, updates, updated_at=updated_at),
            "canonical_store": "server_runtime_sqlite",
        }

    def handle_sheet_vitrina_user_archive_request(self, user_id: str, *, updated_at: str) -> dict[str, Any]:
        return {
            "user": self.runtime.archive_sheet_vitrina_user(user_id, updated_at=updated_at),
            "canonical_store": "server_runtime_sqlite",
        }

    def handle_sheet_scheduled_auto_update_request(
        self,
        *,
        schedule_id: str,
        due_at: str = "",
        trigger_source: str = "scheduled",
    ) -> dict[str, Any]:
        from packages.application.business_data_cycle_dispatch import legacy_refusal
        managed = legacy_refusal(self.runtime.runtime_dir)
        if managed is not None:
            return managed
        self.sheet_auto_refresh_schedules_block.get_schedule(schedule_id)
        if _is_scheduled_auto_refresh_trigger(trigger_source):
            active_job = self.operator_jobs.active_job(operations=("auto_update",))
            if active_job:
                return self._skip_sheet_scheduled_auto_update_for_active_job(
                    schedule_id=schedule_id,
                    due_at=due_at,
                    trigger_source=trigger_source,
                    active_job=active_job,
                )
        return self._run_sheet_scheduled_auto_update(
            schedule_id=schedule_id,
            due_at=due_at,
            trigger_source=trigger_source or "scheduled",
            log=None,
        )

    def handle_sheet_refresh_request(
        self,
        as_of_date: str | None = None,
        *,
        auto_load: bool = False,
    ) -> dict[str, Any]:
        from packages.application.business_data_cycle_dispatch import legacy_refusal
        managed = legacy_refusal(self.runtime.runtime_dir)
        if managed is not None:
            return managed
        if auto_load:
            return self._run_sheet_auto_update(as_of_date=as_of_date, log=None)
        return self._run_sheet_refresh(as_of_date=as_of_date, log=None)

    def handle_sheet_load_request(self, as_of_date: str | None = None) -> dict[str, Any]:
        del as_of_date
        raise LegacyGoogleSheetsContourArchivedError(LEGACY_GOOGLE_SHEETS_ARCHIVE_MESSAGE)

    def handle_business_data_cycle_dispatch_request(self, payload=None, *, manual_request_id=None, recovery_as_of_date=None):
        from packages.application.business_data_cycle_dispatch import dispatch, prepare, prepare_manual
        if payload is None:
            if manual_request_id is not None:
                return prepare_manual(self.runtime.runtime_dir, self.now_factory(), manual_request_id, **(
                    {'recovery_as_of_date': recovery_as_of_date} if recovery_as_of_date is not None else {}))
            return prepare(self.runtime.runtime_dir, self.now_factory())
        return dispatch(self, payload)

    def handle_business_data_cycle_readback_request(self, dispatch_id):
        from packages.application.business_data_cycle_dispatch import readback_fenced
        return readback_fenced(self, dispatch_id)

    def _start_sheet_cycle_job(self, *, request_key: str, slot_utc: str, history_config, _dispatch_guard=None, _dispatch_id=None, recovery_as_of_date=None) -> dict:
        """Same-daemon full-cycle acceptance; selected-profile route stays readiness-blocked."""
        from packages.application.business_data_procedure_admission import admitted_write, thread_start_is_proven_absent
        from packages.application.sheet_vitrina_v1_cycle import CycleReceiptStore, HEAVY_OPERATIONS, run_cycle
        from packages.application.finance_backup_handoff import cycle_backup_priority, handoff_cycle_backup
        store = CycleReceiptStore(self.runtime.runtime_dir, self.activated_at_factory)
        with admitted_write(self.runtime.runtime_dir), self.operator_jobs._lock:
            # Matching accepted/terminal requests read the same receipt even if another job is active.
            prior = store.matching(request_key=request_key, slot_utc=slot_utc, config=history_config, recovery_as_of_date=recovery_as_of_date)
            if prior is not None:
                return prior
            active = self.operator_jobs.active_job(operations=HEAVY_OPERATIONS)
            if active:
                return {**active, 'single_flight': True, 'already_running_job_id': active['job_id']}
            # No receipt/source acceptance while backup owns the earliest due slot.
            # Priority does not build a full plan or scan SQLite contents.
            priority = cycle_backup_priority(self.runtime.runtime_dir, now=self.now_factory())
            if priority['priority']:
                return handoff_cycle_backup(self.runtime.runtime_dir)
            try:
                heavy = HeavyAdmissionLease(self.runtime.runtime_dir, operation='cycle', independent=True)
            except HeavyAdmissionBusy:
                from packages.application.wb_buyer_cycle_stage import load_policy
                if (_dispatch_id is None or not request_key.startswith('selected-cycle:')
                        or load_policy(self.runtime.runtime_dir)['mode'] != 'cycle'):
                    raise
                # Only acquisition is known to precede receipt creation. A later
                # exception, including uncertain worker start, must reach readback.
                return {'status': 'heavy_busy', 'accepted': False, 'source_effects_started': False}
            try:
                # EX is already acquired, but not entered/bound to the parent:
                # the actual job worker must remain its sole eventual owner.
                priority = cycle_backup_priority(self.runtime.runtime_dir, now=self.now_factory())
                if priority['priority']:
                    heavy.close()
                    return handoff_cycle_backup(self.runtime.runtime_dir)
                from packages.application.business_data_schedule_profile import load_selector, activation_readiness, effective_core, WAREHOUSE_TIMER
                if load_selector(self.runtime.runtime_dir) is not None:
                    readiness = activation_readiness(self.runtime.runtime_dir)
                    if not readiness['ready'] or effective_core(self.runtime.runtime_dir)[WAREHOUSE_TIMER][0] != 'enabled':
                        heavy.close()
                        return {'status': 'blocked', 'accepted': False, 'source_effects_started': False}
                if _dispatch_guard is not None and not _dispatch_guard():
                    heavy.close()
                    return {'status': 'not_accepted', 'accepted': False, 'source_effects_started': False}
                receipt, slot = store.accept(request_key=request_key, slot_utc=slot_utc,
                    config=history_config, now=self.now_factory(), dispatch_id=_dispatch_id, recovery_as_of_date=recovery_as_of_date)
            except BaseException:
                heavy.close()
                raise
            if slot is None:
                heavy.close()
                return receipt
            def accepted(job_id):
                receipt['job_id'] = job_id
                store.write(receipt)
            def worker(log):
                try:
                    with self._sheet_cycle_lock:
                        try:
                            return run_cycle(self, store, receipt, history_config, log)
                        finally:
                            # Derived planning publication belongs to this attempt,
                            # including failed core stages. It cannot replay or
                            # change the core receipt's terminal outcome.
                            RegistryUploadHttpEntrypoint._cycle_stock_monitor_tail(self, store, receipt)
                except Exception as exc:
                    raise SheetVitrinaV1OperatorJobError('cycle_failed', result_payload=receipt) from exc
                finally:
                    slot.close()
            try:
                self.operator_jobs.start(operation='cycle', runner=worker, on_accept=accepted, _heavy_lease=heavy)
            except BaseException:
                thread = self.operator_jobs._threads.get(receipt['job_id'])
                if thread is None or thread_start_is_proven_absent(thread):
                    heavy.close()
                    receipt.update(status='interrupted', error_code='cycle_worker_not_started', finished_at=self.activated_at_factory())
                    try:
                        store.write(receipt)
                    finally:
                        slot.close()
                # Native-start uncertainty belongs to the possible worker; never resend.
                raise
            return store.read(receipt['cycle_id'])

    def _cycle_as_of_date(self):
        return _resolve_sheet_refresh_as_of_date(None, now=self.now_factory())

    def _cycle_sources(self):
        from packages.application.sheet_vitrina_v1_cycle_sources import SheetVitrinaCycleSources
        return SheetVitrinaCycleSources(self.sheet_plan_block,
            expected_business_date=current_business_date_iso(self.now_factory()))

    def _cycle_finance_sources(self):
        from apps.wb_finance_daily import _worker_lock
        from packages.adapters.wb_finance_api import WbFinanceApiClient
        from packages.application.sheet_vitrina_v1_cycle import StageProof, CycleStageFailure, finance_raw_proof, daily_report_proof
        from packages.application.ready_publication import canonical, digest
        client = WbFinanceApiClient(os.environ.get('WB_API_TOKEN', ''), rate_gate_root=self.runtime.runtime_dir)
        with _worker_lock(self.runtime.runtime_dir) as acquired:
            if not acquired:
                raise CycleStageFailure('finance_daily_busy')
            daily = self.wb_finance_daily_block.tick(client, max_days=2)
            if daily['status'] not in {'ok', 'completed_with_errors'} or any(item['status'] in
                    {'projection_error', 'source_advanced', 'no_raw_pointer'} for item in daily['recovered']):
                raise CycleStageFailure('finance_daily_attempt_failed')
            daily_proof = daily_report_proof(self.wb_finance_daily_block, attempts=daily['days'])
            weekly = self.wb_finance_weekly_block
            recovery = weekly.recover_receipted_split_outbox()
            if recovery['status'] not in {'disabled', 'clean', 'acknowledged'}:
                raise CycleStageFailure('finance_outbox_unresolved')
            due = weekly.due_tick_week()
            result = {'status': 'no_due_week'} if due is None else weekly.sync_week(due[0], due[1], client)
            if result['status'] not in {'completed', 'loaded_preliminary', 'waiting', 'no_due_week'}:
                raise CycleStageFailure('finance_weekly_attempt_failed')
            spp = weekly.refresh_recent_spp()  # Once, as the canonical tick does.
            if spp['status'] != 'ok':
                raise CycleStageFailure('finance_weekly_spp_failed')
            versions = finance_raw_proof(self)
            versions['daily_source_report_proofs'] = daily_proof.versions['daily_report_proofs']
            versions.update(finance_attempt_digest=digest(canonical({'daily': daily, 'weekly': result, 'recovery': recovery})))
            outbox = result.get('storage_outbox') or {}
            versions['finance_outbox_receipt'] = canonical({key: outbox.get(key) for key in ('batch_id', 'event_id', 'sequence_no')})
            warnings = list(daily_proof.warnings)
            if result['status'] in {'loaded_preliminary', 'waiting'}:
                warnings.append({'source_key': 'canonical_finance_weekly', 'policy': result['status']})
            return StageProof(versions, tuple(warnings))

    def _cycle_fbs_generation(self, *, recheck_of=None):
        from packages.application.wb_fbs_warehouse_registry import REGISTRY_RUNS_TABLE, STOCK_RUNS_TABLE, _complete_source_generation
        from packages.application.official_fbs_stock_read import read_complete_official_fbs_stock
        from packages.application.ready_publication import readonly, canonical, digest
        from packages.application.sheet_vitrina_v1_cycle import StageProof, FbsGenerationFailure
        expected_day = current_business_date_iso(self.now_factory())
        with readonly(self.runtime.db_path) as conn:
            prior = conn.execute(f'SELECT coalesce(max(run_sequence),0) FROM {REGISTRY_RUNS_TABLE}').fetchone()[0]
        if recheck_of is not None and prior != recheck_of:
            raise FbsGenerationFailure(None, 'generation_binding_mismatch')
        self.wb_fbs_warehouse_registry.collect()
        observed_now = self.now_factory()
        with readonly(self.runtime.db_path) as conn:
            latest = conn.execute(f'SELECT * FROM {REGISTRY_RUNS_TABLE} ORDER BY run_sequence DESC LIMIT 1').fetchone()
            generation = _complete_source_generation(conn)
            if latest is None or latest['run_sequence'] <= prior:
                raise FbsGenerationFailure(latest, 'new_generation_missing')
            if latest['status'] != 'success' or not latest['complete']:
                raise FbsGenerationFailure(latest)
            if not generation['complete'] or generation['generation_id'] != latest['run_id']:
                raise FbsGenerationFailure(latest, 'generation_binding_mismatch')
            snapshot_days = {current_business_date_iso(datetime.fromisoformat(row[0].replace('Z', '+00:00')))
                for row in conn.execute(f'SELECT snapshot_at FROM {STOCK_RUNS_TABLE} WHERE registry_run_id=?', (latest['run_id'],))}
            if len(snapshot_days) != 1 or not snapshot_days <= {expected_day, current_business_date_iso(observed_now)}:
                raise FbsGenerationFailure(latest, 'generation_binding_mismatch')
            snapshot_day = next(iter(snapshot_days))
            stock = read_complete_official_fbs_stock(conn, universe=None,
                day=snapshot_day, now=observed_now)
        if stock['generation_id'] != latest['run_id']:
            raise FbsGenerationFailure(latest, 'generation_binding_mismatch')
        return StageProof({'fbs_generation': stock['generation_id'], 'fbs_digest': stock['generation_digest'],
            'fbs_business_date': snapshot_day,
            'fbs_active_scope': generation['catalog_scope']['active_scope_digest'],
            'fbs_catalog': digest(canonical({key: value for key, value in generation['catalog_scope'].items()
                if key != 'generation_diagnostics'})),
            'fbs_mapping': digest(canonical([{key: row[key] for key in ('seller_warehouse_id', 'facility_id', 'mapping_id')}
                for row in generation['warehouses']])),
            'fbs_run_sequence': str(latest['run_sequence'])})

    def _cycle_drain_facility_activations(self, owner_token):
        require_heavy_owner(self.runtime.runtime_dir)
        require_warehouse_job_owner(self.runtime.runtime_dir, owner_token)
        from packages.application.ff_pool_dense_fbs import DenseFbsService
        return DenseFbsService(db_path=self.runtime.db_path, runtime_dir=self.runtime.runtime_dir).drain_facility_activations(limit=32)

    def _cycle_warehouse(self, store, receipt, fbs):
        require_heavy_owner(self.runtime.runtime_dir)
        from packages.application.sheet_vitrina_v1_cycle import StageProof, CycleStageFailure, require_cycle_business_date
        from packages.application.ready_publication import readonly
        from packages.application.fbs_accounting_runtime import load
        from packages.application.warehouse_update_journal import PHASES
        from packages.application.cycle_fbs_catalog import CycleFbsCatalogGuard
        catalog_guard = CycleFbsCatalogGuard(self, store, receipt, fbs)
        with warehouse_functional_job_lock(self.runtime.runtime_dir) as metrics:
            token = str(metrics['owner_token'])
            self._cycle_drain_facility_activations(token)
            run_id = self.warehouse_update_journal.start(trigger_source='cycle', scheduled_for=receipt['slot_utc'], owner_token=token)
            item = next(i for i in receipt['stages'] if i['stage'] == 'warehouse')
            item['durable_ref'] = run_id
            store.write(receipt)  # Persist domain association before effects.
            try:
                result = self._handle_owned_warehouse_manual_sync_request(owner_token=token, durable_run_id=run_id,
                    before_capture=catalog_guard.check, before_plan=catalog_guard.before_plan)
            except BaseException as exc:
                if not isinstance(exc, Exception):
                    self.warehouse_update_journal.finish(run_id, status='interrupted', error='cycle_cancelled', owner_token=token)
                raise
        accounting = result.get('fbs_snapshot_accounting') or {}
        active = result.get('active_version') or {}
        finance = result.get('wb_finance_cost_recalculation') or {}
        economics = result.get('functional_economics_publication') or {}
        valuation = result.get('wb_valuation') or {}
        pending_warnings = tuple(
            {'source_key': 'fbo_supply_lifecycle', 'policy': pending['reason'],
             'supply_id': pending['supply_id'], 'quantity': str(pending['quantity']),
             'facility_id': pending['facility_id'], 'date': receipt['business_date']}
            for pending in valuation.get('pending_ff_dispatches', []))
        if result.get('status') == 'degraded':
            proof = self._cycle_unavailable_accounting_proof(receipt, run_id, result)
            return replace(proof, warnings=proof.warnings + pending_warnings)
        if (result.get('status') != 'success' or not active.get('version_id')
                or accounting.get('status') != 'published' or accounting.get('ready_obligation') != 'complete'
                or not accounting.get('operation_id') or not economics.get('plan_fingerprint')
                or finance.get('status') not in {'already_current', 'applied'} or not finance.get('fingerprint')):
            raise CycleStageFailure('warehouse_downstream_proof_missing')
        with readonly(self.runtime.db_path) as conn:
            run = conn.execute('SELECT status,functional_version_id FROM sheet_vitrina_v1_warehouse_update_runs WHERE run_id=?', (run_id,)).fetchone()
            phases = {row[0]: row[1] for row in conn.execute('SELECT phase_key,status FROM sheet_vitrina_v1_warehouse_update_phases WHERE run_id=?', (run_id,))}
            stocks = conn.execute('SELECT snapshot_id,pagination_complete,raw_rows_digest FROM sheet_vitrina_v1_warehouse_wb_snapshots WHERE version_id=?', (active['version_id'],)).fetchall()
            current = conn.execute('SELECT version_id FROM sheet_vitrina_v1_warehouse_functional_active WHERE slot=1').fetchone()
        book, version = load(self.runtime.runtime_dir)
        snapshot = (book or {}).get('state', {}).get('periods', {}).get(receipt['business_date'], {}).get('snapshot', {})
        if (not run or run['status'] != 'success' or run['functional_version_id'] != active['version_id']
                or phases != {name: 'success' for name in PHASES} or not current or current[0] != active['version_id']
                or len(stocks) != 1 or not stocks[0]['pagination_complete'] or not stocks[0]['raw_rows_digest']
                or version != accounting['version'] or snapshot.get('id') != fbs['fbs_generation']
                or snapshot.get('digest') != fbs['fbs_digest']):
            raise CycleStageFailure('warehouse_generation_or_journal_changed')
        valuation_warnings = []
        for key, policy in (('missing', 'cost_unavailable'), ('provisional', 'provisional_fbs_valuation')):
            for row in valuation.get(key, []):
                valuation_warnings.append({'source_key': 'warehouse_valuation', 'policy': policy,
                    'nm_id': str(row['nm_id']), 'date': receipt['business_date']})
                if row.get('fbo_intake_discrepancy'):
                    gap = row['fbo_intake_discrepancy']
                    valuation_warnings[-1].update({k: str(v) for k, v in {**row['components'], **gap}.items()
                                                   if k != 'supply_ids'})
                    valuation_warnings[-1]['supply_ids'] = ','.join(gap['supply_ids'])
        return StageProof({'warehouse_run': run_id, 'functional_version': active['version_id'],
            'fbo_snapshot': stocks[0]['snapshot_id'], 'fbo_digest': stocks[0]['raw_rows_digest'],
            'fbs_book': version, 'fbs_ready_operation': accounting['operation_id'],
            'economics_fingerprint': economics['plan_fingerprint'], 'weekly_cost_fingerprint': finance['fingerprint']},
            tuple(valuation_warnings) + pending_warnings)

    def _cycle_unavailable_accounting_proof(self, receipt, run_id, result):
        from packages.application.sheet_vitrina_v1_cycle import StageProof, CycleStageFailure
        from packages.application.ready_publication import readonly
        from packages.application.fbs_accounting_runtime import load
        from packages.application.warehouse_update_journal import PHASES
        accounting = result.get("fbs_snapshot_accounting") or {}
        active = result.get("active_version") or {}
        book, version = load(self.runtime.runtime_dir)
        open_days = sorted(day for day, period in (book or {}).get("state", {}).get("periods", {}).items()
                           if period.get("status") == "open")
        if (accounting.get("status") != "unavailable" or accounting.get("reason") != "incomplete_period_cannot_close"
                or not version or version != accounting.get("version") or not book.get("active")
                or book.get("publication_error", {}).get("reason") != accounting["reason"]
                or not open_days or open_days[0] != accounting.get("blocked_date")
                or not active.get("version_id")):
            raise CycleStageFailure("warehouse_accounting_invalidation_unproven")
        with readonly(self.runtime.db_path) as conn:
            run = conn.execute("SELECT status,functional_version_id FROM sheet_vitrina_v1_warehouse_update_runs WHERE run_id=?", (run_id,)).fetchone()
            phases = {row[0]: row[1] for row in conn.execute("SELECT phase_key,status FROM sheet_vitrina_v1_warehouse_update_phases WHERE run_id=?", (run_id,))}
            current = conn.execute("SELECT version_id FROM sheet_vitrina_v1_warehouse_functional_active WHERE slot=1").fetchone()
            stocks = conn.execute("SELECT snapshot_id,pagination_complete,raw_rows_digest,snapshot_date FROM sheet_vitrina_v1_warehouse_wb_snapshots WHERE version_id=?", (active["version_id"],)).fetchall()
        expected_phases = {name: "success" for name in PHASES}
        from packages.application.warehouse_update_journal import COMPLETION_PHASES
        expected_phases.update(functional_publication="degraded", dependent_replay_economics="skipped")
        expected_phases.update({name: "skipped" for name in COMPLETION_PHASES})
        if (not run or run["status"] != "degraded" or run["functional_version_id"] != active["version_id"]
                or phases != expected_phases or not current or current[0] != active["version_id"]
                or len(stocks) != 1 or not stocks[0]["pagination_complete"] or not stocks[0]["raw_rows_digest"]
                or stocks[0]["snapshot_date"] != receipt["business_date"]):
            raise CycleStageFailure("warehouse_degraded_generation_or_journal_changed")
        return StageProof({"warehouse_run": run_id, "functional_version": active["version_id"],
            "fbo_snapshot": stocks[0]["snapshot_id"], "fbo_digest": stocks[0]["raw_rows_digest"],
            "fbs_book": version, "fbs_accounting_status": "unavailable",
            "fbs_accounting_reason": accounting["reason"], "fbs_accounting_blocked_date": open_days[0]},
            ({"source_key": "fbs_accounting", "policy": "unavailable_costs_dependents_skipped",
              "reason": accounting["reason"], "date": open_days[0]},))

    def _cycle_daily_projection(self):
        from apps.wb_finance_daily import _worker_lock
        from packages.application.sheet_vitrina_v1_cycle import StageProof, CycleStageFailure, daily_report_proof
        from packages.application.ready_publication import canonical, digest
        with _worker_lock(self.runtime.runtime_dir) as acquired:
            if not acquired:
                raise CycleStageFailure('daily_projection_busy')
            # The Moscow reporting day can change inside one business day.
            # Pin only the lower bound, never the data or the business clock.
            from packages.application.wb_finance_daily import closed_daily_dates
            displayed = closed_daily_dates(self.now_factory())
            first = displayed[0].isoformat()
            result = self.wb_finance_daily_block.repair_visible_projections(_cycle_first=first)
            if result['status'] != 'ok':
                raise CycleStageFailure('daily_projection_not_current')
            days = result['days']
            known = {item['day'] for item in days}
            missing = [{'source_key': 'canonical_finance_daily', 'date': day.isoformat(), 'policy': 'official_missing', 'status': 'missing', 'accepted': False}
                for day in displayed if day.isoformat() not in known]
            proof = daily_report_proof(self.wb_finance_daily_block, payload=result)
            return StageProof({'daily_projection_first': first, 'daily_projection_digest': digest(canonical(days)),
                'daily_projection_report_proofs': proof.versions['daily_report_proofs']}, proof.warnings + tuple(missing))

    def _cycle_validate_predecessors(self, finance, fbs, material, *, daily_days=None):
        from packages.application.sheet_vitrina_v1_cycle import CycleStageFailure, finance_raw_proof, require_cycle_business_date
        from packages.application.official_fbs_stock_read import read_complete_official_fbs_stock
        from packages.application.ready_publication import readonly
        current = finance_raw_proof(self)
        if any(current[key] != finance[key] for key in current):
            raise CycleStageFailure('cycle_finance_source_changed')
        observed_now = self.now_factory()
        if fbs.get('fbs_business_date'):
            require_cycle_business_date(fbs['fbs_business_date'], observed_now)
        with readonly(self.runtime.db_path) as conn:
            stock = read_complete_official_fbs_stock(conn, universe=None,
                day=current_business_date_iso(observed_now), now=observed_now)
        if stock['generation_id'] != fbs['fbs_generation'] or stock['generation_digest'] != fbs['fbs_digest']:
            raise CycleStageFailure('cycle_fbs_generation_changed')

        from packages.application.fbs_accounting_runtime import load
        from packages.application.ready_publication import canonical, digest
        with readonly(self.runtime.db_path) as conn:
            active = conn.execute('SELECT version_id FROM sheet_vitrina_v1_warehouse_functional_active WHERE slot=1').fetchone()
        _, version = load(self.runtime.runtime_dir)
        days = self.wb_finance_daily_block.build_daily_payload(
            _cycle_first=material.get('daily_projection_first'))['days'] if daily_days is None else daily_days
        if (not active or active[0] != material['functional_version'] or version != material['fbs_book']
                or digest(canonical(days)) != material['daily_projection_digest']):
            raise CycleStageFailure('cycle_material_version_changed')

    def _cycle_publish_ready(self, plan, *, execution_mode=EXECUTION_MODE_AUTO_DAILY):
        from packages.application.sheet_vitrina_v1_cycle import StageProof, CycleStageFailure, require_cycle_business_date
        day = next(slot.column_date for slot in plan.temporal_slots if slot.slot_key == 'today_current')
        before_publication = lambda _now: require_cycle_business_date(day, self.now_factory())
        current = self.runtime.load_current_state()
        expected = self.runtime.prepare_sheet_vitrina_ready_publication(bundle_version=current.bundle_version, as_of_date=plan.as_of_date)
        started = self.activated_at_factory()
        diagnostics = _new_operator_refresh_diagnostics(job_id=SHEET_OPERATOR_JOB_ID.get(), execution_mode=execution_mode, started_at=started)
        phase = _start_operator_phase('build_plan_total', started_at=started)
        result = self._publish_sheet_refresh_plan(plan=plan, current_state=current, expected_ready=expected, emit=_noop_log,
            execution_mode=execution_mode, refresh_diagnostics=diagnostics, build_plan_phase=phase,
            refresh_started_at=started, refresh_started_perf=time.perf_counter(),
            before_publication=before_publication)
        if (result.get('status') != 'success' or result.get('semantic_status') not in {'success', 'warning', 'error'}
                or not result.get('publication_operation_id') or not result.get('publication_attempt_id')):
            raise CycleStageFailure('final_ready_publication_unproven')
        versions = {key: str(result.get(key) or '') for key in ('snapshot_id','plan_version','bundle_version','as_of_date','refreshed_at','publication_operation_id','publication_attempt_id')}
        versions['ready_fingerprint'] = self.runtime.prepare_sheet_vitrina_ready_publication(
            bundle_version=versions['bundle_version'], as_of_date=versions['as_of_date']).fingerprint
        self._cycle_verify_ready(versions)
        versions['ready_semantic_status'] = result['semantic_status']
        warnings = () if result['semantic_status'] == 'success' else ({'source_key': 'final_ready',
            'policy': 'truthful_report_degraded', 'semantic_status': result['semantic_status']},)
        return versions, StageProof(versions, warnings)

    def _cycle_publish_dated_ready(self, plan, *, retained_only=False, expected_business_date=None):
        from packages.application.sheet_vitrina_v1_cycle import StageProof, CycleStageFailure, require_cycle_business_date
        from packages.application.sheet_vitrina_v1_live_plan import bind_local_derive_publication
        require_heavy_owner(self.runtime.runtime_dir)
        day = expected_business_date or current_business_date_iso(self.now_factory())
        before_publication = lambda _now: require_cycle_business_date(day, self.now_factory())
        before_publication(None)
        state = self.runtime.load_current_state()
        expected = self.runtime.prepare_sheet_vitrina_ready_publication(
            bundle_version=state.bundle_version, as_of_date=plan.as_of_date)
        state, expected = bind_local_derive_publication(self.runtime, plan, state, expected)
        refreshed = self.refreshed_at_factory()
        previous, previous_time = _load_existing_ready_snapshot_for_preservation(self.runtime, as_of_date=plan.as_of_date)
        if not retained_only:
            plan = _with_full_refresh_metadata(plan, refreshed_at=refreshed, previous_plan=previous,
                previous_refreshed_at=previous_time, business_date=current_business_date_iso(self.now_factory()), runtime=self.runtime)
        result = self.runtime.save_sheet_vitrina_ready_snapshot(current_state=state, refreshed_at=refreshed,
            plan=plan, expected=expected, build_inputs=dict(plan.metadata or {}).get('publication_inputs'),
            _retained_closed_replay=retained_only, _before_publication=before_publication)
        result = {key: getattr(result, key, '') for key in
            ('snapshot_id','plan_version','bundle_version','as_of_date','refreshed_at','publication_operation_id','publication_attempt_id','semantic_status')}
        if (result['semantic_status'] == 'error' and not retained_only) or not result.get('publication_operation_id') or not result.get('publication_attempt_id'):
            raise CycleStageFailure('dated_ready_publication_unproven')
        versions = {key: str(result.get(key) or '') for key in
            ('snapshot_id','plan_version','bundle_version','as_of_date','refreshed_at','publication_operation_id','publication_attempt_id')}
        versions['ready_fingerprint'] = self.runtime.prepare_sheet_vitrina_ready_publication(
            bundle_version=versions['bundle_version'], as_of_date=versions['as_of_date']).fingerprint
        self._cycle_verify_ready(versions)
        warnings = () if not retained_only or result['semantic_status'] == 'success' else ({
            'code': 'dated_ready_report_degraded', 'date': plan.as_of_date,
            'policy': 'truthful_report_degraded', 'semantic_status': result['semantic_status']},)
        return versions, StageProof(versions, warnings)

    def _cycle_verify_ready(self, versions):
        from packages.application.sheet_vitrina_v1_cycle import CycleStageFailure
        plan = self.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=versions['as_of_date'])
        if (plan is None or plan.snapshot_id != versions['snapshot_id'] or plan.plan_version != versions['plan_version']
                or self.runtime.load_current_state().bundle_version != versions['bundle_version']):
            raise CycleStageFailure('cycle_ready_changed')
        expected = self.runtime.prepare_sheet_vitrina_ready_publication(bundle_version=versions['bundle_version'], as_of_date=versions['as_of_date'])
        from packages.application.ready_publication import readonly, publication_status, digest
        publication = publication_status(self.runtime.db_path, operation_id=versions['publication_operation_id'],
            attempt_id=versions['publication_attempt_id'])
        with readonly(self.runtime.db_path) as conn:
            row = conn.execute('SELECT refreshed_at FROM sheet_vitrina_v1_ready_snapshots WHERE bundle_version=? AND as_of_date=?',
                (versions['bundle_version'], versions['as_of_date'])).fetchone()
        if (not expected.exists or expected.fingerprint != versions['ready_fingerprint']
                or not row or row[0] != versions['refreshed_at'] or not publication
                or publication['state'] != 'complete' or publication['after_digest'] != digest(expected.plan_json)):
            raise CycleStageFailure('cycle_ready_receipt_changed')
        from packages.application.wb_bot_status import confirm_publication
        confirm_publication(plan)

    def _cycle_owned_worker_identity(self, receipt):
        """Live cycle authority, shared by history and the derived-only tail."""
        from packages.application.business_data_procedure_admission import already_admitted
        from packages.application.sheet_vitrina_v1_cycle import CycleStageFailure
        from packages.application.web_vitrina_snapshot_admission import process_identity
        heavy = require_heavy_owner(self.runtime.runtime_dir)
        job_id = SHEET_OPERATOR_JOB_ID.get()
        job = self.operator_jobs.get(job_id)
        identity = process_identity(os.getpid())
        if (heavy.operation != 'cycle' or not already_admitted(self.runtime.runtime_dir)
                or not identity or receipt.get('owner_pid') != os.getpid()
                or receipt.get('process_identity') != identity
                or job_id != receipt.get('job_id') or not job
                or job['operation'] != 'cycle' or job['status'] != 'running'
                or self.operator_jobs._threads.get(job_id) is not threading.current_thread()):
            raise CycleStageFailure('cycle_derived_owner_mismatch')
        return dict(job_id=job_id, operation='cycle', pid=os.getpid(), identity=identity)

    def _cycle_history(self, config, receipt, ready, *, backfill_dates=(), closed_receipt=None, historical_receipt=None,
                       before_child=None):
        from apps.web_vitrina_history_candidate_build import build_owned_cycle_history
        from packages.application.sheet_vitrina_v1_cycle import StageProof, CycleStageFailure
        owner = RegistryUploadHttpEntrypoint._cycle_owned_worker_identity(self, receipt)
        self._cycle_verify_ready(ready)
        policy_receipt = supplier_receipt = supplier_material = None
        if (historical_receipt is None and hasattr(self.runtime, 'db_path')
                and receipt.get('final_versions', {}).get('fbs_accounting_status') != 'unavailable'):
            from packages.application.operator_policy_history import pending as pending_policy_history
            from packages.application.operator_supplier_history import pending as pending_supplier_history
            # One native dated publication owner per pass: FF, policy, supplier.
            with warehouse_functional_job_lock(self.runtime.runtime_dir):
                policy_receipt = pending_policy_history(self.runtime, now=self.now_factory())
                if policy_receipt is None:
                    materials = receipt.get('final_versions')
                    if materials is not None:
                        from packages.application.operator_supplier_history_cycle_material import source_predecessors
                        finance, fbs = source_predecessors(receipt)
                        self._cycle_validate_predecessors(finance, fbs, materials)
                    supplier_receipt = pending_supplier_history(self.runtime, now=self.now_factory())
                    if supplier_receipt is not None and materials is not None:
                        from packages.application.operator_supplier_history_cycle_material import prepare_supplier_material
                        supplier_material = prepare_supplier_material(self, receipt, supplier_receipt)
        dated_options = {}
        dated_receipt = policy_receipt if policy_receipt is not None else supplier_receipt
        if dated_receipt is not None:
            from datetime import timedelta
            from packages.business_time import current_business_date_iso
            yesterday = (datetime.fromisoformat(current_business_date_iso(self.now_factory())) - timedelta(days=1)).date().isoformat()
            backfill_dates = tuple(sorted(set(backfill_dates) | {day for day in dated_receipt.publication_dates() if day < yesterday}))
            dated_options['policy_receipt' if policy_receipt is not None else 'supplier_receipt'] = dated_receipt
        if before_child is not None:
            # Ready/receipt validation above may allocate large temporary
            # operands again. Reclaim them after validation, before overlap
            # with the fixed child; the existing cycle owns persistence.
            before_child()
        proof = build_owned_cycle_history(runtime=self.runtime, config=config, cycle_owner=owner, now=self.now_factory(),
            backfill_dates=backfill_dates, closed_receipt=closed_receipt, historical_receipt=historical_receipt, **dated_options)
        if dated_receipt is None:
            self._cycle_verify_ready(ready)
        else:
            dated_receipt.validate_sources_readonly(now=self.now_factory())
        if supplier_receipt is not None:
            from apps.warehouse_functional_runner import _recalculate_downstream_finance_cost
            from packages.application.ready_publication import canonical
            # The fixed History child is reaped before reacquiring the native
            # book owner. Finance and each supplier parent still prove their
            # own exact dependencies through the existing native consumer.
            with warehouse_functional_job_lock(self.runtime.runtime_dir):
                sources_before = supplier_receipt.validate_sources_readonly(now=self.now_factory())
                manifest, diagnostics = supplier_receipt._read()
                history_ack = diagnostics.get('supplier_history_ack')
                if not (history_ack and history_ack.get('manifest_digest') == manifest['manifest_digest']
                        and set(history_ack.get('native', {})) == set(supplier_receipt.publication_dates())):
                    raise CycleStageFailure('supplier_history_completion_ack_missing')
                completion = _recalculate_downstream_finance_cost(self.runtime, now=self.now_factory())
                if not (completion.get('status') in {'applied', 'already_current'}
                        and completion.get('non_target_preserved') is True
                        and completion.get('post_verify_stale_week_count') == 0
                        and completion.get('accounting_version_unchanged') is True
                        and completion.get('source_advanced_after_apply') is not True):
                    raise CycleStageFailure('supplier_history_finance_unproven')
                if supplier_receipt.validate_sources_readonly(now=self.now_factory()) != sources_before:
                    raise CycleStageFailure('supplier_history_completion_source_changed')
                if supplier_material is not None:
                    supplier_material.attest(supplier_receipt, proof, history_ack, completion)
                    proof['supplier_material'] = canonical(supplier_material.publication())
            proof['supplier_completion'] = canonical(completion)
        if historical_receipt is not None:
            from packages.application.fbs_accounting_historical_cycle import finalize
            # The History context has exited and its fixed child is reaped.
            # Genuine job admission excludes overlap with the next warehouse.
            with warehouse_functional_job_lock(self.runtime.runtime_dir):
                completion=finalize(self.runtime,config=config,now=self.now_factory())
            from packages.application.ready_publication import canonical
            proof['historical_completion']=canonical(completion)
        return StageProof({'history_' + key: str(value) for key,value in proof.items()},
                          supplier_material=supplier_material)

    def _cycle_stock_monitor_tail(self, store, receipt):
        """Best effort under the existing worker lease; never masks core failure.

        The independent diagnostic is not a stage proof or final-version operand.
        Repeat reads of a terminal cycle cannot start this producer again.
        """
        if ('stock_monitor_tail' in receipt or
                receipt.get('status') not in {'complete', 'degraded', 'failed', 'interrupted'}):
            return
        try:
            RegistryUploadHttpEntrypoint._cycle_owned_worker_identity(self, receipt)
        except BaseException:
            # No file writes or source work without live worker authority.
            return
        diagnostic = {'status': 'retained', 'snapshots': []}
        try:
            publication = StockMonitorJobs(
                service=StockMonitorService(runtime=self.runtime, now_factory=self.now_factory),
                operator_jobs=self.operator_jobs,
            ).refresh_cycle()
            snapshots = publication['snapshots']
            if not isinstance(snapshots, list) or not 1 <= len(snapshots) <= 2:
                raise ValueError('monitor_tail_diagnostic_contract')
            bounded = []
            for item in snapshots:
                days = item['period_days']
                if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 3650:
                    raise ValueError('monitor_tail_diagnostic_contract')
                if item['status'] not in {'published', 'retained'}:
                    raise ValueError('monitor_tail_diagnostic_contract')
                bounded.append({'period_days': days, 'status': item['status'],
                    **{key: str(item[key])[:128] for key in
                        ('snapshot_id', 'generated_at', 'error_code') if key in item}})
            diagnostic.update(status='published' if all(item['status']=='published' for item in bounded) else 'retained',
                              snapshots=bounded)
        except BaseException as exc:
            # No exception text: a provider error may include private payloads.
            diagnostic['error_code'] = type(exc).__name__[:128]
        try:
            diagnostic['attempted_at'] = str(store.timestamp_factory())[:64]
            receipt['stock_monitor_tail'] = diagnostic
            store.write(receipt)
        except BaseException:
            # The core terminal receipt has already been persisted by run_cycle.
            # A failed diagnostic write cannot replace its error or success.
            pass

    def start_sheet_refresh_job(
        self,
        as_of_date: str | None = None,
        *,
        auto_load: bool = False,
    ) -> dict[str, Any]:
        from packages.application.business_data_cycle_dispatch import legacy_refusal
        managed = legacy_refusal(self.runtime.runtime_dir)
        if managed is not None:
            return managed
        active_job = self.operator_jobs.active_job(
            operations=("auto_update", "refresh", "refresh_group", "cycle"),
        )
        if active_job:
            return {
                **active_job,
                "already_running_job_id": str(active_job.get("job_id") or ""),
                "single_flight": True,
            }
        return self.operator_jobs.start(
            operation="auto_update" if auto_load else "refresh",
            runner=(
                (lambda log: self._run_sheet_auto_update(as_of_date=as_of_date, log=log))
                if auto_load
                else (lambda log: self._run_sheet_refresh(as_of_date=as_of_date, log=log))
            ),
        )

    def start_sheet_auto_refresh_job(
        self,
        as_of_date: str | None = None,
        *,
        schedule_id: str = "",
        due_at: str = "",
        trigger_source: str = "scheduled",
    ) -> dict[str, Any]:
        from packages.application.business_data_cycle_dispatch import legacy_refusal
        managed = legacy_refusal(self.runtime.runtime_dir)
        if managed is not None:
            return managed
        if str(trigger_source or "").strip() == SHEET_VITRINA_HEALTH_CANDIDATE_TRIGGER:
            # The 06:30 health candidate is deliberately outside the operator's
            # 10/13/16/19/22 schedule ledger.  It still uses the canonical full
            # auto-update runner, single-flight lock and ready/history writer.
            return self.start_sheet_refresh_job(as_of_date=as_of_date, auto_load=True)
        if _is_night_refresh_experiment_trigger(trigger_source):
            active_job = self.operator_jobs.active_job(
                operations=("auto_update", "refresh", "refresh_group", "cycle"),
            )
            if active_job:
                return self._skip_night_refresh_experiment_for_active_job(
                    trigger_source=trigger_source,
                    active_job=active_job,
                )
        # This resolver may persist missed-slot metadata. Reserve before it,
        # then transfer the same actual lease to the async worker, without
        # entering/binding it in the dispatching thread.
        heavy = HeavyAdmissionLease(self.runtime.runtime_dir, operation='auto_update', independent=True)
        try:
            resolved_schedule_id, resolved_due_at = self._resolve_auto_refresh_schedule_context(
                schedule_id=schedule_id, due_at=due_at)
        except BaseException:
            heavy.close()
            raise
        runner = (lambda log: self._run_sheet_scheduled_auto_update(
            schedule_id=resolved_schedule_id, due_at=resolved_due_at,
            trigger_source=trigger_source or 'scheduled', log=log)) if resolved_schedule_id else (
                lambda log: self._run_sheet_auto_update(as_of_date=as_of_date, log=log))
        return self.operator_jobs.start(operation='auto_update', runner=runner, _heavy_lease=heavy)

    def _skip_night_refresh_experiment_for_active_job(
        self,
        *,
        trigger_source: str,
        active_job: Mapping[str, Any],
    ) -> dict[str, Any]:
        active_job_id = str(active_job.get("job_id") or "")
        staleness = _active_job_staleness_payload(active_job, now=self.activated_at_factory())
        reason = (
            "Night experiment slot retained for bounded retry because canonical Web Vitrina "
            f"job {active_job_id or 'unknown'} is still active."
        )
        return {
            "status": "skipped",
            "operation": "auto_update",
            "trigger_source": trigger_source,
            "reason": reason,
            "blocker": reason,
            "already_running_job_id": active_job_id,
            "retryable": True,
            "due_preserved": True,
            **staleness,
            "active_job": dict(active_job),
        }

    def start_sheet_scheduled_auto_update_job(
        self,
        *,
        schedule_id: str,
        due_at: str = "",
        trigger_source: str = "scheduled",
    ) -> dict[str, Any]:
        from packages.application.business_data_cycle_dispatch import legacy_refusal
        managed = legacy_refusal(self.runtime.runtime_dir)
        if managed is not None:
            return managed
        self.sheet_auto_refresh_schedules_block.get_schedule(schedule_id)
        if _is_scheduled_auto_refresh_trigger(trigger_source):
            active_job = self.operator_jobs.active_job(
                operations=("auto_update", "refresh", "refresh_group", "cycle"),
            )
            if active_job:
                return self._skip_sheet_scheduled_auto_update_for_active_job(
                    schedule_id=schedule_id,
                    due_at=due_at,
                    trigger_source=trigger_source,
                    active_job=active_job,
                )
        return self.operator_jobs.start(
            operation="auto_update",
            runner=lambda log: self._run_sheet_scheduled_auto_update(
                schedule_id=schedule_id,
                due_at=due_at,
                trigger_source=trigger_source or "scheduled",
                log=log,
            ),
        )

    @_heavy_http_method
    def handle_sheet_auto_refresh_request(
        self,
        as_of_date: str | None = None,
        *,
        schedule_id: str = "",
        due_at: str = "",
        trigger_source: str = "scheduled",
    ) -> dict[str, Any]:
        from packages.application.business_data_cycle_dispatch import legacy_refusal
        managed = legacy_refusal(self.runtime.runtime_dir)
        if managed is not None:
            return managed
        resolved_schedule_id, resolved_due_at = self._resolve_auto_refresh_schedule_context(
            schedule_id=schedule_id,
            due_at=due_at,
        )
        if resolved_schedule_id:
            return self.handle_sheet_scheduled_auto_update_request(
                schedule_id=resolved_schedule_id,
                due_at=resolved_due_at,
                trigger_source=trigger_source or "scheduled",
            )
        return self.handle_sheet_refresh_request(as_of_date=as_of_date, auto_load=True)

    def _resolve_auto_refresh_schedule_context(
        self,
        *,
        schedule_id: str,
        due_at: str,
    ) -> tuple[str, str]:
        normalized_schedule_id = str(schedule_id or "").strip()
        if normalized_schedule_id:
            self.sheet_auto_refresh_schedules_block.get_schedule(normalized_schedule_id)
            return normalized_schedule_id, str(due_at or "").strip()
        due = sorted(
            self.sheet_auto_refresh_schedules_block.due_schedules(now=self.now_factory()),
            key=lambda item: str(item[1] or ""),
        )
        if not due:
            return "", ""
        if len(due) > 1:
            for missed_schedule, missed_due_at in due[:-1]:
                missed_schedule_id = str(missed_schedule.get("id") or "")
                if missed_schedule_id:
                    self.sheet_auto_refresh_schedules_block.mark_due_skipped(
                        missed_schedule_id,
                        due_at=str(missed_due_at or ""),
                        reason="missed because a later auto-refresh due slot was selected for this raw auto_refresh call",
                        trigger_source="raw_auto_refresh_missed_due",
                    )
        schedule, resolved_due_at = due[-1]
        return str(schedule.get("id") or ""), str(resolved_due_at or "")

    def _skip_sheet_scheduled_auto_update_for_active_job(
        self,
        *,
        schedule_id: str,
        due_at: str,
        trigger_source: str,
        active_job: Mapping[str, Any],
    ) -> dict[str, Any]:
        active_job_id = str(active_job.get("job_id") or "")
        staleness = _active_job_staleness_payload(active_job, now=self.activated_at_factory())
        reason = (
            "Слот расписания пропущен: предыдущее автообновление"
            + (f" job_id={active_job_id}" if active_job_id else "")
            + " ещё выполняется."
        )
        if staleness.get("active_job_stale"):
            reason += " Active job stale; due slot сохранён для retry и требует recovery/restart вместо silent consume."
        auto_schedule = self.sheet_auto_refresh_schedules_block.get_schedule(schedule_id)
        return {
            "status": "skipped",
            "operation": "auto_update",
            "schedule_id": schedule_id,
            "due_at": due_at,
            "trigger_source": trigger_source or "scheduled",
            "reason": reason,
            "blocker": reason,
            "already_running_job_id": active_job_id,
            "retryable": True,
            "due_preserved": True,
            **staleness,
            "active_job": dict(active_job),
            "auto_schedule": auto_schedule,
        }

    def start_sheet_load_job(self, as_of_date: str | None = None) -> dict[str, Any]:
        del as_of_date
        raise LegacyGoogleSheetsContourArchivedError(LEGACY_GOOGLE_SHEETS_ARCHIVE_MESSAGE)

    def start_sheet_source_group_refresh_job(
        self,
        *,
        source_group_id: str,
        as_of_date: str | None = None,
        health_recovery: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        from packages.application.business_data_cycle_dispatch import legacy_refusal
        managed = legacy_refusal(self.runtime.runtime_dir)
        if managed is not None:
            return managed
        normalized_group_id = _normalize_source_group_id(source_group_id)
        source_keys = set(_source_group_config(normalized_group_id)["source_keys"])
        if not source_keys.intersection(_active_web_vitrina_source_keys()):
            raise ValueError(
                f"source group {normalized_group_id!r} is a technical archive and cannot refresh the active vitrina"
            )
        active_job = self.operator_jobs.active_job(
            operations=("auto_update", "refresh", "refresh_group", "cycle"),
        )
        if active_job:
            return {
                **active_job,
                "already_running_job_id": str(active_job.get("job_id") or ""),
                "single_flight": True,
            }
        now = self.now_factory()
        selected_as_of_date = _resolve_group_refresh_selected_date(as_of_date, now=now)
        available_dates = self.web_vitrina_block.list_materialized_readable_dates(descending=False)
        if normalized_group_id == OWN_PRODUCT_CAPITAL_SOURCE_GROUP_ID:
            available_dates = sorted(
                set(available_dates)
                | set(
                    self.runtime.list_sheet_vitrina_ready_snapshot_dates_any_bundle(
                        descending=False
                    )
                )
            )
        if selected_as_of_date not in set(available_dates):
            available_text = (
                f"{available_dates[0]}..{available_dates[-1]}"
                if available_dates
                else "нет доступных дат"
            )
            raise ValueError(
                f"Дата {selected_as_of_date} недоступна для обновления группы; "
                f"доступный период: {available_text}"
            )
        target_snapshot_as_of_date = _target_snapshot_as_of_date_for_group_refresh(
            selected_as_of_date,
            now=now,
        )
        def runner(log: OperatorLogEmitter) -> dict[str, Any]:
            return self._run_sheet_source_group_refresh(
                source_group_id=normalized_group_id,
                selected_as_of_date=selected_as_of_date,
                target_snapshot_as_of_date=target_snapshot_as_of_date,
                log=log,
            )

        if health_recovery:
            recovery_context = dict(health_recovery)

            def runner(log: OperatorLogEmitter) -> dict[str, Any]:
                return self._run_sheet_health_recovery(
                    source_group_id=normalized_group_id,
                    selected_as_of_date=selected_as_of_date,
                    target_snapshot_as_of_date=target_snapshot_as_of_date,
                    recovery_context=recovery_context,
                    log=log,
                )
        return self.operator_jobs.start(
            operation="refresh_group",
            runner=runner,
        )

    def handle_sheet_web_vitrina_health_request(self) -> dict[str, Any]:
        surface = build_web_vitrina_health_operator_surface(
            runtime=self.runtime,
            now=self.now_factory(),
        )
        preview = surface.get("recovery_preview") or {}
        for action in preview.get("actions") or []:
            fingerprint = str(action.get("action_fingerprint") or "")
            receipt = self.runtime.load_sheet_vitrina_health_recovery_receipt(fingerprint)
            if not receipt:
                action["submission"] = {"submitted": False}
                continue
            submission: dict[str, Any] = {
                "submitted": True,
                "job_id": str(receipt.get("job_id") or ""),
                "created_at": str(receipt.get("created_at") or ""),
            }
            try:
                job = self.operator_jobs.get(submission["job_id"])
            except ValueError:
                submission["status"] = "status_unavailable"
            else:
                submission["status"] = str(job.get("status") or "")
            action["submission"] = submission
        return surface

    def handle_sheet_web_vitrina_health_recovery_start_request(
        self,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        required = {
            "observation_id": str(payload.get("observation_id") or "").strip(),
            "plan_fingerprint": str(payload.get("plan_fingerprint") or "").strip(),
            "action_fingerprint": str(payload.get("action_fingerprint") or "").strip(),
            "source_group_id": str(payload.get("source_group_id") or "").strip(),
            "target_date": str(payload.get("target_date") or "").strip(),
        }
        if any(not value for value in required.values()):
            raise ValueError("health recovery requires exact observation, plan, action, group and date")
        with self._health_recovery_lock:
            existing = self.runtime.load_sheet_vitrina_health_recovery_receipt(
                required["action_fingerprint"]
            )
            if existing:
                if any(
                    str(existing.get(key) or "") != required[request_key]
                    for key, request_key in (
                        ("observation_id", "observation_id"),
                        ("plan_fingerprint", "plan_fingerprint"),
                        ("source_group_id", "source_group_id"),
                        ("target_date", "target_date"),
                    )
                ):
                    raise SheetVitrinaHealthRecoveryConflict(
                        "recovery_fingerprint_identity_mismatch",
                        "Этот fingerprint уже связан с другим точечным планом. Повтор запрещён; обновите страницу.",
                        details={"submitted": True},
                    )
                job_id = str(existing.get("job_id") or "")
                try:
                    job = self.operator_jobs.get(job_id)
                except ValueError as exc:
                    raise SheetVitrinaHealthRecoveryConflict(
                        "recovery_already_submitted_status_unavailable",
                        "Этот точечный запуск уже был принят; его transient-статус недоступен после перезапуска. Обновите витрину.",
                        details={"job_id": job_id, "submitted": True},
                    ) from exc
                return {
                    **job,
                    "idempotent_replay": True,
                    "health_recovery": {
                        "source_group_id": required["source_group_id"],
                        "target_date": required["target_date"],
                        "action_fingerprint": required["action_fingerprint"],
                    },
                }
            surface = self.handle_sheet_web_vitrina_health_request()
            latest = surface.get("latest_observation") or {}
            preview = surface.get("recovery_preview") or {}
            if not bool((surface.get("morning_cycle") or {}).get("pair_complete")):
                raise SheetVitrinaHealthRecoveryConflict(
                    "morning_cycle_observing",
                    "Точечное восстановление доступно после штатной пары 06:30/07:30.",
                )
            if (
                str(latest.get("observation_id") or "") != required["observation_id"]
                or str(preview.get("plan_fingerprint") or "") != required["plan_fingerprint"]
            ):
                raise SheetVitrinaHealthRecoveryConflict(
                    "stale_health_plan",
                    "План здоровья изменился. Обновите страницу и проверьте новый предпросмотр.",
                )
            action = next(
                (
                    item
                    for item in preview.get("actions") or []
                    if str(item.get("action_fingerprint") or "") == required["action_fingerprint"]
                ),
                None,
            )
            if not action or (
                str(action.get("source_group_id") or "") != required["source_group_id"]
                or str(action.get("target_date") or "") != required["target_date"]
            ):
                raise SheetVitrinaHealthRecoveryConflict(
                    "stale_health_action",
                    "Действие больше не входит в текущий план. Обновите страницу.",
                )
            if not bool(action.get("apply_allowed")) or str(action.get("hook") or "") != "group_refresh":
                raise SheetVitrinaHealthRecoveryConflict(
                    "unsupported_health_recovery",
                    str(action.get("reason") or "Автоматическое историческое восстановление недоступно."),
                )
            active_job = self.operator_jobs.active_job(
                operations=("auto_update", "refresh", "refresh_group", "cycle"),
            )
            if active_job:
                raise SheetVitrinaHealthRecoveryConflict(
                    "active_vitrina_writer",
                    "Сейчас уже идёт загрузка витрины. Дождитесь её завершения и обновите страницу.",
                    details={"active_job_id": str(active_job.get("job_id") or "")},
                )
            job = self.start_sheet_source_group_refresh_job(
                source_group_id=required["source_group_id"],
                as_of_date=required["target_date"],
                health_recovery={
                    **required,
                    "recoverable_source_keys": list(action.get("recoverable_source_keys") or []),
                },
            )
            if bool(job.get("single_flight")):
                raise SheetVitrinaHealthRecoveryConflict(
                    "active_vitrina_writer",
                    "Параллельная загрузка уже заняла writer. Обновите страницу после её завершения.",
                    details={"active_job_id": str(job.get("job_id") or "")},
                )
            saved = self.runtime.save_sheet_vitrina_health_recovery_receipt(
                action_fingerprint=required["action_fingerprint"],
                plan_fingerprint=required["plan_fingerprint"],
                observation_id=required["observation_id"],
                target_date=required["target_date"],
                source_group_id=required["source_group_id"],
                job_id=str(job.get("job_id") or ""),
                created_at=self.activated_at_factory(),
            )
            if str(saved.get("job_id") or "") != str(job.get("job_id") or ""):
                raise SheetVitrinaHealthRecoveryConflict(
                    "recovery_submit_receipt_ambiguous",
                    "Запуск принят, но его idempotency receipt не совпал. Повтор запрещён; обновите страницу.",
                    details={"job_id": str(job.get("job_id") or ""), "submitted": True},
                )
            return {
                **job,
                "idempotent_replay": False,
                "health_recovery": {
                    "source_group_id": required["source_group_id"],
                    "target_date": required["target_date"],
                    "action_fingerprint": required["action_fingerprint"],
                },
            }

    def handle_sheet_operator_job_request(self, job_id: str) -> dict[str, Any]:
        job = self.operator_jobs.get(job_id)
        if job.get("operation") == "warehouse_current_source_sync":
            raise ValueError("warehouse status requires the scoped warehouse status route")
        return job

    def handle_sheet_operator_job_text_request(self, job_id: str) -> tuple[str, str]:
        self.handle_sheet_operator_job_request(job_id)
        return self.operator_jobs.get_text(job_id)

    def handle_seller_portal_recovery_status_request(
        self,
        *,
        launcher_download_path: str,
        run_id: str | None = None,
        with_probe: bool = True,
    ) -> dict[str, Any]:
        from packages.application.business_data_procedure_admission import admitted_status
        def read(probe):
            try:
                return self.seller_portal_recovery.read_status(
                    launcher_download_path=launcher_download_path, run_id=run_id, with_probe=probe,
                )
            except TypeError:
                if not probe:
                    raise RuntimeError("cached seller recovery status is unavailable during maintenance")
                return self.seller_portal_recovery.read_status(
                    launcher_download_path=launcher_download_path, run_id=run_id,
                )
        if not with_probe:
            return read(False)
        return admitted_status(self.runtime.runtime_dir, live_reader=lambda: read(True), cached_reader=lambda: read(False))

    def handle_seller_portal_recovery_start_request(
        self,
        *,
        launcher_download_path: str,
        replace: bool = True,
        viewer_owner: str = "",
        viewer_expires_at: int | None = None,
        request_id: str = "",
    ) -> dict[str, Any]:
        return self.seller_portal_recovery.start(
            replace=replace,
            launcher_download_path=launcher_download_path,
            viewer_owner=viewer_owner,
            viewer_expires_at=viewer_expires_at,
            request_id=request_id,
        )

    def handle_seller_portal_recovery_cancel_request(
        self, *, launcher_download_path: str, request_id: str, viewer_owner: str,
    ) -> dict[str, Any]:
        return self.seller_portal_recovery.cancel_request(
            launcher_download_path=launcher_download_path, request_id=request_id, viewer_owner=viewer_owner,
        )

    def handle_seller_portal_recovery_stop_request(
        self,
        *,
        launcher_download_path: str,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        return self.seller_portal_recovery.stop(
            launcher_download_path=launcher_download_path,
            run_id=run_id,
        )

    def handle_seller_portal_recovery_finish_request(
        self, *, launcher_download_path: str, run_id: str,
    ) -> dict[str, Any]:
        return self.seller_portal_recovery.finish(
            launcher_download_path=launcher_download_path, run_id=run_id,
        )

    def handle_seller_portal_recovery_launcher_request(
        self,
        *,
        public_status_url: str,
        public_operator_url: str,
    ) -> tuple[bytes, str]:
        return self.seller_portal_recovery.build_launcher_archive(
            public_status_url=public_status_url,
            public_operator_url=public_operator_url,
        )

    def handle_seller_portal_session_check_request(
        self,
        *,
        launcher_download_path: str,
    ) -> dict[str, Any]:
        payload = self.seller_portal_recovery.check_session(
            launcher_download_path=launcher_download_path,
        )
        checked_at = str(
            (payload.get("current_storage_probe") or {}).get("checked_at")
            if isinstance(payload.get("current_storage_probe"), Mapping)
            else ""
        ) or str(payload.get("updated_at") or "") or self.activated_at_factory()
        try:
            checked_at = (
                _timestamp_as_utc(checked_at)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
        except (TypeError, ValueError):
            checked_at = self.activated_at_factory()
        health_payload = {
                "probe_evidence": str((payload.get("current_storage_probe") or {}).get("reason") or ""),
                "session_status": str(payload.get("status") or payload.get("session_status") or "unknown"),
                "session_status_label": str(payload.get("status_label") or payload.get("session_status_label") or ""),
                "organization_confirmed": bool(payload.get("organization_confirmed")),
                "expected_supplier_label": str(payload.get("expected_supplier_label") or ""),
                "expected_supplier_id": str(payload.get("expected_supplier_id") or ""),
                "current_supplier_id": str(payload.get("current_supplier_id") or ""),
                "reason": str(payload.get("reason") or payload.get("message") or ""),
        }
        try:
            self.runtime.save_source_health_status(
                "seller_portal_auth", payload=health_payload, checked_at=checked_at,
            )
        except Exception as exc:
            if not is_sqlite_contention_error(exc):
                raise
            # The live canonical-supplier probe already completed. A cache
            # write failure must not turn that observed login into an auth
            # failure or claim that an older health row is fresh.
            same_probe_observed = False
            try:
                cached = self.runtime.load_source_health_status("seller_portal_auth") or {}
                same_probe_observed = (
                    str(cached.get("checked_at") or "") == checked_at
                    # Older health rows lack the optional diagnostic reason. Absence
                    # matches an empty reason only, never a positive login signal.
                    and all(cached.get(key, "" if key == "probe_evidence" else None) == value
                            for key, value in health_payload.items())
                )
            except Exception:
                pass
            if same_probe_observed:
                return {**payload, "health_persistence_status": "saved_observed"}
            return {
                **payload, "health_persistence_status": "unconfirmed",
                "health_persistence_warning": "Проверка входа завершена, но сохранение статуса источника не подтверждено.",
            }
        from packages.application.wb_bot_status import save_access, manual_evidence
        if save_access(self.runtime, "seller", *manual_evidence("seller", {**health_payload, "checked_at": checked_at})) is False:
            payload = {**payload, "health_persistence_warning": "Проверка завершена. Историю проверки сохранить не удалось."}
        return {**payload, "health_persistence_status": "saved"}

    def handle_sources_sessions_status_request(
        self,
        *,
        seller_launcher_download_path: str,
        buyer_launcher_download_path: str,
        alerts_only: bool = False,
    ) -> dict[str, Any]:
        """Return cached server-side source/session truth without live probes."""

        if alerts_only:
            from packages.application.wb_login import alerts
            return alerts(self.runtime.runtime_dir)
        seller_run = self.handle_seller_portal_recovery_status_request(
            launcher_download_path=seller_launcher_download_path,
            with_probe=False,
        )
        seller_cached = self.runtime.load_source_health_status(
            "seller_portal_auth"
        ) or {}
        seller = {**seller_run, **seller_cached}
        recent_probe = _recent_seller_portal_probe_history(
            getattr(self, "seller_portal_recovery", None)
        )
        if recent_probe is not None:
            history_checked = str(recent_probe.get("checked_at") or "")
            cached_checked = str(seller_cached.get("checked_at") or "")
            try:
                not_older_than_cache = not cached_checked or _timestamp_as_utc(history_checked) >= _timestamp_as_utc(cached_checked)
            except (TypeError, ValueError):
                not_older_than_cache = False
            if not_older_than_cache:
                expected_supplier_id = str(seller_run.get("expected_supplier_id") or "")
                supplier_context = recent_probe.get("supplier_context")
                if not isinstance(supplier_context, Mapping):
                    supplier_context = {}
                identity_matches = _seller_portal_recovery_context_matches_expected(
                    supplier_context, expected_supplier_id=expected_supplier_id,
                )
                valid_storage = bool(recent_probe.get("storage_matches"))
                fresh_probe = bool(recent_probe.get("fresh"))
                recent_status = (
                    _seller_portal_session_check_status(
                        current_probe=recent_probe if valid_storage else None,
                        canonical_configured=bool(expected_supplier_id),
                        organization_confirmed=identity_matches and valid_storage,
                    ) if fresh_probe else "session_probe_error"
                )
                recent_org_confirmed = bool(
                    fresh_probe and identity_matches and valid_storage and recent_probe.get("ok")
                )
                same_second_confirmed_cache = (
                    history_checked == cached_checked
                    and str(seller_cached.get("session_status") or "") == recent_status
                    and seller_cached.get("organization_confirmed") is recent_org_confirmed
                )
                if not same_second_confirmed_cache:
                    seller.update({
                    "session_status": recent_status,
                    "session_status_label": (
                        _seller_portal_session_check_status_label(recent_status)
                        if fresh_probe else "Нужна повторная проверка"
                    ),
                    "organization_confirmed": recent_org_confirmed,
                    "checked_at": history_checked,
                    "health_persistence_status": "probe_history" if fresh_probe else "stale_probe_history",
                    "health_persistence_warning": (
                        "Проверка входа завершена, но кеш статуса источника не обновлён."
                        if fresh_probe else "Последняя проверка входа устарела; запустите повторную проверку."
                    ),
                    "reason": str(recent_probe.get("reason") or "") if fresh_probe else "probe_history_stale",
                    })
        buyer = self.handle_wb_buyer_session_recovery_status_request(
            launcher_download_path=buyer_launcher_download_path,
            with_probe=False,
        )
        buyer_capability = self.runtime.load_source_health_status(
            "wb_buyer_spp_capability"
        ) or {}
        chrome_auth_mode = isinstance(getattr(self, "buyer_session_recovery", None), WbBuyerChromeAuthController)
        # A completed recovery contains the fresh account and price evidence from
        # its own persistent Chromium operation. Cached pre-recovery failures are stale.
        recovery_finished = str(buyer.get("finished_at") or "")
        cached_checked = str(buyer_capability.get("checked_at") or "")
        try:
            cached_is_newer = bool(cached_checked and recovery_finished and _timestamp_as_utc(cached_checked) > _timestamp_as_utc(recovery_finished))
        except (TypeError, ValueError):
            cached_is_newer = bool(cached_checked)
        if buyer.get("running"):
            buyer_capability = {
                "status": "recovery_running", "valid": False,
                "session_valid": False, "account_confirmed": False,
                "checked_at": str(buyer.get("started_at") or ""),
                "reason": "buyer_recovery_in_progress",
            }
        elif not chrome_auth_mode and buyer.get("status") == "completed" and (buyer.get("session") or {}).get("valid") and not cached_is_newer:
            price = buyer.get("price") or {}
            buyer_capability = {
                "status": "available" if price.get("status") == "ok" else "price_unavailable",
                "valid": price.get("status") == "ok",
                "session_valid": True,
                "account_confirmed": bool((buyer.get("session") or {}).get("account_confirmed")),
                "session_fingerprint": (buyer.get("session") or {}).get("session_fingerprint", ""),
                "checked_at": price.get("measured_at") or (buyer.get("session") or {}).get("checked_at", ""),
                "reason": "" if price.get("status") == "ok" else price.get("reason", "authenticated_price_unavailable"),
                "validation_nm_id": price.get("nm_id"),
                "authenticated_buyer_price": price.get("authenticated_buyer_price"),
            }
        elif not chrome_auth_mode and cached_is_newer and buyer.get("status") == "completed":
            session_status = str(buyer_capability.get("session_status") or "probe_error")
            buyer = {
                **buyer,
                "session": {
                    **(buyer.get("session") or {}),
                    "status": session_status,
                    "status_label": str(buyer_capability.get("session_status_label") or session_status),
                    "valid": bool(buyer_capability.get("session_valid")),
                    "account_confirmed": bool(buyer_capability.get("account_confirmed")),
                    "checked_at": cached_checked,
                },
            }
        if chrome_auth_mode:
            # The established Chrome login proves only account-page access.
            # An old Playwright price cache belongs to another profile and
            # cannot imply a fresh price or a matched account identity here.
            if (buyer_capability.get("profile_source") != "durable_chrome" or not cached_is_newer
                    or buyer.get("status") != "completed" or not buyer.get("login_confirmed")):
                buyer_capability = {
                    "status": "not_checked", "valid": False,
                    "session_valid": False, "account_confirmed": False,
                    "checked_at": "", "reason": "",
                }
            else:
                # A price failure or missing delivery/variant context never
                # revokes the independent saved login proof.
                buyer_capability = {**buyer_capability, "valid": False, "session_valid": False, "account_confirmed": False}
        from packages.application.wb_bot_status import project, recent, schedule_state
        access = self.runtime.load_source_health_status("wb_buyer_access") or {}
        history = recent(self.runtime)
        now = self.activated_at_factory()
        bots = project(history, seller=seller, buyer={**buyer, "capability": buyer_capability, "access": access},
                       now=now, schedule=schedule_state(self.runtime, history, now))
        from packages.application.sheet_vitrina_v1_cycle_guest import card
        bots["guest"] = card(self.runtime, now)
        transit = self.wb_supplies_block.get_transit_cost_enrichment_status({})
        # The settings panel needs counters and classified statuses only. Run
        # records and collector exceptions can contain private upstream data.
        coverage = (transit or {}).get("coverage") or {}
        fields = ("auth_status", "route_status", "collector_status", "freshness_status", "overall_status",
                  "eligible", "confirmed", "pending", "last_success_at", "last_attempt_at", "last_error_status")
        return {
            "contract_name": "sheet_vitrina_v1_sources_sessions_v1",
            "bots": bots,
            "generated_at": self.activated_at_factory(),
            "refresh_ttl_seconds": 180,
            "seller_portal": {
                "authorization": seller,
                "collectors": [
                    "Витрина: Seller Portal",
                    "Поставки WB: транзитная стоимость",
                    "Отзывы: Seller Portal",
                ],
                "transit_cost": {"coverage": {k: coverage[k] for k in fields if k in coverage}},
            },
            "wb_buyer": {
                "authorization": buyer,
                "capability": buyer_capability,
                "collectors": ["Контрольная цена WB Buyer"],
            },
        }

    def start_seller_portal_session_check_job(
        self,
        *,
        launcher_download_path: str,
    ) -> dict[str, Any]:
        return self.operator_jobs.start(
            operation="session_check",
            runner=lambda log: self._run_seller_portal_session_check(
                launcher_download_path=launcher_download_path,
                log=log,
            ),
        )

    def start_seller_portal_recovery_start_job(
        self,
        *,
        launcher_download_path: str,
        replace_existing: bool = True,
    ) -> dict[str, Any]:
        return self.operator_jobs.start(
            operation="session_recovery_start",
            runner=lambda log: self._run_seller_portal_recovery_start(
                launcher_download_path=launcher_download_path,
                replace_existing=replace_existing,
                log=log,
            ),
        )

    def _build_web_vitrina_activity_surface(
        self,
        *,
        snapshot_as_of_date: str,
        snapshot_id: str,
        refreshed_at: str,
        read_model: str,
        job_path: str,
    ) -> dict[str, Any]:
        refresh_status = self.runtime.load_sheet_vitrina_refresh_status_any_bundle(as_of_date=snapshot_as_of_date)
        latest_refresh_job = self.operator_jobs.latest_relevant_job(
            operations=("refresh", "auto_update", "refresh_group", "cycle"),
            preferred_as_of_date=snapshot_as_of_date,
            strict_preferred_as_of_date=True,
        )
        latest_log_job = self.operator_jobs.latest_relevant_job(
            operations=("refresh", "auto_update", "refresh_group", "session_check", "session_recovery_start"),
            preferred_as_of_date=snapshot_as_of_date,
            strict_preferred_as_of_date=False,
        )
        persisted_source_records = _extract_source_records_from_outcomes(refresh_status.source_outcomes)
        upload_records = (
            _extract_upload_source_records_from_job(latest_refresh_job)
            if latest_refresh_job is not None
            else persisted_source_records
        )
        upload_records = {**persisted_source_records, **upload_records}
        update_records = persisted_source_records
        shared_source_keys = _collect_activity_source_keys(upload_records, update_records)
        upload_source_keys = _ordered_activity_source_keys(shared_source_keys, upload_records)
        update_source_keys = _ordered_activity_source_keys(shared_source_keys, update_records)
        active_source_keys = _active_web_vitrina_source_keys()
        upload_source_keys = [key for key in upload_source_keys if key in active_source_keys]
        update_source_keys = [key for key in update_source_keys if key in active_source_keys]
        current_business_date = current_business_date_iso(self.now_factory())
        previous_business_date = default_business_as_of_date(self.now_factory())
        group_refresh_available_dates = self.web_vitrina_block.list_materialized_readable_dates(descending=False)
        group_refresh_default_date = _default_group_refresh_date(
            group_refresh_available_dates,
            preferred_date=current_business_date,
        )
        metric_catalog = extend_metrics_with_sku_action_metrics(
            extend_metrics_with_weighted_seller_price(
                extend_metrics_with_own_product_capital_metrics(
                    extend_metrics_with_our_wb_cost_metrics(
                        extend_metrics_with_onec_stock_metrics(
                            getattr(self.runtime.load_current_state(), "metrics_v2", [])
                        )
                    )
                )
            )
        )
        metric_labels_by_source = _build_activity_metric_labels_by_source(
            visible_authenticated_buyer_metrics(extend_metrics_with_card_rating(extend_metrics_with_authenticated_buyer(metric_catalog)))
        )
        upload_summary = _build_web_vitrina_endpoint_summary_block(
            title="Загрузка данных",
            subtitle=(
                "Что вернули источники в последнем завершённом refresh."
                if latest_refresh_job is not None
                else "Transient refresh-log недоступен; показываем сохранённый итог по текущему срезу."
            ),
            records=upload_records,
            ordered_source_keys=upload_source_keys,
            empty_message=(
                "Последний завершённый refresh-run в памяти сервиса пока не найден. "
                "Показываем только сохранённый итог по текущему срезу."
            ),
            block_updated_at=(
                str(latest_refresh_job.get("finished_at") or latest_refresh_job.get("started_at") or "")
                if latest_refresh_job
                else refreshed_at
            ),
            block_detail=(
                f"job {latest_refresh_job.get('job_id', '')} · {str(latest_refresh_job.get('operation', 'refresh'))}"
                if latest_refresh_job
                else f"snapshot {snapshot_id} · as_of_date {snapshot_as_of_date} · {read_model}"
            ),
        )
        return {
            "log_block": _build_web_vitrina_log_block(
                latest_job=latest_log_job,
                job_path=job_path,
                persisted_refresh_status=refresh_status,
            ),
            "upload_summary": upload_summary,
            "loading_table": _build_web_vitrina_loading_table(
                upload_summary=upload_summary,
                today_date=current_business_date,
                yesterday_date=previous_business_date,
                available_dates=group_refresh_available_dates,
                default_refresh_date=group_refresh_default_date,
                metric_labels_by_source=metric_labels_by_source,
                group_last_updated_at=_source_group_last_updated_at_for_runtime_snapshot(
                    self.runtime,
                    snapshot_as_of_date=snapshot_as_of_date,
                    fallback_updated_at=refreshed_at,
                ),
            ),
            "update_summary": _build_web_vitrina_endpoint_summary_block(
                title="Обновление данных",
                subtitle=(
                    "Сохранённый итог для текущего среза. Повторное открытие страницы перечитывает именно "
                    "это состояние и не запускает скрытую загрузку источников."
                ),
                records=update_records,
                ordered_source_keys=update_source_keys,
                empty_message="STATUS-строки для текущего среза пока не материализованы.",
                block_updated_at=refreshed_at,
                block_detail=f"snapshot {snapshot_id} · as_of_date {snapshot_as_of_date} · {read_model}",
            ),
        }

    @_heavy_http_method
    def run_sheet_temporal_closure_retry_cycle(
        self,
        *,
        target_dates: list[str] | None = None,
        auto_load_visible: bool = True,
        log: OperatorLogEmitter | None = None,
    ) -> dict[str, Any]:
        emit = log or _noop_log
        requested_dates = sorted({value for value in (target_dates or []) if value})
        default_visible_as_of_date = default_business_as_of_date(self.now_factory())
        current_business_date = current_business_date_iso(self.now_factory())
        due_closed_states = self.sheet_plan_block.list_due_closed_day_retries()
        due_current_states = self.sheet_plan_block.list_due_current_capture_retries(
            current_date=current_business_date
        )
        due_closed_dates = sorted({state.target_date for state in due_closed_states})
        scheduled_dates = sorted(set(requested_dates) | set(due_closed_dates))
        if due_current_states:
            scheduled_dates = sorted(set(scheduled_dates) | {default_visible_as_of_date})
        from packages.application.day_publication import resume_day, unmanaged
        scheduled_dates = unmanaged(self.runtime, scheduled_dates)

        emit(
            _format_log_event(
                "closure_retry_cycle_start",
                requested_dates=",".join(requested_dates),
                due_closed_dates=",".join(due_closed_dates),
                due_current_capture_sources=",".join(sorted({state.source_key for state in due_current_states})),
                due_current_capture_date=current_business_date if due_current_states else "",
                scheduled_dates=",".join(scheduled_dates),
                historical_sources=",".join(sorted(HISTORICAL_CLOSED_DAY_SOURCE_KEYS)),
                current_capture_sources=",".join(sorted(CURRENT_SNAPSHOT_ONLY_SOURCE_KEYS)),
            )
        )

        refresh_results: list[dict[str, Any]] = []
        with self._sheet_cycle_lock:
            recovery = {}
            if (not requested_dates or default_visible_as_of_date in requested_dates) and getattr(
                    self, 'day_publication_recovery', None):
                recovery = resume_day(self, default_visible_as_of_date)
            scheduled_dates = unmanaged(self.runtime, scheduled_dates)
            if due_current_states and default_visible_as_of_date not in scheduled_dates:
                recovery['today_current'] = self.sheet_plan_block.collect_due_current(
                    current_business_date, due_current_states)
            for as_of_date in scheduled_dates:
                emit(
                    _format_log_event(
                        "closure_retry_refresh_start",
                        as_of_date=as_of_date,
                    )
                )
                refresh_payload = self._run_sheet_refresh(
                    as_of_date=as_of_date,
                    log=emit,
                    execution_mode=EXECUTION_MODE_PERSISTED_RETRY,
                )
                refresh_results.append(
                    {
                        "as_of_date": as_of_date,
                        "snapshot_id": refresh_payload["snapshot_id"],
                        "refreshed_at": refresh_payload["refreshed_at"],
                    }
                )

            load_result: dict[str, Any] | None = None
            if auto_load_visible and default_visible_as_of_date in scheduled_dates:
                emit(
                    _format_log_event(
                        "closure_retry_load_skipped",
                        as_of_date=default_visible_as_of_date,
                        reason="legacy_google_sheets_contour_archived",
                    )
                )

            closure_states = self.runtime.list_temporal_source_closure_states(
                source_keys=sorted(HISTORICAL_CLOSED_DAY_SOURCE_KEYS | CURRENT_SNAPSHOT_ONLY_SOURCE_KEYS),
                states=sorted(CLOSURE_PENDING_STATES),
            )
            payload = {
                "status": "success",
                "operation": "temporal_closure_retry_cycle",
                "day_publication": recovery,
                "requested_dates": requested_dates,
                "due_closed_dates": due_closed_dates,
                "due_current_capture_date": current_business_date if due_current_states else "",
                "scheduled_dates": scheduled_dates,
                "refreshed_dates": refresh_results,
                "visible_load_result": load_result,
                "pending_closure_states": [
                    {
                        "source_key": state.source_key,
                        "target_date": state.target_date,
                        "slot_kind": state.slot_kind,
                        "state": state.state,
                        "attempt_count": state.attempt_count,
                        "next_retry_at": state.next_retry_at,
                        "last_reason": state.last_reason,
                        "accepted_at": state.accepted_at,
                    }
                    for state in closure_states
                    if (
                        state.slot_kind == TEMPORAL_SLOT_YESTERDAY_CLOSED
                        or (
                            state.slot_kind == TEMPORAL_SLOT_TODAY_CURRENT
                            and state.target_date == current_business_date
                        )
                    )
                ],
                "server_context": self.build_sheet_server_context(),
                "manual_context": self.build_sheet_manual_context(),
            }
        emit(
            _format_log_event(
                "closure_retry_cycle_finish",
                scheduled_dates=",".join(scheduled_dates),
                refreshed=len(refresh_results),
                loaded_visible=str(bool(load_result)).lower(),
                pending_states=len(payload["pending_closure_states"]),
            )
        )
        return payload

    def handle_factory_order_status_request(self) -> dict[str, Any]:
        payload = asdict(self.factory_order_supply_block.build_status())
        payload["recommendation_download_path"] = "/v1/sheet-vitrina-v1/supply/factory-order/recommendation.xlsx"
        return payload

    def handle_wb_warehouse_exclusion_options_request(
        self,
        *,
        user_key: str,
    ) -> dict[str, Any]:
        settings = self.sku_management_block.get_warehouse_exclusion_settings(
            user_key=user_key
        )
        return self.warehouse_functional_block.wb_warehouse_exclusion_options(
            excluded_warehouse_ids=tuple(
                settings.get("effective_excluded_wb_warehouse_ids")
                if settings.get("active")
                else (settings.get("excluded_wb_warehouse_ids") or [])
            )
        )

    def handle_wb_warehouse_exclusion_settings_request(
        self,
        *,
        user_key: str,
    ) -> dict[str, Any]:
        return self.sku_management_block.get_warehouse_exclusion_settings(
            user_key=user_key
        )

    def handle_wb_warehouse_exclusion_settings_save_request(
        self,
        payload: Mapping[str, Any],
        *,
        user_key: str,
    ) -> dict[str, Any]:
        return self._accept_policy_command('wb_incident_policy',payload,actor=user_key)

    def handle_factory_order_template_request(self, dataset_type: str) -> tuple[bytes, str]:
        return self.factory_order_supply_block.build_template(dataset_type)

    def handle_factory_order_stock_ff_onec_check_request(self) -> dict[str, Any]:
        return asdict(self.factory_order_supply_block.build_onec_stock_ff_check())

    def handle_factory_order_stock_ff_onec_xlsx_request(self) -> tuple[bytes, str]:
        return self.factory_order_supply_block.download_onec_stock_ff_workbook()

    def handle_factory_order_upload_request(
        self,
        dataset_type: str,
        workbook_bytes: bytes,
        *,
        uploaded_filename: str | None = None,
        uploaded_content_type: str | None = None,
        operation_id: str | None = None,
        actor: str = "system",
    ) -> dict[str, Any]:
        return asdict(
            self.factory_order_supply_block.upload_dataset(
                dataset_type,
                workbook_bytes,
                uploaded_filename=uploaded_filename,
                uploaded_content_type=uploaded_content_type,
                operation_id=operation_id,
                actor=actor,
            )
        )

    def handle_factory_order_uploaded_file_request(self, dataset_type: str) -> tuple[bytes, str, str]:
        return self.factory_order_supply_block.download_uploaded_dataset(dataset_type)

    def handle_factory_order_delete_request(self, dataset_type: str, *, operation_id: str | None = None,
                                          actor: str = "system") -> dict[str, Any]:
        return asdict(self.factory_order_supply_block.delete_dataset(dataset_type,
            operation_id=operation_id, actor=actor))

    def handle_factory_order_calculate_request(
        self,
        payload: Mapping[str, Any],
        *,
        user_key: str | None = None,
    ) -> dict[str, Any]:
        effective_payload = self._with_canonical_warehouse_exclusions(
            payload,
            user_key=user_key,
        )
        result = asdict(self.factory_order_supply_block.calculate(effective_payload))
        result["recommendation_download_path"] = "/v1/sheet-vitrina-v1/supply/factory-order/recommendation.xlsx"
        return result

    def handle_factory_order_recommendation_request(self) -> tuple[bytes, str]:
        return self.factory_order_supply_block.download_recommendation()

    def handle_fbs_fulfillment_order_status_request(
        self,
        _query: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        query = dict(_query or {})
        if set(query) - {"excluded_nm_ids"}:
            raise ValueError("Неизвестные параметры готовности FBS-расчёта")
        try:
            excluded = json.loads(query["excluded_nm_ids"]) if "excluded_nm_ids" in query else []
        except (ValueError, TypeError) as exc:
            raise ValueError("Исключённые SKU должны быть JSON-списком nmId") from exc
        if not isinstance(excluded, list):
            raise ValueError("Исключённые SKU должны быть JSON-списком nmId")
        return asdict(self.fbs_fulfillment_order_block.build_status(excluded_nm_ids=excluded))

    def handle_fbs_fulfillment_order_calculate_request(
        self,
        payload: Mapping[str, Any],
        *,
        user_key: str | None = None,
    ) -> dict[str, Any]:
        return asdict(self.fbs_fulfillment_order_block.calculate(payload))

    def handle_fbs_fulfillment_order_recommendation_request(
        self,
        *, calculation_id: str | None = None,
    ) -> tuple[bytes, str]:
        return self.fbs_fulfillment_order_block.download_recommendation(calculation_id=calculation_id)

    def handle_wb_regional_status_request(self) -> dict[str, Any]:
        return asdict(self.wb_regional_supply_block.build_status())

    def handle_wb_regional_calculate_request(
        self,
        payload: Mapping[str, Any],
        *,
        user_key: str | None = None,
    ) -> dict[str, Any]:
        return asdict(
            self.wb_regional_supply_block.calculate(
                self._with_canonical_warehouse_exclusions(
                    payload,
                    user_key=user_key,
                )
            )
        )

    def handle_wb_regional_district_recommendation_request(self, district_key: str) -> tuple[bytes, str]:
        return self.wb_regional_supply_block.download_district_recommendation(district_key)

    def handle_wb_regional_recommendations_zip_request(self) -> tuple[bytes, str]:
        return self.wb_regional_supply_block.download_all_recommendations_archive()

    def handle_supply_calculation_registry_list_request(
        self,
        query: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self.runtime.list_supply_calculation_registry(
            calculation_type=str(query.get("calculation_type") or query.get("type") or "") or None,
            report_date_from=str(query.get("report_date_from") or query.get("date_from") or "") or None,
            report_date_to=str(query.get("report_date_to") or query.get("date_to") or "") or None,
            limit=int(query.get("limit") or 25),
            offset=int(query.get("offset") or 0),
        )

    def handle_supply_calculation_registry_detail_request(
        self,
        record_id: str,
    ) -> dict[str, Any]:
        record = self.runtime.load_supply_calculation_registry_record(record_id)
        if record is None:
            raise KeyError(str(record_id or "").strip())
        return record

    def handle_supply_calculation_registry_download_request(
        self,
        record_id: str,
    ) -> tuple[bytes, str, str]:
        return self.runtime.load_supply_calculation_registry_export(record_id)

    def handle_wb_regional_planning_options_request(
        self,
        payload: Mapping[str, Any],
        *,
        user_key: str | None = None,
    ) -> dict[str, Any]:
        return self.wb_regional_supply_planning_block.build_options(
            self._with_canonical_warehouse_exclusions(
                payload,
                user_key=user_key,
            )
        )

    def _with_canonical_warehouse_exclusions(
        self,
        payload: Mapping[str, Any],
        *,
        user_key: str | None,
    ) -> dict[str, Any]:
        result = dict(payload)
        if user_key:
            now_factory = getattr(self, "now_factory", self.sku_management_block.now_factory)
            snapshot_date = str(result.get("report_date_override") or "").strip() or current_business_date_iso(
                now_factory()
            )
            settings = get_policy_state(
                getattr(self, "runtime", self.sku_management_block.runtime),
                snapshot_date=snapshot_date,
            )
            result["excluded_wb_warehouse_ids"] = list(
                settings.get("warehouse_ids") or []
                if settings.get("active")
                else []
            )
        return result

    def handle_supplier_shipments_list_request(self, *, supplier_safe: bool = False) -> dict[str, Any]:
        if supplier_safe:
            return self.supplier_shipments_block.list_shipments_supplier_safe()
        payload = self.supplier_shipments_block.list_shipments()
        payload["shipments"] = [
            {
                **dict(item),
                "expense_allocation": (
                    dict(item.get("expense_allocation") or {})
                    or project_supplier_order_expense_allocation(
                        dict(item.get("supplier_cost_breakdown") or {})
                    )
                ),
            }
            for item in payload.get("shipments") or []
            if isinstance(item, Mapping)
        ]
        return payload

    def handle_supplier_shipments_parse_request(
        self,
        workbook_bytes: bytes,
        *,
        uploaded_filename: str | None = None,
        uploaded_content_type: str | None = None,
        supplier_safe: bool = False,
    ) -> dict[str, Any]:
        if supplier_safe:
            return self.supplier_shipments_block.parse_upload_supplier_safe(
                workbook_bytes,
                uploaded_filename=uploaded_filename,
                uploaded_content_type=uploaded_content_type,
            )
        return self.supplier_shipments_block.parse_upload(
            workbook_bytes,
            uploaded_filename=uploaded_filename,
            uploaded_content_type=uploaded_content_type,
        )

    def handle_supplier_shipments_create_request(
        self,
        payload: Mapping[str, Any],
        *,
        supplier_safe: bool = False,
        actor: str = "operator", request_scope: str = "local_operator",
    ) -> dict[str, Any]:
        from packages.application import operator_supplier_shipments as receipts
        def save_source(request):
            operands = receipts.source_payload(payload)
            nested = operands.get("payload") if isinstance(operands.get("payload"), Mapping) else {}
            if str(operands.get("actual_ff_acceptance_date") or nested.get("actual_ff_acceptance_date") or "").strip():
                raise ValueError(
                    "Новый заказ не может быть сохранён с приёмкой на FF; используйте «Принять на FF» после создания."
                )
            sanitized = self.supplier_shipments_block.sanitize_supplier_write_payload(operands, require_upload_id=True) if supplier_safe else operands
            return self.supplier_shipments_block.create_shipment(sanitized,
                allow_unassigned_target_facility=supplier_safe, operator_request=request)
        return receipts.execute(self.runtime, action="create", payload=payload, actor=actor,
            request_scope=request_scope, supplier_safe=supplier_safe,
            write=save_source)

    def handle_supplier_shipments_detail_request(
        self,
        shipment_id: str,
        *,
        supplier_safe: bool = False,
    ) -> dict[str, Any]:
        detail = (
            self.supplier_shipments_block.get_shipment_supplier_safe(shipment_id)
            if supplier_safe
            else self.supplier_shipments_block.get_shipment(shipment_id)
        )
        correction = self.supplier_shipment_factual_correction_block.latest_for_shipment(shipment_id)
        detail["factual_date_correction"] = (
            _supplier_safe_factual_correction_projection(correction)
            if supplier_safe
            else correction
        )
        if not supplier_safe:
            detail["expense_allocation"] = project_supplier_order_expense_allocation(
                dict(detail.get("supplier_cost_breakdown") or {})
            )
        return detail

    def handle_supplier_shipments_patch_request(
        self,
        shipment_id: str,
        payload: Mapping[str, Any],
        *,
        actor: str = "operator",
        request_scope: str = "local_operator",
        supplier_safe: bool = False,
        confirmed_factual_dates: bool = False,
    ) -> dict[str, Any]:
        operator_payload = dict(payload)
        from packages.application import operator_supplier_shipments as receipts
        try:
            payload = receipts.source_payload(payload)
            if supplier_safe:
                payload = self.supplier_shipments_block.sanitize_supplier_write_payload(payload)
            if (
                self.supplier_shipments_block.factual_dates_change_required(
                    shipment_id, payload
                )
                and not confirmed_factual_dates
            ):
                raise ValueError(
                    "Изменение фактической даты требует server-owned preview и confirmation token."
                )
        except ValueError as error:
            # Identified source edits must retain definite validation refusals;
            # no factual job is started or token consumed by this boundary.
            if not operator_payload.get("request_id"):
                raise
            def refuse_source(request):
                raise ValueError(str(error))
            return receipts.execute(self.runtime, action="edit", payload=operator_payload, shipment_id=shipment_id,
                actor=actor, request_scope=request_scope, supplier_safe=supplier_safe, write=refuse_source)
        if self.supplier_shipments_block.factual_date_change_required(shipment_id, payload):
            existing = self.runtime.load_supplier_shipment(shipment_id) or {}
            existing_header = dict(existing.get("header") or {})
            nested = payload.get("payload")
            correction_payload = {
                "actual_shipment_date": self.supplier_shipments_block.desired_actual_shipment_date(
                    shipment_id, payload
                )
            }
            desired_acceptance = str(
                payload.get("actual_ff_acceptance_date")
                if "actual_ff_acceptance_date" in payload
                else (
                    nested.get("actual_ff_acceptance_date")
                    if isinstance(nested, Mapping)
                    and "actual_ff_acceptance_date" in nested
                    else existing_header.get("actual_ff_acceptance_date")
                )
                or ""
            ).strip()
            if self.supplier_shipments_block.factual_date_correction_has_other_changes(
                shipment_id,
                payload,
                allow_actual_ff_acceptance_change=True,
            ):
                raise ValueError(
                    "Коррекцию фактической даты отгрузки нужно сохранить отдельно от других изменений карточки."
                )
            new_value = self.supplier_shipments_block.desired_actual_shipment_date(
                shipment_id,
                correction_payload,
            )
            # Read the same already accepted operation before requesting a new
            # EX. Never create/claim a job here. The separate acceptance tail is
            # not part of the canonical correction fingerprint, so a new tail
            # cannot borrow another request's worker acceptance.
            if desired_acceptance == str(existing_header.get("actual_ff_acceptance_date") or "").strip():
                prior = self.supplier_shipment_factual_correction_block.matching_active_job(
                    shipment_id=shipment_id, new_actual_shipment_date=new_value,
                    actor=actor or "operator",
                )
                if prior is not None:
                    response = _factual_correction_execution_readback(self.operator_jobs, prior)
                    return _supplier_safe_factual_correction_accepted_projection(response) if supplier_safe else response
            heavy = HeavyAdmissionLease(
                self.runtime.runtime_dir, operation="supplier_factual_date_correction", independent=True,
            )
            accepted_job = []
            try:
                correction = self.supplier_shipment_factual_correction_block.create_job(
                    shipment_id=shipment_id,
                    new_actual_shipment_date=new_value,
                    actor=actor or "operator",
                )
                if correction.get("status") == "zero_change":
                    return self.handle_supplier_shipments_detail_request(
                        shipment_id,
                        supplier_safe=supplier_safe,
                    )
                if correction.get("deduplicated"):
                    response = _factual_correction_execution_readback(self.operator_jobs, correction)
                    return _supplier_safe_factual_correction_accepted_projection(response) if supplier_safe else response
                correction_id = str(correction["correction_id"])
                def run_confirmed_factual_dates(emit: Any) -> dict[str, Any]:
                    result = self.supplier_shipment_factual_correction_block.run_job(
                        correction_id,
                        emit,
                    )
                    if desired_acceptance != str(
                        existing_header.get("actual_ff_acceptance_date") or ""
                    ).strip():
                        result = {
                            **result,
                            "acceptance_update": self.supplier_shipments_block.update_shipment(
                                shipment_id,
                                {"actual_ff_acceptance_date": desired_acceptance},
                            ),
                        }
                    return result

                def not_started(exc):
                    self.supplier_shipment_factual_correction_block._set_job_state(
                        correction_id, status="error", phase="failed",
                        progress_text="Ошибка запуска пересчёта", completed=True,
                        error_code=type(exc).__name__, error_message="correction worker did not start",
                    )
                job = self.operator_jobs.start(
                    operation="supplier_factual_date_correction",
                    runner=run_confirmed_factual_dates,
                    on_accept=lambda job_id: accepted_job.append(job_id),
                    _heavy_lease=heavy, _on_no_start=not_started,
                    _factual_correction_id=correction_id,
                )
                response = {
                    "contract_name": "sheet_vitrina_v1_supplier_factual_date_correction_accepted",
                    "status": "accepted",
                    "correction": correction,
                    "job": job,
                }
                return _supplier_safe_factual_correction_accepted_projection(response) if supplier_safe else response
            finally:
                thread = self.operator_jobs._threads.get(accepted_job[0]) if accepted_job else None
                if thread is None:
                    heavy.close()
                else:
                    heavy.close_if_unstarted(thread)
        from packages.application import operator_supplier_shipments as receipts
        return receipts.execute(self.runtime, action="edit", payload=operator_payload, shipment_id=shipment_id,
            actor=actor, request_scope=request_scope, supplier_safe=supplier_safe,
            write=lambda request: self.supplier_shipments_block.update_shipment(shipment_id, payload, operator_request=request))

    def handle_supplier_factual_dates_preview_request(
        self,
        shipment_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self.supplier_shipments_block.preview_factual_dates(
            shipment_id, payload
        )

    def handle_supplier_factual_dates_confirm_request(
        self,
        shipment_id: str,
        payload: Mapping[str, Any],
        *,
        actor: str,
        request_scope: str | None = None,
    ) -> dict[str, Any]:
        if payload.get("request_id"):
            from packages.application.operator_supplier_factual_dates import accept
            return accept(self, shipment_id, payload, actor=actor, request_scope=request_scope or actor)
        with self._supplier_confirmation_lock:
            return self._handle_supplier_factual_dates_confirm_request(
                shipment_id,
                payload,
                actor=actor,
            )

    def handle_supplier_factual_dates_status_request(self, shipment_id: str, request_id: str, *, request_scope: str) -> dict[str, Any]:
        from packages.application.operator_supplier_factual_dates import read
        return read(self.runtime.db_path, request_id, shipment_id=shipment_id, request_scope=request_scope)

    def handle_supplier_operator_operation_read(self, operation_id: str, *, request_scope: str, supplier_safe: bool = False) -> dict[str, Any]:
        if operation_id.startswith('supplier_contract_'):
            if supplier_safe:
                return {'domain': 'supplier_contract', 'status': 'unknown', 'settled': False, 'acceptance': None}
            from packages.application.operator_supplier_contracts import read_operation
            return read_operation(self.runtime.db_path, operation_id, request_scope=request_scope) or {'status': 'unknown', 'acceptance': None}
        if operation_id.startswith('supplier_financial_'):
            from packages.application import operator_cny_documents as cny_operations
            from packages.application import operator_supplier_financial as financial_operations
            action = cny_operations.operation_action(self.runtime.db_path, operation_id, request_scope=request_scope)
            reader = cny_operations.read_operation if action in cny_operations.ACTIONS else financial_operations.read_operation
            return reader(self.runtime.runtime_dir,self.runtime.db_path,operation_id,request_scope=request_scope)
        if operation_id.startswith("ssfc_job_"):
            from packages.application.operator_supplier_factual_dates import read_operation
            return read_operation(self.runtime.db_path, operation_id, request_scope=request_scope)
        from packages.application.operator_supplier_shipments import read_operation
        return read_operation(self.runtime.db_path, operation_id, request_scope=request_scope, supplier_safe=supplier_safe)

    def _handle_supplier_factual_dates_confirm_request(
        self,
        shipment_id: str,
        payload: Mapping[str, Any],
        *,
        actor: str,
    ) -> dict[str, Any]:
        token = str(payload.get("confirmation_token") or "").strip()
        if not token:
            raise ValueError("confirmation_token is required")
        preview = self.supplier_shipments_block.validate_factual_dates_confirmation(
            shipment_id, token
        )
        if preview.get("consumed_at"):
            return {**dict(preview.get("result") or {}), "idempotent": True}
        mutation_payload = dict(
            (preview.get("payload") or {}).get("mutation_payload") or {}
        )
        result = self.handle_supplier_shipments_patch_request(
            shipment_id,
            mutation_payload,
            actor=actor,
            supplier_safe=False,
            confirmed_factual_dates=True,
        )
        if result.get("status") == "needs_review":
            return result
        completed = self.runtime.complete_supplier_confirmation_preview(
            token=token,
            consumed_at=self.activated_at_factory(),
            result=result,
        )
        return dict(completed.get("result") or result)

    def handle_supplier_shipment_factual_correction_request(
        self,
        shipment_id: str,
        *,
        supplier_safe: bool = False,
    ) -> dict[str, Any]:
        correction = self.supplier_shipment_factual_correction_block.latest_for_shipment(shipment_id)
        if correction is None:
            raise ValueError(f"supplier factual correction not found: {shipment_id}")
        return _supplier_safe_factual_correction_projection(correction) if supplier_safe else correction

    def handle_supplier_shipments_order_status_patch_request(
        self,
        shipment_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self.supplier_shipments_block.update_order_status(shipment_id, payload.get("order_status"))

    def handle_supplier_shipments_expenses_complete_patch_request(
        self,
        shipment_id: str,
        payload: Mapping[str, Any],
        *, actor: str = "operator", request_scope: str = "local_operator",
    ) -> dict[str, Any]:
        from packages.application import operator_supplier_shipments as receipts
        return receipts.execute(self.runtime, action="completeness", payload=payload, shipment_id=shipment_id,
            actor=actor, request_scope=request_scope,
            write=lambda request: self.supplier_shipments_block.update_expenses_complete(shipment_id, payload.get("expenses_complete"), operator_request=request))

    @_heavy_http_method
    def handle_our_wb_cost_recalculate_request(self, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        result = self.our_wb_cost_block.rebuild_all()
        rebuilt = asdict(result)
        finance_recalculation = (
            self.wb_finance_weekly_block.recalculate_stale_cost_weeks()
        )
        return {
            "contract_name": "sheet_vitrina_v1_our_wb_cost_recalculate",
            "status": "ok",
            "result": rebuilt,
            "wb_finance_cost_recalculation": finance_recalculation,
            "requested": dict(payload or {}),
        }

    def handle_our_wb_cost_status_request(self) -> dict[str, Any]:
        return {
            "contract_name": "sheet_vitrina_v1_our_wb_cost_status",
            "status": "ok",
            "result": self.our_wb_cost_block.status(),
        }

    def handle_own_product_capital_recalculate_request(
        self,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        requested = dict(payload or {})
        result = self.own_product_capital_block.recalculate(
            date_from=str(requested.get("date_from") or "") or None,
            date_to=str(requested.get("date_to") or "") or None,
        )
        return {
            "contract_name": "sheet_vitrina_v1_own_product_capital_recalculate",
            "status": "ok",
            "result": asdict(result),
            "requested": requested,
        }

    def handle_own_product_capital_status_request(self) -> dict[str, Any]:
        return self.own_product_capital_block.status()

    def handle_supplier_shipments_delete_request(self, shipment_id: str, payload: Mapping[str, Any] | None = None, *, actor: str = "operator", request_scope: str = "local_operator") -> dict[str, Any]:
        from packages.application import operator_supplier_shipments as receipts
        return receipts.execute(self.runtime, action="archive", payload=payload or {}, shipment_id=shipment_id,
            actor=actor, request_scope=request_scope,
            write=lambda request: self.supplier_shipments_block.delete_shipment(shipment_id, operator_request=request))

    def handle_supplier_shipments_rematch_request(self, shipment_id: str, payload: Mapping[str, Any], *, actor: str = "operator", request_scope: str = "local_operator") -> dict[str, Any]:
        from packages.application import operator_supplier_shipments as receipts
        return receipts.execute(self.runtime, action="rematch", payload=payload, shipment_id=shipment_id,
            actor=actor, request_scope=request_scope,
            write=lambda request: self.supplier_shipments_block.rematch_shipment(shipment_id, receipts.source_payload(payload), operator_request=request))

    def handle_supplier_shipments_price_check_request(
        self, shipment_id: str, payload: Mapping[str, Any], *, actor: str = "", request_scope: str = "local_operator", native_actor: str | None = None,
    ) -> dict[str, Any]:
        from packages.application import operator_supplier_shipments as receipts
        context = payload.get("context") if isinstance(payload, Mapping) else {}
        return receipts.execute(self.runtime, action="price_check", payload=payload, shipment_id=shipment_id,
            actor=actor, request_scope=request_scope,
            write=lambda request: self.supplier_shipments_block.recheck_shipment_prices(shipment_id,
                actor=native_actor or actor, context=context if isinstance(context, Mapping) else {}, operator_request=request))

    def handle_supplier_operator_request_read(self, request_id: str, *, request_scope: str, supplier_safe: bool = False) -> dict[str, Any]:
        from packages.application import operator_supplier_shipments as receipts
        return receipts.read_request(self.runtime.db_path, request_id, request_scope=request_scope, supplier_safe=supplier_safe)

    def handle_supplier_shipments_price_backfill_request(self) -> dict[str, Any]:
        return self.supplier_shipments_block.backfill_price_conformity_checks()

    def handle_supplier_shipments_invoice_request(self, shipment_id: str) -> tuple[bytes, str, str]:
        return self.supplier_shipments_block.download_invoice(shipment_id)

    def handle_supplier_shipments_contract_request(self, shipment_id: str) -> tuple[bytes, str, str]:
        return self.supplier_shipments_block.download_shipment_contract(shipment_id)

    def handle_supplier_shipment_registry_request(self) -> dict[str, Any]:
        return self.supplier_financial_documents_block.list_shipment_registry()

    def handle_supplier_shipment_registry_compare_quote_request(
        self,
        shipment_id: str,
        file_bytes: bytes,
        *,
        uploaded_filename: str | None = None,
        uploaded_content_type: str | None = None,
    ) -> dict[str, Any]:
        return self.supplier_financial_documents_block.compare_registry_quote(
            shipment_id,
            file_bytes=file_bytes,
            uploaded_filename=uploaded_filename,
            uploaded_content_type=uploaded_content_type,
        )

    def handle_supplier_financial_documents_list_request(self, shipment_id: str) -> dict[str, Any]:
        return self.supplier_financial_documents_block.list_documents(shipment_id)

    def handle_supplier_order_documents_list_request(
        self,
        shipment_id: str,
        *,
        refresh_saved_parses: bool = True,
    ) -> dict[str, Any]:
        shipment = self.supplier_shipments_block.get_shipment(shipment_id)
        for prefix in ("invoice", "contract"):
            document_id = str(shipment.get(f"{prefix}_document_id") or "")
            document = self.runtime.load_trade_document(document_id) if document_id else None
            if document is not None:
                shipment[f"{prefix}_file_sha256"] = str(document.get("file_sha256") or "")
        financial_payload = self.supplier_financial_documents_block.list_documents(
            shipment_id,
            refresh_saved_parses=refresh_saved_parses,
        )
        financial_documents = [
            {
                **apply_supplier_order_document_match(dict(item), shipment),
                "document_origin": "operator",
                "document_action": {
                    "enabled": item.get("bank_order_id", shipment_id) == shipment_id,
                    "kind": "audited_exclusion",
                    "label": "Исключить документ",
                    "reason": "" if item.get("bank_order_id", shipment_id) == shipment_id else "Оригинал привязан к другой поставке.",
                },
            }
            for item in financial_payload.get("documents") or []
        ]
        financial_document_ids = {str(item.get("document_id") or "") for item in financial_documents if str(item.get("document_id") or "")}
        from packages.application import supplier_payment_parts as invoice_parts
        facts = invoice_parts.runtime_sources(self.runtime, shipment_id)
        facts = invoice_parts.dto_sources(facts) if facts is not None else None
        cny_status = ({"documents": [CnyLedgerBlock._with_download_path(self.cny_ledger_block, item) for item in facts["cny_documents"]]}
                      if facts is not None else self.cny_ledger_block.get_status())
        shipment_cny_documents = [
            item
            for item in cny_status.get("documents") or []
            if str(item.get("source_order_id") or "") == str(shipment_id or "")
            and str(item.get("status") or "") != CNY_DOCUMENT_STATUS_EXCLUDED
        ]
        cny_documents = [
            {
                **self._supplier_order_cny_document_row(item),
                "document_origin": "operator",
                "document_action": {
                    "enabled": not item.get("invoice_payment_line") and not bool(
                        str(item.get("linked_financial_document_id") or "").strip()
                    ),
                    "kind": "audited_exclusion",
                    "label": "Исключить документ",
                    "reason": (
                        ""
                        if not str(item.get("linked_financial_document_id") or "").strip()
                        else "Документ создан из финансового источника; исключите исходный финансовый документ."
                    ),
                },
            }
            for item in shipment_cny_documents
            if str(item.get("linked_financial_document_id") or "").strip() not in financial_document_ids
        ]
        from packages.application.supplier_financial_documents import (
            build_supplier_payment_readiness,
            build_supplier_payment_fee_blocks,
        )

        payment_readiness = dict(shipment.get("payment_readiness") or {}) or build_supplier_payment_readiness(
            shipment,
            shipment_cny_documents,
        )
        payment_documents = [
            self._supplier_order_cny_document_row(item)
            for item in shipment_cny_documents
            if str(item.get("document_type") or "") == CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT
        ]
        payment_fee_projection = build_supplier_payment_fee_blocks(
            payment_readiness=payment_readiness,
            payment_documents=shipment_cny_documents,
            financial_documents=financial_documents,
            expense_lines=financial_payload.get("expense_lines") or [],
            bank_operation_assignments=[
                item
                for item in (facts["bank_operation_assignments"] if facts is not None else self.runtime.list_supplier_bank_operation_assignments())
                if str(item.get("supplier_order_id") or "") == str(shipment_id or "")
            ],
            zero_fee_confirmations=facts["payment_fee_confirmations"] if facts is not None else self.runtime.list_supplier_payment_fee_confirmations(shipment_id),
        )
        checklist = _build_supplier_order_documents_checklist(
            shipment=shipment,
            financial_documents=financial_documents,
        )
        checklist.extend(
            _build_supplier_payment_checklist(
                payment_readiness=payment_readiness,
                payment_documents=payment_documents,
                payment_fee_blocks=payment_fee_projection["blocks"],
            )
        )
        operator_document_ids = {
            *financial_document_ids,
            *{
                str(item.get("document_id") or "")
                for item in shipment_cny_documents
                if str(item.get("document_id") or "")
            },
        }
        actionable_document_ids = {
            *financial_document_ids,
            *{
                str(item.get("document_id") or "")
                for item in shipment_cny_documents
                if str(item.get("document_id") or "") and not item.get("invoice_payment_line")
                and not str(item.get("linked_financial_document_id") or "").strip()
            },
        }
        checklist = [
            {
                **item,
                "document_origin": (
                    "operator"
                    if str(item.get("document_id") or "")
                    in operator_document_ids
                    else "system"
                ),
                "document_action": item.get("document_action") or {
                    "enabled": (
                        str(item.get("document_id") or "")
                        in actionable_document_ids
                    ),
                    "kind": (
                        "audited_exclusion"
                        if str(item.get("document_id") or "")
                        in actionable_document_ids
                        else "none"
                    ),
                    "label": (
                        "Исключить документ"
                        if str(item.get("document_id") or "")
                        in actionable_document_ids
                        else "Системный документ"
                    ),
                    "reason": (
                        ""
                        if str(item.get("document_id") or "")
                        in actionable_document_ids
                        else (
                            "Системный документ управляется из карточки поставки."
                            if item.get("is_uploaded")
                            else "Документ ещё не загружен."
                        )
                    ),
                },
            }
            for item in checklist
        ]
        canonical_breakdown = dict(shipment.get("supplier_cost_breakdown") or {})
        checklist = attach_supplier_document_expense_allocations(checklist, canonical_breakdown)
        cny_documents = attach_supplier_document_expense_allocations(cny_documents, canonical_breakdown)
        financial_documents = attach_supplier_document_expense_allocations(
            financial_documents,
            canonical_breakdown,
        )
        return {
            "contract_name": "sheet_vitrina_v1_supplier_order_documents",
            "status": "ok",
            "supplier_order_id": shipment_id,
            "shipment": shipment,
            "expense_allocation": project_supplier_order_expense_allocation(canonical_breakdown),
            "payment_readiness": payment_readiness,
            "payment_fee_blocks": payment_fee_projection["blocks"],
            "financial_readiness": dict(shipment.get("financial_readiness") or {}),
            "required_document_types": list(SUPPLIER_ORDER_REQUIRED_DOCUMENT_TYPES),
            "required_documents": [
                *checklist,
                *[
                    item
                    for item in cny_documents
                    if str(item.get("document_type") or "")
                    != CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT
                ],
            ],
            "documents": [*financial_documents, *cny_documents],
            "archived_documents": [
                *list(financial_payload.get("archived_documents") or []),
                *[
                    {
                        **self._supplier_order_cny_document_row(item),
                        "document_origin": "operator",
                        "archived": True,
                    }
                    for item in cny_status.get("documents") or []
                    if str(item.get("source_order_id") or "") == str(shipment_id or "")
                    and str(item.get("status") or "") == CNY_DOCUMENT_STATUS_EXCLUDED
                    and not str(item.get("linked_financial_document_id") or "").strip()
                ],
            ],
            "expense_lines": list(financial_payload.get("expense_lines") or []),
            "summary": financial_payload.get("summary") or {},
            "package_downloads": {
                "all": {
                    "download_path": _supplier_order_documents_archive_path(shipment_id, "archive.zip"),
                    "label": "Скачать все документы",
                },
                "logistics": {
                    "download_path": _supplier_order_documents_archive_path(shipment_id, "logistics-package.zip"),
                    "label": "Скачать пакет для логистов",
                    "document_types": list(SUPPLIER_ORDER_LOGISTICS_PACKAGE_DOCUMENT_TYPES),
                },
                "accounting": {
                    "download_path": _supplier_order_documents_archive_path(shipment_id, "accounting-package.zip"),
                    "label": "Скачать пакет для бухгалтерии",
                    "document_types": list(SUPPLIER_ORDER_ACCOUNTING_PACKAGE_DOCUMENT_TYPES),
                    "generated_document_type": "customs_declaration_breakdown_xlsx",
                },
            },
            "missing_required_types": [
                str(item.get("document_type") or "")
                for item in checklist
                if not bool(item.get("is_uploaded")) and bool(item.get("required"))
            ],
        }

    def handle_supplier_order_documents_archive_request(
        self,
        shipment_id: str,
        *,
        package_kind: str,
    ) -> tuple[bytes, str, dict[str, Any]]:
        documents_payload = self.handle_supplier_order_documents_list_request(
            shipment_id,
            refresh_saved_parses=False,
        )
        package_type = {
            "logistics-package.zip": "logistics",
            "accounting-package.zip": "accounting",
        }.get(package_kind, "all")
        archive_bytes, receipt = _build_supplier_order_documents_archive(
            documents_payload,
            package_type=package_type,
            file_loader=lambda item: self._load_supplier_order_document_file(shipment_id, item),
            nomenclature_items=self.runtime.list_nomenclature_items(active_only=True),
            customs_parser=lambda body, filename: parse_financial_document_pdf(
                body,
                filename=filename,
                text_extractor=self.supplier_financial_documents_block.pdf_text_extractor,
            ),
        )
        invoice_no = str((documents_payload.get("shipment") or {}).get("invoice_no") or shipment_id or "supplier-order").strip()
        filename = _safe_archive_filename(f"{invoice_no}-{package_type}-documents.zip")
        return archive_bytes, filename, receipt

    def _native_handle_supplier_payment_zero_fee_confirmation_request(
        self,
        shipment_id: str,
        payment_document_id: str,
        payload: Mapping[str, Any],
        *,
        actor: str,
    ) -> dict[str, Any]:
        """Record audited zero-fee evidence for one existing canonical payment."""

        normalized_shipment_id = str(shipment_id or "").strip()
        normalized_payment_id = str(payment_document_id or "").strip()
        reason = str(payload.get("reason") or "").strip()
        if not reason:
            raise ValueError("Причина подтверждения отсутствия комиссий обязательна.")
        if not str(actor or "").strip():
            raise ValueError("actor is required for zero-fee confirmation")
        self.supplier_shipments_block.get_shipment(normalized_shipment_id)
        payment = self.runtime.load_cny_document(normalized_payment_id)
        if (
            payment is None
            or str(payment.get("source_order_id") or "") != normalized_shipment_id
            or str(payment.get("document_type") or "")
            != CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT
            or str(payment.get("status") or payment.get("parse_status") or "")
            not in {
                CNY_DOCUMENT_STATUS_POSTED,
                FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED,
                FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED,
            }
        ):
            raise ValueError(
                "Подтвердить отсутствие комиссий можно только для существующего подтверждённого платежа."
            )
        from packages.application.supplier_financial_documents import (
            supplier_payment_fee_fingerprint,
        )

        payment_fingerprint = supplier_payment_fee_fingerprint(payment)
        confirmation_id = "spfc_" + hashlib.sha256(
            f"{normalized_shipment_id}|{normalized_payment_id}|zero_fee".encode("utf-8")
        ).hexdigest()
        confirmation = self.runtime.save_supplier_payment_zero_fee_confirmation(
            confirmation_id=confirmation_id,
            supplier_order_id=normalized_shipment_id,
            payment_document_id=normalized_payment_id,
            payment_fingerprint=payment_fingerprint,
            reason=reason,
            actor=str(actor or "").strip(),
            confirmed_at=self.activated_at_factory(),
        )
        from packages.application.operator_supplier_financial import active
        if active() is not None:
            return {'confirmation':confirmation,'document_id':confirmation_id,'readback_confirmed':True,'status':'pending'}
        recalculation = (
            self.supplier_financial_documents_block._enqueue_functional_recalculation(
                normalized_shipment_id,
                source_id=confirmation_id,
                source_payload={
                    "document_date": str(payment.get("operation_date") or "")[:10],
                    "payment_document_id": normalized_payment_id,
                    "payment_fingerprint": payment_fingerprint,
                    "zero_fee_confirmation": confirmation,
                },
            )
        )
        readback = self.handle_supplier_order_documents_list_request(
            normalized_shipment_id,
            refresh_saved_parses=False,
        )
        block = next(
            (
                item
                for item in readback.get("payment_fee_blocks") or []
                if str(item.get("payment_document_id") or "")
                == normalized_payment_id
            ),
            {},
        )
        if str(block.get("evidence_source") or "") != "audited_zero_fee":
            raise ValueError("zero-fee confirmation readback did not close the payment fee block")
        return {
            "contract_name": "sheet_vitrina_v1_supplier_payment_zero_fee_confirmation",
            "status": "confirmed",
            "supplier_order_id": normalized_shipment_id,
            "payment_document_id": normalized_payment_id,
            "confirmation": confirmation,
            "payment_fee_block": block,
            "warehouse_targeted_recalculation": recalculation,
            "readback_confirmed": True,
        }

    def _load_supplier_order_document_file(self, shipment_id: str, item: Mapping[str, Any]) -> tuple[bytes, str, str]:
        document_type = str(item.get("document_type") or "")
        document_id = str(item.get("document_id") or "")
        if document_type == TRADE_DOCUMENT_TYPE_INVOICE:
            return self.supplier_shipments_block.download_invoice(shipment_id)
        if document_type == TRADE_DOCUMENT_TYPE_CONTRACT:
            return self.supplier_shipments_block.download_shipment_contract(shipment_id)
        if str(item.get("source") or "") == "cny_document" and document_id:
            return self.cny_ledger_block.download_document_file(document_id)
        if document_id:
            return self.supplier_financial_documents_block.download_document_file(str(item.get("bank_order_id") or shipment_id), document_id)
        raise ValueError(f"document file is missing: {document_type}")

    def handle_supplier_financial_documents_upload_request(
        self,
        shipment_id: str,
        file_bytes: bytes,
        *,
        uploaded_filename: str | None = None,
        uploaded_content_type: str | None = None,
        fields: Mapping[str, Any] | None = None,
        actor: str = "",
    ) -> dict[str, Any]:
        upload_fields = dict(fields or {})
        suffix = Path(str(uploaded_filename or "")).suffix.lower()
        if suffix == ".pdf":
            preview = self.cny_ledger_block.parse_document_preview(
                file_bytes,
                uploaded_filename=uploaded_filename,
            )
            preview_type = str((preview.get("normalized_parse") or {}).get("document_type") or "")
            if preview_type in {CNY_DOCUMENT_TYPE_CONVERSION_PURCHASE, CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT}:
                return self._preview_supplier_cny_document_upload(
                    shipment_id=shipment_id,
                    file_bytes=file_bytes,
                    uploaded_filename=str(uploaded_filename or ""),
                    uploaded_content_type=str(uploaded_content_type or ""),
                    preview=preview,
                    payment_date=str(upload_fields.get("payment_date") or ""),
                    actor=actor,
                    propose_payment_allocation=str(upload_fields.get("propose_payment_allocation") or "").lower() == "true",
                )
        return self.supplier_financial_documents_block.preview_document_upload(
            shipment_id,
            file_bytes=file_bytes,
            uploaded_filename=uploaded_filename,
            uploaded_content_type=uploaded_content_type,
            manual_payment_date=str(upload_fields.get("payment_date") or "") or None,
            actor=actor,
        )

    def _execute_supplier_financial(self, action, shipment_id, payload, *, document_id='', actor='', request_scope='local_operator'):
        from packages.application import operator_supplier_financial as receipts
        from packages.application.operator_supplier_shipments import source_payload
        body=source_payload(payload)
        if action=='confirm_upload':
            tokens=[str(token or '').strip() for token in body.get('confirmation_tokens') or [body.get('confirmation_token')]]
            manifest=[{'child_key':token or 'upload','kind':'financial','subject_id':'','confirmation_token':token} for token in tokens]
        else:
            manifest=[{'child_key':document_id or 'action','kind':'zero_fee' if action=='zero_fee' else 'financial','subject_id':document_id}]
        def validate():
            self.supplier_shipments_block.get_shipment(shipment_id)
            owners={shipment_id}
            if not manifest or len(manifest)>32 or len({r['child_key'] for r in manifest})!=len(manifest):
                raise ValueError('financial batch requires 1..32 distinct child identities')
            if action=='confirm_upload':
                previews=[]
                for item in manifest:
                    preview=self.runtime.load_supplier_confirmation_preview(item['confirmation_token'])
                    if not preview or preview.get('supplier_order_id')!=shipment_id or preview.get('confirmation_type') not in {'financial_document_upload','supplier_cny_document_upload'}:
                        raise ValueError('confirmation token does not match this supplier source')
                    if preview.get('consumed_at') and not (preview.get('result') or {}).get('durable_preview'):
                        saved_id=str((preview.get('result') or {}).get('document_id') or '')
                        saved=(self.runtime.load_cny_document(saved_id) if preview['confirmation_type']=='supplier_cny_document_upload' else self.runtime.load_supplier_financial_document(supplier_order_id=shipment_id,document_id=saved_id))
                        if not saved or str(saved.get('file_sha256') or '')!=preview['source_sha256'] or str(saved.get('source_order_id') or saved.get('supplier_order_id') or '')!=shipment_id or str(saved.get('status') or saved.get('parse_status') or '')=='excluded':
                            raise ValueError('confirmed token no longer names the exact active source; request a new preview')
                    if not preview.get('consumed_at'):
                        if _timestamp_as_utc(preview['expires_at'])<=_timestamp_as_utc(self.activated_at_factory()):
                            raise ValueError('confirmation token expired; request a new preview')
                        current=self._supplier_cny_target_revision(shipment_id) if preview['confirmation_type']=='supplier_cny_document_upload' else self.supplier_financial_documents_block._financial_target_revision(shipment_id)
                        if preview['target_revision']!=current:
                            raise ValueError('confirmation token is stale; source dependencies changed')
                    item['kind']='cny' if preview['confirmation_type']=='supplier_cny_document_upload' else 'financial'
                    previews.append(preview)
                    if item['kind']=='cny':
                        owners.update(str(d.get('source_order_id') or '') for d in self.runtime.list_cny_documents() if d.get('file_sha256')==preview.get('source_sha256'))
                semantic={}
                for preview in previews:
                    key=_supplier_upload_preview_semantic_key(preview)
                    if any(key):semantic.setdefault(key,set()).add(preview.get('source_sha256'))
                if any(len(values)>1 for values in semantic.values()) and (not body.get('allow_semantic_duplicate') or not str(body.get('duplicate_reason') or '').strip()):
                    raise ValueError('batch semantic duplicate requires explicit confirmation and a reason')
            elif action=='zero_fee':
                manifest[0]['subject_id']='spfc_'+hashlib.sha256((shipment_id+'|'+document_id+'|zero_fee').encode()).hexdigest()
            else:
                item=self.runtime.load_cny_document(document_id)
                if item is not None:
                    manifest[0]['kind']='cny'
                    owners.add(str(item.get('source_order_id') or ''))
            return owners
        def write(child):
            if action=='confirm_upload':
                result=self._confirm_supplier_upload_token(shipment_id=shipment_id,confirmation_token=child['confirmation_token'],payload=body,skip_target_revision_check=True,actor=actor)
            elif action=='confirm_import':
                result=self._native_handle_supplier_financial_document_confirm_import_request(shipment_id,document_id,
                    selected_operation_ids=body.get('selected_operation_ids'),expected_source_sha256=body.get('source_sha256'),expected_target_revision=body.get('target_revision'))
            elif action=='exclude':
                result=self._handle_supplier_financial_document_delete_request(shipment_id,document_id,str(body.get('confirmation_token') or ''),actor=actor)
            elif action=='status':
                result=self._native_handle_supplier_financial_document_patch_request(shipment_id,document_id,body)
            else:
                result=self._native_handle_supplier_payment_zero_fee_confirmation_request(shipment_id,document_id,body,actor=actor)
            if not child.get('saved') and not (result.get('preview_required') and result.get('active_saved') is False):
                subject=str(result.get('document_id') or document_id)
                if subject:
                    if action == 'confirm_import' and result.get('idempotent'):
                        child['subject_id'] = subject
                    receipts.adopt_existing(self.runtime,kind=child['kind'],subject_id=subject,owners=child['expected_owners'])
            return result
        def after(child,result):
            if child.get('core_needed') and not child.get('core_done'):
                self.cny_ledger_block.replay_ledger(reason='supplier_attachment_source')
        return receipts.execute(self.runtime,action=action,payload=payload,shipment_id=shipment_id,actor=actor,request_scope=request_scope,manifest=manifest,validate=validate,write_child=write,after_source=after)

    def handle_supplier_financial_operator_request_read(self, shipment_id, request_id, *, request_scope):
        from packages.application.operator_supplier_financial import read_request
        return read_request(self.runtime.runtime_dir,self.runtime.db_path,request_id,request_scope=request_scope,shipment_id=shipment_id)

    def handle_supplier_payment_zero_fee_confirmation_request(self, shipment_id, payment_document_id, payload, *, actor, request_scope='local_operator'):
        from packages.application.supplier_payment_parts import owners
        payment = self.runtime.load_cny_document(payment_document_id) or {}
        if shipment_id in owners(payment):
            shipment_id = payment["source_order_id"]
        if payload.get('request_id'):
            return self._execute_supplier_financial('zero_fee',shipment_id,payload,document_id=payment_document_id,actor=actor,request_scope=request_scope)
        return self._native_handle_supplier_payment_zero_fee_confirmation_request(shipment_id,payment_document_id,payload,actor=actor)

    def handle_supplier_financial_document_patch_request(self, shipment_id, document_id, payload, *, actor='', request_scope='local_operator'):
        if payload.get('request_id'):
            return self._execute_supplier_financial('status',shipment_id,payload,document_id=document_id,actor=actor,request_scope=request_scope)
        return self._native_handle_supplier_financial_document_patch_request(shipment_id,document_id,payload)

    def handle_supplier_financial_document_confirm_import_request(self, shipment_id, document_id, *, selected_operation_ids=None,expected_source_sha256=None,expected_target_revision=None,operator_payload=None,actor='',request_scope='local_operator'):
        if operator_payload and operator_payload.get('request_id'):
            return self._execute_supplier_financial('confirm_import',shipment_id,operator_payload,document_id=document_id,actor=actor,request_scope=request_scope)
        return self._native_handle_supplier_financial_document_confirm_import_request(shipment_id,document_id,selected_operation_ids=selected_operation_ids,expected_source_sha256=expected_source_sha256,expected_target_revision=expected_target_revision)

    def handle_supplier_financial_documents_confirm_upload_request(
        self,
        shipment_id: str,
        payload: Mapping[str, Any],
        *, actor: str = '', request_scope: str = 'local_operator',
    ) -> dict[str, Any]:
        if payload.get('request_id'):
            return self._execute_supplier_financial('confirm_upload', shipment_id, payload, actor=actor, request_scope=request_scope)
        with self._supplier_confirmation_lock:
            return self._handle_supplier_financial_documents_confirm_upload_request(
                shipment_id,
                payload,
                actor=actor,
            )

    def _handle_supplier_financial_documents_confirm_upload_request(
        self,
        shipment_id: str,
        payload: Mapping[str, Any],
        *, actor: str = "",
    ) -> dict[str, Any]:
        batch_tokens = [
            str(item or "").strip()
            for item in payload.get("confirmation_tokens") or []
            if str(item or "").strip()
        ]
        if batch_tokens:
            previews = []
            for token in batch_tokens:
                preview = self.runtime.load_supplier_confirmation_preview(token)
                if (
                    preview is None
                    or str(preview.get("supplier_order_id") or "") != shipment_id
                    or str(preview.get("confirmation_type") or "")
                    not in {
                        "financial_document_upload",
                        "supplier_cny_document_upload",
                    }
                ):
                    raise ValueError(
                        "batch confirmation token does not match the target shipment"
                    )
                previews.append(preview)
            for preview in previews:
                if preview.get("consumed_at"):
                    continue
                if _timestamp_as_utc(
                    str(preview.get("expires_at") or "")
                ) <= _timestamp_as_utc(self.activated_at_factory()):
                    raise ValueError(
                        "batch confirmation token expired; request new previews"
                    )
                confirmation_type = str(preview.get("confirmation_type") or "")
                current_revision = (
                    self._supplier_cny_target_revision(shipment_id)
                    if confirmation_type == "supplier_cny_document_upload"
                    else self.supplier_financial_documents_block._financial_target_revision(
                        shipment_id
                    )
                )
                if str(preview.get("target_revision") or "") != current_revision:
                    raise ValueError(
                        "batch confirmation token is stale; request new previews"
                    )
            semantic_keys: dict[tuple[str, str, str, str, str], set[str]] = {}
            for preview in previews:
                key = _supplier_upload_preview_semantic_key(preview)
                if any(key):
                    semantic_keys.setdefault(key, set()).add(
                        str(preview.get("source_sha256") or "")
                    )
            has_cross_file_semantic_duplicate = any(
                len(source_hashes) > 1
                for source_hashes in semantic_keys.values()
            )
            if has_cross_file_semantic_duplicate and (
                not bool(payload.get("allow_semantic_duplicate"))
                or not str(payload.get("duplicate_reason") or "").strip()
            ):
                raise ValueError(
                    "batch contains probable semantic duplicates; explicit reason is required"
                )
            results = [
                self._confirm_supplier_upload_token(
                    shipment_id=shipment_id,
                    confirmation_token=token,
                    payload=payload,
                    skip_target_revision_check=True,
                    actor=actor,
                )
                for token in batch_tokens
            ]
            return {
                "contract_name": "sheet_vitrina_v1_supplier_financial_document_batch_commit",
                "status": "ok",
                "outcome": "batch_confirmed",
                "supplier_order_id": shipment_id,
                "document_ids": [
                    str(item.get("document_id") or "") for item in results
                ],
                "results": results,
                "readback_confirmed": all(
                    bool(item.get("readback_confirmed")) for item in results
                ),
            }
        token = str(payload.get("confirmation_token") or "")
        return self._confirm_supplier_upload_token(
            shipment_id=shipment_id,
            confirmation_token=token,
            payload=payload,
            actor=actor,
        )

    def _confirm_supplier_upload_token(
        self,
        *,
        shipment_id: str,
        confirmation_token: str,
        payload: Mapping[str, Any],
        skip_target_revision_check: bool = False,
        actor: str = "",
    ) -> dict[str, Any]:
        stored_preview = self.runtime.load_supplier_confirmation_preview(
            confirmation_token
        )
        if (
            stored_preview is not None
            and str(stored_preview.get("confirmation_type") or "")
            == "supplier_cny_document_upload"
        ):
            return self._confirm_supplier_cny_document_upload(
                shipment_id=shipment_id,
                confirmation_token=confirmation_token,
                allow_relink=bool(payload.get("allow_relink")),
                allow_semantic_duplicate=bool(
                    payload.get("allow_semantic_duplicate")
                ),
                duplicate_reason=str(payload.get("duplicate_reason") or ""),
                skip_target_revision_check=skip_target_revision_check,
                actor=actor,
            )
        return self.supplier_financial_documents_block.confirm_document_upload(
            shipment_id,
            confirmation_token=confirmation_token,
            allow_semantic_duplicate=bool(
                payload.get("allow_semantic_duplicate")
            ),
            duplicate_reason=str(payload.get("duplicate_reason") or ""),
            selected_result_ids=(
                dict(payload.get("selected_result_ids_by_token") or {}).get(
                    confirmation_token
                )
                if confirmation_token
                in dict(payload.get("selected_result_ids_by_token") or {})
                else payload.get("selected_result_ids")
            ),
            skip_target_revision_check=skip_target_revision_check,
        )

    def _preview_supplier_cny_document_upload(
        self,
        *,
        shipment_id: str,
        file_bytes: bytes,
        uploaded_filename: str,
        uploaded_content_type: str,
        preview: Mapping[str, Any],
        payment_date: str,
        actor: str,
        propose_payment_allocation: bool = False,
    ) -> dict[str, Any]:
        normalized = dict(preview.get("normalized_parse") or {})
        if not str(
            normalized.get("operation_date")
            or normalized.get("document_date")
            or ""
        ).strip() and not payment_date:
            return {
                "contract_name": "sheet_vitrina_v1_supplier_financial_document_preview",
                "status": "payment_date_required",
                "preview_required": True,
                "durable_saved": False,
                "active_saved": False,
                "manual_field": "payment_date",
                "message": "Дата платежа не распознана. Укажите и подтвердите дату платежа.",
                "normalized_parse": normalized,
                "warnings": list(preview.get("warnings") or []),
            }
        token = "sfc_" + uuid4().hex
        source_sha256 = hashlib.sha256(file_bytes).hexdigest()
        now = self.activated_at_factory()
        payment_allocation, allocation_target_revision = self._supplier_cny_payment_allocation_proposal(
            shipment_id, normalized, source_sha256=source_sha256, actor=actor, confirmed_at=now,
        ) if propose_payment_allocation else (None, None)
        filename = Path(uploaded_filename or "cny-document.pdf").name
        staging_dir = self.runtime.runtime_dir / "supplier_financial_staging" / token
        staging_dir.mkdir(parents=True, exist_ok=False)
        staging_path = staging_dir / filename
        staging_path.write_bytes(file_bytes)
        now = self.activated_at_factory()
        expires_at = (
            _timestamp_as_utc(now) + timedelta(minutes=15)
        ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        source_sha256 = hashlib.sha256(file_bytes).hexdigest()
        target_revision = self._supplier_cny_target_revision(shipment_id)
        self.runtime.save_supplier_confirmation_preview(
            token=token,
            confirmation_type="supplier_cny_document_upload",
            supplier_order_id=shipment_id,
            subject_id="",
            target_revision=target_revision,
            source_sha256=source_sha256,
            payload={
                "filename": filename,
                "content_type": uploaded_content_type,
                "staging_path": str(
                    staging_path.relative_to(self.runtime.runtime_dir)
                ),
                "payment_date": payment_date,
                "actor": actor,
                "normalized_parse": normalized,
                "payment_allocation": payment_allocation,
                "allocation_target_revision": allocation_target_revision,
            },
            created_at=now,
            expires_at=expires_at,
        )
        all_documents = list(self.runtime.list_cny_documents())
        exact_duplicates = [
            item
            for item in all_documents
            if str(item.get("file_sha256") or "") == source_sha256
        ]
        from packages.application import supplier_payment_parts as invoice_parts
        exact_duplicate = exact_duplicates[0] if exact_duplicates else None
        duplicate_action = "create"
        if exact_duplicate is not None:
            duplicate_shipment_id = str(
                exact_duplicate.get("source_order_id") or ""
            ).strip()
            duplicate_is_excluded = (
                str(exact_duplicate.get("status") or "")
                == CNY_DOCUMENT_STATUS_EXCLUDED
            )
            if duplicate_is_excluded:
                duplicate_action = (
                    "restore"
                    if duplicate_shipment_id == shipment_id
                    else "restore_relink"
                )
            elif duplicate_shipment_id == shipment_id or shipment_id in invoice_parts.owners(exact_duplicate):
                duplicate_action = "already_present"
            else:
                duplicate_action = "conflict_other_shipment"

        semantic_key = (
            str(normalized.get("document_type") or ""),
            str(
                normalized.get("document_number")
                or normalized.get("transfer_application_number")
                or ""
            ).strip().lower(),
            str(
                normalized.get("operation_date")
                or normalized.get("document_date")
                or payment_date
                or ""
            ),
            _canonical_semantic_number(
                normalized.get("cny_amount")
                or normalized.get("transfer_amount")
                or normalized.get("rub_amount")
                or ""
            ),
            str(normalized.get("currency") or "").upper(),
        )
        semantic_duplicates = []
        if exact_duplicate is None:
            for item in all_documents:
                parsed = dict(item.get("parsed_payload") or {})
                item_key = (
                    str(item.get("document_type") or ""),
                    str(
                        item.get("document_number")
                        or parsed.get("document_number")
                        or parsed.get("transfer_application_number")
                        or ""
                    ).strip().lower(),
                    str(
                        item.get("operation_date")
                        or parsed.get("operation_date")
                        or parsed.get("document_date")
                        or ""
                    ),
                    _canonical_semantic_number(
                        item.get("cny_amount")
                        or parsed.get("cny_amount")
                        or parsed.get("transfer_amount")
                        or item.get("rub_amount")
                        or ""
                    ),
                    str(item.get("currency") or parsed.get("currency") or "").upper(),
                )
                if item_key == semantic_key:
                    semantic_duplicates.append(item)
            if semantic_duplicates:
                duplicate_action = "semantic_warning"

        duplicate_rows = [
            {
                "document_id": str(item.get("document_id") or ""),
                "supplier_order_id": str(item.get("source_order_id") or ""),
                "shipment": (
                    self.supplier_financial_documents_block._shipment_identity(
                        str(item.get("source_order_id") or "")
                    )
                    if str(item.get("source_order_id") or "")
                    else {}
                ),
                "status": str(item.get("status") or ""),
                "file_sha256": str(item.get("file_sha256") or ""),
                "document_number": str(item.get("document_number") or ""),
                "operation_date": str(item.get("operation_date") or ""),
                "amount": item.get("cny_amount") or item.get("rub_amount"),
                "currency": str(item.get("currency") or ""),
            }
            for item in [*exact_duplicates, *semantic_duplicates]
        ]
        warning_by_action = {
            "already_present": "Тот же файл уже активен в этой поставке; будет возвращена существующая строка.",
            "conflict_other_shipment": "Тот же файл уже активен в другой поставке. Требуется явный перенос.",
            "restore": "Тот же файл находится в архиве этой поставки; будет предложено восстановление.",
            "restore_relink": "Тот же файл находится в архиве другой поставки; требуется явное восстановление с переносом.",
            "semantic_warning": "Реквизиты совпадают с другим документом при отличающемся SHA; вероятный дубликат.",
        }
        preview_warnings = list(preview.get("warnings") or [])
        preview_errors = list(preview.get("errors") or [])
        detected_result = {
            "result_id": "result_" + hashlib.sha256(
                json.dumps(semantic_key, ensure_ascii=False).encode()
            ).hexdigest()[:24],
            "document_type": str(normalized.get("document_type") or ""),
            "category": str(normalized.get("document_type") or ""),
            "description": SUPPLIER_ORDER_DOCUMENT_LABELS_RU.get(
                str(normalized.get("document_type") or ""), "Финансовая операция"
            ),
            "amount": normalized.get("cny_amount")
            or normalized.get("transfer_amount")
            or normalized.get("rub_amount"),
            "currency": str(normalized.get("currency") or ""),
            "status": "parse_error" if preview_errors else "parsed",
            "confidence": "weak" if preview_errors else "probable" if preview_warnings else "strong",
            "reasons": list(dict(preview.get("classification") or {}).get("reasons") or []),
            "warnings": preview_warnings,
            "import_allowed": not preview_errors,
            "default_selected": not preview_errors,
        }
        return {
            "contract_name": "sheet_vitrina_v1_supplier_financial_document_preview",
            "status": "preview",
            "preview_required": True,
            "active_saved": False,
            "expense_lines_created": 0,
            "confirmation_token": token,
            "expires_at": expires_at,
            "supplier_order_id": shipment_id,
            "shipment": self.supplier_financial_documents_block._shipment_identity(
                shipment_id
            ),
            "document": {
                "document_type": str(normalized.get("document_type") or ""),
                "document_number": str(normalized.get("document_number") or ""),
                "document_date": str(
                    normalized.get("operation_date")
                    or normalized.get("document_date")
                    or payment_date
                ),
                "vendor": str(
                    normalized.get("vendor")
                    or normalized.get("beneficiary_customer")
                    or normalized.get("bank")
                    or ""
                ),
                "amount": normalized.get("cny_amount")
                or normalized.get("transfer_amount")
                or normalized.get("rub_amount"),
                "currency": str(normalized.get("currency") or ""),
                "filename": filename,
                "file_sha256": source_sha256,
            },
            "detected_results": [detected_result],
            "payment_allocation": payment_allocation,
            "warnings": [
                *list(preview.get("warnings") or []),
                *(
                    [warning_by_action[duplicate_action]]
                    if duplicate_action in warning_by_action
                    else []
                ),
            ],
            "errors": list(preview.get("errors") or []),
            "duplicate_action": duplicate_action,
            "outcome": (
                "conflict_other_shipment"
                if duplicate_action == "conflict_other_shipment"
                else ""
            ),
            "duplicates": duplicate_rows,
        }

    def _supplier_cny_payment_allocation_context(self, shipment_id: str) -> tuple[dict[str, Any], str, Decimal]:
        """Read exact invoice and confirmed settlement facts; never estimate a balance."""
        from packages.application.cny_ledger import supplier_payment_allocation
        from packages.application.operator_supplier_shipments import readonly
        from contextlib import closing
        with closing(readonly(self.runtime.db_path)) as conn:
            row = conn.execute("SELECT * FROM sheet_vitrina_v1_supplier_shipments WHERE shipment_id=?", (shipment_id,)).fetchone()
            header = dict(row) if row is not None else {}
            lines = [dict(row) for row in conn.execute("SELECT line_id,barcode,qty,unit_price,amount FROM sheet_vitrina_v1_supplier_shipment_lines WHERE shipment_id=? ORDER BY line_id", (shipment_id,))]
            documents = [dict(row) for row in conn.execute("SELECT * FROM sheet_vitrina_v1_cny_documents WHERE source_order_id=? AND document_type=? AND status<>? ORDER BY document_id", (shipment_id, CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT, CNY_DOCUMENT_STATUS_EXCLUDED))]
            operations = [dict(row) for row in conn.execute("SELECT * FROM sheet_vitrina_v1_cny_ledger_operations WHERE source_order_id=? AND operation_type='supplier_payment_out' ORDER BY sequence_key,operation_id", (shipment_id,))]
            from packages.application.supplier_invoice_versions import effective_version
            from packages.application.supplier_payment_parts import scoped_sources
            version = effective_version(conn, shipment_id) or {}
            if version.get("settlement"):
                header["invoice_amount_total"] = version["settlement"]["net_before_payments_cny"]
            shared = scoped_sources(conn, shipment_id)
            if shared is not None:
                documents = [d for d in shared["cny_documents"] if d["document_type"] == CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT and d["status"] != "excluded"]
                operations = [op for op in shared["cny_operations"] if op["operation_type"] == "supplier_payment_out"]
        by_document: dict[str, list[Mapping[str, Any]]] = {}
        for operation in operations:
            by_document.setdefault(str(operation.get("source_document_id") or ""), []).append(operation)
        paid = Decimal("0")
        for document in documents:
            allocation = supplier_payment_allocation(document)
            expected = Decimal(str(allocation["settlement_cny"] if allocation else document.get("cny_amount")))
            matches = by_document.pop(str(document["document_id"]), [])
            if document.get("status") != "posted" or len(matches) != 1:
                raise ValueError("Остаток к оплате не подтверждён: требуется завершить расчёт предыдущих платежей.")
            operation = matches[0]
            counted = operation.get("status") == "posted" or (operation.get("status") == "needs_review" and operation.get("error_reason") == "date_only_deterministic_sequence")
            if not counted or not expected.is_finite() or expected <= 0 or abs(Decimal(str(operation.get("cny_delta")))) != expected:
                raise ValueError("Остаток к оплате не подтверждён данными CNY.")
            paid += expected
        if by_document or (header.get("cny_paid_amount") not in (None, "") and Decimal(str(header["cny_paid_amount"])) != paid):
            raise ValueError("Остаток к оплате изменился; дождитесь пересчёта и повторите загрузку.")
        material = {
            "header": {key: header.get(key) for key in ("shipment_id", "invoice_no", "invoice_document_id", "invoice_amount_total", "source_file_sha256", "supplier_name", "contract_no", "contract_date", "currency", "archived_at")},
            "lines": lines,
            "payments": [{key: item.get(key) for key in ("document_id", "file_sha256", "cny_amount", "parsed_payload_json", "status")} for item in documents],
            "operations": [{key: item.get(key) for key in ("operation_id", "source_document_id", "operation_date", "cny_delta", "rub_value_delta", "status", "error_reason")} for item in operations],
        }
        revision = "sha256:" + hashlib.sha256(json.dumps(material, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return header, revision, paid

    def _supplier_cny_payment_allocation_proposal(self, shipment_id, normalized, *, source_sha256, actor, confirmed_at):
        if normalized.get("document_type") != CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT:
            return None, None
        if any(item.get("file_sha256") == source_sha256 for item in self.runtime.list_cny_documents()):
            return None, None
        from packages.application.cny_ledger import supplier_payment_allocation
        header, revision, paid = self._supplier_cny_payment_allocation_context(shipment_id)
        if header.get("archived_at") or str(header.get("currency") or "").upper() not in {"CNY", "RMB"}:
            raise ValueError("Распределение возможно только для активного инвойса в CNY.")
        try:
            total = Decimal(str(normalized.get("cny_amount") or normalized.get("transfer_amount")))
            invoice = Decimal(str(header.get("invoice_amount_total")))
            if not total.is_finite() or not invoice.is_finite() or total <= 0 or invoice <= 0:
                raise ValueError()
        except (ValueError, InvalidOperation):
            raise ValueError("Сумма платежа и итог инвойса должны быть подтверждены до распределения.") from None
        remaining = invoice - paid
        if total <= remaining:
            return None, revision
        if remaining <= 0:
            raise ValueError("Инвойс уже оплачен. Для полностью авансового платежа нужен отдельный учёт.")
        allocation = {"version": 1, "authority": "operator_confirmed", "source_order_id": shipment_id,
            "supplier_name": str(header.get("supplier_name") or ""), "contract_no": str(header.get("contract_no") or ""),
            "contract_date": str(header.get("contract_date") or ""), "actor": actor, "confirmed_at": confirmed_at,
            "reason": "Подтверждено в карточке поставки: остаток по инвойсу и отдельный аванс поставщику.",
            "settlement_cny": str(remaining), "advance_cny": str(total - remaining)}
        allocation = supplier_payment_allocation({"document_type": CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT, "source_order_id": shipment_id,
            "currency": normalized.get("currency"), "cny_amount": str(total),
            "parsed_payload": {**normalized, "supplier_payment_allocation": allocation}})
        return allocation, revision

    def _confirm_supplier_cny_document_upload(
        self,
        *,
        shipment_id: str,
        confirmation_token: str,
        allow_relink: bool = False,
        allow_semantic_duplicate: bool = False,
        duplicate_reason: str = "",
        skip_target_revision_check: bool = False,
        actor: str = "",
    ) -> dict[str, Any]:
        preview = self.runtime.load_supplier_confirmation_preview(
            confirmation_token
        )
        if (
            preview is None
            or str(preview.get("supplier_order_id") or "") != shipment_id
            or str(preview.get("confirmation_type") or "")
            != "supplier_cny_document_upload"
        ):
            raise ValueError("confirmation token does not match CNY upload")
        data = dict(preview.get("payload") or {})
        if data.get("allocation_target_revision"):
            from packages.application.operator_supplier_financial import active
            if active() is None:
                raise ValueError("Подтверждение распределения требует request_id для защищённого сохранения.")
        if data.get("allocation_target_revision") and str(data.get("actor") or "") != str(actor or ""):
            raise ValueError("payment allocation confirmation belongs to another operator")
        if preview.get("consumed_at"):
            stored_result = dict(preview.get("result") or {})
            if str(stored_result.get("status") or "") == "pending":
                document_id = str(stored_result.get("document_id") or "")
                recovery = self.cny_ledger_block.reconcile_document(
                    document_id,
                    reason="idempotent_supplier_document_upload",
                )
                resumed = {
                    **stored_result,
                    **recovery,
                    "status": (
                        "pending" if recovery.get("http_status") == 202 else "ok"
                    ),
                    "outcome": str(stored_result.get("outcome") or "already_present"),
                    "supplier_order_id": shipment_id,
                    "idempotent": True,
                }
                if recovery.get("http_status") != 202:
                    resumed.pop("http_status", None)
                return resumed
            return {**stored_result, "idempotent": True}
        if data.get("allocation_target_revision") and data["allocation_target_revision"] != self._supplier_cny_payment_allocation_context(shipment_id)[1]:
            raise ValueError("Остаток по инвойсу изменился. Повторите предварительный просмотр оплаты.")
        if _timestamp_as_utc(str(preview.get("expires_at") or "")) <= _timestamp_as_utc(
            self.activated_at_factory()
        ):
            raise ValueError("confirmation token expired; request a new preview")
        if (
            not skip_target_revision_check
            and str(preview.get("target_revision") or "")
            != self._supplier_cny_target_revision(shipment_id)
        ):
            raise ValueError("confirmation token is stale; CNY dependencies changed")
        staging_path = self.runtime.runtime_dir / str(data.get("staging_path") or "")
        file_bytes = staging_path.read_bytes()
        if hashlib.sha256(file_bytes).hexdigest() != str(
            preview.get("source_sha256") or ""
        ):
            raise ValueError("staged source SHA changed; request a new preview")
        source_sha256 = str(preview.get("source_sha256") or "")
        parsed = self.cny_ledger_block.parse_document_preview(
            file_bytes,
            uploaded_filename=str(data.get("filename") or ""),
        )
        normalized = dict(parsed.get("normalized_parse") or {})
        exact_duplicates = [
            item
            for item in self.runtime.list_cny_documents()
            if str(item.get("file_sha256") or "") == source_sha256
        ]
        existing = exact_duplicates[0] if exact_duplicates else None
        if existing is not None:
            existing_id = str(existing.get("document_id") or "")
            existing_shipment_id = str(
                existing.get("source_order_id") or ""
            ).strip()
            is_excluded = (
                str(existing.get("status") or "")
                == CNY_DOCUMENT_STATUS_EXCLUDED
            )
            from packages.application import supplier_payment_parts as invoice_parts
            if (existing_shipment_id == shipment_id or shipment_id in invoice_parts.owners(existing)) and not is_excluded:
                result = self.cny_ledger_block.reconcile_document(
                    existing_id,
                    reason="idempotent_supplier_document_upload"
                )
                result = {
                    **result,
                    "outcome": "already_present",
                    "supplier_order_id": shipment_id,
                    "idempotent": True,
                }
            elif is_excluded:
                if existing_shipment_id != shipment_id and not allow_relink:
                    raise ValueError(
                        "same SHA is archived in another shipment; explicit relink confirmation is required"
                    )
                result = self.cny_ledger_block.restore_document(
                    existing_id,
                    target_shipment_id=shipment_id,
                )
            else:
                if not allow_relink:
                    raise ValueError(
                        "same SHA is active in another shipment; explicit relink confirmation is required"
                    )
                result = self.cny_ledger_block.relink_document(
                    existing_id,
                    target_shipment_id=shipment_id,
                )
        else:
            semantic_matches = []
            semantic_key = (
                str(normalized.get("document_type") or ""),
                str(
                    normalized.get("document_number")
                    or normalized.get("transfer_application_number")
                    or ""
                ).strip().lower(),
                str(
                    normalized.get("operation_date")
                    or normalized.get("document_date")
                    or data.get("payment_date")
                    or ""
                ),
                _canonical_semantic_number(
                    normalized.get("cny_amount")
                    or normalized.get("transfer_amount")
                    or normalized.get("rub_amount")
                    or ""
                ),
                str(normalized.get("currency") or "").upper(),
            )
            for item in self.runtime.list_cny_documents():
                item_parse = dict(item.get("parsed_payload") or {})
                item_key = (
                    str(item.get("document_type") or ""),
                    str(
                        item.get("document_number")
                        or item_parse.get("document_number")
                        or item_parse.get("transfer_application_number")
                        or ""
                    ).strip().lower(),
                    str(
                        item.get("operation_date")
                        or item_parse.get("operation_date")
                        or item_parse.get("document_date")
                        or ""
                    ),
                    _canonical_semantic_number(
                        item.get("cny_amount")
                        or item_parse.get("cny_amount")
                        or item_parse.get("transfer_amount")
                        or item.get("rub_amount")
                        or ""
                    ),
                    str(
                        item.get("currency")
                        or item_parse.get("currency")
                        or ""
                    ).upper(),
                )
                if item_key == semantic_key:
                    semantic_matches.append(item)
            if semantic_matches and (
                not allow_semantic_duplicate
                or not str(duplicate_reason or "").strip()
            ):
                raise ValueError(
                    "probable semantic duplicate requires explicit confirmation and reason"
                )
            result = self.cny_ledger_block.upload_document(
                file_bytes=file_bytes,
                uploaded_filename=str(data.get("filename") or ""),
                uploaded_content_type=str(data.get("content_type") or ""),
                source=CNY_DOCUMENT_SOURCE_SUPPLIER_ORDER,
                source_order_id=shipment_id,
                context_order_id=shipment_id,
                reject_unsupported=True,
                manual_payment_date=str(data.get("payment_date") or "") or None,
                manual_payment_date_actor=str(data.get("actor") or ""),
                payment_allocation=data.get("payment_allocation"),
            )
            result = {
                **result,
                "outcome": "created",
                "supplier_order_id": shipment_id,
                "duplicate_reason": str(duplicate_reason or "").strip(),
            }
        from packages.application import supplier_payment_parts as invoice_parts
        result_document_id = str(result.get("document_id") or "")
        readback = self.runtime.load_cny_document(result_document_id)
        if (
            readback is None
            or (str(readback.get("source_order_id") or "") != shipment_id and shipment_id not in invoice_parts.owners(readback))
            or str(readback.get("status") or "") == CNY_DOCUMENT_STATUS_EXCLUDED
        ):
            raise ValueError(
                "CNY document commit readback did not confirm the target shipment"
            )
        result = {
            **result,
            "document_id": result_document_id,
            "supplier_order_id": shipment_id,
            "readback_confirmed": True,
        }
        completed = self.runtime.complete_supplier_confirmation_preview(
            token=confirmation_token,
            consumed_at=self.activated_at_factory(),
            result=result,
        )
        return dict(completed.get("result") or result)

    def _supplier_cny_target_revision(self, shipment_id: str) -> str:
        shipment = self.runtime.load_supplier_shipment(shipment_id) or {}
        material = {
            "invoice_identity": {key: (shipment.get("header") or {}).get(key) for key in (
                "invoice_no", "invoice_amount_total", "invoice_document_id", "source_file_sha256",
                "supplier_name", "contract_no", "contract_date", "currency", "archived_at",
            )},
            "shipment_updated_at": str(
                (shipment.get("header") or {}).get("updated_at") or ""
            ),
            "documents": [
                {
                    "document_id": str(item.get("document_id") or ""),
                    "source_order_id": str(item.get("source_order_id") or ""),
                    "updated_at": str(item.get("updated_at") or ""),
                    "status": str(item.get("status") or ""),
                    "file_sha256": str(item.get("file_sha256") or ""),
                }
                for item in self.runtime.list_cny_documents()
            ],
        }
        return "sha256:" + hashlib.sha256(
            json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def _native_handle_supplier_financial_document_confirm_import_request(
        self,
        shipment_id: str,
        document_id: str,
        *,
        selected_operation_ids: Iterable[str] | None = None,
        expected_source_sha256: str | None = None,
        expected_target_revision: str | None = None,
    ) -> dict[str, Any]:
        payload = self.supplier_financial_documents_block.confirm_bank_fee_statement_import(
            shipment_id,
            document_id,
            selected_operation_ids=selected_operation_ids,
            expected_source_sha256=expected_source_sha256,
            expected_target_revision=expected_target_revision,
            defer_downstream=True,
            cny_document_factory=lambda row, document: (
                self.cny_ledger_block.build_bank_fee_document(
                    source_order_id=shipment_id,
                    linked_financial_document_id=document_id,
                    natural_key=str(
                        row.get("cny_ledger_natural_key") or ""
                    ),
                    fee_row=row,
                    original_filename=str(
                        document.get("original_filename") or ""
                    ),
                    stored_file_path=str(
                        document.get("stored_file_path") or ""
                    ),
                    file_content_type=str(
                        document.get("file_content_type") or ""
                    ),
                )
            ),
        )
        payload.pop("cny_fee_rows_for_ledger", None)
        payload.pop("cny_ledger_replay_required", None)
        if payload.get("idempotent"):
            document_id = payload["document_id"]
            shipment_id = payload["supplier_order_id"]
        from packages.application.operator_supplier_financial import active
        if active() is not None:
            return payload
        replay_outcome: dict[str, Any] = {}
        try:
            # The source transaction owns the entire statement continuation.
            # Finalize resumes its existing CNY preparation and warehouse handoff.
            downstream = (
                self.supplier_financial_documents_block.finalize_bank_fee_statement_import(
                    shipment_id,
                    document_id,
                )
            )
            replay_outcome = dict(downstream.get("cny_ledger_replay") or {})
        except Exception as exc:  # noqa: BLE001 - parent import is already durable.
            result = self.supplier_financial_documents_block._saved_document_payload(shipment_id, payload)
            result.update(
                {
                    "contract_name": (
                        "sheet_vitrina_v1_supplier_bank_fee_confirm_pending_v1"
                    ),
                    "status": "pending",
                    "retryable": True,
                    "operation_applied": True,
                    "readback_confirmed": True,
                    "pending_phase": "derived_replay",
                    "message": (
                        "Комиссии сохранены атомарно. Связанные расчёты "
                        "заняты; безопасно повторите подтверждение."
                    ),
                    "derived_replay_error": str(exc).replace("\n", " ")[:1000],
                    "waited_ms": (
                        exc.wait_ms if isinstance(exc, SQLiteContentionExhausted) else 0
                    ),
                    "retry_count": (
                        exc.retries if isinstance(exc, SQLiteContentionExhausted) else 0
                    ),
                    "retry_after_ms": 1_500,
                    "durable_retry_identity": {
                        "stable_source_id": f"supplier_bank_fee:{document_id}",
                        "source_revision": str(expected_target_revision or ""),
                    },
                    "http_status": 202,
                }
            )
            return result
        result = self.supplier_financial_documents_block._saved_document_payload(shipment_id, payload)
        result.update(downstream)
        downstream_queue = dict(
            downstream.get("warehouse_targeted_recalculation") or {}
        )
        downstream_projection = dict(
            downstream_queue.get("business_projection") or {}
        )
        downstream_pending = (
            str(downstream_queue.get("status") or "")
            in {"error", "replay_error", "pending"}
            or str(downstream_projection.get("status") or "") == "error"
        )
        if str(replay_outcome.get("status") or "") == "pending":
            result.update(
                {
                    key: value
                    for key, value in replay_outcome.items()
                    if key
                    in {
                        "contract_name",
                        "status",
                        "retryable",
                        "operation_applied",
                        "readback_confirmed",
                        "pending_phase",
                        "message",
                        "durable_retry_identity",
                        "http_status",
                    }
                }
            )
        elif downstream_pending:
            downstream_retryable = bool(
                downstream_queue.get("retryable", bool(
                    downstream_queue.get("affected_nm_ids")
                    or downstream_queue.get("affected_nm_ids_json") not in {None, "", "[]"}
                ))
            )
            result.update(
                {
                    "contract_name": (
                        "sheet_vitrina_v1_supplier_bank_fee_confirm_pending_v1"
                    ),
                    "status": "pending",
                    "retryable": downstream_retryable,
                    "operation_applied": True,
                    "readback_confirmed": True,
                    "pending_phase": "derived_replay",
                    "message": (
                        "Комиссии сохранены атомарно. Связанный пересчёт "
                        + (
                            "ожидает безопасного повтора."
                            if downstream_retryable
                            else "заблокирован: в поставке нет канонически сопоставленных SKU."
                        )
                    ),
                    "durable_retry_identity": (
                        {
                            key: str(downstream_queue.get(key) or "")
                            for key in (
                                "queue_id",
                                "stable_source_id",
                                "source_revision",
                            )
                            if str(downstream_queue.get(key) or "")
                        }
                        or {
                            "stable_source_id": f"supplier_bank_fee:{document_id}",
                            "source_revision": str(expected_target_revision or ""),
                        }
                    ),
                    "http_status": 202,
                }
            )
        for key in ("idempotent", "already_added"):
            if key in payload:
                result[key] = payload[key]
        return result

    def _supplier_order_cny_document_row(self, document: Mapping[str, Any]) -> dict[str, Any]:
        parsed = dict(document.get("parsed_payload") or {})
        document_type = str(document.get("document_type") or "")
        amount = document.get("rub_amount") if document_type == CNY_DOCUMENT_TYPE_CONVERSION_PURCHASE else document.get("cny_amount")
        currency = "RUB" if document_type == CNY_DOCUMENT_TYPE_CONVERSION_PURCHASE else "CNY"
        return {
            **_supplier_order_base_document_row(
                document_type,
                required=False,
                is_uploaded=True,
                parse_status=str(document.get("parse_status") or document.get("status") or ""),
            ),
            "source": "cny_document",
            "allocation_comment": document.get("allocation_comment", ""),
            "payment_counted": document.get("payment_counted"),
            "bank_amount_cny": document.get("bank_amount_cny"),
            "invoice_payment_line": document.get("invoice_payment_line"),
            "document_id": str(document.get("document_id") or ""),
            "document_number": str(document.get("document_number") or parsed.get("document_number") or ""),
            "document_date": str(document.get("operation_date") or parsed.get("document_date") or ""),
            "counterparty": str(
                parsed.get("vendor")
                or parsed.get("beneficiary_customer")
                or parsed.get("bank")
                or ""
            ),
            "amount": amount,
            "currency": currency,
            "download_path": str(document.get("download_path") or ""),
            "file_original_name": str(
                document.get("file_original_name") or document.get("original_filename") or ""
            ),
            "file_sha256": str(document.get("file_sha256") or ""),
            "parse_status": str(document.get("parse_status") or document.get("status") or ""),
            "linked_financial_document_id": str(document.get("linked_financial_document_id") or ""),
            "warnings": list(document.get("warnings") or []),
            "errors": list(document.get("errors") or []),
            "normalized_parse": parsed,
        }

    def handle_supplier_financial_document_detail_request(self, shipment_id: str, document_id: str) -> dict[str, Any]:
        return self.supplier_financial_documents_block.get_document(shipment_id, document_id)

    def _native_handle_supplier_financial_document_patch_request(
        self,
        shipment_id: str,
        document_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        result = self.supplier_financial_documents_block.update_document_status(
            shipment_id,
            document_id,
            str(payload.get("parse_status") or ""),
        )
        if result.get("cny_documents_status_changed"):
            replay = dict(result.get("cny_ledger_replay") or {})
            result["cny_replay"] = replay.get("replay") or replay
            if str(replay.get("status") or "") == "pending":
                result.update(self._cny_pending_outcome(replay))
        return result

    def handle_supplier_financial_document_delete_preview_request(
        self,
        shipment_id: str,
        document_id: str,
        *,
        actor: str = "",
    ) -> dict[str, Any]:
        cny_document = self.runtime.load_cny_document(document_id)
        if cny_document is not None:
            if str(cny_document.get("source_order_id") or "") != shipment_id:
                raise ValueError("CNY document does not belong to this shipment")
            if (
                str(cny_document.get("status") or "")
                == CNY_DOCUMENT_STATUS_EXCLUDED
            ):
                raise ValueError("CNY document is already archived")
            linked_financial_id = str(
                cny_document.get("linked_financial_document_id") or ""
            ).strip()
            if linked_financial_id:
                raise ValueError(
                    "CNY document is system-derived; exclude its source financial document "
                    + linked_financial_id
                )
            token = "sfc_" + uuid4().hex
            now = self.activated_at_factory()
            expires_at = (
                _timestamp_as_utc(now) + timedelta(minutes=10)
            ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            revision = self._supplier_cny_target_revision(shipment_id)
            operations = [
                dict(item)
                for item in self.runtime.list_cny_ledger_operations()
                if str(item.get("source_document_id") or "") == document_id
            ]
            self.runtime.save_supplier_confirmation_preview(
                token=token,
                confirmation_type="supplier_cny_document_delete",
                supplier_order_id=shipment_id,
                subject_id=document_id,
                target_revision=revision,
                source_sha256=str(cny_document.get("file_sha256") or ""),
                payload={
                    "actor": actor,
                    "operation_ids": [
                        str(item.get("operation_id") or "") for item in operations
                    ],
                },
                created_at=now,
                expires_at=expires_at,
            )
            return {
                "contract_name": "sheet_vitrina_v1_supplier_cny_document_delete_preview",
                "status": "preview",
                "confirmation_token": token,
                "expires_at": expires_at,
                "supplier_order_id": shipment_id,
                "shipment": self.supplier_financial_documents_block._shipment_identity(
                    shipment_id
                ),
                "document": self._supplier_order_cny_document_row(cny_document),
                "linked_operations": operations,
                "linked_operation_count": len(operations),
                "warning": (
                    "Документ будет архивирован, исключён из CNY-ledger и капитала; "
                    "полнота расходов будет сброшена и запущен targeted replay."
                ),
            }
        return self.supplier_financial_documents_block.preview_document_delete(
            shipment_id, document_id
        )

    def handle_supplier_financial_document_delete_request(
        self,
        shipment_id: str,
        document_id: str,
        confirmation_token: str,
        *,
        actor: str = "", operator_payload: Mapping[str, Any] | None = None, request_scope: str = 'local_operator',
    ) -> dict[str, Any]:
        if operator_payload and operator_payload.get('request_id'):
            return self._execute_supplier_financial('exclude', shipment_id, operator_payload, document_id=document_id, actor=actor, request_scope=request_scope)
        with self._supplier_confirmation_lock:
            return self._handle_supplier_financial_document_delete_request(
                shipment_id,
                document_id,
                confirmation_token,
                actor=actor,
            )

    def _handle_supplier_financial_document_delete_request(
        self,
        shipment_id: str,
        document_id: str,
        confirmation_token: str,
        *,
        actor: str = "",
    ) -> dict[str, Any]:
        preview = self.runtime.load_supplier_confirmation_preview(
            confirmation_token
        )
        if (
            preview is not None
            and str(preview.get("confirmation_type") or "")
            == "supplier_cny_document_delete"
        ):
            if (
                str(preview.get("supplier_order_id") or "") != shipment_id
                or str(preview.get("subject_id") or "") != document_id
            ):
                raise ValueError("confirmation token does not match CNY document")
            if preview.get("consumed_at"):
                stored_result = dict(preview.get("result") or {})
                if str(stored_result.get("status") or "") == "pending":
                    recovery = self.cny_ledger_block.reconcile_document(
                        document_id,
                        reason="idempotent_document_archive",
                    )
                    resumed = {
                        **stored_result,
                        **recovery,
                        "status": (
                            "pending"
                            if recovery.get("http_status") == 202
                            else "ok"
                        ),
                        "archived": True,
                        "audit_record_retained": True,
                        "outcome": "excluded",
                        "idempotent": True,
                    }
                    if recovery.get("http_status") != 202:
                        resumed.pop("http_status", None)
                    return resumed
                return {**stored_result, "idempotent": True}
            if _timestamp_as_utc(
                str(preview.get("expires_at") or "")
            ) <= _timestamp_as_utc(self.activated_at_factory()):
                raise ValueError(
                    "confirmation token expired; request a new delete preview"
                )
            if str(preview.get("target_revision") or "") != (
                self._supplier_cny_target_revision(shipment_id)
            ):
                raise ValueError(
                    "confirmation token is stale; CNY dependencies changed"
                )
            payload = self.cny_ledger_block.delete_document(document_id)
            readback = self.runtime.load_cny_document(document_id)
            active_operations = [
                item
                for item in self.runtime.list_cny_ledger_operations()
                if str(item.get("source_document_id") or "") == document_id
            ]
            if (
                readback is None
                or str(readback.get("status") or "")
                != CNY_DOCUMENT_STATUS_EXCLUDED
                or active_operations
            ):
                raise ValueError(
                    "CNY exclusion readback did not confirm removal from active calculations"
                )
            payload = {
                **payload,
                "outcome": "excluded",
                "supplier_order_id": shipment_id,
                "document_id": document_id,
                "actor": actor
                or str((preview.get("payload") or {}).get("actor") or ""),
                "readback_confirmed": True,
            }
            completed = self.runtime.complete_supplier_confirmation_preview(
                token=confirmation_token,
                consumed_at=self.activated_at_factory(),
                result=payload,
            )
            return dict(completed.get("result") or payload)
        payload = self.supplier_financial_documents_block.confirm_document_delete(
            shipment_id,
            document_id,
            confirmation_token=confirmation_token,
        )
        if payload.get("cny_documents_archived"):
            replay = dict(payload.get("cny_ledger_replay") or {})
            payload["cny_replay"] = replay.get("replay") or replay
            if str(replay.get("status") or "") == "pending":
                payload.update(self._cny_pending_outcome(replay))
            else:
                queue = dict(payload.get("warehouse_targeted_recalculation") or {})
                projection = dict(queue.get("business_projection") or {})
                if (
                    str(queue.get("status") or "") in {"error", "replay_error", "pending"}
                    or str(projection.get("status") or "") == "error"
                ):
                    retryable = bool(
                        queue.get("retryable", bool(
                            queue.get("affected_nm_ids")
                            or queue.get("affected_nm_ids_json") not in {None, "", "[]"}
                        ))
                    )
                    payload.update(
                        {
                            "contract_name": (
                                "sheet_vitrina_v1_supplier_financial_write_pending_v1"
                            ),
                            "status": "pending",
                            "retryable": retryable,
                            "operation_applied": True,
                            "readback_confirmed": True,
                            "pending_phase": "derived_replay",
                            "message": (
                                "Документ исключён и CNY-ledger подтверждён. "
                                + (
                                    "Связанный пересчёт ожидает безопасного повтора."
                                    if retryable
                                    else (
                                        "Связанный пересчёт заблокирован: в поставке "
                                        "нет канонически сопоставленных SKU."
                                    )
                                )
                            ),
                            "durable_retry_identity": (
                                {
                                    key: str(queue.get(key) or "")
                                    for key in (
                                        "queue_id",
                                        "stable_source_id",
                                        "source_revision",
                                    )
                                    if str(queue.get(key) or "")
                                }
                                or {
                                    "stable_source_id": f"supplier_document:{document_id}",
                                    "source_revision": str(
                                        queue.get("source_revision") or ""
                                    ),
                                }
                            ),
                            "http_status": 202,
                        }
                    )
        return payload

    @staticmethod
    def _cny_pending_outcome(replay: Mapping[str, Any]) -> dict[str, Any]:
        return {
            key: value
            for key, value in replay.items()
            if key
            in {
                "contract_name",
                "status",
                "retryable",
                "operation_applied",
                "readback_confirmed",
                "pending_phase",
                "message",
                "durable_retry_identity",
                "http_status",
            }
        }

    def handle_supplier_financial_document_file_request(self, shipment_id: str, document_id: str) -> tuple[bytes, str, str]:
        return self.supplier_financial_documents_block.download_document_file(shipment_id, document_id)

    def handle_cny_account_status_request(self) -> dict[str, Any]:
        from packages.application.operator_cny_documents import read_status
        return read_status(self.cny_ledger_block)

    def handle_cny_operator_request_read(self, request_id: str, *, request_scope: str) -> dict[str, Any]:
        from packages.application.operator_cny_documents import read_request
        return read_request(self.runtime.runtime_dir, self.runtime.db_path, request_id, request_scope=request_scope)

    def handle_cny_account_conversions_request(self) -> dict[str, Any]:
        payload = self.handle_cny_account_status_request()
        return {k: payload[k] for k in ('contract_name', 'status', 'conversions', 'summary', 'replay', 'financial_authority')}

    def handle_cny_account_ledger_request(self) -> dict[str, Any]:
        payload = self.handle_cny_account_status_request()
        return {**{k: payload[k] for k in ('contract_name', 'status', 'summary', 'replay', 'financial_authority')},
            'operations': payload['ledger_operations']}

    def handle_cny_account_upload_request(
        self,
        file_bytes: bytes,
        *,
        uploaded_filename: str | None = None,
        uploaded_content_type: str | None = None,
        fields: Mapping[str, Any] | None = None,
        actor: str = "",
        request_scope: str = "",
    ) -> dict[str, Any]:
        upload_fields = dict(fields or {})
        if upload_fields.get('request_id'):
            from packages.application.operator_cny_documents import upload
            return upload(self.cny_ledger_block, file_bytes, fields=upload_fields,
                filename=uploaded_filename, content_type=uploaded_content_type,
                request_scope=request_scope or actor, actor=actor)
        return self.cny_ledger_block.upload_document(
            file_bytes=file_bytes,
            uploaded_filename=uploaded_filename,
            uploaded_content_type=uploaded_content_type,
            source=CNY_DOCUMENT_SOURCE_CNY_ACCOUNT,
            reject_unsupported=True,
            manual_payment_date=str(upload_fields.get("payment_date") or "") or None,
            manual_payment_date_actor=actor,
        )

    def handle_cny_account_opening_balance_request(self, payload: Mapping[str, Any], *, actor: str = '', request_scope: str = '') -> dict[str, Any]:
        if payload.get('request_id'):
            from packages.application.operator_cny_documents import execute
            return execute(self.cny_ledger_block, action='cny_opening', payload=payload, actor=actor,
                request_scope=request_scope or actor, native_write=lambda: self.cny_ledger_block.create_opening_balance(payload))
        return self.cny_ledger_block.create_opening_balance(payload)

    def handle_cny_account_replay_request(self) -> dict[str, Any]:
        return self.cny_ledger_block.replay_account(reason="manual_api")

    def handle_cny_account_document_file_request(self, document_id: str) -> tuple[bytes, str, str]:
        return self.cny_ledger_block.download_document_file(document_id)

    def handle_cny_account_document_delete_request(self, document_id: str, payload: Mapping[str, Any] | None = None, *, actor: str = '', request_scope: str = '') -> dict[str, Any]:
        if payload and payload.get('request_id'):
            from packages.application.operator_cny_documents import execute
            return execute(self.cny_ledger_block, action='cny_exclude', payload=payload, actor=actor,
                document_id=document_id, request_scope=request_scope or actor,
                native_write=lambda: self.cny_ledger_block.delete_document(document_id))
        return self.cny_ledger_block.delete_document(document_id)

    def handle_cny_account_document_patch_request(self, document_id: str, payload: Mapping[str, Any], *, actor: str, request_scope: str) -> dict[str, Any]:
        from packages.application.operator_cny_documents import execute
        target = str(payload.get('supplier_order_id') or '').strip()
        action = str(payload.get('action') or '')
        if action not in {'restore','relink'} or not target or not payload.get('request_id'):
            raise ValueError('CNY action, target order and request identity are required')
        native = self.cny_ledger_block.restore_document if action == 'restore' else self.cny_ledger_block.relink_document
        return execute(self.cny_ledger_block, action='cny_' + action, payload=payload, actor=actor,
            document_id=document_id, target_shipment_id=target, request_scope=request_scope,
            native_write=lambda: native(document_id, target_shipment_id=target))

    def handle_supplier_contract_read(self, shipment_id, request_id, *, request_scope):
        from packages.application.operator_supplier_contracts import read
        return read(self.runtime.db_path, request_id, shipment_id=shipment_id, request_scope=request_scope)

    def handle_supplier_shipments_contract_patch_request(self, shipment_id, payload, *, actor="", request_scope="local_operator"):
        target = str(payload.get("contract_document_id") or "").strip()
        if payload.get("request_id"):
            from packages.application.operator_supplier_contracts import accept
            return accept(self.supplier_shipments_block, shipment_id, payload, action="link" if target else "unlink",
                actor=actor, request_scope=request_scope)
        if target:
            return self.supplier_shipments_block.link_shipment_contract(shipment_id, contract_document_id=target, linked_by=actor)
        return self.supplier_shipments_block.unlink_shipment_contract(shipment_id)

    def handle_supplier_shipments_contract_upload_request(self, shipment_id, file_bytes, *,
        uploaded_filename=None, uploaded_content_type=None, fields=None, actor="", request_scope="local_operator"):
        fields = dict(fields or {})
        if not fields.get("request_id"):
            return self.supplier_shipments_block.upload_shipment_contract(shipment_id, file_bytes=file_bytes,
                uploaded_filename=uploaded_filename, uploaded_content_type=uploaded_content_type,
                number=str(fields.get("number") or ""), document_date=str(fields.get("document_date") or ""),
                supplier_name=str(fields.get("supplier_name") or ""))
        import hashlib
        from packages.application.operator_supplier_contracts import accept
        fields["filename"] = str(uploaded_filename or "")
        fields["file_sha256"] = hashlib.sha256(file_bytes).hexdigest()
        return accept(self.supplier_shipments_block, shipment_id, fields, action="upload_link", actor=actor,
            request_scope=request_scope, native_upload=lambda header: self.supplier_shipments_block.create_trade_document_from_upload(
                document_type="contract", file_bytes=file_bytes, uploaded_filename=uploaded_filename,
                uploaded_content_type=uploaded_content_type, number=str(fields.get("number") or header.get("contract_no") or ""),
                document_date=str(fields.get("document_date") or header.get("contract_date") or ""),
                supplier_name=str(fields.get("supplier_name") or header.get("supplier_name") or "")))

    def handle_trade_documents_list_request(self) -> dict[str, Any]:
        from packages.application.operator_trade_documents import read_documents
        return {"contract_name": "sheet_vitrina_v1_trade_documents", "status": "ok",
                "documents": read_documents(self.supplier_shipments_block)}

    def handle_trade_operator_read(self, *, request_id="", operation_id="", request_scope="local_operator"):
        from packages.application.operator_trade_documents import read_request, read_operation
        if operation_id:
            return read_operation(self.runtime.db_path, operation_id, request_scope=request_scope) or {"status": "unknown", "settled": False, "acceptance": None}
        return read_request(self.runtime.db_path, request_id, request_scope=request_scope)

    def handle_trade_documents_create_request(
        self, file_bytes: bytes, *, uploaded_filename=None, uploaded_content_type=None,
        fields=None, actor="", request_scope="local_operator",
    ):
        fields = dict(fields or {})
        def write(operands):
            return self.supplier_shipments_block.create_trade_document_from_upload(
                document_type=str(operands.get("document_type") or ""), file_bytes=file_bytes,
                uploaded_filename=uploaded_filename, uploaded_content_type=uploaded_content_type,
                number=str(operands.get("number") or ""), document_date=str(operands.get("document_date") or ""),
                supplier_name=str(operands.get("supplier_name") or ""), currency=str(operands.get("currency") or ""),
                amount_total=operands.get("amount_total"))
        if not fields.get("request_id"):
            return write(fields)
        import hashlib
        from packages.application.operator_trade_documents import execute
        # Never trust the client file hash for identity or source binding.
        fields["file_sha256"] = hashlib.sha256(file_bytes).hexdigest()
        fields["filename"] = str(uploaded_filename or "")
        return execute(self.supplier_shipments_block, action="upload", payload=fields, native_write=write,
                       request_scope=request_scope, actor=actor)

    def handle_trade_documents_patch_request(self, document_id, payload, *, actor="", request_scope="local_operator"):
        from packages.application.operator_trade_documents import execute
        write = lambda operands: self.supplier_shipments_block.update_trade_document(document_id, operands)
        if not payload.get("request_id"):
            return write(payload)
        return execute(self.supplier_shipments_block, action="edit", payload=payload, native_write=write,
                       document_id=document_id, request_scope=request_scope, actor=actor)

    def handle_trade_documents_archive_request(self, document_id, payload=None, *, actor="", request_scope="local_operator"):
        from packages.application.operator_trade_documents import execute
        payload = payload or {}
        write = lambda _: self.supplier_shipments_block.archive_trade_document(document_id)
        if not payload.get("request_id"):
            return write(payload)
        return execute(self.supplier_shipments_block, action="archive", payload=payload, native_write=write,
                       document_id=document_id, request_scope=request_scope, actor=actor)

    def handle_trade_documents_file_request(self, document_id):
        from packages.application.operator_trade_documents import read_documents
        rows = read_documents(self.supplier_shipments_block, document_id=document_id)
        if not rows or rows[0].get("status") != "active":
            raise ValueError(f"trade document not found: {document_id}")
        document = rows[0]
        path = self.supplier_shipments_block._resolve_runtime_file(str(document.get("file_path") or ""))
        if not path.is_file():
            raise ValueError(f"trade document file is missing: {document_id}")
        return path.read_bytes(), str(document.get("file_original_name") or "document"), str(document.get("file_content_type") or "application/octet-stream")

    def handle_trade_documents_contract_patch_request(self, invoice_document_id, payload, *, actor="", request_scope="local_operator"):
        from packages.application.operator_trade_documents import execute
        target = str(payload.get("contract_document_id") or "").strip()
        def write(_):
            if target:
                return self.supplier_shipments_block.link_invoice_to_contract(invoice_document_id,
                    contract_document_id=target, linked_by=actor)
            return self.supplier_shipments_block.unlink_invoice_contract(invoice_document_id)
        if not payload.get("request_id"):
            return write(payload)
        return execute(self.supplier_shipments_block, action="link" if target else "unlink", payload=payload,
                       native_write=write, document_id=invoice_document_id, request_scope=request_scope, actor=actor)

    def handle_trade_documents_contract_delete_request(self, invoice_document_id, payload=None, *, actor="", request_scope="local_operator"):
        return self.handle_trade_documents_contract_patch_request(invoice_document_id, payload or {},
            actor=actor, request_scope=request_scope)

    def handle_wb_supplies_list_request(self, params: Mapping[str, Any]) -> dict[str, Any]:
        from packages.application.wb_supply_late_fees import annotate_operator_page
        return annotate_operator_page(self.runtime, self.wb_supplies_block.list_supplies(params))

    def handle_wb_supplies_sync_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        from packages.application.wb_supply_late_fees import annotate_operator_page
        from packages.application.wb_supplies import _normalize_sync_request, SYNC_MODE_FULL_BACKFILL
        request = _normalize_sync_request(payload)
        if request["mode"] == SYNC_MODE_FULL_BACKFILL:
            return self.wb_supplies_block._start_combined_full_backfill(request)
        with heavy_admitted(self.runtime.runtime_dir, operation="supplies"):
            result = self.wb_supplies_block.sync_supplies(payload)
            response = {
                **result,
                "transit_cost_collection": self.wb_supplies_block.collect_all_due_transit_costs(),
            }
        return annotate_operator_page(self.runtime, response)

    def handle_wb_supplies_backfill_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.wb_supplies_block.start_full_backfill(payload)

    def handle_wb_supplies_sync_status_request(self, params: Mapping[str, Any]) -> dict[str, Any]:
        return self.wb_supplies_block.get_sync_status(params)

    def handle_wb_supplies_transit_cost_enrich_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.wb_supplies_block.start_transit_cost_enrichment(payload)

    def handle_wb_supplies_transit_cost_check_request(self) -> dict[str, Any]:
        """Force one exact Seller supply/cost route check, independent of auth probe."""

        return self.wb_supplies_block.start_transit_cost_enrichment(
            {"limit": 1, "force": True}
        )

    def _reconcile_completed_transit_costs(
        self,
        supply_ids: list[str],
    ) -> dict[str, Any]:
        """Consume saved Seller Portal evidence through canonical cost/FF paths."""
        return reconcile_completed_transit_costs(
            runtime=self.runtime,
            cost_block=self.our_wb_cost_block,
            supply_ids=supply_ids,
            timestamp_factory=self.activated_at_factory,
        )

    def handle_wb_supplies_transit_cost_status_request(self, params: Mapping[str, Any]) -> dict[str, Any]:
        return self.wb_supplies_block.get_transit_cost_enrichment_status(params)

    def handle_wb_supplies_cached_detail_request(self, supply_id: str) -> dict[str, Any] | None:
        return self.wb_supplies_block.cached_supply_detail_if_deferred(supply_id)

    def handle_wb_supplies_detail_request(self, supply_id: str) -> dict[str, Any]:
        return self.wb_supplies_block.get_supply(supply_id)

    def handle_wb_supplies_overlay_options_request(self) -> dict[str, Any]:
        return self.wb_supplies_block.build_overlay_options()

    def handle_fulfillment_services_template_request(self) -> tuple[bytes, str, str]:
        return self.fulfillment_services_block.build_template()

    def handle_fulfillment_services_upload_request(
        self,
        workbook_bytes: bytes,
        *,
        uploaded_filename: str | None = None,
        uploaded_content_type: str | None = None,
        request_id: str = "", request_scope: str = "", actor: str = "",
    ) -> dict[str, Any]:
        return self.fulfillment_services_block.upload_xlsx(
            workbook_bytes,
            uploaded_filename=uploaded_filename,
            uploaded_content_type=uploaded_content_type,
            request_id=request_id, request_scope=request_scope, actor=actor,
        )

    def handle_fulfillment_services_uploads_request(self, *, request_id="", request_scope="") -> dict[str, Any]:
        if request_id:
            from packages.application.operator_fulfillment_services import read_request
            return read_request(self.runtime.db_path, request_id, request_scope=request_scope)
        return self.fulfillment_services_block.list_uploads()

    def handle_fulfillment_services_upload_detail_request(self, upload_id: str) -> dict[str, Any]:
        return self.fulfillment_services_block.get_upload(upload_id)

    def handle_fulfillment_services_upload_delete_request(self, upload_id: str, *, request_id="", request_scope="", actor="operator") -> dict[str, Any]:
        return self.fulfillment_services_block.delete_upload(upload_id, deleted_by=actor,
            request_id=request_id, request_scope=request_scope)

    def handle_fulfillment_services_payment_validation_pdf_request(
        self,
        upload_id: str,
    ) -> tuple[bytes, str, str]:
        return self.fulfillment_services_block.download_pdf(upload_id)

    def handle_fulfillment_services_source_document_request(self, upload_id: str, kind: str) -> tuple[bytes,str,str]:
        return self.fulfillment_services_block.download_source_document(upload_id,kind)

    def handle_fulfillment_payment_proof_preview_request(self, upload_id, pdf_bytes, *, filename, expected_invoice_number, actor=""):
        from packages.application.fulfillment_payment_proof import preview
        return preview(self.runtime, upload_id, pdf_bytes, filename=filename,
                       expected_invoice_number=expected_invoice_number, actor=actor)

    def handle_fulfillment_payment_proof_confirm_request(self, upload_id, payload, *, actor=""):
        from packages.application.fulfillment_payment_proof import confirm
        if set(payload) != {"operation_id", "preview_fingerprint"}:
            raise ValueError("Подтверждение должно содержать номер операции и отпечаток проверки.")
        return confirm(self.runtime, upload_id, operation_id=payload["operation_id"],
                       preview_fingerprint=payload["preview_fingerprint"], actor=actor)

    def handle_fulfillment_payment_proof_read_request(self, upload_id, *, operation_id=""):
        from packages.application.fulfillment_payment_proof import read
        return read(self.runtime, upload_id, operation_id=operation_id)

    def handle_fulfillment_payment_proof_download_request(self, upload_id):
        from packages.application.fulfillment_payment_proof import download
        return download(self.runtime, upload_id)

    def handle_warehouses_overview_request(self) -> dict[str, Any]:
        functional = self.warehouse_functional_block.overview()
        from packages.application.fulfillment_capital import warehouse_overview
        overview = functional if functional.get("status") == "ready" else self.warehouse_stocks_block.overview()
        return warehouse_overview(overview, self._http_fbs_inventory_snapshot())

    def _http_fbs_inventory_snapshot(self):
        block = self.web_vitrina_block
        if type(block) is not SheetVitrinaV1WebVitrinaBlock or block._fbs_inventory_snapshot is not None:
            return getattr(block, "fbs_inventory_snapshot", None)
        from packages.application.fbs_inventory_http_read import HTTP_INVENTORY_READ_CACHE
        return HTTP_INVENTORY_READ_CACHE.load(block.runtime.runtime_dir, now=block.now_factory())

    def handle_warehouse_detail_request(self, warehouse_key: str) -> dict[str, Any]:
        candidate = self._http_fbs_inventory_snapshot() if warehouse_key == "ff" else None
        if warehouse_key == "ff" and candidate is not None:
            return self.warehouse_functional_block.compact_warehouse_detail(
                "ff", fbs_inventory_snapshot=candidate,
            )
        functional = self.warehouse_functional_block.warehouse_detail(warehouse_key)
        return (
            functional
            if functional.get("status") == "ready"
            else self.warehouse_stocks_block.warehouse_detail(warehouse_key)
        )

    def handle_stock_monitor_request(self, *, period_days: int = 14, horizon_days: int = 60,
                                     date_offset: int = 0, view_days: int = 90) -> dict[str, Any]:
        return self.stock_monitor.get_snapshot(period_days=period_days, horizon_days=horizon_days,
            date_offset=date_offset, view_days=view_days)

    def handle_stock_monitor_refresh_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.stock_monitor_jobs.request_refresh(payload.get('period_days', 14))

    def handle_inventory_planning_request(self) -> dict[str, Any]:
        candidate = self._http_fbs_inventory_snapshot()
        if candidate is not None:
            return self.inventory_planning.current_official_snapshot(fbs_inventory_snapshot=candidate)
        return self.inventory_planning.current_official_snapshot()

    def _ff_aggregate_revision(self) -> str:
        detail = self.warehouse_functional_block.compact_warehouse_detail("ff")
        return str((detail.get("active_version") or {}).get("version_id") or "")

    def handle_ff_pool_capabilities_request(self) -> dict[str, Any]:
        return self.ff_pool_surface.capabilities(aggregate_revision=self._ff_aggregate_revision())

    def handle_fbo_notifications_request(self) -> dict[str, Any]:
        # Domain read opens SQLite read-only and never bootstraps lifecycle schema.
        from packages.application.fbo_supply_lifecycle import FboSupplyLifecycle
        from packages.application.fbo_forward_costs import notification_items
        lifecycle = FboSupplyLifecycle(db_path=self.runtime.db_path)
        result = lifecycle.notifications()
        with lifecycle._connect(readonly=True) as conn:
            costs = notification_items(conn)
        if costs:
            result["status"] = "ready"
            result["notifications"] = [*result.get("notifications", []), *costs]
            result["items"] = result["notifications"]
        return result

    def handle_ff_wb_supply_origins_request(self, **filters: Any) -> dict[str, Any]:
        return self.ff_wb_supply_origins.assignments_page(
            aggregate_revision=self._ff_aggregate_revision(), **filters
        )

    def handle_ff_wb_supply_origin_detail_request(self, supply_ref: str) -> dict[str, Any]:
        return self.ff_wb_supply_origins.assignment_detail(
            supply_ref, aggregate_revision=self._ff_aggregate_revision()
        )

    def handle_ff_wb_supply_origin_assign_request(
        self, supply_ref: str, payload: Mapping[str, Any], *, actor: str
    ) -> dict[str, Any]:
        return self.ff_wb_supply_origins.assign_origin(supply_ref, payload, actor=actor)

    def handle_wb_fbs_orders_request(self, **filters: Any) -> dict[str, Any]:
        return self.wb_fbs_orders.orders_page(**filters)

    def handle_wb_fbs_order_detail_request(self, order_id: str) -> dict[str, Any]:
        return self.wb_fbs_orders.order_detail(order_id)

    def handle_wb_fbs_warehouses_request(self) -> dict[str, Any]:
        return self.wb_fbs_warehouse_registry.read_model()

    def handle_wb_fbs_binding_preview_request(
        self, payload: Mapping[str, Any], *, actor: str
    ) -> dict[str, Any]:
        return self.wb_fbs_warehouse_registry.preview_binding(payload, actor=actor)

    def handle_wb_fbs_binding_confirm_request(
        self,
        request_id: str,
        *,
        preview_fingerprint: str,
        actor: str,
        operator_payload: Mapping[str, Any] | None = None,
        request_scope: str = "local_operator",
    ) -> dict[str, Any]:
        if operator_payload is not None and operator_payload.get("request_id"):
            from packages.application import operator_facility_mappings as receipts
            return receipts.execute(self.ff_pool_surface, action="binding", payload={**operator_payload, "preview_request_id": request_id},
                actor=actor, request_scope=request_scope, entity_id=str(operator_payload.get("facility_id") or ""),
                native_write=lambda: self.wb_fbs_warehouse_registry.confirm_binding(request_id,preview_fingerprint=preview_fingerprint,actor=actor))
        return self.wb_fbs_warehouse_registry.confirm_binding(
            request_id,
            preview_fingerprint=preview_fingerprint,
            actor=actor,
        )

    def handle_ff_pool_facilities_request(self, **filters: Any) -> dict[str, Any]:
        return self.ff_pool_surface.facilities_page(
            aggregate_revision=self._ff_aggregate_revision(), **filters
        )

    def handle_ff_pool_facility_detail_request(self, facility_id: str) -> dict[str, Any]:
        return self.ff_pool_surface.facility_detail(
            facility_id, aggregate_revision=self._ff_aggregate_revision()
        )

    def handle_ff_pool_detail_request(
        self, facility_id: str, pool: str, **filters: Any
    ) -> dict[str, Any]:
        return self.ff_pool_surface.pool_detail(
            facility_id,
            pool,
            aggregate_revision=self._ff_aggregate_revision(),
            **filters,
        )

    def handle_ff_pool_documents_request(self, **filters: Any) -> dict[str, Any]:
        return self.ff_pool_surface.documents_page(**filters)

    def handle_ff_pool_document_detail_request(self, document_id: str) -> dict[str, Any]:
        return self.ff_pool_surface.document_detail(document_id)

    def handle_ff_pool_document_lines_request(
        self, document_id: str, **pagination: Any
    ) -> dict[str, Any]:
        return self.ff_pool_surface.document_lines(document_id, **pagination)

    def handle_ff_pool_document_expenses_request(
        self, document_id: str, **pagination: Any
    ) -> dict[str, Any]:
        return self.ff_pool_surface.document_expenses(document_id, **pagination)

    def handle_ff_pool_document_relations_request(self, document_id: str) -> dict[str, Any]:
        return self.ff_pool_surface.document_relations(document_id)

    def handle_ff_pool_document_graph_request(self, document_id: str) -> dict[str, Any]:
        return self.ff_pool_surface.document_graph(document_id)

    def handle_ff_pool_request_status_request(self, request_id: str) -> dict[str, Any]:
        return self.ff_pool_surface.request_status(request_id)

    def handle_ff_pool_request_preview_request(
        self, request_id: str, **pagination: Any
    ) -> dict[str, Any]:
        return self.ff_pool_surface.request_preview(request_id, **pagination)

    def handle_ff_pool_source_file_request(self, document_id: str) -> tuple[bytes, str, str]:
        return self.ff_pool_surface.source_file(document_id)

    def handle_ff_pool_facility_create_request(
        self, payload: Mapping[str, Any], *, actor: str
    ) -> dict[str, Any]:
        return self.ff_pool_surface.create_facility(payload, actor=actor)

    def handle_ff_pool_facility_create_preview_request(
        self, payload: Mapping[str, Any], *, actor: str
    ) -> dict[str, Any]:
        return self.ff_pool_surface.preview_facility_create(payload, actor=actor)

    def handle_ff_pool_facility_create_confirm_request(
        self,
        request_id: str,
        *,
        preview_fingerprint: str,
        actor: str,
        operator_payload: Mapping[str, Any] | None = None,
        request_scope: str = "local_operator",
    ) -> dict[str, Any]:
        if operator_payload is not None and operator_payload.get("request_id"):
            from packages.application import operator_facility_mappings as receipts
            return receipts.execute(self.ff_pool_surface, action="create", payload={**operator_payload, "preview_request_id": request_id},
                actor=actor, request_scope=request_scope,
                native_write=lambda: self.ff_pool_surface.confirm_facility_create(request_id,preview_fingerprint=preview_fingerprint,actor=actor))
        return self.ff_pool_surface.confirm_facility_create(
            request_id,
            preview_fingerprint=preview_fingerprint,
            actor=actor,
        )

    def handle_ff_pool_facility_update_request(
        self, facility_id: str, payload: Mapping[str, Any], *, actor: str, request_scope: str = "local_operator"
    ) -> dict[str, Any]:
        if "operator_wire_json" in payload:
            from packages.application import operator_facility_mappings as receipts
            action="activate" if payload.get("active") is True and set(payload) & {"active","name","display_timezone"} == {"active"} else "update"
            return receipts.execute(self.ff_pool_surface,action=action,payload=payload,actor=actor,request_scope=request_scope,entity_id=facility_id,
                native_write=lambda:self.ff_pool_surface.update_facility(facility_id,payload,actor=actor))
        return self.ff_pool_surface.update_facility(facility_id, payload, actor=actor)

    def handle_ff_facility_operation_read(self, *, request_scope: str, request_id: str = "", operation_id: str = "") -> dict[str, Any]:
        from packages.application import operator_facility_mappings as receipts
        return receipts.read(self.runtime.db_path,request_scope=request_scope,request_id=request_id,operation_id=operation_id)

    def handle_ff_pool_document_preview_request(
        self, payload: Mapping[str, Any], *, actor: str
    ) -> dict[str, Any]:
        return self.ff_pool_surface.accept_document_preview(payload, actor=actor)

    def handle_ff_pool_china_preview_request(self, **payload: Any) -> dict[str, Any]:
        return self.ff_pool_surface.accept_china_workbook(**payload)

    def handle_ff_pool_china_form_request(self, shipment_id: str, *, history: bool = False) -> dict[str, Any]:
        return self.ff_pool_surface.china_acceptance_form(shipment_id, history=history)

    def handle_ff_pool_china_form_preview_request(self, payload: Mapping[str, Any], *, actor: str) -> dict[str, Any]:
        return self.ff_pool_surface.accept_china_form(payload, actor=actor)

    def handle_ff_pool_inventory_preview_request(self, **payload: Any) -> dict[str, Any]:
        return self.ff_pool_surface.accept_inventory_workbook(**payload)

    def handle_ff_pool_overhead_preview_request(
        self,
        payload: Mapping[str, Any],
        *,
        actor: str,
        source_bytes: bytes = b"",
        filename: str = "",
        content_type: str = "",
    ) -> dict[str, Any]:
        return self.ff_pool_surface.accept_pool_overhead_preview(
            payload,
            actor=actor,
            source_bytes=source_bytes,
            filename=filename,
            content_type=content_type,
        )

    def handle_ff_pool_confirm_request(self, request_id: str, *, actor: str | None = None) -> dict[str, Any]:
        return self.ff_pool_surface.confirm_document(request_id, actor=actor)

    def handle_ff_pool_china_template_request(
        self, shipment_id: str, *, facility_id: str = ""
    ) -> tuple[bytes, str, str]:
        data, filename = self.ff_pool_surface.china_template(
            shipment_id, facility_id=facility_id
        )
        return data, filename, (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )

    def handle_ff_pool_inventory_template_request(
        self, facility_id: str, *, scope: str
    ) -> tuple[bytes, str, str]:
        data, filename = self.ff_pool_surface.inventory_template(facility_id, scope)
        return data, filename, (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )

    def handle_warehouse_documents_request(
        self,
        warehouse_key: str,
        *,
        page: int = 1,
        limit: int = 25,
        effect: str = "all",
        reason: str = "all",
        business_date_from: str = "",
        business_date_to: str = "",
        search: str = "",
        include_technical: bool = False,
    ) -> dict[str, Any]:
        return self.warehouse_functional_block.warehouse_documents_page(
            warehouse_key,
            page=page,
            limit=limit,
            effect=effect,
            reason=reason,
            business_date_from=business_date_from,
            business_date_to=business_date_to,
            search=search,
            include_technical=include_technical,
        )

    def handle_warehouse_document_detail_request(
        self,
        warehouse_key: str,
        document_id: str,
    ) -> dict[str, Any]:
        return self.warehouse_functional_block.warehouse_document_detail(
            warehouse_key,
            document_id,
        )

    def handle_warehouse_document_source_file_request(
        self,
        warehouse_key: str,
        document_id: str,
    ) -> tuple[bytes, str, str]:
        return self.warehouse_functional_block.warehouse_document_source_file(
            warehouse_key,
            document_id,
        )

    def handle_ff_inventory_template_request(
        self,
        *,
        business_date: str,
    ) -> tuple[bytes, str, str]:
        return self.ff_inventory_reconciliation.build_template(
            business_date=business_date,
        )

    def handle_ff_inventory_preview_request(
        self,
        workbook_bytes: bytes,
        *,
        business_date: str,
        uploaded_filename: str,
        request_id: str,
        actor: str,
    ) -> dict[str, Any]:
        return self.ff_document_workflow.accept_inventory(
            source_bytes=workbook_bytes,
            source_filename=uploaded_filename,
            business_date=business_date,
            request_id=request_id,
            actor=actor,
        )

    def handle_ff_inventory_status_request(
        self,
        *,
        preview_id: str = "",
        request_id: str = "",
        source_sha256: str = "",
        business_date: str = "",
    ) -> dict[str, Any]:
        return self.ff_document_workflow.inventory_status(
            preview_id=preview_id,
            request_id=request_id,
            source_sha256=source_sha256,
            business_date=business_date,
        )

    def handle_ff_inventory_confirm_request(
        self,
        payload: Mapping[str, Any],
        *,
        actor: str,
    ) -> dict[str, Any]:
        started_at = time.monotonic()
        result = self.ff_inventory_reconciliation.confirm_preview(
            preview_id=str(payload.get("preview_id") or ""),
            confirmation_fingerprint=str(payload.get("fingerprint") or ""),
            created_by=actor,
        )
        self.ff_document_workflow.note_inventory_confirmed(
            preview_id=str(payload.get("preview_id") or ""),
            reconciliation_id=str(result.get("reconciliation_id") or ""),
            actor=actor,
            duration_ms=max(0, int((time.monotonic() - started_at) * 1000)),
        )
        return {
            **result,
            "workflow": self.ff_document_workflow.inventory_status(
                preview_id=str(payload.get("preview_id") or "")
            ),
        }

    def handle_ff_inventory_rollback_request(
        self,
        payload: Mapping[str, Any],
        *,
        actor: str,
    ) -> dict[str, Any]:
        result = self.ff_inventory_reconciliation.rollback(
            confirmation_fingerprint=str(payload.get("fingerprint") or ""),
            approval_reference=str(payload.get("approval_reference") or "ui-explicit-storno"),
            reason=str(payload.get("reason") or ""),
            created_by=actor,
        )
        result["replay"] = self._enqueue_and_replay_ff_inventory(
            reconciliation_id=str(result.get("reconciliation_id") or ""),
            reversal=True,
        )
        return result

    def handle_ff_overhead_preview_request(
        self,
        payload: Mapping[str, Any],
        *,
        actor: str,
    ) -> dict[str, Any]:
        return self.ff_document_workflow.accept_overhead(
            business_date=str(payload.get("business_date") or ""),
            amount_rub=payload.get("amount_rub"),
            reason=str(payload.get("reason") or ""),
            request_id=str(payload.get("request_id") or ""),
            actor=actor,
        )

    def handle_ff_overhead_status_request(
        self,
        *,
        preview_id: str = "",
        request_id: str = "",
        document_id: str = "",
    ) -> dict[str, Any]:
        return self.ff_document_workflow.overhead_status(
            preview_id=preview_id,
            request_id=request_id,
            document_id=document_id,
        )

    def handle_ff_overhead_confirm_request(
        self,
        payload: Mapping[str, Any],
        *,
        actor: str,
    ) -> dict[str, Any]:
        started_at = time.monotonic()
        preview_id = str(payload.get("preview_id") or "")
        workflow = (
            self.ff_document_workflow.overhead_status(preview_id=preview_id)
            if preview_id
            else {}
        )
        details = dict(workflow.get("details") or {})
        result = self.ff_overhead_allocation.apply_plan(
            business_date=str(details.get("business_date") or payload.get("business_date") or ""),
            amount_rub=details.get("amount_rub", payload.get("amount_rub")),
            reason=str(details.get("reason") or payload.get("reason") or ""),
            confirmation_fingerprint=str(payload.get("fingerprint") or ""),
            created_by=actor,
        )
        self.ff_document_workflow.note_overhead_confirmed(
            preview_id=preview_id,
            document_id=str(result.get("document_id") or ""),
            actor=actor,
            duration_ms=max(0, int((time.monotonic() - started_at) * 1000)),
        )
        return {
            **result,
            "workflow": self.ff_document_workflow.overhead_status(
                document_id=str(result.get("document_id") or "")
            ),
        }

    def handle_ff_overhead_reversal_preview_request(
        self,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self.ff_overhead_allocation.build_reversal_plan(
            document_id=str(payload.get("document_id") or ""),
            reason=str(payload.get("reason") or ""),
        )

    def handle_ff_overhead_reversal_confirm_request(
        self,
        payload: Mapping[str, Any],
        *,
        actor: str,
    ) -> dict[str, Any]:
        result = self.ff_overhead_allocation.apply_reversal(
            document_id=str(payload.get("document_id") or ""),
            reason=str(payload.get("reason") or ""),
            confirmation_fingerprint=str(payload.get("fingerprint") or ""),
            created_by=actor,
        )
        result["replay"] = self._replay_ff_document_queue(
            stable_source_ids=["ff_overhead_reversal:" + str(result.get("document_id") or "")]
        )
        return result

    def _enqueue_and_replay_ff_inventory(
        self,
        *,
        reconciliation_id: str,
        reversal: bool,
    ) -> dict[str, Any]:
        if not reconciliation_id:
            return {"status": "idle", "reason": "inventory_identity_missing"}
        with sqlite3.connect(self.runtime.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM sheet_vitrina_v1_ff_inventory_reconciliations WHERE reconciliation_id=?",
                (reconciliation_id,),
            ).fetchone()
        if row is None:
            return {"status": "failed", "error": "inventory audit row is missing"}
        manifest = json.loads(str(row["manifest_json"] or "{}"))
        nm_ids = sorted(
            {
                int(item.get("nm_id") or 0)
                for item in manifest.get("per_sku") or []
                if int(item.get("nm_id") or 0) > 0
            }
        )
        stable_source_id = "ff_inventory:" + reconciliation_id
        source_revision = "sha256:" + hashlib.sha256(
            json.dumps(
                {
                    "fingerprint": str(row["plan_fingerprint"]),
                    "status": str(row["status"]),
                    "reversal": bool(reversal),
                    "audit": str(row["reconciliation_json"]),
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        enqueue_warehouse_targeted_recalculation(
            runtime=self.runtime,
            stable_source_id=stable_source_id,
            source_revision=source_revision,
            effective_date=str(row["business_date"]),
            affected_nm_ids=nm_ids,
            requested_at=self.activated_at_factory(),
        )
        return self._replay_ff_document_queue(stable_source_ids=[stable_source_id])

    def _replay_ff_document_queue(
        self, *, stable_source_ids: Iterable[str],
    ) -> dict[str, Any]:
        # The source and exact targeted queue already committed. Admission is
        # before queue scans/plans/domain locks; busy never claims running.
        from packages.application.business_data_heavy_admission import HeavyAdmissionBusy, heavy_admitted
        from packages.application.business_data_procedure_admission import MaintenanceAdmissionBlocked
        identities = sorted({str(item) for item in stable_source_ids if str(item)})
        try:
            with heavy_admitted(self.runtime.runtime_dir, operation="ff-targeted-replay"):
                return self._replay_ff_document_queue_admitted(stable_source_ids=identities)
        except (HeavyAdmissionBusy, MaintenanceAdmissionBlocked) as exc:
            return {"status": "queued", "deferred": True, "reason": str(exc),
                    "stable_source_ids": identities}

    def _replay_ff_document_queue_admitted(
        self,
        *,
        stable_source_ids: Iterable[str],
    ) -> dict[str, Any]:
        from packages.application.business_data_heavy_admission import require_heavy_owner
        require_heavy_owner(self.runtime.runtime_dir)
        stable_ids = sorted({str(item) for item in stable_source_ids if str(item)})
        if not stable_ids:
            return {"status": "idle", "reason": "stable_source_missing"}
        placeholders = ",".join("?" for _ in stable_ids)
        with sqlite3.connect(self.runtime.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = [
                dict(item)
                for item in conn.execute(
                    f"""
                    SELECT * FROM sheet_vitrina_v1_warehouse_targeted_recalc_queue
                    WHERE stable_source_id IN ({placeholders}) AND status IN ('queued','running')
                    ORDER BY requested_at,queue_id
                    """,
                    tuple(stable_ids),
                ).fetchall()
            ]
        if not rows:
            return {"status": "complete", "idempotent": True, "queue_count": 0}
        if self.warehouse_functional_block.readback().get("status") != "ready":
            return {
                "status": "queued",
                "reason": "functional_cutover_not_ready",
                "queue_ids": [str(item["queue_id"]) for item in rows],
            }
        affected_nm_ids = sorted(
            {
                int(nm_id)
                for item in rows
                for nm_id in json.loads(str(item["affected_nm_ids_json"] or "[]"))
                if int(nm_id) > 0
            }
        )
        exact_requests = [
            {
                **item,
                "affected_nm_ids": json.loads(str(item["affected_nm_ids_json"] or "[]")),
            }
            for item in rows
        ]
        try:
            plan = self.warehouse_functional_block.build_targeted_recovery_plan(
                affected_nm_ids=affected_nm_ids,
                stable_source_ids=stable_ids,
                targeted_recalc_requests=exact_requests,
            )
            publication = self.warehouse_functional_block.apply_plan(
                plan,
                confirm_fingerprint=str(plan["plan_fingerprint"]),
            )
            economics = self.calculation_parameters_block.publish_current_functional_economics(
                verified_backup=self.calculation_parameters_block.prepare_functional_economics_backup(),
            )
            mark_ff_replay_economics(
                self.runtime,
                queue_ids=[str(item["queue_id"]) for item in rows],
                status="complete",
                occurred_at=self.activated_at_factory(),
            )
        except Exception as exc:
            error_text = str(exc)[:1000]
            queue_ids = [str(item["queue_id"]) for item in rows]
            retry_placeholders = ",".join("?" for _ in queue_ids)
            with sqlite3.connect(self.runtime.db_path) as conn:
                conn.execute(
                    f"""
                    UPDATE sheet_vitrina_v1_warehouse_targeted_recalc_queue
                    SET status='queued',started_at=NULL,finished_at=NULL,error=?
                    WHERE queue_id IN ({retry_placeholders})
                    """,
                    (error_text, *queue_ids),
                )
                conn.commit()
            return {
                "status": "failed",
                "error": error_text,
                "queue_ids": queue_ids,
            }
        return {
            "status": "complete",
            "queue_ids": [str(item["queue_id"]) for item in rows],
            "functional_version_id": str((publication.get("active_version") or {}).get("version_id") or ""),
            "economics_plan_fingerprint": str(economics.get("plan_fingerprint") or ""),
        }

    def handle_warehouse_balance_detail_request(
        self,
        warehouse_key: str,
        nm_id: int,
    ) -> dict[str, Any]:
        return self.warehouse_functional_block.warehouse_balance_detail(
            warehouse_key,
            nm_id,
        )

    def handle_warehouse_recovery_status_request(self) -> dict[str, Any]:
        """Return one durable operator view for every warehouse recovery tier."""

        return WarehouseRecoveryRegistry(
            runtime_dir=self.runtime.runtime_dir,
            db_path=self.runtime.db_path,
        ).checked_public_status()

    @_heavy_http_method
    def handle_warehouse_manual_sync_request(self) -> dict[str, Any]:
        with warehouse_functional_job_lock(self.runtime.runtime_dir) as metrics:
            payload = self._handle_owned_warehouse_manual_sync_request(
                owner_token=str(metrics["owner_token"]),
            )
        payload["lock_metrics"] = metrics
        return payload

    def _handle_owned_warehouse_manual_sync_request(self, *, owner_token: str, durable_run_id: str = "",
                                                  before_capture=None, before_plan=None) -> dict[str, Any]:
        require_heavy_owner(self.runtime.runtime_dir)
        require_warehouse_job_owner(self.runtime.runtime_dir, owner_token)
        active_phase = ""

        def run_phase(phase_key: str, operation: Callable[[], Any]) -> Any:
            nonlocal active_phase
            active_phase = phase_key
            self.warehouse_update_journal.phase_started(durable_run_id, phase_key)
            try:
                if before_capture is not None:
                    before_capture(self.now_factory())
                value = operation()
            except Exception as exc:
                # Optional terminal evidence must not replace the business error.
                try:
                    from packages.application.warehouse_update_journal import phase_error_details
                    from packages.application.sheet_vitrina_v1_cycle import CycleDateRollover
                    from packages.application.cycle_fbs_catalog import CycleFbsCatalogChanged
                    from packages.application.fbs_snapshot_cost import FbsSourceCaptureError
                    details = phase_error_details(exc, phase_key, durable_run_id)
                    if isinstance(exc, (CycleDateRollover, CycleFbsCatalogChanged, FbsSourceCaptureError)) and hasattr(exc, 'completed_effects'):
                        details['completed_effects'] = exc.completed_effects
                    self.warehouse_update_journal.phase_finished(
                        durable_run_id, phase_key, status="failed", error=type(exc).__name__,
                        details=details)
                except Exception:
                    if isinstance(exc, CycleDateRollover):
                        from packages.application.sheet_vitrina_v1_cycle import CycleStageFailure
                        raise CycleStageFailure('cycle_rollover_evidence_unavailable') from exc
                    pass
                raise
            item_count = 0
            if isinstance(value, Mapping):
                item_count = int(
                    value.get("changed_rows")
                    or value.get("processed_count")
                    or value.get("request_count")
                    or value.get("row_count")
                    or 0
                )
            self.warehouse_update_journal.phase_finished(
                durable_run_id,
                phase_key,
                item_count=item_count,
                status=("degraded" if phase_key == "functional_publication"
                        and isinstance(value, Mapping)
                        and (value.get("fbs_snapshot_accounting") or {}).get("status") == "unavailable"
                        else "success"),
                details=dict(value) if isinstance(value, Mapping) else {},
            )
            return value

        try:
            if not durable_run_id:
                durable_run_id = self.warehouse_update_journal.start(trigger_source="manual")
            from packages.application.warehouse_recovery_sync_retention import run_bounded_recovery_retention
            retention_before = run_phase("recovery_retention_before",
                lambda: run_bounded_recovery_retention(self.runtime))
            economics_backup = (
                self.calculation_parameters_block.prepare_functional_economics_backup()
            )
            supply_payload = run_phase(
                "wb_supply_registry",
                lambda: self.wb_supplies_block.sync_functional_sources(
                    record_ff_movements=False
                ),
            )
            transit_cost_collection = run_phase(
                "transit_enrichment",
                self.wb_supplies_block.collect_all_due_transit_costs,
            )
            downstream_cost_layers = run_phase(
                "cost_materialization",
                lambda: self.our_wb_cost_block.materialize_wb_supply_cost_layers(
                    opening_date="2026-07-01"
                ),
            )
            ff_state = run_phase(
                "ff_ledger_reservations",
                self.wb_supplies_block.reconcile_functional_ff_state,
            )
            from packages.application.operator_ff_overhead import drain as drain_overheads, reconcile as reconcile_overheads
            drain_overheads(self.runtime.db_path, self.runtime.runtime_dir)
            from packages.application.operator_warehouse_documents import drain as drain_operator_documents, reconcile as reconcile_operator_documents
            operator_documents = drain_operator_documents(self.runtime)
            def build_warehouse_plan():
                if before_plan is not None:
                    before_plan()
                return (self.warehouse_functional_block.build_sync_plan(before_capture=before_capture)
                        if before_capture is not None else self.warehouse_functional_block.build_sync_plan())
            plan = run_phase(
                "official_complete_wb_stocks",
                build_warehouse_plan,
            )
            def publish_functional() -> dict[str, Any]:
                nonlocal plan
                from apps.warehouse_functional_runner import _publish_fbs_snapshot_accounting
                from packages.application.sheet_vitrina_v1_cycle import CycleDateRollover
                from packages.application.warehouse_functional import WarehouseBusinessDateBoundaryError
                try:
                    result = self.warehouse_functional_block.apply_plan(
                        plan, confirm_fingerprint=str(plan["plan_fingerprint"]))
                except WarehouseBusinessDateBoundaryError:
                    # This exact native check precedes the functional write.
                    if before_capture is not None:
                        before_capture(self.now_factory())
                    raise
                from packages.application.fbs_accounting_runtime import FbsAccountingUnavailable
                from packages.application.cycle_fbs_catalog import CycleFbsCatalogChanged
                from packages.application.fbs_snapshot_cost import FbsSourceCaptureError
                try:
                    if before_capture is not None:
                        # The functional commit has returned. Keep its evidence,
                        # release the source payloads before expanding the book.
                        from packages.application.cycle_memory import release_cycle_memory
                        plan = {key: plan[key] for key in ("plan_fingerprint", "diff", "wb_valuation")
                                if key in plan}
                        release_cycle_memory()
                        before_capture(self.now_factory())
                    accounting = (_publish_fbs_snapshot_accounting(self.runtime, before_capture=before_capture)
                                  if before_capture is not None else _publish_fbs_snapshot_accounting(self.runtime))
                except (CycleDateRollover, CycleFbsCatalogChanged, FbsSourceCaptureError) as exc:
                    # Mandatory journal evidence survives a subsequent epoch;
                    # the committed functional version is never inferred.
                    version = (result.get('active_version') or {}).get('version_id')
                    if not isinstance(version, str) or not version:
                        from packages.application.sheet_vitrina_v1_cycle import CycleStageFailure
                        raise CycleStageFailure('cycle_rollover_functional_proof_missing') from exc
                    exc.completed_effects = {'functional_version': version,
                        'plan_fingerprint': str(plan['plan_fingerprint']),
                        **({'accounting_publication_not_started': True} if isinstance(exc, CycleDateRollover)
                           else {'accounting_result': 'not_inferred_from_exception'})}
                    raise
                except FbsAccountingUnavailable as exc:
                    # The functional commit is proven; this exact book quality
                    # failure must not stop independent source publication.
                    accounting = exc.diagnostic()
                planning = self.inventory_planning.current()
                return {**result, "fbs_snapshot_accounting": accounting,
                        "planning_inventory_readback": planning}

            result = run_phase("functional_publication", publish_functional)
            planning_inventory_readback = result["planning_inventory_readback"]
            accounting = result.get("fbs_snapshot_accounting") or {}
            if accounting.get("status") == "unavailable":
                # Do not recalculate/acknowledge dependent financial or operator
                # work with an unclosed accounting day. A subsequent sound cycle
                # remains responsible for these obligations.
                self.warehouse_update_journal.phase_finished(
                    durable_run_id, "dependent_replay_economics", status="skipped",
                    error=accounting["reason"], details={"accounting": accounting})
                from packages.application.warehouse_update_journal import COMPLETION_PHASES
                for phase in COMPLETION_PHASES:
                    self.warehouse_update_journal.phase_finished(
                        durable_run_id, phase, status="skipped", error=accounting["reason"])
                retention_after = run_phase("recovery_retention_after",
                    lambda: run_bounded_recovery_retention(self.runtime))
                payload = {"status": "degraded", "durable_run_id": durable_run_id,
                    "active_version": result.get("active_version"),
                    "fbs_snapshot_accounting": accounting,
                    "wb_valuation": dict(plan.get("wb_valuation") or {}),
                    "recovery_retention_before": retention_before,
                    "recovery_retention_after": retention_after,
                    "dependent_replay_economics": {"status": "skipped", "reason": accounting["reason"]}}
                self.warehouse_update_journal.finish(durable_run_id, status="degraded",
                    result=payload, error=accounting["reason"])
                return payload
            overhead_completion = None
            def dependent_replay() -> dict[str, Any]:
                nonlocal overhead_completion
                from packages.application.operator_policy import drain as drain_policy_commands
                policy_operations=drain_policy_commands(self)
                proxy_recalculation = (
                    self.calculation_parameters_block.process_pending_targeted_recalculations(
                        verified_backup=economics_backup,
                    )
                )
                if str(proxy_recalculation.get("status") or "") == "failed":
                    raise RuntimeError(
                        "targeted Proxy recalculation failed: "
                        + str(proxy_recalculation.get("error") or "unknown error")
                    )
                economics_publication = (
                    proxy_recalculation
                    if int(proxy_recalculation.get("request_count") or 0) > 0
                    else self.calculation_parameters_block.publish_current_functional_economics(
                        verified_backup=economics_backup,
                    )
                )
                from packages.application.fbs_accounting_runtime import load as load_accounting_book, current_publication_receipt
                economics_publication = {**economics_publication,
                    "accounting_publication": current_publication_receipt(self.runtime)}
                from packages.application.operator_ff_overhead import capture_pending_completion
                overhead_completion = capture_pending_completion(self.runtime,finance_block=self.wb_finance_weekly_block)
                finance_accounting_before = load_accounting_book(self.runtime.runtime_dir)[1]
                finance_cost_recalculation = self.wb_finance_weekly_block.recalculate_stale_cost_weeks()
                finance_accounting_after = load_accounting_book(self.runtime.runtime_dir)[1]
                finance_cost_recalculation = {**finance_cost_recalculation,
                    'accounting_version': finance_accounting_after,
                    'accounting_version_before': finance_accounting_before,
                    'accounting_version_unchanged': finance_accounting_before == finance_accounting_after}
                transit_cost_replays = (
                    self.runtime.finalize_completed_wb_transit_cost_recalculations(
                        completed_at=self.activated_at_factory(),
                    )
                )
                return {
                    "policy_operations": policy_operations,
                    "proxy_recalculation": proxy_recalculation,
                    "economics_publication": economics_publication,
                    "finance_cost_recalculation": finance_cost_recalculation,
                    "transit_cost_replays": transit_cost_replays,
                }

            dependent = run_phase("dependent_replay_economics", dependent_replay)
            from packages.application.operator_fulfillment_services import reconcile as reconcile_fulfillment
            fulfillment_operations = run_phase("fulfillment_completion", lambda: reconcile_fulfillment(
                self.runtime, seller_id=self.wb_finance_weekly_block.seller_id, now=self.now_factory()))
            from packages.application.operator_ff_overhead import complete_current_cycle
            overhead_completion_result = run_phase("overhead_completion", lambda: complete_current_cycle(
                self.runtime, overhead_completion, finance_block=self.wb_finance_weekly_block,
                finance_receipt=dependent['finance_cost_recalculation'],
                economics_receipt=dependent['economics_publication'], now=self.now_factory()))
            from packages.application.operator_supplier_processing import reconcile as reconcile_supplier_operations
            supplier_operation_completion = run_phase("supplier_completion", lambda: reconcile_supplier_operations(
                self.runtime, seller_id=getattr(self.wb_finance_weekly_block, "seller_id", "canonical")))
            run_phase("overhead_reconciliation", lambda: reconcile_overheads(self.runtime))
            run_phase("operator_document_completion", lambda: reconcile_operator_documents(
                self.runtime, request_ids=operator_documents['request_ids'],
                finance_receipt=dict(dependent.get('finance_cost_recalculation') or {}),
                economics_receipt=dict(dependent.get('economics_publication') or {})))
            retention_after = run_phase("recovery_retention_after",
                lambda: run_bounded_recovery_retention(self.runtime))
            sync = dict(supply_payload.get("sync") or {})
            proxy_recalculation = dict(dependent.get("proxy_recalculation") or {})
            economics_publication = dict(dependent.get("economics_publication") or {})
            finance_cost_recalculation = dict(
                dependent.get("finance_cost_recalculation") or {}
            )
            transit_cost_replays = dict(dependent.get("transit_cost_replays") or {})
            payload = {
                "status": "success",
                "mode": "manual_sync",
                "recovery_retention_before": retention_before,
                "recovery_retention_after": retention_after,
                "fulfillment_operations": fulfillment_operations,
                "overhead_completion": overhead_completion_result,
                "fbs_snapshot_accounting": result.get("fbs_snapshot_accounting"),
                "wb_valuation": dict(plan.get("wb_valuation") or {}),
                "durable_run_id": durable_run_id,
                "official_supply_sync": {
                    "run_id": str(sync.get("run_id") or ""),
                    "changed_rows": int(sync.get("changed_rows") or 0),
                    "accepted_qty_changed_rows": int(sync.get("accepted_qty_changed_rows") or 0),
                },
                "downstream_cost_layers_materialized": downstream_cost_layers,
                "wb_transit_cost_collection": transit_cost_collection,
                "ff_state": ff_state,
                "plan_fingerprint": plan["plan_fingerprint"],
                "diff": plan["diff"],
                "active_version": result.get("active_version"),
                "sync": result.get("sync"),
                "planning_inventory_readback": planning_inventory_readback,
                "proxy_targeted_recalculation": proxy_recalculation,
                "wb_finance_cost_recalculation": finance_cost_recalculation,
                "supplier_operation_completion": supplier_operation_completion,
                "wb_transit_cost_replays": transit_cost_replays,
                "functional_economics_publication": {
                    "plan_fingerprint": economics_publication.get("plan_fingerprint"),
                    "changed_snapshot_count": economics_publication.get("changed_snapshot_count"),
                    "database_written": economics_publication.get("database_written"),
                    "backup_archive": economics_publication.get("backup_archive"),
                },
            }
            self.warehouse_update_journal.finish(
                durable_run_id,
                status="success",
                result=payload,
            )
            return payload

        except Exception as exc:
            if durable_run_id:
                try:
                    self.warehouse_update_journal.finish(
                        durable_run_id, status="failed",
                        error=f"{active_phase}: {type(exc).__name__}" if active_phase else type(exc).__name__)
                except Exception:
                    pass
                try:
                    self.warehouse_functional_block.record_failed_sync(exc)
                except Exception:
                    pass
            raise

    def handle_warehouse_manual_sync_start_request(
        self, payload: Mapping[str, Any] | None = None, *, request_scope: str = "local_operator",
    ) -> dict[str, Any]:
        from packages.application.business_data_cycle_dispatch import legacy_refusal
        managed = legacy_refusal(self.runtime.runtime_dir)
        if managed is not None:
            return managed
        key, fingerprint, body = validate_warehouse_request(payload, request_scope)
        if key:
            prior = self.warehouse_update_journal.lookup(request_key=key, request_scope=request_scope)
            if prior:
                if prior["payload_fingerprint"] != fingerprint:
                    raise WarehouseRequestConflict("request_key already accepted with a different payload")
                return self._warehouse_manual_sync_status_payload(prior, request_scope=request_scope)
        job, busy = self.operator_jobs.start_warehouse_if_idle(
            runtime_dir=self.runtime.runtime_dir, journal=self.warehouse_update_journal,
            runner=self._run_warehouse_manual_sync_job,
            request={"request_key": key, "request_scope": request_scope,
                     "payload_fingerprint": fingerprint, "request_payload_json": body},
        )
        if job is None and key:
            # Close the cross-process race between the initial key lookup and
            # another worker's acceptance under the shared admission.
            prior = self.warehouse_update_journal.lookup(request_key=key, request_scope=request_scope)
            if prior:
                if prior["payload_fingerprint"] != fingerprint:
                    raise WarehouseRequestConflict("request_key already accepted with a different payload")
                return self._warehouse_manual_sync_status_payload(prior, request_scope=request_scope)
        if job and job.get("acceptance_unknown"):
            return {"contract_name": "warehouse_current_source_sync_status", "status": "consumer_pending", "run_id": "",
                    "user_status": "Принятие заявки пока не подтверждено; проверяем её по сохранённому ключу",
                    "short_log": [], "next_action": "read_status", "can_start_new": False, "request_accepted": None}
        if job is None or (job.get("request_scope") and job["request_scope"] != request_scope):
            return {"contract_name": "warehouse_current_source_sync_status", "status": "busy", "run_id": "",
                    "user_status": "Уже выполняется другой пересчёт; новая заявка не принята", "short_log": [],
                    "next_action": "read_status", "can_start_new": False, "request_accepted": False}
        response = self._warehouse_manual_sync_status_payload(job, busy=busy, request_scope=request_scope)
        response["request_accepted"] = not busy
        return response

    def handle_warehouse_manual_sync_status_request(
        self, run_id: str | None = None, *, request_key: str = "", request_scope: str = "local_operator",
    ) -> dict[str, Any]:
        requested = str(run_id or "").strip()
        if requested or request_key:
            if request_key:
                validate_warehouse_request({"request_key": request_key}, request_scope)
            job = self.warehouse_update_journal.lookup(
                public_id=requested, request_key=request_key, request_scope=request_scope,
            )
            if job is None:
                raise ValueError("warehouse operation not found in this scope")
            return self._warehouse_manual_sync_status_payload(job, request_scope=request_scope)
        if warehouse_functional_job_is_busy(self.runtime.runtime_dir):
            job = self.warehouse_update_journal.latest_job(request_scope=request_scope)
            if job and job["status"] in {"accepted", "running"}:
                return self._warehouse_manual_sync_status_payload(job, request_scope=request_scope)
            return {"contract_name": "warehouse_current_source_sync_status", "status": "busy", "run_id": "",
                    "user_status": "Уже выполняется другой пересчёт", "short_log": [],
                    "next_action": "read_status", "can_start_new": False}
        job = self.warehouse_update_journal.latest_job(request_scope=request_scope)
        if job:
            return self._warehouse_manual_sync_status_payload(job, request_scope=request_scope)
        return {"contract_name": "warehouse_current_source_sync_status", "status": "never", "run_id": "",
                "user_status": "Обновление ещё не запускалось", "short_log": [], "last_attempt_at": "",
                "last_success_at": "", "changed_warehouses": 0, "changed_skus": 0,
                "functional_version_id": "", "business_date": "", "next_action": "start",
                "can_start_new": True, "durable_journal": self.warehouse_update_journal.public_status(request_scope=request_scope)}

    def _run_warehouse_manual_sync_job(
        self,
        emit: OperatorLogEmitter,
        durable_run_id: str = "",
    ) -> dict[str, Any]:
        emit("Проверяем общий warehouse lock и предусмотренный restore point.")
        emit("Получаем текущие WB supplies, official stock snapshot и canonical cost layers.")
        result = self._handle_owned_warehouse_manual_sync_request(
            owner_token=require_warehouse_job_owner(self.runtime.runtime_dir), durable_run_id=durable_run_id,
        )
        diff = dict(result.get("diff") or {})
        lines = [
            dict(item)
            for item in diff.get("lines", [])
            if isinstance(item, Mapping)
        ]
        active_version = dict(result.get("active_version") or {})
        changed_warehouses = len(
            {str(item.get("warehouse_key") or "") for item in lines}
        )
        changed_skus = len(
            {int(item.get("nm_id") or 0) for item in lines if item.get("nm_id")}
        )
        emit(
            "Functional publication завершена: "
            f"{changed_warehouses} складов, {changed_skus} SKU изменено."
        )
        emit("Выполняем readback active functional version и зависимой экономики.")
        return {
            "status": "no_change" if not lines else "changed",
            "changed_warehouses": changed_warehouses,
            "changed_skus": changed_skus,
            "changed_line_count": int(diff.get("changed_line_count") or 0),
            "functional_version_id": str(
                active_version.get("version_id")
                or active_version.get("functional_version_id")
                or ""
            ),
            "business_date": str(
                active_version.get("business_date")
                or active_version.get("effective_at")
                or ""
            ),
            "plan_fingerprint": str(result.get("plan_fingerprint") or ""),
            "official_supply_sync": dict(result.get("official_supply_sync") or {}),
            "functional_economics_publication": dict(
                result.get("functional_economics_publication") or {}
            ),
        }

    def _warehouse_manual_sync_status_payload(
        self,
        job: Mapping[str, Any],
        *,
        busy: bool = False,
        request_scope: str = "local_operator",
    ) -> dict[str, Any]:
        status = str(job.get("status") or "accepted")
        if status == "running" and not warehouse_functional_job_is_busy(self.runtime.runtime_dir):
            # The owner may have committed terminal status after our first read
            # and released admission. Re-read this exact scoped ID before
            # classifying an orphan; never substitute the latest operation.
            current = self.warehouse_update_journal.lookup(
                public_id=str(job.get("job_id") or ""), request_scope=request_scope,
            )
            if current is not None:
                job = current
                status = str(job.get("status") or "accepted")
            if status == "running":
                status = "interrupted"  # Read-only; picker persists classification.
        result = dict(job.get("result") or {})
        # New durable results retain the exact phase receipts and final payload.
        diff = result.get("diff")
        raw_lines = diff.get("lines") if isinstance(diff, Mapping) else None
        # Legacy journal compaction stores lists as {item_count, details_omitted}.
        # Such a count does not identify distinct warehouses or SKU.
        lines_known = isinstance(raw_lines, list) and all(isinstance(line, Mapping) for line in raw_lines)
        lines = raw_lines if lines_known else []
        active_version = dict(result.get("active_version") or {})
        changed_warehouses = result.get("changed_warehouses", len({str(line.get("warehouse_key")) for line in lines}) if lines_known else None)
        changed_skus = result.get("changed_skus", len({int(line["nm_id"]) for line in lines if line.get("nm_id")}) if lines_known else None)
        messages = {"accepted": "Заявка принята; ожидает начала обновления", "queued": "Заявка ожидает выполнения",
                    "running": "Выполняется обновление всех складов и себестоимостей",
                    "interrupted": "Обновление прервано; подтверждённые этапы сохранены. Требуется проверка",
                    "consumer_pending": "Данные сохранены; зависимое обновление ожидается",
                    "deferred": "Обновление отложено; требуется проверка"}
        if busy:
            user_status = "Уже выполняется другой пересчёт"
        elif status == "success":
            if changed_warehouses is None or changed_skus is None:
                user_status = "Обновление завершено; подробности изменений не сохранены"
            else:
                user_status = "Без изменений: данные уже актуальны" if not changed_warehouses and not changed_skus else "Готово: все 6 складов и себестоимости обновлены"
        else:
            user_status = messages.get(status) or "Не завершено: " + str(job.get("error") or "требуется проверка")
        durable = self.warehouse_update_journal.public_status(request_scope=request_scope)
        # Exact status must never show phases belonging to the latest run.
        if "phases" in job:
            durable["phases"] = job["phases"]
            durable["manual_updates"] = {
                "run_id": job.get("durable_run_id"), "status": status,
                "last_attempt_at": job.get("started_at"), "finished_at": job.get("finished_at"),
                "last_success_at": job.get("finished_at") if status == "success" else "",
                "functional_version_id": result.get("functional_version_id") or active_version.get("version_id") or "",
                "business_date": result.get("business_date") or active_version.get("business_effective_date") or "",
            }
        try:
            live = self.operator_jobs.get(str(job.get("job_id") or ""))
        except ValueError:
            live = {}
        # Optional live log/lock diagnostics are not identity or completion proof.
        if (live.get("result") or {}).get("lock_metrics"):
            result["lock_metrics"] = live["result"]["lock_metrics"]
        can_start = status == "success" and not busy
        return {
            "contract_name": "warehouse_current_source_sync_status", "status": "busy" if busy else status,
            "run_id": str(job.get("job_id") or ""), "durable_run_id": str(job.get("durable_run_id") or ""),
            "attempt_id": str(job.get("attempt_id") or ""), "user_status": user_status,
            "short_log": list(live.get("log_lines") or job.get("log_lines") or [])[-8:],
            "last_attempt_at": str(job.get("started_at") or ""),
            "last_success_at": str(job.get("finished_at") or "") if status == "success" else "",
            "finished_at": str(job.get("finished_at") or ""), "changed_warehouses": changed_warehouses,
            "changed_skus": changed_skus,
            "functional_version_id": str(result.get("functional_version_id") or active_version.get("version_id") or ""),
            "business_date": str(result.get("business_date") or active_version.get("business_date") or active_version.get("business_effective_date") or ""),
            "technical_details": result, "durable_journal": durable,
            "can_start_new": can_start,
            "next_action": "start" if can_start else "read_status" if status in {"accepted", "queued", "running"} or busy else "review_required",
        }

    def handle_warehouse_emergency_preview_request(self) -> dict[str, Any]:
        return self.warehouse_functional_block.build_emergency_rebuild_plan()

    def handle_warehouse_emergency_apply_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if payload.get("confirm") is not True:
            raise ValueError("explicit emergency rebuild confirmation is required")
        plan = payload.get("plan")
        if not isinstance(plan, Mapping):
            raise ValueError("exact reviewed emergency plan is required")
        fingerprint = str(payload.get("fingerprint") or "")
        if not fingerprint or fingerprint != str(plan.get("plan_fingerprint") or ""):
            raise ValueError("exact reviewed emergency plan fingerprint is required")
        raise ValueError(
            "synchronous emergency apply is disabled on the HTTP/UI contour; "
            "use the repo-owned reviewed-plan runner and its status/readback flow"
        )

    def handle_management_tax_request(self):
        from contextlib import closing
        from packages.application import management_tax, operator_policy
        from packages.business_time import current_business_date_iso
        with closing(operator_policy.readonly(self.runtime.db_path)) as conn:
            return management_tax.require_calendar(conn).public(current_business_date_iso(self.now_factory()))

    def handle_management_tax_save_request(self, payload, *, actor):
        from packages.application.management_tax import KIND
        if not payload.get("_operator_request_id"):
            raise ValueError("Для сохранения ставки нужен идентификатор операции.")
        return self._accept_policy_command(KIND, payload, actor=actor)

    def handle_calculation_parameters_request(self) -> dict[str, Any]:
        return self.calculation_parameters_block.get_payload()

    def handle_calculation_parameters_preview_request(
        self, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self.calculation_parameters_block.preview_version(self._with_shared_tax(payload))

    def _with_shared_tax(self, payload):
        from decimal import Decimal, InvalidOperation
        day = str(payload.get("effective_date") or "")[:10]
        rate = self.calculation_parameters_block.parameters_for_date(day).tax_rate
        try:
            if Decimal(str(payload.get("tax_rate", rate))) != rate:
                raise ValueError("Ставка изменилась. Обновите параметры расчёта.")
        except InvalidOperation as exc:
            raise ValueError("Некорректная ставка.") from exc
        return {**payload, "tax_rate": str(rate)}

    def handle_calculation_parameters_save_request(
        self, payload: Mapping[str, Any], *, actor: str
    ) -> dict[str, Any]:
        return self._accept_policy_command('legacy_proxy', self._with_shared_tax(payload), actor=actor)

    def handle_proxy_v4_parameters_request(self) -> dict[str, Any]:
        return self.proxy_v4_parameters_block.get_payload()

    def handle_proxy_v4_parameters_preview_request(
        self, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        raise ValueError("Налог настраивается в разделе «Настройки → Расчёты → Налоги».")

    def handle_proxy_v4_parameters_save_request(
        self, payload: Mapping[str, Any], *, actor: str
    ) -> dict[str, Any]:
        raise ValueError("Налог настраивается в разделе «Настройки → Расчёты → Налоги».")

    def _accept_policy_command(self,kind,payload,*,actor):
        from uuid import uuid4
        from packages.application.operator_policy import accept,read_bound
        identity=str(payload.get('_operator_request_id') or ('oppolicy_'+uuid4().hex))
        try:return accept(self,kind,payload,actor=actor,operation_id=identity)
        except Exception:
            saved=read_bound(self.runtime.db_path,identity,actor=actor,kind=kind,payload=payload)
            if saved:return {'status':'ok','acceptance':saved}
            raise

    def handle_policy_operation_request(self,identity,*,actor):
        from packages.application.operator_policy import read
        saved=read(self.runtime.db_path,identity,actor=actor)
        return {'status':'ok','operation':saved} if saved else None

    def handle_ff_stock_status_request(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        query = dict(params or {})
        return self.ff_stock_ledger_block.get_status(
            operations_limit=_first_query_value(query, "operations_limit", "limit", default=50),
            operations_page=_first_query_value(query, "operations_page", "page", default=1),
            operations_offset=_first_query_value(query, "operations_offset", "offset", default=None),
            show_technical_archive=_coerce_query_bool(
                _first_query_value(query, "show_technical_archive", default=None),
                default=True,
            ),
        )

    def handle_ff_stock_export_request(self) -> tuple[bytes, str, str]:
        return self.ff_stock_ledger_block.export_current_balances_xlsx()

    def handle_ff_stock_preview_request(
        self,
        workbook_bytes: bytes,
        *,
        operation_type: str,
        uploaded_filename: str | None = None,
        uploaded_content_type: str | None = None,
    ) -> dict[str, Any]:
        return self.ff_stock_ledger_block.parse_manual_operation_preview(
            workbook_bytes,
            operation_type=operation_type,
            uploaded_filename=uploaded_filename,
            uploaded_content_type=uploaded_content_type,
        )

    def handle_ff_stock_confirm_request(self, payload: Mapping[str, Any], *, actor: str = "") -> dict[str, Any]:
        preview_id = str(payload.get("preview_id") or "").strip()
        if not preview_id:
            raise ValueError("preview_id is required")
        return self.ff_stock_ledger_block.confirm_manual_operation(preview_id, created_by=actor)

    def handle_ff_stock_operation_file_request(self, operation_id: str) -> tuple[bytes, str, str]:
        return self.ff_stock_ledger_block.download_operation_source_file(operation_id)

    def handle_nomenclature_list_request(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        visibility = str(params.get("visibility") or "visible")
        return self.supplier_shipments_block.list_nomenclature(visibility=visibility)

    def handle_nomenclature_export_request(self) -> tuple[bytes, str, str]:
        return self.supplier_shipments_block.export_nomenclature_xlsx()

    def _nomenclature_operator_request(self, payload, *, action, actor, target=''):
        from packages.application.operator_nomenclature import request
        body=dict(payload)
        identity=body.pop('_operator_request_id',None) or 'opsku_'+uuid4().hex
        expected=body.pop('_operator_expected_revision',None)
        return body,request(identity,actor=actor,action=action,
            payload={'target':target,'body':body},expected=expected)

    def handle_nomenclature_operation_request(self, identity, *, actor):
        from packages.application.operator_nomenclature import read
        return {'contract_name':'operator_operations_v1','status':'ready',
                'operation':read(self.runtime.db_path,identity,actor=actor)}

    def handle_nomenclature_import_request(
        self, workbook_bytes: bytes, *, uploaded_filename: str | None = None,
        uploaded_content_type: str | None = None, dry_run: bool = False,
        actor: str = 'local_operator', request_id=None, expected_revision=None,
    ) -> dict[str, Any]:
        if dry_run:
            return self.supplier_shipments_block.import_nomenclature_xlsx(workbook_bytes,
                uploaded_filename=uploaded_filename,uploaded_content_type=uploaded_content_type,dry_run=True)
        from packages.application.operator_nomenclature import perform
        _body,req=self._nomenclature_operator_request({
            '_operator_request_id':request_id,'_operator_expected_revision':expected_revision,
            'file_sha256':hashlib.sha256(workbook_bytes).hexdigest(),
            'filename':uploaded_filename},action='import',actor=actor)
        return perform(self.runtime,req,lambda:self.supplier_shipments_block.import_nomenclature_xlsx(
            workbook_bytes,uploaded_filename=uploaded_filename,
            uploaded_content_type=uploaded_content_type,operator_request=req))

    def handle_nomenclature_create_request(self, payload: Mapping[str, Any], *, actor='local_operator') -> dict[str, Any]:
        from packages.application.operator_nomenclature import perform
        body,req=self._nomenclature_operator_request(payload,action='create',actor=actor)
        return perform(self.runtime,req,lambda:self.supplier_shipments_block.create_nomenclature_item(body,operator_request=req))

    def handle_nomenclature_patch_request(self, item_id: str, payload: Mapping[str, Any], *, actor='local_operator') -> dict[str, Any]:
        from packages.application.operator_nomenclature import perform
        body,req=self._nomenclature_operator_request(payload,action='update',actor=actor,target=item_id)
        return perform(self.runtime,req,lambda:self.supplier_shipments_block.update_nomenclature_item(item_id,body,operator_request=req))

    def handle_nomenclature_delete_request(self, item_id: str, *, actor='local_operator', request_id=None, expected_revision=None) -> dict[str, Any]:
        from packages.application.operator_nomenclature import perform
        _body,req=self._nomenclature_operator_request({'_operator_request_id':request_id,
            '_operator_expected_revision':expected_revision},action='delete',actor=actor,target=item_id)
        return perform(self.runtime,req,lambda:self.supplier_shipments_block.deactivate_nomenclature_item(item_id,operator_request=req))

    def handle_nomenclature_barcode_sync_request(self, payload: Mapping[str, Any], *, actor='local_operator') -> dict[str, Any]:
        from packages.application.operator_nomenclature import accept_external
        body,req=self._nomenclature_operator_request(payload,action='wb_sync',actor=actor)
        return accept_external(self.runtime,req,body,accepted_at=self.supplier_shipments_block.timestamp_factory())

    def handle_nomenclature_item_barcode_sync_request(self, item_id: str, *, actor='local_operator', request_id=None, expected_revision=None) -> dict[str, Any]:
        from packages.application.operator_nomenclature import accept_external
        body,req=self._nomenclature_operator_request({'item_id':item_id,
            '_operator_request_id':request_id,'_operator_expected_revision':expected_revision},
            action='barcode',actor=actor,target=item_id)
        return accept_external(self.runtime,req,body,accepted_at=self.supplier_shipments_block.timestamp_factory())

    def _attach_wb_finance_cost_recalculation(
        self, result: Mapping[str, Any]
    ) -> dict[str, Any]:
        payload = dict(result)
        if payload.get('status') != 'ok':
            payload['wb_finance_cost_recalculation'] = {'status': 'not_required',
                'reason': 'no_successful_source_result'}
            return payload
        # These saved rows are already durable. Busy/error here describes only
        # the derived Finance continuation, never rejection of the source.
        from packages.application.business_data_procedure_admission import MaintenanceAdmissionBlocked
        try:
            payload['wb_finance_cost_recalculation'] = self.wb_finance_weekly_block.recalculate_stale_cost_weeks()
        except Exception as exc:
            from packages.application.ready_publication import canonical, digest
            items = ([payload['item']] if isinstance(payload.get('item'), Mapping) else
                [item.get('item', item) for item in payload.get('items', []) if isinstance(item, Mapping)])
            identities = sorted((dict(item) for item in items), key=lambda item: str(item.get('item_id', '')))
            deferred = isinstance(exc, (HeavyAdmissionBusy, MaintenanceAdmissionBlocked))
            payload['wb_finance_cost_recalculation'] = {
                'status': 'deferred' if deferred else 'failed', 'reason': type(exc).__name__,
                'source_accepted': True, 'source_revision_count': len(identities),
                'source_revision_fingerprint': digest(canonical(identities)),
                'retry_policy': 'authoritative_source_stale_detection',
                'exact_revision_acked': False,
            }
        return payload

    def handle_sku_groups_list_request(self) -> dict[str, Any]:
        return self.supplier_shipments_block.list_sku_groups(include_inactive=True)

    def handle_sku_groups_create_request(self, payload: Mapping[str, Any], *, actor='local_operator') -> dict[str, Any]:
        from packages.application.operator_nomenclature import perform
        body,req=self._nomenclature_operator_request(payload,action='group_create',actor=actor)
        return perform(self.runtime,req,lambda:self.supplier_shipments_block.create_sku_group(body,operator_request=req))

    def handle_sku_groups_patch_request(self, group_key: str, payload: Mapping[str, Any], *, actor='local_operator') -> dict[str, Any]:
        from packages.application.operator_nomenclature import perform
        body,req=self._nomenclature_operator_request(payload,action='group_update',actor=actor,target=group_key)
        return perform(self.runtime,req,lambda:self.supplier_shipments_block.update_sku_group(group_key,body,operator_request=req))

    def handle_sku_groups_delete_request(self, group_key: str, *, actor='local_operator', request_id=None, expected_revision=None) -> dict[str, Any]:
        from packages.application.operator_nomenclature import perform
        _body,req=self._nomenclature_operator_request({'_operator_request_id':request_id,
            '_operator_expected_revision':expected_revision},action='group_delete',actor=actor,target=group_key)
        return perform(self.runtime,req,lambda:self.supplier_shipments_block.deactivate_sku_group(group_key,operator_request=req))

    @_heavy_http_method
    def _run_sheet_auto_update(
        self,
        *,
        as_of_date: str | None,
        log: OperatorLogEmitter | None,
    ) -> dict[str, Any]:
        emit = log or _noop_log
        with self._sheet_cycle_lock:
            started_at = self.activated_at_factory()
            requested_as_of_date = _resolve_sheet_refresh_as_of_date(
                as_of_date,
                now=self.now_factory(),
            )
            self.runtime.mark_sheet_vitrina_auto_update_started(
                started_at=started_at,
                as_of_date=requested_as_of_date,
            )
            emit(
                _format_log_event(
                    "cycle_start",
                    cycle="auto_update",
                    route=SHEET_VITRINA_REFRESH_ROUTE,
                    requested_as_of_date=requested_as_of_date,
                    action="build_ready_snapshot_for_web_vitrina",
                    trigger=SHEET_VITRINA_DAILY_TIMER_NAME,
                    execution_mode=EXECUTION_MODE_AUTO_DAILY,
                )
            )
            refresh_payload: dict[str, Any] | None = None
            load_payload: dict[str, Any] | None = None
            wb_supplies_payload: dict[str, Any] | None = None
            try:
                refresh_payload = self._run_sheet_refresh(
                    as_of_date=requested_as_of_date,
                    log=emit,
                    execution_mode=EXECUTION_MODE_AUTO_DAILY,
                )
            except Exception as exc:
                finished_at = self.activated_at_factory()
                auto_result = _build_auto_update_result_payload(
                    refresh_payload=refresh_payload,
                    load_payload=load_payload,
                    technical_status="error",
                    finished_at=finished_at,
                    error=str(exc),
                    wb_supplies_payload=wb_supplies_payload,
                )
                self.runtime.save_sheet_vitrina_auto_update_result(
                    started_at=started_at,
                    finished_at=finished_at,
                    status="error",
                    as_of_date=(
                        str(refresh_payload["as_of_date"])
                        if refresh_payload is not None
                        else requested_as_of_date
                    ),
                    snapshot_id=(
                        str(refresh_payload["snapshot_id"])
                        if refresh_payload is not None
                        else None
                    ),
                    refreshed_at=(
                        str(refresh_payload["refreshed_at"])
                        if refresh_payload is not None
                        else None
                    ),
                    error=str(exc),
                    result_payload=auto_result,
                )
                emit(
                    _format_log_event(
                        "cycle_finish",
                        cycle="auto_update",
                        status="error",
                        semantic_status=auto_result.get("semantic_status"),
                        semantic_reason=auto_result.get("semantic_reason"),
                        route=SHEET_VITRINA_REFRESH_ROUTE,
                        error=str(exc),
                    )
                )
                raise

            # WB operational state is materialized by the bounded hourly contour.
            # A full vitrina refresh is a read-only consumer of that state and must
            # never trigger supply APIs or Seller Portal automation as a side effect.
            wb_supplies_payload = {
                "status": "success",
                "semantic_status": "success",
                "stage": "wb_supplies_auto_sync",
                "reason": "disabled: read materialized hourly WB state",
                "official_sync": {"status": "materialized_hourly"},
                "transit_cost": {"status": "not_requested"},
            }
            finished_at = self.activated_at_factory()
            auto_result = _build_auto_update_result_payload(
                refresh_payload=refresh_payload,
                load_payload=load_payload,
                technical_status="success",
                finished_at=finished_at,
                error=None,
                wb_supplies_payload=wb_supplies_payload,
            )
            auto_status = str(auto_result.get("semantic_status") or "warning")
            self.runtime.save_sheet_vitrina_auto_update_result(
                started_at=started_at,
                finished_at=finished_at,
                status=auto_status,
                as_of_date=str(refresh_payload["as_of_date"]),
                snapshot_id=str(refresh_payload["snapshot_id"]),
                refreshed_at=str(refresh_payload["refreshed_at"]),
                error=None if auto_status == "success" else str(auto_result.get("semantic_reason") or ""),
                result_payload=auto_result,
            )
            emit(
                _format_log_event(
                    "cycle_finish",
                    cycle="auto_update",
                    status=auto_status,
                    semantic_status=auto_result.get("semantic_status"),
                    semantic_reason=auto_result.get("semantic_reason"),
                    route=SHEET_VITRINA_REFRESH_ROUTE,
                    snapshot_id=refresh_payload["snapshot_id"],
                )
            )
            payload = dict(refresh_payload)
            payload["technical_status"] = str(payload.get("technical_status") or payload.get("status") or "success")
            payload["status"] = str(auto_result.get("semantic_status") or "warning")
            payload["status_label"] = str(auto_result.get("semantic_label") or "")
            payload["status_reason"] = str(auto_result.get("semantic_reason") or "")
            payload["semantic_status"] = str(auto_result.get("semantic_status") or "warning")
            payload["semantic_label"] = str(auto_result.get("semantic_label") or "")
            payload["semantic_tone"] = str(auto_result.get("semantic_tone") or "warning")
            payload["semantic_reason"] = str(auto_result.get("semantic_reason") or "")
            payload["auto_result"] = auto_result
            payload["wb_supplies_auto_sync_status"] = auto_result.get("wb_supplies_auto_sync_status")
            payload["wb_supplies_auto_sync"] = auto_result.get("wb_supplies_auto_sync")
            payload["operation"] = "auto_update"
            payload["auto_update_started_at"] = started_at
            payload["auto_update_finished_at"] = finished_at
            payload["server_context"] = self.build_sheet_server_context()
            payload["manual_context"] = self.build_sheet_manual_context()
            payload["load_context"] = self.build_sheet_load_context()
            return payload

    def _run_wb_supplies_auto_sync(self, *, log: OperatorLogEmitter | None) -> dict[str, Any]:
        del log
        return {
            "status": "success",
            "semantic_status": "success",
            "stage": "wb_supplies_auto_sync",
            "reason": "disabled: read materialized hourly WB state",
            "official_sync": {"status": "materialized_hourly"},
            "transit_cost": {"status": "not_requested"},
            "finished_at": self.activated_at_factory(),
        }

    def _maybe_start_wb_supplies_auto_transit_cost_enrichment(self, *, log: OperatorLogEmitter | None) -> dict[str, Any]:
        emit = log or _noop_log
        try:
            from apps.seller_portal_automation_guard import current_lock_status

            lock_status = current_lock_status(self.runtime.runtime_dir)
        except Exception as exc:  # noqa: BLE001 - diagnostics-only preflight.
            return {"status": "skipped_lock_probe_failed", "warning": str(exc)}
        if bool(lock_status.get("busy")):
            return {"status": "skipped_lock_busy", "warning": "seller_portal_automation_busy", "lock": lock_status}
        try:
            session = self.handle_seller_portal_session_check_request(
                launcher_download_path=SHEET_VITRINA_SELLER_RECOVERY_LAUNCHER_ROUTE,
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics-only preflight.
            return {"status": "skipped_session_probe_failed", "warning": str(exc)}
        session_status = str(session.get("status") or "")
        if session_status != "session_valid_canonical":
            return {
                "status": "skipped_session_not_valid",
                "warning": session_status or "session_not_valid",
                "session_status": session_status,
                "session_status_label": str(session.get("status_label") or ""),
            }
        try:
            payload = self.wb_supplies_block.start_transit_cost_enrichment({"limit": 20, "force": False})
        except Exception as exc:  # noqa: BLE001 - transit cost is supplemental.
            return {"status": "failed_to_start", "warning": str(exc), "session_status": session_status}
        active_run = payload.get("active_run") if isinstance(payload.get("active_run"), Mapping) else {}
        candidate_count = int(payload.get("candidate_count") or active_run.get("candidate_count") or 0)
        run_status = str(payload.get("status") or active_run.get("status") or "")
        status = "skipped_no_candidates" if candidate_count <= 0 else "queued" if run_status in {"queued", "running"} else run_status or "accepted"
        emit(
            _format_log_event(
                "wb_supplies_auto_transit_cost",
                status=status,
                run_id=str(payload.get("run_id") or ""),
                candidate_count=candidate_count,
            )
        )
        return {
            "status": status,
            "run_id": str(payload.get("run_id") or ""),
            "candidate_count": candidate_count,
            "session_status": session_status,
            "limit": 20,
        }

    @_heavy_http_method
    def _run_sheet_scheduled_auto_update(
        self,
        *,
        schedule_id: str,
        due_at: str,
        trigger_source: str,
        log: OperatorLogEmitter | None,
    ) -> dict[str, Any]:
        emit = log or _noop_log
        started_at = self.activated_at_factory()
        run_id = SHEET_OPERATOR_JOB_ID.get()
        self.sheet_auto_refresh_schedules_block.mark_run_started(
            schedule_id,
            started_at=started_at,
            due_at=due_at,
            run_id=run_id,
            trigger_source=trigger_source,
        )
        emit(
            _format_log_event(
                "auto_schedule_start",
                schedule_id=schedule_id,
                due_at=due_at,
                trigger_source=trigger_source,
                run_id=run_id,
            )
        )
        try:
            result = self._run_sheet_auto_update(as_of_date=None, log=emit)
        except Exception as exc:
            finished_at = self.activated_at_factory()
            self.sheet_auto_refresh_schedules_block.mark_run_finished(
                schedule_id,
                finished_at=finished_at,
                error=str(exc),
            )
            raise
        finished_at = self.activated_at_factory()
        self.sheet_auto_refresh_schedules_block.mark_run_finished(
            schedule_id,
            finished_at=finished_at,
            result_payload=result,
        )
        result["auto_schedule"] = self.sheet_auto_refresh_schedules_block.get_schedule(schedule_id)
        result["auto_schedule_trigger_source"] = trigger_source
        return result

    @_heavy_http_method
    def _run_sheet_refresh(
        self,
        *,
        as_of_date: str | None,
        log: OperatorLogEmitter | None,
        execution_mode: str = EXECUTION_MODE_MANUAL_OPERATOR,
    ) -> dict[str, Any]:
        emit = log or _noop_log
        with self._sheet_cycle_lock:
            refresh_started_at = self.activated_at_factory()
            refresh_started_perf = time.perf_counter()
            refresh_diagnostics = _new_operator_refresh_diagnostics(
                job_id=SHEET_OPERATOR_JOB_ID.get(),
                execution_mode=execution_mode,
                started_at=refresh_started_at,
            )
            try:
                requested_as_of_date = as_of_date or "default"
                resolve_phase = _start_operator_phase(
                    "resolve_effective_date",
                    started_at=self.activated_at_factory(),
                )
                effective_as_of_date = _resolve_sheet_refresh_as_of_date(
                    as_of_date,
                    now=self.now_factory(),
                )
                _finish_operator_phase(
                    refresh_diagnostics,
                    resolve_phase,
                    finished_at=self.activated_at_factory(),
                    status="success",
                )
                load_state_phase = _start_operator_phase(
                    "load_registry_state",
                    started_at=self.activated_at_factory(),
                )
                current_state = self.runtime.load_current_state()
                _finish_operator_phase(
                    refresh_diagnostics,
                    load_state_phase,
                    finished_at=self.activated_at_factory(),
                    status="success",
                )
                refresh_diagnostics["as_of_date"] = effective_as_of_date
                refresh_diagnostics["bundle_version"] = current_state.bundle_version
                emit(
                    _format_log_event(
                        "cycle_start",
                        cycle="refresh",
                        route=SHEET_VITRINA_REFRESH_ROUTE,
                        requested_as_of_date=requested_as_of_date,
                        effective_as_of_date=effective_as_of_date,
                        action="build_ready_snapshot_only",
                        execution_mode=execution_mode,
                    )
                )
                emit(
                    _format_log_event(
                        "bundle_selected",
                        cycle="refresh",
                        bundle_version=current_state.bundle_version,
                        activated_at=current_state.activated_at,
                    )
                )
                emit(
                    _format_log_event(
                        "refresh_build_start",
                        cycle="refresh",
                        route=SHEET_VITRINA_REFRESH_ROUTE,
                        step="server_build_plan",
                    )
                )
                build_plan_phase = _start_operator_phase(
                    "build_plan_total",
                    started_at=self.activated_at_factory(),
                )
                expected_ready = self.runtime.prepare_sheet_vitrina_ready_publication(
                    bundle_version=current_state.bundle_version, as_of_date=effective_as_of_date)
                plan = self.sheet_plan_block.build_plan(
                    as_of_date=effective_as_of_date,
                    log=emit,
                    execution_mode=execution_mode,
                )
                return self._publish_sheet_refresh_plan(plan=plan, current_state=current_state,
                    expected_ready=expected_ready, emit=emit, execution_mode=execution_mode,
                    refresh_diagnostics=refresh_diagnostics, build_plan_phase=build_plan_phase,
                    refresh_started_at=refresh_started_at, refresh_started_perf=refresh_started_perf)
            except Exception as exc:
                finished_at = self.activated_at_factory()
                if execution_mode == EXECUTION_MODE_MANUAL_OPERATOR:
                    self.runtime.save_sheet_vitrina_manual_refresh_result(
                        result_payload=_build_refresh_error_payload(
                            requested_as_of_date=as_of_date,
                            finished_at=finished_at,
                            error=str(exc),
                        ),
                        refreshed_at=None,
                    )
                emit(
                    _format_log_event(
                        "cycle_finish",
                        cycle="refresh",
                        status="error",
                        semantic_status="error",
                        semantic_reason=str(exc),
                        route=SHEET_VITRINA_REFRESH_ROUTE,
                    )
                )
                raise

    def _publish_sheet_refresh_plan(self, *, plan, current_state, expected_ready, emit,
            execution_mode, refresh_diagnostics, build_plan_phase, refresh_started_at, refresh_started_perf,
            before_publication=None):
        """Publication-only ordinary tail; collection is owned by the caller."""
        from packages.application.sheet_vitrina_v1_live_plan import bind_local_derive_publication
        current_state, expected_ready = bind_local_derive_publication(
            self.runtime, plan, current_state, expected_ready)
        _finish_operator_phase(
            refresh_diagnostics,
            build_plan_phase,
            finished_at=self.activated_at_factory(),
            status="success",
        )
        refresh_diagnostics = _merge_refresh_diagnostics(
            refresh_diagnostics,
            _refresh_diagnostics_from_plan(plan),
        )
        row_counts = _sheet_row_counts(plan)
        emit(
            _format_log_event(
                "refresh_snapshot_ready",
                cycle="refresh",
                snapshot_id=plan.snapshot_id,
                plan_version=plan.plan_version,
                as_of_date=plan.as_of_date,
                date_columns=",".join(plan.date_columns),
                data_rows=row_counts.get("DATA_VITRINA"),
                status_rows=row_counts.get("STATUS"),
            )
        )
        emit(
            _format_log_event(
                "refresh_runtime_save_start",
                cycle="refresh",
                runtime_store="sheet_vitrina_ready_snapshot",
                snapshot_id=plan.snapshot_id,
            )
        )
        refreshed_at = self.refreshed_at_factory()
        previous_plan, previous_refreshed_at = _load_existing_ready_snapshot_for_preservation(
            self.runtime,
            as_of_date=plan.as_of_date,
        )
        if before_publication is not None:
            before_publication(self.now_factory())
        plan = _with_full_refresh_metadata(
            plan,
            refreshed_at=refreshed_at,
            previous_plan=previous_plan,
            previous_refreshed_at=previous_refreshed_at,
            business_date=current_business_date_iso(self.now_factory()),
            runtime=self.runtime,
        )
        save_snapshot_phase = _start_operator_phase(
            "save_ready_snapshot",
            started_at=self.activated_at_factory(),
        )
        refresh_result = self.runtime.save_sheet_vitrina_ready_snapshot(
            current_state=current_state,
            refreshed_at=refreshed_at,
            plan=plan,
            expected=expected_ready,
            build_inputs=dict(plan.metadata or {}).get("publication_inputs"),
            **({'_before_publication': before_publication} if before_publication is not None else {}),
        )
        active_refresh = active_refresh_summary(refresh_result)
        _finish_operator_phase(
            refresh_diagnostics,
            save_snapshot_phase,
            finished_at=self.activated_at_factory(),
            status="success",
        )
        # The full vitrina refresh is a consumer of the last atomically
        # published functional warehouse/cost version.  External WB fetch,
        # movement replay and legacy WB/own-capital rebuilds are owned only
        # by the bounded hourly/manual functional pipeline.
        refresh_diagnostics["our_wb_cost_recalculate"] = {
            "status": "skipped",
            "reason": "materialized_functional_state_read_only",
            "changed": False,
        }
        promo_gc_phase = _start_operator_phase(
            "promo_artifact_light_gc",
            started_at=self.activated_at_factory(),
        )
        promo_gc_summary = _run_promo_artifact_light_gc_after_refresh(
            runtime_dir=self.runtime.runtime_dir,
            refresh_diagnostics=refresh_diagnostics,
            runner=self.promo_artifact_gc_runner,
            emit=emit,
        )
        _finish_operator_phase(
            refresh_diagnostics,
            promo_gc_phase,
            finished_at=self.activated_at_factory(),
            status=(
                "success"
                if str(promo_gc_summary.get("status") or "") == "success"
                else "warning"
            ),
            note_kind=(
                None
                if str(promo_gc_summary.get("status") or "") == "success"
                else "promo_artifact_gc_warning"
            ),
        )
        refresh_outcome = _build_refresh_result_payload(refresh_result)
        save_operator_phase = _start_operator_phase(
            "save_operator_state",
            started_at=self.activated_at_factory(),
        )
        if execution_mode == EXECUTION_MODE_MANUAL_OPERATOR:
            self.runtime.save_sheet_vitrina_manual_refresh_result(
                result_payload=refresh_outcome,
                refreshed_at=refresh_result.refreshed_at,
            )
            _finish_operator_phase(
                refresh_diagnostics,
                save_operator_phase,
                finished_at=self.activated_at_factory(),
                status="success",
            )
        else:
            _finish_operator_phase(
                refresh_diagnostics,
                save_operator_phase,
                finished_at=self.activated_at_factory(),
                status="skipped",
                note_kind="non_manual_execution_mode",
            )
        job_finalize_phase = _start_operator_phase(
            "job_finalize",
            started_at=self.activated_at_factory(),
        )
        payload = asdict(refresh_result)
        updated_cells = _updated_cells_for_plan(plan)
        payload["technical_status"] = payload["status"]
        payload["status_label"] = payload["semantic_label"]
        payload["status_reason"] = payload["semantic_reason"]
        payload["updated_cells"] = updated_cells
        payload["updated_cell_count"] = _count_updated_cells_by_status(updated_cells, "updated")
        payload["latest_confirmed_cell_count"] = _count_updated_cells_by_status(
            updated_cells,
            "latest_confirmed",
        )
        _finish_operator_phase(
            refresh_diagnostics,
            job_finalize_phase,
            finished_at=self.activated_at_factory(),
            status="success",
        )
        _complete_refresh_diagnostics(
            refresh_diagnostics,
            job_id=SHEET_OPERATOR_JOB_ID.get(),
            execution_mode=execution_mode,
            as_of_date=refresh_result.as_of_date,
            bundle_version=refresh_result.bundle_version,
            started_at=refresh_started_at,
            finished_at=self.activated_at_factory(),
            duration_ms=max(0, int(round((time.perf_counter() - refresh_started_perf) * 1000))),
            semantic_status=active_refresh["status"],
            technical_status=refresh_result.status,
        )
        # Finalization owns diagnostics, never the earlier business plan.
        self.runtime.finalize_sheet_vitrina_publication(
            operation_id=refresh_result.publication_operation_id,
            attempt_id=refresh_result.publication_attempt_id, diagnostics=refresh_diagnostics)
        payload.update(asdict(refresh_result))
        _apply_active_refresh_semantics(payload, refresh_result)
        payload["updated_cells"] = updated_cells
        payload["updated_cell_count"] = _count_updated_cells_by_status(updated_cells, "updated")
        payload["latest_confirmed_cell_count"] = _count_updated_cells_by_status(
            updated_cells,
            "latest_confirmed",
        )
        payload["refresh_diagnostics"] = refresh_diagnostics
        payload["server_context"] = self.build_sheet_server_context()
        payload["manual_context"] = self.build_sheet_manual_context()
        payload["load_context"] = self.build_sheet_load_context()
        emit(
            _format_log_event(
                "refresh_runtime_save_finish",
                cycle="refresh",
                snapshot_id=refresh_result.snapshot_id,
                refreshed_at=refresh_result.refreshed_at,
                data_rows=refresh_result.sheet_row_counts.get("DATA_VITRINA"),
                status_rows=refresh_result.sheet_row_counts.get("STATUS"),
                semantic_status=active_refresh["status"],
                semantic_reason=active_refresh["reason"],
                updated_cells=payload["updated_cell_count"],
                latest_confirmed_cells=payload["latest_confirmed_cell_count"],
                duration_ms=refresh_diagnostics.get("duration_ms"),
            )
        )
        emit(
            _format_log_event(
                "cycle_finish",
                cycle="refresh",
                status="success",
                semantic_status=active_refresh["status"],
                semantic_reason=active_refresh["reason"],
                route=SHEET_VITRINA_REFRESH_ROUTE,
                snapshot_id=refresh_result.snapshot_id,
            )
        )
        return payload

    def _run_our_wb_cost_post_refresh_recalculate(
        self,
        *,
        emit: OperatorLogEmitter,
        refresh_diagnostics: dict[str, Any],
    ) -> dict[str, Any]:
        emit(_format_log_event("our_wb_cost_recalculate_start", cycle="refresh", stage="post_ready_snapshot"))
        phase = _start_operator_phase(
            "our_wb_cost_post_refresh_recalculate",
            started_at=self.activated_at_factory(),
        )
        result = self.our_wb_cost_block.rebuild_all()
        payload = {
            "supplier_layers_materialized": int(getattr(result, "supplier_layers_materialized", 0) or 0),
            "wb_supply_layers_materialized": int(getattr(result, "wb_supply_layers_materialized", 0) or 0),
            "opening_rows_materialized": int(getattr(result, "opening_rows_materialized", 0) or 0),
            "daily_state_rows_materialized": int(getattr(result, "daily_state_rows_materialized", 0) or 0),
        }
        own_result = self.own_product_capital_block.recalculate()
        payload["own_product_capital"] = asdict(own_result)
        payload["own_product_capital_daily_rows_changed"] = int(
            getattr(own_result, "daily_rows_changed", 0) or 0
        )
        changed = any(
            value > 0
            for key, value in payload.items()
            if key != "own_product_capital" and isinstance(value, (int, float))
        )
        payload["changed"] = changed
        payload["wb_finance_cost_recalculation"] = (
            self.wb_finance_weekly_block.recalculate_stale_cost_weeks()
        )
        _finish_operator_phase(
            refresh_diagnostics,
            phase,
            finished_at=self.activated_at_factory(),
            status="success",
        )
        emit(_format_log_event("our_wb_cost_recalculate_finish", cycle="refresh", **payload))
        return payload

    def _run_sheet_health_recovery(
        self,
        *,
        source_group_id: str,
        selected_as_of_date: str,
        target_snapshot_as_of_date: str,
        recovery_context: Mapping[str, Any],
        log: OperatorLogEmitter | None,
    ) -> dict[str, Any]:
        result = self._run_sheet_source_group_refresh(
            source_group_id=source_group_id,
            selected_as_of_date=selected_as_of_date,
            target_snapshot_as_of_date=target_snapshot_as_of_date,
            log=log,
        )
        evaluation = evaluate_web_vitrina_health(
            runtime=self.runtime,
            now=self.now_factory(),
        )
        observation = persist_web_vitrina_health_evaluation(
            runtime=self.runtime,
            evaluation=evaluation,
            phase="recovery",
            observed_at=self.activated_at_factory(),
        )
        return {
            **result,
            "health_recovery": {
                "source_group_id": source_group_id,
                "target_date": selected_as_of_date,
                "action_fingerprint": str(recovery_context.get("action_fingerprint") or ""),
                "observation_id": str(observation.get("observation_id") or ""),
                "observation_status": str(observation.get("status") or ""),
                "semantic_yesterday_state": str(
                    (evaluation.get("signals") or {}).get("yesterday_closed", {}).get("state")
                    or ""
                ),
            },
        }

    @_heavy_http_method
    def _run_sheet_source_group_refresh(
        self,
        *,
        source_group_id: str,
        selected_as_of_date: str,
        target_snapshot_as_of_date: str,
        log: OperatorLogEmitter | None,
    ) -> dict[str, Any]:
        emit = log or _noop_log
        source_group = _source_group_config(source_group_id)
        active_source_keys = _active_web_vitrina_source_keys()
        source_keys = [
            source_key
            for source_key in source_group["source_keys"]
            if source_key in active_source_keys
        ]
        group_label = str(source_group["label_ru"])
        if not source_keys:
            raise ValueError(
                f"source group {source_group_id!r} has no active web-vitrina sources"
            )
        stage = "start"
        started_at = self.activated_at_factory()
        emit(
            _format_log_event(
                "group_refresh_start",
                source_group_id=source_group_id,
                source_group_label=group_label,
                as_of_date=selected_as_of_date,
                target_snapshot_as_of_date=target_snapshot_as_of_date,
                initiator="operator_ui",
                route=SHEET_VITRINA_GROUP_REFRESH_ROUTE,
                endpoints=",".join(source_keys),
            )
        )
        with self._sheet_cycle_lock:
            try:
                session_preflight: dict[str, Any] | None = None
                if source_group_id == "seller_portal_bot":
                    stage = "session_preflight"
                    emit(
                        _format_log_event(
                            "group_refresh_session_preflight_start",
                            stage=stage,
                            source_group_id=source_group_id,
                            source_group_label=group_label,
                            as_of_date=selected_as_of_date,
                            target_snapshot_as_of_date=target_snapshot_as_of_date,
                        )
                    )
                    session_preflight = self.handle_seller_portal_session_check_request(
                        launcher_download_path=SHEET_VITRINA_SELLER_RECOVERY_LAUNCHER_ROUTE,
                    )
                    session_status = str(session_preflight.get("status") or "").strip()
                    if session_status != "session_valid_canonical":
                        finished_at = self.activated_at_factory()
                        payload = _build_group_refresh_session_action_required_payload(
                            source_group_id=source_group_id,
                            source_group_label=group_label,
                            selected_as_of_date=selected_as_of_date,
                            target_snapshot_as_of_date=target_snapshot_as_of_date,
                            source_keys=source_keys,
                            started_at=started_at,
                            finished_at=finished_at,
                            session_preflight=session_preflight,
                        )
                        emit(
                            _format_log_event(
                                "group_refresh_session_preflight_finish",
                                stage=stage,
                                status="action_required",
                                source_group_id=source_group_id,
                                session_status=session_status,
                                reason=str(payload.get("semantic_reason") or ""),
                            )
                        )
                        emit(
                            _format_log_event(
                                "group_refresh_finish",
                                status="action_required",
                                failed_stage=stage,
                                source_group_id=source_group_id,
                                as_of_date=selected_as_of_date,
                                target_snapshot_as_of_date=target_snapshot_as_of_date,
                                session_status=session_status,
                                reason=str(payload.get("semantic_reason") or ""),
                                duration_seconds=_duration_seconds(started_at, finished_at),
                            )
                        )
                        return payload
                    emit(
                        _format_log_event(
                            "group_refresh_session_preflight_finish",
                            stage=stage,
                            status="success",
                            source_group_id=source_group_id,
                            session_status=session_status,
                        )
                    )

                current_state = self.runtime.load_current_state()
                metric_catalog = extend_metrics_with_sku_action_metrics(
                    extend_metrics_with_weighted_seller_price(
                        extend_metrics_with_own_product_capital_metrics(
                            extend_metrics_with_our_wb_cost_metrics(
                                extend_metrics_with_onec_stock_metrics(current_state.metrics_v2)
                            )
                        )
                    )
                )
                metric_keys = _metric_keys_for_source_keys(
                    extend_metrics_with_card_rating(extend_metrics_with_authenticated_buyer(metric_catalog)),
                    source_keys=source_keys,
                    column_date=selected_as_of_date,
                )
                if not metric_keys:
                    raise ValueError(f"source group {source_group_id!r} has no enabled web-vitrina metrics")
                stage = "source_fetch"
                emit(
                    _format_log_event(
                        "group_refresh_stage_start",
                        stage=stage,
                        source_group_id=source_group_id,
                        as_of_date=selected_as_of_date,
                        target_snapshot_as_of_date=target_snapshot_as_of_date,
                        source_keys=",".join(source_keys),
                        metric_keys=",".join(metric_keys),
                    )
                )
                expected_ready = self.runtime.prepare_sheet_vitrina_ready_publication(
                    bundle_version=current_state.bundle_version, as_of_date=target_snapshot_as_of_date)
                partial_plan = self.sheet_plan_block.build_plan(
                    as_of_date=target_snapshot_as_of_date,
                    log=emit,
                    execution_mode=EXECUTION_MODE_MANUAL_OPERATOR,
                    source_keys=source_keys,
                    metric_keys=metric_keys,
                )
                from packages.application.sheet_vitrina_v1_live_plan import bind_local_derive_publication
                current_state, expected_ready = bind_local_derive_publication(
                    self.runtime, partial_plan, current_state, expected_ready)
                emit(
                    _format_log_event(
                        "group_refresh_stage_finish",
                        stage=stage,
                        status="success",
                        snapshot_id=partial_plan.snapshot_id,
                        as_of_date=selected_as_of_date,
                        target_snapshot_as_of_date=target_snapshot_as_of_date,
                        partial_rows=_data_sheet_row_count(partial_plan),
                    )
                )

                stage = "prepare_materialize"
                emit(
                    _format_log_event(
                        "group_refresh_stage_start",
                        stage=stage,
                        source_group_id=source_group_id,
                        as_of_date=selected_as_of_date,
                        target_snapshot_as_of_date=target_snapshot_as_of_date,
                    )
                )
                current_bundle_dates = set(
                    self.runtime.list_sheet_vitrina_ready_snapshot_dates(
                        date_from=target_snapshot_as_of_date,
                        date_to=target_snapshot_as_of_date,
                    )
                )
                if target_snapshot_as_of_date in current_bundle_dates:
                    previous_plan = self.runtime.load_sheet_vitrina_ready_snapshot(
                        as_of_date=target_snapshot_as_of_date
                    )
                    previous_status = self.runtime.load_sheet_vitrina_refresh_status(
                        as_of_date=target_snapshot_as_of_date
                    )
                elif source_group_id == OWN_PRODUCT_CAPITAL_SOURCE_GROUP_ID:
                    previous_plan = self.runtime.load_sheet_vitrina_ready_snapshot_any_bundle(
                        as_of_date=target_snapshot_as_of_date
                    )
                    previous_status = self.runtime.load_sheet_vitrina_refresh_status_any_bundle(
                        as_of_date=target_snapshot_as_of_date
                    )
                else:
                    raise ValueError(
                        "sheet_vitrina_v1 ready snapshot missing in current bundle: "
                        f"as_of_date={target_snapshot_as_of_date}"
                    )
                refreshed_at = self.refreshed_at_factory()
                merged_plan, merge_summary = _merge_source_group_ready_snapshot(
                    previous_plan=previous_plan,
                    partial_plan=partial_plan,
                    source_group_id=source_group_id,
                    source_keys=source_keys,
                    metric_keys=metric_keys,
                    refreshed_at=refreshed_at,
                    previous_refreshed_at=previous_status.refreshed_at,
                    selected_as_of_date=selected_as_of_date,
                    business_date=current_business_date_iso(self.now_factory()),
                )
                emit(
                    _format_log_event(
                        "group_refresh_stage_finish",
                        stage=stage,
                        status="success",
                        as_of_date=selected_as_of_date,
                        target_snapshot_as_of_date=target_snapshot_as_of_date,
                        rows_updated=merge_summary["rows_updated"],
                        rows_preserved=merge_summary["rows_preserved"],
                        status_rows_updated=merge_summary["status_rows_updated"],
                        updated_cells=merge_summary["updated_cell_count"],
                        latest_confirmed_cells=merge_summary["latest_confirmed_cell_count"],
                    )
                )

                stage = "load_group_to_vitrina"
                emit(
                    _format_log_event(
                        "group_refresh_stage_start",
                        stage=stage,
                        source_group_id=source_group_id,
                        as_of_date=selected_as_of_date,
                        target_snapshot_as_of_date=target_snapshot_as_of_date,
                    )
                )
                refresh_result = self.runtime.save_sheet_vitrina_ready_snapshot(
                    current_state=current_state,
                    refreshed_at=refreshed_at,
                    plan=merged_plan,
                    expected=expected_ready,
                    build_inputs=dict(partial_plan.metadata or {}).get("publication_inputs"),
                )
                refresh_outcome = _build_refresh_result_payload(refresh_result)
                self.runtime.save_sheet_vitrina_manual_refresh_result(
                    result_payload=refresh_outcome,
                    refreshed_at=refresh_result.refreshed_at,
                )
                emit(
                    _format_log_event(
                        "group_refresh_stage_finish",
                        stage=stage,
                        status="success",
                        snapshot_id=merged_plan.snapshot_id,
                        as_of_date=selected_as_of_date,
                        target_snapshot_as_of_date=target_snapshot_as_of_date,
                        rows_updated=merge_summary["rows_updated"],
                        rows_preserved=merge_summary["rows_preserved"],
                        updated_cells=merge_summary["updated_cell_count"],
                        latest_confirmed_cells=merge_summary["latest_confirmed_cell_count"],
                        untouched_groups=",".join(
                            group_id
                            for group_id in WEB_VITRINA_SOURCE_GROUP_ORDER
                            if group_id != source_group_id
                        ),
                    )
                )
                finished_at = self.activated_at_factory()
                duration_seconds = _duration_seconds(started_at, finished_at)
                payload = asdict(refresh_result)
                snapshot_semantic = {
                    "status": str(payload.get("semantic_status") or ""),
                    "label": str(payload.get("semantic_label") or ""),
                    "tone": str(payload.get("semantic_tone") or ""),
                    "reason": str(payload.get("semantic_reason") or ""),
                }
                group_semantic = _source_group_refresh_semantic_payload(merge_summary)
                payload.update(
                    {
                        "operation": "refresh_group",
                        "source_group_id": source_group_id,
                        "source_group_label": group_label,
                        "selected_as_of_date": selected_as_of_date,
                        "target_snapshot_as_of_date": target_snapshot_as_of_date,
                        "source_keys": source_keys,
                        "metric_keys": metric_keys,
                        "session_preflight": session_preflight or {},
                        "started_at": started_at,
                        "finished_at": finished_at,
                        "duration_seconds": duration_seconds,
                        "merge_summary": merge_summary,
                        "updated_cells": merge_summary["updated_cells"],
                        "updated_cell_count": merge_summary["updated_cell_count"],
                        "latest_confirmed_cell_count": merge_summary["latest_confirmed_cell_count"],
                        "technical_status": payload["status"],
                        "semantic_status": group_semantic["semantic_status"],
                        "semantic_label": group_semantic["semantic_label"],
                        "semantic_tone": group_semantic["semantic_tone"],
                        "semantic_reason": group_semantic["semantic_reason"],
                        "status_label": group_semantic["semantic_label"],
                        "status_reason": group_semantic["semantic_reason"],
                        "snapshot_semantic_status": snapshot_semantic["status"],
                        "snapshot_semantic_label": snapshot_semantic["label"],
                        "snapshot_semantic_tone": snapshot_semantic["tone"],
                        "snapshot_semantic_reason": snapshot_semantic["reason"],
                        "server_context": self.build_sheet_server_context(),
                        "manual_context": self.build_sheet_manual_context(),
                        "load_context": self.build_sheet_load_context(),
                    }
                )
                emit(
                    _format_log_event(
                        "group_refresh_finish",
                        status="success",
                        source_group_id=source_group_id,
                        as_of_date=selected_as_of_date,
                        target_snapshot_as_of_date=target_snapshot_as_of_date,
                        duration_seconds=duration_seconds,
                        rows_updated=merge_summary["rows_updated"],
                        rows_preserved=merge_summary["rows_preserved"],
                        updated_cells=merge_summary["updated_cell_count"],
                        latest_confirmed_cells=merge_summary["latest_confirmed_cell_count"],
                    )
                )
                return payload
            except Exception as exc:
                finished_at = self.activated_at_factory()
                error_payload = _build_group_refresh_error_payload(
                    source_group_id=source_group_id,
                    source_group_label=group_label,
                    selected_as_of_date=selected_as_of_date,
                    target_snapshot_as_of_date=target_snapshot_as_of_date,
                    source_keys=source_keys,
                    failed_stage=stage,
                    error=str(exc),
                    started_at=started_at,
                    finished_at=finished_at,
                )
                emit(
                    _format_log_event(
                        "group_refresh_finish",
                        status="failed",
                        failed_stage=stage,
                        source_group_id=source_group_id,
                        as_of_date=selected_as_of_date,
                        target_snapshot_as_of_date=target_snapshot_as_of_date,
                        reason=str(exc),
                        duration_seconds=_duration_seconds(started_at, finished_at),
                    )
                )
                raise SheetVitrinaV1OperatorJobError(
                    f"failed at {stage}: {exc}",
                    result_payload=error_payload,
                ) from exc

    def _run_seller_portal_session_check(
        self,
        *,
        launcher_download_path: str,
        log: OperatorLogEmitter | None,
    ) -> dict[str, Any]:
        emit = log or _noop_log
        started_at = self.activated_at_factory()
        emit(_format_log_event("seller_session_check_start", initiator="operator_ui"))
        try:
            payload = self.handle_seller_portal_session_check_request(
                launcher_download_path=launcher_download_path,
            )
            finished_at = self.activated_at_factory()
            status = str(payload.get("status") or "")
            tone = str(payload.get("status_tone") or "")
            ok = tone == "success" or status == "session_valid_canonical"
            emit(
                _format_log_event(
                    "seller_session_check_finish",
                    result="success" if ok else "failed",
                    status=status,
                    reason=str(payload.get("summary") or payload.get("message") or ""),
                    checked_at=finished_at,
                    duration_seconds=_duration_seconds(started_at, finished_at),
                )
            )
            result = dict(payload)
            result.update(
                {
                    "operation": "session_check",
                    "checked_at": finished_at,
                    "status": "success" if ok else "failed",
                    "session_status": status,
                    "session_ok": ok,
                    "semantic_status": "success" if ok else "error",
                    "semantic_label": "Успешно" if ok else "Ошибка",
                    "semantic_tone": "success" if ok else "error",
                    "semantic_reason": str(payload.get("summary") or payload.get("message") or ""),
                }
            )
            return result
        except Exception as exc:
            finished_at = self.activated_at_factory()
            emit(
                _format_log_event(
                    "seller_session_check_finish",
                    result="failed",
                    reason=str(exc),
                    checked_at=finished_at,
                    duration_seconds=_duration_seconds(started_at, finished_at),
                )
            )
            raise

    def _run_seller_portal_recovery_start(
        self,
        *,
        launcher_download_path: str,
        replace_existing: bool,
        log: OperatorLogEmitter | None,
    ) -> dict[str, Any]:
        emit = log or _noop_log
        started_at = self.activated_at_factory()
        emit(
            _format_log_event(
                "seller_recovery_start",
                initiator="operator_ui",
                route=SHEET_VITRINA_SELLER_RECOVERY_START_ROUTE,
                replace=str(bool(replace_existing)).lower(),
            )
        )
        try:
            payload = self.handle_seller_portal_recovery_start_request(
                launcher_download_path=launcher_download_path,
                replace=replace_existing,
            )
            finished_at = self.activated_at_factory()
            run_status = str(payload.get("run_status") or payload.get("status") or "").strip()
            operation_result = _seller_portal_recovery_operation_result(run_status)
            semantic_status = _seller_portal_recovery_operation_semantic_status(run_status)
            result = dict(payload)
            result.update(
                {
                    "operation": "session_recovery_start",
                    "operation_result": operation_result,
                    "started_at": started_at,
                    "finished_at": finished_at,
                    "duration_seconds": _duration_seconds(started_at, finished_at),
                    "semantic_status": semantic_status,
                    "semantic_label": str(payload.get("status_label") or "Запрошено"),
                    "semantic_tone": semantic_status,
                    "semantic_reason": str(payload.get("reason") or payload.get("summary") or payload.get("message") or ""),
                }
            )
            emit(
                _format_log_event(
                    "seller_recovery_finish",
                    result=operation_result,
                    run_status=run_status,
                    running=bool(payload.get("running")),
                    launcher_ready=bool(payload.get("launcher_ready") or payload.get("can_download_launcher")),
                    reason=str(payload.get("reason") or payload.get("summary") or payload.get("message") or ""),
                    duration_seconds=result["duration_seconds"],
                )
            )
            return result
        except Exception as exc:
            finished_at = self.activated_at_factory()
            emit(
                _format_log_event(
                    "seller_recovery_finish",
                    result="failed",
                    reason=str(exc),
                    duration_seconds=_duration_seconds(started_at, finished_at),
                )
            )
            raise

    def _run_sheet_load(
        self,
        *,
        as_of_date: str | None,
        log: OperatorLogEmitter | None,
        execution_mode: str = EXECUTION_MODE_MANUAL_OPERATOR,
    ) -> dict[str, Any]:
        del as_of_date, log, execution_mode
        raise LegacyGoogleSheetsContourArchivedError(LEGACY_GOOGLE_SHEETS_ARCHIVE_MESSAGE)

        emit = log or _noop_log
        with self._sheet_cycle_lock:
            previous_load_state = self.runtime.load_sheet_vitrina_load_state()
            plan: SheetVitrinaV1Envelope | None = None
            refresh_status = None
            row_counts: dict[str, int] = {}
            plan_fingerprint: str | None = None
            try:
                current_state = self.runtime.load_current_state()
                emit(
                    _format_log_event(
                        "cycle_start",
                        cycle="load",
                        route=SHEET_VITRINA_LOAD_ROUTE,
                        requested_as_of_date=as_of_date or "latest_bundle_snapshot",
                        action="write_prepared_snapshot_only",
                        execution_mode=execution_mode,
                    )
                )
                emit(
                    _format_log_event(
                        "bundle_selected",
                        cycle="load",
                        bundle_version=current_state.bundle_version,
                        activated_at=current_state.activated_at,
                    )
                )
                emit(
                    _format_log_event(
                        "snapshot_lookup_start",
                        cycle="load",
                        route=SHEET_VITRINA_LOAD_ROUTE,
                        requested_as_of_date=as_of_date or "latest",
                    )
                )
                plan = self.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=as_of_date)
                refresh_status = self.runtime.load_sheet_vitrina_refresh_status(as_of_date=plan.as_of_date)
                row_counts = _sheet_row_counts(plan)
                plan_fingerprint = _plan_fingerprint(plan)
                emit(
                    _format_log_event(
                        "snapshot_lookup_finish",
                        cycle="load",
                        snapshot_id=plan.snapshot_id,
                        plan_version=plan.plan_version,
                        as_of_date=plan.as_of_date,
                        date_columns=",".join(plan.date_columns),
                        refreshed_at=refresh_status.refreshed_at,
                        data_rows=row_counts.get("DATA_VITRINA"),
                        status_rows=row_counts.get("STATUS"),
                        semantic_status=refresh_status.semantic_status,
                        semantic_reason=refresh_status.semantic_reason,
                    )
                )
                _emit_plan_status_sheet_log(plan, emit, cycle="load")
                _emit_plan_metric_sheet_log(plan, emit, cycle="load")
                emit(
                    _format_log_event(
                        "bridge_start",
                        cycle="load",
                        snapshot_id=plan.snapshot_id,
                        bridge_runner=getattr(self.sheet_load_runner, "__name__", self.sheet_load_runner.__class__.__name__),
                    )
                )
                bridge_result = self.sheet_load_runner(plan, emit)
                finished_at = self.activated_at_factory()
                load_outcome = _build_load_result_payload(
                    plan=plan,
                    refresh_status=refresh_status,
                    bridge_result=bridge_result,
                    previous_load_state=previous_load_state,
                    finished_at=finished_at,
                )
                self.runtime.save_sheet_vitrina_load_state(
                    loaded_at=finished_at,
                    snapshot_id=plan.snapshot_id,
                    as_of_date=plan.as_of_date,
                    refreshed_at=refresh_status.refreshed_at,
                    plan_fingerprint=plan_fingerprint,
                    result_payload=load_outcome,
                )
                if execution_mode == EXECUTION_MODE_MANUAL_OPERATOR:
                    self.runtime.save_sheet_vitrina_manual_load_result(
                        result_payload=load_outcome,
                        loaded_at=finished_at,
                    )
                _emit_bridge_result_log(bridge_result, emit, cycle="load")
                emit(
                    _format_log_event(
                        "cycle_finish",
                        cycle="load",
                        status="success",
                        semantic_status=load_outcome.get("semantic_status"),
                        semantic_reason=load_outcome.get("semantic_reason"),
                        route=SHEET_VITRINA_LOAD_ROUTE,
                        snapshot_id=plan.snapshot_id,
                        data_rows=row_counts.get("DATA_VITRINA"),
                        status_rows=row_counts.get("STATUS"),
                    )
                )
                payload = {
                    "status": "success",
                    "technical_status": "success",
                    "status_label": str(load_outcome.get("semantic_label") or ""),
                    "status_reason": str(load_outcome.get("semantic_reason") or ""),
                    "semantic_status": str(load_outcome.get("semantic_status") or "warning"),
                    "semantic_label": str(load_outcome.get("semantic_label") or ""),
                    "semantic_tone": str(load_outcome.get("semantic_tone") or "warning"),
                    "semantic_reason": str(load_outcome.get("semantic_reason") or ""),
                    "operation": "load",
                    "bundle_version": current_state.bundle_version,
                    "activated_at": current_state.activated_at,
                    "refreshed_at": refresh_status.refreshed_at,
                    "as_of_date": plan.as_of_date,
                    "date_columns": plan.date_columns,
                    "temporal_slots": [asdict(item) for item in plan.temporal_slots],
                    "snapshot_id": plan.snapshot_id,
                    "plan_version": plan.plan_version,
                    "sheet_row_counts": row_counts,
                    "bridge_result": bridge_result,
                    "load_result": load_outcome,
                }
                payload["server_context"] = self.build_sheet_server_context()
                payload["manual_context"] = self.build_sheet_manual_context()
                payload["load_context"] = self.build_sheet_load_context()
                return payload
            except Exception as exc:
                finished_at = self.activated_at_factory()
                load_error = _build_load_error_payload(
                    requested_as_of_date=as_of_date,
                    plan=plan,
                    refresh_status=refresh_status,
                    finished_at=finished_at,
                    error=str(exc),
                )
                self.runtime.save_sheet_vitrina_load_state(
                    loaded_at=finished_at,
                    snapshot_id=plan.snapshot_id if plan is not None else None,
                    as_of_date=(plan.as_of_date if plan is not None else as_of_date),
                    refreshed_at=(refresh_status.refreshed_at if refresh_status is not None else None),
                    plan_fingerprint=plan_fingerprint,
                    result_payload=load_error,
                )
                if execution_mode == EXECUTION_MODE_MANUAL_OPERATOR:
                    self.runtime.save_sheet_vitrina_manual_load_result(
                        result_payload=load_error,
                        loaded_at=None,
                    )
                emit(
                    _format_log_event(
                        "cycle_finish",
                        cycle="load",
                        status="error",
                        semantic_status="error",
                        semantic_reason=str(exc),
                        route=SHEET_VITRINA_LOAD_ROUTE,
                        snapshot_id=plan.snapshot_id if plan is not None else None,
                    )
                )
                raise

    def build_sheet_server_context(self) -> dict[str, Any]:
        now = self.now_factory()
        business_now = to_business_datetime(now).replace(microsecond=0).isoformat()
        auto_update_state = self.runtime.load_sheet_vitrina_auto_update_state()
        auto_result = _format_operator_result_payload(auto_update_state.last_run_result) or {}
        auto_result = _sanitize_auto_result_payload(auto_result)
        auto_context = {
            "last_auto_run_status": auto_update_state.last_run_status or "never",
            "last_auto_run_technical_status": str(auto_result.get("technical_status") or auto_update_state.last_run_status or "never"),
            "last_auto_run_time": _format_optional_business_timestamp(auto_update_state.last_run_started_at),
            "last_auto_run_finished_at": _format_optional_business_timestamp(auto_update_state.last_run_finished_at),
            "last_successful_auto_update_at": _format_optional_business_timestamp(
                auto_update_state.last_successful_auto_update_at
            ),
            "last_auto_run_error": _sanitize_auto_update_reason(auto_update_state.last_run_error or ""),
            "last_auto_run_status_reason": (
                str(auto_result.get("semantic_reason") or "")
                if auto_result
                else _sanitize_auto_update_reason(auto_update_state.last_run_error or "")
            ),
        }
        from packages.application.business_data_schedule_profile import project_settings
        auto_schedules_payload = project_settings(self.runtime.runtime_dir,
            self.sheet_auto_refresh_schedules_block.build_payload(auto_context=auto_context))
        auto_schedule_policy = (
            dict(auto_schedules_payload.get("effective_schedule_policy") or auto_schedules_payload.get("schedule_policy") or {})
            if isinstance(auto_schedules_payload.get("schedule_policy"), Mapping)
            else {}
        )
        schedule_rows = [
            _sanitize_auto_schedule_row(dict(item))
            for item in auto_schedules_payload.get("effective_schedules") or auto_schedules_payload.get("schedules", [])
            if isinstance(item, Mapping)
        ]
        enabled_times = [
            str(item.get("local_time_hhmm") or "")
            for item in schedule_rows
            if bool(item.get("enabled", True)) and str(item.get("local_time_hhmm") or "")
        ]
        business_times = ", ".join(enabled_times) or "disabled"
        last_auto_run_status = str(auto_schedules_payload.get("last_auto_run_status") or auto_update_state.last_run_status or "never")
        last_auto_run_technical_status = str(
            auto_schedules_payload.get("last_auto_run_technical_status")
            or auto_result.get("technical_status")
            or last_auto_run_status
        )
        return {
            "business_timezone": CANONICAL_BUSINESS_TIMEZONE_NAME,
            "business_now": business_now,
            "default_as_of_date": default_business_as_of_date(now),
            "today_current_date": current_business_date_iso(now),
            "daily_refresh_business_time": f"{business_times} {CANONICAL_BUSINESS_TIMEZONE_NAME}",
            "daily_refresh_systemd_time": "every 3 hours, 24/7 Asia/Yekaterinburg" if auto_schedules_payload.get("profile") else "every 10 minutes UTC due-check",
            "daily_refresh_systemd_oncalendar": auto_schedules_payload.get("systemd_oncalendar") or SHEET_AUTO_REFRESH_TICK_ONCALENDAR,
            "daily_auto_action": SHEET_VITRINA_DAILY_AUTO_ACTION,
            "daily_auto_description": (
                f"Runtime-managed schedules ({business_times} {CANONICAL_BUSINESS_TIMEZONE_NAME}) "
                f"trigger {SHEET_VITRINA_DAILY_AUTO_ACTION}."
            ),
            "daily_auto_trigger_name": auto_schedules_payload.get("systemd_timer_name") or SHEET_VITRINA_DAILY_TIMER_NAME,
            "daily_auto_trigger_description": SHEET_VITRINA_DAILY_TRIGGER_DESCRIPTION,
            "daily_auto_schedule_mode": SHEET_AUTO_REFRESH_SCHEDULE_MODE,
            "daily_auto_schedule_mode_type": str(auto_schedules_payload.get("schedule_mode_type") or auto_schedule_policy.get("mode") or "manual"),
            "daily_auto_schedule_source": SHEET_AUTO_REFRESH_SCHEDULE_SOURCE,
            "daily_auto_schedule_policy": auto_schedule_policy,
            "daily_auto_interval_options": auto_schedules_payload.get("interval_options") or [],
            "daily_auto_interval_preview_slots": auto_schedules_payload.get("interval_preview_slots") or [],
            "daily_auto_schedules": schedule_rows,
            "daily_auto_schedule_editable": not auto_schedules_payload.get("schedule_editing_managed_by_cycle", False),
            "daily_auto_schedule_blocker": auto_schedules_payload.get("message", "") if auto_schedules_payload.get("profile") else "",
            "next_auto_run_at": str(auto_schedules_payload.get("next_auto_run_at") or ""),
            "auto_schedule_timezone": CANONICAL_BUSINESS_TIMEZONE_NAME,
            "auto_schedule_source": SHEET_AUTO_REFRESH_SCHEDULE_SOURCE,
            "retry_runner_description": SHEET_VITRINA_RETRY_RUNNER_DESCRIPTION,
            "last_auto_run_status": last_auto_run_status,
            "last_auto_run_technical_status": last_auto_run_technical_status,
            "last_auto_run_status_label": (
                str(auto_schedules_payload.get("last_auto_run_status_label") or "")
                or (str(auto_result.get("semantic_label") or "") if auto_result else "")
                or _auto_update_status_label(last_auto_run_status)
            ),
            "last_auto_run_status_reason": (
                _sanitize_auto_update_reason(str(auto_schedules_payload.get("last_auto_run_status_reason") or ""))
                or (str(auto_result.get("semantic_reason") or "") if auto_result else "")
                or _sanitize_auto_update_reason(auto_update_state.last_run_error or "")
            ),
            "last_auto_run_technical_status_label": _auto_update_status_label(last_auto_run_technical_status),
            "last_auto_run_time": str(auto_schedules_payload.get("last_auto_run_time") or ""),
            "last_auto_run_at": str(auto_schedules_payload.get("last_auto_run_at") or ""),
            "last_auto_run_finished_at": str(auto_schedules_payload.get("last_auto_run_finished_at") or ""),
            "last_successful_auto_update_at": str(auto_schedules_payload.get("last_successful_auto_update_at") or ""),
            "last_auto_success_at": str(auto_schedules_payload.get("last_auto_success_at") or ""),
            "last_auto_error_at": str(auto_schedules_payload.get("last_auto_error_at") or ""),
            "last_auto_error_summary": _sanitize_auto_update_reason(str(auto_schedules_payload.get("last_auto_error_summary") or "")),
            "last_auto_job_id": str(auto_schedules_payload.get("last_auto_job_id") or ""),
            "last_auto_run_error": _sanitize_auto_update_reason(str(auto_schedules_payload.get("last_auto_run_error") or "")),
            "last_auto_run_result": auto_result,
        }

    def build_sheet_manual_context(self) -> dict[str, Any]:
        manual_state = self.runtime.load_sheet_vitrina_manual_operator_state()
        return {
            "last_successful_manual_refresh_at": _format_optional_business_timestamp(
                manual_state.last_successful_manual_refresh_at
            ),
            "last_successful_manual_load_at": _format_optional_business_timestamp(
                manual_state.last_successful_manual_load_at
            ),
            "last_manual_refresh_result": _format_operator_result_payload(
                manual_state.last_manual_refresh_result
            ),
            "last_manual_load_result": _format_operator_result_payload(
                manual_state.last_manual_load_result
            ),
        }

    def build_sheet_load_context(self) -> dict[str, Any]:
        load_state = self.runtime.load_sheet_vitrina_load_state()
        return {
            "last_finished_at": _format_optional_business_timestamp(load_state.loaded_at),
            "last_snapshot_id": load_state.snapshot_id or "",
            "last_as_of_date": load_state.as_of_date or "",
            "last_refreshed_at": load_state.refreshed_at or "",
            "last_result": _format_operator_result_payload(load_state.result),
            "legacy_google_sheets_contour": legacy_google_sheets_archive_context(),
        }

    def build_sheet_operator_ui_context(self) -> dict[str, Any]:
        try:
            current_state = self.runtime.load_current_state()
        except (ValueError, sqlite3.Error):
            active_skus: list[dict[str, Any]] = []
        else:
            active_skus = list_active_sku_options(current_state.config_v2)
        return {
            "current_business_date": current_business_date_iso(self.now_factory()),
            "stock_report_active_skus": active_skus,
            "stock_report_active_sku_count": len(active_skus),
            "stock_report_active_sku_source": "current_registry_config_v2",
        }


def _factual_correction_execution_readback(operator_jobs, correction):
    execution = operator_jobs.factual_correction_execution(str(correction["correction_id"]))
    response = {
        "contract_name": "sheet_vitrina_v1_supplier_factual_date_correction_accepted",
        "status": "accepted" if execution["worker_present"] else "needs_review",
        "correction": correction, "job": execution["job"],
    }
    if not execution["worker_present"]:
        # Durable queued/running alone never proves a worker or permits resend.
        response.update(requires_review=True, reason="worker_execution_unproven")
    return response


def _supplier_safe_factual_correction_projection(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    return {
        "active": bool(raw.get("active")),
        "status": str(raw.get("status") or ""),
        "progress_text": str(raw.get("progress_text") or "")[:500],
        "error_message": str(raw.get("error_message") or "")[:500],
    }


def _supplier_safe_factual_correction_accepted_projection(
    raw: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "contract_name": "sheet_vitrina_v1_supplier_factual_date_correction_supplier_safe_v1",
        "status": str(raw.get("status") or "accepted"),
        "correction": _supplier_safe_factual_correction_projection(raw.get("correction")),
        **({"requires_review": True, "reason": "worker_execution_unproven"}
           if raw.get("reason") == "worker_execution_unproven" else {}),
    }


def _build_seller_portal_recovery_payload(
    raw_payload: Mapping[str, Any] | None,
    *,
    config: Any,
    launcher_download_path: str,
) -> dict[str, Any]:
    raw = dict(raw_payload or {})
    current_probe = raw.get("current_storage_probe")
    current_probe_payload = dict(current_probe) if isinstance(current_probe, Mapping) else None
    supplier_context = _seller_portal_recovery_supplier_context(raw)
    expected_supplier_id = str(getattr(config, "canonical_supplier_id", "") or "").strip()
    expected_supplier_label = str(getattr(config, "canonical_supplier_label", "") or "").strip()
    canonical_configured = bool(expected_supplier_id)
    organization_confirmed = _seller_portal_recovery_context_matches_expected(
        supplier_context,
        expected_supplier_id=expected_supplier_id,
    )
    session_status = _seller_portal_session_check_status(
        current_probe=current_probe_payload,
        canonical_configured=canonical_configured,
        organization_confirmed=organization_confirmed,
    )
    run_status = _seller_portal_recovery_run_status(raw)
    summary, instruction = _seller_portal_recovery_copy(
        run_status,
        raw=raw,
        current_probe=current_probe_payload,
        canonical_configured=canonical_configured,
        organization_confirmed=organization_confirmed,
        session_status=session_status,
    )
    run_id = str(raw.get("run_id") or "").strip()
    current_run_id = str(raw.get("current_run_id") or "").strip() or run_id
    requested_run_id = str(raw.get("requested_run_id") or "").strip()
    requested_run_mismatch = bool(requested_run_id and current_run_id and requested_run_id != current_run_id)
    run_is_final = run_status in {"completed", "not_needed", "stopped", "timeout", "error"}
    can_download_launcher = bool(run_id) and run_status == "awaiting_login" and not requested_run_mismatch
    final_marker = _seller_portal_recovery_final_marker(run_status) if run_is_final else ""
    probe_reason = _seller_portal_probe_reason(current_probe_payload)
    reason = probe_reason or summary or str(raw.get("message") or "").strip()
    return {
        "status": run_status,
        "status_label": _seller_portal_recovery_status_label(run_status),
        "status_tone": _seller_portal_recovery_status_tone(run_status),
        "run_status": run_status,
        "run_status_label": _seller_portal_recovery_status_label(run_status),
        "run_status_tone": _seller_portal_recovery_status_tone(run_status),
        "summary": summary,
        "instruction": instruction,
        "probe_reason": probe_reason,
        "technical_line": _seller_portal_recovery_technical_line(
            expected_supplier_id=expected_supplier_id,
            expected_supplier_label=expected_supplier_label,
            supplier_context=supplier_context,
            launcher_ready=run_status == "awaiting_login",
        ),
        "raw_status": str(raw.get("status") or "").strip(),
        "running": bool(raw.get("running")),
        "can_start": (not bool(raw.get("running"))) and canonical_configured,
        "can_stop": bool(raw.get("running")) and run_status in {
            "starting",
            "awaiting_login",
            "saving_session",
            "validating_session",
            "checking_canonical_supplier",
            "triggering_refresh",
        },
        "launcher_enabled": can_download_launcher,
        "launcher_ready": can_download_launcher,
        "can_download_launcher": can_download_launcher,
        "can_open_login_window": False,
        "open_login_window_url": "",
        "launcher_url": launcher_download_path if can_download_launcher else "",
        "launcher_download_path": launcher_download_path,
        "reason": reason,
        "updated_at": _format_optional_business_timestamp(str(raw.get("updated_at") or "") or None),
        "started_at": _format_optional_business_timestamp(str(raw.get("started_at") or "") or None),
        "deadline_at": _format_optional_business_timestamp(str(raw.get("deadline_at") or "") or None),
        "finished_at": _format_optional_business_timestamp(str(raw.get("finished_at") or "") or None),
        "run_id": run_id,
        "request_id": str(raw.get("request_id") or ""),
        "current_run_id": current_run_id,
        "requested_run_id": requested_run_id,
        "requested_run_mismatch": requested_run_mismatch,
        "run_is_final": run_is_final,
        "run_final_status": run_status if run_is_final else "",
        "run_final_label": _seller_portal_recovery_final_label(run_status) if run_is_final else "",
        "final_marker": final_marker,
        "organization_confirmed": organization_confirmed if canonical_configured else None,
        "organization_switch_applied": bool(raw.get("organization_switch_applied")),
        "expected_supplier_id": expected_supplier_id,
        "expected_supplier_label": expected_supplier_label,
        "current_supplier_id": str(
            supplier_context.get("current_supplier_id")
            or supplier_context.get("analytics_supplier_id")
            or ""
        ),
        "current_supplier_external_id": str(supplier_context.get("current_supplier_external_id") or ""),
        "current_storage_probe": current_probe_payload,
        "session_status": session_status,
        "session_status_label": _seller_portal_session_check_status_label(session_status),
        "session_status_tone": _seller_portal_session_check_status_tone(session_status),
        "storage_state_path": str(getattr(config, "storage_state_path", "") or ""),
        "message": str(raw.get("message") or "").strip(),
        "run_failure_code": _seller_portal_recovery_failure_code(raw),
    }


def _build_seller_portal_session_check_payload(
    raw_payload: Mapping[str, Any] | None,
    *,
    config: Any,
    launcher_download_path: str,
) -> dict[str, Any]:
    raw = dict(raw_payload or {})
    current_probe = raw.get("current_storage_probe")
    current_probe_payload = dict(current_probe) if isinstance(current_probe, Mapping) else None
    supplier_context = _seller_portal_recovery_supplier_context(raw)
    expected_supplier_id = str(getattr(config, "canonical_supplier_id", "") or "").strip()
    expected_supplier_label = str(getattr(config, "canonical_supplier_label", "") or "").strip()
    canonical_configured = bool(expected_supplier_id)
    organization_confirmed = _seller_portal_recovery_context_matches_expected(
        supplier_context,
        expected_supplier_id=expected_supplier_id,
    )
    status = _seller_portal_session_check_status(
        current_probe=current_probe_payload,
        canonical_configured=canonical_configured,
        organization_confirmed=organization_confirmed,
    )
    summary, instruction = _seller_portal_session_check_copy(
        status,
        canonical_configured=canonical_configured,
    )
    probe_reason = _seller_portal_probe_reason(current_probe_payload)
    reason = probe_reason or summary or str(raw.get("message") or "").strip()
    return {
        "status": status,
        "status_label": _seller_portal_session_check_status_label(status),
        "status_tone": _seller_portal_session_check_status_tone(status),
        "summary": summary,
        "instruction": instruction,
        "probe_reason": probe_reason,
        "technical_line": _seller_portal_recovery_technical_line(
            expected_supplier_id=expected_supplier_id,
            expected_supplier_label=expected_supplier_label,
            supplier_context=supplier_context,
            launcher_ready=False,
        ),
        "raw_status": str(raw.get("status") or "").strip(),
        "running": False,
        "can_start": canonical_configured,
        "can_stop": False,
        "launcher_enabled": False,
        "launcher_ready": False,
        "can_download_launcher": False,
        "can_open_login_window": False,
        "open_login_window_url": "",
        "launcher_url": "",
        "launcher_download_path": launcher_download_path,
        "reason": reason,
        "run_id": "",
        "current_run_id": "",
        "run_status": "idle",
        "run_status_label": _seller_portal_recovery_status_label("idle"),
        "run_status_tone": _seller_portal_recovery_status_tone("idle"),
        "run_is_final": False,
        "run_final_status": "",
        "run_final_label": "",
        "final_marker": "",
        "updated_at": _format_optional_business_timestamp(str(raw.get("updated_at") or "") or None),
        "started_at": "",
        "deadline_at": "",
        "finished_at": "",
        "organization_confirmed": (
            organization_confirmed
            if canonical_configured and current_probe_payload is not None and bool(current_probe_payload.get("ok"))
            else None
        ),
        "organization_switch_applied": False,
        "expected_supplier_id": expected_supplier_id,
        "expected_supplier_label": expected_supplier_label,
        "current_supplier_id": str(
            supplier_context.get("current_supplier_id")
            or supplier_context.get("analytics_supplier_id")
            or ""
        ),
        "current_supplier_external_id": str(supplier_context.get("current_supplier_external_id") or ""),
        "current_storage_probe": current_probe_payload,
        "message": str(raw.get("message") or "").strip(),
        "storage_state_path": str(getattr(config, "storage_state_path", "") or ""),
    }


def _build_group_refresh_session_action_required_payload(
    *,
    source_group_id: str,
    source_group_label: str,
    selected_as_of_date: str,
    target_snapshot_as_of_date: str,
    source_keys: list[str],
    started_at: str,
    finished_at: str,
    session_preflight: Mapping[str, Any],
) -> dict[str, Any]:
    session_status = str(session_preflight.get("status") or "session_probe_error").strip()
    reason = _seller_session_action_required_reason(session_preflight)
    return {
        "operation": "refresh_group",
        "status": "action_required",
        "technical_status": "blocked",
        "semantic_status": "action_required",
        "semantic_label": "Требуется вход Seller",
        "semantic_tone": "error",
        "semantic_reason": reason,
        "status_label": "Требуется вход Seller",
        "status_reason": reason,
        "source_group_id": source_group_id,
        "source_group_label": source_group_label,
        "selected_as_of_date": selected_as_of_date,
        "target_snapshot_as_of_date": target_snapshot_as_of_date,
        "source_keys": list(source_keys),
        "failed_stage": "session_preflight",
        "action_required": True,
        "action": "run_seller_portal_recovery",
        "operator_next_step": "Запустите восстановление Seller Portal, дождитесь валидной сессии и повторите обновление группы.",
        "seller_recovery_start_path": SHEET_VITRINA_SELLER_RECOVERY_START_ROUTE,
        "seller_session_check_path": SHEET_VITRINA_SELLER_SESSION_CHECK_ROUTE,
        "session_status": session_status,
        "session_status_label": str(session_preflight.get("status_label") or ""),
        "session_status_tone": str(session_preflight.get("status_tone") or ""),
        "session_probe_reason": str(
            session_preflight.get("probe_reason")
            or session_preflight.get("summary")
            or session_preflight.get("reason")
            or session_preflight.get("message")
            or ""
        ),
        "session_technical_line": str(session_preflight.get("technical_line") or ""),
        "session_preflight": dict(session_preflight),
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": _duration_seconds(started_at, finished_at),
        "merge_summary": {
            "rows_updated": 0,
            "rows_preserved": 0,
            "status_rows_updated": 0,
            "updated_cells": [],
            "updated_cell_count": 0,
            "latest_confirmed_cell_count": 0,
        },
        "updated_cells": [],
        "updated_cell_count": 0,
        "latest_confirmed_cell_count": 0,
    }


def _build_group_refresh_error_payload(
    *,
    source_group_id: str,
    source_group_label: str,
    selected_as_of_date: str,
    target_snapshot_as_of_date: str,
    source_keys: list[str],
    failed_stage: str,
    error: str,
    started_at: str,
    finished_at: str,
) -> dict[str, Any]:
    session_related = _group_refresh_error_is_session_related(error)
    session_status = _session_status_from_error_text(error) if session_related else ""
    reason = _group_refresh_error_reason(
        error,
        failed_stage=failed_stage,
        session_status=session_status,
    )
    payload = {
        "operation": "refresh_group",
        "status": "error",
        "technical_status": "error",
        "semantic_status": "error",
        "semantic_label": "Ошибка обновления группы",
        "semantic_tone": "error",
        "semantic_reason": reason,
        "status_label": "Ошибка обновления группы",
        "status_reason": reason,
        "source_group_id": source_group_id,
        "source_group_label": source_group_label,
        "selected_as_of_date": selected_as_of_date,
        "target_snapshot_as_of_date": target_snapshot_as_of_date,
        "source_keys": list(source_keys),
        "failed_stage": failed_stage,
        "command_phase_label": failed_stage,
        "error": str(error or ""),
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": _duration_seconds(started_at, finished_at),
        "action_required": session_related,
        "operator_next_step": (
            "Запустите восстановление Seller Portal и повторите обновление группы."
            if session_related
            else "Откройте лог job и проверьте указанный failed_stage."
        ),
        "updated_cells": [],
        "updated_cell_count": 0,
        "latest_confirmed_cell_count": 0,
    }
    if session_related:
        payload.update(
            {
                "session_status": session_status,
                "session_probe_reason": _seller_session_error_reason(error, session_status=session_status),
                "seller_recovery_start_path": SHEET_VITRINA_SELLER_RECOVERY_START_ROUTE,
            }
        )
    return payload


def _seller_session_action_required_reason(session_preflight: Mapping[str, Any]) -> str:
    status = str(session_preflight.get("status") or "").strip()
    summary = str(
        session_preflight.get("probe_reason")
        or session_preflight.get("summary")
        or session_preflight.get("reason")
        or session_preflight.get("message")
        or ""
    ).strip()
    prefix = "Сессия Seller Portal недействительна"
    if status == "session_missing":
        prefix = "Сессия Seller Portal отсутствует"
    elif status == "session_valid_wrong_org":
        prefix = "Сессия Seller Portal открыта не в том кабинете"
    elif status == "session_probe_error":
        prefix = "Ошибка проверки Seller Portal session"
    return f"{prefix}: {summary}" if summary else prefix


def _seller_portal_probe_reason(current_probe: Mapping[str, Any] | None) -> str:
    if not isinstance(current_probe, Mapping):
        return ""
    explicit_reason = str(current_probe.get("reason") or "").strip()
    if explicit_reason:
        return explicit_reason
    if bool(current_probe.get("has_validate_401")):
        return "validate_401"
    final_url = str(current_probe.get("final_url") or "").lower()
    if "seller-auth.wildberries.ru" in final_url:
        return "login_redirect"
    markers = current_probe.get("body_markers")
    if isinstance(markers, Mapping):
        if bool(markers.get("captcha_or_challenge")):
            return "security_challenge"
        if bool(markers.get("access_denied")):
            return "access_denied"
        if bool(markers.get("login_page")):
            return "login_page"
    return ""


def _group_refresh_error_reason(error: str, *, failed_stage: str, session_status: str) -> str:
    normalized_error = str(error or "").strip()
    if session_status:
        return (
            f"failed_stage={failed_stage}; "
            f"{_seller_session_error_reason(normalized_error, session_status=session_status)}"
        )
    return f"failed_stage={failed_stage}; {normalized_error}" if normalized_error else f"failed_stage={failed_stage}"


def _group_refresh_error_is_session_related(error: str) -> bool:
    lowered = str(error or "").lower()
    return any(
        marker in lowered
        for marker in (
            "seller_portal_session_invalid",
            "seller_portal_session_missing",
            "seller_portal_wrong_supplier",
            "seller_portal_session_probe_failed",
            "manual_relogin_required=login_and_save_state",
        )
    )


def _session_status_from_error_text(error: str) -> str:
    lowered = str(error or "").lower()
    if "seller_portal_session_missing" in lowered:
        return "session_missing"
    if "seller_portal_wrong_supplier" in lowered:
        return "session_valid_wrong_org"
    if "seller_portal_session_invalid" in lowered or "manual_relogin_required=login_and_save_state" in lowered:
        return "session_invalid"
    return "session_probe_error"


def _seller_session_error_reason(error: str, *, session_status: str) -> str:
    if session_status == "session_missing":
        return "Сессия Seller Portal отсутствует; запустите recovery/relogin flow."
    if session_status == "session_valid_wrong_org":
        return "Выбран не canonical supplier; запустите recovery/relogin flow и переключите кабинет."
    if session_status == "session_invalid":
        return "Сессия Seller Portal недействительна; запустите recovery/relogin flow."
    return f"Проверка Seller Portal session завершилась ошибкой: {str(error or '').strip()}"


def _seller_portal_recovery_supplier_context(raw: Mapping[str, Any]) -> dict[str, Any]:
    for value in (
        raw.get("current_storage_probe"),
        raw.get("last_probe"),
        raw.get("supplier_context"),
    ):
        if isinstance(value, Mapping) and isinstance(value.get("supplier_context"), Mapping):
            return dict(value.get("supplier_context") or {})
        if isinstance(value, Mapping) and any(
            key in value
            for key in ("current_supplier_id", "current_supplier_external_id", "analytics_supplier_id")
        ):
            return dict(value)
    return {}


def _recent_seller_portal_probe_history(recovery: Any) -> dict[str, Any] | None:
    """Read the bounded durable probe record without contacting WB or trusting old cookies."""
    try:
        config = recovery._config()
        path = Path(config.probe_history_path)
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 262_144))
            tail = handle.read()
        lines = tail.splitlines()
        if size > len(tail):
            lines = lines[1:]  # The first line may be truncated.
        if not lines:
            return None
        recent = json.loads(lines[-1])
        if not isinstance(recent, dict):
            return None
        recent["ok"] = recent.get("ok") is True
        checked_at = _timestamp_as_utc(str(recent.get("checked_at") or ""))
        now = datetime.now(timezone.utc)
        if checked_at > now + timedelta(seconds=30):
            return None
        recent["fresh"] = now - checked_at <= timedelta(minutes=5)
        storage_meta = recent.get("storage_state_meta") or {}
        if not isinstance(storage_meta, Mapping):
            return None
        current_meta = recovery._tool()._public_storage_state_metadata(config.storage_state_path)
        recent["storage_matches"] = bool(
            storage_meta.get("exists")
            and storage_meta.get("sha256")
            and storage_meta.get("sha256") == current_meta.get("sha256")
            and storage_meta.get("size") == current_meta.get("size")
            and storage_meta.get("mtime") == current_meta.get("mtime")
        )
        return recent
    except Exception:  # noqa: BLE001 - optional cached evidence cannot break status GET.
        return None


def _seller_portal_recovery_context_matches_expected(
    supplier_context: Mapping[str, Any],
    *,
    expected_supplier_id: str,
) -> bool:
    expected = str(expected_supplier_id or "").strip()
    if not expected:
        return False
    unique_ids = {
        str(value or "").strip()
        for value in (
            supplier_context.get("current_supplier_id"),
            supplier_context.get("current_supplier_external_id"),
            supplier_context.get("analytics_supplier_id"),
        )
        if str(value or "").strip()
    }
    return bool(unique_ids) and unique_ids == {expected}


def _seller_portal_recovery_run_status(raw: Mapping[str, Any]) -> str:
    raw_status = str(raw.get("status") or "").strip()
    normalized = {
        "starting_visual_session": "starting",
        "auth_confirmed": "triggering_refresh",
        "success": "completed",
        "refresh_failed": "error",
        "wrong_organization": "error",
    }.get(raw_status, raw_status)
    if normalized in {
        "starting",
        "awaiting_login",
        "saving_session",
        "validating_session",
        "checking_canonical_supplier",
        "triggering_refresh",
        "completed",
        "not_needed",
        "stopped",
        "timeout",
        "error",
    }:
        return normalized
    return "idle"


def _seller_portal_recovery_failure_code(raw: Mapping[str, Any]) -> str:
    failure_code = str(raw.get("run_failure_code") or "").strip()
    if failure_code:
        return failure_code
    raw_status = str(raw.get("status") or "").strip()
    if raw_status in {"refresh_failed", "wrong_organization"}:
        return raw_status
    return ""


def _seller_portal_session_check_status(
    *,
    current_probe: Mapping[str, Any] | None,
    canonical_configured: bool,
    organization_confirmed: bool,
) -> str:
    if not canonical_configured:
        return "session_probe_error"
    if not isinstance(current_probe, Mapping):
        return "session_probe_error"
    if current_probe.get("ok") is not True:
        normalized = str(current_probe.get("status") or "").strip()
        if normalized == "seller_portal_session_missing":
            return "session_missing"
        if normalized == "seller_portal_session_invalid" and current_probe.get("reason") in {
            "login_redirect", "login_page", "security_challenge", "two_factor_required",
        }:
            return "session_invalid"
        return "session_probe_error"
    if not organization_confirmed:
        context = current_probe.get("supplier_context") or {}
        if not isinstance(context, Mapping) or not any(
                context.get(key) for key in ("current_supplier_id", "current_supplier_external_id", "analytics_supplier_id")):
            return "session_probe_error"
        return "session_valid_wrong_org"
    return "session_valid_canonical"


def _seller_portal_recovery_status_label(status: str) -> str:
    labels = {
        "idle": "Не запущено",
        "starting": "Запускаем",
        "awaiting_login": "Нужно войти",
        "saving_session": "Сохраняем сессию",
        "validating_session": "Проверяем сессию",
        "checking_canonical_supplier": "Проверяем кабинет",
        "triggering_refresh": "Обновляем данные",
        "completed": "Завершено",
        "not_needed": "Не потребовалось",
        "timeout": "Таймаут",
        "stopped": "Остановлено",
        "error": "Ошибка",
    }
    return labels.get(str(status or "").strip(), "Внимание")


def _seller_portal_session_check_status_label(status: str) -> str:
    labels = {
        "session_valid_canonical": "Сессия активна",
        "session_valid_wrong_org": "Не тот кабинет",
        "session_invalid": "Нужен вход",
        "session_missing": "Сессии нет",
        "session_probe_error": "Ошибка проверки",
    }
    return labels.get(str(status or "").strip(), "Проверка")


def _seller_portal_recovery_status_tone(status: str) -> str:
    if status in {"completed", "not_needed"}:
        return "success"
    if status in {"idle", "stopped"}:
        return "idle"
    if status in {"starting", "saving_session", "validating_session", "checking_canonical_supplier", "triggering_refresh"}:
        return "loading"
    if status in {"awaiting_login", "timeout"}:
        return "warning"
    return "error"


def _seller_portal_recovery_operation_result(status: str) -> str:
    normalized = str(status or "").strip()
    if normalized in {"completed", "not_needed"}:
        return "success"
    if normalized == "awaiting_login":
        return "launcher_ready"
    if normalized in {"starting", "saving_session", "validating_session", "checking_canonical_supplier", "triggering_refresh"}:
        return "accepted"
    if normalized in {"stopped", "timeout"}:
        return normalized
    if normalized == "error":
        return "failed"
    return "unknown"


def _seller_portal_recovery_operation_semantic_status(status: str) -> str:
    normalized = str(status or "").strip()
    if normalized in {"completed", "not_needed"}:
        return "success"
    if normalized == "error":
        return "error"
    return "warning"


def _seller_portal_session_check_status_tone(status: str) -> str:
    if status == "session_valid_canonical":
        return "success"
    if status == "session_valid_wrong_org":
        return "warning"
    if status in {"session_invalid", "session_missing", "session_probe_error"}:
        return "error"
    return "idle"


def _seller_portal_recovery_copy(
    status: str,
    *,
    raw: Mapping[str, Any],
    current_probe: Mapping[str, Any] | None,
    canonical_configured: bool,
    organization_confirmed: bool,
    session_status: str,
) -> tuple[str, str]:
    failure_code = _seller_portal_recovery_failure_code(raw)
    if status == "idle" and not canonical_configured:
        return (
            "На хосте не настроен нужный кабинет для seller portal.",
            "Добавьте canonical supplier в runtime env и перезапустите сервис.",
        )
    if status == "idle":
        if session_status == "session_valid_canonical":
            return (
                "Новый запуск восстановления сейчас не выполняется. Сохранённая seller-сессия уже активна, нужный кабинет подтверждён.",
                "Если операторский вход снова понадобится, нажмите «Восстановить сессию».",
            )
        if session_status == "session_valid_wrong_org":
            return (
                "Новый запуск восстановления сейчас не выполняется. Сессия жива, но подтверждён не тот кабинет.",
                "Нажмите «Восстановить сессию», чтобы открыть временное окно входа и довести кабинет до canonical supplier.",
            )
        if session_status == "session_invalid":
            return (
                "Новый запуск восстановления сейчас не выполняется. Сохранённая seller-сессия больше не действует.",
                "Нажмите «Восстановить сессию»: launcher скачается автоматически после готовности окна входа.",
            )
        if session_status == "session_missing":
            return (
                "Новый запуск восстановления сейчас не выполняется. Сохранённая seller-сессия отсутствует.",
                "Нажмите «Восстановить сессию»: launcher скачается автоматически после готовности окна входа.",
            )
        return (
            "Новый запуск восстановления сейчас не выполняется.",
            "Сначала проверьте seller-сессию или запустите восстановление повторно.",
        )
    if status == "starting":
        return (
            "Запускаем текущее временное окно входа на host.",
            "Когда статус сменится на «Нужно войти», launcher скачается автоматически.",
        )
    if status == "awaiting_login":
        return (
            "Временное окно входа готово. Откройте скачанный launcher и войдите в seller portal.",
            "После входа система сама сохранит storage_state.json, проверит seller-сессию, подтвердит нужный кабинет и завершит текущий запуск.",
        )
    if status == "saving_session":
        return (
            "Логин подтверждён. Сохраняем обновлённую seller-сессию для текущего запуска.",
            "Launcher можно не закрывать до финального статуса.",
        )
    if status == "validating_session":
        return (
            "Сохраняемая seller-сессия уже записана. Проверяем обновлённый storage_state.json.",
            "Дождитесь финального статуса текущего запуска.",
        )
    if status == "checking_canonical_supplier":
        return (
            "Seller-сессия валидна. Проверяем, что после входа подтверждён нужный кабинет.",
            "Если кабинет окажется не тем, запуск завершится явной ошибкой.",
        )
    if status == "triggering_refresh":
        return (
            "Seller-сессия сохранена и кабинет подтверждён. Запускаем post-login refresh.",
            "Launcher можно не закрывать до финального статуса.",
        )
    if status == "completed":
        return (
            "Восстановление завершено: seller-сессия сохранена, нужный кабинет подтверждён, refresh завершён.",
            "Текущий запуск завершён. Launcher печатает финальную строку и закрывается сам.",
        )
    if status == "not_needed":
        return (
            "Повторный вход не потребовался: на момент старта seller-сессия уже была активна и нужный кабинет был подтверждён.",
            "Текущий запуск завершён сразу, без noVNC и launcher.",
        )
    if status == "stopped":
        if isinstance(current_probe, Mapping) and bool(current_probe.get("ok")) and organization_confirmed:
            return (
                "Восстановление остановлено: временное окно входа закрыто. Сохранённая seller-сессия и бот не изменены.",
                "Кнопка «Остановить восстановление» закрывает только временное окно входа: storage_state.json сохраняется, бот не разлогинивается.",
            )
        return (
            "Восстановление остановлено: временное окно входа закрыто до завершения сценария.",
            "Если вход всё ещё нужен, снова нажмите «Восстановить сессию».",
        )
    if status == "timeout":
        return (
            "Восстановление завершено по таймауту: вход не был подтверждён до истечения временного окна.",
            "Запустите восстановление снова и войдите в seller portal.",
        )
    if failure_code == "wrong_organization":
        return (
            "Восстановление завершено с ошибкой: вход выполнен, но подтверждён не тот кабинет.",
            "Запустите восстановление снова: система повторно проверит supplier и переключит кабинет перед сохранением state.",
        )
    if failure_code == "refresh_failed":
        return (
            "Восстановление завершено с ошибкой: seller-сессия сохранена, но post-login refresh не завершился.",
            "Повторите запуск. Если ошибка останется, проверьте host-side логи recovery и refresh.",
        )
    if failure_code == "canonical_supplier_not_configured":
        return (
            "Восстановление не запущено: на хосте не настроен canonical supplier.",
            "Добавьте canonical supplier в runtime env и перезапустите сервис.",
        )
    if failure_code == "run_replaced":
        return (
            "Текущий launcher больше не смотрит на свой запуск: этот recovery run уже не является текущим.",
            "Откройте operator page заново и при необходимости запустите восстановление для нового launcher.",
        )
    if failure_code == "unexpected_exit":
        return (
            "Восстановление завершено с ошибкой: runtime завершился раньше финального статуса.",
            "Запустите восстановление снова. Если ошибка повторится, проверьте host-side лог relogin tool.",
        )
    return (
        "Восстановление завершено с ошибкой.",
        "Запустите восстановление снова. Если ошибка повторится, проверьте host-side лог relogin tool.",
    )


def _seller_portal_recovery_final_label(status: str) -> str:
    if status == "completed":
        return "Восстановление завершено"
    if status == "not_needed":
        return "Повторный вход не потребовался"
    if status == "stopped":
        return "Восстановление остановлено"
    if status == "timeout":
        return "Восстановление завершено по таймауту"
    if status == "error":
        return "Восстановление завершено с ошибкой"
    return ""


def _seller_portal_recovery_final_marker(status: str) -> str:
    if status in {"completed", "not_needed", "stopped", "timeout", "error"}:
        return status
    return ""


def _seller_portal_session_check_copy(
    status: str,
    *,
    canonical_configured: bool,
) -> tuple[str, str]:
    if not canonical_configured or status == "session_probe_error":
        return (
            "Не удалось честно проверить seller-сессию.",
            "Проверьте canonical supplier в runtime env и повторите проверку; если ошибка останется, смотрите лог session probe.",
        )
    if status == "session_valid_canonical":
        return (
            "Сохранённая seller-сессия активна, нужный кабинет подтверждён.",
            "Восстановление не требуется.",
        )
    if status == "session_valid_wrong_org":
        return (
            "Сессия активна, но открыт не тот кабинет.",
            "Нажмите «Восстановить сессию»: система откроет временное окно входа и переключит кабинет на нужный supplier.",
        )
    if status == "session_invalid":
        return (
            "Сохранённая seller-сессия больше не действует.",
            "Нажмите «Восстановить сессию»: launcher скачается автоматически после готовности окна входа.",
        )
    if status == "session_missing":
        return (
            "Сохранённая seller-сессия не найдена.",
            "Нажмите «Восстановить сессию»: launcher скачается автоматически после готовности окна входа.",
        )
    return (
        "Проверка seller-сессии завершилась неопределённо.",
        "Повторите проверку или запустите восстановление, если операторский вход нужен прямо сейчас.",
    )


def _seller_portal_recovery_technical_line(
    *,
    expected_supplier_id: str,
    expected_supplier_label: str,
    supplier_context: Mapping[str, Any],
    launcher_ready: bool,
) -> str:
    parts = []
    if expected_supplier_id:
        expected_line = (
            f"Нужный кабинет: {expected_supplier_label} · supplier {expected_supplier_id}"
            if expected_supplier_label
            else f"Нужный supplier: {expected_supplier_id}"
        )
        parts.append(expected_line)
    current_supplier_id = (
        str(supplier_context.get("current_supplier_id") or "").strip()
        or str(supplier_context.get("analytics_supplier_id") or "").strip()
    )
    if current_supplier_id and current_supplier_id != expected_supplier_id:
        parts.append(f"Сейчас выбран supplier {current_supplier_id}")
    if launcher_ready:
        parts.append("Launcher открывает localhost-only noVNC через SSH tunnel; XQuartz не нужен")
    return " · ".join(part for part in parts if part)


def _default_activated_at_factory() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _normalize_web_vitrina_user_config_key(value: str) -> str:
    normalized = str(value or WEB_VITRINA_METRIC_PRESENTATION_CONFIG_KEY).strip()
    if normalized != WEB_VITRINA_METRIC_PRESENTATION_CONFIG_KEY:
        raise ValueError("unsupported web-vitrina user config key")
    return normalized


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("base_revision must be an integer") from exc


def _merge_web_vitrina_metric_config(current: Mapping[str, Any], submitted: Any) -> dict[str, Any]:
    if not isinstance(submitted, Mapping):
        raise ValueError("metric config must be an object")
    # Older clients can omit a section or one row level. Only a supplied list
    # replaces that level, including an explicit empty list.
    merged = {**current, **submitted}
    if "scopes" not in submitted and "presentation" not in submitted:
        # A partial edit carries no representation to migrate or downgrade.
        merged["version"] = current.get("version", WEB_VITRINA_METRIC_PRESENTATION_PAYLOAD_VERSION)
    if not current and "scopes" not in submitted:
        merged.setdefault("version", WEB_VITRINA_METRIC_PRESENTATION_PAYLOAD_VERSION)
    for section in ("presentation", "sku_metric_selection", "migrations"):
        if isinstance(current.get(section), Mapping) and isinstance(submitted.get(section), Mapping):
            merged[section] = {**current[section], **submitted[section]}
    if "row_metric_allowlists" in current or "row_metric_allowlists" in submitted:
        previous = current.get("row_metric_allowlists", {})
        changes = submitted.get("row_metric_allowlists", {})
        if not isinstance(changes, Mapping) or any(
            level in changes and not isinstance(changes[level], list) for level in ("group", "sku")
        ):
            raise ValueError("row_metric_allowlists must contain lists")
        merged["row_metric_allowlists"] = {**(previous if isinstance(previous, Mapping) else {}), **changes}
    return _sanitize_web_vitrina_metric_presentation_config(merged)


def _sanitize_web_vitrina_metric_presentation_config(value: Any) -> dict[str, Any]:
    source = value if isinstance(value, Mapping) else {}
    try:
        source_version = int(source.get("version") or 0)
    except (TypeError, ValueError):
        source_version = 0
    scopes_payload = source.get("scopes") if isinstance(source.get("scopes"), Mapping) else {}
    scopes: dict[str, Any] = {}
    for raw_scope_id, raw_scope_payload in scopes_payload.items():
        scope_id = str(raw_scope_id or "").strip()
        if not scope_id or len(scope_id) > 80 or not isinstance(raw_scope_payload, Mapping):
            continue
        raw_order = raw_scope_payload.get("order")
        order: list[str] = []
        seen_order: set[str] = set()
        for metric_key in raw_order if isinstance(raw_order, list) else []:
            normalized_metric_key = str(metric_key or "").strip()
            if not normalized_metric_key or len(normalized_metric_key) > 160 or normalized_metric_key in seen_order:
                continue
            order.append(normalized_metric_key)
            seen_order.add(normalized_metric_key)
        raw_display = raw_scope_payload.get("display")
        display: dict[str, str] = {}
        if isinstance(raw_display, Mapping):
            for raw_metric_key, raw_status in raw_display.items():
                metric_key = str(raw_metric_key or "").strip()
                status = str(raw_status or "").strip()
                if (
                    metric_key
                    and len(metric_key) <= 160
                    and status in WEB_VITRINA_METRIC_DISPLAY_STATUSES
                ):
                    display[metric_key] = status
        scopes[scope_id] = {
            "order": order,
            "display": display,
            "manual": bool(raw_scope_payload.get("manual")),
        }

    raw_allowlists = source.get("row_metric_allowlists")
    allowlists_source = raw_allowlists if isinstance(raw_allowlists, Mapping) else {}
    row_metric_allowlists: dict[str, list[str]] = {}
    for level in ("group", "sku"):
        raw_keys = allowlists_source.get(level)
        keys: list[str] = []
        seen_keys: set[str] = set()
        for raw_key in raw_keys if isinstance(raw_keys, list) else []:
            key = str(raw_key or "").strip()
            if key and len(key) <= 160 and key not in seen_keys:
                keys.append(key)
                seen_keys.add(key)
            if len(keys) >= WEB_VITRINA_SKU_METRIC_PRESET_MEMBER_LIMIT:
                break
        row_metric_allowlists[level] = keys

    expanded_anchors: list[str] = []
    seen_anchors: set[str] = set()
    for token in source.get("expanded_anchors") if isinstance(source.get("expanded_anchors"), list) else []:
        normalized_token = str(token or "").strip()
        if (
            normalized_token
            and len(normalized_token) <= WEB_VITRINA_LOGICAL_METRIC_KEY_LIMIT
            and normalized_token not in seen_anchors
        ):
            expanded_anchors.append(normalized_token)
            seen_anchors.add(normalized_token)

    sku_presets: list[dict[str, Any]] = []
    seen_preset_ids: set[str] = set()
    raw_presets = source.get("sku_presets")
    for raw_preset in raw_presets if isinstance(raw_presets, list) else []:
        if len(sku_presets) >= WEB_VITRINA_SKU_METRIC_PRESET_LIMIT:
            break
        if not isinstance(raw_preset, Mapping):
            continue
        preset_id = str(raw_preset.get("preset_id") or "").strip()
        name = str(raw_preset.get("name") or "").strip()
        if (
            not preset_id
            or len(preset_id) > 80
            or preset_id in seen_preset_ids
            or not name
            or len(name) > 80
        ):
            continue
        metric_keys: list[str] = []
        seen_metric_keys: set[str] = set()
        raw_metric_keys = raw_preset.get("metric_keys")
        for raw_metric_key in raw_metric_keys if isinstance(raw_metric_keys, list) else []:
            if len(metric_keys) >= WEB_VITRINA_SKU_METRIC_PRESET_MEMBER_LIMIT:
                break
            metric_key = str(raw_metric_key or "").strip()
            if (
                metric_key
                and len(metric_key) <= 160
                and metric_key not in seen_metric_keys
            ):
                metric_keys.append(metric_key)
                seen_metric_keys.add(metric_key)
        sku_presets.append(
            {
                "preset_id": preset_id,
                "name": name,
                "metric_keys": metric_keys,
            }
        )
        seen_preset_ids.add(preset_id)

    raw_selection = source.get("sku_metric_selection")
    selection_source = raw_selection if isinstance(raw_selection, Mapping) else {}
    selection_mode = str(selection_source.get("mode") or "manual").strip()
    if selection_mode not in WEB_VITRINA_SKU_METRIC_SELECTION_MODES:
        selection_mode = "manual"
    selection_preset_id = str(selection_source.get("preset_id") or "").strip()
    if len(selection_preset_id) > 80:
        selection_preset_id = ""
    selection_metric_keys: list[str] = []
    seen_selection_metric_keys: set[str] = set()
    raw_selection_metric_keys = selection_source.get("metric_keys")
    for raw_metric_key in (
        raw_selection_metric_keys if isinstance(raw_selection_metric_keys, list) else []
    ):
        if len(selection_metric_keys) >= WEB_VITRINA_SKU_METRIC_PRESET_MEMBER_LIMIT:
            break
        metric_key = str(raw_metric_key or "").strip()
        if (
            metric_key
            and len(metric_key) <= 160
            and metric_key not in seen_selection_metric_keys
        ):
            selection_metric_keys.append(metric_key)
            seen_selection_metric_keys.add(metric_key)
    if selection_mode == "preset" and selection_preset_id not in seen_preset_ids:
        selection_mode = "manual"
        selection_preset_id = ""

    sku_highlight_metric_keys: list[str] = []
    seen_highlight_metric_keys: set[str] = set()
    raw_highlight_metric_keys = source.get("sku_highlight_metric_keys")
    for raw_metric_key in (
        raw_highlight_metric_keys if isinstance(raw_highlight_metric_keys, list) else []
    ):
        if len(sku_highlight_metric_keys) >= WEB_VITRINA_SKU_METRIC_HIGHLIGHT_LIMIT:
            break
        metric_key = str(raw_metric_key or "").strip()
        if (
            metric_key
            and len(metric_key) <= 160
            and metric_key not in seen_highlight_metric_keys
        ):
            sku_highlight_metric_keys.append(metric_key)
            seen_highlight_metric_keys.add(metric_key)

    migrations_source = source.get("migrations")
    migrations = migrations_source if isinstance(migrations_source, Mapping) else {}
    incident_effective_shown_v1 = bool(
        source_version >= WEB_VITRINA_METRIC_PRESENTATION_LEGACY_PAYLOAD_VERSION
        and migrations.get("incident_effective_shown_v1")
    )
    sku_presets_seeded_v1 = bool(
        source_version >= WEB_VITRINA_METRIC_PRESENTATION_LEGACY_PAYLOAD_VERSION
        and migrations.get("sku_presets_seeded_v1")
    )
    inventory_planning_metric_keys_v1: list[str] = []
    seen_inventory_planning_metric_keys: set[str] = set()
    raw_inventory_planning_metric_keys = migrations.get(
        "inventory_planning_metric_keys_v1"
    )
    for raw_metric_key in (
        raw_inventory_planning_metric_keys
        if isinstance(raw_inventory_planning_metric_keys, list)
        else []
    ):
        metric_key = str(raw_metric_key or "").strip()
        if (
            metric_key
            and len(metric_key) <= 160
            and metric_key not in seen_inventory_planning_metric_keys
        ):
            inventory_planning_metric_keys_v1.append(metric_key)
            seen_inventory_planning_metric_keys.add(metric_key)

    if source_version >= WEB_VITRINA_METRIC_PRESENTATION_UNIFIED_PAYLOAD_VERSION:
        raw_presentation = source.get("presentation")
        presentation_source = raw_presentation if isinstance(raw_presentation, Mapping) else {}
        presentation_order: list[str] = []
        seen_presentation_order: set[str] = set()
        raw_presentation_order = presentation_source.get("order")
        for raw_logical_metric_id in (
            raw_presentation_order if isinstance(raw_presentation_order, list) else []
        ):
            logical_metric_id = str(raw_logical_metric_id or "").strip()
            if (
                logical_metric_id
                and len(logical_metric_id) <= WEB_VITRINA_LOGICAL_METRIC_KEY_LIMIT
                and logical_metric_id not in seen_presentation_order
            ):
                presentation_order.append(logical_metric_id)
                seen_presentation_order.add(logical_metric_id)

        presentation_display: dict[str, str] = {}
        raw_presentation_display = presentation_source.get("display")
        if isinstance(raw_presentation_display, Mapping):
            for raw_logical_metric_id, raw_status in raw_presentation_display.items():
                logical_metric_id = str(raw_logical_metric_id or "").strip()
                status = str(raw_status or "").strip()
                if (
                    logical_metric_id
                    and len(logical_metric_id) <= WEB_VITRINA_LOGICAL_METRIC_KEY_LIMIT
                    and status in WEB_VITRINA_METRIC_DISPLAY_STATUSES
                ):
                    presentation_display[logical_metric_id] = status

        return {
            "version": (
                WEB_VITRINA_METRIC_PRESENTATION_PAYLOAD_VERSION
                if source_version >= WEB_VITRINA_METRIC_PRESENTATION_PAYLOAD_VERSION
                else WEB_VITRINA_METRIC_PRESENTATION_UNIFIED_PAYLOAD_VERSION
            ),
            "presentation": {
                "order": presentation_order,
                "display": presentation_display,
                "manual": bool(presentation_source.get("manual")),
            },
            "row_metric_allowlists": row_metric_allowlists,
            "expanded_anchors": expanded_anchors,
            "sku_presets": sku_presets,
            "sku_highlight_metric_keys": sku_highlight_metric_keys,
            "sku_metric_selection": {
                "mode": selection_mode,
                "preset_id": selection_preset_id,
                "all": bool(selection_source.get("all", True)),
                "metric_keys": selection_metric_keys,
            },
            "migrations": {
                "incident_effective_shown_v1": incident_effective_shown_v1,
                "sku_presets_seeded_v1": sku_presets_seeded_v1,
                "unified_presentation_v1": bool(migrations.get("unified_presentation_v1")),
                "seller_price_weighted_v1": bool(
                    source_version >= WEB_VITRINA_METRIC_PRESENTATION_PAYLOAD_VERSION
                    and migrations.get("seller_price_weighted_v1")
                ),
                "inventory_planning_metric_keys_v1": inventory_planning_metric_keys_v1,
            },
        }

    return {
        "version": WEB_VITRINA_METRIC_PRESENTATION_LEGACY_PAYLOAD_VERSION,
        **({"row_metric_allowlists": row_metric_allowlists} if raw_allowlists is not None else {}),
        "scopes": scopes,
        "expanded_anchors": expanded_anchors,
        "sku_presets": sku_presets,
        "sku_highlight_metric_keys": sku_highlight_metric_keys,
        "sku_metric_selection": {
            "mode": selection_mode,
            "preset_id": selection_preset_id,
            "all": bool(selection_source.get("all", True)),
            "metric_keys": selection_metric_keys,
        },
        "migrations": {
            "incident_effective_shown_v1": incident_effective_shown_v1,
            "sku_presets_seeded_v1": sku_presets_seeded_v1,
            "inventory_planning_metric_keys_v1": inventory_planning_metric_keys_v1,
        },
    }


def _default_now_factory() -> datetime:
    return datetime.now(timezone.utc)


def _format_optional_business_timestamp(value: str | None) -> str:
    if not value:
        return ""
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    return to_business_datetime(instant).replace(microsecond=0).isoformat()


def _format_operator_result_payload(result_payload: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(result_payload, Mapping):
        return None
    payload = dict(result_payload)
    for field_name in ("finished_at", "loaded_at", "refreshed_at", "last_loaded_at"):
        if field_name in payload:
            payload[field_name] = _format_optional_business_timestamp(str(payload.get(field_name) or "") or None)
    return payload


def _build_refresh_result_payload(refresh_result: Any) -> dict[str, Any]:
    payload = {
        "technical_status": "success",
        "snapshot_id": str(getattr(refresh_result, "snapshot_id", "") or ""),
        "as_of_date": str(getattr(refresh_result, "as_of_date", "") or ""),
        "refreshed_at": str(getattr(refresh_result, "refreshed_at", "") or ""),
    }
    _apply_active_refresh_semantics(payload, refresh_result)
    return payload


def _apply_active_refresh_semantics(payload: dict[str, Any], refresh_result: Any) -> None:
    """Expose active-source semantics while retaining archive-inclusive audit fields."""

    active = active_refresh_summary(refresh_result)
    payload["technical_semantic_status"] = str(
        getattr(refresh_result, "semantic_status", "") or "warning"
    )
    payload["technical_semantic_label"] = str(
        getattr(refresh_result, "semantic_label", "") or "Внимание"
    )
    payload["technical_semantic_tone"] = str(
        getattr(refresh_result, "semantic_tone", "") or "warning"
    )
    payload["technical_semantic_reason"] = str(
        getattr(refresh_result, "semantic_reason", "") or ""
    )
    payload["technical_source_outcome_counts"] = dict(
        getattr(refresh_result, "source_outcome_counts", {}) or {}
    )
    payload["technical_source_outcomes"] = list(
        getattr(refresh_result, "source_outcomes", []) or []
    )
    payload["semantic_status"] = active["status"]
    payload["semantic_label"] = active["label"]
    payload["semantic_tone"] = active["tone"]
    payload["semantic_reason"] = active["reason"]
    payload["source_outcome_counts"] = dict(active["counts"])
    payload["source_outcomes"] = list(active["outcomes"])
    payload["status_label"] = active["label"]
    payload["status_reason"] = active["reason"]


def _build_refresh_error_payload(
    *,
    requested_as_of_date: str | None,
    finished_at: str,
    error: str,
) -> dict[str, Any]:
    return {
        "technical_status": "error",
        "semantic_status": "error",
        "semantic_label": "Ошибка",
        "semantic_tone": "error",
        "semantic_reason": str(error or "").strip() or "refresh завершился ошибкой",
        "snapshot_id": "",
        "as_of_date": requested_as_of_date or "",
        "finished_at": finished_at,
    }


def _build_load_result_payload(
    *,
    plan: SheetVitrinaV1Envelope,
    refresh_status: Any,
    bridge_result: Mapping[str, Any],
    previous_load_state: Any,
    finished_at: str,
) -> dict[str, Any]:
    previous_fingerprint = str(getattr(previous_load_state, "plan_fingerprint", "") or "").strip()
    current_fingerprint = _plan_fingerprint(plan)
    sheet_verified = _bridge_result_has_sheet_verification(bridge_result)
    if not sheet_verified:
        change_status = "not_verified"
        semantic_status = "warning"
        semantic_reason = "sheet bridge завершился, но не вернул верифицируемое состояние листов"
    elif not previous_fingerprint:
        change_status = "not_verified"
        semantic_status = "warning"
        semantic_reason = "sheet bridge завершился, но предыдущая отправка для сравнения отсутствует"
    elif previous_fingerprint == current_fingerprint:
        change_status = "unchanged"
        semantic_status = "warning"
        semantic_reason = "sheet bridge завершился, но snapshot совпадает с последней отправкой"
    else:
        change_status = "updated"
        semantic_status = "success"
        semantic_reason = "sheet bridge завершился; данные изменились относительно последней отправки"
    return {
        "technical_status": "success",
        "semantic_status": semantic_status,
        "semantic_label": _semantic_status_label(semantic_status),
        "semantic_tone": semantic_status,
        "semantic_reason": semantic_reason,
        "change_status": change_status,
        "change_label": _load_change_label(change_status),
        "change_verified": change_status == "updated",
        "snapshot_id": plan.snapshot_id,
        "as_of_date": plan.as_of_date,
        "refreshed_at": str(getattr(refresh_status, "refreshed_at", "") or ""),
        "finished_at": finished_at,
        "plan_fingerprint": current_fingerprint,
        "last_loaded_at": str(getattr(previous_load_state, "loaded_at", "") or ""),
    }


def _build_load_error_payload(
    *,
    requested_as_of_date: str | None,
    plan: SheetVitrinaV1Envelope | None,
    refresh_status: Any | None,
    finished_at: str,
    error: str,
) -> dict[str, Any]:
    return {
        "technical_status": "error",
        "semantic_status": "error",
        "semantic_label": "Ошибка",
        "semantic_tone": "error",
        "semantic_reason": str(error or "").strip() or "load завершился ошибкой",
        "change_status": "error",
        "change_label": _load_change_label("error"),
        "change_verified": False,
        "snapshot_id": plan.snapshot_id if plan is not None else "",
        "as_of_date": plan.as_of_date if plan is not None else (requested_as_of_date or ""),
        "refreshed_at": str(getattr(refresh_status, "refreshed_at", "") or "") if refresh_status is not None else "",
        "finished_at": finished_at,
        "plan_fingerprint": _plan_fingerprint(plan) if plan is not None else "",
        "last_loaded_at": "",
    }


def _build_auto_update_result_payload(
    *,
    refresh_payload: Mapping[str, Any] | None,
    load_payload: Mapping[str, Any] | None,
    technical_status: str,
    finished_at: str,
    error: str | None,
    wb_supplies_payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    refresh_semantic = str((refresh_payload or {}).get("semantic_status") or "warning")
    load_semantic = str((load_payload or {}).get("semantic_status") or "")
    wb_supplies_semantic = str((wb_supplies_payload or {}).get("semantic_status") or "")
    semantic_status = (
        "error"
        if technical_status == "error"
        else _worst_tone([value for value in [refresh_semantic, load_semantic, wb_supplies_semantic] if value])
    )
    semantic_reason = (
        str(error or "").strip()
        if technical_status == "error"
        else " | ".join(
            part
            for part in [
                f"refresh: {str((refresh_payload or {}).get('semantic_reason') or '').strip()}",
                f"load: {str((load_payload or {}).get('semantic_reason') or '').strip()}",
                f"wb_supplies: {_wb_supplies_auto_sync_reason(wb_supplies_payload or {})}",
            ]
            if not part.endswith(": ")
            and (load_payload is not None or not part.startswith("load:"))
            and (wb_supplies_payload is not None or not part.startswith("wb_supplies:"))
        )
    )
    return {
        "technical_status": technical_status,
        "semantic_status": semantic_status,
        "semantic_label": _semantic_status_label(semantic_status),
        "semantic_tone": semantic_status,
        "semantic_reason": _sanitize_auto_update_reason(semantic_reason)
        or ("auto_update завершился" if technical_status == "success" else "auto_update завершился ошибкой"),
        "snapshot_id": str((load_payload or refresh_payload or {}).get("snapshot_id") or ""),
        "as_of_date": str((load_payload or refresh_payload or {}).get("as_of_date") or ""),
        "refreshed_at": str((load_payload or refresh_payload or {}).get("refreshed_at") or ""),
        "finished_at": finished_at,
        "wb_supplies_auto_sync_status": str((wb_supplies_payload or {}).get("status") or ""),
        "wb_supplies_auto_sync": dict(wb_supplies_payload or {}),
    }


def _wb_supplies_auto_sync_reason(payload: Mapping[str, Any]) -> str:
    if not isinstance(payload, Mapping) or not payload:
        return ""
    explicit_reason = str(payload.get("reason") or "").strip()
    if explicit_reason:
        return explicit_reason
    official = payload.get("official_sync") if isinstance(payload.get("official_sync"), Mapping) else {}
    transit = payload.get("transit_cost") if isinstance(payload.get("transit_cost"), Mapping) else {}
    official_status = str(official.get("status") or "")
    transit_status = str(transit.get("status") or "")
    if official_status == "success":
        changed = int(official.get("changed_rows") or 0)
        accepted_changed = int(official.get("accepted_qty_changed_rows") or 0)
        return (
            "official success"
            + f", changed={changed}, accepted_qty_changed={accepted_changed}"
            + (f", transit_cost={transit_status}" if transit_status else "")
        )
    if official_status:
        return f"official {official_status}: {str(official.get('error') or '').strip()}"
    return str(payload.get("status") or "")


_ARCHIVED_LEGACY_AUTO_UPDATE_REASON = "legacy Google Sheets load: archived / not executed"


def _sanitize_auto_update_reason(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    parts = [
        part.strip()
        for part in text.split("|")
        if part.strip() and part.strip() != _ARCHIVED_LEGACY_AUTO_UPDATE_REASON
    ]
    return " | ".join(parts)


def _sanitize_auto_result_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(payload or {})
    if "semantic_reason" in result:
        result["semantic_reason"] = _sanitize_auto_update_reason(result.get("semantic_reason"))
    return result


def _sanitize_auto_schedule_row(row: dict[str, Any]) -> dict[str, Any]:
    for key in ("last_error", "last_error_summary", "last_result_summary"):
        if key in row:
            row[key] = _sanitize_auto_update_reason(row.get(key))
    return row


def _bridge_result_has_sheet_verification(bridge_result: Mapping[str, Any]) -> bool:
    write_result = bridge_result.get("write_result")
    sheet_state = bridge_result.get("sheet_state")
    if not isinstance(write_result, Mapping) or not isinstance(sheet_state, Mapping):
        return False
    written_sheets = write_result.get("sheets")
    state_sheets = sheet_state.get("sheets")
    return isinstance(written_sheets, list) and bool(written_sheets) and isinstance(state_sheets, list) and bool(state_sheets)


def _plan_fingerprint(plan: SheetVitrinaV1Envelope | None) -> str:
    if plan is None:
        return ""
    payload = json.dumps(asdict(plan), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _semantic_status_label(status: str) -> str:
    if status == "success":
        return "Успешно"
    if status == "error":
        return "Ошибка"
    return "Внимание"


def _load_change_label(change_status: str) -> str:
    if change_status == "updated":
        return "Данные изменились"
    if change_status == "unchanged":
        return "Без изменений"
    if change_status == "error":
        return "Ошибка"
    return "Не подтверждено"


def _auto_update_status_label(value: str | None) -> str:
    normalized = str(value or "").strip().lower()
    if normalized == "success":
        return "успех"
    if normalized == "error":
        return "ошибка"
    if normalized == "running":
        return "выполняется"
    return "ещё не выполнялся"


def _is_scheduled_auto_refresh_trigger(value: str) -> bool:
    return str(value or "scheduled").strip().lower() == "scheduled"


def _is_night_refresh_experiment_trigger(value: str) -> bool:
    return str(value or "").strip().lower() == "night_refresh_experiment"


def _parse_job_timestamp(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _active_job_staleness_payload(
    active_job: Mapping[str, Any],
    *,
    now: str,
) -> dict[str, Any]:
    started_at = str(active_job.get("started_at") or "")
    started = _parse_job_timestamp(started_at)
    current = _parse_job_timestamp(now)
    age_seconds = None
    stale = False
    if started is not None and current is not None:
        age_seconds = max(0, int((current - started).total_seconds()))
        stale = age_seconds >= SHEET_VITRINA_ACTIVE_JOB_STALE_AFTER_SECONDS
    return {
        "active_job_started_at": started_at,
        "active_job_age_seconds": age_seconds,
        "active_job_stale_after_seconds": SHEET_VITRINA_ACTIVE_JOB_STALE_AFTER_SECONDS,
        "active_job_stale": stale,
    }


@dataclass
class SheetVitrinaV1OperatorJob:
    job_id: str
    operation: str
    status: str
    started_at: str
    log_lines: list[str] = field(default_factory=list)
    finished_at: str | None = None
    result: dict[str, Any] | None = None
    error: str | None = None

    def snapshot(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "job_id": self.job_id,
            "operation": self.operation,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "log_lines": list(self.log_lines),
            "log_line_count": len(self.log_lines),
        }
        if self.result is not None:
            payload["result"] = self.result
        if self.error is not None:
            payload["error"] = self.error
        return payload


class SheetVitrinaV1OperatorJobError(RuntimeError):
    def __init__(self, message: str, *, result_payload: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.result_payload = dict(result_payload or {})


class SheetVitrinaV1OperatorJobStore:
    def __init__(self, timestamp_factory: Callable[[], str], runtime_dir: Path | None = None) -> None:
        self.runtime_dir = runtime_dir
        self.timestamp_factory = timestamp_factory
        self._jobs: dict[str, SheetVitrinaV1OperatorJob] = {}
        self._threads: dict[str, threading.Thread] = {}
        # In-process association only; a persisted correction ID is not a
        # worker capability and cannot establish execution after restart.
        self._factual_workers: dict[str, tuple[str, threading.Thread]] = {}
        self._lock = threading.RLock()
        self._warehouse_start_lock = threading.Lock()
        self._warehouse_admitted_job: str | None = None
        self._warehouse_pending_picker: threading.Thread | None = None
        self._snapshot_markers = None
        self._snapshot_job_markers: dict[str, Any] = {}

    def enable_snapshot_admission(self, runtime_dir: Path) -> None:
        from packages.application.web_vitrina_snapshot_admission import ApiJobMarkers
        with self._lock:
            if any(job.status in {"accepted", "running"} for job in self._jobs.values()):
                raise ValueError("cannot enable snapshot admission while API jobs are active")
            self._snapshot_markers = ApiJobMarkers(runtime_dir)

    def resume_warehouse_pending(self, *, runtime_dir: Path, journal: WarehouseUpdateJournal,
                                 runner: Callable[..., dict[str, Any]]) -> threading.Thread | None:
        from packages.application.business_data_procedure_admission import (
            MaintenanceAdmissionBlocked, business_write_is_blocked, thread_start_is_proven_absent,
        )
        from packages.application.business_data_cycle_dispatch import selected
        if selected(runtime_dir):
            return None
        def pick() -> None:
            # Busy live owners are never reclassified. Retry only admission, not effects.
            try:
                while True:
                    if selected(runtime_dir):
                        with self._lock:
                            self._warehouse_pending_picker = None
                        return
                    if business_write_is_blocked(runtime_dir):
                        # Keep startup/resume intent alive without touching the
                        # journal or holding a writer lease during maintenance.
                        time.sleep(5.0)
                        continue
                    with self._lock:
                        if not journal.needs_pickup():
                            # Retire atomically with resume's alive check so a
                            # later acceptance cannot reuse an exiting picker.
                            self._warehouse_pending_picker = None
                            return
                    try:
                        self.start_warehouse_if_idle(runtime_dir=runtime_dir, journal=journal, runner=runner)
                    except MaintenanceAdmissionBlocked as exc:
                        if str(exc) != "skipped_maintenance":
                            raise
                        # A barrier may race the raw check before SH admission.
                        # Keep this durable request's waiter alive for resume.
                        time.sleep(5.0)
                        continue
                    time.sleep(5.0)
            finally:
                with self._lock:
                    if self._warehouse_pending_picker is threading.current_thread():
                        self._warehouse_pending_picker = None
        with self._lock:
            if self._warehouse_pending_picker is not None:
                return self._warehouse_pending_picker
            if not business_write_is_blocked(runtime_dir) and not journal.needs_pickup():
                return None
            thread = threading.Thread(target=journal_log.worker(pick), daemon=True, name="warehouse-pending-picker")
            self._warehouse_pending_picker = thread
            try:
                thread.start()
            except BaseException:
                if (thread_start_is_proven_absent(thread)
                        and self._warehouse_pending_picker is thread):
                    self._warehouse_pending_picker = None
                raise
            return thread

    def start_warehouse_if_idle(
        self, *, runtime_dir: Path, journal: WarehouseUpdateJournal,
        runner: Callable[..., dict[str, Any]], request: Mapping[str, str] | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Durable acceptance precedes acknowledgement; claim precedes all effects.

        The handshake holds the existing domain admission in the worker thread.
        Cancellation before acceptance is harmless. After acceptance the pending
        row survives cancellation/process loss and is eligible for startup pickup.
        """
        from packages.application.business_data_cycle_dispatch import selected
        if selected(runtime_dir):
            # Existing durable pending stays visible; no claim, reclassification
            # or standalone warehouse continuation under the selected owner.
            return None, True
        deadline = time.monotonic() + 5.0
        if not self._warehouse_start_lock.acquire(timeout=5.0):
            return None, True
        try:
            with self._lock:
                active = self._jobs.get(self._warehouse_admitted_job or "")
                if active is not None and active.status in {"accepted", "running"}:
                    if request is None:
                        return None, True
                    prior = journal.lookup(public_id=active.job_id, request_scope=request["request_scope"])
                    if prior and request["request_key"] and prior["request_key"] == request["request_key"]:
                        if prior["payload_fingerprint"] != request["payload_fingerprint"]:
                            raise WarehouseRequestConflict("request_key already accepted with a different payload")
                        return prior, False
                    return prior, True
            try:
                heavy = HeavyAdmissionLease(runtime_dir, operation="warehouse", independent=True)
            except HeavyAdmissionBusy:
                return None, True
            ready, proceed = threading.Event(), threading.Event()
            admission: dict[str, Any] = {}

            def worker() -> None:
                job_id = ""
                accepted: dict[str, Any] | None = None
                claimed = False
                metrics: dict[str, Any] = {}
                result: dict[str, Any] = {}
                error: BaseException | None = None
                try:
                    with warehouse_functional_job_lock(runtime_dir) as metrics:
                        # Startup pickup must respect the same maintenance
                        # boundary as a new HTTP request, including invalid state.
                        if warehouse_start_is_held(runtime_dir):
                            raise WarehouseFunctionalBusyError("warehouse updates are paused for maintenance")
                        with self._lock:
                            if admission.get("cancelled"):
                                return
                        pending = journal.recover_and_pick()
                        if request is not None:
                            accepted, created = journal.accept(**request)
                        else:
                            accepted, created = pending, True
                        if accepted is None:
                            return
                        job_id = accepted["job_id"]
                        with self._lock:
                            admission["job"] = accepted
                            admission["busy"] = not created and (not request or accepted.get("request_key") != request.get("request_key"))
                            if accepted["status"] != "accepted":
                                return
                            self._jobs[job_id] = SheetVitrinaV1OperatorJob(
                                job_id=job_id, operation="warehouse_current_source_sync",
                                status="accepted", started_at=accepted["started_at"],
                            )
                            self._threads[job_id] = threading.current_thread()
                            self._warehouse_admitted_job = job_id
                        ready.set()
                        permitted = proceed.wait(timeout=5.0)
                        if not permitted or admission.get("cancelled"):
                            return  # Durable pending is retained, never deleted.
                        if warehouse_start_is_held(runtime_dir):
                            return  # A hold acquired during acceptance also keeps this ID pending.
                        claimed = journal.claim(accepted["durable_run_id"])
                        if not claimed:
                            return
                        with self._lock:
                            self._jobs[job_id].status = "running"
                        context_token = SHEET_OPERATOR_JOB_ID.set(job_id)
                        try:
                            result = runner(lambda message: self._append_log(job_id, message), accepted["durable_run_id"])
                        finally:
                            SHEET_OPERATOR_JOB_ID.reset(context_token)
                except BaseException as exc:
                    error = exc
                    if "job" not in admission:
                        if isinstance(exc, WarehouseFunctionalBusyError):
                            admission["busy"] = True
                        else:
                            admission["error"] = exc
                finally:
                    with self._lock:
                        if job_id in self._jobs:
                            job = self._jobs[job_id]
                            job.result = {**result, "lock_metrics": metrics}
                            job.finished_at = self.timestamp_factory() if claimed else None
                            job.status = ("error" if error is not None else "success") if claimed else "accepted"
                            if error is not None:
                                job.error = str(error)
                                job.log_lines.append(f"{job.finished_at} Ошибка: {error}")
                        if self._warehouse_admitted_job == job_id:
                            self._warehouse_admitted_job = None
                    ready.set()
                    if accepted and accepted["status"] == "accepted" and not claimed:
                        # Acceptance can commit after the request's bounded
                        # handshake expires. Recover it in this process too.
                        self.resume_warehouse_pending(runtime_dir=runtime_dir, journal=journal, runner=runner)

            from packages.application.business_data_procedure_admission import admitted_thread
            thread = None
            try:
                thread = admitted_thread(runtime_dir, target=_run_heavy_worker,
                    args=(heavy, worker), daemon=True)
                thread.start()
            except BaseException:
                if thread is None:
                    heavy.close()
                else:
                    heavy.close_if_unstarted(thread)
                raise
            observed = ready.wait(timeout=max(0.0, deadline - time.monotonic()))
            with self._lock:
                if not observed and "job" not in admission:
                    admission["cancelled"] = True
                    proceed.set()
                    return {"acceptance_unknown": True}, True
                if "error" in admission:
                    raise admission["error"]
                proceed.set()
                return admission.get("job"), bool(admission.get("busy"))
        finally:
            self._warehouse_start_lock.release()

    def start(self, *, operation: str, runner: Callable[[OperatorLogEmitter], dict[str, Any]],
            on_accept: Callable[[str], None] | None = None,
            _heavy_lease: HeavyAdmissionLease | None = None,
            _on_no_start: Callable[[BaseException], None] | None = None,
            _factual_correction_id: str | None = None) -> dict[str, Any]:
        from packages.application.business_data_procedure_admission import admitted_thread, thread_start_is_proven_absent
        from packages.application.sheet_vitrina_v1_cycle import HEAVY_OPERATIONS
        with self._lock:
            if operation in HEAVY_OPERATIONS:
                active = self.active_job(operations=HEAVY_OPERATIONS)
                if active:
                    if _heavy_lease is not None:
                        _heavy_lease.close()
                    return {**active, 'already_running_job_id': active['job_id'], 'single_flight': True}
            heavy = _heavy_lease
            if operation == 'supplier_factual_date_correction' and heavy is None:
                raise RuntimeError('factual worker requires pre-acceptance heavy handoff')
            if heavy is not None:
                # Internal actual-object handoff, never reconstructed from a token.
                if (operation not in {'cycle', 'auto_update', 'supplier_factual_date_correction'} or not isinstance(heavy, HeavyAdmissionLease)
                        or heavy.operation != operation
                        or self.runtime_dir is None or heavy.runtime_dir != Path(self.runtime_dir).resolve()
                        or heavy.pid != os.getpid() or heavy.fd is None or heavy._closed
                        or heavy._bound_thread is not None or heavy._borrowed is not None):
                    raise RuntimeError('invalid heavy lease handoff')
            elif operation in HEAVY_OPERATIONS and self.runtime_dir is not None:
                heavy = HeavyAdmissionLease(self.runtime_dir, operation=operation, independent=True)
            if _on_no_start is not None and (operation != 'supplier_factual_date_correction' or heavy is None):
                raise RuntimeError('invalid factual no-start callback')
            if _factual_correction_id is not None and (
                    operation != 'supplier_factual_date_correction' or heavy is None
                    or not _factual_correction_id):
                raise RuntimeError('invalid factual correction association')
            try:
                job_id = uuid4().hex
                job = SheetVitrinaV1OperatorJob(job_id=job_id, operation=operation,
                    status='running', started_at=self.timestamp_factory())
                run_job = journal_log.bind(self._run)
                options = dict(target=run_job, args=(job_id, runner), daemon=True)
                if heavy is not None:
                    options.update(target=_run_heavy_worker, args=(heavy, run_job, job_id, runner))
                thread = (admitted_thread(self.runtime_dir, **options) if self.runtime_dir is not None
                    else threading.Thread(**options))
            except BaseException as exc:
                try:
                    if _on_no_start is not None:
                        try:
                            _on_no_start(exc)
                        except Exception as cleanup_error:
                            exc.add_note('factual no-start cleanup failed: ' + type(cleanup_error).__name__)
                finally:
                    if heavy is not None:
                        heavy.close()
                raise
            self._jobs[job_id] = job
            self._threads[job_id] = thread
            if _factual_correction_id is not None:
                self._factual_workers[_factual_correction_id] = (job_id, thread)
            try:
                if self._snapshot_markers is not None:
                    self._snapshot_job_markers[job_id] = self._snapshot_markers.start(job_id, operation)
                if on_accept is not None:
                    on_accept(job_id)
                thread.start()
            except BaseException as exc:
                no_start = (thread.abort_if_unstarted() if hasattr(thread, 'abort_if_unstarted')
                    else thread_start_is_proven_absent(thread))
                if no_start:
                    try:
                        if _on_no_start is not None:
                            try:
                                _on_no_start(exc)
                            except Exception as cleanup_error:
                                exc.add_note('factual no-start cleanup failed: ' + type(cleanup_error).__name__)
                    finally:
                        try:
                            job.status = 'error'
                            job.error = 'thread start failed: ' + type(exc).__name__
                            job.finished_at = self.timestamp_factory()
                            self._threads.pop(job_id, None)
                            if self._snapshot_markers is not None:
                                self._snapshot_markers.finish(self._snapshot_job_markers.pop(job_id, None))
                        finally:
                            if heavy is not None:
                                heavy.close()
                # A possible native child keeps its lease, marker and running ref.
                raise
            return self.get(job_id)

    def factual_correction_execution(self, correction_id: str) -> dict[str, Any]:
        """Read the actual local worker association; never recover or start it."""
        with self._lock:
            self._reap_stopped_running_threads_unlocked()
            association = self._factual_workers.get(correction_id)
            if association is None:
                return {"worker_present": False, "job": None}
            job_id, thread = association
            job = self._jobs.get(job_id)
            present = (job is not None and job.status == "running"
                and self._threads.get(job_id) is thread
                and (thread.is_alive() or thread.ident is None))
            return {"worker_present": present, "job": job.snapshot() if job is not None else None}

    def get(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise ValueError(f"sheet_vitrina_v1 operator job not found: {job_id}")
            return job.snapshot()

    def get_text(self, job_id: str) -> tuple[str, str]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise ValueError(f"sheet_vitrina_v1 operator job not found: {job_id}")
            text = "\n".join(job.log_lines).rstrip()
            if text:
                text = f"{text}\n"
            filename = f"sheet-vitrina-v1-{job.operation}-{job.job_id}.txt"
            return text or "Лог пока пуст.\n", filename

    def latest_relevant_job(
        self,
        *,
        operations: tuple[str, ...],
        preferred_as_of_date: str | None = None,
        strict_preferred_as_of_date: bool = False,
    ) -> dict[str, Any] | None:
        normalized_operations = {str(value).strip() for value in operations if str(value).strip()}
        normalized_as_of_date = str(preferred_as_of_date or "").strip()
        with self._lock:
            jobs = list(self._jobs.values())
        candidates = [
            job
            for job in jobs
            if job.status in {"success", "error"}
            and (not normalized_operations or job.operation in normalized_operations)
        ]
        if not candidates:
            return None
        if normalized_as_of_date:
            preferred = [
                job
                for job in candidates
                if str(((job.result or {}).get("as_of_date") or "")).strip() == normalized_as_of_date
            ]
            if preferred:
                candidates = preferred
            elif strict_preferred_as_of_date:
                return None
        selected = max(
            enumerate(candidates),
            key=lambda item: (
                str(item[1].finished_at or ""),
                str(item[1].started_at or ""),
                item[0],
            ),
        )[1]
        return selected.snapshot()

    def latest_successful_job(
        self,
        *,
        operations: tuple[str, ...],
    ) -> dict[str, Any] | None:
        normalized_operations = {
            str(value).strip() for value in operations if str(value).strip()
        }
        with self._lock:
            jobs = list(self._jobs.values())
        candidates = [
            job
            for job in jobs
            if job.status == "success"
            and (not normalized_operations or job.operation in normalized_operations)
        ]
        if not candidates:
            return None
        selected = max(
            enumerate(candidates),
            key=lambda item: (
                str(item[1].finished_at or ""),
                str(item[1].started_at or ""),
                item[0],
            ),
        )[1]
        return selected.snapshot()

    def maintenance_live_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"job_id": job.job_id, "operation": job.operation, "status": job.status}
                for job_id, job in self._jobs.items()
                if job.status in {"accepted", "running"}
                and (self._threads.get(job_id) is not None)
                and (self._threads[job_id].is_alive() or
                     (job.status == "running" and self._threads[job_id].ident is None))
            ]

    def active_job(self, *, operations: tuple[str, ...]) -> dict[str, Any] | None:
        normalized_operations = {str(value).strip() for value in operations if str(value).strip()}
        with self._lock:
            self._reap_stopped_running_threads_unlocked()
            jobs = list(self._jobs.values())
        candidates = [
            job
            for job in jobs
            if job.status == "running"
            and (not normalized_operations or job.operation in normalized_operations)
        ]
        if not candidates:
            return None
        selected = max(
            enumerate(candidates),
            key=lambda item: (
                str(item[1].started_at or ""),
                item[0],
            ),
        )[1]
        return selected.snapshot()

    def _reap_stopped_running_threads_unlocked(self) -> None:
        for job_id, job in list(self._jobs.items()):
            if job.status != "running":
                continue
            thread = self._threads.get(job_id)
            started = getattr(thread, '_started', None)
            if thread is None or started is None or not started.is_set() or thread.is_alive():
                continue
            job.status = "error"
            job.finished_at = self.timestamp_factory()
            job.error = "operator job thread stopped without terminal state"
            job.log_lines.append(f"{job.finished_at} Ошибка: {job.error}")

    def _run(
        self,
        job_id: str,
        runner: Callable[[OperatorLogEmitter], dict[str, Any]],
    ) -> None:
        try:
            token = SHEET_OPERATOR_JOB_ID.set(job_id)
            try:
                operation = self._jobs[job_id].operation
                if operation not in {"cycle", "refresh", "auto_update", "refresh_group", "session_check",
                                     "session_recovery_start", "supplier_factual_date_correction"}:
                    operation = "other"
                with journal_log.span("operator_job", operation, job_id=job_id):
                    result = runner(lambda message: self._append_log(job_id, message))
            except BaseException as exc:
                self._append_log(job_id, f"Ошибка: {exc}")
                with self._lock:
                    job = self._jobs[job_id]
                    job.status = "error"
                    job.finished_at = self.timestamp_factory()
                    job.error = str(exc)
                    if isinstance(exc, SheetVitrinaV1OperatorJobError) and exc.result_payload:
                        job.result = dict(exc.result_payload)
                SHEET_OPERATOR_JOB_ID.reset(token)
                if not isinstance(exc, Exception):
                    raise
                return

            with self._lock:
                job = self._jobs[job_id]
                job.status = "success"
                job.finished_at = self.timestamp_factory()
                job.result = result
            SHEET_OPERATOR_JOB_ID.reset(token)

        finally:
            if self._snapshot_markers is not None:
                self._snapshot_markers.finish(self._snapshot_job_markers.pop(job_id, None))

    def _append_log(self, job_id: str, message: str) -> None:
        timestamp = self.timestamp_factory()
        with self._lock:
            job = self._jobs[job_id]
            job.log_lines.append(f"{timestamp} {message}")
            if len(job.log_lines) > 4000:
                job.log_lines = job.log_lines[-4000:]


def build_web_vitrina_page_read(
    *, runtime, web_vitrina_block, now_factory, health_surface_factory,
    activity_surface_factory=None,
    page_route: str, read_route: str, operator_route: str,
    job_path: str = "/v1/sheet-vitrina-v1/job",
    as_of_date: str | None = None, date_from: str | None = None,
    date_to: str | None = None, include_source_status: bool = False,
    include_table_data: bool = False, table_format: str = "legacy",
    shell_format: str = "legacy",
) -> dict[str, Any]:
    """Shared page evaluator for HTTP and the isolated finished-snapshot worker.

    The caller owns its read transaction; this helper creates no entrypoint,
    starts no workers, and retains the existing business/composition path.
    """
    page_composition_started_perf = time.perf_counter()
    now = now_factory()
    default_period = resolve_web_vitrina_default_period(now)
    canonical_default_range: tuple[str, str] = (default_period.date_from, default_period.date_to)
    effective_as_of_date = as_of_date or default_period.date_to
    default_as_of_date = default_business_as_of_date(now)
    selected_date_from = date_from
    selected_date_to = date_to
    if not as_of_date and not date_from and not date_to:
        selected_date_from, selected_date_to = canonical_default_range
    if not include_table_data and shell_format == "metadata_v2":
        # A shell has no row-derived business version, counts or quality.
        # Keep its read strictly on indexed metadata and the current bundle.
        available_snapshot_dates = web_vitrina_block.list_readable_dates_metadata(descending=True)
        if selected_date_from and selected_date_to:
            period_ready_dates = runtime.list_sheet_vitrina_ready_snapshot_dates_any_bundle(
                date_from=selected_date_from, date_to=selected_date_to,
            )
            source_date = period_ready_dates[-1] if period_ready_dates else ""
        else:
            source_date = as_of_date or default_as_of_date
        group_dates = runtime.list_sheet_vitrina_ready_snapshot_dates(descending=False)
        group_default = _default_group_refresh_date(
            group_dates, preferred_date=current_business_date_iso(now)
        )
        activity_surface = _web_vitrina_source_status_not_loaded_activity_surface(
            snapshot_as_of_date=source_date,
            snapshot_id="",
            refreshed_at="",
            read_model="pending_table",
            available_dates=group_dates,
            default_refresh_date=group_default,
        )
        if include_source_status and source_date:
            try:
                activity_surface = activity_surface_factory(
                    snapshot_as_of_date=source_date,
                    snapshot_id="",
                    refreshed_at="",
                    read_model="pending_table",
                    job_path=job_path,
                )
            except Exception as exc:
                activity_surface = _web_vitrina_source_status_missing_snapshot_activity_surface(
                    requested_as_of_date=source_date,
                    snapshot_as_of_date=source_date,
                    technical_detail=str(exc),
                    now=now_factory(),
                )
        metric_catalog = [asdict(item) for item in web_vitrina_block.metric_catalog_metadata()]
        metric_catalog.extend(_active_incident_metric_catalog())
        return _with_page_composition_diagnostics(
            {
                **build_web_vitrina_page_shell_composition(
                    page_route=page_route,
                    read_route=read_route,
                    operator_route=operator_route,
                    available_snapshot_dates=available_snapshot_dates,
                    default_as_of_date=default_as_of_date,
                    selected_as_of_date=as_of_date,
                    selected_date_from=selected_date_from,
                    selected_date_to=selected_date_to,
                    default_date_from=canonical_default_range[0],
                    default_date_to=canonical_default_range[1],
                    source_status_snapshot_as_of_date=source_date,
                    metric_catalog=metric_catalog,
                    activity_surface=activity_surface,
                ),
                "health_surface": health_surface_factory(),
            },
            started_perf=page_composition_started_perf,
            include_source_status=include_source_status,
            include_table_data=False,
        )

    available_snapshot_dates = web_vitrina_block.list_readable_dates(descending=True)
    try:
        if not as_of_date and not date_from and not date_to:
            selected_date_from, selected_date_to = canonical_default_range
            contract = web_vitrina_block.build(
                page_route=page_route,
                read_route=read_route,
                as_of_date=None,
                date_from=selected_date_from,
                date_to=selected_date_to,
            )
        else:
            contract = web_vitrina_block.build(
                page_route=page_route,
                read_route=read_route,
                as_of_date=as_of_date,
                date_from=date_from,
                date_to=date_to,
            )
        view_model = build_web_vitrina_view_model(contract)
        adapter = build_web_vitrina_gravity_table_adapter(view_model)
    except Exception as exc:
        activity_surface = (
            _web_vitrina_source_status_missing_snapshot_activity_surface(
                requested_as_of_date=effective_as_of_date,
                technical_detail=str(exc),
                now=now_factory(),
            )
            if include_source_status and _is_ready_snapshot_missing_error(exc)
            else None
        )
        return _with_page_composition_diagnostics(
            {
                **build_web_vitrina_page_error_composition(
                    page_route=page_route,
                    read_route=read_route,
                    operator_route=operator_route,
                    as_of_date=effective_as_of_date,
                    error_message=str(exc),
                    available_snapshot_dates=available_snapshot_dates,
                    default_as_of_date=default_as_of_date,
                    selected_as_of_date=as_of_date,
                    selected_date_from=selected_date_from,
                    selected_date_to=selected_date_to,
                    default_date_from=canonical_default_range[0],
                    default_date_to=canonical_default_range[1],
                    activity_surface=activity_surface,
                ),
                "health_surface": health_surface_factory(),
            },
            started_perf=page_composition_started_perf,
            include_source_status=include_source_status,
            include_table_data=include_table_data,
        )

    incident_metric_catalog = _active_incident_metric_catalog()
    source_status_snapshot_as_of_date = _web_vitrina_source_status_snapshot_as_of_date(contract)
    source_status_snapshot_id = _web_vitrina_source_status_snapshot_id(
        runtime,
        contract,
        snapshot_as_of_date=source_status_snapshot_as_of_date,
    )
    group_refresh_available_dates = web_vitrina_block.list_materialized_readable_dates(descending=False)
    group_refresh_default_date = _default_group_refresh_date(
        group_refresh_available_dates,
        preferred_date=current_business_date_iso(now_factory()),
    )
    metric_catalog = extend_metrics_with_sku_action_metrics(
        extend_metrics_with_weighted_seller_price(
            extend_metrics_with_own_product_capital_metrics(
                extend_metrics_with_proxy_v4(
                    extend_metrics_with_our_wb_cost_metrics(
                        extend_metrics_with_onec_stock_metrics(
                            getattr(runtime.load_current_state(), "metrics_v2", [])
                        )
                    )
                )
            )
        )
    )
    metric_labels_by_source = _build_activity_metric_labels_by_source(
        visible_authenticated_buyer_metrics(extend_metrics_with_card_rating(extend_metrics_with_authenticated_buyer(metric_catalog)))
    )
    activity_surface = _web_vitrina_source_status_not_loaded_activity_surface(
        snapshot_as_of_date=source_status_snapshot_as_of_date,
        snapshot_id=source_status_snapshot_id,
        refreshed_at=str(contract.meta.refreshed_at),
        read_model=str(contract.status_summary.read_model),
        available_dates=group_refresh_available_dates,
        default_refresh_date=group_refresh_default_date,
        metric_labels_by_source=metric_labels_by_source,
        group_last_updated_at=_source_group_last_updated_at_for_runtime_snapshot(
            runtime,
            snapshot_as_of_date=source_status_snapshot_as_of_date,
            fallback_updated_at=str(contract.meta.refreshed_at),
        ),
    )
    if include_source_status:
        try:
            activity_surface = activity_surface_factory(
                snapshot_as_of_date=source_status_snapshot_as_of_date,
                snapshot_id=source_status_snapshot_id,
                refreshed_at=str(contract.meta.refreshed_at),
                read_model=str(contract.status_summary.read_model),
                job_path=job_path,
            )
        except Exception as exc:  # pragma: no cover - bounded fallback
            if _is_ready_snapshot_missing_error(exc):
                activity_surface = _web_vitrina_source_status_missing_snapshot_activity_surface(
                    requested_as_of_date=source_status_snapshot_as_of_date,
                    snapshot_as_of_date=source_status_snapshot_as_of_date,
                    technical_detail=str(exc),
                    now=now_factory(),
                )
            else:
                activity_surface = _empty_web_vitrina_activity_surface(
                    log_message=f"activity surface unavailable: {exc}",
                    upload_message=f"upload summary unavailable: {exc}",
                    update_message=f"update summary unavailable: {exc}",
                )

    page_payload = build_web_vitrina_page_composition(
                page_route=page_route,
                read_route=read_route,
                operator_route=operator_route,
                available_snapshot_dates=available_snapshot_dates,
                selected_as_of_date=as_of_date,
                selected_date_from=selected_date_from,
                selected_date_to=selected_date_to,
                default_date_from=canonical_default_range[0],
                default_date_to=canonical_default_range[1],
                contract=contract,
                view_model=view_model,
                adapter=adapter,
                activity_surface=activity_surface,
                include_table_data=include_table_data,
                metric_catalog=incident_metric_catalog,
                compact_table=table_format == "indexed_cells_v2",
            )
    return _with_page_composition_diagnostics(
        {**page_payload, "health_surface": health_surface_factory()},
        started_perf=page_composition_started_perf,
        include_source_status=include_source_status,
        include_table_data=include_table_data,
    )



def _build_supplier_order_documents_checklist(
    *,
    shipment: Mapping[str, Any],
    financial_documents: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    rows.append(_supplier_order_invoice_document_row(shipment))
    rows.append(_supplier_order_contract_document_row(shipment))
    financial_by_type: dict[str, list[Mapping[str, Any]]] = {}
    for document in financial_documents:
        document_type = str(document.get("document_type") or "").strip()
        if document_type:
            financial_by_type.setdefault(document_type, []).append(document)
    for document_type in SUPPLIER_ORDER_REQUIRED_DOCUMENT_TYPES:
        if document_type in {
            TRADE_DOCUMENT_TYPE_INVOICE,
            TRADE_DOCUMENT_TYPE_CONTRACT,
            CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT,
            FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT,
        }:
            continue
        documents = financial_by_type.get(document_type) or []
        if documents:
            rows.extend(_supplier_order_financial_document_row(item) for item in documents)
        else:
            rows.append(_supplier_order_missing_document_row(document_type))
    rows.extend(
        _supplier_order_financial_document_row(item, required=False)
        for item in financial_by_type.get(
            FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT,
            [],
        )
    )
    known_types = {
        *SUPPLIER_ORDER_REQUIRED_DOCUMENT_TYPES,
        FINANCIAL_DOCUMENT_TYPE_BANK_TRANSFER_APPLICATION,
    }
    for document in financial_documents:
        document_type = str(document.get("document_type") or "").strip()
        if document_type and document_type not in known_types:
            rows.append(_supplier_order_financial_document_row(document, required=False))
    return rows


def _build_supplier_payment_checklist(
    *,
    payment_readiness: Mapping[str, Any],
    payment_documents: Iterable[Mapping[str, Any]],
    payment_fee_blocks: Iterable[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Render actual payment/fee pairs and one future pair without duplicates."""

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    fee_blocks_by_payment = {
        str(item.get("payment_document_id") or ""): dict(item)
        for item in payment_fee_blocks
        if str(item.get("payment_document_id") or "")
    }
    future_fee_block = next(
        (dict(item) for item in payment_fee_blocks if bool(item.get("future"))),
        None,
    )
    for raw in payment_documents:
        row = dict(raw)
        source_status = str(row.get("parse_status") or row.get("status") or "")
        confirmed = source_status in {
            CNY_DOCUMENT_STATUS_POSTED,
            FINANCIAL_DOCUMENT_PARSE_STATUS_PARSED,
            FINANCIAL_DOCUMENT_PARSE_STATUS_CONFIRMED,
        }
        if row.get("invoice_payment_line"):
            confirmed = bool(row.get("payment_counted"))
        document_id = str(row.get("document_id") or "")
        identity = document_id or str(row.get("file_sha256") or "")
        if identity and identity in seen:
            continue
        if identity:
            seen.add(identity)
        row.update(
            {
                "document_type": CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT,
                "document_name": "Оплата поставщику",
                "required": True,
                "is_uploaded": True,
                "status": "uploaded" if confirmed else "needs_review",
                "status_label": "Подтверждено" if confirmed else "Требует проверки",
            }
        )
        rows.append(row)
        fee_block = fee_blocks_by_payment.get(document_id)
        if fee_block is not None:
            rows.append(_supplier_payment_fee_checklist_row(fee_block))
    if bool(payment_readiness.get("complete")):
        if not rows:
            aggregate = _supplier_order_base_document_row(
                CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT,
                required=True,
                is_uploaded=True,
            )
            aggregate.update(
                {
                    "source": "canonical_payment_aggregate",
                    "amount": payment_readiness.get("confirmed_paid"),
                    "currency": str(payment_readiness.get("currency") or "CNY"),
                    "status_label": "Оплачено полностью",
                }
            )
            rows.append(aggregate)
        return rows
    remaining = payment_readiness.get("remaining")
    missing = _supplier_order_missing_document_row(CNY_DOCUMENT_TYPE_SUPPLIER_PAYMENT)
    missing.update(
        {
            "source": "canonical_payment_readiness",
            "amount": remaining,
            "currency": str(payment_readiness.get("currency") or "CNY"),
            "status": (
                "missing"
                if remaining not in (None, 0, 0.0, "0", "0.0")
                else "needs_review"
            ),
            "status_label": (
                "Не оплачено полностью"
                if remaining not in (None, 0, 0.0, "0", "0.0")
                else "Проверить оплату"
            ),
            "warnings": [
                str(item.get("reason_ru") or "")
                for item in payment_readiness.get("blockers") or []
                if str(item.get("reason_ru") or "")
            ],
        }
    )
    rows.append(missing)
    if future_fee_block is not None:
        rows.append(_supplier_payment_fee_checklist_row(future_fee_block))
    return rows


def _supplier_payment_fee_checklist_row(
    block: Mapping[str, Any],
) -> dict[str, Any]:
    future = bool(block.get("future"))
    status = str(block.get("status") or "missing")
    payment_number = str(block.get("payment_number") or "").strip()
    payment_date = str(block.get("payment_date") or "")[:10]
    identity = ""
    if not future:
        identity = (
            (" №" + payment_number if payment_number else "")
            + (" от " + payment_date if payment_date else "")
        )
    name = (
        "Комиссии к следующей оплате"
        if future
        else "Комиссии к оплате" + identity
    )
    fee_line_count = int(block.get("fee_line_count") or 0)
    fee_total = block.get("fee_total")
    fee_currency = str(block.get("fee_currency") or "")
    fee_totals = {
        str(currency): value
        for currency, value in dict(block.get("fee_totals") or {}).items()
        if isinstance(value, (int, float))
    }
    evidence_source = str(block.get("evidence_source") or "")
    if status == "complete":
        if evidence_source == "audited_zero_fee":
            status_label = "Комиссии отсутствуют · подтверждено"
        else:
            total_label = " + ".join(
                f"{value:g} {currency}"
                for currency, value in sorted(fee_totals.items())
            )
            status_label = (
                f"{fee_line_count} стр. · {total_label}"
                if total_label
                else f"{fee_line_count} стр."
            )
    elif status == "needs_review":
        status_label = "Требует привязки/проверки"
    else:
        status_label = "Не загружены"
    return {
        **_supplier_order_base_document_row(
            "payment_fee_block",
            required=True,
            is_uploaded=status == "complete",
            parse_status=(
                FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW
                if status == "needs_review"
                else ""
            ),
        ),
        "document_name": name,
        "source": "canonical_payment_fee_block",
        "allocation_comment": block.get("allocation_comment", ""),
        "payment_document_id": str(block.get("payment_document_id") or ""),
        "document_number": payment_number,
        "document_date": payment_date,
        "amount": fee_total,
        "currency": fee_currency,
        "fee_totals": fee_totals,
        "status": "uploaded" if status == "complete" else status,
        "status_label": status_label,
        "warnings": [str(block.get("blocker") or "")] if block.get("blocker") else [],
        "payment_fee_block": dict(block),
        "document_action": {
            "enabled": bool(block.get("can_confirm_zero_fee")) and not future,
            "kind": "confirm_zero_fee" if not future else "none",
            "label": "Комиссии отсутствуют" if not future else "",
            "reason": (
                ""
                if bool(block.get("can_confirm_zero_fee")) and not future
                else "Подтверждение доступно только для существующего платежа без завершённого блока комиссий."
            ),
        },
    }


def _supplier_order_invoice_document_row(shipment: Mapping[str, Any]) -> dict[str, Any]:
    is_uploaded = bool(shipment.get("invoice_download_path") or shipment.get("invoice_document_id"))
    metadata = shipment.get("metadata") if isinstance(shipment.get("metadata"), Mapping) else {}
    return {
        **_supplier_order_base_document_row(TRADE_DOCUMENT_TYPE_INVOICE, required=True, is_uploaded=is_uploaded),
        "source": "trade_document",
        "document_id": str(shipment.get("invoice_document_id") or ""),
        "document_number": str(shipment.get("invoice_no") or metadata.get("invoice_no") or ""),
        "document_date": str(shipment.get("invoice_date") or metadata.get("invoice_date") or ""),
        "counterparty": str(shipment.get("supplier_name") or metadata.get("supplier_name") or ""),
        "amount": shipment.get("invoice_amount_total") if shipment.get("invoice_amount_total") is not None else metadata.get("declared_invoice_total"),
        "currency": str(shipment.get("currency") or metadata.get("currency") or ""),
        "download_path": str(shipment.get("invoice_download_path") or ""),
        "file_sha256": str(
            shipment.get("invoice_file_sha256") or shipment.get("source_file_sha256") or ""
        ),
    }


def _supplier_order_contract_document_row(shipment: Mapping[str, Any]) -> dict[str, Any]:
    is_uploaded = bool(shipment.get("contract_download_path") or shipment.get("contract_document_id"))
    metadata = shipment.get("metadata") if isinstance(shipment.get("metadata"), Mapping) else {}
    return {
        **_supplier_order_base_document_row(TRADE_DOCUMENT_TYPE_CONTRACT, required=True, is_uploaded=is_uploaded),
        "source": "trade_document",
        "document_id": str(shipment.get("contract_document_id") or ""),
        "document_number": str(shipment.get("contract_no") or metadata.get("contract_no") or ""),
        "document_date": str(shipment.get("contract_date") or metadata.get("contract_date") or ""),
        "counterparty": str(shipment.get("supplier_name") or metadata.get("supplier_name") or ""),
        "amount": None,
        "currency": "",
        "download_path": str(shipment.get("contract_download_path") or ""),
        "file_sha256": str(shipment.get("contract_file_sha256") or ""),
    }


def _supplier_order_financial_document_row(
    document: Mapping[str, Any],
    *,
    required: bool = True,
) -> dict[str, Any]:
    document_type = str(document.get("document_type") or "").strip()
    parse_status = str(document.get("parse_status") or "")
    normalized = dict(document.get("normalized_parse") or {})
    order_match_warnings = _string_list(document.get("order_match_warnings") or normalized.get("order_match_warnings"))
    warnings = _dedupe_strings([*_string_list(document.get("warnings")), *order_match_warnings])
    row = _supplier_order_base_document_row(
        document_type,
        required=required,
        is_uploaded=True,
        parse_status=parse_status,
    )
    amount = document.get("total_amount_rub") if document.get("total_amount_rub") is not None else document.get("total_amount")
    row.update(
        {
            "source": "financial_document",
            "document_id": str(document.get("document_id") or ""),
            "document_number": str(document.get("document_number") or ""),
            "document_date": str(document.get("document_date") or ""),
            "counterparty": str(document.get("vendor") or ""),
            "amount": amount,
            "currency": "RUB" if document.get("total_amount_rub") is not None else str(document.get("currency") or ""),
            "download_path": str(document.get("download_path") or ""),
            "file_original_name": str(
                document.get("file_original_name") or document.get("original_filename") or ""
            ),
            "file_sha256": str(document.get("file_sha256") or ""),
            "parse_status": parse_status,
            "warnings": warnings,
            "errors": list(document.get("errors") or []),
            "normalized_parse": normalized,
            "order_match_status": str(document.get("order_match_status") or normalized.get("order_match_status") or ""),
            "order_match_reasons": _string_list(document.get("order_match_reasons") or normalized.get("order_match_reasons")),
            "order_match_warnings": order_match_warnings,
            "matched_contract_number": str(document.get("matched_contract_number") or normalized.get("matched_contract_number") or ""),
            "matched_contract_date": str(document.get("matched_contract_date") or normalized.get("matched_contract_date") or ""),
        }
    )
    if row["order_match_status"] in {"needs_review", "mismatch"} and row["status"] == "uploaded":
        row["status"] = "needs_review"
        row["status_label"] = _supplier_order_document_status_label(row["status"])
    if document_type == FINANCIAL_DOCUMENT_TYPE_BANK_FEE_STATEMENT:
        if (
            row["status"] == "uploaded"
            and not bank_fee_statement_import_is_complete(document)
        ):
            row["status"] = "needs_review"
            row["status_label"] = _supplier_order_document_status_label(row["status"])
    return row


def _supplier_order_missing_document_row(document_type: str) -> dict[str, Any]:
    return _supplier_order_base_document_row(document_type, required=True, is_uploaded=False)


def _supplier_order_base_document_row(
    document_type: str,
    *,
    required: bool,
    is_uploaded: bool,
    parse_status: str = "",
) -> dict[str, Any]:
    status = _supplier_order_document_status(is_uploaded=is_uploaded, parse_status=parse_status)
    return {
        "document_type": document_type,
        "document_name": SUPPLIER_ORDER_DOCUMENT_LABELS_RU.get(document_type, document_type or "Документ"),
        "required": bool(required),
        "is_uploaded": bool(is_uploaded),
        "status": status,
        "status_label": _supplier_order_document_status_label(status),
        "source": "",
        "document_id": "",
        "document_number": "",
        "document_date": "",
        "counterparty": "",
        "amount": None,
        "currency": "",
        "download_path": "",
        "parse_status": parse_status,
        "warnings": [],
        "errors": [],
    }


def _supplier_order_document_status(*, is_uploaded: bool, parse_status: str = "") -> str:
    if not is_uploaded:
        return "missing"
    if parse_status == FINANCIAL_DOCUMENT_PARSE_STATUS_PARSE_ERROR:
        return "error"
    if parse_status in {FINANCIAL_DOCUMENT_PARSE_STATUS_NEEDS_REVIEW, FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED}:
        return "needs_review"
    return "uploaded"


def _supplier_order_document_status_label(status: str) -> str:
    return {
        "uploaded": "Загружен",
        "missing": "Не загружен",
        "needs_review": "Проверить",
        "error": "Ошибка",
    }.get(status, status or "-")


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item or "").strip()]


def _dedupe_strings(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _supplier_order_documents_archive_path(shipment_id: str, filename: str) -> str:
    return f"/v1/sheet-vitrina-v1/supply/supplier-shipments/{shipment_id}/documents/{filename}"


def _customs_goods_items(normalized: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [dict(item) for item in normalized.get("goods_items") or [] if isinstance(item, Mapping)]


def _customs_annex_items(normalized: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [dict(item) for item in normalized.get("annex_items") or [] if isinstance(item, Mapping)]


def _complete_customs_goods_item_count(items: Iterable[Mapping[str, Any]]) -> int:
    return sum(
        1
        for item in items
        if item.get("quantity") not in (None, "") and str(item.get("unit") or "").strip()
    )


def _customs_goods_item_boundary(items: Iterable[Mapping[str, Any]]) -> tuple[str, ...]:
    return tuple(str(item.get("position_number") or "").strip() for item in items)


class SupplierAccountingPackageBlockedError(ValueError):
    """Controlled fail-closed result: no accounting ZIP may be returned."""

    def __init__(self, diagnostics: Mapping[str, Any]) -> None:
        self.diagnostics = dict(diagnostics)
        matched = int(self.diagnostics.get("matched") or 0)
        total = int(self.diagnostics.get("dt_row_count") or 0)
        super().__init__(f"Пакет для бухгалтерии не сформирован: сопоставлено {matched} из {total} строк.")


def _refresh_customs_goods_items_for_package(
    *,
    generation_row: dict[str, Any],
    file_bytes: bytes,
    filename: str,
    customs_parser: Callable[[bytes, str], Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """Read-only refresh package evidence without persisting parser state."""

    normalized = dict(generation_row.get("normalized_parse") or {})
    existing_items = _customs_goods_items(normalized)
    existing_complete = _complete_customs_goods_item_count(existing_items)
    existing_annex_items = _customs_annex_items(normalized)
    if (
        existing_items
        and existing_complete == len(existing_items)
        and existing_annex_items
        and str(normalized.get("annex_items_parser_version") or "") == DT_ANNEX_ITEMS_PARSER_VERSION
        and normalized.get("annex_parent_positions_complete") is True
    ):
        return generation_row
    reparsed = (
        customs_parser(file_bytes, filename)
        if customs_parser is not None
        else parse_financial_document_pdf(file_bytes, filename=filename)
    )
    reparsed_normalized = dict(reparsed.get("normalized_parse") or {})
    reparsed_items = _customs_goods_items(reparsed_normalized)
    reparsed_annex_items = _customs_annex_items(reparsed_normalized)
    reparsed_complete = _complete_customs_goods_item_count(reparsed_items)
    same_item_boundary = (
        not existing_items
        or _customs_goods_item_boundary(reparsed_items) == _customs_goods_item_boundary(existing_items)
    )
    if not reparsed_items or not same_item_boundary:
        return generation_row
    if reparsed_complete > existing_complete:
        normalized["goods_items"] = reparsed_items
        normalized["goods_item_count"] = len(reparsed_items)
        if reparsed_normalized.get("goods_items_parser_version"):
            normalized["goods_items_parser_version"] = reparsed_normalized["goods_items_parser_version"]
    if reparsed_annex_items:
        normalized["annex_items"] = reparsed_annex_items
        for key in (
            "annex_item_count",
            "annex_quantity_total",
            "annex_quantity_conserved",
            "annex_parent_position_count",
            "annex_parent_positions_complete",
            "annex_items_parser_version",
        ):
            if key in reparsed_normalized:
                normalized[key] = reparsed_normalized[key]
    generation_row["normalized_parse"] = normalized
    return generation_row


def _build_supplier_order_documents_archive(
    payload: Mapping[str, Any],
    *,
    package_type: str,
    file_loader: Callable[[Mapping[str, Any]], tuple[bytes, str, str]],
    nomenclature_items: Iterable[Mapping[str, Any]] = (),
    customs_parser: Callable[[bytes, str], Mapping[str, Any]] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    required_types = {
        "logistics": SUPPLIER_ORDER_LOGISTICS_PACKAGE_DOCUMENT_TYPES,
        "accounting": SUPPLIER_ORDER_ACCOUNTING_PACKAGE_DOCUMENT_TYPES,
    }.get(package_type, SUPPLIER_ORDER_REQUIRED_DOCUMENT_TYPES)
    candidates = [
        *list(payload.get("required_documents") or []),
        *list(payload.get("documents") or []),
    ]
    rows: list[dict[str, Any]] = []
    seen_rows: set[tuple[str, str]] = set()
    seen_all_file_hashes: set[str] = set()
    for raw in candidates:
        if not isinstance(raw, Mapping):
            continue
        item = dict(raw)
        document_type = str(item.get("document_type") or "")
        if "is_uploaded" not in item and str(item.get("document_id") or ""):
            item["is_uploaded"] = (
                str(item.get("parse_status") or item.get("status") or "")
                != FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
            )
        item.setdefault(
            "document_name",
            SUPPLIER_ORDER_DOCUMENT_LABELS_RU.get(document_type, document_type),
        )
        if package_type in {"logistics", "accounting"} and document_type not in required_types:
            continue
        if package_type not in {"logistics", "accounting"} and not bool(item.get("required")) and not bool(item.get("is_uploaded")):
            continue
        if (
            package_type == "accounting"
            and str(item.get("parse_status") or "").strip().lower()
            == FINANCIAL_DOCUMENT_PARSE_STATUS_EXCLUDED
        ):
            continue
        identity = (document_type, str(item.get("document_id") or "missing"))
        if identity in seen_rows:
            continue
        file_hash = str(item.get("file_sha256") or "").strip().lower()
        if package_type not in {"logistics", "accounting"} and file_hash and file_hash in seen_all_file_hashes:
            continue
        seen_rows.add(identity)
        if file_hash:
            seen_all_file_hashes.add(file_hash)
        rows.append(item)
    type_order = {document_type: index for index, document_type in enumerate(required_types)}
    rows.sort(
        key=lambda item: (
            type_order.get(str(item.get("document_type") or ""), len(type_order)),
            str(item.get("document_date") or ""),
            str(item.get("document_number") or ""),
            str(item.get("document_id") or ""),
            str(item.get("file_original_name") or ""),
        )
    )
    if package_type == "accounting":
        return _build_strict_supplier_accounting_archive(
            payload,
            rows=rows,
            file_loader=file_loader,
            nomenclature_items=nomenclature_items,
            customs_parser=customs_parser,
        )
    uploaded_rows = [item for item in rows if bool(item.get("is_uploaded"))]
    expected: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for document_type in required_types:
        matching = [item for item in uploaded_rows if str(item.get("document_type") or "") == document_type]
        if matching:
            for index, row in enumerate(matching, start=1):
                expected.append(_package_expected_item(row, index=index, kind="document"))
        else:
            item = {
                "expected_key": f"document:{document_type}:missing",
                "kind": "document",
                "document_type": document_type,
                "document_name": SUPPLIER_ORDER_DOCUMENT_LABELS_RU.get(document_type, document_type),
                "document_id": "",
            }
            expected.append(item)
            missing.append(item)
    for row in uploaded_rows:
        if str(row.get("document_type") or "") not in required_types:
            expected.append(_package_expected_item(row, index=1, kind="document"))
    included: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    generated_files: list[dict[str, Any]] = []
    warnings: list[str] = []
    missing_required_types = sorted({str(item.get("document_type") or "") for item in missing if item.get("kind") == "document"})
    if missing_required_types:
        warnings.append(
            "Missing required document(s): "
            + ", ".join(SUPPLIER_ORDER_DOCUMENT_LABELS_RU.get(item, item) for item in missing_required_types)
        )
    used_names: set[str] = set()
    archive_entries: list[tuple[str, bytes]] = []
    for row in uploaded_rows:
        expected_item = next(
            item for item in expected
            if item.get("kind") == "document"
            and str(item.get("document_id") or "") == str(row.get("document_id") or "")
            and str(item.get("document_type") or "") == str(row.get("document_type") or "")
        )
        try:
            file_bytes, filename, content_type = file_loader(row)
            if not file_bytes:
                raise ValueError("loaded file is empty")
            expected_sha256 = str(row.get("file_sha256") or "").removeprefix("sha256:").strip().lower()
            actual_sha256 = hashlib.sha256(file_bytes).hexdigest()
            if expected_sha256 and actual_sha256 != expected_sha256:
                raise ValueError("loaded file checksum does not match stored upload evidence")
        except Exception as exc:
            failure = {**expected_item, "reason": str(exc)}
            failed.append(failure)
            warnings.append(f"{row.get('document_name') or row.get('document_type')}: {exc}")
            continue
        archive_name = _unique_archive_name(used_names, _archive_document_filename(row, filename))
        archive_entries.append((archive_name, file_bytes))
        included.append(
            {
                **expected_item,
                "archive_name": archive_name,
                "source_filename": filename,
                "content_type": content_type,
                "status": row.get("status") or "",
                "order_match_status": row.get("order_match_status") or "",
                "warnings": _string_list(row.get("warnings")),
                "size_bytes": len(file_bytes),
                "sha256": "sha256:" + hashlib.sha256(file_bytes).hexdigest(),
            }
        )
        for warning in _string_list(row.get("warnings")):
            warnings.append(f"{row.get('document_name') or row.get('document_type')}: {warning}")

    final_status = "error" if failed else "partial" if missing else "complete"
    receipt = {
        "contract_name": "sheet_vitrina_v1_supplier_order_documents_package_receipt",
        "status": final_status,
        "package_type": package_type,
        "supplier_order_id": payload.get("supplier_order_id") or "",
        "required_document_types": list(required_types),
        "expected": expected,
        "uploaded": [
            _package_expected_item(row, index=index, kind="document")
            for index, row in enumerate(uploaded_rows, start=1)
        ],
        "included": included,
        "missing": missing,
        "failed": failed,
        "warnings": _dedupe_strings(warnings),
        "generated_files": generated_files,
        "requires_review": False,
        "review_message": "",
        "counts": {
            "expected": len(expected),
            "uploaded": len(uploaded_rows),
            "included": len(included),
            "missing": len(missing),
            "failed": len(failed),
            "warnings": len(_dedupe_strings(warnings)),
            "generated_files": len(generated_files),
        },
        "generated_at": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
    }
    manifest = {
        **receipt,
        "contract_name": "sheet_vitrina_v1_supplier_order_documents_package_manifest",
        "missing_required_types": missing_required_types,
    }
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for archive_name, body in archive_entries:
            archive.writestr(archive_name, body)
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    archive_bytes = buffer.getvalue()
    _validate_supplier_order_package_archive(archive_bytes, manifest)
    return archive_bytes, receipt


def _build_strict_supplier_accounting_archive(
    payload: Mapping[str, Any],
    *,
    rows: Iterable[Mapping[str, Any]],
    file_loader: Callable[[Mapping[str, Any]], tuple[bytes, str, str]],
    nomenclature_items: Iterable[Mapping[str, Any]],
    customs_parser: Callable[[bytes, str], Mapping[str, Any]] | None,
) -> tuple[bytes, dict[str, Any]]:
    rows = [dict(item) for item in rows]
    uploaded_rows = [item for item in rows if bool(item.get("is_uploaded"))]
    expected: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for document_type in SUPPLIER_ORDER_ACCOUNTING_PACKAGE_DOCUMENT_TYPES:
        matching_rows = [item for item in uploaded_rows if str(item.get("document_type") or "") == document_type]
        if matching_rows:
            for index, row in enumerate(matching_rows, start=1):
                expected.append(_package_expected_item(row, index=index, kind="document"))
        else:
            missing_item = {
                "expected_key": f"document:{document_type}:missing",
                "kind": "document",
                "document_type": document_type,
                "document_name": SUPPLIER_ORDER_DOCUMENT_LABELS_RU.get(document_type, document_type),
                "document_id": "",
            }
            expected.append(missing_item)
            missing.append(missing_item)
    customs_rows = [
        item for item in uploaded_rows
        if str(item.get("document_type") or "") == FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION
    ]
    for index, row in enumerate(customs_rows, start=1):
        expected.append(_package_expected_item(row, index=index, kind="generated_customs_breakdown"))
    if not customs_rows:
        generated_missing = {
            "expected_key": "generated:customs_declaration_breakdown_xlsx:missing",
            "kind": "generated_customs_breakdown",
            "document_type": "customs_declaration_breakdown_xlsx",
            "document_name": "Расшифровка ДТ",
            "document_id": "",
        }
        expected.append(generated_missing)
        missing.append(generated_missing)

    loaded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for row in uploaded_rows:
        expected_item = next(
            item for item in expected
            if item.get("kind") == "document"
            and str(item.get("document_id") or "") == str(row.get("document_id") or "")
            and str(item.get("document_type") or "") == str(row.get("document_type") or "")
        )
        try:
            file_bytes, filename, content_type = file_loader(row)
            if not file_bytes:
                raise ValueError("loaded file is empty")
            expected_sha256 = str(row.get("file_sha256") or "").removeprefix("sha256:").strip().lower()
            actual_sha256 = hashlib.sha256(file_bytes).hexdigest()
            if expected_sha256 and actual_sha256 != expected_sha256:
                raise ValueError("loaded file checksum does not match stored upload evidence")
            loaded.append({
                "row": row,
                "expected": expected_item,
                "body": file_bytes,
                "filename": filename,
                "content_type": content_type,
                "sha256": actual_sha256,
            })
        except Exception as exc:
            failed.append({**expected_item, "reason": str(exc)})

    shipment = dict(payload.get("shipment") or {})
    shipment_lines = [dict(item) for item in shipment.get("lines") or shipment.get("product_lines") or []]
    identity_blockers = _supplier_accounting_invoice_identity_blockers(
        shipment=shipment,
        invoice_rows=[item for item in uploaded_rows if str(item.get("document_type") or "") == TRADE_DOCUMENT_TYPE_INVOICE],
        loaded=loaded,
    )
    generation_rows: list[dict[str, Any]] = []
    for index, item in enumerate(
        [entry for entry in loaded if str(entry["row"].get("document_type") or "") == FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION],
        start=1,
    ):
        generation_row = _refresh_customs_goods_items_for_package(
            generation_row=dict(item["row"]),
            file_bytes=item["body"],
            filename=item["filename"],
            customs_parser=customs_parser,
        )
        generation_row["_customs_document_key"] = f"dt:{index}"
        generation_rows.append(generation_row)

    matching = reconcile_customs_accounting_package(
        customs_documents=generation_rows,
        shipment=shipment,
        shipment_lines=shipment_lines,
        nomenclature_items=nomenclature_items,
    )
    assembly_blockers = [*matching.get("blocker_reasons", []), *identity_blockers]
    if missing:
        assembly_blockers.append({
            "code": "required_accounting_documents_missing",
            "message": "Не загружены обязательные документы бухгалтерского пакета.",
        })
    if failed:
        assembly_blockers.append({
            "code": "accounting_source_file_unreadable",
            "message": "Один из исходных документов не удалось прочитать или проверить.",
        })
    matching["blocker_reasons"] = _dedupe_package_blockers(assembly_blockers)
    matching["package_ready"] = not matching["blocker_reasons"]
    matching["requires_review"] = not matching["package_ready"]
    matching["reconciliation_status"] = "ready" if matching["package_ready"] else "blocked"
    if not matching["package_ready"]:
        raise SupplierAccountingPackageBlockedError(
            _supplier_accounting_blocked_diagnostics(
                matching,
                missing=missing,
                failed=failed,
            )
        )

    used_names: set[str] = set()
    archive_entries: list[tuple[str, bytes]] = []
    included: list[dict[str, Any]] = []
    generated_files: list[dict[str, Any]] = []
    loaded_customs_by_id = {
        str(item["row"].get("document_id") or ""): item
        for item in loaded
        if str(item["row"].get("document_type") or "") == FINANCIAL_DOCUMENT_TYPE_CUSTOMS_DECLARATION
    }
    for item in loaded:
        row = item["row"]
        archive_name = _unique_archive_name(used_names, _archive_document_filename(row, item["filename"]))
        archive_entries.append((archive_name, item["body"]))
        included.append({
            **item["expected"],
            "archive_name": archive_name,
            "source_filename": item["filename"],
            "content_type": item["content_type"],
            "status": row.get("status") or "",
            "order_match_status": row.get("order_match_status") or "",
            "warnings": _string_list(row.get("warnings")),
            "size_bytes": len(item["body"]),
            "sha256": "sha256:" + item["sha256"],
        })
    for index, generation_row in enumerate(generation_rows, start=1):
        document_id = str(generation_row.get("document_id") or "")
        source = loaded_customs_by_id[document_id]
        generated_expected = next(
            item for item in expected
            if item.get("kind") == "generated_customs_breakdown"
            and str(item.get("document_id") or "") == document_id
        )
        try:
            workbook_bytes, workbook_filename, generation_receipt = build_customs_breakdown_xlsx(
                customs_document=generation_row,
                shipment=shipment,
                shipment_lines=shipment_lines,
                nomenclature_items=nomenclature_items,
                matching_override=matching,
                customs_document_key=f"dt:{index}",
            )
        except Exception as exc:
            blocked_matching = dict(matching)
            blocked_matching["blocker_reasons"] = _dedupe_package_blockers([
                *matching.get("blocker_reasons", []),
                {
                    "code": "accounting_workbook_readback_failed",
                    "message": "Расшифровка ДТ не прошла обязательную проверку workbook readback.",
                    "document": f"dt:{index}",
                },
            ])
            raise SupplierAccountingPackageBlockedError(
                _supplier_accounting_blocked_diagnostics(blocked_matching, missing=(), failed=())
            ) from exc
        workbook_archive_name = _unique_archive_name(used_names, workbook_filename)
        archive_entries.append((workbook_archive_name, workbook_bytes))
        generated_item = {
            **generated_expected,
            "archive_name": workbook_archive_name,
            "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "size_bytes": len(workbook_bytes),
            "sha256": "sha256:" + hashlib.sha256(workbook_bytes).hexdigest(),
            "status": "generated",
            "validation": generation_receipt,
            "requires_review": False,
            "source_sha256": "sha256:" + source["sha256"],
        }
        generated_files.append(generated_item)
        included.append(generated_item)

    receipt = {
        "contract_name": "sheet_vitrina_v1_supplier_order_documents_package_receipt",
        "status": "complete",
        "package_type": "accounting",
        "supplier_order_id": payload.get("supplier_order_id") or "",
        "required_document_types": list(SUPPLIER_ORDER_ACCOUNTING_PACKAGE_DOCUMENT_TYPES),
        "expected": expected,
        "uploaded": [
            _package_expected_item(row, index=index, kind="document")
            for index, row in enumerate(uploaded_rows, start=1)
        ],
        "included": included,
        "missing": [],
        "failed": [],
        "warnings": [],
        "generated_files": generated_files,
        "requires_review": False,
        "review_message": "",
        "accounting_reconciliation": {key: value for key, value in matching.items() if key != "rows"},
        "counts": {
            "expected": len(expected),
            "uploaded": len(uploaded_rows),
            "included": len(included),
            "missing": 0,
            "failed": 0,
            "warnings": 0,
            "generated_files": len(generated_files),
        },
        "generated_at": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
    }
    manifest = {
        **receipt,
        "contract_name": "sheet_vitrina_v1_supplier_order_documents_package_manifest",
        "missing_required_types": [],
    }
    try:
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for archive_name, body in archive_entries:
                archive.writestr(archive_name, body)
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        archive_bytes = buffer.getvalue()
        _validate_supplier_order_package_archive(archive_bytes, manifest)
    except Exception as exc:
        blocked_matching = dict(matching)
        blocked_matching["blocker_reasons"] = _dedupe_package_blockers([
            *matching.get("blocker_reasons", []),
            {
                "code": "accounting_zip_manifest_readback_failed",
                "message": "Бухгалтерский ZIP не прошёл проверку состава, размеров и SHA-256.",
            },
        ])
        raise SupplierAccountingPackageBlockedError(
            _supplier_accounting_blocked_diagnostics(blocked_matching, missing=(), failed=())
        ) from exc
    return archive_bytes, receipt


def _supplier_accounting_invoice_identity_blockers(
    *,
    shipment: Mapping[str, Any],
    invoice_rows: Iterable[Mapping[str, Any]],
    loaded: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    blockers: list[dict[str, Any]] = []
    shipment_header = (
        dict(shipment.get("header") or {})
        if isinstance(shipment.get("header"), Mapping)
        else dict(shipment)
    )
    invoice_rows = [dict(item) for item in invoice_rows]
    loaded_invoice = [
        item for item in loaded
        if str(item.get("row", {}).get("document_type") or "") == TRADE_DOCUMENT_TYPE_INVOICE
    ]
    if len(invoice_rows) != 1 or len(loaded_invoice) != 1:
        blockers.append({"code": "linked_invoice_not_unique", "message": "Связанный Invoice отсутствует или неоднозначен."})
        return blockers
    invoice = invoice_rows[0]
    if str(invoice.get("document_id") or "") != str(shipment_header.get("invoice_document_id") or ""):
        blockers.append({"code": "linked_invoice_identity_mismatch", "message": "Связанный Invoice не соответствует текущему заказу."})
    shipment_sha = str(shipment_header.get("source_file_sha256") or "").removeprefix("sha256:").strip().lower()
    row_sha = str(invoice.get("file_sha256") or "").removeprefix("sha256:").strip().lower()
    loaded_sha = str(loaded_invoice[0].get("sha256") or "").strip().lower()
    if not shipment_sha or not row_sha or shipment_sha != row_sha or row_sha != loaded_sha:
        blockers.append({"code": "linked_invoice_source_hash_mismatch", "message": "Хеш связанного Invoice расходится с shipment source."})
    if str(shipment_header.get("match_status") or "") != "all_matched" or shipment_header.get("errors"):
        blockers.append({"code": "invoice_order_identity_not_confirmed", "message": "Invoice/order identity находится в ошибочном или неоднозначном состоянии."})
    if str(invoice.get("document_number") or "").strip() != str(shipment_header.get("invoice_no") or "").strip():
        blockers.append({"code": "invoice_number_mismatch", "message": "Номер связанного Invoice не совпал с заказом."})
    return blockers


def _supplier_accounting_blocked_diagnostics(
    matching: Mapping[str, Any],
    *,
    missing: Iterable[Mapping[str, Any]],
    failed: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    blockers = [
        dict(item)
        for item in matching.get("blocker_reasons") or []
        if isinstance(item, Mapping)
    ][:50]
    matched = int(matching.get("matched_count") or 0)
    dt_rows = int(matching.get("dt_annex_row_count") or 0)
    detail_message = ""
    if matching.get("dt_quantity_total") != matching.get("invoice_product_quantity_total"):
        detail_message = (
            "Количество не совпало: ДТ "
            f"{matching.get('dt_quantity_total') or '—'}, Invoice {matching.get('invoice_product_quantity_total') or '—'}."
        )
    return {
        "contract_name": "sheet_vitrina_v1_supplier_accounting_package_blocked",
        "status": "blocked",
        "error": f"Пакет для бухгалтерии не сформирован: сопоставлено {matched} из {dt_rows} строк.",
        "detail": detail_message,
        "invoice_product_row_count": int(matching.get("invoice_product_row_count") or 0),
        "dt_row_count": dt_rows,
        "invoice_product_quantity_total": matching.get("invoice_product_quantity_total"),
        "dt_quantity_total": matching.get("dt_quantity_total"),
        "matched": matched,
        "ambiguous": int(matching.get("ambiguous_count") or 0),
        "unmatched": int(matching.get("unmatched_count") or 0),
        "invoice_product_lines_covered": int(matching.get("invoice_product_lines_covered") or 0),
        "invoice_product_line_count": int(matching.get("invoice_product_line_count") or 0),
        "per_owner_quantity_reconciled": bool(matching.get("per_owner_quantity_reconciled")),
        "blocker_reasons": blockers,
        "missing": [str(item.get("document_type") or "") for item in missing],
        "failed": [str(item.get("document_type") or "") for item in failed],
        "matching_policy_version": matching.get("matching_policy_version"),
        "reconciliation_version": matching.get("reconciliation_version"),
        "requires_review": True,
    }


def _dedupe_package_blockers(blockers: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in blockers:
        item = dict(raw)
        key = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _package_expected_item(
    row: Mapping[str, Any],
    *,
    index: int,
    kind: str,
) -> dict[str, Any]:
    document_type = str(row.get("document_type") or "")
    document_id = str(row.get("document_id") or "")
    key_prefix = "generated" if kind == "generated_customs_breakdown" else "document"
    key_type = "customs_declaration_breakdown_xlsx" if kind == "generated_customs_breakdown" else document_type
    return {
        "expected_key": f"{key_prefix}:{key_type}:{document_id or index}",
        "kind": kind,
        "document_type": key_type,
        "document_name": (
            "Расшифровка ДТ"
            if kind == "generated_customs_breakdown"
            else str(row.get("document_name") or SUPPLIER_ORDER_DOCUMENT_LABELS_RU.get(document_type, document_type))
        ),
        "document_id": document_id,
    }


def _validate_supplier_order_package_archive(
    archive_bytes: bytes,
    manifest: Mapping[str, Any],
) -> None:
    with zipfile.ZipFile(BytesIO(archive_bytes), "r") as archive:
        names = archive.namelist()
        if names.count("manifest.json") != 1:
            raise ValueError("package must contain exactly one manifest.json")
        included = list(manifest.get("included") or [])
        expected_names = [str(item.get("archive_name") or "") for item in included]
        if sorted(name for name in names if name != "manifest.json") != sorted(expected_names):
            raise ValueError("package files do not match manifest included entries")
        for item in included:
            archive_name = str(item.get("archive_name") or "")
            body = archive.read(archive_name)
            if len(body) != int(item.get("size_bytes") or -1):
                raise ValueError(f"package member size mismatch: {archive_name}")
            if "sha256:" + hashlib.sha256(body).hexdigest() != str(item.get("sha256") or ""):
                raise ValueError(f"package member checksum mismatch: {archive_name}")
            if str(item.get("kind") or "") == "generated_customs_breakdown":
                generation = dict(item.get("validation") or {})
                workbook_validation = validate_customs_breakdown_workbook(
                    body,
                    expected_row_count=int(generation.get("workbook_row_count") or 0),
                    expected_quantity_total=generation.get("workbook_quantity_total"),
                    require_owned_fields=True,
                    expected_controls=generation,
                )
                if not workbook_validation.get("valid"):
                    raise ValueError(
                        "generated customs workbook failed ZIP readback: "
                        + "; ".join(workbook_validation.get("errors") or [])
                    )
        parsed_manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        if parsed_manifest.get("included") != included:
            raise ValueError("package manifest readback differs from assembly receipt")


def _archive_document_filename(row: Mapping[str, Any], source_filename: str) -> str:
    document_type = _safe_archive_part(str(row.get("document_type") or "document"))
    number = _safe_archive_part(str(row.get("document_number") or row.get("document_id") or ""))
    original = _safe_archive_filename(source_filename or "document.bin")
    prefix = document_type + (f"_{number}" if number else "")
    return f"{prefix}__{original}"


def _unique_archive_name(used_names: set[str], filename: str) -> str:
    candidate = filename
    index = 2
    while candidate in used_names:
        path = Path(filename)
        candidate = f"{path.stem}-{index}{path.suffix}"
        index += 1
    used_names.add(candidate)
    return candidate


def _safe_archive_filename(value: str) -> str:
    name = str(value or "").strip() or "documents.zip"
    safe = re.sub(r"[^A-Za-z0-9А-Яа-яЁё._()-]+", "_", name)
    safe = re.sub(r"_+", "_", safe).strip("._")
    return safe or "documents.zip"


def _safe_archive_part(value: str) -> str:
    safe = _safe_archive_filename(value)
    return safe[:80] if len(safe) > 80 else safe


def _run_promo_artifact_light_gc_after_refresh(
    *,
    runtime_dir: Path,
    refresh_diagnostics: dict[str, Any],
    runner: PromoArtifactGcRunner,
    emit: OperatorLogEmitter,
) -> dict[str, Any]:
    protected_run_dirs = _promo_artifact_gc_protected_run_dirs(refresh_diagnostics)
    try:
        summary = runner(
            runtime_dir=runtime_dir,
            current_run_dirs=protected_run_dirs,
        )
        if not isinstance(summary, Mapping):
            summary = {
                "policy_name": "promo_refresh_light_gc_v1",
                "status": "warning",
                "warning": "gc_runner_returned_non_mapping_summary",
                "deleted_count": 0,
                "freed_bytes": 0,
                "skipped_count": 0,
                "skip_reasons": {},
                "duration_ms": None,
            }
    except Exception as exc:
        summary = {
            "policy_name": "promo_refresh_light_gc_v1",
            "status": "warning",
            "warning": f"{type(exc).__name__}: {exc}",
            "deleted_count": 0,
            "freed_bytes": 0,
            "skipped_count": 0,
            "skip_reasons": {},
            "duration_ms": None,
        }
    normalized = dict(summary)
    normalized.setdefault("policy_name", "promo_refresh_light_gc_v1")
    normalized.setdefault("status", "warning")
    normalized.setdefault("warning", "")
    normalized.setdefault("deleted_count", 0)
    normalized.setdefault("freed_bytes", 0)
    normalized.setdefault("skipped_count", 0)
    normalized.setdefault("skip_reasons", {})
    normalized["protected_run_dirs"] = protected_run_dirs
    refresh_diagnostics["promo_artifact_gc"] = normalized
    emit(
        _format_log_event(
            "promo_artifact_gc_finish",
            cycle="refresh",
            policy_name=normalized.get("policy_name"),
            status=normalized.get("status"),
            warning=normalized.get("warning"),
            deleted_count=normalized.get("deleted_count"),
            freed_bytes=normalized.get("freed_bytes"),
            skipped_count=normalized.get("skipped_count"),
            skip_reasons=json.dumps(normalized.get("skip_reasons") or {}, ensure_ascii=False, sort_keys=True),
            duration_ms=normalized.get("duration_ms"),
        )
    )
    return normalized


def _promo_artifact_gc_protected_run_dirs(refresh_diagnostics: Mapping[str, Any]) -> list[str]:
    protected: list[str] = []
    source_slots = refresh_diagnostics.get("source_slots")
    if not isinstance(source_slots, list):
        return protected
    for slot in source_slots:
        if not isinstance(slot, Mapping):
            continue
        promo_diagnostics = slot.get("promo_diagnostics")
        if not isinstance(promo_diagnostics, Mapping):
            continue
        context = promo_diagnostics.get("context")
        if not isinstance(context, Mapping):
            continue
        for key in ("current_run_dir", "collector_run_dir"):
            value = str(context.get(key) or "").strip()
            if value and value not in protected:
                protected.append(value)
    return protected


def _sheet_row_counts(plan: SheetVitrinaV1Envelope) -> dict[str, int]:
    return {item.sheet_name: item.row_count for item in plan.sheets}


def _find_sheet(plan: SheetVitrinaV1Envelope, sheet_name: str) -> SheetVitrinaWriteTarget | None:
    for sheet in plan.sheets:
        if sheet.sheet_name == sheet_name:
            return sheet
    return None


def _normalize_source_group_id(source_group_id: str) -> str:
    normalized = str(source_group_id or "").strip()
    if normalized == ONEC_STOCKS_SOURCE_GROUP_ID:
        raise ValueError(f"source group {normalized!r} is a technical archive and cannot refresh the active vitrina")
    if normalized not in WEB_VITRINA_SOURCE_GROUPS:
        raise ValueError(
            "unsupported source_group_id: "
            f"{normalized!r}; expected one of {', '.join(WEB_VITRINA_SOURCE_GROUP_ORDER)}"
        )
    return normalized


def _source_group_config(source_group_id: str) -> Mapping[str, Any]:
    return WEB_VITRINA_SOURCE_GROUPS[_normalize_source_group_id(source_group_id)]


def _resolve_sheet_refresh_as_of_date(value: str | None, *, now: datetime) -> str:
    default_as_of_date = default_business_as_of_date(now)
    normalized = str(value or "").strip() or default_as_of_date
    try:
        datetime.strptime(normalized, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"Дата обновления должна быть в формате YYYY-MM-DD, получено {normalized!r}") from exc
    if normalized == current_business_date_iso(now):
        return default_as_of_date
    return normalized


def _resolve_group_refresh_selected_date(value: str | None, *, now: datetime) -> str:
    normalized = str(value or "").strip() or current_business_date_iso(now)
    try:
        datetime.strptime(normalized, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"Дата обновления группы должна быть в формате YYYY-MM-DD, получено {normalized!r}") from exc
    return normalized


def _target_snapshot_as_of_date_for_group_refresh(selected_as_of_date: str, *, now: datetime) -> str:
    current_date = current_business_date_iso(now)
    if selected_as_of_date == current_date:
        return default_business_as_of_date(now)
    return selected_as_of_date


def _web_vitrina_source_status_snapshot_as_of_date(contract: Any) -> str:
    meta = contract.meta
    status_summary = contract.status_summary
    explicit_source_snapshot = str(getattr(status_summary, "source_status_snapshot_as_of_date", "") or "")
    if explicit_source_snapshot:
        return explicit_source_snapshot
    snapshot_as_of_date = str(getattr(meta, "as_of_date", "") or "")
    date_columns = {str(item) for item in getattr(meta, "date_columns", []) if str(item)}
    read_model = str(getattr(status_summary, "read_model", "") or "")
    default_as_of_date = str(getattr(status_summary, "default_as_of_date", "") or "")
    if read_model == "persisted_ready_snapshot_window" and default_as_of_date in date_columns:
        return default_as_of_date
    return snapshot_as_of_date


def _web_vitrina_source_status_snapshot_id(
    runtime: RegistryUploadDbBackedRuntime,
    contract: Any,
    *,
    snapshot_as_of_date: str,
) -> str:
    contract_snapshot_id = str(getattr(contract.meta, "snapshot_id", "") or "")
    if str(getattr(contract.meta, "as_of_date", "") or "") == snapshot_as_of_date:
        return contract_snapshot_id
    try:
        return str(runtime.load_sheet_vitrina_ready_snapshot_any_bundle(as_of_date=snapshot_as_of_date).snapshot_id)
    except Exception:  # pragma: no cover - best-effort display metadata
        return contract_snapshot_id


def _metric_keys_for_source_keys(
    metrics: Iterable[Any], *, source_keys: Iterable[str], column_date: str = "",
) -> list[str]:
    source_key_set = {str(item).strip() for item in source_keys if str(item).strip()}
    if "card_rating" in source_key_set:
        source_key_set.add("sf_period")
    allowed_metric_keys: set[str] = set()
    for source_key in source_key_set:
        allowed_metric_keys.update(WEB_VITRINA_SOURCE_METRIC_KEYS.get(source_key, ()))
    allowed_metric_keys.discard(WEIGHTED_SELLER_PRICE_DISCOUNTED_METRIC_KEY)
    if weighted_price_source(column_date) in source_key_set:
        allowed_metric_keys.add(WEIGHTED_SELLER_PRICE_DISCOUNTED_METRIC_KEY)
    ordered: list[str] = []
    for metric in sorted(metrics, key=lambda item: int(getattr(item, "display_order", 0) or 0)):
        metric_key = str(getattr(metric, "metric_key", "") or "").strip()
        if (
            metric_key
            and metric_key in allowed_metric_keys
            and metric_key not in ARCHIVED_PUBLIC_METRIC_KEYS
            and bool(getattr(metric, "enabled", True))
            and bool(getattr(metric, "show_in_data", True))
        ):
            ordered.append(metric_key)
    return ordered


def _source_key_for_metric_key(metric_key: str, column_date: str = "") -> str:
    normalized_metric_key = str(metric_key or "").strip()
    if normalized_metric_key == WEIGHTED_SELLER_PRICE_DISCOUNTED_METRIC_KEY:
        return weighted_price_source(column_date)
    for source_key, metric_keys in WEB_VITRINA_SOURCE_METRIC_KEYS.items():
        if normalized_metric_key in set(metric_keys):
            return source_key
    return ""


def _data_sheet_row_count(plan: SheetVitrinaV1Envelope) -> int:
    data_sheet = _find_sheet(plan, "DATA_VITRINA")
    return len(data_sheet.rows) if data_sheet is not None else 0


def _merge_source_group_ready_snapshot(
    *,
    previous_plan: SheetVitrinaV1Envelope,
    partial_plan: SheetVitrinaV1Envelope,
    source_group_id: str,
    source_keys: Iterable[str],
    metric_keys: Iterable[str],
    refreshed_at: str,
    previous_refreshed_at: str,
    selected_as_of_date: str | None = None,
    business_date: str = "",
) -> tuple[SheetVitrinaV1Envelope, dict[str, Any]]:
    metric_key_set = {str(item).strip() for item in metric_keys if str(item).strip()}
    source_key_set = {str(item).strip() for item in source_keys if str(item).strip()}
    selected_date = str(selected_as_of_date or "").strip()
    if not selected_date and previous_plan.date_columns != partial_plan.date_columns:
        raise ValueError(
            "partial snapshot date_columns mismatch: "
            f"{partial_plan.date_columns} != {previous_plan.date_columns}"
        )

    metric_key_set -= RETIRED_REGIONAL_METRIC_KEYS
    previous_plan = without_retired_regional_rows(previous_plan)
    partial_plan = without_retired_regional_rows(partial_plan)
    previous_data = _require_sheet(previous_plan, "DATA_VITRINA")
    partial_data = _require_sheet(partial_plan, "DATA_VITRINA")
    previous_status = _require_sheet(previous_plan, "STATUS")
    partial_status = _require_sheet(partial_plan, "STATUS")
    previous_date_indexes: list[int] = []
    partial_date_indexes: list[int] = []
    selected_temporal_slots: set[str] = set()
    if selected_date:
        previous_date_indexes = _sheet_header_indexes(previous_data.header, selected_date)
        partial_date_indexes = _sheet_header_indexes(partial_data.header, selected_date)
        if not previous_date_indexes:
            raise ValueError(f"target ready snapshot does not contain selected date {selected_date}")
        if not partial_date_indexes:
            raise ValueError(f"partial group snapshot does not contain selected date {selected_date}")
        selected_temporal_slots = {
            str(slot.slot_key)
            for slot in partial_plan.temporal_slots
            if str(slot.column_date) == selected_date
        }

    partial_rows_by_id = {_row_id(row): list(row) for row in partial_data.rows if _row_id(row)}
    updated_row_ids = {
        row_id
        for row_id in partial_rows_by_id
        if _metric_key_from_row_id(row_id) in metric_key_set
    }
    business_date = business_date or current_business_date_iso()
    if selected_date and selected_date < min(ORDER_PRICE_EFFECTIVE_FROM, business_date):
        updated_row_ids.discard(WEIGHTED_PRICE_ROW_ID)
    partial_cell_statuses = _updated_cell_statuses_by_source_and_date(partial_plan)
    onec_missing_bucket_metric_keys: set[str] = set()
    if source_group_id == ONEC_STOCKS_SOURCE_GROUP_ID and selected_date:
        onec_missing_bucket_metric_keys = _onec_missing_stage_metric_keys_from_status_rows(
            [
                list(row)
                for row in partial_status.rows
                if _status_row_source_base(row) == ONEC_STOCKS_SOURCE_KEY
                and (
                    not selected_temporal_slots
                    or _status_row_temporal_slot(row) in selected_temporal_slots
                )
            ]
        )
    merged_row_ids: set[str] = set()
    merged_data_rows: list[list[Any]] = []
    rows_updated = 0
    rows_preserved = 0
    for row in previous_data.rows:
        row_id = _row_id(row)
        if row_id in updated_row_ids:
            metric_key = _metric_key_from_row_id(row_id)
            source_key = _source_key_for_metric_key(metric_key, selected_date)
            if selected_date and not _source_date_allows_cell_merge(
                partial_cell_statuses,
                source_key=source_key,
                as_of_date=selected_date,
            ):
                merged_data_rows.append(list(row))
                rows_preserved += 1
                continue
            if selected_date:
                merged_row = _merge_row_selected_date(
                    previous_row=list(row),
                    partial_row=partial_rows_by_id[row_id],
                    previous_indexes=previous_date_indexes,
                    partial_indexes=partial_date_indexes,
                )
                if metric_key in onec_missing_bucket_metric_keys:
                    merged_row = _preserve_selected_date_values_from_previous_when_partial_blank(
                        previous_row=list(row),
                        merged_row=merged_row,
                        previous_indexes=previous_date_indexes,
                    )
                merged_data_rows.append(merged_row)
            else:
                merged_data_rows.append(partial_rows_by_id[row_id])
            merged_row_ids.add(row_id)
            rows_updated += 1
        else:
            merged_data_rows.append(list(row))
            rows_preserved += 1
    existing_row_ids = {_row_id(row) for row in previous_data.rows if _row_id(row)}
    for row_id in sorted(updated_row_ids - existing_row_ids):
        metric_key = _metric_key_from_row_id(row_id)
        source_key = _source_key_for_metric_key(metric_key, selected_date)
        if selected_date and not _source_date_allows_cell_merge(
            partial_cell_statuses,
            source_key=source_key,
            as_of_date=selected_date,
        ):
            rows_preserved += 1
            continue
        merged_data_rows.append(partial_rows_by_id[row_id])
        merged_row_ids.add(row_id)
        rows_updated += 1
    if source_group_id == "other_sources" and selected_date:
        _recompute_other_sources_derived_rows(
            rows=merged_data_rows,
            header=previous_data.header,
            selected_dates=[selected_date],
            updated_row_ids=merged_row_ids,
        )
    if source_group_id == ONEC_STOCKS_SOURCE_GROUP_ID and selected_date:
        _recompute_onec_derived_rows(
            rows=merged_data_rows,
            header=previous_data.header,
            selected_dates=[selected_date],
            updated_row_ids=merged_row_ids,
        )

    selected_status_rows = [
        list(row)
        for row in partial_status.rows
        if _status_row_source_base(row) in source_key_set
        and (
            not selected_date
            or not selected_temporal_slots
            or _status_row_temporal_slot(row) in selected_temporal_slots
        )
    ]
    selected_status_keys = {
        _status_row_key(row) if selected_date else _status_row_source_base(row)
        for row in selected_status_rows
    }
    merged_status_rows = [
        list(row)
        for row in previous_status.rows
        if (
            (_status_row_key(row) if selected_date else _status_row_source_base(row))
            not in selected_status_keys
        )
    ]
    merged_status_rows.extend(selected_status_rows)

    merged_sheets: list[SheetVitrinaWriteTarget] = []
    for sheet in previous_plan.sheets:
        if sheet.sheet_name == "DATA_VITRINA":
            merged_sheets.append(
                replace(
                    sheet,
                    rows=merged_data_rows,
                    row_count=len(merged_data_rows),
                    column_count=len(sheet.header),
                )
            )
        elif sheet.sheet_name == "STATUS":
            merged_sheets.append(
                replace(
                    sheet,
                    rows=merged_status_rows,
                    row_count=len(merged_status_rows),
                    column_count=len(sheet.header),
                )
            )
        else:
            merged_sheets.append(sheet)

    previous_metadata = dict(getattr(previous_plan, "metadata", {}) or {})
    # The changed cell and its dated coverage travel together in a group refresh.
    previous_metadata.pop("weighted_seller_price_history_preserved_dates", None)
    from packages.application.day_sources import FUNNEL, IMPRESSIONS, recheck_merged_funnel
    changed_funnel_dates = set()
    dated_sources = deepcopy(previous_metadata.get("day_sources_v1", {}))
    for day, sources in (partial_plan.metadata.get("day_sources_v1") or {}).items():
        if (selected_date and selected_date != day) or day not in previous_plan.date_columns:
            continue
        for key, proof in sources.items():
            if key not in source_key_set:
                continue
            if key in (FUNNEL, IMPRESSIONS) and not any(
                    _metric_key_from_row_id(row) in WEB_VITRINA_SOURCE_METRIC_KEYS[key] for row in merged_row_ids):
                continue
            if _source_date_allows_cell_merge(partial_cell_statuses, source_key=key, as_of_date=day):
                dated_sources.setdefault(day, {})[key] = deepcopy(proof)
                if key in (FUNNEL, IMPRESSIONS):
                    changed_funnel_dates.add(day)
    if dated_sources:
        previous_metadata["day_sources_v1"] = dated_sources
    presentation_row_ids = {
        row_id for row_id in merged_row_ids
        if row_id == WEIGHTED_PRICE_ROW_ID
        or _metric_key_from_row_id(row_id) in {"card_rating", "avg_card_rating", "open_card_count", "total_open_card_count"}
        or _metric_key_from_row_id(row_id) in (*AUTHENTICATED_BUYER_METRIC_KEYS, *cycle_spp.KEYS)
    }
    if presentation_row_ids:
        presentation = deepcopy(previous_metadata.get("server_cell_presentation", {}))
        for row_id in presentation_row_ids:
            cells = presentation.setdefault(row_id, {})
            partial_cells = partial_plan.metadata.get("server_cell_presentation", {}).get(row_id, {})
            for day in ([selected_date] if selected_date else previous_plan.date_columns):
                if day in partial_cells:
                    cells[day] = deepcopy(partial_cells[day])
                else:
                    cells.pop(day, None)
        previous_metadata["server_cell_presentation"] = presentation
    for day in changed_funnel_dates:
        recheck_merged_funnel(previous_metadata, day, merged_data_rows,
                              _sheet_header_indexes(previous_data.header, day), current=day == business_date)
    if "weighted_seller_price_formula" in partial_plan.metadata:
        previous_metadata["weighted_seller_price_formula"] = deepcopy(partial_plan.metadata["weighted_seller_price_formula"])
    merged_base = preserve_seller_price_history(
        replace(previous_plan, sheets=merged_sheets, metadata=previous_metadata),
        previous_plan=previous_plan, business_date=business_date,
    )
    merged_sheets = merged_base.sheets
    previous_metadata = merged_base.metadata
    row_updated_at = _row_updated_at_metadata(
        previous_plan,
        metadata=previous_metadata,
        fallback_updated_at=previous_refreshed_at,
    )
    for row_id in merged_row_ids:
        row_updated_at[row_id] = refreshed_at
    group_updated_at = _source_group_updated_at_metadata(
        metadata=previous_metadata,
        fallback_updated_at=previous_refreshed_at,
    )
    if merged_row_ids:
        group_updated_at[source_group_id] = refreshed_at
    updated_cells = (
        _updated_cells_for_plan(
            merged_base,
            row_ids=merged_row_ids,
            date_columns=[selected_date] if selected_date else list(previous_plan.date_columns),
        )
        if merged_row_ids
        else []
    )
    metadata = {
        **previous_metadata,
        "publication_inputs": dict(partial_plan.metadata or {}).get("publication_inputs", {}),
        "row_last_updated_at_by_row_id": row_updated_at,
        "source_group_last_updated_at": group_updated_at,
        "last_partial_group_refresh": {
            "source_group_id": source_group_id,
            "source_keys": sorted(source_key_set),
            "metric_keys": sorted(metric_key_set),
            "selected_as_of_date": selected_date,
            "updated_dates": [selected_date] if selected_date else list(previous_plan.date_columns),
            "updated_cells": updated_cells,
            "refreshed_at": refreshed_at,
        },
    }
    merged_plan = SheetVitrinaV1Envelope(
        plan_version=previous_plan.plan_version,
        snapshot_id=f"{partial_plan.as_of_date}__partial_group_{source_group_id}__{refreshed_at}",
        as_of_date=previous_plan.as_of_date,
        date_columns=previous_plan.date_columns,
        temporal_slots=previous_plan.temporal_slots,
        source_temporal_policies=previous_plan.source_temporal_policies,
        sheets=merged_sheets,
        metadata=metadata,
    )
    return merged_plan, {
        "rows_updated": rows_updated,
        "rows_preserved": rows_preserved,
        "status_rows_updated": len(selected_status_rows),
        "source_status_counts": _source_status_kind_counts(selected_status_rows),
        "source_group_id": source_group_id,
        "source_keys": sorted(source_key_set),
        "metric_keys": sorted(metric_key_set),
        "selected_as_of_date": selected_date,
        "updated_dates": [selected_date] if selected_date else list(previous_plan.date_columns),
        "updated_row_ids": sorted(merged_row_ids),
        "updated_cells": updated_cells,
        "updated_cell_count": _count_updated_cells_by_status(updated_cells, "updated"),
        "latest_confirmed_cell_count": _count_updated_cells_by_status(updated_cells, "latest_confirmed"),
    }


def _source_group_refresh_semantic_payload(merge_summary: Mapping[str, Any]) -> dict[str, str]:
    updated_cells = _int_from_mapping(merge_summary, "updated_cell_count")
    latest_confirmed_cells = _int_from_mapping(merge_summary, "latest_confirmed_cell_count")
    source_status_counts = merge_summary.get("source_status_counts")
    counts = dict(source_status_counts) if isinstance(source_status_counts, Mapping) else {}
    blocking_count = sum(
        _int_from_any(counts.get(status))
        for status in ("error", "missing", "not_found", "blocked", "not_available")
    )
    if merge_summary.get("source_group_id") == AUTHENTICATED_BUYER_SOURCE_KEY:
        blocking_count += _int_from_any(counts.get("empty"))
    warning_count = sum(
        _int_from_any(counts.get(status))
        for status in ("warning", "incomplete")
    )
    confirmed_cells = updated_cells + latest_confirmed_cells
    if blocking_count:
        semantic_status = "error"
        semantic_reason = "Группа не подтвердила данные: источник вернул blocker/error."
    elif confirmed_cells <= 0:
        semantic_status = "warning"
        semantic_reason = "Группа завершилась без подтверждённых ячеек для выбранной даты."
    elif warning_count:
        semantic_status = "warning"
        semantic_reason = (
            f"Группа обновлена частично: обновлено {updated_cells}, "
            f"подтверждено без изменений {latest_confirmed_cells}."
        )
    else:
        semantic_status = "success"
        semantic_reason = (
            f"Группа обновлена: обновлено {updated_cells}, "
            f"подтверждено без изменений {latest_confirmed_cells}."
        )
    return {
        "semantic_status": semantic_status,
        "semantic_label": _semantic_status_label(semantic_status),
        "semantic_tone": semantic_status,
        "semantic_reason": semantic_reason,
    }


def _source_status_kind_counts(rows: Iterable[list[Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        kind = str(row[1] if len(row) > 1 else "").strip().lower()
        if not kind:
            continue
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def _int_from_mapping(payload: Mapping[str, Any], key: str) -> int:
    return _int_from_any(payload.get(key))


def _int_from_any(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _with_full_refresh_metadata(
    plan: SheetVitrinaV1Envelope,
    *,
    refreshed_at: str,
    previous_plan: SheetVitrinaV1Envelope | None = None,
    previous_refreshed_at: str = "",
    business_date: str = "",
    runtime: Any = None,
) -> SheetVitrinaV1Envelope:
    preservation_summary: dict[str, Any] | None = None
    proxy_v4_preservation: dict[str, Any] | None = None
    metadata = dict(plan.metadata)
    metadata.pop("weighted_seller_price_history_preserved_dates", None)
    plan = replace(plan, metadata=metadata)
    if previous_plan is not None:
        previous_plan = without_retired_regional_rows(previous_plan)
        plan, preservation_summary = _preserve_unconfirmed_source_cells_from_previous_plan(
            plan=plan,
            previous_plan=previous_plan,
        )
        plan, proxy_v4_preservation = preserve_proxy_v4_historical_cells(
            plan,
            previous_plan=previous_plan,
            business_date=business_date,
        )
        plan = carry_forward_closed_functional_economics_metadata(
            plan,
            previous_plan=previous_plan,
            business_date=business_date,
        )
    # A closed column may have been published in yesterday's snapshot or an older
    # bundle. Read it by column date, without changing other metrics' preservation.
    statuses = _updated_cell_statuses_by_source_and_date(plan)
    for day in plan.date_columns:
        if runtime is not None and day < business_date:
            # Source publication can certify tomorrow's column in yesterday's
            # ready. Reusing its values must keep their matching dated proof.
            priors = [previous_plan]
            try:
                priors.append(runtime.load_sheet_vitrina_ready_snapshot(
                    as_of_date=(date.fromisoformat(day) - timedelta(days=1)).isoformat()))
            except ValueError:
                pass
            for prior_source in priors:
                if prior_source is not None:
                    plan = _preserve_closed_web_source_presentation(
                        plan, previous_plan=prior_source, day=day, runtime=runtime)
        unconfirmed = not _source_date_allows_cell_merge(
            statuses, source_key=weighted_price_source(day), as_of_date=day)
        if day >= business_date and not unconfirmed:
            continue
        prior = previous_plan
        if runtime is not None:
            try:
                prior = runtime.load_sheet_vitrina_ready_snapshot_covering_date_any_bundle(column_date=day)
            except ValueError:
                pass
        if prior is not None:
            plan = preserve_seller_price_history(
                plan, previous_plan=prior, business_date=business_date,
                column_dates=[day], unconfirmed_dates=[day] if unconfirmed else [],
            )
    data_sheet = _find_sheet(plan, "DATA_VITRINA")
    previous_metadata = dict(getattr(previous_plan, "metadata", {}) or {}) if previous_plan is not None else {}
    if previous_plan is None:
        row_updated_at = {
            _row_id(row): refreshed_at
            for row in (data_sheet.rows if data_sheet is not None else [])
            if _row_id(row)
        }
        group_updated_at = {
            group_id: refreshed_at
            for group_id in WEB_VITRINA_SOURCE_GROUP_ORDER
        }
    else:
        previous_timestamp = previous_refreshed_at or refreshed_at
        row_updated_at = _row_updated_at_metadata(
            previous_plan,
            metadata=previous_metadata,
            fallback_updated_at=previous_timestamp,
        )
        updated_cells = _updated_cells_for_plan(plan)
        updated_row_ids = {
            str(item.get("row_id") or "")
            for item in updated_cells
            if str(item.get("row_id") or "")
        }
        for row in (data_sheet.rows if data_sheet is not None else []):
            row_id = _row_id(row)
            if not row_id:
                continue
            row_updated_at.setdefault(row_id, previous_timestamp)
            if row_id in updated_row_ids:
                row_updated_at[row_id] = refreshed_at
        group_updated_at = _source_group_updated_at_metadata(
            metadata=previous_metadata,
            fallback_updated_at=previous_timestamp,
        )
        updated_group_ids = {
            str(item.get("source_group_id") or "")
            for item in updated_cells
            if str(item.get("source_group_id") or "")
        }
        for group_id in updated_group_ids:
            group_updated_at[group_id] = refreshed_at
    metadata = {
        **dict(getattr(plan, "metadata", {}) or {}),
        "row_last_updated_at_by_row_id": row_updated_at,
        "source_group_last_updated_at": group_updated_at,
    }
    if preservation_summary and preservation_summary.get("preserved_cell_count"):
        metadata["last_full_refresh_preservation"] = preservation_summary
    if proxy_v4_preservation and proxy_v4_preservation.get("preserved_cell_count"):
        metadata["proxy_v4_history_preservation"] = proxy_v4_preservation
    return replace(plan, metadata=metadata)


def _load_existing_ready_snapshot_for_preservation(
    runtime: Any,
    *,
    as_of_date: str,
) -> tuple[SheetVitrinaV1Envelope | None, str]:
    try:
        previous_plan = runtime.load_sheet_vitrina_ready_snapshot(as_of_date=as_of_date)
        previous_status = runtime.load_sheet_vitrina_refresh_status(as_of_date=as_of_date)
    except ValueError:
        return None, ""
    return previous_plan, str(getattr(previous_status, "refreshed_at", "") or "")


def _preserve_closed_web_source_presentation(plan, *, previous_plan, day, runtime):
    """Keep existing portal proof only for identical dated accepted operands.

    This does not certify a new source, recalculate values, or carry another
    metric family's metadata. A newer accepted source owns its own provenance.
    """
    from packages.application.web_source_snapshot_block import observed_search_ctr

    groups = {
        "seller_funnel_snapshot": {
            "view_count", "open_card_count", "total_view_count", "total_open_card_count"},
        "web_source_snapshot": {
            "views_current", "ctr_current", "orders_current", "position_avg", "total_views_current", "avg_ctr_current"},
    }
    search_total_operands = {"total_orders_current": "orders_current", "avg_position_avg": "position_avg"}
    current = _find_sheet(plan, "DATA_VITRINA")
    previous = _find_sheet(previous_plan, "DATA_VITRINA")
    if current is None or previous is None or day not in current.header or day not in previous.header:
        return plan
    old_rows = {_row_id(row): row for row in previous.rows}
    old_cells = previous_plan.metadata.get("server_cell_presentation", {})
    metadata = deepcopy(plan.metadata)
    cells = metadata.setdefault("server_cell_presentation", {})
    index, old_index = current.header.index(day), previous.header.index(day)
    previous_proof_metrics = {key.split("|")[-1] for key, by_day in old_cells.items() if day in by_day}
    for source, metrics in groups.items():
        if source == "web_source_snapshot":
            # Older publications certified orders and position only at SKU
            # level, or certified only views and CTR. Retain each proof as issued.
            if previous_proof_metrics.intersection(search_total_operands):
                metrics = metrics.union(search_total_operands)
            elif not previous_proof_metrics.intersection({"orders_current", "position_avg"}):
                metrics = metrics.difference({"orders_current", "position_avg"})
        payload, captured = runtime.load_temporal_source_slot_snapshot(
            source_key=source, snapshot_date=day, snapshot_role="accepted_closed_day_snapshot")
        if payload is None or getattr(payload, "kind", None) != "success":
            continue
        payload_dates = {getattr(payload, name) for name in ("date", "date_from", "date_to")
                         if hasattr(payload, name)}
        if payload_dates != {day}:
            continue
        source_stamp = getattr(payload, "source_fetched_at", None) or captured
        group_rows = [row for row in current.rows if _metric_key_from_row_id(_row_id(row)) in metrics]
        scope = {key.split("|")[0] for key in map(_row_id, group_rows) if key.startswith("SKU:")}
        anchor_key = ("TOTAL|total_view_count" if source == "seller_funnel_snapshot"
                      else "TOTAL|total_views_current")
        anchor = old_cells.get(anchor_key, {}).get(day, {})
        history_edition_id = anchor.get("history_edition_id")
        if "history_edition_id" in anchor:
            dated_scope = anchor.get("metric_scope_evidence", {}).get("applicable_scope")
            if (not isinstance(history_edition_id, str) or len(history_edition_id) != 64
                or any(c not in "0123456789abcdef" for c in history_edition_id)
                or not isinstance(dated_scope, list) or not dated_scope
                or any(not isinstance(key, str) or key not in scope for key in dated_scope)
                or len(set(dated_scope)) != len(dated_scope)):
                continue
            scope = set(dated_scope)
            group_rows = [row for row in group_rows if _row_id(row).split("|")[0] in scope | {"TOTAL"}]
        # Accepted sources may cover the union of several historical rosters.
        # The retained proof belongs only to this plan's exact scoped operands.
        items = {item.nm_id: item for item in payload.items if f"SKU:{item.nm_id}" in scope}
        sku_keys = {key for key in metrics if not key.startswith(("total_", "avg_"))}
        expected = {f"SKU:{nm}|{metric}": (getattr(item, metric) / 100
                    if metric == "ctr_current" else getattr(item, metric))
                    for nm, item in items.items() for metric in sku_keys}
        if source == "seller_funnel_snapshot":
            expected.update({"TOTAL|total_" + metric: sum(getattr(item, metric) for item in items.values())
                             for metric in sku_keys})
        else:
            views = sum(item.views_current for item in items.values())
            expected.update({"TOTAL|total_views_current": views,
                "TOTAL|avg_ctr_current": observed_search_ctr(
                    (item.ctr_current, item.views_current) for item in items.values())})
            if items and metrics.intersection(search_total_operands):
                expected.update({
                    "TOTAL|total_orders_current": sum(item.orders_current for item in items.values()),
                    "TOTAL|avg_position_avg": round(sum(item.position_avg for item in items.values()) / len(items), 6),
                })
        missing = scope - {f"SKU:{nm}" for nm in items}
        group_cells = {}
        valid = bool(scope)
        for row in group_rows:
            key = _row_id(row)
            old = old_rows.get(key)
            cell = old_cells.get(key, {}).get(day, {})
            if (old is None or index >= len(row) or old_index >= len(old)
                or row[index] != old[old_index] or row[index] != expected.get(key, "")
                or cell.get("source_key") != source or cell.get("source_date") != day
                or cell.get("source_fetched_at") != source_stamp
                or cell.get("history_edition_id") != history_edition_id
                or cell.get("source_completeness") not in {"complete", "scoped_complete"}
                or cell.get("zero_fill_applied") is not False or not cell.get("source_digest")):
                valid = False
                break
            if cell.get("source_completeness") == "scoped_complete":
                proof = cell.get("search_scope", {})
                if not isinstance(proof, dict):
                    valid = False
                    break
                requested = proof.get("requested_nm_ids", [])
                returned = sorted(item.nm_id for item in payload.items)
                if (source != "web_source_snapshot" or proof.get("mode") != "bounded_nm_scope_v1"
                    or not isinstance(requested, list) or any(type(n) is not int or n <= 0 for n in requested)
                    or requested != sorted(set(requested))
                    or not scope.issubset({f"SKU:{nm}" for nm in requested})
                    or proof.get("returned_nm_ids") != returned
                    or not set(returned).issubset(requested)
                    or proof.get("missing_nm_ids") != sorted(set(requested) - set(returned))
                    or proof.get("observed_count") != len(returned)
                    or type(proof.get("reported_count")) is not int
                    or not 0 <= proof["reported_count"] <= len(returned)
                    or proof.get("count_difference") != len(returned) - proof["reported_count"]):
                    valid = False
                    break
            missing_count = len(missing) if key.startswith("TOTAL|") else int(key.split("|")[0] in missing)
            if (cell.get("missing_sku_count") != missing_count
                or cell.get("completeness_state") != ("partial" if missing_count else "complete")):
                valid = False
                break
            if key.startswith("TOTAL|"):
                proof = cell.get("metric_scope_evidence", {})
                operand = search_total_operands.get(key.split("|")[1])
                if (proof.get("operand_date") != day or set(proof.get("applicable_scope", [])) != scope
                    or set(proof.get("missing_scope", [])) != missing
                    or (operand is not None and proof.get("sku_metric_keys") != [operand])):
                    valid = False
                    break
            group_cells[key] = cell
        # The retained digest identifies the original observation (not the
        # normalized payload). Its entire group, including missing SKU, must
        # agree with the same dated accepted source before that proof is reused.
        if (not valid or len(group_cells) != len(scope) * len(sku_keys) + len(metrics - sku_keys)
            or len({cell["source_digest"] for cell in group_cells.values()}) != 1
            or len({json.dumps([cell["source_completeness"], cell.get("search_scope")], sort_keys=True)
                    for cell in group_cells.values()}) != 1):
            continue
        for key, cell in group_cells.items():
            existing = cells.setdefault(key, {}).get(day, {})
            if not existing.get("source_key") and not existing.get("source"):
                cells[key][day] = deepcopy(cell)
    return replace(plan, metadata=metadata)


def _preserve_unconfirmed_source_cells_from_previous_plan(
    *,
    plan: SheetVitrinaV1Envelope,
    previous_plan: SheetVitrinaV1Envelope,
) -> tuple[SheetVitrinaV1Envelope, dict[str, Any]]:
    data_sheet = _find_sheet(plan, "DATA_VITRINA")
    previous_data = _find_sheet(previous_plan, "DATA_VITRINA")
    if data_sheet is None or previous_data is None:
        return plan, {"preserved_cell_count": 0, "preserved_row_count": 0}

    previous_rows_by_id = {
        _row_id(row): list(row)
        for row in previous_data.rows
        if _row_id(row)
    }
    if not previous_rows_by_id:
        return plan, {"preserved_cell_count": 0, "preserved_row_count": 0}

    status_by_source_date = _updated_cell_statuses_by_source_and_date(plan)
    plan_indexes_by_date = {
        as_of_date: _sheet_header_indexes(data_sheet.header, as_of_date)
        for as_of_date in plan.date_columns
    }
    previous_indexes_by_date = {
        as_of_date: _sheet_header_indexes(previous_data.header, as_of_date)
        for as_of_date in plan.date_columns
    }

    preserved_cell_count = 0
    preserved_row_ids: set[str] = set()
    merged_rows: list[list[Any]] = []
    for row in data_sheet.rows:
        row_id = _row_id(row)
        previous_row = previous_rows_by_id.get(row_id)
        source_key = _source_key_for_metric_key(_metric_key_from_row_id(row_id))
        if not row_id or previous_row is None or not source_key:
            merged_rows.append(list(row))
            continue

        merged_row = list(row)
        for as_of_date, current_indexes in plan_indexes_by_date.items():
            source_key = _source_key_for_metric_key(_metric_key_from_row_id(row_id), as_of_date)
            if source_key == "promo_by_price" and any(
                ((dict(snapshot.metadata or {}).get("server_cell_presentation") or {})
                 .get(row_id, {}).get(as_of_date, {}).get("observation_quality"))
                == "historical_composite_observation_only"
                for snapshot in (plan, previous_plan)
            ):
                # Composite cells need fresh read-only proof on every display.
                # Generic old-cell preservation cannot silently bypass that gate
                # or replace a newly qualified composite with an older number.
                continue
            if _source_date_allows_cell_merge(
                status_by_source_date,
                source_key=source_key,
                as_of_date=as_of_date,
            ):
                continue
            previous_indexes = previous_indexes_by_date.get(as_of_date) or []
            if not current_indexes or not previous_indexes:
                continue
            fallback_previous_index = previous_indexes[0]
            for current_index in current_indexes:
                previous_index = (
                    current_index
                    if current_index in previous_indexes
                    else fallback_previous_index
                )
                if previous_index >= len(previous_row) or _is_blank_sheet_value(previous_row[previous_index]):
                    continue
                while current_index >= len(merged_row):
                    merged_row.append("")
                if merged_row[current_index] != previous_row[previous_index]:
                    merged_row[current_index] = previous_row[previous_index]
                preserved_cell_count += 1
                preserved_row_ids.add(row_id)
        merged_rows.append(merged_row)

    if not preserved_cell_count:
        return plan, {"preserved_cell_count": 0, "preserved_row_count": 0}

    merged_sheets = [
        replace(
            sheet,
            rows=merged_rows,
            row_count=len(merged_rows),
            column_count=len(sheet.header),
        )
        if sheet.sheet_name == "DATA_VITRINA"
        else sheet
        for sheet in plan.sheets
    ]
    return replace(plan, sheets=merged_sheets), {
        "preserved_cell_count": preserved_cell_count,
        "preserved_row_count": len(preserved_row_ids),
        "preserved_row_ids": sorted(preserved_row_ids),
    }


def _source_date_allows_cell_merge(
    status_by_source_date: Mapping[tuple[str, str], str],
    *,
    source_key: str,
    as_of_date: str,
) -> bool:
    if not source_key:
        return True
    key = (source_key, as_of_date)
    if key not in status_by_source_date:
        return True
    return status_by_source_date.get(key) in {"updated", "latest_confirmed"}


def _is_blank_sheet_value(value: Any) -> bool:
    return value is None or str(value).strip() == ""


def _new_operator_refresh_diagnostics(
    *,
    job_id: str,
    execution_mode: str,
    started_at: str,
) -> dict[str, Any]:
    return {
        "schema_version": "refresh_diagnostics_v1",
        "job_id": str(job_id or ""),
        "execution_mode": execution_mode,
        "as_of_date": "",
        "bundle_version": "",
        "started_at": started_at,
        "finished_at": "",
        "duration_ms": None,
        "semantic_status": "",
        "technical_status": "",
        "source_summary": [],
        "source_slots": [],
        "phase_summary": [],
        "origin_unclassified_sources": [],
        "counter_gaps": [],
    }


def _start_operator_phase(phase_key: str, *, started_at: str) -> dict[str, Any]:
    return {
        "phase_key": phase_key,
        "started_at": started_at,
        "started_perf": time.perf_counter(),
    }


def _finish_operator_phase(
    diagnostics: dict[str, Any],
    phase: Mapping[str, Any],
    *,
    finished_at: str,
    status: str,
    note_kind: str | None = None,
) -> None:
    item = {
        "phase_key": str(phase.get("phase_key") or ""),
        "started_at": str(phase.get("started_at") or ""),
        "finished_at": finished_at,
        "duration_ms": max(0, int(round((time.perf_counter() - float(phase.get("started_perf") or time.perf_counter())) * 1000))),
        "status": status,
    }
    if note_kind:
        item["note_kind"] = note_kind
    diagnostics.setdefault("phase_summary", []).append(item)


def _refresh_diagnostics_from_plan(plan: SheetVitrinaV1Envelope) -> dict[str, Any]:
    metadata = dict(getattr(plan, "metadata", {}) or {})
    raw = metadata.get("refresh_diagnostics")
    return dict(raw) if isinstance(raw, Mapping) else {}


def _merge_refresh_diagnostics(
    operator_diagnostics: Mapping[str, Any],
    plan_diagnostics: Mapping[str, Any],
) -> dict[str, Any]:
    merged = dict(plan_diagnostics or {})
    for key, value in operator_diagnostics.items():
        if key == "phase_summary":
            continue
        if key in {"source_summary", "source_slots"} and merged.get(key):
            continue
        if value not in ("", None, []):
            merged[key] = value
        else:
            merged.setdefault(key, value)
    operator_phases = [
        dict(item)
        for item in (operator_diagnostics.get("phase_summary") or [])
        if isinstance(item, Mapping)
    ]
    plan_phases = [
        dict(item)
        for item in (plan_diagnostics.get("phase_summary") or [])
        if isinstance(item, Mapping)
    ]
    merged["phase_summary"] = [*operator_phases, *plan_phases]
    if not merged.get("source_summary") and isinstance(merged.get("source_slots"), list):
        merged["source_summary"] = _summarize_refresh_diagnostic_sources(merged["source_slots"])
    return merged


def _complete_refresh_diagnostics(
    diagnostics: dict[str, Any],
    *,
    job_id: str,
    execution_mode: str,
    as_of_date: str,
    bundle_version: str,
    started_at: str,
    finished_at: str,
    duration_ms: int,
    semantic_status: str,
    technical_status: str,
) -> None:
    diagnostics["job_id"] = str(job_id or diagnostics.get("job_id") or "")
    diagnostics["execution_mode"] = execution_mode
    diagnostics["as_of_date"] = as_of_date
    diagnostics["bundle_version"] = bundle_version
    diagnostics["started_at"] = started_at
    diagnostics["finished_at"] = finished_at
    diagnostics["duration_ms"] = duration_ms
    diagnostics["semantic_status"] = semantic_status
    diagnostics["technical_status"] = technical_status
    if isinstance(diagnostics.get("source_slots"), list):
        diagnostics["source_summary"] = _summarize_refresh_diagnostic_sources(diagnostics["source_slots"])
    diagnostics["counter_gaps"] = sorted({
        str(item)
        for item in (diagnostics.get("counter_gaps") or [])
        if str(item).strip()
    })


def _with_refresh_diagnostics_metadata(
    plan: SheetVitrinaV1Envelope,
    refresh_diagnostics: Mapping[str, Any],
) -> SheetVitrinaV1Envelope:
    return replace(
        plan,
        metadata={
            **dict(getattr(plan, "metadata", {}) or {}),
            "refresh_diagnostics": dict(refresh_diagnostics),
        },
    )


def _summarize_refresh_diagnostic_sources(raw_source_slots: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_source_slots, list):
        return []
    by_source: dict[str, dict[str, Any]] = {}
    for item in raw_source_slots:
        if not isinstance(item, Mapping):
            continue
        source_key = str(item.get("source_key") or "")
        if not source_key:
            continue
        summary = by_source.setdefault(
            source_key,
            {
                "source_key": source_key,
                "slot_count": 0,
                "duration_ms": 0,
                "status_counts": {},
                "origin_counts": {},
                "rows_fetched": 0,
                "rows_accepted": 0,
                "rows_reused": 0,
                "rows_skipped": 0,
            },
        )
        summary["slot_count"] += 1
        summary["duration_ms"] += int(item.get("duration_ms") or 0)
        for key in ("status", "origin"):
            value = str(item.get(key) or "")
            counts_key = f"{key}_counts"
            counts = summary[counts_key]
            counts[value] = counts.get(value, 0) + 1
        for key in ("rows_fetched", "rows_accepted", "rows_reused", "rows_skipped"):
            summary[key] += int(item.get(key) or 0)
    return [by_source[key] for key in sorted(by_source)]


def _web_vitrina_contract_response_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Keep small contract root fields before heavy rows for bounded live probes."""

    ordered: dict[str, Any] = {}
    for key in (
        "contract_name",
        "contract_version",
        "page_route",
        "read_route",
        "meta",
        "status_summary",
        "schema",
        "capabilities",
        "rows",
    ):
        if key in payload:
            ordered[key] = payload[key]
    for key, value in payload.items():
        if key not in ordered:
            ordered[key] = value
    return ordered


def _with_page_composition_diagnostics(
    payload: Mapping[str, Any],
    *,
    started_perf: float,
    include_source_status: bool,
    include_table_data: bool,
) -> dict[str, Any]:
    normalized = dict(payload)
    meta = dict(normalized.get("meta") or {})
    table_surface = dict(normalized.get("table_surface") or {})
    rows = list(table_surface.get("rows") or [])
    columns = list(table_surface.get("columns") or [])
    total_row_count = int(table_surface.get("total_row_count") or len(rows))
    diagnostics = {
        "page_composition_build_ms": max(0, int(round((time.perf_counter() - started_perf) * 1000))),
        "payload_bytes": 0,
        "include_source_status": bool(include_source_status),
        "include_table_data": bool(include_table_data),
        "row_count": total_row_count,
        "returned_row_count": len(rows),
        "cell_count": _page_composition_cell_count(rows=rows, columns=columns),
    }
    meta["page_composition_diagnostics"] = diagnostics
    normalized["meta"] = meta
    return normalized


def _page_composition_cell_count(*, rows: list[Any], columns: list[Any]) -> int:
    explicit = 0
    for row in rows:
        if isinstance(row, Mapping) and isinstance(row.get("values"), Mapping):
            explicit += len(row["values"])
    if explicit:
        return explicit
    return len(rows) * len(columns)


def _require_sheet(plan: SheetVitrinaV1Envelope, sheet_name: str) -> SheetVitrinaWriteTarget:
    sheet = _find_sheet(plan, sheet_name)
    if sheet is None:
        raise ValueError(f"ready snapshot missing {sheet_name}")
    return sheet


def _row_updated_at_metadata(
    plan: SheetVitrinaV1Envelope,
    *,
    metadata: Mapping[str, Any],
    fallback_updated_at: str,
) -> dict[str, str]:
    raw = metadata.get("row_last_updated_at_by_row_id")
    result = {str(key): str(value) for key, value in raw.items() if str(key) and str(value)} if isinstance(raw, Mapping) else {}
    data_sheet = _find_sheet(plan, "DATA_VITRINA")
    for row in (data_sheet.rows if data_sheet is not None else []):
        row_id = _row_id(row)
        if row_id and row_id not in result:
            result[row_id] = fallback_updated_at
    return result


def _source_group_updated_at_metadata(
    *,
    metadata: Mapping[str, Any],
    fallback_updated_at: str,
) -> dict[str, str]:
    raw = metadata.get("source_group_last_updated_at")
    result = {str(key): str(value) for key, value in raw.items() if str(key) and str(value)} if isinstance(raw, Mapping) else {}
    for group_id in WEB_VITRINA_SOURCE_GROUP_ORDER:
        result.setdefault(group_id, fallback_updated_at)
    return result


def _updated_cells_for_plan(
    plan: SheetVitrinaV1Envelope,
    *,
    row_ids: Iterable[str] | None = None,
    date_columns: Iterable[str] | None = None,
) -> list[dict[str, str]]:
    data_sheet = _find_sheet(plan, "DATA_VITRINA")
    if data_sheet is None:
        return []
    row_id_filter = {str(item).strip() for item in (row_ids or []) if str(item).strip()}
    date_filter = {str(item).strip() for item in (date_columns or plan.date_columns) if str(item).strip()}
    status_by_source_date = _updated_cell_statuses_by_source_and_date(plan)
    result: list[dict[str, str]] = []
    for row in data_sheet.rows:
        row_id = _row_id(row)
        if not row_id or (row_id_filter and row_id not in row_id_filter):
            continue
        metric_key = _metric_key_from_row_id(row_id)
        source_key = _source_key_for_metric_key(metric_key)
        source_group_id = _source_group_id_for_source_key(source_key)
        if not source_key or not source_group_id:
            continue
        for as_of_date in plan.date_columns:
            source_key = _source_key_for_metric_key(metric_key, as_of_date)
            source_group_id = _source_group_id_for_source_key(source_key)
            if (row_id == WEIGHTED_PRICE_ROW_ID and as_of_date in
                    plan.metadata.get("weighted_seller_price_history_preserved_dates", [])):
                continue
            if date_filter and as_of_date not in date_filter:
                continue
            status = status_by_source_date.get((source_key, as_of_date), "updated")
            if status not in {"updated", "latest_confirmed"}:
                continue
            result.append(
                {
                    "row_id": row_id,
                    "metric_key": metric_key,
                    "as_of_date": as_of_date,
                    "source_group_id": source_group_id,
                    "source_key": source_key,
                    "status": status,
                }
            )
    return result


def _updated_cell_statuses_by_source_and_date(plan: SheetVitrinaV1Envelope) -> dict[tuple[str, str], str]:
    status_sheet = _find_sheet(plan, "STATUS")
    if status_sheet is None:
        return {}
    slot_date_by_key = {str(slot.slot_key): str(slot.column_date) for slot in plan.temporal_slots}
    grouped_rows: dict[tuple[str, str], list[list[Any]]] = {}
    for row in status_sheet.rows:
        source_key = _status_row_source_base(row)
        if not source_key or source_key == "registry_upload_current_state":
            continue
        temporal_slot = _status_row_temporal_slot(row)
        as_of_date = slot_date_by_key.get(temporal_slot) or _status_row_date(row)
        if not as_of_date:
            continue
        grouped_rows.setdefault((source_key, as_of_date), []).append(list(row))
    return {
        key: _updated_cell_status_for_status_rows(rows)
        for key, rows in grouped_rows.items()
    }


def _updated_cell_status_for_status_rows(rows: list[list[Any]]) -> str:
    statuses = [_updated_cell_status_for_status_row(row) for row in rows]
    if "latest_confirmed" in statuses:
        return "latest_confirmed"
    if "updated" in statuses:
        return "updated"
    return ""


def _updated_cell_status_for_status_row(row: list[Any]) -> str:
    kind = str(row[1] if len(row) > 1 else "").strip().lower()
    covered_count = _status_row_covered_count(row)
    note = str(row[10] if len(row) > 10 else "").strip().lower()
    if (
        _status_row_source_base(row) == AUTHENTICATED_BUYER_SOURCE_KEY
        and kind == "empty"
        and "account_context_reset=true" in note
    ):
        return "updated"  # A new empty account context invalidates older buyer cells.
    if kind in {"error", "missing", "not_found", "blocked", "not_available"}:
        return ""
    if _status_note_is_unverified_closed_day_fallback(note):
        return ""
    if _status_note_is_latest_confirmed(note):
        return "latest_confirmed"
    if kind == "incomplete" and "accepted_fallback_stage_buckets=" in note:
        return "latest_confirmed"
    if kind == "warning":
        return "latest_confirmed"
    if kind == "incomplete" and covered_count > 0:
        return "updated"
    if kind == "success":
        return "updated"
    return ""


def _status_row_covered_count(row: list[Any]) -> int:
    if len(row) <= 8:
        return 0
    try:
        return int(row[8])
    except (TypeError, ValueError):
        return 0


def _status_row_date(row: list[Any]) -> str:
    for index in (4, 5, 3, 2):
        if len(row) > index and str(row[index] or "").strip():
            return str(row[index] or "").strip()
    return ""


def _count_updated_cells_by_status(updated_cells: Iterable[Mapping[str, Any]], status: str) -> int:
    return sum(1 for item in updated_cells if str(item.get("status") or "") == status)


def _row_id(row: list[Any]) -> str:
    return str(row[1] or "").strip() if len(row) > 1 else ""


def _sheet_header_indexes(header: Iterable[Any], value: str) -> list[int]:
    normalized_value = str(value or "").strip()
    return [
        index
        for index, item in enumerate(header)
        if str(item or "").strip() == normalized_value
    ]


def _merge_row_selected_date(
    *,
    previous_row: list[Any],
    partial_row: list[Any],
    previous_indexes: list[int],
    partial_indexes: list[int],
) -> list[Any]:
    merged = list(previous_row)
    fallback_partial_index = partial_indexes[0]
    for previous_index in previous_indexes:
        partial_index = previous_index if previous_index in partial_indexes else fallback_partial_index
        if partial_index < len(partial_row):
            while previous_index >= len(merged):
                merged.append("")
            merged[previous_index] = partial_row[partial_index]
    return merged


def _preserve_selected_date_values_from_previous_when_partial_blank(
    *,
    previous_row: list[Any],
    merged_row: list[Any],
    previous_indexes: list[int],
) -> list[Any]:
    merged = list(merged_row)
    for index in previous_indexes:
        previous_value = previous_row[index] if index < len(previous_row) else ""
        if _is_blank_sheet_value(previous_value):
            continue
        current_value = merged[index] if index < len(merged) else ""
        if not _is_blank_sheet_value(current_value):
            continue
        while index >= len(merged):
            merged.append("")
        merged[index] = previous_value
    return merged


def _onec_missing_stage_metric_keys_from_status_rows(rows: Iterable[list[Any]]) -> set[str]:
    missing_buckets: set[str] = set()
    for row in rows:
        note = str(row[10] if len(row) > 10 else "")
        missing_buckets.update(_note_csv_values(note, "missing_stage_buckets"))
    result: set[str] = set()
    for stage_key in missing_buckets:
        for field in ("qty", "unit_cost_rub", "cost_total_rub"):
            result.add(onec_stage_metric_key(stage_key, field))
            result.add(onec_stage_total_metric_key(stage_key, field))
    return result


def _note_csv_values(note: str, key: str) -> list[str]:
    prefix = f"{key}="
    for part in str(note or "").split(";"):
        text = part.strip()
        if not text.startswith(prefix):
            continue
        value = text[len(prefix):].strip()
        return sorted({item.strip() for item in value.split(",") if item.strip()})
    return []


def _recompute_other_sources_derived_rows(
    *,
    rows: list[list[Any]],
    header: Iterable[Any],
    selected_dates: Iterable[str],
    updated_row_ids: set[str],
) -> None:
    row_by_id = {_row_id(row): row for row in rows if _row_id(row)}
    date_indexes = [
        index
        for selected_date in selected_dates
        for index in _sheet_header_indexes(header, selected_date)
    ]
    if not date_indexes:
        return
    for date_index in date_indexes:
        for row_id, row in sorted(row_by_id.items()):
            if row_id not in updated_row_ids or _metric_key_from_row_id(row_id) != "proxy_profit_rub":
                continue
            scope = _row_scope_from_row_id(row_id)
            value = _compute_proxy_profit_for_scope(row_by_id, scope=scope, date_index=date_index)
            _set_row_value(row, date_index, _to_sheet_cell_number(value))
        for row_id, row in sorted(row_by_id.items()):
            if row_id not in updated_row_ids or _metric_key_from_row_id(row_id) != "total_proxy_profit_rub":
                continue
            value = _sum_sku_metric_values(row_by_id, metric_key="proxy_profit_rub", date_index=date_index)
            _set_row_value(row, date_index, _to_sheet_cell_number(value))
        for row_id, row in sorted(row_by_id.items()):
            metric_key = _metric_key_from_row_id(row_id)
            if row_id not in updated_row_ids or metric_key not in {"proxy_margin_pct", "proxy_margin_pct_total"}:
                continue
            scope = _row_scope_from_row_id(row_id)
            order_sum_metric = "total_orderSum" if metric_key == "proxy_margin_pct_total" else "orderSum"
            profit_metric = "total_proxy_profit_rub" if metric_key == "proxy_margin_pct_total" else "proxy_profit_rub"
            order_sum = _row_metric_number(row_by_id, scope=scope, metric_key=order_sum_metric, date_index=date_index)
            profit = _row_metric_number(row_by_id, scope=scope, metric_key=profit_metric, date_index=date_index)
            value = None if order_sum is None or profit is None else (0.0 if order_sum == 0 else profit / order_sum)
            _set_row_value(row, date_index, _to_sheet_cell_number(value))


def _compute_proxy_profit_for_scope(
    row_by_id: Mapping[str, list[Any]],
    *,
    scope: str,
    date_index: int,
) -> float | None:
    order_sum = _row_metric_number(row_by_id, scope=scope, metric_key="orderSum", date_index=date_index)
    order_count = _row_metric_number(row_by_id, scope=scope, metric_key="orderCount", date_index=date_index)
    cost_price = _row_metric_number(row_by_id, scope=scope, metric_key="cost_price_rub", date_index=date_index)
    ads_sum = _row_metric_number(row_by_id, scope=scope, metric_key="ads_sum", date_index=date_index)
    if None in {order_sum, order_count, cost_price, ads_sum}:
        return None
    return float(order_sum) * 0.5096 - float(order_count) * 0.91 * float(cost_price) - float(ads_sum)


def _recompute_onec_derived_rows(
    *,
    rows: list[list[Any]],
    header: Iterable[Any],
    selected_dates: Iterable[str],
    updated_row_ids: set[str],
) -> None:
    row_by_id = {_row_id(row): row for row in rows if _row_id(row)}
    date_indexes = [
        index
        for selected_date in selected_dates
        for index in _sheet_header_indexes(header, selected_date)
    ]
    if not date_indexes:
        return
    for date_index in date_indexes:
        for row_id, row in sorted(row_by_id.items()):
            if row_id not in updated_row_ids:
                continue
            metric_key = _metric_key_from_row_id(row_id)
            scope = _row_scope_from_row_id(row_id)
            if metric_key == ONEC_STOCKS_SKU_TOTAL_QTY_METRIC_KEY:
                value = _sum_scope_metric_values(
                    row_by_id,
                    scope=scope,
                    metric_keys=[
                        onec_stage_metric_key(stage_key, "qty")
                        for stage_key in ONEC_STOCKS_STAGE_KEYS
                    ],
                    date_index=date_index,
                )
                if value is not None:
                    _set_row_value(row, date_index, _to_sheet_cell_number(value))
            elif metric_key == ONEC_STOCKS_SKU_TOTAL_COST_RUB_METRIC_KEY:
                value = _sum_scope_metric_values(
                    row_by_id,
                    scope=scope,
                    metric_keys=[
                        onec_stage_metric_key(stage_key, "cost_total_rub")
                        for stage_key in ONEC_STOCKS_STAGE_KEYS
                    ],
                    date_index=date_index,
                )
                if value is not None:
                    _set_row_value(row, date_index, _to_sheet_cell_number(value))
            elif metric_key == ONEC_STOCKS_TOTAL_QTY_METRIC_KEY:
                value = _sum_sku_metric_values(
                    row_by_id,
                    metric_key=ONEC_STOCKS_SKU_TOTAL_QTY_METRIC_KEY,
                    date_index=date_index,
                )
                if value is not None:
                    _set_row_value(row, date_index, _to_sheet_cell_number(value))
            elif metric_key == ONEC_STOCKS_TOTAL_COST_RUB_METRIC_KEY:
                value = _sum_sku_metric_values(
                    row_by_id,
                    metric_key=ONEC_STOCKS_SKU_TOTAL_COST_RUB_METRIC_KEY,
                    date_index=date_index,
                )
                if value is not None:
                    _set_row_value(row, date_index, _to_sheet_cell_number(value))
        for row_id, row in sorted(row_by_id.items()):
            if (
                row_id not in updated_row_ids
                or _metric_key_from_row_id(row_id) != ONEC_PROXY_PROFIT_2_RUB_METRIC_KEY
            ):
                continue
            scope = _row_scope_from_row_id(row_id)
            value = _compute_proxy_profit_2_for_scope(row_by_id, scope=scope, date_index=date_index)
            _set_row_value(row, date_index, _to_sheet_cell_number(value))
        for row_id, row in sorted(row_by_id.items()):
            if (
                row_id not in updated_row_ids
                or _metric_key_from_row_id(row_id) != ONEC_TOTAL_PROXY_PROFIT_2_RUB_METRIC_KEY
            ):
                continue
            value = _sum_sku_metric_values(
                row_by_id,
                metric_key=ONEC_PROXY_PROFIT_2_RUB_METRIC_KEY,
                date_index=date_index,
            )
            _set_row_value(row, date_index, _to_sheet_cell_number(value))
        for row_id, row in sorted(row_by_id.items()):
            metric_key = _metric_key_from_row_id(row_id)
            if row_id not in updated_row_ids or metric_key not in {
                ONEC_PROXY_MARGIN_2_PCT_METRIC_KEY,
                ONEC_PROXY_MARGIN_2_PCT_TOTAL_METRIC_KEY,
                ONEC_INVENTORY_CAPITAL_RETURN_PCT_METRIC_KEY,
                ONEC_INVENTORY_CAPITAL_RETURN_PCT_TOTAL_METRIC_KEY,
            }:
                continue
            scope = _row_scope_from_row_id(row_id)
            if metric_key == ONEC_PROXY_MARGIN_2_PCT_METRIC_KEY:
                numerator_metric = ONEC_PROXY_PROFIT_2_RUB_METRIC_KEY
                denominator_metric = "orderSum"
            elif metric_key == ONEC_PROXY_MARGIN_2_PCT_TOTAL_METRIC_KEY:
                numerator_metric = ONEC_TOTAL_PROXY_PROFIT_2_RUB_METRIC_KEY
                denominator_metric = "total_orderSum"
            elif metric_key == ONEC_INVENTORY_CAPITAL_RETURN_PCT_METRIC_KEY:
                numerator_metric = ONEC_PROXY_PROFIT_2_RUB_METRIC_KEY
                denominator_metric = ONEC_STOCKS_SKU_TOTAL_COST_RUB_METRIC_KEY
            else:
                numerator_metric = ONEC_TOTAL_PROXY_PROFIT_2_RUB_METRIC_KEY
                denominator_metric = ONEC_STOCKS_TOTAL_COST_RUB_METRIC_KEY
            numerator = _row_metric_number(
                row_by_id,
                scope=scope,
                metric_key=numerator_metric,
                date_index=date_index,
            )
            denominator = _row_metric_number(
                row_by_id,
                scope=scope,
                metric_key=denominator_metric,
                date_index=date_index,
            )
            value = _divide_cell_numbers_or_zero(numerator, denominator)
            _set_row_value(row, date_index, _to_sheet_cell_number(value))


def _compute_proxy_profit_2_for_scope(
    row_by_id: Mapping[str, list[Any]],
    *,
    scope: str,
    date_index: int,
) -> float | None:
    order_sum = _row_metric_number(row_by_id, scope=scope, metric_key="orderSum", date_index=date_index)
    order_count = _row_metric_number(row_by_id, scope=scope, metric_key="orderCount", date_index=date_index)
    onec_wb_unit_cost = _row_metric_number(
        row_by_id,
        scope=scope,
        metric_key=ONEC_STOCKS_WB_UNIT_COST_RUB_METRIC_KEY,
        date_index=date_index,
    )
    ads_sum = _row_metric_number(row_by_id, scope=scope, metric_key="ads_sum", date_index=date_index)
    if None in {order_sum, order_count, onec_wb_unit_cost, ads_sum}:
        return None
    return float(order_sum) * 0.5096 - float(order_count) * 0.91 * float(onec_wb_unit_cost) - float(ads_sum)


def _divide_cell_numbers_or_zero(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator is None:
        return None
    if float(denominator) == 0.0:
        return 0.0
    return float(numerator) / float(denominator)


def _sum_sku_metric_values(
    row_by_id: Mapping[str, list[Any]],
    *,
    metric_key: str,
    date_index: int,
) -> float | None:
    values = [
        _cell_number(row[date_index] if date_index < len(row) else None)
        for row_id, row in row_by_id.items()
        if row_id.startswith("SKU:") and _metric_key_from_row_id(row_id) == metric_key
    ]
    numeric = [value for value in values if value is not None]
    return float(sum(numeric)) if numeric else None


def _sum_scope_metric_values(
    row_by_id: Mapping[str, list[Any]],
    *,
    scope: str,
    metric_keys: Iterable[str],
    date_index: int,
) -> float | None:
    values = [
        _row_metric_number(
            row_by_id,
            scope=scope,
            metric_key=metric_key,
            date_index=date_index,
        )
        for metric_key in metric_keys
    ]
    numeric = [value for value in values if value is not None]
    return float(sum(numeric)) if numeric else None


def _row_metric_number(
    row_by_id: Mapping[str, list[Any]],
    *,
    scope: str,
    metric_key: str,
    date_index: int,
) -> float | None:
    row = row_by_id.get(f"{scope}|{metric_key}")
    if row is None or date_index >= len(row):
        return None
    return _cell_number(row[date_index])


def _cell_number(value: Any) -> float | None:
    if value in ("", None):
        return None
    try:
        return float(str(value).replace(",", "."))
    except ValueError:
        return None


def _to_sheet_cell_number(value: float | None) -> float | str:
    return "" if value is None else float(value)


def _set_row_value(row: list[Any], index: int, value: Any) -> None:
    while index >= len(row):
        row.append("")
    row[index] = value


def _row_scope_from_row_id(row_id: str) -> str:
    return str(row_id).split("|", 1)[0] if "|" in str(row_id) else str(row_id)


def _metric_key_from_row_id(row_id: str) -> str:
    return str(row_id).split("|", 1)[1] if "|" in str(row_id) else ""


def _status_row_key(row: list[Any]) -> str:
    return str(row[0] or "").strip() if row else ""


def _status_row_source_base(row: list[Any]) -> str:
    source_key = _status_row_key(row)
    base, _ = _split_temporal_source_key(source_key)
    return base


def _status_row_temporal_slot(row: list[Any]) -> str:
    source_key = _status_row_key(row)
    _, temporal_slot = _split_temporal_source_key(source_key)
    return temporal_slot


def _duration_seconds(started_at: str, finished_at: str) -> float:
    try:
        start = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        finish = datetime.fromisoformat(str(finished_at).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return max(0.0, (finish - start).total_seconds())


def _emit_plan_status_sheet_log(
    plan: SheetVitrinaV1Envelope,
    emit: OperatorLogEmitter,
    *,
    cycle: str,
) -> None:
    status_sheet = _find_sheet(plan, "STATUS")
    if status_sheet is None:
        emit(_format_log_event("status_sheet_missing", cycle=cycle, sheet="STATUS"))
        return
    emit(
        _format_log_event(
            "status_sheet_selected",
            cycle=cycle,
            sheet="STATUS",
            rows=status_sheet.row_count,
            columns=status_sheet.column_count,
        )
    )
    for row in status_sheet.rows:
        if len(row) < 11:
            continue
        source_key = str(row[0] or "")
        kind = str(row[1] or "")
        note = str(row[10] or "")
        if source_key == "registry_upload_current_state":
            emit(
                _format_log_event(
                    "status_registry_state",
                    cycle=cycle,
                    source=source_key,
                    kind=kind,
                    snapshot_date=row[3],
                    requested_count=row[7],
                    covered_count=row[8],
                    note=note,
                )
            )
            continue
        if source_key == DELIVERY_CONTRACT_VERSION:
            emit(
                _format_log_event(
                    "status_delivery_contract",
                    cycle=cycle,
                    source=source_key,
                    kind=kind,
                    snapshot_date=row[3],
                    requested_count=row[7],
                    covered_count=row[8],
                    note=note,
                )
            )
            continue
        source_name, temporal_slot = _split_temporal_source_key(source_key)
        spec = SOURCE_DIAGNOSTIC_SPECS.get(source_name, {})
        emit(
            _format_log_event(
                "snapshot_source_status",
                cycle=cycle,
                source=source_name,
                temporal_slot=temporal_slot,
                module=spec.get("module"),
                block=spec.get("block"),
                adapter=spec.get("adapter"),
                endpoint=spec.get("endpoint"),
                kind=kind,
                freshness=row[2],
                snapshot_date=row[3],
                date=row[4],
                date_from=row[5],
                date_to=row[6],
                requested_count=row[7],
                covered_count=row[8],
                missing_nm_ids=row[9],
                note=note,
            )
        )


def _emit_plan_metric_sheet_log(
    plan: SheetVitrinaV1Envelope,
    emit: OperatorLogEmitter,
    *,
    cycle: str,
) -> None:
    data_sheet = _find_sheet(plan, "DATA_VITRINA")
    if data_sheet is None:
        emit(_format_log_event("metric_sheet_missing", cycle=cycle, sheet="DATA_VITRINA"))
        return
    summaries: dict[str, dict[str, Any]] = {}
    slot_count = max(len(plan.date_columns), 1)
    for row in data_sheet.rows:
        if len(row) < 2:
            continue
        key = str(row[1] or "")
        if "|" not in key:
            continue
        scope_token, metric_key = key.split("|", 1)
        summary = summaries.setdefault(
            metric_key,
            {
                "label_ru": str(row[0] or ""),
                "row_scopes": set(),
                "rows": 0,
                "non_zero": 0,
                "zero": 0,
                "blank": 0,
                "text": 0,
            },
        )
        summary["row_scopes"].add(scope_token.split(":", 1)[0])
        summary["rows"] += 1
        for cell in row[2 : 2 + slot_count]:
            if cell in ("", None):
                summary["blank"] += 1
            elif isinstance(cell, (int, float)):
                if float(cell) == 0.0:
                    summary["zero"] += 1
                else:
                    summary["non_zero"] += 1
            else:
                summary["text"] += 1

    for metric_key in sorted(summaries):
        summary = summaries[metric_key]
        blocked = (
            metric_key in BLOCKED_SOURCE_METRIC_KEYS
            and summary["non_zero"] == 0
            and summary["zero"] == 0
            and summary["blank"] > 0
        )
        emit(
            _format_log_event(
                "metric_batch_result",
                cycle=cycle,
                metric_key=metric_key,
                label_ru=summary["label_ru"],
                row_scopes=",".join(sorted(summary["row_scopes"])),
                rows=summary["rows"],
                slot_cells=summary["rows"] * slot_count,
                non_zero=summary["non_zero"],
                zero=summary["zero"],
                blank=summary["blank"],
                text=summary["text"],
                blocked=blocked,
                blocked_source="promo_by_price" if blocked else "",
            )
        )


def _emit_bridge_result_log(
    bridge_result: dict[str, Any],
    emit: OperatorLogEmitter,
    *,
    cycle: str,
) -> None:
    emit(
        _format_log_event(
            "bridge_finish",
            cycle=cycle,
            bridge=bridge_result.get("bridge"),
            script_id=bridge_result.get("script_id"),
            spreadsheet_id=bridge_result.get("spreadsheet_id"),
        )
    )
    write_result = bridge_result.get("write_result")
    if isinstance(write_result, Mapping):
        for item in write_result.get("sheets", []) or []:
            if not isinstance(item, Mapping):
                continue
            emit(
                _format_log_event(
                    "bridge_write_sheet",
                    cycle=cycle,
                    sheet=item.get("sheet_name"),
                    row_count=item.get("row_count"),
                    write_rect=item.get("write_rect"),
                )
            )
    sheet_state = bridge_result.get("sheet_state")
    if isinstance(sheet_state, Mapping):
        for item in sheet_state.get("sheets", []) or []:
            if not isinstance(item, Mapping):
                continue
            emit(
                _format_log_event(
                    "bridge_sheet_state",
                    cycle=cycle,
                    sheet=item.get("sheet_name"),
                    present=item.get("present"),
                    last_row=item.get("last_row"),
                    last_column=item.get("last_column"),
                )
            )


def _split_temporal_source_key(source_key: str) -> tuple[str, str]:
    if source_key.endswith("]") and "[" in source_key:
        name, slot = source_key[:-1].split("[", 1)
        return name, slot
    return source_key, ""


def _format_log_event(event: str, **fields: Any) -> str:
    parts = [f"event={event}"]
    for key, value in fields.items():
        if value in (None, "", [], {}):
            continue
        if isinstance(value, bool):
            normalized = str(value).lower()
        else:
            normalized = round(value, 6) if isinstance(value, float) else value
        text = str(normalized)
        if any(char.isspace() or char in {'"', ";", "="} for char in text):
            text = json.dumps(text, ensure_ascii=False)
        parts.append(f"{key}={text}")
    return " ".join(parts)


def _noop_log(_: str) -> None:
    return


def _empty_web_vitrina_activity_surface(
    *,
    log_message: str = "Последний релевантный run/log пока недоступен.",
    upload_message: str = "Последний upload-run по источникам пока недоступен.",
    update_message: str = "Сохранённый итог по текущему срезу пока недоступен.",
) -> dict[str, Any]:
    current_business_date = current_business_date_iso()
    previous_business_date = default_business_as_of_date()
    available_dates = sorted({current_business_date, previous_business_date})
    return {
        "log_block": {
            "title": "Лог",
            "subtitle": "Последний релевантный refresh-run",
            "status_label": "Нет данных",
            "tone": "neutral",
            "detail": "",
            "preview_lines": [],
            "line_count": 0,
            "download_path": "",
            "log_filename": "",
            "empty_message": log_message,
        },
        "upload_summary": {
            "title": "Загрузка данных",
            "subtitle": "",
            "detail": "",
            "updated_at": "",
            "items": [],
            "empty_message": upload_message,
        },
        "loading_table": {
            "title": "Загрузка данных",
            "subtitle": "",
            "detail": "",
            "updated_at": "",
            "today_date": current_business_date,
            "yesterday_date": previous_business_date,
            "available_dates": available_dates,
            "default_refresh_date": current_business_date,
            "groups": _web_vitrina_loading_table_groups(
                {},
                available_dates=available_dates,
                default_refresh_date=current_business_date,
            ),
            "columns": _web_vitrina_loading_table_columns(
                today_date=current_business_date,
                yesterday_date=previous_business_date,
            ),
            "rows": [],
            "empty_message": upload_message,
        },
        "update_summary": {
            "title": "Обновление данных",
            "subtitle": "",
            "detail": "",
            "updated_at": "",
            "items": [],
            "empty_message": update_message,
        },
    }


def _web_vitrina_source_status_missing_snapshot_activity_surface(
    *,
    requested_as_of_date: str,
    technical_detail: str,
    now: datetime,
    snapshot_as_of_date: str | None = None,
) -> dict[str, Any]:
    current_business_date = current_business_date_iso(now)
    previous_business_date = default_business_as_of_date(now)
    requested = str(requested_as_of_date or snapshot_as_of_date or "").strip()
    snapshot_date = str(snapshot_as_of_date or requested or "").strip()
    display_date = _format_ru_date(snapshot_date or requested)
    message = (
        f"Снимок за {display_date} не подготовлен. "
        "Нажмите «Загрузить», чтобы подготовить данные."
    )
    technical = str(technical_detail or "").strip()
    detail = (
        f"requested_as_of_date {requested or '—'} · "
        f"snapshot_as_of_date {snapshot_date or '—'} · "
        f"business_timezone {CANONICAL_BUSINESS_TIMEZONE_NAME}"
    )
    return {
        "log_block": {
            "title": "Лог",
            "subtitle": "Source-status details не загружены: отсутствует ready snapshot",
            "status_label": "Нет снимка",
            "tone": "warning",
            "detail": technical,
            "preview_lines": [technical] if technical else [],
            "line_count": 1 if technical else 0,
            "download_path": "",
            "log_filename": "",
            "empty_message": message,
        },
        "upload_summary": {
            "title": "Загрузка данных",
            "subtitle": "Снимок не подготовлен.",
            "detail": detail,
            "updated_at": "",
            "items": [],
            "empty_message": message,
        },
        "loading_table": {
            "title": "Загрузка данных",
            "subtitle": "Снимок не подготовлен.",
            "detail": detail,
            "updated_at": "",
            "today_date": current_business_date,
            "yesterday_date": previous_business_date,
            "available_dates": [],
            "default_refresh_date": "",
            "groups": [],
            "columns": [],
            "rows": [],
            "source_status_state": "missing_snapshot",
            "snapshot_as_of_date": snapshot_date,
            "requested_as_of_date": requested,
            "business_timezone": CANONICAL_BUSINESS_TIMEZONE_NAME,
            "empty_message": message,
        },
    }


def _is_ready_snapshot_missing_error(exc: Exception) -> bool:
    return "ready snapshot missing" in str(exc)


def _format_ru_date(value: str) -> str:
    normalized = str(value or "").strip()
    try:
        parsed = datetime.strptime(normalized, "%Y-%m-%d")
    except ValueError:
        return normalized or "выбранную дату"
    return parsed.strftime("%d.%m.%Y")


def _web_vitrina_source_status_not_loaded_activity_surface(
    *,
    snapshot_as_of_date: str,
    snapshot_id: str,
    refreshed_at: str,
    read_model: str,
    available_dates: Iterable[str] = (),
    default_refresh_date: str = "",
    metric_labels_by_source: Mapping[str, list[str]] | None = None,
    group_last_updated_at: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    current_business_date = current_business_date_iso()
    previous_business_date = default_business_as_of_date()
    detail = f"snapshot {snapshot_id} · as_of_date {snapshot_as_of_date} · {read_model}"
    upload_summary = _build_web_vitrina_endpoint_summary_block(
        title="Загрузка данных",
        subtitle="Статусы источников не загружены.",
        records={},
        ordered_source_keys=[],
        empty_message="Статусы источников не загружены. Нажмите «Загрузить», чтобы посмотреть детали.",
        block_updated_at=refreshed_at,
        block_detail=detail,
    )
    loading_table = {
        "title": "Загрузка данных",
        "subtitle": "Статусы источников не загружены.",
        "detail": detail,
        "updated_at": refreshed_at,
        "today_date": current_business_date,
        "yesterday_date": previous_business_date,
        "available_dates": _normalize_available_refresh_dates(
            available_dates,
            default_refresh_date=default_refresh_date,
        ),
        "default_refresh_date": default_refresh_date,
        "groups": [],
        "columns": [],
        "rows": [],
        "source_status_state": "not_loaded",
        "snapshot_as_of_date": snapshot_as_of_date,
        "snapshot_id": snapshot_id,
        "empty_message": "Статусы источников не загружены. Нажмите «Загрузить», чтобы посмотреть детали.",
    }
    return {
        "log_block": {
            "title": "Лог",
            "subtitle": "Лог не загружается вместе с первичным открытием страницы",
            "status_label": "Не загружено",
            "tone": "neutral",
            "detail": detail,
            "preview_lines": [],
            "line_count": 0,
            "download_path": "",
            "log_filename": "",
            "empty_message": "Нажмите «Загрузить» в блоке «Загрузка данных», чтобы прочитать source-status details и лог.",
        },
        "upload_summary": upload_summary,
        "loading_table": loading_table,
    }


def _build_web_vitrina_log_block(
    *,
    latest_job: Mapping[str, Any] | None,
    job_path: str,
    persisted_refresh_status: Any | None = None,
) -> dict[str, Any]:
    if latest_job is None:
        semantic_label = (
            str(getattr(persisted_refresh_status, "semantic_label", "") or "Нет transient-лога")
            if persisted_refresh_status is not None
            else "Нет данных"
        )
        semantic_tone = (
            str(getattr(persisted_refresh_status, "semantic_tone", "") or "neutral")
            if persisted_refresh_status is not None
            else "neutral"
        )
        semantic_reason = (
            str(getattr(persisted_refresh_status, "semantic_reason", "") or "")
            if persisted_refresh_status is not None
            else ""
        )
        return {
            "title": "Лог",
            "subtitle": "Лог последнего refresh для текущего среза недоступен",
            "status_label": semantic_label,
            "tone": semantic_tone,
            "detail": semantic_reason,
            "preview_lines": [],
            "line_count": 0,
            "download_path": "",
            "log_filename": "",
            "empty_message": "Сохранённый итог есть, но transient refresh-log для этого среза недоступен.",
        }
    job_payload = _with_job_urls_from_job_snapshot(latest_job, job_path)
    semantic_status = str(((job_payload.get("result") or {}).get("semantic_status")) or "").strip()
    tone = semantic_status if semantic_status in {"success", "warning", "error"} else (
        "success" if str(job_payload.get("status", "")) == "success" else "error"
    )
    status_label = str(((job_payload.get("result") or {}).get("semantic_label")) or "").strip()
    detail_reason = str(((job_payload.get("result") or {}).get("semantic_reason")) or "").strip()
    preview_lines = [str(line) for line in (job_payload.get("log_lines") or []) if str(line).strip()]
    line_limit = 240
    truncated = len(preview_lines) > line_limit
    if truncated:
        preview_lines = preview_lines[-line_limit:]
    detail_parts = [
        f"job {job_payload.get('job_id', '')}",
        str(job_payload.get("operation", "")),
        str(job_payload.get("finished_at") or job_payload.get("started_at") or ""),
    ]
    if detail_reason:
        detail_parts.append(detail_reason)
    if truncated:
        detail_parts.append(f"показаны последние {line_limit} строк")
    return {
        "title": "Лог",
        "subtitle": "Последний релевантный refresh",
        "status_label": status_label or _semantic_status_label(tone),
        "tone": tone,
        "detail": " · ".join(part for part in detail_parts if part),
        "preview_lines": preview_lines,
        "line_count": int(job_payload.get("log_line_count") or len(preview_lines)),
        "download_path": str(job_payload.get("download_path") or ""),
        "log_filename": str(job_payload.get("log_filename") or ""),
        "empty_message": "Лог пока пуст.",
    }


def _with_job_urls_from_job_snapshot(job_payload: Mapping[str, Any], job_path: str) -> dict[str, Any]:
    normalized = dict(job_payload)
    job_id = str(normalized.get("job_id") or "").strip()
    operation = str(normalized.get("operation") or "refresh").strip() or "refresh"
    if not job_id:
        return normalized
    normalized["job_path"] = f"{job_path}?job_id={job_id}"
    normalized["download_path"] = f"{job_path}?job_id={job_id}&format=text&download=1"
    normalized["log_filename"] = f"sheet-vitrina-v1-{operation}-{job_id}.txt"
    return normalized


def _build_web_vitrina_endpoint_summary_block(
    *,
    title: str,
    subtitle: str,
    records: Mapping[str, Mapping[str, Any]],
    ordered_source_keys: list[str],
    empty_message: str,
    block_updated_at: str,
    block_detail: str,
) -> dict[str, Any]:
    if not ordered_source_keys:
        return {
            "title": title,
            "subtitle": subtitle,
            "detail": block_detail,
            "updated_at": block_updated_at,
            "items": [],
            "empty_message": empty_message,
        }
    items = []
    for source_order, source_key in enumerate(ordered_source_keys):
        items.append(
            _build_endpoint_summary_item(
                source_key=source_key,
                record=records.get(source_key),
                source_order=source_order,
            )
        )
    if not any(item.get("status_label") for item in items):
        items = []
    return {
        "title": title,
        "subtitle": subtitle,
        "detail": block_detail,
        "updated_at": block_updated_at,
        "items": items,
        "empty_message": empty_message,
    }


def _build_web_vitrina_loading_table(
    *,
    upload_summary: Mapping[str, Any],
    today_date: str,
    yesterday_date: str,
    available_dates: Iterable[str],
    default_refresh_date: str,
    metric_labels_by_source: Mapping[str, list[str]],
    group_last_updated_at: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    items = list(upload_summary.get("items") or [])
    active_source_keys = _active_web_vitrina_source_keys()
    rows: list[dict[str, Any]] = []
    for item in items:
        item_payload = dict(item or {})
        source_key = str(item_payload.get("source_key") or item_payload.get("endpoint_id") or "").strip()
        if source_key not in active_source_keys:
            continue
        source_group_id = _source_group_id_for_source_key(source_key)
        today_status = _loading_table_status_for_slot(
            item_payload,
            target_date=today_date,
            temporal_slot=TEMPORAL_SLOT_TODAY_CURRENT,
        )
        yesterday_status = _loading_table_status_for_slot(
            item_payload,
            target_date=yesterday_date,
            temporal_slot=TEMPORAL_SLOT_YESTERDAY_CLOSED,
        )
        rows.append(
            {
                "source_key": source_key,
                "source_group_id": source_group_id,
                "source_label": str(
                    item_payload.get("label_ru")
                    or item_payload.get("endpoint_label")
                    or source_key
                ),
                "today": today_status,
                "today_reason": str(today_status["reason"]),
                "yesterday": yesterday_status,
                "yesterday_reason": str(yesterday_status["reason"]),
                "metric_labels": list(metric_labels_by_source.get(source_key) or []),
                "technical_endpoint": str(
                    item_payload.get("endpoint_label")
                    or item_payload.get("technical_text")
                    or item_payload.get("technical_key")
                    or source_key
                ),
            }
        )
    return {
        "title": "Загрузка данных",
        "subtitle": str(upload_summary.get("subtitle") or ""),
        "detail": str(upload_summary.get("detail") or ""),
        "updated_at": str(upload_summary.get("updated_at") or ""),
        "today_date": today_date,
        "yesterday_date": yesterday_date,
        "available_dates": _normalize_available_refresh_dates(available_dates, default_refresh_date=default_refresh_date),
        "default_refresh_date": default_refresh_date,
        "groups": _web_vitrina_loading_table_groups(
            group_last_updated_at or {},
            active_source_keys=active_source_keys,
            available_dates=_normalize_available_refresh_dates(
                available_dates,
                default_refresh_date=default_refresh_date,
            ),
            default_refresh_date=default_refresh_date,
        ),
        "columns": _web_vitrina_loading_table_columns(
            today_date=today_date,
            yesterday_date=yesterday_date,
        ),
        "rows": rows,
        "source_status_state": "loaded" if rows else "empty",
        "empty_message": str(
            upload_summary.get("empty_message")
            or "Status payload не содержит source rows для текущего среза. Повторите загрузку или смотрите лог."
        ),
    }


def _web_vitrina_loading_table_groups(
    group_last_updated_at: Mapping[str, str],
    *,
    active_source_keys: Iterable[str] | None = None,
    available_dates: Iterable[str] = (),
    default_refresh_date: str = "",
) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    active = set(active_source_keys or _active_web_vitrina_source_keys())
    normalized_available_dates = _normalize_available_refresh_dates(
        available_dates,
        default_refresh_date=default_refresh_date,
    )
    min_date = normalized_available_dates[0] if normalized_available_dates else ""
    max_date = normalized_available_dates[-1] if normalized_available_dates else ""
    for group_id in WEB_VITRINA_SOURCE_GROUP_ORDER:
        config = WEB_VITRINA_SOURCE_GROUPS[group_id]
        visible_source_keys = [key for key in config["source_keys"] if key in active]
        if not visible_source_keys:
            continue
        groups.append(
            {
                "group_id": group_id,
                "label": str(config["label_ru"]),
                "source_keys": visible_source_keys,
                "last_updated_at": str(group_last_updated_at.get(group_id) or ""),
                "refresh_action": {
                    "label": "Обновить группу",
                    "source_group_id": group_id,
                    "default_as_of_date": default_refresh_date,
                    "available_dates": normalized_available_dates,
                    "min_date": min_date,
                    "max_date": max_date,
                },
                "session_controls": group_id == "seller_portal_bot",
            }
        )
    return groups


def _active_web_vitrina_source_keys() -> frozenset[str]:
    """Return sources with at least one non-archived active-vitrina metric."""

    return frozenset(
        source_key
        for source_key, metric_keys in WEB_VITRINA_SOURCE_METRIC_KEYS.items()
        if any(metric_key not in ARCHIVED_PUBLIC_METRIC_KEYS for metric_key in metric_keys)
    )


def _active_incident_metric_catalog() -> list[dict[str, Any]]:
    """Build picker-only incident catalog without retired fact duplicates."""

    return [
        asdict(item)
        for item in filter_archived_public_metrics(
            extend_metrics_with_incident_stock_metrics([])
        )
    ]


def _normalize_available_refresh_dates(
    dates: Iterable[str],
    *,
    default_refresh_date: str,
) -> list[str]:
    normalized = {str(item).strip() for item in dates if str(item).strip()}
    if not normalized and default_refresh_date:
        normalized.add(default_refresh_date)
    return sorted(normalized)


def _default_group_refresh_date(dates: Iterable[str], *, preferred_date: str) -> str:
    normalized = sorted({str(item).strip() for item in dates if str(item).strip()})
    preferred = str(preferred_date or "").strip()
    if preferred and preferred in normalized:
        return preferred
    if normalized:
        return normalized[-1]
    return preferred


def _source_group_id_for_source_key(source_key: str) -> str:
    return WEB_VITRINA_SOURCE_KEY_TO_GROUP.get(str(source_key or "").strip(), "other_sources")


def _source_group_last_updated_at_for_snapshot(
    snapshot: SheetVitrinaV1Envelope,
    *,
    fallback_updated_at: str,
) -> dict[str, str]:
    metadata = dict(getattr(snapshot, "metadata", {}) or {})
    raw = metadata.get("source_group_last_updated_at")
    result = {str(key): str(value) for key, value in raw.items() if str(key) and str(value)} if isinstance(raw, Mapping) else {}
    for group_id in WEB_VITRINA_SOURCE_GROUP_ORDER:
        result.setdefault(group_id, fallback_updated_at)
    return result


def _source_group_last_updated_at_for_runtime_snapshot(
    runtime: RegistryUploadDbBackedRuntime,
    *,
    snapshot_as_of_date: str,
    fallback_updated_at: str,
) -> dict[str, str]:
    try:
        snapshot = runtime.load_sheet_vitrina_ready_snapshot_any_bundle(as_of_date=snapshot_as_of_date)
    except Exception:  # pragma: no cover - timestamp metadata is best-effort shell context
        return _source_group_updated_at_metadata(metadata={}, fallback_updated_at=fallback_updated_at)
    return _source_group_last_updated_at_for_snapshot(
        snapshot,
        fallback_updated_at=fallback_updated_at,
    )


def _web_vitrina_loading_table_columns(
    *,
    today_date: str,
    yesterday_date: str,
) -> list[dict[str, str]]:
    return [
        {"id": "source", "label": "Источник"},
        {"id": "today_status", "label": f"Сегодня: {today_date}"},
        {"id": "today_reason", "label": "Причина сегодня"},
        {"id": "yesterday_status", "label": f"Вчера: {yesterday_date}"},
        {"id": "yesterday_reason", "label": "Причина вчера"},
        {"id": "metrics", "label": "Метрики"},
        {"id": "technical_endpoint", "label": "Технический endpoint"},
    ]


def _build_activity_metric_labels_by_source(metrics: Iterable[Any]) -> dict[str, list[str]]:
    labels_by_key: dict[str, str] = {}
    for item in metrics:
        metric_key = str(getattr(item, "metric_key", "") or "").strip()
        label = str(getattr(item, "label_ru", "") or "").strip()
        enabled = bool(getattr(item, "enabled", True))
        if metric_key and metric_key not in ARCHIVED_PUBLIC_METRIC_KEYS and label and enabled:
            labels_by_key[metric_key] = label
    result: dict[str, list[str]] = {}
    for source_key, metric_keys in WEB_VITRINA_SOURCE_METRIC_KEYS.items():
        labels: list[str] = []
        seen: set[str] = set()
        for metric_key in metric_keys:
            label = labels_by_key.get(metric_key)
            if not label or label in seen:
                continue
            labels.append(label)
            seen.add(label)
        result[source_key] = labels
    return result


def _build_endpoint_summary_item(
    *,
    source_key: str,
    record: Mapping[str, Any] | None,
    source_order: int,
) -> dict[str, Any]:
    copy = _web_vitrina_activity_item_copy(source_key)
    tone = str((record or {}).get("tone") or "warning")
    status_label = str((record or {}).get("status_label") or _semantic_status_label(tone))
    severity_rank = _activity_tone_rank(tone)
    if record is None:
        return {
            "endpoint_id": source_key,
            "endpoint_label": copy["endpoint_label"],
            "source_key": source_key,
            "label_ru": copy["label_ru"],
            "description_ru": copy["description_ru"],
            "reason_ru": "обновление не подтверждено",
            "technical_key": copy["technical_key"],
            "technical_text": copy["technical_text"],
            "status_label": "Внимание",
            "tone": "warning",
            "detail": "обновление не подтверждено",
            "slot_statuses": [],
            "severity_rank": _activity_tone_rank("warning"),
            "source_order": source_order,
        }
    reason_ru = _activity_reason_ru(
        tone=tone,
        detail=str(record.get("detail") or ""),
        note=str(record.get("note") or ""),
    )
    detail = _activity_summary_detail(
        description_ru=copy["description_ru"],
        reason_ru=reason_ru,
        fallback_detail=str(record.get("detail") or "").strip(),
    )
    return {
        "endpoint_id": source_key,
        "endpoint_label": copy["endpoint_label"],
        "source_key": source_key,
        "label_ru": copy["label_ru"],
        "description_ru": copy["description_ru"],
        "reason_ru": reason_ru,
        "technical_key": copy["technical_key"],
        "technical_text": copy["technical_text"],
        "status_label": status_label,
        "tone": tone,
        "detail": detail,
        "slot_statuses": _activity_slot_statuses(record),
        "severity_rank": severity_rank,
        "source_order": source_order,
    }


def _activity_slot_statuses(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    statuses: list[dict[str, Any]] = []
    for raw_slot in record.get("slots") or []:
        slot = dict(raw_slot or {})
        tone = str(slot.get("tone") or slot.get("status") or "warning").strip() or "warning"
        reason = _activity_reason_ru(
            tone=tone,
            detail=str(slot.get("reason") or ""),
            note=str(slot.get("note") or ""),
        )
        statuses.append(
            {
                "temporal_slot": str(slot.get("temporal_slot") or "snapshot"),
                "status": str(slot.get("status") or tone),
                "tone": tone,
                "status_label": str(slot.get("label") or _semantic_status_label(tone)),
                "reason": reason or ("Готово" if tone == "success" else _activity_reason_fallback(tone)),
                "snapshot_date": str(slot.get("snapshot_date") or ""),
                "date": str(slot.get("date") or ""),
                "date_from": str(slot.get("date_from") or ""),
                "date_to": str(slot.get("date_to") or ""),
                "kind": str(slot.get("kind") or "").strip().lower(),
                "note": str(slot.get("note") or "").strip(),
                "requested_count": _coerce_int(slot.get("requested_count")),
                "covered_count": _coerce_int(slot.get("covered_count")),
            }
        )
    return statuses


def _loading_table_status_for_slot(
    item: Mapping[str, Any],
    *,
    target_date: str,
    temporal_slot: str,
) -> dict[str, str]:
    source_key = str(item.get("source_key") or item.get("endpoint_id") or "").strip()
    temporal_policy = effective_source_temporal_policy(source_key, "")
    all_slots = [dict(slot) for slot in (item.get("slot_statuses") or [])]
    has_confirmed_yesterday_success = any(
        _loading_slot_has_confirmed_success(slot)
        for slot in all_slots
        if str(slot.get("temporal_slot") or "") == TEMPORAL_SLOT_YESTERDAY_CLOSED
    )
    matching_slots = [
        dict(slot)
        for slot in all_slots
        if _activity_slot_matches_date_or_slot(slot, target_date=target_date, temporal_slot=temporal_slot)
    ]
    if not matching_slots:
        nonblocking_reason = source_nonblocking_slot_reason(
            source_key=source_key,
            temporal_policy=temporal_policy,
            temporal_slot=temporal_slot,
            slot_outcome={},
            has_confirmed_yesterday_success=has_confirmed_yesterday_success,
        )
        if nonblocking_reason:
            return {
                "date": target_date,
                "ok": True,
                "label": "OK",
                "tone": "success",
                "reason": nonblocking_reason,
            }
        fallback_reason = str(item.get("reason_ru") or item.get("detail") or "").strip()
        return {
            "date": target_date,
            "ok": False,
            "label": "не OK",
            "tone": "error",
            "reason": fallback_reason or "нет подтверждённого статуса за дату",
        }
    worst_slot = sorted(
        matching_slots,
        key=lambda slot: _loading_slot_rank(
            source_key=source_key,
            temporal_policy=temporal_policy,
            temporal_slot=temporal_slot,
            slot=slot,
            has_confirmed_yesterday_success=has_confirmed_yesterday_success,
        ),
    )[0]
    ok = _loading_slot_is_semantic_ok(
        source_key=source_key,
        temporal_policy=temporal_policy,
        temporal_slot=temporal_slot,
        slot=worst_slot,
        has_confirmed_yesterday_success=has_confirmed_yesterday_success,
    )
    return {
        "date": target_date,
        "ok": ok,
        "label": "OK" if ok else "не OK",
        "tone": "success" if ok else "error",
        "reason": _loading_slot_reason(
            ok=ok,
            source_key=source_key,
            temporal_policy=temporal_policy,
            temporal_slot=temporal_slot,
            slot=worst_slot,
            has_confirmed_yesterday_success=has_confirmed_yesterday_success,
        ),
    }


def _loading_slot_rank(
    *,
    source_key: str,
    temporal_policy: str,
    temporal_slot: str,
    slot: Mapping[str, Any],
    has_confirmed_yesterday_success: bool,
) -> int:
    if _loading_slot_is_semantic_ok(
        source_key=source_key,
        temporal_policy=temporal_policy,
        temporal_slot=temporal_slot,
        slot=slot,
        has_confirmed_yesterday_success=has_confirmed_yesterday_success,
    ):
        return _activity_tone_rank("success")
    return _activity_tone_rank(str(slot.get("tone") or slot.get("status") or "warning"))


def _loading_slot_is_semantic_ok(
    *,
    source_key: str,
    temporal_policy: str,
    temporal_slot: str,
    slot: Mapping[str, Any],
    has_confirmed_yesterday_success: bool,
) -> bool:
    if not slot_counts_toward_source_status(
        source_key=source_key,
        temporal_policy=temporal_policy,
        temporal_slot=temporal_slot,
        slot_outcome=slot,
        has_confirmed_yesterday_success=has_confirmed_yesterday_success,
    ):
        return True
    if _loading_slot_has_confirmed_success(slot):
        return True
    return False


def _loading_slot_has_confirmed_success(slot: Mapping[str, Any]) -> bool:
    status = str(slot.get("status") or slot.get("tone") or "").strip()
    kind = str(slot.get("kind") or "").strip().lower()
    note = str(slot.get("note") or "").strip()
    if _status_note_is_unverified_closed_day_fallback(note):
        return False
    if kind == "incomplete" and _status_note_has_accepted_stage_fallback(note):
        return True
    if status == "success":
        return True
    return kind == "success" and _status_note_is_latest_confirmed(note)


def _loading_slot_reason(
    *,
    ok: bool,
    source_key: str,
    temporal_policy: str,
    temporal_slot: str,
    slot: Mapping[str, Any],
    has_confirmed_yesterday_success: bool,
) -> str:
    if ok:
        nonblocking_reason = source_nonblocking_slot_reason(
            source_key=source_key,
            temporal_policy=temporal_policy,
            temporal_slot=temporal_slot,
            slot_outcome=slot,
            has_confirmed_yesterday_success=has_confirmed_yesterday_success,
        )
        if nonblocking_reason:
            return nonblocking_reason
        note = str(slot.get("note") or "")
        if _status_note_has_zero_stock_stage_bucket(note):
            return _humanize_note(note) or "1C source свежий; отсутствующий bucket трактуется как нулевой остаток"
        if _status_note_has_accepted_stage_fallback(note):
            return _humanize_note(note) or "использована ранее принятая server-side версия"
        if _status_note_is_latest_confirmed(note):
            return _humanize_note(note) or "использована последняя подтверждённая версия"
        return "Готово"
    tone = str(slot.get("tone") or slot.get("status") or "warning")
    return str(slot.get("reason") or _activity_reason_fallback(tone))


def _activity_slot_matches_date_or_slot(
    slot: Mapping[str, Any],
    *,
    target_date: str,
    temporal_slot: str,
) -> bool:
    if str(slot.get("temporal_slot") or "") == temporal_slot:
        return True
    for key in ("snapshot_date", "date", "date_from", "date_to"):
        if str(slot.get(key) or "") == target_date:
            return True
    return False


def _extract_upload_source_records_from_job(
    latest_job: Mapping[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    if latest_job is None:
        return {}
    result_payload = latest_job.get("result") or {}
    source_outcomes = result_payload.get("source_outcomes")
    if isinstance(source_outcomes, list) and source_outcomes:
        return _extract_source_records_from_outcomes(source_outcomes)
    records: dict[str, dict[str, Any]] = {}
    for line in latest_job.get("log_lines") or []:
        parsed = _parse_log_event_line(str(line))
        if parsed is None:
            continue
        event, fields = parsed
        if event != "source_step_finish":
            continue
        source_key = str(fields.get("source") or "").strip()
        if not source_key:
            continue
        _accumulate_source_record(
            records=records,
            source_key=source_key,
            temporal_slot=str(fields.get("temporal_slot") or ""),
            kind=str(fields.get("kind") or ""),
            note=str(fields.get("note") or ""),
            requested_count=_coerce_int(fields.get("requested_count")),
            covered_count=_coerce_int(fields.get("covered_count")),
        )
    return _finalize_source_records(records)


def _extract_source_records_from_outcomes(
    source_outcomes: list[Mapping[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    for outcome in source_outcomes or []:
        source_key = str(outcome.get("source_key") or "").strip()
        if not source_key:
            continue
        records[source_key] = {
            "status": str(outcome.get("status") or "warning"),
            "tone": str(outcome.get("tone") or outcome.get("status") or "warning"),
            "status_label": str(outcome.get("label") or _semantic_status_label(str(outcome.get("status") or "warning"))),
            "detail": str(outcome.get("reason") or "").strip(),
            "note": "",
            "slots": list(outcome.get("slots") or []),
        }
    return records


def _collect_activity_source_keys(
    upload_records: Mapping[str, Mapping[str, Any]],
    update_records: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    seen = (set(WEB_VITRINA_SOURCE_METRIC_KEYS) | set(upload_records) | set(update_records)) - {"spp_proxy"}
    ordered = [source_key for source_key in SOURCE_DIAGNOSTIC_SPECS if source_key in seen]
    extras = sorted(source_key for source_key in seen if source_key not in SOURCE_DIAGNOSTIC_SPECS)
    return ordered + extras


def _ordered_activity_source_keys(
    source_keys: Iterable[str],
    records: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    ordered = list(source_keys)
    canonical_order = {source_key: index for index, source_key in enumerate(ordered)}
    return sorted(
        ordered,
        key=lambda source_key: (
            _activity_tone_rank(str((records.get(source_key) or {}).get("tone") or "warning")),
            canonical_order.get(source_key, len(canonical_order)),
            source_key,
        ),
    )


def _accumulate_source_record(
    *,
    records: dict[str, dict[str, Any]],
    source_key: str,
    temporal_slot: str,
    kind: str,
    note: str,
    requested_count: int = 0,
    covered_count: int = 0,
) -> None:
    bucket = records.setdefault(
        source_key,
        {
            "slot_records": [],
        },
    )
    normalized_slot = temporal_slot or "snapshot"
    status = _semantic_status_from_kind(
        kind=kind,
        note=note,
        requested_count=requested_count,
        covered_count=covered_count,
    )
    bucket["slot_records"].append(
        {
            "temporal_slot": normalized_slot,
            "status": status,
            "kind": str(kind or "").strip().lower(),
            "note": str(note or "").strip(),
            "requested_count": requested_count,
            "covered_count": covered_count,
            "reason": _slot_reason_from_log_record(
                kind=kind,
                note=note,
                requested_count=requested_count,
                covered_count=covered_count,
            ),
        }
    )


def _finalize_source_records(
    records: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    finalized: dict[str, dict[str, Any]] = {}
    for source_key, record in records.items():
        slot_records = list(record.get("slot_records") or [])
        if not slot_records:
            continue
        reduction = reduce_source_temporal_semantics(
            source_key=source_key,
            temporal_policy="",
            slot_outcomes=slot_records,
        )
        tone = str(reduction["status"])
        finalized[source_key] = {
            "status": tone,
            "tone": tone,
            "status_label": _semantic_status_label(tone),
            "detail": str(reduction["reason"]),
            "note": "",
            "slots": slot_records,
        }
    return finalized


def _semantic_status_from_kind(
    *,
    kind: str,
    note: str,
    requested_count: int,
    covered_count: int,
) -> str:
    normalized_kind = str(kind).strip().lower()
    if normalized_kind in {"error", "closure_exhausted"}:
        return "error"
    if normalized_kind in {
        "missing",
        "incomplete",
        "not_available",
        "blocked",
        "closure_pending",
        "closure_retrying",
        "closure_rate_limited",
        "not_found",
    }:
        return "warning"
    if normalized_kind != "success":
        return "warning"
    if _note_requires_warning(note):
        return "warning"
    if requested_count > 0 and covered_count < requested_count:
        return "warning"
    return "success"


def _slot_reason_from_log_record(
    *,
    kind: str,
    note: str,
    requested_count: int,
    covered_count: int,
) -> str:
    normalized_kind = str(kind).strip().lower()
    human_note = _humanize_note(note)
    if normalized_kind == "success" and requested_count > 0 and covered_count < requested_count:
        return _coverage_reason(requested_count=requested_count, covered_count=covered_count)
    if normalized_kind == "incomplete":
        if human_note:
            return human_note
        return _coverage_reason(requested_count=requested_count, covered_count=covered_count)
    if normalized_kind in {"closure_pending", "closure_retrying", "closure_rate_limited"} and human_note:
        return human_note
    if normalized_kind == "closure_exhausted":
        return human_note or "retry исчерпан"
    if human_note:
        return human_note
    if normalized_kind == "success":
        return "обновление подтверждено"
    if normalized_kind == "missing":
        return "данные не получены"
    if normalized_kind == "not_available":
        return "источник не обновлялся"
    if normalized_kind == "not_found":
        return "источник не вернул данные"
    return normalized_kind or "нужна проверка"


def _slot_sort_key(slot: str) -> tuple[int, str]:
    if slot == TEMPORAL_SLOT_YESTERDAY_CLOSED:
        return (0, slot)
    if slot == TEMPORAL_SLOT_TODAY_CURRENT:
        return (1, slot)
    if slot == "snapshot":
        return (2, slot)
    return (3, slot)


def _slot_label(slot: str) -> str:
    if slot == TEMPORAL_SLOT_YESTERDAY_CLOSED:
        return "вчера"
    if slot == TEMPORAL_SLOT_TODAY_CURRENT:
        return "сегодня"
    if slot == "snapshot":
        return "срез"
    return slot


def _coverage_reason(*, requested_count: int, covered_count: int) -> str:
    if requested_count <= 0:
        return "покрытие не подтверждено"
    if covered_count <= 0:
        return f"нет покрытия по {requested_count} позициям"
    return f"покрыто {covered_count} из {requested_count}"


def _coerce_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value or "").strip()
    if not text:
        return 0
    try:
        return int(text)
    except ValueError:
        return 0


def _humanize_note(note: str) -> str:
    normalized = str(note or "").strip()
    if not normalized:
        return ""
    if "zero_stock_stage_buckets=" in normalized:
        buckets = _note_value(normalized, "zero_stock_stage_buckets")
        bucket_text = f": {buckets}" if buckets else ""
        return (
            f"1C source свежий: stage bucket{bucket_text} отсутствует по active SKU; "
            "трактуется как нулевой остаток"
        )
    if "missing_stage_buckets=" in normalized:
        missing = _note_value(normalized, "missing_stage_buckets")
        bucket_text = f": {missing}" if missing else ""
        fallback = _note_value(normalized, "accepted_fallback_stage_buckets")
        if fallback:
            return (
                f"1C не вернула stage bucket{bucket_text}; "
                "строки bucket заполнены из ранее принятой server-side версии"
            )
        return f"1C не вернула stage bucket{bucket_text}; строки bucket оставлены blank без fake zeros"
    replacements = (
        (
            "seller_portal_session_invalid",
            "сессия seller portal больше не действует; требуется повторный вход",
        ),
        (
            "seller_portal_session_missing",
            "сессия seller portal отсутствует; требуется повторный вход",
        ),
        (
            "seller_portal_wrong_supplier",
            "после входа выбран не тот кабинет; требуется recovery с переключением supplier",
        ),
        (
            "source is not available for today_current in the bounded live contour; today column stays blank instead of inventing fresh values",
            "текущий день для этого источника не требуется",
        ),
        (
            "source is current-only in the bounded live contour; yesterday_closed is left blank instead of backfilling current values into a closed-day column",
            "закрытый день materialize-ится через current-rollover",
        ),
        (
            "current-snapshot-only yesterday_closed requires a prior accepted current snapshot for requested date; endpoint has no historical date parameter, so current values are not backfilled into a closed-day column",
            "нет ранее принятого current snapshot для этой даты; текущие значения не подставлены в закрытый день",
        ),
        (
            "resolution_rule=accepted_closed_preserved_after_invalid_attempt",
            "использована последняя подтверждённая закрытая версия",
        ),
        (
            "resolution_rule=accepted_current_preserved_after_invalid_attempt",
            "использована последняя подтверждённая текущая версия",
        ),
        (
            "resolution_rule=accepted_closed_from_prior_current_snapshot",
            "использована подтверждённая версия предыдущего дня",
        ),
        (
            "resolution_rule=accepted_closed_from_prior_current_cache",
            "использована подтверждённая версия из runtime cache",
        ),
        (
            "resolution_rule=accepted_closed_runtime_snapshot",
            "использована последняя подтверждённая закрытая версия",
        ),
        (
            "resolution_rule=accepted_closed_from_interval_replay",
            "использована сохранённая закрытая версия из interval replay",
        ),
        (
            "resolution_rule=accepted_prior_current_runtime_cache",
            "использована подтверждённая версия из runtime cache",
        ),
        (
            "resolution_rule=exact_date_stocks_history_runtime_cache",
            "использована сохранённая версия на точную дату",
        ),
        (
            "resolution_rule=exact_date_promo_current_runtime_cache",
            "использована сохранённая версия на точную дату",
        ),
        (
            "resolution_rule=exact_date_runtime_cache",
            "использована сохранённая версия на точную дату",
        ),
        (
            "invalid_exact_snapshot=zero_filled_seller_funnel_snapshot",
            "источник вернул нулевой результат",
        ),
        (
            "invalid_exact_snapshot=zero_filled_web_source_snapshot",
            "источник вернул нулевой результат",
        ),
        (
            "invalid_exact_snapshot=zero_filled_prices_snapshot",
            "источник вернул нулевой результат",
        ),
        (
            "invalid_exact_snapshot=zero_filled_ads_bids_snapshot",
            "источник вернул нулевой результат",
        ),
        (
            "invalid_exact_snapshot=promo_live_source_incomplete",
            "получена неполная версия",
        ),
        ("no payload returned", "данные не получены"),
    )
    for marker, message in replacements:
        if marker in normalized:
            return message
    if "closure_state=closure_retrying" in normalized:
        return "источник ещё не закрылся на нужную дату; будет повторная попытка"
    if "closure_state=closure_pending" in normalized:
        return "источник ещё не закрылся на нужную дату"
    if "closure_state=closure_rate_limited" in normalized:
        return "источник ограничил запросы; повторная попытка запланирована"
    if "closure_state=closure_exhausted" in normalized:
        return "повторные попытки исчерпаны"
    if "resolution_rule=latest_effective_from<=slot_date" in normalized:
        return ""
    return normalized


def _note_value(note: str, key: str) -> str:
    prefix = f"{key}="
    for part in str(note or "").split(";"):
        text = part.strip()
        if text.startswith(prefix):
            return text[len(prefix):].strip()
    return ""


def _note_requires_warning(note: str) -> bool:
    normalized = str(note or "").strip()
    if not normalized:
        return False
    if _status_note_is_unverified_closed_day_fallback(normalized):
        return True
    preserved_closed_day_markers = {
        "accepted_closed_from_prior_current_snapshot",
        "accepted_closed_preserved_after_invalid_attempt",
        "accepted_current_preserved_after_invalid_attempt",
        "exact_date_provisional_runtime_cache",
    }
    if any(marker in normalized for marker in preserved_closed_day_markers):
        return True
    if _status_note_is_latest_confirmed(normalized):
        return False
    success_markers = {
        "resolution_rule=accepted_closed_current_attempt",
        "resolution_rule=accepted_current_current_attempt",
        "resolution_rule=latest_effective_from<=slot_date",
    }
    if any(marker in normalized for marker in success_markers):
        return False
    warning_markers = {
        "runtime_cache",
        "preserved_after_invalid_attempt",
        "resolution_rule=accepted_closed_from_",
        "resolution_rule=accepted_closed_runtime_snapshot",
        "resolution_rule=accepted_prior_current_runtime_cache",
    }
    return any(marker in normalized for marker in warning_markers)


def _status_note_is_latest_confirmed(note: str) -> bool:
    normalized = str(note or "").strip().lower()
    if not normalized:
        return False
    if _status_note_is_unverified_closed_day_fallback(normalized):
        return False
    latest_confirmed_tokens = (
        "latest_confirmed",
        "fallback",
        "runtime_cache",
        "accepted_closed_runtime_snapshot",
        "accepted_current_runtime_snapshot",
        "accepted_closed_from_prior_current_snapshot",
        "accepted_closed_from_prior_current_cache",
        "accepted_prior_current_runtime_cache",
        "exact_date_provisional_runtime_cache",
        "accepted_closed_from_interval_replay",
        "accepted_current_from_prior",
        "accepted_closed_preserved_after_invalid_attempt",
        "accepted_current_preserved_after_invalid_attempt",
        "exact_date_stocks_history_runtime_cache",
        "exact_date_promo_current_runtime_cache",
        "exact_date_runtime_cache",
    )
    return any(token in normalized for token in latest_confirmed_tokens)


def _status_note_has_accepted_stage_fallback(note: str) -> bool:
    normalized = str(note or "").strip().lower()
    return "accepted_fallback_stage_buckets=" in normalized


def _status_note_has_zero_stock_stage_bucket(note: str) -> bool:
    normalized = str(note or "").strip().lower()
    return "zero_stock_stage_buckets=" in normalized


def _status_note_is_unverified_closed_day_fallback(note: str) -> bool:
    normalized = str(note or "").strip().lower()
    return "accepted_current_from_prior_closed_day_latest_confirmed" in normalized


def _worst_tone(statuses: Iterable[str]) -> str:
    values = [str(item or "").strip() for item in statuses]
    if any(item == "error" for item in values):
        return "error"
    if any(item == "warning" for item in values):
        return "warning"
    return "success"


def _activity_tone_rank(tone: str) -> int:
    return WEB_VITRINA_ACTIVITY_TONE_RANK.get(str(tone or "").strip(), 4)


def _web_vitrina_activity_item_copy(source_key: str) -> dict[str, str]:
    spec = SOURCE_DIAGNOSTIC_SPECS.get(source_key, {})
    item_copy = WEB_VITRINA_ACTIVITY_ITEM_COPY.get(source_key, {})
    endpoint_label = str(spec.get("endpoint") or "").strip()
    technical_parts = [source_key] if source_key else []
    if endpoint_label:
        technical_parts.append(endpoint_label)
    return {
        "label_ru": str(item_copy.get("label_ru") or source_key),
        "description_ru": str(item_copy.get("description_ru") or ""),
        "technical_key": source_key,
        "technical_text": " · ".join(part for part in technical_parts if part),
        "endpoint_label": endpoint_label,
    }


def _activity_reason_ru(*, tone: str, detail: str, note: str) -> str:
    normalized_tone = str(tone or "").strip()
    if normalized_tone == "success":
        return ""
    candidate = _humanize_activity_reason_text(detail, tone=normalized_tone) or _humanize_activity_reason_text(
        note,
        tone=normalized_tone,
    )
    if candidate:
        return candidate
    if normalized_tone == "error":
        return "источник завершился ошибкой, подробности доступны в логе"
    if normalized_tone == "warning":
        return "обновление не подтверждено, подробности доступны в логе"
    return ""


def _humanize_activity_reason_text(text: str, *, tone: str = "") -> str:
    normalized = _normalize_activity_reason_text(text)
    if not normalized:
        return ""
    parts: list[tuple[int, int, str]] = []
    for index, raw_part in enumerate(normalized.split(" · ")):
        prefix, body = _split_activity_reason_part(raw_part)
        humanized = _summarize_activity_reason_part(body, prefix=prefix)
        if not humanized:
            continue
        parts.append((_activity_reason_part_rank(body, humanized), index, humanized))
    deduplicated = list(
        dict.fromkeys(
            summary
            for _rank, _index, summary in sorted(parts, key=lambda item: (item[0], item[1], item[2]))
        )
    )
    if deduplicated:
        if len(deduplicated) == 1:
            single = deduplicated[0]
            for prefix in ("сегодня ", "вчера ", "за вчера ", "срез "):
                if single.startswith(prefix):
                    return _truncate_activity_reason(single[len(prefix) :].strip())
        return _truncate_activity_reason("; ".join(deduplicated[:2]))
    if _looks_like_technical_activity_reason_text(normalized):
        return _activity_reason_fallback(tone)
    humanized_note = _humanize_note(normalized)
    if humanized_note and humanized_note != normalized:
        return _truncate_activity_reason(humanized_note)
    if normalized == "обновление подтверждено":
        return ""
    return _truncate_activity_reason(normalized)


def _normalize_activity_reason_text(text: str) -> str:
    return " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())


def _split_activity_reason_part(part: str) -> tuple[str, str]:
    normalized = str(part or "").strip()
    if ": " not in normalized:
        return "", normalized
    prefix_candidate, body = normalized.split(": ", 1)
    if prefix_candidate not in {"вчера", "сегодня", "snapshot", "срез"}:
        return "", normalized
    prefix = "срез" if prefix_candidate == "snapshot" else prefix_candidate
    return prefix, body.strip()


def _summarize_activity_reason_part(text: str, *, prefix: str = "") -> str:
    normalized = _normalize_activity_reason_text(text)
    if not normalized:
        return ""
    lowered = normalized.lower()
    if _activity_reason_is_success_only(lowered):
        return ""

    rate_limited = _activity_reason_has_any(
        lowered,
        "429",
        "too many requests",
        "retry-after",
        "rate limit",
        "ограничил запросы",
        "closure_rate_limited",
    )
    session_invalid = _activity_reason_has_any(
        lowered,
        "seller_portal_session_invalid",
        "seller_portal_session_missing",
        "seller_portal_wrong_supplier",
        "manual_relogin_required=login_and_save_state",
    )
    sync_failed = _activity_reason_has_any(
        lowered,
        "current_day_web_source_sync_failed=",
        "closed_day_sync_error=",
        "sync failed",
    )
    timeout = _activity_reason_has_any(
        lowered,
        "timeout",
        "timed out",
        "response not captured",
        "not captured",
        "deadline exceeded",
    )
    no_data = _activity_reason_has_any(
        lowered,
        "no payload returned",
        "payload не materialized",
        "payload not materialized",
        "источник не вернул payload",
        "данные не получены",
    )
    empty = _activity_reason_has_any(
        lowered,
        "no compact ads rows returned",
        "empty result",
        "empty payload",
        "пустой результат",
        "вернул пустой результат",
    )
    zero = _activity_reason_has_any(
        lowered,
        "zero_filled",
        "нулев",
    ) or ("invalid_exact_snapshot" in lowered and "=0" in lowered)
    incomplete = _activity_reason_has_any(
        lowered,
        "promo_live_source_incomplete",
        "получена неполная версия",
        "incomplete",
    )
    missing_public_buyer_price_count = _activity_reason_marker_value(
        lowered,
        marker="missing_public_buyer_price=",
    )
    requested_date_mismatch = (
        ("requested_date=" in lowered and "latest_available_date=" in lowered)
        or ("requested_window=" in lowered and "latest_available_window=" in lowered)
    )
    blocked = _activity_reason_has_any(
        lowered,
        "collector_status=blocked",
        "источник помечен как blocked",
        "source is blocked",
    )
    not_refreshed = _activity_reason_has_any(
        lowered,
        "persisted status не содержит итог по источнику",
        "слот не обновлялся",
        "not refreshed",
        "неактуаль",
        "stale",
        "invalid_exact_snapshot",
    )
    unchanged = _activity_reason_has_any(
        lowered,
        "unchanged",
        "no-op",
        "not changed",
        "обновление не изменило",
    )

    failure_clause = ""
    if session_invalid:
        failure_clause = (
            "после входа выбран не тот кабинет; требуется повторный recovery"
            if "seller_portal_wrong_supplier" in lowered
            else "сессия seller portal больше не действует; требуется повторный вход"
        )
    elif rate_limited and sync_failed and timeout:
        failure_clause = "источник временно ограничил запросы, а дополнительная синхронизация завершилась по таймауту"
    elif rate_limited and sync_failed:
        failure_clause = "источник временно ограничил запросы, а дополнительная синхронизация завершилась с ошибкой"
    elif rate_limited:
        failure_clause = "источник временно ограничил запросы"
    elif sync_failed and timeout:
        failure_clause = "дополнительная синхронизация завершилась по таймауту"
    elif sync_failed:
        failure_clause = "дополнительная синхронизация завершилась с ошибкой"
    elif timeout:
        failure_clause = "запрос завершился по таймауту"

    data_clause = ""
    if missing_public_buyer_price_count:
        data_clause = f"публичная цена WB не получена для {missing_public_buyer_price_count} SKU"
    elif "missing_public_buyer_price" in lowered:
        data_clause = "публичная цена WB не получена для части SKU"
    elif no_data:
        data_clause = "данные не получены"
    elif empty:
        data_clause = "источник вернул пустой результат"
    elif zero:
        data_clause = "источник вернул нулевые данные, обновление не подтверждено"
    elif incomplete:
        data_clause = "получена неполная версия"
    elif requested_date_mismatch:
        data_clause = "получены данные за предыдущую доступную дату"
    elif blocked:
        data_clause = "источник временно недоступен"
    elif unchanged:
        data_clause = "обновление не изменило данные"
    elif not_refreshed:
        data_clause = "обновление не подтверждено"

    state_clause = ""
    if _activity_reason_has_any(lowered, "closure_state=closure_exhausted", "retry для closed-day snapshot исчерпан"):
        state_clause = "повторные попытки исчерпаны"
    elif _activity_reason_has_any(
        lowered,
        "closure_state=closure_retrying",
        "closed-day snapshot ещё не принят; будет retry",
        "closed-day snapshot ещё не готов; ожидается retry",
    ):
        state_clause = "повторная попытка уже запланирована"
    elif "closure_state=closure_pending" in lowered:
        state_clause = "источник ещё не закрылся на нужную дату"
    elif _activity_reason_has_any(
        lowered,
        "resolution_rule=accepted_closed_from_prior_current_cache",
        "resolution_rule=accepted_prior_current_runtime_cache",
        "resolution_rule=exact_date_stocks_history_runtime_cache",
        "resolution_rule=exact_date_promo_current_runtime_cache",
        "resolution_rule=exact_date_runtime_cache",
        "runtime cache",
    ):
        state_clause = "использована подтверждённая версия из runtime cache"
    elif _activity_reason_has_any(
        lowered,
        "resolution_rule=accepted_closed_preserved_after_invalid_attempt",
        "resolution_rule=accepted_current_preserved_after_invalid_attempt",
        "resolution_rule=accepted_closed_from_prior_current_snapshot",
        "resolution_rule=accepted_closed_runtime_snapshot",
        "resolution_rule=accepted_closed_from_interval_replay",
        "interval_replay",
        "interval replay",
        "сохранён ранее принятый closed snapshot после невалидной попытки",
        "использован ранее принятый current snapshot предыдущего дня",
        "использована последняя подтверждённая закрытая версия",
    ):
        state_clause = "использована последняя подтверждённая версия"

    primary_clause = _join_activity_reason_clauses(data_clause, failure_clause)
    clauses = [clause for clause in (primary_clause, state_clause) if clause]
    if not clauses:
        mapped = _mapped_activity_reason_text(normalized)
        if not mapped:
            return ""
        clauses = [mapped]
    summary = "; ".join(dict.fromkeys(clauses[:2]))
    return _apply_activity_reason_prefix(summary, prefix)


def _mapped_activity_reason_text(text: str) -> str:
    replacements = (
        ("seller_portal_session_invalid", "сессия seller portal больше не действует; требуется повторный вход"),
        ("seller_portal_session_missing", "сессия seller portal отсутствует; требуется повторный вход"),
        ("seller_portal_wrong_supplier", "после входа выбран не тот кабинет; требуется recovery с переключением supplier"),
        ("Persisted STATUS не содержит итог по источнику", "итог по источнику не подтверждён"),
        ("payload не materialized", "данные не получены"),
        ("источник не вернул payload", "данные не получены"),
        ("слот не обновлялся в текущем contour", "источник не обновлялся"),
        ("источник помечен как blocked в текущем contour", "источник временно недоступен"),
        ("использован сохранённый current snapshot из runtime cache", "использована подтверждённая версия из runtime cache"),
        ("использован ранее принятый current snapshot из runtime cache", "использована подтверждённая версия из runtime cache"),
        ("использован ранее принятый closed-day snapshot", "использована последняя подтверждённая версия"),
        ("использована сохранённая закрытая версия из interval replay", "использована сохранённая закрытая версия"),
        ("closed-day snapshot ещё не готов; ожидается retry", "источник ещё не закрылся на нужную дату"),
        ("closed-day snapshot ещё не принят; будет retry", "источник ещё не закрылся на нужную дату"),
        ("retry для closed-day snapshot исчерпан", "повторные попытки исчерпаны"),
        ("источник ограничил запросы; retry запланирован", "источник ограничил запросы; повторная попытка запланирована"),
        ("источник не вернул данные на точную дату", "данные на нужную дату не получены"),
        ("обновление подтверждено", ""),
    )
    for marker, replacement in replacements:
        if marker in text:
            return replacement
    humanized_note = _humanize_note(text)
    if humanized_note and humanized_note != text:
        return humanized_note
    if _looks_like_technical_activity_reason_text(text):
        return ""
    return text


def _activity_reason_has_any(text: str, *markers: str) -> bool:
    return any(marker in text for marker in markers)


def _activity_reason_marker_value(text: str, *, marker: str) -> str:
    marker_index = text.find(marker)
    if marker_index < 0:
        return ""
    raw_value = text[marker_index + len(marker) :].split(";", 1)[0].split(" ", 1)[0].strip()
    return "".join(ch for ch in raw_value if ch.isdigit())


def _activity_reason_part_rank(raw_text: str, humanized: str) -> int:
    lowered = _normalize_activity_reason_text(raw_text).lower()
    if _activity_reason_has_any(
        lowered,
        "429",
        "too many requests",
        "timeout",
        "timed out",
        "current_day_web_source_sync_failed=",
        "closed_day_sync_error=",
        "no payload returned",
        "empty result",
        "zero_filled",
        "invalid_exact_snapshot",
        "collector_status=blocked",
        "missing_public_buyer_price",
    ):
        return 0
    if _activity_reason_has_any(
        humanized.lower(),
        "использована",
        "повторная попытка",
        "источник ещё не закрылся",
    ):
        return 1
    return 2


def _activity_reason_is_success_only(lowered: str) -> bool:
    success_markers = (
        "resolution_rule=accepted_closed_current_attempt",
        "resolution_rule=accepted_current_current_attempt",
        "resolution_rule=latest_effective_from<=slot_date",
        "resolution_rule=explicit_or_latest_date_match",
        "accepted_at=",
    )
    if not any(marker in lowered for marker in success_markers):
        return False
    non_success_markers = (
        "invalid_exact_snapshot",
        "current_day_web_source_sync_failed=",
        "closed_day_sync_error=",
        "collector_status=blocked",
        "429",
        "too many requests",
        "timeout",
        "timed out",
        "no payload returned",
        "empty result",
        "no compact ads rows returned",
        "missing_public_buyer_price",
        "runtime cache",
        "preserved_after_invalid_attempt",
        "accepted_closed_from_",
    )
    return not any(marker in lowered for marker in non_success_markers)


def _join_activity_reason_clauses(primary: str, secondary: str) -> str:
    first = str(primary or "").strip()
    second = str(secondary or "").strip()
    if first and second:
        return f"{first}, а {second}"
    return first or second


def _first_query_value(mapping: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, list):
            value = value[-1] if value else None
        if value not in ("", None):
            return value
    return default


def _coerce_query_bool(value: Any, *, default: bool) -> bool:
    if value in ("", None):
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def _apply_activity_reason_prefix(reason: str, prefix: str) -> str:
    normalized = str(reason or "").strip()
    if not normalized:
        return ""
    if prefix == "сегодня":
        return f"сегодня {normalized}"
    if prefix == "вчера":
        if normalized.startswith("использована"):
            return f"за вчера {normalized}"
        return f"вчера {normalized}"
    return normalized


def _looks_like_technical_activity_reason_text(text: str) -> bool:
    lowered = _normalize_activity_reason_text(text).lower()
    if not lowered:
        return False
    markers = (
        "{",
        "}",
        "traceback",
        "requestid",
        "statustext",
        "origin=",
        "timestamp=",
        "resolution_rule=",
        "accepted_at=",
        "current_day_web_source_sync_failed=",
        "closed_day_sync_error=",
        "collector_mode=",
        "trace_run_dir=",
        "collector_status=",
        "manual_relogin_required=",
        "final_url=",
        "archive_reuse_enabled=",
        "archive_mode=",
        "archive_scanned=",
        "archive_created=",
        "archive_updated=",
        "archive_unchanged=",
        "archive_keys=",
        "covering_campaigns=",
        "usable_campaigns=",
        "playwright._impl._errors",
        "runtimeerror:",
        "http://",
        "https://",
    )
    return any(marker in lowered for marker in markers)


def _activity_reason_fallback(tone: str) -> str:
    if str(tone or "").strip() == "error":
        return "источник завершился ошибкой, подробности доступны в логе"
    return "обновление не подтверждено, подробности доступны в логе"


def _truncate_activity_reason(text: str, *, limit: int = 220) -> str:
    normalized = str(text or "").strip()
    clauses = [clause.strip() for clause in normalized.split("; ") if clause.strip()]
    if len(clauses) > 2:
        normalized = "; ".join(clauses[:2])
    if len(normalized) <= limit:
        return normalized
    head, _, _tail = normalized.partition("; ")
    if head and len(head) <= limit:
        return head
    return normalized[: max(limit - 1, 0)].rstrip(" ,;:") + "…"


def _activity_summary_detail(
    *,
    description_ru: str,
    reason_ru: str,
    fallback_detail: str,
) -> str:
    description = str(description_ru or "").strip()
    reason = str(reason_ru or "").strip()
    if description and reason:
        return f"{description} Причина: {reason}"
    if description:
        return description
    if reason:
        return reason
    return str(fallback_detail or "").strip()


def _first_distinct_note(notes: list[str]) -> str:
    for note in notes:
        normalized = str(note).strip()
        if normalized:
            return normalized
    return ""


def _parse_log_event_line(line: str) -> tuple[str, dict[str, str]] | None:
    text = str(line or "").strip()
    if not text:
        return None
    if " " in text:
        _, candidate = text.split(" ", 1)
    else:
        candidate = text
    try:
        parts = shlex.split(candidate)
    except ValueError:
        return None
    fields: dict[str, str] = {}
    for part in parts:
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        fields[str(key)] = str(value)
    event = str(fields.get("event") or "").strip()
    if not event:
        return None
    return event, fields
