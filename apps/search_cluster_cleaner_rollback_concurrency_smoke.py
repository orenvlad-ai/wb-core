#!/usr/bin/env python3
"""Real loopback acceptance, receiver restore, and bounded rollback contention."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps.search_cluster_cleaner_write_fixture import fixture, hold_fixture_rollback_window
from apps.search_cluster_cleaner_separation_smoke import split, common_count, drain_audit
from packages.application.search_cluster_cleaner_audit_transport import audit_status, deliver_audit
from packages.application.search_cluster_cleaner_migration import rollback
from packages.contracts.search_cluster_cleaner import CleanerError


class RollbackConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"CLEANER_SERVICE_PROCESS": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def accepted_restored_receiver(self, f):
        split(f)
        backup = sqlite3.connect(f.root / "before-operation.sqlite")
        with f.store.registry.session("operational", mode="ro", operation="rollback_fixture_backup") as receiver:
            receiver.backup(backup)
        f.start()
        with f.worker() as (worker, *_):
            worker.tick()
        drain_audit(f.store)
        self.assertEqual(len(f.fake.writes), 1)
        self.assertEqual(common_count(f, "change_registry_facts"), 2)
        self.assertEqual(common_count(f, "cleaner_audit_inbox"), 2)
        with f.store.registry.session("operational", mode="rw", operation="rollback_fixture_restore") as receiver:
            backup.backup(receiver)
        backup.close()
        self.assertEqual(audit_status(f.store)["pending"], 0)
        self.assertEqual(common_count(f, "change_registry_facts"), 0)
        self.assertEqual(common_count(f, "cleaner_audit_inbox"), 0)
        return hold_fixture_rollback_window(f.store.registry.runtime_dir)

    def assert_busy_rollback(self, f):
        started = time.monotonic()
        with self.assertRaises(CleanerError) as blocked:
            rollback(f.store, f.guard, evidence="concurrent receiver restoration")
        self.assertEqual(blocked.exception.code, "audit_delivery_busy")
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertTrue(f.store.separated)
        self.assertTrue(f.guard._load()["hold"])
        self.assertEqual(f.guard._load()["reason"], "audit_delivery_busy")
        self.assertEqual(len(f.fake.writes), 1)

    def assert_recovered_rollback(self, f):
        receipt = rollback(f.store, f.guard, evidence="retry after delivery owner released")
        self.assertEqual(receipt["state"], "rollback")
        self.assertFalse(f.store.separated)
        self.assertTrue(f.guard._load()["hold"])
        self.assertEqual(common_count(f, "change_registry_facts"), 2)
        self.assertEqual(common_count(f, "cleaner_audit_inbox"), 2)
        self.assertEqual(len(f.fake.writes), 1)

    def test_full_pause_precedes_delivery_and_any_transfer_of_ownership(self):
        from packages.application.search_cluster_cleaner_audit_transport import audit_delivery_lock
        from packages.application.warehouse_functional_lock import (
            warehouse_functional_job_lock, warehouse_functional_write_lock,
        )
        from packages.application.business_data_procedure_admission import LOCK_FILENAME
        import fcntl

        with fixture() as f:
            split(f)
            runtime = f.store.registry.runtime_dir
            files = (f.guard.path, f.store.manifest_path, runtime / "cleaner_storage_transition.json")
            saved = [path.read_bytes() for path in files]

            def waiting(reason):
                with self.assertRaises(CleanerError) as raised:
                    rollback(f.store, f.guard, evidence="guarded rollback")
                self.assertEqual(raised.exception.code, reason)
                self.assertIsNone(raised.exception.transition_id)
                self.assertFalse(raised.exception.external_hold)
                self.assertEqual([path.read_bytes() for path in files], saved)

            with audit_delivery_lock(f.store):
                waiting("rollback_maintenance_wait")
            hold_fixture_rollback_window(runtime)
            for lock in (warehouse_functional_job_lock, warehouse_functional_write_lock):
                with self.subTest(lock=lock.__name__), lock(runtime):
                    waiting("rollback_warehouse_busy")
            with (runtime / LOCK_FILENAME).open("rb") as active:
                fcntl.flock(active, fcntl.LOCK_SH)
                waiting("rollback_warehouse_busy")
            self.assertEqual(rollback(f.store, f.guard, evidence="quiet held pause")["state"], "rollback")
            self.assertEqual(f.fake.writes, [])

    def test_sql_budget_interrupt_preserves_pending_rollback_receipt(self):
        from packages.application import search_cluster_cleaner_audit_stage as stage
        from packages.application import search_cluster_cleaner_audit_transport as transport

        with fixture() as f:
            self.accepted_restored_receiver(f)
            publish = stage.publish

            def timed_publish(conn, **event):
                f.clock.advance(sql_seconds)
                return publish(conn, **event)

            # Keep the real SQLite progress handler. The 250 ms transaction
            # reserves 50 ms for commit or rollback.
            with patch.object(transport, "time", f.clock), patch.object(stage, "publish", timed_publish):
                sql_seconds = .201
                with self.assertRaises(CleanerError) as waiting:
                    rollback(f.store, f.guard, evidence="interrupt receiver publication")
                self.assertEqual(waiting.exception.code, "audit_backlog")
                self.assertEqual(waiting.exception.__cause__.__cause__.sqlite_errorcode, sqlite3.SQLITE_INTERRUPT)
                self.assertTrue(waiting.exception.transition_id)
                self.assertTrue(waiting.exception.external_hold)
                self.assertFalse(waiting.exception.owner_transferred)
                self.assertEqual(common_count(f, "cleaner_audit_inbox"), 0)
                sql_seconds = .200
                self.assert_recovered_rollback(f)
            self.assertEqual(json.loads(f.store.manifest_path.read_text())["transition_id"],
                             waiting.exception.transition_id)

    def test_busy_delete_commit_yields_writer_and_preserves_rollback(self):
        with fixture() as f:
            self.accepted_restored_receiver(f)
            registry = f.store.registry
            with registry.session("operational", mode="rw", operation="fixture_delete") as setup:
                self.assertEqual(setup.execute("PRAGMA journal_mode=DELETE").fetchone()[0], "delete")
            with registry.session("operational", mode="ro", operation="fixture_active_reader") as reader:
                reader.execute("BEGIN")
                self.assertEqual(reader.execute("SELECT count(*) FROM cleaner_audit_inbox").fetchone()[0], 0)
                with self.assertRaises(sqlite3.OperationalError) as blocked:
                    deliver_audit(f.store)
                self.assertEqual(blocked.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                self.assertGreater(audit_status(f.store)["pending"], 0)
                self.assertEqual(audit_status(f.store)["hold_reason"], "")
                with registry.session("operational", mode="rw", operation="fixture_next_writer") as writer:
                    sqlite3.Connection.execute(writer, "PRAGMA busy_timeout=0")
                    sqlite3.Connection.execute(writer, "BEGIN IMMEDIATE")
                    writer.rollback()
                with self.assertRaises(CleanerError) as waiting:
                    rollback(f.store, f.guard, evidence="receiver reader active")
                self.assertEqual(waiting.exception.code, "audit_backlog")
                self.assertTrue(waiting.exception.transition_id)
                self.assertFalse(waiting.exception.owner_transferred)
            self.assert_recovered_rollback(f)
            receipt = json.loads(f.store.manifest_path.read_text())
            self.assertEqual(receipt["transition_id"], waiting.exception.transition_id)

    def test_cached_zero_never_authorizes_busy_rollback(self):
        with fixture() as f:
            self.accepted_restored_receiver(f)
            lock = f.store.registry.runtime_dir / "cleaner-audit-delivery.lock"
            script = """import fcntl,sys
with open(sys.argv[1], 'a+b') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print('acquired', flush=True)
    sys.stdin.readline()
"""
            with subprocess.Popen(
                [sys.executable, "-c", script, str(lock)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            ) as other:
                try:
                    self.assertEqual(other.stdout.readline().strip(), "acquired")
                    self.assert_busy_rollback(f)
                    cli = subprocess.run([
                        sys.executable, str(Path(__file__).with_name("search_cluster_cleaner_storage_migration.py")),
                        "rollback", "--runtime-dir", str(f.store.registry.runtime_dir),
                        "--admission-dir", str(f.guard.directory), "--evidence", "same busy rollback",
                    ], capture_output=True, text=True, timeout=5)
                    self.assertEqual(cli.returncode, 75, cli.stderr)
                    waiting = json.loads(cli.stdout)
                    self.assertEqual(waiting["status"], "waiting")
                    self.assertEqual(waiting["reason"], "audit_delivery_busy")
                    self.assertFalse(waiting["owner_transferred"])
                    self.assertIsNone(waiting["transition_id"])
                    self.assertIsNone(other.poll())
                    self.assertEqual(common_count(f, "change_registry_facts"), 0)
                    self.assertEqual(common_count(f, "cleaner_audit_inbox"), 0)
                finally:
                    other.communicate("release\n", timeout=5)
            self.assert_recovered_rollback(f)

    def test_completed_retry_does_not_touch_active_owner_or_delivery_lock(self):
        from packages.application.search_cluster_cleaner_audit_transport import audit_delivery_lock
        from packages.application import business_data_maintenance_pause as pause
        with fixture() as f:
            window = self.accepted_restored_receiver(f)
            self.assert_recovered_rollback(f)
            with patch.object(pause, "_cron_entries", return_value=[]):
                self.assertTrue(pause.resume(f.store.registry.runtime_dir, **window)["exact_prior_state_restored"])
            f.guard.activate(account=f.account, generation="g1", evidence="resume legacy")
            before = f.guard._load()
            self.assertFalse(before["hold"])
            with audit_delivery_lock(f.store), patch.object(
                f.guard, "_previous_stopped", side_effect=AssertionError("completed owner must not be stopped")
            ):
                result = rollback(f.store, f.guard, evidence="lost command response")
            self.assertEqual(result["state"], "rollback")
            self.assertEqual(f.guard._load(), before)

    def test_disk_wait_reports_only_the_current_rollback_id(self):
        import shutil
        from apps import search_cluster_cleaner_storage_migration as cli

        with fixture() as f:
            self.accepted_restored_receiver(f)
            directory = f.store.registry.runtime_dir
            marker = directory / "cleaner_storage_transition.json"
            cutover_id = json.loads(marker.read_text())["transition_id"]
            args = ["migration", "rollback", "--runtime-dir", str(directory),
                    "--admission-dir", str(f.guard.directory), "--evidence", "early wait retry"]
            free_zero = shutil.disk_usage(directory)._replace(free=0)

            def wait_without_space():
                output = StringIO()
                with patch.object(sys, "argv", args), redirect_stdout(output):
                    with patch.object(shutil, "disk_usage", return_value=free_zero):
                        with self.assertRaises(SystemExit) as error:
                            cli.main()
                response = json.loads(output.getvalue())
                self.assertEqual(error.exception.code, 75)
                self.assertEqual(response["reason"], "audit_storage_budget")
                self.assertEqual(response["external_hold"], f.guard._load()["hold"])
                return response

            early = wait_without_space()
            self.assertIsNone(early["transition_id"])
            self.assertFalse(early["owner_transferred"])
            self.assertEqual(json.loads(marker.read_text()), dict(pending=False, transition_id=cutover_id, admission_dir=str(f.guard.directory)))

            for boundary in ("after_freeze", "after_guard", "after_manifest"):
                def stop_at_boundary(stage, transition):
                    if stage == boundary:
                        raise InterruptedError(stage)

                with self.assertRaises(InterruptedError):
                    rollback(f.store, f.guard, evidence="interrupted rollback", hook=stop_at_boundary)
                pending_id = json.loads(marker.read_text())["transition_id"]
                self.assertNotEqual(pending_id, cutover_id)
                waiting = wait_without_space()
                self.assertEqual(waiting["transition_id"], pending_id)
                self.assertEqual(waiting["owner_transferred"], boundary == "after_manifest")
                if boundary == "after_manifest":
                    self.assertTrue(waiting["external_hold"])
            self.assert_recovered_rollback(f)
            self.assertEqual(json.loads(f.store.manifest_path.read_text())["transition_id"], pending_id)

    def test_cpu_wait_cli_keeps_original_transition_retryable(self):
        from apps import search_cluster_cleaner_storage_migration as cli
        from packages.application.search_cluster_cleaner_audit_cpu import AuditCpuWait
        from packages.application import search_cluster_cleaner_audit_transport as transport

        with fixture() as f:
            self.accepted_restored_receiver(f)
            args = ["migration", "rollback", "--runtime-dir", str(f.store.registry.runtime_dir),
                    "--admission-dir", str(f.guard.directory), "--evidence", "cpu wait retry"]
            output = StringIO()
            with patch.object(sys, "argv", args), redirect_stdout(output):
                with patch.object(transport, "_quota_recovery_pause", side_effect=AuditCpuWait("fixture")):
                    with self.assertRaises(SystemExit) as error:
                        cli.main()
            response = json.loads(output.getvalue())
            self.assertEqual(error.exception.code, 75)
            self.assertEqual(response["status"], "waiting")
            self.assertEqual(response["reason"], "audit_cpu_wait")
            self.assertFalse(response["owner_transferred"])
            self.assertTrue(response["transition_id"])
            self.assertTrue(f.store.separated)
            self.assert_recovered_rollback(f)
            manifest = json.loads(f.store.manifest_path.read_text())
            self.assertEqual(manifest["transition_id"], response["transition_id"])

    def test_restored_receiver_needs_space_for_replayed_legacy_proofs(self):
        import shutil
        from packages.application.search_cluster_cleaner_migration import _inline_restore_bytes
        from packages.application.search_cluster_cleaner_storage_budget import storage_budget

        with fixture() as f:
            f.fake.targets[11]["minus"].append("x" * 1500)
            self.accepted_restored_receiver(f)
            directory = f.store.registry.runtime_dir
            real_usage = shutil.disk_usage(directory)
            available = [real_usage.free]
            measured = []

            def reserve_only_compact_space(stage, transition):
                if stage == "after_drain":
                    with f.store.registry.session("operational", mode="ro", operation="fixture_replayed_size") as c:
                        measured.append(_inline_restore_bytes(c))
                    available[0] = storage_budget(f.store, migration=True)["required_bytes"]

            with patch.object(shutil, "disk_usage", side_effect=lambda _: real_usage._replace(free=available[0])):
                with self.assertRaises(CleanerError) as waiting:
                    rollback(f.store, f.guard, evidence="restored receiver disk budget", hook=reserve_only_compact_space)
            self.assertEqual(waiting.exception.code, "audit_storage_budget")
            self.assertGreater(measured[0], 0)
            self.assertTrue(f.store.separated)
            self.assertTrue(f.guard._load()["hold"])
            marker = json.loads((directory / "cleaner_storage_transition.json").read_text())
            self.assertTrue(marker["pending"])
            self.assert_recovered_rollback(f)
            self.assertEqual(json.loads(f.store.manifest_path.read_text())["transition_id"], marker["transition_id"])

    def test_no_progress_yields_same_transition_then_real_ticks_finish(self):
        from packages.application import search_cluster_cleaner_migration as migration
        from packages.application.search_cluster_cleaner_audit_transport import _deliver_audit
        with fixture() as f:
            self.accepted_restored_receiver(f)
            with patch.object(migration, "_deliver_audit", return_value=dict(pending=2, delivered=0)) as stalled:
                with self.assertRaises(CleanerError) as waiting:
                    rollback(f.store, f.guard, evidence="stalled receiver")
            self.assertEqual(waiting.exception.code, "audit_backlog")
            self.assertEqual(stalled.call_count, 1)
            path = f.store.registry.runtime_dir / "cleaner_storage_transition.json"
            original = json.loads(path.read_text())["transition_id"]
            # Each real tick is restricted to one event, proving automatic
            # progress continuation without operator calls for prepare/confirm.
            with patch.object(migration, "_deliver_audit", side_effect=lambda store, **options: _deliver_audit(store, limit=1, **options)) as ticks:
                self.assert_recovered_rollback(f)
            self.assertEqual(ticks.call_count, 2)
            self.assertEqual(json.loads(path.read_text())["transition_id"], original)

    def test_actual_delivery_resumes_without_storage_lock_inversion(self):
        with fixture() as f:
            self.accepted_restored_receiver(f)
            acquired, release = threading.Event(), threading.Event()

            def hold(stage, event):
                if stage == "after_stage" and event["kind"] == "prepare":
                    acquired.set()
                    if not release.wait(5):
                        raise AssertionError("rollback blocked the delivery owner")
                    # This takes real storage SH after delivery EX, exactly the
                    # old inverse ordering that rollback used to block.
                    with f.store.read() as source:
                        source.execute("SELECT count(*) FROM cleaner_audit_outbox").fetchone()

            with ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(deliver_audit, f.store, hook=hold)
                try:
                    self.assertTrue(acquired.wait(5))
                    self.assert_busy_rollback(f)
                finally:
                    release.set()
                result = pending.result(timeout=5)
                self.assertGreater(result["delivered"], 0)
            self.assert_recovered_rollback(f)

    def test_restore_between_drain_and_copy_cannot_transfer_owner(self):
        with fixture() as f:
            self.accepted_restored_receiver(f)

            def restore(stage, transition):
                if stage == "after_drain":
                    with closing(sqlite3.connect(f.root / "before-operation.sqlite")) as backup:
                        with f.store.registry.session("operational", mode="rw", operation="rollback_fixture_restore") as target:
                            backup.backup(target)

            with self.assertRaises(CleanerError) as blocked:
                rollback(f.store, f.guard, evidence="receiver changed after drain", hook=restore)
            self.assertEqual(blocked.exception.code, "audit_backlog")
            self.assertTrue(f.store.separated)
            self.assertTrue(f.guard._load()["hold"])
            marker = json.loads((f.store.registry.runtime_dir / "cleaner_storage_transition.json").read_text())
            self.assertTrue(marker["pending"])
            self.assert_recovered_rollback(f)


if __name__ == "__main__":
    unittest.main()
