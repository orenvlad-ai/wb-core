"""Offline checks from actual day_sources_v1 receipts through final cell coverage."""
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import day_sources_smoke as prod, fbs_accounting_historical_revision_smoke as inventory
from apps import ads_daily_report_contract_smoke as ads, sheet_vitrina_v1_proxy_v4_smoke as v4
from apps.metric_day_inputs_smoke import DAY, TODAY, ev, metrics, fixture, roster_scopes
from apps.metric_day_transfer_smoke import catalog
from packages.application import day_capital_sources as capital, day_stock_sources as warehouse
from packages.application import management_tax, metric_day_proxy, vitrina_economics as econ
from packages.application.fbs_inventory_presentation import FbsInventorySnapshot
from packages.application.fbs_snapshot_cost import fingerprint
from packages.application.web_vitrina_group_blocks import AcceptedGroupEvaluator
from packages.contracts.web_vitrina_contract import WebVitrinaContractRow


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


def intake_balance(conn, book):
    from apps import vitrina_fbo_intake_cost_smoke as intake
    from packages.application.warehouse_functional import ensure_warehouse_functional_schema
    # One dispatch covers all 500 units. Only its original 100-ruble price is usable.
    wb, shared = book["wb_days"][DAY], book["shared_days"][DAY]
    stamp = DAY + "T18:00:00Z"
    capture = intake.footprint()
    capture["ff_lines"][0].update(nm_id=101, quantity_delta=-500)
    capture["ff_lines"][0]["raw"]["cost_snapshot"].update(capital_delta_rub="-50000")
    capture["wb_supplies"][0]["raw_goods_json"] = json.dumps([dict(nmID=101, quantity=500, acceptedQuantity=500)])
    witness = intake.intake.intake_witness(101, capture, {("12", 101): Decimal(100)})
    src = dict(version_id=wb["version_id"], snapshot_date=DAY, source_snapshot_id="snap", fetched_at=stamp)
    wb["rows"][0].update(source=src, quantity=500, reason="wb_cost_coverage_incomplete", capital_rub=None)
    shared["rows"]["101"].update(status="missing", reason="wb_cost_coverage_incomplete", unit_cost_rub=None)
    book["presentations"][DAY]["rows"]["101"]["stages"]["WB"].update(capital_rub=None, wac_rub=None)
    native = dict(intake.prior(witness)["source_records"][0], source="official_wb_snapshot",
                  snapshot_id="snap", snapshot_date=DAY, fetched_at=stamp)
    ensure_warehouse_functional_schema(conn)
    conn.execute(f"""INSERT INTO {intake.intake.BALANCES}
        VALUES(?,'wb',101,'500',NULL,'0','0','wb_cost_unavailable',0,'500','0','0',?)""",
        (wb["version_id"], json.dumps(dict(source_records=[native]))))


def group_projection(conn, values):
    parameters = metric_day_proxy.dated_parameters(conn, DAY)[1]
    engine = SimpleNamespace(aggregation_evidence={}, enabled_config=[SimpleNamespace(nm_id=n) for n in (101, 102)],
        _proxy_v4_parameters=lambda slot: parameters if slot == DAY else None,
        resolve_sku=lambda key, n, slot: values[f"SKU:{n}|{key}"] if slot == DAY else None)
    amounts = AcceptedGroupEvaluator._accepted_proxy(engine, 4, DAY)
    values.update({GROUP+k: amounts[field] for k, field in zip(econ.TOTALS, ("profit", "margin", "per_unit"))})
    return engine.aggregation_evidence[DAY, 4]


def proxy_plan(conn, *, intake=False, orders=True):
    conn.row_factory = sqlite3.Row
    v4.ensure_proxy_v4_schema(conn)
    item = v4._unit_margin_parameters()
    conn.execute("""INSERT INTO sheet_vitrina_v1_proxy_v4_parameter_versions(
        version_id,block_key,revision,effective_date,source_window_from,source_window_to,source_window_fingerprint,
        parameters_json,fingerprint,version_kind,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (item.version_id, "proxy_profit_margin_v4", item.revision, item.effective_date, item.source_window_from,
         item.source_window_to, item.source_window_fingerprint, json.dumps(item.public()), "test-fingerprint",
         "historical_initialization", "fixture", item.effective_date+"T00:00:00Z"))
    members = (101, 102)
    with patch.object(ads, "DAY", DAY), patch.object(ads, "roster", return_value=ads.roster((5, 6), DAY)), \
            patch("packages.adapters.ads_compact_block.observed_now", return_value=prod.CLOSED):
        report, _ = ads.run_source([[ads.campaign(n, i, day=DAY) for i, n in enumerate(members, 5)]],
                                   ids=(5, 6), nms=members)
    public = catalog(members)
    public["day_scopes"][DAY]["ordered_nm_ids"] = list(members) if orders else [102]
    order_api = prod.api(ids=members)
    for row in order_api["items"]:
        if not orders and row["nm_id"] == 101 and row["metric"] in ("orderCount", "orderSum"):
            row["value"] = 0
    payload = {ev.ORDERS: order_api, ev.ADS: asdict(report)}
    plan = prod.read_plan(prod.TransferTests.plan(payload, public, list(members)))
    with patch.object(inventory, "BASE", "2026-12-13"):
        book, _ = inventory.saved_book(end=DAY, basis=[
            ("A", 101, 1000, "100"), ("B", 101, 1000, "200"), ("A", 102, 1000, "200"), ("B", 102, 1000, "200")])
    if intake:
        intake_balance(conn, book)
    display = book["presentations"][DAY]
    binding = dict(source=capital.SOURCE, date=DAY, book_version=fingerprint(book),
                   presentation_version=display["version_id"], effective_date=book["effective_date"],
                   quality=display["quality"])
    meta = plan.metadata
    meta["day_sources_v1"][DAY][ev.CAPITAL] = capital.bound_capital(
        conn, DAY, dict(requested_nm_ids=list(members)), binding, book)
    meta["fbs_accounting_bindings"] = {DAY: dict(binding)}
    cells = meta["server_cell_presentation"] = {}
    values = {TOTAL+k: "" for k in econ.TOTALS}
    for n, cost in zip(members, (None if intake else 160, 200)):
        prefix = f"SKU:{n}|"
        cell = FbsInventorySnapshot.cell_presentation(cost, data=display, nm=n, metric_key=econ.COST)
        cells[prefix+econ.COST] = {DAY: dict(cell, candidate_only=False)}
        qty = 2 if n == 102 or orders else 0
        values.update({prefix+"orderCount": qty, prefix+"orderSum": 400*qty, prefix+"ads_sum": 7,
                       prefix+"stock_total": 0, prefix+econ.COST: cost})
    sheet = dict(sheet_name="DATA_VITRINA", header=["", "", DAY], rows=[["", k, v] for k, v in values.items()])
    projected = econ.project_catalog_economics({"sheets": [sheet], "metadata": meta}, day=DAY,
                                               parameters=metric_day_proxy.dated_parameters(conn, DAY))
    values = {k: v for _, k, v in projected["sheets"][0]["rows"]}
    if intake:
        values["SKU:101|"+econ.COST] = 140  # (500 × 100 + 2,000 × 150) / 2,500
    group_projection(conn, values)
    return replace(plan, metadata=projected["metadata"]), values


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

    def proxy(self, conn, plan):
        final = ev.finalize_day_coverage(plan, runtime=self.runtime, state=self.state,
            scopes=roster_scopes(plan.metadata["sku_catalog_scopes"]), day=DAY, current_date=TODAY,
            statuses=[], connection=conn)
        return final.metadata["metric_completeness_by_date"][DAY]

    def test_proxy_4_orders_even_without_closing_stock_and_intake(self):
        for intake in (False, True):
            with self.subTest(intake=intake), closing(sqlite3.connect(":memory:")) as conn:
                plan, values = proxy_plan(conn, intake=intake)
                conn.execute("PRAGMA query_only=ON")
                ctx = self.proxy(conn, plan)
                self.assertEqual(ctx, metric_day_proxy.recheck_proxy(conn, ctx, plan.metadata))
                ids = [k for k in values if "proxy" in k]
                self.assertEqual(len(ids), 12)
                total = (1600 - 2 * ((140 if intake else 160) + 200)) * .91 - 14
                for k, expected in zip(econ.TOTALS, (total, total/1456, total/3.64)):
                    self.assertAlmostEqual(values[TOTAL+k], expected)
                result = metrics.evaluate_day(ctx, values=values, today=TODAY)
                self.accepted(result, *ids)
                self.assertEqual(ctx["proxy_v4"]["scopes"]["TOTAL"]["preliminary"], intake)
                operands = metrics.coverage_operands({DAY: ctx}, [TOTAL+econ.TOTALS[2]])
                self.assertIn("SKU:101|"+econ.COST, operands)
                for key in ("SKU:101|"+econ.COST, "SKU:101|orderSum", "SKU:101|ads_sum", "SKU:101|"+econ.METRICS[0]):
                    edited = dict(values, **{key: values[key]+1})
                    cells = metrics.evaluate_day(ctx, values=edited, today=TODAY)["cells"]
                    self.assertTrue(all(cells[p+k]["reasons"] for p in (TOTAL, GROUP) for k in econ.TOTALS), key)
                for key in (GROUP+econ.TOTALS[1], TOTAL+econ.TOTALS[2]):
                    edited = dict(values, **{key: values[key]+.01})
                    self.assertTrue(metrics.evaluate_day(ctx, values=edited, today=TODAY)["cells"][key]["reasons"])

    def test_proxy_4_missing_version_wrong_date_and_unmarked_estimate(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            plan, values = proxy_plan(conn, intake=True)
            ctx = self.proxy(conn, plan)
            self.assertNotIn("proxy_v4", self.proxy(None, plan))
            tampered = deepcopy(ctx)
            tampered["proxy_v4"]["scopes"]["TOTAL"]["values"][econ.TOTALS[1]] += .01
            self.assertTrue(metrics.evaluate_day(tampered, values=values, today=TODAY)["cells"][
                "SKU:101|"+econ.METRICS[0]]["reasons"])
            for section in ("fbs_accounting_bindings", "server_cell_presentation", "catalog_economics_coverage"):
                meta = {k: v for k, v in plan.metadata.items() if k != section}
                self.assertFalse(metric_day_proxy.recheck_proxy(conn, ctx, meta)["proxy_v4"])
                bad = self.proxy(conn, replace(plan, metadata=meta))
                result = metrics.evaluate_day(bad, values=values, today=TODAY)
                self.assertTrue(result["cells"][TOTAL+econ.TOTALS[0]]["reasons"])
                self.accepted(result, "SKU:101|orderSum", "SKU:101|ads_sum")
            for item in ("operand_date", "parameter_version", "cost", "intake_cost", "label", "value", "coverage"):
                meta = deepcopy(plan.metadata)
                cell = meta["server_cell_presentation"]["SKU:101|"+econ.METRICS[0]][DAY]
                if item == "coverage":
                    meta["catalog_economics_coverage"][DAY]["4"]["eligible_scope"].remove("SKU:101")
                elif item == "label":
                    cell["quality_label"] = ""
                elif item == "value":
                    cell["management_value"] = "1"
                elif item == "cost":
                    cell["evidence"]["operands"]["cost"] = 160
                else:
                    cell["evidence"][item] = TODAY
                bad = self.proxy(conn, replace(plan, metadata=meta))
                result = metrics.evaluate_day(bad, values=values, today=TODAY)
                self.assertTrue(result["cells"][TOTAL+econ.TOTALS[0]]["reasons"], item)
                self.accepted(result, "SKU:102|"+econ.METRICS[0])
                self.assertFalse(metric_day_proxy.recheck_proxy(conn, ctx, meta)["proxy_v4"])
            # A tax change keeps the parameter version ID and changes the arithmetic.
            management_tax.ensure_schema(conn)
            self.assertFalse(metric_day_proxy.recheck_proxy(conn, ctx, plan.metadata)["proxy_v4"])
            self.assertNotIn("proxy_v4", self.proxy(conn, plan))
            conn.execute("UPDATE sheet_vitrina_v1_proxy_v4_parameter_versions SET effective_date=?", (TODAY,))
            self.assertIsNone(metric_day_proxy.dated_parameters(conn, DAY))
            self.assertNotIn("proxy_v4", self.proxy(conn, plan))

    def test_proxy_4_spend_without_orders_has_no_margin_denominator(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            plan, values = proxy_plan(conn, orders=False)
            ctx = self.proxy(conn, plan)
            self.assertEqual([values["SKU:101|"+k] for k in econ.METRICS], [-7, "", ""])
            self.assertEqual(values[TOTAL+econ.TOTALS[0]], 350)
            self.accepted(metrics.evaluate_day(ctx, values=values, today=TODAY), *(k for k in values if "proxy" in k))
            values["SKU:101|"+econ.METRICS[1]] = 0
            failed = metrics.evaluate_day(ctx, values=values, today=TODAY)
            self.assertTrue(failed["cells"][TOTAL+econ.TOTALS[1]]["reasons"])

    def test_proxy_4_rendered_group_requires_same_dated_cohort_and_rate(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            plan, values = proxy_plan(conn, intake=True)
            ctx = self.proxy(conn, plan)
            proof = group_projection(conn, values)
        rid = GROUP + econ.TOTALS[0]
        raw = {k: dict(values_by_date={DAY: v}) for k, v in values.items() if k.startswith("SKU:")}
        def render(**changes):
            cell = dict(source="native_reporting_group_v1", source_as_of_date=DAY,
                        aggregation_evidence={**proof, **changes})
            row = WebVitrinaContractRow(rid, 1, "GROUP", "GROUP:Clean", "", econ.TOTALS[0], "", "", "", "Clean",
                                        None, "number", {DAY: values[rid]}, {DAY: cell})
            projected, = metrics.apply_day_coverage([row], by_date={DAY: ctx}, today=TODAY, compact_operands=raw)
            return projected.presentation_by_date[DAY]
        info = render()
        self.assertEqual((info["completeness_state"], info["quality_label"]), ("complete", "Предварительно"))
        for change in (dict(eligible_nm_ids=[101]), dict(parameter_version="stale"), dict(buyout_rate=.90)):
            self.assertEqual(render(**change)["completeness_state"], "unknown_scope")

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
        # A group needs the dated funnel cohort. A real order outside that
        # cohort still contributes its weight to the store and its own group.
        missing_scope = self.check(meta, values)
        self.assertEqual(missing_scope["cells"][GROUP+"ctr"]["completeness_state"], "unknown_scope")
        self.accepted(missing_scope, TOTAL+"total_orderSum", "GROUP:Matte|weighted_price_seller_discounted")
        meta["sku_catalog_scopes"]["day_scopes"][DAY].update(
            working_nm_ids=[101, 102], applicable_nm_ids=[101, 102])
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

    def test_drr_keeps_orders_outside_campaigns(self):
        rows, proof = prod.campaign_response()
        meta = live({ev.ADS: rows, ev.ORDERS: prod.api(ids=[101, 104])}, members=(101, 104),
                    ordered=(101, 104), proof=proof)
        values = published(meta)
        for nm in (101, 104):
            values.update({f'SKU:{nm}|orderSum': 800, f'SKU:{nm}|orderCount': 2})
        values['SKU:101|ads_drr'] = 7/800
        for scope, amount in ((GROUP, 800), (TOTAL, 1600)):
            key = scope + 'ads_drr_total'
            values.update({scope + 'total_orderSum': amount, scope + 'total_ads_sum': 7, key: 7/amount})
            self.accepted(self.check(meta, values), key, scope + 'total_orderSum', scope + 'total_ads_sum')
            other = 1600 if amount == 800 else 800
            self.assertTrue(self.check(meta, {**values, key: 7/other})['cells'][key]['reasons'])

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
