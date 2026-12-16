"""Smoke coverage for structural zero semantics in 1C stock buckets."""

from __future__ import annotations

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.application.onec_stocks_block import normalize_onec_stocks_payload
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.sheet_vitrina_v1_onec_stocks import (
    DEFAULT_ONEC_STAGE_MAPPING,
    build_onec_stocks_lookup,
    onec_stage_metric_key,
)
from packages.contracts.sheet_vitrina_v1 import SheetVitrinaV1Envelope

SKU_A = 920001
SKU_B = 920002
TARGET_DATE = "2026-05-19"


def main() -> None:
    # Only complete archived coverage can prove an empty bucket. No current
    # collection uses this projection or manufactures a row for a missing SKU.
    assert build_onec_stocks_lookup(None, expected_nm_ids=[SKU_A]) == {}
    for stage in ("FF_STOCK", "CHINA_TO_FF"):
        for unknown in (False, True):
            payload = normalize_onec_stocks_payload(
                _payload(snapshot_date=TARGET_DATE, missing_stage=stage, include_unknown_stage=unknown),
                stage_mapping=DEFAULT_ONEC_STAGE_MAPPING,
            ).result
            for partial in (False, True):
                requested = [SKU_A, SKU_B] + ([999999] if partial else [])
                lookup = build_onec_stocks_lookup(payload, expected_nm_ids=requested)
                assert set(lookup) == {SKU_A, SKU_B}
                for field in ("qty", "unit_cost_rub", "cost_total_rub"):
                    key = onec_stage_metric_key(stage, field)
                    for row in lookup.values():
                        if unknown or partial:
                            assert key not in row
                        else:
                            assert row[key] == 0.0


class _RuntimeContext:
    def __init__(self) -> None:
        self._tmp = TemporaryDirectory(prefix="sheet-vitrina-onec-zero-stock-")
        self.runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(self._tmp.name))

    def __enter__(self) -> RegistryUploadDbBackedRuntime:
        accepted = self.runtime.ingest_bundle(_build_bundle(), activated_at="2026-05-19T08:00:00Z")
        if accepted.status != "accepted":
            raise AssertionError(f"zero-stock bundle must be accepted, got {accepted}")
        return self.runtime

    def __exit__(self, *_exc: object) -> None:
        self._tmp.cleanup()


def _runtime() -> _RuntimeContext:
    return _RuntimeContext()


def _payload(
    *,
    snapshot_date: str,
    account_id: str = "000000001",
    missing_stage: str | None = None,
    include_unknown_stage: bool = False,
) -> dict[str, object]:
    return {
        "meta": {
            "version": "1.0",
            "marketplace": "WB",
            "account_id": account_id,
            "date": snapshot_date,
            "generated_at": f"{snapshot_date}T07:55:00",
            "currency": "RUB",
        },
        "items": [
            _item(SKU_A, missing_stage=missing_stage, include_unknown_stage=include_unknown_stage),
            _item(SKU_B, missing_stage=missing_stage, include_unknown_stage=include_unknown_stage),
        ],
    }


def _item(nm_id: int, *, missing_stage: str | None, include_unknown_stage: bool) -> dict[str, object]:
    stages: dict[str, dict[str, float]] = {
        "CHINA_TO_FF": {"qty": 2.0, "unit_cost_rub": 60.0, "cost_total_rub": 120.0},
        "FF_STOCK": {"qty": 5.0, "unit_cost_rub": 130.0, "cost_total_rub": 650.0},
        "FF_TO_WB": {"qty": 1.0, "unit_cost_rub": 120.0, "cost_total_rub": 120.0},
        "WB_STOCK": {"qty": 3.0, "unit_cost_rub": 150.0, "cost_total_rub": 450.0},
    }
    if nm_id == SKU_B:
        stages["CHINA_TO_FF"] = {"qty": 3.0, "unit_cost_rub": 60.0, "cost_total_rub": 180.0}
        stages["FF_STOCK"] = {"qty": 7.0, "unit_cost_rub": 120.0, "cost_total_rub": 840.0}
        stages["FF_TO_WB"] = {"qty": 2.0, "unit_cost_rub": 120.0, "cost_total_rub": 240.0}
        stages["WB_STOCK"] = {"qty": 3.0, "unit_cost_rub": 150.0, "cost_total_rub": 450.0}
    if missing_stage:
        stages.pop(missing_stage, None)
    if include_unknown_stage:
        stages["NEW_UNKNOWN_STAGE"] = {"qty": 1.0, "unit_cost_rub": 10.0, "cost_total_rub": 10.0}
    return {
        "nmId": str(nm_id),
        "product_1c_id": str(nm_id),
        "vendor_code": str(nm_id),
        "name": str(nm_id),
        "stages": stages,
    }


def _build_bundle() -> dict[str, object]:
    return {
        "bundle_version": "sheet_vitrina_onec_zero_stock_empty_bucket_smoke",
        "uploaded_at": "2026-05-19T08:00:00Z",
        "config_v2": [
            {"nm_id": SKU_A, "enabled": True, "display_name": "Zero SKU A", "group": "Zero", "display_order": 1},
            {"nm_id": SKU_B, "enabled": True, "display_name": "Zero SKU B", "group": "Zero", "display_order": 2},
        ],
        "metrics_v2": [
            {
                "metric_key": "total_orderSum",
                "enabled": True,
                "scope": "TOTAL",
                "label_ru": "Сумма заказов всего",
                "calc_type": "metric",
                "calc_ref": "orderSum",
                "show_in_data": True,
                "format": "rub",
                "display_order": 40,
                "section": "Воронка",
            },
        ],
        "formulas_v2": [],
    }


def _data_rows(plan: SheetVitrinaV1Envelope) -> dict[str, list[Any]]:
    return {str(row[1]): list(row) for row in _sheet_rows(plan, "DATA_VITRINA")}


def _sheet_rows(plan: SheetVitrinaV1Envelope, sheet_name: str) -> list[list[Any]]:
    for sheet in plan.sheets:
        if sheet.sheet_name == sheet_name:
            return [list(row) for row in sheet.rows]
    raise AssertionError(f"plan missing sheet {sheet_name}")


if __name__ == "__main__":
    main()
