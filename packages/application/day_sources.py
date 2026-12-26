"""Evidence for a single reporting date. No readiness, visibility or retry policy."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from math import isclose, isfinite
from zoneinfo import ZoneInfo

from packages.application.ready_publication import canonical, digest
from packages.business_time import business_date_iso
from packages.contracts.source_attempt_diagnostics import source_digest
from packages.domain.finance_daily_report import (
    DAY_MONEY_FIELDS, finite_money, day_totals_verdict, validate_finance_daily_projection,
)

TBILISI = ZoneInfo("Asia/Tbilisi")
FUNNEL = "sales_funnel_history"
IMPRESSIONS = "seller_funnel_snapshot"
SEARCH = "web_source_snapshot"
BUYER = "wb_buyer_authenticated"
PRICE = "prices_snapshot"
AD_VALUES = ("ads_orders", "ads_clicks", "ads_atbs", "ads_views", "ads_sum", "ads_sum_price")
RATIOS = {
    "avg_addToCartConversion": ("cartCount", "open_card_count"),
    "avg_cartToOrderConversion": ("orderCount", "cartCount"),
    "avg_ads_ctr": ("ads_clicks", "ads_views"),
    "avg_ads_cr": ("ads_orders", "ads_clicks"),
    "avg_ads_cpc": ("ads_sum", "ads_clicks"),
}


@dataclass(frozen=True)
class DatedEvidence:
    """Independent facts supplied at the pinned read, never inferred from a gap.

    The reader receives (connection, day=...) and must check the same account,
    membership revisions, movements and orders before certifying an absence.
    A missing provider is equivalent to no evidence, never to a zero.
    """
    date: str
    version: str
    campaign_roster: dict = field(default_factory=dict)
    campaign_activity: dict = field(default_factory=dict)
    campaign_changes: dict = field(default_factory=dict)
    absences: dict = field(default_factory=dict)
    order_scope: dict = field(default_factory=dict)


def stamp(text):
    try:
        value = datetime.fromisoformat(text)
        return value.astimezone(TBILISI) if value.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def morning(day):
    return datetime.combine(date.fromisoformat(day) + timedelta(days=1), time(5), TBILISI)


def positive(value):
    return type(value) in (float, int) and isfinite(value) and value > 0


def _shared_buyer_observation(item, measured):
    """The prior v2 writer stored the non-wallet price only on the price pair."""
    ref = item.get("price_observation_reference")
    observations = item.get("metric_observations")
    if not _version(ref) or not isinstance(observations, dict):
        return False
    run, _, nm = ref.rpartition(":")
    proof = observations.get("buyer_nonwallet_price_rub")
    if (not isinstance(proof, dict) or proof != observations.get("buyer_wallet_price_rub")
            or proof != observations.get("effective_nonwallet_discount")):
        return False
    return (_version(run) and nm == str(item.get("nm_id"))
            and ref == item.get("discount_observation_reference") and stamp(item.get("measured_at")) == measured
            and item.get("status") == "observed" and item.get("currency") == "RUB"
            and item.get("seller_currency") == "RUB"
            and item.get("effective_discount_reason") == "calculated_current_profile_nonwallet"
            and item.get("seller_measured_at") == item.get("discount_seller_measured_at")
            and positive(item.get("seller_discounted_price_rub"))
            and item["seller_discounted_price_rub"] == item.get("discount_seller_discounted_price_rub")
            and proof.get("observation_reference") == ref and stamp(proof.get("measured_at")) == measured)


def _prior_buyer_window(proof, measured, diagnostics):
    """Check the original projection clock, including a legitimately retained daily value."""
    slot = stamp(diagnostics.get("slot_started_at"))
    cutoff = stamp(diagnostics.get("cutoff_at"))
    if ((diagnostics.get("slot_started_at") and not slot) or (diagnostics.get("cutoff_at") and not cutoff)
            or (slot and (business_date_iso(slot) != business_date_iso(measured) or cutoff and slot > cutoff))):
        return False
    fresh = slot <= measured < slot + timedelta(hours=3) if slot else None
    state = "daily" if not slot else "fresh" if fresh else "daily_preserved"
    age = proof.get("age_seconds")
    return (proof.get("state") == state and "fresh_in_slot" in proof and proof["fresh_in_slot"] is fresh
            and "age_seconds" in proof and (age is None if not cutoff else
                type(age) in (int, float) and age == max(0, (cutoff - measured).total_seconds())))


def buyer_times(item, day):
    """Wallet and discount may have different last-good, authenticated pairs."""
    wallet = stamp(item.get("price_measured_at"))
    buyer = stamp(item.get("discount_measured_at"))
    seller = stamp(item.get("discount_seller_measured_at"))
    base = item.get("discount_seller_discounted_price_rub")
    price = item.get("discount_nonwallet_price_rub")
    discount = item.get("effective_nonwallet_discount")
    result = {}
    if not item.get("profile_reference") or not item.get("auth_run_reference"):
        return result
    if (wallet and business_date_iso(wallet) == day and item.get("price_observation_reference")
            and positive(item.get("buyer_wallet_price_rub")) and positive(item.get("buyer_nonwallet_price_rub"))):
        result["buyer_wallet_price_rub"] = wallet.isoformat()
    if ("discount_nonwallet_price_rub" not in item and "buyer_wallet_price_rub" in result
            and buyer == wallet and _shared_buyer_observation(item, buyer)):
        price = item["buyer_nonwallet_price_rub"]
    if (buyer and seller and business_date_iso(buyer) == day == business_date_iso(seller)
            and abs((buyer - seller).total_seconds()) <= 300 and item.get("discount_observation_reference")
            and positive(base) and positive(price) and price <= base and type(discount) in (float, int)
            and isclose(discount, (base - price) / base, abs_tol=5.01e-7)):
        result["effective_nonwallet_discount"] = buyer.isoformat()
    return result


def _ids(values):
    return (isinstance(values, list) and all(type(i) is int and i > 0 for i in values)
            and len(values) == len(set(values)))


def _version(value):
    return isinstance(value, str) and bool(value.strip())


def _hash(value):
    return (isinstance(value, str) and len(value) == 71 and value.startswith("sha256:")
            and all(c in "0123456789abcdef" for c in value[7:]))


def _returned(diagnostics, key, day):
    return (diagnostics.get("schema_version") == "source_attempt_diagnostics_v1"
            and diagnostics.get("source_key") == key and diagnostics.get("source_date") == day
            and diagnostics.get("attempt_status") == "returned" and diagnostics.get("error_code") is None
            and _hash(diagnostics.get("source_digest")) and stamp(diagnostics.get("source_observed_at")) is not None)


def _receipt_version(receipt):
    return digest(canonical({k: v for k, v in receipt.items() if k != "version"}))


def _seal(receipt):
    # Bind the values AND the qualification. The raw response hash remains
    # stable across pinned reads. It is not the hash of a changed decision.
    receipt["version"] = _receipt_version(receipt)
    return receipt


def _intact(receipt, key, day):
    return (receipt.get("source_key") == key and receipt.get("column_date") == day
            and receipt.get("source_as_of_date") == day and _version(receipt.get("observation_version"))
            and receipt.get("version") == _receipt_version(receipt))


def _invalid(receipt):
    receipt.update(response_complete=False, fresh=False, facts={}, calculations={},
                   reason="source_evidence_missing_or_changed", version=None)
    if receipt.get("source_key") == "fin_report_daily":
        receipt["reconciled"] = False
    if receipt.get("source_key") == "ads_compact":
        receipt.update(valid_response=False, qualified_partial=False, qualified_missing_nm_ids=[])


def _fact(value, observed_at, *, origin=None, **qualifiers):
    return dict(value=value, source_value=value, observed_at=observed_at,
                origin=origin or ("missing" if value is None else "zero" if value == 0 else "value"),
                **qualifiers)


def _calculation(source, value, members, *, versions=None, **details):
    return _fact(value, details.pop("observed_at", source["source_observed_at"]), covered_nm_ids=sorted(members),
                 input_versions=versions or {source["source_key"]: source["observation_version"]}, **details)


def _finance_receipt(source, data, report):
    # validate_finance_daily_projection already bound pagination, row counts,
    # roster and the values digest. Independently check the identity of every
    # operation outside the projection before accepting the six totals.
    day = source["column_date"]
    ids = source["requested_nm_ids"]
    check = source.get("day_reconciliation")
    verdict = "unproven"
    source.update(facts={}, calculations={}, reconciled=False)
    if (report and source["response_complete"] and _returned(data["diagnostics"], "fin_report_daily", day)
            and isinstance(check, dict) and isinstance(check.get("all"), dict)):
        outside = check.get("outside")
        if isinstance(outside, dict) and all(
                nm.isascii() and nm.isdecimal() and len(nm) <= 20 and nm == str(int(nm)) and int(nm) > 0
                and isinstance(op, dict) and type(op.get("operations")) is int and op["operations"] > 0
                for nm, op in outside.items()):
            excluded = set(map(int, outside))
            seller = sorted(excluded | set(report["observed_activity_nm_ids"]))
            identity_ok = (not excluded.intersection(ids)
                and len(seller) == report["seller_sku_count"] and digest(canonical(seller)) == report["seller_sku_digest"]
                and report["source_observed_at"] == source["source_observed_at"]
                and report["snapshot_date"] == day)
            if identity_ok:
                verdict = day_totals_verdict(data, report)
                source["reconciled"] = verdict == "ok"
    source["response_complete"] = source["reconciled"]
    if not source["reconciled"]:
        source["reason"] = ("finance_amount_mismatch" if verdict == "mismatch"
                            else "finance_reconciliation_unproven")
        return
    source.update(contract_digest=report["contract_digest"], values_digest=report["values_digest"],
                  seller_sku_digest=report["seller_sku_digest"], seller_sku_count=report["seller_sku_count"])
    source["sku_values"] = {k: {} for k in DAY_MONEY_FIELDS}
    for row in data["items"]:
        nm = str(row["nm_id"])
        count = report["activity_row_counts"].get(nm, 0)
        facts = source["facts"][nm] = {}
        for key in DAY_MONEY_FIELDS:
            value = finite_money(row[key])
            source["sku_values"][key][nm] = value
            facts[key] = _fact(value, source["source_observed_at"], operations=count,
                origin=None if count else "complete_report_no_matching_operation")
    # The displayed five sums use projected SKUs. Seller-wide storage is
    # separate. The all-seller reconciliation must never inflate SKU sums.
    for key, values in source["sku_values"].items():
        source["calculations"]["TOTAL|total_" + key] = _calculation(source, sum(values.values()), ids)
    source["calculations"]["TOTAL|fin_storage_fee_total"] = _calculation(
        source, finite_money(data["storage_total"]["fin_storage_fee_total"]), ids, seller_level=True)


def _price_receipt(source, rows, diagnostics):
    day, observed = source["column_date"], source["source_observed_at"]
    buyer = source["source_key"] == BUYER
    source["facts"] = {}
    if buyer:
        # A missing field on just one current row cannot establish the older format.
        prior_projection = all("discount_nonwallet_price_rub" not in row for row in rows)
        # A retained daily value can be identical in two different slots.
        # Keep the projection binding inside the sealed receipt as well.
        source["projection_binding"] = dict(
            frozen_input_digest=diagnostics.get("frozen_input_digest", ""),
            slot_started_at=diagnostics.get("slot_started_at", ""),
            publication_cutoff_at=diagnostics.get("cutoff_at", ""),
            auth_run_reference=diagnostics.get("current_auth_run_reference", ""),
            profile_reference=diagnostics.get("current_profile_reference", ""))
    if buyer and not observed:
        # A persisted daily projection has no HTTP response time. Never use
        # the projection read clock, slot or accepted_at as a new measurement.
        observed = max((at for row in rows for k in ("price_measured_at", "discount_measured_at",
            "discount_seller_measured_at") if (at := stamp(row.get(k))) and business_date_iso(at) == day), default=None)
        source["source_observed_at"] = observed = observed.isoformat() if observed else None
        source["observation_basis"] = "last_measurement_in_projection"
    clock = stamp(observed)
    supported = bool(source["response_complete"] and clock and business_date_iso(clock) == day)
    cutoff = stamp(diagnostics.get("cutoff_at")) if diagnostics.get("cutoff_at") else clock
    for row in rows:
        nm = str(row["nm_id"])
        facts = source["facts"][nm] = {}
        if not buyer:
            value = row.get("price_seller_discounted")
            valid = supported and positive(value)
            facts["price_seller_discounted"] = _fact(value if valid else None, observed,
                latest_valid=valid, origin="inferred_zero" if value == 0 else None, raw_value=value)
            continue
        references = ("profile_reference", "auth_run_reference")
        prior = "discount_nonwallet_price_rub" not in row
        authenticated = (supported and row.get("status", "observed") == "observed"
            and row.get("currency", "RUB") == "RUB" and row.get("authenticated_session_proof", True) is True
            and (not prior or "session_status" not in row or row["session_status"] == "authenticated_surface")
            and all(_version(row.get(k)) and diagnostics.get("current_" + k, None if prior else row[k]) == row[k]
                    for k in references))
        times = source["metric_times"][nm]
        observations = row.get("metric_observations")
        shared = row.get("price_observation_reference") == row.get("discount_observation_reference")
        conflict = shared and (
            stamp(row.get("price_measured_at")) != stamp(row.get("discount_measured_at"))
            or (not prior and row.get("buyer_nonwallet_price_rub") != row["discount_nonwallet_price_rub"]))
        for key, prefix in (("buyer_wallet_price_rub", "price"), ("effective_nonwallet_discount", "discount")):
            at = row.get(prefix + "_measured_at")
            ref = row.get(prefix + "_observation_reference")
            measured = stamp(at)
            # Production references end in :nm_id. Older opaque identifiers
            # must still agree on both time and price when reused.
            valid = bool(authenticated and key in times and _version(ref) and not conflict
                         and (":" not in ref or (ref.rsplit(":", 1)[0] and ref.rsplit(":", 1)[1] == nm))
                         and measured and cutoff and measured <= min(clock, cutoff))
            if prior or observations is not None:
                pair_keys = [key, "buyer_nonwallet_price_rub"] if prefix == "price" else [key]
                for member in pair_keys:
                    proof = observations.get(member) if isinstance(observations, dict) else None
                    valid &= (isinstance(proof, dict) and proof.get("observation_reference") == ref
                              and stamp(proof.get("measured_at")) == measured and proof.get("state") != "missing")
                    if prior and valid:
                        valid = _prior_buyer_window(proof, measured, diagnostics)
            if prefix == "discount":
                seller = row.get("discount_seller_measured_at")
                valid = bool(valid and stamp(seller) <= min(clock, cutoff))
                price = row.get("discount_nonwallet_price_rub")
                if prior:
                    valid = valid and prior_projection
                    if valid:
                        price = row["buyer_nonwallet_price_rub"]
                pair = dict(seller_at=seller, seller_value=row.get("discount_seller_discounted_price_rub"),
                            nonwallet_value=price)
            else:
                valid &= "measured_at" not in row or stamp(row["measured_at"]) == measured
                pair = dict(nonwallet_value=row.get("buyer_nonwallet_price_rub"))
            if not valid:
                times.pop(key, None)
            value = row.get(key)
            facts[key] = _fact(value if valid else None, at, raw_value=value,
                origin="inferred_zero" if not valid and value == 0 else None,
                latest_valid=valid, authenticated=authenticated, same_pair=valid, observation_reference=ref,
                profile_reference=row.get("profile_reference"), auth_run_reference=row.get("auth_run_reference"), **pair)
            if prefix == "discount" and isinstance(observations, dict) and isinstance(observations.get(key), dict):
                facts[key]["fresh_in_slot"] = (not prior or valid) and observations[key].get("fresh_in_slot") is True
    source["fresh"] = bool(supported and any(
        f["latest_valid"] for facts in source["facts"].values() for f in facts.values()))


def _ad_scope(catalog, day):
    """Only an explicit, dated decision can exempt a campaign member."""
    scopes = catalog.get("day_scopes")
    scope = scopes.get(day) if isinstance(scopes, dict) else None
    if (not isinstance(scope, dict) or scope.get("business_date") != day or catalog.get("error")
            or not _version(catalog.get("catalog_version")) or not _version(scope.get("scope_version"))
            or not _ids(scope.get("candidate_nm_ids")) or not isinstance(scope.get("assortment_state"), dict)):
        return None, set()
    excluded = {nm for nm in scope["candidate_nm_ids"] if scope["assortment_state"].get(str(nm)) == "excluded"}
    for key in ("working_nm_ids", "pending_nm_ids", "unknown_assortment_nm_ids", "unmapped_nm_ids",
                "applicable_nm_ids", "auto_required_nm_ids", "auto_reconciliation_nm_ids"):
        if not _ids(scope.get(key, [])):
            return None, set()
        excluded.difference_update(scope.get(key, []))
    return scope["scope_version"], excluded


def _batch_returned(batch, day):
    if not isinstance(batch, dict):
        return False
    requested = batch.get("expected_campaign_ids")
    received = batch.get("returned_campaign_ids")
    return bool(requested and _ids(requested) and _ids(received) and set(received) <= set(requested)
                and batch.get("source_date") == day and batch.get("status") == "returned"
                and batch.get("response_kind", "array") == "array" and _version(batch.get("digest"))
                and not any(batch.get(k) for k in ("duplicate_campaign_ids", "unexpected_campaign_ids",
                    "invalid_campaign_identity_count", "noncanonical_campaign_ids", "positive_sum_empty_days_campaign_ids",
                    "missing_metric_fields", "invalid_metric_fields"))
                and _same_ids_if_present(batch, "missing_campaign_ids", set(requested) - set(received)))


def _same_ids_if_present(record, key, ids):
    return key not in record or (_ids(record[key]) and set(record[key]) == ids)


def seller_selection(scope, day):
    """Only an explicit dated exclusion can excuse a missing seller price."""
    if (not isinstance(scope, dict) or scope.get("business_date") != day or not _version(scope.get("scope_version"))
            or not _ids(scope.get("candidate_nm_ids")) or not scope["candidate_nm_ids"]
            or scope.get("unknown_assortment_nm_ids") or scope.get("unmapped_nm_ids")):
        return None
    candidates = set(scope["candidate_nm_ids"])
    states = scope.get("assortment_state")
    if (not isinstance(states, dict) or set(states) != set(map(str, candidates))
            or any(s not in ("included", "excluded", "pending") for s in states.values())):
        return None
    working = {n for n in candidates if states[str(n)] == "included"}
    excluded = {n for n in candidates if states[str(n)] == "excluded"}
    required = scope.get("auto_required_nm_ids", [])
    if (not _ids(required) or not set(required) <= candidates - excluded
            or not _same_ids_if_present(scope, "working_nm_ids", working)
            or not _same_ids_if_present(scope, "pending_nm_ids", candidates - working - excluded)
            or not _same_ids_if_present(scope, "applicable_nm_ids", working | set(required))):
        return None
    return working | set(required), excluded


def buyer_selection(scope, day):
    """Return the discount cohort and permitted omissions for buyer prices.

    A missing activity decision is not an exemption. Use the catalog's
    all-day decision, never the complement of a list of positive observations.
    """
    selection = seller_selection(scope, day)
    if selection is None:
        return None
    _, excluded = selection
    decisions = scope.get("auto_obligation")
    ordered = scope.get("ordered_nm_ids")
    required = scope.get("auto_required_nm_ids")
    unresolved = scope.get("auto_reconciliation_nm_ids")
    candidates = set(scope["candidate_nm_ids"])
    # Coverage already requires every candidate without an explicit exemption.
    # Keep a pending card with unknown activity in the mean's denominator too.
    members = candidates - excluded
    if (not isinstance(decisions, dict) or set(decisions) != set(scope["assortment_state"])
            or not all(_ids(ids) for ids in (ordered, required, unresolved))
            or not (set(ordered) | set(unresolved)) <= candidates):
        return members, excluded
    inactive = {n for n in candidates - excluded - set(ordered) - set(required) - set(unresolved)
                if decisions[str(n)] == {"state": "not_required", "reason": "confirmed_zero_stock_and_orders"}}
    return members - inactive, excluded | inactive


def _price_counts_match(status, requested, received):
    missing = getattr(status, "missing_nm_ids", None)
    return (type(getattr(status, "requested_count", None)) is int
            and status.requested_count == len(requested) and type(getattr(status, "covered_count", None)) is int
            and status.covered_count == len(received) and _ids(missing)
            and set(missing) == set(requested) - set(received))


def _positive_orders(receipt, day, now):
    """A later read may disprove inactivity, but only for the report's own day."""
    clock = stamp(receipt.get("source_observed_at"))
    if (receipt.get("source_key") != FUNNEL or receipt.get("column_date") != day
            or receipt.get("source_as_of_date") != day or not clock or clock > now
            or business_date_iso(clock) < day):
        return set()
    if not receipt.get("response_complete"):
        # The aggregate sku_values no longer carry the dates of individual rows.
        dated = receipt.get("dated_positive_order_nm_ids")
        return set(dated) if _ids(dated) else set()
    values, received = receipt.get("sku_values"), receipt.get("received_nm_ids")
    if not isinstance(values, dict) or not _ids(received):
        return set()
    return {n for k in ("orderCount", "orderSum") if isinstance(values.get(k), dict)
            for n in received if positive(values[k].get(str(n)))}


def buyer_status_matches(status, receipt):
    """Compare the retained transport verdict independently of SKU applicability."""
    return (status.kind == receipt.get("transport_kind")
            and _price_counts_match(status, receipt["requested_nm_ids"], receipt["received_nm_ids"])
            and set(status.missing_nm_ids) == set(receipt["missing_nm_ids"]))


def _seller_batch(status, data, evidence, requested, received, later):
    # The prices adapter sends one POST for the entire list. A successful
    # answer can omit a card. The applicable subset is checked only at Ready.
    if (not _ids(requested) or not received or not set(received) <= set(requested)
            or data.get("kind", status.kind) != "success" or type(data.get("count", len(received))) is not int
            or not _ids(evidence.get("requested_nm_ids")) or set(evidence["requested_nm_ids"]) != set(requested)
            or type(evidence.get("batch_count")) is not int or evidence["batch_count"] != 1
            or not stamp(evidence.get("source_observed_at")) or evidence.get("zero_fill_applied")):
        return False
    # The live status may count a narrower closure list than the API request.
    diagnostics = getattr(status, "diagnostics", None) or {}
    if not isinstance(diagnostics, dict) or not _same_ids_if_present(diagnostics, "requested_nm_ids", set(requested)):
        return False
    if "sku_scope_split" in diagnostics:
        split = diagnostics["sku_scope_split"]
        if (not isinstance(split, dict) or not _ids(split.get("validation_nm_ids"))
                or not _ids(split.get("closure_nm_ids")) or not set(split["closure_nm_ids"]) <= set(requested) | later):
            return False
        # A retained yesterday snapshot counts the closure twice, while the
        # original request still travels in the saved observation.
        if (set(split["validation_nm_ids"]) != set(requested)
                and not (getattr(status, "temporal_policy", "") == "accepted_current_rollover"
                         and getattr(status, "temporal_slot", "") == "yesterday_closed"
                         and set(split["validation_nm_ids"]) == set(split["closure_nm_ids"]))):
            return False
        requested = split["closure_nm_ids"]
        received = set(received) & set(requested)
    elif not any(hasattr(status, k) for k in ("requested_count", "covered_count", "missing_nm_ids")):
        return set(requested) == set(received)
    return _price_counts_match(status, requested, received)


def _buyer_projection_counts(evidence, rows, expected):
    # The daily reader emits one independent count for each metric, possibly
    # from different runs. A missing metric cannot be hidden by a good SKU count.
    coverage = evidence.get("metric_coverage")
    if coverage is None:
        return "metric_coverage" not in evidence
    if not isinstance(coverage, dict):
        return False
    for key in ("buyer_wallet_price_rub", "buyer_nonwallet_price_rub", "effective_nonwallet_discount"):
        item = coverage.get(key)
        if (not isinstance(item, dict) or type(item.get("requested_count")) is not int
                or item["requested_count"] != len(expected) or type(item.get("covered_count")) is not int
                or item["covered_count"] != sum(row.get(key) is not None for row in rows)
                or type(item.get("fresh_count", 0)) is not int
                or not 0 <= item.get("fresh_count", 0) <= item["covered_count"]):
            return False
    return True


def _qualify_price(source, catalog, day, *, positive_nm_ids=()):
    scopes = catalog.get("day_scopes") if isinstance(catalog, dict) else None
    scope = scopes.get(day) if isinstance(scopes, dict) else None
    buyer = source["source_key"] == BUYER
    selected = buyer_selection(scope, day) if buyer else seller_selection(scope, day)
    if buyer:
        source.pop("buyer_applicable_nm_ids", None)
        source.pop("late_positive_nm_ids", None)
    if not source.get("valid_response") or not source.get("fresh"):
        return
    if not selected or not _version(catalog.get("catalog_version")) or catalog.get("error"):
        if scope or source.get("missing_nm_ids") or source.get("transport_kind") == "incomplete":
            source["response_complete"] = False
        return
    applicable, excluded = selected
    requested, received = set(source["requested_nm_ids"]), set(source["received_nm_ids"])
    candidates = set(scope["candidate_nm_ids"])
    source.update(catalog_version=catalog["catalog_version"], scope_version=scope["scope_version"])
    if buyer:
        source["buyer_applicable_nm_ids"] = sorted(applicable)
        # A positive order or physical observation at the final pin
        # contradicts a previously supplied all-day inactivity decision.
        ordered = scope.get("ordered_nm_ids")
        known_active = set(scope.get("auto_required_nm_ids", [])) | (set(ordered) if _ids(ordered) else set())
        conflicting = {n for n in candidates.intersection(positive_nm_ids)
                       if scope["assortment_state"][str(n)] != "excluded"
                       and (n not in applicable or scope["assortment_state"][str(n)] == "pending" and n not in known_active)}
        if conflicting:
            source["late_positive_nm_ids"] = sorted(conflicting)
            source["buyer_applicable_nm_ids"] = sorted(applicable | conflicting)
            source["response_complete"] = False
            return
    elif requested != candidates:
        source["response_complete"] = False
        return
    # Never add exempt cards to received_nm_ids or replace a lost price by zero.
    source["response_complete"] = (candidates - excluded <= received <= requested <= candidates
                                   and set(source["missing_nm_ids"]) == requested - received
                                   and (source["transport_kind"] == "success" or source.get("partial_verified") is True))


def campaign_coverage(data, day, *, roster=None, catalog=None, activity=None):
    """Validate the response before considering any independent omission proof."""
    expected = data.get("expected_campaign_ids")
    batches = data.get("batches")
    returned = data.get("returned_campaign_ids")
    observed = data.get("observed_campaign_ids", None if data.get("partial_observation_contract") else returned)
    if (not expected or not _ids(expected) or not _ids(returned) or not _ids(observed)
            or data.get("source_date") != day or not isinstance(batches, list)
            or type(data.get("batch_count")) is not int or data["batch_count"] != len(batches)
            or set(returned) - set(expected) or set(observed) - set(returned)
            or not all(_batch_returned(b, day) for b in batches)
            or Counter(i for b in batches for i in b["expected_campaign_ids"]) != Counter(expected)
            or Counter(i for b in batches for i in b["returned_campaign_ids"]) != Counter(returned)
            or not _same_ids_if_present(data, "attempted_campaign_ids", set(expected))
            or not _same_ids_if_present(data, "missing_campaign_ids", set(expected) - set(returned))
            or not _same_ids_if_present(data, "missing_from_received_batches_campaign_ids", set(expected) - set(returned))
            or not _same_ids_if_present(data, "no_statistics_campaign_ids", set(returned) - set(observed))
            or not _same_ids_if_present(data, "unresolved_campaign_ids", set(expected) - set(observed))
            or data.get("unclassified_platform_campaign_ids") or data.get("response_error_campaign_ids")
            or data.get("not_attempted_campaign_ids") or data.get("duplicate_campaign_ids")):
        return False, []
    omitted = sorted(set(expected) - set(observed))
    binding = data.get("dated_roster")
    if binding is not None:
        if (not isinstance(binding, dict) or binding.get("state") != "caller_qualified_dated_roster"
                or binding.get("snapshot_date") != day or not _hash(binding.get("evidence_digest"))
                or not _version(binding.get("account_ref")) or not _version(binding.get("evidence_ref"))
                or not _ids(binding.get("campaign_ids")) or set(binding["campaign_ids"]) != set(expected)):
            return False, omitted
        if not omitted and not roster and not data.get("partial_observation_contract"):
            return True, []
    if (not isinstance(roster, dict) or roster.get("date") != day or not _version(roster.get("version"))
            or roster.get("complete") is not True):
        return False, omitted
    members = roster.get("members")
    if (not isinstance(members, dict) or set(members) != {str(i) for i in expected}
            or any(not ids or not _ids(ids) for ids in members.values())):
        return False, omitted
    if binding and any(k in roster and roster[k] != binding[k] for k in ("account_ref", "evidence_digest")):
        return False, omitted
    if ("campaign_roster_version" in data and data["campaign_roster_version"] != roster["version"]
            or isinstance(catalog, dict) and any("catalog_version" in record
                and record["catalog_version"] != catalog.get("catalog_version") for record in (roster, data))):
        return False, omitted
    if not omitted:
        return True, []
    if not isinstance(catalog, dict) or not isinstance(activity, dict):
        return False, omitted
    scope_version, excluded = _ad_scope(catalog, day)
    # The roster, activity ledger and catalog have separate revisions. A
    # cross-reference, when present, must identify the exact version it names.
    versions = {"scope_version": scope_version, "catalog_version": catalog.get("catalog_version"),
                "campaign_roster_version": roster["version"]}
    for campaign in omitted:
        ids = members[str(campaign)]
        fact = activity.get(str(campaign))
        if (not set(ids) <= excluded or not isinstance(fact, dict) or fact.get("date") != day
                or not _version(fact.get("version")) or fact.get("active") is not False
                or fact.get("charges") != 0 or isinstance(fact.get("charges"), bool)
                or fact.get("has_charges") is True
                or any(key in record and record[key] != value for record in (data, roster, fact)
                       for key, value in versions.items())):
            return False, omitted
    return True, omitted


def _ad_response(data, diagnostics, kind, day, requested, received):
    """A campaign exemption cannot repair missing SKU rows or a changed request."""
    items = data.get("items")
    batches = diagnostics.get("batches")
    roster_hash = diagnostics.get("campaign_list_digest")
    catalog = diagnostics.get("catalog_observation")
    if (not _returned(diagnostics, "ads_compact", day) or not _hash(roster_hash)
            or not isinstance(batches, list) or not batches
            or any(not isinstance(b, dict) or not _hash(b.get("digest")) for b in batches)
            or source_digest({"campaign_list": roster_hash, "batches": [b["digest"] for b in batches]})
                != diagnostics["source_digest"]
            or (catalog is not None and (not isinstance(catalog, dict) or catalog.get("digest") != roster_hash
                                         or catalog.get("target_date") != day))):
        return False
    if (kind not in ("success", "incomplete") or data.get("snapshot_date") != day
            or not isinstance(items, list) or not items or len(received) != len(items)
            or any(type(row.get(k)) not in (int, float) or not isfinite(row[k]) or row[k] < 0
                   or (k not in ("ads_sum", "ads_sum_price") and int(row[k]) != row[k])
                   for row in items for k in AD_VALUES)
            or type(data.get("count")) is not int or data["count"] != len(items)
            or not set(received) <= set(requested)):
        return False
    if kind == "incomplete" or data.get("kind") == "incomplete" or diagnostics.get("partial_observation_contract"):
        missing = set(requested) - set(received)
        return (diagnostics.get("partial_observation_contract") == "ads_partial_observed_v1"
                and bool(diagnostics.get("observed_campaign_ids")) and diagnostics.get("zero_fill_applied") is False
                and type(data.get("covered_count")) is int and data["covered_count"] == len(received)
                and type(data.get("requested_count")) is int and data["requested_count"] == len(requested)
                and all(_ids(d.get("missing_nm_ids")) and set(d["missing_nm_ids"]) == missing
                        for d in (data, diagnostics)))
    return True


def _morning_observation(key, day, clock, attempt):
    cutoff = morning(day)
    if not clock or clock < cutoff:
        return False
    if key != "ads_compact":
        return True
    batches = attempt.get("batches") if isinstance(attempt, dict) else None
    # The response timestamp is the end of collection. It cannot certify an
    # earlier batch, including when the request straddles the morning boundary.
    return bool(isinstance(batches, list) and batches and all(
        isinstance(batch, dict) and (at := stamp(batch.get("source_observed_at"))) is not None
        and cutoff <= at <= clock for batch in batches))


def bid_current(receipt, changed_at):
    """Call again with the latest known bid/campaign change before confirming delivery."""
    observed = stamp(receipt.get("source_observed_at"))
    return bool(receipt.get("response_complete") and receipt.get("fresh") and observed and
                (changed_at is None or (stamp(changed_at) and observed > stamp(changed_at))))


def _observed_zero_rows(key, rows, requested, data, status):
    """Record only explicit zero rows from the complete issued request, before dropping fields."""
    diagnostics = data.get("diagnostics") or {}
    if (data.get("kind") != "success" or data.get("zero_fill_applied") or diagnostics.get("zero_fill_applied")
            or diagnostics.get("zero_fill_nm_ids") or diagnostics.get("unobserved_nm_ids")
            or not _same_ids_if_present(diagnostics, "requested_nm_ids", set(requested))
            or getattr(status, "missing_nm_ids", [])):
        return []
    split = (getattr(status, "diagnostics", None) or {}).get("sku_scope_split")
    closure = split.get("closure_nm_ids") if isinstance(split, dict) else requested
    if (not _ids(closure) or not set(closure) <= set(requested)
            or split and (not isinstance(split, dict) or not _ids(split.get("validation_nm_ids"))
                          or set(split["validation_nm_ids"]) != set(requested))
            or any(getattr(status, k, len(closure)) != len(closure) for k in ("requested_count", "covered_count"))):
        return []

    def zero(value):
        return type(value) in (int, float) and value == 0

    if key == FUNNEL:
        if type(diagnostics.get("batch_count")) is not int or diagnostics["batch_count"] <= 0:
            return []
        reported, nonzero = {}, set()
        for row in rows:
            nm = row["nm_id"]
            reported.setdefault(nm, set()).add(row["metric"])
            if not zero(row.get("value")):
                nonzero.add(nm)
        return sorted(n for n, fields in reported.items() if n not in nonzero and {"orderCount", "orderSum"} <= fields)
    fields = (("view_count", "open_card_count", "ctr") if key == IMPRESSIONS else
              ("views_current", "ctr_current", "orders_current", "position_avg"))
    return sorted(r["nm_id"] for r in rows if all(zero(r.get(k)) for k in fields))


def zero_row_digest(receipt):
    return digest(canonical([receipt.get(k) for k in ("source_key", "column_date", "source_observed_at",
        "requested_nm_ids", "received_nm_ids", "sku_values", "observed_zero_nm_ids", "version")]))


def source_receipt(key, day, requested, status, payload, *, current=False, catalog=None):
    """Bind the actual response, never the read clock of a cached copy."""
    from packages.application.sheet_vitrina_v1_live_plan import _plain_jsonable

    data = _plain_jsonable(payload) or {}
    evidence = data.get("diagnostics") or {}
    raw = data.get("items") or []
    rows = [r for r in raw if isinstance(r, dict) and type(r.get("nm_id")) is int and r["nm_id"] > 0]
    ids = [r["nm_id"] for r in rows if type(r.get("nm_id")) is int]
    expected = sorted(set(requested))
    received = sorted(set(ids))
    actual = data.get("snapshot_date") or data.get("date") or data.get("date_from")
    observed = data.get("source_fetched_at") or data.get("observed_at") or evidence.get("source_observed_at")
    if key == "promo_by_price" and evidence.get("context", {}).get("collector_run_dir"):
        observed = observed or evidence.get("finished_at")
    clock = stamp(observed)
    complete = bool(data and len(rows) == len(raw) and status.kind == "success" and actual == day == data.get("date_to", day)
                    and data.get("count", len(rows)) == len(rows) and len(ids) == len(rows))
    details = {}
    if key == FUNNEL:
        reports = {}
        for row in rows:
            if not isinstance(row.get("metric"), str):
                complete = False
                continue
            reports.setdefault(row["metric"], {})[str(row["nm_id"])] = row.get("value")
        details["sku_values"] = {key: reports.get(key, {}) for key in
                                 ("orderCount", "orderSum", "openCount", "cartCount", "addToWishlistCount")}
        details["sku_values"]["open_card_count"] = reports.get("openCount", {})
        quantities = reports.get("orderCount", {})
        amounts = reports.get("orderSum", {})
        details["unpaired_order_ids"] = sorted(map(int, quantities.keys() ^ amounts.keys()))
        complete &= bool(quantities) and not details["unpaired_order_ids"] and all(
            type(v) in (int, float) and isfinite(v) and v >= 0 and int(v) == v for v in quantities.values())
        complete &= all(type(v) in (int, float) and isfinite(v) and v >= 0 for v in amounts.values())
        complete &= (all(r.get("date") == day for r in rows)
                     and len({(r["nm_id"], r.get("metric")) for r in rows}) == len(rows))
    else:
        complete &= len(received) == len(ids)
    if key in (FUNNEL, "sf_period"):
        complete &= (sorted(evidence.get("requested_nm_ids", [])) == expected
                     and (evidence.get("batch_count") or 0) > 0 and set(received) <= set(expected))
    if (key == FUNNEL and not complete and actual == day == data.get("date_to", day)
            and status.kind in ("success", "incomplete")):
        details["dated_positive_order_nm_ids"] = sorted({r["nm_id"] for r in rows
            if r.get("date") == day and r["nm_id"] in expected and r.get("metric") in ("orderCount", "orderSum")
            and positive(r.get("value"))})
    if key == PRICE:
        later = set()
        if (not current and catalog and catalog.version and not catalog.error and day in catalog.settings_by_date
                and getattr(status, "temporal_slot", "") == "yesterday_closed"
                and getattr(status, "temporal_policy", "") == "accepted_current_rollover"):
            # Today's closure may include later creations. Match the original
            # API request to D's independent roster, never to returned rows.
            dated = catalog.day_scope(day)
            later = set(catalog.later_creations(day))
            saved = evidence.get("requested_nm_ids")
            if _ids(saved):
                expected = sorted(saved)
            complete &= bool(seller_selection(dated, day) and expected == dated["candidate_nm_ids"]
                             and set(requested) - set(expected) <= later)
        complete &= _ids(list(requested)) and _seller_batch(status, data, evidence, expected, received, later)
    clock_conflict = False
    if key in (PRICE, BUYER, "ads_compact", "fin_report_daily"):
        # Prefer the producer's actual observation over any delivery/copy
        # timestamp. Inconsistent declarations do not prove freshness.
        if evidence.get("source_observed_at"):
            observed = evidence["source_observed_at"]
            clock = stamp(observed)
        clock_conflict = any(stamp(data[name]) != clock for name in ("source_fetched_at", "observed_at")
                             if data.get(name))
        complete &= not clock_conflict
    if key in (FUNNEL, IMPRESSIONS, SEARCH, "ads_compact"):
        fresh = _morning_observation(key, day, clock, evidence)
    else:
        fresh = bool(clock and business_date_iso(clock) == day)
    proof = None
    if key == PRICE:
        details.update(transport_kind=status.kind, valid_response=complete)
    elif key == BUYER:
        details["metric_times"] = {str(row["nm_id"]): buyer_times(row, day) for row in rows}
        fresh = bool(rows and all(details["metric_times"].values()))
        complete = (not clock_conflict and actual == day and len(received) == len(rows) == len(raw) > 0
                    and _ids(list(requested)) and data.get("kind", status.kind) == status.kind
                    and (status.kind == "incomplete" or (status.kind == "success" and expected == received))
                    and set(received) <= set(expected) and data.get("requested_count", len(expected)) == len(expected)
                    and data.get("covered_count", len(rows)) == len(rows)
                    and _same_ids_if_present(data, "missing_nm_ids", set(expected) - set(received))
                    and _same_ids_if_present(evidence, "requested_nm_ids", set(expected))
                    and _buyer_projection_counts(evidence, rows, expected)
                    and evidence.get("projection_policy") == "authenticated_daily_independent_v2")
        details.update(transport_kind=status.kind, valid_response=complete)
        if status.kind == "incomplete":
            details["partial_verified"] = bool(complete and data.get("kind") == "incomplete"
                and type(data.get("requested_count")) is int and type(data.get("covered_count")) is int
                and "missing_nm_ids" in data and evidence.get("eligible_scope_source") != "unknown_historical_roster"
                and buyer_status_matches(status, dict(requested_nm_ids=expected, received_nm_ids=received,
                    missing_nm_ids=data["missing_nm_ids"], transport_kind=status.kind)))
    elif key == "fin_report_daily":
        try:
            proof = validate_finance_daily_projection(payload, expected_date=day, expected_nm_ids=expected)
        except (ValueError, KeyError, TypeError):
            complete = False
        else:
            details.update(day_reconciliation=evidence.get("day_reconciliation"),
                           source_digest=proof["source_digest"], pagination=proof["pagination"],
                           no_activity_nm_ids=proof["no_activity_nm_ids"],
                           activity_row_counts=proof["activity_row_counts"],
                           non_target_row_count=evidence.get("non_target_row_count"))
        fresh = bool(clock and clock.date().isoformat() >= day)
    elif key == "ads_compact":
        # Transport diagnostics cannot grant an assortment exception. Only
        # bind_material_inputs has the dated SKU scope and independent charges.
        complete, omitted = campaign_coverage(evidence, day)
        attempt_keys = ("source_date", "expected_campaign_ids", "returned_campaign_ids", "observed_campaign_ids",
                        "source_digest", "campaign_list_digest", "catalog_observation", "attempt_status", "error_code",
                        "source_observed_at", "completeness_state", "anomaly_codes",
                        "batches", "batch_count", "dated_roster", "partial_observation_contract",
                        "unclassified_platform_campaign_ids", "response_error_campaign_ids", "not_attempted_campaign_ids",
                        "duplicate_campaign_ids", "catalog_version", "scope_version", "campaign_roster_version",
                        "attempted_campaign_ids", "missing_campaign_ids", "missing_from_received_batches_campaign_ids",
                        "no_statistics_campaign_ids", "unresolved_campaign_ids")
        details["attempt"] = {k: evidence[k] for k in attempt_keys if k in evidence}
        details["valid_response"] = not clock_conflict and _ad_response(data, evidence, status.kind, day, expected, received)
        complete &= details["valid_response"]
        details.update(source_digest=evidence.get("source_digest"),
                       expected_campaign_ids=evidence.get("expected_campaign_ids"),
                       returned_campaign_ids=evidence.get("returned_campaign_ids"),
                       omitted_campaign_ids=omitted, zero_fill_nm_ids=evidence.get("unobserved_nm_ids", []))
    elif key == "ads_bids":
        active = evidence.get("active_search_nm_ids")
        fresh = bool(fresh and clock.hour < 23)
        complete &= (evidence.get("campaign_roster_complete") is True and active is not None
                     and set(active) == {r["nm_id"] for r in rows if positive(r.get("ads_bid_search"))}
                     and set(received) <= set(expected)
                     and sorted(evidence.get("requested_nm_ids", [])) == expected)
        details.update(active_search_nm_ids=active, search_pairs=evidence.get("search_pairs"))
    elif key == "promo_by_price" and payload is not None:
        from packages.application.promo_observations import index_report
        complete &= bool(index_report(payload))
    elif key == "stocks":
        # Stock-history CSV is not the evening physical observation.
        fresh = False
    elif key == "card_rating":
        details.update(seller_rating=data.get("seller_rating"), seller_rating_reason=data.get("seller_rating_reason"))
    fields = {
        IMPRESSIONS: ("view_count", "open_card_count"), SEARCH: ("views_current", "ctr_current", "orders_current", "position_avg"),
        PRICE: ("price_seller_discounted",), "sf_period": ("feedback_rating",),
        "ads_bids": ("ads_bid_search",), BUYER: ("buyer_wallet_price_rub", "effective_nonwallet_discount"),
        "ads_compact": AD_VALUES,
        "promo_by_price": ("promo_participation", "promo_count_by_price", "promo_entry_price_best"),
    }
    if key in fields:
        details["sku_values"] = {
            "card_rating" if field == "feedback_rating" else field: {
                str(r["nm_id"]): r[field] / 100 if field == "ctr_current" and r.get(field) is not None else r.get(field)
                for r in rows} for field in fields[key]}
    result = dict(source_key=key, column_date=day, source_as_of_date=actual,
                  source_observed_at=observed, requested_nm_ids=expected, received_nm_ids=received,
                  missing_nm_ids=sorted(set(expected) - set(received)), response_complete=bool(complete),
                  fresh=fresh, **details)
    if key in (FUNNEL, IMPRESSIONS):
        result["preview"] = bool(current and clock and business_date_iso(clock) == day)
    result["version"] = digest(canonical([result, data])) if data else None
    if (key in (FUNNEL, IMPRESSIONS, SEARCH) and complete and fresh and expected == received
            and _ids(list(requested)) and not result.get("preview")):
        zeros = _observed_zero_rows(key, rows, expected, data, status)
        if zeros:
            result["observed_zero_nm_ids"] = zeros
            result["zero_row_digest"] = zero_row_digest(result)
    if key in ("fin_report_daily", "ads_compact", PRICE, BUYER):
        result["observation_version"] = result["version"]
        if key == "fin_report_daily":
            _finance_receipt(result, data, proof)
        elif key == "ads_compact":
            result.update(kind=status.kind, transport_kind=status.kind, facts={},
                          transport_complete=bool(complete), zero_fill_applied=evidence.get("zero_fill_applied"))
            _ad_values(result)
        else:
            _price_receipt(result, rows, evidence)
            # A later failed slot does not invalidate an earlier measurement.
            # Require the daily reader's counters and current identity, as
            # well as the independent per-metric checks in _price_receipt.
            if (key == BUYER and result.get("partial_verified")
                    and evidence.get("latest_run_status") in ("busy", "error", "auth_unavailable")):
                result["partial_verified"] = bool(evidence.get("metric_coverage")
                    and _version(evidence.get("current_auth_run_reference"))
                    and _version(evidence.get("current_profile_reference"))
                    and all(result["metric_times"].values()))
            # A valid measurement can survive a partial projection for a
            # different SKU, but the missing row still blocks full coverage.
            result["response_complete"] &= not result["missing_nm_ids"] and status.kind == "success"
        _seal(result)
    return result


def split_rating(lookup):
    # A persisted v1 item-rating-only record has neither the new page proof
    # nor a funnel source. Retain its historical formula when reading that record.
    receipts = getattr(lookup, "day_sources", None)
    return receipts is not None and ("sf_period" in receipts or
        receipts.get("card_rating", {}).get("seller_rating_reason") not in (None, "legacy"))


def funnel_pairs(lookup):
    """Keep API opens even when impressions cannot be compared."""
    receipts = lookup.day_sources
    api, bot = receipts.get(FUNNEL, {}), receipts.get(IMPRESSIONS, {})
    return {str(nm): funnel_pair(lookup, nm) for nm in
            set(api.get("requested_nm_ids", [])) | set(bot.get("requested_nm_ids", []))}


def funnel_pair(lookup, nm):
    receipts = lookup.day_sources
    api, bot = receipts.get(FUNNEL, {}), receipts.get(IMPRESSIONS, {})
    opens = lookup.history_lookup.get(nm, {}).get("openCount")
    row = lookup.seller_funnel_lookup.get(nm)
    views = getattr(row, "view_count", None)
    check = getattr(row, "open_card_count", None)
    return _compare_pair(api, bot, nm, opens, check, views)


def _compare_pair(api, bot, nm, opens, check, views):
    covered = all(r.get("response_complete") and nm in r.get("received_nm_ids", ()) for r in (api, bot))
    comparable = covered and all(r.get("fresh") for r in (api, bot))
    preview = covered and all(r.get("preview") for r in (api, bot))
    same = (opens == check and all(type(x) in (float, int) and isfinite(x) and x >= 0 for x in (opens, views)))
    valid = comparable and same
    reason = ("missing_input" if None in (opens, check, views) else
              "unverified_report" if not comparable else "incompatible_opens" if not valid else
              "opens_without_impressions" if opens and not views else "")
    return dict(comparable=valid, display=valid or (preview and same),
                reason=reason, api_opens=opens, bot_opens=check, views=views)


def _total_pair(selected):
    present = [p for p in selected if p.get("api_opens") is not None or p.get("views") is not None]
    return {k: bool(present) and all(p.get(k) for p in present) for k in ("comparable", "display")}


def funnel_roster(dated, day, *, members=None, active=()):
    """Check a published selection. Never expand it using a later observation."""
    if (not isinstance(dated, dict) or dated.get("business_date") != day or not dated.get("scope_version")
            or dated.get("unknown_assortment_nm_ids") or dated.get("unmapped_nm_ids")):
        return None
    for key in ("applicable_nm_ids", "working_nm_ids", "auto_required_nm_ids", "ordered_nm_ids", "candidate_nm_ids"):
        values = dated.get(key, [])
        if not _ids(list(values) if isinstance(values, tuple) else values):
            return None
    roster = set(dated.get("applicable_nm_ids", []))
    required = set(dated.get("auto_required_nm_ids", []))
    conflicts = required - roster
    if "working_nm_ids" in dated:
        working = set(dated["working_nm_ids"])
        conflicts.update(working - roster)
        if "auto_required_nm_ids" in dated:
            conflicts.update(roster - (working | required))
    # A new order or stock fact may invalidate a pending card's omission.
    # Orders on explicitly excluded cards still belong to the order report.
    states = dated.get("assortment_state", {})
    if not isinstance(states, dict):
        return None
    if "candidate_nm_ids" in dated:
        candidates = set(dated["candidate_nm_ids"])
        conflicts.update(roster - candidates)
        conflicts.update(n for n in candidates - roster if states.get(str(n)) == "included")
    conflicts.update(n for n in roster if states.get(str(n)) == "excluded")
    positive_ids = set(active) | set(dated.get("ordered_nm_ids", []))
    conflicts.update(n for n in positive_ids - roster if states.get(str(n)) in ("included", "pending"))
    if members is not None:
        conflicts.intersection_update(members)
    return None if conflicts else roster


def matches_funnel_scope(cell, day, key, labels):
    """A missing legacy declaration is allowed. A contradictory one is not."""
    if "metric_scope_evidence" not in cell:
        return True
    declaration = cell["metric_scope_evidence"]
    if not isinstance(declaration, dict):
        return False
    members = declaration.get("applicable_scope")
    return (declaration.get("operand_date") == day and declaration.get("sku_metric_keys") == [key]
            and isinstance(members, list) and len(members) == len(labels)
            and all(isinstance(m, str) for m in members) and set(members) == labels)


def _merged_total_pair(metadata, day, pairs):
    # A partial refresh retains the published sums. Use the same selection
    # as source_cells, even when the response also contains excluded cards.
    catalog = metadata.get("sku_catalog_scopes") or {}
    if catalog.get("mode") != "unified" and catalog.get("working_metrics_by_date", {}).get(day) is not True:
        return _total_pair(pairs.values())
    dated = catalog.get("day_scopes", {}).get(day) or {}
    api = metadata["day_sources_v1"][day].get(FUNNEL, {})
    clock = stamp(api.get("source_observed_at"))
    roster = funnel_roster(dated, day, active=_positive_orders(api, day, clock) if clock else ())
    if not roster:
        return _total_pair([])
    labels = {f"SKU:{n}" for n in roster}
    cells = metadata.get("server_cell_presentation", {})
    for key in ("open_card_count", "view_count"):
        if not matches_funnel_scope(cells.get("TOTAL|total_" + key, {}).get(day, {}), day, key, labels):
            return _total_pair([])
    return _total_pair(pairs.get(str(n), {}) for n in roster)


def recheck_merged_funnel(metadata, day, rows, columns, *, current):
    """Only the two accepted versions may participate in a partial refresh."""
    receipts = metadata["day_sources_v1"][day]
    api, bot = receipts.get(FUNNEL, {}), receipts.get(IMPRESSIONS, {})
    presentation = metadata.setdefault("server_cell_presentation", {})
    by_key = {row[1]: row for row in rows}
    pairs = {}
    for nm in sorted(set(api.get("requested_nm_ids", [])) | set(bot.get("requested_nm_ids", []))):
        prefix = f"SKU:{nm}|"
        def value(receipt, key):
            return receipt.get("sku_values", {}).get(key, {}).get(str(nm))
        opens, views = value(api, "open_card_count"), value(bot, "view_count")
        pair = _compare_pair(api, bot, nm, opens, value(bot, "open_card_count"), views)
        for key, expected in (("open_card_count", opens), ("view_count", views)):
            row = by_key.get(prefix + key)
            if row is None or any((None if row[i] == "" else row[i]) != expected for i in columns):
                pair.update(comparable=False, display=False, reason="published_operand_mismatch")
        if not current:
            pair["display"] = pair["comparable"]
        pairs[str(nm)] = pair
        row = by_key.get(prefix + "ctr")
        if row is not None:
            for i in columns:
                row[i] = opens / views if pair["display"] and views else ""
    if bot:
        bot["pairs"] = pairs
    for key in by_key:
        if key.endswith("|open_card_count") or key == "TOTAL|total_open_card_count":
            proof = _merged_total_pair(metadata, day, pairs) if key.startswith("TOTAL|") else pairs.get(
                key.split("|")[0][4:], {"comparable": False, "display": False})
            presentation.setdefault(key, {}).setdefault(day, {}).update(
                source=FUNNEL, source_as_of_date=day, funnel_pair=proof)



def source_cells(rows, slots, evaluator):
    """The presentation travels with its column through normal Ready and window reads."""
    result = {}
    for slot in slots:
        lookup = evaluator._slot_lookups(slot.slot_key)
        if lookup.day_sources is None:
            continue
        pairs = funnel_pairs(lookup)
        for _, row_id, *_ in rows:
            scope, key = row_id.split("|", 1)
            if key != "open_card_count" and key != "total_open_card_count":
                continue
            if scope == "TOTAL":
                members = evaluator.config_for_metric(key, slot.slot_key)
                selected = [pairs.get(str(i.nm_id), {}) for i in members or ()]
                proof = _total_pair(selected)
            elif scope.startswith("SKU:"):
                proof = pairs.get(scope[4:], {"comparable": False})
            else:
                continue
            result.setdefault(row_id, {})[slot.column_date] = {
                "source": FUNNEL, "source_as_of_date": slot.column_date, "funnel_pair": proof}
    return result


def capital_receipt(day, requested, lookup):
    from packages.application.sheet_vitrina_v1_own_product_capital import (
        OWN_PRODUCT_CAPITAL_SOURCE_KEY, OWN_PRODUCT_CAPITAL_STAGES, own_stage_metric_key)
    missing = {}
    for nm in requested:
        row = lookup.get(nm, {})
        for stage in OWN_PRODUCT_CAPITAL_STAGES:
            qty, capital, unit = (row.get(own_stage_metric_key(stage, k)) for k in ("qty", "capital_rub", "unit_cost_rub"))
            if not covered_cost(qty, capital, unit):
                missing.setdefault(str(nm), []).append(stage)
    return dict(source_key=OWN_PRODUCT_CAPITAL_SOURCE_KEY, column_date=day, source_as_of_date=day,
                source_observed_at=None, requested_nm_ids=sorted(requested), received_nm_ids=sorted(lookup),
                missing_nm_ids=sorted(set(requested) - lookup.keys()), incomplete_stages=missing,
                response_complete=bool(lookup) and not missing, fresh=None,
                version=digest(canonical(lookup)) if lookup else None)


def covered_cost(quantity, capital, unit):
    from packages.application.vitrina_economics import number
    qty, value, cost = map(number, (quantity, capital, unit))
    if qty is None or qty < 0 or int(qty) != qty:
        return False
    if not qty:
        return value == 0
    return (value is not None and value > 0 and cost is not None and cost > 0
            and isclose(cost, value / qty, abs_tol=0.000001))


def receipts(slots, sources):
    result = {}
    for slot in slots:
        lookup = sources.slot_lookups[slot.slot_key]
        if lookup.day_sources is None:
            continue
        report = lookup.day_sources
        from packages.application import vitrina_daily_sales as sales
        fact = getattr(lookup, "daily_sales", None) or {}
        if fact:
            ids = sorted(lookup.daily_sales_roster)
            accepted = fact.get("status") == "accepted"
            report[sales.CONTRACT] = dict(source_key=sales.CONTRACT, column_date=slot.column_date,
                source_as_of_date=slot.column_date if accepted else None, source_observed_at=None,
                requested_nm_ids=ids, received_nm_ids=None, response_complete=accepted and not fact.get("unknown"),
                fresh=accepted, version=fact.get("version"), batch=fact.get("batch"), reason=fact.get("status"))
        if IMPRESSIONS in report:
            report[IMPRESSIONS]["pairs"] = funnel_pairs(lookup)
        if SEARCH in report:
            report[SEARCH]["position_conflicts"] = sorted(
                nm for nm, row in lookup.web_lookup.items()
                if getattr(row, "position_avg", None) == 0 and
                (getattr(row, "views_current", 0) or getattr(row, "orders_current", 0)
                 or lookup.history_lookup.get(nm, {}).get("orderCount")))
        result[slot.column_date] = report
    return result


def metric_fact(metadata, day, row_id, value, *, source_key, expected_nm_ids, presentation=None):
    """For the rule reader. Pass the final raw cell and independently dated expected IDs.

    For derived cells call once per operand source. Empty scope and unknown scope
    remain distinct. A transport proof cannot by itself qualify an absent row.
    """
    scope, key = row_id.split("|", 1)
    source = metadata.get("day_sources_v1", {}).get(day, {}).get(source_key) or {}
    if key in ("buyoutPercent", "avg_buyoutPercent"):
        from packages.application.sheet_vitrina_v1_buyout_percent import BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY
        if source_key == BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY:
            captures = metadata.get("refresh_diagnostics", {}).get("mature_buyout_capture", {})
            order_proof = (captures.get("dated_orders") or {}).get(day, {})
            no_orders = bool(order_proof.get("complete") and not order_proof["ordered_nm_ids"])
            complete = no_orders or bool(order_proof.get("buyout_complete"))
            source = dict(requested_nm_ids=order_proof.get("requested_nm_ids"),
                          received_nm_ids=order_proof.get("received_nm_ids"), source_as_of_date=day if order_proof else None,
                          source_observed_at=order_proof.get("buyout_observed_at") or order_proof.get("source_observed_at"),
                          response_complete=complete, fresh=complete, version=order_proof.get("buyout_version")
                          or order_proof.get("version"), no_orders=no_orders, orders=order_proof,
                          reason="no_orders" if no_orders else None if complete else "unconfirmed_buyout")
    cell = presentation if presentation is not None else metadata.get(
        "server_cell_presentation", {}).get(row_id, {}).get(day, {})
    nm = int(scope[4:]) if scope.startswith("SKU:") else None
    requested = source.get("requested_nm_ids")
    received = source.get("received_nm_ids")
    stamp_at = source.get("source_observed_at")
    fresh = source.get("fresh")
    if fresh and source_key in (FUNNEL, IMPRESSIONS, SEARCH, "ads_compact"):
        clock = stamp(stamp_at)
        fresh = (source.get("source_as_of_date") == day
                 and _morning_observation(source_key, day, clock, source.get("attempt")))
    origin = "missing" if value in (None, "") else "zero" if value == 0 else "value"
    details = {}
    if "orders" in source:
        details["orders"] = source["orders"]
        if source["no_orders"]:
            origin = "no_orders"
    if nm is not None and key in source.get("sku_values", {}):
        details["source_value"] = source["sku_values"][key].get(str(nm))
        if key in ("price_seller_discounted", "ads_bid_search", "card_rating") and not positive(details["source_value"]):
            details["source_value"] = None
    if nm is not None and source_key == "ads_bids":
        fresh = bid_current(source, source.get("changed_at", {}).get(str(nm)))
    if source_key == "own_product_capital":
        raw = (source.get("expected_totals", {}) if scope == "TOTAL" else
               source.get("expected_sku", {}).get(str(nm), {}))
        if key in raw:
            details["source_value"] = raw[key]
        details["preliminary"] = source.get("preliminary", {}).get(str(nm))
        details["incomplete_stages"] = source.get("incomplete_stages", {})
        details["unconfirmed_intake"] = source.get("unconfirmed_intake", {})
    for name, quantities in source.get("metrics", {}).items():
        if key in (name, "total_" + name):
            if scope == "TOTAL":
                amounts = list(quantities.values())
                details["source_value"] = (sum(amounts) if amounts and None not in amounts
                    and len(amounts) == len(requested) else None)
            elif nm is not None:
                details["source_value"] = quantities.get(str(nm))
                details["pairs"] = {facility: w["pairs"].get(str(nm), {}) for facility, w
                                    in source.get("facilities", {}).items()}
            details["last_observed_at"] = source.get("last_observed_at")
            details["quantity_complete"] = details.get("source_value") is not None
            if source.get("facilities"):
                from packages.application.sheet_vitrina_v1_inventory_planning import INVENTORY_FBS_FACILITY_PREFIX
                if name.startswith(INVENTORY_FBS_FACILITY_PREFIX):
                    facility = name.removeprefix(INVENTORY_FBS_FACILITY_PREFIX)
                    stamp_at = source["facilities"][facility]["source_observed_at"]
    sku = source.get("facts", {}).get(str(nm), {})
    fact = sku.get(key) if nm is not None else source.get("calculations", {}).get(row_id)
    if fact:
        details.update({k: v for k, v in fact.items() if k not in ("origin", "value", "pairs")})
        if "latest_valid" in fact:
            fresh = bool(fact["latest_valid"])
    if "campaign" in sku:
        details["campaign"] = sku["campaign"]
    if nm is not None and source_key == BUYER and not fact:
        fresh = False
        details["source_value"] = None
    if source.get("reason") == "source_evidence_missing_or_changed":
        details["source_value"] = None
    if "source_value" in details and details["source_value"] is None:
        origin = "missing"
        details["published_value"] = value
        value = None
    if fact and fact.get("origin") == "inferred_zero":
        origin = "inferred_zero"
    if origin == "zero" and nm in source.get("no_activity_nm_ids", []):
        origin = "complete_report_no_matching_operation"
    if origin == "zero" and nm in (source.get("zero_fill_nm_ids") or []):
        origin = "inferred_zero"
    if origin == "missing" and source.get("active_search_nm_ids") is not None and (
            nm not in source["active_search_nm_ids"] and source.get("response_complete") and fresh):
        origin = "no_active_search_campaign"
    expected = sorted(set(expected_nm_ids)) if expected_nm_ids is not None else None
    return dict(metric_key=key, source_key=source_key, scope_key=scope, nm_id=nm, column_date=day,
                source_as_of_date=source.get("source_as_of_date"), source_observed_at=stamp_at,
                expected_nm_ids=expected, requested_nm_ids=requested, received_nm_ids=received,
                response_complete=source.get("response_complete", False), fresh=fresh,
                version=source.get("version"), value=None if value == "" else value,
                origin=origin, evidence=cell, reason=cell.get("quality_reason") or cell.get("reason")
                or source.get("reason"), **details)


def _bid_changes(conn, day, receipt, independent=None):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='sheet_vitrina_v1_sku_action_events'").fetchone():
        rows = []
    else:
        rows = conn.execute(
            "SELECT nm_id,confirmed_at FROM sheet_vitrina_v1_sku_action_events "
            "WHERE commit_status='confirmed' AND readback_status='matching' AND parameter!='seller_price' "
            "AND substr(confirmed_at,1,10) BETWEEN date(?,'-1 day') AND date(?,'+1 day')", (day, day))
    # A repeated publication binds the same observation. A later unavailable
    # event feed does not revoke an already proven bid/campaign change.
    changed = {}
    previous = ((int(n), at) for n, at in receipt.get("changed_at", {}).items())
    for nm, when in [*previous, *rows, *(independent or {}).items()]:
        clock = stamp(when)
        if clock and business_date_iso(clock) == day and nm in receipt["requested_nm_ids"]:
            changed[str(nm)] = max(clock, changed.get(str(nm), clock))
    receipt["changed_at"] = {nm: when.isoformat() for nm, when in changed.items()}
    receipt["stale_nm_ids"] = sorted(int(nm) for nm, when in receipt["changed_at"].items()
                                     if not bid_current(receipt, when))
    receipt.setdefault("observation_version", receipt["version"])
    receipt["version"] = digest(canonical({k: v for k, v in receipt.items() if k != "version"}))


def _ad_values(receipt):
    facts = receipt["facts"] = {}
    for name, values in receipt["sku_values"].items():
        for nm, value in values.items():
            inferred = value == 0 and int(nm) in (receipt["zero_fill_nm_ids"] or [])
            facts.setdefault(nm, {})[name] = _fact(None if inferred else value,
                receipt["source_observed_at"], origin="inferred_zero" if inferred else None)


def _campaign_facts(receipt, roster, activity):
    """A missing SKU is explained only by its own missing campaigns."""
    missing = set(receipt["missing_nm_ids"])
    omitted = set(receipt["omitted_campaign_ids"])
    receipts = receipt["facts"]
    qualified = {}
    if receipt["response_complete"] and roster:
        by_sku = {}
        for campaign, members in roster["members"].items():
            for nm in members:
                by_sku.setdefault(nm, set()).add(int(campaign))
        if (not by_sku.keys() <= set(receipt["requested_nm_ids"])
                or any(not by_sku.get(nm, set()) - omitted for nm in receipt["received_nm_ids"]
                       if nm not in (receipt["zero_fill_nm_ids"] or []))):
            receipt["response_complete"] = False
        for nm in sorted(missing):
            ids = by_sku.get(nm, set())
            if ids and ids <= omitted:
                campaigns = {str(i): {"members": sorted(roster["members"][str(i)]),
                    "activity_version": activity[str(i)]["version"], "active": activity[str(i)]["active"],
                    "spend": activity[str(i)]["charges"]} for i in sorted(ids)}
                qualified[str(nm)] = dict(all_outside=True, active=False, spend=0, reconciled=True,
                    campaign_ids=sorted(ids), campaigns=campaigns, date=receipt["column_date"],
                    observed_at=receipt["source_observed_at"], origin="verified_campaign_exclusion",
                    **{k: receipt[k] for k in ("scope_version", "catalog_version", "campaign_roster_version",
                                              "observation_version", "verification_version", "campaign_activity_versions")})
    unexplained = sorted(missing - set(map(int, qualified)))
    if unexplained:
        receipt["response_complete"] = False
    # Do not let the exception survive a later failed read, another gap or a
    # stale batch. Keep the raw transport kind, attempt and missing list.
    accepted = receipt["response_complete"] and receipt["fresh"]
    receipt["unexplained_missing_nm_ids"] = [] if accepted else sorted(missing)
    receipt["qualified_missing_nm_ids"] = sorted(map(int, qualified)) if accepted else []
    receipt["qualified_partial"] = bool(accepted and receipt["transport_kind"] == "incomplete" and omitted)
    if accepted:
        for nm, proof in qualified.items():
            receipts[nm] = {"campaign": proof}


def _qualify_ads(receipt, catalog, day, independent):
    """Recompute from the original attempt and this pinned read, even after evidence loss."""
    if "source_key" in receipt and not _intact(receipt, "ads_compact", day):
        _invalid(receipt)
        return
    if not receipt.get("valid_response") or not isinstance(receipt.get("attempt"), dict):
        receipt["response_complete"] = False
        return
    if independent.date != day or not _version(independent.version):
        independent = DatedEvidence(day, "")
    catalog = catalog if isinstance(catalog, dict) else {}
    roster = independent.campaign_roster
    activity = independent.campaign_activity
    complete, omitted = campaign_coverage(receipt["attempt"], day, roster=roster,
                                         catalog=catalog, activity=activity)
    receipt.pop("campaign_roster_reason", None)
    if not complete and (not isinstance(roster, dict) or roster.get("complete") is not True):
        receipt["campaign_roster_reason"] = "campaign_day_roster_unproven"
    scope_version, _ = _ad_scope(catalog, day) if omitted else (None, set())
    receipt.update(response_complete=complete, omitted_campaign_ids=omitted,
                   verification_version=independent.version, catalog_version=catalog.get("catalog_version"),
                   scope_version=scope_version,
                   campaign_roster_version=roster.get("version") if isinstance(roster, dict) else None,
                   campaign_activity_versions={str(i): activity[str(i)].get("version") for i in omitted
                       if isinstance(activity, dict) and isinstance(activity.get(str(i)), dict)})
    receipt.setdefault("observation_version", receipt["version"])
    if "source_key" in receipt:
        receipt.setdefault("transport_version", receipt["version"])
        _ad_values(receipt)
        _campaign_facts(receipt, roster, activity)
    _seal(receipt)


def _scoped_calculations(source, catalog, day):
    """Add only aggregates whose exact operands are available. Group rows
    require an independent, dated membership for the entire request."""
    key = source["source_key"]
    if source.get("reason") == "source_evidence_missing_or_changed":
        return
    calculations = source.setdefault("calculations", {})
    for row_id in list(calculations):
        if row_id.startswith("GROUP:") or key in ("ads_compact", BUYER):
            del calculations[row_id]
    if not source["response_complete"] or not source["fresh"]:
        return _seal(source)
    requested = set(source["requested_nm_ids"])
    members = requested - set(source.get("qualified_missing_nm_ids", []))
    if key == BUYER:
        members = set(source.get("buyer_applicable_nm_ids", requested))
    groups = {}
    version, _ = _ad_scope(catalog if isinstance(catalog, dict) else {}, day)
    if version:
        scope = catalog["day_scopes"][day]
        membership = scope.get("group_membership") or {}
        if ((set(scope["candidate_nm_ids"]) == requested or key == BUYER and members <= requested)
                and isinstance(membership, dict)
                and all(_version(membership.get(str(n))) for n in members)):
            for n in sorted(members):
                groups.setdefault("GROUP:" + membership[str(n)], []).append(n)
    if key in (BUYER, "ads_compact"):
        groups["TOTAL"] = sorted(members)
    for name, ids in groups.items():
        if not ids:
            continue
        metrics = (["effective_nonwallet_discount"] if key == BUYER else
                   list(source.get("metrics", source.get("sku_values", {}))))
        for metric in metrics:
            facts = [source["facts"].get(str(n), {}).get(metric, {}) for n in ids]
            values = [f.get("source_value") for f in facts]
            if (None in values or any(f.get("latest_valid", True) is False or
                                      f.get("latest_complete", True) is False for f in facts)):
                continue
            versions = dict(facts[0].get("input_versions", {key: source["observation_version"]}))
            if name.startswith("GROUP:") or key == BUYER and "buyer_applicable_nm_ids" in source:
                versions["scope_version"] = version
            if key == "ads_compact" and source.get("verification_version"):
                versions["verification_version"] = source["verification_version"]
            average = key == BUYER
            row_id = name + ("|avg_" if average else "|total_") + metric
            calculations[row_id] = _calculation(source, sum(values) / len(values) if average else sum(values),
                ids, versions=versions, observed_at=min((f["observed_at"] for f in facts), key=stamp))
    return _seal(source)


def bind_material_inputs(plan, conn, *, now, business_day, book, evidence_reader=None):
    """Use the pinned Ready read. Do not move any inventory or change a retained date."""
    from copy import deepcopy
    from dataclasses import replace
    from packages.application.day_capital_sources import bound_capital
    from packages.application.day_stock_sources import evening_stock
    from packages.application.official_fbs_stock_read import OFFICIAL_STOCK_SOURCE

    dates = deepcopy(plan.metadata.get("day_sources_v1") or {})
    for day in (business_day, (date.fromisoformat(business_day) - timedelta(days=1)).isoformat()):
        sources = dates.get(day, {})
        if not sources:
            continue
        independent = evidence_reader(conn, day=day) if evidence_reader else None
        if not independent or independent.date != day or not _version(independent.version):
            independent = DatedEvidence(day, "")
        for key in ("fin_report_daily", PRICE, BUYER, "ads_compact"):
            if key not in sources:
                continue
            observed = stamp(sources[key].get("source_observed_at"))
            if not _intact(sources[key], key, day) or (observed and observed > now):
                _invalid(sources[key])
        if "ads_compact" in sources and sources["ads_compact"].get("version"):
            _qualify_ads(sources["ads_compact"], plan.metadata.get("sku_catalog_scopes", {}), day, independent)
        catalog_proof = plan.metadata.get("sku_catalog_scopes") or {}
        if sources.get(PRICE, {}).get("version"):
            _qualify_price(sources[PRICE], catalog_proof, day)
            _seal(sources[PRICE])
        for key in ("fin_report_daily", "ads_compact"):
            if key in sources:
                _scoped_calculations(sources[key], plan.metadata.get("sku_catalog_scopes") or {}, day)
        if "ads_bids" in sources:
            _bid_changes(conn, day, sources["ads_bids"], independent.campaign_changes)
        retained_stock = {}
        if "stocks" in sources or OFFICIAL_STOCK_SOURCE in sources:
            stock = sources.get("stocks") or {}
            catalog = stock.get("requested_nm_ids")
            # The retained FBS half must never survive the loss of the
            # independent request. Re-read both snapshots at this pin.
            sources.pop(OFFICIAL_STOCK_SOURCE, None)
            if (_ids(catalog) and catalog and stock.get("column_date", day) == day and
                    ("fbs_version" not in stock or stock.get("version") == _receipt_version(stock))):
                retained_stock = evening_stock(conn, day=day, nm_ids=catalog, now=now, absences=independent.absences,
                    verification_version=independent.version, catalog=catalog_proof)
                sources.update(retained_stock)
            elif stock:
                _invalid(stock)
        if sources.get(BUYER, {}).get("version"):
            positives = _positive_orders(sources.get(FUNNEL, {}), day, now)
            for snapshot in retained_stock.values():
                positives.update(snapshot["positive_nm_ids"])
            _qualify_price(sources[BUYER], catalog_proof, day, positive_nm_ids=positives)
            _scoped_calculations(sources[BUYER], catalog_proof, day)
            if sources[BUYER].get("late_positive_nm_ids"):
                from packages.application.sheet_vitrina_v1_authenticated_buyer import bind_late_discount
                plan = bind_late_discount(plan, day, sources[BUYER])
        if "own_product_capital" in sources and book and book.get("active"):
            base = sources["own_product_capital"]
            binding = plan.metadata.get("fbs_accounting_bindings", {}).get(day, {})
            try:
                sources["own_product_capital"] = bound_capital(conn, day, base, binding, book)
            except (KeyError, ValueError, TypeError, ArithmeticError) as error:
                sources["own_product_capital"] = {**base, "fresh": False, "response_complete": False,
                    "reason": "invalid_inventory_operands", "failure": type(error).__name__}
    from packages.application.vitrina_last_known_cost import bind_closed_costs
    plan = replace(plan, metadata={**plan.metadata, "day_sources_v1": dates}) if dates else plan
    yesterday = (date.fromisoformat(business_day) - timedelta(days=1)).isoformat()
    targets = {business_day, yesterday, getattr(plan, "as_of_date", None) or business_day}
    return bind_closed_costs(plan, book, targets, connection=conn)
