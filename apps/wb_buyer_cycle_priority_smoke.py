"""Offline regressions for buyer scheduling with missing, late and partial evidence."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.application import wb_buyer_cycle_priority as buyer
from packages.application.wb_fbs_orders import OBSERVATIONS_TABLE


class PriorityTests(unittest.TestCase):
    def test_warehouse_scope_and_intervals(self):
        start = datetime.fromisoformat('2026-12-06T00:00:00+05:00')
        cutoff = datetime.fromisoformat('2026-12-06T09:15:00+05:00')
        rows = [{'observed_at': '2026-12-06T00:30:00+05:00', 'seller_warehouse_id': 11},
                {'observed_at': '2026-12-06T03:30:00+05:00', 'seller_warehouse_id': 22}]
        partial = buyer._stock_coverage(rows[:1], {11, 22}, start, cutoff)
        self.assertEqual(partial['warehouse_state'], 'partial')
        self.assertEqual(partial['missing_warehouse_ids'], [22])
        all_seen = buyer._stock_coverage(rows, {11, 22}, start, cutoff)
        self.assertEqual(all_seen['warehouse_state'], 'all_expected_observed')
        self.assertEqual(all_seen['windows_without_readings'], ['2026-12-06T06:00:00+05:00'])
        self.assertEqual(list(all_seen['missing_warehouses_by_closed_window'].values()), [[22], [11], [11, 22]])
        unknown = buyer._stock_coverage(rows, None, start, cutoff)
        self.assertEqual(unknown['warehouse_state'], 'expected_roster_unknown')
        self.assertIsNone(unknown['missing_warehouses_by_closed_window'])

    def test_orders_before_funnel_and_dated_available_stock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = SimpleNamespace(runtime_dir=root, db_path=root / 'source.sqlite')
            with closing(sqlite3.connect(runtime.db_path)) as con, con:
                con.execute('CREATE TABLE temporal_source_slot_snapshots(source_key,snapshot_date,snapshot_role,captured_at,payload_json)')
                day = '2026-12-06'
                zero = {'date': day, 'nm_id': 22, 'metric': 'orderCount', 'value': 0}
                positive = dict(zero, nm_id=33, value=2)
                payload = dict(kind='success', date_from=day, date_to=day, items=[zero, positive])
                con.execute("INSERT INTO temporal_source_slot_snapshots VALUES('sales_funnel_history',?,'accepted_current_snapshot',?,?)",
                            (day, '2026-12-06T07:30:00Z', json.dumps(payload)))
            db = root / 'fbs_observer' / 'observations.sqlite3'
            db.parent.mkdir()
            with closing(sqlite3.connect(db)) as con, con:
                con.execute(f'CREATE TABLE {OBSERVATIONS_TABLE}(nm_id,source_created_at,observed_at,is_zero_order)')
                con.executemany(f'INSERT INTO {OBSERVATIONS_TABLE} VALUES(?,?,?,?)', [
                    (11, '2026-12-05T19:00:00Z', '2026-12-06T07:00:00Z', 0),
                    (22, '2026-12-05T18:59:59Z', '2026-12-06T07:00:00Z', 0),
                    (44, '2026-12-06T07:00:00Z', '2026-12-06T08:00:00Z', 0),
                ])
            ids = [11, 22, 33, 44, 55]
            earlier = datetime.fromisoformat('2026-12-06T07:15:00+00:00')
            observed = lambda value, t: {'value': value, 'observed_at': t}
            wb = {nm: [observed(0, '2026-12-06T07:00:00Z')] for nm in ids}
            fbs = {nm: [observed(0, '2026-12-06T07:00:00Z')] for nm in ids}
            fbs[55].append(observed(4, '2026-12-06T07:20:00Z'))
            with patch.object(buyer, 'read_official_wb_day_observations', return_value=wb), \
                 patch.object(buyer, 'dated_stock_observations', return_value=fbs):
                first = buyer.load_priority(runtime, day, earlier, ids)
                self.assertEqual(first['priority_nm_ids'], [11])
                self.assertEqual(first['by_nm_id'][22], 'undetermined')
                latest = buyer.load_priority(runtime, day, datetime.fromisoformat('2026-12-06T07:30:00+00:00'), ids)
                self.assertEqual(latest['priority_nm_ids'], [11, 33, 55])
                self.assertEqual(latest['by_nm_id'][22], 'zero_in_retained_observations')
                self.assertEqual(latest['missing_sources'][44], ['orders'])
                self.assertEqual(latest['shadow_obligation'][22]['state'], 'requires_reconciliation')
                self.assertEqual(first['stock_coverage'], 'retained_warehouse_observations_only')


if __name__ == '__main__':
    unittest.main()
