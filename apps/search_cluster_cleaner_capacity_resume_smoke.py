#!/usr/bin/env python3
"""Resource waits preserve accepted run/job/pair IDs, including the admission race."""

from __future__ import annotations
import os
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.search_cluster_cleaner_write_fixture import fixture, OWNER
from apps.search_cluster_cleaner_separation_smoke import split
from packages.application.search_cluster_cleaner_worker import ManualCleanerWorker
from packages.application.search_cluster_cleaner_self_service import (
    ManualCleanerCoordinator,
)
from packages.application.search_cluster_cleaner import batch_child_id
from packages.contracts.search_cluster_cleaner import Target, CleanerError


def pressure(f):
    with f.store.transaction() as c:
        c.execute(
            "INSERT INTO cleaner_audit_outbox(operation_id,kind,payload,fingerprint,created_at) VALUES('already-accepted','prepare','{}','fixture',?)",
            (f.clock(),),
        )


def release(f):
    with f.store.transaction() as c:
        c.execute("UPDATE cleaner_audit_source SET acknowledged=1")


def disable(f):
    f.app.update_settings(
        dict(request_id="disable-for-manual", expected_revision=2, enabled=False), OWNER
    )
    f.guard.hold(reason="manual fixture")


class CapacityResumeTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"CLEANER_SERVICE_PROCESS": "1"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_race_after_preflight_keeps_same_automatic_run(self):
        with (
            fixture() as f,
            patch(
                "packages.application.search_cluster_cleaner_audit_transport.MAX_PENDING",
                1,
            ),
        ):
            split(f)
            run = f.start()
            raised = []

            def hook(stage, operation):
                if stage == "before_admission" and not raised:
                    pressure(f)
                    raised.append(operation)

            with f.worker(hook=hook) as (w, _, __):
                result = w.tick()
            self.assertEqual(result["run_id"], run)
            self.assertEqual(result["state"], "queued")
            self.assertEqual(len(f.fake.writes), 0)
            self.assertEqual(f.rows("cleaner_runs")[0]["phase"], "waiting_resources")
            release(f)
            f.clock.advance(400)
            with f.worker() as (w, _, __):
                result = w.tick()
            self.assertEqual(result["run_id"], run)
            self.assertEqual(result["state"], "complete")
            self.assertEqual(len(f.fake.writes), 1)

    def test_manual_final_admission_wait_recovers_same_run_without_retry_limit(self):
        with (
            fixture() as f,
            patch(
                "packages.application.search_cluster_cleaner_audit_transport.MAX_PENDING",
                1,
            ),
        ):
            split(f)
            disable(f)
            job = f.app.start_manual_clean(
                dict(request_id="capacity-manual-job", advert_id=11, nm_id=101), OWNER
            )
            worker = ManualCleanerWorker(f.app, f.source, f.guard, generation="g1")
            target = Target(11, 101)
            p = worker.preview(run_id=job["run_id"], targets=[target])
            worker.execute(
                run_id=job["run_id"],
                targets=[target],
                expected_prestate=p["prestate_sha256"],
                expected_candidate=p["candidate_sha256"],
                production_operation_id="manual-scan-op",
            )
            candidate = f.app.manual_apply_preview(job["run_id"], target)
            prepared = f.app.prepare_manual_apply(
                job["run_id"],
                target,
                candidate["candidate_sha256"],
                "manual-prepare-op",
                OWNER,
            )
            write_op = ManualCleanerCoordinator.operation_id(job["job_id"], "write")
            run = prepared["run_id"]
            p = worker.preview(run_id=run, targets=[target])
            pressure(f)
            with self.assertRaises(CleanerError) as caught:
                worker.execute(
                    run_id=run,
                    targets=[target],
                    expected_prestate=p["prestate_sha256"],
                    expected_candidate=p["candidate_sha256"],
                    production_operation_id=write_op,
                )
            self.assertEqual(caught.exception.code, "audit_backpressure")
            self.assertEqual(len(f.fake.writes), 0)
            self.assertTrue(
                f.guard.recover_unsubmitted_manual_run(
                    cleaner=f.app,
                    generation="g1",
                    production_operation_id=write_op,
                    run_id=run,
                )
            )
            self.assertTrue(f.app.exact_manual_run_unclaimed(run, write_op, target))
            coordinator = ManualCleanerCoordinator(
                f.app, SimpleNamespace(admission_dir=f.guard.directory)
            )
            f.app.record_manual_job(
                job["job_id"],
                state="running",
                stage="write_apply_claimed",
                write_run_id=run,
                readback_attempts=200,
            )
            coordinator._settle(
                job["job_id"],
                "write",
                "not_submitted",
                dict(state="not_submitted", read_error="audit_backpressure"),
            )
            for _ in range(12):
                waiting = coordinator.tick()
                self.assertEqual(waiting["state"], "waiting")
                self.assertEqual(waiting["stage"], "write_previewing")
                self.assertEqual(waiting["write_run_id"], run)
            # Same accepted run, fresh preflight, same native operation identity.
            release(f)
            p = worker.preview(run_id=run, targets=[target])
            result = worker.execute(
                run_id=run,
                targets=[target],
                expected_prestate=p["prestate_sha256"],
                expected_candidate=p["candidate_sha256"],
                production_operation_id=write_op,
            )
            self.assertEqual(result["run_id"], run)
            self.assertEqual(result["state"], "complete", result)
            self.assertEqual(len(f.fake.writes), 1)

    def test_final_permission_and_disk_races_keep_original_manual_identity(self):
        for reason in ["dispatch_authority_revoked", "dispatch_permissions_missing", "audit_storage_budget"]:
            with self.subTest(reason=reason), fixture() as f:
                split(f)
                disable(f)
                job = f.app.start_manual_clean(
                    dict(request_id="race-manual-job", advert_id=11, nm_id=101), OWNER
                )
                worker = ManualCleanerWorker(f.app, f.source, f.guard, generation="g1")
                target = Target(11, 101)
                p = worker.preview(run_id=job["run_id"], targets=[target])
                worker.execute(
                    run_id=job["run_id"],
                    targets=[target],
                    expected_prestate=p["prestate_sha256"],
                    expected_candidate=p["candidate_sha256"],
                    production_operation_id="race-scan",
                )
                candidate = f.app.manual_apply_preview(job["run_id"], target)
                run = f.app.prepare_manual_apply(
                    job["run_id"],
                    target,
                    candidate["candidate_sha256"],
                    "race-prepare",
                    OWNER,
                )["run_id"]
                p = worker.preview(run_id=run, targets=[target])
                seam = (
                    "packages.application.search_cluster_cleaner_authority.CleanerAuthority.permit"
                    if reason.startswith("dispatch_")
                    else "packages.application.search_cluster_cleaner_storage_budget.require_headroom"
                )
                with patch(
                    seam,
                    side_effect=CleanerError(
                        reason, "fixture raced final admission", 423
                    ),
                ):
                    with self.assertRaises(CleanerError):
                        worker.execute(
                            run_id=run,
                            targets=[target],
                            expected_prestate=p["prestate_sha256"],
                            expected_candidate=p["candidate_sha256"],
                            production_operation_id="race-write",
                        )
                self.assertEqual(len(f.fake.writes), 0)
                self.assertTrue(
                    f.guard.recover_unsubmitted_manual_run(
                        cleaner=f.app,
                        generation="g1",
                        production_operation_id="race-write",
                        run_id=run,
                    )
                )
                p = worker.preview(run_id=run, targets=[target])
                result = worker.execute(
                    run_id=run,
                    targets=[target],
                    expected_prestate=p["prestate_sha256"],
                    expected_candidate=p["candidate_sha256"],
                    production_operation_id="race-write",
                )
                self.assertEqual(result["run_id"], run)
                self.assertEqual(result["state"], "complete")
                self.assertEqual(len(f.fake.writes), 1)

    def test_coordinator_keeps_manual_batch_and_daily_stages(self):
        for mode in ["manual", "batch", "daily"]:
            with (
                self.subTest(mode=mode),
                fixture() as f,
                patch(
                    "packages.application.search_cluster_cleaner_audit_transport.MAX_PENDING",
                    1,
                ),
            ):
                split(f)
                disable(f)
                batch = None
                if mode != "manual":
                    batch = "capacity-" + mode + "-batch"
                    daily = None
                    if mode == "daily":
                        now = f.clock()
                        daily = ("night", "2026-09-11")
                        with f.store.transaction() as c:
                            c.execute(
                                "INSERT INTO cleaner_daily_schedules(account,schedule_id,local_time,enabled,owner,actor_authority,generation,created_at) VALUES(?,?,?,?,?,?,?,?)",
                                (
                                    f.app.key,
                                    "night",
                                    "07:00",
                                    1,
                                    "owner",
                                    "configured_owner",
                                    "g1",
                                    now,
                                ),
                            )
                            import json

                            c.execute(
                                "INSERT INTO cleaner_daily_occurrences(account,schedule_id,local_date,due_at,state,batch_id,details,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                                (
                                    f.app.key,
                                    "night",
                                    "2026-09-11",
                                    now,
                                    "pending",
                                    batch,
                                    json.dumps({"slot_created_at": now}),
                                    now,
                                    now,
                                ),
                            )
                    f.app.start_manual_batch(
                        dict(
                            request_id=batch,
                            selected_categories=["active"],
                            targets=[dict(advert_id=11, nm_id=101)],
                        ),
                        OWNER,
                        snapshot=[
                            dict(
                                advert_id=11,
                                nm_id=101,
                                eligible=True,
                                status="active",
                                status_code=9,
                                campaign_name="fixture",
                                product_title="fixture",
                            )
                        ],
                        daily_occurrence=daily,
                    )
                job_id = batch_child_id(batch, 0) if batch else "capacity-single-job"
                initial = f.app.start_manual_clean(
                    dict(request_id=job_id, advert_id=11, nm_id=101),
                    OWNER,
                    batch_id=batch,
                    batch_index=0 if batch else None,
                )
                coordinator = ManualCleanerCoordinator(
                    f.app, SimpleNamespace(admission_dir=f.guard.directory)
                )
                pressure(f)
                for _ in range(12):
                    waiting = coordinator.tick()
                    self.assertEqual(waiting["job_id"], job_id)
                    self.assertEqual(waiting["stage"], "fetching")
                    self.assertEqual(waiting["state"], "waiting")
                self.assertEqual(
                    f.app.manual_job(job_id, OWNER)["scan_run_id"], initial["run_id"]
                )
                release(f)
                with patch.object(
                    coordinator,
                    "_launch",
                    return_value=dict(
                        prestate_sha256="fixture-before",
                        candidate_sha256="fixture-candidate",
                    ),
                ):
                    resumed = coordinator.tick()
                self.assertEqual(resumed["job_id"], job_id)
                self.assertEqual(resumed["stage"], "scan_ready")
                self.assertEqual(resumed["scan_run_id"], initial["run_id"])
                self.assertEqual(len(f.fake.writes), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
