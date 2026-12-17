"""Offline qualified examples. The unchanged 0242 receipts are exercised separately."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import metric_day_inputs_smoke as dated
from packages.application.ads_spend_presentation import REASONS, verified_presentation
from apps.metric_day_inputs_smoke import (
    DAY, TODAY, envelope, ev, finance_proof, fixture, metrics, observation, roster_scopes,
    TWO_SIZES, _old_ready_snapshot_with_immature_buyout,
)

N = fixture.CTR
NM = str(N)
SKU = "SKU:" + NM + "|"
EVENING = fixture.EVENING
MORNING = DAY + "T09:00:00+04:00"
WALLET = "buyer_wallet_price_rub"
SPP = "effective_nonwallet_discount"
DISCOUNTED = "price_seller_discounted"
CLICKS = "SKU:101|ads_clicks"
OMISSION = "SKU:104|ads_clicks"


def catalog(members=(N,), *, stock=False):
    group = {str(n): "Matte" if n == 104 else "Clean" for n in members}
    scope = dict(business_date=DAY, candidate_nm_ids=list(members), group_membership=group,
                 assortment_state={str(n): "excluded" if n == 104 else "included" for n in members},
                 ordered_nm_ids=[], auto_required_nm_ids=[] if stock else [members[0]],
                 scope_version="dated-scope")
    return dict(day_scopes={DAY: scope}, catalog_version="dated-catalog", fact_nm_ids=list(members),
                mode="unified")


def packet(public, sources, values, statuses=()):
    return dict(metadata=dict(sku_catalog_scopes=public, **envelope(sources)),
                values=values, statuses=list(statuses))


def inputs(case):
    return case["metadata"]["day_sources_v1"][DAY]


def calculation(value, versions, members=(N,)):
    return dict(value=value, origin="calculated", column_date=DAY, complete=True,
                covered_nm_ids=list(members), source_versions=versions)


def finance(explained=False):
    amounts = dict(fin_buyout_rub=100, fin_delivery_rub=4, fin_commission_wb_portal=10,
                   fin_acquiring_fee=3, fin_loyalty_rub=1)
    outside = dict(fin_buyout_rub=255, fin_delivery_rub=4, fin_commission_wb_portal=25.5,
                   fin_acquiring_fee=3, fin_loyalty_rub=1) if explained else {}
    storage = 4 if explained else 2
    report = observation(ev.FINANCE, [N], {})
    report.update(source_observed_at=TODAY + "T08:00:00Z", facts={NM: {}}, calculations={},
                  version="outside" if explained else "inside")
    totals = {key: value + outside.get(key, 0) for key, value in amounts.items()}
    totals[ev.STORAGE] = storage
    finance_proof(report, totals, {"99866376": dict(operations=1, amounts=outside)} if explained else {})
    values = {}
    for key, amount in amounts.items():
        report["facts"][NM][key] = fixture.observed(amount, version=report["version"])
        values[SKU + key] = amount
        for scope in ("TOTAL", "GROUP:Clean"):
            values[scope + "|total_" + key] = amount
    values["TOTAL|" + ev.STORAGE] = storage
    report["calculations"] = {rid: calculation(value, {ev.FINANCE: report["version"]})
                              for rid, value in values.items() if not rid.startswith("SKU:")}
    return packet(catalog(), {ev.FINANCE: report}, values)


def stock(mixed=False):
    public = catalog(stock=True)
    public["stock_request_by_date"] = {DAY: dict(facility_ids=fixture.FACILITIES, sizes_by_nm_id={NM: [7, 8]},
        facilities={"bykovo": dict(seller_warehouse_id=1), "orenburg": dict(seller_warehouse_id=2)})}
    wb = observation(ev.STOCK, [N], {})
    fbs = observation(ev.FBS, [N], {})
    wb.update(source_observed_at=EVENING, version="wb", fbs_version="fbs", facts={NM: {ev.WB:
        fixture.observed(12, observed_at=EVENING, latest_complete=True, day_max=12, day_coverage="complete")}},
        metrics={ev.WB: {NM: 12}})
    fbs.update(source_observed_at=EVENING, version="fbs", facilities={}, facts={NM: {}}, metrics={},
               missing_nm_ids=[N] if mixed else [])
    values = {SKU + ev.WB: 12}
    for index, fid in enumerate(fixture.FACILITIES, 1):
        absent = mixed and index == 1
        q = None if absent else 0
        key = ev.inventory_planning_facility_metric_key(fid)
        pairs = deepcopy(TWO_SIZES) if absent else {str(s): dict(value=0, origin="explicit_wb_row",
                                                                  activity_absent=True) for s in (7, 8)}
        fbs["facilities"][fid] = dict(seller_warehouse_id=index, mapping_id="map-" + fid,
            source_observed_at=EVENING, pairs={NM: pairs}, skus={NM: q}, unknown_nm_ids=[])
        fbs["facts"][NM][key] = dict(value=q, origin="verified_absence" if absent else "observed",
            observed_at=EVENING, latest_complete=True, day_max=5 if absent else 0, day_coverage="complete")
        fbs["metrics"][key] = {NM: q}
        values[SKU + key] = q
    for r, key, value, versions in ((wb, "stock_total", 12, {ev.STOCK: "wb", ev.FBS: "fbs"}),
                                    (fbs, fixture.INVENTORY_FBS_TOTAL_KEY, 0, {ev.FBS: "fbs"})):
        if not mixed:
            r["facts"][NM][key] = calculation(value, versions)
        values[SKU + key] = None if mixed else value
    return packet(public, {ev.STOCK: wb, ev.FBS: fbs}, values)


def prices():
    prices = observation(ev.PRICE, [N], {DISCOUNTED: {NM: 500}})
    buyer = observation(ev.BUYER, [N], {WALLET: {NM: 360}, SPP: {NM: 0.2}})
    prices.update(source_observed_at=EVENING, facts={NM: {DISCOUNTED:
        fixture.observed(500, latest_valid=True, observed_at=EVENING)}})
    buyer.update(source_observed_at=EVENING, metric_times={NM: {WALLET: EVENING, SPP: MORNING}},
        facts={NM: {WALLET: fixture.observed(360, observed_at=EVENING, latest_valid=True,
                                               authenticated=True, same_pair=True),
                    SPP: dict(value=0.2, source_value=0.2, origin="value", observed_at=MORNING,
                              source_observed_at=EVENING, latest_valid=True, authenticated=True,
                              seller_at=DAY + "T09:05:00+04:00")}})
    return packet(catalog(), {ev.PRICE: prices, ev.BUYER: buyer},
                  {SKU + DISCOUNTED: 500, SKU + WALLET: 360, SKU + SPP: 0.2})


def advertising():
    public = catalog((101, 104))
    receipt = observation(ev.ADS, [101, 104], {"ads_clicks": {"101": 3}})
    batch = dict(source_date=DAY, expected_campaign_ids=[5, 6], returned_campaign_ids=[5],
                 missing_campaign_ids=[6], digest="attempt-1", status="returned", source_observed_at=fixture.FRESH)
    attempt = dict(source_date=DAY, batch_count=1, batches=[batch], expected_campaign_ids=[5, 6],
                   attempted_campaign_ids=[5, 6], returned_campaign_ids=[5], observed_campaign_ids=[5],
                   missing_campaign_ids=[6], unresolved_campaign_ids=[6], missing_from_received_batches_campaign_ids=[6])
    campaign = dict(all_outside=True, active=False, spend=0, reconciled=True, campaign_ids=[6],
                    campaign_nm_ids=[104], activity_version="activity", column_date=DAY,
                    scope_version="dated-scope", campaign_roster_version="roster")
    receipt.update(catalog_version="dated-catalog", scope_version="dated-scope", valid_response=True,
                   observation_version="observe", verification_version="verified", campaign_roster_version="roster",
                   campaign_activity_versions={"6": "activity"}, received_nm_ids=[101], missing_nm_ids=[104],
                   expected_campaign_ids=[5, 6], returned_campaign_ids=[5], omitted_campaign_ids=[6],
                   attempt=attempt, facts={"104": {"campaign": campaign}}, calculations={})
    values = {CLICKS: 3, OMISSION: None, "GROUP:Matte|total_ads_clicks": None}
    for group, members in (("TOTAL", [101, 104]), ("GROUP:Clean", [101])):
        rid = group + "|total_ads_clicks"
        values[rid] = 3
        receipt["calculations"][rid] = calculation(3, {ev.ADS: receipt["version"]}, members)
    return packet(public, {ev.ADS: receipt}, values,
                  [dict(source_key=ev.ADS, column_date=DAY, kind="incomplete", diagnostics={})])


def evaluate(case):
    public = case["metadata"]["sku_catalog_scopes"]
    ctx = dated.DatedInputs().plan(roster_scopes(public, "unified"), case["metadata"],
                             [SimpleNamespace(**s) for s in case["statuses"]])[DAY]
    return ctx, metrics.evaluate_day(ctx, today=TODAY, values=case["values"])


class Transfer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dated.DatedInputs.setUpClass()
        cls.addClassCleanup(dated.DatedInputs.doClassCleanups)

    def test_finance_ordinary_and_explained_outside(self):
        for explained in (False, True):
            case = finance(explained)
            result = evaluate(case)[1]
            self.assertTrue(result["parts"]["finance"]["coverage_complete"], result["parts"]["finance"])
            self.assertFalse(result["parts"]["main"]["coverage_complete"])
            self.assertEqual(result["cells"]["TOTAL|total_fin_buyout_rub"]["received_nm_ids"], [N])
            baseline = result["parts"]["main"]
            for change in (
                lambda r: r.update(reconciled=False), lambda r: r.pop("day_reconciliation"),
                lambda r: r["pagination"].update(complete=False), lambda r: r.update(non_target_row_count=99),
                lambda r: r["day_reconciliation"]["all"].update(fin_buyout_rub=100.01),
                lambda r: r["facts"][NM]["fin_buyout_rub"].update(value=100.01),
                lambda r: r["facts"][NM]["fin_buyout_rub"].update(version="stale"),
                lambda r: r["calculations"]["TOTAL|fin_storage_fee_total"].update(value=2.01),
                lambda r: r["calculations"]["GROUP:Clean|total_fin_buyout_rub"].update(source_versions={}),
                lambda r: r.update(source_digest="different"),
            ):
                broken = deepcopy(case)
                change(inputs(broken)[ev.FINANCE])
                parts = evaluate(broken)[1]["parts"]
                self.assertFalse(parts["finance"]["coverage_complete"])
                self.assertEqual(parts["main"], baseline)

    def test_separate_stocks_and_known_absent_size(self):
        for mixed in (False, True):
            case = stock(mixed)
            ctx, result = evaluate(case)
            proof = ev.Evidence(ctx)
            self.assertEqual(proof.quantity(N, ev.WB), "")
            self.assertEqual(proof.quantity(N, fixture.ORE), "")
            self.assertEqual(proof.quantity(N, fixture.MOS), "verified_absence" if mixed else "")
            for rid in case["values"]:
                self.assertEqual(result["cells"][rid]["completeness_state"], "complete", result["cells"][rid])
            self.assertEqual(result["cells"][SKU + fixture.MOS]["sources"], [ev.FBS])
            self.assertEqual(result["source_versions"], {ev.STOCK: "wb", ev.FBS: "fbs"})
            if mixed:
                wb = inputs(case)[ev.STOCK]
                wb["facts"][NM][ev.WB].update(value=0, day_max=0)
                wb["metrics"][ev.WB][NM] = case["values"][SKU + ev.WB] = 0
                self.assertEqual(ev.Evidence(evaluate(case)[0]).activity[N], "active")
                for value in (0, 5):
                    for key in (fixture.MOS, fixture.INVENTORY_FBS_TOTAL_KEY, "stock_total"):
                        case["values"][SKU + key] = value
                        self.assertEqual(evaluate(case)[1]["cells"][SKU + key]["missing_nm_ids"], [N])
                        case["values"][SKU + key] = None

    def test_wrong_stock_scope_and_lost_answers(self):
        for change in (
            lambda s: s[ev.STOCK].update(fbs_version="old"), lambda s: s.pop(ev.FBS),
            lambda s: s[ev.FBS].update(source_as_of_date=TODAY), lambda s: s[ev.FBS].update(response_complete=False),
            lambda s: s[ev.FBS]["facilities"].pop("orenburg"),
            lambda s: s[ev.FBS]["facilities"]["bykovo"].update(seller_warehouse_id=2),
            lambda s: s[ev.FBS]["facilities"]["bykovo"]["pairs"][NM].pop("8"),
            lambda s: s[ev.FBS]["facts"][NM][fixture.MOS].update(latest_complete=False),
            lambda s: s[ev.FBS]["facts"][NM][fixture.MOS].update(observed_at=DAY + "T23:00:00+04:00"),
            lambda s: s[ev.FBS]["facts"][NM][fixture.MOS].update(origin="unconfirmed"),
        ):
            case = stock()
            change(inputs(case))
            cells = evaluate(case)[1]["cells"]
            self.assertEqual(cells[SKU + ev.WB]["completeness_state"], "complete")
            self.assertNotEqual(cells[SKU + fixture.MOS]["completeness_state"], "complete")
            self.assertNotEqual(cells[SKU + "stock_total"]["completeness_state"], "complete")
        case = stock()
        del case["metadata"]["sku_catalog_scopes"]["stock_request_by_date"]
        self.assertFalse(ev.Evidence(evaluate(case)[0]).facilities)

    def test_independent_prices_and_pair(self):
        case = prices()
        ctx, result = evaluate(case)
        self.assertEqual(result["source_details"][ev.BUYER]["source_observed_at"], EVENING)
        self.assertEqual(ev.Evidence(ctx).fact(ev.BUYER, N, SPP)["observed_at"], MORNING)
        for key in (WALLET, SPP, DISCOUNTED):
            self.assertEqual(result["cells"][SKU + key]["completeness_state"], "complete")
        for change in (dict(seller_at=DAY + "T09:05:01+04:00"), dict(seller_at=fixture.FRESH),
                       dict(authenticated=False), dict(latest_valid=False), dict(observed_at=EVENING),
                       dict(same_pair=False), dict(version="old"), dict(observed_at=None)):
            bad = deepcopy(case)
            inputs(bad)[ev.BUYER]["facts"][NM][SPP].update(change)
            cells = evaluate(bad)[1]["cells"]
            self.assertEqual(cells[SKU + SPP]["missing_nm_ids"], [N])
            for key in (WALLET, DISCOUNTED):
                self.assertEqual(cells[SKU + key]["completeness_state"], "complete")
        buyer = inputs(case)[ev.BUYER]
        buyer["facts"][NM][WALLET]["same_pair"] = False
        self.assertEqual(evaluate(case)[1]["cells"][SKU + SPP]["completeness_state"], "complete")
        self.assertEqual(evaluate(case)[1]["cells"][SKU + WALLET]["missing_nm_ids"], [N])
        for origin, state in (("verified_zero", "complete"), ("unconfirmed", "partial"), ("filled", "partial")):
            buyer["facts"][NM][SPP].update(value=0, source_value=0, origin=origin)
            buyer["sku_values"][SPP][NM] = case["values"][SKU + SPP] = 0
            self.assertEqual(evaluate(case)[1]["cells"][SKU + SPP]["completeness_state"], state)

    def test_partial_transport_qualified_only_on_exact_exclusion(self):
        case = advertising()
        ctx, result = evaluate(case)
        self.assertEqual(result["source_details"][ev.ADS]["status_kind"], "incomplete")
        self.assertEqual(result["source_details"][ev.ADS]["attempt"]["unresolved_campaign_ids"], [6])
        for rid in case["values"]:
            self.assertEqual(result["cells"][rid]["completeness_state"], "complete", result["cells"][rid])
        self.assertFalse(result["cells"][OMISSION]["required"])
        self.assertEqual(result["cells"]["TOTAL|total_ads_clicks"]["received_nm_ids"], [101])
        for change in (dict(active=True), dict(all_outside=False), dict(spend=0.01), dict(reconciled=False),
                       dict(campaign_ids=[5]), dict(campaign_nm_ids=[104, 101]), dict(activity_version="old"),
                       dict(column_date=TODAY), dict(scope_version="old")):
            broken = deepcopy(case)
            inputs(broken)[ev.ADS]["facts"]["104"]["campaign"].update(change)
            self.assertNotEqual(evaluate(broken)[1]["cells"][OMISSION]["completeness_state"], "complete")
        for change in (
            lambda r: r["attempt"]["batches"].clear(), lambda r: r["attempt"].update(response_error_campaign_ids=[6]),
            lambda r: r["attempt"]["batches"][0].update(status="lost"),
            lambda r: r["attempt"].update(unresolved_campaign_ids=[6, 7]), lambda r: r.update(scope_version="old"),
            lambda r: r["facts"].pop("104"), lambda r: r.update(fresh=False), lambda r: r.update(response_complete=False),
            lambda r: r.update(source_observed_at=TODAY + "T04:59:59+04:00"),
        ):
            broken = deepcopy(case)
            change(inputs(broken)[ev.ADS])
            for rid in (CLICKS, OMISSION):
                self.assertNotEqual(evaluate(broken)[1]["cells"][rid]["completeness_state"], "complete")
        case["statuses"][0]["kind"] = "error"
        self.assertNotEqual(evaluate(case)[1]["cells"][CLICKS]["completeness_state"], "complete")

    def test_exception_does_not_clear_a_different_gap(self):
        case = advertising()
        del inputs(case)[ev.ADS]["sku_values"]["ads_clicks"]["101"]
        case["values"][CLICKS] = None
        cells = evaluate(case)[1]["cells"]
        self.assertEqual(cells["TOTAL|total_ads_clicks"]["missing_nm_ids"], [101])
        self.assertEqual(cells[OMISSION]["missing_nm_ids"], [])
        for warning in (dict(response_error_campaign_ids=[6]), dict(unresolved_campaign_ids=[6, 7])):
            case = advertising()
            case["statuses"][0]["diagnostics"] = warning
            self.assertNotEqual(evaluate(case)[1]["cells"][CLICKS]["completeness_state"], "complete")
        case = advertising()
        case["values"][OMISSION] = 0
        self.assertEqual(evaluate(case)[1]["cells"][OMISSION]["missing_nm_ids"], [104])

    def test_freeze_detects_same_version_changed_after_attachment(self):
        case = prices()
        seed = _old_ready_snapshot_with_immature_buyout(first_nm_id=101, second_nm_id=104)
        args = dict(runtime=dated.DatedInputs.runtime, state=dated.DatedInputs.state,
                    scopes=roster_scopes(case["metadata"]["sku_catalog_scopes"]), day=DAY,
                    current_date=TODAY, statuses=[])
        early = ev.finalize_day_coverage(replace(seed, metadata=case["metadata"]), **args)
        buyer = inputs(case)[ev.BUYER]
        buyer["facts"][NM][WALLET]["value"] = buyer["sku_values"][WALLET][NM] = 390
        def evidence(plan):
            return ev.Evidence(plan.metadata["metric_completeness_by_date"][DAY])
        self.assertEqual(evidence(early).fact(ev.BUYER, N, WALLET)["value"], 360)
        self.assertEqual(evidence(ev.finalize_day_coverage(early, **args)).issue(ev.BUYER), "version_conflict")
        buyer["version"] = "replacement"
        self.assertEqual(evidence(ev.finalize_day_coverage(early, **args)).fact(ev.BUYER, N, WALLET)["value"], 390)

    def test_no_economics_gap_only_when_other_inputs_confirmed(self):
        case = advertising()
        orders = observation(ev.ORDERS, [101, 104], dict(orderCount={"104": 0}, orderSum={"104": 0}))
        inputs(case).update({ev.ORDERS: orders, "own_product_capital": observation("own_product_capital", [101, 104], {})})
        case["values"].update({"SKU:104|orderCount": 0, "SKU:104|orderSum": 0})
        economic = ["SKU:104|" + k for k in ("proxy_profit_4_rub", "proxy_margin_4_pct", "proxy_margin_per_unit_rub")]
        cells = evaluate(case)[1]["cells"]
        for rid in economic:
            self.assertEqual(cells[rid]["completeness_state"], "complete", cells[rid])
            self.assertFalse(cells[rid]["required"])
        for key in (ev.ORDERS, "own_product_capital"):
            broken = deepcopy(case)
            del inputs(broken)[key]
            self.assertNotEqual(evaluate(broken)[1]["cells"][economic[0]]["completeness_state"], "complete")

    def test_preserve_verified_spend_contradictions(self):
        case = advertising()
        inputs(case)[ev.ADS]["sku_values"]["ads_sum"] = {"101": 7}
        ctx, _ = evaluate(case)
        row = fixture.WebVitrinaContractRow("SKU:101|ads_sum", 1, "SKU", "SKU:101", "", "ads_sum",
            "", "", "", "Clean", 101, "number", {DAY: 7}, {DAY: dict(source="ads_partial_observed_v1",
                source_as_of_date=DAY, quality_state="partial", completeness_state="unknown_scope")})
        for code, reason in REASONS.items():
            rows = verified_presentation([row], {DAY: {"101": SimpleNamespace(status=code)}})
            full, = metrics.apply_day_coverage(rows, by_date={DAY: ctx}, today=TODAY)
            info = full.presentation_by_date[DAY]
            self.assertIn(reason, info["quality_reason"])
            self.assertEqual(info["quality_state"], "partial")
            self.assertNotEqual(info["completeness_state"], "complete")

    def test_transport_conflict_does_not_disappear_after_binding(self):
        for change in (dict(status="lost"), dict(source_observed_at=TODAY + "T02:00:00+04:00"),
                       dict(expected_campaign_ids=[5]), dict(digest="another")):
            case = advertising()
            transport = deepcopy(inputs(case)[ev.ADS]["attempt"])
            case["statuses"][0]["diagnostics"] = transport
            self.assertEqual(evaluate(case)[1]["cells"][CLICKS]["completeness_state"], "complete")
            transport["batches"][0].update(change)
            for rid in (CLICKS, OMISSION):
                self.assertNotEqual(evaluate(case)[1]["cells"][rid]["completeness_state"], "complete")

    def test_partial_ads_status_counts_describe_same_ids(self):
        case = advertising()
        status = case["statuses"][0]
        status.update(requested_count=2, covered_count=1, missing_nm_ids=[104])
        self.assertEqual(evaluate(case)[1]["cells"][CLICKS]["completeness_state"], "complete")
        for requested, covered in ((3, 2), (2, 2), (3, 1), (2, True)):
            status.update(requested_count=requested, covered_count=covered)
            ctx, result = evaluate(case)
            self.assertFalse(ev.Evidence(ctx).ad_exclusions)
            self.assertNotEqual(result["cells"][CLICKS]["completeness_state"], "complete")

    def test_finance_needs_terminal_204(self):
        case = finance()
        inputs(case)[ev.FINANCE]["pagination"]["terminal_status"] = 200
        self.assertFalse(evaluate(case)[1]["parts"]["finance"]["coverage_complete"])

    def test_stock_plan_copies_must_match_final_request(self):
        for source in (ev.STOCK, ev.FBS):
            for change in (dict(column_date=TODAY), dict(catalog_version="old"), dict(scope_version="old"),
                           dict(facilities={"bykovo": dict(seller_warehouse_id=9)}), dict(sizes_by_nm_id={NM: [8]})):
                case = stock()
                request = deepcopy(case["metadata"]["sku_catalog_scopes"]["stock_request_by_date"][DAY])
                request.update(column_date=DAY, catalog_version="dated-catalog", scope_version="dated-scope")
                inputs(case)[source]["request"] = request
                self.assertEqual(evaluate(case)[1]["cells"][SKU + fixture.MOS]["completeness_state"], "complete")
                request.update(change)
                self.assertNotEqual(evaluate(case)[1]["cells"][SKU + fixture.MOS]["completeness_state"], "complete")

    def test_late_binding_version_collision_and_final_roster(self):
        case = advertising()
        raw = deepcopy(inputs(case)[ev.ADS])
        del raw["facts"]
        raw["version"] = "before"
        public = case["metadata"]["sku_catalog_scopes"]
        status = SimpleNamespace(**case["statuses"][0])
        status.diagnostics = envelope({ev.ADS: raw})
        args = dict(runtime=dated.DatedInputs.runtime, state=dated.DatedInputs.state, scopes=roster_scopes(public),
                    day=DAY, current_date=TODAY, statuses=[status])
        seed = _old_ready_snapshot_with_immature_buyout(first_nm_id=101, second_nm_id=104)
        early = ev.finalize_day_coverage(replace(seed, metadata=dict(sku_catalog_scopes=public)), **args)
        def checked(plan):
            ctx = plan.metadata["metric_completeness_by_date"][DAY]
            return metrics.evaluate_day(ctx, values=case["values"], today=TODAY)["cells"][CLICKS]
        self.assertNotEqual(checked(early)["completeness_state"], "complete")
        final = replace(early, metadata={**early.metadata, **case["metadata"]})
        self.assertEqual(checked(ev.finalize_day_coverage(final, **args))["completeness_state"], "complete")
        raw["version"] = inputs(case)[ev.ADS]["version"]
        self.assertNotEqual(checked(ev.finalize_day_coverage(final, **args))["completeness_state"], "complete")
        raw["version"] = "before"
        public["day_scopes"][DAY]["assortment_state"]["104"] = "included"
        self.assertNotEqual(checked(ev.finalize_day_coverage(final, **args))["completeness_state"], "complete")


if __name__ == "__main__":
    unittest.main(verbosity=2)
