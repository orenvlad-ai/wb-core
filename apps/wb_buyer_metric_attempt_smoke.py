#!/usr/bin/env python3
"""Fresh buyer pair and failed current discount keep independent Ready/History evidence."""
from datetime import datetime
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apps import sheet_vitrina_v1_spp_proxy_integration_smoke as fixture
from apps.sheet_vitrina_v1_authenticated_buyer_ready_smoke import _record_run
from apps.ff_stock_ledger_smoke import _seed_nomenclature
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.wb_buyer_authenticated_observations import (
    begin_run, append_observation, finish_run, classify_observation, buyer_projection_scope, load_daily_projection)
from packages.application.web_vitrina_history_compiler import NativeDatedCompiler, digest
from packages.application.web_vitrina_history_store import HistoryStore
from packages.application.web_vitrina_window_read_context import window_read_context
from packages.application.web_vitrina_compact_table import CELL_FIELDS


def main():
    day = fixture.CURRENT_DATE
    nm, other = fixture.REQUESTED_NM_IDS
    with TemporaryDirectory(prefix='buyer-metric-attempt-') as directory:
        runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(directory) / 'runtime')
        assert runtime.ingest_bundle(fixture._bundle(), activated_at=fixture.ACTIVATED_AT).status == 'accepted'
        _seed_nomenclature(runtime, fixture.REQUESTED_NM_IDS)
        _record_run(runtime, run_id='earlier-good', auth_reference='same-auth', timestamp=day + 'T08:01:00Z',
                    observed_nm_ids={nm, other})
        entry = fixture._build_entrypoint(runtime=runtime, now_factory=fixture._MutableNowFactory(day + 'T08:11:00Z'),
                                          scenario=fixture._SppProxyScenario(mode='valid'))
        initial = entry._run_sheet_refresh(as_of_date=fixture.AS_OF_DATE, log=None, execution_mode=fixture.EXECUTION_MODE_AUTO_DAILY)
        assert initial['status'] == 'success', initial
        begin_run(runtime, run_id='fresh-pair-skew', started_at=day + 'T08:10:00Z', requested_nm_ids=[nm, other])
        for current_nm in (nm, other):
            observed = classify_observation(nm_id=current_nm, buyer={
                'status': 'observed', 'session_status': 'authenticated_surface', 'authenticated_session_proof': True,
                'measured_at': day + 'T08:10:00Z', 'wallet_price': 149 if current_nm == nm else 155,
                'normal_price': 154 if current_nm == nm else 160, 'auth_run_reference': 'same-auth',
                'profile_reference': 'fixture-profile'}, seller={'currency': 'RUB',
                'measured_at': day + ('T08:04:59Z' if current_nm == nm else 'T08:10:00Z'),
                'sizes': [{'sizeID': 1, 'price': 180 if current_nm == nm else 200,
                           'discountedPrice': 180 if current_nm == nm else 200}]})
            append_observation(runtime, run_id='fresh-pair-skew', observation=observed)
        finish_run(runtime, run_id='fresh-pair-skew', finished_at=day + 'T08:10:01Z', status='completed')
        stage = {'status': 'complete', 'reason': 'complete', 'pending_nm_ids': [],
            'auth_run_reference': 'same-auth', 'profile_reference': 'fixture-profile',
            'item_states': [{'nm_id': current_nm, 'state': 'observed', 'reason': '',
                'discount_reason': 'seller_buyer_timestamp_skew' if current_nm == nm else '',
                'attempted_at': day + 'T08:10:00Z', 'last_observation_at': day + 'T08:10:00Z',
                'origin_slot': 'slot-second', 'run_id': 'fresh-pair-skew'} for current_nm in (nm, other)]}
        with buyer_projection_scope(publication_key='second-slot-seller-skew', business_date=day,
                cutoff_at=day + 'T08:11:00Z', slot_started_at=day + 'T08:09:00Z', stage_result=stage):
            projection = load_daily_projection(runtime, day, [nm, other])
            assert projection['kind'] == 'incomplete' and projection['covered_count'] == 2
            refreshed = entry._run_sheet_source_group_refresh(source_group_id='wb_buyer_authenticated',
                selected_as_of_date=day, target_snapshot_as_of_date=fixture.AS_OF_DATE, log=None)
            assert refreshed['status'] == 'success', refreshed
        ready = runtime.load_sheet_vitrina_ready_snapshot(as_of_date=fixture.AS_OF_DATE)
        rows = fixture._data_rows(ready)
        index = 2 + ready.date_columns.index(day)
        for key, value in (('buyer_wallet_price_rub', 149), ('buyer_nonwallet_price_rub', 154), ('effective_nonwallet_discount', .2)):
            assert rows[f'SKU:{nm}|{key}'][index] == value
        presentations = ready.metadata['server_cell_presentation']
        wallet = presentations[f'SKU:{nm}|buyer_wallet_price_rub'][day]
        discount = presentations[f'SKU:{nm}|effective_nonwallet_discount'][day]
        total = presentations['TOTAL|avg_effective_nonwallet_discount'][day]
        assert wallet['slot_state'] == 'complete' and wallet['source_observed_at'] == day + 'T08:10:00Z'
        assert 'seller_buyer_timestamp_skew' not in wallet['reason']
        assert discount['slot_state'] == 'partial' and discount['source_observed_at'] == day + 'T08:01:00Z'
        assert 'seller_buyer_timestamp_skew' in discount['reason']
        assert discount['source_provenance']['metric_observations'][0]['observation_reference'] == f'earlier-good:{nm}'
        assert total['slot_state'] == 'partial' and total['fresh_in_slot_count'] == 1 and total['requested_count'] == 2
        with window_read_context(runtime.db_path, runtime_dir=runtime.runtime_dir):
            compiler = NativeDatedCompiler(runtime, datetime.fromisoformat(day + 'T08:11:00+00:00'), day, day,
                                            dependency_epoch='buyer-independent-attempt')
            unit = compiler.compile(day)
            store = HistoryStore(Path(directory) / 'history', max_rows=10000)
            vector = {'coverage': 'complete_frozen_native_v1', 'epoch': 'buyer-independent-attempt', 'dates': {day: digest(unit)}}
            assert store.update(vector=vector, catalog=compiler.catalog, compile_day=lambda _: unit, revalidate=lambda: vector)['status'] == 'published'
        history = store.read(date_from=day, date_to=day, scope='sku',
            row_ids=[f'SKU:{nm}|buyer_wallet_price_rub', f'SKU:{nm}|effective_nonwallet_discount'], limit=2)
        by_id = {row['row_id']: row for row in history['rows']}
        for key, expected_state, time in (('buyer_wallet_price_rub', 'complete', day + 'T08:10:00Z'),
                                           ('effective_nonwallet_discount', 'partial', day + 'T08:01:00Z')):
            row = by_id[f'SKU:{nm}|{key}']
            proof = row['source_provenance_by_date'][day]
            assert proof['slot_state'] == expected_state
            cell = dict(zip(CELL_FIELDS, row['cells'][day]))
            assert cell['quantity_source_observed_at'] == time
            if key == 'effective_nonwallet_discount':
                assert 'seller_buyer_timestamp_skew' in cell['presentation_reason']
                assert proof['current_slot_metric_states'][0]['reason'] == 'seller_buyer_timestamp_skew'
    print('wb_buyer_metric_attempt_smoke: OK')


if __name__ == '__main__':
    main()
