#!/usr/bin/env python3
"""Offline contract for the common preflight and the explicit manual selection."""
import copy
from contextlib import contextmanager
import os
from datetime import timedelta
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.search_cluster_cleaner_daily_auto_smoke import (
    ALT, NEW, OLD, OWNER, NOW, GENERATION, BatchCleanerCoordinator, CleanerAuthority,
    CleanerError, CleanerWeb, CleanerWbSource, Target, activity_by_pair, digest, scenario, stats,
)
from apps.search_cluster_cleaner_stage_e_recovery_smoke import semantic_fixture_card
from apps.search_cluster_cleaner_daily_auto_smoke import (
    AccountLimiter, Clock, FakeWB, ManualCleanerCoordinator, OfficialApiRuntimeConfig, Q1, stage_e,
)
from packages.application.search_cluster_cleaner_batch import batch_status
from packages.application.search_cluster_cleaner_daily import schedules


def request(*targets, all_active=False, key='unified-manual-00001'):
    return dict(request_id=key, all_active=all_active, selected_categories=['active'],
                targets=[dict(advert_id=t.advert_id, nm_id=t.nm_id) for t in targets])


@contextmanager
def unified(targets=(OLD, NEW)):
    with scenario(targets, enabled=False) as (app, daily, src, auth, cards):
        auth.configure_daily(app, GENERATION, actor='admin', expected_revision=1,
                             expires_at=time.time()+3600, include_manual=True)
        web = CleanerWeb(app, generation=GENERATION)
        web.service_owner = True
        parent = BatchCleanerCoordinator(app, generation=GENERATION, source_factory=lambda: src,
                                         preparation=daily.prepare_manual)
        with patch.object(CleanerWbSource, 'from_env', return_value=src), \
                patch.object(CleanerAuthority, 'require_actor', autospec=True) as check:
            yield app, daily, src, auth, cards, web, parent, check


class SharedTests(unittest.TestCase):
    def test_foreign_zero_is_not_activity_or_a_veto(self):
        row = stats(21, 202, 9)
        nm = row['days'][0]['apps'][0]['nms']
        nm.append(dict(nmId=203, views=0, sum=0))
        def classify():
            return activity_by_pair([row], [NEW], NOW.date(), NOW.date()+timedelta(days=1))[NEW.key]
        self.assertEqual(classify(), 'active')
        nm[0]['views'] = 0
        nm[1]['views'] = 9
        self.assertNotEqual(classify(), 'active')
        nm.pop(0)
        self.assertNotEqual(classify(), 'active')

    def test_manual_prepares_before_first_child_and_daily_reuses(self):
        with unified() as (app, daily, src, auth, cards, web, parent, check):
            web._refresh_batch_catalog()
            view = web.batch_eligibility(OWNER)
            self.assertEqual(view['counts']['preparing'], 1)
            self.assertEqual(schedules(app,OWNER,GENERATION)['onboarding_status'],'both')
            self.assertEqual(src.stats_calls, 0)
            self.assertEqual(set(auth._read(auth.path)['grants']), {OLD.key})
            # This command deliberately names the old list only. All active
            # includes a search campaign which appeared since the last view.
            payload = request(OLD, all_active=True)
            receipt = web.start_manual_batch(payload, OWNER)
            bid = receipt['batch_id']
            self.assertEqual(receipt['selected_count'], 2)
            self.assertEqual(web.start_manual_batch(payload, OWNER), receipt)
            parent.tick()
            batch = app.manual_batch_snapshot(bid, OWNER)
            self.assertEqual(batch['onboarding']['targets'], [NEW.key])
            self.assertEqual(batch['current_index'], 0)
            self.assertEqual(src.stats_calls, 1)
            self.assertTrue(check.called)
            with app.store.read() as conn:
                self.assertIsNotNone(app._profile(conn, 202))
                self.assertEqual(conn.execute('SELECT count(*) FROM cleaner_runs').fetchone()[0], 0)
            app.record_manual_batch(bid, state='complete', stage='finished', current_index=2)
            self.assertEqual(daily.tick()['selected_count'], 2)
            self.assertEqual(src.stats_calls, 1)

    def test_63_plus_six_active_framed_search_campaigns(self):
        # A stale client knew just 63. Simulate six new search CPMs plus
        # their CPC siblings, without publishing any real WB identifiers.
        old = [OLD] + [Target(500+i, 101, contract_verified=True) for i in range(62)]
        new = [Target(100+i, 400+i, contract_verified=True) for i in range(6)]
        clicks = [Target(200+i, 400+i, payment_type='cpc') for i in range(6)]
        with unified(old) as (app, daily, src, auth, cards, web, parent, check):
            auth.replace_permissions(account=app.account, generation=GENERATION, actor='admin', expected_revision=2,
                grants=[dict(target=t.key, rules_version=app.rules_version, expires_at=time.time()+3600) for t in old])
            auth.configure_daily(app, GENERATION, actor='admin', expected_revision=3,
                                 expires_at=time.time()+3600, include_manual=True)
            web._refresh_batch_catalog()
            self.assertEqual(web.batch_eligibility(OWNER)['counts']['selectable_active'], 63)
            cards[101] = dict(semantic_fixture_card(), subject_id=1571)
            catalog = auth._read(auth.snapshot_path)
            catalog.pop('sha256')
            for i, t in enumerate(new):
                n = t.nm_id
                model = 'iPhone 18 Pro' + (' Max' if i % 2 else '')
                vendor, kind = [('Anti-Spy', 'anti_spy'), ('Matte', 'matte'), ('Clean', 'clean')][i//2]
                catalog['items'].append(dict(nm_id=n, item_id='sku-'+str(n), archived=False, product_type=kind))
                card = dict(semantic_fixture_card(n), subject_id=1571, vendor_code=f'({vendor}) {model}',
                            title=f'Защитное стекло {model}')
                card['characteristics'][0]['value'] = ['Apple', model]
                cards[n] = card
            auth.snapshot_path.write_text(json.dumps(dict(catalog, sha256=digest(catalog))))
            fake = FakeWB()
            template = fake.targets.pop(11)
            for t in old + new + clicks:
                fake.targets[t.advert_id] = dict(copy.deepcopy(template),nm=t.nm_id,members=[t.nm_id],
                                                  payment=t.payment_type,minus=[],stats=[Q1])
            response = fake.response
            stats_reads = []
            def answer(method,path,body):
                if path.startswith('/adv/v3/fullstats?'):
                    stats_reads.append(path)
                    rows = [stats(t.advert_id, t.nm_id, views=0 if i==0 else 3, spend=1 if i==0 else 0)
                            for i,t in enumerate(new)]
                    rows[-1]['days'][0]['apps'][0]['nms'].append(dict(nmId=new[1].nm_id,views=0,sum=0))
                    return 200,rows
                status,value = response(method,path,body)
                for ad in value.get('adverts', []):
                    if 'settings' in ad:
                        ad['settings']['placements'] = dict(search=True,recommendations=False)
                return status,value
            fake.response = answer
            clock = Clock()
            clock.base = NOW-timedelta(seconds=30)
            app.clock = clock
            original_cleaner = stage_e.KeywordCleaner
            with fake.server() as url, patch.dict(os.environ, WB_CAMPAIGN_DETAILS_VERSION='v2'), \
                    patch.object(stage_e,'KeywordCleaner',side_effect=lambda *a,**k: original_cleaner(*a,clock=clock,**k)):
                wb = CleanerWbSource(account=app.account, runtime=OfficialApiRuntimeConfig('synthetic',url,2),
                    fixture=True, clock=clock, monotonic=clock.monotonic,
                    limiter=AccountLimiter(monotonic=clock.monotonic, sleep=clock.advance))
                daily.source_factory = parent.source_factory = lambda: wb
                parent.project_result = False
                child = ManualCleanerCoordinator(app, daily.onboarding.adapter)
                with patch.object(CleanerWbSource, 'from_env', return_value=wb):
                    cmd = request(*old, all_active=True)
                    receipt = web.start_manual_batch(cmd, OWNER)
                    self.assertEqual(receipt['selected_count'], 69)
                    bid = receipt['batch_id']
                    parent.tick()
                    prepared = app.manual_batch_snapshot(bid, OWNER)
                    self.assertEqual(prepared['onboarding']['issues'], {})
                    self.assertEqual(set(prepared['onboarding']['targets']), {t.key for t in new})
                    self.assertEqual(len(stats_reads), 1)
                    self.assertEqual(fake.writes, [])
                    self.assertEqual(child.pending_jobs(), [])
                    self.assertEqual(set(auth._read(auth.path)['grants']), {t.key for t in old+new})
                    self.assertEqual(web.start_manual_batch(cmd, OWNER), receipt)
                    if os.environ.get('CLEANER_FIXTURE_FULL_BATCH') == '1':
                        for _ in range(69*22):
                            if not parent.pending_batches(): break
                            if child.pending_jobs(): child.tick()
                            else: parent.tick()
                        result = batch_status(app, bid, OWNER)
                        failures = [(r['advert_id'],r['state'],r['error_code']) for r in result['items']
                                    if r['state'] not in ('complete','no_change')]
                        self.assertEqual(failures, [])
                        self.assertEqual(result['completed_count'], 69)
                        self.assertEqual(result['state'], 'complete')
                        self.assertEqual(len(stats_reads), 1)
                        self.assertEqual(len(fake.writes), len({w['advert_id'] for w in fake.writes}))

    def test_one_target_uses_preparation_even_without_a_schedule(self):
        with unified((OLD,NEW,ALT)) as (app, daily, src, auth, cards, web, parent, check):
            with app.store.transaction() as c:
                c.execute('UPDATE cleaner_daily_schedules SET enabled=0')
            web._refresh_batch_catalog()
            payload=dict(request_id='manual-single-0001',advert_id=NEW.advert_id,nm_id=NEW.nm_id)
            receipt=web.start_manual_clean(payload, OWNER)
            self.assertEqual(receipt['selected_count'],1)
            self.assertEqual(parent.tick()['onboarding']['targets'], [NEW.key])
            self.assertEqual(web.start_manual_clean(payload, OWNER),receipt)
            self.assertEqual(src.stats_calls,1)
            self.assertEqual(set(auth._read(auth.path)['grants']),{OLD.key,NEW.key})
            grants=auth._read(auth.path)
            with self.assertRaises(CleanerError), auth.permit(grants, NEW.key, actor=OWNER.username):
                pass
            with self.assertRaises(CleanerError), auth.permit(grants, NEW.key, actor='other',
                    manual_policy_id=grants['daily_onboarding']['policy_id']):
                pass

    def test_all_refuses_missing_permission_bad_flag_and_incomplete_catalog(self):
        with unified() as (app, daily, src, auth, cards, web, parent, check):
            with self.assertRaisesRegex(CleanerError,'Некорректный выбор'):
                web.start_manual_batch(request(OLD,all_active='false'), OWNER)
            src.errors=['adverts_missing:21']
            with self.assertRaisesRegex(CleanerError,'неполные данные'):
                web.start_manual_batch(request(OLD,all_active=True), OWNER)
            src.errors=[]
            auth.configure_daily(app,GENERATION,actor='admin',expected_revision=2,expires_at=time.time()+3600)
            web._refresh_batch_catalog()
            view=web.batch_eligibility(OWNER)
            self.assertFalse(view['onboarding_enabled'])
            self.assertEqual(schedules(app,OWNER,GENERATION)['onboarding_status'],'daily')
            self.assertEqual(view['counts']['onboarding_blocked'],1)
            with self.assertRaisesRegex(CleanerError,'Автоподключение выключено'):
                web.start_manual_batch(request(OLD,all_active=True),OWNER)
            self.assertEqual(parent.pending_batches(),[])
            self.assertEqual(web.start_manual_batch(request(OLD),OWNER)['selected_count'],1)

    def test_paused_scope_is_explicit_before_and_after_queueing(self):
        just_paused=Target(OLD.advert_id,OLD.nm_id,status=11,contract_verified=True)
        explicit=Target(12,101,status=11,contract_verified=True)
        for case in ('active_only','mixed','after_queue'):
            with self.subTest(case=case), unified((OLD,explicit,NEW)) as (app,daily,src,auth,cards,web,parent,check):
                auth.replace_permissions(account=app.account,generation=GENERATION,actor='admin',expected_revision=2,
                    grants=[dict(target=t.key,rules_version=app.rules_version,expires_at=time.time()+3600)
                            for t in (OLD,explicit)])
                auth.configure_daily(app,GENERATION,actor='admin',expected_revision=3,
                                     expires_at=time.time()+3600,include_manual=True)
                web._refresh_batch_catalog()
                command=request(OLD,all_active=True)
                if case!='active_only':
                    command=request(OLD,explicit,all_active=True)
                    command.update(selected_categories=['active','paused'],paused_keys=[explicit.key])
                if case!='after_queue':
                    src.targets=[just_paused,explicit,NEW]
                receipt=web.start_manual_batch(command,OWNER)
                src.targets=[just_paused,explicit,NEW]
                result=parent.tick()
                ids=[r['advert_id'] for r in result['items']]
                self.assertIn(NEW.advert_id,ids)
                self.assertEqual(explicit.advert_id in ids,case!='active_only')
                self.assertEqual(OLD.advert_id in ids,case=='after_queue')
                if case=='after_queue':
                    self.assertEqual(ids[0],OLD.advert_id)
                    self.assertEqual(parent.tick()['items'][0]['error_code'],'selected_status_changed')
                self.assertEqual(web.start_manual_batch(command,OWNER),receipt)

    def test_unrelated_missing_campaign_cannot_block_existing_manual_subset(self):
        with unified() as (app,daily,src,auth,cards,web,parent,check):
            src.errors=['adverts_missing:21']
            with self.assertRaisesRegex(CleanerError,'неполные данные'):
                web.start_manual_batch(request(NEW),OWNER)
            with self.assertRaisesRegex(CleanerError,'неполные данные'):
                web.start_manual_batch(request(OLD,all_active=True),OWNER)
            with patch.object(src,'_adverts',wraps=src._adverts) as requested:
                self.assertEqual(web.start_manual_batch(request(OLD),OWNER)['selected_count'],1)
                self.assertEqual(requested.call_args.args[0],[OLD.advert_id])
            self.assertEqual(src.calls,2)
            self.assertEqual(src.stats_calls,0)

    def test_revocation_and_catalog_error_after_click_do_not_start_partial_group(self):
        for case in ('actor','policy','catalog','master'):
            with self.subTest(case=case), unified() as (app,daily,src,auth,cards,web,parent,check):
                receipt=web.start_manual_batch(request(OLD,all_active=True),OWNER)
                if case=='policy':
                    auth.configure_daily(app,GENERATION,actor='admin',expected_revision=2,expires_at=None)
                elif case=='actor':
                    check.side_effect=CleanerError('dispatch_actor_revoked','Отозван доступ',409)
                elif case=='master':
                    (app.store.registry.runtime_dir/'.auto-updates-policy.json').write_text('{"master_desired":false}')
                else:
                    src.errors=['adverts_missing:21']
                result=parent.tick()
                self.assertEqual(result['state'],'failed')
                self.assertEqual(parent.pending_batches(),[])
                self.assertEqual(src.stats_calls,0)
                self.assertEqual(set(auth._read(auth.path)['grants']),{OLD.key})
                self.assertEqual(web.start_manual_batch(request(OLD,all_active=True),OWNER),receipt)
                with app.store.read() as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM cleaner_runs').fetchone()[0],0)

    def test_restart_after_registration_reuses_grant_before_any_child(self):
        with unified() as (app,daily,src,auth,cards,web,parent,check):
            receipt=web.start_manual_batch(request(NEW),OWNER)
            with patch.object(app,'record_manual_batch',side_effect=OSError('interrupted after registration')):
                with self.assertRaises(OSError): parent.tick()
            saved=auth._read(auth.path)
            self.assertEqual(app.manual_batch_snapshot(receipt['batch_id'],OWNER)['stage'],'preparing')
            restarted=BatchCleanerCoordinator(app,generation=GENERATION,source_factory=lambda:src,
                                               preparation=daily.prepare_manual)
            self.assertEqual(restarted.tick()['onboarding']['targets'],[NEW.key])
            self.assertEqual(saved,auth._read(auth.path))
            self.assertEqual(src.stats_calls,1)

    def test_no_activity_and_missing_stats_are_distinct_and_rechecked(self):
        with unified((NEW,ALT)) as (app,daily,src,auth,cards,web,parent,check):
            web.start_manual_batch(request(NEW,all_active=True),OWNER)
            with patch.object(src,'daily_activity',return_value={NEW.key:'waiting'}):
                result=parent.tick()
            self.assertEqual(result['onboarding']['issues'],{NEW.key:'waiting_activity',ALT.key:'statistics_unavailable'})
            self.assertEqual((result['skipped_count'],result['onboarding']['waiting'],result['onboarding']['review']),(2,1,1))
            for _ in range(3): result=parent.tick()
            self.assertEqual(result['state'],'partial')
            self.assertEqual(set(auth._read(auth.path)['grants']),{OLD.key})
            web.start_manual_batch(request(NEW,all_active=True,key='manual-again-001'),OWNER)
            self.assertEqual(parent.tick()['onboarding']['connected'],2)

    def test_zones_rechecked_and_paused_cpc_and_duplicate_sku_not_enrolled(self):
        dup=Target(41,202,contract_verified=True)
        paused=Target(42,203,contract_verified=True,status=11)
        click=Target(43,203,payment_type='cpc',contract_verified=True)
        with unified((OLD,NEW,ALT,dup,paused,click)) as (app,daily,src,auth,cards,web,parent,check):
            receipt=web.start_manual_batch(request(OLD,all_active=True),OWNER)
            self.assertEqual(receipt['selected_count'],4)
            src.search.remove(ALT.key)
            result=parent.tick()
            self.assertEqual(result['onboarding']['issues'],{NEW.key:'duplicate_sku',dup.key:'duplicate_sku',
                                                             ALT.key:'not_single_search'})
            self.assertEqual(src.stats_calls,0)
            self.assertEqual(set(auth._read(auth.path)['grants']),{OLD.key})

    def test_explicit_subset_does_not_expand(self):
        with unified((OLD, NEW, ALT)) as (app, daily, src, auth, cards, web, parent, check):
            result = web.start_manual_batch(request(NEW), OWNER)
            parent.tick()
            self.assertEqual(result['selected_count'], 1)
            self.assertEqual(set(auth._read(auth.path)['grants']), {OLD.key, NEW.key})
            with app.store.read() as conn:
                self.assertIsNone(app._profile(conn, ALT.nm_id))


if __name__ == '__main__':
    unittest.main()
