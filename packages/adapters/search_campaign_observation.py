"""Passive evidence from the two existing HTTP reads of a single collection."""
import base64
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import os

from packages import procedure_journal as journal
from packages.adapters.wb_campaign_details import count_statuses

_current = ContextVar("search_observation", default=None)


def shop_id():
    return os.environ.get("SELLER_PORTAL_CANONICAL_SUPPLIER_ID", "").strip()


def _same_shop(token, shop):
    body = token.split(".")[1]
    return shop and json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["sid"] == shop


def search_members(count, adverts):
    """Require a closed roster even on v2 where the bid reader tolerates gaps."""
    statuses = count_statuses(count)
    if set(statuses.values()) - {-1, 4, 7, 8, 9, 11}:
        raise ValueError("unknown campaign status")
    expected = {key for key, status in statuses.items() if status == 9}
    members = set()
    for ad in adverts:
        key = ad["id"]
        if type(key) is not int or key not in expected or type(ad["status"]) is not int or ad["status"] != 9:
            raise ValueError("unexpected campaign")
        expected.remove(key)
        places = ad["settings"]["placements"]
        if (not isinstance(places, dict) or type(places.get("search")) is not bool
                or set(places) - {"search", "recommendations", "combined"}
                or any(type(v) is not bool for v in places.values()) or not any(places.values())
                or (places.get("combined") and sum(places.values()) != 1)):
            raise ValueError("ambiguous placement")
        rows = ad["nm_settings"]
        if not isinstance(rows, list) or not rows:
            raise ValueError("missing membership")
        ids = {row["nm_id"] for row in rows}
        if len(ids) != len(rows) or any(type(n) is not int or n <= 0 for n in ids):
            raise ValueError("invalid membership")
        if places["search"] or places.get("combined"):
            members.update(ids)
    if expected:
        raise ValueError("incomplete campaign list")
    return members


@dataclass
class Observation:
    day: str
    shop: str
    clock: Callable[[], datetime]
    requested: set[int] = field(default_factory=set)
    orders: dict[int, int] = field(default_factory=dict)
    campaigns: dict | None = None
    invalid: bool = False

    def reject(self, source):
        if not self.invalid:
            self.invalid = True
            journal.event("search_campaign_alerts", source, "invalid", day=self.day)


@contextmanager
def observe(day, clock):
    value = Observation(day, shop_id(), clock)
    marker = _current.set(value if value.shop else None)
    try:
        yield value
        if not value.invalid:
            state = "no_shop" if not value.shop else "captured" if value.campaigns else "no_campaign_response"
            journal.event("search_campaign_alerts", "capture", state, day=day, count=len(value.orders))
    finally:
        _current.reset(marker)


def campaign_start():
    value = _current.get()
    if value:
        try:
            return value.clock()
        except Exception:
            value.reject("clock")


def check_page(page, requested):
    value = _current.get()
    if value is None:
        return
    try:
        if (not isinstance(page["adverts"], list) or page.get("next")
                or any(ad["id"] not in requested for ad in page["adverts"])):
            value.reject("campaign_page")
    except Exception:
        value.reject("campaign_page")


def campaigns(token, day, version, count, adverts, started):
    value = _current.get()
    if value is None:
        return
    try:
        if day != value.day or value.campaigns is not None or not _same_shop(token, value.shop):
            raise ValueError("campaign scope changed")
        value.campaigns = dict(started=started, checked=value.clock(), version=version,
                               members=search_members(count, adverts))
    except Exception:
        # In particular, do not tighten the existing v2 bid acceptance policy.
        value.reject("campaigns")


def order_batch(token, start, end, ids, payload):
    value = _current.get()
    if value is None or start != value.day:
        return
    try:
        if (end != start or not _same_shop(token, value.shop) or value.requested.intersection(ids)
                or not isinstance(payload, list) or not payload):
            raise ValueError("unconfirmed order batch")
        seen, orders = set(), {}
        for item in payload:
            nm = item["product"]["nmId"]
            history = item["history"]
            if type(nm) is not int or nm not in ids or nm in seen or not isinstance(history, list):
                raise ValueError("ambiguous order product")
            seen.add(nm)
            # An explicit empty history in a mixed batch is a missing row, not
            # a zero. Keep the identity check even for a product without points.
            if not history:
                continue
            point, = history
            amount = point["orderCount"]
            if point["date"] != start or type(amount) is not int or amount < 0:
                raise ValueError("ambiguous order row")
            orders[nm] = amount
        if not orders:
            raise ValueError("order batch without dated rows")
        value.requested.update(ids)
        value.orders.update(orders)
    except Exception:
        value.reject("orders")
