"""Prepare bounded, replaceable VNT projections. No changes to READY, sources or closed days."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta
import fcntl
import json
import logging
import os
import threading
import time
from urllib.error import HTTPError
import shutil
import zlib

from packages.adapters.search_campaign_observation import shop_id, _same_shop
from packages.adapters.web_vitrina_vnt_ads import MOSCOW, PromotionReader, campaign_window, count, observe, windows
from packages.application.business_data_procedure_admission import (
    MaintenanceAdmissionBlocked, admitted_write, business_write_is_blocked,
)
from packages.application.web_vitrina_history_store import HistoryStore, _atomic, _json
from packages.application.web_vitrina_history_compiler import digest
from packages.application.web_vitrina_vnt import (
    ADS, DAY_LIMIT, SEARCH, SCHEMA, VERSION_LIMIT, directory, manifest, read_day,
)

LOG = logging.getLogger(__name__)
REFRESH = 3 * 3600
SEARCH_KEYS = ("orders_current", "views_current", "total_orders_current", "total_views_current")


def _rate(orders, views, partial):
    return [orders, views, 1000 * orders / views if views else None, partial]


def search_rates(cells, retained, groups):
    """Only like-for-like published counters. TOTAL/GROUP are additive counters, never averaged SKU rates."""
    result, amounts, incomplete = {}, defaultdict(lambda: [0, 0]), set()
    for rid, orders in cells.items():
        scope, _, metric = rid.partition("|")
        if metric != "orders_current" or not scope.startswith("SKU:"):
            continue
        other = rid.replace("orders_current", "views_current")
        views = cells.get(other)
        if not views or any(c[0] in ("", None) or c[5] == "unavailable" or c[8] == "missing" for c in (orders, views)):
            continue
        if (rid in retained) != (other in retained):
            continue
        partial = rid in retained or any(c[5] == "unconfirmed" or c[8] == "partial"
                                       or c[11] in ("partial", "unknown_scope") for c in (orders, views))
        pair = count(orders[0]), count(views[0])
        result[scope] = _rate(*pair, partial)
        group = groups.get(scope[4:])
        for target in ["TOTAL"] + (["GROUP:" + group.removeprefix("group:")] if group else []):
            amounts[target][0] += pair[0]
            amounts[target][1] += pair[1]
            if partial:
                incomplete.add(target)
    for scope, pair in amounts.items():
        # Never divide aggregate rows with different covered SKU sets. A
        # mismatch with the native publication cannot authorize a new total.
        ids = [scope + "|total_" + k for k in ("orders_current", "views_current")]
        published = [cells.get(rid) for rid in ids]
        if (any(not c or c[5] == "unavailable" or c[8] == "missing" for c in published)
                or [c[0] for c in published] != pair or any(r in retained for r in ids)):
            continue
        partial = scope in incomplete or any(c[5] == "unconfirmed" or c[8] == "partial"
                                              or c[11] in ("partial", "unknown_scope") for c in published)
        result[scope] = _rate(count(pair[0]), count(pair[1]), partial)
    return result


def advertising_rates(stats, groups):
    """Use the dated SKU roster, including its historical group, and only observed pairs."""
    amounts = defaultdict(lambda: [0, 0])
    for nm, campaigns in stats.items():
        if nm not in groups or not campaigns:
            continue
        orders, views = (sum(count(pair[i]) for pair in campaigns.values()) for i in (0, 1))
        scopes = ["SKU:" + nm, "TOTAL"]
        if groups[nm]:
            scopes.append("GROUP:" + groups[nm].removeprefix("group:"))
        for scope in scopes:
            amounts[scope][0] += count(orders)
            amounts[scope][1] += count(views)
    # A live campaign manifest cannot prove the historical account roster.
    return {scope: _rate(count(a), count(b), True) for scope, (a, b) in amounts.items()}


def _groups(meta, fallback, anchor):
    """Never move old ads to the current SKU group."""
    members = {r.split("|", 1)[0][4:] for r in meta["members"]
               if r.startswith("SKU:") and r.endswith("|" + anchor)}
    dated = meta.get("dated_group_ids")
    if dated is not None:
        return {nm: group for nm, group in dated.items() if nm in members}
    quality = meta.get("source_metric_quality", {})
    scope = quality.get("dated_scope")
    if scope is None:
        return {nm: fallback.get(nm) for nm in members}
    if (quality.get("contract") != "native_dated_source_quality_v1"
            or quality["date"] != meta["date"] or quality["scope_sha256"] != digest(scope)):
        raise ValueError("vnt_scope_proof")
    groups = {}
    for key, ids in scope["groups"].items():
        for nm in ids:
            if str(nm) in groups or nm not in scope["nm_ids"]:
                raise ValueError("vnt_duplicate_membership")
            groups[str(nm)] = key
    return {str(nm): groups.get(str(nm)) for nm in scope["nm_ids"] if str(nm) in members}


def prepare(store, day, obj, catalog, cache):
    meta = store._read_day_metadata(obj)
    if meta["date"] != day:
        raise ValueError("vnt_day_identity")
    if catalog not in cache:
        base = store.read_catalog(catalog)
        cache[catalog] = (base["context_epoch"], {
            rid.partition("|")[0][4:]: row.get("group_id")
            for rid, row in base["rows"].items() if rid.startswith("SKU:") and rid.endswith(("|orders_current", "|ads_orders"))})
    epoch, groups = cache[catalog]
    if epoch != meta["context_epoch"]:
        raise ValueError("vnt_day_context")
    record = dict(schema=SCHEMA, date=day, object=obj, catalog=catalog, groups=_groups(meta, groups, "ads_orders"))
    ids = [rid for rid in meta["members"] if rid.partition("|")[2] in SEARCH_KEYS]
    cells = {}
    with closing(store._open_day(store.root / "objects" / (obj + ".sqlite3"))) as db:
        for pos in range(0, len(ids), 500):
            batch = ids[pos:pos+500]
            sql = "SELECT row_id,payload FROM cells WHERE row_id IN (" + ",".join("?" for _ in batch) + ")"
            for rid, raw in db.execute(sql, batch):
                decoder = zlib.decompressobj()
                cell = decoder.decompress(raw, 65537)
                if not decoder.eof or len(cell) > 65536:
                    raise ValueError("vnt_cell_limit")
                cells[rid] = json.loads(cell)
    if set(cells) != set(ids):
        raise ValueError("vnt_day_cells")
    record[SEARCH] = search_rates(cells, meta.get("publication_retention", {}).get("reasons", {}),
                                  _groups(meta, groups, "orders_current"))
    return record


def _file(directory, value, limit):
    payload = _json(value)
    if len(payload) > limit:
        raise ValueError("vnt_object_limit")
    key = digest(value)
    path = directory / (key + ".json")
    if not path.exists() or path.stat().st_size != len(payload) or path.read_bytes() != payload:
        _atomic(path, value)
    return key


def publish(root, runtime, records, before):
    """The single writer switches the pointer only after every changed day is durable."""
    with admitted_write(runtime):
        extra = sum(len(json.dumps(value).encode()) for value in records.values() if isinstance(value, dict))
        if (sum(p.stat().st_size for p in root.glob("*/*.json")) + extra + VERSION_LIMIT > 96 * 1024**2
                or shutil.disk_usage(root).free < extra + 128 * 1024**2):
            raise ValueError("vnt_cache_budget")
        days = {day: _file(root / "days", record, DAY_LIMIT) if isinstance(record, dict) else record
                for day, record in records.items()}
        version = _file(root / "versions", dict(schema=SCHEMA, days=days), VERSION_LIMIT)
        if manifest(root)[0] != before:
            raise ValueError("vnt_publication_changed")
        if version != before:
            _atomic(root / "current.json", {"revision": version})
        return version, days


def _collect(root, version, now):
    """Keep pinned browser pages for at least a day, plus the current version."""
    keep = set()
    for path in (root / "versions").glob("*.json"):
        if path.stem == version or path.stat().st_mtime >= now - 86400:
            keep.update(manifest(root, path.stem)[1].values())
        else:
            path.unlink()
    for path in (root / "days").glob("*.json"):
        if path.stem not in keep and path.stat().st_mtime < now - 86400:
            path.unlink()


class VntWorker:
    """One daemon per main dashboard. No WB call in a request, cycle, startup or maintenance hold."""
    def __init__(self, history, runtime):
        self.store = HistoryStore(history)
        self.root = directory(history)
        self.runtime = runtime
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name="vitrina-vnt", daemon=True)
        self.reader = None
        self.retry_after = {}

    def start(self):
        try:
            self.thread.start()
        except RuntimeError:
            LOG.exception("VNT worker start failed")

    def close(self):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2)

    def wait(self, seconds):
        if self.stop.wait(seconds) or business_write_is_blocked(self.runtime):
            raise MaintenanceAdmissionBlocked("vnt_held")

    def run(self):
        while not self.stop.wait(10):
            try:
                self.tick()
            except MaintenanceAdmissionBlocked:
                continue
            except Exception as exc:
                LOG.warning("VNT refresh postponed (%s)", type(exc).__name__)
                self.stop.wait(180)
            else:
                self.stop.wait(50)

    def tick(self):
        self.wait(0)
        if not (self.store.root / "CURRENT.json").is_file():
            return
        with admitted_write(self.runtime):
            for directory in (self.root, self.root / "versions", self.root / "days"):
                directory.mkdir(mode=0o700, exist_ok=True)
            lock = (self.root / "worker.lock").open("a+b")
        with lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.refresh()

    def refresh(self):
        edition = self.store.edition()
        catalogs = self.store.day_catalogs(edition)
        version, existing = manifest(self.root)
        records, cache, due = {}, {}, []
        now = time.time()
        today = datetime.now(MOSCOW).date()
        cutoff = (today - timedelta(days=14)).isoformat()
        with admitted_write(self.runtime):
            _collect(self.root, version, now)
        for day, obj in edition["days"].items():
            self.wait(0)
            key = existing.get(day)
            try:
                record = read_day(self.root, key) if key else {}
            except (ValueError, KeyError, TypeError, FileNotFoundError):
                LOG.warning("VNT rebuilding unreadable calculation for %s", day)
                record = {}
            if (record.get("object"), record.get("catalog")) != (obj, catalogs[day]):
                new = prepare(self.store, day, obj, catalogs[day], cache)
                if "observations" in record:
                    self.attach(new, record["observations"], record["observed_at"], record["campaign_digest"],
                                retained_skus=record.get("retained", ()))
                record = new
                key = None
            records[day] = key or record
            if day > today.isoformat() or self.retry_after.get(day, 0) > now:
                continue
            if ADS not in record or (
                    now - record["observed_at"] >= (REFRESH if day >= cutoff else 86400)
                    and (day >= cutoff or not record[ADS] or record.get("retained"))):
                due.append(day)
        if records != existing:
            version, records = publish(self.root, self.runtime, records, version)
        if not due:
            return
        if self.reader is None:
            token = os.environ.get("WB_API_TOKEN", "")
            if not token or not _same_shop(token, shop_id()):
                raise ValueError("vnt_seller_binding")
            self.reader = PromotionReader(token, self.wait)
        get = self.reader.get
        roster = campaign_window(get)
        fingerprint = digest(roster)
        for start, end in windows(due):
            try:
                stats = observe(get, roster, start, end)
            except (ValueError, KeyError, TypeError, OverflowError, HTTPError) as exc:
                # Authentication and throttling affect the whole account. A
                # rejected date range should not starve the older windows.
                if isinstance(exc, HTTPError) and exc.code not in (400, 404, 422):
                    raise
                for day in due:
                    if start <= day <= end:
                        self.retry_after[day] = time.time() + REFRESH
                LOG.warning("VNT skipped invalid statistics %s to %s (%s)", start, end, type(exc).__name__)
                continue
            self.wait(0)
            for day in due:
                if start <= day <= end:
                    self.retry_after.pop(day, None)
                    record = read_day(self.root, records[day])
                    self.attach(record, stats.get(day, {}), time.time(), fingerprint)
                    records[day] = record
            version, records = publish(self.root, self.runtime, records, version)

    @staticmethod
    def attach(record, observations, timestamp, fingerprint, *, retained_skus=()):
        # Keep an indivisible campaign pair if a repeated report loses a
        # contributor or regresses. Never mix old views with newer orders.
        retained = {scope for scope in retained_skus if scope.startswith("SKU:")}
        for nm, campaigns in record.get("observations", {}).items():
            for campaign, prior in campaigns.items():
                updated = observations.setdefault(nm, {}).get(campaign)
                if not updated or updated[1] < prior[1] or updated[0] < prior[0]:
                    observations[nm][campaign] = prior
                    retained.add("SKU:" + nm)
        for scope in tuple(retained):
            if scope[4:] in record["groups"]:
                retained.add("TOTAL")
                group = record["groups"][scope[4:]]
                if group:
                    retained.add("GROUP:" + group.removeprefix("group:"))
        record.update(observations=observations, observed_at=timestamp, campaign_digest=fingerprint,
                      retained=sorted(retained))
        record[ADS] = advertising_rates(observations, record["groups"])
