"""Check stored values against the dated calculation, independently of publication status."""
from __future__ import annotations

from packages.application.fulfillment_capital import KEYS, METHOD, MISSING_BREAKDOWN, seal


def values(cells):
    return {key: cell[0] for key, cell in cells.items() if key.partition("|")[2] in KEYS}


def has_capital(metadata):
    return any(key.partition("|")[2] in KEYS for key in metadata["members"])


def verify(unit):
    proof = unit.get("fulfillment")
    if proof is None:  # Before activation or an immutable legacy object.
        return
    actual = values(unit["cells"])
    basis = {k: v for k, v in proof.items() if k != "values_digest"}
    if (proof.get("method") != METHOD or proof.get("date") != unit["date"]
            or proof != seal(basis, actual)):
        raise ValueError("fulfillment_history_value_mismatch")
    if proof["state"] == "missing":
        if any(v not in ("", None) for v in actual.values()):
            raise ValueError("fulfillment_history_unbound_value")
    elif proof["state"] == "retained":
        if not proof.get("retained_object") or not proof.get("reason"):
            raise ValueError("fulfillment_history_retention_unproven")
    elif (proof["state"] not in ("partial", "preliminary")
            or not all(proof.get(k) for k in ("book_version", "presentation_version",
                "presentation_digest", "generation", "capture", "source", "ready_target"))):
        raise ValueError("fulfillment_history_source_missing")


def protect_past(store, old, unit, *, business_day, deadline, historical_receipt=None):
    """A formula epoch change dirties every rolling date. It grants no backfill.

    Keep the complete old capital slice together (including all membership
    and partial-value cells). Do not mix old FF with revised totals. Native
    receipt revisions have their own authenticated, dated publication guards.
    """
    day = unit["date"]
    proof = unit.get("fulfillment")
    if not old or day >= business_day or day not in old["days"]:
        return unit
    reasons = (proof or {}).get("reasons", ())
    incomplete = next((reason for reason in (
        MISSING_BREAKDOWN, "incomplete_roster", "incomplete_valuation", "incomplete_product_capital"
    ) if reason in reasons), None)
    authorized = proof and proof.get("special") and historical_receipt and day in historical_receipt.dates
    if authorized and not incomplete and proof["state"] != "missing":
        return unit
    ref = old["days"][day]
    metadata = store._read_day_metadata(ref)
    prior = metadata.get("fulfillment", {})
    if not proof:
        if not prior and not has_capital(metadata):
            return unit
        proof = {"state": "missing", "reason": "missing_dated_basis"}
    legacy = not prior or prior.get("reason") == "legacy_requires_review"
    # Once finalized, a different presentation requires an authenticated
    # historical publication. A different book can carry the same presentation.
    changed = (prior.get("finalization") and
               prior.get("presentation_digest") != proof.get("presentation_digest"))
    replaceable = not legacy and proof["state"] != "missing" and not changed
    if replaceable and not incomplete:
        return unit
    from packages.application.owned_history_native_ack import _object
    previous = _object(store, day, ref, store.day_catalogs(old)[day], deadline or float("inf"))
    if incomplete and (replaceable or authorized) and proof["state"] != "missing":
        # A valid receipt cannot authorize the loss of an observed quantity
        # or price. Keep the entire capital slice if any such value is lost.
        incoming = values(unit["cells"])
        if not any(v not in ("", None) and incoming.get(k) in ("", None)
                   for k, v in values(previous["cells"]).items()):
            return unit
    def capital(key):
        return key.partition("|")[2].startswith(("own_capital_", "total_own_capital_", "avg_own_capital_")) or key.partition("|")[2] in KEYS
    saved = {k: cell for k, cell in previous["cells"].items() if capital(k)}
    present = {k for k in unit["cells"] if capital(k)}
    # No implicit deletion, identity reassignment or silent enrollment on a
    # schema change. An extra catalog row is not a historical observation.
    if not saved.keys() <= present:
        raise ValueError("fulfillment_history_retained_scope_changed")
    for key in present:
        if key in saved:
            unit["cells"][key] = saved[key]
        else:
            cell = unit["cells"][key]
            unit["cells"][key] = ["", "", *cell[2:5], "unavailable", "warning",
                "Нет принятого значения на эту дату.", "missing", "", "", "unknown_scope", None, "", "", ""]
    unit["members"] = [k for k in unit["members"] if not capital(k)] + [
        k for k in previous["members"] if capital(k)]
    unit["fulfillment"] = seal({"method": METHOD, "date": day, "state": "retained",
        "reason": "legacy_requires_review" if legacy else (
            "closed_presentation_changed" if changed else
            incomplete or proof["reason"]),
        "presentation_digest": prior.get("presentation_digest"),
        "finalization": prior.get("finalization"),
        "retained_object": prior.get("retained_object", ref)}, values(unit["cells"]))
    return unit
