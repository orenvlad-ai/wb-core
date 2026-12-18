"""Offline buyer observation -> sealed Ready -> dated group / store -> compact table."""
from copy import deepcopy
from dataclasses import replace
from datetime import timezone
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import day_buyer_activity_smoke as fixtures, day_group_ctr_smoke as groups, metric_day_completeness_smoke as facts
from apps.day_dated_buyers_smoke import AVG, DAY, DISCOUNT, SLOT, TOTAL, capture, live, sources
from apps.day_sources_smoke import PIN, output, read_plan
from apps.ready_publication_smoke import save
from packages.application import metric_day_evidence as evidence, vitrina_catalog
from packages.application.calculation_parameters import CalculationParametersBlock
from packages.application.calculation_parameters_v4 import ProxyV4ParametersBlock
from packages.application.sheet_vitrina_v1_web_vitrina import SheetVitrinaV1WebVitrinaBlock
from packages.application.web_vitrina_compact_table import CELL_FIELDS, compact_adapter_payload
from packages.application.web_vitrina_gravity_table_adapter import build_web_vitrina_gravity_table_adapter
from packages.application.web_vitrina_view_model import build_web_vitrina_view_model


LEFT, RIGHT = ("GROUP:" + group + "|" + AVG for group in ("left", "right"))


class DiscountTable(TestCase):
    @classmethod
    def setUpClass(cls):
        for fixture in (fixtures.DailyPrices, groups.GroupCTR):
            fixture.setUpClass()
            cls.addClassCleanup(fixture.doClassCleanups)
        cls.runtime = groups.GroupCTR.runtime
        CalculationParametersBlock(runtime=cls.runtime)
        ProxyV4ParametersBlock(runtime=cls.runtime)
        cls.metrics = groups.GroupCTR.metrics
        cls.formulas = groups.GroupCTR.formulas

    def materialize(self, activity="idle", *, pending=None, sample=0, previous=False, publication="test"):
        at = fixtures.DailyPrices.samples[sample][0]["diagnostics"]["slot_started_at"]
        projection = fixtures.buyer.freeze_daily_projection(fixtures.DailyPrices.runtime,
            publication_key=f"{publication}-{sample}", business_date=DAY, requested_nm_ids=fixtures.IDS,
            cutoff_at=at, slot_started_at=at)
        catalog, public = fixtures.catalog(activity=activity, pending=pending, with_scopes=True)
        dated = public["day_scopes"][DAY]
        self.config = list(reversed(catalog.config("full")))
        data = fixtures.projection_payload(projection, business_date=DAY)
        status, receipt = capture(sources.BUYER, data, fixtures.IDS)
        self.buyer_status = status
        lookups = SimpleNamespace(column_date=DAY, day_sources={sources.BUYER: receipt},
                                  authenticated_buyer_lookup=live._index_items_by_nm_id(data),
                                  history_lookup={n: {"openCount": 1} for n in fixtures.IDS})
        slot = SLOT.slot_key
        inputs = live.TemporalLiveSources([SLOT], [status], {slot: lookups}, {})
        working = catalog.config("working", DAY, selected_ids=dated["applicable_nm_ids"])
        evaluator = live._MetricEvaluator(enabled_config=self.config, metrics_by_key=self.metrics,
            formulas_by_id=self.formulas, live_sources=inputs, working_config_by_slot={slot: working},
            discount_by_slot=None if previous else {slot: live._discount_config(catalog, public, DAY)})
        # Populate the funnel evaluator first. Its denominator must stay different.
        keys = ("total_open_card_count", "open_card_count", AVG, DISCOUNT)
        rows = [row for key in keys for row in live._build_metric_rows(self.metrics[key], self.config, evaluator, [SLOT])]
        self.assertEqual(rows[0][2], len(working))
        self.assertEqual(evaluator.resolve_total(keys[0], slot), len(working))
        self.live_left = evaluator.resolve_group(AVG, "left", slot)
        cells = live._merge_cell_presentations(
            live.evaluator_scope_presentation(rows=rows, slots=[SLOT], evaluator=evaluator, current_date=DAY),
            live.authenticated_buyer_presentation(rows=rows, slots=[SLOT], live_sources=inputs, evaluator=evaluator))
        plan = fixtures.make_plan(DAY)
        sheet = replace(plan.sheets[0], rows=rows, header=["label", "key", DAY], row_count=len(rows), column_count=3)
        return replace(plan, sheets=[sheet, plan.sheets[1]], temporal_slots=[SLOT], date_columns=[DAY],
            metadata=dict(sku_catalog_scopes=public, day_sources_v1={DAY: {sources.BUYER: receipt}},
                          server_cell_presentation=cells))

    def delivery(self, plan, *, window=False):
        save(self.runtime, plan, now=PIN.astimezone(timezone.utc))
        return self.read_stored(window=window)

    def read_stored(self, *, window=False):
        ready = self.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=DAY)
        block = SheetVitrinaV1WebVitrinaBlock(runtime=self.runtime, now_factory=lambda: PIN, group_blocks=True)
        # Deliberately move all SKUs to another current group. Only the snapshot is dated.
        config = [replace(item, group="right") for item in self.config]
        labels = [dict(group_key=k, label=k) for k in ("left", "right")]
        with groups.window_read_context(self.runtime.db_path, runtime_dir=self.runtime.runtime_dir), \
                patch.object(vitrina_catalog, "reporting_config", return_value=(config, {})), \
                patch.object(vitrina_catalog, "reporting_groups", return_value=labels):
            params = dict(date_from=DAY, date_to=DAY, output_row_ids=frozenset([LEFT])) if window else dict(as_of_date=DAY)
            contract = block.build(page_route="/", read_route="/read", **params)
        wire = compact_adapter_payload(build_web_vitrina_gravity_table_adapter(build_web_vitrina_view_model(contract)))
        index = next(i for i, c in enumerate(wire["columns"]) if c["id"] == "date:" + DAY)
        self.wire = {}
        for row in wire["rows"]:
            if row["row_id"] in (TOTAL, LEFT, RIGHT):
                raw = next(cell for cell in row["values"] if cell[0] == index)
                self.wire[row["row_id"]] = (dict(zip(CELL_FIELDS, raw[1:])), row["source_provenance_by_date"])
        return ready, {r.row_id: r for r in contract.rows}

    def verify(self, activity, count, *, pending=None, sample=0, window=False):
        plan = self.materialize(activity, pending=pending, sample=sample)
        ready, rows = self.delivery(plan, window=window)
        receipt = output(ready)[sources.BUYER]
        dated = ready.metadata["sku_catalog_scopes"]["day_scopes"][DAY]
        expected = fixtures.DailyPrices.samples[sample][1]
        ids = fixtures.ACTIVE[1:] if activity == "observed_idle" else fixtures.IDS[:count]
        self.assertEqual(receipt["buyer_applicable_nm_ids"], ids)
        self.assertEqual(receipt["response_complete"], count <= 66)
        raw = next(row[2] for row in ready.sheets[0].rows if row[1] == TOTAL)
        stored = ready.metadata["server_cell_presentation"][TOTAL][DAY]
        self.assertEqual(stored["metric_scope_evidence"]["applicable_scope"], [f"SKU:{n}" for n in ids])
        self.assertEqual(stored["requested_count"], len(ids))
        self.assertEqual(stored["missing_sku_count"], len(set(ids) - expected.keys()))
        self.assertEqual(stored["scope_version"], receipt["scope_version"])
        if not window:
            self.assertEqual(rows["GROUP:left|total_open_card_count"].values_by_date[DAY],
                sum(dated["group_membership"][str(n)] == "left" for n in dated["applicable_nm_ids"]))
        for key in ([LEFT] if window else [TOTAL, LEFT, RIGHT]):
            members = [n for n in ids if key == TOTAL or key.startswith("GROUP:" + dated["group_membership"][str(n)] + "|")]
            if not members:
                continue
            scope = [f"SKU:{n}" for n in members]
            available = [float(expected[n]) for n in members if n in expected]
            mean = sum(available) / len(available)
            missing = len(members) - len(available)
            row = rows[key]
            cell = row.presentation_by_date[DAY]
            packed, provenance = self.wire[key]
            self.assertEqual(row.values_by_date[DAY], mean)
            if key == TOTAL:
                self.assertEqual(raw, mean)
            if key == LEFT:
                self.assertEqual(self.live_left, mean)
            self.assertEqual(cell["calculation_scope"], scope)
            self.assertEqual(cell["missing_sku_count"], missing)
            self.assertEqual(packed["value"], mean)
            self.assertEqual(packed["missing_sku_count"], missing)
            self.assertEqual(packed["completeness_state"], "complete" if receipt["response_complete"] else "partial")
            self.assertEqual(provenance[DAY], cell["source_provenance"])
            self.assertEqual(provenance[DAY]["calculation_scope"], scope)
            self.assertEqual(provenance[DAY]["requested_count"], len(members))
            self.assertEqual(provenance[DAY]["daily_covered_count"], len(available))
            self.assertEqual(provenance[DAY]["scope_version"], dated["scope_version"])
            self.assertEqual(provenance[DAY]["catalog_version"], receipt["catalog_version"])
            self.assertEqual(provenance[DAY]["source_version"], receipt["version"])
            self.assertEqual(provenance[DAY]["response_complete"], receipt["response_complete"])
            if receipt["response_complete"]:
                signed = receipt["calculations"][key]
                self.assertEqual(signed["value"], mean)
                self.assertEqual(signed["covered_nm_ids"], members)
                self.assertEqual(signed["input_versions"]["scope_version"], cell["scope_version"])
            else:
                self.assertFalse(receipt["calculations"])
        return ready, rows

    def with_rules(self, plan, *, independent=True, seller_at=DAY + "T08:00:00+04:00"):
        # Use the real sealed buyer and seller receipts. The two additional
        # coverage inputs are synthetic independent day facts, not evening snapshots.
        ids = fixtures.IDS
        prices = [fixtures.PricesSnapshotItem(n, 800, 700 + n) for n in ids]
        payload = fixtures.ObservedPricesSnapshotSuccess("success", DAY, len(prices), prices,
            dict(source_observed_at=seller_at, requested_nm_ids=ids, batch_count=1))
        seller, output(plan)[sources.PRICE] = capture(sources.PRICE, payload, ids)
        catalog = plan.metadata["sku_catalog_scopes"]
        dated = catalog["day_scopes"][DAY]
        catalog["stock_request_by_date"] = {DAY: dict(facility_ids=facts.FACILITIES,
            sizes_by_nm_id={str(n): [n] for n in ids})}
        pinned = read_plan(plan)
        ctx = evidence.freeze_day(runtime=self.runtime, state=self.runtime.load_current_state(),
            scopes=SimpleNamespace(mode="unified", settings_by_date={}), day=DAY,
            statuses=[self.buyer_status, seller], metadata=pinned.metadata)
        if independent:
            orders = facts.receipt(evidence.ORDERS, ids)
            stocks = facts.receipt(evidence.STOCK, ids)
            for n in ids:
                qty = int(n in dated["ordered_nm_ids"])
                orders["facts"][str(n)] = dict(orderCount=facts.observed(qty), orderSum=facts.observed(qty * 800))
                stocks["facts"][str(n)] = {key: facts.balance(n, 0) for key in (facts.WB, facts.MOS, facts.ORE)}
            ctx["sources"].update({evidence.ORDERS: orders, evidence.STOCK: stocks})
        pinned.metadata["metric_completeness_by_date"] = {DAY: ctx}
        return pinned

    def test_ready_table_including_final_day_rules(self):
        for activity in ("idle", "observed_idle"):
            with self.subTest(activity=activity):
                plan = self.with_rules(self.materialize(activity))
                ready, rows = self.delivery(plan)
                for key in (TOTAL, LEFT):
                    cell = rows[key].presentation_by_date[DAY]
                    packed, proof = self.wire[key]
                    signed = output(ready)[sources.BUYER]["calculations"][key]
                    self.assertEqual(cell["metric_day_rule"], plan.metadata["metric_completeness_by_date"][DAY]["rules"]["version"])
                    self.assertEqual(packed["value"], signed["value"])
                    self.assertEqual(proof[DAY]["calculation_scope"], [f"SKU:{n}" for n in signed["covered_nm_ids"]])
                    self.assertEqual(packed["missing_sku_count"], 0, cell["quality_reason"])
                    self.assertEqual(packed["completeness_state"], "complete")

    def test_idle(self):
        self.verify("idle", 66)

    def test_prior_single_price_projection_through_ready_and_compact_groups(self):
        read = fixtures.buyer._read_daily_projection

        def prior(*args, **kwargs):
            # Reproduce the previous writer before the projection digest is taken.
            projection = read(*args, **kwargs)
            for item in projection["items"]:
                del item["discount_nonwallet_price_rub"]
            return projection

        with patch.object(fixtures.buyer, "_read_daily_projection", prior):
            for sample, seller_at in ((0, None), (2, DAY + "T08:00:00+04:00")):
                plan = self.materialize("unknown", sample=sample, publication="prior")
                ready, _ = self.delivery(self.with_rules(plan, independent=False, seller_at=seller_at))
                receipt = output(ready)[sources.BUYER]
                self.assertEqual(receipt["received_nm_ids"], fixtures.ACTIVE)
                self.assertEqual(receipt["buyer_applicable_nm_ids"], fixtures.IDS[:72])
                self.assertFalse(receipt["response_complete"] or receipt["calculations"])
                for facts_by_key in receipt["facts"].values():
                    wallet, discount = facts_by_key[fixtures.WALLET], facts_by_key[DISCOUNT]
                    self.assertTrue(wallet["latest_valid"] and discount["latest_valid"])
                    self.assertEqual(wallet["nonwallet_value"], discount["nonwallet_value"])
                    self.assertEqual(discount["fresh_in_slot"], sample == 0)
                # The third slot failed. Only the second slot's observations survive.
                expected = fixtures.DailyPrices.samples[0 if sample == 0 else 1][1]
                active = fixtures.ACTIVE
                for key, ids in ((TOTAL, active), (LEFT, active[::2]), (RIGHT, active[1::2])):
                    cell, proof = self.wire[key]
                    self.assertAlmostEqual(cell["value"], float(sum(expected[n] for n in ids) / len(ids)))
                    self.assertEqual(proof[DAY]["daily_covered_count"], len(ids))
                    self.assertEqual(cell["completeness_state"], "partial" if seller_at else "unknown_scope")
                    if seller_at:
                        self.assertEqual(cell["missing_sku_count"], 6 if key == TOTAL else 3)

    def test_prior_single_price_requires_one_authenticated_observation(self):
        prior = deepcopy(fixtures.DailyPrices.samples[0][0])
        for item in prior["items"]:
            del item["discount_nonwallet_price_rub"]
        item = prior["items"][0]
        proofs = item["metric_observations"]

        def reject(*, wallet_valid=True, diagnostics=None, mixed=False, **changes):
            with self.subTest(changes=changes, mixed=mixed, diagnostics=diagnostics is not None):
                data = deepcopy(prior)
                data["items"][0].update(changes)
                if diagnostics is not None:
                    data["diagnostics"] = diagnostics
                if mixed:
                    current = data["items"][1]
                    current["discount_nonwallet_price_rub"] = current["buyer_nonwallet_price_rub"]
                receipt = fixtures.bound(data, fixtures.catalog())
                pair = receipt["facts"]["1"]
                self.assertEqual(pair[fixtures.WALLET]["latest_valid"], wallet_valid)
                self.assertFalse(pair[DISCOUNT]["latest_valid"])
                self.assertNotIn(TOTAL, receipt["calculations"])
                self.assertNotIn(LEFT, receipt["calculations"])

        other = {**proofs, DISCOUNT: dict(proofs[DISCOUNT], observation_reference="other:1")}
        reject(metric_observations=other)
        reject(metric_observations=other, discount_observation_reference="other:1")
        reject(wallet_valid=False, price_observation_reference="first:2", discount_observation_reference="first:2",
               metric_observations={k: dict(v, observation_reference="first:2") for k, v in proofs.items()})
        reject(wallet_valid=False, discount_measured_at=DAY + "T08:02:00+04:00")
        reject(discount_seller_measured_at=fixtures.TOMORROW + "T08:00:00+04:00")
        reject(wallet_valid=False, metric_observations=None)
        reject(wallet_valid=False, metric_observations={k: dict(v, state="daily_preserved") for k, v in proofs.items()})
        reject(wallet_valid=False, metric_observations={k: dict(v, age_seconds=1) for k, v in proofs.items()})
        reject(wallet_valid=False, session_status="login_required")
        reject(seller_currency="USD")
        reject(seller_measured_at=DAY + "T08:01:00+04:00")
        reject(seller_discounted_price_rub=item["seller_discounted_price_rub"] + 1)
        reject(effective_discount_reason="seller_currency_unconfirmed")
        reject(effective_nonwallet_discount=.1)
        reject(mixed=True)
        reject(wallet_valid=False, auth_run_reference="other")
        reject(wallet_valid=False, profile_reference="other")
        diagnostics = prior["diagnostics"]
        reject(wallet_valid=False, diagnostics={k: v for k, v in diagnostics.items() if k != "current_auth_run_reference"})
        reject(wallet_valid=False, diagnostics=dict(diagnostics, projection_policy="legacy_published_cells_preserved_v1"))
        reject(wallet_valid=False, discount_nonwallet_price_rub=None)
        reject(wallet_valid=False, discount_nonwallet_price_rub=item["buyer_nonwallet_price_rub"] - 1)
        for field in ("seller_currency", "seller_measured_at", "seller_discounted_price_rub", "effective_discount_reason"):
            data = deepcopy(prior)
            del data["items"][0][field]
            facts = fixtures.bound(data, fixtures.catalog())["facts"]["1"]
            self.assertFalse(facts[DISCOUNT]["latest_valid"], field)
            self.assertTrue(facts[fixtures.WALLET]["latest_valid"], field)

    def test_prior_single_price_window_and_foreign_row(self):
        read = fixtures.buyer._read_daily_projection

        def swapped(*args, **kwargs):
            previous = read(*args, **kwargs)
            previous["items"][1] = deepcopy(fixtures.DailyPrices.samples[0][0]["items"][1])
            for row in previous["items"]:
                del row["discount_nonwallet_price_rub"]
            return previous

        with patch.object(fixtures.buyer, "_read_daily_projection", swapped):
            plan = self.materialize("unknown", sample=2, publication="swapped")
            ready, _ = self.delivery(self.with_rules(plan, independent=False))
        receipt = output(ready)[sources.BUYER]
        fact = receipt["facts"]["2"][DISCOUNT]
        self.assertFalse(fact["latest_valid"] or fact["fresh_in_slot"])
        self.assertFalse(receipt["facts"]["2"][fixtures.WALLET]["latest_valid"])
        self.assertNotIn(TOTAL, receipt["calculations"])
        self.assertEqual(self.wire[TOTAL][0]["value"], "")

        # The observation is at 08:03. Test both boundaries of [slot, slot + 3h).
        for start, fresh in (("08:03:00", True), ("08:03:00.000001", False), ("05:03:00.000001", True),
                             ("05:03:00", False), ("", None)):
            with self.subTest(slot=start):
                projection = fixtures.buyer.load_daily_projection(fixtures.DailyPrices.runtime, DAY, fixtures.IDS,
                    cutoff_at=DAY + "T09:00:00+04:00", slot_started_at=DAY + "T" + start + "+04:00" if start else "")
                for row in projection["items"]:
                    del row["discount_nonwallet_price_rub"]
                proofs = projection["items"][1]["metric_observations"]
                self.assertIs(proofs[DISCOUNT]["fresh_in_slot"], fresh)
                self.assertIn(TOTAL, fixtures.bound(projection, fixtures.catalog())["calculations"])
                for proof in proofs.values():
                    proof.update(state="daily_preserved" if fresh else "fresh", fresh_in_slot=not fresh)
                self.assertNotIn(TOTAL, fixtures.bound(projection, fixtures.catalog())["calculations"])

    def test_observed_idle(self):
        self.verify("observed_idle", 65)

    def test_late_order_cannot_preserve_an_inactivity_exemption(self):
        plan = self.materialize()
        output(plan)[sources.FUNNEL] = fixtures.collect_receipt(sources.FUNNEL, fixtures.api(ids=[67]), [67])
        ready, rows = self.delivery(plan)
        buyer = output(ready)[sources.BUYER]
        self.assertFalse(buyer["response_complete"] or buyer["calculations"])
        self.assertEqual(buyer["late_positive_nm_ids"], [67])
        stored = ready.metadata["server_cell_presentation"][TOTAL][DAY]
        self.assertEqual(stored["calculation_scope"], [f"SKU:{n}" for n in buyer["buyer_applicable_nm_ids"]])
        self.assertEqual(stored["missing_sku_count"], 1)
        self.assertEqual(plan.metadata["server_cell_presentation"][TOTAL][DAY]["requested_count"], 66)
        for key, count in ((TOTAL, 67), (LEFT, 34)):
            cell = rows[key].presentation_by_date[DAY]
            packed, proof = self.wire[key]
            self.assertEqual(packed["missing_sku_count"], 1)
            self.assertEqual(packed["completeness_state"], "partial")
            self.assertIn("SKU:67", cell["calculation_scope"])
            self.assertEqual(proof[DAY]["requested_count"], count)
            self.assertEqual(proof[DAY]["calculation_scope"], cell["calculation_scope"])

    def test_late_order_with_measured_zero_recomputes_ready(self):
        plan = self.materialize("observed_idle")
        output(plan)[sources.FUNNEL] = fixtures.collect_receipt(sources.FUNNEL, fixtures.api(ids=[1]), [1])
        ready, rows = self.delivery(plan)
        expected = fixtures.DailyPrices.samples[0][1]
        mean = sum(map(float, expected.values())) / len(expected)
        self.assertEqual(next(r[2] for r in ready.sheets[0].rows if r[1] == TOTAL), mean)
        self.assertFalse(output(ready)[sources.BUYER]["response_complete"])
        for key in (TOTAL, LEFT):
            self.assertEqual(rows[key].values_by_date[DAY], mean)
            packed, proof = self.wire[key]
            self.assertEqual(packed["completeness_state"], "partial")
            self.assertEqual(proof[DAY]["daily_covered_count"], 66)
            self.assertEqual(proof[DAY]["requested_count"], 66)

    def test_previous_daily_observations_after_failed_slot(self):
        plan = self.materialize(sample=2)
        ready, rows = self.delivery(plan)
        source = output(ready)[sources.BUYER]
        for key in (TOTAL, LEFT):
            _, proof = self.wire[key]
            self.assertEqual(rows[key].values_by_date[DAY], source["calculations"][key]["value"])
            self.assertEqual(proof[DAY]["fresh_in_slot_count"], 0)
            self.assertEqual(proof[DAY]["daily_covered_count"], proof[DAY]["requested_count"])
            self.assertTrue(all(f["measured_at"].startswith(DAY + "T11:03") for f in proof[DAY]["metric_observations"]))

    def test_lost_or_changed_sku_cannot_be_counted_or_replaced_by_zero(self):
        for lost in (True, False):
            plan = self.materialize()
            data = plan.sheets[0].rows
            row = next(r for r in data if r[1] == "SKU:1|" + DISCOUNT)
            self.assertEqual(row[2], 0)
            if lost:
                data.remove(row)
                plan = replace(plan, sheets=[replace(plan.sheets[0], row_count=len(data)), plan.sheets[1]])
            else:
                row[2] = .5
            _, rows = self.delivery(plan)
            for key, count in ((TOTAL, 66), (LEFT, 33)):
                cell = rows[key].presentation_by_date[DAY]
                packed, proof = self.wire[key]
                self.assertEqual(packed["missing_sku_count"], 1)
                self.assertEqual(packed["completeness_state"], "partial")
                self.assertEqual(proof[DAY]["requested_count"], count)
                self.assertEqual(proof[DAY]["daily_covered_count"], count - 1)
                self.assertEqual(cell["aggregation_evidence"]["missing_nm_ids"], [1])
                self.assertEqual(len(proof[DAY]["metric_observations"]), count - 1)
                self.assertNotIn(f"{count}/{count}", packed["quality_reason"])

    def test_missing_receipt_and_total_presentation_cannot_restore_complete(self):
        plan = self.materialize()
        del plan.metadata["server_cell_presentation"][TOTAL]
        del output(plan)[sources.BUYER]
        _, rows = self.delivery(plan)
        for rid in (TOTAL, LEFT):
            self.assertEqual(rows[rid].values_by_date[DAY], "")
            self.assertEqual(self.wire[rid][0]["completeness_state"], "unknown_scope")

    def test_same_number_from_another_observation_is_not_the_same_source(self):
        key = "SKU:1|" + DISCOUNT
        for change in ("sku", "total", "failed_slot", "date", "reference", "digest", "total_reference"):
            with self.subTest(change=change):
                plan = self.materialize(sample=int(change == "failed_slot"))
                cells = plan.metadata["server_cell_presentation"]
                if change in ("sku", "total"):
                    other = self.materialize(sample=1)
                    selected = key if change == "sku" else TOTAL
                    cells[selected] = other.metadata["server_cell_presentation"][selected]
                elif change == "failed_slot":
                    # Same 66 values and times, but none were observed in the failed window.
                    output(plan)[sources.BUYER] = output(self.materialize(sample=2))[sources.BUYER]
                else:
                    target = cells[TOTAL if change == "total_reference" else key][DAY]["source_provenance"]
                    if change == "digest":
                        target["frozen_input_digest"] = "other"
                    elif change == "date":
                        target["business_date"] = fixtures.TOMORROW
                    else:
                        target["metric_observations"][0]["observation_reference"] = "wrong:1"
                _, rows = self.delivery(plan)
                for rid in (TOTAL, LEFT):
                    cell = rows[rid].presentation_by_date[DAY]
                    packed, proof = self.wire[rid]
                    self.assertNotEqual(packed["completeness_state"], "complete")
                    if packed["completeness_state"] == "partial":
                        self.assertEqual(packed["missing_sku_count"], 1)
                        self.assertEqual(cell["aggregation_evidence"]["missing_nm_ids"], [1])
                        self.assertFalse(any(m["observation_reference"].endswith(":1")
                            for m in proof[DAY]["metric_observations"]))
                    else:
                        self.assertEqual(rows[rid].values_by_date[DAY], "")
                        self.assertEqual(cell["completeness_state"], "unknown_scope")

    def test_date_or_version_conflict_is_not_a_smaller_green_mean(self):
        for change in ("scope", "catalog", "date", "removed", "damaged", "coverage", "membership"):
            with self.subTest(change=change):
                plan = self.materialize()
                catalog = plan.metadata["sku_catalog_scopes"]
                cell = plan.metadata["server_cell_presentation"][TOTAL][DAY]
                if change == "scope":
                    catalog["day_scopes"][DAY]["scope_version"] = "new"
                elif change == "catalog":
                    catalog["catalog_version"] = "new"
                elif change == "date":
                    cell["source_provenance"]["business_date"] = fixtures.TOMORROW
                elif change == "removed":
                    del output(plan)[sources.BUYER]
                elif change == "damaged":
                    output(plan)[sources.BUYER]["version"] = "broken"
                elif change == "membership":
                    catalog["group_membership_by_date"][DAY] = {**catalog["group_membership_by_date"][DAY], "1": "right"}
                else:
                    cell["calculation_scope"] = cell["calculation_scope"][1:]
                _, rows = self.delivery(plan)
                for key in ([LEFT] if change == "membership" else [TOTAL, LEFT]):
                    cell = rows[key].presentation_by_date[DAY]
                    self.assertEqual(rows[key].values_by_date[DAY], "")
                    self.assertEqual(cell["completeness_state"], "unknown_scope")
                    self.assertIsNone(cell["missing_sku_count"])

    def test_new_product_with_an_observation_and_a_real_order(self):
        plan = self.materialize(pending=1, activity="unknown")
        output(plan)[sources.FUNNEL] = fixtures.collect_receipt(sources.FUNNEL, fixtures.api(ids=[1]), [1])
        ready, rows = self.delivery(plan)
        self.assertIn(1, output(ready)[sources.BUYER]["buyer_applicable_nm_ids"])
        self.assertFalse(output(ready)[sources.BUYER]["response_complete"])
        self.assertIn("SKU:1", rows[LEFT].presentation_by_date[DAY]["calculation_scope"])

    def test_unknown_and_positive(self):
        for activity, count in (("unknown", 72), ("orders", 67), ("wb_stock", 67), ("fbs_stock", 67)):
            with self.subTest(activity=activity):
                self.verify(activity, count)

    def test_pending(self):
        for activity, count in (("idle", 66), ("unknown", 72), ("orders", 67), ("fbs_stock", 67)):
            with self.subTest(activity=activity):
                self.verify(activity, count, pending=67)

    def test_group_only_period_without_visible_sku(self):
        self.verify("observed_idle", 65, window=True)
        self.verify("orders", 67, pending=67, window=True)


if __name__ == "__main__":
    main()
