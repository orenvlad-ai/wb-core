#!/usr/bin/env python3
"""Deterministic smoke coverage for the unified warehouse recovery policy."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.application.registry_upload_db_backed_runtime import (  # noqa: E402
    RegistryUploadDbBackedRuntime,
)
from packages.application.warehouse_functional import (  # noqa: E402
    enqueue_warehouse_targeted_recalculation,
)
from apps.warehouse_recovery_policy_canary import (  # noqa: E402
    plan_fingerprint as canary_fingerprint,
    run as run_canary,
)
from packages.application.warehouse_recovery_policy import (  # noqa: E402
    BeforeImageQuery,
    OPERATION_POLICIES,
    RecoveryPolicyError,
    RecoverySelection,
    RecoveryState,
    RecoveryTier,
    T3_MIGRATION_ALLOWLIST,
    WarehouseRecoveryRegistry,
    capture_before_images,
    registered_policy_table,
    select_recovery_tier,
)


class WarehouseRecoveryPolicySmoke(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.runtime_dir = Path(self.temporary.name) / "state"
        self.runtime_dir.mkdir(parents=True)
        self.runtime = RegistryUploadDbBackedRuntime(runtime_dir=self.runtime_dir)
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE bounded_rows(
                    row_id TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    untouched TEXT NOT NULL
                );
                INSERT INTO bounded_rows VALUES('target','before','stable');
                INSERT INTO bounded_rows VALUES('other','same','stable');
                CREATE TABLE bounded_blobs(
                    row_id TEXT PRIMARY KEY,
                    payload BLOB NOT NULL
                );
                INSERT INTO bounded_blobs VALUES('blob-target',X'000102FF');
                CREATE TABLE sheet_vitrina_v1_warehouse_functional_versions(
                    version_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    source_blob BLOB
                );
                INSERT INTO sheet_vitrina_v1_warehouse_functional_versions
                VALUES('v1','2026-07-26T00:00:00Z',X'000102FF');
                CREATE TABLE sheet_vitrina_v1_calculation_parameter_versions(
                    version_id TEXT PRIMARY KEY,
                    rates_json TEXT NOT NULL
                );
                INSERT INTO sheet_vitrina_v1_calculation_parameter_versions
                VALUES('p1','{}');
                CREATE TABLE sheet_vitrina_v1_warehouse_wb_sync_status(
                    slot INTEGER PRIMARY KEY,
                    last_attempt_at TEXT,
                    last_success_at TEXT,
                    last_error TEXT,
                    active_version_id TEXT,
                    updated_at TEXT
                );
                INSERT INTO sheet_vitrina_v1_warehouse_wb_sync_status
                VALUES(1,'2026-07-26T00:00:00Z','2026-07-26T00:00:00Z',NULL,'v1','2026-07-26T00:00:00Z');
                CREATE TABLE wb_finance_weekly_raw_rows(
                    raw_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL
                );
                INSERT INTO wb_finance_weekly_raw_rows VALUES('raw-1','{"secret":"raw"}');
                """
            )
            conn.commit()
        self.registry = WarehouseRecoveryRegistry(
            runtime_dir=self.runtime_dir,
            db_path=self.runtime.db_path,
            operational_reserve_bytes=0,
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_wide_snapshot_copy_does_not_buffer_the_whole_batch(self) -> None:
        import tracemalloc
        table = "sheet_vitrina_v1_ready_snapshots"
        size = 128 * 1024
        with closing(sqlite3.connect(self.runtime.db_path)) as source, source:
            source.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY, plan_json TEXT)")
            source.executemany(f"INSERT INTO {table} VALUES(?, ?)", ((i, 'x'*size) for i in range(96)))
        destination = Path(self.temporary.name) / "wide.sqlite"
        tracemalloc.start()
        try:
            result = self.registry.write_disposable_domain_checkpoint(destination, purpose="wide")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        # The table is 12 MiB. Include room for two 1 MiB file hashing buffers.
        self.assertLess(peak, 6 * 1024 * 1024)
        self.assertGreater(result['read_bytes'], 96 * size)
        with closing(sqlite3.connect(destination)) as copy:
            self.assertEqual(copy.execute(f"SELECT count(*),sum(length(plan_json)) FROM {table}").fetchone(),
                             (96, 96 * size))

    def test_disposable_checkpoint_keeps_one_read_snapshot_during_writes(self) -> None:
        destination = Path(self.temporary.name) / "candidate.sqlite"
        table = "sheet_vitrina_v1_warehouse_functional_versions"
        write_checkpoint = self.registry._write_domain_checkpoint

        def write_after_inventory(**options):
            with closing(sqlite3.connect(self.runtime.db_path)) as writer:
                writer.execute(f"UPDATE {table} SET version_id='v2' WHERE version_id='v1'")
                writer.commit()
            return write_checkpoint(**options)

        with patch.object(self.registry, "_write_domain_checkpoint", side_effect=write_after_inventory):
            self.registry.write_disposable_domain_checkpoint(destination, purpose="concurrent_read")
        with closing(sqlite3.connect(destination)) as copy:
            self.assertEqual(copy.execute(f"SELECT version_id FROM {table}").fetchall(), [("v1",)])
            self.assertIsNone(copy.execute(
                "SELECT name FROM sqlite_schema WHERE name='wb_finance_weekly_raw_rows'"
            ).fetchone())
        with closing(sqlite3.connect(self.runtime.db_path)) as original:
            self.assertEqual(original.execute(f"SELECT version_id FROM {table}").fetchall(), [("v2",)])

    def test_policy_table_is_total_and_fail_closed(self) -> None:
        table = registered_policy_table()
        self.assertEqual(len(table), len(OPERATION_POLICIES))
        self.assertEqual(
            {item["mutation_kind"] for item in table},
            set(OPERATION_POLICIES),
        )
        for item in table:
            self.assertEqual(
                len(
                    {
                        select_recovery_tier(
                            mutation_kind=item["mutation_kind"],
                            closure_kind=item["closure_kinds"][0],
                            would_change=True,
                            migration_id=(
                                next(iter(T3_MIGRATION_ALLOWLIST))
                                if item["tier"] == "T3"
                                else ""
                            ),
                        ).tier
                    }
                )
                if item["enabled"]
                else 0,
                1 if item["enabled"] else 0,
            )
        with self.assertRaises(RecoveryPolicyError):
            select_recovery_tier(
                mutation_kind="new_unclassified_command",
                closure_kind="sku_date",
                would_change=True,
            )
        with self.assertRaises(RecoveryPolicyError):
            select_recovery_tier(
                mutation_kind="legacy_invoice_recovery",
                closure_kind="shipment",
                would_change=True,
            )
        inventory = select_recovery_tier(
            mutation_kind="ff_inventory_reconciliation",
            closure_kind="sku_date",
            would_change=True,
        )
        self.assertEqual(inventory.tier, RecoveryTier.T1)
        self.assertEqual(inventory.reason, "policy:ff_inventory_reconciliation:T1")

    def test_t0_noop_creates_zero_recovery_state_or_bytes(self) -> None:
        isolated = Path(self.temporary.name) / "noop-only"
        db = isolated / "registry_upload_runtime.sqlite3"
        policy = WarehouseRecoveryRegistry(
            runtime_dir=isolated,
            db_path=db,
            operational_reserve_bytes=0,
        )
        result = policy.plan_noop(
            mutation_kind="supplier_cost_queue_replay",
            closure_kind="shipment",
            plan_fingerprint="sha256:noop",
            scope={"shipment_ids": ["S1"]},
        )
        self.assertEqual(result["tier"], "T0")
        self.assertEqual(result["planned_bytes"], 0)
        self.assertEqual(result["actual_bytes"], 0)
        self.assertEqual(result["read_bytes"], 0)
        self.assertFalse(isolated.exists())

    def test_t1_exact_before_image_retain_and_idempotent_rollback(self) -> None:
        images, read_bytes = capture_before_images(
            self.runtime.db_path,
            [
                BeforeImageQuery(
                    table="bounded_rows",
                    query="SELECT * FROM bounded_rows WHERE row_id=?",
                    parameters=("target",),
                    key_columns=("row_id",),
                )
            ],
        )
        images[0]["after"] = {
            "row_id": "target",
            "value": "after",
            "untouched": "stable",
        }
        prepared = self.registry.prepare_t1(
            mutation_kind="supplier_cost_queue_replay",
            closure_kind="shipment",
            plan_fingerprint="sha256:t1",
            scope={"shipment_ids": ["S1"], "nm_ids": [1]},
            before_images=images,
            source_digest="sha256:source",
            non_target_digest="sha256:non-target",
            read_bytes=read_bytes,
        )
        self.assertEqual(prepared["tier"], "T1")
        self.assertEqual(prepared["lifecycle"], "verified")
        self.assertGreater(prepared["actual_bytes"], 0)
        self.assertFalse(
            list((self.runtime_dir / "warehouse-recovery").rglob("*"))
            if (self.runtime_dir / "warehouse-recovery").exists()
            else []
        )
        self.registry.begin_mutation(
            prepared["operation_id"],
            expected_source_digest="sha256:source",
        )
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            conn.execute(
                "UPDATE bounded_rows SET value='after' WHERE row_id='target'"
            )
            conn.commit()
        retained = self.registry.retain(
            prepared["operation_id"],
            after_digest="sha256:after",
            non_target_digest="sha256:non-target",
        )
        self.assertEqual(retained["lifecycle"], "retained")
        rolled_back = self.registry.rollback_t1(
            prepared["operation_id"],
            reason="smoke",
        )
        self.assertEqual(rolled_back["lifecycle"], "rolled_back")
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            target = conn.execute(
                "SELECT value,untouched FROM bounded_rows WHERE row_id='target'"
            ).fetchone()
            other = conn.execute(
                "SELECT value,untouched FROM bounded_rows WHERE row_id='other'"
            ).fetchone()
        self.assertEqual(target, ("before", "stable"))
        self.assertEqual(other, ("same", "stable"))

    def test_commission_queue_repeat_is_true_t0_noop(self) -> None:
        first = enqueue_warehouse_targeted_recalculation(
            runtime=self.runtime,
            stable_source_id="supplier_shipment:commission-regression",
            source_revision="sha256:commission-v1",
            effective_date="2026-07-26",
            affected_nm_ids=[1001],
            requested_at="2026-07-26T01:00:00Z",
        )
        self.assertEqual(first["recovery_policy"]["tier"], "T1")
        self.assertEqual(first["recovery_policy"]["lifecycle"], "retained")
        operation_count = len(self.registry.list_operations(limit=100))
        second = enqueue_warehouse_targeted_recalculation(
            runtime=self.runtime,
            stable_source_id="supplier_shipment:commission-regression",
            source_revision="sha256:commission-v1",
            effective_date="2026-07-26",
            affected_nm_ids=[1001],
            requested_at="2026-07-26T02:00:00Z",
        )
        self.assertEqual(second["recovery_policy"]["tier"], "T0")
        self.assertEqual(second["recovery_policy"]["actual_bytes"], 0)
        self.assertEqual(second["recovery_policy"]["read_bytes"], 0)
        self.assertEqual(second["requested_at"], "2026-07-26T01:00:00Z")
        self.assertEqual(
            len(self.registry.list_operations(limit=100)),
            operation_count,
        )

    def test_bounded_capture_rejects_finance_raw(self) -> None:
        with self.assertRaises(RecoveryPolicyError):
            capture_before_images(
                self.runtime.db_path,
                [
                    BeforeImageQuery(
                        table="wb_finance_weekly_raw_rows",
                        query="SELECT * FROM wb_finance_weekly_raw_rows",
                        key_columns=("raw_id",),
                    )
                ],
            )

    def test_t1_blob_before_image_is_byte_exact(self) -> None:
        images, _ = capture_before_images(
            self.runtime.db_path,
            [
                BeforeImageQuery(
                    table="bounded_blobs",
                    query="SELECT * FROM bounded_blobs WHERE row_id=?",
                    parameters=("blob-target",),
                    key_columns=("row_id",),
                )
            ],
        )
        images[0]["after"] = {
            "row_id": "blob-target",
            "payload": b"\x10\x11\x12",
        }
        operation = self.registry.prepare_t1(
            mutation_kind="ff_ledger_operation",
            closure_kind="document",
            plan_fingerprint="sha256:blob-undo",
            scope={"row_id": "blob-target"},
            before_images=images,
        )
        self.registry.begin_mutation(operation["operation_id"])
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            conn.execute(
                "UPDATE bounded_blobs SET payload=? WHERE row_id='blob-target'",
                (sqlite3.Binary(b"\x10\x11\x12"),),
            )
            conn.commit()
        self.registry.retain(
            operation["operation_id"],
            after_digest="sha256:blob-after",
        )
        self.registry.rollback_t1(operation["operation_id"], reason="blob-smoke")
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            restored = conn.execute(
                "SELECT payload FROM bounded_blobs WHERE row_id='blob-target'"
            ).fetchone()[0]
        self.assertEqual(restored, b"\x00\x01\x02\xff")

    def test_production_canary_is_business_safe_and_terminal(self) -> None:
        deployed_sha = "a" * 40
        legacy_backup = self.runtime_dir / "backups" / "legacy.sqlite3"
        legacy_backup.parent.mkdir(parents=True)
        legacy_backup.write_bytes(b"pre-policy-backup")
        os.utime(legacy_backup, (1, 1))
        before = self.registry.domain_content_digest()
        result = run_canary(
            runtime_dir=self.runtime_dir,
            deployed_sha=deployed_sha,
            apply=True,
            confirm=canary_fingerprint(deployed_sha),
        )
        after = self.registry.domain_content_digest()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["noop"]["tier"], "T0")
        self.assertEqual(result["bounded_replay"]["lifecycle"], "rolled_back")
        self.assertEqual(
            result["bounded_replay"]["scope"]["deployed_sha"],
            deployed_sha,
        )
        self.assertEqual(
            result["wide_domain_publication"]["lifecycle"],
            "retained",
        )
        self.assertEqual(
            result["wide_domain_publication"]["scope"]["deployed_sha"],
            deployed_sha,
        )
        self.assertEqual(result["orphan_scanner"]["status"], "clean")
        self.assertEqual(
            result["orphan_scanner"]["pre_policy_legacy_count"],
            1,
        )
        self.assertEqual(before["digest"], after["digest"])

    def test_t2_filtered_checkpoint_excludes_finance_raw(self) -> None:
        result = self.registry.prepare_t2(
            mutation_kind="hourly_warehouse_sync",
            plan_fingerprint="sha256:t2",
            scope={"warehouse_domain": "all"},
            source_digest="sha256:source",
            non_target_digest="sha256:non-target",
            source_watermarks={"functional_version_id": "v1", "event_cursor": 0},
            schema_revision="smoke-v1",
        )
        self.assertEqual(result["tier"], "T2")
        self.assertEqual(result["lifecycle"], "verified")
        self.assertGreaterEqual(result["planned_bytes"], result["actual_bytes"])
        checkpoint = next(
            Path(item["path"])
            for item in result["artifacts"]
            if item["artifact_kind"] == "domain_checkpoint"
        )
        with closing(
            sqlite3.connect(f"file:{checkpoint}?mode=ro", uri=True)
        ) as conn:
            conn.execute("PRAGMA query_only=ON")
            tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            metadata = conn.execute(
                "SELECT source_watermarks_json FROM recovery_checkpoint_metadata"
            ).fetchone()
        self.assertIn(
            "sheet_vitrina_v1_warehouse_functional_versions", tables
        )
        self.assertIn(
            "sheet_vitrina_v1_calculation_parameter_versions", tables
        )
        self.assertNotIn("wb_finance_weekly_raw_rows", tables)
        self.assertEqual(
            json.loads(metadata[0])["functional_version_id"],
            "v1",
        )

    def test_t2_rollback_restores_domain_and_removes_new_tables(self) -> None:
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            conn.execute(
                "CREATE INDEX t2_smoke_functional_created "
                "ON sheet_vitrina_v1_warehouse_functional_versions(created_at)"
            )
            conn.commit()
        prepared = self.registry.prepare_t2(
            mutation_kind="manual_warehouse_sync",
            plan_fingerprint="sha256:t2-rollback",
            scope={"warehouse_domain": "rollback"},
            source_digest="sha256:source",
            non_target_digest="sha256:non-target",
            source_watermarks={"functional_version_id": "v1"},
            schema_revision="smoke-v1",
        )
        self.registry.begin_mutation(prepared["operation_id"])
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            conn.execute(
                "UPDATE sheet_vitrina_v1_warehouse_functional_versions "
                "SET created_at='changed' WHERE version_id='v1'"
            )
            conn.execute(
                "CREATE TABLE sheet_vitrina_v1_warehouse_created_by_publish("
                "id INTEGER PRIMARY KEY)"
            )
            conn.execute(
                "ALTER TABLE sheet_vitrina_v1_warehouse_functional_versions "
                "ADD COLUMN leaked_publication_column TEXT"
            )
            conn.execute("DROP INDEX t2_smoke_functional_created")
            conn.execute(
                "INSERT INTO sheet_vitrina_v1_warehouse_created_by_publish VALUES(1)"
            )
            conn.commit()
        self.registry.fail_recoverable(
            prepared["operation_id"],
            error="synthetic post-write failure",
            next_action="rollback_t2",
        )
        rolled_back = self.registry.rollback_t2(
            prepared["operation_id"],
            reason="smoke",
        )
        self.assertEqual(rolled_back["lifecycle"], "rolled_back")
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT created_at FROM "
                    "sheet_vitrina_v1_warehouse_functional_versions "
                    "WHERE version_id='v1'"
                ).fetchone()[0],
                "2026-07-26T00:00:00Z",
            )
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='sheet_vitrina_v1_warehouse_created_by_publish'"
                ).fetchone()
            )
            columns = {
                str(row[1])
                for row in conn.execute(
                    "PRAGMA table_info("
                    "sheet_vitrina_v1_warehouse_functional_versions)"
                )
            }
            self.assertNotIn("leaked_publication_column", columns)
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' "
                    "AND name='t2_smoke_functional_created'"
                ).fetchone()
            )

    def test_t3_requires_explicit_allowlist(self) -> None:
        with self.assertRaises(RecoveryPolicyError):
            select_recovery_tier(
                mutation_kind="schema_migration",
                closure_kind="full_store",
                would_change=True,
                migration_id="operator-free-form",
            )
        selected = select_recovery_tier(
            mutation_kind="schema_migration",
            closure_kind="full_store",
            would_change=True,
            migration_id="warehouse_recovery_registry_schema_v1",
        )
        self.assertEqual(selected.tier, RecoveryTier.T3)

        destination = (
            self.registry.recovery_root / "allowlisted-t3-smoke.sqlite3"
        )
        prepared = self.registry.prepare_t3(
            runtime=self.runtime,
            mutation_kind="schema_migration",
            migration_id="warehouse_recovery_registry_schema_v1",
            plan_fingerprint="sha256:t3-allowlisted",
            scope={"migration_id": "warehouse_recovery_registry_schema_v1"},
            destination=destination,
        )
        self.assertEqual(prepared["tier"], "T3")
        self.assertEqual(prepared["lifecycle"], "verified")
        self.assertTrue(destination.is_file())
        self.registry.begin_mutation(prepared["operation_id"])
        retained = self.registry.retain(
            prepared["operation_id"],
            after_digest="sha256:t3-smoke-after",
        )
        self.assertEqual(retained["lifecycle"], "retained")
        self.assertEqual(self.registry.scan_orphans()["status"], "clean")

    def test_fault_after_transition_restarts_to_verified(self) -> None:
        raised = {"done": False}

        def fail_once(_: str, boundary: str) -> None:
            if boundary == "after_transition:reserved" and not raised["done"]:
                raised["done"] = True
                raise RuntimeError("fault-after-reserved")

        images = [
            {
                "table": "bounded_rows",
                "key": {"row_id": "target"},
                "before": {
                    "row_id": "target",
                    "value": "before",
                    "untouched": "stable",
                },
                "after": {
                    "row_id": "target",
                    "value": "after",
                    "untouched": "stable",
                },
            }
        ]
        faulting = WarehouseRecoveryRegistry(
            runtime_dir=self.runtime_dir,
            db_path=self.runtime.db_path,
            operational_reserve_bytes=0,
            fault_injector=fail_once,
        )
        with self.assertRaisesRegex(RuntimeError, "fault-after-reserved"):
            faulting.prepare_t1(
                mutation_kind="warehouse_archival_estimate",
                closure_kind="sku_date",
                plan_fingerprint="sha256:fault",
                scope={"nm_ids": [1]},
                before_images=images,
            )
        failed = faulting.list_operations(limit=10)[0]
        self.assertEqual(failed["lifecycle"], "failed_recoverable")
        resumed = self.registry.prepare_t1(
            mutation_kind="warehouse_archival_estimate",
            closure_kind="sku_date",
            plan_fingerprint="sha256:fault",
            scope={"nm_ids": [1]},
            before_images=images,
        )
        self.assertEqual(resumed["lifecycle"], "verified")
        repeated = self.registry.prepare_t1(
            mutation_kind="warehouse_archival_estimate",
            closure_kind="sku_date",
            plan_fingerprint="sha256:fault",
            scope={"nm_ids": [1]},
            before_images=images,
        )
        self.assertEqual(repeated["operation_id"], resumed["operation_id"])
        self.assertEqual(
            len(
                [
                    item
                    for item in repeated["artifacts"]
                    if item["artifact_kind"] == "undo"
                ]
            ),
            1,
        )

    def test_all_t1_and_t2_fault_boundaries_restart_to_terminal(self) -> None:
        t1_boundaries = (
            "after_transition:planned",
            "after_capacity_reservation",
            "after_transition:reserved",
            "after_transition:writing",
            "before_undo_write",
            "after_undo_write",
            "after_transition:verified",
            "before_business_mutation",
            "after_transition:mutation_running",
            "after_business_mutation",
            "after_transition:retained",
        )
        for index, boundary in enumerate(t1_boundaries):
            row_id = f"fault-{index}"
            with closing(sqlite3.connect(self.runtime.db_path)) as conn:
                conn.execute(
                    "INSERT INTO bounded_rows VALUES(?,?,?)",
                    (row_id, "before", "stable"),
                )
                conn.commit()
            raised = {"done": False}

            def fail_once(_: str, current: str) -> None:
                if current == boundary and not raised["done"]:
                    raised["done"] = True
                    raise RuntimeError("fault:" + boundary)

            faulting = WarehouseRecoveryRegistry(
                runtime_dir=self.runtime_dir,
                db_path=self.runtime.db_path,
                operational_reserve_bytes=0,
                fault_injector=fail_once,
            )
            fingerprint = f"sha256:t1-boundary-{index}"
            image = {
                "table": "bounded_rows",
                "key": {"row_id": row_id},
                "before": {
                    "row_id": row_id,
                    "value": "before",
                    "untouched": "stable",
                },
                "after": {
                    "row_id": row_id,
                    "value": "after",
                    "untouched": "stable",
                },
            }
            try:
                operation = faulting.prepare_t1(
                    mutation_kind="supplier_cost_queue_replay",
                    closure_kind="shipment",
                    plan_fingerprint=fingerprint,
                    scope={"row_id": row_id},
                    before_images=[image],
                )
                operation = faulting.begin_mutation(operation["operation_id"])
                with closing(sqlite3.connect(self.runtime.db_path)) as conn:
                    conn.execute(
                        "UPDATE bounded_rows SET value='after' WHERE row_id=?",
                        (row_id,),
                    )
                    conn.commit()
                faulting.retain(
                    operation["operation_id"],
                    after_digest="sha256:after",
                )
            except RuntimeError as exc:
                self.assertEqual(str(exc), "fault:" + boundary)
            self.assertTrue(raised["done"], boundary)

            resumed = self.registry.prepare_t1(
                mutation_kind="supplier_cost_queue_replay",
                closure_kind="shipment",
                plan_fingerprint=fingerprint,
                scope={"row_id": row_id},
                before_images=[image],
            )
            if resumed["lifecycle"] == RecoveryState.VERIFIED.value:
                resumed = self.registry.begin_mutation(resumed["operation_id"])
            if resumed["lifecycle"] == RecoveryState.MUTATION_RUNNING.value:
                with closing(sqlite3.connect(self.runtime.db_path)) as conn:
                    conn.execute(
                        "UPDATE bounded_rows SET value='after' WHERE row_id=?",
                        (row_id,),
                    )
                    conn.commit()
                resumed = self.registry.retain(
                    resumed["operation_id"],
                    after_digest="sha256:after",
                )
            self.assertEqual(resumed["lifecycle"], RecoveryState.RETAINED.value)

        t2_boundaries = (
            "after_transition:planned",
            "after_capacity_reservation",
            "after_transition:reserved",
            "after_transition:writing",
            "before_checkpoint_write",
            "after_checkpoint_fsync",
            "after_manifest_rename",
            "after_transition:verified",
        )
        for index, boundary in enumerate(t2_boundaries):
            raised = {"done": False}

            def fail_once(_: str, current: str) -> None:
                if current == boundary and not raised["done"]:
                    raised["done"] = True
                    raise RuntimeError("fault:" + boundary)

            fingerprint = f"sha256:t2-boundary-{index}"
            faulting = WarehouseRecoveryRegistry(
                runtime_dir=self.runtime_dir,
                db_path=self.runtime.db_path,
                operational_reserve_bytes=0,
                fault_injector=fail_once,
            )
            try:
                faulting.prepare_t2(
                    mutation_kind="hourly_warehouse_sync",
                    plan_fingerprint=fingerprint,
                    scope={"boundary": boundary},
                    source_digest="sha256:source",
                    non_target_digest="sha256:non-target",
                    source_watermarks={"boundary": boundary},
                    schema_revision="smoke-v1",
                )
            except RuntimeError as exc:
                self.assertEqual(str(exc), "fault:" + boundary)
            self.assertTrue(raised["done"], boundary)
            resumed = self.registry.prepare_t2(
                mutation_kind="hourly_warehouse_sync",
                plan_fingerprint=fingerprint,
                scope={"boundary": boundary},
                source_digest="sha256:source",
                non_target_digest="sha256:non-target",
                source_watermarks={"boundary": boundary},
                schema_revision="smoke-v1",
            )
            self.assertEqual(resumed["lifecycle"], RecoveryState.VERIFIED.value)
            checkpoint = next(
                Path(item["path"])
                for item in resumed["artifacts"]
                if item["artifact_kind"] == "domain_checkpoint"
            )
            self.assertFalse(Path(str(checkpoint) + ".tmp").exists())

    def test_capacity_reservation_is_compare_and_set(self) -> None:
        self.registry.ensure_schema()
        selection = RecoverySelection(
            mutation_kind="supplier_cost_queue_replay",
            closure_kind="shipment",
            tier=RecoveryTier.T1,
            would_change=True,
            migration_id="",
            reason="smoke",
        )
        for operation_id in ("capacity-a", "capacity-b"):
            self.registry._create_operation(  # noqa: SLF001 - contract smoke
                operation_id=operation_id,
                selection=selection,
                plan_fingerprint="sha256:" + operation_id,
                scope={"operation_id": operation_id},
                planned_bytes=700,
                source_digest="",
                non_target_digest="",
                rollback_expires_at="2026-07-27T00:00:00Z",
            )

        class DiskUsage:
            total = 10_000
            used = 9_000
            free = 1_000

        def reserve(operation_id: str) -> str:
            self.registry._reserve_capacity(  # noqa: SLF001 - contract smoke
                operation_id=operation_id,
                required_bytes=700,
                target_root=self.runtime_dir,
            )
            return operation_id

        with patch(
            "packages.application.warehouse_recovery_policy.shutil.disk_usage",
            return_value=DiskUsage(),
        ):
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [
                    executor.submit(reserve, operation_id)
                    for operation_id in ("capacity-a", "capacity-b")
                ]
                successes = []
                failures = []
                for future in futures:
                    try:
                        successes.append(future.result())
                    except RecoveryPolicyError as exc:
                        failures.append(str(exc))
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertIn("capacity hard stop", failures[0])

    def test_capacity_expiry_low_watermark_and_post_write_stop(self) -> None:
        start = datetime(2026, 7, 1, tzinfo=timezone.utc)
        clock_value = {"now": start}
        policy = WarehouseRecoveryRegistry(
            runtime_dir=self.runtime_dir,
            db_path=self.runtime.db_path,
            operational_reserve_bytes=500,
            clock=lambda: clock_value["now"],
        )
        policy.ensure_schema()
        selection = RecoverySelection(
            mutation_kind="supplier_cost_queue_replay",
            closure_kind="shipment",
            tier=RecoveryTier.T1,
            would_change=True,
            migration_id="",
            reason="smoke",
        )
        policy._create_operation(  # noqa: SLF001
            operation_id="expired-capacity",
            selection=selection,
            plan_fingerprint="sha256:expired-capacity",
            scope={"test": "expiry"},
            planned_bytes=10,
            source_digest="",
            non_target_digest="",
            rollback_expires_at="2026-07-02T00:00:00Z",
        )

        class HealthyDisk:
            total = 10_000
            used = 8_000
            free = 2_000

        with patch(
            "packages.application.warehouse_recovery_policy.shutil.disk_usage",
            return_value=HealthyDisk(),
        ):
            policy._reserve_capacity(  # noqa: SLF001
                operation_id="expired-capacity",
                required_bytes=10,
                target_root=self.runtime_dir,
            )
        clock_value["now"] = start + timedelta(hours=7)

        class DegradedDisk:
            total = 10_000
            used = 9_250
            free = 750

        with patch(
            "packages.application.warehouse_recovery_policy.shutil.disk_usage",
            return_value=DegradedDisk(),
        ):
            status = policy.capacity_status()
        self.assertTrue(status["degraded"])
        self.assertFalse(status["hard_stop"])
        self.assertEqual(status["reserved_bytes"], 0)
        self.assertEqual(status["expired_reservation_count"], 1)
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT state FROM "
                    "sheet_vitrina_v1_recovery_capacity_reservations "
                    "WHERE operation_id='expired-capacity'"
                ).fetchone()[0],
                "active",
            )

        class PostWriteLowDisk:
            total = 10_000
            used = 9_600
            free = 400

        with patch(
            "packages.application.warehouse_recovery_policy.shutil.disk_usage",
            side_effect=[HealthyDisk(), PostWriteLowDisk()],
        ):
            with self.assertRaisesRegex(
                RecoveryPolicyError,
                "post-write reserve",
            ):
                policy.prepare_t1(
                    mutation_kind="supplier_cost_queue_replay",
                    closure_kind="shipment",
                    plan_fingerprint="sha256:post-write-stop",
                    scope={"test": "post-write"},
                    before_images=[
                        {
                            "table": "bounded_rows",
                            "key": {"row_id": "target"},
                            "before": {
                                "row_id": "target",
                                "value": "before",
                                "untouched": "stable",
                            },
                            "after": {
                                "row_id": "target",
                                "value": "after",
                                "untouched": "stable",
                            },
                        }
                    ],
                )

    def test_activated_extra_floor_is_native_for_status_projection_and_t2(self) -> None:
        self.registry.ensure_schema()
        self.registry._create_operation(  # noqa: SLF001 - exact reservation boundary
            operation_id="extra-floor",
            selection=RecoverySelection(
                mutation_kind="hourly_warehouse_sync",
                closure_kind="warehouse_domain",
                tier=RecoveryTier.T2,
                would_change=True,
                migration_id="",
                reason="smoke",
            ),
            plan_fingerprint="sha256:extra-floor",
            scope={"test": "extra-floor"},
            planned_bytes=101,
            source_digest="",
            non_target_digest="",
            rollback_expires_at="2026-07-27T00:00:00Z",
        )
        self.registry.checkpoint_root.mkdir(parents=True)
        floor = 8 * 1024**3
        with patch.object(self.registry, "_assert_recovery_placement", return_value=floor), patch(
            "packages.application.warehouse_recovery_policy.shutil.disk_usage",
            return_value=SimpleNamespace(free=floor + 100),
        ):
            with self.assertRaisesRegex(RecoveryPolicyError, "capacity hard stop"):
                self.registry._reserve_capacity(  # noqa: SLF001
                    operation_id="extra-floor", required_bytes=101,
                    target_root=self.registry.checkpoint_root,
                )
            reserved = self.registry._reserve_capacity(  # noqa: SLF001
                operation_id="extra-floor", required_bytes=100,
                target_root=self.registry.checkpoint_root,
            )
            self.assertEqual(reserved["operational_reserve_bytes"], floor)
        with patch.object(self.registry, "_assert_recovery_placement", return_value=floor), patch(
            "packages.application.warehouse_recovery_policy.shutil.disk_usage",
            return_value=SimpleNamespace(free=floor - 1),
        ):
            status = self.registry.capacity_status()
            self.assertEqual(status["hard_stop_watermark_bytes"], floor)
            self.assertTrue(status["t2_hard_stop"])
            projection = self.registry._retention_projection(  # noqa: SLF001
                retained_t2=[], candidate_ids=set(),
            )
            self.assertTrue(projection["hard_stop"])
            with self.assertRaisesRegex(RecoveryPolicyError, "post-write reserve"):
                self.registry._assert_post_write_reserve(  # noqa: SLF001
                    self.registry.checkpoint_root
                )

    def test_legacy_t2_floor_remains_four_gib(self) -> None:
        floor = 4 * 1024**3
        for free, stopped in ((floor - 1, True), (floor, False)):
            with patch(
                "packages.application.warehouse_recovery_policy.shutil.disk_usage",
                return_value=SimpleNamespace(free=free),
            ):
                status = self.registry.capacity_status()
            self.assertEqual(status["hard_stop_watermark_bytes"], floor)
            self.assertIs(status["t2_hard_stop"], stopped)

    def test_activated_extra_floor_applies_to_other_writer_on_same_device(self) -> None:
        self.registry.ensure_schema()
        self.registry.recovery_root.mkdir(parents=True)
        self.registry._create_operation(  # noqa: SLF001 - exact device boundary
            operation_id="extra-t1",
            selection=RecoverySelection(
                mutation_kind="supplier_cost_queue_replay",
                closure_kind="shipment",
                tier=RecoveryTier.T1,
                would_change=True,
                migration_id="",
                reason="smoke",
            ),
            plan_fingerprint="sha256:extra-t1",
            scope={"test": "extra-t1"},
            planned_bytes=1,
            source_digest="",
            non_target_digest="",
            rollback_expires_at="2026-07-27T00:00:00Z",
        )
        target = self.runtime_dir / "same-extra-device-t1"
        floor = 8 * 1024**3
        with patch.object(self.registry, "_assert_recovery_placement", return_value=floor), patch(
            "packages.application.warehouse_recovery_policy.shutil.disk_usage",
            return_value=SimpleNamespace(free=floor + 1),
        ):
            reservation = self.registry._reserve_capacity(  # noqa: SLF001
                operation_id="extra-t1", required_bytes=1, target_root=target,
            )
            self.assertEqual(reservation["operational_reserve_bytes"], floor)
        with patch.object(self.registry, "_assert_recovery_placement", return_value=floor), patch(
            "packages.application.warehouse_recovery_policy.shutil.disk_usage",
            return_value=SimpleNamespace(free=floor - 1),
        ):
            with self.assertRaisesRegex(RecoveryPolicyError, "post-write reserve"):
                self.registry._assert_post_write_reserve(target)  # noqa: SLF001

    def test_resumed_reservation_cannot_keep_old_four_gib_floor(self) -> None:
        self.registry.ensure_schema()
        self.registry._create_operation(  # noqa: SLF001 - migration resume guard
            operation_id="placement-drift",
            selection=RecoverySelection(
                mutation_kind="supplier_cost_queue_replay",
                closure_kind="shipment",
                tier=RecoveryTier.T1,
                would_change=True,
                migration_id="",
                reason="smoke",
            ),
            plan_fingerprint="sha256:placement-drift",
            scope={"test": "placement-drift"},
            planned_bytes=1,
            source_digest="",
            non_target_digest="",
            rollback_expires_at="2026-07-27T00:00:00Z",
        )
        self.registry.checkpoint_root.mkdir(parents=True)
        with patch(
            "packages.application.warehouse_recovery_policy.shutil.disk_usage",
            return_value=SimpleNamespace(free=9 * 1024**3),
        ):
            old = self.registry._reserve_capacity(  # noqa: SLF001
                operation_id="placement-drift", required_bytes=1,
                target_root=self.registry.checkpoint_root,
            )
            self.assertEqual(old["operational_reserve_bytes"], 4 * 1024**3)
            with patch.object(
                self.registry, "_assert_recovery_placement", return_value=8 * 1024**3
            ):
                with self.assertRaisesRegex(RecoveryPolicyError, "reserve drift"):
                    self.registry._reserve_capacity(  # noqa: SLF001
                        operation_id="placement-drift", required_bytes=1,
                        target_root=self.registry.checkpoint_root,
                    )

    def test_checkpoint_open_rechecks_activated_mount(self) -> None:
        checkpoint = self.registry.checkpoint_root / "guarded.sqlite3"
        temporary = checkpoint.with_name(checkpoint.name + ".tmp")
        with patch.object(
            self.registry, "_assert_recovery_placement",
            side_effect=RecoveryPolicyError("bind disappeared"),
        ):
            with self.assertRaisesRegex(RecoveryPolicyError, "bind disappeared"):
                self.registry._write_domain_checkpoint(  # noqa: SLF001
                    temporary=temporary, final=checkpoint, table_names=[],
                    operation_id="guarded", plan_fingerprint="sha256:guarded",
                    source_digest="", source_watermarks={}, schema_revision="",
                )
        self.assertFalse(temporary.exists())

    def test_checkpoint_fsync_rechecks_activated_mount_before_receipt(self) -> None:
        self.registry.checkpoint_root.mkdir(parents=True)
        checkpoint = self.registry.checkpoint_root / "fsync-guarded.sqlite3"
        temporary = checkpoint.with_name(checkpoint.name + ".tmp")
        with patch.object(
            self.registry, "_assert_recovery_placement",
            side_effect=[4 * 1024**3, RecoveryPolicyError("bind disappeared after fsync")],
        ) as guard:
            with self.assertRaisesRegex(RecoveryPolicyError, "after fsync"):
                self.registry._write_domain_checkpoint(  # noqa: SLF001
                    temporary=temporary, final=checkpoint,
                    table_names=["bounded_rows"],
                    operation_id="fsync-guarded",
                    plan_fingerprint="sha256:fsync-guarded",
                    source_digest="", source_watermarks={}, schema_revision="",
                )
        self.assertEqual(guard.call_count, 2)
        self.assertTrue(checkpoint.is_file())

    def test_orphan_scanner_covers_all_owned_file_families(self) -> None:
        root = self.runtime_dir / "warehouse-recovery" / "domain-checkpoints"
        root.mkdir(parents=True)
        suffixes = (
            ".sqlite3",
            ".sqlite3.zst",
            ".manifest.json",
            ".tmp",
            ".sqlite3-wal",
            ".sqlite3-shm",
            ".sqlite3-journal",
            ".undo.json",
        )
        for index, suffix in enumerate(suffixes):
            (root / f"orphan-{index}{suffix}").write_bytes(b"fixture")
        report = self.registry.scan_orphans()
        kinds = {item["kind"] for item in report["files"]}
        self.assertTrue(
            {"raw", "zst", "manifest", "temp", "wal", "shm", "journal", "undo"}
            <= kinds
        )
        self.assertEqual(report["orphan_count"], len(suffixes))
        foreign = root / "operator-note.txt"
        foreign.write_text("do not classify", encoding="utf-8")
        report = self.registry.scan_orphans()
        self.assertIn(str(foreign.resolve()), report["foreign_non_target_paths"])
        self.assertNotIn(str(foreign.resolve()), report["unclassified_paths"])

    def test_orphan_scanner_separates_pre_policy_backup_baseline(self) -> None:
        activation = datetime(2026, 7, 26, 18, 43, 50, tzinfo=timezone.utc)
        backups = self.runtime_dir / "backups"
        backups.mkdir()
        legacy = backups / "legacy-pre-policy.sqlite3"
        legacy.write_bytes(b"legacy")
        before_activation = (activation - timedelta(seconds=1)).timestamp()
        os.utime(legacy, (before_activation, before_activation))
        policy = WarehouseRecoveryRegistry(
            runtime_dir=self.runtime_dir,
            db_path=self.runtime.db_path,
            operational_reserve_bytes=0,
            clock=lambda: activation,
        )
        policy.prepare_t1(
            mutation_kind="supplier_cost_queue_replay",
            closure_kind="shipment",
            plan_fingerprint="sha256:activation-boundary",
            scope={"shipment_id": "baseline"},
            before_images=[
                {
                    "table": "bounded_rows",
                    "key": {"row_id": "target"},
                    "before": {
                        "row_id": "target",
                        "value": "before",
                        "untouched": "stable",
                    },
                    "after": {
                        "row_id": "target",
                        "value": "after",
                        "untouched": "stable",
                    },
                }
            ],
        )
        report = policy.scan_orphans()
        self.assertEqual(report["status"], "clean")
        self.assertEqual(
            report["pre_policy_legacy_paths"],
            [str(legacy.resolve())],
        )
        self.assertEqual(
            report["policy_activation_at"],
            "2026-07-26T18:43:50.000000Z",
        )

        new_or_touched = backups / "post-policy.sqlite3-wal"
        new_or_touched.write_bytes(b"new")
        after_activation = (activation + timedelta(seconds=1)).timestamp()
        os.utime(new_or_touched, (after_activation, after_activation))
        report = policy.scan_orphans()
        self.assertEqual(report["status"], "attention_required")
        self.assertIn(
            str(new_or_touched.resolve()),
            report["unclassified_paths"],
        )

        os.utime(legacy, (after_activation, after_activation))
        report = policy.scan_orphans()
        self.assertIn(str(legacy.resolve()), report["unclassified_paths"])

    def test_scanner_trusts_only_terminal_sanitation_archive_audit(self) -> None:
        activation = datetime(2026, 7, 26, 18, 43, 50, tzinfo=timezone.utc)
        backups = self.runtime_dir / "backups"
        backups.mkdir()
        policy = WarehouseRecoveryRegistry(
            runtime_dir=self.runtime_dir,
            db_path=self.runtime.db_path,
            operational_reserve_bytes=0,
            clock=lambda: activation,
        )
        policy.prepare_t1(
            mutation_kind="supplier_cost_queue_replay",
            closure_kind="shipment",
            plan_fingerprint="sha256:sanitation-activation",
            scope={"shipment_id": "sanitation"},
            before_images=[
                {
                    "table": "bounded_rows",
                    "key": {"row_id": "target"},
                    "before": {
                        "row_id": "target",
                        "value": "before",
                        "untouched": "stable",
                    },
                    "after": {
                        "row_id": "target",
                        "value": "after",
                        "untouched": "stable",
                    },
                }
            ],
        )

        family = backups / "supplier-26gn390-recovery"
        family.mkdir()
        archive = family / "verified.sqlite3.zst"
        archive.write_bytes(b"verified-archive")
        manifest = archive.with_name(archive.name + ".manifest.json")
        manifest_payload = {
            "contract_name": "sqlite_backup_lossless_archive_v1",
            "lifecycle_state": "retained",
            "source_removed": True,
            "archive_path": str(archive.resolve()),
            "archive_size_bytes": archive.stat().st_size,
            "archive_sha256": "sha256:" + "1" * 64,
            "source_sha256": "sha256:" + "2" * 64,
            "actual_decompressed_sha256": "sha256:" + "2" * 64,
            "actual_decompressed_size_bytes": 4096,
        }
        manifest.write_text(
            json.dumps(manifest_payload, sort_keys=True),
            encoding="utf-8",
        )
        after_activation = (activation + timedelta(seconds=1)).timestamp()
        os.utime(archive, (after_activation, after_activation))
        os.utime(manifest, (after_activation, after_activation))

        fingerprint = "sha256:" + "a" * 64
        audit_dir = self.runtime_dir / "storage-recovery-sanitation"
        audit_dir.mkdir()
        audit_path = audit_dir / (fingerprint.removeprefix("sha256:") + ".json")
        audit_payload = {
            "contract_name": "storage_recovery_sanitation_v1",
            "fingerprint": fingerprint,
            "status": "applied",
            "deployed_sha": "b" * 40,
            "plan": {
                "action": "archive_raw_sqlite",
                "root": "backup",
                "family": family.name,
                "family_path": str(family.resolve()),
            },
            "result": {
                "status": "archived",
                "archive": {
                    "archive_path": str(archive.resolve()),
                    "manifest_path": str(manifest.resolve()),
                    "archive_size_bytes": archive.stat().st_size,
                    "archive_sha256": manifest_payload["archive_sha256"],
                    "source_sha256": manifest_payload["source_sha256"],
                    "decompressed_sha256": manifest_payload[
                        "actual_decompressed_sha256"
                    ],
                    "decompressed_size_bytes": manifest_payload[
                        "actual_decompressed_size_bytes"
                    ],
                    "restore_probe": "verified",
                },
            },
        }
        audit_path.write_text(
            json.dumps(audit_payload, sort_keys=True),
            encoding="utf-8",
        )

        report = policy.scan_orphans()
        self.assertEqual(report["status"], "clean")
        self.assertEqual(report["sanitation_verified_count"], 2)
        self.assertEqual(
            set(report["sanitation_verified_paths"]),
            {str(archive.resolve()), str(manifest.resolve())},
        )
        classifications = {
            item["path"]: item["classification"] for item in report["files"]
        }
        self.assertEqual(
            classifications[str(archive.resolve())],
            "sanitation_verified",
        )

        audit_payload["status"] = "applying"
        audit_path.write_text(
            json.dumps(audit_payload, sort_keys=True),
            encoding="utf-8",
        )
        report = policy.scan_orphans()
        self.assertEqual(report["status"], "attention_required")
        self.assertEqual(report["sanitation_verified_count"], 0)
        self.assertEqual(
            set(report["unclassified_paths"]),
            {str(archive.resolve()), str(manifest.resolve())},
        )

        rogue_archive = family / "rogue.sqlite3.zst"
        rogue_archive.write_bytes(b"rogue")
        rogue_manifest = rogue_archive.with_name(
            rogue_archive.name + ".manifest.json"
        )
        rogue_payload = {
            **manifest_payload,
            "archive_path": str(rogue_archive.resolve()),
            "archive_size_bytes": rogue_archive.stat().st_size,
        }
        rogue_manifest.write_text(
            json.dumps(rogue_payload, sort_keys=True),
            encoding="utf-8",
        )
        os.utime(rogue_archive, (after_activation, after_activation))
        os.utime(rogue_manifest, (after_activation, after_activation))
        audit_payload["status"] = "applied"
        audit_path.write_text(
            json.dumps(audit_payload, sort_keys=True),
            encoding="utf-8",
        )
        report = policy.scan_orphans()
        self.assertEqual(report["sanitation_verified_count"], 2)
        self.assertIn(str(rogue_archive.resolve()), report["unclassified_paths"])
        self.assertIn(str(rogue_manifest.resolve()), report["unclassified_paths"])

    def test_scanner_detects_registered_corruption(self) -> None:
        operation = self.registry.prepare_t2(
            mutation_kind="manual_warehouse_sync",
            plan_fingerprint="sha256:corrupt-artifact",
            scope={"test": "corruption"},
            source_digest="sha256:source",
            non_target_digest="",
            source_watermarks={"test": "corruption"},
            schema_revision="smoke-v1",
        )
        checkpoint = next(
            Path(item["path"])
            for item in operation["artifacts"]
            if item["artifact_kind"] == "domain_checkpoint"
        )
        checkpoint.write_bytes(b"corrupt")
        report = self.registry.scan_orphans()
        self.assertEqual(report["status"], "attention_required")
        self.assertEqual(
            report["quarantine_candidates"][0]["operation_id"],
            operation["operation_id"],
        )

    def test_failed_pre_mutation_canary_releases_only_owned_temp(self) -> None:
        def fail_before_checkpoint(_: str, boundary: str) -> None:
            if boundary == "before_checkpoint_write":
                raise RuntimeError("synthetic canary checkpoint failure")

        faulting = WarehouseRecoveryRegistry(
            runtime_dir=self.runtime_dir,
            db_path=self.runtime.db_path,
            operational_reserve_bytes=0,
            fault_injector=fail_before_checkpoint,
        )
        with self.assertRaisesRegex(
            RuntimeError,
            "synthetic canary checkpoint failure",
        ):
            faulting.prepare_t2(
                mutation_kind="manual_warehouse_sync",
                plan_fingerprint="sha256:failed-canary-release",
                scope={"canary": True, "business_mutation": False},
                source_digest="sha256:source",
                non_target_digest="sha256:non-target",
                source_watermarks={"canary": True},
                schema_revision="smoke-v1",
            )
        failed = next(
            operation
            for operation in self.registry.list_operations(limit=100)
            if operation["plan_fingerprint"]
            == "sha256:failed-canary-release"
        )
        partial = (
            self.registry.checkpoint_root
            / f"{failed['operation_id']}.sqlite3.tmp"
        )
        partial.write_bytes(b"partial-canary-checkpoint")
        release = self.registry.release_failed_canary_pre_mutations()
        self.assertEqual(release["released_operation_ids"], [failed["operation_id"]])
        self.assertFalse(partial.exists())
        self.assertEqual(
            self.registry.get_operation(failed["operation_id"])["lifecycle"],
            RecoveryState.RELEASED.value,
        )
        self.assertEqual(self.registry.scan_orphans()["status"], "clean")

    def _unopened_hourly(self):
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            conn.executescript("""
                ALTER TABLE sheet_vitrina_v1_warehouse_functional_versions ADD COLUMN plan_fingerprint TEXT;
                CREATE TABLE sheet_vitrina_v1_warehouse_functional_active(slot INTEGER PRIMARY KEY, version_id TEXT);
                INSERT INTO sheet_vitrina_v1_warehouse_functional_active VALUES(1,'v1');
            """)
        plan = "sha256:" + "a" * 64
        # Real SQLite CANTOPEN, with no target file ever created.
        connect = sqlite3.connect
        def fail_open(file, *args, **kwargs):
            if isinstance(file, Path) and file.name.endswith(".sqlite3.tmp"):
                return connect(file.parent / "absent" / file.name)
            return connect(file, *args, **kwargs)
        with patch.object(sqlite3, "connect", side_effect=fail_open), self.assertRaisesRegex(
                sqlite3.OperationalError, "unable to open database file"):
            self.registry.prepare_t2(
                mutation_kind="hourly_warehouse_sync", plan_fingerprint=plan,
                scope={"base_active_version_id": "v1", "effective_date": "2026-12-31"},
                source_digest="sha256:" + "b" * 64, non_target_digest="",
                source_watermarks={"functional_version_id": "v1"})
        operation, = self.registry.list_operations()
        return operation["operation_id"]

    def test_no_inodes_creates_no_protected_operation(self):
        with patch.object(os, "statvfs", return_value=SimpleNamespace(f_files=25600, f_favail=0)):
            with self.assertRaisesRegex(RecoveryPolicyError, "inode shortage"):
                self.registry.prepare_t2(
                    mutation_kind="hourly_warehouse_sync", plan_fingerprint="sha256:" + "c" * 64,
                    scope={}, source_digest="sha256:source", non_target_digest="", source_watermarks={})
        self.assertEqual(self.registry.list_operations(), [])

    def test_open_failure_reconciliation_retains_evidence_and_allows_fresh_checkpoint(self):
        op = self._unopened_hourly()
        run = self.registry.reconcile_failed_hourly_precheckpoint_locks
        self.assertEqual(run(current_active_version_id="v1")["released_operation_ids"], [op])
        self.assertEqual(run(current_active_version_id="v1")["released_operation_ids"], [])
        old = self.registry.get_operation(op)
        self.assertEqual((old["last_error"], old["state_version"], old["lifecycle"]),
                         ("unable to open database file", 5, "released"))
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            rows = conn.execute("SELECT to_state, detail_json FROM sheet_vitrina_v1_recovery_transitions "
                                "WHERE operation_id=? ORDER BY transition_id", (op,)).fetchall()
            self.assertEqual([r[0] for r in rows], ["planned","reserved","writing","failed_recoverable","released"])
            self.assertEqual(json.loads(rows[-1][1])["contract"], "hourly_t2_unopened_checkpoint_reconciliation_v1")
            self.assertEqual(conn.execute("SELECT state FROM sheet_vitrina_v1_recovery_capacity_reservations "
                                          "WHERE operation_id=?", (op,)).fetchall(), [("released",)])
            self.assertEqual(conn.execute("SELECT version_id FROM sheet_vitrina_v1_warehouse_functional_active").fetchall(),
                             [("v1",)])
        candidate = self.registry.prepare_t2(
            mutation_kind="hourly_warehouse_sync", plan_fingerprint=old["plan_fingerprint"], scope=old["scope"],
            source_digest=old["source_digest"], non_target_digest="", source_watermarks={"functional_version_id": "v1"})
        self.assertEqual(candidate["operation_id"], op + "_g2")
        self.assertEqual(candidate["lifecycle"], "verified")

    def test_open_failure_protects_sidecars_and_registry_drift(self):
        op = self._unopened_hourly()
        run = self.registry.reconcile_failed_hourly_precheckpoint_locks
        for root in self.registry.recovery_roots:
            for name in (op + ".sqlite3.tmp-journal", "." + op + ".sqlite3.manifest.json.abc.tmp"):
                file = root / "domain-checkpoints" / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch()
                with self.assertRaises(RecoveryPolicyError):
                    run(current_active_version_id="v1")
                self.assertTrue(file.is_file())
                file.unlink()
        with patch.object(os, "statvfs", return_value=SimpleNamespace(f_files=25600, f_favail=2)):
            with self.assertRaisesRegex(RecoveryPolicyError, "inode shortage"):
                run(current_active_version_id="v1")
        for sql in [
            "UPDATE sheet_vitrina_v1_warehouse_functional_active SET version_id='v2'",
            "UPDATE sheet_vitrina_v1_recovery_operations SET actual_bytes=1",
            "UPDATE sheet_vitrina_v1_recovery_capacity_reservations SET state='consumed'",
            "DELETE FROM sheet_vitrina_v1_recovery_transitions WHERE state_version=2",
            "UPDATE sheet_vitrina_v1_warehouse_functional_versions SET plan_fingerprint='sha256:" + "a"*64 + "'",
        ]:
            with self.subTest(sql=sql), closing(sqlite3.connect(self.runtime.db_path)) as conn:
                snapshot = sqlite3.connect(":memory:")
                conn.backup(snapshot)
                try:
                    conn.execute(sql)
                    conn.commit()
                    try:
                        self.assertEqual(run(current_active_version_id="v1")["released_operation_ids"], [])
                    except RecoveryPolicyError:
                        pass
                    self.assertEqual(self.registry.get_operation(op)["lifecycle"], "failed_recoverable")
                finally:
                    snapshot.backup(conn)
                    snapshot.close()

    def test_hourly_precheckpoint_lock_reconciliation_is_exact_and_evidence_preserving(
        self,
    ) -> None:
        def fail_before_checkpoint(_: str, boundary: str) -> None:
            if boundary == "before_checkpoint_write":
                raise sqlite3.OperationalError("database is locked")

        faulting = WarehouseRecoveryRegistry(
            runtime_dir=self.runtime_dir,
            db_path=self.runtime.db_path,
            operational_reserve_bytes=0,
            fault_injector=fail_before_checkpoint,
        )
        with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
            faulting.prepare_t2(
                mutation_kind="hourly_warehouse_sync",
                plan_fingerprint="sha256:hourly-precheckpoint-lock",
                scope={
                    "base_active_version_id": "v1",
                    "effective_date": "2026-07-26",
                },
                source_digest="sha256:source",
                non_target_digest="",
                source_watermarks={"functional_version_id": "v1"},
                schema_revision="smoke-v1",
            )
        failed = next(
            operation
            for operation in self.registry.list_operations(limit=100)
            if operation["plan_fingerprint"]
            == "sha256:hourly-precheckpoint-lock"
        )
        self.assertEqual(failed["lifecycle"], RecoveryState.FAILED_RECOVERABLE.value)
        self.assertEqual(failed["actual_bytes"], 0)
        self.assertEqual(failed["artifacts"], [])

        wrong_active = self.registry.reconcile_failed_hourly_precheckpoint_locks(
            current_active_version_id="v2",
        )
        self.assertEqual(wrong_active["status"], "noop")
        self.assertEqual(
            wrong_active["rejected"],
            [
                {
                    "operation_id": failed["operation_id"],
                    "reason": "base_active_version_drift",
                }
            ],
        )
        self.assertEqual(
            self.registry.get_operation(failed["operation_id"])["lifecycle"],
            RecoveryState.FAILED_RECOVERABLE.value,
        )

        reconciled = self.registry.reconcile_failed_hourly_precheckpoint_locks(
            current_active_version_id="v1",
        )
        self.assertEqual(reconciled["status"], "released")
        self.assertEqual(
            reconciled["released_operation_ids"], [failed["operation_id"]]
        )
        self.assertEqual(reconciled["removed_paths"], [])
        terminal = self.registry.get_operation(failed["operation_id"])
        self.assertEqual(terminal["lifecycle"], RecoveryState.RELEASED.value)
        self.assertEqual(terminal["last_error"], "database is locked")
        self.assertFalse(terminal["rollback"]["available"])
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            transition = conn.execute(
                """SELECT detail_json
                   FROM sheet_vitrina_v1_recovery_transitions
                   WHERE operation_id=? ORDER BY transition_id DESC LIMIT 1""",
                (failed["operation_id"],),
            ).fetchone()
            reservation = conn.execute(
                """SELECT state FROM sheet_vitrina_v1_recovery_capacity_reservations
                   WHERE operation_id=?""",
                (failed["operation_id"],),
            ).fetchone()
        detail = json.loads(transition[0])
        self.assertTrue(detail["failed_error_preserved"])
        self.assertTrue(detail["artifacts_preserved"])
        self.assertFalse(detail["business_mutation_reconciled"])
        self.assertEqual(reservation[0], "released")

    def test_hourly_precheckpoint_lock_reconciliation_rejects_owned_path(self) -> None:
        def fail_before_checkpoint(_: str, boundary: str) -> None:
            if boundary == "before_checkpoint_write":
                raise sqlite3.OperationalError("database is locked")

        faulting = WarehouseRecoveryRegistry(
            runtime_dir=self.runtime_dir,
            db_path=self.runtime.db_path,
            operational_reserve_bytes=0,
            fault_injector=fail_before_checkpoint,
        )
        with self.assertRaises(sqlite3.OperationalError):
            faulting.prepare_t2(
                mutation_kind="hourly_warehouse_sync",
                plan_fingerprint="sha256:hourly-precheckpoint-path",
                scope={
                    "base_active_version_id": "v1",
                    "effective_date": "2026-07-26",
                },
                source_digest="sha256:source",
                non_target_digest="",
                source_watermarks={"functional_version_id": "v1"},
                schema_revision="smoke-v1",
            )
        failed = next(
            operation
            for operation in self.registry.list_operations(limit=100)
            if operation["plan_fingerprint"]
            == "sha256:hourly-precheckpoint-path"
        )
        partial = (
            self.registry.checkpoint_root
            / f"{failed['operation_id']}.sqlite3.tmp"
        )
        partial.parent.mkdir(parents=True, exist_ok=True)
        partial.write_bytes(b"ambiguous-checkpoint")
        result = self.registry.reconcile_failed_hourly_precheckpoint_locks(
            current_active_version_id="v1",
        )
        self.assertEqual(result["status"], "noop")
        self.assertIn("owned_checkpoint_path_present", result["rejected"][0]["reason"])
        self.assertTrue(partial.is_file())
        self.assertEqual(
            self.registry.get_operation(failed["operation_id"])["lifecycle"],
            RecoveryState.FAILED_RECOVERABLE.value,
        )

    def test_hourly_precheckpoint_lock_reconciliation_preserves_empty_sqlite_trace(
        self,
    ) -> None:
        def fail_before_checkpoint(_: str, boundary: str) -> None:
            if boundary == "before_checkpoint_write":
                raise sqlite3.OperationalError("database is locked")

        faulting = WarehouseRecoveryRegistry(
            runtime_dir=self.runtime_dir,
            db_path=self.runtime.db_path,
            operational_reserve_bytes=0,
            fault_injector=fail_before_checkpoint,
        )
        with self.assertRaises(sqlite3.OperationalError):
            faulting.prepare_t2(
                mutation_kind="hourly_warehouse_sync",
                plan_fingerprint="sha256:hourly-empty-precheckpoint-trace",
                scope={
                    "base_active_version_id": "v1",
                    "effective_date": "2026-07-26",
                },
                source_digest="sha256:source",
                non_target_digest="",
                source_watermarks={"functional_version_id": "v1"},
                schema_revision="smoke-v1",
            )
        failed = next(
            operation
            for operation in self.registry.list_operations(limit=100)
            if operation["plan_fingerprint"]
            == "sha256:hourly-empty-precheckpoint-trace"
        )
        partial = (
            self.registry.checkpoint_root
            / f"{failed['operation_id']}.sqlite3.tmp"
        )
        partial.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(partial)) as trace:
            trace.execute(
                """CREATE TABLE recovery_checkpoint_metadata(
                       operation_id TEXT PRIMARY KEY,
                       contract_name TEXT NOT NULL,
                       plan_fingerprint TEXT NOT NULL,
                       source_digest TEXT NOT NULL,
                       source_watermarks_json TEXT NOT NULL,
                       schema_revision TEXT NOT NULL,
                       created_at TEXT NOT NULL
                   )"""
            )
            trace.commit()
        before_bytes = partial.read_bytes()

        result = self.registry.reconcile_failed_hourly_precheckpoint_locks(
            current_active_version_id="v1",
        )

        self.assertEqual(result["status"], "released")
        self.assertEqual(result["removed_paths"], [])
        self.assertEqual(len(result["preserved_precheckpoint_traces"]), 1)
        trace_evidence = result["preserved_precheckpoint_traces"][0]
        self.assertEqual(trace_evidence["operation_id"], failed["operation_id"])
        self.assertEqual(trace_evidence["path"], str(partial.resolve()))
        self.assertEqual(trace_evidence["metadata_row_count"], 0)
        self.assertTrue(trace_evidence["query_only"])
        self.assertTrue(trace_evidence["preserved"])
        self.assertEqual(partial.read_bytes(), before_bytes)
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            transition = conn.execute(
                """SELECT detail_json
                   FROM sheet_vitrina_v1_recovery_transitions
                   WHERE operation_id=? ORDER BY transition_id DESC LIMIT 1""",
                (failed["operation_id"],),
            ).fetchone()
        detail = json.loads(transition[0])
        self.assertEqual(
            detail["empty_precheckpoint_trace_preserved"]["sha256"],
            trace_evidence["sha256"],
        )
        self.assertEqual(
            self.registry.get_operation(failed["operation_id"])["lifecycle"],
            RecoveryState.RELEASED.value,
        )

    def test_expired_retention_is_fingerprint_gated(self) -> None:
        start = datetime(2026, 7, 1, tzinfo=timezone.utc)
        clock_value = {"now": start}
        policy = WarehouseRecoveryRegistry(
            runtime_dir=self.runtime_dir,
            db_path=self.runtime.db_path,
            operational_reserve_bytes=0,
            clock=lambda: clock_value["now"],
        )
        prepared = policy.prepare_t1(
            mutation_kind="calculation_parameters_update",
            closure_kind="date",
            plan_fingerprint="sha256:retention",
            scope={"effective_date": "2026-07-01"},
            before_images=[
                {
                    "table": "bounded_rows",
                    "key": {"row_id": "target"},
                    "before": {
                        "row_id": "target",
                        "value": "before",
                        "untouched": "stable",
                    },
                    "after": {
                        "row_id": "target",
                        "value": "before",
                        "untouched": "stable",
                    },
                }
            ],
            rollback_retention_days=1,
        )
        policy.begin_mutation(prepared["operation_id"])
        policy.retain(prepared["operation_id"], after_digest="sha256:same")
        rolled_back = policy.prepare_t2(
            mutation_kind="manual_warehouse_sync",
            plan_fingerprint="sha256:retention-rolled-back",
            scope={"test": "retention-rolled-back"},
            source_digest="sha256:source",
            non_target_digest="",
            source_watermarks={"test": "retention"},
            schema_revision="smoke-v1",
        )
        rolled_back_path = next(
            Path(item["path"])
            for item in rolled_back["artifacts"]
            if item["artifact_kind"] == "domain_checkpoint"
        )
        policy.begin_mutation(rolled_back["operation_id"])
        policy.fail_recoverable(
            rolled_back["operation_id"],
            error="synthetic rollback",
            next_action="rollback_t2",
        )
        policy.rollback_t2(rolled_back["operation_id"], reason="retention-smoke")
        failed = policy.prepare_t1(
            mutation_kind="warehouse_archival_estimate",
            closure_kind="sku_date",
            plan_fingerprint="sha256:retention-failed",
            scope={"test": "retention-failed"},
            before_images=[
                {
                    "table": "bounded_rows",
                    "key": {"row_id": "target"},
                    "before": {
                        "row_id": "target",
                        "value": "before",
                        "untouched": "stable",
                    },
                    "after": {
                        "row_id": "target",
                        "value": "before",
                        "untouched": "stable",
                    },
                }
            ],
            rollback_retention_days=1,
        )
        policy.fail_recoverable(
            failed["operation_id"],
            error="retain failed evidence",
            next_action="operator_retry",
        )
        clock_value["now"] = start + timedelta(days=15)
        plan = policy.release_expired()
        self.assertTrue(plan["would_change"])
        self.assertIn(rolled_back["operation_id"], plan["operation_ids"])
        self.assertNotIn(failed["operation_id"], plan["operation_ids"])
        with self.assertRaises(RecoveryPolicyError):
            policy.release_expired(
                apply=True,
                plan_fingerprint="sha256:wrong",
            )
        result = policy.release_expired(
            apply=True,
            plan_fingerprint=plan["fingerprint"],
        )
        self.assertEqual(result["status"], "applied")
        operation = policy.get_operation(prepared["operation_id"])
        self.assertEqual(operation["lifecycle"], RecoveryState.RELEASED.value)
        rolled_back_operation = policy.get_operation(rolled_back["operation_id"])
        self.assertEqual(
            rolled_back_operation["lifecycle"],
            RecoveryState.ROLLED_BACK.value,
        )
        self.assertFalse(rolled_back_path.exists())
        self.assertEqual(
            policy.get_operation(failed["operation_id"])["lifecycle"],
            RecoveryState.FAILED_RECOVERABLE.value,
        )
        self.assertEqual(policy.scan_orphans()["status"], "clean")


if __name__ == "__main__":
    unittest.main()
