"""Offline regression for review rating through API, collection, storage and UI."""
from datetime import datetime, timezone, date, timedelta
from decimal import Decimal
import io
import json
import sqlite3
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apps.sheet_vitrina_v1_stock_catalog_scope_smoke import seed, NOMENCLATURE_TABLE
from packages.adapters.card_rating import HttpBackedCardRatingSource
from packages.application.card_rating import CardRatingBlock, fold_rating_star_groups, rating_from_stars
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.sheet_vitrina_v1_card_rating import extend_metrics_with_card_rating, include_card_rating_rows, card_rating_presentation
from packages.application.sheet_vitrina_v1_live_plan import SheetVitrinaV1LivePlanBlock, _MetricEvaluator
from packages.application.sheet_vitrina_v1_research import _aggregation_method, SheetVitrinaV1ResearchBlock
from packages.application.sheet_vitrina_v1_source_groups import WEB_VITRINA_SOURCE_GROUPS
from packages.application.sheet_vitrina_v1_web_vitrina import _effective_web_vitrina_metrics
from packages.application.web_vitrina_view_model import _resolve_cell_kind_and_formatter, _FORMATTER_LIBRARY
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint, _metric_keys_for_source_keys, _merge_source_group_ready_snapshot
from packages.application.sheet_vitrina_v1_auto_refresh import SheetVitrinaV1AutoRefreshSchedulesBlock
from packages.application.web_vitrina_window_v3 import _HeaderScan, _catalog_core_rows, _catalog_finalize_rows, WindowV3Service, WindowV3Error, _input_material
from packages.application.sheet_vitrina_v1_web_vitrina import SheetVitrinaV1WebVitrinaBlock
from packages.application.sheet_vitrina_v1_live_plan import bind_local_derive_publication
from packages.application.web_vitrina_history_compiler import NativeDatedCompiler, digest
from packages.application.web_vitrina_history_store import HistoryStore
from packages.application.web_vitrina_history_http_read import read_history_page
from packages.application.web_vitrina_compact_table import CELL_FIELDS
from packages.application.web_vitrina_window_read_context import window_read_context
from threading import Event
from packages.contracts.card_rating import CardRatingRequest

NOW = datetime(2026, 10, 4, 12, tzinfo=timezone.utc)
KEYS = ['card_rating', 'avg_card_rating']
PERIOD = {'start': '2026-09-27', 'end': '2026-10-03'}


def histogram(ids):
    stars = [sum(nm % 7 + 1 for nm in ids), 0, 0, 0, sum(nm % 13 + 1 for nm in ids)]
    return {'total': sum(stars), 'current': 0, **{key: {'total': value, 'current': 0} for key, value in
            zip(('oneStar', 'twoStar', 'threeStar', 'fourStar', 'fiveStar'), stars)}}


class SyntheticSource:
    def __init__(self):
        self.calls = []
        self.fail = False
        self.empty = False
        self.invalid_groups = set()
        self.values = [Decimal('4.75123456789123'), Decimal('3.87'), None]
    def fetch(self, request):
        self.calls.append(request)
        if self.fail:
            raise RuntimeError('synthetic unavailable')
        return {'snapshot_date': request.snapshot_date, 'observed_at': NOW.isoformat(), 'request_period': dict(PERIOD),
            'request_period_policy': 'last_7_completed_business_days_v1',
            'rating_report_end': PERIOD['end'],
            'rating_star_batches': [] if self.empty else [
                {'group': group, 'nm_ids': ids[start:start + 50], 'response_nm_ids': ids[start:start + 50],
                 'feedbackIncrease': None if group in self.invalid_groups else histogram(ids[start:start + 50])}
                for group, ids in (request.nm_ids_by_group or {'__requested__': request.nm_ids}).items()
                for start in range(0, len(ids), 50)],
            'source_endpoint': '/api/analytics/v2/item-rating', 'source_field': 'data.items[].feedbackRating.current',
            'data': {'items': [] if self.empty else [{'nmId': nm, 'rating': 10, 'sellerRating': 5,
                               'feedbackRating': {'current': self.values[index % len(self.values)]},
                               **{key: {'current': 0} for key in ('oneStar', 'twoStar', 'threeStar', 'fourStar', 'fiveStar')}}
                               for index, nm in enumerate(request.nm_ids)]}}


class CardRatingTests(unittest.TestCase):
    def test_partial_snapshot_preserves_stale_group_evidence(self):
        from packages.application.rating_star_history import dated_rating_results
        with TemporaryDirectory() as tmp:
            runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(tmp))
            bundle = json.loads((ROOT/'artifacts/registry_upload_http_entrypoint/input/registry_upload_bundle__fixture.json').read_text())
            self.assertEqual(runtime.ingest_bundle(bundle, activated_at="2026-10-04T12:00:00Z").status, 'accepted')
            ids = [item['nm_id'] for item in bundle['config_v2'] if item['enabled']]
            seed(runtime, [(nm_id, 1, 0) for nm_id in ids])
            with sqlite3.connect(runtime.db_path) as conn:
                conn.execute(f"UPDATE {NOMENCLATURE_TABLE} SET product_type='anti_spy' WHERE nm_id=?", (ids[-1],))
            source = SyntheticSource()
            source.invalid_groups = {'anti_spy'}
            block = SheetVitrinaV1LivePlanBlock(runtime, card_rating_block=CardRatingBlock(source), now_factory=lambda: NOW)
            partial = block.build_plan(as_of_date='2026-10-03', source_keys=['card_rating'], metric_keys=KEYS, execution_mode='manual_operator')
            initial = partial.metadata['server_cell_presentation']['TOTAL|avg_card_rating']['2026-10-04']
            self.assertEqual(initial['quality_state'], 'missing')
            self.assertIs(initial['rating_stale'], False)
            self.assertEqual(set(initial['rating_star_groups']), {'clean'})
            self.assertEqual(set(initial['rating_requested_groups']), {'clean', 'anti_spy'})
            source.fail = True
            preserved = block.build_plan(as_of_date='2026-10-03', source_keys=['card_rating'], metric_keys=KEYS, execution_mode='manual_operator')
            evidence = preserved.metadata['server_cell_presentation']['TOTAL|avg_card_rating']['2026-10-04']
            self.assertEqual(evidence['quality_state'], 'missing')
            self.assertIs(evidence['rating_stale'], True)
            self.assertEqual(evidence['rating_star_groups'], initial['rating_star_groups'])
            self.assertEqual(evidence['source_observed_at'], NOW.isoformat())
            results = dated_rating_results(runtime.runtime_dir, ['2026-10-04'], {'2026-10-04': evidence})['2026-10-04']
            self.assertEqual(results['clean'][1]['quality_state'], 'stale')
            self.assertEqual(results['clean'][1]['source_observed_at'], NOW.isoformat())
            self.assertNotIn('anti_spy', results)
            self.assertIsNone(results[None][0])

    def test_actual_http_request_precision_and_rate_limit(self):
        source = HttpBackedCardRatingSource(now_factory=lambda: NOW)
        bodies = []
        def urlopen(req, timeout):
            self.assertEqual(req.full_url, 'https://seller-analytics-api.wildberries.ru/api/analytics/v2/item-rating')
            self.assertEqual(req.method, 'POST')
            body = json.loads(req.data)
            bodies.append(body)
            return io.BytesIO(json.dumps({'data': {'items': [{'nmId': nm, 'feedbackRating': {'current': 4.75123456789123}, 'rating': 10,
                **{key: {'current': 0} for key in ('oneStar', 'twoStar', 'threeStar', 'fourStar', 'fiveStar')}} for nm in body['nmIds']],
                'feedbackIncrease': histogram(body['nmIds'])}}).encode())
        runtime = SimpleNamespace(base_url='https://seller-analytics-api.wildberries.ru', token='fixture', timeout_seconds=1)
        HttpBackedCardRatingSource._last_request_at = None
        with patch('packages.adapters.card_rating.load_runtime_config', return_value=runtime), patch('packages.adapters.card_rating.urllib_request.urlopen', side_effect=urlopen), patch('packages.adapters.card_rating.time.monotonic', return_value=100), patch('packages.adapters.card_rating.time.sleep') as sleep:
            snapshot = CardRatingBlock(source).execute(CardRatingRequest('2026-10-04', list(range(1, 94)))).result
            self.assertEqual([len(body['nmIds']) for body in bodies], [50, 43])
            self.assertEqual(snapshot.request_period, PERIOD)
            self.assertEqual(snapshot.request_period_policy, "last_7_completed_business_days_v1")
            self.assertEqual(snapshot.source_endpoint, "/api/analytics/v2/item-rating")
            self.assertEqual(snapshot.source_field, "data.items[].feedbackRating.current")
            self.assertEqual(snapshot.items[0].card_rating_raw, '4.75123456789123')
            self.assertEqual(snapshot.items[0].card_rating, 4.75123456789123)
            self.assertEqual(snapshot.rating_report_end, '2026-10-03')
            self.assertEqual(fold_rating_star_groups(snapshot.rating_star_groups, range(1, 94)),
                             tuple(histogram(range(1, 94))[key]['total'] for key in ('oneStar', 'twoStar', 'threeStar', 'fourStar', 'fiveStar')))
            sleep.assert_called_once_with(20.0)
        HttpBackedCardRatingSource._last_request_at = None
        for body in bodies:
            self.assertEqual(body['currentPeriod'], PERIOD)
            self.assertEqual(body['orderBy'], {'field': 'feedbackCount', 'mode': 'desc'})
            self.assertFalse(body['isNotIncludeNmsWithoutSales'])
            self.assertFalse(body['onlyShadowedNms'])
            self.assertEqual(body['offset'], 0)
        with self.assertRaises(ValueError):
            source.fetch(CardRatingRequest('2026-10-03', [1]))

    def test_fixed_window_boundaries_and_report_schemas(self):
        runtime = SimpleNamespace(base_url='', token='', timeout_seconds=1)
        for day, expected in [('2026-01-02', {'start': '2025-12-26', 'end': '2026-01-01'}),
                              ('2026-03-02', {'start': '2026-02-23', 'end': '2026-03-01'}),
                              ('2024-03-01', {'start': '2024-02-23', 'end': '2024-02-29'})]:
            now = datetime.fromisoformat(day + 'T12:00:00+00:00')
            source = HttpBackedCardRatingSource(now_factory=lambda: now)
            with patch('packages.adapters.card_rating.load_runtime_config', return_value=runtime), patch.object(source, '_post', return_value={'data': {'items': []}}) as post:
                snapshot = CardRatingBlock(source).execute(CardRatingRequest(day, list(range(1, 95)))).result
                self.assertEqual(snapshot.request_period, expected)
                self.assertEqual(snapshot.observed_at, now.isoformat())
                self.assertEqual(snapshot.covered_count, 0)
                self.assertEqual(len(post.call_args_list), 2)
                self.assertTrue(all(call.args[1]['currentPeriod'] == expected for call in post.call_args_list))
        # Observed report schemas: one completed day can be zero on rated cards;
        # older/day-range positive values coexist with differing feedback counts.
        for ratings, counts in [([0, 0, 0], [0, 0, 0]),
                                ([Decimal('4.75'), Decimal('4.77'), Decimal('4.86')], [22, 20, 19]),
                                ([Decimal('4.75'), Decimal('4.77'), Decimal('4.86')], [73, 98, 111])]:
            items = [{'nmId': i + 1, 'rating': 10, 'feedbackRating': {'current': v, 'percentile': None},
                      'feedbackCount': {'current': counts[i]}} for i, v in enumerate(ratings)]
            source = SimpleNamespace(fetch=lambda request: {'snapshot_date': request.snapshot_date,
                'observed_at': NOW.isoformat(), 'request_period': PERIOD, 'data': {'items': items}})
            snapshot = CardRatingBlock(source).execute(CardRatingRequest('2026-10-04', [1, 2, 3])).result
            self.assertEqual([v.card_rating for v in snapshot.items], [float(v) if v > 0 else None for v in ratings])
            self.assertEqual(snapshot.request_period, PERIOD)

    def test_legacy_unknown_and_empty_report_provenance(self):
        source = SimpleNamespace(fetch=lambda request: {'snapshot_date': request.snapshot_date,
            'observed_at': NOW.isoformat(), 'data': {'items': [{'nmId': 1, 'feedbackRating': {'current': 4.75}}]}})
        legacy = CardRatingBlock(source).execute(CardRatingRequest('2026-10-04', [1])).result
        self.assertIsNone(legacy.request_period)
        slot = SimpleNamespace(slot_key='today_current', column_date='2026-10-04')
        lookups = SimpleNamespace(card_rating_lookup={1: legacy.items[0]}, card_rating_request_period=None,
                                  card_rating_observed_at=legacy.observed_at, card_rating_request_period_policy=None)
        live = SimpleNamespace(statuses=[SimpleNamespace(source_key='card_rating', temporal_slot='today_current', note='')],
                               slot_lookups={'today_current': lookups})
        row = ['SKU', 'SKU:1|card_rating', 4.75]
        explanation = card_rating_presentation(rows=[row], slots=[slot], live_sources=live)[row[1]][slot.column_date]
        self.assertIn('Период запроса старого наблюдения неизвестен', explanation['reason'])
        self.assertNotIn('2026-09-27', explanation['reason'])
        self.assertNotIn('TOTAL', explanation['reason'])
        lookups.card_rating_request_period = {'start': '2026-10-03', 'end': '2026-10-03'}
        known_legacy = card_rating_presentation(rows=[row], slots=[slot], live_sources=live)[row[1]][slot.column_date]
        self.assertIn('2026-10-03 — 2026-10-03', known_legacy['reason'])
        self.assertNotIn('Последние 7', known_legacy['reason'])
        lookups.card_rating_lookup = {}  # An empty successful page still has source provenance.
        lookups.card_rating_request_period = PERIOD
        lookups.card_rating_request_period_policy = "last_7_completed_business_days_v1"
        row[2] = ''
        explanation = card_rating_presentation(rows=[row], slots=[slot], live_sources=live)[row[1]][slot.column_date]
        self.assertEqual(explanation['quality_state'], 'missing')
        self.assertEqual(explanation['source_observed_at'], NOW.isoformat())
        self.assertIn('2026-09-27 — 2026-10-03', explanation['reason'])
        self.assertIn(NOW.isoformat(), explanation['reason'])

    def test_pagination_and_midnight_guard(self):
        runtime = SimpleNamespace(base_url='', token='', timeout_seconds=1)
        source = HttpBackedCardRatingSource(now_factory=lambda: NOW, page_limit=2)
        responses = [{'data': {'items': [{'nmId': 1}, {'nmId': 2}]}}, {'data': {'items': [{'nmId': 3}]}}]
        with patch('packages.adapters.card_rating.load_runtime_config', return_value=runtime), patch.object(source, '_post', side_effect=responses) as post:
            self.assertEqual(len(source.fetch(CardRatingRequest('2026-10-04', [1, 2, 3]))['data']['items']), 3)
            self.assertEqual([call.args[1]['offset'] for call in post.call_args_list], [0, 2])
        source.now_factory = iter([NOW, datetime(2026, 10, 5, 12, tzinfo=timezone.utc)]).__next__
        with patch('packages.adapters.card_rating.load_runtime_config', return_value=runtime), patch.object(source, '_post', return_value={'data': {'items': []}}), self.assertRaises(RuntimeError):
            source.fetch(CardRatingRequest('2026-10-04', [1]))

    def test_group_batches_omitted_skus_and_reconciled_signed_activity(self):
        source = HttpBackedCardRatingSource(now_factory=lambda: NOW, page_limit=2)
        runtime = SimpleNamespace(base_url='', token='', timeout_seconds=1)
        requests = []
        mode = ['valid']
        def post(_runtime, body):
            requests.append(body)
            ids = body['nmIds']
            returned = ids[:-1]  # Observed WB behaviour: inactive SKU omitted.
            counts = histogram(ids)
            if returned:
                counts['oneStar']['current'] = -1
                counts['fiveStar']['current'] = 2
                counts['current'] = 1
            items = [{'nmId': nm, 'feedbackRating': {'current': 4.75123456789123},
                      **{key: {'current': (-1 if key == 'oneStar' else 2 if key == 'fiveStar' else 0)
                               if nm == returned[0] else 0}
                         for key in ('oneStar', 'twoStar', 'threeStar', 'fourStar', 'fiveStar')}}
                     for nm in returned]
            if mode[0] == 'bad_total':
                counts['total'] += 1
            if mode[0] == 'truncated':
                counts['fiveStar']['current'] += 1
                counts['current'] += 1
            if mode[0] == 'page_mismatch' and body['offset']:
                counts['fiveStar']['total'] += 1
                counts['total'] += 1
            return {'data': {'feedbackIncrease': counts,
                             'items': items[body['offset']:body['offset'] + body['limit']]}}
        groups = {'clean': list(range(1, 52)), 'no_frame': [52, 53, 54]}
        request = CardRatingRequest('2026-10-04', list(range(1, 55)), groups)
        with patch('packages.adapters.card_rating.load_runtime_config', return_value=runtime), patch.object(source, '_post', side_effect=post):
            snapshot = CardRatingBlock(source).execute(request).result
            self.assertEqual([len(body['nmIds']) for body in requests if not body['offset']], [50, 1, 3])
            self.assertEqual(snapshot.rating_requested_groups, groups)
            self.assertEqual(snapshot.rating_star_groups['clean']['nm_ids'], groups['clean'])
            self.assertEqual(snapshot.rating_star_groups['clean']['stars'],
                             [histogram(groups['clean'])[key]['total'] for key in ('oneStar', 'twoStar', 'threeStar', 'fourStar', 'fiveStar')])
            self.assertEqual(len(snapshot.items), 51)
            self.assertEqual(snapshot.items[0].card_rating, 4.75123456789123)
            # Lifetime votes for the entirely omitted one-SKU second batch are
            # retained once, although it has no current activity or SKU rating.
            self.assertNotIn(51, [item.nm_id for item in snapshot.items])
            for invalid in ('bad_total', 'truncated', 'page_mismatch'):
                mode[0] = invalid
                rejected = CardRatingBlock(source).execute(request).result
                self.assertIsNone(fold_rating_star_groups(rejected.rating_star_groups, request.nm_ids))
                self.assertEqual(rejected.items[0].card_rating, 4.75123456789123)
            mode[0] = 'valid'
            with self.assertRaises(ValueError):
                source.fetch(CardRatingRequest('2026-10-04', [1, 2], {'a': [1], 'b': [1, 2]}))

    def test_zero_missing_invalid_and_catalog(self):
        source = SyntheticSource()
        source.values = [0, None, 4.86]
        result = CardRatingBlock(source).execute(CardRatingRequest('2026-10-04', [1, 2, 3])).result
        self.assertEqual([item.card_rating for item in result.items], [None, None, 4.86])
        self.assertEqual(result.missing_nm_ids, [1, 2])
        for bad in [True, '4.5', float('nan'), float('inf'), -1, 10]:
            source.values = [bad]
            with self.assertRaises(ValueError):
                CardRatingBlock(source).execute(CardRatingRequest('2026-10-04', [1]))
        metrics = extend_metrics_with_card_rating([])
        self.assertEqual(extend_metrics_with_card_rating(metrics), metrics)
        self.assertEqual(set(_metric_keys_for_source_keys(metrics, source_keys=['card_rating'])), set(KEYS))
        self.assertIn('card_rating', WEB_VITRINA_SOURCE_GROUPS['wb_api']['source_keys'])
        self.assertEqual(_aggregation_method({'metric_format': 'rating'}), 'mean_observed_values')
        self.assertEqual(_resolve_cell_kind_and_formatter(column_id='date:2026-10-04', value=4.75, row_format='rating'), ('number', 'rating'))
        self.assertEqual(_FORMATTER_LIBRARY['rating'].decimals, 2)

    def test_common_cycle_rollover_stale_missing_and_storage(self):
        with TemporaryDirectory() as tmp:
            runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(tmp))
            bundle = json.loads((ROOT/'artifacts/registry_upload_http_entrypoint/input/registry_upload_bundle__fixture.json').read_text())
            self.assertEqual(runtime.ingest_bundle(bundle, activated_at="2026-10-04T12:00:00Z").status, 'accepted')
            seed(runtime, [(item["nm_id"], 1, 0) for item in bundle["config_v2"] if item["enabled"]])
            source = SyntheticSource()
            block = SheetVitrinaV1LivePlanBlock(runtime, card_rating_block=CardRatingBlock(source), now_factory=lambda: NOW)
            # This is the production common collector, including CAS local derivation.
            plan = block.build_plan(as_of_date='2026-10-03', source_keys=['card_rating'], metric_keys=KEYS, execution_mode="manual_operator")
            self.assertEqual(len(source.calls), 1)
            self.assertEqual(source.calls[0].snapshot_date, '2026-10-04')
            rows = {row[1]: row for row in plan.sheets[0].rows}
            nm = source.calls[0].nm_ids[0]
            self.assertEqual(rows[f'SKU:{nm}|card_rating'][2], '')
            self.assertEqual(rows[f'SKU:{nm}|card_rating'][3], 4.75123456789123)
            ratings = [row[3] for key,row in rows.items() if key.startswith('SKU:') and row[3] != '']
            expected_stars = tuple(histogram(source.calls[0].nm_ids)[key]['total']
                                   for key in ('oneStar', 'twoStar', 'threeStar', 'fourStar', 'fiveStar'))
            self.assertEqual(rows['TOTAL|avg_card_rating'][3], rating_from_stars(expected_stars))
            self.assertNotEqual(rows['TOTAL|avg_card_rating'][3], sum(ratings)/len(ratings))
            stored, _ = runtime.load_temporal_source_slot_snapshot(source_key='card_rating', snapshot_date='2026-10-04', snapshot_role='accepted_current_snapshot')
            self.assertEqual(stored.items[0].card_rating_raw, '4.75123456789123')
            self.assertEqual(vars(stored.request_period), PERIOD)
            self.assertEqual(stored.request_period_policy, "last_7_completed_business_days_v1")
            self.assertEqual(stored.source_endpoint, "/api/analytics/v2/item-rating")
            self.assertEqual(stored.source_field, "data.items[].feedbackRating.current")
            explanation = plan.metadata['server_cell_presentation'][f'SKU:{nm}|card_rating']['2026-10-04']
            self.assertEqual(explanation['source_request_period'], PERIOD)
            self.assertIn('2026-09-27 — 2026-10-03', explanation['reason'])
            self.assertIn(NOW.isoformat(), explanation['reason'])
            self.assertNotIn('TOTAL', explanation['reason'])
            total_reason = plan.metadata['server_cell_presentation']['TOTAL|avg_card_rating']['2026-10-04']['reason']
            self.assertIn(f'{stored.covered_count} из {stored.requested_count} запрошенных SKU', total_reason)
            total_evidence = plan.metadata['server_cell_presentation']['TOTAL|avg_card_rating']['2026-10-04']
            self.assertEqual(total_evidence['rating_report_end'], '2026-10-03')
            self.assertEqual(fold_rating_star_groups(total_evidence['rating_star_groups'], source.calls[0].nm_ids), expected_stars)
            # Publish only into this disposable fixture and read actual ready/V3 cells.
            state = runtime.load_current_state()
            expected = runtime.prepare_sheet_vitrina_ready_publication(bundle_version=state.bundle_version, as_of_date=plan.as_of_date)
            state, expected = bind_local_derive_publication(runtime, plan, state, expected)
            runtime.save_sheet_vitrina_ready_snapshot(current_state=state, refreshed_at='2026-10-04T12:00:00Z',
                plan=plan, expected=expected, build_inputs=plan.metadata.get('publication_inputs'))
            reader = SheetVitrinaV1WebVitrinaBlock(runtime=runtime, now_factory=lambda: NOW)
            contract = reader.build(page_route='/test', read_route='/test', as_of_date='2026-10-03',
                output_row_ids=frozenset([f'SKU:{nm}|card_rating', 'TOTAL|avg_card_rating']))
            read_rows = {row.row_id: row for row in contract.rows}
            # Real grouped read entrypoint, with a complete nomenclature roster;
            # the separate broad GROUP smoke has an older incomplete fixture.
            grouped_reader = SheetVitrinaV1WebVitrinaBlock(runtime=runtime, now_factory=lambda: NOW, group_blocks=True)
            entrypoint = RegistryUploadHttpEntrypoint(runtime_dir=runtime.runtime_dir, runtime=runtime, now_factory=lambda: NOW)
            runtime.save_sku_group({'group_key': 'clean', 'label': 'Clean renamed', 'display_order': 1,
                'is_active': True, 'created_at': '2026-10-04T12:00:00Z', 'updated_at': '2026-10-04T12:00:00Z'})
            entrypoint.web_vitrina_block = grouped_reader
            with window_read_context(runtime.db_path, runtime_dir=runtime.runtime_dir):
                grouped_response = entrypoint.handle_sheet_web_vitrina_request(
                    page_route='/test', read_route='/test', date_from='2026-10-04', date_to='2026-10-04')
                grouped_rows = {row['row_id']: row for row in grouped_response['rows']}
                self.assertEqual(grouped_rows['TOTAL|avg_card_rating']['values_by_date']['2026-10-04'], rating_from_stars(expected_stars))
                self.assertEqual(grouped_rows['GROUP:clean|avg_card_rating']['values_by_date']['2026-10-04'], rating_from_stars(expected_stars))
                self.assertEqual(grouped_rows[f'SKU:{nm}|card_rating']['values_by_date']['2026-10-04'], 4.75123456789123)
                group_only = grouped_reader.build(page_route='/test', read_route='/test',
                    date_from='2026-10-04', date_to='2026-10-04',
                    output_row_ids=frozenset(['GROUP:clean|avg_card_rating']))
                self.assertEqual([row.row_id for row in group_only.rows], ['GROUP:clean|avg_card_rating'])
                self.assertEqual(group_only.rows[0].values_by_date['2026-10-04'], rating_from_stars(expected_stars))
                self.assertEqual(group_only.rows[0].presentation_by_date['2026-10-04']['source_observed_at'], NOW.isoformat())
                self.assertEqual(group_only.rows[0].presentation_by_date['2026-10-04']['quality_state'], 'exact')
            research = SheetVitrinaV1ResearchBlock(runtime=runtime, web_vitrina_block=reader, now_factory=lambda: NOW)
            options = research.build_sku_group_comparison_options(page_route='/test', read_route='/test')
            rating_option = next(item for item in options['metric_options'] if item['metric_key'] == 'card_rating')
            self.assertEqual(rating_option['aggregation_method'], 'mean_observed_values')
            self.assertEqual(rating_option['metric_format'], 'rating')
            self.assertEqual(rating_option['metric_label'], 'Рейтинг карточки')

            self.assertEqual(read_rows[f'SKU:{nm}|card_rating'].values_by_date['2026-10-04'], 4.75123456789123)
            self.assertEqual(read_rows['TOTAL|avg_card_rating'].values_by_date['2026-10-03'], '')
            # A newly installed/replaced/removed archive participates in V3
            # identity before rendering, and one pinned read retains its bytes.
            from packages.application.rating_star_history import FIRST_DAY, history_days, rating_star_history_path
            history_path = rating_star_history_path(runtime.runtime_dir)
            archive = {'contract': 'rating_star_history_v1', 'days': {FIRST_DAY: {
                'report_end': '2026-10-04', 'observed_at': '2026-10-05T12:00:00Z',
                'groups': {'clean': {'nm_ids': [nm], 'stars': [1, 0, 0, 0, 9]}},
                'account_stars': [1, 0, 0, 0, 9]}}}
            archive_service = WindowV3Service(reader)
            archive_dates = ['2026-10-04', FIRST_DAY]
            try:
                archive_owner = archive_service._owner_key({'username': 'rating-archive-fixture'})
                absent_manifest = archive_service._build_manifest(archive_dates, archive_owner, Event())
                absent_session = archive_service._sessions[absent_manifest.session_id]
                with window_read_context(runtime.db_path, runtime_dir=runtime.runtime_dir) as context:
                    pinned, _, _, _ = _input_material(context.borrow(runtime.db_path), runtime.runtime_dir,
                        archive_dates, business_date='2026-10-04', default_as_of_date='2026-10-03', context=context)
                    self.assertEqual(pinned['files'][str(history_path.resolve())], 'missing')
                    history_path.write_text(json.dumps(archive))
                    self.assertEqual(history_days(runtime.runtime_dir, [FIRST_DAY]), {})
                    self.assertEqual(context.file_content_digests()[str(history_path.resolve())], 'missing')
                with self.assertRaises(WindowV3Error) as changed:
                    archive_service._build_chunk(absent_session,
                        {'d': 0, 'r': absent_session.row_ids.index('TOTAL|avg_card_rating'), 'n': 1, 'i': [], 'g': ''}, Event())
                self.assertEqual(changed.exception.code, 'window_version_stale')
                installed = archive_service._build_manifest(archive_dates, archive_owner, Event())
                installed_session = archive_service._sessions[installed.session_id]
                self.assertNotEqual(installed_session.content_token, absent_session.content_token)
                with window_read_context(runtime.db_path, runtime_dir=runtime.runtime_dir) as context:
                    material, _, _, _ = _input_material(context.borrow(runtime.db_path), runtime.runtime_dir,
                        archive_dates, business_date='2026-10-04', default_as_of_date='2026-10-03', context=context)
                    pinned_bytes = context.read_file_once(history_path)
                    history_path.unlink()
                    self.assertEqual(context.read_file_once(history_path), pinned_bytes)
                    self.assertEqual(history_days(runtime.runtime_dir, [FIRST_DAY])[FIRST_DAY]['account_stars'], [1, 0, 0, 0, 9])
                    self.assertEqual(context.file_content_digests(), material['files'])
                with self.assertRaises(WindowV3Error) as removed:
                    archive_service._build_chunk(installed_session,
                        {'d': 0, 'r': installed_session.row_ids.index('TOTAL|avg_card_rating'), 'n': 1, 'i': [], 'g': ''}, Event())
                self.assertEqual(removed.exception.code, 'window_version_stale')
                rebuilt = archive_service._build_manifest(archive_dates, archive_owner, Event())
                rebuilt_session = archive_service._sessions[rebuilt.session_id]
                self.assertEqual(rebuilt_session.content_token, absent_session.content_token)
                archive_service._check_input_version(rebuilt_session)
            finally:
                history_path.unlink(missing_ok=True)
                archive_service.close()
            service = WindowV3Service(reader)
            try:
                owner = service._owner_key({'username': 'fixture'})
                manifest = json.loads(service._build_manifest(['2026-10-03', '2026-10-04'], owner, Event()).json_bytes)
                session = service._sessions[manifest['session_id']]
                rating_index = session.row_ids.index(f'SKU:{nm}|card_rating')
                chunk = json.loads(service._build_chunk(session, {'d': 0, 'r': rating_index, 'n': 1, 'i': [], 'g': ''}, Event()).json_bytes)
                cells = chunk['rows'][0]['values']
                self.assertEqual(cells[0][1], '')
                self.assertEqual(cells[1][1], 4.75123456789123)
                self.assertIn('rating', [item['formatter_id'] for item in manifest['table_surface']['formatters']])
            finally:
                service.close()

            old_json = json.dumps(vars(stored), default=lambda obj: vars(obj), sort_keys=True)
            source.fail = True
            failed = block.build_plan(as_of_date='2026-10-03', source_keys=['card_rating'], metric_keys=KEYS, execution_mode="manual_operator")
            self.assertEqual(failed.sheets[0].rows, plan.sheets[0].rows)
            self.assertEqual(failed.metadata['server_cell_presentation'][f'SKU:{nm}|card_rating']['2026-10-04']['quality_state'], 'stale')
            # Group refresh must move only the selected cell's value and quality,
            # including preserved observation time, through persisted ready reads.
            sentinel = {'quality_state': 'missing', 'reason': 'untouched old date'}
            plan.metadata['server_cell_presentation'][f'SKU:{nm}|card_rating']['2026-10-03'] = dict(sentinel)
            plan.metadata['server_cell_presentation']['TOTAL|unrelated'] = {'2026-10-04': {'reason': 'untouched metric'}}
            def verify_group_merge(partial, quality, value):
                merged, _ = _merge_source_group_ready_snapshot(
                    previous_plan=plan, partial_plan=partial, source_group_id='wb_api',
                    source_keys=['card_rating'], metric_keys=KEYS,
                    refreshed_at='2026-10-04T12:01:00Z', previous_refreshed_at='2026-10-04T12:00:00Z',
                    selected_as_of_date='2026-10-04', business_date='2026-10-04')
                presentation = merged.metadata['server_cell_presentation']
                self.assertEqual(presentation[f'SKU:{nm}|card_rating']['2026-10-03'], sentinel)
                self.assertEqual(presentation['TOTAL|unrelated'], plan.metadata['server_cell_presentation']['TOTAL|unrelated'])
                for row in merged.sheets[0].rows:
                    self.assertEqual(row[2], rows[row[1]][2])
                    self.assertEqual(presentation[row[1]]['2026-10-04'], partial.metadata['server_cell_presentation'][row[1]]['2026-10-04'])
                state = runtime.load_current_state()
                expected = runtime.prepare_sheet_vitrina_ready_publication(bundle_version=state.bundle_version, as_of_date=merged.as_of_date)
                state, expected = bind_local_derive_publication(runtime, partial, state, expected)
                runtime.save_sheet_vitrina_ready_snapshot(current_state=state, refreshed_at='2026-10-04T12:01:00Z',
                    plan=merged, expected=expected, build_inputs=merged.metadata.get('publication_inputs'))
                actual = reader.build(page_route='/test', read_route='/test', as_of_date='2026-10-03',
                    output_row_ids=frozenset([f'SKU:{nm}|card_rating', 'TOTAL|avg_card_rating']))
                for row in actual.rows:
                    self.assertEqual(row.presentation_by_date['2026-10-04']['quality_state'], quality)
                    self.assertEqual(row.presentation_by_date['2026-10-04']['source_observed_at'], NOW.isoformat())
                    self.assertEqual(row.presentation_by_date['2026-10-04']['source_request_period'], PERIOD)
                self.assertEqual(next(row for row in actual.rows if row.row_id == f'SKU:{nm}|card_rating').values_by_date['2026-10-04'], value)
                with window_read_context(runtime.db_path, runtime_dir=runtime.runtime_dir):
                    compiler = NativeDatedCompiler(runtime, NOW, '2026-10-03', '2026-10-04', dependency_epoch='rating-history-fixture')
                    current_unit = compiler.compile('2026-10-04')
                    prior_unit = compiler.compile('2026-10-03')
                for row_id in [f'SKU:{nm}|card_rating', 'TOTAL|avg_card_rating']:
                    fields = dict(zip(CELL_FIELDS, current_unit['cells'][row_id]))
                    self.assertEqual(fields['quality_state'], quality)
                    self.assertIn('2026-09-27 — 2026-10-03', fields['quality_reason'])
                    self.assertIn(NOW.isoformat(), fields['quality_reason'])
                    self.assertEqual(prior_unit['cells'][row_id][0], '')
                self.assertEqual(current_unit['cells'][f'SKU:{nm}|card_rating'][0], value)
                service = WindowV3Service(reader)
                try:
                    owner = service._owner_key({'username': 'fixture'})
                    manifest = json.loads(service._build_manifest(['2026-10-04'], owner, Event()).json_bytes)
                    session = service._sessions[manifest['session_id']]
                    indices = [session.row_ids.index(f'SKU:{nm}|card_rating'), session.row_ids.index('TOTAL|avg_card_rating')]
                    days, scoped = service._slice_rows(session, 0, Event(), indices)
                    self.assertEqual(days, ['2026-10-04'])
                    for row in scoped.values():
                        self.assertEqual(row.presentation_by_date['2026-10-04']['quality_state'], quality)
                        self.assertEqual(row.presentation_by_date['2026-10-04']['source_observed_at'], NOW.isoformat())
                    chunk = json.loads(service._build_chunk(session, {'d': 0, 'r': 0, 'n': 2, 'i': indices, 'g': ''}, Event()).json_bytes)
                    self.assertEqual(chunk['rows'][0]['values'][0][1], value)
                    quality_index = chunk['value_encoding']['fields'].index('quality_state') + 1
                    for row in chunk['rows']:
                        self.assertEqual(row['values'][0][quality_index], quality)
                        reason_index = chunk['value_encoding']['fields'].index('quality_reason') + 1
                        self.assertIn('2026-09-27 — 2026-10-03', row['values'][0][reason_index])
                        self.assertIn(NOW.isoformat(), row['values'][0][reason_index])
                finally:
                    service.close()
            verify_group_merge(failed, 'stale', 4.75123456789123)
            # A successful all-missing response supersedes the old observation.
            source.fail = False
            source.values = [None]
            source.empty = True
            missing = block.build_plan(as_of_date='2026-10-03', source_keys=['card_rating'], metric_keys=KEYS, execution_mode="manual_operator")
            self.assertTrue(all(row[3] == '' for row in missing.sheets[0].rows))
            verify_group_merge(missing, 'missing', '')
            # Restore first observation to prove immutable rollover and history.
            runtime.save_temporal_source_slot_snapshot(source_key='card_rating', snapshot_date='2026-10-04', snapshot_role='accepted_current_snapshot', captured_at="2026-10-04T12:00:00Z", payload=stored)
            block.now_factory = lambda: datetime(2026, 10, 5, 12, tzinfo=timezone.utc)
            tomorrow = block.build_plan(as_of_date='2026-10-04', source_keys=['card_rating'], metric_keys=KEYS, execution_mode="manual_operator")
            self.assertEqual(tomorrow.sheets[0].rows[0][2], plan.sheets[0].rows[0][3])
            state = runtime.load_current_state()
            expected = runtime.prepare_sheet_vitrina_ready_publication(bundle_version=state.bundle_version, as_of_date=tomorrow.as_of_date)
            state, expected = bind_local_derive_publication(runtime, tomorrow, state, expected)
            runtime.save_sheet_vitrina_ready_snapshot(current_state=state, refreshed_at='2026-10-05T12:00:00Z',
                plan=tomorrow, expected=expected, build_inputs=tomorrow.metadata.get('publication_inputs'))
            reader.now_factory = block.now_factory
            past_contract = reader.build(page_route='/test', read_route='/test', date_from='2026-10-04', date_to='2026-10-04',
                output_row_ids=frozenset([f'SKU:{nm}|card_rating', 'TOTAL|avg_card_rating']))
            self.assertEqual(next(row for row in past_contract.rows if row.row_id == f'SKU:{nm}|card_rating').values_by_date['2026-10-04'], 4.75123456789123)
            # The catalog is materialized on the newest, all-missing day;
            # another requested day still needs the numeric rating formatter.
            with window_read_context(runtime.db_path, runtime_dir=runtime.runtime_dir):
                compiler = NativeDatedCompiler(runtime, block.now_factory(), '2026-10-04', '2026-10-05', dependency_epoch='rating-history-fixture')
                units = {day: compiler.compile(day) for day in ['2026-10-04', '2026-10-05']}
            history = HistoryStore(Path(tmp) / 'history')
            vector = {'coverage': 'complete_frozen_native_v1', 'epoch': 'rating-history-fixture', 'dates': {day: digest(unit) for day, unit in units.items()}}
            history.update(vector=vector, catalog=compiler.catalog, compile_day=units.__getitem__, revalidate=lambda: vector)
            history_page = read_history_page(history, date_from='2026-10-04', date_to='2026-10-05')
            self.assertIn('rating', {item['formatter_id'] for item in history_page['table_surface']['formatters']})
            history_rating = next(row for row in history_page['table_surface']['rows'] if row['row_id'] == 'TOTAL|avg_card_rating')
            day_column = next(i for i, column in enumerate(history_page['table_surface']['columns']) if column['id'] == 'date:2026-10-04')
            history_cell = next(cell for cell in history_rating['values'] if cell[0] == day_column)
            self.assertIn('2026-09-27 — 2026-10-03', history_cell[CELL_FIELDS.index('quality_reason') + 1])
            self.assertIn(NOW.isoformat(), history_cell[CELL_FIELDS.index('quality_reason') + 1])
            service = WindowV3Service(reader)
            try:
                owner = service._owner_key({'username': 'fixture'})
                manifest = json.loads(service._build_manifest(['2026-10-04'], owner, Event()).json_bytes)
                session = service._sessions[manifest['session_id']]
                indices = [session.row_ids.index(f'SKU:{nm}|card_rating'), session.row_ids.index('TOTAL|avg_card_rating')]
                chunk = json.loads(service._build_chunk(session, {'d': 0, 'r': 0, 'n': 2, 'i': indices, 'g': ''}, Event()).json_bytes)
                self.assertEqual(chunk['rows'][0]['values'][0][1], 4.75123456789123)
                self.assertEqual(chunk['rows'][1]['values'][0][1], rows['TOTAL|avg_card_rating'][3])
            finally:
                service.close()

            after, _ = runtime.load_temporal_source_slot_snapshot(source_key='card_rating', snapshot_date='2026-10-04', snapshot_role='accepted_current_snapshot')
            self.assertEqual(json.dumps(vars(after), default=lambda obj: vars(obj), sort_keys=True), old_json)
            # Legacy persisted registry/read contract gets built-ins as blank rows.
            metrics = {m.metric_key:m for m in _effective_web_vitrina_metrics(runtime.load_current_state().metrics_v2)}
            old_rows = include_card_rating_rows([], config=runtime.load_current_state().config_v2, dates=['2026-10-01'], metrics=metrics)
            self.assertTrue(old_rows)
            self.assertTrue(all(row.values_by_date['2026-10-01'] == '' for row in old_rows))
            self.assertEqual({row.metric_key for row in old_rows}, set(KEYS))
            catalog = _catalog_core_rows(_HeaderScan([], frozenset(['2026-10-01']), False),
                block=SimpleNamespace(runtime=runtime), business_date='2026-10-04', selected_dates=['2026-10-01'])
            catalog = _catalog_finalize_rows(catalog, block=SimpleNamespace(runtime=runtime))
            self.assertTrue(set(KEYS) <= {row.metric_key for row in catalog})
            self.assertTrue(all(not row.values_by_date for row in catalog if row.metric_key in KEYS))
            # Persisted schedules contain timings, never a frozen API source list.
            schedules = SheetVitrinaV1AutoRefreshSchedulesBlock(runtime_dir=Path(tmp), now_factory=lambda: NOW)
            legacy = {'contract_name': 'sheet_vitrina_v1_auto_refresh_schedules', 'contract_version': 'v1',
                'schedules': [{'id': 'legacy', 'enabled': True, 'local_time_hhmm': '10:00',
                    'timezone': 'Asia/Yekaterinburg', 'created_at': '2026-04-20T06:00:00Z',
                    'updated_at': '2026-04-20T06:00:00Z'}]}
            schedules.path.write_text(json.dumps(legacy))
            original = schedules.path.read_bytes()
            self.assertEqual(schedules.get_schedule('legacy')['local_time_hhmm'], '10:00')
            # Run the same full/group collector with other APIs replaced offline.
            for name in ['sales_funnel_history_block', 'sf_period_block', 'spp_block',
                         'stocks_block', 'ads_compact_block', 'fin_report_daily_block',
                         'prices_snapshot_block', 'ads_bids_block']:
                setattr(block, name, SimpleNamespace(execute=lambda request: SimpleNamespace(result=None)))
            block.now_factory = lambda: NOW
            requests_before = len(source.calls)
            group_sources = set(WEB_VITRINA_SOURCE_GROUPS['wb_api']['source_keys'])
            group_live = block._load_live_sources(enabled_config=[item for item in runtime.load_current_state().config_v2 if item.enabled],
                temporal_slots=plan.temporal_slots, cost_price_state=None, source_keys=group_sources)
            self.assertEqual(len(source.calls), requests_before + 1)
            self.assertIn('card_rating', {status.source_key for status in group_live.statuses})
            self.assertEqual(schedules.path.read_bytes(), original)

            # Group aggregation folds the exact group's review counts.
            source.empty = False
            source.values = [4.75, 3.87, None]
            block.now_factory = lambda: NOW
            config = [item for item in runtime.load_current_state().config_v2 if item.enabled]
            slots = plan.temporal_slots
            live = block._load_live_sources(config, slots, None, execution_mode='manual_operator', current_web_source_sync_note=None, source_keys={'card_rating'})
            evaluator = _MetricEvaluator(enabled_config=config, metrics_by_key=metrics, formulas_by_id={}, live_sources=live)
            for group, members in evaluator.grouped_config.items():
                stars = fold_rating_star_groups(live.slot_lookups['today_current'].rating_star_groups,
                                               [item.nm_id for item in members])
                self.assertEqual(evaluator.resolve_group('avg_card_rating', group, 'today_current'), rating_from_stars(stars))

            # Read a genuinely persisted pre-provenance payload through the same
            # accepted/lookup/ready path; do not infer today's seven-day policy.
            legacy_payload = {key: value for key, value in vars(stored).items()
                              if key not in {'request_period', 'request_period_policy', 'source_endpoint', 'source_field',
                                             'rating_star_groups', 'rating_report_end'}}
            runtime.save_temporal_source_slot_snapshot(source_key='card_rating', snapshot_date='2026-10-04',
                snapshot_role='accepted_current_snapshot', captured_at="2026-10-04T12:00:00Z", payload=legacy_payload)
            source.fail = True
            legacy_plan = block.build_plan(as_of_date='2026-10-03', source_keys=['card_rating'], metric_keys=KEYS, execution_mode="manual_operator")
            self.assertEqual(next(row for row in legacy_plan.sheets[0].rows if row[1] == 'TOTAL|avg_card_rating')[3], '')
            state = runtime.load_current_state()
            expected = runtime.prepare_sheet_vitrina_ready_publication(bundle_version=state.bundle_version, as_of_date=legacy_plan.as_of_date)
            state, expected = bind_local_derive_publication(runtime, legacy_plan, state, expected)
            runtime.save_sheet_vitrina_ready_snapshot(current_state=state, refreshed_at='2026-10-04T12:02:00Z',
                plan=legacy_plan, expected=expected, build_inputs=legacy_plan.metadata.get('publication_inputs'))
            reader.now_factory = lambda: NOW
            legacy_read = reader.build(page_route='/test', read_route='/test', as_of_date='2026-10-03',
                output_row_ids=frozenset([f'SKU:{nm}|card_rating']))
            legacy_row = legacy_read.rows[0]
            self.assertEqual(legacy_row.values_by_date['2026-10-04'], 4.75123456789123)
            presentation = legacy_row.presentation_by_date['2026-10-04']
            self.assertIsNone(presentation['source_request_period'])
            self.assertIn('Период запроса старого наблюдения неизвестен', presentation['reason'])
            self.assertNotIn('Последние 7', presentation['reason'])
            self.assertEqual(presentation['source_observed_at'], NOW.isoformat())


if __name__ == '__main__':
    unittest.main()
