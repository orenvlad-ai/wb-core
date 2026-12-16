"""Offline checks of dated buyer/funnel coverage from transport to publication."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
import sys
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import day_publication_inputs_smoke as bridge, day_sources_smoke as prod
from apps.metric_day_inputs_smoke import DAY, TODAY, ev, metrics
from packages.application import day_material_coverage as final, day_sources as sources
from packages.application import sheet_vitrina_v1_live_plan as live, wb_buyer_authenticated_observations as buyer
from packages.contracts.prices_snapshot_block import ObservedPricesSnapshotSuccess, PricesSnapshotItem
from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item

IDS = [101, 102]
CONFIG = [ConfigV2Item(n, True, str(n), "other", i) for i, n in enumerate(IDS)]
SLOT = bridge.SheetVitrinaV1TemporalSlot("yesterday_closed", DAY, DAY)
WALLET, DISCOUNT = "buyer_wallet_price_rub", "effective_nonwallet_discount"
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
        prices = ObservedPricesSnapshotSuccess("success", DAY, 2, [PricesSnapshotItem(n, 600, 500) for n in IDS],
            dict(source_observed_at=prod.EVENING, requested_nm_ids=IDS, batch_count=1))
        self.seller_status, t.receipts[ev.PRICE] = capture(ev.PRICE, prices)
        t.values.update({"SKU:101|"+WALLET: 360, "SKU:101|"+DISCOUNT: .2, "SKU:102|"+WALLET: "",
                         "SKU:102|"+DISCOUNT: "", TOTAL: .2, GROUP: .2})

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
                seller_measured_at=(prod.datetime.fromisoformat(prod.EVENING)-timedelta(seconds=age)).isoformat(),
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


if __name__ == "__main__":
    main()
