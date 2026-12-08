"""Transfer, fault boundaries and latest-value rollback on independent local files."""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.application import personal_ui_store as ui, personal_ui_transfer as transfer
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime


class Transfer(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runtime = RegistryUploadDbBackedRuntime(self.root)
        self.changed = "2026-12-07T16:00:00Z"
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            conn.execute(transfer.LEGACY_DDL)
            conn.executemany(f"INSERT INTO {ui.TABLE} VALUES(?,?,1,?,?,?)", [
                ("a", ui.METRICS, '{"old":1}', self.changed, 4),
                ("b", ui.METRICS, '{"old":2}', self.changed, 8),
                ("a", "sku_management", '{"forecast":{"period":3},"table":{"filter":"z"}}', self.changed, 9),
                ("b", "sku_inventory_balance", '{"calculation":{}}', self.changed, 2),
                ("a", "wb_warehouse_exclusions", '{"never_move":true}', self.changed, 3),
            ])
            conn.execute("CREATE TABLE stand_pending(id PRIMARY KEY, state)")
            conn.execute("INSERT INTO stand_pending VALUES('in-flight','sent')")

    def activate(self):
        with ui.lifecycle(self.runtime, True):
            return ui.activate(self.runtime, explicit=True)

    def load(self):
        return ui.load(self.runtime, "a", ui.METRICS)

    def save(self, version):
        return ui.save(self.runtime, "a", ui.METRICS, 2, {"new": version}, self.changed, version, None)

    def test_cutover_backup_restore_and_rollback(self):
        with self.assertRaisesRegex(ui.StoreError, "offline migration"):
            self.load()
        transfer.backup(self.runtime, self.root / "legacy-backup")
        before = self.runtime.db_path.read_bytes()
        active = self.activate()
        self.assertEqual(self.load()["revision"], 4)
        self.assertEqual(self.save(4)["revision"], 5)
        self.assertEqual(self.save(4)["status"], "conflict")
        self.assertEqual(self.activate(), active)
        self.assertEqual(before, self.runtime.db_path.read_bytes())
        bundle = self.root / "both"
        transfer.backup(self.runtime, bundle)
        db_path = ui.db_path(self.runtime, active)
        db_path.rename(self.root / "quarantined")
        with self.assertRaises(FileNotFoundError):
            self.load()
        self.assertEqual(transfer.restore(self.runtime, bundle)["status"], "restored")
        self.assertEqual(self.load()["config"], {"new": 4})
        self.save(5)
        with self.assertRaisesRegex(ui.StoreError, "different revisions"):
            transfer.restore(self.runtime, bundle)
        self.assertEqual(transfer.rollback(self.runtime)["status"], "rolled_back")
        self.assertEqual(transfer.rollback(self.runtime)["status"], "already_rolled_back")
        self.assertEqual(ui.domain_record(self.runtime, "a", ui.METRICS)["revision"], 6)
        with self.assertRaisesRegex(ui.StoreError, "rolled back"):
            self.load()
        self.assertNotEqual(self.activate()["id"], active["id"])
        self.assertEqual(self.load()["revision"], 6)
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM stand_pending").fetchone(), ("in-flight", "sent"))
            self.assertEqual(conn.execute(f"SELECT revision FROM {ui.TABLE} WHERE config_key='wb_warehouse_exclusions'").fetchone(), (3,))

    def test_cutover_verification_requires_the_original_settings(self):
        archive = self.root / "before"
        transfer.backup(self.runtime, archive)
        with self.assertRaisesRegex(ui.StoreError, "unconfirmed"):
            transfer.verify_cutover(self.runtime, archive)
        active = self.activate()
        result = transfer.verify_cutover(self.runtime, archive)
        self.assertEqual(result["module_id"], active["id"])
        self.assertEqual(result["records"], 4)
        self.assertEqual(transfer.verify_cutover(self.runtime, archive), result)
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            conn.execute(f"UPDATE {ui.TABLE} SET revision=10 WHERE config_key='sku_management'")
        with self.assertRaisesRegex(ui.StoreError, "settings changed"):
            transfer.verify_cutover(self.runtime, archive)

    def test_cutover_verification_rejects_new_module_writes(self):
        archive = self.root / "before"
        transfer.backup(self.runtime, archive)
        self.activate()
        self.save(4)
        with self.assertRaisesRegex(ui.StoreError, "settings changed"):
            transfer.verify_cutover(self.runtime, archive)

    def test_future_mixed_format_refused_before_pointer(self):
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            conn.execute(f"UPDATE {ui.TABLE} SET schema_version=9 WHERE config_key='sku_management'")
        with self.assertRaisesRegex(ui.StoreError, "unsupported sku_management schema version 9"):
            self.activate()
        self.assertFalse((self.root / ui.MARKER).exists())
        self.assertFalse((self.root / ui.WITNESS).exists())

    def test_first_witness_crash_before_pointer(self):
        original = ui.atomic_json

        def interrupt_first_pointer(path, state):
            if path.name == ui.MARKER and state["phase"] == "initializing":
                raise InterruptedError("first pointer")
            original(path, state)

        with patch.object(ui, "atomic_json", interrupt_first_pointer), self.assertRaises(InterruptedError):
            self.activate()
        witness = ui.marker(self.runtime, ui.WITNESS)
        self.assertEqual(witness["phase"], "initializing")
        self.assertIsNone(ui.marker(self.runtime))
        self.assertEqual(self.activate()["id"], witness["id"])
        self.assertEqual(self.load()["revision"], 4)

    def test_interrupted_activation_and_reverse_commit(self):
        original = ui.atomic_json

        def interrupt_active(path, state):
            if state["phase"] == "active":
                raise InterruptedError("before activation")
            original(path, state)

        with patch.object(ui, "atomic_json", interrupt_active), self.assertRaises(InterruptedError):
            self.activate()
        self.assertEqual(ui.marker(self.runtime)["phase"], "initializing")
        self.activate()
        self.save(4)

        def interrupt_marker(path, state):
            if state["phase"] == "rolled_back":
                raise InterruptedError("after legacy commit")
            original(path, state)

        with patch.object(ui, "atomic_json", interrupt_marker), self.assertRaises(InterruptedError):
            transfer.rollback(self.runtime)
        self.assertEqual(ui.domain_record(self.runtime, "a", ui.METRICS)["revision"], 5)
        self.assertEqual(transfer.rollback(self.runtime)["status"], "rolled_back")

    def test_recover_pointer_with_later_changes_and_refuse_retired_backup(self):
        self.activate()
        archive = self.root / "backup"
        transfer.backup(self.runtime, archive)
        self.save(4)
        ui.save(self.runtime, "a", "sku_management", 1,
                {"forecast": {"period": 7}, "table": {"new": 1}}, self.changed, 9, None)
        pointer = self.root / ui.MARKER
        for damaged in (None, "{", "{}", '{"format":-2}'):
            if damaged is None:
                pointer.unlink()
            else:
                pointer.write_text(damaged)
            with self.assertRaises(Exception):
                self.load()
            self.assertEqual(transfer.restore(self.runtime, archive)["status"], "marker_restored")
            self.assertEqual(self.load()["revision"], 5)
            self.assertEqual(ui.load(self.runtime, "a", "sku_management")["revision"], 10)
        transfer.rollback(self.runtime)
        pointer.unlink()
        with self.assertRaisesRegex(ui.StoreError, "witness"):
            transfer.restore(self.runtime, archive)

    def test_reject_drift_and_alias(self):
        active = self.activate()
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            conn.execute(f"UPDATE {ui.TABLE} SET revision=revision+1 WHERE config_key=?", (ui.METRICS,))
        with self.assertRaisesRegex(ui.StoreError, "changed outside"):
            transfer.rollback(self.runtime)
        self.assertEqual(self.load()["revision"], 4)
        path = ui.db_path(self.runtime, active)
        path.rename(self.root / "preserved")
        path.symlink_to(self.runtime.db_path)
        with self.assertRaisesRegex(ui.StoreError, "unsafe"):
            self.load()


if __name__ == "__main__":
    unittest.main()
