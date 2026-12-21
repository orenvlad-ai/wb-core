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
        return {'data': {'listGoods': [{'nmID': nm, 'currencyIsoCode4217': 'RUB', 'discount': 0, 'clubDiscount': 0,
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

    def guest_reader(self, ids, *, during, zone="-44", price=415, **kwargs):
        during()
        return {nm: dict(nm_id=nm, measured_at=self.clock.now().isoformat(),
                         status="observed", zone=zone, normal_price=price) for nm in ids}

    def test_guest_median_by_day_positive_negative_and_auth_priority(self):
        from packages.application import sheet_vitrina_v1_cycle_spp as spp
        def account(ids, **kwargs):
            return [dict(row, zone="-44", normal_price={1: 400, 2: 430, 3: 415}[row["nm_id"]])
                    for row in self.read(ids)]

        for offset, guest_price in enumerate([415, 415, 465, 415]):
            day = self.clock.now().date().isoformat()
            self.run_stage(business_date=day, buyer_read=account,
                           guest_read=lambda ids, **kw: self.guest_reader(ids, price=guest_price, **kw))
            if offset < 3:
                self.clock.advance(86400)
        saved = spp.collect(self.runtime, day)
        self.assertEqual(set(saved["history"]), {1, 2, 3})
        for nm, expected in ((1, .2), (2, .14), (3, .17)):
            guest = saved["guests"][nm]
            prior = saved["history"][nm]
            def pick(item=None, prices=guest, history=prior):
                return spp.choose(item, prices, history, saved["slot"])
            self.assertEqual(pick()["value"], expected)
            self.assertEqual(pick()["kind"], "corrected")
            self.assertEqual(pick(history=prior[:2])["kind"], "guest")
            self.assertEqual(pick(prices=dict(guest, zone="-45"))["kind"], "guest")
            self.assertEqual(pick(prices=dict(guest, sizes=[2]))["kind"], "guest")
            self.assertEqual(pick(prices=dict(guest, zone=""))["kind"], "guest")
            self.assertEqual(pick(SimpleNamespace(effective_nonwallet_discount=0,
                                    measured_at=self.clock.now().isoformat()))["value"], 0)
            self.assertNotIn("2026-12-10", pick()["daily_deltas"])
            # Multiple slots on a single noisy day must not outvote two normal days.
            self.assertEqual(pick(history=prior + prior[:1] * 6)["value"], expected)
        self.clock.advance(10800)
        self.run_stage(business_date=day, auth_run_reference="new-login",
                       guest_read=self.guest_reader, buyer_read=account)
        self.assertEqual(spp.collect(self.runtime, day)["history"], {})

    def test_guest_survives_paused_login_and_stream_tail(self):
        from packages.application import sheet_vitrina_v1_cycle_guest as guest
        from packages.application import sheet_vitrina_v1_cycle_spp as spp
        calls = []
        def partial(ids, **kwargs):
            calls.append(ids)
            return self.guest_reader(ids[:1] if len(calls) == 1 else ids, **kwargs)

        def phone(ids, **kwargs):
            return [dict(chrome._session_failure(nm, "phone"), measured_at=self.clock.now().isoformat(),
                         session_checked_at=self.clock.now().isoformat()) for nm in ids]

        first = self.run_stage(guest_read=partial, buyer_read=phone)
        self.assertEqual(calls, [[3, 1, 2], [1, 2]])
        self.assertEqual(first["guest"]["covered"], 3)
        self.assertTrue(first["notification_required"])
        self.assertEqual(first, self.run_stage(guest_read=partial))
        self.assertEqual(len(calls), 2)
        self.clock.advance(10800)
        second = self.run_stage(guest_read=partial)
        self.assertTrue(second["operator_attention"]["required"])
        self.assertFalse(self.calls)
        self.assertEqual(second["guest"]["covered"], 3)
        self.assertEqual(len(guest.card(self.runtime, self.clock.now())["history"]), 2)
        self.assertEqual(guest.card(self.runtime, self.clock.now())["status"], "complete")
        result = spp.collect(self.runtime, second["business_date"])
        saved = result["guests"][1]
        old = SimpleNamespace(effective_nonwallet_discount=.4, measured_at=first["started_at"])
        self.assertEqual(spp.choose(old, saved, [], second["slot_utc"])["value"], .17)
        self.clock.advance(10800)
        third = self.run_stage(guest_read=lambda *a, **kw: {})
        self.assertEqual(third["guest"]["covered"], 0)
        self.assertFalse(spp.choose(old, saved, [], third["slot_utc"])["fresh"])
        self.assertEqual(guest.card(self.runtime, self.clock.now())["last_success"], second["started_at"])
        self.assertEqual(guest.card(self.runtime, self.clock.now())["status"], "failed")
        with stage.connect(self.runtime) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM wb_buyer_authenticated_observations").fetchone()[0], 0)

    def test_guest_previous_is_only_a_dated_hint_after_both_failed(self):
        from packages.application import sheet_vitrina_v1_cycle_spp as spp
        self.run_stage(guest_read=self.guest_reader)
        self.clock.advance(86400)
        day = self.clock.now().date().isoformat()
        self.run_stage(business_date=day, guest_read=lambda *a, **kw: {}, buyer_read=lambda *a, **kw: [])
        frozen = spp.collect(self.runtime, day)
        self.assertEqual(frozen["hints"][1]["day"], "2026-12-07")
        slot = SimpleNamespace(column_date=day, slot_key="today")
        live = SimpleNamespace(slot_lookups={"today": SimpleNamespace(authenticated_buyer_lookup={})})
        spp.bind(live, [slot], {day: frozen})
        self.assertFalse(live.slot_lookups["today"].spp_observations)
        cells = spp.presentation([["СПП", "SKU:1|combined_spp", ""]], [slot],
                                 SimpleNamespace(live_sources=live))
        self.assertEqual(cells["SKU:1|combined_spp"][day]["quality_label"], "20,00% · 07.12.26")

    def test_guest_failure_never_repeats_or_blocks_accepted_reads(self):
        def broken(ids, *, during, **kwargs):
            during()
            raise OSError("failed guest process")
        result = self.run_stage(guest_read=broken)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.calls, [[3, 1, 2]])
        self.assertEqual(result["guest"]["status"], "failed")
        self.clock.advance(10800)
        def unavailable(ids, **kwargs):
            return self.guest_reader(ids, price=505, **kwargs)
        self.assertEqual(self.run_stage(guest_read=unavailable)["guest"]["reasons"], {"seller_price": 3})

    def test_full_queue_and_same_slot_idempotency(self):
        result = self.run_stage()
        self.assertEqual(self.calls, [[3, 1, 2]])
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(self.run_stage(cycle_id='manual'), result)
        self.assertEqual(len(self.calls), 1)
        with stage.connect(self.runtime) as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM wb_buyer_authenticated_observations').fetchone()[0], 3)

    def test_cutoff_tail_gets_a_real_card_attempt_in_the_same_slot(self):
        roster = list(range(1, 98))
        unavailable = {61, 62, 63, 81, 82, 83, 84, 85, 86}
        visits = []

        def reader(ids, **kwargs):
            rows = []
            failures = 0
            for index, nm in enumerate(ids):
                visits.append(nm)
                if nm in unavailable:
                    rows.append(dict(chrome._unknown(nm), card_attempted=True,
                                     measured_at=self.clock.now().isoformat()))
                    failures += 1
                else:
                    rows.extend(self.read([nm]))
                    failures = 0
                if failures == 3:
                    rows.extend(dict(chrome._unknown(tail, 'authenticated_price_batch_probe_failures'),
                                     measured_at=self.clock.now().isoformat()) for tail in ids[index + 1:])
                    break
            return rows

        result = self.run_stage(requested_nm_ids=roster, priority_nm_ids=[], buyer_read=reader)
        self.assertEqual(result['pending_nm_ids'], [])
        self.assertCountEqual(visits, roster)
        self.assertCountEqual(result['observed_nm_ids'], set(roster) - unavailable)
        self.assertCountEqual(result['unavailable_nm_ids'], unavailable)
        with stage.connect(self.runtime) as con:
            self.assertEqual(con.execute('SELECT count(*) FROM wb_buyer_cycle_queue WHERE attempts=1').fetchone()[0], 97)
        self.assertEqual(self.run_stage(), result)

    def test_reader_without_any_card_evidence_is_bounded(self):
        def empty(ids, **kwargs):
            self.calls.append(ids)
            return [dict(chrome._unknown(nm, 'authenticated_price_probe_failed'),
                         measured_at=self.clock.now().isoformat()) for nm in ids]
        result = self.run_stage(buyer_read=empty)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(result['reason'], 'buyer_reader_no_progress')
        self.assertCountEqual(result['pending_nm_ids'], [1, 2, 3])
        with stage.connect(self.runtime) as con:
            self.assertEqual(con.execute('SELECT SUM(attempts) FROM wb_buyer_cycle_queue').fetchone()[0], 0)

    def test_unvisited_retry_retains_last_real_card_evidence(self):
        def reader(ids, **kwargs):
            self.calls.append(ids)
            if len(self.calls) == 1:
                return [dict(chrome._unknown(1, 'authenticated_price_probe_failed'), card_attempted=True,
                             measured_at=self.clock.now().isoformat())]
            return []

        result = self.run_stage(requested_nm_ids=[1], buyer_read=reader)
        self.assertEqual(result['pending_nm_ids'], [1])
        item, = result['item_states']
        self.assertEqual(item['reason'], 'authenticated_price_probe_failed')
        with stage.connect(self.runtime) as con:
            obs, = con.execute('SELECT run_id,measured_at FROM wb_buyer_authenticated_observations')
            self.assertEqual(tuple(obs), (item['run_id'], item['attempted_at']))
            self.assertEqual(con.execute('SELECT attempts FROM wb_buyer_cycle_queue').fetchone()[0], 1)

    def test_scheduled_stage_window_starts_on_entry_and_returns_early(self):
        from packages.application.sheet_vitrina_v1_cycle import _buyer_source_input
        with heavy_admitted(self.root, operation='switch'):
            stage.switch_owner(self.runtime, mode='cycle', now=self.clock.now)
        entry = SimpleNamespace(runtime=self.runtime, now_factory=self.clock.now)
        collect = stage.collect_cycle_stage
        def fixture(runtime, **kwargs):
            return collect(runtime, requested_nm_ids=[1, 2], priority_nm_ids=[], profile_reference='p',
                auth_run_reference='a', buyer_read=self.read, seller_source=Seller(), monotonic=self.clock.mono, **kwargs)
        for hour, delay in ((1, 0), (4, 2 * 3600 + 59 * 60), (7, 3 * 3600 + 60)):
            with self.subTest(hour=hour):
                slot = datetime(2026, 12, 7, hour, tzinfo=timezone.utc)
                entered = self.clock.value = slot + timedelta(seconds=delay)
                receipt = dict(trigger_kind='scheduled', business_date='2026-12-07',
                               cycle_id=str(hour), slot_utc=slot.isoformat())
                with heavy_admitted(self.root, operation='cycle'), patch.object(stage, 'collect_cycle_stage', fixture):
                    _, result = _buyer_source_input(entry, receipt)
                self.assertEqual(result['status'], 'complete')
                self.assertEqual(result['budget_seconds'], 2400)
                self.assertEqual(result['reserve_seconds'], 9600)
                self.assertEqual(result['started_at'], entered.isoformat())
                self.assertEqual(result['finished_at'], entered.isoformat())
                self.assertEqual(stage.stamp(result['measurement_deadline']), entered + timedelta(seconds=2400))

    def test_exhausted_late_stage_saves_only_predeadline_rows_and_skips_used_tick_on_rollback(self):
        with heavy_admitted(self.root, operation='switch'):
            stage.switch_owner(self.runtime, mode='cycle', now=self.clock.now)
        slot = self.clock.now()
        self.clock.advance(2 * 3600 + 59 * 60)
        def crossing(ids, *, budget_seconds):
            self.assertEqual(budget_seconds, 2400)
            self.clock.advance(2399)
            self.assertEqual(stage.queue_readback(self.runtime, now=self.clock.now)['slots'][0]['status'], 'collecting')
            first = self.read(ids[:1])
            self.clock.advance(1)
            return first + self.read(ids[1:2])
        result = self.run_stage(slot_utc=slot.isoformat(), publication_cutoff=None,
            requested_nm_ids=list(range(1, 45)), priority_nm_ids=[], buyer_read=crossing)
        self.assertEqual(result['reason'], 'budget_exhausted')
        self.assertEqual(result['observed_nm_ids'], [1])
        self.assertEqual(set(result['pending_nm_ids']), set(range(2, 45)))
        self.assertEqual(result['next_retry_at'], (slot+timedelta(hours=6)).isoformat())
        with stage.connect(self.runtime) as con:
            self.assertEqual([r[0] for r in con.execute('SELECT nm_id FROM wb_buyer_authenticated_observations')], [1])
        with heavy_admitted(self.root, operation='switch'):
            stage.switch_owner(self.runtime, mode='legacy', now=self.clock.now)
        self.assertTrue(stage.managed_slot_already_accepted(self.runtime, self.clock.now()))
        self.assertFalse(stage.managed_slot_already_accepted(self.runtime, slot+timedelta(hours=6)))

    def test_resume_uses_original_measurement_deadline(self):
        with heavy_admitted(self.root, operation='switch'):
            stage.switch_owner(self.runtime, mode='cycle', now=self.clock.now)
        slot = self.clock.now().isoformat()
        with patch.object(chrome, 'read_cycle_context', side_effect=SystemExit('interrupted during setup')), \
             self.assertRaises(SystemExit):
            self.run_stage(slot_utc=slot, publication_cutoff=None, profile_reference=None)
        interrupted = stage.queue_readback(self.runtime, now=self.clock.now)['slots'][0]
        self.assertTrue(interrupted['eligible_roster_known'])
        self.assertEqual(set(interrupted['pending_nm_ids']), {1, 2, 3})
        self.assertEqual(stage.stamp(interrupted['expires_at']), stage.stamp(slot)+timedelta(seconds=2400))
        self.clock.advance(2399)
        resumed = self.run_stage(slot_utc=slot, publication_cutoff=None, requested_nm_ids=[1, 99])
        self.assertEqual(resumed['status'], 'complete')
        self.assertEqual(set(resumed['expected_nm_ids']), {1, 2, 3})
        self.assertEqual(resumed['budget_seconds'], 1)
        self.assertEqual(resumed['started_at'], slot)
        self.assertEqual(stage.stamp(resumed['measurement_deadline']), stage.stamp(slot)+timedelta(seconds=2400))

    def test_expiry_during_seller_closes_batch_without_buyer_attempt(self):
        for at, reason in ((self.clock.now(), 'budget_exhausted'),
                           (self.clock.now().replace(hour=18, minute=59, second=59), 'business_day_changed')):
            with self.subTest(at=at):
                self.clock.value = at
                with patch.object(chrome, 'read_cycle_seller') as seller:
                    def delayed_seller(ids, *, budget_seconds, **kwargs):
                        self.assertEqual(budget_seconds, 5 if reason == 'budget_exhausted' else 1)
                        self.clock.advance(budget_seconds)
                        return {'goods': {}, 'received_at': self.clock.now().isoformat()}
                    seller.side_effect = delayed_seller
                    result = self.run_stage(publication_cutoff=None, seller_source=None)
                self.assertEqual(result['reason'], reason)
                self.assertEqual(self.calls, [])
                self.assertEqual(set(result['pending_nm_ids']), {1, 2, 3})
                self.assertTrue(all(not item['attempted_at'] for item in result['item_states']))
                self.assertEqual(result['closed_unfinished_run_ids'], result['run_ids'])
                with stage.connect(self.runtime) as con:
                    self.assertFalse(con.execute("SELECT 1 FROM wb_buyer_authenticated_runs WHERE status='running'").fetchone())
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
    def test_uncertain_recheck_then_success_does_not_pause(self):
        def read(ids, **kwargs):
            if self.calls:
                return self.read(ids)
            self.calls.append(ids)
            return [dict(nm_id=nm, measured_at=self.clock.now().isoformat(), reason="buyer_session_probe_failed")
                    for nm in ids]
        result = self.run_stage(buyer_read=read)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["session_probe_failures"], 1)
        self.assertTrue(result["session_checked_at"])
        self.assertFalse(result["operator_attention"]["required"])
        self.assertEqual(len(self.calls), 2)

    def test_late_or_invalid_access_proof_cannot_take_price_time(self):
        from packages.application import wb_login
        generation = wb_login.buyer_profile("auth", "profile")
        def delayed(ids, **kwargs):
            now = self.clock.now()
            invalid = [(now - timedelta(seconds=1)).isoformat(), "bad", (now + timedelta(minutes=5)).isoformat()]
            wb_login.record(self.root, "buyer", "login_required", now.isoformat(), generation, "fixture")
            self.clock.advance(1)
            return [dict(row, session_checked_at=at) for row, at in zip(self.read(ids), invalid)]
        result = self.run_stage(buyer_read=delayed)
        self.assertEqual(result["session_checked_at"], "")
        self.assertEqual(len(wb_login.alerts(self.root)["notifications"]), 1)
        self.clock.advance(10800)
        wb_login.record(self.root, "buyer", "valid", self.clock.now().isoformat(), generation, "fixture")
        def old_sms(ids, **kwargs):
            now = self.clock.now()
            self.clock.advance(.05)
            return [dict(nm_id=nm, reason="buyer_two_factor_required", session_checked_at=at,
                         measured_at=self.clock.now().isoformat()) for nm, at in
                    zip(ids, [(now - timedelta(seconds=2)).isoformat(), "bad", (now + timedelta(hours=1)).isoformat()])]
        result = self.run_stage(buyer_read=old_sms)
        self.assertFalse(result["operator_attention"]["required"])
        self.assertEqual(wb_login.alerts(self.root)["notifications"], [])
        self.assertEqual(stage.queue_readback(self.runtime)["human_attention"], [])

    def test_same_profile_recheck_releases_pause_only_after_new_proof(self):
        from packages.application import wb_login
        def sms(ids, **kwargs):
            self.calls.append(ids)
            return [dict(nm_id=nm, measured_at=self.clock.now().isoformat(), reason="buyer_two_factor_required")
                    for nm in ids]
        result = self.run_stage(buyer_read=sms)
        self.assertTrue(result["operator_attention"]["required"])
        self.assertEqual(len(wb_login.alerts(self.root)["notifications"]), 1)
        generation = wb_login.buyer_profile("auth", "profile")
        earlier = self.clock.now() - timedelta(seconds=1)
        wb_login.record(self.root, "buyer", "valid", earlier.isoformat(), generation, "settings")
        self.clock.advance(10800)
        self.assertTrue(self.run_stage()["operator_attention"]["required"])
        self.assertEqual(len(self.calls), 1)
        self.clock.advance(1)
        wb_login.record(self.root, "buyer", "valid", self.clock.now().isoformat(), generation, "settings")
        self.assertFalse(wb_login.alerts(self.root)["notifications"])
        self.clock.advance(10799)
        resumed = self.run_stage()
        self.assertEqual(resumed["status"], "complete")
        self.assertEqual(self.run_stage(), resumed)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(stage.queue_readback(self.runtime)["human_attention"], [])

    def test_login_stays_paused_until_completed_new_run_same_profile(self):
        def phone(ids, **kwargs):
            self.calls.append(ids)
            return [dict(nm_id=nm, measured_at=self.clock.now().isoformat(), reason="buyer_human_login_required")
                    for nm in ids]
        first = self.run_stage(buyer_read=phone)
        self.assertEqual(first["operator_attention"]["reason"], "login_required")
        self.assertEqual(len(self.calls), 1)
        self.clock.advance(10800)
        with patch("apps.wb_buyer_chrome_price.read_cycle_context", return_value=dict(
                profile_reference="profile", auth_run_reference="auth2", confirmed_run="")):
            self.assertTrue(self.run_stage(auth_run_reference=None)["operator_attention"]["required"])
        self.assertEqual(len(self.calls), 1)
        self.clock.advance(10800)
        with patch("apps.wb_buyer_chrome_price.read_cycle_context", return_value=dict(
                profile_reference="profile", auth_run_reference="auth2", confirmed_run="auth2")):
            from packages.application import wb_login
            wb_login.record(self.root, "buyer", "valid", self.clock.now().isoformat(),
                            wb_login.buyer_profile("auth2", "profile"), "recovery", current=True)
            self.assertEqual(self.run_stage(auth_run_reference=None)["status"], "complete")
        self.assertEqual(len(self.calls), 2)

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
    def test_legacy_same_slot_progress_import_and_rollback(self):
        from packages.application.wb_buyer_authenticated_observations import begin_run, append_observation, classify_observation, finish_run
        begin_run(self.runtime, run_id='legacy-before-switch', requested_nm_ids=[1,2,3],
                  started_at=self.clock.now().isoformat(), catalog_slot_id='legacy-slot')
        buyer = dict(self.read([3])[0], auth_run_reference='auth', profile_reference='profile')
        append_observation(self.runtime, run_id='legacy-before-switch', observation=classify_observation(nm_id=3, buyer=buyer, seller=None))
        finish_run(self.runtime, run_id='legacy-before-switch', finished_at=self.clock.now().isoformat(), status='partial', remaining_nm_ids=[1,2])
        self.calls.clear()
        with heavy_admitted(self.root, operation='switch'):
            stage.switch_owner(self.runtime, mode='cycle', budget_seconds=5, reserve_seconds=30, now=self.clock.now)
        result = self.run_stage()
        self.assertEqual(self.calls, [[1,2]])
        imported = next(row for row in result['item_states'] if row['nm_id'] == 3)
        self.assertEqual(imported['run_id'], 'legacy-before-switch')
        self.assertEqual(imported['last_observation_at'], buyer['measured_at'])
        self.assertEqual(self.run_stage(), result)
        with heavy_admitted(self.root, operation='switch'):
            stage.switch_owner(self.runtime, mode='legacy', now=self.clock.now)
            stage.switch_owner(self.runtime, mode='cycle', now=self.clock.now)
        self.assertEqual(self.run_stage(), result)
        self.clock.advance(3 * 3600)
        self.run_stage()
        self.assertEqual(self.calls[-1], [3,1,2])
    def test_crashed_generation_progress_is_not_credited_to_new_generation(self):
        read_state = stage._state
        count = 0
        def crash(runtime, key):
            nonlocal count
            count += 1
            if count == 2:
                raise RuntimeError('after first batch')
            return read_state(runtime, key)
        with patch.object(stage, '_state', side_effect=crash):
            with self.assertRaisesRegex(RuntimeError, 'after first'):
                self.run_stage(requested_nm_ids=list(range(1,71)), priority_nm_ids=[])
        result = self.run_stage(requested_nm_ids=list(range(1,71)), priority_nm_ids=[],
                                auth_run_reference='auth-B', profile_reference='profile-B')
        self.assertEqual(sum(len(batch) for batch in self.calls[1:]), 70)
        self.assertEqual(len(result['observed_nm_ids']), 70)
        with stage.connect(self.runtime) as con:
            observations = [json.loads(r[0]) for r in con.execute('SELECT payload_json FROM wb_buyer_authenticated_observations')]
        self.assertEqual(sum(o['auth_run_reference']=='auth' for o in observations), 40)
        self.assertEqual(sum(o['auth_run_reference']=='auth-B' for o in observations), 70)
    def test_mixed_batch_generation_remains_debt(self):
        def mixed(ids, **kwargs):
            return [dict(row, auth_run_reference='auth' if row['nm_id']==1 else 'auth-B', profile_reference='profile') for row in self.read(ids)]
        result = self.run_stage(buyer_read=mixed)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(set(result['pending_nm_ids']), {1,2,3})
        self.assertEqual(result['observed_nm_ids'], [])
        self.assertEqual(result['auth_run_reference'], '')
    def test_unbound_generation_keeps_pairs_out_of_accepted_rows(self):
        for auth_ref, profile in (('', 'profile'), ('auth', '')):
            result = self.run_stage(auth_run_reference=auth_ref, profile_reference=profile)
            self.assertEqual(result['status'], 'partial')
            self.assertEqual(result['reason'], 'buyer_generation_unconfirmed')
            self.assertEqual(set(result['pending_nm_ids']), {1, 2, 3})
            self.assertFalse(result['observed_nm_ids'])
            self.assertTrue(all(row['reason'] == 'buyer_generation_unconfirmed' for row in result['item_states']))
            with stage.connect(self.runtime) as con:
                self.assertEqual(con.execute('SELECT count(*) FROM wb_buyer_authenticated_observations').fetchone()[0], 0)
            self.clock.advance(3 * 3600)

    def test_new_debt_starts_after_prior_success(self):
        first = self.run_stage(buyer_read=lambda *a, **kw: [])
        self.clock.advance(3 * 3600)
        complete = self.run_stage()
        self.assertEqual(complete['status'], 'complete')
        self.assertEqual({r['origin_slot'] for r in complete['item_states']}, {first['slot_utc']})
        self.clock.advance(3 * 3600)
        third = self.run_stage(buyer_read=lambda *a, **kw: [])
        self.assertEqual({r['origin_slot'] for r in third['item_states']}, {third['slot_utc']})

    def test_verified_new_auth_closes_only_its_profile_notice(self):
        def sms(ids, **kwargs):
            return [dict(chrome._session_failure(nm, 'sms'), measured_at=self.clock.now().isoformat(),
                         session_checked_at=self.clock.now().isoformat()) for nm in ids]
        self.run_stage(buyer_read=sms)
        self.clock.advance(3 * 3600)
        self.run_stage(buyer_read=sms, profile_reference='other-profile')
        with heavy_admitted(self.root, operation='confirm'):
            stage.confirm_session(self.runtime, auth_run_reference='auth-B', profile_reference='profile', now=self.clock.now)
        notices = stage.queue_readback(self.runtime)['human_attention']
        self.assertEqual([json.loads(n['context_key']) for n in notices], [['auth', 'other-profile']])
        with stage.connect(self.runtime) as con:
            resolved = con.execute("SELECT resolved_by_context FROM wb_buyer_cycle_sessions WHERE paused=0").fetchone()
            self.assertEqual(json.loads(resolved[0]), ['auth-B', 'profile'])
        self.clock.advance(3 * 3600)
        self.assertTrue(self.run_stage(buyer_read=sms, auth_run_reference='auth-B')['notification_required'])

    def test_new_human_incident_notifies_once_again(self):
        def sms(ids, **kwargs):
            return [dict(chrome._session_failure(nm, 'sms'), measured_at=self.clock.now().isoformat(),
                         session_checked_at=self.clock.now().isoformat()) for nm in ids]
        self.assertTrue(self.run_stage(buyer_read=sms)['notification_required'])
        with heavy_admitted(self.root, operation='confirm'):
            stage.confirm_session(self.runtime, auth_run_reference='auth', profile_reference='profile', now=self.clock.now)
        self.clock.advance(3 * 3600)
        self.assertEqual(self.run_stage()['status'], 'complete')
        self.clock.advance(3 * 3600)
        self.assertTrue(self.run_stage(buyer_read=sms)['notification_required'])
        self.assertEqual(stage.queue_readback(self.runtime)['human_attention'][0]['notification_count'], 2)
        self.clock.advance(3 * 3600)
        self.assertFalse(self.run_stage()['notification_required'])
    def test_readback_tail_has_no_borrowed_attempt_time_and_next_slot_is_canonical(self):
        def first(ids, **kwargs):
            rows = self.read(ids)
            self.clock.advance(5)
            return rows
        result = self.run_stage(requested_nm_ids=list(range(1,71)), priority_nm_ids=[], buyer_read=first,
                                publication_cutoff=self.clock.now()+timedelta(hours=2))
        tail = [r for r in result['item_states'] if r['nm_id']>40]
        self.assertTrue(all(r['attempted_at']==r['last_observation_at']=='' for r in tail))
        self.assertEqual(result['next_retry_at'], '2026-12-07T04:00:00+00:00')
        self.clock.value = datetime(2026,12,7,16,tzinfo=timezone.utc)
        result = self.run_stage(buyer_read=lambda ids,**kwargs: [])
        self.assertEqual(result['next_retry_at'], '2026-12-07T19:00:00+00:00')
        self.assertTrue(result['historical_debt'])
    def _expired_crash_case(self, *, saved):
        from packages.application.wb_buyer_authenticated_observations import begin_run
        class ProcessDeath(BaseException):
            pass
        original = stage._state
        reads = 0
        def after_commit(runtime, key):
            nonlocal reads
            reads += 1
            if reads == 2:
                raise ProcessDeath()
            return original(runtime, key)
        def reader(ids, **kwargs):
            if not saved:
                raise ProcessDeath()
            return self.read(ids[:1])
        with patch.object(stage, '_state', side_effect=after_commit):
            with self.assertRaises(ProcessDeath):
                self.run_stage(buyer_read=reader)
        with stage.connect(self.runtime) as con:
            old = dict(con.execute('SELECT * FROM wb_buyer_cycle_slots').fetchone())
            before_queue = [tuple(r) for r in con.execute('SELECT * FROM wb_buyer_cycle_queue WHERE slot_key=? ORDER BY nm_id',(old['slot_key'],))]
            before_obs = [tuple(r) for r in con.execute('SELECT * FROM wb_buyer_authenticated_observations ORDER BY run_id,nm_id')]
            own_run = dict(con.execute('SELECT * FROM wb_buyer_authenticated_runs').fetchone())
        sentinel = self.root/'canonical-cycle-receipt.json'
        sentinel.write_text('{"status":"running","owner":"dead-process"}')
        before_receipt = sentinel.read_bytes()
        # Neither an unrelated legacy run nor a prefix lookalike owns the
        # atomic cycle-batch record, so expiry must leave both untouched.
        foreign = ('legacy-still-running', f"buyer-cycle-{old['slot_key']}-999")
        for name in foreign:
            begin_run(self.runtime,run_id=name,requested_nm_ids=[1,2,3],started_at=self.clock.now().isoformat())
        self.clock.advance(5-.001)
        just_before = stage.queue_readback(self.runtime,now=self.clock.now)['slots'][0]
        self.assertEqual(just_before['status'], 'collecting')
        self.clock.advance(.001)
        on_boundary = stage.queue_readback(self.runtime,now=self.clock.now)['slots'][0]
        self.assertEqual(on_boundary['status'], 'partial')
        self.assertEqual(on_boundary['stored_status'], 'collecting')
        self.assertTrue(on_boundary['administrative_closure_pending'])
        with stage.connect(self.runtime) as con:
            self.assertEqual(con.execute('SELECT status FROM wb_buyer_cycle_slots WHERE slot_key=?',(old['slot_key'],)).fetchone()[0], 'collecting')
        self.clock.advance(3*3600-5)
        detected = self.clock.now().isoformat()
        result = self.run_stage()
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(result['pending_nm_ids'], [])
        with stage.connect(self.runtime) as con:
            after_queue = [tuple(r) for r in con.execute('SELECT * FROM wb_buyer_cycle_queue WHERE slot_key=? ORDER BY nm_id',(old['slot_key'],))]
            self.assertEqual(after_queue,before_queue)
            after_obs = [tuple(r) for r in con.execute('SELECT * FROM wb_buyer_authenticated_observations WHERE run_id=? ORDER BY run_id,nm_id',(own_run['run_id'],))]
            self.assertEqual(after_obs,before_obs)
            after_run = dict(con.execute('SELECT * FROM wb_buyer_authenticated_runs WHERE run_id=?',(own_run['run_id'],)).fetchone())
            retired = dict(con.execute('SELECT * FROM wb_buyer_cycle_slots WHERE slot_key=?',(old['slot_key'],)).fetchone())
            for name in foreign:
                self.assertEqual(con.execute('SELECT status FROM wb_buyer_authenticated_runs WHERE run_id=?',(name,)).fetchone()[0], 'running')
            batch = dict(con.execute('SELECT * FROM wb_buyer_cycle_batches WHERE run_id=?',(own_run['run_id'],)).fetchone())
        self.assertEqual(retired['status'], 'partial')
        self.assertEqual(retired['reason'], 'cycle_slot_expired')
        proof = json.loads(retired['result_json'])
        self.assertTrue(proof['actual_finished_at_unknown'])
        self.assertEqual(proof['interruption_detected_at'],detected)
        self.assertEqual(sentinel.read_bytes(),before_receipt)
        if saved:
            self.assertEqual(after_run,own_run)
            self.assertEqual(proof['closed_unfinished_run_ids'],[])
            self.assertEqual(batch['reconciled_at'],'')
        else:
            self.assertEqual(after_run['status'],'partial')
            self.assertEqual(after_run['finished_at'],detected)
            self.assertEqual(proof['closed_unfinished_run_ids'],[own_run['run_id']])
            self.assertEqual(batch['reconciled_at'],detected)
            self.assertTrue(all(r['attempted_at']=='' for r in proof['item_states']))
        # A repeated tick only reads the already terminal metadata.
        self.assertEqual(self.run_stage(),result)
        with stage.connect(self.runtime) as con:
            self.assertEqual(dict(con.execute('SELECT * FROM wb_buyer_cycle_slots WHERE slot_key=?',(old['slot_key'],)).fetchone()),retired)
    def test_expiry_after_crash_before_batch_save(self):
        self._expired_crash_case(saved=False)
    def test_expiry_after_crash_after_batch_save(self):
        self._expired_crash_case(saved=True)
    def test_expiry_after_skipped_slots_uses_detection_date_and_no_past_promise(self):
        class ProcessDeath(BaseException):
            pass
        for hours in (9, 24):
            with self.subTest(hours=hours):
                # Each source slot is a real accepted SQLite batch without a
                # returned observation; unrelated previous cases are terminal.
                self.clock.value = datetime(2026,12,7,1,tzinfo=timezone.utc)+timedelta(days=hours)
                day = self.clock.now().date().isoformat()
                start = self.clock.now()
                def die(ids, **kwargs):
                    raise ProcessDeath()
                with self.assertRaises(ProcessDeath):
                    self.run_stage(business_date=day,buyer_read=die)
                with stage.connect(self.runtime) as con:
                    old = dict(con.execute("SELECT * FROM wb_buyer_cycle_slots WHERE status='collecting'").fetchone())
                    old_queue = [tuple(r) for r in con.execute('SELECT * FROM wb_buyer_cycle_queue WHERE slot_key=? ORDER BY nm_id',(old['slot_key'],))]
                self.clock.advance(hours*3600)
                target_day = self.clock.now().date().isoformat()
                before = next(row for row in stage.queue_readback(self.runtime,now=self.clock.now)['slots'] if row['slot_key']==old['slot_key'])
                self.assertEqual(before['historical_debt'],hours==24)
                self.assertTrue(before['actual_finished_at_unknown'])
                self.assertEqual(before['interruption_detected_at'],'')
                result = self.run_stage(business_date=target_day)
                self.assertEqual(result['status'],'complete')
                with stage.connect(self.runtime) as con:
                    retired = dict(con.execute('SELECT * FROM wb_buyer_cycle_slots WHERE slot_key=?',(old['slot_key'],)).fetchone())
                    self.assertEqual(old_queue,[tuple(r) for r in con.execute('SELECT * FROM wb_buyer_cycle_queue WHERE slot_key=? ORDER BY nm_id',(old['slot_key'],))])
                proof = json.loads(retired['result_json'])
                self.assertEqual(proof['original_next_retry_at'],(start+timedelta(hours=3)).isoformat())
                self.assertEqual(proof['next_retry_at'],'')
                self.assertEqual(proof['historical_debt'],hours==24)
                self.assertEqual(proof['next_retry'],'historical_diagnostic_only' if hours==24 else 'carried_to_accepted_cycle')
                public = next(row for row in stage.queue_readback(self.runtime,now=self.clock.now)['slots'] if row['slot_key']==old['slot_key'])
                self.assertTrue(public['actual_finished_at_unknown'])
                self.assertEqual(public['interruption_detected_at'],self.clock.now().isoformat())
                self.assertEqual(public['finished_at'],public['interruption_detected_at'])
                self.assertEqual(public['next_retry_at'],'')
    def test_expiry_after_all_measurements_has_no_historical_debt(self):
        class ProcessDeath(BaseException):
            pass
        original = stage._state
        reads = 0
        def after_commit(runtime, key):
            nonlocal reads
            reads += 1
            if reads == 2:
                raise ProcessDeath()
            return original(runtime,key)
        with patch.object(stage,'_state',side_effect=after_commit):
            with self.assertRaises(ProcessDeath):
                self.run_stage()
        with stage.connect(self.runtime) as con:
            old = dict(con.execute('SELECT * FROM wb_buyer_cycle_slots').fetchone())
        self.clock.advance(24*3600)
        before = stage.queue_readback(self.runtime,now=self.clock.now)['slots'][0]
        self.assertEqual(before['pending_nm_ids'],[])
        self.assertFalse(before['historical_debt'])
        self.assertTrue(before['actual_finished_at_unknown'])
        self.run_stage(business_date=self.clock.now().date().isoformat())
        public = next(row for row in stage.queue_readback(self.runtime,now=self.clock.now)['slots'] if row['slot_key']==old['slot_key'])
        self.assertEqual(public['status'],'partial')
        self.assertFalse(public['historical_debt'])
        self.assertEqual(public['next_retry'],'')
        self.assertEqual(public['next_retry_at'],'')
        self.assertEqual(public['original_next_retry_at'],'')
        self.assertTrue(public['actual_finished_at_unknown'])
        self.assertEqual(public['interruption_detected_at'],self.clock.now().isoformat())
    def test_expiry_requires_cycle_ownership(self):
        with self.assertRaises(RuntimeError):
            stage._reconcile_expired_slots(self.runtime,active_slot_utc=self.clock.now().isoformat(),detected_at=self.clock.now())
        with heavy_admitted(self.root,operation='unrelated'):
            with self.assertRaises(RuntimeError):
                stage._reconcile_expired_slots(self.runtime,active_slot_utc=self.clock.now().isoformat(),detected_at=self.clock.now())
    def test_missing_and_session_rows_are_queue_only(self):
        first = self.run_stage(buyer_read=lambda ids, **kwargs: [])
        self.assertEqual(set(first['pending_nm_ids']), {1, 2, 3})
        with stage.connect(self.runtime) as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM wb_buyer_authenticated_observations').fetchone()[0], 0)
        self.clock.advance(3 * 3600)
        def phone(ids, **kwargs):
            return [dict(chrome._session_failure(nm, 'phone'), measured_at=self.clock.now().isoformat(),
                         session_checked_at=self.clock.now().isoformat()) for nm in ids]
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
    def _production_child_fixture(self, mode):
        fixture = self.root / ('production-' + mode + '.py')
        profile = self.root / 'profile'
        profile.mkdir(exist_ok=True)
        state = self.root / 'browser-state'
        state.mkdir(exist_ok=True)
        legacy = self.root / 'legacy-state'
        legacy.mkdir(exist_ok=True)
        ram = self.root / 'ram'
        ram.mkdir(exist_ok=True)
        (ram / '.package-sha256').write_text(chrome.runtime.PACKAGE_SHA256)
        self.root.chmod(0o755)
        code = f"""import os,sys,pwd,time,subprocess,json
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, {str(ROOT)!r})
from apps import wb_buyer_chrome_price as price
base=Path({str(self.root)!r})
price.runtime.STATE=base/'browser-state'
price.runtime.PROFILE=base/'profile'
price.runtime.RUNTIME=base/'ram'
price.runtime.CHROME=Path(sys.executable)
price.runtime._ensure_user=lambda:pwd.getpwuid(os.getuid())
price.legacy.load_recovery_config_from_env=lambda:SimpleNamespace(session=SimpleNamespace(state_dir=base/'legacy-state'),start_lock_path=base/'legacy-state'/'start.lock')
price.legacy.read_recovery_status=lambda *a,**k:{{'running':False}}
price.runtime.ensure_runner_idle=lambda:None
price.runtime._available=lambda path:10**15
price.runtime._root_reserve=lambda:0
mode={mode!r}
if mode=='ensure-user-hang':
 def hung():
  child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])
  (base/'hung.pid').write_text(str(child.pid))
  child.wait()
 price.runtime._ensure_user=hung
if mode=='raw-status-hang':
 def hung_status(*a,**k):
  child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])
  (base/'hung.pid').write_text(str(child.pid))
  child.wait()
 price.auth.raw_status=hung_status
if mode=='generation-change':
 generation={{'run_id':'auth-A','status':'completed','login_confirmed':True}}
 price.auth._read=lambda:dict(generation)
 user=pwd.getpwnam('nobody')
 price.pwd.getpwnam=lambda name:user
 def read_batch(ids,*,budget_seconds,on_result):
  on_result({{'nm_id':ids[0],'status':'observed','wallet_price':390,'normal_price':400,'authenticated_session_proof':True,'session_status':'authenticated_surface','measured_at':'2026-12-07T01:00:00+00:00'}})
  generation['run_id']='auth-B'
 price._read_batch_in_runner=read_batch
price.main()
"""
        fixture.write_text(code)
        return fixture
    def _through_public_production_reader(self, mode, seconds=1):
        fixture = self._production_child_fixture(mode)
        real_popen = chrome.subprocess.Popen
        def fixture_process(argv, **kwargs):
            if len(argv)>1 and argv[1] == str(Path(chrome.__file__).resolve()):
                argv = [argv[0], str(fixture), *argv[2:]]
            return real_popen(argv, **kwargs)
        with patch.object(chrome.subprocess, 'Popen', side_effect=fixture_process):
            with heavy_admitted(self.root, operation='cycle'):
                started = time.monotonic()
                result = chrome.read_prices([1], runtime_dir=self.root, budget_seconds=seconds)
                self.assertLess(time.monotonic()-started, seconds+1)
                with self.assertRaises(HeavyAdmissionBusy):
                    HeavyAdmissionLease(self.root, operation='competitor', independent=True)
        return result
    @unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == 0, 'actual seller child and inherited FD proof')
    def test_default_seller_envelope_uses_quote_time_across_delivery_skew(self):
        """Delay only delivery on controlled clocks; execute the real HTTP child.

        Both 300 and 300.001 seconds would look simultaneous if the parent
        retimestamped the quote. The persisted source time must remain the
        child's receipt, and only the first comparison is admissible.
        """
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from packages.business_time import business_date_from_timestamp
        from packages.application.business_data_cycle_dispatch import latest_slot
        initial = datetime.now(timezone.utc)
        if business_date_from_timestamp(initial.isoformat()) != business_date_from_timestamp((initial+timedelta(seconds=305)).isoformat()):
            self.skipTest('same-day timestamp boundary test requires 305 seconds before business midnight')
        requests = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                requests.append((self.path, body))
                goods = [{'nmID': nm, 'currencyIsoCode4217': 'RUB', 'discount': 0, 'clubDiscount': 0,
                          'sizes': [{'sizeID': 1, 'price': 500, 'discountedPrice': 500, 'clubDiscountedPrice': 500}]}
                         for nm in body['nmList']]
                raw = json.dumps({'data': {'listGoods': goods}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        real_transport = chrome.run_inherited_reader
        try:
            with patch.dict(os.environ, {'WB_API_TOKEN': 'local-fixture-only',
                    'WB_OFFICIAL_API_BASE_URL': f'http://127.0.0.1:{server.server_port}'}):
                for delay in (300, 300.001):
                    with self.subTest(delivery_delay=delay):
                        root = self.root / f'quote-{delay}'
                        root.mkdir()
                        runtime = SimpleNamespace(runtime_dir=root, db_path=root/'op.sqlite3')
                        sqlite3.connect(runtime.db_path).close()
                        self.clock.value = datetime.now(timezone.utc)
                        self.clock.ticks = 0
                        day = business_date_from_timestamp(self.clock.now().isoformat())
                        quoted = {}
                        def delivered(runtime_dir, command, **kwargs):
                            self.assertEqual(Path(command[1]).name, 'wb_buyer_cycle_seller_reader.py')
                            output, code = real_transport(runtime_dir, command, **kwargs)
                            self.assertEqual(code, 0)
                            envelope = json.loads(output)
                            self.assertEqual(set(envelope), {'received_at', 'goods'})
                            self.assertEqual(envelope['goods']['data']['listGoods'][0]['nmID'], 1)
                            quoted['at'] = envelope['received_at']
                            # Exact virtual transport delay after real child completion.
                            self.clock.value = stage.stamp(quoted['at']) + timedelta(seconds=delay)
                            self.clock.ticks += delay
                            return output, code
                        with heavy_admitted(root, operation='switch'):
                            stage.switch_owner(runtime, mode='cycle', budget_seconds=600, reserve_seconds=30, now=self.clock.now)
                        with patch.object(chrome, 'run_inherited_reader', side_effect=delivered):
                            with heavy_admitted(root, operation='cycle'):
                                result = stage.collect_cycle_stage(runtime, cycle_id='seller-envelope',
                                    slot_utc=latest_slot(self.clock.now()), business_date=day,
                                    publication_cutoff=self.clock.now()+timedelta(hours=1),
                                    requested_nm_ids=[1], priority_nm_ids=[1], profile_reference='profile', auth_run_reference='auth',
                                    buyer_read=self.read, seller_source=None, now=self.clock.now, monotonic=self.clock.mono)
                        self.assertEqual(result['status'], 'complete')
                        with stage.connect(runtime) as con:
                            observation = json.loads(con.execute('SELECT payload_json FROM wb_buyer_authenticated_observations').fetchone()[0])
                        self.assertEqual(observation['seller_measured_at'], quoted['at'])
                        self.assertEqual((stage.stamp(observation['measured_at'])-stage.stamp(quoted['at'])).total_seconds(), delay)
                        self.assertEqual(observation['effective_nonwallet_discount'], .2 if delay == 300 else None)
                        self.assertEqual(observation['effective_discount_reason'],
                            'calculated_current_profile_nonwallet' if delay == 300 else 'seller_buyer_timestamp_skew')
            self.assertEqual(len(requests), 2)
            self.assertTrue(all(path == '/api/v2/list/goods/filter' and body == {'nmList':[1]} for path, body in requests))
        finally:
            server.shutdown()
            server.server_close()
    @unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == 0, 'genuine Linux root-owned inherited FDs')
    def test_public_reader_bounds_external_start_lock_holder(self):
        self._production_child_fixture('start-lock')
        lock_path = self.root/'legacy-state'/'start.lock'
        holder = subprocess.Popen([sys.executable,'-c',
            "import fcntl,sys,time; f=open(sys.argv[1],'a+'); fcntl.flock(f,fcntl.LOCK_EX); print('held',flush=True); time.sleep(60)",
            str(lock_path)], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), 'held')
            rows = self._through_public_production_reader('start-lock')
            self.assertTrue((self.root/'browser-state'/'profile_operation.lock').exists())
            self.assertNotEqual(rows[0]['status'], 'observed')
        finally:
            holder.kill()
            holder.wait(timeout=2)
            holder.stdout.close()
    @unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == 0, 'genuine Linux root-owned inherited FDs')
    def test_public_reader_bounds_hung_preflight_and_kills_descendants(self):
        for mode in ('ensure-user-hang', 'raw-status-hang'):
            rows = self._through_public_production_reader(mode)
            self.assertNotEqual(rows[0]['status'], 'observed')
            pid = int((self.root/'hung.pid').read_text())
            path = Path(f'/proc/{pid}/stat')
            if path.exists():
                self.assertEqual(path.read_text().split(') ',1)[1][0], 'Z')
    @unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == 0, 'genuine Linux root-owned inherited FDs')
    def test_public_reader_discards_ambiguous_generation(self):
        rows = self._through_public_production_reader('generation-change', seconds=3)
        self.assertNotEqual(rows[0]['status'], 'observed')
        self.assertIsNone(rows[0]['wallet_price'])
        self.assertEqual(rows[0]['auth_run_reference'], 'auth-B')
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
