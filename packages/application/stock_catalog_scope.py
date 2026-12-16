"""Query-only SKU scope shared by official WB/FBS stock readers.

Visibility and the reporting bundle do not retire inventory. Hidden products
remain requested until an independent retirement policy can prove no remaining
stock or operations. This module never activates SKUs or writes accounting data.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any


NOMENCLATURE_TABLE = "sheet_vitrina_v1_nomenclature_items"
SCOPE_POLICY = "nomenclature_main_and_retained_hidden_v1"


class StockCatalogScopeError(ValueError):
    pass


def active_catalog_digest(scope: dict[str, Any]) -> str:
    """Exact quantity scope identity; metadata timestamps do not alter stock scope."""
    rows = sorted(({key: row[key] for key in ('nm_id', 'is_active', 'is_hidden')}
                   for row in scope['identities']), key=lambda row: row['nm_id'] or 0)
    return 'sha256:' + hashlib.sha256(json.dumps(
        rows, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def read_stock_catalog_scope(conn: sqlite3.Connection, *, include_candidates=False) -> dict[str, Any]:
    """Read the current catalog afresh; absent/ambiguous identities stay explicit."""
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (NOMENCLATURE_TABLE,),
    ).fetchone() is None:
        raise StockCatalogScopeError("stock_nomenclature_unavailable")
    from packages.application.sku_catalog import read_catalog_snapshot
    snapshot = read_catalog_snapshot(conn)
    return snapshot_stock_scope(snapshot.version, snapshot.items, include_candidates=include_candidates)


def snapshot_stock_scope(version, rows, *, include_candidates):
    """Build the same stock request from a catalog already pinned by the cycle."""
    items = [row for row in rows if row.get("is_active") or row.get("is_hidden")]
    if include_candidates:
        # Query-only expansion. Physical warehouse ownership and activation
        # continue to use the default stock scope.
        items.extend(row for row in rows if row.get("nm_id") is not None
                     and not row.get("is_active") and not row.get("is_hidden"))
    items.sort(key=lambda row: row["item_id"])
    identities = []
    invalid = []
    by_nm: dict[int, list[str]] = {}
    for item in items:
        nm = item.get("nm_id")
        if not isinstance(nm, int) or isinstance(nm, bool) or nm <= 0:
            invalid.append(str(item["item_id"]))
        else:
            by_nm.setdefault(nm, []).append(str(item["item_id"]))
        identities.append({
            "item_id": str(item["item_id"]), "nm_id": nm,
            "is_active": bool(item["is_active"]), "is_hidden": bool(item["is_hidden"]),
            "updated_at": str(item.get("updated_at") or ""),
            "reason": "retained_hidden" if item["is_hidden"] else "main_nomenclature",
        })
    duplicates = sorted(nm for nm, owners in by_nm.items() if len(owners) != 1)
    policy = "nomenclature_reporting_candidates_v1" if include_candidates else SCOPE_POLICY
    material = {"policy": policy, "items": identities}
    digest = "sha256:" + hashlib.sha256(json.dumps(
        material, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode()).hexdigest()
    return {
        "catalog_version": version, "policy": policy, "complete": bool(items) and not invalid and not duplicates,
        "nm_ids": sorted(by_nm), "items": items, "identities": identities,
        "scope_digest": digest,
        "main_count": sum(not row["is_hidden"] for row in identities),
        "retained_hidden_count": sum(row["is_hidden"] for row in identities),
        "invalid_identity_item_ids": invalid, "duplicate_nm_ids": duplicates,
    }


def load_stock_catalog_scope(db_path: Path, *, include_candidates=False) -> dict[str, Any]:
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        conn.execute("PRAGMA query_only=ON")
        return read_stock_catalog_scope(conn, include_candidates=include_candidates)
    finally:
        conn.close()


def require_stock_catalog_scope(db_path: Path, *, include_candidates=False) -> dict[str, Any]:
    scope = load_stock_catalog_scope(db_path, include_candidates=include_candidates)
    if not scope["complete"]:
        raise StockCatalogScopeError(
            "stock_nomenclature_scope_incomplete: "
            f"invalid_items={scope['invalid_identity_item_ids']}; "
            f"duplicate_nm_ids={scope['duplicate_nm_ids']}"
        )
    return scope
