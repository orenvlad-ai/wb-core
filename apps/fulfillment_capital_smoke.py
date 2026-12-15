"""Disposable native Ready, inventory publication, rolling retention and readback."""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import fbs_accounting_historical_history_smoke as native
from apps.fbs_inventory_presentation_smoke import DAY, row, snapshot
from apps.web_vitrina_history_store_smoke import setup_units, vector_for, ROW, DAYS
from packages.application import fbs_accounting_runtime as accounting
from packages.application import fulfillment_capital as ff
from packages.application import ready_publication as ready
from packages.application.fbs_snapshot_cost import canonical, fingerprint
from packages.application.fulfillment_history import protect_past, verify, values
from packages.application.owned_history_worker_capability import HistoryDelegationError
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
from packages.application.web_vitrina_history_store import HistoryStore


class Capital(unittest.TestCase):
    def test_ordinary_ready_does_not_revert_to_physical_after_close(self):
        case = native.HistoricalHistory()
        self.addCleanup(case.doCleanups)
        case.setUp()
        root, conn = case.runtime.runtime_dir, case.keeper
        day = "2026-09-08"
        book, version = accounting.load(root)
        # Same immutable presentations and captures carried by a later ordinary
        # book. Only the reader of this temporary Ready sees that book.
        book.pop("historical_revision")
        current = accounting._save_book(root, book, expected=version, operation_id="ordinary-fixture")
        with conn:
            record = conn.execute(f"SELECT * FROM {ready.TABLE}").fetchone()
            plan = json.loads(record["plan_json"])
            for binding in plan["metadata"]["fbs_accounting_bindings"].values():
                binding["book_version"] = current
            conn.execute(f"UPDATE {ready.TABLE} SET plan_json=? WHERE as_of_date=?",
                         (canonical(plan), record["as_of_date"]))
        physical = conn.execute("SELECT metrics_json FROM sheet_vitrina_v1_warehouse_business_projection_current_rows "
                                "WHERE as_of_date=? AND nm_id=1", (day,)).fetchone()[0]
        self.assertEqual(json.loads(physical)["own_capital_FF_capital_rub"], 500000)
        case.compile()
        result = case.store.read(date_from=day, date_to="2026-09-10", scope="sku",
            row_ids=["SKU:1|" + key for key in ff.SKU_KEYS])
        by_id = {r["row_id"]: r["cells"] for r in result["rows"]}
        for closed in (day, "2026-09-09"):
            evidence = result["fulfillment_by_date"][closed]
            self.assertFalse(evidence["special"])
            self.assertEqual(evidence["book_version"], current)
            self.assertEqual(evidence["presentation_digest"], fingerprint(book["presentations"][closed]))
            self.assertEqual([by_id["SKU:1|" + key][closed][0] for key in ff.SKU_KEYS[:3]],
                             [2000, 350000, 175])
        # Changed binding cannot certify the old preliminary capture.
        self.assertEqual(result["fulfillment_by_date"]["2026-09-10"]["state"], "missing")
        self.assertEqual(by_id["SKU:1|" + ff.SKU_KEYS[0]]["2026-09-10"][0], "")
        self.assertEqual(native.cell(case.store, day, "TOTAL|total_own_capital_FF_qty")[0], 2000)
        self.assertEqual(native.cell(case.store, day, "SKU:2|own_capital_FF_qty")[0], 0)
        self.assertEqual(native.cell(case.store, day, "SKU:2|own_capital_FF_unit_cost_rub")[0], "")
        original = case.store._current()
        case.compile()
        self.assertEqual(case.store._current(), original)

    def test_both_http_handlers_keep_unavailable_and_other_stages(self):
        entry = object.__new__(RegistryUploadHttpEntrypoint)
        data = snapshot()
        old = {"warehouse_key": "ff", "quantity": "9000", "capital_rub": "90000"}
        others = [dict(warehouse_key=str(i), quantity="1", capital_rub="10") for i in range(5)]
        overview = dict(status="ready", warehouses=[old, *others], total={})
        entry.warehouse_functional_block = SimpleNamespace(overview=lambda: overview,
            compact_warehouse_detail=lambda key, fbs_inventory_snapshot: fbs_inventory_snapshot.warehouse_detail())
        entry.web_vitrina_block = SimpleNamespace(fbs_inventory_snapshot=None)
        self.assertIs(entry.handle_warehouses_overview_request(), overview)
        book = {"presentations": {DAY: data.payload()}, "effective_date": DAY}
        stale = accounting.inventory_from_book(book, now=native.NOW)
        for candidate, amount in [(data, "1500"), (stale, None)]:
            entry.web_vitrina_block.fbs_inventory_snapshot = candidate
            actual = entry.handle_warehouses_overview_request()
            detail = entry.handle_warehouse_detail_request("ff")["warehouse"]
            first = actual["warehouses"][0]
            self.assertEqual(first["quantity"], amount)
            self.assertEqual(first["quantity"], detail["total_quantity"])
            self.assertEqual(first["capital_rub"], detail["total_capital_rub"])
            self.assertEqual(first["wac_rub"], detail["average_unit_cost_rub"])
            self.assertEqual(actual["warehouses"][1:], others)
            self.assertEqual(actual["total"]["quantity"], "1505" if amount else None)
        self.assertEqual(overview["warehouses"][0]["quantity"], "9000")

    def test_one_unpriced_pool_withholds_money_but_keeps_quantity(self):
        from apps.shared_sku_cost_smoke import fbs
        for fbs_cost, fbo_cost in (("0", "300"), ("100", "0")):
            candidate = snapshot(state=fbs(wac=fbs_cost, fbo_wac=fbo_cost))
            data = candidate.payload()
            self.assertIsNone(data["totals"]["stages"]["FF"]["capital_rub"])
            # An old immutable book can still contain the known-only subtotal.
            legacy = deepcopy(data)
            for owner in [legacy["rows"]["1"], legacy["totals"]]:
                owner["stages"]["FF"].update(capital_rub="150000", wac_rub="100")
            for payload in (data, legacy):
                saved = accounting.ActiveInventorySnapshot.__new__(accounting.ActiveInventorySnapshot)
                object.__setattr__(saved, "_json", canonical(payload))
                detail = saved.warehouse_detail()["warehouse"]
                overview = ff.warehouse_overview({"warehouses": [{"warehouse_key": "ff"}]}, saved)
                self.assertEqual(detail["total_quantity"], "1500")
                self.assertIsNone(detail["total_capital_rub"])
                self.assertIsNone(overview["warehouses"][0]["capital_rub"])
                rows = [row(k) for k in ff.SKU_KEYS] + [row(k, nm=None) for k in ff.TOTAL_KEYS]
                result, proof = ff.apply_capital(rows, bases={DAY: ff.Basis(payload, {})}, group_members={})
                for offset in (0, 6):
                    self.assertEqual([r.values_by_date[DAY] for r in result[offset:offset+3]], [1500, "", ""])
                self.assertIn("incomplete_valuation", proof[DAY]["reasons"])

    def test_hidden_property_missing_price_foreign_sku_and_cutover(self):
        data = snapshot().payload()
        rows = [row(k, nm=nm) for nm in (1, 2, 999) for k in ff.SKU_KEYS]
        rows += [row(k, nm=None) for k in ff.TOTAL_KEYS]
        rows += [replace(row(k, nm=None), row_id="GROUP:all|" + k, scope_key="GROUP:all",
                         group="all", scope_kind="GROUP") for k in ff.TOTAL_KEYS]
        members = [SimpleNamespace(group="all", nm_id=int(nm)) for nm in data["rows"]]
        for member in members:
            for q, c in ff.OTHER:
                rows += [row(q, 1, member.nm_id), row(c, "" if member.nm_id == 1 else 100, member.nm_id)]
        for basis in (ff.Basis(data, {"state": "preliminary"}), ff.Basis.missing(DAY, "invalid_snapshot")):
            output, proofs = ff.apply_capital(rows, bases={DAY: basis}, group_members={DAY: members})
            by_id = {r.row_id: r.values_by_date for r in output}
            self.assertEqual(by_id["SKU:999|own_capital_FF_qty"][DAY], "")
            self.assertTrue(all(cells["2026-09-06"] == 987 for cells in by_id.values()))
            for prefix in ("TOTAL|", "GROUP:all|"):
                self.assertEqual(by_id[prefix + ff.TOTAL_KEYS[0]][DAY], 1500 if basis.data else "")
                self.assertEqual(by_id[prefix + ff.TOTAL_KEYS[4]][DAY], "")
                self.assertEqual(by_id[prefix + ff.TOTAL_KEYS[5]][DAY], "")
            self.assertEqual(proofs[DAY]["state"], "partial" if basis.data else "missing")

    def test_dated_roster_is_required_for_store_and_group_totals(self):
        from packages.application.web_vitrina_group_blocks import published_group_membership
        from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item
        data = snapshot().payload()
        dated = {nm: "all" for nm in data["rows"]}
        dated["999"] = "all"
        config = [ConfigV2Item(int(nm), True, nm, "all", i) for i, nm in enumerate(dated, 1)]
        _, members = published_group_membership(groups=[{"group_key": "all"}], dates=[DAY], config=config,
            catalog_scopes={"mode": "unified", "group_membership_by_date": {DAY: dated}})
        rows = [row(k, nm=member.nm_id) for member in config for k in ff.SKU_KEYS]
        rows += [row(k, nm=None) for k in ff.TOTAL_KEYS]
        rows += [replace(row(k, nm=None), row_id="GROUP:all|" + k, scope_key="GROUP:all",
                         group="all", scope_kind="GROUP") for k in ff.TOTAL_KEYS]
        for member in config:
            for q, c in ff.OTHER:
                rows += [row(q, 1, member.nm_id), row(c, 10, member.nm_id)]
        basis = ff.Basis(data, {"state": "preliminary"})
        actual, evidence = ff.apply_capital(rows, bases={DAY: basis}, group_members=members)
        self.assertEqual(evidence[DAY]["reason"], "incomplete_roster")
        for result in actual:
            if result.scope_kind in ("TOTAL", "GROUP"):
                self.assertEqual(result.values_by_date[DAY], "")
                self.assertEqual(result.presentation_by_date[DAY]["completeness_state"], "partial")
        members[DAY] = [m for m in members[DAY] if m.nm_id != 999]
        for reason in ("origin_unknown", "omitted_requested_zero"):
            basis = ff.Basis(data, {"state": "partial", "reason": reason, "reasons": [reason]})
            actual, _ = ff.apply_capital(rows, bases={DAY: basis}, group_members=members)
            total = next(r for r in actual if r.row_id == "TOTAL|total_own_capital_FF_qty")
            self.assertEqual(total.values_by_date[DAY], 1500)
            self.assertEqual(total.presentation_by_date[DAY]["completeness_state"], "partial")

    def test_reused_dates_and_checkpoints_are_bound_to_historical_authority(self):
        from packages.application.web_vitrina_history_compiler import NativeDatedCompiler
        case = native.HistoricalHistory()
        self.addCleanup(case.doCleanups)
        case.setUp()
        first = "2026-09-08"
        def publish(epoch, receipt=None, limit=10):
            adapter = native.LiveNativeAdapter(db_path=case.db, runtime_dir=case.runtime.runtime_dir,
                cache_dir=case.root / "proofs", now=native.NOW, date_from=first, date_to="2026-09-10",
                formula_epoch=epoch, historical_receipt=receipt)
            result = native.update_live_history(adapter=adapter, runtime=case.runtime, store=case.store,
                max_recomputes=limit, rolling14=True, group_blocks=True)
            return result["status"], adapter
        compile_day = NativeDatedCompiler.compile
        def legacy(compiler, day):
            unit = compile_day(compiler, day)
            unit.pop("fulfillment", None)
            unit["cells"]["SKU:1|own_capital_FF_capital_rub"][:2] = [500000, "500000"]
            return unit
        with patch.object(NativeDatedCompiler, "compile", legacy):
            self.assertEqual(publish("legacy")[0], "published")
        initial = case.store._current()
        for receipt, state in [(None, "retained"), (case.receipt, "partial"), (None, "retained")]:
            self.assertEqual(publish("current", receipt, 1)[0], "pending")
            self.assertEqual(case.store._current(), initial)
            pending = json.loads((case.store.root / "PENDING.json").read_text())
            meta = case.store._read_day_metadata(pending["refs"][first])
            self.assertEqual(meta["fulfillment"]["state"], state)
        self.assertEqual(publish("current")[0], "published")
        self.assertEqual(native.cell(case.store, first, "SKU:1|own_capital_FF_capital_rub")[0], 500000)
        status, adapter = publish("current", case.receipt)
        self.assertEqual(status, "published")
        self.assertEqual(native.cell(case.store, first, "SKU:1|own_capital_FF_capital_rub")[0], 350000)
        case.receipt.validate_native_readonly(adapter=adapter, store=case.store, now=native.NOW)
        self.assertEqual(publish("current")[0], "published")
        self.assertEqual(native.cell(case.store, first, "SKU:1|own_capital_FF_capital_rub")[0], 350000)


class Readback(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = HistoryStore(Path(folder.name))
        self.catalog, self.units = setup_units()
        self.key = "TOTAL|" + ff.TOTAL_KEYS[0]
        self.catalog["rows"][self.key] = dict(self.catalog["rows"].pop(ROW), row_id=self.key)
        self.catalog["order"] = [self.key]
        for day, unit in self.units.items():
            unit["cells"][self.key] = unit["cells"].pop(ROW)
            unit["members"] = [self.key]
            unit["fulfillment"] = ff.seal(dict(method=ff.METHOD, date=day, state="partial", reason="origin_unknown",
                book_version="book", presentation_version="version", presentation_digest="presentation",
                generation="run", capture="capture", source=ff.SOURCE, ready_target={"as_of_date": day}),
                values(unit["cells"]))

    def update(self, **kw):
        vector = vector_for(self.units)
        return self.store.update(vector=vector, catalog=self.catalog, compile_day=self.units.get,
            revalidate=lambda: vector, business_date=DAYS[-1], **kw)

    def test_bad_compiled_value_and_tampered_file_never_switch_pointer(self):
        unit = deepcopy(self.units[DAYS[0]])
        unit["cells"][self.key][0] = 340
        with self.assertRaisesRegex(ValueError, "value_mismatch"):
            verify(unit)
        unit = deepcopy(self.units[DAYS[0]])
        unit["fulfillment"]["book_version"] = "another-day"
        with self.assertRaisesRegex(ValueError, "value_mismatch"):
            verify(unit)
        original = self.store._write_day
        def corrupt(unit):
            ref = original(unit)
            self.corrupt(ref)
            return ref
        with patch.object(self.store, "_write_day", side_effect=corrupt), self.assertRaises(HistoryDelegationError):
            self.update()
        self.assertIsNone(self.store._current())

    def corrupt(self, ref):
        with closing(sqlite3.connect(self.store.root / "objects" / (ref + ".sqlite3"))) as conn, conn:
            conn.execute("DELETE FROM cells WHERE row_id=?", (self.key,))

    def test_missing_book_and_binding_cannot_unprotect_an_existing_date(self):
        self.update()
        day = DAYS[0]
        candidate = deepcopy(self.units[day])
        del candidate["fulfillment"]
        candidate["cells"][self.key][:2] = [999, "999"]
        unit = protect_past(self.store, self.store.edition(), candidate, business_day=DAYS[-1], deadline=None)
        verify(unit)
        self.assertEqual(unit["fulfillment"]["state"], "retained")
        self.assertEqual(unit["cells"], self.units[day]["cells"])

    def test_pending_file_rechecked_before_resume(self):
        self.assertEqual(self.update(max_recomputes=1)["status"], "pending")
        ref = json.loads((self.store.root / "PENDING.json").read_text())["refs"][DAYS[0]]
        self.corrupt(ref)
        with self.assertRaises(HistoryDelegationError):
            self.update()
        self.assertIsNone(self.store._current())

    def test_formula_migration_does_not_authorize_past_or_erase_members(self):
        revised = deepcopy(self.units)
        for unit in self.units.values():
            del unit["fulfillment"]
        self.update()
        old = self.store.edition()
        for day, unit in revised.items():
            unit["cells"][self.key][:2] = [999, "999"]
            unit["fulfillment"].pop("values_digest")
            unit["fulfillment"] = ff.seal(dict(unit["fulfillment"], special=True), values(unit["cells"]))
            protected = protect_past(self.store, old, deepcopy(unit), business_day=DAYS[-1], deadline=None)
            verify(protected)
            if day < DAYS[-1]:
                self.assertEqual(protected["cells"], self.units[day]["cells"])
                self.assertEqual(protected["fulfillment"]["reason"], "legacy_requires_review")
                unit["cells"].pop(self.key)
                with self.assertRaisesRegex(ValueError, "retained_scope_changed"):
                    protect_past(self.store, old, unit, business_day=DAYS[-1], deadline=None)
            else:
                self.assertEqual(protected, unit)


if __name__ == "__main__":
    unittest.main()
