"""Local, opt-in dated compiler using the existing native evaluator.

No HTTP/timer wiring. A caller must pin native source inputs in a short window
read context and supply one frozen clock and an explicit history boundary.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
import hashlib
import json

from packages.application.sheet_vitrina_v1_web_vitrina import (
    SheetVitrinaV1WebVitrinaBlock, _build_period_snapshot,
    _load_default_visible_snapshot, default_business_as_of_date,
)
from packages.application.management_inventory_history import read_management_inventory_history
from packages.application.web_vitrina_compact_table import (
    CELL_FIELDS, CELL_DEFAULTS, compact_adapter_payload,
)
from packages.application.web_vitrina_gravity_table_adapter import build_web_vitrina_gravity_table_adapter
from packages.application.web_vitrina_view_model import build_web_vitrina_view_model
from packages.application.web_vitrina_window_read_context import active_window_read_context

CONTRACT = "web_vitrina_dated_cells_canonical_inventory_context_v1"


class DatedCompilerUnsupported(ValueError):
    pass


def assert_numeric_compatibility(canonical: dict, natural: dict, day: str) -> None:
    """Global catalog context must never silently replace an existing fact."""
    for row_id, cell in natural.items():
        if row_id not in canonical or canonical[row_id][:2] != cell[:2]:
            raise DatedCompilerUnsupported(
                f"dated_compiler_numeric_context_mismatch:{day}:{row_id}")


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def dates_between(start: str, end: str, *, limit: int = 366) -> list[str]:
    a, b = date.fromisoformat(start), date.fromisoformat(end)
    count = (b - a).days + 1
    if not 1 <= count <= limit:
        raise ValueError("history date limit exceeded")
    return [(a + timedelta(days=i)).isoformat() for i in range(count)]


def unpack_table(table: dict) -> tuple[dict, dict[str, dict[str, list]]]:
    """Split immutable structural catalog from all sixteen dated fields."""
    columns = table["columns"]
    static_columns = [c for c in columns if not c["id"].startswith("date:")]
    rows, dated = {}, {}
    for row in table["rows"]:
        structural = {k: v for k, v in row.items() if k not in {"values", "search_text", "source_provenance_by_date"}}
        structural["values"] = {}
        dated[row["row_id"]] = {}
        for packed in row["values"]:
            field = columns[packed[0]]["id"]
            cell = packed[1:] + list(CELL_DEFAULTS[len(packed)-1:])
            if len(cell) != len(CELL_FIELDS):
                raise ValueError("invalid dated cell width")
            if field.startswith("date:"):
                dated[row["row_id"]][field[5:]] = cell
            elif field != "row_order":
                structural["values"][field] = cell
        rows[row["row_id"]] = structural
    date_column = next(c for c in columns if c["id"].startswith("date:"))
    # Cache structure, not the chosen catalog day's ID/header/filter/sort keys.
    prototype_day = date_column["id"][5:]
    date_column = json.loads(json.dumps(date_column, ensure_ascii=False).replace(prototype_day, "{date}"))
    # Presentation assets are produced by the compiler, never by a GET evaluator.
    presentation = {k: table[k] for k in ("adapter_name", "adapter_version", "formatters", "renderers",
        "use_table_options", "table_props", "state_model") if k in table}
    order_cell = next(v for v in table["rows"][0]["values"] if columns[v[0]]["id"] == "row_order")
    return {"contract": CONTRACT, "columns": static_columns, "rows": rows,
            "date_column_template": date_column, "presentation": presentation,
            "row_order_cell_template": order_cell[1:] + list(CELL_DEFAULTS[len(order_cell)-1:])}, dated


@dataclass
class NativeDatedCompiler:
    runtime: Any
    now: datetime
    date_from: str
    date_to: str
    existing_catalog: dict | None = None
    dependency_epoch: str = ""
    prepared_context: dict | None = None
    prepared_availability: dict | None = None
    lifecycle_quality_resolver: Any = None
    group_blocks: bool = False
    source_scope_reader: Any = None

    def __post_init__(self) -> None:
        if self.now.tzinfo is None or active_window_read_context() is None:
            raise ValueError("dated compiler requires a pinned read context and timezone-aware clock")
        self.dates = dates_between(self.date_from, self.date_to)
        if self.prepared_context is not None:
            if set(self.prepared_availability or {}) != set(self.dates):
                raise ValueError("prepared context availability differs from declared history")
            self.context = self.prepared_context
            self.availability = self.prepared_availability
            self._initialize_catalog()
            return
        default = _load_default_visible_snapshot(runtime=self.runtime,
            default_as_of_date=default_business_as_of_date(self.now))
        plan, bindings = _build_period_snapshot(runtime=self.runtime,
            date_from=self.date_from, date_to=self.date_to, default_visible_snapshot=default)
        history = read_management_inventory_history(self.runtime.db_path,
            runtime_dir=self.runtime.runtime_dir, plan=plan, current_date="",
            lifecycle_quality_resolver=self.lifecycle_quality_resolver)
        identities = {}
        for day in reversed(sorted(history.get("dates", {}))):
            for scope_key, scope in history["dates"][day].get("scopes", {}).items():
                identity = scope.get("wb", {}).get("provenance", {}).get("identity", {})
                if identity and scope_key not in identities:
                    identities[scope_key] = identity
        self.context = {
            "template_rows": [list(row[:2]) for row in plan.sheets[0].rows],
            "facilities": list(history.get("facilities") or []),
            "history_scope_identities": identities,
            "inventory_catalog_present": bool(history.get("dates")),
            "history_scope_keys": sorted({key for dated in history.get("dates", {}).values()
                for key, scope in dated.get("scopes", {}).items()
                if scope.get("typed_quantity") or scope.get("diagnostic")}),
            "legacy_wb_present": any(
                str(row[1]).endswith(("|stock_total", "|total_stock_total"))
                and any(v not in (None, "") for v in row[2:]) for row in plan.sheets[0].rows),
        }
        from dataclasses import asdict
        state = self.runtime.load_current_state()
        self.context["static_config"] = {
            "config": [asdict(item) for item in state.config_v2],
            "metrics": [asdict(item) for item in state.metrics_v2],
            "dependency_epoch": self.dependency_epoch,
        }
        self.context_epoch = digest(self.context)
        self.availability = {b.requested_date: not b.missing for b in bindings}
        self._initialize_catalog()

    def _initialize_catalog(self) -> None:
        if self.group_blocks:
            self.context = {**self.context, "group_blocks": True}
        self.context_epoch = digest(self.context)
        self.block = SheetVitrinaV1WebVitrinaBlock(runtime=self.runtime,
            now_factory=lambda: self.now, dated_cell_context=self.context,
            lifecycle_quality_resolver=self.lifecycle_quality_resolver, group_blocks=self.group_blocks)
        self.natural_block = SheetVitrinaV1WebVitrinaBlock(runtime=self.runtime,
            now_factory=lambda: self.now,
            lifecycle_quality_resolver=self.lifecycle_quality_resolver, group_blocks=self.group_blocks)
        self.cached_tables = {}
        if self.existing_catalog and self.existing_catalog["context_epoch"] == self.context_epoch:
            self.catalog = self.existing_catalog
        else:
            # Canonical raw row/facility union materializes the catalog in ONE day.
            first = next(day for day in reversed(self.dates) if self.availability[day])
            table = self._table(self.block, first, first)
            self.cached_tables[first] = table
            self.catalog, _ = unpack_table(table)
            from packages.application.sheet_vitrina_v1_card_rating import include_card_rating_catalog_presentation
            self.catalog = include_card_rating_catalog_presentation(self.catalog)
            self.catalog["order"] = [row["row_id"] for row in table["rows"]]
            self.catalog["context_epoch"] = self.context_epoch
            if self.group_blocks:
                self.catalog["reporting_groups"] = self.block.reporting_groups
                self.catalog["group_identity_contract"] = "current_nomenclature_group_key_v1"

    @staticmethod
    def _table(block, start: str, end: str, *, members: set[str] | None = None,
               verification=False) -> dict:
        contract = block.build(page_route="/sheet-vitrina-v1/vitrina",
            read_route="/v1/sheet-vitrina-v1/web-vitrina", date_from=start, date_to=end,
            **({"_verification_rows": True} if verification else {}))
        if members is not None:
            from dataclasses import replace
            contract = replace(contract, rows=[row for row in contract.rows if row.row_id in members])
        model = build_web_vitrina_view_model(contract)
        if block.group_blocks:
            from dataclasses import replace
            labels = {"group:" + g["group_key"]: g["label"] for g in block.reporting_groups}
            model = replace(model, rows=[replace(row, cells=[replace(cell, value=labels[row.group_id],
                display_text=labels[row.group_id]) if cell.column_id == "group" and row.group_id in labels else cell
                for cell in row.cells]) for row in model.rows],
                groups=[replace(g, label=labels.get(g.group_id, g.label)) for g in model.groups])
        table = compact_adapter_payload(build_web_vitrina_gravity_table_adapter(model))
        table["fulfillment"] = contract.meta.warehouse_business_projection.get("fulfillment", {})
        for field in ("dated_group_ids", "hidden_row_ids"):
            if field in contract.meta.warehouse_business_projection:
                table[field] = contract.meta.warehouse_business_projection[field]
        # Source-owned, dated evidence stays outside the fixed 16-field cell
        # encoding. Legacy objects with no evidence retain their exact hash.
        provenance = {row.row_id: {day: details["source_provenance"]
            for day, details in row.presentation_by_date.items()
            if isinstance(details.get("source_provenance"), dict)} for row in contract.rows}
        provenance = {row_id: dated for row_id, dated in provenance.items() if dated}
        if provenance:
            table["source_metric_provenance"] = provenance
        # A day with pinned rules already has exact-date counters from the
        # shared row builder. The legacy all-members overlay must not replace them.
        ruled = {day for row in contract.rows
                 for day, details in row.presentation_by_date.items() if details.get("metric_day_rule")}
        if ruled:
            table["metric_rule_dates"] = sorted(ruled)
        return table

    def compile(self, day: str) -> dict:
        if active_window_read_context() is None or day not in self.availability:
            raise ValueError("compile outside pinned declared history")
        table = self.cached_tables.pop(day, None)
        if table is None:
            table = self._table(self.block, day, day)
        _, cells = unpack_table(table)
        try:
            natural = self._table(self.natural_block, day, day)
            membership = [row["row_id"] for row in natural["rows"]]
            _, natural_cells = unpack_table(natural)
            assert_numeric_compatibility(
                {rid: by_date[day] for rid, by_date in cells.items()},
                {rid: by_date[day] for rid, by_date in natural_cells.items()}, day)
        except ValueError as exc:
            if "no materialized row template" not in str(exc):
                raise
            membership = []
        dated_cells = {row_id: by_date[day] for row_id, by_date in cells.items()}
        source_quality = None
        if self.source_scope_reader is not None and day not in table.get("metric_rule_dates", ()):
            from packages.application.web_vitrina_dated_source_quality import verified_source_quality
            dated_cells, source_quality = verified_source_quality(
                self.runtime, day, dated_cells, self.source_scope_reader(day))
        provenance = {row_id: dated[day] for row_id, dated in table.get("source_metric_provenance", {}).items()
                      if row_id in dated_cells and day in dated}
        # Keep completeness independent of display settings. Suppressed
        # rows are only part of the signed day object, never the page catalog.
        hidden = {}
        from packages.application.sku_catalog import catalog_read_mode
        if (self.group_blocks and self.availability[day] and catalog_read_mode() == "unified"
                and day == default_business_as_of_date(self.now)):
            from packages.application.day_publication_readback import read_visible
            visible = set(membership)
            hidden = read_visible(self.runtime, day, self.now, hidden_only=True)
            if hidden.keys() & visible:
                raise ValueError("conflicting hidden membership")
        return {"contract": CONTRACT, "date": day,
            **({"verification_rows": hidden} if hidden else {}),
            **({"dated_group_ids": table["dated_group_ids"]} if table.get("dated_group_ids") else {}),
            "context_epoch": self.context_epoch,
            "accepted_ready_available": self.availability[day],
            **({"fulfillment": table["fulfillment"][day]} if day in table.get("fulfillment", {}) else {}),
            "members": membership,
            **({'source_metric_quality': source_quality} if source_quality is not None else {}),
            **({'source_metric_provenance': provenance} if provenance else {}),
            "cells": dated_cells}
