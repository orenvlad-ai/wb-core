"""Offline dated scope -> daily price projection -> sealed final plan."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.day_dated_buyers_smoke import capture, DAY, DISCOUNT, WALLET, TOTAL, buyer, sources
from apps.day_sources_smoke import api, FBS, output, read_plan, receipt as collect_receipt, TOMORROW
from apps.ready_publication_smoke import make_plan
from packages.application.cycle_catalog_scopes import build_scopes
from packages.application.sheet_vitrina_v1_authenticated_buyer import projection_payload
from packages.application.sheet_vitrina_v1_weighted_seller_price import observed_order_price
from packages.contracts.prices_snapshot_block import ObservedPricesSnapshotSuccess, PricesSnapshotItem


IDS = list(range(1, 98))
ACTIVE = IDS[:66]
IDLE = IDS[66:72]
CHANNELS = ("orders", "wb_stock", "fbs_stock")


def catalog(*, activity="idle", included=72, pending=None, with_scopes=False):
    items = [dict(nm_id=n, item_id=str(n), in_assortment=n <= included,
                  product_type="left" if n % 2 else "right") for n in IDS]
    if pending:
        items[pending-1].update(in_assortment=None, assortment_state="pending")
    if activity == "observed_idle":
        for item in items:
            item.update(in_assortment=item["nm_id"] in ACTIVE, product_type="left")
    snapshot = SimpleNamespace(version="dated", items=items, groups=[], settings_on=lambda r, d: r,
                               select=lambda kind: items[:76] if kind == "visible" else items)
    scopes = build_scopes(snapshot, legacy_config=[], registry_config=[], dates=[DAY], mode="unified")
    # Large differences in order weight must not change the arithmetic mean of SKU discounts.
    observations = {n: {"orders": dict(known=True, row_present=True, value=n)} for n in ACTIVE}
    for n in IDLE + ([pending] if pending and pending not in IDLE else []):
        observations[n] = {key: dict(known=True, row_present=True, day_coverage="complete", value=0)
                           for key in CHANNELS}
        if activity == "unknown":
            observations[n]["wb_stock"].pop("day_coverage")
        if activity in CHANNELS and n == IDLE[0]:
            observations[n][activity]["value"] = 1
    if activity == "observed_idle":
        observations[1] = {key: dict(known=True, row_present=True, day_coverage="complete", value=0)
                           for key in CHANNELS}
    proof = scopes.public({DAY: observations})
    return (scopes, proof) if with_scopes else proof


def plan(projection, roster):
    payload = projection_payload(projection, business_date=DAY)
    _, receipt = capture(sources.BUYER, payload, IDS)
    return replace(make_plan(DAY, TOMORROW), metadata=dict(sku_catalog_scopes=roster,
                   day_sources_v1={DAY: {sources.BUYER: receipt}}))


def bound(projection, roster):
    return output(read_plan(plan(projection, roster)))[sources.BUYER]


class DailyPrices(TestCase):
    @classmethod
    def setUpClass(cls):
        folder = cls.enterClassContext(TemporaryDirectory())
        runtime = SimpleNamespace(runtime_dir=Path(folder), db_path=Path(folder) / "buyer.sqlite")
        cls.runtime = runtime
        sqlite3.connect(runtime.db_path).close()
        cls.samples = []
        for hour, run in ((8, "first"), (11, "second"), (14, "failed")):
            at = f"{DAY}T{hour:02}:03:00+04:00"
            buyer.begin_run(runtime, run_id=run, started_at=at, requested_nm_ids=IDS)
            expected = {}
            for nm in ACTIVE if run != "failed" else [1]:
                base = 700 + nm
                normal = base if nm == 1 else base - (3 * nm + hour)
                expected[nm] = round(Decimal(base - normal) / Decimal(base), 6)
                observation = buyer.classify_observation(nm_id=nm,
                    buyer=dict(measured_at=at, status="observed" if run != "failed" else "unavailable",
                        session_status="authenticated_surface", authenticated_session_proof=run != "failed",
                        profile_reference="p", auth_run_reference="r", wallet_price=normal-10, normal_price=normal),
                    seller=dict(measured_at=at.replace(":03:", ":00:"), currency="RUB",
                        sizes=[dict(sizeID=nm, price=base, discountedPrice=base)]))
                buyer.append_observation(runtime, run_id=run, observation=observation)
            buyer.finish_run(runtime, run_id=run, finished_at=at,
                             status="partial" if run != "failed" else "auth_unavailable")
            projection = buyer.load_daily_projection(runtime, DAY, IDS, cutoff_at=at, slot_started_at=at)
            cls.samples.append((projection, expected))

    def test_two_slots_132_discounts_and_unweighted_scoped_means(self):
        for projection, expected in self.samples[:2]:
            r = bound(projection, catalog())
            self.assertEqual(len(expected), 66)
            self.assertEqual(r["received_nm_ids"], ACTIVE)
            self.assertEqual(r["missing_nm_ids"], IDS[66:])
            self.assertEqual(r["transport_kind"], "incomplete")
            for n, value in expected.items():
                facts = r["facts"][str(n)]
                self.assertEqual(Decimal(str(facts[DISCOUNT]["source_value"])), value)
                self.assertTrue(facts[WALLET]["latest_valid"] and facts[DISCOUNT]["latest_valid"])
            self.assertEqual(r["buyer_applicable_nm_ids"], ACTIVE)
            self.assertTrue(r["response_complete"])
            for name, ids in (("TOTAL", ACTIVE), ("GROUP:left", ACTIVE[::2]), ("GROUP:right", ACTIVE[1::2])):
                result = r["calculations"][name + "|avg_" + DISCOUNT]
                self.assertEqual(result["covered_nm_ids"], ids)
                self.assertAlmostEqual(result["value"], float(sum(expected[i] for i in ids) / len(ids)))

    def test_unknown_positive_and_explicitly_outside(self):
        projection = self.samples[0][0]
        for activity, count in (("unknown", 72), ("orders", 67), ("wb_stock", 67), ("fbs_stock", 67)):
            with self.subTest(activity=activity):
                r = bound(projection, catalog(activity=activity))
                self.assertEqual(r["buyer_applicable_nm_ids"], IDS[:count])
                self.assertFalse(r["response_complete"] or r["calculations"])
        self.assertTrue(bound(projection, catalog(included=66))["response_complete"])

    def test_bad_scope_and_lost_rows_cannot_inherit_exemption(self):
        projection = self.samples[0][0]
        pinned = read_plan(plan(projection, catalog()))
        for change in (dict(ordered_nm_ids=[67]), dict(auto_reconciliation_nm_ids=[67]),
                       dict(auto_obligation={}), dict(scope_version=""), dict(business_date=TOMORROW)):
            altered = deepcopy(pinned)
            altered.metadata["sku_catalog_scopes"]["day_scopes"][DAY].update(change)
            r = output(read_plan(altered))[sources.BUYER]
            self.assertFalse(r["response_complete"] or r["calculations"], change)
        broken = deepcopy(projection)
        broken["items"].pop()
        self.assertFalse(bound(broken, catalog())["response_complete"])

    def test_independent_order_at_final_pin_blocks_inactivity(self):
        pinned = plan(self.samples[0][0], catalog())
        output(pinned)[sources.FUNNEL] = collect_receipt(sources.FUNNEL, api(ids=[67]), [67])
        receipts = output(read_plan(pinned))
        self.assertIn(67, receipts[sources.BUYER]["buyer_applicable_nm_ids"])
        self.assertFalse(receipts[sources.BUYER]["response_complete"])
        self.assertEqual(receipts[sources.FUNNEL]["sku_values"]["orderSum"]["67"], 800)

    def test_foreign_dates_and_future_reads_are_not_order_activity(self):
        for change in ("date", "row_date", "future", "incomplete"):
            data = api(ids=[67])
            if change == "date":
                data.update(date_from=TOMORROW, date_to=TOMORROW)
            if change in ("date", "row_date"):
                for row in data["items"]:
                    row["date"] = TOMORROW
            if change == "future":
                data["diagnostics"]["source_observed_at"] = "2030-12-15T05:00:00+04:00"
            if change == "incomplete":
                data["items"].pop(1)
            pinned = plan(self.samples[0][0], catalog())
            output(pinned)[sources.FUNNEL] = collect_receipt(sources.FUNNEL, data, [67])
            r = output(read_plan(pinned))[sources.BUYER]
            self.assertEqual(r["response_complete"], change != "incomplete", change)
            self.assertEqual(67 in r["buyer_applicable_nm_ids"], change == "incomplete", change)

    def test_new_product_requires_reconciliation_on_late_activity(self):
        projection = self.samples[0][0]
        self.assertTrue(bound(projection, catalog(pending=67))["response_complete"])
        for key in CHANNELS:
            r = bound(projection, catalog(pending=67, activity=key))
            self.assertEqual(r["buyer_applicable_nm_ids"], IDS[:67])
            self.assertFalse(r["response_complete"])
        for state in ("unknown", "idle"):
            pinned = plan(projection, catalog(pending=1, activity=state, included=66))
            output(pinned)[sources.FUNNEL] = collect_receipt(sources.FUNNEL, api(ids=ACTIVE), ACTIVE)
            r = output(read_plan(pinned))[sources.BUYER]
            self.assertEqual(r["buyer_applicable_nm_ids"], ACTIVE)
            self.assertFalse(r["response_complete"] or r["calculations"])
            del output(pinned)[sources.FUNNEL]
            output(pinned)["stocks"] = dict(requested_nm_ids=IDS)
            for key in ("stocks", FBS):
                retained = {key: dict(positive_nm_ids=[1, 97])}
                with patch("packages.application.day_stock_sources.evening_stock", return_value=retained):
                    r = output(read_plan(pinned))[sources.BUYER]
                self.assertEqual(r["buyer_applicable_nm_ids"], ACTIVE)
                self.assertFalse(r["response_complete"])

    def test_discount_cohort_does_not_change_order_weights(self):
        orders = {n: dict(orderCount=0, orderSum=0) for n in IDS}
        orders[1] = dict(orderCount=3, orderSum=900)
        orders[97] = dict(orderCount=1, orderSum=700)
        self.assertNotIn(97, bound(self.samples[0][0], catalog())["buyer_applicable_nm_ids"])
        self.assertEqual(observed_order_price(orders, IDS), (400, [], []))
        del orders[97]["orderSum"]
        self.assertEqual(observed_order_price(orders, IDS), (None, [], [97]))

    def test_valid_measurement_survives_later_failure_in_same_context_only(self):
        projection = self.samples[-1][0]
        self.assertEqual(projection["diagnostics"]["latest_run_status"], "auth_unavailable")
        self.assertEqual(projection["diagnostics"]["metric_coverage"][DISCOUNT]["fresh_count"], 0)
        r = bound(projection, catalog())
        self.assertTrue(r["response_complete"])
        self.assertEqual(r["facts"]["1"][DISCOUNT]["observation_reference"], "second:1")
        self.assertEqual(r["facts"]["1"][WALLET]["observed_at"], DAY + "T11:03:00+04:00")
        for change in (dict(current_auth_run_reference="other"), dict(current_profile_reference="other"),
                       dict(cutoff_at=DAY + "T10:00:00+04:00"), dict(metric_coverage={})):
            altered = deepcopy(projection)
            altered["diagnostics"].update(change)
            self.assertFalse(bound(altered, catalog())["response_complete"], change)

    def test_seller_omission_is_not_a_buyer_exemption(self):
        rows = [PricesSnapshotItem(n, 700, 600) for n in ACTIVE]
        payload = ObservedPricesSnapshotSuccess("success", DAY, len(rows), rows,
            dict(source_observed_at=DAY + "T08:00:00+04:00", requested_nm_ids=IDS, batch_count=1))
        _, receipt = capture(sources.PRICE, payload, IDS)
        self.assertTrue(receipt["valid_response"])
        sources._qualify_price(receipt, catalog(), DAY)
        self.assertFalse(receipt["response_complete"])


if __name__ == "__main__":
    main()
