"""Disposable SKU directory, source projections and dated day-scope checks. No WB access."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.nomenclature_barcode_smoke import FakeBarcodeSource
from apps.sheet_vitrina_v1_refresh_read_split_smoke import (
    FIXTURE_BUNDLE, _build_counting_blocks, _NoopClosedDayWebSourceSync,
)
from apps.sheet_vitrina_v1_cycle_wiring_smoke import FullTransport
from packages.application import cycle_catalog_scopes as scope
from packages.application import sku_catalog as catalog
from packages.application import sheet_vitrina_v1_live_plan as live
from packages.application.ready_publication import ReadyPublicationConflict
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.sheet_vitrina_v1_cycle_sources import SheetVitrinaCycleSources
from packages.application.supplier_shipments import SupplierShipmentsBlock
from packages.application.wb_buyer_authenticated_observations import load_active_requested_nm_ids
from packages.application.wb_buyer_cycle_priority import load_priority

DAY = '2026-12-14'
STAMP = DAY + 'T01:00:00Z'
NOW = datetime.fromisoformat('2026-12-15T01:00:00Z')
NEW = [900000000 + n for n in range(1, 11)]
AUDIT_DAY = '2026-12-16'


def observed(value):
    return dict(known=True, row_present=True, value=value, day_coverage='complete')


def audit_day_case():
    """Return scopes, facts, control for use with scopes.public({AUDIT_DAY: facts}).

    67–70 have explicit zero orders, 71–72 and excluded 97 lack order rows.
    The control case supplies independent full-day evidence for 67–72 only.
    """
    with TemporaryDirectory() as tmp, patch.dict(os.environ, {'WBC_SKU_CATALOG_CYCLE_MODE': 'unified'}):
        runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(tmp) / 'runtime')
        stamp = AUDIT_DAY + 'T01:00:00Z'
        SupplierShipmentsBlock(runtime=runtime, timestamp_factory=lambda: stamp)._ensure_sku_groups_ready()
        runtime.save_nomenclature_items_atomic([
            dict(item_id=f'test-{nm}', nm_id=nm, nomenclature_name=str(nm),
                 product_type='clean' if nm > 70 else 'matte', is_hidden=False, is_active=False,
                 created_at=stamp, updated_at=stamp, _catalog_patch=dict(visible_in_table=3 <= nm <= 78,
                     assortment_change=dict(effective_date=AUDIT_DAY, in_assortment=nm <= 72)))
            for nm in range(1, 98)])
        scopes = scope.load_cycle_scopes(runtime.db_path, legacy_config=[], registry_config=[], dates=[AUDIT_DAY],
                                         observed_at=datetime.fromisoformat('2026-12-17T01:00:00Z'))
    facts = {nm: dict(orders=observed(1 if nm <= 65 else 0)) for nm in range(1, 97) if nm not in (71, 72)}
    facts[66]['wb_stock'] = dict(observed(1), day_coverage='observations_only')
    for nm in range(67, 73):
        facts.setdefault(nm, {})['wb_stock'] = dict(observed(0), day_coverage='observations_only')
    control = deepcopy(facts)
    for nm in range(67, 73):
        control[nm].update(wb_stock=observed(0), fbs_stock=observed(0))
        control[nm].setdefault('orders', dict(known=True, row_present=False, value=None,
                                              day_coverage='complete', verified_absence=True))
    return scopes, facts, control


class DayScopeTests(unittest.TestCase):
    def test_97_candidates_keep_membership_when_six_skus_are_proven_inactive(self):
        scopes, facts, complete = audit_day_case()
        public = scopes.public({AUDIT_DAY: facts})
        day = public['day_scopes'][AUDIT_DAY]
        self.assertEqual(public['visible_nm_ids'], list(range(3, 79)))
        self.assertEqual(day['candidate_nm_ids'], list(range(1, 98)))
        self.assertEqual(day['working_nm_ids'], list(range(1, 73)))
        self.assertEqual(day['applicable_nm_ids'], day['working_nm_ids'])
        self.assertEqual(day['auto_required_nm_ids'], list(range(1, 67)))
        self.assertEqual(day['auto_reconciliation_nm_ids'], list(range(67, 73)))
        self.assertEqual(day['ordered_nm_ids'], list(range(1, 66)))
        self.assertEqual(day['assortment_state'], {
            str(n): 'included' if n <= 72 else 'excluded' for n in range(1, 98)})
        self.assertFalse(day['pending_nm_ids'] or day['unknown_assortment_nm_ids'] or day['unmapped_nm_ids'])
        self.assertEqual([n for n in day['candidate_nm_ids'] if 'orders' not in facts.get(n, {})], [71, 72, 97])

        control = scopes.day_scope(AUDIT_DAY, complete)
        for key in ('candidate_nm_ids', 'working_nm_ids', 'applicable_nm_ids', 'auto_required_nm_ids',
                    'ordered_nm_ids', 'group_membership', 'assortment_state'):
            self.assertEqual(control[key], day[key], key)
        self.assertNotEqual(day['scope_version'], control['scope_version'])
        self.assertEqual(control['auto_reconciliation_nm_ids'], [])
        for n in range(67, 73):
            self.assertEqual(day['auto_obligation'][str(n)]['reason'], 'observation_coverage_unknown')
            self.assertEqual(control['auto_obligation'][str(n)]['reason'], 'confirmed_zero_stock_and_orders')
        complete[67]['wb_stock']['day_coverage'] = 'observations_only'
        complete[68]['fbs_stock']['day_coverage'] = 'observations_only'
        complete[71]['orders']['verified_absence'] = False
        self.assertEqual(scopes.day_scope(AUDIT_DAY, complete)['auto_reconciliation_nm_ids'], [67, 68, 71])

    def test_earlier_activity_survives_final_zero_and_excluded_order_stays_in_facts(self):
        scopes, _, facts = audit_day_case()
        facts[97] = dict(orders=observed(1))
        for source in ('wb_stock', 'fbs_stock', 'orders'):
            with self.subTest(source=source):
                early = dict(observed(1), day_coverage='observations_only', business_date=AUDIT_DAY)
                saved = scopes.with_request_facts({AUDIT_DAY: {67: {source: early}}})
                day = saved.day_scope(AUDIT_DAY, facts)
                self.assertEqual(day['auto_required_nm_ids'], list(range(1, 68)))
                self.assertEqual(day['auto_obligation']['67']['reason'], 'positive_' + source)
                self.assertEqual(day['auto_obligation']['97']['reason'], 'outside_working_assortment')
                self.assertNotIn(97, day['applicable_nm_ids'])
                self.assertIn(97, day['ordered_nm_ids'])
                self.assertEqual(67 in day['ordered_nm_ids'], source == 'orders')

    def test_auto_is_dated_and_never_counts_a_missing_response_as_no_activity(self):
        none = {source: observed(0) for source in ('orders', 'wb_stock', 'fbs_stock')}
        verified = dict(known=True, row_present=False, value=None, day_coverage='complete', verified_absence=True)
        pending = dict(in_assortment=None, assortment_state='pending')
        for settings in (pending, dict(in_assortment=True)):
            for rule in (None, 'always', 'never', 'stock_or_order'):
                row = dict(settings, completeness_rule=rule)
                self.assertEqual(scope.obligation(row, none)['state'], 'not_required')
                self.assertEqual(scope.obligation(row, {})['state'], 'requires_reconciliation')
                for source in none:
                    self.assertEqual(scope.obligation(row, {source: observed(1)})['reason'], 'positive_' + source)
                    for invalid in (None, True, -1, float('nan'), float('inf')):
                        invalid_source = {**none, source: observed(invalid)}
                        self.assertEqual(scope.obligation(row, invalid_source)['state'], 'requires_reconciliation')
                for source, answer in (('wb_stock', 'requires_reconciliation'), ('fbs_stock', 'not_required'),
                                       ('orders', 'not_required')):
                    self.assertEqual(scope.obligation(row, {**none, source: verified})['state'], answer)
                    missing = {**none, source: dict(verified, verified_absence=False)}
                    self.assertEqual(scope.obligation(row, missing)['state'], 'requires_reconciliation')
        self.assertEqual(scope.obligation({'in_assortment': False}, {'orders': observed(1)})['state'], 'not_required')
        self.assertEqual(scope.obligation({}, {'orders': observed(1)})['state'], 'requires_reconciliation')

    def test_reconciliation_is_separate_from_new_products_and_real_operations(self):
        def item(nm, **settings):
            if 'pending_from' in settings:
                settings.setdefault('assortment_history', [])
            raw = {'item_id': str(nm), 'nm_id': nm, 'product_type': 'clean',
                   'catalog_settings_json': json.dumps(settings)}
            return {**raw, **catalog.public_settings(raw)}
        rows = (item(2180551818, pending_from=DAY), item(2180606822, pending_from=DAY), item(303),
                item(404, assortment_history=[dict(effective_date=DAY, in_assortment=False)]))
        scopes = scope.build_scopes(catalog.CatalogSnapshot('catalog', rows, ()),
                                    legacy_config=[], registry_config=[], dates=[DAY])
        zero = dict(wb_stock=observed(0), orders=observed(0), fbs_stock=dict(
            known=True, row_present=False, value=None, day_coverage='complete', verified_absence=True))
        facts = {2180551818: zero, 2180606822: zero, 303: dict(orders=observed(1)),
                 404: dict(orders=observed(5)), 505: dict(orders=observed(10)), 606: dict(movement=True)}
        day = scopes.day_scope(DAY, facts)
        self.assertEqual(day['candidate_nm_ids'], [303, 404, 505, 606, 2180551818, 2180606822])
        self.assertEqual(day['ordered_nm_ids'], [303, 404, 505])
        self.assertEqual(day['auto_required_nm_ids'], [505])
        self.assertEqual(day['unknown_assortment_nm_ids'], [303])
        self.assertEqual(day['pending_nm_ids'], [2180551818, 2180606822])
        self.assertEqual(day['unmapped_nm_ids'], [505, 606])
        self.assertFalse(scope.compare_day_scope(day, day)['current'])
        for source in zero:
            facts[2180606822] = dict(zero, **{source: observed(1)})
            self.assertEqual(scopes.day_scope(DAY, facts)['auto_required_nm_ids'], [505, 2180606822])
        self.assertFalse(scope.compare_day_scope(None, None)['current'])
        with self.assertRaisesRegex(ValueError, 'day_fact_date_mismatch'):
            scopes.day_scope(DAY, {2180551818: dict(orders=dict(observed(1), business_date='2026-12-15'))})


class NativeScopeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(temp.name) / 'runtime')
        self.runtime.ingest_bundle(deepcopy(FIXTURE_BUNDLE), activated_at=STAMP)
        self.registry = self.runtime.load_current_state().config_v2
        self.provider = FakeBarcodeSource(cards=[dict(nm_id=nm, vendor_code=f'Clean {nm}', title=f'Test {nm}',
            barcodes=[str(4600000000000 + nm)]) for nm in NEW])
        self.clock = STAMP
        self.supplier = SupplierShipmentsBlock(runtime=self.runtime, barcode_source=self.provider,
                                              timestamp_factory=lambda: self.clock)
        self.supplier._ensure_sku_groups_ready()
        mode = patch.dict(os.environ, {'WBC_SKU_CATALOG_CYCLE_MODE': 'shadow'})
        mode.start()
        self.addCleanup(mode.stop)

    def scopes(self):
        return scope.load_cycle_scopes(self.runtime.db_path, legacy_config=[], registry_config=self.registry,
                                       dates=['2026-12-13', DAY, '2026-12-15'], observed_at=NOW)

    def test_late_assignment_and_repeat_sync_preserve_the_day_and_priority(self):
        self.supplier.sync_nomenclature_with_wb()
        first = self.scopes()
        self.assertEqual(first.day_scope(DAY)['pending_nm_ids'], NEW)
        row = next(r for r in first.rows if r['nm_id'] == NEW[0])
        self.clock = '2026-12-14T19:00:00Z'
        self.supplier.update_nomenclature_item(row['item_id'], dict(product_type='clean',
            assortment_change=dict(effective_date='2026-12-15', in_assortment=False)))
        self.supplier.sync_nomenclature_with_wb()
        updated = self.scopes()
        facts = {NEW[0]: dict(orders=observed(1))}
        self.assertTrue(scope.compare_day_scope(first.day_scope(DAY, facts), updated.day_scope(DAY, facts))['current'])
        self.assertEqual(updated.day_scope(DAY, facts)['auto_required_nm_ids'], [NEW[0]])
        self.assertEqual(updated.day_scope(DAY)['group_membership'][str(NEW[0])], 'other')
        after = updated.day_scope('2026-12-15', facts)
        self.assertEqual(after['group_membership'][str(NEW[0])], 'clean')
        self.assertEqual(after['auto_required_nm_ids'], [])
        self.assertEqual(after['ordered_nm_ids'], [NEW[0]])
        self.assertEqual(after['pending_nm_ids'], NEW[1:])
        with patch('packages.application.wb_buyer_cycle_priority._cached_orders', return_value={NEW[0]: 1}):
            priority = load_priority(self.runtime, DAY, datetime.fromisoformat(STAMP), NEW)
        self.assertEqual(priority['shadow_obligation'][NEW[0]]['state'], 'required')

    def test_positive_accepted_wb_report_with_no_order_or_physical_observation(self):
        self.supplier.sync_nomenclature_with_wb()
        def save(amount, fetched_at):
            self.runtime.save_temporal_source_slot_snapshot(source_key='stocks', snapshot_date=DAY,
                 snapshot_role=live.TEMPORAL_ROLE_ACCEPTED_CURRENT, captured_at=fetched_at,
                 payload=dict(kind='success', snapshot_date=DAY, count=1, fetched_at=fetched_at,
                              items=[dict(nm_id=NEW[0], stock_total=amount, in_way_to_client=2)]))
        save(0, STAMP)
        self.assertEqual(self.scopes().day_scope(DAY)['auto_required_nm_ids'], [])
        save(7, '2026-12-13T18:59:59Z')
        self.assertEqual(self.scopes().day_scope(DAY)['auto_required_nm_ids'], [])
        save(7, STAMP)
        captured = self.scopes()
        proof = captured.day_scope(DAY)
        self.assertEqual(proof['auto_required_nm_ids'], [NEW[0]])
        self.assertEqual(proof['auto_obligation'][str(NEW[0])]['reason'], 'positive_wb_stock')
        self.assertEqual(proof['ordered_nm_ids'], [])
        save(0, '2026-12-14T18:59:59Z')
        final = self.scopes().with_request_facts(captured.retained_by_date)
        self.assertEqual(final.day_scope(DAY)['auto_required_nm_ids'], [NEW[0]])
        self.assertEqual(final.day_scope('2026-12-15')['auto_required_nm_ids'], [])

    def test_unified_refuses_lost_enabled_registry_identity_before_collection(self):
        self.seed()
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            conn.execute(f"DELETE FROM {catalog.ITEMS} WHERE nm_id=?", (self.initial[0],))
        with patch.dict(os.environ, {'WBC_SKU_CATALOG_CYCLE_MODE': 'unified'}):
            with self.assertRaisesRegex(ValueError, f'sku_catalog_unmapped_legacy_ids:{self.initial[0]}'):
                self.collect(None)

    def test_independent_fbs_observer_and_earlier_fact_survive_new_snapshot(self):
        from packages.application.wb_fbs_orders import OBSERVATIONS_TABLE
        self.supplier.sync_nomenclature_with_wb()
        observer = self.runtime.runtime_dir / 'fbs_observer' / 'observations.sqlite3'
        observer.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(observer)) as conn, conn:
            conn.execute(f"CREATE TABLE {OBSERVATIONS_TABLE}(nm_id, source_created_at, observed_at, is_zero_order)")
            conn.executemany(f"INSERT INTO {OBSERVATIONS_TABLE} VALUES (?,?,?,?)", [
                (NEW[0], STAMP, STAMP, 0), (NEW[1], STAMP, STAMP, 1),
                (NEW[2], STAMP, '2026-12-15T01:00:01Z', 0), (NEW[3], 'bad', STAMP, 0),
                (NEW[4], '2026-12-14T19:00:00Z', '2026-12-14T19:00:01Z', 0), (555, STAMP, STAMP, 0)])
        def load():
            return scope.load_cycle_scopes(self.runtime.db_path, legacy_config=[], registry_config=self.registry,
                dates=[DAY, '2026-12-15'], observed_at=NOW, runtime_dir=self.runtime.runtime_dir)
        captured = load()
        self.assertEqual(captured.day_scope(DAY)['ordered_nm_ids'], [555, NEW[0]])
        self.assertEqual(captured.day_scope('2026-12-15')['ordered_nm_ids'], [NEW[4]])
        self.assertIn(555, [row.nm_id for row in captured.request_config(captured.config('full'))])
        with closing(sqlite3.connect(observer)) as conn, conn:
            conn.execute(f"DELETE FROM {OBSERVATIONS_TABLE}")
        after = load().with_request_facts(captured.retained_by_date)
        result = after.day_scope(DAY, {NEW[0]: dict(orders=observed(0))})
        self.assertEqual(result['auto_required_nm_ids'], [555, NEW[0]])
        self.assertEqual(result['unmapped_nm_ids'], [555])
        self.assertFalse(scope.compare_day_scope(result, result)['current'])

    def test_legacy_events_lost_history_and_transaction_recheck(self):
        self.supplier.sync_nomenclature_with_wb()
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            events = [dict(effective_date=DAY, in_assortment=True, completeness_rule="never"),
                      dict(effective_date="2026-12-15", completeness_rule="always")]
            conn.execute(f"UPDATE {catalog.ITEMS} SET catalog_settings_json=? WHERE nm_id=?",
                         (json.dumps(dict(assortment_history=events)), NEW[0]))
        original = self.scopes()
        facts = {NEW[0]: dict(orders=observed(1))}
        proof = original.day_scope(DAY, facts)
        self.assertEqual(proof["auto_required_nm_ids"], [NEW[0]])
        item = next(row for row in self.supplier.list_nomenclature()["items"] if row["nm_id"] == NEW[0])
        self.assertEqual(item["assortment_history"], [dict(effective_date=DAY, in_assortment=True)])
        self.supplier.update_nomenclature_item(item["item_id"], dict(tags=["manual"]))
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            saved = conn.execute(f"SELECT catalog_settings_json FROM {catalog.ITEMS} WHERE nm_id=?", (NEW[0],)).fetchone()
            self.assertEqual(json.loads(saved[0])["assortment_history"], events)
            conn.execute("BEGIN IMMEDIATE")
            def check():
                return scope.recheck_day_scope(conn, proof, observed_at=NOW, observations=facts)
            self.assertTrue(check()["current"])
            conn.execute(f"DELETE FROM {catalog.ITEMS} WHERE nm_id=?", (NEW[-1],))
            self.assertEqual(check()["removed_nm_ids"], [NEW[-1]])
            self.assertFalse(check()["current"])
            self.assertTrue(conn.in_transaction)
            conn.rollback()
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            lost = dict(pending_from=DAY, first_decision=DAY, assortment_history=[])
            conn.execute(f"UPDATE {catalog.ITEMS} SET catalog_settings_json=? WHERE nm_id=?",
                         (json.dumps(lost), NEW[0]))
        after = self.scopes().day_scope(DAY, facts)
        self.assertEqual(after["unknown_assortment_nm_ids"], [NEW[0]])
        self.assertIn(NEW[0], after["auto_reconciliation_nm_ids"])

    def seed(self):
        self.initial = [item.nm_id for item in self.registry] + list(range(800000000, 800000064))
        self.runtime.save_nomenclature_items_atomic([
            dict(item_id='initial-' + str(nm), nm_id=nm, nomenclature_name=str(nm),
                 product_type='clean' if i < 64 else 'anti_spy', is_hidden=False, is_active=False,
                 created_at='2026-12-01T01:00:00Z', updated_at=STAMP,
                 _catalog_patch=dict(visible_in_table=i < 76, assortment_change=dict(
                     effective_date='2026-12-01', in_assortment=i < 72)))
            for i, nm in enumerate(self.initial)])
        initial = self.scopes()
        self.assertEqual((len(initial.facts), len(initial.visible), len(initial.working_by_date[DAY])), (97, 76, 72))
        self.assertEqual(initial.unresolved_by_date[DAY], ())
        self.supplier.sync_nomenclature_with_wb()
        for row in self.scopes().rows:
            if row['nm_id'] in NEW:
                self.supplier.update_nomenclature_item(row['item_id'], dict(product_type='clean',
                    assortment_change=dict(effective_date=DAY, in_assortment=True)))
        self.supplier.sync_nomenclature_with_wb()
        roster = self.scopes()
        self.assertEqual(len(roster.facts), 107)
        self.assertEqual(set(roster.working_by_date[DAY]) - set(roster.working_by_date['2026-12-13']), set(NEW))
        self.assertNotIn('completeness_rule', str(roster.rows))
        self.assertEqual(load_active_requested_nm_ids(self.runtime), list(roster.facts))
        self.ids = list(roster.facts)

    def collect(self, missing):
        requests = []
        test = self
        ids = self.ids
        class Transport(FullTransport):
            def execute(self, request):
                day = getattr(request, 'date_from', '') or getattr(request, 'date', '') or request.snapshot_date
                if hasattr(request, 'nm_ids'):
                    requests.append((self.source_key, day, list(request.nm_ids)))
                if self.source_key == 'card_rating':
                    test.assertCountEqual([nm for ids in request.nm_ids_by_group.values() for nm in ids], request.nm_ids)
                if self.source_key != 'sales_funnel_history':
                    return super().execute(request)
                items = []
                for nm in request.nm_ids:
                    if day == DAY and nm == missing:
                        continue
                    count = NEW.index(nm) + 1 if nm in NEW else 1
                    for key, value in (('orderCount', count), ('orderSum', count*100), ('cartCount', count*3),
                                       ('openCount', count*6), ('buyoutPercent', 0)):
                        items.append(SimpleNamespace(nm_id=nm, metric=key, value=value, date=day))
                return SimpleNamespace(result=SimpleNamespace(kind='success', items=items,
                                       date_from=day, date_to=request.date_to))
        blocks = {key: Transport(block.source_key) for key, block in _build_counting_blocks().items()}
        blocks['promo_live_source_block'] = Transport('promo_by_price')
        for block in blocks.values():
            block.nm_ids = ids
        block = live.SheetVitrinaV1LivePlanBlock(self.runtime, now_factory=lambda: NOW,
                closed_day_web_source_sync=_NoopClosedDayWebSourceSync(), **blocks)
        sources = SheetVitrinaCycleSources(block)
        with patch.object(block, '_sync_current_web_source_snapshot', return_value=None):
            handle = sources.collect_sources(as_of_date=DAY, execution_mode='auto_daily')
        return sources, handle, requests

    def exercise(self, missing):
        self.seed()
        sources, handle, requests = self.collect(missing)
        self.assertTrue({'sales_funnel_history', 'stocks', 'prices_snapshot', 'seller_funnel_snapshot',
                         'fin_report_daily', 'ads_bids', 'ads_compact', 'card_rating'} <= {r[0] for r in requests})
        for key, day, requested in requests:
            self.assertCountEqual(requested, self.ids, (key, day))
        calls = len(requests)
        old = self.scopes()
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            cur = conn.execute(f"""UPDATE {catalog.ITEMS} SET purchase_price_yuan=5, updated_at=?
                    WHERE item_id IN (SELECT item_id FROM {catalog.ITEMS} ORDER BY item_id LIMIT 26)""",
                    ('2026-12-15T00:59:00Z',))
            self.assertEqual(cur.rowcount, 26)
        current = self.scopes()
        self.assertNotEqual(old.version, current.version)
        self.assertTrue(scope.compare_day_scope(old.day_scope(DAY), current.day_scope(DAY))['current'])
        plan = sources.derive_collected(handle)
        self.assertEqual(len(requests), calls)
        rows = {row[1]: row[2] for sheet in plan.sheets if sheet.sheet_name == 'DATA_VITRINA' for row in sheet.rows}
        proof = plan.metadata['sku_catalog_scopes']['day_scopes'][DAY]
        initial_proof = plan.metadata['refresh_diagnostics']['sku_catalog_scope_at_request'][DAY]
        self.assertEqual(initial_proof['candidate_nm_ids'], self.ids)
        self.assertEqual(initial_proof['ordered_nm_ids'], [])
        self.assertEqual(proof['candidate_nm_ids'], self.ids)
        expected = 142 if missing else 152
        self.assertEqual(rows['TOTAL|total_orderCount'], expected)
        self.assertEqual(rows['TOTAL|total_orderSum'], 100*expected)
        self.assertTrue(plan.metadata['sku_catalog_scopes']['working_metrics_by_date'][DAY])
        self.assertEqual(rows['TOTAL|total_openCount'], 6*(expected - 25))
        self.assertEqual(rows['TOTAL|total_cartCount'], 3*(expected - 25))
        self.assertEqual(sum(rows[f'SKU:{nm}|orderCount'] or 0 for nm in self.initial[:64] + NEW), expected - 33)
        sku_keys = {nm: set() for nm in self.ids}
        for key in rows:
            if key.startswith('SKU:'):
                identity, metric = key.split('|')
                sku_keys[int(identity[4:])].add(metric)
        expected_keys = sku_keys[self.initial[0]]
        regional = {item.metric_key for item in self.runtime.load_current_state().metrics_v2
                    if item.scope == 'SKU' and item.metric_key in live.RETIRED_REGIONAL_METRIC_KEYS}
        self.assertFalse(expected_keys & regional)
        self.assertEqual(len(regional), 7)
        self.assertEqual(len(expected_keys), 80 - len(regional))
        self.assertTrue({"guest_spp", "combined_spp"} <= expected_keys)
        for nm in self.ids:
            self.assertEqual(sku_keys[nm], expected_keys)
        self.assertEqual(set(self.ids) - set(proof['ordered_nm_ids']), {missing} if missing else set())
        self.check_group(rows, plan, expected - 33)
        if missing:
            self.assertIn(rows[f'SKU:{missing}|orderCount'], ('', None))
            self.assertIn(missing, proof['auto_required_nm_ids'])
            self.assertEqual(proof['auto_obligation'][str(missing)]['reason'], 'positive_wb_stock')
            entry = plan.metadata['refresh_diagnostics']['sku_catalog_completeness_shadow']['by_date'][DAY][str(missing)]
            self.assertFalse(entry['families']['sales_funnel_history']['row_present'])
        else:
            self.assertEqual(proof['ordered_nm_ids'], self.ids)
        state = self.runtime.load_current_state()
        expected_ready = self.runtime.prepare_sheet_vitrina_ready_publication(
            bundle_version=state.bundle_version, as_of_date=DAY)
        self.runtime.save_sheet_vitrina_ready_snapshot(current_state=state, refreshed_at=NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
              plan=plan, expected=expected_ready, build_inputs=plan.metadata['publication_inputs'])
        self.clock = "2026-12-15T01:01:00Z"
        if missing:
            self.provider.cards.append(dict(nm_id=999999999, vendor_code='Eleventh', title='Eleventh',
                                             barcodes=['4601000000001']))
            self.supplier.sync_nomenclature_with_wb()
            fresh = self.scopes().day_scope('2026-12-15', {999999999: dict(orders=observed(1))})
            before = plan.metadata['sku_catalog_scopes']['day_scopes']['2026-12-15']
            self.assertEqual(scope.compare_day_scope(before, fresh)['added_nm_ids'], [999999999])
            self.assertIn(999999999, fresh['auto_required_nm_ids'])
        else:
            self.supplier.update_nomenclature_item(proof['item_ids'][str(NEW[-1])], dict(
                product_type='matte', visible_in_table=False,
                assortment_change=dict(effective_date='2026-12-15', in_assortment=False)))
            self.check_group(rows, plan, expected - 33)
            self.assertNotIn(NEW[-1], self.scopes().working_by_date['2026-12-15'])
        with self.assertRaisesRegex(ReadyPublicationConflict, 'catalog_version_changed'):
            sources.derive_collected(handle)
        self.assertEqual(len(requests), calls)
        if not missing:
            self.check_delayed_capture(plan)

    def check_group(self, rows, plan, expected):
        from apps.web_vitrina_group_blocks_smoke import row
        from packages.application.web_vitrina_group_blocks import include_group_rows
        from packages.application.web_vitrina_window_read_context import window_read_context
        from packages.application.vitrina_catalog import reporting_config
        config, _ = reporting_config(self.runtime.db_path, self.registry, canonical_groups=True)
        factors = dict(orderCount=1, orderSum=100, openCount=6, cartCount=3)
        metrics = {m.metric_key: m for m in self.runtime.load_current_state().metrics_v2
                   if m.metric_key.removeprefix('total_') in factors}
        operands = []
        for k in factors:
            operands.append(row('TOTAL', 'total_' + k, values={DAY: rows['TOTAL|total_' + k]}))
            operands.extend(row('SKU', k, nm, {DAY: rows[f'SKU:{nm}|{k}']}) for nm in self.ids)
        with window_read_context(self.runtime.db_path, runtime_dir=self.runtime.runtime_dir):
            grouped = include_group_rows(operands, groups=self.runtime.list_sku_groups(include_inactive=True),
                    config=config, metrics=metrics, formulas={}, dates=[DAY], runtime=self.runtime,
                    today='2026-12-15', parameters3=None, parameters4=None,
                    catalog_scopes=plan.metadata['sku_catalog_scopes'])
        for key, factor in factors.items():
            clean = next(r for r in grouped if r.row_id == 'GROUP:clean|total_' + key)
            self.assertEqual(clean.values_by_date[DAY], expected * factor, key)

    def check_delayed_capture(self, plan):
        from packages.application.sheet_vitrina_v1_buyout_percent import capture_mature_buyout_percent_snapshots
        # Only the separately saved date is evidence, not the later response.
        proof = scope.dated_order_rosters(self.runtime.db_path, [DAY])
        self.assertEqual(proof, {DAY: self.ids})
        def fetch(request):
            self.assertCountEqual(request.nm_ids, self.ids)
            items = [SimpleNamespace(date=d, nm_id=nm, metric=k, value=v)
                     for d in ('2026-12-13', DAY) for nm in self.ids if nm != NEW[-1]
                     for k, v in [('orderCount', 1), ('buyoutPercent', 0)]]
            return SimpleNamespace(result=SimpleNamespace(kind='success', items=items))
        result = capture_mature_buyout_percent_snapshots(runtime=self.runtime,
            sales_funnel_history_block=SimpleNamespace(execute=fetch), enabled_nm_ids=self.initial,
            required_confirmation_nm_ids=self.initial[:33], ordered_nm_ids_by_date=proof,
            now=datetime.fromisoformat('2026-12-20T01:00:00Z'))
        self.assertEqual(result.failed_dates, (DAY,))
        self.assertEqual(result.saved_dates, ('2026-12-13',))
        self.assertEqual(self.runtime.load_sheet_vitrina_ready_snapshot(DAY).metadata['sku_catalog_scopes'],
                         plan.metadata['sku_catalog_scopes'])

    def test_observer_lock_degrades_evidence_without_aborting_collection(self):
        self.seed()
        observer = self.runtime.runtime_dir / 'fbs_observer' / 'observations.sqlite3'
        observer.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(observer)) as conn:
            conn.execute('CREATE TABLE facts(row INTEGER)')
            conn.execute('BEGIN EXCLUSIVE')
            sources, handle, calls = self.collect(None)
            plan = sources.derive_collected(handle)
            self.assertTrue(calls)
            self.assertIs(plan.metadata['sku_catalog_scopes']['fbs_observer_unavailable'], True)
            conn.rollback()
            self.assertFalse(self.scopes().public().get('fbs_observer_unavailable'))

    def test_single_day_projection_survives_later_group_and_visibility(self):
        from packages.application.day_publication_inputs import _project
        from packages.application.web_vitrina_window_read_context import window_read_context
        from packages.application.calculation_parameters import CalculationParametersBlock
        from packages.application.calculation_parameters_v4 import ProxyV4ParametersBlock
        self.seed()
        os.environ['WBC_SKU_CATALOG_CYCLE_MODE'] = 'unified'
        self.clock = '2026-12-15T00:59:00Z'
        nm = str(NEW[-1])
        before = self.scopes().day_scope(DAY)
        self.supplier.update_nomenclature_item(before['item_ids'][nm], dict(
            product_type='matte', visible_in_table=False,
            assortment_change=dict(effective_date='2026-12-15', in_assortment=False)))
        self.assertEqual(self.scopes().day_scope(DAY)['group_membership'][nm], 'clean')
        sources, handle, _ = self.collect(None)
        plan = sources.derive_collected(handle)
        state = self.runtime.load_current_state()
        CalculationParametersBlock(runtime=self.runtime)
        ProxyV4ParametersBlock(runtime=self.runtime)
        with window_read_context(self.runtime.db_path, runtime_dir=self.runtime.runtime_dir):
            rows = _project(self.runtime, plan, state, '2026-12-15T01:00:00Z', NOW)
        self.assertEqual(rows[f'SKU:{nm}|orderCount']['group_id'], 'group:clean')
        self.assertEqual(rows['TOTAL|total_orderCount']['fields'][0], 152)
        totals = {row[1]: row[2] for sheet in plan.sheets if sheet.sheet_name == 'DATA_VITRINA'
                  for row in sheet.rows}
        self.assertEqual(totals['TOTAL|total_openCount'], 762)

    def test_ten_new_cards_in_all_requests_and_totals(self):
        self.exercise(None)

    def test_one_successful_response_missing_ten_orders(self):
        self.exercise(NEW[-1])


if __name__ == '__main__':
    unittest.main()
