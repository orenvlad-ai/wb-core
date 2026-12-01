"""Seed legacy redactions from the checkpoint of the registry's active good warehouse version."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

from packages.application.warehouse_recovery_policy import (
    CHECKPOINT_DIRNAME, CONTRACT_NAME, MANIFEST_SUFFIX, WarehouseRecoveryRegistry,
    _connect_readonly, _sha256_file, _table_exists,
)
from packages.application.wb_goods_identity import (
    CONFIRMATIONS, _timestamp, goods_hash, has_redacted_id, previous_confirmations, resolved_goods,
)


_SUPPLIES = "sheet_vitrina_v1_wb_supplies"
_COLUMNS = "supply_id, wb_supply_id, cache_key, preorder_id, normalized_row_json, raw_goods_json, raw_goods_hash, last_enriched_at"
_REGISTRY_TABLES = ("warehouse_functional_active", "warehouse_functional_versions", "recovery_artifacts", "recovery_operations")


def _active_checkpoint(conn):
    if not all(_table_exists(conn, "sheet_vitrina_v1_"+name) for name in _REGISTRY_TABLES):
        return None
    rows = conn.execute("""
        SELECT op.operation_id, op.plan_fingerprint, op.source_digest,
               ck.path, ck.digest, ck.size_bytes, mf.path AS manifest_path, mf.digest AS manifest_digest
          FROM sheet_vitrina_v1_warehouse_functional_active a
          JOIN sheet_vitrina_v1_warehouse_functional_versions v ON v.version_id=a.version_id
          JOIN sheet_vitrina_v1_recovery_operations op ON op.plan_fingerprint=v.plan_fingerprint AND op.source_digest=v.local_source_digest
          JOIN sheet_vitrina_v1_recovery_artifacts ck ON ck.operation_id=op.operation_id
          JOIN sheet_vitrina_v1_recovery_artifacts mf ON mf.operation_id=op.operation_id
         WHERE a.slot=1 AND v.status='good' AND op.tier='T2' AND op.lifecycle_state='retained'
           AND op.operation_kind='hourly_warehouse_sync'
           AND ck.artifact_kind='domain_checkpoint' AND ck.state='verified' AND ck.digest=op.checkpoint_digest
           AND mf.artifact_kind='manifest' AND mf.state='verified'
    """).fetchall()
    return dict(rows[0]) if len(rows) == 1 else None


def _read_confirmations(runtime, source, candidates):
    registry = WarehouseRecoveryRegistry(runtime_dir=runtime.runtime_dir, db_path=runtime.db_path)
    operation = source["operation_id"]
    checkpoint = Path(source["path"])
    manifest_path = Path(source["manifest_path"])
    if (not re.fullmatch(r"recovery_[0-9a-f]{32}", operation) or not checkpoint.is_file() or checkpoint.resolve() != checkpoint
            or checkpoint not in (base/CHECKPOINT_DIRNAME/(operation+".sqlite3") for base in registry.recovery_roots)
            or manifest_path != Path(str(checkpoint)+MANIFEST_SUFFIX) or manifest_path.resolve() != manifest_path):
        raise ValueError("WB goods identity checkpoint has an unexpected path")
    original_stat = checkpoint.stat()
    if (original_stat.st_size != source["size_bytes"] or _sha256_file(manifest_path) != source["manifest_digest"]
            or _sha256_file(checkpoint) != source["digest"]):
        raise ValueError("WB goods identity checkpoint digest mismatch")
    manifest = json.loads(manifest_path.read_bytes())
    expected = {k: source[k] for k in ("operation_id", "plan_fingerprint", "source_digest")}
    if (not all(manifest.get(k) == value for k, value in expected.items()) or manifest.get("contract_name") != CONTRACT_NAME
            or manifest.get("tier") != "T2" or manifest.get("checkpoint_sha256") != source["digest"]
            or manifest.get("checkpoint_size_bytes") != original_stat.st_size or manifest.get("checkpoint_path") != str(checkpoint)):
        raise ValueError("WB goods identity checkpoint manifest mismatch")
    updates = []
    provenance = {"operation_id": operation, "sha256": source["digest"]}
    with closing(sqlite3.connect(checkpoint.as_uri()+"?mode=ro&immutable=1", uri=True)) as archive:
        archive.row_factory = sqlite3.Row
        archive.execute("PRAGMA query_only=ON")
        metadata = archive.execute("SELECT * FROM recovery_checkpoint_metadata").fetchall()
        if (len(metadata) != 1 or metadata[0]["contract_name"] != CONTRACT_NAME
                or not all(metadata[0][k] == value for k, value in expected.items())
                or json.loads(metadata[0]["source_watermarks_json"]) != manifest.get("source_watermarks")):
            raise ValueError("WB goods identity checkpoint metadata mismatch")
        for current, goods in candidates:
            previous = archive.execute(f"SELECT {_COLUMNS} FROM {_SUPPLIES} WHERE supply_id=?", (current["supply_id"],)).fetchone()
            captured_at = _timestamp(metadata[0]["created_at"])
            current_at = _timestamp(current["last_enriched_at"])
            previous_at = _timestamp(previous["last_enriched_at"]) if previous else None
            confirmation = None
            if previous_at and captured_at and current_at and previous_at <= captured_at <= current_at:
                confirmation = previous_confirmations(current, goods, dict(previous), checkpoint=provenance)
            if confirmation:
                normalized = json.loads(current["normalized_row_json"])
                normalized[CONFIRMATIONS] = confirmation
                updates.append((current, normalized, len(confirmation["lines"])))
    stat = checkpoint.stat()
    if (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns) != (
            original_stat.st_dev, original_stat.st_ino, original_stat.st_size, original_stat.st_mtime_ns):
        raise ValueError("WB goods identity checkpoint changed during verification")
    return updates


def _redacted_supplies(conn, supply_ids=()):
    where = "raw_goods_json IS NOT NULL"
    if supply_ids:
        where += " AND supply_id IN (SELECT value FROM json_each(?))"
    args = (json.dumps(sorted(supply_ids)),) if supply_ids else ()
    for row in conn.execute(f"SELECT {_COLUMNS} FROM {_SUPPLIES} WHERE {where} ORDER BY supply_id", args):
        goods = json.loads(row["raw_goods_json"])
        if has_redacted_id(goods):
            yield dict(row), goods


def validate_cached_goods_identities(runtime):
    with _connect_readonly(runtime.db_path) as conn:
        for row, goods in _redacted_supplies(conn):
            resolved_goods(row, goods, strict=True)


def recover_legacy_goods_identities(runtime, *, supply_ids=()):
    """Seed only proven legacy lines. The subsequent official refresh may restore missing IDs."""
    from packages.application.registry_upload_db_backed_runtime import _connect
    if not Path(runtime.db_path).is_file():
        return {}
    with _connect_readonly(runtime.db_path) as conn:
        conn.execute("BEGIN")
        if not _table_exists(conn, _SUPPLIES):
            return {}
        candidates = []
        for row, goods in _redacted_supplies(conn, supply_ids):
            if CONFIRMATIONS not in json.loads(row["normalized_row_json"]):
                if goods_hash(goods) != row["raw_goods_hash"]:
                    raise ValueError(f"WB supply {row['supply_id']} raw goods digest mismatch")
                candidates.append((row, goods))
        if not candidates:
            return {}
        source = _active_checkpoint(conn)
    if source is None:
        return {}
    updates = _read_confirmations(runtime, source, candidates)
    if not updates:
        return {}
    with closing(_connect(runtime.db_path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if source != _active_checkpoint(conn):
            raise ValueError("active warehouse checkpoint changed during WB goods identity recovery")
        for current, normalized, _ in updates:
            cursor = conn.execute(f"""UPDATE {_SUPPLIES} SET normalized_row_json=?
                WHERE supply_id=? AND wb_supply_id=? AND cache_key=? AND preorder_id IS ?
                AND normalized_row_json=? AND raw_goods_json=? AND raw_goods_hash=? AND last_enriched_at IS ?""",
                (json.dumps(normalized, ensure_ascii=False), *(current[k] for k in (
                    "supply_id", "wb_supply_id", "cache_key", "preorder_id", "normalized_row_json",
                    "raw_goods_json", "raw_goods_hash", "last_enriched_at"))))
            if cursor.rowcount != 1:
                raise ValueError(f"WB supply {current['supply_id']} changed during goods identity recovery")
    return {"checkpoint_operation": source["operation_id"], "checkpoint_sha256": source["digest"],
            "supplies": len(updates), "confirmed_lines": sum(count for _, _, count in updates)}


def prepare_cache_write(runtime, rows):
    # Lazy detail, complete backfill and the cache re-normalizer use the same writers.
    candidates = {row["supply_id"] for row in rows if row.get("supply_id")
                  and (row.get("raw_goods") is None or has_redacted_id(row["raw_goods"]))}
    if candidates:
        recover_legacy_goods_identities(runtime, supply_ids=candidates)
