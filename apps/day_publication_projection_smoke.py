"""Offline regressions for the last accepted Ready calculation on a failed retry."""
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import date, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import day_publication_inputs_smoke as fixture
from apps.ready_publication_fixture import save_ready_fixture
from apps.ready_publication_smoke import clock
from packages.application import day_publication_projection as projection
from packages.application.day_publication_protection import check_ready, preserve_history, preserve_ready
from packages.application.day_publication_retention import RETAINED, protect_rolling, ready_evidence
from packages.application.day_sources import BUYER, FUNNEL, IMPRESSIONS, _seal, recheck_merged_funnel
from packages.application.owned_history_native_ack import _object
from packages.application.ready_publication import ExpectedReady, ReadyPublicationConflict, capture_build_inputs, readonly
from packages.application.web_vitrina_history_compiler import NativeDatedCompiler, digest
from packages.application.web_vitrina_history_store import HistoryStore
from packages.application.web_vitrina_window_read_context import window_read_context

DAY, TODAY = fixture.DAY, fixture.TODAY
TOTAL, GROUP, SKU, OTHER = ('TOTAL|ctr', 'GROUP:other|ctr', 'SKU:101|ctr', 'SKU:102|ctr')
AVG = 'TOTAL|' + projection.MEAN
GROUP_AVG = 'GROUP:other|' + projection.MEAN


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.t = t = fixture.BridgeTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        self.enterContext(patch.dict(os.environ, WBC_SKU_CATALOG_CYCLE_MODE='unified'))
        fixture.CalculationParametersBlock(runtime=t.runtime)
        fixture.ProxyV4ParametersBlock(runtime=t.runtime)

    def plan(self, opens, views, version):
        t = self.t
        t.receipts = {}
        def report(source, **metrics):
            columns = {k: {str(n): x for n, x in zip(fixture.IDS, values)} for k, values in metrics.items()}
            t.receipts[source] = dict(fixture.observation(source, fixture.IDS, columns),
                                      source_observed_at=t.now.isoformat(), version='sha256:' + version * 64)
        if opens:
            report(FUNNEL, openCount=opens, open_card_count=opens, orderCount=[1, 1], orderSum=[100, 100],
                   cartCount=[2, 2], addToWishlistCount=[3, 3])
        if views:
            report(IMPRESSIONS, view_count=views, open_card_count=opens or [1, 1])
        t.values = {'TOTAL|total_open_card_count': sum(opens) if opens else '',
                    'TOTAL|total_view_count': sum(views) if views else '',
                    TOTAL: sum(opens) / sum(views) if opens and views and sum(views) else ''}
        for i, n in enumerate(fixture.IDS):
            for field, x in dict(orderCount=1, orderSum=100, cartCount=2, addToWishlistCount=3).items():
                t.values[f'SKU:{n}|{field}'] = x if opens else ''
            t.values[f'SKU:{n}|open_card_count'] = opens[i] if opens else ''
            t.values[f'SKU:{n}|view_count'] = views[i] if views else ''
            t.values[f'SKU:{n}|ctr'] = ''
        plan = t.plan()
        recheck_merged_funnel(plan.metadata, DAY, plan.sheets[0].rows, [2], current=False)
        ctx = plan.metadata['metric_completeness_by_date'][DAY]
        ctx['sources'] = {k: fixture.ev._source_receipt(row) for k, row in t.receipts.items()}
        return plan

    def publish(self, plan, stage, *, unavailable=False):
        t = self.t
        owner = 'abcdef'[stage] * 32
        entry = SimpleNamespace(day_publication_inputs=t.provider, runtime=t.runtime, now_factory=lambda: t.now)
        config = SimpleNamespace(candidate_root=t.runtime.runtime_dir, fingerprint=lambda: 'bound')
        rec = dict(business_date=TODAY, slot_utc=t.now.isoformat(), started_at=t.now.isoformat(),
                   cycle_id=owner, history_config_fingerprint='bound')
        with clock(t.now.astimezone(timezone.utc)), fixture.pub.reserve_ready(DAY, 'ready-' + owner, entry, rec, config):
            save_ready_fixture(t.runtime, current_state=t.state, plan=plan, build_inputs=plan.metadata.get('publication_inputs'),
                               refreshed_at=t.now.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
        if unavailable:
            self.assertEqual(rec['day_publication']['main'],
                             dict(day=DAY, reason='day_inputs_unavailable', error='DayChanged'))
        else:
            self.assertIsNone(rec['day_publication']['main']['confirmed_at'])
        return fixture.pub.status(t.runtime, DAY, 'main')

    def read(self, old, new):
        expected = ExpectedReady('bundle', DAY, json.dumps(asdict(old)))
        t = self.t
        with readonly(t.runtime.db_path) as conn:
            candidate = preserve_ready(conn, expected, new, sealed_only=True)
        with window_read_context(t.runtime.db_path, runtime_dir=t.runtime.runtime_dir):
            return fixture.bridge._project(t.runtime, candidate, t.state, fixture.STAMP, t.now)

    def roster_plan(self, included, opens, views, stage):
        for nm in fixture.IDS:
            history = [] if included is None else [dict(effective_date=DAY, in_assortment=nm in included)]
            self.t.execute_sql('UPDATE sheet_vitrina_v1_nomenclature_items SET catalog_settings_json=? WHERE nm_id=?',
                               (json.dumps(dict(assortment_history=history)), nm))
        with capture_build_inputs(self.t.runtime.db_path, runtime_dir=self.t.runtime.runtime_dir) as pins:
            plan = self.plan(opens, views, str(stage))
        plan.metadata['publication_inputs'] = pins
        def total(values):
            return sum(v for n, v in zip(fixture.IDS, values) if n in included) if included and values else ''
        a, b = total(opens), total(views)
        totals = {'TOTAL|total_open_card_count': a, 'TOTAL|total_view_count': b, TOTAL: a / b if b else ''}
        for row in plan.sheets[0].rows:
            if row[1] in totals:
                row[2] = totals[row[1]]
        return plan

    def test_observation_scope_survives_repeated_failures_empty_roster_and_recovery(self):
        stages = [(fixture.IDS, [1, 2], [10, 40], [3, 50, .06]),
                  ([101], [1, 2], None, [1, '', '']), ([101], [1, 2], None, [1, '', '']),
                  ([], [1, 2], [10, 40], ['', '', '']), ([], [1, 2], [10, 40], ['', '', '']),
                  ([101], [2, 2], [8, 40], [2, 8, .25])]
        self.run_rosters(stages)

    def test_legacy_history_does_not_relabel_old_sums_after_a_roster_change(self):
        self.run_rosters([(fixture.IDS, [1, 2], [10, 40], [3, 50, .06]),
                          ([101], [1, 2], None, [1, '', '']), ([101], [1, 2], None, [1, '', ''])], legacy=True)

    def test_legacy_history_keeps_the_compatible_ready_pair_as_unconfirmed(self):
        self.run_rosters([(fixture.IDS, [1, 2], [10, 40], [3, 50, .06]),
                          (fixture.IDS, [1, 2], None, [3, 50, .06]),
                          (fixture.IDS, [1, 2], None, [3, 50, .06])], legacy=True)

    def legacy_ledger(self, body):
        for item in body['retained'].values():
            item.pop('ctr_scope', None)
        self.t.execute_sql(f'UPDATE {fixture.pub.TABLE} SET body=? WHERE day=? AND part=?',
                           (json.dumps(body), DAY, 'main'))

    def run_rosters(self, stages, *, legacy=False):
        t, old = self.t, None
        for stage, (included, opens, views, expected) in enumerate(stages):
            body = self.publish(self.roster_plan(included, opens, views, stage), stage)
            saved = t.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=DAY)
            raw = {r[1]: r[2] for r in saved.sheets[0].rows}
            issues, reports = ready_evidence(t.runtime, DAY, (t.state.bundle_version, DAY))
            with window_read_context(t.runtime.db_path, runtime_dir=t.runtime.runtime_dir):
                rows = fixture.reads.read_visible(t.runtime, DAY, t.now)
                reader = NativeDatedCompiler(t.runtime, t.now, DAY, DAY, group_blocks=True)
                incoming = reader.compile(DAY)
                unit = protect_rolling(t.history, old, deepcopy(incoming), business_day=TODAY, deadline=None,
                                       issues=issues, reports=reports)
                if views is None:
                    self.assertEqual(unit['cells']['TOTAL|total_view_count'][0], expected[1])
                    self.assertEqual(unit['cells']['GROUP:other|total_view_count'][0], expected[1] or 10)
                unit = preserve_history(t.runtime, unit, store=t.history, old=old, business_day=TODAY,
                                        deadline=float('inf'))
                if legacy and not stage:
                    unit.pop('publication_ctr_scopes')
                vector = dict(coverage='complete_live_native_v1', epoch='context', dates={DAY: digest([DAY, stage])})
                t.history.update(vector=vector, catalog=reader.catalog, compile_day=lambda day: unit,
                                 revalidate=lambda: vector, business_date=TODAY)
            if legacy and not stage:
                self.legacy_ledger(body)
            t.history = HistoryStore(t.history.root)
            old = t.history.edition()
            stored = _object(t.history, DAY, old['days'][DAY], t.history.day_catalogs(old)[DAY], float('inf'))
            if stage:
                # No new receipt or Ready write. Advancing the rolling window
                # must not bring back the last complete but incompatible sum.
                tomorrow = (date.fromisoformat(TODAY) + timedelta(days=1)).isoformat()
                archive = protect_rolling(t.history, old, incoming, business_day=tomorrow, deadline=None,
                                          issues=issues, reports=reports)
                final = preserve_history(t.runtime, archive, store=t.history, old=old, business_day=tomorrow,
                                         deadline=float('inf'))
            for prefix in ('TOTAL', 'GROUP:other'):
                ids = [prefix + '|' + key for key in ('total_open_card_count', 'total_view_count', 'ctr')]
                if stage:
                    for result in (archive, final):
                        self.assertEqual([result['cells'][r] for r in ids], [stored['cells'][r] for r in ids])
                        self.assertEqual(result['publication_ctr_scopes'][prefix], stored['publication_ctr_scopes'][prefix])
                if prefix == 'TOTAL':
                    self.assertEqual([raw[r] for r in ids], expected)
                scope = stored.get('publication_ctr_scopes', {}).get(prefix)
                for rid, value in zip(ids, expected):
                    if value == '' or views is None and rid != ids[0]:
                        self.assertNotIn(rid, body['accepted']['cells'])
                        self.assertTrue(body['accepted']['reason'])
                        self.assertNotEqual(body['retained'][rid].get('ctr_scope'), scope)
                    else:
                        self.assertIn(rid, body['accepted']['cells'])
                        self.assertEqual(body['retained'][rid].get('ctr_scope'), scope)
                for fields in ([rows[r]['fields'] for r in ids], [stored['cells'][r] for r in ids]):
                    if prefix == 'GROUP:other' and views is None and included == [101]:
                        self.assertEqual([f[0] for f in fields], [1, 10, ''])
                        self.assertEqual(fields[1][11:13], ['unknown_scope', None])
                    else:
                        self.assertEqual([f[0] for f in fields], expected)
                    if views is None and included == fixture.IDS:
                        self.assertEqual(fields[2][5:7], ['unconfirmed', 'warning'])
                if views is None:
                    self.assertEqual(stored['cells']['SKU:101|view_count'][0], 10)
            t.now += timedelta(minutes=15)
            t.start()

    def test_empty_raw_totals_require_the_reserved_day_and_revision_at_cas(self):
        t = self.t
        self.publish(self.roster_plan(fixture.IDS, [1, 2], [10, 40], 0), 0)
        before = json.dumps(asdict(t.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=DAY)))
        t.now += timedelta(minutes=15)
        t.start()
        body = self.publish(self.roster_plan([], [1, 2], [10, 40], 1), 1)
        saved = asdict(t.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=DAY))
        rec = dict(cycle_id=body['operation_id'], business_date=TODAY)
        with readonly(t.runtime.db_path) as conn, patch(
                'packages.business_time.current_business_date_iso', return_value='2099-01-01'):
            with fixture.pub.reserve_ready(DAY, 'reserved-ready', receipt=rec):
                check_ready(conn, DAY, json.dumps(saved), before)
                for rid, value in ((TOTAL, .06), ('TOTAL|total_open_card_count', 3),
                                   ('TOTAL|total_view_count', 50), ('TOTAL|total_view_count', 7)):
                    changed = deepcopy(saved)
                    next(r for r in changed['sheets'][0]['rows'] if r[1] == rid)[2] = value
                    with self.assertRaises(ReadyPublicationConflict):
                        check_ready(conn, DAY, json.dumps(changed), before)
                for key in ('day_publication', 'sku_catalog_scopes'):
                    changed = deepcopy(saved)
                    del changed['metadata'][key]
                    with self.assertRaises(ReadyPublicationConflict):
                        check_ready(conn, DAY, json.dumps(changed), before)
            for other in (None, dict(rec, cycle_id='different'), dict(rec, business_date='2099-01-01')):
                with fixture.pub.reserve_ready(DAY, 'unbound', receipt=other):
                    check_ready(conn, DAY, before, before)
                    with self.assertRaises(ReadyPublicationConflict):
                        check_ready(conn, DAY, json.dumps(saved), before)

    def test_changed_roster_cannot_inherit_totals_when_preparation_loses_its_binding(self):
        t = self.t
        self.publish(self.roster_plan(fixture.IDS, [1, 2], [10, 40], 0), 0)
        def snapshot():
            return asdict(t.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=DAY))
        for stage, opens in ((1, [1, 2]), (3, None)):
            t.now += timedelta(minutes=15)
            t.start()
            ledger = self.publish(self.roster_plan(fixture.IDS, opens, None, stage), stage)
            before = snapshot()
            t.now += timedelta(minutes=15)
            t.start()
            candidate = self.roster_plan([], opens, [10, 40] if opens else None, stage + 1)
            catalog = candidate.metadata['sku_catalog_scopes']
            # The material input pins still match but the owner cannot accept
            # a plan calculated with a different completeness rule version.
            candidate.metadata['metric_completeness_by_date'][DAY]['rules']['version'] = 'invalid'
            with self.assertRaisesRegex(ReadyPublicationConflict, 'day_ctr_binding_changed'):
                self.publish(candidate, stage + 1)
            self.assertEqual(snapshot(), before)
            self.assertEqual(fixture.pub.status(t.runtime, DAY, 'main'), ledger)
            # Even copying every old raw operand must fail the independent CAS.
            changed = deepcopy(before)
            changed['metadata']['sku_catalog_scopes'] = catalog
            rec = dict(business_date=TODAY, cycle_id='later')
            with readonly(t.runtime.db_path) as conn, fixture.pub.reserve_ready(DAY, 'ready-later', receipt=rec):
                with self.assertRaisesRegex(ReadyPublicationConflict, 'day_ctr_binding_changed'):
                    check_ready(conn, DAY, json.dumps(changed), json.dumps(before))
        # The same unavailable input with no change to the selection is safe
        # even if the old ledger predates per-cell selection identities.
        self.legacy_ledger(ledger)
        t.now += timedelta(minutes=15)
        t.start()
        candidate = self.roster_plan(fixture.IDS, None, None, 5)
        candidate.metadata['metric_completeness_by_date'][DAY]['rules']['version'] = 'invalid'
        self.assertEqual(self.publish(candidate, 5, unavailable=True), ledger)
        values = {r[1]: r[2] for r in snapshot()['sheets'][0]['rows']}
        self.assertEqual([values['TOTAL|' + k] for k in ('total_open_card_count', 'total_view_count')], [3, 50])

    def test_unbound_legacy_totals_need_a_matching_owner_when_the_selection_becomes_known(self):
        t = self.t
        self.legacy_ledger(self.publish(self.roster_plan(fixture.IDS, [1, 2], [10, 40], 0), 0))
        t.now += timedelta(minutes=15)
        t.start()
        ledger = self.publish(self.roster_plan(None, [1, 2], None, 1), 1)
        before = asdict(t.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=DAY))
        self.assertEqual(projection.ctr_scopes(before['metadata']['sku_catalog_scopes'], DAY), {})
        ids = ('TOTAL|total_open_card_count', 'TOTAL|total_view_count', TOTAL)
        self.assertTrue(all(not ledger['retained'][rid].get('ctr_scope') for rid in ids))
        for stage, included in enumerate(([], [101], None), 2):
            t.now += timedelta(minutes=15)
            t.start()
            candidate = self.roster_plan(included, [1, 2], [10, 40] if included == [] else None, stage)
            candidate.metadata['metric_completeness_by_date'][DAY]['rules']['version'] = 'invalid'
            if included is None:
                self.assertEqual(self.publish(candidate, stage, unavailable=True), ledger)
                saved = t.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=DAY)
                raw = {r[1]: r[2] for r in saved.sheets[0].rows}
                self.assertEqual([raw[r] for r in ids[:2]], [3, 50])
                continue
            with self.assertRaisesRegex(ReadyPublicationConflict, 'day_ctr_binding_changed'):
                self.publish(candidate, stage)
            self.assertEqual(asdict(t.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=DAY)), before)
            self.assertEqual(fixture.pub.status(t.runtime, DAY, 'main'), ledger)

    def test_native_ready_and_history_retry_opposite_failure_restart_and_recovery(self):
        t = self.t
        old = None
        scenarios = [([1, 1], [10, 10], .1), (None, [20, 20], .1),
                     (None, [30, 30], .1), ([2, 2], None, .1), ([3, 3], [12, 12], .25)]
        for stage, (opens, views, value) in enumerate(scenarios):
            failed = opens is None or views is None
            plan = self.plan(opens, views, str(stage))
            body = self.publish(plan, stage)
            for rid in (SKU, OTHER, TOTAL, GROUP):
                self.assertEqual(rid in body['accepted']['cells'], not failed, (rid, stage))
                self.assertIn(rid, body['retained'])
            saved = t.runtime.load_sheet_vitrina_ready_snapshot(as_of_date=DAY)
            self.assertEqual(projection.KEY in saved.metadata, failed)
            self.assertEqual(RETAINED in saved.metadata, failed)
            issues, reports = ready_evidence(t.runtime, DAY, (t.state.bundle_version, DAY))
            with window_read_context(t.runtime.db_path, runtime_dir=t.runtime.runtime_dir):
                rows = fixture.reads.read_visible(t.runtime, DAY, t.now)
                reader = NativeDatedCompiler(t.runtime, t.now, DAY, DAY, group_blocks=True)
                unit = protect_rolling(t.history, old, reader.compile(DAY), business_day=TODAY, deadline=None,
                                       issues=issues, reports=reports)
                if failed:
                    hidden = deepcopy(unit)
                    hidden['members'].remove(SKU)
                    hidden['verification_rows'] = {SKU: rows[SKU]}
                    checked = preserve_history(t.runtime, hidden, store=t.history, old=old, business_day=TODAY,
                                               deadline=float('inf'))
                    self.assertEqual(checked['verification_rows'][SKU], rows[SKU])
                unit = preserve_history(t.runtime, unit, store=t.history, old=old, business_day=TODAY,
                                        deadline=float('inf'))
                vector = dict(coverage='complete_live_native_v1', epoch='context', dates={DAY: digest([DAY, stage])})
                t.history.update(vector=vector, catalog=reader.catalog, compile_day=lambda day: unit,
                                 revalidate=lambda: vector, business_date=TODAY)
            t.history = HistoryStore(t.history.root)
            old = t.history.edition()
            stored = _object(t.history, DAY, old['days'][DAY], t.history.day_catalogs(old)[DAY], float('inf'))
            for rid in (SKU, OTHER, TOTAL, GROUP):
                for fields in (rows[rid]['fields'], stored['cells'][rid]):
                    self.assertEqual(fields[0], value, (stage, rid))
                    if failed:
                        self.assertEqual(fields[5:7], ['unconfirmed', 'warning'])
                        self.assertEqual(fields[11:13], ['unknown_scope', None])
                        self.assertIn(DAY, fields[7])
                        self.assertEqual(rows[rid]['provenance'], stored['source_metric_provenance'][rid])
            for key, current in [('open_card_count', opens), ('view_count', views)]:
                if current:
                    for prefix in ('TOTAL', 'GROUP:other'):
                        rid = f'{prefix}|total_{key}'
                        self.assertEqual(rows[rid]['fields'][0], sum(current))
                        self.assertEqual(stored['cells'][rid][0], sum(current))
            t.now += timedelta(hours=3)
            t.start()

    def test_explicit_failed_transport_with_a_previous_full_receipt(self):
        t = self.t
        old = self.plan([1, 1], [10, 10], 'a')
        self.publish(old, 0)
        t.now += timedelta(minutes=5)
        new = self.plan([1, 1], [20, 20], 'b')
        raw = new.metadata['day_sources_v1'][DAY]
        raw[FUNNEL] = old.metadata['day_sources_v1'][DAY][FUNNEL]
        new.metadata['day_transport'] = {DAY: [dict(column_date=DAY, temporal_slot='yesterday_closed',
            source_key=FUNNEL, kind='error', requested_count=2, covered_count=0, missing_nm_ids=fixture.IDS,
            diagnostics={})]}
        body = self.publish(new, 1)
        self.assertIn(FUNNEL, body['accepted']['gaps'])
        with window_read_context(t.runtime.db_path, runtime_dir=t.runtime.runtime_dir):
            rows = fixture.reads.read_visible(t.runtime, DAY, t.now)
        for rid in (TOTAL, GROUP, SKU, OTHER):
            self.assertEqual(rows[rid]['fields'][0], .1)
            self.assertEqual(rows[rid]['fields'][11:13], ['unknown_scope', None])
        self.assertEqual(rows['TOTAL|total_view_count']['fields'][0], 40)

    def test_zero_views_keep_a_compatible_operand_only_for_the_group_and_total(self):
        t = self.t
        old = self.plan([1, 1], [0, 10], 'a')
        before = self.publish(old, 0)
        for rid in (TOTAL, GROUP):
            self.assertEqual(before['accepted']['cells'][rid]['fields'][0], .2)
        t.now += timedelta(minutes=5)
        self.publish(self.plan(None, [20, 20], 'b'), 1)
        with window_read_context(t.runtime.db_path, runtime_dir=t.runtime.runtime_dir):
            rows = fixture.reads.read_visible(t.runtime, DAY, t.now)
        for rid, value in ((TOTAL, .2), (GROUP, .2), (OTHER, .1), (SKU, '')):
            self.assertEqual(rows[rid]['fields'][0], value)
            self.assertEqual(rows[rid]['fields'][11:13], ['unknown_scope', None])

    def test_no_reuse_with_bad_pair_another_day_or_roster(self):
        for changed in ('wrong_date', 'mismatch', 'changed_group', 'changed_item', 'bad_total', 'zero',
                        'view_date', 'observation', 'declaration'):
            with self.subTest(changed):
                old = self.plan([1, 1], [10, 10] if changed != 'zero' else [0, 0], 'a')
                new = self.plan(None, [20, 20], 'b')
                catalog = new.metadata['sku_catalog_scopes']
                source = old.metadata['day_sources_v1'][DAY][IMPRESSIONS]
                if changed == 'wrong_date':
                    source['source_as_of_date'] = TODAY
                if changed == 'mismatch':
                    source['sku_values']['open_card_count']['101'] = 4
                if changed == 'changed_group':
                    catalog['day_scopes'][DAY]['group_membership']['101'] = 'changed'
                    catalog['group_membership_by_date'][DAY]['101'] = 'changed'
                if changed == 'changed_item':
                    catalog['day_scopes'][DAY]['item_ids']['101'] = 'other'
                if changed == 'bad_total':
                    next(r for r in old.sheets[0].rows if r[1] == 'TOTAL|total_view_count')[2] = 21
                if changed == 'view_date':
                    old.metadata['server_cell_presentation']['SKU:101|view_count'] = {DAY: dict(source_as_of_date=TODAY)}
                if changed == 'observation':
                    ctx = old.metadata['metric_completeness_by_date'][DAY]
                    ctx['sources'][IMPRESSIONS]['facts']['101']['view_count']['value'] = 7
                if changed == 'declaration':
                    old.metadata['server_cell_presentation']['TOTAL|total_view_count'] = {DAY: dict(
                        metric_scope_evidence=dict(operand_date=DAY, applicable_scope=['SKU:101', 'SKU:105'],
                                                   sku_metric_keys=['view_count']))}
                rows = self.read(old, new)
                self.assertIn(rows[TOTAL]['fields'][0], ('', None))
                if changed not in ('bad_total', 'declaration'):
                    self.assertIn(rows[SKU]['fields'][0], ('', None))
                if changed not in ('wrong_date', 'zero'):
                    self.assertEqual(rows[OTHER]['fields'][0], .1)

    def test_another_date_or_unrelated_failure_does_not_freeze_new_ctr(self):
        old = self.plan([1, 1], [10, 10], 'a')
        new = self.plan([2, 2], [10, 10], 'b')
        new.metadata['day_transport'] = {DAY: [dict(column_date=day, temporal_slot='yesterday_closed',
            source_key=source, kind='error') for day, source in ((TODAY, FUNNEL), (DAY, BUYER))]}
        rows = self.read(old, new)
        self.assertEqual([rows[rid]['fields'][0] for rid in (TOTAL, GROUP, SKU, OTHER)], [.2] * 4)

    def test_equal_sums_do_not_hide_a_sku_pair_change_and_preserve_real_zero(self):
        old = self.plan([0, 2], [10, 10], 'a')
        new = self.plan([0, 2], None, 'b')
        rows = self.read(old, new)
        self.assertEqual(rows[SKU]['fields'][0], 0)
        self.assertEqual(rows[GROUP]['fields'][0], .1)
        old.metadata['day_sources_v1'][DAY][IMPRESSIONS]['sku_values']['view_count'] = {'101': 5, '102': 15}
        rows = self.read(old, new)
        for rid in (SKU, OTHER, TOTAL, GROUP):
            self.assertIn(rows[rid]['fields'][0], ('', None))

    def optional_pair(self):
        old = self.plan([1, 1], [10, 10], 'a')
        raw = old.metadata['day_sources_v1'][DAY]
        for source in (FUNNEL, IMPRESSIONS):
            for key in ('openCount', 'open_card_count', 'view_count'):
                raw[source]['sku_values'].get(key, {}).pop('102', None)
        raw[IMPRESSIONS].update(received_nm_ids=[101], missing_nm_ids=[102])
        for key in ('orderCount', 'orderSum'):
            raw[FUNNEL]['sku_values'][key]['102'] = 0
        rows = old.sheets[0].rows
        for row in rows:
            if row[1] in ('SKU:102|open_card_count', 'SKU:102|view_count'):
                row[2] = ''
            if row[1] in ('SKU:102|orderCount', 'SKU:102|orderSum'):
                row[2] = 0
            if row[1] in ('TOTAL|total_open_card_count', 'TOTAL|total_view_count'):
                row[2] //= 2
        recheck_merged_funnel(old.metadata, DAY, rows, [2], current=False)
        context = old.metadata['metric_completeness_by_date'][DAY]
        context['sources'] = {k: fixture.ev._source_receipt(row) for k, row in raw.items()}
        scope = old.metadata['sku_catalog_scopes']['day_scopes'][DAY]
        scope.update(ordered_nm_ids=[101], auto_required_nm_ids=[101])
        scope['auto_obligation']['102'] = dict(state='not_required', reason='confirmed_zero_stock_and_orders')
        context['day_scope'] = deepcopy(scope)
        context['orders']['102'] = 0
        return old, context

    def test_optional_pair_needs_prior_inactivity_and_exact_native_calculation(self):
        # This checkout predates 0308/0309. Model only the boundary verdicts
        # for the two new decisions. The receipts and projection are native.
        for case in ('valid', 'active', 'unknown', 'one_side', 'wrong_ids', 'wrong_version', 'wrong_scope',
                     'no_rules', 'missing_row', 'no_proof', 'roster_changed', 'equal_zero', 'required', 'denied',
                     'outside', 'selected_excluded'):
            with self.subTest(case):
                old, context = self.optional_pair()
                new = self.plan(None, [20, 20], 'b')
                proof = fixture.ev.Evidence(context)
                proof.activity[102] = case if case in ('active', 'unknown') else 'inactive'
                if case == 'valid':
                    next(r for r in old.sheets[0].rows if r[1] == SKU)[2] = ''
                checks = {f'SKU:{n}|{key}': dict(completeness_state='complete', required=n == 101)
                          for n in fixture.IDS for key in ('open_card_count', 'view_count', 'ctr')}
                if case == 'required':
                    checks[OTHER]['required'] = True
                if case == 'denied':
                    old.metadata['server_cell_presentation']['TOTAL|total_open_card_count'][DAY]['funnel_pair']['display'] = False
                if case == 'selected_excluded':
                    for plan in (old, new):
                        catalog = plan.metadata['sku_catalog_scopes']['day_scopes'][DAY]
                        catalog['assortment_state']['102'] = 'excluded'
                        plan.metadata['metric_completeness_by_date'][DAY]['day_scope'] = deepcopy(catalog)
                    proof.scope = context['day_scope']
                    proof.members['102'] = 'out'
                    proof.known = False
                if case == 'outside':
                    for plan in (old, new):
                        catalog = plan.metadata['sku_catalog_scopes']['day_scopes'][DAY]
                        catalog['applicable_nm_ids'] = [101]
                        catalog['assortment_state']['102'] = 'pending'
                        plan.metadata['metric_completeness_by_date'][DAY]['day_scope'] = deepcopy(catalog)
                    proof.activity[102] = 'active'
                    checks[OTHER].update(required=True, completeness_state='partial')
                versions = {k: r['version'] for k, r in proof.sources.items()}
                if case == 'wrong_version':
                    versions[FUNNEL] = 'other'
                if case == 'no_rules':
                    context.pop('rules')
                if case == 'wrong_scope':
                    context['scope_version'] = 'other'
                if case in ('one_side', 'equal_zero'):
                    rid = 'SKU:102|view_count'
                    next(r for r in old.sheets[0].rows if r[1] == rid)[2] = 10 if case == 'one_side' else 0
                if case == 'missing_row':
                    old.sheets[0].rows[:] = [r for r in old.sheets[0].rows if r[1] != 'SKU:102|open_card_count']
                if case == 'no_proof':
                    old.metadata['server_cell_presentation']['SKU:102|open_card_count'][DAY].pop('funnel_pair')
                if case == 'roster_changed':
                    new.metadata['sku_catalog_scopes']['day_scopes'][DAY]['item_ids']['102'] = 'new'
                def decision(spec, rid, members):
                    self.assertEqual(members, [101, 102])
                    return dict(complete=True, column_date=DAY, value=.1, source_versions=versions,
                                covered_nm_ids=[102] if case == 'wrong_ids' else [101])
                with patch.object(fixture.ev, 'Evidence', return_value=proof), patch.object(
                        proof, 'calculation', side_effect=decision), patch.object(
                        projection, '_sku_verdicts', return_value=checks) as verdicts:
                    with readonly(self.t.runtime.db_path) as conn:
                        accepted = preserve_ready(conn, ExpectedReady('bundle', DAY, json.dumps(asdict(old))),
                                                  new, sealed_only=True)
                if case == 'valid':
                    actual = verdicts.call_args.args[1]
                    self.assertEqual((actual[SKU], actual[OTHER]), (.1, ''))
                with window_read_context(self.t.runtime.db_path, runtime_dir=self.t.runtime.runtime_dir):
                    rows = fixture.bridge._project(self.t.runtime, accepted, self.t.state, fixture.STAMP, self.t.now)
                for rid in (TOTAL, GROUP):
                    keep = case == 'valid' or case == 'denied' and rid == GROUP
                    self.assertEqual(rows[rid]['fields'][0], .1 if keep else '')
                    self.assertEqual(rows[rid]['fields'][11], 'unknown_scope')
                    if case == 'valid':
                        saved = rows[rid]['provenance']['previous']
                        self.assertEqual((saved['paired_nm_ids'], saved['omitted_nm_ids']), ([101], [102]))
                self.assertEqual(rows[OTHER]['fields'][0], '')

    def test_missing_raw_ctr_uses_only_the_verified_display_pair(self):
        for case in ('empty', 'no_rows', 'conflict'):
            with self.subTest(case):
                old = self.plan([1, 1], [10, 10], 'a')
                rows = old.sheets[0].rows
                if case == 'no_rows':
                    rows[:] = [r for r in rows if not r[1].endswith('|ctr')]
                else:
                    for row in rows:
                        if row[1] in (TOTAL, SKU):
                            row[2] = '' if case == 'empty' else .77
                result = self.read(old, self.plan(None, [20, 20], 'b'))
                for rid in (TOTAL, SKU):
                    self.assertEqual(result[rid]['fields'][0], '' if case == 'conflict' else .1)
                    self.assertEqual(result[rid]['fields'][11], 'unknown_scope')
                self.assertEqual(result[OTHER]['fields'][0], .1)

    def discount_case(self, measured=DAY + 'T18:00:00+04:00'):
        t = self.t
        names = [f'SKU:{n}|{projection.DISCOUNT}' for n in fixture.IDS]
        t.values = dict(zip(names + [AVG], [.2, .4, .3]))
        previous = t.plan()
        scope = previous.metadata['sku_catalog_scopes']['day_scopes'][DAY]
        totals = {k: dict(value=.3, covered_nm_ids=fixture.IDS) for k in (AVG, GROUP_AVG)}
        binding = dict(profile_reference='buyer', auth_run_reference='session', frozen_input_digest='samples')
        observations = [dict(observation_reference=str(n), measured_at=measured) for n in fixture.IDS]
        facts = {str(n): {projection.DISCOUNT: dict(binding, observation_reference=str(n),
                 observed_at=measured, value=t.values[name])} for n, name in zip(fixture.IDS, names)}
        source = _seal(dict(source_key=BUYER, column_date=DAY, source_as_of_date=DAY, scope_version=scope['scope_version'],
            response_complete=True, fresh=True, observation_version='first', buyer_applicable_nm_ids=fixture.IDS,
            calculations=totals, projection_binding=binding, facts=facts))
        previous.metadata['day_sources_v1'][DAY] = {BUYER: source}
        failed = deepcopy(previous)
        failed.metadata['day_sources_v1'][DAY] = {BUYER: dict(source_key=BUYER, column_date=DAY,
            source_as_of_date=None, fresh=False, response_complete=False, projection_binding={})}
        cells = fixture.projection({**t.values, GROUP_AVG: .3})
        for rid, cell in cells.items():
            proof = dict(binding, source_key=BUYER, business_date=DAY, metric_key=projection.DISCOUNT)
            if rid in totals:
                proof.update(source_version=source['version'], response_complete=True,
                             calculation_scope=['SKU:101', 'SKU:102'], daily_covered_count=2,
                             metric_observations=observations, scope_version=scope['scope_version'])
            else:
                proof['metric_observations'] = [observations[names.index(rid)]]
            cell['provenance'] = proof
        return previous, failed, cells

    def test_buyer_retry_uses_business_midnight(self):
        for measured, valid in (('2026-12-13T22:59:00+04:00', False), ('2026-12-13T23:59:00+05:00', False),
                                ('2026-12-13T23:03:00+04:00', True), ('2026-12-14T00:03:00+05:00', True),
                                ('2026-12-14T23:00:00+04:00', False), ('2026-12-15T00:00:00+05:00', False)):
            with self.subTest(measured):
                old, failed, cells = self.discount_case(measured)
                result = projection.bind(failed, asdict(old), DAY, cells, sealed_only=False)
                rows = result.metadata[projection.KEY][DAY][projection.MEAN].get('rows', {})
                self.assertEqual({k: v['value'] for k, v in rows.items()}, {AVG: .3, GROUP_AVG: .3} if valid else {})

    def test_buyer_retry_requires_the_previous_accepted_measurements_and_resets(self):
        previous, failed, cells = self.discount_case()
        first = projection.bind(failed, asdict(previous), DAY, cells, sealed_only=False)
        second = projection.bind(failed, asdict(first), DAY, cells, sealed_only=False)
        self.assertEqual(first.metadata[projection.KEY], second.metadata[projection.KEY])
        for plan in (first, second):
            entries = plan.metadata[projection.KEY][DAY][projection.MEAN]['rows']
            self.assertEqual({rid: row['value'] for rid, row in entries.items()}, {GROUP_AVG: .3, AVG: .3})
        refreshed = replace(previous, metadata={**previous.metadata, projection.KEY: second.metadata[projection.KEY]})
        cleared = projection.bind(refreshed, asdict(second), DAY, {}, sealed_only=True)
        self.assertNotIn(projection.KEY, cleared.metadata)

    def test_buyer_mean_includes_pending_without_an_order_and_requires_exact_selection(self):
        for case in ('pending', 'duplicate', 'lost_sku', 'other_group', 'changed_selection', 'catalog',
                     'late_profile', 'late_selection', 'late_exclusion'):
            with self.subTest(case):
                old, failed, cells = self.discount_case()
                for plan in (old, failed):
                    scope = plan.metadata['sku_catalog_scopes']['day_scopes'][DAY]
                    scope.update(applicable_nm_ids=[101], working_nm_ids=[101], ordered_nm_ids=[101],
                                 auto_required_nm_ids=[101], pending_nm_ids=[102], auto_reconciliation_nm_ids=[102])
                    scope['assortment_state']['102'] = 'pending'
                    scope['auto_obligation']['102'] = dict(state='requires_reconciliation',
                                                          reason='observation_coverage_unknown')
                if case == 'changed_selection':
                    failed.metadata['day_sources_v1'][DAY][BUYER]['buyer_applicable_nm_ids'] = [101]
                if case == 'other_group':
                    scope['group_membership']['102'] = 'changed'
                if case in ('duplicate', 'lost_sku'):
                    for rid in (AVG, GROUP_AVG):
                        labels = cells[rid]['provenance']['calculation_scope']
                        if case == 'duplicate':
                            labels.append(labels[0])
                        else:
                            labels.pop()
                first = projection.bind(failed, asdict(old), DAY, cells, sealed_only=False)
                second = projection.bind(failed, asdict(first), DAY, cells, sealed_only=False)
                if case == 'catalog':
                    scope['item_ids']['102'] = 'another'
                raw = second.metadata['day_sources_v1'][DAY][BUYER]
                if case == 'late_selection':
                    raw['buyer_applicable_nm_ids'] = [101]
                if case == 'late_profile':
                    raw['projection_binding']['profile_reference'] = 'someone_else'
                if case == 'late_exclusion':
                    scope['auto_obligation']['102'] = dict(state='not_required', reason='confirmed_zero_stock_and_orders')
                    scope['auto_reconciliation_nm_ids'] = []
                with window_read_context(self.t.runtime.db_path, runtime_dir=self.t.runtime.runtime_dir):
                    rows = fixture.bridge._project(self.t.runtime, second, self.t.state, fixture.STAMP, self.t.now)
                for rid in (AVG, GROUP_AVG):
                    self.assertEqual(rows[rid]['fields'][0], .3 if case == 'pending' else '')
                    self.assertEqual(rows[rid]['fields'][11], 'unknown_scope')

    def test_buyer_retry_cannot_reuse_another_profile_or_roster_or_fabricate_a_missing_mean(self):
        for change in ('missing', 'profile', 'sku', 'attempt', 'scope', 'version', 'day', 'presented',
                       'observation', 'proof'):
            with self.subTest(change):
                old, failed, cells = self.discount_case()
                receipt = failed.metadata['day_sources_v1'][DAY][BUYER]
                if change == 'missing':
                    cells = {k: v for k, v in cells.items() if not k.endswith(projection.MEAN)}
                if change == 'profile':
                    receipt['projection_binding']['profile_reference'] = 'changed'
                if change == 'presented':
                    failed.metadata['server_cell_presentation'] = {'SKU:101|' + projection.DISCOUNT: {
                        DAY: dict(source_provenance=dict(profile_reference='changed'))}}
                if change == 'proof':
                    cells[AVG]['provenance']['profile_reference'] = 'changed'
                if change == 'observation':
                    cells['SKU:101|' + projection.DISCOUNT]['provenance']['metric_observations'] = []
                if change == 'sku':
                    cells['SKU:101|' + projection.DISCOUNT]['fields'][0] = .25
                if change == 'attempt':
                    receipt['facts'] = {'101': {projection.DISCOUNT: dict(value=.25)}}
                if change == 'scope':
                    failed.metadata['sku_catalog_scopes']['day_scopes'][DAY]['group_membership']['101'] = 'changed'
                if change == 'version':
                    old.metadata['day_sources_v1'][DAY][BUYER]['version'] = 'altered'
                if change == 'day':
                    receipt['column_date'] = TODAY
                result = projection.bind(failed, asdict(old), DAY, cells, sealed_only=False)
                saved = result.metadata.get(projection.KEY, {}).get(DAY, {}).get(projection.MEAN, {})
                self.assertEqual(set(saved.get('rows', {})), {GROUP_AVG} if change == 'proof' else set())
                if change != 'missing':
                    with window_read_context(self.t.runtime.db_path, runtime_dir=self.t.runtime.runtime_dir):
                        rows = fixture.bridge._project(self.t.runtime, result, self.t.state, fixture.STAMP, self.t.now)
                    self.assertIn(rows[AVG]['fields'][0], ('', None))
                    self.assertNotEqual(rows[AVG]['fields'][11], 'complete')


if __name__ == '__main__':
    unittest.main(verbosity=2)
