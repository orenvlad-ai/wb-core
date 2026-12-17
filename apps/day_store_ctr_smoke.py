"""Funnel totals from the live dated sums, through Ready and compact reads."""
from dataclasses import replace
from datetime import timezone
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import day_group_ctr_window_smoke as window
from apps.day_buyer_table_smoke import DAY, PIN, SLOT, fixtures, live, save
from packages.application import day_sources as sources, metric_day_evidence as evidence
from packages.application.cycle_catalog_scopes import WORKING_FUNNEL_METRICS

METRICS = ("total_open_card_count", "total_view_count", "ctr")
OPEN, VIEW, CTR = TOTAL = tuple("TOTAL|" + key for key in METRICS)
CASES = (("idle", 72, 684), ("unknown", 71, 680), ("orders", 72, 684))


class StoreFunnel(TestCase):
    @classmethod
    def setUpClass(cls):
        window.GroupWindow.setUpClass()
        cls.addClassCleanup(window.GroupWindow.doClassCleanups)
        cls.page = window.GroupWindow()
        cls.reader = cls.page.reader

    def fresh_runtime(self):
        # Each case publishes once. A valid earlier day would otherwise
        # correctly prevent a damaged test input from reaching the reader.
        fixture = window.table.groups
        folder = self.enterContext(TemporaryDirectory())
        runtime = fixture.RegistryUploadDbBackedRuntime(runtime_dir=Path(folder))
        runtime.ingest_bundle(json.loads(fixture.BUNDLE_FIXTURE.read_text()), activated_at="2026-04-21T08:00:00Z")
        window.table.CalculationParametersBlock(runtime=runtime)
        window.table.ProxyV4ParametersBlock(runtime=runtime)
        self.reader.runtime = runtime

    def assert_totals(self, rows, opens, views):
        for rid, expected in zip(TOTAL, (opens, views, round(opens / views, 6))):
            if rid in rows:
                info = rows[rid].presentation_by_date[DAY]
                self.assertEqual(rows[rid].values_by_date[DAY], expected, rid)
                self.assertEqual(info["completeness_state"], "complete", (rid, info.get("quality_reason")))
                self.assertEqual(info["missing_sku_count"], 0)

    def test_store_groups_and_compact_reads_use_one_dated_roster(self):
        for activity, opens, views in CASES:
            with self.subTest(activity=activity):
                self.fresh_runtime()
                self.page.publish(activity=activity)
                rows = self.page.build()
                self.assertTrue(set(TOTAL) <= rows.keys())
                self.assert_totals(rows, opens, views)
                for key in METRICS:
                    groups = [rows["GROUP:" + k + "|" + key] for k in ("left", "right")]
                    for row in groups:
                        self.assertEqual(row.presentation_by_date[DAY]["completeness_state"], "complete")
                    if key != "ctr":
                        self.assertEqual(sum(r.values_by_date[DAY] for r in groups), rows["TOTAL|" + key].values_by_date[DAY])
                for key in TOTAL:
                    self.assert_totals(self.page.build(key), opens, views)
                self.assert_totals(self.page.build(CTR, period=False, group_blocks=False), opens, views)
                self.assert_totals(self.page.build(*TOTAL, group_blocks=False), opens, views)

    def live_plan(self, activity, *, omitted=(), rules=True, zero_opens=(), later_orders=()):
        self.fresh_runtime()
        pending = 67 if activity != "idle" else None
        plan = self.reader.materialize(activity, pending=pending)
        public = plan.metadata["sku_catalog_scopes"]
        dated = public["day_scopes"][DAY]
        inputs = window.source_pair([*dated["ordered_nm_ids"], *later_orders], omitted,
                                    raw_receipts=True, zero_opens=zero_opens)
        raw = inputs[sources.IMPRESSIONS]["pairs"]
        lookup = SimpleNamespace(column_date=DAY, day_sources=inputs,
            history_lookup={int(n): dict(openCount=p["api_opens"]) for n, p in raw.items()},
            seller_funnel_lookup={int(n): SimpleNamespace(open_card_count=p["bot_opens"], view_count=p["views"])
                                  for n, p in raw.items() if p["views"] is not None})
        selected = [x for x in self.reader.config if x.nm_id in dated["applicable_nm_ids"]]
        slot = SLOT.slot_key
        evaluator = live._MetricEvaluator(enabled_config=self.reader.config, metrics_by_key=self.reader.metrics,
            formulas_by_id=self.reader.formulas, working_config_by_slot={slot: selected},
            live_sources=live.TemporalLiveSources([SLOT], [], {slot: lookup}, {}))
        # The registry has SKU CTR only. The web layer derives TOTAL CTR
        # from two working-roster sums, never by adding SKU ratios.
        self.assertNotIn("ctr", WORKING_FUNNEL_METRICS)
        self.assertEqual(self.reader.metrics["ctr"].scope, "SKU")
        keys = (*METRICS, "open_card_count", "view_count")
        rows = [r for k in keys for r in live._build_metric_rows(self.reader.metrics[k], self.reader.config, evaluator, [SLOT])]
        self.assertNotIn(CTR, {r[1] for r in rows})
        cells = live._merge_cell_presentations(
            live.evaluator_scope_presentation(rows=rows, slots=[SLOT], evaluator=evaluator, current_date=DAY),
            sources.source_cells(rows, [SLOT], evaluator))
        for rid in (OPEN, VIEW):
            self.assertCountEqual(cells[rid][DAY]["metric_scope_evidence"]["applicable_scope"],
                                  [f"SKU:{n}" for n in dated["applicable_nm_ids"]])
        plan = replace(plan, sheets=[replace(plan.sheets[0], rows=rows, row_count=len(rows)), plan.sheets[1]])
        plan.metadata["server_cell_presentation"] = cells
        if rules:
            plan = self.reader.with_rules(plan)
            context = plan.metadata["metric_completeness_by_date"][DAY]
            context["sources"].update({k: evidence._source_receipt(v) for k, v in inputs.items()})
            if activity == "unknown":
                del context["sources"][evidence.STOCK]
        plan.metadata["day_sources_v1"][DAY].update(inputs)
        return plan

    def publish_plan(self, plan):
        save(self.reader.runtime, plan, now=PIN.astimezone(timezone.utc))
        saved = self.reader.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=DAY)
        self.assertEqual(saved.sheets[0].rows, plan.sheets[0].rows)

    def test_real_source_presentation_and_legacy_display(self):
        for activity, opens, views in CASES:
            with self.subTest(activity=activity):
                plan = self.live_plan(activity)
                self.publish_plan(plan)
                self.assert_totals(self.page.build(*TOTAL), opens, views)
        previous = self.live_plan("idle", rules=False)
        del previous.metadata["sku_catalog_scopes"]
        self.publish_plan(previous)
        self.assertEqual(self.page.build(CTR)[CTR].values_by_date[DAY], .105263)
        self.fresh_runtime()
        previous.metadata["server_cell_presentation"][OPEN][DAY]["funnel_pair"]["display"] = False
        self.publish_plan(previous)
        self.assertEqual(self.page.build(CTR)[CTR].values_by_date[DAY], "")

    def test_partial_refresh_only_admits_comparable_pairs_inside_the_dated_sums(self):
        for nm, expected in ((67, True), (97, True), (69, False)):
            with self.subTest(nm=nm):
                plan = self.live_plan("unknown")
                seller = plan.metadata["day_sources_v1"][DAY][sources.IMPRESSIONS]
                seller["sku_values"]["open_card_count"][str(nm)] = 9
                sources.recheck_merged_funnel(plan.metadata, DAY, plan.sheets[0].rows, [2], current=False)
                cells = plan.metadata["server_cell_presentation"]
                self.assertFalse(cells[f"SKU:{nm}|open_card_count"][DAY]["funnel_pair"]["display"])
                self.assertIs(cells[OPEN][DAY]["funnel_pair"]["display"], expected)
        plan = self.live_plan("idle")
        plan.metadata["sku_catalog_scopes"]["day_scopes"][DAY]["applicable_nm_ids"].remove(67)
        sources.recheck_merged_funnel(plan.metadata, DAY, plan.sheets[0].rows, [2], current=False)
        self.assertFalse(plan.metadata["server_cell_presentation"][OPEN][DAY]["funnel_pair"]["display"])

    def test_conflicting_roster_or_new_order_blocks_only_the_affected_aggregates(self):
        original = fixtures.catalog

        def missing_member(**kwargs):
            catalog, public = original(**kwargs)
            public["day_scopes"][DAY]["applicable_nm_ids"].remove(67)
            return catalog, public

        for activity in ("idle", "orders", "unknown"):
            with self.subTest(activity=activity):
                if activity == "unknown":
                    plan = self.live_plan(activity, later_orders=[67])
                    proof = evidence.Evidence(plan.metadata["metric_completeness_by_date"][DAY])
                    self.assertEqual(proof.activity[67], "active")
                else:
                    # Both metadata copies and the evaluator inherit the same bad list.
                    with patch.object(fixtures, "catalog", side_effect=missing_member):
                        plan = self.live_plan(activity)
                self.publish_plan(plan)
                rows = self.page.build()
                for prefix, opens, views in (("TOTAL|", 71, 680), ("GROUP:left|", 35, 338), ("GROUP:right|", 36, 342)):
                    for key, value in zip(METRICS, (opens, views, opens / views)):
                        rid = prefix + key
                        with self.subTest(rid=rid):
                            self.assertAlmostEqual(rows[rid].values_by_date[DAY], value, places=6)
                            state = rows[rid].presentation_by_date[DAY]["completeness_state"]
                            self.assertEqual(state == "complete", prefix == "GROUP:right|")
                with self.subTest(read="compact"):
                    self.assertNotEqual(self.page.build(CTR)[CTR].presentation_by_date[DAY]["completeness_state"], "complete")
                sources.recheck_merged_funnel(plan.metadata, DAY, plan.sheets[0].rows, [2], current=False)
                self.assertFalse(plan.metadata["server_cell_presentation"][OPEN][DAY]["funnel_pair"]["display"])

    def test_dated_short_scope_and_order_outside_assortment(self):
        plan = self.live_plan("unknown", later_orders=[97])
        for scope in (plan.metadata["sku_catalog_scopes"]["day_scopes"][DAY],
                      plan.metadata["metric_completeness_by_date"][DAY]["day_scope"]):
            for name in ("working_nm_ids", "auto_required_nm_ids", "auto_obligation"):
                scope.pop(name, None)
        sources.recheck_merged_funnel(plan.metadata, DAY, plan.sheets[0].rows, [2], current=False)
        self.assertTrue(plan.metadata["server_cell_presentation"][OPEN][DAY]["funnel_pair"]["display"])
        self.publish_plan(plan)
        self.assert_totals(self.page.build(*TOTAL), 71, 680)

    def test_measured_zero_and_lost_zero_have_different_proofs(self):
        plan = self.live_plan("idle", zero_opens=[67])
        measured = next(r for r in plan.sheets[0].rows if r[1] == "SKU:67|open_card_count")
        self.assertEqual(measured[2], 0)
        self.publish_plan(plan)
        self.assert_totals(self.page.build(*TOTAL), 71, 684)
        self.fresh_runtime()
        measured[2] = ""
        self.publish_plan(plan)
        rows = self.page.build(*TOTAL)
        for key in (OPEN, CTR):
            self.assertEqual(rows[key].presentation_by_date[DAY]["completeness_state"], "unknown_scope")

    def test_missing_and_substituted_operands_never_confirm_the_same_ratio(self):
        for change in ("lost", "different", "proportional", "scope", "stale", "unpaired", "declared", "date"):
            with self.subTest(change=change):
                plan = self.live_plan("idle")
                rows = {r[1]: r for r in plan.sheets[0].rows}
                ctx = plan.metadata["metric_completeness_by_date"][DAY]
                if change == "lost":
                    rows["SKU:67|view_count"][2] = ""
                elif change == "different":
                    rows["SKU:67|view_count"][2] = 5
                elif change == "proportional":
                    rows[OPEN][2], rows[VIEW][2] = 74, 703
                elif change == "scope":
                    del ctx["day_scope"]["applicable_nm_ids"]
                elif change == "stale":
                    plan.metadata["sku_catalog_scopes"]["day_scopes"][DAY]["scope_version"] = "other"
                elif change == "declared":
                    plan.metadata["server_cell_presentation"][VIEW][DAY]["metric_scope_evidence"]["applicable_scope"].pop()
                elif change == "date":
                    plan.metadata["server_cell_presentation"]["SKU:67|open_card_count"][DAY]["source_as_of_date"] = "2026-12-13"
                else:
                    ctx["sources"][evidence.SELLER]["facts"]["67"]["open_card_count"]["comparable"] = False
                self.publish_plan(plan)
                for read in (self.page.build(), self.page.build(CTR)):
                    self.assertEqual(read[CTR].values_by_date[DAY], .105263)
                    self.assertNotEqual(read[CTR].presentation_by_date[DAY]["completeness_state"], "complete")
                if change in ("lost", "different"):
                    self.assertNotEqual(self.page.build(VIEW)[VIEW].presentation_by_date[DAY]["completeness_state"], "complete")

    def test_absence_is_not_zero_or_permission_to_drop_one_side(self):
        plan = self.live_plan("idle", omitted=[67])
        self.publish_plan(plan)
        self.assert_totals(self.page.build(*TOTAL), 71, 680)
        plan = self.live_plan("idle")
        context = plan.metadata["metric_completeness_by_date"][DAY]
        del context["sources"][evidence.SELLER]["facts"]["67"]["view_count"]
        self.publish_plan(plan)
        for key in (VIEW, CTR):
            self.assertNotEqual(self.page.build(key)[key].presentation_by_date[DAY]["completeness_state"], "complete")


if __name__ == "__main__":
    main()
