"""Local transport fixture: real native receipts/queue/guard/pre-click intent.

DOM primitives are synthetic; final submit is a real POST to loopback. No WB
credentials, browser session or external network are used.
"""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import json
import threading
import time
from contextlib import ExitStack, contextmanager
from tempfile import TemporaryDirectory
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen
from unittest.mock import patch
from types import SimpleNamespace
from apps import seller_portal_automation_guard as guard
from apps import seller_portal_feedbacks_complaint_submit as submit
from packages.application import feedback_complaints_dispatch as dispatch
from packages.application.sheet_vitrina_v1_feedbacks_complaints import (
    SheetVitrinaV1FeedbacksComplaintsBlock,
)


@contextmanager
def simulator():
    effects = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            effects.append(body["feedback_id"])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(effects).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:" + str(server.server_port), effects
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@contextmanager
def dom_transport(base, runtime, *, lose=False, before_send=False, after_post=None):
    text = "Отзыв описывает вскрытую упаковку, а не свойства товара."
    modal = {
        "opened": True,
        "categories": ["Другое"],
        "submit_button_label": "Отправить",
        "description_field_found": True,
    }
    values = {
        "resolve_feedback_actionability": {
            "actionable_row_found": True,
            "visible_row_match": {"match_status": "exact"},
        },
        "build_draft_text": text,
        "click_open_row_menu_complaint_action": {"ok": True},
        "extract_complaint_modal_state": modal,
        "submit_button_state": {"enabled": True},
        "detect_complaint_success_state": {"seen": False},
        "choose_complaint_category": "Другое",
        "click_complaint_category": {"ok": True, "label": "Другое"},
        "wait_for_description_field_ready": True,
        "fill_description_field": {
            "ok": True,
            "value_match": True,
            "value_after_fill": text,
            "value_after_blur": text,
        },
        "description_is_ready_for_submit": True,
        "_complaint_form_action": {"ok": True, "category": "Другое"},
        "extract_visible_submit_messages": [],
        "read_network_status_after_submit": {},
        "inspect_post_submit_row_state": {},
        "classify_submit_result": submit.SUBMIT_RESULT_CONFIRMED_SUCCESS,
        "close_modal_without_submit": "escape",
        "_wait_settle": None,
    }

    def native(config):
        identity = config.target_feedback_id

        def click(*args):
            if before_send:
                raise RuntimeError("transport interrupted before send")
            with urlopen(
                Request(
                    base + "/submit",
                    method="POST",
                    data=json.dumps({"feedback_id": identity}).encode(),
                ),
                timeout=2,
            ) as response:
                response.read()
            if after_post:
                after_post(identity)
            if lose:
                raise RuntimeError("simulated lost response after accepted POST")
            return {"ok": True}

        try:
            lock = guard.acquire_seller_portal_automation_lock(
                runtime_dir=runtime,
                owner="complaint_submit",
                purpose="one_feedback",
                run_id=config.operation_id,
            )
        except guard.SellerPortalAutomationBusy:
            return {"errors": [{"code": guard.BUSY_CODE}]}
        try:
            with patch.object(
                submit, "click_final_complaint_submit", side_effect=click
            ):
                result = submit.submit_one_candidate(
                    SimpleNamespace(on=lambda *args: None),
                    config,
                    {"feedback_id": identity, "ai": {"reason": text, "category_label": "Другое"}},
                    {"feedback_id": identity},
                    {},
                    block_holder[0].journal,
                    run_id=config.operation_id,
                    session_seller=dispatch.require_authority(runtime),
                )
        finally:
            lock.release()
        return {
            "candidates": [{"feedback_id": identity, "modal": result}],
            "aggregate": {},
            "errors": [],
        }

    with ExitStack() as stack:
        for key, value in values.items():
            stack.enter_context(patch.object(submit, key, return_value=value))
        stack.enter_context(patch.object(submit, "run_submit", side_effect=native))
        stack.enter_context(
            patch.object(submit, "write_report_artifacts", return_value={})
        )
        yield


block_holder = []


def body(identity, key):
    return {
        "feedback_ids": [identity],
        "date_from": "2026-05-01",
        "date_to": "2026-05-08",
        "stars": [1],
        "max_submit": 1,
        "request_key": key,
        "account_id": "fixture",
        "requested_by": "operator",
    }


def fixture(runtime, base):
    def readback(payload):
        with guard.seller_portal_automation_lock(
            runtime_dir=runtime,
            owner="complaint_reconcile",
            purpose="status",
            run_id=payload["run_id"],
        ):
            with urlopen(base + "/status", timeout=2) as response:
                ids = json.load(response)
        from datetime import datetime, timezone
        return {"aggregate": {}, "errors": [], "run_id": payload["run_id"],
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "readback_contract": "seller_feedback_exact_v1",
            "session": {"ok": True, "live_supplier_context": {"current_supplier_id": "fixture"}},
            "my_complaints": {"success": True, "pending": {"rows": [{"feedback_id": identity} for identity in ids]}, "answered": {"rows": []}}}

    block = SheetVitrinaV1FeedbacksComplaintsBlock(
        runtime_dir=runtime, status_sync_runner=readback
    )
    block_holder[:] = [block]
    dispatch._AUTHORIZERS[str(runtime.resolve())] = lambda context: "fixture"
    dispatch.switch_owner(runtime, "isolated")
    block.recover_dispatch()
    return block


def test_native_effect_recovery():
    with TemporaryDirectory() as tmp, simulator() as (base, effects):
        runtime = Path(tmp)
        block = fixture(runtime, base)
        queue = dispatch.ComplaintDispatch(runtime)
        first = block.submit_selected(body("first", "request-1"))
        second = block.submit_selected(body("second", "request-2"))
        assert first["run_id"] != second["run_id"] and queue.status()["pending"] == 2
        with dom_transport(base, runtime, lose=True):
            result = dispatch.drain(runtime)
        assert effects == ["first"], effects
        assert queue.effect("first")["state"] == "unconfirmed"
        # A lost response did not finish or replace the accepted native ID.
        assert block.get_submit_job(first["run_id"])["status"] == "queued"
        block = fixture(runtime, base)
        with queue.connect() as db:
            db.execute("UPDATE jobs SET ready_after=0")
        assert (
            block.submit_selected(body("first", "request-1"))["run_id"]
            == first["run_id"]
        )
        with dom_transport(base, runtime):
            dispatch.drain(runtime)
        assert effects == ["first", "second"], effects
        assert (
            queue.status()["pending"] == 0
            and queue.effect("first")["state"] == "confirmed"
        ), (
            queue.status(),
            queue.effect("first"),
            block.get_submit_job(first["run_id"]),
        )
        assert block.get_submit_job(first["run_id"])["submitted_count"] == 1
        # Restoring a caller/retrying the original command cannot send again.
        block.submit_selected(body("first", "request-1"))
        dispatch.drain(runtime)
        assert effects == ["first", "second"]
    with TemporaryDirectory() as tmp, simulator() as (base, effects):
        runtime = Path(tmp)
        block = fixture(runtime, base)
        saved = block.submit_selected(body("never-sent", "request-3"))
        with dom_transport(base, runtime, before_send=True):
            dispatch.drain(runtime)
        assert effects == []
        dispatch.drain(runtime)
        assert (
            effects == []
            and dispatch.ComplaintDispatch(runtime).status()["pending"] == 1
        )
        try:
            dispatch.switch_owner(runtime, "legacy")
        except ValueError as exc:
            assert "reconciliation" in str(exc)
        else:
            raise AssertionError("unsafe rollback admitted")
        dispatch.switch_owner(runtime, "paused")
        assert block.get_submit_job(saved["run_id"])["status"] == "queued"


def test_guard_operations_and_priority():
    with TemporaryDirectory() as tmp:
        runtime = Path(tmp)
        first = guard.acquire_seller_portal_automation_lock(
            runtime_dir=runtime, owner="complaints", purpose="submit", run_id="one"
        )
        try:
            try:
                guard.acquire_seller_portal_automation_lock(
                    runtime_dir=runtime,
                    owner="complaints",
                    purpose="submit",
                    run_id="two",
                )
            except guard.SellerPortalAutomationBusy:
                pass
            else:
                raise AssertionError("different run IDs reentered one PID")
            nested = guard.acquire_seller_portal_automation_lock(
                runtime_dir=runtime, owner="complaints", purpose="submit", run_id="one"
            )
            assert nested.reentrant
            nested.release()
            assert guard.current_lock_status(runtime)["busy"]
            acquired = []

            def source():
                with guard.seller_portal_automation_lock(
                    runtime_dir=runtime,
                    owner="search_funnel_source",
                    purpose="source",
                    run_id="source",
                    wait_seconds=2,
                ):
                    acquired.append("source")
                    time.sleep(0.03)

            thread = threading.Thread(target=source)
            thread.start()
            time.sleep(0.03)
        finally:
            first.release()
        with guard.seller_portal_automation_lock(
            runtime_dir=runtime,
            owner="complaints",
            purpose="submit",
            run_id="next",
            wait_seconds=2,
        ):
            acquired.append("complaint")
        thread.join()
        assert acquired == ["source", "complaint"], acquired
        # Inverse intersection: active source holds, complaint cannot enter.
        with guard.seller_portal_automation_lock(
            runtime_dir=runtime,
            owner="transit_source",
            purpose="source",
            run_id="transit",
        ):
            errors = []

            def complaint():
                try:
                    guard.acquire_seller_portal_automation_lock(
                        runtime_dir=runtime,
                        owner="complaints",
                        purpose="submit",
                        run_id="manual",
                        wait_seconds=0.05,
                    )
                except guard.SellerPortalAutomationBusy:
                    errors.append(True)

            thread = threading.Thread(target=complaint)
            thread.start()
            thread.join()
            assert errors == [True]


def main():
    test_guard_operations_and_priority()
    test_native_effect_recovery()
    test_actual_sources_with_native_jobs()
    print(
        "feedbacks_complaints_isolation_smoke: PASS native queue + exact-ID restart; loopback effects first=1 second=1 before-send=0; source priority in both orders; same-PID exclusion; nested ownership; safe paused rollback"
    )


# Actual source callers, replacing only their remote/browser transports.
@contextmanager
def actual_source(kind, runtime, entered, release, observed):
    from apps import seller_portal_web_source_collect as collector
    from packages.adapters import seller_portal_transit_costs as transit
    import playwright.sync_api
    from contextlib import redirect_stdout
    import io

    def inside():
        assert guard.current_lock_status(runtime)["busy"]
        observed.append(kind)
        entered.set()
        assert release.wait(3), "source fixture release timed out"

    with ExitStack() as stack:
        if kind in {"search", "funnel"}:
            source_key = (
                "web_source_snapshot" if kind == "search" else "seller_funnel_snapshot"
            )

            def collect(**kwargs):
                inside()
                return {
                    "items": [{"nm_id": 101, "view_count": 7}],
                    "source_key": source_key,
                    "snapshot_date": "2026-05-08",
                }

            stack.enter_context(
                patch.object(
                    collector,
                    "_load_env_file",
                    return_value={"SELLER_PORTAL_CANONICAL_SUPPLIER_ID": "fixture"},
                )
            )
            stack.enter_context(
                patch.object(collector, "search_candidate_nm_ids", return_value=[101])
            )
            stack.enter_context(
                patch.object(collector, "collect_web_source", side_effect=collect)
            )
            stack.enter_context(
                patch.object(
                    sys,
                    "argv",
                    [
                        "collector",
                        "--runtime-dir",
                        str(runtime),
                        "--source-key",
                        source_key,
                        "--date",
                        "2026-05-08",
                        "--bot-dir",
                        str(runtime),
                        "--canonical-env",
                        str(runtime / "unused"),
                    ],
                )
            )

            def run():
                with redirect_stdout(io.StringIO()):
                    collector.main()
        else:
            storage = runtime / "session.json"
            storage.write_text("{}")
            stack.enter_context(
                patch.dict(
                    "os.environ", {"SELLER_PORTAL_STORAGE_STATE_PATH": str(storage)}
                )
            )
            locator = SimpleNamespace(count=lambda: 1)
            locator.first = locator
            page = SimpleNamespace(
                set_default_timeout=lambda *a: None,
                on=lambda *a: None,
                goto=lambda *a, **k: inside(),
                wait_for_load_state=lambda *a, **k: None,
                wait_for_timeout=lambda *a: None,
                locator=lambda *a: locator,
            )
            context = SimpleNamespace(new_page=lambda: page, close=lambda: None)
            browser = SimpleNamespace(
                new_context=lambda **k: context, close=lambda: None
            )

            @contextmanager
            def playwright():
                yield SimpleNamespace(
                    chromium=SimpleNamespace(launch=lambda **k: browser)
                )

            stack.enter_context(
                patch.object(
                    sys.modules["playwright.sync_api"],
                    "sync_playwright",
                    side_effect=playwright,
                )
            )
            stack.enter_context(
                patch.object(transit, "_looks_like_login", return_value=False)
            )
            stack.enter_context(
                patch.object(
                    transit,
                    "_find_cost_result",
                    return_value={
                        "supply_id": "supply-1",
                        "amount": 12.34,
                        "status": "ok",
                    },
                )
            )

            def run():
                value = transit.SellerPortalTransitCostNetworkJsonSource().fetch_costs(
                    [{"supply_id": "supply-1"}],
                    run_id="transit-real",
                    runtime_dir=runtime,
                    fetched_at="2026-05-08T08:00:00Z",
                )
                assert value == [
                    {"supply_id": "supply-1", "amount": 12.34, "status": "ok"}
                ]

        yield run


def test_actual_sources_with_native_jobs():
    from apps.sheet_vitrina_v1_feedbacks_auto_complaints_smoke import (
        FakeFeedbacksBlock,
        FakeAiBlock,
        _row,
    )
    from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import (
        SheetVitrinaV1FeedbacksAutoComplaintsBlock,
    )
    from datetime import datetime, timezone

    for kind in ("search", "funnel", "transit"):
        with TemporaryDirectory() as tmp, simulator() as (base, effects):
            runtime = Path(tmp)
            manual = fixture(runtime, base)
            queue = dispatch.ComplaintDispatch(runtime)
            auto = SheetVitrinaV1FeedbacksAutoComplaintsBlock(
                runtime_dir=runtime,
                feedbacks_block=FakeFeedbacksBlock(
                    [_row("auto", "2026-05-08T06:30:00Z", 1)]
                ),
                feedbacks_ai_block=FakeAiBlock({"auto": "yes"}),
                complaints_block=manual,
                now_factory=lambda: datetime(2026, 5, 8, 8, tzinfo=timezone.utc),
            )
            auto.store.save_schedules([{"id": "one", "enabled": True}])
            auto.recover_dispatch()
            first = manual.submit_selected(body("manual", "native-manual"))
            auto._start_run(
                auto.store.read()["schedules"][0],
                trigger_source="scheduled",
                due_at=datetime(2026, 5, 8, 8, tzinfo=timezone.utc),
                async_run=False,
            )
            source_entered = threading.Event()
            source_release = threading.Event()
            seen = []
            with actual_source(
                kind, runtime, source_entered, source_release, seen
            ) as source:
                thread = threading.Thread(target=source)
                thread.start()
                assert source_entered.wait(2)
                # API/AI work is permitted while the cabinet belongs to source.
                with patch.object(
                    submit,
                    "load_api_feedback_rows",
                    side_effect=lambda config: {"success": True, "rows": []},
                ):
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
                        runtime / "none",
                        Path("/unused"),
                        runtime,
                        "http://127.0.0.1",
                        True,
                        5000,
                        False,
                    )
                    assert (
                        submit.run_submit(cfg)["final_conclusion"]
                        == "no_safe_candidate"
                    )
                with dom_transport(base, runtime):
                    dispatch.drain(runtime)
                assert effects == [], effects
                source_release.set()
                thread.join(3)
                assert not thread.is_alive()
            with queue.connect() as db:
                db.execute("UPDATE jobs SET ready_after=0")
            with dom_transport(base, runtime):
                dispatch.drain(runtime)
            assert effects == ["manual", "auto"], (kind, effects, queue.status())
            assert seen == [kind] and queue.status()["pending"] == 0
        # Complaint already owns a single send. A real cycle source waits for
        # its completion and wins the next lease before a fresh complaint.
        with TemporaryDirectory() as tmp, simulator() as (base, effects):
            runtime = Path(tmp)
            manual = fixture(runtime, base)
            queue = dispatch.ComplaintDispatch(runtime)
            manual.submit_selected(body("manual", "first"))
            auto = SheetVitrinaV1FeedbacksAutoComplaintsBlock(
                runtime_dir=runtime,
                feedbacks_block=FakeFeedbacksBlock(
                    [_row("auto", "2026-05-08T06:30:00Z", 1)]
                ),
                feedbacks_ai_block=FakeAiBlock({"auto": "yes"}),
                complaints_block=manual,
                now_factory=lambda: datetime(2026, 5, 8, 8, tzinfo=timezone.utc),
            )
            auto.store.save_schedules([{"id": "one", "enabled": True}])
            auto.recover_dispatch()
            auto._start_run(
                auto.store.read()["schedules"][0],
                trigger_source="scheduled",
                due_at=datetime(2026, 5, 8, 8, tzinfo=timezone.utc),
                async_run=False,
            )
            sent = threading.Event()
            finish = threading.Event()
            entered = threading.Event()
            release = threading.Event()
            seen = []

            def pause(identity):
                if identity == "manual":
                    sent.set()
                    assert finish.wait(3)

            with (
                actual_source(kind, runtime, entered, release, seen) as source,
                dom_transport(base, runtime, after_post=pause),
            ):
                worker = threading.Thread(target=lambda: dispatch.drain(runtime))
                worker.start()
                assert sent.wait(2)
                source_thread = threading.Thread(target=source)
                source_thread.start()
                time.sleep(0.05)
                assert not entered.is_set()
                finish.set()
                assert entered.wait(2)
                assert effects == ["manual"]
                worker.join(2)
                assert not worker.is_alive()
                release.set()
                source_thread.join(2)
                assert not source_thread.is_alive()
                with queue.connect() as db:
                    db.execute("UPDATE jobs SET ready_after=0")
                dispatch.drain(runtime)
            assert effects == ["manual", "auto"], (kind, effects, queue.status())
            assert seen == [kind] and queue.status()["pending"] == 0


def test_admission_and_paused_restart():
    from apps.operator_complaint_runs_smoke import (
        fixture as auto_fixture,
        body as auto_body,
        admit as auto_admit,
    )

    with TemporaryDirectory() as tmp:
        runtime = Path(tmp)
        dispatch.switch_owner(runtime, "isolated")
        queue = dispatch.ComplaintDispatch(runtime)
        for number in range(dispatch.MAX_PENDING):
            queue.enqueue("filler-" + str(number), "fixture", {})
        manual = SheetVitrinaV1FeedbacksComplaintsBlock(runtime_dir=runtime)
        for _ in range(2):
            try:
                manual.submit_selected(body("overflow", "overflow-key"))
            except ValueError as exc:
                assert "capacity" in str(exc)
            else:
                raise AssertionError("full queue admitted manual")
        assert not manual.submit_jobs.path.exists()
        auto, scope, _ = auto_fixture(runtime)
        before = auto.store.path.read_bytes()
        for _ in range(2):
            try:
                auto_admit(auto, scope, auto_body(auto))
            except ValueError as exc:
                assert "capacity" in str(exc)
            else:
                raise AssertionError("full queue admitted automatic")
        assert (
            auto.store.path.read_bytes() == before and queue.status()["pending"] == 128
        )
    with TemporaryDirectory() as tmp, simulator() as (base, effects):
        runtime = Path(tmp)
        manual = fixture(runtime, base)
        queue = dispatch.ComplaintDispatch(runtime)
        saved = manual.submit_selected(body("paused-manual", "paused-key"))
        dispatch.switch_owner(runtime, "paused")
        reconstructed = SheetVitrinaV1FeedbacksComplaintsBlock(runtime_dir=runtime)
        assert reconstructed.get_submit_job(saved["run_id"])["status"] == "queued"
        assert (
            dispatch.drain(runtime)["reason"] == "complaint_owner_not_isolated"
            and effects == []
        )
        manual = fixture(runtime, base)
        with dom_transport(base, runtime):
            dispatch.drain(runtime)
        assert (
            effects == ["paused-manual"]
            and manual.get_submit_job(saved["run_id"])["status"] == "success"
        )
    with TemporaryDirectory() as tmp:
        runtime = Path(tmp)
        dispatch.switch_owner(runtime, "isolated")
        auto, scope, provider = auto_fixture(runtime)
        dispatch._AUTHORIZERS[str(runtime.resolve())] = lambda context: "fixture"
        saved = auto_admit(auto, scope, auto_body(auto))
        queue = dispatch.ComplaintDispatch(runtime)
        dispatch.switch_owner(runtime, "paused")
        from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import (
            SheetVitrinaV1FeedbacksAutoComplaintsBlock,
        )

        reconstructed = SheetVitrinaV1FeedbacksAutoComplaintsBlock(
            runtime_dir=runtime,
            feedbacks_block=provider,
            feedbacks_ai_block=auto.feedbacks_ai_block,
            complaints_block=auto.complaints_block,
            now_factory=auto.now_factory,
        )
        assert reconstructed.store.get_run(saved["run_id"])["status"] == "queued"
        assert provider.reads == 0
        dispatch.switch_owner(runtime, "isolated")
        reconstructed.recover_dispatch()
        dispatch.drain(runtime)
        assert provider.reads == 1 and reconstructed.store.get_run(saved["run_id"])[
            "status"
        ] not in {"queued", "running", "error"}, (
            provider.reads,
            reconstructed.store.get_run(saved["run_id"]),
        )
        assert queue.status()["pending"] == 0


def test_fairness_and_live_grants():
    import os
    from packages.adapters import registry_upload_http_entrypoint as http

    with TemporaryDirectory() as tmp, simulator() as (base, effects):
        runtime = Path(tmp)
        manual = fixture(runtime, base)
        queue = dispatch.ComplaintDispatch(runtime)
        first = manual.submit_selected(
            {**body("denied", "one"), "requested_by": "revoked"}
        )
        second = manual.submit_selected(body("allowed", "two"))

        def user(name):
            return (
                None
                if name == "revoked"
                else {
                    "is_active": True,
                    "role": "operator",
                    "allowed_sections": ["feedbacks"],
                }
            )

        app = SimpleNamespace(
            runtime=SimpleNamespace(runtime_dir=runtime),
            load_sheet_vitrina_runtime_user_by_username=user,
        )
        with (
            patch.dict(os.environ, {"SELLER_PORTAL_CANONICAL_SUPPLIER_ID": "fixture"}),
            patch.object(http, "_web_auth_config", return_value={"enabled": False}),
        ):
            dispatch.bind_entrypoint(app)
            assert dispatch.drain(runtime)["reason"] == "complaint_actor_revoked"
            with dom_transport(base, runtime):
                dispatch.drain(runtime)
            assert effects == ["allowed"] and queue.status()["pending"] == 1
            assert manual.get_submit_job(first["run_id"])["status"] == "queued"
            cfg = submit.SubmitConfig(
                "2026-05-01",
                "2026-05-08",
                (1,),
                "all",
                10,
                1,
                True,
                False,
                True,
                False,
                True,
                runtime,
                runtime / "none",
                Path("/unused"),
                runtime,
                "http://127.0.0.1",
                True,
                5000,
                False,
            )
            try:
                submit.run_submit(cfg)
            except dispatch.ComplaintDeferred as exc:
                assert "authority_required" in str(exc)
            else:
                raise AssertionError("isolated direct CLI bypassed queued authority")
            token = dispatch._EXECUTION.set(
                {
                    "operation_id": "current",
                    "kind": "manual",
                    "payload": {"requested_by": "operator", "account_id": "fixture"},
                }
            )
            try:
                try:
                    dispatch.require_authority(
                        runtime,
                        {
                            "ok": True,
                            "supplier_context": {"current_supplier_id": "foreign"},
                        },
                    )
                except dispatch.ComplaintDeferred as exc:
                    assert "seller_session" in str(exc)
                else:
                    raise AssertionError("foreign Seller Portal session allowed")
            finally:
                dispatch._EXECUTION.reset(token)
            with queue.connect() as db:
                db.execute("UPDATE jobs SET ready_after=0")
            app.load_sheet_vitrina_runtime_user_by_username = lambda name: {
                "is_active": True,
                "role": "operator",
                "allowed_sections": ["feedbacks"],
            }
            with dom_transport(base, runtime):
                dispatch.drain(runtime)
            assert effects == ["allowed", "denied"] and queue.status()["pending"] == 0


def test_lost_local_commit_and_rollback_drain():
    with TemporaryDirectory() as tmp, simulator() as (base, effects):
        runtime = Path(tmp)
        block = fixture(runtime, base)
        queue = dispatch.ComplaintDispatch(runtime)
        original = block.submit_jobs._write_payload_unlocked

        def lost_ack(payload):
            original(payload)
            raise OSError("lost native atomic-replace acknowledgment")

        with patch.object(
            block.submit_jobs, "_write_payload_unlocked", side_effect=lost_ack
        ):
            try:
                block.submit_selected(body("repair", "repair-key"))
            except OSError:
                pass
            else:
                raise AssertionError("fault injection did not fire")
        # Native receipt survived; cross-file queue transaction rolled back.
        assert queue.status()["pending"] == 0
        saved = block.submit_selected(body("repair", "repair-key"))
        assert queue.status()["pending"] == 1
        second = block.submit_selected(body("rollback-second", "second-key"))
        dispatch.switch_owner(runtime, "draining")
        try:
            block.submit_selected(body("rejected-new", "new-key"))
        except dispatch.ComplaintDeferred as exc:
            assert "draining" in str(exc)
        else:
            raise AssertionError("rollback accepted new work")
        try:
            dispatch.switch_owner(runtime, "legacy")
        except ValueError as exc:
            assert "reconciliation" in str(exc)
        else:
            raise AssertionError("downgraded with accepted backlog")
        with dom_transport(base, runtime, lose=True):
            dispatch.drain(runtime)
        assert (
            effects == ["repair"] and queue.effect("repair")["state"] == "unconfirmed"
        )
        try:
            dispatch.switch_owner(runtime, "legacy")
        except ValueError:
            pass
        else:
            raise AssertionError("downgraded unknown effect")
        with queue.connect() as db:
            db.execute("UPDATE jobs SET ready_after=0")
        with dom_transport(base, runtime):
            dispatch.drain(runtime)
        assert (
            effects == ["repair", "rollback-second"] and queue.status()["pending"] == 0
        )
        before = block.submit_jobs.path.read_bytes()
        dispatch.switch_owner(runtime, "legacy")
        # Reconstruct the native legacy entrypoint after the backlog is fully
        # reflected in its existing receipt/journal files.
        old = SheetVitrinaV1FeedbacksComplaintsBlock(
            runtime_dir=runtime,
            submit_runner=lambda data: (_ for _ in ()).throw(
                AssertionError("old worker resent accepted command")
            ),
        )
        assert (
            old.submit_selected(body("repair", "repair-key"))["run_id"]
            == saved["run_id"]
        )
        assert (
            old.submit_selected(body("rollback-second", "second-key"))["run_id"]
            == second["run_id"]
        )
        assert old.get_submit_job(saved["run_id"])["submitted_count"] == 1
        assert block.submit_jobs.path.read_bytes() == before and effects == [
            "repair",
            "rollback-second",
        ]


def test_shadow_migration_fence():
    with TemporaryDirectory() as tmp:
        runtime = Path(tmp)
        block = SheetVitrinaV1FeedbacksComplaintsBlock(runtime_dir=runtime)
        with patch(
            "packages.application.sheet_vitrina_v1_feedbacks_complaints.admitted_thread",
            return_value=SimpleNamespace(start=lambda: None),
        ):
            saved = block.submit_selected(body("legacy-unknown", "legacy-key"))
        block.submit_jobs._update_job(saved["run_id"], {"status": "running"})
        try:
            dispatch.switch_owner(runtime, "isolated")
        except ValueError as exc:
            assert "shadow_import" in str(exc)
        else:
            raise AssertionError("legacy running operation bypassed shadow import")
        dispatch.switch_owner(runtime, "shadow")
        manifest = dispatch.shadow_import(runtime)
        assert manifest["fenced_ids"] == [saved["run_id"]]
        dispatch.switch_owner(runtime, "isolated")
        block.recover_dispatch()
        assert dispatch.drain(runtime)["status"] == "idle"
        status = dispatch.ComplaintDispatch(runtime).status()
        assert status["pending"] == 1 and status["jobs"][0]["state"] == "migration_hold"
        dispatch.switch_owner(runtime, "paused")


if __name__ == "__main__":
    main()
    test_admission_and_paused_restart()
    test_fairness_and_live_grants()
    test_lost_local_commit_and_rollback_drain()
    test_shadow_migration_fence()
    print(
        "feedbacks_complaints_isolation_smoke: PASS actual search/funnel/transit callers both overlap orders, manual+auto, capacity129 rejection/retry without native write, pause/restart/resume, FIFO eligible grants, foreign seller and raw CLI refused"
    )
