"""Regressions for provisional intake display. Persistent finance and inventory values stay untouched."""
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys
from unittest import TestCase, main

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.application import vitrina_fbo_intake_cost as intake

STAMP = "2026-12-10T11:00:00Z"
DAY = STAMP[:10]


def supply(sid="12", accepted=5, packed=8):
    return {"supply_id": sid, "wb_supply_id": sid, "status_id": 4, "enrichment_status": "ok",
            "last_enriched_at": STAMP, "last_list_synced_at": STAMP,
            "raw_goods_json": json.dumps([{"nmID": 21, "quantity": packed, "acceptedQuantity": accepted}])}


def footprint():
    return {"wb_supplies": [supply()], "wb_snapshot": {"fetched_at": STAMP},
            "watermarks": {"wb_supplies": {"max": STAMP}},
            "vitrina_fbo_list_receipt": {"observation_id":"run:complete-active-slice", "started_at":STAMP,
                                         "completed_at":STAMP, "active_supply_ids":["12"]},
            "ff_operations": [{"operation_id": "dispatch", "source_type": "wb_supply", "source_object_id": "12",
                               "created_at": STAMP}],
            "ff_lines": [{"operation_id": "dispatch", "nm_id": 21, "quantity_delta": -8}]}


def capture_witness(capture):
    return intake.intake_witness(21, capture, {("12", 21): Decimal("100.00"), ("13", 21): Decimal("200")})


class IntakeCostTests(TestCase):
    def test_eligible_and_fully_unloaded(self):
        candidate = footprint()
        for accepted in (5, 8):
            candidate["wb_supplies"] = [supply(accepted=accepted)]
            witness = capture_witness(candidate)
            self.assertEqual(witness["accepted_quantity"], str(accepted))
            self.assertEqual(witness["dispatch_operation_id"], "dispatch")
            self.assertEqual(Decimal(witness["ff_wac_at_ledger_debit_rub"]), 100)

    def test_ambiguous_incomplete_and_stale(self):
        for extra in (supply("13", 5), supply("13", None), supply("13", -1),
                      {**supply("13", 0), "enrichment_status": "failed"}):
            candidate = footprint()
            candidate["wb_supplies"].append(extra)
            candidate["vitrina_fbo_list_receipt"]["active_supply_ids"].append("13")
            self.assertIsNone(capture_witness(candidate))
        for fields in ({"status_id": 5}, {"enrichment_status": "partial"},
                       {"last_list_synced_at": "2026-12-09T10:00:00Z"},
                       {"last_enriched_at": "2026-12-10T12:30:00Z"}):
            candidate = footprint()
            candidate["wb_supplies"][0].update(fields)
            self.assertIsNone(capture_witness(candidate))
        candidate = footprint()
        candidate["ff_lines"].append(dict(candidate["ff_lines"][0]))
        self.assertIsNone(capture_witness(candidate))

    def test_failed_final_and_inconsistent_receipts(self):
        candidate = footprint()
        candidate["wb_supplies"].append({**supply("13", 0), "status_id":5, "enrichment_status":"failed"})
        self.assertIsNone(capture_witness(candidate))
        candidate = footprint()
        candidate["wb_supplies"][0]["supply_id"] = "13"
        self.assertIsNone(capture_witness(candidate))
        for change in (None, {"active_supply_ids":[]}, {"active_supply_ids":["12","absent"]}, {"completed_at":"2026-12-10T11:00:01Z"}):
            candidate = footprint()
            if change is None:
                del candidate["vitrina_fbo_list_receipt"]
            else:
                candidate["vitrina_fbo_list_receipt"].update(change)
            self.assertIsNone(capture_witness(candidate))

    def test_source_first_total_and_confirmed_replacement(self):
        witness = capture_witness(footprint())
        with sqlite3.connect(":memory:") as c:
            c.execute(f"create table {intake.BALANCES}(version_id, nm_id, warehouse_key, quantity, wac_rub, "
                      "cost_covered_quantity, quality, provenance_json)")
            native = {"source": "official_wb_snapshot", "missing_cost_reason": "initial_wb_fbo_source_unresolved",
                      "snapshot_id": "official", "snapshot_date": DAY, "fetched_at": STAMP, intake.PROOF: witness}
            c.execute(f"insert into {intake.BALANCES} values('v',21,'wb','5',null,'0','wb_cost_unavailable',?)",
                      (json.dumps({"source_records": [native]}),))
            source = {"version_id":"v","snapshot_date":DAY,"source_snapshot_id":"official","fetched_at":STAMP}
            wb = {"source_digest":"wb","version_id":"v","business_date":DAY,"authority_complete":True,
                  "rows":[{"nm_id":21,"reason":"wb_cost_coverage_incomplete","source":source,"quantity":5},
                          {"nm_id":22,"quantity":0},{"nm_id":23,"quantity":2}]}
            parts = [{"component":"WB","status":"missing"},
                     {"component":"FF_FBS","status":"resolved","quantity":"0","capital_rub":"0"},
                     {"component":"FF_FBO","status":"resolved","quantity":"5","capital_rub":"400"}]
            shared = {"business_date":DAY,"source":{"wb_version_id":"v","wb_source_digest":"wb"},
                      "rows":{"21":{"status":"missing","reason":"wb_cost_coverage_incomplete","components":parts},
                              "22":{"status":"missing","reason":"no_inventory_weight_for_shared_cost"},
                              "23":{"status":"resolved","quantity":"2","capital_rub":"360"}}}
            before = deepcopy(shared)
            estimates = intake.estimate_cells(c,shared,wb,DAY)
            self.assertEqual(estimates["SKU:21|our_wb_unit_cost_rub"][0],90)
            self.assertEqual(estimates[intake.TOTAL][0],105)
            self.assertEqual(shared,before)
            shared["rows"]["23"] = {**shared["rows"]["21"],"reason":"unrelated_failure"}
            self.assertNotIn(intake.TOTAL,intake.estimate_cells(c,shared,wb,DAY))
            wb["rows"][0]["quantity"] = 6
            self.assertEqual(intake.estimate_cells(c,shared,wb,DAY),{})
            wb["rows"][0]["quantity"] = 5
            shared["rows"]["21"] = {"status":"resolved","quantity":"10","capital_rub":"950"}
            self.assertEqual(intake.estimate_cells(c,shared,wb,DAY),{})


if __name__ == "__main__":
    main()
