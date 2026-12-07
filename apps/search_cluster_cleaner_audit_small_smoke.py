#!/usr/bin/env python3
"""Count real receiver commits; tiny prerequisites share atomic publication."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.search_cluster_cleaner_write_fixture import fixture
from apps.search_cluster_cleaner_separation_smoke import split, common_count, drain_audit, Crash
from packages.application import search_cluster_cleaner_audit_stage as stage
from packages.application import change_registry_search_cluster as domain
from packages.application.search_cluster_cleaner_audit_cpu import AuditCpuWait
from packages.application.search_cluster_cleaner_audit_transport import CleanerAuditOutbox, deliver_audit
from packages.application.change_registry import ChangeRegistryRepository
from packages.contracts.search_cluster_cleaner import CleanerError, Target


@contextmanager
def prepared(journal, *, queries=None, returns=(), evidence=None):
    with fixture() as f:
        with f.store.registry.session("operational", mode="rw", operation="fixture_journal") as c:
            assert c.execute("PRAGMA journal_mode=" + journal).fetchone()[0] == journal
        split(f)
        if queries is None:
            f.start()
            with f.worker() as (worker, _, __):
                worker.tick()
            assert len(f.fake.writes) == 1
        else:
            outbox = CleanerAuditOutbox(f.store)
            with f.store.transaction() as c:
                outbox.prepare_search_cluster_operation_in_transaction(
                    c, operation_id="bounded-event", account=f.account, target=Target(11, 101),
                    queries=queries, returns=returns, created_at=f.clock(), before_at=f.clock(),
                    provenance={"fixture": "small-publication"},
                )
                outbox.confirm_search_cluster_items_in_transaction(
                    c, operation_id="bounded-event", present_queries=queries,
                    observed_at=f.clock(), before_at=f.clock(), evidence=evidence or {"minus": queries},
                )
        yield f


@contextmanager
def commits(f):
    """Trace actual SQLite COMMIT SQL, not application instrumentation hooks."""
    connect = f.store.registry.connect
    recorded = []

    def traced(logical, **kw):
        c = connect(logical, **kw)
        if logical == "operational" and kw["operation"].startswith("cleaner_audit_"):
            c.set_trace_callback(lambda sql: recorded.append(kw["operation"])
                                 if sql.strip().upper() == "COMMIT" else None)
        return c

    with patch.object(f.store.registry, "connect", side_effect=traced):
        yield recorded


def local_stage(f, event):
    with f.store.read() as c:
        meta = dict(c.execute("SELECT * FROM cleaner_audit_source").fetchone())
    path, _ = stage.materialize(f.store, meta, event)
    return sqlite3.connect(path)


class SmallPublicationTests(unittest.TestCase):
    def test_replay_removes_only_abandoned_images_of_its_stream(self):
        with prepared("delete") as f:
            with f.store.read() as c:
                stream = c.execute("SELECT stream_id FROM cleaner_audit_source").fetchone()[0]
            directory = f.store.registry.runtime_dir / "cleaner-audit-staging"
            directory.mkdir(exist_ok=True)
            suffix = ".9." + "a" * 64 + ".sqlite3"
            image = directory / (stream + suffix)
            incomplete = image.name + "." + "b" * 32 + ".tmp"
            remove = [directory / (incomplete + end) for end in ("", "-journal", "-wal", "-shm")]
            preserve = [image, directory / ("other" + suffix + "." + "b" * 32 + ".tmp"),
                        directory / (image.name + ".operator.tmp")]
            for file in remove + preserve:
                file.write_bytes(b"fixture")
            self.assertEqual(drain_audit(f.store)["pending"], 0)
            self.assertFalse(any(file.exists() for file in remove))
            self.assertTrue(all(file.read_bytes() == b"fixture" for file in preserve))
            self.assertEqual((common_count(f, "cleaner_audit_inbox"), len(f.fake.writes)), (2, 1))

    def test_look_up_stage_keys_in_analyzed_receiver(self):
        table = domain.DOMAIN_TABLE
        with prepared("delete") as f, f.store.registry.session(
            "operational", mode="rw", operation="fixture_analyzed_dictionary",
        ) as c:
            ddl = c.execute("SELECT sql FROM sqlite_schema WHERE name=?", (table,)).fetchone()[0]
            c.execute("ATTACH ':memory:' AS cleaner_stage")
            c.execute(ddl.replace("CREATE TABLE ", "CREATE TABLE cleaner_stage.", 1))
            c.execute(
                f"WITH RECURSIVE numbers(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM numbers WHERE n<20000) "
                f"INSERT INTO main.{table} SELECT 's','a',11,101,printf('%064x',n),printf('q%d',n) FROM numbers"
            )
            c.execute(f"ANALYZE main.{table}")
            c.execute(f"INSERT INTO cleaner_stage.{table} SELECT * FROM main.{table} LIMIT 1")
            c.commit()
            c.begin_immediate_once()
            # A full scan of the analyzed receiver cannot fit in 5000 VM steps.
            c.set_progress_handler(lambda: 1, 5000)
            try:
                stage._copy_immutable(c, table)
            finally:
                c.set_progress_handler(None, 0)
                c.rollback()

    def test_minimum_receiver_sync_and_tracked_single_commit(self):
        with prepared("wal") as f, f.store.registry.session(
            "operational", mode="rw", operation="fixture_receiver_policy", isolation_level=None,
        ) as c:
            for before, expected in (("NORMAL", 2), ("EXTRA", 3)):
                c.execute("PRAGMA main.synchronous=" + before)
                stage.configure_receiver(c)
                self.assertEqual(c.execute("PRAGMA main.synchronous").fetchone()[0], expected)
                c.begin_immediate_once()
                self.assertIsNotNone(c._transaction_write_phase_at)
                c.commit_nowait()
                self.assertIsNone(c._transaction_write_phase_at)
                self.assertEqual(c.execute("PRAGMA busy_timeout").fetchone()[0], 50)

    def setUp(self):
        self.env = patch.dict(os.environ, {"CLEANER_SERVICE_PROCESS": "1"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_real_commits_and_loopback_effect(self):
        for journal in ("wal", "delete"):
            counts = {}
            for optimized in (False, True):
                with self.subTest(journal=journal, optimized=optimized), prepared(journal) as f:
                    switch = nullcontext() if optimized else patch.object(stage, "_small_publication", return_value=False)
                    with switch, commits(f) as trace:
                        self.assertEqual(drain_audit(f.store)["delivered"], 2)
                        counts[optimized] = list(trace)
                        self.assertEqual(common_count(f, "change_registry_facts"), 2)
                        self.assertEqual(common_count(f, "cleaner_audit_inbox"), 2)
                        self.assertEqual(deliver_audit(f.store)["delivered"], 0)
                        self.assertEqual(trace, counts[optimized])
                    self.assertEqual(len(f.fake.writes), 1)
            self.assertEqual(len(counts[False]), 4, counts)
            self.assertEqual(counts[True], ["cleaner_audit_event"] * 2)
            print(json.dumps({"journal": journal, "receiver_commits_control": counts[False],
                              "receiver_commits_small": counts[True], "wb_writes_each": 1}), flush=True)

    def test_crash_before_commit_rolls_back_dictionary_and_proof(self):
        for journal in ("wal", "delete"):
            for kind in ("prepare", "confirm"):
                with self.subTest(journal=journal, kind=kind), prepared(journal) as f:
                    if kind == "confirm":
                        self.assertEqual(deliver_audit(f.store, limit=1)["delivered"], 1)

                    def crash(boundary, event):
                        if boundary == "before_receiver_commit" and event["kind"] == kind:
                            # An independent shared reader sees the prior whole event.
                            self.assertEqual(common_count(f, "change_registry_facts"), 0)
                            self.assertEqual(common_count(f, domain.CHUNKS_TABLE), 0)
                            if kind == "prepare":
                                self.assertEqual(common_count(f, domain.DOMAIN_TABLE), 0)
                            raise Crash()

                    with self.assertRaises(Crash):
                        deliver_audit(f.store, hook=crash)
                    self.assertEqual(common_count(f, domain.CHUNKS_TABLE), 0)
                    self.assertEqual(common_count(f, "change_registry_facts"), 0)
                    self.assertEqual(common_count(f, "cleaner_audit_inbox"), int(kind == "confirm"))
                    if kind == "prepare":
                        self.assertEqual(common_count(f, domain.DOMAIN_TABLE), 0)
                    self.assertEqual(drain_audit(f.store)["pending"], 0)
                    self.assertEqual(common_count(f, "change_registry_facts"), 2)
                    self.assertEqual(len(f.fake.writes), 1)

    def test_conflicting_existing_rows_cannot_be_ignored(self):
        for journal in ("wal", "delete"):
            for table in (domain.DOMAIN_TABLE, domain.CHUNKS_TABLE):
                with self.subTest(journal=journal, table=table), prepared(journal) as f:
                    if table == domain.CHUNKS_TABLE:
                        deliver_audit(f.store, limit=1)
                    inserted = []

                    def corrupt(boundary, event):
                        if boundary != "after_stage" or inserted:
                            return
                        c = local_stage(f, event)
                        try:
                            row = list(c.execute("SELECT * FROM " + table + " LIMIT 1").fetchone())
                        finally:
                            c.close()
                        if table == domain.DOMAIN_TABLE:
                            row[5] = "conflicting exact text"
                        else:
                            # Same advertised hash and byte length: only exact bytes expose this.
                            row[2] = b"x" * len(row[2])
                        with f.store.registry.session("operational", mode="rw", operation="fixture_conflict") as receiver:
                            receiver.execute("INSERT INTO " + table + " VALUES(" + ",".join("?" for _ in row) + ")", row)
                            receiver.commit()
                        inserted.append(True)

                    with self.assertRaises(CleanerError) as failure:
                        deliver_audit(f.store, hook=corrupt)
                    self.assertEqual(failure.exception.code, "audit_identity_conflict")
                    self.assertEqual(common_count(f, "change_registry_facts"), 0)
                    self.assertEqual(common_count(f, "cleaner_audit_inbox"), int(table == domain.CHUNKS_TABLE))
                    self.assertEqual(len(f.fake.writes), 1)

    def test_budget_fallback_rows_and_bytes(self):
        for journal in ("wal", "delete"):
            for queries, evidence in ((["😀" * 1800 + str(i) for i in range(80)], None),
                                      (["one"], {"proof": "x" * 40000})):
                with self.subTest(journal=journal, count=len(queries)), prepared(journal, queries=queries, evidence=evidence) as f:
                    with commits(f) as trace:
                        drain_audit(f.store)
                    self.assertIn("cleaner_audit_payload_chunk", trace)
                    self.assertEqual(trace.count("cleaner_audit_event"), 2)
                    if len(queries) == 80:
                        self.assertIn("cleaner_audit_query_chunk", trace)
                    repo = ChangeRegistryRepository(f.store.registry.runtime_dir)
                    restored = repo.read_search_cluster_evidence("bounded-event")
                    self.assertEqual(len(restored), len(queries))
                    self.assertTrue(all(r["evidence"] == (evidence or {"minus": queries}) for r in restored))

    def test_compact_full_dictionary_commits_with_preparation(self):
        added = [f"new {i}" for i in range(1000)]
        removed = [f"old {i}" for i in range(1000)]
        for journal in ("wal", "delete"):
            with self.subTest(journal=journal), prepared(journal, queries=added, returns=removed) as f:
                with commits(f) as trace:
                    deliver_audit(f.store, limit=1)
                self.assertEqual(trace, ["cleaner_audit_event"])
                self.assertEqual(common_count(f, domain.DOMAIN_TABLE), 2000)
                self.assertEqual(common_count(f, "change_registry_items"), 2000)
                self.assertEqual(common_count(f, "cleaner_audit_inbox"), 1)
                self.assertEqual(drain_audit(f.store)["pending"], 0)

    def test_interrupted_compact_publication_retries_in_chunks(self):
        queries = [f"new {i}" for i in range(800)]
        publish = stage.publish

        def constrained(c, **kwargs):
            if kwargs["small"] and kwargs["event"]["kind"] == "prepare":
                c.set_progress_handler(lambda: 1, 1)
            return publish(c, **kwargs)

        for journal in ("wal", "delete"):
            with self.subTest(journal=journal), prepared(journal, queries=queries) as f, patch.object(
                stage, "publish", side_effect=constrained,
            ):
                with self.assertRaises(sqlite3.OperationalError) as err:
                    deliver_audit(f.store, limit=1)
                self.assertEqual(err.exception.sqlite_errorcode, sqlite3.SQLITE_INTERRUPT)
                with patch("packages.application.search_cluster_cleaner_audit_transport._quota_recovery_pause",
                           side_effect=AuditCpuWait("quota unavailable")):
                    with self.assertRaises(AuditCpuWait):
                        deliver_audit(f.store, limit=1)
                self.assertEqual(common_count(f, domain.DOMAIN_TABLE), 0)
                self.assertEqual(common_count(f, "cleaner_audit_inbox"), 0)
                with commits(f) as trace:
                    self.assertEqual(drain_audit(f.store)["pending"], 0)
                self.assertIn("cleaner_audit_query_chunk", trace)
                self.assertEqual(common_count(f, "change_registry_items"), 800)
                self.assertEqual(common_count(f, "cleaner_audit_inbox"), 2)

    def test_near_budget_atomic_publication_and_lost_ack(self):
        for journal in ("wal", "delete"):
            queries = ["query " + str(i) for i in range(16)]
            evidence = {"proof": "x" * 28000}
            with self.subTest(journal=journal), prepared(journal, queries=queries, evidence=evidence) as f:
                def crash(boundary, event):
                    if boundary == "after_receiver_commit" and event["kind"] == "confirm":
                        raise Crash()

                with commits(f) as trace:
                    # Deliver prepare first; the following crash loses confirm ACK.
                    deliver_audit(f.store, limit=1)
                    with self.assertRaises(Crash):
                        deliver_audit(f.store, hook=crash)
                    self.assertEqual(trace, ["cleaner_audit_event"] * 2)
                    self.assertEqual(drain_audit(f.store)["delivered"], 0)
                    self.assertEqual(trace, ["cleaner_audit_event"] * 2)
                repo = ChangeRegistryRepository(f.store.registry.runtime_dir)
                restored = repo.read_search_cluster_evidence("bounded-event")
                self.assertEqual(len(restored), 16)
                self.assertTrue(all(r["evidence"] == evidence for r in restored))

    def test_restore_receiver_replays_without_another_wb_send(self):
        for journal in ("wal", "delete"):
            with self.subTest(journal=journal), prepared(journal) as f:
                backup = sqlite3.connect(f.root / "before-delivery.sqlite3")
                try:
                    with f.store.registry.session("operational", mode="ro", operation="fixture_backup") as c:
                        c.backup(backup)
                    drain_audit(f.store)
                    with f.store.registry.session("operational", mode="rw", operation="fixture_restore") as c:
                        backup.backup(c)
                    self.assertEqual(common_count(f, "change_registry_facts"), 0)
                    with commits(f) as trace:
                        self.assertEqual(drain_audit(f.store)["delivered"], 2)
                    self.assertEqual(trace, ["cleaner_audit_event"] * 2)
                    self.assertEqual(common_count(f, "change_registry_facts"), 2)
                    self.assertEqual(common_count(f, "cleaner_audit_inbox"), 2)
                    self.assertEqual(len(f.fake.writes), 1)
                finally:
                    backup.close()


if __name__ == "__main__":
    unittest.main()
