"""Normalize dated coverage supplied with existing live-source statuses. Never read WB."""
from datetime import date, datetime, timedelta
import math
from zoneinfo import ZoneInfo

from packages.application import metric_directory
from packages.application.sheet_vitrina_v1_inventory_planning import (
    INVENTORY_WB_TOTAL_KEY as WB, inventory_planning_facility_metric_key,
)
from packages.business_time import business_date_iso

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


def freeze_day(*, runtime, state, scopes, day, statuses):
    """Bind the directory to the dated roster before any UI projection.

    metric_coverage_v1 is source evidence, not inferred from a successful job or
    dense output. The pre-request roster (including sizes) is independent of it.
    """
    public = scopes.public()
    groups = public.get("group_membership_by_date", {}).get(day, {})
    settings = scopes.settings_by_date.get(day, {})
    new = set(public.get("new_nm_ids_by_date", {}).get(day, []))
    members = {}
    for n in scopes.facts:
        included = settings.get(n, {}).get("in_assortment")
        members[str(n)] = ("in" if included is True else "out" if included is False
                           else "new" if n in new else "unknown")
    sources = {}
    for status in statuses:
        if status.column_date != day or status.temporal_slot != "yesterday_closed":
            continue
        proof = (status.diagnostics or {}).get("metric_coverage_v1")
        if (status.source_key in sources or status.kind != "success" or not isinstance(proof, dict)
                or proof.get("source_key") != status.source_key):
            sources[status.source_key] = {}
        else:
            sources[status.source_key] = proof
    # Candidate facility IDs and sizes come from the dated request plan, not the response rows.
    request = public.get("stock_request_by_date", {}).get(day, {})
    if not request:
        planned = sources.get(STOCK, {}).get("request", {})
        if (isinstance(planned, dict) and planned.get("catalog_version") == scopes.version
                and planned.get("column_date") == day):
            request = planned
    facilities = request.get("facility_ids", [])
    if not isinstance(facilities, list) or not all(isinstance(k, str) and k for k in facilities):
        facilities = []
    if len(facilities) != len(set(facilities)):
        facilities = []
    rules = metric_directory.day_rules(runtime, state=state, facilities=facilities)
    return dict(day=day, catalog_version=scopes.version, catalog_error=scopes.error,
                members=members, groups=groups, fact_nm_ids=list(scopes.facts),
                facilities=facilities, sizes=request.get("sizes_by_nm_id", {}),
                orders=public.get("orders_by_date", {}).get(day, {}),
                orders_complete=public.get("orders_complete_by_date", {}).get(day),
                rules=rules, sources=sources, mode=scopes.mode)


def plan_coverage(*, runtime, state, scopes, day, current_date, statuses):
    if date.fromisoformat(day) + timedelta(days=1) != date.fromisoformat(current_date):
        return {}
    # Existing legacy/shadow plans without dated receipts retain their presentation.
    if scopes.mode != "unified" and not any(
        s.column_date == day and "metric_coverage_v1" in (s.diagnostics or {}) for s in statuses
    ):
        return {}
    return {day: freeze_day(runtime=runtime, state=state, scopes=scopes, day=day, statuses=statuses)}


def _receipt_issue(source, receipt, day, catalog):
    if not isinstance(receipt, dict) or not receipt:
        return "source_missing"
    if receipt.get("source_key") != source or receipt.get("column_date") != day:
        return "wrong_date"
    if receipt.get("fresh") is not True or not receipt.get("version"):
        return "stale"
    if source in (ORDERS, SELLER, SEARCH, ADS):
        fetched = instant(receipt.get("source_fetched_at"))
        if not fetched or business_date_iso(fetched) <= day:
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
    if pair.get("requested") is not True or pair.get("complete") is not True:
        return False
    if pair.get("origin") == "observed":
        return number(pair.get("value")) and pair["value"] >= 0
    if pair.get("origin") != "verified_absence" or pair.get("value") is not None:
        return False
    if (pair.get("binding_unchanged") is not True or pair.get("no_contradiction") is not True
            or pair.get("later_positive") or pair.get("later_order") or pair.get("later_movement")):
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
        members = {str(n) for n in self.catalog}
        self.known = bool(context["catalog_version"] and not context["catalog_error"] and self.catalog
                          and set(self.groups) == members and set(context["orders"]) <= members
                          and all(isinstance(v, str) and v for v in self.groups.values()))
        self.facilities = [inventory_planning_facility_metric_key(f) for f in context["facilities"]]
        self.sizes = context["sizes"] if isinstance(context["sizes"], dict) else {}
        self.orders = context["orders"]
        complete = context.get("orders_complete")
        # Dense legacy inputs imply the full list only in the absence of an explicit verdict.
        full = complete is True or (complete is None and set(self.orders) == members)
        self.orders_known = full and all(
            number(qty) and qty >= 0 and int(qty) == qty for qty in self.orders.values())
        self.header = {s: _receipt_issue(s, r, self.day, self.catalog) for s, r in self.sources.items()}
        self.covered = {s: ids(r.get("covered_nm_ids")) or set() for s, r in self.sources.items()}
        self.activity = {n: self._activity(n) for n in self.catalog}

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
            present = [p["value"] for p in pairs.values() if p["origin"] == "observed"]
            if not present:
                return "verified_absence" if fact.get("value") is None else "stock_unconfirmed"
            if not number(fact.get("value")) or fact["value"] != sum(present):
                return "stock_unconfirmed"
        return ""

    def _activity(self, nm):
        count = self.fact(ORDERS, nm, "orderCount")
        amount = self.fact(ORDERS, nm, "orderSum")
        ordered = self.orders.get(str(nm))
        if number(ordered) and ordered > 0:
            return "active"
        if not self.issue(ORDERS, nm) and number(count.get("value")) and count["value"] > 0:
            return "active"
        no_orders = (not self.issue(ORDERS, nm) and (ordered is None or ordered == 0)
                     and ((not count and not amount) or all(
                         fact.get("origin") == "observed" and number(fact.get("value")) and fact["value"] == 0
                         for fact in (count, amount))))
        inactive = no_orders and bool(self.facilities) and not self.issue(STOCK, nm)
        for key in [WB, *self.facilities]:
            fact = self.fact(STOCK, nm, key)
            if not self.issue(STOCK, nm) and any(number(v) and v > 0 for v in (fact.get("day_max"), fact.get("value"))):
                return "active"
            state = self.quantity(nm, key)
            if (fact.get("day_coverage") != "complete" or state not in ("", "verified_absence")
                    or (state != "verified_absence" and (
                        not number(fact.get("day_max")) or fact.get("day_max") != 0))):
                inactive = False
        return "inactive" if inactive else "unknown"
