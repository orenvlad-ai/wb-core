"""Native receipts survive an actual local maintenance hold and exact resume."""

from pathlib import Path
import sys
from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
import subprocess
import json
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import feedbacks_complaints_isolation_smoke as fixture
from apps import business_data_maintenance_pause_smoke as infrastructure
from apps import business_data_maintenance_smoke as status_fixture
from apps import business_data_maintenance as maintenance
from apps import seller_portal_automation_guard as guard
from apps.sheet_vitrina_v1_feedbacks_auto_complaints_smoke import (
    FakeFeedbacksBlock,
    FakeAiBlock,
    _row,
)
from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import (
    SheetVitrinaV1FeedbacksAutoComplaintsBlock,
)
from packages.application.registry_upload_http_entrypoint import (
    RegistryUploadHttpEntrypoint,
)
from packages.application import feedback_complaints_dispatch as dispatch
from packages.application import business_data_maintenance_pause as lifecycle


class MaintenanceTests(unittest.TestCase):
    def test_approaching_selected_cycle_yields_before_first_browser_ticket(self):
        instant = datetime(2026, 12, 7, 12, 59, 30, tzinfo=timezone.utc).timestamp()
        with (
            TemporaryDirectory() as root,
            patch(
                "packages.application.business_data_cycle_dispatch.selected",
                return_value=True,
            ),
        ):
            with patch.object(guard.time, "time", return_value=instant):
                with self.assertRaises(guard.SellerPortalAutomationBusy) as busy:
                    guard.acquire_seller_portal_automation_lock(
                        runtime_dir=root,
                        owner="complaint",
                        purpose="submit",
                        run_id="first",
                        expected_max_seconds=60,
                    )
                self.assertEqual(
                    busy.exception.lock_payload["purpose"], "scheduled_source_priority"
                )
                with guard.seller_portal_automation_lock(
                    runtime_dir=root, owner="transit", purpose="source", run_id="source"
                ):
                    self.assertTrue(guard.current_lock_status(root)["busy"])
            with patch.object(guard.time, "time", return_value=instant + 65):
                with guard.seller_portal_automation_lock(
                    runtime_dir=root,
                    owner="complaint",
                    purpose="submit",
                    run_id="first",
                ):
                    self.assertTrue(guard.current_lock_status(root)["busy"])

    def test_parked_native_manual_and_scheduled_jobs_survive_real_pause(self):
        self._exercise_pause(missing_queue_row=False)

    def test_native_commit_without_queue_commit_is_repaired_after_resume(self):
        self._exercise_pause(missing_queue_row=True)

    def _exercise_pause(self, *, missing_queue_row):
        with TemporaryDirectory() as folder, fixture.simulator() as (base, effects):
            root = Path(folder)
            systemd, _ = infrastructure.fixture(root)
            proc = root / "proc"
            proc.mkdir()
            manual = fixture.fixture(root, base)
            now = datetime(2026, 5, 8, 8, tzinfo=timezone.utc)
            auto = SheetVitrinaV1FeedbacksAutoComplaintsBlock(
                runtime_dir=root,
                feedbacks_block=FakeFeedbacksBlock(
                    [_row("scheduled", "2026-05-08T06:30:00Z", 1)]
                ),
                feedbacks_ai_block=FakeAiBlock({"scheduled": "yes"}),
                complaints_block=manual,
                now_factory=lambda: now,
            )
            auto.store.save_schedules([{"id": "one", "enabled": True}])
            auto.recover_dispatch()
            receipt = manual.submit_selected(fixture.body("manual", "before-window"))
            auto._start_run(
                auto.store.read()["schedules"][0],
                trigger_source="scheduled",
                due_at=now,
                async_run=False,
            )

            def schedules():
                state = auto.store.read()
                return {"recent_runs": state["runs"], "schedules": state["schedules"]}

            shell = SimpleNamespace(
                runtime=SimpleNamespace(runtime_dir=root),
                feedbacks_complaints_block=manual,
                operator_jobs=SimpleNamespace(maintenance_live_jobs=lambda: []),
                spp_tester_block=SimpleNamespace(status=lambda *a, **kw: {}),
                _raw_web_vitrina_auto_schedules=lambda: {},
                handle_sheet_feedbacks_auto_complaints_schedules_request=schedules,
            )
            activity = lambda: (
                RegistryUploadHttpEntrypoint.handle_business_data_maintenance_activity_request(
                    shell
                )
            )
            queue = dispatch.ComplaintDispatch(root)
            ids = {row["operation_id"] for row in queue.status()["jobs"]}
            self.assertEqual(len(ids), 2)
            if missing_queue_row:
                with queue.connect() as db:
                    db.execute(
                        "DELETE FROM jobs WHERE operation_id=?", (receipt["run_id"],)
                    )
                with self.assertRaises(ValueError):
                    dispatch.switch_owner(root, "legacy")
            self.assertEqual(activity()["jobs"], [])
            options = dict(
                systemd=systemd,
                activity_reader=activity,
                proc_root=proc,
                actor="stand",
                reason="verify retained jobs",
                window_id="complaints-exact-window",
            )
            with (
                patch.object(lifecycle, "_cron_entries", return_value=[]),
                patch.object(maintenance, "_cron_entries", return_value=[]),
            ):
                paused = lifecycle.pause(root, **options)
                self.assertTrue(paused["quiet"])
                self.assertEqual(dispatch.drain(root)["reason"], "skipped_maintenance")
                if missing_queue_row:
                    prior = manual.submit_selected(
                        fixture.body("manual", "before-window")
                    )
                    self.assertEqual(prior["run_id"], receipt["run_id"])
                    manual.recover_dispatch()
                    auto.recover_dispatch()
                    command = Path(__file__).with_name("feedbacks_complaints_worker.py")
                    daemon = subprocess.run(
                        [
                            sys.executable,
                            str(command),
                            "--runtime-dir",
                            str(root),
                            "--once",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=True,
                    )
                    self.assertEqual(
                        json.loads(daemon.stdout)["reason"], "skipped_maintenance"
                    )
                    self.assertEqual(queue.status()["pending"], 1)
                else:
                    self.assertEqual(queue.status()["pending"], 2)
                with self.assertRaises(dispatch.ComplaintDeferred):
                    manual.submit_selected(fixture.body("late", "inside-window"))
                readback = maintenance.maintenance_status(
                    root,
                    systemd=status_fixture.FakeSystemd(),
                    schedules=SimpleNamespace(
                        read_all=lambda: {"feedback_complaints": schedules()}
                    ),
                    proc_root=proc,
                )
                self.assertEqual(
                    readback["runtime_schedules"]["feedback_complaints"]["active_runs"],
                    [],
                )
                self.assertTrue(readback["quiet"])
                self.assertTrue(
                    lifecycle.resume(root, **options)["exact_prior_state_restored"]
                )
            self.assertEqual(
                manual.submit_selected(fixture.body("manual", "before-window"))[
                    "run_id"
                ],
                receipt["run_id"],
            )
            with fixture.dom_transport(base, root):
                dispatch.drain(root)
            self.assertEqual(queue.status()["pending"], 0)
            self.assertEqual(effects, ["manual", "scheduled"])


if __name__ == "__main__":
    unittest.main()
