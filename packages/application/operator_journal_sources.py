"""Merge independently pinned, permission-filtered history sources at read time."""
from contextlib import contextmanager
from heapq import merge
from itertools import islice
import sqlite3


class HistoryUnavailable(ValueError):
    """An authorized source could not establish a complete read."""

    def __init__(self, domains):
        self.domains = frozenset(domains)
        super().__init__("operation_history_unavailable")


# Invalid stored proof must never turn into a positive receipt. Binding and
# account filters run before a source is registered or counted.
READ_ERRORS = (OSError, sqlite3.Error, ValueError, HistoryUnavailable)


class SqlHistory:
    def __init__(self, conn, spec, *, date, search_column, search):
        self.conn = conn
        self.table, self.key, self.columns, self.where, self.params, self.project = spec
        self.date = date
        if search:
            pattern = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            self.where = f"({self.where}) AND lower({search_column}) LIKE lower(?) ESCAPE '\\'"
            self.params = (*self.params, "%" + pattern + "%")

    def count(self):
        return self.conn.execute(f"SELECT count(*) FROM {self.table} WHERE {self.where}", self.params).fetchone()[0]

    def keys(self, start, stop):
        return self.conn.execute(
            f"SELECT {self.date}, {self.key} FROM {self.table} WHERE {self.where} "
            f"ORDER BY {self.date} DESC, {self.key} DESC LIMIT ? OFFSET ?",
            (*self.params, stop - start, start),
        )

    def get(self, identity):
        row = self.conn.execute(
            f"SELECT {self.columns} FROM {self.table} WHERE {self.key}=? AND ({self.where})",
            (identity, *self.params),
        ).fetchone()
        return self.project(self.conn, row) if row is not None else None


class FileHistory:
    def __init__(self, items):
        self.items = {item['operation_id']: item for item in items}
        self.ordered = sorted(((item['accepted_at'], key) for key, item in self.items.items()), reverse=True)

    def count(self):
        return len(self.ordered)

    def keys(self, start, stop):
        return self.ordered[start:stop]

    def get(self, identity):
        return self.items.get(identity)


class JournalSources:
    def __init__(self):
        self.sources = []
        self.unavailable = set()

    @contextmanager
    def opening(self, domains):
        try:
            yield
        except READ_ERRORS:
            self.unavailable.update(domains)

    def add(self, domains, source):
        self.sources.append((frozenset(domains), source))

    def lookup(self, identity):
        for domains, source in self.sources:
            with self.opening(domains):
                item = source.get(identity)
                if item is not None:
                    return item
        if self.unavailable:
            raise HistoryUnavailable(self.unavailable)
        return None

    def page(self, offset, limit):
        # Skip only ranks that must precede the page even if every other
        # source sorts first. Stream the remaining keys, hydrate one page.
        active = []
        for domains, source in self.sources:
            with self.opening(domains):
                active.append((domains, source, source.count()))

        def keys(source, domains, start, stop):
            try:
                for date, identity in source.keys(start, stop):
                    yield date, identity, source
            except READ_ERRORS as exc:
                raise HistoryUnavailable(domains) from exc

        while active:
            total = sum(count for _, _, count in active)
            streams = []
            skipped = 0
            for domains, source, count in active:
                start = max(0, min(count, offset - (total - count)))
                skipped += start
                streams.append(keys(source, domains, start, min(count, offset + limit)))
            try:
                ordered = merge(*streams, key=lambda row: row[:2], reverse=True)
                selected = islice(ordered, offset - skipped, offset - skipped + limit)
                items = []
                for _, identity, source in selected:
                    domains = next(d for d, s, _ in active if s is source)
                    try:
                        item = source.get(identity)
                        if item is None:
                            raise HistoryUnavailable(domains)
                        items.append(item)
                    except READ_ERRORS as exc:
                        raise HistoryUnavailable(domains) from exc
                return items, total
            except HistoryUnavailable as exc:
                self.unavailable.update(exc.domains)
                active = [entry for entry in active if entry[0] != exc.domains]
        return [], 0
