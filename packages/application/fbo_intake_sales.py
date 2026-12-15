"""Dated sales constraints shared by daily, weekly and warehouse intake checks."""

from contextlib import closing
from datetime import date, timedelta
import json

from packages.application.dependency_proof import CompletionProofError, DetachedReadConnection, check_deadline
from packages.application.fbo_intake_evidence import INVALID, count
from packages.application.fbs_snapshot_cost import fingerprint
from packages.application.storage_registry import StoreRegistry, StorageRegistryError


def movement_key(row):
    return fingerprint([str(row["rrdId"]), str(row["nmId"]), str(row["giId"]),
                        str(row["saleDt"]), count(row["quantity"])])


def _read(raw, first, last, nm_ids, schema="main", previous=None):
    """Daily and weekly identify one sale by the same WB rrdId. Never add them together."""
    wanted = {str(nm) for nm in nm_ids}
    batches = raw.execute(
        "SELECT p.report_day,p.batch_id,p.seller_id,p.content_hash,p.row_count "
        f"FROM {schema}.wb_finance_daily_pointers p JOIN {schema}.wb_finance_daily_batches b "
        "USING(seller_id,batch_id,report_day,content_hash,row_count) WHERE b.terminal_status=204 "
        "AND p.report_day BETWEEN ? AND ? ORDER BY p.report_day", (first, last)).fetchall()
    days, sellers = {}, set()
    for day, batch, seller, digest, expected in batches:
        check_deadline()
        if day in days or not digest or expected <= 0:
            return {}
        sellers.add(seller)
        prior = (previous or {}).get(day)
        if prior and prior["batch"] == batch and prior["source"] == digest:
            days[day] = prior
            continue
        rows = []
        if raw.execute(f"SELECT count(*) FROM {schema}.wb_finance_daily_raw_rows WHERE batch_id=?",
                       (batch,)).fetchone()[0] != expected:
            return {}
        # Read the bounded immutable batch, skipping unrelated payloads before JSON decoding.
        predicate = " OR ".join("instr(raw_json,?)>0" for _ in wanted)
        for (payload,) in raw.execute(
                f"SELECT raw_json FROM {schema}.wb_finance_daily_raw_rows WHERE batch_id=? AND seller_id=? AND report_day=? "
                f"AND ({predicate}) ORDER BY report_id,rrd_id", (batch, seller, day, *sorted(wanted))):
            check_deadline()
            r = json.loads(payload)
            if str(r.get("nmId")) not in wanted or not r.get("quantity"):
                continue
            if str(r.get("docTypeName")).casefold() not in ("продажа", "возврат"):
                continue
            if (str(r.get("rrDate") or "")[:10] != day or not r.get("giId") or not r.get("rrdId")
                    or str(r.get("saleDt") or "")[:10] > day):
                return {}
            rows.append({"nm": str(r["nmId"]), "sid": str(r["giId"]), "units": count(r["quantity"]),
                         "return": r["docTypeName"].casefold() == "возврат", "key": movement_key(r)})
        days[day] = {"sales": rows, "batch": batch, "source": digest}
    return days if len(sellers) == 1 else {}


def read_movements(runtime_dir, first, last, nm_ids, *, observed=None, previous=None):
    if not runtime_dir or not nm_ids or first > last:
        return {}
    try:
        if observed is not None:
            schemas = {r[1] for r in observed.execute("PRAGMA database_list")}
            for schema in ("finance_raw_store", "finance_daily_raw_store", "main"):
                if schema in schemas and observed.execute(
                        f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' "
                        "AND name='wb_finance_daily_pointers'").fetchone():
                    return _read(observed, first, last, nm_ids, schema)
            if isinstance(observed, DetachedReadConnection):
                # The author's dependency proof must see every daily batch read.
                return {}
        with closing(StoreRegistry(runtime_dir).connect(
                "finance_raw", mode="ro", operation="fbo_initial_receipts_sales")) as raw:
            raw.execute("BEGIN")
            if not raw.execute("SELECT 1 FROM sqlite_master WHERE name='wb_finance_daily_pointers'").fetchone():
                return {}
            return _read(raw, first, last, nm_ids, previous=previous)
    except CompletionProofError:
        raise
    except (*INVALID, StorageRegistryError):
        return {}


def withdrawals(days, nm, first, last, supplies):
    """Conservative ceiling. A financial return alone never proves a physical restock."""
    cursor = date.fromisoformat(first)
    totals, prefix, seen = {}, {}, set()
    while cursor.isoformat() <= last:
        day = cursor.isoformat()
        if day not in days:
            return None
        for sid, units in days[day].get("sold", {}).items():
            if sid not in supplies:
                return None
            totals[sid] = totals.get(sid, 0) + units
        for sale in days[day].get("sales", []):
            if sale["nm"] != str(nm) or sale["return"]:
                continue
            if sale["sid"] not in supplies or sale["key"] in seen:
                return None
            seen.add(sale["key"])
            sid = sale["sid"]
            totals[sid] = totals.get(sid, 0) + sale["units"]
        prefix[day] = dict(totals)
        cursor += timedelta(days=1)
    return prefix
