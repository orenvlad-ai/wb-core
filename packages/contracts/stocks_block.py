"""Контракты блока stocks."""

from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Union


# These identities are summary rows in the official current WB report.
# None is a physical warehouse or an incident/planning destination.
WB_AGGREGATE_WAREHOUSE_ID = -999999
WB_AGGREGATE_WAREHOUSE_NAME = "склад wb"
WB_RF_AGGREGATE_WAREHOUSE_NAME = "склад wb рф"
_WB_DISTRICTS = {
    -1000070: ("central", "Центральный"),
    -1000071: ("volga", "Приволжский"),
    -1000072: ("northwest", "Северо-Западный"),
    -1000073: ("south", "Южный"),
    -1000074: ("north_caucasus", "Северо-Кавказский"),
    -1000075: ("ural", "Уральский"),
    -1000076: ("siberia", "Сибирский"),
    -1000077: ("far_east", "Дальневосточный"),
}
WB_DISTRICT_NAMES = dict(_WB_DISTRICTS.values())


def is_wb_pfc(item: Mapping[str, Any]) -> bool:
    """Exact WB fulfilment-centre summary, with no geographic attribution."""
    return (type(item.get("warehouseId")) is int and item["warehouseId"] == -1000078
            and item.get("warehouseName") == "Склад ПФЦ" and item.get("regionName") == "Склад ПФЦ")


def wb_district_code(item: Mapping[str, Any]) -> str | None:
    """Accept only the observed, typed ID/name/region triples."""
    warehouse_id = item.get("warehouseId")
    if type(warehouse_id) is not int or item.get("warehouseName") != "Склад WB":
        return None
    district = _WB_DISTRICTS.get(warehouse_id)
    if district is None or district[1] != item.get("regionName"):
        return None
    return district[0]


def is_wb_aggregate(item: Mapping[str, Any]) -> bool:
    """Check current summary identities, retaining the legacy national labels."""
    warehouse_id = item.get("warehouseId")
    if type(warehouse_id) is not int or warehouse_id >= 0:
        return False
    if warehouse_id != WB_AGGREGATE_WAREHOUSE_ID:
        return wb_district_code(item) is not None or is_wb_pfc(item)
    warehouse_name = str(item.get("warehouseName") or "").strip().casefold()
    region_name = str(item.get("regionName") or "").strip().casefold()
    return (
        (warehouse_name == WB_AGGREGATE_WAREHOUSE_NAME
         and region_name in (WB_AGGREGATE_WAREHOUSE_NAME, "россия"))
        or (warehouse_name == WB_RF_AGGREGATE_WAREHOUSE_NAME
            and region_name == "россия")
    )


@dataclass(frozen=True)
class StocksRequest:
    """Минимальный входной контракт блока."""

    snapshot_type: str
    snapshot_date: str
    nm_ids: list[int]
    scenario: Literal["normal", "partial"] = "normal"


@dataclass(frozen=True)
class StocksItem:
    """Элемент snapshot-выдачи на уровне nmId."""

    nm_id: int
    stock_total: float
    stock_ru_central: float
    stock_ru_northwest: float
    stock_ru_volga: float
    stock_ru_ural: float
    stock_ru_south_caucasus: float
    stock_ru_far_siberia: float
    in_way_to_client: float = 0.0
    in_way_from_client: float = 0.0
    wb_contour_total: float = 0.0
    stock_ru_central_north: float = 0.0
    stock_ru_central_east: float = 0.0
    stock_ru_central_south: float = 0.0


@dataclass(frozen=True)
class StocksWarehouseRow:
    """Warehouse-granular evidence retained through planning aggregation."""

    nm_id: int
    warehouse_id: int | None
    warehouse_name: str
    region_name: str
    quantity: float
    planning_zone_key: str | None
    classification_status: str
    classification_source: str
    in_way_to_client: float = 0.0
    in_way_from_client: float = 0.0
    exclusion_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class StocksSuccess:
    """Успешный snapshot остатков."""

    kind: Literal["success"]
    snapshot_date: str
    count: int
    items: list[StocksItem]
    detail: str = ""
    warehouse_rows: list[StocksWarehouseRow] = field(default_factory=list)
    planning_reconciliation: dict[str, Any] = field(default_factory=dict)
    fetched_at: str = ""
    pagination_complete: bool = False
    raw_rows_digest: str = ""
    warehouse_granularity_complete: bool = True


@dataclass(frozen=True)
class StocksIncomplete:
    """Ответ для неполного coverage snapshot."""

    kind: Literal["incomplete"]
    snapshot_date: str
    requested_count: int
    covered_count: int
    missing_nm_ids: list[int]
    detail: str
    # Observations are not an admitted business snapshot. Only an explicit
    # display fallback may expose them; there is deliberately no `items` field.
    observed_items: list[StocksItem] = field(default_factory=list)
    observed_warehouse_rows: list[StocksWarehouseRow] = field(default_factory=list)
    warehouse_granularity_complete: bool = False
    fetched_at: str = ""
    pagination_complete: bool = False
    raw_rows_digest: str = ""


StocksResult = Union[StocksSuccess, StocksIncomplete]


@dataclass(frozen=True)
class StocksEnvelope:
    """Общий результат блока поверх success/incomplete."""

    result: StocksResult
