"""Normalize dated coverage supplied with existing live-source statuses. Never read WB."""
from datetime import date, datetime, timedelta
import math
from zoneinfo import ZoneInfo

from packages.application import metric_directory
from packages.application.sheet_vitrina_v1_inventory_planning import (
    INVENTORY_WB_TOTAL_KEY as WB, inventory_planning_facility_metric_key,
)

ORDERS = "sales_funnel_history"
SELLER = "seller_funnel_snapshot"
SEARCH = "web_source_snapshot"
STOCK = "stocks"
ADS = "ads_compact"
BUYER = "wb_buyer_authenticated"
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


def _qualified_fact(r, nm, key, detail):
    """Bind an explicit qualifier to this exact observation, never upgrade it."""
    if not isinstance(detail, dict):
        return None
    identity = dict(nm_id=int(nm), scope_key="SKU:" + nm, metric_key=key,
                    **{k: r.get(k) for k in ("source_key", "column_date", "source_as_of_date",
                                             "source_observed_at", "version")})
    if any(k in detail and detail[k] != expected for k, expected in identity.items()):
        return None
    if any(detail.get(flag) is False for flag in ("fresh", "response_complete", "complete", "confirmed")):
        return None
    if any(field in detail and int(nm) not in (ids(detail[field]) or ())
           for field in ("expected_nm_ids", "requested_nm_ids", "received_nm_ids")):
        return None
    if detail.get("origin") == "value":
        if not number(detail.get("value")) or detail.get("source_value") != detail["value"]:
            return None
        return dict(detail, origin="observed", source_origin="value")
    return dict(detail)


def _source_receipt(raw):
    """Translate a day_sources_v1 receipt once, keeping the dated source evidence."""
    r = _mapping(raw)
    if not r:
        return {}
    requested, received = ids(r.get("requested_nm_ids")), ids(r.get("received_nm_ids"))
    missing = ids(r.get("missing_nm_ids", []))
    valid = (requested is not None and received is not None and missing is not None
             and received <= requested and missing <= requested and not received & missing)
    facts = {}
    values = r.get("sku_values", {})
    if not isinstance(values, dict) or (r.get("source_key") == ORDERS and
                                        not {"orderCount", "orderSum"} <= values.keys()):
        valid = False
    covered = {str(n) for n in (received or ())}
    details = r.get("facts", {})
    if not isinstance(details, dict):
        valid = False
    for nm, row in _mapping(details).items():
        if nm not in covered or not isinstance(row, dict):
            valid = False
            continue
        for key, detail in row.items():
            fact = _qualified_fact(r, nm, key, detail)
            if fact is None:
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
                    valid = False
            elif number(value):
                facts.setdefault(nm, {})[key] = dict(value=value, origin="observed")
            elif value is not None:
                valid = False
    if r.get("source_key") == STOCK:
        observed_at = r.get("source_observed_at")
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
    return dict(r, source_fetched_at=r.get("source_observed_at"),
                expected_nm_ids=r.get("requested_nm_ids"), covered_nm_ids=r.get("received_nm_ids"),
                complete=valid and r.get("response_complete") is True and not r.get("preview")
                and not r.get("unpaired_order_ids"), facts=facts)


def _inputs(scopes, day, statuses, metadata):
    public = metadata.get("sku_catalog_scopes")
    if public is None:
        public = scopes.public() if hasattr(scopes, "public") else {}
    public = _mapping(public)
    # The completed plan is authoritative. Some collectors expose the same
    # envelope via diagnostics on one or several LiveSourceStatus objects.
    envelopes = [metadata, _mapping(metadata.get("refresh_diagnostics"))]
    previous, failed = {}, {}
    for status in statuses:
        if (status.column_date != day or getattr(status, "temporal_slot", "yesterday_closed") != "yesterday_closed"):
            continue
        diagnostics = _mapping(status.diagnostics)
        envelopes.append(diagnostics)
        key = getattr(status, "source_key", None)
        if not key:
            continue
        if getattr(status, "kind", None) != "success":
            failed[key] = getattr(status, "kind", "unknown")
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
                raw[key] = receipt if key not in raw or raw[key] == receipt else {}
        sources = {key: _source_receipt(r) for key, r in raw.items()}
    else:
        sources = previous
    for key, status in failed.items():
        if key in sources:
            sources[key] = dict(sources[key], complete=False, status_kind=status)
    return public, sources, bool(dated or previous or "day_scopes" in public)


def _freeze(runtime, state, scopes, day, public, sources):
    roster = _roster(public, scopes, day)
    version = public.get("catalog_version", getattr(scopes, "version", None))
    # Candidate facility IDs and sizes come from the dated request plan, not the response rows.
    request = _mapping(public.get("stock_request_by_date", {}).get(day))
    if not request:
        planned = _mapping(sources.get(STOCK, {}).get("request"))
        if planned.get("catalog_version") == version and planned.get("column_date") == day:
            request = planned
    facilities = request.get("facility_ids", [])
    if not isinstance(facilities, list) or not all(isinstance(k, str) and k for k in facilities):
        facilities = []
    if len(facilities) != len(set(facilities)):
        facilities = []
    rules = (metric_directory.day_rules(runtime, state=state, facilities=facilities)
             if runtime is not None else dict(version=None, policies={}, labels={}))
    return dict(day=day, catalog_version=version, **roster,
                facilities=facilities, sizes=request.get("sizes_by_nm_id", {}),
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
    if source == "fin_report_daily" and receipt.get("reconciled") is not True:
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


class Evidence:
    def __init__(self, context):
        self.day = context["day"]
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
        self.header = {s: _receipt_issue(s, r, self.day, self.catalog) for s, r in self.sources.items()}
        self.covered = {s: ids(r.get("covered_nm_ids")) or set() for s, r in self.sources.items()}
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

    def calculation(self, spec, row_id, members):
        """A source-owned result on the exact input versions and candidate set."""
        source = spec["sources"][0]
        if spec["scope"] == "economic":
            source = "own_product_capital"
        if row_id.startswith("SKU:"):
            result = self.fact(source, members[0], spec["key"])
        else:
            totals = self.sources.get(source, {}).get("calculations", {})
            result = totals.get(row_id, {}) if isinstance(totals, dict) else {}
        versions = {s: self.sources.get(s, {}).get("version") for s in spec["sources"]}
        if (not isinstance(result, dict) or result.get("complete") is not True
                or result.get("column_date") != self.day or result.get("source_versions") != versions
                or result.get("origin") not in ("calculated", "observed")
                or ids(result.get("covered_nm_ids")) != set(members)):
            return {}
        return result

    def issue(self, source, nm=None):
        error = self.header.get(source, "source_missing")
        if not error and nm is not None and nm not in self.covered[source]:
            return "not_covered"
        return error

    def fact(self, source, nm, key):
        if self.header.get(source):
            return {}
        record = self.sources.get(source, {}).get("facts", {}).get(str(nm), {}).get(key, {})
        return record if isinstance(record, dict) else {}

    def quantity(self, nm, key):
        fact = self.fact(STOCK, nm, key)
        measured = instant(fact.get("observed_at"))
        if (not measured or measured.date().isoformat() != self.day or not 20 <= measured.hour < 23
                or fact.get("latest_complete") is not True):
            return "stock_window"
        if key == WB:
            if fact.get("origin") != "observed" or not number(fact.get("value")) or fact["value"] < 0:
                return "stock_unconfirmed"
        else:
            sizes = ids(self.sizes.get(str(nm)))
            pairs = fact.get("pairs", {})
            if (not sizes or not isinstance(pairs, dict) or {str(n) for n in sizes} != set(pairs)
                    or not all(isinstance(p, dict) and verified_pair(p) for p in pairs.values())):
                return "stock_unconfirmed"
            if any(p["origin"] == "verified_absence" for p in pairs.values()):
                return "verified_absence" if fact.get("value") is None else "stock_unconfirmed"
            if not number(fact.get("value")) or fact["value"] != sum(p["value"] for p in pairs.values()):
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
            fact = self.fact(STOCK, nm, key)
            quantities = [fact.get("day_max"), fact.get("value")]
            for size, pair in _mapping(fact.get("pairs")).items():
                if (size in sizes and verified_pair(_mapping(pair))
                        and pair.get("origin") != "verified_absence"):
                    quantities.append(pair["value"])
            if not self.issue(STOCK, nm) and any(number(v) and v > 0 for v in quantities):
                return "active"
            state = self.quantity(nm, key)
            if (fact.get("day_coverage") != "complete" or state not in ("", "verified_absence")
                    or (state != "verified_absence" and (
                        not number(fact.get("day_max")) or fact.get("day_max") != 0))):
                inactive = False
        return "inactive" if inactive else "unknown"
