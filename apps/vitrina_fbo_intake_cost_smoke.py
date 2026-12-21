"""Regressions for provisional intake display. Persistent finance and inventory values stay untouched."""
from contextlib import closing
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.application import vitrina_fbo_intake_cost as intake
from packages.application import shared_sku_cost_sources as authority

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


class MixedIntakeTests(TestCase):
    """The WB count, cumulative unloads and closing confirmations run on different clocks."""

    def setUp(self):
        from apps.shared_sku_cost_sources_smoke import fixture
        root = Path(self.enterContext(TemporaryDirectory()))
        self.runtime = SimpleNamespace(runtime_dir=root, db_path=root / "warehouse.sqlite3")
        self.db = self.enterContext(closing(fixture(self.runtime.db_path)))
        self.db.row_factory = sqlite3.Row
        self.db.execute(f"ALTER TABLE {authority.P}warehouse_functional_versions ADD COLUMN version_kind")
        self.db.execute("CREATE TABLE registry_upload_current_state(slot)")
        self.db.execute("CREATE TABLE sheet_vitrina_v1_ready_snapshots(snapshot_id)")
        # Insert in reverse order. A VACUUM or import may change rowids.
        for hour, quantity, accepted, sealed in (
                (5, 9, 8, True), (4, 9, 8, False), (3, 4, 2, False), (2, 7, 2, False), (1, 6, 0, False)):
            self.add(hour, quantity, accepted, sealed)
        self.db.commit()

    def add(self, hour, quantity, accepted, sealed=False, *, day=DAY):
        from packages.application.shared_sku_cost_sources import P, _digest, _json
        version = f"hour-{hour}"
        stamp = day + f"T{hour:02}:00:00Z"
        posted = day + f"T{hour:02}:01:00Z"
        raw = [dict(nmId=1, warehouseId=22, stockCount=quantity - 2, inWayToClient=1, inWayFromClient=1)]
        items = [dict(nm_id=nm, quantity=quantity - 2 if nm == 1 else 0,
                      in_way_to_client=int(nm == 1), in_way_from_client=int(nm == 1),
                      wb_contour_quantity=quantity if nm == 1 else 0) for nm in (1, 2, 3, 4)]
        mark = dict(fetched_at=stamp, snapshot_id=version, pagination_complete=True, digest=_digest(raw),
                    requested_count=4, raw_row_count=1)
        self.db.execute(f"INSERT INTO {P}warehouse_functional_versions VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (version, "warehouse_functional_cutover_v1", "good", day, posted, posted, stamp,
                         _digest(version), _json({"wb_snapshot": mark}), "hourly_wb_sync"))
        self.db.execute(f"INSERT INTO {P}warehouse_wb_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("stored-" + version, version, stamp, day, "[1,2,3,4]", 1, 1, "[0]", 1,
                         _digest(raw), _json(raw), _json(items), posted))
        lots = []
        for sid, units, price, closed in (("12", 8, "100", True), ("13", accepted, "200", sealed)):
            if units:
                lots.append(dict(supply_id=sid, dispatch_operation_id="debit-" + sid, status_id=5 if closed else 4,
                                 closed_dispatch_verified=closed, accepted_quantity=str(units), packed_quantity="8",
                                 dispatch_unit_price_rub=price, ff_wac_at_ledger_debit_rub=price,
                                 source_revision=version + sid, observed_at=stamp, list_observation_id=version))
        native = dict(source="official_wb_snapshot", snapshot_id=version, fetched_at=stamp,
                      snapshot_date=day, missing_cost_reason=PHYSICAL, **{intake.PROOF: {"lots": lots}})
        self.db.execute(f"INSERT INTO {intake.BALANCES} VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (version, "wb", 1, str(quantity), None, "0", "0", "wb_cost_unavailable", 0,
                         str(quantity - 2), "1", "1", _json({"source_records": [native]})))

    def wb(self, hour, day=DAY):
        return authority.capture_wb_component(None, day=day, nm_ids=[1, 2, 3, 4],
                                              version_id=f"hour-{hour}", connection=self.db)

    def book(self, hour):
        from apps import fbs_accounting_historical_revision_smoke as inventory
        basis = [("A", 1, 2, "180"), ("A", 2, 4, "250"), ("A", 3, 1, "500"), ("A", 4, 0, "100")]
        wb = self.wb(hour)
        _, retained = inventory.dated_sources(DAY, basis)
        retained["wb_version_id"] = wb["version_id"]
        for row in wb["rows"]:
            retained["rows"][str(row["nm_id"])]["stages"]["WB"].update(
                quantity=str(row["quantity"]), capital_rub=row["capital_rub"], wac_rub=None)
        retained["source_digest"] = intake.fingerprint({k: v for k, v in retained.items() if k != "source_digest"})
        with patch.object(inventory, "BASE", DAY), patch.object(inventory, "dated_sources", return_value=(wb, retained)):
            return inventory.saved_book(end=DAY, basis=basis, fbo=[("A", 1, 3, "80")])[0]

    def test_partial_unloading_withdrawal_and_closure(self):
        from packages.application import day_capital_sources as capital, metric_day_calculations as calculations
        from packages.application.shared_sku_cost import SharedSkuCostSnapshot
        from datetime import date
        self.db.execute("PRAGMA query_only=ON")
        for hour, unit in ((1, 100), (2, 125), (3, 125), (4, 170), (5, 170)):
            with self.subTest(hour=hour):
                book = self.book(hour)
                wb, shared, display = (book[key][DAY] for key in ("wb_days", "shared_days", "presentations"))
                binding = dict(source=intake.SOURCE, book_version=intake.fingerprint(book), date=DAY,
                               effective_date=DAY, presentation_version=display["version_id"], quality=display["quality"])
                receipt = capital.bound_capital(self.db, DAY, {"requested_nm_ids": [1, 2, 3, 4]}, binding, book)
                proof = receipt["preliminary"]["1"]
                self.assertEqual(Decimal(proof["wb_unit_cost"]), unit)
                # 6 old + 2 new at 200 give 125. The observed exit leaves 4 at
                # 125. Only the increment 8 - 2 enters the next pool, yielding 170.
                qty = wb["rows"][0]["quantity"]
                self.assertEqual(Decimal(proof["capital_rub"]), qty * unit + 2*180 + 3*80)
                self.assertEqual(Decimal(proof["quantity"]), qty + 5)
                self.assertEqual(bool(intake.dated_wac_proof(self.db, wb)), hour != 1)
                self.assertEqual(bool(proof.get("weighted_intake")), hour != 1)
                self.assertTrue(calculations.capital_facts(receipt))
                self.assertIsNone(display["rows"]["1"]["stages"]["WB"]["capital_rub"])
                self.assertEqual(binding["book_version"], intake.fingerprint(book))
                # Finance keeps the accounting result even when the display is priced.
                sale = SharedSkuCostSnapshot([shared], effective_date=DAY).resolve(
                    nm_id="1", operation_date=date.fromisoformat(DAY))
                self.assertEqual((sale["status"], sale["reason"]), ("missing", "wb_cost_coverage_incomplete"))

    def test_reject_discontinuity_and_ignore_later_revisions(self):
        prior = self.wb(2)
        original = intake.dated_wac_proof(self.db, prior)
        book = self.book(5)
        current, shared = (book[key][DAY] for key in ("wb_days", "shared_days"))
        mixed = intake.dated_wac_proof(self.db, current)
        base = "$.source_records[0]." + intake.PROOF + ".lots[1]."
        changes = [("dispatch_operation_id", "other"), ("dispatch_unit_price_rub", "300"),
                   ("packed_quantity", "12"), ("accepted_quantity", "1"), ("observed_at", DAY + "T08:00:00Z")]
        mutations = [(f"UPDATE {intake.BALANCES} SET provenance_json=json_set(provenance_json,?,?)",
                      (base+k, v)) for k, v in changes]
        mutations += [(f"DELETE FROM {intake.BALANCES}", ()),
                      (f"UPDATE {intake.BALANCES} SET provenance_json=json_set(provenance_json,'$.source_records[0].source','manual')", ()),
                      (f"UPDATE {authority.P}warehouse_wb_snapshots SET raw_rows_json='[]'", ()),
                      (f"UPDATE {authority.P}warehouse_functional_versions SET source_watermarks_json='invalid'", ()),
                      (f"UPDATE {authority.P}warehouse_functional_versions SET published_at=?", (DAY+"T04:00:00Z",))]
        for sql, operands in mutations:
            with self.subTest(sql=sql, operands=operands):
                self.db.execute("SAVEPOINT damage")
                self.db.execute(sql + " WHERE version_id='hour-3'", operands)
                self.assertEqual(intake.dated_wac_proof(self.db, prior), original)
                self.assertNotEqual(intake.dated_wac_proof(self.db, current), mixed)
                self.assertFalse(intake.estimate_cells(self.db, shared, current, DAY))
                self.db.execute("ROLLBACK TO damage")
                self.db.execute("RELEASE damage")

    def test_sealed_interval_still_requires_positive_coverage(self):
        for hour in range(6, 16):
            self.add(hour, 7, 8, sealed=True)
        current = self.wb(15)
        cache = {}
        with patch.object(authority, "capture_wb_intake", wraps=authority.capture_wb_intake) as read:
            good = intake.dated_wac_proof(self.db, current, cache=cache)
            self.assertEqual(read.call_count, 6)
            self.assertEqual(intake.dated_wac_proof(self.db, current, cache=cache), good)
            self.assertEqual(read.call_count, 6)
        self.db.execute(f"UPDATE {intake.BALANCES} SET quantity='0' WHERE version_id='hour-9'")
        self.assertNotEqual(intake.dated_wac_proof(self.db, current), good)
        self.assertFalse(intake.estimate_cells(self.db, self.book(15)["shared_days"][DAY], current, DAY))

    def test_no_layer_can_cross_an_unobserved_business_day(self):
        day = "2026-12-12"
        self.add(7, 8, 8, sealed=True, day=day)
        current = self.wb(7, day)
        shared = self.book(5)["shared_days"][DAY]
        shared["business_date"] = day
        shared["source"].update(wb_version_id=current["version_id"], wb_source_digest=current["source_digest"])
        missing = intake.dated_wac_proof(self.db, current)
        self.assertFalse(intake.estimate_cells(self.db, shared, current, day))
        self.add(6, 8, 8, sealed=True, day="2026-12-11")
        self.assertNotEqual(intake.dated_wac_proof(self.db, current), missing)
        self.assertIn(intake.TOTAL, intake.estimate_cells(self.db, shared, current, day))

    def test_targeted_replay_can_only_copy_its_immediate_base(self):
        versions = f"{authority.P}warehouse_functional_versions"
        snapshots = f"{authority.P}warehouse_wb_snapshots"
        book = self.book(5)
        current, shared = (book[key][DAY] for key in ("wb_days", "shared_days"))
        original = intake.dated_wac_proof(self.db, current)
        for i, base in enumerate(("hour-3", "copy-1"), 1):
            version, stamp = f"copy-{i}", DAY + f"T03:{i}0:00Z"
            self.db.execute(f"INSERT INTO {versions} VALUES(?,?,?,?,?,?,?,?,?,?)", (
                version, "warehouse_functional_cutover_v1", "good", "2026-08-01", stamp, stamp, stamp,
                version, json.dumps({"base_version_id": base}), "targeted_supplier_replay"))
            self.db.execute(f"""INSERT INTO {intake.BALANCES}
                SELECT ?,warehouse_key,nm_id,quantity,wac_rub,capital_rub,cost_covered_quantity,quality,certified,
                       wb_quantity,wb_in_way_to_client,wb_in_way_from_client,provenance_json
                FROM {intake.BALANCES} WHERE version_id=?""", (version, base))
            self.db.execute(f"""INSERT INTO {snapshots}
                SELECT ?,?,fetched_at,snapshot_date,requested_nm_ids_json,pagination_complete,page_count,
                       page_offsets_json,raw_row_count,raw_rows_digest,raw_rows_json,items_json,?
                FROM {snapshots} WHERE version_id=?""", (f"stored-{version}", version, stamp, base))
        copied = intake.dated_wac_proof(self.db, current)
        self.assertNotEqual(copied, original)
        values = {}
        intake.estimate_cells(self.db, shared, current, DAY, valuations=values)
        self.assertEqual(Decimal(values["1"]["wb_unit_cost"]), 170)
        for sql in (
                f"UPDATE {versions} SET source_watermarks_json=json_object('base_version_id','hour-3')",
                f"UPDATE {versions} SET source_watermarks_json='{{}}'",
                f"UPDATE {versions} SET version_kind='hourly_wb_sync'",
                f"UPDATE {intake.BALANCES} SET wb_in_way_to_client='0'",
                f"UPDATE {intake.BALANCES} SET provenance_json='{{}}'",
                f"DELETE FROM {intake.BALANCES}",
                f"UPDATE {snapshots} SET items_json='[]'",
                f"DELETE FROM {snapshots}"):
            with self.subTest(mutation=sql):
                self.db.execute("SAVEPOINT damage")
                self.db.execute(sql + " WHERE version_id='copy-2'")
                self.assertNotEqual(intake.dated_wac_proof(self.db, current), copied)
                self.assertFalse(intake.estimate_cells(self.db, shared, current, DAY))
                self.db.execute("ROLLBACK TO damage")
                self.db.execute("RELEASE damage")

    def test_group_and_total_use_the_same_bound_cost_once(self):
        from packages.application import fbs_accounting_runtime as accounting, web_vitrina_group_blocks as groups
        from packages.application.sheet_vitrina_v1_our_wb_costs import extend_metrics_with_our_wb_cost_metrics
        from packages.application.web_vitrina_window_read_context import window_read_context
        from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item
        from packages.contracts.web_vitrina_contract import WebVitrinaContractRow

        book = self.book(5)
        display = book["presentations"][DAY]
        version = accounting._save_book(self.runtime.runtime_dir, book, expected=None, operation_id="fixture")
        binding = dict(source=intake.SOURCE, book_version=version, effective_date=DAY, date=DAY, ready_target="ready",
                       presentation_version=display["version_id"], quality=display["quality"])
        meta = dict(ready_publication_target="ready", fbs_accounting_bindings={DAY: binding})
        metrics = {m.metric_key: m for m in extend_metrics_with_our_wb_cost_metrics([])}
        config = [ConfigV2Item(n, True, str(n), "B" if n == 3 else "A", n) for n in (1, 2, 3, 4)]
        rows = []
        for nm, cost in ((1, None), (2, 250), (3, 500), (4, None), (None, None)):
            scope, key = (f"SKU:{nm}", intake.COST) if nm else ("TOTAL", "total_" + intake.COST)
            info = accounting.FbsInventorySnapshot.cell_presentation(cost, data=display, nm=nm, metric_key=key)
            rows.append(WebVitrinaContractRow(scope+"|"+key, 1, "SKU" if nm else "TOTAL", scope, "", key, "",
                                              "", "", None, nm, "number", {DAY: cost}, {DAY: dict(info, candidate_only=False)}))
        with window_read_context(self.runtime.db_path, runtime_dir=self.runtime.runtime_dir), patch.object(
                groups, "load_buyout_percent_snapshot_metrics", return_value={}):
            rows = groups.include_group_rows(rows, groups=[dict(group_key=g, label=g) for g in ("A", "B")],
                config=config, metrics=metrics, formulas={}, dates=[DAY], runtime=self.runtime, today=DAY,
                parameters3=None, parameters4=None, cost_basis=groups.accepted_cost_basis(self.runtime, meta, [DAY]))
            def render(metadata):
                return {r.row_id: r for r in intake.apply_rows(rows, runtime=self.runtime, metadata=metadata, dates=[DAY])}
            result = render(meta)
            old = render(dict(meta, ready_publication_target="foreign"))
            group = "GROUP:A|total_" + intake.COST
            self.assertEqual(old[group].values_by_date[DAY], 250)
            self.assertEqual(result["GROUP:B|total_" + intake.COST], old["GROUP:B|total_" + intake.COST])
            self.assertEqual(result["SKU:4|" + intake.COST], old["SKU:4|" + intake.COST])
            for key, price in (("SKU:1|" + intake.COST, 2130/14), (group, 3130/18), (intake.TOTAL, 3630/19)):
                self.assertAlmostEqual(result[key].values_by_date[DAY], price)
                info = result[key].presentation_by_date[DAY]
                self.assertEqual(info["state"], "unconfirmed")
                self.assertEqual(info["source_provenance"]["weighted_intake"]["1"]["opening_quantity"], 6)
            self.assertEqual(result[group].presentation_by_date[DAY]["aggregation_evidence"]["eligible_nm_ids"], [1, 2])
            self.assertIsNone(old[intake.TOTAL].values_by_date[DAY])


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
