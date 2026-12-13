"""HTTP-only reuse of the verified current inventory presentation.

Writers and compiler readers keep the full accounting loader. A cache miss
verifies the entire book through a fenced autocommit read; only today's
presentation (or its unavailable fallback) is retained. Every request checks committed changes
on the same observer connection and re-evaluates the live freshness policy.
"""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from threading import RLock

from packages.application import fbs_accounting_runtime as accounting
from packages.application.web_vitrina_ready_header_cache import _retained_size
from packages.business_time import current_business_date_iso


def _files_identity(path):
    def identity(file):
        try:
            stat = file.stat()
        except FileNotFoundError:
            return None
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    return identity(path), identity(Path(str(path) + '-wal'))


class InventoryHttpReadCache:
    """One bounded projection and observer; no SQLite transaction held idle."""
    def __init__(self, max_bytes=16 * 1024 * 1024):
        self.max_bytes = max_bytes
        self._lock = RLock()
        self._connection = None
        self._path = None
        self._identity = None
        self._key = None
        self._book = None

    def close(self):
        with self._lock:
            if self._connection is not None:
                self._connection.close()
            self._connection = self._path = self._identity = self._key = self._book = None

    def load(self, runtime_dir, *, now=None):
        try:
            return self._read(runtime_dir, now=now)
        except ValueError as exc:
            if str(exc) != "fbs_accounting_detached_revision_changed":
                raise
            # A writer committed between the detached read and its fence.
            # Discard the observer and retry just this read once, from scratch.
            self.close()
            return self._read(runtime_dir, now=now)

    def _read(self, runtime_dir, *, now=None):
        now = now or datetime.now(timezone.utc)
        day = current_business_date_iso(now)
        file = accounting.path(runtime_dir)
        with self._lock:
            identity = _files_identity(file)
            if identity[0] is None:
                self.close()
                return None
            if file != self._path or identity != self._identity:
                self.close()
                self._connection = sqlite3.connect(file.as_uri() + '?mode=ro', uri=True, check_same_thread=False)
                self._connection.execute('PRAGMA query_only=ON')
                self._path = file
            conn = self._connection
            token = conn.execute('PRAGMA data_version').fetchone()[0]
            key = (identity, token, day)
            if self._key == key:
                book = self._book
            else:
                self._key = self._book = None
                accounting.admit(conn)
                has_current = conn.execute('SELECT 1 FROM accounting_current LIMIT 1').fetchone()
                # The existing detached loader verifies every blob and the book,
                # and fences concurrent commits with this observer's data_version.
                # No long DELETE-mode read lock can delay the publishing cycle.
                full, _ = accounting.load_detached(runtime_dir, conn) if has_current else (None, None)
                if full and full['active']:
                    selected_day = day if day in full['presentations'] else max(full['presentations'])
                    book = {name: deepcopy(full[name]) for name in ('active', 'effective_date')}
                    book['publication_error'] = deepcopy(full.get('publication_error'))
                    book['presentations'] = {selected_day: deepcopy(full['presentations'][selected_day])}
                else:
                    book = None
                # Concurrent publication may complete after the fenced read.
                # Its old coherent result is usable for this request only.
                if (conn.execute('PRAGMA data_version').fetchone()[0] == token
                        and _files_identity(file) == identity
                        and _retained_size(book, set()) <= self.max_bytes):
                    self._key, self._book = key, book
            self._identity = identity
            return accounting.inventory_from_book(book, now=now, runtime_dir=runtime_dir) if book else None


HTTP_INVENTORY_READ_CACHE = InventoryHttpReadCache()
