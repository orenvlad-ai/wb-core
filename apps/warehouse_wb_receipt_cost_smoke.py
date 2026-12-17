#!/usr/bin/env python3
"""Synthetic forward WB receipt, repeated sync and day-freeze checks."""
from contextlib import closing
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.shared_sku_cost_smoke import fbs, wb
from apps.warehouse_wb_initial_valuation_smoke import DAY, RegistryUploadDbBackedRuntime, payload, seed
from packages.application import warehouse_functional as wh
from packages.application import warehouse_wb_receipt_cost as receipt
from packages.application.shared_sku_cost import SharedSkuCostSnapshot, build_shared_cost_day, fingerprint
from packages.application.shared_sku_cost_sources import capture_wb_component


def lot(quantity, price, final=False):
    return {"accepted": quantity, "unit": price, "closed": final,
            "revision": f"{quantity}@{price}", "priced": bool(price)}


def opening(q=100, capital="10000"):
    return receipt._opening_state({"quantity": q, "capital": capital, "quality": "verified"})


class ReceiptArithmetic(unittest.TestCase):
    def test_sale_between_parts_followed_by_late_price(self):
        state = opening()
        first = {"A": lot(60, "140")}
        receipt.advance(state, first, 160)
        receipt.advance(state, first, 140)
        state = json.loads(json.dumps(state))
        price, reasons = receipt.advance(state, {"A": lot(100, "150", True)}, 180)
        self.assertEqual(price, D("22625") / 180)
        self.assertFalse(reasons)
        self.assertEqual(receipt.advance(state, {"A": lot(100, "150", True)}, 180), (price, []))

    def test_old_stock_disappears_as_new_units_are_confirmed(self):
        state = opening()
        observed = {"A": lot(50, "170", True)}
        receipt.advance(state, observed, 0)
        self.assertEqual(receipt.advance(state, observed, 50), (170, []))

    def test_missing_cost_and_revision_of_only_the_retained_share(self):
        state = opening()
        self.assertIsNone(receipt.advance(state, {"A": lot(50, None)}, 150)[0])
        self.assertIsNone(receipt.advance(state, {"A": lot(50, None)}, 120)[0])
        price, _ = receipt.advance(state, {"A": lot(50, "160", True)}, 120)
        self.assertEqual(price, 120)
        self.assertEqual(receipt.advance(state, {"A": lot(50, "190", True)}, 120)[0], 130)

    def test_closed_revision_cycle_after_sale_respects_retained_share(self):
        state = opening()
        a = {"A": lot(100, "160", True)}
        receipt.advance(state, a, 200)
        receipt.advance(state, a, 100)
        price, reasons = receipt.advance(state, {"A": lot(100, None, True)}, 100)
        self.assertTrue(reasons)
        self.assertEqual(price, 130)
        receipt.advance(state, {"A": lot(90, "160", True)}, 95)
        self.assertEqual(receipt.advance(state, a, 100)[0], 130)
        self.assertEqual(D(state["lots"]["A"]["weight"]), 50)

    def test_late_fee_not_reapplied_or_lost(self):
        state = opening()
        receipt.advance(state, {"A": lot(100, "140")}, 200)
        receipt.record_fees({receipt.REGISTER: {"1": state}}, [
            {"status": "posted", "nm_id": 1, "snapshot_json": json.dumps(
                {"before_capital_rub": "24000", "after_capital_rub": "25000"})}])
        receipt.advance(state, {"A": lot(100, "140")}, 100)
        price, reasons = receipt.advance(state, {"A": lot(100, "140", True),
                                                 "B": lot(100, "135", True)}, 200)
        self.assertEqual((price, reasons), (130, []))

    def test_late_fee_is_an_amount_even_when_confirmed_quantity_lags(self):
        state = opening()
        first = {"A": {**lot(0, "160"), "packed": 50}}
        self.assertEqual(receipt.advance(state, first, 150)[0], 120)
        receipt.record_fees({receipt.REGISTER: {"1": state}}, [
            {"status": "posted", "nm_id": 1, "snapshot_json": json.dumps(
                {"before_capital_rub": "18000", "after_capital_rub": "19500"})}])
        self.assertEqual(receipt.advance(state, first, 150)[0], 130)
        self.assertEqual(receipt.advance(state, {"A": lot(50, "160", True)}, 150), (130, []))

    def test_unpriced_lot_not_yet_visible_does_not_erase_a_known_balance(self):
        state = opening()
        price, reasons = receipt.advance(state, {"A": lot(50, None, True)}, 100)
        self.assertTrue(reasons)
        self.assertEqual(price, 100)
        self.assertIsNone(receipt.advance(state, {"A": lot(50, None, True)}, 150)[0])
        self.assertEqual(receipt.advance(state, {"A": lot(50, "160", True)}, 150), (120, []))

    def test_matched_supplement_reclassified_after_sale(self):
        from collections import defaultdict
        state = opening()
        receipt.advance(state, {"A": lot(90, "160", True)}, 190)
        for q, total in [(10, 90), (-10, 100)]:
            event = {"nm_id": 1, "source_id": "extra", "event_type": "wb_doprinato_forward",
                     "source_fingerprint": str(q), "quantity": str(q), "capital_rub": str(150 * q)}
            obs = defaultdict(dict)
            receipt._supplements([event], {"1": state}, obs)
            obs[1]["A"] = lot(total, "160", True)
            if q > 0:
                self.assertEqual(receipt.advance(state, obs[1], 200), (D("129.5"), []))
                receipt.advance(state, obs[1], 100)
            else:
                self.assertEqual(receipt.advance(state, obs[1], 100), (130, []))
                self.assertEqual(D(state["quantity"]), 100)

    def test_ambiguous_movement_is_estimated(self):
        state = opening()
        self.assertEqual(receipt.advance(state, {"A": lot(50, "160", True)}, 130),
                         (120, ["receipt_snapshot_difference"]))
        # Neither a physical return nor a customer transit change is another acceptance.
        self.assertEqual(receipt.advance(state, {"A": lot(50, "160", True)}, 150), (120, []))
        self.assertEqual(receipt.advance(state, {"A": lot(50, "160", True)}, 151),
                         (120, ["receipt_snapshot_difference"]))

    def test_missing_and_excess_do_not_offset_another_barcode(self):
        def good(sent, accepted):
            return {"nm_id": 3, "quantity": sent, "accepted_quantity": accepted}
        joined, = receipt.receipt_goods([good(40, 41), good(60, 59)])
        self.assertEqual((joined["quantity"], joined["accepted_quantity"]), (100, 99))
        for value in (None, "", -1, "NaN", "0.5"):
            broken, = receipt.receipt_goods([good(40, 39), good(60, value)])
            self.assertTrue(broken["unconfirmed_quantity"])

    def test_no_value_inference_from_missing_quantity(self):
        state = opening()
        for _ in range(2):
            self.assertIsNone(receipt.advance(state, {"A": lot(None, None)}, 150)[0])
        self.assertEqual(receipt.advance(state, {"A": lot(50, "160", True)}, 150), (120, []))
        item = {"quantity": "0", "in_way_to_client": "0", "in_way_from_client": "0", "wb_contour_quantity": "0"}
        snap = {"pagination_complete": True, "requested_nm_ids": [2]}
        self.assertEqual(receipt._quantity(snap, item, 2), 0)
        for partial in (None, {}, {**item, "quantity": ""}, {**item, "in_way_from_client": 1}):
            with self.assertRaisesRegex(ValueError, "snapshot_scope"):
                receipt._quantity(snap, partial, 2)

    def test_estimate_survives_day_closure_into_finance(self):
        source = wb()
        source["rows"][0]["quality"] = receipt.ESTIMATE
        source["source_digest"] = fingerprint({k: v for k, v in source.items() if k != "source_digest"})
        period = build_shared_cost_day(fbs(), source, "2026-09-07")
        period["status"] = "closed"
        period["version_id"] = fingerprint({k: v for k, v in period.items() if k != "version_id"})
        snapshot = SharedSkuCostSnapshot([period], effective_date="2026-09-07")
        result = snapshot.resolve(nm_id="1", operation_date=date(2026, 9, 7))
        self.assertEqual((result["status"], result["quality"], result["unit_cost_rub"]),
                         ("resolved", "management_estimate", "175"))
        from apps.fbo_intake_reconciliation_smoke import sale
        from packages.application.wb_finance_daily import WbFinanceDailyBlock
        from packages.application.wb_finance_weekly import WbFinanceWeeklyBlock
        rows = [{**sale(day="2026-09-07"), "nmId": 1}]
        for block in (WbFinanceWeeklyBlock, WbFinanceDailyBlock):
            with TemporaryDirectory() as root, closing(sqlite3.connect(":memory:")) as db:
                db.row_factory = sqlite3.Row
                finance = block(Path(root), shared_cost_snapshot=snapshot)
                report = finance._calculate_cogs(db, rows, date(2026, 9, 7), include_details=True)
                self.assertEqual(report["profit_coverage_status"], "estimated")
                self.assertEqual(report["estimated_units"], 1)
                self.assertEqual(D(report["cogs_rub"]), 175)


def shipment(sid, status, quantities, fact=DAY + "T10:30:00Z"):
    return {"supply_id": sid, "wb_supply_id": sid, "status_id": status,
            "normalized_row_json": json.dumps({"fact_date": fact}),
            "raw_goods_json": json.dumps([{"nmID": 200, "quantity": q, "acceptedQuantity": a,
                                           "barcode": f"item-{i}"}
                                          for i, (q, a) in enumerate(quantities)])}


class WarehousePublication(unittest.TestCase):
    """Real local SQLite plan/apply/readback with controlled provider records."""
    def setUp(self):
        tmp = TemporaryDirectory(prefix="wb-receipts-")
        self.addCleanup(tmp.cleanup)
        self.runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(tmp.name))
        self.clock = DAY + "T09:00:00Z"
        self.block = wh.WarehouseFunctionalBlock(runtime=self.runtime, timestamp_factory=lambda: self.clock)
        seed(self.block)
        self.supplies = []
        self.costs = {}
        real_source = wh._source_rows
        baseline = self.block._load_opening_cost_map()
        baseline[200] = replace(baseline[104], nm_id=200, wb_unit_cost=D("100"))
        def sources(*args, **kwargs):
            native = real_source(*args, **kwargs)
            native.update(wb_supplies=self.supplies, fbo_forward_cost_policy={"config": {"synthetic": True}},
                          downstream_cost_rows=[{"wb_supply_id": s["supply_id"], "nm_id": 200,
                            "transit_cost_status": "direct_zero_confirmed", "transit_per_unit_rub": "0",
                            "ff_services_per_unit_rub": "0", "ff_storage_per_unit_rub": "0",
                            "wb_acceptance_per_accepted_unit_rub": "0", "inputs_hash": "verified"}
                            for s in self.supplies])
            return native
        for mocked in (patch.object(wh, "_source_rows", sources),
                       patch.object(wh, "_current_wb_supply_revisions", lambda _: wh._supply_revisions(self.supplies)),
                       patch.object(wh, "replay_ff_cost_pools", side_effect=lambda **kw: ({}, self.costs)),
                       patch.object(self.block, "_load_opening_cost_map", return_value=baseline)):
            mocked.start()
            self.addCleanup(mocked.stop)

    def publish(self, time, q, supplies, *, day=DAY, transit=0):
        self.clock = day + "T" + time + ":00Z"
        self.supplies = supplies
        data = payload(str(q - transit), str(transit), self.clock)
        data["canonical_items"] = data["canonical_items"][:2]
        data["requested_nm_ids"] = [104, 200]
        data["data"]["raw_rows"] = data["data"]["raw_rows"][:2]
        plan = self.block._build_plan(kind="hourly_wb_sync", wb_payload=data)
        self.plan = plan
        result = self.block.apply_plan(plan, confirm_fingerprint=plan["plan_fingerprint"])
        lines = [b for b in result["balances"] if b["nm_id"] == 200 and b["warehouse_key"] == "wb"]
        if q == 0:
            self.assertFalse(lines)
            return None
        row, = lines
        self.assertEqual(D(row["quantity"]), q)
        if row["wac_rub"]:
            self.assertEqual(D(row["capital_rub"]) / q, D(row["wac_rub"]))
        return row

    def frozen(self):
        with closing(sqlite3.connect(self.runtime.db_path)) as db:
            return db.execute("SELECT * FROM sheet_vitrina_v1_warehouse_wb_daily_cost "
                              "WHERE as_of_date<=? ORDER BY as_of_date,nm_id", (DAY,)).fetchall()

    def test_overlap_before_debit_out_of_order_confirmations_and_sale(self):
        self.publish("10:00", 0, [])
        self.costs["31", 200] = D("146")
        first = shipment("31", 4, [(40, 40)])
        self.assertEqual(D(self.publish("11:00", 40, [first], transit=40)["wac_rub"]), 146)
        second = shipment("32", 4, [(120, 120)], DAY + "T11:15:00Z")
        self.assertIsNone(self.publish("12:00", 160, [first, second])["wac_rub"])
        self.costs["32", 200] = D("142")
        self.assertEqual(D(self.publish("13:00", 160, [second, first])["wac_rub"]), 143)
        second["status_id"] = 5
        self.assertEqual(D(self.publish("14:00", 160, [second, first])["wac_rub"]), 143)
        self.assertEqual(D(self.publish("15:00", 159, [first, second])["wac_rub"]), 143)
        frozen = self.frozen()
        first["status_id"] = 5
        day = "2026-10-09"
        value = self.publish("09:00", 157, [first, second], day=day)
        self.assertEqual((value["quality"], D(value["wac_rub"])), ("periodic_snapshot_wac", 143))
        self.assertTrue(self.block.apply_plan(self.plan, confirm_fingerprint=self.plan["plan_fingerprint"])["idempotent"])
        self.assertEqual(D(self.publish("10:00", 157, [second, first], day=day)["wac_rub"]), 143)
        self.assertFalse(self.plan["new_events"])
        self.assertEqual(frozen, self.frozen())
        source = capture_wb_component(self.runtime.db_path, day=day, nm_ids=[200])
        self.assertTrue(source["complete"], source)
        self.assertEqual(D(source["rows"][0]["capital_rub"]), 157 * 143)

    def test_unknown_predecessor_is_not_replaced_by_an_opening_seed(self):
        basis = self.block._load_opening_cost_map()
        saved = basis.pop(200)
        self.assertIsNone(self.publish("10:00", 100, [])["wac_rub"])
        basis[200] = saved
        self.costs["33", 200] = D("160")
        one = shipment("33", 5, [(50, 50)])
        self.assertIsNone(self.publish("11:00", 150, [one])["wac_rub"])
        self.assertIsNone(self.publish("12:00", 150, [one])["wac_rub"])

    def test_invalid_source_cannot_erase_partial_transit(self):
        self.publish("10:00", 100, [])
        self.costs["33", 200] = D("160")
        self.publish("11:00", 130, [shipment("33", 4, [(50, 30)])])
        before = self.frozen()
        with self.assertRaisesRegex(wh.WarehouseFunctionalError, "erase open movement"):
            self.publish("12:00", 130, [shipment("33", 4, [(50, None)])])
        self.assertEqual(self.frozen(), before)
        row = self.publish("13:00", 150, [shipment("33", 5, [(50, 50)])])
        self.assertEqual(D(row["wac_rub"]), 120)

    def test_partial_source_omitting_an_open_sku_keeps_the_last_version(self):
        self.publish("10:00", 100, [])
        self.costs["33", 200] = D("160")
        partial = shipment("33", 4, [(50, 30)])
        self.publish("11:00", 130, [partial])
        before = self.frozen()
        broken = dict(partial, enrichment_status="partial", raw_goods_json=json.dumps([
            {"nmID": 104, "quantity": 4, "acceptedQuantity": 0, "barcode": "other"}]))
        for source in ([broken], []):
            with self.assertRaisesRegex(wh.WarehouseFunctionalError, "erase open movement"):
                self.publish("12:00", 130, source)
            self.assertEqual(self.block._active_lines()[wh.STAGE_FF_TO_WB, 200].quantity, 20)
            self.assertEqual(self.frozen(), before)
        self.publish("13:00", 130, [shipment("33", 5, [(50, 30)])])
        with self.assertRaisesRegex(wh.WarehouseFunctionalError, "erase open movement"):
            self.publish("14:00", 130, [dict(broken, status_id=5)])
        self.assertEqual(self.block._active_lines()[wh.STAGE_DISCREPANCY, 200].quantity, 20)

    def test_duplicate_barcode_does_not_create_a_second_receipt(self):
        self.publish("10:00", 100, [])
        self.costs["33", 200] = D("160")
        good = shipment("33", 5, [(50, 50)])
        broken = dict(good, raw_goods_json=json.dumps(json.loads(good["raw_goods_json"]) * 2))
        with self.assertRaisesRegex(ValueError, "duplicate WB receipt barcode"):
            self.publish("11:00", 150, [broken])
        self.assertEqual(self.block._active_lines()[wh.STAGE_WB, 200].quantity, 100)
        self.assertEqual(D(self.publish("12:00", 150, [good])["wac_rub"]), 120)
        event, = self.plan["new_events"]
        self.assertEqual(D(event["quantity"]), 50)

    def test_reservation_no_debit_then_final_debit(self):
        self.publish("10:00", 100, [])
        one = shipment("33", 4, [(50, 0)])
        with patch.object(wh, "_active_ff_reservation_index", return_value={("33", 200): D(50)}):
            self.assertEqual(self.publish("11:00", 100, [one])["quality"], "periodic_snapshot_wac")
            one = shipment("33", 5, [(50, 50)])
            self.assertIsNone(self.publish("12:00", 150, [one])["wac_rub"])
            self.assertFalse(self.plan["new_events"])
        self.costs["33", 200] = D("160")
        self.assertEqual(D(self.publish("13:00", 150, [one])["wac_rub"]), 120)
        self.assertEqual(len(self.plan["new_events"]), 1)

    def test_late_fact_after_the_visible_increase(self):
        self.publish("10:00", 100, [])
        self.publish("11:00", 139, [])
        self.costs["33", 200] = D("140")
        one = shipment("33", 5, [(40, 40)])
        row = self.publish("12:00", 140, [one])
        self.assertEqual(D(row["wac_rub"]), D(15600) / 140)
        self.assertEqual(row["quality"], "periodic_snapshot_wac")

    def test_two_late_notices_close_the_same_visible_increase(self):
        self.publish("10:00", 100, [])
        self.publish("11:00", 140, [])
        self.costs["33", 200] = D("140")
        self.costs["34", 200] = D("180")
        one = shipment("33", 5, [(20, 20)])
        two = shipment("34", 5, [(20, 20)], DAY + "T10:45:00Z")
        self.assertEqual(self.publish("12:00", 140, [one])["quality"], receipt.ESTIMATE)
        row = self.publish("13:00", 140, [one, two])
        self.assertEqual(D(row["wac_rub"]), D(16400) / 140)
        self.assertEqual(row["quality"], "periodic_snapshot_wac")

    def test_price_after_final_and_no_zero_capital_event(self):
        self.publish("10:00", 100, [])
        one = shipment("33", 5, [(50, 50)])
        self.assertIsNone(self.publish("11:00", 150, [one])["wac_rub"])
        self.assertFalse(self.plan["new_events"])
        self.assertIsNone(self.publish("12:00", 120, [one])["wac_rub"])
        self.costs["33", 200] = D("160")
        self.assertEqual(D(self.publish("13:00", 120, [one])["wac_rub"]), 120)
        self.assertEqual(len(self.plan["new_events"]), 1)

    def test_zero_snapshot_before_visibility_and_after_complete_sale(self):
        self.publish("10:00", 0, [])
        self.costs["33", 200] = D("140")
        one = shipment("33", 5, [(40, 40)])
        self.publish("11:00", 0, [one])
        self.assertEqual(D(self.publish("12:00", 40, [one])["wac_rub"]), 140)
        self.publish("13:00", 0, [one])
        self.costs["34", 200] = D("160")
        two = shipment("34", 5, [(80, 80)], DAY + "T13:30:00Z")
        self.assertEqual(D(self.publish("14:00", 80, [one, two])["wac_rub"]), 160)

    def test_leading_quantity_pending_confirmation_and_later_catchup(self):
        self.publish("10:00", 100, [])
        self.costs["36", 200] = D("160")
        row = self.publish("11:00", 150, [shipment("36", 4, [(60, 0)])])
        self.assertEqual((row["quality"], D(row["wac_rub"])), (receipt.ESTIMATE, 120))
        row = self.publish("12:00", 150, [shipment("36", 5, [(60, 50)])])
        self.assertEqual((row["quality"], D(row["wac_rub"])), ("periodic_snapshot_wac", 120))

    def _reprice_earlier_receipt(self, sold, *, leading_snapshot=False, date_only=False):
        self.publish("10:00", 100, [])
        self.costs["33", 200] = D("160")
        self.costs["34", 200] = D("200")
        a = shipment("33", 5, [(100, 100)])
        b = shipment("34", 5, [(100, 100)], DAY if date_only else DAY + "T12:30:00Z")
        self.publish("11:00", 200, [a])
        self.publish("12:00", 200 - sold, [a])
        if leading_snapshot:
            self.publish("12:35", 240 - sold, [a])
            self.publish("12:45", 300 - sold, [a])
        self.publish("13:00", 300 - sold, [a, b])
        self.costs["33", 200] = D("180")
        retained = 100 - sold // 2
        expected = D(100 * retained + 180 * retained + 200 * 100) / (300 - sold)
        row = self.publish("14:00", 300 - sold, [b, a])
        quality = receipt.ESTIMATE if date_only else "periodic_snapshot_wac"
        self.assertEqual((D(row["wac_rub"]), row["quality"]), (expected, quality))
        event, = self.plan["new_events"]
        self.assertEqual((D(event["quantity"]), D(event["capital_rub"])), (0, 2000))
        self.assertEqual(D(event["provenance"]["current_pool_capital_delta_rub"]), 20 * retained)
        repeated = self.publish("15:00", 300 - sold, [a, b])
        self.assertEqual(D(repeated["wac_rub"]), expected)
        self.assertFalse(self.plan["new_events"])

    def test_first_receipt_repriced_after_sale_and_next_receipt(self):
        self._reprice_earlier_receipt(100)

    def test_first_receipt_repriced_after_next_receipt_without_sales(self):
        self._reprice_earlier_receipt(0)

    def test_reprice_first_receipt_when_second_was_visible_before_confirmation(self):
        self._reprice_earlier_receipt(100, leading_snapshot=True)

    def test_date_only_leading_receipt_retains_shares_as_estimate(self):
        self._reprice_earlier_receipt(100, leading_snapshot=True, date_only=True)

    def test_repricing_depleted_receipt_does_not_affect_new_batch(self):
        self._reprice_earlier_receipt(200)

    def test_two_confirmations_become_visible_in_one_snapshot(self):
        self.publish("10:00", 100, [])
        self.costs["33", 200] = D("160")
        self.costs["34", 200] = D("200")
        a = shipment("33", 5, [(50, 50)])
        b = shipment("34", 5, [(50, 50)], DAY + "T11:30:00Z")
        self.publish("11:00", 100, [a])
        result = self.publish("12:00", 200, [a, b])
        self.assertEqual((D(result["wac_rub"]), result["quality"]), (140, "periodic_snapshot_wac"))

    def _first_receipts_in_reverse(self, opening_qty):
        self.publish("10:00", opening_qty, [])
        self.costs["34", 200] = D("200")
        self.costs["35", 200] = D("260")
        b = shipment("34", 5, [(100, 100)], DAY + "T11:30:00Z")
        c = shipment("35", 5, [(100, 100)], DAY + "T13:30:00Z")
        for time, added in (("12:00", 100), ("14:00", 200)):
            row = self.publish(time, opening_qty + added, [])
            self.assertEqual(D(row["wac_rub"]), 100)
            self.assertFalse(self.plan["new_events"])
        qty = opening_qty + 200
        self.publish("15:00", qty, [c])
        for time in ("16:00", "17:00"):
            row = self.publish(time, qty, [b, c])
            self.assertEqual(D(row["wac_rub"]), D(opening_qty * 100 + 46000) / qty)
            state = self.plan["source_watermarks"][receipt.REGISTER]["200"]
            self.assertEqual(D(state["quantity"]), qty)
            self.assertNotIn("growth", state)
        self.assertFalse(self.plan["new_events"])

    def test_reverse_order_of_first_two_receipts(self):
        self._first_receipts_in_reverse(100)

    def test_reverse_order_of_first_two_receipts_after_verified_zero(self):
        self._first_receipts_in_reverse(0)

    def _sale_between_increases(self, *, with_a=False, first="b", early_partial=False, unpriced=False):
        self.publish("10:00", 100, [])
        self.costs["33", 200] = D("180")
        if not unpriced:
            self.costs["34", 200] = D("200")
        self.costs["35", 200] = D("260")
        earlier = [shipment("33", 5, [(100, 100)])] if with_a else []
        if with_a:
            self.publish("11:00", 200, earlier)
        b, bp = (shipment("34", status, [(100, q)], DAY + "T11:30:00Z")
                 for status, q in ((5, 100), (4, 40)))
        c, cp = (shipment("35", status, [(100, q)], DAY + "T13:30:00Z")
                 for status, q in ((5, 100), (4, 40)))
        before_sale = 300 if with_a else 200
        qty = before_sale // 2 + 100
        previous = earlier + ([bp] if early_partial else [])
        self.publish("12:00", before_sale, earlier)
        if early_partial:
            self.publish("12:30", before_sale, previous)
        sale = self.publish("13:00", before_sale // 2, previous)
        if unpriced:
            self.assertIsNone(sale["wac_rub"])
        self.publish("14:00", qty, previous)
        self.costs["34", 200] = D("200")
        docs = {"b": [b], "c": [c], "both": [b, c], "partial": [bp, cp]}[first]
        self.publish("15:00", qty, earlier + docs)
        if first == "partial":
            state = self.plan["source_watermarks"][receipt.REGISTER]["200"]
            self.assertEqual(D(state["lots"]["34"]["weight"]), 20)
            self.assertEqual(D(state["lots"]["35"]["weight"]), 40)
            self.publish("15:30", qty, earlier + [bp, c])
        # Only the opening, A and B were present at the withdrawal.
        capital = 50 * 100 + (50 * 180 if with_a else 0) + 50 * 200 + 100 * 260
        expected = {"34": 50, "35": 100}
        if with_a:
            expected["33"] = 50
        for time in ("16:00", "17:00"):
            row = self.publish(time, qty, earlier + [b, c])
            self.assertEqual((D(row["wac_rub"]), row["quality"]), (D(capital) / qty, receipt.ESTIMATE))
            state = self.plan["source_watermarks"][receipt.REGISTER]["200"]
            self.assertEqual((D(state["quantity"]), state["observed"]), (qty, qty))
            self.assertEqual({sid: D(o["weight"]) for sid, o in state["lots"].items()}, expected)
            self.assertNotIn("growth", state)
        self.assertFalse(self.plan["new_events"])

    def test_sale_between_first_two_increases_before_either_notice(self):
        self._sale_between_increases()

    def test_joint_late_notices_cannot_rewind_across_a_sale(self):
        self._sale_between_increases(first="both")

    def test_late_notices_retain_their_own_unsold_shares_after_an_earlier_receipt(self):
        self._sale_between_increases(with_a=True)

    def test_reversed_late_notices_after_a_sale(self):
        self._sale_between_increases(with_a=True, first="c")

    def test_two_late_partial_notices_after_a_sale(self):
        self._sale_between_increases(first="partial")

    def test_sale_while_unpriced_partial_receipt_lags_stock(self):
        # The reservation has not produced an FF debit, so no priced
        # in-transit row exists yet. WB already shows the units.
        with patch.object(wh, "_active_ff_reservation_index", return_value={("34", 200): D(100)}):
            self._sale_between_increases(first="partial", early_partial=True, unpriced=True)

    def test_two_withdrawals_before_three_final_notices_with_zero_initial_acceptance(self):
        self.publish("10:00", 100, [])
        for sid, price in (("34", 200), ("35", 260), ("36", 220)):
            self.costs[sid, 200] = D(price)
        pending = shipment("34", 4, [(100, 0)], DAY + "T11:30:00Z")
        b = shipment("34", 5, [(100, 100)], DAY + "T11:30:00Z")
        c = shipment("35", 5, [(100, 100)], DAY + "T13:30:00Z")
        d = shipment("36", 5, [(100, 100)], DAY + "T15:30:00Z")
        self.publish("12:00", 200, [])
        for time, qty in (("12:30", 200), ("13:00", 100), ("14:00", 200),
                          ("15:00", 100), ("16:00", 200)):
            self.publish(time, qty, [pending])
        self.publish("16:10", 200, [pending, c])
        self.publish("16:20", 200, [b, c])
        for time in ("16:30", "17:00"):
            row = self.publish(time, 200, [b, c, d])
            self.assertEqual(D(row["capital_rub"]), 25 * 100 + 25 * 200 + 50 * 260 + 100 * 220)
            state = self.plan["source_watermarks"][receipt.REGISTER]["200"]
            self.assertEqual(D(state["quantity"]), 200)
            self.assertEqual({sid: D(o["weight"]) for sid, o in state["lots"].items()},
                             {"34": 25, "35": 50, "36": 100})
            self.assertNotIn("growth", state)
        self.assertFalse(self.plan["new_events"])

    def _revised_receipts(self):
        self.publish("10:00", 100, [])
        self.costs["33", 200] = D("160")
        self.costs["34", 200] = D("200")
        self.costs["35", 200] = D("260")
        a = shipment("33", 5, [(100, 100)])
        b = shipment("34", 5, [(100, 100)], DAY + "T11:30:00Z")
        c = shipment("35", 5, [(100, 100)], DAY + "T13:30:00Z")
        self.publish("11:00", 200, [a])
        self.publish("12:00", 300, [a])
        self.costs["33", 200] = D("180")
        self.publish("12:30", 300, [a])
        correction, = self.plan["new_events"]
        self.assertEqual((D(correction["quantity"]), D(correction["capital_rub"])), (0, 2000))
        return a, b, c

    def test_price_revision_between_visible_growth_and_late_receipt(self):
        a, b, c = self._revised_receipts()
        for time, qty, sources, unit, events in (
                ("13:00", 300, [a, b], 160, 1), ("14:00", 300, [a, b], 160, 0),
                ("15:00", 400, [a, b], 160, 0), ("16:00", 400, [a, b, c], 185, 1),
                ("17:00", 400, [a, b, c], 185, 0)):
            with self.subTest(time=time):
                row = self.publish(time, qty, sources)
                self.assertEqual((D(row["wac_rub"]), row["quality"]), (unit, "periodic_snapshot_wac"))
                self.assertEqual(D(row["capital_rub"]), qty * unit)
                state = self.plan["source_watermarks"][receipt.REGISTER]["200"]
                self.assertEqual((D(state["quantity"]), state["observed"]), (qty, qty))
                self.assertEqual(D(state["lots"]["33"]["unit"]), 180)
                self.assertEqual(len(self.plan["new_events"]), events)

    def _check_final_receipts(self, receipts, first_quantity=100):
        qty = 300 + first_quantity
        capital = 10000 + 180 * first_quantity + 20000 + 26000
        for time in ("17:00", "18:00"):
            row = self.publish(time, qty, receipts)
            self.assertEqual((D(row["wac_rub"]), row["quality"]), (D(capital) / qty, receipt.ESTIMATE))
            state = self.plan["source_watermarks"][receipt.REGISTER]["200"]
            self.assertEqual((D(state["quantity"]), state["observed"]), (qty, qty))
            self.assertNotIn("growth", state)
            self.assertEqual({sid: D(o["weight"]) for sid, o in state["lots"].items()},
                             {"33": first_quantity, "34": 100, "35": 100})
        self.assertFalse(self.plan["new_events"])

    def _reverse_receipts(self, *, partial):
        a, b, c = self._revised_receipts()
        first = shipment("35", 4, [(100, 40)], DAY + "T13:30:00Z") if partial else c
        self.publish("13:00", 300, [a])
        self.publish("14:00", 400, [a])
        self.publish("15:00", 400, [a, first])
        state = self.plan["source_watermarks"][receipt.REGISTER]["200"]
        self.assertEqual(state["growth"]["gross"], 100)
        self.assertEqual(D(state["growth"]["capital"]), 13000)
        row = self.publish("16:00", 400, [a, b, first])
        self.assertEqual((D(row["wac_rub"]), row["quality"]), (185, receipt.ESTIMATE))
        self._check_final_receipts([a, b, c])

    def test_reverse_confirmations_retain_the_earlier_unmatched_growth(self):
        self._reverse_receipts(partial=False)

    def test_reverse_partial_confirmation_retains_the_earlier_unmatched_growth(self):
        self._reverse_receipts(partial=True)

    def _corrected_receipts(self, *, together):
        _, b, c = self._revised_receipts()
        corrected = shipment("33", 5, [(100, 90)])
        partial = shipment("34", 4, [(100, 40)], DAY + "T11:30:00Z")
        self.publish("13:00", 290, [corrected])
        self.publish("14:00", 390, [corrected])
        self.publish("15:00", 390, [corrected, partial])
        self.publish("16:00", 390, [corrected, b if together else partial, c])
        state = self.plan["source_watermarks"][receipt.REGISTER]["200"]
        self.assertEqual(state.get("growth", {}).get("gross", 0), 0 if together else 60)
        self._check_final_receipts([corrected, b, c], first_quantity=90)

    def test_confirmation_between_two_parts_with_a_quantity_correction(self):
        self._corrected_receipts(together=False)

    def test_joint_confirmation_after_partial_receipt_and_quantity_correction(self):
        self._corrected_receipts(together=True)

    def test_quantity_change_blocks_using_earlier_weights(self):
        self.publish("10:00", 100, [])
        self.costs["33", 200] = D("160")
        self.costs["34", 200] = D("200")
        a = shipment("33", 5, [(100, 100)])
        b = shipment("34", 5, [(100, 100)], DAY + "T11:30:00Z")
        self.publish("11:00", 200, [a])
        self.publish("12:00", 300, [a])
        corrected = shipment("33", 5, [(100, 90)])
        self.publish("12:30", 290, [corrected])
        partial = shipment("34", 4, [(100, 40)], DAY + "T11:30:00Z")
        self.publish("12:45", 290, [corrected, partial])
        self.assertEqual(D(self.plan["source_watermarks"][receipt.REGISTER]["200"]["quantity"]), 290)
        for time in ("13:00", "14:00"):
            row = self.publish(time, 290, [corrected, b])
            self.assertEqual((D(row["wac_rub"]), row["quality"]), (D(44400) / 290, receipt.ESTIMATE))
            state = self.plan["source_watermarks"][receipt.REGISTER]["200"]
            self.assertEqual(D(state["quantity"]), 290)
            self.assertEqual(D(state["lots"]["33"]["weight"]), 90)

    def test_intervening_receipt_survives_late_confirmation_of_an_older_increase(self):
        self.publish("10:00", 100, [])
        self.costs["33", 200] = D("160")
        self.costs["34", 200] = D("200")
        self.costs["35", 200] = D("260")
        a = shipment("33", 5, [(100, 100)])
        b = shipment("34", 5, [(100, 100)], DAY + "T11:30:00Z")
        c = shipment("35", 5, [(100, 100)], DAY + "T12:15:00Z")
        self.publish("11:00", 200, [a])
        self.publish("12:00", 300, [a])
        self.publish("12:30", 400, [a, c])
        self.costs["33", 200] = D("180")
        self.publish("12:45", 400, [a, c])
        for time in ("13:00", "14:00"):
            row = self.publish(time, 400, [a, b, c])
            self.assertEqual((D(row["wac_rub"]), row["quality"]), (185, receipt.ESTIMATE))
            state = self.plan["source_watermarks"][receipt.REGISTER]["200"]
            self.assertEqual(D(state["quantity"]), 400)
            self.assertEqual(D(state["lots"]["35"]["weight"]), 100)

    def test_price_correction_of_sold_out_lot_arrives_with_new_receipt(self):
        self.publish("10:00", 100, [])
        self.costs["33", 200] = D("160")
        a = shipment("33", 5, [(100, 100)])
        self.publish("11:00", 200, [a])
        self.publish("12:00", 0, [a])
        b = shipment("34", 5, [(100, 100)], DAY + "T12:30:00Z")
        self.costs["33", 200] = D("180")
        self.costs["34", 200] = D("200")
        self.assertEqual(D(self.publish("13:00", 100, [a, b])["wac_rub"]), 200)
        revision, = [e for e in self.plan["new_events"] if e["source_id"] == "33:200"]
        self.assertEqual(D(revision["provenance"]["current_pool_capital_delta_rub"]), 0)
        self.assertEqual(D(self.publish("14:00", 100, [a, b])["wac_rub"]), 200)
        self.assertFalse(self.plan["new_events"])

    def test_barcode_revisions_and_repeated_source(self):
        self.publish("10:00", 100, [])
        self.costs["35", 200] = D("140")
        a = shipment("35", 5, [(40, 40), (60, 60)])
        b = shipment("35", 5, [(40, 40), (60, 50)])
        self.assertEqual(D(self.publish("11:00", 200, [a])["wac_rub"]), 120)
        self.assertEqual(D(self.publish("12:00", 200, [a])["wac_rub"]), 120)
        self.assertFalse(self.plan["new_events"])
        self.assertEqual(D(self.publish("13:00", 190, [b])["wac_rub"]), D(22600) / 190)
        self.assertEqual(D(self.publish("14:00", 200, [a])["wac_rub"]), 120)
        self.publish("15:00", 200, [a])
        self.assertFalse(self.plan["new_events"])
        with closing(sqlite3.connect(self.runtime.db_path)) as db:
            rows = db.execute("SELECT quantity,capital_rub FROM sheet_vitrina_v1_warehouse_functional_events "
                              "WHERE event_type='wb_final_acceptance' ORDER BY rowid").fetchall()
        self.assertEqual([(int(q), D(c)) for q, c in rows], [(100, 14000), (-10, -1400), (10, 1400)])

if __name__ == "__main__":
    unittest.main()
