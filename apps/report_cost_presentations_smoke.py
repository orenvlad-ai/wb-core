#!/usr/bin/env python3
"""Actual Ready owner proofs, replacement safety and avoided JSON traversal."""

from contextlib import closing
from datetime import date
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.application import ready_publication as ready
from packages.application import web_vitrina_management_history as history
from packages.application import report_cost_presentations as cached
from packages.application.report_read_sources import connect_report_operational
from packages.application.storage_registry import StoreRegistry
from packages.application.shared_sku_cost import SharedSkuCostSnapshot
from packages.application.vitrina_last_known_cost import approved_reporting_snapshot
from apps.vitrina_last_known_cost_smoke import shared_day

KEY = 'SKU:1|our_wb_unit_cost_rub'
DAY = '2026-10-16'


def plan(value):
    return json.dumps({'metadata': {'server_cell_presentation': {KEY: {DAY: value}}}}, ensure_ascii=False)


def cell(label='first'):
    return {'source': history.SOURCE, 'source_snapshot_id': 'last-known-cost:' + label,
            'management_value': label}


class ReportCostPresentationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.runtime = Path(self.tmp.name)
        self.registry = StoreRegistry(self.runtime)
        self.path = self.registry.resolve('operational')
        self.writer = sqlite3.connect(self.path)
        self.addCleanup(self.writer.close)
        self.writer.execute('PRAGMA journal_mode=WAL')
        self.writer.executescript('''
            CREATE TABLE registry_upload_current_state(slot INTEGER PRIMARY KEY,bundle_version TEXT);
            INSERT INTO registry_upload_current_state VALUES(1,'b');
            CREATE TABLE sheet_vitrina_v1_ready_snapshots(
                bundle_version TEXT,as_of_date TEXT,plan_json TEXT,snapshot_id TEXT,
                plan_version TEXT,refreshed_at TEXT,activated_at TEXT,
                PRIMARY KEY(bundle_version,as_of_date));
            CREATE TABLE unrelated_log(value);
        ''')
        self.writer.execute('INSERT INTO sheet_vitrina_v1_ready_snapshots VALUES(?,?,?,?,?,?,?)',
            ('b', DAY, plan(cell()), 's', 'v', DAY, DAY))
        ready.ensure_publication_schema(self.writer)
        self.writer.commit()
        self.cache = cached.ReportCostPresentations()
        self.addCleanup(self.cache.clear)
        cached._presentations.clear(); self.addCleanup(cached._presentations.clear)

    def connect(self):
        return connect_report_operational(self.registry, operation='report-cost-presentation-fixture')

    def read(self, *, bundle='b'):
        with closing(self.connect()) as conn:
            return self.cache.load(conn, bundle_version=bundle)

    def original(self, conn=None, *, bundle='b'):
        if conn is None:
            with closing(self.connect()) as opened:
                return history.load_presentations(opened, bundle_version=bundle, dates=None, cost_only=True)
        return history.load_presentations(conn, bundle_version=bundle, dates=None, cost_only=True)

    def update(self, value):
        self.writer.execute('UPDATE sheet_vitrina_v1_ready_snapshots SET plan_json=? WHERE bundle_version=?',
                            (plan(value), 'b'))
        self.writer.commit()

    def test_real_hits_new_connections_and_mutable_caller_isolation(self):
        expected = self.original()
        with patch.object(history, 'load_presentations', wraps=history.load_presentations) as loader:
            first = self.read()
            self.assertEqual(first, expected)
            first[KEY][DAY]['management_value'] = 'mutated'
            with closing(self.connect()) as conn:
                statements = []; conn.set_trace_callback(statements.append)
                self.assertEqual(self.cache.load(conn, bundle_version='b'), expected)
                self.assertFalse(conn.in_transaction)
            self.assertEqual(loader.call_count, 1)
            self.assertFalse(any('json_each(' in sql.lower() or 'select plan_json' in sql.lower() for sql in statements))
            self.assertGreater(self.cache.retained_bytes, 0)

    def test_same_headers_wal_update_and_bundle_isolation(self):
        self.read()
        self.update(cell('changed-only-plan-json'))
        self.assertEqual(self.read(), self.original())
        self.assertEqual(self.read()[KEY][DAY]['management_value'], 'changed-only-plan-json')
        self.writer.execute('INSERT INTO sheet_vitrina_v1_ready_snapshots VALUES(?,?,?,?,?,?,?)',
                            ('other', DAY, plan(cell('another-bundle')), 's', 'v', DAY, DAY))
        self.writer.commit()
        self.assertEqual(self.read(bundle='other'), self.original(bundle='other'))
        self.assertEqual(self.read()[KEY][DAY]['management_value'], 'changed-only-plan-json')

    def test_old_pinned_snapshot_does_not_reuse_newer_cells(self):
        with closing(self.connect()) as older:
            older.execute('BEGIN')
            old = self.cache.load(older, bundle_version='b')
            self.update(cell('new'))
            self.assertEqual(self.read()[KEY][DAY]['management_value'], 'new')
            self.assertEqual(self.cache.load(older, bundle_version='b'), old)
            self.assertTrue(older.in_transaction)
            older.rollback()

    def test_replacement_same_headers_and_revision_never_crosses_open_handles(self):
        self.writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        self.writer.execute('PRAGMA journal_mode=DELETE')
        self.writer.commit()
        with closing(self.connect()) as older:
            old = self.cache.load(older, bundle_version='b')
            replacement = self.path.with_suffix('.replacement')
            with sqlite3.connect(replacement) as next_db:
                self.writer.backup(next_db)
                revision = next_db.execute('SELECT revision FROM sheet_vitrina_v1_ready_revisions').fetchone()[0]
                next_db.execute('UPDATE sheet_vitrina_v1_ready_snapshots SET plan_json=?', (plan(cell('replacement')),))
                # Deliberately collide every compact source field. Only the
                # handle-bound inode proof can distinguish these two files.
                next_db.execute('UPDATE sheet_vitrina_v1_ready_revisions SET revision=?', (revision,))
            replacement.replace(self.path)
            self.assertEqual(self.cache.load(older, bundle_version='b'), old)
            self.assertEqual(self.read()[KEY][DAY]['management_value'], 'replacement')

    def test_replacement_while_opening_is_rejected(self):
        replacement = self.path.with_suffix('.replacement')
        with sqlite3.connect(replacement) as next_db:
            self.writer.backup(next_db)
        original_connect = self.registry.connect
        handles = []
        def replace_at_open(*args, **kwargs):
            conn = original_connect(*args, **kwargs)
            handles.append(conn)
            replacement.replace(self.path)
            return conn
        with patch.object(self.registry, 'connect', side_effect=replace_at_open):
            with self.assertRaisesRegex(ValueError, 'file_changed_during_open'):
                self.connect()
        with self.assertRaises(sqlite3.ProgrammingError):
            handles[0].execute('SELECT 1')

    def test_missing_changed_or_unproven_authority_falls_back(self):
        self.read()
        self.writer.execute('DROP TRIGGER ready_history_update')
        self.update(cell('without-authority'))
        with patch.object(history, 'load_presentations', wraps=history.load_presentations) as loader:
            self.assertEqual(self.read(), self.original())
            self.read()
            self.assertEqual(loader.call_count, 3)
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)) as plain:
            plain.execute('PRAGMA query_only=ON')
            self.assertEqual(self.cache.load(plain, bundle_version='b'), self.original())
            self.assertFalse(plain.in_transaction)

    def test_malformed_json_and_malformed_dated_cell_errors_are_not_cached_away(self):
        self.read()
        for raw in ('bad-json', plan('not-json-either')):
            self.writer.execute('UPDATE sheet_vitrina_v1_ready_snapshots SET plan_json=?', (raw,))
            self.writer.commit()
            with self.assertRaises(sqlite3.OperationalError):
                self.original()
            with self.assertRaises(sqlite3.OperationalError):
                self.read()

    def test_like_policy_and_invalid_latest_override_remain_exact(self):
        self.writer.execute('INSERT INTO sheet_vitrina_v1_ready_snapshots VALUES(?,?,?,?,?,?,?)',
            ('b', '2026-10-17', plan({**cell('invalid-uppercase'), 'source_snapshot_id':'LAST-KNOWN-COST:uppercase'}),
             's', 'v', '2026-10-17', '2026-10-17'))
        self.writer.commit()
        insensitive = self.read()
        with closing(self.connect()) as conn:
            conn.execute('PRAGMA case_sensitive_like=ON')
            sensitive = self.cache.load(conn, bundle_version='b')
            self.assertEqual(sensitive, self.original(conn))
        self.assertNotEqual(sensitive, insensitive)

    def test_unrelated_commit_does_not_reload_ready_or_hold_owner_transaction(self):
        original = history.load_presentations
        def checked(conn, **kwargs):
            self.assertFalse(conn.in_transaction)
            self.writer.execute('BEGIN IMMEDIATE')
            self.writer.execute('INSERT INTO unrelated_log VALUES(1)')
            self.writer.commit()
            return original(conn, **kwargs)
        with patch.object(history, 'load_presentations', side_effect=checked) as loader:
            self.read(); self.read()
            self.assertEqual(loader.call_count, 1)

    def test_insert_delete_tombstone_during_detached_read_prevents_population(self):
        original = history.load_presentations
        def mutate_once(conn, **kwargs):
            result = original(conn, **kwargs)
            self.writer.execute('INSERT INTO sheet_vitrina_v1_ready_snapshots VALUES(?,?,?,?,?,?,?)',
                ('b', '2026-10-18', plan(cell('transient')), 's', 'v', DAY, DAY))
            self.writer.execute("DELETE FROM sheet_vitrina_v1_ready_snapshots WHERE as_of_date='2026-10-18'")
            self.writer.commit()
            return result
        with patch.object(history, 'load_presentations', side_effect=mutate_once):
            self.read()
        self.assertEqual(self.cache.retained_bytes, 0)
        with patch.object(history, 'load_presentations', wraps=original) as loader:
            self.read(); self.read()
            self.assertEqual(loader.call_count, 1)

    def test_approved_overlay_revalidates_current_book_even_on_a_raw_cell_hit(self):
        prior = shared_day('2026-10-15', {'1': ('resolved','12.5')})
        exact = SharedSkuCostSnapshot([prior], effective_date='2026-10-15')
        estimate = {**cell('applied'), 'quality_state':'management_estimate', 'target_date':DAY,
            'operation_id':'approved-test', 'source_as_of_date':'2026-10-15', 'management_value':'12.5',
            'source_day_version_id':prior['version_id'], 'source_digest':prior['rows']['1']['source_digest'],
            'evidence':{'selection_method':'latest_same_sku_closed_resolved_on_or_before_target'}}
        self.update(estimate)
        with patch.object(history, 'load_presentations', wraps=history.load_presentations) as loader:
            for invalid_from in (None, DAY):
                object.__setattr__(exact, 'invalid_from_date', invalid_from)
                with closing(self.connect()) as conn:
                    actual = approved_reporting_snapshot(exact, conn, report_read=True)
                    expected = approved_reporting_snapshot(exact, conn)
                self.assertEqual(actual.metadata(), expected.metadata())
                self.assertEqual(actual.resolve(nm_id='1', operation_date=date.fromisoformat(DAY)),
                                 expected.resolve(nm_id='1', operation_date=date.fromisoformat(DAY)))
            # Two uncached controls + a single load for both cached calls.
            self.assertEqual(loader.call_count, 3)

    def test_byte_budget_and_query_only_guard(self):
        tiny = cached.ReportCostPresentations(max_retained_bytes=1)
        with patch.object(history, 'load_presentations', wraps=history.load_presentations) as loader:
            with closing(self.connect()) as conn:
                tiny.load(conn, bundle_version='b'); tiny.load(conn, bundle_version='b')
                self.assertEqual(tiny.retained_bytes, 0)
                conn.execute('PRAGMA query_only=OFF')
                self.cache.load(conn, bundle_version='b'); self.cache.load(conn, bundle_version='b')
                self.assertFalse(conn.in_transaction)
            self.assertEqual(loader.call_count, 4)

    def test_missing_row_revision_and_temp_shadow_never_use_cached_main_cells(self):
        self.read()
        self.writer.execute('DELETE FROM sheet_vitrina_v1_ready_revisions')
        self.writer.commit()
        with patch.object(history, 'load_presentations', wraps=history.load_presentations) as loader:
            self.read(); self.read()
            self.assertEqual(loader.call_count, 2)
        ready.ensure_publication_schema(self.writer); self.writer.commit()
        with closing(self.connect()) as conn:
            conn.execute('PRAGMA query_only=OFF')
            conn.execute('CREATE TEMP TABLE sheet_vitrina_v1_ready_snapshots AS SELECT * FROM main.sheet_vitrina_v1_ready_snapshots')
            conn.execute('UPDATE temp.sheet_vitrina_v1_ready_snapshots SET plan_json=?', (plan(cell('temporary-shadow')),))
            conn.commit()
            conn.execute('PRAGMA query_only=ON')
            self.assertEqual(self.cache.load(conn, bundle_version='b'), self.original(conn))
            self.assertEqual(self.cache.load(conn, bundle_version='b')[KEY][DAY]['management_value'], 'temporary-shadow')

    def test_large_ready_scan_actual_hot_hit(self):
        padding = [['row'] + list(range(1000)) for _ in range(400)]
        irrelevant = {f'SKU:{nm}|other_metric': {DAY: {'source':'ordinary','value':nm}} for nm in range(500)}
        envelope = {'metadata': {'server_cell_presentation':irrelevant}, 'sheets':[{'rows':padding}]}
        encoded = json.dumps(envelope, separators=(',',':'))
        self.writer.executemany('INSERT INTO sheet_vitrina_v1_ready_snapshots VALUES(?,?,?,?,?,?,?)',
            [('b', f'2026-11-{i:02}', encoded, 's', 'v', DAY, DAY) for i in range(1,25)])
        self.writer.commit()
        with patch.object(history, 'load_presentations', wraps=history.load_presentations) as loader:
            started = time.perf_counter(); first = self.read(); cold = time.perf_counter()-started
            started = time.perf_counter(); second = self.read(); hot = time.perf_counter()-started
            self.assertEqual(first, second)
            self.assertEqual(second, self.original())
            self.assertEqual(loader.call_count, 2)  # One miss + independent control.
        print(f'report-approved-cells {len(encoded)*24:,} synthetic JSON bytes: cold={cold:.4f}s hot={hot:.4f}s; hot full scans=0')


if __name__ == '__main__':
    unittest.main()
