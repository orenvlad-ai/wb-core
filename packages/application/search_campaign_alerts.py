"""Optional consumer of already verified search snapshots. No collector or scheduler."""
from copy import deepcopy
from datetime import datetime
from math import isfinite
from threading import Lock


class SearchCampaignAlerts:
    """One in-process feed per shop. The producer supplies the dated, complete SKU roster."""

    def __init__(self, shop):
        self.shop = shop
        self._lock = Lock()
        self._last = None
        self._revision = None
        self._items = {}

    def accept(self, *, checked_at, complete, expected_ids, rows):
        if complete is not True:
            return False
        stamp = datetime.fromisoformat(checked_at)
        if stamp.tzinfo is None:
            return False
        items, observed = {}, set()
        for row in rows:
            nm = row.get("nm_id")
            if type(nm) is not int or nm in observed or type(row.get("in_assortment")) is not bool:
                return False
            observed.add(nm)
            if not row["in_assortment"]:
                continue
            active = row.get("active_search")
            amounts = [row.get(k) for k in ("wb", "fbs", "orders")]
            if type(active) is not bool or any(type(v) not in (int, float) or not isfinite(v) or v < 0 for v in amounts):
                return False
            if not active and any(amounts):
                items[nm] = dict(nm_id=nm, name=row.get("name", ""), stock=sum(amounts[:2]), orders=amounts[2])
        if observed != set(expected_ids):
            return False
        with self._lock:
            if self._last and stamp <= self._last:
                return False
            if items.keys() - self._items.keys():
                self._revision = checked_at
            self._last, self._items = stamp, items
            return True

    def notifications(self):
        with self._lock:
            if not self._items:
                return []
            return [dict(id=f"search:{self.shop}", type="ads", reason_revision=self._revision,
                         title=f"У {len(self._items)} SKU нет активной кампании в поиске",
                         detail="Проверено " + self._last.strftime("%d.%m.%Y в %H:%M"),
                         rows=deepcopy(list(self._items.values())))]
