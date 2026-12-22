"""Independent, current-only guest facts. Only the scheduled buyer stage writes them."""
from __future__ import annotations

from collections import Counter
import json
import sqlite3

from packages.application import wb_buyer_authenticated_observations as buyer
from packages.business_time import business_date_from_timestamp

SOURCE = "wb_buyer_guest"


def _fact(nm, row, seller, started, end, day):
    if not row or row.get("nm_id") != nm or row.get("status") != "observed":
        return {"reason": "price_unavailable" if row else "reader_unavailable"}
    price = buyer._positive(row.get("normal_price"))
    if price is None or row.get("currency", "RUB") != "RUB":
        return {"reason": "price_unavailable"}
    when = buyer._timestamp(row["measured_at"])
    if not started <= when <= end or business_date_from_timestamp(when.isoformat()) != day:
        return {"reason": "outside_window"}
    zone = row.get("zone")
    data = dict(measured_at=when.isoformat(), price=price,
                zone=zone if isinstance(zone, str) and zone.removeprefix("-").isdigit() and len(zone) <= 15 else "")
    if not seller or seller.get("currency") != "RUB":
        return dict(data, reason="seller_unavailable")
    sizes = buyer._seller_sizes(seller.get("sizes"))
    if not sizes or len({r["discounted_price_rub"] for r in sizes}) != 1:
        return dict(data, reason="seller_variants")
    base = sizes[0]["discounted_price_rub"]
    if not base or price > base:
        return dict(data, reason="seller_price")
    at = seller["measured_at"]
    if (business_date_from_timestamp(at) != day or
            abs((when - buyer._timestamp(at)).total_seconds()) > buyer.MAX_SELLER_SKEW_SECONDS):
        return dict(data, reason="seller_skew")
    return dict(data, seller_at=at, base=base, sizes=sorted(r["size_id"] for r in sizes),
                value=round((base - price) / base, 6))


class GuestStage:
    def __init__(self, runtime, read, slot, day, roster, now, deadline):
        from packages.application.wb_buyer_cycle_stage import connect
        self.runtime, self.read, self.slot, self.day = runtime, read, slot, day
        self.roster, self.now, self.deadline = roster, now, deadline
        self.failed = False
        self.dispatched = set()
        self.done = {}
        try:
            with connect(runtime, True) as con:
                con.execute("""CREATE TABLE IF NOT EXISTS wb_buyer_guest_observations(
                    slot_key TEXT NOT NULL, nm_id INTEGER NOT NULL, business_date TEXT NOT NULL,
                    run_id TEXT NOT NULL, saved_at TEXT NOT NULL, payload_json TEXT NOT NULL,
                    PRIMARY KEY(slot_key, nm_id))""")
                con.execute("""CREATE INDEX IF NOT EXISTS wb_buyer_guest_dates
                    ON wb_buyer_guest_observations(business_date,slot_key)""")
                self.done = {n: json.loads(raw) for n, raw in con.execute(
                    "SELECT nm_id,payload_json FROM wb_buyer_guest_observations WHERE slot_key=?", (slot,))}
        except (sqlite3.Error, ValueError, OSError):
            self.failed = True

    def collect(self, ids, seller, remaining, *, during=None, run_id=""):
        """Share a seller quote, never a profile. A failed guest cannot retry the buyer."""
        from packages.application.wb_buyer_cycle_stage import connect, stamp
        todo = [n for n in ids if n not in self.done and (not run_id or n not in self.dispatched)]
        attempted = False

        def once():
            nonlocal attempted
            if not attempted and during is not None:
                attempted = True
                during()

        if not todo or self.failed or remaining() <= 0:
            once()
            return
        self.dispatched.update(todo)
        started = stamp(self.now())
        try:
            rows = self.read(todo, root=self.runtime.runtime_dir, budget=remaining(), during=once)
        except Exception:
            rows = {}
        finally:
            once()
        finished = stamp(self.now())
        end = min(finished, self.deadline)
        facts = {}
        for nm in todo:
            # Partial stdout is evidence for completed cards only. Leave
            # any unvisited tail for the single bounded standalone pass.
            if run_id and isinstance(rows, dict) and rows and nm not in rows:
                continue
            try:
                facts[nm] = _fact(nm, rows.get(nm), seller.get(nm), started, end, self.day)
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                facts[nm] = {"reason": "invalid_read"}
        try:
            with connect(self.runtime, True) as con:
                con.executemany("""INSERT OR IGNORE INTO wb_buyer_guest_observations
                    VALUES(?,?,?,?,?,?)""", [(self.slot, n, self.day, run_id, finished.isoformat(),
                                               json.dumps(fact, allow_nan=False)) for n, fact in facts.items()])
            self.done.update(facts)
        except (sqlite3.Error, OSError, ValueError):
            self.failed = True

    def summary(self):
        return summary(self.done.values(), len(self.roster), failed=self.failed)


def summary(items, total, *, failed=False):
    reasons = Counter()
    valid = []
    for fact in items:
        if fact.get("value") is not None:
            valid.append(fact["measured_at"])
        else:
            reasons[fact.get("reason", "invalid_read")] += 1
    missing = total - len(valid) - sum(reasons.values())
    if missing > 0:
        reasons["storage_error" if failed else "unvisited"] += missing
    status = "complete" if total and len(valid) == total else "partial" if valid else "failed"
    return dict(status=status, requested=total, covered=len(valid), reasons=dict(reasons),
                last_success=max(valid, default=""))


def card(runtime, now):
    """Settings GET never starts a guest or asks the login service to verify it."""
    blank = dict(status="waiting", history=[], fresh=False, needs_login=False)
    try:
        with buyer._connect(runtime) as con:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_buyer_guest_observations'").fetchone():
                return blank
            history = []
            for at, raw in con.execute("""SELECT finished_at,result_json FROM wb_buyer_cycle_slots
                    WHERE status<>'collecting' AND finished_at<>'' ORDER BY slot_utc DESC LIMIT 8"""):
                report = json.loads(raw).get("guest")
                if report:
                    history.append(dict(report, checked_at=at))
            if not history:
                return blank
            current = history[0]
            prior = con.execute("""SELECT json_extract(result_json, '$.guest.last_success')
                FROM wb_buyer_cycle_slots WHERE json_extract(result_json, '$.guest.last_success') <> ''
                ORDER BY rowid DESC LIMIT 1""").fetchone()
            last = prior[0] if prior else ""
            age = (buyer._timestamp(str(now)) - buyer._timestamp(current["checked_at"])).total_seconds()
            return {**blank, **current, "last_success": last or "", "history": history, "fresh": 0 <= age < 3 * 3600}
    except (sqlite3.Error, AttributeError, ValueError, OSError, TypeError, KeyError):
        return dict(blank, status="unavailable")
