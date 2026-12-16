"""Offline day_scopes and day_sources_v1 inputs captured in the 0242 synthetic examples."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import metric_day_completeness_smoke as fixture
from apps.ready_publication_fixture import save_ready_fixture
from apps.sheet_vitrina_v1_buyout_percent_smoke import _old_ready_snapshot_with_immature_buyout
from packages.application import metric_day_evidence as ev, metric_completeness as metrics
from packages.application.calculation_parameters_v4 import ProxyV4ParametersBlock
from packages.application.sheet_vitrina_v1_web_vitrina import SheetVitrinaV1WebVitrinaBlock
from packages.application.web_vitrina_window_read_context import window_read_context
from packages.application.web_vitrina_history_compiler import NativeDatedCompiler, digest
from packages.application.web_vitrina_history_store import HistoryStore
from packages.application.web_vitrina_compact_table import CELL_FIELDS
from packages.contracts.sheet_vitrina_v1 import SheetVitrinaV1TemporalSlot

DAY, TODAY = fixture.DAY, fixture.TODAY
# Frozen producer output. The checks below pass it through without remapping fields.
ROSTER = {'catalog_version': 'catalog-rev',
 'mode': 'unified',
 'fact_nm_ids': [101, 102, 103, 104],
 'visible_nm_ids': [101, 102, 103, 104],
 'working_nm_ids_by_date': {'2026-12-14': [101]},
 'group_membership_by_date': {'2026-12-14': {'101': 'Clean', '102': 'Matte', '104': 'Matte'}},
 'groups_by_date': {'2026-12-14': []},
 'legacy_closure_nm_ids': [],
 'buyout_confirmation_nm_ids': [],
 'unresolved_nm_ids_by_date': {'2026-12-14': []},
 'unknown_assortment_nm_ids_by_date': {'2026-12-14': []},
 'day_scopes': {'2026-12-14': {'business_date': '2026-12-14',
                               'candidate_nm_ids': [101, 102, 104],
                               'item_ids': {'101': 'product-101', '102': 'product-102', '104': 'product-104'},
                               'group_membership': {'101': 'Clean', '102': 'Matte', '104': 'Matte'},
                               'assortment_state': {'101': 'included', '102': 'pending', '104': 'excluded'},
                               'working_nm_ids': [101],
                               'pending_nm_ids': [102],
                               'unknown_assortment_nm_ids': [],
                               'unmapped_nm_ids': [],
                               'ordered_nm_ids': [102],
                               'applicable_nm_ids': [101, 102],
                               'auto_required_nm_ids': [102],
                               'auto_reconciliation_nm_ids': [101],
                               'auto_obligation': {'101': {'state': 'requires_reconciliation',
                                                           'reason': 'observation_coverage_unknown'},
                                                   '102': {'state': 'required', 'reason': 'positive_orders'},
                                                   '104': {'state': 'not_required',
                                                           'reason': 'outside_working_assortment'}},
                               'scope_version': 'sha256:0d25e17c8e8dc165b45c5ee3d1b8ad7419d68b9ceb145052c0b149a5821347a0'}},
 'approved_closure_families': [],
 'error': None}
ACTUAL = {'source_key': 'sales_funnel_history',
 'column_date': '2026-12-14',
 'source_as_of_date': '2026-12-14',
 'source_observed_at': '2026-12-15T05:00:00+04:00',
 'requested_nm_ids': [1235419785],
 'received_nm_ids': [1235419785],
 'missing_nm_ids': [],
 'response_complete': True,
 'fresh': True,
 'sku_values': {'orderCount': {'1235419785': 2},
                'orderSum': {'1235419785': 800},
                'openCount': {'1235419785': 12},
                'cartCount': {},
                'addToWishlistCount': {},
                'open_card_count': {'1235419785': 12}},
 'unpaired_order_ids': [],
 'preview': False,
 'version': 'sha256:b898675220abd06a57ef307189611ef49cdc30bba5cbed3a99ff59dbef61b917'}
TWO_SIZES = {'7': {'value': 5, 'origin': 'explicit_wb_row', 'activity_absent': False},
 '8': {'value': None,
       'origin': 'verified_absence',
       'activity_absent': True,
       'basis': 'explicit_zero',
       'version': 'v'}}


def envelope(inputs):
    return {"day_sources_v1": {DAY: inputs}}


def roster_scopes(public, mode="shadow"):
    return SimpleNamespace(public=lambda: public, facts=tuple(public["fact_nm_ids"]),
                           version=public["catalog_version"], mode=mode, error=None, settings_by_date={})


def observation(source, candidates, values):
    return dict(source_key=source, column_date=DAY, source_as_of_date=DAY, source_observed_at=fixture.FRESH,
                requested_nm_ids=candidates, received_nm_ids=candidates, missing_nm_ids=[], version="test-1",
                response_complete=True, fresh=True, preview=False, sku_values=values)


def finance_proof(receipt, amounts, outside=None):
    """Synthetic receipt for the dated contract, independent of the captured legacy data."""
    proof = dict(source_digest="test-report", contract_digest="test-contract",
                 outside=outside or {}, all=amounts)
    proof["digest"] = "sha256:" + digest(proof)
    receipt.update(day_reconciliation=proof, reconciled=True, source_digest=proof["source_digest"],
                   non_target_row_count=sum(r["operations"] for r in proof["outside"].values()),
                   pagination=dict(complete=True, pages=1, rrdid_start=0, rrdid_end=3, terminal_status=204))


def views(present):
    data = {"101": 3}
    if present:
        data["102"] = 7
    receipt = observation(ev.SELLER, [101, 102, 104], {"view_count": data})
    values = {f"SKU:{n}|view_count": data.get(str(n)) for n in [101, 102, 104]}
    receipt["calculations"] = {}
    for scope, members, value in (("TOTAL", [101, 102, 104], sum(data.values())), ("GROUP:Clean", [101], 3),
                                  ("GROUP:Matte", [102, 104], data.get("102"))):
        rid = scope + "|total_view_count"
        values[rid] = value
        receipt["calculations"][rid] = dict(value=value, covered_nm_ids=members, complete=True, column_date=DAY,
                                             origin="calculated", source_versions={ev.SELLER: "test-1"})
    return receipt, values


class DatedInputs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = fixture.directory_fixture.Directory()
        directory.setUp()
        cls.addClassCleanup(directory.doCleanups)
        cls.runtime = directory.rt
        cls.state = cls.runtime.load_current_state()

    def plan(self, scopes, metadata=None, statuses=()):
        return ev.plan_coverage(runtime=self.runtime, state=self.state, day=DAY, current_date=TODAY,
                                scopes=scopes, metadata=metadata, statuses=statuses)

    def test_dated_roster_missing_present_excluded_and_history_loss(self):
        public = deepcopy(ROSTER)
        scopes = roster_scopes(public)
        frozen = self.plan(scopes)[DAY]
        self.assertEqual(frozen["fact_nm_ids"], [101, 102, 104])
        self.assertEqual(frozen["members"], {"101": "in", "102": "new", "104": "out"})
        self.assertEqual(frozen["groups"]["101"], "Clean")
        proof = ev.Evidence(frozen)
        self.assertTrue(proof.known)
        self.assertEqual(proof.activity[102], "active")
        self.assertFalse(proof.orders_known)
        for present in (False, True):
            receipt, values = views(present)
            context = self.plan(scopes, envelope({ev.SELLER: receipt}))[DAY]
            result = metrics.evaluate_day(context, values=values, today=TODAY)
            self.assertEqual(result["scope_version"], public["day_scopes"][DAY]["scope_version"])
            cells = result["cells"]
            self.assertNotIn("SKU:103|view_count", cells)
            self.assertFalse(cells["SKU:104|view_count"]["required"])
            self.assertTrue(cells["SKU:102|view_count"]["required"])
            self.assertEqual(cells["GROUP:Clean|total_view_count"]["missing_nm_ids"], [])
            for scope in ("TOTAL", "GROUP:Matte"):
                cell = cells[scope + "|total_view_count"]
                self.assertEqual(cell["missing_nm_ids"], [] if present else [102])
                self.assertEqual(cell["missing_sku_count"], 0 if present else 1)
            self.assertFalse(result["parts"]["main"]["coverage_complete"])  # other sources absent
        public["day_scopes"][DAY]["unknown_assortment_nm_ids"] = [102]
        context = self.plan(scopes, envelope({ev.SELLER: receipt}))[DAY]
        result = metrics.evaluate_day(context, values=values, today=TODAY)
        self.assertEqual(result["cells"]["SKU:102|view_count"]["reasons"][0]["code"], "assortment_unknown")
        del public["day_scopes"][DAY]
        proof = ev.Evidence(self.plan(scopes)[DAY])
        self.assertFalse(proof.known)
        self.assertFalse(proof.catalog)  # no fallback to today's four IDs
        row = fixture.WebVitrinaContractRow("SKU:102|view_count", 1, "SKU", "SKU:102", "", "view_count",
            "", "", "", "Matte", 102, "number", {DAY: 7}, {DAY: dict(completeness_state="complete", missing_sku_count=0)})
        projected, = metrics.apply_day_coverage([row], by_date=self.plan(scopes), today=TODAY)
        self.assertEqual(projected.presentation_by_date[DAY]["completeness_state"], "unknown_scope")
        self.assertIsNone(projected.presentation_by_date[DAY]["missing_sku_count"])

    def test_source_mapping_and_loss_in_shadow(self):
        nm = fixture.CTR
        scopes = roster_scopes(dict(catalog_version="fixture", fact_nm_ids=[nm],
                                    group_membership_by_date={DAY: {str(nm): "Test"}}))
        raw = envelope({ev.ORDERS: ACTUAL})
        self.assertFalse(ev._receipt_issue(ev.ORDERS, ACTUAL, DAY, {nm}))
        status = SimpleNamespace(column_date=DAY, diagnostics=raw)
        plan = self.plan(scopes, statuses=[status])
        self.assertEqual(plan, self.plan(scopes, raw))
        self.assertEqual(plan, self.plan(scopes, dict(refresh_diagnostics=raw)))
        key = f"SKU:{nm}|orderCount"
        values = {key: 2, f"SKU:{nm}|orderSum": 800}
        result = metrics.evaluate_day(plan[DAY], values=values, today=TODAY)
        self.assertEqual(result["cells"][key]["completeness_state"], "complete")
        self.assertEqual(result["source_versions"][ev.ORDERS], ACTUAL["version"])
        for field in ("source_as_of_date", "source_observed_at", "requested_nm_ids", "received_nm_ids"):
            self.assertEqual(result["source_details"][ev.ORDERS][field], ACTUAL[field])
        for mode in ("legacy", "shadow", "unified"):
            scopes.mode = mode
            self.assertEqual(DAY in self.plan(scopes), mode == "unified")
            self.assertIn(DAY, self.plan(scopes, raw))
        scopes.mode = "shadow"
        self.assertIn(DAY, self.plan(roster_scopes(ROSTER)))
        for absent in (envelope({}), {"day_sources_v1": {}}, {"day_sources_v1": {TODAY: {ev.ORDERS: ACTUAL}}}):
            partial = metrics.evaluate_day(self.plan(scopes, absent)[DAY], values=values, today=TODAY)
            self.assertEqual(partial["cells"][key]["reasons"][0]["code"], "source_missing")
        for patch, code in ((dict(response_complete=False), "coverage_unknown"), (dict(fresh=False), "stale"),
                            (dict(preview=True), "coverage_unknown"), (dict(unpaired_order_ids=[nm]), "coverage_unknown"),
                            (dict(source_as_of_date=TODAY), "wrong_date"), (dict(version=""), "stale")):
            changed = dict(ACTUAL, reason="producer_warning", **patch)
            ctx = self.plan(scopes, envelope({ev.ORDERS: changed}))[DAY]
            result = metrics.evaluate_day(ctx, values=values, today=TODAY)
            self.assertEqual(result["cells"][key]["reasons"][0]["code"], code)
            self.assertEqual(result["source_details"][ev.ORDERS]["reason"], "producer_warning")
        conflict = envelope({ev.ORDERS: dict(ACTUAL, version="different")})
        self.assertEqual(ev.Evidence(self.plan(scopes, conflict, [status])[DAY]).issue(ev.ORDERS), "source_missing")
        failed = SimpleNamespace(column_date=DAY, diagnostics=raw, source_key=ev.ORDERS, kind="incomplete")
        self.assertEqual(ev.Evidence(self.plan(scopes, raw, [failed])[DAY]).issue(ev.ORDERS), "coverage_unknown")
        self.assertEqual(ev.Evidence(self.plan(scopes, envelope({}), [status])[DAY]).issue(ev.ORDERS), "source_missing")

    def test_d6_original_order_ids_and_report_weights(self):
        counts = {"101": 0, "102": 1, "104": 0}
        source = observation(ev.ORDERS, [101, 102, 104],
                             dict(orderCount=counts, orderSum={"101": 0, "102": 800, "104": 0}))
        values = {f"SKU:{nm}|orderCount": n for nm, n in counts.items()}
        total = "TOTAL|buyoutPercent"
        values.update({total: 0.6, "GROUP:Matte|buyoutPercent": 0.6, "GROUP:Clean|buyoutPercent": None,
                       "SKU:102|buyoutPercent": 0.6})
        result = {"102": fixture.observed(0.6, order_count=1)}

        def check(public=ROSTER, receipt=source, buyout=result):
            ctx = self.plan(roster_scopes(public), envelope({ev.ORDERS: receipt}))[DAY]
            due = metrics.evaluate_day(ctx, values=values, today=fixture.DUE, buyout=buyout)
            waiting = metrics.evaluate_day(ctx, values=values, today=TODAY)
            self.assertEqual(waiting["cells"][total]["completeness_state"], "waiting")
            self.assertEqual(waiting["parts"], due["parts"])
            return due["cells"]

        cells = check()
        for scope in (total, "SKU:102|buyoutPercent", "GROUP:Matte|buyoutPercent"):
            self.assertEqual(cells[scope]["completeness_state"], "complete", cells[scope])
            self.assertEqual(cells[scope]["received_nm_ids"], [102])
        self.assertEqual(cells["GROUP:Clean|buyoutPercent"]["required_nm_ids"], [])
        self.assertEqual(check(buyout={"102": fixture.observed(0.6, order_count=2)})[total]["missing_nm_ids"], [102])
        self.assertEqual(check(buyout={})[total]["reasons"][0]["code"], "buyout_missing")
        missing = deepcopy(ROSTER)
        del missing["day_scopes"][DAY]["ordered_nm_ids"]
        for public in (missing, dict(ROSTER, orders_complete_by_date={DAY: False})):
            self.assertEqual(check(public)[total]["reasons"][0]["code"], "orders_unknown")
        self.assertEqual(check(receipt=dict(source, response_complete=False))[total]["completeness_state"],
                         "unknown_scope")
        for rid in (total, "SKU:102|buyoutPercent", "GROUP:Matte|buyoutPercent"):
            values[rid] = 0
        self.assertEqual(check(buyout={"102": fixture.observed(0, order_count=1)})[total]["completeness_state"],
                         "complete")

    def test_qualified_zero_and_conflicting_evidence(self):
        source, values = views(True)
        key = "SKU:102|view_count"
        source["sku_values"]["view_count"]["102"] = values[key] = 0
        fact = dict(value=0, origin="unconfirmed", reason="source_missing")
        source["facts"] = {"102": {"view_count": fact}}

        def project():
            ctx = self.plan(roster_scopes(ROSTER), envelope({ev.SELLER: source}))[DAY]
            self.assertEqual(ctx["sources"][ev.SELLER]["facts"]["102"]["view_count"], fact)
            day = metrics.evaluate_day(ctx, values=values, today=TODAY)
            if fact.get("reason"):
                self.assertEqual(day["source_details"][ev.SELLER]["fact_reasons"][key], fact["reason"])
            return day["cells"]

        self.assertEqual(project()[key]["reasons"][0]["code"], "fact_missing")
        self.assertEqual(project()["TOTAL|total_view_count"]["missing_nm_ids"], [102])
        fact.update(origin="observed", reason=None)
        self.assertEqual(project()[key]["completeness_state"], "complete")
        for change in (dict(value=5), dict(version="stale"), dict(column_date=TODAY),
                       dict(source_key=ev.SEARCH), dict(nm_id=101), dict(fresh=False), dict(confirmed=False),
                       dict(received_nm_ids=[101])):
            changed = dict(source, facts={"102": {"view_count": dict(fact, **change)}})
            ctx = self.plan(roster_scopes(ROSTER), envelope({ev.SELLER: changed}))[DAY]
            self.assertEqual(ev.Evidence(ctx).issue(ev.SELLER), "coverage_unknown")

    def test_all_source_qualifiers_survive_dated_receipt(self):
        # Synthetic full evidence beyond the small raw response captured by 0242.
        rules = fixture.directory.day_rules(self.runtime, state=self.state, facilities=fixture.FACILITIES)
        members = [101, 102, 104]
        data, values = fixture.scenario(rules, members)
        public = dict(ROSTER, stock_request_by_date={DAY: dict(facility_ids=fixture.FACILITIES,
                                                              sizes_by_nm_id=data["sizes"])})
        # The local scenario uses one group for all three IDs.
        public = deepcopy(public)
        public["day_scopes"][DAY].update(group_membership=data["groups"], ordered_nm_ids=members)
        incoming = {}
        for source, detail in data["sources"].items():
            columns = {}
            for nm, row in detail["facts"].items():
                for key, fact in row.items():
                    if "value" in fact:
                        columns.setdefault(key, {})[nm] = fact["value"]
            incoming[source] = dict(observation(source, members, columns), facts=detail["facts"],
                                    calculations=detail.get("calculations", {}), version=detail["version"],
                                    reconciled=detail["reconciled"])
        finance = incoming[ev.FINANCE]
        amounts = {ev.STORAGE: 1}
        for key, column in finance["sku_values"].items():
            if key.startswith("fin_"):
                amounts[key] = sum(column.values())
                for scope in ("TOTAL", "GROUP:other"):
                    rid = scope + "|total_" + key
                    finance["calculations"][rid]["value"] = values[rid] = amounts[key]
        finance_proof(finance, amounts)
        ctx = self.plan(roster_scopes(public), envelope(incoming))[DAY]
        result = metrics.evaluate_day(ctx, values=values, today=TODAY)
        for part in result["parts"].values():
            self.assertTrue(part["coverage_complete"], part["reasons"])
        for key in ("cartToOrderConversion", "ctr", "price_seller_discounted", "ads_bid_search"):
            self.assertEqual(result["cells"][f"SKU:102|{key}"]["completeness_state"], "complete")
        del incoming[ev.ORDERS]["facts"]
        ctx = self.plan(roster_scopes(public), envelope(incoming))[DAY]
        cell = metrics.evaluate_day(ctx, values=values, today=TODAY)["cells"]["SKU:102|cartToOrderConversion"]
        self.assertEqual(cell["reasons"][0]["code"], "incomplete_calculation")

    def test_morning_cutoff_both_formats(self):
        for key in (ev.ORDERS, ev.ADS, ev.SELLER, ev.SEARCH):
            for at, expected in (("02:00:00+04:00", "stale"), ("04:59:59+04:00", "stale"),
                                 ("05:00:00+04:00", ""), ("01:00:00Z", ""), ("00:59:59Z", "stale")):
                when = TODAY + "T" + at
                incoming = dict(ACTUAL, source_key=key, source_observed_at=when)
                old = dict(fixture.receipt(key, [fixture.CTR]), source_fetched_at=when)
                for proof in (incoming, old):
                    self.assertEqual(ev._receipt_issue(key, proof, DAY, {fixture.CTR}), expected, (key, at))
                    self.assertEqual(ev._receipt_issue(key, dict(proof, fresh=False), DAY, {fixture.CTR}), "stale")

    def test_independent_order_list_and_all_channel_report(self):
        case = fixture.DayChecks()
        case.rules = fixture.directory.day_rules(self.runtime, state=self.state, facilities=fixture.FACILITIES)
        nm = fixture.A
        for d6 in (True, False):
            case.setUp()
            case.no_orders(nm, missing=True)
            case.values[f"SKU:{nm}|view_count"] = None
            case.ctx["orders"].pop(str(nm))
            case.ctx["orders_complete"] = d6
            case.ctx["orders"][str(fixture.B)] = 99
            for complete in (True, False):
                case.sources[ev.ORDERS]["complete"] = complete
                result = case.run_day()
                self.assertEqual(result["parts"]["main"]["coverage_complete"], complete)
                self.assertEqual(result["cells"]["TOTAL|total_view_count"]["missing_nm_ids"],
                                 [] if complete else [nm])
            del case.sources[ev.ORDERS]
            self.assertFalse(case.run_day()["parts"]["main"]["coverage_complete"])

    def blank_inputs(self):
        public = dict(ROSTER, stock_request_by_date={DAY: {"facility_ids": ["bykovo"],
                                                          "sizes_by_nm_id": {"101": [7]}}})
        orders = observation(ev.ORDERS, [101], {"orderCount": {}, "orderSum": {}})
        stocks = observation(ev.STOCK, [101], {ev.WB: {"101": 0}, fixture.MOS: {"101": 0}})
        stocks.update(source_observed_at=fixture.EVENING, latest_complete=True,
                      day_max={"101": 0}, day_coverage={"101": "complete"},
                      facilities={"bykovo": dict(latest_complete=True, day_max={"101": 0},
                          day_coverage={"101": "complete"}, pairs={"101": {
                              "7": dict(origin="explicit_wb_row", value=0, activity_absent=True)}})})
        seller, values = views(True)
        values["SKU:101|view_count"] = None
        del seller["sku_values"]["view_count"]["101"]
        inputs = {ev.SELLER: seller, ev.ORDERS: orders, ev.STOCK: stocks}
        return public, inputs, values

    def test_dated_blank_requires_proven_report_and_no_activity(self):
        public, inputs, values = self.blank_inputs()
        orders = inputs[ev.ORDERS]
        def missing():
            context = self.plan(roster_scopes(public), envelope(inputs))[DAY]
            result = metrics.evaluate_day(context, values=values, today=TODAY)
            return result["cells"]["TOTAL|total_view_count"]["missing_nm_ids"]
        self.assertEqual(missing(), [])
        for change in (dict(response_complete=False), dict(fresh=False), dict(received_nm_ids=[], missing_nm_ids=[101]),
                       dict(sku_values={}), dict(unpaired_order_ids=[101])):
            inputs[ev.ORDERS] = dict(orders, **change)
            self.assertEqual(missing(), [101])
        del inputs[ev.ORDERS]
        self.assertEqual(missing(), [101])

    def test_stock_snapshot_cannot_override_sku_evidence(self):
        public, inputs, values = self.blank_inputs()
        stocks = inputs[ev.STOCK]
        for metric in (ev.WB, fixture.MOS):
            for field, value in (("day_max", 5), ("day_coverage", "incomplete"), ("latest_complete", False)):
                with self.subTest(metric=metric, field=field):
                    original = {"value": 0, "origin": "observed", field: value}
                    stocks["facts"] = {"101": {metric: original}}
                    ctx = self.plan(roster_scopes(public), envelope(inputs))[DAY]
                    self.assertEqual(ctx["sources"][ev.STOCK]["facts"]["101"][metric], original)
                    self.assertEqual(ev.Evidence(ctx).issue(ev.STOCK), "coverage_unknown")
                    self.assertNotEqual(ev.Evidence(ctx).activity[101], "inactive")
                    day = metrics.evaluate_day(ctx, values=values, today=TODAY)
                    self.assertEqual(day["cells"]["TOTAL|total_view_count"]["missing_nm_ids"], [101])
        stocks["facts"] = {"101": {fixture.MOS: dict(value=0, origin="observed", day_max=0,
                                                     latest_complete=True, day_coverage="complete")}}
        context = self.plan(roster_scopes(public), envelope(inputs))[DAY]
        self.assertEqual(ev.Evidence(context).activity[101], "inactive")
        stocks["facts"]["101"][fixture.MOS].update(day_max=5, pairs=stocks["facilities"]["bykovo"].pop("pairs")["101"])
        context = self.plan(roster_scopes(public), envelope(inputs))[DAY]
        self.assertEqual(ev.Evidence(context).issue(ev.STOCK), "coverage_unknown")

    def test_mixed_fbs_pair_and_explicit_zero(self):
        nm = 101
        public = dict(ROSTER, stock_request_by_date={DAY: {"facility_ids": ["bykovo"],
                                                          "sizes_by_nm_id": {"101": [7, 8]}}})
        raw = observation(ev.STOCK, [nm], {})
        raw.update(source_observed_at=fixture.EVENING,
                   facilities={"bykovo": dict(latest_complete=True, pairs={"101": TWO_SIZES})})
        context = self.plan(roster_scopes(public), envelope({ev.STOCK: raw}))[DAY]
        proof = ev.Evidence(context)
        self.assertEqual(proof.activity[nm], "active")
        self.assertEqual(proof.quantity(nm, fixture.MOS), "verified_absence")
        self.assertFalse(ev.verified_pair(dict(TWO_SIZES["8"], warehouse_empty=True, independent_confirmation=False)))
        fact = proof.fact(ev.STOCK, nm, fixture.MOS)
        key = f"SKU:{nm}|{fixture.MOS}"
        for value in (None, 0, 5):
            fact["value"] = value
            result = metrics.evaluate_day(context, values={key: value}, today=TODAY)
            self.assertEqual(result["cells"][key]["missing_nm_ids"], [] if value is None else [nm])
        fact.update(value=0, pairs={str(size): dict(value=0, origin="explicit_wb_row", activity_absent=True)
                                    for size in (7, 8)})
        self.assertEqual(ev.Evidence(context).quantity(nm, fixture.MOS), "")
        del fact["pairs"]["8"]
        self.assertEqual(ev.Evidence(context).quantity(nm, fixture.MOS), "stock_unconfirmed")
        fact.update(value=None, pairs={"7": fixture.observed(5, requested=True, complete=True),
                    "8": dict(origin="verified_absence", value=None, requested=True, complete=True,
                              binding_unchanged=True, no_contradiction=True, previous="explicit_zero", warehouse_empty=False)})
        self.assertEqual(ev.Evidence(context).quantity(nm, fixture.MOS), "verified_absence")
        fact["value"] = 5
        self.assertEqual(ev.Evidence(context).quantity(nm, fixture.MOS), "stock_unconfirmed")

    def test_web_window_and_native_history_same_dated_coverage(self):
        ProxyV4ParametersBlock(runtime=self.runtime)
        receipt, values = views(False)
        meta = dict(sku_catalog_scopes=ROSTER, **envelope({ev.SELLER: receipt}))
        meta["metric_completeness_by_date"] = self.plan(roster_scopes(ROSTER), meta)
        rows = [[rid, rid, value] for rid, value in values.items()]
        seed = _old_ready_snapshot_with_immature_buyout(first_nm_id=101, second_nm_id=102)
        sheet = replace(seed.sheets[0], header=["label", "key", DAY], column_count=3,
                        rows=rows, row_count=len(rows), write_rect=f"A1:C{len(rows)+1}")
        plan = replace(seed, snapshot_id="dated-inputs-fixture", as_of_date=DAY, date_columns=[DAY],
                       temporal_slots=[SheetVitrinaV1TemporalSlot("yesterday_closed", DAY, DAY)],
                       sheets=[sheet, seed.sheets[1]], metadata=meta)
        save_ready_fixture(self.runtime, current_state=self.state, plan=plan, refreshed_at=TODAY + "T01:02:00Z")
        now = datetime.fromisoformat(fixture.FRESH)
        web = SheetVitrinaV1WebVitrinaBlock(runtime=self.runtime, now_factory=lambda: now)
        with window_read_context(self.runtime.db_path, runtime_dir=self.runtime.runtime_dir):
            compiler = NativeDatedCompiler(runtime=self.runtime, now=now, date_from=DAY, date_to=DAY)
            root = self.runtime.runtime_dir / "test-history"
            store = HistoryStore(root)
            vector = {"coverage": "complete_frozen_native_v1", "epoch": "test", "dates": {DAY: digest(meta)}}
            written = store.update(vector=vector, catalog=compiler.catalog, compile_day=compiler.compile,
                                   revalidate=lambda: vector)
            self.assertEqual(written["status"], "published")
            read = HistoryStore(root).read(date_from=DAY, date_to=DAY, scope="total", limit=512)
            history = {row["row_id"]: row["cells"][DAY] for row in read["rows"]}
            rid = "TOTAL|total_view_count"
            fields = ("completeness_state", "missing_sku_count", "quality_reason")
            expected = {k: history[rid][CELL_FIELDS.index(k)] for k in fields}
            self.assertEqual(expected["missing_sku_count"], 1)
            self.assertIn("102", expected["quality_reason"])
            for selected in (None, frozenset({rid})):
                contract = web.build(page_route="/sheet-vitrina-v1/vitrina", read_route="/v1/sheet-vitrina-v1/web-vitrina",
                                     date_from=DAY, date_to=DAY, output_row_ids=selected)
                row = next(row for row in contract.rows if row.row_id == rid)
                self.assertEqual({k: row.presentation_by_date[DAY][k] for k in fields}, expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
