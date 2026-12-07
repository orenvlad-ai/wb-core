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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.search_cluster_cleaner_write_fixture import fixture
from apps.search_cluster_cleaner_separation_smoke import drain_audit
from apps.search_cluster_cleaner_separation_smoke import split, common_count, Crash
from packages.application.search_cluster_cleaner_audit_transport import (
    CleanerAuditOutbox,
    deliver_audit,
    audit_status,
)
from packages.application.search_cluster_cleaner_migration import (
    shadow_import,
    cutover,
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
        for count, long in [(1000, False), (2000, False), (2000, True)]:
            with self.subTest(count=count, long=long), fixture() as f:
                split(f)
                out = CleanerAuditOutbox(f.store)
                repo = ChangeRegistryRepository(f.store.registry.runtime_dir)
                suffix = "😀" * 1980 if long else ""
                additions = ["new " + str(i) + suffix for i in range(1000)]
                returns = ["old " + str(i) + suffix for i in range(count - 1000)]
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

                def inspect(stage, event):
                    if stage == "after_stage" and event["kind"] == "prepare":
                        self.assertEqual(common_count(f, "change_registry_items"), 0)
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
                calls = 0
                while audit_status(f.store)["pending"]:
                    try:
                        result = deliver_audit(f.store, budget_ms=50, hook=inspect)
                    except Crash:
                        continue
                    calls += 1
                    transactions.extend(result["transaction_ms"])
                    self.assertLess(calls, 10)
                public = repo.read_operation(operation)
                self.assertEqual(len(public["items"]), count)
                self.assertEqual(
                    {r["state"] for r in public["latest_attempts"]}, {"confirmed"}
                )
                restored = repo.read_search_cluster_evidence(operation)
                self.assertEqual(len(restored), count)
                self.assertTrue(all(row["evidence"] == evidence for row in restored))
                self.assertLess(max(transactions), 250)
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
                        items=count,
                        long_queries=long,
                        calls=calls,
                        max_transaction_ms=max(transactions),
                        wall_seconds=time.monotonic() - began,
                        proof_bytes=len(
                            json.dumps(evidence, ensure_ascii=False).encode()
                        ),
                    )
                )
        print("REAL_AUDIT_TIMINGS " + json.dumps(timings), flush=True)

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
                with f.store.read() as c:
                    self.assertEqual(
                        c.execute(
                            "SELECT count(*) FROM cleaner_write_operations"
                        ).fetchone()[0],
                        1,
                    )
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
