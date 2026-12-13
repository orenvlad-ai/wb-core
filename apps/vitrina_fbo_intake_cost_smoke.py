"""Regressions for provisional intake display. Persistent finance and inventory values stay untouched."""
from contextlib import closing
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
            "ff_lines": [{"operation_id": "dispatch", "nm_id": 21, "quantity_delta": -8,
                          "raw": {"cost_snapshot": {"unit_cost_rub": "100", "capital_delta_rub": "-800",
                                                    "quality": "exact_accounting_fbo_dispatch"}}}]}


def capture_witness(capture):
    return intake.intake_witness(21, capture, {("12", 21): Decimal("100.00"), ("13", 21): Decimal("200")})


def two_deliveries():
    c = footprint()
    c["wb_supplies"].append(supply("13", 8, 8))
    c["vitrina_fbo_list_receipt"]["active_supply_ids"].append("13")
    c["ff_operations"].append({**c["ff_operations"][0], "operation_id": "other", "source_object_id": "13"})
    c["ff_lines"].append({**deepcopy(c["ff_lines"][0]), "operation_id": "other"})
    return c


COSTS = {("12", 21): Decimal("100.00"), ("13", 21): Decimal("100")}
PHYSICAL = "initial_physical_wb_cost_unproved"


def prior(proof):
    return {"source_records": [{"missing_cost_reason": PHYSICAL, intake.PROOF: proof}]}


def project(proof, quantity, issues, **overrides):
    native = {**prior(proof)["source_records"][0], "source": "official_wb_snapshot", "snapshot_id": "snap",
              "snapshot_date": DAY, "fetched_at": STAMP, **overrides}
    source = {"version_id": "v", "snapshot_date": DAY, "source_snapshot_id": "snap", "fetched_at": STAMP}
    stock = {"nm_id": 21, "reason": "wb_cost_coverage_incomplete", "source": source, "quantity": quantity}
    wb = {"source_digest": "wb", "version_id": "v", "business_date": DAY, "authority_complete": True,
          "rows": [stock, {"nm_id": 22, "quantity": 1}]}
    parts = [{"component": "WB", "status": "missing"}] + [
        {"component": key, "status": "resolved", "quantity": "0", "capital_rub": "0"}
        for key in ("FF_FBO", "FF_FBS")]
    shared = {"business_date": DAY, "source": {"wb_version_id": "v", "wb_source_digest": "wb"},
              "rows": {"21": {"status": "missing", "reason": "wb_cost_coverage_incomplete", "components": parts},
                       "22": {"status": "resolved", "quantity": "1", "capital_rub": "200"}}}
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(f"create table {intake.BALANCES}(version_id, nm_id, warehouse_key, quantity, wac_rub, "
                   "cost_covered_quantity, quality, provenance_json)")
        db.execute(f"insert into {intake.BALANCES} values('v',21,'wb',?,null,'0','wb_cost_unavailable',?)",
                   (str(quantity), json.dumps({"source_records": [native]})))
        return intake.estimate_cells(db, shared, wb, DAY, issues=issues)


class IntakeTransitionTests(TestCase):
    def test_physical_stock_and_full_unloading(self):
        c = two_deliveries()
        proof = intake.intake_witness(21, c, COSTS)
        c["wb_supplies"].reverse()
        self.assertEqual(proof, intake.intake_witness(21, c, COSTS))
        # 13 confirmed in intake, 9 still observed. Only the latter enter the weighting.
        total, receipts = project(proof, 9, {})[intake.TOTAL]
        self.assertEqual(total, 110)
        self.assertEqual(set(receipts), {"12", "13"})
        self.assertFalse(project(proof, 9, {}, snapshot_id="foreign"))
        self.assertFalse(project(proof, 9, {}, missing_cost_reason="unrelated"))
        issues = {}
        self.assertFalse(project(proof, 14, issues))
        self.assertIn("13 шт.", issues["21"])
        self.assertFalse(project({"lots": [proof["lots"][0]] * 2}, 9, {}))

    def test_rounded_equality_is_insufficient(self):
        c = two_deliveries()
        c["ff_lines"][1]["raw"]["cost_snapshot"].update(
            unit_cost_rub="100.00000000000000000000000000001", capital_delta_rub="-800.00000000000000000000000000008")
        proof = intake.intake_witness(21, c, COSTS)
        issues = {}
        self.assertFalse(project(proof, 4, issues))
        self.assertIn("разные цены", issues["21"])
        for invalid in (None, Decimal("NaN"), Decimal("0")):
            self.assertIsNone(intake.intake_witness(21, c, {**COSTS, ("13", 21): invalid}))

    def test_closing_lots_require_matching_ledger_and_predecessor(self):
        c = two_deliveries()
        opened = intake.intake_witness(21, c, COSTS)
        c["wb_supplies"][0]["status_id"] = 5
        c["vitrina_fbo_list_receipt"]["active_supply_ids"] = ["13"]
        event = {"source_id": "12:21", "event_type": "wb_final_acceptance", "nm_id": 21, "quantity": "5"}
        self.assertIsNone(intake.intake_witness(21, c, COSTS, events=[event]))
        self.assertIsNone(intake.intake_witness(21, c, COSTS, previous=prior(opened)))
        partial = intake.intake_witness(21, c, COSTS, previous=prior(opened), events=[event])
        self.assertEqual(project(partial, 9, {})[intake.TOTAL][0], 110)
        c["wb_supplies"][1]["status_id"] = 5
        c["vitrina_fbo_list_receipt"]["active_supply_ids"] = []
        posted = {("12:21", 21): {"quantity": Decimal(5)}, ("13:21", 21): {"quantity": Decimal(8)}}
        closed = intake.intake_witness(21, c, COSTS, previous=prior(partial), posted=posted)
        self.assertEqual(project(closed, 9, {})[intake.TOTAL][0], 110)
        self.assertIsNone(intake.intake_witness(21, c, COSTS, previous=prior(partial), posted=posted, events=[event]))
        c["wb_supplies"].pop(0)
        self.assertIsNone(intake.intake_witness(21, c, COSTS, previous=prior(closed), posted=posted))

    def test_closing_both_in_one_refresh_or_newest_first(self):
        for simultaneous in (True, False):
            with self.subTest(simultaneous=simultaneous):
                c = two_deliveries()
                opened = intake.intake_witness(21, c, COSTS)
                active = c["vitrina_fbo_list_receipt"]["active_supply_ids"]
                first = {"source_id": "12:21", "event_type": "wb_final_acceptance", "nm_id": 21, "quantity": "5"}
                second = {**first, "source_id": "13:21", "quantity": "8"}
                c["wb_supplies"][1]["status_id"] = 5
                active.remove("13")
                posted, events = {}, [second]
                if not simultaneous:
                    opened = intake.intake_witness(21, c, COSTS, previous=prior(opened), events=events)
                    self.assertEqual(project(opened, 9, {})[intake.TOTAL][0], 110)
                    posted = {("13:21", 21): {"quantity": Decimal(8)}}
                    events = []
                c["wb_supplies"][0]["status_id"] = 5
                active.remove("12")
                inputs = dict(previous=prior(opened), posted=posted)
                self.assertIsNone(intake.intake_witness(21, c, COSTS, **inputs, events=events))
                closed = intake.intake_witness(21, c, COSTS, **inputs, events=[*events, first])
                total, receipts = project(closed, 9, {})[intake.TOTAL]
                self.assertEqual((total, set(receipts)), (110, {"12", "13"}))
                self.assertFalse(project(closed, 14, {}))

    def test_no_repricing_or_takeover_of_unidentified_stock(self):
        c = footprint()
        opened = intake.intake_witness(21, c, COSTS)
        for unknown in ({}, prior(None), {"source_records": [{"missing_cost_reason": PHYSICAL}]}):
            self.assertIsNone(intake.intake_witness(21, c, COSTS, previous=unknown))
        c["ff_lines"][0]["raw"]["cost_snapshot"].update(unit_cost_rub="999.99", capital_delta_rub="-7999.92")
        revised = {("12", 21): Decimal("999.99")}
        self.assertIsNone(intake.intake_witness(21, c, revised, previous=prior(opened)))
        c["wb_supplies"][0]["status_id"] = 5
        c["vitrina_fbo_list_receipt"]["active_supply_ids"] = []
        self.assertIsNone(intake.intake_witness(21, c, revised, previous=prior(opened),
                                                posted={("12:21", 21): {"quantity": Decimal(5)}}))

    def test_stale_cycle_only_keeps_identity_for_fresh_recheck(self):
        c = footprint()
        opened = intake.intake_witness(21, c, COSTS)
        stale = intake.intake_provenance(21, {**c, "vitrina_fbo_list_receipt": None}, COSTS,
                                        previous=prior(opened), transit=None, posted={}, events=[])
        self.assertIsNone(stale[intake.PROOF])
        self.assertFalse(project(None, 5, {}, **{intake.RECHECK: stale[intake.RECHECK]}))
        previous = {"source_records": [{"missing_cost_reason": PHYSICAL, **stale}]}
        self.assertEqual(intake.intake_witness(21, c, COSTS, previous=previous), opened)
        c["ff_lines"][0]["operation_id"] = c["ff_operations"][0]["operation_id"] = "replacement"
        self.assertIsNone(intake.intake_witness(21, c, COSTS, previous=previous))

    def test_last_intake_closes_with_empty_active_slice(self):
        from packages.application.wb_supplies import UNFILTERED_COMPLETE_LIST
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE sheet_vitrina_v1_ff_stock_wb_supply_lifecycle(supply_id,last_observation_id,"
                       "last_observation_at,last_seen_complete_snapshot_at,lifecycle_state)")
            db.execute("CREATE TABLE sheet_vitrina_v1_wb_supplies_sync_runs(run_id,mode,status,phase,failed_enrich,"
                       "may_have_more,offset,pages_fetched,raw_fetched,run_limit,started_at,completed_at,last_error,logs_json)")
            db.execute("INSERT INTO sheet_vitrina_v1_wb_supplies_sync_runs VALUES "
                       "('run','incremental_refresh','success','completed',0,0,0,1,1,1000,?,?,NULL,?)",
                       (STAMP, STAMP, json.dumps([{"at": STAMP, "message": UNFILTERED_COMPLETE_LIST}])))
            c = footprint()
            opened = intake.intake_witness(21, c, COSTS)
            c["vitrina_fbo_list_receipt"] = intake.capture_list_receipt(db)
            self.assertIsNone(intake.intake_witness(21, c, COSTS))
            c["wb_supplies"][0]["status_id"] = 5
            closed = intake.intake_witness(21, c, COSTS, previous=prior(opened),
                                           posted={("12:21", 21): {"quantity": Decimal(5)}})
            self.assertEqual(closed["status_id"], 5)
            self.assertIn(intake.TOTAL, project(closed, 5, {}))
            db.execute("UPDATE sheet_vitrina_v1_wb_supplies_sync_runs SET failed_enrich=1")
            self.assertIsNone(intake.capture_list_receipt(db))

    def test_warehouse_saves_the_proof_when_transit_becomes_physical(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from apps.warehouse_wb_initial_valuation_smoke import seed, payload, RegistryUploadDbBackedRuntime
        from packages.application import warehouse_functional as wh
        with TemporaryDirectory() as root:
            block = wh.WarehouseFunctionalBlock(runtime=RegistryUploadDbBackedRuntime(runtime_dir=Path(root)),
                                                timestamp_factory=lambda: "2026-10-08T09:00:00Z")
            seed(block)
            capture = block._capture_sources(captured_at=STAMP, wb_payload=payload(fetched=STAMP))
            c = footprint()
            for key in ("ff_operations", "ff_lines", "wb_supplies", "vitrina_fbo_list_receipt"):
                capture[key] = c[key]
            capture["watermarks"].update(c["watermarks"])
            previous = {}
            with patch.object(wh, "replay_ff_cost_pools", return_value=({}, COSTS)):
                for physical in (0, 3, 5):
                    capture["wb_snapshot"]["items"] = [{"nm_id": 21, "quantity": physical,
                        "in_way_from_client": 5 - physical, "in_way_to_client": 0}]
                    lines, _, events, _, docs = block._calculate_lines(
                        capture=capture, previous=previous, cutover=block._cutover_row(), cutover_mode=False)
                    previous = {(line.warehouse_key, line.nm_id): line for line in lines}
                    wb = previous[wh.STAGE_WB, 21]
                    record = wb.provenance["source_records"][0]
                    self.assertEqual(record[intake.PROOF]["supply_id"], "12")
                    self.assertEqual(record["missing_cost_reason"], PHYSICAL if physical else "initial_wb_fbo_source_unresolved")
                    self.assertIsNone(wb.wac)
                    self.assertEqual((wb.quantity, wb.cost_covered_quantity, events, docs), (5, 0, [], []))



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
        with closing(sqlite3.connect(":memory:")) as c:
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
