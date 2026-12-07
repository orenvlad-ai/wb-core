"""Explicit single-owner cleaner shadow, cutover and lossless held rollback.

No automatic startup migration and no WB calls. The external AdmissionGuard is
never copied: its seals survive DB restore, migration, and rollback. Every switch
ends held; explicit recovery activation is a separate, reviewed step.
"""

from __future__ import annotations
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import uuid

from packages.application.change_registry import ensure_change_registry_schema
from packages.application.search_cluster_cleaner_audit_transport import (
    initialize_audit_receiver,
    initialize_outbox,
    CleanerAuditOutbox,
    deliver_audit,
    audit_status,
)
from packages.contracts.search_cluster_cleaner import CleanerError, canonical, digest


def _connect(path, *, ro=False):
    c = sqlite3.connect(
        Path(path).resolve().as_uri() + ("?mode=ro" if ro else "?mode=rwc"), uri=True
    )
    c.row_factory = sqlite3.Row
    if ro:
        c.execute("PRAGMA query_only=ON")
    return c


def _tables(c):
    return [
        r[0]
        for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'cleaner_*' AND name NOT GLOB 'cleaner_audit_*' ORDER BY name"
        )
    ]


def _inventory(c):
    result = {}
    for table in _tables(c):
        columns = list(c.execute(f'PRAGMA table_info("{table}")'))
        keys = sorted((col for col in columns if col["pk"]), key=lambda col: col["pk"])
        order = ",".join(
            '"' + col["name"].replace('"', '""') + '"' for col in (keys or columns)
        )
        count = 0
        checksum = hashlib.sha256()
        for row in c.execute(f'SELECT * FROM "{table}" ORDER BY {order}'):
            payload = canonical(dict(row)).encode("utf-8")
            checksum.update(len(payload).to_bytes(8, "big"))
            checksum.update(payload)
            count += 1
        result[table] = dict(rows=count, sha256=checksum.hexdigest())
    return dict(
        tables=result,
        digest=digest(result),
        last_event=c.execute(
            "SELECT coalesce(max(sequence),0) FROM cleaner_events"
        ).fetchone()[0],
    )


def _copy_cleaner(source, target, *, replace=False):
    tables = _tables(source)
    objects = list(
        source.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL AND type IN('trigger','index')"
        )
    )
    for table in tables:
        if replace:
            for row in target.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
                (table,),
            ).fetchall():
                target.execute(f'DROP TRIGGER "{row[0]}"')
            target.execute(f'DROP TABLE IF EXISTS "{table}"')
        ddl = source.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()[0]
        target.execute(ddl)
        _transfer_rows(source.execute(f'SELECT * FROM "{table}"'), target, table)
    for row in objects:
        if row["tbl_name"] in tables:
            target.execute(row["sql"])


def _transfer_rows(cursor, target, table):
    columns = ",".join(
        '"' + col[0].replace('"', '""') + '"' for col in cursor.description
    )
    placeholders = ",".join("?" for _ in cursor.description)
    target.executemany(
        f'INSERT INTO "{table}"({columns}) VALUES({placeholders})', cursor
    )


def _copy_registry(source, target):
    operation_scope = (
        "SELECT operation_id FROM cleaner_write_operations WHERE dispatch_count=1"
    )
    item_scope = f"SELECT change_item_id FROM change_registry_items WHERE operation_id IN({operation_scope})"
    fact_scope = f"SELECT fact_id FROM change_registry_fact_links WHERE change_item_id IN({item_scope})"
    queries = {
        "change_registry_operations": f"SELECT * FROM change_registry_operations WHERE source_surface='search_cluster_cleaner' AND operation_id IN({operation_scope})",
        "change_registry_search_cluster_queries": f"SELECT q.* FROM change_registry_search_cluster_queries q WHERE EXISTS(SELECT 1 FROM change_registry_items i WHERE i.change_item_id IN({item_scope}) AND i.seller_id=q.seller_id AND i.account_scope=q.account_scope AND i.advert_id=q.advert_id AND i.nm_id=q.nm_id AND i.query_hash=q.query_hash)",
        "change_registry_items": f"SELECT * FROM change_registry_items WHERE change_item_id IN({item_scope})",
        "change_registry_facts": f"SELECT * FROM change_registry_facts WHERE fact_id IN({fact_scope})",
        "change_registry_fact_links": f"SELECT * FROM change_registry_fact_links WHERE change_item_id IN({item_scope})",
        "change_registry_search_cluster_readbacks": f"SELECT * FROM change_registry_search_cluster_readbacks WHERE change_item_id IN({item_scope})",
        "change_registry_attempt_events": f"SELECT * FROM change_registry_attempt_events WHERE change_item_id IN({item_scope})",
    }
    for table, query in queries.items():
        _transfer_rows(source.execute(query), target, table)


def _seed_history(c):
    """Retain replayable preparation/proofs for all pre-cutover admitted IDs."""
    outbox = CleanerAuditOutbox()
    for op in c.execute(
        "SELECT * FROM cleaner_write_operations WHERE dispatch_count=1 ORDER BY created_at,operation_id"
    ).fetchall():
        versions = json.loads(op["versions"])
        registry = c.execute(
            "SELECT * FROM change_registry_operations WHERE operation_id=?",
            (op["operation_id"],),
        ).fetchone()
        if not registry:
            raise CleanerError(
                "migration_audit_gap", "Нет исходного журнала принятой операции", 409
            )
        args = dict(
            operation_id=op["operation_id"],
            account=dict(
                seller_id=registry["seller_id"], account_scope=registry["account_scope"]
            ),
            target=versions["target"],
            queries=json.loads(op["additions"]),
            returns=versions.get("removals", []),
            created_at=registry["created_at"],
            before_at=op["preflight_at"],
            provenance=dict(
                account=op["account"],
                target=op["target"],
                run_id=op["run_id"],
                before=json.loads(op["before_json"]),
                expected=json.loads(op["expected_json"]),
                additions=json.loads(op["additions"]),
                versions=versions,
            ),
            actor=registry["actor_principal"],
            source=versions["source"],
        )
        outbox._append(c, "prepare", args)
        rows = c.execute(
            """SELECT DISTINCT r.observed_at,r.evidence_json FROM change_registry_search_cluster_readbacks r
            JOIN change_registry_items i USING(change_item_id) WHERE i.operation_id=? ORDER BY r.observed_at""",
            (op["operation_id"],),
        ).fetchall()
        for row in rows:
            evidence = json.loads(row["evidence_json"])
            if op["state"] == "rejected":
                outbox._append(
                    c,
                    "reject",
                    dict(
                        operation_id=op["operation_id"],
                        observed_at=row["observed_at"],
                        evidence=evidence,
                    ),
                )
            else:
                outbox._append(
                    c,
                    "confirm",
                    dict(
                        operation_id=op["operation_id"],
                        present_queries=evidence["minus"],
                        observed_at=row["observed_at"],
                        before_at=op["preflight_at"],
                        evidence=evidence,
                    ),
                )


def _save(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with temporary.open("x") as out:
        out.write(canonical(value))
        out.flush()
        os.fsync(out.fileno())
    os.replace(temporary, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _exclusive(store):
    with (store.registry.runtime_dir / "cleaner-storage.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        from packages.application.search_cluster_cleaner_store import _MIGRATION_PIN

        token = _MIGRATION_PIN.set(str(store.registry.runtime_dir))
        try:
            yield
        finally:
            _MIGRATION_PIN.reset(token)
            fcntl.flock(lock, fcntl.LOCK_UN)


def shadow_import(store, guard=None, *, evidence):
    if store.separated:
        raise CleanerError("already_separated", "Чистка уже отделена", 409)
    if not evidence.strip():
        raise ValueError("evidence required")
    receiver = initialize_audit_receiver(store.registry)
    source_path = store.path
    destination = store.registry.runtime_dir / (
        "cleaner-shadow-" + uuid.uuid4().hex + ".sqlite3"
    )
    required = source_path.stat().st_size * 3 + 16 * 1024 * 1024
    if shutil.disk_usage(destination.parent).free < required:
        raise CleanerError(
            "migration_disk_budget", "Недостаточно места для копии и возврата", 423
        )
    source = _connect(source_path, ro=True)
    target = _connect(destination)
    try:
        source.execute("BEGIN")
        inventory = _inventory(source)
        ensure_change_registry_schema(target)
        initialize_outbox(target, receiver)
        target.execute("BEGIN IMMEDIATE")
        _copy_cleaner(source, target)
        _copy_registry(source, target)
        _seed_history(target)
        if _inventory(target) != inventory:
            raise RuntimeError("shadow inventory mismatch")
        target.commit()
        target.execute("PRAGMA journal_mode=WAL")
    except BaseException:
        target.rollback()
        raise
    finally:
        source.close()
        target.close()
    receipt = dict(
        version=1,
        path=destination.name,
        source=str(source_path),
        receiver_generation=receiver,
        evidence=evidence,
        **inventory,
    )
    _save(store.registry.runtime_dir / "cleaner_shadow_receipt.json", receipt)
    return receipt


def cutover(store, guard, *, evidence, expected_shadow_digest):
    if not evidence.strip():
        raise ValueError("evidence required")
    with guard._lock():
        state = guard._load()
        guard._previous_stopped(state)
        from packages.application.search_cluster_cleaner_admission import (
            process_identity,
        )

        health_path = guard.directory / "self-service-worker-health.json"
        if health_path.exists():
            health = json.loads(health_path.read_text())
            identity = (
                process_identity(health.get("pid")) if health.get("pid") else None
            )
            recorded_identity = health.get("identity") or health.get("process_identity")
            if identity and (not recorded_identity or recorded_identity == identity):
                raise CleanerError(
                    "legacy_worker_alive",
                    "Сначала остановите прежнюю службу чистки",
                    409,
                )
            supervisor = health.get("supervisor_identity")
            if supervisor and process_identity(supervisor.get("pid")) == supervisor:
                from packages.application.search_cluster_cleaner_lifecycle import (
                    parent_released,
                )

                if not parent_released(store.registry.runtime_dir, supervisor):
                    raise CleanerError(
                        "legacy_supervisor_alive",
                        "Прежний supervisor ещё может возобновить исполнителя",
                        409,
                    )
        state.update(hold=True, reason="cleaner_cutover")
        state.pop("manual_capability", None)
        guard._save(state)
        with _exclusive(store):
            if store.separated:
                raise CleanerError("already_separated", "Чистка уже отделена", 409)
            receipt = json.loads(
                (store.registry.runtime_dir / "cleaner_shadow_receipt.json").read_text()
            )
            source = _connect(store.path, ro=True)
            destination = (store.registry.runtime_dir / receipt["path"]).resolve()
            if not destination.is_relative_to(store.registry.runtime_dir):
                raise ValueError("invalid shadow path")
            target = _connect(destination, ro=True)
            try:
                current = _inventory(source)
                if (
                    current["digest"] != expected_shadow_digest
                    or receipt["digest"] != expected_shadow_digest
                    or _inventory(target) != current
                ):
                    raise CleanerError(
                        "shadow_stale",
                        "Повторите теневой импорт: исходные задания изменились",
                        409,
                    )
                guard._reconcile(state, source)
                # Explicitly compare seals without store.path (which switches below).
                for operation, seal in state["seals"].items():
                    row = target.execute(
                        "SELECT target,candidate_digest,dispatch_count FROM cleaner_write_operations WHERE operation_id=?",
                        (operation,),
                    ).fetchone()
                    if not row or tuple(row) != (seal["target"], seal["digest"], 1):
                        raise CleanerError(
                            "restore_journal_gap",
                            "Теневая копия потеряла принятый допуск",
                            409,
                        )
            finally:
                source.close()
                target.close()
            state.update(
                storage_path=str(destination),
                hold=True,
                reason="cleaner_cutover_verified",
                owner=None,
                evidence=evidence,
            )
            guard._save(state)  # old path fenced before new path is exposed
            manifest = dict(
                version=1,
                state="cutover",
                path=destination.name,
                digest=expected_shadow_digest,
                evidence=evidence,
                admission_dir=str(guard.directory),
            )
            _save(store.manifest_path, manifest)
            return manifest


def rollback(store, guard, *, evidence):
    if not store.separated:
        raise CleanerError("not_separated", "Нет отдельного владельца", 409)
    if not evidence.strip():
        raise ValueError("evidence required")
    guard.hold(reason="cleaner_rollback")
    with guard._lock():
        state = guard._load()
        guard._previous_stopped(state)
        with _exclusive(store):
            # The same routing pin freezes intake, readback, and delivery peers
            # until drain + state copy + owner switch are all complete.
            for _ in range(10000):
                result = deliver_audit(store)
                if result["pending"] == 0:
                    break
            else:
                raise CleanerError("audit_backlog", "Журнал не догнал чистку", 409)
            source = _connect(store.path, ro=True)
            destination = store.registry.resolve("operational")
            target = _connect(destination)
            try:
                inventory = _inventory(source)
                target.execute("PRAGMA foreign_keys=OFF")
                target.execute("BEGIN IMMEDIATE")
                _copy_cleaner(source, target, replace=True)
                if _inventory(target) != inventory:
                    raise RuntimeError("rollback inventory mismatch")
                # External marker newer than a restored local copy must stop here.
                for operation, seal in state["seals"].items():
                    row = target.execute(
                        "SELECT target,candidate_digest,dispatch_count FROM cleaner_write_operations WHERE operation_id=?",
                        (operation,),
                    ).fetchone()
                    if not row or tuple(row) != (seal["target"], seal["digest"], 1):
                        raise CleanerError(
                            "restore_journal_gap",
                            "Возврат потерял принятый допуск",
                            409,
                        )
                pending_ids = [
                    row[0]
                    for row in target.execute(
                        "SELECT operation_id FROM cleaner_write_operations WHERE dispatch_count=1 "
                        "AND state NOT IN ('confirmed','rejected') ORDER BY operation_id"
                    )
                ]
                uncertain = len(pending_ids)
                target.commit()
            except BaseException:
                target.rollback()
                raise
            finally:
                source.close()
                target.close()
            state.update(
                rollback_reconcile_ids=pending_ids,
                storage_path=str(destination),
                hold=True,
                reason="rollback_readback_required"
                if uncertain
                else "rollback_verified",
                owner=None,
                evidence=evidence,
            )
            state.pop("manual_capability", None)
            guard._save(state)
            manifest = dict(
                version=1,
                state="rollback",
                path=str(destination.relative_to(store.registry.runtime_dir)),
                digest=inventory["digest"],
                evidence=evidence,
                unresolved_operations=uncertain,
                admission_dir=str(guard.directory),
            )
            _save(store.manifest_path, manifest)
            return manifest
