#!/usr/bin/env python3
"""Local queue/owner regression and genuine Linux inherited-reader acceptance."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from packages.application import wb_buyer_cycle_stage as stage
from packages.application.business_data_heavy_admission import heavy_admitted, HeavyAdmissionLease, HeavyAdmissionBusy
from apps import wb_buyer_chrome_price as chrome


class Clock:
    def __init__(self):
        self.value = datetime(2026, 12, 7, 1, tzinfo=timezone.utc)
        self.ticks = 0.0
    def now(self):
        return self.value
    def mono(self):
        return self.ticks
    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)
        self.ticks += seconds


class Seller:
    def fetch(self, request):
        return {'data': {'listGoods': [{'nmID': nm, 'discount': 0, 'clubDiscount': 0,
            'sizes': [{'sizeID': 1, 'price': 500, 'discountedPrice': 500, 'clubDiscountedPrice': 500}]}
            for nm in request.nm_ids]}}


class StageSmoke(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.runtime = SimpleNamespace(runtime_dir=self.root, db_path=self.root / 'op.sqlite3')
        sqlite3.connect(self.runtime.db_path).close()
        self.clock = Clock()
        self.selector = patch.object(stage.schedule, 'load_selector', return_value={'profile': stage.schedule.PROFILE})
        self.selector.start()
        self.addCleanup(self.selector.stop)
        self.addCleanup(self.temp.cleanup)
        with heavy_admitted(self.root, operation='switch'):
            stage.switch_owner(self.runtime, mode='cycle', budget_seconds=5, reserve_seconds=30, now=self.clock.now)
        self.calls = []
    def read(self, ids, **kwargs):
        self.calls.append(ids)
        return [{'nm_id': nm, 'measured_at': self.clock.now().isoformat(), 'status': 'observed',
                 'wallet_price': 390, 'normal_price': 400, 'session_status': 'authenticated_surface',
                 'authenticated_session_proof': True, 'currency': 'RUB'} for nm in ids]
    def run_stage(self, **options):
        values = dict(cycle_id='cycle', slot_utc=self.clock.now().isoformat(), business_date='2026-12-07',
            publication_cutoff=self.clock.now() + timedelta(hours=3), requested_nm_ids=[1, 2, 3],
            priority_nm_ids=[3], profile_reference='profile', auth_run_reference='auth',
            buyer_read=self.read, seller_source=Seller(), now=self.clock.now, monotonic=self.clock.mono)
        values.update(options)
        with heavy_admitted(self.root, operation='cycle'):
            return stage.collect_cycle_stage(self.runtime, **values)
    def test_full_queue_and_same_slot_idempotency(self):
        result = self.run_stage()
        self.assertEqual(self.calls, [[3, 1, 2]])
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(self.run_stage(cycle_id='manual'), result)
        self.assertEqual(len(self.calls), 1)
        with stage.connect(self.runtime) as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM wb_buyer_authenticated_observations').fetchone()[0], 3)
    def test_partial_next_slot_prioritizes_tail(self):
        def one_batch(ids, **kwargs):
            rows = self.read(ids)
            self.clock.advance(5)
            return rows
        first_slot = self.clock.now().isoformat()
        result = self.run_stage(requested_nm_ids=list(range(1, 71)), priority_nm_ids=list(range(1, 71)), buyer_read=one_batch)
        self.assertEqual(result['pending_nm_ids'], list(range(41, 71)))
        self.clock.advance(3 * 3600 - 5)
        second = self.run_stage(requested_nm_ids=list(range(1, 71)), priority_nm_ids=list(range(1, 71)))
        self.assertEqual(self.calls[1][:30], list(range(41, 71)))
        self.assertEqual(second['pending_nm_ids'], [])
        with stage.connect(self.runtime) as con:
            origin = con.execute('SELECT origin_slot FROM wb_buyer_cycle_queue WHERE slot_key=? AND nm_id=41', (second['slot_key'],)).fetchone()[0]
        self.assertEqual(origin, first_slot)
        self.assertEqual(self.run_stage(slot_utc=first_slot)['pending_nm_ids'], list(range(41, 71)))
    def test_two_factor_pauses_once_without_human_wait(self):
        def challenge(ids, **kwargs):
            self.calls.append(ids)
            return [{'nm_id': nm, 'measured_at': self.clock.now().isoformat(), 'reason': 'buyer_security_challenge'} for nm in ids]
        first = self.run_stage(buyer_read=challenge)
        self.assertTrue(first['notification_required'])
        self.assertEqual(set(first['pending_nm_ids']), {1, 2, 3})
        self.clock.advance(3 * 3600)
        second = self.run_stage()
        self.assertFalse(second['notification_required'])
        self.assertEqual(len(self.calls), 1)
        with heavy_admitted(self.root, operation='confirm'):
            stage.confirm_session(self.runtime, auth_run_reference='auth', profile_reference='profile', now=self.clock.now)
        self.assertEqual(self.run_stage(), second)  # Terminal slot does not reopen.
        self.clock.advance(3 * 3600)
        self.assertEqual(self.run_stage()['status'], 'complete')
    def test_session_limited_recheck_preserves_queue(self):
        def expired(ids, **kwargs):
            self.calls.append(ids)
            return [{'nm_id': nm, 'measured_at': self.clock.now().isoformat(), 'reason': 'buyer_login_required'} for nm in ids]
        result = self.run_stage(buyer_read=expired)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(result['reason'], 'session_unavailable')
        self.assertEqual(set(result['pending_nm_ids']), {1, 2, 3})
    def test_reserve_exact_boundary_and_past_are_closed(self):
        for offset in (30, 29):
            result = self.run_stage(publication_cutoff=self.clock.now() + timedelta(seconds=offset))
            self.assertEqual(result['reason'], 'budget_exhausted')
            self.assertEqual(self.calls, [])
            self.clock.advance(3 * 3600)
    def test_historical_recovery_and_owner_required(self):
        self.assertEqual(self.run_stage(business_date='2026-12-06')['status'], 'saved_input_only')
        with self.assertRaises(RuntimeError):
            stage.collect_cycle_stage(self.runtime, cycle_id='spoof', slot_utc=self.clock.now().isoformat(),
                business_date='2026-12-07', publication_cutoff=self.clock.now() + timedelta(hours=3))
        with heavy_admitted(self.root, operation='standalone'):
            with self.assertRaises(RuntimeError):
                stage.collect_cycle_stage(self.runtime, cycle_id='spoof', slot_utc=self.clock.now().isoformat(),
                    business_date='2026-12-07', publication_cutoff=self.clock.now() + timedelta(hours=3))
    def test_switch_and_rollback_retain_accepted_slot(self):
        from apps.wb_buyer_authenticated_collect import collect_once
        self.run_stage()
        self.assertEqual(collect_once(self.runtime, run_id='manual', requested_nm_ids=[1])['status'], 'cycle_managed')
        with heavy_admitted(self.root, operation='switch'):
            stage.switch_owner(self.runtime, mode='legacy', now=self.clock.now)
        result = collect_once(self.runtime, run_id='manual', requested_nm_ids=[1], now=lambda: self.clock.now().isoformat())
        self.assertEqual(result['status'], 'managed_slot_already_accepted')
        with heavy_admitted(self.root, operation='switch'):
            stage.switch_owner(self.runtime, mode='cycle', now=self.clock.now)
        self.assertEqual(self.run_stage()['status'], 'complete')
    def test_reconcile_legacy_crash(self):
        from packages.application.wb_buyer_authenticated_observations import begin_run
        begin_run(self.runtime, run_id='legacy-interrupted', requested_nm_ids=[1, 2], started_at=self.clock.now().isoformat(), catalog_slot_id='old-slot')
        with heavy_admitted(self.root, operation='switch'):
            result = stage.switch_owner(self.runtime, mode='legacy', now=self.clock.now)
        self.assertEqual(result['reconciled_runs'], [{'run_id': 'legacy-interrupted', 'remaining_nm_ids': [1, 2]}])
        with stage.connect(self.runtime) as con:
            self.assertEqual(json.loads(con.execute("SELECT remaining_nm_ids_json FROM wb_buyer_authenticated_catalog_batches WHERE run_id='legacy-interrupted'").fetchone()[0]), [1, 2])
    def test_crash_after_saved_batch_resumes_without_duplicate_rows(self):
        read_state = stage._state
        calls = 0
        def crash(runtime, key):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError('process stopped after atomic batch commit')
            return read_state(runtime, key)
        with patch.object(stage, '_state', side_effect=crash):
            with self.assertRaisesRegex(RuntimeError, 'process stopped'):
                self.run_stage(requested_nm_ids=list(range(1, 71)), priority_nm_ids=[])
        result = self.run_stage(requested_nm_ids=list(range(1, 71)), priority_nm_ids=[])
        self.assertEqual(self.calls, [list(range(1, 41)), list(range(41, 71))])
        self.assertEqual(len(result['observed_nm_ids']), 70)
        with stage.connect(self.runtime) as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM wb_buyer_authenticated_observations').fetchone()[0], 70)
    def test_crash_before_save_reuses_same_accepted_run(self):
        class ProcessExit(BaseException):
            pass
        def stop(ids, **kwargs):
            raise ProcessExit()
        with self.assertRaises(ProcessExit):
            self.run_stage(buyer_read=stop)
        result = self.run_stage()
        self.assertEqual(result['status'], 'complete')
        with stage.connect(self.runtime) as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM wb_buyer_authenticated_runs').fetchone()[0], 1)
            self.assertEqual(con.execute('SELECT COUNT(*) FROM wb_buyer_authenticated_observations').fetchone()[0], 3)
    def test_no_database_transaction_is_held_over_source_io(self):
        parent = self
        class LockProbingSeller(Seller):
            def fetch(self, request):
                con = sqlite3.connect(parent.runtime.db_path, timeout=.01)
                try:
                    con.execute('BEGIN IMMEDIATE')
                    con.rollback()
                finally:
                    con.close()
                return super().fetch(request)
        self.assertEqual(self.run_stage(seller_source=LockProbingSeller())['status'], 'complete')
    def test_missing_and_session_rows_are_queue_only(self):
        first = self.run_stage(buyer_read=lambda ids, **kwargs: [])
        self.assertEqual(set(first['pending_nm_ids']), {1, 2, 3})
        with stage.connect(self.runtime) as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM wb_buyer_authenticated_observations').fetchone()[0], 0)
        self.clock.advance(3 * 3600)
        def phone(ids, **kwargs):
            return [dict(chrome._session_failure(nm, 'phone'), measured_at=self.clock.now().isoformat()) for nm in ids]
        result = self.run_stage(buyer_read=phone)
        self.assertTrue(result['notification_required'])
        self.assertEqual(stage.queue_readback(self.runtime)['human_attention'][0]['notification_count'], 1)
        with stage.connect(self.runtime) as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM wb_buyer_authenticated_observations').fetchone()[0], 0)
    def test_completed_status_and_context_change(self):
        self.run_stage()
        with stage.connect(self.runtime) as con:
            self.assertEqual(con.execute('SELECT status FROM wb_buyer_authenticated_runs').fetchone()[0], 'completed')
        self.clock.advance(3 * 3600)
        def changed(ids, **kwargs):
            return [dict(row, auth_run_reference='new-auth', profile_reference='new-profile') for row in self.read(ids)]
        result = self.run_stage(buyer_read=changed)
        self.assertEqual(result['reason'], 'context_changed')
        self.assertEqual(result['auth_run_reference'], 'new-auth')
        self.assertEqual(result['profile_reference'], 'new-profile')
    def test_unmeasured_tail_does_not_starve_after_restart(self):
        def empty(ids, **kwargs):
            self.calls.append(ids)
            self.clock.advance(5)
            return []
        self.run_stage(requested_nm_ids=list(range(1, 71)), priority_nm_ids=list(range(1, 71)), buyer_read=empty)
        self.clock.advance(3 * 3600 - 5)
        self.run_stage(requested_nm_ids=list(range(1, 71)), priority_nm_ids=list(range(1, 71)))
        self.assertEqual(self.calls[1][:30], list(range(41, 71)))
    def test_deadline_before_at_after_and_midnight(self):
        for offset in (29, 30, 31):
            count = len(self.calls)
            self.run_stage(publication_cutoff=self.clock.now() + timedelta(seconds=offset))
            self.assertEqual(len(self.calls) > count, offset == 31)
            self.clock.advance(3 * 3600)
        self.clock.value = datetime(2026, 12, 7, 18, 59, 59, tzinfo=timezone.utc)
        def midnight(ids, **kwargs):
            self.clock.advance(2)
            return self.read(ids)
        result = self.run_stage(buyer_read=midnight)
        self.assertEqual(result['reason'], 'business_day_changed')
        with stage.connect(self.runtime) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM wb_buyer_authenticated_observations WHERE business_date='2026-12-08'").fetchone()[0], 0)
    @unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == 0, 'genuine Linux root-owned inherited FDs')
    def test_real_seller_http_deadline(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        reached = threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                reached.set()
                time.sleep(4)
                try:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"data":{"listGoods":[]}}')
                except BrokenPipeError:
                    pass
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {'WB_API_TOKEN': 'local-fixture-only', 'WB_OFFICIAL_API_BASE_URL': f'http://127.0.0.1:{server.server_port}'}):
                start = time.monotonic()
                with heavy_admitted(self.root, operation='cycle'):
                    result = chrome.read_cycle_seller([1], business_date='2026-12-07', runtime_dir=self.root, budget_seconds=2)
                    self.assertLess(time.monotonic() - start, 3)
                    self.assertTrue(reached.is_set())
                    self.assertEqual(result, {})
                    with self.assertRaises(HeavyAdmissionBusy):
                        HeavyAdmissionLease(self.root, operation='competitor', independent=True)
        finally:
            server.shutdown()
            server.server_close()
    @unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == 0, 'genuine Linux root-owned inherited FDs')
    def test_bounded_hang_preserves_parent_and_releases_child(self):
        command = [sys.executable, str(Path(__file__).resolve()), '--reader', '--hang']
        start = time.monotonic()
        with heavy_admitted(self.root, operation='cycle'):
            output, code = chrome.run_inherited_reader(self.root, command, budget_seconds=1, input_payload={'nm_ids': [1]})
            self.assertLess(time.monotonic() - start, 2)
            self.assertIn('"proof": true', output)
            with self.assertRaises(HeavyAdmissionBusy):
                HeavyAdmissionLease(self.root, operation='competitor', independent=True)
        with heavy_admitted(self.root, operation='after-history'):
            pass
    @unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == 0, 'genuine Linux root-owned inherited FDs')
    def test_real_child_into_queue(self):
        result = self.run_stage(buyer_command=[sys.executable, str(Path(__file__).resolve()), '--reader'])
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(set(result['observed_nm_ids']), {1, 2, 3})


def reader_main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--reader', action='store_true')
    parser.add_argument('--hang', action='store_true')
    parser.add_argument('--runtime-dir', type=Path, required=True)
    parser.add_argument('--heavy-fd', type=int, required=True)
    parser.add_argument('--maintenance-fd', type=int, required=True)
    args = parser.parse_args()
    chrome._runner_lock_proof(args.heavy_fd, args.maintenance_fd, args.runtime_dir)
    payload = json.load(sys.stdin)
    if args.hang:
        print(json.dumps({'proof': True, 'pid': os.getpid()}), flush=True)
        time.sleep(60)
    for nm in payload['nm_ids']:
        print(json.dumps({'nm_id': nm, 'status': 'observed', 'measured_at': payload['now'],
            'wallet_price': 390, 'normal_price': 400, 'session_status': 'authenticated_surface',
            'authenticated_session_proof': True, 'profile_reference': payload['profile_reference'],
            'auth_run_reference': payload['auth_run_reference']}), flush=True)


if __name__ == '__main__':
    if '--reader' in sys.argv:
        reader_main()
    else:
        unittest.main()
