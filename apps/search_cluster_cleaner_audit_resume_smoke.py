#!/usr/bin/env python3
"""Real-size audit, atomic public reads, disk headroom and interrupted owner switches."""

from __future__ import annotations
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.search_cluster_cleaner_write_fixture import fixture, hold_fixture_rollback_window
from apps.search_cluster_cleaner_separation_smoke import drain_audit
from apps.search_cluster_cleaner_separation_smoke import split, common_count, Crash
from packages.application.search_cluster_cleaner_audit_transport import (
    CleanerAuditOutbox,
    deliver_audit,
    audit_status,
)
from packages.application.search_cluster_cleaner_migration import (
    shadow_import,
    _cutover_transport as cutover,
    rollback,
)
from packages.application.search_cluster_cleaner_storage_budget import (
    storage_budget,
    require_headroom,
)
from packages.application.change_registry import (
    ChangeRegistryRepository,
    canonical_digest,
)
from packages.application.change_registry_search_cluster import resolve_evidence
from packages.contracts.search_cluster_cleaner import Target, CleanerError


class AuditResumeTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"CLEANER_SERVICE_PROCESS": "1"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_full_1000_2000_items_and_long_proof_atomic_publication(self):
        timings = []
        for count, long in [(1, False), (127, False), (999, True), (1000, False), (2000, False), (2000, True)]:
            with self.subTest(count=count, long=long), fixture() as f:
                journal = os.environ.get("CLEANER_AUDIT_TEST_JOURNAL", "delete")
                self.assertIn(journal, {"wal", "delete"})
                with f.store.registry.session("operational", mode="rw", operation="fixture_journal_mode") as setup:
                    self.assertEqual(setup.execute("PRAGMA journal_mode=" + journal).fetchone()[0], journal)
                split(f)
                with f.store.registry.session("operational", mode="ro", operation="fixture_journal_check") as setup:
                    self.assertEqual(setup.execute("PRAGMA journal_mode").fetchone()[0], journal)
                with f.store.registry.session("operational", mode="rw", operation="fixture_warehouse_probe") as setup:
                    setup.execute("CREATE TABLE audit_warehouse_commit_probe(value INTEGER NOT NULL)")
                    setup.execute("INSERT INTO audit_warehouse_commit_probe VALUES(0)")
                    setup.commit()
                out = CleanerAuditOutbox(f.store)
                repo = ChangeRegistryRepository(f.store.registry.runtime_dir)
                suffix = "😀" * 1980 if long else ""
                additions = ["new " + str(i) + suffix for i in range(min(1000, count))]
                returns = ["old " + str(i) + suffix for i in range(max(0, count - 1000))]
                now = f.clock()
                operation = "large-operation"
                evidence = {"minus": additions, "proof": "loopback fixed inputs"}
                with f.store.transaction() as c:
                    out.prepare_search_cluster_operation_in_transaction(
                        c,
                        operation_id=operation,
                        account=f.account,
                        target=Target(11, 101),
                        queries=additions,
                        returns=returns,
                        created_at=now,
                        before_at=now,
                        provenance={"fixture": "max-full-set"},
                    )
                    out.confirm_search_cluster_items_in_transaction(
                        c,
                        operation_id=operation,
                        present_queries=additions,
                        observed_at=now,
                        before_at=now,
                        evidence=evidence,
                    )
                began = time.monotonic()
                chunk_interrupts = []
                query_interrupts = []
                observed_transactions = []
                cpu_begin = [0.0]

                def inspect(stage, event):
                    if stage == "before_write_transaction":
                        cpu_begin[0] = time.process_time()
                    if stage == "after_write_transaction":
                        observed_transactions.append(dict(
                            phase=event["audit_phase"], hold_ms=event["audit_write_hold_ms"],
                            process_cpu_ms=(time.process_time() - cpu_begin[0]) * 1000,
                            sql_ms=event["audit_sql_ms"], commit_ms=event["audit_commit_ms"],
                        ))
                    if stage in {"after_event_commit_before_checkpoint", "after_chunk_commit_before_checkpoint", "after_query_commit_before_checkpoint", "before_payload_hash"}:
                        # A separate writer must already be able to acquire the
                        # warehouse database before PASSIVE checkpoint work.
                        with f.store.registry.session("operational", mode="rw", operation="fixture_checkpoint_writer_witness", timeout_ms=50, isolation_level=None) as witness:
                            sqlite3.Connection.execute(witness, "BEGIN IMMEDIATE")
                            witness.execute("UPDATE audit_warehouse_commit_probe SET value=value+1")
                            witness.commit()
                    if stage == "after_stage" and event["kind"] == "prepare":
                        self.assertEqual(common_count(f, "change_registry_items"), 0)
                        with ThreadPoolExecutor(max_workers=1) as pool:
                            with self.assertRaises(CleanerError) as competing:
                                pool.submit(deliver_audit, f.store).result(timeout=2)
                        self.assertEqual(competing.exception.code, "audit_delivery_busy")
                    if stage == "after_query_chunk":
                        self.assertEqual(common_count(f, "change_registry_items"), 0)
                        self.assertEqual(common_count(f, "change_registry_operations"), 0)
                        if long and not query_interrupts:
                            query_interrupts.append(1)
                            raise Crash()
                    if stage == "after_payload_chunk":
                        public = repo.read_operation(operation)
                        self.assertEqual(len(public["items"]), count)
                        self.assertEqual(
                            {r["state"] for r in public["latest_attempts"]},
                            {"submitted"},
                        )
                        self.assertEqual(
                            repo.read_search_cluster_evidence(operation), []
                        )
                        if long and not chunk_interrupts:
                            chunk_interrupts.append(1)
                            raise Crash()

                transactions = []
                publications = []
                calls = 0
                sqlite_interrupts = 0
                aborted_holds = []
                while audit_status(f.store)["pending"]:
                    try:
                        result = deliver_audit(f.store, budget_ms=50, hook=inspect)
                    except Crash:
                        continue
                    except sqlite3.OperationalError as exc:
                        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT:
                            raise
                        sqlite_interrupts += 1
                        aborted_holds.append(dict(phase=exc.audit_phase, hold_ms=exc.audit_write_hold_ms))
                        self.assertLess(exc.audit_write_hold_ms, 250, aborted_holds)
                        self.assertLessEqual(sqlite_interrupts, 8, "audit made no progress after eight real deadline retries")
                        continue
                    calls += 1
                    transactions.extend(result["transaction_ms"])
                    publications.extend(result.get("publication_ms", []))
                    self.assertLess(calls, 32)
                public = repo.read_operation(operation)
                self.assertEqual(len(public["items"]), count)
                self.assertEqual(
                    {r["state"] for r in public["latest_attempts"]}, {"confirmed"}
                )
                restored = repo.read_search_cluster_evidence(operation)
                self.assertEqual(len(restored), count)
                self.assertTrue(all(row["evidence"] == evidence for row in restored))
                maximum_hold = max(observed_transactions, key=lambda row: row["hold_ms"])
                self.assertLess(maximum_hold["hold_ms"], 250, (maximum_hold, publications))
                self.assertLess(max(transactions), 250, publications)
                self.assertEqual(deliver_audit(f.store, budget_ms=50)["delivered"], 0)
                # A subsequent event passes the former head-of-line operation.
                with f.store.transaction() as c:
                    out.prepare_search_cluster_operation_in_transaction(
                        c,
                        operation_id="next-operation",
                        account=f.account,
                        target=Target(12, 101),
                        queries=["next query"],
                        created_at=now,
                        before_at=now,
                        provenance={"fixture": "next"},
                    )
                self.assertEqual(deliver_audit(f.store, budget_ms=50)["pending"], 0)
                timings.append(
                    dict(
                        journal_mode=journal,
                        items=count,
                        long_queries=long,
                        calls=calls,
                        sqlite_interrupts=sqlite_interrupts,
                        aborted_holds=aborted_holds,
                        max_transaction_ms=max(max(transactions), maximum_hold["hold_ms"]),
                        longest_transaction=maximum_hold,
                        publications=publications,
                        wall_seconds=time.monotonic() - began,
                        proof_bytes=len(
                            json.dumps(evidence, ensure_ascii=False).encode()
                        ),
                    )
                )
        print("REAL_AUDIT_TIMINGS " + json.dumps(timings), flush=True)

    def test_cpu_discovery_distinguishes_unlimited_inherited_and_unreadable(self):
        from packages.application import search_cluster_cleaner_audit_cpu as cpu
        root = Path("/fixture-cgroup")
        files = {
            "/proc/self/mountinfo": "36 25 0:32 / /fixture-cgroup rw - cgroup2 cgroup rw\n",
            "/proc/self/cgroup": "0::/parent/leaf\n",
            str(root / "cgroup.controllers"): "cpu memory pids",
            str(root / "cgroup.subtree_control"): "cpu memory",
            str(root / "parent/cgroup.subtree_control"): "memory",
            str(root / "parent/cpu.max"): "max 100000",
        }
        def read(path, *args, **kwargs):
            value = files.get(str(path), FileNotFoundError(str(path)))
            if isinstance(value, Exception):
                raise value
            return value
        def stat(path, *args, **kwargs):
            if path not in {root, root / "parent", root / "parent/leaf"}:
                raise FileNotFoundError(str(path))
            return SimpleNamespace()
        with patch.object(cpu.sys, "platform", "linux"), patch.object(cpu, "_ROOT", root), \
                patch.object(Path, "read_text", read), patch.object(Path, "stat", stat):
            # A real ordinary systemd scope has precisely this no-local-controller shape.
            self.assertIsNone(cpu._current())
            self.assertEqual(cpu.recover(2000, body_bytes=8_000_000), 0)
            files[str(root / "parent/cpu.max")] = "250000 1000000"
            files[str(root / "parent/cpu.stat")] = "nr_periods 10\nusage_usec 200000\n"
            limits = cpu._current()
            self.assertEqual([(r[0], r[1], r[2]) for r in limits], [(root / "parent", 250000, 1000000)])
            files[str(root / "parent/leaf/cpu.max")] = "125000 500000"
            files[str(root / "parent/leaf/cpu.stat")] = "nr_periods 20\nusage_usec 100000\n"
            self.assertEqual(len(cpu._current()), 2)
            files[str(root / "parent/leaf/cpu.max")] = PermissionError("fixture")
            with self.assertRaises(cpu.AuditCpuWait):
                cpu._current()
            del files[str(root / "parent/leaf/cpu.max")]
            files[str(root / "parent/cgroup.subtree_control")] = "cpu memory"
            with self.assertRaises(cpu.AuditCpuWait):
                cpu._current()
            files["/proc/self/mountinfo"] = "36 25 0:32 / /fixture-cgroup rw - tmpfs tmpfs rw\n"
            with self.assertRaises(cpu.AuditCpuWait):
                cpu._current()

    def test_cpu_wait_visible_preserves_new_dispatch_and_existing_queue(self):
        from packages.application import search_cluster_cleaner_audit_transport as transport
        from packages.application.search_cluster_cleaner_audit_cpu import AuditCpuWait
        with fixture() as f:
            split(f)
            out = CleanerAuditOutbox(f.store)
            with f.store.transaction() as c:
                out.prepare_search_cluster_operation_in_transaction(
                    c, operation_id="cpu-wait-original", account=f.account,
                    target=Target(11, 101), queries=["wait without losing identity"],
                    created_at=f.clock(), before_at=f.clock(), provenance={},
                )
            with patch.object(transport, "_quota_recovery_pause", side_effect=AuditCpuWait("fixture")):
                with self.assertRaises(AuditCpuWait):
                    deliver_audit(f.store)
            status = audit_status(f.store)
            self.assertEqual(status["delivery_wait_reason"], "audit_cpu_wait")
            self.assertEqual(status["hold_reason"], "")
            self.assertEqual(status["pending"], 1)
            f.start()
            with f.worker() as (worker, _, __):
                worker.tick()
            self.assertEqual(len(f.fake.writes), 1)
            drain_audit(f.store)
            self.assertEqual(audit_status(f.store)["pending"], 0)
            self.assertEqual(audit_status(f.store)["delivery_wait_reason"], "")
            self.assertEqual(len(f.fake.writes), 1)
            self.assertEqual(len(ChangeRegistryRepository(f.store.registry.runtime_dir).read_operation("cpu-wait-original")["items"]), 1)

    def test_sqlite_interrupt_is_delivery_retry_and_keeps_original_receipt(self):
        from packages.application import search_cluster_cleaner_audit_stage as stage
        with fixture() as f:
            split(f)
            out = CleanerAuditOutbox(f.store)
            with f.store.transaction() as c:
                out.prepare_search_cluster_operation_in_transaction(
                    c, operation_id="interrupted-audit", account=f.account,
                    target=Target(11, 101), queries=["retry same item"],
                    created_at=f.clock(), before_at=f.clock(), provenance={},
                )
            original = stage.publish
            def interrupt(c, **kwargs):
                c.set_progress_handler(lambda: 1, 1)
                c.execute("SELECT 1")
                return original(c, **kwargs)
            with patch.object(stage, "publish", interrupt):
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    deliver_audit(f.store)
            self.assertEqual(caught.exception.sqlite_errorcode, sqlite3.SQLITE_INTERRUPT)
            self.assertLess(caught.exception.audit_write_hold_ms, 250)
            self.assertEqual(common_count(f, "change_registry_items"), 0)
            self.assertEqual(audit_status(f.store)["hold_reason"], "")
            self.assertEqual(audit_status(f.store)["delivery_wait_reason"], "audit_storage_wait")
            self.assertEqual(deliver_audit(f.store)["pending"], 0)
            self.assertEqual(common_count(f, "change_registry_items"), 1)
            self.assertEqual(deliver_audit(f.store)["delivered"], 0)

    def test_legacy_inline_full_evidence_read_api(self):
        with fixture() as f:
            f.start()
            with f.worker() as (w, _, __):
                w.tick()
            repo = ChangeRegistryRepository(f.store.registry.runtime_dir)
            operation = f.rows("cleaner_write_operations")[0]["operation_id"]
            actual = repo.read_search_cluster_evidence(operation)
            self.assertEqual(len(actual), 2)
            # Add a retained inline-format row, then read it through the same
            # repository API used for normalized evidence.
            original = actual[0]
            with f.store.transaction() as c:
                c.execute(
                    "INSERT INTO change_registry_search_cluster_readbacks VALUES(?,?,?,?,?,?)",
                    (
                        "legacy-inline-proof",
                        original["change_item_id"],
                        original["fact_id"],
                        "2026-09-11T00:00:01.000000Z",
                        json.dumps(original["evidence"]),
                        original["evidence_digest"],
                    ),
                )
            retained = repo.read_search_cluster_evidence(operation)
            self.assertEqual(len(retained), 3)
            self.assertEqual(
                next(
                    row
                    for row in retained
                    if row["evidence_id"] == "legacy-inline-proof"
                )["evidence"],
                original["evidence"],
            )
            # The resolver accepts retained pre-upgrade inline proofs unchanged.
            with f.store.read() as c:
                for row in actual:
                    self.assertEqual(
                        resolve_evidence(
                            c, json.dumps(row["evidence"]), row["evidence_digest"]
                        ),
                        row["evidence"],
                    )

    def test_cutover_same_id_recovers_every_durable_boundary(self):
        for boundary in [
            "after_freeze",
            "after_intent",
            "after_guard",
            "after_manifest",
            "after_done",
        ]:
            with self.subTest(boundary=boundary), fixture() as f:
                f.start()
                with f.worker() as (w, _, __):
                    w.tick()
                seals = f.guard._load()["seals"]
                accepted = f.rows("cleaner_write_operations")
                self.assertEqual(len(accepted), 1)
                receipt = shadow_import(f.store, f.guard, evidence="interruption")

                def crash(stage, transition):
                    if stage == boundary:
                        raise Crash()

                with self.assertRaises(Crash):
                    cutover(
                        f.store,
                        f.guard,
                        evidence="interruption",
                        expected_shadow_digest=receipt["digest"],
                        hook=crash,
                    )
                if boundary == "after_guard":
                    # The external owner changed before the runtime manifest.
                    with self.assertRaises(CleanerError) as unavailable:
                        f.rows("cleaner_write_operations")
                    self.assertEqual(unavailable.exception.code, "storage_owner_unavailable")
                else:
                    self.assertEqual(f.rows("cleaner_write_operations"), accepted)
                with self.assertRaises(CleanerError):
                    with f.store.transaction():
                        pass
                result = cutover(
                    f.store,
                    f.guard,
                    evidence="same request retry",
                    expected_shadow_digest=receipt["digest"],
                )
                self.assertEqual(
                    result,
                    cutover(
                        f.store,
                        f.guard,
                        evidence="lost receipt retry",
                        expected_shadow_digest=receipt["digest"],
                    ),
                )
                self.assertEqual(f.guard._load()["seals"], seals)
                self.assertTrue(f.guard._load()["hold"])
                self.assertTrue(f.store.separated)
                self.assertEqual(f.rows("cleaner_write_operations"), accepted)
                self.assertEqual(len(f.fake.writes), 1)
                self.assertEqual(drain_audit(f.store)["pending"], 0)

    def test_rollback_same_id_recovers_every_durable_boundary(self):
        for boundary in [
            "after_freeze",
            "after_intent",
            "after_drain",
            "after_copy",
            "after_guard",
            "after_manifest",
            "after_done",
        ]:
            with self.subTest(boundary=boundary), fixture() as f:
                split(f)
                f.start()
                with f.worker() as (w, _, __):
                    w.tick()
                seals = f.guard._load()["seals"]
                ids = [r["operation_id"] for r in f.rows("cleaner_write_operations")]

                def crash(stage, transition):
                    if stage == boundary:
                        raise Crash()

                hold_fixture_rollback_window(f.store.registry.runtime_dir)
                with self.assertRaises(Crash):
                    rollback(
                        f.store, f.guard, evidence="interrupted rollback", hook=crash
                    )
                with self.assertRaises(CleanerError):
                    with f.store.transaction():
                        pass
                result = rollback(f.store, f.guard, evidence="same rollback retry")
                self.assertEqual(
                    result, rollback(f.store, f.guard, evidence="lost receipt retry")
                )
                self.assertFalse(f.store.separated)
                self.assertTrue(f.guard._load()["hold"])
                self.assertEqual(f.guard._load()["seals"], seals)
                self.assertEqual(
                    [r["operation_id"] for r in f.rows("cleaner_write_operations")], ids
                )
                self.assertEqual(common_count(f, "change_registry_facts"), 2)
                self.assertEqual(len(f.fake.writes), 1)

    def test_rollback_retry_replays_restored_receiver_without_new_wb_effect(self):
        with fixture() as f:
            split(f)
            backup = sqlite3.connect(f.root / "receiver-before.db")
            with f.store.registry.session(
                "operational", mode="ro", operation="fixture_backup"
            ) as c:
                c.backup(backup)
            backup.close()
            f.start()
            with f.worker() as (w, _, __):
                w.tick()
            seals = f.guard._load()["seals"]

            def crash(stage, transition):
                if stage == "after_manifest":
                    raise Crash()

            hold_fixture_rollback_window(f.store.registry.runtime_dir)
            with self.assertRaises(Crash):
                rollback(f.store, f.guard, evidence="receiver recovery", hook=crash)
            backup = sqlite3.connect(f.root / "receiver-before.db")
            with f.store.registry.session(
                "operational", mode="rw", operation="fixture_restore"
            ) as c:
                backup.backup(c)
            backup.close()
            self.assertEqual(common_count(f, "change_registry_facts"), 0)
            with self.assertRaises(CleanerError):
                with f.store.transaction():
                    pass
            result = rollback(f.store, f.guard, evidence="same receiver recovery")
            self.assertEqual(common_count(f, "change_registry_facts"), 2)
            self.assertEqual(common_count(f, "cleaner_audit_inbox"), 2)
            self.assertEqual(f.guard._load()["seals"], seals)
            self.assertEqual(len(f.fake.writes), 1)

    def test_legacy_schema_without_payload_tables_uses_inline_no_ddl(self):
        # Portable legacy shape: no payload tables/marker, as before separation.
        # The independent EVD run separately exercises the actual base binary.
        with fixture() as f:
            with f.store.transaction() as c:
                c.execute("DROP TABLE change_registry_search_cluster_payload_chunks")
                c.execute("DROP TABLE change_registry_search_cluster_payloads")
            with f.store.read() as c:
                before = {
                    tuple(r)
                    for r in c.execute(
                        "SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
                    )
                }
            self.assertFalse(any("payloads" in row[1] for row in before))
            f.start()
            with f.worker() as (w, _, __):
                w.tick()
            self.assertEqual(len(f.fake.writes), 1)
            self.assertEqual(f.count("change_registry_facts"), 2)
            with f.store.read() as c:
                after = {
                    tuple(r)
                    for r in c.execute(
                        "SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
                    )
                }
                raw = [
                    json.loads(r[0])
                    for r in c.execute(
                        "SELECT evidence_json FROM change_registry_search_cluster_readbacks"
                    )
                ]
            self.assertEqual(before, after)
            self.assertTrue(all("minus" in evidence for evidence in raw))

    def test_rollback_raw_evidence_keeps_legacy_reader_contract(self):
        with fixture() as f:
            split(f)
            f.start()
            with f.worker() as (w, _, __):
                w.tick()
            self.assertEqual(drain_audit(f.store)["pending"], 0)
            with f.store.registry.session(
                "operational", mode="ro", operation="fixture_normalized"
            ) as c:
                self.assertTrue(
                    all(
                        "cleaner_evidence_ref" in json.loads(r[0])
                        for r in c.execute(
                            "SELECT evidence_json FROM change_registry_search_cluster_readbacks"
                        )
                    )
                )
            operation = f.rows("cleaner_write_operations")[0]
            hold_fixture_rollback_window(f.store.registry.runtime_dir)
            rollback(f.store, f.guard, evidence="old binary compatibility")
            with f.store.read() as c:
                evidence = [
                    json.loads(r[0])
                    for r in c.execute(
                        "SELECT evidence_json FROM change_registry_search_cluster_readbacks"
                    )
                ]
            self.assertTrue(
                all(
                    row["minus"] == sorted(f.fake.targets[11]["minus"])
                    for row in evidence
                )
            )
            # The pre-separation consumer calls json.loads on the raw column.
            # No resolver/import of the new implementation is needed here.
            with f.store.read() as c:
                legacy_rows = [
                    dict(r)
                    for r in c.execute(
                        "SELECT evidence_id,change_item_id,fact_id,evidence_json FROM change_registry_search_cluster_readbacks"
                    )
                ]
            self.assertEqual(len(legacy_rows), 2)
            self.assertTrue(
                all(
                    json.loads(row["evidence_json"])["minus"]
                    == sorted(f.fake.targets[11]["minus"])
                    for row in legacy_rows
                )
            )
            self.assertEqual(len(f.fake.writes), 1)
            self.assertEqual(f.count("change_registry_facts"), 2)
            with f.store.read() as c:
                self.assertTrue(
                    all(
                        "minus" in json.loads(r[0])
                        for r in c.execute(
                            "SELECT evidence_json FROM change_registry_search_cluster_readbacks"
                        )
                    )
                )

    def test_headroom_counts_both_journals_backup_pending_and_reserves(self):
        with fixture() as f:
            split(f)
            f.start()
            with f.worker() as (w, _, __):
                w.tick()
            budget = storage_budget(
                f.store, incoming_bytes=1024 * 1024, item_count=2000, migration=True
            )
            self.assertGreater(budget["backup_bytes"], budget["journal_bytes"])
            self.assertGreater(budget["pending_event_bytes"], 0)
            self.assertGreater(budget["reserved_operation_bytes"], 0)
            self.assertGreater(budget["incoming_growth_bytes"], 32 * 1024 * 1024)
            with patch(
                "packages.application.search_cluster_cleaner_storage_budget.shutil.disk_usage",
                return_value=SimpleNamespace(free=budget["required_bytes"] - 1),
            ):
                with self.assertRaises(CleanerError):
                    require_headroom(
                        f.store,
                        incoming_bytes=1024 * 1024,
                        item_count=2000,
                        migration=True,
                    )
            self.assertGreaterEqual(budget["free_bytes"], budget["required_bytes"])
            print("DISK_BUDGET " + json.dumps(budget), flush=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
