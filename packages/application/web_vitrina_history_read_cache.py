"""Bounded HTTP-only reuse of validated immutable history metadata.

CURRENT and editions are always read afresh by HistoryStore. Every cache hit
checks the object file, so retention/deletion, replacement and in-place edits
cannot keep serving an old catalog or metadata. Dated cells remain uncached.
"""
from collections import OrderedDict
from pathlib import Path
from threading import RLock

from packages.application.web_vitrina_ready_header_cache import _retained_size
from packages.application.web_vitrina_history_store import HistoryUnavailable


def _identity(path: Path):
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


class HistoryReadCache:
    def __init__(self, max_bytes=64 * 1024 * 1024, max_entries=512):
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self.retained_bytes = 0
        self._entries = OrderedDict()
        self._lock = RLock()

    def load(self, path, loader):
        path = Path(path).resolve()
        with self._lock:
            # A missing object must fail even when its prior value is cached.
            identity = _identity(path)
            cached = self._entries.pop(path, None)
            if cached is not None:
                previous, value, size = cached
                if previous == identity:
                    self._entries[path] = cached
                    return value
                self.retained_bytes -= size
            value = loader()
            if _identity(path) != identity:
                raise HistoryUnavailable("history_object_changed_during_read")
            size = int(_retained_size((str(path), identity, value), set()) * 1.25) + 1024
            if size <= self.max_bytes and self.max_entries > 0:
                while self._entries and (self.retained_bytes + size > self.max_bytes
                                         or len(self._entries) >= self.max_entries):
                    _key, removed = self._entries.popitem(last=False)
                    self.retained_bytes -= removed[2]
                self._entries[path] = (identity, value, size)
                self.retained_bytes += size
            return value


class HttpHistoryReadCache:
    """Day metadata must not evict the much larger shared catalog each page."""
    def __init__(self):
        # A single 14-day page can use both the edition catalog and an older
        # day catalog. Each can exceed 64 MiB decoded. Give each of the two
        # slots its former single-catalog allowance, still bounded in total.
        self.catalogs = HistoryReadCache(max_bytes=2 * 96 * 1024 * 1024, max_entries=2)
        self.days = HistoryReadCache(max_bytes=32 * 1024 * 1024)

    def load(self, path, loader):
        cache = self.catalogs if Path(path).parent.name == "catalogs" else self.days
        return cache.load(path, loader)


HTTP_HISTORY_READ_CACHE = HttpHistoryReadCache()
