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
from packages.application import fbo_dispatch_valuation as valuation, fbo_supply_lifecycle as lifecycle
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

    def closed_and_transit(self, *, single=False):
        """A real physical debit, a different frozen accounting WAC and no WB acceptance."""
        self.conn.row_factory = sqlite3.Row
        for table, names in {
            "warehouse_functional_versions": "business_effective_date source_watermarks_json",
            "warehouse_functional_balances": "wac_rub capital_rub cost_covered_quantity quality provenance_json",
            "ff_stock_operations": "operation_type source_key source_object_label business_effective_date diagnostics_json",
            "ff_stock_operation_lines": "line_no",
        }.items():
            for name in names.split():
                self.conn.execute(f"ALTER TABLE {P}{table} ADD COLUMN {name}")
        self.conn.executescript(f"""
            CREATE TABLE {P}warehouse_business_operations(operation_id,operation_type,source_system,source_type,
                source_id,source_revision,idempotency_epoch,business_date,posted_at,metadata_json);
            CREATE TABLE {P}ff_pool_movement_lines(operation_id,line_no,facility_id,pool,nm_id,quantity_delta,
                capital_delta_rub,wac_snapshot_rub,metadata_json);
            CREATE TABLE {P}warehouse_functional_events(version_id,nm_id,event_type,event_id,source_id,
                created_at,business_date,quantity,capital_rub,provenance_json);
        """)
        accepted, posted = DAY+"T07:00:00Z", DAY+"T08:00:00Z"
        self.insert("warehouse_functional_versions", "accepted", "good", accepted, accepted, DAY, "{}")
        self.lots = [lot(), lot("13", 6)]
        if single:
            self.lots.pop()
            for table in ("ff_stock_operations", "ff_stock_operation_lines", "ff_pool_dispatch_valuations"):
                self.conn.execute(f"DELETE FROM {P}{table} WHERE operation_id='op13'")
        for receipt in self.lots:
            sid = receipt["supply_id"]
            item = event(receipt, "3" if sid == "12" else "1")
            item["provenance"]["source_revision"] = "at-acceptance-"+sid
            self.insert("warehouse_functional_events", "accepted", 21, "wb_final_acceptance", "e"+sid,
                        item["source_id"], accepted, DAY, item["quantity"], item["capital_rub"],
                        json.dumps(item["provenance"]))
        key = "wb_supply_debit:supply:14"
        op = "fbod_" + lifecycle.digest(key)[:32]
        composition, origin = {"21": 3}, {"facility_id": "ff"}
        self.insert("ff_stock_operations", op, "14", posted, "wb_supply", "auto_writeoff", key, "14", DAY,
                    json.dumps(dict(contract=lifecycle.CONTRACT, origin=origin, composition=composition)))
        self.insert("ff_stock_operation_lines", op, 21, -3, 1)
        self.insert("warehouse_business_operations", op, "wb_supply_dispatch", lifecycle.CONTRACT, "wb_supply",
                    key, lifecycle.digest(composition), 1, DAY, posted,
                    json.dumps(dict(supply_id="14", origin=origin, composition=composition)))
        physical = dict(nm_id=21, facility_id="ff", pool="FBO", quantity_delta=-3, **allocate_capital(3, "120", 3))
        self.insert("ff_pool_movement_lines", op, 1, "ff", "FBO", 21, -3, "-120", "40", json.dumps(physical))
        value = dict(operation_id=op, contract=valuation.CONTRACT, business_date=DAY, book_version="book",
                     native_digest=valuation.native_identity(self.conn, op), document_manifest_digest="docs",
                     lines=[{**physical, **allocate_capital(3, "100", 3)}])
        self.insert("ff_pool_dispatch_valuations", op, fingerprint(value), json.dumps(value))
        self.transit = dict(supply_id="14", wb_supply_id="14", status_id=6, business_date=DAY,
            packed_quantity="3", accepted_quantity="0", flow_quantity="3", cost_covered_quantity="3",
            formula="max(packed-accepted,0)", cost_freshness="current", source_revision=fingerprint("source"),
            downstream_cost_layer_fingerprint="a"*64, wb_paid_acceptance_addon_rub="0",
            ff_wac_at_ledger_debit_rub="33.33333333333333333333333333", downstream_pre_acceptance_addon_rub="1",
            pre_acceptance_unit_cost_rub="34.33333333333333333333333333", flow_capital_rub="103")
        for day in (DAY, NEXT):
            at = day+"T09:00:00Z"
            self.insert("warehouse_functional_versions", day, "good", at, at, day, "{}")
            record = dict(snapshot_date=day, snapshot_id="s"+day, fetched_at=at,
                          missing_cost_reason="initial_wb_fbo_source_unresolved")
            record[PROOF] = self.lots[0] if single else {"lots": self.lots}
            self.insert("warehouse_functional_balances", day, "wb", 21, "4", None, "0", "0", "wb_cost_unavailable",
                        json.dumps({"source_records": [record]}))
            self.insert("warehouse_functional_balances", day, "ff_to_wb", 21, "3",
                        self.transit["pre_acceptance_unit_cost_rub"], "103", "3", "supply_specific_downstream_cost",
                        json.dumps({"source_records": [self.transit]}))
        self.insert("wb_fbs_stock_snapshot_runs", "n", "next", 2, 1, NEXT+"T09:00:00Z", "success", 1, "d", 1, 1)
        self.insert("wb_fbs_stock_snapshot_rows", "n", 1, 21, 0)

    def offers(self, day=DAY):
        at = day+"T09:00:00Z"
        source = dict(version_id=day, source_snapshot_id="s"+day, fetched_at=at, published_at=at)
        return reports._by_supply(self.conn, day, source, 21, dict(reason="wb_cost_coverage_incomplete", quantity=4))

    def set_transit(self, *rows, day=DAY):
        self.conn.execute(f"UPDATE {P}warehouse_functional_balances SET provenance_json=? "
                          "WHERE warehouse_key='ff_to_wb' AND version_id=?", (json.dumps({"source_records": rows}), day))

    def test_zero_transit_only_explains_the_extra_debit(self):
        self.closed_and_transit()
        self.assertIsNone(evidence.initial_dispatches(self.conn, 21, self.lots, STAMP))
        self.assertIsNone(self.gap())
        offers = self.offers()
        self.assertEqual({sid: (r["unit_cost_rub"], r["accepted_quantity"]) for sid, r in offers.items()},
                         {"12": ("103", 5), "13": ("101", 6)})
        rows = [sale(), sale(13, rrd=2)]
        movements = [{"sid": str(r["giId"]), "nm": "21", "units": 1, "return": False,
                      "key": sales.movement_key(r)} for r in rows]

        def bind(items):
            return reports.bind_sales({DAY: {"21": offers}}, {DAY: dict(sales=items, source="batch")})

        snapshot = ApprovedEstimateCostSnapshot(Exact(), {}, bind(movements))
        for weekly in (False, True):
            result = Finance().calc(rows, snapshot, weekly)
            self.assertEqual((result["estimated_units"], result["cogs_rub"]), (2, "204.0000"))
        self.assertEqual(snapshot.resolve(nm_id="21", operation_date=date.fromisoformat(DAY))["status"], "missing")
        self.assertFalse(bind(movements * 2))
        for sid in ("14", "99"):
            self.assertFalse(bind([*movements, dict(movements[0], sid=sid, key="foreign")]))
        self.assertFalse(bind([dict(movements[0], units=6)]))

    def test_single_closed_lot_still_in_transit_next_day(self):
        self.closed_and_transit(single=True)
        self.assertEqual(set(self.offers(NEXT)), {"12"})
        self.set_transit(dict(self.transit, status_id=4, accepted_quantity="1", source_revision=fingerprint("later")),
                         day=NEXT)
        self.assertFalse(self.offers(NEXT))
        self.assertEqual(set(self.offers()), {"12"})  # A later update cannot rewrite the dated evidence.

    def test_closed_sale_requires_the_same_book_and_day(self):
        self.closed_and_transit(single=True)
        seed_daily_sale(self.conn)
        exact = Exact()
        parts = [dict(component=name, quantity="0", status="resolved") for name in ("FF_FBO", "FF_FBS", "WB")]
        reason = "wb_cost_coverage_incomplete"
        exact._days = {DAY: dict(status="closed", quality="incomplete", rows={"21": dict(reason=reason, components=parts)},
                                source=dict(wb_version_id=DAY, wb_source_digest="pinned"))}
        wb = dict(authority_complete=True, source_digest="pinned", rows=[dict(nm_id=21, reason=reason, quantity=4)],
                  source=dict(version_id=DAY, source_snapshot_id="s"+DAY, fetched_at=STAMP, published_at=STAMP))
        with (TemporaryDirectory() as tmp, patch.object(reports, "capture_wb_component", return_value=wb),
              patch.object(reports, "load_effects", return_value=[]) as effects):
            def read():
                return reports.dated_supplies(exact, self.conn, Path(tmp))

            before = self.conn.total_changes
            self.assertEqual(set(read()[DAY]["21"]), {"12"})
            self.assertEqual(self.conn.total_changes, before)
            self.set_transit(dict(self.transit, accepted_quantity="0_"))
            self.assertFalse(read())
            self.set_transit(dict(self.transit, ff_wac_at_ledger_debit_rub="1e9999999"))
            self.assertFalse(read())
            self.set_transit(self.transit)
            self.assertEqual(set(read()[DAY]["21"]), {"12"})
            self.assertEqual(self.conn.total_changes, before + 3)
            before = self.conn.total_changes
            parts[1]["quantity"] = "1"
            self.assertFalse(read())
            parts[1]["quantity"] = "0"
            wb["source_digest"] = "changed"
            self.assertFalse(read())
            wb["source_digest"] = "pinned"
            effects.return_value = [dict(nm_id=21, posted_at=STAMP, effect_id="other")]
            self.assertFalse(read())
            effects.return_value = []
            exact.invalid_from_date = DAY
            self.assertFalse(read())
            self.assertEqual(self.conn.total_changes, before)

    def test_malformed_zero_or_extreme_transit_number_cannot_supply_a_price(self):
        self.closed_and_transit()
        for key, value in (("accepted_quantity", "0_"), ("accepted_quantity", "٠"), ("accepted_quantity", False),
                           ("accepted_quantity", "0e9999999"), ("accepted_quantity", "1e-9999999"),
                           ("packed_quantity", "_3"), ("flow_quantity", "3_"), ("cost_covered_quantity", "3" * 500),
                           ("ff_wac_at_ledger_debit_rub", "1e9999999"), ("downstream_pre_acceptance_addon_rub", "1_"),
                           ("pre_acceptance_unit_cost_rub", "NaN"), ("flow_capital_rub", "10_3"),
                           ("wb_paid_acceptance_addon_rub", "0." + "0"*200)):
            with self.subTest(key=key, value=value):
                self.set_transit({**self.transit, key: value})
                self.assertFalse(self.offers())
        self.set_transit(dict(self.transit, accepted_quantity="0.0", flow_quantity="3.0"))
        self.assertEqual(set(self.offers()), {"12", "13"})

    def test_zero_transit_agrees_with_physical_movement_and_every_barcode(self):
        self.closed_and_transit()
        first = dict(nm_id=21, barcode="123", quantity=1, accepted_quantity="0")
        second = dict(first, barcode="456", quantity=2)
        self.set_transit(dict(self.transit, barcode_rows=[first, second]))
        self.assertEqual(set(self.offers()), {"12", "13"})
        for conflict in (dict(reservation_only=True), dict(physical_movement=False),
                         dict(reservation_quantity="3"), dict(reservation_status="waiting_for_goods"),
                         dict(unconfirmed_quantity=True), dict(blockers=["price"]), dict(non_stock_audit=True),
                         dict(cost_blockers=["ff_base_cost_unavailable"]), dict(synthetic_zero_cost=True),
                         dict(barcode_rows=[]), dict(barcode_rows=[dict(first, quantity=3, accepted_quantity=2)]),
                         dict(barcode_rows=[first, dict(second, accepted_quantity=None)]),
                         dict(barcode_rows=[first, dict(second, nm_id=22)]),
                         dict(barcode_rows=[first, dict(second, quantity=1)]),
                         dict(barcode_rows=[first, dict(second, barcode="123")])):
            with self.subTest(conflict=conflict):
                self.set_transit({**self.transit, **conflict})
                self.assertFalse(self.offers())

    def test_unconfirmed_transit_cannot_extend_sales(self):
        self.closed_and_transit()
        for key, value in (("supply_id", "12"), ("wb_supply_id", "99"), ("status_id", 4),
                           ("accepted_quantity", 1), ("accepted_quantity", None), ("business_date", NEXT),
                           ("source_revision", ""), ("downstream_cost_layer_fingerprint", ""),
                           ("cost_freshness", "preliminary"), ("packed_quantity", "2"), ("flow_quantity", "2"),
                           ("cost_covered_quantity", "2"), ("wb_paid_acceptance_addon_rub", "2"),
                           ("flow_capital_rub", "104"), ("ff_wac_at_ledger_debit_rub", "33.34"),
                           ("dispatch_operation_id", "op12"), ("missing_cost_components", ["freight"])):
            with self.subTest(key=key, value=value):
                self.set_transit({**self.transit, key: value})
                self.assertFalse(self.offers())
        self.set_transit({k: v for k, v in self.transit.items() if k != "accepted_quantity"})
        self.assertFalse(self.offers())
        self.set_transit(self.transit, self.transit)
        self.assertFalse(self.offers())
        # A fully consistent transit amount at the physical pool WAC is still
        # wrong if the frozen accounting debit used a different price.
        self.set_transit(dict(self.transit, ff_wac_at_ledger_debit_rub="40",
                              pre_acceptance_unit_cost_rub="41", flow_capital_rub="123"))
        self.conn.execute(f"UPDATE {P}warehouse_functional_balances SET wac_rub='41', capital_rub='123' "
                          "WHERE warehouse_key='ff_to_wb'")
        self.assertFalse(self.offers())

    def test_closed_sale_rejects_other_movements_and_late_confirmation(self):
        self.closed_and_transit()
        late = DAY+"T08:30:00Z"
        for mutation in (
            f"UPDATE {P}warehouse_functional_events SET created_at='{late}'",
            f"UPDATE {P}warehouse_functional_versions SET published_at='{late}' WHERE version_id='accepted'",
            f"UPDATE {P}warehouse_functional_versions SET business_effective_date='{NEXT}' WHERE version_id='{DAY}'",
            f"""UPDATE {P}warehouse_functional_versions SET source_watermarks_json='{{"wb_receipt_valuation_v1":{{"21":{{}}}}}}'""",
            f"UPDATE {P}warehouse_functional_balances SET capital_rub='104' WHERE warehouse_key='ff_to_wb'",
            f"""UPDATE {P}warehouse_functional_balances SET provenance_json=json_set(provenance_json,
                '$.source_records[0].{PROOF}.lots[1].status_id',4) WHERE warehouse_key='wb'""",
            f"UPDATE {P}warehouse_functional_events SET quantity=1 WHERE source_id='13:21'",
            f"UPDATE {P}ff_stock_operations SET source_type='other' WHERE source_object_id='14'",
            f"UPDATE {P}ff_stock_operations SET source_object_label='other' WHERE source_object_id='14'",
            f"UPDATE {P}ff_stock_operations SET created_at='{late}' WHERE source_object_id='12'",
            f"UPDATE {P}warehouse_business_operations SET source_revision='other'",
            f"UPDATE {P}ff_pool_movement_lines SET quantity_delta=-2",
            f"UPDATE {P}wb_fbs_stock_snapshot_rows SET amount=1",
            f"INSERT INTO {P}ff_stock_operation_lines VALUES('op13',21,-1,2)",
            f"INSERT INTO {P}warehouse_functional_events VALUES('accepted',21,'wb_final_acceptance','extra',"
            f"'14:21','{DAY}T07:00:00Z','{DAY}',1,1,'{{}}')",
        ):
            with self.subTest(mutation=mutation):
                self.conn.execute("SAVEPOINT invalid")
                self.conn.execute(mutation)
                self.assertFalse(self.offers())
                self.conn.execute("ROLLBACK TO invalid")
                self.conn.execute("RELEASE invalid")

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


def seed_daily_sale(db):
    db.executescript("""
        CREATE TABLE wb_finance_daily_pointers(batch_id,seller_id,report_day,content_hash,row_count);
        CREATE TABLE wb_finance_daily_batches(batch_id,seller_id,report_day,content_hash,row_count,terminal_status);
        CREATE TABLE wb_finance_daily_raw_rows(batch_id,seller_id,report_day,report_id,rrd_id,raw_json);
    """)
    db.execute("INSERT INTO wb_finance_daily_pointers VALUES(1,2,?,'hash',1)", (DAY,))
    db.execute("INSERT INTO wb_finance_daily_batches VALUES(1,2,?,'hash',1,204)", (DAY,))
    db.execute("INSERT INTO wb_finance_daily_raw_rows VALUES(1,2,?,100,1,?)", (DAY, json.dumps(sale())))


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
                    seed_daily_sale(db)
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
