"""Browser smoke-check for the sheet_vitrina_v1 feedbacks tab MVP."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, unquote, urlparse

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.sheet_vitrina_v1_web_vitrina_browser_smoke import LocalWebVitrinaFixtureServer  # noqa: E402
from packages.adapters.registry_upload_http_entrypoint import (  # noqa: E402
    DEFAULT_AUTO_UPDATES_MONITORING_PATH,
    DEFAULT_SHEET_FEEDBACKS_AI_ANALYZE_PATH,
    DEFAULT_SHEET_FEEDBACKS_AI_PROMPT_PATH,
    DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_PATH,
    DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SYNC_STATUS_JOB_PATH,
    DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SYNC_STATUS_PATH,
    DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SUBMIT_JOB_PATH,
    DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SUBMIT_SELECTED_PATH,
    DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUN_NOW_PATH,
    DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUN_PATH,
    DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUNS_PATH,
    DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_SCHEDULES_PATH,
    DEFAULT_SHEET_FEEDBACKS_EXPORT_PATH,
    DEFAULT_SHEET_FEEDBACKS_PATH,
    DEFAULT_SHEET_WEB_VITRINA_READ_PATH,
    DEFAULT_SHEET_WEB_VITRINA_UI_PATH,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Browser smoke-check feedbacks tab read-only UX.")
    parser.add_argument("--base-url", default="", help="Existing base URL, for example http://89.191.226.88")
    parser.add_argument(
        "--ignore-https-errors",
        action="store_true",
        help="Ignore TLS validation errors in the browser context.",
    )
    args = parser.parse_args()

    if args.base_url:
        result = run_browser_checks(args.base_url.rstrip("/"), ignore_https_errors=args.ignore_https_errors)
    else:
        with LocalWebVitrinaFixtureServer(with_ready_snapshot=True, now=datetime(2026, 4, 30, 9, 0, tzinfo=timezone.utc)) as base_url:
            result = run_browser_checks(base_url, ignore_https_errors=False)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("sheet-vitrina-v1-feedbacks-browser-smoke passed")


def run_browser_checks(base_url: str, *, ignore_https_errors: bool) -> dict[str, object]:
    # Native source+receipt for the prompt form. Other layout feeds remain
    # synthetic; no provider analysis or external writes are performed.
    from apps.sheet_vitrina_v1_feedbacks_ai_smoke import FakeAiProvider, NOW
    from packages.application.sheet_vitrina_v1_feedbacks_ai import SheetVitrinaV1FeedbacksAiBlock
    from packages.application import operator_feedback_analysis_settings as prompt_source
    from packages.application import operator_feedback_complaint_schedules as schedule_source
    from packages.application import operator_complaint_runs as run_source
    from packages.application import operator_feedback_operations as feedback_source, sheet_vitrina_v1_feedbacks_complaints as complaint_source
    from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import JsonFileFeedbacksAutoComplaintsStore, _normalize_run
    prompt_temp = TemporaryDirectory(prefix='feedback-prompt-browser-')
    prompt_owner = SheetVitrinaV1FeedbacksAiBlock(runtime_dir=Path(prompt_temp.name).resolve(), provider=FakeAiProvider(), now_factory=lambda: NOW)
    captured_urls: list[str] = []
    ai_request_batches: list[list[str]] = []
    export_requests: list[dict[str, object]] = []
    complaints_requests: list[str] = []
    complaints_sync_requests: list[dict[str, object]] = []
    complaints_job_polls: list[str] = []
    complaints_submit_requests: list[dict[str, object]] = []
    complaints_submit_job_polls: list[str] = []
    automation_schedule_requests: list[dict[str, object]] = []
    automation_run_now_requests: list[dict[str, object]] = []
    automation_run_detail_requests: list[str] = []
    automation_run_requests: list[str] = []
    automation_schedule_reads: list[str] = []
    automation_schedule_receipts: list[dict[str, object]] = []
    automation_run_receipt: dict[str, object] = {}
    complaints_submit_receipt: dict[str, object] = {}
    fixture_actor = ""
    automation_schedules_state: list[dict[str, object]] = [
        {
            "id": "canonical-auto-0",
            "enabled": True,
            "local_time_hhmm": "12:00",
            "timezone": "Asia/Yekaterinburg",
            "timezone_label": "Екатеринбург",
            "last_status": "no_ai_candidates",
            "next_run_at": "2026-05-08T07:00:00Z",
            "last_stats": {"ai_candidates_count": 0, "submitted_count": 0, "skipped_count": 0},
        }
    ]
    automation_runs_state: list[dict[str, object]] = []
    schedule_store = JsonFileFeedbacksAutoComplaintsStore(Path(prompt_temp.name).resolve(), now_factory=lambda: NOW)
    schedule_store.save_schedules(automation_schedules_state)
    automation_schedules_state = schedule_store.read()["schedules"]
    failed_once: set[str] = set()
    large_feedbacks_mode = False
    prompt_saved = False
    complaints_sync_completed = False
    complaints_submit_completed = False
    selected_model = "gpt-5-mini"
    feedbacks_dark_layout: dict[str, object] = {}
    history_reload_before_activation: dict[str, object] = {}
    page_url = base_url + DEFAULT_SHEET_WEB_VITRINA_UI_PATH
    with sync_playwright() as playwright:
        # The trusted PR plan can prioritize a changed smoke ahead of the
        # shared browser setup. Keep using the pinned Playwright build.
        if os.environ.get("GITHUB_ACTIONS") == "true" and not Path(playwright.chromium.executable_path).is_file():
            subprocess.run(
                [sys.executable, "-m", "playwright", "install", "--with-deps", "chromium"],
                check=True, timeout=600,
            )
        browser = playwright.chromium.launch(headless=True)
        # Seed the corrupt values once. An init script runs on every document
        # and child frame, including frames created during the reload under test.
        parsed = urlparse(page_url)
        widths_key = "wb_core_feedbacks_column_widths_v1"
        context = browser.new_context(
            ignore_https_errors=ignore_https_errors, viewport={"width": 1280, "height": 900},
            storage_state={"cookies": [], "origins": [{
                "origin": f"{parsed.scheme}://{parsed.netloc}",
                "localStorage": [
                    {"name": widths_key, "value": "{broken-json"},
                    {"name": "wb_core_feedbacks_range_v3", "value": json.dumps({
                        "version": 3, "date_from": "2026-04-20", "date_to": "2026-04-24",
                        "default_end_date": "2026-04-30", "saved_at_ms": 1,
                    })},
                ],
            }]},
        )
        page = context.new_page()
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))

        def fulfill_feedbacks(route: object) -> None:
            url = route.request.url
            captured_urls.append(url)
            if "/load" in url:
                raise AssertionError("feedbacks browser smoke must not call /load")
            route.fulfill(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(_feedbacks_payload(row_count=650 if large_feedbacks_mode else 24), ensure_ascii=False),
            )

        def fulfill_web_vitrina_read(route: object) -> None:
            response = route.fetch()
            payload = json.loads(response.text())
            meta = payload.get("meta") if isinstance(payload, dict) else None
            if isinstance(meta, dict):
                meta["snapshot_as_of_date"] = "2026-04-24"
                meta["today_current_date"] = "2026-04-24"
                meta["server_now_business_tz"] = "2026-04-30T09:00:00+05:00"
                meta["generated_at"] = "2026-04-30T04:00:00Z"
            route.fulfill(
                status=response.status,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(payload, ensure_ascii=False),
            )

        def fulfill_auto_updates(route: object) -> None:
            route.fulfill(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(
                    {
                        "schema_version": "auto_updates_owner_policy_v2",
                        "master_desired": True,
                        "revision": 17,
                        "processes": [
                            {
                                "process_key": "feedback_complaints",
                                "display_name": "Авто-жалобы",
                                "control_owner": "feature",
                                "control_location": "Отзывы → Авто-жалобы",
                                "control_capability": "monitor",
                                "desired_source": "feedback_complaints_schedule",
                                "desired": True,
                                "actual": True,
                                "lifecycle_state": "running",
                                "last_run": "2026-04-30T03:00:00Z",
                                "last_success": "2026-04-30T03:00:05Z",
                                "next_run": "2026-04-30T07:00:00Z",
                                "last_error": "",
                                "runtime_schedule": {"enabled_ids": ["canonical-auto-0"]},
                                "drift_status": "matched",
                                "suspended_by_master": False,
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            )

        def fulfill_prompt(route: object) -> None:
            nonlocal prompt_saved, selected_model
            if route.request.method == "GET":
                route.fulfill(
                    status=200,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    body=json.dumps(prompt_owner.get_prompt(), ensure_ascii=False),
                )
                return
            payload = json.loads(route.request.post_data or "{}")
            selected_model = str(payload.get("model") or "gpt-5-mini")
            prompt_saved = True
            command = prompt_source.command(payload, actor='browser_fixture', account='fixture', account_scope='seller-portal-primary')
            saved = prompt_owner.save_prompt(payload, operator_command=command)
            route.fulfill(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(saved, ensure_ascii=False),
            )

        def fulfill_export(route: object) -> None:
            payload = json.loads(route.request.post_data or "{}")
            rows = payload.get("rows") if isinstance(payload, dict) else None
            if not isinstance(rows, list) or not rows:
                raise AssertionError("feedbacks export must send current visible rows")
            export_requests.append(
                {
                    "row_count": len(rows),
                    "first_id": str((rows[0] or {}).get("feedback_id") or ""),
                    "first_tags": list((rows[0] or {}).get("review_tags") or []),
                }
            )
            route.fulfill(
                status=200,
                headers={
                    "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "Content-Disposition": "attachment; filename=\"wb_feedbacks_2026-04-23_2026-04-29.xlsx\"",
                },
                body=b"PK\x03\x04fake-xlsx-for-browser-smoke",
            )

        def fulfill_ai_analyze(route: object) -> None:
            payload = json.loads(route.request.post_data or "{}")
            rows = payload.get("rows") if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                raise AssertionError("feedbacks AI analyze request must include rows array")
            if len(rows) != 1:
                raise AssertionError(f"feedbacks AI queue must send exactly one row per request, got {len(rows)}")
            row = rows[0] if isinstance(rows[0], dict) else {}
            feedback_id = str(row.get("feedback_id") or "")
            if feedback_id == "browser-1" and row.get("review_tags") != ["Плохое качество"]:
                raise AssertionError(f"feedbacks AI analyze request must include review_tags, got {row}")
            ai_request_batches.append([feedback_id])
            if feedback_id == "browser-2" and feedback_id not in failed_once:
                failed_once.add(feedback_id)
                route.fulfill(
                    status=502,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    body=json.dumps({"error": "temporary AI failure"}, ensure_ascii=False),
                )
                return
            route.fulfill(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(_ai_payload([row]), ensure_ascii=False),
            )

        def fulfill_complaints(route: object) -> None:
            complaints_requests.append(route.request.url)
            route.fulfill(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(
                    _complaints_payload(status_label="Отклонена" if complaints_sync_completed else "Ждёт ответа"),
                    ensure_ascii=False,
                ),
            )

        def fulfill_complaints_sync(route: object) -> None:
            payload = json.loads(route.request.post_data or "{}")
            complaints_sync_requests.append(payload)
            route.fulfill(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(
                    {
                        "contract_name": "sheet_vitrina_v1_feedbacks_complaints_status_sync_job",
                        "contract_version": "v1",
                        "run_id": "complaints-sync-smoke-run",
                        "kind": "feedbacks_complaints_status_sync",
                        "status": "queued",
                        "already_running": False,
                        "created_at": "2026-05-02T05:00:00Z",
                        "started_at": "",
                        "finished_at": "",
                        "poll_url": DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SYNC_STATUS_JOB_PATH + "?run_id=complaints-sync-smoke-run",
                        "complaints_url": DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_PATH,
                        "summary": {},
                    },
                    ensure_ascii=False,
                ),
            )

        def fulfill_complaints_sync_job(route: object) -> None:
            nonlocal complaints_sync_completed
            complaints_job_polls.append(route.request.url)
            status = "success" if len(complaints_job_polls) >= 2 else "running"
            if status == "success":
                complaints_sync_completed = True
            route.fulfill(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(
                    {
                        "contract_name": "sheet_vitrina_v1_feedbacks_complaints_status_sync_job",
                        "contract_version": "v1",
                        "run_id": "complaints-sync-smoke-run",
                        "kind": "feedbacks_complaints_status_sync",
                        "status": status,
                        "already_running": False,
                        "created_at": "2026-05-02T05:00:00Z",
                        "started_at": "2026-05-02T05:00:01Z",
                        "finished_at": "2026-05-02T05:00:05Z" if status == "success" else "",
                        "poll_url": DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SYNC_STATUS_JOB_PATH + "?run_id=complaints-sync-smoke-run",
                        "complaints_url": DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_PATH,
                        "summary": {
                            "pending_rows_read": 1,
                            "answered_rows_read": 1,
                            "direct_matches": 1,
                            "strong_composite_matches": 0,
                            "weak_rejected": 1,
                            "statuses_updated": 1,
                        },
                        "statuses_updated": 1,
                        "weak_rejected": 1,
                        "direct_matches": 1,
                        "strong_composite_matches": 0,
                    },
                    ensure_ascii=False,
                ),
            )

        def fulfill_complaints_submit(route: object) -> None:
            nonlocal complaints_submit_receipt
            payload = json.loads(route.request.post_data or "{}")
            feedback_ids = payload.get("feedback_ids") if isinstance(payload, dict) else None
            if not isinstance(feedback_ids, list) or not feedback_ids:
                raise AssertionError(f"submit-selected request must include feedback_ids, got {payload}")
            if "browser-1" in [str(item) for item in feedback_ids]:
                raise AssertionError("submit-selected request must not include already journaled feedback rows")
            max_submit = int(payload.get("max_submit") or 0)
            if max_submit < 1 or max_submit > 5:
                raise AssertionError(f"submit-selected request must enforce max_submit <= 5, got {payload}")
            complaints_submit_requests.append(payload)
            # Seed a queued fixture manifest, then use the native RO receipt
            # projection. The existing skipped layout report is not WB proof.
            request = complaint_source._validate_submit_selected_payload({**payload, "account_id": "fixture"})
            job = complaint_source._normalize_submit_job(dict(run_id="complaints-submit-smoke-run", status="queued",
                created_at="2026-05-06T05:00:00Z", requested_by=fixture_actor, account_id="fixture",
                selected_count=len(feedback_ids), selected_feedback_ids=feedback_ids, request_key=request["request_key"],
                request_digest=complaint_source._submit_request_digest(request, fixture_actor),
                request_payload=complaint_source._submit_request_operands(request)))
            job_path = Path(prompt_temp.name) / complaint_source.DEFAULT_SUBMIT_JOB_DIRNAME / "jobs.json"
            job_path.parent.mkdir(exist_ok=True)
            job_path.write_text(json.dumps({"jobs": [job]}), encoding="utf-8")
            scope = feedback_source.FeedbackSurface(Path(prompt_temp.name).resolve(), Path(prompt_temp.name) / "unused-autoanswers",
                Path(prompt_temp.name) / "unused-buyer", "fixture", fixture_actor, "fixture")
            complaints_submit_receipt = feedback_source.read_native(None, domain="feedback_complaint", native_id=request["request_key"],
                allowed_domains={"feedback_complaint"}, scope=scope)
            queued = complaint_source._public_submit_job(job, already_running=False)
            route.fulfill(status=200, content_type="application/json", body=json.dumps(
                {**queued, "acceptance": complaints_submit_receipt}, ensure_ascii=False))

        def fulfill_complaints_submit_job(route: object) -> None:
            nonlocal complaints_submit_completed
            complaints_submit_job_polls.append(route.request.url)
            status = "success" if len(complaints_submit_job_polls) >= 2 else "running"
            if status == "success":
                complaints_submit_completed = True
            selected_ids = [
                str(item)
                for item in ((complaints_submit_requests[-1] or {}).get("feedback_ids") if complaints_submit_requests else [])
            ]
            selected_id = selected_ids[0] if selected_ids else "browser-2"
            events = [
                {
                    "event": "job_started",
                    "message": "Submit-selected smoke running",
                    "status": "running",
                    "timestamp": "2026-05-06T05:00:01Z",
                },
                {
                    "event": "row_selected",
                    "feedback_id": selected_id,
                    "message": "Row selected by operator",
                    "status": "running",
                    "timestamp": "2026-05-06T05:00:02Z",
                },
            ]
            if status == "success":
                events.extend(
                    [
                        {
                            "event": "row_skipped_not_actionable",
                            "feedback_id": selected_id,
                            "message": "exact actionable DOM row was not found",
                            "status": "skipped",
                            "timestamp": "2026-05-06T05:00:04Z",
                        },
                        {
                            "event": "job_finished",
                            "message": "Submit-selected smoke finished",
                            "status": "success",
                            "timestamp": "2026-05-06T05:00:05Z",
                        },
                    ]
                )
            route.fulfill(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(
                    {
                        "contract_name": "sheet_vitrina_v1_feedbacks_complaints_submit_job",
                        "contract_version": "v1",
                        "run_id": "complaints-submit-smoke-run",
                        "kind": "feedbacks_complaints_submit_selected",
                        "status": status,
                        "created_at": "2026-05-06T05:00:00Z",
                        "started_at": "2026-05-06T05:00:01Z",
                        "finished_at": "2026-05-06T05:00:05Z" if status == "success" else "",
                        "selected_count": len(selected_ids) or 1,
                        "tested_count": 1 if status == "success" else 0,
                        "submitted_count": 0,
                        "skipped_count": 1 if status == "success" else 0,
                        "error_count": 0,
                        "events": events,
                        "submitted_feedback_ids": [],
                        "skipped": [
                            {
                                "feedback_id": selected_id,
                                "code": "row_skipped_not_actionable",
                                "reason": "exact actionable DOM row was not found",
                            }
                        ]
                        if status == "success"
                        else [],
                        "attempts": [
                            {
                                "feedback_id": selected_id,
                                "attempt_status": "skipped",
                                "attempt_status_label": "Пропущена",
                                "code": "row_skipped_not_actionable",
                                "reason": "exact actionable DOM row was not found",
                                "run_id": "complaints-submit-smoke-run",
                                "updated_at": "2026-05-06T05:00:05Z",
                            }
                        ]
                        if status == "success"
                        else [],
                        "summary": {
                            "selected_count": len(selected_ids) or 1,
                            "tested_count": 1 if status == "success" else 0,
                            "submitted_count": 0,
                            "skipped_count": 1 if status == "success" else 0,
                            "error_count": 0,
                        },
                        "poll_url": DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SUBMIT_JOB_PATH + "?run_id=complaints-submit-smoke-run",
                        "complaints_url": DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_PATH,
                    },
                    ensure_ascii=False,
                ),
            )

        def fulfill_automation_schedules(route: object) -> None:
            nonlocal automation_schedules_state
            if route.request.method == "POST":
                payload = json.loads(route.request.post_data or "{}")
                automation_schedule_requests.append(payload)
                command = schedule_source.command(payload, actor=fixture_actor, account="fixture", account_scope="seller-portal-primary")
                saved = schedule_store.save_schedules(payload["schedules"], operator_command=command)
                automation_schedule_receipts.append(saved["acceptance"])
                automation_schedules_state = schedule_store.read()["schedules"]
                # A committed native source with a lost response must recover
                # through the exact operation GET, without another POST.
                route.abort("failed")
                return
            schedules = automation_schedules_state
            route.fulfill(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(
                    {
                        "contract_name": "sheet_vitrina_v1_feedbacks_auto_complaints_schedules",
                        "contract_version": "v1",
                        "source_revision": schedule_source.revision(schedule_store.read()),
                        "schedules": schedules,
                        "recent_runs": automation_runs_state,
                    },
                    ensure_ascii=False,
                ),
            )

        def fulfill_automation_schedule_receipt(route: object) -> None:
            if route.request.method != "GET":
                raise AssertionError("schedule recovery must be GET-only")
            automation_schedule_reads.append(route.request.url)
            identity = unquote(urlparse(route.request.url).path.rsplit("/", 1)[-1])
            receipts = [schedule_source.public(row) for row in schedule_source.records(schedule_store.read())
                        if row["command"]["operation_id"] == identity and row["command"]["actor"] == fixture_actor
                        and row["command"]["account"] == "fixture" and row["command"]["account_scope"] == "seller-portal-primary"]
            route.fulfill(status=200 if receipts else 404, content_type="application/json",
                          body=json.dumps({"operation": receipts[0] if receipts else None}, ensure_ascii=False))

        def fulfill_automation_run_now(route: object) -> None:
            nonlocal automation_schedules_state, automation_runs_state, automation_run_receipt
            payload = json.loads(route.request.post_data or "{}")
            if payload.get("expected_source_revision") != schedule_source.revision(schedule_store.read()):
                raise AssertionError("run-now must bind the canonical saved schedule source revision")
            automation_run_now_requests.append(payload)
            run = {
                "run_id": "auto-run-now-smoke",
                "schedule_id": payload.get("schedule_id"),
                "trigger_source": "manual",
                "status": "no_new_feedbacks",
                "created_at": "2026-05-08T08:00:00Z",
                "started_at": "2026-05-08T08:00:01Z",
                "finished_at": "2026-05-08T08:00:02Z",
                "window_base_from": "2026-05-07T13:00:00+05:00",
                "window_fetch_from": "2026-05-07T13:00:00+05:00",
                "window_to": "2026-05-08T13:00:00+05:00",
                "loaded_feedbacks_count": 0,
                "low_rating_feedbacks_count": 0,
                "selection_audit": {"analyzed": 0, "shortlisted": 0, "facts": 0, "second_pass": 0},
                "ai_candidates_count": 0,
                "submitted_count": 0,
                "skipped_count": 0,
                "reason_counts": {},
                "attempts": [],
                "events": [{"timestamp": "2026-05-08T08:00:02Z", "event": "no_new_feedbacks", "message": "No feedbacks in computed window", "status": "success"}],
            }
            automation_runs_state = [run]
            automation_schedules_state = [
                {
                    **schedule,
                    "last_run_at": run["finished_at"],
                    "last_success_at": run["window_to"],
                    "last_status": run["status"],
                    "last_run_id": run["run_id"],
                    "last_stats": {
                        "loaded_feedbacks_count": 0,
                        "low_rating_feedbacks_count": 0,
                        "ai_candidates_count": 0,
                        "submitted_count": 0,
                        "skipped_count": 0,
                    },
                }
                if str(schedule.get("id") or "") == str(payload.get("schedule_id") or "")
                else schedule
                for schedule in automation_schedules_state
            ]
            # The old fixed-ID layout report is synthetic. A separate native
            # command/receipt binds this exact form identity without claiming
            # provider execution, native terminal proof or confirmation by WB.
            scope = run_source.RunScope(Path(prompt_temp.name).resolve(), fixture_actor, "fixture", "seller-portal-primary")
            command = run_source.command(payload, scope)
            schedule = next(item for item in schedule_store.read()["schedules"] if item["id"] == payload["schedule_id"])
            native_run = run_source.attach(_normalize_run({**run, "run_id": run_source.native_id(command)}), command, schedule)
            schedule_store.add_run(native_run)
            automation_run_receipt = run_source.read(payload["operation_id"], scope)["acceptance"]
            route.abort("failed")

        def fulfill_automation_run_detail(route: object) -> None:
            automation_run_detail_requests.append(route.request.url)
            run = automation_runs_state[0] if automation_runs_state else {}
            if run:
                run = {**run, "status": "no_ai_candidates", "loaded_feedbacks_count": 1,
                       "low_rating_feedbacks_count": 1, "selection_audit": {
                           "analyzed": 1, "shortlisted": 1, "facts": 0, "second_pass": 1,
                           "cases": [{"feedback_id": "demo<id>", "basis": "different_model", "first": "review",
                                      "second": "no", "result": "not_confirmed"}]}}
            identity = parse_qs(urlparse(route.request.url).query).get("operation_id", [""])[0]
            if identity:
                if route.request.method != "GET":
                    raise AssertionError("run recovery must be GET-only")
                scope = run_source.RunScope(Path(prompt_temp.name).resolve(), fixture_actor, "fixture", "seller-portal-primary")
                route.fulfill(status=200, content_type="application/json", body=json.dumps(
                    run_source.read(identity, scope), ensure_ascii=False))
                return
            route.fulfill(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(
                    {
                        "contract_name": "sheet_vitrina_v1_feedbacks_auto_complaints_run",
                        "contract_version": "v1",
                        "run": run,
                    },
                    ensure_ascii=False,
                ),
            )

        def fulfill_automation_runs(route: object) -> None:
            automation_run_requests.append(route.request.url)
            route.fulfill(
                status=200,
                headers={"Content-Type": "application/json; charset=utf-8"},
                body=json.dumps(
                    {
                        "contract_name": "sheet_vitrina_v1_feedbacks_auto_complaints_runs",
                        "contract_version": "v1",
                        "runs": automation_runs_state,
                    },
                    ensure_ascii=False,
                ),
            )

        context.route("**" + DEFAULT_SHEET_FEEDBACKS_PATH + "?**", fulfill_feedbacks)
        context.route("**" + DEFAULT_SHEET_FEEDBACKS_EXPORT_PATH, fulfill_export)
        context.route("**" + DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_PATH, fulfill_complaints)
        context.route("**" + DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SYNC_STATUS_PATH, fulfill_complaints_sync)
        context.route("**" + DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SYNC_STATUS_JOB_PATH + "?**", fulfill_complaints_sync_job)
        context.route("**" + DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SUBMIT_SELECTED_PATH, fulfill_complaints_submit)
        context.route("**" + DEFAULT_SHEET_FEEDBACKS_COMPLAINTS_SUBMIT_JOB_PATH + "?**", fulfill_complaints_submit_job)
        context.route("**" + DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_SCHEDULES_PATH, fulfill_automation_schedules)
        context.route("**/operations/complaint-schedules*", fulfill_automation_schedule_receipt)
        context.route("**" + DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUN_NOW_PATH, fulfill_automation_run_now)
        context.route("**" + DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUN_PATH + "?**", fulfill_automation_run_detail)
        context.route("**" + DEFAULT_SHEET_FEEDBACKS_AUTO_COMPLAINTS_RUNS_PATH, fulfill_automation_runs)
        context.route("**" + DEFAULT_SHEET_FEEDBACKS_AI_ANALYZE_PATH, fulfill_ai_analyze)
        context.route("**" + DEFAULT_SHEET_FEEDBACKS_AI_PROMPT_PATH, fulfill_prompt)
        context.route("**" + DEFAULT_SHEET_WEB_VITRINA_READ_PATH + "**", fulfill_web_vitrina_read)
        context.route("**" + DEFAULT_AUTO_UPDATES_MONITORING_PATH, fulfill_auto_updates)
        try:
            page.goto(page_url, wait_until="domcontentloaded")
            fixture_actor = page.evaluate("WEB_VITRINA_CONFIG.complaint_run_actor")
            page.wait_for_function(
                """() => {
                    const label = document.querySelector("[data-history-label]");
                    return Boolean(label && !label.textContent.includes("загрузка периода"));
                }"""
            )
            page.wait_for_selector("[data-unified-tab-button='feedbacks']")
            page.locator("[data-unified-tab-button='feedbacks']").click()
            page.wait_for_selector("[data-feedbacks-panel]")
            assert page.locator('[data-customer-tab="feedbacks"]').get_attribute("aria-selected") == "true"
            assert not page.locator("[data-feedbacks-complaint-tabs]").is_visible()
            assert not page.locator("[data-autoanswers-mode]").is_visible()
            page.locator('[data-customer-tab="complaints"]').click()
            assert page.locator('[data-customer-tab="complaints"]').get_attribute("aria-selected") == "true"
            page.wait_for_selector("[data-feedbacks-subtab='reviews']")
            page.wait_for_selector("[data-feedbacks-subtab='prompt']")
            page.wait_for_selector("[data-feedbacks-subtab='complaints']")
            page.wait_for_selector("[data-feedbacks-subtab='automation']")
            page.locator("[data-feedbacks-subtab='automation']").click()
            page.wait_for_function(
                "() => document.querySelector('[data-feedbacks-auto-runtime-state]')?.textContent.includes('Работает')"
            )
            assert not page.locator("[data-feedbacks-auto-runtime-meta]").is_visible()
            page.wait_for_selector("[data-feedbacks-auto-off]")
            page.evaluate("""() => {
                const bar = document.getElementById("wbCoreMaintenanceBarrier") ||
                    document.body.appendChild(document.createElement("div"));
                bar.id = "wbCoreMaintenanceBarrier";
                bar.dataset.tone = "warning";
                window.dispatchEvent(new Event("wb-core-maintenance-visual"));
            }""")
            assert "Пауза на время обслуживания" in page.locator("[data-feedbacks-auto-runtime-state]").inner_text()
            assert page.locator("[data-feedbacks-auto-run-now]").is_disabled()
            assert page.locator("[data-feedbacks-auto-schedules-body] input:enabled").count() == 0
            assert page.locator("[data-feedbacks-auto-delete]").first.is_disabled()
            assert page.locator("[data-feedbacks-auto-off]").first.is_disabled()
            assert page.locator("[data-feedbacks-auto-log-schedule]").first.is_enabled()
            page.evaluate("""() => {
                delete document.getElementById("wbCoreMaintenanceBarrier").dataset.tone;
                window.dispatchEvent(new Event("wb-core-maintenance-visual"));
            }""")
            assert "Работает" in page.locator("[data-feedbacks-auto-runtime-state]").inner_text()
            page.locator('[data-feedbacks-subpanel="automation"] details > summary').first.click()
            if "Таймер запусков" not in page.locator(
                "[data-feedbacks-auto-runtime-meta]"
            ).inner_text():
                raise AssertionError(
                    "auto-complaints functional surface must expose actual timer evidence"
                )
            page.wait_for_function("() => document.querySelector('[data-feedbacks-auto-status]')?.textContent.includes('Расписаний: 1')")
            assert "Ещё не запускалось" in page.locator("[data-feedbacks-auto-schedules-body]").inner_text()
            if not page.locator("[data-feedbacks-auto-schedules-body]").inner_text().count("Екатеринбург"):
                raise AssertionError("automation subtab must render schedule timezone label")
            page.locator("[data-feedbacks-auto-log-schedule]").first.click()
            page.wait_for_function("() => document.querySelector('[data-feedbacks-auto-log-body]')?.textContent.includes('Лога пока нет')")
            if "Лога пока нет" not in page.locator("[data-feedbacks-auto-log-body]").inner_text():
                raise AssertionError("automation log button must show explicit empty-state before first run")
            page.locator("[data-feedbacks-auto-add]").click()
            if page.locator("[data-feedbacks-auto-schedules-body] tr").count() < 2:
                raise AssertionError("automation UI must add editable schedule rows")
            if page.locator("[data-feedbacks-auto-run-now]").is_enabled():
                raise AssertionError("automation run-now must be disabled while schedules have unsaved changes")
            if "Сначала сохраните расписание" not in page.locator("[data-feedbacks-auto-run-now]").inner_text():
                raise AssertionError("automation run-now must tell the operator to save dirty schedules first")
            if "Первый запуск обработает последние 24 часа" not in page.locator("[data-feedbacks-auto-schedules-body]").inner_text():
                raise AssertionError("automation UI must render first-run 24h policy hint")
            page.locator("[data-feedbacks-auto-save]").click()
            page.wait_for_function("() => document.querySelector('[data-feedbacks-auto-status]')?.textContent.includes('Расписаний: 2')")
            if not automation_schedule_requests:
                raise AssertionError("automation schedule save must call backend route")
            if not page.locator("[data-feedbacks-auto-run-now]").is_enabled():
                raise AssertionError("automation run-now must re-enable after canonical schedule save")
            saved_receipt = automation_schedule_receipts[-1]
            if len(automation_schedule_requests) != 1 or not automation_schedule_reads:
                raise AssertionError("lost schedule response must recover the same receipt with one POST")
            if saved_receipt["external_confirmed"] or saved_receipt["execution_required"] or saved_receipt["primary_effect"] != "source_saved":
                raise AssertionError("schedule receipt must confirm only the native source save")
            assert page.locator("#operator-complaint-schedule-receipt h3").text_content() == "Принято"
            assert not page.locator("#operator-complaint-schedule-receipt").is_visible()
            page.locator("[data-feedbacks-auto-run-now]").click()
            page.wait_for_function("() => document.querySelector('[data-feedbacks-auto-log-body]')?.textContent.includes('no_new_feedbacks')")
            if not automation_run_now_requests:
                raise AssertionError("automation run-now must call backend route")
            if automation_run_now_requests[-1].get("schedule_id") != "canonical-auto-0":
                raise AssertionError(f"automation run-now must use canonical saved schedule id, got {automation_run_now_requests[-1]}")
            if not automation_run_detail_requests:
                raise AssertionError("automation run-now flow must fetch run details for observable log")
            if (len(automation_run_now_requests) != 1 or automation_run_receipt["external_confirmed"]
                    or automation_run_receipt["resubmit_allowed"] or automation_run_receipt["processing"]["native_job_terminal"]):
                raise AssertionError("run receipt recovery must not resend or claim WB confirmation")
            run_command = run_source.command(automation_run_now_requests[-1],
                run_source.RunScope(Path(prompt_temp.name).resolve(), fixture_actor, "fixture", "seller-portal-primary"))
            if (automation_run_receipt["source_ref"]["entity_id"] != run_source.native_id(run_command)
                    or automation_run_receipt["state"] != "needs_attention" or not automation_run_receipt["execution_required"]):
                raise AssertionError("native run receipt must bind canonical job identity without terminal execution proof")
            assert page.locator("#operator-complaint-run-receipt h3").text_content() == "Принято"
            assert not page.locator("#operator-complaint-run-receipt").is_visible()
            schedule_text_after_run = page.locator("[data-feedbacks-auto-schedules-body]").inner_text()
            if "Новых отзывов нет" not in schedule_text_after_run:
                raise AssertionError(f"automation schedule summary must refresh after run-now, got {schedule_text_after_run!r}")
            page.locator("[data-feedbacks-auto-log-schedule]").first.click()
            page.wait_for_function("() => document.querySelector('[data-feedbacks-auto-log-body]')?.textContent.includes('run_id: auto-run-now-smoke')")
            decisions = page.locator("[data-complaint-decisions]")
            decisions.locator("summary").click()
            assert "Проверено ИИ 1" in page.locator("[data-complaint-funnel]").text_content()
            assert "demo<id> · Другая модель · проверить · нет · Не подтверждено" in decisions.inner_text()
            if complaints_sync_requests:
                raise AssertionError("complaints status sync must not auto-run on page load")
            page.locator("[data-feedbacks-subtab='complaints']").click()
            page.wait_for_selector("[data-feedbacks-complaints-table] tbody tr")
            if not complaints_requests:
                raise AssertionError("complaints subtab must load runtime journal")
            complaints_table_text = page.locator("[data-feedbacks-complaints-table]").inner_text()
            complaints_header_text = page.locator("[data-feedbacks-complaints-table] thead").inner_text()
            if "Ждёт ответа" not in complaints_table_text:
                raise AssertionError("complaints table must render waiting response status")
            if "Match status" in complaints_header_text or "ID отзыва" in complaints_header_text:
                raise AssertionError("technical fields must be opt-in")
            assert "Доля одобрений" in page.locator("[data-feedbacks-complaints-summary]").text_content()
            groups = page.locator("[data-complaint-groups]")
            assert not groups.evaluate("node => node.open")
            groups.locator("summary").click()
            assert "Расширенный · нет решений" in groups.inner_text()
            assert "ждут ответа 1" in groups.inner_text()
            assert "Другой вид стекла · нет решений" in groups.inner_text()
            assert "ИИ и сверка факта · нет решений" in groups.inner_text()
            for expected in ("Категория WB", "Текст жалобы", "Текст отзыва"):
                if expected not in complaints_header_text:
                    raise AssertionError(f"complaints table must render {expected!r}; header={complaints_header_text!r}")
            page.set_viewport_size({"width": 390, "height": 844})
            long_text = page.locator("[data-feedbacks-complaints-table] .complaint-long-text").first
            long_text.locator("summary").click()
            assert "последняя строка" in long_text.inner_text()
            assert page.locator("[data-feedbacks-complaints-table-scroll]").evaluate(
                "node => node.scrollWidth <= node.clientWidth + 1")
            long_text.locator("summary").click()
            page.set_viewport_size({"width": 1280, "height": 900})
            if page.locator("[data-feedbacks-complaints-column-id='match_score']").count() != 1:
                raise AssertionError("complaints table must expose column visibility controls")
            page.locator("[data-feedbacks-complaints-column-manager] summary").click()
            page.locator("[data-feedbacks-complaints-column-id='match_score']").click()
            assert "Match score" in page.locator("[data-feedbacks-complaints-table] thead").inner_text()
            page.locator("[data-feedbacks-complaints-column-id='match_score']").click()
            if "Match score" in page.locator("[data-feedbacks-complaints-table] thead").inner_text():
                raise AssertionError("complaints column visibility must hide optional columns")
            if page.locator("button", has_text="Подать жалобу").count() or page.locator("button", has_text="Отправить жалобу").count():
                raise AssertionError("public complaints UI must not expose submit controls")
            before_sync_load_count = len(complaints_requests)
            page.locator("[data-feedbacks-complaints-sync]").click()
            page.wait_for_function("() => document.querySelector('[data-feedbacks-complaints-status]')?.textContent.includes('Запущено обновление статусов')")
            page.wait_for_function("() => document.querySelector('[data-feedbacks-complaints-status]')?.textContent.includes('Проверка завершена')")
            if not complaints_sync_requests:
                raise AssertionError("complaints status sync button must call the sync route")
            if not complaints_job_polls:
                raise AssertionError("complaints status sync UI must poll the job route")
            page.wait_for_function(
                "() => document.querySelector('[data-feedbacks-complaints-table]')?.textContent.includes('Отклонена')"
            )
            if len(complaints_requests) <= before_sync_load_count:
                raise AssertionError("complaints table must refresh after fake status sync completion")
            if "Отклонена" not in page.locator("[data-feedbacks-complaints-table]").inner_text():
                raise AssertionError("complaints table must render refreshed rows after status sync")
            assert "Расширенный · 0% · одобрено 0 из 1" in groups.text_content()
            page.locator("[data-feedbacks-subtab='reviews']").click()
            page.wait_for_selector('[data-feedbacks-subpanel="reviews"]:not([hidden])')
            try:
                page.wait_for_function(
                    "() => document.querySelector('[data-feedbacks-range-label]')?.textContent.includes('24.04.2026 - 30.04.2026')",
                    timeout=10000,
                )
            except Exception as exc:
                raise AssertionError(
                    "feedback range did not recover the server-owned current week; "
                    f"label={page.locator('[data-feedbacks-range-label]').inner_text()!r}, "
                    f"page_errors={page_errors!r}"
                ) from exc
            feedbacks_dark_layout = page.evaluate(
                """() => {
                    const numbers = (value) => (value.match(/\\d+(?:\\.\\d+)?/g) || []).map(Number);
                    const bodyBg = getComputedStyle(document.body).backgroundColor;
                    const bodyRgb = numbers(bodyBg);
                    const tabStrip = document.querySelector(".unified-tab-strip");
                    const reviewPanel = document.querySelector('[data-feedbacks-subpanel="reviews"]:not([hidden])');
                    const actionToolbar = reviewPanel ? reviewPanel.querySelector(".feedbacks-action-toolbar") : null;
                    const tableTools = reviewPanel ? reviewPanel.querySelector(".feedbacks-table-tools") : null;
                    const resetButton = reviewPanel ? reviewPanel.querySelector("[data-feedbacks-reset-widths]") : null;
                    const sourceNote = reviewPanel ? reviewPanel.querySelector("[data-feedbacks-source-note]") : null;
                    const actionButtons = actionToolbar ? Array.from(actionToolbar.querySelectorAll("button")) : [];
                    const buttonHeights = actionButtons
                        .map((node) => Math.round(node.getBoundingClientRect().height))
                        .filter((height) => height > 0);
                    return {
                        bodyBg,
                        isDarkBody: bodyRgb.length >= 3 && bodyRgb[0] < 40 && bodyRgb[1] < 45 && bodyRgb[2] < 55,
                        tabLabels: Array.from(document.querySelectorAll("[data-unified-tab-button]")).map((node) => node.textContent.trim()),
                        tabStripDisplay: tabStrip ? getComputedStyle(tabStrip).display : "",
                        tabStripFlexDirection: tabStrip ? getComputedStyle(tabStrip).flexDirection : "",
                        hasActionToolbar: Boolean(actionToolbar),
                        hasFilterPanel: Boolean(reviewPanel && reviewPanel.querySelector(".feedbacks-filter-panel")),
                        sourceNoteInFilterPanel: Boolean(sourceNote && sourceNote.closest(".feedbacks-filter-panel")),
                        tableToolsContainsReset: Boolean(tableTools && resetButton && tableTools.contains(resetButton)),
                        actionToolbarContainsReset: Boolean(actionToolbar && resetButton && actionToolbar.contains(resetButton)),
                        dangerGroupSeparated: Boolean(reviewPanel && reviewPanel.querySelector(".feedbacks-action-group.is-danger [data-feedbacks-submit-selected]")),
                        selectedPillVisible: Boolean(reviewPanel && reviewPanel.querySelector(".feedbacks-selection-pill[data-feedbacks-submit-selected-count]")),
                        buttonHeights,
                        equalActionButtonHeights: buttonHeights.length >= 4 && Math.max(...buttonHeights) - Math.min(...buttonHeights) <= 2,
                    };
                }"""
            )
            if not feedbacks_dark_layout.get("isDarkBody"):
                raise AssertionError(f"operator surface must use a dark body background, got {feedbacks_dark_layout}")
            if "Витрина 2" in feedbacks_dark_layout.get("tabLabels", []):
                raise AssertionError(f"unified tabs must not render stale label 'Витрина 2': {feedbacks_dark_layout}")
            if "Витрина" not in feedbacks_dark_layout.get("tabLabels", []):
                raise AssertionError(f"unified tabs must include restored 'Витрина' label: {feedbacks_dark_layout}")
            if feedbacks_dark_layout.get("tabStripDisplay") != "flex" or feedbacks_dark_layout.get("tabStripFlexDirection") != "row":
                raise AssertionError(f"unified main menu must remain horizontal: {feedbacks_dark_layout}")
            for key in ("hasActionToolbar", "hasFilterPanel", "sourceNoteInFilterPanel", "tableToolsContainsReset", "dangerGroupSeparated", "selectedPillVisible", "equalActionButtonHeights"):
                if not feedbacks_dark_layout.get(key):
                    raise AssertionError(f"feedbacks dark toolbar layout invariant failed for {key}: {feedbacks_dark_layout}")
            if feedbacks_dark_layout.get("actionToolbarContainsReset"):
                raise AssertionError(f"reset-widths control must be outside the primary feedback actions: {feedbacks_dark_layout}")

            range_toggle = page.locator("[data-feedbacks-range-toggle]")
            range_popover = page.locator("[data-feedbacks-range-popover]")
            if "24.04.2026 - 30.04.2026" not in page.locator("[data-feedbacks-range-label]").inner_text():
                raise AssertionError("feedbacks default range must be current server week and ignore stale localStorage")
            range_toggle.click()
            _assert_node_hidden(range_popover, False, "feedbacks range picker must open")
            page.locator('[data-feedbacks-preset="week"]').click()
            if "24.04.2026 - 30.04.2026" not in page.locator("[data-feedbacks-range-summary]").inner_text():
                raise AssertionError("feedbacks week preset must count from current server date")
            page.locator('[data-feedbacks-preset="two_weeks"]').click()
            if "17.04.2026 - 30.04.2026" not in page.locator("[data-feedbacks-range-summary]").inner_text():
                raise AssertionError("feedbacks two-weeks preset must count from current server date")
            page.locator('[data-feedbacks-preset="month"]').click()
            if "31.03.2026 - 30.04.2026" not in page.locator("[data-feedbacks-range-summary]").inner_text():
                raise AssertionError("feedbacks month preset must count from current server date")
            if page.locator('[data-feedbacks-range-day="2026-04-25"]').count() != 1:
                page.locator("[data-feedbacks-range-prev]").click()
            for day in ("2026-04-25", "2026-04-26", "2026-04-27", "2026-04-28", "2026-04-29"):
                day_button = page.locator(f'[data-feedbacks-range-day="{day}"]')
                if day_button.count() != 1 or not day_button.is_enabled():
                    raise AssertionError(f"feedbacks range picker must allow non-future day {day}")
            page.locator("[data-feedbacks-date-from]").fill("2026-03-24")
            page.locator("[data-feedbacks-date-from]").dispatch_event("change")
            page.locator("[data-feedbacks-date-to]").fill("2026-04-25")
            page.locator("[data-feedbacks-date-to]").dispatch_event("change")
            save_button = page.locator("[data-feedbacks-range-save]")
            save_button.hover()
            if not save_button.is_enabled():
                raise AssertionError("hovering feedbacks range save must not disable a valid >31 day range")
            if "62" in page.locator("[data-feedbacks-range-summary]").inner_text() and not save_button.is_enabled():
                raise AssertionError("valid >31 day range must not show max-range validation")
            save_button.click()
            if "24.03.2026 - 25.04.2026" not in page.locator("[data-feedbacks-range-label]").inner_text():
                raise AssertionError("feedbacks range save must apply a valid >31 day range")
            range_toggle.click()
            page.locator("[data-feedbacks-meta]").click()
            _assert_node_hidden(range_popover, True, "outside click must close feedbacks range picker")

            first_star = page.locator('[data-feedbacks-star][value="1"]')
            first_star.click()
            if first_star.is_checked():
                raise AssertionError("feedbacks star checkbox must update selection")
            if page.locator("[data-feedbacks-ai-analyze]").is_enabled():
                raise AssertionError("AI analyze button must be disabled before feedbacks load")
            if page.locator("[data-feedbacks-export]").is_enabled():
                raise AssertionError("Excel export button must be disabled before feedbacks load")

            page.locator("[data-feedbacks-load]").click()
            page.wait_for_selector("[data-feedbacks-table] tbody tr")
            row_count = page.locator("[data-feedbacks-table] tbody tr").count()
            if row_count != 24:
                raise AssertionError(f"feedbacks fixture must render 24 table rows, got {row_count}")
            if not page.locator("[data-feedbacks-table-scroll]").evaluate("node => node.scrollHeight > node.clientHeight"):
                raise AssertionError("feedbacks table must use an internal scroll container")
            for expected_header in ("Подходит для жалобы", "Категория", "Причина", "Уверенность"):
                if expected_header not in page.locator("[data-feedbacks-table] thead").inner_text():
                    raise AssertionError(f"feedbacks table must include AI header {expected_header!r}")
            if "Теги" not in page.locator("[data-feedbacks-table] thead").inner_text():
                raise AssertionError("feedbacks table must include review tags column")
            if "Жалоба" not in page.locator("[data-feedbacks-table] thead").inner_text():
                raise AssertionError("feedbacks table must include complaint status column")
            if "Плохое качество" not in page.locator("[data-feedbacks-table] tbody").inner_text():
                raise AssertionError("feedbacks table must render review tag chips/text")
            if page.locator("[data-feedbacks-select-row]:not([disabled])").count() != 0:
                raise AssertionError("feedback row selection must stay disabled before AI analysis is complete")
            if not page.locator("[data-feedbacks-ai-analyze]").is_enabled():
                raise AssertionError("AI analyze button must become enabled after feedbacks load")
            if not page.locator("[data-feedbacks-export]").is_enabled():
                raise AssertionError("Excel export button must become enabled after feedbacks load")
            with page.expect_download() as download_info:
                page.locator("[data-feedbacks-export]").click()
            download = download_info.value
            if not download.suggested_filename.endswith(".xlsx"):
                raise AssertionError(f"feedbacks export download must be xlsx, got {download.suggested_filename!r}")
            if not export_requests or export_requests[-1]["row_count"] != 24:
                raise AssertionError(f"feedbacks export must use current visible rows, got {export_requests}")
            if export_requests[-1]["first_tags"] != ["Плохое качество"]:
                raise AssertionError(f"feedbacks export must send review_tags, got {export_requests[-1]}")
            page.locator('[data-feedbacks-star][value="2"]').click()
            if page.locator("[data-feedbacks-table]").count() != 0:
                raise AssertionError("changing feedback filters must clear stale loaded table before next load")
            if page.locator("[data-feedbacks-export]").is_enabled():
                raise AssertionError("Excel export must disable after filters invalidate loaded rows")
            page.locator('[data-feedbacks-star][value="2"]').click()
            page.locator("[data-feedbacks-load]").click()
            page.wait_for_selector("[data-feedbacks-table] tbody tr")
            if page.locator("[data-feedbacks-ai-select]").count() != 0:
                raise AssertionError("feedbacks AI queue must not require manual row checkboxes")
            page.locator("[data-feedbacks-ai-analyze]").click()
            page.wait_for_selector("[data-feedbacks-prompt-textarea]")
            if "Сначала сохраните промпт разбора" not in page.locator("[data-feedbacks-error]").inner_text():
                raise AssertionError("AI analyze without saved prompt must show prompt-required message")
            if page.locator("[data-feedbacks-model]").count() != 1:
                raise AssertionError("feedbacks prompt panel must expose model selector")
            model_options = page.locator("[data-feedbacks-model] option").evaluate_all("nodes => nodes.map(node => node.value)")
            if "gpt-5.5" not in model_options:
                raise AssertionError(f"feedbacks model selector must expose discovered modern models, got {model_options}")
            prompt_width = page.locator("[data-feedbacks-prompt-textarea]").evaluate("node => node.getBoundingClientRect().width")
            editor_width = page.locator(".feedbacks-prompt-editor").evaluate("node => node.getBoundingClientRect().width")
            if prompt_width < editor_width * 0.94:
                raise AssertionError(f"feedbacks prompt textarea must use almost full editor width, got {prompt_width} of {editor_width}")
            page.locator("[data-feedbacks-model]").select_option("gpt-5.5")
            page.locator("[data-feedbacks-prompt-textarea]").fill("Новый промпт разбора отзывов")
            page.locator("[data-feedbacks-prompt-save]").click()
            page.wait_for_function(
                "() => document.querySelector('[data-feedbacks-prompt-status]')?.textContent.includes('Сохранён')"
            )
            assert page.locator("#operator-analysis-settings-receipt h3").text_content() == "Принято"
            assert not page.locator("#operator-analysis-settings-receipt").is_visible()
            page.locator("[data-feedbacks-back-to-reviews]").click()
            if "WB API / feedbacks" not in page.locator("[data-feedbacks-meta]").inner_text():
                raise AssertionError("feedbacks tab must expose read-only WB API source context")
            if not captured_urls:
                raise AssertionError("feedbacks tab must call the feedbacks route after manual load")
            if "stars=2%2C3%2C4%2C5" not in captured_urls[-1] and "stars=2,3,4,5" not in captured_urls[-1]:
                raise AssertionError(f"feedbacks route query must include selected stars, got {captured_urls[-1]}")
            if page.locator("[data-feedbacks-column-resize]").count() == 0:
                raise AssertionError("feedbacks table must expose column resize handles")
            first_handle = page.locator("[data-feedbacks-column-resize='created_date']").first
            header = page.locator("[data-feedbacks-column-key='created_date']").first
            first_handle.scroll_into_view_if_needed()
            assert page.evaluate("key => localStorage.getItem(key)", widths_key) == "{broken-json"
            before_width = header.evaluate("node => node.getBoundingClientRect().width")
            handle_box = first_handle.bounding_box()
            if not handle_box:
                raise AssertionError("feedbacks column resize handle must have a bounding box")
            page.mouse.move(handle_box["x"] + handle_box["width"] / 2, handle_box["y"] + handle_box["height"] / 2)
            page.mouse.down()
            page.mouse.move(handle_box["x"] + handle_box["width"] / 2 + 90, handle_box["y"] + handle_box["height"] / 2)
            page.mouse.up()
            after_width = header.evaluate("node => node.getBoundingClientRect().width")
            if after_width <= before_width:
                raise AssertionError(f"feedbacks column resize must increase width, got {before_width} -> {after_width}")
            # Verify mouseup saved the actual width before leaving this document.
            page.wait_for_function("""([key, width]) => {
                try { return JSON.parse(localStorage.getItem(key)).created_date === width; }
                catch { return false; }
            }""", arg=[widths_key, round(after_width)], timeout=5000)
            page.reload(wait_until="domcontentloaded")
            saved = json.loads(page.evaluate("key => localStorage.getItem(key)", widths_key))
            assert saved["created_date"] == round(after_width), (saved, after_width)
            history_reload_before_activation = page.evaluate("""() => ({
                activeTab: document.querySelector('[data-unified-tab-button][aria-selected="true"]')?.getAttribute('data-unified-tab-button'),
                historyLabel: document.querySelector('[data-history-label]')?.textContent
            })""")
            # Reload preserves the Feedbacks tab. The lazy Vitrina history is
            # read only when its real tab is activated; keep its existing wait.
            page.locator("[data-unified-tab-button='vitrina']").click()
            page.wait_for_function(
                """() => {
                    const label = document.querySelector("[data-history-label]");
                    return Boolean(label && !label.textContent.includes("загрузка периода"));
                }"""
            )
            page.wait_for_selector("[data-unified-tab-button='feedbacks']")
            page.locator("[data-unified-tab-button='feedbacks']").click()
            page.locator('[data-customer-tab="complaints"]').click()
            page.locator("[data-feedbacks-subtab='reviews']").click()
            page.locator("[data-feedbacks-load]").click()
            page.wait_for_selector("[data-feedbacks-table] tbody tr")
            page.wait_for_function("""width => {
                const th = document.querySelector("[data-feedbacks-column-key='created_date']");
                return th && Math.abs(th.getBoundingClientRect().width - width) <= 2;
            }""", arg=after_width, timeout=5000)
            persisted_width = header.evaluate("node => node.getBoundingClientRect().width")
            if abs(persisted_width - after_width) > 2:
                raise AssertionError(f"feedbacks width after reload: {persisted_width}, saved {saved}")
            page.locator("[data-feedbacks-ai-analyze]").click()
            page.wait_for_function(
                "() => document.querySelector('[data-feedbacks-error]')?.textContent.includes('ошибками')"
            )
            if len(ai_request_batches) != 24:
                raise AssertionError(f"feedbacks AI queue must process all visible rows, got {ai_request_batches}")
            if any(len(batch) != 1 for batch in ai_request_batches):
                raise AssertionError(f"feedbacks AI queue must send one row per request, got {ai_request_batches}")
            if ai_request_batches[0] != ["browser-1"] or ai_request_batches[1] != ["browser-2"]:
                raise AssertionError(f"feedbacks AI queue must follow visible row order, got {ai_request_batches[:3]}")
            first_fit = page.locator("[data-feedbacks-table] tbody tr").nth(0).locator("td").nth(4).inner_text()
            if "Да" not in first_fit:
                raise AssertionError(f"AI-positive feedbacks must sort first, got {first_fit!r}")
            table_text_after_ai = page.locator("[data-feedbacks-table] tbody").inner_text()
            if "Нецензурная лексика" not in table_text_after_ai:
                raise AssertionError("feedbacks AI table must render exact WB category labels")
            for old_label in ("Недостаточно данных", "Претензия к товару", "Доставка, ПВЗ или логистика WB", "Мат, оскорбления или угрозы"):
                if old_label in table_text_after_ai:
                    raise AssertionError(f"feedbacks AI table must not render old/internal category label {old_label!r}")
            if "В отзыве присутствует нецензурная лексика" not in table_text_after_ai:
                raise AssertionError("feedbacks AI reason column must render complaint description text")
            if "Ошибка" not in page.locator("[data-feedbacks-table] tbody").inner_text():
                raise AssertionError("row-level AI failure must be visible in the feedbacks table")
            page.locator("[data-feedbacks-ai-analyze]").click()
            page.wait_for_function(
                "() => document.querySelector('[data-feedbacks-source-note]')?.textContent.includes('AI готово')"
            )
            if len(ai_request_batches) != 25 or ai_request_batches[-1] != ["browser-2"]:
                raise AssertionError(f"feedbacks AI retry must process only failed/unresolved rows, got {ai_request_batches}")
            page.locator("[data-feedbacks-ai-filter]").select_option("yes")
            filtered_count = page.locator("[data-feedbacks-table] tbody tr").count()
            if filtered_count != 24:
                raise AssertionError(f"AI filter yes must leave analyzed queue rows, got {filtered_count}")

            page.locator("[data-feedbacks-subtab='reviews']").click()
            large_feedbacks_mode = True
            page.locator("[data-feedbacks-load]").click()
            page.wait_for_function("() => document.querySelectorAll('[data-feedbacks-table] tbody tr').length === 650")
            page.wait_for_selector("[data-feedbacks-table-scroll]", state="visible")
            large_scroll_metrics = page.locator("[data-feedbacks-table-scroll]").last.evaluate(
                """node => {
                    const table = node.querySelector("[data-feedbacks-table]");
                    const shell = node.closest("[data-feedbacks-table-shell]");
                    const result = node.closest("[data-feedbacks-result]");
                    const page = document.querySelector("[data-web-vitrina-page]");
                    const doc = document.documentElement;
                    const body = document.body;
                    const style = getComputedStyle(node);
                    const rectWidth = (element) => element ? element.getBoundingClientRect().width : 0;
                    return {
                        scrollHeight: node.scrollHeight,
                        clientHeight: node.clientHeight,
                        scrollWidth: node.scrollWidth,
                        clientWidth: node.clientWidth,
                        tableWidth: rectWidth(table),
                        shellWidth: rectWidth(shell),
                        resultWidth: rectWidth(result),
                        pageWidth: rectWidth(page),
                        documentOverflow: Math.max(doc.scrollWidth, body ? body.scrollWidth : 0) - doc.clientWidth,
                        overflowX: style.overflowX,
                        rows: document.querySelectorAll("[data-feedbacks-table] tbody tr").length,
                    };
                }"""
            )
            if large_scroll_metrics["scrollHeight"] <= large_scroll_metrics["clientHeight"]:
                raise AssertionError(f"large feedbacks table must stay inside internal scroll container: {large_scroll_metrics}")
            if large_scroll_metrics["scrollWidth"] <= large_scroll_metrics["clientWidth"]:
                raise AssertionError(f"wide feedbacks table must use internal horizontal scroll: {large_scroll_metrics}")
            if large_scroll_metrics["overflowX"] not in ("auto", "scroll"):
                raise AssertionError(f"feedbacks table scroll must expose horizontal overflow: {large_scroll_metrics}")
            if large_scroll_metrics["documentOverflow"] > 4:
                raise AssertionError(f"wide feedbacks table must not widen the page: {large_scroll_metrics}")
            if large_scroll_metrics["shellWidth"] > large_scroll_metrics["resultWidth"] + 2:
                raise AssertionError(f"feedbacks table shell must stay bounded by its result container: {large_scroll_metrics}")
            if large_scroll_metrics["clientWidth"] > large_scroll_metrics["resultWidth"] + 2:
                raise AssertionError(f"feedbacks table scroll viewport must stay bounded by its result container: {large_scroll_metrics}")
            request_count_before_large_queue = len(ai_request_batches)
            page.locator("[data-feedbacks-ai-analyze]").click()
            page.wait_for_function(
                "() => document.querySelector('[data-feedbacks-error]')?.textContent.includes('максимум очереди')"
            )
            if len(ai_request_batches) != request_count_before_large_queue:
                raise AssertionError("oversized feedbacks AI queue must fail before sending row requests")

            large_feedbacks_mode = False
            page.reload(wait_until="domcontentloaded")
            page.locator("[data-unified-tab-button='vitrina']").click()
            page.wait_for_function(
                """() => {
                    const label = document.querySelector("[data-history-label]");
                    return Boolean(label && !label.textContent.includes("загрузка периода"));
                }"""
            )
            page.wait_for_selector("[data-unified-tab-button='feedbacks']")
            page.locator("[data-unified-tab-button='feedbacks']").click()
            page.locator('[data-customer-tab="complaints"]').click()
            page.locator("[data-feedbacks-subtab='reviews']").click()
            page.locator("[data-feedbacks-load]").click()
            page.wait_for_function("() => document.querySelectorAll('[data-feedbacks-table] tbody tr').length === 24")
            page.locator("[data-feedbacks-ai-analyze]").click()
            page.wait_for_function(
                "() => document.querySelector('[data-feedbacks-source-note]')?.textContent.includes('AI готово')"
            )
            page.wait_for_function("() => Array.from(document.querySelectorAll('[data-feedbacks-select-row]')).some(node => !node.disabled)")
            if page.locator('[data-feedbacks-select-row="browser-1"]').count() != 1:
                raise AssertionError("feedbacks table must render a row checkbox for the journaled row")
            if not page.locator('[data-feedbacks-select-row="browser-1"]').is_disabled():
                raise AssertionError("existing complaint journal records must disable selection")
            first_enabled_checkbox = page.locator("[data-feedbacks-select-row]:not([disabled])").first
            selected_feedback_id = first_enabled_checkbox.get_attribute("data-feedbacks-select-row")
            if not selected_feedback_id:
                raise AssertionError("enabled submit checkbox must expose feedback_id")
            first_enabled_checkbox.check()
            if not page.locator("[data-feedbacks-submit-selected]").is_enabled():
                raise AssertionError("submit-selected button must enable after an analyzed, non-journaled row is selected")
            if "Выбрано: 1" not in page.locator("[data-feedbacks-submit-selected-count]").inner_text():
                raise AssertionError("submit-selected UI must show selected count")
            page.locator("[data-feedbacks-submit-selected]").click()
            page.wait_for_function(
                "() => document.querySelector('[data-feedbacks-submit-log-body]')?.textContent.includes('row_skipped_not_actionable')"
            )
            submit_log_text = page.locator("[data-feedbacks-submit-log-body]").inner_text()
            if "status: success" not in submit_log_text:
                raise AssertionError(f"submit-selected log must render final job status, got {submit_log_text!r}")
            if not complaints_submit_requests:
                raise AssertionError("submit-selected button must call backend route")
            if complaints_submit_requests[-1].get("feedback_ids") != [selected_feedback_id]:
                raise AssertionError(f"submit-selected payload must include selected id only, got {complaints_submit_requests[-1]}")
            if not complaints_submit_job_polls:
                raise AssertionError("submit-selected UI must poll job route")
            if (complaints_submit_receipt["external_confirmed"] or complaints_submit_receipt["state"] != "processing"
                    or not complaints_submit_receipt["source_ref"]["scope_proven"]
                    or complaints_submit_receipt["source_ref"]["request_key"] != complaints_submit_requests[-1]["request_key"]):
                raise AssertionError("queued complaint receipt must bind exact selection without confirming WB submission")
            selected_row_text = page.locator(f'[data-feedbacks-select-row="{selected_feedback_id}"]').locator("xpath=ancestor::tr").inner_text()
            if "Пропущена" not in selected_row_text:
                raise AssertionError(f"selected skipped row must show attempt status instead of dash, got {selected_row_text!r}")
            # Reload reads retained native schedule proof; no form POST repeats.
            source_before_reload = schedule_store.path.read_bytes()
            page.reload(wait_until="domcontentloaded")
            recovered = page.evaluate("async record => {await loadFeedbacksAutomation();return await readComplaintScheduleReceipt(record);}",
                {"identity": saved_receipt["operation_id"], "body": saved_receipt["request"]})
            if recovered != saved_receipt or schedule_store.path.read_bytes() != source_before_reload:
                raise AssertionError("reload must recover byte-unchanged native schedule receipt by exact identity")
            if len(automation_schedule_requests) != 1 or len(automation_run_now_requests) != 1:
                raise AssertionError("reload must not repeat schedule-save or run-now POST")
            blocked = page.evaluate("async () => {state.feedbacks.automation.sourceRevision='';await saveFeedbacksAutomationSchedules();return state.feedbacks.automation.error;}")
            if "Текущая версия расписания не подтверждена" not in blocked or len(automation_schedule_requests) != 1:
                raise AssertionError("missing source revision must still refuse before schedule POST")
            if schedule_store.path.read_bytes() != source_before_reload:
                raise AssertionError("GET recovery and missing-version refusal must leave native source bytes unchanged")
            matches = page.evaluate("""proof => {
                const record={identity:proof.schedule.operation_id,body:proof.schedule.request};
                return [complaintScheduleMatches(proof.schedule,record),
                    complaintScheduleMatches({...proof.schedule,actor:'foreign'},record),
                    complaintScheduleMatches({...proof.schedule,operation_id:'complaint-schedules:foreign_identity_0001'},record),
                    complaintRunMatches(proof.run,{identity:proof.run.operation_id,digest:proof.run.request_digest}),
                    complaintRunMatches(proof.run,{identity:proof.run.operation_id,digest:'foreign'}),
                    complaintRunMatches({...proof.run,actor:'foreign'},{identity:proof.run.operation_id,digest:proof.run.request_digest})];
            }""", {"schedule": saved_receipt, "run": automation_run_receipt})
            if matches != [True, False, False, True, False, False]:
                raise AssertionError("receipt matcher must reject foreign actor, operation identity and run digest")
        finally:
            browser.close()
            prompt_temp.cleanup()

    return {
        "base_url": base_url,
        "feedbacks_tab_present": True,
        "range_outside_click_closes": True,
        "star_filter_changes_query": True,
        "table_rows": 24,
        "ai_columns_present": True,
        "ai_request_batches": len(ai_request_batches),
        "ai_request_max_batch_size": max((len(batch) for batch in ai_request_batches), default=0),
        "export_requests": len(export_requests),
        "large_table_rows": 650,
        "large_range_picker": True,
        "model_selector_discovery": selected_model,
        "prompt_full_width": True,
        "broken_local_storage_ignored": True,
        "resizable_columns": True,
        "ai_retry_requests": 1,
        "large_queue_blocked": True,
        "ai_filter_works": True,
        "complaints_tab_visible": True,
        "complaints_sync_requests": len(complaints_sync_requests),
        "complaints_job_polls": len(complaints_job_polls),
        "complaints_submit_requests": len(complaints_submit_requests),
        "complaints_submit_job_polls": len(complaints_submit_job_polls),
        "automation_schedule_requests": len(automation_schedule_requests),
        "automation_run_now_requests": len(automation_run_now_requests),
        "automation_run_detail_requests": len(automation_run_detail_requests),
        "automation_run_requests": len(automation_run_requests),
        "feedbacks_dark_toolbar": True,
        "feedbacks_action_button_heights": feedbacks_dark_layout.get("buttonHeights", []),
        "history_reload_before_activation": history_reload_before_activation,
        "schedule_receipt_get_only_recovery": len(automation_schedule_reads),
        "schedule_and_run_posts": [len(automation_schedule_requests), len(automation_run_now_requests)],
        "run_receipt_native_state": automation_run_receipt["state"],
    }


def _feedbacks_payload(*, row_count: int) -> dict[str, object]:
    return {
        "contract_name": "sheet_vitrina_v1_feedbacks",
        "contract_version": "v1",
        "meta": {
            "date_from": "2026-04-23",
            "date_to": "2026-04-29",
            "stars": [2, 3, 4, 5],
            "fetched_at": "2026-04-29T09:00:00Z",
            "source": "WB API / feedbacks",
        },
        "summary": {
            "total": row_count,
            "by_star": {"1": 0, "2": 0, "3": 0, "4": 0, "5": row_count},
            "answered": 0,
            "unanswered": row_count,
        },
        "schema": {"columns": []},
        "rows": [
            {
                "feedback_id": f"browser-{index}",
                "created_at": f"2026-04-{29 - min(index, 20):02d}T07:00:00Z",
                "created_date": f"2026-04-{29 - min(index, 20):02d}",
                "product_valuation": 5,
                "answer_status": "Без ответа",
                "is_answered": False,
                "nm_id": 210183919 + index,
                "supplier_article": f"WB-{index}",
                "product_name": "Товар A",
                "brand_name": "Brand",
                "text": "Текст отзыва " + ("длинный фрагмент " * 8),
                "review_tags": ["Плохое качество"] if index == 1 else [],
                "tag_source": "official_wb_api" if index == 1 else "none",
                "pros": "Плюсы",
                "cons": "",
                "answer_text": "",
            }
            for index in range(1, row_count + 1)
        ],
    }


def _prompt_payload(*, status: str, model: str = "gpt-5-mini") -> dict[str, object]:
    prompt = "Сохранённый промпт" if status == "ready" else ""
    return {
        "contract_name": "sheet_vitrina_v1_feedbacks_ai_prompt",
        "contract_version": "v1",
        "prompt": prompt,
        "model": model,
        "available_models": ["gpt-5.5", "gpt-5.4-mini", "gpt-5-mini", "gpt-5"],
        "preferred_models": ["gpt-5.5", "gpt-5.4", "gpt-5.4-mini", "gpt-5.4-nano", "gpt-5.2", "gpt-5.2-pro", "gpt-5", "gpt-5-mini", "gpt-5-nano"],
        "unavailable_models": [{"model": "gpt-5.4", "reason": "not returned by /v1/models for current key"}],
        "model_source": "saved" if status == "ready" else "default",
        "model_discovery_status": "available",
        "model_discovery_error": "",
        "starter_prompt": "Стартовый промпт разбора отзывов: reason = текст для поля «Опишите ситуацию», category только WB.",
        "updated_at": "2026-04-29T09:00:00Z" if status == "ready" else None,
        "status": status,
    }


def _ai_payload(rows: list[dict[str, object]]) -> dict[str, object]:
    feedback_ids = [str(row.get("feedback_id") or "") for row in rows if row.get("feedback_id")]
    return {
        "contract_name": "sheet_vitrina_v1_feedbacks_ai_analysis",
        "contract_version": "v1",
        "meta": {"analyzed_at": "2026-04-29T09:00:00Z", "row_count": len(feedback_ids)},
        "results": [
            {
                "feedback_id": feedback_id,
                "complaint_fit": "yes",
                "complaint_fit_label": "Да",
                "category": "product_quality_claim" if feedback_id == "browser-3" else "profanity",
                "category_label": "Претензия к товару" if feedback_id == "browser-3" else "Нецензурная лексика",
                "reason": "В отзыве присутствует нецензурная лексика, что нарушает правила публикации отзывов.",
                "confidence": "high",
                "confidence_label": "Высокая",
                "evidence": "фрагмент",
            }
            for feedback_id in feedback_ids
        ],
    }


def _complaints_payload(*, status_label: str = "Ждёт ответа") -> dict[str, object]:
    waiting_count = 1 if status_label == "Ждёт ответа" else 0
    rejected_count = 1 if status_label == "Отклонена" else 0
    return {
        "contract_name": "sheet_vitrina_v1_feedbacks_complaints",
        "contract_version": "v1",
        "meta": {
            "record_count": 1,
            "auto_sync_on_page_load": False,
            "generated_at": "2026-05-02T04:00:00Z",
        },
        "summary": {
            "total": 1,
            "waiting_response": waiting_count,
            "by_selection": {"expanded": {"waiting_response": waiting_count, "rejected": rejected_count}},
            "by_verification": {"fact": {"waiting_response": waiting_count, "rejected": rejected_count}},
            "by_basis": {"different_variant": {"label": "Другой вид стекла", "waiting_response": waiting_count,
                                                  "rejected": rejected_count}},
            "satisfied": 0,
            "rejected": rejected_count,
            "error": 0,
        },
        "schema": {
            "columns": [
                {"key": "complaint_status_label", "label": "Статус жалобы"},
                {"key": "wb_category_label", "label": "Категория WB"},
                {"key": "complaint_text", "label": "Текст жалобы"},
                {"key": "submitted_at", "label": "Дата подачи"},
                {"key": "review_created_at", "label": "Дата отзыва"},
                {"key": "rating", "label": "Оценка"},
                {"key": "nm_id", "label": "nmId"},
                {"key": "supplier_article", "label": "Артикул"},
                {"key": "product_name", "label": "Товар"},
                {"key": "review_text", "label": "Текст отзыва"},
                {"key": "ai_complaint_fit_label", "label": "Подходит для жалобы"},
                {"key": "ai_category_label", "label": "Категория AI"},
                {"key": "ai_reason", "label": "Причина AI / текст ситуации"},
                {"key": "feedback_id", "label": "ID отзыва"},
                {"key": "match_status", "label": "Match status"},
                {"key": "match_score", "label": "Match score"},
                {"key": "last_error", "label": "Ошибка"},
            ]
        },
        "rows": [
            {
                "complaint_status_label": status_label,
                "wb_category_label": "Другое",
                "complaint_text": "Просим проверить отзыв: тестовое описание.",
                "submitted_at": "2026-05-02T04:00:00Z",
                "review_created_at": "2026-05-01T12:00:00Z",
                "rating": "1",
                "nm_id": "123456",
                "supplier_article": "ART-1",
                "product_name": "Товар",
                "review_text": "Текст отзыва " * 16 + "последняя строка",
                "ai_complaint_fit_label": "Да",
                "ai_category_label": "Другое",
                "ai_reason": "Просим проверить отзыв: тестовое описание.",
                "feedback_id": "browser-1",
                "match_status": "exact",
                "match_score": "1.0",
                "last_error": "",
            }
        ],
    }


def _assert_node_hidden(locator: object, expected_hidden: bool, message: str) -> None:
    actual_hidden = locator.evaluate("node => node.hidden")
    if bool(actual_hidden) != expected_hidden:
        raise AssertionError(message)


if __name__ == "__main__":
    main()
