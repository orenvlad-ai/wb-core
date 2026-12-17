"""Central active-vitrina filter for superseded metric definitions."""

from __future__ import annotations

from dataclasses import replace
from itertools import groupby
import re
from typing import Any, Iterable, Mapping

from packages.application.ready_publication import canonical, digest
from packages.application.sheet_vitrina_v1_onec_stocks import (
    ONEC_STOCKS_ARCHIVED_METRIC_KEYS,
    ONEC_STOCKS_SOURCE_KEY,
)
from packages.application.sheet_vitrina_v1_incident_stocks import (
    INCIDENT_STOCK_METRIC_KEYS,
)
from packages.application.sheet_vitrina_v1_inventory_planning import (
    INVENTORY_PLANNING_LEGACY_METRIC_KEYS,
)
from packages.application.sheet_vitrina_v1_our_wb_costs import OUR_WB_ARCHIVED_METRIC_KEYS
from packages.application.sheet_vitrina_v1_own_product_capital import (
    OWN_PRODUCT_CAPITAL_ARCHIVED_METRIC_KEYS,
)
from packages.application.sheet_vitrina_v1_weighted_seller_price import (
    LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY,
)
from packages.contracts.registry_upload_bundle_v1 import MetricV2Item
from packages.contracts.sheet_vitrina_v1 import SheetVitrinaV1Envelope


LEGACY_COST_PROXY_1_ARCHIVED_METRIC_KEYS = (
    "cost_price_rub",
    "avg_cost_price_rub",
    "profit_proxy_rub",
    "proxy_profit_rub",
    "total_proxy_profit_rub",
    "proxy_margin_pct",
    "proxy_margin_pct_total",
)


# The warehouse planning fields remain available to independent logistics
# consumers. They no longer define public metrics, even on older registries.
REGIONAL_STOCK_KEYS = frozenset({
    "stock_ru_central", "stock_ru_northwest", "stock_ru_volga",
    "stock_ru_south_caucasus", "stock_ru_ural", "stock_ru_far_siberia",
})
RETIRED_REGIONAL_METRIC_KEYS = frozenset({
    *REGIONAL_STOCK_KEYS, *("total_" + key for key in REGIONAL_STOCK_KEYS),
    "localizationPercent", "avg_localizationPercent", "localization_percent",
})


RETIRED_DAY_METRIC_KEYS = frozenset({
    "proxy_profit_3_rub", "total_proxy_profit_3_rub", "proxy_margin_3_pct", "proxy_margin_3_pct_total",
    "feedbackRating",
})


ARCHIVED_PUBLIC_METRIC_KEYS = frozenset(
    (
        "buyer_price_rub", "spp_proxy", "avg_spp_proxy",
        *RETIRED_DAY_METRIC_KEYS,
        *RETIRED_REGIONAL_METRIC_KEYS,
        *ONEC_STOCKS_ARCHIVED_METRIC_KEYS,
        *OUR_WB_ARCHIVED_METRIC_KEYS,
        *OWN_PRODUCT_CAPITAL_ARCHIVED_METRIC_KEYS,
        *INCIDENT_STOCK_METRIC_KEYS,
        *INVENTORY_PLANNING_LEGACY_METRIC_KEYS,
        *LEGACY_COST_PROXY_1_ARCHIVED_METRIC_KEYS,
        LEGACY_AVG_SELLER_PRICE_DISCOUNTED_METRIC_KEY,
    )
)
ARCHIVED_ONLY_SOURCE_KEYS = frozenset({ONEC_STOCKS_SOURCE_KEY, "cost_price", "spp_proxy"})


def filter_archived_public_metrics(metrics: Iterable[MetricV2Item]) -> list[MetricV2Item]:
    """Hide superseded rows without deleting their source/evaluator contracts."""

    return [item for item in metrics if item.metric_key not in ARCHIVED_PUBLIC_METRIC_KEYS]


def previous_header_slots(metric_keys: Iterable[str]) -> list[int]:
    """Positions of omitted metric blocks for the one-way history proof.

    Empty on a layout that never contained them. No IDs, labels or values
    from the omitted blocks are included in the published plan.
    """
    return [i for i, key in enumerate(metric_keys) if key in RETIRED_REGIONAL_METRIC_KEYS]


def previous_header_hash(block):
    """Fingerprint the ordered labels and identities only, never dated values."""
    return digest(canonical([row[:2] for row in block]))


def without_retired_regional_rows(plan: SheetVitrinaV1Envelope) -> SheetVitrinaV1Envelope:
    """Project an old Ready into a public response or a new partial publication."""
    def retained(identity):
        return str(identity).rsplit("|", 1)[-1] not in RETIRED_REGIONAL_METRIC_KEYS

    metadata = dict(plan.metadata or {})
    sheets = []
    for sheet in plan.sheets:
        if sheet.sheet_name == "DATA_VITRINA":
            rows = [row for row in sheet.rows if len(row) < 2 or retained(row[1])]
            if len(rows) != len(sheet.rows):
                # A pre-transition capital refresh could carry a different
                # bundle's layout. Preserve evidence of exactly those blocks.
                # A marked Ready with old rows is contradictory, never evidence.
                marked = "previous_header_slots_v1" in metadata or "previous_header_hashes_v1" in metadata
                blocks = groupby(sheet.rows, key=lambda row: str(row[1]).rsplit("|", 1)[-1]
                                 if len(row) >= 2 else "")
                omitted = [(i, previous_header_hash(block)) for i, (key, block) in enumerate(blocks)
                           if key in RETIRED_REGIONAL_METRIC_KEYS]
                metadata["previous_header_slots_v1"] = [i for i, _ in omitted]
                metadata["previous_header_hashes_v1"] = [] if marked else [h for _, h in omitted]
                rect = re.sub(r"(?<=[A-Z])[0-9]+$", str(len(rows) + 1), sheet.write_rect)
                sheet = replace(sheet, rows=rows, row_count=len(rows), write_rect=rect)
        sheets.append(sheet)
    for key in ("server_cell_presentation", "row_last_updated_at_by_row_id"):
        if isinstance(metadata.get(key), Mapping):
            metadata[key] = {k: v for k, v in metadata[key].items() if retained(k)}
    preservation = metadata.get("last_full_refresh_preservation")
    if isinstance(preservation, Mapping):
        ids = preservation.get("preserved_row_ids", [])
        remaining = [identity for identity in ids if retained(identity)]
        if len(remaining) != len(ids):
            # Legacy receipts count cells across dates, without counts per row.
            # Keep the exact remaining identities without inventing a cell count.
            summary = dict(preservation, preserved_row_ids=remaining, preserved_row_count=len(remaining))
            summary.pop("preserved_cell_count", None)
            metadata["last_full_refresh_preservation"] = summary
    partial = metadata.get("last_partial_group_refresh")
    if isinstance(partial, Mapping):
        partial = dict(partial)
        if "metric_keys" in partial:
            partial["metric_keys"] = [key for key in partial["metric_keys"] if retained(key)]
        if "updated_cells" in partial:
            partial["updated_cells"] = [cell for cell in partial["updated_cells"]
                                        if retained(cell.get("row_id")) and retained(cell.get("metric_key"))]
        metadata["last_partial_group_refresh"] = partial
    return replace(plan, sheets=sheets, metadata=metadata)


def active_refresh_summary(refresh_status: Any) -> dict[str, Any]:
    """Reduce public refresh state over sources that still own active metrics."""

    all_outcomes = [
        dict(item)
        for item in (getattr(refresh_status, "source_outcomes", []) or [])
        if isinstance(item, Mapping)
    ]
    if not all_outcomes:
        return {
            "status": str(getattr(refresh_status, "semantic_status", "") or "warning"),
            "label": str(getattr(refresh_status, "semantic_label", "") or "Нужно проверить"),
            "tone": str(getattr(refresh_status, "semantic_tone", "") or "warning"),
            "reason": str(getattr(refresh_status, "semantic_reason", "") or ""),
            "counts": {"success": 0, "warning": 0, "error": 0},
            "outcomes": [],
        }
    active = [
        item
        for item in all_outcomes
        if str(item.get("source_key") or "") not in ARCHIVED_ONLY_SOURCE_KEYS
    ]
    counts = {"success": 0, "warning": 0, "error": 0}
    for item in active:
        status = str(item.get("status") or "warning")
        counts[status if status in counts else "warning"] += 1
    if counts["error"]:
        status = "error"
        reason = (
            f"Ошибки по {counts['error']} из {len(active)} активных источников; "
            f"ещё {counts['warning']} требуют внимания."
        )
    elif counts["warning"]:
        status = "warning"
        reason = f"Внимания требуют {counts['warning']} из {len(active)} активных источников."
    elif active:
        status = "success"
        reason = f"Все {len(active)} активных источников подтверждены без warning/error."
    else:
        status = "warning"
        reason = "Активные источники в сохранённом статусе не найдены."
    label = "Успешно" if status == "success" else ("Ошибка" if status == "error" else "Внимание")
    return {
        "status": status,
        "label": label,
        "tone": status,
        "reason": reason,
        "counts": counts,
        "outcomes": active,
    }
