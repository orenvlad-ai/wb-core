"""Offline checks from actual day_sources_v1 receipts through final cell coverage."""
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import day_sources_smoke as prod, fbs_accounting_historical_revision_smoke as inventory
from apps.metric_day_inputs_smoke import DAY, TODAY, ev, metrics, fixture, roster_scopes
from apps.metric_day_transfer_smoke import catalog
from packages.application import day_capital_sources as capital, day_stock_sources as warehouse
from packages.application.fbs_snapshot_cost import fingerprint


N = prod.NM
SKU = f"SKU:{N}|"
GROUP = "GROUP:Clean|"
TOTAL = "TOTAL|"


def live(payloads, *, members=(N,), ordered=(), proof=None, stock=False):
    public = catalog(members, stock=stock)
    public["day_scopes"][DAY]["ordered_nm_ids"] = list(ordered)
    return prod.read_plan(prod.TransferTests.plan(payloads, public, list(members)), proof).metadata


def published(meta, day=DAY):
    values = {}
    for receipt in meta["day_sources_v1"][day].values():
        for nm, row in receipt.get("facts", {}).items():
            for field, fact in row.items():
                values[f"SKU:{nm}|{field}"] = fact.get("value")
        for rid, calculation in receipt.get("calculations", {}).items():
            values[rid] = calculation["value"]
    return values


def stock_plan(meta, both=True):
    # The independent request precedes the receipts. Never copy their returned size list.
    public = meta["sku_catalog_scopes"]
    public["stock_request_by_date"] = {DAY: dict(facility_ids=["bykovo", "orenburg"] if both else ["bykovo"],
        sizes_by_nm_id={str(N): [7, 8]}, scope_version=public["day_scopes"][DAY]["scope_version"],
        catalog_version=public["catalog_version"], column_date=DAY)}


class LinkTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch("socket.create_connection", side_effect=AssertionError("offline only")))
        directory = fixture.directory_fixture.Directory()
        directory.setUp()
        cls.addClassCleanup(directory.doCleanups)
        cls.runtime = directory.rt
        cls.state = cls.runtime.load_current_state()

    def check(self, meta, values, day=DAY):
        ctx = ev.freeze_day(runtime=self.runtime, state=self.state, day=day, statuses=[], metadata=meta,
                            scopes=roster_scopes(meta["sku_catalog_scopes"]))
        return metrics.evaluate_day(ctx, values=values, today=TODAY)

    def accepted(self, result, *ids):
        for rid in ids:
            cell = result["cells"][rid]
            self.assertEqual(cell["completeness_state"], "complete", (rid, cell["reasons"]))

    if os.environ.get("WBC_DAY_SOURCE_PLANS"):
        def test_exported_plans(self):
            plans = json.loads(Path(os.environ["WBC_DAY_SOURCE_PLANS"]).read_text())
            self.assertEqual(len(plans), 60)
            for name, meta in plans.items():
                with self.subTest(plan=name):
                    family, case = name.split("_", 1)
                    values = published(meta)
                    if family == "stock":
                        stock_plan(meta, case.startswith("both") or case == "lost_warehouse")
                    if family != "ads":
                        values.update({SKU+"orderCount": 2, SKU+"orderSum": 800, TOTAL+"total_orderCount": 2,
                                       GROUP+"total_orderSum": 800, TOTAL+"weighted_price_seller_discounted": 400})
                    result = self.check(meta, values)
                    cells = result["cells"]
                    if family != "ads":
                        self.accepted(result, TOTAL+"total_orderCount", GROUP+"total_orderSum",
                                      TOTAL+"weighted_price_seller_discounted")
                    if family == "finance":
                        self.assertEqual(result["parts"]["finance"]["coverage_complete"],
                            case in ("inside", "explained", "no_activity", "numeric_string"))
                    if family == "ads":
                        self.assertEqual(not cells[TOTAL+"total_ads_clicks"]["reasons"], case == "qualified")
                    if family == "price":
                        self.assertEqual(not cells[SKU+"price_seller_discounted"]["reasons"],
                            case not in ("alias", "auto_zero", "stale_seller", "old_cache"))
                        self.assertEqual(not cells[TOTAL+"avg_effective_nonwallet_discount"]["reasons"],
                            case in ("independent", "zero", "implicit_clock", "pair_changed"))
                    if family == "stock" and case in ("quantity_five", "both_reset", "measured",
                                                      "wb_zero_fbs_five", "fbs_positive_then_zero"):
                        self.accepted(result, TOTAL+"total_stock_total", GROUP+"total_"+prod.FBS_QTY)
                    elif family == "stock" and "mixed" not in case:
                        self.assertTrue(cells[TOTAL+"total_stock_total"]["reasons"])

    def test_finance_with_outside_operations_and_no_activity(self):
        for zero in (False, True):
            with TemporaryDirectory() as tmp:
                report = prod.financial_response(tmp, outside=True, only_outside=zero)
            meta = live({ev.FINANCE: report})
            values = published(meta)
            self.assertEqual(len(values), 16)
            self.assertEqual(values[TOTAL+"total_fin_buyout_rub"], 0 if zero else 100)
            result = self.check(meta, values)
            self.assertTrue(result["parts"]["finance"]["coverage_complete"])
            self.accepted(result, *values)
            for key in (TOTAL+"total_fin_buyout_rub", GROUP+"total_fin_buyout_rub", TOTAL+ev.STORAGE):
                edited = dict(values, **{key: values[key] + .01})
                self.assertFalse(self.check(meta, edited)["parts"]["finance"]["coverage_complete"])
            for corrupt in ("scope", "observation", "amount", "origin", "coverage", "digest"):
                broken = deepcopy(meta)
                source = broken["day_sources_v1"][DAY][ev.FINANCE]
                item = source["calculations"][GROUP+"total_fin_buyout_rub"]
                if corrupt == "scope":
                    item["input_versions"]["scope_version"] = "other"
                elif corrupt == "observation":
                    item["input_versions"][ev.FINANCE] = source["version"]
                elif corrupt == "amount":
                    item["value"] = item["source_value"] = 123
                elif corrupt == "origin":
                    item["origin"] = "inferred_zero"
                elif corrupt == "coverage":
                    item["covered_nm_ids"] = [N, N]
                elif corrupt == "digest":
                    source["version"] = "changed"
                if corrupt != "digest":
                    prod.sources._seal(source)
                self.assertFalse(self.check(broken, published(broken))["parts"]["finance"]["coverage_complete"],
                                 corrupt)

    def test_order_price_and_separate_zero_discount(self):
        prices = prod.price_responses()
        prices[ev.BUYER]["items"][0].update(discount_nonwallet_price_rub=500, effective_nonwallet_discount=0)
        meta = live({ev.ORDERS: prod.api(), **prices}, ordered=[N])
        values = published(meta)
        values.update({SKU+"orderCount": 2, SKU+"orderSum": 800})
        for prefix in (TOTAL, GROUP):
            values.update({prefix+"total_orderCount": 2, prefix+"total_orderSum": 800,
                           prefix+"weighted_price_seller_discounted": 400})
        self.assertEqual(values[SKU+"price_seller_discounted"], 500)
        self.assertEqual(values[TOTAL+"avg_effective_nonwallet_discount"], 0)
        self.accepted(self.check(meta, values), *values)
        values[TOTAL+"weighted_price_seller_discounted"] = 500
        self.assertTrue(self.check(meta, values)["cells"][TOTAL+"weighted_price_seller_discounted"]["reasons"])
        del meta["day_sources_v1"][DAY][ev.ORDERS]["sku_values"]["orderSum"][str(N)]
        result = self.check(meta, values)
        self.assertTrue(result["cells"][GROUP+"weighted_price_seller_discounted"]["reasons"])
        self.accepted(result, SKU+"price_seller_discounted", SKU+prod.WALLET)

    def test_two_groups_full_order_weights_and_same_funnel(self):
        members = (101, 102, 104)
        orders = prod.api(ids=members)
        for r in orders["items"]:
            if r["nm_id"] == 104:
                r["value"] = {"orderCount": 1, "orderSum": 700, "openCount": 7}[r["metric"]]
        orders["items"].extend(dict(date=DAY, metric="cartCount", nm_id=nm, value=4) for nm in members)
        orders["count"] = len(orders["items"])
        bot = dict(date=DAY, source_fetched_at=prod.CLOSED, items=[
            dict(nm_id=nm, open_card_count=12, view_count=100) for nm in (101, 102)])
        meta = live({ev.ORDERS: orders, ev.SELLER: bot}, members=members, ordered=members)
        meta["day_sources_v1"][DAY][ev.SELLER]["pairs"] = {
            str(n): dict(api_opens=12, bot_opens=12, views=100, comparable=True) for n in (101, 102)}
        values = {}
        for n in members:
            prefix = f"SKU:{n}|"
            values[prefix+"orderSum"], values[prefix+"orderCount"] = (700, 1) if n == 104 else (800, 2)
            if n != 104:
                values.update({prefix+"open_card_count": 12, prefix+"view_count": 100,
                               prefix+"cartCount": 4, prefix+"ctr": .12, prefix+"addToCartConversion": 4/12})
        for prefix, qty, amount in ((GROUP, 4, 1600), ("GROUP:Matte|", 1, 700), (TOTAL, 5, 2300)):
            values.update({prefix+"total_orderCount": qty, prefix+"total_orderSum": amount,
                           prefix+"weighted_price_seller_discounted": amount/qty})
        values.update({GROUP+"ctr": .12, GROUP+"avg_addToCartConversion": 1/3,
                       TOTAL+"total_open_card_count": 24, TOTAL+"total_view_count": 200, TOTAL+"ctr": .12})
        self.accepted(self.check(meta, values), *values)
        values["SKU:101|orderSum"], values["SKU:104|orderSum"] = 700, 800
        result = self.check(meta, values)
        for k in (TOTAL+"total_orderSum", GROUP+"weighted_price_seller_discounted"):
            self.assertTrue(result["cells"][k]["reasons"])

    def test_qualified_campaign_without_filled_zero(self):
        rows, proof = prod.campaign_response()
        meta = live({ev.ADS: rows}, proof=proof, members=(101, 104))
        values = published(meta)
        values.pop("SKU:104|campaign")
        for key, value in (("ads_ctr", 3/50), ("ads_cpc", 7/3), ("ads_cr", 1/3), ("ads_drr_attributed", .07)):
            values["SKU:101|"+key] = value
            for scope in (GROUP, TOTAL):
                values[scope+("ads_drr_attributed_total" if key == "ads_drr_attributed" else "avg_"+key)] = value
        result = self.check(meta, values)
        self.accepted(result, *values)
        self.assertEqual(result["cells"][TOTAL+"total_ads_clicks"]["received_nm_ids"], [101])
        bad = meta["day_sources_v1"][DAY][ev.ADS]
        bad["calculations"][TOTAL+"total_ads_clicks"]["input_versions"]["verification_version"] = "stale"
        prod.sources._seal(bad)
        self.assertTrue(self.check(meta, values)["cells"][TOTAL+"total_ads_clicks"]["reasons"])

    def test_separate_stocks_and_explicit_zero(self):
        physical, proof = prod.stock_inputs(both=True)
        with prod.physical_read(physical):
            meta = live({ev.STOCK: dict(snapshot_date=DAY, items=[])}, proof=proof, stock=True)
        values = published(meta)
        self.assertEqual(values[GROUP+"total_"+prod.FBS_QTY], 0)
        self.assertEqual(values[TOTAL+"total_stock_total"], 12)
        # 0308 now attaches the pre-request warehouse and size digest itself.
        self.accepted(self.check(meta, values), *values)
        unbound = deepcopy(meta)
        for receipt in unbound["day_sources_v1"][DAY].values():
            receipt.pop("request", None)
            prod.sources._seal(receipt)
        self.assertTrue(self.check(unbound, values)["cells"][TOTAL+"total_stock_total"]["reasons"])
        stock_plan(meta)
        self.accepted(self.check(meta, values), *values)
        wb = meta["day_sources_v1"][DAY][ev.STOCK]
        wb["facts"][str(N)]["stock_total"]["input_versions"][ev.FBS] = "previous"
        prod.sources._seal(wb)
        result = self.check(meta, values)
        self.assertTrue(result["cells"][TOTAL+"total_stock_total"]["reasons"])
        self.accepted(result, TOTAL+"total_"+prod.WB_QTY)

    def test_snapshot_book_and_six_stages(self):
        day = inventory.DAY
        book, _ = inventory.saved_book(end=day)
        display = book["presentations"][day]
        binding = dict(source=capital.SOURCE, date=day, book_version=fingerprint(book),
                       presentation_version=display["version_id"], effective_date=book["effective_date"],
                       quality=display["quality"])
        public = catalog((1,))
        public["day_scopes"][day] = dict(public["day_scopes"].pop(DAY), business_date=day)
        wb = dict(observed_at=day+"T20:00:00+04:00", snapshot_id="fixed", explicit_nm_ids=[1], skus={"1": 500})
        reports = warehouse.stock_receipts(day, [1], wb, None, {}, {}, datetime.fromisoformat(day+"T21:00:00+04:00"),
                                           catalog=public)
        with closing(sqlite3.connect(":memory:")) as conn:
            r = reports[ev.CAPITAL] = capital.bound_capital(conn, day, dict(requested_nm_ids=[1]), binding, book)
        meta = dict(sku_catalog_scopes=public, day_sources_v1={day: reports}, fbs_accounting_bindings={day: dict(binding)})
        values = {"SKU:1|"+k: float(v) for k, v in r["expected_sku"]["1"].items()}
        values.update({prefix+k: float(v) for prefix in (GROUP, TOTAL) for k, v in r["expected_totals"].items()})
        self.assertEqual(len(values), 66)
        self.assertEqual(values[TOTAL+"total_our_wb_unit_cost_rub"], 160)
        self.assertAlmostEqual(values[GROUP+"total_own_avg_product_cost_rub"], 402000/2540)
        self.accepted(self.check(meta, values, day), *values)
        meta["fbs_accounting_bindings"][day]["book_version"] = "previous"
        bad = self.check(meta, values, day)
        self.assertTrue(bad["cells"][GROUP+"total_own_total_product_capital_rub"]["reasons"])

    def test_search_bid_requires_a_new_observation(self):
        rows = [dict(snapshot_date=DAY, fetched_at=prod.EVENING, nmId=N, placement="search", bid_kopecks=700)]
        report = prod.transform_legacy_payload(dict(snapshot_date=DAY, data=dict(rows=rows), observation=dict(
            campaign_roster_complete=True, active_search_nm_ids=[N], search_pairs=[[5, N]],
            source_observed_at=prod.EVENING, requested_nm_ids=[N]))).result
        active = live({ev.BIDS: asdict(report)})
        values = {SKU+"ads_bid_search": 7, TOTAL+"avg_ads_bid_search": 7, GROUP+"avg_ads_bid_search": 7}
        self.accepted(self.check(active, values), *values)
        changed = live({ev.BIDS: asdict(report)}, proof=prod.sources.DatedEvidence(DAY, "v",
            campaign_changes={N: prod.EVENING}))
        self.assertTrue(self.check(changed, values)["cells"][TOTAL+"avg_ads_bid_search"]["reasons"])


if __name__ == "__main__":
    main()
