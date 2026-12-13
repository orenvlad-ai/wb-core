"""Local-only exact FBS list oracle and historical-read work regression gate."""
from contextlib import closing, contextmanager
import hashlib
from pathlib import Path
import sqlite3
import statistics
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.application import wb_fbs_orders as orders

STAMP = "2026-08-12T09:00:00Z"
ORIGINAL_CTE = orders._current_cte
ORIGINAL_CONNECT = orders._connect_readonly


def insert(conn, table, values):
    keys = list(values)
    conn.execute(f"INSERT INTO {table}({','.join(keys)}) VALUES({','.join('?' for _ in keys)})", list(values.values()))


def observation(order, revision):
    return dict(observation_id=f"observation-{order}-{revision}", order_id=order,
        source_revision=f"revision-{revision}", supply_id=f"WB-{order % 9}", delivery_type="fbs",
        source_created_at=f"2026-08-{order % 20 + 1:02d}T08:00:00Z", warehouse_id=99 if order % 5 == 0 else 100,
        nm_id=1000 + order, chrt_id=2000 + order, seller_sku=f"SKU-{order}",
        skus_json='[]' if order % 7 == 0 else '["barcode"]', observed_at=STAMP,
        collector_date_from=1, collector_date_to=2, collector_cursor=0)


def evidence(order, revision):
    return dict(evidence_id=f"evidence-{order}-{revision}", order_id=order,
        order_revision=f"revision-{revision}", nm_id=1000 + order, warehouse_id=100,
        outcome="matched", evidence_digest=f"digest-{order}-{revision}", observed_at=STAMP)


def transition(order, revision):
    values = dict(transition_id=f"transition-{order}-{revision}", transition_digest=f"digest-{order}-{revision}",
        order_id=order, previous_episode_sequence=revision + 1, current_episode_sequence=revision + 2,
        detected_at=STAMP)
    for side in ("previous", "current"):
        values.update({f"{side}_order_revision": f"revision-{revision}", f"{side}_status_digest": f"digest-{revision}",
            f"{side}_supplier_status": "complete", f"{side}_wb_status": "waiting" if side == "previous" else "sorted",
            f"{side}_source_observed_at": "", f"{side}_local_first_seen_at": STAMP, f"{side}_local_last_seen_at": STAMP})
    return values


def seed(path, *, order_count=120, history=30):
    with closing(sqlite3.connect(path)) as conn, conn:
        orders.ensure_wb_fbs_orders_schema(conn)
        schemas = {
            orders.CUTOVER_MANIFESTS_TABLE: "cutover_id TEXT PRIMARY KEY,cutover_at TEXT",
            orders.LIFECYCLE_EVENTS_TABLE: "event_sequence INTEGER PRIMARY KEY,order_id INTEGER,cutover_id TEXT,event_type TEXT,evidence_digest TEXT,occurred_at TEXT",
            orders.LIFECYCLE_CURRENT_TABLE: "cutover_id TEXT,order_id INTEGER,state TEXT,quantity INTEGER,facility_id TEXT,frozen_wac_rub TEXT,debit_event_id TEXT,updated_at TEXT",
            orders.LIFECYCLE_RECONCILIATION_TABLE: "cutover_id TEXT,order_id INTEGER,reason_code TEXT,evidence_digest TEXT",
            orders.LIFECYCLE_LATE_EVIDENCE_TABLE: "cutover_id TEXT,order_id INTEGER,reason_code TEXT,evidence_digest TEXT",
            orders.LIFECYCLE_IDENTITY_PENDING_TABLE: "pending_id TEXT,order_id INTEGER,cutover_id TEXT,reason_detail_code TEXT,source_status_observation_sequence INTEGER",
            orders.LIFECYCLE_IDENTITY_PENDING_RESOLUTIONS_TABLE: "pending_id TEXT",
        }
        for table, schema in schemas.items():
            conn.execute(f"CREATE TABLE {table}({schema})")
        conn.executemany(f"INSERT INTO {orders.CUTOVER_MANIFESTS_TABLE} VALUES(?,?)", [('old', '2026-08-01'), ('new', '2026-08-02')])
        for mid, warehouse, facility in [('w1', 100, 'ff-a'), ('w2', 99, 'ff-a'), ('w3', 99, 'ff-b')]:
            insert(conn, orders.WAREHOUSE_MAPPINGS_TABLE, dict(mapping_id=mid, seller_warehouse_id=warehouse,
                facility_id=facility, mapping_digest=mid, created_at=STAMP, created_by='fixture'))
        for order in range(1, order_count + 1):
            for revision in range(history):
                insert(conn, orders.OBSERVATIONS_TABLE, observation(order, revision))
                if order % 17:
                    insert(conn, orders.IDENTITY_EVIDENCE_TABLE, evidence(order, revision))
                if order % 19:
                    insert(conn, orders.STATUS_TRANSITIONS_TABLE, transition(order, revision))
            if order % 3:
                insert(conn, orders.IDENTITY_MAPPINGS_TABLE, dict(mapping_id=f'i-{order}', source_nm_id=1000 + order,
                    source_chrt_id=2000 + order, source_barcode='barcode', source_sku=f'SKU-{order}',
                    target_nm_id=3000 + order, mapping_digest=f'i-{order}', created_at=STAMP, created_by='fixture'))
            supplier, wb = [('confirm', 'waiting'), ('complete', 'sorted'), ('complete', 'sold'), ('cancel', 'canceled')][order % 4]
            insert(conn, orders.STATUS_CURRENT_TABLE, dict(order_id=order, order_revision=f'revision-{history - 1}',
                status_digest=f'status-{order}', supplier_status=supplier, wb_status=wb,
                local_first_seen_at=STAMP, local_last_seen_at=STAMP, observation_count=history, episode_sequence=history))
            if order % 2:
                conn.execute(f"INSERT INTO {orders.LIFECYCLE_CURRENT_TABLE} VALUES(?,?,?,?,?,?,?,?)",
                    ('new', order, ['reserved', 'fulfilled', 'fulfilled_reconciliation'][order % 3], 1, 'ff-a', '23.50', f'debit-{order}', STAMP))
            for cutover in ('old', 'new'):
                conn.execute(f"INSERT INTO {orders.LIFECYCLE_EVENTS_TABLE}(order_id,cutover_id,event_type,evidence_digest,occurred_at) VALUES(?,?,?,?,?)",
                    (order, cutover, 'handoff', f'event-{order}-{cutover}', STAMP))
            if order % 9 == 0:
                conn.execute(f"INSERT INTO {orders.LIFECYCLE_RECONCILIATION_TABLE} VALUES(?,?,?,?)", ('new', order, 'reconciliation', f'rc-{order}'))
            if order % 11 == 0:
                conn.execute(f"INSERT INTO {orders.LIFECYCLE_LATE_EVIDENCE_TABLE} VALUES(?,?,?,?)", ('new', order, 'late', f'late-{order}'))
            if order % 13 == 0:
                conn.execute(f"INSERT INTO {orders.LIFECYCLE_IDENTITY_PENDING_TABLE} VALUES(?,?,?,?,?)", (f'pending-{order}', order, 'new', 'order_sku_unmapped', order))
        for column in ("episode_sequence INTEGER", "supplier_status TEXT", "wb_status TEXT", "pool TEXT", "nm_id TEXT"):
            conn.execute(f"ALTER TABLE {orders.LIFECYCLE_CURRENT_TABLE} ADD COLUMN {column}")
            conn.execute(f"ALTER TABLE {orders.LIFECYCLE_EVENTS_TABLE} ADD COLUMN {column}")
        for column in ("event_id TEXT", "facility_id TEXT", "quantity INTEGER", "physical_quantity_delta INTEGER"):
            conn.execute(f"ALTER TABLE {orders.LIFECYCLE_EVENTS_TABLE} ADD COLUMN {column}")
        conn.execute(f"UPDATE {orders.LIFECYCLE_CURRENT_TABLE} SET episode_sequence=2, supplier_status='complete', "
                     "wb_status='sold', pool='FBS', nm_id='101'")
        conn.execute("CREATE TABLE wb_finance_weekly_sku_aggregates(seller_id TEXT,week_start TEXT,week_end TEXT,nm_id TEXT,coverage_json TEXT,calculated_at TEXT)")
        # Invalid/unknown cost coverage remains visible, never becomes zero.
        conn.execute("INSERT INTO wb_finance_weekly_sku_aggregates VALUES('seller','2026-08-03','2026-08-09','101','{}',?)", (STAMP,))


@contextmanager
def read_mode(*, legacy=False):
    connections = []
    work = {'steps': 0, 'sql': []}
    def connect(path):
        conn = ORIGINAL_CONNECT(path)
        conn.set_progress_handler(lambda: work.__setitem__('steps', work['steps'] + 1000) or 0, 1000)
        conn.set_trace_callback(work['sql'].append)
        connections.append(conn)
        return conn
    def cte(*, lifecycle_available, latest_only=False, single_order=False):
        return ORIGINAL_CTE(lifecycle_available=lifecycle_available, latest_only=not legacy and latest_only,
                            single_order=not legacy and single_order)
    with patch.object(orders, '_connect_readonly', connect), patch.object(orders, '_current_cte', cte):
        try:
            yield work
        finally:
            for conn in connections:
                conn.close()


class FbsReadSpeed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory(prefix='fbs-list-read-')
        cls.path = Path(cls.temp.name) / 'fixture.sqlite3'
        seed(cls.path)
        cls.reader = orders.WbFbsOrdersCollector(db_path=cls.path, timestamp_factory=lambda: STAMP, source=object(), enabled=False)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def compare(self, **filters):
        with read_mode(legacy=True):
            expected = self.reader.orders_page(**filters)
        with read_mode():
            actual = self.reader.orders_page(**filters)
        self.assertEqual(expected, actual)  # rows, order, counters, all warnings, ETag.
        return actual

    def test_complete_payload_and_filters(self):
        for filters in [{}, {'limit': 10}, {'limit': 100}, {'page': 2, 'limit': 17}, {'page': 999}, {'search': 'WB-1'},
                {'nm_id': 1001}, {'nm_id': 3001}, {'facility_id': 'ff-a'}, {'supply_id': 'WB-4'},
                {'supplier_status': 'complete'}, {'wb_status': 'sold'}, {'date_from': '2026-08-03', 'date_to': '2026-08-10'},
                {'search': 'missing'},
                *({'status_category': category} for category in sorted(orders.STATUS_CATEGORIES))]:
            with self.subTest(filters=filters):
                self.compare(**filters)

    def test_detail_reads_only_selected_history(self):
        for order_id in (1, 2, 11, 13, 17, 19, 120):
            with read_mode(legacy=True) as baseline:
                expected = self.reader.order_detail(order_id, history_limit=3)
            with read_mode() as optimized:
                self.assertEqual(self.reader.order_detail(order_id, history_limit=3), expected)
            self.assertLess(optimized['steps'], baseline['steps'])
        with self.assertRaises(orders.WbFbsOrdersError) as missing:
            self.reader.order_detail(9000)
        self.assertEqual(missing.exception.code, 'fbs_order_not_found')

    def test_missing_optional_lifecycle_schema_preserves_order_history(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'partial.sqlite3'
            seed(path, order_count=5, history=2)
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute(f"DROP TABLE {orders.LIFECYCLE_IDENTITY_PENDING_TABLE}")
                self.assertFalse(orders._lifecycle_available(conn))
            reader = orders.WbFbsOrdersCollector(db_path=path, timestamp_factory=lambda: STAMP, source=object(), enabled=False)
            with read_mode():
                page = reader.orders_page()
                self.assertEqual({row['order_id'] for row in page['rows']}, set(range(1, 6)))
                detail = reader.order_detail(1)
                self.assertEqual(detail['current']['order_id'], 1)
                self.assertEqual(len(detail['history']), 2)
                self.assertIsNone(detail['lifecycle'])
                self.assertEqual(detail['lifecycle_evidence'], [])

    def test_complete_current_rows_and_default_cte(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            suffix = ' SELECT * FROM current_order ORDER BY order_id'
            expected = [dict(row) for row in conn.execute(ORIGINAL_CTE(lifecycle_available=True) + suffix)]
            actual = [dict(row) for row in conn.execute(ORIGINAL_CTE(lifecycle_available=True, latest_only=True) + suffix)]
            self.assertEqual(expected, actual)
            self.assertEqual(len(actual), 120)

    def test_fresh_revision_empty_and_errors(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            insert(conn, orders.OBSERVATIONS_TABLE, observation(1, 999))
            insert(conn, orders.IDENTITY_EVIDENCE_TABLE, evidence(1, 999))
            insert(conn, orders.STATUS_TRANSITIONS_TABLE, transition(1, 999))
        row = self.compare(nm_id=1001)['rows']
        self.assertEqual(next(item for item in row if item['order_id'] == 1)['source_revision'], 'revision-999')
        with TemporaryDirectory() as tmp:
            empty_path = Path(tmp) / 'empty.sqlite3'
            with closing(sqlite3.connect(empty_path)): pass
            reader = orders.WbFbsOrdersCollector(db_path=empty_path, timestamp_factory=lambda: STAMP, source=object(), enabled=False)
            self.assertEqual(reader.orders_page()['status'], 'schema_absent')
        with self.assertRaises(orders.WbFbsOrdersError) as missing:
            reader.orders_page()
        self.assertEqual(missing.exception.code, 'runtime_store_missing')
        for filters in [{'status_category': 'bad'}, {'date_from': 'bad'}, {'limit': 0}, {'page': 0}, {'search': '%'}, {'search': '_'}]:
            with self.assertRaises(orders.WbFbsOrdersError):
                self.reader.orders_page(**filters)

    def test_historical_and_single_revision_work(self):
        for history in (1, 30):
            with self.subTest(history=history), TemporaryDirectory() as tmp:
                path = Path(tmp) / 'benchmark.sqlite3'
                seed(path, history=history)
                reader = orders.WbFbsOrdersCollector(db_path=path, timestamp_factory=lambda: STAMP, source=object(), enabled=False)
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                values, steps = {}, {}
                results = []
                for legacy in (True, False):
                    durations = []
                    for _ in range(3):
                        with read_mode(legacy=legacy) as work:
                            start = perf_counter(); result = reader.orders_page(limit=10)
                            durations.append((perf_counter() - start) * 1000)
                        self.assertFalse(any(sql.lstrip().split()[0].upper() in {'CREATE','INSERT','UPDATE','DELETE','DROP','ALTER','REPLACE'} for sql in work['sql']))
                    values[legacy], steps[legacy] = statistics.median(durations), work['steps']
                    results.append(result)
                self.assertEqual(*results)
                self.assertLess(steps[False], steps[True] * (0.6 if history > 1 else 1))
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
                print(f'history={history}: median {values[True]:.2f} → {values[False]:.2f} ms; SQLite steps {steps[True]} → {steps[False]}')


if __name__ == '__main__':
    unittest.main()
