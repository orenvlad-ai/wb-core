"""Durable cleaner-only audit transport. Never calls WB or the price observer.

The local mirror preserves the registry's deterministic operation/item/fact IDs.
Immutable events and that mirror commit with dispatch intent. Receiver receipts
commit with the complete item set; sender acknowledgements are only a UI cache.
"""

from __future__ import annotations
from dataclasses import asdict
import json
import sqlite3
import time
import uuid

from packages.application import change_registry_search_cluster as domain
from packages.contracts.search_cluster_cleaner import (
    Account,
    Target,
    CleanerError,
    canonical,
    digest,
)

MAX_BATCH = 16
MAX_PENDING = 10000
MAX_EVENT_BYTES = 8 * 1024 * 1024
MAX_ITEMS = 2000

OUTBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS cleaner_audit_source(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), stream_id TEXT NOT NULL,
 receiver_generation TEXT NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0,
 hold_reason TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS cleaner_audit_outbox(
 sequence INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN('prepare','confirm','reject')), payload TEXT NOT NULL,
 fingerprint TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS cleaner_audit_outbox_no_update BEFORE UPDATE ON cleaner_audit_outbox
 BEGIN SELECT RAISE(ABORT,'immutable audit event'); END;
CREATE TRIGGER IF NOT EXISTS cleaner_audit_outbox_no_delete BEFORE DELETE ON cleaner_audit_outbox
 BEGIN SELECT RAISE(ABORT,'immutable audit event'); END;
"""
INBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS cleaner_audit_receiver(singleton INTEGER PRIMARY KEY CHECK(singleton=1), generation TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cleaner_audit_inbox(
 stream_id TEXT NOT NULL, sequence INTEGER NOT NULL, operation_id TEXT NOT NULL,
 fingerprint TEXT NOT NULL, item_ids TEXT NOT NULL, PRIMARY KEY(stream_id,sequence));
"""


def initialize_audit_receiver(registry):
    from packages.application.change_registry import ensure_change_registry_schema

    with registry.session(
        "operational", mode="rw", operation="cleaner_audit_install"
    ) as c:
        ensure_change_registry_schema(c)
        c.executescript(INBOX_SCHEMA)
        c.execute(
            "INSERT OR IGNORE INTO cleaner_audit_receiver VALUES(1,?)",
            (uuid.uuid4().hex,),
        )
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

    def _append(self, c, kind, args):
        meta = c.execute(
            "SELECT * FROM cleaner_audit_source WHERE singleton=1"
        ).fetchone()
        if not meta:
            raise CleanerError(
                "audit_uninitialized", "Журнал чистки не инициализирован", 409
            )
        if kind == "prepare":
            pending = c.execute(
                "SELECT count(*) FROM cleaner_audit_outbox WHERE sequence>?",
                (meta["acknowledged"],),
            ).fetchone()[0]
            if meta["hold_reason"] or pending >= MAX_PENDING:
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


def audit_status(store):
    if not store.separated:
        return dict(mode="legacy", pending=0, acknowledged=0)
    with store.read() as c:
        meta = dict(c.execute("SELECT * FROM cleaner_audit_source").fetchone())
        pending = c.execute(
            "SELECT count(*),min(created_at) FROM cleaner_audit_outbox WHERE sequence>?",
            (meta["acknowledged"],),
        ).fetchone()
    return dict(mode="outbox", pending=pending[0], oldest_pending_at=pending[1], **meta)


def deliver_audit(store, *, limit=MAX_BATCH, budget_ms=250, hook=None):
    """Receiver cursor is authoritative, including after either DB is restored.

    No transaction spans databases or a network wait. Max 16 events per tick,
    50ms SQLite contention budget, and a progress deadline aborts a long event.
    """
    if not store.separated:
        return dict(delivered=0, mode="legacy")
    hook = hook or (lambda stage, event: None)
    with store.read() as c:
        meta = dict(c.execute("SELECT * FROM cleaner_audit_source").fetchone())
        maximum = c.execute(
            "SELECT coalesce(max(sequence),0) FROM cleaner_audit_outbox"
        ).fetchone()[0]
    delivered = 0
    try:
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
                    "SELECT * FROM cleaner_audit_outbox WHERE sequence>? ORDER BY sequence LIMIT ?",
                    (cursor, min(MAX_BATCH, max(1, int(limit)))),
                )
            ]
        began = time.monotonic()
        for event in events:
            if delivered and (time.monotonic() - began) * 1000 >= budget_ms:
                break
            with store.registry.session(
                "operational",
                mode="rw",
                operation="cleaner_audit_event",
                timeout_ms=50,
                isolation_level=None,
            ) as c:
                deadline = time.monotonic() + min(250, max(1, budget_ms)) / 1000
                c.set_progress_handler(lambda: int(time.monotonic() > deadline), 100)
                try:
                    # This background consumer yields its turn after one short
                    # lock attempt. The generic connection otherwise spends a
                    # full interactive retry interval before checking its budget.
                    sqlite3.Connection.execute(c, "PRAGMA busy_timeout=50")
                    sqlite3.Connection.execute(c, "BEGIN IMMEDIATE")
                    accept_event(
                        c,
                        stream_id=meta["stream_id"],
                        receiver_generation=meta["receiver_generation"],
                        event=event,
                    )
                    hook("before_receiver_commit", event)
                    c.commit()
                except BaseException:
                    c.set_progress_handler(None, 0)
                    c.rollback()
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
        return dict(delivered=delivered, acknowledged=cursor, pending=maximum - cursor)
    except CleanerError as exc:
        with store.transaction(timeout_ms=50) as c:
            c.execute(
                "UPDATE cleaner_audit_source SET hold_reason=? WHERE singleton=1",
                (exc.code,),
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
                if name == "prepare_search_cluster_operation_in_transaction":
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
                return getattr(CleanerAuditOutbox(), name)(c, **kwargs)
            from packages.application.change_registry import ChangeRegistryRepository

            return getattr(
                ChangeRegistryRepository(self.store.registry.runtime_dir), name
            )(c, **kwargs)

        return call
