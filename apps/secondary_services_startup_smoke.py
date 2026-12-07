"""Secondary startup preserves unrelated live native state. Local fixtures only."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import io
import json
import unittest
from contextlib import redirect_stdout
from tempfile import TemporaryDirectory
from unittest.mock import patch

from apps.search_cluster_cleaner_write_fixture import fixture
from apps.search_cluster_cleaner_separation_smoke import split
from packages.application.secondary_service_entrypoints import (
    cleaner_service_entrypoint,
    complaints_service_entrypoint,
)
from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import (
    JsonFileFeedbacksAutoComplaintsStore,
)
from packages.application.sheet_vitrina_v1_feedbacks_complaints import (
    DEFAULT_SUBMIT_JOB_DIRNAME,
    DEFAULT_SYNC_JOB_DIRNAME,
)


def snapshot(runtime):
    return {
        str(p.relative_to(runtime)): p.read_bytes()
        for p in runtime.rglob("*")
        if p.is_file()
    }


class SecondaryStartup(unittest.TestCase):
    def test_four_owner_combinations_preserve_running_and_all_foreign_files(self):
        for cleaner_mode in ("legacy", "isolated"):
            for complaint_mode in ("legacy", "isolated"):
                with (
                    self.subTest(cleaner=cleaner_mode, complaints=complaint_mode),
                    fixture() as f,
                ):
                    if cleaner_mode == "isolated":
                        split(f)
                    runtime = f.store.registry.runtime_dir
                    (runtime / "feedbacks_complaints_owner.json").write_text(
                        json.dumps({"mode": complaint_mode})
                    )
                    store = JsonFileFeedbacksAutoComplaintsStore(
                        runtime, recover_interrupted=False
                    )
                    accepted = store.add_run(
                        dict(
                            run_id="accepted-before-secondary-start",
                            schedule_id="existing",
                            status="running",
                            started_at="2026-01-01T00:00:00Z",
                            trigger_source="manual",
                        )
                    )
                    for dirname in (
                        DEFAULT_SUBMIT_JOB_DIRNAME,
                        DEFAULT_SYNC_JOB_DIRNAME,
                    ):
                        path = runtime / dirname / "jobs.json"
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(
                            json.dumps(
                                {
                                    "jobs": [
                                        dict(
                                            run_id="native-existing",
                                            status="running",
                                            started_at="2026-01-01T00:00:00Z",
                                        )
                                    ]
                                }
                            )
                        )
                    (runtime / "unrelated-price-job.json").write_text(
                        '{"status":"running","accepted":true}'
                    )
                    before = snapshot(runtime)
                    env = dict(
                        SELLER_PORTAL_CANONICAL_SUPPLIER_ID=f.account.seller_id,
                        CLEANER_ACCOUNT_SCOPE=f.account.account_scope,
                        CLEANER_OPERATIONAL_GENERATION="g1",
                        CLEANER_OWNER_USERNAME="owner",
                    )
                    with patch.dict("os.environ", env):
                        cleaner = cleaner_service_entrypoint(runtime)
                        complaints = complaints_service_entrypoint(runtime)
                    self.assertEqual(
                        bool(cleaner.cleaner_web.cleaner.store.separated),
                        cleaner_mode == "isolated",
                    )
                    self.assertEqual(
                        complaints is not None, complaint_mode == "isolated"
                    )
                    self.assertEqual(snapshot(runtime), before)
                    self.assertEqual(
                        store.get_run(accepted["run_id"])["status"], "running"
                    )
                    self.assertFalse(
                        hasattr(cleaner, "feedbacks_auto_complaints_block")
                    )
                    if complaints:
                        self.assertFalse(hasattr(complaints, "cleaner_web"))

    def test_inactive_worker_main_constructs_no_native_stores(self):
        from apps import feedbacks_complaints_worker as worker

        for mode in ("legacy", "paused", "shadow"):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                runtime = Path(tmp)
                (runtime / "feedbacks_complaints_owner.json").write_text(
                    json.dumps({"mode": mode})
                )
                before = snapshot(runtime)
                with (
                    patch.object(
                        sys, "argv", ["worker", "--runtime-dir", tmp, "--once"]
                    ),
                    patch.object(
                        worker,
                        "complaints_service_entrypoint",
                        side_effect=AssertionError("inactive native boot"),
                    ),
                    redirect_stdout(io.StringIO()) as out,
                ):
                    worker.main()
                self.assertEqual(
                    json.loads(out.getvalue())["reason"], "complaint_owner_not_isolated"
                )
                self.assertIsNone(complaints_service_entrypoint(runtime))
                self.assertEqual(snapshot(runtime), before)

    def test_mode_change_during_factory_never_runs_native_restart_recovery(self):
        from packages.application import feedback_complaints_dispatch as dispatch

        with TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            store = JsonFileFeedbacksAutoComplaintsStore(
                runtime, recover_interrupted=False
            )
            store.add_run(
                dict(
                    run_id="legacy-still-live",
                    status="running",
                    started_at="2026-01-01T00:00:00Z",
                )
            )
            before = snapshot(runtime)
            # Simulates a successful isolated read followed by a legacy switch
            # before native constructors. Explicit no-recovery wins over mode.
            with patch.object(dispatch, "isolated", return_value=True):
                self.assertIsNotNone(complaints_service_entrypoint(runtime))
            self.assertEqual(snapshot(runtime), before)

    def test_running_service_reads_grant_from_new_operational_generation(self):
        import sqlite3
        from contextlib import closing
        from packages.application.storage_registry import (
            build_manifest,
            atomic_write_manifest,
        )
        from packages.application.registry_upload_db_backed_runtime import (
            RegistryUploadDbBackedRuntime,
        )
        from packages.application.secondary_service_entrypoints import (
            RuntimeUserReadEntrypoint,
        )

        with TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            RegistryUploadDbBackedRuntime(runtime).save_sheet_vitrina_user(
                dict(
                    user_id="fixture-operator",
                    username="operator",
                    display_name="Operator",
                    role="operator",
                    allowed_sections=["feedbacks"],
                    is_active=True,
                    password_hash="unused",
                    created_at="2026-01-01T00:00:00Z",
                    updated_at="2026-01-01T00:00:00Z",
                )
            )
            app = RuntimeUserReadEntrypoint(runtime)
            old = app.runtime.resolve("operational")
            self.assertTrue(
                app.load_sheet_vitrina_runtime_user_by_username("operator")["is_active"]
            )
            manifest = build_manifest(
                state="cutover",
                canonical_source="split",
                generation_epoch="authority-epoch",
                raw_generation_id="raw-next",
                raw_relative_path="raw.sqlite3",
                raw_watermark="0",
                operational_generation_id="op-next",
                operational_relative_path="op.sqlite3",
                operational_watermark="0",
                rollback_generation_id="op-old",
                source_fingerprint="a" * 64,
            )
            current = runtime / manifest.operational.relative_path
            with closing(sqlite3.connect(current)) as db:
                db.execute(
                    "CREATE TABLE finance_operational_schema_meta(singleton INTEGER PRIMARY KEY, schema_revision TEXT,logical_store TEXT,generation_id TEXT,generation_epoch TEXT,source_fingerprint TEXT)"
                )
                db.execute(
                    "INSERT INTO finance_operational_schema_meta VALUES(1,?,?,?,?,?)",
                    (
                        manifest.operational.schema_revision,
                        "operational",
                        manifest.operational.generation_id,
                        manifest.generation_epoch,
                        manifest.source_fingerprint,
                    ),
                )
                db.execute("ATTACH DATABASE ? AS previous", (str(old),))
                db.execute(
                    "CREATE TABLE sheet_vitrina_v1_users AS SELECT * FROM previous.sheet_vitrina_v1_users"
                )
                db.execute("UPDATE sheet_vitrina_v1_users SET is_active=0")
                db.commit()
            atomic_write_manifest(app.runtime.manifest_path, manifest)
            self.assertNotEqual(app.runtime.resolve("operational"), old)
            self.assertFalse(
                app.load_sheet_vitrina_runtime_user_by_username("operator")["is_active"]
            )

    def test_narrow_worker_resumes_accepted_lost_reply_with_live_grants(self):
        from apps.feedbacks_complaints_isolation_smoke import (
            fixture as complaint_fixture,
            simulator,
            dom_transport,
            body,
            block_holder,
        )
        from packages.application import feedback_complaints_dispatch as dispatch
        from packages.application.registry_upload_db_backed_runtime import (
            RegistryUploadDbBackedRuntime,
        )

        with TemporaryDirectory() as tmp, simulator() as (base, effects):
            runtime = Path(tmp)
            source = complaint_fixture(runtime, base)
            accepted = source.submit_selected(body("accepted-feedback", "same-request"))
            with dom_transport(base, runtime, lose=True):
                dispatch.drain(runtime)
            self.assertEqual(effects, ["accepted-feedback"])
            RegistryUploadDbBackedRuntime(runtime).save_sheet_vitrina_user(
                dict(
                    user_id="fixture-operator",
                    username="operator",
                    display_name="Operator",
                    role="operator",
                    allowed_sections=["feedbacks"],
                    is_active=True,
                    password_hash="synthetic-unused-hash",
                    created_at="2026-01-01T00:00:00Z",
                    updated_at="2026-01-01T00:00:00Z",
                )
            )
            before = source.submit_jobs.path.read_bytes()
            with patch.dict(
                "os.environ", {"SELLER_PORTAL_CANONICAL_SUPPLIER_ID": "fixture"}
            ):
                app = complaints_service_entrypoint(runtime)
                self.assertEqual(source.submit_jobs.path.read_bytes(), before)
                import sqlite3
                from contextlib import closing

                with closing(
                    sqlite3.connect(app.runtime.resolve("operational"))
                ) as warehouse:
                    warehouse.execute("BEGIN IMMEDIATE")
                    user = app.load_sheet_vitrina_runtime_user_by_username("operator")
                    self.assertTrue(user["is_active"])
                    self.assertIn("feedbacks", user["allowed_sections"])
                    warehouse.rollback()
                app.feedbacks_complaints_block.status_sync_runner = (
                    source.status_sync_runner
                )
                block_holder[:] = [app.feedbacks_complaints_block]
                app.feedbacks_complaints_block.recover_dispatch()
                app.feedbacks_auto_complaints_block.recover_dispatch()
                with dispatch.ComplaintDispatch(runtime).connect() as db:
                    db.execute("UPDATE jobs SET ready_after=0")
                with dom_transport(base, runtime):
                    dispatch.drain(runtime)
            self.assertEqual(effects, ["accepted-feedback"])
            self.assertEqual(
                app.feedbacks_complaints_block.get_submit_job(accepted["run_id"])[
                    "status"
                ],
                "success",
            )


if __name__ == "__main__":
    unittest.main()
