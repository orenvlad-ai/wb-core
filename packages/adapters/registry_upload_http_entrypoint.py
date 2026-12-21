"""Минимальный inbound HTTP entrypoint для registry upload и sheet_vitrina_v1 refresh/read split."""

from __future__ import annotations

from packages import procedure_journal as journal_log

from packages.application.business_data_heavy_admission import HeavyAdmissionBusy

import base64
import binascii
from contextlib import nullcontext
from dataclasses import asdict
from datetime import date, datetime, timezone
from email.parser import BytesParser
from email.policy import default as default_email_policy
import gzip
import hashlib
import hmac
import html
import json
import os
from functools import lru_cache
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import re
import socketserver
import threading
import sys
import time
from typing import Any, Mapping, Sequence
from urllib import parse as urllib_parse
from uuid import uuid4
import zlib

from packages.application.wb_buyer_support_pilot import BuyerSupportPilotError
from packages.application.warehouse_update_journal import WarehouseRequestConflict

from packages.application.registry_upload_http_entrypoint import (
    RegistryUploadHttpEntrypoint,
    SheetVitrinaHealthRecoveryConflict,
    SupplierAccountingPackageBlockedError,
)
from packages.application.business_data_write_barrier import (
    audit_blocked_request,
    barrier_status,
)
from packages.application.operator_instructions import (
    INSTRUCTION_NEW_BADGE_LABEL,
    InstructionBlock,
    InstructionUpdate,
    OperatorInstruction,
    active_operator_instruction_updates,
    build_instruction_new_state,
    get_operator_instruction,
    list_operator_instruction_updates,
    list_operator_instructions,
)
from packages.application.supplier_shipment_factual_correction import (
    SupplierShipmentFactualCorrectionError,
)
from packages.business_time import current_business_date_iso
from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import (
    SheetVitrinaV1FeedbacksAutoComplaintsError,
)
from packages.application.sheet_vitrina_v1_feedbacks_ai import SheetVitrinaV1FeedbacksAiError
from packages.application.sheet_vitrina_v1_feedbacks_complaints import (
    SheetVitrinaV1FeedbacksComplaintsError,
)
from packages.application.sheet_vitrina_v1_feedbacks import (
    FEEDBACKS_EXPORT_CONTENT_TYPE,
    SheetVitrinaV1FeedbacksError,
)
from packages.application.sqlite_contention import (
    current_sqlite_contention_state,
    emit_controlled_contention_response_event,
    is_sqlite_contention_error,
    set_sqlite_operation_context,
)
from packages.application.web_vitrina_performance import (
    WEB_VITRINA_PERFORMANCE_MAX_REQUEST_BYTES,
    emit_web_vitrina_performance_event,
    normalize_web_vitrina_performance_envelope,
)
from packages.application.web_vitrina_page_composition import (
    build_web_vitrina_page_composition_probe,
)
from packages.application.web_vitrina_window_read_context import window_read_context
from packages.application.sheet_vitrina_v1_ads import SheetVitrinaV1AdsError
from packages.adapters import bidder_http, search_cluster_cleaner_http
from packages.application.wb_prices_management import WbPricesManagementError
from packages.application.wb_autoanswers_runtime import AutoanswersRuntimeError
from packages.application.sku_management import SkuManagementError
from packages.application.wb_spp_tester import WbSppTesterError
from packages.application.wb_supplies import WbSuppliesBlockError
from packages.application.partner_report import PartnerReportError
from packages.application.warehouse_stocks import WarehouseOpeningSnapshotError
from packages.application.warehouse_functional import WarehouseFunctionalError
from packages.application.warehouse_recovery_policy import RecoveryStatusChanged
from packages.application.ff_inventory_reconciliation import FfInventoryReconciliationError
from packages.application.ff_overhead_allocation import FfOverheadAllocationError
from packages.application.ff_pool_surfaces import (
    MAX_JSON_REQUEST_BYTES as FF_POOL_MAX_JSON_REQUEST_BYTES,
    MAX_OVERHEAD_PAYMENT_ORDER_REQUEST_BYTES as FF_POOL_OVERHEAD_MAX_REQUEST_BYTES,
    FfPoolSurfaceError,
)
from packages.application.ff_pool_documents_xlsx import (
    DEFAULT_LIMITS as FF_POOL_XLSX_LIMITS,
    FfPoolXlsxError,
    validate_xlsx_request_seam,
)
from packages.application.ff_wb_supply_origins import FfWbSupplyOriginError
from packages.application.wb_fbs_orders import WbFbsOrdersError
from packages.application.wb_fbs_warehouse_registry import (
    WbFbsWarehouseRegistryError,
)
from packages.application.ff_warehouse_documents import FfWarehouseDocumentsError
from packages.application.warehouse_sync_lock import WarehouseSyncBusyError
from packages.application.sheet_vitrina_v1_load_bridge import LegacyGoogleSheetsContourArchivedError
from packages.application.sheet_vitrina_v1_load_bridge import legacy_google_sheets_archive_context
from packages.application.demand_estimation import parse_sales_avg_period_days
from packages.contracts.factory_order_supply import (
    DATASET_INBOUND_FACTORY_TO_FF,
    DATASET_INBOUND_FF_TO_WB,
    DATASET_STOCK_FF,
)
from packages.contracts.cost_price_upload import CostPriceUploadResult
from packages.contracts.finance_liquidity import (
    FINANCE_CAPABILITY_READ,
    FINANCE_CAPABILITY_VLAD_BALANCE,
    FINANCE_LIQUIDITY_CAPABILITY_DEFINITIONS,
    expand_finance_capability_hierarchy,
    has_finance_capability,
    without_finance_explicit_only_capabilities,
)
from packages.adapters.finance_liquidity_access import (
    FinanceBootstrapAccessUnavailable,
    load_finance_bootstrap_access,
    normalize_finance_bootstrap_username,
)
from packages.contracts.registry_upload_file_backed_service import RegistryUploadResult
from packages.contracts.registry_upload_http_entrypoint import RegistryUploadHttpEntrypointConfig
from packages.contracts.wb_supply_planning_zones import (
    SUPPLY_PLANNING_ZONE_KEYS,
    SUPPLY_PLANNING_ZONE_LABELS_RU,
    SUPPLY_PLANNING_ZONE_SHORT_LABELS_RU,
)
from packages.contracts.wb_autoanswers import PERMISSION_ADMIN, PERMISSION_AI_REVIEW

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_UPLOAD_PATH = "/v1/registry-upload/bundle"
DEFAULT_COST_PRICE_UPLOAD_PATH = "/v1/cost-price/upload"
DEFAULT_SHEET_PLAN_PATH = "/v1/sheet-vitrina-v1/plan"
DEFAULT_SHEET_DAILY_REPORT_PATH = "/v1/sheet-vitrina-v1/daily-report"
DEFAULT_SHEET_STOCK_REPORT_PATH = "/v1/sheet-vitrina-v1/stock-report"
DEFAULT_SHEET_PLAN_REPORT_PATH = "/v1/sheet-vitrina-v1/plan-report"
DEFAULT_SHEET_WB_FINANCE_REPORT_PATH = "/v1/sheet-vitrina-v1/wb-finance-report"
DEFAULT_SHEET_WB_FINANCE_DAILY_PATH = "/v1/sheet-vitrina-v1/wb-finance-daily"
DEFAULT_BUSINESS_DATA_WRITE_BARRIER_PATH = (
    "/v1/sheet-vitrina-v1/maintenance/write-barrier"
)
DEFAULT_PARTNER_REPORT_PREFIX = "/v1/sheet-vitrina-v1/partner-report"
DEFAULT_PARTNER_REPORT_OPTIONS_PATH = f"{DEFAULT_PARTNER_REPORT_PREFIX}/options"
DEFAULT_PARTNER_REPORT_SETTINGS_PATH = f"{DEFAULT_PARTNER_REPORT_PREFIX}/settings"
DEFAULT_PARTNER_REPORT_PREVIEW_PATH = f"{DEFAULT_PARTNER_REPORT_PREFIX}/preview"
DEFAULT_PARTNER_REPORT_PREVIEW_XLSX_PATH = f"{DEFAULT_PARTNER_REPORT_PREFIX}/preview.xlsx"
DEFAULT_SHEET_PLAN_REPORT_BASELINE_TEMPLATE_PATH = "/v1/sheet-vitrina-v1/plan-report/baseline-template.xlsx"
DEFAULT_SHEET_PLAN_REPORT_BASELINE_UPLOAD_PATH = "/v1/sheet-vitrina-v1/plan-report/baseline-upload"
DEFAULT_SHEET_PLAN_REPORT_BASELINE_STATUS_PATH = "/v1/sheet-vitrina-v1/plan-report/baseline-status"
DEFAULT_SHEET_WEB_VITRINA_READ_PATH = "/v1/sheet-vitrina-v1/web-vitrina"
DEFAULT_SHEET_WEB_VITRINA_PERFORMANCE_PATH = (
    "/v1/sheet-vitrina-v1/web-vitrina/performance"
)
DEFAULT_SHEET_WEB_VITRINA_BUSINESS_PROJECTION_STATUS_PATH = (
    "/v1/sheet-vitrina-v1/web-vitrina/business-projection/status"
)
DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE = "page_composition"
WEB_VITRINA_HISTORY_MODE_EXPLICIT = "explicit"
DEFAULT_SHEET_WEB_VITRINA_GROUP_REFRESH_PATH = "/v1/sheet-vitrina-v1/web-vitrina/group-refresh"
DEFAULT_VITRINA_DAY_INDICATOR_PATH = DEFAULT_SHEET_WEB_VITRINA_READ_PATH + "/day-indicator"
DEFAULT_SHEET_WEB_VITRINA_HEALTH_PATH = "/v1/sheet-vitrina-v1/web-vitrina/health"
DEFAULT_SHEET_WEB_VITRINA_HEALTH_RECOVERY_START_PATH = (
    "/v1/sheet-vitrina-v1/web-vitrina/health/recovery/start"
)
DEFAULT_SHEET_WEB_VITRINA_AUTO_SCHEDULES_PATH = "/v1/sheet-vitrina-v1/web-vitrina/auto-schedules"
DEFAULT_SHEET_WEB_VITRINA_AUTO_SCHEDULES_RUN_NOW_PATH = "/v1/sheet-vitrina-v1/web-vitrina/auto-schedules/run-now"
DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH = "/v1/sheet-vitrina-v1/web-vitrina/user-config"
DEFAULT_SHEET_RESEARCH_SKU_GROUP_COMPARISON_OPTIONS_PATH = (
    "/v1/sheet-vitrina-v1/research/sku-group-comparison/options"
)
DEFAULT_SHEET_RESEARCH_SKU_GROUP_COMPARISON_CALCULATE_PATH = (
    "/v1/sheet-vitrina-v1/research/sku-group-comparison/calculate"
)
DEFAULT_SHEET_RESEARCH_PROMOTIONS_CALCULATE_PATH = "/v1/sheet-vitrina-v1/research/promotions/calculate"
DEFAULT_SHEET_FEEDBACKS_PATH = "/v1/sheet-vitrina-v1/feedbacks"
DEFAULT_SHEET_FEEDBACKS_LOCAL_PATH = f"{DEFAULT_SHEET_FEEDBACKS_PATH}/local"
DEFAULT_SHEET_FEEDBACKS_DETAIL_PATH = f"{DEFAULT_SHEET_FEEDBACKS_PATH}/detail"
DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_SETTINGS_PATH = f"{DEFAULT_SHEET_FEEDBACKS_PATH}/autoanswers/settings"
DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_SYNC_PATH = f"{DEFAULT_SHEET_FEEDBACKS_PATH}/autoanswers/sync-now"
DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_BACKLOG_PREVIEW_PATH = f"{DEFAULT_SHEET_FEEDBACKS_PATH}/autoanswers/backlog/preview"
DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_BACKLOG_ENQUEUE_PATH = f"{DEFAULT_SHEET_FEEDBACKS_PATH}/autoanswers/backlog/enqueue"
DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_TRANSITION_PREVIEW_PATH = f"{DEFAULT_SHEET_FEEDBACKS_PATH}/autoanswers/transition/preview"
DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_APPROVE_PATH = f"{DEFAULT_SHEET_FEEDBACKS_PATH}/autoanswers/review/approve"
DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_GENERATE_PATH = f"{DEFAULT_SHEET_FEEDBACKS_PATH}/autoanswers/manual/generate"
DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_REGENERATE_PATH = f"{DEFAULT_SHEET_FEEDBACKS_PATH}/autoanswers/manual/regenerate"
DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_EDIT_PATH = f"{DEFAULT_SHEET_FEEDBACKS_PATH}/autoanswers/manual/edit"
DEFAULT_SHEET_FEEDBACKS_MEDIA_PATH = f"{DEFAULT_SHEET_FEEDBACKS_PATH}/media"
AUTOANSWERS_MUTATION_PATHS = frozenset(
    {
        DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_SETTINGS_PATH,
        DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_SYNC_PATH,
        DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_BACKLOG_PREVIEW_PATH,
        DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_BACKLOG_ENQUEUE_PATH,
        DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_TRANSITION_PREVIEW_PATH,
        DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_APPROVE_PATH,
        DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_GENERATE_PATH,
        DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_REGENERATE_PATH,
        DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_EDIT_PATH,
    }
)
DEFAULT_SHEET_FEEDBACKS_EXPORT_PATH = "/v1/sheet-vitrina-v1/feedbacks/export.xlsx"
DEFAULT_SHEET_FEEDBACKS_AI_PROMPT_PATH = "/v1/sheet-vitrina-v1/feedbacks/ai-prompt"
DEFAULT_SHEET_FEEDBACKS_AI_ANALYZE_PATH = "/v1/sheet-vitrina-v1/feedbacks/ai-analyze"
DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_PATH = "/v1/sheet-vitrina-v1/feedbacks/complaints"
DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SYNC_STATUS_PATH = "/v1/sheet-vitrina-v1/feedbacks/complaints/sync-status"
DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SYNC_STATUS_JOB_PATH = (
    "/v1/sheet-vitrina-v1/feedbacks/complaints/sync-status/job"
)
DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SUBMIT_SELECTED_PATH = (
    "/v1/sheet-vitrina-v1/feedbacks/complaints/submit-selected"
)
DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SUBMIT_JOB_PATH = "/v1/sheet-vitrina-v1/feedbacks/complaints/submit-job"
DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_SCHEDULES_PATH = "/v1/sheet-vitrina-v1/feedbacks/automation/schedules"
DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUN_NOW_PATH = "/v1/sheet-vitrina-v1/feedbacks/automation/run-now"
DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUNS_PATH = "/v1/sheet-vitrina-v1/feedbacks/automation/runs"
DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUN_PATH = "/v1/sheet-vitrina-v1/feedbacks/automation/run"
DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_TICK_PATH = "/v1/sheet-vitrina-v1/feedbacks/automation/tick"
DEFAULT_SHEET_ADS_SKUS_PATH = "/v1/sheet-vitrina-v1/ads/skus"
DEFAULT_SHEET_ADS_SKU_PREFIX = "/v1/sheet-vitrina-v1/ads/sku"
DEFAULT_SHEET_ADS_BID_PREVIEW_PATH = "/v1/sheet-vitrina-v1/ads/bid-change/preview"
DEFAULT_SHEET_ADS_BID_COMMIT_PATH = "/v1/sheet-vitrina-v1/ads/bid-change/commit"
DEFAULT_SHEET_PRICES_GOODS_PATH = "/v1/sheet-vitrina-v1/prices/goods"
DEFAULT_SHEET_PRICES_PREVIEW_PATH = "/v1/sheet-vitrina-v1/prices/preview"
DEFAULT_SHEET_PRICES_UPLOAD_TASK_PATH = "/v1/sheet-vitrina-v1/prices/upload-task"
DEFAULT_SHEET_PRICES_QUARANTINE_PATH = "/v1/sheet-vitrina-v1/prices/quarantine"
DEFAULT_SHEET_PRICES_SPP_TEST_START_PATH = "/v1/sheet-vitrina-v1/prices/spp-test/start"
DEFAULT_SHEET_PRICES_SPP_TEST_STATUS_PATH = "/v1/sheet-vitrina-v1/prices/spp-test/status"
DEFAULT_SHEET_PRICES_SPP_TEST_RESTORE_PATH = "/v1/sheet-vitrina-v1/prices/spp-test/restore"
DEFAULT_SHEET_PRICES_SPP_TEST_HISTORY_PATH = "/v1/sheet-vitrina-v1/prices/spp-test/history"
DEFAULT_WB_BUYER_SESSION_CHECK_PATH = "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/check"
DEFAULT_WB_BUYER_RECOVERY_STATUS_PATH = "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/status"
DEFAULT_WB_BUYER_RECOVERY_START_PATH = "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/start"
DEFAULT_WB_BUYER_RECOVERY_STOP_PATH = "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/stop"
DEFAULT_WB_BUYER_RECOVERY_FINISH_PATH = "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/finish"
DEFAULT_WB_BUYER_RECOVERY_LAUNCHER_PATH = "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/launcher.zip"
DEFAULT_WB_BUYER_VIEWER_PREFIX = "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/viewer/"
DEFAULT_WB_BUYER_VIEWER_AUTH_PATH = "/v1/sheet-vitrina-v1/prices/spp-test/buyer-session/recovery/viewer-auth"
WB_BUYER_VIEWER_COOKIE_NAME = "wb_buyer_viewer_run"
DEFAULT_SKU_MANAGEMENT_PATH = "/v1/sheet-vitrina-v1/sku-management"
DEFAULT_SKU_MANAGEMENT_SKU_PREFIX = f"{DEFAULT_SKU_MANAGEMENT_PATH}/sku"
DEFAULT_SKU_MANAGEMENT_SETTINGS_PATH = f"{DEFAULT_SKU_MANAGEMENT_PATH}/settings"
DEFAULT_SKU_MANAGEMENT_PRICE_PREVIEW_PATH = f"{DEFAULT_SKU_MANAGEMENT_PATH}/price/preview"
DEFAULT_SKU_MANAGEMENT_PRICE_COMMIT_PATH = f"{DEFAULT_SKU_MANAGEMENT_PATH}/price/commit"
DEFAULT_SKU_MANAGEMENT_BID_PREVIEW_PATH = f"{DEFAULT_SKU_MANAGEMENT_PATH}/bid/preview"
DEFAULT_SKU_MANAGEMENT_BID_COMMIT_PATH = f"{DEFAULT_SKU_MANAGEMENT_PATH}/bid/commit"
DEFAULT_SKU_MANAGEMENT_HISTORY_PATH = f"{DEFAULT_SKU_MANAGEMENT_PATH}/history"
DEFAULT_CHANGE_REGISTRY_PATH = f"{DEFAULT_SKU_MANAGEMENT_PATH}/change-registry"
DEFAULT_CHANGE_REGISTRY_MANUAL_SCAN_PATH = f"{DEFAULT_CHANGE_REGISTRY_PATH}/manual-scan"
DEFAULT_CHANGE_REGISTRY_EXTERNAL_PATH = f"{DEFAULT_CHANGE_REGISTRY_PATH}/external"
DEFAULT_CHANGE_REGISTRY_ANNOTATIONS_PATH = f"{DEFAULT_CHANGE_REGISTRY_PATH}/annotations"
DEFAULT_SKU_INVENTORY_BALANCE_PATH = f"{DEFAULT_SKU_MANAGEMENT_PATH}/inventory-balance"
DEFAULT_SKU_INVENTORY_BALANCE_SETTINGS_PATH = f"{DEFAULT_SKU_INVENTORY_BALANCE_PATH}/settings"
DEFAULT_SKU_INVENTORY_BALANCE_CALCULATE_PATH = f"{DEFAULT_SKU_INVENTORY_BALANCE_PATH}/calculate"
DEFAULT_SKU_INVENTORY_BALANCE_OPERATIONS_PATH = f"{DEFAULT_SKU_INVENTORY_BALANCE_PATH}/operations"
DEFAULT_SKU_INVENTORY_BALANCE_CALCULATIONS_PREFIX = f"{DEFAULT_SKU_INVENTORY_BALANCE_PATH}/calculations"
DEFAULT_SKU_INVENTORY_BALANCE_APPLY_JOBS_PATH = f"{DEFAULT_SKU_INVENTORY_BALANCE_PATH}/apply-jobs"
DEFAULT_SKU_INVENTORY_BALANCE_MANUAL_PENDING_PATH = f"{DEFAULT_SKU_INVENTORY_BALANCE_PATH}/manual-pending"
DEFAULT_SHEET_REFRESH_PATH = "/v1/sheet-vitrina-v1/refresh"
DEFAULT_SHEET_LOAD_PATH = "/v1/sheet-vitrina-v1/load"
DEFAULT_SHEET_STATUS_PATH = "/v1/sheet-vitrina-v1/status"
DEFAULT_SHEET_JOB_PATH = "/v1/sheet-vitrina-v1/job"
DEFAULT_SELLER_PORTAL_SESSION_CHECK_PATH = "/v1/sheet-vitrina-v1/seller-portal-session/check"
DEFAULT_SELLER_PORTAL_RECOVERY_STATUS_PATH = "/v1/sheet-vitrina-v1/seller-portal-recovery/status"
DEFAULT_SELLER_PORTAL_RECOVERY_START_PATH = "/v1/sheet-vitrina-v1/seller-portal-recovery/start"
DEFAULT_SHEET_WEB_VITRINA_SELLER_RECOVERY_START_PATH = "/v1/sheet-vitrina-v1/web-vitrina/seller-portal-recovery/start"
DEFAULT_SELLER_PORTAL_RECOVERY_STOP_PATH = "/v1/sheet-vitrina-v1/seller-portal-recovery/stop"
DEFAULT_SELLER_PORTAL_RECOVERY_FINISH_PATH = "/v1/sheet-vitrina-v1/seller-portal-recovery/finish"
DEFAULT_SELLER_PORTAL_VIEWER_PREFIX = "/v1/sheet-vitrina-v1/seller-portal-recovery/viewer/"
DEFAULT_SELLER_PORTAL_VIEWER_AUTH_PATH = "/v1/sheet-vitrina-v1/seller-portal-recovery/viewer-auth"
SELLER_PORTAL_VIEWER_COOKIE_NAME = "seller_portal_viewer_run"
DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH = "/v1/sheet-vitrina-v1/seller-portal-recovery/launcher.zip"
DEFAULT_SHEET_OPERATOR_UI_PATH = "/sheet-vitrina-v1/operator"
DEFAULT_SHEET_WEB_VITRINA_UI_PATH = "/sheet-vitrina-v1/vitrina"
DEFAULT_SHEET_SUPPLIER_UI_PATH = "/sheet-vitrina-v1/supplier"
DEFAULT_WEB_AUTH_LOGIN_PATH = "/login"
DEFAULT_WEB_AUTH_LOGOUT_PATH = "/logout"
WEB_AUTH_COOKIE_NAME = "wb_core_web_session"
WEB_AUTH_DEFAULT_MAX_AGE_SECONDS = 8 * 60 * 60
WEB_AUTH_ROLE_ADMIN = "admin"
WEB_AUTH_ROLE_OPERATOR = "operator"
WEB_AUTH_ROLE_SUPPLIER = "supplier"
WEB_AUTH_ROLE_SUPPLY_OPERATOR = "supply_operator"
WEB_AUTH_FULL_OPERATOR_ROLES = {WEB_AUTH_ROLE_ADMIN, WEB_AUTH_ROLE_OPERATOR}
WEB_AUTH_SUPPLY_OPERATOR_ROLES = {
    WEB_AUTH_ROLE_ADMIN,
    WEB_AUTH_ROLE_OPERATOR,
    WEB_AUTH_ROLE_SUPPLY_OPERATOR,
}
WEB_AUTH_RUNTIME_ROLES = {
    WEB_AUTH_ROLE_ADMIN,
    WEB_AUTH_ROLE_OPERATOR,
    WEB_AUTH_ROLE_SUPPLIER,
    WEB_AUTH_ROLE_SUPPLY_OPERATOR,
}
WEB_AUTH_SECTION_VITRINA = "vitrina"
WEB_AUTH_SECTION_SUPPLY = "supply"
WEB_AUTH_SECTION_REPORTS = "reports"
WEB_AUTH_SECTION_FEEDBACKS = "feedbacks"
WEB_AUTH_PERMISSION_FEEDBACKS_AI_REVIEW = PERMISSION_AI_REVIEW
WEB_AUTH_PERMISSION_FEEDBACKS_AUTOANSWERS_ADMIN = PERMISSION_ADMIN
WEB_AUTH_SECTION_ADS = "ads"
WEB_AUTH_SECTION_PRICES = "prices"
WEB_AUTH_SECTION_SKU_MANAGEMENT = "sku_management"
WEB_AUTH_SECTION_RESEARCH = "research"
WEB_AUTH_SECTION_INSTRUCTIONS = "instructions"
WEB_AUTH_SECTION_SETTINGS = "settings"
WEB_AUTH_SECTION_DEFINITIONS = (
    {"section_id": WEB_AUTH_SECTION_VITRINA, "label": "Витрина"},
    {"section_id": WEB_AUTH_SECTION_SUPPLY, "label": "Поставки"},
    {"section_id": WEB_AUTH_SECTION_REPORTS, "label": "Отчёты"},
    {"section_id": WEB_AUTH_SECTION_FEEDBACKS, "label": "Отзывы"},
    {"section_id": WEB_AUTH_PERMISSION_FEEDBACKS_AI_REVIEW, "label": "Отзывы: проверка AI"},
    {"section_id": WEB_AUTH_PERMISSION_FEEDBACKS_AUTOANSWERS_ADMIN, "label": "Отзывы: управление автоответами"},
    {"section_id": WEB_AUTH_SECTION_ADS, "label": "Реклама"},
    {"section_id": WEB_AUTH_SECTION_PRICES, "label": "Цены"},
    {"section_id": WEB_AUTH_SECTION_SKU_MANAGEMENT, "label": "Управление SKU"},
    {"section_id": WEB_AUTH_SECTION_RESEARCH, "label": "Исследования"},
    {"section_id": WEB_AUTH_SECTION_INSTRUCTIONS, "label": "Инструкции"},
    {"section_id": WEB_AUTH_SECTION_SETTINGS, "label": "Настройки"},
    *(
        {"section_id": capability, "label": label}
        for capability, label in FINANCE_LIQUIDITY_CAPABILITY_DEFINITIONS
    ),
)
WEB_AUTH_SECTION_IDS = tuple(str(section["section_id"]) for section in WEB_AUTH_SECTION_DEFINITIONS)
WEB_AUTH_UNIFIED_TAB_SECTIONS = {
    "vitrina": WEB_AUTH_SECTION_VITRINA,
    "factory-order": WEB_AUTH_SECTION_SUPPLY,
    "warehouses": WEB_AUTH_SECTION_SUPPLY,
    "reports": WEB_AUTH_SECTION_REPORTS,
    "feedbacks": WEB_AUTH_SECTION_FEEDBACKS,
    "buyer-support": WEB_AUTH_SECTION_FEEDBACKS,
    "ads": WEB_AUTH_SECTION_ADS,
    "prices": WEB_AUTH_SECTION_PRICES,
    "sku-management": WEB_AUTH_SECTION_SKU_MANAGEMENT,
    "research": WEB_AUTH_SECTION_RESEARCH,
    "instructions": WEB_AUTH_SECTION_INSTRUCTIONS,
    "settings": WEB_AUTH_SECTION_SETTINGS,
}
SERVICE_USER_USERNAME_PREFIXES = (
    "codex_",
    "codex_live_",
    "codex_debug_",
    "smoke_",
    "test_",
)
SERVICE_USER_DISPLAY_NAME_PHRASES = (
    "codex live",
    "codex debug",
)
SERVICE_USER_DISPLAY_NAME_WORDS = ("smoke", "test")
SERVICE_USER_KINDS = {"service", "test", "debug"}
SERVICE_USER_CREATORS = {"codex", "public_verify", "smoke"}
DEFAULT_FACTORY_ORDER_STATUS_PATH = "/v1/sheet-vitrina-v1/supply/factory-order/status"
DEFAULT_FACTORY_ORDER_TEMPLATE_STOCK_FF_PATH = "/v1/sheet-vitrina-v1/supply/factory-order/template/stock-ff.xlsx"
DEFAULT_FACTORY_ORDER_STOCK_FF_ONEC_CHECK_PATH = "/v1/sheet-vitrina-v1/supply/factory-order/stock-ff/onec-check"
DEFAULT_FACTORY_ORDER_STOCK_FF_ONEC_XLSX_PATH = "/v1/sheet-vitrina-v1/supply/factory-order/stock-ff/onec.xlsx"
DEFAULT_FACTORY_ORDER_TEMPLATE_INBOUND_FACTORY_PATH = (
    "/v1/sheet-vitrina-v1/supply/factory-order/template/inbound-factory.xlsx"
)
DEFAULT_FACTORY_ORDER_TEMPLATE_INBOUND_FF_TO_WB_PATH = (
    "/v1/sheet-vitrina-v1/supply/factory-order/template/inbound-ff-to-wb.xlsx"
)
DEFAULT_FACTORY_ORDER_UPLOAD_STOCK_FF_PATH = "/v1/sheet-vitrina-v1/supply/factory-order/upload/stock-ff"
DEFAULT_FACTORY_ORDER_UPLOAD_INBOUND_FACTORY_PATH = (
    "/v1/sheet-vitrina-v1/supply/factory-order/upload/inbound-factory"
)
DEFAULT_FACTORY_ORDER_UPLOAD_INBOUND_FF_TO_WB_PATH = (
    "/v1/sheet-vitrina-v1/supply/factory-order/upload/inbound-ff-to-wb"
)
DEFAULT_FACTORY_ORDER_UPLOADED_STOCK_FF_PATH = "/v1/sheet-vitrina-v1/supply/factory-order/uploaded/stock-ff.xlsx"
DEFAULT_FACTORY_ORDER_UPLOADED_INBOUND_FACTORY_PATH = (
    "/v1/sheet-vitrina-v1/supply/factory-order/uploaded/inbound-factory.xlsx"
)
DEFAULT_FACTORY_ORDER_UPLOADED_INBOUND_FF_TO_WB_PATH = (
    "/v1/sheet-vitrina-v1/supply/factory-order/uploaded/inbound-ff-to-wb.xlsx"
)
DEFAULT_FACTORY_ORDER_DELETE_STOCK_FF_PATH = "/v1/sheet-vitrina-v1/supply/factory-order/uploaded/stock-ff"
DEFAULT_FACTORY_ORDER_DELETE_INBOUND_FACTORY_PATH = (
    "/v1/sheet-vitrina-v1/supply/factory-order/uploaded/inbound-factory"
)
DEFAULT_FACTORY_ORDER_DELETE_INBOUND_FF_TO_WB_PATH = (
    "/v1/sheet-vitrina-v1/supply/factory-order/uploaded/inbound-ff-to-wb"
)
DEFAULT_FACTORY_ORDER_CALCULATE_PATH = "/v1/sheet-vitrina-v1/supply/factory-order/calculate"
DEFAULT_FACTORY_ORDER_RECOMMENDATION_PATH = "/v1/sheet-vitrina-v1/supply/factory-order/recommendation.xlsx"
DEFAULT_FBS_FULFILLMENT_ORDER_STATUS_PATH = (
    "/v1/sheet-vitrina-v1/supply/fbs-fulfillment-order/status"
)
DEFAULT_FBS_FULFILLMENT_ORDER_CALCULATE_PATH = (
    "/v1/sheet-vitrina-v1/supply/fbs-fulfillment-order/calculate"
)
DEFAULT_FBS_FULFILLMENT_ORDER_RECOMMENDATION_PATH = (
    "/v1/sheet-vitrina-v1/supply/fbs-fulfillment-order/recommendation.xlsx"
)
DEFAULT_WB_REGIONAL_STATUS_PATH = "/v1/sheet-vitrina-v1/supply/wb-regional/status"
DEFAULT_WB_REGIONAL_CALCULATE_PATH = "/v1/sheet-vitrina-v1/supply/wb-regional/calculate"
DEFAULT_WB_REGIONAL_PLANNING_OPTIONS_PATH = "/v1/sheet-vitrina-v1/supply/wb-regional/planning-options"
DEFAULT_WB_REGIONAL_DISTRICT_DOWNLOAD_PREFIX = "/v1/sheet-vitrina-v1/supply/wb-regional/district"
DEFAULT_WB_REGIONAL_RECOMMENDATIONS_ZIP_PATH = "/v1/sheet-vitrina-v1/supply/wb-regional/recommendations.zip"
DEFAULT_SUPPLY_CALCULATIONS_PATH = "/v1/sheet-vitrina-v1/supply/calculations"
DEFAULT_SUPPLY_CALCULATIONS_PREFIX = DEFAULT_SUPPLY_CALCULATIONS_PATH + "/"
DEFAULT_WB_SUPPLIES_PATH = "/v1/sheet-vitrina-v1/supply/wb-supplies"
DEFAULT_WB_SUPPLIES_SYNC_PATH = "/v1/sheet-vitrina-v1/supply/wb-supplies/sync"
DEFAULT_WB_SUPPLIES_BACKFILL_PATH = "/v1/sheet-vitrina-v1/supply/wb-supplies/backfill"
DEFAULT_WB_SUPPLIES_SYNC_STATUS_PATH = "/v1/sheet-vitrina-v1/supply/wb-supplies/sync-status"
DEFAULT_WB_SUPPLIES_TRANSIT_COST_ENRICH_PATH = "/v1/sheet-vitrina-v1/supply/wb-supplies/transit-cost/enrich"
DEFAULT_WB_SUPPLIES_TRANSIT_COST_CHECK_PATH = "/v1/sheet-vitrina-v1/supply/wb-supplies/transit-cost/check"
DEFAULT_WB_SUPPLIES_TRANSIT_COST_STATUS_PATH = "/v1/sheet-vitrina-v1/supply/wb-supplies/transit-cost/status"
DEFAULT_WB_SUPPLIES_OVERLAY_OPTIONS_PATH = "/v1/sheet-vitrina-v1/supply/wb-supplies/overlay-options"
DEFAULT_WB_WAREHOUSE_EXCLUSION_OPTIONS_PATH = (
    "/v1/sheet-vitrina-v1/supply/wb-warehouses/exclusion-options"
)
DEFAULT_WB_WAREHOUSE_EXCLUSION_SETTINGS_PATH = (
    "/v1/sheet-vitrina-v1/supply/wb-warehouses/exclusion-settings"
)
DEFAULT_OUR_WB_COST_RECALCULATE_PATH = "/v1/sheet-vitrina-v1/wb-cost/recalculate"
DEFAULT_OUR_WB_COST_STATUS_PATH = "/v1/sheet-vitrina-v1/wb-cost/status"
DEFAULT_OWN_PRODUCT_CAPITAL_RECALCULATE_PATH = "/v1/sheet-vitrina-v1/product-capital/recalculate"
DEFAULT_OWN_PRODUCT_CAPITAL_STATUS_PATH = "/v1/sheet-vitrina-v1/product-capital/status"
DEFAULT_FULFILLMENT_SERVICES_PATH = "/v1/sheet-vitrina-v1/supply/fulfillment-services"
DEFAULT_FULFILLMENT_SERVICES_TEMPLATE_PATH = f"{DEFAULT_FULFILLMENT_SERVICES_PATH}/template.xlsx"
DEFAULT_FULFILLMENT_SERVICES_UPLOADS_PATH = f"{DEFAULT_FULFILLMENT_SERVICES_PATH}/uploads"
DEFAULT_FF_STOCKS_PATH = "/v1/sheet-vitrina-v1/supply/ff-stocks"
DEFAULT_FF_STOCKS_EXPORT_PATH = f"{DEFAULT_FF_STOCKS_PATH}/export.xlsx"
DEFAULT_FF_STOCKS_PREVIEW_PATH = f"{DEFAULT_FF_STOCKS_PATH}/preview"
DEFAULT_FF_STOCKS_CONFIRM_PATH = f"{DEFAULT_FF_STOCKS_PATH}/confirm"
DEFAULT_FF_STOCKS_OPERATIONS_PATH = f"{DEFAULT_FF_STOCKS_PATH}/operations"
DEFAULT_WAREHOUSES_PATH = "/v1/sheet-vitrina-v1/warehouses"
DEFAULT_WAREHOUSES_PREFIX = f"{DEFAULT_WAREHOUSES_PATH}/"
DEFAULT_WAREHOUSES_SYNC_PATH = f"{DEFAULT_WAREHOUSES_PATH}/sync"
DEFAULT_WAREHOUSES_SYNC_STATUS_PATH = f"{DEFAULT_WAREHOUSES_SYNC_PATH}/status"
DEFAULT_INVENTORY_PLANNING_PATH = f"{DEFAULT_WAREHOUSES_PATH}/planning-inventory"
DEFAULT_STOCK_MONITOR_PATH = "/v1/sheet-vitrina-v1/stock-monitor"
DEFAULT_WAREHOUSES_RECOVERY_PATH = f"{DEFAULT_WAREHOUSES_PATH}/recovery"
DEFAULT_WAREHOUSES_EMERGENCY_PREVIEW_PATH = f"{DEFAULT_WAREHOUSES_PATH}/emergency-rebuild/preview"
DEFAULT_WAREHOUSES_EMERGENCY_APPLY_PATH = f"{DEFAULT_WAREHOUSES_PATH}/emergency-rebuild/apply"
DEFAULT_FF_INVENTORY_TEMPLATE_PATH = f"{DEFAULT_WAREHOUSES_PATH}/ff/inventory/template.xlsx"
DEFAULT_FF_INVENTORY_PREVIEW_PATH = f"{DEFAULT_WAREHOUSES_PATH}/ff/inventory/preview"
DEFAULT_FF_INVENTORY_STATUS_PATH = f"{DEFAULT_WAREHOUSES_PATH}/ff/inventory/status"
DEFAULT_FF_INVENTORY_CONFIRM_PATH = f"{DEFAULT_WAREHOUSES_PATH}/ff/inventory/confirm"
DEFAULT_FF_INVENTORY_ROLLBACK_PATH = f"{DEFAULT_WAREHOUSES_PATH}/ff/inventory/rollback"
DEFAULT_FF_OVERHEAD_PREVIEW_PATH = f"{DEFAULT_WAREHOUSES_PATH}/ff/overhead/preview"
DEFAULT_FF_OVERHEAD_STATUS_PATH = f"{DEFAULT_WAREHOUSES_PATH}/ff/overhead/status"
DEFAULT_FF_OVERHEAD_CONFIRM_PATH = f"{DEFAULT_WAREHOUSES_PATH}/ff/overhead/confirm"
DEFAULT_FF_OVERHEAD_REVERSAL_PREVIEW_PATH = f"{DEFAULT_WAREHOUSES_PATH}/ff/overhead/reversal/preview"
DEFAULT_FF_OVERHEAD_REVERSAL_CONFIRM_PATH = f"{DEFAULT_WAREHOUSES_PATH}/ff/overhead/reversal/confirm"
DEFAULT_FF_POOL_PATH = f"{DEFAULT_WAREHOUSES_PATH}/ff/facility-pools"
DEFAULT_FF_POOL_PREFIX = f"{DEFAULT_FF_POOL_PATH}/"
DEFAULT_FF_POOL_FACILITIES_PATH = f"{DEFAULT_FF_POOL_PATH}/facilities"
DEFAULT_FF_POOL_FACILITY_PREVIEW_PATH = f"{DEFAULT_FF_POOL_FACILITIES_PATH}/preview"
DEFAULT_FF_POOL_DOCUMENTS_PATH = f"{DEFAULT_FF_POOL_PATH}/documents"
DEFAULT_FF_POOL_OVERHEAD_PREVIEW_PATH = f"{DEFAULT_FF_POOL_DOCUMENTS_PATH}/overhead/preview"
DEFAULT_FF_POOL_REQUESTS_PATH = f"{DEFAULT_FF_POOL_PATH}/requests"
DEFAULT_FBO_NOTIFICATIONS_PATH = f"{DEFAULT_FF_POOL_PATH}/notifications"
DEFAULT_FF_POOL_WB_SUPPLY_ORIGINS_PATH = f"{DEFAULT_FF_POOL_PATH}/wb-supply-origins"
DEFAULT_FF_POOL_FBS_ORDERS_PATH = f"{DEFAULT_FF_POOL_PATH}/fbs-orders"
DEFAULT_FF_POOL_WB_WAREHOUSES_PATH = f"{DEFAULT_FF_POOL_PATH}/wb-warehouses"
DEFAULT_FF_POOL_WB_BINDING_PREVIEW_PATH = (
    f"{DEFAULT_FF_POOL_WB_WAREHOUSES_PATH}/binding/preview"
)
DEFAULT_SUPPLIER_SHIPMENTS_PATH = "/v1/sheet-vitrina-v1/supply/supplier-shipments"
DEFAULT_SUPPLIER_SHIPMENTS_PARSE_PATH = "/v1/sheet-vitrina-v1/supply/supplier-shipments/parse"
DEFAULT_SUPPLIER_SHIPMENT_REGISTRY_PATH = "/v1/sheet-vitrina-v1/supply/supplier-shipments/registry"
DEFAULT_SUPPLIER_SHIPMENT_REGISTRY_COMPARE_QUOTE_PATH = f"{DEFAULT_SUPPLIER_SHIPMENT_REGISTRY_PATH}/compare-quote"
DEFAULT_SUPPLIER_FACTUAL_DATE_CORRECTION_SEGMENT = "factual-date-correction"
DEFAULT_SUPPLIER_ORDER_DOCUMENTS_SEGMENT = "documents"
DEFAULT_SUPPLIER_FINANCIAL_DOCUMENTS_SEGMENT = "financial-documents"
DEFAULT_CNY_ACCOUNT_PATH = "/v1/sheet-vitrina-v1/supply/cny-account"
DEFAULT_CNY_ACCOUNT_DOCUMENTS_PATH = f"{DEFAULT_CNY_ACCOUNT_PATH}/documents"
DEFAULT_CNY_DISTRIBUTIONS_PATH = f"{DEFAULT_CNY_ACCOUNT_PATH}/distributions"
DEFAULT_CNY_ACCOUNT_CONVERSIONS_PATH = f"{DEFAULT_CNY_ACCOUNT_PATH}/conversions"
DEFAULT_CNY_ACCOUNT_LEDGER_PATH = f"{DEFAULT_CNY_ACCOUNT_PATH}/ledger"
DEFAULT_CNY_ACCOUNT_OPENING_BALANCE_PATH = f"{DEFAULT_CNY_ACCOUNT_PATH}/opening-balance"
DEFAULT_CNY_ACCOUNT_REPLAY_PATH = f"{DEFAULT_CNY_ACCOUNT_PATH}/replay"
DEFAULT_SETTINGS_UI_PATH = "/sheet-vitrina-v1/settings"
DEFAULT_INSTRUCTIONS_UI_PATH = "/sheet-vitrina-v1/instructions"
DEFAULT_NOMENCLATURE_PATH = "/v1/sheet-vitrina-v1/settings/nomenclature"
DEFAULT_NOMENCLATURE_OPERATIONS_PATH = DEFAULT_NOMENCLATURE_PATH + "/operations/"
DEFAULT_NOMENCLATURE_EXPORT_PATH = "/v1/sheet-vitrina-v1/settings/nomenclature/export.xlsx"
DEFAULT_NOMENCLATURE_IMPORT_PATH = "/v1/sheet-vitrina-v1/settings/nomenclature/import.xlsx"
DEFAULT_NOMENCLATURE_BARCODE_SYNC_PATH = "/v1/sheet-vitrina-v1/settings/nomenclature/barcode-sync"
DEFAULT_SKU_GROUPS_PATH = "/v1/sheet-vitrina-v1/settings/sku-groups"
DEFAULT_TRADE_DOCUMENTS_PATH = "/v1/sheet-vitrina-v1/settings/documents"
METRIC_DIRECTORY_PATH = "/v1/sheet-vitrina-v1/settings/metrics"
NOTIFICATION_PREFS_PATH = "/v1/sheet-vitrina-v1/settings/notifications"
DEFAULT_SETTINGS_USERS_PATH = "/v1/sheet-vitrina-v1/settings/users"
DEFAULT_MANAGEMENT_TAX_PATH = "/v1/sheet-vitrina-v1/settings/management-tax"
DEFAULT_CALCULATION_PARAMETERS_PATH = "/v1/sheet-vitrina-v1/settings/calculation-parameters"
DEFAULT_CALCULATION_PARAMETERS_PREVIEW_PATH = f"{DEFAULT_CALCULATION_PARAMETERS_PATH}/preview"
DEFAULT_POLICY_OPERATIONS_PATH = '/v1/sheet-vitrina-v1/settings/policy-operations/'
DEFAULT_PROXY_V4_PARAMETERS_PATH = "/v1/sheet-vitrina-v1/settings/calculation-parameters-v4"
DEFAULT_PROXY_V4_PARAMETERS_PREVIEW_PATH = f"{DEFAULT_PROXY_V4_PARAMETERS_PATH}/preview"
DEFAULT_AUTO_UPDATES_PATH = "/v1/sheet-vitrina-v1/settings/auto-updates"
DEFAULT_SOURCES_SESSIONS_PATH = "/v1/sheet-vitrina-v1/settings/sources-sessions"
DEFAULT_AUTO_UPDATES_MONITORING_PATH = "/v1/sheet-vitrina-v1/auto-updates/status"
DEFAULT_RUNTIME_DIR = ROOT / ".runtime" / "registry_upload"
OPERATOR_UI_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "sheet_vitrina_v1_operator.html"
WEB_VITRINA_UI_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "sheet_vitrina_v1_web_vitrina.html"
SUPPLIER_UI_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "sheet_vitrina_v1_supplier.html"
SUPPLIER_SAFE_UI_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "sheet_vitrina_v1_supplier_safe.html"
SETTINGS_UI_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "sheet_vitrina_v1_settings.html"
INSTRUCTIONS_UI_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "sheet_vitrina_v1_instructions.html"
UI_SYSTEM_CSS_PATH = Path(__file__).resolve().parent / "templates" / "sheet_vitrina_v1_ui_system.css"


@lru_cache(maxsize=1)
def _sheet_vitrina_ui_system_css() -> str:
    return UI_SYSTEM_CSS_PATH.read_text(encoding="utf-8")


def _inject_sheet_vitrina_ui_system(template: str, *, operator_script: bool = True) -> str:
    """Append the shared visual-system cascade to a complete HTML document."""

    marker = 'data-sheet-vitrina-ui-system="v1"'
    if marker in template:
        return template
    if "</head>" not in template:
        raise ValueError("sheet_vitrina_v1 HTML template must contain </head>")
    css = _sheet_vitrina_ui_system_css()
    assets = f'  <style {marker}>\n{css}\n  </style>\n'
    if operator_script:
        acceptance = UI_SYSTEM_CSS_PATH.with_name("sheet_vitrina_v1_operator_acceptance.js").read_text(encoding="utf-8")
        assets += f'<script data-operator-acceptance="v1">\n{acceptance}\n</script>\n'
    return template.replace("</head>", assets + "</head>", 1)


@lru_cache(maxsize=1)
def _web_vitrina_ui_base_template() -> str:
    """Cache source text only; request-owned config and barriers stay dynamic."""

    template = WEB_VITRINA_UI_TEMPLATE_PATH.read_text(encoding="utf-8")
    for marker, filename in (("/* VITRINA_DAY_INDICATOR */", "vitrina_day_indicator.js"),
                             ("/* FBO_NOTIFICATIONS_SCRIPT */", "sheet_vitrina_v1_fbo_notifications.js"),
                             ("{{STOCK_MONITOR_PANEL}}", "stock_monitor.html"),
                             ("<!-- BIDDER_PANEL -->", "bidder_monitor.html"),
                             ("/* BIDDER_SCRIPT */", "bidder_monitor.js"),
                             ("<!-- KEYWORD_CLEANER_PANEL -->", "sheet_vitrina_v1_keyword_cleaner.html"),
                             ("/* KEYWORD_CLEANER_SCRIPT */", "sheet_vitrina_v1_keyword_cleaner.js"),
                             ("<!-- BUYER_SUPPORT_PANEL -->", "wb_buyer_support.html"),
                             ("/* BUYER_SUPPORT_SCRIPT */", "wb_buyer_support.js")):
        template = template.replace(marker, WEB_VITRINA_UI_TEMPLATE_PATH.with_name(filename).read_text(encoding="utf-8"))
    template=template.replace('<!-- FACILITY_ACCEPTANCE_ASSET -->','<script>'+UI_SYSTEM_CSS_PATH.with_name('sheet_vitrina_v1_facility_acceptance.js').read_text(encoding='utf-8')+'</script>')
    template=template.replace('<!-- OPERATOR_POLICY_ASSET -->','<script>'+UI_SYSTEM_CSS_PATH.with_name('sheet_vitrina_v1_operator_policy.js').read_text(encoding='utf-8')+'</script>')
    return _inject_sheet_vitrina_ui_system(template)


def _render_sheet_vitrina_message_page(
    title: str,
    detail: str,
    *,
    lang: str = "ru",
) -> str:
    document = f"""<!doctype html>
<html lang="{html.escape(lang, quote=True)}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)}</title>
  <style>
    body {{ display: grid; place-items: center; padding: 24px; }}
    .message-page {{ width: min(520px, 100%); border: 1px solid var(--border); border-radius: 10px; background: var(--panel); padding: 24px; box-shadow: var(--shadow); }}
    .message-page h1 {{ margin: 0; }}
    .message-page p {{ margin: 12px 0 0; color: var(--muted); line-height: 1.6; }}
  </style>
</head>
<body>
  <main class="message-page">
    <h1>{html.escape(title)}</h1>
    <p>{html.escape(detail)}</p>
  </main>
</body>
</html>"""
    return _inject_sheet_vitrina_ui_system(document, operator_script=False)


def load_registry_upload_http_entrypoint_config() -> RegistryUploadHttpEntrypointConfig:
    host = os.environ.get("REGISTRY_UPLOAD_HTTP_HOST", DEFAULT_HOST).strip() or DEFAULT_HOST

    raw_port = os.environ.get("REGISTRY_UPLOAD_HTTP_PORT", str(DEFAULT_PORT)).strip()
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ValueError(f"REGISTRY_UPLOAD_HTTP_PORT must be an integer, got {raw_port!r}") from exc
    if port < 0 or port > 65535:
        raise ValueError(f"REGISTRY_UPLOAD_HTTP_PORT must be between 0 and 65535, got {port}")

    upload_path = os.environ.get("REGISTRY_UPLOAD_HTTP_PATH", DEFAULT_UPLOAD_PATH).strip() or DEFAULT_UPLOAD_PATH
    if not upload_path.startswith("/"):
        raise ValueError("REGISTRY_UPLOAD_HTTP_PATH must start with /")

    cost_price_upload_path = (
        os.environ.get("COST_PRICE_UPLOAD_HTTP_PATH", DEFAULT_COST_PRICE_UPLOAD_PATH).strip()
        or DEFAULT_COST_PRICE_UPLOAD_PATH
    )
    if not cost_price_upload_path.startswith("/"):
        raise ValueError("COST_PRICE_UPLOAD_HTTP_PATH must start with /")

    sheet_plan_path = os.environ.get("SHEET_VITRINA_HTTP_PATH", DEFAULT_SHEET_PLAN_PATH).strip() or DEFAULT_SHEET_PLAN_PATH
    if not sheet_plan_path.startswith("/"):
        raise ValueError("SHEET_VITRINA_HTTP_PATH must start with /")

    sheet_refresh_path = (
        os.environ.get("SHEET_VITRINA_REFRESH_HTTP_PATH", DEFAULT_SHEET_REFRESH_PATH).strip()
        or DEFAULT_SHEET_REFRESH_PATH
    )
    if not sheet_refresh_path.startswith("/"):
        raise ValueError("SHEET_VITRINA_REFRESH_HTTP_PATH must start with /")

    sheet_status_path = (
        os.environ.get("SHEET_VITRINA_STATUS_HTTP_PATH", DEFAULT_SHEET_STATUS_PATH).strip()
        or DEFAULT_SHEET_STATUS_PATH
    )
    if not sheet_status_path.startswith("/"):
        raise ValueError("SHEET_VITRINA_STATUS_HTTP_PATH must start with /")

    sheet_operator_ui_path = (
        os.environ.get("SHEET_VITRINA_OPERATOR_UI_PATH", DEFAULT_SHEET_OPERATOR_UI_PATH).strip()
        or DEFAULT_SHEET_OPERATOR_UI_PATH
    )
    if not sheet_operator_ui_path.startswith("/"):
        raise ValueError("SHEET_VITRINA_OPERATOR_UI_PATH must start with /")

    raw_runtime_dir = os.environ.get("REGISTRY_UPLOAD_RUNTIME_DIR", str(DEFAULT_RUNTIME_DIR)).strip()
    runtime_dir = Path(raw_runtime_dir).expanduser()

    return RegistryUploadHttpEntrypointConfig(
        host=host,
        port=port,
        upload_path=upload_path,
        cost_price_upload_path=cost_price_upload_path,
        sheet_plan_path=sheet_plan_path,
        sheet_refresh_path=sheet_refresh_path,
        sheet_status_path=sheet_status_path,
        sheet_operator_ui_path=sheet_operator_ui_path,
        runtime_dir=runtime_dir,
    )


def build_registry_upload_http_server(
    config: RegistryUploadHttpEntrypointConfig,
    entrypoint: RegistryUploadHttpEntrypoint | None = None,
    *,
    advertise_window_v3: bool = True,
    snapshot_pilot_store: Path | None = None,
    finished_snapshots_default: bool = False,
    history_snapshot_store: Path | None = None,
    isolate_web_reads: bool = False,
) -> HTTPServer:
    runtime_entrypoint = entrypoint or RegistryUploadHttpEntrypoint(runtime_dir=config.runtime_dir)
    handler_cls = _build_handler(
        runtime_entrypoint,
        upload_path=config.upload_path,
        cost_price_upload_path=config.cost_price_upload_path,
        sheet_plan_path=config.sheet_plan_path,
        sheet_refresh_path=config.sheet_refresh_path,
        sheet_load_path=DEFAULT_SHEET_LOAD_PATH,
        sheet_status_path=config.sheet_status_path,
        sheet_job_path=DEFAULT_SHEET_JOB_PATH,
        sheet_operator_ui_path=config.sheet_operator_ui_path,
        advertise_window_v3=advertise_window_v3,
        snapshot_pilot_store=snapshot_pilot_store,
        finished_snapshots_default=finished_snapshots_default,
        history_snapshot_store=history_snapshot_store,
    )
    server_type = DashboardHttpServer if isolate_web_reads else RegistryUploadHttpServer
    return server_type((config.host, config.port), handler_cls)


def _sheet_vitrina_control_read_context(entrypoint: RegistryUploadHttpEntrypoint):
    runtime = entrypoint.runtime
    if not os.path.lexists(runtime.db_path):
        # Preserve first-run bootstrap for a truly absent operational store.
        # An existing or damaged store must never fall back to a RW read.
        return nullcontext()
    return window_read_context(runtime.db_path, runtime_dir=runtime.runtime_dir)


def _build_handler(
    entrypoint: RegistryUploadHttpEntrypoint,
    *,
    upload_path: str,
    cost_price_upload_path: str,
    sheet_plan_path: str,
    sheet_refresh_path: str,
    sheet_load_path: str,
    sheet_status_path: str,
    sheet_job_path: str,
    sheet_operator_ui_path: str,
    advertise_window_v3: bool = True,
    snapshot_pilot_store: Path | None = None,
    finished_snapshots_default: bool = False,
    history_snapshot_store: Path | None = None,
) -> type[BaseHTTPRequestHandler]:
    class RegistryUploadHandler(BaseHTTPRequestHandler):
        runtime_entrypoint = entrypoint
        _window_v3_service = None

        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            if isinstance(self.server, DashboardHttpServer):
                # Select from the fully parsed request, before auth or domain
                # access. Only the exact reads below may overlap another lane.
                lock = self.server.request_lock(self.command, self.path)
                lock.acquire()
                self._dashboard_lock = lock
            return True

        def handle_one_request(self) -> None:
            self._web_auth_request_active = False
            self.__dict__.pop("_web_request_user", None)
            try:
                super().handle_one_request()
            except Exception as exc:
                if not is_sqlite_contention_error(exc):
                    raise
                self.close_connection = True
                _write_json_response(self, HTTPStatus.SERVICE_UNAVAILABLE, {"error": exc})
            finally:
                try:
                    admission = getattr(self, "_maintenance_admission", None)
                    if admission is not None:
                        self._maintenance_admission = None
                        admission.__exit__(None, None, None)
                finally:
                    lock = self.__dict__.pop("_dashboard_lock", None)
                    if lock is not None:
                        lock.release()

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib_parse.urlparse(self.path)
            self._sqlite_request_started_at = time.monotonic()
            set_sqlite_operation_context(
                endpoint=parsed.path,
                operation="POST",
                phase="request",
                priority="interactive",
                owner="registry-http",
            )
            if parsed.path == DEFAULT_WEB_AUTH_LOGIN_PATH:
                _handle_web_auth_login(self, parsed.query)
                return
            if parsed.path == DEFAULT_WEB_AUTH_LOGOUT_PATH:
                _handle_web_auth_logout(self)
                return
            if not _ensure_web_auth(self, parsed):
                return
            if parsed.path == "/v1/business-data-cycle/dispatch":
                if not _ensure_cycle_dispatch_access(self, parsed):
                    return
                if not _ensure_business_data_write_allowed(self, parsed.path):
                    return
                try:
                    if parsed.query:
                        raise ValueError('cycle dispatch POST query is forbidden')
                    length = int(self.headers.get('Content-Length', '0'))
                    if not 0 < length <= 4096:
                        raise ValueError('cycle dispatch body exceeds bound')
                    payload = json.loads(self.rfile.read(length))
                    if not isinstance(payload, dict):
                        raise ValueError('cycle dispatch body must be an object')
                    result = entrypoint.handle_business_data_cycle_dispatch_request(payload)
                    _write_json_response(self, HTTPStatus.OK, result, extra_headers={"Cache-Control": "private, no-store"})
                except (ValueError, RuntimeError) as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"status": "blocked", "accepted": False, "error": str(exc)})
                return
            if parsed.path in {sheet_refresh_path, DEFAULT_SHEET_WEB_VITRINA_GROUP_REFRESH_PATH,
                    DEFAULT_SHEET_WEB_VITRINA_AUTO_SCHEDULES_RUN_NOW_PATH, DEFAULT_WAREHOUSES_SYNC_PATH}:
                from packages.application.business_data_cycle_dispatch import legacy_refusal
                managed = legacy_refusal(entrypoint.runtime.runtime_dir)
                if managed is not None:
                    _write_json_response(self, HTTPStatus.CONFLICT, managed)
                    return
            if bidder_http.handles(parsed.path):
                config = _web_auth_config()
                user = _authenticated_web_user(self, config) if config["enabled"] else None
                bidder_http.dispatch(self, parsed,
                    user=user if user and _user_has_section_access(user, WEB_AUTH_SECTION_ADS) else None,
                    same_origin=_request_origin(self), write_json=_write_json_response)
                return
            if search_cluster_cleaner_http.handles(parsed.path):
                if not _ensure_business_data_write_allowed(self, parsed.path):
                    return
                search_cluster_cleaner_http.dispatch(
                    self, parsed, entrypoint.cleaner_web, auth_config=_web_auth_config,
                    authenticated_user=_authenticated_web_user,
                    has_ads=lambda user: _user_has_section_access(user, WEB_AUTH_SECTION_ADS),
                    write_json=_write_json_response,
                )
                return
            if parsed.path == DEFAULT_SHEET_WEB_VITRINA_PERFORMANCE_PATH:
                if not _ensure_web_vitrina_performance_same_origin(self):
                    return
                try:
                    performance_payload = _load_web_vitrina_performance_payload(self)
                    event = normalize_web_vitrina_performance_envelope(performance_payload)
                except _WebVitrinaPerformanceRequestTooLarge as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                        {"error": str(exc), "code": "performance_request_too_large"},
                        extra_headers={"Cache-Control": "private, no-store"},
                    )
                    return
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc), "code": "performance_envelope_invalid"},
                        extra_headers={"Cache-Control": "private, no-store"},
                    )
                    return
                emit_web_vitrina_performance_event(event)
                _write_empty_private_response(self, HTTPStatus.NO_CONTENT)
                return
            if not _ensure_business_data_write_allowed(self, parsed.path):
                return
            if parsed.path == DEFAULT_STOCK_MONITOR_PATH + "/refresh":
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                if not _ensure_ff_pool_csrf(self, parsed.path):
                    return
                try:
                    body = _load_request_payload(self, max_request_bytes=4096)
                    if set(body) - {"period_days"}:
                        raise ValueError("Неизвестные параметры мониторинга.")
                    payload = entrypoint.handle_stock_monitor_refresh_request(body)
                except FfPoolSurfaceError as exc:
                    _write_json_response(self, HTTPStatus(exc.http_status), {"error": str(exc)})
                    return
                except (TypeError, ValueError) as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except HeavyAdmissionBusy:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": "Сейчас выполняется общий пересчёт."})
                    return
                _write_json_response(self, HTTPStatus.ACCEPTED, payload, extra_headers={"Cache-Control": "private, no-store"})
                return
            if parsed.path.startswith(DEFAULT_SHEET_FEEDBACKS_PATH + "/buyer-support/pilot/"):
                _handle_buyer_support_pilot_post(self, parsed, entrypoint)
                return
            if parsed.path in AUTOANSWERS_MUTATION_PATHS and not _ensure_autoanswers_csrf(self, parsed.path):
                return
            if _is_ff_pool_mutation_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                if not _ensure_ff_pool_csrf(self, parsed.path):
                    return
                try:
                    payload = _handle_ff_pool_post(
                        self,
                        entrypoint=entrypoint,
                        path=parsed.path,
                        actor=_current_web_user_actor(self),
                    )
                except HeavyAdmissionBusy as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {
                        "status": "busy", "error_code": "heavy_producer_running",
                        "error": str(exc), "accepted": False, "source_effects_started": False,
                    })
                    return
                except (
                    FfPoolSurfaceError,
                    FfPoolXlsxError,
                    FfWbSupplyOriginError,
                    WbFbsWarehouseRegistryError,
                ) as exc:
                    status = int(getattr(exc, "http_status", HTTPStatus.UNPROCESSABLE_ENTITY))
                    _write_json_response(
                        self,
                        HTTPStatus(status),
                        {
                            "error": str(exc),
                            "code": getattr(exc, "code", "ff_pool_request_invalid"),
                            "details": getattr(exc, "details", None),
                        },
                    )
                    return
                except (TypeError, ValueError, json.JSONDecodeError) as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc), "code": "ff_pool_request_invalid"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return
            if parsed.path in {
                DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_SETTINGS_PATH,
                DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_BACKLOG_PREVIEW_PATH,
                DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_BACKLOG_ENQUEUE_PATH,
                DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_TRANSITION_PREVIEW_PATH,
            }:
                if not _ensure_feedback_capability(self, parsed.path, WEB_AUTH_SECTION_FEEDBACKS):
                    return
                if not _ensure_feedback_capability(self, parsed.path, WEB_AUTH_PERMISSION_FEEDBACKS_AUTOANSWERS_ADMIN):
                    return
                try:
                    body = _load_optional_request_payload(self)
                    actor = _current_web_user_actor(self)
                    if parsed.path == DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_SETTINGS_PATH:
                        payload = entrypoint.handle_sheet_feedbacks_autoanswers_settings_update_request(
                            body, actor_id=actor
                        )
                    elif parsed.path == DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_TRANSITION_PREVIEW_PATH:
                        payload = entrypoint.handle_sheet_feedbacks_autoanswers_transition_preview_request(
                            body, actor_id=actor
                        )
                    elif parsed.path == DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_BACKLOG_PREVIEW_PATH:
                        payload = entrypoint.handle_sheet_feedbacks_autoanswers_backlog_preview_request(
                            actor_id=actor
                        )
                    else:
                        payload = entrypoint.handle_sheet_feedbacks_autoanswers_backlog_enqueue_request(
                            body, actor_id=actor
                        )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except AutoanswersRuntimeError as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": str(exc), "code": exc.code})
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return
            if parsed.path == DEFAULT_AUTO_UPDATES_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    body = _load_request_payload(self)
                    payload = entrypoint.handle_auto_updates_update_request(
                        body,
                        actor=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc), "code": "auto_updates_invalid_request"},
                    )
                    return
                except RuntimeError as exc:
                    text = str(exc)
                    lowered = text.lower()
                    if "stale policy revision" in lowered:
                        code = "auto_updates_stale_revision"
                    elif "no-op" in lowered:
                        code = "auto_updates_no_change"
                    elif "lifecycle contract" in lowered:
                        code = "auto_updates_dedicated_lifecycle_required"
                    elif "readback" in lowered or "drift" in lowered:
                        code = "auto_updates_readback_failed"
                    else:
                        code = "auto_updates_action_blocked"
                    _write_json_response(
                        self,
                        HTTPStatus.CONFLICT,
                        {"error": text, "code": code},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"auto-updates update failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path in {
                DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_APPROVE_PATH,
                DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_GENERATE_PATH,
                DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_REGENERATE_PATH,
                DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_EDIT_PATH,
            }:
                if not _ensure_feedback_capability(self, parsed.path, WEB_AUTH_SECTION_FEEDBACKS):
                    return
                if not _ensure_feedback_capability(self, parsed.path, WEB_AUTH_PERMISSION_FEEDBACKS_AI_REVIEW):
                    return
                try:
                    body = _load_request_payload(self)
                    actor = _current_web_user_actor(self)
                    if parsed.path == DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_GENERATE_PATH:
                        payload = entrypoint.handle_sheet_feedbacks_autoanswers_generate_request(
                            body, actor_id=actor
                        )
                    elif parsed.path == DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_REGENERATE_PATH:
                        payload = entrypoint.handle_sheet_feedbacks_autoanswers_regenerate_request(
                            body, actor_id=actor
                        )
                    elif parsed.path == DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_EDIT_PATH:
                        payload = entrypoint.handle_sheet_feedbacks_autoanswers_manual_edit_request(
                            body, actor_id=actor
                        )
                    else:
                        payload = entrypoint.handle_sheet_feedbacks_autoanswers_approve_request(
                            body, actor_id=actor
                        )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except AutoanswersRuntimeError as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": str(exc), "code": exc.code})
                    return
                _write_json_response(self, HTTPStatus.ACCEPTED, payload)
                return
            if parsed.path == DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_SYNC_PATH:
                if not _ensure_feedback_capability(self, parsed.path, WEB_AUTH_SECTION_FEEDBACKS):
                    return
                try:
                    body = _load_request_payload(self)
                    payload = entrypoint.handle_sheet_feedbacks_autoanswers_sync_request(
                        body, actor_id=_current_web_user_actor(self)
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                _write_json_response(self, HTTPStatus.ACCEPTED, payload)
                return
            if parsed.path == DEFAULT_SETTINGS_USERS_PATH:
                _handle_settings_user_create(self, entrypoint)
                return
            if parsed.path in {
                DEFAULT_MANAGEMENT_TAX_PATH,
                DEFAULT_CALCULATION_PARAMETERS_PATH,
                DEFAULT_CALCULATION_PARAMETERS_PREVIEW_PATH,
                DEFAULT_PROXY_V4_PARAMETERS_PATH,
                DEFAULT_PROXY_V4_PARAMETERS_PREVIEW_PATH,
            }:
                if not _ensure_operator_role(self, parsed.path):
                    return
                body = {}
                try:
                    body = _load_request_payload(self)
                    _bind_policy_request_identity(self,body)
                    if parsed.path == DEFAULT_MANAGEMENT_TAX_PATH:
                        payload = entrypoint.handle_management_tax_save_request(
                            body, actor=_current_web_user_actor(self),
                        )
                    elif parsed.path == DEFAULT_CALCULATION_PARAMETERS_PREVIEW_PATH:
                        payload = entrypoint.handle_calculation_parameters_preview_request(body)
                    elif parsed.path == DEFAULT_PROXY_V4_PARAMETERS_PREVIEW_PATH:
                        payload = entrypoint.handle_proxy_v4_parameters_preview_request(body)
                    elif parsed.path == DEFAULT_PROXY_V4_PARAMETERS_PATH:
                        payload = entrypoint.handle_proxy_v4_parameters_save_request(
                            body,
                            actor=_current_web_user_actor(self),
                        )
                    else:
                        payload = entrypoint.handle_calculation_parameters_save_request(
                            body,
                            actor=_current_web_user_actor(self),
                        )
                except WarehouseSyncBusyError as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, _policy_request_error(entrypoint,body,exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"calculation parameters failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return
            if parsed.path in {
                DEFAULT_PARTNER_REPORT_SETTINGS_PATH,
                DEFAULT_PARTNER_REPORT_PREVIEW_PATH,
                DEFAULT_PARTNER_REPORT_PREVIEW_XLSX_PATH,
            }:
                try:
                    body = _load_request_payload(self)
                    actor = _current_web_user_config_key(self)
                    if parsed.path == DEFAULT_PARTNER_REPORT_SETTINGS_PATH:
                        payload = entrypoint.handle_partner_report_settings_save_request(
                            body, actor=actor, operation_id=self.headers.get("X-Operator-Operation-Id")
                        )
                    elif parsed.path == DEFAULT_PARTNER_REPORT_PREVIEW_PATH:
                        payload = entrypoint.handle_partner_report_preview_request(body)
                    else:
                        workbook, filename, _verification = (
                            entrypoint.handle_partner_report_preview_workbook_request(body)
                        )
                        _write_binary_response(
                            self,
                            HTTPStatus.OK,
                            workbook,
                            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            filename=filename,
                            as_attachment=True,
                        )
                        return
                except PartnerReportError as exc:
                    status = (
                        HTTPStatus.NOT_FOUND
                        if exc.code == "report_not_found"
                        else HTTPStatus.CONFLICT
                        if exc.code in {
                            "source_coverage_incomplete",
                            "preview_source_digest_changed",
                        }
                        else HTTPStatus.UNPROCESSABLE_ENTITY
                    )
                    _write_json_response(
                        self,
                        status,
                        {"error": str(exc), "code": exc.code, "blockers": exc.blockers},
                    )
                    return
                except ValueError as exc:
                    _write_json_response(self,HTTPStatus.UNPROCESSABLE_ENTITY,{"error":str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"partner report operation failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return
            if parsed.path in {
                DEFAULT_FF_INVENTORY_PREVIEW_PATH,
                DEFAULT_FF_INVENTORY_CONFIRM_PATH,
                DEFAULT_FF_INVENTORY_ROLLBACK_PATH,
                DEFAULT_FF_OVERHEAD_PREVIEW_PATH,
                DEFAULT_FF_OVERHEAD_CONFIRM_PATH,
                DEFAULT_FF_OVERHEAD_REVERSAL_PREVIEW_PATH,
                DEFAULT_FF_OVERHEAD_REVERSAL_CONFIRM_PATH,
            }:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    actor = _current_web_user_actor(self)
                    if parsed.path == DEFAULT_FF_INVENTORY_PREVIEW_PATH:
                        upload_payload = _load_uploaded_file_payload(self)
                        fields = (
                            upload_payload.get("fields")
                            if isinstance(upload_payload.get("fields"), Mapping)
                            else {}
                        )
                        payload = entrypoint.handle_ff_inventory_preview_request(
                            upload_payload["workbook_bytes"],
                            business_date=str(fields.get("business_date") or ""),
                            uploaded_filename=str(upload_payload.get("filename") or "inventory.xlsx"),
                            request_id=str(
                                fields.get("request_id")
                                or f"ffi_{uuid4().hex}"
                            ),
                            actor=actor,
                        )
                    else:
                        body = _load_request_payload(self)
                        if body.get("confirm") is not True and parsed.path in {
                            DEFAULT_FF_INVENTORY_CONFIRM_PATH,
                            DEFAULT_FF_INVENTORY_ROLLBACK_PATH,
                            DEFAULT_FF_OVERHEAD_CONFIRM_PATH,
                            DEFAULT_FF_OVERHEAD_REVERSAL_CONFIRM_PATH,
                        }:
                            raise ValueError("explicit confirm is required")
                        if parsed.path == DEFAULT_FF_INVENTORY_CONFIRM_PATH:
                            payload = entrypoint.handle_ff_inventory_confirm_request(body, actor=actor)
                        elif parsed.path == DEFAULT_FF_INVENTORY_ROLLBACK_PATH:
                            payload = entrypoint.handle_ff_inventory_rollback_request(body, actor=actor)
                        elif parsed.path == DEFAULT_FF_OVERHEAD_PREVIEW_PATH:
                            if not body.get("request_id"):
                                body = {**body, "request_id": f"ffo_{uuid4().hex}"}
                            payload = entrypoint.handle_ff_overhead_preview_request(
                                body,
                                actor=actor,
                            )
                        elif parsed.path == DEFAULT_FF_OVERHEAD_CONFIRM_PATH:
                            payload = entrypoint.handle_ff_overhead_confirm_request(body, actor=actor)
                        elif parsed.path == DEFAULT_FF_OVERHEAD_REVERSAL_PREVIEW_PATH:
                            payload = entrypoint.handle_ff_overhead_reversal_preview_request(body)
                        else:
                            payload = entrypoint.handle_ff_overhead_reversal_confirm_request(body, actor=actor)
                except (FfInventoryReconciliationError, FfOverheadAllocationError) as exc:
                    status = (
                        HTTPStatus.CONFLICT
                        if "stale" in getattr(exc, "code", "")
                        or "changed" in getattr(exc, "code", "")
                        else HTTPStatus.UNPROCESSABLE_ENTITY
                    )
                    _write_json_response(
                        self,
                        status,
                        {
                            "error": str(exc),
                            "code": getattr(exc, "code", "ff_document_blocked"),
                            "details": getattr(exc, "details", None),
                        },
                    )
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                response_status = int(payload.pop("http_status", HTTPStatus.OK))
                _write_json_response(self, HTTPStatus(response_status), payload)
                return

            if parsed.path in {
                DEFAULT_WAREHOUSES_SYNC_PATH,
                DEFAULT_WAREHOUSES_EMERGENCY_PREVIEW_PATH,
                DEFAULT_WAREHOUSES_EMERGENCY_APPLY_PATH,
            }:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    body = _load_optional_request_payload(self)
                    if parsed.path == DEFAULT_WAREHOUSES_SYNC_PATH:
                        payload = entrypoint.handle_warehouse_manual_sync_start_request(
                            body, request_scope=_current_web_user_config_key(self),
                        )
                    elif parsed.path == DEFAULT_WAREHOUSES_EMERGENCY_PREVIEW_PATH:
                        payload = entrypoint.handle_warehouse_emergency_preview_request()
                    else:
                        payload = entrypoint.handle_warehouse_emergency_apply_request(body)
                except WarehouseRequestConflict as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": str(exc), "code": "request_key_conflict"})
                    return
                except WarehouseSyncBusyError as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"warehouse operation failed: {exc}"},
                    )
                    return
                _write_json_response(
                    self,
                    HTTPStatus.ACCEPTED
                    if parsed.path == DEFAULT_WAREHOUSES_SYNC_PATH
                    and str(payload.get("status") or "") != "busy"
                    else HTTPStatus.OK,
                    payload,
                )
                return
            if parsed.path == upload_path:
                try:
                    payload = _load_request_payload(self)
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
                    return

                try:
                    result = entrypoint.handle_bundle_payload(payload, actor=_current_web_user_actor(self))
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"registry upload runtime failed: {exc}"},
                    )
                    return

                response = asdict(result)
                if result.status == "accepted":
                    from packages.application.operator_compat_uploads import read_version
                    response["acceptance"] = read_version(entrypoint.runtime.db_path, "registry_bundle_upload", result.bundle_version)
                _write_json_response(
                    self,
                    _http_status_for_result(result),
                    response,
                )
                return

            if parsed.path == cost_price_upload_path:
                try:
                    payload = _load_request_payload(self)
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
                    return

                try:
                    result = entrypoint.handle_cost_price_payload(payload, actor=_current_web_user_actor(self))
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"cost price upload runtime failed: {exc}"},
                    )
                    return

                response = asdict(result)
                if result.status == "accepted":
                    from packages.application.operator_compat_uploads import read_version
                    response["acceptance"] = read_version(entrypoint.runtime.db_path, "cost_price_upload", result.dataset_version)
                _write_json_response(
                    self,
                    _http_status_for_cost_price_result(result),
                    response,
                )
                return

            if parsed.path == sheet_refresh_path:
                try:
                    payload = _load_optional_request_payload(self)
                    as_of_date = _resolve_as_of_date(parsed.query, payload)
                    async_requested = _resolve_async_requested(payload)
                    auto_load_requested = _resolve_auto_load_requested(payload)
                    auto_refresh_requested = _resolve_auto_refresh_requested(payload)
                    auto_schedule_id = _resolve_auto_schedule_id(payload)
                    auto_schedule_due_at = _resolve_auto_schedule_due_at(payload)
                    auto_trigger_source = _resolve_auto_trigger_source(payload)
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
                    return

                if async_requested:
                    try:
                        if auto_refresh_requested:
                            job_payload = entrypoint.start_sheet_auto_refresh_job(
                                as_of_date=as_of_date or None,
                                schedule_id=auto_schedule_id,
                                due_at=auto_schedule_due_at,
                                trigger_source=auto_trigger_source or "scheduled",
                            )
                        else:
                            job_payload = entrypoint.start_sheet_refresh_job(
                                as_of_date=as_of_date or None,
                                auto_load=auto_refresh_requested,
                            )
                    except HeavyAdmissionBusy as exc:
                        _write_json_response(self, HTTPStatus.CONFLICT,
                            {'status': 'busy', 'reason': str(exc), 'retryable': True, 'effects_started': False})
                        return
                    except Exception as exc:  # pragma: no cover - bounded fallback
                        _write_json_response(
                            self,
                            HTTPStatus.INTERNAL_SERVER_ERROR,
                            {"error": f"sheet vitrina refresh runtime failed: {exc}"},
                        )
                        return

                    _write_json_response(
                        self,
                        HTTPStatus.ACCEPTED,
                        _with_sheet_job_urls(job_payload, sheet_job_path),
                    )
                    return

                try:
                    if auto_refresh_requested:
                        refresh_result = entrypoint.handle_sheet_auto_refresh_request(
                            as_of_date=as_of_date or None,
                            schedule_id=auto_schedule_id,
                            due_at=auto_schedule_due_at,
                            trigger_source=auto_trigger_source or "scheduled",
                        )
                    else:
                        refresh_result = entrypoint.handle_sheet_refresh_request(
                            as_of_date=as_of_date or None,
                            auto_load=auto_refresh_requested,
                        )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except LegacyGoogleSheetsContourArchivedError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.GONE,
                        {
                            "error": str(exc),
                            "status": "archived",
                            "target": "legacy_google_sheets_contour",
                        },
                    )
                    return
                except HeavyAdmissionBusy as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT,
                        {'status': 'busy', 'reason': str(exc), 'retryable': True, 'effects_started': False})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina refresh runtime failed: {exc}"},
                    )
                    return

                _write_json_response(
                    self,
                    HTTPStatus.OK,
                    refresh_result,
                )
                return

            if parsed.path == sheet_load_path:
                try:
                    payload = _load_optional_request_payload(self)
                    as_of_date = _resolve_as_of_date(parsed.query, payload)
                    async_requested = _resolve_async_requested(payload)
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
                    return

                if async_requested:
                    try:
                        job_payload = entrypoint.start_sheet_load_job(as_of_date=as_of_date or None)
                    except LegacyGoogleSheetsContourArchivedError as exc:
                        _write_json_response(
                            self,
                            HTTPStatus.GONE,
                            {
                                "error": str(exc),
                                "status": "archived",
                                "target": "legacy_google_sheets_contour",
                            },
                        )
                        return
                    except Exception as exc:  # pragma: no cover - bounded fallback
                        _write_json_response(
                            self,
                            HTTPStatus.INTERNAL_SERVER_ERROR,
                            {"error": f"sheet vitrina load runtime failed: {exc}"},
                        )
                        return

                    _write_json_response(
                        self,
                        HTTPStatus.ACCEPTED,
                        _with_sheet_job_urls(job_payload, sheet_job_path),
                    )
                    return

                try:
                    load_result = entrypoint.handle_sheet_load_request(as_of_date=as_of_date or None)
                except LegacyGoogleSheetsContourArchivedError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.GONE,
                        {
                            "error": str(exc),
                            "status": "archived",
                            "target": "legacy_google_sheets_contour",
                        },
                    )
                    return
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina load runtime failed: {exc}"},
                    )
                    return

                _write_json_response(
                    self,
                    HTTPStatus.OK,
                    load_result,
                )
                return

            if parsed.path == DEFAULT_SHEET_WEB_VITRINA_HEALTH_RECOVERY_START_PATH:
                try:
                    payload = _load_request_payload(self)
                    job_payload = entrypoint.handle_sheet_web_vitrina_health_recovery_start_request(
                        payload
                    )
                except SheetVitrinaHealthRecoveryConflict as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, exc.payload())
                    return
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
                    return
                except HeavyAdmissionBusy as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT,
                        {'status': 'busy', 'reason': str(exc), 'retryable': True, 'effects_started': False})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina health recovery failed: {exc}"},
                    )
                    return
                _write_json_response(
                    self,
                    HTTPStatus.ACCEPTED,
                    _with_sheet_job_urls(job_payload, sheet_job_path),
                )
                return

            if parsed.path == DEFAULT_SHEET_WEB_VITRINA_GROUP_REFRESH_PATH:
                try:
                    payload = _load_optional_request_payload(self)
                    source_group_id = _resolve_source_group_id(parsed.query, payload)
                    as_of_date = _resolve_as_of_date(parsed.query, payload)
                    job_payload = entrypoint.start_sheet_source_group_refresh_job(
                        source_group_id=source_group_id,
                        as_of_date=as_of_date or None,
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
                    return
                except HeavyAdmissionBusy as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT,
                        {'status': 'busy', 'reason': str(exc), 'retryable': True, 'effects_started': False})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina group refresh runtime failed: {exc}"},
                    )
                    return

                _write_json_response(
                    self,
                    HTTPStatus.ACCEPTED,
                    _with_sheet_job_urls(job_payload, sheet_job_path),
                )
                return

            if parsed.path == DEFAULT_SHEET_WEB_VITRINA_AUTO_SCHEDULES_PATH:
                try:
                    payload = _load_optional_request_payload(self)
                    result = entrypoint.handle_sheet_web_vitrina_auto_schedules_save_request(payload)
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina auto schedule runtime failed: {exc}"},
                    )
                    return

                _write_json_response(
                    self,
                    HTTPStatus.OK,
                    result,
                )
                return

            if parsed.path == DEFAULT_SHEET_WEB_VITRINA_AUTO_SCHEDULES_RUN_NOW_PATH:
                try:
                    payload = _load_optional_request_payload(self)
                    job_payload = entrypoint.handle_sheet_web_vitrina_auto_schedules_run_now_request(payload)
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina auto schedule run-now failed: {exc}"},
                    )
                    return

                _write_json_response(
                    self,
                    HTTPStatus.ACCEPTED,
                    _with_sheet_job_urls(job_payload, sheet_job_path),
                )
                return

            if parsed.path in {METRIC_DIRECTORY_PATH, NOTIFICATION_PREFS_PATH}:
                _handle_directory_preferences(self, parsed, entrypoint, history_snapshot_store)
                return

            if parsed.path == DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH:
                try:
                    payload = _load_optional_request_payload(self)
                    result = entrypoint.handle_sheet_web_vitrina_user_config_save_request(
                        user_key=_current_web_user_config_key(self),
                        payload=payload,
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina user config save failed: {exc}"},
                    )
                    return
                if result.get("status") == "conflict":
                    _write_json_response(self, HTTPStatus.CONFLICT, result)
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_SHEET_RESEARCH_SKU_GROUP_COMPARISON_CALCULATE_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_research_sku_group_comparison_calculate_request(
                        payload,
                        page_route=DEFAULT_SHEET_WEB_VITRINA_UI_PATH,
                        read_route=DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina research calculation failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_SHEET_RESEARCH_PROMOTIONS_CALCULATE_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_research_promotions_calculate_request(
                        payload,
                        page_route=DEFAULT_SHEET_WEB_VITRINA_UI_PATH,
                        read_route=DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina research promotions calculation failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_WB_WAREHOUSE_EXCLUSION_SETTINGS_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                body = {}
                try:
                    body = _load_request_payload(self)
                    _bind_policy_request_identity(self,body)
                    result = entrypoint.handle_wb_warehouse_exclusion_settings_save_request(
                        body,
                        user_key=_current_web_user_actor(self),
                    )
                except SkuManagementError as exc:
                    response_payload = _policy_request_error(entrypoint,body,exc)
                    response_payload.update(exc.payload)
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        response_payload,
                    )
                    return
                except ValueError as exc:
                    _write_json_response(self,HTTPStatus.UNPROCESSABLE_ENTITY,_policy_request_error(entrypoint,body,exc))
                    return
                except Exception:
                    _write_json_response(self,HTTPStatus.INTERNAL_SERVER_ERROR,{'error':'policy acceptance result unknown; read the same operation'})
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            inventory_balance_post = parsed.path in {
                DEFAULT_SKU_INVENTORY_BALANCE_SETTINGS_PATH,
                DEFAULT_SKU_INVENTORY_BALANCE_CALCULATE_PATH,
                DEFAULT_SKU_INVENTORY_BALANCE_APPLY_JOBS_PATH,
                DEFAULT_SKU_INVENTORY_BALANCE_MANUAL_PENDING_PATH,
            } or (
                parsed.path.startswith(DEFAULT_SKU_INVENTORY_BALANCE_CALCULATIONS_PREFIX + "/")
                and parsed.path.endswith("/override")
            ) or (
                parsed.path.startswith(DEFAULT_SKU_INVENTORY_BALANCE_APPLY_JOBS_PATH + "/")
                and parsed.path.endswith("/resume")
            )
            if inventory_balance_post:
                body = {}
                try:
                    body = _load_request_payload(self)
                    actor = _current_web_user_config_key(self)
                    if parsed.path == DEFAULT_SKU_INVENTORY_BALANCE_SETTINGS_PATH:
                        result = entrypoint.handle_sku_inventory_balance_settings_save_request(
                            body,
                            user_key=actor,
                            actor=_current_web_user_actor(self),
                        )
                    elif parsed.path == DEFAULT_SKU_INVENTORY_BALANCE_CALCULATE_PATH:
                        result = entrypoint.handle_sku_inventory_balance_calculate_request(
                            body,
                            user_key=actor,
                            actor=actor,
                        )
                    elif parsed.path == DEFAULT_SKU_INVENTORY_BALANCE_APPLY_JOBS_PATH:
                        result = entrypoint.handle_sku_inventory_balance_apply_start_request(
                            body,
                            actor=actor,
                            operator_actor=_current_web_user_actor(self),
                        )
                    elif parsed.path == DEFAULT_SKU_INVENTORY_BALANCE_MANUAL_PENDING_PATH:
                        result = entrypoint.handle_sku_inventory_balance_manual_pending_request(
                            body,
                            actor=actor,
                        )
                    elif parsed.path.endswith("/override"):
                        calculation_id = parsed.path[
                            len(DEFAULT_SKU_INVENTORY_BALANCE_CALCULATIONS_PREFIX) + 1 : -len("/override")
                        ].strip("/")
                        if not calculation_id or "/" in calculation_id:
                            raise SkuManagementError("invalid inventory balance calculation path")
                        result = entrypoint.handle_sku_inventory_balance_override_request(
                            calculation_id,
                            body,
                            actor=actor,
                        )
                    else:
                        job_id = parsed.path[
                            len(DEFAULT_SKU_INVENTORY_BALANCE_APPLY_JOBS_PATH) + 1 : -len("/resume")
                        ].strip("/")
                        if not job_id or "/" in job_id:
                            raise SkuManagementError("invalid inventory balance apply-job path")
                        result = entrypoint.handle_sku_inventory_balance_apply_resume_request(
                            job_id,
                            body,
                            actor=actor,
                            operator_actor=_current_web_user_actor(self),
                        )
                except SkuManagementError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    if parsed.path == DEFAULT_SKU_INVENTORY_BALANCE_SETTINGS_PATH:
                        response_payload.update(_business_settings_request_error(entrypoint,body))
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except (TypeError, ValueError) as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc), **(_business_settings_request_error(entrypoint,body) if parsed.path == DEFAULT_SKU_INVENTORY_BALANCE_SETTINGS_PATH else {})})
                    return
                except Exception:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "inventory balance operation failed with a controlled server error"},
                    )
                    return
                _write_json_response(
                    self,
                    (
                        HTTPStatus.ACCEPTED
                        if parsed.path == DEFAULT_SKU_INVENTORY_BALANCE_CALCULATE_PATH
                        else HTTPStatus.OK
                    ),
                    result,
                )
                return

            sku_management_post_handlers = {
                DEFAULT_SKU_MANAGEMENT_SETTINGS_PATH: lambda body, actor: entrypoint.handle_sku_management_settings_save_request(body, user_key=actor, actor=_current_web_user_actor(self)),
                DEFAULT_SKU_MANAGEMENT_PRICE_PREVIEW_PATH: lambda body, actor: entrypoint.handle_sku_management_price_preview_request(body, actor=actor),
                DEFAULT_SKU_MANAGEMENT_PRICE_COMMIT_PATH: lambda body, actor: entrypoint.handle_sku_management_price_commit_request(body, actor=actor),
                DEFAULT_SKU_MANAGEMENT_BID_PREVIEW_PATH: lambda body, actor: entrypoint.handle_sku_management_bid_preview_request(body, actor=actor),
                DEFAULT_SKU_MANAGEMENT_BID_COMMIT_PATH: lambda body, actor: entrypoint.handle_sku_management_bid_commit_request(body, actor=actor),
                DEFAULT_CHANGE_REGISTRY_MANUAL_SCAN_PATH: lambda body, actor: entrypoint.handle_change_registry_manual_scan_request(body, actor=actor),
                DEFAULT_CHANGE_REGISTRY_EXTERNAL_PATH: lambda body, actor: entrypoint.handle_change_registry_external_request(body, actor=actor),
                DEFAULT_CHANGE_REGISTRY_ANNOTATIONS_PATH: lambda body, actor: entrypoint.handle_change_registry_annotation_request(body, actor=actor),
            }
            if parsed.path in sku_management_post_handlers:
                payload = {}
                try:
                    payload = _load_request_payload(self)
                    actor = _current_web_user_config_key(self)
                    result = sku_management_post_handlers[parsed.path](payload, actor)
                except SkuManagementError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    if parsed.path == DEFAULT_SKU_MANAGEMENT_SETTINGS_PATH:
                        response_payload.update(_business_settings_request_error(entrypoint,payload))
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except (WbPricesManagementError, SheetVitrinaV1AdsError) as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(getattr(exc, "payload", {}) or {})
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc), **(_business_settings_request_error(entrypoint,payload) if parsed.path == DEFAULT_SKU_MANAGEMENT_SETTINGS_PATH else {})})
                    return
                except Exception:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "sku management operation failed with a controlled server error"},
                    )
                    return
                _write_json_response(
                    self,
                    (
                        HTTPStatus.ACCEPTED
                        if parsed.path == DEFAULT_CHANGE_REGISTRY_MANUAL_SCAN_PATH
                        else HTTPStatus.OK
                    ),
                    result,
                )
                return

            if parsed.path == DEFAULT_SHEET_ADS_BID_PREVIEW_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_ads_bid_preview_request(payload)
                except SheetVitrinaV1AdsError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina ads bid preview failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_SHEET_ADS_BID_COMMIT_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_ads_bid_commit_request(
                        payload,
                        actor=_current_web_user_config_key(self),
                    )
                except SheetVitrinaV1AdsError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina ads bid commit failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_SHEET_PRICES_PREVIEW_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_prices_preview_request(payload)
                except WbPricesManagementError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina prices preview failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_SHEET_PRICES_SPP_TEST_START_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_prices_spp_test_start_request(
                        payload,
                        actor=_current_web_user_config_key(self),
                        operator_actor=_current_web_user_actor(self),
                    )
                except WbSppTesterError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina prices SPP test start failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_SHEET_PRICES_SPP_TEST_RESTORE_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_prices_spp_test_restore_request(
                        payload,
                        actor=_current_web_user_config_key(self),
                        operator_actor=_current_web_user_actor(self),
                    )
                except WbSppTesterError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina prices SPP test restore failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_SHEET_PRICES_UPLOAD_TASK_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_prices_upload_task_request(
                        payload,
                        actor=_current_web_user_config_key(self),
                    )
                except WbPricesManagementError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina prices upload task failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_AI_PROMPT_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_feedbacks_ai_prompt_save_request(payload,actor=_current_web_user_actor(self))
                except ValueError as exc:
                    from packages.application.operator_feedback_analysis_settings import SourceRejected
                    _write_json_response(
                        self,
                        HTTPStatus.CONFLICT if isinstance(exc,SourceRejected) else HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc), "code": exc.code if isinstance(exc,SourceRejected) else 'analysis_settings_unknown'},
                    )
                    return
                except SheetVitrinaV1FeedbacksAiError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina feedbacks AI prompt failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_AI_ANALYZE_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_feedbacks_ai_analyze_request(payload)
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except SheetVitrinaV1FeedbacksAiError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina feedbacks AI analyze failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_EXPORT_PATH:
                try:
                    payload = _load_request_payload(self)
                    workbook_bytes, filename = entrypoint.handle_sheet_feedbacks_export_request(payload)
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina feedbacks export failed: {exc}"},
                    )
                    return

                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    workbook_bytes,
                    content_type=FEEDBACKS_EXPORT_CONTENT_TYPE,
                    filename=filename,
                    as_attachment=True,
                )
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SYNC_STATUS_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_feedbacks_complaints_sync_status_request(payload)
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except SheetVitrinaV1FeedbacksComplaintsError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina feedbacks complaints status sync failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, _with_complaints_sync_job_urls(result))
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SUBMIT_SELECTED_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_feedbacks_complaints_submit_selected_request(payload,actor=_current_web_user_actor(self))
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except SheetVitrinaV1FeedbacksComplaintsError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina feedbacks complaints submit job failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, _with_complaints_submit_job_urls(result))
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_SCHEDULES_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_feedbacks_auto_complaints_schedules_save_request(payload,actor=_current_web_user_actor(self))
                except ValueError as exc:
                    from packages.application.operator_feedback_complaint_schedules import SourceRejected
                    _write_json_response(self, HTTPStatus.CONFLICT if isinstance(exc,SourceRejected) else HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error":str(exc),"code":exc.code if isinstance(exc,SourceRejected) else 'complaint_schedules_unknown'})
                    return
                except SheetVitrinaV1FeedbacksAutoComplaintsError as exc:
                    _write_json_response(self, HTTPStatus(exc.http_status), _auto_complaints_error_payload(exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(self, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"sheet vitrina feedbacks automation schedules failed: {exc}"})
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUN_NOW_PATH:
                payload = None
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_feedbacks_auto_complaints_run_now_request(payload,actor=_current_web_user_actor(self))
                except ValueError as exc:
                    from packages.application.operator_complaint_runs import NotSaved
                    _write_json_response(self, HTTPStatus.CONFLICT if isinstance(exc,NotSaved) else HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error":str(exc),"code":exc.code if isinstance(exc,NotSaved) else 'complaint_run_unknown',
                         "status":"not_saved" if isinstance(exc,NotSaved) else 'unknown',
                         "operation_id":payload.get('operation_id') if isinstance(payload,dict) else None})
                    return
                except SheetVitrinaV1FeedbacksAutoComplaintsError as exc:
                    _write_json_response(self, HTTPStatus(exc.http_status), _auto_complaints_error_payload(exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(self, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"sheet vitrina feedbacks automation run-now failed: {exc}"})
                    return
                _write_json_response(self, HTTPStatus.ACCEPTED, result)
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_TICK_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sheet_feedbacks_auto_complaints_tick_request(payload)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except SheetVitrinaV1FeedbacksAutoComplaintsError as exc:
                    _write_json_response(self, HTTPStatus(exc.http_status), _auto_complaints_error_payload(exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(self, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"sheet vitrina feedbacks automation tick failed: {exc}"})
                    return
                _write_json_response(self, HTTPStatus.ACCEPTED, result)
                return

            if parsed.path == DEFAULT_SOURCES_SESSIONS_PATH and parsed.query == "scope=login":
                if not _ensure_operator_role(self, parsed.path) or not _ensure_seller_viewer_same_origin(self):
                    return
                from packages.application.wb_login import request_refresh
                try:
                    payload = request_refresh(entrypoint, opening=self.headers.get("X-WB-Opening", ""))
                except (OSError, ValueError, RuntimeError):
                    _write_json_response(self, HTTPStatus.SERVICE_UNAVAILABLE, {"error": "login_status_unavailable"})
                    return
                _write_json_response(self, HTTPStatus.ACCEPTED, payload, extra_headers={"Cache-Control": "private, no-store"})
                return

            if parsed.path == DEFAULT_SELLER_PORTAL_SESSION_CHECK_PATH:
                try:
                    job_payload = entrypoint.start_seller_portal_session_check_job(
                        launcher_download_path=DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
                    )
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"seller portal session check failed: {exc}"},
                    )
                    return
                _write_json_response(
                    self,
                    HTTPStatus.ACCEPTED,
                    _with_sheet_job_urls(job_payload, sheet_job_path),
                )
                return

            if parsed.path == DEFAULT_WB_BUYER_RECOVERY_START_PATH:
                viewer_owner = _buyer_viewer_owner(self)
                viewer_expires_at = _buyer_viewer_session_expiry(self)
                if not viewer_owner or not viewer_expires_at:
                    _write_auth_forbidden(self, parsed.path)
                    return
                if not _ensure_buyer_viewer_same_origin(self):
                    return
                if _buyer_viewer_run_owned_by_other(self):
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": "buyer recovery is controlled by another operator"})
                    return
                try:
                    payload = _load_optional_request_payload(self)
                    replace = _resolve_replace_requested(payload, default=False)
                    result = entrypoint.handle_wb_buyer_session_recovery_start_request(
                        launcher_download_path=DEFAULT_WB_BUYER_RECOVERY_LAUNCHER_PATH,
                        replace=replace,
                        viewer_owner=viewer_owner,
                        viewer_expires_at=viewer_expires_at,
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except _buyer_chrome_busy_error():
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": "buyer browser is already in use"})
                    return
                except Exception:
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "buyer session recovery start failed"},
                    )
                    return
                run_id = str(result.get("run_id") or "")
                if not run_id or not _buyer_viewer_run_matches(self, run_id):
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": "buyer recovery is controlled by another operator"})
                    return
                _write_json_response(self, HTTPStatus.OK, result, extra_headers={"Set-Cookie": _buyer_viewer_run_cookie(self, run_id)})
                return

            if parsed.path == DEFAULT_WB_BUYER_RECOVERY_STOP_PATH:
                if not _buyer_viewer_owner(self):
                    _write_auth_forbidden(self, parsed.path)
                    return
                if not _ensure_buyer_viewer_same_origin(self):
                    return
                if _buyer_viewer_run_owned_by_other(self):
                    _write_json_response(self, HTTPStatus.FORBIDDEN, {"error": "buyer recovery belongs to another operator"})
                    return
                try:
                    payload = _load_optional_request_payload(self)
                    raw_run_id = payload.get("run_id")
                    if raw_run_id is not None and not isinstance(raw_run_id, str):
                        raise ValueError("run_id must be a string when provided")
                    result = entrypoint.handle_wb_buyer_session_recovery_stop_request(
                        launcher_download_path=DEFAULT_WB_BUYER_RECOVERY_LAUNCHER_PATH,
                        run_id=str(raw_run_id or "") or None,
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception:
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "buyer session recovery stop failed"},
                    )
                    return
                if result.get("reason") == "buyer_recovery_run_not_current" or (result.get("status") == "error" and result.get("running")):
                    _write_json_response(self, HTTPStatus.CONFLICT, result)
                    return
                _write_json_response(self, HTTPStatus.OK, result, extra_headers={"Set-Cookie": _buyer_viewer_run_cookie(self, "")})
                return

            if parsed.path == DEFAULT_WB_BUYER_RECOVERY_FINISH_PATH:
                if not _buyer_viewer_owner(self):
                    _write_auth_forbidden(self, parsed.path)
                    return
                if not _ensure_buyer_viewer_same_origin(self):
                    return
                try:
                    payload = _load_optional_request_payload(self)
                    run_id = payload.get("run_id")
                    if not isinstance(run_id, str) or not run_id:
                        raise ValueError("run_id required")
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if not _buyer_viewer_run_matches(self, run_id):
                    _write_json_response(self, HTTPStatus.FORBIDDEN, {"error": "buyer recovery belongs to another operator"})
                    return
                try:
                    result = entrypoint.handle_wb_buyer_session_recovery_finish_request(
                        launcher_download_path=DEFAULT_WB_BUYER_RECOVERY_LAUNCHER_PATH,
                        run_id=run_id,
                    )
                except Exception:
                    _write_json_response(self, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "buyer login finish failed"})
                    return
                if result.get("reason") in {"buyer_recovery_run_not_current", "buyer_chrome_finish_not_ready"}:
                    _write_json_response(self, HTTPStatus.CONFLICT, result)
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_SHEET_WEB_VITRINA_SELLER_RECOVERY_START_PATH:
                _write_json_response(
                    self,
                    HTTPStatus.GONE,
                    {
                        "error": "Seller Portal login moved to Settings",
                        "settings_url": f"{DEFAULT_SETTINGS_UI_PATH}#sources-sessions",
                    },
                )
                return

            if parsed.path == DEFAULT_SELLER_PORTAL_RECOVERY_START_PATH:
                viewer_owner = _seller_viewer_owner(self)
                viewer_expires_at = _seller_viewer_session_expiry(self)
                if not viewer_owner or not viewer_expires_at:
                    _write_auth_forbidden(self, parsed.path)
                    return
                if not _ensure_seller_viewer_same_origin(self):
                    return
                if _seller_viewer_run_owned_by_other(self):
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": "seller recovery is controlled by another operator"})
                    return
                try:
                    payload = _load_optional_request_payload(self)
                    replace = _resolve_replace_requested(payload, default=False)
                    request_id = str(payload.get("request_id") or "")
                    if request_id and not re.fullmatch(r"[0-9a-f]{32}", request_id):
                        raise ValueError("invalid seller login request_id")
                    recovery_payload = entrypoint.handle_seller_portal_recovery_start_request(
                        launcher_download_path=DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
                        replace=replace,
                        viewer_owner=viewer_owner,
                        viewer_expires_at=viewer_expires_at,
                        request_id=request_id,
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
                    return
                except PermissionError:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": "seller recovery is controlled by another operator"})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"seller portal recovery start failed: {exc}"},
                    )
                    return
                run_id = str(recovery_payload.get("run_id") or "")
                if recovery_payload.get("running") and (not run_id or not _seller_viewer_run_matches(self, run_id)):
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": "seller recovery is controlled by another operator"})
                    return
                recovery_payload = {
                    **recovery_payload,
                    "viewer_available": bool(
                        recovery_payload.get("running") and recovery_payload.get("run_status") == "awaiting_login"
                    ),
                }
                headers = {"Set-Cookie": _seller_viewer_run_cookie(self, run_id)} if recovery_payload.get("running") else {}
                _write_json_response(self, HTTPStatus.OK, recovery_payload, extra_headers=headers)
                return

            if parsed.path == DEFAULT_SELLER_PORTAL_RECOVERY_STOP_PATH:
                if not _seller_viewer_owner(self):
                    _write_auth_forbidden(self, parsed.path)
                    return
                if not _ensure_seller_viewer_same_origin(self):
                    return
                try:
                    payload = _load_optional_request_payload(self)
                    run_id = payload.get("run_id")
                    request_id = str(payload.get("request_id") or "")
                    if request_id:
                        if not re.fullmatch(r"[0-9a-f]{32}", request_id):
                            raise ValueError("invalid seller login request_id")
                        recovery_payload = entrypoint.handle_seller_portal_recovery_cancel_request(
                            launcher_download_path=DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
                            request_id=request_id,
                            viewer_owner=_seller_viewer_owner(self),
                        )
                    else:
                        if not isinstance(run_id, str) or not run_id:
                            raise ValueError("run_id or request_id required")
                        if not _seller_viewer_run_matches(self, run_id):
                            _write_json_response(self, HTTPStatus.FORBIDDEN, {"error": "seller recovery belongs to another operator"})
                            return
                        recovery_payload = entrypoint.handle_seller_portal_recovery_stop_request(
                            launcher_download_path=DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
                            run_id=run_id,
                        )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except PermissionError:
                    _write_json_response(self, HTTPStatus.FORBIDDEN, {"error": "seller recovery belongs to another operator"})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"seller portal recovery stop failed: {exc}"},
                    )
                    return
                if recovery_payload.get("run_failure_code") == "run_replaced":
                    _write_json_response(self, HTTPStatus.CONFLICT, recovery_payload)
                    return
                _write_json_response(self, HTTPStatus.OK, recovery_payload, extra_headers={"Set-Cookie": _seller_viewer_run_cookie(self, "")})
                return

            if parsed.path == DEFAULT_SELLER_PORTAL_RECOVERY_FINISH_PATH:
                if not _seller_viewer_owner(self):
                    _write_auth_forbidden(self, parsed.path)
                    return
                if not _ensure_seller_viewer_same_origin(self):
                    return
                try:
                    payload = _load_optional_request_payload(self)
                    run_id = payload.get("run_id")
                    if not isinstance(run_id, str) or not run_id:
                        raise ValueError("run_id required")
                    if not _seller_viewer_run_matches(self, run_id):
                        _write_json_response(self, HTTPStatus.FORBIDDEN, {"error": "seller recovery belongs to another operator"})
                        return
                    result = entrypoint.handle_seller_portal_recovery_finish_request(
                        launcher_download_path=DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH, run_id=run_id,
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception:
                    _write_json_response(self, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "seller login confirmation failed"})
                    return
                if result.get("run_failure_code") in {"run_replaced", "finish_not_ready"}:
                    _write_json_response(self, HTTPStatus.CONFLICT, result)
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_SHEET_PLAN_REPORT_BASELINE_UPLOAD_PATH:
                try:
                    upload_payload = _load_uploaded_file_payload(self)
                    payload = entrypoint.handle_sheet_plan_report_baseline_upload_request(
                        upload_payload["workbook_bytes"],
                        uploaded_filename=str(upload_payload.get("filename") or ""),
                        uploaded_content_type=str(upload_payload.get("content_type") or ""),
                        operation_id=self.headers.get("X-Operator-Operation-Id"),
                        actor=_current_web_user_actor(self),
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SUPPLIER_SHIPMENTS_PARSE_PATH:
                try:
                    upload_payload = _load_uploaded_file_payload(self)
                    payload = entrypoint.handle_supplier_shipments_parse_request(
                        upload_payload["workbook_bytes"],
                        uploaded_filename=str(upload_payload.get("filename") or ""),
                        uploaded_content_type=str(upload_payload.get("content_type") or ""),
                        supplier_safe=_current_web_user_is_supplier(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {
                            "error": (
                                "supplier invoice parse failed"
                                if _current_web_user_is_supplier(self)
                                else f"supplier invoice parse failed: {exc}"
                            )
                        },
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SUPPLIER_SHIPMENT_REGISTRY_COMPARE_QUOTE_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    upload_payload = _load_uploaded_file_payload(self)
                    fields = upload_payload.get("fields") if isinstance(upload_payload.get("fields"), Mapping) else {}
                    shipment_id = str(fields.get("shipment_id") or "").strip()
                    if not shipment_id:
                        raise ValueError("shipment_id field is required")
                    payload = entrypoint.handle_supplier_shipment_registry_compare_quote_request(
                        shipment_id,
                        upload_payload["workbook_bytes"],
                        uploaded_filename=str(upload_payload.get("filename") or ""),
                        uploaded_content_type=str(upload_payload.get("content_type") or ""),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier shipment registry quote comparison failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_CNY_DISTRIBUTIONS_PATH or parsed.path.startswith(DEFAULT_CNY_DISTRIBUTIONS_PATH + "/"):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    from packages.application.supplier_payment_distribution import PaymentDistributions
                    distributions = PaymentDistributions(entrypoint.cny_ledger_block)
                    actor = _current_web_user_actor(self)
                    if parsed.path == DEFAULT_CNY_DISTRIBUTIONS_PATH:
                        uploaded = _load_uploaded_file_payload(self)
                        fields = uploaded.get("fields") or {}
                        result = distributions.stage(uploaded["workbook_bytes"], uploaded["filename"], actor, str(fields.get("shipment_id") or ""), only_if_payment=fields.get("only_if_payment") == "1")
                    else:
                        doc_id = parsed.path[len(DEFAULT_CNY_DISTRIBUTIONS_PATH) + 1:]
                        if doc_id.endswith("/statement"):
                            doc_id = doc_id[:-10]
                            bank = entrypoint.supplier_financial_documents_block
                            if self.headers.get("Content-Type", "").startswith("multipart/"):
                                uploaded = _load_uploaded_file_payload(self)
                                result = distributions.statement(doc_id, bank, body=uploaded["workbook_bytes"], filename=uploaded["filename"])
                            else:
                                body = _load_request_payload(self)
                                result = distributions.statement(doc_id, bank, sha=str(body.get("source_sha256") or ""), choices=body.get("anchor_choices"))
                        else:
                            result = distributions.save(doc_id, _load_request_payload(self), actor, request_scope=_current_web_user_config_key(self))
                except (ValueError, OSError) as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_CNY_ACCOUNT_DOCUMENTS_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    upload_payload = _load_uploaded_file_payload(self)
                    payload = entrypoint.handle_cny_account_upload_request(
                        upload_payload["workbook_bytes"],
                        uploaded_filename=str(upload_payload.get("filename") or ""),
                        uploaded_content_type=str(upload_payload.get("content_type") or ""),
                        fields=(upload_payload.get("fields") if isinstance(upload_payload.get("fields"), Mapping) else {}),
                        actor=_current_web_user_actor(self), request_scope=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"CNY account document upload failed: {exc}"},
                    )
                    return
                response_status = int(payload.pop("http_status", HTTPStatus.OK))
                _write_json_response(self, HTTPStatus(response_status), payload)
                return

            if parsed.path == DEFAULT_CNY_ACCOUNT_OPENING_BALANCE_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_cny_account_opening_balance_request(payload, actor=_current_web_user_actor(self), request_scope=_current_web_user_config_key(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"CNY opening balance save failed: {exc}"},
                    )
                    return
                response_status = int(result.pop("http_status", HTTPStatus.OK))
                _write_json_response(self, HTTPStatus(response_status), result)
                return

            if parsed.path == DEFAULT_CNY_ACCOUNT_REPLAY_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    result = entrypoint.handle_cny_account_replay_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"CNY ledger replay failed: {exc}"},
                    )
                    return
                response_status = int(result.pop("http_status", HTTPStatus.OK))
                _write_json_response(self, HTTPStatus(response_status), result)
                return

            if _is_supplier_shipment_contract_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id = _resolve_supplier_shipment_id_from_contract_path(parsed.path)
                    upload_payload = _load_uploaded_file_payload(self)
                    payload = entrypoint.handle_supplier_shipments_contract_upload_request(
                        shipment_id,
                        upload_payload["workbook_bytes"],
                        uploaded_filename=str(upload_payload.get("filename") or ""),
                        uploaded_content_type=str(upload_payload.get("content_type") or ""),
                        fields=upload_payload.get("fields") if isinstance(upload_payload.get("fields"), Mapping) else {},
                        actor=_current_web_user_config_key(self), request_scope=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier shipment contract upload failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            parts = _supplier_financial_path_parts(parsed.path)
            if len(parts) == 3 and parts[1] == "invoice-correction" and parts[2] in {"import", "preview", "confirm"}:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                from packages.application import supplier_invoice_correction_service as corrections
                from apps.production_apply_contract import AdapterError
                try:
                    if parts[2] == "import":
                        file = _load_uploaded_file_payload(self, max_request_bytes=21 * 1024 * 1024)
                        body = file["workbook_bytes"]
                        if len(body) > 20 * 1024 * 1024:
                            raise ValueError("Допустимый размер инвойса — 20 МБ")
                        saved = entrypoint.supplier_shipments_block.parse_upload(body,
                            uploaded_filename=file["filename"], for_correction=True)
                        result = {"upload_id": saved["upload_id"], "filename": saved["source_filename"]}
                    else:
                        request = _load_request_payload(self, max_request_bytes=2 * 1024 * 1024)
                        actor = _current_web_user_config_key(self)
                        result = (corrections.preview(entrypoint.runtime, parts[0], request, actor) if parts[2] == "preview"
                                  else corrections.confirm(entrypoint.runtime, parts[0], str(request.get("preview_id") or ""), actor,
                                                           display_actor=_current_web_user_actor(self)))
                except (ValueError, KeyError, TypeError, AdapterError) as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if _is_supplier_factual_dates_action_path(parsed.path, "preview"):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id = _resolve_supplier_factual_dates_shipment_id(parsed.path)
                    payload = entrypoint.handle_supplier_factual_dates_preview_request(
                        shipment_id, _load_request_payload(self)
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_supplier_factual_dates_action_path(parsed.path, "confirm"):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id = _resolve_supplier_factual_dates_shipment_id(parsed.path)
                    payload = entrypoint.handle_supplier_factual_dates_confirm_request(
                        shipment_id,
                        _load_request_payload(self),
                        actor=_current_web_user_config_key(self),
                        request_scope=_current_web_user_config_key(self),
                    )
                except HeavyAdmissionBusy as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {
                        "status": "busy", "error_code": "heavy_producer_running",
                        "error": str(exc), "accepted": False, "source_effects_started": False,
                    })
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                response_status = (
                    HTTPStatus.ACCEPTED
                    if str(payload.get("status") or "") == "accepted"
                    else HTTPStatus.OK
                )
                _write_json_response(self, response_status, payload)
                return

            if _is_supplier_financial_documents_confirm_upload_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id = _supplier_financial_path_parts(parsed.path)[0]
                    payload = entrypoint.handle_supplier_financial_documents_confirm_upload_request(
                        shipment_id, _load_request_payload(self),
                        actor=_current_web_user_actor(self), request_scope=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                response_status = int(payload.pop("http_status", HTTPStatus.OK))
                _write_json_response(self, HTTPStatus(response_status), payload)
                return

            if _is_supplier_payment_zero_fee_confirmation_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id, payment_document_id = (
                        _resolve_supplier_payment_zero_fee_confirmation_ids(
                            parsed.path
                        )
                    )
                    payload = entrypoint.handle_supplier_payment_zero_fee_confirmation_request(
                        shipment_id,
                        payment_document_id,
                        _load_request_payload(self),
                        actor=_current_web_user_config_key(self), request_scope=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.CONFLICT,
                        {"error": str(exc)},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_supplier_financial_document_delete_preview_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id, document_id = _resolve_supplier_financial_document_ids(parsed.path)
                    payload = entrypoint.handle_supplier_financial_document_delete_preview_request(
                        shipment_id,
                        document_id,
                        actor=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_supplier_financial_document_delete_confirm_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id, document_id = _resolve_supplier_financial_document_ids(parsed.path)
                    request_payload = _load_request_payload(self)
                    payload = entrypoint.handle_supplier_financial_document_delete_request(
                        shipment_id,
                        document_id,
                        str(request_payload.get("confirmation_token") or ""),
                        actor=_current_web_user_config_key(self), operator_payload=request_payload,
                        request_scope=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                response_status = int(payload.pop("http_status", HTTPStatus.OK))
                _write_json_response(self, HTTPStatus(response_status), payload)
                return

            if _is_supplier_financial_documents_collection_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id = _resolve_supplier_financial_shipment_id(parsed.path)
                    upload_payload = _load_uploaded_file_payload(self)
                    payload = entrypoint.handle_supplier_financial_documents_upload_request(
                        shipment_id,
                        upload_payload["workbook_bytes"],
                        uploaded_filename=str(upload_payload.get("filename") or ""),
                        uploaded_content_type=str(upload_payload.get("content_type") or ""),
                        fields=(upload_payload.get("fields") if isinstance(upload_payload.get("fields"), Mapping) else {}),
                        actor=_current_web_user_actor(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier financial document upload failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_supplier_financial_document_confirm_import_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id, document_id = _resolve_supplier_financial_document_ids(parsed.path)
                    confirm_payload = _load_optional_request_payload(self)
                    selected_operation_ids = confirm_payload.get(
                        "selected_operation_ids"
                    )
                    if selected_operation_ids is not None and not isinstance(
                        selected_operation_ids, list
                    ):
                        raise ValueError(
                            "selected_operation_ids must be an array"
                        )
                    payload = entrypoint.handle_supplier_financial_document_confirm_import_request(
                        shipment_id,
                        document_id,
                        selected_operation_ids=selected_operation_ids,
                        expected_source_sha256=str(
                            confirm_payload.get("source_sha256") or ""
                        ),
                        expected_target_revision=str(
                            confirm_payload.get("target_revision") or ""
                        ),
                        operator_payload=confirm_payload, actor=_current_web_user_actor(self),
                        request_scope=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier financial document import confirm failed: {exc}"},
                    )
                    return
                response_status = (
                    HTTPStatus.ACCEPTED
                    if int(payload.get("http_status") or 0) == 202
                    else HTTPStatus.OK
                )
                _write_json_response(self, response_status, payload)
                return

            if parsed.path == DEFAULT_SUPPLIER_SHIPMENTS_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_supplier_shipments_create_request(
                        payload,
                        supplier_safe=_current_web_user_is_supplier(self),
                        actor=_current_web_user_actor(self), request_scope=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {
                            "error": (
                                "supplier shipment create failed"
                                if _current_web_user_is_supplier(self)
                                else f"supplier shipment create failed: {exc}"
                            )
                        },
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_TRADE_DOCUMENTS_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    upload_payload = _load_uploaded_file_payload(self)
                    result = entrypoint.handle_trade_documents_create_request(
                        upload_payload["workbook_bytes"],
                        uploaded_filename=str(upload_payload.get("filename") or ""),
                        uploaded_content_type=str(upload_payload.get("content_type") or ""),
                        fields=upload_payload.get("fields") if isinstance(upload_payload.get("fields"), Mapping) else {},
                        actor=_current_web_user_config_key(self), request_scope=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"trade document upload failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if _is_supplier_shipment_rematch_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id = _resolve_supplier_shipment_id_from_rematch_path(parsed.path)
                    payload = _load_optional_request_payload(self)
                    result = entrypoint.handle_supplier_shipments_rematch_request(shipment_id, payload, actor=_current_web_user_actor(self), request_scope=_current_web_user_config_key(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier shipment rematch failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if _is_supplier_shipment_price_check_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id = _resolve_supplier_shipment_id_from_price_check_path(parsed.path)
                    payload = _load_optional_request_payload(self)
                    result = entrypoint.handle_supplier_shipments_price_check_request(
                        shipment_id,
                        payload,
                        actor=_current_web_user_actor(self), request_scope=_current_web_user_config_key(self),
                        native_actor=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier shipment price check failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_NOMENCLATURE_IMPORT_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    upload_payload = _load_uploaded_file_payload(self)
                    result = entrypoint.handle_nomenclature_import_request(
                        upload_payload["workbook_bytes"],
                        uploaded_filename=str(upload_payload.get("filename") or ""),
                        uploaded_content_type=str(upload_payload.get("content_type") or ""),
                        dry_run=_resolve_optional_query_bool(parsed.query, "dry_run"),
                        actor=_current_web_user_actor(self),
                        request_id=self.headers.get("X-Operator-Request-ID") or upload_payload["fields"].get("operator_request_id"),
                        expected_revision=_nomenclature_expected_value(upload_payload["fields"].get("operator_expected_revision")) if upload_payload["fields"].get("operator_expected_revision") else _nomenclature_expected_header(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, _nomenclature_rejection_payload(self,entrypoint,exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"nomenclature import failed: {exc}"},
                    )
                    return
                if result.get("status")!="ok":
                    rejection=_nomenclature_rejection_payload(self,entrypoint,ValueError('import validation rejected'))
                    result={**result,**{key:value for key,value in rejection.items() if key!='error'}}
                response_status = HTTPStatus.OK if result.get("status") == "ok" else HTTPStatus.BAD_REQUEST
                _write_json_response(self, response_status, result)
                return

            if parsed.path == DEFAULT_NOMENCLATURE_BARCODE_SYNC_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    payload = _load_optional_request_payload(self)
                    result = entrypoint.handle_nomenclature_barcode_sync_request(payload, actor=_current_web_user_actor(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, _nomenclature_rejection_payload(self,entrypoint,exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"nomenclature barcode sync failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_SKU_GROUPS_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sku_groups_create_request(payload, actor=_current_web_user_actor(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, _nomenclature_rejection_payload(self,entrypoint,exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sku group create failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if _is_nomenclature_item_barcode_sync_path(parsed.path):
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    item_id = _resolve_nomenclature_item_barcode_sync_id(parsed.path)
                    result = entrypoint.handle_nomenclature_item_barcode_sync_request(item_id, actor=_current_web_user_actor(self), request_id=self.headers.get("X-Operator-Request-ID"), expected_revision=_nomenclature_expected_header(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, _nomenclature_rejection_payload(self,entrypoint,exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"nomenclature barcode sync failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_NOMENCLATURE_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_nomenclature_create_request(payload, actor=_current_web_user_actor(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, _nomenclature_rejection_payload(self,entrypoint,exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"nomenclature create failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path in {
                DEFAULT_FACTORY_ORDER_UPLOAD_STOCK_FF_PATH,
                DEFAULT_FACTORY_ORDER_UPLOAD_INBOUND_FACTORY_PATH,
                DEFAULT_FACTORY_ORDER_UPLOAD_INBOUND_FF_TO_WB_PATH,
            }:
                try:
                    upload_payload = _load_uploaded_file_payload(self)
                    dataset_type = _resolve_factory_order_dataset_type_from_upload_path(parsed.path)
                    payload = entrypoint.handle_factory_order_upload_request(
                        dataset_type,
                        upload_payload["workbook_bytes"],
                        uploaded_filename=str(upload_payload.get("filename") or ""),
                        uploaded_content_type=str(upload_payload.get("content_type") or ""),
                        operation_id=self.headers.get("X-Operator-Operation-Id"),
                        actor=_current_web_user_actor(self),
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_FACTORY_ORDER_CALCULATE_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_factory_order_calculate_request(
                        payload,
                        user_key=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"factory order runtime failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_FBS_FULFILLMENT_ORDER_CALCULATE_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_fbs_fulfillment_order_calculate_request(
                        payload,
                        user_key=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"FBS fulfillment order runtime failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_WB_REGIONAL_CALCULATE_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_wb_regional_calculate_request(
                        payload,
                        user_key=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"wb regional supply runtime failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, _with_wb_regional_urls(result))
                return

            if parsed.path == DEFAULT_WB_REGIONAL_PLANNING_OPTIONS_PATH:
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_wb_regional_planning_options_request(
                        payload,
                        user_key=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"wb regional planning runtime failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_WB_SUPPLIES_SYNC_PATH:
                try:
                    payload = _load_optional_request_payload(self)
                    result = entrypoint.handle_wb_supplies_sync_request(payload)
                except HeavyAdmissionBusy as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT,
                        {"status": "busy", "reason": str(exc), "retryable": True,
                         "effects_started": False, "accepted": False})
                    return
                except WbSuppliesBlockError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc), "contract_name": "sheet_vitrina_v1_wb_supplies"},
                    )
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"WB supplies sync failed: {exc}"},
                    )
                    return
                response_status = HTTPStatus.ACCEPTED if result.get("accepted") else HTTPStatus.OK
                _write_json_response(self, response_status, result)
                return

            if parsed.path == DEFAULT_WB_SUPPLIES_BACKFILL_PATH:
                try:
                    payload = _load_optional_request_payload(self)
                    result = entrypoint.handle_wb_supplies_backfill_request(payload)
                except HeavyAdmissionBusy as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT,
                        {"status": "busy", "reason": str(exc), "retryable": True,
                         "effects_started": False, "accepted": False})
                    return
                except WbSuppliesBlockError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc), "contract_name": "sheet_vitrina_v1_wb_supplies"},
                    )
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"WB supplies backfill failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.ACCEPTED, result)
                return

            if parsed.path in {
                DEFAULT_WB_SUPPLIES_TRANSIT_COST_ENRICH_PATH,
                DEFAULT_WB_SUPPLIES_TRANSIT_COST_CHECK_PATH,
            }:
                try:
                    payload = _load_optional_request_payload(self)
                    result = (
                        entrypoint.handle_wb_supplies_transit_cost_check_request()
                        if parsed.path == DEFAULT_WB_SUPPLIES_TRANSIT_COST_CHECK_PATH
                        else entrypoint.handle_wb_supplies_transit_cost_enrich_request(payload)
                    )
                except HeavyAdmissionBusy as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT,
                        {"status": "busy", "reason": str(exc), "retryable": True,
                         "effects_started": False, "accepted": False})
                    return
                except WbSuppliesBlockError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc), "contract_name": "sheet_vitrina_v1_wb_supplies"},
                    )
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"WB transit cost enrichment failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.ACCEPTED, result)
                return

            if parsed.path == DEFAULT_OUR_WB_COST_RECALCULATE_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    payload = _load_optional_request_payload(self)
                    result = entrypoint.handle_our_wb_cost_recalculate_request(payload)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"our WB cost recalculation failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_OWN_PRODUCT_CAPITAL_RECALCULATE_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    payload = _load_optional_request_payload(self)
                    result = entrypoint.handle_own_product_capital_recalculate_request(payload)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"own product capital recalculation failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_FF_STOCKS_PREVIEW_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    upload_payload = _load_uploaded_file_payload(self)
                    fields = upload_payload.get("fields") if isinstance(upload_payload.get("fields"), Mapping) else {}
                    operation_type = str(fields.get("operation_type") or "").strip()
                    payload = entrypoint.handle_ff_stock_preview_request(
                        upload_payload["workbook_bytes"],
                        operation_type=operation_type,
                        uploaded_filename=str(upload_payload.get("filename") or ""),
                        uploaded_content_type=str(upload_payload.get("content_type") or ""),
                    )
                except ValueError as exc:
                    from packages.application.operator_manual_ff_stock import ModernFfWorkflowRequired
                    if isinstance(exc, ModernFfWorkflowRequired):
                        _write_json_response(self, HTTPStatus.CONFLICT, {"error": str(exc), "code": exc.code, "source_not_saved": True, "modern_path": DEFAULT_SHEET_WEB_VITRINA_UI_PATH + "?tab=warehouses&warehouse=ff"})
                        return
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": f"Остатки ФФ preview failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_FF_STOCKS_CONFIRM_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_ff_stock_confirm_request(
                        payload,
                        actor=_current_web_user_actor(self),
                    )
                except ValueError as exc:
                    from packages.application.operator_manual_ff_stock import ModernFfWorkflowRequired
                    if isinstance(exc, ModernFfWorkflowRequired):
                        _write_json_response(self, HTTPStatus.CONFLICT, {"error": str(exc), "code": exc.code, "source_not_saved": True, "modern_path": DEFAULT_SHEET_WEB_VITRINA_UI_PATH + "?tab=warehouses&warehouse=ff"})
                        return
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": f"Остатки ФФ confirm failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            proof_route = _fulfillment_payment_proof_route(parsed.path)
            if proof_route and proof_route[1] in {"preview", "confirm"}:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                if not _ensure_ff_pool_csrf(self, parsed.path, allowed_content_types={"application/json", "application/pdf"}):
                    return
                upload_id, action = proof_route
                try:
                    if action == "preview":
                        length = int(self.headers.get("Content-Length", "0"))
                        if length <= 0 or length > 16 * 1024**2:
                            _write_json_response(self, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Выберите PDF не больше 16 МБ."})
                            return
                        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/pdf":
                            raise ValueError("Требуется PDF платёжного поручения.")
                        result = entrypoint.handle_fulfillment_payment_proof_preview_request(
                            upload_id, self.rfile.read(length),
                            filename=urllib_parse.unquote(self.headers.get("X-Filename", "payment-order.pdf")),
                            expected_invoice_number=urllib_parse.unquote(self.headers.get("X-Expected-Invoice-Number", "")),
                            actor=_current_web_user_actor(self))
                    else:
                        payload = _load_request_payload(self, max_request_bytes=4096)
                        result = entrypoint.handle_fulfillment_payment_proof_confirm_request(
                            upload_id, payload, actor=_current_web_user_actor(self))
                except FfPoolSurfaceError as exc:
                    _write_json_response(self, HTTPStatus(exc.http_status), {"error": str(exc), "code": exc.code})
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, _fulfillment_payment_proof_error(exc))
                    return
                except Exception:
                    _write_json_response(self, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Результат сохранения неизвестен. Проверьте ту же операцию."})
                    return
                _write_json_response(self, HTTPStatus.OK, result, extra_headers={"Cache-Control": "private, no-store"})
                return

            if parsed.path == DEFAULT_FULFILLMENT_SERVICES_UPLOADS_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    upload_payload = _load_uploaded_file_payload(self)
                    payload = entrypoint.handle_fulfillment_services_upload_request(
                        upload_payload["workbook_bytes"],
                        uploaded_filename=str(upload_payload.get("filename") or ""),
                        uploaded_content_type=str(upload_payload.get("content_type") or ""),
                        request_id=str((upload_payload.get("fields") or {}).get("request_id") or ""),
                        request_scope=_current_web_user_config_key(self), actor=_current_web_user_actor(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": f"Fulfillment upload failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            _write_json_response(
                self,
                HTTPStatus.NOT_FOUND,
                {"error": f"unsupported path: {parsed.path}"},
            )
            return

        def do_GET(self) -> None:  # noqa: N802
            request_started_perf = time.perf_counter()
            parsed = urllib_parse.urlparse(self.path)
            self._sqlite_request_started_at = time.monotonic()
            set_sqlite_operation_context(
                endpoint=parsed.path,
                operation="GET",
                phase="request",
                priority="interactive",
                owner="registry-http",
            )
            if parsed.path == DEFAULT_WEB_AUTH_LOGIN_PATH:
                _write_login_form_response(self, parsed.query)
                return
            if parsed.path == DEFAULT_WEB_AUTH_LOGOUT_PATH:
                _handle_web_auth_logout(self)
                return
            if not _ensure_web_auth(self, parsed):
                return
            if parsed.path == "/v1/business-data-cycle/dispatch":
                if not _ensure_cycle_dispatch_access(self, parsed):
                    return
                try:
                    query = urllib_parse.parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
                    if not query:
                        result = entrypoint.handle_business_data_cycle_dispatch_request()
                    elif set(query) == {'dispatch_id'} and len(query['dispatch_id']) == 1:
                        result = entrypoint.handle_business_data_cycle_readback_request(query['dispatch_id'][0])
                    elif set(query) == {'manual_request_id'} and len(query['manual_request_id']) == 1:
                        result = entrypoint.handle_business_data_cycle_dispatch_request(manual_request_id=query['manual_request_id'][0])
                    elif (set(query) == {'manual_request_id', 'recovery_as_of_date'}
                            and len(query['manual_request_id']) == 1
                            and len(query['recovery_as_of_date']) == 1):
                        result = entrypoint.handle_business_data_cycle_dispatch_request(
                            manual_request_id=query['manual_request_id'][0],
                            recovery_as_of_date=query['recovery_as_of_date'][0])
                    else:
                        raise ValueError('cycle dispatch query is forbidden')
                    _write_json_response(self, HTTPStatus.OK, result, extra_headers={"Cache-Control": "private, no-store"})
                except (ValueError, RuntimeError) as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"status": "blocked", "accepted": False, "error": str(exc)})
                return
            if parsed.path == "/v1/business-data-maintenance/activity":
                if not _ensure_admin_role(self, parsed.path):
                    return
                _write_json_response(self, HTTPStatus.OK, entrypoint.handle_business_data_maintenance_activity_request())
                return
            if (parsed.path in {
                DEFAULT_WB_BUYER_SESSION_CHECK_PATH, DEFAULT_SELLER_PORTAL_SESSION_CHECK_PATH,
                DEFAULT_WB_BUYER_RECOVERY_LAUNCHER_PATH, DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
            } or parsed.path.startswith(DEFAULT_SHEET_PRICES_UPLOAD_TASK_PATH + "/")
                or (parsed.path in {search_cluster_cleaner_http.PREFIX + "/targets", search_cluster_cleaner_http.PREFIX + "/manual-batches/eligibility"}
                    and urllib_parse.parse_qs(parsed.query).get("refresh") == ["1"])):
                if not _ensure_business_data_write_allowed(self, parsed.path):
                    return
            if bidder_http.handles(parsed.path):
                config = _web_auth_config()
                user = _authenticated_web_user(self, config) if config["enabled"] else None
                bidder_http.dispatch(self, parsed,
                    user=user if user and _user_has_section_access(user, WEB_AUTH_SECTION_ADS) else None,
                    same_origin=_request_origin(self), write_json=_write_json_response)
                return
            if search_cluster_cleaner_http.handles(parsed.path):
                search_cluster_cleaner_http.dispatch(
                    self, parsed, entrypoint.cleaner_web, auth_config=_web_auth_config,
                    authenticated_user=_authenticated_web_user,
                    has_ads=lambda user: _user_has_section_access(user, WEB_AUTH_SECTION_ADS),
                    write_json=_write_json_response,
                )
                return
            if parsed.path == DEFAULT_BUSINESS_DATA_WRITE_BARRIER_PATH:
                _write_json_response(
                    self,
                    HTTPStatus.OK,
                    _public_business_data_write_barrier_status(self),
                )
                return
            if parsed.path in {DEFAULT_SHEET_FEEDBACKS_PATH + "/buyer-support/list",
                                DEFAULT_SHEET_FEEDBACKS_PATH + "/buyer-support/detail",
                                DEFAULT_SHEET_FEEDBACKS_PATH + "/buyer-support/pilot/operation"}:
                if not _ensure_feedback_capability(self, parsed.path, WEB_AUTH_SECTION_FEEDBACKS):
                    return
                if parsed.path.endswith("/pilot/operation"):
                    auth = _web_auth_config()
                    if not auth["enabled"] or not _authenticated_web_user(self, auth):
                        _write_json_response(self, HTTPStatus.UNAUTHORIZED, {"error": "buyer_support_session_required"})
                        return
                # Single trusted cabinet context, never taken from a browser/query parameter.
                cabinet = os.environ.get("WB_BUYER_SUPPORT_CABINET_ID", "").strip()
                try:
                    query = urllib_parse.parse_qs(parsed.query, keep_blank_values=True)
                    allowed = ({"q", "filter", "period", "offset", "limit"} if parsed.path.endswith("/list")
                               else {"operation_id", "request_id"} if parsed.path.endswith("/operation") else {"kind", "id"})
                    if set(query) - allowed or any(len(v) != 1 for v in query.values()):
                        raise ValueError("invalid buyer support query")
                    if parsed.path.endswith("/list"):
                        payload = entrypoint.buyer_support_repository.list_items(
                            cabinet, query=query.get("q", [""])[0],
                            filter_state=query.get("filter", ["all"])[0],
                            period=query.get("period", ["90d"])[0],
                            offset=int(query.get("offset", ["0"])[0]), limit=int(query.get("limit", ["50"])[0]))
                    elif parsed.path.endswith("/operation"):
                        if bool(query.get("operation_id", [""])[0]) == bool(query.get("request_id", [""])[0]):
                            raise ValueError("exactly one operation selector required")
                        payload = entrypoint.buyer_support_pilot.operation(
                            cabinet, operation_id=query.get("operation_id", [""])[0],
                            request_id=query.get("request_id", [""])[0])
                        if payload.get('operation_id'):
                            payload=entrypoint._feedback_operator_result(payload,'buyer_support',payload['operation_id'],_current_web_user_actor(self))
                    else:
                        payload = entrypoint.buyer_support_pilot.detail(
                            cabinet, kind=query.get("kind", [""])[0], item_id=query.get("id", [""])[0])
                except BuyerSupportPilotError as exc:
                    _write_json_response(self, HTTPStatus(exc.http_status), {"error": exc.code, "code": exc.code})
                    return
                except ValueError:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": "invalid_buyer_support_query"})
                    return
                except KeyError:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": "buyer_support_item_not_found"})
                    return
                except Exception:
                    _write_json_response(self, HTTPStatus.SERVICE_UNAVAILABLE, {"error": "buyer_support_read_unavailable"})
                    return
                _write_json_response(self, HTTPStatus.OK, payload, extra_headers={"Cache-Control": "private, no-store"})
                return
            if parsed.path == DEFAULT_SHEET_FEEDBACKS_LOCAL_PATH:
                if not _ensure_feedback_capability(self, parsed.path, WEB_AUTH_SECTION_FEEDBACKS):
                    return
                try:
                    query = _resolve_autoanswers_local_query(parsed.query)
                    payload = entrypoint.handle_sheet_feedbacks_local_request(**query)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return
            if parsed.path == DEFAULT_SHEET_FEEDBACKS_DETAIL_PATH:
                if not _ensure_feedback_capability(self, parsed.path, WEB_AUTH_SECTION_FEEDBACKS):
                    return
                try:
                    feedback_id = _resolve_single_query_param(parsed.query, "id")
                    if not feedback_id:
                        raise ValueError("id query parameter is required")
                    payload = entrypoint.handle_sheet_feedbacks_detail_request(feedback_id)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except KeyError:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": "feedback_not_found"})
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return
            if parsed.path == DEFAULT_SHEET_FEEDBACKS_MEDIA_PATH:
                if not _ensure_feedback_capability(self, parsed.path, WEB_AUTH_SECTION_FEEDBACKS):
                    return
                try:
                    feedback_id = _resolve_single_query_param(parsed.query, "id")
                    content_version = int(_resolve_single_query_param(parsed.query, "version") or "")
                    kind = _resolve_single_query_param(parsed.query, "kind")
                    ordinal = int(_resolve_single_query_param(parsed.query, "ordinal") or "")
                    asset = _resolve_single_query_param(parsed.query, "asset") or "primary"
                    if not feedback_id or not kind:
                        raise ValueError("media asset parameters are required")
                    media = entrypoint.handle_sheet_feedbacks_media_asset_request(
                        feedback_id,
                        content_version=content_version,
                        kind=kind,
                        ordinal=ordinal,
                        asset=asset,
                    )
                except (TypeError, ValueError):
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": "invalid media asset parameters"})
                    return
                if media is None:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": "media_asset_not_found"})
                    return
                path, mime_type = media
                body = path.read_bytes()
                self.send_response(HTTPStatus.OK.value)
                self.send_header("Content-Type", mime_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "private, no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                _write_response_body(self, body)
                return
            if parsed.path == DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_SETTINGS_PATH:
                if not _ensure_feedback_capability(self, parsed.path, WEB_AUTH_SECTION_FEEDBACKS):
                    return
                payload = entrypoint.handle_sheet_feedbacks_autoanswers_settings_request()
                _write_json_response(self, HTTPStatus.OK, payload)
                return
            if parsed.path == DEFAULT_SHEET_WEB_VITRINA_UI_PATH:
                _write_html_response(
                    self,
                    HTTPStatus.OK,
                    _render_sheet_vitrina_web_vitrina_ui(
                        read_path=DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
                        finished_snapshots_enabled=bool(finished_snapshots_default and snapshot_pilot_store is not None
                            and (os.path.lexists(snapshot_pilot_store) or
                                 snapshot_pilot_store.with_name(snapshot_pilot_store.name + ".initialized").exists())),
                        finished_snapshots_configured=snapshot_pilot_store is not None,
                        history_snapshots_configured=history_snapshot_store is not None,
                        archived_metric_keys=_shell_metric_archive(self, entrypoint),
                        operator_path=sheet_operator_ui_path,
                        refresh_path=sheet_refresh_path,
                        job_path=sheet_job_path,
                        user_config_key=_current_web_user_config_key(self),
                        complaint_run_actor=_current_web_user_actor(self),
                        role=_current_web_user_role(self),
                        allowed_sections=_current_web_user_allowed_sections(self),
                        finance_explicit_sections=_current_web_user_explicit_sections(self),
                    ),
                )
                return

            if parsed.path == DEFAULT_SHEET_SUPPLIER_UI_PATH:
                role = _current_web_user_role(self)
                is_supplier_role = role == WEB_AUTH_ROLE_SUPPLIER
                has_supply_access = role != WEB_AUTH_ROLE_SUPPLIER and (
                    WEB_AUTH_SECTION_SUPPLY in _current_web_user_allowed_sections(self)
                )
                is_operator_embedded = (
                    has_supply_access
                    and _resolve_single_query_param(parsed.query, "embedded") == "operator"
                )
                _write_html_response(
                    self,
                    HTTPStatus.OK,
                    _render_sheet_vitrina_supplier_safe_ui(user_config_key=_current_web_user_config_key(self))
                    if is_supplier_role
                    else _render_sheet_vitrina_supplier_ui(
                        can_delete_shipments=has_supply_access,
                        can_edit_order_status=is_operator_embedded,
                        can_recheck_prices=is_operator_embedded,
                        can_manage_documents=is_operator_embedded,
                        can_manage_financial_documents=is_operator_embedded,
                        embedded="operator" if is_operator_embedded else "",
                        user_config_key=_current_web_user_config_key(self),
                    ),
                )
                return

            if parsed.path == DEFAULT_SETTINGS_UI_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                if _resolve_single_query_param(parsed.query, "embedded") == "1":
                    _write_html_response(
                        self,
                        HTTPStatus.OK,
                        _render_sheet_vitrina_settings_ui(
                            embedded=True,
                            can_manage_users=_current_web_user_can_manage_users(self),
                            can_view_metrics=WEB_AUTH_SECTION_VITRINA in _current_web_user_allowed_sections(self),
                            operator_actor_scope=_current_web_user_config_key(self),
                            user_config_key=_current_web_user_config_key(self),
                        ),
                    )
                    return
                _write_html_response(
                    self,
                    HTTPStatus.OK,
                    _render_sheet_vitrina_web_vitrina_ui(
                        read_path=DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
                        finished_snapshots_enabled=bool(finished_snapshots_default and snapshot_pilot_store is not None
                            and (os.path.lexists(snapshot_pilot_store) or
                                 snapshot_pilot_store.with_name(snapshot_pilot_store.name + ".initialized").exists())),
                        finished_snapshots_configured=snapshot_pilot_store is not None,
                        history_snapshots_configured=history_snapshot_store is not None,
                        archived_metric_keys=_shell_metric_archive(self, entrypoint),
                        operator_path=sheet_operator_ui_path,
                        refresh_path=sheet_refresh_path,
                        job_path=sheet_job_path,
                        user_config_key=_current_web_user_config_key(self),
                        complaint_run_actor=_current_web_user_actor(self),
                        active_tab="settings",
                        role=_current_web_user_role(self),
                        allowed_sections=_current_web_user_allowed_sections(self),
                        finance_explicit_sections=_current_web_user_explicit_sections(self),
                    ),
                )
                return

            if parsed.path == DEFAULT_INSTRUCTIONS_UI_PATH:
                try:
                    instruction = _resolve_operator_instruction_from_query(parsed.query)
                except ValueError as exc:
                    _write_html_response(
                        self,
                        HTTPStatus.BAD_REQUEST,
                        _render_instruction_error_page("Некорректный идентификатор инструкции.", str(exc)),
                    )
                    return
                if instruction is None:
                    _write_html_response(
                        self,
                        HTTPStatus.NOT_FOUND,
                        _render_instruction_error_page("Инструкция не найдена.", "Выберите опубликованную инструкцию из списка."),
                    )
                    return
                if _resolve_single_query_param(parsed.query, "embedded") == "1":
                    _write_html_response(
                        self,
                        HTTPStatus.OK,
                        _render_sheet_vitrina_instructions_ui(instruction),
                    )
                    return
                _write_html_response(
                    self,
                    HTTPStatus.OK,
                    _render_sheet_vitrina_web_vitrina_ui(
                        read_path=DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
                        finished_snapshots_enabled=bool(finished_snapshots_default and snapshot_pilot_store is not None
                            and (os.path.lexists(snapshot_pilot_store) or
                                 snapshot_pilot_store.with_name(snapshot_pilot_store.name + ".initialized").exists())),
                        finished_snapshots_configured=snapshot_pilot_store is not None,
                        history_snapshots_configured=history_snapshot_store is not None,
                        archived_metric_keys=_shell_metric_archive(self, entrypoint),
                        operator_path=sheet_operator_ui_path,
                        refresh_path=sheet_refresh_path,
                        job_path=sheet_job_path,
                        user_config_key=_current_web_user_config_key(self),
                        complaint_run_actor=_current_web_user_actor(self),
                        active_tab="instructions",
                        role=_current_web_user_role(self),
                        allowed_sections=_current_web_user_allowed_sections(self),
                        finance_explicit_sections=_current_web_user_explicit_sections(self),
                    ),
                )
                return

            if parsed.path == DEFAULT_SETTINGS_USERS_PATH:
                _handle_settings_users_list(self, entrypoint, query=parsed.query)
                return

            if parsed.path.startswith(DEFAULT_POLICY_OPERATIONS_PATH):
                parts=parsed.path[len(DEFAULT_POLICY_OPERATIONS_PATH):].split('/')
                if len(parts)!=2 or parts[0] not in {'legacy_proxy','proxy_v4_tax','wb_incident_policy','management_tax'}:
                    _write_json_response(self,HTTPStatus.NOT_FOUND,{'status':'unknown'});return
                kind,identity=parts
                guard=_ensure_supply_operator_role if kind=='wb_incident_policy' else _ensure_operator_role
                if not guard(self,parsed.path):return
                try:payload=entrypoint.handle_policy_operation_request(identity,actor=_current_web_user_actor(self))
                except Exception:
                    _write_json_response(self,HTTPStatus.SERVICE_UNAVAILABLE,{'status':'unknown','error':'policy receipt read unavailable'});return
                if payload is None or payload['operation']['domain']!=kind:
                    _write_json_response(self,HTTPStatus.NOT_FOUND,{'status':'unknown'});return
                _write_json_response(self,HTTPStatus.OK,payload);return
            if parsed.path in {DEFAULT_CALCULATION_PARAMETERS_PATH, DEFAULT_MANAGEMENT_TAX_PATH}:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    payload = (entrypoint.handle_management_tax_request() if parsed.path == DEFAULT_MANAGEMENT_TAX_PATH
                               else entrypoint.handle_calculation_parameters_request())
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"calculation parameters failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_PROXY_V4_PARAMETERS_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_proxy_v4_parameters_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"Proxy V4 parameters failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_AUTO_UPDATES_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_auto_updates_status_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"auto-updates status failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SOURCES_SESSIONS_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    if parsed.query == "scope=login":
                        from packages.application.wb_login import cards
                        _write_json_response(self, HTTPStatus.OK, cards(entrypoint), extra_headers={"Cache-Control": "private, no-store"})
                        return
                    payload = entrypoint.handle_sources_sessions_status_request(
                        seller_launcher_download_path=DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
                        buyer_launcher_download_path=DEFAULT_WB_BUYER_RECOVERY_LAUNCHER_PATH,
                        alerts_only=urllib_parse.parse_qs(parsed.query).get("scope") == ["alerts"],
                    )
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sources/sessions status failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_AUTO_UPDATES_MONITORING_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_auto_updates_status_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"auto-updates monitoring failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == sheet_operator_ui_path:
                try:
                    embedded_tab = _resolve_operator_embedded_tab_from_query(parsed.query)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if not embedded_tab:
                    _write_html_response(
                        self,
                        HTTPStatus.OK,
                        _render_sheet_vitrina_web_vitrina_ui(
                            read_path=DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
                        finished_snapshots_enabled=bool(finished_snapshots_default and snapshot_pilot_store is not None
                            and (os.path.lexists(snapshot_pilot_store) or
                                 snapshot_pilot_store.with_name(snapshot_pilot_store.name + ".initialized").exists())),
                        finished_snapshots_configured=snapshot_pilot_store is not None,
                        history_snapshots_configured=history_snapshot_store is not None,
                        archived_metric_keys=_shell_metric_archive(self, entrypoint),
                            operator_path=sheet_operator_ui_path,
                            refresh_path=sheet_refresh_path,
                            job_path=sheet_job_path,
                            user_config_key=_current_web_user_config_key(self),
                            complaint_run_actor=_current_web_user_actor(self),
                            role=_current_web_user_role(self),
                            allowed_sections=_current_web_user_allowed_sections(self),
                            finance_explicit_sections=_current_web_user_explicit_sections(self),
                        ),
                    )
                    return
                embedded_section = WEB_AUTH_UNIFIED_TAB_SECTIONS.get(embedded_tab, "")
                if embedded_section and embedded_section not in _current_web_user_allowed_sections(self):
                    _write_auth_forbidden(self, parsed.path)
                    return
                _write_html_response(
                    self,
                    HTTPStatus.OK,
                    _render_sheet_vitrina_operator_ui(
                        daily_report_path=DEFAULT_SHEET_DAILY_REPORT_PATH,
                        stock_report_path=DEFAULT_SHEET_STOCK_REPORT_PATH,
                        plan_report_path=DEFAULT_SHEET_PLAN_REPORT_PATH,
                        wb_finance_report_path=DEFAULT_SHEET_WB_FINANCE_REPORT_PATH,
                        refresh_path=sheet_refresh_path,
                        load_path=sheet_load_path,
                        status_path=sheet_status_path,
                        job_path=sheet_job_path,
                        operator_context=entrypoint.build_sheet_operator_ui_context(),
                        user_config_key=_current_web_user_config_key(self),
                        embedded_tab=embedded_tab,
                    ),
                )
                return

            if parsed.path == DEFAULT_SKU_INVENTORY_BALANCE_PATH:
                try:
                    actor = _current_web_user_config_key(self)
                    payload = entrypoint.handle_sku_inventory_balance_request(user_key=actor)
                except SkuManagementError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except Exception:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "inventory balance read failed with a controlled server error"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SKU_INVENTORY_BALANCE_CALCULATIONS_PREFIX:
                try:
                    params = urllib_parse.parse_qs(parsed.query)
                    limit = int((params.get("limit") or [20])[0])
                    payload = entrypoint.handle_sku_inventory_balance_registry_request(limit=limit,user_key=_current_web_user_config_key(self))
                except (SkuManagementError, TypeError, ValueError) as exc:
                    status = HTTPStatus(exc.http_status) if isinstance(exc, SkuManagementError) else HTTPStatus.BAD_REQUEST
                    _write_json_response(self, status, {"error": str(exc)})
                    return
                except Exception:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "inventory balance registry read failed with a controlled server error"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path.startswith(DEFAULT_SKU_INVENTORY_BALANCE_OPERATIONS_PATH + "/"):
                operation_id = parsed.path[
                    len(DEFAULT_SKU_INVENTORY_BALANCE_OPERATIONS_PATH) + 1 :
                ].strip("/")
                try:
                    if not operation_id or "/" in operation_id:
                        raise SkuManagementError("invalid inventory balance operation path")
                    payload = entrypoint.handle_sku_inventory_balance_operation_request(
                        operation_id,
                        user_key=_current_web_user_config_key(self),
                    )
                except SkuManagementError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except Exception:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "operation status read failed with a controlled server error"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path.startswith(DEFAULT_SKU_INVENTORY_BALANCE_CALCULATIONS_PREFIX + "/"):
                suffix = parsed.path[len(DEFAULT_SKU_INVENTORY_BALANCE_CALCULATIONS_PREFIX) + 1 :].strip("/")
                try:
                    if suffix.endswith("/xlsx"):
                        calculation_id = suffix[:-len("/xlsx")].strip("/")
                        if not calculation_id or "/" in calculation_id:
                            raise SkuManagementError("invalid inventory balance workbook path")
                        workbook, filename = entrypoint.handle_sku_inventory_balance_workbook_request(
                            calculation_id
                        )
                        _write_binary_response(
                            self,
                            HTTPStatus.OK,
                            workbook,
                            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            filename=filename,
                            as_attachment=True,
                        )
                        return
                    if not suffix or "/" in suffix:
                        raise SkuManagementError("invalid inventory balance calculation path")
                    payload = entrypoint.handle_sku_inventory_balance_calculation_request(suffix)
                except SkuManagementError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except Exception:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "inventory balance calculation read failed with a controlled server error"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SKU_INVENTORY_BALANCE_APPLY_JOBS_PATH or parsed.path.startswith(DEFAULT_SKU_INVENTORY_BALANCE_APPLY_JOBS_PATH + "/"):
                job_id = parsed.path[len(DEFAULT_SKU_INVENTORY_BALANCE_APPLY_JOBS_PATH) + 1 :].strip("/")
                try:
                    request_id = ''
                    if parsed.path == DEFAULT_SKU_INVENTORY_BALANCE_APPLY_JOBS_PATH:
                        query = urllib_parse.parse_qs(parsed.query,keep_blank_values=True)
                        if set(query) != {'request_id'} or len(query['request_id']) != 1:
                            raise SkuManagementError('one exact Balance request_id is required')
                        request_id = query['request_id'][0]
                    elif not job_id or "/" in job_id or parsed.query:
                        raise SkuManagementError("invalid inventory balance apply-job path")
                    payload = entrypoint.handle_sku_inventory_balance_apply_job_request(job_id,actor=_current_web_user_config_key(self),operator_actor=_current_web_user_actor(self),request_id=request_id)
                except SkuManagementError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except Exception:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "inventory balance apply-job read failed with a controlled server error"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path.startswith(DEFAULT_SKU_MANAGEMENT_SKU_PREFIX + "/"):
                try:
                    actor = _current_web_user_config_key(self)
                    payload = entrypoint.handle_sku_management_detail_request(
                        _resolve_sku_management_nm_id(parsed.path),
                        user_key=actor,
                    )
                except SkuManagementError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "sku management read failed with a controlled server error"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path in {DEFAULT_SKU_MANAGEMENT_PATH, DEFAULT_SKU_MANAGEMENT_SETTINGS_PATH, DEFAULT_SKU_MANAGEMENT_HISTORY_PATH, DEFAULT_CHANGE_REGISTRY_PATH}:
                try:
                    actor = _current_web_user_config_key(self)
                    if parsed.path == DEFAULT_SKU_MANAGEMENT_PATH:
                        payload = entrypoint.handle_sku_management_table_request(user_key=actor)
                    elif parsed.path == DEFAULT_SKU_MANAGEMENT_SETTINGS_PATH:
                        payload = entrypoint.handle_sku_management_settings_request(user_key=actor)
                    elif parsed.path == DEFAULT_SKU_MANAGEMENT_HISTORY_PATH:
                        payload = entrypoint.handle_sku_management_history_request(_flatten_query_params(parsed.query))
                    else:
                        payload = entrypoint.handle_change_registry_request(_flatten_query_params(parsed.query))
                except SkuManagementError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "sku management read failed with a controlled server error"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_ADS_SKUS_PATH:
                try:
                    payload = entrypoint.handle_sheet_ads_skus_request(_flatten_query_params(parsed.query))
                except SheetVitrinaV1AdsError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina ads skus failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path.startswith(DEFAULT_SHEET_ADS_SKU_PREFIX + "/"):
                try:
                    nm_id = _resolve_sheet_ads_sku_nm_id(parsed.path)
                    payload = entrypoint.handle_sheet_ads_sku_request(
                        nm_id,
                        _flatten_query_params(parsed.query),
                    )
                except SheetVitrinaV1AdsError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina ads sku failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_PRICES_GOODS_PATH:
                try:
                    payload = entrypoint.handle_sheet_prices_goods_request(_flatten_query_params(parsed.query))
                except WbPricesManagementError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina prices goods failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_PRICES_SPP_TEST_STATUS_PATH:
                try:
                    raw = urllib_parse.parse_qs(parsed.query, keep_blank_values=True)
                    if "request_id" in raw and (set(raw) != {"request_id"} or len(raw["request_id"]) != 1):
                        raise WbSppTesterError("one_exact_spp_request_id_required", http_status=422)
                    payload = entrypoint.handle_sheet_prices_spp_test_status_request(_flatten_query_params(parsed.query), actor=_current_web_user_config_key(self), operator_actor=_current_web_user_actor(self))
                except WbSppTesterError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina prices SPP test status failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_WB_BUYER_SESSION_CHECK_PATH:
                try:
                    if urllib_parse.parse_qs(parsed.query).get("scope") == ["access"]:
                        if not _ensure_operator_role(self, parsed.path):
                            return
                        payload = entrypoint.handle_wb_buyer_access_check_request()
                    else:
                        payload = entrypoint.handle_wb_buyer_session_check_request()
                except Exception:
                    _write_json_response(
                        self,
                        HTTPStatus.OK,
                        {
                            "contract_name": "wb_buyer_session_status_v1",
                            "status": "probe_error",
                            "status_label": "Ошибка проверки",
                            "status_tone": "danger",
                            "valid": False,
                            "reason": "buyer_session_probe_failed",
                            "diagnostic_category": "application_failure",
                            "probe_attempts": 1,
                            "probe_retry_attempted": False,
                            "action": "Установить сессию",
                        },
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_WB_BUYER_RECOVERY_STATUS_PATH:
                try:
                    run_id = _resolve_single_query_param(parsed.query, "run_id")
                    with_probe = bool(_resolve_single_query_param(parsed.query, "probe")) and _resolve_query_bool_default_true(parsed.query, "probe")
                    payload = entrypoint.handle_wb_buyer_session_recovery_status_request(
                        launcher_download_path=DEFAULT_WB_BUYER_RECOVERY_LAUNCHER_PATH,
                        run_id=run_id or None,
                        with_probe=with_probe,
                    )
                except Exception:
                    _write_json_response(
                        self,
                        HTTPStatus.OK,
                        {
                            "contract_name": "wb_buyer_session_recovery_v1",
                            "status": "error",
                            "status_label": "Ошибка",
                            "status_tone": "danger",
                            "running": False,
                            "reason": "buyer_recovery_status_failed",
                            "session": {"status": "probe_error", "valid": False},
                        },
                    )
                    return
                current_run_id = str(payload.get("run_id") or "")
                viewer_available = bool(
                    current_run_id and payload.get("running")
                    and (not run_id or run_id == current_run_id)
                    and payload.get("reason") != "buyer_recovery_run_not_current"
                    and _buyer_viewer_run_matches(self, current_run_id)
                )
                payload = {**payload, "viewer_available": viewer_available}
                extra_headers = {"Set-Cookie": _buyer_viewer_run_cookie(self, current_run_id)} if viewer_available else {}
                _write_json_response(self, HTTPStatus.OK, payload, extra_headers=extra_headers)
                return

            if parsed.path == DEFAULT_WB_BUYER_VIEWER_AUTH_PATH:
                if _buyer_viewer_auth_allowed(self):
                    _write_json_response(self, HTTPStatus.OK, {"authorized": True}, extra_headers={"Cache-Control": "private, no-store"})
                else:
                    _write_json_response(self, HTTPStatus.FORBIDDEN, {"error": "viewer access denied"}, extra_headers={"Cache-Control": "private, no-store"})
                return

            if parsed.path == DEFAULT_WB_BUYER_RECOVERY_LAUNCHER_PATH:
                try:
                    status_payload = entrypoint.handle_wb_buyer_session_recovery_status_request(
                        launcher_download_path=DEFAULT_WB_BUYER_RECOVERY_LAUNCHER_PATH,
                        run_id=None,
                        with_probe=False,
                    )
                    if not bool(status_payload.get("can_download_launcher") or status_payload.get("launcher_ready")):
                        _write_json_response(
                            self,
                            HTTPStatus.CONFLICT,
                            {
                                "error": "buyer recovery launcher is not ready",
                                "status": status_payload.get("status"),
                                "reason": status_payload.get("reason"),
                            },
                        )
                        return
                    request_origin = _request_origin(self)
                    archive_bytes, filename = entrypoint.handle_wb_buyer_session_recovery_launcher_request(
                        public_status_url=f"{request_origin}{DEFAULT_WB_BUYER_RECOVERY_STATUS_PATH}",
                        public_operator_url=f"{request_origin}{sheet_operator_ui_path}",
                    )
                except RuntimeError:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": "buyer recovery launcher is not ready"})
                    return
                except Exception:
                    _write_json_response(self, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "buyer recovery launcher failed"})
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    archive_bytes,
                    content_type="application/zip",
                    filename=filename,
                    as_attachment=True,
                )
                return

            if parsed.path == DEFAULT_SHEET_PRICES_SPP_TEST_HISTORY_PATH:
                try:
                    payload = entrypoint.handle_sheet_prices_spp_test_history_request(_flatten_query_params(parsed.query), actor=_current_web_user_config_key(self), operator_actor=_current_web_user_actor(self))
                except WbSppTesterError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina prices SPP test history failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_PRICES_QUARANTINE_PATH:
                try:
                    payload = entrypoint.handle_sheet_prices_quarantine_request(_flatten_query_params(parsed.query))
                except WbPricesManagementError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina prices quarantine failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path.startswith(DEFAULT_SHEET_PRICES_UPLOAD_TASK_PATH + "/"):
                try:
                    upload_id = _resolve_sheet_prices_upload_id(parsed.path)
                    if parsed.path.endswith("/goods"):
                        payload = entrypoint.handle_sheet_prices_upload_task_goods_request(
                            upload_id,
                            _flatten_query_params(parsed.query),
                        )
                    else:
                        payload = entrypoint.handle_sheet_prices_upload_task_status_request(upload_id)
                except WbPricesManagementError as exc:
                    response_payload = {"error": str(exc)}
                    response_payload.update(exc.payload)
                    _write_json_response(self, HTTPStatus(exc.http_status), response_payload)
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina prices upload task read failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SELLER_PORTAL_SESSION_CHECK_PATH:
                try:
                    payload = entrypoint.handle_seller_portal_session_check_request(
                        launcher_download_path=DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
                    )
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"seller portal session check failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SELLER_PORTAL_RECOVERY_STATUS_PATH:
                try:
                    run_id = _resolve_single_query_param(parsed.query, "run_id")
                    with_probe = _resolve_query_bool_default_true(parsed.query, "probe")
                    payload = entrypoint.handle_seller_portal_recovery_status_request(
                        launcher_download_path=DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
                        run_id=run_id or None,
                        with_probe=with_probe,
                    )
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"seller portal recovery status failed: {exc}"},
                    )
                    return
                current_run_id = str(payload.get("run_id") or "")
                viewer_owned = bool(
                    current_run_id and payload.get("running")
                    and (not run_id or run_id == current_run_id)
                    and _seller_viewer_run_matches(self, current_run_id)
                )
                viewer_available = bool(
                    viewer_owned and payload.get("run_status") == "awaiting_login"
                )
                payload = {**payload, "viewer_owned": viewer_owned, "viewer_available": viewer_available}
                headers = {"Set-Cookie": _seller_viewer_run_cookie(self, current_run_id)} if viewer_available else {}
                _write_json_response(self, HTTPStatus.OK, payload, extra_headers=headers)
                return

            if parsed.path == DEFAULT_SELLER_PORTAL_VIEWER_AUTH_PATH:
                if _seller_viewer_auth_allowed(self):
                    _write_json_response(self, HTTPStatus.OK, {"authorized": True}, extra_headers={"Cache-Control": "private, no-store"})
                else:
                    _write_json_response(self, HTTPStatus.FORBIDDEN, {"error": "viewer access denied"}, extra_headers={"Cache-Control": "private, no-store"})
                return

            if parsed.path == DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH:
                try:
                    status_payload = entrypoint.handle_seller_portal_recovery_status_request(
                        launcher_download_path=DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
                        run_id=None,
                    )
                    if not bool(status_payload.get("can_download_launcher") or status_payload.get("launcher_ready")):
                        _write_json_response(
                            self,
                            HTTPStatus.CONFLICT,
                            _seller_recovery_launcher_unavailable_payload(status_payload),
                        )
                        return
                    request_origin = _request_origin(self)
                    archive_bytes, filename = entrypoint.handle_seller_portal_recovery_launcher_request(
                        public_status_url=f"{request_origin}{DEFAULT_SELLER_PORTAL_RECOVERY_STATUS_PATH}",
                        public_operator_url=f"{request_origin}{sheet_operator_ui_path}",
                    )
                except RuntimeError as exc:
                    status_payload = entrypoint.handle_seller_portal_recovery_status_request(
                        launcher_download_path=DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
                        run_id=None,
                    )
                    _write_json_response(
                        self,
                        HTTPStatus.CONFLICT,
                        _seller_recovery_launcher_unavailable_payload(status_payload, error=str(exc)),
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"seller portal recovery launcher failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    archive_bytes,
                    content_type="application/zip",
                    filename=filename,
                    as_attachment=True,
                )
                return

            if parsed.path == DEFAULT_VITRINA_DAY_INDICATOR_PATH:
                from packages.application.vitrina_day_indicator import read_indicator
                payload = read_indicator(entrypoint.runtime.runtime_dir)
                _write_json_response(self, HTTPStatus.OK if any(payload.values()) else HTTPStatus.SERVICE_UNAVAILABLE,
                                     payload, extra_headers={"Cache-Control": "private, no-store"})
                return
            if parsed.path == DEFAULT_SHEET_WEB_VITRINA_HEALTH_PATH:
                try:
                    payload = entrypoint.handle_sheet_web_vitrina_health_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina health read failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if (
                parsed.path
                == DEFAULT_SHEET_WEB_VITRINA_BUSINESS_PROJECTION_STATUS_PATH
            ):
                try:
                    payload = (
                        entrypoint
                        .handle_sheet_web_vitrina_business_projection_status_request()
                    )
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {
                            "error": (
                                "warehouse business projection status failed: "
                                f"{exc}"
                            )
                        },
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_WEB_VITRINA_READ_PATH:
                if "history_snapshot" in urllib_parse.parse_qs(parsed.query, keep_blank_values=True):
                    _handle_web_vitrina_history_snapshot_request(self, parsed.query, history_snapshot_store)
                    return
                if "snapshot_pilot" in urllib_parse.parse_qs(parsed.query, keep_blank_values=True):
                    _handle_web_vitrina_snapshot_pilot_request(self, parsed.query, snapshot_pilot_store,
                                                               advertise_window_v3=advertise_window_v3)
                    return
                if history_snapshot_store is not None:
                    _write_json_response(self, HTTPStatus.CONFLICT,
                                         {"error": "history_snapshot_required"},
                                         extra_headers={"Cache-Control": "private, no-store"})
                    return
                if "window_format" in urllib_parse.parse_qs(parsed.query, keep_blank_values=True):
                    _handle_web_vitrina_window_v3_request(
                        self, parsed.query, entrypoint, request_started_perf=request_started_perf,
                    )
                    return
                try:
                    surface = _resolve_sheet_web_vitrina_surface_from_query(parsed.query)
                    include_source_status = _resolve_optional_query_bool(parsed.query, "include_source_status")
                    include_table_data = _resolve_optional_query_bool(parsed.query, "include_table_data")
                    table_format = _resolve_single_query_param(parsed.query, "table_format") or "legacy"
                    shell_format = _resolve_single_query_param(parsed.query, "shell_format") or "legacy"
                    if table_format not in {"legacy", "indexed_cells_v2"}:
                        raise ValueError("unsupported table_format; use indexed_cells_v2 or omit it")
                    if shell_format not in {"legacy", "metadata_v2"}:
                        raise ValueError("unsupported shell_format; use metadata_v2 or omit it")
                    if table_format != "legacy" and not include_table_data:
                        raise ValueError("table_format requires include_table_data=1")
                    if shell_format != "legacy" and include_table_data:
                        raise ValueError("shell_format is only valid for a deferred shell")
                    probe_shape = _resolve_optional_query_bool(parsed.query, "probe_shape")
                    as_of_date = _resolve_web_vitrina_as_of_date_from_query(
                        parsed.query,
                        surface=surface,
                        include_source_status=include_source_status,
                    )
                    date_from, date_to = _resolve_web_vitrina_period_window_from_query(parsed.query)
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return

                if surface == DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE:
                    build_started_perf = time.perf_counter()
                    try:
                        # This initial calendar/catalog read must not migrate the
                        # cycle DB when an operator opens their personal view.
                        context = (window_read_context(entrypoint.runtime.db_path, store_registry=entrypoint.runtime.store_registry)
                                   if shell_format == "metadata_v2" and not include_source_status
                                   else nullcontext())
                        with context:
                            payload = entrypoint.handle_sheet_web_vitrina_page_composition_request(
                                page_route=DEFAULT_SHEET_WEB_VITRINA_UI_PATH,
                                read_route=DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
                                operator_route=sheet_operator_ui_path,
                                job_path=sheet_job_path,
                                as_of_date=as_of_date,
                                date_from=date_from,
                                date_to=date_to,
                                include_source_status=include_source_status,
                                include_table_data=include_table_data,
                                table_format=table_format,
                                shell_format=shell_format,
                            )
                        if shell_format == "metadata_v2" and not include_table_data:
                            payload.setdefault("meta", {})["window_v3_available"] = bool(advertise_window_v3)
                    except Exception as exc:  # pragma: no cover - last-resort public JSON guard
                        _write_web_vitrina_page_composition_response(
                            self,
                            HTTPStatus.INTERNAL_SERVER_ERROR,
                            {
                                "error": f"sheet_vitrina_v1 page composition failed: {exc}",
                                "surface": DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE,
                            },
                            request_started_perf=request_started_perf,
                            build_ms=(time.perf_counter() - build_started_perf) * 1000,
                            probe_shape=bool(probe_shape),
                        )
                        return
                    _write_web_vitrina_page_composition_response(
                        self,
                        HTTPStatus.OK,
                        payload,
                        request_started_perf=request_started_perf,
                        build_ms=(time.perf_counter() - build_started_perf) * 1000,
                        probe_shape=bool(probe_shape),
                    )
                    return
                try:
                    payload = entrypoint.handle_sheet_web_vitrina_request(
                        page_route=DEFAULT_SHEET_WEB_VITRINA_UI_PATH,
                        read_route=DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
                        as_of_date=as_of_date,
                        date_from=date_from,
                        date_to=date_to,
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina web-vitrina runtime failed: {exc}"},
                    )
                    return

                _write_json_response(
                    self,
                    HTTPStatus.OK,
                    payload,
                )
                return

            if parsed.path == DEFAULT_SHEET_RESEARCH_SKU_GROUP_COMPARISON_OPTIONS_PATH:
                try:
                    payload = entrypoint.handle_sheet_research_sku_group_comparison_options_request(
                        page_route=DEFAULT_SHEET_WEB_VITRINA_UI_PATH,
                        read_route=DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina research options failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_AI_PROMPT_PATH:
                try:
                    payload = entrypoint.handle_sheet_feedbacks_ai_prompt_get_request()
                except SheetVitrinaV1FeedbacksAiError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina feedbacks AI prompt runtime failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SYNC_STATUS_JOB_PATH:
                try:
                    run_id = _resolve_single_query_param(parsed.query, "run_id")
                    if not run_id:
                        raise ValueError("run_id query parameter is required")
                    payload = entrypoint.handle_sheet_feedbacks_complaints_sync_status_job_request(run_id)
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except SheetVitrinaV1FeedbacksComplaintsError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina feedbacks complaints status sync job failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, _with_complaints_sync_job_urls(payload))
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SUBMIT_JOB_PATH:
                try:
                    run_id = _resolve_single_query_param(parsed.query, "run_id")
                    if not run_id:
                        raise ValueError("run_id query parameter is required")
                    payload = entrypoint.handle_sheet_feedbacks_complaints_submit_job_request(run_id,actor=_current_web_user_actor(self))
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except SheetVitrinaV1FeedbacksComplaintsError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina feedbacks complaints submit job failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, _with_complaints_submit_job_urls(payload))
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_PATH:
                try:
                    payload = entrypoint.handle_sheet_feedbacks_complaints_request()
                except SheetVitrinaV1FeedbacksComplaintsError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina feedbacks complaints runtime failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_SCHEDULES_PATH:
                try:
                    payload = entrypoint.handle_sheet_feedbacks_auto_complaints_schedules_request()
                except SheetVitrinaV1FeedbacksAutoComplaintsError as exc:
                    _write_json_response(self, HTTPStatus(exc.http_status), _auto_complaints_error_payload(exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(self, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"sheet vitrina feedbacks automation schedules runtime failed: {exc}"})
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_WEB_VITRINA_AUTO_SCHEDULES_PATH:
                try:
                    payload = entrypoint.handle_sheet_web_vitrina_auto_schedules_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina auto schedule runtime failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path in {METRIC_DIRECTORY_PATH, NOTIFICATION_PREFS_PATH}:
                _handle_directory_preferences(self, parsed, entrypoint, history_snapshot_store)
                return

            if parsed.path == DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH:
                try:
                    payload = entrypoint.handle_sheet_web_vitrina_user_config_request(
                        user_key=_current_web_user_config_key(self),
                    )
                    from packages.application.metric_directory import archived_keys
                    payload["archived_metric_keys"] = archived_keys(entrypoint.runtime)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina user config runtime failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUNS_PATH:
                try:
                    payload = entrypoint.handle_sheet_feedbacks_auto_complaints_runs_request()
                except SheetVitrinaV1FeedbacksAutoComplaintsError as exc:
                    _write_json_response(self, HTTPStatus(exc.http_status), _auto_complaints_error_payload(exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(self, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"sheet vitrina feedbacks automation runs runtime failed: {exc}"})
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUN_PATH:
                try:
                    params=urllib_parse.parse_qs(parsed.query,keep_blank_values=True)
                    if 'operation_id' in params:
                        if set(params)!={'operation_id'} or len(params['operation_id'])!=1:raise ValueError('one_exact_complaint_run_required')
                        payload=entrypoint.handle_operator_complaint_run_read(params['operation_id'][0],actor=_current_web_user_actor(self))
                    else:
                        run_id = _resolve_single_query_param(parsed.query, "run_id")
                        if not run_id:raise ValueError("run_id query parameter is required")
                        payload = entrypoint.handle_sheet_feedbacks_auto_complaints_run_request(run_id)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except SheetVitrinaV1FeedbacksAutoComplaintsError as exc:
                    _write_json_response(self, HTTPStatus(exc.http_status), _auto_complaints_error_payload(exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(self, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"sheet vitrina feedbacks automation run runtime failed: {exc}"})
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_FEEDBACKS_PATH:
                try:
                    feedbacks_query = _resolve_feedbacks_query(parsed.query)
                    payload = entrypoint.handle_sheet_feedbacks_request(**feedbacks_query)
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except SheetVitrinaV1FeedbacksError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina feedbacks runtime failed: {exc}"},
                    )
                    return

                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_DAILY_REPORT_PATH:
                try:
                    payload = entrypoint.handle_sheet_daily_report_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina daily report runtime failed: {exc}"},
                    )
                    return

                _write_json_response(
                    self,
                    HTTPStatus.OK,
                    payload,
                )
                return

            if parsed.path == DEFAULT_SHEET_WB_FINANCE_REPORT_PATH:
                try:
                    from packages.application.report_read_sources import isolated_financial_read
                    with isolated_financial_read(self):
                        payload = entrypoint.handle_wb_finance_weekly_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"WB Finance weekly report runtime failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return
            if parsed.path == DEFAULT_SHEET_WB_FINANCE_DAILY_PATH:
                try:
                    from packages.application.report_read_sources import isolated_financial_read
                    with isolated_financial_read(self):
                        payload = entrypoint.handle_wb_finance_daily_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self, HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"WB Finance daily report runtime failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_PARTNER_REPORT_OPTIONS_PATH:
                try:
                    from packages.application.report_read_sources import isolated_financial_read
                    with isolated_financial_read(self):
                        payload = entrypoint.handle_partner_report_options_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"partner report options failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_STOCK_REPORT_PATH:
                try:
                    payload = entrypoint.handle_sheet_stock_report_request(
                        as_of_date=_resolve_as_of_date_from_query(parsed.query) or None,
                        sales_avg_period_days=_resolve_sales_avg_period_days_from_query(parsed.query),
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina stock report runtime failed: {exc}"},
                    )
                    return

                _write_json_response(
                    self,
                    HTTPStatus.OK,
                    payload,
                )
                return

            if parsed.path == DEFAULT_SHEET_PLAN_REPORT_PATH:
                try:
                    payload = entrypoint.handle_sheet_plan_report_request(
                        period=_resolve_required_query_value(parsed.query, "period"),
                        plan_drr_pct=_resolve_required_query_float(parsed.query, "plan_drr_pct"),
                        h1_buyout_plan_rub=_resolve_optional_query_float(parsed.query, "h1_buyout_plan_rub"),
                        h2_buyout_plan_rub=_resolve_optional_query_float(parsed.query, "h2_buyout_plan_rub"),
                        q1_buyout_plan_rub=_resolve_optional_query_float(parsed.query, "q1_buyout_plan_rub"),
                        q2_buyout_plan_rub=_resolve_optional_query_float(parsed.query, "q2_buyout_plan_rub"),
                        q3_buyout_plan_rub=_resolve_optional_query_float(parsed.query, "q3_buyout_plan_rub"),
                        q4_buyout_plan_rub=_resolve_optional_query_float(parsed.query, "q4_buyout_plan_rub"),
                        as_of_date=_resolve_as_of_date_from_query(parsed.query) or None,
                        use_contract_start_date=_resolve_optional_query_bool(parsed.query, "use_contract_start_date"),
                        contract_start_date=_resolve_single_query_param(parsed.query, "contract_start_date") or None,
                        annual_plan_evenly_distributed=_resolve_optional_query_bool(
                            parsed.query, "annual_plan_evenly_distributed"
                        ),
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.BAD_REQUEST,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina plan report runtime failed: {exc}"},
                    )
                    return

                _write_json_response(
                    self,
                    HTTPStatus.OK,
                    payload,
                )
                return

            if parsed.path == DEFAULT_SHEET_PLAN_REPORT_BASELINE_STATUS_PATH:
                try:
                    payload = entrypoint.handle_sheet_plan_report_baseline_status_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina plan report baseline status failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SHEET_PLAN_REPORT_BASELINE_TEMPLATE_PATH:
                try:
                    workbook_bytes, filename = entrypoint.handle_sheet_plan_report_baseline_template_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina plan report baseline template failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    workbook_bytes,
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    filename=filename,
                    as_attachment=True,
                )
                return

            parts = _supplier_financial_path_parts(parsed.path)
            if len(parts) == 3 and parts[1] == "invoice-correction" and parts[2] in {"model", "status", "file"}:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                from packages.application import supplier_invoice_correction_service as corrections
                from apps.production_apply_contract import AdapterError
                try:
                    if parts[2] == "file":
                        params = urllib_parse.parse_qs(parsed.query)
                        content, name = corrections.version_file(entrypoint.runtime, parts[0], (params.get("operation_id") or [""])[0],
                                                                 (params.get("edition") or [""])[0])
                        _write_binary_response(self, HTTPStatus.OK, content,
                            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            filename=name, as_attachment=True)
                        return
                    if parts[2] == "model":
                        result = corrections.correction_model(entrypoint.runtime, parts[0])
                    else:
                        token = str(urllib_parse.parse_qs(parsed.query).get("operation_id", [""])[0])
                        result = corrections.status(entrypoint.runtime, parts[0], token)
                except (ValueError, AdapterError) as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if _is_supplier_factual_dates_action_path(parsed.path, "status"):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_supplier_factual_dates_status_request(
                        _resolve_supplier_factual_dates_shipment_id(parsed.path),
                        urllib_parse.parse_qs(parsed.query).get("request_id", [""])[0],
                        request_scope=_current_web_user_config_key(self))
                except Exception:
                    _write_json_response(self, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "factual request read failed"})
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SUPPLIER_SHIPMENTS_PATH:
                try:
                    request_id = urllib_parse.parse_qs(parsed.query).get("request_id", [""])[0]
                    operation_id = urllib_parse.parse_qs(parsed.query).get("operation_id", [""])[0]
                    if operation_id:
                        if operation_id.startswith(("ssfc_job_", "supplier_financial_")) and not _ensure_supply_operator_role(self, parsed.path):
                            return
                        payload = entrypoint.handle_supplier_operator_operation_read(operation_id,
                            request_scope=_current_web_user_config_key(self), supplier_safe=_current_web_user_is_supplier(self))
                    elif request_id:
                        payload = entrypoint.handle_supplier_operator_request_read(request_id,
                            request_scope=_current_web_user_config_key(self), supplier_safe=_current_web_user_is_supplier(self))
                    else:
                        payload = entrypoint.handle_supplier_shipments_list_request(
                            supplier_safe=_current_web_user_is_supplier(self),
                        )
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {
                            "error": (
                                "supplier shipments list failed"
                                if _current_web_user_is_supplier(self)
                                else f"supplier shipments list failed: {exc}"
                            )
                        },
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SUPPLIER_SHIPMENT_REGISTRY_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_supplier_shipment_registry_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier shipment registry failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_CNY_DISTRIBUTIONS_PATH or parsed.path.startswith(DEFAULT_CNY_DISTRIBUTIONS_PATH + "/"):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    from packages.application.supplier_payment_distribution import PaymentDistributions
                    distributions = PaymentDistributions(entrypoint.cny_ledger_block)
                    suffix = parsed.path[len(DEFAULT_CNY_DISTRIBUTIONS_PATH):].strip("/")
                    if suffix.endswith("/file"):
                        data, name, mime = distributions.read(suffix[:-5], file=True)
                        _write_binary_response(self, HTTPStatus.OK, data, content_type=mime, filename=name)
                    else:
                        _write_json_response(self, HTTPStatus.OK, distributions.read(suffix))
                except (ValueError, OSError) as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return

            if parsed.path == DEFAULT_CNY_ACCOUNT_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    request_id = urllib_parse.parse_qs(parsed.query).get('request_id', [''])[0]
                    payload = (entrypoint.handle_cny_operator_request_read(request_id, request_scope=_current_web_user_config_key(self))
                        if request_id else entrypoint.handle_cny_account_status_request())
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"CNY account status failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_CNY_ACCOUNT_CONVERSIONS_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_cny_account_conversions_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"CNY account conversions failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_CNY_ACCOUNT_LEDGER_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_cny_account_ledger_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"CNY account ledger failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_cny_account_document_file_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    document_id = _resolve_cny_account_document_id(parsed.path)
                    file_bytes, filename, content_type = entrypoint.handle_cny_account_document_file_request(document_id)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"CNY account document download failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    file_bytes,
                    content_type=content_type,
                    filename=filename,
                    as_attachment=True,
                )
                return

            if parsed.path == DEFAULT_WB_SUPPLIES_PATH:
                try:
                    payload = entrypoint.handle_wb_supplies_list_request(_flatten_query_params(parsed.query))
                except WbSuppliesBlockError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc), "contract_name": "sheet_vitrina_v1_wb_supplies"},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"WB supplies list failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_WB_SUPPLIES_SYNC_STATUS_PATH:
                try:
                    payload = entrypoint.handle_wb_supplies_sync_status_request(_flatten_query_params(parsed.query))
                except WbSuppliesBlockError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc), "contract_name": "sheet_vitrina_v1_wb_supplies"},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"WB supplies sync status failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_WB_SUPPLIES_TRANSIT_COST_STATUS_PATH:
                try:
                    payload = entrypoint.handle_wb_supplies_transit_cost_status_request(_flatten_query_params(parsed.query))
                except WbSuppliesBlockError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc), "contract_name": "sheet_vitrina_v1_wb_supplies"},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"WB transit cost enrichment status failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_OUR_WB_COST_STATUS_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_our_wb_cost_status_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"our WB cost status failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_OWN_PRODUCT_CAPITAL_STATUS_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_own_product_capital_status_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"own product capital status failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_WB_SUPPLIES_OVERLAY_OPTIONS_PATH:
                try:
                    payload = entrypoint.handle_wb_supplies_overlay_options_request()
                except WbSuppliesBlockError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc), "contract_name": "sheet_vitrina_v1_wb_supplies"},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"WB supplies overlay options failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_WB_WAREHOUSE_EXCLUSION_OPTIONS_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_wb_warehouse_exclusion_options_request(
                        user_key=_current_web_user_config_key(self)
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"WB warehouse exclusion options failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_WB_WAREHOUSE_EXCLUSION_SETTINGS_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                payload = entrypoint.handle_wb_warehouse_exclusion_settings_request(
                    user_key=_current_web_user_config_key(self)
                )
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_FULFILLMENT_SERVICES_TEMPLATE_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    workbook_bytes, filename, content_type = entrypoint.handle_fulfillment_services_template_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"Fulfillment template failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    workbook_bytes,
                    content_type=content_type,
                    filename=filename,
                    as_attachment=True,
                )
                return

            if parsed.path == DEFAULT_FULFILLMENT_SERVICES_UPLOADS_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_fulfillment_services_uploads_request(
                        request_id=_resolve_single_query_param(parsed.query, "request_id") or "",
                        request_scope=_current_web_user_config_key(self))
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"Fulfillment uploads list failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_WAREHOUSES_SYNC_STATUS_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    run_id = _resolve_single_query_param(parsed.query, "run_id")
                    payload = entrypoint.handle_warehouse_manual_sync_status_request(
                        run_id or None,
                        request_key=_resolve_single_query_param(parsed.query, "request_key") or "",
                        request_scope=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.NOT_FOUND,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"warehouse sync status failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_WAREHOUSES_RECOVERY_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_warehouse_recovery_status_request()
                except RecoveryStatusChanged as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"warehouse recovery status failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path in {upload_path, cost_price_upload_path}:
                from packages.application.operator_compat_uploads import read_version
                domain = 'registry_bundle_upload' if parsed.path == upload_path else 'cost_price_upload'
                key = 'bundle_version' if domain == 'registry_bundle_upload' else 'dataset_version'
                params = urllib_parse.parse_qs(parsed.query)
                try:
                    if set(params) != {key} or len(params[key]) != 1:
                        raise ValueError('one_exact_source_version_required')
                    operation = read_version(entrypoint.runtime.db_path, domain, params[key][0])
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {'error': str(exc)})
                    return
                if operation is None:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {'code': 'compatibility_upload_not_tracked',
                        'reason_ru': 'Нет квитанции этой версии. Это не доказывает отсутствие сохранённых данных.'})
                    return
                _write_json_response(self, HTTPStatus.OK, {'contract_name': 'operator_operations_v1', 'operation': operation})
                return

            if parsed.path == "/sheet-vitrina-v1/operations":
                html = UI_SYSTEM_CSS_PATH.with_name("sheet_vitrina_v1_operator_journal.html").read_text(encoding="utf-8")
                _write_html_response(self, HTTPStatus.OK, _inject_sheet_vitrina_ui_system(html))
                return

            if parsed.path == "/v1/sheet-vitrina-v1/operations" or parsed.path.startswith("/v1/sheet-vitrina-v1/operations/"):
                import sqlite3
                from packages.application.operator_journal_sources import HistoryUnavailable
                try:
                    from packages.application.operator_operations import journal, read_acceptance
                    from packages.application.operator_feedback_operations import FeedbackSurface
                    auth_config = _web_auth_config()
                    if auth_config["enabled"]:
                        allowed_domains = _operator_domains_for_user(_authenticated_web_user(self, auth_config) or {})
                    else:
                        from packages.application.operator_operations import DOMAIN_LABELS
                        allowed_domains = frozenset(DOMAIN_LABELS) - {'keyword_cleaner','buyer_support','cleaner_operations'}
                    actor = _current_web_user_actor(self)
                    user_key = _current_web_user_config_key(self)
                    unavailable_scopes = set()

                    def scope_for(domains, factory, **options):
                        domains = allowed_domains.intersection(domains)
                        if not domains:
                            return None
                        try:
                            return factory(entrypoint, actor=actor, **options)
                        except (ValueError, OSError, sqlite3.Error, AttributeError):
                            # Each authorized source validates its own binding.
                            # Preserve the other receipts when a module is offline.
                            unavailable_scopes.update(domains)
                            return None

                    feedback_scope = scope_for({'feedback_reply','buyer_support','feedback_complaint'}, FeedbackSurface.from_entrypoint)
                    from packages.application.operator_cleaner_operations import CleanerScope
                    cleaner_scope = scope_for({'cleaner_operations'}, CleanerScope.from_entrypoint)
                    from packages.application.operator_business_settings import SettingsScope,NATIVE_PATHS
                    from packages.application.wb_incident_policy import canonical_seller_id
                    settings_user=_authenticated_web_user(self,auth_config) or {}
                    settings_configs=frozenset(key for key,path in NATIVE_PATHS.items()
                        if not auth_config['enabled'] or _user_can_access_path(settings_user,path))
                    settings_scope=SettingsScope(actor, user_key, canonical_seller_id(), settings_configs)
                    from packages.application.operator_autoanswers_settings import SettingsSurface
                    from packages.application.operator_feedback_analysis_settings import PromptScope
                    from packages.application.operator_feedback_complaint_schedules import ScheduleScope
                    from packages.application.operator_complaint_runs import RunScope
                    from packages.application.operator_balance_jobs import BalanceScope
                    from packages.application.operator_spp_jobs import SppScope
                    ai_settings_scope = scope_for({'autoanswers_settings'}, SettingsSurface.from_entrypoint)
                    analysis_settings_scope = scope_for({'feedback_analysis_settings'}, PromptScope.from_entrypoint)
                    complaint_schedules_scope = scope_for({'feedback_complaint_schedules'}, ScheduleScope.from_entrypoint)
                    complaint_runs_scope = scope_for({'feedback_complaint_run'}, RunScope.from_entrypoint)
                    balance_scope = scope_for({'inventory_balance_jobs'}, BalanceScope.from_entrypoint, native_actor=user_key)
                    spp_scope = scope_for({'spp_test_jobs'}, SppScope.from_entrypoint, native_actor=user_key)
                    prefix = "/v1/sheet-vitrina-v1/operations"
                    if parsed.path == prefix+'/feedback':
                        from packages.application.operator_feedback_operations import read_native
                        raw=urllib_parse.parse_qs(parsed.query,keep_blank_values=True)
                        if set(raw)!={'domain','native_id'} or any(len(values)!=1 for values in raw.values()):raise ValueError('one_exact_feedback_identity_required')
                        params={key:values[0] for key,values in raw.items()}
                        if params['domain'] in unavailable_scopes:
                            raise HistoryUnavailable({params['domain']})
                        acceptance=read_native(entrypoint.runtime.db_path,domain=params['domain'],native_id=params['native_id'],
                            allowed_domains=allowed_domains,scope=feedback_scope)
                        if acceptance is None:
                            _write_json_response(self,HTTPStatus.NOT_FOUND,{'code':'operation_not_found'})
                            return
                        payload={'contract_name':'operator_operations_v1','status':'ready','operation':acceptance}
                    elif parsed.path == prefix+'/external':
                        from packages.application.operator_external_operations import read_native
                        raw=urllib_parse.parse_qs(parsed.query,keep_blank_values=True)
                        if set(raw)!={'domain','native_id'} or any(len(values)!=1 for values in raw.values()):raise ValueError('one_exact_external_identity_required')
                        params={key:values[0] for key,values in raw.items()}
                        acceptance=read_native(entrypoint.runtime.db_path,domain=params['domain'],native_id=params['native_id'],
                            allowed_domains=allowed_domains,scope=entrypoint.change_registry_read_surface)
                        if acceptance is None:
                            _write_json_response(self,HTTPStatus.NOT_FOUND,{'code':'operation_not_found'})
                            return
                        payload={'contract_name':'operator_operations_v1','status':'ready','operation':acceptance}
                    elif parsed.path == prefix:
                        params = {key: values[-1] for key, values in urllib_parse.parse_qs(parsed.query).items()}
                        payload = journal(entrypoint.runtime.db_path, page=int(params.get("page") or 1), limit=int(params.get("limit") or 25),
                            allowed_domains=allowed_domains, domain=params.get('domain') or 'all', search=params.get('search') or '',
                            unavailable_scopes=unavailable_scopes, request_scope=user_key, supplier_safe=_current_web_user_is_supplier(self), runtime_dir=entrypoint.runtime.runtime_dir, actor=actor, external_scope=entrypoint.change_registry_read_surface, feedback_scope=feedback_scope, settings_scope=settings_scope, ai_settings_scope=ai_settings_scope, analysis_settings_scope=analysis_settings_scope, complaint_schedules_scope=complaint_schedules_scope, complaint_runs_scope=complaint_runs_scope, cleaner_scope=cleaner_scope, balance_scope=balance_scope, spp_scope=spp_scope)
                    else:
                        identity = urllib_parse.unquote(parsed.path[len(prefix) + 1:])
                        acceptance = read_acceptance(entrypoint.runtime.db_path, identity, allowed_domains=allowed_domains,
                            domain=urllib_parse.parse_qs(parsed.query).get('domain', [''])[0],
                            unavailable_scopes=unavailable_scopes, request_scope=user_key, supplier_safe=_current_web_user_is_supplier(self), runtime_dir=entrypoint.runtime.runtime_dir, actor=actor, external_scope=entrypoint.change_registry_read_surface, feedback_scope=feedback_scope, settings_scope=settings_scope, ai_settings_scope=ai_settings_scope, analysis_settings_scope=analysis_settings_scope, complaint_schedules_scope=complaint_schedules_scope, complaint_runs_scope=complaint_runs_scope, cleaner_scope=cleaner_scope, balance_scope=balance_scope, spp_scope=spp_scope)
                        if acceptance is None:
                            _write_json_response(self, HTTPStatus.NOT_FOUND, {"code": "operation_not_found"})
                            return
                        payload = {"contract_name": "operator_operations_v1", "status": "ready", "operation": acceptance}
                except (HistoryUnavailable, sqlite3.Error, OSError):
                    _write_json_response(self, HTTPStatus.SERVICE_UNAVAILABLE, {"code": "operation_history_unavailable"})
                    return
                except (ValueError, TypeError) as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"code": "operation_journal_invalid", "error": str(exc)})
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_FF_POOL_PATH or parsed.path.startswith(DEFAULT_FF_POOL_PREFIX):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    result = _handle_ff_pool_get(
                        entrypoint=entrypoint,
                        path=parsed.path,
                        query=parsed.query,
                        request_scope=_current_web_user_config_key(self),
                    )
                except (
                    FfPoolSurfaceError,
                    FfWbSupplyOriginError,
                    WbFbsOrdersError,
                    WbFbsWarehouseRegistryError,
                ) as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc), "code": exc.code, "details": exc.details},
                    )
                    return
                except (TypeError, ValueError) as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc), "code": "ff_pool_request_invalid"},
                    )
                    return
                if isinstance(result, tuple):
                    data, filename, content_type = result
                    _write_binary_response(
                        self,
                        HTTPStatus.OK,
                        data,
                        content_type=content_type,
                        filename=filename,
                        as_attachment=True,
                    )
                    return
                if parsed.path.rstrip("/") == DEFAULT_FBO_NOTIFICATIONS_PATH:
                    _write_json_response(self, HTTPStatus.OK, result, extra_headers={"Cache-Control": "private, no-store"})
                else:
                    _write_etag_json_response(self, HTTPStatus.OK, result)
                return

            if parsed.path == DEFAULT_STOCK_MONITOR_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    query = _flatten_query_params(parsed.query)
                    if set(query) - {"period_days", "horizon_days", "date_offset", "view_days"}:
                        raise ValueError("Неизвестные параметры мониторинга.")
                    payload = entrypoint.handle_stock_monitor_request(
                        period_days=int(query.get("period_days", 14)),
                        horizon_days=int(query.get("horizon_days", 60)),
                        date_offset=int(query.get("date_offset", 0)),
                        view_days=int(query.get("view_days", 90)),
                    )
                except (TypeError, ValueError) as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                _write_json_response(self, HTTPStatus.OK, payload, extra_headers={"Cache-Control": "private, no-store"})
                return

            if parsed.path == DEFAULT_WAREHOUSES_PATH or parsed.path.startswith(DEFAULT_WAREHOUSES_PREFIX):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    if parsed.path == DEFAULT_WAREHOUSES_PATH:
                        payload = entrypoint.handle_warehouses_overview_request()
                    elif parsed.path == DEFAULT_INVENTORY_PLANNING_PATH:
                        payload = entrypoint.handle_inventory_planning_request()
                    else:
                        relative = urllib_parse.unquote(
                            parsed.path[len(DEFAULT_WAREHOUSES_PREFIX) :]
                        ).strip("/")
                        parts = [item for item in relative.split("/") if item]
                        if not parts:
                            raise WarehouseOpeningSnapshotError("invalid warehouse path")
                        warehouse_key = parts[0]
                        if len(parts) == 1:
                            payload = entrypoint.handle_warehouse_detail_request(warehouse_key)
                        elif parts == ["ff", "inventory", "template.xlsx"]:
                            query = _flatten_query_params(parsed.query)
                            workbook_bytes, filename, content_type = (
                                entrypoint.handle_ff_inventory_template_request(
                                    business_date=str(
                                        query.get("business_date")
                                        or current_business_date_iso()
                                    )
                                )
                            )
                            _write_binary_response(
                                self,
                                HTTPStatus.OK,
                                workbook_bytes,
                                content_type=content_type,
                                filename=filename,
                                as_attachment=True,
                            )
                            return
                        elif parts == ["ff", "inventory", "status"]:
                            query = _flatten_query_params(parsed.query)
                            payload = entrypoint.handle_ff_inventory_status_request(
                                preview_id=str(query.get("preview_id") or ""),
                                request_id=str(query.get("request_id") or ""),
                                source_sha256=str(query.get("source_sha256") or ""),
                                business_date=str(query.get("business_date") or ""),
                            )
                        elif parts == ["ff", "overhead", "status"]:
                            query = _flatten_query_params(parsed.query)
                            payload = entrypoint.handle_ff_overhead_status_request(
                                preview_id=str(query.get("preview_id") or ""),
                                request_id=str(query.get("request_id") or ""),
                                document_id=str(query.get("document_id") or ""),
                            )
                        elif len(parts) == 2 and parts[1] == "documents":
                            query = _flatten_query_params(parsed.query)
                            payload = entrypoint.handle_warehouse_documents_request(
                                warehouse_key,
                                page=int(query.get("page") or 1),
                                limit=int(query.get("limit") or 25),
                                effect=str(query.get("effect") or "all"),
                                reason=str(query.get("reason") or "all"),
                                business_date_from=str(query.get("business_date_from") or ""),
                                business_date_to=str(query.get("business_date_to") or ""),
                                search=str(query.get("search") or ""),
                                include_technical=str(query.get("include_technical") or "").lower()
                                in {"1", "true", "yes", "on"},
                            )
                        elif len(parts) == 3 and parts[1] == "documents":
                            payload = entrypoint.handle_warehouse_document_detail_request(
                                warehouse_key,
                                parts[2],
                            )
                        elif len(parts) == 4 and parts[1] == "documents" and parts[3] == "file":
                            data, filename, content_type = (
                                entrypoint.handle_warehouse_document_source_file_request(
                                    warehouse_key,
                                    parts[2],
                                )
                            )
                            _write_binary_response(
                                self,
                                HTTPStatus.OK,
                                data,
                                content_type=content_type,
                                filename=filename,
                                as_attachment=True,
                            )
                            return
                        elif len(parts) == 3 and parts[1] == "balances":
                            payload = entrypoint.handle_warehouse_balance_detail_request(
                                warehouse_key,
                                int(parts[2]),
                            )
                        else:
                            raise WarehouseOpeningSnapshotError("invalid warehouse path")
                except (
                    WarehouseOpeningSnapshotError,
                    WarehouseFunctionalError,
                    FfInventoryReconciliationError,
                    FfWarehouseDocumentsError,
                    ValueError,
                ) as exc:
                    message = str(exc)
                    status = (
                        HTTPStatus.NOT_FOUND
                        if message.startswith("unknown warehouse:") or "not found" in message
                        else HTTPStatus.BAD_REQUEST
                    )
                    _write_json_response(
                        self,
                        status,
                        {"error": str(exc), "contract_name": "sheet_vitrina_v1_warehouses"},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "Остатки / Склады failed"},
                    )
                    return
                _write_etag_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_FF_STOCKS_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_ff_stock_status_request(_flatten_query_params(parsed.query))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"Остатки ФФ status failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_FF_STOCKS_EXPORT_PATH:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    workbook_bytes, filename, content_type = entrypoint.handle_ff_stock_export_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"Остатки ФФ export failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    workbook_bytes,
                    content_type=content_type,
                    filename=filename,
                    as_attachment=True,
                )
                return

            if _is_ff_stock_operation_file_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    operation_id = _resolve_ff_stock_operation_id_from_file_path(parsed.path)
                    file_bytes, filename, content_type = entrypoint.handle_ff_stock_operation_file_request(operation_id)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"Остатки ФФ source file download failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    file_bytes,
                    content_type=content_type,
                    filename=filename,
                    as_attachment=True,
                )
                return

            proof_route = _fulfillment_payment_proof_route(parsed.path)
            if proof_route and proof_route[1] in {"read", "download"}:
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                upload_id, action = proof_route
                try:
                    if action == "download":
                        data, filename, content_type = entrypoint.handle_fulfillment_payment_proof_download_request(upload_id)
                    else:
                        result = entrypoint.handle_fulfillment_payment_proof_read_request(upload_id,
                            operation_id=_resolve_single_query_param(parsed.query, "operation_id") or "")
                except (ValueError, OSError) as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                if action == "download":
                    _write_binary_response(self, HTTPStatus.OK, data, content_type=content_type, filename=filename, as_attachment=True, headers={"Cache-Control": "private, no-store"})
                else:
                    _write_json_response(self, HTTPStatus.OK, result, extra_headers={"Cache-Control": "private, no-store"})
                return

            if _is_fulfillment_source_document_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    parts=_fulfillment_upload_path_parts(parsed.path)
                    upload_id=urllib_parse.unquote(parts[0])
                    file_bytes,filename,content_type=entrypoint.handle_fulfillment_services_source_document_request(upload_id,parts[1])
                except (ValueError,OSError):
                    _write_json_response(self,HTTPStatus.NOT_FOUND,{"error":"Документ услуг ФФ недоступен"})
                    return
                _write_binary_response(self,HTTPStatus.OK,file_bytes,content_type=content_type,filename=filename,as_attachment=True)
                return

            if _is_fulfillment_payment_validation_pdf_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    upload_id = _resolve_fulfillment_upload_id_from_pdf_path(parsed.path)
                    pdf_bytes, filename, content_type = entrypoint.handle_fulfillment_services_payment_validation_pdf_request(upload_id)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"Fulfillment PDF download failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    pdf_bytes,
                    content_type=content_type,
                    filename=filename,
                    as_attachment=True,
                )
                return

            if _is_fulfillment_upload_detail_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    upload_id = _resolve_fulfillment_upload_id_from_detail_path(parsed.path)
                    payload = entrypoint.handle_fulfillment_services_upload_detail_request(upload_id)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"Fulfillment upload detail failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_wb_supply_detail_path(parsed.path):
                try:
                    supply_id = _resolve_wb_supply_id_from_detail_path(parsed.path)
                    payload = entrypoint.handle_wb_supplies_cached_detail_request(supply_id)
                    if payload is None:
                        if not _ensure_business_data_write_allowed(self, parsed.path):
                            return
                        payload = entrypoint.handle_wb_supplies_detail_request(supply_id)
                except HeavyAdmissionBusy as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT,
                        {"status": "busy", "reason": str(exc), "retryable": True,
                         "effects_started": False, "accepted": False})
                    return
                except WbSuppliesBlockError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus(exc.http_status),
                        {"error": str(exc), "contract_name": "sheet_vitrina_v1_wb_supplies"},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"WB supply detail failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path.startswith(DEFAULT_NOMENCLATURE_OPERATIONS_PATH):
                if not _ensure_operator_role(self, parsed.path):
                    return
                identity=parsed.path[len(DEFAULT_NOMENCLATURE_OPERATIONS_PATH):]
                if not re.fullmatch(r'opsku_[a-f0-9]{32}',identity):
                    _write_json_response(self,HTTPStatus.NOT_FOUND,{'error':'operation not found'})
                    return
                payload=entrypoint.handle_nomenclature_operation_request(identity,actor=_current_web_user_actor(self))
                _write_json_response(self,HTTPStatus.OK if payload['operation'] else HTTPStatus.NOT_FOUND,payload)
                return

            if parsed.path == DEFAULT_NOMENCLATURE_EXPORT_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    workbook_bytes, filename, content_type = entrypoint.handle_nomenclature_export_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"nomenclature export failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    workbook_bytes,
                    content_type=content_type,
                    filename=filename,
                    as_attachment=True,
                )
                return

            if parsed.path == DEFAULT_NOMENCLATURE_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_nomenclature_list_request(_flatten_query_params(parsed.query))
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"nomenclature list failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SKU_GROUPS_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    payload = entrypoint.handle_sku_groups_list_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sku groups list failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_TRADE_DOCUMENTS_PATH:
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    request_id = _resolve_single_query_param(parsed.query, "request_id")
                    operation_id = _resolve_single_query_param(parsed.query, "operation_id")
                    payload = entrypoint.handle_trade_operator_read(request_id=request_id, operation_id=operation_id,
                        request_scope=_current_web_user_config_key(self)) if request_id or operation_id else entrypoint.handle_trade_documents_list_request()
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"trade documents list failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_supplier_order_documents_archive_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id, package_kind = _resolve_supplier_order_documents_archive_ids(parsed.path)
                    archive_bytes, filename, receipt = entrypoint.handle_supplier_order_documents_archive_request(
                        shipment_id,
                        package_kind=package_kind,
                    )
                except SupplierAccountingPackageBlockedError as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, exc.diagnostics)
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier order documents archive failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    archive_bytes,
                    content_type="application/zip",
                    filename=filename,
                    as_attachment=True,
                    headers={
                        "X-WB-Core-Package-Receipt": _base64url_encode(
                            zlib.compress(
                                json.dumps(receipt, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                                level=9,
                            )
                        ),
                        "X-WB-Core-Package-Receipt-Encoding": "deflate-base64url",
                    },
                )
                return

            if _is_supplier_order_documents_collection_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id = _resolve_supplier_order_documents_shipment_id(parsed.path)
                    payload = entrypoint.handle_supplier_order_documents_list_request(shipment_id)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier order documents list failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_supplier_financial_documents_collection_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id = _resolve_supplier_financial_shipment_id(parsed.path)
                    request_id = urllib_parse.parse_qs(parsed.query).get("request_id", [""])[0]
                    payload = (entrypoint.handle_supplier_financial_operator_request_read(
                        shipment_id, request_id, request_scope=_current_web_user_config_key(self))
                        if request_id else entrypoint.handle_supplier_financial_documents_list_request(shipment_id))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier financial documents list failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_supplier_financial_document_file_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id, document_id = _resolve_supplier_financial_document_ids(parsed.path)
                    file_bytes, filename, content_type = entrypoint.handle_supplier_financial_document_file_request(
                        shipment_id,
                        document_id,
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier financial document download failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    file_bytes,
                    content_type=content_type,
                    filename=filename,
                    as_attachment=True,
                )
                return

            if _is_supplier_financial_document_detail_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id, document_id = _resolve_supplier_financial_document_ids(parsed.path)
                    payload = entrypoint.handle_supplier_financial_document_detail_request(shipment_id, document_id)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier financial document detail failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_trade_document_file_path(parsed.path):
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    document_id = _resolve_trade_document_id(parsed.path)
                    file_bytes, filename, content_type = entrypoint.handle_trade_documents_file_request(document_id)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"trade document download failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    file_bytes,
                    content_type=content_type,
                    filename=filename,
                    as_attachment=True,
                )
                return

            if _is_supplier_shipment_invoice_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id = _resolve_supplier_shipment_id_from_invoice_path(parsed.path)
                    workbook_bytes, filename, content_type = entrypoint.handle_supplier_shipments_invoice_request(
                        shipment_id
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier invoice download failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    workbook_bytes,
                    content_type=content_type,
                    filename=filename,
                    as_attachment=True,
                )
                return

            if _is_supplier_shipment_contract_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id = _resolve_supplier_shipment_id_from_contract_path(parsed.path)
                    request_id = _resolve_single_query_param(parsed.query, "request_id")
                    if request_id:
                        result = entrypoint.handle_supplier_contract_read(shipment_id, request_id,
                            request_scope=_current_web_user_config_key(self))
                        _write_json_response(self, HTTPStatus.OK, result)
                        return
                    file_bytes, filename, content_type = entrypoint.handle_supplier_shipments_contract_request(shipment_id)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier contract download failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    file_bytes,
                    content_type=content_type,
                    filename=filename,
                    as_attachment=True,
                )
                return

            if _is_supplier_factual_date_correction_path(parsed.path):
                try:
                    shipment_id = _resolve_supplier_shipment_id_from_factual_correction_path(parsed.path)
                    payload = entrypoint.handle_supplier_shipment_factual_correction_request(
                        shipment_id,
                        supplier_safe=_current_web_user_is_supplier(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {
                            "error": (
                                "supplier factual correction status failed"
                                if _current_web_user_is_supplier(self)
                                else f"supplier factual correction status failed: {exc}"
                            )
                        },
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_supplier_shipment_detail_path(parsed.path):
                try:
                    shipment_id = _resolve_supplier_shipment_id_from_detail_path(parsed.path)
                    payload = entrypoint.handle_supplier_shipments_detail_request(
                        shipment_id,
                        supplier_safe=_current_web_user_is_supplier(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {
                            "error": (
                                "supplier shipment detail failed"
                                if _current_web_user_is_supplier(self)
                                else f"supplier shipment detail failed: {exc}"
                            )
                        },
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_SUPPLY_CALCULATIONS_PATH:
                try:
                    payload = entrypoint.handle_supply_calculation_registry_list_request(
                        _flatten_query_params(parsed.query)
                    )
                except (TypeError, ValueError) as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supply calculation registry list failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_supply_calculation_registry_path(parsed.path):
                try:
                    record_id, action = _resolve_supply_calculation_registry_path(
                        parsed.path
                    )
                    if action == "download":
                        export_bytes, filename, content_type = (
                            entrypoint.handle_supply_calculation_registry_download_request(
                                record_id
                            )
                        )
                        _write_binary_response(
                            self,
                            HTTPStatus.OK,
                            export_bytes,
                            content_type=content_type,
                            filename=filename,
                            as_attachment=True,
                        )
                        return
                    payload = entrypoint.handle_supply_calculation_registry_detail_request(
                        record_id
                    )
                except KeyError:
                    _write_json_response(
                        self,
                        HTTPStatus.NOT_FOUND,
                        {"error": "calculation registry record not found"},
                    )
                    return
                except ValueError as exc:
                    _write_json_response(
                        self,
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supply calculation registry detail failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_FACTORY_ORDER_STATUS_PATH:
                try:
                    payload = entrypoint.handle_factory_order_status_request()
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"factory order status runtime failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, _with_factory_order_dataset_urls(payload))
                return

            if parsed.path == DEFAULT_FBS_FULFILLMENT_ORDER_STATUS_PATH:
                try:
                    query = urllib_parse.parse_qs(parsed.query, keep_blank_values=True)
                    if any(len(values) != 1 for values in query.values()):
                        raise ValueError("Повторяющиеся параметры готовности FBS-расчёта")
                    payload = entrypoint.handle_fbs_fulfillment_order_status_request(
                        {key: values[0] for key, values in query.items()},
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"FBS fulfillment order status runtime failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_FACTORY_ORDER_STOCK_FF_ONEC_CHECK_PATH:
                try:
                    payload = entrypoint.handle_factory_order_stock_ff_onec_check_request()
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"factory order 1C stock ФФ check failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if parsed.path == DEFAULT_WB_REGIONAL_STATUS_PATH:
                try:
                    payload = entrypoint.handle_wb_regional_status_request()
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"wb regional supply status runtime failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, _with_wb_regional_urls(payload))
                return

            if parsed.path == DEFAULT_FACTORY_ORDER_STOCK_FF_ONEC_XLSX_PATH:
                try:
                    workbook_bytes, filename = entrypoint.handle_factory_order_stock_ff_onec_xlsx_request()
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"factory order 1C stock ФФ XLSX failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    workbook_bytes,
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    filename=filename,
                    as_attachment=True,
                )
                return

            if parsed.path in {
                DEFAULT_FACTORY_ORDER_TEMPLATE_STOCK_FF_PATH,
                DEFAULT_FACTORY_ORDER_TEMPLATE_INBOUND_FACTORY_PATH,
                DEFAULT_FACTORY_ORDER_TEMPLATE_INBOUND_FF_TO_WB_PATH,
            }:
                try:
                    dataset_type = _resolve_factory_order_dataset_type_from_template_path(parsed.path)
                    workbook_bytes, filename = entrypoint.handle_factory_order_template_request(dataset_type)
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"factory order template runtime failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    workbook_bytes,
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    filename=filename,
                    as_attachment=True,
                )
                return

            if parsed.path == DEFAULT_FACTORY_ORDER_RECOMMENDATION_PATH:
                try:
                    workbook_bytes, filename = entrypoint.handle_factory_order_recommendation_request()
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"factory order recommendation runtime failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    workbook_bytes,
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    filename=filename,
                    as_attachment=True,
                )
                return

            if parsed.path == DEFAULT_FBS_FULFILLMENT_ORDER_RECOMMENDATION_PATH:
                try:
                    query = urllib_parse.parse_qs(parsed.query, keep_blank_values=True)
                    if set(query) - {"calculation_id"} or any(len(values) != 1 for values in query.values()):
                        raise ValueError("Некорректные параметры Excel FBS-расчёта")
                    workbook_bytes, filename = (
                        entrypoint.handle_fbs_fulfillment_order_recommendation_request(
                            calculation_id=query["calculation_id"][0] if "calculation_id" in query else None)
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"FBS fulfillment order recommendation runtime failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    workbook_bytes,
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    filename=filename,
                    as_attachment=True,
                )
                return

            if parsed.path == DEFAULT_WB_REGIONAL_RECOMMENDATIONS_ZIP_PATH:
                try:
                    archive_bytes, filename = entrypoint.handle_wb_regional_recommendations_zip_request()
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"wb regional supply recommendations ZIP failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    archive_bytes,
                    content_type="application/zip",
                    filename=filename,
                    as_attachment=True,
                )
                return

            if (
                parsed.path.startswith(DEFAULT_WB_REGIONAL_DISTRICT_DOWNLOAD_PREFIX + "/")
                and parsed.path.endswith(".xlsx")
            ):
                try:
                    district_key = _resolve_wb_regional_district_from_download_path(parsed.path)
                    workbook_bytes, filename = entrypoint.handle_wb_regional_district_recommendation_request(
                        district_key
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"wb regional supply district runtime failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    workbook_bytes,
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    filename=filename,
                    as_attachment=True,
                )
                return

            if parsed.path in {
                DEFAULT_FACTORY_ORDER_UPLOADED_STOCK_FF_PATH,
                DEFAULT_FACTORY_ORDER_UPLOADED_INBOUND_FACTORY_PATH,
                DEFAULT_FACTORY_ORDER_UPLOADED_INBOUND_FF_TO_WB_PATH,
            }:
                try:
                    dataset_type = _resolve_factory_order_dataset_type_from_uploaded_path(parsed.path)
                    workbook_bytes, filename, content_type = entrypoint.handle_factory_order_uploaded_file_request(
                        dataset_type
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"factory order uploaded file runtime failed: {exc}"},
                    )
                    return
                _write_binary_response(
                    self,
                    HTTPStatus.OK,
                    workbook_bytes,
                    content_type=content_type,
                    filename=filename,
                    as_attachment=True,
                )
                return

            if parsed.path == sheet_job_path:
                try:
                    job_id = _resolve_job_id_from_query(parsed.query)
                    response_format = _resolve_job_response_format(parsed.query)
                    if response_format == "text":
                        body_text, filename = entrypoint.handle_sheet_operator_job_text_request(job_id)
                    else:
                        payload = entrypoint.handle_sheet_operator_job_request(job_id)
                except ValueError as exc:
                    status = (
                        HTTPStatus.NOT_FOUND
                        if "operator job not found" in str(exc)
                        else HTTPStatus.BAD_REQUEST
                    )
                    _write_json_response(
                        self,
                        status,
                        {"error": str(exc)},
                    )
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina job runtime failed: {exc}"},
                    )
                    return

                if response_format == "text":
                    _write_text_response(
                        self,
                        HTTPStatus.OK,
                        body_text,
                        filename=filename,
                        as_attachment=_resolve_download_requested(parsed.query),
                    )
                else:
                    _write_json_response(
                        self,
                        HTTPStatus.OK,
                        _with_sheet_job_urls(payload, sheet_job_path),
                    )
                return

            if parsed.path == sheet_status_path:
                try:
                    with _sheet_vitrina_control_read_context(entrypoint):
                        try:
                            payload = entrypoint.handle_sheet_status_request(
                                as_of_date=_resolve_as_of_date_from_query(parsed.query) or None
                            )
                        except ValueError as exc:
                            payload = {
                                "error": str(exc),
                                "server_context": entrypoint.build_sheet_server_context(),
                                "manual_context": entrypoint.build_sheet_manual_context(),
                                "load_context": entrypoint.build_sheet_load_context(),
                            }
                            status = HTTPStatus.UNPROCESSABLE_ENTITY
                        else:
                            status = HTTPStatus.OK
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sheet vitrina status runtime failed: {exc}"},
                    )
                    return

                _write_json_response(
                    self,
                    status,
                    payload,
                )
                return

            if parsed.path != sheet_plan_path:
                _write_json_response(
                    self,
                    HTTPStatus.NOT_FOUND,
                    {"error": f"unsupported path: {parsed.path}"},
                )
                return

            try:
                payload = entrypoint.handle_sheet_plan_request(
                    as_of_date=_resolve_as_of_date_from_query(parsed.query) or None
                )
            except ValueError as exc:
                _write_json_response(
                    self,
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                    {"error": str(exc)},
                )
                return
            except Exception as exc:  # pragma: no cover - bounded fallback
                _write_json_response(
                    self,
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": f"sheet vitrina plan runtime failed: {exc}"},
                )
                return

            _write_json_response(
                self,
                HTTPStatus.OK,
                payload,
            )
            return

        def do_PATCH(self) -> None:  # noqa: N802
            parsed = urllib_parse.urlparse(self.path)
            if not _ensure_web_auth(self, parsed):
                return
            if search_cluster_cleaner_http.handles(parsed.path):
                if not _ensure_business_data_write_allowed(self, parsed.path):
                    return
                search_cluster_cleaner_http.dispatch(
                    self, parsed, entrypoint.cleaner_web, auth_config=_web_auth_config,
                    authenticated_user=_authenticated_web_user,
                    has_ads=lambda user: _user_has_section_access(user, WEB_AUTH_SECTION_ADS),
                    write_json=_write_json_response,
                )
                return
            if not _ensure_business_data_write_allowed(self, parsed.path):
                return
            if _is_settings_user_item_path(parsed.path):
                _handle_settings_user_patch(self, entrypoint, _resolve_settings_user_id(parsed.path))
                return
            if _is_supplier_shipment_contract_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id = _resolve_supplier_shipment_id_from_contract_path(parsed.path)
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_supplier_shipments_contract_patch_request(
                        shipment_id,
                        payload,
                        actor=_current_web_user_config_key(self), request_scope=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier shipment contract patch failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if _is_trade_document_contract_link_path(parsed.path):
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    invoice_document_id = _resolve_trade_document_id(parsed.path)
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_trade_documents_contract_patch_request(
                        invoice_document_id,
                        payload,
                        actor=_current_web_user_config_key(self), request_scope=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"trade document contract link failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if _is_trade_document_item_path(parsed.path):
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    document_id = _resolve_trade_document_id(parsed.path)
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_trade_documents_patch_request(document_id, payload, actor=_current_web_user_config_key(self), request_scope=_current_web_user_config_key(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"trade document patch failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if _is_cny_account_document_detail_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    result = entrypoint.handle_cny_account_document_patch_request(
                        _resolve_cny_account_document_id(parsed.path), _load_request_payload(self),
                        actor=_current_web_user_actor(self), request_scope=_current_web_user_config_key(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {'error': str(exc)})
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if _is_supplier_financial_document_detail_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id, document_id = _resolve_supplier_financial_document_ids(parsed.path)
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_supplier_financial_document_patch_request(
                        shipment_id, document_id, payload, actor=_current_web_user_actor(self),
                        request_scope=_current_web_user_config_key(self),
                    )
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier financial document patch failed: {exc}"},
                    )
                    return
                response_status = int(result.pop("http_status", HTTPStatus.OK))
                _write_json_response(self, HTTPStatus(response_status), result)
                return

            if _is_supplier_shipment_expenses_complete_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id = _resolve_supplier_shipment_id_from_expenses_complete_path(parsed.path)
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_supplier_shipments_expenses_complete_patch_request(shipment_id, payload, actor=_current_web_user_actor(self), request_scope=_current_web_user_config_key(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier shipment expenses completeness patch failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if _is_supplier_shipment_detail_path(parsed.path):
                try:
                    shipment_id = _resolve_supplier_shipment_id_from_detail_path(parsed.path)
                    payload = _load_request_payload(self)
                    if "contract_document_id" in payload and not _ensure_supply_operator_role(self, parsed.path):
                        return
                    if "order_status" in payload:
                        if not _ensure_supply_operator_role(self, parsed.path):
                            return
                        if _is_supplier_order_status_only_payload(payload):
                            result = entrypoint.handle_supplier_shipments_order_status_patch_request(shipment_id, payload)
                        else:
                            result = entrypoint.handle_supplier_shipments_patch_request(
                                shipment_id,
                                payload,
                                actor=_current_web_user_actor(self), request_scope=_current_web_user_config_key(self),
                                supplier_safe=_current_web_user_is_supplier(self),
                            )
                    else:
                        result = entrypoint.handle_supplier_shipments_patch_request(
                            shipment_id,
                            payload,
                            actor=_current_web_user_actor(self), request_scope=_current_web_user_config_key(self),
                            supplier_safe=_current_web_user_is_supplier(self),
                        )
                except HeavyAdmissionBusy as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {
                        "status": "busy", "error_code": "heavy_producer_running",
                        "error": str(exc), "accepted": False, "source_effects_started": False,
                    })
                    return
                except SupplierShipmentFactualCorrectionError as exc:
                    _write_json_response(self, HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {
                            "error": (
                                "supplier shipment patch failed"
                                if _current_web_user_is_supplier(self)
                                else f"supplier shipment patch failed: {exc}"
                            )
                        },
                    )
                    return
                response_status = (
                    HTTPStatus.ACCEPTED
                    if str(result.get("status") or "") == "accepted"
                    else HTTPStatus.OK
                )
                _write_json_response(self, response_status, result)
                return

            if _is_nomenclature_item_path(parsed.path):
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    item_id = _resolve_nomenclature_item_id(parsed.path)
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_nomenclature_patch_request(item_id, payload, actor=_current_web_user_actor(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, _nomenclature_rejection_payload(self,entrypoint,exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"nomenclature patch failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            if _is_sku_group_item_path(parsed.path):
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    group_key = _resolve_sku_group_key(parsed.path)
                    payload = _load_request_payload(self)
                    result = entrypoint.handle_sku_groups_patch_request(group_key, payload, actor=_current_web_user_actor(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, _nomenclature_rejection_payload(self,entrypoint,exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sku group patch failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, result)
                return

            _write_json_response(
                self,
                HTTPStatus.NOT_FOUND,
                {"error": f"unsupported path: {parsed.path}"},
            )
            return

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urllib_parse.urlparse(self.path)
            if not _ensure_web_auth(self, parsed):
                return
            if search_cluster_cleaner_http.handles(parsed.path):
                if not _ensure_business_data_write_allowed(self, parsed.path):
                    return
                search_cluster_cleaner_http.dispatch(
                    self, parsed, entrypoint.cleaner_web, auth_config=_web_auth_config,
                    authenticated_user=_authenticated_web_user,
                    has_ads=lambda user: _user_has_section_access(user, WEB_AUTH_SECTION_ADS),
                    write_json=_write_json_response,
                )
                return
            if not _ensure_business_data_write_allowed(self, parsed.path):
                return
            if _is_settings_user_item_path(parsed.path):
                _handle_settings_user_delete(self, entrypoint, _resolve_settings_user_id(parsed.path))
                return
            if parsed.path in {
                DEFAULT_FACTORY_ORDER_DELETE_STOCK_FF_PATH,
                DEFAULT_FACTORY_ORDER_DELETE_INBOUND_FACTORY_PATH,
                DEFAULT_FACTORY_ORDER_DELETE_INBOUND_FF_TO_WB_PATH,
            }:
                try:
                    dataset_type = _resolve_factory_order_dataset_type_from_delete_path(parsed.path)
                    payload = entrypoint.handle_factory_order_delete_request(dataset_type,
                        operation_id=self.headers.get("X-Operator-Operation-Id"),
                        actor=_current_web_user_actor(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"factory order delete runtime failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_supplier_shipment_detail_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    shipment_id = _resolve_supplier_shipment_id_from_detail_path(parsed.path)
                    payload = entrypoint.handle_supplier_shipments_delete_request(shipment_id, {"request_id": urllib_parse.parse_qs(parsed.query).get("request_id", [""])[0]}, actor=_current_web_user_actor(self), request_scope=_current_web_user_config_key(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"supplier shipment delete failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_fulfillment_upload_detail_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    upload_id = _resolve_fulfillment_upload_id_from_detail_path(parsed.path)
                    payload = entrypoint.handle_fulfillment_services_upload_delete_request(upload_id,
                        request_id=_resolve_single_query_param(parsed.query, "request_id") or "",
                        request_scope=_current_web_user_config_key(self), actor=_current_web_user_actor(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"Fulfillment upload delete failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_supplier_financial_document_detail_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                _write_json_response(
                    self,
                    HTTPStatus.CONFLICT,
                    {
                        "error": (
                            "Удаление финансового документа требует server-owned "
                            "delete preview и confirmation token."
                        )
                    },
                )
                return

            if _is_cny_account_document_detail_path(parsed.path):
                if not _ensure_supply_operator_role(self, parsed.path):
                    return
                try:
                    document_id = _resolve_cny_account_document_id(parsed.path)
                    payload = entrypoint.handle_cny_account_document_delete_request(document_id,
                        _load_request_payload(self) if int(self.headers.get('Content-Length') or 0) > 0 else {},
                        actor=_current_web_user_actor(self), request_scope=_current_web_user_config_key(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"CNY account document delete failed: {exc}"},
                    )
                    return
                response_status = int(payload.pop("http_status", HTTPStatus.OK))
                _write_json_response(self, HTTPStatus(response_status), payload)
                return

            if _is_trade_document_contract_link_path(parsed.path):
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    invoice_document_id = _resolve_trade_document_id(parsed.path)
                    source_payload = _load_request_payload(self) if int(self.headers.get("Content-Length") or 0) else {}
                    payload = entrypoint.handle_trade_documents_contract_delete_request(invoice_document_id, source_payload,
                        actor=_current_web_user_config_key(self), request_scope=_current_web_user_config_key(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"trade document contract unlink failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_trade_document_item_path(parsed.path):
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    document_id = _resolve_trade_document_id(parsed.path)
                    source_payload = _load_request_payload(self) if int(self.headers.get("Content-Length") or 0) else {}
                    payload = entrypoint.handle_trade_documents_archive_request(document_id, source_payload,
                        actor=_current_web_user_config_key(self), request_scope=_current_web_user_config_key(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"trade document archive failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_nomenclature_item_path(parsed.path):
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    item_id = _resolve_nomenclature_item_id(parsed.path)
                    payload = entrypoint.handle_nomenclature_delete_request(item_id, actor=_current_web_user_actor(self), request_id=self.headers.get("X-Operator-Request-ID"), expected_revision=_nomenclature_expected_header(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.NOT_FOUND, _nomenclature_rejection_payload(self,entrypoint,exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"nomenclature delete failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            if _is_sku_group_item_path(parsed.path):
                if not _ensure_operator_role(self, parsed.path):
                    return
                try:
                    group_key = _resolve_sku_group_key(parsed.path)
                    payload = entrypoint.handle_sku_groups_delete_request(group_key, actor=_current_web_user_actor(self), request_id=self.headers.get("X-Operator-Request-ID"), expected_revision=_nomenclature_expected_header(self))
                except ValueError as exc:
                    _write_json_response(self, HTTPStatus.BAD_REQUEST, _nomenclature_rejection_payload(self,entrypoint,exc))
                    return
                except Exception as exc:  # pragma: no cover - bounded fallback
                    _write_json_response(
                        self,
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": f"sku group delete failed: {exc}"},
                    )
                    return
                _write_json_response(self, HTTPStatus.OK, payload)
                return

            _write_json_response(
                self,
                HTTPStatus.NOT_FOUND,
                {"error": f"unsupported path: {parsed.path}"},
            )
            return

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return

    class ObservedRegistryHandler(journal_log.JournalHTTPMixin, RegistryUploadHandler):
        pass

    return ObservedRegistryHandler


def _handle_directory_preferences(handler, parsed, entrypoint, history_root):
    from importlib.util import find_spec
    from packages.application import metric_directory as directory
    headers = {"Cache-Control": "private, no-store"}
    status = HTTPStatus.OK
    try:
        user = _current_web_user_config_key(handler)
        sections = set(_current_web_user_allowed_sections(handler))
        command = None
        bots_only = (parsed.path == NOTIFICATION_PREFS_PATH and handler.command == "GET"
                     and parsed.query == "scope=bots")
        if parsed.query and not bots_only:
            raise ValueError("Параметры адреса не поддерживаются.")
        if handler.command == "POST":
            if handler.headers.get("X-WebCore-User-Config-Key") != user:
                raise PermissionError
            if handler.headers.get_content_type() != "application/json" or not 0 < int(handler.headers.get("Content-Length", 0)) <= 131072:
                raise ValueError("Проверьте размер и формат запроса.")
            command = _load_optional_request_payload(handler)
            if not isinstance(command, dict) or not command:
                raise ValueError("Укажите действие.")
        if parsed.path == METRIC_DIRECTORY_PATH:
            if not {WEB_AUTH_SECTION_SETTINGS, WEB_AUTH_SECTION_VITRINA} <= sections:
                raise PermissionError
            admin = _current_web_user_role(handler) == WEB_AUTH_ROLE_ADMIN
            result = directory.directory(entrypoint.runtime, user, admin, history_root, command)
        else:
            channels = {}
            if WEB_AUTH_SECTION_SUPPLY in sections:
                channels["fbo"] = True
            if WEB_AUTH_SECTION_SETTINGS in sections and find_spec("packages.application.wb_bot_status"):
                channels["bots"] = True
            if bots_only:
                if "bots" not in channels:
                    raise PermissionError
                channels = {"bots": True}
            elif WEB_AUTH_SECTION_ADS in sections:
                from packages.adapters.search_campaign_observation import shop_id
                shop = shop_id()
                channels["ads"] = bool(shop)
            if command is not None and WEB_AUTH_SECTION_SETTINGS not in sections:
                raise PermissionError
            result = directory.notifications(entrypoint.runtime, user, channels, command)
            if channels.get("ads") and result["values"].get("ads", True):
                # Keep the scope available even when neither snapshot is readable.
                result["ads_scope"] = hashlib.sha256(f"{user}\0{shop}".encode("utf-8")).hexdigest()
                try:
                    from packages.application.search_campaign_alerts import SearchCampaignAlerts
                    provider = SearchCampaignAlerts(shop, entrypoint.runtime.runtime_dir)
                    result["ads_checked_at"], result["ads"] = provider.snapshot()
                except Exception:
                    result["ads_unavailable"] = True
    except PermissionError:
        status, result = HTTPStatus.FORBIDDEN, {"error": "Недостаточно прав для изменения."}
    except directory.Conflict as exc:
        status, result = HTTPStatus.CONFLICT, {"error": str(exc)}
    except ValueError as exc:
        status, result = HTTPStatus.BAD_REQUEST, {"error": str(exc)}
    except Exception:
        status, result = HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Настройки недоступны. Перечитайте данные."}
    _write_json_response(handler, status, result, extra_headers=headers)


def _handle_web_vitrina_history_snapshot_request(handler, query_string, store):
    """Derived-only reads: errors terminate here, never fall through to native GET."""
    headers = {"Cache-Control": "private, no-store", "Vary": "Accept-Encoding"}
    if store is None:
        _write_json_response(handler, HTTPStatus.NOT_FOUND,
                             {"error": "history_snapshot_disabled"}, extra_headers=headers)
        return
    from packages.application.web_vitrina_history_store import HistoryStore, HistoryUnavailable
    from packages.application.web_vitrina_history_http_read import read_history_page
    from packages.application.web_vitrina_history_read_cache import HTTP_HISTORY_READ_CACHE
    try:
        if len(query_string.encode("utf-8")) > 4096:
            raise ValueError("history_invalid_query")
        pairs = urllib_parse.parse_qsl(query_string, keep_blank_values=True,
                                       strict_parsing=True, max_num_fields=10)
        query = dict(pairs)
        if len(query) != len(pairs) or set(query) - {
            "surface", "history_snapshot", "scope", "date_from", "date_to", "edition_id",
            "offset", "limit", "group_id", "sales_row_id", "vnt_revision"
        } or query.get("history_snapshot") != "1" or query.get("surface") != DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE:
            raise ValueError("history_invalid_query")
        if query.get("scope") in {"sku", "group"} and not query.get("edition_id"):
            raise ValueError("history_edition_required")
        reader = HistoryStore(store, read_cache=HTTP_HISTORY_READ_CACHE)
        if "sales_row_id" in query:
            from packages.application.vitrina_daily_sales_history import read_issues
            if (query.get("scope") != "daily_sales" or "group_id" in query
                    or query["date_from"] != query["date_to"]):
                raise ValueError("history_invalid_query")
            payload = read_issues(reader, day=query["date_from"], edition_id=query["edition_id"],
                row_id=query["sales_row_id"], offset=int(query.get("offset", "0")), limit=int(query.get("limit", "64")))
        else:
            payload = read_history_page(reader, date_from=query.get("date_from", ""),
                date_to=query.get("date_to", ""), scope=query.get("scope", "summary"),
                edition_id=query.get("edition_id"), offset=int(query.get("offset", "0")),
                limit=int(query.get("limit", "64")), group_id=query.get("group_id") or None,
                vnt_revision=query.get("vnt_revision"))
    except HistoryUnavailable as exc:
        error = {"error": str(exc)}
        if str(exc) == "history_date_unavailable":
            try:
                error["available_dates"] = sorted(HistoryStore(store).edition(query.get("edition_id"))["days"])
            except (OSError, ValueError, KeyError):
                pass
        _write_json_response(handler, HTTPStatus.CONFLICT, error, extra_headers=headers)
        return
    except (ValueError, KeyError):
        _write_json_response(handler, HTTPStatus.UNPROCESSABLE_ENTITY,
                             {"error": "history_invalid_query"}, extra_headers=headers)
        return
    except Exception:
        _write_json_response(handler, HTTPStatus.INTERNAL_SERVER_ERROR,
                             {"error": "history_snapshot_read_failed"}, extra_headers=headers)
        return
    _write_web_vitrina_snapshot_pilot_response(handler, payload)


def _handle_web_vitrina_snapshot_pilot_request(
    handler: BaseHTTPRequestHandler,
    query_string: str,
    store: Path | None,
    *, advertise_window_v3: bool = True,
) -> None:
    """Explicit pilot reads only; normal Web Vitrina requests keep their route."""
    headers = {"Cache-Control": "private, no-store", "Vary": "Accept-Encoding"}
    if store is None:
        _write_json_response(handler, HTTPStatus.NOT_FOUND,
                             {"error": "snapshot_pilot_disabled"}, extra_headers=headers)
        return
    try:
        pairs = urllib_parse.parse_qsl(query_string, keep_blank_values=True, strict_parsing=True,
                                       max_num_fields=8)
        query = dict(pairs)
        if len(query) != len(pairs) or set(query) - {
            "surface", "snapshot_pilot", "part", "date_from", "date_to", "generation_id", "period_days"
        }:
            raise ValueError("snapshot_pilot_invalid_query")
        if query.get("surface") != DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE \
                or query.get("snapshot_pilot") != "1" or query.get("part") not in {"summary", "sku"}:
            raise ValueError("snapshot_pilot_invalid_query")
        if (query["part"] == "summary" and "generation_id" in query) or (
            query["part"] == "sku" and not query.get("generation_id")
        ):
            raise ValueError("snapshot_pilot_invalid_query")
        from packages.application.web_vitrina_snapshot_pilot import read_finished, read_current_period
        if "period_days" in query:
            if "date_from" in query or "date_to" in query or query["period_days"] not in {"14", "31"}:
                raise ValueError("snapshot_pilot_invalid_query")
            from packages.business_time import current_business_date_iso
            payload = read_current_period(store, period_days=int(query["period_days"]),
                business_today=current_business_date_iso(), part=query["part"],
                generation_id=query.get("generation_id", ""))
        else:
            payload = read_finished(store, date_from=query.get("date_from", ""),
                                    date_to=query.get("date_to", ""), part=query["part"],
                                    generation_id=query.get("generation_id", ""))
    except (ValueError, KeyError) as exc:
        from packages.application.web_vitrina_snapshot_pilot import SnapshotPilotError
        status = HTTPStatus.CONFLICT if isinstance(exc, SnapshotPilotError) else HTTPStatus.UNPROCESSABLE_ENTITY
        _write_json_response(handler, status, {"error": str(exc)}, extra_headers=headers)
        return
    except Exception:
        _write_json_response(handler, HTTPStatus.INTERNAL_SERVER_ERROR,
                             {"error": "snapshot_pilot_read_failed"}, extra_headers=headers)
        return
    if payload.get("composition_name") == "web_vitrina_page_composition":
        payload.setdefault("meta", {})["window_v3_available"] = bool(advertise_window_v3)
    _write_web_vitrina_snapshot_pilot_response(handler, payload)


def _write_web_vitrina_snapshot_pilot_response(
    handler: BaseHTTPRequestHandler,
    payload: Mapping[str, Any],
) -> None:
    """Compress only an opt-in finished pilot read; normal routes keep their writer."""
    logical = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    accepts_gzip = _web_vitrina_client_accepts_gzip(handler.headers.get("Accept-Encoding", ""))
    body = gzip.compress(logical, compresslevel=4, mtime=0) if accepts_gzip else logical
    handler.send_response(HTTPStatus.OK.value)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "private, no-store")
    handler.send_header("Vary", "Accept-Encoding")
    if accepts_gzip:
        handler.send_header("Content-Encoding", "gzip")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    _write_response_body(handler, body)


def _handle_web_vitrina_window_v3_request(
    handler: BaseHTTPRequestHandler,
    query_string: str,
    entrypoint: RegistryUploadHttpEntrypoint,
    *,
    request_started_perf: float,
) -> None:
    headers = {"Cache-Control": "private, no-store"}
    if len(query_string.encode("utf-8")) > 4096:
        _write_json_response(handler, HTTPStatus.REQUEST_URI_TOO_LONG,
                             {"error": "window_v3 query exceeds 4096 bytes", "code": "window_query_too_large"},
                             extra_headers=headers)
        return
    try:
        pairs = urllib_parse.parse_qsl(query_string, keep_blank_values=True, strict_parsing=True, max_num_fields=32)
        if not pairs or any(not key for key, _value in pairs):
            raise ValueError("window_v3 query has an empty parameter")
        if len({key for key, _value in pairs}) != len(pairs):
            raise ValueError("window_v3 query has duplicate parameters")
        query = dict(pairs)
        if query.get("surface") != DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE:
            raise ValueError("window_v3 requires surface=page_composition")
        if query.get("window_format") != "window_v3":
            raise ValueError("unsupported window_format")
        operation = query.get("window_op", "")
        if not operation:
            raise ValueError("window_op is required")
        params = {key: value for key, value in query.items()
                  if key not in {"surface", "window_format", "window_op"}}
    except ValueError as exc:
        _write_json_response(handler, HTTPStatus.UNPROCESSABLE_ENTITY,
                             {"error": str(exc), "code": "window_invalid_query"}, extra_headers=headers)
        return

    auth_config = _web_auth_config()
    owner = (_authenticated_web_user(handler, auth_config) if auth_config["enabled"]
             else {"username": "anonymous_local", "role": "local", "allowed_sections": ["vitrina"]})
    if owner is None:
        _write_json_response(handler, HTTPStatus.UNAUTHORIZED,
                             {"error": "authentication_required", "code": "window_auth_required"},
                             extra_headers=headers)
        return
    from packages.application.web_vitrina_window_v3 import WindowV3Error
    prepared_type = ()
    try:
        from packages.application.web_vitrina_window_v3 import WindowV3Prepared, WindowV3Service

        prepared_type = WindowV3Prepared
        service = handler.__class__._window_v3_service
        if service is None:
            service = WindowV3Service(block=entrypoint.web_vitrina_block)
            handler.__class__._window_v3_service = service
        status, payload = service.request(operation, params, owner=owner)
    except WindowV3Error as exc:
        status, payload = exc.status, exc.payload()
    except Exception as exc:  # pragma: no cover - bounded public JSON guard
        status, payload = 500, {"error": f"window_v3 request failed: {exc}", "code": "window_internal_error"}
    if isinstance(payload, prepared_type):
        _write_web_vitrina_window_v3_prepared_response(
            handler, HTTPStatus(status), payload, request_started_perf=request_started_perf,
        )
    else:
        _write_json_response(handler, HTTPStatus(status), payload, extra_headers=headers)


class RegistryUploadHttpServer(HTTPServer):
    """Минимальный HTTP server без reverse-DNS lookup на bind."""

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    def service_actions(self) -> None:
        # A background bounded loopback launcher lets this single request thread
        # keep serving the canonical dispatch/readback endpoints. No GET/status
        # handler creates work, and pending intent survives process restart.
        from packages.application.business_data_cycle_wakeup import ServiceWakeup
        wakeup = getattr(self, "_maintenance_cycle_wakeup", None)
        if wakeup is None:
            entrypoint = getattr(self.RequestHandlerClass, "runtime_entrypoint", None)
            if entrypoint is None:
                return
            wakeup = ServiceWakeup(entrypoint.runtime.runtime_dir)
            self._maintenance_cycle_wakeup = wakeup
        wakeup.tick()

    def server_close(self) -> None:
        wakeup = getattr(self, "_maintenance_cycle_wakeup", None)
        if wakeup is not None:
            wakeup.close()
        service = getattr(self.RequestHandlerClass, "_window_v3_service", None)
        try:
            if service is not None:
                service.close()
                self.RequestHandlerClass._window_v3_service = None
        finally:
            super().server_close()


class DashboardHttpServer(socketserver.ThreadingMixIn, RegistryUploadHttpServer):
    """Bounded overlap of independent WebCore reads on the main listener.

    Mutations, maintenance, jobs, startup/legacy and unknown paths keep one
    serial lane. No second listener, worker process or duplicate wakeup.
    ThreadingMixIn joins all accepted handlers before closing shared services.
    """
    request_queue_size = 64
    max_connections = 16
    daemon_threads = False
    block_on_close = True

    def __init__(self, *args, **kwargs):
        self._available = threading.BoundedSemaphore(self.max_connections)
        self._serial = threading.Lock()
        self._history = threading.Lock()
        self._login_reads = threading.Lock()
        self._login_preferences = threading.Lock()
        finance = threading.Lock()
        self._reads = {
            "/v1/sheet-vitrina-v1/operations": threading.Lock(),
            DEFAULT_FBO_NOTIFICATIONS_PATH: threading.Lock(),
            DEFAULT_VITRINA_DAY_INDICATOR_PATH: threading.Lock(),
            # Manual SHA verification uses a request-local, read-only registry.
            # Bound it to one scan without making ordinary pages wait for disk I/O.
            DEFAULT_WAREHOUSES_RECOVERY_PATH: threading.Lock(),
            DEFAULT_SHEET_WB_FINANCE_REPORT_PATH: finance,
            DEFAULT_SHEET_WB_FINANCE_DAILY_PATH: finance,
            DEFAULT_PARTNER_REPORT_OPTIONS_PATH: finance,
        }
        super().__init__(*args, **kwargs)

    def serve_forever(self, poll_interval=0.5):
        # Only the main dashboard owns the clock, never an auxiliary listener.
        from packages.application.vitrina_day_indicator import DayObserver
        entrypoint = self.RequestHandlerClass.runtime_entrypoint
        observer = DayObserver(entrypoint.runtime.runtime_dir, entrypoint.now_factory,
                               publisher=entrypoint.runtime)
        observer.start()
        try:
            super().serve_forever(poll_interval)
        finally:
            observer.close()

    def request_lock(self, method, target):
        if method != "GET":
            return self._serial
        parsed = urllib_parse.urlparse(target)
        if parsed.path == NOTIFICATION_PREFS_PATH and parsed.query == "scope=bots":
            return self._login_preferences
        if parsed.path == DEFAULT_SOURCES_SESSIONS_PATH and parsed.query in {"scope=alerts", "scope=login"}:
            return self._login_reads
        if parsed.path == DEFAULT_SHEET_WEB_VITRINA_READ_PATH and "history_snapshot" in urllib_parse.parse_qs(
            parsed.query, keep_blank_values=True
        ):
            return self._history
        return self._reads.get(parsed.path, self._serial)

    def process_request(self, request, client_address):
        self._available.acquire()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._available.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._available.release()

    def server_close(self):
        # Drain before RegistryUploadHttpServer closes window and wakeup
        # services (ThreadingMixIn normally joins after super().server_close).
        self._threads.join()
        super().server_close()


def _bind_policy_request_identity(handler,body):
    identity=handler.headers.get('X-Operator-Request-ID')
    if identity:
        if body.get('_operator_request_id') not in (None,'',identity):raise ValueError('operator_policy_identity_alias_conflict')
        body['_operator_request_id']=identity

def _policy_request_error(entrypoint,body,error):
    from packages.application.operator_policy import source_not_saved
    identity=str(body.get('_operator_request_id') or '')
    result={'error':str(error)}
    if identity and source_not_saved(entrypoint.runtime.db_path,identity):result.update(operation_id=identity,source_not_saved=True)
    return result

def _business_settings_request_error(entrypoint,body):
    from packages.application.operator_business_settings import source_not_saved
    identity=body.get('operation_id')
    return {'operation_id':identity,'source_not_saved':True} if source_not_saved(entrypoint.runtime.db_path,identity) else {}


def _load_request_payload(
    handler: BaseHTTPRequestHandler,
    *,
    max_request_bytes: int | None = None,
) -> Mapping[str, Any]:
    raw_length = handler.headers.get("Content-Length", "").strip()
    if not raw_length:
        raise ValueError("request body is required")

    try:
        content_length = int(raw_length)
    except ValueError as exc:
        raise ValueError(f"Content-Length must be integer, got {raw_length!r}") from exc
    if content_length <= 0:
        raise ValueError("request body must not be empty")
    if max_request_bytes is not None and content_length > int(max_request_bytes):
        raise FfPoolSurfaceError(
            "request_too_large",
            "JSON request exceeds the pre-buffering limit",
            details={"limit_bytes": int(max_request_bytes), "actual_bytes": content_length},
            http_status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
        )

    raw_body = handler.rfile.read(content_length)
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("request body must be valid UTF-8 JSON") from exc

    if not isinstance(payload, Mapping):
        raise ValueError("request body must be a JSON object")
    return payload


def _load_optional_request_payload(handler: BaseHTTPRequestHandler) -> Mapping[str, Any]:
    raw_length = handler.headers.get("Content-Length", "").strip()
    if not raw_length:
        return {}

    try:
        content_length = int(raw_length)
    except ValueError as exc:
        raise ValueError(f"Content-Length must be integer, got {raw_length!r}") from exc
    if content_length < 0:
        raise ValueError("Content-Length must not be negative")
    if content_length == 0:
        return {}

    raw_body = handler.rfile.read(content_length)
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("request body must be valid UTF-8 JSON") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("request body must be a JSON object")
    return payload


def _load_uploaded_file_payload(
    handler: BaseHTTPRequestHandler,
    *,
    max_request_bytes: int | None = None,
) -> dict[str, Any]:
    content_type = str(handler.headers.get("Content-Type", "") or "")
    if "multipart/form-data" not in content_type.lower():
        raise ValueError("file upload must use multipart/form-data")
    raw_length = handler.headers.get("Content-Length", "").strip()
    if not raw_length:
        raise ValueError("uploaded file request body is required")
    try:
        content_length = int(raw_length)
    except ValueError as exc:
        raise ValueError(f"Content-Length must be integer, got {raw_length!r}") from exc
    if content_length <= 0:
        raise ValueError("uploaded file request body must not be empty")
    if max_request_bytes is not None and content_length > int(max_request_bytes):
        raise FfPoolSurfaceError(
            "request_too_large",
            "XLSX request exceeds the pre-buffering limit",
            details={"limit_bytes": int(max_request_bytes), "actual_bytes": content_length},
            http_status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
        )
    raw_body = handler.rfile.read(content_length)
    message = BytesParser(policy=default_email_policy).parsebytes(
        (
            f"Content-Type: {content_type}\r\n"
            "MIME-Version: 1.0\r\n"
            "\r\n"
        ).encode("utf-8")
        + raw_body
    )
    workbook_bytes = b""
    filename = ""
    part_content_type = ""
    fields: dict[str, str] = {}
    for part in message.iter_parts():
        if part.get_content_disposition() != "form-data":
            continue
        part_name = str(part.get_param("name", header="Content-Disposition") or "").strip()
        if part_name != "file":
            if part_name:
                payload = part.get_payload(decode=True)
                if payload is not None:
                    charset = part.get_content_charset() or "utf-8"
                    fields[part_name] = payload.decode(charset, errors="replace").strip()
            continue
        payload = part.get_payload(decode=True)
        if payload and not workbook_bytes:
            workbook_bytes = payload
            filename = str(part.get_filename() or "").strip()
            part_content_type = str(part.get_content_type() or "").strip()
    if not workbook_bytes:
        raise ValueError("multipart/form-data must contain non-empty file field")
    return {
        "workbook_bytes": workbook_bytes,
        "filename": filename,
        "content_type": part_content_type,
        "fields": fields,
    }


def _is_ff_pool_mutation_path(path: str) -> bool:
    normalized = str(path or "").rstrip("/")
    if normalized in {
        DEFAULT_FF_POOL_FACILITIES_PATH,
        DEFAULT_FF_POOL_FACILITY_PREVIEW_PATH,
        f"{DEFAULT_FF_POOL_DOCUMENTS_PATH}/preview",
        f"{DEFAULT_FF_POOL_DOCUMENTS_PATH}/china/preview",
        f"{DEFAULT_FF_POOL_DOCUMENTS_PATH}/china/form/preview",
        f"{DEFAULT_FF_POOL_DOCUMENTS_PATH}/inventory/preview",
        DEFAULT_FF_POOL_OVERHEAD_PREVIEW_PATH,
        DEFAULT_FF_POOL_WB_BINDING_PREVIEW_PATH,
    }:
        return True
    relative = normalized[len(DEFAULT_FF_POOL_PREFIX) :] if normalized.startswith(DEFAULT_FF_POOL_PREFIX) else ""
    parts = [item for item in relative.split("/") if item]
    return (
        len(parts) == 2 and parts[0] == "facilities"
    ) or (
        len(parts) == 4
        and parts[0] == "facilities"
        and parts[1] == "onboarding"
        and parts[3] == "confirm"
    ) or (
        len(parts) == 2 and parts[0] == "wb-supply-origins"
    ) or (
        len(parts) == 3 and parts[0] == "requests" and parts[2] == "confirm"
    ) or (
        len(parts) == 4
        and parts[0] == "wb-warehouses"
        and parts[1] == "binding"
        and parts[3] == "confirm"
    )


def _handle_ff_pool_post(
    handler: BaseHTTPRequestHandler,
    *,
    entrypoint: RegistryUploadHttpEntrypoint,
    path: str,
    actor: str,
) -> dict[str, Any]:
    normalized = str(path or "").rstrip("/")
    if normalized == DEFAULT_FF_POOL_FACILITIES_PATH:
        return entrypoint.handle_ff_pool_facility_create_request(
            _load_request_payload(
                handler, max_request_bytes=FF_POOL_MAX_JSON_REQUEST_BYTES
            ), actor=actor
        )
    if normalized == DEFAULT_FF_POOL_FACILITY_PREVIEW_PATH:
        return entrypoint.handle_ff_pool_facility_create_preview_request(
            _load_request_payload(
                handler, max_request_bytes=FF_POOL_MAX_JSON_REQUEST_BYTES
            ),
            actor=actor,
        )
    if normalized == DEFAULT_FF_POOL_WB_BINDING_PREVIEW_PATH:
        return entrypoint.handle_wb_fbs_binding_preview_request(
            _load_request_payload(
                handler, max_request_bytes=FF_POOL_MAX_JSON_REQUEST_BYTES
            ),
            actor=actor,
        )
    if normalized == f"{DEFAULT_FF_POOL_DOCUMENTS_PATH}/preview":
        return entrypoint.handle_ff_pool_document_preview_request(
            _load_request_payload(
                handler, max_request_bytes=FF_POOL_MAX_JSON_REQUEST_BYTES
            ), actor=actor
        )
    if normalized == DEFAULT_FF_POOL_OVERHEAD_PREVIEW_PATH:
        request_content_type = str(handler.headers.get("Content-Type") or "")
        if request_content_type.lower().startswith("multipart/form-data"):
            upload = _load_uploaded_file_payload(
                handler,
                max_request_bytes=FF_POOL_OVERHEAD_MAX_REQUEST_BYTES,
            )
            fields = dict(upload.get("fields") or {})
            return entrypoint.handle_ff_pool_overhead_preview_request(
                {
                    "request_id": str(fields.get("request_id") or ""),
                    "business_date": str(fields.get("business_date") or ""),
                    "facility_id": str(fields.get("facility_id") or ""),
                    "scope": str(fields.get("scope") or ""),
                    "category": str(fields.get("category") or ""),
                    "comment": str(fields.get("comment") or ""),
                    "amount_rub": str(fields.get("amount_rub") or ""),
                },
                actor=actor,
                source_bytes=bytes(upload["workbook_bytes"]),
                filename=str(upload.get("filename") or ""),
                content_type=str(upload.get("content_type") or ""),
            )
        return entrypoint.handle_ff_pool_overhead_preview_request(
            _load_request_payload(
                handler, max_request_bytes=FF_POOL_MAX_JSON_REQUEST_BYTES
            ),
            actor=actor,
        )
    if normalized == f"{DEFAULT_FF_POOL_DOCUMENTS_PATH}/china/form/preview":
        return entrypoint.handle_ff_pool_china_form_preview_request(
            _load_request_payload(handler, max_request_bytes=FF_POOL_MAX_JSON_REQUEST_BYTES), actor=actor
        )
    if normalized in {
        f"{DEFAULT_FF_POOL_DOCUMENTS_PATH}/china/preview",
        f"{DEFAULT_FF_POOL_DOCUMENTS_PATH}/inventory/preview",
    }:
        upload = _load_uploaded_file_payload(
            handler, max_request_bytes=FF_POOL_XLSX_LIMITS.max_request_bytes
        )
        validate_xlsx_request_seam(
            content_length=len(upload["workbook_bytes"]),
            filename=str(upload.get("filename") or ""),
            content_type=str(upload.get("content_type") or ""),
        )
        fields = dict(upload.get("fields") or {})
        common = {
            "request_id": str(fields.get("request_id") or ""),
            "business_date": str(fields.get("business_date") or ""),
            "workbook_bytes": upload["workbook_bytes"],
            "filename": str(upload.get("filename") or ""),
            "content_type": str(upload.get("content_type") or ""),
            "actor": actor,
        }
        if normalized.endswith("/china/preview"):
            expense_value = json.loads(str(fields.get("expenses_json") or "[]"))
            if not isinstance(expense_value, list):
                raise ValueError("expenses_json must be a JSON array")
            return entrypoint.handle_ff_pool_china_preview_request(
                **common,
                shipment_id=str(fields.get("shipment_id") or ""),
                expenses=expense_value,
            )
        return entrypoint.handle_ff_pool_inventory_preview_request(**common)
    relative = normalized[len(DEFAULT_FF_POOL_PREFIX) :] if normalized.startswith(DEFAULT_FF_POOL_PREFIX) else ""
    parts = [urllib_parse.unquote(item) for item in relative.split("/") if item]
    if len(parts) == 2 and parts[0] == "wb-supply-origins":
        return entrypoint.handle_ff_wb_supply_origin_assign_request(
            parts[1],
            _load_request_payload(
                handler, max_request_bytes=FF_POOL_MAX_JSON_REQUEST_BYTES
            ),
            actor=actor,
        )
    if len(parts) == 2 and parts[0] == "facilities":
        return entrypoint.handle_ff_pool_facility_update_request(
            parts[1],
            _load_request_payload(
                handler, max_request_bytes=FF_POOL_MAX_JSON_REQUEST_BYTES
            ),
            actor=actor, request_scope=_current_web_user_config_key(handler),
        )
    if (
        len(parts) == 4
        and parts[0] == "facilities"
        and parts[1] == "onboarding"
        and parts[3] == "confirm"
    ):
        body = _load_request_payload(
            handler, max_request_bytes=FF_POOL_MAX_JSON_REQUEST_BYTES
        )
        if body.get("confirm") is not True:
            raise FfPoolSurfaceError(
                "explicit_confirmation_required", "Explicit confirm=true is required"
            )
        return entrypoint.handle_ff_pool_facility_create_confirm_request(
            parts[2], preview_fingerprint=str(body.get("preview_fingerprint") or ""), actor=actor,
            operator_payload=body, request_scope=_current_web_user_config_key(handler),
        )
    if len(parts) == 3 and parts[0] == "requests" and parts[2] == "confirm":
        body = _load_request_payload(
            handler, max_request_bytes=FF_POOL_MAX_JSON_REQUEST_BYTES
        )
        if body.get("confirm") is not True:
            raise FfPoolSurfaceError(
                "explicit_confirmation_required", "Explicit confirm=true is required"
            )
        return entrypoint.handle_ff_pool_confirm_request(parts[1], actor=actor)
    if (
        len(parts) == 4
        and parts[0] == "wb-warehouses"
        and parts[1] == "binding"
        and parts[3] == "confirm"
    ):
        body = _load_request_payload(
            handler, max_request_bytes=FF_POOL_MAX_JSON_REQUEST_BYTES
        )
        if body.get("confirm") is not True:
            raise WbFbsWarehouseRegistryError(
                "explicit_confirmation_required", "Explicit confirm=true is required"
            )
        return entrypoint.handle_wb_fbs_binding_confirm_request(
            parts[2], preview_fingerprint=str(body.get("preview_fingerprint") or ""), actor=actor,
            operator_payload=body, request_scope=_current_web_user_config_key(handler),
        )
    raise FfPoolSurfaceError("invalid_ff_pool_path", "Invalid FF facility/pool mutation path", http_status=404)


def _handle_ff_pool_get(
    *,
    entrypoint: RegistryUploadHttpEntrypoint,
    path: str,
    query: str,
    request_scope: str = "local_operator",
) -> dict[str, Any] | tuple[bytes, str, str]:
    normalized = str(path or "").rstrip("/")
    params = _flatten_query_params(query)
    if normalized == f"{DEFAULT_FF_POOL_PREFIX}facility-operations":
        return entrypoint.handle_ff_facility_operation_read(request_scope=request_scope,
            request_id=str(params.get("request_id") or ""), operation_id=str(params.get("operation_id") or ""))
    if normalized in {DEFAULT_FF_POOL_PATH, f"{DEFAULT_FF_POOL_PATH}/capabilities"}:
        return entrypoint.handle_ff_pool_capabilities_request()
    if normalized == DEFAULT_FF_POOL_FACILITIES_PATH:
        return entrypoint.handle_ff_pool_facilities_request(
            page=int(params.get("page") or 1),
            limit=int(params.get("limit") or 25),
            search=str(params.get("search") or ""),
            active=str(params.get("active") or "all"),
        )
    if normalized == DEFAULT_FF_POOL_DOCUMENTS_PATH:
        return entrypoint.handle_ff_pool_documents_request(
            page=int(params.get("page") or 1),
            limit=int(params.get("limit") or 25),
            facility_id=str(params.get("facility_id") or ""),
            pool=str(params.get("pool") or ""),
            document_kind=str(params.get("document_kind") or "all"),
            workflow_state=str(params.get("workflow_state") or "all"),
            business_date_from=str(params.get("business_date_from") or ""),
            business_date_to=str(params.get("business_date_to") or ""),
            search=str(params.get("search") or ""),
        )
    if normalized == DEFAULT_FBO_NOTIFICATIONS_PATH:
        return entrypoint.handle_fbo_notifications_request()
    if normalized == DEFAULT_FF_POOL_WB_SUPPLY_ORIGINS_PATH:
        current_only_value = str(params.get("current_only") or "1").strip().lower()
        if current_only_value not in {"0", "1", "false", "true", "no", "yes"}:
            raise FfWbSupplyOriginError(
                "invalid_current_only", "current_only must be a boolean"
            )
        return entrypoint.handle_ff_wb_supply_origins_request(
            page=int(params.get("page") or 1),
            limit=int(params.get("limit") or 25),
            facility_id=str(params.get("facility_id") or ""),
            search=str(params.get("search") or ""),
            current_only=current_only_value in {"1", "true", "yes"},
        )
    if normalized == DEFAULT_FF_POOL_FBS_ORDERS_PATH:
        return entrypoint.handle_wb_fbs_orders_request(
            page=int(params.get("page") or 1),
            limit=int(params.get("limit") or 25),
            search=str(params.get("search") or ""),
            nm_id=params.get("nm_id"),
            supply_id=str(params.get("supply_id") or ""),
            facility_id=str(params.get("facility_id") or ""),
            supplier_status=str(params.get("supplier_status") or ""),
            wb_status=str(params.get("wb_status") or ""),
            status_category=str(params.get("status_category") or "all"),
            date_from=str(params.get("date_from") or ""),
            date_to=str(params.get("date_to") or ""),
        )
    if normalized == DEFAULT_FF_POOL_WB_WAREHOUSES_PATH:
        return entrypoint.handle_wb_fbs_warehouses_request()
    relative = normalized[len(DEFAULT_FF_POOL_PREFIX) :] if normalized.startswith(DEFAULT_FF_POOL_PREFIX) else ""
    parts = [urllib_parse.unquote(item) for item in relative.split("/") if item]
    if parts == ["documents", "china", "form"]:
        return entrypoint.handle_ff_pool_china_form_request(
            str(params.get("shipment_id") or ""), history=params.get("history") == "1")
    if len(parts) == 2 and parts == ["documents", "china-template.xlsx"]:
        return entrypoint.handle_ff_pool_china_template_request(
            str(params.get("shipment_id") or ""),
            facility_id=str(params.get("facility_id") or ""),
        )
    if len(parts) == 2 and parts == ["documents", "inventory-template.xlsx"]:
        return entrypoint.handle_ff_pool_inventory_template_request(
            str(params.get("facility_id") or ""),
            scope=str(params.get("scope") or "both"),
        )
    if len(parts) == 2 and parts[0] == "facilities":
        return entrypoint.handle_ff_pool_facility_detail_request(parts[1])
    if len(parts) == 2 and parts[0] == "wb-supply-origins":
        return entrypoint.handle_ff_wb_supply_origin_detail_request(parts[1])
    if len(parts) == 2 and parts[0] == "fbs-orders":
        return entrypoint.handle_wb_fbs_order_detail_request(parts[1])
    if len(parts) == 4 and parts[0] == "facilities" and parts[2] == "pools":
        return entrypoint.handle_ff_pool_detail_request(
            parts[1],
            parts[3],
            page=int(params.get("page") or 1),
            limit=int(params.get("limit") or 50),
            search=str(params.get("search") or ""),
        )
    if len(parts) == 2 and parts[0] == "documents":
        return entrypoint.handle_ff_pool_document_detail_request(parts[1])
    if len(parts) == 3 and parts[0] == "documents":
        document_id = parts[1]
        if parts[2] == "lines":
            return entrypoint.handle_ff_pool_document_lines_request(
                document_id,
                page=int(params.get("page") or 1),
                limit=int(params.get("limit") or 100),
            )
        if parts[2] == "expenses":
            return entrypoint.handle_ff_pool_document_expenses_request(
                document_id,
                page=int(params.get("page") or 1),
                limit=int(params.get("limit") or 100),
            )
        if parts[2] == "relations":
            return entrypoint.handle_ff_pool_document_relations_request(document_id)
        if parts[2] == "graph":
            return entrypoint.handle_ff_pool_document_graph_request(document_id)
        if parts[2] == "file":
            return entrypoint.handle_ff_pool_source_file_request(document_id)
    if len(parts) == 2 and parts[0] == "requests":
        return entrypoint.handle_ff_pool_request_status_request(parts[1])
    if len(parts) == 3 and parts[0] == "requests" and parts[2] == "preview":
        return entrypoint.handle_ff_pool_request_preview_request(
            parts[1],
            collection=str(params.get("collection") or ""),
            page=int(params.get("page") or 1),
            limit=int(params.get("limit") or 100),
        )
    raise FfPoolSurfaceError("invalid_ff_pool_path", "Invalid FF facility/pool read path", http_status=404)


def _resolve_as_of_date(query_string: str, payload: Mapping[str, Any]) -> str:
    query_value = _resolve_as_of_date_from_query(query_string)
    body_value = str(payload.get("as_of_date", "") or "").strip()
    if query_value and body_value and query_value != body_value:
        raise ValueError("as_of_date mismatch between query string and request body")
    return query_value or body_value


def _resolve_as_of_date_from_query(query_string: str) -> str:
    query = urllib_parse.parse_qs(query_string)
    return str(query.get("as_of_date", [""])[0]).strip()


def _resolve_web_vitrina_as_of_date_from_query(
    query_string: str,
    *,
    surface: str,
    include_source_status: bool,
) -> str | None:
    value = _resolve_as_of_date_from_query(query_string) or None
    if not value:
        return None
    if _web_vitrina_history_mode_is_explicit(query_string):
        return value
    if _web_vitrina_query_has_history_mode(query_string):
        return None
    if surface != DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE:
        return value
    if include_source_status and not _web_vitrina_query_has_period_window(query_string):
        return value
    return None


def _resolve_single_query_param(query_string: str, name: str) -> str:
    query = urllib_parse.parse_qs(query_string)
    return str(query.get(name, [""])[0]).strip()


def _resolve_source_group_id(query_string: str, payload: Mapping[str, Any]) -> str:
    query_value = _resolve_single_query_param(query_string, "source_group_id")
    body_value = str(payload.get("source_group_id", "") or "").strip()
    if query_value and body_value and query_value != body_value:
        raise ValueError("source_group_id mismatch between query string and request body")
    value = query_value or body_value
    if not value:
        raise ValueError("source_group_id is required")
    return value


def _resolve_required_query_value(query_string: str, name: str) -> str:
    value = _resolve_single_query_param(query_string, name)
    if not value:
        raise ValueError(f"{name} query parameter is required")
    return value


def _resolve_required_query_float(query_string: str, name: str) -> float:
    value = _resolve_required_query_value(query_string, name)
    try:
        return float(value)
    except ValueError as exc:
        raise ValueError(f"{name} query parameter must be numeric") from exc


def _resolve_optional_query_float(query_string: str, name: str) -> float | None:
    value = _resolve_single_query_param(query_string, name)
    if not value:
        return None
    try:
        return float(value)
    except ValueError as exc:
        raise ValueError(f"{name} query parameter must be numeric") from exc


def _flatten_query_params(query_string: str) -> dict[str, Any]:
    query = urllib_parse.parse_qs(query_string or "", keep_blank_values=False)
    flattened: dict[str, Any] = {}
    for key, values in query.items():
        if values:
            flattened[key] = values if len(values) > 1 else values[-1]
    return flattened


def _resolve_sheet_ads_sku_nm_id(path: str) -> int:
    prefix = DEFAULT_SHEET_ADS_SKU_PREFIX + "/"
    if not path.startswith(prefix):
        raise ValueError("unsupported ads sku path")
    remainder = path[len(prefix) :].strip("/")
    if not remainder or "/" in remainder:
        raise ValueError("ads sku path must end with nm_id")
    try:
        nm_id = int(remainder)
    except ValueError as exc:
        raise ValueError("ads sku nm_id must be numeric") from exc
    if nm_id <= 0:
        raise ValueError("ads sku nm_id must be positive")
    return nm_id


def _resolve_sku_management_nm_id(path: str) -> int:
    prefix = DEFAULT_SKU_MANAGEMENT_SKU_PREFIX + "/"
    if not path.startswith(prefix):
        raise ValueError("unsupported sku management path")
    remainder = path[len(prefix) :].strip("/")
    if not remainder or "/" in remainder:
        raise ValueError("sku management path must end with nm_id")
    try:
        nm_id = int(remainder)
    except ValueError as exc:
        raise ValueError("sku management nm_id must be numeric") from exc
    if nm_id <= 0:
        raise ValueError("sku management nm_id must be positive")
    return nm_id


def _resolve_sheet_prices_upload_id(path: str) -> int:
    prefix = DEFAULT_SHEET_PRICES_UPLOAD_TASK_PATH + "/"
    if not path.startswith(prefix):
        raise ValueError("unsupported prices upload-task path")
    remainder = path[len(prefix) :].strip("/")
    if remainder.endswith("/goods"):
        remainder = remainder[: -len("/goods")].strip("/")
    if not remainder or "/" in remainder:
        raise ValueError("prices upload-task path must end with upload_id or upload_id/goods")
    try:
        upload_id = int(remainder)
    except ValueError as exc:
        raise ValueError("prices upload_id must be numeric") from exc
    if upload_id <= 0:
        raise ValueError("prices upload_id must be positive")
    return upload_id


def _resolve_optional_query_bool(query_string: str, name: str) -> bool:
    value = _resolve_single_query_param(query_string, name).lower()
    if not value:
        return False
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} query parameter must be true or false")


def _resolve_query_bool_default_true(query_string: str, name: str) -> bool:
    value = _resolve_single_query_param(query_string, name).lower()
    if not value:
        return True
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} query parameter must be true or false")


def _resolve_sales_avg_period_days_from_query(query_string: str) -> int:
    return parse_sales_avg_period_days(_resolve_single_query_param(query_string, "sales_avg_period_days"))


def _web_vitrina_history_mode_is_explicit(query_string: str) -> bool:
    query = urllib_parse.parse_qs(query_string, keep_blank_values=False)
    values = query.get("history_mode") or []
    return len(values) == 1 and str(values[0]).strip() == WEB_VITRINA_HISTORY_MODE_EXPLICIT


def _web_vitrina_query_has_history_mode(query_string: str) -> bool:
    query = urllib_parse.parse_qs(query_string, keep_blank_values=False)
    return bool(query.get("history_mode"))


def _web_vitrina_query_has_period_window(query_string: str) -> bool:
    query = urllib_parse.parse_qs(query_string, keep_blank_values=False)
    return bool(str(query.get("date_from", [""])[0]).strip() or str(query.get("date_to", [""])[0]).strip())


def _resolve_web_vitrina_period_window_from_query(query_string: str) -> tuple[str | None, str | None]:
    query = urllib_parse.parse_qs(query_string)
    date_from = str(query.get("date_from", [""])[0]).strip()
    date_to = str(query.get("date_to", [""])[0]).strip()
    if not _web_vitrina_history_mode_is_explicit(query_string):
        return None, None
    if bool(date_from) != bool(date_to):
        raise ValueError("date_from and date_to must be provided together")
    if date_from and str(query.get("as_of_date", [""])[0]).strip():
        raise ValueError("as_of_date is mutually exclusive with date_from/date_to")
    if not date_from:
        return None, None
    try:
        parsed_from = date.fromisoformat(date_from)
        parsed_to = date.fromisoformat(date_to)
    except ValueError as exc:
        raise ValueError("date_from and date_to must use YYYY-MM-DD") from exc
    if parsed_to < parsed_from:
        raise ValueError("date_to must be >= date_from")
    return date_from, date_to


def _resolve_feedbacks_query(query_string: str) -> dict[str, Any]:
    query = urllib_parse.parse_qs(query_string, keep_blank_values=False)
    date_from = str(query.get("date_from", [""])[0]).strip() or None
    date_to = str(query.get("date_to", [""])[0]).strip() or None
    is_answered = str(query.get("is_answered", ["all"])[0]).strip() or "all"
    raw_stars = str(query.get("stars", [""])[0]).strip()
    stars: list[int] | None = None
    if raw_stars:
        stars = []
        for raw_value in raw_stars.split(","):
            value = raw_value.strip()
            if not value:
                continue
            try:
                stars.append(int(value))
            except ValueError as exc:
                raise ValueError("stars query parameter must be a comma-separated list of integers") from exc
    return {
        "date_from": date_from,
        "date_to": date_to,
        "stars": stars,
        "is_answered": is_answered,
    }


def _resolve_autoanswers_local_query(query_string: str) -> dict[str, Any]:
    query = urllib_parse.parse_qs(query_string, keep_blank_values=False)
    try:
        page = int(str(query.get("page", ["1"])[0]))
        page_size = int(str(query.get("page_size", ["50"])[0]))
    except ValueError as exc:
        raise ValueError("page and page_size must be integers") from exc
    if page < 1:
        raise ValueError("page must be >= 1")
    if page_size < 1 or page_size > 100:
        raise ValueError("page_size must be between 1 and 100")
    filters: dict[str, Any] = {}
    for key in (
        "unanswered",
        "rating",
        "route",
        "status",
        "system_answer",
        "content_classification",
        "sku",
        "has_photo",
        "has_video",
        "needs_review",
        "published",
        "error",
        "date_from",
        "date_to",
    ):
        value = str(query.get(key, [""])[0]).strip()
        if value:
            filters[key] = value
    return {"page": page, "page_size": page_size, "filters": filters}


def _resolve_job_id_from_query(query_string: str) -> str:
    query = urllib_parse.parse_qs(query_string)
    job_id = str(query.get("job_id", [""])[0]).strip()
    if not job_id:
        raise ValueError("job_id query parameter is required")
    return job_id


def _resolve_job_response_format(query_string: str) -> str:
    query = urllib_parse.parse_qs(query_string)
    value = str(query.get("format", ["json"])[0] or "json").strip().lower()
    if value not in {"json", "text"}:
        raise ValueError("format query parameter must be json or text")
    return value


def _resolve_download_requested(query_string: str) -> bool:
    query = urllib_parse.parse_qs(query_string)
    value = str(query.get("download", ["0"])[0] or "0").strip().lower()
    return value in {"1", "true", "yes"}


def _resolve_async_requested(payload: Mapping[str, Any]) -> bool:
    if "async" in payload:
        raw = payload["async"]
        if not isinstance(raw, bool):
            raise ValueError("async must be boolean when provided")
        return raw

    if "wait" in payload:
        raw = payload["wait"]
        if not isinstance(raw, bool):
            raise ValueError("wait must be boolean when provided")
        return not raw

    return False


def _resolve_auto_load_requested(payload: Mapping[str, Any]) -> bool:
    if "auto_load" not in payload:
        return False
    raw = payload["auto_load"]
    if not isinstance(raw, bool):
        raise ValueError("auto_load must be boolean when provided")
    if raw:
        raise ValueError("auto_load targets the archived legacy Google Sheets contour; use refresh only")
    return raw


def _resolve_auto_refresh_requested(payload: Mapping[str, Any]) -> bool:
    if "auto_refresh" not in payload:
        return False
    raw = payload["auto_refresh"]
    if not isinstance(raw, bool):
        raise ValueError("auto_refresh must be boolean when provided")
    return raw


def _resolve_auto_schedule_id(payload: Mapping[str, Any]) -> str:
    if "schedule_id" not in payload:
        return ""
    raw = payload["schedule_id"]
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("schedule_id must be a string when provided")
    return raw.strip()


def _resolve_auto_schedule_due_at(payload: Mapping[str, Any]) -> str:
    if "due_at" not in payload:
        return ""
    raw = payload["due_at"]
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("due_at must be a string when provided")
    return raw.strip()


def _resolve_auto_trigger_source(payload: Mapping[str, Any]) -> str:
    if "trigger_source" not in payload:
        return ""
    raw = payload["trigger_source"]
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("trigger_source must be a string when provided")
    return raw.strip()[:80]


def _resolve_replace_requested(payload: Mapping[str, Any], *, default: bool = True) -> bool:
    if "replace" not in payload:
        return bool(default)
    raw = payload["replace"]
    if not isinstance(raw, bool):
        raise ValueError("replace must be boolean when provided")
    return raw


def _resolve_factory_order_dataset_type_from_template_path(path: str) -> str:
    mapping = {
        DEFAULT_FACTORY_ORDER_TEMPLATE_STOCK_FF_PATH: DATASET_STOCK_FF,
        DEFAULT_FACTORY_ORDER_TEMPLATE_INBOUND_FACTORY_PATH: DATASET_INBOUND_FACTORY_TO_FF,
        DEFAULT_FACTORY_ORDER_TEMPLATE_INBOUND_FF_TO_WB_PATH: DATASET_INBOUND_FF_TO_WB,
    }
    dataset_type = mapping.get(path, "")
    if not dataset_type:
        raise ValueError(f"unsupported factory-order template path: {path}")
    return dataset_type


def _resolve_factory_order_dataset_type_from_upload_path(path: str) -> str:
    mapping = {
        DEFAULT_FACTORY_ORDER_UPLOAD_STOCK_FF_PATH: DATASET_STOCK_FF,
        DEFAULT_FACTORY_ORDER_UPLOAD_INBOUND_FACTORY_PATH: DATASET_INBOUND_FACTORY_TO_FF,
        DEFAULT_FACTORY_ORDER_UPLOAD_INBOUND_FF_TO_WB_PATH: DATASET_INBOUND_FF_TO_WB,
    }
    dataset_type = mapping.get(path, "")
    if not dataset_type:
        raise ValueError(f"unsupported factory-order upload path: {path}")
    return dataset_type


def _resolve_factory_order_dataset_type_from_uploaded_path(path: str) -> str:
    mapping = {
        DEFAULT_FACTORY_ORDER_UPLOADED_STOCK_FF_PATH: DATASET_STOCK_FF,
        DEFAULT_FACTORY_ORDER_UPLOADED_INBOUND_FACTORY_PATH: DATASET_INBOUND_FACTORY_TO_FF,
        DEFAULT_FACTORY_ORDER_UPLOADED_INBOUND_FF_TO_WB_PATH: DATASET_INBOUND_FF_TO_WB,
    }
    dataset_type = mapping.get(path, "")
    if not dataset_type:
        raise ValueError(f"unsupported factory-order uploaded-file path: {path}")
    return dataset_type


def _resolve_factory_order_dataset_type_from_delete_path(path: str) -> str:
    mapping = {
        DEFAULT_FACTORY_ORDER_DELETE_STOCK_FF_PATH: DATASET_STOCK_FF,
        DEFAULT_FACTORY_ORDER_DELETE_INBOUND_FACTORY_PATH: DATASET_INBOUND_FACTORY_TO_FF,
        DEFAULT_FACTORY_ORDER_DELETE_INBOUND_FF_TO_WB_PATH: DATASET_INBOUND_FF_TO_WB,
    }
    dataset_type = mapping.get(path, "")
    if not dataset_type:
        raise ValueError(f"unsupported factory-order delete path: {path}")
    return dataset_type


def _is_supplier_shipment_detail_path(path: str) -> bool:
    if not path.startswith(DEFAULT_SUPPLIER_SHIPMENTS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    return bool(suffix) and "/" not in suffix and suffix != "parse"


def _is_supplier_factual_date_correction_path(path: str) -> bool:
    if not path.startswith(DEFAULT_SUPPLIER_SHIPMENTS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    parts = suffix.split("/")
    return (
        len(parts) == 2
        and bool(parts[0])
        and parts[1] == DEFAULT_SUPPLIER_FACTUAL_DATE_CORRECTION_SEGMENT
    )


def _is_supplier_shipment_invoice_path(path: str) -> bool:
    if not path.startswith(DEFAULT_SUPPLIER_SHIPMENTS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    parts = suffix.split("/")
    return len(parts) == 2 and bool(parts[0]) and parts[1] == "invoice"


def _is_supplier_shipment_contract_path(path: str) -> bool:
    if not path.startswith(DEFAULT_SUPPLIER_SHIPMENTS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    parts = suffix.split("/")
    return len(parts) == 2 and bool(parts[0]) and parts[1] == "contract"


def _is_supplier_shipment_rematch_path(path: str) -> bool:
    if not path.startswith(DEFAULT_SUPPLIER_SHIPMENTS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    parts = suffix.split("/")
    return len(parts) == 2 and bool(parts[0]) and parts[1] == "rematch"


def _is_supplier_shipment_price_check_path(path: str) -> bool:
    if not path.startswith(DEFAULT_SUPPLIER_SHIPMENTS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    parts = suffix.split("/")
    return len(parts) == 2 and bool(parts[0]) and parts[1] == "price-check"


def _is_supplier_shipment_expenses_complete_path(path: str) -> bool:
    if not path.startswith(DEFAULT_SUPPLIER_SHIPMENTS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    parts = suffix.split("/")
    return len(parts) == 2 and bool(parts[0]) and parts[1] == "expense-completeness"


def _supplier_order_documents_path_parts(path: str) -> list[str]:
    if not path.startswith(DEFAULT_SUPPLIER_SHIPMENTS_PATH + "/"):
        return []
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    return suffix.split("/") if suffix else []


def _is_supplier_order_documents_collection_path(path: str) -> bool:
    parts = _supplier_order_documents_path_parts(path)
    return len(parts) == 2 and bool(parts[0]) and parts[1] == DEFAULT_SUPPLIER_ORDER_DOCUMENTS_SEGMENT


def _is_supplier_order_documents_archive_path(path: str) -> bool:
    parts = _supplier_order_documents_path_parts(path)
    return (
        len(parts) == 3
        and bool(parts[0])
        and parts[1] == DEFAULT_SUPPLIER_ORDER_DOCUMENTS_SEGMENT
        and parts[2] in {"archive.zip", "logistics-package.zip", "accounting-package.zip"}
    )


def _is_supplier_payment_zero_fee_confirmation_path(path: str) -> bool:
    parts = _supplier_order_documents_path_parts(path)
    return (
        len(parts) == 5
        and bool(parts[0])
        and parts[1] == DEFAULT_SUPPLIER_ORDER_DOCUMENTS_SEGMENT
        and parts[2] == "payments"
        and bool(parts[3])
        and parts[4] == "zero-fee"
    )


def _supplier_financial_path_parts(path: str) -> list[str]:
    if not path.startswith(DEFAULT_SUPPLIER_SHIPMENTS_PATH + "/"):
        return []
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    return suffix.split("/") if suffix else []


def _is_supplier_financial_documents_collection_path(path: str) -> bool:
    parts = _supplier_financial_path_parts(path)
    return len(parts) == 2 and bool(parts[0]) and parts[1] == DEFAULT_SUPPLIER_FINANCIAL_DOCUMENTS_SEGMENT


def _is_supplier_financial_document_detail_path(path: str) -> bool:
    parts = _supplier_financial_path_parts(path)
    return (
        len(parts) == 3
        and bool(parts[0])
        and parts[1] == DEFAULT_SUPPLIER_FINANCIAL_DOCUMENTS_SEGMENT
        and bool(parts[2])
    )


def _is_supplier_financial_document_file_path(path: str) -> bool:
    parts = _supplier_financial_path_parts(path)
    return (
        len(parts) == 4
        and bool(parts[0])
        and parts[1] == DEFAULT_SUPPLIER_FINANCIAL_DOCUMENTS_SEGMENT
        and bool(parts[2])
        and parts[3] == "file"
    )


def _is_supplier_financial_document_confirm_import_path(path: str) -> bool:
    parts = _supplier_financial_path_parts(path)
    return (
        len(parts) == 4
        and bool(parts[0])
        and parts[1] == DEFAULT_SUPPLIER_FINANCIAL_DOCUMENTS_SEGMENT
        and bool(parts[2])
        and parts[3] == "confirm-import"
    )


def _is_supplier_financial_documents_confirm_upload_path(path: str) -> bool:
    parts = _supplier_financial_path_parts(path)
    return (
        len(parts) == 3
        and bool(parts[0])
        and parts[1] == DEFAULT_SUPPLIER_FINANCIAL_DOCUMENTS_SEGMENT
        and parts[2] == "confirm-upload"
    )


def _is_supplier_financial_document_delete_preview_path(path: str) -> bool:
    parts = _supplier_financial_path_parts(path)
    return (
        len(parts) == 4
        and bool(parts[0])
        and parts[1] == DEFAULT_SUPPLIER_FINANCIAL_DOCUMENTS_SEGMENT
        and bool(parts[2])
        and parts[3] == "delete-preview"
    )


def _is_supplier_financial_document_delete_confirm_path(path: str) -> bool:
    parts = _supplier_financial_path_parts(path)
    return (
        len(parts) == 4
        and bool(parts[0])
        and parts[1] == DEFAULT_SUPPLIER_FINANCIAL_DOCUMENTS_SEGMENT
        and bool(parts[2])
        and parts[3] == "delete-confirm"
    )


def _is_supplier_factual_dates_action_path(path: str, action: str) -> bool:
    if not path.startswith(DEFAULT_SUPPLIER_SHIPMENTS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    parts = suffix.split("/")
    return (
        len(parts) == 3
        and bool(parts[0])
        and parts[1] == "factual-dates"
        and parts[2] == action
    )


def _resolve_supplier_factual_dates_shipment_id(path: str) -> str:
    for action in ("preview", "confirm", "status"):
        if _is_supplier_factual_dates_action_path(path, action):
            return _supplier_financial_path_parts(path)[0]
    raise ValueError(f"unsupported supplier factual dates path: {path}")


def _is_wb_supply_detail_path(path: str) -> bool:
    if not path.startswith(DEFAULT_WB_SUPPLIES_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_WB_SUPPLIES_PATH) + 1 :]
    return bool(suffix) and "/" not in suffix and suffix != "sync"


def _fulfillment_upload_path_parts(path: str) -> list[str]:
    if not path.startswith(DEFAULT_FULFILLMENT_SERVICES_UPLOADS_PATH + "/"):
        return []
    suffix = path[len(DEFAULT_FULFILLMENT_SERVICES_UPLOADS_PATH) + 1 :]
    return [part for part in suffix.split("/") if part]


def _is_fulfillment_upload_detail_path(path: str) -> bool:
    parts = _fulfillment_upload_path_parts(path)
    return len(parts) == 1 and bool(parts[0])


def _is_ff_stock_operation_file_path(path: str) -> bool:
    parts = _ff_stock_operation_path_parts(path)
    return len(parts) == 2 and bool(parts[0]) and parts[1] == "file"


def _resolve_ff_stock_operation_id_from_file_path(path: str) -> str:
    parts = _ff_stock_operation_path_parts(path)
    if len(parts) != 2 or parts[1] != "file":
        raise ValueError(f"unsupported Остатки ФФ operation file path: {path}")
    return urllib_parse.unquote(parts[0])


def _fulfillment_payment_proof_error(exc: ValueError) -> dict[str, Any]:
    code = str(exc)
    messages = {
        "fulfillment_payment_invoice_required": "Укажите номер оплаченного счёта.",
        "fulfillment_payment_invoice_mismatch": "Номер счёта не совпадает с назначением платежа.",
        "fulfillment_payment_amount_mismatch": "Сумма платежа не совпадает с суммой документа услуг ФФ.",
        "fulfillment_payment_not_executed_or_unrecognized": "Не удалось подтвердить исполнение рублёвого платежа по этому PDF.",
        "fulfillment_payment_original_pdf_already_retained": "Платёж уже проверен по другому PDF. Используйте исходный файл.",
        "fulfillment_payment_already_used_for_overhead": "Этот платёж уже использован в накладных расходах FF.",
        "fulfillment_payment_already_attached": "Этот платёж уже прикреплён к другому документу услуг ФФ.",
        "fulfillment_payment_pdf_required": "Выберите платёжное поручение в формате PDF не больше 16 МБ.",
        "fulfillment_payment_upload_not_accepted": "Документ услуг ФФ недоступен или удалён.",
    }
    return {"error": messages.get(code, "Подтверждение не сохранено. Данные документа изменились или не прошли проверку."),
            "code": code, "source_not_saved": True}


def _fulfillment_payment_proof_route(path: str) -> tuple[str, str] | None:
    parts = _fulfillment_upload_path_parts(path)
    if len(parts) == 2 and parts[0] and parts[1] in {"payment-proof", "payment-proof.pdf"}:
        return urllib_parse.unquote(parts[0]), "read" if parts[1] == "payment-proof" else "download"
    if len(parts) == 3 and parts[0] and parts[1] == "payment-proof" and parts[2] in {"preview", "confirm"}:
        return urllib_parse.unquote(parts[0]), parts[2]
    return None


def _is_fulfillment_payment_validation_pdf_path(path: str) -> bool:
    parts = _fulfillment_upload_path_parts(path)
    return len(parts) == 2 and bool(parts[0]) and parts[1] == "payment-validation.pdf"


def _is_fulfillment_source_document_path(path: str) -> bool:
    parts=_fulfillment_upload_path_parts(path)
    return len(parts)==2 and bool(parts[0]) and parts[1] in {"source.xlsx","original-invoice.pdf"}


def _resolve_fulfillment_upload_id_from_detail_path(path: str) -> str:
    parts = _fulfillment_upload_path_parts(path)
    if len(parts) != 1 or not parts[0]:
        raise ValueError(f"unsupported Fulfillment upload detail path: {path}")
    return urllib_parse.unquote(parts[0])


def _resolve_fulfillment_upload_id_from_pdf_path(path: str) -> str:
    parts = _fulfillment_upload_path_parts(path)
    if len(parts) != 2 or parts[1] != "payment-validation.pdf":
        raise ValueError(f"unsupported Fulfillment PDF path: {path}")
    return urllib_parse.unquote(parts[0])


def _ff_stock_operation_path_parts(path: str) -> list[str]:
    prefix = DEFAULT_FF_STOCKS_OPERATIONS_PATH.rstrip("/") + "/"
    if not path.startswith(prefix):
        return []
    suffix = path[len(prefix) :].strip("/")
    return [part for part in suffix.split("/") if part]


def _is_nomenclature_item_path(path: str) -> bool:
    if not path.startswith(DEFAULT_NOMENCLATURE_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_NOMENCLATURE_PATH) + 1 :]
    return bool(suffix) and "/" not in suffix


def _is_nomenclature_item_barcode_sync_path(path: str) -> bool:
    if not path.startswith(DEFAULT_NOMENCLATURE_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_NOMENCLATURE_PATH) + 1 :]
    parts = [part for part in suffix.split("/") if part]
    return len(parts) == 2 and parts[1] == "barcode-sync" and parts[0] != "barcode-sync"


def _is_sku_group_item_path(path: str) -> bool:
    if not path.startswith(DEFAULT_SKU_GROUPS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_SKU_GROUPS_PATH) + 1 :]
    return bool(suffix) and "/" not in suffix


def _is_trade_document_item_path(path: str) -> bool:
    if not path.startswith(DEFAULT_TRADE_DOCUMENTS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_TRADE_DOCUMENTS_PATH) + 1 :]
    return bool(suffix) and "/" not in suffix


def _is_trade_document_file_path(path: str) -> bool:
    if not path.startswith(DEFAULT_TRADE_DOCUMENTS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_TRADE_DOCUMENTS_PATH) + 1 :]
    parts = suffix.split("/")
    return len(parts) == 2 and bool(parts[0]) and parts[1] == "file"


def _is_trade_document_contract_link_path(path: str) -> bool:
    if not path.startswith(DEFAULT_TRADE_DOCUMENTS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_TRADE_DOCUMENTS_PATH) + 1 :]
    parts = suffix.split("/")
    return len(parts) == 2 and bool(parts[0]) and parts[1] == "contract"


def _is_cny_account_document_file_path(path: str) -> bool:
    if not path.startswith(DEFAULT_CNY_ACCOUNT_DOCUMENTS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_CNY_ACCOUNT_DOCUMENTS_PATH) + 1 :]
    parts = suffix.split("/")
    return len(parts) == 2 and bool(parts[0]) and parts[1] == "file"


def _is_cny_account_document_detail_path(path: str) -> bool:
    if not path.startswith(DEFAULT_CNY_ACCOUNT_DOCUMENTS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_CNY_ACCOUNT_DOCUMENTS_PATH) + 1 :]
    parts = suffix.split("/")
    return len(parts) == 1 and bool(parts[0])


def _is_settings_user_item_path(path: str) -> bool:
    if not path.startswith(DEFAULT_SETTINGS_USERS_PATH + "/"):
        return False
    suffix = path[len(DEFAULT_SETTINGS_USERS_PATH) + 1 :]
    return bool(suffix) and "/" not in suffix


def _is_supplier_order_status_only_payload(payload: Mapping[str, Any]) -> bool:
    return set(payload.keys()) == {"order_status"}


def _resolve_supplier_shipment_id_from_detail_path(path: str) -> str:
    if not _is_supplier_shipment_detail_path(path):
        raise ValueError(f"unsupported supplier shipment detail path: {path}")
    return path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]


def _resolve_supplier_shipment_id_from_factual_correction_path(path: str) -> str:
    if not _is_supplier_factual_date_correction_path(path):
        raise ValueError(f"unsupported supplier factual correction path: {path}")
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    return suffix.split("/", 1)[0]


def _resolve_supplier_shipment_id_from_invoice_path(path: str) -> str:
    if not _is_supplier_shipment_invoice_path(path):
        raise ValueError(f"unsupported supplier shipment invoice path: {path}")
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    return suffix.split("/", 1)[0]


def _resolve_supplier_shipment_id_from_contract_path(path: str) -> str:
    if not _is_supplier_shipment_contract_path(path):
        raise ValueError(f"unsupported supplier shipment contract path: {path}")
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    return suffix.split("/", 1)[0]


def _resolve_supplier_shipment_id_from_rematch_path(path: str) -> str:
    if not _is_supplier_shipment_rematch_path(path):
        raise ValueError(f"unsupported supplier shipment rematch path: {path}")
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    return suffix.split("/", 1)[0]


def _resolve_supplier_shipment_id_from_price_check_path(path: str) -> str:
    if not _is_supplier_shipment_price_check_path(path):
        raise ValueError(f"unsupported supplier shipment price check path: {path}")
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    return suffix.split("/", 1)[0]


def _resolve_supplier_shipment_id_from_expenses_complete_path(path: str) -> str:
    if not _is_supplier_shipment_expenses_complete_path(path):
        raise ValueError(f"unsupported supplier shipment expense-completeness path: {path}")
    suffix = path[len(DEFAULT_SUPPLIER_SHIPMENTS_PATH) + 1 :]
    return suffix.split("/", 1)[0]


def _resolve_supplier_financial_shipment_id(path: str) -> str:
    if not _is_supplier_financial_documents_collection_path(path):
        raise ValueError(f"unsupported supplier financial documents path: {path}")
    return _supplier_financial_path_parts(path)[0]


def _resolve_supplier_order_documents_shipment_id(path: str) -> str:
    if not _is_supplier_order_documents_collection_path(path):
        raise ValueError(f"unsupported supplier order documents path: {path}")
    return _supplier_order_documents_path_parts(path)[0]


def _resolve_supplier_order_documents_archive_ids(path: str) -> tuple[str, str]:
    if not _is_supplier_order_documents_archive_path(path):
        raise ValueError(f"unsupported supplier order documents archive path: {path}")
    parts = _supplier_order_documents_path_parts(path)
    return parts[0], parts[2]


def _resolve_supplier_payment_zero_fee_confirmation_ids(
    path: str,
) -> tuple[str, str]:
    if not _is_supplier_payment_zero_fee_confirmation_path(path):
        raise ValueError(f"unsupported supplier payment zero-fee path: {path}")
    parts = _supplier_order_documents_path_parts(path)
    return urllib_parse.unquote(parts[0]), urllib_parse.unquote(parts[3])


def _resolve_supplier_financial_document_ids(path: str) -> tuple[str, str]:
    if not (
        _is_supplier_financial_document_detail_path(path)
        or _is_supplier_financial_document_file_path(path)
        or _is_supplier_financial_document_confirm_import_path(path)
        or _is_supplier_financial_document_delete_preview_path(path)
        or _is_supplier_financial_document_delete_confirm_path(path)
    ):
        raise ValueError(f"unsupported supplier financial document path: {path}")
    parts = _supplier_financial_path_parts(path)
    return parts[0], parts[2]


def _resolve_wb_supply_id_from_detail_path(path: str) -> str:
    if not _is_wb_supply_detail_path(path):
        raise ValueError(f"unsupported WB supply detail path: {path}")
    return urllib_parse.unquote(path[len(DEFAULT_WB_SUPPLIES_PATH) + 1 :])


def _resolve_cny_account_document_id(path: str) -> str:
    if not (_is_cny_account_document_file_path(path) or _is_cny_account_document_detail_path(path)):
        raise ValueError(f"unsupported CNY account document path: {path}")
    suffix = path[len(DEFAULT_CNY_ACCOUNT_DOCUMENTS_PATH) + 1 :]
    return urllib_parse.unquote(suffix.split("/", 1)[0])


def _resolve_nomenclature_item_id(path: str) -> str:
    if not _is_nomenclature_item_path(path):
        raise ValueError(f"unsupported nomenclature item path: {path}")
    return path[len(DEFAULT_NOMENCLATURE_PATH) + 1 :]


def _resolve_nomenclature_item_barcode_sync_id(path: str) -> str:
    if not _is_nomenclature_item_barcode_sync_path(path):
        raise ValueError(f"unsupported nomenclature barcode sync path: {path}")
    suffix = path[len(DEFAULT_NOMENCLATURE_PATH) + 1 :]
    return suffix.split("/", 1)[0]


def _resolve_sku_group_key(path: str) -> str:
    if not _is_sku_group_item_path(path):
        raise ValueError(f"unsupported sku group path: {path}")
    return urllib_parse.unquote(path[len(DEFAULT_SKU_GROUPS_PATH) + 1 :])


def _resolve_trade_document_id(path: str) -> str:
    if _is_trade_document_file_path(path) or _is_trade_document_contract_link_path(path):
        suffix = path[len(DEFAULT_TRADE_DOCUMENTS_PATH) + 1 :]
        return suffix.split("/", 1)[0]
    if _is_trade_document_item_path(path):
        return path[len(DEFAULT_TRADE_DOCUMENTS_PATH) + 1 :]
    raise ValueError(f"unsupported trade document path: {path}")


def _resolve_settings_user_id(path: str) -> str:
    if not _is_settings_user_item_path(path):
        raise ValueError(f"unsupported settings user path: {path}")
    return urllib_parse.unquote(path[len(DEFAULT_SETTINGS_USERS_PATH) + 1 :])


def _resolve_wb_regional_district_from_download_path(path: str) -> str:
    prefix = DEFAULT_WB_REGIONAL_DISTRICT_DOWNLOAD_PREFIX + "/"
    if not path.startswith(prefix) or not path.endswith(".xlsx"):
        raise ValueError(f"unsupported wb-regional district path: {path}")
    district_key = path[len(prefix):-5].strip().lower()
    if not district_key:
        raise ValueError(f"unsupported wb-regional district path: {path}")
    return district_key


def _is_supply_calculation_registry_path(path: str) -> bool:
    return str(path or "").startswith(DEFAULT_SUPPLY_CALCULATIONS_PREFIX)


def _resolve_supply_calculation_registry_path(path: str) -> tuple[str, str]:
    if not _is_supply_calculation_registry_path(path):
        raise ValueError(f"unsupported supply calculation registry path: {path}")
    suffix = str(path)[len(DEFAULT_SUPPLY_CALCULATIONS_PREFIX):].strip("/")
    parts = suffix.split("/") if suffix else []
    if not parts or len(parts) > 2:
        raise ValueError(f"unsupported supply calculation registry path: {path}")
    record_id = urllib_parse.unquote(parts[0]).strip()
    if not record_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", record_id):
        raise ValueError("invalid supply calculation registry record_id")
    action = "detail"
    if len(parts) == 2:
        if parts[1] != "download":
            raise ValueError(f"unsupported supply calculation registry path: {path}")
        action = "download"
    return record_id, action


def _http_status_for_result(result: RegistryUploadResult) -> HTTPStatus:
    if result.status == "accepted":
        return HTTPStatus.OK

    if any("bundle_version already accepted" in error for error in result.validation_errors):
        return HTTPStatus.CONFLICT

    return HTTPStatus.UNPROCESSABLE_ENTITY


def _http_status_for_cost_price_result(result: CostPriceUploadResult) -> HTTPStatus:
    if result.status == "accepted":
        return HTTPStatus.OK

    if any("dataset_version already accepted" in error for error in result.validation_errors):
        return HTTPStatus.CONFLICT

    return HTTPStatus.UNPROCESSABLE_ENTITY


def _write_response_body(handler: BaseHTTPRequestHandler, body: bytes) -> None:
    try:
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):  # pragma: no cover - client disconnected after headers
        return


_PAGE_COMPOSITION_PAYLOAD_BYTES_MARKER = b'"payload_bytes":0'
_MAX_PAGE_COMPOSITION_BODY_BYTES = 128 * 1024 * 1024


def _encode_web_vitrina_page_composition_body(
    payload: Mapping[str, Any],
    *,
    dumps: Any = json.dumps,
) -> bytes:
    """Encode once, then patch the single bounded payload_bytes decimal in-place."""

    diagnostics = (
        (payload.get("meta") or {}).get("page_composition_diagnostics")
        if isinstance(payload.get("meta"), Mapping)
        else None
    )
    if not isinstance(diagnostics, Mapping) or diagnostics.get("payload_bytes") != 0:
        raise ValueError("page composition payload_bytes placeholder must be integer zero")
    body = dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    if len(body) > _MAX_PAGE_COMPOSITION_BODY_BYTES:
        raise ValueError("page composition response exceeds the bounded encoder limit")
    if body.count(_PAGE_COMPOSITION_PAYLOAD_BYTES_MARKER) != 1:
        raise ValueError("page composition payload_bytes marker must occur exactly once")

    final_length = len(body)
    for _ in range(8):
        candidate = len(body) - 1 + len(str(final_length))
        if candidate == final_length:
            break
        final_length = candidate
    else:  # pragma: no cover - decimal digit growth converges in at most two steps
        raise ValueError("page composition payload_bytes fixed point did not converge")

    body = body.replace(
        _PAGE_COMPOSITION_PAYLOAD_BYTES_MARKER,
        b'"payload_bytes":' + str(final_length).encode("ascii"),
        1,
    )
    if len(body) != final_length:
        raise ValueError("page composition payload_bytes fixed point is invalid")
    return body


def _bounded_http_timing_ms(value: float) -> float:
    return round(min(3_600_000.0, max(0.0, float(value))), 3)


def _web_vitrina_client_accepts_gzip(header: str) -> bool:
    explicit = None
    wildcard = False
    for item in str(header or "").split(","):
        parts = [part.strip().lower() for part in item.split(";")]
        coding = parts[0]
        if coding not in {"gzip", "*"}:
            continue
        quality = 1.0
        for parameter in parts[1:]:
            if parameter.startswith("q="):
                try:
                    quality = float(parameter[2:])
                except ValueError:
                    quality = 0.0
                break
        accepted = 0.0 < quality <= 1.0
        if coding == "gzip":
            explicit = accepted
        else:
            wildcard = accepted
    return explicit if explicit is not None else wildcard


def _write_web_vitrina_window_v3_prepared_response(
    handler: BaseHTTPRequestHandler,
    status: HTTPStatus,
    prepared: Any,
    *,
    request_started_perf: float,
) -> None:
    accepts_gzip = _web_vitrina_client_accepts_gzip(handler.headers.get("Accept-Encoding", ""))
    body = prepared.gzip_bytes if accepts_gzip else prepared.json_bytes
    handler.send_response(status.value)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "private, no-store")
    handler.send_header("Vary", "Accept-Encoding")
    if accepts_gzip:
        handler.send_header("Content-Encoding", "gzip")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Server-Timing", ", ".join((
        f"build;dur={_bounded_http_timing_ms(prepared.build_ms):.3f}",
        f"encode;dur={_bounded_http_timing_ms(prepared.encode_ms):.3f}",
        f"gzip;dur={_bounded_http_timing_ms(prepared.gzip_ms):.3f}",
    )))
    handler.end_headers()
    write_started_perf = time.perf_counter()
    disconnected = False
    try:
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):  # pragma: no cover - client disconnected
        disconnected = True
    print(json.dumps({
        "event": "web_vitrina_window_v3_http_response_v1",
        "kind": str(prepared.kind),
        "status": int(status.value),
        "request_ms": _bounded_http_timing_ms((time.perf_counter() - request_started_perf) * 1000),
        "build_ms": _bounded_http_timing_ms(prepared.build_ms),
        "encode_ms": _bounded_http_timing_ms(prepared.encode_ms),
        "gzip_ms": _bounded_http_timing_ms(prepared.gzip_ms),
        "write_ms": _bounded_http_timing_ms((time.perf_counter() - write_started_perf) * 1000),
        "logical_bytes": len(prepared.json_bytes),
        "wire_bytes": len(body),
        "disconnected": disconnected,
    }, ensure_ascii=False, separators=(",", ":"), sort_keys=True), file=sys.stderr, flush=True)


def _write_web_vitrina_page_composition_response(
    handler: BaseHTTPRequestHandler,
    status: HTTPStatus,
    payload: Mapping[str, Any],
    *,
    request_started_perf: float,
    build_ms: float,
    probe_shape: bool = False,
) -> None:
    encode_started_perf = time.perf_counter()
    encode_started_cpu = time.process_time()
    if status == HTTPStatus.OK:
        full_body = _encode_web_vitrina_page_composition_body(payload)
        if probe_shape:
            proof = build_web_vitrina_page_composition_probe(
                json.loads(full_body.decode("utf-8")),
                full_payload_bytes=full_body,
            )
            body = (
                json.dumps(
                    proof,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                + b"\n"
            )
        else:
            body = full_body
    else:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    encode_cpu_ms = _bounded_http_timing_ms((time.process_time() - encode_started_cpu) * 1000)
    encode_ms = _bounded_http_timing_ms((time.perf_counter() - encode_started_perf) * 1000)
    normalized_build_ms = _bounded_http_timing_ms(build_ms)

    handler.send_response(status.value)
    handler.send_header(
        "Content-Type",
        "application/json" if probe_shape else "application/json; charset=utf-8",
    )
    handler.send_header("Cache-Control", "private, no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header(
        "Server-Timing",
        f"build;dur={normalized_build_ms:.3f}, encode;dur={encode_ms:.3f}",
    )
    handler.end_headers()

    disconnected = False
    write_started_perf = time.perf_counter()
    try:
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):  # pragma: no cover - client disconnected
        disconnected = True
    write_ms = _bounded_http_timing_ms((time.perf_counter() - write_started_perf) * 1000)
    request_ms = _bounded_http_timing_ms((time.perf_counter() - request_started_perf) * 1000)
    event = {
        "event": "web_vitrina_http_response_v1",
        "route_kind": (
            "web_vitrina_page_composition_probe"
            if probe_shape
            else "web_vitrina_page_composition"
        ),
        "status": int(status.value),
        "request_ms": request_ms,
        "build_ms": normalized_build_ms,
        "encode_ms": encode_ms,
        "write_ms": write_ms,
        "encode_cpu_ms": encode_cpu_ms,
        "logical_bytes": len(body),
        "disconnected": disconnected,
    }
    if probe_shape:
        event["full_payload_bytes"] = len(full_body) if status == HTTPStatus.OK else 0
    print(
        json.dumps(event, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
        file=sys.stderr,
        flush=True,
    )


def _write_empty_private_response(
    handler: BaseHTTPRequestHandler,
    status: HTTPStatus,
) -> None:
    handler.send_response(status.value)
    handler.send_header("Cache-Control", "private, no-store")
    handler.send_header("Content-Length", "0")
    handler.end_headers()


def _write_json_response(
    handler: BaseHTTPRequestHandler,
    status: HTTPStatus,
    payload: Any,
    *,
    extra_headers: Mapping[str, str] | None = None,
) -> None:
    if _payload_is_sqlite_contention(payload):
        state = current_sqlite_contention_state()
        request_started_at = getattr(handler, "_sqlite_request_started_at", None)
        elapsed_ms = (
            max(0, int((time.monotonic() - request_started_at) * 1000))
            if isinstance(request_started_at, (int, float))
            else 0
        )
        wait_ms = int(state.wait_ms) if state is not None else elapsed_ms
        retries = int(state.retries) if state is not None else 0
        endpoint = urllib_parse.urlparse(str(getattr(handler, "path", "") or "")).path
        operation = str(getattr(handler, "command", "") or "")
        emit_controlled_contention_response_event(
            endpoint=endpoint,
            operation=operation,
            wait_ms=wait_ms,
            retries=retries,
        )
        status = HTTPStatus.SERVICE_UNAVAILABLE
        payload = {
            "contract_name": "wb_core_sqlite_contention_v1",
            "status": "retryable",
            "code": "sqlite_write_busy",
            "retryable": True,
            "pending": False,
            "message": (
                "Данные сейчас обновляются другим процессом. "
                "Повторите действие: незавершённые изменения не были применены."
            ),
            "operation": endpoint,
            "waited_ms": wait_ms,
            "retry_count": retries,
            "retry_after_ms": 1_500,
        }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    handler.send_response(status.value)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    # Compress large data reads only. Do not change mutations, downloads,
    # auth/session replies, signed receipts or custom transport writers.
    if (len(body) >= 16 * 1024 and status == HTTPStatus.OK
            and getattr(handler, "command", None) == "GET"
            and not any(k.lower() in {"content-encoding", "vary", "content-length"} for k in (extra_headers or {}))
            and urllib_parse.urlparse(handler.path).path in {
                DEFAULT_SHEET_FEEDBACKS_LOCAL_PATH, DEFAULT_WB_SUPPLIES_PATH,
                DEFAULT_WB_REGIONAL_STATUS_PATH, DEFAULT_SHEET_WB_FINANCE_REPORT_PATH,
                DEFAULT_SHEET_WB_FINANCE_DAILY_PATH, DEFAULT_SHEET_PLAN_REPORT_PATH,
                DEFAULT_PARTNER_REPORT_OPTIONS_PATH, DEFAULT_INVENTORY_PLANNING_PATH,
                DEFAULT_WAREHOUSES_PATH, "/v1/sheet-vitrina-v1/operations",
                *(DEFAULT_WAREHOUSES_PREFIX + suffix for suffix in ("production", "china_to_ff", "ff", "ff_to_wb", "wb", "wb_acceptance_discrepancy")),
            }):
        handler.send_header("Vary", "Accept-Encoding")
        if _web_vitrina_client_accepts_gzip(handler.headers.get("Accept-Encoding", "")):
            body = gzip.compress(body, compresslevel=3, mtime=0)
            handler.send_header("Content-Encoding", "gzip")
    if status == HTTPStatus.SERVICE_UNAVAILABLE and isinstance(payload, Mapping):
        if str(payload.get("code") or "") == "sqlite_write_busy":
            handler.send_header("Retry-After", "2")
    if status == HTTPStatus.LOCKED and isinstance(payload, Mapping):
        if str(payload.get("code") or "") == "business_data_maintenance":
            handler.send_header("Retry-After", "5")
    handler.send_header("Content-Length", str(len(body)))
    for key, value in dict(extra_headers or {}).items():
        handler.send_header(str(key), str(value))
    handler.end_headers()
    _write_response_body(handler, body)


def _write_etag_json_response(
    handler: BaseHTTPRequestHandler,
    status: HTTPStatus,
    payload: Any,
) -> None:
    etag = str(payload.get("etag") or "") if isinstance(payload, Mapping) else ""
    if etag and str(handler.headers.get("If-None-Match") or "").strip() == etag:
        handler.send_response(HTTPStatus.NOT_MODIFIED.value)
        handler.send_header("ETag", etag)
        handler.send_header("Cache-Control", "private, no-cache")
        handler.end_headers()
        return
    headers = {"Cache-Control": "private, no-cache"}
    if etag:
        headers["ETag"] = etag
    _write_json_response(handler, status, payload, extra_headers=headers)


def _payload_is_sqlite_contention(payload: Any) -> bool:
    if isinstance(payload, Mapping):
        if is_sqlite_contention_error(payload.get("error")):
            return True
        if is_sqlite_contention_error(payload.get("message")):
            return True
        if str(payload.get("code") or "") in {
            "sqlite_contention_exhausted",
            "sqlite_write_busy",
        }:
            return True
        return False
    return is_sqlite_contention_error(payload)


def _request_origin(handler: BaseHTTPRequestHandler) -> str:
    forwarded_proto = str(handler.headers.get("X-Forwarded-Proto", "") or "").strip()
    forwarded_host = str(handler.headers.get("X-Forwarded-Host", "") or "").strip()
    host = forwarded_host or str(handler.headers.get("Host", "") or "").strip()
    if not host:
        server_host, server_port = handler.server.server_address[:2]
        host = f"{server_host}:{server_port}"
    scheme = forwarded_proto or ("http" if host.startswith(("127.0.0.1", "localhost")) else "https")
    return f"{scheme}://{host}"


def _write_html_response(
    handler: BaseHTTPRequestHandler,
    status: HTTPStatus,
    body_text: str,
) -> None:
    parsed_path = urllib_parse.urlparse(
        str(getattr(handler, "path", "") or "")
    ).path
    if status == HTTPStatus.OK:
        if parsed_path != DEFAULT_WEB_AUTH_LOGIN_PATH:
            body_text = _inject_business_data_write_barrier_ui(body_text)
    body = body_text.encode("utf-8")
    handler.send_response(status.value)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    # WebCore embeds its own sections. The login form only needs inline CSS.
    is_login = parsed_path == DEFAULT_WEB_AUTH_LOGIN_PATH
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "SAMEORIGIN")
    handler.send_header("Referrer-Policy", "no-referrer" if is_login else "same-origin")
    handler.send_header(
        "Content-Security-Policy",
        "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'self'"
        if is_login else "frame-ancestors 'self'; base-uri 'self'",
    )
    if is_login or parsed_path == DEFAULT_SHEET_WEB_VITRINA_UI_PATH or status != HTTPStatus.OK:
        handler.send_header("Cache-Control", "private, no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    _write_response_body(handler, body)


def _barrier_runtime_dir(handler: BaseHTTPRequestHandler) -> Path:
    entrypoint = getattr(handler, "runtime_entrypoint", None)
    runtime = getattr(entrypoint, "runtime", None)
    runtime_dir = getattr(runtime, "runtime_dir", None)
    if runtime_dir is None:
        raise RuntimeError("registry runtime directory is unavailable")
    return Path(runtime_dir).resolve()


def _public_business_data_write_barrier_status(
    handler: BaseHTTPRequestHandler,
) -> dict[str, Any]:
    try:
        status = barrier_status(_barrier_runtime_dir(handler))
    except Exception as exc:
        status = {
            "schema_version": "business_data_write_barrier_v1",
            "status": "invalid_fail_closed",
            "active": True,
            "phase": "invalid",
            "window_id": "",
            "window_kind": "unknown",
            "hold_confirmed": False,
            "message": (
                "Техническое обслуживание: изменения временно заблокированы, "
                "пока состояние защитного барьера не подтверждено."
            ),
            "error": str(exc),
        }
    return {
        "contract_name": "wb_core_business_data_write_barrier_v1",
        "status": str(status.get("status") or "invalid_fail_closed"),
        "active": bool(status.get("active")),
        "phase": str(status.get("phase") or "invalid"),
        "window_id": str(status.get("window_id") or ""),
        "window_kind": str(status.get("window_kind") or ""),
        "hold_confirmed": bool(status.get("hold_confirmed")),
        "started_at": str(status.get("started_at") or ""),
        "message": str(status.get("message") or ""),
    }


def _ensure_business_data_write_allowed(
    handler: BaseHTTPRequestHandler,
    path: str,
) -> bool:
    if getattr(handler, "_maintenance_admission", None) is not None:
        return True
    status = _public_business_data_write_barrier_status(handler)
    if not status["active"]:
        from packages.application.business_data_procedure_admission import admitted_write
        admission = admitted_write(_barrier_runtime_dir(handler))
        try:
            admission.__enter__()
        except Exception:
            status = _public_business_data_write_barrier_status(handler)
            if not status["active"]:
                status = {**status, "active": True, "phase": "invalid", "status": "invalid_fail_closed",
                          "message": "Режим обслуживания: допуск к записи не подтверждён"}
        else:
            handler._maintenance_admission = admission
            return True
    request_id = str(
        handler.headers.get("X-Request-ID", "") or f"wbcore-{uuid4().hex}"
    ).strip()[:160]
    remote_address = ""
    client_address = getattr(handler, "client_address", None)
    if isinstance(client_address, tuple) and client_address:
        remote_address = str(client_address[0] or "")
    audit_result: dict[str, Any]
    try:
        audit_result = audit_blocked_request(
            _barrier_runtime_dir(handler),
            method=str(getattr(handler, "command", "") or ""),
            path=path,
            actor=_current_web_user_config_key(handler),
            request_id=request_id,
            remote_address=remote_address,
        )
    except Exception:
        audit_result = {"audited": False}
    _write_json_response(
        handler,
        HTTPStatus.LOCKED,
        {
            **status,
            "status": "blocked",
            "code": "business_data_maintenance",
            "retryable": True,
            "request_id": request_id,
            "attempt_audited": bool(audit_result.get("audited")),
        },
    )
    return False


def _inject_business_data_write_barrier_ui(
    body_text: str,
    *,
    poll_interval_ms: int = 15_000,
    request_timeout_ms: int = 5_000,
    max_backoff_ms: int = 60_000,
    hidden_poll_interval_ms: int = 60_000,
    expose_test_api: bool = False,
) -> str:
    if "</body>" not in body_text.lower() or 'id="wbCoreMaintenanceBarrierStyle"' in body_text:
        return body_text
    poll_interval_ms = max(1, int(poll_interval_ms))
    request_timeout_ms = max(1, int(request_timeout_ms))
    max_backoff_ms = max(poll_interval_ms, int(max_backoff_ms))
    hidden_poll_interval_ms = max(poll_interval_ms, int(hidden_poll_interval_ms))
    endpoint = json.dumps(
        DEFAULT_BUSINESS_DATA_WRITE_BARRIER_PATH,
        ensure_ascii=False,
    )
    expose_test_api_js = "true" if expose_test_api else "false"
    injection = f"""
<style id="wbCoreMaintenanceBarrierStyle">
  #wbCoreMaintenanceBarrier {{
    position: fixed; inset: 0 0 auto 0; z-index: 2147483647;
    padding: 6px 14px;
    font: 500 13px/1.4 system-ui, sans-serif; text-align: center;
  }}
  #wbCoreMaintenanceBarrier[data-tone="warning"] {{
    background: #fffbeb; color: #92400e; border-bottom: 1px solid #facc15;
  }}
  #wbCoreMaintenanceBarrier[data-tone="danger"] {{
    background: #fffbeb; color: #92400e; border-bottom: 1px solid #facc15;
  }}
  body.wb-core-maintenance-held {{ padding-top: var(--wb-core-maintenance-height, 0px) !important; }}
  [data-wb-core-maintenance-disabled="1"] {{
    cursor: not-allowed !important; opacity: .55 !important;
    pointer-events: none !important;
  }}
</style>
<div id="wbCoreMaintenanceBarrier" role="status" aria-live="polite" hidden></div>
<script>
(() => {{
  const endpoint = {endpoint};
  const pollIntervalMs = {poll_interval_ms};
  const requestTimeoutMs = {request_timeout_ms};
  const maxBackoffMs = {max_backoff_ms};
  const hiddenPollIntervalMs = {hidden_poll_interval_ms};
  const banner = document.getElementById("wbCoreMaintenanceBarrier");
  let confirmedStatus = null;
  let blocked = false;
  let inFlight = false;
  let requestSequence = 0;
  let lastCommittedSequence = 0;
  let consecutiveFailures = 0;
  let timer = null;
  let controller = null;
  let alive = true;
  const ancestorListeners = [];
  let frameSuspended = false;
  let frameNeedsConfirmation = false;
  let frameGeneration = 0;
  const frameObservers = [];
  const frameOwners = [];
  // Visual ownership is independent of local write protection. A same-origin
  // injected ancestor must prove it is actually displaying its connected bar.
  const showing = () => alive && blocked && banner.isConnected && !banner.hidden
    && !document.hidden && banner.getClientRects().length > 0;
  window.__wbCoreMaintenanceVisual = {{schema: 1, banner, showing}};
  const ancestorShowing = () => {{
    let ancestor = window;
    while (ancestor !== ancestor.parent) {{
      try {{
        ancestor = ancestor.parent;
        const owner = ancestor.__wbCoreMaintenanceVisual;
        if (owner && owner.schema === 1 && owner.banner === ancestor.document.getElementById("wbCoreMaintenanceBarrier")
            && typeof owner.showing === "function" && owner.showing()) return true;
      }} catch (_) {{ return false; }}
    }}
    return false;
  }};
  const syncVisual = () => {{
    const visible = blocked && !ancestorShowing();
    banner.hidden = !visible;
    document.body.classList.toggle("wb-core-maintenance-held", visible);
    document.body.style.setProperty("--wb-core-maintenance-height", visible ? banner.getBoundingClientRect().height + "px" : "0px");
    window.dispatchEvent(new Event("wb-core-maintenance-visual"));
  }};
  const connectAncestors = () => {{
    let ancestor = window;
    while (ancestor !== ancestor.parent) {{
      try {{
        ancestor = ancestor.parent;
        ancestor.addEventListener("wb-core-maintenance-visual", syncVisual);
        if (!ancestorListeners.includes(ancestor)) ancestorListeners.push(ancestor);
      }} catch (_) {{ break; }}
    }}
  }};
  connectAncestors();
  const bannerResize = new ResizeObserver(() => {{
    document.body.style.setProperty("--wb-core-maintenance-height", banner.hidden ? "0px" : banner.getBoundingClientRect().height + "px");
  }});
  bannerResize.observe(banner);
  const controls = () => Array.from(document.querySelectorAll(
    '[data-wb-core-write], form[method="post" i] button, form[method="post" i] input, form[method="post" i] textarea'
  )).filter((element) => {{
    const form = element.closest("form");
    if (!form) return true;
    const action = new URL(form.action || location.href, location.href).pathname;
    return !["/login", "/logout"].includes(action);
  }});

  const normalize = (payload) => {{
    if (!payload || payload.contract_name !== "wb_core_business_data_write_barrier_v1") {{
      return null;
    }}
    if (typeof payload.active !== "boolean") return null;
    const status = String(payload.status || "");
    const phase = String(payload.phase || "");
    if (payload.active) {{
      if (status === "invalid_fail_closed" && phase === "invalid") {{
        return {{active: true, tone: "warning", message: String(payload.message || "")}};
      }}
      if (status !== "active" || !["acquiring", "held", "restoring"].includes(phase)) {{
        return null;
      }}
      return {{active: true, tone: "warning", message: String(payload.message || "")}};
    }}
    if (status !== "inactive" || !["inactive", "released"].includes(phase)) {{
      return null;
    }}
    return {{active: false, tone: "", message: ""}};
  }};

  const syncControls = () => {{
    controls().forEach((element) => {{
      if (blocked) element.dataset.wbCoreMaintenanceDisabled = "1";
      else delete element.dataset.wbCoreMaintenanceDisabled;
    }});
  }};

  const commit = (status, sequence) => {{
    if (!status || sequence < lastCommittedSequence) return false;
    lastCommittedSequence = sequence;
    confirmedStatus = status;
    frameNeedsConfirmation = frameSuspended;
    blocked = status.active || frameNeedsConfirmation;
    if (blocked) {{
      banner.dataset.tone = status.tone;
      banner.textContent = status.message || (
        status.tone === "danger"
          ? "Техническое обслуживание: состояние защиты не подтверждено, изменения временно заблокированы."
          : "Режим обслуживания — доступен только просмотр. Изменения данных и запуск обработок временно отключены"
      );
    }} else {{
      delete banner.dataset.tone;
      banner.textContent = "";
    }}
    syncControls();
    syncVisual();
    return true;
  }};

  const schedule = (delayMs) => {{
    if (timer !== null) window.clearTimeout(timer);
    timer = null;
    if (!alive || frameSuspended) return;
    const delay = document.hidden ? hiddenPollIntervalMs : delayMs;
    timer = window.setTimeout(() => {{
      timer = null;
      refresh();
    }}, delay);
  }};

  const refresh = async () => {{
    updateFrameVisibility();
    if (!alive || frameSuspended || inFlight) return false;
    if (document.hidden) {{
      schedule(hiddenPollIntervalMs);
      return false;
    }}
    inFlight = true;
    const sequence = ++requestSequence;
    const generation = frameGeneration;
    const requestController = new AbortController();
    controller = requestController;
    const timeout = window.setTimeout(
      () => requestController.abort(),
      requestTimeoutMs
    );
    let committed = false;
    try {{
      const response = await fetch(endpoint, {{
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
        signal: requestController.signal
      }});
      if (!response.ok) throw new Error("maintenance status unavailable");
      const status = normalize(await response.json());
      if (!status) throw new Error("invalid maintenance status response");
      if (generation === frameGeneration && !frameSuspended && alive) committed = commit(status, sequence);
      if (committed) consecutiveFailures = 0;
    }} catch (_) {{
      consecutiveFailures = Math.min(consecutiveFailures + 1, 3);
    }} finally {{
      window.clearTimeout(timeout);
      if (controller === requestController) controller = null;
      inFlight = false;
      const retryDelay = committed
        ? pollIntervalMs
        : Math.min(maxBackoffMs, pollIntervalMs * (2 ** consecutiveFailures));
      schedule(generation !== frameGeneration && frameNeedsConfirmation ? 0 : retryDelay);
    }}
    return committed;
  }};

  // CSS-hidden embedded pages do not get visibilitychange. Only suspend
  // when a same-origin embedding chain proves it is hidden; inaccessible
  // parents retain the ordinary polling and server-authoritative guards.
  const hiddenEmbedding = () => {{
    let child = window;
    while (child !== child.parent) {{
      try {{
        const frame = child.frameElement;
        if (!frame) return false;
        const owner = child.parent;
        const style = owner.getComputedStyle(frame);
        if (!frame.getClientRects().length || ["hidden", "collapse"].includes(style.visibility)) return true;
        child = owner;
      }} catch (_) {{ return false; }}
    }}
    return false;
  }};
  const updateFrameVisibility = () => {{
    const hidden = hiddenEmbedding();
    if (hidden === frameSuspended) return;
    frameSuspended = hidden;
    frameGeneration += 1;
    // A formerly inactive status is stale after suspension. Errors and old
    // in-flight replies cannot reopen writes on the newly visible frame.
    frameNeedsConfirmation = true;
    blocked = true;
    banner.dataset.tone = "warning";
    banner.textContent = confirmedStatus && confirmedStatus.active
      ? confirmedStatus.message : "Проверяем состояние защиты. Изменения временно заблокированы.";
    syncControls();
    syncVisual();
    if (timer !== null) {{ window.clearTimeout(timer); timer = null; }}
    if (controller !== null) controller.abort();
    if (!hidden && alive) schedule(0);
  }};
  const disconnectFrameVisibility = () => {{
    frameObservers.forEach((observer) => observer.disconnect());
    frameObservers.length = 0;
    frameOwners.forEach((owner) => owner.removeEventListener("resize", updateFrameVisibility));
    frameOwners.length = 0;
  }};
  const connectFrameVisibility = () => {{
    disconnectFrameVisibility();
    let child = window;
    while (child !== child.parent) {{
      try {{
        const frame = child.frameElement;
        if (!frame) break;
        const owner = child.parent;
        const mutation = new MutationObserver(updateFrameVisibility);
        for (let node = frame; node; node = node.parentElement) {{
          mutation.observe(node, {{attributes: true, attributeFilter: ["hidden", "class", "style"]}});
        }}
        const resize = new ResizeObserver(updateFrameVisibility);
        resize.observe(frame);
        frameObservers.push(mutation, resize);
        owner.addEventListener("resize", updateFrameVisibility);
        frameOwners.push(owner);
        child = owner;
      }} catch (_) {{ break; }}
    }}
    updateFrameVisibility();
  }};

  const blockInteraction = (event) => {{
    if (!blocked) return;
    const target = event.target instanceof Element
      ? event.target.closest('[data-wb-core-maintenance-disabled="1"]')
      : null;
    if (!target) return;
    event.preventDefault();
    event.stopImmediatePropagation();
  }};
  ["click", "dblclick", "beforeinput", "change", "keydown"].forEach((name) => {{
    document.addEventListener(name, blockInteraction, true);
  }});
  document.addEventListener("submit", (event) => {{
    const method = String(event.target && event.target.method || "get").toLowerCase();
    if (blocked && method !== "get") {{
      event.preventDefault();
      event.stopImmediatePropagation();
    }}
  }}, true);

  const observer = new MutationObserver((mutations) => {{
    if (mutations.some((mutation) => mutation.addedNodes.length > 0)) syncControls();
  }});
  observer.observe(document.body, {{childList: true, subtree: true}});
  document.addEventListener("visibilitychange", () => {{
    syncVisual();
    if (timer !== null) {{
      window.clearTimeout(timer);
      timer = null;
    }}
    if (document.hidden) {{
      if (controller !== null) controller.abort();
      schedule(hiddenPollIntervalMs);
    }} else {{
      refresh();
    }}
  }});
  window.addEventListener("pagehide", () => {{
    alive = false;
    window.dispatchEvent(new Event("wb-core-maintenance-visual"));
    ancestorListeners.forEach((owner) => owner.removeEventListener("wb-core-maintenance-visual", syncVisual));
    ancestorListeners.length = 0;
    bannerResize.disconnect();
    disconnectFrameVisibility();
    if (timer !== null) window.clearTimeout(timer);
    if (controller !== null) controller.abort();
    observer.disconnect();
  }});
  window.addEventListener("pageshow", (event) => {{
    if (!event.persisted) return;
    alive = true;
    connectAncestors();
    connectFrameVisibility();
    bannerResize.observe(banner);
    observer.observe(document.body, {{childList: true, subtree: true}});
    syncVisual();
    refresh();
  }});

  if ({expose_test_api_js}) {{
    window.__wbCoreMaintenanceBarrierTest = {{
      commit: (payload, sequence) => {{
        const status = normalize(payload);
        return status ? commit(status, sequence) : false;
      }},
      refresh,
      snapshot: () => ({{
        blocked,
        confirmed: confirmedStatus === null ? null : confirmedStatus.active,
        inFlight,
        requestSequence,
        lastCommittedSequence,
        consecutiveFailures,
        frameSuspended,
        frameNeedsConfirmation
      }})
    }};
  }}

  connectFrameVisibility();
  refresh();
}})();
</script>
"""
    index = body_text.lower().rfind("</body>")
    return body_text[:index] + injection + body_text[index:]


def _write_text_response(
    handler: BaseHTTPRequestHandler,
    status: HTTPStatus,
    body_text: str,
    *,
    filename: str | None = None,
    as_attachment: bool = False,
) -> None:
    body = body_text.encode("utf-8")
    handler.send_response(status.value)
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    if filename:
        handler.send_header("Content-Disposition", _build_content_disposition(
            "attachment" if as_attachment else "inline",
            filename,
        ))
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    _write_response_body(handler, body)


def _write_binary_response(
    handler: BaseHTTPRequestHandler,
    status: HTTPStatus,
    body: bytes,
    *,
    content_type: str,
    filename: str | None = None,
    as_attachment: bool = False,
    headers: Mapping[str, str] | None = None,
) -> None:
    handler.send_response(status.value)
    handler.send_header("Content-Type", content_type)
    if filename:
        handler.send_header("Content-Disposition", _build_content_disposition(
            "attachment" if as_attachment else "inline",
            filename,
        ))
    for name, value in (headers or {}).items():
        handler.send_header(str(name), str(value))
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    _write_response_body(handler, body)


def _web_auth_config() -> dict[str, Any]:
    username = str(os.environ.get("WB_CORE_WEB_AUTH_USERNAME", "") or "").strip()
    password_hash = str(os.environ.get("WB_CORE_WEB_AUTH_PASSWORD_HASH", "") or "").strip()
    supplier_username = str(os.environ.get("WB_CORE_SUPPLIER_AUTH_USERNAME", "") or "").strip()
    supplier_password_hash = str(os.environ.get("WB_CORE_SUPPLIER_AUTH_PASSWORD_HASH", "") or "").strip()
    supplier_display_name = str(os.environ.get("WB_CORE_SUPPLIER_AUTH_DISPLAY_NAME", "") or "").strip()
    session_secret = str(os.environ.get("WB_CORE_WEB_AUTH_SESSION_SECRET", "") or "").strip()
    required = _truthy_env("WB_CORE_WEB_AUTH_REQUIRED")
    max_age = _safe_positive_int(
        os.environ.get("WB_CORE_WEB_AUTH_SESSION_MAX_AGE_SECONDS"),
        WEB_AUTH_DEFAULT_MAX_AGE_SECONDS,
    )
    enabled = bool(username and password_hash and session_secret)
    supplier_enabled = bool(supplier_username and supplier_password_hash and session_secret)
    configured = enabled or not required
    operator_sections = _configured_bootstrap_operator_sections(username)
    return {
        "enabled": enabled,
        "configured": configured,
        "required": required,
        "username": username,
        "password_hash": password_hash,
        "operator": {
            "username": username,
            "password_hash": password_hash,
            "role": WEB_AUTH_ROLE_ADMIN,
            "display_name": username,
            "allowed_sections": operator_sections,
        },
        "supplier": {
            "enabled": supplier_enabled,
            "username": supplier_username,
            "password_hash": supplier_password_hash,
            "role": WEB_AUTH_ROLE_SUPPLIER,
            "display_name": supplier_display_name or supplier_username,
        },
        "session_secret": session_secret,
        "max_age": max_age,
    }


def _configured_bootstrap_operator_sections(username: str) -> list[str]:
    defaults = _default_allowed_sections_for_role(WEB_AUTH_ROLE_ADMIN)
    try:
        access = load_finance_bootstrap_access()
    except FinanceBootstrapAccessUnavailable:
        return defaults
    if access is None or access.username != normalize_finance_bootstrap_username(username):
        return defaults
    return list(expand_finance_capability_hierarchy([*defaults, access.capability]))


def _ensure_web_auth(handler: BaseHTTPRequestHandler, parsed: urllib_parse.ParseResult) -> bool:
    # BaseHTTPRequestHandler can serve multiple keep-alive requests. Only the
    # verified identity of this request may be reused for grants and storage keys.
    handler._web_auth_request_active = _is_personal_config_identity_request(handler, parsed)
    handler.__dict__.pop("_web_request_user", None)
    config = _web_auth_config()
    if not config["configured"]:
        _write_auth_setup_error(handler, parsed.path)
        return False
    if not config["enabled"]:
        return _ensure_personal_config_principal(handler, parsed)
    user = _authenticated_web_user(handler, config)
    if user:
        if _user_can_access_path(user, parsed.path, query=parsed.query):
            return _ensure_personal_config_principal(handler, parsed)
        _write_auth_forbidden(handler, parsed.path)
        return False
    if _is_json_route(parsed.path, handler):
        _write_json_response(
            handler,
            HTTPStatus.UNAUTHORIZED,
            {
                "error": "authentication_required",
                "login_url": DEFAULT_WEB_AUTH_LOGIN_PATH,
            },
        )
        return False
    location = DEFAULT_WEB_AUTH_LOGIN_PATH
    next_path = parsed.path + (("?" + parsed.query) if parsed.query else "")
    if next_path and next_path != DEFAULT_WEB_AUTH_LOGIN_PATH:
        location += "?" + urllib_parse.urlencode({"next": next_path})
    _write_redirect_response(handler, HTTPStatus.SEE_OTHER, location)
    return False


def _is_personal_config_identity_request(handler: BaseHTTPRequestHandler, parsed: urllib_parse.ParseResult) -> bool:
    return parsed.path in {
        METRIC_DIRECTORY_PATH, NOTIFICATION_PREFS_PATH,
        DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH,
        DEFAULT_SKU_MANAGEMENT_PATH, DEFAULT_SKU_MANAGEMENT_SETTINGS_PATH,
        DEFAULT_SKU_INVENTORY_BALANCE_PATH, DEFAULT_SKU_INVENTORY_BALANCE_SETTINGS_PATH,
    } and getattr(handler, "command", "") in {"GET", "POST"}


def _ensure_personal_config_principal(handler: BaseHTTPRequestHandler, parsed: urllib_parse.ParseResult) -> bool:
    # Optional browser precondition; old HTTP clients retain their contract.
    # The caller-supplied value never selects a user or grants access.
    if not _is_personal_config_identity_request(handler, parsed):
        return True
    expected = handler.headers.get("X-WebCore-User-Config-Key")
    if expected is None or hmac.compare_digest(str(expected).encode("utf-8"), _current_web_user_config_key(handler).encode("utf-8")):
        return True
    _write_json_response(handler, HTTPStatus.PRECONDITION_FAILED, {
        "error": "user_config_principal_changed",
        "message": "Учётная запись изменилась. Обновите страницу перед работой с настройками.",
    })
    return False


def _ensure_operator_role(handler: BaseHTTPRequestHandler, path: str) -> bool:
    config = _web_auth_config()
    if not config["enabled"]:
        return True
    user = _authenticated_web_user(handler, config)
    if user and _user_can_access_path(user, path):
        return True
    _write_auth_forbidden(handler, path)
    return False


def _ensure_supply_operator_role(handler: BaseHTTPRequestHandler, path: str) -> bool:
    config = _web_auth_config()
    if not config["enabled"]:
        return True
    user = _authenticated_web_user(handler, config)
    if user and _user_has_section_access(user, WEB_AUTH_SECTION_SUPPLY):
        return True
    _write_auth_forbidden(handler, path)
    return False


def _ensure_admin_role(handler: BaseHTTPRequestHandler, path: str) -> bool:
    return _ensure_manage_users_access(handler, path)


def _ensure_manage_users_access(handler: BaseHTTPRequestHandler, path: str) -> bool:
    config = _web_auth_config()
    if not config["enabled"]:
        return True
    user = _authenticated_web_user(handler, config)
    if user and _user_can_manage_users(user):
        return True
    _write_auth_forbidden(handler, path)
    return False


def _ensure_feedback_capability(handler: BaseHTTPRequestHandler, path: str, capability: str) -> bool:
    config = _web_auth_config()
    if not config["enabled"]:
        return True
    user = _authenticated_web_user(handler, config)
    if user and _user_has_section_access(user, capability):
        return True
    _write_auth_forbidden(handler, path)
    return False


def _handle_buyer_support_pilot_post(handler: BaseHTTPRequestHandler, parsed: Any,
                                    entrypoint: RegistryUploadHttpEntrypoint) -> None:
    """Session-scoped, bounded commands; browser cannot select cabinet or actor."""
    action = parsed.path.rsplit("/", 1)[-1]
    fields = {
        "refresh": {"kind", "item_id", "request_id"},
        "propose": {"kind", "item_id", "chat_id", "expected_context_version", "request_id"},
        "send": {"draft_id", "expected_context_version", "request_id", "confirmed"},
        "claim": {"draft_id", "claim_id", "action", "expected_context_version", "expected_claim_version", "request_id", "confirmed", "text_basis_confirmed"},
        "reconcile": {"operation_id", "request_id"},
    }
    if action not in fields:
        _write_json_response(handler, HTTPStatus.NOT_FOUND, {"error": "buyer_support_route_not_found"})
        return
    auth = _web_auth_config()
    if not auth["enabled"] or not _authenticated_web_user(handler, auth):
        _write_json_response(handler, HTTPStatus.UNAUTHORIZED, {"error": "buyer_support_session_required"})
        return
    if not _ensure_feedback_capability(handler, parsed.path, WEB_AUTH_SECTION_FEEDBACKS):
        return
    content_type = str(handler.headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
    origin = str(handler.headers.get("Origin", "")).rstrip("/")
    site = str(handler.headers.get("Sec-Fetch-Site", "")).lower()
    if (content_type != "application/json" or handler.headers.get("X-WB-Buyer-Support-CSRF") != "1"
            or (origin and not hmac.compare_digest(origin, _request_origin(handler).rstrip("/")))
            or site in {"cross-site", "same-site"}):
        _write_json_response(handler, HTTPStatus.FORBIDDEN, {"error": "csrf_failed", "code": "csrf_failed"})
        return
    try:
        body = _load_request_payload(handler, max_request_bytes=8192)
        if parsed.query or set(body) - fields[action]:
            raise ValueError("invalid fields")
        if action in {"send", "claim"} and body.get("confirmed") is not True:
            _write_json_response(handler, HTTPStatus.UNPROCESSABLE_ENTITY,
                                 {"error": "confirmation_required", "code": "confirmation_required"})
            return
        if action == "claim" and body.get("text_basis_confirmed") is not True:
            _write_json_response(handler, HTTPStatus.UNPROCESSABLE_ENTITY,
                                 {"error": "text_basis_confirmation_required", "code": "text_basis_confirmation_required"})
            return
        cabinet = os.environ.get("WB_BUYER_SUPPORT_CABINET_ID", "").strip()
        payload = getattr(entrypoint.buyer_support_pilot, action)(
            cabinet, **body, actor=_current_web_user_actor(handler))
        if action in {'send','claim','reconcile'} and payload.get('operation_id'):
            payload=entrypoint._feedback_operator_result(payload,'buyer_support',payload['operation_id'],_current_web_user_actor(handler))
    except BuyerSupportPilotError as exc:
        error_payload = {"error": exc.code, "code": exc.code}
        # These gates run before request reservation or any provider/WB attempt.
        if exc.code in {"provider_not_configured", "wb_not_configured", "pilot_rate_class_not_supported"}:
            error_payload.update(not_accepted=True, write_attempted=False, request_id=body.get("request_id"))
        _write_json_response(handler, HTTPStatus(exc.http_status), error_payload)
        return
    except FfPoolSurfaceError:
        _write_json_response(handler, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "request_too_large"})
        return
    except (ValueError, TypeError):
        _write_json_response(handler, HTTPStatus.UNPROCESSABLE_ENTITY, {"error": "invalid_buyer_support_command"})
        return
    except Exception:
        _write_json_response(handler, HTTPStatus.SERVICE_UNAVAILABLE, {"error": "buyer_support_command_unavailable"})
        return
    _write_json_response(handler, HTTPStatus.OK, payload, extra_headers={"Cache-Control": "private, no-store"})


def _ensure_autoanswers_csrf(handler: BaseHTTPRequestHandler, path: str) -> bool:
    """Require an unforgeable JSON fetch marker and reject cross-site browser requests."""

    content_type = str(handler.headers.get("Content-Type", "") or "").split(";", 1)[0].strip().lower()
    marker = str(handler.headers.get("X-WB-Autoanswers-CSRF", "") or "").strip()
    origin = str(handler.headers.get("Origin", "") or "").strip().rstrip("/")
    request_origin = _request_origin(handler).rstrip("/")
    fetch_site = str(handler.headers.get("Sec-Fetch-Site", "") or "").strip().lower()
    valid = (
        content_type == "application/json"
        and marker == "1"
        and (not origin or hmac.compare_digest(origin, request_origin))
        and fetch_site not in {"cross-site", "same-site"}
    )
    if valid:
        return True
    _write_json_response(
        handler,
        HTTPStatus.FORBIDDEN,
        {"error": "autoanswers CSRF validation failed", "code": "csrf_failed", "path": path},
    )
    return False


def _ensure_web_vitrina_performance_same_origin(
    handler: BaseHTTPRequestHandler,
) -> bool:
    """Keep RUM authenticated and same-origin without expanding auth semantics."""

    content_type = str(handler.headers.get("Content-Type", "") or "").split(";", 1)[0].strip().lower()
    marker = str(handler.headers.get("X-WB-Web-Vitrina-Performance", "") or "").strip()
    origin = str(handler.headers.get("Origin", "") or "").strip().rstrip("/")
    request_origin = _request_origin(handler).rstrip("/")
    fetch_site = str(handler.headers.get("Sec-Fetch-Site", "") or "").strip().lower()
    valid = (
        content_type == "application/json"
        and marker == "1"
        and bool(origin)
        and hmac.compare_digest(origin, request_origin)
        and fetch_site not in {"cross-site", "same-site"}
    )
    if valid:
        return True
    _write_json_response(
        handler,
        HTTPStatus.FORBIDDEN,
        {"error": "web-vitrina performance same-origin validation failed", "code": "same_origin_failed"},
        extra_headers={"Cache-Control": "private, no-store"},
    )
    return False


class _WebVitrinaPerformanceRequestTooLarge(ValueError):
    pass


def _load_web_vitrina_performance_payload(
    handler: BaseHTTPRequestHandler,
) -> Mapping[str, Any]:
    raw_length = handler.headers.get("Content-Length", "").strip()
    if not raw_length:
        raise ValueError("performance request body is required")
    try:
        content_length = int(raw_length)
    except ValueError as exc:
        raise ValueError("performance Content-Length must be integer") from exc
    if content_length <= 0:
        raise ValueError("performance request body must not be empty")
    if content_length > WEB_VITRINA_PERFORMANCE_MAX_REQUEST_BYTES:
        raise _WebVitrinaPerformanceRequestTooLarge(
            "performance request exceeds the 4 KiB limit"
        )
    raw_body = handler.rfile.read(content_length)
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("performance request must be valid UTF-8 JSON") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("performance request must be a JSON object")
    return payload


def _ensure_ff_pool_csrf(handler: BaseHTTPRequestHandler, path: str, *, allowed_content_types=None) -> bool:
    """Require an explicit same-origin marker for every FF facility/pool mutation."""

    content_type = str(handler.headers.get("Content-Type", "") or "").split(";", 1)[0].strip().lower()
    marker = str(handler.headers.get("X-WB-FF-Pool-CSRF", "") or "").strip()
    origin = str(handler.headers.get("Origin", "") or "").strip().rstrip("/")
    request_origin = _request_origin(handler).rstrip("/")
    fetch_site = str(handler.headers.get("Sec-Fetch-Site", "") or "").strip().lower()
    valid = (
        content_type in (allowed_content_types or {"application/json", "multipart/form-data"})
        and marker == "1"
        and (not origin or hmac.compare_digest(origin, request_origin))
        and fetch_site not in {"cross-site", "same-site"}
    )
    if valid:
        return True
    _write_json_response(
        handler,
        HTTPStatus.FORBIDDEN,
        {"error": "FF facility/pool CSRF validation failed", "code": "csrf_failed", "path": path},
    )
    return False


def _current_web_user_role(handler: BaseHTTPRequestHandler) -> str:
    config = _web_auth_config()
    if not config["enabled"]:
        return WEB_AUTH_ROLE_ADMIN
    user = _authenticated_web_user(handler, config) or {}
    return str(user.get("role") or "").strip() or WEB_AUTH_ROLE_ADMIN


def _current_web_user_is_supplier(handler: BaseHTTPRequestHandler) -> bool:
    return _current_web_user_role(handler) == WEB_AUTH_ROLE_SUPPLIER


def _current_web_user_actor(handler: BaseHTTPRequestHandler) -> str:
    config = _web_auth_config()
    if not config["enabled"]:
        return "local_operator"
    user = _authenticated_web_user(handler, config) or {}
    username = str(user.get("username") or "").strip()
    role = str(user.get("role") or "").strip()
    return username or role or "web_operator"


def _buyer_viewer_owner(handler: BaseHTTPRequestHandler) -> str:
    """Bind a recovery run to one authenticated WebCore login, never to a public URL."""
    config = _web_auth_config()
    user = _authenticated_web_user(handler, config) if config["enabled"] else None
    if not user or not _user_has_section_access(user, WEB_AUTH_SECTION_SETTINGS):
        return ""
    cookie = _request_cookie(handler, WEB_AUTH_COOKIE_NAME)
    return hashlib.sha256(cookie.encode("utf-8")).hexdigest() if cookie else ""


def _buyer_viewer_session_expiry(handler: BaseHTTPRequestHandler) -> int | None:
    """The already verified WebCore cookie bounds the life of the VNC process."""
    if not _buyer_viewer_owner(handler):
        return None
    try:
        encoded = _request_cookie(handler, WEB_AUTH_COOKIE_NAME).split(".", 1)[0]
        payload = json.loads(_base64url_decode(encoded).decode("utf-8"))
        expires = int(payload.get("exp") or 0)
        return expires if expires > int(time.time()) else None
    except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _buyer_viewer_raw_status() -> dict[str, Any]:
    from apps import wb_buyer_chrome_auth as chrome_auth
    from apps import wb_buyer_session_recovery as recovery

    chrome = chrome_auth.raw_status()
    if chrome.get("running"):
        return chrome
    normal = recovery.read_recovery_status(recovery.load_recovery_config_from_env(), with_probe=False)
    return normal if normal.get("running") else chrome if chrome.get("run_id") else normal


def _buyer_chrome_busy_error() -> type[Exception]:
    from apps.wb_buyer_chrome_auth import BuyerChromeBusyError

    return BuyerChromeBusyError


def _buyer_viewer_run_owned_by_other(handler: BaseHTTPRequestHandler) -> bool:
    status = _buyer_viewer_raw_status()
    owner = str(status.get("viewer_owner") or "")
    return bool(status.get("running") and (not owner or not hmac.compare_digest(owner, _buyer_viewer_owner(handler))))


def _buyer_viewer_run_matches(handler: BaseHTTPRequestHandler, run_id: str) -> bool:
    status = _buyer_viewer_raw_status()
    owner = str(status.get("viewer_owner") or "")
    current = str(status.get("run_id") or "")
    return bool(owner and current and hmac.compare_digest(current, run_id) and hmac.compare_digest(owner, _buyer_viewer_owner(handler)))


def _buyer_viewer_run_cookie(handler: BaseHTTPRequestHandler, run_id: str) -> str:
    from apps.wb_buyer_session_recovery import DEFAULT_TIMEOUT_SEC

    safe_run = run_id if re.fullmatch(r"buyer-recovery-[A-Za-z0-9T-]+", run_id) else ""
    parts = [
        f"{WB_BUYER_VIEWER_COOKIE_NAME}={safe_run}",
        f"Path={DEFAULT_WB_BUYER_VIEWER_PREFIX}",
        "HttpOnly", "SameSite=Strict",
        f"Max-Age={DEFAULT_TIMEOUT_SEC if safe_run else 0}",
    ]
    if _request_origin(handler).startswith("https://"):
        parts.append("Secure")
    return "; ".join(parts)


def _ensure_buyer_viewer_same_origin(handler: BaseHTTPRequestHandler) -> bool:
    marker = str(handler.headers.get("X-WB-Buyer-Viewer-CSRF", "") or "")
    origin = str(handler.headers.get("Origin", "") or "").rstrip("/")
    fetch_site = str(handler.headers.get("Sec-Fetch-Site", "") or "").lower()
    content_type = str(handler.headers.get("Content-Type", "") or "").split(";", 1)[0].lower()
    if marker == "1" and content_type == "application/json" and origin and hmac.compare_digest(origin, _request_origin(handler).rstrip("/")) and fetch_site not in {"cross-site", "same-site"}:
        return True
    _write_json_response(handler, HTTPStatus.FORBIDDEN, {"error": "buyer viewer CSRF validation failed"})
    return False


def _buyer_viewer_auth_allowed(handler: BaseHTTPRequestHandler) -> bool:
    """Authorize each nginx auth_request before noVNC asset or WS access."""
    owner = _buyer_viewer_owner(handler)
    if not owner:
        return False
    original_uri = str(handler.headers.get("X-Original-URI", "") or "")
    if not original_uri.startswith(DEFAULT_WB_BUYER_VIEWER_PREFIX):
        return False
    suffix = urllib_parse.urlsplit(original_uri).path.removeprefix(DEFAULT_WB_BUYER_VIEWER_PREFIX)
    if not suffix or ".." in suffix or "\\" in suffix or "%" in suffix:
        return False
    run_id = _request_cookie(handler, WB_BUYER_VIEWER_COOKIE_NAME)
    if suffix in {"vnc.html", "websockify"}:
        requested_run = urllib_parse.parse_qs(urllib_parse.urlsplit(original_uri).query).get("run_id", [])
        if len(requested_run) != 1 or not hmac.compare_digest(requested_run[0], run_id):
            return False
    status = _buyer_viewer_raw_status()
    current_run = str(status.get("run_id") or "")
    current_owner = str(status.get("viewer_owner") or "")
    if not run_id or not current_run or not current_owner or not hmac.compare_digest(run_id, current_run) or not hmac.compare_digest(owner, current_owner):
        return False
    if not status.get("running") or status.get("status") != "awaiting_human":
        return False
    try:
        deadline = datetime.fromisoformat(str(status.get("deadline_at") or ""))
        if deadline.tzinfo is None or datetime.now(timezone.utc) >= deadline:
            return False
    except ValueError:
        return False
    fetch_site = str(handler.headers.get("Sec-Fetch-Site", "") or "").lower()
    if fetch_site in {"cross-site", "same-site"}:
        return False
    if suffix == "websockify":
        origin = str(handler.headers.get("X-Original-Origin", "") or "").rstrip("/")
        upgrade = str(handler.headers.get("X-Original-Upgrade", "") or "").lower()
        return upgrade == "websocket" and bool(origin) and hmac.compare_digest(origin, _request_origin(handler).rstrip("/"))
    return suffix in {"vnc.html", "package.json"} or suffix.startswith(("app/", "core/", "vendor/", "images/", "utils/"))


def _seller_viewer_owner(handler: BaseHTTPRequestHandler) -> str:
    # The authenticated Settings session owns the interactive Seller browser.
    return _buyer_viewer_owner(handler)


def _seller_viewer_session_expiry(handler: BaseHTTPRequestHandler) -> int | None:
    return _buyer_viewer_session_expiry(handler)


def _seller_viewer_raw_status() -> dict[str, Any]:
    from apps import seller_portal_relogin_session as recovery
    return recovery.read_session_status(recovery.load_relogin_session_config_from_env(), with_probe=False)


def _seller_viewer_run_owned_by_other(handler: BaseHTTPRequestHandler) -> bool:
    status = _seller_viewer_raw_status()
    owner = str(status.get("viewer_owner") or "")
    return bool(status.get("running") and (not owner or not hmac.compare_digest(owner, _seller_viewer_owner(handler))))


def _seller_viewer_run_matches(handler: BaseHTTPRequestHandler, run_id: str) -> bool:
    status = _seller_viewer_raw_status()
    owner = str(status.get("viewer_owner") or "")
    current = str(status.get("run_id") or "")
    return bool(owner and current and hmac.compare_digest(current, run_id) and hmac.compare_digest(owner, _seller_viewer_owner(handler)))


def _seller_viewer_run_cookie(handler: BaseHTTPRequestHandler, run_id: str) -> str:
    from apps.seller_portal_relogin_session import DEFAULT_TIMEOUT_SEC
    safe_run = run_id if re.fullmatch(r"seller-recovery-[A-Za-z0-9T-]+", run_id) else ""
    parts = [
        f"{SELLER_PORTAL_VIEWER_COOKIE_NAME}={safe_run}",
        f"Path={DEFAULT_SELLER_PORTAL_VIEWER_PREFIX}",
        "HttpOnly", "SameSite=Strict",
        f"Max-Age={DEFAULT_TIMEOUT_SEC if safe_run else 0}",
    ]
    if _request_origin(handler).startswith("https://"):
        parts.append("Secure")
    return "; ".join(parts)


def _ensure_seller_viewer_same_origin(handler: BaseHTTPRequestHandler) -> bool:
    marker = str(handler.headers.get("X-Seller-Viewer-CSRF", "") or "")
    origin = str(handler.headers.get("Origin", "") or "").rstrip("/")
    fetch_site = str(handler.headers.get("Sec-Fetch-Site", "") or "").lower()
    content_type = str(handler.headers.get("Content-Type", "") or "").split(";", 1)[0].lower()
    if marker == "1" and content_type == "application/json" and origin and hmac.compare_digest(origin, _request_origin(handler).rstrip("/")) and fetch_site not in {"cross-site", "same-site"}:
        return True
    _write_json_response(handler, HTTPStatus.FORBIDDEN, {"error": "seller viewer CSRF validation failed"})
    return False


def _seller_viewer_auth_allowed(handler: BaseHTTPRequestHandler) -> bool:
    """Check each noVNC asset and WebSocket handshake against the live run."""
    owner = _seller_viewer_owner(handler)
    if not owner:
        return False
    original_uri = str(handler.headers.get("X-Original-URI", "") or "")
    if not original_uri.startswith(DEFAULT_SELLER_PORTAL_VIEWER_PREFIX):
        return False
    suffix = urllib_parse.urlsplit(original_uri).path.removeprefix(DEFAULT_SELLER_PORTAL_VIEWER_PREFIX)
    if not suffix or ".." in suffix or "\\" in suffix or "%" in suffix:
        return False
    run_id = _request_cookie(handler, SELLER_PORTAL_VIEWER_COOKIE_NAME)
    if suffix in {"vnc.html", "websockify"}:
        requested_run = urllib_parse.parse_qs(urllib_parse.urlsplit(original_uri).query).get("run_id", [])
        if len(requested_run) != 1 or not hmac.compare_digest(requested_run[0], run_id):
            return False
    status = _seller_viewer_raw_status()
    current_run = str(status.get("run_id") or "")
    current_owner = str(status.get("viewer_owner") or "")
    if not run_id or not current_run or not current_owner or not hmac.compare_digest(run_id, current_run) or not hmac.compare_digest(owner, current_owner):
        return False
    if not status.get("running") or status.get("status") != "awaiting_login":
        return False
    try:
        deadline = datetime.fromisoformat(str(status.get("deadline_at") or "").replace("Z", "+00:00"))
        if deadline.tzinfo is None or datetime.now(timezone.utc) >= deadline:
            return False
        viewer_expiry = int(status.get("viewer_expires_at") or 0)
        if viewer_expiry <= int(time.time()):
            return False
    except (ValueError, TypeError):
        return False
    if str(handler.headers.get("Sec-Fetch-Site", "") or "").lower() in {"cross-site", "same-site"}:
        return False
    if suffix == "websockify":
        origin = str(handler.headers.get("X-Original-Origin", "") or "").rstrip("/")
        upgrade = str(handler.headers.get("X-Original-Upgrade", "") or "").lower()
        return upgrade == "websocket" and bool(origin) and hmac.compare_digest(origin, _request_origin(handler).rstrip("/"))
    return suffix in {"vnc.html", "package.json"} or suffix.startswith(("app/", "core/", "vendor/", "images/", "utils/"))


def _current_web_user_allowed_sections(handler: BaseHTTPRequestHandler) -> list[str]:
    config = _web_auth_config()
    if not config["enabled"]:
        return _default_allowed_sections_for_role(WEB_AUTH_ROLE_ADMIN)
    user = _authenticated_web_user(handler, config) or {}
    return _user_allowed_sections(user)


def _current_web_user_explicit_sections(handler: BaseHTTPRequestHandler) -> list[str]:
    """Raw verified grants, before the bootstrap owner's ordinary all-sections policy."""
    config = _web_auth_config()
    if not config["enabled"]:
        return _default_allowed_sections_for_role(WEB_AUTH_ROLE_ADMIN)
    user = _authenticated_web_user(handler, config) or {}
    return _normalize_public_allowed_sections(user.get("allowed_sections"), role=str(user.get("role") or ""))


def _current_web_user_can_manage_users(handler: BaseHTTPRequestHandler) -> bool:
    config = _web_auth_config()
    if not config["enabled"]:
        return True
    user = _authenticated_web_user(handler, config) or {}
    return _user_can_manage_users(user)


def _current_web_user_config_key(handler: BaseHTTPRequestHandler) -> str:
    config = _web_auth_config()
    if config["enabled"]:
        user = _authenticated_web_user(handler, config) or {}
        username = str(user.get("username") or "").strip()
        role = str(user.get("role") or WEB_AUTH_ROLE_ADMIN).strip() or WEB_AUTH_ROLE_ADMIN
    else:
        username = "local_operator"
        role = WEB_AUTH_ROLE_ADMIN
    principal = f"{role}:{username or 'anonymous_operator'}"
    digest = hashlib.sha256(principal.encode("utf-8")).hexdigest()[:32]
    return f"webcore_user_{digest}"


def _handle_web_auth_login(handler: BaseHTTPRequestHandler, query: str) -> None:
    config = _web_auth_config()
    if not config["configured"]:
        _write_auth_setup_error(handler, DEFAULT_WEB_AUTH_LOGIN_PATH)
        return
    if not config["enabled"]:
        _write_redirect_response(handler, HTTPStatus.SEE_OTHER, DEFAULT_SHEET_WEB_VITRINA_UI_PATH)
        return
    try:
        payload = _load_login_payload(handler)
    except ValueError:
        _write_login_form_response(handler, query, error="Не удалось прочитать форму входа.")
        return
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    next_path = _safe_next_path(str(payload.get("next") or _resolve_single_query_param(query, "next") or DEFAULT_SHEET_WEB_VITRINA_UI_PATH))
    principal = _match_web_auth_principal(username, password, config, _handler_runtime_entrypoint(handler))
    if principal is None:
        _write_login_form_response(handler, urllib_parse.urlencode({"next": next_path}), error="Неверный логин или пароль.")
        return
    role = str(principal.get("role") or "")
    if not _user_can_access_path(principal, next_path):
        next_path = DEFAULT_SHEET_SUPPLIER_UI_PATH if role == "supplier" else DEFAULT_SHEET_WEB_VITRINA_UI_PATH
    cookie = _build_session_cookie(
        handler,
        username,
        config,
        role=role,
        display_name=str(principal.get("display_name") or username),
    )
    _write_redirect_response(handler, HTTPStatus.SEE_OTHER, next_path, headers={"Set-Cookie": cookie})


def _handle_web_auth_logout(handler: BaseHTTPRequestHandler) -> None:
    # Revoke this operator's interactive viewers before expiring the WebCore
    # session. Durable browser state and collector state remain untouched.
    try:
        status = _buyer_viewer_raw_status()
        owner = _buyer_viewer_owner(handler)
        if owner and status.get("running") and hmac.compare_digest(str(status.get("viewer_owner") or ""), owner):
            run_id = str(status.get("run_id") or "")
            if run_id.startswith("buyer-recovery-chrome-"):
                from apps import wb_buyer_chrome_auth as chrome_auth
                stopped = chrome_auth.stop(requested_run_id=run_id)
            else:
                from apps import wb_buyer_session_recovery as recovery
                stopped = recovery.stop_recovery(recovery.load_recovery_config_from_env(), requested_run_id=run_id)
            # Chrome stop is asynchronous: `stopping` already denies every
            # viewer auth_request while its owned process group closes.
            if stopped.get("running") and stopped.get("status") == "awaiting_human":
                raise RuntimeError("buyer viewer did not stop")
        seller_status = _seller_viewer_raw_status()
        seller_owner = _seller_viewer_owner(handler)
        if seller_owner and seller_status.get("running") and hmac.compare_digest(str(seller_status.get("viewer_owner") or ""), seller_owner):
            from apps import seller_portal_relogin_session as seller_recovery
            seller_stopped = seller_recovery.stop_relogin_session(
                seller_recovery.load_relogin_session_config_from_env(),
                requested_run_id=str(seller_status.get("run_id") or ""),
            )
            if seller_stopped.get("running"):
                raise RuntimeError("seller viewer did not stop")
    except Exception:
        _write_json_response(handler, HTTPStatus.SERVICE_UNAVAILABLE, {"error": "buyer viewer could not be revoked"})
        return
    _write_redirect_response(
        handler,
        HTTPStatus.SEE_OTHER,
        DEFAULT_WEB_AUTH_LOGIN_PATH,
        headers={"Set-Cookie": _expired_session_cookie(handler)},
    )


def _write_login_form_response(
    handler: BaseHTTPRequestHandler,
    query: str,
    *,
    error: str = "",
) -> None:
    config = _web_auth_config()
    if not config["configured"]:
        _write_auth_setup_error(handler, DEFAULT_WEB_AUTH_LOGIN_PATH)
        return
    next_path = _safe_next_path(_resolve_single_query_param(query, "next") or DEFAULT_SHEET_WEB_VITRINA_UI_PATH)
    error_markup = (
        '<p class="login-error">' + html.escape(error, quote=True) + "</p>"
        if error
        else ""
    )
    body = f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Вход в WebCore</title>
  <style>
    body {{ margin:0; min-height:100vh; display:grid; place-items:center; font-family:Inter,Arial,sans-serif; background:#f4f7fb; color:#1f2937; }}
    main {{ width:min(360px, calc(100vw - 32px)); border:1px solid #d8e0ea; border-radius:8px; background:#fff; padding:24px; box-shadow:0 12px 36px rgba(15,23,42,.08); }}
    h1 {{ margin:0 0 14px; font-size:22px; line-height:1.2; }}
    label {{ display:block; margin:12px 0 6px; font-size:12px; font-weight:800; color:#526071; }}
    input {{ box-sizing:border-box; width:100%; min-height:40px; border:1px solid #cbd5e1; border-radius:6px; padding:8px 10px; font:inherit; }}
    button {{ width:100%; min-height:40px; margin-top:16px; border:0; border-radius:6px; background:#2463eb; color:#fff; font:inherit; font-weight:800; cursor:pointer; }}
    .login-error {{ margin:0 0 12px; color:#b42318; font-size:13px; }}
  </style>
</head>
<body>
  <main>
    <h1>Вход в WebCore</h1>
    {error_markup}
    <form method="post" action="{html.escape(DEFAULT_WEB_AUTH_LOGIN_PATH, quote=True)}">
      <input type="hidden" name="next" value="{html.escape(next_path, quote=True)}">
      <label for="username">Логин</label>
      <input id="username" name="username" autocomplete="username" autofocus required>
      <label for="password">Пароль</label>
      <input id="password" name="password" type="password" autocomplete="current-password" required>
      <button type="submit">Войти</button>
    </form>
  </main>
</body>
</html>"""
    _write_html_response(
        handler,
        HTTPStatus.OK,
        _inject_sheet_vitrina_ui_system(body, operator_script=False),
    )


def _write_auth_setup_error(handler: BaseHTTPRequestHandler, path: str) -> None:
    if _is_json_path(path):
        _write_json_response(
            handler,
            HTTPStatus.SERVICE_UNAVAILABLE,
            {"error": "web auth is required but not configured"},
        )
        return
    _write_html_response(
        handler,
        HTTPStatus.SERVICE_UNAVAILABLE,
        _render_sheet_vitrina_message_page(
            "WebCore auth",
            "WebCore auth is required but not configured.",
            lang="en",
        ),
    )


def _write_auth_forbidden(handler: BaseHTTPRequestHandler, path: str) -> None:
    if _is_json_path(path):
        _write_json_response(
            handler,
            HTTPStatus.FORBIDDEN,
            {"error": "forbidden", "reason": "role_not_allowed_for_route"},
        )
        return
    _write_html_response(
        handler,
        HTTPStatus.FORBIDDEN,
        _render_sheet_vitrina_message_page(
            "Недостаточно прав",
            "У текущей учётной записи нет доступа к этому разделу.",
        ),
    )


def _handle_settings_users_list(
    handler: BaseHTTPRequestHandler,
    entrypoint: RegistryUploadHttpEntrypoint,
    *,
    query: str = "",
) -> None:
    if not _ensure_admin_role(handler, DEFAULT_SETTINGS_USERS_PATH):
        return
    try:
        include_service_users = _coerce_bool(_resolve_single_query_param(query, "include_service"))
        _write_json_response(
            handler,
            HTTPStatus.OK,
            _settings_users_response_payload(
                entrypoint,
                _web_auth_config(),
                include_service_users=include_service_users,
            ),
        )
    except Exception as exc:  # pragma: no cover - bounded fallback
        _write_json_response(
            handler,
            HTTPStatus.INTERNAL_SERVER_ERROR,
            {"error": f"settings users list failed: {exc}"},
        )


def _handle_settings_user_create(
    handler: BaseHTTPRequestHandler,
    entrypoint: RegistryUploadHttpEntrypoint,
) -> None:
    if not _ensure_admin_role(handler, DEFAULT_SETTINGS_USERS_PATH):
        return
    config = _web_auth_config()
    try:
        payload = _load_request_payload(handler)
        now = _utc_now_iso()
        username = _normalize_runtime_username(payload.get("username"))
        display_name = str(payload.get("display_name") or "").strip()
        _ensure_user_facing_runtime_identity(username=username, display_name=display_name)
        _ensure_runtime_username_available(username, config, entrypoint)
        password = _validate_runtime_password(payload.get("password"))
        requested_role = _validate_runtime_role(payload.get("role")) if "role" in payload else ""
        role = requested_role or WEB_AUTH_ROLE_OPERATOR
        allowed_sections = _validate_runtime_allowed_sections(
            payload.get("allowed_sections") if "allowed_sections" in payload else None,
            role=role,
        )
        manage_users = _validate_runtime_manage_users(
            payload.get("manage_users") if "manage_users" in payload else None,
            role=role,
        )
        if not requested_role and "allowed_sections" in payload:
            role = _runtime_role_for_allowed_sections(allowed_sections, manage_users=manage_users)
        _ensure_runtime_access_consistent(role, allowed_sections, manage_users)
        user_payload = {
            "user_id": f"user_{uuid4().hex}",
            "username": username,
            "display_name": display_name,
            "role": role,
            "allowed_sections": allowed_sections,
            "manage_users": manage_users,
            "password_hash": _hash_pbkdf2_password(password),
            "is_active": _coerce_bool(payload.get("is_active", True)),
            "created_at": now,
            "updated_at": now,
        }
        result = entrypoint.handle_sheet_vitrina_user_create_request(user_payload)
    except ValueError as exc:
        _write_json_response(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        return
    except Exception as exc:  # pragma: no cover - bounded fallback
        _write_json_response(
            handler,
            HTTPStatus.INTERNAL_SERVER_ERROR,
            {"error": f"settings user create failed: {exc}"},
        )
        return
    _write_json_response(handler, HTTPStatus.CREATED, _with_settings_users_context(result, entrypoint, config))


def _handle_settings_user_patch(
    handler: BaseHTTPRequestHandler,
    entrypoint: RegistryUploadHttpEntrypoint,
    user_id: str,
) -> None:
    if not _ensure_admin_role(handler, DEFAULT_SETTINGS_USERS_PATH):
        return
    if user_id.startswith("env:"):
        _write_json_response(handler, HTTPStatus.BAD_REQUEST, {"error": "env principal is read-only"})
        return
    config = _web_auth_config()
    try:
        payload = _load_request_payload(handler)
        existing = entrypoint.load_sheet_vitrina_runtime_user(user_id)
        if existing is None:
            _write_json_response(handler, HTTPStatus.NOT_FOUND, {"error": f"settings user not found: {user_id}"})
            return
        if "username" in payload:
            requested_username = _normalize_runtime_username(payload.get("username"))
            if requested_username != str(existing.get("username") or ""):
                raise ValueError("username is immutable")
        updates: dict[str, Any] = {}
        if "display_name" in payload:
            updates["display_name"] = str(payload.get("display_name") or "").strip()
        if "role" in payload:
            updates["role"] = _validate_runtime_role(payload.get("role"))
        candidate_role = str(updates.get("role", existing.get("role") or ""))
        if "allowed_sections" in payload:
            updates["allowed_sections"] = _validate_runtime_allowed_sections(
                payload.get("allowed_sections"),
                role=candidate_role,
            )
        elif "role" in updates:
            updates["allowed_sections"] = _default_allowed_sections_for_role(candidate_role)
        if "manage_users" in payload:
            updates["manage_users"] = _validate_runtime_manage_users(payload.get("manage_users"), role=candidate_role)
        elif "role" in updates:
            updates["manage_users"] = _default_manage_users_for_role(candidate_role)
        if "allowed_sections" in updates and "role" not in updates:
            updates["role"] = _runtime_role_for_allowed_sections(
                updates["allowed_sections"],
                manage_users=bool(updates.get("manage_users", existing.get("manage_users"))),
            )
            candidate_role = str(updates.get("role") or candidate_role)
        if "is_active" in payload:
            updates["is_active"] = _coerce_bool(payload.get("is_active"))
        if "password" in payload:
            password = _validate_runtime_password(payload.get("password"))
            updates["password_hash"] = _hash_pbkdf2_password(password)
        if not updates:
            result = {"user": _public_runtime_user(existing), "canonical_store": "server_runtime_sqlite"}
        else:
            candidate_allowed_sections = _normalize_public_allowed_sections(
                updates.get("allowed_sections", existing.get("allowed_sections")),
                role=candidate_role,
            )
            candidate_manage_users = bool(
                updates.get(
                    "manage_users",
                    existing.get("manage_users", _default_manage_users_for_role(candidate_role)),
                )
            )
            _ensure_runtime_access_consistent(candidate_role, candidate_allowed_sections, candidate_manage_users)
            candidate_is_active = bool(updates.get("is_active", existing.get("is_active")))
            _ensure_manage_users_not_exhausted(
                config,
                entrypoint,
                candidate_user_id=user_id,
                candidate_allowed_sections=candidate_allowed_sections,
                candidate_manage_users=candidate_manage_users,
                candidate_is_active=candidate_is_active,
            )
            result = entrypoint.handle_sheet_vitrina_user_patch_request(
                user_id,
                updates,
                updated_at=_utc_now_iso(),
            )
    except ValueError as exc:
        _write_json_response(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        return
    except Exception as exc:  # pragma: no cover - bounded fallback
        _write_json_response(
            handler,
            HTTPStatus.INTERNAL_SERVER_ERROR,
            {"error": f"settings user patch failed: {exc}"},
        )
        return
    _write_json_response(handler, HTTPStatus.OK, _with_settings_users_context(result, entrypoint, config))


def _handle_settings_user_delete(
    handler: BaseHTTPRequestHandler,
    entrypoint: RegistryUploadHttpEntrypoint,
    user_id: str,
) -> None:
    if not _ensure_admin_role(handler, DEFAULT_SETTINGS_USERS_PATH):
        return
    if user_id.startswith("env:"):
        _write_json_response(handler, HTTPStatus.BAD_REQUEST, {"error": "env principal is read-only"})
        return
    config = _web_auth_config()
    try:
        existing = entrypoint.load_sheet_vitrina_runtime_user(user_id)
        if existing is None:
            _write_json_response(handler, HTTPStatus.NOT_FOUND, {"error": f"settings user not found: {user_id}"})
            return
        _ensure_manage_users_not_exhausted(
            config,
            entrypoint,
            candidate_user_id=user_id,
            candidate_allowed_sections=_normalize_public_allowed_sections(
                existing.get("allowed_sections"),
                role=str(existing.get("role") or ""),
            ),
            candidate_manage_users=bool(existing.get("manage_users")),
            candidate_is_active=False,
        )
        result = entrypoint.handle_sheet_vitrina_user_archive_request(user_id, updated_at=_utc_now_iso())
    except ValueError as exc:
        _write_json_response(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        return
    except Exception as exc:  # pragma: no cover - bounded fallback
        _write_json_response(
            handler,
            HTTPStatus.INTERNAL_SERVER_ERROR,
            {"error": f"settings user delete failed: {exc}"},
        )
        return
    _write_json_response(handler, HTTPStatus.OK, _with_settings_users_context(result, entrypoint, config))


def _settings_users_response_payload(
    entrypoint: RegistryUploadHttpEntrypoint,
    config: Mapping[str, Any],
    *,
    include_service_users: bool = False,
) -> dict[str, Any]:
    runtime_payload = entrypoint.handle_sheet_vitrina_users_list_request()
    users = _env_principal_user_records(config)
    service_users: list[dict[str, Any]] = []
    for user in runtime_payload.get("users", []):
        if not isinstance(user, Mapping):
            continue
        service_reason = _runtime_service_user_reason(user)
        public_user = _public_runtime_user(user)
        if service_reason:
            public_user["is_service_user"] = True
            public_user["service_user_reason"] = service_reason
            service_users.append(public_user)
            continue
        users.append(public_user)
    payload: dict[str, Any] = {
        "users": users,
        "available_sections": _available_section_records(),
        "roles": [
            WEB_AUTH_ROLE_ADMIN,
            WEB_AUTH_ROLE_OPERATOR,
            WEB_AUTH_ROLE_SUPPLY_OPERATOR,
            WEB_AUTH_ROLE_SUPPLIER,
        ],
        "hidden_service_users_count": len(service_users),
        "service_users_hidden": True,
        "canonical_store": "server_runtime_sqlite",
    }
    if include_service_users:
        payload["service_users"] = service_users
    return payload


def _with_settings_users_context(
    result: Mapping[str, Any],
    entrypoint: RegistryUploadHttpEntrypoint,
    config: Mapping[str, Any],
) -> dict[str, Any]:
    payload = dict(result)
    if isinstance(payload.get("user"), Mapping):
        payload["user"] = _public_runtime_user(payload["user"])
    context = _settings_users_response_payload(entrypoint, config)
    payload["users"] = context["users"]
    payload["available_sections"] = context["available_sections"]
    payload["roles"] = context["roles"]
    payload["hidden_service_users_count"] = context["hidden_service_users_count"]
    payload["service_users_hidden"] = context["service_users_hidden"]
    return payload


def _env_principal_user_records(config: Mapping[str, Any]) -> list[dict[str, Any]]:
    users: list[dict[str, Any]] = []
    operator = config.get("operator") if isinstance(config.get("operator"), Mapping) else {}
    operator_username = str(operator.get("username") or "").strip()
    if bool(config.get("enabled")) and operator_username:
        users.append(
            {
                "user_id": "env:bootstrap-admin",
                "username": operator_username,
                "display_name": str(operator.get("display_name") or operator_username),
                "role": WEB_AUTH_ROLE_ADMIN,
                "allowed_sections": list(WEB_AUTH_SECTION_IDS),
                "manage_users": True,
                "is_active": True,
                "created_at": "",
                "updated_at": "",
                "source": "env_bootstrap",
                "readonly": True,
                "readonly_reason": "env-пользователь: меняется только через env/runtime secret",
            }
        )
    supplier = config.get("supplier") if isinstance(config.get("supplier"), Mapping) else {}
    supplier_username = str(supplier.get("username") or "").strip()
    if bool(supplier.get("enabled")) and supplier_username:
        users.append(
            {
                "user_id": "env:supplier",
                "username": supplier_username,
                "display_name": str(supplier.get("display_name") or supplier_username),
                "role": WEB_AUTH_ROLE_SUPPLIER,
                "allowed_sections": _default_allowed_sections_for_role(WEB_AUTH_ROLE_SUPPLIER),
                "manage_users": False,
                "is_active": True,
                "created_at": "",
                "updated_at": "",
                "source": "env_supplier",
                "readonly": True,
                "readonly_reason": "env-пользователь: меняется только через env/runtime secret",
            }
        )
    return users


def _public_runtime_user(user: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "user_id": str(user.get("user_id") or ""),
        "username": str(user.get("username") or ""),
        "display_name": str(user.get("display_name") or ""),
        "role": str(user.get("role") or ""),
        "allowed_sections": _normalize_public_allowed_sections(
            user.get("allowed_sections"),
            role=str(user.get("role") or ""),
        ),
        "manage_users": bool(user.get("manage_users")),
        "is_active": bool(user.get("is_active")),
        "created_at": str(user.get("created_at") or ""),
        "updated_at": str(user.get("updated_at") or ""),
        "source": "runtime",
        "readonly": False,
    }


def _runtime_service_user_reason(user: Mapping[str, Any]) -> str:
    if _coerce_bool(user.get("is_service_user")):
        return "is_service_user"
    user_kind = str(user.get("user_kind") or "").strip().lower()
    if user_kind in SERVICE_USER_KINDS:
        return "user_kind"
    created_by = str(user.get("created_by") or "").strip().lower()
    if created_by in SERVICE_USER_CREATORS:
        return "created_by"
    username = _normalize_web_auth_username(str(user.get("username") or "")).lower()
    if username.startswith(SERVICE_USER_USERNAME_PREFIXES):
        return "username_prefix"
    display_name = str(user.get("display_name") or "").strip().lower()
    if any(phrase in display_name for phrase in SERVICE_USER_DISPLAY_NAME_PHRASES):
        return "display_name"
    if any(
        re.search(r"(^|[\s_-])" + re.escape(word) + r"([\s_-]|$)", display_name)
        for word in SERVICE_USER_DISPLAY_NAME_WORDS
    ):
        return "display_name"
    return ""


def _ensure_user_facing_runtime_identity(*, username: str, display_name: str) -> None:
    reason = _runtime_service_user_reason({"username": username, "display_name": display_name})
    if reason:
        raise ValueError(
            "username/display_name uses a reserved service/debug/test identity; "
            "create service users through a service path"
        )


def _normalize_runtime_username(value: Any) -> str:
    username = _normalize_web_auth_username(str(value or ""))
    if not username:
        raise ValueError("username is required")
    if len(username) > 64:
        raise ValueError("username is too long")
    if any(char.isspace() for char in username):
        raise ValueError("username must not contain whitespace")
    return username


def _validate_runtime_role(value: Any) -> str:
    role = _normalize_runtime_role(value)
    if not role:
        raise ValueError("role is invalid")
    return role


def _available_section_records() -> list[dict[str, str]]:
    return [
        {"section_id": str(section["section_id"]), "label": str(section["label"])}
        for section in WEB_AUTH_SECTION_DEFINITIONS
    ]


def _default_allowed_sections_for_role(role: str) -> list[str]:
    normalized = str(role or "").strip()
    if normalized == WEB_AUTH_ROLE_ADMIN:
        return list(without_finance_explicit_only_capabilities(WEB_AUTH_SECTION_IDS))
    if normalized == WEB_AUTH_ROLE_OPERATOR:
        # Instructions are a separately granted capability.  Keeping them out
        # of the operator fallback also prevents historical users with a
        # role-only/default record from receiving the new section implicitly.
        return list(
            without_finance_explicit_only_capabilities(
                section_id
                for section_id in WEB_AUTH_SECTION_IDS
                if section_id
                not in {
                    WEB_AUTH_SECTION_INSTRUCTIONS,
                    WEB_AUTH_PERMISSION_FEEDBACKS_AI_REVIEW,
                    WEB_AUTH_PERMISSION_FEEDBACKS_AUTOANSWERS_ADMIN,
                }
            )
        )
    if normalized == WEB_AUTH_ROLE_SUPPLY_OPERATOR:
        return [WEB_AUTH_SECTION_SUPPLY]
    return []


def _default_manage_users_for_role(role: str) -> bool:
    return str(role or "").strip() == WEB_AUTH_ROLE_ADMIN


def _normalize_public_allowed_sections(value: Any, *, role: str = "") -> list[str]:
    if value is None:
        return _default_allowed_sections_for_role(role)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            parsed = []
        value = parsed
    if not isinstance(value, (list, tuple, set)):
        return _default_allowed_sections_for_role(role)
    valid = set(WEB_AUTH_SECTION_IDS)
    sections: list[str] = []
    seen: set[str] = set()
    for item in value:
        section_id = str(item or "").strip()
        if section_id in valid and section_id not in seen:
            sections.append(section_id)
            seen.add(section_id)
    return list(expand_finance_capability_hierarchy(sections))


def _validate_runtime_allowed_sections(value: Any, *, role: str = "") -> list[str]:
    if value is None:
        return _default_allowed_sections_for_role(role)
    if not isinstance(value, (list, tuple, set)):
        raise ValueError("allowed_sections must be a list")
    valid = set(WEB_AUTH_SECTION_IDS)
    sections: list[str] = []
    seen: set[str] = set()
    for item in value:
        section_id = str(item or "").strip()
        if section_id not in valid:
            raise ValueError(f"allowed_sections contains unsupported section: {section_id}")
        if section_id not in seen:
            sections.append(section_id)
            seen.add(section_id)
    return list(expand_finance_capability_hierarchy(sections))


def _validate_runtime_manage_users(value: Any, *, role: str = "") -> bool:
    if value is None:
        return _default_manage_users_for_role(role)
    return _coerce_bool(value)


def _runtime_role_for_allowed_sections(allowed_sections: Sequence[str], *, manage_users: bool) -> str:
    normalized = [str(section or "").strip() for section in allowed_sections if str(section or "").strip()]
    if manage_users:
        return WEB_AUTH_ROLE_ADMIN
    if set(normalized) == {WEB_AUTH_SECTION_SUPPLY}:
        return WEB_AUTH_ROLE_SUPPLY_OPERATOR
    return WEB_AUTH_ROLE_OPERATOR


def _ensure_runtime_access_consistent(role: str, allowed_sections: Sequence[str], manage_users: bool) -> None:
    normalized_role = _validate_runtime_role(role)
    sections = [str(section or "").strip() for section in allowed_sections if str(section or "").strip()]
    if normalized_role == WEB_AUTH_ROLE_SUPPLIER:
        if sections or manage_users:
            raise ValueError("supplier users must use supplier-only access without shell sections")
        return
    if not sections:
        raise ValueError("allowed_sections must include at least one section")
    if manage_users and WEB_AUTH_SECTION_SETTINGS not in sections:
        raise ValueError("manage_users requires settings access")
    if FINANCE_CAPABILITY_VLAD_BALANCE in sections and FINANCE_CAPABILITY_READ not in sections:
        raise ValueError("finance_vlad_balance requires finance read access")


def _validate_runtime_password(value: Any) -> str:
    password = str(value or "")
    if len(password) < 8:
        raise ValueError("password must be at least 8 characters")
    if len(password) > 1024:
        raise ValueError("password is too long")
    return password


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "active", "enabled"}
    return bool(value)


def _ensure_runtime_username_available(
    username: str,
    config: Mapping[str, Any],
    entrypoint: RegistryUploadHttpEntrypoint,
) -> None:
    normalized = _normalize_runtime_username(username)
    for env_user in _env_principal_user_records(config):
        if normalized == _normalize_web_auth_username(str(env_user.get("username") or "")):
            raise ValueError("username already exists")
    existing = entrypoint.load_sheet_vitrina_runtime_user_by_username(normalized)
    if existing is not None:
        raise ValueError("username already exists")


def _ensure_manage_users_not_exhausted(
    config: Mapping[str, Any],
    entrypoint: RegistryUploadHttpEntrypoint,
    *,
    candidate_user_id: str,
    candidate_allowed_sections: Sequence[str],
    candidate_manage_users: bool,
    candidate_is_active: bool,
) -> None:
    if _active_manage_users_count_after(
        config,
        entrypoint,
        candidate_user_id=candidate_user_id,
        candidate_allowed_sections=candidate_allowed_sections,
        candidate_manage_users=candidate_manage_users,
        candidate_is_active=candidate_is_active,
    ) < 1:
        raise ValueError("cannot disable or demote the last admin/manage-users access")


def _active_manage_users_count_after(
    config: Mapping[str, Any],
    entrypoint: RegistryUploadHttpEntrypoint,
    *,
    candidate_user_id: str,
    candidate_allowed_sections: Sequence[str],
    candidate_manage_users: bool,
    candidate_is_active: bool,
) -> int:
    count = 0
    operator = config.get("operator") if isinstance(config.get("operator"), Mapping) else {}
    if bool(config.get("enabled")) and str(operator.get("username") or "").strip():
        count += 1
    runtime_payload = entrypoint.handle_sheet_vitrina_users_list_request()
    for user in runtime_payload.get("users", []):
        if not isinstance(user, Mapping):
            continue
        user_id = str(user.get("user_id") or "")
        is_active = bool(user.get("is_active"))
        allowed_sections = _normalize_public_allowed_sections(
            user.get("allowed_sections"),
            role=str(user.get("role") or ""),
        )
        manage_users = bool(user.get("manage_users"))
        if user_id == candidate_user_id:
            is_active = bool(candidate_is_active)
            allowed_sections = [str(section or "").strip() for section in candidate_allowed_sections]
            manage_users = bool(candidate_manage_users)
        if is_active and manage_users and WEB_AUTH_SECTION_SETTINGS in allowed_sections:
            count += 1
    return count


def _hash_pbkdf2_password(password: str) -> str:
    salt = os.urandom(16)
    iterations = 260_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${_base64url_encode(salt)}${_base64url_encode(digest)}"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _write_redirect_response(
    handler: BaseHTTPRequestHandler,
    status: HTTPStatus,
    location: str,
    *,
    headers: Mapping[str, str] | None = None,
) -> None:
    body = b""
    handler.send_response(status.value)
    handler.send_header("Location", location)
    handler.send_header("Cache-Control", "private, no-store")
    handler.send_header("Referrer-Policy", "no-referrer")
    for key, value in (headers or {}).items():
        handler.send_header(str(key), str(value))
    handler.send_header("Content-Length", "0")
    handler.end_headers()
    _write_response_body(handler, body)


def _load_login_payload(handler: BaseHTTPRequestHandler) -> dict[str, str]:
    raw_length = handler.headers.get("Content-Length", "").strip()
    if not raw_length:
        raise ValueError("login request body is required")
    try:
        content_length = int(raw_length)
    except ValueError as exc:
        raise ValueError("Content-Length must be integer") from exc
    if content_length <= 0:
        raise ValueError("login request body must not be empty")
    raw_body = handler.rfile.read(content_length)
    content_type = str(handler.headers.get("Content-Type", "") or "").lower()
    if "application/json" in content_type:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("login JSON must be valid") from exc
        if not isinstance(payload, Mapping):
            raise ValueError("login JSON must be an object")
        return {str(key): str(value) for key, value in payload.items()}
    form = urllib_parse.parse_qs(raw_body.decode("utf-8"), keep_blank_values=True)
    return {key: str(values[0] if values else "") for key, values in form.items()}


def _handler_runtime_entrypoint(handler: BaseHTTPRequestHandler) -> RegistryUploadHttpEntrypoint | None:
    candidate = getattr(handler, "runtime_entrypoint", None)
    from packages.application.secondary_service_entrypoints import RuntimeUserReadEntrypoint
    return candidate if isinstance(candidate, (RegistryUploadHttpEntrypoint, RuntimeUserReadEntrypoint)) else None


def _match_web_auth_principal(
    username: str,
    password: str,
    config: Mapping[str, Any],
    entrypoint: RegistryUploadHttpEntrypoint | None,
) -> dict[str, str] | None:
    normalized_username = _normalize_web_auth_username(username)
    operator = config.get("operator") if isinstance(config.get("operator"), Mapping) else {}
    if (
        normalized_username == _normalize_web_auth_username(str(operator.get("username") or ""))
        and _verify_pbkdf2_password(password, str(operator.get("password_hash") or ""))
    ):
        return {
            "username": str(operator.get("username") or username),
            "role": WEB_AUTH_ROLE_ADMIN,
            "trusted_bootstrap_owner": True,
            "display_name": str(operator.get("display_name") or username),
            "allowed_sections": list(
                operator.get("allowed_sections")
                or _default_allowed_sections_for_role(WEB_AUTH_ROLE_ADMIN)
            ),
            "manage_users": True,
        }
    runtime_user = _load_runtime_user_by_username(entrypoint, normalized_username)
    if (
        runtime_user
        and bool(runtime_user.get("is_active"))
        and _verify_pbkdf2_password(password, str(runtime_user.get("password_hash") or ""))
    ):
        role = _normalize_runtime_role(runtime_user.get("role"))
        if role:
            return {
                "username": str(runtime_user.get("username") or username),
                "role": role,
                "display_name": str(runtime_user.get("display_name") or runtime_user.get("username") or username),
                "allowed_sections": _normalize_public_allowed_sections(runtime_user.get("allowed_sections"), role=role),
                "manage_users": bool(runtime_user.get("manage_users")),
            }
    supplier = config.get("supplier") if isinstance(config.get("supplier"), Mapping) else {}
    if (
        bool(supplier.get("enabled"))
        and normalized_username == _normalize_web_auth_username(str(supplier.get("username") or ""))
        and _verify_pbkdf2_password(password, str(supplier.get("password_hash") or ""))
    ):
        return {
            "username": str(supplier.get("username") or username),
            "role": WEB_AUTH_ROLE_SUPPLIER,
            "display_name": str(supplier.get("display_name") or username),
            "allowed_sections": _default_allowed_sections_for_role(WEB_AUTH_ROLE_SUPPLIER),
            "manage_users": False,
        }
    return None


def _authenticated_web_user(handler: BaseHTTPRequestHandler, config: Mapping[str, Any]) -> dict[str, str] | None:
    if hasattr(handler, "_web_request_user"):
        return handler._web_request_user
    user = _resolve_authenticated_web_user(handler, config)
    if getattr(handler, "_web_auth_request_active", False):
        handler._web_request_user = user
    return user


def _resolve_authenticated_web_user(handler: BaseHTTPRequestHandler, config: Mapping[str, Any]) -> dict[str, str] | None:
    cookie_value = _request_cookie(handler, WEB_AUTH_COOKIE_NAME)
    if not cookie_value or "." not in cookie_value:
        return None
    payload_b64, signature_b64 = cookie_value.rsplit(".", 1)
    expected_signature = _base64url_encode(
        hmac.new(
            str(config.get("session_secret") or "").encode("utf-8"),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
    )
    if not hmac.compare_digest(signature_b64, expected_signature):
        return None
    try:
        payload = json.loads(_base64url_decode(payload_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, Mapping):
        return None
    username = str(payload.get("u") or "")
    expires_at = int(payload.get("exp") or 0)
    if expires_at < int(time.time()):
        return None
    role = str(payload.get("r") or "").strip() or WEB_AUTH_ROLE_OPERATOR
    operator = config.get("operator") if isinstance(config.get("operator"), Mapping) else {}
    if (
        _normalize_web_auth_username(username) == _normalize_web_auth_username(str(operator.get("username") or ""))
        and role in {WEB_AUTH_ROLE_ADMIN, WEB_AUTH_ROLE_OPERATOR}
    ):
        return {
            "username": str(operator.get("username") or username),
            "role": WEB_AUTH_ROLE_ADMIN,
            "trusted_bootstrap_owner": True,
            "display_name": str(payload.get("d") or operator.get("display_name") or username),
            "allowed_sections": list(
                operator.get("allowed_sections")
                or _default_allowed_sections_for_role(WEB_AUTH_ROLE_ADMIN)
            ),
            "manage_users": True,
        }
    runtime_user = _load_runtime_user_by_username(
        _handler_runtime_entrypoint(handler),
        _normalize_web_auth_username(username),
    )
    runtime_role = _normalize_runtime_role(runtime_user.get("role") if runtime_user else "")
    if (
        runtime_user
        and bool(runtime_user.get("is_active"))
        and runtime_role
        and role == runtime_role
    ):
        return {
            "username": str(runtime_user.get("username") or username),
            "role": runtime_role,
            "display_name": str(payload.get("d") or runtime_user.get("display_name") or runtime_user.get("username") or username),
            "allowed_sections": _normalize_public_allowed_sections(runtime_user.get("allowed_sections"), role=runtime_role),
            "manage_users": bool(runtime_user.get("manage_users")),
        }
    supplier = config.get("supplier") if isinstance(config.get("supplier"), Mapping) else {}
    if (
        bool(supplier.get("enabled"))
        and _normalize_web_auth_username(username) == _normalize_web_auth_username(str(supplier.get("username") or ""))
        and role == WEB_AUTH_ROLE_SUPPLIER
    ):
        return {
            "username": str(supplier.get("username") or username),
            "role": WEB_AUTH_ROLE_SUPPLIER,
            "display_name": str(payload.get("d") or supplier.get("display_name") or username),
            "allowed_sections": _default_allowed_sections_for_role(WEB_AUTH_ROLE_SUPPLIER),
            "manage_users": False,
        }
    return None


def _build_session_cookie(
    handler: BaseHTTPRequestHandler,
    username: str,
    config: Mapping[str, Any],
    *,
    role: str,
    display_name: str,
) -> str:
    max_age = int(config.get("max_age") or WEB_AUTH_DEFAULT_MAX_AGE_SECONDS)
    payload = _base64url_encode(
        json.dumps(
            {
                "u": username,
                "r": role,
                "d": display_name,
                "exp": int(time.time()) + max_age,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signature = _base64url_encode(
        hmac.new(
            str(config.get("session_secret") or "").encode("utf-8"),
            payload.encode("ascii"),
            hashlib.sha256,
        ).digest()
    )
    return _session_cookie_header(
        handler,
        f"{payload}.{signature}",
        max_age=max_age,
    )


def _expired_session_cookie(handler: BaseHTTPRequestHandler) -> str:
    return _session_cookie_header(handler, "", max_age=0)


def _session_cookie_header(handler: BaseHTTPRequestHandler, value: str, *, max_age: int) -> str:
    parts = [
        f"{WEB_AUTH_COOKIE_NAME}={value}",
        "Path=/",
        "HttpOnly",
        "SameSite=Lax",
        f"Max-Age={max(0, int(max_age))}",
    ]
    if _request_origin(handler).startswith("https://"):
        parts.append("Secure")
    return "; ".join(parts)


def _verify_pbkdf2_password(password: str, encoded_hash: str) -> bool:
    try:
        algorithm, raw_iterations, salt_b64, digest_b64 = encoded_hash.split("$", 3)
        iterations = int(raw_iterations)
    except ValueError:
        return False
    if algorithm != "pbkdf2_sha256" or iterations < 100_000:
        return False
    try:
        salt = _base64url_decode(salt_b64)
        expected = _base64url_decode(digest_b64)
    except ValueError:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def _request_cookie(handler: BaseHTTPRequestHandler, name: str) -> str:
    cookie_header = str(handler.headers.get("Cookie", "") or "")
    for part in cookie_header.split(";"):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        if key.strip() == name:
            return value.strip()
    return ""


def _base64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _base64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode((value + padding).encode("ascii"))
    except (binascii.Error, UnicodeEncodeError) as exc:
        raise ValueError("invalid base64url value") from exc


def _safe_next_path(value: str) -> str:
    next_path = str(value or "").strip() or DEFAULT_SHEET_WEB_VITRINA_UI_PATH
    if not next_path.startswith("/") or next_path.startswith("//"):
        return DEFAULT_SHEET_WEB_VITRINA_UI_PATH
    if next_path.startswith(DEFAULT_WEB_AUTH_LOGIN_PATH):
        return DEFAULT_SHEET_WEB_VITRINA_UI_PATH
    return next_path


def _normalize_web_auth_username(value: str) -> str:
    return str(value or "").strip().lower()


def _normalize_runtime_role(value: Any) -> str:
    role = str(value or "").strip()
    return role if role in WEB_AUTH_RUNTIME_ROLES else ""


def _role_has_full_operator_access(role: str) -> bool:
    return str(role or "").strip() in WEB_AUTH_FULL_OPERATOR_ROLES


def _role_has_supply_operator_access(role: str) -> bool:
    return str(role or "").strip() in WEB_AUTH_SUPPLY_OPERATOR_ROLES


def _user_allowed_sections(user: Mapping[str, Any]) -> list[str]:
    if user.get("trusted_bootstrap_owner") is True and str(user.get("role") or "").strip() == WEB_AUTH_ROLE_ADMIN:
        return list(WEB_AUTH_SECTION_IDS)
    return _normalize_public_allowed_sections(user.get("allowed_sections"), role=str(user.get("role") or ""))


def _user_has_section_access(user: Mapping[str, Any], section_id: str) -> bool:
    if str(user.get("role") or "").strip() == WEB_AUTH_ROLE_SUPPLIER:
        return False
    return str(section_id or "").strip() in _user_allowed_sections(user)


def _user_can_manage_users(user: Mapping[str, Any]) -> bool:
    return bool(user.get("manage_users")) and _user_has_section_access(user, WEB_AUTH_SECTION_SETTINGS)


def _allowed_unified_tabs_for_user(user: Mapping[str, Any]) -> list[str]:
    sections = _user_allowed_sections(user)
    tabs = _allowed_unified_tabs_for_sections(sections)
    explicit_sections = _normalize_public_allowed_sections(user.get("allowed_sections"), role=str(user.get("role") or ""))
    if _finance_navigation_is_available(role=str(user.get("role") or ""), allowed_sections=explicit_sections):
        tabs.append("finance")
    return tabs


def _allowed_unified_tabs_for_sections(allowed_sections: Sequence[str]) -> list[str]:
    allowed = {str(section or "").strip() for section in allowed_sections}
    return [
        tab_id
        for tab_id, section_id in WEB_AUTH_UNIFIED_TAB_SECTIONS.items()
        if section_id in allowed
    ]


def _allowed_unified_tabs_for_role(role: str) -> list[str]:
    return _allowed_unified_tabs_for_sections(_default_allowed_sections_for_role(role))


def _default_unified_tab_for_role(role: str) -> str:
    tabs = _allowed_unified_tabs_for_role(role)
    return tabs[0] if tabs else "vitrina"


def _default_unified_tab_for_sections(allowed_sections: Sequence[str]) -> str:
    tabs = _allowed_unified_tabs_for_sections(allowed_sections)
    return tabs[0] if tabs else "vitrina"


def _ensure_cycle_dispatch_access(handler, parsed):
    # This is a fixed local service transport, not a public unauthenticated route.
    if not _web_auth_config().get('enabled') or handler.client_address[0] not in {'127.0.0.1', '::1'}:
        _write_json_response(handler, HTTPStatus.FORBIDDEN, {'error': 'authenticated local cycle transport required'})
        return False
    return _ensure_admin_role(handler, parsed.path)


def _required_section_for_path(path: str) -> str:
    normalized = str(path or "").split("?", 1)[0]
    if normalized.startswith(DEFAULT_POLICY_OPERATIONS_PATH):
        kind=normalized[len(DEFAULT_POLICY_OPERATIONS_PATH):].split('/',1)[0]
        return WEB_AUTH_SECTION_SUPPLY if kind=='wb_incident_policy' else WEB_AUTH_SECTION_SETTINGS
    if normalized in {
        DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
        DEFAULT_VITRINA_DAY_INDICATOR_PATH,
        DEFAULT_SHEET_WEB_VITRINA_PERFORMANCE_PATH,
        DEFAULT_SHEET_WEB_VITRINA_BUSINESS_PROJECTION_STATUS_PATH,
        DEFAULT_SHEET_WEB_VITRINA_GROUP_REFRESH_PATH,
        DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH,
        DEFAULT_SHEET_REFRESH_PATH,
        DEFAULT_SHEET_LOAD_PATH,
        DEFAULT_SHEET_STATUS_PATH,
        DEFAULT_SHEET_JOB_PATH,
        DEFAULT_SELLER_PORTAL_SESSION_CHECK_PATH,
        DEFAULT_SELLER_PORTAL_RECOVERY_STATUS_PATH,
        DEFAULT_SELLER_PORTAL_RECOVERY_START_PATH,
        DEFAULT_SHEET_WEB_VITRINA_SELLER_RECOVERY_START_PATH,
        DEFAULT_SELLER_PORTAL_RECOVERY_STOP_PATH,
        DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
    }:
        return WEB_AUTH_SECTION_VITRINA
    if normalized in {
        DEFAULT_SHEET_DAILY_REPORT_PATH,
        DEFAULT_SHEET_STOCK_REPORT_PATH,
        DEFAULT_SHEET_PLAN_REPORT_PATH,
        DEFAULT_SHEET_WB_FINANCE_REPORT_PATH,
        DEFAULT_SHEET_PLAN_REPORT_BASELINE_TEMPLATE_PATH,
        DEFAULT_SHEET_PLAN_REPORT_BASELINE_UPLOAD_PATH,
        DEFAULT_SHEET_PLAN_REPORT_BASELINE_STATUS_PATH,
    } or normalized == DEFAULT_PARTNER_REPORT_PREFIX or normalized.startswith(
        DEFAULT_PARTNER_REPORT_PREFIX + "/"
    ):
        return WEB_AUTH_SECTION_REPORTS
    if normalized in {DEFAULT_SETTINGS_UI_PATH, "/v1/business-data-maintenance/activity", "/v1/business-data-cycle/dispatch"}:
        return WEB_AUTH_SECTION_SETTINGS
    if normalized == DEFAULT_INSTRUCTIONS_UI_PATH:
        return WEB_AUTH_SECTION_INSTRUCTIONS
    if (
        normalized == DEFAULT_NOMENCLATURE_PATH
        or normalized.startswith(DEFAULT_NOMENCLATURE_PATH + "/")
        or normalized == DEFAULT_NOMENCLATURE_EXPORT_PATH
        or normalized == DEFAULT_NOMENCLATURE_IMPORT_PATH
        or normalized == DEFAULT_TRADE_DOCUMENTS_PATH
        or normalized.startswith(DEFAULT_TRADE_DOCUMENTS_PATH + "/")
        or normalized == DEFAULT_MANAGEMENT_TAX_PATH
        or normalized == DEFAULT_CALCULATION_PARAMETERS_PATH
        or normalized == DEFAULT_CALCULATION_PARAMETERS_PREVIEW_PATH
        or normalized == DEFAULT_PROXY_V4_PARAMETERS_PATH
        or normalized == DEFAULT_PROXY_V4_PARAMETERS_PREVIEW_PATH
        or normalized == DEFAULT_AUTO_UPDATES_PATH
        or normalized == DEFAULT_SOURCES_SESSIONS_PATH
        or normalized == DEFAULT_SHEET_WEB_VITRINA_AUTO_SCHEDULES_PATH
        or normalized == DEFAULT_SHEET_WEB_VITRINA_AUTO_SCHEDULES_RUN_NOW_PATH
    ):
        return WEB_AUTH_SECTION_SETTINGS
    if (
        normalized == DEFAULT_SHEET_FEEDBACKS_PATH
        or normalized.startswith(DEFAULT_SHEET_FEEDBACKS_PATH + "/")
    ):
        return WEB_AUTH_SECTION_FEEDBACKS
    if normalized.startswith("/v1/sheet-vitrina-v1/ads/"):
        return WEB_AUTH_SECTION_ADS
    if normalized.startswith("/v1/sheet-vitrina-v1/prices/"):
        return WEB_AUTH_SECTION_PRICES
    if normalized == DEFAULT_SKU_MANAGEMENT_PATH or normalized.startswith(DEFAULT_SKU_MANAGEMENT_PATH + "/"):
        return WEB_AUTH_SECTION_SKU_MANAGEMENT
    if normalized.startswith("/v1/sheet-vitrina-v1/research/"):
        return WEB_AUTH_SECTION_RESEARCH
    if normalized == "/v1/sheet-vitrina-v1/operations" or normalized.startswith("/v1/sheet-vitrina-v1/operations/"):
        return WEB_AUTH_SECTION_SUPPLY
    if normalized in {DEFAULT_STOCK_MONITOR_PATH, DEFAULT_STOCK_MONITOR_PATH + "/refresh"}:
        return WEB_AUTH_SECTION_SUPPLY
    if normalized == DEFAULT_WAREHOUSES_PATH or normalized.startswith(DEFAULT_WAREHOUSES_PREFIX):
        return WEB_AUTH_SECTION_SUPPLY
    if normalized.startswith("/v1/sheet-vitrina-v1/supply/"):
        return WEB_AUTH_SECTION_SUPPLY
    return ""


def _operator_domains_for_user(user: Mapping[str, Any]) -> frozenset[str]:
    """Source grants are applied before journal counts, rows and exact reads."""
    domains = set()
    if _user_can_access_path(user, DEFAULT_TRADE_DOCUMENTS_PATH):
        domains.add('trade_document_library')
    if _user_has_section_access(user, WEB_AUTH_SECTION_SETTINGS):
        domains.add('nomenclature')
    if _user_has_section_access(user, WEB_AUTH_SECTION_SUPPLY):
        domains.update(('ff_pool_document', 'factory_order_dataset', 'fulfillment_services', 'supplier_factual_date', 'supplier_financial_document', 'cny_account_document', 'facility_mapping'))
    if _user_can_access_path(user, DEFAULT_SUPPLIER_SHIPMENTS_PATH):
        domains.add('supplier_shipment')
    if (_user_has_section_access(user, WEB_AUTH_SECTION_SUPPLY)
            and _user_can_access_path(user, DEFAULT_SUPPLIER_SHIPMENTS_PATH + '/source/contract')):
        domains.add('supplier_contract')
    if _user_has_section_access(user, WEB_AUTH_SECTION_REPORTS):
        domains.update(('plan_report_baseline', 'partner_report_settings'))
    if _role_has_full_operator_access(str(user.get('role') or '').strip()):
        domains.update(('registry_bundle_upload', 'cost_price_upload'))
    from packages.application.operator_policy import KINDS as POLICY_KINDS, PATH as POLICY_PATH
    for kind in POLICY_KINDS:
        native_grant = _user_can_access_path(user, POLICY_PATH + kind + '/')
        if native_grant:
            domains.add(kind)
    from packages.application.operator_external_operations import SURFACES
    for domain, (_surface, _label, native_path) in SURFACES.items():
        if _user_can_access_path(user,native_path):domains.add(domain)
    if _user_has_section_access(user,WEB_AUTH_SECTION_FEEDBACKS):
        domains.update(('feedback_complaint','buyer_support'))
        if _user_has_section_access(user,WEB_AUTH_PERMISSION_FEEDBACKS_AI_REVIEW):domains.add('feedback_reply')
        if _user_has_section_access(user,WEB_AUTH_PERMISSION_FEEDBACKS_AUTOANSWERS_ADMIN):domains.add('autoanswers_settings')

    if _user_has_section_access(user,WEB_AUTH_SECTION_ADS):domains.add('cleaner_operations')
    from packages.application.operator_business_settings import DOMAIN,NATIVE_PATHS
    if any(_user_can_access_path(user,path) for path in NATIVE_PATHS.values()):domains.add(DOMAIN)
    if _user_can_access_path(user,DEFAULT_SHEET_FEEDBACKS_AI_PROMPT_PATH):domains.add('feedback_analysis_settings')
    if _user_can_access_path(user,DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_SCHEDULES_PATH):domains.add('feedback_complaint_schedules')
    if _user_can_access_path(user,DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUN_NOW_PATH):domains.add('feedback_complaint_run')
    if _user_can_access_path(user,DEFAULT_SKU_INVENTORY_BALANCE_APPLY_JOBS_PATH):domains.add('inventory_balance_jobs')
    if _user_can_access_path(user,DEFAULT_SHEET_PRICES_SPP_TEST_STATUS_PATH):domains.add('spp_test_jobs')
    return frozenset(domains)


def _user_can_access_path(user: Mapping[str, Any], path: str, *, query: str = "") -> bool:
    normalized = str(path or "").split("?", 1)[0]
    role = str(user.get("role") or "").strip()
    if normalized in {"/sheet-vitrina-v1/supplier-view", "/sheet-vitrina-v1/supply-view"} or normalized == "/v1/sheet-vitrina-v1/supply/supplier-view" or normalized.startswith("/v1/sheet-vitrina-v1/supply/supplier-view/"):
        return role != WEB_AUTH_ROLE_SUPPLIER and _user_has_section_access(user, WEB_AUTH_SECTION_SUPPLY)
    if normalized == '/sheet-vitrina-v1/operations' or normalized == '/v1/sheet-vitrina-v1/operations' or normalized.startswith('/v1/sheet-vitrina-v1/operations/'):
        return bool(_operator_domains_for_user(user))
    if normalized == DEFAULT_AUTO_UPDATES_MONITORING_PATH:
        return role != WEB_AUTH_ROLE_SUPPLIER and any(
            _user_has_section_access(user, section)
            for section in (
                WEB_AUTH_SECTION_SETTINGS,
                WEB_AUTH_SECTION_FEEDBACKS,
                WEB_AUTH_SECTION_PRICES,
            )
        )
    if normalized == METRIC_DIRECTORY_PATH:
        return all(_user_has_section_access(user, section)
                   for section in (WEB_AUTH_SECTION_SETTINGS, WEB_AUTH_SECTION_VITRINA))
    if normalized == NOTIFICATION_PREFS_PATH:
        return any(_user_has_section_access(user, section)
                   for section in (WEB_AUTH_SECTION_SETTINGS, WEB_AUTH_SECTION_SUPPLY, WEB_AUTH_SECTION_ADS))
    if normalized == DEFAULT_SETTINGS_USERS_PATH or normalized.startswith(DEFAULT_SETTINGS_USERS_PATH + "/"):
        return _user_can_manage_users(user)
    if normalized == DEFAULT_SHEET_WEB_VITRINA_UI_PATH:
        return role != WEB_AUTH_ROLE_SUPPLIER and bool(_allowed_unified_tabs_for_user(user))
    if normalized == DEFAULT_SHEET_OPERATOR_UI_PATH:
        embedded_tab = ""
        try:
            embedded_tab = _resolve_operator_embedded_tab_from_query(query)
        except ValueError:
            return role != WEB_AUTH_ROLE_SUPPLIER and bool(_allowed_unified_tabs_for_user(user))
        if embedded_tab:
            section_id = WEB_AUTH_UNIFIED_TAB_SECTIONS.get(embedded_tab, "")
            return bool(section_id) and _user_has_section_access(user, section_id)
        return role != WEB_AUTH_ROLE_SUPPLIER and bool(_allowed_unified_tabs_for_user(user))
    if normalized == DEFAULT_SHEET_SUPPLIER_UI_PATH:
        return role == WEB_AUTH_ROLE_SUPPLIER or _user_has_section_access(user, WEB_AUTH_SECTION_SUPPLY)
    if normalized == DEFAULT_SUPPLIER_SHIPMENTS_PATH or normalized.startswith(DEFAULT_SUPPLIER_SHIPMENTS_PATH + "/"):
        return role == WEB_AUTH_ROLE_SUPPLIER or _user_has_section_access(user, WEB_AUTH_SECTION_SUPPLY)
    if normalized in {
        DEFAULT_SELLER_PORTAL_SESSION_CHECK_PATH,
        DEFAULT_SELLER_PORTAL_RECOVERY_STATUS_PATH,
        DEFAULT_SELLER_PORTAL_RECOVERY_START_PATH,
        DEFAULT_SELLER_PORTAL_RECOVERY_STOP_PATH,
        DEFAULT_SELLER_PORTAL_RECOVERY_FINISH_PATH,
        DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
    }:
        return _user_has_section_access(user, WEB_AUTH_SECTION_SETTINGS) or _user_has_section_access(
            user, WEB_AUTH_SECTION_VITRINA
        )
    if normalized == DEFAULT_SELLER_PORTAL_VIEWER_AUTH_PATH or normalized.startswith(DEFAULT_SELLER_PORTAL_VIEWER_PREFIX):
        return _user_has_section_access(user, WEB_AUTH_SECTION_SETTINGS)
    if normalized in {
        DEFAULT_WB_BUYER_SESSION_CHECK_PATH,
        DEFAULT_WB_BUYER_RECOVERY_STATUS_PATH,
        DEFAULT_WB_BUYER_RECOVERY_START_PATH,
        DEFAULT_WB_BUYER_RECOVERY_STOP_PATH,
        DEFAULT_WB_BUYER_RECOVERY_FINISH_PATH,
        DEFAULT_WB_BUYER_RECOVERY_LAUNCHER_PATH,
        DEFAULT_WB_BUYER_VIEWER_AUTH_PATH,
    }:
        return _user_has_section_access(user, WEB_AUTH_SECTION_SETTINGS) if normalized == DEFAULT_WB_BUYER_VIEWER_AUTH_PATH else (
            _user_has_section_access(user, WEB_AUTH_SECTION_SETTINGS) or _user_has_section_access(user, WEB_AUTH_SECTION_PRICES)
        )
    if normalized in {
        DEFAULT_WB_SUPPLIES_TRANSIT_COST_CHECK_PATH,
        DEFAULT_WB_SUPPLIES_TRANSIT_COST_STATUS_PATH,
    }:
        return _user_has_section_access(user, WEB_AUTH_SECTION_SETTINGS) or _user_has_section_access(
            user, WEB_AUTH_SECTION_SUPPLY
        )
    required_section = _required_section_for_path(normalized)
    if required_section:
        return _user_has_section_access(user, required_section)
    return _role_has_full_operator_access(role)


def _load_runtime_user_by_username(
    entrypoint: RegistryUploadHttpEntrypoint | None,
    username: str,
) -> dict[str, Any] | None:
    normalized_username = _normalize_web_auth_username(username)
    if not entrypoint or not normalized_username:
        return None
    try:
        return entrypoint.load_sheet_vitrina_runtime_user_by_username(normalized_username)
    except Exception:
        return None


def _allowed_roles_for_path(path: str) -> set[str]:
    normalized = str(path or "").split("?", 1)[0]
    full_operator_roles = set(WEB_AUTH_FULL_OPERATOR_ROLES)
    supply_operator_roles = set(WEB_AUTH_SUPPLY_OPERATOR_ROLES)
    if normalized.startswith(DEFAULT_POLICY_OPERATIONS_PATH):
        kind=normalized[len(DEFAULT_POLICY_OPERATIONS_PATH):].split('/',1)[0]
        return supply_operator_roles if kind=='wb_incident_policy' else full_operator_roles
    if normalized == DEFAULT_SHEET_WEB_VITRINA_UI_PATH:
        return supply_operator_roles
    if normalized == DEFAULT_SHEET_OPERATOR_UI_PATH:
        return supply_operator_roles
    if normalized == DEFAULT_SETTINGS_USERS_PATH or normalized.startswith(DEFAULT_SETTINGS_USERS_PATH + "/"):
        return {WEB_AUTH_ROLE_ADMIN}
    if normalized in {DEFAULT_SETTINGS_UI_PATH, "/v1/business-data-maintenance/activity"}:
        return full_operator_roles
    if normalized == DEFAULT_INSTRUCTIONS_UI_PATH:
        return full_operator_roles
    if normalized == DEFAULT_SHEET_SUPPLIER_UI_PATH:
        return full_operator_roles | {WEB_AUTH_ROLE_SUPPLIER}
    if normalized == DEFAULT_SUPPLIER_SHIPMENTS_PATH or normalized.startswith(DEFAULT_SUPPLIER_SHIPMENTS_PATH + "/"):
        return supply_operator_roles | {WEB_AUTH_ROLE_SUPPLIER}
    if normalized.startswith("/v1/sheet-vitrina-v1/supply/"):
        return supply_operator_roles
    return full_operator_roles


def _is_json_route(path: str, handler: BaseHTTPRequestHandler) -> bool:
    accept = str(handler.headers.get("Accept", "") or "").lower()
    return _is_json_path(path) or "application/json" in accept


def _is_json_path(path: str) -> bool:
    return str(path or "").startswith("/v1/")


def _truthy_env(name: str) -> bool:
    return str(os.environ.get(name, "") or "").strip().lower() in {"1", "true", "yes", "on"}


def _safe_positive_int(value: Any, default: int) -> int:
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        return default
    return normalized if normalized > 0 else default


def _build_content_disposition(disposition: str, filename: str) -> str:
    raw_filename = str(filename or "").strip() or "download.bin"
    ascii_fallback = "".join(char if ord(char) < 128 and char not in {'"', "\\"} else "_" for char in raw_filename)
    ascii_fallback = ascii_fallback or "download.bin"
    encoded = urllib_parse.quote(raw_filename, safe="")
    return f"{disposition}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"


def _build_sheet_job_url(job_path: str, job_id: str) -> str:
    return f"{job_path}?{urllib_parse.urlencode({'job_id': job_id})}"


def _build_sheet_job_download_url(job_path: str, job_id: str) -> str:
    return (
        f"{job_path}?"
        f"{urllib_parse.urlencode({'job_id': job_id, 'format': 'text', 'download': '1'})}"
    )


def _with_sheet_job_urls(payload: Mapping[str, Any], job_path: str) -> dict[str, Any]:
    normalized = dict(payload)
    job_id = str(normalized.get("job_id", "") or "").strip()
    if not job_id:
        return normalized
    operation = str(normalized.get("operation", "") or "job").strip()
    normalized["job_path"] = _build_sheet_job_url(job_path, job_id)
    normalized["download_path"] = _build_sheet_job_download_url(job_path, job_id)
    normalized["log_filename"] = f"sheet-vitrina-v1-{operation}-{job_id}.txt"
    return normalized


def _seller_recovery_launcher_unavailable_payload(
    status_payload: Mapping[str, Any] | None,
    *,
    error: str = "",
) -> dict[str, Any]:
    status = dict(status_payload or {})
    run_status = str(status.get("run_status") or status.get("status") or "idle").strip() or "idle"
    run_id = str(status.get("run_id") or status.get("current_run_id") or "").strip()
    run_is_final = bool(status.get("run_is_final")) or run_status in {"completed", "not_needed", "stopped", "timeout", "error"}
    if bool(status.get("requested_run_mismatch")):
        code = "run_replaced"
    elif not run_id or run_status == "idle":
        code = "no_active_run"
    elif run_status == "starting":
        code = "run_starting"
    elif run_status == "awaiting_login":
        code = "launcher_artifact_missing"
    elif run_is_final:
        code = "run_final"
    else:
        code = "launcher_not_ready"
    reason = str(status.get("reason") or status.get("summary") or status.get("message") or error or "").strip()
    if not reason:
        reason = "seller recovery launcher is not ready for the current run"
    return {
        "error": f"seller portal recovery launcher unavailable: {reason}",
        "status": "launcher_unavailable",
        "launcher_status": code,
        "run_id": run_id,
        "run_status": run_status,
        "running": bool(status.get("running")),
        "launcher_ready": False,
        "can_download_launcher": False,
        "can_open_login_window": bool(status.get("can_open_login_window")),
        "launcher_url": "",
        "launcher_download_path": str(status.get("launcher_download_path") or DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH),
        "summary": str(status.get("summary") or reason),
        "reason": reason,
        "final_marker": str(status.get("final_marker") or ""),
        "run_final_status": str(status.get("run_final_status") or ""),
        "retryable": code in {"run_starting", "launcher_not_ready", "launcher_artifact_missing"},
    }


def _with_complaints_sync_job_urls(payload: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    run_id = str(normalized.get("run_id", "") or "").strip()
    if not run_id:
        return normalized
    normalized["poll_url"] = (
        f"{DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SYNC_STATUS_JOB_PATH}?"
        f"{urllib_parse.urlencode({'run_id': run_id})}"
    )
    normalized["complaints_url"] = DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_PATH
    return normalized


def _with_complaints_submit_job_urls(payload: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    run_id = str(normalized.get("run_id", "") or "").strip()
    if not run_id:
        return normalized
    normalized["poll_url"] = (
        f"{DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SUBMIT_JOB_PATH}?"
        f"{urllib_parse.urlencode({'run_id': run_id})}"
    )
    normalized["complaints_url"] = DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_PATH
    return normalized


def _auto_complaints_error_payload(exc: SheetVitrinaV1FeedbacksAutoComplaintsError) -> dict[str, Any]:
    payload = {"error": str(exc)}
    reason = str(getattr(exc, "reason", "") or "").strip()
    status = str(getattr(exc, "status", "") or reason).strip()
    if status:
        payload["status"] = status
    if reason:
        payload["reason"] = reason
    return payload


def _with_factory_order_dataset_urls(payload: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    normalized["stock_ff_onec_check_path"] = DEFAULT_FACTORY_ORDER_STOCK_FF_ONEC_CHECK_PATH
    normalized["stock_ff_onec_xlsx_path"] = DEFAULT_FACTORY_ORDER_STOCK_FF_ONEC_XLSX_PATH
    normalized["datasets"] = _map_dataset_urls(normalized.get("datasets"))
    manual_state = normalized.get("manual_factory_inbound_dataset")
    if isinstance(manual_state, Mapping):
        mapped_manual = _map_dataset_urls({DATASET_INBOUND_FACTORY_TO_FF: manual_state})
        normalized["manual_factory_inbound_dataset"] = mapped_manual.get(DATASET_INBOUND_FACTORY_TO_FF, manual_state)
    last_result = normalized.get("last_result")
    if isinstance(last_result, Mapping):
        nested = dict(last_result)
        nested["stock_ff_onec_check_path"] = DEFAULT_FACTORY_ORDER_STOCK_FF_ONEC_CHECK_PATH
        nested["stock_ff_onec_xlsx_path"] = DEFAULT_FACTORY_ORDER_STOCK_FF_ONEC_XLSX_PATH
        nested["datasets"] = _map_dataset_urls(nested.get("datasets"))
        manual_nested = nested.get("manual_factory_inbound_dataset")
        if isinstance(manual_nested, Mapping):
            mapped_manual_nested = _map_dataset_urls({DATASET_INBOUND_FACTORY_TO_FF: manual_nested})
            nested["manual_factory_inbound_dataset"] = mapped_manual_nested.get(DATASET_INBOUND_FACTORY_TO_FF, manual_nested)
        normalized["last_result"] = nested
    return normalized


def _with_wb_regional_urls(payload: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    normalized["recommendations_zip_path"] = DEFAULT_WB_REGIONAL_RECOMMENDATIONS_ZIP_PATH
    normalized["planning_options_path"] = DEFAULT_WB_REGIONAL_PLANNING_OPTIONS_PATH
    normalized["shared_datasets"] = _map_dataset_urls(normalized.get("shared_datasets"))
    if isinstance(normalized.get("districts"), list):
        normalized["districts"] = _map_wb_regional_districts(_filter_wb_regional_districts(normalized))
    last_result = normalized.get("last_result")
    if isinstance(last_result, Mapping):
        nested = dict(last_result)
        nested["recommendations_zip_path"] = DEFAULT_WB_REGIONAL_RECOMMENDATIONS_ZIP_PATH
        nested["planning_options_path"] = DEFAULT_WB_REGIONAL_PLANNING_OPTIONS_PATH
        nested["shared_datasets"] = _map_dataset_urls(nested.get("shared_datasets"))
        if isinstance(nested.get("districts"), list):
            nested["districts"] = _map_wb_regional_districts(_filter_wb_regional_districts(nested))
        normalized["last_result"] = nested
    return normalized


def _filter_wb_regional_districts(result_payload: Mapping[str, Any]) -> list[Any]:
    districts = result_payload.get("districts")
    if not isinstance(districts, list):
        return []
    included = set(_wb_regional_included_keys_from_result(result_payload))
    if not included:
        return list(districts)
    filtered: list[Any] = []
    for item in districts:
        if not isinstance(item, Mapping):
            filtered.append(item)
            continue
        district_key = str(item.get("district_key", "") or "").strip().lower()
        if district_key in included:
            filtered.append(item)
    return filtered


def _wb_regional_included_keys_from_result(result_payload: Mapping[str, Any]) -> tuple[str, ...]:
    diagnostics = result_payload.get("diagnostics")
    if isinstance(diagnostics, Mapping):
        parsed = _parse_wb_regional_included_keys(diagnostics.get("included_district_keys"))
        if parsed:
            return parsed
    settings = result_payload.get("settings")
    if isinstance(settings, Mapping):
        parsed = _parse_wb_regional_included_keys(settings.get("included_district_keys"))
        if parsed:
            return parsed
    return tuple(SUPPLY_PLANNING_ZONE_KEYS)


def _parse_wb_regional_included_keys(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        raw_values = [item.strip().lower() for item in value.split(",")]
    elif isinstance(value, (list, tuple)):
        raw_values = [str(item or "").strip().lower() for item in value]
    else:
        return ()
    requested = {item for item in raw_values if item in SUPPLY_PLANNING_ZONE_KEYS}
    return tuple(key for key in SUPPLY_PLANNING_ZONE_KEYS if key in requested)


def _map_dataset_urls(datasets: Any) -> Any:
    if not isinstance(datasets, Mapping):
        return datasets
    mapped: dict[str, Any] = {}
    for dataset_type, raw_value in datasets.items():
        if not isinstance(raw_value, Mapping):
            mapped[str(dataset_type)] = raw_value
            continue
        value = dict(raw_value)
        delete_path = _factory_order_delete_path_for_dataset(str(dataset_type))
        value["delete_path"] = delete_path if delete_path and str(value.get("status", "") or "") == "uploaded" else ""
        value["download_path"] = (
            _factory_order_uploaded_path_for_dataset(str(dataset_type))
            if bool(value.get("file_available"))
            else ""
        )
        mapped[str(dataset_type)] = value
    return mapped


def _map_wb_regional_districts(items: Any) -> Any:
    if not isinstance(items, list):
        return items
    mapped: list[Any] = []
    for raw_value in items:
        if not isinstance(raw_value, Mapping):
            mapped.append(raw_value)
            continue
        value = dict(raw_value)
        district_key = str(value.get("district_key", "") or "").strip().lower()
        value["download_path"] = _wb_regional_district_download_path_for_key(district_key)
        mapped.append(value)
    return mapped


def _factory_order_uploaded_path_for_dataset(dataset_type: str) -> str:
    mapping = {
        DATASET_STOCK_FF: DEFAULT_FACTORY_ORDER_UPLOADED_STOCK_FF_PATH,
        DATASET_INBOUND_FACTORY_TO_FF: DEFAULT_FACTORY_ORDER_UPLOADED_INBOUND_FACTORY_PATH,
        DATASET_INBOUND_FF_TO_WB: DEFAULT_FACTORY_ORDER_UPLOADED_INBOUND_FF_TO_WB_PATH,
    }
    return mapping.get(dataset_type, "")


def _factory_order_delete_path_for_dataset(dataset_type: str) -> str:
    mapping = {
        DATASET_STOCK_FF: DEFAULT_FACTORY_ORDER_DELETE_STOCK_FF_PATH,
        DATASET_INBOUND_FACTORY_TO_FF: DEFAULT_FACTORY_ORDER_DELETE_INBOUND_FACTORY_PATH,
        DATASET_INBOUND_FF_TO_WB: DEFAULT_FACTORY_ORDER_DELETE_INBOUND_FF_TO_WB_PATH,
    }
    return mapping.get(dataset_type, "")


def _wb_regional_district_download_path_for_key(district_key: str) -> str:
    normalized = str(district_key or "").strip().lower()
    if not normalized:
        return ""
    return f"{DEFAULT_WB_REGIONAL_DISTRICT_DOWNLOAD_PREFIX}/{normalized}.xlsx"


def _render_sheet_vitrina_operator_ui(
    *,
    daily_report_path: str,
    stock_report_path: str,
    plan_report_path: str,
    wb_finance_report_path: str = DEFAULT_SHEET_WB_FINANCE_REPORT_PATH,
    refresh_path: str,
    load_path: str,
    status_path: str,
    job_path: str,
    user_config_key: str = "local_operator",
    operator_context: Mapping[str, Any] | None = None,
    embedded_tab: str = "",
    independent_supplier_read: bool = False,
) -> str:
    web_vitrina_url = DEFAULT_SHEET_WEB_VITRINA_UI_PATH
    operator_ui_context = operator_context or {}
    normalized_embedded_tab = embedded_tab if embedded_tab in {"vitrina", "factory-order", "reports"} else ""
    config_payload = {
        "user_config_key": user_config_key,
        "page_title": "Операторский сайт" if normalized_embedded_tab else "sheet_vitrina_v1",
        "embedded": bool(normalized_embedded_tab),
        "initial_tab": normalized_embedded_tab,
        "independent_supplier_read": independent_supplier_read,
        "daily_report_path": daily_report_path,
        "stock_report_path": stock_report_path,
        "plan_report_path": plan_report_path,
        "wb_finance_report_path": wb_finance_report_path,
        "wb_finance_daily_path": DEFAULT_SHEET_WB_FINANCE_DAILY_PATH,
        "partner_report_options_path": DEFAULT_PARTNER_REPORT_OPTIONS_PATH,
        "partner_report_settings_path": DEFAULT_PARTNER_REPORT_SETTINGS_PATH,
        "partner_report_preview_path": DEFAULT_PARTNER_REPORT_PREVIEW_PATH,
        "partner_report_preview_xlsx_path": DEFAULT_PARTNER_REPORT_PREVIEW_XLSX_PATH,
        "plan_report_baseline_template_path": DEFAULT_SHEET_PLAN_REPORT_BASELINE_TEMPLATE_PATH,
        "plan_report_baseline_upload_path": DEFAULT_SHEET_PLAN_REPORT_BASELINE_UPLOAD_PATH,
        "plan_report_baseline_status_path": DEFAULT_SHEET_PLAN_REPORT_BASELINE_STATUS_PATH,
        "refresh_path": refresh_path,
        "load_path": load_path,
        "legacy_google_sheets_contour": legacy_google_sheets_archive_context(),
        "status_path": status_path,
        "job_path": job_path,
        "settings_path": DEFAULT_SETTINGS_UI_PATH,
        "seller_session_check_path": DEFAULT_SELLER_PORTAL_SESSION_CHECK_PATH,
        "seller_recovery_status_path": DEFAULT_SELLER_PORTAL_RECOVERY_STATUS_PATH,
        "seller_recovery_start_path": DEFAULT_SELLER_PORTAL_RECOVERY_START_PATH,
        "seller_recovery_stop_path": DEFAULT_SELLER_PORTAL_RECOVERY_STOP_PATH,
        "seller_recovery_finish_path": DEFAULT_SELLER_PORTAL_RECOVERY_FINISH_PATH,
        "seller_recovery_viewer_path": DEFAULT_SELLER_PORTAL_VIEWER_PREFIX,
        "seller_recovery_launcher_path": DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
        "factory_order_status_path": DEFAULT_FACTORY_ORDER_STATUS_PATH,
        "factory_order_template_stock_ff_path": DEFAULT_FACTORY_ORDER_TEMPLATE_STOCK_FF_PATH,
        "factory_order_stock_ff_onec_check_path": DEFAULT_FACTORY_ORDER_STOCK_FF_ONEC_CHECK_PATH,
        "factory_order_stock_ff_onec_xlsx_path": DEFAULT_FACTORY_ORDER_STOCK_FF_ONEC_XLSX_PATH,
        "factory_order_template_inbound_factory_path": DEFAULT_FACTORY_ORDER_TEMPLATE_INBOUND_FACTORY_PATH,
        "factory_order_template_inbound_ff_to_wb_path": DEFAULT_FACTORY_ORDER_TEMPLATE_INBOUND_FF_TO_WB_PATH,
        "factory_order_upload_stock_ff_path": DEFAULT_FACTORY_ORDER_UPLOAD_STOCK_FF_PATH,
        "factory_order_upload_inbound_factory_path": DEFAULT_FACTORY_ORDER_UPLOAD_INBOUND_FACTORY_PATH,
        "factory_order_upload_inbound_ff_to_wb_path": DEFAULT_FACTORY_ORDER_UPLOAD_INBOUND_FF_TO_WB_PATH,
        "factory_order_delete_stock_ff_path": DEFAULT_FACTORY_ORDER_DELETE_STOCK_FF_PATH,
        "factory_order_delete_inbound_factory_path": DEFAULT_FACTORY_ORDER_DELETE_INBOUND_FACTORY_PATH,
        "factory_order_delete_inbound_ff_to_wb_path": DEFAULT_FACTORY_ORDER_DELETE_INBOUND_FF_TO_WB_PATH,
        "factory_order_calculate_path": DEFAULT_FACTORY_ORDER_CALCULATE_PATH,
        "factory_order_recommendation_path": DEFAULT_FACTORY_ORDER_RECOMMENDATION_PATH,
        "fbs_fulfillment_order_status_path": DEFAULT_FBS_FULFILLMENT_ORDER_STATUS_PATH,
        "fbs_fulfillment_order_calculate_path": DEFAULT_FBS_FULFILLMENT_ORDER_CALCULATE_PATH,
        "fbs_fulfillment_order_recommendation_path": DEFAULT_FBS_FULFILLMENT_ORDER_RECOMMENDATION_PATH,
        "wb_regional_status_path": DEFAULT_WB_REGIONAL_STATUS_PATH,
        "wb_regional_calculate_path": DEFAULT_WB_REGIONAL_CALCULATE_PATH,
        "wb_regional_planning_options_path": DEFAULT_WB_REGIONAL_PLANNING_OPTIONS_PATH,
        "wb_regional_recommendations_zip_path": DEFAULT_WB_REGIONAL_RECOMMENDATIONS_ZIP_PATH,
        "supply_calculations_path": DEFAULT_SUPPLY_CALCULATIONS_PATH,
        "wb_regional_district_options": [
            {
                "district_key": key,
                "district_name_ru": SUPPLY_PLANNING_ZONE_LABELS_RU[key],
                "district_short_label_ru": SUPPLY_PLANNING_ZONE_SHORT_LABELS_RU[key],
            }
            for key in SUPPLY_PLANNING_ZONE_KEYS
        ],
        "wb_regional_default_included_district_keys": list(SUPPLY_PLANNING_ZONE_KEYS),
        "wb_supplies_path": DEFAULT_WB_SUPPLIES_PATH,
        "wb_supplies_sync_path": DEFAULT_WB_SUPPLIES_SYNC_PATH,
        "wb_supplies_backfill_path": DEFAULT_WB_SUPPLIES_BACKFILL_PATH,
        "wb_supplies_sync_status_path": DEFAULT_WB_SUPPLIES_SYNC_STATUS_PATH,
        "wb_supplies_transit_cost_enrich_path": DEFAULT_WB_SUPPLIES_TRANSIT_COST_ENRICH_PATH,
        "wb_supplies_transit_cost_check_path": DEFAULT_WB_SUPPLIES_TRANSIT_COST_CHECK_PATH,
        "wb_supplies_transit_cost_status_path": DEFAULT_WB_SUPPLIES_TRANSIT_COST_STATUS_PATH,
        "wb_supplies_overlay_options_path": DEFAULT_WB_SUPPLIES_OVERLAY_OPTIONS_PATH,
        "wb_supply_ff_origins_path": DEFAULT_FF_POOL_WB_SUPPLY_ORIGINS_PATH,
        "wb_warehouse_exclusion_options_path": DEFAULT_WB_WAREHOUSE_EXCLUSION_OPTIONS_PATH,
        "wb_warehouse_exclusion_settings_path": DEFAULT_WB_WAREHOUSE_EXCLUSION_SETTINGS_PATH,
        "fulfillment_services_template_path": DEFAULT_FULFILLMENT_SERVICES_TEMPLATE_PATH,
        "fulfillment_services_uploads_path": DEFAULT_FULFILLMENT_SERVICES_UPLOADS_PATH,
        "ff_stock_status_path": DEFAULT_FF_STOCKS_PATH,
        "ff_stock_export_path": DEFAULT_FF_STOCKS_EXPORT_PATH,
        "ff_stock_preview_path": DEFAULT_FF_STOCKS_PREVIEW_PATH,
        "ff_stock_confirm_path": DEFAULT_FF_STOCKS_CONFIRM_PATH,
        "supplier_shipments_path": DEFAULT_SUPPLIER_SHIPMENTS_PATH,
        "supplier_shipments_parse_path": DEFAULT_SUPPLIER_SHIPMENTS_PARSE_PATH,
        "supplier_shipment_registry_path": DEFAULT_SUPPLIER_SHIPMENT_REGISTRY_PATH,
        "supplier_shipment_registry_compare_quote_path": DEFAULT_SUPPLIER_SHIPMENT_REGISTRY_COMPARE_QUOTE_PATH,
        "cny_account_path": DEFAULT_CNY_ACCOUNT_PATH,
        "cny_account_documents_path": DEFAULT_CNY_ACCOUNT_DOCUMENTS_PATH,
        "cny_account_conversions_path": DEFAULT_CNY_ACCOUNT_CONVERSIONS_PATH,
        "cny_account_ledger_path": DEFAULT_CNY_ACCOUNT_LEDGER_PATH,
        "cny_account_opening_balance_path": DEFAULT_CNY_ACCOUNT_OPENING_BALANCE_PATH,
        "cny_account_replay_path": DEFAULT_CNY_ACCOUNT_REPLAY_PATH,
        "trade_documents_path": DEFAULT_TRADE_DOCUMENTS_PATH,
        "supplier_ui_path": "/sheet-vitrina-v1/supplier-view" if independent_supplier_read or os.environ.get("SUPPLIER_VIEW_ENABLED") == "1" else DEFAULT_SHEET_SUPPLIER_UI_PATH,
        "current_business_date": str(operator_ui_context.get("current_business_date") or ""),
        "stock_report_active_skus": list(operator_ui_context.get("stock_report_active_skus") or []),
        "stock_report_active_sku_count": int(operator_ui_context.get("stock_report_active_sku_count") or 0),
        "stock_report_active_sku_source": str(
            operator_ui_context.get("stock_report_active_sku_source") or "current_registry_config_v2"
        ),
    }
    template = _inject_sheet_vitrina_ui_system(
        OPERATOR_UI_TEMPLATE_PATH.read_text(encoding="utf-8")
    )
    template = template.replace(
        "/* FBO_NOTIFICATION_TARGET_SCRIPT */",
        OPERATOR_UI_TEMPLATE_PATH.with_name("sheet_vitrina_v1_fbo_notification_target.js").read_text(encoding="utf-8"),
    )
    cny_acceptance = UI_SYSTEM_CSS_PATH.with_name('sheet_vitrina_v1_cny_acceptance.js').read_text(encoding='utf-8')
    cny_acceptance += "\n" + UI_SYSTEM_CSS_PATH.with_name("sheet_vitrina_v1_payment_distribution.js").read_text(encoding="utf-8")
    template = template.replace('</head>', '<script>\n' + cny_acceptance + '\n</script>\n</head>', 1)
    return (
        template.replace("__SHEET_VITRINA_V1_OPERATOR_PAGE_TITLE__", config_payload["page_title"])
        .replace(
            "__SHEET_VITRINA_V1_OPERATOR_BODY_CLASS__",
            "is-embedded" if normalized_embedded_tab else "",
        )
        .replace("__SHEET_VITRINA_V1_WEB_VITRINA_URL__", web_vitrina_url)
        .replace("__SHEET_VITRINA_V1_OPERATOR_CONFIG_JSON__", json.dumps(config_payload, ensure_ascii=False))
    )


def _render_sheet_vitrina_supplier_ui(
    *,
    user_config_key: str = "local_operator",
    can_delete_shipments: bool = True,
    can_edit_order_status: bool = False,
    can_recheck_prices: bool = True,
    can_manage_documents: bool = False,
    can_manage_financial_documents: bool = False,
    embedded: str = "",
    independent_read: bool = False,
) -> str:
    config_payload = {
        "user_config_key": user_config_key,
        "page_title": "Реестр заказов",
        "surface": "internal",
        "embedded": str(embedded or ""),
        "supplier_read_path": "/v1/sheet-vitrina-v1/supply/supplier-view" if independent_read else "",
        "supplier_shipments_path": DEFAULT_SUPPLIER_SHIPMENTS_PATH,
        "supplier_shipments_parse_path": DEFAULT_SUPPLIER_SHIPMENTS_PARSE_PATH,
        "trade_documents_path": DEFAULT_TRADE_DOCUMENTS_PATH,
        "supplier_ui_path": DEFAULT_SHEET_SUPPLIER_UI_PATH,
        "logout_path": DEFAULT_WEB_AUTH_LOGOUT_PATH,
        "can_delete_shipments": bool(can_delete_shipments),
        "can_edit_order_status": bool(can_edit_order_status),
        "can_recheck_prices": bool(can_recheck_prices),
        "can_manage_documents": bool(can_manage_documents),
        "can_manage_financial_documents": bool(can_manage_financial_documents),
        "can_create_order": True,
        "can_edit_composition": True,
        "can_delete_order": bool(can_delete_shipments),
        "can_view_documents": bool(can_manage_documents or can_manage_financial_documents),
        "can_view_internal_costs": True,
        "can_price_check": bool(can_recheck_prices),
        "business_today": current_business_date_iso(),
        "factual_date_correction_segment": DEFAULT_SUPPLIER_FACTUAL_DATE_CORRECTION_SEGMENT,
        "guided_ff_acceptance": True,
        "ff_pool_path": DEFAULT_FF_POOL_PATH,
        "ff_pool_china_template_path": f"{DEFAULT_FF_POOL_DOCUMENTS_PATH}/china-template.xlsx",
        "ff_pool_china_preview_path": f"{DEFAULT_FF_POOL_DOCUMENTS_PATH}/china/preview",
        "ff_pool_china_form_path": f"{DEFAULT_FF_POOL_DOCUMENTS_PATH}/china/form",
    }
    price_check_button_html = (
        '<button id="priceCheckButton" type="button" hidden>Проверить цены</button>'
        if can_recheck_prices
        else ""
    )
    template = _inject_sheet_vitrina_ui_system(
        SUPPLIER_UI_TEMPLATE_PATH.read_text(encoding="utf-8")
    )
    source_acceptance = UI_SYSTEM_CSS_PATH.with_name("sheet_vitrina_v1_supplier_acceptance.js").read_text(encoding="utf-8")
    source_acceptance += "\n" + UI_SYSTEM_CSS_PATH.with_name("sheet_vitrina_v1_invoice_correction.js").read_text(encoding="utf-8")
    source_acceptance += "\n" + UI_SYSTEM_CSS_PATH.with_name("sheet_vitrina_v1_supplier_ff_checklist.js").read_text(encoding="utf-8")
    source_acceptance += "\n" + UI_SYSTEM_CSS_PATH.with_name("sheet_vitrina_v1_contract_acceptance.js").read_text(encoding="utf-8")
    source_acceptance += "\n" + UI_SYSTEM_CSS_PATH.with_name("sheet_vitrina_v1_payment_distribution.js").read_text(encoding="utf-8")
    template = template.replace("</head>", "<script>\n"+source_acceptance+"\n</script>\n</head>", 1)
    return (
        template.replace(
            "__SHEET_VITRINA_V1_SUPPLIER_CONFIG_JSON__",
            json.dumps(config_payload, ensure_ascii=False),
        )
        .replace("__SHEET_VITRINA_V1_PRICE_CHECK_BUTTON_HTML__", price_check_button_html)
    )


def _render_sheet_vitrina_supplier_safe_ui(*, user_config_key: str = "local_operator") -> str:
    config_payload = {
        "user_config_key": user_config_key,
        "page_title": "订单登记表 / Order registry / Реестр заказов",
        "surface": "supplier",
        "supplier_shipments_path": DEFAULT_SUPPLIER_SHIPMENTS_PATH,
        "supplier_shipments_parse_path": DEFAULT_SUPPLIER_SHIPMENTS_PARSE_PATH,
        "logout_path": DEFAULT_WEB_AUTH_LOGOUT_PATH,
        "business_today": current_business_date_iso(),
        "factual_date_correction_segment": DEFAULT_SUPPLIER_FACTUAL_DATE_CORRECTION_SEGMENT,
        "can_create_order": True,
        "can_edit_composition": True,
        "can_delete_order": False,
        "can_view_documents": False,
        "can_view_internal_costs": False,
        "can_price_check": False,
    }
    template = _inject_sheet_vitrina_ui_system(
        SUPPLIER_SAFE_UI_TEMPLATE_PATH.read_text(encoding="utf-8")
    )
    source_acceptance = UI_SYSTEM_CSS_PATH.with_name("sheet_vitrina_v1_supplier_acceptance.js").read_text(encoding="utf-8")
    template = template.replace("</head>", "<script>\n"+source_acceptance+"\n</script>\n</head>", 1)
    return template.replace(
        "__SHEET_VITRINA_V1_SUPPLIER_SAFE_CONFIG_JSON__",
        json.dumps(config_payload, ensure_ascii=False),
    )


def _render_sheet_vitrina_settings_ui(*, embedded: bool = False, can_view_metrics: bool = True, can_manage_users: bool = True, operator_actor_scope: str = "local_operator", user_config_key: str | None = None) -> str:
    user_config_key = user_config_key or operator_actor_scope
    config_payload = {
        "page_title": "Настройки",
        "metric_directory_path": METRIC_DIRECTORY_PATH if can_view_metrics else "",
        "notification_prefs_path": NOTIFICATION_PREFS_PATH,
        "user_config_key": user_config_key,
        "nomenclature_path": DEFAULT_NOMENCLATURE_PATH,
        "nomenclature_export_path": DEFAULT_NOMENCLATURE_EXPORT_PATH,
        "nomenclature_import_path": DEFAULT_NOMENCLATURE_IMPORT_PATH,
        "nomenclature_operations_path": DEFAULT_NOMENCLATURE_OPERATIONS_PATH,
        "operator_actor_scope": operator_actor_scope,
        "nomenclature_barcode_sync_path": DEFAULT_NOMENCLATURE_BARCODE_SYNC_PATH,
        "sku_groups_path": DEFAULT_SKU_GROUPS_PATH,
        "trade_documents_path": DEFAULT_TRADE_DOCUMENTS_PATH,
        "settings_users_path": DEFAULT_SETTINGS_USERS_PATH,
        "policy_operations_path": DEFAULT_POLICY_OPERATIONS_PATH,
        "operator_policy_actor_scope": operator_actor_scope,
        "management_tax_path": DEFAULT_MANAGEMENT_TAX_PATH,
        "calculation_parameters_path": DEFAULT_CALCULATION_PARAMETERS_PATH,
        "proxy_v4_parameters_path": DEFAULT_PROXY_V4_PARAMETERS_PATH,
        "auto_updates_path": DEFAULT_AUTO_UPDATES_PATH,
        "sources_sessions_path": DEFAULT_SOURCES_SESSIONS_PATH,
        "ff_pool_path": DEFAULT_FF_POOL_PATH,
        "ff_pool_facilities_path": DEFAULT_FF_POOL_FACILITIES_PATH,
        "ff_pool_fbs_orders_path": DEFAULT_FF_POOL_FBS_ORDERS_PATH,
        "seller_session_check_path": DEFAULT_SELLER_PORTAL_SESSION_CHECK_PATH,
        "seller_recovery_status_path": DEFAULT_SELLER_PORTAL_RECOVERY_STATUS_PATH,
        "seller_recovery_start_path": DEFAULT_SELLER_PORTAL_RECOVERY_START_PATH,
        "seller_recovery_stop_path": DEFAULT_SELLER_PORTAL_RECOVERY_STOP_PATH,
        "seller_recovery_finish_path": DEFAULT_SELLER_PORTAL_RECOVERY_FINISH_PATH,
        "seller_recovery_viewer_path": DEFAULT_SELLER_PORTAL_VIEWER_PREFIX,
        "seller_recovery_launcher_path": DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
        "wb_buyer_session_check_path": DEFAULT_WB_BUYER_SESSION_CHECK_PATH,
        "wb_buyer_recovery_status_path": DEFAULT_WB_BUYER_RECOVERY_STATUS_PATH,
        "wb_buyer_recovery_start_path": DEFAULT_WB_BUYER_RECOVERY_START_PATH,
        "wb_buyer_recovery_stop_path": DEFAULT_WB_BUYER_RECOVERY_STOP_PATH,
        "wb_buyer_recovery_finish_path": DEFAULT_WB_BUYER_RECOVERY_FINISH_PATH,
        "wb_buyer_recovery_launcher_path": DEFAULT_WB_BUYER_RECOVERY_LAUNCHER_PATH,
        "wb_buyer_recovery_viewer_path": DEFAULT_WB_BUYER_VIEWER_PREFIX,
        "wb_supplies_transit_cost_check_path": DEFAULT_WB_SUPPLIES_TRANSIT_COST_CHECK_PATH,
        "wb_supplies_transit_cost_status_path": DEFAULT_WB_SUPPLIES_TRANSIT_COST_STATUS_PATH,
        "auto_schedules_path": DEFAULT_SHEET_WEB_VITRINA_AUTO_SCHEDULES_PATH,
        "auto_schedules_run_now_path": DEFAULT_SHEET_WEB_VITRINA_AUTO_SCHEDULES_RUN_NOW_PATH,
        "job_path": DEFAULT_SHEET_JOB_PATH,
        "calculation_parameters_preview_path": DEFAULT_CALCULATION_PARAMETERS_PREVIEW_PATH,
        "proxy_v4_parameters_preview_path": DEFAULT_PROXY_V4_PARAMETERS_PREVIEW_PATH,
        "vitrina_path": DEFAULT_SHEET_WEB_VITRINA_UI_PATH,
        "logout_path": DEFAULT_WEB_AUTH_LOGOUT_PATH,
        "embedded": bool(embedded),
        "can_manage_users": bool(can_manage_users),
    }
    template = _inject_sheet_vitrina_ui_system(
        SETTINGS_UI_TEMPLATE_PATH.read_text(encoding="utf-8")
    )
    template=template.replace('<!-- FACILITY_ACCEPTANCE_ASSET -->','<script>'+UI_SYSTEM_CSS_PATH.with_name('sheet_vitrina_v1_facility_acceptance.js').read_text(encoding='utf-8')+'</script>')
    asset = UI_SYSTEM_CSS_PATH.with_name("sheet_vitrina_v1_trade_acceptance.js").read_text(encoding="utf-8")
    template = template.replace("</head>", "<script>\n" + asset + "\n</script>\n</head>", 1)
    driver=(SETTINGS_UI_TEMPLATE_PATH.parent / "sheet_vitrina_v1_operator_nomenclature.js").read_text(encoding="utf-8")
    for extension in ("css", "js"):
        asset = SETTINGS_UI_TEMPLATE_PATH.with_name("sheet_vitrina_v1_metric_directory." + extension)
        template = template.replace("<!-- metric-directory-" + extension + " -->", asset.read_text(encoding="utf-8"))
    template=template.replace("<!-- operator-nomenclature-driver -->","<script>"+driver+"</script>")
    template=template.replace('<!-- OPERATOR_POLICY_ASSET -->','<script>'+UI_SYSTEM_CSS_PATH.with_name('sheet_vitrina_v1_operator_policy.js').read_text(encoding='utf-8')+'</script>')
    return (
        template.replace("__SHEET_VITRINA_V1_SETTINGS_BODY_CLASS__", "is-embedded" if embedded else "")
        .replace(
            "__SHEET_VITRINA_V1_SETTINGS_CONFIG_JSON__",
            json.dumps(config_payload, ensure_ascii=False),
        )
    )


def _resolve_operator_instruction_from_query(query: str) -> OperatorInstruction | None:
    params = urllib_parse.parse_qs(query or "", keep_blank_values=True)
    values = params.get("instruction") or []
    if len(values) > 1:
        raise ValueError("instruction must be provided at most once")
    return get_operator_instruction(values[0] if values else "")


def _render_sheet_vitrina_instructions_ui(
    instruction: OperatorInstruction,
    *,
    business_date: date | None = None,
) -> str:
    resolved_business_date = business_date or date.fromisoformat(current_business_date_iso())
    instruction_new_state = build_instruction_new_state(instruction, resolved_business_date)
    instruction_list = "".join(
        (
            '<a class="instruction-link" href="'
            + html.escape(
                DEFAULT_INSTRUCTIONS_UI_PATH
                + "?"
                + urllib_parse.urlencode({"embedded": "1", "instruction": item.instruction_id}),
                quote=True,
            )
            + '"'
            + (' aria-current="page"' if item.instruction_id == instruction.instruction_id else "")
            + ">"
            + '<span class="label-with-badge">'
            + html.escape(item.title)
            + (
                _render_instruction_new_badge(INSTRUCTION_NEW_BADGE_LABEL)
                if build_instruction_new_state(item, resolved_business_date).instruction_is_new
                else ""
            )
            + "</span>"
            + "</a>"
        )
        for item in list_operator_instructions()
    )
    topic_nav = "".join(
        '<a class="topic-link" href="#'
        + html.escape(section.anchor, quote=True)
        + '" aria-current="false">'
        + '<span class="label-with-badge">'
        + html.escape(section.title)
        + (
            _render_instruction_new_badge(INSTRUCTION_NEW_BADGE_LABEL)
            if section.anchor in instruction_new_state.topic_section_anchors
            else ""
        )
        + "</span>"
        + "</a>"
        for section in instruction.sections
    )
    sections_html = "".join(
        '<section class="instruction-section" id="'
        + html.escape(section.anchor, quote=True)
        + '"><h2><span class="label-with-badge">'
        + html.escape(section.title)
        + (
            _render_instruction_new_badge(INSTRUCTION_NEW_BADGE_LABEL)
            if section.anchor in instruction_new_state.new_section_anchors
            else ""
        )
        + "</span></h2>"
        + (
            '<p class="section-lead">' + html.escape(section.lead) + "</p>"
            if section.lead
            else ""
        )
        + "".join(
            _render_operator_instruction_block(
                block,
                is_new=block.block_id in instruction_new_state.new_block_ids,
            )
            for block in section.blocks
        )
        + "</section>"
        for section in instruction.sections
    )
    updates_html = _render_operator_instruction_updates(resolved_business_date)
    template = _inject_sheet_vitrina_ui_system(
        INSTRUCTIONS_UI_TEMPLATE_PATH.read_text(encoding="utf-8")
    )
    return (
        template.replace("__INSTRUCTION_LIST__", instruction_list)
        .replace("__TOPIC_NAV__", topic_nav)
        .replace(
            "__INSTRUCTION_TITLE__",
            '<span class="label-with-badge">'
            + html.escape(instruction.title)
            + (
                _render_instruction_new_badge(INSTRUCTION_NEW_BADGE_LABEL)
                if instruction_new_state.instruction_is_new
                else ""
            )
            + "</span>",
        )
        .replace("__INSTRUCTION_SUMMARY__", html.escape(instruction.summary))
        .replace("__INSTRUCTION_UPDATES__", updates_html)
        .replace("__INSTRUCTION_CONTENT__", sections_html)
    )


def _render_operator_instruction_updates(business_date: date) -> str:
    active_update_ids = {
        update.update_id for update in active_operator_instruction_updates(business_date)
    }
    items: list[str] = []
    for update in list_operator_instruction_updates():
        instruction = get_operator_instruction(update.instruction_id)
        if instruction is None:  # Registry validation normally makes this unreachable.
            continue
        items.append(_render_operator_instruction_update_item(update, instruction))
    open_attribute = " open" if active_update_ids else ""
    return (
        '<details class="instruction-updates"'
        + open_attribute
        + '><summary><span>Обновления инструкций</span><span class="instruction-update-count">'
        + html.escape(str(len(items)))
        + '</span></summary><ol class="instruction-update-list">'
        + "".join(items)
        + "</ol></details>"
    )


def _render_operator_instruction_update_item(
    update: InstructionUpdate,
    instruction: OperatorInstruction,
) -> str:
    href = (
        DEFAULT_INSTRUCTIONS_UI_PATH
        + "?"
        + urllib_parse.urlencode(
            {"embedded": "1", "instruction": update.instruction_id}
        )
        + "#"
        + urllib_parse.quote(update.target_id, safe="-")
    )
    return (
        '<li class="instruction-update-item" data-update-id="'
        + html.escape(update.update_id, quote=True)
        + '"><div class="instruction-update-meta"><time datetime="'
        + html.escape(update.published_on.isoformat(), quote=True)
        + '">'
        + html.escape(update.published_on.strftime("%d.%m.%Y"))
        + '</time><a class="instruction-update-link" href="'
        + html.escape(href, quote=True)
        + '">'
        + html.escape(instruction.title)
        + "</a></div><p>"
        + html.escape(update.summary)
        + "</p>"
        + (
            '<p class="instruction-update-revisit"><strong>Условие пересмотра:</strong> '
            + html.escape(update.revisit_condition)
            + "</p>"
            if update.revisit_condition
            else ""
        )
        + "</li>"
    )


def _render_instruction_new_badge(label: str) -> str:
    return '<span class="new-badge" aria-label="Новый материал: ' + html.escape(label, quote=True) + '">' + html.escape(label) + "</span>"


def _render_operator_instruction_block(
    block: InstructionBlock,
    *,
    is_new: bool = False,
    badge_label: str = INSTRUCTION_NEW_BADGE_LABEL,
) -> str:
    title = html.escape(block.title)
    text = html.escape(block.text)
    block_id = html.escape(block.block_id, quote=True)
    badge = _render_instruction_new_badge(badge_label) if is_new else ""
    titled_heading = '<h3><span class="label-with-badge">' + title + badge + "</span></h3>"
    untitled_badge = '<div class="block-new-marker">' + badge + "</div>" if badge else ""
    if block.kind == "subheading":
        return '<div class="block subheading" id="' + block_id + '">' + titled_heading + "<p>" + text + "</p></div>"
    if block.kind in {"numbered", "checklist"}:
        class_name = "action-list checklist" if block.kind == "checklist" else "action-list"
        heading = titled_heading if title else untitled_badge
        items = "".join("<li>" + html.escape(item) + "</li>" for item in block.items)
        return '<div class="block" id="' + block_id + '">' + heading + '<ul class="' + class_name + '">' + items + "</ul></div>"
    if block.kind in {"important", "not_responsibility", "escalation"}:
        class_name = {
            "important": "callout-important",
            "not_responsibility": "callout-boundary",
            "escalation": "callout-escalation",
        }[block.kind]
        heading = titled_heading if title else untitled_badge
        body = "<p>" + text + "</p>" if block.text else ""
        if block.items:
            body += '<ul class="action-list checklist">' + "".join(
                "<li>" + html.escape(item) + "</li>" for item in block.items
            ) + "</ul>"
        return '<aside class="block callout ' + class_name + '" id="' + block_id + '">' + heading + body + "</aside>"
    if block.kind == "table":
        headings = "".join("<th scope=\"col\">" + html.escape(item) + "</th>" for item in block.headers)
        rows = "".join(
            "<tr>" + "".join("<td>" + html.escape(cell) + "</td>" for cell in row) + "</tr>"
            for row in block.rows
        )
        return '<div class="block instructions-table-wrap" id="' + block_id + '">' + untitled_badge + "<table><thead><tr>" + headings + "</tr></thead><tbody>" + rows + "</tbody></table></div>"
    raise ValueError(f"unsupported operator instruction block kind: {block.kind}")


def _render_instruction_error_page(title: str, detail: str) -> str:
    return _render_sheet_vitrina_message_page(
        title,
        detail,
        lang="ru",
    )


def _shell_metric_archive(handler, entrypoint):
    # A fresh, user-independent mask lets the regular personal fallback work across a failed GET.
    if WEB_AUTH_SECTION_VITRINA not in _current_web_user_allowed_sections(handler):
        return ()
    from packages.application.metric_directory import archived_keys
    try:
        return archived_keys(entrypoint.runtime)
    except Exception:
        return None  # The normal user-config request can recover an unavailable archive.


def _render_sheet_vitrina_web_vitrina_ui(
    *,
    read_path: str,
    operator_path: str,
    refresh_path: str,
    job_path: str,
    role: str = WEB_AUTH_ROLE_ADMIN,
    allowed_sections: Sequence[str] | None = None,
    finance_explicit_sections: Sequence[str] | None = None,
    active_tab: str = "",
    user_config_key: str = "local_operator",
    complaint_run_actor: str = "local_operator",
    finished_snapshots_enabled: bool = False,
    finished_snapshots_configured: bool = False,
    history_snapshots_configured: bool = False,
    archived_metric_keys: Sequence[str] | None = (),
) -> str:
    normalized_role = _normalize_runtime_role(role) or WEB_AUTH_ROLE_ADMIN
    normalized_sections = (
        _normalize_public_allowed_sections(list(allowed_sections), role=normalized_role)
        if allowed_sections is not None
        else _default_allowed_sections_for_role(normalized_role)
    )
    finance_navigation_available = _finance_navigation_is_available(
        role=normalized_role,
        allowed_sections=(finance_explicit_sections if finance_explicit_sections is not None else normalized_sections),
    )
    allowed_tabs = _allowed_unified_tabs_for_sections(normalized_sections)
    if finance_navigation_available:
        allowed_tabs.append("finance")
    initial_tab = active_tab if active_tab in allowed_tabs else (allowed_tabs[0] if allowed_tabs else "vitrina")
    from packages.application.metric_directory_catalog import RETIRED
    from packages.application.sheet_vitrina_v1_archived_metrics import RETIRED_REGIONAL_METRIC_KEYS
    from packages.contracts.stocks_block import WB_DISTRICT_NAMES
    config_payload = {
        "wb_districts": list(WB_DISTRICT_NAMES.items()),
        "page_title": "Web-витрина",
        "finished_snapshots_enabled": finished_snapshots_enabled,
        "finished_snapshots_configured": finished_snapshots_configured,
        "history_snapshots_configured": history_snapshots_configured,
        "current_role": normalized_role,
        "user_config_key": user_config_key,
        "complaint_run_actor": complaint_run_actor,
        "allowed_sections": normalized_sections,
        "allowed_tabs": allowed_tabs,
        "initial_tab": initial_tab,
        "initial_tab_is_route_explicit": bool(active_tab),
        "read_path": read_path,
        "performance_path": DEFAULT_SHEET_WEB_VITRINA_PERFORMANCE_PATH,
        "operator_path": operator_path,
        "fbo_notifications_path": DEFAULT_FBO_NOTIFICATIONS_PATH,
        "wb_bot_notifications_path": DEFAULT_SOURCES_SESSIONS_PATH + "?scope=alerts" if WEB_AUTH_SECTION_SETTINGS in normalized_sections else "",
        "wb_bot_preferences_path": NOTIFICATION_PREFS_PATH + "?scope=bots" if WEB_AUTH_SECTION_SETTINGS in normalized_sections else "",
        "supplier_view_path": "/sheet-vitrina-v1/supply-view" if os.environ.get("SUPPLIER_VIEW_ENABLED") == "1" else "",
        "auto_updates_path": DEFAULT_AUTO_UPDATES_MONITORING_PATH,
        "warehouses_path": DEFAULT_WAREHOUSES_PATH,
        "wb_incident_policy_options_path": DEFAULT_WB_WAREHOUSE_EXCLUSION_OPTIONS_PATH,
        "wb_incident_policy_settings_path": DEFAULT_WB_WAREHOUSE_EXCLUSION_SETTINGS_PATH,
        "policy_operations_path": DEFAULT_POLICY_OPERATIONS_PATH,
        "operator_policy_actor_scope": user_config_key,
        "refresh_path": refresh_path,
        "group_refresh_path": DEFAULT_SHEET_WEB_VITRINA_GROUP_REFRESH_PATH,
        "day_indicator_path": DEFAULT_VITRINA_DAY_INDICATOR_PATH,
        "health_path": DEFAULT_SHEET_WEB_VITRINA_HEALTH_PATH,
        "health_recovery_start_path": DEFAULT_SHEET_WEB_VITRINA_HEALTH_RECOVERY_START_PATH,
        "user_config_path": DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH,
        "retired_metric_keys": sorted(RETIRED),
        "preserved_retired_preferences": sorted(RETIRED_REGIONAL_METRIC_KEYS),
        "archived_metric_keys": archived_metric_keys,
        "notification_prefs_path": NOTIFICATION_PREFS_PATH,
        "research_options_path": DEFAULT_SHEET_RESEARCH_SKU_GROUP_COMPARISON_OPTIONS_PATH,
        "research_calculate_path": DEFAULT_SHEET_RESEARCH_SKU_GROUP_COMPARISON_CALCULATE_PATH,
        "research_promotions_calculate_path": DEFAULT_SHEET_RESEARCH_PROMOTIONS_CALCULATE_PATH,
        "feedbacks_path": DEFAULT_SHEET_FEEDBACKS_PATH,
        "feedbacks_local_path": DEFAULT_SHEET_FEEDBACKS_LOCAL_PATH,
        "feedbacks_detail_path": DEFAULT_SHEET_FEEDBACKS_DETAIL_PATH,
        "feedbacks_autoanswers_settings_path": DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_SETTINGS_PATH,
        "feedbacks_autoanswers_sync_path": DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_SYNC_PATH,
        "feedbacks_autoanswers_backlog_preview_path": DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_BACKLOG_PREVIEW_PATH,
        "feedbacks_autoanswers_backlog_enqueue_path": DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_BACKLOG_ENQUEUE_PATH,
        "feedbacks_autoanswers_transition_preview_path": DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_TRANSITION_PREVIEW_PATH,
        "feedbacks_autoanswers_approve_path": DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_APPROVE_PATH,
        "feedbacks_autoanswers_generate_path": DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_GENERATE_PATH,
        "feedbacks_autoanswers_regenerate_path": DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_REGENERATE_PATH,
        "feedbacks_autoanswers_edit_path": DEFAULT_SHEET_FEEDBACKS_AUTOANSWERS_EDIT_PATH,
        "feedbacks_media_path": DEFAULT_SHEET_FEEDBACKS_MEDIA_PATH,
        "feedbacks_can_ai_review": PERMISSION_AI_REVIEW in normalized_sections,
        "feedbacks_can_admin": PERMISSION_ADMIN in normalized_sections,
        "feedbacks_export_path": DEFAULT_SHEET_FEEDBACKS_EXPORT_PATH,
        "feedbacks_ai_prompt_path": DEFAULT_SHEET_FEEDBACKS_AI_PROMPT_PATH,
        "feedbacks_ai_analyze_path": DEFAULT_SHEET_FEEDBACKS_AI_ANALYZE_PATH,
        "feedbacks_complaints_path": DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_PATH,
        "feedbacks_complaints_sync_status_path": DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SYNC_STATUS_PATH,
        "feedbacks_complaints_sync_status_job_path": DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SYNC_STATUS_JOB_PATH,
        "feedbacks_complaints_submit_selected_path": DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SUBMIT_SELECTED_PATH,
        "feedbacks_complaints_submit_job_path": DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SUBMIT_JOB_PATH,
        "feedbacks_auto_complaints_schedules_path": DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_SCHEDULES_PATH,
        "feedbacks_auto_complaints_run_now_path": DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUN_NOW_PATH,
        "feedbacks_auto_complaints_runs_path": DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUNS_PATH,
        "feedbacks_auto_complaints_run_path": DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUN_PATH,
        "feedbacks_auto_complaints_tick_path": DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_TICK_PATH,
        "ads_skus_path": DEFAULT_SHEET_ADS_SKUS_PATH,
        "ads_sku_path": DEFAULT_SHEET_ADS_SKU_PREFIX,
        "ads_bid_preview_path": DEFAULT_SHEET_ADS_BID_PREVIEW_PATH,
        "ads_bid_commit_path": DEFAULT_SHEET_ADS_BID_COMMIT_PATH,
        "prices_goods_path": DEFAULT_SHEET_PRICES_GOODS_PATH,
        "prices_preview_path": DEFAULT_SHEET_PRICES_PREVIEW_PATH,
        "prices_upload_task_path": DEFAULT_SHEET_PRICES_UPLOAD_TASK_PATH,
        "prices_quarantine_path": DEFAULT_SHEET_PRICES_QUARANTINE_PATH,
        "prices_spp_test_start_path": DEFAULT_SHEET_PRICES_SPP_TEST_START_PATH,
        "prices_spp_test_status_path": DEFAULT_SHEET_PRICES_SPP_TEST_STATUS_PATH,
        "prices_spp_test_restore_path": DEFAULT_SHEET_PRICES_SPP_TEST_RESTORE_PATH,
        "prices_spp_test_history_path": DEFAULT_SHEET_PRICES_SPP_TEST_HISTORY_PATH,
        "wb_buyer_session_check_path": DEFAULT_WB_BUYER_SESSION_CHECK_PATH,
        "wb_buyer_recovery_status_path": DEFAULT_WB_BUYER_RECOVERY_STATUS_PATH,
        "wb_buyer_recovery_start_path": DEFAULT_WB_BUYER_RECOVERY_START_PATH,
        "wb_buyer_recovery_stop_path": DEFAULT_WB_BUYER_RECOVERY_STOP_PATH,
        "wb_buyer_recovery_finish_path": DEFAULT_WB_BUYER_RECOVERY_FINISH_PATH,
        "wb_buyer_recovery_launcher_path": DEFAULT_WB_BUYER_RECOVERY_LAUNCHER_PATH,
        "wb_buyer_recovery_viewer_path": DEFAULT_WB_BUYER_VIEWER_PREFIX,
        "sku_management_path": DEFAULT_SKU_MANAGEMENT_PATH,
        "sku_management_sku_path": DEFAULT_SKU_MANAGEMENT_SKU_PREFIX,
        "sku_management_settings_path": DEFAULT_SKU_MANAGEMENT_SETTINGS_PATH,
        "sku_management_price_preview_path": DEFAULT_SKU_MANAGEMENT_PRICE_PREVIEW_PATH,
        "sku_management_price_commit_path": DEFAULT_SKU_MANAGEMENT_PRICE_COMMIT_PATH,
        "sku_management_bid_preview_path": DEFAULT_SKU_MANAGEMENT_BID_PREVIEW_PATH,
        "sku_management_bid_commit_path": DEFAULT_SKU_MANAGEMENT_BID_COMMIT_PATH,
        "sku_management_history_path": DEFAULT_SKU_MANAGEMENT_HISTORY_PATH,
        "change_registry_path": DEFAULT_CHANGE_REGISTRY_PATH,
        "change_registry_manual_scan_path": DEFAULT_CHANGE_REGISTRY_MANUAL_SCAN_PATH,
        "change_registry_annotations_path": DEFAULT_CHANGE_REGISTRY_ANNOTATIONS_PATH,
        "change_registry_external_path": DEFAULT_CHANGE_REGISTRY_EXTERNAL_PATH,
        "sku_inventory_balance_path": DEFAULT_SKU_INVENTORY_BALANCE_PATH,
        "sku_inventory_balance_settings_path": DEFAULT_SKU_INVENTORY_BALANCE_SETTINGS_PATH,
        "sku_inventory_balance_calculate_path": DEFAULT_SKU_INVENTORY_BALANCE_CALCULATE_PATH,
        "sku_inventory_balance_operations_path": DEFAULT_SKU_INVENTORY_BALANCE_OPERATIONS_PATH,
        "sku_inventory_balance_calculations_path": DEFAULT_SKU_INVENTORY_BALANCE_CALCULATIONS_PREFIX,
        "sku_inventory_balance_apply_jobs_path": DEFAULT_SKU_INVENTORY_BALANCE_APPLY_JOBS_PATH,
        "sku_inventory_balance_manual_pending_path": DEFAULT_SKU_INVENTORY_BALANCE_MANUAL_PENDING_PATH,
        "settings_path": DEFAULT_SETTINGS_UI_PATH,
        "instructions_path": DEFAULT_INSTRUCTIONS_UI_PATH,
        "settings_users_path": DEFAULT_SETTINGS_USERS_PATH,
        "nomenclature_path": DEFAULT_NOMENCLATURE_PATH,
        "nomenclature_export_path": DEFAULT_NOMENCLATURE_EXPORT_PATH,
        "nomenclature_import_path": DEFAULT_NOMENCLATURE_IMPORT_PATH,
        "nomenclature_barcode_sync_path": DEFAULT_NOMENCLATURE_BARCODE_SYNC_PATH,
        "sku_groups_path": DEFAULT_SKU_GROUPS_PATH,
        "trade_documents_path": DEFAULT_TRADE_DOCUMENTS_PATH,
        "logout_path": DEFAULT_WEB_AUTH_LOGOUT_PATH,
        "job_path": job_path,
        "seller_session_check_path": DEFAULT_SELLER_PORTAL_SESSION_CHECK_PATH,
        "seller_recovery_status_path": DEFAULT_SELLER_PORTAL_RECOVERY_STATUS_PATH,
        "seller_recovery_start_path": DEFAULT_SHEET_WEB_VITRINA_SELLER_RECOVERY_START_PATH,
        "seller_recovery_launcher_path": DEFAULT_SELLER_PORTAL_RECOVERY_LAUNCHER_PATH,
        "page_composition_surface": DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE,
        "business_projection_status_path": (
            DEFAULT_SHEET_WEB_VITRINA_BUSINESS_PROJECTION_STATUS_PATH
        ),
    }
    template = _web_vitrina_ui_base_template()
    return (
        template.replace("__SHEET_VITRINA_V1_WEB_VITRINA_PAGE_TITLE__", config_payload["page_title"])
        .replace("__SHEET_VITRINA_V1_WEB_VITRINA_CONFIG_JSON__", json.dumps(config_payload, ensure_ascii=False).replace("<", "\\u003c"))
        .replace(
            "__SHEET_VITRINA_V1_FINANCE_NAVIGATION_LINK__",
            '<button class="shell-logout-link" type="button" data-unified-tab-button="finance" aria-selected="false">Финансы</button>'
            if finance_navigation_available
            else "",
        )
    )


def _finance_navigation_is_available(
    *,
    role: str,
    allowed_sections: Sequence[str],
) -> bool:
    """Expose the Finance sidecar link only for an enabled explicit grant.

    This is intentionally a local navigation decision: it neither opens the
    Finance store nor calls the sidecar.  The sidecar remains the authoritative
    per-request session and capability guard.
    """

    if str(role or "").strip() == WEB_AUTH_ROLE_SUPPLIER:
        return False
    if os.environ.get("FINANCE_LIQUIDITY_ENABLED") != "1":
        return False
    if os.environ.get("FINANCE_LIQUIDITY_READ_ENABLED") != "1":
        return False
    return has_finance_capability(allowed_sections, "finance")


def _resolve_sheet_web_vitrina_surface_from_query(query: str) -> str:
    params = urllib_parse.parse_qs(query or "", keep_blank_values=False)
    values = params.get("surface") or []
    if not values:
        return "contract"
    if len(values) != 1:
        raise ValueError("surface must be provided at most once")
    surface = values[0].strip() or "contract"
    if surface in {"contract", DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE}:
        return surface
    raise ValueError(
        "unsupported web-vitrina surface: "
        f"{surface!r}; expected 'contract' or '{DEFAULT_SHEET_WEB_VITRINA_PAGE_COMPOSITION_SURFACE}'"
    )


def _resolve_operator_embedded_tab_from_query(query: str) -> str:
    params = urllib_parse.parse_qs(query or "", keep_blank_values=False)
    values = params.get("embedded_tab") or []
    if not values:
        return ""
    if len(values) != 1:
        raise ValueError("embedded_tab must be provided at most once")
    tab = values[0].strip()
    if tab in {"vitrina", "factory-order", "reports"}:
        return tab
    raise ValueError("unsupported embedded_tab: expected 'vitrina', 'factory-order', or 'reports'")


def _nomenclature_expected_header(handler):
    value=handler.headers.get('X-Operator-Expected-Revision')
    if not value:
        return None
    return _nomenclature_expected_value(value)


def _nomenclature_expected_value(value):
    try:
        return json.loads(value)
    except (ValueError,TypeError) as exc:
        raise ValueError('operator_nomenclature_expected_revision_invalid') from exc


def _nomenclature_rejection_payload(handler,entrypoint,error):
    """Only a completed rejection plus same-ID absent readback permits new input."""
    result={'error':str(error)}
    identity=handler.headers.get('X-Operator-Request-ID','')
    if re.fullmatch(r'opsku_[a-f0-9]{32}',identity):
        from packages.application.operator_nomenclature import read
        try:
            receipt=read(entrypoint.runtime.db_path,identity,actor=_current_web_user_actor(handler))
            result.update(operation_id=identity,source_not_saved=receipt is None)
        except Exception:
            pass  # Unknown is not proof of an unsaved source.
    return result
