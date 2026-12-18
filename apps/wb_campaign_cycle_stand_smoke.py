"""Disposable real cycle worker, Ready and History with loopback campaign HTTP.

All unrelated providers and finance/FBS/warehouse callbacks use the established
fixed domain fixture. The HTTP adapter, source acceptance, actual operator
thread, cycle receipts, Ready publication and History compiler run unchanged.
On macOS only Linux /proc identity is represented by a deterministic identity;
this is not a Linux owned History-child or production acceptance proof.
"""
from contextlib import nullcontext
from copy import deepcopy
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sys
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apps import sheet_vitrina_v1_cycle_wiring_smoke as wiring
from apps import sheet_vitrina_v1_closed_backlog_smoke as fixture
from apps.sheet_vitrina_v1_current_snapshot_acceptance_smoke import _data_rows, _status_rows, _today_value
from packages.adapters.ads_bids_block import HttpBackedAdsBidsSource
from packages.application.ads_bids_block import AdsBidsBlock
from packages.application.business_data_heavy_admission import heavy_admission_status
from packages.application.business_data_procedure_admission import admission_idle
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint as Entry, SheetVitrinaV1OperatorJobStore
from packages.application.sheet_vitrina_v1_cycle import CycleReceiptStore, STAGES
from packages.application.sheet_vitrina_v1_ads import SheetVitrinaV1AdsBlock
from packages.application.stock_monitor import StockMonitorService
from packages.application.stock_monitor_market import build_market
from packages.application import sheet_vitrina_v1_live_plan as live


class CampaignHttp:
    """Two overlapping campaigns: losing the expensive one still covers every SKU."""
    def __init__(self, nm_ids):
        self.nm_ids, self.mode, self.calls = nm_ids, 'normal', []
        self.search_only = False
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                parsed = urlsplit(self.path)
                query = parse_qs(parsed.query)
                state.calls.append((parsed.path, query))
                if parsed.path == '/adv/v1/promotion/count':
                    body = {'all': 3, 'adverts': [
                        {'type': 9, 'status': 9, 'count': 2, 'advert_list': [{'advertId': 9101}, {'advertId': 9102}]},
                        {'type': 9, 'status': 11, 'count': 1, 'advert_list': [{'advertId': 9103}]},
                    ]}
                elif parsed.path == '/api/advert/v2/adverts':
                    body = {'adverts': [state.advert(9101, 'v2'), state.advert(9102, 'v2')]}
                elif parsed.path == '/api/advert/v3/adverts':
                    if query.get('next') == ['stand-page-2']:
                        adverts = [] if state.mode == 'partial' else [state.advert(9102, 'v3')]
                        if '11' in query.get('statuses', [''])[0].split(','):
                            adverts.append(state.advert(9103, 'v3'))
                        body = {'adverts': adverts, 'next': ''}
                    else:
                        body = {'adverts': [state.advert(9101, 'v3')], 'next': 'stand-page-2'}
                else:
                    self.send_error(400, 'unexpected stand endpoint')
                    return
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}'

    def advert(self, identity, version):
        search, recommendations = (12300, 9700) if identity == 9102 else (1100, 700)
        status = 11 if identity == 9103 else 9
        placements = ['search'] if self.search_only else ['search', 'recommendations']
        if version == 'v2':
            return {'id': identity, 'status': status, 'bid_type': 'manual',
                'settings': {'placements': {'search': True, 'recommendations': True}},
                'nm_settings': [{'nm_id': nm, 'bids_kopecks': {'search': search, 'recommendations': recommendations}} for nm in self.nm_ids]}
        return {'advertId': identity, 'status': status, 'currency': 'RUB',
            'settings': {'name': f'synthetic-{identity}', 'paymentType': 'cpm', 'placements': placements},
            'nms': [{'nmId': nm, 'bids': [{'type': place, 'value': {'search': search, 'recommendations': recommendations}[place]}
                for place in placements]} for nm in self.nm_ids]}

    def close(self):
        self.server.shutdown()
        self.thread.join(5)
        self.server.server_close()


class StandEntry(wiring.FixedDomainEntry):
    _start_sheet_cycle_job = Entry._start_sheet_cycle_job

    def __init__(self, case):
        super().__init__(case)
        self.activated_at_factory = lambda: fixture.STAMP
        self.operator_jobs = SheetVitrinaV1OperatorJobStore(self.activated_at_factory, runtime_dir=self.runtime.runtime_dir)
        self.operator_jobs.enable_snapshot_admission(self.runtime.runtime_dir)
        self._sheet_cycle_lock = threading.RLock()
        # Keep the source family's WAL handles on the fixture's main thread.
        self._native_fixture = case.native()

    def _cycle_history(self, *args, **kwargs):
        with patch.object(self.case, 'native', return_value=self._native_fixture):
            return super()._cycle_history(*args, **kwargs)


class CampaignCycleStand(unittest.TestCase):
    def setUp(self):
        self.wiring = wiring.WiringTests()
        with patch.object(fixture, 'heavy_admitted', return_value=nullcontext()):
            self.wiring.setUp()
        self.addCleanup(self.wiring.doCleanups)
        self.case = self.wiring.case
        if sys.platform != 'linux':
            identity = patch('packages.application.web_vitrina_snapshot_admission.process_identity', return_value='fixture:start')
            identity.start()
            self.addCleanup(identity.stop)
        self.http = CampaignHttp(self.case.nm_ids)
        self.addCleanup(self.http.close)
        env = patch.dict(os.environ, {'WB_API_TOKEN': 'synthetic-loopback-token', 'WB_ADVERT_API_BASE_URL': self.http.url})
        env.start()
        self.addCleanup(env.stop)
        # The cycle excludes this independent tail; its real ads loader is
        # exercised separately in the market partial-catalog test below.
        tail = patch.object(Entry, '_cycle_stock_monitor_tail', return_value=None)
        tail.start()
        self.addCleanup(tail.stop)
        original_connect = socket.socket.connect

        def loopback_only(sock, address):
            if not isinstance(address, tuple) or address[0] not in {'127.0.0.1', '::1'}:
                raise AssertionError(f'non-loopback network prohibited: {address!r}')
            return original_connect(sock, address)

        network = patch.object(socket.socket, 'connect', loopback_only)
        network.start()
        self.addCleanup(network.stop)
        self.entry = StandEntry(self.case)
        self.runtime = self.case.runtime
        self.config = self.wiring.config

    def run_slot(self, key, hour=0):
        now = fixture.NOW + timedelta(hours=hour)
        self.entry.now_factory = self.case.block.now_factory = lambda: now
        # The HTTP adapter stamps the response independently from the cycle.
        # Keep the observation on the fixture clock, including the later slot.
        with patch('packages.adapters.ads_bids_block.datetime') as bid_clock, patch.object(
                self.entry.source_adapter, 'collect_sources', wraps=self.entry.source_adapter.collect_sources) as collect:
            bid_clock.now.return_value = now
            accepted = self.entry._start_sheet_cycle_job(request_key=key, slot_utc=now.isoformat(), history_config=self.config)
            worker = self.entry.operator_jobs._threads[accepted['job_id']]
            worker.join(180)
            self.assertEqual(collect.call_count, 1)
            self.assertEqual(collect.call_args.kwargs['execution_mode'], 'auto_daily')
            self.assertEqual(set(collect.call_args.kwargs), {'as_of_date', 'execution_mode', 'log'})
        self.assertFalse(worker.is_alive(), 'isolated cycle worker did not terminate')
        receipt = CycleReceiptStore(self.runtime.runtime_dir, lambda: fixture.STAMP).read(accepted['cycle_id'])
        self.assertEqual(tuple(stage['stage'] for stage in receipt['stages']), STAGES)
        self.assertIn(receipt['status'], {'complete', 'degraded'}, receipt)
        self.assertEqual(self.runtime.load_sheet_vitrina_ready_snapshot().as_of_date, '2026-04-19')
        self.assertEqual(self.entry.history_store._current()['current'], receipt['final_versions']['history_edition'])
        self.assertTrue(heavy_admission_status(self.runtime.runtime_dir)['idle'])
        self.assertTrue(admission_idle(self.runtime.runtime_dir)['idle'])
        self.assertFalse(list((self.runtime.runtime_dir / 'finished-snapshot-api-jobs').glob('job-*.json')))
        return receipt

    def ads_slot(self, receipt):
        api = next(stage for stage in receipt['stages'] if stage['stage'] == 'api_sources')
        return next(slot for slot in json.loads(api['versions']['source_capture_outcomes'])
            if slot['source_key'] == 'ads_bids' and slot['temporal_slot'] == live.TEMPORAL_SLOT_TODAY_CURRENT)

    def accepted_ads(self):
        return self.runtime.load_temporal_source_slot_snapshot(source_key='ads_bids', snapshot_date='2026-04-20', snapshot_role=live.TEMPORAL_ROLE_ACCEPTED_CURRENT)

    def assert_positive_bids(self):
        plan = self.runtime.load_sheet_vitrina_ready_snapshot()
        rows = _data_rows(plan)
        for nm in self.case.nm_ids:
            self.assertEqual(_today_value(rows[f'SKU:{nm}|ads_bid_search']), 123.0)
        accepted, _ = self.accepted_ads()
        self.assertEqual({item.nm_id for item in accepted.items}, set(self.case.nm_ids))
        for item in accepted.items:
            self.assertEqual(item.ads_bid_search, 123.0)
            self.assertEqual(item.ads_bid_recommendations, 97.0)
        return plan

    def check_full(self, version):
        with patch.dict(os.environ, {'WB_CAMPAIGN_DETAILS_VERSION': version}):
            self.case.block.ads_bids_block = AdsBidsBlock(HttpBackedAdsBidsSource(batch_sleep_seconds=0))
            receipt = self.run_slot('campaign-stand-' + version)
            self.assertEqual(self.ads_slot(receipt)['policy'], 'accepted_complete')
            self.assert_positive_bids()
            accepted, _ = self.accepted_ads()
            evidence = live._payload_diagnostics(accepted)
            self.assertEqual(evidence['source_observed_at'], fixture.NOW.isoformat())
            self.assertIs(evidence['campaign_roster_complete'], True)
            self.assertCountEqual(evidence['active_search_nm_ids'], self.case.nm_ids)
            self.assertEqual(len(accepted.items), len(self.case.nm_ids))
            self.assertEqual(len(self.entry.history_store.edition()['days']), 16)
            before = deepcopy(self.http.calls)
            repeat = self.entry._start_sheet_cycle_job(request_key='campaign-stand-' + version, slot_utc=fixture.NOW.isoformat(), history_config=self.config)
            self.assertEqual(repeat['cycle_id'], receipt['cycle_id'])
            self.assertEqual(repeat['status'], receipt['status'])
            self.assertEqual(self.http.calls, before)
            if version == 'v3':
                requests = [query for path, query in self.http.calls if path == '/api/advert/v3/adverts']
                self.assertEqual(len(requests), 2)
                self.assertEqual(requests[0], {'statuses': ['9'], 'limit': ['50']})
                self.assertEqual(requests[1], {'statuses': ['9'], 'limit': ['50'], 'next': ['stand-page-2']})
                self.assertFalse(any(path == '/api/advert/v2/adverts' for path, _ in self.http.calls))
            return receipt

    def test_v2_full_actual_worker_ready_history_and_repeat(self):
        self.check_full('v2')

    def test_v3_full_partial_preserves_accepted_bids_and_idle(self):
        self.check_full('v3')
        before = self.accepted_ads()
        self.http.mode = 'partial'
        self.http.calls.clear()
        with patch.dict(os.environ, {'WB_CAMPAIGN_DETAILS_VERSION': 'v3'}):
            receipt = self.run_slot('campaign-stand-v3-partial', hour=3)
        slot = self.ads_slot(receipt)
        self.assertEqual(slot['policy'], 'accepted_retained')
        self.assertEqual(slot['latest_attempt_kind'], 'error')
        self.assertTrue(slot['accepted'])
        self.assertEqual(self.accepted_ads(), before, 'partial campaign catalog overwrote last accepted bids')
        plan = self.assert_positive_bids()
        status = _status_rows(plan)['ads_bids[today_current]']
        self.assertIn('accepted_current_preserved_after_invalid_attempt', str(status[10]))
        self.assertIn('missing IDs [9102]', str(status[10]))
        self.assertEqual(len([path for path, _ in self.http.calls if path == '/api/advert/v3/adverts']), 2)

    def test_v3_partial_without_accepted_state_is_unavailable_not_zero(self):
        self.http.mode = 'partial'
        with patch.dict(os.environ, {'WB_CAMPAIGN_DETAILS_VERSION': 'v3'}):
            self.case.block.ads_bids_block = AdsBidsBlock(HttpBackedAdsBidsSource(batch_sleep_seconds=0))
            receipt = self.run_slot('campaign-stand-v3-first-partial')
        slot = self.ads_slot(receipt)
        self.assertEqual(slot['policy'], 'unavailable')
        self.assertFalse(slot['accepted'])
        self.assertFalse(slot['accepted_digest'])
        self.assertIsNone(self.accepted_ads()[0])
        plan = self.runtime.load_sheet_vitrina_ready_snapshot()
        status = _status_rows(plan)['ads_bids[today_current]']
        self.assertNotEqual(status[1], 'success')
        self.assertIn('missing IDs [9102]', str(status[10]))
        rows = _data_rows(plan)
        for nm in self.case.nm_ids:
            self.assertIn(_today_value(rows[f'SKU:{nm}|ads_bid_search']), (None, ''))

    def test_stock_monitor_real_ads_block_partial_catalog_is_stale_or_unknown(self):
        self.http.search_only = True
        service = StockMonitorService(runtime=self.runtime, now_factory=lambda: fixture.NOW)
        with patch.dict(os.environ, {'WB_CAMPAIGN_DETAILS_VERSION': 'v3'}):
            with service.market_refresh_scope():
                complete = build_market(self.runtime, nm_ids=self.case.nm_ids, today='2026-04-20',
                    previous={}, ads_loader=service._load_market_ads)
            self.assertIsInstance(service._market_ads, SheetVitrinaV1AdsBlock)
            for nm in self.case.nm_ids:
                self.assertEqual(complete[nm]['cpm_bid']['status'], 'ambiguous')
                self.assertEqual({row['advert_id'] for row in complete[nm]['cpm_bid']['details']}, {9101, 9102})
                self.assertEqual({row['bid'] for row in complete[nm]['cpm_bid']['details']}, {11.0, 123.0})
            full_cache = deepcopy(service._market_ads._campaign_cache)
            original_stamp = '2026-04-20T07:00:00Z'
            previous = {nm: {'cpm_bid': {'value': 123.0, 'captured_at': original_stamp,
                'status': 'ready', 'source': 'ads_placement_index', 'warning': ''}} for nm in self.case.nm_ids}
            self.http.mode = 'partial'
            self.http.calls.clear()
            with service.market_refresh_scope():
                retained = build_market(self.runtime, nm_ids=self.case.nm_ids, today='2026-04-20',
                    previous=previous, ads_loader=service._load_market_ads)
                # The same failed batch is reused by the second monitor period.
                unknown = build_market(self.runtime, nm_ids=self.case.nm_ids, today='2026-04-20',
                    previous={}, ads_loader=service._load_market_ads)
            self.assertTrue(service._market_ads_failed)
            self.assertEqual(service._market_ads._campaign_cache, full_cache)
            self.assertEqual(len(self.http.calls), 3)  # count + first + terminal page
            self.assertEqual([query['statuses'] for path, query in self.http.calls if path.endswith('/v3/adverts')],
                [['4,9,11'], ['4,9,11']])
            for nm in self.case.nm_ids:
                stale = retained[nm]['cpm_bid']
                self.assertEqual((stale['status'], stale['value'], stale['captured_at']),
                    ('stale', 123.0, original_stamp))
                self.assertTrue(stale['warning'])
                unavailable = unknown[nm]['cpm_bid']
                self.assertIn(unavailable['status'], {'missing', 'unknown'})
                self.assertIsNone(unavailable['value'])
                self.assertTrue(unavailable['warning'])
                self.assertNotEqual(stale['value'], 11.0, 'partial lower campaign bid became current')


if __name__ == '__main__':
    unittest.main()
