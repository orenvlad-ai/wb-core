"""Offline daily WB example. No weekly projection or live transport."""
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps.our_wb_costs_smoke import _metric, _slot_lookup
from apps.wb_finance_weekly_smoke import _seed_canonical_cost
from packages.application import vitrina_daily_sales as sales
from packages.application.finance_daily_publication import TOTAL_METRICS
from packages.application.registry_upload_http_entrypoint import _source_key_for_metric_key
from packages.application.sheet_vitrina_v1_cycle import CycleStageFailure, daily_report_proof
from packages.application.sheet_vitrina_v1_live_plan import _MetricEvaluator, TemporalLiveSources
from packages.application.sheet_vitrina_v1_our_wb_costs import extend_metrics_with_our_wb_cost_metrics
from packages.application.wb_finance_daily import WbFinanceDailyBlock
from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item

DAY = date(2026, 12, 14)
STAMP = DAY.isoformat()
NOW = datetime(2026, 12, 22, 9, tzinfo=timezone.utc)


def sale(nm, amount, num, doc="Продажа", day=DAY):
    return dict(reportId=4321, reportType=1, rrdId=num, docTypeName=doc, sellerOperName=doc,
                rrDate=day.isoformat(), deliveryType="fbo", nmId=nm,
                vendorCode={101: "VC101", 102: "ANTI102"}.get(nm, "NB" + str(nm)),
                sku=str(4600000000000 + nm), quantity=1, retailPriceWithDisc=str(amount),
                forPay=str(Decimal(str(amount)) * Decimal("0.8")), country="Россия",
                officeName="Склад WB", spp=10, dateFrom=day.isoformat(), dateTo=day.isoformat())


def example(day=DAY):
    return [sale(101, 610, 1, day=day), sale(102, 400, 2, day=day),
            sale(102, "235.51", 3, day=day), sale(103, 175, 4, day=day),
            sale(102, 50, 5, "Возврат", day)]


def add_cost(db, nm, source_date=STAMP):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("""INSERT INTO sheet_vitrina_v1_warehouse_wb_daily_cost VALUES(
             'warehouse_functional_cutover_v1',?,?,'10','115','1150',
             'periodic_snapshot_wac_closed','{}',?,'2026-12-15T00:00:00Z')""",
             (source_date, nm, "sha256:test-" + str(nm)))


class DailySalesTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.block = WbFinanceDailyBlock(Path(folder.name), now_factory=lambda: NOW)
        self.block.ensure_schema()
        self.db = self.block.db_path
        _seed_canonical_cost(self.db)
        add_cost(self.db, 101)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""INSERT INTO sheet_vitrina_v1_nomenclature_items VALUES(
                1,103,'NB103','4600000000103','["4600000000103"]','other')""")
            for nm in (102, 103):
                conn.execute("INSERT INTO registry_upload_config_v2 VALUES('bundle',?,1,'SKU','Other',?)", (nm, nm))

    def load(self):
        return sales.load_days(self.block, [STAMP])[STAMP]

    def project(self, rows):
        self.block._store_complete_raw(DAY, rows, "sha256:test")
        self.block.project_pointer(DAY)
        return self.load()

    def proof(self, members=None):
        return sales.cell(self.load(), STAMP, members)[1]["source_provenance"]

    def test_dated_daily_tax_includes_quantity_free_adjustments(self):
        from packages.application import management_tax
        self.block.now_factory = lambda: datetime(2026, 12, 3, 9, tzinfo=timezone.utc)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            management_tax.ensure_schema(conn)
        periods = ((date(2026, 11, 30), "Продажа"), (date(2026, 12, 1), "Возврат"))
        for day, doc in periods:
            rows = [sale(102, 100, 1, day=day), dict(sale(102, 25, 2, doc, day), quantity=0)]
            self.block._store_complete_raw(day, rows, "sha256:test")
        for day, _ in periods:
            self.block.project_pointer(day)
        source = self.block.build_daily_payload()
        daily_report_proof(self.block, payload=source)
        report = self.block.build_daily_payload(report_read=True)
        self.assertEqual([item["tax_status"] for item in report["days"]], ["calculated"] * 2)
        self.assertEqual([item["metrics"]["management_tax"] for item in report["days"]],
                         ["7.5000", "6.0000"])
        self.assertEqual([item["cost_coverage"]["tax_daily_rows"][0]["net_revenue_rub"]
                          for item in source["days"]], ["125.0000", "75.0000"])
        for item in source["days"]:
            self.assertNotIn("management_tax", item["metrics"])
            self.assertNotIn("vitrina_sales", item["cost_coverage"])
        self.assertEqual(self.block.build_daily_payload(), source)

    def test_same_batch_revaluation_and_filter(self):
        rows = example()
        first = self.project(rows)
        oracle = sum(Decimal(row["retailPriceWithDisc"]) for row in rows
                     if row["docTypeName"] == "Продажа" and row["nmId"] != 101)
        self.assertEqual(oracle, Decimal("810.51"))
        self.assertEqual(Decimal(first["amount"]), oracle)
        self.assertEqual(first["units"], 3)
        self.assertEqual([(i["nm_id"], i["units"], i["rub"]) for i in self.proof()["issues"]],
                         [("102", 2, "635.51"), ("103", 1, "175")])
        config = [ConfigV2Item(n, True, str(n), "fixture", n) for n in (101, 102, 103)]
        metrics = {m.metric_key: m for m in extend_metrics_with_our_wb_cost_metrics(
            [_metric("orderSum"), _metric("orderCount"), _metric("ads_sum")])}
        slot = SimpleNamespace(slot_key="t", column_date=STAMP)
        lookup = _slot_lookup(column_date=STAMP, onec_cost=0, our_cost=0)
        live = TemporalLiveSources([], [], {"t": lookup}, {})

        def evaluate(selected, expected):
            with patch("packages.application.wb_finance_daily.daily_block_from_env", return_value=self.block):
                sales.bind_slots(SimpleNamespace(runtime_dir=self.block.runtime_dir), live, [slot], config)
            ev = _MetricEvaluator(enabled_config=selected, metrics_by_key=metrics, formulas_by_id={}, live_sources=live)
            actual = [ev.resolve_sku(sales.SKU, i.nm_id, "t") for i in selected]
            self.assertEqual((actual, ev.resolve_total(sales.TOTAL, "t")), expected)

        evaluate(config, ([0, 635.51, 175], 810.51))
        evaluate(config[:2], ([0, 635.51], 635.51))
        for nm, amount, units in [(102, 175, 1), (103, 0, 0)]:
            add_cost(self.db, nm)
            self.assertEqual(self.proof()["status"], "stale")
            evaluate(config, ([None] * 3, None))
            self.assertEqual(self.block.repair_visible_projections()["status"], "ok")
            self.assertEqual(self.load()["batch"], first["batch"])
            self.assertEqual((self.proof()["amount"], self.proof()["units"]), (amount, units))
        evaluate(config, ([0] * 3, 0))
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM wb_finance_weekly_sku_aggregates").fetchone())

    def test_zero_rubles_unknown_article_outside_registry_and_no_sales(self):
        self.project([sale(102, 0, 1)])
        self.assertEqual((self.proof()["status"], self.proof()["units"]), ("missing_cost", 1))
        self.project([sale(102, 50, 1, "Возврат")])
        self.assertEqual(self.proof()["status"], "covered")
        self.assertEqual(self.proof([103])["amount"], 0)
        self.project([sale(999, 45, 1)])
        self.assertEqual(self.proof()["amount"], 45)
        self.assertEqual(self.proof([101])["amount"], 0)
        self.project([sale(0, 37, 1), sale(102, 4, 2)])
        self.assertEqual(self.proof()["amount"], 41)
        self.assertEqual(self.proof()["issues"][0]["nm_id"], "")
        self.assertIsNone(self.proof([102])["amount"])
        self.assertEqual(self.proof([102])["issues"][0]["rub"], "4")
        self.assertIsNone(self.proof([])["amount"])

    def test_preliminary_cost_is_not_missing(self):
        original = self.block._resolve_canonical_cost
        def estimate(*args, **kwargs):
            return {**original(*args, **kwargs), "quality": "management_estimate"}
        with patch.object(self.block, "_resolve_canonical_cost", estimate):
            self.project([sale(101, 610, 1)])
        self.assertEqual(self.proof()["status"], "preliminary")
        self.assertTrue(self.proof([101])["estimated"])
        self.assertEqual(self.proof()["units"], 0)
        self.assertFalse(self.proof([102])["estimated"])

    def test_partial_retry_stale_and_mandatory_failure(self):
        self.assertEqual(self.proof()["status"], "waiting")
        self.block._store_complete_raw(DAY, example(), "sha256:test")
        self.assertEqual(self.proof()["status"], "stale")
        self.block.project_pointer(DAY)
        self.block._record_failure(DAY, "error_loading", "interrupted")
        self.assertEqual(self.proof()["status"], "error")
        self.block.project_pointer(DAY)
        self.assertEqual(self.proof()["units"], 3)
        self.block._store_complete_raw(DAY, [sale(102, 7, 1)], "sha256:replacement")
        self.assertEqual(self.proof()["status"], "stale")
        self.block.project_pointer(DAY)
        self.assertEqual(self.proof()["amount"], 7)
        for field in ("classifier_version", "formula_version", "cost_source_hash",
                      "allocation_dependency_hash", "content_hash", "raw_row_count"):
            with closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute(f"UPDATE wb_finance_daily_aggregates SET {field}=?", (2 if field == "raw_row_count" else "bad",))
            self.assertEqual(self.proof()["status"], "stale", field)
            self.block.project_pointer(DAY)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DELETE FROM wb_finance_daily_raw_rows")
        self.assertEqual(self.proof()["status"], "stale")
        with self.assertRaises(CycleStageFailure):
            daily_report_proof(self.block)
        self.assertEqual(len(TOTAL_METRICS), 6)
        for key in TOTAL_METRICS:
            self.assertEqual(_source_key_for_metric_key(key), "fin_report_daily")
        for key in sales.METRICS:
            self.assertFalse(_source_key_for_metric_key(key))

    def test_cycle_reuses_admitted_proof_only_for_same_revision(self):
        self.project(example())
        with sales.publication_scope():
            self.block.build_daily_payload()
            with patch.object(self.block, "_cost_source_hash", side_effect=AssertionError("duplicate raw scan")):
                self.assertEqual(self.proof()["amount"], 810.51)
            self.block._store_complete_raw(DAY, [sale(102, 7, 1)], "sha256:replacement")
            self.assertEqual(self.proof()["status"], "stale")
        self.assertEqual(sales.current_admission(), {})

    def test_same_aggregate_does_not_certify_changed_valuation(self):
        original = self.project(example())
        with sales.publication_scope():
            self.block.build_daily_payload()
            inherited = json.loads(json.dumps(sales.current_admission()))
            self.assertIn(STAMP, inherited)
            add_cost(self.db, 102)
            self.assertEqual(self.proof()["status"], "stale")
        with sales.publication_scope(inherited):
            self.assertEqual(self.proof()["status"], "stale")
            self.block.project_pointer(DAY)
            self.assertEqual(self.load()["batch"], original["batch"])
            self.assertEqual(self.proof()["amount"], 175)

    def test_diagnostic_is_not_a_finance_operand(self):
        self.project(example())
        public = self.block.build_daily_payload()
        proof = daily_report_proof(self.block)
        for path in ("$.vitrina_sales.items[1][4]", "$.vitrina_sales"):
            with closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute("UPDATE wb_finance_daily_aggregates SET coverage_json=json_remove(coverage_json, ?)", (path,))
            self.assertEqual(self.block.build_daily_payload(), public)
            self.assertEqual(daily_report_proof(self.block), proof)
            self.assertEqual(self.proof()["amount"], 810.51)
            self.assertIsNone(self.proof()["issues"][0]["rub"])
            self.assertIsNone(self.proof([102])["amount"])
        self.project([sale(102, 1, 1) | {"retailPriceWithDisc": None}])
        self.assertEqual(self.proof()["status"], "error")


if __name__ == "__main__":
    unittest.main()
