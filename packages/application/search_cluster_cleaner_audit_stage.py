"""Private event materialization; one set-based atomic public publication.

All expensive parsing, hashing and per-query domain work occurs in the cleaner
store's private stage. The shared registry sees either the previous complete
operation or the complete next event plus its receipt, never a partial chunk.
"""

from __future__ import annotations
import json
from contextlib import closing, contextmanager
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
    query_hash,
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


def _small_publication(c, schema="main", *, compact_prepare=True):
    """Bound the whole dictionary/proof addition, not each individual batch.

    Counts are bounded before reading any long values. SQLite's BLOB length
    uses stored byte counts, so rejecting a large stage needs no text scan.
    The private stage is immutable between this decision and publication.
    """
    from packages.application.search_cluster_cleaner_audit_transport import MAX_ITEMS

    # A preparation has no proof to copy. A whole compact dictionary can be
    # inserted with its public items in one indexed statement, eliminating
    # up to eight FULL commits with the warehouse writer held.
    combine_dictionary = compact_prepare and not any(
        c.execute(f'SELECT 1 FROM {schema}."{table}" LIMIT 1').fetchone()
        for table in (domain.CHUNKS_TABLE, domain.PAYLOAD_TABLE)
    )
    limits = ((domain.DOMAIN_TABLE, MAX_ITEMS if combine_dictionary else 16),
              (domain.CHUNKS_TABLE, 4), (domain.PAYLOAD_TABLE, 4))
    for table, limit in limits:
        count = c.execute(
            f'SELECT count(*) FROM (SELECT 1 FROM {schema}."{table}" LIMIT ?)',
            (limit + 1,),
        ).fetchone()[0]
        if count > limit:
            return False
    total = c.execute(
        f"SELECT coalesce(sum(length(CAST(query AS BLOB)) + "
        "length(CAST(seller_id AS BLOB)) + length(CAST(account_scope AS BLOB)) "
        f"+ length(query_hash) + 128),0) FROM {schema}.{domain.DOMAIN_TABLE}"
    ).fetchone()[0]
    if combine_dictionary:
        return total <= 512 * 1024
    total += c.execute(
        "SELECT coalesce(sum(length(payload) + length(evidence_digest) + "
        f"length(content_sha256) + 128),0) FROM {schema}.{domain.CHUNKS_TABLE}"
    ).fetchone()[0]
    total += c.execute(
        "SELECT coalesce(sum(length(evidence_digest) + length(content_sha256) "
        f"+ 128),0) FROM {schema}.{domain.PAYLOAD_TABLE}"
    ).fetchone()[0]
    return total <= 32 * 1024


def small_publication(path, *, compact_prepare=True):
    """Decide once on the private image, before obtaining any receiver write lock."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as c:
        return _small_publication(c, compact_prepare=compact_prepare)


def _copy_immutable(c, table):
    """Exact conflict detection and insert share the final receiver transaction."""
    info = list(c.execute(f'PRAGMA cleaner_stage.table_info("{table}")'))
    columns = [row["name"] for row in info]
    keys = [row["name"] for row in sorted(info, key=lambda row: row["pk"]) if row["pk"]]
    join = " AND ".join(f'm."{key}"=s."{key}"' for key in keys)
    different = " OR ".join(
        f'm."{col}" IS NOT s."{col}"' for col in columns
        if not (table == domain.EVIDENCE_TABLE and col == "evidence_json")
    )
    # Drive indexed lookups from the bounded stage. After ANALYZE SQLite may
    # otherwise choose a full scan of years of receiver history under the lock.
    if c.execute(
        f'SELECT 1 FROM cleaner_stage."{table}" s CROSS JOIN main."{table}" m '
        f'ON {join} WHERE {different} LIMIT 1'
    ).fetchone():
        raise CleanerError("audit_identity_conflict", "Неизменяемые строки журнала различаются", 409)
    names = ",".join(f'"{col}"' for col in columns)
    selected = ",".join(f's."{col}"' for col in columns)
    c.execute(
        f'INSERT INTO main."{table}"({names}) SELECT {selected} '
        f'FROM cleaner_stage."{table}" s WHERE NOT EXISTS('
        f'SELECT 1 FROM main."{table}" m WHERE {join})'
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
        # This new file has no readers and is never a recovery source. Installing
        # the schema otherwise syncs a rollback journal for every DDL statement
        # on the same volume as the warehouse. Publish only the closed, fsynced
        # image below. An interrupted .tmp is never selected for delivery.
        c.execute("PRAGMA journal_mode=MEMORY")
        c.execute("PRAGMA synchronous=OFF")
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


def publish(c, *, meta, event, payload, small=False):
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
    if small:
        # Bounded prerequisites become visible together with the public rows and receipt.
        # There is no weaker synchronous mode or acknowledgement boundary.
        _copy_immutable(c, domain.DOMAIN_TABLE)
        _copy_immutable(c, domain.CHUNKS_TABLE)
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
    # A non-prepare event can only follow its acknowledged immutable prepare.
    # Its private stage recreates that same fingerprint-verified lineage. The
    # operation, exact query text and item identities cannot change, so copying
    # and comparing them again adds large text scans without new validation.
    # Exact dictionary text was verified before BEGIN and is immutable. Only
    # completeness of its composite keys is needed under the publication lock.
    missing_query = c.execute(
        f"SELECT 1 FROM cleaner_stage.{domain.DOMAIN_TABLE} s "
        f"LEFT JOIN main.{domain.DOMAIN_TABLE} m "
        "USING(seller_id,account_scope,advert_id,nm_id,query_hash) "
        "WHERE m.query_hash IS NULL LIMIT 1"
    ).fetchone()
    if missing_query:
        raise CleanerError("audit_payload_incomplete", "Словарь запросов неполон", 409)
    excluded = {domain.DOMAIN_TABLE}
    if event["kind"] != "prepare":
        excluded.update({"change_registry_operations", "change_registry_items"})
    tables = (table for table in TABLES if table not in excluded)
    for table in tables:
        _copy_immutable(c, table)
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


def configure_receiver(c):
    """Keep durable shared commits even on SQLite builds with a lower WAL default."""
    if c.execute("PRAGMA main.synchronous").fetchone()[0] < 2:
        c.execute("PRAGMA main.synchronous=FULL")
        if c.execute("PRAGMA main.synchronous").fetchone()[0] < 2:
            raise sqlite3.OperationalError("receiver cannot enable durable commits")
    sqlite3.Connection.execute(c, "PRAGMA busy_timeout=50")
    sqlite3.Connection.execute(c, "PRAGMA wal_autocheckpoint=0")


@contextmanager
def _chunk_writer(store, operation, pending):
    """One connection per bounded batch, with a separate commit for every chunk."""
    if not pending:
        yield None
        return
    with store.registry.session(
        "operational", mode="rw", operation=operation, timeout_ms=50, isolation_level=None,
    ) as c:
        configure_receiver(c)
        yield c
        # Transactions have ended before the warehouse witness or the CPU wait
        # between chunks. Backfill the WAL once after this group of <=16 commits.
        sqlite3.Connection.execute(c, "PRAGMA main.wal_checkpoint(PASSIVE)").fetchone()


def stage_queries(store, path, meta, event, *, max_transactions=16, hook=None, small=False, journal_observer=None):
    """Preload only immutable dictionary rows; no operation/item/fact is visible."""
    import time
    from packages.application.search_cluster_cleaner_audit_transport import (
        _quota_recovery_pause, TRANSACTION_BUDGET_MS,
    )
    hook = hook or (lambda stage, event: None)
    keys = "seller_id=? AND account_scope=? AND advert_id=? AND nm_id=? AND query_hash=?"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as stage:
        rows = list(stage.execute(f"SELECT * FROM {domain.DOMAIN_TABLE}"))
    pending = []
    with store.registry.session(
        "operational", mode="ro", operation="cleaner_audit_query_check", timeout_ms=50,
    ) as receiver:
        for row in rows:
            if query_hash(row[5]) != row[4]:
                raise CleanerError("audit_identity_conflict", "Отпечаток запроса отличается", 409)
            old = receiver.execute(
                f"SELECT query FROM {domain.DOMAIN_TABLE} WHERE {keys}", row[:5],
            ).fetchone()
            if old and old[0] != row[5]:
                raise CleanerError("audit_identity_conflict", "Словарь запросов отличается", 409)
            if not old:
                pending.append(row)
    if small:
        return dict(complete=True, transaction_ms=[], staged_chunks=0, pending_chunks=0)
    batches = []
    batch, size = [], 0
    for row in pending:
        weight = len(canonical(row).encode("utf-8"))
        if batch and (size + weight > 512 * 1024 or len(batch) >= 256):
            batches.append((batch, size))
            batch, size = [], 0
        batch.append(row)
        size += weight
    if batch:
        batches.append((batch, size))
    times = []
    with _chunk_writer(store, "cleaner_audit_query_chunk", batches) as c:
        for batch, body_bytes in batches[:max_transactions]:
            _quota_recovery_pause(len(batch), body_bytes=body_bytes)
            hook("before_write_transaction", event)
            c.begin_immediate_once()
            began = time.monotonic()
            deadline = began + (TRANSACTION_BUDGET_MS - 50) / 1000
            c.set_progress_handler(lambda: int(time.monotonic() > deadline), 100)
            try:
                generation = c.execute("SELECT generation FROM cleaner_audit_receiver").fetchone()
                if not generation or generation[0] != meta["receiver_generation"]:
                    raise CleanerError("audit_generation_mismatch", "Поколение получателя изменилось", 409)
                if journal_observer:
                    journal_observer(c)
                for row in batch:
                    old = c.execute(
                        f"SELECT query FROM {domain.DOMAIN_TABLE} WHERE {keys}", row[:5],
                    ).fetchone()
                    if old and old[0] != row[5]:
                        raise CleanerError("audit_identity_conflict", "Словарь запросов отличается", 409)
                    if not old:
                        c.execute(f"INSERT INTO {domain.DOMAIN_TABLE} VALUES(?,?,?,?,?,?)", row)
                commit_started = time.monotonic()
                c.commit_nowait()
                times.append((time.monotonic() - began) * 1000)
            except BaseException as exc:
                c.set_progress_handler(None, 0)
                c.rollback()
                exc.audit_write_hold_ms = (time.monotonic() - began) * 1000
                exc.audit_phase = "query_chunk"
                raise
            finally:
                c.set_progress_handler(None, 0)
            hook("after_write_transaction", dict(event, audit_write_hold_ms=times[-1], audit_phase="query_chunk", audit_sql_ms=(commit_started-began)*1000, audit_commit_ms=times[-1]-(commit_started-began)*1000))
            hook("after_query_commit_before_checkpoint", event)
            hook("after_query_chunk", event)
    return dict(
        complete=len(batches) <= max_transactions, transaction_ms=times,
        staged_chunks=min(len(batches), max_transactions),
        pending_chunks=max(0, len(batches) - max_transactions),
    )


def stage_payloads(store, path, meta, event, *, max_transactions=16, hook=None, small=False, journal_observer=None):
    """Private immutable blobs arrive in bounded transactions, without public facts."""
    import hashlib
    import time
    from packages.application.search_cluster_cleaner_audit_transport import (
        TRANSACTION_BUDGET_MS, _quota_recovery_pause,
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
        if small:
            # Validate the complete private proof below; copy and exact conflict
            # checks occur together with the public rows in publish().
            pending = []
        item_count = stage.execute("SELECT count(*) FROM change_registry_items").fetchone()[0]
        with _chunk_writer(store, "cleaner_audit_payload_chunk", pending) as c:
            for start in range(0, min(len(pending), max_transactions * 8), 8):
                batch = pending[start : start + 8]
                _quota_recovery_pause(item_count, body_bytes=sum(len(row[2]) for row in batch))
                began = None
                committed = False
                try:
                    hook("before_write_transaction", event)
                    c.begin_immediate_once()
                    began = time.monotonic()
                    deadline = began + (TRANSACTION_BUDGET_MS - 50) / 1000
                    c.set_progress_handler(lambda: int(time.monotonic() > deadline), 100)
                    generation = c.execute(
                        "SELECT generation FROM cleaner_audit_receiver"
                    ).fetchone()
                    if not generation or generation[0] != meta["receiver_generation"]:
                        raise CleanerError(
                            "audit_generation_mismatch",
                            "Поколение получателя изменилось",
                            409,
                        )
                    if journal_observer:
                        journal_observer(c)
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
                    commit_started = time.monotonic()
                    c.commit_nowait()
                    committed = True
                    times.append((time.monotonic() - began) * 1000)
                    c.set_progress_handler(None, 0)
                    hook("after_write_transaction", dict(event, audit_write_hold_ms=times[-1], audit_phase="payload_chunk", audit_sql_ms=(commit_started-began)*1000, audit_commit_ms=times[-1]-(commit_started-began)*1000))
                    hook("after_chunk_commit_before_checkpoint", event)
                except BaseException as exc:
                    c.set_progress_handler(None, 0)
                    c.rollback()
                    if began is not None and not committed:
                        exc.audit_write_hold_ms = (time.monotonic() - began) * 1000
                        exc.audit_phase = "payload_chunk"
                    raise
                finally:
                    c.set_progress_handler(None, 0)
                delivered += len(batch)
                hook("after_payload_chunk", event)
        complete = delivered == len(pending)
        if complete:
            # DELETE readers must release their SH lock before Python hashing.
            # Each keyset page is <=8 * 32KiB and its cursor/connection is closed
            # before verification, checkpoints, or a cooperative CPU wait.
            for expected in stage.execute(f"SELECT * FROM {domain.PAYLOAD_TABLE}"):
                checksum = hashlib.sha256()
                count = 0
                size = 0
                while True:
                    _quota_recovery_pause()
                    if small:
                        page = stage.execute(
                            f"SELECT chunk_no,payload,content_sha256 FROM {domain.CHUNKS_TABLE} "
                            "WHERE evidence_digest=? AND chunk_no>=? ORDER BY chunk_no LIMIT 8",
                            (expected["evidence_digest"], count),
                        ).fetchall()
                    else:
                        with store.registry.session(
                            "operational", mode="ro",
                            operation="cleaner_audit_payload_verify_page", timeout_ms=50,
                        ) as c:
                            page = c.execute(
                                f"SELECT chunk_no,payload,content_sha256 FROM {domain.CHUNKS_TABLE} "
                                "WHERE evidence_digest=? AND chunk_no>=? ORDER BY chunk_no LIMIT 8",
                                (expected["evidence_digest"], count),
                            ).fetchall()
                    if not page:
                        break
                    hook("before_payload_hash", event)
                    for row in page:
                        if (
                            row["chunk_no"] != count
                            or hashlib.sha256(row["payload"]).hexdigest()
                            != row["content_sha256"]
                        ):
                            raise CleanerError(
                                "audit_identity_conflict", "Часть доказательства повреждена", 409,
                            )
                        checksum.update(row["payload"])
                        size += len(row["payload"])
                        count += 1
                if (count, size, checksum.hexdigest()) != (
                    expected["chunk_count"], expected["byte_count"], expected["content_sha256"],
                ):
                    raise CleanerError("audit_payload_incomplete", "Доказательство неполно", 409)
            # Select identities without sorting or deduplicating multi-MiB JSON.
            # Old inline data is decoded only AFTER closing the shared reader.
            with store.registry.session(
                "operational", mode="ro", operation="cleaner_audit_old_proof_ids", timeout_ms=50,
            ) as c:
                originals = c.execute(
                    f"SELECT min(r.evidence_id),r.evidence_digest FROM {domain.EVIDENCE_TABLE} r "
                    "JOIN change_registry_items i USING(change_item_id) "
                    "WHERE i.operation_id=? GROUP BY r.evidence_digest",
                    (event["operation_id"],),
                ).fetchall()
            for evidence_id, evidence_digest in originals:
                _quota_recovery_pause()
                with store.registry.session(
                    "operational", mode="ro", operation="cleaner_audit_old_proof_read", timeout_ms=50,
                ) as c:
                    encoded = c.execute(
                        f"SELECT evidence_json FROM {domain.EVIDENCE_TABLE} WHERE evidence_id=?",
                        (evidence_id,),
                    ).fetchone()[0]
                hook("before_payload_hash", event)
                try:
                    # Normalized proof bytes in main were already verified above.
                    # Resolve against the complete private stage, never hold a
                    # shared DELETE reader during JSON/hash work.
                    domain.resolve_evidence(stage, encoded, evidence_digest)
                except (ValueError, KeyError, TypeError) as exc:
                    raise CleanerError("audit_identity_conflict", "Доказательство отличается", 409) from exc
        return dict(
            complete=complete,
            staged_chunks=delivered,
            pending_chunks=len(pending) - delivered,
            transaction_ms=times,
        )
    finally:
        stage.close()
