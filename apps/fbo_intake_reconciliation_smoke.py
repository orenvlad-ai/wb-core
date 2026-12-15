"""FBO initial valuation and operation-only reporting across partial/final acceptance."""

from contextlib import closing
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.application import fbo_intake_evidence as evidence, warehouse_fbo_intake as warehouse
from packages.application import fbo_intake_reporting as reports, fbo_intake_sales as sales
from packages.application.current_fbo_supply_close import allocate_capital
from packages.application.dependency_proof import (
    CompletionProofError, DependencyProof, DetachedReadConnection, install_dependency_revisions,
)
from packages.application.fbo_forward_costs import apply_pending
from packages.application.fbs_snapshot_cost import fingerprint
from packages.application.vitrina_fbo_intake_cost import PROOF
from packages.application.vitrina_last_known_cost import ApprovedEstimateCostSnapshot
from packages.application.warehouse_functional import WarehouseLine, _wb_valuation_report
from packages.application.wb_finance_daily import WbFinanceDailyBlock
from packages.application.wb_finance_weekly import WbFinanceWeeklyBlock

DAY, NEXT = "2026-12-10", "2026-12-11"
STAMP = DAY + "T09:00:00Z"
P = evidence.P


def lot(sid="12", qty=5, status=5):
    return dict(supply_id=sid, packed_quantity="8", accepted_quantity=str(qty), status_id=status,
                dispatch_operation_id="op" + sid, dispatch_unit_price_rub="100",
                closed_dispatch_verified=status == 5, source_revision="rev" + sid,
                ff_wac_at_ledger_debit_rub="100")


def layer(receipt, fee="3"):
    return {**receipt, "wb_supply_id": receipt["supply_id"], "cost_freshness": "current",
            "downstream_cost_layer_fingerprint": "freight", "downstream_pre_acceptance_addon_rub": fee,
            "wb_paid_acceptance_addon_rub": "0"}


def event(receipt, fee="3", previous=0):
    q = int(receipt["accepted_quantity"])
    total = q * (100 + int(fee))
    dq = 0 if previous else q
    p = dict(layer(receipt, fee), previously_posted_accepted_quantity=q-dq,
             previously_posted_accepted_capital_rub=previous, accepted_quantity_delta=dq,
             accepted_capital_delta_rub=total-previous, target_accepted_capital_rub=total,
             cumulative_accepted_quantity=q)
    return dict(source_id=receipt["supply_id"]+":21", event_type="wb_final_acceptance", nm_id=21,
                business_date=DAY, event_id="event"+str(previous), quantity=dq,
                capital_rub=total-previous, provenance=p)


class Intake(TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        for name, fields in {
            "ff_stock_operations": "operation_id,source_object_id,created_at,source_type",
            "ff_stock_operation_lines": "operation_id,nm_id,quantity_delta",
            "ff_pool_dispatch_valuations": "operation_id,valuation_digest,valuation_json",
            "warehouse_functional_versions": "version_id,status,created_at,published_at",
            "warehouse_wb_snapshots": "version_id,snapshot_date,fetched_at",
            "warehouse_functional_balances": "version_id,warehouse_key,nm_id,quantity",
            "wb_supplies_fbs_order_observations": "nm_id,observed_at",
            "wb_fbs_stock_snapshot_runs": "run_id,registry_run_id,run_sequence,seller_warehouse_id,snapshot_at,"
                                          "status,complete,source_digest,requested_chrt_count,dense_row_count",
            "wb_fbs_stock_snapshot_rows": "run_id,seller_warehouse_id,nm_id,amount",
            "warehouse_opening_cost_map": "nm_id,created_at", "warehouse_unmatched_doprinato": "nm_id,created_at",
            "fbo_forward_cost_effects": "nm_id,requested_at,status",
        }.items():
            self.conn.execute(f"CREATE TABLE {P}{name}({fields})")
        self.insert("warehouse_functional_versions", "old", "good", DAY, DAY)
        self.insert("warehouse_wb_snapshots", "old", DAY, DAY+"T05:00:00Z")
        self.insert("wb_fbs_stock_snapshot_runs", "fbs", "reg", 1, 1, STAMP, "success", 1, "digest", 1, 1)
        self.insert("wb_fbs_stock_snapshot_rows", "fbs", 1, 21, 0)
        self.lots = [lot(), lot("13", 6, 4)]
        for item in self.lots:
            op = item["dispatch_operation_id"]
            line = dict(allocate_capital(10, 1000, 8), pool="FBO", nm_id=21, quantity_delta=-8)
            value = dict(lines=[line], book_version="book", contract="fbo_dispatch_accounting_valuation_v1",
                         operation_id=op)
            self.insert("ff_stock_operations", op, item["supply_id"], DAY+"T06:00:00Z", "wb_supply")
            self.insert("ff_stock_operation_lines", op, 21, -8)
            self.insert("ff_pool_dispatch_valuations", op, fingerprint(value), json.dumps(value))
        self.zero = {"complete": True, "source": {"snapshot_id": "zero"},
                     "rows": [{"quantity": 0, "quality": "complete_official_wb_zero"}]}
        scope = patch("packages.application.shared_sku_cost_sources.capture_wb_component", return_value=self.zero)
        self.capture = scope.start()
        self.addCleanup(scope.stop)

    def insert(self, table, *values):
        self.conn.execute(f"INSERT INTO {P}{table} VALUES({','.join('?' for _ in values)})", values)

    def gap(self, q=12, physical=9):
        wb = dict(quantity=q, components=dict(physical=physical, to_customer=1, from_customer=q-physical-1),
                  source=dict(fetched_at=STAMP))
        return evidence.provisional_gap(self.conn, 21, wb, self.lots)

    def test_open_and_closed_ceiling(self):
        self.assertEqual(self.gap()["unmatched_quantity"], 1)
        self.assertEqual(self.gap(13)["dispatch_ceiling"], 13)
        self.assertFalse(self.gap(14))
        self.assertFalse(self.gap(12, 11))
        self.assertFalse(self.gap(12, 9.5))
        self.lots[1] = lot("13", 6, 5)
        self.assertFalse(self.gap())

    def test_missing_or_future_zero_and_additional_debit(self):
        self.zero["complete"] = False
        self.assertFalse(self.gap())
        self.zero["complete"] = True
        self.insert("warehouse_functional_versions", "future", "good", NEXT, NEXT)
        self.insert("warehouse_wb_snapshots", "future", DAY, DAY+"T05:30:00Z")
        self.assertEqual(self.gap()["zero_version"], "old")
        self.insert("ff_stock_operations", "extra", "14", DAY+"T05:59:00Z", "wb_supply")
        self.insert("ff_stock_operation_lines", "extra", 21, -1)
        self.assertFalse(self.gap())

    def test_invalid_fbs_evidence_and_mixed_origin(self):
        self.conn.execute(f"UPDATE {P}wb_fbs_stock_snapshot_runs SET complete=0")
        self.assertFalse(self.gap())
        self.conn.execute(f"UPDATE {P}wb_fbs_stock_snapshot_runs SET complete=1")
        self.insert("wb_supplies_fbs_order_observations", 21, DAY)
        self.assertFalse(self.gap())

    def test_capital_only_correction_and_pending_fee(self):
        first, correction = event(lot()), event(lot(), "4", previous=515)
        self.assertEqual(evidence.settled_layer(21, lot(), [first, correction])["unit_cost_rub"], "104")
        for k, v in (("cost_freshness", "preliminary"), ("target_accepted_capital_rub", 521),
                     ("ff_wac_at_ledger_debit_rub", "99")):
            bad = deepcopy(correction)
            bad["provenance"][k] = v
            with self.assertRaises(ValueError):
                evidence.settled_layer(21, lot(), [first, bad])
        self.insert("fbo_forward_cost_effects", 21, DAY, "pending")
        self.assertTrue(evidence.initial_dispatches(self.conn, 21, self.lots, STAMP, settling=True))
        self.assertFalse(self.gap())

    def test_original_mismatch_survives_sale_and_failed_refresh(self):
        item = {PROOF: {"lots": self.lots}, "snapshot_date": DAY}
        warehouse.track_intake(item, None, 13, DAY, {})
        prior = WarehouseLine("wb", 21, D(13), D(0), D(0), "wb_cost_unavailable", {"source_records": [item]})
        gap = _wb_valuation_report([prior])["missing"][0][warehouse.GAP]
        self.assertEqual(gap["first_unmatched"], 2)
        for new in ({PROOF: None}, {PROOF: item[PROOF]}):
            warehouse.track_intake(new, prior, 10, NEXT, {})
            self.assertEqual(new[warehouse.GAP]["first_unmatched"], 2)
            self.assertEqual(new[warehouse.GAP]["first_date"], DAY)
            self.assertEqual(new[warehouse.GAP]["peak_quantity"], 13)

    def test_settlement_uses_periodic_replay_and_reopens_on_correction(self):
        lots = [lot(), lot("13", 6)]
        layers = {"12": layer(lots[0]), "13": layer(lots[1], "1")}
        item = {PROOF: {"lots": lots}, "snapshot_id": "s", "snapshot_date": NEXT}
        warehouse.track_intake(item, None, 10, NEXT, layers)
        line = WarehouseLine("wb", 21, D(10), D(0), D(0), "wb_cost_unavailable", {"source_records": [item]})
        inputs = {"layers": {"12": dict(unit_cost_rub="103", accepted_quantity=5, business_date=DAY),
                             "13": dict(unit_cost_rub="101", accepted_quantity=6, business_date=NEXT)}, "sold": 1, "sales": {}, "highs": {DAY: "3"}}
        snap = {"snapshot_id": "s", "snapshot_date": NEXT, "fetched_at": STAMP,
                "items": [{"nm_id": 21, "quantity": 10}]}
        daily = [dict(nm_id=21, as_of_date=d, wac_rub=w, quantity=q, fingerprint="digest",
                      provenance=dict(snapshot_carried_forward=False, snapshot_id="s", previous_snapshot_quantity=p))
                 for d, w, q, p in [(DAY, "103", 4, 0), (NEXT, "101.8", 10, 4)]]
        with patch.object(warehouse, "_inputs", return_value=inputs):
            priced = warehouse.restore(self.conn, [line], daily, snap, [], [], None)[0]
            self.assertEqual(priced.wac, D("101.8"))
            proof = priced.provenance["source_records"][0][warehouse.RECOVERY]
            self.assertEqual(proof["highs"][NEXT], "10")
            changed = {DAY: {"batch": "old", "source": "v1", "sold": {"12": 1}},
                       NEXT: {"batch": "new", "source": "v2", "sold": {"13": 1}}}
            with patch.object(warehouse, "read_movements", return_value=changed):
                self.assertFalse(warehouse.carry_settlement(priced, layers, 8, 0, {},
                                                             runtime_dir=None, day="2026-12-12"))
            self.assertIsNone(warehouse.restore(self.conn, [line], daily[1:], snap, [], [], None)[0].wac)
            self.assertIs(warehouse.restore(self.conn, [priced], daily, snap, [], [], None)[0], priced)
        state = dict(effects=[dict(status="pending", reason="current_wb_cost_basis_missing", effect_id="late",
                                    nm_id=21, amount_rub="5", snapshot_json="{}")],
                     order_boundaries={"21": {"business_date": NEXT, "status": "ready"}})
        posted, changes = apply_pending([priced], state, snapshot=snap, posted_at=NEXT)
        self.assertEqual(posted[0].capital, D(1023))
        self.assertEqual(changes[0]["status"], "posted")
        self.assertEqual(apply_pending(posted, {"effects": changes}, snapshot=snap, posted_at=NEXT), (posted, []))
        target = {}
        moves = {DAY: {"batch": "b", "source": "v", "sold": {"12": 1}}}
        with patch.object(warehouse, "read_movements", return_value=moves):
            def carry(q, delta=0):
                return warehouse.carry_settlement(posted[0], layers, q, delta, target, runtime_dir=None, day=NEXT)
            self.assertTrue(carry(10))
            self.assertIn(warehouse.RECOVERY, target)
            self.assertFalse(carry(11))
            self.assertFalse(carry(15, 5))
            third = lot("14")
            layers["14"] = layer(third)
            self.assertTrue(warehouse.carry_settlement(posted[0], layers, 15, 5, {}, runtime_dir=None,
                                                        day=NEXT, events=[event(third)]))
            layers["14"]["cost_freshness"] = "unavailable"
            self.assertFalse(warehouse.carry_settlement(posted[0], layers, 15, 5, {}, runtime_dir=None,
                                                         day=NEXT, events=[event(third)]))
            moves[DAY] = {"batch": "replacement", "source": "v2", "sold": {"12": 2}}
            self.assertFalse(carry(9))  # Two withdrawals also contradict the first priced snapshot.
            self.assertFalse(carry(10))
            moves[DAY]["sold"]["12"] = 3
            self.assertFalse(carry(7))  # Current quantity fits, but 3 + 3 exceeds 5 on the initial day.
            moves[DAY]["sold"]["12"] = 2
            layers["13"]["accepted_quantity"] = 5
            self.assertFalse(carry(8, -1))


class Exact:
    version_id = "version"
    formula_version = "formula"
    effective_date = DAY

    def metadata(self):
        return dict(version_id=self.version_id, candidate_only=False, cost_method_version=self.formula_version,
                    effective_date=DAY)

    def applies_to(self, operation_date):
        return True

    def resolve(self, *, nm_id, operation_date):
        day = operation_date.isoformat()
        return dict(status="missing", reason="wb_cost_coverage_incomplete", nm_id=nm_id, operation_date=day,
                    canonical_source_date=day, canonical_source_version="missing", source_digest="missing",
                    canonical_source_identity="missing", formula_version=self.formula_version)


def sale(sid=12, day=DAY, rrd=1):
    return dict(rrDate=day, saleDt=day+"T06:00:00Z", nmId=21, giId=sid, officeName="Склад WB",
                quantity=1, reportId=100, rrdId=rrd, docTypeName="Продажа",
                sellerOperName="Продажа", retailPriceWithDisc="250")


def book(rows, accepted=1):
    batch, index = {}, {}
    for row in rows:
        day, sid = row["rrDate"], str(row["giId"])
        batch.setdefault(day, dict(sales=[], source="ledger"+day))["sales"].append({
            "sid": sid, "units": 1, "return": False, "nm": "21", "key": sales.movement_key(row)})
        index.setdefault(day, {"21": {}})["21"][sid] = dict(business_date=DAY, version="v"+day,
            unit_cost_rub="103" if sid == "12" else "101", accepted_quantity=accepted)
    return ApprovedEstimateCostSnapshot(Exact(), {}, reports.bind_sales(index, batch))


class Finance(TestCase):
    def calc(self, rows, snapshot, weekly=False):
        with TemporaryDirectory() as root, closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            block = (WbFinanceWeeklyBlock if weekly else WbFinanceDailyBlock)(Path(root), shared_cost_snapshot=snapshot)
            return block._calculate_cogs(db, rows, date.fromisoformat(DAY), include_details=True)

    def test_two_supplies_both_orders_both_reports(self):
        rows = [sale(), sale(13, rrd=2)]
        snapshot = book(rows)
        for operations in (rows, rows[::-1]):
            for weekly in (True, False):
                result = self.calc(operations, snapshot, weekly)
                self.assertEqual(result["cogs_rub"], "204.0000")
                self.assertEqual(result["profit_coverage_status"], "estimated")
                self.assertEqual(result["estimated_units"], 2)
                self.assertEqual({r["rrd_id"]: r["unit_cost_rub"] for r in result["detail_rows"]},
                                 {"1": "103.0000", "2": "101.0000"})
        self.assertEqual(snapshot.resolve(nm_id="21", operation_date=date.fromisoformat(DAY))["status"], "missing")
        self.assertEqual(snapshot.metadata()["fbo_sale_estimate_policy"], reports.METHOD)

    def test_prefix_read_is_in_the_publication_proof(self):
        for split in (False, True):
            with self.subTest(split=split), TemporaryDirectory() as tmp:
                root = Path(tmp)
                op = root / "op"
                raw = root / "raw" if split else op
                with closing(sqlite3.connect(op)) as db:
                    install_dependency_revisions(db)
                    db.commit()
                with closing(sqlite3.connect(raw)) as db:
                    db.executescript("""
                        CREATE TABLE wb_finance_daily_pointers(batch_id,seller_id,report_day,content_hash,row_count);
                        CREATE TABLE wb_finance_daily_batches(batch_id,seller_id,report_day,content_hash,row_count,terminal_status);
                        CREATE TABLE wb_finance_daily_raw_rows(batch_id,seller_id,report_day,report_id,rrd_id,raw_json);
                    """)
                    db.execute("INSERT INTO wb_finance_daily_pointers VALUES(1,2,?,'hash',1)", (DAY,))
                    db.execute("INSERT INTO wb_finance_daily_batches VALUES(1,2,?,'hash',1,204)", (DAY,))
                    db.execute("INSERT INTO wb_finance_daily_raw_rows VALUES(1,2,?,100,1,?)", (DAY, json.dumps(sale())))
                    install_dependency_revisions(db)
                    db.commit()
                with closing(sqlite3.connect(op)) as db:
                    if split:
                        db.execute("ATTACH DATABASE ? AS finance_raw_store", (str(raw),))
                    db.execute("PRAGMA query_only=ON")
                    observer = DetachedReadConnection(db)
                    proof = DependencyProof.capture(observer)
                    with proof.observe():
                        moves = sales.read_movements(root, DAY, DAY, [21], observed=observer)
                        self.assertEqual(moves[DAY]["sales"][0]["key"], sales.movement_key(sale()))
                    proof.seal()
                    with closing(sqlite3.connect(raw)) as writer:
                        writer.execute("UPDATE wb_finance_daily_pointers SET batch_id=2")
                        writer.commit()
                    with self.assertRaises(CompletionProofError):
                        proof.assert_current(observer)

    def test_overdraw_is_dated_and_order_independent(self):
        rows = [sale(), sale(day=NEXT, rrd=2)]
        snapshot = book(rows)
        self.assertEqual([self.calc([r], snapshot)["unmatched_units"] for r in rows], [0, 1])
        self.assertEqual(self.calc(rows[::-1], snapshot, True)["unmatched_units"], 1)
        self.assertEqual(self.calc([rows[0]]*2, snapshot)["unmatched_units"], 2)

    def test_foreign_identity_return_and_fbs(self):
        snapshot = book([sale()])
        for changes in (dict(giId=0), dict(supplyId=13), dict(deliveryType="FBS"), dict(isFbs=True),
                        dict(officeName="Склад поставщика - везу на склад WB"), dict(docTypeName="Возврат"),
                        dict(sellerOperName="Коррекция"), dict(quantity=-1), dict(saleDt=NEXT), dict(rrdId=5)):
            with self.subTest(changes=changes):
                self.assertEqual(self.calc([{**sale(), **changes}], snapshot)["unmatched_units"], 1)

    def test_transit_fees_and_exact_replacement(self):
        l = lot(status=4)
        r = dict(layer(l), flow_quantity=3, flow_capital_rub=309, pre_acceptance_unit_cost_rub=103,
                 cost_covered_quantity=3, business_date=DAY)
        self.assertEqual(reports._transit_layer(l, [r])["unit_cost_rub"], "103")
        for bad in (dict(source_revision="later"), dict(cost_freshness="pending"), dict(flow_capital_rub=300)):
            with self.assertRaises(ValueError):
                reports._transit_layer(l, [{**r, **bad}])
        snapshot = book([sale()])
        exact = snapshot.exact.resolve(nm_id="21", operation_date=date.fromisoformat(DAY))
        before = snapshot.resolve(nm_id="21", operation_date=date.fromisoformat(DAY))
        self.assertNotEqual(before["source_digest"], exact["source_digest"])
        exact.update(status="resolved", reason="", quality="closed", unit_cost_rub="120",
                     projection_quality="closed", selection_method="exact", source_digest="exact")
        with patch.object(snapshot.exact, "resolve", return_value=exact):
            result = self.calc([sale()], snapshot)
            self.assertEqual(result["profit_coverage_status"], "complete")
            self.assertEqual(result["cogs_rub"], "120.0000")


if __name__ == "__main__":
    main()
