"""Synthetic rolling-window regressions. No access to operational snapshots."""
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.day_publication_smoke import catalog_for, number
from packages.application import web_vitrina_history_live_adapter as live
from packages.application.day_publication_protection import preserve_ready
from packages.application.day_publication_retention import FUNNEL, SEARCH, RETAINED, ready_losses
from packages.application.owned_history_native_ack import _object
from packages.application.ready_publication import ExpectedReady, TABLE
from packages.application.web_vitrina_history_compiler import CONTRACT, dates_between, digest
from packages.application.web_vitrina_history_http_read import read_history_page
from packages.application.web_vitrina_history_store import HistoryStore, _atomic
from packages.contracts.sheet_vitrina_v1 import SheetVitrinaV1Envelope, SheetVitrinaWriteTarget


DAYS = dates_between('2026-12-04', '2026-12-17')
PAST, YESTERDAY, TODAY = DAYS[-3:]
ARCHIVE = '2026-12-03'
CART = 'GROUP:clean|avg_addToCartConversion'
BUYOUT = 'TOTAL|buyoutPercent'
ORDERS, AMOUNT = 'TOTAL|total_orderCount', 'TOTAL|total_orderSum'
SKU = 'SKU:1|orderCount'
WEIGHTED = 'TOTAL|weighted_search_position'
FIN = 'TOTAL|total_fin_buyout_rub'
COST = 'TOTAL|total_our_wb_unit_cost_rub'
PROFIT = 'TOTAL|total_proxy_profit_4_rub'
MATTE = 'GROUP:matte|avg_addToCartConversion'
SEARCH_COLUMNS = ('views_current', 'orders_current', 'position_avg', 'ctr_current')


def search_values():
    return {f'SKU:{nm}|{k}': value for nm in range(1, 69)
            for k, value in zip(SEARCH_COLUMNS, [10 + nm, nm, 1.25, 0.25])}


def receipt(key, fields, version='A', hour=8):
    return dict(source_key=key, column_date=YESTERDAY, source_as_of_date=YESTERDAY,
        source_observed_at=f'{TODAY}T{hour:02}:30:00+04:00', version=version, response_complete=True,
        fresh=True, sku_values={key: {str(i): v for i, v in enumerate(values, 1)}
                                for key, values in fields.items()})


def plan(values, sources):
    rows = [[k, k, value, 190] for k, value in values.items()]
    sheet = SheetVitrinaWriteTarget('DATA_VITRINA', '', '', '', '', False,
        ['label', 'key', YESTERDAY, TODAY], rows, len(rows), 4)
    status = replace(sheet, sheet_name='STATUS', rows=[], row_count=0)
    return SheetVitrinaV1Envelope('v', 'snap', YESTERDAY, [YESTERDAY, TODAY], [], {}, [sheet, status],
        dict(day_sources_v1={YESTERDAY: sources}))


def publish(old, incoming):
    expected = ExpectedReady('bundle', YESTERDAY, json.dumps(asdict(old)) if old else None)
    with closing(sqlite3.connect(':memory:')) as conn:
        return preserve_ready(conn, expected, incoming, sealed_only=True)


def values(snapshot):
    return {r[1]: r[2] for r in snapshot.sheets[0].rows}


class ReadyTests(unittest.TestCase):
    def test_partial_merge_inherits_failure_only_until_successful_replacement(self):
        from packages.application.registry_upload_http_entrypoint import _merge_source_group_ready_snapshot
        rid = 'SKU:1|views_current'
        initial = plan({rid: 11}, {SEARCH: receipt(SEARCH, {'views_current': [11]})})
        failed = publish(initial, plan({rid: ''}, {}))
        self.assertIn(SEARCH, failed.metadata[RETAINED][YESTERDAY])
        partial = plan({rid: 21}, {SEARCH: receipt(SEARCH, {'views_current': [21]}, 'B', 11)})
        merged, _ = _merge_source_group_ready_snapshot(
            previous_plan=failed, partial_plan=partial, source_group_id='search',
            source_keys=[SEARCH], metric_keys=['views_current'], business_date=TODAY,
            selected_as_of_date=YESTERDAY, refreshed_at=TODAY + 'T11:00:00Z',
            previous_refreshed_at=TODAY + 'T08:00:00Z')
        self.assertIn(RETAINED, merged.metadata)
        saved = publish(failed, merged)
        self.assertNotIn(RETAINED, saved.metadata)
        self.assertEqual(values(saved)[rid], 21)
        repeated = publish(saved, merged)
        self.assertNotIn(RETAINED, repeated.metadata)
        self.assertEqual(values(repeated)[rid], 21)

    def test_rejected_orders_carry_proxy_but_do_not_roll_back_cost(self):
        initial = plan({SKU: 43, PROFIT: 222, COST: 13},
                       {FUNNEL: receipt(FUNNEL, {'orderCount': [43]})})
        failed = publish(initial, plan({SKU: '', PROFIT: 888, COST: 14}, {}))
        self.assertEqual(values(failed), {SKU: 43, PROFIT: 222, COST: 14})
        fresh = publish(failed, plan({SKU: 43, PROFIT: 201, COST: 14},
                                     {FUNNEL: receipt(FUNNEL, {'orderCount': [43]}, 'B', 11)}))
        self.assertEqual(values(fresh), {SKU: 43, PROFIT: 201, COST: 14})

    def test_failed_search_does_not_prevent_order_correction_or_authorize_a_new_report(self):
        search = search_values()
        prior = receipt(SEARCH, {k: [search[f'SKU:{n}|{k}'] for n in range(1, 69)] for k in SEARCH_COLUMNS})
        order = receipt(FUNNEL, dict(orderCount=[43], orderSum=[1200]))
        before = plan({**search, SKU: 43, WEIGHTED: 12, ORDERS: 2460, AMOUNT: 1174022},
                      {FUNNEL: order, SEARCH: prior})
        fresh = receipt(FUNNEL, dict(orderCount=[44], orderSum=[1669]), 'B', 11)
        attempt = plan({**dict.fromkeys(search, ''), SKU: 44, WEIGHTED: 0, ORDERS: 2461, AMOUNT: 1174491},
                       {FUNNEL: fresh})
        after = publish(before, attempt)
        for _ in range(2):
            data = values(after)
            self.assertEqual({k: data[k] for k in search}, search)
            self.assertEqual((data[SKU], data[ORDERS], data[AMOUNT], data[WEIGHTED]), (44, 2461, 1174491, 12))
            self.assertNotIn(SEARCH, after.metadata['day_sources_v1'][YESTERDAY])
            self.assertEqual(after.metadata[RETAINED][YESTERDAY][SEARCH]['report']['version'], 'A')
            after = publish(after, attempt)
        renewed = deepcopy(prior)
        renewed['version'] = 'B'
        renewed['sku_values']['orders_current']['2'] = 0
        restored = publish(after, plan({**values(after), 'SKU:2|orders_current': 0},
                                       {SEARCH: renewed, FUNNEL: fresh}))
        self.assertEqual(values(restored)['SKU:2|orders_current'], 0)
        self.assertNotIn(RETAINED, restored.metadata)

    def test_open_counts_must_match_the_same_report_even_at_equal_totals(self):
        full = receipt(FUNNEL, dict(cartCount=[1475, 20], open_card_count=[6871, 692]))
        raw = {'SKU:1|cartCount': 1475, 'SKU:2|cartCount': 20, 'SKU:1|open_card_count': 6871,
               'SKU:2|open_card_count': 692, 'TOTAL|avg_addToCartConversion': 1495 / 7563}
        previous = plan(raw, {FUNNEL: full})
        mixed = plan({**raw, 'SKU:1|open_card_count': 692, 'SKU:2|open_card_count': 6871},
                     {FUNNEL: full})
        saved = publish(previous, mixed)
        self.assertEqual(values(saved), raw)
        self.assertEqual(saved.metadata[RETAINED][YESTERDAY][FUNNEL]['reason'], 'operands_mismatch')
        self.assertIsNone(ready_losses(previous, {}, YESTERDAY).get(FUNNEL))
        self.assertEqual(round(147500 / values(saved)['SKU:1|open_card_count'], 2), 21.47)
        self.assertEqual(round(147500 / values(mixed)['SKU:1|open_card_count'], 2), 213.15)
        self.assertEqual(values(publish(None, mixed))['TOTAL|avg_addToCartConversion'], '')

    def test_incomplete_older_wrong_date_then_real_zero(self):
        accepted = receipt(FUNNEL, dict(orderCount=[43]))
        before = plan({SKU: 43}, {FUNNEL: accepted})
        for change in (dict(response_complete=False), dict(version=''), dict(source_as_of_date=TODAY),
                       dict(source_observed_at=TODAY + 'T07:00:00+04:00')):
            attempt = plan({SKU: 0}, {FUNNEL: dict(receipt(FUNNEL, dict(orderCount=[0]), 'B'), **change)})
            self.assertEqual(values(publish(before, attempt))[SKU], 43)
        fresh = plan({SKU: 0}, {FUNNEL: receipt(FUNNEL, dict(orderCount=[0]), 'B', 11)})
        self.assertEqual(values(publish(before, fresh))[SKU], 0)

    def test_reused_version_and_intraday_preview_cannot_supply_the_fallback(self):
        full = receipt(FUNNEL, dict(orderCount=[43], open_card_count=[6871]))
        before = plan({SKU: 43, 'SKU:1|open_card_count': 6871}, {FUNNEL: full})
        changed = plan({SKU: 44, 'SKU:1|open_card_count': 6871}, {
            FUNNEL: receipt(FUNNEL, dict(orderCount=[44], open_card_count=[6871]))})
        after = publish(before, changed)
        self.assertEqual(values(after)[SKU], 43)
        self.assertEqual(after.metadata[RETAINED][YESTERDAY][FUNNEL]['reason'], 'report_version_conflict')
        preview = plan({SKU: 11, 'SKU:1|open_card_count': 100}, {FUNNEL: dict(full, preview=True)})
        invalid = plan({SKU: 43, 'SKU:1|open_card_count': 692}, {FUNNEL: full})
        self.assertEqual(values(publish(preview, invalid)), {SKU: 43, 'SKU:1|open_card_count': ''})


class _RollingCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.store = HistoryStore(root / 'history')
        self.runtime = SimpleNamespace(db_path=root / 'db', runtime_dir=root / 'runtime')
        self.runtime.runtime_dir.mkdir()
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            conn.executescript(f'CREATE TABLE registry_upload_current_state(slot);'
                f'CREATE TABLE {TABLE}(bundle_version,as_of_date,plan_json);')
        self.seed()
        self.initial = deepcopy(self.units)
        vector = dict(coverage='complete_live_native_v1', epoch='a', dates={d: digest(d) for d in self.units})
        self.store.update(vector=vector, catalog=self.catalog, compile_day=self.units.__getitem__,
                          revalidate=lambda: vector)
        self.old = self.store.edition()
        self.adapter = SimpleNamespace(db_path=self.runtime.db_path, runtime_dir=self.runtime.runtime_dir,
            now=datetime(2026, 12, 17, 10, tzinfo=timezone.utc), historical_receipt=None, ready_keys={},
            availability=dict.fromkeys(DAYS, True), days=DAYS, fence='test', stats={}, capture_calls=0,
            max_capture_seconds=20, context={}, lifecycle_quality_resolver=None,
            finish_quality_portion=lambda **kw: None, require_source_families=lambda: None)
        self.compiled = []

    def update(self, epoch='b', limit=14):
        def compile_day(day):
            self.compiled.append(day)
            return deepcopy(self.units[day])
        vector = dict(coverage='complete_live_native_v1', epoch=epoch,
                      dates={d: digest(self.units[d]) for d in DAYS})
        self.adapter.capture = lambda: vector
        compiler = SimpleNamespace(catalog=self.catalog, compile=compile_day)
        with patch.object(live, 'NativeDatedCompiler', return_value=compiler), patch(
                'packages.application.vitrina_daily_sales_history.prepare_writer', return_value=None):
            return live.update_live_history(adapter=self.adapter, runtime=self.runtime, store=self.store,
                                            max_recomputes=limit, rolling14=True, group_blocks=True)

    def read(self, day):
        edition = self.store.edition()
        return _object(self.store, day, edition['days'][day], self.store.day_catalogs(edition)[day],
                       time.monotonic() + 10)

    def change(self, day, rid, value):
        fields = self.units[day]['cells'][rid]
        fields[:2] = [value, str(value)]
        fields[11:13] = ['complete', 0]


class RollingTests(_RollingCase):
    def seed(self):
        self.buyout = [f'SKU:{n}|buyoutPercent' for n in range(1, 100)] + [BUYOUT, 'GROUP:clean|buyoutPercent']
        self.fields = {rid: 0.96 for rid in self.buyout}
        self.fields[self.buyout[0]] = 0
        self.fields.update({CART: 0.1948, MATTE: 0.2, ORDERS: 2460, AMOUNT: 1174022, COST: 13, FIN: 20,
                            PROFIT: 200, 'SKU:1|cartCount': 10, 'SKU:2|cartCount': 20, 'SKU:2|orderCount': 6,
                            'SKU:1|open_card_count': 50, 'SKU:2|open_card_count': 100,
                            'SKU:1|views_current': 15, WEIGHTED: 4, 'GROUP:clean|avg_ads_cpc': 21.07})
        def cell(rid, value):
            prefix, field = rid.split('|')
            return number(value, field, prefix.split(':')[0].lower(),
                          int(prefix[4:]) if prefix.startswith('SKU:') else None)
        self.catalog = catalog_for({r: cell(r, v) for r, v in self.fields.items()})
        self.units = {}
        for day in [ARCHIVE] + DAYS:
            cells = {r: cell(r, v).fields for r, v in self.fields.items()}
            cells[CART][11:13] = ['partial', 3]
            self.units[day] = dict(contract=CONTRACT, date=day, accepted_ready_available=True,
                dated_group_ids={'1': 'group:clean', '2': 'group:matte'},
                members=list(self.fields), context_epoch=self.catalog['context_epoch'], cells=cells,
                source_metric_provenance={CART: {'date': day, 'version': 'old'}})

    def test_two_publications_mid_window_restart_exact_day_and_visible_reason(self):
        for day in DAYS[4:6]:
            for rid in self.buyout:
                self.change(day, rid, None)
        self.change(PAST, CART, 1475 / 692)
        self.units[PAST]['source_metric_provenance'][CART]['version'] = 'mixed'
        self.change(PAST, 'GROUP:clean|avg_ads_cpc', 21.45)
        self.change(YESTERDAY, ORDERS, 2461)
        self.change(YESTERDAY, AMOUNT, 1174491)
        self.change(TODAY, ORDERS, 284)
        self.assertEqual(self.update(limit=7)['status'], 'pending')
        self.assertEqual(self.store.edition(), self.old)
        self.store = HistoryStore(self.store.root)
        self.assertEqual(self.update()['status'], 'published')
        self.assertEqual(self.compiled, DAYS)
        for day in DAYS[:-2]:
            result = self.read(day)
            self.assertEqual(result['cells'], self.initial[day]['cells'])
            self.assertEqual(result['source_metric_provenance'], self.initial[day]['source_metric_provenance'])
        self.assertEqual(self.read(YESTERDAY)['cells'][ORDERS][0], 2461)
        self.assertEqual(self.read(YESTERDAY)['cells'][AMOUNT][0], 1174491)
        self.assertEqual(self.read(TODAY)['cells'][ORDERS][0], 284)
        self.assertEqual(self.store.edition()['days'][ARCHIVE], self.old['days'][ARCHIVE])
        page = read_history_page(self.store, date_from=PAST, date_to=YESTERDAY)
        row = next(r for r in page['table_surface']['rows'] if r['row_id'] == CART)
        self.assertEqual(row['values'][-2][1], 0.1948)
        self.assertIn(PAST, row['values'][-2][8])
        self.assertNotIn(PAST, row['values'][-1][8])
        other = next(r for r in page['table_surface']['rows'] if r['row_id'] == MATTE)
        self.assertNotIn(PAST, other['values'][-2][8])
        self.assertEqual(self.update()['status'], 'unchanged')
        self.assertEqual(self.update('c')['status'], 'published')
        self.assertEqual(self.read(PAST)['cells'][CART], self.initial[PAST]['cells'][CART])
        self.assertEqual(self.read(DAYS[4])['cells'], self.initial[DAYS[4]]['cells'])

    def test_partial_buyout_and_ready_marker_preserve_only_affected_slice(self):
        day = DAYS[4]
        self.change(day, self.buyout[0], None)
        self.change(day, BUYOUT, 0.03)
        self.change(day, COST, 24)
        self.change(day, PROFIT, 400)
        self.change(day, FIN, 40)
        self.change(YESTERDAY, 'SKU:1|views_current', 0)
        self.change(YESTERDAY, WEIGHTED, 3)
        self.change(YESTERDAY, ORDERS, 2461)
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            meta = {RETAINED: {YESTERDAY: {SEARCH: {'reason': 'report_incomplete'}}}}
            conn.execute(f'INSERT INTO {TABLE} VALUES (?,?,?)', ('bundle', YESTERDAY, json.dumps({'metadata': meta})))
        self.adapter.ready_keys[YESTERDAY] = ('bundle', YESTERDAY)
        self.assertEqual(self.update()['status'], 'published')
        data = self.read(day)['cells']
        self.assertEqual(data[BUYOUT][0], 0.96)
        self.assertEqual(data[self.buyout[0]][0], 0)
        self.assertEqual((data[COST][0], data[FIN][0]), (24, 40))
        self.assertEqual(data[PROFIT][0], 400)
        yesterday = self.read(YESTERDAY)['cells']
        self.assertEqual((yesterday[ORDERS][0], yesterday[WEIGHTED][0], yesterday['SKU:1|views_current'][0]),
                         (2461, 4, 15))
        self.change(day, self.buyout[0], 0.99)
        self.change(day, BUYOUT, 0.97)
        self.assertEqual(self.update()['recomputes'], 1)
        self.assertEqual(self.read(day)['cells'][BUYOUT][0], 0.97)
        self.store = HistoryStore(self.store.root)
        self.assertIn('SKU:1|views_current', self.read(YESTERDAY)['publication_retention']['reasons'])
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            report = receipt(SEARCH, dict(views_current=[20]), 'B', 11)
            meta = {'day_sources_v1': {YESTERDAY: {SEARCH: report}}}
            conn.execute(f'UPDATE {TABLE} SET plan_json=? WHERE as_of_date=?',
                         (json.dumps({'metadata': meta}), YESTERDAY))
        self.change(YESTERDAY, 'SKU:1|views_current', 20)
        self.assertEqual(self.update()['recomputes'], 1)
        self.store = HistoryStore(self.store.root)
        recovered = self.read(YESTERDAY)
        self.assertEqual(recovered['cells']['SKU:1|views_current'][0], 20)
        self.assertNotIn('publication_retention', recovered)
        self.assertEqual(self.update()['status'], 'unchanged')

    def test_report_revision_is_scoped_to_the_actual_operand_and_group(self):
        def issue(hour, carts, orders):
            report = receipt(FUNNEL, dict(cartCount=[10, carts], orderCount=[0, orders],
                                          open_card_count=[50, 100]), str(hour), hour)
            report.update(column_date=PAST, source_as_of_date=PAST)
            with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
                conn.execute(f'DELETE FROM {TABLE}')
                conn.execute(f'INSERT INTO {TABLE} VALUES (?,?,?)', ('bundle', PAST, json.dumps(
                    dict(metadata={'day_sources_v1': {PAST: {FUNNEL: report}}}))))
            self.adapter.ready_keys[PAST] = ('bundle', PAST)
            self.change(PAST, 'SKU:2|cartCount', carts)
            self.change(PAST, 'SKU:2|orderCount', orders)
            self.update()
        issue(8, 20, 6)
        self.change(PAST, CART, 1475 / 692)
        self.change(PAST, MATTE, 0.4)
        issue(11, 20, 7)
        data = self.read(PAST)['cells']
        self.assertEqual((data[CART][0], data[MATTE][0], data['SKU:2|orderCount'][0]), (0.1948, 0.2, 7))
        issue(14, 40, 7)
        data = self.read(PAST)['cells']
        self.assertEqual((data[CART][0], data[MATTE][0]), (0.1948, 0.4))
        self.change(PAST, ORDERS, 99)
        self.change(PAST, PROFIT, 999)
        self.update()
        self.assertEqual(self.read(PAST)['cells'][PROFIT][0], 200)

    def test_failure_before_pointer_then_same_checkpoint(self):
        self.change(PAST, CART, 1475 / 692)
        def crash(path, value):
            if path.name == 'CURRENT.json':
                raise TimeoutError
            _atomic(path, value)
        with patch('packages.application.web_vitrina_history_store._atomic', side_effect=crash):
            with self.assertRaises(TimeoutError):
                self.update()
        self.assertEqual(self.store.edition(), self.old)
        self.store = HistoryStore(self.store.root)
        self.assertEqual(self.update()['recomputes'], 0)
        self.assertEqual(self.read(PAST)['cells'][CART], self.initial[PAST]['cells'][CART])

    def test_late_source_changes_its_own_values_only_and_hiding_is_not_deletion(self):
        def evidence(value, version, hour):
            report = receipt(SEARCH, dict(views_current=[value]), version, hour)
            report.update(column_date=PAST, source_as_of_date=PAST)
            meta = {'day_sources_v1': {PAST: {SEARCH: report}}}
            with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
                conn.execute(f'DELETE FROM {TABLE}')
                conn.execute(f'INSERT INTO {TABLE} VALUES (?,?,?)', ('bundle', PAST, json.dumps({'metadata': meta})))
            self.adapter.ready_keys[PAST] = ('bundle', PAST)
        evidence(15, 'a', 8)
        self.update()
        evidence(20, 'b', 11)
        self.change(PAST, 'SKU:1|views_current', 20)
        self.change(PAST, CART, 1475 / 692)
        self.units[PAST]['members'].remove(self.buyout[1])
        self.update()
        after = self.read(PAST)
        self.assertEqual(after['cells']['SKU:1|views_current'][0], 20)
        self.assertEqual(after['cells'][CART][0], 0.1948)
        self.assertNotIn(self.buyout[1], after['members'])
        evidence(10, 'old', 7)
        self.change(PAST, 'SKU:1|views_current', 10)
        self.update()
        self.assertEqual(self.read(PAST)['cells']['SKU:1|views_current'][0], 20)

    def test_rejected_sku_weights_cannot_reach_group_or_store_at_equal_totals(self):
        from packages.application.day_publication_retention import protect_rolling
        old = self.read(PAST)
        old['dated_group_ids']['2'] = 'group:clean'
        old['publication_reports'] = {SEARCH: dict(version='A', content='before',
                                                   observed_at=TODAY + 'T08:30:00+04:00')}
        candidate = deepcopy(old)
        def pair(rid, a, b):
            prefix, field = rid.split('|')
            for unit, value in ((old, a), (candidate, b)):
                if rid not in unit['members']:
                    unit['members'].append(rid)
                unit['cells'][rid] = number(value, field, prefix.split(':')[0].lower(),
                    int(prefix[4:]) if prefix.startswith('SKU:') else None).fields
        pair('SKU:1|orderCount', 2, 1)
        pair('SKU:2|orderCount', 1, 2)
        pair('SKU:1|position_avg', 15, 10)
        pair('SKU:2|position_avg', 30, 40)
        pair('SKU:1|proxy_profit_4_rub', 110, 55)
        pair('SKU:2|proxy_profit_4_rub', 90, 180)
        for scope in ('TOTAL|', 'GROUP:clean|'):
            pair(scope + 'total_orderCount', 3, 3)
            pair(scope + 'total_orderSum', 300, 300)
            pair(scope + 'weighted_search_position', 20, 30)
            pair(scope + 'total_proxy_profit_4_rub', 200, 235)
        pair('GROUP:matte|total_proxy_profit_4_rub', 90, 95)
        pair(COST, 13, 14)
        report = receipt(SEARCH, dict(views_current=[15], position_avg=[10, 40]), 'B', 11)
        report.update(column_date=PAST, source_as_of_date=PAST)
        with patch('packages.application.owned_history_native_ack._object', return_value=old):
            result = protect_rolling(self.store, self.old, candidate, business_day=TODAY,
                                     deadline=time.monotonic() + 10, issues={}, reports={SEARCH: report})
        cells = result['cells']
        self.assertEqual([cells[f'SKU:{i}|orderCount'][0] for i in (1, 2)], [2, 1])
        self.assertEqual([cells[f'SKU:{i}|position_avg'][0] for i in (1, 2)], [10, 40])
        for scope in ('TOTAL|', 'GROUP:clean|'):
            self.assertEqual(cells[scope + 'weighted_search_position'][0], 20)
            self.assertEqual(cells[scope + 'total_proxy_profit_4_rub'][0], 200)
        self.assertEqual(cells[COST][0], 14)
        self.assertEqual(cells['GROUP:matte|total_proxy_profit_4_rub'][0], 95)

    def test_first_late_receipt_can_fill_an_archived_gap_but_not_revise_other_skus(self):
        from packages.application.day_publication_retention import protect_rolling
        now = time.monotonic() + 10
        rid = 'SKU:2|views_current'
        old = self.read(PAST)
        old['cells'][rid] = number(None, 'views_current', 'sku', 2).fields
        old['members'].append(rid)
        for first, expected in ((15, 27), (16, None)):
            candidate = deepcopy(old)
            candidate['cells'][rid] = number(27, 'views_current', 'sku', 2).fields
            candidate['cells']['SKU:1|views_current'][0] = first
            report = receipt(SEARCH, dict(views_current=[first, 27]))
            report.update(column_date=PAST, source_as_of_date=PAST)
            with patch('packages.application.owned_history_native_ack._object', return_value=old):
                result = protect_rolling(self.store, self.old, candidate, business_day=TODAY,
                                         deadline=now, issues={}, reports={SEARCH: report})
            self.assertEqual(result['cells'][rid][0], expected)
            self.assertEqual(result['cells']['SKU:1|views_current'][0], 15)
            self.assertEqual(SEARCH in result.get('publication_reports', {}), first == 15)


class FunnelRetentionTests(_RollingCase):
    prefixes = ('TOTAL', 'GROUP:other', 'GROUP:active')
    metrics = ('ctr', 'total_open_card_count', 'total_view_count')
    groups = {str(n): 'other' if n <= 7 else 'active' for n in range(1, 10)}

    def seed(self):
        items = {f'{scope}|{metric}': number(value, metric, scope.split(':')[0].lower())
                 for scope in self.prefixes for metric, value in zip(
                     self.metrics, (.125, 10, 80) if scope == 'TOTAL' else (.125, 5, 40))}
        self.catalog = catalog_for(items)
        self.units = {d: dict(contract=CONTRACT, date=d, accepted_ready_available=True,
            dated_group_ids={n: 'group:' + key for n, key in self.groups.items()},
            members=list(items), context_epoch=self.catalog['context_epoch'],
            cells={rid: list(item.fields) for rid, item in items.items()}) for d in DAYS}

    def ready(self, day, included, *, failed=False):
        from packages.application.day_publication_retention import IMPRESSIONS
        from packages.application.cycle_catalog_scopes import CycleCatalogScopes
        ids = tuple(map(int, self.groups))
        states = {n: dict(product_type=self.groups[str(n)], in_assortment=n in included,
                          assortment_state='included' if n in included else 'excluded') for n in ids}
        catalog = CycleCatalogScopes('catalog', 'unified', ids, ids, {day: tuple(included)},
            (), (), {day: states}, {}, tuple(dict(nm_id=n, item_id=f'item-{n}') for n in ids))
        metadata = dict(sku_catalog_scopes=catalog.public())
        if failed:
            metadata[RETAINED] = {day: {IMPRESSIONS: dict(reason='report_incomplete')}}
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            conn.execute(f'DELETE FROM {TABLE} WHERE as_of_date=?', (day,))
            conn.execute(f'INSERT INTO {TABLE} VALUES (?,?,?)', ('test', day, json.dumps(dict(metadata=metadata))))
        self.adapter.ready_keys[day] = ('test', day)

    def lose(self, day, prefix, *, optional=False):
        for metric in self.metrics:
            rid = prefix + '|' + metric
            self.change(day, rid, '')
            if not optional:
                self.units[day]['cells'][rid][11:13] = ['unknown_scope', None]

    def test_empty_funnel_group_keeps_its_blanks_through_both_history_passes(self):
        from packages.application.day_publication import TABLE as PUBLICATIONS
        from packages.application.day_publication_protection import preserve_history
        day, prefix = YESTERDAY, 'GROUP:other'
        self.ready(day, [8, 9])
        self.lose(day, prefix, optional=True)
        for active in ('TOTAL', 'GROUP:active'):
            for key, value in zip(self.metrics, (.25, 10, 40)):
                self.change(day, active + '|' + key, value)
        self.update()
        unit = self.read(day)
        self.assertEqual(unit['cells'], self.units[day]['cells'])
        self.assertNotIn('publication_retention', unit)
        self.assertIsNone(unit['publication_ctr_scopes'][prefix])
        refs = self.store.edition()['days']
        self.store = HistoryStore(self.store.root)
        self.assertEqual(self.update()['status'], 'unchanged')
        self.update('c')
        self.assertEqual(self.store.edition()['days'], refs)
        rid = prefix + '|ctr'
        old = dict(fields=self.initial[day]['cells'][rid], provenance=None)
        body = dict(retained={rid: dict(cell=old)}, accepted=dict(cells={}))
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            conn.execute(f'CREATE TABLE {PUBLICATIONS}(day,body,seal)')
            conn.execute(f'INSERT INTO {PUBLICATIONS} VALUES (?,?,NULL)', (day, json.dumps(body)))
        self.assertEqual(preserve_history(self.runtime, unit)['cells'][rid][0], '')
        # A final seal still wins, independently of any rolling protection.
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            body['accepted']['cells'][rid] = old
            conn.execute(f'UPDATE {PUBLICATIONS} SET body=?, seal=?', (json.dumps(body), 'closed'))
        self.assertEqual(preserve_history(self.runtime, unit)['cells'][rid], old['fields'])

    def test_failed_retry_checks_selected_skus_even_at_equal_counts(self):
        self.ready(YESTERDAY, [1, 8, 9])
        self.update()
        self.store = HistoryStore(self.store.root)
        original = self.read(YESTERDAY)['publication_ctr_scopes']
        self.assertTrue(original['GROUP:other'])
        # No current evidence means unknown. Preserve the old observation
        # and its original binding for the next retry, even after restart.
        self.adapter.ready_keys.clear()
        for prefix in self.prefixes:
            self.lose(YESTERDAY, prefix)
        self.update('c')
        lost = self.read(YESTERDAY)
        self.assertEqual(lost['cells'], self.initial[YESTERDAY]['cells'])
        self.assertEqual(lost['publication_ctr_scopes'], original)
        old = self.store.edition()
        self.ready(YESTERDAY, [2, 8, 9], failed=True)
        for prefix in self.prefixes:
            self.lose(TODAY, prefix)
        self.update('d')
        unit = self.read(YESTERDAY)
        for rid in unit['members']:
            keep = rid.startswith('GROUP:active|')
            expected = self.initial if keep else self.units
            self.assertEqual(unit['cells'][rid], expected[YESTERDAY]['cells'][rid], rid)
            self.assertEqual(rid in unit['publication_retention']['reasons'], keep, rid)
        self.assertEqual(self.read(TODAY)['cells'], self.units[TODAY]['cells'])
        from packages.application.day_publication import TABLE as PUBLICATIONS
        from packages.application.day_publication_protection import preserve_history
        # A legacy journal may have no original roster. A second same-scope
        # retry does not make those earlier aggregate cells compatible.
        rows = ['GROUP:other|' + metric for metric in self.metrics]
        body = dict(retained={rid: dict(cell=dict(fields=lost['cells'][rid], provenance=None)) for rid in rows},
                    accepted=dict(cells={}))
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            conn.execute(f'CREATE TABLE {PUBLICATIONS}(day,body,seal)')
            conn.execute(f'INSERT INTO {PUBLICATIONS} VALUES (?,?,NULL)', (YESTERDAY, json.dumps(body)))
        for epoch in ('e', 'f', 'g'):
            checked = preserve_history(self.runtime, unit, store=self.store, old=old, business_day=TODAY)
            self.assertEqual([checked['cells'][rid][0] for rid in rows], ['', '', ''])
            old = self.store.edition()
            self.store = HistoryStore(self.store.root)
            self.update(epoch)
            unit = self.read(YESTERDAY)

    def test_blank_operands_in_both_editions_do_not_justify_the_old_ratio(self):
        prefix = 'GROUP:other'
        # The previous formula used excluded SKUs despite both empty sums.
        for key in self.metrics[1:]:
            self.initial[YESTERDAY]['cells'][prefix + '|' + key][0:2] = ['', '']
        vector = dict(coverage='complete_live_native_v1', epoch='legacy',
                      dates={d: digest(self.initial[d]) for d in DAYS})
        self.store.update(vector=vector, catalog=self.catalog, compile_day=self.initial.__getitem__,
                          revalidate=lambda: vector)
        self.ready(YESTERDAY, [8, 9])
        self.lose(YESTERDAY, prefix)
        self.update()
        unit = self.read(YESTERDAY)
        self.assertEqual(unit['cells'][prefix + '|ctr'][0], '')
        self.assertNotIn('publication_retention', unit)

    def test_legacy_group_change_and_archived_date(self):
        from packages.application.day_publication import TABLE as PUBLICATIONS
        from packages.application.day_publication_protection import preserve_history
        old = self.store.edition()
        self.ready(PAST, [8, 9])
        self.lose(PAST, 'GROUP:other', optional=True)
        self.lose(YESTERDAY, 'GROUP:other')
        self.units[YESTERDAY]['dated_group_ids'].update({'1': 'group:active', '8': 'group:other'})
        self.update()
        self.assertEqual(self.read(YESTERDAY)['cells']['GROUP:other|ctr'][0], '')
        archived = self.read(PAST)
        self.assertEqual(archived['cells'], self.initial[PAST]['cells'])
        self.assertNotIn('publication_ctr_scopes', archived)
        # Existing archive protection still applies to a legacy journal.
        rows = ['GROUP:other|' + metric for metric in self.metrics]
        body = dict(retained={rid: dict(cell=dict(fields=archived['cells'][rid], provenance=None)) for rid in rows},
                    accepted=dict(cells={}))
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            conn.execute(f'CREATE TABLE {PUBLICATIONS}(day,body,seal)')
            conn.execute(f'INSERT INTO {PUBLICATIONS} VALUES (?,?,NULL)', (PAST, json.dumps(body)))
        self.assertEqual(preserve_history(self.runtime, archived, store=self.store, old=old,
                                          business_day=TODAY), archived)
        self.lose(PAST, 'GROUP:other')
        changed = dict(archived, cells=self.units[PAST]['cells'])
        checked = preserve_history(self.runtime, changed, store=self.store, old=old, business_day=TODAY)
        self.assertEqual(checked, archived)

    def test_zero_denominator_is_not_a_failed_measurement(self):
        self.change(YESTERDAY, 'GROUP:other|total_view_count', 0)
        self.change(YESTERDAY, 'GROUP:other|ctr', '')
        self.units[YESTERDAY]['cells']['GROUP:other|ctr'][8] = 'undefined'
        self.update()
        self.assertEqual(self.read(YESTERDAY)['cells']['GROUP:other|ctr'][0], '')


class DiscountTests(_RollingCase):
    metric = 'effective_nonwallet_discount'
    total = 'TOTAL|avg_effective_nonwallet_discount'
    left = 'GROUP:left|avg_effective_nonwallet_discount'
    right = 'GROUP:right|avg_effective_nonwallet_discount'
    sku = 'SKU:1|effective_nonwallet_discount'
    wallet = 'SKU:1|buyer_wallet_price_rub'

    def seed(self):
        from packages.application.sheet_vitrina_v1_authenticated_buyer import (
            SOURCE_KEY, authenticated_buyer_presentation)
        from packages.application.web_vitrina_group_blocks import _buyer_group_provenance
        ids = range(1, 73)
        members = [SimpleNamespace(nm_id=n) for n in ids]
        evaluator = SimpleNamespace(config_for_metric=lambda *a: members)
        groups = {str(n): 'group:left' if n % 2 else 'group:right' for n in ids}
        prices = {n: (.2 if n % 2 else .4) if n <= 66 else None for n in ids}
        items = {f'SKU:{n}|{self.metric}': number(v, self.metric, 'sku', n) for n, v in prices.items()}
        items[self.wallet] = number(320, 'buyer_wallet_price_rub', 'sku', 1)
        for rid, value in ((self.left, .2), (self.right, .4), (self.total, .3)):
            items[rid] = number(value, rid.split('|')[1], 'total' if rid == self.total else 'group')
            items[rid].fields[11:13] = ['partial', 6 if rid == self.total else 3]
        self.catalog = catalog_for(items)
        rows = [[rid, rid, item.fields[0]] for rid, item in items.items()]
        self.units = {}
        for day in DAYS:
            slot = SimpleNamespace(slot_key='closed', column_date=day)
            observed = day + 'T11:05:00+04:00'
            lookup = {n: {self.metric: prices[n], 'metric_observations': {self.metric: dict(
                measured_at=observed, observation_reference=f'sample:{n}', fresh_in_slot=True)}}
                for n in ids if n <= 66}
            lookup[1]['buyer_wallet_price_rub'] = 320
            diagnostics = dict(current_profile_reference='profile-A', current_auth_run_reference='auth-A',
                               frozen_input_digest=digest(day), slot_started_at=day + 'T11:00:00+04:00')
            status = SimpleNamespace(source_key=SOURCE_KEY, temporal_slot=slot.slot_key, diagnostics=diagnostics)
            sources = SimpleNamespace(statuses=[status], slot_lookups={
                slot.slot_key: SimpleNamespace(authenticated_buyer_lookup=lookup)})
            cells = authenticated_buyer_presentation(rows=rows, slots=[slot], live_sources=sources,
                                                     evaluator=evaluator)
            proofs = {rid: dated[day]['source_provenance'] for rid, dated in cells.items()}
            operands = [SimpleNamespace(nm_id=n, values_by_date={day: prices[n]},
                        presentation_by_date=cells[f'SKU:{n}|{self.metric}']) for n in ids]
            for key, rid in (('left', self.left), ('right', self.right)):
                selected = {n for n in ids if groups[str(n)] == 'group:' + key}
                proofs[rid] = _buyer_group_provenance(operands, selected_ids=selected, day=day, group_key=key)
            self.units[day] = dict(contract=CONTRACT, date=day, accepted_ready_available=True,
                dated_group_ids=groups.copy(), members=list(items), context_epoch=self.catalog['context_epoch'],
                cells={rid: list(item.fields) for rid, item in items.items()}, source_metric_provenance=proofs)

    def lose(self, day, *ids):
        for rid in ids or (self.total, self.left, self.right):
            self.change(day, rid, '')
            self.units[day]['cells'][rid][8:13] = ['missing', '', 'missing_scope', 'unknown_scope', None]
            self.units[day]['source_metric_provenance'].pop(rid, None)

    def test_discount_restore_uses_business_midnight(self):
        from packages.application.day_publication_retention import _discount_losses
        day = '2026-12-14'
        self.lose(day)
        previous, current = self.initial[day], self.units[day]
        for tbilisi, ural, valid in (('2026-12-13T22:59:00+04:00', '2026-12-13T23:59:00+05:00', False),
                                     ('2026-12-13T23:00:00+04:00', '2026-12-14T00:00:00+05:00', True),
                                     ('2026-12-14T23:00:00+04:00', '2026-12-15T00:00:00+05:00', False)):
            with self.subTest(tbilisi):
                for unit, measured in ((previous, tbilisi), (current, ural)):
                    for proof in unit['source_metric_provenance'].values():
                        for sample in proof.get('metric_observations', []):
                            sample['measured_at'] = measured
                restored = _discount_losses(previous, current, set(previous['members']), {})
                self.assertEqual(restored, {self.total, self.left, self.right} if valid else set())

    def test_old_72_with_66_samples_survives_recompile_and_restart(self):
        self.lose(PAST)
        self.change(PAST, self.wallet, 318)
        self.assertEqual(self.update()['status'], 'published')
        self.store = HistoryStore(self.store.root)
        self.assertEqual(self.update()['status'], 'unchanged')
        self.assertEqual(self.update('c')['status'], 'published')
        unit = self.read(PAST)
        for rid in (self.total, self.left, self.right):
            self.assertEqual(unit['cells'][rid], self.initial[PAST]['cells'][rid])
            self.assertEqual(unit['source_metric_provenance'][rid],
                             self.initial[PAST]['source_metric_provenance'][rid])
        proof = unit['source_metric_provenance'][self.total]
        self.assertEqual((proof['requested_count'], proof['daily_covered_count']), (72, 66))
        self.assertEqual(set(unit['publication_retention']['reasons']), {self.total, self.left, self.right})
        self.assertNotIn('wb_buyer_authenticated', unit.get('publication_reports', {}))
        self.assertEqual(unit['cells'][self.wallet][0], 318)
        page = read_history_page(self.store, date_from=PAST, date_to=PAST)
        total = next(r for r in page['table_surface']['rows'] if r['row_id'] == self.total)
        self.assertIn(PAST, total['values'][-1][8])
        self.assertEqual(total['source_provenance_by_date'][PAST], proof)

    def test_no_transfer_between_contexts_no_fabricated_or_mixed_average(self):
        for day in DAYS:
            self.lose(day)
        for i, key in enumerate(('profile_reference', 'auth_run_reference', 'frozen_input_digest', 'business_date')):
            self.units[DAYS[i]]['source_metric_provenance'][self.sku][key] = 'different'
        self.units[DAYS[4]]['source_metric_provenance'].clear()
        self.units[DAYS[5]]['source_metric_provenance'][self.sku]['metric_observations'][0][
            'observation_reference'] = 'different:1'
        self.change(DAYS[6], self.sku, .25)
        self.units[DAYS[7]]['dated_group_ids']['1'] = 'group:right'
        self.lose(DAYS[8], self.sku)
        self.update()
        for day in (*DAYS[:7], YESTERDAY, TODAY):
            self.assertEqual(self.read(day)['cells'][self.total][0], '', day)
        self.assertEqual(self.read(DAYS[6])['cells'][self.sku][0], .25)
        self.assertEqual(self.read(DAYS[7])['cells'][self.left][0], '')
        self.assertEqual(self.read(DAYS[7])['cells'][self.right][0], '')
        restored = self.read(DAYS[8])
        self.assertEqual(restored['cells'][self.sku], self.initial[DAYS[8]]['cells'][self.sku])
        self.assertEqual(restored['source_metric_provenance'][self.sku],
                         self.initial[DAYS[8]]['source_metric_provenance'][self.sku])

    def test_equal_number_does_not_lose_provenance_or_bind_a_new_profile(self):
        same, changed, fresh = DAYS[:3]
        for day in (same, changed, fresh):
            for rid in (self.total, self.left, self.right):
                self.units[day]['source_metric_provenance'].pop(rid)
                self.units[day]['cells'][rid][11:13] = ['complete', 0]
        for detail in self.units[changed]['source_metric_provenance'].values():
            detail['profile_reference'] = 'another'
        self.change(fresh, self.total, .31)
        self.update()
        for day in (same, changed, fresh):
            unit = self.read(day)
            for rid in (self.total, self.left, self.right):
                if day == changed or day == fresh and rid == self.total:
                    self.assertNotIn(rid, unit['source_metric_provenance'])
                    self.assertEqual(unit['cells'][rid], self.units[day]['cells'][rid])
                else:
                    self.assertEqual(unit['cells'][rid], self.initial[day]['cells'][rid])
                    self.assertEqual(unit['source_metric_provenance'][rid],
                                     self.initial[day]['source_metric_provenance'][rid])

    def test_valid_replacement_is_not_frozen(self):
        self.lose(PAST)
        self.update()
        self.units[PAST] = deepcopy(self.initial[PAST])
        for rid, detail in self.units[PAST]['source_metric_provenance'].items():
            if rid.endswith(self.metric):
                if self.units[PAST]['cells'][rid][0] is not None:
                    self.change(PAST, rid, 0)
                detail['frozen_input_digest'] = 'new'
                if 'profile_reference' in detail:
                    detail['profile_reference'] = 'profile-B'
        self.assertEqual(self.update()['recomputes'], 1)
        unit = self.read(PAST)
        self.assertNotIn('publication_retention', unit)
        self.assertEqual(unit['cells'], self.units[PAST]['cells'])
        self.assertEqual(unit['source_metric_provenance'], self.units[PAST]['source_metric_provenance'])

    def test_receipt_conflict_vetoes_restore_and_verified_inactivity_does_not_expand_coverage(self):
        from packages.application.day_sources import BUYER
        days = DAYS[:9]
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            for i, day in enumerate(days):
                self.lose(day)
                binding = dict(profile_reference='profile-A', auth_run_reference='auth-A',
                               frozen_input_digest=digest(day))
                receipt = dict(source_key=BUYER, column_date=day, source_as_of_date=day,
                    requested_nm_ids=list(range(1, 73)), buyer_applicable_nm_ids=list(range(1, 67)),
                    projection_binding=binding, facts={str(n): {self.metric: dict(
                        value=self.units[day]['cells'][f'SKU:{n}|{self.metric}'][0],
                        profile_reference='profile-A', auth_run_reference='auth-A',
                        observation_reference=f'sample:{n}', observed_at=day + 'T11:05:00+04:00')}
                        for n in range(1, 67)})
                if i == 1:
                    binding['profile_reference'] = 'another-profile'
                if i == 2:
                    binding['auth_run_reference'] = 'another-session'
                if i == 3:
                    receipt['facts']['1'][self.metric]['value'] = .41
                if i == 4:
                    receipt['source_as_of_date'] = YESTERDAY
                if i == 5:
                    self.lose(day, *(f'SKU:{n}|{self.metric}' for n in range(1, 67)))
                if i == 6:
                    receipt['buyer_applicable_nm_ids'][-1] = 67
                if i == 7:
                    receipt['buyer_applicable_nm_ids'][-1] = 68
                if i == 8:
                    receipt['buyer_applicable_nm_ids'] = list(range(1, 73))
                meta = {'day_sources_v1': {day: {BUYER: receipt}}}
                conn.execute(f'INSERT INTO {TABLE} VALUES (?,?,?)', ('bundle', day, json.dumps({'metadata': meta})))
                self.adapter.ready_keys[day] = ('bundle', day)
        self.update()
        for day in days:
            unit = self.read(day)
            self.assertNotIn(BUYER, unit.get('publication_reports', {}))
            for rid in (self.total, self.left, self.right):
                keep = (day in (days[0], days[8]) or day == days[3] and rid == self.right
                        or day == days[7] and rid == self.left)
                self.assertEqual(unit['cells'][rid][0], self.initial[day]['cells'][rid][0] if keep else '')
                if keep:
                    self.assertEqual(unit['cells'][rid][11:13], ['partial', 6 if rid == self.total else 3])


if __name__ == '__main__':
    unittest.main(verbosity=2)
