"""Offline cycle → READY → GROUP/SKU history, unchanged-batch repair and pin."""
from contextlib import closing
from copy import deepcopy
from datetime import date, timedelta
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import sheet_vitrina_v1_cycle_wiring_smoke as wiring
from apps.vitrina_daily_sales_smoke import add_cost, example, sale, settlements
from packages.application import vitrina_daily_sales as sales, vitrina_daily_sales_history as history
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
from packages.application.supplier_shipments import SupplierShipmentsBlock
from packages.application.warehouse_functional import ensure_warehouse_functional_schema
from packages.application.wb_finance_daily import WbFinanceDailyBlock
from packages.application.web_vitrina_history_http_read import read_history_page
from packages.application.web_vitrina_history_read_cache import HttpHistoryReadCache
from packages.application.web_vitrina_history_store import HistoryStore, _atomic
from packages.application.web_vitrina_history_live_adapter import accepted_ready_dependency

DAY = date(2026, 4, 19)
STAMP = DAY.isoformat()
# The existing cycle fixture predates the warehouse cutover. Its actual
# canonical source date for these sales is July 1, not the fixture clock.
SOURCE = "2026-07-01"


class ReceiptTests(unittest.TestCase):
    def test_monolith_without_book_and_writer_ownership(self):
        from packages.application.storage_registry import MONOLITH_FILENAME, generation_pin
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / MONOLITH_FILENAME
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("CREATE TABLE original(value)")
            (root / ".warehouse-functional-sync.lock").touch()
            store = HistoryStore(root / "history")
            (store.root / "daily-sales").mkdir(parents=True)

            def confirm(fd):
                results = {STAMP: {"ref": "a" * 64}}
                approval = history._Approval(store, root, sales.source_stamp(root), results, {STAMP})
                approval.bind()
                approval.confirm(fd)
                return history._confirmed(store, STAMP, results[STAMP])

            with store._writer() as writer:
                self.assertFalse(confirm(writer))  # Neither generation nor maintenance protection.
                (root / ".business-data-procedure-admission.lock").touch(mode=0o600)
                barrier = root / ".business-data-write-barrier.json"
                state = {"schema_version": "business_data_write_barrier_v1", "window_kind": "final_cutover"}
                _atomic(barrier, dict(state, phase="held"))
                self.assertFalse(confirm(writer))
                _atomic(barrier, dict(state, phase="released"))
                self.assertTrue(confirm(writer))
                with (store.root / "writer.lock").open("rb") as unrelated:
                    self.assertFalse(confirm(unrelated.fileno()))
                with closing(sqlite3.connect(db)) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    self.assertFalse(confirm(writer))  # Rollback journal writer.
                with generation_pin(root, exclusive=True):
                    self.assertFalse(confirm(writer))
                self.assertTrue(confirm(writer))
            with (store.root / "writer.lock").open("rb") as unlocked:
                self.assertFalse(confirm(unlocked.fileno()))
                fcntl.flock(unlocked, fcntl.LOCK_SH)
                self.assertFalse(confirm(unlocked.fileno()))
            self.assertFalse((root / ".fbs-snapshot-accounting.lock").exists())
            self.assertFalse((root / "fbs-snapshot-accounting.sqlite3").exists())


class DailyEntry(wiring.FixedDomainEntry):
    def _cycle_daily_projection(self):
        self.events.append("daily_projection")
        return RegistryUploadHttpEntrypoint._cycle_daily_projection(self)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        seller = patch.dict(os.environ, {"SELLER_PORTAL_CANONICAL_SUPPLIER_ID": "canonical"})
        seller.start()
        self.addCleanup(seller.stop)
        self.run_fixture = wiring.WiringTests()
        self.addCleanup(self.run_fixture.doCleanups)
        bundle = deepcopy(wiring.closed_fixture.FIXTURE_BUNDLE)
        bundle["config_v2"] = bundle["config_v2"][:3]
        for n, item in enumerate(bundle["config_v2"], 101):
            item.update(nm_id=n, group="Clean" if n < 103 else "Matte")
        with patch.object(wiring.closed_fixture, "FIXTURE_BUNDLE", bundle):
            self.run_fixture.setUp()
        self.case = self.run_fixture.case
        self.runtime = self.case.runtime
        SupplierShipmentsBlock(runtime=self.runtime)._ensure_sku_groups_ready()
        for item in self.runtime.list_nomenclature_items():
            item["product_type"] = "clean" if item["nm_id"] < 103 else "matte"
            self.runtime.save_nomenclature_item(item)
        self.daily = WbFinanceDailyBlock(self.runtime.runtime_dir, now_factory=lambda: wiring.NOW)
        self.daily.ensure_schema()
        with closing(sqlite3.connect(self.daily.db_path)) as conn, conn:
            ensure_warehouse_functional_schema(conn)
            conn.execute("""INSERT INTO sheet_vitrina_v1_warehouse_functional_cutovers VALUES(
                'warehouse_functional_cutover_v1','2026-04-01T00:00:00Z','posted','sha256:test',
                '{}','[]','{}','2026-04-01T00:00:00Z','2026-04-01T00:00:00Z')""")
        add_cost(self.daily.db_path, 101, SOURCE)
        self.daily._store_complete_raw(DAY, example(DAY), "sha256:test")
        self.daily.project_pointer(DAY)
        entry = DailyEntry(self.case)
        entry.wb_finance_daily_block = self.daily
        update = wiring.update_live_history
        with patch.object(wiring, "update_live_history", lambda **kw: update(**kw, group_blocks=True)):
            result = self.run_fixture.execute(entry)
        self.assertEqual(tuple(item["stage"] for item in result["stages"]), wiring.STAGES)
        self.assertEqual(result["status"], "degraded")  # unrelated intentionally missing inputs
        self.assertEqual(entry.events[-1], "rolling14")
        self.store = entry.history_store
        self.reader = HistoryStore(self.store.root, read_cache=HttpHistoryReadCache())
        self.base = self.store.edition()
        self.original = self.store._current()["current"]
        self.vector = self.base["consumed"]
        self.config = self.run_fixture.config
        contract = json.loads(self.config.runtime_contract.read_text())
        self.assertEqual(self.config.formula_epoch, contract["cycle_daily_proof_transition"]["to"])
        self.assertEqual(contract["cycle_daily_proof_transition"]["from"], contract["retained_proxy_cost_transition"]["to"])
        self.assertEqual(contract["retained_proxy_cost_transition"]["from"], contract["cycle_resources_transition"]["to"])
        self.assertEqual(contract["cycle_resources_transition"]["from"], contract["closed_cost_estimates_transition"]["to"])
        self.assertEqual(contract["closed_cost_estimates_transition"]["from"], contract["reviewed_quote_scope_transition"]["to"])
        self.assertEqual(contract["reviewed_quote_scope_transition"]["from"], contract["reviewed_daily_estimates_transition"]["to"])
        self.assertEqual(contract["reviewed_daily_estimates_transition"]["from"], contract["retained_ads_correction_transition"]["to"])
        self.assertEqual(contract["retained_ads_correction_transition"]["from"], contract["retained_accounting_target_transition"]["to"])
        self.assertEqual(contract["retained_accounting_target_transition"]["from"], contract["wb_pfc_transition"]["to"])
        self.assertEqual(contract["wb_pfc_transition"]["from"], contract["buyout_estimate_transition"]["to"])
        self.assertEqual(contract["buyout_estimate_transition"]["from"], contract["guest_spp_transition"]["to"])
        self.assertEqual(contract["guest_spp_transition"]["from"], contract["wb_stock_intake_transition"]["to"])
        self.assertEqual(contract["wb_stock_intake_transition"]["from"], contract["fbo_sale_transit_transition"]["to"])
        self.assertEqual(contract["fbo_sale_transit_transition"]["from"], contract["sales_settlements_transition"]["to"])
        self.assertEqual(contract["sales_settlements_transition"]["from"], contract["rolling_retention_transition"]["to"])
        self.assertEqual(contract["rolling_retention_transition"]["from"], contract["day_closure_transition"]["to"])
        self.assertEqual(contract["day_closure_transition"]["from"], contract["fulfillment_transition"]["to"])
        self.assertEqual(contract["fulfillment_transition"]["from"], contract["daily_sales_transition"]["to"])
        self.assertEqual(contract["daily_sales_transition"]["from"], contract["regional_ready_transition"]["to"])
        self.assertEqual(contract["regional_ready_transition"]["from"], contract["buyer_history_reader_transition"]["to"])
        self.assertEqual(accepted_ready_dependency(self.config.formula_epoch),
                         contract["buyer_history_reader_transition"]["from"])
        # The in-process fixture hashes the DB via read_bytes(), closing a
        # descriptor and dropping its own SQLite locks. Start subsequent
        # independent writers with the same live WAL family as the real worker.
        self.case.stack.close()
        self.case.native()

    def get(self, scope="total", pin=None, day=STAMP):
        page = read_history_page(self.reader, date_from=day, date_to=day,
                                 scope=scope, limit=512, edition_id=pin)
        return [(r["row_id"], r["source_provenance_by_date"][day])
                for r in page["table_surface"]["rows"] if r["row_id"].split("|")[-1] in sales.METRICS]

    def check(self, expected, pin=None):
        found = dict(self.get(pin=pin) + self.get("group", pin) + self.get("sku", pin))
        self.assertEqual(len(found), 6)
        self.assertEqual(len({v.get("version") for v in found.values()}), 1)
        actual = {rid.split("|")[0]: item.get("amount") for rid, item in found.items()}
        self.assertEqual([actual[key] for key in ("TOTAL", "GROUP:clean", "GROUP:matte",
                                                 "SKU:101", "SKU:102", "SKU:103")], expected)
        self.assertEqual(self.store.edition()["days"], self.base["days"])
        self.assertEqual(self.store.edition()["day_proofs"], self.base["day_proofs"])

    def refresh(self, now=wiring.NOW):
        self.store.daily_sales_writer = history.prepare_writer(
            self.runtime, now, self.store.edition(), set(self.vector["dates"]), [], store=self.store)
        result = self.store.update_rolling_status(vector=self.vector, business_date="2026-04-20",
            revalidate=lambda: self.vector, expected_base=self.store._current()["current"])
        self.assertEqual(result["recomputes"], 0)
        return result["status"]

    def test_clean_reuse_and_change_after_preparation(self):
        # The fixture initially includes a wider archive capture. Normalize
        # its backfill status to the consumed vector used by refresh().
        self.refresh()
        self.base = self.store.edition()
        self.original = self.store._current()["current"]
        with sales.publication_scope():
            self.daily.build_daily_payload()
            with patch.object(WbFinanceDailyBlock, "_cost_source_hash") as scan:
                self.assertFalse(history.needs_refresh(self.store, self.base, self.runtime, wiring.NOW))
                self.assertEqual(self.refresh(), "unchanged")
                self.store.daily_sales_writer = history.prepare_writer(
                    self.runtime, wiring.NOW, self.base, set(self.vector["dates"]), [], store=self.store)
                add_cost(self.daily.db_path, 102, SOURCE)
                result = self.store.update_rolling_status(vector=self.vector, business_date="2026-04-20",
                    revalidate=lambda: self.vector, expected_base=self.original)
                self.assertEqual((result["status"], result["recomputes"]), ("published", 0))
                scan.assert_not_called()
            self.check_unconfirmed()
            self.assertTrue(history.needs_refresh(self.store, self.base, self.runtime, wiring.NOW))
            self.daily.project_pointer(DAY)
            self.assertEqual(self.refresh(), "published")
            self.check([175, 0, 175, 0, 0, 175])

    def check_unconfirmed(self):
        self.assertEqual(self.store._current()["previous"], self.original)
        self.reader = HistoryStore(self.store.root, read_cache=HttpHistoryReadCache())
        for _ in range(2):
            self.check([None] * 6)
            proof = self.get()[0][1]
            self.assertEqual((proof["status"], proof["note"]), ("stale", sales.MESSAGES["stale"]))
            self.check([810.51, 635.51, 175, 0, 635.51, 175], self.original)

    def read_in_new_process(self, pin=None):
        result = subprocess.check_output([sys.executable, "-B", "-c", """
import json, sys
from apps.vitrina_daily_sales_history_smoke import HistoryTests, HistoryStore, HttpHistoryReadCache
reader = HistoryTests()
reader.reader = HistoryStore(sys.argv[1], read_cache=HttpHistoryReadCache())
item = reader.get(pin=sys.argv[2] or None)[0][1]
print(json.dumps([item.get('amount'), item.get('units'), item['status'], item.get('note')]))
""", str(self.store.root), pin or ""], cwd=Path(__file__).resolve().parents[1], timeout=30)
        return json.loads(result)

    def switch_race(self, phase, now=wiring.NOW):
        add_cost(self.daily.db_path, 102, SOURCE)
        self.daily.project_pointer(DAY)
        root = self.store.root
        replace, fsync = os.replace, os.fsync
        writes = []
        changed = False

        def change():
            nonlocal changed
            add_cost(self.daily.db_path, 103, SOURCE)
            changed = True

        def flush(fd):
            fsync(fd)
            if phase == "flush" and not changed and any(root.glob("CURRENT.json.writing-*")):
                change()

        def switch(src, dest):
            nonlocal changed
            if (phase == "receipt" and dest.parent == root / "daily-sales"
                    and STAMP in json.loads(src.read_bytes()).get("refs", {})):
                self.assertFalse(changed)
                self.check_unconfirmed()
                subprocess.run([sys.executable, "-B", "-c",
                    "from apps.vitrina_daily_sales_history_smoke import add_cost, SOURCE; "
                    "import sys; add_cost(sys.argv[1], 103, SOURCE)", str(self.daily.db_path)],
                    cwd=Path(__file__).resolve().parents[1], check=True, timeout=30)
                changed = True
                replace(src, dest)
                self.check_unconfirmed()
                return
            if dest != root / "CURRENT.json":
                return replace(src, dest)
            if not changed and phase not in ("interrupted", "receipt"):
                change()
            replace(src, dest)
            writes.append(self.store._current()["current"])
            # A reader can enter before os.replace returns to the writer.
            self.check_unconfirmed()
            self.check([None] * 6, writes[-1])
            entry = self.store.edition(writes[-1])["rolling14"]["daily_sales"][STAMP]
            # A rolled-back reader follows ref directly, ignoring extra keys.
            self.assertFalse((root / "daily-sales" / (entry["ref"] + ".json")).exists())
            if phase in ("error", "interrupted"):
                raise OSError("after rename")

        with patch.object(os, "replace", switch), patch.object(os, "fsync", flush):
            if phase in ("error", "interrupted"):
                with self.assertRaisesRegex(OSError, "after rename"):
                    self.refresh(now)
            else:
                self.assertEqual(self.refresh(now), "published")
        self.assertEqual(len(writes), 1)
        if phase == "receipt":
            self.assertTrue(changed)
            self.assertEqual(sales.load_days(self.daily, [STAMP])[STAMP]["status"], "stale")
            self.assertEqual(self.read_in_new_process(), [None, None, "stale", sales.MESSAGES["stale"]])
        self.check_unconfirmed()
        self.store = HistoryStore(root)
        self.assertTrue(history.needs_refresh(self.store, self.store.edition(), self.runtime, now))
        checked = []
        original = WbFinanceDailyBlock._cost_source_hash

        def track(block, reader, day, snapshot=None):
            checked.append(day)
            return original(block, reader, day, snapshot)

        with patch.object(WbFinanceDailyBlock, "_cost_source_hash", track):
            self.assertEqual(self.refresh(now), "published")
        self.assertEqual(checked, [DAY])  # No scan of other dates, even on archive recovery.
        if phase == "interrupted":
            self.check([175, 0, 175, 0, 0, 175])
            add_cost(self.daily.db_path, 103, SOURCE)
        else:
            self.check([None] * 6)
        self.check([None] * 6, writes[0])
        self.daily.project_pointer(DAY)
        self.assertEqual(self.refresh(now), "published")
        self.check([0] * 6)
        self.assertEqual(self.refresh(now), "unchanged")
        self.assertEqual(self.get()[0][1]["batch"], self.get(pin=self.original)[0][1]["batch"])
        self.check([None] * 6, writes[0])
        self.check([810.51, 635.51, 175, 0, 635.51, 175], self.original)
        if phase == "receipt":
            self.assertEqual(self.read_in_new_process()[:2], [0, 0])
            self.assertEqual(self.read_in_new_process(writes[0])[:2], [None, None])
            self.assertEqual(self.read_in_new_process(self.original)[:2], [810.51, 3])

    def test_change_during_pointer_flush(self):
        self.switch_race("flush")

    def test_second_process_commits_before_receipt_replace(self):
        self.switch_race("receipt")

    def test_busy_wal_writer_without_stamp_change(self):
        add_cost(self.daily.db_path, 102, SOURCE)
        self.daily.project_pointer(DAY)
        # BEGIN IMMEDIATE changes no file version. Exclusion still has to
        # work against a separate SQLite connection in the publisher itself.
        before = sales.source_stamp(self.runtime.runtime_dir)
        with closing(sqlite3.connect(self.daily.db_path, timeout=0)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.assertEqual(self.refresh(), "published")
            self.assertEqual(sales.source_stamp(self.runtime.runtime_dir), before)
            self.check_unconfirmed()
            abandoned = self.store._current()["current"]
        self.assertEqual(self.refresh(), "published")
        self.check([175, 0, 175, 0, 0, 175])
        self.check([None] * 6, abandoned)
        self.assertEqual(self.refresh(), "unchanged")
        self.assertEqual(self.get()[0][1]["units"], 1)

    def test_interruption_at_final_link(self):
        add_cost(self.daily.db_path, 102, SOURCE)
        self.daily.project_pointer(DAY)
        # The audit hook runs after the last comparison, just before linkat.
        # Try BEGIN IMMEDIATE from a third process, then lose the installer.
        writer = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], timeout=0)
try:
    db.execute('BEGIN IMMEDIATE')
except sqlite3.OperationalError as exc:
    if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
        sys.exit(72)
    raise
"""
        boundary = """
import os, runpy, subprocess, sys
def interrupt(event, args):
    if event == 'os.link':
        os._exit(subprocess.call([sys.executable, '-I', '-B', '-c', sys.argv[2], sys.argv[3]]))
sys.addaudithook(interrupt)
runpy.run_path(sys.argv[1], run_name='__main__')
"""
        run = subprocess.run
        observed = []

        def stop(cmd, **kwargs):
            self.assertEqual(cmd[-1], history.receipt.__file__)
            try:
                return run([*cmd[:-1], "-c", boundary, cmd[-1], writer, str(self.daily.db_path)], **kwargs)
            except subprocess.CalledProcessError as error:
                observed.append(error.returncode)
                raise

        with patch.object(subprocess, "run", stop):
            self.assertEqual(self.refresh(), "published")
        self.assertEqual(observed, [72])
        self.check_unconfirmed()
        abandoned = self.store._current()["current"]
        self.assertEqual(self.read_in_new_process()[:2], [None, None])
        self.assertEqual(self.refresh(), "published")
        self.assertEqual(self.read_in_new_process()[:2], [175, 1])
        self.assertEqual(self.refresh(), "unchanged")
        self.assertEqual(self.read_in_new_process(abandoned)[:2], [None, None])

    def test_change_during_pointer_replace(self):
        self.switch_race("replace")

    def test_failure_after_pointer_replace(self):
        self.switch_race("error")

    def test_interrupted_publication_requires_separate_approval_on_retry(self):
        self.switch_race("interrupted")

    def test_interrupted_archive_correction_retries_only_that_day(self):
        self.switch_race("interrupted", wiring.NOW + timedelta(days=16))

    def test_corrected_split_replaces_only_the_diagnostic_for_the_same_batch(self):
        rows = example(DAY) + settlements(DAY)
        batch = self.daily._store_complete_raw(DAY, rows, "sha256:test")["batch_id"]
        with patch.object(sales.SalesBreakdown, "finish", return_value={"invalid": True}):
            self.daily.project_pointer(DAY)
        # Publish the old writer's error on the original batch.
        with patch.object(sales, "legacy_invalid", return_value=False):
            self.assertEqual(self.refresh(), "published")
        old = self.store._current()["current"]
        self.check([None] * 6)
        self.assertEqual(self.get()[0][1]["status"], "error")
        with sales.publication_scope():
            self.assertEqual(self.daily.repair_visible_projections()["status"], "ok")
            with patch.object(WbFinanceDailyBlock, "_cost_source_hash", side_effect=AssertionError("raw scan")):
                self.assertTrue(history.needs_refresh(self.store, self.store.edition(), self.runtime, wiring.NOW))
                self.assertEqual(self.refresh(), "published")
                self.assertFalse(history.needs_refresh(self.store, self.store.edition(), self.runtime, wiring.NOW))
                self.assertEqual(self.refresh(), "unchanged")
        corrected = self.store._current()["current"]
        self.check([810.51, 635.51, 175, 0, 635.51, 175])
        total = self.get()[0][1]
        self.assertEqual((total["batch"], total["units"]), (batch, 3))
        self.assertEqual([(i["nm_id"], i["units"], i["rub"]) for i in total["issues"]],
                         [("102", 2, "635.51"), ("103", 1, "175")])
        for nm in (102, 103):
            add_cost(self.daily.db_path, nm, SOURCE)
        self.assertEqual(self.daily.repair_visible_projections()["status"], "ok")
        self.assertEqual(self.refresh(), "published")
        self.check([0] * 6)
        final = self.get()[0][1]
        self.assertEqual((final["batch"], final["units"], final["issues"]), (batch, 0, []))
        self.assertEqual(self.get(pin=corrected)[0][1], total)
        self.check([None] * 6, old)
        self.assertEqual(self.get(pin=old)[0][1]["status"], "error")

    def test_revision_archive_retry_and_pin(self):
        initial = [810.51, 635.51, 175, 0, 635.51, 175]
        self.check(initial)
        original = self.get()[0][1]
        self.assertEqual(original["units"], 3)
        self.assertEqual(len(original["issues"]), 2)
        self.assertFalse(history.needs_refresh(self.store, self.base, self.runtime, wiring.NOW))
        add_cost(self.daily.db_path, 102, SOURCE)
        self.assertTrue(history.needs_refresh(self.store, self.base, self.runtime, wiring.NOW))
        self.assertEqual(self.refresh(), "published")
        self.check([None] * 6)
        self.assertEqual(self.get()[0][1]["status"], "stale")
        self.assertEqual(self.daily.repair_visible_projections()["status"], "ok")
        self.assertEqual(self.refresh(wiring.NOW + timedelta(days=13)), "published")
        self.check([175, 0, 175, 0, 0, 175])
        add_cost(self.daily.db_path, 103, SOURCE)
        self.daily.project_pointer(DAY)
        archived = wiring.NOW + timedelta(days=15)
        self.assertTrue(history.needs_refresh(self.store, self.store.edition(), self.runtime, archived))
        self.assertEqual(self.refresh(archived), "published")
        self.check([0] * 6)
        self.assertEqual(self.get()[0][1]["batch"], original["batch"])
        self.assertEqual(self.refresh(archived), "unchanged")
        self.check(initial, self.original)
        self.assertEqual(self.get(pin=self.original)[0][1], original)
        current = self.store._current()
        # Roll back a disposable edition pointer and restore the latest revision.
        _atomic(self.store.root / "CURRENT.json", {"current": self.original, "previous": current["current"]})
        self.check(initial)
        _atomic(self.store.root / "CURRENT.json", current)
        self.check([0] * 6)
        damaged = self.store.edition()["rolling14"]["daily_sales"][STAMP]["cell_ref"]
        (self.store.root / "daily-sales" / (damaged + ".json")).write_bytes(b"broken")
        self.assertEqual(self.get()[0][1]["status"], "error")
        self.check(initial, self.original)

    def legacy_without_daily(self):
        with closing(sqlite3.connect(self.daily.db_path)) as conn, conn:
            for table in ("wb_finance_daily_sync", "wb_finance_daily_aggregates", "wb_finance_daily_pointers"):
                conn.execute("DELETE FROM " + table)
        legacy = self.store.edition()
        legacy["rolling14"].pop("daily_sales", None)
        revision = sales.fingerprint(legacy)
        _atomic(self.store.root / "editions" / (revision + ".json"), legacy)
        _atomic(self.store.root / "CURRENT.json", {"current": revision, "previous": self.original})
        return legacy

    def test_legacy_groups_require_the_complete_dated_roster(self):
        identity = self.base["days"][STAMP]
        meta = self.store._read_day_metadata(identity)
        rows = self.store.read_catalog(self.store.day_catalogs(self.base)[STAMP])["rows"]
        family = {rid: row for rid, row in rows.items() if history._metric(row) in sales.METRICS}
        meta.pop("source_metric_provenance", None)
        meta.pop("source_metric_quality", None)
        fact = sales.load_days(self.daily, [STAMP])[STAMP]
        def group_values():
            cells = history._projection(STAMP, fact, meta, family)["cells"]
            return [cells["GROUP:" + name + "|" + sales.TOTAL][0][0] for name in ("clean", "matte")]
        self.assertEqual(group_values(), [635.51, 175])
        meta["members"].remove("SKU:102|" + sales.SKU)
        self.assertEqual(group_values(), [None, None])

    def test_first_transition_without_daily_source(self):
        legacy = self.legacy_without_daily()
        self.assertTrue(history.needs_refresh(self.store, legacy, self.runtime, wiring.NOW))
        with patch.object(history, "_versions", side_effect=sqlite3.OperationalError("offline")):
            self.assertTrue(history.needs_refresh(self.store, legacy, self.runtime, wiring.NOW))
            self.assertEqual(self.refresh(), "published")
            self.assertEqual(self.get()[0][1]["status"], "error")
        self.assertEqual(self.refresh(), "published")
        self.assertEqual(self.get()[0][1]["status"], "waiting")
        self.assertFalse(history.needs_refresh(self.store, self.store.edition(), self.runtime, wiring.NOW))

    def test_big_list_and_local_read_failure(self):
        self.daily._store_complete_raw(DAY, [sale(i, 5, i, day=DAY) for i in range(500, 1000)], "fixture")
        self.daily.project_pointer(DAY)
        self.assertEqual(self.refresh(), "published")
        proof = self.get()[0][1]
        self.assertEqual((proof["amount"], proof["issue_count"]), (2500, 500))
        self.assertLess(len(json.dumps(proof, ensure_ascii=False).encode()) * 366, 512 * 1024)
        pin = self.store._current()["current"]
        def issues(offset, edition=pin):
            return history.read_issues(self.reader, day=STAMP, edition_id=edition,
                row_id="TOTAL|" + sales.TOTAL, offset=offset, limit=100)
        all_issues = [issue for n in range(0, 500, 100) for issue in issues(n)["issues"]]
        self.assertEqual([int(issue["nm_id"]) for issue in all_issues], list(range(500, 1000)))
        self.assertGreater(len(json.dumps(all_issues, ensure_ascii=False).encode()), 65536)
        with self.assertRaises(ValueError):
            issues(0, None)
        with self.assertRaises(ValueError):
            issues(500)
        with patch.object(history, "_versions", side_effect=sqlite3.OperationalError("missing optional input")):
            self.assertTrue(history.needs_refresh(self.store, self.store.edition(), self.runtime, wiring.NOW))
            self.assertEqual(self.refresh(), "published")
            self.assertEqual(self.get()[0][1]["status"], "error")
        self.assertEqual(self.refresh(), "published")
        self.assertEqual(self.get()[0][1], proof)

    @unittest.skipUnless(sys.platform == "linux", "real inherited authority needs Linux")
    def test_terminal_owned_writer(self):
        from apps.owned_history_worker_smoke import ownership, logical_source_digest
        def complete(after_capture=None):
            before = logical_source_digest(self.daily.db_path)
            with ownership(self.runtime, self.config.candidate_root, seconds=90) as worker:
                capture = worker.capture
                def intervene(now):
                    nonlocal before
                    result = capture(now)
                    self.assertFalse(worker._anchor["refresh_daily_sales"])
                    after_capture()
                    before = logical_source_digest(self.daily.db_path)
                    return result
                if after_capture:
                    worker.capture = intervene
                result = worker.complete(wiring.NOW, total_seconds=180)
            self.assertEqual(before, logical_source_digest(self.daily.db_path))
            return result["portions"]

        complete()
        self.assertEqual(complete(), 0)
        self.base = self.store.edition()
        # Only the actual raw bytes change, with identical aggregate, batch and
        # native vector. A terminal supervisor must still invalidate the cell.
        def disturb():
            with closing(sqlite3.connect(self.daily.db_path)) as conn, conn:
                conn.execute("UPDATE wb_finance_daily_raw_rows SET raw_json=raw_json||' '")
        with sales.publication_scope():
            self.daily.build_daily_payload()
            self.assertEqual(complete(disturb), 1)
        self.check([None] * 6)
        with closing(sqlite3.connect(self.daily.db_path)) as conn, conn:
            conn.execute("UPDATE wb_finance_daily_raw_rows SET raw_json=rtrim(raw_json)")
        self.assertEqual(complete(), 1)
        self.check([810.51, 635.51, 175, 0, 635.51, 175])
        with sales.publication_scope():
            self.daily.build_daily_payload()
            self.assertIn(STAMP, sales.current_admission())
            add_cost(self.daily.db_path, 102, SOURCE)
            self.assertEqual(complete(), 1)
        self.assertEqual(self.get()[0][1]["status"], "stale")
        # The July source correction is independently a native dependency
        # for all pre-cutover warehouse cells. Freeze that new native base.
        self.base = self.store.edition()
        self.assertEqual(complete(), 0)
        self.daily.project_pointer(DAY)
        with sales.publication_scope():
            self.daily.build_daily_payload()
            self.assertIn(STAMP, sales.current_admission())
            self.assertEqual(complete(), 1)
        self.check([175, 0, 175, 0, 0, 175])
        self.assertEqual(complete(), 0)
        add_cost(self.daily.db_path, 103, SOURCE)
        self.daily.project_pointer(DAY)
        self.assertEqual(complete(), 1)
        self.base = self.store.edition()
        self.check([0] * 6)
        self.assertEqual(self.get()[0][1]["batch"], self.get(pin=self.original)[0][1]["batch"])
        self.check([810.51, 635.51, 175, 0, 635.51, 175], self.original)
        self.assertEqual(complete(), 0)
        self.legacy_without_daily()
        self.assertEqual(complete(), 1)
        self.assertEqual(self.get()[0][1]["status"], "waiting")
        self.assertEqual(complete(), 0)


if __name__ == "__main__":
    unittest.main()
