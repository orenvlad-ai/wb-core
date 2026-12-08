"""Durable cleaner-only audit transport. Never calls WB or the price observer.

The local mirror preserves the registry's deterministic operation/item/fact IDs.
Immutable events and that mirror commit with dispatch intent. Receiver receipts
commit with the complete item set; sender acknowledgements are only a UI cache.
"""

from __future__ import annotations
from dataclasses import asdict
from contextlib import closing, contextmanager
import json
import fcntl
import re
import sqlite3
import time
import uuid

from packages.application import change_registry_search_cluster as domain
from packages.application.search_cluster_cleaner_audit_cpu import AuditCpuWait
from packages.contracts.search_cluster_cleaner import (
    Account,
    Target,
    CleanerError,
    canonical,
    digest,
)

MAX_BATCH = 16
MAX_PENDING = 10000
MAX_EVENT_BYTES = 64 * 1024 * 1024
TRANSACTION_BUDGET_MS = 250
MAX_ITEMS = 2000

OUTBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS cleaner_audit_normalized_evidence(singleton INTEGER PRIMARY KEY CHECK(singleton=1));
INSERT OR IGNORE INTO cleaner_audit_normalized_evidence VALUES(1);
CREATE TABLE IF NOT EXISTS cleaner_audit_delivery_state(singleton INTEGER PRIMARY KEY CHECK(singleton=1),reason TEXT NOT NULL);
INSERT OR IGNORE INTO cleaner_audit_delivery_state VALUES(1,'');
CREATE TABLE IF NOT EXISTS cleaner_audit_source(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), stream_id TEXT NOT NULL,
 receiver_generation TEXT NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0,
 hold_reason TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS cleaner_audit_reservations(
 operation_id TEXT PRIMARY KEY,reserved_bytes INTEGER NOT NULL,released INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS cleaner_audit_outbox(
 sequence INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN('prepare','confirm','reject')), payload TEXT NOT NULL,
 fingerprint TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS cleaner_audit_outbox_no_update BEFORE UPDATE ON cleaner_audit_outbox
 BEGIN SELECT RAISE(ABORT,'immutable audit event'); END;
CREATE TRIGGER IF NOT EXISTS cleaner_audit_outbox_no_delete BEFORE DELETE ON cleaner_audit_outbox
 BEGIN SELECT RAISE(ABORT,'immutable audit event'); END;
"""
LOCAL_AUTHORITY_SCHEMA = """
CREATE TABLE IF NOT EXISTS cleaner_audit_authority(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1),generation TEXT NOT NULL,
 storage_path TEXT NOT NULL,accounts TEXT NOT NULL,stream_id TEXT NOT NULL,
 committed_sequence INTEGER NOT NULL DEFAULT 0);
"""


def local_authority(c):
    if not c.execute("SELECT 1 FROM sqlite_master WHERE name='cleaner_audit_authority'").fetchone():
        return None
    row = c.execute('SELECT * FROM cleaner_audit_authority WHERE singleton=1').fetchone()
    return dict(row) if row else None


INBOX_SCHEMA = ("""
CREATE TABLE IF NOT EXISTS cleaner_audit_receiver(singleton INTEGER PRIMARY KEY CHECK(singleton=1), generation TEXT NOT NULL)""", """
CREATE TABLE IF NOT EXISTS cleaner_audit_inbox(
 stream_id TEXT NOT NULL, sequence INTEGER NOT NULL, operation_id TEXT NOT NULL,
 fingerprint TEXT NOT NULL, item_ids TEXT NOT NULL, PRIMARY KEY(stream_id,sequence))
""")


def _install_receiver_registry_schema(c, *, empty):
    # Read the canonical domain DDL from a fresh private schema. Its normal
    # installer uses executescript and would implicitly commit a live migration.
    from packages.application.change_registry import ensure_change_registry_schema
    with closing(sqlite3.connect(':memory:')) as template:
        ensure_change_registry_schema(template)
        for typ, name, ddl in template.execute(
            "SELECT type,name,sql FROM sqlite_master WHERE name GLOB 'change_registry_*' "
            "AND (? OR tbl_name IN (?,?)) AND sql IS NOT NULL "
            "ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END,name",
            (empty, domain.PAYLOAD_TABLE, domain.CHUNKS_TABLE),
        ):
            if empty and typ == 'table' and template.execute(f'SELECT 1 FROM "{name}" LIMIT 1').fetchone():
                raise CleanerError('migration_dependency_schema', 'Пустой шаблон реестра содержит исходные строки', 409)
            existing = c.execute('SELECT type,sql FROM sqlite_master WHERE name=?', (name,)).fetchone()
            if existing is None:
                c.execute(ddl)
            elif tuple(existing) != (typ, ddl):
                raise CleanerError('migration_dependency_schema', 'Изменена схема доказательств чистки', 409)


def initialize_audit_receiver(registry, *, journal_observer=None):
    from packages.application.change_registry import ensure_change_registry_schema

    with registry.session(
        "operational", mode="rw", operation="cleaner_audit_install"
    ) as c:
        from packages.application import dependency_proof as proof
        tracking = "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?"
        if not journal_observer and not c.execute(tracking, (proof.REVISIONS,)).fetchone():
            ensure_change_registry_schema(c)
        c.execute('BEGIN IMMEDIATE')
        tracked = c.execute(tracking, (proof.REVISIONS,)).fetchone()
        domain.verify_tracked_payload_pair(c)
        if journal_observer:
            journal_observer(c)
        if tracked or journal_observer:
            # The complete revision contract must remain usable in every committed
            # schema. Never independently migrate the Finance registry while adding
            # cleaner receipts; existing business tables must already be installed.
            from packages.application.search_cluster_cleaner_migration import _history_queries
            existing = {row[0] for row in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'")}
            registered = {row[0] for row in c.execute(f'SELECT table_name FROM "{proof.REVISIONS}"')} if tracked else existing
            required = set(_history_queries()) - {domain.PAYLOAD_TABLE, domain.CHUNKS_TABLE}
            # Legacy monolith startup installs the change registry lazily. Only
            # a pristine, untracked store without dispatched operations may use
            # the full empty schema. A surviving object is evidence of installation.
            empty = (not tracked and registry.load().state == 'monolith' and
                     not c.execute("SELECT 1 FROM sqlite_schema WHERE name GLOB 'change_registry_*' "
                                   "OR name GLOB 'cleaner_audit_*' OR name GLOB 'wbc_dependency_*' LIMIT 1").fetchone() and
                     not c.execute('SELECT 1 FROM cleaner_write_operations WHERE dispatch_count>0 LIMIT 1').fetchone())
            if not empty and (not required <= existing or existing - registered - {proof.REVISIONS}):
                raise CleanerError('migration_dependency_schema', 'Требуется проверенная исходная схема реестра', 409)
            _install_receiver_registry_schema(c, empty=empty)
        for ddl in INBOX_SCHEMA:
            c.execute(ddl)
        c.execute(
            "CREATE INDEX IF NOT EXISTS cleaner_audit_fact_link_item ON change_registry_fact_links(change_item_id,fact_id)"
        )
        c.execute(
            "INSERT OR IGNORE INTO cleaner_audit_receiver VALUES(1,?)",
            (uuid.uuid4().hex,),
        )
        if tracked:
            proof.install_dependency_revisions(c)
        c.commit()
        return c.execute("SELECT generation FROM cleaner_audit_receiver").fetchone()[0]


def initialize_outbox(c, receiver_generation, stream_id=None):
    c.executescript(OUTBOX_SCHEMA)
    c.execute(
        "INSERT OR IGNORE INTO cleaner_audit_source(singleton,stream_id,receiver_generation) VALUES(1,?,?)",
        (stream_id or uuid.uuid4().hex, receiver_generation),
    )
    c.commit()


def _ids(c, operation):
    return sorted(
        r[0]
        for r in c.execute(
            "SELECT change_item_id FROM change_registry_items WHERE operation_id=?",
            (operation,),
        )
    )


class CleanerAuditOutbox:
    """Drop-in transaction seam; no extra connection inside an operation."""

    def __init__(self, store=None):
        self.store = store

    def _append(self, c, kind, args):
        meta = c.execute(
            "SELECT * FROM cleaner_audit_source WHERE singleton=1"
        ).fetchone()
        if not meta:
            raise CleanerError(
                "audit_uninitialized", "Журнал чистки не инициализирован", 409
            )
        authority = local_authority(c)
        if kind == "prepare" and self.store:
            pending = c.execute(
                "SELECT count(*) FROM cleaner_audit_outbox WHERE sequence>?",
                (authority['committed_sequence'] if authority else meta["acknowledged"],),
            ).fetchone()[0]
            if (
                not authority and meta["hold_reason"] and meta["hold_reason"] != "audit_storage_wait"
            ) or pending >= MAX_PENDING:
                raise CleanerError(
                    "audit_backpressure", "Новые отправки ожидают сверки журнала", 423
                )
        payload = dict(arguments=args, item_ids=_ids(c, args["operation_id"]))
        if (
            len(payload["item_ids"]) > MAX_ITEMS
            or len(canonical(payload).encode()) > MAX_EVENT_BYTES
        ):
            raise CleanerError(
                "audit_event_limit", "Событие превышает бюджет журнала", 423
            )
        encoded = canonical(payload)
        if kind == "prepare" and self.store:
            from packages.application.search_cluster_cleaner_storage_budget import (
                require_headroom,
            )

            budget = require_headroom(
                self.store,
                incoming_bytes=len(encoded.encode()),
                item_count=len(payload["item_ids"]),
            )
            c.execute(
                "INSERT INTO cleaner_audit_reservations(operation_id,reserved_bytes) VALUES(?,?)",
                (args["operation_id"], budget["incoming_growth_bytes"]),
            )
        c.execute(
            "INSERT INTO cleaner_audit_outbox(operation_id,kind,payload,fingerprint,created_at) VALUES(?,?,?,?,?)",
            (
                args["operation_id"],
                kind,
                encoded,
                digest(dict(kind=kind, payload=payload)),
                args.get("created_at", args.get("observed_at")),
            ),
        )

        if authority:
            # Public local rows and their receipt commit atomically with intent.
            # The old receiver cursor is retained for explicit rollback export.
            c.execute("UPDATE cleaner_audit_authority SET committed_sequence=(SELECT max(sequence) FROM cleaner_audit_outbox) WHERE singleton=1")

    def prepare_search_cluster_operation_in_transaction(self, c, **kwargs):
        result = domain.prepare_in_transaction(c, **kwargs)
        args = dict(
            kwargs, account=asdict(kwargs["account"]), target=asdict(kwargs["target"])
        )
        self._append(c, "prepare", args)
        return result

    def confirm_search_cluster_items_in_transaction(self, c, **kwargs):
        result = domain.confirm_in_transaction(c, **kwargs)
        self._append(
            c,
            "confirm",
            dict(kwargs, present_queries=sorted(kwargs["present_queries"])),
        )
        return result

    def reject_search_cluster_operation_in_transaction(self, c, **kwargs):
        result = domain.reject_in_transaction(c, **kwargs)
        self._append(c, "reject", kwargs)
        return result


def _verify_existing_preparation(c, args, operation):
    # A pre-cutover preparation can already exist in the receiver. Verify its
    # immutable identity instead of treating an arbitrary PK conflict as success.
    from packages.application.change_registry import canonical_digest, MAPPING_VERSION
    from packages.contracts.search_cluster_cleaner import query_hash

    account, target = args["account"], args["target"]
    fields = dict(
        seller_id=account.seller_id,
        account_scope=account.account_scope,
        source_surface="search_cluster_cleaner",
        actor_principal=args.get("actor", "cleaner"),
        actor_kind="human"
        if args.get("source") in {"owner_decision", "manual_rules_pilot"}
        else "service",
        requested_at=domain._time(args["created_at"]),
        created_at=domain._time(args["created_at"]),
        native_idempotency_key=args["operation_id"],
        correlation_id=args["operation_id"],
        provenance_digest=canonical_digest(args["provenance"]),
        mapping_version=MAPPING_VERSION,
    )
    if any(operation[key] != value for key, value in fields.items()):
        raise CleanerError(
            "audit_identity_conflict", "Исходная подготовка имеет другой отпечаток", 409
        )
    for query in list(args["queries"]) + list(args.get("returns", [])):
        qh = query_hash(query)
        returned = query in args.get("returns", [])
        item = c.execute(
            "SELECT * FROM change_registry_items WHERE change_item_id=?",
            (domain._id("crci_", args["operation_id"], qh),),
        ).fetchone()
        fields = dict(
            operation_id=args["operation_id"],
            seller_id=account.seller_id,
            account_scope=account.account_scope,
            target_kind="search_cluster",
            advert_id=target.advert_id,
            nm_id=target.nm_id,
            query_hash=qh,
            parameter_field="excluded",
            before_value_integer=int(returned),
            requested_value_integer=int(not returned),
            before_value_kind="boolean",
            requested_value_kind="boolean",
            created_at=domain._time(args["created_at"]),
        )
        if not item or any(item[key] != value for key, value in fields.items()):
            raise CleanerError(
                "audit_identity_conflict", "Элемент исходной подготовки отличается", 409
            )
        domain_row = c.execute(
            "SELECT query FROM change_registry_search_cluster_queries WHERE seller_id=? AND account_scope=? AND advert_id=? AND nm_id=? AND query_hash=?",
            (
                account.seller_id,
                account.account_scope,
                target.advert_id,
                target.nm_id,
                qh,
            ),
        ).fetchone()
        if not domain_row or domain_row[0] != query:
            raise CleanerError(
                "audit_identity_conflict",
                "Точная фраза исходной подготовки отличается",
                409,
            )


def accept_event(c, *, stream_id, receiver_generation, event):
    """One short caller-owned transaction; gaps/conflicts never advance cursor."""
    if not c.in_transaction:
        raise RuntimeError("receiver transaction required")
    generation = c.execute(
        "SELECT generation FROM cleaner_audit_receiver WHERE singleton=1"
    ).fetchone()
    if not generation or generation[0] != receiver_generation:
        raise CleanerError(
            "audit_generation_mismatch", "Поколения журнала требуют согласования", 409
        )
    payload = json.loads(event["payload"])
    if (
        len(event["payload"].encode()) > MAX_EVENT_BYTES
        or len(payload["item_ids"]) > MAX_ITEMS
        or digest(dict(kind=event["kind"], payload=payload)) != event["fingerprint"]
    ):
        raise CleanerError(
            "audit_identity_conflict", "Отпечаток события не совпал", 409
        )
    existing = c.execute(
        "SELECT * FROM cleaner_audit_inbox WHERE stream_id=? AND sequence=?",
        (stream_id, event["sequence"]),
    ).fetchone()
    if existing:
        if (
            existing["fingerprint"] != event["fingerprint"]
            or existing["operation_id"] != event["operation_id"]
            or json.loads(existing["item_ids"]) != _ids(c, event["operation_id"])
        ):
            raise CleanerError(
                "audit_identity_conflict",
                "Квитанция не соответствует полному набору",
                409,
            )
        return "duplicate"
    cursor = c.execute(
        "SELECT coalesce(max(sequence),0) FROM cleaner_audit_inbox WHERE stream_id=?",
        (stream_id,),
    ).fetchone()[0]
    if event["sequence"] != cursor + 1:
        raise CleanerError(
            "audit_sequence_gap", "Нужна предыдущая подготовка журнала", 409
        )
    args = payload["arguments"]
    if args["operation_id"] != event["operation_id"]:
        raise CleanerError(
            "audit_identity_conflict", "Идентификатор операции не совпал", 409
        )
    if event["kind"] == "prepare":
        args = dict(
            args, account=Account(**args["account"]), target=Target(**args["target"])
        )
        existing_operation = c.execute(
            "SELECT * FROM change_registry_operations WHERE operation_id=?",
            (args["operation_id"],),
        ).fetchone()
        if existing_operation:
            _verify_existing_preparation(c, args, existing_operation)
        else:
            domain.prepare_in_transaction(c, **args)
    else:
        if not _ids(c, event["operation_id"]):
            raise CleanerError(
                "audit_preparation_missing", "Подготовка операции отсутствует", 409
            )
        if event["kind"] == "confirm":
            domain.confirm_in_transaction(c, **args)
        elif event["kind"] == "reject":
            domain.reject_in_transaction(c, **args)
        else:
            raise CleanerError("audit_kind_invalid", "Неизвестное событие", 409)
    ids = _ids(c, event["operation_id"])
    if ids != payload["item_ids"] or not ids:
        raise CleanerError(
            "audit_items_incomplete", "Неполный набор элементов журнала", 409
        )
    c.execute(
        "INSERT INTO cleaner_audit_inbox VALUES(?,?,?,?,?)",
        (
            stream_id,
            event["sequence"],
            event["operation_id"],
            event["fingerprint"],
            canonical(ids),
        ),
    )
    return "accepted"


@contextmanager
def _audit_reader(store):
    """Select by the external owner; never infer legacy from a missing local row."""
    with store.audit_source() as local:
        if local is not None:
            yield local, local_authority(local)
        elif store.separated:
            with store.read() as transport:
                yield transport, None
        else:
            yield None, None


def audit_status(store):
    with _audit_reader(store) as (c, authority):
        if c is None:
            return dict(mode="legacy", pending=0, acknowledged=0)
        meta = dict(c.execute("SELECT * FROM cleaner_audit_source").fetchone())
        if authority:
            maximum = c.execute('SELECT coalesce(max(sequence),0) FROM cleaner_audit_outbox').fetchone()[0]
            return dict(mode='local', pending=maximum-authority['committed_sequence'],
                        acknowledged=authority['committed_sequence'], legacy_acknowledged=meta['acknowledged'],
                        generation=authority['generation'], stream_id=meta['stream_id'],
                        hold_reason='', delivery_wait_reason='')
        delivery = c.execute(
            "SELECT reason FROM cleaner_audit_delivery_state WHERE singleton=1"
        ).fetchone()
        meta["delivery_wait_reason"] = delivery[0] if delivery else ""
        pending = c.execute(
            "SELECT count(*),min(created_at) FROM cleaner_audit_outbox WHERE sequence>?",
            (meta["acknowledged"],),
        ).fetchone()
    return dict(mode="outbox", pending=pending[0], oldest_pending_at=pending[1], **meta)


def _quota_recovery_pause(item_count=0, *, body_bytes=0):
    from packages.application.search_cluster_cleaner_audit_cpu import recover
    return recover(item_count, body_bytes=body_bytes)


@contextmanager
def audit_delivery_lock(store):
    """Delivery precedes storage locks, including the migration exclusive pin."""
    path = store.registry.runtime_dir / "cleaner-audit-delivery.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CleanerError("audit_delivery_busy", "Доставка журнала занята", 423) from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def deliver_audit(store, *, limit=MAX_BATCH, budget_ms=250, hook=None):
    # Busy is never evidence of an empty receiver, even if the sender's cached
    # acknowledgement predates a receiver restore. Callers retry, never spin.
    with store.audit_source() as source:
        if source is not None:
            return dict(delivered=0, pending=0, mode='local', receiver_verified=False)
    with audit_delivery_lock(store):
        return _deliver_audit(store, limit=limit, budget_ms=budget_ms, hook=hook)


def _deliver_audit(store, *, limit=MAX_BATCH, budget_ms=250, hook=None, administrative_export=False, journal_observer=None):
    """Receiver cursor is authoritative, including after either DB is restored.

    No transaction spans databases or a network wait. Max 16 events per tick,
    50ms SQLite contention budget, and a progress deadline aborts a long event.
    """
    if not store.separated:
        return dict(delivered=0, mode="legacy")
    hook = hook or (lambda stage, event: None)
    with store.read() as c:
        if local_authority(c) and not administrative_export:
            return dict(delivered=0, pending=0, mode='local', receiver_verified=False)
        meta = dict(c.execute("SELECT * FROM cleaner_audit_source").fetchone())
        # A deadline can interrupt an enlarged preparation and roll back its
        # entire dictionary. On retry use the original independently committed
        # chunks, so a tight but sufficient CPU budget can still make progress.
        wait_reason = c.execute(
            "SELECT reason FROM cleaner_audit_delivery_state WHERE singleton=1"
        ).fetchone()[0]
        maximum = c.execute(
            "SELECT coalesce(max(sequence),0) FROM cleaner_audit_outbox"
        ).fetchone()[0]
    delivered = 0
    try:
        # Both entry points own audit_delivery_lock here. A crashed builder
        # cannot still be writing one of this stream's unpublished images.
        directory = store.registry.runtime_dir / "cleaner-audit-staging"
        if directory.is_dir() and not directory.is_symlink():
            incomplete = re.compile(
                re.escape(meta["stream_id"])
                + r"\.[0-9]+\.[0-9a-f]{64}\.sqlite3\.[0-9a-f]{32}\.tmp(?:-(?:journal|wal|shm))?"
            )
            for file in directory.iterdir():
                if incomplete.fullmatch(file.name) and file.is_file() and not file.is_symlink():
                    file.unlink(missing_ok=True)
        with store.registry.session(
            "operational", mode="ro", operation="cleaner_audit_cursor", timeout_ms=50
        ) as c:
            generation = c.execute(
                "SELECT generation FROM cleaner_audit_receiver"
            ).fetchone()[0]
            receipt = c.execute(
                "SELECT * FROM cleaner_audit_inbox WHERE stream_id=? ORDER BY sequence DESC LIMIT 1",
                (meta["stream_id"],),
            ).fetchone()
            received_ids = _ids(c, receipt["operation_id"]) if receipt else []
        cursor = receipt["sequence"] if receipt else 0
        if generation != meta["receiver_generation"] or cursor > maximum:
            raise CleanerError(
                "audit_generation_mismatch", "Журналы требуют согласования", 409
            )
        if receipt:
            with store.read() as c:
                source = c.execute(
                    "SELECT fingerprint,payload FROM cleaner_audit_outbox WHERE sequence=?",
                    (cursor,),
                ).fetchone()
            if (
                not source
                or source[0] != receipt["fingerprint"]
                or json.loads(source["payload"])["item_ids"]
                != json.loads(receipt["item_ids"])
                or received_ids != json.loads(receipt["item_ids"])
            ):
                raise CleanerError(
                    "audit_identity_conflict",
                    "Восстановленный журнал имеет иной состав",
                    409,
                )
        # Reflect receiver restoration immediately, even if the next write is busy.
        with store.transaction(timeout_ms=50) as c:
            c.execute(
                "UPDATE cleaner_audit_source SET acknowledged=? WHERE singleton=1",
                (cursor,),
            )
        with store.read() as c:
            events = [
                dict(r)
                for r in c.execute(
                    "SELECT sequence FROM cleaner_audit_outbox WHERE sequence>? ORDER BY sequence LIMIT ?",
                    (cursor, min(MAX_BATCH, max(1, int(limit)))),
                )
            ]
        began = time.monotonic()
        transaction_ms = []
        lock_wait_ms = []
        quota_wait_ms = []
        publication_ms = []
        from packages.application.search_cluster_cleaner_audit_stage import (
            configure_receiver,
            materialize,
            publish,
            small_publication,
            stage_payloads,
            stage_queries,
        )

        for header in events:
            if delivered and (time.monotonic() - began) * 1000 >= budget_ms:
                break
            with store.read() as c:
                event = dict(
                    c.execute(
                        "SELECT * FROM cleaner_audit_outbox WHERE sequence=?",
                        (header["sequence"],),
                    ).fetchone()
                )
            event["payload_bytes"] = len(event["payload"].encode("utf-8"))
            stage_path, payload = materialize(store, meta, event)
            small = small_publication(stage_path, compact_prepare=not wait_reason)
            hook("after_stage", event)
            staged_queries = stage_queries(store, stage_path, meta, event, hook=hook, small=small, journal_observer=journal_observer)
            transaction_ms.extend(staged_queries["transaction_ms"])
            if not staged_queries["complete"]:
                return dict(
                    delivered=delivered, acknowledged=cursor, pending=maximum - cursor,
                    transaction_ms=transaction_ms,
                    staged_chunks=staged_queries["staged_chunks"],
                    pending_chunks=staged_queries["pending_chunks"],
                )
            staged = stage_payloads(store, stage_path, meta, event, hook=hook, small=small, journal_observer=journal_observer)
            transaction_ms.extend(staged["transaction_ms"])
            if not staged["complete"]:
                return dict(
                    delivered=delivered,
                    acknowledged=cursor,
                    pending=maximum - cursor,
                    staged_chunks=staged["staged_chunks"],
                    pending_chunks=staged["pending_chunks"],
                    transaction_ms=transaction_ms,
                )
            quota_wait_ms.append(_quota_recovery_pause(len(payload["item_ids"]), body_bytes=event["payload_bytes"]))
            with store.registry.session(
                "operational",
                mode="rw",
                operation="cleaner_audit_event",
                timeout_ms=50,
                isolation_level=None,
            ) as c:
                c.execute(
                    "ATTACH DATABASE ? AS cleaner_stage",
                    (stage_path.as_uri() + "?mode=ro",),
                )
                # The 2,000-item publication revisits the fact and attempt indexes
                # through integrity triggers. Allow up to 16 MiB of main pager
                # cache on this connection only, allocated as pages are used.
                c.execute("PRAGMA main.cache_size=-16384")
                lock_started = time.monotonic()
                transaction_started = None
                committed = False
                try:
                    # This background consumer yields its turn after one short
                    # lock attempt. The generic connection otherwise spends a
                    # full interactive retry interval before checking its budget.
                    configure_receiver(c)
                    hook("before_write_transaction", event)
                    c.begin_immediate_once()
                    transaction_started = time.monotonic()
                    lock_wait_ms.append((transaction_started - lock_started) * 1000)
                    # Reserve 50ms for COMMIT/rollback and filesystem scheduling.
                    deadline = transaction_started + (TRANSACTION_BUDGET_MS - 50) / 1000
                    c.set_progress_handler(lambda: int(time.monotonic() > deadline), 100)
                    if journal_observer:
                        journal_observer(c)
                    publish(c, meta=meta, event=event, payload=payload, small=small)
                    hook("before_receiver_commit", event)
                    commit_started = time.monotonic()
                    c.commit_nowait()
                    committed = True
                    publication_ms.append(dict(
                        kind=event["kind"],
                        sql_ms=(commit_started - transaction_started) * 1000,
                        commit_ms=(time.monotonic() - commit_started) * 1000,
                    ))
                    transaction_ms.append(
                        (time.monotonic() - transaction_started) * 1000
                    )
                    c.set_progress_handler(None, 0)
                    hook("after_write_transaction", dict(event, audit_write_hold_ms=transaction_ms[-1], audit_phase="publication", audit_sql_ms=publication_ms[-1]["sql_ms"], audit_commit_ms=publication_ms[-1]["commit_ms"]))
                    hook("after_event_commit_before_checkpoint", event)
                    sqlite3.Connection.execute(c, "PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                except BaseException as exc:
                    c.set_progress_handler(None, 0)
                    c.rollback()
                    if transaction_started is not None and not committed:
                        exc.audit_write_hold_ms = (time.monotonic() - transaction_started) * 1000
                        exc.audit_phase = "publication"
                    raise
                finally:
                    c.set_progress_handler(None, 0)
            cursor = event["sequence"]
            delivered += 1
            hook("after_receiver_commit", event)
        with store.transaction(timeout_ms=50) as c:
            c.execute(
                "UPDATE cleaner_audit_source SET acknowledged=?,hold_reason='' WHERE singleton=1",
                (cursor,),
            )
            c.execute(
                "UPDATE cleaner_audit_delivery_state SET reason='' WHERE singleton=1"
            )
            c.execute(
                "UPDATE cleaner_audit_reservations SET released=1 WHERE operation_id IN (SELECT operation_id FROM cleaner_audit_outbox GROUP BY operation_id HAVING max(sequence)<=?) AND operation_id IN (SELECT operation_id FROM cleaner_write_operations WHERE state IN('confirmed','rejected'))",
                (cursor,),
            )
        # Canonical immutable events remain; disposable materializations can be rebuilt.
        for path in directory.glob(meta["stream_id"] + ".*.sqlite3"):
            if int(path.name.split(".")[1]) <= cursor:
                path.unlink(missing_ok=True)
        return dict(
            delivered=delivered,
            acknowledged=cursor,
            pending=maximum - cursor,
            transaction_ms=transaction_ms,
            lock_wait_ms=lock_wait_ms,
            quota_wait_ms=quota_wait_ms,
            publication_ms=publication_ms,
            receiver_verified=True,
        )
    except AuditCpuWait:
        with store.transaction(timeout_ms=50) as c:
            c.execute(
                "UPDATE cleaner_audit_delivery_state SET reason='audit_cpu_wait' WHERE singleton=1"
            )
        raise
    except CleanerError as exc:
        with store.transaction(timeout_ms=50) as c:
            c.execute(
                "UPDATE cleaner_audit_source SET hold_reason=? WHERE singleton=1",
                (exc.code,),
            )
        raise
    except sqlite3.Error:
        # Ordinary warehouse contention/time slicing is delivery lag only.
        # It cannot revoke an otherwise current right to submit a new operation.
        with store.transaction(timeout_ms=50) as c:
            c.execute(
                "UPDATE cleaner_audit_delivery_state SET reason='audit_storage_wait' WHERE singleton=1"
            )
        raise


class CleanerRegistryRouter:
    """Choose within the pinned transaction, so a long-lived client cannot bypass cutover."""

    def __init__(self, store):
        self.store = store

    def __getattr__(self, name):
        if name not in {
            "prepare_search_cluster_operation_in_transaction",
            "confirm_search_cluster_items_in_transaction",
            "reject_search_cluster_operation_in_transaction",
        }:
            raise AttributeError(name)

        def call(c, **kwargs):
            if self.store.separated:
                manifest = self.store._audit_manifest()
                if manifest:
                    self.store._validate_audit_source(c, manifest)
                if name == "prepare_search_cluster_operation_in_transaction" and not manifest:
                    expected = c.execute(
                        "SELECT receiver_generation FROM cleaner_audit_source"
                    ).fetchone()[0]
                    try:
                        with self.store.registry.session(
                            "operational",
                            mode="ro",
                            operation="cleaner_audit_generation_fence",
                            timeout_ms=50,
                        ) as receiver:
                            actual = receiver.execute(
                                "SELECT generation FROM cleaner_audit_receiver WHERE singleton=1"
                            ).fetchone()
                        if not actual or actual[0] != expected:
                            raise ValueError("generation mismatch")
                    except (sqlite3.Error, ValueError) as exc:
                        raise CleanerError(
                            "audit_generation_mismatch",
                            "Поколение общего журнала не подтверждено",
                            409,
                        ) from exc
                return getattr(CleanerAuditOutbox(self.store), name)(c, **kwargs)
            from packages.application.change_registry import ChangeRegistryRepository

            return getattr(
                ChangeRegistryRepository(self.store.registry.runtime_dir), name
            )(c, **kwargs)

        return call


def require_dispatch_capacity(store):
    """Early wait gate; final local transaction repeats exact capacity admission."""
    with _audit_reader(store) as (c, authority):
        if c is None:
            return
        meta = c.execute("SELECT * FROM cleaner_audit_source").fetchone()
        pending = c.execute(
            "SELECT count(*) FROM cleaner_audit_outbox WHERE sequence>?",
            (authority['committed_sequence'] if authority else meta["acknowledged"],),
        ).fetchone()[0]
    if (
        not authority and meta["hold_reason"] and meta["hold_reason"] != "audit_storage_wait"
    ) or pending >= MAX_PENDING:
        raise CleanerError(
            "audit_backpressure", "Отправка ожидает свободного журнала", 423
        )
    from packages.application.search_cluster_cleaner_storage_budget import (
        require_headroom,
    )

    require_headroom(store)
