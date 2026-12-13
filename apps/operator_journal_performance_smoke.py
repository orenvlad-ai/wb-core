#!/usr/bin/env python3
"""Fresh query-only journal pages, including computed native IDs and failures.

The measured witness compares the same selected native receipts with the former
per-operation reads. No production store, server, provider or browser is used.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.application.operator_journal_sources import FileHistory, JournalSources, SqlHistory, order_time


class JournalPerformanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix='operator-journal-page-')
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'source.sqlite3'
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('CREATE TABLE native(id TEXT PRIMARY KEY, actor TEXT, accepted_at TEXT, source_json TEXT)')
            base = datetime(2026, 12, 13, tzinfo=timezone.utc)
            conn.executemany('INSERT INTO native VALUES(?,?,?,?)', [
                (str(index), 'alice' if index % 3 else 'bob',
                 (base + timedelta(seconds=index)).isoformat(), 'literal_%' if index % 2 else 'plain')
                for index in range(300)
            ])
            conn.commit()
        self.reader = sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)
        self.reader.row_factory = sqlite3.Row
        self.reader.execute('PRAGMA query_only=ON')
        self.reader.execute('BEGIN')
        self.addCleanup(self.reader.close)

    def source(self, *, search='', project=None, where='actor=?', params=('alice',), table=None):
        return SqlHistory(self.reader,
            (table or "(SELECT 'native:'||id operation_id,* FROM native)", 'operation_id', '*',
             where, params, project or (lambda conn, row: dict(row))),
            date='accepted_at', search_column='source_json', search=search)

    def test_all_pages_keep_global_order_total_actor_filter_and_literal_search(self):
        for search in ('', '_%', 'missing'):
            with self.subTest(search=search):
                raw = [dict(row, operation_id='native:' + row['id']) for row in self.reader.execute(
                    'SELECT * FROM native WHERE actor=?', ('alice',))]
                expected = [row for row in raw if search.casefold() in row['source_json'].casefold()]
                extras = [dict(operation_id='file:' + str(index), accepted_at=stamp, actor='alice')
                    for index, stamp in enumerate(('2026-12-13T00:00:30.100001Z',
                                                  '2026-12-12T23:00:30.100002-01:00'))] if not search else []
                expected = sorted(expected + extras,
                    key=lambda row: (order_time(row['accepted_at']), row['operation_id']), reverse=True)
                actual = []
                for offset in range(0, len(expected) + 17, 17):
                    sources = JournalSources()
                    sources.add({'native'}, self.source(search=search))
                    sources.add({'file'}, FileHistory(extras))
                    items, total = sources.page(offset, 17)
                    self.assertEqual(total, len(expected))
                    self.assertFalse(sources.unavailable)
                    actual.extend(items)
                self.assertEqual(actual, expected)

    def test_page_reads_computed_ids_once_per_source_and_preserves_native_receipts(self):
        with closing(sqlite3.connect(self.path)) as writer:
            writer.executemany('INSERT INTO native VALUES(?,?,?,?)',
                [(str(index), 'alice', '2026-12-13T01:00:00Z', 'plain') for index in range(300, 15300)])
            writer.commit()
        # Use an instrumented computed native key to witness examined rows. The
        # old one-at-a-time projection revisits this expression for every item.
        visits = []
        self.reader.create_function('native_key', 1, lambda value: visits.append(1) or 'native:' + value)
        source = self.source(table='(SELECT native_key(id) operation_id,* FROM native)')
        identities = [identity for _, identity in source.keys(0, 25)]
        visits.clear()
        started = perf_counter()
        former = {identity: source.get(identity) for identity in identities}
        before_ms = (perf_counter() - started) * 1000
        former_visits = len(visits)
        visits.clear()
        statements = []
        self.reader.set_trace_callback(statements.append)
        started = perf_counter()
        batched = source.get_many(identities)
        after_ms = (perf_counter() - started) * 1000
        self.reader.set_trace_callback(None)
        self.assertEqual(batched, former)
        self.assertEqual(len([sql for sql in statements if sql.startswith('SELECT')]), 1)
        self.assertGreater(former_visits, len(visits) * 20)
        self.assertEqual(len(batched), 25)
        print(f'computed native IDs: 25 receipts, {former_visits} -> {len(visits)} key evaluations; '
              f'{before_ms:.1f} -> {after_ms:.1f} ms (local witness, not a production latency claim)')

    def test_read_snapshot_survives_concurrent_native_commit_and_next_get_is_fresh(self):
        source = self.source()
        self.assertEqual(source.count(), 200)  # Establish this reader's snapshot.
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("UPDATE native SET source_json='changed by native owner' WHERE id='299'")
            writer.commit()
        before = self.path.read_bytes()
        prior = source.get_many(['native:299'])['native:299']
        self.assertEqual(prior['source_json'], 'literal_%')
        self.assertEqual(self.reader.execute('PRAGMA query_only').fetchone()[0], 1)
        self.assertEqual(self.path.read_bytes(), before)
        self.reader.rollback()
        self.reader.execute('BEGIN')
        self.assertEqual(self.source().get_many(['native:299'])['native:299']['source_json'],
                         'changed by native owner')
        self.assertEqual(self.source().get_many(['native:0']), {})  # Foreign actor never becomes a receipt.

    def test_bad_source_is_reported_and_whole_page_remerged_without_invented_zero(self):
        for failure in ('timestamp', 'projection', 'missing'):
            with self.subTest(failure=failure):
                source = self.source()
                if failure == 'timestamp':
                    source.date = "journal_order_time('broken source timestamp')"
                elif failure == 'projection':
                    def broken(conn, row):
                        raise ValueError('native proof corrupt')
                    source.project = broken
                else:
                    source.project = lambda conn, row: None
                sources = JournalSources()
                sources.add({'native'}, source)
                extras = [dict(operation_id='healthy', accepted_at='2026-12-01T00:00:00Z')]
                sources.add({'file'}, FileHistory(extras))
                items, total = sources.page(0, 25)
                self.assertEqual((items, total), (extras, 1))
                self.assertEqual(sources.unavailable, {'native'})

    def test_ordering_keeps_microseconds_offsets_naive_utc_and_does_not_cache_statuses(self):
        stamps = ('2026-12-13T01:00:00.000001+01:00', '2026-12-13T00:00:00.000002Z',
                  '2026-12-13T00:00:00', '2026-12-13T00:00:00.1+00:00')
        expected = [datetime.fromisoformat(stamp.replace('Z', '+00:00')).replace(tzinfo=timezone.utc)
                    if datetime.fromisoformat(stamp.replace('Z', '+00:00')).tzinfo is None else
                    datetime.fromisoformat(stamp.replace('Z', '+00:00')).astimezone(timezone.utc)
                    for stamp in stamps]
        self.assertEqual([order_time(stamp) for stamp in stamps],
                         [moment.isoformat(timespec='microseconds') for moment in expected])
        with self.assertRaises(ValueError):
            order_time('not a timestamp')


if __name__ == '__main__':
    unittest.main()
