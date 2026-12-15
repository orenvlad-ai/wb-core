#!/usr/bin/env python3
"""Run the real daily queue and Stage E in a temporary store, with no network."""
import copy
import json
import os
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.search_cluster_cleaner_daily_smoke import NOW, Source
from apps.search_cluster_cleaner_onboarding_smoke import setup, Sandbox, GENERATION, LocalStageEAdapter, stage_e
from packages.application.search_cluster_cleaner_authority import CleanerAuthority
from packages.application.search_cluster_cleaner_admission import AdmissionGuard
from packages.application.search_cluster_cleaner_migration import shadow_import, cutover
from packages.application.search_cluster_cleaner_daily import DailyCleanerScheduler, save_schedules, history
from packages.application.search_cluster_cleaner_daily_auto import DailyOnboarding
from packages.application.search_cluster_cleaner_batch_eligibility import eligibility_rows
from packages.application.change_registry import ChangeRegistryRepository
from packages.contracts.search_cluster_cleaner import Principal, Target, CleanerError, digest
from packages.adapters.search_cluster_cleaner_wb import activity_by_pair, AccountLimiter, CleanerWbSource, WbReadError
from packages.adapters.official_api_runtime import OfficialApiRuntimeConfig
from packages.application.search_cluster_cleaner_batch import BatchCleanerCoordinator
from packages.application.search_cluster_cleaner_self_service import ManualCleanerCoordinator
from packages.application.search_cluster_cleaner_web import CleanerWeb
from apps.search_cluster_cleaner_write_fixture import FakeWB, Clock, Q1

OWNER = Principal('owner', True, True, True)
OLD = Target(11, 101, contract_verified=True)
NEW = Target(21, 202, contract_verified=True)
ALT = Target(22, 203, contract_verified=True)


def stats(a, n, views=0, spend=0):
    return dict(advertId=a, views=100, sum=80, days=[
        dict(date='2026-09-28T00:00:00Z', apps=[dict(nms=[dict(nmId=n, views=views, sum=spend)])])])


class Campaigns(Source):
    def __init__(self, targets):
        super().__init__(targets)
        self.stats_calls = 0
        self.seen = {NEW.key, ALT.key}
        self.search = {t.key for t in targets}
        self.changes = set()

    def count_statuses(self, deadline):
        return {t.advert_id:t.status for t in self.targets}

    def search_only(self, target):
        return target.key in self.search

    def refresh_target(self, t):
        if t.key in self.changes:
            raise CleanerError('target_changed', 'Изменился товар')
        return t, (t.nm_id,)

    def daily_activity(self, targets, day):
        self.stats_calls += 1
        return {t.key: 'active' if t.key in self.seen else 'waiting' for t in targets}


@contextmanager
def scenario(targets=(OLD, NEW), *, enabled=True):
    with Sandbox() as box:
        _, cards, _ = setup(box)
        app = box.service()
        ChangeRegistryRepository(box.runtime).initialize_schema()
        (box.runtime / '.auto-updates-policy.json').write_text('{"master_desired":true}')
        app.clock = lambda: '2026-09-26T22:00:00+00:00'
        save_schedules(app, OWNER, GENERATION, dict(request_id='auto-schedule-0001', expected_revision=1,
                       schedules=[dict(id='default', time='03:45', enabled=True)]))
        auth = CleanerAuthority(box.admission, app.store)
        auth.replace_permissions(account=app.account, generation=GENERATION, actor='admin', expected_revision=0,
                                 grants=[dict(target=OLD.key, rules_version=app.rules_version,
                                              expires_at=time.time()+3600)])
        snap = dict(version=1, account=app.key, published_at=time.time(), catalog_version='test',
                    items=[dict(nm_id=n, item_id='sku-'+str(n), archived=False, product_type=p)
                           for n,p in [(101,'clean'),(202,'no_frame_clean'),(203,'no_frame_matte')]])
        auth.snapshot_path.write_text(json.dumps(dict(snap, sha256=digest(snap))))
        source = Campaigns(list(targets))
        auto = DailyOnboarding(LocalStageEAdapter(runtime_dir=box.runtime, env_file=box.env, admission_dir=box.admission))
        scheduler = DailyCleanerScheduler(app, generation=GENERATION, source_factory=lambda: source,
                                          deployment_check=lambda: True, now=lambda: NOW-timedelta(seconds=30), onboarding=auto)
        with patch.dict(os.environ, CLEANER_SERVICE_PROCESS='1', CLEANER_STAGE_E_CONFIG_PATH=str(box.admission/'stage-e-config.json')), \
             patch.object(stage_e, 'fetch_current_card', side_effect=lambda n: copy.deepcopy(cards[n])), \
             patch('packages.application.search_cluster_cleaner_onboarding.time.sleep', return_value=None):
            guard = AdmissionGuard(box.admission, app.store)
            shadow = shadow_import(app.store, guard, evidence='synthetic auto onboarding')
            cutover(app.store, guard, evidence='synthetic auto onboarding', expected_shadow_digest=shadow['digest'])
            assert app.store.separated
            if enabled:
                auth.configure_daily(app, GENERATION, actor='admin', expected_revision=1, expires_at=time.time()+3600)
            yield app, scheduler, source, auth, cards


def summary(app):
    return history(app, OWNER, saved_only=True)['items'][0]['details']['onboarding']


class Tests(unittest.TestCase):
    def test_exact_stats(self):
        classify = lambda rows: activity_by_pair(rows, [NEW], NOW.date(), NOW.date()+timedelta(days=1))[NEW.key]
        self.assertEqual(classify([stats(21, 202, 1)]), 'active')
        self.assertEqual(classify([stats(21, 202, spend=0.01)]), 'active')
        self.assertEqual(classify([stats(21, 202)]), 'waiting')
        mixed = stats(21, 202)
        partial = dict(nmId=202, views=0)
        mixed['days'][0]['apps'].append(dict(nms=[partial]))
        self.assertEqual(classify([mixed]), 'unavailable')
        partial['views'] = 1
        self.assertEqual(classify([mixed]), 'active')
        for invalid in ([], [stats(22, 202, 3)], [stats(21, 999, 5)], [stats(21, 202, True)],
                        [stats(21, 202, -1)], [stats(21, 202, spend=float('nan'))],
                        [stats(21, 202, 1)]*2, [dict(advertId=21, views=200)]):
            self.assertNotEqual(classify(invalid), 'active')

    def test_real_admission_and_frozen_batch(self):
        with scenario((OLD, NEW, ALT, Target(23, 203, payment_type='cpc'))) as (app, daily, src, auth, cards):
            src.seen.remove(ALT.key)
            result = daily.tick()
            self.assertEqual(result['selected_count'], 2, result)
            self.assertEqual(summary(app)['connected'], 1)
            self.assertEqual(summary(app)['waiting'], 1)
            self.assertEqual(summary(app)['review'], 0)
            self.assertEqual(src.stats_calls, 1)
            self.assertIsNone(daily.tick())
            self.assertEqual(src.stats_calls, 1)
            rows = eligibility_rows(app, GENERATION, src.targets)
            self.assertEqual([r['advert_id'] for r in rows if r['eligible']], [11, 21])
            with app.store.read() as c:
                self.assertEqual(app._profile(c, 202).kind, 'clean')
                self.assertIsNone(app._profile(c, 203))
                self.assertEqual(c.execute('SELECT count(*) FROM cleaner_write_operations').fetchone()[0], 0)
            self.assertFalse((auth.directory/'initial-empty-journal.json').exists())
            grants = auth._read(auth.path)
            self.assertEqual(set(grants['grants']), {OLD.key, NEW.key})
            with self.assertRaises(CleanerError), auth.permit(grants, NEW.key):
                pass
            with auth.permit(grants, NEW.key, daily=True):
                pass
            auth.revoke(NEW.key, actor='admin', expected_revision=grants['revision'])
            with self.assertRaises(CleanerError), auth.permit(grants, NEW.key, daily=True):
                pass

    def test_restart_and_resume_keep_profile_and_authority(self):
        with scenario() as (app, daily, src, auth, cards):
            first = daily.tick()
            grant = auth._read(auth.path)
            app.record_manual_batch(first['batch_id'], state='complete', stage='finished', current_index=2)
            daily.reconcile_finished()
            src.targets = [OLD, Target(21, 202, status=11, contract_verified=True)]
            daily.now = lambda: NOW+timedelta(days=1, seconds=-30)
            pause = daily.tick()
            self.assertEqual(pause['selected_count'], 1)
            app.record_manual_batch(pause['batch_id'], state='complete', stage='finished', current_index=1)
            daily.reconcile_finished()
            src.targets = [OLD, NEW]
            daily.now = lambda: NOW+timedelta(days=2, seconds=-30)
            self.assertEqual(daily.tick()['selected_count'], 2)
            self.assertEqual(summary(app)['connected'], 0)
            self.assertEqual(src.stats_calls, 1)
            self.assertEqual(auth._read(auth.path), grant)
            web = CleanerWeb(app, generation=GENERATION, batch_catalog_targets=src.targets)
            rows = web.batch_eligibility(OWNER)['items']
            self.assertEqual([r['advert_id'] for r in rows if r['eligible']], [11])
            self.assertEqual([r['reason'] for r in rows if not r['eligible']], ['manual_grant_required'])

    def test_response_lost_after_registration(self):
        with scenario() as (app, daily, src, auth, cards):
            adapter = daily.onboarding.adapter
            submit = adapter.apply
            def lost(*args, **kwargs):
                submit(*args, **kwargs)
                raise TimeoutError()
            with patch.object(adapter, 'apply', side_effect=lost) as called:
                self.assertEqual(daily.tick()['selected_count'], 2)
                self.assertEqual(called.call_count, 1)
            self.assertEqual(summary(app)['targets'], [NEW.key])

    def test_revoke_during_final_card_read(self):
        with scenario() as (app, daily, src, auth, cards):
            calls = []
            def revoke(nm):
                calls.append(nm)
                if len(calls) == 3:
                    auth.configure_daily(app, GENERATION, actor='admin', expected_revision=2, expires_at=None)
                return copy.deepcopy(cards[nm])
            with patch.object(stage_e, 'fetch_current_card', side_effect=revoke):
                self.assertEqual(daily.tick()['selected_count'], 1)
            self.assertEqual(calls, [202]*3)
            self.assertFalse((auth.directory/'sku-admission-journal.json').exists())
            with app.store.read() as c:
                self.assertIsNone(app._profile(c, NEW.nm_id))

    def test_explicit_renewal_and_removal(self):
        with scenario((NEW, ALT)) as (app, daily, src, auth, cards):
            self.assertEqual(daily.tick()['selected_count'], 2)
            old = auth._read(auth.path)
            revoked = auth.revoke(ALT.key, actor='admin', expected_revision=old['revision'])
            expiry = time.time()+7200
            updated = auth.configure_daily(app, GENERATION, actor='admin', expected_revision=revoked['revision'],
                                           expires_at=expiry, renew_existing=True)
            self.assertEqual(updated['grants'][NEW.key]['expires_at'], expiry)
            self.assertEqual(updated['grants'][ALT.key], revoked['grants'][ALT.key])
            with self.assertRaises(CleanerError), auth.permit(updated, ALT.key, daily=True):
                pass
            with self.assertRaises(CleanerError), auth.permit(updated, NEW.key, actor='owner'):
                pass
            removed = auth.replace_permissions(account=app.account, generation=GENERATION, actor='admin',
                                               expected_revision=updated['revision'], grants=[])
            self.assertEqual(set(removed['daily_excluded']), {NEW.key, ALT.key, OLD.key})
            with self.assertRaises(CleanerError), auth.permit(removed, NEW.key, daily=True):
                pass

    def test_zones_and_exact_live_membership(self):
        with scenario() as (app, daily, src, auth, cards):
            wb = CleanerWbSource(account=app.account, runtime=OfficialApiRuntimeConfig('synthetic','http://127.0.0.1',2),
                                 fixture=True)
            wb.daily_auto_targets = {NEW.key}
            for version in ['v2', 'v3']:
                wb.campaign_version = version
                for modes, nms, success in [(['search'], [202], True), (['search','recommendations'], [202], False),
                                              (['recommendations'], [202], False), (['combined'], [202], False),
                                              ([], [202], False), (['search'], [202,203], False)]:
                    ad = dict(id=21, status=9, bid_type='manual', nm_settings=[dict(nm_id=n) for n in nms],
                              settings=dict(payment_type='cpm', placements=dict(search='search' in modes,
                                  recommendations='recommendations' in modes, combined='combined' in modes)))
                    if version == 'v3':
                        ad = dict(advertId=21, status=9, currency='RUB',
                                  settings=dict(name='fixture', paymentType='cpm', placements=modes),
                                  nms=[dict(nmId=n, bids=[dict(type=p, value=10000) for p in modes]) for n in nms])
                    with self.subTest(version=version, modes=modes, nms=nms), \
                         patch.object(wb, '_call', return_value=dict(adverts=[ad])):
                        if success:
                            self.assertEqual(wb.refresh_target(NEW)[1], (202,))
                        else:
                            with self.assertRaises(WbReadError):
                                wb.refresh_target(NEW)

    def test_loopback_discovery_to_daily_receipt(self):
        # Real scheduler, HTTP parser, split stores, Stage E and queues, isolated WB.
        for case in ['fresh', 'manual_fresh', 'omitted', 'confirmed', 'prepare_ready', 'write_ready', 'lost_write_answer', 'recovered', 'uncertain',
                     'manual', 'manual_revoke', 'manual_lost_write_answer']:
            manual = case.startswith('manual')
            omitted = case == 'omitted'
            fresh = case in {'fresh', 'manual_fresh'}
            with self.subTest(case=case), scenario((NEW,)) as (app, daily, src, auth, cards):
                fake = FakeWB()
                fake.targets[21] = fake.targets.pop(11)
                fake.targets[21].update(nm=202, members=[202], minus=[], stats=[Q1])
                response = fake.response
                def answer(method, path, body):
                    if path.startswith('/adv/v3/fullstats?'):
                        fake.calls.append((method, path, body))
                        return 200, [stats(21, 202, spend=0.01)]
                    if (omitted or fresh) and path.endswith('/get-minus') and not fake.targets[21]['minus']:
                        return 200, dict(items=[])
                    status, value = response(method, path, body)
                    for ad in value.get('adverts', []):
                        if 'settings' in ad:
                            ad['settings']['placements'] = dict(search=True, recommendations=False)
                            if fresh:
                                start = (NOW-timedelta(hours=2)).isoformat()
                                ad['timestamps'] = dict(created=(NOW-timedelta(hours=3)).isoformat(),
                                                        started=start, updated=start, ended=None)
                    return status, value
                fake.response = answer
                clock = Clock()
                clock.base = NOW-timedelta(seconds=30)
                app.clock = clock
                with fake.server() as url, patch.dict(os.environ, WB_CAMPAIGN_DETAILS_VERSION='v2'):
                    wb = CleanerWbSource(account=app.account, runtime=OfficialApiRuntimeConfig('synthetic',url,2),
                                         fixture=True, clock=clock, monotonic=clock.monotonic,
                                         limiter=AccountLimiter(monotonic=clock.monotonic, sleep=clock.advance))
                    daily.source_factory = lambda: wb
                    parent = BatchCleanerCoordinator(app, generation=GENERATION, source_factory=lambda: wb,
                                                     preparation=daily.prepare_manual)
                    child = ManualCleanerCoordinator(app, daily.onboarding.adapter)
                    original_cleaner = stage_e.KeywordCleaner
                    with patch.object(CleanerWbSource, 'from_env', return_value=wb), \
                         patch.object(CleanerAuthority, 'require_actor', autospec=True), \
                         patch.object(stage_e, 'KeywordCleaner', side_effect=lambda *a, **k: original_cleaner(*a, clock=clock, **k)):
                        if manual:
                            web = CleanerWeb(app, generation=GENERATION)
                            web.service_owner = True
                            auth.configure_daily(app, GENERATION, actor='admin', expected_revision=2,
                                                 include_manual=True, expires_at=time.time()+3600)
                            result = web.start_manual_batch(dict(request_id='manual-loopback-001',selected_categories=['active'],
                                targets=[dict(advert_id=NEW.advert_id,nm_id=NEW.nm_id)]), OWNER)
                        else:
                            result = daily.tick()
                        self.assertEqual(result.get('selected_count'), 1, result)
                        for _ in range(60):
                            if parent.pending_batches(): parent.tick()
                            if child.pending_jobs():
                                current = child._job(child.pending_jobs()[0])
                                if case in {'recovered', 'uncertain'} and current['stage'] == 'write_ready':
                                    self._recover_before_dispatch(app, auth, parent, child, current, clock, fake, case == 'uncertain')
                                    break
                                if current['stage'] == case or case == 'manual_revoke' and current['stage'] == 'write_ready':
                                    auth.revoke(NEW.key, actor='admin', expected_revision=auth._read(auth.path)['revision'])
                                if case.endswith('lost_write_answer') and current['stage'] == 'write_ready':
                                    # A response lost after acceptance must never release this child as unsent.
                                    submit = child.adapter.apply
                                    def disconnect(*args, **kwargs):
                                        from apps.production_apply_contract import AmbiguousSubmit
                                        submit(*args, **kwargs)
                                        auth.revoke(NEW.key, actor='admin', expected_revision=auth._read(auth.path)['revision'])
                                        raise AmbiguousSubmit('lost answer')
                                    with patch.object(child.adapter, 'apply', side_effect=disconnect):
                                        child.tick()
                                else:
                                    child.tick()
                            if manual:
                                saved = app.manual_batch_snapshot(result['batch_id'], OWNER)
                                if saved['state'] in ('complete', 'partial', 'failed'): break
                            else:
                                saved = daily.reconcile_finished()
                                if saved: break
                        else:
                            with app.store.read() as db:
                                latest = db.execute("SELECT kind,facts FROM cleaner_events ORDER BY sequence DESC LIMIT 4")
                                self.fail('worker did not finish ' + str([(r['kind'], {k:v for k,v in json.loads(r['facts']).items()
                                   if k in ('stage','state','error','error_code','authority_wait_reason','retry_cause','resource_wait_reason')})
                                   for r in latest]))
                    if case in {'recovered', 'uncertain'}:
                        continue
                    self.assertEqual(len([p for _,p,_ in fake.calls if 'fullstats?' in p and 'ids=21' in p]), 1)
                    if manual:
                        self.assertEqual(saved['onboarding']['managed'], [NEW.key])
                        revoked = case == 'manual_revoke'
                        self.assertEqual(len(fake.writes), 0 if revoked else 1, saved)
                        self.assertEqual(saved['state'], 'partial' if revoked else 'complete', saved)
                        if revoked:
                            self.assertEqual(saved['item_updates']['0']['error_code'], 'daily_permission_lost')
                        continue
                    self.assertEqual(summary(app)['awaiting_minus'], [NEW.key] if omitted else [])
                    accepted = case in {'confirmed', 'lost_write_answer', 'fresh'}
                    self.assertEqual(len(fake.writes), int(accepted), history(app, OWNER)['items'][0])
                    self.assertEqual(saved['state'], 'complete' if accepted else 'partial')
                    if case in {'prepare_ready', 'write_ready'}:
                        self.assertEqual(summary(app)['issues'][NEW.key], 'daily_permission_lost')
                    if omitted:
                        self._confirmed_next_day(app, daily, auth, clock, wb, parent, child, fake)

    def _recover_before_dispatch(self, app, auth, parent, child, current, clock, fake, pending_readback):
        # Interrupt after durable preparation, before the submission right exists.
        original = type(app).renew_lease
        def interrupt(cleaner, *args, **kwargs):
            if kwargs.get('phase') == 'waiting_rate_limit':
                raise OSError('synthetic interruption before dispatch')
            return original(cleaner, *args, **kwargs)
        with patch.object(type(app), 'renew_lease', interrupt):
            child.tick()
        self.assertEqual(fake.writes, [])
        clock.advance(240)
        app.record_manual_job(current['job_id'], next_readback_at=0)
        parked = child.tick()
        self.assertEqual(parked.get('error_code'), 'local_not_submitted_retry', str(parked)[:420])
        parent.tick()
        parent.now = lambda: time.time()+301
        parent.tick()
        rearmed = child._job(current['job_id'])
        self.assertEqual(rearmed['stage'], 'write_previewing')
        with app.store.transaction() as db:
            row = db.execute('SELECT operation_id,state,dispatch_count FROM cleaner_write_operations WHERE run_id=?',
                             (current['write_run_id'],)).fetchone()
            self.assertEqual((row['state'], row['dispatch_count']), ('cancelled_before_send', 0))
            if pending_readback:
                # Even a conflicting queue receipt must block release of a possible write.
                db.execute('INSERT INTO cleaner_readback_jobs(operation_id,account) VALUES(?,?)',
                           (row['operation_id'], app.key))
        auth.revoke(NEW.key, actor='admin', expected_revision=auth._read(auth.path)['revision'])
        result = child.tick()
        self.assertEqual(fake.writes, [])
        if pending_readback:
            self.assertEqual(result['state'], 'waiting')
            self.assertEqual(child.pending_jobs(), [current['job_id']])
            self.assertEqual(parent.tick()['current_index'], 0)
        else:
            self.assertEqual(result['error_code'], 'daily_permission_lost')
            self.assertEqual(child.pending_jobs(), [])
            self.assertEqual(parent.tick()['state'], 'partial')

    def _confirmed_next_day(self, app, daily, auth, clock, wb, parent, child, fake):
        # The owner supplies a separate exact confirmation after the first report.
        from packages.application.search_cluster_cleaner_initial_empty import build_declaration, journal
        from apps.search_cluster_cleaner_onboarding_smoke import write_private
        adapter = daily.onboarding.adapter
        identifier = 'test-explicit-confirmation'
        proof = build_declaration(cleaner=app, evidence_id=identifier,
            pairs=[dict(advert_id=NEW.advert_id, nm_id=NEW.nm_id)], runtime_sha=adapter.runtime_sha,
            confirmed_at=clock(), confirmation='Test owner reviewed creation and confirms this pair had no exclusions.')
        request = dict(mode='initial_empty', evidence_id=identifier, evidence_sha256=write_private(
            auth.directory / ('initial-empty.'+identifier+'.json'), proof))
        original_cleaner = stage_e.KeywordCleaner
        with patch.object(CleanerWbSource, 'from_env', return_value=wb), \
             patch.object(stage_e, 'KeywordCleaner', side_effect=lambda *a, **k: original_cleaner(*a, clock=clock, **k)):
            adapter.apply(request, identifier, adapter.preview(request, identifier))
            self.assertEqual(adapter.readback(request, identifier)['state'], 'applied')
            clock.seconds = 86400
            daily.now = lambda: NOW+timedelta(days=1, seconds=-30)
            self.assertEqual(daily.tick()['selected_count'], 1)
            for _ in range(30):
                if parent.pending_batches(): parent.tick()
                if child.pending_jobs(): child.tick()
                saved = daily.reconcile_finished()
                if saved: break
        self.assertEqual(len(fake.writes), 1)
        self.assertEqual(saved['state'], 'complete')
        self.assertEqual(summary(app)['connected'], 0)
        self.assertEqual(journal(auth.directory)['pairs'][NEW.key]['state'], 'claimed')

    def _six_cards(self, targets, auth, cards):
        from apps.search_cluster_cleaner_stage_e_recovery_smoke import semantic_fixture_card
        catalog = auth._read(auth.snapshot_path)
        catalog.pop('sha256')
        expected = {}
        for i, target in enumerate(targets):
            n = target.nm_id
            model = 'iPhone 18 Pro' + (' Max' if i % 2 else '')
            vendor, kind = [('Clean', 'clean'), ('Matte', 'matte'), ('Anti-Spy', 'anti')][i//2]
            catalog['items'].append(dict(nm_id=n, item_id='sku-'+str(n), archived=False,
                                         product_type='anti_spy' if kind == 'anti' else kind))
            card = dict(semantic_fixture_card(n), subject_id=1571, vendor_code=f'({vendor}) {model}',
                        title=f'Защитное стекло {model}')
            card['characteristics'][0]['value'] = ['Apple', model]
            cards[n] = card
            expected[n] = (kind, 'black', ('18 promax' if i % 2 else '18 pro',))
        auth.snapshot_path.write_text(json.dumps(dict(catalog, sha256=digest(catalog))))
        return expected

    def test_first_fill_rejects_ambiguous_history_and_dates(self):
        from packages.application.search_cluster_cleaner_initial_empty import InitialEmptyPolicy
        from packages.contracts.search_cluster_cleaner import Snapshot
        targets = [Target(100+i, 400+i, contract_verified=True) for i in range(6)]
        with scenario(targets) as (app, daily, src, auth, cards):
            self._six_cards(targets, auth, cards)
            with self._v3_batches(app, daily, targets) as (fake, times, run):
                times[100].pop('ended')
                times[101]['created'] = (NOW-timedelta(days=21)).isoformat()
                times[102]['updated'] = (NOW-timedelta(minutes=60)).isoformat()
                times[103]['started'] = times[103]['updated'] = (NOW+timedelta(days=1)).isoformat()
                # A real earlier partial event, without a new on-disk marker.
                with app.store.transaction() as c:
                    app._event(c, 'partial_snapshot_preview', dict(target=targets[4].key,
                               queries=[dict(observed_state='archived')]))
                # A preview saw an exclusion, but the campaign response had no dates.
                preview = InitialEmptyPolicy(app, auth.directory, GENERATION, '')
                preview.resolve(Snapshot(targets[5], app.clock(), {'old':'excluded'}, (), {},
                                         False, ('minus_pair_omitted',)), campaign_times=None)
                self.assertEqual(run(0)['state'], 'partial')
                self.assertEqual(set(summary(app)['awaiting_minus']), {t.key for t in targets})
                self.assertEqual(fake.writes, [])

    def test_first_fill_remembers_list_before_stats_timeout(self):
        from packages.application.search_cluster_cleaner_initial_empty import InitialEmptyPolicy, history as blocked
        with scenario((NEW, ALT)) as (app, daily, src, auth, cards):
            with self._v3_batches(app, daily, [NEW, ALT]) as (fake, times, run):
                wb = daily.source_factory()
                wb.initial_empty_policy = InitialEmptyPolicy(app, auth.directory, GENERATION, '')
                fake.codes['/adv/v0/normquery/stats'] = 408
                for t, field in ((NEW, 'minus'), (ALT, 'archived')):
                    fake.targets[t.advert_id][field] = ['old']
                    with self.assertRaises(WbReadError) as error:
                        wb.snapshot(t)
                    self.assertEqual(error.exception.code, 'source_temporarily_unavailable')
                    fake.targets[t.advert_id][field] = []
                fake.codes.clear()
                with app.store.read() as db:
                    # Known exclusions also fence a subsequent owner declaration.
                    self.assertEqual(blocked(db, app, auth.directory, NEW.key), 'known_nonempty_minus')
                    self.assertIsNone(blocked(db, app, auth.directory, ALT.key))
                    self.assertEqual(blocked(db, app, auth.directory, ALT.key, automatic=True), 'known_nonempty_minus')
                self.assertEqual(run(0)['state'], 'partial')
                self.assertEqual(set(summary(app)['awaiting_minus']), {NEW.key, ALT.key})
                self.assertEqual(fake.writes, [])

    def test_first_fill_drift_after_prepare(self):
        from packages.application.search_cluster_cleaner_first_fill import marker, closed
        from packages.application.search_cluster_cleaner_initial_empty import InitialEmptyPolicy
        from packages.contracts.search_cluster_cleaner import Snapshot
        with scenario((NEW,)) as (app, daily, src, auth, cards):
            with self._v3_batches(app, daily, [NEW]) as (fake, times, run):
                # A second reader discovers an exclusion after the first reader
                # claimed its one shot. The final get-minus still omits the pair.
                preview = InitialEmptyPolicy(app, auth.directory, GENERATION, '')
                def during_preflight(endpoint, body):
                    if endpoint.endswith('/list') and marker(auth.directory, app.key, NEW.key).exists():
                        preview.resolve(Snapshot(NEW, app.clock(), {'old':'excluded'}, ('old',), {}, True))
                fake.on_call = during_preflight
                self.assertNotEqual(run(0)['state'], 'complete')
                self.assertTrue(closed(auth.directory, app.key, NEW.key).exists())
                self.assertEqual(fake.writes, [])
                with app.store.read() as db:
                    op = db.execute('SELECT state, dispatch_count FROM cleaner_write_operations').fetchone()
                    self.assertEqual(tuple(op), ('cancelled_before_send', 0))

    def test_first_fill_after_partial_six_v3(self):
        # Simulate the previous release's incomplete receipt, then run with the
        # new rule and the same immutable enrollment, without re-enrollment.
        from packages.application import search_cluster_cleaner_first_fill as first_fill
        targets = [Target(100+i, 400+i, contract_verified=True) for i in range(6)]
        with scenario(targets) as (app, daily, src, auth, cards):
            self._six_cards(targets, auth, cards)
            with self._v3_batches(app, daily, targets) as (fake, times, run):
                for t in targets:
                    fake.targets[t.advert_id]['stats'] = ['для iphone'] if t == targets[3] else []
                with patch.object(first_fill, 'evidence', return_value=None):
                    previous = run(0)
                self.assertEqual(previous['state'], 'partial')
                self.assertEqual(set(summary(app)['awaiting_minus']), {t.key for t in targets})
                self.assertEqual(fake.writes, [])
                current = run(1)
                self.assertEqual(current['state'], 'complete')
                result = history(app, OWNER, saved_only=True)['items'][0]['details']
                self.assertEqual((result['completed_campaigns'],result['checked_keys'],result['confirmed_excluded']), (6,1,1))
                self.assertEqual(summary(app)['connected'], 0)
                self.assertEqual(summary(app)['awaiting_minus'], [])
                self.assertEqual(fake.writes, [dict(advert_id=103, nm_id=403, norm_queries=['для iphone'])])
                with app.store.read() as db:
                    proofs = [json.loads(r[0])['evidence'] for r in db.execute(
                        "SELECT facts FROM cleaner_events WHERE kind='initial_empty_basis'")]
                self.assertEqual({r['target'] for r in proofs}, {t.key for t in targets})
                self.assertTrue(all(r['basis'] == first_fill.BASIS and r['origin_batch'] == previous['batch_id']
                                    for r in proofs))
                # A no-change scan does not consume the single first write.
                # A lost WB entry for an already written pair cannot grant a second.
                fake.targets[103]['minus'] = []
                fake.targets[100]['stats'] = [Q1]
                self.assertEqual(run(2)['state'], 'partial')
                self.assertEqual(summary(app)['awaiting_minus'], [targets[3].key])
                self.assertEqual([x['advert_id'] for x in fake.writes], [103, 100])

    @contextmanager
    def _v3_batches(self, app, daily, targets):
        from urllib.parse import parse_qs, urlparse
        fake = FakeWB()
        base = fake.targets.pop(11)
        start = (NOW-timedelta(hours=2)).isoformat()
        times = {}
        for t in targets:
            fake.targets[t.advert_id] = dict(copy.deepcopy(base), nm=t.nm_id, members=[t.nm_id], minus=[], stats=[Q1])
            times[t.advert_id] = dict(created=(NOW-timedelta(hours=3)).isoformat(), started=start, updated=start, ended=None)
        response = fake.response
        def answer(method, path, body):
            query = parse_qs(urlparse(path).query)
            if path.startswith('/api/advert/v3/adverts?'):
                ids = [int(i) for i in query['advertIds'][0].split(',')]
                return 200, dict(adverts=[dict(advertId=i, status=9, currency='RUB', timestamps=times[i],
                    settings=dict(name='Search fixture', paymentType='cpm', placements=['search']),
                    nms=[dict(nmId=fake.targets[i]['nm'], bids=[dict(type='search', value=10000)])]) for i in ids])
            if path.startswith('/adv/v3/fullstats?'):
                ids = [int(i) for i in query['ids'][0].split(',')]
                return 200, [stats(i, fake.targets[i]['nm'], spend=0.01) for i in ids]
            if path.endswith('/get-minus') and not fake.targets[body['items'][0]['advert_id']]['minus']:
                return 200, dict(items=[])
            return response(method, path, body)
        fake.response = answer
        clock = Clock()
        clock.base = NOW-timedelta(seconds=30)
        app.clock = clock
        with fake.server() as url, patch.dict(os.environ, WB_CAMPAIGN_DETAILS_VERSION='v3'):
            wb = CleanerWbSource(account=app.account, runtime=OfficialApiRuntimeConfig('synthetic',url,2),
                                 fixture=True, clock=clock, monotonic=clock.monotonic,
                                 limiter=AccountLimiter(monotonic=clock.monotonic, sleep=clock.advance))
            daily.source_factory = lambda: wb
            parent = BatchCleanerCoordinator(app, generation=GENERATION, source_factory=lambda: wb,
                                             preparation=daily.prepare_manual)
            child = ManualCleanerCoordinator(app, daily.onboarding.adapter)
            original_cleaner = stage_e.KeywordCleaner
            def run(day):
                clock.seconds = day*86400
                daily.now = lambda: clock.base+timedelta(days=day)
                result = daily.tick()
                self.assertEqual(result.get('selected_count'), len(targets), result)
                for _ in range(40*len(targets)):
                    if parent.pending_batches(): parent.tick()
                    if child.pending_jobs():
                        current = child.tick()
                        if current and current.get('state') == 'ambiguous':
                            # Advance beyond the worker lease, then recover the same
                            # cancelled operation through the normal readback path.
                            clock.advance(240)
                            app.record_manual_job(current['job_id'], next_readback_at=0)
                    elif not parent.pending_batches():
                        parent.now = lambda: time.time() + 7500
                    saved = daily.reconcile_finished()
                    if saved: return saved
                with app.store.read() as db:
                    stages = [dict(json.loads(r[1]), event=r[0]) for r in db.execute(
                        "SELECT kind,facts FROM cleaner_events ORDER BY sequence DESC LIMIT 12")]
                    ops = [tuple(r) for r in db.execute('SELECT state,dispatch_count FROM cleaner_write_operations')]
                    self.fail(str((ops, [{k:v for k,v in row.items() if k in (
                        'event','state','stage','reason','retry_cause','error','error_code','can_recheck',
                        'resource_wait_reason','authority_wait_reason')} for row in stages])))
            with patch.object(CleanerWbSource, 'from_env', return_value=wb), \
                 patch.object(stage_e, 'KeywordCleaner', side_effect=lambda *a, **k: original_cleaner(*a, clock=clock, **k)):
                yield fake, times, run

    def test_six_framed_skus_then_last_first_impression(self):
        targets = [Target(100+i, 400+i, contract_verified=True) for i in range(6)]
        clicks = [Target(200+i, 400+i, payment_type='cpc') for i in range(6)]
        with scenario([OLD, *targets, *clicks]) as (app, daily, src, auth, cards):
            expected = self._six_cards(targets, auth, cards)
            src.seen = {t.key for t in targets[:-1]}
            first = daily.tick()
            self.assertEqual(first['selected_count'], 6)
            self.assertEqual(summary(app)['connected'], 5)
            self.assertEqual(summary(app)['issues'], {targets[-1].key: 'waiting_activity'})
            app.record_manual_batch(first['batch_id'], state='complete', stage='finished', current_index=6)
            self.assertEqual(daily.reconcile_finished()['state'], 'complete')
            daily.now = lambda: NOW+timedelta(days=1, seconds=-30)
            src.seen.add(targets[-1].key)
            self.assertEqual(daily.tick()['selected_count'], 7)
            self.assertEqual(summary(app)['targets'], [targets[-1].key])
            with app.store.read() as conn:
                for n in expected:
                    p = app._profile(conn, n)
                    self.assertEqual((p.kind, p.frame, tuple(p.models)), expected[n])
                    self.assertEqual(p.version, 1)
            self.assertEqual(set(auth._read(auth.path)['grants']), {OLD.key, *src.seen})

    def test_revocation_after_queue_does_not_block_next_campaign(self):
        early = Target(7, 202, contract_verified=True)
        for stage in ('fetching','scan_ready'):
            with self.subTest(stage=stage), scenario((early, OLD)) as (app, daily, src, auth, cards):
                src.seen.add(early.key)
                queued = daily.tick()
                self.assertEqual(queued['selected_count'], 2)
                parent = BatchCleanerCoordinator(app, generation=GENERATION, source_factory=lambda: src)
                worker = ManualCleanerCoordinator(app, daily.onboarding.adapter)
                parent.tick()
                job_id, = worker.pending_jobs()
                if stage == 'scan_ready':
                    app.record_manual_job(job_id, state='running', stage=stage)
                rights = auth._read(auth.path)
                auth.revoke(early.key, actor='admin', expected_revision=rights['revision'])
                with patch.object(worker, '_launch', side_effect=AssertionError('no WB operation permitted')):
                    result = worker.tick()
                self.assertEqual(result['error_code'], 'daily_permission_lost')
                self.assertEqual(worker.pending_jobs(), [])
                parent.tick()
                second, = worker.pending_jobs()
                self.assertEqual(worker._job(second)['advert_id'], OLD.advert_id)
                with app.store.read() as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM cleaner_write_operations').fetchone()[0], 0)
                    self.assertEqual(db.execute('SELECT state FROM cleaner_runs WHERE run_id=?',
                                                (result['scan_run_id'],)).fetchone()[0], 'stopped')

    def test_cancel_during_last_campaign_request(self):
        with scenario() as (app, daily, src, auth, cards):
            refresh = src.refresh_target
            hits = []
            def cancel(t):
                hits.append(t.key)
                if len(hits) == 3:
                    with app.store.transaction() as db:
                        db.execute('UPDATE cleaner_daily_schedules SET enabled=0 WHERE account=?', (app.key,))
                return refresh(t)
            src.refresh_target = cancel
            self.assertEqual(daily.tick()['state'], 'skipped')
            self.assertEqual(hits, [NEW.key]*3)
            self.assertEqual(list(auth._read(auth.path)['grants']), [OLD.key])

    def test_missing_stat_rows_are_not_verified_zeros(self):
        with scenario((OLD, NEW, ALT)) as (app, daily, src, auth, cards):
            src.daily_activity = lambda targets, day: activity_by_pair([stats(21, 202)], targets, day, day)
            result = daily.tick()
            self.assertEqual(result['selected_count'], 1)
            self.assertEqual(summary(app)['issues'], {NEW.key:'waiting_activity', ALT.key:'statistics_unavailable'})
            app.record_manual_batch(result['batch_id'], state='complete', stage='finished', current_index=1)
            self.assertEqual(daily.reconcile_finished()['state'], 'partial')
            self.assertEqual(summary(app)['waiting'], 1)
            self.assertEqual(summary(app)['review'], 1)
            for days in [[], [dict(date='2026-09-28', apps=[])], [dict(date='2026-09-28', apps=[dict(nms=[])])]]:
                result = activity_by_pair([dict(advertId=21, days=days)], [NEW], NOW.date(), NOW.date()+timedelta(days=1))
                self.assertEqual(result[NEW.key], 'unavailable')

    def test_catalog_group_must_match_at_admission_and_dispatch(self):
        def change_group(auth, product_type):
            snapshot = auth._read(auth.snapshot_path)
            snapshot.pop('sha256')
            item = next(r for r in snapshot['items'] if r['nm_id'] == NEW.nm_id)
            if product_type is None:
                del item['product_type']
            else:
                item['product_type'] = product_type
            auth.snapshot_path.write_text(json.dumps(dict(snapshot, sha256=digest(snapshot))))
        for group in ('no_frame_matte', 'clean', 'other', None):
            with self.subTest(group=group), scenario() as (app, daily, src, auth, cards):
                change_group(auth, group)
                self.assertEqual(daily.tick()['selected_count'], 1)
                self.assertEqual(summary(app)['review'], 1)
                with app.store.read() as db:
                    self.assertIsNone(app._profile(db, NEW.nm_id))
                with auth.permit(auth._read(auth.path), OLD.key):
                    pass
        with scenario() as (app, daily, src, auth, cards):
            self.assertEqual(daily.tick()['selected_count'], 2)
            grant = auth._read(auth.path)
            change_group(auth, 'no_frame_matte')
            with self.assertRaises(CleanerError), auth.permit(grant, NEW.key, daily=True):
                pass
            with auth.permit(grant, OLD.key):
                pass

    def test_disabled(self):
        with scenario(enabled=False) as (app, daily, src, auth, cards):
            self.assertEqual(daily.tick()['selected_count'], 1)
            self.assertEqual(src.stats_calls, 0)
            self.assertEqual(list(auth._read(auth.path)['grants']), [OLD.key])

    def test_bad_inputs_do_not_block_existing_campaign(self):
        for case in ['wrong_zone', 'changed', 'malformed', 'stats_error', 'stale', 'revoked']:
            with self.subTest(case=case), scenario() as (app, daily, src, auth, cards):
                if case == 'wrong_zone': src.search.clear()
                if case == 'changed': src.changes.add(NEW.key)
                if case == 'malformed': cards[202]['subject_id'] = 99
                if case == 'stats_error':
                    def unavailable(*args):
                        raise TimeoutError()
                    src.daily_activity = unavailable
                if case == 'stale':
                    data = auth._read(auth.snapshot_path)
                    data.pop('sha256')
                    data['published_at'] -= 1000
                    auth.snapshot_path.write_text(json.dumps(dict(data, sha256=digest(data))))
                if case == 'revoked':
                    p = auth._read(auth.path)
                    p['grants'][NEW.key] = dict(p['grants'][OLD.key], revoked=True)
                    auth.path.write_text(json.dumps(p))
                result = daily.tick()
                self.assertEqual(result['selected_count'], 1, result)
                self.assertEqual(summary(app)['review'], 1)
                with app.store.read() as c:
                    self.assertIsNone(app._profile(c, 202))
                self.assertFalse((auth.directory/'sku-admission-journal.json').exists())


if __name__ == '__main__':
    unittest.main()
