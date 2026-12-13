"""HTTP-only reuse of the verified current inventory presentation.

Writers and compiler readers keep the full accounting loader. A cache miss
verifies the entire book through a fenced autocommit read; only today's
presentation (or its unavailable fallback) and bounded posted-allocation inputs
are retained. Every request checks committed changes
on the same observer connection and re-evaluates the live freshness policy.
"""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import sys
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


def _bounded_projection_size(value, budget, seen=None):
    """Stop counting as soon as retention is impossible; never copy on overflow."""
    seen = set() if seen is None else seen
    if id(value) in seen:
        return 0
    seen.add(id(value))
    size = sys.getsizeof(value)
    if isinstance(value, dict):
        children = (part for pair in value.items() for part in pair)
    elif isinstance(value, (list, tuple)):
        children = iter(value)
    else:
        return size
    for child in children:
        if size > budget:
            break
        size += _bounded_projection_size(child, budget - size, seen)
    return size


def _posted_allocation_inputs(book, max_bytes):
    """Fields read by OverheadAccountingView.resolve(posted=True), unchanged.

    Keep duplicates and missing keys: the existing resolver owns all validation.
    Unknown shapes and oversized projections use the ordinary full-book reader.
    """
    if not book or not book['active']:
        return (None, 0)
    try:
        state = book['state']
        if not isinstance(state['baseline']['absorbed_documents'], dict):
            return None
        result = {key: book[key] for key in ('active', 'effective_date')}
        result['publication_error'] = book.get('publication_error')
        result['state'] = {'baseline': {'absorbed_documents': state['baseline']['absorbed_documents']}, 'periods': {}}
        size = _bounded_projection_size(result, max_bytes)
        for day, period in state['periods'].items():
            if (not isinstance(period, dict) or not all(key in period for key in ('status', 'quality', 'applied_documents'))
                    or not isinstance(period['applied_documents'], dict)
                    or not isinstance(period.get('document_valuation'), dict)):
                return None
            item = {key: period[key] for key in ('status', 'quality', 'applied_documents') if key in period}
            valuation = period.get('document_valuation')
            if valuation is not None:
                item['document_valuation'] = {}
                if 'allocations' in valuation:
                    item['document_valuation']['allocations'] = [
                        {key: value for key, value in allocation.items() if key in {
                            'id', 'document_id', 'document_fingerprint', 'weights', 'amounts_kopecks',
                            'total_kopecks', 'pool_amounts_kopecks'}} for allocation in valuation['allocations']]
            size += _bounded_projection_size((day, item), max_bytes - size) + 256
            if size > max_bytes:
                return None
            result['state']['periods'][day] = item
        return (deepcopy(result), size) if size <= max_bytes else None
    except (KeyError, TypeError, AttributeError):
        return None


class InventoryHttpReadCache:
    """One bounded projection and observer; no SQLite transaction held idle."""
    def __init__(self, max_bytes=16 * 1024 * 1024, allocation_max_bytes=4 * 1024 * 1024):
        self.max_bytes = max_bytes
        self.allocation_max_bytes = allocation_max_bytes
        self._allocation_inputs = None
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
            self._allocation_inputs = None

    def load(self, runtime_dir, *, now=None, _allocation_inputs=False):
        try:
            return self._read(runtime_dir, now=now, allocation_inputs=_allocation_inputs)
        except ValueError as exc:
            if str(exc) != "fbs_accounting_detached_revision_changed":
                raise
            # A writer committed between the detached read and its fence.
            # Discard the observer and retry just this read once, from scratch.
            self.close()
            return self._read(runtime_dir, now=now, allocation_inputs=_allocation_inputs)

    def load_allocation_inputs(self, runtime_dir, *, now=None):
        from packages.application.web_vitrina_window_read_context import active_window_read_context
        if active_window_read_context() is not None:
            return None  # Preserve the caller's pinned generation via the ordinary loader.
        return self.load(runtime_dir, now=now, _allocation_inputs=True)

    def _read(self, runtime_dir, *, now=None, allocation_inputs=False):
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
            allocation_fallback = None
            if self._key == key:
                book = self._book
            else:
                self._key = self._book = self._allocation_inputs = None
                accounting.admit(conn)
                has_current = conn.execute('SELECT 1 FROM accounting_current LIMIT 1').fetchone()
                # The existing detached loader verifies every blob and the book,
                # and fences concurrent commits with this observer's data_version.
                # No long DELETE-mode read lock can delay the publishing cycle.
                full, version = accounting.load_detached(runtime_dir, conn) if has_current else (None, None)
                fenced = (conn.execute('PRAGMA data_version').fetchone()[0] == token
                          and _files_identity(file) == identity)
                if fenced:
                    allocation_fallback = (full, version)
                try:
                    if full and full['active']:
                        selected_day = day if day in full['presentations'] else max(full['presentations'])
                        book = {name: deepcopy(full[name]) for name in ('active', 'effective_date')}
                        book['publication_error'] = deepcopy(full.get('publication_error'))
                        book['presentations'] = {selected_day: deepcopy(full['presentations'][selected_day])}
                    else:
                        book = None
                except (KeyError, ValueError, TypeError):
                    if allocation_inputs:
                        return allocation_fallback  # Reuse this verified read only; retain nothing.
                    raise
                # Concurrent publication may complete after the fenced read.
                # Its old coherent result is usable for this request only.
                if fenced and _retained_size(book, set()) <= self.max_bytes:
                    self._key, self._book = key, book
                    projected = _posted_allocation_inputs(full, self.allocation_max_bytes)
                    if projected is not None:
                        self._allocation_inputs = (projected[0], version)
            self._identity = identity
            if allocation_inputs:
                return deepcopy(self._allocation_inputs) if self._allocation_inputs is not None else allocation_fallback
            return accounting.inventory_from_book(book, now=now, runtime_dir=runtime_dir) if book else None


HTTP_INVENTORY_READ_CACHE = InventoryHttpReadCache()
