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
from packages.application.sqlite_contention import is_sqlite_contention_error
from packages.application.search_cluster_cleaner_audit_cpu import AuditCpuWait
from packages.application.search_cluster_cleaner_audit_transport import (
    initialize_audit_receiver,
    initialize_outbox,
    CleanerAuditOutbox,
    audit_delivery_lock,
    _deliver_audit,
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
    from packages.application.change_registry_search_cluster import (
        PAYLOAD_TABLE,
        CHUNKS_TABLE,
    )

    evidence_scope = f"SELECT evidence_digest FROM change_registry_search_cluster_readbacks WHERE change_item_id IN({item_scope})"
    queries = {
        CHUNKS_TABLE: f"SELECT * FROM {CHUNKS_TABLE} WHERE evidence_digest IN({evidence_scope})",
        PAYLOAD_TABLE: f"SELECT * FROM {PAYLOAD_TABLE} WHERE evidence_digest IN({evidence_scope})",
        "change_registry_operations": f"SELECT * FROM change_registry_operations WHERE source_surface='search_cluster_cleaner' AND operation_id IN({operation_scope})",
        "change_registry_search_cluster_queries": f"SELECT q.* FROM change_registry_search_cluster_queries q WHERE EXISTS(SELECT 1 FROM change_registry_items i WHERE i.change_item_id IN({item_scope}) AND i.seller_id=q.seller_id AND i.account_scope=q.account_scope AND i.advert_id=q.advert_id AND i.nm_id=q.nm_id AND i.query_hash=q.query_hash)",
        "change_registry_items": f"SELECT * FROM change_registry_items WHERE change_item_id IN({item_scope})",
        "change_registry_facts": f"SELECT * FROM change_registry_facts WHERE fact_id IN({fact_scope})",
        "change_registry_fact_links": f"SELECT * FROM change_registry_fact_links WHERE change_item_id IN({item_scope})",
        "change_registry_search_cluster_readbacks": f"SELECT * FROM change_registry_search_cluster_readbacks WHERE change_item_id IN({item_scope})",
        "change_registry_attempt_events": f"SELECT * FROM change_registry_attempt_events WHERE change_item_id IN({item_scope})",
    }
    for table, query in queries.items():
        if not source.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            continue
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
            """SELECT DISTINCT r.observed_at,r.evidence_json,r.evidence_digest FROM change_registry_search_cluster_readbacks r
            JOIN change_registry_items i USING(change_item_id) WHERE i.operation_id=? ORDER BY r.observed_at""",
            (op["operation_id"],),
        ).fetchall()
        for row in rows:
            from packages.application.change_registry_search_cluster import (
                resolve_evidence,
            )

            evidence = resolve_evidence(c, row["evidence_json"], row["evidence_digest"])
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
    marker = store.registry.runtime_dir / "cleaner_storage_transition.json"
    if marker.exists() and json.loads(marker.read_text()).get("pending"):
        raise CleanerError(
            "storage_transition_pending", "Сначала завершите исходное переключение", 423
        )
    if store.separated:
        raise CleanerError("already_separated", "Чистка уже отделена", 409)
    if not evidence.strip():
        raise ValueError("evidence required")
    receiver = initialize_audit_receiver(store.registry)
    source_path = store.path
    destination = store.registry.runtime_dir / (
        "cleaner-shadow-" + uuid.uuid4().hex + ".sqlite3"
    )
    from packages.application.search_cluster_cleaner_storage_budget import (
        require_headroom,
    )

    budget = require_headroom(store, migration=True)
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
        storage_budget=budget,
        evidence=evidence,
        **inventory,
    )
    _save(store.registry.runtime_dir / "cleaner_shadow_receipt.json", receipt)
    return receipt


def _transition_paths(store, guard):
    return (
        store.registry.runtime_dir / "cleaner_storage_transition.json",
        guard.directory / "cleaner-storage-transition.json",
    )


def _transition(store, guard):
    _, journal = _transition_paths(store, guard)
    return json.loads(journal.read_text()) if journal.exists() else None


def _marker_matches(marker, transition):
    return (transition is not None and marker.get("kind") == transition["kind"]
            and marker.get("transition_id") == transition["id"])


def _completed(store, guard, kind, expected=None):
    previous = _transition(store, guard)
    if not previous or previous["kind"] != kind:
        return None
    if expected and previous["digest"] != expected:
        if previous["phase"] != "done":
            raise CleanerError(
                "transition_identity_conflict", "Уже принято другое переключение", 409
            )
        return None
    if previous["phase"] == "done" and store.manifest_path.exists():
        manifest = json.loads(store.manifest_path.read_text())
        if manifest.get("transition_id") == previous["id"]:
            if manifest != previous['result']:
                raise CleanerError('storage_owner_invalid', 'Манифест отличается от внешней квитанции перехода', 409)
            marker, _ = _transition_paths(store, guard)
            frozen = json.loads(marker.read_text()) if marker.exists() else {}
            if frozen.get("pending") and not _marker_matches(frozen, previous):
                raise CleanerError("transition_identity_conflict", "Уже принято другое переключение", 409)
            store._verified_owner_manifest()
            _save(marker, dict(pending=False, transition_id=previous["id"], admission_dir=str(guard.directory)))
            return previous["result"]
    return None


def _freeze(store, guard, value, hook, *, completed_cutover=None):
    marker, journal = _transition_paths(store, guard)
    if marker.exists():
        old = json.loads(marker.read_text())
        if old.get("pending") and not _marker_matches(old, value):
            if not _marker_matches(old, completed_cutover):
                raise CleanerError(
                    "transition_identity_conflict",
                    "Незавершённое переключение имеет другой ID",
                    409,
                )
            # No business write was permitted after this receipt. A restored
            # copy at the same path may still have every dispatch seal but
            # lack a queued run that had not yet reached dispatch.
            if value["digest"] != completed_cutover["result"]["digest"]:
                raise CleanerError("shadow_stale", "Состав замороженной копии изменился", 409)
    value.setdefault('previous_manifest', json.loads(store.manifest_path.read_text()) if store.manifest_path.exists() else None)
    _save(marker, dict(pending=True, kind=value["kind"], transition_id=value["id"],
                       admission_dir=str(guard.directory), previous_manifest=value['previous_manifest']))
    hook("after_freeze", value)
    _save(journal, value)
    hook("after_intent", value)


def _finish(store, guard, state, value, manifest, hook):
    marker, journal = _transition_paths(store, guard)
    # This external owner seal survives restoring the runtime manifest/DBs.
    state['storage_owner'] = manifest
    guard._save(state)
    hook("after_guard", value)
    _save(store.manifest_path, manifest)
    hook("after_manifest", value)
    value = dict(value, phase="done", result=manifest)
    _save(journal, value)
    hook("after_done", value)
    _save(marker, dict(pending=False, transition_id=value["id"], admission_dir=str(guard.directory)))
    hook("after_unfreeze", value)
    return manifest


def _verify_seals(state, connection):
    for operation, seal in state["seals"].items():
        row = connection.execute(
            "SELECT account,target,candidate_digest,dispatch_count FROM cleaner_write_operations WHERE operation_id=?",
            (operation,),
        ).fetchone()
        if not row or tuple(row) != (
            state["account"],
            seal["target"],
            seal["digest"],
            1,
        ):
            raise CleanerError(
                "restore_journal_gap", "Копия потеряла исходный принятый допуск", 409
            )


def _stopped_legacy(store, guard):
    from packages.application.search_cluster_cleaner_admission import process_identity

    health_path = guard.directory / "self-service-worker-health.json"
    if not health_path.exists():
        return
    health = json.loads(health_path.read_text())
    identity = process_identity(health.get("pid")) if health.get("pid") else None
    recorded = health.get("identity") or health.get("process_identity")
    if identity and (not recorded or recorded == identity):
        raise CleanerError(
            "legacy_worker_alive", "Сначала остановите прежнюю службу чистки", 409
        )
    supervisor = health.get("supervisor_identity")
    if supervisor and process_identity(supervisor.get("pid")) == supervisor:
        from packages.application.search_cluster_cleaner_lifecycle import (
            parent_released,
        )

        if not parent_released(store.registry.runtime_dir, supervisor):
            raise CleanerError(
                "legacy_supervisor_alive",
                "Прежний supervisor ещё владеет исполнителем",
                409,
            )


def _cutover_transport(store, guard, *, evidence, expected_shadow_digest, hook=None):
    if not evidence.strip():
        raise ValueError("evidence required")
    hook = hook or (lambda stage, transition: None)
    with guard._lock(), _exclusive(store):
        completed = _completed(store, guard, "cutover", expected_shadow_digest)
        if completed:
            return completed
        state = guard._load()
        guard._previous_stopped(state)
        _stopped_legacy(store, guard)
        previous = _transition(store, guard)
        if previous and previous["phase"] != "done":
            if (
                previous["kind"] != "cutover"
                or previous["digest"] != expected_shadow_digest
            ):
                raise CleanerError(
                    "transition_identity_conflict",
                    "Нужно продолжить исходный переход",
                    409,
                )
            value = previous
        else:
            if store.separated:
                raise CleanerError("already_separated", "Чистка уже отделена", 409)
            receipt = json.loads(
                (store.registry.runtime_dir / "cleaner_shadow_receipt.json").read_text()
            )
            destination = (store.registry.runtime_dir / receipt["path"]).resolve()
            if not destination.is_relative_to(store.registry.runtime_dir):
                raise ValueError("invalid shadow path")
            value = dict(
                kind="cutover",
                phase="intent",
                source=str(store.path),
                destination=str(destination),
                digest=expected_shadow_digest,
                evidence=evidence,
                receipt=receipt,
            )
            value["id"] = digest(
                {k: value[k] for k in ("kind", "source", "destination", "digest")}
            )
        source_path = Path(value["source"])
        destination = Path(value["destination"])
        source = _connect(source_path, ro=True)
        target = _connect(destination, ro=True)
        try:
            current = _inventory(source)
            if (
                current["digest"] != expected_shadow_digest
                or value["receipt"]["digest"] != expected_shadow_digest
                or _inventory(target) != current
            ):
                raise CleanerError(
                    "shadow_stale", "Исходный состав отличается от теневой копии", 409
                )
            if state.get("storage_path", str(source_path)) not in {
                str(source_path),
                str(destination),
            }:
                raise CleanerError(
                    "external_hold", "Иной владелец внешнего допуска", 409
                )
            _verify_seals(state, source)
            _verify_seals(state, target)
            receiver = source.execute(
                "SELECT generation FROM cleaner_audit_receiver"
            ).fetchone()
            sender = target.execute(
                "SELECT receiver_generation FROM cleaner_audit_source"
            ).fetchone()
            if not receiver or not sender or receiver[0] != sender[0]:
                raise CleanerError(
                    "audit_generation_mismatch", "Поколения копий требуют сверки", 409
                )
        finally:
            source.close()
            target.close()
        from packages.application.search_cluster_cleaner_storage_budget import (
            require_headroom,
        )

        value["storage_budget"] = require_headroom(store, migration=True)
        _freeze(store, guard, value, hook)
        state.update(
            storage_path=str(destination),
            hold=True,
            reason="cleaner_cutover_verified",
            owner=None,
            evidence=value["evidence"],
        )
        state.pop("manual_capability", None)
        manifest = dict(
            version=1,
            state="cutover",
            path=destination.name,
            digest=value["digest"],
            evidence=value["evidence"],
            admission_dir=str(guard.directory),
            transition_id=value["id"],
        )
        return _finish(store, guard, state, value, manifest, hook)


def _inline_restore_bytes(connection):
    from packages.application.change_registry_search_cluster import (
        EVIDENCE_TABLE,
        PAYLOAD_TABLE,
    )

    return connection.execute(f"""SELECT coalesce(sum(max(0,p.byte_count-length(CAST(r.evidence_json AS BLOB)))),0)
        FROM {EVIDENCE_TABLE} r JOIN {PAYLOAD_TABLE} p USING(evidence_digest)
        WHERE json_extract(r.evidence_json,'$.cleaner_evidence_ref') IS NOT NULL""").fetchone()[
        0
    ]


def _check_rollback_budget(store, receiver, transition):
    from packages.application.search_cluster_cleaner_storage_budget import require_headroom

    expansion = _inline_restore_bytes(receiver)
    transition["storage_budget"] = require_headroom(
        store, migration=True, incoming_bytes=expansion
    )
    transition["inline_evidence_growth_bytes"] = expansion


def _restore_legacy_evidence(connection):
    """Governed rollback only: restore raw JSON for the pre-split binary.

    Normal operation never duplicates these payloads. The separate source and
    immutable chunks remain retained, and the full rebuild commits with state.
    """
    from collections import OrderedDict
    from packages.application.change_registry_search_cluster import (
        EVIDENCE_TABLE,
        resolve_evidence,
    )

    if not connection.execute(
        f"SELECT 1 FROM {EVIDENCE_TABLE} WHERE json_extract(evidence_json,'$.cleaner_evidence_ref') IS NOT NULL LIMIT 1"
    ).fetchone():
        return
    objects = list(
        connection.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN('trigger','index') AND sql IS NOT NULL",
            (EVIDENCE_TABLE,),
        )
    )
    ddl = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (EVIDENCE_TABLE,)
    ).fetchone()[0]
    temporary = EVIDENCE_TABLE + "_legacy_restore"
    connection.execute(ddl.replace(EVIDENCE_TABLE, temporary, 1))
    cache = OrderedDict()
    for row in connection.execute(
        f"SELECT * FROM {EVIDENCE_TABLE} ORDER BY evidence_digest,evidence_id"
    ):
        record = dict(row)
        encoded = record["evidence_json"]
        if "cleaner_evidence_ref" in encoded:
            key = (record["evidence_digest"], encoded)
            if key not in cache:
                cache[key] = canonical(
                    resolve_evidence(connection, encoded, record["evidence_digest"])
                )
                if len(cache) > 4:
                    cache.popitem(last=False)
            record["evidence_json"] = cache[key]
        names = ",".join(record)
        marks = ",".join("?" for _ in record)
        connection.execute(
            f"INSERT INTO {temporary}({names}) VALUES({marks})", tuple(record.values())
        )
    connection.execute(f"DROP TABLE {EVIDENCE_TABLE}")
    connection.execute(f"ALTER TABLE {temporary} RENAME TO {EVIDENCE_TABLE}")
    for row in objects:
        connection.execute(row[0])


class RollbackWait(CleanerError):
    """Retryable rollback result captured while the admission lock is held."""

    retry_after = {
        "audit_delivery_busy": "освобождения доставки",
        "audit_backlog": "возобновления доставки",
        "audit_cpu_wait": "проверки доступности квоты CPU",
        "audit_storage_budget": "восстановления свободного места под оба журнала и откат",
    }

    def __init__(self, cause, store, guard):
        super().__init__(cause.code, str(cause), 423)
        self.transition_id = _pending_rollback_id(store, guard)
        manifest = json.loads(store.manifest_path.read_text()) if store.manifest_path.exists() else {}
        state = guard._load()
        self.external_hold = bool(state.get("hold"))
        self.owner_transferred = bool(
            self.transition_id
            and manifest.get("state") == "rollback"
            and manifest.get("transition_id") == self.transition_id
            and state.get("storage_path") == str(store.registry.resolve("operational"))
        )


def _pending_rollback_id(store, guard):
    marker_path, _ = _transition_paths(store, guard)
    marker = json.loads(marker_path.read_text()) if marker_path.exists() else {}
    journal = _transition(store, guard)
    if journal and journal["phase"] == "intent":
        if journal["kind"] == "rollback" and (
            not marker.get("pending") or marker["transition_id"] == journal["id"]
        ):
            return journal["id"]
        return None
    # The freeze marker can precede the external intent by one durable write.
    if marker.get("pending") and marker.get("kind") == "rollback":
        if not journal or marker["transition_id"] != journal["id"]:
            return marker["transition_id"]
    return None


def rollback(store, guard, *, evidence, hook=None):
    if not evidence.strip():
        raise ValueError("evidence required")
    # The delivery owner may need a shared storage pin. Never take storage EX
    # before delivery EX, nor interpret a competing owner's cached sender cursor
    # as proof that this receiver contains the accepted operations.
    with guard._lock():
        completed = _completed(store, guard, "rollback")
        if completed:
            return completed
        state = guard._load()
        guard._previous_stopped(state)
        try:
            with audit_delivery_lock(store):
                return _rollback_owned(store, guard, evidence=evidence, hook=hook)
        except (AuditCpuWait, CleanerError) as exc:
            if exc.code == "audit_delivery_busy":
                state = guard._load()
                state.update(hold=True, reason="audit_delivery_busy")
                state.pop("manual_capability", None)
                guard._save(state)
            if exc.code in RollbackWait.retry_after:
                raise RollbackWait(exc, store, guard) from exc
            raise


def _verify_rollback_receiver(source, target):
    """Check the owning receiver inside its final copy transaction.

    Sender acknowledgement is only a cache and may predate a receiver restore.
    Immutable receipts are committed with the complete public event; every
    retained event must have its exact receipt before legacy can own the state.
    """
    sender = source.execute("SELECT * FROM cleaner_audit_source").fetchone()
    receiver = target.execute("SELECT generation FROM cleaner_audit_receiver").fetchone()
    if not sender or not receiver or sender["receiver_generation"] != receiver[0]:
        raise CleanerError("audit_generation_mismatch", "Получатель отката изменился", 409)
    events = source.execute(
        "SELECT sequence,operation_id,fingerprint,payload FROM cleaner_audit_outbox ORDER BY sequence"
    )
    maximum = 0
    for event in events:
        maximum = event["sequence"]
        receipt = target.execute(
            "SELECT operation_id,fingerprint,item_ids FROM cleaner_audit_inbox WHERE stream_id=? AND sequence=?",
            (sender["stream_id"], maximum),
        ).fetchone()
        expected_ids = json.loads(event["payload"])["item_ids"]
        if not receipt:
            raise CleanerError("audit_backlog", "Получатель ещё не принял полный журнал", 423)
        actual_ids = sorted(r[0] for r in target.execute(
            "SELECT change_item_id FROM change_registry_items WHERE operation_id=?",
            (event["operation_id"],),
        ))
        if (receipt["operation_id"] != event["operation_id"]
                or receipt["fingerprint"] != event["fingerprint"]
                or json.loads(receipt["item_ids"]) != expected_ids
                or actual_ids != expected_ids):
            raise CleanerError("audit_identity_conflict", "Получатель отката имеет иной состав", 409)
    cursor = target.execute(
        "SELECT coalesce(max(sequence),0) FROM cleaner_audit_inbox WHERE stream_id=?",
        (sender["stream_id"],),
    ).fetchone()[0]
    if cursor != maximum:
        raise CleanerError("audit_generation_mismatch", "Курсор получателя отката отличается", 409)


def _verify_rollback_source(store, state, transition, connection):
    """Verify the retained physical source against the accepted prior owner.

    A retry can already publish legacy in the live manifest/guard. Its external
    transition still binds the original source owner; never infer transport mode
    from a restored SQLite file which lost its local-authority metadata.
    """
    from packages.application.search_cluster_cleaner_store import CleanerStore
    from packages.application.search_cluster_cleaner_audit_transport import local_authority
    expected = transition.get('previous_manifest')
    source_path = Path(transition['source']).resolve()
    if (not isinstance(expected, dict) or expected.get('state') != 'cutover'
            or (store.registry.runtime_dir / expected.get('path', '')).resolve() != source_path):
        raise CleanerError('storage_owner_unavailable', 'Не подтверждён исходный владелец отката', 409)
    seal = state.get('storage_owner')
    # During after_guard/after_manifest recovery the external seal can already
    # name this exact rollback destination, while source evidence stays retained.
    transferred = (isinstance(seal, dict) and seal.get('state') == 'rollback'
                   and seal.get('transition_id') == transition['id']
                   and (store.registry.runtime_dir / seal.get('path', '')).resolve()
                       == Path(transition['destination']).resolve())
    if seal is not None and seal != expected and not transferred:
        raise CleanerError('storage_owner_unavailable', 'Внешний владелец не соответствует принятому откату', 409)

    class RetainedOwner(CleanerStore):
        @property
        def path(self):
            return source_path

    if expected.get('audit_mode') == 'local':
        RetainedOwner(store.registry)._validate_audit_source(connection, expected)
    elif local_authority(connection) is not None:
        raise CleanerError('audit_generation_mismatch', 'Физический источник не соответствует прежнему transport-владельцу', 409)
    _verify_seals(state, connection)


def _rollback_owned(store, guard, *, evidence, hook=None):
    hook = hook or (lambda stage, transition: None)
    with _exclusive(store):
        completed = _completed(store, guard, "rollback")
        if completed:
            return completed
        state = guard._load()
        guard._previous_stopped(state)
        previous = _transition(store, guard)
        if previous and previous["phase"] != "done":
            if previous["kind"] != "rollback":
                raise CleanerError(
                    "transition_identity_conflict",
                    "Сначала завершите исходный cutover",
                    409,
                )
            value = previous
        else:
            if not store.separated:
                raise CleanerError("not_separated", "Нет отдельного владельца", 409)
            prior_owner = store._verified_owner_manifest()
            source = _connect(store.path, ro=True)
            try:
                inventory = _inventory(source)
            finally:
                source.close()
            value = dict(
                kind="rollback",
                phase="intent",
                source=str(store.path),
                destination=str(store.registry.resolve("operational")),
                digest=inventory["digest"],
                evidence=evidence,
                previous_manifest=prior_owner,
            )
            value["id"] = digest(
                {k: value[k] for k in ("kind", "source", "destination", "digest")}
            )
        source_path = Path(value["source"])
        destination = Path(value["destination"])
        if state.get("storage_path") not in {str(source_path), str(destination)}:
            raise CleanerError("external_hold", "Иной владелец внешнего допуска", 409)
        source = _connect(source_path, ro=True)
        try:
            source.execute('BEGIN')
            inventory = _inventory(source)
            if inventory["digest"] != value["digest"]:
                raise CleanerError(
                    "transition_identity_conflict", "Исходная копия изменилась", 409
                )
            _verify_rollback_source(store, state, value, source)
        finally:
            source.close()
        # A retry can already route to legacy. The immutable transition identifies
        # the retained source, so receiver restore can still replay the same IDs.
        from packages.application.search_cluster_cleaner_store import CleanerStore

        class RetainedSource(CleanerStore):
            @property
            def path(self):
                return source_path

        retained = RetainedSource(store.registry)
        with store.registry.session(
            "operational", mode="ro", operation="rollback_evidence_budget"
        ) as c:
            _check_rollback_budget(retained, c, value)
        _freeze(store, guard, value, hook)
        state.update(hold=True, reason="cleaner_rollback")
        state.pop("manual_capability", None)
        guard._save(state)
        # Drain automatically while each bounded tick really commits new work.
        # The immutable source is pinned: there are at most MAX_ITEMS dictionary
        # rows and MAX_EVENT_BYTES/chunk-size payload parts per source event.
        # A stalled tick yields immediately, rather than spinning on cached zero
        # or making operators rerun once for every accepted operation.
        from packages.application.search_cluster_cleaner_audit_transport import MAX_ITEMS, MAX_EVENT_BYTES
        from packages.application.change_registry_search_cluster import EVIDENCE_CHUNK_BYTES

        with retained.read() as c:
            event_count = c.execute("SELECT count(*) FROM cleaner_audit_outbox").fetchone()[0]
        progress_budget = 1 + event_count * (1 + MAX_ITEMS + (MAX_EVENT_BYTES // EVIDENCE_CHUNK_BYTES + 1))
        while progress_budget > 0:
            try:
                result = _deliver_audit(retained, administrative_export=True)
            except sqlite3.OperationalError as exc:
                interrupted_write = (
                    getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT
                    and hasattr(exc, "audit_write_hold_ms")
                )
                if not (interrupted_write or is_sqlite_contention_error(exc)):
                    raise
                raise CleanerError(
                    "audit_backlog", "Доставка общего журнала ожидает повтора того же отката", 423,
                ) from exc
            if result["pending"] == 0:
                break
            progress = result.get("delivered", 0) + result.get("staged_chunks", 0)
            if progress <= 0:
                raise CleanerError("audit_backlog", "Откат ожидает журнал; повторите ту же команду", 423)
            progress_budget -= progress
        else:
            raise CleanerError("audit_backlog", "Доставка исчерпала бюджет перехода; повторите ту же команду", 423)
        hook("after_drain", value)
        source = _connect(source_path, ro=True)
        target = None
        try:
            source.execute('BEGIN')
            _verify_rollback_source(store, state, value, source)
            if _inventory(source) != inventory:
                raise CleanerError('transition_identity_conflict', 'Исходная копия изменилась перед переносом', 409)
            target = _connect(destination)
            target.execute("PRAGMA foreign_keys=OFF")
            target.execute("BEGIN IMMEDIATE")
            _verify_rollback_receiver(source, target)
            # Offline owner transfer also preserves annotations and legacy-only
            # history, neither of which is represented in the WB outbox.
            merge_cleaner_history(source, target)
            # Replay into a restored receiver can reintroduce large proofs.
            # Measure their legacy expansion on the snapshot about to be copied.
            _check_rollback_budget(retained, target, value)
            _copy_cleaner(source, target, replace=True)
            _restore_legacy_evidence(target)
            if _inventory(target) != inventory:
                raise RuntimeError("rollback inventory mismatch")
            _verify_seals(state, target)
            pending_ids = [
                r[0]
                for r in target.execute(
                    "SELECT operation_id FROM cleaner_write_operations WHERE dispatch_count=1 AND state NOT IN('confirmed','rejected') ORDER BY operation_id"
                )
            ]
            target.commit()
        except BaseException:
            if target is not None:
                target.rollback()
            raise
        finally:
            source.close()
            if target is not None:
                target.close()
        hook("after_copy", value)
        state.update(
            rollback_reconcile_ids=pending_ids,
            storage_path=str(destination),
            hold=True,
            reason="rollback_readback_required" if pending_ids else "rollback_verified",
            owner=None,
            evidence=value["evidence"],
        )
        manifest = dict(
            version=1,
            state="rollback",
            path=str(destination.relative_to(store.registry.runtime_dir)),
            digest=inventory["digest"],
            evidence=value["evidence"],
            unresolved_operations=len(pending_ids),
            admission_dir=str(guard.directory),
            transition_id=value["id"],
        )
        return _finish(store, guard, state, value, manifest, hook)



def _history_queries():
    from packages.application.change_registry_search_cluster import PAYLOAD_TABLE, CHUNKS_TABLE
    operations = "SELECT operation_id FROM change_registry_operations WHERE source_surface='search_cluster_cleaner'"
    items = f"SELECT change_item_id FROM change_registry_items WHERE operation_id IN({operations})"
    facts = f"SELECT fact_id FROM change_registry_fact_links WHERE change_item_id IN({items})"
    evidence = f"SELECT evidence_digest FROM change_registry_search_cluster_readbacks WHERE change_item_id IN({items})"
    return {
        CHUNKS_TABLE: f"SELECT * FROM {CHUNKS_TABLE} WHERE evidence_digest IN({evidence})",
        PAYLOAD_TABLE: f"SELECT * FROM {PAYLOAD_TABLE} WHERE evidence_digest IN({evidence})",
        'change_registry_operations': f"SELECT * FROM change_registry_operations WHERE operation_id IN({operations})",
        'change_registry_search_cluster_queries': f"SELECT q.* FROM change_registry_search_cluster_queries q WHERE EXISTS(SELECT 1 FROM change_registry_items i WHERE i.change_item_id IN({items}) AND i.seller_id=q.seller_id AND i.account_scope=q.account_scope AND i.advert_id=q.advert_id AND i.nm_id=q.nm_id AND i.query_hash=q.query_hash)",
        'change_registry_items': f"SELECT * FROM change_registry_items WHERE change_item_id IN({items})",
        'change_registry_facts': f"SELECT * FROM change_registry_facts WHERE fact_id IN({facts})",
        'change_registry_fact_links': f"SELECT * FROM change_registry_fact_links WHERE change_item_id IN({items})",
        'change_registry_search_cluster_readbacks': f"SELECT * FROM change_registry_search_cluster_readbacks WHERE change_item_id IN({items})",
        'change_registry_attempt_events': f"SELECT * FROM change_registry_attempt_events WHERE change_item_id IN({items}) ORDER BY sequence_no,attempt_event_id",
        'change_registry_annotation_revisions': f"SELECT * FROM change_registry_annotation_revisions WHERE (subject_kind='operation' AND subject_id IN({operations})) OR (subject_kind='change_item' AND subject_id IN({items})) OR (subject_kind='fact' AND subject_id IN({facts})) ORDER BY revision_no,annotation_revision_id",
    }


def merge_cleaner_history(source, target):
    """Administrative union of immutable cleaner history across all scopes.

    Existing identities must match, including annotation ancestry. Normalized
    and inline representations of the same proven evidence compare by bytes
    after resolution. Conflicts abort the whole caller-owned transaction.
    """
    from packages.application.change_registry_search_cluster import resolve_evidence
    counts = {}
    for table, query in _history_queries().items():
        if not source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            continue
        keys = sorted((r for r in source.execute(f'PRAGMA table_info("{table}")') if r['pk']), key=lambda r: r['pk'])
        if not keys:
            raise CleanerError('migration_history_identity', 'Нет ключа исторической записи', 409)
        where = ' AND '.join('"' + r['name'] + '"=?' for r in keys)
        count = 0
        for row in source.execute(query):
            values = dict(row)
            existing = target.execute(f'SELECT * FROM "{table}" WHERE {where}', tuple(row[r['name']] for r in keys)).fetchone()
            if existing:
                before, after = dict(existing), values.copy()
                if table == 'change_registry_search_cluster_readbacks':
                    before['evidence_json'] = resolve_evidence(target, before['evidence_json'], before['evidence_digest'])
                    after['evidence_json'] = resolve_evidence(source, after['evidence_json'], after['evidence_digest'])
                if before != after:
                    raise CleanerError('migration_history_conflict', 'Исторический ID содержит другие доказательства: ' + table, 409)
                continue
            columns = ','.join('"'+k+'"' for k in values)
            placeholders = ','.join('?' for _ in values)
            try:
                target.execute(f'INSERT INTO "{table}"({columns}) VALUES({placeholders})', tuple(values.values()))
            except sqlite3.IntegrityError as exc:
                raise CleanerError('migration_history_conflict', 'Конфликт идентичности или цепочки истории: ' + table, 409) from exc
            count += 1
        counts[table] = count
    return counts


def cutover(store, guard, *, evidence, expected_shadow_digest, hook=None, audit_mode='local'):
    """New ownership is local-authoritative; transport mode is an explicit legacy rehearsal."""
    if audit_mode not in {'local', 'legacy_transport'}:
        raise ValueError('unknown audit mode')
    previous = _transition(store, guard)
    resuming_cutover = previous and previous['kind'] == 'cutover' and previous['phase'] != 'done'
    if audit_mode == 'local' and store.separated and not resuming_cutover:
        manifest = json.loads(store.manifest_path.read_text())
        if manifest.get('digest') != expected_shadow_digest:
            raise CleanerError('transition_identity_conflict', 'Другая исходная копия', 409)
        return localize(store, guard, evidence=evidence, hook=hook)
    result = _cutover_transport(store, guard, evidence=evidence,
                               expected_shadow_digest=expected_shadow_digest, hook=hook)
    return localize(store, guard, evidence=evidence, hook=hook) if audit_mode == 'local' else result


def _verify_localize_receiver(local, receiver):
    """Validate received prefix; a cached sender cursor is never proof.

    A restored receiver may have a shorter valid prefix. Preserve every source
    event and rebase only the cached acknowledgement to that observed prefix.
    A generation change, gap, foreign identity or changed receipt is a conflict.
    """
    from packages.application.search_cluster_cleaner_audit_transport import _ids
    meta = local.execute('SELECT * FROM cleaner_audit_source WHERE singleton=1').fetchone()
    generation = receiver.execute('SELECT generation FROM cleaner_audit_receiver WHERE singleton=1').fetchone()
    if not meta or not generation or generation[0] != meta['receiver_generation']:
        raise CleanerError('audit_generation_mismatch', 'Поколение прежнего получателя отличается', 409)
    maximum = local.execute('SELECT coalesce(max(sequence),0) FROM cleaner_audit_outbox').fetchone()[0]
    if not 0 <= meta['acknowledged'] <= maximum:
        raise CleanerError('audit_generation_mismatch', 'Курсор исходного журнала вне сохранённой истории', 409)
    cursor = 0
    for receipt in receiver.execute('SELECT * FROM cleaner_audit_inbox WHERE stream_id=? ORDER BY sequence', (meta['stream_id'],)):
        if receipt['sequence'] != cursor + 1:
            raise CleanerError('audit_sequence_gap', 'Прежний получатель потерял непрерывность квитанций', 409)
        event = local.execute('SELECT * FROM cleaner_audit_outbox WHERE sequence=?', (receipt['sequence'],)).fetchone()
        if not event:
            raise CleanerError('audit_generation_mismatch', 'Получатель содержит неизвестное исходной копии событие', 409)
        try:
            payload = json.loads(event['payload'])
            expected_ids = payload['item_ids']
            valid = (event['operation_id'] == receipt['operation_id'] == payload['arguments']['operation_id']
                and digest(dict(kind=event['kind'], payload=payload)) == event['fingerprint'] == receipt['fingerprint']
                and expected_ids == json.loads(receipt['item_ids']) == _ids(receiver, event['operation_id'])
                and bool(expected_ids))
        except (ValueError, KeyError, TypeError):
            valid = False
        if not valid:
            raise CleanerError('audit_identity_conflict', 'Квитанция прежнего получателя не совпала с исходной операцией', 409)
        cursor = receipt['sequence']
    return dict(received_sequence=cursor, previous_acknowledged=meta['acknowledged'], retained_sequence=maximum)


def localize(store, guard, *, evidence, hook=None):
    """Explicit held upgrade of an existing separated owner; never sends WB.

    All common cleaner history is merged before the generation is published.
    A partial switch remains frozen and the same transition can be resumed.
    Ordinary paths never migrate, drain or open an operational writer.
    """
    from packages.application.search_cluster_cleaner_audit_transport import LOCAL_AUTHORITY_SCHEMA
    from packages.application.search_cluster_cleaner_storage_budget import require_headroom
    hook = hook or (lambda stage, transition: None)
    if not evidence.strip():
        raise ValueError('evidence required')
    with guard._lock(), audit_delivery_lock(store), _exclusive(store):
        completed = _completed(store, guard, 'localize')
        if completed:
            store._verified_owner_manifest()
            with store.read() as c:
                store._validate_audit_source(c, completed)
            return completed
        if not store.separated:
            raise CleanerError('not_separated', 'Сначала отделите БД чистки', 409)
        state = guard._load()
        guard._previous_stopped(state)
        _stopped_legacy(store, guard)
        old_manifest = json.loads(store.manifest_path.read_text())
        previous = _transition(store, guard)
        completed_cutover = None
        if previous and previous['phase'] != 'done':
            if previous['kind'] != 'localize':
                raise CleanerError('transition_identity_conflict', 'Завершите принятое переключение', 409)
            value = previous
        else:
            store._verified_owner_manifest()
            # The cutover receipt may be durable while its last unfreeze is
            # still pending. Hand that exact marker to localize without ever
            # opening the store for writes between the two stages.
            if (previous and previous['kind'] == 'cutover'
                    and previous['id'] == old_manifest['transition_id']
                    and previous['result'] == old_manifest == state.get('storage_owner')):
                completed_cutover = previous
            with store.read() as c:
                inventory = _inventory(c)
            transition_id = digest(dict(kind='localize', source=str(store.path), inventory=inventory['digest'],
                                        previous=old_manifest['transition_id']))
            value = dict(id=transition_id, kind='localize', phase='intent',
                         source=str(store.path), destination=str(store.path), digest=inventory['digest'],
                         generation=digest(dict(transition_id=transition_id, kind='local-generation')),
                         evidence=evidence, manifest=old_manifest)
        if state.get('storage_path') != str(store.path):
            raise CleanerError('external_hold', 'Внешний допуск принадлежит другому пути', 409)
        value['storage_budget'] = require_headroom(store, migration=True)
        _freeze(store, guard, value, hook, completed_cutover=completed_cutover)
        state.update(hold=True, owner=None, reason='cleaner_local_authority', evidence=evidence)
        state.pop('manual_capability', None)
        guard._save(state)
        source = _connect(store.registry.resolve('operational'), ro=True)
        target = _connect(store.path)
        try:
            source.execute('BEGIN')
            target.executescript(LOCAL_AUTHORITY_SCHEMA)
            target.execute('BEGIN IMMEDIATE')
            _verify_seals(state, target)
            if _inventory(target)['digest'] != value['digest']:
                raise CleanerError('transition_identity_conflict', 'Исходная копия изменилась', 409)
            receiver_check = _verify_localize_receiver(target, source)
            counts = merge_cleaner_history(source, target)
            target.execute('UPDATE cleaner_audit_source SET acknowledged=? WHERE singleton=1',
                           (receiver_check['received_sequence'],))
            stream = target.execute('SELECT stream_id FROM cleaner_audit_source WHERE singleton=1').fetchone()[0]
            maximum = target.execute('SELECT coalesce(max(sequence),0) FROM cleaner_audit_outbox').fetchone()[0]
            # Every retained event must name the exact durable local item set.
            previous_sequence = 0
            for event in target.execute('SELECT * FROM cleaner_audit_outbox ORDER BY sequence'):
                payload = json.loads(event['payload'])
                ids = sorted(r[0] for r in target.execute('SELECT change_item_id FROM change_registry_items WHERE operation_id=?', (event['operation_id'],)))
                if (event['sequence'] != previous_sequence + 1
                        or payload['arguments']['operation_id'] != event['operation_id']
                        or ids != payload['item_ids'] or not ids
                        or digest(dict(kind=event['kind'], payload=payload)) != event['fingerprint']):
                    raise CleanerError('migration_history_conflict', 'Локальная квитанция не соответствует доказательствам', 409)
                previous_sequence = event['sequence']
            accounts = sorted(r[0] for r in target.execute('SELECT account FROM cleaner_settings'))
            target.execute('INSERT OR REPLACE INTO cleaner_audit_authority VALUES(1,?,?,?,?,?)',
                           (value['generation'], str(store.path), canonical(accounts), stream, maximum))
            target.execute("UPDATE cleaner_audit_reservations SET released=1 WHERE operation_id IN(SELECT operation_id FROM cleaner_write_operations WHERE state IN('confirmed','rejected'))")
            target.commit()
        except BaseException:
            target.rollback()
            raise
        finally:
            source.close()
            target.close()
        hook('after_local_copy', value)
        manifest = dict(value['manifest'], audit_mode='local', audit_generation=value['generation'],
                        audit_accounts=accounts, transition_id=value['id'], history_import=counts,
                        previous_receiver=receiver_check)
        return _finish(store, guard, state, value, manifest, hook)
