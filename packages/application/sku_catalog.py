"""The nomenclature owns SKU identity and the dated decisions made by its operator."""
from dataclasses import dataclass
from datetime import date, datetime
import hashlib
import json
import sqlite3

ITEMS = "sheet_vitrina_v1_nomenclature_items"
GROUPS = "sheet_vitrina_v1_sku_groups"
RULES = ("stock_or_order", "always", "never")


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def source_revision_row(value):
    """The additive migration must preserve exact pre-migration row receipts."""
    if isinstance(value, dict):
        if "item_id" in value and value.get("catalog_settings_json") == "{}":
            return {k: v for k, v in value.items() if k != "catalog_settings_json"}
        if "group_key" in value and "aliases_json" in value:
            defaults = {"visible_on_site": 1, "is_deleted": 0}
            return {k: v for k, v in value.items() if k not in defaults or v != defaults[k]}
    return value


def business_day(value):
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("catalog business date must be YYYY-MM-DD")
    return value


def public_settings(row):
    settings = json.loads(row.get("catalog_settings_json") or "{}")
    return {
        "visible_in_table": settings.get("visible_in_table", not row.get("is_hidden", False)),
        "tags": settings.get("tags", []),
        "assortment_history": settings.get("assortment_history", []),
    }


def settings_patch(payload):
    patch = {}
    if "visible_in_table" in payload:
        flag = payload["visible_in_table"]
        if type(flag) is not bool:
            raise ValueError("visible_in_table must be boolean")
        patch["visible_in_table"] = flag
    if "tags" in payload:
        values = payload["tags"]
        if not isinstance(values, list) or any(not isinstance(tag, str) or not tag.strip() for tag in values):
            raise ValueError("tags must be a list of non-empty strings")
        patch["tags"] = list(dict.fromkeys(tag.strip() for tag in values))
    if "assortment_change" in payload:
        change = payload["assortment_change"]
        if not isinstance(change, dict) or set(change) - {"effective_date", "in_assortment", "completeness_rule"}:
            raise ValueError("invalid assortment_change fields")
        day = business_day(change.get("effective_date"))
        event = {"effective_date": day}
        if "in_assortment" in change:
            flag = change["in_assortment"]
            if flag is not None and type(flag) is not bool:
                raise ValueError("in_assortment must be boolean or null")
            event["in_assortment"] = flag
        if "completeness_rule" in change:
            rule = change["completeness_rule"]
            if rule is not None and rule not in RULES:
                raise ValueError("unknown completeness_rule")
            event["completeness_rule"] = rule
        if len(event) == 1:
            raise ValueError("assortment_change requires an explicit decision")
        patch["assortment_change"] = event
    return patch


def merge_settings(previous, patch, *, hidden):
    """Merge one accepted command inside the source transaction; keep future decisions."""
    result = json.loads(previous.get("catalog_settings_json") or "{}")
    patch = dict(patch)
    if previous and bool(previous["is_hidden"]) != bool(hidden):
        result.setdefault("visible_in_table", not bool(previous["is_hidden"]))
    change = patch.pop("assortment_change", None)
    changes = patch.pop("imported_changes", [])
    if change is not None:
        changes.append(change)
    if changes:
        events = {event["effective_date"]: dict(event) for event in result.get("assortment_history", [])}
        for event in changes:
            events.setdefault(event["effective_date"], {}).update(event)
        result["assortment_history"] = [events[day] for day in sorted(events)]
    result.update(patch)
    return _json(result)


def _rows(conn, table, *, required):
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'", (table,)).fetchone()
    if not exists:
        if required:
            raise ValueError("sku_catalog_unavailable")
        return []
    cursor = conn.execute("SELECT * FROM " + table)
    fields = [field[0] for field in cursor.description]
    return [dict(zip(fields, row)) for row in cursor]


@dataclass(frozen=True)
class CatalogSnapshot:
    version: str
    items: tuple
    groups: tuple

    @staticmethod
    def settings_on(item, business_date):
        day = business_day(business_date)
        settings = {"in_assortment": None, "completeness_rule": None}
        for event in item["assortment_history"]:
            if event["effective_date"] > day:
                break
            settings.update({key: event[key] for key in settings if key in event})
        return settings

    def select(self, purpose, business_date=None):
        if purpose == "full":
            return self.items
        if purpose == "visible":
            hidden_groups = {g["group_key"] for g in self.groups if not g.get("visible_on_site", 1)}
            return tuple(r for r in self.items if r["visible_in_table"] and r.get("product_type") not in hidden_groups)
        if purpose == "stock":
            return tuple(r for r in self.items if r.get("is_active") or r.get("is_hidden"))
        if purpose in {"working", "unresolved"}:
            day = business_day(business_date)
            desired = True if purpose == "working" else None
            return tuple(r for r in self.items if self.settings_on(r, day)["in_assortment"] is desired)
        raise ValueError("unknown catalog purpose: " + str(purpose))


def read_catalog_snapshot(conn: sqlite3.Connection):
    """Read rows and groups from one SQLite version, including on a borrowed transaction."""
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    try:
        raw = _rows(conn, ITEMS, required=True)
        groups = _rows(conn, GROUPS, required=False)
    finally:
        if own:
            conn.rollback()
    groups.sort(key=lambda g: (g.get("display_order", 0), g["group_key"]))
    rank = {g["group_key"]: i for i, g in enumerate(groups)}
    rows = [{**row, **public_settings(row)} for row in raw]
    rows.sort(key=lambda r: (rank.get(r.get("product_type"), len(rank)),
                             r.get("nomenclature_name") or "", r.get("nm_id") or 0, r.get("item_id") or ""))
    version = hashlib.sha256(_json({"items": rows, "groups": groups}).encode()).hexdigest()
    return CatalogSnapshot("sha256:" + version, tuple(rows), tuple(groups))


def validate_new_wb_identities(conn, items, before):
    """Reject newly introduced collisions under the caller's source write transaction."""
    targets = {row["item_id"]: row for row in items}
    changed_ids = {
        row["nm_id"] for key, row in targets.items()
        if row["nm_id"] is not None and (key not in before or before[key]["nm_id"] != row["nm_id"])
    }
    if not changed_ids:
        return
    owners = {nm: {} for nm in changed_ids}
    for key, nm, active, hidden in conn.execute(
        f"SELECT item_id,nm_id,is_active,is_hidden FROM {ITEMS} WHERE nm_id IS NOT NULL"
    ):
        if nm in owners and key not in targets:
            owners[nm][key] = bool(active and not hidden)
    for key, row in targets.items():
        if row["nm_id"] in owners:
            owners[row["nm_id"]][key] = bool(row["is_active"] and not row["is_hidden"])
    for nm, stock_managed in owners.items():
        if len(stock_managed) < 2:
            continue
        message = f"wb_card_identity_conflict: {nm}, items " + ", ".join(sorted(stock_managed))
        if sum(stock_managed.values()) > 1:
            from packages.application.ff_pool_dense_fbs import DenseFbsError
            raise DenseFbsError("active_nomenclature_ambiguous", message, details={"nm_id": nm})
        raise ValueError(message)


def identity_tokens(row):
    """WB IDs, all barcodes, seller codes and historical aliases for one canonical item."""
    tokens = {str(row.get(key) or "").strip().casefold()
              for key in ("item_id", "nm_id", "our_sku", "vendor_code", "barcode", "match_key", "nomenclature_name")}
    for key in ("barcodes_json", "aliases_json"):
        tokens.update(str(v).strip().casefold() for v in json.loads(row.get(key) or "[]"))
    return tokens - {""}


def sku_rows(snapshot, purpose="full", business_date=None):
    labels = {g["group_key"]: g["label"] for g in snapshot.groups}
    seen = set()
    result = []
    for index, row in enumerate(snapshot.select(purpose, business_date), 1):
        nm = row.get("nm_id")
        if not nm:
            continue  # A local-only accounting entry has no WB identity.
        if nm in seen:
            raise ValueError(f"catalog has multiple items for nm_id {nm}")
        seen.add(nm)
        result.append({"nm_id": nm, "item_id": row["item_id"],
                       "display_name": row.get("nomenclature_name") or str(nm),
                       "group_name": labels.get(row.get("product_type"), row.get("product_type") or ""),
                       "enabled": bool(row.get("is_active")), "is_hidden": bool(row.get("is_hidden")),
                       "display_order": index, "our_sku": row.get("our_sku") or "",
                       "barcode": row.get("barcode") or "", "catalog_version": snapshot.version})
    return result


def catalog_read_mode():
    import os
    mode = os.environ.get("WBC_SKU_CATALOG_CYCLE_MODE", "shadow")
    if mode not in {"legacy", "shadow", "unified"}:
        raise ValueError("invalid WBC_SKU_CATALOG_CYCLE_MODE")
    return mode


def unified_readers():
    return catalog_read_mode() == "unified"


def load_sku_rows(runtime, purpose, day=None):
    from packages.application.ready_publication import readonly
    with readonly(runtime.db_path) as conn:
        snapshot = read_catalog_snapshot(conn)
    if purpose == "working":
        unresolved = [row for row in snapshot.select("unresolved", day) if row.get("nm_id")]
        if unresolved:
            raise ValueError("Не подтверждён ассортимент на " + business_day(day) + ": "
                             + ", ".join(str(r.get("nm_id") or r["item_id"]) for r in unresolved))
    return sku_rows(snapshot, purpose, day)
