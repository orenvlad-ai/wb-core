"""Smoke-check WB supplies detail route normalized goods composition."""

from __future__ import annotations

from pathlib import Path
import json
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.adapters.wb_supplies import WbSuppliesListResult  # noqa: E402
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime  # noqa: E402
from packages.application.wb_supplies import WbSuppliesBlock  # noqa: E402
from packages.application.wb_goods_identity import CONFIRMATIONS, goods_hash, previous_confirmations, resolved_goods  # noqa: E402


class LazyGoodsSource:
    def __init__(self) -> None:
        self.detail_calls: list[str] = []
        self.goods_calls: list[str] = []
        self.package_calls: list[str] = []

    def fetch_warehouses(self):
        return [{"ID": 50045246, "name": "Склад Шушары"}, {"ID": 218210, "name": "Обухово"}]

    def list_supplies(self, *, limit=1000, offset=0, status_ids=None, dates=None):
        rows = [
            {
                "supplyID": 39265492,
                "preorderID": 51162081,
                "statusID": 5,
                "boxTypeID": 1,
                "supplyDate": "2026-05-15T00:00:00+03:00",
                "factDate": "2026-05-15T14:56:38+03:00",
                "updatedDate": "2026-05-17T16:22:08+03:00",
            }
        ]
        page = rows[offset : offset + limit]
        return WbSuppliesListResult(rows=page, raw_count=len(page), limit=limit, offset=offset, status_ids=list(status_ids or []), dates=list(dates or []))

    def fetch_supply_details(self, supply_id, *, is_preorder_id=False):
        self.detail_calls.append(str(supply_id))
        return {
            "statusID": 5,
            "boxTypeID": 1,
            "warehouseID": 50045246,
            "warehouseName": "Склад Шушары",
            "actualWarehouseID": 218210,
            "actualWarehouseName": "Обухово",
            "transitWarehouseID": 218210,
            "transitWarehouseName": "Обухово",
            "quantity": 7500,
            "acceptedQuantity": 7483,
            "unloadingQuantity": 0,
            "readyForSaleQuantity": 7483,
            "acceptanceCost": 0,
            "paidAcceptanceCoefficient": 0,
        }

    def fetch_supply_goods(self, supply_id, *, limit=1000, offset=0, is_preorder_id=False):
        self.goods_calls.append(str(supply_id))
        rows = [
            {
                "nmID": 111,
                "barcode": "460000000001",
                "vendorCode": "SKU-1",
                "techSize": "0",
                "color": "чёрный",
                "quantity": 2500,
                "acceptedQuantity": 2494,
                "unloadingQuantity": 0,
                "readyForSaleQuantity": 2494,
            },
            {
                "nmID": 222,
                "barcode": "460000000002",
                "vendorCode": "SKU-2",
                "techSize": "M",
                "color": "белый",
                "quantity": 5000,
                "acceptedQuantity": 4989,
                "unloadingQuantity": 0,
                "readyForSaleQuantity": 4989,
            },
        ]
        return rows[offset : offset + limit]

    def fetch_supply_package(self, supply_id):
        self.package_calls.append(str(supply_id))
        return [{"packageCode": "WB_1", "quantity": 2, "barcodes": [{"barcode": "460000000001", "quantity": 1}]}]


def check_redacted_identities():
    from packages.application.our_wb_costs import _cost_goods
    from packages.application.warehouse_stocks import _normalized_wb_record, _validated_wb_goods

    def record(goods, minute, supply="42"):
        return dict(supply_id=supply, wb_supply_id=supply, cache_key="supply:"+supply,
                    last_enriched_at=f"2026-06-01T10:{minute:02}:00Z", status_id=5,
                    raw_goods=goods, raw_goods_hash=goods_hash(goods))

    a = dict(nmID=101, barcode="0123", vendorCode="A", quantity=10, acceptedQuantity=6)
    b = dict(nmID=202, barcode="0456", vendorCode="B", quantity=5, acceptedQuantity=5)
    fresh = [{**b, "quantity": 7}, {**a, "nmID": 0, "quantity": 9, "acceptedQuantity": 0}]
    with TemporaryDirectory(prefix="wb-goods-identity-") as tmp:
        runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(tmp))

        def save(goods, minute):
            observation = record(goods, minute)
            runtime.save_wb_supply_rows(rows=[observation], warehouses=[], synced_at=observation["last_enriched_at"])
            return runtime.load_wb_supply_record("42")

        first = save([a, b], 1)
        assert CONFIRMATIONS not in first["normalized"]
        changed = save(fresh, 2)
        proof = changed["normalized"][CONFIRMATIONS]
        assert proof["lines"][0]["nmID"] == 101 and proof["lines"][0]["source_row_index"] == 0
        assert proof["lines"][0]["source_goods_hash"] == first["raw_goods_hash"]
        assert changed["raw_goods"] == fresh and changed["raw_goods_hash"] == goods_hash(fresh)
        projected = _validated_wb_goods(_normalized_wb_record(changed))
        assert [(x["nm_id"], x["quantity"], x["accepted_quantity"]) for x in projected] == [(202, 7, 5), (101, 9, 0)]
        cost_goods = _cost_goods({**changed, "raw_goods_json": json.dumps(fresh)})
        assert cost_goods[1]["nmID"] == 101 and cost_goods[1]["acceptedQuantity"] == 0
        assert save(fresh, 3)["normalized"][CONFIRMATIONS] == proof
        assert CONFIRMATIONS not in save([{**a, "nmID": 303}], 4)["normalized"]
        changed = save([{**a, "nmID": 0}], 5)
        assert _validated_wb_goods(_normalized_wb_record(changed))[0]["nm_id"] == 303
        try:
            save([a], 1)
        except ValueError as exc:
            assert "predates" in str(exc)
        else:
            raise AssertionError("stale positive response replaced the latest official observation")
        no_goods = {**record([], 1), "raw_goods": None, "raw_goods_hash": None}
        runtime.save_wb_supply_rows(rows=[no_goods], warehouses=[], synced_at=no_goods["last_enriched_at"])
        kept = runtime.load_wb_supply_record("42")
        assert kept["last_enriched_at"] == changed["last_enriched_at"]
        assert kept["normalized"][CONFIRMATIONS] == changed["normalized"][CONFIRMATIONS]
        assert not previous_confirmations(record(fresh, 4, supply="43"), fresh, first)
        assert not previous_confirmations(record(fresh, 0), fresh, first)
        assert not previous_confirmations(record(fresh, 5), fresh, {**first, "raw_goods_hash": "incorrect"})
        for malformed in ([{**a, "nmID": 0, "vendorCode": "C"}], [{**a, "nmID": 0}]*2, [{**a, "nmID": 0, "nmId": 77}]):
            try:
                resolved_goods(changed, malformed, strict=True)
            except ValueError as exc:
                assert "42" in str(exc) and "0123" in str(exc)
            else:
                raise AssertionError("ambiguous or changed identity accepted")
        repeated = save([{**a, "nmID": 0, "vendorCode": "C"}], 6)
        assert repeated["normalized"][CONFIRMATIONS]["lines"] == []
        save([b], 7)
        assert save(fresh, 8)["normalized"][CONFIRMATIONS]["lines"] == []
        duplicates = [a, {**a, "nmID": 302}]
        assert not previous_confirmations(record(fresh, 5), fresh, record(duplicates, 1))


def main() -> None:
    check_redacted_identities()
    with TemporaryDirectory(prefix="wb-supplies-goods-") as tmp:
        runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(tmp) / "runtime")
        source = LazyGoodsSource()
        block = WbSuppliesBlock(runtime=runtime, source=source, timestamp_factory=_timestamp_factory())
        block.sync_supplies({"limit": 1000, "enrich": "none"})
        if source.detail_calls or source.goods_calls:
            raise AssertionError("list-only sync must not fetch detail/goods")
        detail = block.get_supply("39265492")
        if source.detail_calls != ["39265492"] or source.goods_calls != ["39265492"]:
            raise AssertionError(f"detail route must lazy fetch one supply, got {source.detail_calls} {source.goods_calls}")
        supply = detail.get("supply", {})
        goods = detail.get("goods", [])
        summary = detail.get("goods_summary", {})
        if supply.get("warehouse_display") != "Склад Шушары → Обухово":
            raise AssertionError(f"detail must normalize route, got {supply}")
        if detail.get("composition_status") != "available" or len(goods) != 2:
            raise AssertionError(f"detail must expose normalized goods, got {detail}")
        if goods[0].get("nm_id") != 111 or goods[0].get("barcode") != "460000000001" or goods[0].get("vendor_code") != "SKU-1":
            raise AssertionError(f"goods schema mismatch: {goods[0]}")
        if summary.get("total_quantity") != 7500 or summary.get("total_accepted_quantity") != 7483:
            raise AssertionError(f"goods totals mismatch: {summary}")
        cached = block.get_supply("39265492")
        if source.detail_calls != ["39265492"] or source.goods_calls != ["39265492"]:
            raise AssertionError("second detail call must use cached composition")
        if cached.get("goods_summary", {}).get("goods_row_count") != 2:
            raise AssertionError(f"cached detail must preserve goods composition: {cached}")
        print("wb_supplies_goods_composition_smoke: OK")


def _timestamp_factory():
    counter = {"value": 0}

    def _next() -> str:
        counter["value"] += 1
        return f"2026-06-10T00:01:{counter['value']:02d}Z"

    return _next


if __name__ == "__main__":
    main()
