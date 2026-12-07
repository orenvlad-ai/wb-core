"""Private event materialization; one set-based atomic public publication.

All expensive parsing, hashing and per-query domain work occurs in the cleaner
store's private stage. The shared registry sees either the previous complete
operation or the complete next event plus its receipt, never a partial chunk.
"""

from __future__ import annotations
import json
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import uuid

from packages.application import change_registry_search_cluster as domain
from packages.application.change_registry import ensure_change_registry_schema
from packages.contracts.search_cluster_cleaner import (
    Account,
    Target,
    CleanerError,
    canonical,
    digest,
)

TABLES = (
    domain.PAYLOAD_TABLE,
    "change_registry_operations",
    "change_registry_search_cluster_queries",
    "change_registry_items",
    "change_registry_facts",
    "change_registry_fact_links",
    "change_registry_search_cluster_readbacks",
    "change_registry_attempt_events",
)


def materialize(store, meta, event):
    from packages.application.search_cluster_cleaner_audit_transport import (
        MAX_EVENT_BYTES,
        MAX_ITEMS,
    )

    with store.read() as source:
        events = [
            dict(r)
            for r in source.execute(
                "SELECT sequence,kind,fingerprint FROM cleaner_audit_outbox WHERE operation_id=? AND sequence<=? ORDER BY sequence",
                (event["operation_id"], event["sequence"]),
            )
        ]
    if (
        not events
        or events[-1]["fingerprint"] != event["fingerprint"]
        or events[0]["kind"] != "prepare"
    ):
        raise CleanerError(
            "audit_preparation_missing", "Не найдено исходное намерение", 409
        )
    lineage = digest([(r["sequence"], r["fingerprint"]) for r in events])
    directory = store.registry.runtime_dir / "cleaner-audit-staging"
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / (
        meta["stream_id"] + "." + str(event["sequence"]) + "." + lineage + ".sqlite3"
    )
    payload = json.loads(event["payload"])
    if path.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as stage:
            row = stage.execute(
                "SELECT fingerprint,lineage FROM event_identity"
            ).fetchone()
            if row != (event["fingerprint"], lineage):
                raise CleanerError(
                    "audit_identity_conflict", "Частная копия события повреждена", 409
                )
        return path, payload
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    c = sqlite3.connect(temporary)
    c.row_factory = sqlite3.Row
    try:
        ensure_change_registry_schema(c)
        c.execute("CREATE TABLE event_identity(fingerprint TEXT,lineage TEXT)")
        c.execute(
            "CREATE TABLE cleaner_audit_normalized_evidence(singleton INTEGER PRIMARY KEY)"
        )
        c.execute("INSERT INTO cleaner_audit_normalized_evidence VALUES(1)")
        c.commit()
        c.execute("BEGIN IMMEDIATE")
        for header in events:
            with store.read() as source:
                found = source.execute(
                    "SELECT * FROM cleaner_audit_outbox WHERE sequence=?",
                    (header["sequence"],),
                ).fetchone()
            if not found or found["fingerprint"] != header["fingerprint"]:
                raise CleanerError(
                    "audit_identity_conflict",
                    "Исходный журнал изменился во время подготовки",
                    409,
                )
            original = dict(found)
            body = json.loads(original["payload"])
            if (
                len(original["payload"].encode()) > MAX_EVENT_BYTES
                or len(body["item_ids"]) > MAX_ITEMS
                or digest(dict(kind=original["kind"], payload=body))
                != original["fingerprint"]
            ):
                raise CleanerError(
                    "audit_identity_conflict",
                    "Отпечаток исходного события изменился",
                    409,
                )
            args = body["arguments"]
            if args["operation_id"] != event["operation_id"]:
                raise CleanerError(
                    "audit_identity_conflict", "Иная операция в событии", 409
                )
            if original["kind"] == "prepare":
                domain.prepare_in_transaction(
                    c,
                    **dict(
                        args,
                        account=Account(**args["account"]),
                        target=Target(**args["target"]),
                    ),
                )
            elif original["kind"] == "confirm":
                domain.confirm_in_transaction(c, **args)
            elif original["kind"] == "reject":
                domain.reject_in_transaction(c, **args)
            else:
                raise CleanerError("audit_kind_invalid", "Неизвестный вид события", 409)
            ids = sorted(
                r[0]
                for r in c.execute("SELECT change_item_id FROM change_registry_items")
            )
            if ids != body["item_ids"] or not ids:
                raise CleanerError(
                    "audit_items_incomplete", "Неполный ожидаемый состав", 409
                )
        c.execute(
            "INSERT INTO event_identity VALUES(?,?)", (event["fingerprint"], lineage)
        )
        c.commit()
    except BaseException:
        c.rollback()
        c.close()
        temporary.unlink(missing_ok=True)
        raise
    finally:
        c.close()
    with temporary.open("rb") as stream:
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return path, payload


def publish(c, *, meta, event, payload):
    """The attached stage is private and read-only; only main receives writes."""
    from packages.application.search_cluster_cleaner_audit_transport import _ids

    if not c.in_transaction:
        raise RuntimeError("publication transaction required")
    generation = c.execute("SELECT generation FROM cleaner_audit_receiver").fetchone()
    if not generation or generation[0] != meta["receiver_generation"]:
        raise CleanerError(
            "audit_generation_mismatch", "Поколение получателя изменилось", 409
        )
    cursor = c.execute(
        "SELECT coalesce(max(sequence),0) FROM cleaner_audit_inbox WHERE stream_id=?",
        (meta["stream_id"],),
    ).fetchone()[0]
    existing = c.execute(
        "SELECT * FROM cleaner_audit_inbox WHERE stream_id=? AND sequence=?",
        (meta["stream_id"], event["sequence"]),
    ).fetchone()
    if existing:
        if (
            existing["fingerprint"] != event["fingerprint"]
            or existing["operation_id"] != event["operation_id"]
            or json.loads(existing["item_ids"]) != _ids(c, event["operation_id"])
        ):
            raise CleanerError(
                "audit_identity_conflict", "Квитанция имеет иной состав", 409
            )
        return "duplicate"
    if event["sequence"] != cursor + 1:
        raise CleanerError("audit_sequence_gap", "Нужна предыдущая квитанция", 409)
    for row in c.execute(f"SELECT * FROM cleaner_stage.{domain.PAYLOAD_TABLE}"):
        actual = c.execute(
            f"SELECT count(*),coalesce(sum(length(payload)),0) FROM main.{domain.CHUNKS_TABLE} WHERE evidence_digest=?",
            (row["evidence_digest"],),
        ).fetchone()
        if tuple(actual) != (row["chunk_count"], row["byte_count"]):
            raise CleanerError(
                "audit_payload_incomplete",
                "Части доказательства ещё не доставлены",
                409,
            )
    for table in TABLES:
        info = list(c.execute(f'PRAGMA cleaner_stage.table_info("{table}")'))
        columns = [row["name"] for row in info]
        keys = [
            row["name"] for row in sorted(info, key=lambda row: row["pk"]) if row["pk"]
        ]
        join = " AND ".join(f'm."{key}"=s."{key}"' for key in keys)
        different = " OR ".join(
            f'm."{col}" IS NOT s."{col}"'
            for col in columns
            if not (table == domain.EVIDENCE_TABLE and col == "evidence_json")
        )
        # Existing immutable IDs must be identical; never hide conflicts with OR IGNORE.
        conflict = c.execute(
            f'SELECT 1 FROM cleaner_stage."{table}" s JOIN main."{table}" m ON {join} WHERE {different} LIMIT 1'
        ).fetchone()
        if conflict:
            raise CleanerError(
                "audit_identity_conflict",
                "Неизменяемые строки журнала различаются",
                409,
            )
        names = ",".join('"' + col + '"' for col in columns)
        selected = ",".join('s."' + col + '"' for col in columns)
        c.execute(
            f'INSERT INTO main."{table}"({names}) SELECT {selected} FROM cleaner_stage."{table}" s WHERE NOT EXISTS(SELECT 1 FROM main."{table}" m WHERE {join})'
        )
    ids = _ids(c, event["operation_id"])
    if ids != payload["item_ids"]:
        raise CleanerError(
            "audit_items_incomplete", "Состав опубликованных элементов отличается", 409
        )
    c.execute(
        "INSERT INTO cleaner_audit_inbox VALUES(?,?,?,?,?)",
        (
            meta["stream_id"],
            event["sequence"],
            event["operation_id"],
            event["fingerprint"],
            canonical(ids),
        ),
    )
    return "accepted"


def stage_payloads(store, path, meta, event, *, max_transactions=16, hook=None):
    """Private immutable blobs arrive in bounded transactions, without public facts."""
    import hashlib
    import time
    from packages.application.search_cluster_cleaner_audit_transport import (
        TRANSACTION_BUDGET_MS,
    )

    hook = hook or (lambda stage, event: None)
    stage = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    stage.row_factory = sqlite3.Row
    delivered = 0
    times = []
    try:
        present = {}
        # Include incomplete payloads as well; these have no public index marker.
        for payload in stage.execute(f"SELECT * FROM {domain.PAYLOAD_TABLE}"):
            with store.registry.session(
                "operational",
                mode="ro",
                operation="cleaner_audit_payload_resume",
                timeout_ms=50,
            ) as receiver:
                for r in receiver.execute(
                    f"SELECT evidence_digest,chunk_no,content_sha256 FROM {domain.CHUNKS_TABLE} WHERE evidence_digest=?",
                    (payload["evidence_digest"],),
                ):
                    present[(r[0], r[1])] = r[2]
        pending = []
        for row in stage.execute(
            f"SELECT * FROM {domain.CHUNKS_TABLE} ORDER BY evidence_digest,chunk_no"
        ):
            key = (row["evidence_digest"], row["chunk_no"])
            if key in present:
                if present[key] != row["content_sha256"]:
                    raise CleanerError(
                        "audit_identity_conflict",
                        "Отпечаток части доказательства отличается",
                        409,
                    )
            else:
                pending.append(tuple(row))
        for start in range(0, min(len(pending), max_transactions * 8), 8):
            batch = pending[start : start + 8]
            with store.registry.session(
                "operational",
                mode="rw",
                operation="cleaner_audit_payload_chunk",
                timeout_ms=50,
                isolation_level=None,
            ) as c:
                began = time.monotonic()
                deadline = began + TRANSACTION_BUDGET_MS / 1000
                c.set_progress_handler(lambda: int(time.monotonic() > deadline), 100)
                try:
                    sqlite3.Connection.execute(c, "PRAGMA busy_timeout=50")
                    sqlite3.Connection.execute(c, "BEGIN IMMEDIATE")
                    generation = c.execute(
                        "SELECT generation FROM cleaner_audit_receiver"
                    ).fetchone()
                    if not generation or generation[0] != meta["receiver_generation"]:
                        raise CleanerError(
                            "audit_generation_mismatch",
                            "Поколение получателя изменилось",
                            409,
                        )
                    for row in batch:
                        previous = c.execute(
                            f"SELECT payload,content_sha256 FROM {domain.CHUNKS_TABLE} WHERE evidence_digest=? AND chunk_no=?",
                            row[:2],
                        ).fetchone()
                        if previous and tuple(previous) != row[2:]:
                            raise CleanerError(
                                "audit_identity_conflict",
                                "Конфликт части доказательства",
                                409,
                            )
                        if not previous:
                            c.execute(
                                f"INSERT INTO {domain.CHUNKS_TABLE} VALUES(?,?,?,?)",
                                row,
                            )
                    c.commit()
                    times.append((time.monotonic() - began) * 1000)
                except BaseException:
                    c.set_progress_handler(None, 0)
                    c.rollback()
                    raise
                finally:
                    c.set_progress_handler(None, 0)
            delivered += len(batch)
            hook("after_payload_chunk", event)
        complete = delivered == len(pending)
        if complete:
            # Hash outside the warehouse write transaction; immutable rows cannot
            # change between this validation and atomic publication.
            with store.registry.session(
                "operational",
                mode="ro",
                operation="cleaner_audit_payload_verify",
                timeout_ms=50,
            ) as c:
                for expected in stage.execute(f"SELECT * FROM {domain.PAYLOAD_TABLE}"):
                    checksum = hashlib.sha256()
                    count = 0
                    size = 0
                    for row in c.execute(
                        f"SELECT chunk_no,payload,content_sha256 FROM {domain.CHUNKS_TABLE} WHERE evidence_digest=? ORDER BY chunk_no",
                        (expected["evidence_digest"],),
                    ):
                        if (
                            row["chunk_no"] != count
                            or hashlib.sha256(row["payload"]).hexdigest()
                            != row["content_sha256"]
                        ):
                            raise CleanerError(
                                "audit_identity_conflict",
                                "Часть доказательства повреждена",
                                409,
                            )
                        checksum.update(row["payload"])
                        size += len(row["payload"])
                        count += 1
                    if (count, size, checksum.hexdigest()) != (
                        expected["chunk_count"],
                        expected["byte_count"],
                        expected["content_sha256"],
                    ):
                        raise CleanerError(
                            "audit_payload_incomplete", "Доказательство неполно", 409
                        )
                # Validate older inline proofs once, retaining their original rows.
                for row in c.execute(
                    f"SELECT DISTINCT r.evidence_json,r.evidence_digest FROM {domain.EVIDENCE_TABLE} r JOIN change_registry_items i USING(change_item_id) WHERE i.operation_id=?",
                    (event["operation_id"],),
                ):
                    domain.resolve_evidence(
                        c, row["evidence_json"], row["evidence_digest"]
                    )
        return dict(
            complete=complete,
            staged_chunks=delivered,
            pending_chunks=len(pending) - delivered,
            transaction_ms=times,
        )
    finally:
        stage.close()
