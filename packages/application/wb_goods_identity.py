"""Resolve a redacted WB goods ID from the same registry's previous official line."""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from datetime import datetime
import hashlib
import json
import re
from typing import Any


CONFIRMATIONS = "wb_goods_identity_confirmations"
_NM_FIELDS = ("nmID", "nmId", "nm_id")


def _first(row, *fields):
    return next((row[k] for k in fields if row.get(k) is not None), None)


def _key(row):
    if not isinstance(row, Mapping):
        return None
    barcode = _first(row, "barcode", "barCode", "barcodeID")
    vendor = _first(row, "vendorCode", "vendor_code", "supplierArticle", "article")
    if not isinstance(barcode, str) or not isinstance(vendor, str) or not barcode.strip() or not vendor.strip():
        return None
    return barcode, vendor


def _number(row):
    if not isinstance(row, Mapping):
        return None
    values = [row[k] for k in _NM_FIELDS if row.get(k) is not None]
    if not values or any(isinstance(v, bool) or not isinstance(v, (int, str)) or not re.fullmatch("[0-9]+", str(v)) for v in values):
        return None
    numbers = {int(v) for v in values}
    return numbers.pop() if len(numbers) == 1 else None


def has_redacted_id(goods):
    return isinstance(goods, list) and any(_contains_zero(item) for item in goods)


def _contains_zero(row):
    return isinstance(row, Mapping) and any(
        type(row.get(key)) in (int, str) and str(row[key]) == "0" for key in _NM_FIELDS
    )


def _normalized(record):
    if "normalized" in record:
        return record["normalized"] or {}
    if "normalized_row_json" in record:
        return json.loads(record["normalized_row_json"] or "{}")
    return record


def _scope(record):
    normalized = _normalized(record)
    supply, wb, cache = (str(record.get(k) or normalized.get(k) or "") for k in ("supply_id", "wb_supply_id", "cache_key"))
    if not wb.isascii() or not wb.isdecimal() or int(wb) <= 0 or supply not in (wb, "supply:"+wb) or cache != "supply:"+wb:
        return None
    return {"supply_id": supply, "wb_supply_id": wb, "cache_key": cache,
            "preorder_id": str(record.get("preorder_id") or normalized.get("preorder_id") or "")}


def _timestamp(value):
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else None
    except ValueError:
        return None


def _proofs(record):
    normalized = _normalized(record)
    evidence = normalized.get(CONFIRMATIONS)
    scope = _scope(record)
    if not scope or not isinstance(evidence, Mapping) or evidence.get("supply") != scope:
        return {}
    lines = evidence.get("lines")
    if not isinstance(lines, list) or not all(isinstance(item, Mapping) for item in lines):
        return {}
    counts = Counter(_key(item) for item in lines)
    current_at = _timestamp(record.get("last_enriched_at") or normalized.get("last_enriched_at"))
    return {
        key: line for line in lines
        if (key := _key(line)) and counts[key] == 1 and (_number(line) or 0) > 0
        and type(line.get("source_row_index")) is int and line["source_row_index"] >= 0
        and re.fullmatch("[0-9a-f]{64}", str(line.get("source_goods_hash") or ""))
        and (observed := _timestamp(line.get("confirmed_at"))) and current_at and observed <= current_at
    }


def goods_hash(goods):
    return hashlib.sha256(json.dumps(goods, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def retain_on_write(conn, incoming):
    """Derive metadata under the same transaction as the cache upsert."""
    row = dict(incoming)
    row.pop(CONFIRMATIONS, None)
    goods = row.get("raw_goods")
    if not _scope(row):
        return row
    source = conn.execute(
        """SELECT supply_id, wb_supply_id, cache_key, preorder_id, raw_goods_json,
                  raw_goods_hash, normalized_row_json, last_enriched_at
             FROM sheet_vitrina_v1_wb_supplies WHERE supply_id=?""", (row["supply_id"],)
    ).fetchone()
    if source is None:
        if has_redacted_id(goods):
            row[CONFIRMATIONS] = {"supply": _scope(row), "lines": []}
        return row
    previous = dict(source)
    old_time = _timestamp(previous["last_enriched_at"])
    incoming_time = _timestamp(row.get("last_enriched_at"))
    if goods is None:  # the existing SQL upsert retains raw_goods via COALESCE
        row["last_enriched_at"] = previous["last_enriched_at"]
        goods = json.loads(previous["raw_goods_json"] or "null")
    elif old_time and incoming_time and incoming_time < old_time:
        if goods_hash(goods) != previous["raw_goods_hash"]:
            raise ValueError(f"WB supply {row['supply_id']} goods observation predates the stored response")
        row["last_enriched_at"] = previous["last_enriched_at"]
    if not has_redacted_id(goods):
        return row
    metadata = previous_confirmations(
        {**row, "last_enriched_at": row.get("last_enriched_at") or previous["last_enriched_at"]},
        goods, previous,
    )
    if metadata:
        row[CONFIRMATIONS] = metadata
    elif has_redacted_id(goods):
        # This observation had a known predecessor. Never reach back across a gap.
        row[CONFIRMATIONS] = {"supply": _scope(row), "lines": []}
    return row


def previous_confirmations(current, goods, previous, *, checkpoint=None):
    """Both records come from one operational store, or its registered immutable checkpoint."""
    scope = _scope(current)
    if not scope or _scope(previous) != scope or not has_redacted_id(goods):
        return None
    old_goods = previous.get("raw_goods")
    if old_goods is None and previous.get("raw_goods_json"):
        old_goods = json.loads(previous["raw_goods_json"])
    if not isinstance(old_goods, list) or not old_goods:
        return None
    old_hash = previous.get("raw_goods_hash")
    if not old_hash or goods_hash(old_goods) != old_hash:
        return None
    old_time = previous.get("last_enriched_at")
    current_time = _timestamp(current.get("last_enriched_at"))
    observed = _timestamp(old_time)
    if not observed or not current_time or observed > current_time:
        return None
    old_counts = Counter(_key(row) for row in old_goods)
    old_by_key = {_key(row): (idx, row) for idx, row in enumerate(old_goods)}
    new_counts = Counter(_key(row) for row in goods)
    stored = _proofs(previous)
    result = []
    for row in goods:
        key = _key(row)
        if _number(row) != 0 or not key or new_counts[key] != 1 or old_counts[key] != 1:
            continue
        idx, source = old_by_key[key]
        number = _number(source)
        if number is not None and number > 0:
            proof = {"barcode": key[0], "vendorCode": key[1], "nmID": number,
                     "source_row_index": idx, "source_goods_hash": old_hash, "confirmed_at": old_time}
            if checkpoint:
                proof["checkpoint"] = checkpoint
        elif number == 0 and key in stored and _timestamp(stored[key]["confirmed_at"]) <= observed:
            proof = stored[key]
        else:
            continue
        result.append(proof)
    return {"supply": scope, "lines": sorted(result, key=_key)} if result else None


def resolved_goods(record: Mapping[str, Any], goods: list, *, strict: bool = False) -> list:
    """An in-memory view. Only nmID is supplied; every quantity is from the current response."""
    if not has_redacted_id(goods):
        return goods
    proofs = _proofs(record)
    counts = Counter(_key(item) for item in goods)
    resolved = []
    for index, row in enumerate(goods):
        if not _contains_zero(row):
            resolved.append(row)
            continue
        key = _key(row)
        if _number(row) != 0:
            raise ValueError(f"WB supply {record.get('supply_id')} goods row {index} has conflicting nmID fields (barcode/vendor={key!r})")
        proof = proofs.get(key) if key and counts[key] == 1 else None
        if proof:
            item = dict(row)
            for name in _NM_FIELDS:
                if name in item:
                    item[name] = proof["nmID"]
            item["nmID"] = proof["nmID"]
            item["wb_identity_confirmation"] = proof
            resolved.append(item)
        elif strict:
            raise ValueError(f"WB supply {record.get('supply_id')} goods row {index} has no canonical nmID "
                             f"(barcode={_first(row, 'barcode', 'barCode', 'barcodeID')!r}, "
                             f"vendor={_first(row, 'vendorCode', 'vendor_code', 'supplierArticle', 'article')!r}, "
                             "no unique previous official confirmation)")
        else:
            resolved.append(row)
    return resolved
