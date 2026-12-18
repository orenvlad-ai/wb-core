#!/usr/bin/env python3
"""Disposable, loopback-only separation/audit/recovery/migration acceptance."""

from __future__ import annotations
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps.search_cluster_cleaner_write_fixture import fixture, hold_fixture_rollback_window, Q1, Q2
from packages.application.search_cluster_cleaner_migration import (
    shadow_import,
    _cutover_transport as cutover,
    rollback,
)
from packages.application.search_cluster_cleaner_audit_transport import (
    deliver_audit,
    audit_status,
    accept_event,
)
from packages.application.search_cluster_cleaner_authority import (
    CleanerAuthority,
    _atomic,
)
from packages.application.search_cluster_cleaner_writer import CleanerReadback
from packages.contracts.search_cluster_cleaner import digest, CleanerError


class Crash(BaseException):
    pass


def split(f):
    with f.store.registry.session(
        "operational", mode="rw", operation="fixture_actor"
    ) as c:
        c.execute(
            "CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_users(username TEXT PRIMARY KEY,is_active INTEGER,role TEXT,allowed_sections_json TEXT)"
        )
        c.execute(
            "INSERT OR REPLACE INTO sheet_vitrina_v1_users VALUES('owner',1,'operator','[\"ads\"]')"
        )
        c.commit()
    receipt = shadow_import(f.store, f.guard, evidence="loopback acceptance")
    cutover(
        f.store,
        f.guard,
        evidence="loopback acceptance",
        expected_shadow_digest=receipt["digest"],
    )
    f.guard.activate(account=f.account, generation="g1", evidence="loopback activation")
    authority = CleanerAuthority(f.guard.directory, f.store)
    authority.replace_permissions(
        account=f.account,
        generation="g1",
        actor="owner",
        expected_revision=0,
        grants=[
            dict(
                target="11:101",
                rules_version=f.app.rules_version,
                expires_at=time.time() + 3600,
            )
        ],
    )
    snapshot = dict(
        version=1,
        account=f.account.key,
        catalog_version="synthetic-v1",
        published_at=time.time(),
        items=[dict(nm_id=101, item_id="synthetic-101", archived=False)],
    )
    snapshot["sha256"] = digest(snapshot)
    _atomic(authority.snapshot_path, snapshot)
    return receipt


def common_count(f, table):
    with f.store.registry.session(
        "operational", mode="ro", operation="fixture_assert"
    ) as c:
        return c.execute("SELECT count(*) FROM " + table).fetchone()[0]


def drain_audit(store):
    """Service ticks may yield between prepare and confirm under load."""
    delivered = 0
    for _ in range(32):
        result = deliver_audit(store)
        delivered += result["delivered"]
        if not result["pending"]:
            return dict(result, delivered=delivered)
    raise AssertionError("fixture audit did not drain within 32 bounded ticks")


class SeparationTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"CLEANER_SERVICE_PROCESS": "1"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_outbox_atomic_independent_and_exact_replay(self):
        with fixture() as f:
            split(f)
            f.start()
            with f.worker() as (worker, _, __):
                worker.tick()
            self.assertEqual(len(f.fake.writes), 1)
            self.assertEqual(f.count("change_registry_facts"), 2)
            self.assertEqual(common_count(f, "change_registry_facts"), 0)
            self.assertEqual(audit_status(f.store)["pending"], 2)
            self.assertEqual(drain_audit(f.store)["delivered"], 2)
            self.assertEqual(common_count(f, "change_registry_facts"), 2)
            self.assertEqual(deliver_audit(f.store)["delivered"], 0)
            self.assertEqual(len(f.fake.writes), 1)

    def test_receiver_restore_lost_ack_reordered_and_conflicting_events(self):
        with fixture() as f:
            split(f)
            with f.store.registry.session(
                "operational", mode="ro", operation="fixture_backup"
            ) as c:
                backup = sqlite3.connect(f.root / "receiver-old.db")
                c.backup(backup)
                backup.close()
            f.start()
            with f.worker() as (w, _, __):
                w.tick()
            with f.store.read() as c:
                meta = dict(c.execute("SELECT * FROM cleaner_audit_source").fetchone())
                events = [
                    dict(r)
                    for r in c.execute(
                        "SELECT * FROM cleaner_audit_outbox ORDER BY sequence"
                    )
                ]
            with f.store.registry.session(
                "operational", mode="rw", operation="fixture_reorder"
            ) as c:
                c.execute("BEGIN IMMEDIATE")
                with self.assertRaisesRegex(CleanerError, "предыдущая"):
                    accept_event(
                        c,
                        stream_id=meta["stream_id"],
                        receiver_generation=meta["receiver_generation"],
                        event=events[1],
                    )
                c.rollback()

            def lost_ack(stage, event):
                if stage == "after_receiver_commit":
                    raise Crash()

            with self.assertRaises(Crash):
                deliver_audit(f.store, hook=lost_ack)
            self.assertEqual(drain_audit(f.store)["pending"], 0)
            with f.store.registry.session(
                "operational", mode="rw", operation="fixture_restore"
            ) as c:
                backup = sqlite3.connect(f.root / "receiver-old.db")
                backup.backup(c)
                backup.close()
            self.assertEqual(common_count(f, "change_registry_facts"), 0)
            self.assertEqual(drain_audit(f.store)["delivered"], 2)
            self.assertEqual(common_count(f, "change_registry_facts"), 2)
            with f.store.registry.session(
                "operational", mode="rw", operation="fixture_conflict"
            ) as c:
                c.execute("BEGIN IMMEDIATE")
                bad = dict(events[0], fingerprint="0" * 64)
                with self.assertRaises(CleanerError):
                    accept_event(
                        c,
                        stream_id=meta["stream_id"],
                        receiver_generation=meta["receiver_generation"],
                        event=bad,
                    )
                c.rollback()
            self.assertEqual(len(f.fake.writes), 1)

    def test_crash_boundaries_at_most_one_send(self):
        for boundary, expected in [
            ("before_commit", 0),
            ("after_commit", 0),
            ("after_network", 1),
            ("after_receipt", 1),
        ]:
            with self.subTest(boundary=boundary), fixture() as f:
                split(f)
                f.fake.mode = "timeout"
                f.start()

                def crash(stage, op):
                    if stage == boundary:
                        raise Crash()

                with self.assertRaises(Crash), f.worker(hook=crash) as (w, _, __):
                    w.tick()
                self.assertEqual(len(f.fake.writes), expected)
                f.clock.advance(400)
                if boundary == "before_commit":
                    with self.assertRaises(CleanerError):
                        with f.worker():
                            pass
                else:
                    CleanerReadback(f.app, f.source, generation="g1").tick()
                    deliver_audit(f.store)
                    operation = f.rows("cleaner_write_operations")[0]
                    self.assertEqual(operation["dispatch_count"], 1)
                    self.assertEqual(
                        operation["state"], "confirmed" if expected else "unresolved"
                    )
                self.assertEqual(len(f.fake.writes), expected)

    def test_pending_and_lost_response_rollback_preserves_ids_and_effect(self):
        with fixture() as f:
            split(f)
            f.fake.mode = "timeout"
            run = f.start()

            def crash(stage, op):
                if stage == "after_network":
                    raise Crash()

            with self.assertRaises(Crash), f.worker(hook=crash) as (w, _, __):
                w.tick()
            operation = f.rows("cleaner_write_operations")[0]
            f.clock.advance(400)
            # Rollback retains the ambiguous job and its immutable send marker.
            hold_fixture_rollback_window(f.store.registry.runtime_dir)
            receipt = rollback(
                f.store, f.guard, evidence="loopback rollback with accepted operation"
            )
            self.assertEqual(receipt["unresolved_operations"], 1)
            with self.assertRaises(CleanerError) as blocked:
                f.guard.activate(
                    account=f.account,
                    generation="g1",
                    evidence="premature legacy restart",
                )
            self.assertEqual(blocked.exception.code, "rollback_readback_required")
            self.assertTrue(f.guard._load()["hold"])
            self.assertEqual(
                f.rows("cleaner_write_operations")[0]["operation_id"],
                operation["operation_id"],
            )
            result = CleanerReadback(f.app, f.source, generation="g1").tick()
            self.assertEqual(result["state"], "confirmed")
            self.assertEqual(len(f.fake.writes), 1)
            self.assertEqual(f.rows("cleaner_runs")[0]["run_id"], run)
            self.assertEqual(f.count("change_registry_facts"), 2)

    def test_import_preexisting_history_stale_shadow_and_newer_marker(self):
        with fixture() as f:
            f.start()
            with f.worker() as (w, _, __):
                w.tick()
            r = shadow_import(f.store, f.guard, evidence="history")
            with f.store.transaction() as c:
                c.execute("UPDATE cleaner_settings SET cursor=cursor+1")
            with self.assertRaises(CleanerError):
                cutover(
                    f.store,
                    f.guard,
                    evidence="stale",
                    expected_shadow_digest=r["digest"],
                )
            r = shadow_import(f.store, f.guard, evidence="fresh")
            cutover(
                f.store, f.guard, evidence="fresh", expected_shadow_digest=r["digest"]
            )
            self.assertEqual(drain_audit(f.store)["pending"], 0)
            self.assertEqual(common_count(f, "change_registry_facts"), 2)
            state = f.guard._load()
            state["seals"]["lost-operation"] = dict(target="11:101", digest="missing")
            f.guard._save(state)
            with self.assertRaises(CleanerError):
                f.guard.activate(
                    account=f.account, generation="g1", evidence="old copy"
                )
            self.assertTrue(f.guard._load()["hold"])

    def test_incomplete_item_set_rolls_back_receipt_and_preparation(self):
        with fixture() as f:
            split(f)
            f.start()
            with f.worker() as (w, _, __):
                w.tick()
            with f.store.read() as c:
                meta = dict(c.execute("SELECT * FROM cleaner_audit_source").fetchone())
                event = dict(
                    c.execute(
                        "SELECT * FROM cleaner_audit_outbox ORDER BY sequence LIMIT 1"
                    ).fetchone()
                )
            payload = json.loads(event["payload"])
            payload["item_ids"] = payload["item_ids"][:1]
            from packages.contracts.search_cluster_cleaner import canonical

            event.update(
                payload=canonical(payload),
                fingerprint=digest(dict(kind=event["kind"], payload=payload)),
            )
            with f.store.registry.session(
                "operational", mode="rw", operation="fixture_missing_item"
            ) as c:
                c.execute("BEGIN IMMEDIATE")
                with self.assertRaises(CleanerError):
                    accept_event(
                        c,
                        stream_id=meta["stream_id"],
                        receiver_generation=meta["receiver_generation"],
                        event=event,
                    )
                c.rollback()
            self.assertEqual(common_count(f, "change_registry_operations"), 0)
            self.assertEqual(common_count(f, "cleaner_audit_inbox"), 0)
            self.assertEqual(drain_audit(f.store)["pending"], 0)

    def test_pending_budget_does_not_prevent_accepted_readback(self):
        with fixture() as f:
            split(f)
            f.start()

            def crash(stage, op):
                if stage == "after_network":
                    raise Crash()

            with self.assertRaises(Crash), f.worker(hook=crash) as (w, _, __):
                w.tick()
            f.clock.advance(400)
            with patch(
                "packages.application.search_cluster_cleaner_audit_transport.MAX_PENDING",
                1,
            ):
                result = CleanerReadback(f.app, f.source, generation="g1").tick()
            self.assertEqual(result["state"], "confirmed")
            self.assertEqual(audit_status(f.store)["pending"], 2)
            self.assertEqual(len(f.fake.writes), 1)

    def test_rollback_pin_serializes_concurrent_ui_acceptance(self):
        import threading
        from packages.application import search_cluster_cleaner_migration as migration

        with fixture() as f:
            split(f)
            accepted = []
            errors = []
            threads = []
            original = migration._copy_cleaner

            def intercept(source, target, **kwargs):
                def submit():
                    try:
                        accepted.append(f.start())
                    except BaseException as exc:
                        errors.append(exc)

                thread = threading.Thread(target=submit)
                threads.append(thread)
                thread.start()
                time.sleep(0.05)
                self.assertFalse(accepted)
                original(source, target, **kwargs)

            hold_fixture_rollback_window(f.store.registry.runtime_dir)
            with patch.object(migration, "_copy_cleaner", side_effect=intercept):
                rollback(f.store, f.guard, evidence="concurrent acceptance")
            threads[0].join(3)
            self.assertFalse(errors)
            self.assertEqual(len(accepted), 1)
            self.assertFalse(f.store.separated)
            self.assertEqual(f.rows("cleaner_runs")[0]["run_id"], accepted[0])

    def test_live_generation_fence_does_not_wait_for_delivery_tick(self):
        with fixture() as f:
            split(f)
            with f.store.registry.session(
                "operational", mode="rw", operation="fixture_wrong_generation"
            ) as c:
                c.execute("UPDATE cleaner_audit_receiver SET generation='different'")
                c.commit()
            f.start()
            with f.worker() as (w, _, __):
                w.tick()
            self.assertEqual(len(f.fake.writes), 0)
            self.assertEqual(f.count("cleaner_audit_outbox"), 0)

    def test_generation_mismatch_blocks_new_send_but_keeps_history(self):
        with fixture() as f:
            split(f)
            with f.store.registry.session(
                "operational", mode="rw", operation="fixture_wrong_generation"
            ) as c:
                c.execute("UPDATE cleaner_audit_receiver SET generation='different'")
                c.commit()
            with self.assertRaises(CleanerError):
                deliver_audit(f.store)
            self.assertEqual(
                audit_status(f.store)["hold_reason"], "audit_generation_mismatch"
            )
            f.start()
            with f.worker() as (w, _, __):
                w.tick()
            self.assertEqual(len(f.fake.writes), 0)
            self.assertEqual(f.count("cleaner_write_operations"), 0)
            self.assertEqual(f.rows("cleaner_runs")[0]["state"], "queued")


if __name__ == "__main__":
    unittest.main(verbosity=2)
