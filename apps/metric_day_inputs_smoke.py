"""Offline day_scopes and day_sources_v1 inputs captured in the 0242 synthetic examples."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import day_sources_smoke as producer, metric_day_completeness_smoke as fixture
from apps.ready_publication_fixture import save_ready_fixture
from apps.sheet_vitrina_v1_buyout_percent_smoke import _old_ready_snapshot_with_immature_buyout
from packages.application import metric_day_evidence as ev, metric_completeness as metrics
from packages.application.calculation_parameters_v4 import ProxyV4ParametersBlock
from packages.application.sheet_vitrina_v1_live_plan import SheetVitrinaV1LivePlanBlock
from packages.application.sheet_vitrina_v1_weighted_seller_price import index_daily_order_price, observed_order_price
from packages.application.sheet_vitrina_v1_web_vitrina import SheetVitrinaV1WebVitrinaBlock
from packages.application.web_vitrina_window_read_context import window_read_context
from packages.application.web_vitrina_history_compiler import NativeDatedCompiler, digest
from packages.application.web_vitrina_history_store import HistoryStore
from packages.application.web_vitrina_compact_table import CELL_FIELDS
from packages.contracts.sales_funnel_history_block import (
    ObservedSalesFunnelHistorySuccess, SalesFunnelHistoryEnvelope, SalesFunnelHistoryItem,
)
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

    def order_case(self, *, inactive=False, ordered=False):
        # 101 and the new 102 carry real money. Duo is outside the working
        # assortment. Both Clean omissions stay unresolved until proven idle.
        a, b, duo = fixture.A, fixture.B, fixture.DUO
        candidates = (101, 102, a, b, duo)
        settings = {n: dict(in_assortment=None if n == 102 else n != duo,
                            assortment_state="pending" if n == 102 else "excluded" if n == duo else "included",
                            product_type="Matte" if n == 102 else "Clean") for n in candidates}
        roster = fixture.CycleCatalogScopes("catalog-v1", "unified", candidates, (101,), {DAY: (101, a, b)},
            (), (), {DAY: settings}, {DAY: ()}, tuple(dict(nm_id=n) for n in candidates))
        counts = {101: 2, 102: 1}
        amounts = {101: 800, 102: 700}
        if ordered:
            counts[duo], amounts[duo] = 1, 469
        def observation(value):
            return dict(known=True, row_present=value is not None, value=value, verified_absence=value is None,
                        day_coverage="complete", business_date=DAY)
        observations = {n: dict(orders=observation(counts.get(n))) for n in candidates}
        if inactive:
            for n in (a, b):
                observations[n].update(wb_stock=observation(0), fbs_stock=observation(None))
        public = roster.public({DAY: observations})
        payload = producer.api(ids=candidates)
        payload["items"] = [dict(date=DAY, nm_id=n, metric=key, value=column[n])
                            for key, column in (("orderCount", counts), ("orderSum", amounts)) for n in column]
        payload["count"] = len(payload["items"])
        report = producer.receipt(ev.ORDERS, payload, candidates)
        self.assertTrue(report["response_complete"])
        values = {f"SKU:{n}|{field}": column.get(n) for n in candidates
                  for field, column in (("orderCount", counts), ("orderSum", amounts))}
        for name, members in (("TOTAL", candidates), ("GROUP:Clean", (101, a, b, duo)), ("GROUP:Matte", (102,))):
            qty = sum(counts[n] for n in members if n in counts)
            rub = sum(amounts[n] for n in members if n in amounts)
            values.update({name+"|total_orderCount": qty, name+"|total_orderSum": rub,
                           name+"|weighted_price_seller_discounted": rub / qty})
        return public, report, values

    def test_omitted_order_pair_scoped_weights_and_real_outside_order(self):
        a, b, duo = fixture.A, fixture.B, fixture.DUO
        for inactive, ordered in ((False, False), (True, False), (True, True)):
            public, report, values = self.order_case(inactive=inactive, ordered=ordered)
            ctx = self.plan(roster_scopes(public), envelope({ev.ORDERS: report}))[DAY]
            proof = ev.Evidence(ctx)
            self.assertEqual(proof.orders_known, inactive)
            self.assertEqual(proof.issue(ev.ORDERS, duo), "" if ordered else "not_covered")
            self.assertEqual(proof.fact(ev.ORDERS, duo, "orderSum").get("value"), 469 if ordered else None)
            result = metrics.evaluate_day(ctx, values=values, today=TODAY)
            cells = result["cells"]
            self.assertEqual(values["TOTAL|total_orderSum"], 1969 if ordered else 1500)
            self.assertEqual(values["TOTAL|total_orderCount"], 4 if ordered else 3)
            for key in ("total_orderCount", "total_orderSum", "weighted_price_seller_discounted"):
                self.assertEqual(cells["GROUP:Matte|"+key]["completeness_state"], "complete")
                for name in ("TOTAL", "GROUP:Clean"):
                    cell = cells[name+"|"+key]
                    self.assertEqual(cell["missing_nm_ids"], [] if inactive else [a, b])
                    self.assertEqual(cell["missing_sku_count"], 0 if inactive else 2)
                    self.assertEqual(duo in cell["received_nm_ids"], ordered)
            for key in ("orderCount", "orderSum"):
                self.assertEqual(cells[f"SKU:{duo}|{key}"]["required"], ordered)
            if inactive:
                buyout = {n: fixture.observed(.5, order_count=w) for n, w in proof.orders.items()}
                due = dict(values, **{f"SKU:{n}|buyoutPercent": .5 for n in buyout})
                due["TOTAL|buyoutPercent"] = .5
                full = metrics.evaluate_day(ctx, values=due, today=fixture.DUE, buyout=buyout)
                self.assertEqual(full["parts"], result["parts"])
                self.assertEqual(full["cells"]["TOTAL|buyoutPercent"]["completeness_state"], "complete")
            if ordered:
                for key, previous in (("total_orderCount", 3), ("total_orderSum", 1500),
                                      ("weighted_price_seller_discounted", 500)):
                    rid = "TOTAL|"+key
                    wrong = metrics.evaluate_day(ctx, values={**values, rid: previous}, today=TODAY)
                    self.assertEqual(wrong["cells"][rid]["reasons"][0]["code"], "different_value")

    def test_order_price_index_does_not_treat_a_cart_as_an_order_operand(self):
        duo = fixture.DUO
        pair = [("orderCount", 1), ("orderSum", 469)]
        key = "weighted_price_seller_discounted"
        slot = SheetVitrinaV1TemporalSlot("yesterday_closed", "closed", DAY)
        for extra, inactive, price, state in (
            ([], True, 500, "complete"), ([], False, 500, "partial"),
            (pair[:1], True, None, "unknown_scope"), (pair[1:], True, None, "unknown_scope"),
            (pair + [("orderSum", 470)], True, None, "unknown_scope"),
            (pair, True, 492.25, "complete"),
        ):
            with self.subTest(extra=extra, inactive=inactive):
                public, _, values = self.order_case(inactive=inactive, ordered=len(extra) >= 2)
                members = public["fact_nm_ids"]
                config = [producer.ConfigV2Item(n, True, str(n), public["group_membership_by_date"][DAY][str(n)], i)
                          for i, n in enumerate(members)]
                items = [SalesFunnelHistoryItem(DAY, n, field, values[f"SKU:{n}|{field}"])
                         for n in (101, 102) for field in ("orderCount", "orderSum")]
                items.extend(SalesFunnelHistoryItem(DAY, duo, k, v) for k, v in [("cartCount", 2)] + extra)
                payload = ObservedSalesFunnelHistorySuccess("success", DAY, DAY, len(items), items,
                                                            producer.api(ids=members)["diagnostics"])
                block = SheetVitrinaV1LivePlanBlock(self.runtime, now_factory=lambda: producer.PIN,
                    sales_funnel_history_block=SimpleNamespace(execute=lambda request: SalesFunnelHistoryEnvelope(payload)))
                loaded = block._load_live_sources(config, [slot], None, source_keys={ev.ORDERS})
                lookup = loaded.slot_lookups[slot.slot_key]
                self.assertEqual(lookup.history_lookup[duo]["cartCount"], 2)
                self.assertEqual(lookup.order_price_lookup, index_daily_order_price(payload, DAY))
                self.assertEqual(duo in lookup.order_price_lookup, bool(extra))
                _, _, invalid = observed_order_price(lookup.order_price_lookup, members)
                self.assertEqual(invalid, [duo] if price is None else [])
                value = producer.metrics_for(lookup, [(key, "TOTAL", key)], config).resolve_total(key, DAY)
                self.assertEqual(value, price)
                values["TOTAL|" + key] = value
                ctx = self.plan(roster_scopes(public), envelope(lookup.day_sources), loaded.statuses)[DAY]
                cell = metrics.evaluate_day(ctx, values=values, today=TODAY)["cells"]["TOTAL|" + key]
                self.assertEqual(cell["completeness_state"], state)
                self.assertEqual(cell["missing_nm_ids"], [] if inactive else [fixture.A, fixture.B])

    def test_order_omission_needs_independent_roster_and_a_complete_pairless_response(self):
        duo = fixture.DUO
        public, report, values = self.order_case(inactive=True)
        rid = f"SKU:{duo}|orderCount"
        def check(catalog=public, source=report, published=values):
            ctx = self.plan(roster_scopes(catalog), envelope({ev.ORDERS: source}))[DAY]
            cells = metrics.evaluate_day(ctx, values=published, today=TODAY)["cells"]
            self.assertTrue(cells[rid]["reasons"])
            self.assertTrue(cells["TOTAL|weighted_price_seller_discounted"]["reasons"])
        for change in (dict(response_complete=False), dict(fresh=False), dict(preview=True),
                       dict(requested_nm_ids=[101, 102], missing_nm_ids=[]), dict(missing_nm_ids=[]),
                       dict(unpaired_order_ids=[duo]), dict(source_as_of_date=TODAY), dict(scope_version="old")):
            check(source=dict(report, **change))
        for change in (dict(ordered_nm_ids=[101, 102, duo]), dict(orders_complete=False),
                       dict(unknown_assortment_nm_ids=[duo]), dict(scope_version=None),
                       dict(working_nm_ids=[101, fixture.A, fixture.B, duo])):
            scope = dict(public["day_scopes"][DAY], **change)
            check(catalog=dict(public, day_scopes={DAY: scope}))
        lost = deepcopy(public)
        del lost["day_scopes"][DAY]["ordered_nm_ids"]
        check(catalog=lost)
        check(catalog=dict(public, orders_by_date={DAY: {str(duo): 1}}))
        for key, value in (("orderCount", 0), ("orderSum", 469)):
            check(published={**values, f"SKU:{duo}|{key}": value})
        ctx = self.plan(roster_scopes(public), envelope({ev.ORDERS: report}))
        self.assertIn(f"SKU:{duo}|orderSum", metrics.coverage_operands(ctx, {"TOTAL|total_orderCount"}))

    def test_no_snapshot_missing_date_version_and_actual_date_are_distinct(self):
        stock = producer.stocks.stock_receipts(DAY, [101], None, None, {}, {}, datetime.fromisoformat(fixture.FRESH))
        for source, receipt in stock.items():
            self.assertEqual(ev._receipt_issue(source, receipt, DAY, {101}), "stock_snapshot_missing")
            self.assertEqual(ev._receipt_issue(source, dict(receipt, reason="version_conflict"), DAY, {101}),
                             "version_conflict")
        incomplete = producer.sources._seal(dict(stock[ev.STOCK], reason="coverage_unknown",
                                                last_observed_at=fixture.EVENING, positive_nm_ids=[101]))
        normalized = ev._source_receipt(incomplete)
        self.assertFalse(normalized["complete"])
        self.assertEqual(normalized["facts"], {})
        self.assertEqual(normalized["last_observed_at"], fixture.EVENING)
        self.assertEqual(ev._receipt_issue(ev.STOCK, normalized, DAY, {101}), "coverage_unknown")
        self.assertEqual(ev._receipt_issue(ev.STOCK, dict(incomplete, positive_nm_ids=[]), DAY, {101}),
                         "version_conflict")
        base = observation(ev.STOCK, [101], {ev.WB: {"101": 0}})
        for changes, code in ((dict(source_as_of_date=None), "date_unconfirmed"),
                              (dict(source_as_of_date="invalid"), "date_unconfirmed"),
                              (dict(source_as_of_date=TODAY), "wrong_date"),
                              (dict(source_key=ev.FBS), "source_mismatch"),
                              (dict(response_complete=False, fresh=False), "coverage_unknown"),
                              (dict(source_as_of_date=None, reason="version_conflict"), "version_conflict")):
            ctx = self.plan(roster_scopes(ROSTER), envelope({ev.STOCK: dict(base, **changes)}))[DAY]
            cell = metrics.evaluate_day(ctx, values={}, today=TODAY)["cells"]["SKU:101|"+ev.WB]
            self.assertEqual(cell["reasons"][0]["code"], code)
            self.assertEqual("Дата отчёта не совпадает" in cell["quality_reason"], code == "wrong_date")

    def test_positive_fbs_is_independent_of_a_missing_wb_snapshot(self):
        public, orders, values = self.order_case(inactive=True)
        members = public["day_scopes"][DAY]["candidate_nm_ids"]
        (wb, generation, runs), _ = producer.stock_inputs(both=True)
        mapping = [dict(nm_id=n, chrt_id=i) for i, n in enumerate(members, 1)]
        generation["catalog_scope"].update(requested_nm_ids=members, requested_chrt_count=len(mapping),
            mapping_digest=producer.sources.digest(producer.sources.canonical(mapping)))
        for run, rows in runs:
            rows[:] = [dict(rows[0], **item) for item in mapping]
        next(r for r in runs[0][1] if r["nm_id"] == fixture.A)["amount"] = 5
        fbs = producer.stocks.fbs_snapshot(DAY, members, generation, runs)
        wb.update(skus={str(n): 0 for n in members}, requested_nm_ids=members, explicit_nm_ids=members)
        for case in ("zero", "missing", "incomplete_wb", "wrong_link", "tampered"):
            receipts = producer.stocks.stock_receipts(DAY, members, wb if case == "zero" else None, fbs, {}, {},
                datetime.fromisoformat(fixture.FRESH), catalog=public)
            if case in ("incomplete_wb", "wrong_link"):
                receipts[ev.STOCK].update(reason="coverage_unknown", last_observed_at=fixture.EVENING)
                producer.sources._seal(receipts[ev.STOCK])
            if case == "wrong_link":
                receipts[ev.STOCK]["fbs_version"] = "another"
                producer.sources._seal(receipts[ev.STOCK])
            if case == "tampered":
                receipts[ev.FBS]["positive_nm_ids"].append(fixture.B)
            ctx = self.plan(roster_scopes(public), envelope({ev.ORDERS: orders, **receipts}))[DAY]
            proof = ev.Evidence(ctx)
            cells = metrics.evaluate_day(ctx, values=values, today=TODAY)["cells"]
            valid = case in ("zero", "missing", "incomplete_wb")
            self.assertEqual(proof.issue(ev.FBS), "" if valid else "version_conflict", case)
            self.assertEqual(proof.activity[fixture.A], "active" if valid else "inactive", case)
            self.assertEqual(cells[f"SKU:{fixture.A}|price_seller_discounted"]["required"], valid)
            for key in ("total_orderSum", "weighted_price_seller_discounted"):
                self.assertEqual(cells["TOTAL|"+key]["missing_nm_ids"], [fixture.A] if valid else [])
            if case in ("missing", "incomplete_wb"):
                self.assertEqual(proof.issue(ev.STOCK), "stock_snapshot_missing" if case == "missing" else "coverage_unknown")
                self.assertEqual(proof.quantity(fixture.A, fixture.MOS), "")
                self.assertEqual(proof.fact(ev.FBS, fixture.A, fixture.MOS)["value"], 5)
                self.assertTrue(cells[f"SKU:{fixture.A}|stock_total"]["reasons"])

    def test_partial_evening_stock_keeps_individual_observations_only(self):
        public, orders, values = self.order_case()
        members = public["day_scopes"][DAY]["candidate_nm_ids"]
        (wb, generation, runs), _ = producer.stock_inputs(both=True)
        mapping = [dict(nm_id=n, chrt_id=i) for i, n in enumerate(members, 1)]
        generation["catalog_scope"].update(requested_nm_ids=members, requested_chrt_count=len(mapping),
            mapping_digest=producer.sources.digest(producer.sources.canonical(mapping)))
        for run, rows in runs:
            rows[:] = [dict(rows[0], **item) for item in mapping]
        runs[0][1][0]["amount"] = 5
        runs[1][1][1]["provenance"] = "omitted_requested_zero"
        fbs = producer.stocks.fbs_snapshot(DAY, members, generation, runs)
        wb.update(skus={str(n): 0 for n in members}, requested_nm_ids=members, explicit_nm_ids=members[:-1])
        raw = producer.stocks.stock_receipts(DAY, members, wb, fbs, {}, {},
            datetime.fromisoformat(fixture.FRESH), catalog=public)
        first, second, last = members[0], members[1], members[-1]
        for nm in members:
            for key in (ev.WB, fixture.MOS, fixture.ORE):
                values[f"SKU:{nm}|{key}"] = 5 if key == fixture.MOS and nm == first else 0

        def evaluate(receipts, patch=None):
            ctx = self.plan(roster_scopes(public), envelope({ev.ORDERS: orders, **receipts}))[DAY]
            if patch:
                patch(ctx)
            result = metrics.evaluate_day(ctx, values=values, today=TODAY)
            self.assertFalse(result["parts"]["main"]["coverage_complete"])
            return {r for r, c in result["cells"].items() if c["completeness_state"] == "complete"}

        wb_id = f"SKU:{first}|{ev.WB}"
        direct, zero = f"SKU:{first}|{fixture.MOS}", f"SKU:{first}|{fixture.ORE}"
        good = evaluate(raw)
        self.assertTrue({wb_id, direct, zero, f"SKU:{second}|{fixture.MOS}"} <= good)
        self.assertNotIn(f"SKU:{last}|{ev.WB}", good)
        self.assertNotIn(f"SKU:{second}|{fixture.ORE}", good)
        for key in (ev.WB, fixture.MOS, fixture.ORE, "stock_total"):
            self.assertNotIn(f"TOTAL|total_{key}", good)
        values[direct] = 4
        self.assertNotIn(direct, evaluate(raw))
        values[direct] = 5
        for source, rid in ((ev.STOCK, wb_id), (ev.FBS, direct)):
            altered = deepcopy(raw)
            altered[source]["positive_nm_ids"].append(first)
            self.assertNotIn(rid, evaluate(altered))
            altered = deepcopy(raw)
            altered[source]["fresh"] = False
            producer.sources._seal(altered[source])
            self.assertNotIn(rid, evaluate(altered))
            self.assertNotIn(rid, evaluate(raw, lambda c: c.update(scope_version="wrong")))
        wrong = deepcopy(raw)
        wrong[ev.STOCK]["fbs_version"] = "other"
        producer.sources._seal(wrong[ev.STOCK])
        self.assertNotIn(direct, evaluate(wrong))
        self.assertNotIn(direct, evaluate(raw, lambda c: c.update(sizes={})))
        # A physical WB reading does not depend on a complete FBS registry.
        no_fbs = producer.stocks.stock_receipts(DAY, members, wb, None, {}, {},
            datetime.fromisoformat(fixture.FRESH), catalog=public)
        self.assertIn(wb_id, evaluate(no_fbs))
        for mutate in (lambda s: s["request"].pop("facilities"),
                       lambda s: s["request"].update(mapping_digest="wrong"),
                       lambda s: s["facilities"]["bykovo"].update(unknown_nm_ids=None),
                       lambda s: s["request"]["facilities"]["bykovo"].pop("mapping_id"),
                       lambda s: s.update(requested_chrt_count=len(mapping) + 1)):
            altered = deepcopy(fbs)
            mutate(altered)
            rows = producer.stocks.stock_receipts(DAY, members, wb, altered, {}, {},
                datetime.fromisoformat(fixture.FRESH), catalog=public)
            self.assertNotIn(direct, evaluate(rows))

        # A selection smaller than the registry may still be proven. Removing
        # one requested size after selection must invalidate that proof.
        mapping += [dict(nm_id=first, chrt_id=6), dict(nm_id=11223344, chrt_id=7)]
        generation["catalog_scope"].update(requested_nm_ids=[*members, 11223344],
            requested_chrt_count=7, mapping_digest=producer.sources.digest(producer.sources.canonical(mapping)))
        for _, rows in runs:
            rows.extend(dict(rows[0], **item, amount=0) for item in mapping[-2:])
        subset = producer.stocks.fbs_snapshot(DAY, members, generation, runs)
        rows = producer.stocks.stock_receipts(DAY, members, wb, subset, {}, {},
            datetime.fromisoformat(fixture.FRESH), catalog=public)
        self.assertIn(direct, evaluate(rows))
        for wh in subset["facilities"].values():
            del wh["pairs"][str(first)]["6"]
        subset["request"]["sizes_by_nm_id"][str(first)].remove(6)
        rows = producer.stocks.stock_receipts(DAY, members, wb, subset, {}, {},
            datetime.fromisoformat(fixture.FRESH), catalog=public)
        self.assertNotIn(direct, evaluate(rows))

    def test_price_handoff_needs_proven_inactivity_and_no_contradictory_stock(self):
        # Model the producer boundary with a *successful* request for two
        # measured prices. Never change a partial report to success.
        for inactive, stock_case in ((True, ""), (False, ""), (True, "daytime"), (True, "other_day"),
                                     (True, "tampered"), (True, "other_source")):
            public, orders, values = self.order_case(inactive=inactive)
            scope = public["day_scopes"][DAY]
            receipts = {ev.ORDERS: orders}
            for key, data in producer.price_responses().items():
                requested = scope["candidate_nm_ids"] if key == ev.PRICE else [101, 102]
                data["items"] = [dict(data["items"][0], nm_id=n) for n in requested]
                data["diagnostics"]["requested_nm_ids"] = requested
                receipt = producer.receipt(key, data, requested)
                self.assertTrue(receipt["response_complete"] and receipt["valid_response"])
                receipt.update(scope_version=scope["scope_version"], catalog_version=public["catalog_version"])
                if key == ev.BUYER:
                    receipt["buyer_applicable_nm_ids"] = requested
                producer.sources._scoped_calculations(receipt, public, DAY)
                receipts[key] = receipt
                values.update({f"SKU:{n}|{field}": detail.get("value") for n, row in receipt["facts"].items()
                               for field, detail in row.items()})
                values.update({rid: calc["value"] for rid, calc in receipt["calculations"].items()})
            if stock_case:
                day = TODAY if stock_case == "other_day" else DAY
                observations = {fixture.A: [dict(value=5, observed_at=day+"T12:00:00+04:00")]}
                stock = producer.stocks.stock_receipts(day, scope["candidate_nm_ids"], None, None, observations,
                    {}, datetime.fromisoformat(day+"T22:00:00+04:00"))[ev.STOCK]
                if stock_case == "tampered":
                    stock["positive_nm_ids"].append(fixture.B)
                receipts[ev.FBS if stock_case == "other_source" else ev.STOCK] = stock
            ctx = self.plan(roster_scopes(public), envelope(receipts))[DAY]
            cells = metrics.evaluate_day(ctx, values=values, today=TODAY)["cells"]
            accepted = inactive and stock_case != "daytime"
            expected_gaps = [] if accepted else [fixture.A] if inactive else [fixture.A, fixture.B]
            for key in ("total_orderSum", "weighted_price_seller_discounted"):
                self.assertEqual(cells["TOTAL|"+key]["missing_nm_ids"], expected_gaps, stock_case)
            if stock_case:
                source = ev.FBS if stock_case == "other_source" else ev.STOCK
                self.assertEqual(ev.Evidence(ctx).issue(source), {
                    "daytime": "stock_snapshot_missing", "other_day": "wrong_date",
                    "tampered": "version_conflict", "other_source": "source_mismatch"}[stock_case])
            for key in ("buyer_wallet_price_rub", "effective_nonwallet_discount", "price_seller_discounted"):
                self.assertEqual(cells[f"SKU:{fixture.A}|{key}"]["required"], not accepted)
            for name in ("TOTAL", "GROUP:Matte", "GROUP:Clean"):
                cell = cells[name+"|avg_effective_nonwallet_discount"]
                self.assertEqual(cell["completeness_state"] == "complete", accepted)
            if accepted:
                self.assertEqual(cells["TOTAL|avg_effective_nonwallet_discount"]["received_nm_ids"], [101, 102])
                self.assertFalse(cells["SKU:101|buyer_wallet_price_rub"]["reasons"])
            else:
                self.assertTrue(cells[f"SKU:{fixture.A}|buyer_wallet_price_rub"]["reasons"])

    def buyer_case(self, *, partial, prior_idle=False):
        members = (101, 102)
        settings = {n: dict(in_assortment=True, assortment_state="included", product_type=str(n)) for n in members}
        roster = fixture.CycleCatalogScopes("catalog", "unified", members, members, {DAY: members}, (), (),
            {DAY: settings}, {DAY: ()}, tuple(dict(nm_id=n) for n in members))
        ordered = dict(known=True, row_present=True, value=1, day_coverage="complete", business_date=DAY)
        activity = {n: dict(orders=ordered) for n in members}
        if prior_idle:
            activity[101] = {k: dict(ordered, value=0) for k in ("orders", "wb_stock", "fbs_stock")}
        public = roster.public({DAY: activity})
        data = producer.price_responses()[ev.BUYER]
        data["items"] = [dict(data["items"][0], nm_id=n, discount_observation_reference=f"run:{n}")
                         for n in (members[:1] if partial else members)]
        data["diagnostics"]["requested_nm_ids"] = list(members)
        data.update(kind="incomplete" if partial else "success", requested_count=2, covered_count=len(data["items"]),
                    missing_nm_ids=[102] if partial else [])
        status = SimpleNamespace(source_key=ev.BUYER, column_date=DAY, **data)
        source = producer.sources.source_receipt(ev.BUYER, DAY, members, status, data)
        producer.sources._qualify_price(source, public, DAY)
        if prior_idle:
            # The previous producer kept the entire dated working roster.
            source.pop("projection_binding", None)
            source["buyer_applicable_nm_ids"] = public["day_scopes"][DAY]["applicable_nm_ids"]
        producer.sources._scoped_calculations(source, public, DAY)
        self.assertEqual(source["response_complete"], not partial)
        values = {f"SKU:{n}|{key}": fact["value"] for n, row in source["facts"].items() for key, fact in row.items()}
        values.update({scope + "|avg_" + ev.DISCOUNT: .2 for scope in ("TOTAL", "GROUP:101", "GROUP:102")})
        seller = producer.price_responses()[ev.PRICE]
        seller["items"] = [dict(seller["items"][0], nm_id=n) for n in members]
        seller["diagnostics"]["requested_nm_ids"] = list(members)
        values.update({f"SKU:{n}|price_seller_discounted": 500 for n in members})
        return public, source, status, producer.receipt(ev.PRICE, seller, members), values

    def test_verified_partial_buyer_only_marks_the_missing_member_and_its_group(self):
        public, source, status, seller, values = self.buyer_case(partial=True)
        total, good, bad = (scope + "|avg_" + ev.DISCOUNT for scope in ("TOTAL", "GROUP:101", "GROUP:102"))
        values[bad] = ""
        def evaluate(raw=source, attempt=status, published=values, catalog=public):
            ctx = self.plan(roster_scopes(catalog), envelope({ev.BUYER: raw, ev.PRICE: seller}), [attempt])[DAY]
            self.assertFalse(ctx["sources"][ev.BUYER]["complete"])
            return metrics.evaluate_day(ctx, values=published, today=TODAY)
        result = evaluate()
        for rid in (total, bad, "SKU:102|" + ev.DISCOUNT, "SKU:102|buyer_wallet_price_rub"):
            cell = result["cells"][rid]
            self.assertEqual((cell["completeness_state"], cell["missing_nm_ids"]), ("partial", [102]))
        for rid in (good, "SKU:101|" + ev.DISCOUNT, "SKU:101|buyer_wallet_price_rub"):
            self.assertEqual(result["cells"][rid]["completeness_state"], "complete")
        reasons = [r for r in result["parts"]["main"]["reasons"] if r["source"] == ev.BUYER]
        self.assertEqual([(r["nm_id"], r["code"]) for r in reasons], [(102, "not_covered")])
        self.assertEqual(evaluate(published={**values, good: .3})["cells"][good]["reasons"][0]["code"],
                         "different_value")
        unknown = deepcopy(public)
        unknown["day_scopes"][DAY]["unknown_assortment_nm_ids"] = [102]
        for decision in (evaluate(attempt=SimpleNamespace(**{**vars(status), "covered_count": 2})),
                         evaluate(catalog=unknown), evaluate(dict(source, version="damaged")),
                         *(evaluate(producer.sources._seal(dict(source, **change))) for change in (
                             dict(partial_verified=False), dict(preview=True), dict(fresh=False),
                             dict(missing_nm_ids=[]), dict(scope_version="other"), dict(buyer_applicable_nm_ids=[101])))):
            cell = decision["cells"][total]
            self.assertEqual((cell["completeness_state"], cell["missing_sku_count"]), ("unknown_scope", None))

    def test_equal_discount_cannot_substitute_another_observation_in_publication_or_compact_group(self):
        public, source, status, seller, values = self.buyer_case(partial=False)
        sku = "SKU:101|" + ev.DISCOUNT
        total, left, right = (scope + "|avg_" + ev.DISCOUNT for scope in ("TOTAL", "GROUP:101", "GROUP:102"))
        def freeze(raw, cells):
            meta = dict(envelope({ev.BUYER: raw, ev.PRICE: seller}), server_cell_presentation=cells)
            return self.plan(roster_scopes(public), meta, [status])[DAY]
        legacy = dict(source)
        legacy.pop("projection_binding", None)
        ctx = freeze(producer.sources._seal(legacy), {})
        self.assertEqual(metrics.evaluate_day(ctx, values=values, today=TODAY)["cells"][total]["missing_sku_count"], 0)
        binding = dict(frozen_input_digest="frozen", profile_reference="current", auth_run_reference="current")
        raw = producer.sources._seal(dict(source, projection_binding=binding))
        cells = {}
        for nm, facts in raw["facts"].items():
            fact = facts[ev.DISCOUNT]
            item = dict(observation_reference=fact["observation_reference"], measured_at=fact["observed_at"])
            proof = dict(binding, source_key=ev.BUYER, metric_key=ev.DISCOUNT, business_date=DAY,
                         metric_observations=[item], daily_covered_count=1, requested_count=1)
            cells[f"SKU:{nm}|{ev.DISCOUNT}"] = {DAY: dict(source_provenance=proof)}
        clean = freeze(raw, cells)
        self.assertNotIn("discount_conflicts", clean)
        shifted = metrics.evaluate_day(clean, values={**values, sku: .2000005}, today=TODAY)
        self.assertEqual(shifted["cells"][sku]["reasons"][0]["code"], "different_value")
        self.assertEqual(shifted["cells"][total]["missing_nm_ids"], [101])
        slot = DAY + "T08:00:00+04:00"
        dated = producer.sources._seal(dict(source, projection_binding=dict(binding, slot_started_at=slot)))
        claims = deepcopy(cells)
        for claim in claims.values():
            claim[DAY]["fresh_in_slot_count"] = 0
            claim[DAY]["source_provenance"].update(slot_started_at=slot, fresh_in_slot_count=0)
        self.assertNotIn("discount_conflicts", freeze(dated, claims))
        del claims[sku][DAY]["fresh_in_slot_count"]
        self.assertEqual(freeze(dated, claims)["discount_conflicts"], [101])
        for invalid in (dict(state="unavailable"), dict(quality_state="stale"), dict(quality_state="partial")):
            rejected = deepcopy(cells)
            rejected[sku][DAY].update(invalid)
            self.assertEqual(freeze(raw, rejected)["discount_conflicts"], [101])
        cells[sku][DAY]["source_provenance"]["metric_observations"][0]["measured_at"] = fixture.EVENING
        for ctx, current in ((freeze(raw, cells), None), (clean, cells)):
            result = metrics.evaluate_day(ctx, values=values, today=TODAY, presentations=current)
            for rid in (sku, left, total):
                self.assertEqual(result["cells"][rid]["missing_nm_ids"], [101])
            self.assertEqual(result["cells"][right]["completeness_state"], "complete")
            self.assertEqual(result["cells"]["SKU:101|buyer_wallet_price_rub"]["completeness_state"], "complete")
            issues = [r for r in result["parts"]["main"]["reasons"] if r["source"] == ev.BUYER]
            self.assertEqual([(r["code"], r["nm_id"]) for r in issues], [("discount_observation_conflict", 101)])
        row = fixture.WebVitrinaContractRow(left, 1, "GROUP", "GROUP:101", "", "avg_" + ev.DISCOUNT,
            "", "", "", "", None, "number", {DAY: values[left]}, {})
        hidden = {rid: dict(values_by_date={DAY: v}, presentation_by_date=cells.get(rid, {}))
                  for rid, v in values.items() if rid != left}
        shown = metrics.apply_day_coverage([row], by_date={DAY: clean}, today=TODAY, compact_operands=hidden)[0]
        self.assertEqual(shown.values_by_date[DAY], .2)
        self.assertEqual(shown.presentation_by_date[DAY]["missing_sku_count"], 1)
        self.assertIn("SKU 101", shown.presentation_by_date[DAY]["quality_reason"])

    def test_prior_discount_keeps_the_measured_idle_operand_and_checks_its_identity(self):
        public, source, status, seller, values = self.buyer_case(partial=False, prior_idle=True)
        orders = observation(ev.ORDERS, [101, 102], {"orderCount": {"101": 0, "102": 1},
                                                     "orderSum": {"101": 0, "102": 500}})
        sku = "SKU:101|" + ev.DISCOUNT
        total, left, right = (scope + "|avg_" + ev.DISCOUNT for scope in ("TOTAL", "GROUP:101", "GROUP:102"))
        cells = {}
        for nm, row in source["facts"].items():
            fact = row[ev.DISCOUNT]
            obs = dict(observation_reference=fact["observation_reference"], measured_at=fact["observed_at"])
            proof = dict(source_key=ev.BUYER, metric_key=ev.DISCOUNT, business_date=DAY, requested_count=1,
                         daily_covered_count=1, metric_observations=[obs], profile_reference="current",
                         auth_run_reference="current")
            cells[f"SKU:{nm}|{ev.DISCOUNT}"] = {DAY: dict(source_provenance=proof)}
        def freeze(raw, shown):
            meta = envelope({ev.BUYER: raw, ev.PRICE: seller, ev.ORDERS: orders})
            return self.plan(roster_scopes(public), dict(meta, server_cell_presentation=shown), [status])[DAY]
        clean = freeze(source, cells)
        self.assertEqual(ev.Evidence(clean).activity[101], "inactive")
        good = metrics.evaluate_day(clean, values=values, today=TODAY)["cells"]
        self.assertEqual(good[total]["received_nm_ids"], [101, 102])
        for rid in (sku, total, left, right):
            self.assertEqual(good[rid]["completeness_state"], "complete", good[rid])
        self.assertFalse(good["SKU:101|buyer_wallet_price_rub"]["required"])
        for change in (dict(observation_reference="other:101"), dict(measured_at=fixture.EVENING),
                       dict(observation_reference=None), dict(measured_at=None)):
            shown = deepcopy(cells)
            shown[sku][DAY]["source_provenance"]["metric_observations"][0].update(change)
            for ctx, current in ((freeze(source, shown), None), (clean, shown)):
                result = metrics.evaluate_day(ctx, values=values, today=TODAY, presentations=current)
                for rid in (sku, total, left):
                    self.assertEqual(result["cells"][rid]["missing_nm_ids"], [101], change)
                self.assertEqual(result["cells"][right]["completeness_state"], "complete")
                issues = [r for r in result["parts"]["main"]["reasons"] if r["source"] == ev.BUYER]
                self.assertEqual([(r["code"], r["nm_id"]) for r in issues], [("discount_observation_conflict", 101)])
        for change in (dict(projection_binding={}), dict(response_complete=False), dict(missing_nm_ids=[101]),
                       dict(buyer_applicable_nm_ids=[102]), dict(scope_version="different"), dict(calculations={})):
            invalid = producer.sources._seal(dict(source, **change))
            result = metrics.evaluate_day(freeze(invalid, cells), values=values, today=TODAY)
            self.assertNotEqual(result["cells"][total]["completeness_state"], "complete", change)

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
        receipt, values = views(False)
        self.compare_web_history(ROSTER, {ev.SELLER: receipt}, values, {"TOTAL|total_view_count": [102]})

    def test_web_and_history_count_only_unresolved_clean_orders(self):
        public, report, values = self.order_case()
        expected = {"TOTAL|"+key: [fixture.A, fixture.B] for key in (
            "total_orderCount", "total_orderSum", "weighted_price_seller_discounted")}
        self.compare_web_history(public, {ev.ORDERS: report}, values, expected)

    def compare_web_history(self, public, sources, values, expected_missing):
        ProxyV4ParametersBlock(runtime=self.runtime)
        meta = dict(sku_catalog_scopes=public, **envelope(sources))
        meta["metric_completeness_by_date"] = self.plan(roster_scopes(public), meta)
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
            root = self.runtime.runtime_dir / self._testMethodName
            store = HistoryStore(root)
            vector = {"coverage": "complete_frozen_native_v1", "epoch": "test", "dates": {DAY: digest(meta)}}
            written = store.update(vector=vector, catalog=compiler.catalog, compile_day=compiler.compile,
                                   revalidate=lambda: vector)
            self.assertEqual(written["status"], "published")
            read = HistoryStore(root).read(date_from=DAY, date_to=DAY, scope="total", limit=512)
            history = {row["row_id"]: row["cells"][DAY] for row in read["rows"]}
            fields = ("completeness_state", "missing_sku_count", "quality_reason")
            for selected in (None, frozenset(expected_missing)):
                contract = web.build(page_route="/sheet-vitrina-v1/vitrina", read_route="/v1/sheet-vitrina-v1/web-vitrina",
                                     date_from=DAY, date_to=DAY, output_row_ids=selected)
                for rid, missing in expected_missing.items():
                    expected = {k: history[rid][CELL_FIELDS.index(k)] for k in fields}
                    self.assertEqual(expected["missing_sku_count"], len(missing), rid)
                    for nm in missing:
                        self.assertIn(str(nm), expected["quality_reason"])
                    self.assertNotIn(str(fixture.DUO), expected["quality_reason"])
                    row = next(row for row in contract.rows if row.row_id == rid)
                    self.assertEqual({k: row.presentation_by_date[DAY][k] for k in fields}, expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
