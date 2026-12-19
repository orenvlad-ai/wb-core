#!/usr/bin/env python3
"""Add bank-statement source links without retiring any existing attachments."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Mapping
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.application.registry_upload_db_backed_runtime import (  # noqa: E402
    RegistryUploadDbBackedRuntime,
    _ensure_schema,
)
from packages.application.storage_registry import (  # noqa: E402
    MONOLITH_FILENAME,
    StoreRegistry,
    generation_pin,
)


CONTRACT = "supplier_financial_source_migration_v1"
MANIFEST_FILENAME = f"{CONTRACT}.json"
# An operational generation does not prove absence of consumers in other
# generations or archives. Deployment must never sweep files or quarantine.
ORPHAN_LIFECYCLE = {
    "contract_name": "supplier_financial_orphan_lifecycle_v1",
    "status": "disabled",
    "quarantined": [],
    "expired_deleted": [],
}


def _now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _canonical(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _fingerprint(value: Any) -> str:
    return "sha256:" + hashlib.sha256(
        _canonical(value).encode("utf-8")
    ).hexdigest()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_owned_path(runtime_dir: Path, value: str) -> Path:
    root = runtime_dir.resolve()
    raw = Path(str(value or ""))
    path = raw if raw.is_absolute() else root / raw
    if (path.resolve() != path or path.is_symlink()
            or not any(path.is_relative_to(root / tree) for tree in (
                "supplier_financial_documents", "supplier_financial_sources/sha256"))):
        raise ValueError("invalid financial source path")
    return path


def initialize_pristine_store(runtime_dir: Path) -> None:
    """Only the first quiesced activation can bootstrap a completely empty root."""
    with generation_pin(runtime_dir):
        # Check before the isolated autoanswers store is created. Any previous
        # runtime evidence (including an empty generation folder) rules it out.
        for entry in runtime_dir.iterdir():
            if (entry.name not in {MONOLITH_FILENAME, ".wb_autoanswers_schema.lock",
                                   ".storage-generation.lock"}
                    or entry.is_symlink() or not entry.is_file() or entry.stat().st_size):
                return
        registry = StoreRegistry(runtime_dir)
        manifest = registry.load()
        if not manifest.implicit:
            raise ValueError("unexpected storage generation at registry initialization")
        with registry.session("operational", mode="rw", manifest=manifest, operation=CONTRACT) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                raise ValueError("registry appeared during initialization")
            _ensure_schema(conn)


def build_plan(runtime_dir: Path) -> dict[str, Any]:
    registry = StoreRegistry(runtime_dir)
    if registry.manifest_path.is_symlink():
        raise ValueError("invalid storage manifest path")
    manifest = registry.load(require_files=True)
    if manifest.state not in {"monolith", "cutover"}:
        raise ValueError("financial source migration requires an unambiguous operational store")
    generations = registry.runtime_dir / "generations"
    if manifest.implicit and generations.exists() and any(generations.iterdir()):
        raise ValueError("storage manifest missing with split generations present")
    database = registry.resolve("operational", manifest=manifest)
    if database != registry.runtime_dir / manifest.operational.relative_path:
        raise ValueError("operational store path is indirect")
    identity = database.stat()
    if manifest.state == "cutover":
        retained = registry.runtime_dir / MONOLITH_FILENAME
        if (database.samefile(registry.resolve("finance_raw", manifest=manifest))
                or (retained.exists() and database.samefile(retained))):
            raise ValueError("operational store aliases another generation")
    with registry.session("operational", mode="ro", manifest=manifest,
                          operation=CONTRACT, timeout_ms=30_000) as conn:
        conn.execute("BEGIN")
        if not conn.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
                               AND name='sheet_vitrina_v1_supplier_financial_documents'""").fetchone():
            raise ValueError("financial document store is not initialized")
        rows = conn.execute(
            """
            SELECT document_id,file_sha256,stored_file_path
            FROM sheet_vitrina_v1_supplier_financial_documents
            WHERE document_type='bank_fee_statement'
            ORDER BY file_sha256,document_id
            """
        ).fetchall()
        # A pre-migration store can lack the bank source index. If present,
        # its references must agree with the files the migration would bind.
        indexed = None
        if conn.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
                           AND name='sheet_vitrina_v1_supplier_financial_sources'""").fetchone():
            indexed = dict(conn.execute(
                "SELECT source_sha256,stored_file_path FROM sheet_vitrina_v1_supplier_financial_sources"
            ))
        marker = None
        if conn.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
                           AND name='sheet_vitrina_v1_supplier_financial_source_migrations'""").fetchone():
            marker = conn.execute(
                """SELECT applied_at,manifest_sha256 FROM sheet_vitrina_v1_supplier_financial_source_migrations
                   WHERE contract_version=?""", (CONTRACT,)
            ).fetchone()
    grouped: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        if (not re.fullmatch(r"[0-9a-f]{64}", str(row["file_sha256"] or ""))
                or not str(row["document_id"] or "").strip() or not row["stored_file_path"]):
            raise ValueError("bank statement source identity is incomplete")
        grouped.setdefault(str(row["file_sha256"]), []).append(
            {
                "document_id": str(row["document_id"]),
                "stored_file_path": str(row["stored_file_path"]),
            }
        )
    groups: list[dict[str, Any]] = []
    for source_sha256, documents in sorted(grouped.items()):
        old_paths = [
            _resolve_owned_path(runtime_dir, item["stored_file_path"])
            for item in documents
        ]
        target = _resolve_owned_path(
            runtime_dir,
            f"supplier_financial_sources/sha256/{source_sha256[:2]}/{source_sha256}/source.pdf",
        )
        paths = dict.fromkeys(old_paths)
        if target.exists():
            paths[target] = None
        for path in paths:
            if not path.is_file():
                raise ValueError(f"bank statement source file is missing for {source_sha256}")
            if _sha256(path) != source_sha256:
                raise ValueError(
                    f"bank statement source hash mismatch for {source_sha256}"
                )
        if indexed is not None and source_sha256 in indexed:
            source = _resolve_owned_path(runtime_dir, indexed[source_sha256])
            if source not in paths:
                raise ValueError("bank statement source path disagreement")
        elif indexed is not None or target in old_paths:
            raise ValueError("bank statement source index is missing")
        groups.append(
            {
                "source_sha256": source_sha256,
                "source_size_bytes": old_paths[0].stat().st_size,
                "source_path": str(old_paths[0].relative_to(runtime_dir.resolve())),
                "target_path": str(target.relative_to(runtime_dir.resolve())),
                "documents": documents,
            }
        )
    if (registry.load(require_files=True) != manifest
            or not os.path.samestat(identity, database.stat())):
        raise ValueError("operational store changed during financial source validation")
    semantic = {
        "contract_name": CONTRACT,
        "groups": groups,
        "operational_identity": [manifest.manifest_sha256, identity.st_dev, identity.st_ino],
        "previous_marker": list(marker) if marker else None,
        "source_index": {sha: indexed[sha] for sha in grouped} if indexed is not None else None,
    }
    return {**semantic, "plan_fingerprint": _fingerprint(semantic)}


def _database_state(plan: Mapping[str, Any]) -> dict[str, Any]:
    # Legacy stores without an index are upgraded by _ensure_schema using
    # MAX(stored_file_path) for each source before starting the transaction.
    return {
        "identity": plan["operational_identity"],
        "marker": plan["previous_marker"],
        "documents": {doc["document_id"]: (group["source_sha256"], doc["stored_file_path"])
                      for group in plan["groups"] for doc in group["documents"]},
        "index": plan["source_index"] if plan["source_index"] is not None else {
            group["source_sha256"]: max(doc["stored_file_path"] for doc in group["documents"])
            for group in plan["groups"]},
    }


def _only_legacy_index_created(plan: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    # A failed first attempt can have finished schema initialization only.
    # Allow exactly its deterministic backfill, preserving all other evidence.
    return ("source_index" in plan and plan["source_index"] is None
            and {**plan, "source_index": _database_state(plan)["index"],
                 "plan_fingerprint": current["plan_fingerprint"]} == current)


def _write_private_json(path: Path, payload: Mapping[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    descriptor = os.open(
        temporary,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
        0o600,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(_canonical(dict(payload)) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def _migration_lock(runtime_dir: Path) -> Any:
    lock_path = runtime_dir / ".supplier_financial_source_migration.lock"
    with lock_path.open("a+b") as handle:
        os.chmod(lock_path, 0o600)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _previous_manifest(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError("invalid financial source migration manifest path")
    if not path.exists():
        return {}
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("plan"), dict):
        raise ValueError("invalid financial source migration manifest")
    plan = manifest["plan"]
    semantic = {key: value for key, value in plan.items() if key != "plan_fingerprint"}
    if (manifest.get("contract_name") != CONTRACT or plan.get("contract_name") != CONTRACT
            or manifest.get("status") not in {"prepared", "applied", "rolled_back"}
            or not isinstance(plan.get("groups"), list)
            or plan.get("plan_fingerprint") != _fingerprint(semantic)
            or (manifest["status"] != "rolled_back"
                and manifest.get("plan_fingerprint") != plan["plan_fingerprint"])):
        raise ValueError("invalid financial source migration manifest")
    return manifest


def _matches_migrated_plan(plan: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    expected = [
        {**group, "source_path": group["target_path"],
         "documents": [{**doc, "stored_file_path": group["target_path"]}
                       for doc in group["documents"]]}
        for group in plan["groups"]
    ]
    return (plan.get("operational_identity") == current["operational_identity"]
            and current["groups"] == expected)


def _confirmed_commit(runtime_dir: Path, fingerprint: str) -> str:
    with StoreRegistry(runtime_dir).session("operational", mode="ro", operation=CONTRACT) as conn:
        saved = conn.execute(
            """SELECT applied_at,manifest_sha256
               FROM sheet_vitrina_v1_supplier_financial_source_migrations
               WHERE contract_version=?""", (CONTRACT,)
        ).fetchone()
    if not saved or not saved["applied_at"] or saved["manifest_sha256"] != fingerprint:
        raise ValueError("financial source migration commit not confirmed")
    return saved["applied_at"]


def _applied(runtime_dir: Path, prepared: dict[str, Any], applied_at: str,
             readback: dict[str, Any]) -> dict[str, Any]:
    result = {
        **prepared,
        "status": "applied",
        "applied_at": applied_at,
        "removed_legacy_paths": [],
        "orphan_lifecycle": ORPHAN_LIFECYCLE,
        "readback": readback,
        "rollback": (
            "python3 apps/supplier_financial_source_migration.py rollback "
            f"--runtime-dir {runtime_dir}"
        ),
    }
    _write_private_json(runtime_dir / MANIFEST_FILENAME, result)
    return result


def apply(runtime_dir: Path) -> dict[str, Any]:
    manifest_path = runtime_dir / MANIFEST_FILENAME
    current = build_plan(runtime_dir)
    existing = _previous_manifest(manifest_path)
    if "rollback_pending" in existing:
        raise ValueError("financial source rollback requires explicit completion")
    prepared_before = existing.get("status") == "prepared"
    if (prepared_before and existing["plan"] != current
            and not _only_legacy_index_created(existing["plan"], current)):
        # After an interruption between SQLite commit and receipt publication,
        # finish the receipt only. Never replay an uncertain database write.
        if not _matches_migrated_plan(existing["plan"], current):
            raise ValueError("prepared financial source migration plan changed")
        applied_at = _confirmed_commit(runtime_dir, existing["plan_fingerprint"])
        return _applied(runtime_dir, existing, applied_at, {
            "contract_version": CONTRACT, "readback_confirmed": True,
            "groups": [{"file_sha256": g["source_sha256"], "path_count": 1,
                        "stored_file_path": g["target_path"], "document_count": len(g["documents"])}
                       for g in current["groups"]],
        })
    if all(doc["stored_file_path"] == group["target_path"]
           for group in current["groups"] for doc in group["documents"]):
        # Read back the active generation. Never replay an old migration's
        # counts, receipt, or quarantine report as a result of this deployment.
        applied = (existing.get("status") == "applied"
                   and _matches_migrated_plan(existing["plan"], current))
        if applied and _confirmed_commit(runtime_dir, existing["plan_fingerprint"]) != existing.get("applied_at"):
            raise ValueError("financial source migration commit timestamp disagreement")
        return {
            "contract_name": CONTRACT,
            "status": "already_applied" if applied else "not_required",
            "idempotent": True,
            "group_count": len(current["groups"]),
            "document_count": sum(len(group["documents"]) for group in current["groups"]),
            "plan_fingerprint": current["plan_fingerprint"],
            "removed_legacy_paths": [],
            "orphan_lifecycle": ORPHAN_LIFECYCLE,
        }
    plan = current
    prepared: list[dict[str, Any]] = []
    missing = {runtime_dir.resolve() / g["target_path"]: g["source_sha256"] for g in plan["groups"]
               if not (runtime_dir / g["target_path"]).exists()}
    if missing:
        with StoreRegistry(runtime_dir).session("operational", mode="ro", operation=CONTRACT) as conn:
            _check_link_consumers(runtime_dir, conn, missing)
    for group in plan["groups"]:
        source = _resolve_owned_path(runtime_dir, str(group["source_path"]))
        target = _resolve_owned_path(runtime_dir, str(group["target_path"]))
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not target.is_file():
            # Publish by no-replace hard link. Original paths may still
            # serve CNY documents or a retained database generation.
            os.link(source, target)
            _fsync_directory(target.parent)
        if (
            _sha256(target) != str(group["source_sha256"])
            or target.stat().st_size != int(group["source_size_bytes"])
        ):
            raise ValueError("content-addressed source readback failed")
        prepared.append(
            {
                "source_sha256": str(group["source_sha256"]),
                "target_path": str(group["target_path"]),
                "inode": int(target.stat().st_ino),
            }
        )
    prepared_at = existing["prepared_at"] if prepared_before else _now()
    prepared_manifest = {
        "contract_name": CONTRACT,
        "status": "prepared",
        "prepared_at": prepared_at,
        "plan_fingerprint": plan["plan_fingerprint"],
        "group_count": len(plan["groups"]),
        "document_count": sum(
            len(group["documents"]) for group in plan["groups"]
        ),
        "prepared": prepared,
        "plan": plan,
    }
    _write_private_json(manifest_path, prepared_manifest)
    if build_plan(runtime_dir) != plan:
        raise ValueError("bank statement sources changed during preparation")
    runtime = RegistryUploadDbBackedRuntime(runtime_dir=runtime_dir)
    applied_at = _now()
    readback = runtime.migrate_supplier_financial_source_paths(
        contract_version=CONTRACT,
        applied_at=applied_at,
        manifest_sha256=str(plan["plan_fingerprint"]),
        source_paths={
            str(group["source_sha256"]): str(group["target_path"])
            for group in plan["groups"]
        },
        result={"plan_fingerprint": plan["plan_fingerprint"]},
        expected_state=_database_state(plan),
    )
    if (not readback["readback_confirmed"]
            or not _matches_migrated_plan(plan, build_plan(runtime_dir))
            or _confirmed_commit(runtime_dir, plan["plan_fingerprint"]) != applied_at):
        raise ValueError("financial source database readback failed")
    return _applied(runtime_dir, prepared_manifest, applied_at, readback)


def _check_link_consumers(runtime_dir: Path, conn: sqlite3.Connection, links: Mapping[Path, str]) -> None:
    """A previously absent file must not become a different document's download."""
    if not links:
        return
    root = runtime_dir.resolve()
    for table, digest in (("sheet_vitrina_v1_supplier_financial_documents", "file_sha256"),
                          ("sheet_vitrina_v1_supplier_financial_sources", "source_sha256"),
                          ("sheet_vitrina_v1_cny_documents", "file_sha256")):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            continue
        for path, sha in conn.execute(f"SELECT stored_file_path,{digest} FROM {table} WHERE stored_file_path<>''"):
            expected = links.get((root / str(path).strip()).resolve())
            if expected and sha != expected:
                raise ValueError("conflicting financial source reference")


def rollback(runtime_dir: Path) -> dict[str, Any]:
    manifest_path = runtime_dir / MANIFEST_FILENAME
    manifest = _previous_manifest(manifest_path)
    if (manifest.get("status") != "applied"
            or (manifest.get("readback") or {}).get("readback_confirmed") is not True):
        raise ValueError("financial source rollback requires a confirmed applied plan")
    plan = manifest["plan"]
    current = build_plan(runtime_dir)
    identity = current["operational_identity"]
    if plan.get("operational_identity", identity) != identity or manifest.get("rollback_pending", identity) != identity:
        raise ValueError("financial source rollback generation changed")
    original = {doc["document_id"]: (group["source_sha256"], doc["stored_file_path"])
                for group in plan["groups"] for doc in group["documents"]}
    canonical = {group["source_sha256"]: group["target_path"] for group in plan["groups"]}
    if not original or len(original) != manifest.get("document_count"):
        raise ValueError("financial source rollback document count disagreement")
    if "rollback_pending" not in manifest or current["previous_marker"] is not None:
        # A pre-generation receipt is usable only with this exact active commit
        # and the complete post-migration set, including IDs, SHA and paths.
        if (not _matches_migrated_plan({"operational_identity": identity, **plan}, current)
                or current["source_index"] != canonical
                or current["previous_marker"] != [manifest.get("applied_at"), plan["plan_fingerprint"]]):
            raise ValueError("financial source rollback documents or commit changed")
        missing: dict[Path, str] = {}
        for digest, old in original.values():
            old_path = _resolve_owned_path(runtime_dir, old)
            if old_path.exists():
                if not old_path.is_file() or _sha256(old_path) != digest:
                    raise ValueError("legacy financial source changed before rollback")
            elif (old not in manifest.get("removed_legacy_paths", [])
                  or not old_path.is_relative_to(runtime_dir.resolve() / "supplier_financial_documents")
                  or missing.setdefault(old_path, digest) != digest):
                raise ValueError("unconfirmed legacy source restoration")

        def prepare_files(conn: sqlite3.Connection) -> None:
            # Invoked only after the same snapshot is proved under BEGIN IMMEDIATE.
            _check_link_consumers(runtime_dir, conn, missing)
            _write_private_json(manifest_path, {**manifest, "rollback_pending": identity})
            for old_path, digest in missing.items():
                target = _resolve_owned_path(runtime_dir, canonical[digest])
                old_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.link(target, old_path)
                _fsync_directory(old_path.parent)
                if _sha256(old_path) != digest:
                    raise ValueError("restored financial source changed before rollback")

        RegistryUploadDbBackedRuntime(runtime_dir=runtime_dir).restore_supplier_financial_source_paths(
            restored_at=_now(),
            document_paths={doc: path for doc, (_, path) in original.items()},
            expected_state=_database_state(current),
            prepare_files=prepare_files,
        )
        current = build_plan(runtime_dir)
    # A crash after SQL commit can only finish this receipt, never repeat SQL.
    if (current["operational_identity"] != identity or current["previous_marker"] is not None
            or current["source_index"] != canonical or _database_state(current)["documents"] != original):
        raise ValueError("financial source rollback readback failed")
    result = {
        "contract_name": CONTRACT,
        "status": "rolled_back",
        "rolled_back_at": _now(),
        "affected_documents": len(original),
        "readback_confirmed": True,
        "plan": plan,
    }
    _write_private_json(manifest_path, result)
    return result


def run(*, action: str, runtime_dir: Path) -> dict[str, Any]:
    runtime_dir.mkdir(parents=True, exist_ok=True)
    with _migration_lock(runtime_dir), generation_pin(runtime_dir):
        if action == "dry-run":
            return {"status": "planned", **build_plan(runtime_dir)}
        if action == "apply":
            return apply(runtime_dir)
        if action == "rollback":
            return rollback(runtime_dir)
        raise ValueError(f"unsupported action: {action}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("dry-run", "apply", "rollback"))
    parser.add_argument("--runtime-dir", type=Path, required=True)
    args = parser.parse_args()
    result = run(
        action=str(args.action),
        runtime_dir=args.runtime_dir.expanduser().resolve(),
    )
    print(_canonical(result))
    return 0


if __name__ == "__main__":
    from packages.procedure_journal import cli_scope

    with cli_scope("supplier_financial_source_migration"):
        raise SystemExit(main())
