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


class Breakdown(unittest.TestCase):
    def project(self, data):
        saved = accounting.ActiveInventorySnapshot.__new__(accounting.ActiveInventorySnapshot)
        object.__setattr__(saved, "_json", canonical(data))
        members = [SimpleNamespace(group=nm, nm_id=int(nm)) for nm in data["rows"]]
        rows = [row(k, nm=None) for k in ff.TOTAL_KEYS]
        for member in members:
            rows.extend(row(k, nm=member.nm_id) for k in ff.SKU_KEYS)
            scope = "GROUP:" + member.group
            rows.extend(replace(row(k, nm=None), row_id=scope + "|" + k, scope_key=scope,
                                group=member.group, scope_kind="GROUP") for k in ff.TOTAL_KEYS)
        # Current and special dates materialize snapshot cells before the overlay.
        previous = {r.row_id: r.values_by_date["2026-09-06"] for r in rows}
        rows = saved.apply_rows(rows, business_date=DAY)
        rows, proofs = ff.apply_capital(rows, bases={DAY: ff.Basis(data, {"state": "preliminary"})},
                                        group_members={DAY: members})
        cells = {r.row_id: r for r in rows}
        def numbers(scope):
            keys = ff.SKU_KEYS if scope.startswith("SKU:") else ff.TOTAL_KEYS
            return [cells[scope + "|" + k].values_by_date[DAY] for k in keys]
        for r in rows:
            self.assertEqual(r.values_by_date["2026-09-06"], previous.get(r.row_id, ""))
        warehouse = saved.warehouse_detail()["warehouse"]
        overview = ff.warehouse_overview({"warehouses": [{"warehouse_key": "ff"}]}, saved)
        self.assertEqual([warehouse["total_quantity"], warehouse["total_capital_rub"]],
                         [overview["warehouses"][0][k] for k in ("quantity", "capital_rub")])
        self.assertEqual([float(warehouse[k]) if warehouse[k] is not None else ""
                          for k in ("total_quantity", "total_capital_rub", "average_unit_cost_rub")],
                         numbers("TOTAL")[:3])
        return numbers, proofs[DAY], cells

    def test_missing_pool_location_or_stage_never_supplies_quantity(self):
        for path in (("nm_id",), ("fbs",), ("fbo",), ("locations",), ("stages",), ("stages", "FF"),
                     ("fbs", "quantity"), ("fbo", "quantity"), ("stages", "FF", "quantity"),
                     ("locations", 0, "quantity"), ("locations", 1, "quantity"),
                     ("locations", 0, "pool"), ("locations", 1, "facility_id"),
                     ("locations", 0), ("locations", 1)):
            for remove in (False, True):
                with self.subTest(path=path, remove=remove):
                    data = snapshot().payload()
                    target = data["rows"]["1"]
                    for part in path[:-1]:
                        target = target[part]
                    if remove:
                        del target[path[-1]]
                    else:
                        target[path[-1]] = None
                    numbers, proof, cells = self.project(data)
                    self.assertEqual((proof["state"], proof["reason"]), ("missing", ff.MISSING_BREAKDOWN))
                    for scope in ("SKU:1", "GROUP:1", "TOTAL"):
                        self.assertEqual(numbers(scope), [""] * 6)
                    cell = cells["SKU:1|" + ff.SKU_KEYS[0]].presentation_by_date[DAY]
                    self.assertEqual((cell["reason_code"], cell["quality_state"]), (ff.MISSING_BREAKDOWN, "missing"))

    def test_quantity_survives_missing_price_at_each_level(self):
        for path in (("fbs",), ("fbo",), ("locations", 0), ("locations", 1), ("stages", "FF")):
            for field in ("capital_rub", "wac_rub"):
                with self.subTest(path=path, field=field):
                    data = snapshot().payload()
                    target = data["rows"]["1"]
                    for part in path:
                        target = target[part]
                    del target[field]
                    numbers, proof, cells = self.project(data)
                    self.assertEqual(proof["state"], "partial")
                    self.assertIn("incomplete_valuation", proof["reasons"])
                    for scope in ("SKU:1", "GROUP:1", "TOTAL"):
                        self.assertEqual(numbers(scope), [1500, "", "", 2040, "", ""])
                    cell = cells["TOTAL|" + ff.TOTAL_KEYS[1]].presentation_by_date[DAY]
                    self.assertEqual(cell["reason_code"], "incomplete_valuation")

    def test_one_incomplete_sku_does_not_hide_other_skus_or_groups(self):
        data = snapshot().payload()
        other = deepcopy(data["rows"]["1"])
        other["nm_id"] = 2
        for loc in other["locations"]:
            loc["nm_id"] = 2
        data["rows"]["2"] = other
        data["quantity_snapshot"]["rows"].append(dict(data["quantity_snapshot"]["rows"][0], nm_id=2))
        del data["rows"]["1"]["fbo"]
        numbers, proof, cells = self.project(data)
        self.assertEqual((proof["state"], proof["reason"]), ("partial", ff.MISSING_BREAKDOWN))
        for scope in ("SKU:1", "GROUP:1", "TOTAL"):
            self.assertEqual(numbers(scope), [""] * 6)
        for scope in ("SKU:2", "GROUP:2"):
            self.assertEqual(numbers(scope)[:2], [1500, 250000])
        self.assertEqual(cells["SKU:1|own_capital_WB_qty"].values_by_date[DAY], 500)

    def test_conflicting_present_operands_are_rejected(self):
        for path, value, error in (
                (("fbs", "quantity"), "50", "pool_sum"),
                (("fbo", "capital_rub"), "1", "pool_sum"),
                (("locations", 0, "quantity"), "1", "location_quantity"),
                (("locations", 1, "wac_rub"), "999999", "location_price"),
                (("locations", 1, "pool"), "OTHER", "unknown_pool"),
                (("locations", 1, "nm_id"), 2, "location_identity"),
                (("stages", "FF", "quantity"), "1", "stage_mismatch"),
                (("stages", "FF", "capital_rub"), "1", "stage_mismatch")):
            with self.subTest(path=path):
                data = snapshot().payload()
                target = data["rows"]["1"]
                for part in path[:-1]:
                    target = target[part]
                target[path[-1]] = value
                with self.assertRaisesRegex(ValueError, error):
                    self.project(data)

    def test_whole_foreign_card_with_matching_quantity_is_rejected(self):
        data = snapshot().payload()
        item = data["rows"]["1"]
        item["nm_id"] = 999
        for loc in item["locations"]:
            loc["nm_id"] = 999
        saved = accounting.ActiveInventorySnapshot.__new__(accounting.ActiveInventorySnapshot)
        object.__setattr__(saved, "_json", canonical(data))
        for read in (lambda: ff.presented_fulfillments(data), saved.warehouse_detail,
                     saved.metrics, lambda: saved.metrics(1)):
            with self.assertRaisesRegex(ValueError, "fulfillment_sku_identity_mismatch"):
                read()

    def test_missing_location_field_cannot_hide_another_contradiction(self):
        for reverse in (False, True):
            for field in ("quantity", "pool", "nm_id", "facility_id"):
                data = snapshot().payload()
                locations = data["rows"]["1"]["locations"]
                del locations[0][field]
                locations[1]["nm_id"] = 999
                if reverse:
                    locations.reverse()
                with self.subTest(field=field, reverse=reverse), self.assertRaisesRegex(ValueError, "location_identity"):
                    self.project(data)

    def test_quantity_only_book_still_supplies_cards_and_never_a_partial_total(self):
        from apps.sheet_vitrina_v1_inventory_quantity_smoke import book_fixture, DAYS as dates
        from packages.application.fbs_inventory_presentation import FBS_TOTAL, COST
        data = book_fixture([1, 2])["presentations"][dates[0]]
        for missing in (False, True):
            if missing:
                # Even removal of a zero loses proof of the full roster.
                self.assertEqual(data["quantity_snapshot"]["rows"].pop()["quantity"], 0)
            saved = accounting.ActiveInventorySnapshot.__new__(accounting.ActiveInventorySnapshot)
            object.__setattr__(saved, "_json", canonical(data))
            planning = {r["metric_key"]: r["value"] for r in saved.planning_payload()["metrics"]}
            self.assertEqual(planning["wb_total"], 8)
            self.assertEqual(planning["fbs_facility:moscow"], 3)
            self.assertEqual(planning["fbs_facility:orenburg"], None if missing else 2)
            self.assertEqual(planning["fbs_total"], None if missing else 5)
            self.assertEqual(planning["total"], None if missing else 13)
            self.assertEqual(saved.metrics(1)[FBS_TOTAL], "5")
            self.assertEqual(saved.metrics(2)[FBS_TOTAL], None if missing else "0")
            self.assertEqual(saved.metrics()["total_" + FBS_TOTAL], None if missing else "5")
            self.assertIsNone(saved.metrics(1)[ff.SKU_KEYS[0]])
            detail = saved.warehouse_detail()["warehouse"]
            self.assertEqual(detail["snapshot_inventory"]["fbs_quantity"], None if missing else "5")
            self.assertIsNone(detail["total_quantity"])
            untouched = replace(row(COST), values_by_date={dates[0]: 777})
            self.assertEqual(saved.apply_rows([untouched], business_date=dates[0])[0], untouched)

    def test_special_receipt_cannot_erase_or_acknowledge_missing_breakdown(self):
        case = native.HistoricalHistory()
        self.addCleanup(case.doCleanups)
        case.setUp()
        day = "2026-09-08"
        compute = ff.presented_fulfillments
        def missing_one(data):
            damaged = deepcopy(data)
            if data["date"] == day:
                del damaged["rows"]["1"]["fbs"]
            return compute(damaged)
        with patch.object(ff, "presented_fulfillments", missing_one):
            adapter = case.compile()
        info = case.store.read(date_from=day, date_to=day, scope="summary")["fulfillment_by_date"][day]
        self.assertEqual((info["state"], info["reason"]), ("partial", ff.MISSING_BREAKDOWN))
        with self.assertRaisesRegex(ValueError, "historical_history_capital_unproven"):
            case.receipt.validate_native_readonly(adapter=adapter, store=case.store, now=native.NOW)
        def publish(epoch):
            adapter = native.LiveNativeAdapter(db_path=case.db, runtime_dir=case.runtime.runtime_dir,
                cache_dir=case.root / "proofs", now=native.NOW, date_from=day, date_to="2026-09-10",
                formula_epoch=epoch, historical_receipt=case.receipt)
            result = native.update_live_history(adapter=adapter, runtime=case.runtime, store=case.store,
                max_recomputes=10, rolling14=True, group_blocks=True)
            self.assertEqual(result["status"], "published")
            return adapter
        good = publish("full")
        case.receipt.validate_native_readonly(adapter=good, store=case.store, now=native.NOW)
        with patch.object(ff, "presented_fulfillments", missing_one):
            adapter = publish("lost")
        self.assertEqual(native.cell(case.store, day, "SKU:1|own_capital_FF_capital_rub")[0], 350000)
        info = case.store.read(date_from=day, date_to=day, scope="summary")["fulfillment_by_date"][day]
        self.assertEqual((info["state"], info["reason"]), ("retained", ff.MISSING_BREAKDOWN))
        with self.assertRaisesRegex(ValueError, "historical_history_capital_unproven"):
            case.receipt.validate_native_readonly(adapter=adapter, store=case.store, now=native.NOW)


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

    def test_incomplete_roster_or_valuation_cannot_drop_saved_totals(self):
        day = DAYS[0]
        unit = self.units[day]
        unit["cells"][self.key][:2] = [1500, "1500"]
        basis = {k: v for k, v in unit["fulfillment"].items() if k != "values_digest"}
        basis["finalization"] = "closed"
        unit["fulfillment"] = ff.seal(basis, values(unit["cells"]))
        self.update()
        old = self.store.edition()
        data = snapshot().payload()
        members = [SimpleNamespace(nm_id=int(nm), group="all") for nm in data["rows"]]
        rows = [row(k, nm=x.nm_id) for x in members for k in ff.SKU_KEYS]
        rows.extend(row(k, nm=None) for k in ff.TOTAL_KEYS)
        rows.extend(replace(row(k, nm=None), row_id="GROUP:all|" + k, scope_key="GROUP:all",
                            group="all", scope_kind="GROUP") for k in ff.TOTAL_KEYS)
        for group in (members + [SimpleNamespace(nm_id=999, group="all")], members[:-1]):
            _, evidence = ff.apply_capital(rows, bases={DAY: ff.Basis(data, {"state": "preliminary"})},
                                           group_members={DAY: group})
            self.assertEqual(evidence[DAY]["reason"], "incomplete_roster")
            self.assertEqual(evidence[DAY]["expected"][self.key], "")
        for reason in ("incomplete_roster", "incomplete_product_capital", "incomplete_valuation"):
            for special in (False, True):
                with self.subTest(reason=reason, special=special):
                    partial = deepcopy(unit)
                    partial["cells"][self.key][:2] = ["", ""]
                    partial["fulfillment"] = ff.seal(dict(basis, special=special, reason=reason,
                        reasons=[reason]), values(partial["cells"]))
                    saved = protect_past(self.store, old, partial, business_day=DAYS[-1], deadline=None,
                                         historical_receipt=SimpleNamespace(dates=[day]) if special else None)
                    verify(saved)
                    self.assertEqual(saved["cells"], unit["cells"])
                    self.assertEqual(saved["fulfillment"]["state"], "retained")
                    self.assertEqual(saved["fulfillment"]["reason"], reason)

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
        day = DAYS[0]
        page = self.store.read(date_from=day, date_to=day, scope="total", row_ids=[self.key])
        self.assertEqual(page["fulfillment_by_date"][day], dict(date=day, state="retained",
            reason="legacy_requires_review", retained_object=old["days"][day]))
        self.assertNotIn("fulfillment", self.store._read_day_metadata(old["days"][day]))
        unbound = deepcopy(self.units[day])
        unbound["cells"][self.key][:2] = [999, "999"]
        saved = protect_past(self.store, old, unbound, business_day=DAYS[-1], deadline=None)
        verify(saved)
        self.assertEqual(saved["cells"], self.units[day]["cells"])
        self.assertEqual(saved["fulfillment"]["reason"], "legacy_requires_review")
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
