"""Identity-only evidence for recovery of an already accepted complaint send."""

from collections.abc import Mapping


def feedback_ids(row):
    hidden = row.get("hidden_ids") if isinstance(row.get("hidden_ids"), Mapping) else {}
    return {
        str(value).strip()
        for value in (
            hidden.get("feedback_id"),
            row.get("feedback_id"),
            row.get("seller_portal_feedback_id"),
            row.get("review_id"),
        )
        if value is not None and str(value).strip()
    }


def overflow_feedback_ids(tabs):
    return {
        identity
        for name in ("pending", "answered")
        for identity in ((tabs.get(name) or {}).get("collection_stats") or {}).get("overflow_feedback_ids", [])
    }


def seller_ids(value):
    return {
        str(value.get(key) or "").strip()
        for key in (
            "current_supplier_id",
            "current_supplier_external_id",
            "analytics_supplier_id",
            "seller_id",
            "supplier_id",
        )
    } - {""}


def exact_fresh_confirmation(report, *, feedback_id, seller_id, request_id):
    from packages.application.feedback_complaints_dispatch import ComplaintDeferred

    fail = "complaint_exact_readback_unconfirmed:" + feedback_id
    if (
        not seller_id
        or report.get("run_id") != request_id
        or report.get("errors")
        or not report.get("finished_at")
        or report.get("readback_contract") != "seller_feedback_exact_v1"
    ):
        raise ComplaintDeferred(fail)
    session = report.get("session") or {}
    if not session.get("ok") or seller_ids(
        session.get("live_supplier_context") or {}
    ) != {seller_id}:
        raise ComplaintDeferred(fail)
    my = report.get("my_complaints") or {}
    if not my.get("success") or my.get("blocker") or feedback_id in overflow_feedback_ids(my):
        raise ComplaintDeferred(fail)
    matches = []
    for tab in ("pending", "answered"):
        for row in (my.get(tab) or {}).get("rows") or []:
            ids = feedback_ids(row)
            if feedback_id not in ids:
                continue
            if ids != {feedback_id}:
                raise ComplaintDeferred(fail)
            observed_sellers = seller_ids(row) | seller_ids(row.get("hidden_ids") or {})
            if observed_sellers and observed_sellers != {seller_id}:
                raise ComplaintDeferred(fail)
            from apps.seller_portal_feedbacks_complaints_status_sync import (
                _status_from_answered_row,
            )

            status = (
                "waiting_response"
                if tab == "pending"
                else _status_from_answered_row(row)
            )
            matches.append(
                {
                    "feedback_id": feedback_id,
                    "seller_id": seller_id,
                    "status": status,
                    "request_id": request_id,
                    "observed_at": report["finished_at"],
                    "identity": "explicit_feedback_id",
                    "row": dict(row),
                }
            )
    # Neither composite matching, an old journal status, nor duplicate rows
    # provide a unique proof for this particular external send.
    if len(matches) != 1:
        raise ComplaintDeferred(fail)
    return matches[0]


def browser_wait_reason(report):
    """Native reporters sometimes encode auth/busy in data, not exceptions."""
    session = report.get("session") or {}
    if session and session.get("ok") is False:
        return "complaint_browser_or_session_unavailable"
    markers = (
        "session",
        "browser",
        "automation_lock",
        "automation_busy",
        "storage_state",
        "navigation",
        "login",
        "two_factor",
        "2fa",
        "auth_required",
        "captcha",
    )
    for error in report.get("errors") or []:
        text = str(error.get("stage") or "") + " " + str(error.get("code") or "")
        if any(marker in text.lower() for marker in markers):
            return (
                "seller_portal_automation_busy"
                if "busy" in text.lower()
                else "complaint_browser_or_session_unavailable"
            )
    return ""
