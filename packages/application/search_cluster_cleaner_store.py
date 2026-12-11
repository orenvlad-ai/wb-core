"""Keyword-cleaner operational schema and short transaction boundary.

No business database filename and no network calls live here. Schema installation
is explicit; reads never migrate, dispatch jobs, or contact Wildberries.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import sqlite3
import fcntl
import json
import os
from pathlib import Path
from typing import Iterator

from packages.application.sqlite_contention import is_sqlite_contention_error
from packages.application.storage_registry import StoreRegistry


_MIGRATION_PIN = ContextVar('cleaner_storage_migration_pin', default=None)
_AUDIT_READ_PIN = ContextVar('cleaner_audit_read_pin', default=None)


class CleanerTransactionRolledBack(sqlite3.OperationalError):
    """A BUSY transaction was provably not committed; the same ID may recover."""


def is_proven_local_contention(exc:BaseException) -> bool:
    """Recognize a BUSY cause even when the storage registry wraps a read."""
    seen=set()
    while isinstance(exc,BaseException) and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc,CleanerTransactionRolledBack) or is_sqlite_contention_error(exc):
            return True
        exc=exc.__cause__ or exc.__context__
    return False

SCHEMA_VERSION = 3
SCHEMA = """
CREATE TABLE IF NOT EXISTS cleaner_schema(singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL);
INSERT OR IGNORE INTO cleaner_schema VALUES(1,1);
CREATE TABLE IF NOT EXISTS cleaner_settings(
 account TEXT PRIMARY KEY, seller_id TEXT NOT NULL, account_scope TEXT NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN(0,1)), revision INTEGER NOT NULL DEFAULT 1,
 schedule_time TEXT NOT NULL DEFAULT '07:00', timezone TEXT NOT NULL DEFAULT 'Asia/Yekaterinburg',
 rules_version TEXT NOT NULL, baseline_ready INTEGER NOT NULL DEFAULT 0,
 generation TEXT NOT NULL, restore_hold INTEGER NOT NULL DEFAULT 1,
 heartbeat_at TEXT, cursor INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cleaner_profiles(
 account TEXT NOT NULL, nm_id INTEGER NOT NULL, version INTEGER NOT NULL,
 fingerprint TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL, actor TEXT NOT NULL,
 PRIMARY KEY(account,nm_id,version)
);
CREATE TABLE IF NOT EXISTS cleaner_profile_heads(
 account TEXT NOT NULL,nm_id INTEGER NOT NULL,active_version INTEGER,revision INTEGER NOT NULL,
 PRIMARY KEY(account,nm_id)
);
CREATE TABLE IF NOT EXISTS cleaner_auto_decisions(
 decision_id TEXT PRIMARY KEY,account TEXT NOT NULL,target TEXT NOT NULL,query_hash TEXT NOT NULL,
 query TEXT NOT NULL,verdict TEXT NOT NULL CHECK(verdict IN('allow','exclude','review')),
 rule_id TEXT NOT NULL,reason TEXT NOT NULL,facts TEXT NOT NULL,rules_version TEXT NOT NULL,
 profile_version INTEGER,fingerprint TEXT,source TEXT NOT NULL,override_revision INTEGER,
 created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cleaner_baselines(
 account TEXT NOT NULL,target TEXT NOT NULL,advert_id INTEGER NOT NULL,nm_id INTEGER NOT NULL,
 query_hash TEXT NOT NULL,query TEXT NOT NULL,observed_state TEXT NOT NULL,decision_id TEXT,
 provenance TEXT NOT NULL,import_digest TEXT NOT NULL,created_at TEXT NOT NULL,
 PRIMARY KEY(account,target,query_hash),FOREIGN KEY(decision_id) REFERENCES cleaner_auto_decisions(decision_id)
);
CREATE TABLE IF NOT EXISTS cleaner_observations(
 account TEXT NOT NULL,target TEXT NOT NULL,advert_id INTEGER NOT NULL,nm_id INTEGER NOT NULL,
 query_hash TEXT NOT NULL,query TEXT NOT NULL,first_seen TEXT NOT NULL,last_seen TEXT NOT NULL,
 observed_state TEXT NOT NULL,sources TEXT NOT NULL,source_times TEXT NOT NULL,
 state TEXT NOT NULL,decision_id TEXT,review_id TEXT,last_run_id TEXT,
 PRIMARY KEY(account,target,query_hash),FOREIGN KEY(decision_id) REFERENCES cleaner_auto_decisions(decision_id)
);
CREATE TABLE IF NOT EXISTS cleaner_manual_overrides(
 account TEXT NOT NULL,nm_id INTEGER NOT NULL,query_hash TEXT NOT NULL,query TEXT NOT NULL,
 revision INTEGER NOT NULL,verdict TEXT NOT NULL CHECK(verdict IN('allow','exclude')),
 fingerprint TEXT NOT NULL,actor TEXT NOT NULL,created_at TEXT NOT NULL,
 PRIMARY KEY(account,nm_id,query_hash,revision)
);
CREATE TABLE IF NOT EXISTS cleaner_override_heads(
 account TEXT NOT NULL,nm_id INTEGER NOT NULL,query_hash TEXT NOT NULL,
 revision INTEGER NOT NULL,needs_revalidation INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(account,nm_id,query_hash)
);
CREATE TABLE IF NOT EXISTS cleaner_reviews(
 review_id TEXT PRIMARY KEY,account TEXT NOT NULL,nm_id INTEGER NOT NULL,query_hash TEXT NOT NULL,
 query TEXT NOT NULL,revision INTEGER NOT NULL DEFAULT 1,reason TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN('open','resolved')),created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
 scope_digest TEXT NOT NULL DEFAULT '',
 UNIQUE(account,nm_id,query_hash)
);
CREATE TABLE IF NOT EXISTS cleaner_runs(
 run_id TEXT PRIMARY KEY,account TEXT NOT NULL,kind TEXT NOT NULL CHECK(kind IN('scan','manual_apply')),
 trigger TEXT NOT NULL,state TEXT NOT NULL,phase TEXT NOT NULL,created_at TEXT NOT NULL,
 started_at TEXT,scan_finished_at TEXT,settled_at TEXT,worker_token TEXT,
 lease_expires_at TEXT,worker_generation TEXT,request_id TEXT,captured_versions TEXT NOT NULL,
 targets TEXT NOT NULL,review_id TEXT,override_revision INTEGER,apply_group_id TEXT,
 continuation_number INTEGER NOT NULL DEFAULT 0,summary TEXT NOT NULL DEFAULT '{}',reason TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS cleaner_active_run ON cleaner_runs(account) WHERE state IN('accepted','running');
CREATE UNIQUE INDEX IF NOT EXISTS cleaner_apply_continuation ON cleaner_runs(apply_group_id,continuation_number) WHERE apply_group_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS cleaner_run_fifo ON cleaner_runs(account,state,created_at);
CREATE TABLE IF NOT EXISTS cleaner_schedule_dates(
 account TEXT NOT NULL,local_date TEXT NOT NULL,run_id TEXT NOT NULL,due_at TEXT NOT NULL,
 PRIMARY KEY(account,local_date),FOREIGN KEY(run_id) REFERENCES cleaner_runs(run_id)
);
CREATE TABLE IF NOT EXISTS cleaner_daily_schedules(
 account TEXT NOT NULL, schedule_id TEXT NOT NULL, local_time TEXT NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN(0,1)),
 owner TEXT NOT NULL, actor_authority TEXT NOT NULL, generation TEXT NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(account,schedule_id)
);
CREATE TABLE IF NOT EXISTS cleaner_daily_occurrences(
 account TEXT NOT NULL, schedule_id TEXT NOT NULL, local_date TEXT NOT NULL,
 due_at TEXT NOT NULL, state TEXT NOT NULL, batch_id TEXT NOT NULL,
 discovered_count INTEGER, checked_campaign_count INTEGER, details TEXT NOT NULL DEFAULT '{}',
 reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 PRIMARY KEY(account,schedule_id,local_date), UNIQUE(account,batch_id)
);
CREATE TABLE IF NOT EXISTS cleaner_scan_queue(
 account TEXT NOT NULL,target TEXT NOT NULL,advert_id INTEGER NOT NULL,nm_id INTEGER NOT NULL,
 scan_order INTEGER NOT NULL,metadata TEXT NOT NULL,available INTEGER NOT NULL DEFAULT 1,
 last_attempted_at TEXT,retry_not_before TEXT,PRIMARY KEY(account,target),UNIQUE(account,scan_order)
);
CREATE TABLE IF NOT EXISTS cleaner_requests(
 account TEXT NOT NULL,actor TEXT NOT NULL,request_id TEXT NOT NULL,route TEXT NOT NULL,
 digest TEXT NOT NULL,outcome TEXT NOT NULL,created_at TEXT NOT NULL,
 PRIMARY KEY(account,actor,request_id)
);
CREATE TABLE IF NOT EXISTS cleaner_run_targets(
 run_id TEXT NOT NULL,target TEXT NOT NULL,metadata TEXT NOT NULL,state TEXT NOT NULL,
 complete INTEGER NOT NULL,reason TEXT NOT NULL,observed_at TEXT,counters TEXT NOT NULL,
 source_times TEXT NOT NULL,PRIMARY KEY(run_id,target),FOREIGN KEY(run_id) REFERENCES cleaner_runs(run_id)
);
CREATE TABLE IF NOT EXISTS cleaner_target_holds(
 account TEXT NOT NULL,target TEXT NOT NULL,reason TEXT NOT NULL,created_at TEXT NOT NULL,
 PRIMARY KEY(account,target)
);
CREATE TABLE IF NOT EXISTS cleaner_write_operations(
 operation_id TEXT PRIMARY KEY,account TEXT NOT NULL,target TEXT NOT NULL,run_id TEXT NOT NULL,
 state TEXT NOT NULL,before_json TEXT NOT NULL,expected_json TEXT NOT NULL,additions TEXT NOT NULL,
 candidate_digest TEXT NOT NULL,versions TEXT NOT NULL,worker_token TEXT,worker_generation TEXT,
 dispatch_count INTEGER NOT NULL DEFAULT 0 CHECK(dispatch_count BETWEEN 0 AND 1),
 created_at TEXT NOT NULL,updated_at TEXT NOT NULL,preflight_at TEXT,evidence TEXT NOT NULL DEFAULT '{}',
 FOREIGN KEY(run_id) REFERENCES cleaner_runs(run_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS cleaner_unresolved_target ON cleaner_write_operations(account,target)
 WHERE state IN('prepared','dispatching','submitted','unresolved','validation_rejected','rate_limited','unauthorized','forbidden','transport_ambiguous','http_error','requires_review');
CREATE TABLE IF NOT EXISTS cleaner_write_items(
 operation_id TEXT NOT NULL,query_hash TEXT NOT NULL,query TEXT NOT NULL,decision_id TEXT NOT NULL,
 override_revision INTEGER,state TEXT NOT NULL,confirmed_at TEXT,registry_item_id TEXT,
 PRIMARY KEY(operation_id,query_hash),FOREIGN KEY(operation_id) REFERENCES cleaner_write_operations(operation_id),
 FOREIGN KEY(decision_id) REFERENCES cleaner_auto_decisions(decision_id)
);
CREATE TABLE IF NOT EXISTS cleaner_readback_jobs(
 operation_id TEXT PRIMARY KEY,account TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'queued',
 attempts INTEGER NOT NULL DEFAULT 0,retry_not_before TEXT,worker_token TEXT,lease_expires_at TEXT,
 FOREIGN KEY(operation_id) REFERENCES cleaner_write_operations(operation_id)
);
CREATE TABLE IF NOT EXISTS cleaner_events(
 sequence INTEGER PRIMARY KEY AUTOINCREMENT,event_id TEXT NOT NULL UNIQUE,account TEXT NOT NULL,
 run_id TEXT,operation_id TEXT,kind TEXT NOT NULL,created_at TEXT NOT NULL,facts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS cleaner_reviews_page ON cleaner_reviews(account,state,created_at,review_id);
CREATE INDEX IF NOT EXISTS cleaner_observation_review ON cleaner_observations(account,review_id,state);
CREATE INDEX IF NOT EXISTS cleaner_events_page ON cleaner_events(account,sequence DESC);
"""
IMMUTABLE_TABLES = ("cleaner_profiles", "cleaner_auto_decisions", "cleaner_baselines", "cleaner_manual_overrides", "cleaner_events", "cleaner_requests", "cleaner_schedule_dates")


def install_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    for table in ('cleaner_settings','cleaner_runs'):
        if 'transport_enabled' not in {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN transport_enabled INTEGER NOT NULL DEFAULT 0 CHECK(transport_enabled IN(0,1))')
    version=conn.execute("SELECT version FROM cleaner_schema WHERE singleton=1").fetchone()[0]
    if version==1:
        # Existing D installations have no new columns, but their partial index
        # must also block a second submit while a typed WB outcome awaits
        # readback or owner review.
        conn.execute("DROP INDEX cleaner_unresolved_target")
        conn.execute("""CREATE UNIQUE INDEX cleaner_unresolved_target ON cleaner_write_operations(account,target)
          WHERE state IN('prepared','dispatching','submitted','unresolved','validation_rejected','rate_limited','unauthorized','forbidden','transport_ambiguous','http_error','requires_review')""")
        conn.execute("UPDATE cleaner_schema SET version=2 WHERE singleton=1")
        version=2
    if version==2:
        conn.execute("UPDATE cleaner_schema SET version=? WHERE singleton=1",(SCHEMA_VERSION,))
        version=SCHEMA_VERSION
    if version != SCHEMA_VERSION:
        raise RuntimeError("unsupported cleaner schema version")
    for table in IMMUTABLE_TABLES:
        for operation in ("UPDATE", "DELETE"):
            conn.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_{operation.lower()} BEFORE {operation} ON {table} BEGIN SELECT RAISE(ABORT,'immutable cleaner evidence'); END")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS cleaner_operation_dispatch_monotonic
      BEFORE UPDATE ON cleaner_write_operations WHEN NEW.dispatch_count < OLD.dispatch_count
      OR OLD.state IN('confirmed','rejected','cancelled_before_send')
      OR (OLD.dispatch_count=1 AND NEW.state IN('queued','prepared'))
      BEGIN SELECT RAISE(ABORT,'cleaner operation cannot regain dispatch right'); END""")
    conn.commit()


class CleanerStore:
    def __init__(self, registry: StoreRegistry, *, admission_dir: Path | None = None):
        self.registry = registry
        self.admission_dir = Path(admission_dir).expanduser().resolve() if admission_dir is not None else None

    @property
    def manifest_path(self):
        return self.registry.runtime_dir / 'cleaner_storage_owner.json'

    @property
    def path(self):
        if not self.manifest_path.exists():
            return self.registry.resolve('operational')
        from packages.contracts.search_cluster_cleaner import CleanerError
        try:
            manifest = json.loads(self.manifest_path.read_text())
            path = (self.registry.runtime_dir / manifest['path']).resolve()
            if manifest['version'] != 1 or manifest['state'] not in {'cutover','rollback'} or not path.is_relative_to(self.registry.runtime_dir):
                raise ValueError()
            if manifest['state'] == 'rollback':
                if path != self.registry.resolve('operational'): raise ValueError()
            elif path == self.registry.resolve('operational'): raise ValueError()
            return path
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise CleanerError('storage_owner_invalid', 'Владелец хранилища чистки не подтверждён', 409) from exc

    @property
    def separated(self):
        return self.path != self.registry.resolve('operational')

    @contextmanager
    def _session(self, *, mode, operation, timeout_ms=1000, isolation_level='', pin_audit_snapshot=False, validate_in_writer=False):
        self.registry.runtime_dir.mkdir(parents=True, exist_ok=True)
        pinned = _MIGRATION_PIN.get() == str(self.registry.runtime_dir)
        context = nullcontext(None) if pinned else (self.registry.runtime_dir / 'cleaner-storage.lock').open('a+b')
        with context as lock:
            if lock: fcntl.flock(lock, fcntl.LOCK_SH)
            try:
                if mode == 'rw' and not pinned:
                    transition_path=self.registry.runtime_dir/'cleaner_storage_transition.json'
                    if transition_path.exists():
                        from packages.contracts.search_cluster_cleaner import CleanerError
                        try: pending=json.loads(transition_path.read_text())['pending']
                        except (OSError,ValueError,KeyError,TypeError): pending=True
                        if pending:
                            raise CleanerError('storage_transition_pending','Переключение чистки ожидает завершения; история доступна',423)
                manifest = external = None
                if not pinned:
                    # Validate every application read/write before choosing a
                    # DB: a restored runtime cannot regain the legacy owner or
                    # expose stale requests/history on ordinary cleaner pages.
                    manifest, external = self._verified_owner()
                path = self.path
                if path == self.registry.resolve('operational'):
                    with self.registry.session('operational', mode=mode, operation=operation,
                                               timeout_ms=timeout_ms, isolation_level=isolation_level) as conn:
                        yield conn
                else:
                    conn = sqlite3.connect(path.as_uri() + ('?mode=ro' if mode=='ro' else '?mode=rw'),
                                           uri=True, timeout=timeout_ms/1000, isolation_level=isolation_level)
                    conn.row_factory = sqlite3.Row
                    conn.execute('PRAGMA foreign_keys=ON')
                    if mode=='ro': conn.execute('PRAGMA query_only=ON')
                    try:
                        if manifest and manifest.get('audit_mode') == 'local' and not validate_in_writer:
                            # The routing files and an old SQLite backup can
                            # name the same path. Verify the actual opened file
                            # before handing any reader or writer to its caller.
                            conn.execute('BEGIN')
                            self._check_open_file(conn, manifest, external)
                            if not pin_audit_snapshot:
                                conn.rollback()
                        yield conn
                    finally:
                        conn.close()
            finally:
                if lock: fcntl.flock(lock, fcntl.LOCK_UN)

    def _verified_owner_manifest(self):
        manifest, _ = self._verified_owner()
        return manifest

    def _verified_owner(self):
        """Resolve a readable owner against the external transition/seal.

        A runtime backup is not an ownership grant. During a frozen transition
        the old owner can still be read until the external seal changes; the
        brief guard/manifest mismatch is explicitly unavailable.
        """
        from packages.contracts.search_cluster_cleaner import CleanerError
        try:
            manifest = json.loads(self.manifest_path.read_text()) if self.manifest_path.exists() else None
            marker_path = self.registry.runtime_dir / 'cleaner_storage_transition.json'
            marker = json.loads(marker_path.read_text()) if marker_path.exists() else None
            runtime_reference = (manifest or {}).get('admission_dir') or (marker or {}).get('admission_dir')
            config_path = os.environ.get('CLEANER_STAGE_E_CONFIG_PATH', '').strip()
            configured = self.admission_dir or (Path(config_path).expanduser().resolve().parent if config_path else None)
            if configured and runtime_reference and configured != Path(runtime_reference).resolve():
                raise ValueError('runtime references a different configured admission')
            directory = configured or (Path(runtime_reference) if runtime_reference else None)
            if directory is None:
                directory = Path('/var/lib/wb-core/search-cluster-cleaner-admission')
            admission_path = directory / 'admission.json'
            journal_path = directory / 'cleaner-storage-transition.json'
            if not admission_path.exists() and not journal_path.exists() and not manifest and not marker:
                # A never-separated legacy runtime does not require a new
                # external directory. Actual separated services have a journal
                # here even when every runtime ownership file is restored away.
                return None, None
            external = json.loads(admission_path.read_text())
            journal = json.loads(journal_path.read_text()) if journal_path.exists() else None
            if not manifest and not marker and not journal and not external.get('storage_owner') and not external.get('storage_path'):
                return None, external
            seal = external.get('storage_owner')
            if seal is not None and seal != manifest:
                raise ValueError('external owner seal differs')
            if marker and marker.get('pending'):
                # Before the new intent journal is saved, the old completed
                # receipt plus the marker's exact previous owner remain valid.
                if not journal or journal.get('id') != marker['transition_id']:
                    if marker.get('previous_manifest') != manifest:
                        raise ValueError('pending transition has another source')
                    if journal and (journal.get('phase') != 'done' or journal.get('result') != manifest):
                        raise ValueError('previous transition not completed')
                    if not journal and manifest is not None:
                        raise ValueError('missing previous transition')
                    return manifest, external
            if not journal:
                raise ValueError('missing external transition')
            if journal['phase'] == 'done':
                if journal['result'] != manifest or journal['id'] != (manifest or {}).get('transition_id'):
                    raise ValueError('completed external transition differs')
                if marker and not marker.get('pending') and marker.get('transition_id') != journal['id']:
                    raise ValueError('runtime transition marker differs')
            else:
                if not marker or not marker.get('pending') or marker['transition_id'] != journal['id']:
                    raise ValueError('unfinished transition is not frozen')
                previous = journal.get('previous_manifest')
                new_owner_published = (seal is not None and seal == manifest
                                       and (manifest or {}).get('transition_id') == journal['id'])
                if not new_owner_published and manifest != previous:
                    raise ValueError('unfinished transition owner differs')
            return manifest, external
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise CleanerError('storage_owner_unavailable', 'Источник журнала чистки требует сверки внешнего перехода', 409) from exc

    def _audit_manifest(self):
        manifest = self._verified_owner_manifest()
        if not manifest or manifest.get('audit_mode') != 'local':
            return None
        from packages.contracts.search_cluster_cleaner import CleanerError
        if manifest.get('state') != 'cutover' or not self.separated:
            raise CleanerError('audit_generation_mismatch', 'Источник журнала чистки не подтверждён', 409)
        return manifest

    def _check_open_file(self, conn, manifest, external):
        if manifest and manifest.get('audit_mode') == 'local':
            from packages.application.search_cluster_cleaner_admission import verify_dispatch_seals
            self._validate_audit_source(conn, manifest)
            verify_dispatch_seals(external, conn)

    def _validate_audit_source(self, conn, manifest):
        from packages.contracts.search_cluster_cleaner import CleanerError
        try:
            local = dict(conn.execute('SELECT * FROM cleaner_audit_authority WHERE singleton=1').fetchone())
            accounts = sorted(r[0] for r in conn.execute('SELECT account FROM cleaner_settings'))
            if (local['generation'] != manifest['audit_generation']
                    or local['storage_path'] != str(self.path)
                    or json.loads(local['accounts']) != accounts
                    or manifest['audit_accounts'] != accounts):
                raise ValueError('source binding differs')
            stream = conn.execute('SELECT stream_id FROM cleaner_audit_source WHERE singleton=1').fetchone()[0]
            if local['stream_id'] != stream:
                raise ValueError('source stream differs')
            maximum = conn.execute('SELECT coalesce(max(sequence),0) FROM cleaner_audit_outbox').fetchone()[0]
            if local['committed_sequence'] != maximum:
                raise ValueError('local receipt differs from atomic event commit')
            return dict(owner='cleaner', mode='local', generation=local['generation'],
                        path=str(self.path), accounts=accounts, stream_id=stream)
        except (sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            raise CleanerError('audit_generation_mismatch', 'Поколение, продавец или путь журнала чистки изменились', 409) from exc

    @contextmanager
    def audit_source(self):
        """Pinned query-only authoritative source, or pinned legacy fallback.

        Hold this context through the fallback query too: an ownership switch
        cannot intervene between source selection and the result. Nested reads
        reuse the same connection and snapshot without taking a second lock.
        """
        nested = _AUDIT_READ_PIN.get()
        if nested and nested[0] == str(self.registry.runtime_dir):
            yield nested[1]
            return
        with self._session(mode='ro', operation='cleaner_audit_source', pin_audit_snapshot=True) as conn:
            manifest = self._audit_manifest()
            if not manifest:
                token = _AUDIT_READ_PIN.set((str(self.registry.runtime_dir), None))
                try:
                    yield None
                finally:
                    _AUDIT_READ_PIN.reset(token)
                return
            if not conn.in_transaction:
                # Administrative callers already own the migration lock.
                conn.execute('BEGIN')
                self._validate_audit_source(conn, manifest)
            token = _AUDIT_READ_PIN.set((str(self.registry.runtime_dir), conn))
            try:
                yield conn
            finally:
                _AUDIT_READ_PIN.reset(token)
                conn.rollback()

    def audit_source_descriptor(self):
        with self.audit_source() as conn:
            if conn is None:
                return dict(owner='operational', mode='legacy')
            return self._validate_audit_source(conn, self._audit_manifest())

    @contextmanager
    def audit_source_transaction(self):
        """Route annotation writes under the same pin as owner selection.

        A legacy result yields None without opening an operational writer; the
        caller owns that fallback. Authoritative writes use only the local DB.
        """
        if _AUDIT_READ_PIN.get():
            raise RuntimeError('cannot upgrade a query-only audit source')
        # A read session pins ownership; the nested local writer holds no
        # operational connection and cannot move across a migration.
        with self._session(mode='ro', operation='cleaner_annotation_owner') as check:
            manifest = self._audit_manifest()
            if not manifest:
                yield None
                return
            self._validate_audit_source(check, manifest)
            with self.transaction() as conn:
                self._validate_audit_source(conn, manifest)
                yield conn

    def initialize(self) -> None:
        with self._session(mode='rw', operation='cleaner_schema') as conn:
            install_schema(conn)
            if self.separated:
                from packages.application.change_registry import ensure_change_registry_schema
                ensure_change_registry_schema(conn)
                from packages.application.search_cluster_cleaner_audit_transport import OUTBOX_SCHEMA
                conn.executescript(OUTBOX_SCHEMA)
                conn.commit()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self._session(mode="ro", operation="cleaner_read", timeout_ms=1000) as conn:
            yield conn

    @contextmanager
    def local_schema_transaction(self) -> Iterator[sqlite3.Connection]:
        """Pin and verify the dedicated owner. DDL must not settle audit reservations."""
        from packages.contracts.search_cluster_cleaner import CleanerError
        with self._session(mode="ro", operation="cleaner_schema_owner"):
            if not self._audit_manifest():
                raise CleanerError("local_store_required", "Нужна отдельная база чистки", 409)
            with self._session(mode="rw", operation="cleaner_read_indexes", isolation_level=None,
                               validate_in_writer=True) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                self._check_open_file(conn, *self._verified_owner())
                yield conn

    @contextmanager
    def transaction(self, *, timeout_ms: int = 8000) -> Iterator[sqlite3.Connection]:
        # A manifest pin prevents migration during a transaction. No network
        # occurs here, whether the current owner is legacy or separated.
        with self._session(mode="rw", operation="cleaner_transaction", timeout_ms=timeout_ms,
                           isolation_level=None, validate_in_writer=True) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                if is_sqlite_contention_error(exc) and not conn.in_transaction:
                    raise CleanerTransactionRolledBack('begin_not_accepted') from exc
                raise
            try:
                if _MIGRATION_PIN.get() != str(self.registry.runtime_dir):
                    self._check_open_file(conn, *self._verified_owner())
                yield conn
                if self.separated:
                    from packages.application.search_cluster_cleaner_audit_transport import local_authority
                    if local_authority(conn):
                        conn.execute("UPDATE cleaner_audit_reservations SET released=1 WHERE released=0 AND operation_id IN(SELECT operation_id FROM cleaner_write_operations WHERE state IN('confirmed','rejected'))")
                conn.commit()
            except sqlite3.Error as exc:
                # SQLite BUSY at COMMIT leaves the transaction active. Only a
                # successful rollback proves that this command was not saved.
                if is_sqlite_contention_error(exc) and conn.in_transaction:
                    conn.rollback()
                    if not conn.in_transaction:
                        raise CleanerTransactionRolledBack('commit_rolled_back') from exc
                if conn.in_transaction:
                    conn.rollback()
                raise
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
