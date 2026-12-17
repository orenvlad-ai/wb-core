"""Offline search totals from a dated WB receipt through the full day verdict."""
from copy import deepcopy
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import day_sources_smoke as live, metric_day_completeness_smoke as fixture
from apps.metric_day_completeness_smoke import A, B, CTR, DAY, DUO, TODAY, evidence as ev, metrics
from packages.application.web_vitrina_weighted_position import WEIGHTED, position_for_day
from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item

IDS = [A, B, DUO, CTR]
GROUP = "GROUP:clean|"
TOTALS = dict(total_views_current="views_current", total_orders_current="orders_current",
              avg_position_avg="position_avg", avg_ctr_current="ctr_current")


class SearchTotals(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch("socket.create_connection", side_effect=AssertionError("offline only")))
        directory = fixture.directory_fixture.Directory()
        directory.setUp()
        cls.addClassCleanup(directory.doCleanups)
        cls.rules = fixture.directory.day_rules(directory.rt, state=directory.rt.load_current_state(),
                                                facilities=fixture.FACILITIES)

    def example(self, *, omit=(DUO,), state="excluded", quantity=0, zero_search=False):
        ctx, values = fixture.scenario(self.rules, IDS)
        states = {str(A): "included", str(B): "pending", str(DUO): state, str(CTR): "included"}
        scope = dict(business_date=DAY, scope_version="dated", group_membership=ctx["groups"],
                     candidate_nm_ids=IDS, assortment_state=states, ordered_nm_ids=IDS if quantity else [A, B, CTR])
        ctx.update(ev._roster({"day_scopes": {DAY: scope}}, SimpleNamespace(), DAY))
        ctx["orders"][str(DUO)] = quantity
        for key in ("orderCount", "orderSum"):
            values[f"SKU:{DUO}|{key}"] = quantity
            ctx["sources"][ev.ORDERS]["facts"][str(DUO)][key]["value"] = quantity
        if not quantity:
            values[f"SKU:{DUO}|ads_drr"] = ""
        items = [dict(nm_id=n, views_current=10*i, orders_current=orders, position_avg=5*i, ctr_current=10*i)
                 for i, (n, orders) in enumerate(zip(IDS, (1, 0, int(bool(quantity)), 1)), 1) if n not in omit]
        if zero_search:
            for row in items:
                row.update(views_current=0, orders_current=0, ctr_current=0)
        report = live.receipt(ev.SEARCH, dict(date_from=DAY, date_to=DAY, source_fetched_at=live.CLOSED,
                                              items=items), IDS)
        ctx["sources"][ev.SEARCH] = ev._source_receipt(report)
        config = [ConfigV2Item(n, True, str(n), ctx["groups"][str(n)], i) for i, n in enumerate(IDS, 1)]
        keys = [(k, "SKU", k) for k in TOTALS.values()] + [(k, "TOTAL", v) for k, v in TOTALS.items()]
        lookup = SimpleNamespace(web_lookup={item["nm_id"]: SimpleNamespace(**item) for item in items})
        producer = live.metrics_for(lookup, keys, config)
        for n in IDS:
            for key in TOTALS.values():
                values[f"SKU:{n}|{key}"] = producer.resolve_sku(key, n, DAY)
        for group, members in (("clean", IDS[:3]), ("other", IDS[3:]), ("", IDS)):
            prefix = f"GROUP:{group}|" if group else "TOTAL|"
            for key in TOTALS:
                values[prefix+key] = (producer.resolve_group(key, group, DAY) if group
                                      else producer.resolve_total(key, DAY))
            values[prefix+WEIGHTED], _ = position_for_day(
                DAY, members, lambda n, key: (values[f"SKU:{n}|{key}"], {}))
        return ctx, values

    def test_live_totals_and_groups_close_with_all_required_observations(self):
        for state in ("excluded", "included", "pending"):
            with self.subTest(state=state):
                ctx, values = self.example(state=state)
                result = metrics.evaluate_day(ctx, values=values, today=TODAY)
                for part in result["parts"].values():
                    self.assertTrue(part["coverage_complete"], part["reasons"])
                self.assertAlmostEqual(values[GROUP+"avg_ctr_current"], (10*.1 + 20*.2)/30)
                self.assertEqual(values[GROUP+"avg_position_avg"], 7.5)
                for key in TOTALS:
                    self.assertEqual(result["cells"][GROUP+key]["required_nm_ids"], [A, B])

    def test_another_groups_gap_does_not_hide_or_invalidate_this_group(self):
        ctx, values = self.example(omit=(DUO, CTR))
        cells = metrics.evaluate_day(ctx, values=values, today=TODAY)["cells"]
        for key in TOTALS:
            self.assertEqual(cells[GROUP+key]["completeness_state"], "complete")
            self.assertEqual(cells["TOTAL|"+key]["missing_nm_ids"], [CTR])
            self.assertEqual(cells["GROUP:other|"+key]["missing_nm_ids"], [CTR])

    def test_real_search_facts_and_order_weights_survive_exclusion(self):
        for state, qty in (("excluded", 3), ("included", 0)):
            with self.subTest(state=state):
                ctx, values = self.example(omit=(), state=state, quantity=qty)
                cells = metrics.evaluate_day(ctx, values=values, today=TODAY)["cells"]
                self.assertEqual(values[GROUP+"total_orders_current"], 1 + int(bool(qty)))
                self.assertEqual(values[GROUP+WEIGHTED], 12 if qty else 7.5)
                for key in (*TOTALS, WEIGHTED):
                    self.assertEqual(cells[GROUP+key]["completeness_state"], "complete")
                    values[GROUP+key] += 1
                damaged = metrics.evaluate_day(ctx, values=values, today=TODAY)["cells"]
                for key in (*TOTALS, WEIGHTED):
                    self.assertEqual(damaged[GROUP+key]["reasons"][0]["code"], "different_value")
        ctx, values = self.example(quantity=3)
        cells = metrics.evaluate_day(ctx, values=values, today=TODAY)["cells"]
        for prefix in (GROUP, "TOTAL|"):
            self.assertEqual(cells[prefix+WEIGHTED]["missing_nm_ids"], [DUO])

    def test_missing_required_or_unresolved_cards_remain_missing(self):
        for state, qty in (("included", 1), ("pending", 1), ("included", 0), ("pending", 0), ("unknown", 0)):
            with self.subTest(state=state, quantity=qty):
                ctx, values = self.example(state=state, quantity=qty)
                if qty == 0:
                    del ctx["sources"][ev.STOCK]["facts"][str(DUO)][ev.WB]["day_coverage"]
                    self.assertEqual(ev.Evidence(ctx).activity[DUO], "unknown")
                cells = metrics.evaluate_day(ctx, values=values, today=TODAY)["cells"]
                for key in TOTALS:
                    self.assertEqual(cells[GROUP+key]["missing_nm_ids"], [DUO])
                    self.assertEqual(cells["TOTAL|"+key]["missing_nm_ids"], [DUO])

    def test_no_waiver_on_a_failed_or_contradictory_report(self):
        ctx, _ = self.example()
        spec = next(p["levels"]["GROUP"] for p in self.rules["policies"].values()
                    if p["levels"].get("GROUP", {}).get("key") == "total_views_current")

        def check(context):
            return ev.Evidence(context).calculation(spec, GROUP+"total_views_current", IDS[:3])

        self.assertEqual(check(ctx)["covered_nm_ids"], [A, B])
        for change in (dict(fresh=False), dict(complete=False), dict(source_as_of_date=TODAY),
                       dict(missing_nm_ids=[]), dict(requested_nm_ids=[A, B, CTR]), dict(received_nm_ids=IDS)):
            other = deepcopy(ctx)
            other["sources"][ev.SEARCH].update(change)
            self.assertFalse(check(other), change)
        for change in (dict(business_date=TODAY), dict(scope_version="stale"), dict(group_membership={})):
            other = deepcopy(ctx)
            other["day_scope"].update(change)
            self.assertFalse(check(other), change)
        ctx, _ = self.example(omit=())
        del ctx["sources"][ev.SEARCH]["facts"][str(DUO)]["views_current"]
        self.assertFalse(check(ctx))

    def test_zero_search_ctr_needs_real_rows_with_explicit_zeroes(self):
        ctx, values = self.example(zero_search=True)
        rid = GROUP + "avg_ctr_current"
        self.assertEqual(values[rid], 0)
        self.assertEqual(values["TOTAL|avg_ctr_current"], 0)
        cells = metrics.evaluate_day(ctx, values=values, today=TODAY)["cells"]
        for key in (rid, "TOTAL|avg_ctr_current"):
            self.assertEqual(cells[key]["completeness_state"], "complete", cells[key]["quality_reason"])
        for field in ("views_current", "orders_current", "ctr_current"):
            changed = deepcopy(ctx)
            del changed["sources"][ev.SEARCH]["facts"][str(A)][field]
            cells = metrics.evaluate_day(changed, values=values, today=TODAY)["cells"]
            self.assertNotEqual(cells[rid]["completeness_state"], "complete")

    def test_empty_optional_group_cannot_prove_a_numeric_zero(self):
        ctx, values = self.example()
        ctx["groups"][str(DUO)] = "empty"
        for value, expected in (("", "complete"), (0, "unknown_scope")):
            for key in TOTALS:
                values["GROUP:empty|"+key] = value
            cells = metrics.evaluate_day(ctx, values=values, today=TODAY)["cells"]
            for key in TOTALS:
                self.assertEqual(cells["GROUP:empty|"+key]["completeness_state"], expected)


if __name__ == "__main__":
    main()
