"""Isolated day-coverage tests. No provider, timer, production data or browser."""
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import metric_directory_smoke as directory_fixture
from packages.application import metric_directory as directory, metric_completeness as metrics
from packages.application import metric_day_evidence as evidence
from packages.application.metric_directory_catalog import (
    day_policy, RETIRED_REGIONAL_METRIC_KEYS, INVENTORY_FBS_TOTAL_KEY,
)
from packages.application.cycle_catalog_scopes import CycleCatalogScopes
from packages.application.sheet_vitrina_v1_inventory_planning import (
    INVENTORY_WB_TOTAL_KEY as WB, inventory_planning_facility_metric_key,
)
from packages.application.sheet_vitrina_v1_live_plan import LiveSourceStatus
from packages.contracts.web_vitrina_contract import WebVitrinaContractRow

DAY, TODAY, DUE = "2026-12-14", "2026-12-15", "2026-12-20"
FRESH, EVENING = TODAY + "T05:02:00+04:00", DAY + "T20:00:00+04:00"
A, B, DUO, CTR = 2180551818, 2180606822, 2363599264, 1235419785
FACILITIES = ["bykovo", "orenburg"]
MOS, ORE = map(inventory_planning_facility_metric_key, FACILITIES)
SIZES = {A: 3897315456, B: 3897425017}


def receipt(key, members):
    return dict(source_key=key, column_date=DAY, version="fixture-1", complete=True,
                source_fetched_at=FRESH, fresh=True, reconciled=True,
                expected_nm_ids=list(members), covered_nm_ids=list(members),
                facts={str(n): {} for n in members})


def observed(value, **extra):
    return dict(value=value, origin="observed", **extra)


def balance(n, qty, *, absence=False):
    fact = observed(qty, latest_complete=True, observed_at=EVENING,
                    day_coverage="complete", day_max=qty)
    pair = observed(qty, requested=True, complete=True)
    if absence:
        pair = dict(requested=True, complete=True, origin="verified_absence", binding_unchanged=True,
                    warehouse_empty=False, no_contradiction=True, independent_confirmation=True)
        fact.update(value=None, origin="verified_absence", day_max=None)
    fact["pairs"] = {str(SIZES.get(n, n)): pair}
    return fact


def scenario(rules, members):
    """Cover every directory level with explicit observations, including raw zeroes."""
    sources = {}
    values = {}
    groups = {str(n): "clean" if n in (A, B, DUO) else "other" for n in members}
    for rule in rules["policies"].values():
        for level, spec in rule["levels"].items():
            for source in spec["sources"]:
                if source not in sources:
                    sources[source] = receipt(source, members)
            key = spec["key"]
            source = "own_product_capital" if spec["scope"] == "economic" else spec["sources"][0]
            proof = dict(complete=True, column_date=DAY,
                         source_versions={s: sources[s]["version"] for s in spec["sources"]})
            if level != "SKU":
                scopes = ["TOTAL"] if level == "TOTAL" else ["GROUP:" + g for g in set(groups.values())]
                for scope in scopes:
                    rid = scope + "|" + key
                    values[rid] = 1
                    roster = [n for n in members if scope == "TOTAL" or groups[str(n)] == scope[6:]]
                    sources[source].setdefault("calculations", {})[rid] = dict(
                        value=1, origin="calculated", covered_nm_ids=roster, **proof)
                continue
            for nm in members:
                record = sources[source]["facts"][str(nm)]
                item = observed(1)
                if key in (MOS, ORE, WB):
                    item = balance(nm, 0)
                if source == "prices_snapshot" or source == "wb_buyer_authenticated":
                    item.update(observed_at=EVENING, seller_at=EVENING, latest_valid=True,
                                same_pair=True, authenticated=True)
                if key == "ads_bid_search":
                    item.update(observed_at=EVENING, latest_complete=True, unchanged_since=True, campaign=True)
                if key == "our_wb_unit_cost_rub":
                    item.update(quantity=1)
                if key == "open_card_count":
                    sources["seller_funnel_snapshot"]["facts"][str(nm)][key] = observed(1, comparable=True)
                if key in ("stock_total", INVENTORY_FBS_TOTAL_KEY):
                    item = observed(0)
                if spec["inputs"] and key != "ctr_current":
                    item.update(origin="calculated", covered_nm_ids=[nm], **proof)
                record[key] = item
                values[f"SKU:{nm}|{key}"] = item["value"]
    return dict(day=DAY, rules=rules, catalog_version="dated", catalog_error=None,
                groups=groups, members={str(n): "in" for n in members}, fact_nm_ids=members,
                orders={str(n): 1 for n in members}, facilities=FACILITIES,
                sizes={str(n): [SIZES.get(n, n)] for n in members}, sources=sources), values


class DayChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture = directory_fixture.Directory()
        fixture.setUp()
        cls.addClassCleanup(fixture.doCleanups)
        cls.runtime = fixture.rt
        cls.state = cls.runtime.load_current_state()
        cls.rules = directory.day_rules(cls.runtime, state=cls.state, facilities=FACILITIES)

    def setUp(self):
        self.ctx, self.values = scenario(self.rules, [A, B, CTR])
        self.sources = self.ctx["sources"]

    def run_day(self, today=TODAY, **kwargs):
        return metrics.evaluate_day(self.ctx, values=self.values, today=today, **kwargs)

    def fact(self, source, nm, key):
        return self.sources[source]["facts"][str(nm)][key]

    def change(self, nm, source, key, value):
        self.values[f"SKU:{nm}|{key}"] = value
        self.fact(source, nm, key)["value"] = value

    def no_orders(self, nm, *, missing=False):
        self.ctx["orders"][str(nm)] = 0
        for key in ("orderCount", "orderSum"):
            self.change(nm, evidence.ORDERS, key, None if missing else 0)
            if missing:
                del self.sources[evidence.ORDERS]["facts"][str(nm)][key]

    def test_active_catalog_and_all_levels(self):
        legacy = [day_policy(k, "", "stock") for k in RETIRED_REGIONAL_METRIC_KEYS
                  if k.startswith("stock_ru_") or k == "localizationPercent"]
        policies = list(self.rules["policies"].values())
        self.assertEqual(len(policies + legacy), 80)
        derived = {p["levels"]["SKU"]["key"] for p in policies
                   if p["group"] == "prices" and p["role"] == "reference"}
        self.assertEqual(derived, {"guest_spp", "combined_spp"})
        self.assertEqual(Counter(p["role"] for p in policies + legacy),
                         dict(main=59, finance=6, reference=7, retired=7, deferred=1))
        self.assertEqual(len({p["group"] for p in policies}), 10)
        result = self.run_day()
        for part in result["parts"].values():
            self.assertTrue(part["coverage_complete"], part["reasons"])
        for rid in (f"SKU:{A}|weighted_search_position", f"SKU:{A}|fin_storage_fee_total",
                    "GROUP:clean|fin_storage_fee_total", "TOTAL|buyer_wallet_price_rub",
                    "TOTAL|total_proxy_profit_3_rub"):
            self.assertNotIn(rid, result["cells"])
        self.assertIn("GROUP:clean|weighted_search_position", result["cells"])
        for rid in ("TOTAL|total_orderCount", "GROUP:clean|total_orderCount", f"SKU:{B}|orderCount"):
            del self.values[rid]
            result = self.run_day()
            self.assertFalse(result["parts"]["main"]["coverage_complete"])
            self.assertTrue(result["parts"]["finance"]["coverage_complete"])
            self.values[rid] = 1
        self.ctx["rules"] = deepcopy(self.rules)
        policies = self.ctx["rules"]["policies"]
        for identity in [k for k, v in policies.items() if v["group"] == "ads"]:
            del policies[identity]
        self.assertIn("directory_incomplete", {i["code"] for i in self.run_day()["parts"]["main"]["reasons"]})

    def test_source_group_scope_and_cause_deduplication(self):
        self.sources[evidence.ORDERS]["covered_nm_ids"].remove(A)
        result = self.run_day()
        self.assertEqual(result["parts"]["main"]["missing_nm_ids"], [A])
        self.assertEqual(len(result["parts"]["main"]["reasons"]), 1)
        self.assertEqual(result["cells"]["GROUP:other|total_orderCount"]["missing_sku_count"], 0)
        self.assertEqual(result["cells"]["GROUP:clean|total_orderCount"]["missing_sku_count"], 1)
        self.assertEqual(result["cells"]["TOTAL|weighted_price_seller_discounted"]["missing_nm_ids"], [A])
        self.sources[evidence.ORDERS].update(complete=False)
        result = self.run_day()
        self.assertIsNone(result["cells"]["TOTAL|total_orderCount"]["missing_sku_count"])
        del self.sources[evidence.SEARCH]
        result = self.run_day()
        self.assertEqual(result["cells"]["TOTAL|avg_position_avg"]["completeness_state"], "unknown_scope")
        self.assertEqual(result["cells"]["TOTAL|total_view_count"]["missing_sku_count"], 0)

    def test_auto_97_fbs_absence_and_source_loss(self):
        ids = [A, B, *range(1, 71), DUO, *range(71, 95)]
        self.assertEqual(len(ids), 97)
        self.ctx, self.values = scenario(self.rules, ids)
        self.sources = self.ctx["sources"]
        self.ctx["visible_nm_ids"] = ids[:76]
        for n in ids[72:]:
            self.ctx["members"][str(n)] = "out"
        for n in [A, B, DUO]:
            self.no_orders(n, missing=True)
            self.values[f"SKU:{n}|view_count"] = None
        for n in [A, B, *ids[73:]]:
            self.values[f"SKU:{n}|views_current"] = None
        for n in (A, B):
            for k in (MOS, ORE):
                self.sources["stocks"]["facts"][str(n)][k] = balance(n, 0, absence=True)
                self.values[f"SKU:{n}|{k}"] = None
            self.values[f"SKU:{n}|{INVENTORY_FBS_TOTAL_KEY}"] = None
            self.values[f"SKU:{n}|stock_total"] = None
        self.assertEqual(sum(v is None for k, v in self.values.items() if k.endswith("|views_current")), 26)
        self.assertEqual(sum(v is None for k, v in self.values.items() if k.endswith("|view_count")), 3)
        self.assertEqual(Counter(self.ctx["members"].values()), {"in": 72, "out": 25})
        result = self.run_day()
        for rid in ("TOTAL|total_views_current", "TOTAL|total_view_count",
                    "GROUP:clean|total_view_count", "TOTAL|weighted_price_seller_discounted"):
            self.assertEqual(result["cells"][rid]["missing_sku_count"], 0, rid)
        for n in (A, B):
            pair, = self.fact("stocks", n, MOS)["pairs"].values()
            pair["independent_confirmation"] = False
        result = self.run_day()
        self.assertEqual(result["cells"]["TOTAL|total_view_count"]["missing_nm_ids"], [A, B])
        self.assertEqual(result["cells"]["TOTAL|total_stock_total"]["missing_nm_ids"], [A, B])
        self.assertEqual(result["cells"]["TOTAL|total_" + ORE]["missing_nm_ids"], [])
        self.assertIsNone(self.values[f"SKU:{B}|{MOS}"])
        for n in (A, B):
            pair, = self.fact("stocks", n, MOS)["pairs"].values()
            pair.update(previous="explicit_zero", warehouse_empty=True)
        self.assertEqual(self.run_day()["cells"]["TOTAL|total_view_count"]["missing_sku_count"], 2)
        for n in (A, B):
            pair, = self.fact("stocks", n, MOS)["pairs"].values()
            pair.update(warehouse_empty=False)
        self.fact("stocks", A, WB)["day_max"] = 5
        self.ctx["orders"][str(B)] = 1
        self.assertEqual(self.run_day()["cells"]["TOTAL|total_view_count"]["missing_nm_ids"], [A, B])
        del self.sources[evidence.SEARCH], self.sources[evidence.SELLER]
        result = self.run_day()
        for rid in ("TOTAL|total_views_current", "TOTAL|total_view_count"):
            self.assertIsNone(result["cells"][rid]["missing_sku_count"])

    def test_ctr_zero_missing_stale_and_incompatible(self):
        self.change(CTR, evidence.SELLER, "view_count", 0)
        self.change(CTR, evidence.ORDERS, "open_card_count", 12)
        bot = self.fact(evidence.SELLER, CTR, "open_card_count")
        bot["value"] = 12
        self.values[f"SKU:{CTR}|ctr"] = ""
        result = self.run_day()
        self.assertIn("12", result["cells"][f"SKU:{CTR}|ctr"]["quality_reason"])
        self.assertTrue(result["parts"]["main"]["coverage_complete"])
        for field in ("fresh", "complete"):
            self.sources[evidence.SELLER][field] = False
            self.assertIsNone(self.run_day()["cells"]["TOTAL|ctr"]["missing_sku_count"])
            self.sources[evidence.SELLER][field] = True
        bot["comparable"] = False
        self.assertEqual(self.run_day()["cells"]["TOTAL|ctr"]["missing_nm_ids"], [CTR])
        bot["comparable"] = True
        self.values[f"SKU:{CTR}|view_count"] = None
        self.assertEqual(self.run_day()["cells"]["TOTAL|ctr"]["missing_nm_ids"], [CTR])
        self.assertEqual(self.values[f"SKU:{CTR}|open_card_count"], 12)

    def test_buyout_due_hidden_and_new(self):
        self.ctx["members"].update({str(A): "out", str(B): "new"})
        self.assertIn(DUE, self.run_day()["cells"]["TOTAL|buyoutPercent"]["quality_reason"])
        self.values[f"SKU:{CTR}|buyoutPercent"] = 0
        weights = {str(n): observed(0 if n == CTR else 1, order_count=1) for n in (A, B, CTR)}
        self.values["TOTAL|buyoutPercent"] = 2/3
        self.values["GROUP:other|buyoutPercent"] = 0
        for n in (A, B):
            result = self.run_day(DUE, buyout={k: v for k, v in weights.items() if k != str(n)})
            self.assertEqual(result["cells"]["TOTAL|buyoutPercent"]["missing_nm_ids"], [n])
            self.assertTrue(all(v["coverage_complete"] for v in result["parts"].values()))
        self.assertIsNone(self.run_day(DUE)["cells"]["TOTAL|buyoutPercent"]["missing_sku_count"])
        self.assertEqual(self.run_day(DUE, buyout=weights)["cells"]["TOTAL|buyoutPercent"]["missing_nm_ids"], [])

    def test_sku_price_without_orders_and_spp_boundary(self):
        self.no_orders(A)
        self.fact("stocks", A, ORE)["day_max"] = 1
        self.values[f"SKU:{A}|price_seller_discounted"] = None
        result = self.run_day()
        self.assertEqual(result["cells"]["TOTAL|weighted_price_seller_discounted"]["missing_nm_ids"], [])
        self.assertEqual(result["cells"][f"SKU:{A}|price_seller_discounted"]["missing_nm_ids"], [A])
        self.assertFalse(result["parts"]["main"]["coverage_complete"])
        self.values[f"SKU:{A}|price_seller_discounted"] = 1
        spp = self.fact(evidence.BUYER, A, "effective_nonwallet_discount")
        for frac, amount in (("", 0), (".270", 1)):
            spp["seller_at"] = DAY + "T20:05:00" + frac + "+04:00"
            self.assertEqual(self.run_day()["cells"]["TOTAL|avg_effective_nonwallet_discount"]["missing_sku_count"], amount)

    def test_independent_roles_and_stock_window(self):
        self.assertNotIn("sf_period", self.sources)
        for name in ("card_rating", "promo_by_price"):
            del self.sources[name]
        del self.values["TOTAL|total_sales_without_cost_rub"]
        self.assertTrue(all(p["coverage_complete"] for p in self.run_day()["parts"].values()))
        self.sources["fin_report_daily"]["reconciled"] = False
        result = self.run_day()
        self.assertFalse(result["parts"]["finance"]["coverage_complete"])
        self.assertTrue(result["parts"]["main"]["coverage_complete"])
        self.fact("stocks", A, MOS)["observed_at"] = DAY + "T23:00:00+04:00"
        self.assertEqual(self.run_day()["cells"]["TOTAL|total_stock_total"]["missing_nm_ids"], [A])
        self.fact("stocks", A, MOS)["observed_at"] = EVENING
        self.fact("stocks", B, ORE)["pairs"] = {}
        self.assertEqual(self.run_day()["cells"]["TOTAL|total_stock_total"]["missing_nm_ids"], [B])

    def test_pinned_catalog_and_legacy_rule_ignored(self):
        facts = (A, B, CTR)
        settings = {n: dict(in_assortment=True, assortment_state="included", product_type=self.ctx["groups"][str(n)]) for n in facts}
        scopes = CycleCatalogScopes("fixture", "unified", facts, (A,), {DAY: facts}, (), (),
                                    {DAY: settings}, {DAY: facts},
                                    tuple(dict(nm_id=n, product_type=self.ctx["groups"][str(n)]) for n in facts))
        statuses = [LiveSourceStatus(s, "yesterday_closed", "fixture", DAY, "success", "", DAY, "", "", "",
                    3, 3, [], "", {"metric_coverage_v1": p}) for s, p in self.sources.items()]
        def capture():
            return evidence.plan_coverage(runtime=self.runtime, state=self.state, day=DAY, scopes=scopes,
                                          current_date=TODAY, statuses=statuses)[DAY]
        ctx = capture()
        for option in ("never", "always"):
            for record in settings.values():
                record["completeness_rule"] = option
            self.assertEqual(ctx, capture())
        self.assertEqual(set(ctx["members"]), set(map(str, facts)))
        self.assertFalse(metrics.evaluate_day(ctx, values=self.values, today=TODAY)["parts"]["main"]["coverage_complete"])
        settings[CTR].update(in_assortment=None, assortment_state="pending")
        public = dict(scopes.public(), stock_request_by_date={DAY: dict(
            facility_ids=FACILITIES, sizes_by_nm_id=self.ctx["sizes"])},
            orders_by_date={DAY: self.ctx["orders"]}, new_nm_ids_by_date={DAY: [CTR]})
        del settings[CTR]
        with patch.object(CycleCatalogScopes, "public", return_value=public):
            frozen = capture()
            self.assertEqual(frozen["members"][str(CTR)], "new")
            complete = metrics.evaluate_day(frozen, values=self.values, today=TODAY)
            self.assertTrue(all(p["coverage_complete"] for p in complete["parts"].values()))
            statuses[:] = [s for s in statuses if s.source_key != evidence.STOCK]
            missing = metrics.evaluate_day(capture(), values=self.values, today=TODAY)
            self.assertIsNone(missing["cells"]["TOTAL|total_stock_total"]["missing_sku_count"])
        self.assertFalse(evidence.plan_coverage(runtime=self.runtime, state=self.state, scopes=scopes,
                                                day=DAY, current_date=DUE, statuses=statuses))
        self.ctx["members"][str(A)] = "unknown"
        self.assertEqual(self.run_day()["cells"]["TOTAL|total_view_count"]["missing_nm_ids"], [A])
        self.ctx["members"][str(A)] = "new"
        self.values[f"SKU:{A}|view_count"] = ""
        self.assertEqual(self.run_day()["cells"]["TOTAL|total_view_count"]["missing_nm_ids"], [A])
        self.ctx["members"][str(A)] = "out"
        self.assertEqual(self.run_day()["cells"]["TOTAL|total_view_count"]["missing_nm_ids"], [])
        self.assertIn(A, self.run_day()["cells"]["TOTAL|total_orderCount"]["required_nm_ids"])

    def test_new_product_with_daytime_activity_or_contradictory_order(self):
        self.ctx["members"][str(A)] = "new"
        metric = f"SKU:{A}|view_count"
        for location in ("order", WB, MOS, ORE):
            if location != "order":
                self.no_orders(A)
                self.fact("stocks", A, location)["day_max"] = 5
            self.assertEqual(self.run_day()["cells"]["TOTAL|total_view_count"]["missing_sku_count"], 0)
            self.values[metric] = None
            self.assertEqual(self.run_day()["cells"]["TOTAL|total_view_count"]["missing_nm_ids"], [A])
            if location != "order":
                self.fact("stocks", A, location)["day_max"] = 0
                self.assertEqual(self.run_day()["cells"]["TOTAL|total_view_count"]["missing_sku_count"], 0)
            self.values[metric] = 1
        self.values[metric] = None
        self.fact(evidence.ORDERS, A, "orderSum")["value"] = 20
        self.assertEqual(self.run_day()["cells"]["TOTAL|total_view_count"]["missing_nm_ids"], [A])

    def test_campaign_exception_and_bid_before_cutoff(self):
        self.ctx["members"][str(A)] = "out"
        campaign = dict(active=False, spend=0, all_outside=True, reconciled=True)
        self.sources[evidence.ADS]["facts"][str(A)]["campaign"] = campaign
        self.values[f"SKU:{A}|ads_clicks"] = None
        clicks = "TOTAL|total_ads_clicks"
        self.assertEqual(self.run_day()["cells"][clicks]["missing_sku_count"], 0)
        campaign["spend"] = 0.01
        self.assertEqual(self.run_day()["cells"][clicks]["missing_nm_ids"], [A])
        bid = self.fact("ads_bids", B, "ads_bid_search")
        for time, unchanged, expected in (("14:00", True, 0), ("22:59", False, 1), ("23:00", True, 1)):
            bid.update(observed_at=DAY + "T" + time + ":00+04:00", unchanged_since=unchanged)
            self.assertEqual(self.run_day()["cells"][f"SKU:{B}|ads_bid_search"]["missing_sku_count"], expected)

    def test_filtered_page_and_sku_cause(self):
        del self.values[f"SKU:{B}|open_card_count"]
        del self.values[f"SKU:{B}|view_count"]
        selected = {"GROUP:clean|ctr", "TOTAL|ctr"}
        all_rows = {rid: WebVitrinaContractRow(rid, 1, rid.split(":")[0], rid.split("|")[0], "",
            rid.split("|")[1], "", "", "", "", None, "number", {DAY: value, "2026-11-01": 3},
            {"2026-11-01": {"reason": "old"}}) for rid, value in self.values.items()}
        plan = {DAY: json.loads(json.dumps(self.ctx))}
        scoped = metrics.coverage_operands(plan, selected)
        self.assertIn(f"SKU:{A}|open_card_count", scoped)
        self.assertIn(f"SKU:{B}|view_count", scoped)
        self.assertNotIn(f"SKU:{B}|orderSum", scoped)
        def read(ids):
            rows = metrics.apply_day_coverage([r for rid, r in all_rows.items() if rid in ids],
                                               by_date=plan, today=TODAY)
            return {r.row_id: r.presentation_by_date for r in rows if r.row_id in selected}
        actual = read(scoped)
        self.assertEqual(actual, read(all_rows))
        for cell in actual.values():
            self.assertEqual(cell[DAY]["missing_sku_count"], 1)
            self.assertEqual(cell["2026-11-01"], {"reason": "old"})
            self.assertIn(str(B), cell[DAY]["quality_reason"])
        self.assertEqual(len(self.run_day()["cells"]["TOTAL|ctr"]["reasons"]), 2)

    def test_ten_new_and_incomplete_order_scope(self):
        ids = list(range(1, 11))
        self.ctx, self.values = scenario(self.rules, ids)
        self.sources = self.ctx["sources"]
        for n, qty in zip(ids, [22, *([15] * 8), 10]):
            self.ctx["members"][str(n)] = "new"
            self.ctx["orders"][str(n)] = qty
            self.change(n, evidence.ORDERS, "orderCount", qty)
        self.assertEqual(sum(self.ctx["orders"].values()), 152)
        for rid in ("TOTAL|total_orderCount", "GROUP:other|total_orderCount"):
            self.values[rid] = 152
            self.sources[evidence.ORDERS]["calculations"][rid]["value"] = 152
        self.assertTrue(self.run_day()["parts"]["main"]["coverage_complete"])
        del self.sources[evidence.ORDERS]["facts"]["10"]
        self.values["TOTAL|total_orderCount"] = 142
        result = self.run_day()
        self.assertEqual(result["cells"]["TOTAL|total_orderCount"]["missing_nm_ids"], [10])
        self.assertFalse(result["parts"]["main"]["coverage_complete"])
        self.ctx["orders"]["11"] = 1
        self.assertTrue(self.run_day()["parts"]["main"]["unknown_scope"])

    def test_larger_source_than_catalog(self):
        orders = self.sources[evidence.ORDERS]
        for field in ("expected_nm_ids", "covered_nm_ids"):
            orders[field].append(999)
        orders["facts"]["999"] = {"orderCount": observed(10), "orderSum": observed(500)}
        result = self.run_day()
        self.assertFalse(result["parts"]["main"]["coverage_complete"])
        self.assertTrue(result["parts"]["finance"]["coverage_complete"])
        self.assertEqual(result["cells"]["TOTAL|total_orderCount"]["reasons"][0]["code"], "unexpected_sku")

    def test_aggregate_input_versions_and_publication(self):
        total = "TOTAL|total_orderCount"
        calc = self.sources[evidence.ORDERS]["calculations"][total]
        for change in ({"complete": False}, {"value": 555555}, {"covered_nm_ids": [A, B]},
                       {"column_date": TODAY}, {"source_versions": {evidence.ORDERS: "another"}}):
            self.sources[evidence.ORDERS]["calculations"][total] = dict(calc, **change)
            result = self.run_day()
            self.assertFalse(result["parts"]["main"]["coverage_complete"])
            self.assertIsNone(result["cells"][total]["missing_sku_count"])
        self.sources[evidence.ORDERS]["calculations"][total] = calc
        self.values[f"SKU:{A}|ctr"] = 555555
        self.assertEqual(self.run_day()["cells"]["TOTAL|ctr"]["missing_nm_ids"], [A])

    def test_verified_absence_never_supplies_quantity(self):
        for field in (MOS, ORE):
            self.sources["stocks"]["facts"][str(A)][field] = balance(A, 0, absence=True)
            self.values[f"SKU:{A}|{field}"] = None
        for number in (0, 555555):
            for key in (INVENTORY_FBS_TOTAL_KEY, "stock_total"):
                self.values[f"SKU:{A}|{key}"] = number
                self.fact("stocks", A, key)["value"] = number
            result = self.run_day()
            self.assertFalse(result["parts"]["main"]["coverage_complete"])
            self.assertEqual(result["cells"]["TOTAL|total_stock_total"]["missing_nm_ids"], [A])
        for key in (INVENTORY_FBS_TOTAL_KEY, "stock_total"):
            self.values[f"SKU:{A}|{key}"] = None
        self.assertTrue(self.run_day()["parts"]["main"]["coverage_complete"])

    def test_estimated_buyout_checks_both_late_operands_only_after_maturity(self):
        self.ctx["orders_complete"] = False
        self.values[f"SKU:{A}|buyoutPercent"] = None
        self.values[f"SKU:{B}|buyoutPercent"] = 0
        self.values["GROUP:clean|buyoutPercent"] = 0
        self.values["TOTAL|buyoutPercent"] = 0.75
        weights = {str(B): observed(0, order_count=1, agreement=0.95),
                   str(CTR): observed(1, order_count=3, agreement=0.95)}
        parts = self.run_day(DUE)["parts"]
        def check():
            result = self.run_day(DUE, buyout=weights)
            self.assertEqual(result["parts"], parts)
            return result["cells"]["TOTAL|buyoutPercent"]
        self.assertIn(DUE, self.run_day(buyout=weights)["cells"]["TOTAL|buyoutPercent"]["quality_reason"])
        self.assertEqual(check()["completeness_state"], "complete")
        self.values["TOTAL|buyoutPercent"] = 0.5
        self.assertEqual(check()["reasons"][0]["code"], "buyout_weight")
        self.values[f"SKU:{B}|buyoutPercent"] = None
        self.values["GROUP:clean|buyoutPercent"] = None
        self.values["TOTAL|buyoutPercent"] = 1
        del weights[str(B)]
        group = self.run_day(DUE, buyout=weights)["cells"]["GROUP:clean|buyoutPercent"]
        self.assertIn("Нет пар", group["quality_reason"])
        weights[str(CTR)]["agreement"] = 0.94
        self.assertEqual(check()["reasons"][0]["code"], "orders_unknown")

    def test_independent_original_orders_missing_on_d6(self):
        for nm in (A, B):
            self.no_orders(nm, missing=True)
        self.ctx["orders"] = {}
        weights = {str(CTR): observed(1, order_count=1)}
        result = self.run_day(DUE, buyout=weights)
        self.assertIsNone(result["cells"]["TOTAL|buyoutPercent"]["missing_sku_count"])
        self.ctx["orders_complete"] = True
        self.ctx["orders"][str(CTR)] = 1
        self.values["GROUP:clean|buyoutPercent"] = None
        result = self.run_day(DUE, buyout=weights)
        self.assertEqual(result["cells"]["TOTAL|buyoutPercent"]["missing_sku_count"], 0)
        self.values["TOTAL|buyoutPercent"] = 0
        self.assertIsNone(self.run_day(DUE, buyout=weights)["cells"]["TOTAL|buyoutPercent"]["missing_sku_count"])

    def test_d6_rejects_incomplete_dense_orders_and_spurious_weights(self):
        self.no_orders(A)
        weights = {str(n): observed(1, order_count=1) for n in (B, CTR)}
        self.values[f"SKU:{A}|buyoutPercent"] = None
        parts = self.run_day()["parts"]
        def total():
            result = self.run_day(DUE, buyout=weights)
            self.assertEqual(result["parts"], parts)
            return result["cells"]["TOTAL|buyoutPercent"]
        self.ctx["orders_complete"] = False
        self.assertEqual(total()["reasons"][0]["code"], "orders_unknown")
        self.ctx["orders_complete"] = True
        self.assertEqual(total()["completeness_state"], "complete")
        for value in (1, None):
            weights[str(A)] = observed(value, order_count=1)
            self.assertEqual(total()["missing_nm_ids"], [A])
            self.assertEqual(total()["reasons"][0]["code"], "buyout_weight")
        weights[str(A)] = observed(0, order_count=0)
        self.assertEqual(total()["completeness_state"], "complete")
        weights["999"] = observed(1, order_count=1)
        self.assertEqual(total()["reasons"][0]["code"], "unexpected_sku")

    def test_group_membership_loss_and_rating_scope(self):
        self.sources["card_rating"]["covered_nm_ids"].remove(A)
        result = self.run_day()
        rating = result["cells"]["GROUP:clean|avg_card_rating"]
        self.assertEqual(rating["missing_nm_ids"], [A])
        self.assertEqual(rating["received_nm_ids"], [B])
        self.assertTrue(all(p["coverage_complete"] for p in result["parts"].values()))
        for n in (A, B):
            del self.ctx["groups"][str(n)]
        row = WebVitrinaContractRow("GROUP:clean|total_view_count", 1, "GROUP", "GROUP:clean", "",
                                    "total_view_count", "", "", "", "clean", None, "number", {DAY: 1},
                                    {DAY: dict(completeness_state="complete", missing_sku_count=0)})
        projected, = metrics.apply_day_coverage([row], by_date={DAY: self.ctx}, today=TODAY)
        self.assertIsNone(projected.presentation_by_date[DAY]["missing_sku_count"])
        self.assertEqual(projected.presentation_by_date[DAY]["completeness_state"], "unknown_scope")

    def test_zero_and_missing_denominators(self):
        self.change(A, evidence.ORDERS, "cartCount", 0)
        self.no_orders(A)
        self.fact("stocks", A, MOS)["day_max"] = 20
        self.values[f"SKU:{A}|cartToOrderConversion"] = ""
        self.assertEqual(self.run_day()["cells"]["TOTAL|avg_cartToOrderConversion"]["missing_sku_count"], 0)
        self.change(A, evidence.ORDERS, "cartCount", None)
        self.assertEqual(self.run_day()["cells"]["TOTAL|avg_cartToOrderConversion"]["missing_nm_ids"], [A])
        self.change(A, evidence.SEARCH, "position_avg", 0)
        self.assertEqual(self.run_day()["cells"]["TOTAL|avg_position_avg"]["missing_nm_ids"], [A])
        self.change(B, evidence.ADS, "ads_clicks", 0)
        self.values[f"SKU:{B}|ads_cpc"] = ""
        self.values[f"SKU:{B}|ads_cr"] = ""
        self.assertEqual(self.run_day()["cells"]["TOTAL|avg_ads_cpc"]["missing_nm_ids"], [])
        self.change(B, evidence.ADS, "ads_clicks", None)
        self.assertEqual(self.run_day()["cells"]["TOTAL|avg_ads_cpc"]["missing_nm_ids"], [B])

    def test_undefined_conversion_does_not_depend_on_unconfirmed_stock(self):
        self.fact("stocks", A, ORE)["day_coverage"] = "observations_only"
        self.no_orders(A)
        self.change(A, evidence.ORDERS, "cartCount", 0)
        self.change(A, evidence.ORDERS, "open_card_count", 0)
        self.assertEqual(evidence.Evidence(self.ctx).activity[A], "unknown")
        for key in ("cartToOrderConversion", "addToCartConversion"):
            self.values[f"SKU:{A}|{key}"] = ""
        self.values[f"SKU:{A}|position_avg"] = ""
        cells = self.run_day()["cells"]
        for key in ("cartToOrderConversion", "addToCartConversion"):
            self.assertFalse(cells[f"SKU:{A}|{key}"]["required"])
            self.assertEqual(cells[f"TOTAL|avg_{key}"]["missing_nm_ids"], [])
        self.assertEqual(cells[f"SKU:{A}|position_avg"]["missing_nm_ids"], [A])
        rid = f"SKU:{A}|cartToOrderConversion"
        for value in ("?", 0):
            self.values[rid] = value
            self.assertEqual(self.run_day()["cells"][rid]["missing_nm_ids"], [A])
        self.values[rid] = None
        self.assertFalse(self.run_day()["cells"][rid]["required"])
        for amount in (1, None):
            self.values[f"SKU:{A}|orderSum"] = amount
            self.assertEqual(self.run_day()["cells"][rid]["missing_nm_ids"], [A])
        self.values[f"SKU:{A}|orderSum"] = 0
        self.fact(evidence.ORDERS, A, "cartCount")["origin"] = "calculated"
        self.assertEqual(self.run_day()["cells"][rid]["missing_nm_ids"], [A])
        self.fact(evidence.ORDERS, A, "cartCount")["origin"] = "observed"
        for count in (None, 1):
            self.change(A, evidence.ORDERS, "cartCount", count)
            self.assertEqual(self.run_day()["cells"][rid]["missing_nm_ids"], [A])
        self.change(A, evidence.ORDERS, "cartCount", 0)
        self.sources[evidence.ORDERS]["complete"] = False
        self.assertEqual(self.run_day()["cells"][rid]["completeness_state"], "unknown_scope")

    def test_preliminary_whole_quantity_and_separate_wb_cost(self):
        field = "own_capital_FF_capital_rub"
        estimate = self.fact("own_product_capital", A, field)
        estimate.update(preliminary=True, fully_valued=True, basis="receipt", reconciled=True)
        self.assertIn("Предварительно", self.run_day()["cells"][f"SKU:{A}|{field}"]["quality_reason"])
        estimate["fully_valued"] = False
        result = self.run_day()
        self.assertEqual(result["cells"]["TOTAL|avg_own_capital_FF_unit_cost_rub"]["missing_nm_ids"], [A])
        self.assertFalse(result["parts"]["main"]["coverage_complete"])
        estimate["fully_valued"] = True
        del self.values["GROUP:other|total_our_wb_unit_cost_rub"]
        self.assertFalse(self.run_day()["parts"]["main"]["coverage_complete"])
        self.assertEqual(self.run_day()["cells"]["TOTAL|total_own_avg_product_cost_rub"]["missing_nm_ids"], [])

    def test_directory_rule_and_archive_are_distinct(self):
        fixture = directory_fixture.Directory()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        def current():
            return directory.day_rules(fixture.rt, state=self.state, facilities=FACILITIES)
        identity = fixture.keys["views_current"]
        ids = [identity]
        original = current()
        fixture.send(action="display", ids=ids, value="hidden")
        fixture.send(action="group", ids=ids, value="prices")
        self.assertEqual(current(), original)
        fixture.send(action="rule", ids=ids, value="stock")
        assigned = current()
        self.assertNotEqual(original["version"], assigned["version"])
        self.assertEqual(assigned["policies"][identity]["condition"], "stock")
        fixture.send(action="archive", ids=ids)
        self.assertEqual(current(), assigned)
        self.assertIn("views_current", directory.archived_keys(fixture.rt))
        fixture.send(action="restore", ids=ids)
        fixture.send(action="rule", ids=ids, value="")
        self.assertEqual(current(), original)
        fixture.tearDown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
