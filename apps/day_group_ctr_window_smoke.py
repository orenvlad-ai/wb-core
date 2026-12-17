"""Dated group funnel through Ready, full/compact build and day checks."""
from copy import deepcopy
from dataclasses import replace
from datetime import timezone
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import day_buyer_table_smoke as table
from apps.day_buyer_activity_smoke import IDLE, IDS
from apps.day_sources_smoke import CLOSED, DAY, PIN, api, receipt
from packages.application import day_sources, metric_day_evidence as evidence, vitrina_catalog

PREFIX = "GROUP:left|"
OPEN, VIEW, CTR = (PREFIX + k for k in ("total_open_card_count", "total_view_count", "ctr"))


def views(n):
    return 4 if n in IDLE else 10


def source_pair(ordered, omitted=(), *, raw_receipts=False, zero_opens=()):
    def opens(n):
        return int(n not in zero_opens)

    history = api(ids=IDS)
    history["items"] = [event for event in history["items"]
                        if event["metric"] != "openCount" or event["nm_id"] not in omitted]
    history["count"] = len(history["items"])
    for event in history["items"]:
        if event["metric"] == "openCount":
            event["value"] = opens(event["nm_id"])
        elif event["nm_id"] not in ordered:
            event["value"] = 0
    items = [dict(nm_id=n, open_card_count=opens(n), view_count=views(n), ctr=opens(n) / views(n))
             for n in IDS if n not in omitted]
    report = dict(kind="success", snapshot_date=DAY, source_fetched_at=CLOSED, items=items)
    left, right = day_sources.FUNNEL, day_sources.IMPRESSIONS
    raw = {left: receipt(left, history, IDS), right: receipt(right, report, IDS)}
    raw[right]["pairs"] = day_sources.funnel_pairs(SimpleNamespace(day_sources=raw,
        history_lookup={n: dict(openCount=opens(n)) for n in IDS if n not in omitted},
        seller_funnel_lookup={item["nm_id"]: SimpleNamespace(**item) for item in items}))
    return raw if raw_receipts else {key: evidence._source_receipt(value) for key, value in raw.items()}


class GroupWindow(TestCase):
    @classmethod
    def setUpClass(cls):
        table.DiscountTable.setUpClass()
        cls.addClassCleanup(table.DiscountTable.doClassCleanups)
        cls.reader = table.DiscountTable()

    def publish(self, *, activity="idle", rules=True, lost=None, changed=None, overrides=None, omitted=()):
        plan = self.reader.materialize(activity, pending=67 if activity != "idle" else None)
        dated = plan.metadata["sku_catalog_scopes"]["day_scopes"][DAY]
        roster = dated["applicable_nm_ids"]
        sheet = plan.sheets[0]
        rows = [list(row) for row in sheet.rows if row[1].endswith("open_card_count")]
        rows.append(["Views", "TOTAL|total_view_count", sum(views(n) for n in roster)])
        rows.extend(["Views", f"SKU:{n}|view_count", views(n) + int(n == changed)] for n in IDS if n != lost)
        for n, pair in (overrides or {}).items():
            for row in rows:
                if row[1].startswith(f"SKU:{n}|"):
                    row[2] = pair[int(row[1].endswith("|view_count"))] if pair else ""
        plan = replace(plan, sheets=[replace(sheet, rows=rows, row_count=len(rows)), plan.sheets[1]])
        if rules:
            plan = self.reader.with_rules(plan)
            self.context = plan.metadata["metric_completeness_by_date"][DAY]
            self.context["sources"].update(source_pair(dated["ordered_nm_ids"], omitted))
            if activity == "unknown":
                del self.context["sources"][evidence.STOCK]
        table.save(self.reader.runtime, plan, now=PIN.astimezone(timezone.utc))
        return [n for n in roster if n % 2]

    def build(self, *requested, period=True, group_blocks=True):
        runtime = self.reader.runtime
        block = table.SheetVitrinaV1WebVitrinaBlock(runtime=runtime, now_factory=lambda: PIN, group_blocks=group_blocks)
        # Only the published roster knows which products were in left.
        config = [replace(item, group="right") for item in self.reader.config]
        labels = [dict(group_key=k, label=k) for k in ("left", "right")]
        dates = dict(date_from=DAY, date_to=DAY) if period else dict(as_of_date=DAY)
        with table.groups.window_read_context(runtime.db_path, runtime_dir=runtime.runtime_dir), \
                patch.object(vitrina_catalog, "reporting_config", return_value=(config, {})), \
                patch.object(vitrina_catalog, "reporting_groups", return_value=labels):
            contract = block.build(page_route="/", read_route="/read", **dates,
                                   output_row_ids=frozenset(requested) if requested else None)
        rows = {r.row_id: r for r in contract.rows}
        if requested:
            self.assertEqual(set(rows), set(requested))
        return rows

    def test_compact_matches_full_and_confirmation_uses_the_displayed_pair(self):
        for activity, opens, count in (("idle", 36, 342), ("unknown", 35, 338), ("orders", 36, 342)):
            for rules in (False, True):
                with self.subTest(activity=activity, rules=rules):
                    roster = self.publish(activity=activity, rules=rules)
                    self.assertEqual(len(roster), opens)
                    expected = {OPEN: opens, VIEW: count, CTR: opens / count}
                    full = self.build()
                    self.assertTrue(expected.keys() <= full.keys())
                    for rows in (full, self.build(CTR), self.build(CTR, OPEN, VIEW),
                                 self.build(CTR, period=False)):
                        for key in expected.keys() & rows.keys():
                            cell = rows[key].presentation_by_date[DAY]
                            self.assertEqual(rows[key].values_by_date[DAY], expected[key])
                            self.assertCountEqual(cell["calculation_scope"], [f"SKU:{n}" for n in roster])
                            self.assertEqual(cell["completeness_state"], "complete", cell.get("quality_reason"))
                            self.assertEqual(cell["missing_sku_count"], 0)
                            self.assertEqual("metric_day_rule" in cell, rules)

    def test_missing_view_or_wrong_sum_is_not_confirmed(self):
        for changes in (dict(lost=67), dict(changed=67)):
            self.publish(**changes)
            for rows in (self.build(), self.build(CTR, OPEN, VIEW)):
                self.assertEqual(rows[OPEN].values_by_date[DAY], 36)
                self.assertEqual(rows[VIEW].values_by_date[DAY], 338 if "lost" in changes else 343)
                self.assertEqual(rows[CTR].values_by_date[DAY], "" if "lost" in changes else 36/343)
                for key in (VIEW, CTR):
                    self.assertNotEqual(rows[key].presentation_by_date[DAY]["completeness_state"], "complete")

    def test_equal_ratio_cannot_hide_a_different_pair_or_a_smaller_roster(self):
        self.publish(overrides={67: (3, 23)})
        for rows in (self.build(), self.build(CTR)):
            self.assertEqual(rows[CTR].values_by_date[DAY], 38/361)
            self.assertEqual(38/361, 36/342)
            self.assertEqual(rows[CTR].presentation_by_date[DAY]["completeness_state"], "unknown_scope")
        # With identical rates, changing the identities alone is also invisible in the sums.
        with patch.object(sys.modules[__name__], "views", return_value=10):
            for missing_sheet, missing_source in ((67, None), (None, 67), (67, 69), (67, 67)):
                with self.subTest(sheet=missing_sheet, source=missing_source):
                    self.publish(overrides={missing_sheet: None} if missing_sheet else {},
                                 omitted=[missing_source] if missing_source else [])
                    for rows in (self.build(), self.build(CTR)):
                        self.assertEqual(rows[CTR].values_by_date[DAY], .1)
                        state = rows[CTR].presentation_by_date[DAY]["completeness_state"]
                        self.assertEqual(state, "complete" if missing_source == missing_sheet else "unknown_scope")

    def test_dated_inputs_and_comparability_are_required_even_for_optional_sku(self):
        roster = self.publish()
        context = self.context
        spec = next(p["levels"]["GROUP"] for p in context["rules"]["policies"].values()
                    if p["levels"].get("GROUP", {}).get("key") == "ctr")
        members = [n for n in IDS if n % 2]
        for change in ("baseline", "date", "version", "scope", "lost_day", "one_sided", "both_missing", "incompatible"):
            proof = evidence.Evidence(deepcopy(context))
            self.assertEqual(proof.activity[67], "inactive")
            if change == "date":
                proof.scope["business_date"] = "2026-12-13"
            elif change == "version":
                proof.scope["scope_version"] = "stale"
            elif change == "scope":
                del proof.scope["applicable_nm_ids"]
            elif change == "lost_day":
                proof.scope = None
            elif change == "incompatible":
                proof.fact(evidence.SELLER, 67, "open_card_count")["comparable"] = False
            elif change in ("one_sided", "both_missing"):
                del proof.sources[evidence.SELLER]["facts"]["67"]["view_count"]
                if change == "both_missing":
                    del proof.sources[evidence.ORDERS]["facts"]["67"]["open_card_count"]
            value = proof.calculation(spec, CTR, members)
            if change == "baseline":
                self.assertEqual(value["covered_nm_ids"], roster)
                self.assertEqual(value["value"], 36/342)
            elif change == "both_missing":
                self.assertEqual(value["covered_nm_ids"], [n for n in roster if n != 67])
                self.assertEqual(value["value"], 35/338)
            else:
                self.assertEqual(value, {}, change)


if __name__ == "__main__":
    main()
