"""Browser smoke for server-side web-vitrina metrics presentation config."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from dataclasses import replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import threading
from tempfile import TemporaryDirectory
from urllib import parse as urllib_parse

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.ready_publication_fixture import save_ready_fixture
from apps.sheet_vitrina_v1_web_vitrina_page_composition_smoke import (  # noqa: E402
    BUNDLE_FIXTURE,
    NOW,
    _build_activity_surface_fixture,
    _build_plan,
)
from packages.adapters.registry_upload_http_entrypoint import (  # noqa: E402
    DEFAULT_SHEET_JOB_PATH,
    DEFAULT_SHEET_REFRESH_PATH,
    DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
    DEFAULT_SHEET_WEB_VITRINA_UI_PATH,
    DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH,
    _render_sheet_vitrina_web_vitrina_ui,
)
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime  # noqa: E402
from packages.application.registry_upload_http_entrypoint import (  # noqa: E402
    _active_incident_metric_catalog,
    _sanitize_web_vitrina_metric_presentation_config,
)
from packages.application.sheet_vitrina_v1_archived_metrics import (  # noqa: E402
    LEGACY_COST_PROXY_1_ARCHIVED_METRIC_KEYS,
)
from packages.application.sheet_vitrina_v1_authenticated_buyer import (  # noqa: E402
    AVG_EFFECTIVE_DISCOUNT_METRIC_KEY,
    EFFECTIVE_DISCOUNT_METRIC_KEY,
)
from packages.application.sheet_vitrina_v1_buyout_percent import (  # noqa: E402
    BUYOUT_PERCENT_METRIC_KEY,
    LEGACY_AVG_BUYOUT_PERCENT_METRIC_KEY,
)
from packages.application.sheet_vitrina_v1_incident_stocks import INCIDENT_STOCK_METRIC_KEYS  # noqa: E402
from packages.application.sheet_vitrina_v1_inventory_planning import (  # noqa: E402
    INVENTORY_PLANNING_LEGACY_METRIC_KEYS,
)
from packages.application.sheet_vitrina_v1_proxy_v4 import (  # noqa: E402
    PROXY_V4_MARGIN_PER_UNIT_LABEL_RU,
    PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY,
    PROXY_V4_MARGIN_PCT_METRIC_KEY,
    PROXY_V4_PROFIT_RUB_METRIC_KEY,
    PROXY_V4_TOTAL_MARGIN_PER_UNIT_RUB_METRIC_KEY,
    PROXY_V4_TOTAL_MARGIN_PCT_METRIC_KEY,
    PROXY_V4_TOTAL_PROFIT_RUB_METRIC_KEY,
)
from packages.application.sheet_vitrina_v1_weighted_seller_price import (  # noqa: E402
    LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY,
    SELLER_PRICE_DISCOUNTED_METRIC_KEY,
    WEIGHTED_SELLER_PRICE_DISCOUNTED_METRIC_KEY,
)
from packages.application.sheet_vitrina_v1_web_vitrina import SheetVitrinaV1WebVitrinaBlock  # noqa: E402
from packages.application.web_vitrina_gravity_table_adapter import build_web_vitrina_gravity_table_adapter  # noqa: E402
from packages.application.web_vitrina_page_composition import (  # noqa: E402
    build_web_vitrina_page_composition, build_web_vitrina_page_shell_composition,
)
from packages.application.web_vitrina_view_model import build_web_vitrina_view_model  # noqa: E402

STORAGE_KEY = "wb-core:sheet-vitrina-v1:web-vitrina:page-state:v1:metric-presentation:v1:user:local_operator"
BUYOUT_LOGICAL_METRIC_ID = (
    f"pair::{BUYOUT_PERCENT_METRIC_KEY}::{BUYOUT_PERCENT_METRIC_KEY}"
)
PROXY_V4_LOGICAL_METRIC_IDS = (
    f"pair::{PROXY_V4_TOTAL_PROFIT_RUB_METRIC_KEY}::{PROXY_V4_PROFIT_RUB_METRIC_KEY}",
    f"pair::{PROXY_V4_TOTAL_MARGIN_PCT_METRIC_KEY}::{PROXY_V4_MARGIN_PCT_METRIC_KEY}",
    f"pair::{PROXY_V4_TOTAL_MARGIN_PER_UNIT_RUB_METRIC_KEY}::{PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY}",
)
LEGACY_SELLER_PRICE_LOGICAL_ID = (
    f"pair::{LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY}::{SELLER_PRICE_DISCOUNTED_METRIC_KEY}"
)
WEIGHTED_SELLER_PRICE_LOGICAL_ID = (
    f"pair::{WEIGHTED_SELLER_PRICE_DISCOUNTED_METRIC_KEY}::{SELLER_PRICE_DISCOUNTED_METRIC_KEY}"
)
CTR_LOGICAL_METRIC_ID = "pair::ctr::ctr"
AUTH_DISCOUNT_LOGICAL_METRIC_ID = (
    f"pair::{AVG_EFFECTIVE_DISCOUNT_METRIC_KEY}::{EFFECTIVE_DISCOUNT_METRIC_KEY}"
)
TOTAL_ORDER_SUM_SELECTOR = (
    '[data-metric-config-row][data-total-metric-key="total_orderSum"] '
    "[data-metric-display-select]"
)
RETIRED_METRIC_KEYS = frozenset(
    (
        *INCIDENT_STOCK_METRIC_KEYS,
        *INVENTORY_PLANNING_LEGACY_METRIC_KEYS,
        *LEGACY_COST_PROXY_1_ARCHIVED_METRIC_KEYS,
        LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY,
    )
)


def main() -> None:
    _check_server_config_sanitizer()
    with TemporaryDirectory(prefix="web-vitrina-user-config-browser-") as tmp:
        composition = _build_composition(Path(tmp) / "runtime")
        with FixtureServer(composition) as server:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    _run_seller_price_pair_checks(browser, server)
                    server.reset_user_config()
                    _run_buyout_pair_checks(browser, server)
                    server.reset_user_config()
                    _run_ctr_persistence_checks(browser, server)
                    server.reset_user_config()
                    _run_checks(browser, server)
                    server.reset_user_config()
                    _run_authenticated_discount_pair_checks(browser, server)
                    server.reset_user_config()
                    _run_profile_isolation_checks(browser, server)
                finally:
                    browser.close()
    print(
        {
            "status": "ok",
            "checks": [
                "v3_v4_v5_sanitizer",
                "seller_price_weighted_pair_migration",
                "authenticated_discount_total_sku_pair_migration",
                "buyout_total_sku_logical_pair",
                "buyout_saved_preset_compatibility",
                "buyout_shared_display_control",
                "ctr_failed_save_pending_retry",
                "ctr_conflict_catalog_rebase",
                "user_config_retry_loop_bounded",
                "ctr_page_reread_catalog_evolution",
                "ctr_hard_reload_dom_order",
                "ctr_total_sku_single_pair",
                "proxy_v4_unit_margin_pair_blank_period_render",
                "local_migration_total_basis",
                "local_migration_scope_only_preserved",
                "local_migration_related_preferences_preserved",
                "local_migration_idempotent",
                "server_priority",
                "same_profile_A_B_cache_isolation_and_old_tab_precondition",
                "retired_metric_sanitation",
                "reload",
                "preset_crud",
                "manual_selection_isolation",
                "hidden_stale_member",
                "sku_highlight_blue_yellow",
                "sku_highlight_reload_reset",
                "sku_highlight_stale_sanitation",
                "modal_search_and_layout",
                "cleared_local_storage",
            ],
        }
    )


def _check_server_config_sanitizer() -> None:
    sanitized = _sanitize_web_vitrina_metric_presentation_config(
        {
            "version": 3,
            "scopes": {
                "sku": {
                    "order": ["wb_stock_incident_qty", "wb_stock_effective_qty"],
                    "display": {
                        "wb_stock_incident_qty": "shown",
                        "wb_stock_effective_qty": "collapsed",
                    },
                    "manual": True,
                }
            },
            "sku_presets": [
                {
                    "preset_id": "focus",
                    "name": "Фокус",
                    "metric_keys": ["wb_stock_incident_qty", "stale_metric"],
                }
            ],
            "sku_metric_selection": {
                "mode": "preset",
                "preset_id": "focus",
                "all": False,
                "metric_keys": [],
            },
            "sku_highlight_metric_keys": [
                "wb_stock_incident_qty",
                "wb_stock_incident_qty",
                "",
                "wb_stock_effective_qty",
                "x" * 161,
            ],
            "migrations": {
                "incident_effective_shown_v1": True,
                "sku_presets_seeded_v1": True,
            },
        }
    )
    if (
        sanitized.get("version") != 3
        or sanitized["scopes"]["sku"]["display"].get("wb_stock_incident_qty") != "shown"
        or sanitized.get("sku_presets", [{}])[0].get("metric_keys")
        != ["wb_stock_incident_qty", "stale_metric"]
        or (sanitized.get("sku_metric_selection") or {}).get("preset_id") != "focus"
        or sanitized.get("sku_highlight_metric_keys")
        != ["wb_stock_incident_qty", "wb_stock_effective_qty"]
        or not sanitized.get("migrations", {}).get("incident_effective_shown_v1")
    ):
        raise AssertionError(f"server sanitizer must preserve v3 statuses/presets/selection, got {sanitized}")

    legacy = _sanitize_web_vitrina_metric_presentation_config(
        {
            "version": 2,
            "scopes": {
                "sku": {
                    "order": ["wb_stock_incident_qty"],
                    "display": {"wb_stock_incident_qty": "collapsed"},
                    "manual": True,
                }
            },
        }
    )
    if (
        legacy.get("version") != 3
        or legacy.get("migrations", {}).get("incident_effective_shown_v1")
        or legacy.get("migrations", {}).get("sku_presets_seeded_v1")
        or legacy["scopes"]["sku"]["display"].get("wb_stock_incident_qty") != "collapsed"
    ):
        raise AssertionError(f"legacy config must retain narrow client migration evidence, got {legacy}")

    unified = _sanitize_web_vitrina_metric_presentation_config(
        {
            "version": 4,
            "presentation": {
                "order": [
                    "pair::total_orderSum::orderSum",
                    "pair::total_orderSum::orderSum",
                    "",
                    "x" * 401,
                    "sku::ctr",
                ],
                "display": {
                    "pair::total_orderSum::orderSum": "hidden",
                    "sku::ctr": "collapsed",
                    "sku::bad": "invalid",
                },
                "manual": True,
            },
            "expanded_anchors": ["pair::total_orderSum::orderSum"],
            "migrations": {
                "incident_effective_shown_v1": True,
                "sku_presets_seeded_v1": True,
                "unified_presentation_v1": True,
                "inventory_planning_metric_keys_v1": [
                    "inventory_wb_total_qty_v1",
                    "inventory_wb_total_qty_v1",
                    "x" * 161,
                ],
            },
        }
    )
    if (
        unified.get("version") != 4
        or unified.get("presentation", {}).get("order")
        != ["pair::total_orderSum::orderSum", "sku::ctr"]
        or unified.get("presentation", {}).get("display")
        != {
            "pair::total_orderSum::orderSum": "hidden",
            "sku::ctr": "collapsed",
        }
        or not unified.get("presentation", {}).get("manual")
        or not unified.get("migrations", {}).get("unified_presentation_v1")
        or unified.get("migrations", {}).get("inventory_planning_metric_keys_v1")
        != ["inventory_wb_total_qty_v1"]
    ):
        raise AssertionError(f"server sanitizer must preserve bounded v4 unified config, got {unified}")

    weighted_v5 = _sanitize_web_vitrina_metric_presentation_config(
        {
            "version": 5,
            "presentation": {
                "order": [WEIGHTED_SELLER_PRICE_LOGICAL_ID],
                "display": {WEIGHTED_SELLER_PRICE_LOGICAL_ID: "collapsed"},
                "manual": True,
            },
            "migrations": {
                "unified_presentation_v1": True,
                "seller_price_weighted_v1": True,
            },
        }
    )
    if (
        weighted_v5.get("version") != 5
        or weighted_v5.get("presentation", {}).get("order")
        != [WEIGHTED_SELLER_PRICE_LOGICAL_ID]
        or weighted_v5.get("presentation", {}).get("display", {}).get(
            WEIGHTED_SELLER_PRICE_LOGICAL_ID
        )
        != "collapsed"
        or not weighted_v5.get("migrations", {}).get("seller_price_weighted_v1")
    ):
        raise AssertionError(f"server sanitizer must preserve bounded v5 migration state, got {weighted_v5}")


def _run_authenticated_discount_pair_checks(browser, server: "FixtureServer") -> None:
    _remove_fixture_metric(server.composition, AVG_EFFECTIVE_DISCOUNT_METRIC_KEY)
    _add_fixture_logical_metric_pair(
        server.composition,
        metric_key=EFFECTIVE_DISCOUNT_METRIC_KEY,
        total_metric_key=AVG_EFFECTIVE_DISCOUNT_METRIC_KEY,
        label="СПП с авторизацией",
        section_id="section:Скидки",
        section_label="Скидки",
    )
    old_id = f"sku::{EFFECTIVE_DISCOUNT_METRIC_KEY}"
    neighbor_id = "total::total_orderSum"
    server.user_config = {
        "status": "ok",
        "revision": 1,
        "updated_at": "2026-09-29T10:00:00Z",
        "config": {
            "version": 5,
            "presentation": {
                "order": [neighbor_id, old_id],
                "display": {neighbor_id: "shown", old_id: "collapsed"},
                "manual": True,
            },
            "expanded_anchors": [old_id],
            "sku_presets": [],
            "sku_highlight_metric_keys": [],
            "sku_metric_selection": {"mode": "all", "preset_id": "", "all": True, "metric_keys": []},
            "migrations": {
                "incident_effective_shown_v1": True,
                "sku_presets_seeded_v1": True,
                "unified_presentation_v1": True,
                "seller_price_weighted_v1": True,
            },
        },
    }
    context = browser.new_context()
    page = context.new_page()
    page.goto(server.base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH, wait_until="domcontentloaded")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    _wait_for_server_save_count(server, 1)
    _open_metrics(page)
    pair = page.locator(
        f'[data-metric-config-row="{AUTH_DISCOUNT_LOGICAL_METRIC_ID}"]'
        f'[data-total-metric-key="{AVG_EFFECTIVE_DISCOUNT_METRIC_KEY}"]'
        f'[data-sku-metric-key="{EFFECTIVE_DISCOUNT_METRIC_KEY}"]'
    )
    if (
        pair.count() != 1
        or pair.get_attribute("data-metric-availability") != "common"
        or pair.locator(".metrics-config-label").inner_text().strip() != "СПП с авторизацией"
        or pair.locator("[data-metric-display-select]").input_value() != "collapsed"
        or "без WB Кошелька" not in (pair.locator(".metrics-config-label").get_attribute("title") or "")
    ):
        raise AssertionError("authenticated SKU and TOTAL discount must share one explained picker item")
    persisted = server.user_config["config"]
    order = persisted["presentation"]["order"]
    if (
        order.index(AUTH_DISCOUNT_LOGICAL_METRIC_ID) != order.index(neighbor_id) + 1
        or old_id in json.dumps(persisted, ensure_ascii=False)
        or persisted["presentation"]["display"].get(AUTH_DISCOUNT_LOGICAL_METRIC_ID) != "collapsed"
    ):
        raise AssertionError(f"authenticated discount migration must preserve order and display: {persisted}")
    save_count = server.save_count
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    page.wait_for_timeout(500)
    if server.save_count != save_count or pair.count() != 1:
        raise AssertionError("authenticated discount pair migration must be stable after reload")
    context.close()


def _run_seller_price_pair_checks(browser, server: "FixtureServer") -> None:
    neighbor_logical_id = "total::total_orderSum"
    server.user_config = {
        "status": "ok",
        "revision": 1,
        "updated_at": "2026-08-18T10:00:00Z",
        "config": {
            "version": 4,
            "presentation": {
                "order": [neighbor_logical_id, LEGACY_SELLER_PRICE_LOGICAL_ID],
                "display": {
                    neighbor_logical_id: "shown",
                    LEGACY_SELLER_PRICE_LOGICAL_ID: "collapsed",
                },
                "manual": True,
            },
            "expanded_anchors": [LEGACY_SELLER_PRICE_LOGICAL_ID],
            "sku_presets": [
                {
                    "preset_id": "seller-price",
                    "name": "Цена продавца",
                    "metric_keys": [LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY],
                }
            ],
            "sku_highlight_metric_keys": [LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY],
            "sku_metric_selection": {
                "mode": "manual",
                "preset_id": "",
                "all": False,
                "metric_keys": [LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY],
            },
            "migrations": {
                "incident_effective_shown_v1": True,
                "sku_presets_seeded_v1": True,
                "unified_presentation_v1": True,
            },
        },
    }
    server.save_count = 0
    context = browser.new_context()
    page = context.new_page()
    page.goto(server.base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH, wait_until="domcontentloaded")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    _wait_for_server_save_count(server, 1)

    _open_metrics(page)
    pair_row = page.locator(
        f'[data-metric-config-row="{WEIGHTED_SELLER_PRICE_LOGICAL_ID}"]'
        f'[data-total-metric-key="{WEIGHTED_SELLER_PRICE_DISCOUNTED_METRIC_KEY}"]'
        f'[data-sku-metric-key="{SELLER_PRICE_DISCOUNTED_METRIC_KEY}"]'
    )
    if (
        pair_row.count() != 1
        or pair_row.get_attribute("data-metric-availability") != "common"
        or pair_row.locator(".metrics-config-label").inner_text().strip() != "Цена продавца взвеш."
        or pair_row.locator("[data-metric-display-select]").input_value() != "collapsed"
    ):
        raise AssertionError(
            "weighted TOTAL and seller-price SKU must be one migrated common item: "
            f"count={pair_row.count()}, availability={pair_row.get_attribute('data-metric-availability') if pair_row.count() else ''}, "
            f"label={pair_row.locator('.metrics-config-label').inner_text().strip() if pair_row.count() else ''}, "
            f"display={pair_row.locator('[data-metric-display-select]').input_value() if pair_row.count() else ''}, "
            f"config={server.user_config}"
        )
    if page.locator(
        f'[data-total-metric-key="{LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY}"],'
        f'[data-sku-metric-key="{LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY}"]'
    ).count():
        raise AssertionError("legacy arithmetic seller price must not enter active settings")

    migrated = server.user_config["config"]
    serialized = json.dumps(migrated, ensure_ascii=False, sort_keys=True)
    migrated_order = migrated.get("presentation", {}).get("order", [])
    if (
        migrated.get("version") != 5
        or not migrated.get("migrations", {}).get("seller_price_weighted_v1")
        or migrated_order.index(WEIGHTED_SELLER_PRICE_LOGICAL_ID)
        != migrated_order.index(neighbor_logical_id) + 1
        or migrated.get("presentation", {}).get("display", {}).get(
            WEIGHTED_SELLER_PRICE_LOGICAL_ID
        )
        != "collapsed"
        or migrated.get("presentation", {}).get("manual") is not True
        or migrated.get("sku_presets", [{}])[0].get("metric_keys")
        != [SELLER_PRICE_DISCOUNTED_METRIC_KEY]
        or migrated.get("sku_highlight_metric_keys")
        != [SELLER_PRICE_DISCOUNTED_METRIC_KEY]
        or migrated.get("sku_metric_selection", {}).get("metric_keys")
        != [SELLER_PRICE_DISCOUNTED_METRIC_KEY]
        or LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY in serialized
        or LEGACY_SELLER_PRICE_LOGICAL_ID in serialized
    ):
        raise AssertionError(f"seller-price v4->v5 migration lost or retained stale state: {migrated}")

    _open_sku_metric_picker(page)
    if page.locator(
        f'[data-sku-metric-option="{SELLER_PRICE_DISCOUNTED_METRIC_KEY}"]'
    ).count() != 1:
        raise AssertionError("seller price must remain one SKU picker item")
    if page.locator(
        f'[data-sku-metric-option="{LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY}"]'
    ).count():
        raise AssertionError("legacy arithmetic TOTAL must be absent from SKU picker")

    save_count_after_migration = server.save_count
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    page.wait_for_timeout(700)
    if server.save_count != save_count_after_migration:
        raise AssertionError(
            "seller-price presentation migration must be idempotent after its first save"
        )
    if page.locator(
        f'[data-metric-key="{LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY}"]'
    ).count():
        raise AssertionError("legacy arithmetic seller price must not render in the table")
    context.close()


def _run_buyout_pair_checks(browser, server: "FixtureServer") -> None:
    server.user_config = {
        "status": "ok",
        "revision": 1,
        "updated_at": "2026-06-01T10:00:00Z",
        "config": {
            "version": 5,
            "presentation": {
                "order": [BUYOUT_LOGICAL_METRIC_ID],
                "display": {BUYOUT_LOGICAL_METRIC_ID: "shown"},
                "manual": True,
            },
            "expanded_anchors": [],
            "sku_presets": [
                {
                    "preset_id": "buyout",
                    "name": "Выкуп",
                    "metric_keys": [BUYOUT_PERCENT_METRIC_KEY],
                }
            ],
            "sku_highlight_metric_keys": [],
            "sku_metric_selection": {
                "mode": "preset",
                "preset_id": "buyout",
                "all": False,
                "metric_keys": [],
            },
            "migrations": {
                "incident_effective_shown_v1": True,
                "sku_presets_seeded_v1": True,
                "unified_presentation_v1": True,
                "seller_price_weighted_v1": True,
            },
        },
    }
    server.save_count = 0
    context = browser.new_context()
    page = context.new_page()
    page.goto(server.base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH, wait_until="domcontentloaded")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)

    total_selector = (
        f'tr[data-row-kind="total"] td[data-col-id="metric_label"]'
        f'[data-metric-key="{BUYOUT_PERCENT_METRIC_KEY}"]'
    )
    sku_selector = (
        f'tr[data-row-kind="sku"] td[data-col-id="metric_label"]'
        f'[data-metric-key="{BUYOUT_PERCENT_METRIC_KEY}"]'
    )
    if page.locator(total_selector).count() != 1 or page.locator(sku_selector).count() < 2:
        raise AssertionError("buyoutPercent must render one TOTAL row and current SKU rows")
    immature_cells = page.locator(
        f'td[data-metric-key="{BUYOUT_PERCENT_METRIC_KEY}"][data-cell-date]:not([data-cell-date=""])'
    ).all_inner_texts()
    if not immature_cells or any(value.strip() not in {"—", "(?)—"} for value in immature_cells):
        raise AssertionError(
            f"immature buyoutPercent SKU/TOTAL browser cells must render missing values, got {immature_cells}"
        )
    if page.locator(f'[data-metric-key="{LEGACY_AVG_BUYOUT_PERCENT_METRIC_KEY}"]').count():
        raise AssertionError("legacy avg_buyoutPercent must not render")
    if page.locator("[data-sku-metric-summary]").inner_text().strip() != "SKU-метрики: Выкуп":
        raise AssertionError("saved buyout preset must survive unified pair reconciliation")

    _open_sku_metric_picker(page)
    if page.locator(f'[data-sku-metric-option="{BUYOUT_PERCENT_METRIC_KEY}"]').count() != 1:
        raise AssertionError("SKU picker must contain exactly one logical buyoutPercent option")
    if page.locator(f'[data-sku-metric-option="{LEGACY_AVG_BUYOUT_PERCENT_METRIC_KEY}"]').count():
        raise AssertionError("legacy TOTAL average must not duplicate the SKU picker item")
    for metric_key in (
        PROXY_V4_PROFIT_RUB_METRIC_KEY,
        PROXY_V4_MARGIN_PCT_METRIC_KEY,
        PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY,
    ):
        if page.locator(f'[data-sku-metric-option="{metric_key}"]').count() != 1:
            raise AssertionError(f"SKU picker must contain one V4 metric item: {metric_key}")

    unit_rows = [
        row
        for row in server.composition["table_surface"]["rows"]
        if row["row_id"] == f"TOTAL|{PROXY_V4_TOTAL_MARGIN_PER_UNIT_RUB_METRIC_KEY}"
        or row["row_id"].endswith(f"|{PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY}")
    ]
    unit_total_rows = [row for row in unit_rows if row["row_kind"] == "total"]
    unit_sku_rows = [row for row in unit_rows if row["row_kind"] == "sku"]
    if (
        len(unit_total_rows) != 1
        or len(unit_sku_rows) < 2
        or any(
            row["values"]["metric_label"]["display_text"]
            != PROXY_V4_MARGIN_PER_UNIT_LABEL_RU
            for row in unit_rows
        )
    ):
        raise AssertionError(
            "unit margin must enter the unfiltered composition as one TOTAL row "
            "and current SKU rows with the exact label"
        )
    unit_value_cells = [
        cell["display_text"]
        for row in unit_rows
        for column_id, cell in row["values"].items()
        if column_id.startswith("date:")
    ]
    if not unit_value_cells or any(value.strip() != "—" for value in unit_value_cells):
        raise AssertionError(
            "unit-margin dates without complete V4 evidence must stay blank in the "
            f"unfiltered period composition, got {unit_value_cells}"
        )

    _open_metrics(page)
    pair_row = page.locator(
        f'[data-metric-config-row="{BUYOUT_LOGICAL_METRIC_ID}"]'
        f'[data-total-metric-key="{BUYOUT_PERCENT_METRIC_KEY}"]'
        f'[data-sku-metric-key="{BUYOUT_PERCENT_METRIC_KEY}"]'
    )
    if (
        pair_row.count() != 1
        or pair_row.get_attribute("data-metric-availability") != "common"
        or pair_row.locator(".metrics-config-label").inner_text().strip() != "Процент выкупа"
        or pair_row.locator(".metrics-config-scope-badge").count()
    ):
        raise AssertionError("TOTAL/SKU buyoutPercent must be one common logical row without scope badge")
    if page.locator(
        f'[data-total-metric-key="{LEGACY_AVG_BUYOUT_PERCENT_METRIC_KEY}"],'
        f'[data-sku-metric-key="{LEGACY_AVG_BUYOUT_PERCENT_METRIC_KEY}"]'
    ).count():
        raise AssertionError("legacy avg_buyoutPercent must not enter the metrics modal")
    for logical_id in PROXY_V4_LOGICAL_METRIC_IDS:
        v4_pair = page.locator(f'[data-metric-config-row="{logical_id}"]')
        if (
            v4_pair.count() != 1
            or v4_pair.get_attribute("data-metric-availability") != "common"
            or v4_pair.locator(".metrics-config-scope-badge").count()
        ):
            raise AssertionError(f"V4 SKU/TOTAL metrics must be one common logical item: {logical_id}")
    unit_logical_id = (
        f"pair::{PROXY_V4_TOTAL_MARGIN_PER_UNIT_RUB_METRIC_KEY}::"
        f"{PROXY_V4_MARGIN_PER_UNIT_RUB_METRIC_KEY}"
    )
    if (
        page.locator(f'[data-metric-config-row="{unit_logical_id}"] .metrics-config-label')
        .inner_text()
        .strip()
        != PROXY_V4_MARGIN_PER_UNIT_LABEL_RU
    ):
        raise AssertionError("unit-margin common picker item must keep its exact Russian label")

    display_select = pair_row.locator("[data-metric-display-select]")
    save_before = server.save_count
    display_select.select_option("hidden")
    _save_metrics(page)
    _wait_for_server_save_count(server, save_before + 1)
    page.wait_for_function(
        """({totalSelector, skuSelector}) => (
          document.querySelectorAll(totalSelector).length === 0
          && document.querySelectorAll(skuSelector).length === 0
        )""",
        arg={"totalSelector": total_selector, "skuSelector": sku_selector},
        timeout=5000,
    )
    saved = server.user_config["config"]
    if (
        saved.get("presentation", {}).get("order", []).count(BUYOUT_LOGICAL_METRIC_ID) != 1
        or saved.get("presentation", {}).get("display", {}).get(BUYOUT_LOGICAL_METRIC_ID)
        != "hidden"
        or saved.get("sku_presets", [{}])[0].get("metric_keys")
        != [BUYOUT_PERCENT_METRIC_KEY]
    ):
        raise AssertionError(f"paired display and preset membership must persist together, got {saved}")

    save_before = server.save_count
    display_select.select_option("shown")
    _save_metrics(page)
    _wait_for_server_save_count(server, save_before + 1)
    page.wait_for_function(
        """({totalSelector, skuSelector}) => (
          document.querySelectorAll(totalSelector).length === 1
          && document.querySelectorAll(skuSelector).length >= 2
        )""",
        arg={"totalSelector": total_selector, "skuSelector": sku_selector},
        timeout=5000,
    )
    context.close()


def _metric_modal_order(page) -> list[str]:
    return page.evaluate(
        """() => Array.from(document.querySelectorAll(
          '[data-metric-config-row]:not(.is-header)'
        )).map((row) => row.getAttribute('data-logical-metric-id') || '')"""
    )


def _table_metric_dom_index(page, metric_key: str) -> int:
    return int(
        page.evaluate(
            """(metricKey) => Array.from(document.querySelectorAll(
              '[data-table-body] tr[data-row-kind="total"] td[data-col-id="metric_label"]'
            )).findIndex((node) => (node.getAttribute('data-metric-key') || '') === metricKey)""",
            metric_key,
        )
    )


def _dispatch_metric_drag_after(page, logical_metric_id: str, target_logical_metric_id: str) -> None:
    source_selector = (
        f'[data-metric-config-row="{logical_metric_id}"] [data-metric-drag-handle]'
    )
    target_selector = f'[data-metric-config-row="{target_logical_metric_id}"]'
    page.evaluate(
        """({sourceSelector, targetSelector}) => {
          const source = document.querySelector(sourceSelector);
          const target = document.querySelector(targetSelector);
          if (!source || !target) throw new Error('missing CTR DnD source or target');
          const rect = target.getBoundingClientRect();
          const data = new DataTransfer();
          const init = {
            bubbles: true,
            cancelable: true,
            dataTransfer: data,
            clientX: rect.left + Math.max(8, Math.min(rect.width / 2, rect.width - 4)),
            clientY: rect.top + Math.max(4, rect.height * 0.75)
          };
          source.dispatchEvent(new DragEvent('dragstart', init));
          target.dispatchEvent(new DragEvent('dragover', init));
          target.dispatchEvent(new DragEvent('drop', init));
          source.dispatchEvent(new DragEvent('dragend', init));
        }""",
        {"sourceSelector": source_selector, "targetSelector": target_selector},
    )


def _reread_page_composition(page) -> None:
    if page.locator("[data-metrics-presentation]").get_attribute("hidden") is None:
        page.locator("[data-metrics-settings-close]").first.click()
    page.evaluate("() => loadPageComposition()")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=10000)


def _run_ctr_persistence_checks(browser, server: "FixtureServer") -> None:
    seed_context = browser.new_context()
    seed_page = seed_context.new_page()
    seed_page.goto(server.base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH, wait_until="domcontentloaded")
    _open_metrics(seed_page)
    seed_page.wait_for_selector(f'[data-metric-config-row="{CTR_LOGICAL_METRIC_ID}"]')
    ctr_rows = seed_page.locator(f'[data-metric-config-row="{CTR_LOGICAL_METRIC_ID}"]')
    if (
        ctr_rows.count() != 1
        or ctr_rows.first.get_attribute("data-total-metric-key") != "ctr"
        or ctr_rows.first.get_attribute("data-sku-metric-key") != "ctr"
    ):
        raise AssertionError("CTR must be one exact TOTAL/SKU logical pair")
    initial_config = seed_page.evaluate("() => buildMetricPresentationPersistedPayload()")
    initial_order = list(initial_config.get("presentation", {}).get("order") or [])
    if initial_order.count(CTR_LOGICAL_METRIC_ID) != 1 or len(initial_order) < 4:
        raise AssertionError(f"CTR seed logical order is invalid: {initial_order}")
    seed_context.close()

    server.user_config = {
        "status": "ok",
        "revision": 10,
        "updated_at": "2026-08-29T08:00:00Z",
        "config": initial_config,
    }
    server.save_count = 0
    server.request_count = 0
    server.transient_failures_remaining = 1

    context = browser.new_context()
    page = context.new_page()
    page.goto(server.base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH, wait_until="domcontentloaded")
    _open_metrics(page)
    page.wait_for_selector(f'[data-metric-config-row="{CTR_LOGICAL_METRIC_ID}"]')
    before_order = _metric_modal_order(page)
    target = next(item for item in before_order if item != CTR_LOGICAL_METRIC_ID)
    _dispatch_metric_drag_after(page, CTR_LOGICAL_METRIC_ID, target)
    desired_order = _metric_modal_order(page)
    if desired_order == before_order or desired_order.index(CTR_LOGICAL_METRIC_ID) != desired_order.index(target) + 1:
        raise AssertionError(f"CTR drag did not create the desired order: {desired_order}")
    _save_metrics(page)

    _wait_for_server_request_count(server, 1)
    page.wait_for_function(
        "() => (document.querySelector('[data-metrics-presentation-summary]') || {}).textContent.includes('повтор 1/2')",
        timeout=5000,
    )
    if server.save_count != 0 or server.user_config["config"]["presentation"]["order"] != initial_order:
        raise AssertionError("controlled failed save must not be reported as persisted")

    _reread_page_composition(page)
    _open_metrics(page)
    pending_reread_order = _metric_modal_order(page)
    if pending_reread_order != desired_order:
        raise AssertionError(
            "pending CTR order must survive ordinary page-composition reread, "
            f"desired={desired_order}, reread={pending_reread_order}"
        )
    _wait_for_server_save_count(server, 1)
    page.wait_for_function(
        "() => (document.querySelector('[data-metrics-presentation-summary]') || {}).textContent.includes('Настройки: сохранено')",
        timeout=5000,
    )
    if server.user_config["config"]["presentation"]["order"] != desired_order:
        raise AssertionError(f"bounded retry did not persist latest CTR revision: {server.user_config}")

    persisted_dom_index = _table_metric_dom_index(page, "ctr")
    if persisted_dom_index < 0:
        raise AssertionError("CTR must remain rendered after the retry")
    context.close()

    reload_context = browser.new_context()
    reload_page = reload_context.new_page()
    reload_page.goto(server.base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH, wait_until="domcontentloaded")
    _open_metrics(reload_page)
    if _metric_modal_order(reload_page) != desired_order:
        raise AssertionError("new browser must restore the retried CTR logical order")
    if _table_metric_dom_index(reload_page, "ctr") != persisted_dom_index:
        raise AssertionError("hard reload must restore the same rendered CTR DOM index")

    conflict_base_order = _metric_modal_order(reload_page)
    remote_config = deepcopy(server.user_config["config"])
    remote_order = list(remote_config["presentation"]["order"])
    remote_moved_id = next(
        item for item in reversed(remote_order) if item != CTR_LOGICAL_METRIC_ID
    )
    remote_order.remove(remote_moved_id)
    remote_order.insert(0, remote_moved_id)
    remote_display_id = next(
        item for item in remote_order if item not in {CTR_LOGICAL_METRIC_ID, remote_moved_id}
    )
    remote_config["presentation"]["order"] = remote_order
    remote_config["presentation"].setdefault("display", {})[remote_display_id] = "hidden"
    remote_config["sku_presets"] = [
        *remote_config.get("sku_presets", []),
        {"preset_id": "remote-focus", "name": "Чужой фокус", "metric_keys": ["ctr"]},
    ]
    remote_config["sku_highlight_metric_keys"] = ["ctr"]
    remote_config["sku_metric_selection"] = {
        "mode": "manual",
        "preset_id": "",
        "all": True,
        "metric_keys": [],
    }
    server.user_config = {
        "status": "ok",
        "revision": int(server.user_config["revision"]) + 1,
        "updated_at": "2026-08-29T08:05:00Z",
        "config": remote_config,
    }
    request_before = server.request_count
    save_before = server.save_count
    conflict_target = next(
        item for item in reversed(conflict_base_order) if item != CTR_LOGICAL_METRIC_ID
    )
    _dispatch_metric_drag_after(reload_page, CTR_LOGICAL_METRIC_ID, conflict_target)
    _save_metrics(reload_page)
    _wait_for_server_request_count(server, request_before + 2)
    _wait_for_server_save_count(server, save_before + 1)
    conflict_saved = server.user_config["config"]
    conflict_order = conflict_saved["presentation"]["order"]
    if (
        conflict_order[0] != remote_moved_id
        or conflict_order.index(CTR_LOGICAL_METRIC_ID) != conflict_order.index(conflict_target) + 1
        or conflict_saved["presentation"]["display"].get(remote_display_id) != "hidden"
        or "remote-focus" not in [preset.get("preset_id") for preset in conflict_saved.get("sku_presets", [])]
        or conflict_saved.get("sku_highlight_metric_keys") != ["ctr"]
    ):
        raise AssertionError(f"409 rebase clobbered local or newer remote presentation state: {conflict_saved}")

    synthetic_rebase = reload_page.evaluate(
        """() => rebaseMetricPresentationConfig(
          {version: 5, presentation: {order: ['a', 'b'], display: {a: 'shown'}, manual: true}, expanded_anchors: ['a'], sku_presets: [], sku_highlight_metric_keys: [], sku_metric_selection: {mode: 'manual', all: true, metric_keys: []}, migrations: {unified_presentation_v1: true, seller_price_weighted_v1: true}},
          {version: 5, presentation: {order: ['b', 'a'], display: {a: 'shown'}, manual: true}, expanded_anchors: ['a'], sku_presets: [], sku_highlight_metric_keys: [], sku_metric_selection: {mode: 'manual', all: true, metric_keys: []}, migrations: {unified_presentation_v1: true, seller_price_weighted_v1: true}},
          {version: 5, presentation: {order: ['a', 'b'], display: {a: 'hidden'}, manual: true}, expanded_anchors: ['a', 'remote-anchor'], sku_presets: [{preset_id: 'remote', name: 'Remote', metric_keys: ['ctr']}], sku_highlight_metric_keys: ['ctr'], sku_metric_selection: {mode: 'manual', all: true, metric_keys: []}, migrations: {unified_presentation_v1: true, seller_price_weighted_v1: true}}
        )"""
    )
    if (
        synthetic_rebase["expanded_anchors"] != ["a", "remote-anchor"]
        or synthetic_rebase["presentation"]["display"].get("a") != "hidden"
        or synthetic_rebase["sku_presets"][0]["presetId"] != "remote"
        or synthetic_rebase["sku_highlight_metric_keys"] != ["ctr"]
    ):
        raise AssertionError(f"three-way rebase must preserve untouched remote fields: {synthetic_rebase}")

    _add_fixture_logical_metric_pair(
        server.composition,
        metric_key="catalog_probe",
        label="Каталожная проверка",
        section_id="section:Воронка",
        section_label="Воронка",
    )
    _reread_page_composition(reload_page)
    _open_metrics(reload_page)
    added_order = _metric_modal_order(reload_page)
    probe_logical_id = "pair::catalog_probe::catalog_probe"
    if (
        [item for item in added_order if item != probe_logical_id] != conflict_order
        or added_order[-1] != probe_logical_id
    ):
        raise AssertionError(
            "new catalog metrics must append canonically without sorting existing user order, "
            f"before={conflict_order}, after={added_order}"
        )
    _remove_fixture_metric(server.composition, "catalog_probe")
    _reread_page_composition(reload_page)
    _open_metrics(reload_page)
    if _metric_modal_order(reload_page) != conflict_order:
        raise AssertionError("archiving another catalog metric must not disturb CTR/user order")
    reload_context.close()

    final_context = browser.new_context()
    final_page = final_context.new_page()
    final_page.goto(server.base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH, wait_until="domcontentloaded")
    _open_metrics(final_page)
    final_order = _metric_modal_order(final_page)
    if final_order != conflict_order or final_order.count(CTR_LOGICAL_METRIC_ID) != 1:
        raise AssertionError(f"final hard reload lost or duplicated CTR: {final_order}")
    if _table_metric_dom_index(final_page, "ctr") < 0:
        raise AssertionError("final hard reload must render CTR in the table DOM")
    bounded_request_before = server.request_count
    bounded_save_before = server.save_count
    server.transient_failures_remaining = 5
    final_page.locator(
        f'[data-metric-config-row="{CTR_LOGICAL_METRIC_ID}"] [data-metric-display-select]'
    ).select_option("collapsed")
    _save_metrics(final_page)
    _wait_for_server_request_count(server, bounded_request_before + 3)
    final_page.wait_for_function(
        "() => (document.querySelector('[data-metrics-presentation-summary]') || {}).textContent.includes('изменение осталось ожидающим')",
        timeout=7000,
    )
    final_page.wait_for_timeout(1600)
    if server.request_count != bounded_request_before + 3 or server.save_count != bounded_save_before:
        raise AssertionError(
            "failed user-config save must stop after the bounded retry budget, "
            f"requests={server.request_count - bounded_request_before}, saves={server.save_count - bounded_save_before}"
        )
    final_context.close()


def _run_checks(browser, server: "FixtureServer") -> None:
    local_candidate = {
        "version": 2,
        "scopes": {
            "total": {
                "order": [
                    "total_orderSum",
                    LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY,
                    "total_wb_stock_fact_qty",
                    "avg_cost_price_rub",
                    "total_proxy_profit_rub",
                    "avg_ctr_current",
                ],
                "display": {
                    "total_orderSum": "hidden",
                    LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY: "collapsed",
                    "total_wb_stock_fact_qty": "collapsed",
                    "avg_cost_price_rub": "hidden",
                },
                "manual": True,
            },
            "sku": {
                "order": [
                    SELLER_PRICE_DISCOUNTED_METRIC_KEY,
                    "avg_addToCartConversion",
                    "wb_stock_fact_qty",
                    "cost_price_rub",
                    "proxy_profit_rub",
                ],
                "display": {
                    SELLER_PRICE_DISCOUNTED_METRIC_KEY: "collapsed",
                    "avg_addToCartConversion": "hidden",
                    "wb_stock_fact_qty": "collapsed",
                    "cost_price_rub": "hidden",
                },
                "manual": True,
            },
        },
        "expanded_anchors": ["sku::wb_stock_fact_qty", "total::avg_cost_price_rub"],
        "sku_presets": [
            {
                "preset_id": "saved",
                "name": "Сохранённый",
                "metric_keys": ["avg_price_seller_discounted"],
            }
        ],
        "sku_highlight_metric_keys": ["avg_price_seller_discounted"],
        "sku_metric_selection": {
            "mode": "preset",
            "preset_id": "saved",
            "all": False,
            "metric_keys": [],
        },
    }
    context = browser.new_context()
    page = context.new_page()
    page.add_init_script(
        "(() => { const [storageKey, payload] = "
        + json.dumps([STORAGE_KEY, local_candidate], ensure_ascii=False)
        + "; window.localStorage.setItem(storageKey, JSON.stringify(payload)); })();"
    )
    page.goto(server.base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH, wait_until="domcontentloaded")
    _open_metrics(page)
    page.wait_for_selector(TOTAL_ORDER_SUM_SELECTOR)
    _wait_for_server_save_count(server, 1)
    migrated = server.user_config["config"]
    migrated_display = migrated.get("presentation", {}).get("display", {})
    migrated_total_order_sum = next(
        (
            status
            for logical_id, status in migrated_display.items()
            if "total_orderSum" in logical_id
        ),
        "",
    )
    if (
        migrated.get("version") != 5
        or migrated_total_order_sum != "hidden"
        or migrated.get("presentation", {}).get("order", [None])[0]
        != "total::total_orderSum"
        or migrated_display.get(WEIGHTED_SELLER_PRICE_LOGICAL_ID) != "collapsed"
        or migrated_display.get("sku::avg_addToCartConversion") != "hidden"
        or not migrated.get("migrations", {}).get("incident_effective_shown_v1")
        or not migrated.get("migrations", {}).get("unified_presentation_v1")
        or not migrated.get("migrations", {}).get("seller_price_weighted_v1")
        or [preset.get("name") for preset in migrated.get("sku_presets", [])] != ["Сохранённый"]
        or migrated.get("sku_presets", [{}])[0].get("metric_keys")
        != [SELLER_PRICE_DISCOUNTED_METRIC_KEY]
        or migrated.get("sku_highlight_metric_keys") != [SELLER_PRICE_DISCOUNTED_METRIC_KEY]
        or migrated.get("sku_metric_selection", {}).get("preset_id") != "saved"
    ):
        raise AssertionError(f"valid localStorage must migrate once when server config is missing, got {migrated}")
    save_count_after_migration = server.save_count
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    page.wait_for_timeout(700)
    if server.save_count != save_count_after_migration:
        raise AssertionError(
            "versioned unified migration must be idempotent after its first persisted save, "
            f"before={save_count_after_migration}, after={server.save_count}"
        )
    _assert_retired_metrics_absent(page, migrated)
    context.close()

    server.user_config = {
        "status": "ok",
        "revision": 4,
        "updated_at": "2026-06-01T10:00:00Z",
        "config": {
            "version": 2,
            "scopes": {
                "total": {
                    "order": [
                        "total_orderSum",
                        "total_wb_stock_fact_qty",
                        "avg_cost_price_rub",
                        "total_orderCount",
                    ],
                    "display": {
                        "total_wb_stock_fact_qty": "collapsed",
                        "avg_cost_price_rub": "hidden",
                    },
                    "manual": True,
                },
                "sku": {
                    "order": ["wb_stock_fact_qty", "cost_price_rub"],
                    "display": {"cost_price_rub": "hidden"},
                    "manual": True,
                },
            },
            "expanded_anchors": ["sku::wb_stock_fact_qty"],
        },
    }
    server.save_count = 0
    stale_context = browser.new_context()
    stale_page = stale_context.new_page()
    stale_page.add_init_script(
        "(() => { const [storageKey, payload] = "
        + json.dumps([STORAGE_KEY, local_candidate], ensure_ascii=False)
        + "; window.localStorage.setItem(storageKey, JSON.stringify(payload)); })();"
    )
    stale_page.goto(server.base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH, wait_until="domcontentloaded")
    _open_metrics(stale_page)
    stale_page.wait_for_selector(TOTAL_ORDER_SUM_SELECTOR)
    _wait_for_server_save_count(server, 1)
    if stale_page.locator(TOTAL_ORDER_SUM_SELECTOR).input_value() != "shown":
        raise AssertionError("stale localStorage must not hide total_orderSum when server config exists")
    if server.user_config["config"].get("version") != 5:
        raise AssertionError("server v2 metric config must migrate in place to v5")
    _assert_retired_metrics_absent(stale_page, server.user_config["config"])

    stale_page.select_option(TOTAL_ORDER_SUM_SELECTOR, "hidden")
    _save_metrics(stale_page)
    _wait_for_server_save_count(server, 2)
    if server.user_config["revision"] != 6:
        raise AssertionError(f"user change must persist to next server revision, got {server.user_config}")
    _assert_retired_metrics_absent(stale_page, server.user_config["config"])
    stale_context.close()

    clear_context = browser.new_context()
    clear_page = clear_context.new_page()
    clear_page.goto(server.base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH, wait_until="domcontentloaded")
    _open_metrics(clear_page)
    clear_page.wait_for_selector(TOTAL_ORDER_SUM_SELECTOR)
    if clear_page.locator(TOTAL_ORDER_SUM_SELECTOR).input_value() != "hidden":
        raise AssertionError("cleared localStorage/new browser context must restore server-side metric config")
    _assert_retired_metrics_absent(clear_page, server.user_config["config"])
    _check_sku_metric_presets(clear_page, server)
    presets_before_reset = deepcopy(server.user_config["config"].get("sku_presets", []))
    saves_before_reset = server.save_count
    clear_page.locator("[data-reset-filters]").evaluate("button => button.click()")
    _wait_for_server_save_count(server, saves_before_reset + 1)
    assert server.user_config["config"].get("sku_presets", []) == presets_before_reset
    clear_context.close()


def _assert_retired_metrics_absent(page, config: object | None = None) -> None:
    for metric_key in RETIRED_METRIC_KEYS:
        selector = (
            f'[data-total-metric-key="{metric_key}"],'
            f'[data-sku-metric-key="{metric_key}"]'
        )
        if page.locator(selector).count():
            raise AssertionError(f"retired metric leaked into settings/picker: {metric_key}")
    if config is None:
        return
    serialized = json.dumps(config, ensure_ascii=False, sort_keys=True)
    leaked = sorted(metric_key for metric_key in RETIRED_METRIC_KEYS if metric_key in serialized)
    if leaked:
        raise AssertionError(f"retired metric keys survived saved-state sanitation: {leaked}")


def _open_metrics(page) -> None:
    filters = page.locator("[data-filters-rail]")
    if filters.count() and filters.is_visible():
        page.locator("[data-filters-close]").click()
    modal = page.locator("[data-metrics-presentation]")
    if modal.get_attribute("hidden") is not None:
        page.locator("[data-metrics-settings-open]").click()
    page.wait_for_selector("[data-metrics-presentation]:not([hidden])", timeout=5000)
    page.locator("[data-metric-list-filter]").select_option("all")


def _save_metrics(page) -> None:
    page.locator("[data-metrics-settings-save]").click()
    _open_metrics(page)


def _wait_for_server_save_count(server: "FixtureServer", expected: int) -> None:
    import time

    deadline = time.time() + 5
    while time.time() < deadline:
        if server.save_count >= expected:
            return
        time.sleep(0.05)
    raise AssertionError(f"user config save was not observed, expected {expected}, got {server.save_count}")


def _wait_for_server_request_count(server: "FixtureServer", expected: int) -> None:
    import time

    deadline = time.time() + 5
    while time.time() < deadline:
        if server.request_count >= expected:
            return
        time.sleep(0.02)
    raise AssertionError(
        f"user config save request was not observed, expected {expected}, got {server.request_count}"
    )


def _open_sku_metric_picker(page) -> None:
    if page.locator("[data-metrics-presentation]").get_attribute("hidden") is None:
        page.locator("[data-metrics-settings-close]").first.click()
    if page.locator("[data-filters-rail]").get_attribute("hidden") is not None:
        page.locator("[data-filters-toggle]").click()
    if page.locator("[data-sku-metric-panel]").get_attribute("hidden") is not None:
        page.locator("[data-sku-metric-toggle]").click()
    page.wait_for_selector("[data-sku-metric-panel]:not([hidden])", timeout=5000)


def _check_sku_metric_presets(page, server: "FixtureServer") -> None:
    _open_sku_metric_picker(page)
    mode_labels = page.locator("[data-sku-metric-mode]").all_inner_texts()
    if not any(label.startswith("Ручной выбор") for label in mode_labels) or not any(
        label.startswith("Анализ") for label in mode_labels
    ):
        raise AssertionError(f"picker must expose manual mode and the initial Анализ preset, got {mode_labels}")
    _check_sku_metric_highlights(page, server)

    page.locator("[data-sku-preset-configure]").click()
    page.wait_for_selector("[data-sku-preset-modal]:not([hidden])", timeout=5000)
    modal_layout = page.evaluate(
        """() => {
          const backdrop = document.querySelector('[data-sku-preset-modal]');
          const card = backdrop && backdrop.querySelector('.sku-preset-modal');
          const members = backdrop && backdrop.querySelector('[data-sku-preset-members]');
          const rect = card ? card.getBoundingClientRect() : null;
          const styles = card ? getComputedStyle(card) : null;
          const memberStyles = members ? getComputedStyle(members) : null;
          return {
            cardVisible: !!(rect && rect.width > 300 && rect.height > 300),
            insideViewport: !!(
              rect
              && rect.left >= 0
              && rect.top >= 0
              && rect.right <= window.innerWidth
              && rect.bottom <= window.innerHeight
            ),
            darkBackground: !!(
              styles
              && /^rgb\\((\\d+), (\\d+), (\\d+)\\)$/.test(styles.backgroundColor)
              && styles.backgroundColor !== 'rgb(255, 255, 255)'
            ),
            memberViewportHeight: members ? members.clientHeight : 0,
            memberScrollHeight: members ? members.scrollHeight : 0,
            memberOverflowY: memberStyles ? memberStyles.overflowY : '',
            groupCount: backdrop ? backdrop.querySelectorAll('.sku-preset-group').length : 0
          };
        }"""
    )
    if (
        not modal_layout["cardVisible"]
        or not modal_layout["insideViewport"]
        or not modal_layout["darkBackground"]
        or int(modal_layout["memberViewportHeight"]) < 180
        or int(modal_layout["memberScrollHeight"]) < int(modal_layout["memberViewportHeight"])
        or modal_layout["memberOverflowY"] not in {"auto", "scroll"}
        or int(modal_layout["groupCount"]) < 2
    ):
        raise AssertionError(f"preset modal and long grouped list must remain usable in dark UI, got {modal_layout}")
    original_member_count = page.locator("[data-sku-preset-member]").count()
    page.locator("[data-sku-preset-search]").fill("__metric_not_found__")
    if "Метрики не найдены" not in page.locator("[data-sku-preset-members]").inner_text():
        raise AssertionError("preset metric search must show a truthful no-match state")
    page.locator("[data-sku-preset-search]").fill("")
    if page.locator("[data-sku-preset-member]").count() != original_member_count:
        raise AssertionError("clearing preset metric search must restore the full non-hidden list")
    members = page.locator("[data-sku-preset-member]")
    if members.count() < 2:
        raise AssertionError("preset editor requires at least two non-hidden SKU metrics")
    for index in range(1, members.count()):
        members.nth(index).uncheck()
    page.locator("[data-sku-preset-name]").fill("Фокус")
    save_before = server.save_count
    page.locator("[data-sku-preset-save]").click()
    page.wait_for_function(
        "() => !!document.querySelector('[data-sku-preset-modal]').hidden",
        timeout=5000,
    )
    _wait_for_server_save_count(server, save_before + 1)
    preset_payload = server.user_config["config"]
    focus_presets = [
        preset for preset in preset_payload.get("sku_presets", []) if preset.get("name") == "Фокус"
    ]
    if len(focus_presets) != 1 or len(focus_presets[0].get("metric_keys", [])) != 1:
        raise AssertionError(f"renamed preset must persist its explicit metric set, got {preset_payload}")
    focus_preset = focus_presets[0]
    focus_preset_id = str(focus_preset["preset_id"])
    focus_metric_key = str(focus_preset["metric_keys"][0])
    if page.locator("[data-sku-metric-summary]").inner_text().strip() != "SKU-метрики: Фокус":
        raise AssertionError("saved preset must apply immediately")

    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    if page.locator("[data-sku-metric-summary]").inner_text().strip() != "SKU-метрики: Фокус":
        raise AssertionError("last selected preset must survive reload")

    _open_sku_metric_picker(page)
    manual_target = page.locator(
        f'[data-sku-metric-option]:not([data-sku-metric-option="{focus_metric_key}"])'
    ).first
    manual_target.click()
    save_before = server.save_count
    page.locator("[data-sku-metric-apply]").click()
    _wait_for_server_save_count(server, save_before + 1)
    after_manual = server.user_config["config"]
    persisted_focus = next(
        preset for preset in after_manual.get("sku_presets", []) if preset.get("preset_id") == focus_preset_id
    )
    if persisted_focus.get("metric_keys") != [focus_metric_key]:
        raise AssertionError("manual picker correction must not overwrite a saved preset")
    if (after_manual.get("sku_metric_selection") or {}).get("mode") != "manual":
        raise AssertionError("manual correction must persist as the last manual selection")

    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    if page.locator("[data-sku-metric-summary]").inner_text().strip() == "SKU-метрики: Фокус":
        raise AssertionError("manual last selection must remain distinct from the saved preset")

    _open_sku_metric_picker(page)
    page.locator("[data-sku-preset-configure]").click()
    page.wait_for_selector("[data-sku-preset-modal]:not([hidden])", timeout=5000)
    page.locator("[data-sku-preset-new]").click()
    page.locator("[data-sku-preset-name]").fill("Временный")
    save_before = server.save_count
    page.locator("[data-sku-preset-save]").click()
    page.wait_for_function(
        "() => !!document.querySelector('[data-sku-preset-modal]').hidden",
        timeout=5000,
    )
    _wait_for_server_save_count(server, save_before + 1)
    if not any(
        preset.get("name") == "Временный"
        for preset in server.user_config["config"].get("sku_presets", [])
    ):
        raise AssertionError("new preset must persist")

    _open_sku_metric_picker(page)
    page.locator("[data-sku-preset-configure]").click()
    page.wait_for_selector("[data-sku-preset-modal]:not([hidden])", timeout=5000)
    save_before = server.save_count
    page.locator("[data-sku-preset-delete]").click()
    _wait_for_server_save_count(server, save_before + 1)
    if any(
        preset.get("name") == "Временный"
        for preset in server.user_config["config"].get("sku_presets", [])
    ):
        raise AssertionError("deleted preset must be removed from the registry")
    page.locator("[data-sku-preset-close]").first.click()

    _open_sku_metric_picker(page)
    focus_color = page.locator(f'[data-sku-metric-color="{focus_metric_key}"]')
    if focus_color.count() != 1 or focus_color.is_disabled():
        raise AssertionError("visible focus metric must expose an enabled color checkbox before hiding")
    focus_color.check()
    save_before = server.save_count
    page.locator("[data-sku-metric-apply]").click()
    _wait_for_server_save_count(server, save_before + 1)
    if server.user_config["config"].get("sku_highlight_metric_keys") != [focus_metric_key]:
        raise AssertionError("focus metric highlight must persist before stale sanitation")

    _open_metrics(page)
    sku_display_selector = (
        f'[data-metric-config-row][data-sku-metric-key="{focus_metric_key}"] '
        "[data-metric-display-select]"
    )
    save_before = server.save_count
    page.select_option(sku_display_selector, "hidden")
    _save_metrics(page)
    _wait_for_server_save_count(server, save_before + 1)
    if focus_metric_key in server.user_config["config"].get("sku_highlight_metric_keys", []):
        raise AssertionError("hiding a metric must immediately remove its active invisible highlight")
    _open_sku_metric_picker(page)
    if page.locator(f'[data-sku-metric-option="{focus_metric_key}"]').count() != 0:
        raise AssertionError("a hidden metric must be excluded from the picker")
    page.locator(f'[data-sku-metric-mode="preset"][data-sku-metric-preset-id="{focus_preset_id}"]').click()
    save_before = server.save_count
    page.locator("[data-sku-metric-apply]").click()
    _wait_for_server_save_count(server, save_before + 1)
    stale_safe = server.user_config["config"]
    stale_focus = next(
        preset for preset in stale_safe.get("sku_presets", []) if preset.get("preset_id") == focus_preset_id
    )
    if stale_focus.get("metric_keys") != [focus_metric_key]:
        raise AssertionError("hiding a metric must not rewrite saved preset membership")
    server.user_config["config"]["sku_highlight_metric_keys"] = [focus_metric_key, "stale_metric"]
    save_before = server.save_count
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    _wait_for_server_save_count(server, save_before + 1)
    if server.user_config["config"].get("sku_highlight_metric_keys"):
        raise AssertionError(
            "reload sanitation must remove hidden and unavailable highlight keys from server config"
        )
    if page.locator("[data-sku-metric-summary]").inner_text().strip() != "SKU-метрики: Фокус":
        raise AssertionError("preset identity must survive reload when a stale member becomes hidden")


def _check_sku_metric_highlights(page, server: "FixtureServer") -> None:
    metric_keys = page.evaluate(
        """() => {
          const optionKeys = new Set(Array.from(document.querySelectorAll('[data-sku-metric-option]'))
            .map((node) => node.getAttribute('data-sku-metric-option') || '')
            .filter(Boolean));
          return Array.from(new Set(Array.from(document.querySelectorAll(
            '[data-table-body] tr[data-row-kind="sku"] td[data-metric-key][data-cell-date]:not([data-cell-date=""])'
          )).filter((node) => (
            (node.textContent || '').trim() !== '—'
            && (node.getAttribute('data-presentation-state') || '') !== 'unavailable'
          )).map((node) => node.getAttribute('data-metric-key') || '').filter((key) => optionKeys.has(key)))).slice(0, 2);
        }"""
    )
    if len(metric_keys) != 2:
        raise AssertionError(f"highlight smoke requires two rendered SKU metrics, got {metric_keys}")
    for metric_key in metric_keys:
        color_control = page.locator(f'[data-sku-metric-color="{metric_key}"]')
        if color_control.count() != 1 or color_control.is_disabled():
            raise AssertionError(f"shown metric must expose one enabled color checkbox: {metric_key}")
        color_control.check()
    palette_indexes = [
        page.locator(f'[data-sku-metric-color="{metric_key}"]').get_attribute(
            "data-sku-highlight-palette-index"
        )
        for metric_key in metric_keys
    ]
    if palette_indexes != ["1", "2"]:
        raise AssertionError(f"first two highlights must deterministically use blue/yellow, got {palette_indexes}")

    save_before = server.save_count
    page.locator("[data-sku-metric-apply]").click()
    _wait_for_server_save_count(server, save_before + 1)
    if server.user_config["config"].get("sku_highlight_metric_keys") != metric_keys:
        raise AssertionError(
            f"ordered highlight metric keys must persist server-side, got {server.user_config}"
        )
    _assert_sku_metric_highlight_render(page, metric_keys)

    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("[data-table-shell]:not(.is-hidden)", timeout=20000)
    _assert_sku_metric_highlight_render(page, metric_keys)
    _open_sku_metric_picker(page)
    reloaded_indexes = [
        page.locator(f'[data-sku-metric-color="{metric_key}"]').get_attribute(
            "data-sku-highlight-palette-index"
        )
        for metric_key in metric_keys
    ]
    if reloaded_indexes != ["1", "2"] or any(
        not page.locator(f'[data-sku-metric-color="{metric_key}"]').is_checked()
        for metric_key in metric_keys
    ):
        raise AssertionError(
            f"highlight order/colors must survive reload, got indexes={reloaded_indexes}"
        )

    save_before = server.save_count
    page.locator("[data-sku-metric-reset]").click()
    _wait_for_server_save_count(server, save_before + 1)
    if server.user_config["config"].get("sku_highlight_metric_keys") != []:
        raise AssertionError("SKU metric reset must clear the color selection")
    if page.locator('[data-sku-metric-highlight-index]:not([data-sku-metric-highlight-index=""])').count():
        raise AssertionError("SKU metric reset must remove all rendered user highlights")


def _assert_sku_metric_highlight_render(page, metric_keys: list[str]) -> None:
    result = page.evaluate(
        """(metricKeys) => {
          const metrics = metricKeys.map((metricKey, index) => {
            const temporal = Array.from(document.querySelectorAll(
              'tr[data-row-kind="sku"] td[data-metric-key="' + CSS.escape(metricKey) + '"][data-cell-date]:not([data-cell-date=""])'
            )).filter((node) => (
              (node.getAttribute('data-presentation-state') || '') !== 'unavailable'
              && (node.textContent || '').trim() !== '—'
            ));
            const labels = Array.from(document.querySelectorAll(
              'tr[data-row-kind="sku"] td[data-col-id="metric_label"][data-metric-key="' + CSS.escape(metricKey) + '"]'
            ));
            const expectedIndex = String(index + 1);
            const sample = temporal[0] || labels[0] || null;
            return {
              metricKey,
              temporalCount: temporal.length,
              labelCount: labels.length,
              allTemporalHighlighted: temporal.every((node) => (
                node.getAttribute('data-sku-metric-highlight-index') === expectedIndex
              )),
              allLabelsHighlighted: labels.every((node) => (
                node.getAttribute('data-sku-metric-highlight-index') === expectedIndex
              )),
              background: sample ? getComputedStyle(sample).backgroundColor : '',
              foreground: sample ? getComputedStyle(sample).color : '',
              paletteColor: sample
                ? getComputedStyle(sample).getPropertyValue('--sku-highlight-color').trim()
                : ''
            };
          });
          return {
            metrics,
            totalHighlightCount: document.querySelectorAll(
              'tr[data-row-kind="total"] [data-sku-metric-highlight-index]:not([data-sku-metric-highlight-index=""])'
            ).length,
            unavailableHighlightCount: document.querySelectorAll(
              '[data-presentation-state="unavailable"][data-sku-metric-highlight-index]:not([data-sku-metric-highlight-index=""])'
            ).length
          };
        }""",
        metric_keys,
    )
    if result["totalHighlightCount"] != 0 or result["unavailableHighlightCount"] != 0:
        raise AssertionError(f"highlight must exclude TOTAL and unavailable cells, got {result}")
    if any(
        not metric["temporalCount"]
        or not metric["labelCount"]
        or not metric["allTemporalHighlighted"]
        or not metric["allLabelsHighlighted"]
        for metric in result["metrics"]
    ):
        raise AssertionError(f"highlight must cover every rendered SKU/date value and label, got {result}")
    backgrounds = [metric["background"] for metric in result["metrics"]]
    if not all(backgrounds) or len(set(backgrounds)) != 2:
        raise AssertionError(f"first two highlights must render as distinct blue/yellow backgrounds, got {result}")
    if [metric["paletteColor"] for metric in result["metrics"]] != ["#3b82f6", "#facc15"]:
        raise AssertionError(f"first two rendered palette colors must be blue/yellow, got {result}")
    if any(metric["foreground"] != "rgb(244, 244, 245)" for metric in result["metrics"]):
        raise AssertionError(f"highlighted values must remain readable in the dark table, got {result}")


def _run_profile_isolation_checks(browser, server: "FixtureServer") -> None:
    context = browser.new_context()
    current = {"principal": "profile-A", "unavailable": False}
    saved = {}
    rejected = []
    namespace = "wb-core:sheet-vitrina-v1:web-vitrina:page-state:v1:metric-presentation:v1"

    def html_route(route):
        route.fulfill(content_type="text/html", body=_render_sheet_vitrina_web_vitrina_ui(
            read_path=DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
            operator_path="/sheet-vitrina-v1/operator", refresh_path=DEFAULT_SHEET_REFRESH_PATH,
            job_path=DEFAULT_SHEET_JOB_PATH, user_config_key=current["principal"]))

    def config_route(route):
        principal = current["principal"]
        if route.request.headers.get("x-webcore-user-config-key") != principal:
            rejected.append(route.request.method)
            route.fulfill(status=412, json={"error": "user_config_principal_changed"})
        elif current["unavailable"]:
            route.fulfill(status=503, json={"error": "module_unavailable"})
        elif route.request.method == "POST":
            saved[principal] = route.request.post_data_json["config"]
            route.fulfill(json={"status": "ok", "revision": 2, "config": saved[principal]})
        else:
            route.fulfill(json={"status": "ok" if principal in saved else "missing", "revision": 1,
                                "config": saved.get(principal)})

    context.route("**/sheet-vitrina-v1/vitrina", html_route)
    context.route("**/web-vitrina/user-config", config_route)
    try:
        page_a = context.new_page()
        page_a.goto(server.base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH)
        _open_metrics(page_a)
        page_a.select_option(TOTAL_ORDER_SUM_SELECTOR, "hidden")
        _save_metrics(page_a)
        page_a.wait_for_timeout(700)
        logical_id = page_a.locator('[data-metric-config-row][data-total-metric-key="total_orderSum"]').get_attribute("data-logical-metric-id")
        assert saved["profile-A"]["presentation"]["display"][logical_id] == "hidden"
        a_cache = page_a.evaluate("key => localStorage.getItem(key)", namespace + ":user:profile-A")
        # An unowned pre-change cache is deliberately left in the same profile.
        page_a.evaluate("([key,value]) => localStorage.setItem(key,value)", [namespace, a_cache])
        current["principal"] = "profile-B"
        page_b = context.new_page()
        page_b.goto(server.base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH)
        _open_metrics(page_b)
        assert page_b.locator(TOTAL_ORDER_SUM_SELECTOR).input_value() == "shown"
        page_b.select_option(TOTAL_ORDER_SUM_SELECTOR, "collapsed")
        _save_metrics(page_b)
        page_b.wait_for_timeout(700)
        before_b = deepcopy(saved.get("profile-B"))
        page_b.reload()
        _open_metrics(page_b)
        assert page_b.locator(TOTAL_ORDER_SUM_SELECTOR).input_value() == "collapsed"
        # A stale live tab must send its original principal on both methods.
        status = page_a.evaluate("""async path => (await fetch(path, {
            headers:{'Accept':'application/json','X-WebCore-User-Config-Key':'profile-A'}
        })).status""", DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH)
        assert status == 412
        page_a.select_option(TOTAL_ORDER_SUM_SELECTOR, "shown")
        _save_metrics(page_a)
        page_a.wait_for_timeout(700)
        assert "POST" in rejected and saved.get("profile-B") == before_b
        current["unavailable"] = True
        page_b.reload()
        _open_metrics(page_b)
        assert page_b.locator(TOTAL_ORDER_SUM_SELECTOR).input_value() == "collapsed"
        page_b.evaluate("key => localStorage.removeItem(key)", namespace + ":user:profile-B")
        page_b.reload()
        _open_metrics(page_b)
        assert page_b.locator(TOTAL_ORDER_SUM_SELECTOR).input_value() == "shown"
        assert page_b.evaluate("key => localStorage.getItem(key)", namespace) == a_cache
        assert page_b.evaluate("key => localStorage.getItem(key)", namespace + ":user:profile-A") is not None
    finally:
        context.close()


def _build_composition(runtime_dir: Path) -> dict[str, object]:
    bundle = json.loads(BUNDLE_FIXTURE.read_text(encoding="utf-8"))
    runtime = RegistryUploadDbBackedRuntime(runtime_dir=runtime_dir)
    accepted = runtime.ingest_bundle(bundle, activated_at="2026-04-21T12:00:00Z")
    if accepted.status != "accepted":
        raise AssertionError(f"fixture bundle must be accepted, got {accepted}")
    current_state = runtime.load_current_state()
    enabled = [item for item in current_state.config_v2 if item.enabled]
    first_group = enabled[0].group
    start_date = NOW.date() - timedelta(days=6)
    for offset in range(7):
        snapshot_date = (start_date + timedelta(days=offset)).isoformat()
        runtime.save_temporal_source_snapshot(
            source_key="sales_funnel_history",
            snapshot_date=snapshot_date,
            captured_at=f"{snapshot_date}T12:00:00Z",
            payload={
                "kind": "success",
                "date_from": snapshot_date,
                "date_to": snapshot_date,
                "count": 4,
                "items": [
                    {
                        "date": snapshot_date,
                        "nm_id": enabled[0].nm_id,
                        "metric": BUYOUT_PERCENT_METRIC_KEY,
                        "value": 0.5,
                    },
                    {
                        "date": snapshot_date,
                        "nm_id": enabled[0].nm_id,
                        "metric": "orderCount",
                        "value": 10,
                    },
                    {
                        "date": snapshot_date,
                        "nm_id": enabled[1].nm_id,
                        "metric": BUYOUT_PERCENT_METRIC_KEY,
                        "value": 0.9,
                    },
                    {
                        "date": snapshot_date,
                        "nm_id": enabled[1].nm_id,
                        "metric": "orderCount",
                        "value": 30,
                    },
                ],
            },
        )
        save_ready_fixture(runtime,
            current_state=current_state,
            refreshed_at=f"{snapshot_date}T12:05:00Z",
            plan=_with_proxy_v4_rows(
                _build_plan(
                    as_of_date=snapshot_date,
                    first_nm_id=enabled[0].nm_id,
                    second_nm_id=enabled[1].nm_id,
                    first_group=first_group,
                ),
                nm_ids=[enabled[0].nm_id, enabled[1].nm_id],
            ),
        )
    contract = SheetVitrinaV1WebVitrinaBlock(runtime=runtime, now_factory=lambda: NOW).build(
        page_route=DEFAULT_SHEET_WEB_VITRINA_UI_PATH,
        read_route=DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
    )
    view_model = build_web_vitrina_view_model(contract)
    adapter = build_web_vitrina_gravity_table_adapter(view_model)
    composition = build_web_vitrina_page_composition(
        contract=contract,
        view_model=view_model,
        adapter=adapter,
        page_route=DEFAULT_SHEET_WEB_VITRINA_UI_PATH,
        read_route=DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
        operator_route="/sheet-vitrina-v1/operator",
        available_snapshot_dates=runtime.list_sheet_vitrina_ready_snapshot_dates(descending=True),
        selected_as_of_date=None,
        selected_date_from=None,
        selected_date_to=None,
        activity_surface=_build_activity_surface_fixture(),
        metric_catalog=_active_incident_metric_catalog(),
    )
    _add_fixture_logical_metric_pair(
        composition,
        metric_key="ctr",
        label="CTR в воронке",
        section_id="section:Воронка",
        section_label="Воронка",
    )
    return composition


def _add_fixture_logical_metric_pair(
    composition: dict[str, object],
    *,
    metric_key: str,
    total_metric_key: str | None = None,
    label: str,
    section_id: str,
    section_label: str,
) -> None:
    table_surface = composition.get("table_surface") or {}
    rows = table_surface.get("rows") or []
    total_source = next(row for row in rows if row.get("row_kind") == "total")
    sku_source = next(row for row in rows if row.get("row_kind") == "sku")
    additions = []
    for source, row_kind in ((total_source, "total"), (sku_source, "sku")):
        current_metric_key = total_metric_key if row_kind == "total" and total_metric_key else metric_key
        row = deepcopy(source)
        scope_key = str((row.get("values") or {}).get("scope_key", {}).get("value") or row_kind)
        row["row_id"] = f"{scope_key}|{current_metric_key}"
        row["section_id"] = section_id
        row["search_text"] = f"{scope_key} {label} {section_label} {current_metric_key}"
        row["filter_tokens"] = deepcopy(row.get("filter_tokens") or {})
        row["filter_tokens"]["metric_key"] = [current_metric_key]
        row["filter_tokens"]["section"] = [section_label]
        row["filter_tokens"]["section_id"] = [section_id]
        row["values"] = deepcopy(row.get("values") or {})
        row["values"]["metric_key"].update(value=current_metric_key, display_text=current_metric_key)
        row["values"]["metric_label"].update(value=label, display_text=label)
        row["values"]["section"].update(value=section_label, display_text=section_label)
        additions.append(row)
    rows.extend(additions)
    table_surface["rows"] = rows
    table_surface["row_count"] = len(rows)
    controls = (composition.get("filter_surface") or {}).get("controls") or []
    metric_control = next(control for control in controls if control.get("control_id") == "metric")
    metric_control.setdefault("options", []).extend(
        [
            {
                "value": total_metric_key if scope == "total" and total_metric_key else metric_key,
                "label": label,
                "count": 1,
                "scope_group_id": scope,
                "scope_group_label": "Итого" if scope == "total" else "SKU",
                "section_id": section_id,
                "section_label": section_label,
            }
            for scope in ("total", "sku")
        ]
    )


def _remove_fixture_metric(composition: dict[str, object], metric_key: str) -> None:
    table_surface = composition.get("table_surface") or {}
    rows = [
        row
        for row in table_surface.get("rows") or []
        if str((row.get("values") or {}).get("metric_key", {}).get("value") or "") != metric_key
    ]
    table_surface["rows"] = rows
    table_surface["row_count"] = len(rows)
    controls = (composition.get("filter_surface") or {}).get("controls") or []
    metric_control = next(control for control in controls if control.get("control_id") == "metric")
    metric_control["options"] = [
        option for option in metric_control.get("options") or [] if option.get("value") != metric_key
    ]


def _with_proxy_v4_rows(plan, *, nm_ids: list[int]):
    sheets = []
    for sheet in plan.sheets:
        if sheet.sheet_name != "DATA_VITRINA":
            sheets.append(sheet)
            continue
        blanks = [""] * len(plan.date_columns)
        rows = [
            *sheet.rows,
            ["Proxy прибыль 4", f"TOTAL|{PROXY_V4_TOTAL_PROFIT_RUB_METRIC_KEY}", *blanks],
            ["Прокси маржинальность 4", f"TOTAL|{PROXY_V4_TOTAL_MARGIN_PCT_METRIC_KEY}", *blanks],
        ]
        for nm_id in nm_ids:
            rows.extend(
                [
                    ["SKU: Proxy прибыль 4", f"SKU:{nm_id}|{PROXY_V4_PROFIT_RUB_METRIC_KEY}", *blanks],
                    ["SKU: Прокси маржинальность 4", f"SKU:{nm_id}|{PROXY_V4_MARGIN_PCT_METRIC_KEY}", *blanks],
                ]
            )
        sheets.append(replace(sheet, rows=rows, row_count=len(rows)))
    return replace(plan, sheets=sheets)


class FixtureServer:
    def __init__(self, composition: dict[str, object]) -> None:
        self.composition = composition
        self.user_config: dict[str, object] = {
            "status": "missing",
            "revision": 0,
            "updated_at": "",
            "config": None,
        }
        self.save_count = 0
        self.request_count = 0
        self.transient_failures_remaining = 0
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.base_url = ""

    def reset_user_config(self) -> None:
        self.user_config = {
            "status": "missing",
            "revision": 0,
            "updated_at": "",
            "config": None,
        }
        self.save_count = 0
        self.request_count = 0
        self.transient_failures_remaining = 0

    def __enter__(self) -> "FixtureServer":
        port = _reserve_free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        server = self
        html = _render_sheet_vitrina_web_vitrina_ui(
            read_path=DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
            operator_path="/sheet-vitrina-v1/operator",
            refresh_path=DEFAULT_SHEET_REFRESH_PATH,
            job_path=DEFAULT_SHEET_JOB_PATH,
        )

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib_parse.urlparse(self.path)
                if parsed.path == DEFAULT_SHEET_WEB_VITRINA_UI_PATH:
                    _write(self, HTTPStatus.OK, "text/html; charset=utf-8", html)
                    return
                if parsed.path == DEFAULT_SHEET_WEB_VITRINA_READ_PATH:
                    query = urllib_parse.parse_qs(parsed.query)
                    payload = server.composition
                    if query.get("shell_format") == ["metadata_v2"]:
                        dates = server.composition["historical_access"]["options"]
                        available_dates = [item["value"] for item in dates]
                        payload = build_web_vitrina_page_shell_composition(
                            page_route=DEFAULT_SHEET_WEB_VITRINA_UI_PATH,
                            read_route=DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
                            operator_route="/sheet-vitrina-v1/operator",
                            available_snapshot_dates=available_dates,
                            default_as_of_date=max(available_dates),
                            selected_as_of_date=None, selected_date_from=None, selected_date_to=None,
                            default_date_from=min(available_dates), default_date_to=max(available_dates),
                            source_status_snapshot_as_of_date=max(available_dates),
                            metric_catalog=_active_incident_metric_catalog(),
                        )
                    _write(self, HTTPStatus.OK, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False))
                    return
                if parsed.path == DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH:
                    payload = {
                        "status": server.user_config.get("status"),
                        "config_key": "metric_presentation",
                        "schema_version": 2 if server.user_config.get("status") == "ok" else 0,
                        "revision": server.user_config.get("revision", 0),
                        "updated_at": server.user_config.get("updated_at", ""),
                        "config": server.user_config.get("config"),
                    }
                    _write(self, HTTPStatus.OK, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False))
                    return
                _write(self, HTTPStatus.NOT_FOUND, "application/json; charset=utf-8", json.dumps({"error": "not_found"}))

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib_parse.urlparse(self.path)
                if parsed.path != DEFAULT_SHEET_WEB_VITRINA_USER_CONFIG_PATH:
                    _write(self, HTTPStatus.NOT_FOUND, "application/json; charset=utf-8", json.dumps({"error": "not_found"}))
                    return
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                server.request_count += 1
                if server.transient_failures_remaining > 0:
                    server.transient_failures_remaining -= 1
                    _write(
                        self,
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        "application/json; charset=utf-8",
                        json.dumps({"error": "temporary_user_config_failure"}),
                    )
                    return
                base_revision = int(payload.get("base_revision") or 0)
                current_revision = int(server.user_config.get("revision") or 0)
                if base_revision != current_revision:
                    _write(
                        self,
                        HTTPStatus.CONFLICT,
                        "application/json; charset=utf-8",
                        json.dumps({"status": "conflict", "current": server.user_config}, ensure_ascii=False),
                    )
                    return
                server.save_count += 1
                server.user_config = {
                    "status": "ok",
                    "revision": current_revision + 1,
                    "updated_at": "2026-06-01T10:00:00Z",
                    "config": payload.get("config"),
                }
                _write(
                    self,
                    HTTPStatus.OK,
                    "application/json; charset=utf-8",
                    json.dumps(
                        {
                            "status": "ok",
                            "config_key": "metric_presentation",
                            "schema_version": 2,
                            "revision": server.user_config["revision"],
                            "updated_at": server.user_config["updated_at"],
                            "config": server.user_config["config"],
                        },
                        ensure_ascii=False,
                    ),
                )

            def log_message(self, *_args) -> None:
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self.thread:
            self.thread.join(timeout=2)


def _write(handler: BaseHTTPRequestHandler, status: HTTPStatus, content_type: str, body: str) -> None:
    raw = body.encode("utf-8")
    handler.send_response(status.value)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def _reserve_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


if __name__ == "__main__":
    main()
