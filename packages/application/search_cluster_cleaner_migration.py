"""Explicit single-owner cleaner shadow, cutover and lossless held rollback.

No automatic startup migration and no WB calls. The external AdmissionGuard is
never copied: its seals survive DB restore, migration, and rollback. Every switch
ends held; explicit recovery activation is a separate, reviewed step.
"""

from __future__ import annotations
from contextlib import ExitStack, closing, contextmanager, nullcontext
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import uuid

from packages.application.storage_registry import generation_pin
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


def _cleaner_schema(conn, tables):
    """Separate business DDL from the native revision contract of this physical DB."""
    from packages.application import dependency_proof as proof
    wanted = set(tables)
    schema = {table: [] for table in tables}
    revision_triggers = {table: {} for table in tables}
    for typ, name, table, sql in conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
    ):
        if table not in wanted:
            continue
        if typ == 'trigger' and name.startswith(proof.PREFIX):
            revision_triggers[table][name] = sql
        elif typ in ('table', 'index', 'trigger'):
            schema[table].append((typ, name, sql))
    registered = set()
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (proof.REVISIONS,)).fetchone():
        registered = {row[0] for row in conn.execute(f'SELECT table_name FROM "{proof.REVISIONS}"')}
    for table in tables:
        expected = dict(proof._trigger(table, event) for event in ('INSERT', 'UPDATE', 'DELETE'))
        if revision_triggers[table] != (expected if table in registered else {}):
            raise CleanerError('migration_dependency_schema', 'Не подтверждены триггеры ревизий ' + table, 409)
    return schema, revision_triggers


def _bump_revision(conn, table):
    from packages.application.dependency_proof import REVISIONS
    row = conn.execute(f'UPDATE "{REVISIONS}" SET revision=revision+1 WHERE table_name=?', (table,))
    if row.rowcount != 1:
        raise CleanerError('migration_dependency_schema', 'Потеряна ревизия ' + table, 409)


def _changed_tables(source, target, *, source_inventory=None):
    tables = _tables(source)
    source_schema, _ = _cleaner_schema(source, tables)
    target_schema, _ = _cleaner_schema(target, tables)
    source_rows = (source_inventory or _inventory(source))['tables']
    target_rows = _inventory(target)['tables']
    return [t for t in tables if target_rows.get(t) != source_rows[t] or target_schema[t] != source_schema[t]]


def _copy_cleaner(source, target, *, replace=False, inventory=None, changed=None):
    tables = _tables(source)
    schema, _ = _cleaner_schema(source, tables)
    target_revisions = {}
    if replace:
        # The final budget and copy run under the same receiver BEGIN IMMEDIATE.
        _, target_revisions = _cleaner_schema(target, tables)
        tables = changed if changed is not None else _changed_tables(source, target, source_inventory=inventory)
    for table in tables:
        if replace:
            target.execute(f'DROP TABLE IF EXISTS "{table}"')
        target.execute(next(sql for typ, _, sql in schema[table] if typ == 'table'))
        # Build empty indexes first. Inserting rows maintains their B-trees
        # incrementally instead of sorting a second table-sized copy in /tmp.
        for typ, _, sql in schema[table]:
            if typ == 'index' and sql:
                target.execute(sql)
        _transfer_rows(source.execute(f'SELECT * FROM "{table}"'), target, table)
    for table in tables:
        for typ, _, sql in schema[table]:
            if typ == 'trigger':
                target.execute(sql)
        if target_revisions.get(table):
            for sql in target_revisions[table].values():
                target.execute(sql)
            _bump_revision(target, table)
    # Compile all three operations, including UPDATE OF column triggers. Nothing
    # is executed; missing external tables referenced by any copied trigger fail.
    for table in tables:
        names = [row[1].replace('"','""') for row in target.execute(f'PRAGMA table_info("{table}")')]
        updates = ','.join(f'"{col}"="{col}"' for col in names)
        for sql in (f'INSERT INTO "{table}" DEFAULT VALUES', f'UPDATE "{table}" SET {updates} WHERE 0',
                    f'DELETE FROM "{table}" WHERE 0'):
            target.execute('EXPLAIN ' + sql).close()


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


def _seed_history(c, *, append=None):
    """Retain replayable preparation/proofs for all pre-cutover admitted IDs."""
    append = append or CleanerAuditOutbox()._append
    for op in c.execute(
        "SELECT * FROM cleaner_write_operations WHERE dispatch_count=1 ORDER BY created_at,operation_id"
    ):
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
        append(c, "prepare", args)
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
                append(
                    c,
                    "reject",
                    dict(
                        operation_id=op["operation_id"],
                        observed_at=row["observed_at"],
                        evidence=evidence,
                    ),
                )
            else:
                append(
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
    _sync_directory(path.parent)


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _retire_shadow_intent(path):
    path.unlink()
    _sync_directory(path.parent)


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


def _journal_identity(path):
    journal = Path(str(path) + '-journal')
    fd = os.open(journal, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        status = os.fstat(fd)
        header = os.read(fd, 28)
        if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1 or len(header) != 28:
            raise CleanerError('migration_journal_identity', 'Журнал SQLite не опознан', 409)
        # SQLite writes a random checksum nonce at byte 12 when the transaction
        # starts. Magic and record count change when the dirty pages spill.
        return dict(device=status.st_dev, inode=status.st_ino, header=header[12:28].hex())
    finally:
        os.close(fd)


def _record_journal(c, path, intent, intent_path):
    if c.execute('PRAGMA journal_mode').fetchone()[0].lower() not in {'delete', 'persist', 'truncate'}:
        return
    # Dirty only the header, with the existing value, before any DDL/data can
    # spill. Persist this particular transaction's journal identity first.
    version = c.execute('PRAGMA user_version').fetchone()[0]
    c.execute(f'PRAGMA user_version={version}')
    intent['sqlite_journal'] = _journal_identity(path)
    _save(intent_path, intent)


def _hot_journal(path):
    if not Path(str(path) + '-journal').exists():
        return False
    try:
        with closing(_connect(path, ro=True)) as c:
            c.execute('SELECT count(*) FROM sqlite_schema').fetchone()
        return False
    except sqlite3.OperationalError as exc:
        code = getattr(exc, 'sqlite_errorcode', None)
        if (code is not None and code & 255 == 8) or (code is None and str(exc) == 'attempt to write a readonly database'):
            return True
        raise


def _native_recovery(path, intent):
    if intent.get('sqlite_journal') != _journal_identity(path):
        raise CleanerError('migration_journal_identity', 'Горячий журнал не принадлежит принятой транзакции', 409)
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0.05)) as c:
        c.execute('PRAGMA query_only=ON')
        c.execute('SELECT count(*) FROM sqlite_schema').fetchone()


def _receiver_generation(c):
    if c.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='cleaner_audit_receiver'").fetchone():
        row = c.execute('SELECT generation FROM cleaner_audit_receiver WHERE singleton=1').fetchone()
        if row:
            return row[0]
    return None


def _file_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def _shadow_history_digest(c, *, local):
    queries = _history_queries()
    if local:
        for row in c.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name GLOB 'cleaner_audit_*'"):
            queries[row[0]] = f'SELECT * FROM "{row[0]}"'
    checksums = {}
    for table, query in queries.items():
        # Each domain table has a stable SQLite primary key, including chunks.
        columns = list(c.execute(f'PRAGMA table_info("{table}")'))
        if not columns:
            continue
        keys = [r[1] for r in sorted(columns, key=lambda r: r[5]) if r[5]]
        if not keys:
            raise CleanerError('shadow_stale', 'Не подтверждён ключ журнала ' + table, 409)
        order = ','.join('"' + k.replace('"', '""') + '"' for k in keys)
        checksum = hashlib.sha256()
        for row in c.execute('SELECT * FROM (' + query.partition(' ORDER BY ')[0] + ') ORDER BY ' + order):
            values = [dict(blob_sha256=hashlib.sha256(v).hexdigest()) if isinstance(v, bytes) else v for v in row]
            checksum.update(canonical(values).encode() + b'\n')
        checksums[table] = checksum.hexdigest()
    return digest(checksums)


def _read_ready_shadow(source, destination, ready):
    with closing(_connect(source, ro=True)) as current, closing(_connect(destination, ro=True)) as shadow:
        current.execute('BEGIN')
        shadow.execute('BEGIN')
        generation = shadow.execute('SELECT receiver_generation FROM cleaner_audit_source WHERE singleton=1').fetchone()
        for db, local in ((current, False), (shadow, True)):
            _verify_linked_payloads(db)
            if (_inventory(db)['digest'] != ready['digest']
                    or digest(_cleaner_schema(db, _tables(db))[0]) != ready['schema_digest']
                    or _shadow_history_digest(db, local=local) != ready['local_history' if local else 'source_history']):
                raise CleanerError('shadow_stale', 'Изменилось содержимое подтверждённой теневой копии или источника', 409)
        if _receiver_generation(current) != ready['receiver_generation'] or tuple(generation or ()) != (ready['receiver_generation'],):
            raise CleanerError('audit_generation_mismatch', 'Изменилось поколение журнала теневой копии', 409)


def _reset_shadow(destination, intent):
    # All callers hold the cleaner owner lock. No published receipt has named
    # this UUID since creation, and its original inode is still at the path.
    identity = destination.lstat()
    if (not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 1
            or [identity.st_dev, identity.st_ino] != intent['stage_inode']):
        raise CleanerError('shadow_stale', 'Изменился файл незавершённой теневой копии', 409)
    for suffix in ('-journal', '-wal', '-shm'):
        sibling = Path(str(destination) + suffix)
        if sibling.is_symlink() or (sibling.exists() and (not sibling.is_file() or sibling.stat().st_nlink != 1)):
            raise CleanerError('shadow_stale', 'Изменился журнал частной теневой копии', 409)
    for suffix in ('-journal', '-wal', '-shm'):
        Path(str(destination) + suffix).unlink(missing_ok=True)
    with destination.open('r+b') as out:
        out.truncate(0)
        os.fsync(out.fileno())


def _retained_file(path):
    status = path.lstat()
    if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
        raise CleanerError('shadow_stale', 'Не подтверждён обычный файл теневой копии', 409)
    return dict(device=status.st_dev, inode=status.st_ino, size=status.st_size, mtime_ns=status.st_mtime_ns)


def _returned_from_shadow(store, guard, state, old_path, source, identity, generation):
    # Only a completed transfer can attest the replacement inode previously
    # verified as the authoritative rollback source. Never open this old image
    # for a new build; the current operational owner supplies every input.
    transfer = _transition(store, guard) if guard else None
    if not transfer or transfer.get('kind') != 'rollback' or transfer.get('phase') != 'done':
        return False
    owner = transfer.get('result')
    matches = (transfer.get('source') == str(old_path) and transfer.get('destination') == str(source)
            and transfer.get('retained_source_file') == identity and owner is not None
            and state.get('storage_owner') == owner and owner.get('transition_id') == transfer.get('id')
            and owner.get('state') == 'rollback' and transfer.get('previous_manifest', {}).get('path') == old_path.name
            and transfer.get('receiver_binding') == _receiver_binding(store.registry, source, generation))
    if not matches:
        return False
    with closing(_connect(source, ro=True)) as current:
        return _receiver_generation(current) == generation


def _retired_shadow_path(directory, evidence):
    return directory / ('cleaner-shadow-retired-' + hashlib.sha256(evidence.encode()).hexdigest() + '.json')


def shadow_import(store, guard=None, *, evidence):
    if not evidence.strip():
        raise ValueError('evidence required')
    runtime = store.registry.runtime_dir
    from packages.application.search_cluster_cleaner_storage_budget import require_headroom
    with (guard._lock() if guard else nullcontext()), _exclusive(store), generation_pin(runtime):
        marker = runtime / 'cleaner_storage_transition.json'
        if marker.exists() and json.loads(marker.read_bytes()).get('pending'):
            raise CleanerError('storage_transition_pending', 'Сначала завершите исходное переключение', 423)
        if store.separated:
            raise CleanerError('already_separated', 'Чистка уже отделена', 409)
        source = store.path
        state = guard._load() if guard else {}
        if guard:
            guard._previous_stopped(state)
            guard._verify_storage_transition()
            if state.get('storage_path', str(source)) != str(source):
                raise CleanerError('external_hold', 'Иной владелец внешнего допуска', 409)
        binding = dict(receiver=_receiver_binding(store.registry, source, None),
                       admission=str(guard.directory) if guard else None, guard=digest(state),
                       manifest=_file_digest(store.manifest_path))
        intent_path = (guard.directory if guard else runtime) / 'cleaner-shadow-build.json'
        receipt_path = runtime / 'cleaner_shadow_receipt.json'
        intent = json.loads(intent_path.read_bytes()) if intent_path.exists() else None
        retired = _retired_shadow_path(intent_path.parent, evidence).exists()
        superseded = None
        if intent:
            token = uuid.UUID(hex=intent['id']).hex
            destination = runtime / ('cleaner-shadow-' + token + '.sqlite3')
            receipt = json.loads(receipt_path.read_bytes()) if receipt_path.exists() else {}
            ready = intent.get('ready_receipt')
            published = receipt.get('path') == destination.name
            if published or ready:
                if not ready or ready['path'] != destination.name or (published and ready != receipt):
                    raise CleanerError('shadow_stale', 'Не подтверждена квитанция готовой теневой копии', 409)
                same_request = ready['evidence'] == evidence
                if not published and (not same_request or retired):
                    raise CleanerError('shadow_stale', 'Сначала требуется исходный запрос незавершённой публикации', 409)
                identity = _retained_file(destination)
                if [identity['device'], identity['inode']] != intent['stage_inode']:
                    if (same_request or not published or not _returned_from_shadow(
                            store, guard, state, destination, source, identity, ready['receiver_generation'])):
                        raise CleanerError('shadow_stale', 'Не подтверждён файл готовой теневой копии', 409)
                if not published or same_request:
                    if intent['binding'] != binding or (not published and _file_digest(receipt_path) != intent['previous_receipt']):
                        raise CleanerError('shadow_stale', 'Изменился исходный владелец готовой копии', 409)
                    _read_ready_shadow(source, destination, ready)
                    if not published:
                        _save(receipt_path, ready)
                    if same_request:
                        return ready
                # Keep the current confirmed file and receipt when a new request
                # starts. Only replace the external intent after its preflight.
                superseded = dict(evidence=ready['evidence'], id=token, receipt_digest=digest(ready))
                intent = None
        if retired:
            raise CleanerError('shadow_stale', 'Этот запрос уже завершён и заменён новым переносом', 409)
        if intent:
            if intent['binding'] != binding or intent.get('evidence') != evidence:
                raise CleanerError('shadow_stale', 'Изменился запрос или владелец незавершённой теневой копии', 409)
            if _file_digest(receipt_path) != intent['previous_receipt']:
                raise CleanerError('shadow_stale', 'Изменилась прежняя квитанция теневой копии', 409)
            if _hot_journal(source):
                if not guard or not state['hold'] or state.get('manual_capability'):
                    raise CleanerError('external_hold', 'Для восстановления требуется исходный закрытый допуск', 409)
                _stopped_legacy(store, guard)
                _native_recovery(source, intent)
                with closing(_connect(source, ro=True)) as reader:
                    if _receiver_generation(reader) != intent['receiver_before']:
                        raise CleanerError('audit_generation_mismatch', 'Изменился получатель теневой копии', 409)
            _reset_shadow(destination, intent)
        with closing(_connect(source, ro=True)) as reader:
            reader.execute('BEGIN')
            _verify_linked_payloads(reader)
            if guard:
                _verify_seals(state, reader)
        budget = require_headroom(store, migration=True, phase='shadow')
        if not intent:
            if superseded:
                fence = _retired_shadow_path(intent_path.parent, superseded['evidence'])
                if fence.exists():
                    if json.loads(fence.read_bytes()) != superseded:
                        raise CleanerError('shadow_stale', 'Не совпала прежняя квитанция запроса', 409)
                else:
                    _save(fence, superseded)
            token = uuid.uuid4().hex
            destination = runtime / ('cleaner-shadow-' + token + '.sqlite3')
            fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            try:
                identity = os.fstat(fd)
                os.fsync(fd)
                _sync_directory(runtime)
                intent = dict(id=token, evidence=evidence, binding=binding, previous_receipt=_file_digest(receipt_path),
                              stage_inode=[identity.st_dev, identity.st_ino])
                _save(intent_path, intent)
            finally:
                os.close(fd)
        def journal_observer(c):
            intent['receiver_before'] = _receiver_generation(c)
            _record_journal(c, source, intent, intent_path)
        receiver = initialize_audit_receiver(store.registry, journal_observer=journal_observer)
        try:
            receipt = _build_shadow(store, source, destination, receiver, budget, evidence)
        except BaseException:
            _reset_shadow(destination, intent)
            _retire_shadow_intent(intent_path)
            destination.unlink()
            _sync_directory(runtime)
            raise
        # The SQLite commit and close precede the cross-volume ready witness.
        # A lost publication reply can always replay just the exact receipt.
        _sync_directory(runtime)
        intent['ready_receipt'] = receipt
        _save(intent_path, intent)
        _save(receipt_path, receipt)
        return receipt


def _verify_linked_payloads(conn, *, allow_staged=False):
    from packages.application import change_registry_search_cluster as domain
    from packages.application.change_registry import canonical_json
    domain.verify_tracked_payload_pair(conn)
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (domain.PAYLOAD_TABLE,)).fetchone():
        return
    # Administrative transfer can carry a payload even while its historical
    # readback is still inline. Check each selected payload just once, using
    # the same decoding, chunk checksums and digest as a real reference read.
    if not conn.execute(
        f'SELECT EXISTS(SELECT 1 FROM {domain.PAYLOAD_TABLE}) OR EXISTS(SELECT 1 FROM {domain.CHUNKS_TABLE})'
    ).fetchone()[0]:
        return
    readbacks = _history_queries()[domain.EVIDENCE_TABLE]
    linked = f'SELECT DISTINCT evidence_digest FROM ({readbacks})'
    # Start with the transferred readbacks. The two primary-key probes need
    # neither foreign payloads nor the bytes of a partially staged chunk.
    for key, has_metadata in conn.execute(f'''
        SELECT r.evidence_digest, p.evidence_digest IS NOT NULL
        FROM ({linked}) r LEFT JOIN {domain.PAYLOAD_TABLE} p USING(evidence_digest)
        WHERE p.evidence_digest IS NOT NULL OR EXISTS(
            SELECT 1 FROM {domain.CHUNKS_TABLE} ch WHERE ch.evidence_digest=r.evidence_digest)
    '''):
        if not has_metadata and not allow_staged:
            raise CleanerError('migration_audit_pending',
                               'Найдены фрагменты без метаданных. Перенос ожидает сверки публикации доказательства чистки', 423)
        try:
            if has_metadata:
                domain.resolve_evidence(conn, canonical(dict(cleaner_evidence_ref=key, version=1)), key)
            else:
                # Transport can have an exact staged prefix and inline historical
                # evidence. Any already-normalized reference must still resolve.
                row = conn.execute(f"""SELECT evidence_json FROM ({readbacks}) WHERE evidence_digest=?
                    ORDER BY (json_type(evidence_json,'$.cleaner_evidence_ref') IS NOT NULL) DESC LIMIT 1""", (key,)).fetchone()
                evidence = domain.resolve_evidence(conn, row[0], key)
                domain.missing_evidence_chunks(conn, key, canonical_json(evidence).encode('utf-8'))
        except (ValueError, TypeError, KeyError) as exc:
            raise CleanerError('migration_audit_gap', 'Не подтверждено связанное доказательство чистки', 409) from exc


def _build_shadow(store, source_path, destination, receiver, budget, evidence):
    from packages.application.search_cluster_cleaner_storage_budget import require_headroom
    source = _connect(source_path, ro=True)
    target = _connect(destination)
    try:
        source.execute("BEGIN")
        inventory = _inventory(source)
        # This private database is new. Bound its maximum file size even if row
        # order or index occupancy differ from the source footprint. Each extra
        # image byte needs two additional recovery-image bytes in the same FS.
        volume = next(v for v in budget['filesystems'] if v['device'] == destination.parent.stat().st_dev)
        limit = budget['journal_bytes'] + (volume['free_bytes'] - volume['required_bytes']) // 3
        page_size = source.execute('PRAGMA page_size').fetchone()[0]
        target.execute(f'PRAGMA page_size={page_size}')
        target.execute(f'PRAGMA max_page_count={max(1, limit // page_size)}')
        ensure_change_registry_schema(target)
        initialize_outbox(target, receiver)
        target.execute("BEGIN IMMEDIATE")
        _copy_cleaner(source, target)
        _copy_registry(source, target)
        _verify_linked_payloads(target)
        _seed_history(target)
        tables = _tables(source)
        schema = _cleaner_schema(source, tables)[0]
        source_history = _shadow_history_digest(source, local=False)
        local_history = _shadow_history_digest(target, local=True)
        if (_inventory(target) != inventory or schema != _cleaner_schema(target, tables)[0]):
            raise RuntimeError("shadow inventory mismatch")
        target.commit()
        target.execute("PRAGMA journal_mode=WAL")
        require_headroom(store, migration=True, phase="cutover", shadow_path=destination,
                         receiver=source, changed=[])
    except BaseException as exc:
        if isinstance(exc, sqlite3.Error) and getattr(exc, 'sqlite_errorcode', None) == getattr(sqlite3, 'SQLITE_FULL', 13):
            raise CleanerError('audit_storage_budget', 'Теневая копия исчерпала подтверждённое место', 423) from exc
        raise
    finally:
        source.close()
        target.close()
    receipt = dict(
        version=1,
        path=destination.name,
        source=str(source_path),
        receiver_generation=receiver,
        schema_digest=digest(schema), source_history=source_history, local_history=local_history,
        storage_budget=budget,
        evidence=evidence,
        **inventory,
    )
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
    from packages.application.search_cluster_cleaner_admission import verify_dispatch_seals
    verify_dispatch_seals(state, connection)
    dispatched = {row[0] for row in connection.execute(
        'SELECT operation_id FROM cleaner_write_operations WHERE account=? AND dispatch_count=1', (state['account'],))}
    if dispatched != set(state['seals']):
        raise CleanerError('restore_journal_gap', 'Отправленные операции не совпали с внешними допусками', 409)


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
    with guard._lock(), _exclusive(store), generation_pin(store.registry.runtime_dir):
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
            for connection in (source, target):
                connection.execute('BEGIN')
                _verify_linked_payloads(connection)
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

        value["storage_budget"] = require_headroom(store, migration=True, phase="cutover", shadow_path=destination)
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
        value["storage_budget"] = require_headroom(store, migration=True, phase="cutover", shadow_path=destination)
        return _finish(store, guard, state, value, manifest, hook)


def _owned_readback(alias):
    return (f"EXISTS (SELECT 1 FROM change_registry_items i JOIN change_registry_operations o USING(operation_id) "
            f"WHERE i.change_item_id={alias}.change_item_id AND o.source_surface='search_cluster_cleaner')")


def _legacy_restore_measure(connection):
    from packages.application.change_registry_search_cluster import EVIDENCE_TABLE, PAYLOAD_TABLE
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (EVIDENCE_TABLE,)).fetchone():
        return 0, 0
    refs = (f"SELECT evidence_digest,evidence_json FROM {EVIDENCE_TABLE} r WHERE {_owned_readback('r')} "
            "AND json_extract(evidence_json,'$.cleaner_evidence_ref') IS NOT NULL")
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (PAYLOAD_TABLE,)).fetchone():
        if connection.execute(refs + ' LIMIT 1').fetchone():
            raise CleanerError("migration_audit_gap", "Нет данных для восстановления доказательства", 409)
        return 0, 0
    size, missing, refs = connection.execute(
        f"SELECT coalesce(sum(max(0,p.byte_count-length(CAST(r.evidence_json AS BLOB)))),0),"
        f"count(*)-count(p.byte_count),count(*) FROM ({refs}) r LEFT JOIN {PAYLOAD_TABLE} p USING(evidence_digest)"
    ).fetchone()
    if missing:
        raise CleanerError("migration_audit_gap", "Нет данных для восстановления доказательства", 409)
    return size, refs


def _inline_restore_bytes(connection):
    return _legacy_restore_measure(connection)[0]


def _check_rollback_budget(store, receiver, transition, *, changed=None):
    from packages.application.search_cluster_cleaner_storage_budget import require_headroom

    transition["storage_budget"] = require_headroom(
        store, migration=True, phase="rollback", receiver=receiver, restore_inline=True, changed=changed
    )
    transition["inline_evidence_growth_bytes"] = transition["storage_budget"]["common_legacy_expansion_bytes"]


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
        f"SELECT 1 FROM {EVIDENCE_TABLE} r WHERE {_owned_readback('r')} "
        "AND json_extract(evidence_json,'$.cleaner_evidence_ref') IS NOT NULL LIMIT 1"
    ).fetchone():
        return
    _, revisions = _cleaner_schema(connection, [EVIDENCE_TABLE])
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
        f"SELECT r.*,({_owned_readback('r')} AND json_extract(r.evidence_json,'$.cleaner_evidence_ref') IS NOT NULL) "
        f"AS needs_restore FROM {EVIDENCE_TABLE} r"
    ):
        record = dict(row)
        encoded = record["evidence_json"]
        if record.pop("needs_restore"):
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
    if revisions[EVIDENCE_TABLE]:
        _bump_revision(connection, EVIDENCE_TABLE)


class RollbackWait(CleanerError):
    """Retryable rollback result captured while the admission lock is held."""

    retry_after = {
        "rollback_maintenance_wait": "подтверждения полной сервисной паузы",
        "rollback_warehouse_busy": "освобождения допуска и записи склада",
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


@contextmanager
def _rollback_warehouse_window(runtime):
    """Pin the actual full pause and exclude an already admitted warehouse writer."""
    from packages.application import business_data_maintenance_pause as pause
    from packages.application.business_data_write_barrier import _BarrierLock, barrier_status
    from packages.application.business_data_procedure_admission import admission_idle
    from packages.application.warehouse_functional_lock import (
        WarehouseFunctionalBusyError, WarehouseJobOwnershipError,
        warehouse_functional_job_lock, warehouse_functional_write_lock,
    )

    with ExitStack() as locks:
        try:
            locks.enter_context(pause._ExclusiveRestoreLock(runtime))
        except RuntimeError as exc:
            raise CleanerError("rollback_maintenance_wait", "Сервисная пауза занята", 423) from exc
        locks.enter_context(_BarrierLock(runtime))
        state = pause.load_state(runtime) or {}
        barrier = barrier_status(runtime)
        if not (
            state.get("phase") == "held" and (state.get("hold_readback") or {}).get("quiet") is True
            and state.get("window_id") and state["window_id"] == barrier.get("window_id")
            and state.get("baseline_fingerprint")
            and state["baseline_fingerprint"] == state.get("plan_fingerprint") == barrier.get("plan_fingerprint")
            and barrier.get("window_kind") == "maintenance_pause" and barrier.get("active") is True
            and barrier.get("phase") == "held" and barrier.get("hold_confirmed") is True
        ):
            raise CleanerError("rollback_maintenance_wait", "Для возврата нужна подтверждённая полная пауза", 423)

        # These two locks outlive SQLite COMMIT and publication of the owner.
        try:
            locks.enter_context(warehouse_functional_job_lock(runtime, blocking=False))
            writer = locks.enter_context(warehouse_functional_write_lock(runtime, blocking=False))
        except (WarehouseFunctionalBusyError, WarehouseJobOwnershipError) as exc:
            raise CleanerError("rollback_warehouse_busy", "Откат ожидает освобождения писателя", 423) from exc
        if writer.get("reentrant"):
            raise CleanerError("rollback_warehouse_busy", "Текущий поток владеет записью склада", 423)
        # A request paused just before its SH flock must be able to acquire it
        # and recheck the still-held maintenance barrier, even during a long copy.
        if not admission_idle(runtime)["idle"]:
            raise CleanerError("rollback_warehouse_busy", "Нет подтверждения свободного допуска записи", 423)
        yield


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
            with _rollback_warehouse_window(store.registry.runtime_dir), audit_delivery_lock(store):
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


def _receiver_binding(registry, path, generation):
    manifest = registry.load()
    path = path.resolve(strict=True)
    if registry.resolve('operational', manifest=manifest) != path:
        raise CleanerError('audit_generation_mismatch', 'Путь получателя изменился', 409)
    stat = path.stat()
    return dict(path=str(path), device=stat.st_dev, inode=stat.st_ino,
                manifest=manifest.manifest_sha256, generation_id=manifest.operational.generation_id,
                receiver_generation=generation)


def _recover_rollback_journal(store, guard, value, state, generation):
    """Only SQLite may recover a hot journal, on the receiver pinned before intent."""
    path = Path(value['destination'])
    if not _hot_journal(path):
        return
    marker_path, _ = _transition_paths(store, guard)
    marker = json.loads(marker_path.read_bytes())
    binding = _receiver_binding(store.registry, path, generation)
    if (value.get('receiver_binding') != binding or value['phase'] != 'intent' or value['kind'] != 'rollback'
            or value['id'] != digest({k: value[k] for k in ('kind', 'source', 'destination', 'digest')})
            or not marker.get('pending') or not _marker_matches(marker, value)
            or marker.get('admission_dir') != str(guard.directory)
            or state.get('hold') is not True or state.get('manual_capability')
            or state.get('storage_path') != value['source'] or state.get('storage_owner') != value['previous_manifest']
            or json.loads(store.manifest_path.read_bytes()) != value['previous_manifest']):
        raise CleanerError('audit_generation_mismatch', 'Не подтверждён получатель восстановления SQLite', 409)
    _native_recovery(path, value)
    with closing(_connect(path, ro=True)) as receiver:
        row = receiver.execute('SELECT generation FROM cleaner_audit_receiver WHERE singleton=1').fetchone()
        if row is None or tuple(row) != (generation,) or _receiver_binding(store.registry, path, generation) != binding:
            raise CleanerError('audit_generation_mismatch', 'SQLite восстановил другое поколение получателя', 409)


def _rollback_owned(store, guard, *, evidence, hook=None):
    hook = hook or (lambda stage, transition: None)
    with _exclusive(store), generation_pin(store.registry.runtime_dir):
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
            generation = source.execute('SELECT receiver_generation FROM cleaner_audit_source WHERE singleton=1').fetchone()[0]
            if previous and previous['phase'] != 'done':
                _recover_rollback_journal(store, guard, value, state, generation)
            else:
                value['receiver_binding'] = _receiver_binding(store.registry, destination, generation)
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
        def witness_receiver_write(connection):
            if _receiver_generation(connection) != generation:
                raise CleanerError('audit_generation_mismatch', 'Изменился получатель отката', 409)
            _record_journal(connection, destination, value, _transition_paths(store, guard)[1])

        while progress_budget > 0:
            try:
                result = _deliver_audit(retained, administrative_export=True, journal_observer=witness_receiver_write)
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
        retained_file = _retained_file(source_path)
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
            witness_receiver_write(target)
            # Offline owner transfer also preserves annotations and legacy-only
            # history, neither of which is represented in the WB outbox.
            merge_cleaner_history(source, target)
            # Replay into a restored receiver can reintroduce large proofs.
            # Measure their legacy expansion on the snapshot about to be copied.
            changed = _changed_tables(source, target, source_inventory=inventory)
            _check_rollback_budget(retained, target, value, changed=changed)
            _copy_cleaner(source, target, replace=True, inventory=inventory, changed=changed)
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
        if _retained_file(source_path) != retained_file:
            raise CleanerError('shadow_stale', 'Изменился файл проверенного источника отката', 409)
        value['retained_source_file'] = retained_file
        hook("after_copy", value)
        from packages.application.search_cluster_cleaner_storage_budget import require_headroom
        require_headroom(retained, phase='handoff')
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
    with guard._lock(), audit_delivery_lock(store), _exclusive(store), generation_pin(store.registry.runtime_dir):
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
        value['storage_budget'] = require_headroom(store, migration=True, phase='localize')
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
            _verify_linked_payloads(target, allow_staged=True)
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
        require_headroom(store, phase='handoff')
        return _finish(store, guard, state, value, manifest, hook)
