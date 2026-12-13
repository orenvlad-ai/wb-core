"""Merge independently pinned, permission-filtered history sources at read time."""
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from heapq import merge
from itertools import islice
import sqlite3


class HistoryUnavailable(ValueError):
    """An authorized source could not establish a complete read."""

    def __init__(self, domains, cause=None):
        self.domains = frozenset(domains)
        super().__init__("operation_history_unavailable" + (f": {cause}" if cause else ""))


# Invalid stored proof must never turn into a positive receipt. Binding and
# account filters run before a source is registered or counted.
READ_ERRORS = (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError)


@lru_cache(maxsize=8192)
def order_time(value):
    # Sources use both Z and UTC offsets and different fractional precisions.
    # Only this pure conversion is cached, never receipts, scopes or source
    # inventories: every request still reads its current native snapshot.
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


class SqlHistory:
    def __init__(self, conn, spec, *, date, search_column, search):
        self.conn = conn
        self.table, self.key, self.columns, self.where, self.params, self.project = spec
        self.conn.create_function("journal_order_time", 1, order_time, deterministic=True)
        self.date = f"journal_order_time({date})"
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

    def get_many(self, identities):
        # Computed native IDs (for example 'feedback-reply:' || processing_key)
        # cannot use the native primary key for an individual lookup. Scan the
        # scoped source once for the selected page, not once per operation. All
        # rows still come from this source's original pinned read transaction.
        if not identities:
            return {}
        placeholders = ','.join('?' for _ in identities)
        rows = self.conn.execute(
            f"SELECT {self.columns} FROM {self.table} "
            f"WHERE {self.key} IN ({placeholders}) AND ({self.where})",
            (*identities, *self.params),
        )
        result = {}
        for row in rows:
            identity = row[self.key]
            if identity in result:
                raise ValueError('duplicate operation in native history')
            result[identity] = self.project(self.conn, row)
        return result


class FileHistory:
    def __init__(self, items):
        self.items = {item['operation_id']: item for item in items}
        if len(self.items) != len(items):
            raise ValueError("duplicate operation in native history")
        self.ordered = sorted(((order_time(item['accepted_at']), key) for key, item in self.items.items()), reverse=True)

    def count(self):
        return len(self.ordered)

    def keys(self, start, stop):
        return self.ordered[start:stop]

    def get(self, identity):
        return self.items.get(identity)

    def get_many(self, identities):
        return {identity: self.get(identity) for identity in identities}


class JournalSources:
    def __init__(self):
        self.sources = []
        self.unavailable = set()
        self.errors = {}

    @contextmanager
    def opening(self, domains):
        try:
            yield
        except READ_ERRORS as exc:
            self.unavailable.update(domains)
            self.errors.update((domain, exc) for domain in domains)

    def add(self, domains, source):
        self.sources.append((frozenset(domains), source))

    def lookup(self, identity, alias=None):
        matches = {}
        if alias:
            matches[(alias['domain'], alias['operation_id'])] = alias
        for domains, source in self.sources:
            with self.opening(domains):
                item = source.get(identity)
                if item is not None:
                    matches[(item['domain'], item['operation_id'])] = item
        if len(matches) > 1:
            raise ValueError("operation_identity_requires_domain")
        if matches:
            return next(iter(matches.values()))
        if self.unavailable:
            cause = next(iter(self.errors.values()), None)
            raise HistoryUnavailable(self.unavailable, cause) from cause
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
                selected = list(islice(ordered, offset - skipped, offset - skipped + limit))
                page_keys = {}
                for _, identity, source in selected:
                    page_keys.setdefault(source, []).append(identity)
                hydrated = {}
                for source, identities in page_keys.items():
                    domains = next(d for d, s, _ in active if s is source)
                    try:
                        batch = source.get_many(identities)
                        if any(batch.get(identity) is None for identity in identities):
                            raise HistoryUnavailable(domains)
                        hydrated[source] = batch
                    except READ_ERRORS as exc:
                        raise HistoryUnavailable(domains) from exc
                items = [hydrated[source][identity] for _, identity, source in selected]
                return items, total
            except HistoryUnavailable as exc:
                self.unavailable.update(exc.domains)
                active = [entry for entry in active if entry[0] != exc.domains]
        return [], 0
