"""Explicit identity evidence shared by complaint status sync and recovery."""

from collections import Counter
from collections.abc import Mapping


FEEDBACK_ATTRIBUTES = ("data-feedback-id", "data-review-id", "feedback-id", "review-id")
SELLER_ATTRIBUTES = ("data-supplier-id", "data-seller-id", "supplier-id", "seller-id")
COMPLAINT_ATTRIBUTES = ("data-complaint-id", "complaint-id")
IDENTITY_ATTRIBUTES = FEEDBACK_ATTRIBUTES + SELLER_ATTRIBUTES + COMPLAINT_ATTRIBUTES
SELLER_KEYS = (
    "current_supplier_id", "current_supplier_external_id", "analytics_supplier_id",
    "seller_id", "supplier_id",
)


def _row_ids(row, keys):
    sources = (row, row.get("hidden_ids"), row.get("data_attributes"), *(row.get("identity_cells") or ()))
    return {
        str(source[key]).strip()
        for source in sources if isinstance(source, Mapping)
        for key in keys if source.get(key) is not None and str(source[key]).strip()
    }


def feedback_ids(row):
    return _row_ids(row, ("feedback_id", "seller_portal_feedback_id", "review_id") + FEEDBACK_ATTRIBUTES)


def complaint_ids(row):
    return _row_ids(row, ("complaint_id",) + COMPLAINT_ATTRIBUTES)


def complaint_seller_ids(row):
    return _row_ids(row, SELLER_KEYS + SELLER_ATTRIBUTES)


def seller_ids(value):
    return {str(value.get(key) or "").strip() for key in SELLER_KEYS} - {""}


def verified_statuses(tabs, seller_id):
    """Resolve the same evidence for the journal and an outstanding send."""
    if not seller_id:
        return {}
    excluded = set()
    complaints = Counter()
    # The collector already collapsed repeat observations. A complaint seen
    # against a second feedback ID must not attest either, even across tabs.
    for tab in ("pending", "answered"):
        group = tabs.get(tab) or {}
        stats = group.get("collection_stats") or {}
        excluded.update(stats.get("overflow_feedback_ids") or [])
        complaints.update(stats.get("overflow_complaint_ids") or [])
        for row in group.get("rows") or []:
            complaints.update(complaint_ids(row))
    matches = {}
    for tab in ("pending", "answered"):
        for row in (tabs.get(tab) or {}).get("rows") or []:
            ids = feedback_ids(row)
            if len(ids) != 1:
                # A conflict also rules out a clean-looking row for either ID.
                excluded.update(ids)
                continue
            identity = next(iter(ids))
            sellers = complaint_seller_ids(row)
            complaint = complaint_ids(row)
            if (
                identity in matches
                or row.get("identity_incomplete")
                or len(complaint) > 1
                or any(complaints[key] > 1 for key in complaint)
                or (sellers and sellers != {seller_id})
            ):
                excluded.add(identity)
                continue
            status = "waiting_response" if tab == "pending" else answered_status(row)
            if not status:
                excluded.add(identity)
                continue
            matches[identity] = (row, status)
    return {key: value for key, value in matches.items() if key not in excluded}


def answered_status(row):
    decision = str(row.get("decision_label") or "").strip()
    return {"approved": "satisfied", "rejected": "rejected"}.get(decision, "")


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
    if not my.get("success") or my.get("blocker"):
        raise ComplaintDeferred(fail)
    match = verified_statuses(my, seller_id).get(feedback_id)
    if not match:
        raise ComplaintDeferred(fail)
    row, status = match
    return {
        "feedback_id": feedback_id,
        "seller_id": seller_id,
        "status": status,
        "request_id": request_id,
        "observed_at": report["finished_at"],
        "identity": "explicit_feedback_id",
        "row": dict(row),
    }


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
