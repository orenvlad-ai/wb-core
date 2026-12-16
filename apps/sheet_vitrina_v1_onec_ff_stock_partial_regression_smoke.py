"""Historical operand selection after replacement, rotation and warehouse cutover."""
from __future__ import annotations

from contextlib import nullcontext
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from zipfile import ZipFile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps.canonical_cost_engine_smoke import _insert_snapshot
from apps.sheet_vitrina_v1_onec_zero_stock_empty_bucket_smoke import (
    SKU_A, SKU_B, _payload, _runtime,
)
from packages.application.canonical_cost_engine import CanonicalCostEngine, ONEC_FF_UNIT_COST_METRIC as PRICE
from packages.application.onec_archive import ensure_archive, historical_prices, original_plans
from packages.application.onec_stocks_block import normalize_onec_stocks_payload
from packages.application.registry_upload_db_backed_runtime import _serialize_temporal_source_payload
from packages.application.sheet_vitrina_v1_onec_stocks import DEFAULT_ONEC_STAGE_MAPPING
from packages.application.factory_order_supply import FactoryOrderSupplyBlock
from packages.application.ready_publication import capture_expected, replace_ready

DAY = "2026-05-16"
ROLE = "accepted_closed_day_snapshot"
TABLE = "sheet_vitrina_v1_ready_snapshots"


class HistoricalTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE registry_upload_versions(bundle_version PRIMARY KEY, uploaded_at, activated_at);
            CREATE TABLE registry_upload_current_state(slot, bundle_version);
            CREATE TABLE registry_upload_config_v2(bundle_version, nm_id, enabled, display_name, display_order);
            CREATE TABLE sheet_vitrina_v1_ready_snapshots(
                bundle_version REFERENCES registry_upload_versions ON DELETE CASCADE,
                activated_at, as_of_date, snapshot_id, plan_version, refreshed_at, plan_json,
                PRIMARY KEY (bundle_version, as_of_date));
            CREATE TABLE temporal_source_slot_snapshots(source_key, snapshot_date, snapshot_role, payload_json, captured_at);
        """)

    def prices(self):
        return list(historical_prices(self.db, first="", last=DAY, metric=PRICE))

    def test_bundle_order_is_preserved_even_for_an_empty_winner(self):
        _insert_snapshot(self.db, DAY, {SKU_A: {PRICE: 5}})
        _insert_snapshot(self.db, "2026-05-17", {SKU_A: {PRICE: 900}})
        self.db.execute("INSERT INTO registry_upload_versions VALUES ('winner', '', '')")
        plan = json.loads(self.db.execute(f"SELECT plan_json FROM {TABLE} WHERE as_of_date=?", (DAY,)).fetchone()[0])
        plan["sheets"][0]["rows"][0][1] = f"SKU:{SKU_A}|stock_total"
        self.db.execute(f"INSERT INTO {TABLE} VALUES ('winner','2026-06',?,'w','v','',?)", (DAY, json.dumps(plan)))
        expected = [(DAY, "winner", {})]
        self.assertEqual(self.prices(), expected)
        ensure_archive(self.db)
        originals = list(original_plans(self.db, "", DAY))
        self.db.commit()
        self.db.execute(f"UPDATE {TABLE} SET plan_json='{{}}'")
        self.db.rollback()
        self.assertEqual(list(original_plans(self.db, "", DAY)), originals)
        self.db.execute("DELETE FROM registry_upload_versions WHERE bundle_version='winner'")
        self.db.execute(f"UPDATE {TABLE} SET plan_json='{{}}', activated_at='2099'")
        self.db.execute("INSERT INTO registry_upload_versions VALUES ('future', '', '')")
        self.db.execute(f"INSERT INTO {TABLE} VALUES ('future','2099',?,'f','v','','{{}}')", (DAY,))
        self.db.commit()
        ensure_archive(self.db)
        self.assertEqual(self.prices(), expected)
        self.assertEqual(list(original_plans(self.db, "", DAY))[1], originals[1])

    def prepare(self, *, role=ROLE, date=DAY, values=None, cutover=True, mismatch=False):
        _insert_snapshot(self.db, DAY, values or {SKU_A: {"stock_total": 5}, SKU_B: {"stock_total": 7}})
        plan = json.loads(self.db.execute(f"SELECT plan_json FROM {TABLE}").fetchone()[0])
        if cutover:
            plan["metadata"]["functional_economics_backfill"] = {
                "cutover_id": "warehouse_functional_cutover_v1", "archived_metric_keys": [PRICE],
            }
        plan["sheets"][1].update(
            header=["source_key", "kind", "snapshot_date", "missing_nm_ids", "note"],
            row_count=1, column_count=5, write_rect="A1:E2", clear_range="A:E",
            rows=[["onec_stocks[yesterday_closed]", "success", DAY, "", "resolution_rule=accepted; accepted_at=t1"]],
        )
        if mismatch:
            plan["date_columns"] = ["2026-05-17"]
            plan["sheets"][0]["header"][-1] = "2026-05-17"
            plan["temporal_slots"][0]["column_date"] = "2026-05-17"
        self.db.execute(f"UPDATE {TABLE} SET plan_json=?", (json.dumps(plan),))
        capture = normalize_onec_stocks_payload(
            _payload(snapshot_date=date), stage_mapping=DEFAULT_ONEC_STAGE_MAPPING,
        ).result
        self.db.execute("INSERT INTO temporal_source_slot_snapshots VALUES ('onec_stocks',?,?,?,'t1')",
                        (DAY, role, _serialize_temporal_source_payload(capture)))
        ensure_archive(self.db)

    def test_accepted_exact_date_after_documented_cutover(self):
        self.prepare()
        expected = [(DAY, "bundle-" + DAY, {SKU_A: 130.0, SKU_B: 120.0})]
        self.assertEqual(self.prices(), expected)
        self.db.execute(f"DELETE FROM {TABLE}")
        self.assertEqual(self.prices(), expected)
        self.db.execute("DELETE FROM temporal_source_slot_snapshots")
        self.assertEqual(self.prices()[0][2], {})

    def competing_prices(self, *, partial=False, empty_bucket=False):
        self.prepare()
        raw = json.loads(self.db.execute("SELECT payload_json FROM temporal_source_slot_snapshots").fetchone()[0])
        if partial:
            raw.update(kind="incomplete", requested_count=2, covered_count=1,
                       missing_nm_ids=[SKU_B], temporal_snapshot_acceptable=True)
            raw["items"] = [item for item in raw["items"] if item["nm_id"] == SKU_A]
        if empty_bucket:
            for item in raw["items"]:
                if item["canonical_stage_code"] == "FF_STOCK":
                    item.update(qty=0, cost_total_rub=0, unit_cost_rub=65)
        self.db.execute("UPDATE temporal_source_slot_snapshots SET payload_json=?", (json.dumps(raw),))
        _insert_snapshot(self.db, "2026-05-15", {SKU_A: {PRICE: 15}, SKU_B: {PRICE: 25}})
        # Both days must predate retirement for the older price to be eligible.
        self.db.execute("DROP TRIGGER onec_preserve_update")
        self.db.execute("DROP TRIGGER onec_preserve_delete")
        self.db.execute("DROP TABLE sheet_vitrina_v1_onec_archive")
        ensure_archive(self.db)
        with _runtime() as runtime:
            engine = CanonicalCostEngine(runtime=runtime)
            with patch("packages.application.canonical_cost_engine._connect", return_value=nullcontext(self.db)):
                return engine._nearest_onec_ff_fallbacks(nm_ids=[SKU_A, SKU_B])

    def test_only_missing_sku_uses_prior_positive_price(self):
        prices = self.competing_prices(partial=True)
        self.assertEqual(prices[SKU_A]["as_of_date"], DAY)
        self.assertEqual(float(prices[SKU_A]["unit_cost_rub"]), 130)
        self.assertEqual(prices[SKU_B]["as_of_date"], "2026-05-15")
        self.assertEqual(float(prices[SKU_B]["unit_cost_rub"]), 25)

    def test_zero_quantity_does_not_erase_explicit_unit_price(self):
        prices = self.competing_prices(empty_bucket=True)
        self.assertEqual(prices[SKU_A]["as_of_date"], DAY)
        self.assertEqual(float(prices[SKU_A]["unit_cost_rub"]), 65)

    def test_unrelated_sku_and_different_capture_are_ineligible(self):
        self.prepare(values={SKU_A: {"stock_total": 5}})
        self.assertEqual(self.prices()[0][2], {SKU_A: 130.0})
        self.db.execute("UPDATE temporal_source_slot_snapshots SET captured_at='t2'")
        self.assertEqual(self.prices()[0][2], {})

    def test_first_direct_publication_precedes_registry_bootstrap(self):
        _insert_snapshot(self.db, DAY, {SKU_A: {PRICE: 42}})
        target = capture_expected(self.db, bundle_version="bundle-" + DAY, as_of_date=DAY)
        replace_ready(self.db, expected=target, plan_json="{}")
        self.assertEqual(self.prices()[0][2], {SKU_A: 42})

    def test_other_date(self):
        self.prepare(date="2026-05-17")
        self.assertEqual(self.prices()[0][2], {})

    def test_no_fallback_to_last_column(self):
        self.prepare(mismatch=True, values={SKU_A: {PRICE: 42}})
        self.assertEqual(self.prices(), [])

    def test_other_role(self):
        self.prepare(role="accepted_current_snapshot")
        self.assertEqual(self.prices()[0][2], {})

    def test_no_unmarked_substitution(self):
        self.prepare(cutover=False)
        self.assertEqual(self.prices()[0][2], {})

    def test_partial_original_rows_take_priority(self):
        self.prepare(values={SKU_A: {PRICE: 42}})
        self.assertEqual(self.prices()[0][2], {SKU_A: 42})

    def test_legacy_export_survives_rotation(self):
        from apps.factory_order_supply_smoke import _seed_onec_ff_stock_ready_snapshot
        from apps.sheet_vitrina_v1_onec_zero_stock_empty_bucket_smoke import _build_bundle

        def workbook(block):
            content, name = block.download_onec_stock_ff_workbook()
            with ZipFile(BytesIO(content)) as book:
                return name, {key: book.read(key) for key in book.namelist() if key.startswith("xl/")}

        with _runtime() as runtime:
            _seed_onec_ff_stock_ready_snapshot(runtime, stock_by_nm={SKU_A: 3, SKU_B: 7})
            block = FactoryOrderSupplyBlock(runtime=runtime)
            original = workbook(block)
            with sqlite3.connect(runtime.db_path) as conn:
                # Model the upgrade of an existing installation.
                conn.execute("DROP TRIGGER onec_preserve_update")
                conn.execute("DROP TRIGGER onec_preserve_delete")
                conn.execute("DROP TABLE sheet_vitrina_v1_onec_archive")
                conn.execute("DROP TABLE sheet_vitrina_v1_onec_export_skus")
                ensure_archive(conn)
                conn.execute(f"DELETE FROM {TABLE}")
            new = _build_bundle()
            new["bundle_version"] = "different-roster"
            new["config_v2"][0]["display_name"] = "renamed"
            new["config_v2"][1]["nm_id"] = 999999
            self.assertEqual(runtime.ingest_bundle(new, activated_at="2026-05-20T08:00:00Z").status, "accepted")
            self.assertEqual(block.build_onec_stock_ff_check().total_stock_ff, 10)
            self.assertEqual(workbook(block), original)


if __name__ == "__main__":
    unittest.main()
