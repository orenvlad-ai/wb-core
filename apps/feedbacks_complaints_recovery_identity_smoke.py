"""Counterexamples for immutable selection, exact readback and native retries.
Only loopback writes and synthetic browser transport; actual queue/native drivers.
"""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from contextlib import contextmanager
from datetime import datetime, timezone
import copy
import json
import os
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from apps.feedbacks_complaints_isolation_smoke import (
    fixture,
    simulator,
    dom_transport,
    body,
)
from apps.sheet_vitrina_v1_feedbacks_auto_complaints_smoke import (
    FakeFeedbacksBlock,
    FakeAiBlock,
    _row,
)
from apps import seller_portal_feedbacks_complaints_status_sync as status
from apps import seller_portal_feedbacks_complaint_submit as submit
from packages.application import feedback_complaints_dispatch as dispatch
from packages.application.feedback_complaints_readback import exact_fresh_confirmation
from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import (
    SheetVitrinaV1FeedbacksAutoComplaintsBlock,
)

NOW = datetime(2026, 5, 8, 8, tzinfo=timezone.utc)


def wake(runtime):
    with dispatch.ComplaintDispatch(runtime).connect() as db:
        db.execute("UPDATE jobs SET ready_after=0")


def auto_block(runtime, manual, ids, cap=1):
    provider = FakeFeedbacksBlock(
        [_row(identity, "2026-05-08T06:30:00Z", 1) for identity in ids]
    )
    ai = FakeAiBlock({identity: "yes" for identity in ids})
    block = SheetVitrinaV1FeedbacksAutoComplaintsBlock(
        runtime_dir=runtime,
        feedbacks_block=provider,
        feedbacks_ai_block=ai,
        complaints_block=manual,
        now_factory=lambda: NOW,
    )
    block.store.save_schedules(
        [{"id": "one", "enabled": True, "hard_cap_per_run": cap}]
    )
    block.recover_dispatch()
    accepted = block._start_run(
        block.store.read()["schedules"][0],
        trigger_source="scheduled",
        due_at=NOW,
        async_run=False,
    )
    return block, accepted


def immutable_selection():
    for cap, original in ((1, ["first"]), (2, ["first", "second"])):
        with TemporaryDirectory() as tmp, simulator() as (base, effects):
            runtime = Path(tmp)
            manual = fixture(runtime, base)
            queue = dispatch.ComplaintDispatch(runtime)
            auto, accepted = auto_block(runtime, manual, original, cap)
            # cap1 stops after a confirmed POST, at status sync. cap2 loses the
            # second POST reply after first confirmation. Both retain exact IDs.
            if cap == 1:
                good_sync = manual.status_sync_runner
                manual.status_sync_runner = lambda payload: {
                    "errors": [{"stage": "session", "code": "2fa_required"}],
                    "session": {"ok": False},
                }
                with dom_transport(base, runtime):
                    dispatch.drain(runtime)
                manual.status_sync_runner = good_sync
            else:

                def lose_second(identity):
                    if identity == "second":
                        raise RuntimeError("lost second response")

                with dom_transport(base, runtime, after_post=lose_second):
                    dispatch.drain(runtime)
            assert effects == original, (cap, effects)
            frozen = queue.selection(accepted["run_id"] + "_submit")
            assert frozen["selected_ids"] == original and frozen["hard_cap"] == cap
            assert auto.store.get_run(accepted["run_id"])["status"] == "queued"
            # Source/AI now presents different candidates. Neither may be read
            # or used to reset the per-operation cap on continuation.
            auto.feedbacks_block.rows = [
                _row("new-after-interruption", "2026-05-08T06:40:00Z", 1)
            ]
            auto.feedbacks_ai_block.statuses = {"new-after-interruption": "yes"}
            # The actual lower submit preparation also consumes the frozen AI
            # artifact; it does not ask AI again when resuming a selected row.
            cfg = submit.SubmitConfig(
                "2026-05-01",
                "2026-05-08",
                (1,),
                "all",
                10,
                1,
                True,
                True,
                True,
                False,
                False,
                runtime,
                runtime / "no-session",
                Path("/unused"),
                runtime,
                "http://127.0.0.1",
                True,
                5000,
                False,
                target_feedback_id=original[0],
                operation_id=accepted["run_id"] + "_submit",
            )
            with (
                patch.object(
                    submit,
                    "load_api_feedback_rows",
                    return_value={
                        "success": True,
                        "rows": [_row(original[0], "2026-05-08T06:30:00Z", 1)],
                    },
                ),
                patch.object(
                    submit,
                    "analyze_feedback_rows",
                    side_effect=AssertionError("lower AI reselected"),
                ),
            ):
                lower = submit.run_submit(cfg)
            assert lower["ai"]["source"] == "immutable_operation_selection"
            with (
                patch.object(
                    auto.feedbacks_block,
                    "build",
                    side_effect=AssertionError("source reselected"),
                ),
                patch.object(
                    auto.feedbacks_ai_block,
                    "analyze",
                    side_effect=AssertionError("AI reselected"),
                ),
            ):
                wake(runtime)
                with dom_transport(base, runtime):
                    dispatch.drain(runtime)
            final = auto.store.get_run(accepted["run_id"])
            assert effects == original and final["submitted_count"] == cap, (
                effects,
                final,
            )
            assert queue.status()["pending"] == 0
            try:
                queue.freeze_selection(
                    accepted["run_id"] + "_submit", {**frozen, "selected_ids": ["new"]}
                )
            except ValueError:
                pass
            else:
                raise AssertionError("immutable selection changed")


@contextmanager
def real_status_transport(runtime, my, session=None):
    session = session or {
        "ok": True,
        "status": "session_valid",
        "supplier_context": {"current_supplier_id": "fixture"},
    }
    page = SimpleNamespace(set_default_timeout=lambda *args: None, on=lambda *args: None)
    context = SimpleNamespace(new_page=lambda: page, close=lambda: None)
    browser = SimpleNamespace(new_context=lambda **kwargs: context, close=lambda: None)

    @contextmanager
    def playwright():
        yield SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kwargs: browser))

    storage = runtime / "synthetic-session.json"
    storage.write_text("{}")
    with (
        patch.dict(
            os.environ,
            {
                "SELLER_PORTAL_CANONICAL_SUPPLIER_ID": "fixture",
                "SELLER_PORTAL_STORAGE_STATE_PATH": str(storage),
            },
        ),
        patch.object(status, "check_session", return_value=copy.deepcopy(session)),
        patch.object(status, "read_storage_state_supplier_context", return_value={}),
        patch.object(status, "sync_playwright", side_effect=playwright),
        patch.object(status, "scout_my_complaints", return_value=copy.deepcopy(my)),
    ):
        yield


def report_for(runtime, payload):
    return status.run_status_sync_for_runtime(
        runtime_dir=runtime,
        write_artifacts=False,
        run_id=payload["run_id"],
        record_statuses="all",
        expected_seller_id=payload.get("expected_seller_id", "fixture"),
        exact_feedback_id=payload.get("exact_feedback_id", "target"),
    )


def observed_complaint_beyond_other_tab_limit():
    with TemporaryDirectory() as directory:
        runtime = Path(directory)
        dispatch.switch_owner(runtime, "isolated")
        journal = status.JsonFileFeedbacksComplaintJournal(runtime)
        journal.create_or_update({"feedback_id": "target", "complaint_status": "waiting_response"})
        tabs = {"success": True, "pending": {"rows": [{"feedback_id": "other"}],
                "collection_stats": {"overflow_feedback_ids": ["target"]}},
                "answered": {"rows": [{"feedback_id": "target", "decision_label": "approved"}]}}
        with real_status_transport(runtime, tabs):
            report = report_for(runtime, {"run_id": "fixture-limit"})
        assert not report["errors"] and not report["updates"]
        assert journal.list_records()[0]["complaint_status"] == "waiting_response"
        try:
            exact_fresh_confirmation(report, feedback_id="target", seller_id="fixture", request_id="fixture-limit")
        except dispatch.ComplaintDeferred:
            pass
        else:
            raise AssertionError("another observed complaint was discarded at the tab limit")

        tabs["pending"]["collection_stats"]["overflow_feedback_ids"] = ["another-feedback"]
        with real_status_transport(runtime, tabs):
            unrelated = report_for(runtime, {"run_id": "fixture-unrelated-limit"})
        assert not unrelated["errors"] and len(unrelated["updates"]) == 1
        assert unrelated["aggregate"].get("ambiguous_targets", 0) == 0


def exact_readback_counterexamples():
    def my(rows):
        return {"success": True, "pending": {"rows": rows}, "answered": {"rows": []}}

    with TemporaryDirectory() as tmp, simulator() as (base, effects):
        runtime = Path(tmp)
        manual = fixture(runtime, base)
        queue = dispatch.ComplaintDispatch(runtime)
        saved = manual.submit_selected(body("target", "target-key"))
        with dom_transport(base, runtime, lose=True):
            dispatch.drain(runtime)
        assert effects == ["target"]
        # Stale local positivity must not substitute for a fresh WB response.
        manual.journal.update_status("target", status="waiting_response")
        original = manual.journal.find_by_feedback_id("target")
        shared = {
            "review_text_snippet": original.get("review_text"),
            "product_title": original.get("product_name"),
            "supplier_article": original.get("supplier_article"),
            "complaint_reason": original.get("wb_category_label"),
            "complaint_description": original.get("complaint_text"),
        }
        cases = [
            (my([{**shared, "feedback_id": "different"}]), None),
            (my([shared]), None),
            (my([{"feedback_id": "target"}, {"feedback_id": "target"}]), None),
            (
                my(
                    [
                        {
                            "feedback_id": "target",
                            "hidden_ids": {"feedback_id": "different"},
                        }
                    ]
                ),
                None,
            ),
            (my([{"feedback_id": "target", "seller_id": "foreign"}]), None),
            (
                my([{"feedback_id": "target"}]),
                {"ok": True, "supplier_context": {"current_supplier_id": "foreign"}},
            ),
            (my([{"feedback_id": "target"}]), {"ok": True, "supplier_context": {}}),
        ]
        manual.status_sync_runner = lambda payload: report_for(runtime, payload)
        for remote, session in cases:
            wake(runtime)
            with real_status_transport(runtime, remote, session):
                dispatch.drain(runtime)
            assert queue.effect("target")["state"] == "unconfirmed" and effects == [
                "target"
            ]
            assert manual.get_submit_job(saved["run_id"])["status"] == "queued"
        wake(runtime)
        with real_status_transport(
            runtime, my([{"hidden_ids": {"feedback_id": "target"}}])
        ):
            dispatch.drain(runtime)
        assert queue.effect("target")["state"] == "confirmed" and effects == ["target"]
        assert manual.get_submit_job(saved["run_id"])["submitted_count"] == 1
        # Same text with explicit different ID and composite ties reject even
        # in legacy helper use; they cannot contaminate a subsequent journal.
        record = {
            "feedback_id": "local",
            "review_text": "same detailed review text",
            "product_name": "identical product title long",
            "supplier_article": "sku1",
            "wb_category_label": "Other",
            "complaint_text": "identical complaint description long",
        }
        row = {
            "feedback_id": "foreign",
            "review_text_snippet": record["review_text"],
            "product_title": record["product_name"],
            "supplier_article": "sku1",
            "complaint_reason": "Other",
            "complaint_description": record["complaint_text"],
        }
        assert status._match_complaint_row_to_record(row, [record]) is None
        row.pop("feedback_id")
        assert (
            status._match_complaint_row_to_record(
                row, [record, {**record, "feedback_id": "second"}]
            )
            is None
        )
        stale = {
            "run_id": "old",
            "finished_at": "2026-05-08T08:00:00Z",
            "readback_contract": "seller_feedback_exact_v1",
        }
        try:
            exact_fresh_confirmation(
                stale, feedback_id="target", seller_id="fixture", request_id="new"
            )
        except dispatch.ComplaintDeferred:
            pass
        else:
            raise AssertionError("stale response accepted")

    with TemporaryDirectory() as tmp, simulator() as (base, effects):
        runtime = Path(tmp)
        manual = fixture(runtime, base)
        queue = dispatch.ComplaintDispatch(runtime)
        queue.prepare_effect("uncertain", "original-send", {"seller_id": "fixture"})
        manual.journal.create_or_update(
            {
                "feedback_id": "uncertain",
                "submit_run_id": "original-send",
                "complaint_status": "waiting_response",
            }
        )
        dispatch.switch_owner(runtime, "shadow")
        dispatch.shadow_import(runtime)
        assert queue.effect("uncertain")["state"] == "unconfirmed"


def native_reports_defer():
    # Real driver contracts, not exceptions substituted for reports.
    failures = [
        {
            "errors": [
                {"stage": "automation_lock", "code": "seller_portal_automation_busy"}
            ]
        },
        {
            "errors": [{"stage": "session_capability", "code": "2fa_required"}],
            "session": {"ok": False},
        },
        {"errors": [{"stage": "my_complaints_navigation", "code": "login_required"}]},
        TimeoutError("synthetic browser stalled"),
    ]
    for failed in failures:
        with TemporaryDirectory() as tmp, simulator() as (base, effects):
            runtime = Path(tmp)
            manual = fixture(runtime, base)
            queue = dispatch.ComplaintDispatch(runtime)
            accepted = manual.submit_selected(body("manual", "manual-key"))
            with patch.object(
                submit,
                "run_submit",
                **(
                    {"side_effect": failed}
                    if isinstance(failed, Exception)
                    else {"return_value": failed}
                ),
            ):
                dispatch.drain(runtime)
            assert (
                manual.get_submit_job(accepted["run_id"])["status"] == "queued"
                and effects == []
            )
            wake(runtime)
            with dom_transport(base, runtime):
                dispatch.drain(runtime)
            assert effects == ["manual"] and queue.status()["pending"] == 0
        with TemporaryDirectory() as tmp, simulator() as (base, effects):
            runtime = Path(tmp)
            manual = fixture(runtime, base)
            auto, accepted = auto_block(runtime, manual, ["automatic"])
            with patch.object(
                submit,
                "run_submit",
                **(
                    {"side_effect": failed}
                    if isinstance(failed, Exception)
                    else {"return_value": failed}
                ),
            ):
                dispatch.drain(runtime)
            assert (
                auto.store.get_run(accepted["run_id"])["status"] == "queued"
                and effects == []
            )
            wake(runtime)
            with dom_transport(base, runtime):
                dispatch.drain(runtime)
            assert effects == ["automatic"]
        with TemporaryDirectory() as tmp, simulator() as (base, effects):
            runtime = Path(tmp)
            manual = fixture(runtime, base)
            good = manual.status_sync_runner

            def fail_status(payload):
                if isinstance(failed, Exception):
                    raise failed
                return failed

            manual.status_sync_runner = fail_status
            accepted = manual.sync_status({"record_statuses": "all"})
            dispatch.drain(runtime)
            assert manual.get_sync_status_job(accepted["run_id"])["status"] == "queued"
            manual.status_sync_runner = good
            wake(runtime)
            dispatch.drain(runtime)
            assert manual.get_sync_status_job(accepted["run_id"])["status"] == "success"
    # Produce an auth report with the actual native driver, then exercise its
    # status queue through the same central classification path.
    with TemporaryDirectory() as tmp, simulator() as (base, effects):
        runtime = Path(tmp)
        manual = fixture(runtime, base)
        manual.journal.create_or_update(
            {"feedback_id": "target", "complaint_status": "error"}
        )
        manual.status_sync_runner = lambda payload: report_for(runtime, payload)
        accepted = manual.sync_status({"record_statuses": "all"})
        remote = {
            "success": True,
            "pending": {"rows": [{"feedback_id": "target"}]},
            "answered": {"rows": []},
        }
        with real_status_transport(
            runtime,
            remote,
            {
                "ok": False,
                "status": "2fa_required",
                "supplier_context": {"current_supplier_id": "fixture"},
            },
        ):
            dispatch.drain(runtime)
        assert manual.get_sync_status_job(accepted["run_id"])["status"] == "queued"
        wake(runtime)
        with real_status_transport(runtime, remote):
            dispatch.drain(runtime)
        assert manual.get_sync_status_job(accepted["run_id"])["status"] == "success"


def answered_scout_status_preserved():
    from apps.seller_portal_feedbacks_complaints_scout import parse_complaint_candidate

    for text, decision, expected in (
        ("Жалоба удовлетворена", "approved", "satisfied"),
        ("Жалоба отклонена", "rejected", "rejected"),
    ):
        with TemporaryDirectory() as tmp, simulator() as (base, effects):
            runtime = Path(tmp)
            manual = fixture(runtime, base)
            queue = dispatch.ComplaintDispatch(runtime)
            identity = "feedback-" + decision + "-1234"
            saved = manual.submit_selected(body(identity, "request-" + decision))
            with dom_transport(base, runtime, lose=True):
                dispatch.drain(runtime)
            parsed = parse_complaint_candidate(
                {"text": text, "attrs": {"feedback-id": identity}}
            )
            assert parsed["decision_label"] == decision and "decision" not in parsed
            assert parsed["hidden_ids"]["feedback_id"] == identity
            remote = {
                "success": True,
                "pending": {"rows": []},
                "answered": {"rows": [parsed]},
            }
            manual.status_sync_runner = lambda payload: report_for(runtime, payload)
            wake(runtime)
            with real_status_transport(runtime, remote):
                dispatch.drain(runtime)
            assert effects == [identity]
            assert (
                manual.journal.find_by_feedback_id(identity)["complaint_status"]
                == expected
            )
            assert json.loads(queue.effect(identity)["evidence"])["status"] == expected
            assert manual.get_submit_job(saved["run_id"])["submitted_count"] == 1


def owner_flock_races():
    import threading
    from urllib.request import Request, urlopen

    for destination in ("paused", "legacy"):
        with TemporaryDirectory() as tmp, simulator() as (base, effects):
            runtime = Path(tmp)
            dispatch.switch_owner(runtime, "isolated")
            queue = dispatch.ComplaintDispatch(runtime)
            queue.enqueue("race-original", "probe", {})
            dispatch._AUTHORIZERS[str(runtime.resolve())] = lambda context: "fixture"
            waiting = threading.Event()
            proceed = threading.Event()
            result = []
            native_flock = dispatch.fcntl.flock
            owner_inode = (runtime / ".feedbacks-complaints-worker.lock").stat().st_ino

            def before_worker_lock(fd, operation):
                if (
                    threading.current_thread().name == "race-complaint-worker"
                    and os.fstat(fd).st_ino == owner_inode
                ):
                    waiting.set()
                    assert proceed.wait(3)
                return native_flock(fd, operation)

            def external(identity, payload):
                with urlopen(
                    Request(
                        base + "/submit",
                        method="POST",
                        data=json.dumps({"feedback_id": "should-not-send"}).encode(),
                    ),
                    timeout=2,
                ) as response:
                    response.read()

            with patch.object(dispatch.fcntl, "flock", side_effect=before_worker_lock):
                worker = threading.Thread(
                    name="race-complaint-worker",
                    target=lambda: result.append(queue.run_one({"probe": external})),
                )
                worker.start()
                assert waiting.wait(2)
                if destination == "legacy":
                    # A legitimate downgrade requires a fully drained queue.
                    with queue.connect() as db:
                        db.execute("UPDATE jobs SET state='completed'")
                dispatch.switch_owner(runtime, destination)
                proceed.set()
                worker.join(3)
                assert not worker.is_alive()
            assert result == [
                {"status": "waiting", "reason": "complaint_owner_not_isolated"}
            ], result
            assert effects == []
            with queue.connect() as db:
                assert db.execute("SELECT attempts FROM jobs").fetchone()[0] == 0
            token = dispatch._EXECUTION.set(
                {"operation_id": "race-original", "kind": "probe", "payload": {}}
            )
            try:
                try:
                    dispatch.require_authority(runtime)
                except dispatch.ComplaintDeferred as error:
                    assert "owner_changed" in str(error)
                else:
                    raise AssertionError(
                        "queued authority bypassed paused/legacy owner"
                    )
            finally:
                dispatch._EXECUTION.reset(token)


def actual_tick_does_not_starve_due_schedules():
    from datetime import timedelta
    from concurrent.futures import ThreadPoolExecutor

    with TemporaryDirectory() as tmp, simulator() as (base, effects):
        runtime = Path(tmp)
        manual = fixture(runtime, base)
        queue = dispatch.ComplaintDispatch(runtime)
        clock = [datetime(2026, 5, 8, 6, tzinfo=timezone.utc)]
        provider = FakeFeedbacksBlock([])
        auto = SheetVitrinaV1FeedbacksAutoComplaintsBlock(
            runtime_dir=runtime,
            feedbacks_block=provider,
            feedbacks_ai_block=FakeAiBlock({}),
            complaints_block=manual,
            now_factory=lambda: clock[0],
        )
        auto.store.save_schedules(
            [
                {
                    "id": "first",
                    "enabled": True,
                    "timezone": "UTC",
                    "local_time_hhmm": "07:00",
                },
                {
                    "id": "second",
                    "enabled": True,
                    "timezone": "UTC",
                    "local_time_hhmm": "08:00",
                },
            ]
        )
        auto.recover_dispatch()
        clock[0] = datetime(2026, 5, 8, 7, 15, tzinfo=timezone.utc)
        first_tick = auto.tick(async_run=False)
        assert [run["schedule_id"] for run in first_tick["started_runs"]] == ["first"]
        first_id = first_tick["started_runs"][0]["run_id"]

        def authorize(context):
            if context["operation_id"] == first_id:
                raise dispatch.ComplaintDeferred("fixture_2fa_pending")
            return "fixture"

        dispatch._AUTHORIZERS[str(runtime.resolve())] = authorize
        dispatch.drain(runtime)
        clock[0] = datetime(2026, 5, 8, 9, tzinfo=timezone.utc)
        second_tick = auto.tick(async_run=False)
        assert [run["schedule_id"] for run in second_tick["started_runs"]] == [
            "second"
        ], second_tick
        assert second_tick["started_runs"][0]["run_id"] != first_id
        assert auto.tick(async_run=False)["status"] == "no_due_schedules"
        # Next occurrences are new accepted work despite yesterday's waiting
        # job. Concurrent actual ticks still admit each pair exactly once.
        clock[0] += timedelta(days=1)
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: auto.tick(async_run=False), range(2)))
        native = auto.store.read()["runs"]
        assert len(native) == 4
        assert len({(run["schedule_id"], run["due_at"]) for run in native}) == 4
        assert len({run["run_id"] for run in native}) == 4
        assert auto.tick(async_run=False)["status"] == "no_due_schedules"
        dispatch.drain(runtime)
        assert len(provider.calls) == 3
        assert (
            queue.status()["pending"] == 1
            and queue.status()["jobs"][0]["operation_id"] == first_id
        )
        assert effects == []


def large_selection_after_journal_failure():
    """A lost seventh reply and one failed local write must not drop IDs 8..24."""
    original = [f"case-{i}" for i in range(24)]
    with TemporaryDirectory() as tmp, simulator() as (base, effects):
        runtime = Path(tmp)
        manual = fixture(runtime, base)
        queue = dispatch.ComplaintDispatch(runtime)
        auto, accepted = auto_block(runtime, manual, original, 5)
        auto.sleep_fn = lambda _: None

        def lose_reply(identity):
            if identity == original[6]:
                raise RuntimeError("lost seventh response")

        with dom_transport(base, runtime, after_post=lose_reply):
            dispatch.drain(runtime)
        assert effects == original[:7]
        wake(runtime)
        with patch.object(manual.journal, "update_status", side_effect=OSError("disk unavailable")), dom_transport(base, runtime):
            dispatch.drain(runtime)
        assert effects == original[:7] and queue.effect(original[6])["state"] != "confirmed"
        assert auto.store.get_run(accepted["run_id"])["status"] == "queued"
        with patch.object(auto.feedbacks_ai_block, "analyze", side_effect=AssertionError("reselection")), dom_transport(base, runtime):
            wake(runtime)
            dispatch.drain(runtime)
            dispatch.drain(runtime)
        final = auto.store.get_run(accepted["run_id"])
        assert final["submitted_count"] == len(original) and effects == original, (effects, final["status"])
        assert manual.journal.find_by_feedback_id(original[6])["complaint_status"] == "waiting_response"
        assert queue.status()["pending"] == 0


def main():
    large_selection_after_journal_failure()
    observed_complaint_beyond_other_tab_limit()
    immutable_selection()
    exact_readback_counterexamples()
    native_reports_defer()
    answered_scout_status_preserved()
    owner_flock_races()
    actual_tick_does_not_starve_due_schedules()
    print(
        "feedbacks_complaints_recovery_identity_smoke: PASS frozen selected IDs/AI/cap with confirmed+unknown effects; fresh exact seller+feedback only; mismatched IDs/ties/missing/foreign identity/stale journal refused; manual/auto/status native busy/login/2FA resume same IDs"
    )


if __name__ == "__main__":
    main()
