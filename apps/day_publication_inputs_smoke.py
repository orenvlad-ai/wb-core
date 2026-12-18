"""Offline bridge for the dated catalog, final metric checks and two-channel receipts."""
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import day_publication_smoke as delivery
from apps import metric_day_completeness_smoke as metrics
from apps.metric_day_inputs_smoke import observation, finance_proof
from apps.ready_publication_fixture import save_ready_fixture
from apps.sheet_vitrina_v1_buyout_percent_smoke import _old_ready_snapshot_with_immature_buyout
from packages.application import day_publication as pub, day_publication_inputs as bridge
from packages.application import day_publication_readback as reads, metric_day_evidence as ev
from packages.application.calculation_parameters import CalculationParametersBlock
from packages.application.calculation_parameters_v4 import ProxyV4ParametersBlock
from packages.application.cycle_catalog_scopes import build_scopes
from packages.application.day_sources import _seal
from packages.application.ready_publication import readonly
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
from packages.application.sku_catalog import read_catalog_snapshot
from packages.application.web_vitrina_history_compiler import NativeDatedCompiler, digest
from packages.application.web_vitrina_history_store import HistoryStore
from packages.application.web_vitrina_window_read_context import window_read_context
from packages.contracts.sheet_vitrina_v1 import SheetVitrinaV1TemporalSlot

DAY, TODAY, STAMP = metrics.DAY, metrics.TODAY, metrics.FRESH
IDS = [101, 102]
A, B = 'SKU:101|orderCount', 'SKU:102|orderCount'


def synthetic_receipts(runtime, state):
    rules = metrics.directory.day_rules(runtime, state=state, facilities=metrics.FACILITIES)
    context, values = metrics.scenario(rules, IDS)
    receipts = {}
    for source, detail in context['sources'].items():
        columns = {}
        for nm, row in detail['facts'].items():
            for key, fact in row.items():
                if 'value' in fact:
                    columns.setdefault(key, {})[nm] = fact['value']
        receipts[source] = dict(observation(source, IDS, columns), facts=detail['facts'],
            calculations=detail.get('calculations', {}), version=detail['version'], reconciled=detail['reconciled'])
    finance = receipts[ev.FINANCE]
    totals = {ev.STORAGE: 1}
    for key, column in finance['sku_values'].items():
        if key.startswith('fin_'):
            totals[key] = sum(column.values())
            for scope in ('TOTAL', 'GROUP:other'):
                rid = scope + '|total_' + key
                finance['calculations'][rid]['value'] = values[rid] = totals[key]
    finance_proof(finance, totals)
    return receipts, values, context['sizes']


def projection(values):
    result = {}
    for rid, value in values.items():
        scope, key = rid.split('|')
        kind, _, identity = scope.partition(':')
        cell = delivery.number(value, key, kind.lower(), int(identity) if kind == 'SKU' else None)
        cell.fields[11:13] = ['complete', 0]
        if kind != 'TOTAL':
            cell = replace(cell, group_id='group:other')
        result[rid] = asdict(cell)
    return result


class OrderCoverageTests(unittest.TestCase):
    """0309 boundary. Supply its dated verdict without changing the metric evaluator."""
    duo, left, right = 2363599264, 2180551818, 2180606822

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.runtime = SimpleNamespace(db_path=root / 'test.db', runtime_dir=root,
            load_temporal_source_closure_state=lambda **kw: None)
        with closing(sqlite3.connect(self.runtime.db_path)) as conn:
            conn.execute('CREATE TABLE temporal_source_closure_state (state,attempt_count,last_reason,'
                         'last_attempt_at,source_key,target_date,slot_kind)')
        self.now = datetime.fromisoformat(STAMP) + timedelta(minutes=1)

    def example(self, *, inactive=True, ordered=False, present=False, legacy=False, other_field=False, change=None,
                lost_cart=False):
        from packages.application.cycle_catalog_scopes import CycleCatalogScopes
        active = tuple(range(101, 195))
        ids = (*active, self.left, self.right, self.duo)
        received = (*active, self.duo) if present else active
        omitted = set(ids) - set(received)
        states = {n: dict(product_type='other', in_assortment=n != self.duo,
                      assortment_state='included' if n != self.duo else 'excluded') for n in ids}
        roster = CycleCatalogScopes('catalog-97', 'unified', ids, active, {DAY: ids[:-1]},
            (), (), {DAY: states}, {}, tuple(dict(nm_id=n, item_id=str(n)) for n in ids))
        def fact(x):
            return dict(known=True, row_present=x is not None, value=x, business_date=DAY,
                        day_coverage='complete', verified_absence=x is None)
        facts = {n: dict(orders=fact(1 if n in received or ordered and n == self.duo else None)) for n in ids}
        if inactive:
            for n in (self.left, self.right):
                facts[n].update(wb_stock=fact(0), fbs_stock=fact(None))
        scope = roster.day_scope(DAY, facts)
        fields = ('orderCount', 'orderSum')
        columns = {k: {str(n): 1 if k == 'orderCount' else 469 for n in received} for k in fields}
        response = list(received)
        if other_field:
            response.append(self.duo)
            columns['cartCount'] = {str(self.duo): 2}
        raw = dict(observation(ev.ORDERS, list(ids), columns), received_nm_ids=response,
                   missing_nm_ids=sorted(set(ids) - set(response)), version='sha256:' + digest(columns))
        if change:
            raw.update(change)
        normalized = ev._source_receipt(raw)
        proof = SimpleNamespace(day=DAY, sources={ev.ORDERS: normalized}, catalog=set(ids),
            scope_version=scope['scope_version'], order_roster_known=True, original_orders={},
            covered={ev.ORDERS: set(response)}, ordered=set(scope['ordered_nm_ids']),
            members={str(n): 'out' if n == self.duo else 'in' for n in ids},
            activity={n: 'inactive' if inactive and n in (self.left, self.right) else 'unknown' for n in ids},
            projected_zeros={}, issue=lambda key, nm=None: ev._receipt_issue(key, normalized, DAY, set(ids)))
        if not legacy:
            proof.order_omissions = omitted if inactive else {self.duo}
        policies = {k: dict(role='main', levels=dict(SKU=dict(key=k, inputs=[], sources=[ev.ORDERS])))
                    for k in fields}
        context = dict(day=DAY, rules=dict(version='v1', policies=policies), day_scope=scope, fact_nm_ids=list(ids))
        checks, values = {}, {}
        for n in ids:
            for k in fields:
                rid = f'SKU:{n}|{k}'
                values[rid] = columns[k].get(str(n))
                need = n in received or not inactive and n != self.duo
                missing = need and n not in received
                checks[rid] = dict(role='main', sources=[ev.ORDERS], required=need,
                    required_nm_ids=[n] if need else [], received_nm_ids=[n] if n in received else [],
                    completeness_state='partial' if missing else 'complete', missing_sku_count=int(missing),
                    quality_reason='' if need else 'no_order_pair',
                    reasons=[dict(nm_id=n, code='not_covered', source=ev.ORDERS)] if missing else [])
        verdict = dict(coverage_complete=inactive, reasons=[], unknown_scope=False,
                       missing_nm_ids=[] if inactive else [self.left, self.right])
        common = {}
        if lost_cart:
            policies['cartCount'] = dict(role='main', levels=dict(
                SKU=dict(key='cartCount', inputs=[], sources=[ev.ORDERS])))
            proof.fact = lambda *args: {}
            for n in ids:
                rid = f'SKU:{n}|cartCount'
                values[rid] = 2 if n in received else None
                checks[rid] = dict(checks[f'SKU:{n}|orderCount'])
            # The 101 cart is displayed from the preceding Ready. Its field
            # is missing on this receipt, independent of the three blanks.
            checks['SKU:101|cartCount'].update(completeness_state='partial', received_nm_ids=[],
                missing_sku_count=1, reasons=[dict(nm_id=101, source=ev.ORDERS, code='fact_missing')])
            verdict.update(coverage_complete=False, missing_nm_ids=[101])
            common['retained_sources'] = {ev.ORDERS: dict(reason='observation_missing')}
        decision = dict(cells=checks, parts={'main': verdict})
        with readonly(self.runtime.db_path) as conn, patch.object(bridge, '_rules', return_value=policies), \
                patch.object(bridge, '_pins', return_value='fixed'):
            data = bridge._part(conn, self.runtime, context, proof, {ev.ORDERS: raw}, decision,
                                projection(values), 'main', self.now, common)
        data['sources'] = {k: pub.Source(**v) for k, v in data['sources'].items()}
        data['cells'] = {k: pub.Cell(**v) for k, v in data['cells'].items()}
        return pub.DayInputs(scopes=roster, **data)

    def service(self):
        # Recreate on each call to exercise persisted decisions after restart.
        return pub.DayPublication(self.runtime, self.runtime.runtime_dir / 'history',
            now=lambda: self.now, read_inputs=lambda *args: self.current)

    def observe(self, op):
        return self.service().observe(DAY, 'main', operation_id=op, planned_at=STAMP,
                                      started_at=self.now.isoformat())

    def test_only_qualified_pair_leaves_retry_and_receipts_keep_actual_ids(self):
        self.current = self.example(inactive=False)
        first = self.observe('partial')
        source = first['accepted']['sources'][ev.ORDERS]
        self.assertEqual((len(source['requested'][1:]), len(source['received'][1:])), (97, 94))
        self.assertEqual(set(first['accepted']['evidence']['order_omissions']), {str(self.duo)})
        retry, = self.service().due(DAY, 'main')
        self.assertEqual(retry['missing'], [f'sku:{self.left}', f'sku:{self.right}'])
        self.assertEqual(retry['coverage'], source['requested'])
        self.current = self.example()
        self.now += timedelta(minutes=1)
        self.assertEqual(self.observe('partial'), first)
        qualified = self.observe('qualified')['accepted']
        self.assertFalse(qualified['reason'])
        self.assertFalse(qualified['gaps'])
        self.assertEqual(qualified['sources'][ev.ORDERS], source)
        self.assertEqual(len(qualified['evidence']['order_omissions']), 3)
        self.assertEqual(self.service().due(DAY, 'main')[0]['action'], 'verify')
        self.assertIsNone(pub.committed_result(self.runtime, DAY, 'main')['confirmation'])

    def test_actual_order_stays_and_late_blank_cannot_erase_it(self):
        from packages.application.day_publication_protection import preserve_source
        self.current = self.example(present=True)
        first = self.observe('real')
        real = first['accepted']
        rid = f'SKU:{self.duo}|orderSum'
        self.assertFalse(real['reason'])
        self.assertEqual(real['cells'][rid]['fields'][0], 469)
        self.assertNotIn(str(self.duo), real['evidence']['order_omissions'])
        # The process stopped before publishing Ready. A later otherwise
        # admissible blank pair cannot erase either operand or suppress repair.
        self.now += timedelta(minutes=1)
        self.current = self.example()
        later = self.observe('blank')
        self.assertEqual(later['accepted']['reason'], 'accepted_value_missing')
        self.assertEqual(later['retained'], first['retained'])
        self.assertNotIn(rid, later['accepted']['cells'])
        retry, = self.service().due(DAY, 'main')
        self.assertEqual(retry['missing'], ['sku:' + str(self.duo)])
        self.assertNotIn(str(self.duo), later['accepted']['evidence']['order_omissions'])
        with readonly(self.runtime.db_path) as conn:
            self.assertFalse(preserve_source(conn, DAY, ev.ORDERS))
        self.now += timedelta(minutes=1)
        self.current = self.example(present=True)
        restored = self.observe('restored')
        self.assertEqual(restored['accepted']['cells'][rid]['fields'][0], 469)
        self.assertEqual(self.service().due(DAY, 'main')[0]['action'], 'verify')

    def test_row_received_for_a_different_field_cannot_override_earlier_orders(self):
        self.current = self.example(present=True)
        real = self.observe('real')
        self.now += timedelta(minutes=1)
        self.current = self.example(other_field=True)
        later = self.observe('cart_only')
        self.assertIn(f'sku:{self.duo}', later['accepted']['sources'][ev.ORDERS]['received'])
        self.assertEqual(later['retained'], real['retained'])
        retry, = self.service().due(DAY, 'main')
        self.assertEqual(retry['missing'], [f'sku:{self.duo}'])

    def test_without_matching_evidence_the_source_stays_incomplete(self):
        cases = [self.example(legacy=True), self.example(ordered=True)]
        for change in (dict(response_complete=False), dict(fresh=False), dict(missing_nm_ids=[]),
                       dict(source_as_of_date=TODAY), dict(unpaired_order_ids=[self.duo])):
            cases.append(self.example(change=change))
        original = self.example()
        for change in (dict(version='foreign'), dict(day=TODAY), dict(scope_version='old')):
            altered = self.example()
            altered.evidence['order_omissions'][str(self.duo)].update(change)
            cases.append(altered)
        cases.append(replace(original, allowed_blanks={k: v for k, v in original.allowed_blanks.items()
                                                      if k != f'SKU:{self.duo}|orderSum'}))
        for candidate in cases:
            accepted = pub._assessment(candidate)
            self.assertIn('sku:' + str(self.duo), accepted['gaps'][ev.ORDERS]['missing'])
            self.assertNotIn('sku:' + str(self.duo), accepted['sources'][ev.ORDERS]['received'])

    def test_retained_cart_retries_only_the_gap_without_excusing_a_prior_order(self):
        self.current = self.example(lost_cart=True)
        first = self.observe('retained')
        accepted = first['accepted']
        self.assertEqual(accepted['gaps'][ev.ORDERS]['missing'], ['sku:101'])
        self.assertEqual(accepted['evidence']['missing_funnel_fields'], {'101': ['cartCount']})
        self.assertEqual(len(accepted['evidence']['order_omissions']), 3)
        self.assertEqual(len(accepted['sources'][ev.ORDERS]['received'][1:]), 94)
        self.assertFalse(accepted['cells'])
        self.assertEqual(self.observe('retained'), first)
        self.assertEqual(self.service().due(DAY, 'main')[0]['missing'], ['sku:101'])
        self.assertIsNone(pub.committed_result(self.runtime, DAY, 'main')['confirmation'])
        self.current = self.example(present=True)
        self.now += timedelta(minutes=1)
        good = self.observe('order')
        self.assertFalse(good['accepted']['reason'])
        self.current = self.example(lost_cart=True)
        self.now += timedelta(minutes=1)
        later = self.observe('retry')
        self.assertEqual(later['retained'], good['retained'])
        self.assertEqual(self.service().due(DAY, 'main')[0]['missing'], ['sku:101', f'sku:{self.duo}'])
        self.assertNotIn(str(self.duo), later['accepted']['evidence']['order_omissions'])
        self.assertEqual(later['retained'][f'SKU:{self.duo}|orderSum']['cell']['fields'][0], 469)
        self.assertIsNone(pub.committed_result(self.runtime, DAY, 'main')['confirmation'])


class BridgeTests(unittest.TestCase):
    def setUp(self):
        mode = patch.dict(os.environ, WBC_SKU_CATALOG_CYCLE_MODE='shadow')
        mode.start()
        self.addCleanup(mode.stop)
        self.directory = metrics.directory_fixture.Directory()
        self.directory.setUp()
        self.addCleanup(self.directory.doCleanups)
        self.runtime = self.directory.rt
        self.state = self.runtime.load_current_state()
        self.now = datetime.fromisoformat(STAMP) + timedelta(minutes=1)
        self.history = HistoryStore(self.runtime.runtime_dir / 'history')
        self.start()
        self.receipts, self.values, self.sizes = synthetic_receipts(self.runtime, self.state)
        self.execute_sql('''INSERT INTO sheet_vitrina_v1_sku_groups(group_key,label,created_at,updated_at)
                            VALUES('other','Other',?,?)''', (STAMP, STAMP))
        for nm in IDS:
            self.add(nm)

    def start(self):
        self.provider = bridge.DayPublicationInputs(self.runtime, now=lambda: self.now)
        self.service = pub.DayPublication(self.runtime, self.history.root, now=lambda: self.now,
                                          read_inputs=self.provider)

    def execute_sql(self, sql, params=()):
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            conn.execute(sql, params)

    def add(self, nm):
        self.execute_sql('''INSERT INTO sheet_vitrina_v1_nomenclature_items
            (item_id,nm_id,is_active,nomenclature_name,product_type,match_key,aliases_json,
             created_at,updated_at,catalog_settings_json) VALUES(?,?,1,?,'other',?,'[]',?,?,?)''',
            (str(nm), nm, str(nm), str(nm), STAMP, STAMP, json.dumps(dict(
                assortment_history=[dict(effective_date=DAY, in_assortment=True)]))))

    def plan(self):
        with readonly(self.runtime.db_path) as conn:
            scopes = build_scopes(read_catalog_snapshot(conn), legacy_config=(), registry_config=(),
                dates=[DAY], mode=os.environ['WBC_SKU_CATALOG_CYCLE_MODE'])
        facts = {nm: dict(orders=dict(known=True, row_present=True, value=1)) for nm in IDS}
        public = scopes.public({DAY: facts})
        public['stock_request_by_date'] = {DAY: dict(facility_ids=metrics.FACILITIES, sizes_by_nm_id=self.sizes)}
        shadow = dict(by_date={DAY: {str(nm): dict(observations=row) for nm, row in facts.items()}})
        meta = dict(sku_catalog_scopes=public, day_sources_v1={DAY: self.receipts},
                    refresh_diagnostics=dict(sku_catalog_completeness_shadow=shadow))
        seed = _old_ready_snapshot_with_immature_buyout(first_nm_id=101, second_nm_id=102)
        rows = [[rid, rid, value] for rid, value in self.values.items() if not rid.startswith('GROUP:')]
        sheet = replace(seed.sheets[0], header=['label', 'key', DAY], rows=rows, row_count=len(rows),
                        column_count=3, write_rect=f'A1:C{len(rows)+1}')
        plan = replace(seed, as_of_date=DAY, date_columns=[DAY], sheets=[sheet, seed.sheets[1]],
            temporal_slots=[SheetVitrinaV1TemporalSlot('yesterday_closed', DAY, DAY)], metadata=meta)
        return ev.finalize_day_coverage(plan, runtime=self.runtime, state=self.state, scopes=scopes,
                                        day=DAY, current_date=TODAY, statuses=[])

    def prepared(self, plan=None):
        with patch.object(bridge, '_project', return_value=projection(self.values)):
            return self.provider.prepare(plan or self.plan(), self.state, STAMP)

    def observe(self, part='main', plan=None, operation='original'):
        return self.service.observe(DAY, part, operation_id=operation, started_at=self.now.isoformat(),
                                    planned_at=STAMP, prepared=self.prepared(plan))

    def test_restart_and_final_binding(self):
        entry = RegistryUploadHttpEntrypoint(self.runtime.runtime_dir, runtime=self.runtime, now_factory=lambda: self.now)
        self.assertIsInstance(entry.day_publication_inputs, bridge.DayPublicationInputs)
        config = SimpleNamespace(candidate_root=self.runtime.runtime_dir)
        receipt = dict(business_date=TODAY, slot_utc=STAMP, started_at=STAMP, cycle_id='original')
        plan = self.plan()
        early = pub.cycle_evidence(entry, receipt, config, ready_id='first')
        self.assertEqual(early['main']['reason'], 'day_inputs_pending')
        self.assertIsNone(pub.status(self.runtime, DAY, 'main'))
        with pub.reserve_ready(DAY, 'first', entry, receipt, config), patch.object(
                bridge, '_project', return_value=projection(self.values)):
            bound = pub.finish_candidate(plan, self.state, STAMP)
        self.start()
        for part in pub.PARTS:
            body = pub.status(self.runtime, DAY, part)
            self.assertTrue(body, receipt)
            proof = body['accepted']
            self.assertFalse(proof['reason'], (proof['gaps'], proof['evidence']))
            self.assertEqual(body['pending']['operation_id'], 'first')
            self.assertEqual(self.service.due(DAY, part)[0]['action'], 'readback')
            with readonly(self.runtime.db_path) as conn:
                restored = self.provider.candidate(conn, DAY, part)
                self.assertEqual(restored.metadata['day_publication'], bound.metadata['day_publication'])
                self.assertEqual(restored.sheets, bound.sheets)
                self.assertEqual(pub._assessment(self.provider(conn, DAY, part))['revision'], proof['revision'])
        coverage = pub.status(self.runtime, DAY, 'main')['accepted']
        for rid in (A, B, 'TOTAL|total_orderCount', 'GROUP:other|total_orderCount'):
            self.assertIn(rid, coverage['cells'])
        self.assertNotIn('TOTAL|buyoutPercent', coverage['required'])
        self.assertNotIn(ev.FINANCE, coverage['sources'])

    def test_retained_search_is_not_a_new_confirmation_or_an_extra_fetch(self):
        from packages.application.day_publication_retention import RETAINED
        initial = self.observe()['accepted']
        self.now += timedelta(minutes=1)
        candidate = self.plan()
        marker = {DAY: {ev.SEARCH: {'reason': 'report_incomplete'}}}
        candidate = replace(candidate, metadata={**candidate.metadata, RETAINED: marker})
        main = self.observe('main', candidate, 'retry')
        finance = self.observe('finance', candidate, 'retry')
        self.start()
        for part, body in (('main', main), ('finance', finance)):
            self.assertEqual(pub.status(self.runtime, DAY, part), body)
            with readonly(self.runtime.db_path) as conn:
                rebuilt = self.provider.candidate(conn, DAY, part)
                self.assertEqual(rebuilt.metadata[RETAINED], marker)
        accepted = main['accepted']
        self.assertEqual(accepted['reason'], 'publication_retained')
        self.assertEqual(set(accepted['cells']), {rid for rid in initial['cells']
                         if ev.SEARCH not in initial['required'][rid]})
        self.assertFalse(accepted['gaps'])
        self.assertEqual(self.service.due(DAY, 'main'), [])
        self.assertIsNone(pub.committed_result(self.runtime, DAY, 'main')['confirmation'])
        self.assertFalse(finance['accepted']['reason'])
        self.assertNotIn('retained_sources', finance['accepted']['evidence'])
        self.now += timedelta(minutes=1)
        recovered = self.observe(operation='recovered')['accepted']
        self.assertFalse(recovered['reason'])
        self.assertEqual(recovered['cells'], initial['cells'])

    def test_missing_sources_and_exhaustion(self):
        self.execute_sql('''INSERT INTO temporal_source_closure_state
            (source_key,target_date,slot_kind,state,attempt_count,last_reason)
            VALUES(?,?,'yesterday_closed','closure_exhausted',5,'fixture_exhausted')''', (ev.ORDERS, DAY))
        for key in (ev.ORDERS, ev.SELLER, ev.PRICE):
            del self.receipts[key]
        body = self.observe()
        gaps = body['accepted']['gaps']
        self.assertEqual(gaps[ev.ORDERS]['state'], 'exhausted')
        self.assertEqual(gaps[ev.ORDERS]['attempts'], 5)
        self.assertEqual(gaps[ev.PRICE]['state'], 'unrecoverable')
        self.assertTrue(body['accepted']['evidence']['reason_count'])
        self.start()
        self.assertEqual([a['source_key'] for a in self.service.due(DAY, 'main')], [ev.SELLER])
        self.assertFalse(self.observe('finance')['accepted']['reason'])

    def test_missing_finance_escalates_only_for_exhausted_matching_slot(self):
        receipt = self.receipts.pop(ev.FINANCE)
        self.execute_sql("""INSERT INTO temporal_source_closure_state
            (source_key,target_date,slot_kind,state,attempt_count,last_reason,last_attempt_at)
            VALUES(?,?,'yesterday_closed','closure_exhausted',6,'no_more_attempts',?)""",
            (ev.FINANCE, TODAY, STAMP))
        self.assertNotIn(self.observe('finance')['reason'], pub.FINANCE_CRITICAL)
        self.execute_sql('UPDATE temporal_source_closure_state SET target_date=?', (DAY,))
        self.now += timedelta(minutes=1)
        critical = self.observe('finance', operation='stopped')
        self.assertEqual(critical['reason'], 'finance_critical_failure')
        self.assertFalse(self.service.due(DAY, 'finance'))
        self.start()
        self.now += timedelta(minutes=1)
        self.receipts[ev.FINANCE] = receipt
        self.assertFalse(self.observe('finance', operation='complete')['accepted']['reason'])

    def test_wrong_date_late_change_and_partial_calculation(self):
        with self.assertRaises(pub.DayChanged):
            self.provider.prepare(replace(self.plan(), as_of_date=TODAY), self.state, STAMP)
        plan = self.plan()
        plan.metadata['day_sources_v1'][DAY][ev.ORDERS]['version'] = 'changed-after-freeze'
        body = self.observe(plan=plan)
        self.assertEqual(body['accepted']['gaps'][ev.ORDERS]['reason'], 'version_conflict')
        self.assertFalse(body.get('confirmed_at'))
        del self.values['GROUP:other|total_orderCount']
        self.now += timedelta(minutes=1)
        body = self.observe(operation='missing-group')
        self.assertTrue(body['accepted']['reason'])
        self.assertNotIn('GROUP:other|total_orderCount', body['accepted']['cells'])
        self.assertIn(A, body['accepted']['cells'])

    def test_qualified_dash_and_finance_failure(self):
        key = 'SKU:101|ads_bid_search'
        self.receipts['ads_bids']['facts']['101']['ads_bid_search'] = dict(campaign=False)
        del self.receipts['ads_bids']['sku_values']['ads_bid_search']['101']
        self.values[key] = None
        self.receipts[ev.FINANCE]['pagination']['complete'] = False
        body = self.observe()
        self.assertFalse(body['accepted']['reason'], body['accepted']['evidence'])
        self.assertTrue(body['accepted']['allowed_blanks'][key])
        self.assertIsNone(body['accepted']['cells'][key]['fields'][0])
        self.assertEqual(self.observe('finance')['reason'], 'finance_unreconciled')

    def test_registry_rule_and_new_fact_invalidate_stale_pin(self):
        body = self.observe()
        self.start()
        self.execute_sql("UPDATE sheet_vitrina_v1_nomenclature_items SET comment='display'")
        with readonly(self.runtime.db_path) as conn:
            self.assertEqual(pub._assessment(self.provider(conn, DAY, 'main'))['revision'],
                             body['accepted']['revision'])
        self.directory.send(action='rule', ids=[self.directory.ids[0]], value='stock')
        with readonly(self.runtime.db_path) as conn, self.assertRaisesRegex(pub.DayChanged, 'day_rules_changed'):
            self.provider(conn, DAY, 'main')
        self.directory.send(action='rule', ids=[self.directory.ids[0]], value='')
        self.add(103)
        with readonly(self.runtime.db_path) as conn, self.assertRaisesRegex(pub.DayChanged, 'day_catalog_changed'):
            self.provider(conn, DAY, 'main')

    def test_missing_funnel_field_does_not_turn_a_received_sku_into_an_absent_row(self):
        report = self.receipts[ev.ORDERS]
        del report['facts']['101']['cartCount']
        del report['sku_values']['cartCount']['101']
        self.values['SKU:101|cartCount'] = None
        accepted = self.observe()['accepted']
        self.assertEqual(accepted['sources'][ev.ORDERS]['received'][1:], ['sku:101', 'sku:102'])
        self.assertEqual(report['received_nm_ids'], IDS)
        self.assertEqual(accepted['evidence']['missing_funnel_fields'], {'101': ['cartCount']})
        self.assertEqual(accepted['gaps'][ev.ORDERS]['reason'], 'fact_missing')
        retry, = self.service.due(DAY, 'main')
        self.assertEqual(retry['source_key'], ev.ORDERS)
        self.assertEqual(retry['missing'], ['sku:101'])

    def test_report_with_missing_field_queues_only_that_source(self):
        del self.receipts[ev.SELLER]['facts']['101']['view_count']
        del self.receipts[ev.SELLER]['sku_values']['view_count']['101']
        self.values['SKU:101|view_count'] = None
        result = self.observe()
        self.assertEqual(result['accepted']['gaps'][ev.SELLER]['reason'], 'fact_missing')
        action, = self.service.due(DAY, 'main')
        self.assertEqual(action['source_key'], ev.SELLER)
        self.assertIn('sku:101', action['missing'])
        self.assertNotIn('sku:102', action['missing'])

    def test_only_bound_finance_discrepancy_or_explicit_critical_failure(self):
        report = self.receipts[ev.FINANCE]
        report.update(response_complete=False, reconciled=False, observation_version='original',
                      reason='finance_amount_mismatch')
        _seal(report)
        self.assertEqual(self.observe('finance')['reason'], 'finance_amount_mismatch')
        self.now += timedelta(minutes=1)
        plan = self.plan()
        plan.metadata['metric_completeness_by_date'][DAY]['sources'][ev.FINANCE]['pagination']['complete'] = False
        self.assertEqual(self.observe('finance', plan=plan, operation='page')['reason'], 'finance_unreconciled')
        self.now += timedelta(minutes=1)
        report['version'] = 'invalid'
        self.assertEqual(self.observe('finance', operation='wrong-version')['reason'], 'finance_unreconciled')
        self.now += timedelta(minutes=1)
        report.update(reason='finance_critical_failure')
        _seal(report)
        self.assertEqual(self.observe('finance', operation='critical')['reason'], 'finance_critical_failure')
        self.now += timedelta(minutes=1)
        plan = self.plan()
        plan.metadata['metric_completeness_by_date'][DAY]['sources'][ev.FINANCE]['version'] = 'older'
        self.assertEqual(self.observe('finance', plan=plan, operation='stale')['reason'], 'finance_unreconciled')

    def position_plan(self, weights, version, *, search=True, orders=True, positions=(10, 30)):
        def report(source, columns):
            measures = {k: {str(n): v for n, v in zip(IDS, col)} for k, col in columns.items()}
            return dict(observation(source, IDS, measures), source_observed_at=self.now.isoformat(), version=version)
        amounts = [weights[0] * 100, weights[1] * 200]
        self.receipts = {}
        self.values = {}
        for source, valid, columns in (
                (ev.ORDERS, orders, dict(orderCount=weights, orderSum=amounts)),
                (ev.SEARCH, search, dict(position_avg=positions))):
            if valid:
                self.receipts[source] = report(source, columns)
            for key, col in columns.items():
                for n, value in zip(IDS, col):
                    self.values[f'SKU:{n}|{key}'] = value if valid else ''
        self.values.update({'TOTAL|total_orderCount': sum(weights) if orders else '',
            'TOTAL|total_orderSum': sum(amounts) if orders else '', 'TOTAL|avg_position_avg': 20 if search else ''})
        return self.plan()

    @patch.dict(os.environ, WBC_SKU_CATALOG_CYCLE_MODE='unified')
    def test_native_weighted_positions_use_one_ready_across_retry_and_history(self):
        from datetime import timezone
        from packages.application.day_publication_protection import preserve_ready
        from packages.application.day_publication_retention import RETAINED, protect_rolling, ready_evidence
        from packages.application.owned_history_native_ack import _object
        CalculationParametersBlock(runtime=self.runtime)
        ProxyV4ParametersBlock(runtime=self.runtime)
        keys = ('TOTAL|weighted_search_position', 'GROUP:other|weighted_search_position')
        old = None
        for step, wanted in enumerate((15, 15, 15, 25)):
            retry = step in (1, 2)
            weights = [1, 3] if step else [3, 1]
            plan = self.position_plan(weights, str(step), search=not retry)
            expected = self.runtime.prepare_sheet_vitrina_ready_publication(
                bundle_version=self.state.bundle_version, as_of_date=DAY)
            with readonly(self.runtime.db_path) as conn:
                candidate = preserve_ready(conn, expected, plan, sealed_only=True)
            with window_read_context(self.runtime.db_path, runtime_dir=self.runtime.runtime_dir):
                rows = bridge._project(self.runtime, candidate, self.state, STAMP, self.now)
            self.assertEqual([rows[k]['fields'][0] for k in keys], [wanted, wanted])
            if retry:
                self.assertEqual(candidate.metadata[RETAINED][DAY][ev.SEARCH]['reason'], 'report_incomplete')
                prepared = self.provider.prepare(candidate, self.state, STAMP)
                status = self.service.observe(DAY, 'main', operation_id=f'failed-{step}', planned_at=STAMP,
                    started_at=self.now.isoformat(), prepared=prepared)['accepted']
                self.assertIn(ev.SEARCH, status['gaps'])
                self.assertFalse(status['cells'].keys() & set(keys))
                self.assertIsNone(pub.committed_result(self.runtime, DAY, 'main')['confirmation'])
                for key in keys:
                    self.assertEqual(rows[key]['fields'][5], 'unconfirmed')
                    self.assertNotEqual(rows[key]['fields'][11], 'complete')
            else:
                self.assertNotIn(RETAINED, candidate.metadata)
            save_ready_fixture(self.runtime, current_state=self.state, plan=plan, expected=expected,
                               refreshed_at=self.now.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'))
            issues, reports = ready_evidence(self.runtime, DAY, (self.state.bundle_version, DAY))
            with window_read_context(self.runtime.db_path, runtime_dir=self.runtime.runtime_dir):
                reader = NativeDatedCompiler(self.runtime, self.now, DAY, DAY, group_blocks=True)
                unit = reader.compile(DAY)
                self.assertEqual([unit['cells'][k][0] for k in keys], [wanted, wanted])
                unit = protect_rolling(self.history, old, unit, business_day=TODAY, deadline=None,
                                       issues=issues, reports=reports)
                vector = dict(coverage='complete_live_native_v1', epoch='context', dates={DAY: digest([DAY, step])})
                self.history.update(vector=vector, catalog=reader.catalog, compile_day=lambda day: unit,
                                    revalidate=lambda: vector, business_date=TODAY)
            self.history = HistoryStore(self.history.root)
            old = self.history.edition()
            stored = _object(self.history, DAY, old['days'][DAY], self.history.day_catalogs(old)[DAY], float('inf'))
            for key in keys:
                self.assertEqual(stored['cells'][key][0], wanted)
                if retry:
                    self.assertEqual(stored['publication_retention']['reasons'][key], 'report_incomplete')
            for rid, number in ((A, weights[0]), (B, weights[1]), ('TOTAL|total_orderSum', 700 if step else 500)):
                self.assertEqual((rows[rid]['fields'][0], stored['cells'][rid][0]), (number, number))
            self.now += timedelta(hours=3)
            self.start()

    @patch.dict(os.environ, WBC_SKU_CATALOG_CYCLE_MODE='unified')
    def test_weighted_position_refuses_unknown_previous_pair_and_changed_roster(self):
        from packages.application.day_publication_protection import preserve_ready
        from packages.application.ready_publication import ExpectedReady
        CalculationParametersBlock(runtime=self.runtime)
        ProxyV4ParametersBlock(runtime=self.runtime)
        old = self.position_plan([3, 1], 'first')
        self.now += timedelta(hours=3)
        for missing, moved in ((True, False), (False, True), (False, False)):
            previous = asdict(old)
            if missing:
                del previous['metadata']['day_sources_v1'][DAY][ev.ORDERS]
            if moved:
                previous['metadata']['sku_catalog_scopes']['group_membership_by_date'][DAY]['101'] = 'moved'
            # Also cover the reverse failure, new search with missing orders.
            incoming = self.position_plan([1, 3], 'next', search=not (missing or moved), orders=missing or moved,
                                          positions=(30, 10))
            expected = ExpectedReady('bundle', DAY, json.dumps(previous))
            with readonly(self.runtime.db_path) as conn:
                candidate = preserve_ready(conn, expected, incoming, sealed_only=True)
            with window_read_context(self.runtime.db_path, runtime_dir=self.runtime.runtime_dir):
                rows = bridge._project(self.runtime, candidate, self.state, STAMP, self.now)
            for scope in ('TOTAL', 'GROUP:other'):
                value = rows[scope + '|weighted_search_position']['fields'][0]
                if missing or moved and scope != 'TOTAL':
                    self.assertIn(value, ('', None))
                else:
                    self.assertEqual(value, 15)

    @patch.dict(os.environ, WBC_SKU_CATALOG_CYCLE_MODE='unified')
    def test_retained_mean_allows_marker_removal_without_a_new_mean_calculation(self):
        from datetime import timezone
        from packages.application.day_publication_protection import check_ready, preserve_ready
        from packages.application.ready_publication import ReadyPublicationConflict
        from packages.application.web_vitrina_weighted_position import ANCHOR, RETAINED_POSITION
        CalculationParametersBlock(runtime=self.runtime)
        ProxyV4ParametersBlock(runtime=self.runtime)
        self.values = dict(sorted(self.values.items(), key=lambda item: item[0].endswith('|ctr')))
        report = self.receipts[ev.SEARCH]
        for stage in ('initial', 'failure', 'no_mean', 'complete'):
            self.receipts[ev.SEARCH] = report
            if stage == 'failure':
                self.receipts.pop(ev.SEARCH)
            if stage == 'no_mean':
                self.receipts[ev.SEARCH] = dict(report, calculations={
                    k: v for k, v in report['calculations'].items() if k != ANCHOR})
            plan = self.plan()
            expected = self.runtime.prepare_sheet_vitrina_ready_publication(
                bundle_version=self.state.bundle_version, as_of_date=DAY)
            with readonly(self.runtime.db_path) as conn:
                candidate = preserve_ready(conn, expected, plan, sealed_only=True)
            body = self.observe(plan=candidate, operation=stage)
            self.assertIn(ANCHOR, body['retained'])
            if stage in ('failure', 'no_mean'):
                self.assertNotIn(ANCHOR, body['accepted']['cells'])
                with readonly(self.runtime.db_path) as conn:
                    protected = asdict(preserve_ready(conn, expected, candidate))
                    info = protected['metadata']['server_cell_presentation'][ANCHOR][DAY]
                    self.assertEqual(RETAINED_POSITION in info, stage == 'failure')
                    if stage == 'failure':
                        info[RETAINED_POSITION]['pairs']['101'][1] = 700
                    else:
                        info['state'] = 'forged'
                    with self.assertRaises(ReadyPublicationConflict):
                        check_ready(conn, DAY, json.dumps(protected), expected.plan_json)
            save_ready_fixture(self.runtime, current_state=self.state, plan=plan, expected=expected,
                               refreshed_at=self.now.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'))
            self.now += timedelta(hours=3)
            self.start()
        self.assertFalse(body['accepted']['reason'])

    @patch.dict(os.environ, WBC_SKU_CATALOG_CYCLE_MODE='unified')
    def test_older_search_cannot_relabel_equal_retained_position_as_new(self):
        from packages.application.day_publication_protection import preserve_ready
        from packages.application.ready_publication import ExpectedReady
        from packages.application.day_publication_retention import RETAINED
        CalculationParametersBlock(runtime=self.runtime)
        ProxyV4ParametersBlock(runtime=self.runtime)
        self.values = dict(sorted(self.values.items(), key=lambda item: item[0].endswith('|ctr')))
        prior = asdict(self.plan())
        prior['metadata']['day_sources_v1'][DAY][ev.SEARCH]['source_observed_at'] = self.now.isoformat()
        self.now += timedelta(hours=3)
        expected = ExpectedReady('bundle', DAY, json.dumps(prior))
        with readonly(self.runtime.db_path) as conn:
            candidate = preserve_ready(conn, expected, self.plan(), sealed_only=True)
        self.assertEqual(candidate.metadata[RETAINED][DAY][ev.SEARCH]['reason'], 'report_older')
        with window_read_context(self.runtime.db_path, runtime_dir=self.runtime.runtime_dir):
            rows = bridge._project(self.runtime, candidate, self.state, STAMP, self.now)
        for rid in ('TOTAL|weighted_search_position', 'GROUP:other|weighted_search_position'):
            fields = rows[rid]['fields']
            self.assertEqual(fields[0], 1)
            self.assertEqual(fields[5:7], ['unconfirmed', 'warning'])
            self.assertIn(DAY, fields[7])
            self.assertEqual(fields[8], 'stale')
            self.assertNotIn('Проверены все', fields[10])
        prepared = self.provider.prepare(candidate, self.state, STAMP)
        body = self.service.observe(DAY, 'main', operation_id='older', planned_at=STAMP,
                                    started_at=self.now.isoformat(), prepared=prepared)
        self.assertTrue(body['accepted']['reason'])
        self.assertNotIn('TOTAL|weighted_search_position', body['accepted']['cells'])
        self.assertIsNone(pub.committed_result(self.runtime, DAY, 'main')['confirmation'])

    @patch.dict(os.environ, WBC_SKU_CATALOG_CYCLE_MODE='unified')
    def test_real_candidate_projection_reads_pending_plan_without_writing_ready(self):
        CalculationParametersBlock(runtime=self.runtime)
        ProxyV4ParametersBlock(runtime=self.runtime)
        self.values = {A: 3, B: 5, 'TOTAL|total_orderCount': 8}
        plan = self.plan()
        with window_read_context(self.runtime.db_path, runtime_dir=self.runtime.runtime_dir):
            result = bridge._project(self.runtime, plan, self.state, STAMP, self.now)
        self.assertEqual([result[rid]['fields'][0] for rid in (A, B, 'TOTAL|total_orderCount')], [3, 5, 8])
        self.assertEqual(self.runtime.list_sheet_vitrina_ready_snapshot_dates_any_bundle(), [])

    @patch.dict(os.environ, WBC_SKU_CATALOG_CYCLE_MODE='unified')
    def test_gap_keeps_last_value_then_accepts_fresh_zero(self):
        from datetime import timezone
        CalculationParametersBlock(runtime=self.runtime)
        ProxyV4ParametersBlock(runtime=self.runtime)
        self.values = dict(sorted(self.values.items(), key=lambda p: p[0].endswith('|ctr')))
        del self.receipts[ev.FINANCE]
        entry = SimpleNamespace(day_publication_inputs=self.provider, runtime=self.runtime,
                                now_factory=lambda: self.now)
        config = SimpleNamespace(candidate_root=self.runtime.runtime_dir, fingerprint=lambda: 'bound')
        seller = self.receipts[ev.SELLER]
        rid = 'SKU:101|view_count'
        initial = self.now

        def renew(item):
            if isinstance(item, dict):
                if ev.SELLER in item.get('source_versions', {}):
                    item['source_versions'][ev.SELLER] = 'fixture-2'
                for value in item.values():
                    renew(value)
            elif isinstance(item, list):
                for value in item:
                    renew(value)

        for index, (value, retained) in enumerate(((1, 1), (None, 1), (0, 0), (0, 0))):
            self.now = initial + timedelta(hours=3 * index)
            self.values[rid] = value
            if value is None:
                del seller['facts']['101']['view_count']
                del seller['sku_values']['view_count']['101']
            elif index == 2:
                seller['facts']['101']['view_count'] = dict(value=0, origin='observed')
                seller['sku_values']['view_count']['101'] = 0
                seller.update(source_observed_at=self.now.isoformat(), version='fixture-2')
                renew(self.receipts)
            owner = 'abcd'[index] * 32
            receipt = dict(business_date=TODAY, slot_utc=self.now.isoformat(), started_at=self.now.isoformat(),
                           cycle_id=owner, history_config_fingerprint='bound')
            with pub.reserve_ready(DAY, owner, entry, receipt, config):
                save_ready_fixture(self.runtime, current_state=self.state, plan=self.plan(),
                    refreshed_at=self.now.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
            row = pub.status(self.runtime, DAY, 'main')
            self.assertFalse(row.get('confirmed_at'))
            self.assertEqual(row['retained'][rid]['cell']['fields'][0], retained)
            self.assertEqual(row['accepted']['cells'].get(rid, {}).get('fields', [None])[0], value)
            self.assertEqual(ev.SELLER in row['accepted']['gaps'], value is None)
            sheet = self.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=DAY).sheets[0]
            self.assertEqual(next(r[sheet.header.index(DAY)] for r in sheet.rows if r[1] == rid), retained)
            with readonly(self.runtime.db_path) as conn:
                self.assertEqual(conn.execute(
                    'SELECT state FROM sheet_vitrina_v1_ready_publications WHERE operation_id=?',
                    (owner,)).fetchone()[0], 'complete')

    @patch.dict(os.environ, WBC_SKU_CATALOG_CYCLE_MODE='unified')
    def test_real_writer_binds_only_after_materialization(self):
        CalculationParametersBlock(runtime=self.runtime)
        ProxyV4ParametersBlock(runtime=self.runtime)
        self.values = {rid: v for rid, v in self.values.items() if '|fin_' in rid or '|total_fin_' in rid}
        entry = SimpleNamespace(day_publication_inputs=self.provider, runtime=self.runtime,
                                now_factory=lambda: self.now)
        config = SimpleNamespace(candidate_root=self.runtime.runtime_dir)
        receipt = dict(business_date=TODAY, slot_utc=STAMP, started_at=STAMP, cycle_id='original')
        with pub.reserve_ready(DAY, 'first', entry, receipt, config):
            saved = save_ready_fixture(self.runtime, current_state=self.state, plan=self.plan(),
                                       refreshed_at=TODAY + 'T01:02:00Z')
        self.assertEqual(saved.publication_operation_id, 'first')
        self.start()
        bound = self.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=DAY)
        self.assertEqual(bound.metadata['day_publication']['parts'],
                         {k: v['revision'] for k, v in receipt['day_publication'].items()})
        self.assertEqual(self.service.due(DAY, 'finance')[0]['operation']['operation_id'], 'first')
        self.assertTrue(pub.status(self.runtime, DAY, 'main')['accepted']['reason'])
        self.assertIsNone(pub.status(self.runtime, DAY, 'main').get('pending'))

    @patch.dict(os.environ, WBC_SKU_CATALOG_CYCLE_MODE='unified')
    def test_real_finance_projection_rechecks_sources_after_staging_and_seals(self):
        # Synthetic inputs. No patched renderer, delivery, SQL read or history proof.
        CalculationParametersBlock(runtime=self.runtime)
        ProxyV4ParametersBlock(runtime=self.runtime)
        self.values = {rid: v for rid, v in self.values.items() if '|fin_' in rid or '|total_fin_' in rid}
        prepared = self.provider.prepare(self.plan(), self.state, STAMP)
        body = self.service.observe(DAY, 'finance', operation_id='op', started_at=STAMP,
                                    planned_at=STAMP, prepared=prepared)
        self.assertEqual(body['reason'], 'delivery_unverified')
        self.assertEqual(len(body['accepted']['cells']), 21)
        self.start()
        with readonly(self.runtime.db_path) as conn:
            plan = self.provider.candidate(conn, DAY, 'finance')
        saved = save_ready_fixture(self.runtime, current_state=self.state, plan=plan,
                                   refreshed_at=TODAY + 'T01:02:00Z')
        versions = {k: getattr(saved, k) for k in pub.READY_FIELDS}
        with window_read_context(self.runtime.db_path, runtime_dir=self.runtime.runtime_dir):
            compiler = NativeDatedCompiler(runtime=self.runtime, now=self.now, date_from=DAY,
                                           date_to=DAY, group_blocks=True)
            vector = dict(coverage='complete_live_native_v1', epoch='context', dates={DAY: digest([DAY, 'first'])})
            self.history.update(vector=vector, catalog=compiler.catalog, compile_day=compiler.compile,
                                revalidate=lambda: vector, business_date=TODAY)
            edition = self.history.edition()
            with readonly(self.runtime.db_path) as conn:
                fence = reads._native_fence(conn, self.runtime)
                counters = pub.canonical(reads.catalog_revisions(conn))
            binding = reads.native_binding(DAY, self.history.day_proofs(edition)[DAY], edition['days'][DAY],
                fence, reads.source_stamp(self.runtime.runtime_dir, self.runtime.db_path), self.runtime.db_path)
            versions.update(history_edition_id=digest(edition), history_day_binding=binding,
                            history_day_catalog_revisions=counters)
        def verify():
            return self.service.verify(DAY, 'finance', operation_id='op', versions=versions)
        save = pub._save
        def change_source(conn, value):
            save(conn, value)
            self.assertTrue(value['confirmed_at'])
            conn.execute("INSERT INTO temporal_source_snapshots VALUES(?,?,?,?)",
                         (ev.FINANCE, DAY, STAMP, '{"changed":true}'))
        with patch.object(pub, '_save', side_effect=change_source), self.assertRaisesRegex(
                pub.DayChanged, 'day_sources_changed'):
            verify()
        self.assertIsNone(pub.committed_result(self.runtime, DAY, 'finance')['confirmation'])
        self.start()
        sealed = verify()
        proof = pub.committed_result(self.runtime, DAY, 'finance')['confirmation']
        self.assertEqual(proof['ready']['content'], proof['history']['content'])
        self.add(103)
        self.assertEqual(sealed, self.service.observe(DAY, 'finance', operation_id='late', started_at=STAMP,
                                                     planned_at=STAMP, prepared=prepared))
        with readonly(self.runtime.db_path) as conn:
            self.assertIsNone(self.provider.candidate(conn, DAY, 'finance'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
