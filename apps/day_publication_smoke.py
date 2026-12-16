"""Offline day closure. Real SQLite, HistoryStore, locks and full cycle entry.

Policy, evidence, amounts and loss of delivery are local boundary fixtures.
No network or runtime outside a per-test TemporaryDirectory.
"""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import sheet_vitrina_v1_closed_backlog_smoke as old
from apps import sheet_vitrina_v1_cycle_wiring_smoke as wiring
from apps.web_vitrina_history_rolling14_smoke import fixture, unit
from apps.web_vitrina_owned_history_worker import settle_published_checkpoint
from packages.application import day_publication_readback as reads
from packages.application import sheet_vitrina_v1_live_plan as live
from packages.application.cycle_catalog_scopes import CycleCatalogScopes, build_scopes
from packages.application import day_publication as publication
from packages.application.day_publication import (Cell, DayInputs, DayPublication, DayChanged, Source,
    status, committed_result, _assessment, _catalog)
from packages.application.owned_history_native_ack import source_stamp, verified_derived_state
from packages.application.owned_history_worker_capability import HistoryDelegationError
from packages.application.ready_publication import readonly, digest as ready_digest, ensure_publication_schema
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.sku_catalog import read_catalog_snapshot
from packages.application.web_vitrina_history_compiler import digest
from packages.application.web_vitrina_history_store import HistoryStore, _atomic

DAY = '2026-12-13'
NOW = datetime.fromisoformat('2026-12-14T05:00:00+04:00')
STAMP = '2026-12-14T01:00:00Z'
SOURCE = 'sales_funnel_history'
A, B = 'SKU:101|orderCount', 'SKU:102|orderCount'
GROUP, TOTAL = 'GROUP:Clean|total_orderCount', 'TOTAL|total_orderCount'
AMOUNT = 'TOTAL|total_orderSum'
FIN = 'TOTAL|total_fin_buyout_rub'


def number(value, metric, kind='total', nm_id=None):
    return Cell(metric, kind, 'group:overview' if kind == 'total' else 'group:Clean', nm_id,
        [value, str(value), 'number', 'number_default', 'renderer:number:number_default',
         '', '', '', '', '', '', '', None, '', '', ''])


def sample():
    return {A: number(1400, 'orderCount', 'sku', 101), B: number(1005, 'orderCount', 'sku', 102),
            GROUP: number(2405, 'total_orderCount', 'group'), TOTAL: number(2405, 'total_orderCount'),
            AMOUNT: number(1146937, 'total_orderSum'), FIN: number(3300, 'total_fin_buyout_rub')}


def scope():
    return CycleCatalogScopes('catalog-A', 'unified', (101, 102), (101,), {DAY: (101, 102)},
        (101, 102), (101, 102), {DAY: {nm: {'in_assortment': True, 'product_type': 'Clean'}
                                        for nm in (101, 102)}}, {},
        tuple({'nm_id': nm, 'product_type': 'Clean'} for nm in (101, 102)))


def dated_fixture(day=DAY, ids=(101, 102)):
    """Boundary input in 0307's public format for the all-included fixture."""
    return {day: dict(business_date=day, candidate_nm_ids=list(ids),
        item_ids={str(n): f'product-{n}' for n in ids}, group_membership={str(n): 'Clean' for n in ids},
        assortment_state={str(n): 'included' for n in ids}, working_nm_ids=list(ids),
        pending_nm_ids=[], unknown_assortment_nm_ids=[], unmapped_nm_ids=[], ordered_nm_ids=list(ids),
        applicable_nm_ids=list(ids), auto_required_nm_ids=list(ids), auto_reconciliation_nm_ids=[],
        auto_obligation={str(n): dict(state='required', reason='positive_orders') for n in ids},
        scope_version='scope-A')}


def input_for(part):
    cells = {rid: cell for rid, cell in sample().items() if (rid == FIN) == (part == 'finance')}
    key = 'fin_report_daily' if part == 'finance' else SOURCE
    ids = ('page:1', 'page:2') if part == 'finance' else ('101', '102')
    return DayInputs(DAY, part, scope(), 'rules-A', {rid: (key,) for rid in cells}, {key: ids},
        {key: Source(DAY, 'source-A', STAMP, ids, ids, True, True)}, cells, {}, day_scopes=dated_fixture())


def catalog_for(rows):
    catalog = fixture()
    sku = catalog['rows']['SKU:7|stock']
    catalog['rows'] = {}
    for rid, cell in rows.items():
        row = deepcopy(sku)
        row.update(row_id=rid, row_kind=cell.row_kind, group_id=cell.group_id)
        row['values']['metric_key'][0] = cell.metric_key
        row['values']['nm_id'][0] = cell.nm_id
        catalog['rows'][rid] = row
    catalog['order'] = list(rows)
    return catalog


def switch_values(rows):
    rows[A], rows[B] = replace(rows[A], fields=rows[B].fields), replace(rows[B], fields=rows[A].fields)


class DatedScopeTests(unittest.TestCase):
    def test_group_date_and_ordered_newcomer_from_0307_roster(self):
        # Saved 0242 protocol, roster for 14 December. 103 first appears on 15 December.
        day = '2026-12-14'
        settings = {101: dict(in_assortment=True, assortment_state='included', product_type='Clean'),
                    102: dict(in_assortment=None, assortment_state='pending', product_type='Matte'),
                    104: dict(in_assortment=False, assortment_state='excluded', product_type='Matte')}
        all_ids = (101, 102, 103, 104)
        scopes = CycleCatalogScopes('catalog-rev', 'unified', all_ids, all_ids,
            {day: (101,)}, (), (), {day: settings}, {day: ()},
            tuple(dict(nm_id=n, product_type='Matte', item_id=f'product-{n}') for n in all_ids))
        dated = dict(business_date=day, candidate_nm_ids=[101, 102, 104],
            item_ids={'101': 'product-101', '102': 'product-102', '104': 'product-104'},
            group_membership={'101': 'Clean', '102': 'Matte', '104': 'Matte'},
            assortment_state={'101': 'included', '102': 'pending', '104': 'excluded'},
            working_nm_ids=[101], pending_nm_ids=[102], unknown_assortment_nm_ids=[], unmapped_nm_ids=[],
            ordered_nm_ids=[102], applicable_nm_ids=[101, 102], auto_required_nm_ids=[102],
            auto_reconciliation_nm_ids=[101], auto_obligation={
                '101': dict(state='requires_reconciliation', reason='observation_coverage_unknown'),
                '102': dict(state='required', reason='positive_orders'),
                '104': dict(state='not_required', reason='outside_working_assortment')},
            scope_version='sha256:0d25e17c8e8dc165b45c5ee3d1b8ad7419d68b9ceb145052c0b149a5821347a0')
        ids = ('101', '102', '104')
        data = DayInputs(day, 'main', scopes, 'rules-A', {B: (SOURCE,)}, {SOURCE: ids},
            {SOURCE: Source(day, 'v1', '2026-12-15T01:00:00Z', ids, ids, True, True)},
            {B: replace(number(1, 'orderCount', 'sku', 102), group_id='group:Matte')},
            {}, day_scopes={day: dated})
        catalog = _catalog(scopes, day)
        self.assertEqual(catalog['facts'], [101, 102, 104])
        self.assertEqual(catalog['groups'], dated['group_membership'])
        actual = _assessment(data)
        self.assertEqual(actual['catalog']['day_scope'], dated)
        self.assertEqual(actual['cells'][B]['fields'][0], 1)
        self.assertTrue(_assessment(replace(data, cells={}))['reason'])
        unknown = deepcopy(dated)
        unknown['auto_obligation']['102']['state'] = 'unknown'
        unknown['auto_required_nm_ids'] = []
        for broken in (None, {}, {day: unknown}, {day: dict(dated, applicable_nm_ids=[101])},
                       {'2026-12-15': dated}, {day: dict(dated, business_date='2026-12-15')},
                       {day: dict(dated, auto_required_nm_ids=[])}, {day: dict(dated, scope_version='')},
                       {day: dict(dated, unknown_assortment_nm_ids=[102])},
                       {day: dict(dated, unmapped_nm_ids=[103])}, {day: dict(dated, candidate_nm_ids=all_ids)}):
            self.assertEqual(_assessment(replace(data, day_scopes=broken))['reason'], 'day_catalog_unproven')
        # Same opaque version, but an activity decision actually changed.
        changed = deepcopy(dated)
        changed['auto_obligation']['102']['reason'] = 'positive_stock'
        self.assertNotEqual(actual['revision'], _assessment(replace(data, day_scopes={day: changed}))['revision'])

    def test_dated_revision(self):
        def revision(today, yesterday):
            data = input_for('main')
            scopes = replace(data.scopes, version=today + yesterday,
                rows=tuple(dict(nm_id=n, product_type=today) for n in (101, 102)),
                settings_by_date={DAY: {n: dict(in_assortment=True, assortment_state='included',
                                               product_type=yesterday) for n in (101, 102)}})
            data.day_scopes[DAY]['group_membership'] = {str(n): yesterday for n in (101,102)}
            return _assessment(replace(data, scopes=scopes))['revision']
        baseline = revision('Clean', 'Clean')
        self.assertEqual(baseline, revision('Matte', 'Clean'))
        self.assertNotEqual(baseline, revision('Clean', 'Matte'))



class PublicationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.runtime = RegistryUploadDbBackedRuntime(self.root / 'run')
        self.runtime.ingest_bundle(deepcopy(old.FIXTURE_BUNDLE), activated_at=STAMP)
        self.bundle = self.runtime.load_current_state().bundle_version
        self.history = HistoryStore(self.root / 'history')
        self.now = NOW
        self.data = {part: input_for(part) for part in ('main', 'finance')}
        self.visible = sample()
        self.raw = json.dumps(dict(sheets=[dict(sheet_name='DATA_VITRINA', header=['name','id',DAY],
            rows=[['name',rid,cell.fields[0]] for rid,cell in self.visible.items()])],
            metadata=dict(day_publication=dict(day=DAY, parts={
            part: _assessment(data)['revision'] for part, data in self.data.items()}))))
        self.versions = dict(as_of_date=DAY, bundle_version=self.bundle, snapshot_id='snap',
            refreshed_at=STAMP, publication_operation_id='publish-A', publication_attempt_id='1')
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            ensure_publication_schema(conn)
            conn.execute('''INSERT INTO sheet_vitrina_v1_ready_snapshots
                (as_of_date,bundle_version,snapshot_id,activated_at,refreshed_at,plan_version,plan_json)
                VALUES(?,?,?,?,?,?,?)''', (DAY, self.bundle, 'snap', STAMP, STAMP, 'v1', self.raw))
            conn.execute('''INSERT INTO sheet_vitrina_v1_ready_publications
                (operation_id,attempt_id,kind,bundle_version,as_of_date,expected_digest,inputs_json,
                 book_required,ready_required,state,after_digest,created_at,finished_at)
                VALUES('publish-A','1','ready',?,?,'none','{}',0,1,'complete',?,?,?)''',
                (self.bundle, DAY, ready_digest(self.raw), STAMP, STAMP))
        self.render = patch.object(reads, 'read_visible', side_effect=lambda *_:
                                   {rid: asdict(cell) for rid, cell in self.visible.items()})
        self.reader = self.render.start()
        self.addCleanup(self.render.stop)
        self.publish(self.visible, 'A')
        self.restart()

    def restart(self):
        self.service = DayPublication(self.runtime, self.history.root, now=lambda: self.now,
            read_inputs=lambda conn, day, part: self.data[part])

    def check_locks(self):
        with self.assertRaises(ValueError):
            with self.history._writer():
                self.fail('unlocked history')
        with closing(sqlite3.connect(self.runtime.db_path, timeout=0)) as other:
            with self.assertRaises(sqlite3.OperationalError):
                other.execute('BEGIN IMMEDIATE')

    def publish(self, cells, key, *, omit=()):
        catalog = catalog_for(cells)
        obj = unit(catalog, DAY)
        obj.update(cells={rid: cell.fields for rid, cell in cells.items()},
                   members=[rid for rid in cells if rid not in omit],
                   source_metric_provenance={rid: v.provenance for rid, v in cells.items() if v.provenance})
        vector = dict(coverage='complete_live_native_v1', epoch='context', dates={DAY: digest(key)})
        self.history.update(vector=vector, catalog=catalog, compile_day=lambda _: obj, revalidate=lambda: vector,
                            business_date='2026-12-14')
        edition = self.history.edition()
        with readonly(self.runtime.db_path) as conn:
            fence = reads._native_fence(conn, self.runtime)
            catalog = publication.canonical(reads.catalog_revisions(conn))
        pin = reads.native_binding(DAY, self.history.day_proofs(edition)[DAY], edition['days'][DAY], fence,
            source_stamp(self.runtime.runtime_dir, self.runtime.db_path), self.runtime.db_path)
        self.versions.update(history_edition_id=digest(edition), history_day_binding=pin,
                             history_day_catalog_revisions=catalog)

    def observe(self, part='main', n=1):
        return self.service.observe(DAY, part, operation_id='op'+str(n), planned_at=STAMP,
            started_at=(NOW + timedelta(minutes=n)).isoformat())

    def verify(self, part='main', n=1):
        return self.service.verify(DAY, part, operation_id='op'+str(n), versions=self.versions.copy())

    def test_equal_total_source_and_group_and_finance(self):
        self.observe()
        self.observe('finance')
        self.assertTrue(self.verify('finance')['confirmed_at'])
        other = sample()
        switch_values(other)
        self.publish(other, 'swapped')
        failure = self.verify()
        self.assertEqual(failure['delivery']['history']['rows'], [A, B])
        self.assertEqual(sum(other[k].fields[0] for k in (A, B)), 2405)
        self.assertEqual(other[AMOUNT].fields[0], 1146937)
        self.publish(sample(), 'lost', omit=(GROUP,))
        self.assertEqual(self.verify()['delivery']['history']['rows'], [GROUP])
        other = sample()
        other[A] = replace(other[A], provenance={'report': 'foreign'})
        self.publish(other, 'wrong source')
        self.assertEqual(self.verify()['delivery']['history']['rows'], [A])
        self.publish(sample(), 'correct')
        self.visible.pop(B)
        self.assertEqual(self.verify()['delivery']['ready']['rows'], [B])
        self.visible = sample()
        self.assertTrue(self.verify()['confirmed_at'])
        self.assertTrue(status(self.runtime, DAY, 'finance')['confirmed_at'])

    def test_source_gaps_and_zero_and_late_reply(self):
        original = self.observe()
        data = self.data['main']
        source = data.sources[SOURCE]
        missing = replace(source, complete=False, reason='lost_page', received=('101',))
        self.data['main'] = replace(data, sources={SOURCE: missing}, cells={})
        partial = self.observe(n=2)
        self.assertEqual(partial['retained'], original['retained'])
        self.assertEqual(self.service.due(DAY, 'main')[0]['missing'], ['102'])
        self.assertNotIn('confirmed_at', self.verify(n=2))
        with self.assertRaises(DayChanged):
            self.verify(n=1)
        with self.assertRaises(DayChanged):
            self.observe(n=1)
        self.data['main'] = replace(data, cells={**data.cells, A: number(0, 'orderCount', 'sku', 101)},
                                    sources={SOURCE: replace(source, version='B')})
        self.assertEqual(self.observe(n=3)['retained'][A]['cell']['fields'][0], 0)
        self.data['main'] = replace(data, sources={SOURCE: replace(source, observed_at='2026-12-13T20:00:00Z')})
        with self.assertRaisesRegex(DayChanged, 'clock_regressed'):
            self.observe(n=4)

    def test_unavailable_exhausted_and_next_source(self):
        data = self.data['main']
        source = data.sources[SOURCE]
        self.data['main'] = replace(data, required={**data.required, TOTAL: ('report', 'snapshot')},
            coverage={**data.coverage, 'report': ('page',), 'snapshot': ('stock',)},
            sources={SOURCE: replace(source, complete=False, exhausted=True, reason='limit', attempts=4),
                     'snapshot': replace(source, complete=False, recoverable=False, reason='lost_snapshot')})
        before = self.observe()
        self.restart()
        self.assertEqual([i['source_key'] for i in self.service.due(DAY, 'main')], ['report'])
        self.assertEqual(before['accepted']['gaps'][SOURCE]['attempts'], 4)
        self.assertEqual(before['accepted']['gaps']['snapshot']['state'], 'unrecoverable')
        self.assertEqual(before, status(self.runtime, DAY, 'main'))
        self.now += timedelta(days=1)
        with self.assertRaisesRegex(DayChanged, 'outside_yesterday'):
            self.service.due(DAY, 'main')
        self.assertEqual(before, status(self.runtime, DAY, 'main'))

    def test_wrong_date_missing_requirement_and_clock(self):
        data = self.data['main']
        source = data.sources[SOURCE]
        for i, change in enumerate((
                dict(sources={SOURCE: replace(source, snapshot_date='2026-12-14')}),
                dict(sources={SOURCE: replace(source, received=('101','101'))}),
                dict(sources={SOURCE: replace(source, requested=('101',))}),
                dict(sources={SOURCE: replace(source, fresh=False)}),
                dict(scopes=replace(data.scopes, error='unknown')),
                dict(cells={r: c for r, c in data.cells.items() if r != GROUP}),
                dict(required={**data.required, 'missing_group': ('not_connected',)}),
                dict(incomplete_reason='unknown_dependency'),
                dict(cells={**data.cells, A: number(None, 'orderCount', 'sku', 101)})), 1):
            self.data['main'] = replace(data, **change)
            self.assertTrue(self.observe(n=i)['reason'])
            self.assertNotIn('confirmed_at', self.verify(n=i))
        self.reader.assert_not_called()

    def test_version_changes_between_reads(self):
        self.observe()
        def switch_ready(*args):
            with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
                conn.execute("UPDATE sheet_vitrina_v1_ready_snapshots SET plan_json='changed'")
                conn.execute("UPDATE sheet_vitrina_v1_ready_snapshots SET plan_json=?", (self.raw,))
            return {rid: asdict(cell) for rid, cell in self.visible.items()}
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            conn.execute('PRAGMA journal_mode=WAL')
        self.reader.side_effect = switch_ready
        with self.assertRaises(DayChanged):
            self.verify()
        self.assertNotIn('confirmed_at', status(self.runtime, DAY, 'main'))

    def test_change_right_before_commit_and_harmless_catalog_field(self):
        self.observe()
        previous = self.data['main']
        for change in ('history', 'scope', 'source', 'rules', 'midnight'):
            def race(*args):
                if change == 'history':
                    self.publish(sample(), 'B')
                elif change == 'scope':
                    self.data['main'] = replace(previous, day_scopes=dated_fixture(ids=(101,102,103)))
                elif change == 'source':
                    self.data['main'] = replace(previous, coverage={SOURCE: ('101','102','103')})
                elif change == 'rules':
                    self.data['main'] = replace(previous, rules_version='B')
                else:
                    self.now += timedelta(days=1)
                return original(*args)
            original = reads.hold
            with patch.object(reads, 'hold', side_effect=race):
                with self.assertRaises(DayChanged, msg=change):
                    self.verify()
            self.now = NOW
            self.data['main'] = previous
        self.data['main'] = replace(previous, scopes=replace(previous.scopes, version='26 prices'))
        self.assertTrue(self.verify()['confirmed_at'])

    def test_historical_change_then_only_today_and_closed_day(self):
        self.observe()
        data = self.data['main']
        yesterday = deepcopy(data)
        yesterday.scopes.settings_by_date[DAY][102]['product_type'] = 'Matte'
        yesterday.day_scopes[DAY]['group_membership']['102'] = 'Matte'
        self.data['main'] = yesterday
        with self.assertRaisesRegex(DayChanged, 'day_inputs_changed'):
            self.verify()
        self.assertIsNone(committed_result(self.runtime, DAY, 'main')['confirmation'])
        # A real catalogue write also bumps a physical revision for all dates.
        self.runtime.save_nomenclature_item(dict(item_id='only-today', nm_id=103, our_sku='only-today',
            is_active=True, created_at=STAMP, updated_at=STAMP))
        with readonly(self.runtime.db_path) as conn:
            self.assertNotEqual(json.loads(self.versions['history_day_catalog_revisions']), reads.catalog_revisions(conn))
        current = replace(data.scopes, version='today', facts=(101,102,103),
            rows=tuple(dict(nm_id=n, product_type='Matte') for n in (101,102,103)))
        self.data['main'] = replace(data, scopes=current, day_scopes={**data.day_scopes,
            '2026-12-14': dated_fixture('2026-12-14', (101,102,103))['2026-12-14']})
        saved = self.verify()
        self.assertTrue(saved['confirmed_at'])
        self.data['main'] = yesterday
        self.assertEqual(self.observe(n=2), saved)
        self.assertEqual(self.verify(), saved)

    def test_dated_change_between_reads_and_immediately_before_commit(self):
        self.observe()
        data = self.data['main']
        def change(kind):
            updated = deepcopy(data)
            if kind == 'group':
                updated.scopes.settings_by_date[DAY][102]['product_type'] = 'Other'
                updated.day_scopes[DAY]['group_membership']['102'] = 'Other'
            elif kind == 'composition':
                updated = replace(updated, day_scopes=dated_fixture(ids=(101,102,103)))
                updated.scopes.settings_by_date[DAY][103] = dict(in_assortment=True, product_type='Clean')
                updated.scopes.working_by_date[DAY] = (101,102,103)
            elif kind == 'activity':
                updated.day_scopes[DAY]['auto_obligation']['102']['reason'] = 'positive_stock'
            else:
                updated.day_scopes[DAY]['scope_version'] = 'new-evidence'
            self.data['main'] = updated
        render = self.reader.side_effect
        save = publication._save
        for kind in ('group', 'composition', 'activity', 'scope_version'):
            def during(*args):
                result = render(*args)
                change(kind)
                return result
            def staged(conn, body):
                save(conn, body)
                change(kind)
            for phase in ('between', 'staged'):
                with self.subTest(kind=kind, phase=phase):
                    self.data['main'] = data
                    self.reader.side_effect = during if phase == 'between' else render
                    with patch.object(publication, '_save', side_effect=staged if phase == 'staged' else save):
                        with self.assertRaisesRegex(DayChanged, 'day_inputs_changed'):
                            self.verify()
                    self.assertIsNone(committed_result(self.runtime, DAY, 'main')['confirmation'])
        self.data['main'] = data
        self.assertTrue(self.verify()['confirmed_at'])

    def test_two_today_edits_on_either_side_of_history(self):
        self.observe()
        for nm in (103,104):
            self.runtime.save_nomenclature_item(dict(item_id=f'today-{nm}', nm_id=nm, our_sku=f'today-{nm}',
                is_active=True, created_at=STAMP, updated_at=STAMP))
            if nm == 103:
                self.publish(sample(), 'between-edits')
        self.assertTrue(self.verify()['confirmed_at'])

    def test_catalog_edit_during_visible_read_rechecks_both_projections(self):
        self.observe()
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            conn.execute('PRAGMA journal_mode=WAL')
        render = self.reader.side_effect
        for mode in ('unstable', 'changed', 'same'):
            self.visible = sample()
            calls = []
            def during(*args):
                visible = render(*args)
                calls.append(mode)
                if len(calls) == 1 or mode == 'unstable':
                    with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
                        conn.execute("""UPDATE sheet_vitrina_v1_ready_input_revisions SET revision=revision+1
                            WHERE source_table='sheet_vitrina_v1_nomenclature_items'""")
                    if mode == 'changed':
                        self.visible[B] = replace(self.visible[B], group_id='group:Matte')
                return visible
            self.reader.side_effect = during
            with patch.object(reads, '_object', wraps=reads._object) as history_reads:
                if mode == 'unstable':
                    with self.assertRaises(reads.VisibleCatalogChanged):
                        self.verify()
                elif mode == 'changed':
                    self.assertEqual(self.verify()['delivery']['ready']['rows'], [B])
                else:
                    self.assertTrue(self.verify()['confirmed_at'])
                self.assertEqual(len(calls), 2)
                self.assertEqual(history_reads.call_count, 2)
            self.assertEqual(bool(committed_result(self.runtime, DAY, 'main')['confirmation']), mode == 'same')

    def test_after_commit_interruption_reread_and_late_result(self):
        from contextlib import contextmanager
        self.assertIsNone(committed_result(self.runtime, DAY, 'main'))
        self.observe()
        first = committed_result(self.runtime, DAY, 'main')
        self.observe(n=2)
        later = committed_result(self.runtime, DAY, 'main')
        self.assertGreater(later['sequence'], first['sequence'])
        self.assertIsNone(later['confirmation'])
        original = publication._write
        @contextmanager
        def lose_reply(runtime):
            with original(runtime) as conn:
                yield conn
            raise TimeoutError('lost_after_commit')
        with patch.object(publication, '_write', side_effect=lose_reply):
            with self.assertRaisesRegex(TimeoutError, 'lost_after_commit'):
                self.verify(n=2)
        self.restart()
        result = committed_result(self.runtime, DAY, 'main')
        self.assertEqual((result['day'], result['part'], result['operation_id']), (DAY, 'main', 'op2'))
        self.assertGreater(result['sequence'], later['sequence'])
        self.assertEqual((result['rules_version'],result['scope_version']), ('rules-A','scope-A'))
        self.assertEqual(result['source_versions'][SOURCE], 'source-A')
        proof = result['confirmation']
        self.assertTrue(proof['ready']['matches'] and proof['history']['matches'])
        self.assertEqual(proof['history']['pin']['pointer']['current'], result['versions']['history_edition_id'])
        self.assertEqual(proof['ready']['pin']['operation_id'], result['versions']['publication_operation_id'])
        self.assertIsNone(committed_result(self.runtime, DAY, 'finance'))
        with patch.object(publication, '_write', side_effect=AssertionError('duplicate write')):
            self.verify(n=2)
            self.verify(n=1)
            self.assertEqual(committed_result(self.runtime, DAY, 'main'), result)

    def test_material_change_still_blocks_confirmation(self):
        self.observe()
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            row = conn.execute("""UPDATE sheet_vitrina_v1_ready_input_revisions
                SET revision=revision+1 WHERE source_table='registry_upload_config_v2'""")
            self.assertEqual(row.rowcount, 1)
        with self.assertRaisesRegex(DayChanged, 'day_history_inputs_unproven'):
            self.verify()
        self.assertIsNone(committed_result(self.runtime, DAY, 'main')['confirmation'])


    def test_projection_rollback_closed_and_restart(self):
        self.observe()
        before = committed_result(self.runtime, DAY, 'main')
        self.assertIsNone(before['confirmation'])
        save = publication._save
        def rollback(conn, body):
            save(conn, body)
            self.check_locks()
            self.assertTrue(publication._read(conn, DAY, 'main')['confirmed_at'])
            self.assertEqual(committed_result(self.runtime, DAY, 'main'), before)
            raise ValueError('failed_projection')
        with patch.object(publication, '_save', side_effect=rollback):
            with self.assertRaisesRegex(ValueError, 'failed_projection'):
                self.verify()
        self.restart()
        self.assertEqual(committed_result(self.runtime, DAY, 'main'), before)
        closed = self.verify()
        self.assertTrue(closed['confirmed_at'])
        saved = committed_result(self.runtime, DAY, 'main')
        self.data['main'] = replace(self.data['main'], cells={})
        self.assertEqual(self.observe(n=2), closed)
        self.assertEqual(self.verify(), closed)
        self.assertEqual(self.service.due(DAY, 'main'), [])
        self.assertEqual(committed_result(self.runtime, DAY, 'main'), saved)


    def test_unknown_delivery_restart_and_readback(self):
        self.observe()
        changed = sample()
        switch_values(changed)
        self.publish(changed, 'B')
        sent = []
        def send(operation, accepted):
            self.assertEqual(operation['target'], 'history')
            sent.append(operation)
            self.publish(sample(), 'C')
            raise TimeoutError('lost_after_switch')
        def recover(readback):
            return self.service.recover(DAY, 'main', versions=self.versions, readback=readback, deliver=send, limit=2)
        self.assertIn('pending', recover(lambda _: None))
        self.restart()
        self.assertIn('pending', recover(lambda op: dict(operation={**op, 'operation_id':'late'}, terminal=True,
                                                       outcome='applied', versions=self.versions)))
        self.assertIn('pending', recover(lambda op: dict(operation=op, terminal=False, outcome='absent')))
        with self.assertRaisesRegex(DayChanged, 'readback_required'):
            self.observe(n=2)
        self.assertTrue(recover(lambda op: dict(operation=op, terminal=True,
                                                outcome='applied', versions=self.versions))['confirmed_at'])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['target'], 'history')

    def test_confirmed_absence_only_and_exhaustion(self):
        self.observe()
        switch_values(self.visible)
        sent = []
        for _ in range(3):
            state = self.service.recover(DAY, 'main', versions=self.versions,
                readback=lambda op: dict(operation=op, terminal=True, outcome='absent'),
                deliver=lambda op, _: sent.append(op['target']), limit=2)
        self.assertEqual(sent, ['ready', 'ready'])
        self.assertTrue(state['attempts']['ready']['exhausted'])
        self.assertEqual(self.service.due(DAY,'main'), [])
        self.assertNotIn('confirmed_at', state)
        self.visible = sample()
        self.assertTrue(self.verify()['confirmed_at'])


    def entry(self, port):
        from contextlib import nullcontext
        from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
        entry = SimpleNamespace(runtime=self.runtime, _sheet_cycle_lock=nullcontext(),
            now_factory=lambda: self.now, day_publication_inputs=self.service.read_inputs,
            day_publication_recovery=port,
            sheet_plan_block=SimpleNamespace(list_due_closed_day_retries=lambda: [],
                list_due_current_capture_retries=lambda **kwargs: []),
            build_sheet_server_context=dict, build_sheet_manual_context=dict)
        def retry():
            result = RegistryUploadHttpEntrypoint.run_sheet_temporal_closure_retry_cycle(entry, target_dates=[DAY])
            self.assertEqual(result['scheduled_dates'], [])
            return result['day_publication']['main']
        return retry

    def test_real_absence_history_first_resolve_same_intent_then_only_missing(self):
        current = self.history.root / 'CURRENT.json'
        saved = self.history._current()
        current.unlink()
        ready = {k: v for k, v in self.versions.items() if not k.startswith('history')}
        observed = self.service.intent(self.observe(), 'ready', operation_id='publish-A')
        self.service.intent(observed, 'history', operation_id='op1', ready=ready)
        calls = []
        def probe(op):
            calls.append(('probe', op['operation_id']))
            return dict(operation=op, terminal=True,
                        outcome='applied' if current.exists() else 'absent', versions=self.versions)
        def deliver(op, accepted):
            calls.append((op['target'], op['operation_id']))
            self.assertEqual(op['revision'], accepted['revision'])
            _atomic(current, saved)
            raise TimeoutError()
        retry = self.entry(SimpleNamespace(history_root=self.history.root, limit=2, readback=probe, deliver=deliver))
        self.assertEqual(retry(), 'delivery_absent')
        self.assertEqual(calls, [('probe', 'op1')])
        self.restart()
        self.assertEqual(retry(), 'confirmed')
        self.assertEqual(calls[1][0], 'history')
        self.assertEqual(calls[2], ('probe', calls[1][1]))
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.history._current(), saved)

    def test_no_ready_after_crash_readback_and_separate_following_history(self):
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            conn.execute('DELETE FROM sheet_vitrina_v1_ready_snapshots WHERE as_of_date=?', (DAY,))
            conn.execute('DELETE FROM sheet_vitrina_v1_ready_publications')
        self.service.intent(self.observe(), 'ready', operation_id='ready-failed')
        sent = []
        def probe(op):
            if op['operation_id'] == 'ready-failed':
                return dict(operation=op, terminal=True, outcome='absent')
            return dict(operation=op, terminal=True, outcome='applied', versions=self.versions.copy(),
                        history_not_started=op['target'] == 'ready')
        def send(op, accepted):
            sent.append(op['target'])
            if op['target'] == 'ready':
                self.versions = {k: v for k, v in self.versions.items() if not k.startswith('history')}
                self.versions['publication_operation_id'] = op['operation_id']
                with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
                    conn.execute('''INSERT INTO sheet_vitrina_v1_ready_snapshots
                        (as_of_date,bundle_version,snapshot_id,activated_at,refreshed_at,plan_version,plan_json)
                        VALUES(?,?,?,?,?,?,?)''', (DAY, self.bundle, 'snap', STAMP, STAMP, 'v1', self.raw))
                    conn.execute('''INSERT INTO sheet_vitrina_v1_ready_publications
                        (operation_id,attempt_id,kind,bundle_version,as_of_date,expected_digest,inputs_json,
                         book_required,ready_required,state,after_digest,created_at,finished_at)
                        VALUES(?,'1','ready',?,?,'none','{}',0,1,'complete',?,?,?)''',
                        (op['operation_id'], self.bundle, DAY, ready_digest(self.raw), STAMP, STAMP))
            else:
                self.publish(sample(), 'after-Ready')
        retry = self.entry(SimpleNamespace(history_root=self.history.root, limit=2, readback=probe, deliver=send))
        self.assertEqual(retry(), 'delivery_absent')
        self.assertEqual(retry(), 'history_not_started')
        self.assertEqual(retry(), 'confirmed')
        self.assertEqual(sent, ['ready', 'history'])

    def test_extra_sku_scope_and_05_gate(self):
        self.now = NOW - timedelta(minutes=1)
        with self.assertRaisesRegex(DayChanged, 'control_slot'):
            self.observe()
        self.now = NOW
        data = self.data['main']
        self.assertTrue(_assessment(replace(data, coverage={SOURCE: ()}))['reason'])
        self.assertTrue(_assessment(replace(data, day_scopes=dated_fixture(ids=(101,))))['reason'])
        self.observe()
        rid = 'SKU:103|orderCount'
        self.visible[rid] = number(2, 'orderCount', 'sku', 103)
        self.assertEqual(self.verify()['delivery']['ready']['rows'], [rid])
        self.visible.pop(rid)
        self.data['main'] = replace(data, rules_version='B')
        with self.assertRaisesRegex(DayChanged, 'inputs_changed'):
            self.verify()

    def test_change_after_staging_is_rolled_back(self):
        self.observe()
        save = publication._save
        def late(conn, body):
            save(conn, body)
            self.data['main'] = replace(self.data['main'], rules_version='B')
        with patch.object(publication, '_save', side_effect=late):
            with self.assertRaisesRegex(DayChanged, 'inputs_changed'):
                self.verify()
        self.assertFalse(status(self.runtime, DAY, 'main').get('confirmed_at'))
        self.assertIsNone(committed_result(self.runtime, DAY, 'main')['confirmation'])

    def test_retain_lost_and_closed_values_only_and_block_alternate_writers(self):
        from packages.application.day_publication_protection import preserve_ready, preserve_history, check_history
        from packages.application.ready_publication import ExpectedReady, ReadyPublicationConflict, replace_ready, delete_ready
        from packages.contracts.sheet_vitrina_v1 import SheetVitrinaV1Envelope, SheetVitrinaWriteTarget
        expected = ExpectedReady(self.bundle, DAY, self.raw)
        original = json.loads(self.raw)
        today = '2026-12-14'
        rows = [[r[0], r[1], 888, 777] for r in original['sheets'][0]['rows']]
        sheet = SheetVitrinaWriteTarget('DATA_VITRINA','','','','',False,['name','id',DAY,today],rows,len(rows),4)
        plan = SheetVitrinaV1Envelope('v','snap',DAY,[DAY,today],[],{},[sheet],{})
        self.observe()
        data = self.data['main']
        self.data['main'] = replace(data, cells={rid:v for rid,v in data.cells.items() if rid != A})
        self.observe(n=2)
        for closed in (False, True):
            if closed:
                self.data['main'] = data
                self.observe(n=3)
                self.verify(n=3)
            with readonly(self.runtime.db_path) as conn:
                updated = preserve_ready(conn, expected, plan)
            copied = {row[1]: row[2:] for row in updated.sheets[0].rows}
            self.assertEqual(copied[A], [1400,777])
            self.assertEqual(copied[B], [1005 if closed else 888,777])
            self.assertEqual(copied[FIN], [888,777])
            with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
                conn.execute('BEGIN IMMEDIATE')
                with self.assertRaisesRegex(ReadyPublicationConflict, 'day_closed'):
                    replace_ready(conn, expected=expected, plan_json=json.dumps(asdict(plan)))
                with self.assertRaisesRegex(ReadyPublicationConflict, 'day_closed'):
                    delete_ready(conn, expected=expected)
            changed = unit(catalog_for(sample()), DAY)
            preserved = preserve_history(self.runtime, changed)
            self.assertEqual(preserved['cells'][A], sample()[A].fields)
            self.assertEqual(preserved['cells'][FIN], changed['cells'][FIN])
        check_history(self.runtime, self.history, self.history.edition(), None, time.monotonic()+10)
        changed = sample()
        switch_values(changed)
        self.publish(changed, 'bad-pending')
        with self.assertRaises(HistoryDelegationError):
            check_history(self.runtime, self.history, self.history.edition(), None, time.monotonic()+10)


    def test_terminal_stale_operation_is_not_a_lifetime_blocker(self):
        from packages.application.day_publication import unresolved
        ready = {k:v for k,v in self.versions.items() if not k.startswith('history')}
        before = self.service.intent(self.observe(), 'ready', operation_id='publish-A')
        self.service.intent(before, 'history', operation_id='op1', ready=ready)
        proof = self.versions.copy()
        self.data['main'] = replace(self.data['main'], rules_version='changed')
        self.restart()
        port = SimpleNamespace(history_root=self.history.root, limit=2, deliver=self.fail,
            readback=lambda op: dict(operation=op, terminal=True, outcome='applied', versions=proof))
        retry = self.entry(port)
        proof['publication_operation_id'] = 'wrong'
        self.assertEqual(retry(), 'delivery_outcome_unknown')
        self.assertTrue(unresolved(self.runtime, DAY))
        proof.update(ready)
        self.assertEqual(retry(), 'delivery_needs_recheck')
        self.assertFalse(unresolved(self.runtime, DAY))
        self.assertNotIn('confirmed_at', status(self.runtime, DAY, 'main'))
        self.restart()
        self.assertEqual(self.observe(n=2)['accepted']['rules_version'], 'changed')

    def test_missing_handoff_evidence_cannot_authorize_history(self):
        self.service.intent(self.observe(), 'ready', operation_id='publish-A')
        ready = {k:v for k,v in self.versions.items() if not k.startswith('history')}
        response = dict(terminal=True, outcome='applied', versions=dict(ready, publication_operation_id='wrong'))
        sent = []
        retry = self.entry(SimpleNamespace(history_root=self.history.root, limit=2,
            readback=lambda op: dict(operation=op, **response), deliver=lambda op, _: sent.append(op)))
        self.assertEqual(retry(), 'delivery_outcome_unknown')
        response['versions'] = ready
        self.assertEqual(retry(), 'delivery_needs_recheck')
        self.assertEqual(retry(), 'delivery_needs_recheck')
        self.assertEqual(sent, [])
        self.assertNotIn('absent', status(self.runtime, DAY, 'main'))
        self.service.intent(self.observe(n=2), 'ready', operation_id='publish-A')
        self.publish(sample(), 'changed-after-ready')
        response['history_not_started'] = True
        self.assertEqual(retry(), 'delivery_needs_recheck')
        self.assertEqual(sent, [])

    def test_fulfillment_entire_slice_retained_after_recalculation(self):
        from apps import fulfillment_capital_smoke as ff
        from packages.application.day_publication_protection import preserve_history
        case = ff.Readback()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.update()
        first = ff.DAYS[0]
        old = case.units[first]
        changed = deepcopy(old)
        changed['cells'][case.key][:2] = [9999, '9999']
        changed['cells'][TOTAL] = sample()[TOTAL].fields
        changed['members'].append(TOTAL)
        basis = {k:v for k,v in changed['fulfillment'].items() if k != 'values_digest'}
        changed['fulfillment'] = ff.ff.seal(dict(basis, presentation_digest='second'),
                                              ff.values(changed['cells']))
        ff.verify(changed)
        with patch('packages.application.day_publication_protection._protected', return_value={case.key:{}}):
            kept = preserve_history(self.runtime, changed, store=case.store, old=case.store.edition(),
                                    business_day=ff.DAYS[-1], deadline=time.monotonic()+20)
        ff.verify(kept)
        self.assertEqual(kept['fulfillment']['state'], 'retained')
        self.assertEqual(kept['fulfillment']['retained_object'], case.store.edition()['days'][first])
        self.assertEqual(kept['cells'][case.key], old['cells'][case.key])
        self.assertEqual(kept['cells'][TOTAL][0], 2405)

    def test_independent_source_and_current_capture(self):
        from packages.application.sheet_vitrina_v1_cycle_sources import DayProtectedLivePlan
        from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
        from contextlib import nullcontext
        data = self.data['main']
        self.data['main'] = replace(data, sources={})
        self.observe()
        self.now += timedelta(hours=1)
        called = []
        def collect(task):
            called.append(task)
            self.data['main'] = data
        port = SimpleNamespace(history_root=self.history.root, collect=collect)
        today = self.now.date().isoformat()
        for nm in (101, 102):
            self.runtime.save_nomenclature_item(dict(item_id=f'fixture-{nm}', nm_id=nm,
                our_sku=f'fixture-{nm}', is_active=True, created_at=STAMP, updated_at=STAMP))
        block = DayProtectedLivePlan(runtime=self.runtime, now_factory=lambda: self.now)
        self.runtime.save_temporal_source_closure_state(source_key='prices_snapshot', target_date=today,
            slot_kind=live.TEMPORAL_SLOT_TODAY_CURRENT, state=live.CLOSURE_STATE_PENDING, attempt_count=1,
            next_retry_at=None, last_reason='missing', last_attempt_at=STAMP, last_success_at=None, accepted_at=None)
        entry = SimpleNamespace(runtime=self.runtime, _sheet_cycle_lock=nullcontext(),
            now_factory=lambda: self.now, day_publication_inputs=self.service.read_inputs,
            day_publication_recovery=port, sheet_plan_block=block,
            build_sheet_server_context=dict, build_sheet_manual_context=dict)
        with patch.object(block, '_load_live_sources') as loader:
            result = RegistryUploadHttpEntrypoint.run_sheet_temporal_closure_retry_cycle(entry, target_dates=[DAY])
        self.assertEqual([i['source_key'] for i in called], [SOURCE])
        self.assertEqual(called[0]['missing'], ['101','102'])
        self.assertEqual(result['scheduled_dates'], [])
        self.assertEqual(result['day_publication']['main'], 'ready_not_started')
        self.assertEqual(result['day_publication']['today_current'], ['prices_snapshot'])
        self.assertEqual(loader.call_args.kwargs['source_keys'], {'prices_snapshot'})
        self.assertEqual([s.column_date for s in loader.call_args.args[1]], [today])


    def test_complete_operand_waits_for_other_source_without_replay(self):
        from packages.application.day_publication_protection import preserve_source
        data = self.data['main']
        self.data['main'] = replace(data, required={TOTAL: (SOURCE, 'missing_operand')},
            coverage={**data.coverage, 'missing_operand': ('page:1',)}, cells={})
        self.assertFalse(self.observe()['accepted']['cells'])
        self.restart()
        with readonly(self.runtime.db_path) as conn:
            self.assertTrue(preserve_source(conn, DAY, SOURCE))
            self.assertFalse(preserve_source(conn, DAY, 'missing_operand'))
        self.assertEqual([task['source_key'] for task in self.service.due(DAY, 'main')], ['missing_operand'])

    def test_qualified_blank_cannot_erase_prior_amount_or_trigger_source_replay(self):
        from packages.application.sheet_vitrina_v1_cycle_sources import DayProtectedLivePlan
        data = self.data['main']
        original = self.observe()
        block = DayProtectedLivePlan(runtime=self.runtime, now_factory=lambda: self.now)
        kwargs = dict(source_key=SOURCE, temporal_slot=live.TEMPORAL_SLOT_YESTERDAY_CLOSED,
            temporal_policy=live.SOURCE_TEMPORAL_POLICIES[SOURCE], column_date=DAY,
            requested_nm_ids=[101,102], accepted_role=live.TEMPORAL_ROLE_ACCEPTED_CLOSED, loader=self.fail)
        state, payload = block._capture_temporal_source_with_acceptance(**kwargs)
        self.assertIsNone(payload)
        self.assertIn('day_closed_snapshot_unavailable', state.note)
        self.data['main'] = replace(data, cells={**data.cells, A: number(None, 'orderCount', 'sku', 101)},
                                    allowed_blanks={A:'allowed'})
        lost = self.observe(n=2)
        self.assertEqual(lost['retained'][A], original['retained'][A])
        self.assertEqual(lost['reason'], 'accepted_value_missing')
        self.assertNotIn('confirmed_at', self.verify(n=2))


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = HistoryStore(self.root / 'history')
        self.catalog = fixture()
        self.days = ['2026-12-12', DAY, '2026-12-14']
        self.units = {day: unit(self.catalog, day) for day in self.days}
        self.vector = dict(coverage='complete_live_native_v1', epoch='v1',
                           dates={d: digest(self.units[d]) for d in self.days})
        self.calls = []
        self.update()
        self.calls.clear()

    def change(self):
        self.units[DAY]['cells']['SKU:7|stock'][0] += 1
        self.vector['dates'][DAY] = digest(self.units[DAY])

    def update(self, backfill=()):
        def build(day):
            self.calls.append(day)
            return deepcopy(self.units[day])
        return self.store.update(vector=self.vector, catalog=self.catalog, compile_day=build,
            revalidate=lambda: self.vector, business_date=self.days[-1], backfill_dates=backfill)

    def crash(self, after):
        self.change()
        old_id = self.store._current()['current']
        def fail(path, data):
            if path.name == 'CURRENT.json':
                if after:
                    _atomic(path, data)
                raise TimeoutError('lost')
            _atomic(path, data)
        with patch('packages.application.web_vitrina_history_store._atomic', side_effect=fail):
            with self.assertRaises(TimeoutError):
                self.update()
        self.store = HistoryStore(self.store.root)
        self.assertEqual(old_id != self.store._current()['current'], after)
        self.assertTrue((self.store.root / 'PENDING.json').is_file())
        return old_id

    def baseline(self):
        anchor = dict(base=self.store._current()['current'], vector=self.vector, scope_dates=self.days,
                      window_to=self.days[-1], backfill_dates=[])
        merged = digest(self.store._merged_catalog(self.store.edition()['catalog'], self.catalog, {}))
        target = dict(target=digest([self.vector, merged, self.days]),
                      merged_catalog=merged, fresh_catalog=digest(self.catalog))
        return verified_derived_state(self.store, anchor, target, time.monotonic()+15, first_baseline=True)

    def test_crash_before_pointer_reuses_prepared_days(self):
        old_id = self.crash(False)
        settle_published_checkpoint(self.store, old_id, time.monotonic()+10)
        self.assertFalse(self.baseline()['terminal'])
        self.assertEqual(self.update()['recomputes'], 0)
        self.assertEqual(self.calls, [DAY])
        self.assertTrue(self.baseline()['terminal'])

    def test_crash_after_pointer_then_new_inputs_and_copy_restore(self):
        old_id = self.crash(True)
        saved = self.store.edition()['days'].copy()
        current = self.store._current()['current']
        backup = self.root / 'backup'
        shutil.copytree(self.store.root, backup)
        self.change()
        # Reproduce the first baseline failure on the previous algorithm.
        with self.assertRaisesRegex(HistoryDelegationError, 'history_stale_pending_metadata_invalid'):
            self.baseline()
        for directory in (self.root / 'history', backup):
            self.store = HistoryStore(directory)
            self.assertEqual(self.store._current()['previous'], old_id)
            settle_published_checkpoint(self.store, current, time.monotonic()+10)
            self.assertFalse((directory / 'PENDING.json').exists())
            self.assertEqual(self.store._current()['current'], current)
            self.assertFalse(self.baseline()['terminal'])
            for _ in range(2):
                self.calls.clear()
                self.assertEqual(self.update()['recomputes'], 1)
                self.assertEqual(self.calls, [DAY])
                self.assertTrue(self.baseline()['terminal'])
                self.assertEqual(self.store.edition()['days'][self.days[0]], saved[self.days[0]])
                self.change()

    def test_unknown_checkpoint_is_not_removed(self):
        self.crash(True)
        path = self.store.root / 'PENDING.json'
        meta = json.loads(path.read_bytes())
        _atomic(path, {**meta, 'target': '0'*64})
        before = path.read_bytes()
        with self.assertRaises(HistoryDelegationError):
            settle_published_checkpoint(self.store, self.store._current()['current'], time.monotonic()+10)
        self.assertEqual(path.read_bytes(), before)

    def test_recover_subset_with_equal_archived_tokens(self):
        archive = [(NOW.date()-timedelta(days=d)).isoformat() for d in range(20,13,-1)]
        for day in archive:
            self.units[day] = unit(self.catalog, day)
            self.vector['dates'][day] = digest(self.units[day])
        self.update(archive)
        self.units[archive[0]]['cells']['SKU:7|stock'][0] += 1
        self.vector['dates'][archive[0]] = digest(self.units[archive[0]])
        def fail(path, data):
            _atomic(path, data)
            if path.name == 'CURRENT.json':
                raise TimeoutError('after current')
        with patch('packages.application.web_vitrina_history_store._atomic', side_effect=fail):
            with self.assertRaises(TimeoutError):
                self.update(archive[:1])
        settle_published_checkpoint(self.store, self.store._current()['current'], time.monotonic()+10)
        self.assertFalse((self.store.root / 'PENDING.json').exists())
        self.change()
        self.assertEqual(self.update()['recomputes'], 1)


class QueueTests(unittest.TestCase):
    def test_two_exhausted_old_dates_release_slots_without_source_replay(self):
        case = old.BacklogTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.pending('2026-04-16', last_attempt_at=old.STAMP)
        original = case.block._load_live_sources
        def exhausted(*args, **kwargs):
            for slot in args[1]:
                if slot.column_date not in old.DAYS:
                    return original(*args, **kwargs)
                case.pending(slot.column_date, state=live.CLOSURE_STATE_EXHAUSTED, attempt_count=5,
                             last_attempt_at=old.STAMP)
        with patch.object(case.block, '_load_live_sources', side_effect=exhausted):
            value = case.backlog.collect(old.CYCLE, include_retained=False)
        self.assertEqual(list(value['dates']), ['2026-04-16'])
        case.backlog = old.ClosedBacklog(case.sources)
        value = case.backlog.collect('2'*32, include_retained=False)
        self.assertEqual(list(value['dates']), ['2026-04-16'])
        self.assertEqual(case.counters['seller_funnel_block'].request_dates, ['2026-04-16'])
        case.backlog.collect('3'*32, include_retained=False)
        files = list(case.runtime.runtime_dir.glob('closed-exhausted-*.json'))
        self.assertEqual(len(files), 2)
        for path in files:
            attempt = json.loads(path.read_bytes())['exhausted']['seller_funnel_snapshot']
            self.assertEqual((attempt['attempt_count'], attempt['last_reason']), (5, 'owned_fixture'))
        self.assertTrue(case.sources.collected_source_summary(case.main())['full_scope'])


def dated_impressions(case):
    # Same 33 cards as the April fixture, with explicit dated assortment and
    # an independent, timestamped seller observation (119 views per SKU).
    with closing(sqlite3.connect(case.runtime.db_path)) as conn, conn:
        conn.execute("UPDATE sheet_vitrina_v1_nomenclature_items SET product_type='clean',catalog_settings_json=?",
            (json.dumps(dict(assortment_history=[dict(effective_date='2026-04-19', in_assortment=True)])),))
    counter = case.counters['seller_funnel_block']
    execute = counter.execute

    def measured(request):
        response = execute(request)
        response.result.source_fetched_at = old.STAMP
        response.result.count = len(response.result.items)
        return response

    counter.execute = measured


class DeliveryEntry(wiring.FixedDomainEntry):
    def __init__(self, case):
        super().__init__(case)
        if not getattr(case, 'dated_impressions', False):
            dated_impressions(case)
            case.dated_impressions = True

    def _cycle_publish_ready(self, plan):
        if getattr(self, 'later', False):
            sheet = next(sheet for sheet in plan.sheets if sheet.sheet_name == 'DATA_VITRINA')
            row = next(row for row in sheet.rows if row[1] == 'TOTAL|total_view_count')
            row[sheet.header.index(plan.as_of_date)] = 99999
            row[sheet.header.index('2026-04-20')] = 12345
        ready, proof = super()._cycle_publish_ready(plan)
        with readonly(self.runtime.db_path) as conn:
            row = conn.execute('SELECT bundle_version,operation_id,attempt_id FROM sheet_vitrina_v1_ready_publications '
                               "WHERE as_of_date=? AND state='complete' AND kind='ready' ORDER BY rowid DESC LIMIT 1",
                               (plan.as_of_date,)).fetchone()
        return ready, wiring.StageProof(dict(proof.versions, snapshot_id=plan.snapshot_id,
            as_of_date=plan.as_of_date, bundle_version=row[0], publication_operation_id=row[1],
            publication_attempt_id=row[2], refreshed_at=old.STAMP))

    def _cycle_history(self, *args, **kwargs):
        proof = super()._cycle_history(*args, **kwargs)
        store = self.history_store
        day = '2026-04-19'
        edition = store.edition()
        with readonly(self.runtime.db_path) as conn:
            fence = reads._native_fence(conn, self.runtime)
            catalog = publication.canonical(reads.catalog_revisions(conn))
        binding = reads.native_binding(day, store.day_proofs(edition)[day], edition['days'][day],
            fence, source_stamp(self.runtime.runtime_dir, self.runtime.db_path), self.runtime.db_path)
        return wiring.StageProof(dict(proof.versions, history_edition_id=digest(edition), history_day_binding=binding,
                                      history_day_catalog_revisions=catalog))

    def day_publication_inputs(self, conn, day, part):
        scopes = build_scopes(read_catalog_snapshot(conn), legacy_config=(), registry_config=(), dates=[day])
        # The base catalogue predates 0307. Supply the saved dated contract
        # for this synthetic roster, independently of any delivered rows.
        roster = tuple(sorted(self.case.nm_ids))
        dated = dated_fixture(day, roster)
        scopes = replace(scopes, working_by_date={day: roster}, settings_by_date={
            day: {nm: dict(product_type='Clean', in_assortment=True) for nm in roster}})
        if part == 'finance':
            return DayInputs(day, part, scopes, 'finance-fixture', {FIN: ('fin_report_daily',)},
                             {'fin_report_daily': ('page',)}, {}, {}, {}, day_scopes=dated)
        key = 'seller_funnel_snapshot'
        row = conn.execute('SELECT captured_at,payload_json FROM temporal_source_slot_snapshots '
            'WHERE source_key=? AND snapshot_date=? AND snapshot_role=?',
            (key, day, live.TEMPORAL_ROLE_ACCEPTED_CLOSED)).fetchone()
        ids = tuple(map(str, self.case.nm_ids))
        # Independent result of the fixture source (119 views per SKU).
        rid = 'TOTAL|total_view_count'
        views = number(float(119 * len(ids)), 'total_view_count')
        views.fields[11:13] = ['complete', 0]
        return DayInputs(day, part, scopes, 'main-fixture', {rid: (key,)}, {key: ids},
            {key: Source(day, ready_digest(wiring.canonical(list(row))), row[0], ids, ids, True, True)},
            {rid: views}, {}, day_scopes=dated)


class CycleTests(unittest.TestCase):
    def test_real_visible_and_history_with_nine_stages(self):
        test = wiring.WiringTests()
        self.addCleanup(test.doCleanups)
        test.setUp()
        entry = DeliveryEntry(test.case)
        result = test.execute(entry)
        day = '2026-04-19'
        self.assertEqual(tuple(i['stage'] for i in result['stages']), wiring.STAGES)
        self.assertEqual(entry.events.count('rolling14'), 1)
        self.assertTrue(result['day_publication']['main'].get('confirmed_at'), result['day_publication'])
        self.assertEqual(result['day_publication']['finance']['reason'], 'sources_incomplete')
        saved = status(entry.runtime, day, 'main')
        self.assertEqual(saved['delivery']['ready']['content'], saved['delivery']['history']['content'])
        self.assertEqual(saved['delivery']['history']['pin']['pointer']['current'], entry.history_store._current()['current'])
        print(json.dumps(dict(stages=len(result['stages']), calls=sum(len(c.request_dates)
            for c in test.case.counters.values()), sku=len(test.case.nm_ids),
            views=saved['accepted']['cells']['TOTAL|total_view_count']['fields'][0],
            warnings=sum(len(s['warnings']) for s in result['stages']), published=entry.events)))
        later = DeliveryEntry(test.case)
        later.later = True
        later.now_factory = lambda: old.NOW + timedelta(hours=3)
        test.store.timestamp_factory = lambda: later.now_factory().isoformat()
        following = test.execute(later, suffix='next')
        self.assertEqual(tuple(i['stage'] for i in following['stages']), wiring.STAGES)
        self.assertEqual(saved, status(entry.runtime, day, 'main'))
        plan = later.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=day)
        sheet = next(s for s in plan.sheets if s.sheet_name == 'DATA_VITRINA')
        row = next(r for r in sheet.rows if r[1] == 'TOTAL|total_view_count')
        self.assertEqual(row[sheet.header.index(day)], 3927)
        self.assertEqual(row[sheet.header.index('2026-04-20')], 12345)
        self.assertNotEqual(saved['delivery']['history']['pin']['pointer']['current'],
                            later.history_store._current()['current'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
