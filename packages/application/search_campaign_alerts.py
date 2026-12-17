"""Last verified search coverage for the existing notification channel."""
from copy import deepcopy
from datetime import datetime, timedelta
import fcntl
import hashlib
import json
from math import isfinite
from pathlib import Path
from threading import Lock
from zoneinfo import ZoneInfo

from packages import procedure_journal as journal
from packages.adapters.search_campaign_observation import shop_id
from packages.business_time import current_business_date_iso


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


class SearchCampaignAlerts:
    """One shop per runtime. Readers reopen the atomic snapshot on every request."""

    def __init__(self, shop, runtime_dir=None):
        self.shop = shop
        self._lock = Lock()
        self._state = None
        self._path = (Path(runtime_dir) / ("search-alerts-" + _digest(shop) + ".json")
                      if runtime_dir is not None else None)

    def _read(self):
        if self._path is None:
            return self._state
        # Both copies contain the last complete state, including the monotone
        # timestamp and unread revision. A single torn/corrupt copy cannot reset them.
        errors = []
        for path in (self._path, self._path.with_suffix(".backup")):
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                state = saved["state"]
                if state["shop"] != self.shop or _digest(state) != saved["digest"]:
                    raise ValueError("invalid search snapshot")
                return state
            except FileNotFoundError:
                continue
            except (OSError, ValueError, KeyError, TypeError) as exc:
                errors.append(exc)
        if errors:
            raise ValueError("search snapshot unavailable") from errors[0]
        return None

    def accept(self, *, checked_at, complete, expected_ids, rows, source=None):
        if complete is not True:
            return False
        stamp = datetime.fromisoformat(checked_at)
        if stamp.tzinfo is None:
            return False
        items, observed, unknown = {}, set(), set()
        for row in rows:
            nm = row.get("nm_id")
            if type(nm) is not int or nm <= 0 or nm in observed or type(row.get("in_assortment")) is not bool:
                return False
            observed.add(nm)
            if not row["in_assortment"]:
                continue
            active = row.get("active_search")
            amounts = [row.get(k) for k in ("wb", "fbs", "orders")]
            if source and amounts[-1] is None:
                # A missing order row in a successful report remains a dash.
                amounts.pop()
            if type(active) is not bool or any(type(v) not in (int, float) or not isfinite(v) or v < 0 for v in amounts):
                return False
            if not active and (any(amounts) or row.get("had_stock") is True):
                items[nm] = dict(nm_id=nm, name=row.get("name", ""), article=row.get("article", ""),
                                 stock=sum(amounts[:2]), orders=row.get("orders"))
            elif not active and row.get("orders") is None:
                unknown.add(nm)
        if observed != set(expected_ids):
            return False

        def commit():
            previous = self._read()
            old = set()
            revision = None
            if previous:
                last = datetime.fromisoformat(previous["checked_at"])
                if stamp <= last or (source and datetime.fromisoformat(source["started"]) < last):
                    return False
                old = {item["nm_id"] for item in previous["rows"]}
                if unknown & old:
                    return False
                revision = previous["revision"]
            if items.keys() - old:
                revision = checked_at
            state = dict(shop=self.shop, checked_at=checked_at, source=source,
                         revision=revision, rows=list(items.values()))
            if self._path is None:
                self._state = state
            else:
                from packages.application.web_vitrina_snapshot_admission import _atomic
                saved = dict(state=state, digest=_digest(state))
                _atomic(self._path, saved)
                _atomic(self._path.with_suffix(".backup"), saved)
                journal.event("search_campaign_alerts", "snapshot", "saved", count=len(items))
            return True

        if self._path is None:
            with self._lock:
                return commit()
        with self._path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return commit()

    def snapshot(self):
        with self._lock:
            state = self._read()
            if not state:
                return None, []
            checked = state["checked_at"]
            rows = state["rows"]
            if not rows:
                return checked, []
            local = datetime.fromisoformat(checked).astimezone(ZoneInfo("Asia/Tbilisi"))
            return checked, [dict(id=f"search:{self.shop}", type="ads", reason_revision=state["revision"],
                                  title=f"У {len(rows)} SKU нет активной кампании в поиске",
                                  detail=local.strftime("Проверено %d.%m.%Y в %H:%M · Тбилиси"),
                                  rows=deepcopy(rows))]

    def notifications(self):
        return self.snapshot()[1]


def _stock_rows(conn, day, now, versions, working, observation):
    from packages.application.official_fbs_stock_read import read_complete_official_fbs_stock
    from packages.application.official_wb_physical_read import (
        read_official_wb_day_observations, read_official_wb_physical_snapshot,
    )
    from packages.application.wb_fbs_warehouse_registry import dated_stock_observations

    requested = conn.execute(
        "SELECT requested_nm_ids_json FROM sheet_vitrina_v1_warehouse_wb_snapshots WHERE snapshot_id=?",
        (versions["fbo_snapshot"],)).fetchone()
    wb = read_official_wb_physical_snapshot(conn, universe=json.loads(requested[0]), day=day,
                                            now=now, snapshot_id=versions["fbo_snapshot"])
    fbs = read_complete_official_fbs_stock(conn, universe=None, day=day, now=now)
    if (wb["version_id"] != versions["functional_version"] or wb["source_digest"] != versions["fbo_digest"]
            or fbs["generation_id"] != versions["fbs_generation"] or fbs["generation_digest"] != versions["fbs_digest"]
            or versions["fbs_business_date"] != day):
        raise ValueError("warehouse versions changed")
    ids = [item["nm_id"] for item in working]
    # Earlier positives determine eligibility only. Never add maxima to current balances.
    earlier_wb = read_official_wb_day_observations(conn, day=day, nm_ids=ids, now=now)
    earlier_fbs = dated_stock_observations(conn, business_date=day, nm_ids=ids)
    rows = []
    for item in working:
        nm = item["nm_id"]
        if nm not in observation.requested:
            raise ValueError("working SKU outside order scope")
        had_stock = any(row["value"] > 0 and datetime.fromisoformat(row["observed_at"]) <= now
                        for row in earlier_wb[nm] + earlier_fbs[nm])
        rows.append(dict(nm_id=nm, in_assortment=True, name=item["display_name"], article=item["our_sku"],
                         wb=wb["skus"][str(nm)], fbs=int(sum(fbs["skus"][nm]["facilities"].values())),
                         orders=observation.orders.get(nm), had_stock=had_stock,
                         active_search=nm in observation.campaigns["members"]))
    return rows


def publish(runtime, observation, catalog_version, receipt, summary, now):
    """One collected handle + its own final Ready predecessors. No fallback reads."""
    # The cycle isolates this optional consumer. Record refusals and exceptions
    # here without putting provider payloads or exception text into the receipt.
    with journal.span("search_campaign_alerts", "publish") as result:
        result["state"] = _publish(runtime, observation, catalog_version, receipt, summary, now)
        return result["state"] == "saved"


def _publish(runtime, observation, catalog_version, receipt, summary, now):
    from contextlib import closing
    from packages.application.fbs_current_snapshot_policy import open_current_snapshot_readonly
    from packages.application.sku_catalog import read_catalog_snapshot, sku_rows

    if not observation or observation.invalid or not observation.campaigns or observation.shop != shop_id():
        return "invalid_observation"
    day = observation.day
    campaign = observation.campaigns
    started, checked = campaign["started"], campaign["checked"]
    if (not summary["full_scope"] or not summary["collection_complete"]
            or not started <= checked <= now or now - started >= timedelta(hours=3)
            or any(current_business_date_iso(t) != day for t in (started, checked, now))
            or summary["business_date"] != day or receipt["business_date"] != day):
        return "scope_or_time_mismatch"
    orders, = [slot for slot in summary["slots"] if slot["source_key"] == "sales_funnel_history"
               and slot["temporal_slot"] == "today_current"]
    if (orders["date"] != day or orders["policy"] != "accepted_complete" or orders["invalid_payload_reason"]
            or orders["requested_count"] != len(observation.requested) or not orders["accepted_digest"]):
        return "orders_unconfirmed"
    versions = receipt["final_versions"]
    with closing(open_current_snapshot_readonly(runtime.db_path, timeout=0.1)) as conn:
        conn.execute("BEGIN")
        catalog = read_catalog_snapshot(conn)
        identities = [item for item in catalog.items if item.get("nm_id") is not None]
        if (not identities or catalog_version != catalog.version
                or any(type(item["nm_id"]) is not int or item["nm_id"] <= 0
                       or type(catalog.settings_on(item, day)["in_assortment"]) is not bool for item in identities)
                or any(item.get("nm_id") is None for item in catalog.select("working", day))):
            return "catalog_unconfirmed"
        sku_rows(catalog)  # Reject duplicate WB identities even across assortment boundaries.
        working = sku_rows(catalog, "working", day)
        rows = _stock_rows(conn, day, now, versions, working, observation)
    source = dict(day=day, started=started.isoformat(), api=campaign["version"], cycle=receipt["cycle_id"],
                  catalog=catalog.version, orders=orders["accepted_digest"], wb=versions["fbo_snapshot"],
                  fbs=versions["fbs_generation"])
    saved = SearchCampaignAlerts(observation.shop, runtime.runtime_dir).accept(
        checked_at=checked.isoformat(), source=source, complete=True,
        expected_ids=[item["nm_id"] for item in working], rows=rows)
    return "saved" if saved else "not_accepted"
