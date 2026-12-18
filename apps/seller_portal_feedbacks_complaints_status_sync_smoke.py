"""Local smoke checks for read-only complaints status sync matching."""

from __future__ import annotations

from pathlib import Path
import json
import os
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.seller_portal_feedbacks_complaints_status_sync import (  # noqa: E402
    _apply_status_updates,
    _augment_session_with_storage_supplier_context,
    _can_try_direct_complaints_routes,
    _status_sync_capabilities,
)
from packages.application.sheet_vitrina_v1_feedbacks_complaints import JsonFileFeedbacksComplaintJournal  # noqa: E402


def _assert_v3_readback():
    from types import SimpleNamespace
    from unittest.mock import patch
    from apps import seller_portal_feedbacks_complaints_status_sync as sync
    from apps import seller_portal_feedbacks_matching_replay as replay
    from packages.application.feedback_complaints_readback import verified_statuses

    def row(key, status):
        return {"id": key, "supplierComplaints": {
            "feedbackComplaint": {"status": status, "id": 1, "isAvailable": False},
        }}

    def response(rows, cursor=""):
        return {"status": 200, "ok": True, "json": {"error": False, "data": {
            "feedbacks": rows, "pages": {"next": cursor} if cursor else {},
        }}}

    def request(endpoint, method="GET"):
        return SimpleNamespace(url=endpoint, method=method,
                               headers={"authorizev3": "example", "Cookie": "private"})

    headers = {}
    root = replay._V3_LIST
    for path in ("https://example.invalid/" + root, root + "/complaints", root + "/other"):
        replay.capture_seller_portal_feedback_headers(request(path), headers)
    replay.capture_seller_portal_feedback_headers(request(root, "PATCH"), headers)
    assert not headers
    replay.capture_seller_portal_feedback_headers(request(root + "?limit=5"), headers)
    def evaluate(source, params):
        assert params["endpoint"] == root and params["requestHeaders"] == {"authorizev3": "example"}
        assert "method: 'GET'" in source and "redirect: 'error'" in source
        return response([])
    assert replay.fetch_seller_portal_feedbacks_page(
        SimpleNamespace(evaluate=evaluate), cursor="", is_answered=True, limit=20, request_headers=headers
    )["ok"]
    replay.capture_seller_portal_feedback_headers(request(replay.SELLER_PORTAL_FEEDBACKS_ENDPOINT), headers)
    assert replay._list_endpoint(headers) == replay.SELLER_PORTAL_FEEDBACKS_ENDPOINT

    def capture(event, callback):
        for key, value in (("seller-lk", "opaque-first"), ("seller-lk", "opaque-second"),
                           ("wb-seller-lk", "opaque-third")):
            req = request(root + "/complaints?cursor=")
            req.headers[key] = value
            callback(req)
    context = SimpleNamespace(cookies=lambda origins: [{"name": "x-supplier-id", "value": "seller"}])
    page = SimpleNamespace(on=capture, context=context, evaluate=lambda expression: None,
                           wait_for_timeout=lambda ms: None)
    config = SimpleNamespace(max_complaint_rows=500)
    dom = {"success": True, "pending": {"rows": [], "navigation": {"ok": True}},
           "answered": {"rows": [{"row_text": "no ID"}], "navigation": {"ok": True}}}
    def collect(pages, **options):
        with patch.object(sync, "scout_my_complaints", return_value=dom), patch.object(
            sync, "fetch_seller_portal_feedbacks_page", side_effect=pages
        ) as call:
            assert sync._status_tabs(page, config, "")["pending"]["rows"] == []
            assert call.call_count == 0
            result = sync._status_tabs(page, config, "seller", **options)
            assert all(c.kwargs["complaints"] and c.kwargs["request_headers"] == {"authorizev3": "example"}
                       for c in call.call_args_list)
            return result

    pending = response([row("pending", "review")])
    tabs = collect([pending, response([row("yes", "approved")], "next"), response([row("no", "rejected")])])
    assert "example" not in json.dumps(tabs) and "opaque-" not in json.dumps(tabs)
    assert {key: v[1] for key, v in verified_statuses(tabs, "seller").items()} == {
        "pending": "waiting_response", "yes": "satisfied", "no": "rejected"}
    assert "pending" not in verified_statuses(collect([pending, response([row("pending","rejected")])]), "seller")
    foreign = row("id", "approved")
    foreign["supplierComplaints"]["supplierId"] = "another"
    empty_wrong = response([])
    empty_wrong["json"]["data"]["sellerId"] = "foreign"
    for bad in (empty_wrong, response([foreign]), response([row("id","unknown")]), response([row("","approved")]),
                response([dict(row("id","approved"), sellerId="other")]),
                response([dict(row("id","approved"), feedbackId="different")]),
                response([], "again"), {"ok": False, "status": 503}):
        try:
            collect([pending,bad])
        except ValueError:
            pass
        else:
            raise AssertionError("bad WB status page accepted")
    config.max_complaint_rows = 1
    conflict = collect([pending, response([row("ok", "approved")], "second"),
                        response([row("ok","rejected")])])
    assert "ok" not in verified_statuses(conflict, "seller")
    older = collect([pending, response([row("recent", "approved")], "second"),
                     response([row("older", "rejected")])], exact_id="older")
    assert verified_statuses(older, "seller")["older"][1] == "rejected"
    with patch.object(sync, "MAX_NETWORK_PAGES", 1):
        try:
            collect([pending, response([row("id","approved")], "second")])
        except ValueError:
            pass
        else:
            raise AssertionError("status pagination limit must fail closed")
    def failed(*args):
        raise replay.PlaywrightError("private response")
    transport_error = replay.fetch_seller_portal_feedbacks_page(
        SimpleNamespace(evaluate=failed), cursor="", is_answered=True, limit=20, request_headers=headers)
    assert not transport_error["ok"] and "private" not in json.dumps(transport_error)
    from packages.adapters.seller_portal_web_source_collector import CollectorError
    with patch.object(sync, "_supplier_identity", side_effect=["verified", CollectorError("changed")]):
        try:
            collect([pending, response([])])
        except CollectorError:
            pass
        else:
            raise AssertionError("seller drift after lookup must block readback")
    # A later valid request must not erase evidence of a foreign supplier.
    for key, value in (("seller-lk", "42"), ("wb-seller-lk", "cccccccc-1111-2222-3333-555555555555")):
        def conflict(event, callback):
            req = request(root + "/complaints")
            req.headers[key] = value
            callback(req)
            capture(event, callback)
        with patch.object(page, "on", conflict):
            try:
                collect([])
            except ValueError as exc:
                assert str(exc) == "complaints_supplier_mismatch"
            else:
                raise AssertionError("foreign seller ID lost during header rotation")
    dom["answered"]["rows"][0]["feedback_id"] = "explicit"
    assert collect([])["answered"]["rows"] == dom["answered"]["rows"]
    assert sync._navigation_summary({"ok": True, "final_url": "https://seller.wildberries.ru/list?x=private#private"}) == {
        "ok": True, "final_url":"https://seller.wildberries.ru/list"}
    with patch.object(sync, "scout_my_complaints", return_value={"blocker": "private URL"}):
        assert "private" not in json.dumps(sync._status_tabs(page, config, "seller"))
    req = request(root + "/complaints")
    req.headers.update({"seller-lk": "another", "wb-seller-lk": "seller"})
    page.on = lambda event, callback: callback(req)
    try:
        collect([])
    except ValueError as exc:
        assert str(exc) == "complaints_supplier_mismatch"
    else:
        raise AssertionError("conflicting seller headers accepted")


def main() -> None:
    _assert_v3_readback()
    with TemporaryDirectory(prefix="complaints-status-sync-smoke-") as tmp:
        journal = JsonFileFeedbacksComplaintJournal(Path(tmp))
        journal.create_or_update(_record("pending-feedback", "Текст pending", "Другое"))
        journal.create_or_update(_record("approved-feedback", "Текст approved", "Другое", last_error="submit success not confirmed"))
        journal.create_or_update(_record("rejected-feedback", "Текст rejected", "Другое"))
        journal.create_or_update(_record("direct-feedback", "Direct text", "Другое"))
        journal.create_or_update(
            _record(
                "pros-only-feedback",
                "",
                "Другое",
                pros="Коробка была вскрыта",
                complaint_text="Отзыв касается вскрытой коробки.",
            )
        )
        journal.create_or_update(_record("already-satisfied", "Текст final satisfied", "Другое", status="satisfied"))
        journal.create_or_update(_record("already-rejected", "Текст final rejected", "Другое", status="rejected"))
        journal.create_or_update(_record("existing-error", "Текст error", "Другое", status="error"))
        report = {"aggregate": {}, "updates": []}
        rows = {
            "pending": {
                "collection_stats": {
                    "stop_reason": "no_new_complaint_rows_after_scroll",
                    "oldest_review_date": "2026-04-01",
                },
                "rows": [
                    _row("Текст pending", "Другое", decision="", status="pending"),
                    _row(
                        "Коробка была вскрыта",
                        "Другое",
                        decision="",
                        status="pending",
                        description="Отзыв касается вскрытой коробки.",
                    ),
                ]
            },
            "answered": {
                "collection_stats": {
                    "stop_reason": "max_complaint_rows_reached",
                    "oldest_review_date": "2026-04-01",
                },
                "rows": [
                    _row("Текст approved", "Другое", decision="approved", status="answered"),
                    _row("Текст rejected", "Другое", decision="rejected", status="answered"),
                    _row("unrelated visible text", "Другое", decision="approved", status="answered", hidden_feedback_id="direct-feedback"),
                    _row("unmatched", "Другое", decision="approved", status="answered"),
                    _row("чужой отзыв", "Другое", decision="rejected", status="answered", description="другое описание"),
                    _row("Текст final satisfied", "Другое", decision="rejected", status="answered"),
                    _row("Текст final rejected", "Другое", decision="approved", status="answered"),
                    _row("Текст error", "Другое", decision="approved", status="answered"),
                    _row(
                        "Коробка была вскрыта",
                        "Другое",
                        decision="approved",
                        status="answered",
                        description="Отзыв касается вскрытой коробки.",
                    ),
                ]
            },
        }
        _apply_status_updates(report, journal, journal.list_records(), rows, run_id="sync-1")
        statuses = {record["feedback_id"]: record["complaint_status"] for record in journal.list_records()}
        if statuses["pending-feedback"] != "waiting_response":
            raise AssertionError(f"pending tab must stay waiting_response: {statuses}")
        if statuses["approved-feedback"] != "satisfied":
            raise AssertionError(f"approved answered row must become satisfied: {statuses}")
        approved = journal.find_by_feedback_id("approved-feedback") or {}
        if approved.get("last_error"):
            raise AssertionError(f"resolved status sync must clear stale last_error: {approved}")
        if statuses["rejected-feedback"] != "rejected":
            raise AssertionError(f"rejected answered row must become rejected: {statuses}")
        if statuses["direct-feedback"] != "satisfied":
            raise AssertionError(f"direct feedback_id row must override text mismatch: {statuses}")
        if statuses["pros-only-feedback"] != "satisfied":
            raise AssertionError(f"pros/cons fallback must match the right answered row once: {statuses}")
        if statuses["already-satisfied"] != "satisfied":
            raise AssertionError(f"final satisfied record must be skipped by default: {statuses}")
        if statuses["already-rejected"] != "rejected":
            raise AssertionError(f"final rejected record must be skipped by default: {statuses}")
        if statuses["existing-error"] != "error":
            raise AssertionError(f"error record must be skipped by default: {statuses}")
        if report["aggregate"]["records_scanned"] != 5:
            raise AssertionError(f"default status sync scope must scan only waiting records: {report}")
        if report["aggregate"]["local_satisfied_records_skipped"] != 1:
            raise AssertionError(f"satisfied records must be counted as skipped: {report}")
        if report["aggregate"]["local_rejected_records_skipped"] != 1:
            raise AssertionError(f"rejected records must be counted as skipped: {report}")
        if report["aggregate"]["local_error_records_skipped"] != 1:
            raise AssertionError(f"error records must be counted as skipped: {report}")
        if report["aggregate"]["unmatched_rows"] != 5:
            raise AssertionError(f"unmatched row must be reported: {report}")
        if report["aggregate"]["duplicate_row_matches_skipped"] != 1:
            raise AssertionError(f"duplicate pending/answered match must be skipped: {report}")
        if report["aggregate"]["weak_matches_rejected"] < 1:
            raise AssertionError(f"weak status-sync matches must be diagnosed but rejected: {report}")
        if report["aggregate"]["statuses_updated"] != 5:
            raise AssertionError(f"each local complaint may update at most once: {report}")
        if report["aggregate"]["direct_matches"] != 1:
            raise AssertionError(f"direct feedback_id sync matches must be counted: {report}")
        if report["aggregate"]["strong_composite_matches"] != 4:
            raise AssertionError(f"strong composite sync matches must be counted: {report}")
        if report["aggregate"]["pending_collection_stop_reason"] != "no_new_complaint_rows_after_scroll":
            raise AssertionError(f"deep pending collection stats must be surfaced: {report}")
        if report["aggregate"]["answered_oldest_review_date"] != "2026-04-01":
            raise AssertionError(f"historical answered scan date must be surfaced: {report}")
    _assert_direct_complaints_session_fallback()
    _assert_status_sync_capability_summary()
    print("seller_portal_feedbacks_complaints_status_sync_smoke: OK")


def _assert_direct_complaints_session_fallback() -> None:
    previous = os.environ.get("SELLER_PORTAL_CANONICAL_SUPPLIER_ID")
    os.environ["SELLER_PORTAL_CANONICAL_SUPPLIER_ID"] = "canonical-supplier-id"
    try:
        with TemporaryDirectory(prefix="complaints-status-session-smoke-") as tmp:
            storage = Path(tmp) / "storage_state.json"
            storage.write_text(
                json.dumps(
                    {
                        "cookies": [
                            {
                                "name": "x-supplier-id",
                                "value": "canonical-supplier-id",
                                "domain": "seller.wildberries.ru",
                                "path": "/",
                            },
                            {
                                "name": "x-supplier-id-external",
                                "value": "canonical-supplier-id",
                                "domain": ".wildberries.ru",
                                "path": "/",
                            },
                        ],
                        "origins": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            session = _augment_session_with_storage_supplier_context(
                {
                    "ok": False,
                    "status": "seller_portal_session_invalid",
                    "supplier_context": {},
                },
                storage,
            )
            if not _can_try_direct_complaints_routes(session):
                raise AssertionError(f"canonical storage supplier should allow direct complaints probe: {session}")
            wrong = _augment_session_with_storage_supplier_context(
                {
                    "ok": False,
                    "status": "seller_portal_session_invalid",
                    "supplier_context": {"current_supplier_id": "wrong-supplier-id"},
                },
                storage,
            )
            if _can_try_direct_complaints_routes(wrong):
                raise AssertionError(f"wrong supplier must not allow direct complaints probe: {wrong}")
    finally:
        if previous is None:
            os.environ.pop("SELLER_PORTAL_CANONICAL_SUPPLIER_ID", None)
        else:
            os.environ["SELLER_PORTAL_CANONICAL_SUPPLIER_ID"] = previous


def _assert_status_sync_capability_summary() -> None:
    capabilities = _status_sync_capabilities(
        {
            "canonical_supplier_configured": True,
            "supplier_context": {"analytics_supplier_id": "canonical-supplier-id"},
        },
        {
            "warm_up": {"ok": True},
            "pending": {"navigation": {"ok": True}},
            "answered": {"navigation": {"ok": False, "blocker": "seller portal redirected to login/auth page"}},
        },
    )
    if not capabilities.get("seller_portal_base") or not capabilities.get("complaints_pending"):
        raise AssertionError(f"base/pending capabilities must be true: {capabilities}")
    if capabilities.get("complaints_answered"):
        raise AssertionError(f"answered auth redirect must be a route-specific failed capability: {capabilities}")


def _record(
    feedback_id: str,
    text: str,
    category: str,
    *,
    pros: str = "",
    complaint_text: str = "Просим проверить отзыв: тест.",
    last_error: str = "",
    status: str = "waiting_response",
) -> dict[str, object]:
    return {
        "feedback_id": feedback_id,
        "complaint_status": status,
        "wb_category_label": category,
        "complaint_text": complaint_text,
        "review_text": text,
        "pros": pros,
        "product_name": "Защитное стекло антишпион на iPhone 17 Pro Max",
        "last_error": last_error,
    }


def _row(
    text: str,
    category: str,
    *,
    decision: str,
    status: str,
    description: str = "Просим проверить отзыв: тест.",
    hidden_feedback_id: str = "",
) -> dict[str, object]:
    return {
        "review_text_snippet": text,
        "product_title": "Защитное стекло антишпион на iPhone 17 Pro Max",
        "complaint_reason": category,
        "complaint_description": description,
        "decision_label": decision,
        "displayed_status": status,
        "wb_response_snippet": decision,
        "hidden_ids": {"feedback_id": hidden_feedback_id} if hidden_feedback_id else {},
    }


if __name__ == "__main__":
    main()
