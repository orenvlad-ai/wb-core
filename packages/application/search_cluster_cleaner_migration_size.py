"""Account only for the SQLite objects touched by an offline cleaner transfer."""

from contextlib import closing
from functools import lru_cache
import sqlite3

from packages.application.search_cluster_cleaner_audit_transport import _ids, MAX_ITEMS, MAX_EVENT_BYTES
from packages.contracts.search_cluster_cleaner import canonical, CleanerError


def _name(value):
    return '"' + value.replace('"', '""') + '"'


class ObjectSizes:
    def __init__(self, connection):
        self.db = connection
        self.page = connection.execute('PRAGMA page_size').fetchone()[0]
        self.objects = {}
        for typ, name, table in connection.execute(
            "SELECT type,name,tbl_name FROM sqlite_master WHERE type IN ('index','table') AND rootpage>0"
        ):
            self.objects.setdefault(table, []).append(name)
        try:
            connection.execute("SELECT pgsize FROM dbstat WHERE name='sqlite_schema' LIMIT 1").fetchone()
            self.dbstat = True
        except sqlite3.OperationalError as exc:
            if 'no such table: dbstat' not in str(exc):
                raise
            self.dbstat = False

    def tree_bytes(self, table):
        if self.dbstat:
            return sum(self.db.execute(
                'SELECT coalesce(sum(pgsize),0) FROM dbstat WHERE name=?', (name,)
            ).fetchone()[0] for name in self.objects[table])
        return self.row_bound(table, 'SELECT * FROM ' + _name(table))

    def row_bound(self, table, selection):
        # Each B-tree can store at most the row contents and its record header
        # per entry. Allow separate leaf, internal and overflow pages per row.
        columns = list(self.db.execute('PRAGMA table_info(' + _name(table) + ')'))
        lengths = '+'.join('coalesce(length(CAST(' + _name(row[1]) + ' AS BLOB)),0)' for row in columns)
        n, size = self.db.execute(
            f'SELECT count(*),coalesce(sum({lengths}),0) FROM ({selection})'
        ).fetchone()
        return len(self.objects[table]) * (self.page + size * 2 + n * (3 * self.page + 16 * len(columns)))


@lru_cache(maxsize=8)
def _empty_schema_bytes(page_size):
    from packages.application.change_registry import ensure_change_registry_schema
    from packages.application.search_cluster_cleaner_audit_transport import initialize_outbox, LOCAL_AUTHORITY_SCHEMA
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.execute(f'PRAGMA page_size={page_size}')
        ensure_change_registry_schema(conn)
        initialize_outbox(conn, 'measurement')
        conn.executescript(LOCAL_AUTHORITY_SCHEMA)
        return page_size * conn.execute('PRAGMA page_count').fetchone()[0]


def source_footprint(db, *, seed, history_only=False):
    from packages.application.search_cluster_cleaner_migration import _tables, _history_queries, _seed_history
    sizes = ObjectSizes(db)
    history = 0
    for table, selection in _history_queries().items():
        if table not in sizes.objects:
            continue
        selection = selection.partition(' ORDER BY ')[0]
        bound = sizes.row_bound(table, selection)
        history += min(bound, sizes.tree_bytes(table)) if sizes.dbstat else bound
    if history_only:
        return dict(history_bytes=history)
    owned = {table: sizes.tree_bytes(table) for table in _tables(db)}
    seed_bytes = 0
    def size_event(conn, kind, args):
        nonlocal seed_bytes
        payload = dict(arguments=args, item_ids=_ids(conn, args['operation_id']))
        body = len(canonical(payload).encode())
        if len(payload['item_ids']) > MAX_ITEMS or body > MAX_EVENT_BYTES:
            raise CleanerError('audit_event_limit', 'Событие превышает бюджет журнала', 423)
        seed_bytes += 2 * body + 3 * sizes.page
    if seed:
        _seed_history(db, append=size_event)
    # On first shadow the common receiver builds an index across ALL fact links.
    # Its sort and WAL cannot be charged only for the cleaner's matching links.
    links = 'change_registry_fact_links'
    index_bytes = 0
    if links in sizes.objects and 'cleaner_audit_fact_link_item' not in sizes.objects[links]:
        index_bytes = sizes.tree_bytes(links)
    # Governed legacy restore can rebuild this whole table and its indexes.
    evidence = 'change_registry_search_cluster_readbacks'
    rebuild = sizes.tree_bytes(evidence) if evidence in sizes.objects else 0
    empty_schema = _empty_schema_bytes(sizes.page)
    return dict(cleaner_table_bytes=owned, history_bytes=history, seed_outbox_bytes=seed_bytes,
                fact_link_index_bytes=index_bytes, readback_rebuild_bytes=rebuild,
                empty_schema_bytes=empty_schema, receiver_schema_bytes=empty_schema if links not in sizes.objects else 0,
                sizing='dbstat' if sizes.dbstat else 'conservative_rows')
