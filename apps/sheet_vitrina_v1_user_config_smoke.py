"""Targeted smoke for server-side web-vitrina user presentation config."""

from __future__ import annotations

from pathlib import Path
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint  # noqa: E402


CONFIG_A = {
    "version": 2,
    "scopes": {
        "total": {
            "order": ["avg_ctr_current", "total_orderSum"],
            "display": {"total_orderSum": "collapsed"},
            "manual": True,
        },
        "sku": {
            "order": ["ctr_current", "views_current"],
            "display": {"views_current": "hidden"},
            "manual": True,
        },
    },
    "expanded_anchors": ["total::avg_ctr_current"],
}

CONFIG_V4 = {
    "version": 4,
    "presentation": {
        "order": [
            "pair::total_orderSum::orderSum",
            "sku::buyer_price_rub",
            "pair::total_orderSum::orderSum",
        ],
        "display": {
            "pair::total_orderSum::orderSum": "collapsed",
            "sku::buyer_price_rub": "hidden",
            "sku::invalid": "unsupported",
        },
        "manual": True,
    },
    "expanded_anchors": ["pair::total_orderSum::orderSum"],
    "sku_presets": [
        {
            "preset_id": "focus",
            "name": "Фокус",
            "metric_keys": ["orderSum", "buyer_price_rub"],
        }
    ],
    "sku_highlight_metric_keys": ["orderSum", "buyer_price_rub"],
    "sku_metric_selection": {
        "mode": "preset",
        "preset_id": "focus",
        "all": False,
        "metric_keys": [],
    },
    "migrations": {
        "incident_effective_shown_v1": True,
        "sku_presets_seeded_v1": True,
        "unified_presentation_v1": True,
    },
}


def main() -> None:
    with TemporaryDirectory(prefix="sheet-vitrina-user-config-") as tmp:
        entrypoint = RegistryUploadHttpEntrypoint(runtime_dir=Path(tmp))

        missing = entrypoint.handle_sheet_web_vitrina_user_config_request(user_key="operator-a")
        if missing["status"] != "missing" or missing["revision"] != 0:
            raise AssertionError(f"new account must start with missing/default config, got {missing}")

        saved = entrypoint.handle_sheet_web_vitrina_user_config_save_request(
            user_key="operator-a",
            payload={"base_revision": 0, "config": CONFIG_A},
        )
        if saved["status"] != "ok" or saved["revision"] != 1:
            raise AssertionError(f"first save must create revision 1, got {saved}")
        if saved["config"]["scopes"]["sku"]["display"] != {"views_current": "hidden"}:
            raise AssertionError(f"presentation display state was not preserved, got {saved}")

        loaded = entrypoint.handle_sheet_web_vitrina_user_config_request(user_key="operator-a")
        if loaded["config"] != saved["config"]:
            raise AssertionError(f"reload/new browser must read server config, got {loaded}")

        user_b = entrypoint.handle_sheet_web_vitrina_user_config_request(user_key="operator-b")
        if user_b["status"] != "missing":
            raise AssertionError(f"second account must not inherit operator-a config, got {user_b}")

        conflict = entrypoint.handle_sheet_web_vitrina_user_config_save_request(
            user_key="operator-a",
            payload={"base_revision": 0, "config": {"version": 2, "scopes": {}, "expanded_anchors": []}},
        )
        if conflict["status"] != "conflict" or conflict["current"]["revision"] != 1:
            raise AssertionError(f"stale browser revision must conflict, got {conflict}")

        latest = {
            "version": 2,
            "scopes": {"total": {"order": ["total_orderSum", "avg_ctr_current"], "display": {}, "manual": True}},
            "expanded_anchors": [],
        }
        second_save = entrypoint.handle_sheet_web_vitrina_user_config_save_request(
            user_key="operator-a",
            payload={"base_revision": 1, "config": latest},
        )
        if second_save["revision"] != 2 or second_save["config"]["scopes"]["total"]["order"][0] != "total_orderSum":
            raise AssertionError(f"latest rapid-change save must win with next revision, got {second_save}")

        sanitized = entrypoint.handle_sheet_web_vitrina_user_config_save_request(
            user_key="operator-b",
            payload={
                "base_revision": 0,
                "config": {
                    "version": 2,
                    "date_from": "2026-04-20",
                    "date_to": "2026-04-24",
                    "preset": "legacy",
                    "scopes": {
                        "sku": {
                            "order": ["ctr_current", "ctr_current", ""],
                            "display": {"ctr_current": "unsupported", "views_current": "shown", "orders_current": "hidden"},
                            "manual": "yes",
                            "date_from": "2026-04-20",
                            "date_to": "2026-04-24",
                        }
                    },
                    "expanded_anchors": ["sku::ctr_current", "sku::ctr_current"],
                    "sku_highlight_metric_keys": [
                        "ctr_current",
                        "ctr_current",
                        "",
                        "x" * 161,
                        "views_current",
                        "orders_current",
                        "add_to_cart_current",
                        "price_current",
                        "stock_current",
                        "seventh_metric",
                    ],
                },
            },
        )
        if sanitized["config"]["scopes"]["sku"]["order"] != ["ctr_current"]:
            raise AssertionError(f"duplicate/empty metric keys must be sanitized, got {sanitized}")
        if sanitized["config"]["scopes"]["sku"]["display"] != {
            "views_current": "shown",
            "orders_current": "hidden",
        }:
            raise AssertionError(
                f"explicit shown must be preserved and invalid status must be dropped, got {sanitized}"
            )
        if sanitized["config"]["expanded_anchors"] != ["sku::ctr_current"]:
            raise AssertionError(f"expanded anchors must be deduplicated, got {sanitized}")
        if sanitized["config"]["sku_highlight_metric_keys"] != [
            "ctr_current",
            "views_current",
            "orders_current",
            "add_to_cart_current",
            "price_current",
            "stock_current",
        ]:
            raise AssertionError(f"ordered SKU highlight keys must be bounded and sanitized, got {sanitized}")
        sanitized_raw = str(sanitized["config"])
        if "2026-04-20" in sanitized_raw or "2026-04-24" in sanitized_raw or "legacy" in sanitized_raw:
            raise AssertionError(f"legacy period fields must not survive server user-config sanitization, got {sanitized}")

        unified = entrypoint.handle_sheet_web_vitrina_user_config_save_request(
            user_key="operator-c",
            payload={"base_revision": 0, "config": CONFIG_V4},
        )
        unified_config = unified["config"]
        if (
            unified.get("schema_version") != 2
            or unified_config.get("version") != 4
            or unified_config.get("presentation", {}).get("order")
            != ["pair::total_orderSum::orderSum", "sku::buyer_price_rub"]
            or unified_config.get("presentation", {}).get("display")
            != {
                "pair::total_orderSum::orderSum": "collapsed",
                "sku::buyer_price_rub": "hidden",
            }
            or not unified_config.get("presentation", {}).get("manual")
            or not unified_config.get("migrations", {}).get("unified_presentation_v1")
            or unified_config.get("sku_presets") != CONFIG_V4["sku_presets"]
            or unified_config.get("sku_metric_selection", {}).get("preset_id") != "focus"
            or unified_config.get("sku_highlight_metric_keys")
            != ["orderSum", "buyer_price_rub"]
        ):
            raise AssertionError(f"v4 unified config must preserve related SKU preferences, got {unified}")

        def save_sections(revision, config):
            return entrypoint.handle_sheet_web_vitrina_user_config_save_request(
                user_key="sections", payload={"base_revision": revision, "config": config},
            )

        rows = {"group": ["total_orderCount", "off_page"], "sku": ["orderCount"]}
        first = save_sections(0, {
            **CONFIG_V4, "row_metric_allowlists": rows,
            "sku_metric_selection": {"mode": "manual", "all": False, "metric_keys": ["orderCount"]},
        })["config"]
        assert save_sections(1, {"sku_presets": []})["config"] == {**first, "sku_presets": []}
        assert save_sections(2, {"row_metric_allowlists": {}})["config"]["row_metric_allowlists"] == rows
        stale = save_sections(2, {"row_metric_allowlists": {"group": []}})
        assert stale["status"] == "conflict" and stale["current"]["config"]["row_metric_allowlists"] == rows
        assert save_sections(3, {"row_metric_allowlists": {"group": []}})["config"] == {
            **first, "sku_presets": [], "row_metric_allowlists": {"group": [], "sku": ["orderCount"]},
        }

        single_level = {"row_metric_allowlists": {"sku": []}}
        partial = entrypoint.handle_sheet_web_vitrina_user_config_save_request(
            user_key="first-partial", payload={"base_revision": 0, "config": single_level},
        )["config"]
        assert partial["version"] == 5 and partial["row_metric_allowlists"] == {"group": [], "sku": []}
        current = save_sections(4, {"version": 3, **single_level})["config"]
        assert current["version"] == first["version"] and current["presentation"] == first["presentation"]

    print(
        {
            "status": "ok",
            "checks": [
                "missing",
                "save",
                "reload",
                "multi_user",
                "conflict",
                "sanitize",
                "sku_highlight_sanitize",
                "legacy_period_drop",
                "unified_v4",
                "omitted_sections_explicit_clear_and_conflict",
            ],
        }
    )


if __name__ == "__main__":
    main()
