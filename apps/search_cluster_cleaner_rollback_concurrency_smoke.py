#!/usr/bin/env python3
"""Real loopback acceptance, receiver restore, and bounded rollback contention."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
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

from apps.search_cluster_cleaner_write_fixture import fixture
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
                    self.assertIsNone(other.poll())
                    self.assertEqual(common_count(f, "change_registry_facts"), 0)
                    self.assertEqual(common_count(f, "cleaner_audit_inbox"), 0)
                finally:
                    other.communicate("release\n", timeout=5)
            self.assert_recovered_rollback(f)

    def test_completed_retry_does_not_touch_active_owner_or_delivery_lock(self):
        from packages.application.search_cluster_cleaner_audit_transport import audit_delivery_lock
        with fixture() as f:
            self.accepted_restored_receiver(f)
            self.assert_recovered_rollback(f)
            f.guard.activate(account=f.account, generation="g1", evidence="resume legacy")
            before = f.guard._load()
            self.assertFalse(before["hold"])
            with audit_delivery_lock(f.store), patch.object(
                f.guard, "_previous_stopped", side_effect=AssertionError("completed owner must not be stopped")
            ):
                result = rollback(f.store, f.guard, evidence="lost command response")
            self.assertEqual(result["state"], "rollback")
            self.assertEqual(f.guard._load(), before)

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
            with patch.object(migration, "_deliver_audit", side_effect=lambda store: _deliver_audit(store, limit=1)) as ticks:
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
