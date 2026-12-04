"""Offline dated scope, truthful completeness and existing-DB trigger checks."""
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import json
import os
import sys
import unittest
from types import SimpleNamespace
from dataclasses import MISSING, fields
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.application.cycle_catalog_scopes import build_scopes, obligation
from packages.application import ready_publication as ready
from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item
from packages.business_time import current_business_date_iso


class Snapshot:
    version = 'sha256:test'
    items = ({'nm_id': 497415593}, {'nm_id': 202}, {'nm_id': 303})
    groups = ()
    def select(self, purpose, business_date=None):
        if purpose == 'visible':
            return self.items[:1]
        if purpose == 'working':
            return tuple(row for row in self.items if self.settings_on(row, business_date)['in_assortment'])
        return self.items
    def settings_on(self, row, day):
        return {'in_assortment': (day < '2026-12-03' if row['nm_id'] == 202 else None if row['nm_id'] == 303 else True),
                'completeness_rule': 'stock_or_order'}


class ScopeTests(unittest.TestCase):
    def test_dates_and_visibility_do_not_change_closure_or_buyout(self):
        legacy = [ConfigV2Item(497415593, True, 'A', 'clean', 1), ConfigV2Item(202, True, 'B', 'clean', 2)]
        scopes = build_scopes(Snapshot(), legacy_config=legacy, registry_config=legacy[:1], dates=['2026-12-02', '2026-12-03'])
        self.assertEqual(scopes.version, 'sha256:test')
        self.assertEqual(scopes.visible, (497415593,))
        self.assertEqual(scopes.facts, (202, 303, 497415593))
        self.assertEqual(scopes.working_by_date['2026-12-02'], (202, 497415593))
        self.assertEqual(scopes.working_by_date['2026-12-03'], (497415593,))
        self.assertEqual(scopes.closure, (202, 497415593))
        self.assertEqual(scopes.buyout_confirmation, (497415593,))
        self.assertEqual(scopes.unresolved_by_date['2026-12-03'], (303,))
        self.assertEqual(scopes.public()['approved_closure_families'], [])

    def test_positive_order_is_sufficient_with_zero_stock_and_unknown_source(self):
        settings = {'in_assortment': True, 'completeness_rule': 'stock_or_order'}
        obs = {key: {'known': True, 'row_present': True, 'value': 0, 'day_coverage': 'complete'} for key in ('orders', 'wb_stock', 'fbs_stock')}
        self.assertEqual(obligation(settings, obs)['state'], 'not_required')
        obs['fbs_stock']['known'] = False
        self.assertEqual(obligation(settings, obs)['state'], 'requires_reconciliation')
        obs['orders']['value'] = 1
        self.assertEqual(obligation(settings, obs)['reason'], 'positive_orders')
        obs['orders']['value'] = 0
        obs['orders']['row_present'] = False
        self.assertEqual(obligation(settings, obs)['state'], 'requires_reconciliation')
        self.assertEqual(obligation({'in_assortment': None}, obs)['state'], 'requires_reconciliation')

    def test_unified_funnel_keeps_money_and_hidden_operands(self):
        from packages.application.sheet_vitrina_v1_live_plan import _MetricEvaluator, SlotLookups, TemporalLiveSources
        from packages.contracts.registry_upload_bundle_v1 import MetricV2Item
        all_config = [ConfigV2Item(101, True, 'A', 'clean', 1), ConfigV2Item(202, True, 'B', 'clean', 2)]
        metrics = {key: MetricV2Item(key, True, scope, key, 'metric', ref, True, 'integer', index, 'Воронка')
                   for index, (key, scope, ref) in enumerate([
                       ('openCount', 'SKU', 'openCount'), ('orderSum', 'SKU', 'orderSum'),
                       ('total_openCount', 'TOTAL', 'openCount'), ('total_orderSum', 'TOTAL', 'orderSum')])}
        lookup = SlotLookups(**{f.name: {} for f in fields(SlotLookups) if f.default is MISSING and f.default_factory is MISSING})
        lookup.history_lookup = {101: {'openCount': 3, 'orderSum': 100}, 202: {'openCount': 7, 'orderSum': 200}}
        lookup.column_date = '2026-12-03'
        sources = TemporalLiveSources([], [], {'before': lookup, 'after': lookup, 'unknown': lookup}, {})
        evaluator = _MetricEvaluator(enabled_config=all_config, metrics_by_key=metrics, formulas_by_id={}, live_sources=sources,
            working_config_by_slot={'before': all_config, 'after': all_config[:1], 'unknown': None})
        self.assertEqual(evaluator.resolve_total('total_openCount', 'before'), 10)
        self.assertEqual(evaluator.resolve_total('total_openCount', 'after'), 3)
        self.assertIsNone(evaluator.resolve_total('total_openCount', 'unknown'))
        for day in ('before', 'after', 'unknown'):
            self.assertEqual(evaluator.resolve_total('total_orderSum', day), 300)
            self.assertEqual(evaluator.resolve_sku('orderSum', 202, day), 200)

    def test_full_loader_has_separate_legacy_acceptance(self):
        from apps.sheet_vitrina_v1_stock_catalog_scope_smoke import seed, NOW, DAY
        from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
        from packages.application.sheet_vitrina_v1_live_plan import SheetVitrinaV1LivePlanBlock, TEMPORAL_SLOT_TODAY_CURRENT, EXECUTION_MODE_MANUAL_OPERATOR
        from packages.contracts.sheet_vitrina_v1 import SheetVitrinaV1TemporalSlot
        from packages.contracts.prices_snapshot_block import PricesSnapshotItem, PricesSnapshotSuccess
        with TemporaryDirectory() as directory:
            runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(directory))
            seed(runtime, [(101, 1, 0), (202, 0, 0)])
            requests = []
            def execute(request):
                requests.append(request)
                return SimpleNamespace(result=PricesSnapshotSuccess('success', request.snapshot_date, 2,
                    [PricesSnapshotItem(nm, 100, 90) for nm in request.nm_ids]))
            block = SheetVitrinaV1LivePlanBlock(runtime, prices_snapshot_block=SimpleNamespace(execute=execute), now_factory=lambda: NOW)
            full = [ConfigV2Item(nm, True, str(nm), 'clean', i) for i, nm in enumerate((101, 202))]
            loaded = block._load_live_sources(full,
                [SheetVitrinaV1TemporalSlot(TEMPORAL_SLOT_TODAY_CURRENT, 'Current', '2026-09-07')], None,
                source_keys={'prices_snapshot'}, execution_mode=EXECUTION_MODE_MANUAL_OPERATOR,
                closure_config=full[:1])
            self.assertEqual(requests[0].nm_ids, [101, 202])
            self.assertEqual(loaded.statuses[0].requested_count, 1)
            self.assertEqual(set(loaded.slot_lookups[TEMPORAL_SLOT_TODAY_CURRENT].prices_lookup), {101, 202})

    def test_real_collection_derive_repeat_and_catalog_drift(self):
        from apps.sheet_vitrina_v1_closed_backlog_smoke import BacklogTests
        from packages.application.ready_publication import ReadyPublicationConflict
        fixture = BacklogTests(methodName='test_actual_end_to_end_and_main_current_last')
        fixture.setUp()
        try:
            with sqlite3.connect(fixture.runtime.db_path) as conn:
                settings = {'visible_in_table': True, 'assortment_history': [
                    {'effective_date': '2026-04-01', 'in_assortment': True, 'completeness_rule': 'stock_or_order'}]}
                conn.execute('UPDATE sheet_vitrina_v1_nomenclature_items SET catalog_settings_json=?', (json.dumps(settings),))
                settings['visible_in_table'] = False
                settings['assortment_history'].append({'effective_date': '2026-04-20', 'in_assortment': False})
                conn.execute('UPDATE sheet_vitrina_v1_nomenclature_items SET catalog_settings_json=? WHERE nm_id=?', (json.dumps(settings), fixture.nm_ids[0]))
                for index, rule in ((1, 'always'), (2, 'never')):
                    assigned = {'visible_in_table': True, 'assortment_history': [
                        {'effective_date': '2026-04-01', 'in_assortment': True, 'completeness_rule': rule}]}
                    conn.execute('UPDATE sheet_vitrina_v1_nomenclature_items SET catalog_settings_json=? WHERE nm_id=?',
                                 (json.dumps(assigned), fixture.nm_ids[index]))
                ready.ensure_material_revisions(conn)
            plans = []
            for mode in ('shadow', 'unified', 'unified'):
                with patch.dict(os.environ, {'WBC_SKU_CATALOG_CYCLE_MODE': mode}):
                    handle = fixture.sources.collect_sources(as_of_date='2026-04-19', execution_mode='auto_daily')
                    plans.append(fixture.sources.derive_collected(handle))
            def rows(plan):
                return {row[1]: row[2:] for sheet in plan.sheets if sheet.sheet_name == 'DATA_VITRINA' for row in sheet.rows}
            baseline, unified, repeated = map(rows, plans)
            self.assertEqual(unified, repeated)
            shadow = plans[1].metadata['refresh_diagnostics']['sku_catalog_completeness_shadow']['by_date']['2026-04-20']
            self.assertEqual(shadow[str(fixture.nm_ids[1])]['reason'], 'manual_always')
            self.assertEqual(shadow[str(fixture.nm_ids[2])]['reason'], 'manual_never')
            self.assertEqual(baseline['TOTAL|total_orderSum'], unified['TOTAL|total_orderSum'])
            self.assertEqual(baseline['TOTAL|total_orderCount'], unified['TOTAL|total_orderCount'])
            self.assertIn('SKU:' + str(fixture.nm_ids[0]) + '|orderSum', unified)
            self.assertEqual(plans[1].metadata['sku_catalog_scopes']['legacy_closure_nm_ids'], sorted(fixture.nm_ids))
            self.assertNotIn(fixture.nm_ids[0], plans[1].metadata['sku_catalog_scopes']['visible_nm_ids'])
            with patch.dict(os.environ, {'WBC_SKU_CATALOG_CYCLE_MODE': 'unified'}):
                from packages.application.sheet_vitrina_v1_web_vitrina import SheetVitrinaV1WebVitrinaBlock
                from packages.application.web_vitrina_window_read_context import window_read_context
                current = fixture.runtime.load_current_state()
                plan = plans[-1]
                expected = fixture.runtime.prepare_sheet_vitrina_ready_publication(bundle_version=current.bundle_version, as_of_date=plan.as_of_date)
                fixture.runtime.save_sheet_vitrina_ready_snapshot(current_state=current, refreshed_at='2026-04-20T08:00:00Z',
                    plan=plan, expected=expected, build_inputs=plan.metadata['publication_inputs'])
                web = SheetVitrinaV1WebVitrinaBlock(runtime=fixture.runtime, now_factory=fixture.block.now_factory)
                with window_read_context(fixture.runtime.db_path, runtime_dir=fixture.runtime.runtime_dir):
                    shown = web.build(page_route='/sheet-vitrina-v1/vitrina', read_route='/v1/sheet-vitrina-v1/web-vitrina', as_of_date='2026-04-19')
                self.assertFalse(any(row.nm_id == fixture.nm_ids[0] for row in shown.rows))
                handle = fixture.sources.collect_sources(as_of_date='2026-04-19', execution_mode='auto_daily')
                with sqlite3.connect(fixture.runtime.db_path) as conn:
                    conn.execute("UPDATE sheet_vitrina_v1_nomenclature_items SET catalog_settings_json='{}' WHERE nm_id=?", (fixture.nm_ids[0],))
                with self.assertRaisesRegex(ReadyPublicationConflict, 'catalog_version_changed'):
                    fixture.sources.derive_collected(handle)
                retained = fixture.runtime.load_sheet_vitrina_ready_snapshot(as_of_date='2026-04-19')
                self.assertEqual(retained.metadata['sku_catalog_scopes'], plans[-1].metadata['sku_catalog_scopes'])
        finally:
            fixture.doCleanups()

    def test_all_dated_stock_observations_preserve_positive_and_exclude_transit(self):
        from packages.application.wb_fbs_warehouse_registry import dated_stock_observations, _fingerprint, COMPLETE_CATALOG_OMISSION_ZERO_POLICY
        from packages.application.official_wb_physical_read import read_official_wb_day_observations
        from packages.application.warehouse_functional import _hash, _stable_id
        conn = sqlite3.connect(':memory:')
        conn.execute('CREATE TABLE sheet_vitrina_v1_wb_fbs_stock_snapshot_runs(run_id,registry_run_id,seller_warehouse_id,status,complete,snapshot_at,requested_chrt_count,identity_scope_json,source_digest,policy_version)')
        conn.execute('CREATE TABLE sheet_vitrina_v1_wb_fbs_stock_snapshot_rows(run_id,seller_warehouse_id,chrt_id,nm_id,amount,provenance,evidence_digest)')
        conn.execute('CREATE TABLE sheet_vitrina_v1_wb_fbs_warehouse_registry_runs(run_id,status,complete,policy_version,catalog_digest,source_digest,generation_digest)')
        scope = {'complete': True, 'scope_digest': 'test_catalog'}

        for run_id, stamp, amount in [('before','2026-12-02T18:59:59Z',99), ('positive','2026-12-02T19:00:00Z',7), ('last','2026-12-03T10:00:00Z',0)]:
            conn.execute("INSERT INTO sheet_vitrina_v1_wb_fbs_warehouse_registry_runs VALUES(?,'success',1,?,'test_catalog','test_generation','test_generation')",
                         ('generation-'+run_id, COMPLETE_CATALOG_OMISSION_ZERO_POLICY))
            row = {'seller_warehouse_id': 1, 'chrt_id': 11, 'nm_id': 101, 'amount': amount, 'provenance': 'explicit_wb_row'}
            row['evidence_digest'] = _fingerprint(row)
            digest = _fingerprint({'requested': [11], 'returned': [row], 'identity_scope': scope})
            conn.execute("INSERT INTO sheet_vitrina_v1_wb_fbs_stock_snapshot_runs VALUES(?,?,1,'success',1,?,1,?,?,?)",
                         (run_id, 'generation-'+run_id, stamp, json.dumps(scope), digest, COMPLETE_CATALOG_OMISSION_ZERO_POLICY))
            conn.execute('INSERT INTO sheet_vitrina_v1_wb_fbs_stock_snapshot_rows VALUES(?,?,?,?,?,?,?)', (run_id, *row.values()))
        values = dated_stock_observations(conn, business_date='2026-12-03', nm_ids=[101, 202])
        self.assertEqual([row['value'] for row in values[101]], [7, 0])
        self.assertEqual(values[202], [])
        conn.execute("UPDATE sheet_vitrina_v1_wb_fbs_warehouse_registry_runs SET status='partial' WHERE run_id='generation-last'")
        self.assertEqual([row['value'] for row in dated_stock_observations(conn, business_date='2026-12-03', nm_ids=[101])[101]], [7])
        conn.execute("UPDATE sheet_vitrina_v1_wb_fbs_warehouse_registry_runs SET status='success' WHERE run_id='generation-last'")
        conn.execute("UPDATE sheet_vitrina_v1_wb_fbs_stock_snapshot_rows SET amount=999 WHERE run_id='positive'")
        self.assertEqual([row['value'] for row in dated_stock_observations(conn, business_date='2026-12-03', nm_ids=[101])[101]], [0])
        conn.execute('CREATE TABLE sheet_vitrina_v1_warehouse_wb_snapshots(snapshot_id,version_id,snapshot_date,fetched_at,pagination_complete,requested_nm_ids_json,items_json,raw_rows_json,page_offsets_json,page_count,raw_row_count,raw_rows_digest)')
        conn.execute('CREATE TABLE sheet_vitrina_v1_warehouse_functional_versions(version_id,status,business_effective_date,source_watermarks_json)')
        now = datetime(2026, 12, 4, tzinfo=timezone.utc)
        for stamp, quantity, transit in [('2026-12-03T01:00:00Z', 2, 3), ('2026-12-03T03:00:00Z', 0, 3)]:
            raw = [{'nmId': 101, 'chrtId': 11, 'warehouseId': 1, 'quantity': quantity, 'inWayToClient': transit, 'inWayFromClient': 0}]
            items = [{'nm_id': 101, 'quantity': quantity, 'in_way_to_client': transit, 'in_way_from_client': 0, 'wb_contour_quantity': quantity+transit}]
            version_id = 'version-'+stamp
            snapshot_id = _stable_id('wbsnapv', {'source_snapshot_id': stamp, 'version_id': version_id})
            watermark = {'snapshot_id': stamp, 'fetched_at': stamp, 'requested_count': 1,
                         'raw_row_count': 1, 'digest': 'sha256:'+_hash(raw), 'pagination_complete': True}
            conn.execute("INSERT INTO sheet_vitrina_v1_warehouse_functional_versions VALUES(?,'good','2026-12-03',?)",
                         (version_id, json.dumps({'wb_snapshot': watermark})))
            conn.execute("INSERT INTO sheet_vitrina_v1_warehouse_wb_snapshots VALUES(?,?,?,?,1,?,?,?,'[0]',1,1,?)",
                         (snapshot_id, version_id, '2026-12-03', stamp, '[101]', json.dumps(items), json.dumps(raw), 'sha256:'+_hash(raw)))
        values = read_official_wb_day_observations(conn, day='2026-12-03', nm_ids=[101,202], now=now)
        self.assertEqual([row['value'] for row in values[101]], [2,0])
        self.assertEqual(values[202], [])
        self.assertTrue(all(row['day_coverage'] == 'observations_only' for row in values[101]))
        conn.execute("UPDATE sheet_vitrina_v1_warehouse_functional_versions SET status='revoked' WHERE version_id LIKE '%01:00:00Z'")
        conn.execute("UPDATE sheet_vitrina_v1_warehouse_wb_snapshots SET snapshot_id='wrong-parent' WHERE fetched_at LIKE '%03:00:00Z'")
        self.assertEqual(read_official_wb_day_observations(conn, day='2026-12-03', nm_ids=[101], now=now), {101: []})

    def test_retained_zero_missing_and_positive_are_independent_of_schedule_approval(self):
        from packages.application.cycle_catalog_scopes import observed_stock_or_order, obligation
        zero = {'known': True, 'row_present': True, 'value': 0, 'day_coverage': 'observations_only'}
        observations = {name: zero for name in ('orders', 'fbs_stock', 'wb_stock')}
        settings = {'in_assortment': True, 'completeness_rule': 'stock_or_order'}
        self.assertEqual(observed_stock_or_order(observations)['state'], 'zero_in_retained_observations')
        self.assertEqual(obligation(settings, observations)['state'], 'requires_reconciliation')
        observations['orders'] = {'known': True, 'row_present': False, 'value': None}
        self.assertEqual(observed_stock_or_order(observations)['missing_or_unconfirmed_sources'], ['orders'])
        observations['orders'] = {**zero, 'value': 1}
        self.assertEqual(observed_stock_or_order(observations)['positive_sources'], ['orders'])
        self.assertEqual(obligation(settings, observations)['state'], 'required')

    def test_yekaterinburg_day_boundary(self):
        self.assertEqual(current_business_date_iso(datetime(2026,12,2,18,59,tzinfo=timezone.utc)), '2026-12-02')
        self.assertEqual(current_business_date_iso(datetime(2026,12,2,19,0,tzinfo=timezone.utc)), '2026-12-03')

    def test_existing_database_trigger_upgrade_and_cache_revisions(self):
        conn = sqlite3.connect(':memory:')
        conn.execute('CREATE TABLE sheet_vitrina_v1_sku_groups (' + ','.join(name+' TEXT' for name in ready.SKU_GROUPS_LEGACY_COLUMNS) + ')')
        conn.execute("CREATE TABLE sheet_vitrina_v1_nomenclature_items(item_id TEXT, updated_at TEXT)")
        ready.ensure_material_revisions(conn)
        conn.execute("INSERT INTO sheet_vitrina_v1_sku_groups(group_key) VALUES('clean')")
        conn.execute("INSERT INTO sheet_vitrina_v1_nomenclature_items VALUES('sku','before')")
        for column in ('display_order', 'visible_on_site', 'is_deleted'):
            conn.execute(f'ALTER TABLE sheet_vitrina_v1_sku_groups ADD COLUMN {column} INTEGER DEFAULT 0')
        conn.execute("ALTER TABLE sheet_vitrina_v1_nomenclature_items ADD COLUMN catalog_settings_json TEXT DEFAULT '{}'")
        self.assertFalse(ready.material_revisions_schema_ready(conn))
        ready.ensure_material_revisions(conn)
        self.assertTrue(ready.material_revisions_schema_ready(conn))
        for table, column, value in (
            ('sheet_vitrina_v1_sku_groups','display_order',1),
            ('sheet_vitrina_v1_sku_groups','visible_on_site',1),
            ('sheet_vitrina_v1_sku_groups','is_deleted',1),
            ('sheet_vitrina_v1_nomenclature_items','catalog_settings_json','{"assortment_history":[{"effective_date":"2026-12-03","in_assortment":false}]}'),
        ):
            before = ready.capture_material(conn)
            conn.execute(f'UPDATE {table} SET {column}=?', (value,))
            after = ready.capture_material(conn)
            self.assertEqual(after[table], before[table] + 1)
            with self.assertRaises(ready.ReadyPublicationConflict):
                ready.check_material(conn, before)
        before = ready.capture_material(conn)
        ready.ensure_material_revisions(conn)
        self.assertEqual(before, ready.capture_material(conn))

    def test_unknown_trigger_is_never_replaced(self):
        conn = sqlite3.connect(':memory:')
        conn.execute('CREATE TABLE sheet_vitrina_v1_sku_groups (' + ','.join(name+' TEXT' for name in ready.SKU_GROUPS_LEGACY_COLUMNS) + ')')
        conn.execute('CREATE TRIGGER ready_input_sheet_vitrina_v1_sku_groups_update AFTER UPDATE ON sheet_vitrina_v1_sku_groups BEGIN SELECT 1; END')
        with self.assertRaisesRegex(ValueError, 'ready_source_revision_trigger_unknown'):
            ready.ensure_material_revisions(conn)


if __name__ == '__main__':
    unittest.main()
