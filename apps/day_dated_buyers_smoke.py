"""Offline checks of dated buyer/funnel coverage from transport to publication."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import day_publication_inputs_smoke as bridge, day_sources_smoke as prod
from apps.metric_day_inputs_smoke import DAY, TODAY, ev, metrics
from packages.application import day_material_coverage as final, day_sources as sources
from packages.application import sheet_vitrina_v1_live_plan as live, wb_buyer_authenticated_observations as buyer
from packages.application.cycle_catalog_scopes import build_scopes, shadow_completeness
from packages.application.sales_funnel_history_block import transform_legacy_payload
from packages.contracts.prices_snapshot_block import ObservedPricesSnapshotSuccess, PricesSnapshotItem
from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item
from packages.contracts.seller_funnel_snapshot_block import SellerFunnelSnapshotItem, SellerFunnelSnapshotSuccess
from packages.contracts.web_source_snapshot_block import WebSourceSnapshotItem, WebSourceSnapshotSuccess

IDS = [101, 102]
CONFIG = [ConfigV2Item(n, True, str(n), "other", i) for i, n in enumerate(IDS)]
SLOT = bridge.SheetVitrinaV1TemporalSlot("yesterday_closed", DAY, DAY)
SALE_PRICE, WALLET, DISCOUNT = "price_seller_discounted", "buyer_wallet_price_rub", "effective_nonwallet_discount"
AVG = "avg_" + DISCOUNT
TOTAL, GROUP = "TOTAL|" + AVG, "GROUP:other|" + AVG


def capture(key, payload, ids=IDS):
    status, data = live._capture_live_source(source_key=key, column_date=DAY, requested_nm_ids=ids,
        temporal_slot=SLOT.slot_key, temporal_policy=live.SOURCE_TEMPORAL_POLICIES[key], loader=lambda: payload)
    return status, sources.source_receipt(key, DAY, ids, status, data)


class BuyerCoverage(TestCase):
    def setUp(self):
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("offline only")))
        self.t = t = bridge.BridgeTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        t.now = prod.PIN + timedelta(minutes=1)
        self.membership(False)
        self.block = live.SheetVitrinaV1LivePlanBlock(t.runtime, now_factory=lambda: t.now)
        self.seller([PricesSnapshotItem(n, 600, 500) for n in IDS])
        t.values.update({"SKU:101|"+WALLET: 360, "SKU:101|"+DISCOUNT: .2, "SKU:102|"+WALLET: "",
                         "SKU:102|"+DISCOUNT: "", TOTAL: .2, GROUP: .2})

    def seller(self, rows, ids=IDS, **diagnostics):
        evidence = dict(source_observed_at=prod.EVENING, requested_nm_ids=ids, batch_count=1)
        payload = ObservedPricesSnapshotSuccess("success", DAY, len(rows), rows, {**evidence, **diagnostics})
        self.seller_status, self.t.receipts[ev.PRICE] = capture(ev.PRICE, payload, ids)
        self.t.values.update({"SKU:101|"+SALE_PRICE: 500, "SKU:102|"+SALE_PRICE: ""})
        return payload

    def membership(self, included):
        self.t.execute_sql("UPDATE sheet_vitrina_v1_nomenclature_items SET catalog_settings_json=? WHERE nm_id=102",
            (json.dumps(dict(assortment_history=[dict(effective_date=DAY, in_assortment=included)])),))

    def collect(self, *, both=False, state="partial", age=0):
        runtime = self.t.runtime
        buyer.begin_run(runtime, run_id="observed", started_at=prod.EVENING, requested_nm_ids=IDS,
                        catalog_slot_id="batch")
        for nm in (IDS if both else IDS[:1]):
            buyer.append_observation(runtime, run_id="observed", observation=dict(nm_id=nm, measured_at=prod.EVENING,
                status="observed", buyer_wallet_price_rub=360, buyer_nonwallet_price_rub=400 if nm == 101 else 300,
                effective_nonwallet_discount=.2 if nm == 101 else .4, seller_discounted_price_rub=500,
                seller_measured_at=(datetime.fromisoformat(prod.EVENING)-timedelta(seconds=age)).isoformat(),
                auth_run_reference="run", profile_reference="profile"))
        buyer.finish_run(runtime, run_id="observed", finished_at=prod.EVENING, status=state,
                         remaining_nm_ids=[] if both else [102])
        loaded = self.block._load_live_sources(CONFIG, [SLOT], None, source_keys={ev.BUYER})
        status = next(s for s in loaded.statuses if s.source_key == ev.BUYER)
        self.t.receipts[ev.BUYER] = loaded.slot_lookups[SLOT.slot_key].day_sources[ev.BUYER]
        return status

    def finish(self, status, mutate=None):
        t = self.t
        plan = final.keep_source_outcomes(t.plan(), [self.seller_status, status], DAY, TODAY)
        if mutate:
            mutate(plan.metadata["sku_catalog_scopes"]["day_scopes"][DAY])
        plan = final.attach_final_coverage(prod.read_plan(plan), runtime=t.runtime, state=t.state, business_day=TODAY)
        ctx = plan.metadata["metric_completeness_by_date"][DAY]
        return plan, metrics.evaluate_day(ctx, values=t.values, today=TODAY)["cells"]

    def _publish_observed_pair(self, *, replace_reference):
        from packages.application import vitrina_catalog
        self.membership(True)
        t = self.t
        bridge.CalculationParametersBlock(runtime=t.runtime)
        bridge.ProxyV4ParametersBlock(runtime=t.runtime)
        t.values.update({"SKU:102|"+SALE_PRICE: 500, "SKU:102|"+WALLET: 360,
                         "SKU:102|"+DISCOUNT: .4, TOTAL: .3, GROUP: .3})
        status = self.collect(both=True, state="completed")
        # The real compact renderer creates its own derived CTR rows.
        t.values = {k: v for k, v in t.values.items() if not k.endswith("|ctr")}
        initial = t.plan()
        receipt = t.receipts[ev.BUYER]
        cells = initial.metadata["server_cell_presentation"] = {}
        for nm in IDS:
            fact = receipt["facts"][str(nm)][DISCOUNT]
            obs = dict(measured_at=fact["observed_at"], observation_reference=fact["observation_reference"])
            proof = dict(receipt["projection_binding"], source_key=ev.BUYER, metric_key=DISCOUNT,
                         business_date=DAY, metric_observations=[obs], requested_count=1, daily_covered_count=1)
            cells[f"SKU:{nm}|{DISCOUNT}"] = {DAY: dict(source_provenance=proof)}
        with patch.object(t, "plan", return_value=initial):
            plan, _ = self.finish(status)
        key = "SKU:101|" + DISCOUNT
        if replace_reference:
            proof = plan.metadata["server_cell_presentation"][key][DAY]["source_provenance"]
            proof["metric_observations"][0]["observation_reference"] += "-changed"
        with patch.object(vitrina_catalog, "reporting_config", return_value=(CONFIG, {})):
            prepared = t.provider.prepare(plan, t.state, bridge.STAMP)
        t.service.observe(DAY, "main", operation_id="observed-pair", started_at=t.now.isoformat(),
                          planned_at=bridge.STAMP, prepared=prepared)
        accepted = bridge.pub.status(t.runtime, DAY, "main")["accepted"]["cells"]
        diag = bridge.pub.committed_result(t.runtime, DAY, "main")["diagnostics"]
        reasons = [r for r in diag["reasons"] if r["source"] == ev.BUYER]
        self.assertEqual(key in accepted, not replace_reference)
        if replace_reference:
            self.assertNotIn(TOTAL, accepted)
            self.assertTrue(any(r["nm_id"] == 101 and r["code"] == "discount_observation_conflict"
                                for r in reasons), reasons)
        else:
            self.assertEqual(reasons, [])

    def test_publication_uses_final_observation_after_coverage_was_bound(self):
        self._publish_observed_pair(replace_reference=True)

    def test_publication_accepts_matching_observation(self):
        self._publish_observed_pair(replace_reference=False)

    def test_real_partial_projection_only_excluded_missing(self):
        status = self.collect(age=300)
        self.assertEqual((status.kind, status.missing_nm_ids), ("incomplete", [102]))
        self.assertFalse(self.t.receipts[ev.BUYER]["response_complete"])
        plan, cells = self.finish(status)
        raw = prod.output(plan)[ev.BUYER]
        self.assertEqual(raw["transport_kind"], "incomplete")
        self.assertEqual(raw["calculations"][TOTAL]["covered_nm_ids"], [101])
        self.assertEqual(raw["received_nm_ids"], [101])
        for key in (WALLET, DISCOUNT):
            self.assertFalse(cells["SKU:102|"+key]["required"])
        for key in (TOTAL, GROUP, "SKU:101|"+WALLET, "SKU:101|"+DISCOUNT):
            self.assertEqual(cells[key]["completeness_state"], "complete", cells[key])
        self.t.observe(plan=plan)
        body = bridge.pub.status(self.t.runtime, DAY, "main")["accepted"]
        self.assertNotIn(ev.BUYER, body["gaps"])
        self.assertEqual(body["coverage"][ev.BUYER], ["report:"+DAY, "sku:101"])
        self.assertEqual(body["sources"][ev.BUYER]["requested"], ["report:"+DAY, "sku:101", "sku:102"])
        self.assertEqual(body["sources"][ev.BUYER]["received"], ["report:"+DAY, "sku:101"])
        self.assertEqual([body["cells"][key]["fields"][0] for key in
            (TOTAL, GROUP, "SKU:101|"+WALLET, "SKU:101|"+DISCOUNT)], [.2, .2, 360, .2])

    def test_even_observed_excluded_discount_does_not_enter_the_mean(self):
        status = self.collect(both=True, state="completed")
        self.t.values.update({"SKU:102|"+DISCOUNT: .4, "SKU:102|"+WALLET: 360})
        plan, cells = self.finish(status)
        self.assertEqual(prod.output(plan)[ev.BUYER]["calculations"][TOTAL]["value"], .2)
        self.assertFalse(cells[TOTAL]["reasons"] or cells[GROUP]["reasons"])
        self.t.values[TOTAL] = .3
        self.assertTrue(self.finish(status)[1][TOTAL]["reasons"])

    def test_scope_failure_and_active_omission_reject_the_exception(self):
        status = self.collect()
        for mutate in (lambda scope: scope.update(unknown_assortment_nm_ids=[102]),
                       lambda scope: scope.update(applicable_nm_ids=IDS),
                       lambda scope: scope.update(auto_required_nm_ids=IDS)):
            self.assertTrue(self.finish(status, mutate)[1][TOTAL]["reasons"])
        self.membership(True)
        plan, cells = self.finish(status)
        self.assertTrue(cells["SKU:102|"+WALLET]["reasons"] and cells[TOTAL]["reasons"])
        self.t.observe(plan=plan)
        body = bridge.pub.status(self.t.runtime, DAY, "main")["accepted"]
        self.assertIn(ev.BUYER, body["gaps"])
        self.assertIn("sku:102", body["coverage"][ev.BUYER])

    def test_mismatched_attempt_counts_foreign_id_and_tampered_batches(self):
        status = self.collect()
        for change in (dict(covered_count=2), dict(requested_count=1), dict(missing_nm_ids=[999]), dict(kind="error")):
            self.assertTrue(self.finish(replace(status, **change))[1][TOTAL]["reasons"], change)
        projection = buyer.load_daily_projection(self.t.runtime, DAY, IDS)
        for name in ("foreign", "duplicate", "count", "missing", "coverage"):
            sample = deepcopy(projection)
            if name == "foreign":
                sample["items"][0]["nm_id"] = 999
            elif name == "duplicate":
                sample["items"].append(sample["items"][0])
            elif name == "count":
                sample["requested_count"] = 3
            elif name == "missing":
                sample["missing_nm_ids"] = [101]
            else:
                sample["diagnostics"]["metric_coverage"][DISCOUNT]["covered_count"] = 2
            payload = live.authenticated_buyer_projection_payload(sample, business_date=DAY)
            wrong, self.t.receipts[ev.BUYER] = capture(ev.BUYER, payload)
            self.assertTrue(self.finish(wrong)[1][TOTAL]["reasons"], name)

    def test_invalid_discount_does_not_erase_independently_measured_wallet(self):
        status = self.collect(age=301)
        _, cells = self.finish(status)
        self.assertFalse(cells["SKU:101|"+WALLET]["reasons"])
        self.assertTrue(cells["SKU:101|"+DISCOUNT]["reasons"] and cells[TOTAL]["reasons"])

    def test_both_prices_omit_only_the_excluded_sku(self):
        self.seller([PricesSnapshotItem(101, 600, 500)])
        early = self.t.receipts[ev.PRICE]
        self.assertFalse(early["response_complete"])
        plan, cells = self.finish(self.collect(age=300))
        bound = prod.output(plan)[ev.PRICE]
        self.assertTrue(bound["response_complete"])
        self.assertEqual(bound["observation_version"], early["observation_version"])
        self.assertNotEqual(bound["version"], early["version"])
        self.assertEqual((bound["received_nm_ids"], bound["missing_nm_ids"]), ([101], [102]))
        self.assertNotIn("102", bound["facts"])
        self.assertFalse(cells["SKU:102|"+SALE_PRICE]["required"])
        keys = ["SKU:101|"+SALE_PRICE, "SKU:101|"+WALLET, "SKU:101|"+DISCOUNT, GROUP, TOTAL]
        for key in keys:
            self.assertEqual(cells[key]["completeness_state"], "complete", cells[key])
        self.t.observe(plan=plan)
        body = bridge.pub.status(self.t.runtime, DAY, "main")["accepted"]
        for source in (ev.BUYER, ev.PRICE):
            self.assertNotIn(source, body["gaps"])
            self.assertEqual(body["coverage"][source], ["report:"+DAY, "sku:101"])
            self.assertEqual(body["sources"][source]["requested"], ["report:"+DAY, "sku:101", "sku:102"])
            self.assertEqual(body["sources"][source]["received"], ["report:"+DAY, "sku:101"])
        self.assertEqual([body["cells"][key]["fields"][0] for key in keys], [500, 360, .2, .2, .2])

    def test_saved_seller_snapshot_counts_closure_without_shrinking_the_original_request(self):
        payload = self.seller([PricesSnapshotItem(101, 600, 500)])
        self.t.runtime.save_temporal_source_slot_snapshot(source_key=ev.PRICE, snapshot_date=DAY,
            snapshot_role=live.TEMPORAL_ROLE_ACCEPTED_CURRENT, captured_at=DAY+"T16:00:10Z", payload=payload)
        status, stored = self.block._capture_current_snapshot_closed_day_from_accepted_current(
            source_key=ev.PRICE, temporal_slot=SLOT.slot_key, temporal_policy=live.SOURCE_TEMPORAL_POLICIES[ev.PRICE],
            column_date=DAY, requested_nm_ids=[101])
        self.assertEqual((status.requested_count, status.covered_count, status.missing_nm_ids), (1, 1, []))
        self.seller_status = status
        self.t.receipts[ev.PRICE] = sources.source_receipt(ev.PRICE, DAY, IDS, status, stored)
        plan, cells = self.finish(self.collect())
        self.assertFalse(cells[TOTAL]["reasons"])
        self.assertEqual(prod.output(plan)[ev.PRICE]["requested_nm_ids"], IDS)
        self.assertEqual(prod.output(plan)[ev.PRICE]["source_observed_at"], prod.EVENING)

    def test_omitted_seller_requires_full_request_and_exclusion_on_that_date(self):
        status = self.collect(both=True, state="completed")
        row = PricesSnapshotItem(101, 600, 500)
        payload = self.seller([row])
        for change in (dict(covered_count=2), dict(requested_count=1), dict(missing_nm_ids=[101]),
                       dict(kind="error")):
            receipt = sources.source_receipt(ev.PRICE, DAY, IDS, replace(self.seller_status, **change), payload)
            self.assertFalse(receipt["valid_response"], change)
        for change in (dict(requested_nm_ids=[101]), dict(requested_nm_ids=[101, 101]),
                       dict(batch_count=0), dict(batch_count=True), dict(batch_count="1"),
                       dict(batch_count=2), dict(source_observed_at=prod.CLOSED), dict(zero_fill_applied=True)):
            self.seller([row], **change)
            self.assertFalse(self.t.receipts[ev.PRICE]["fresh"], change)
        for other in (101, 999):
            self.seller([row, PricesSnapshotItem(other, 600, 500)])
            self.assertFalse(self.t.receipts[ev.PRICE]["valid_response"])
        self.seller([row], ids=[101])
        self.assertTrue(self.finish(status)[1][TOTAL]["reasons"])
        self.seller([row])
        for change in (dict(unknown_assortment_nm_ids=[102]), dict(applicable_nm_ids=IDS)):
            self.assertFalse(prod.output(self.finish(status, lambda s: s.update(change))[0])[ev.PRICE]["response_complete"])
        self.membership(True)
        self.t.values.update({"SKU:102|"+DISCOUNT: .4, "SKU:102|"+WALLET: 360, TOTAL: .3, GROUP: .3})
        plan, cells = self.finish(status)
        self.assertFalse(prod.output(plan)[ev.PRICE]["response_complete"])
        self.assertFalse(cells["SKU:102|"+WALLET]["reasons"])
        for key in ("SKU:102|"+DISCOUNT, TOTAL, GROUP):
            self.assertTrue(cells[key]["reasons"])

    def test_unconfirmed_active_seller_price_cannot_borrow_excluded_price(self):
        status = self.collect()
        for amount in (None, 0):
            self.seller([PricesSnapshotItem(101, 600, amount), PricesSnapshotItem(102, 600, 500)])
            plan, cells = self.finish(status)
            self.assertFalse(cells["SKU:101|"+WALLET]["reasons"])
            for key in ("SKU:101|"+SALE_PRICE, "SKU:101|"+DISCOUNT, GROUP, TOTAL):
                self.assertEqual(cells[key]["missing_nm_ids"], [101], cells[key])
        self.t.observe(plan=plan)
        body = bridge.pub.status(self.t.runtime, DAY, "main")["accepted"]
        self.assertIn("sku:101", body["gaps"][ev.PRICE]["missing"])
        self.assertEqual(body["cells"]["SKU:101|"+WALLET]["fields"][0], 360)
        for key in ("SKU:101|"+SALE_PRICE, "SKU:101|"+DISCOUNT, GROUP, TOTAL):
            self.assertNotIn(key, body["cells"])

    def test_rebinding_does_not_inherit_an_exemption_or_accept_a_changed_receipt(self):
        self.seller([PricesSnapshotItem(101, 600, 500)])
        plan, _ = self.finish(self.collect())
        bound = prod.output(plan)[ev.PRICE]
        self.assertEqual(prod.output(prod.read_plan(plan))[ev.PRICE], bound)
        damaged = deepcopy(plan)
        prod.output(damaged)[ev.PRICE]["missing_nm_ids"] = []
        self.assertFalse(prod.output(prod.read_plan(damaged))[ev.PRICE]["response_complete"])
        self.membership(True)
        plan.metadata["sku_catalog_scopes"] = self.t.plan().metadata["sku_catalog_scopes"]
        rebound = prod.output(prod.read_plan(plan))[ev.PRICE]
        self.assertFalse(rebound["response_complete"])
        self.assertEqual(rebound["observation_version"], bound["observation_version"])

    def test_invalid_price_on_one_active_sku_keeps_valid_peer_and_wallet(self):
        self.membership(True)
        self.seller([PricesSnapshotItem(101, 600, 500), PricesSnapshotItem(102, 600, 0)])
        self.t.values.update({"SKU:102|"+DISCOUNT: .4, "SKU:102|"+WALLET: 360, GROUP: .3, TOTAL: .3})
        _, cells = self.finish(self.collect(both=True, state="completed"))
        for key in ("SKU:101|"+SALE_PRICE, "SKU:101|"+DISCOUNT, "SKU:102|"+WALLET):
            self.assertEqual(cells[key]["completeness_state"], "complete", cells[key])
        for key in ("SKU:102|"+SALE_PRICE, "SKU:102|"+DISCOUNT, GROUP, TOTAL):
            self.assertEqual(cells[key]["missing_nm_ids"], [102], cells[key])


FAMILIES = {ev.ORDERS, ev.SELLER, ev.SEARCH}


class DatedFunnel(TestCase):
    def setUp(self):
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("offline only")))
        self.t = t = bridge.BridgeTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        t.now = prod.PIN + timedelta(minutes=1)
        self.original_scope = t.plan().metadata["sku_catalog_scopes"]["day_scopes"][DAY]
        t.add(103)
        t.execute_sql("UPDATE sheet_vitrina_v1_nomenclature_items SET catalog_settings_json=? WHERE nm_id=103",
                      (json.dumps(dict(assortment_history=[], pending_from=TODAY)),))
        with bridge.readonly(t.runtime.db_path) as conn:
            self.catalog = build_scopes(bridge.read_catalog_snapshot(conn), legacy_config=[], registry_config=[],
                                        dates=[DAY, TODAY], mode="shadow")
        for n in IDS:
            t.values.update({f"SKU:{n}|orderCount": 1, f"SKU:{n}|orderSum": 400, f"SKU:{n}|open_card_count": 12,
                             f"SKU:{n}|view_count": 100, f"SKU:{n}|cartCount": 4, f"SKU:{n}|addToWishlistCount": 3,
                             f"SKU:{n}|views_current": 100, f"SKU:{n}|orders_current": 1,
                             f"SKU:{n}|position_avg": 10, f"SKU:{n}|ctr_current": .1})
        for prefix in ("TOTAL|", "GROUP:other|"):
            t.values.update({prefix+"total_orderCount": 2, prefix+"total_orderSum": 800,
                             prefix+"weighted_price_seller_discounted": 400})

    def collect(self, *, future=None, prices=False, closure=None):
        def api(request):
            self.assertEqual(request.nm_ids, [101, 102, 103])
            rows = []
            for n in request.nm_ids:
                values = dict(orderCount=1, orderSum=400, openCount=12, cartCount=4, addToWishlistCount=3)
                if n == 103:
                    values = {**dict.fromkeys(values, 0), **(future or {})}
                rows.extend([prod.CLOSED, DAY, n, k, v] for k, v in values.items())
            return transform_legacy_payload(dict(date_from=DAY, date_to=DAY, data=dict(rows=rows), observation=dict(
                source_observed_at=prod.CLOSED, requested_nm_ids=request.nm_ids, batch_count=1)))

        def seller(request):
            items = [SellerFunnelSnapshotItem(n, "", "", *(v if n != 103 else 0 for v in (100, 12, 12)))
                     for n in request.nm_ids]
            return SimpleNamespace(result=SellerFunnelSnapshotSuccess("success", DAY, 3, items, prod.CLOSED))

        def search(request):
            items = [WebSourceSnapshotItem(n, *(v if n != 103 else 0 for v in (100, 10, 1, 10)))
                     for n in (101, 102, 103)]
            return SimpleNamespace(result=WebSourceSnapshotSuccess("success", DAY, DAY, 3, items, prod.CLOSED))

        block = live.SheetVitrinaV1LivePlanBlock(self.t.runtime, now_factory=lambda: self.t.now,
            closed_day_web_source_sync=SimpleNamespace(ensure_closed_day_snapshot=lambda **kw: None),
            sales_funnel_history_block=SimpleNamespace(execute=api), seller_funnel_block=SimpleNamespace(execute=seller),
            web_source_block=SimpleNamespace(execute=search))
        loaded = block._load_live_sources(self.catalog.config("full"), [SLOT], None,
            source_keys=FAMILIES | {ev.PRICE} if prices else FAMILIES, catalog=self.catalog, closure_config=closure)
        self.t.receipts.update(sources.receipts([SLOT], loaded)[DAY])
        return loaded

    def finish(self, statuses):
        plan = final.keep_source_outcomes(self.t.plan(), statuses, DAY, TODAY)
        plan = final.attach_final_coverage(prod.read_plan(plan), runtime=self.t.runtime,
                                            state=self.t.state, business_day=TODAY)
        return plan, plan.metadata["metric_completeness_by_date"][DAY]

    def save_prices(self, requested=IDS, returned=IDS):
        rows = [PricesSnapshotItem(n, 600, 500) for n in returned]
        self.t.runtime.save_temporal_source_slot_snapshot(source_key=ev.PRICE, snapshot_date=DAY,
            snapshot_role=live.TEMPORAL_ROLE_ACCEPTED_CURRENT, captured_at=DAY+"T16:00:10Z",
            payload=ObservedPricesSnapshotSuccess("success", DAY, len(rows), rows,
                dict(source_observed_at=prod.EVENING, requested_nm_ids=requested, batch_count=1)))

    def test_saved_price_request_survives_a_later_creation(self):
        import os
        self.save_prices()
        self.t.values.update({f"SKU:{n}|"+SALE_PRICE: 500 for n in IDS})
        versions = set()
        for mode in ("shadow", "unified"):
            with patch.dict(os.environ, WBC_SKU_CATALOG_CYCLE_MODE=mode):
                self.catalog = replace(self.catalog, mode=mode)
                for closure in (None, CONFIG):
                    loaded = self.collect(prices=True, closure=closure)
                    status = next(s for s in loaded.statuses if s.source_key == ev.PRICE)
                    self.assertEqual(status.missing_nm_ids, [103] if closure is None else [])
                    plan, ctx = self.finish(loaded.statuses)
                    proof = ev.Evidence(ctx)
                    receipt = prod.output(plan)[ev.PRICE]
                    self.assertFalse(proof.issue(ev.PRICE), receipt)
                    self.assertTrue(receipt["valid_response"])
                    self.assertEqual(receipt["requested_nm_ids"], IDS)
                    self.assertEqual(receipt["received_nm_ids"], IDS)
                    self.assertEqual(receipt["missing_nm_ids"], [])
                    versions.add(receipt["observation_version"])
                    for n in IDS:
                        self.assertEqual(proof.fact(ev.PRICE, n, SALE_PRICE)["value"], 500)
                self.t.now += timedelta(seconds=1)
                self.t.observe(plan=plan, operation=mode)
                body = bridge.pub.status(self.t.runtime, DAY, "main")["accepted"]
                self.assertNotIn(ev.PRICE, body["gaps"])
                self.assertEqual(body["sources"][ev.PRICE]["requested"], ["report:"+DAY, "sku:101", "sku:102"])
                for n in IDS:
                    self.assertEqual(body["cells"][f"SKU:{n}|"+SALE_PRICE]["fields"][0], 500)
        self.assertEqual(len(versions), 1)

    def test_saved_price_request_must_match_dated_candidates_independently_of_rows(self):
        for requested, returned in (([101], [101]), ([101, 102, 103], IDS), ([101, 102, 999], IDS),
                                    ([101, 102, 102], IDS), (IDS, [101]), (IDS, [101, 102, 103])):
            with self.subTest(requested=requested, returned=returned):
                self.save_prices(requested, returned)
                loaded = self.collect(prices=True, closure=CONFIG)
                plan, ctx = self.finish(loaded.statuses)
                receipt = prod.output(plan)[ev.PRICE]
                self.assertFalse(receipt["response_complete"])
                self.assertTrue(ev.Evidence(ctx).issue(ev.PRICE))
                if requested == IDS and returned == [101]:
                    self.assertEqual(receipt["missing_nm_ids"], [102])
                else:
                    self.assertFalse(receipt["valid_response"])
        self.save_prices()
        self.catalog = replace(self.catalog, rows=tuple(dict(r, pending_from="unknown") for r in self.catalog.rows))
        self.collect(prices=True, closure=CONFIG)
        self.assertFalse(self.t.receipts[ev.PRICE]["valid_response"])

    def test_issued_three_dated_two_preserves_real_query_and_publication_coverage(self):
        loaded = self.collect()
        self.assertEqual([(s.kind, s.requested_count, s.covered_count) for s in loaded.statuses],
                         [("success", 3, 3)] * 3)
        self.assertEqual(list(shadow_completeness(self.catalog, loaded)["by_date"][DAY]), ["101", "102"])
        plan, ctx = self.finish(loaded.statuses)
        self.assertEqual(ctx["day_scope"], self.original_scope)
        self.assertEqual(self.catalog.later_creations(TODAY), [])
        damaged = replace(self.catalog, rows=tuple(dict(r, pending_from="unknown") for r in self.catalog.rows))
        self.assertEqual(damaged.later_creations(DAY), [])
        proof = ev.Evidence(ctx)
        for key in FAMILIES:
            self.assertEqual(proof.projected_zeros[key], {103})
            self.assertEqual(proof.covered[key], set(IDS))
            self.assertFalse(proof.issue(key))
        self.t.observe(plan=plan)
        body = bridge.pub.status(self.t.runtime, DAY, "main")["accepted"]
        self.assertEqual(body["evidence"]["later_creation_zero_rows"], {k: [103] for k in FAMILIES})
        for key in FAMILIES:
            self.assertEqual(body["coverage"][key], ["report:"+DAY, "sku:101", "sku:102"])
            self.assertEqual(body["sources"][key]["received"], body["coverage"][key]+["sku:103"])
            self.assertNotIn(key, body["gaps"])
        for prefix in ("SKU:101|", "SKU:102|", "GROUP:other|total_", "TOTAL|total_"):
            for key in ("orderCount", "orderSum"):
                self.assertEqual(body["cells"][prefix+key]["fields"][0], self.t.values[prefix+key])

    def test_real_publication_later_zeros_match_but_wrong_key_and_positive_block(self):
        import os
        from packages.application.day_publication_inputs import _project
        from packages.application.day_publication_readback import _result
        t = self.t
        os.environ["WBC_SKU_CATALOG_CYCLE_MODE"] = "unified"
        loaded = self.collect()
        keys = ("orderCount", "orderSum", "open_card_count", "view_count", "cartCount",
                "addToWishlistCount", "views_current", "orders_current", "position_avg", "ctr_current")
        t.values.update({"SKU:103|" + key: 0 for key in keys})
        t.values = {rid: v for rid, v in t.values.items()
                    if rid.split("|")[-1] in keys + ("total_orderCount", "total_orderSum")}
        plan, _ = self.finish(loaded.statuses)
        bridge.CalculationParametersBlock(runtime=t.runtime)
        bridge.ProxyV4ParametersBlock(runtime=t.runtime)
        with bridge.window_read_context(t.runtime.db_path, runtime_dir=t.runtime.runtime_dir):
            actual = _project(t.runtime, plan, t.state, bridge.STAMP, t.now)
        accepted = t.service.observe(DAY, "main", operation_id="orders", started_at=t.now.isoformat(),
            planned_at=bridge.STAMP, prepared=t.provider.prepare(plan, t.state, bridge.STAMP))["accepted"]
        self.assertEqual(len(accepted["cells"]), 26)
        self.assertEqual(accepted["evidence"]["later_creation_zero_cells"]["SKU:103|ctr_current"], ev.SEARCH)
        self.assertTrue(_result(accepted, actual)["matches"])
        ctr = actual["SKU:103|ctr_current"]
        ctr["fields"][0] = 1
        self.assertFalse(_result(accepted, actual)["matches"])
        ctr["fields"][0] = 0
        cell = actual["SKU:103|orderCount"]
        for bad in (False, 1, -1, "0"):
            cell["fields"][0] = bad
            self.assertFalse(_result(accepted, actual)["matches"])
        cell["fields"][0] = 0
        cell["metric_key"] = "orderSum"
        self.assertFalse(_result(accepted, actual)["matches"])

    def test_actual_order_is_never_removed_even_for_a_later_creation(self):
        loaded = self.collect(future=dict(orderCount=1, orderSum=700))
        self.assertEqual(self.t.receipts[ev.ORDERS]["sku_values"]["orderSum"]["103"], 700)
        observations = shadow_completeness(self.catalog, loaded)["by_date"][DAY]
        scope = self.catalog.day_scope(DAY, {int(n): row["observations"] for n, row in observations.items()})
        self.assertIn(103, scope["ordered_nm_ids"])
        self.assertIn(103, scope["unmapped_nm_ids"])
        self.assertNotIn("observed_zero_nm_ids", self.t.receipts[ev.ORDERS])

    def test_non_order_activity_is_not_an_empty_card(self):
        loaded = self.collect(future=dict(openCount=2))
        _, ctx = self.finish(loaded.statuses)
        self.assertEqual(ev.Evidence(ctx).issue(ev.ORDERS), "unexpected_sku")

    def test_no_exemption_for_unknown_roster_lost_or_tampered_rows(self):
        loaded = self.collect()
        _, ctx = self.finish(loaded.statuses)
        for change in ("no_witness", "unknown", "lost", "foreign", "changed", "positive", "missing_proof", "failed"):
            bad = deepcopy(ctx)
            receipt = bad["sources"][ev.ORDERS]
            if change == "no_witness":
                bad.pop("later_creations")
            elif change == "unknown":
                bad["day_scope"]["unknown_assortment_nm_ids"] = [101]
            elif change == "lost":
                receipt["received_nm_ids"].remove(102)
            elif change == "foreign":
                receipt["expected_nm_ids"].append(999)
            elif change == "changed":
                receipt["sku_values"]["orderSum"]["103"] = 400
            elif change == "positive":
                receipt["facts"]["103"]["orderCount"]["value"] = 1
            elif change == "missing_proof":
                receipt.pop("zero_row_digest")
            else:
                receipt["complete"] = False
            self.assertTrue(ev.Evidence(bad).issue(ev.ORDERS), change)


if __name__ == "__main__":
    main()
