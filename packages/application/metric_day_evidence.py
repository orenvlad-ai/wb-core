"""Normalize dated coverage supplied with existing live-source statuses. Never read WB."""
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import math
from zoneinfo import ZoneInfo

from packages.application import metric_directory
from packages.application.day_sources import (
    _hash, _intact, bid_current, buyer_selection, buyer_status_matches, zero_row_digest,
)
from packages.application.official_fbs_stock_read import OFFICIAL_STOCK_SOURCE as FBS
from packages.application.personal_ui_store import digest
from packages.application.sheet_vitrina_v1_inventory_planning import (
    INVENTORY_WB_TOTAL_KEY as WB, inventory_planning_facility_metric_key,
)

ORDERS = "sales_funnel_history"
SELLER = "seller_funnel_snapshot"
SEARCH = "web_source_snapshot"
STOCK = "stocks"
ADS = "ads_compact"
BIDS = "ads_bids"
BUYER = "wb_buyer_authenticated"
PRICE = "prices_snapshot"
FINANCE = "fin_report_daily"
STORAGE = "fin_storage_fee_total"
CAPITAL = "own_product_capital"
TBILISI = ZoneInfo("Asia/Tbilisi")


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def instant(raw):
    try:
        value = datetime.fromisoformat(raw)
        return value.astimezone(TBILISI) if value.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def ids(values):
    if (not isinstance(values, (list, tuple)) or any(type(n) is not int or n <= 0 for n in values)
            or len(set(values)) != len(values)):
        return None
    return set(values)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _roster(public, scopes, day):
    """Never intersect yesterday's candidates with today's table or visibility."""
    error = public.get("error") or getattr(scopes, "error", None)
    if "day_scopes" in public:
        scope = _mapping(_mapping(public["day_scopes"]).get(day))
        candidates = scope.get("candidate_nm_ids")
        members = ids(candidates)
        states = _mapping(scope.get("assortment_state"))
        unknown = ids(scope.get("unknown_assortment_nm_ids", []))
        ordered = ids(scope.get("ordered_nm_ids", []))
        required = ids(scope.get("auto_required_nm_ids", []))
        if (scope.get("business_date") != day or not scope.get("scope_version") or not members
                or scope.get("unmapped_nm_ids") or None in (unknown, ordered, required)
                or not (unknown | ordered | required) <= members):
            error = error or "invalid_day_scope"
        names = {"included": "in", "pending": "new", "excluded": "out"}
        participation = {str(n): "unknown" if n in (unknown or ()) else
                         names.get(str(states.get(str(n))), "unknown") for n in (candidates if members else ())}
        return dict(day_scope=scope, scope_version=scope.get("scope_version"), catalog_error=error,
                    members=participation, fact_nm_ids=list(candidates) if members else [],
                    groups=_mapping(scope.get("group_membership")))
    # Compatibility for collections made before dated catalog scopes.
    groups = public.get("group_membership_by_date", {}).get(day, {})
    settings = getattr(scopes, "settings_by_date", {}).get(day, {})
    new = set(public.get("new_nm_ids_by_date", {}).get(day, []))
    members = {}
    candidates = list(getattr(scopes, "facts", ()))
    for n in candidates:
        included = settings.get(n, {}).get("in_assortment")
        members[str(n)] = ("in" if included is True else "out" if included is False
                           else "new" if n in new else "unknown")
    return dict(catalog_error=error, members=members, groups=groups, fact_nm_ids=candidates)


def _stock_observation(fact, detail, nm, at):
    """Fill absent qualifiers only. A conflicting snapshot must not erase a SKU observation."""
    incoming = {k: detail[k] for k in ("observed_at", "latest_complete") if k in detail}
    for field in ("day_coverage", "day_max", "pairs"):
        column = _mapping(detail.get(field))
        if nm in column:
            incoming[field] = column[nm]
    for field, value in incoming.items():
        if field in fact and (fact[field] != value or isinstance(fact[field], bool) != isinstance(value, bool)):
            return False
    for field, value in incoming.items():
        fact.setdefault(field, value)
    fact.setdefault("observed_at", at)
    return True


def _qualified_fact(r, nm, key, detail, *, sealed=False):
    """Bind an explicit qualifier to this exact observation, never upgrade it."""
    if not isinstance(detail, dict):
        return None
    identity = dict(nm_id=int(nm), scope_key="SKU:" + nm, metric_key=key,
                    **{k: r.get(k) for k in ("source_key", "column_date", "source_as_of_date", "version")})
    if any(k in detail and detail[k] != expected for k, expected in identity.items()):
        return None
    # A receipt may contain several independently timed facts. Its retrieval
    # time must never replace a missing observation or a seller/buyer pair.
    if r.get("source_key") in (PRICE, BUYER):
        times = _mapping(_mapping(r.get("metric_times")).get(nm))
        if key in times and instant(times[key]) != instant(detail.get("observed_at")):
            return None
    if "source_observed_at" in detail:
        at = instant(detail["source_observed_at"])
        if not at or at not in (instant(r.get("source_observed_at")), instant(detail.get("observed_at"))):
            return None
    if any(detail.get(flag) is False for flag in ("fresh", "response_complete", "complete", "confirmed")):
        return None
    if any(field in detail and int(nm) not in (ids(detail[field]) or ())
           for field in ("expected_nm_ids", "requested_nm_ids", "received_nm_ids")):
        return None
    if "source_value" in detail and detail["source_value"] != detail.get("value"):
        return None
    if sealed and detail.get("origin") in ("zero", "complete_report_no_matching_operation"):
        if (not number(detail.get("value")) or detail["value"] != 0
                or not number(detail.get("source_value")) or not instant(detail.get("observed_at"))):
            return None
        if detail["origin"] == "complete_report_no_matching_operation" and not (
                r["source_key"] == FINANCE and type(detail.get("operations")) is int
                and detail["operations"] == 0 and int(nm) in (ids(r.get("no_activity_nm_ids")) or ())
                and nm not in _mapping(r.get("activity_row_counts"))):
            return None
        return dict(detail, origin="verified_zero", source_origin=detail["origin"])
    if detail.get("origin") in ("value", "explicit_wb_row"):
        if not number(detail.get("value")) or (detail["origin"] == "value" and not number(detail.get("source_value"))):
            return None
        return dict(detail, origin="observed", source_origin=detail["origin"])
    return dict(detail)


def _source_receipt(raw):
    """Translate a day_sources_v1 receipt once, keeping the dated source evidence."""
    r = _mapping(raw)
    if not r:
        return {}
    requested, received = ids(r.get("requested_nm_ids")), ids(r.get("received_nm_ids"))
    missing = ids(r.get("missing_nm_ids", []))
    source = r.get("source_key")
    valid = (requested is not None and received is not None and missing is not None
             and received <= requested and missing <= requested
             and (source == FBS or not received & missing))
    # Check the original envelope before translating origins or adding fields.
    # The measurement hash and the final qualified version have different roles.
    sealed = source in (FINANCE, PRICE, BUYER, ADS, FBS, STOCK, BIDS) and (
        _hash(r.get("observation_version")) or _hash(r.get("version")) and "observation_version" in r)
    scalars = (source in (ORDERS, SEARCH, SELLER) and _hash(r.get("version"))
               and "facts" not in r and "calculations" not in r)
    if sealed and (not _hash(r.get("observation_version")) or not _intact(r, source, r.get("column_date"))):
        return dict(r, complete=False, facts={}, reason="version_conflict")
    facts = {}
    if source == CAPITAL and "expected_sku" in r:
        from packages.application.metric_day_calculations import capital_facts
        try:
            facts = capital_facts(r)
        except (ArithmeticError, ValueError, TypeError, KeyError, AttributeError):
            facts = {}
        valid = valid and bool(facts) and not ({"facts", "sku_values", "calculations"} & r.keys())
    values = r.get("sku_values", {})
    if not isinstance(values, dict) or (r.get("source_key") == ORDERS and
                                        not {"orderCount", "orderSum"} <= values.keys()):
        valid = False
    covered = {str(n) for n in (received or ())}
    details = r.get("facts", {})
    if not isinstance(details, dict):
        valid = False
    omitted = {str(n) for n in (missing or ())}
    for nm, row in _mapping(details).items():
        if not isinstance(row, dict):
            valid = False
            continue
        if nm not in covered and not (source == ADS and nm in omitted and set(row) == {"campaign"}):
            valid = False
            continue
        for key, detail in row.items():
            if source == ADS and key == "campaign" and nm in omitted:
                # This is a verdict about an omitted campaign, not a returned metric.
                fact = dict(detail) if isinstance(detail, dict) else None
            else:
                fact = _qualified_fact(r, nm, key, detail, sealed=sealed)
            if fact is None:
                if source in (PRICE, BUYER):
                    # A bad pair must not invalidate a separately confirmed wallet price.
                    facts.setdefault(nm, {})[key] = dict(origin="unconfirmed", reason="price_evidence_conflict")
                else:
                    valid = False
            else:
                facts.setdefault(nm, {})[key] = fact
    for key, column in _mapping(values).items():
        if not isinstance(column, dict) or not column.keys() <= covered:
            valid = False
            continue
        for nm, value in column.items():
            # Only numbers explicitly present in the source are observations.
            if key in facts.get(nm, {}):
                qualified = facts[nm][key].get("value")
                if not (value is None and qualified is None) and not (
                        number(value) and number(qualified) and value == qualified):
                    if source in (PRICE, BUYER):
                        facts[nm][key] = dict(origin="unconfirmed", reason="price_evidence_conflict")
                    else:
                        valid = False
            elif number(value) and source not in (PRICE, BUYER, FINANCE, FBS) and not sealed:
                facts.setdefault(nm, {})[key] = dict(value=value, origin="observed")
            elif value is not None and not number(value):
                valid = False
    if valid and sealed and source == BIDS:
        active = ids(r.get("active_search_nm_ids"))
        pairs = r.get("search_pairs")
        stale = ids(r.get("stale_nm_ids"))
        changes = _mapping(r.get("changed_at"))
        valid = (isinstance(pairs, list) and all(isinstance(p, list) and len(p) == 2 and
                 all(type(n) is int and n > 0 for n in p) for p in pairs)
                 and len({tuple(p) for p in pairs}) == len(pairs)
                 and {p[1] for p in pairs} == active and active <= received
                 and stale is not None and stale <= requested)
        if valid:
            for n in requested:
                current = n not in stale and bid_current(r, changes.get(str(n)))
                value = _mapping(values.get("ads_bid_search")).get(str(n))
                if (n in active and (not number(value) or value <= 0)
                        or n not in active and value not in (None, 0)):
                    valid = False
                    break
                facts[str(n)] = {"ads_bid_search": dict(value=value if n in active else None,
                    observed_at=r["source_observed_at"], campaign=n in active, latest_complete=True,
                    unchanged_since=current, origin="observed" if n in active else "no_campaign")}
    if scalars and source == SELLER:
        for nm, row in facts.items():
            pair = _mapping(_mapping(r.get("pairs")).get(nm))
            opens = row.get("open_card_count")
            if opens and pair.get("comparable") is True and (
                    pair.get("bot_opens") == opens["value"] == pair.get("api_opens")
                    and pair.get("views") == row.get("view_count", {}).get("value")):
                opens["comparable"] = True
    if source in (STOCK, FBS):
        split = source == FBS or "fbs_version" in r
        observed_at = None if split else r.get("source_observed_at")
        for nm, row in facts.items():
            if WB in row and not _stock_observation(row[WB], r, nm, observed_at):
                valid = False
        for fid, detail in _mapping(r.get("facilities")).items():
            if not isinstance(fid, str) or not fid or not isinstance(detail, dict):
                valid = False
                continue
            key = inventory_planning_facility_metric_key(fid)
            pairs = _mapping(detail.get("pairs"))
            for nm in pairs.keys() | {n for n, row in facts.items() if key in row}:
                if nm not in covered:
                    valid = False
                    continue
                fact = facts.setdefault(nm, {}).setdefault(key, {})
                if not _stock_observation(fact, detail, nm, observed_at):
                    valid = False
                if source == FBS:
                    skus = _mapping(detail.get("skus"))
                    if nm in skus and "value" in fact and fact["value"] != skus[nm]:
                        valid = False
        # FBS can receive a SKU and still omit one requested size. Only an
        # explicitly verified absence may account for that overlap.
        if source == FBS and received and missing:
            for n in received & missing:
                if not any(p.get("origin") == "verified_absence" and verified_pair(p)
                           for fact in facts.get(str(n), {}).values()
                           for p in _mapping(fact.get("pairs")).values() if isinstance(p, dict)):
                    valid = False
        for key, column in _mapping(r.get("metrics")).items():
            for nm, value in _mapping(column).items():
                fact = facts.get(nm, {}).get(key)
                if fact and "value" in fact and (fact["value"] != value or isinstance(value, bool)):
                    valid = False
    for n in ids(r.get("zero_fill_nm_ids", [])) or ():
        for fact in facts.get(str(n), {}).values():
            if fact.get("value") == 0:
                fact["origin"] = "unconfirmed"
    return dict(r, sealed_observation=sealed, scalar_observation=scalars, source_fetched_at=r.get("source_observed_at"),
                expected_nm_ids=r.get("requested_nm_ids"), covered_nm_ids=r.get("received_nm_ids"),
                complete=valid and r.get("response_complete") is True and not r.get("preview")
                and r.get("valid_response", True) is True and not r.get("unpaired_order_ids"), facts=facts)


def _inputs(scopes, day, statuses, metadata):
    public = metadata.get("sku_catalog_scopes")
    if public is None:
        public = scopes.public() if hasattr(scopes, "public") else {}
    public = _mapping(public)
    # The completed plan is authoritative. Some collectors expose the same
    # envelope via diagnostics on one or several LiveSourceStatus objects.
    envelopes = [metadata, _mapping(metadata.get("refresh_diagnostics"))]
    previous, failed, partial_ads, buyer_statuses = {}, {}, [], []
    for status in statuses:
        if (status.column_date != day or getattr(status, "temporal_slot", "yesterday_closed") != "yesterday_closed"):
            continue
        diagnostics = _mapping(status.diagnostics)
        envelopes.append(diagnostics)
        key = getattr(status, "source_key", None)
        if not key:
            continue
        if getattr(status, "kind", None) != "success" and failed.get(key, "incomplete") == "incomplete":
            failed[key] = getattr(status, "kind", "unknown")
        if key == ADS and getattr(status, "kind", None) == "incomplete":
            partial_ads.append(status)
        if key == BUYER:
            buyer_statuses.append(status)
        if "metric_coverage_v1" in diagnostics:
            proof = _mapping(diagnostics["metric_coverage_v1"])
            previous[key] = proof if key not in previous and proof.get("source_key") == key else {}
    dated = [e["day_sources_v1"] for e in envelopes if "day_sources_v1" in e]
    if dated:
        raw = {}
        for index, envelope in enumerate(dated):
            for key, receipt in _mapping(_mapping(envelope).get(day)).items():
                if "day_sources_v1" in metadata and index and key not in raw:
                    continue  # A diagnostic copy cannot restore a source lost from the final plan.
                if key in raw and raw[key] != receipt:
                    # A refreshed warehouse/campaign binding supersedes a diagnostic
                    # copy of its original response. Never accept a version collision.
                    final, early = _mapping(raw[key]), _mapping(receipt)
                    if ("day_sources_v1" in metadata and key in (STOCK, FBS, ADS, FINANCE, PRICE, BUYER)
                            and final.get("version") and early.get("version") != final["version"]
                            and all(final.get(k) == early.get(k) for k in (
                                "source_key", "column_date", "source_as_of_date", "source_observed_at",
                                "requested_nm_ids", "received_nm_ids", "source_digest"))):
                        continue
                    raw[key] = (dict(final, reason="version_conflict")
                                if final.get("version") and final["version"] == early.get("version") else {})
                else:
                    raw[key] = receipt
        sources = {key: _source_receipt(r) for key, r in raw.items()}
        capital = sources.get(CAPITAL, {})
        if ("expected_sku" in capital and
                capital.get("binding") != _mapping(metadata.get("fbs_accounting_bindings")).get(day)):
            capital.update(complete=False, reason="version_conflict")
    else:
        sources = previous
    for key, status in failed.items():
        if key in sources:
            r = sources[key]
            # Retain the raw verdict. Only Evidence can qualify the exact
            # omission against the final catalog and every attempted batch.
            may_qualify = (key == ADS and status == "incomplete" and "response_complete" in r
                           and all(_same_ad_attempt(s, r) for s in partial_ads))
            if key == BUYER and status == "incomplete":
                may_qualify = (r.get("partial_verified") is True and r.get("sealed_observation") is True
                               and "buyer_applicable_nm_ids" in r
                               and all(buyer_status_matches(s, r) for s in buyer_statuses))
            sources[key] = dict(r, complete=may_qualify and r.get("complete") is True, status_kind=status)
    return public, sources, bool(dated or previous or "day_scopes" in public)


def _freeze(runtime, state, scopes, day, public, sources):
    # Later attachment must not mutate the original scope or receipts in place.
    public, sources = deepcopy(public), deepcopy(sources)
    roster = _roster(public, scopes, day)
    version = public.get("catalog_version", getattr(scopes, "version", None))
    # Candidate facility IDs and sizes come from the dated request plan, not the response rows.
    request = _mapping(_mapping(public.get("stock_request_by_date")).get(day))
    if not request:
        for key in (FBS, STOCK):
            planned = _mapping(sources.get(key, {}).get("request"))
            if planned.get("catalog_version") == version and planned.get("column_date") == day:
                request = planned
                break
    if any(key in request and request[key] != expected for key, expected in (
            ("catalog_version", version), ("column_date", day), ("scope_version", roster.get("scope_version")))):
        request = {}
    facilities = request.get("facility_ids", [])
    if not isinstance(facilities, list) or not all(isinstance(k, str) and k for k in facilities):
        facilities = []
    if len(facilities) != len(set(facilities)):
        facilities = []
    separate = FBS in sources or "fbs_version" in sources.get(STOCK, {})
    rules = (metric_directory.day_rules(runtime, state=state, facilities=facilities,
                                        fbs_source=FBS if separate else None)
             if runtime is not None else dict(version=None, policies={}, labels={}))
    later = ids(_mapping(public.get("later_creations_by_date")).get(day))
    full = ids(public.get("fact_nm_ids"))
    if not later or not full or full - set(roster["fact_nm_ids"]) != later:
        later = set()
    return dict(day=day, catalog_version=version, **roster, later_creations=sorted(later),
                facilities=facilities, sizes=request.get("sizes_by_nm_id", {}), stock_request=request,
                orders=public.get("orders_by_date", {}).get(day, {}),
                orders_complete=public.get("orders_complete_by_date", {}).get(day),
                rules=rules, sources=sources, mode=scopes.mode)


def freeze_day(*, runtime, state, scopes, day, statuses, metadata=None):
    public, sources, _ = _inputs(scopes, day, statuses, metadata or {})
    return _freeze(runtime, state, scopes, day, public, sources)


def plan_coverage(*, runtime, state, scopes, day, current_date, statuses, metadata=None):
    if date.fromisoformat(day) + timedelta(days=1) != date.fromisoformat(current_date):
        return {}
    public, sources, dated = _inputs(scopes, day, statuses, metadata or {})
    # Only legacy/shadow records without any dated contract keep the old display.
    if scopes.mode != "unified" and not dated:
        return {}
    return {day: _freeze(runtime, state, scopes, day, public, sources)}


def finalize_day_coverage(plan, *, runtime, state, scopes, day, current_date, statuses, connection=None):
    """Run after the final attachments. Replace only this open day's earlier freeze."""
    metadata = dict(plan.metadata or {})
    coverage = dict(metadata.get("metric_completeness_by_date", {}))
    if date.fromisoformat(day) + timedelta(days=1) != date.fromisoformat(current_date):
        return plan
    final = plan_coverage(runtime=runtime, state=state, scopes=scopes, day=day,
                          current_date=current_date, statuses=statuses, metadata=metadata)
    if not final and day not in coverage:
        return plan
    if not final:
        # A disappearing dated envelope cannot opt back into legacy display.
        final = {day: _freeze(runtime, state, scopes, day, {"day_scopes": {}}, {})}
    previous = _mapping(_mapping(coverage.get(day)).get("sources"))
    for key, receipt in final[day]["sources"].items():
        before = _mapping(previous.get(key))
        if (before and before.get("version") == receipt.get("version")
                and any(before.get(k) != receipt.get(k) for k in before.keys() | receipt.keys()
                        if k not in ("complete", "status_kind"))):
            receipt.update(complete=False, reason="version_conflict")
    if connection is not None:
        from packages.application.metric_day_proxy import proxy_evidence
        proxy = proxy_evidence(connection, final[day], metadata)
        if proxy:
            final[day]["proxy_v4"] = proxy
    metadata["metric_completeness_by_date"] = {**coverage, **final}
    return replace(plan, metadata=metadata)


def _amount(value):
    amount = Decimal(str(value))
    if not amount.is_finite() or amount.adjusted() > 20:
        raise ValueError("invalid amount")
    return amount


def _finance_reconciled(r, catalog):
    """Check the producer's signed-off totals against the facts being admitted."""
    proof = _mapping(r.get("day_reconciliation"))
    pages = _mapping(r.get("pagination"))
    if (r.get("reconciled") is not True or not r.get("source_digest")
            or proof.get("source_digest") != r["source_digest"] or not proof.get("contract_digest")
            or proof.get("reconciled") is False or pages.get("complete") is not True
            or type(pages.get("pages")) is not int or pages["pages"] < 1
            or pages.get("rrdid_start") != 0 or pages.get("terminal_status") != 204
            or type(pages.get("rrdid_end")) is not int or pages["rrdid_end"] < 0
            or ids(r.get("requested_nm_ids")) != catalog or ids(r.get("received_nm_ids")) != catalog
            or not isinstance(proof.get("outside"), dict) or not isinstance(proof.get("all"), dict)):
        return False
    try:
        if proof.get("digest") != "sha256:" + digest({k: v for k, v in proof.items() if k != "digest"}):
            return False
        fields = {"fin_buyout_rub", "fin_delivery_rub", "fin_commission_wb_portal",
                  "fin_acquiring_fee", "fin_loyalty_rub"}
        if set(proof["all"]) != fields | {STORAGE}:
            return False
        totals = {field: Decimal(0) for field in fields}
        for n in catalog:
            row = r["facts"][str(n)]
            for field in fields:
                fact = row[field]
                if not number(fact.get("value")) or not (
                        fact.get("origin") == "observed" or
                        fact.get("origin") == "verified_zero" and fact["value"] == 0):
                    return False
                totals[field] += _amount(fact["value"])
        outside_count = 0
        for nm, operation in proof["outside"].items():
            if (not nm.isdecimal() or str(int(nm)) != nm or int(nm) in catalog or int(nm) <= 0
                    or type(operation["operations"]) is not int or operation["operations"] <= 0
                    or set(operation["amounts"]) != fields):
                return False
            outside_count += operation["operations"]
            for field in fields:
                totals[field] += _amount(operation["amounts"][field])
        if outside_count != r.get("non_target_row_count"):
            return False
        totals[STORAGE] = _amount(r["calculations"]["TOTAL|" + STORAGE]["value"])
        return all(_amount(proof["all"][key]) == value for key, value in totals.items())
    except (InvalidOperation, KeyError, TypeError, ValueError, AttributeError):
        return False


def _receipt_issue(source, receipt, day, catalog):
    if not isinstance(receipt, dict) or not receipt:
        return "source_missing"
    if "response_complete" in receipt and "covered_nm_ids" not in receipt:
        receipt = _source_receipt(receipt)
    dated = "response_complete" in receipt
    if (receipt.get("source_key") != source or receipt.get("column_date") != day
            or ((dated or "source_as_of_date" in receipt) and receipt.get("source_as_of_date") != day)):
        return "wrong_date"
    if receipt.get("fresh") is not True or not receipt.get("version"):
        return "stale"
    if dated and not instant(receipt.get("source_observed_at")):
        return "stale"
    if receipt.get("reason") == "version_conflict":
        return "version_conflict"
    if source in (ORDERS, SELLER, SEARCH, ADS):
        cutoff = datetime.fromisoformat(day).replace(tzinfo=TBILISI) + timedelta(days=1, hours=5)
        fetched = instant(receipt.get("source_observed_at", receipt.get("source_fetched_at")))
        if not fetched or fetched < cutoff:
            return "stale"
    expected, covered = ids(receipt.get("expected_nm_ids")), ids(receipt.get("covered_nm_ids"))
    facts = receipt.get("facts")
    if (receipt.get("complete") is not True or expected is None or covered is None
            or not covered <= expected or not isinstance(facts, dict)
            or not all(isinstance(row, dict) for row in facts.values())):
        return "coverage_unknown"
    if source == FINANCE and (receipt.get("reconciled") is not True or
                              dated and not _finance_reconciled(receipt, catalog)):
        return "finance_unreconciled"
    # A new identity in a response invalidates a smaller pre-request roster.
    # Only reconciled financial operations can be explained independently.
    explained = (ids(receipt.get("explained_nm_ids", [])) or set()) if source == "fin_report_daily" else set()
    if (not expected <= catalog | explained or not set(facts) <= {str(n) for n in expected}):
        return "unexpected_sku"
    return ""


def verified_pair(pair):
    """An omission can qualify activity, never supply a numeric quantity."""
    if (pair.get("requested") is False or pair.get("complete") is False
            or pair.get("binding_unchanged") is False or pair.get("no_contradiction") is False
            or pair.get("contradiction") or pair.get("later_positive")
            or pair.get("later_order") or pair.get("later_movement")):
        return False
    # A qualified pair from the dated warehouse snapshot already carries the
    # verdict of the producer's binding and contradiction checks.
    if pair.get("origin") == "explicit_wb_row":
        return (number(pair.get("value")) and pair["value"] >= 0
                and (pair["value"] == 0 or pair.get("activity_absent") is False))
    if pair.get("origin") == "verified_absence" and pair.get("activity_absent") is True:
        return (pair.get("value") is None and bool(pair.get("version")) and bool(pair.get("basis"))
                and (not pair.get("warehouse_empty") or pair.get("independent_confirmation") is True))
    if pair.get("requested") is not True or pair.get("complete") is not True:
        return False
    if pair.get("origin") == "observed":
        return number(pair.get("value")) and pair["value"] >= 0
    if pair.get("origin") != "verified_absence" or pair.get("value") is not None:
        return False
    if pair.get("binding_unchanged") is not True or pair.get("no_contradiction") is not True:
        return False
    if pair.get("independent_confirmation") is True:
        return True
    return (pair.get("warehouse_empty") is False
            and pair.get("previous") in ("explicit_zero", "verified_absence"))


def _same_ad_attempt(status, r):
    """The raw transport must not report losses hidden by the qualified receipt."""
    diagnostics = _mapping(status.diagnostics)
    attempt = _mapping(r.get("attempt"))
    # A partial transport may describe a fully observed response. In this
    # case an empty status is not evidence that the transport and the receipt
    # refer to the same request. These fields survive keep_source_outcomes.
    if r.get("sealed_observation") and not r.get("omitted_campaign_ids"):
        if (any(not hasattr(status, key) for key in ("requested_count", "covered_count", "missing_nm_ids"))
                or not {"source_observed_at", "source_date", "expected_campaign_ids",
                        "returned_campaign_ids", "observed_campaign_ids", "attempted_campaign_ids",
                        "missing_campaign_ids", "missing_from_received_batches_campaign_ids",
                        "unresolved_campaign_ids", "batch_count", "batches"} <= diagnostics.keys()
                or diagnostics.get("zero_fill_applied") is not False):
            return False
    # AdsCompactPartial counts requested and returned SKU, not campaigns.
    for count_field, id_field in (("requested_count", "requested_nm_ids"), ("covered_count", "received_nm_ids")):
        members = ids(r.get(id_field))
        if members is None:
            return False
        count = getattr(status, count_field, len(members))
        if type(count) is not int or count != len(members):
            return False
    return (ids(getattr(status, "missing_nm_ids", r.get("missing_nm_ids"))) == ids(r.get("missing_nm_ids"))
            and ("source_observed_at" not in diagnostics or
                 instant(diagnostics["source_observed_at"]) == instant(r.get("source_observed_at")))
            and all(diagnostics[key] == attempt.get(key) for key in (
                "source_date", "expected_campaign_ids", "returned_campaign_ids",
                "observed_campaign_ids", "attempted_campaign_ids", "missing_campaign_ids",
                "missing_from_received_batches_campaign_ids", "unresolved_campaign_ids",
                "batch_count", "batches", "source_digest", "campaign_list_digest",
                "partial_observation_contract", "no_statistics_campaign_ids",
                "unclassified_platform_campaign_ids") if key in diagnostics)
            and not any(diagnostics.get(k) for k in ("response_error_campaign_ids",
                "not_attempted_campaign_ids", "duplicate_campaign_ids", "zero_fill_applied")))


def _omitted_campaigns(r):
    """An omitted row in a returned batch is different from a lost batch."""
    attempt = _mapping(r.get("attempt"))
    expected = ids(r.get("expected_campaign_ids"))
    returned = ids(r.get("returned_campaign_ids"))
    omitted = ids(r.get("omitted_campaign_ids"))
    batches = attempt.get("batches")
    if (not expected or omitted is None or returned is None or returned & omitted
            or returned | omitted != expected or r.get("valid_response") is not True
            or r.get("zero_fill_nm_ids") or attempt.get("source_date") != r["column_date"]
            or not isinstance(batches, list) or not batches or attempt.get("batch_count") != len(batches)
            or any(attempt.get(k) for k in ("response_error_campaign_ids", "not_attempted_campaign_ids",
                "duplicate_campaign_ids", "unclassified_platform_campaign_ids", "unexpected_campaign_ids"))
            or ids(attempt.get("expected_campaign_ids")) != expected
            or ids(attempt.get("attempted_campaign_ids")) != expected
            or ids(attempt.get("returned_campaign_ids")) != returned
            or ids(attempt.get("observed_campaign_ids")) != returned
            or any(ids(attempt.get(k)) != omitted for k in ("missing_campaign_ids",
                "missing_from_received_batches_campaign_ids", "unresolved_campaign_ids"))):
        return None
    seen = set()
    for batch in batches:
        b = _mapping(batch)
        planned = ids(b.get("expected_campaign_ids"))
        if (not planned or seen & planned or b.get("status") != "returned"
                or b.get("source_date") != r["column_date"] or not b.get("digest")
                or ids(b.get("returned_campaign_ids")) != planned & returned
                or ids(b.get("missing_campaign_ids")) != planned & omitted
                or any(b.get(k) for k in ("duplicate_campaign_ids", "unexpected_campaign_ids",
                    "noncanonical_campaign_ids", "invalid_campaign_identity_count", "missing_metric_fields",
                    "invalid_metric_fields", "positive_sum_empty_days_campaign_ids"))):
            return None
        observed = instant(b.get("source_observed_at"))
        if not observed or observed < datetime.fromisoformat(r["column_date"]).replace(
                tzinfo=TBILISI) + timedelta(days=1, hours=5):
            return None
        seen.update(planned)
    return omitted if seen == expected else None


def _all_campaigns_observed(r, context):
    """A complete, independently verified response needs no SKU exception."""
    requested = ids(context["fact_nm_ids"])
    attempt = _mapping(r.get("attempt"))
    return (r.get("sealed_observation") is True and r.get("transport_kind") == "incomplete"
            and r.get("response_complete") is True and r.get("zero_fill_applied") is False
            and r.get("catalog_version") == context["catalog_version"]
            and bool(r.get("campaign_roster_version") and r.get("verification_version"))
            and attempt.get("partial_observation_contract") == "ads_partial_observed_v1"
            and ids(attempt.get("no_statistics_campaign_ids")) == set()
            and _omitted_campaigns(r) == set() and ids(r.get("missing_nm_ids")) == set()
            and requested == ids(r.get("requested_nm_ids")) == ids(r.get("received_nm_ids"))
            and set(r["facts"]) == {str(n) for n in requested})


def _campaign_exclusions(r, context):
    omitted = _omitted_campaigns(r)
    missing = ids(r.get("missing_nm_ids"))
    scope = _mapping(context.get("day_scope"))
    activity = _mapping(r.get("campaign_activity_versions"))
    if (not omitted or not missing or not scope or not r.get("campaign_roster_version")
            or not r.get("verification_version") or not r.get("observation_version")
            or r.get("catalog_version") != context["catalog_version"]
            or r.get("scope_version") != context["scope_version"]
            or ids(r.get("requested_nm_ids")) != ids(context["fact_nm_ids"])
            or ids(r.get("received_nm_ids")) | missing != ids(context["fact_nm_ids"])):
        return set()
    seen = set()
    for n in missing:
        row = r["facts"].get(str(n), {})
        fact = _mapping(row.get("campaign"))
        campaigns = ids(fact.get("campaign_ids", [fact.get("campaign_id")]))
        if (set(row) != {"campaign"} or not campaigns or not campaigns <= omitted
                or context["members"].get(str(n)) != "out" or fact.get("all_outside") is not True
                or fact.get("active") is not False or not number(fact.get("spend")) or fact["spend"] != 0
                or fact.get("reconciled") is not True or fact.get("confirmed") is False
                or fact.get("nm_id", n) != n or fact.get("fresh") is False
                or fact.get("source_date", r["column_date"]) != r["column_date"]
                or any(k in fact and fact[k] != r.get(k) for k in ("column_date", "source_as_of_date",
                    "source_key", "catalog_version", "scope_version", "campaign_roster_version",
                    "observation_version", "verification_version", "version"))):
            return set()
        members = ids(fact.get("campaign_nm_ids", fact.get("nm_ids", [n])))
        if not members or n not in members or not members <= missing:
            return set()
        for campaign in campaigns:
            version = activity.get(str(campaign))
            if (not version or fact.get("activity_version", version) != version
                    or _mapping(fact.get("campaign_activity_versions", activity)).get(str(campaign)) != version):
                return set()
        seen.update(campaigns)
    return missing if seen == omitted else set()


def _dated_zero_rows(source, receipt, catalog, later):
    """Keep the original transport whole and exempt only the witnessed, later zero rows."""
    if (not later or source not in (ORDERS, SELLER, SEARCH) or not receipt.get("scalar_observation")
            or receipt.get("complete") is not True or receipt.get("missing_nm_ids")
            or ids(receipt.get("requested_nm_ids")) != catalog | later
            or ids(receipt.get("received_nm_ids")) != catalog | later
            or ids(receipt.get("covered_nm_ids")) != catalog | later
            or not later <= (ids(receipt.get("observed_zero_nm_ids")) or set())
            or receipt.get("zero_row_digest") != zero_row_digest(receipt)):
        return set()
    required = {ORDERS: {"orderCount", "orderSum"}, SELLER: {"view_count", "open_card_count"},
                SEARCH: {"views_current", "ctr_current", "orders_current", "position_avg"}}[source]
    for nm in later:
        row = _mapping(_mapping(receipt.get("facts")).get(str(nm)))
        if not required <= row.keys() or any(
                not isinstance(f, dict) or f.get("origin") != "observed"
                or not number(f.get("value")) or f["value"] != 0 for f in row.values()):
            return set()
    return later


class Evidence:
    def __init__(self, context):
        self.day = context["day"]
        self.scope_version = context.get("scope_version")
        self.sources = context["sources"]
        self.catalog = ids(context["fact_nm_ids"]) or set()
        self.members = context["members"]
        self.groups = context["groups"]
        self.scope = context.get("day_scope")
        self.ordered = ids((self.scope or {}).get("ordered_nm_ids", [])) or set()
        self.required = ids((self.scope or {}).get("auto_required_nm_ids", [])) or set()
        self.separate_weights = self.scope is not None or context.get("orders_complete") is not None
        members = {str(n) for n in self.catalog}
        self.known = bool(context["catalog_version"] and not context["catalog_error"] and self.catalog
                          and set(self.groups) == members and (self.separate_weights or set(context["orders"]) <= members)
                          and all(isinstance(v, str) and v for v in self.groups.values()))
        self.facilities = [inventory_planning_facility_metric_key(f) for f in context["facilities"]]
        self.sizes = context["sizes"] if isinstance(context["sizes"], dict) else {}
        later = ids(context.get("later_creations")) or set()
        if (not self.known or not self.scope or not self.scope_version or self.catalog & later
                or self.scope.get("unknown_assortment_nm_ids") or self.scope.get("unmapped_nm_ids")):
            later = set()
        self.projected_zeros = {s: _dated_zero_rows(s, r, self.catalog, later) for s, r in self.sources.items()}
        self.header = {s: _receipt_issue(s, r, self.day, self.catalog | self.projected_zeros[s])
                       for s, r in self.sources.items()}
        self.covered = {s: (ids(r.get("covered_nm_ids")) or set()) - self.projected_zeros[s]
                        for s, r in self.sources.items()}
        for key, receipt in self.sources.items():
            # A full campaign response has no assortment exemption to bind.
            unscoped = (key == ADS and receipt.get("sealed_observation") and not receipt.get("omitted_campaign_ids")
                        and not receipt.get("missing_nm_ids") and receipt.get("scope_version") is None)
            fields = ("catalog_version",) if unscoped else ("catalog_version", "scope_version")
            if not self.header[key] and any(field in receipt and receipt[field] != context.get(field) for field in fields):
                self.header[key] = "version_conflict"
        self.fbs_source = FBS if FBS in self.sources or "fbs_version" in self.sources.get(STOCK, {}) else STOCK
        if self.fbs_source == FBS and not self.issue(FBS):
            self.header[FBS] = self._fbs_issue(context)
        self.ad_exclusions = set()
        ad = self.sources.get(ADS, {})
        if not self.issue(ADS) and "response_complete" in ad and (
                ad.get("status_kind") == "incomplete" or ad.get("omitted_campaign_ids")
                or ad.get("missing_nm_ids") or _mapping(ad.get("attempt")).get("unresolved_campaign_ids")):
            self.ad_exclusions = _campaign_exclusions(ad, context) if self.known else set()
            if not self.ad_exclusions and not (self.known and _all_campaigns_observed(ad, context)):
                self.header[ADS] = "campaign_unknown"
        self.orders = _mapping(context["orders"])
        complete = context.get("orders_complete")
        if self.scope is not None:
            weights = self._dated_weights(complete)
            self.orders_known = weights is not None
            self.orders = weights or {}
        else:
            # Previously persisted plans supplied the independent counts directly.
            full = complete is True or (complete is None and set(self.orders) == members)
            self.orders_known = full and set(self.orders) <= members and all(
                number(qty) and qty >= 0 and int(qty) == qty for qty in self.orders.values())
        self.activity = {n: self._activity(n) for n in self.catalog}
        seller = self.sources.get(PRICE, {})
        if not self.issue(PRICE) and "response_complete" in seller and self.covered[PRICE] != self.catalog:
            selection = buyer_selection(self.scope, self.day)
            if (not selection or not self.known or not seller.get("sealed_observation")
                    or seller.get("transport_kind") != "success"
                    or seller.get("valid_response") is not True or not seller.get("catalog_version")
                    or not seller.get("scope_version") or ids(seller.get("requested_nm_ids")) != self.catalog
                    or ids(seller.get("missing_nm_ids")) != self.catalog - self.covered[PRICE]
                    or not self.catalog - selection[1] <= self.covered[PRICE]):
                self.header[PRICE] = "coverage_unknown"
        buyer = self.sources.get(BUYER, {})
        self.buyer_applicable = None
        if not self.issue(BUYER) and buyer.get("sealed_observation") and self.scope is not None:
            selection = buyer_selection(self.scope, self.day)
            legacy_full = ("transport_kind" not in buyer and "buyer_applicable_nm_ids" not in buyer
                           and selection and selection[0] == self.catalog == self.covered[BUYER])
            if (not selection or not self.known
                    or not legacy_full and ids(buyer.get("buyer_applicable_nm_ids")) != selection[0]
                    or not self.catalog - selection[1] <= self.covered[BUYER]
                    or (buyer.get("transport_kind") == "incomplete" and not buyer.get("partial_verified"))):
                self.header[BUYER] = "coverage_unknown"
            elif not legacy_full:
                self.buyer_applicable = selection[0]
        self.dated_economics = bool(self.sources.get(ORDERS, {}).get("scalar_observation")
                                    or self.sources.get(ADS, {}).get("sealed_observation")
                                    or "expected_sku" in self.sources.get(CAPITAL, {}))
        self.proxy_v4 = {}
        if context.get("proxy_v4"):
            from packages.application.metric_day_proxy import checked_scopes
            self.proxy_v4 = checked_scopes(self, context["proxy_v4"])

    def _fbs_issue(self, context):
        wb, fbs = self.sources.get(STOCK, {}), self.sources[FBS]
        if (wb.get("fbs_version") != fbs["version"] or wb.get("column_date") != self.day
                or wb.get("source_as_of_date") != self.day):
            return "version_conflict"
        if (ids(wb.get("requested_nm_ids")) != self.catalog or ids(fbs.get("requested_nm_ids")) != self.catalog):
            return "coverage_unknown"
        request = _mapping(context.get("stock_request"))
        facilities = _mapping(fbs.get("facilities"))
        if not self.facilities or set(facilities) != set(context["facilities"]):
            return "no_facilities"
        versions = dict(column_date=self.day, business_date=self.day, catalog_version=context["catalog_version"],
                        scope_version=context.get("scope_version"))
        for planned in (request, wb.get("request", {}), fbs.get("request", {})):
            if not isinstance(planned, dict) or any(k in planned and planned[k] != v for k, v in versions.items()):
                return "version_conflict"
            if (any(k in planned and planned[k] != request.get(k) for k in ("facility_ids", "sizes_by_nm_id"))
                    or "requested_nm_ids" in planned and ids(planned["requested_nm_ids"]) != self.catalog):
                return "stock_unconfirmed"
            bindings = planned.get("facilities", {})
            if not isinstance(bindings, dict) or bindings and bindings.keys() != facilities.keys():
                return "stock_unconfirmed"
            for fid, facility in facilities.items():
                binding = bindings.get(fid, {})
                if (not isinstance(binding, dict) or facility.get("facility_id", fid) != fid
                        or binding.get("facility_id", fid) != fid or facility.get("unknown_nm_ids")
                        or any(k in binding and binding[k] != facility.get(k)
                               for k in ("seller_warehouse_id", "mapping_id"))
                        or any(k in facility and facility[k] != v for k, v in versions.items())):
                    return "stock_unconfirmed"
        return ""

    def _dated_weights(self, complete):
        """0307 supplies independent identities. Only the original 0308 report supplies quantities."""
        if (not self.known or "ordered_nm_ids" not in self.scope or complete is False
                or self.scope.get("orders_complete") is False or self.issue(ORDERS)
                or not self.catalog <= self.covered[ORDERS]):
            return None
        weights = {}
        for nm in self.catalog:
            count = self.fact(ORDERS, nm, "orderCount")
            amount = self.fact(ORDERS, nm, "orderSum")
            if not count and not amount and nm not in self.ordered:
                continue  # Whether an omitted pair is admissible is checked on the original order cell.
            qty = count.get("value")
            if (not number(qty) or qty < 0 or int(qty) != qty or (qty > 0) != (nm in self.ordered)
                    or not number(amount.get("value")) or amount["value"] < 0 or (qty == 0 and amount["value"] != 0)
                    or any(f.get("origin") != "observed" and not (
                        f.get("origin") == "verified_zero" and f["value"] == 0) for f in (count, amount))):
                return None
            if qty:
                weights[str(nm)] = qty
        if self.orders and any(weights.get(key, 0) != qty for key, qty in self.orders.items()):
            return None
        return weights

    def value_source(self, spec):
        # Stock is still required. A bound book, when present, owns the pooled
        # WB + FF cost. The physical stock snapshot alone never supplies cost.
        if spec["scope"] == "economic" or (spec["key"] in ("our_wb_unit_cost_rub", "total_our_wb_unit_cost_rub")
                                           and "expected_sku" in self.sources.get(CAPITAL, {})):
            return CAPITAL
        return spec["sources"][0]

    def calculation(self, spec, row_id, members):
        """A source-owned result on the exact input versions and candidate set."""
        from packages.application.metric_day_calculations import dated_calculation
        source = self.value_source(spec)
        if spec["scope"] == "economic" and self.dated_economics:
            from packages.application.metric_day_proxy import calculation
            return calculation(self, row_id, members)
        if row_id.startswith("SKU:"):
            result = self.fact(source, members[0], spec["key"])
        else:
            totals = self.sources.get(source, {}).get("calculations", {})
            result = totals.get(row_id, {}) if isinstance(totals, dict) else {}
        versions = {s: self.sources.get(s, {}).get("version") for s in spec["sources"]}
        receipt = self.sources.get(source, {})
        if (receipt.get("sealed_observation") or receipt.get("scalar_observation")
                or source == CAPITAL and "expected_sku" in receipt):
            return dated_calculation(self, source, spec, row_id, members, result)
        if (not isinstance(result, dict) or result.get("complete") is not True
                or result.get("column_date") != self.day or result.get("source_versions") != versions
                or result.get("origin") not in ("calculated", "observed")
                or ids(result.get("covered_nm_ids")) != set(members)):
            return {}
        if source == FINANCE and "response_complete" in self.sources.get(source, {}) and spec["key"] != STORAGE:
            field = spec["key"].removeprefix("total_")
            if not number(result.get("value")) or self.issue(FINANCE):
                return {}
            amounts = [self.fact(FINANCE, n, field).get("value") for n in members]
            if not all(map(number, amounts)) or sum(Decimal(str(v)) for v in amounts) != Decimal(str(result["value"])):
                return {}
        return result

    def issue(self, source, nm=None):
        error = self.header.get(source, "source_missing")
        if not error and nm is not None and nm not in self.covered[source]:
            if source == ADS and nm in self.ad_exclusions:
                return ""  # No campaign operand is due. This does not assert a measured spend.
            if source == BIDS and self.sources[source].get("sealed_observation") and (
                    self.fact(source, nm, "ads_bid_search").get("campaign") is False):
                return ""
            return "not_covered"
        if not error and source == PRICE and nm is not None:
            # The seller API and the buyer's <=5 minute pair have independent
            # clocks. Another SKU's valid price cannot prove this one's.
            price = self.fact(PRICE, nm, "price_seller_discounted")
            at = instant(price.get("observed_at"))
            if (not at or at.date().isoformat() != self.day or price.get("latest_valid") is not True
                    or price.get("origin") != "observed" or not number(price.get("value")) or price["value"] <= 0):
                return "price_stale"
        return error

    def fact(self, source, nm, key):
        if self.header.get(source):
            return {}
        record = self.sources.get(source, {}).get("facts", {}).get(str(nm), {}).get(key, {})
        return record if isinstance(record, dict) else {}

    def quantity(self, nm, key):
        source = STOCK if key == WB else self.fbs_source
        if self.issue(source, nm):
            return self.issue(source, nm)
        fact = self.fact(source, nm, key)
        measured = instant(fact.get("observed_at"))
        if (not measured or measured.date().isoformat() != self.day or not 20 <= measured.hour < 23
                or fact.get("latest_complete") is not True):
            return "stock_window"
        if key == WB:
            if (not number(fact.get("value")) or fact["value"] < 0 or
                    not (fact.get("origin") == "observed" or
                         fact.get("origin") == "verified_zero" and fact["value"] == 0)):
                return "stock_unconfirmed"
        else:
            sizes = ids(self.sizes.get(str(nm)))
            pairs = fact.get("pairs", {})
            if (not sizes or not isinstance(pairs, dict) or {str(n) for n in sizes} != set(pairs)
                    or not all(isinstance(p, dict) and verified_pair(p) for p in pairs.values())):
                return "stock_unconfirmed"
            if any(p["origin"] == "verified_absence" for p in pairs.values()):
                if source == FBS and fact.get("origin") in ("unconfirmed", "filled"):
                    return "stock_unconfirmed"
                return "verified_absence" if fact.get("value") is None else "stock_unconfirmed"
            if not number(fact.get("value")) or fact["value"] != sum(p["value"] for p in pairs.values()):
                return "stock_unconfirmed"
            if source == FBS and not (fact.get("origin") in ("observed", "calculated") or
                                      fact.get("origin") == "verified_zero" and fact["value"] == 0):
                return "stock_unconfirmed"
        return ""

    def expected_orders(self, nm):
        # D+6 weights are not an activity signal in the dated scope contract.
        if self.separate_weights:
            return None
        return self.orders.get(str(nm), 0 if self.orders_known else None)

    def _activity(self, nm):
        count = self.fact(ORDERS, nm, "orderCount")
        amount = self.fact(ORDERS, nm, "orderSum")
        ordered = self.expected_orders(nm)
        if nm in self.required or nm in self.ordered or (number(ordered) and ordered > 0):
            return "active"
        if not self.issue(ORDERS, nm) and number(count.get("value")) and count["value"] > 0:
            return "active"
        no_orders = (not self.issue(ORDERS, nm) and (ordered is None or ordered == 0)
                     and ((not count and not amount) or all(
                         fact.get("origin") == "observed" and number(fact.get("value")) and fact["value"] == 0
                         for fact in (count, amount))))
        inactive = no_orders and bool(self.facilities) and not self.issue(STOCK, nm)
        sizes = {str(n) for n in ids(self.sizes.get(str(nm))) or ()}
        for key in [WB, *self.facilities]:
            source = STOCK if key == WB else self.fbs_source
            fact = self.fact(source, nm, key)
            quantities = [fact.get("day_max"), fact.get("value")]
            for size, pair in _mapping(fact.get("pairs")).items():
                if (size in sizes and verified_pair(_mapping(pair))
                        and pair.get("origin") != "verified_absence"):
                    quantities.append(pair["value"])
            if not self.issue(source, nm) and any(number(v) and v > 0 for v in quantities):
                return "active"
            state = self.quantity(nm, key)
            if (fact.get("day_coverage") != "complete" or state not in ("", "verified_absence")
                    or (state != "verified_absence" and (
                        not number(fact.get("day_max")) or fact.get("day_max") != 0))):
                inactive = False
        return "inactive" if inactive else "unknown"
