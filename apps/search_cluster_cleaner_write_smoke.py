#!/usr/bin/env python3
"""D connected/fault acceptance: only disposable DBs and loopback fake WB."""
from __future__ import annotations
import argparse
import copy
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import time
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from apps.search_cluster_cleaner_write_fixture import fixture,OWNER,PROFILE,Q1,Q2,FakeWB
from packages.application.search_cluster_cleaner_worker import CleanerWorker,product_tick
from packages.application.search_cluster_cleaner_writer import CleanerReadback
from packages.application.search_cluster_cleaner_admission import AdmissionGuard,process_identity
from packages.application.change_registry import ChangeRegistryRepository,target_identity,canonical_digest
from packages.application.business_data_write_barrier import acquire_barrier
from packages.adapters.search_cluster_cleaner_wb import CleanerWbSource,AccountLimiter,WbReadError
from packages.adapters.official_api_runtime import OfficialApiRuntimeConfig
from packages.contracts.search_cluster_cleaner import CleanerError,canonical,query_hash


class Crash(BaseException):pass


def seed_legacy_review(f,query):
    with f.store.transaction() as c:
        rows=c.execute("SELECT * FROM cleaner_observations WHERE account=? AND query_hash=?",
                       (f.app.key,query_hash(query))).fetchall()
        assert rows
        for row in rows:f.app._review(c,dict(row),'Старый вопрос владельцу')
        f.app._sync_reviews(c)


class WriteTests(unittest.TestCase):
    def test_semantic_rescan_returns_exact_minus_and_waits_for_statistics_on_add(self):
        with fixture() as f:
            match='iPhone 16 Pro Max  Screen Protector'
            keep=['iphone 16 pro screen protector','apple watch screen protector',
                  'iphone 16 pro max screen protector removal tool','iphone 16 pro max back screen protector']
            broad='стекло обычное'
            waiting='чистое стекло'
            allowed='стекло обычное на iphone 16 pro max'
            archived='защитное стекло на iphone 16 pro max с авто установкой'
            target=f.fake.targets[11]
            target.update(minus=[match,*keep],active=[broad,waiting,allowed],
                          stats=[broad,allowed],archived=[archived])
            f.start()
            with f.worker() as (worker,_,__):first=worker.tick()
            self.assertEqual(first['summary']['returned'],1)
            self.assertEqual(first['summary']['confirmed_automatic'],1)
            self.assertEqual(target['minus'],sorted([*keep,broad]))
            target['active'].append(match)
            f.clock.advance(30);f.start()
            with f.worker() as (worker,_,__):worker.tick()
            self.assertEqual(len(f.fake.writes),1)
            target['stats'].append(waiting)
            f.clock.advance(30);f.start()
            with f.worker() as (worker,_,__):worker.tick()
            self.assertEqual(len(f.fake.writes),2)
            self.assertEqual(target['minus'],sorted([*keep,broad,waiting]))
            self.assertEqual(f.count('change_registry_facts'),3)

    def test_mixed_add_return_one_full_set_and_second_scan_no_change(self):
        with fixture() as f:
            ambiguous='стекло iphone 16 pro max непонятное'
            f.fake.targets[11]['minus'].append(ambiguous)
            before=list(f.fake.targets[11]['minus']);rid=f.start()
            with f.worker() as (worker,_,__):result=worker.tick()
            self.assertEqual(len(f.fake.writes),1)
            self.assertEqual(f.fake.writes[0]['norm_queries'],sorted((set(before)-{ambiguous})|{Q1,Q2}))
            self.assertEqual(result['summary']['returned'],1)
            self.assertEqual(result['summary']['confirmed_automatic'],2)
            self.assertEqual(result['summary']['controversial'],1)
            self.assertEqual(f.count('change_registry_facts'),3)
            with f.store.read() as c:
                changes=[tuple(row) for row in c.execute("SELECT before_value_integer,after_value_integer FROM change_registry_facts WHERE target_kind='search_cluster' ORDER BY before_value_integer,after_value_integer")]
                self.assertEqual(changes,[(0,1),(0,1),(1,0)])
                self.assertEqual(c.execute("SELECT count(*) FROM cleaner_target_holds").fetchone()[0],0)
            f.clock.advance(30);f.start()
            with f.worker() as (worker,_,__):second=worker.tick()
            self.assertEqual(len(f.fake.writes),1)
            self.assertEqual(second['summary']['would_return'],0)
            self.assertEqual(second['summary']['would_exclude'],0)

    def test_return_only_empty_full_set_lost_response_is_readback_only(self):
        with fixture() as f:
            f.fake.targets[11]['minus']=['стекло iphone 16 pro max']
            f.fake.targets[11]['stats']=[]
            f.fake.mode='timeout'
            f.start()
            with f.worker() as (worker,_,__):result=worker.tick()
            self.assertEqual(result['summary']['returned'],1)
            self.assertEqual(f.fake.writes,[dict(advert_id=11,nm_id=101,norm_queries=[])])
            self.assertEqual(f.fake.targets[11]['minus'],[])
            self.assertEqual(f.rows('cleaner_write_operations')[0]['dispatch_count'],1)
            with f.store.read() as c:
                self.assertEqual([tuple(row) for row in c.execute(
                    "SELECT before_value_integer,after_value_integer FROM change_registry_facts WHERE target_kind='search_cluster'"
                )],[(1,0)])
            f.clock.advance(400);f.start()
            with f.worker() as (worker,_,__):again=worker.tick()
            self.assertEqual(again['summary']['would_return'],0)
            self.assertEqual(len(f.fake.writes),1)

    def test_connected_stats_only_exact_full_set(self):
        with fixture() as f:
            original=list(f.fake.targets[11]['minus']);rid=f.start()
            with f.worker() as (worker,_,__):result=worker.tick()
            self.assertEqual(len(f.fake.writes),1);self.assertEqual(f.fake.writes[0]['norm_queries'],sorted(original+[Q1,Q2]))
            self.assertEqual(result['summary']['confirmed_automatic'],2);self.assertFalse(result['summary']['dry_run'])
            self.assertEqual(f.count('change_registry_items'),2);self.assertEqual(f.count('change_registry_facts'),2)
            self.assertEqual(f.count('cleaner_write_items'),2);self.assertEqual(f.app.summary(OWNER)['confirmed']['automatic'],2)
            self.assertTrue(all(r['query_hash'] for r in f.rows('change_registry_items')))
            self.assertEqual(f.fake.targets[11]['active'],[])
            f.clock.advance(20);f.start()
            with f.worker() as (worker,_,__):worker.tick()
            self.assertEqual(len(f.fake.writes),1);self.assertEqual(f.count('change_registry_facts'),2)

    def test_limits_1000_1001_zero(self):
        for old_count,expected_calls in [(998,1),(999,0),(1000,0)]:
            with self.subTest(old_count=old_count),fixture() as f:
                f.fake.targets[11]['minus']=['Старое '+str(i) for i in range(old_count)]
                if old_count==1000:f.fake.targets[11]['stats']=[]
                f.start()
                with f.worker() as (worker,_,__):worker.tick()
                self.assertEqual(len(f.fake.writes),expected_calls)
                if expected_calls:self.assertEqual(len(f.fake.writes[0]['norm_queries']),1000)
                else:self.assertEqual(f.count('change_registry_items'),0)

    def test_fake200_partial_missingold_extra_timeout(self):
        for mode,confirmed,hold,opstate in [('noop',0,0,'unresolved'),('partial',1,0,'unresolved'),('missing_old',2,1,'unresolved'),('extra',2,1,'unresolved'),('timeout',2,0,'confirmed')]:
            with self.subTest(mode=mode),fixture() as f:
                f.fake.mode=mode;f.start()
                with f.worker() as (worker,_,__):result=worker.tick()
                self.assertEqual(result['summary']['confirmed_automatic'],confirmed)
                self.assertEqual(f.count('change_registry_facts'),confirmed);self.assertEqual(f.count('cleaner_target_holds'),hold)
                self.assertEqual(f.rows('cleaner_write_operations')[0]['state'],opstate)
                f.clock.advance(400);f.start()
                with f.worker() as (worker,_,__):worker.tick()
                self.assertEqual(len(f.fake.writes),1)

    def test_only_the_matching_confirmed_drift_hold_is_released(self):
        for replaced in (False,True):
            with self.subTest(replaced=replaced),fixture() as f:
                f.fake.mode='extra';f.start()
                with f.worker() as (worker,_,__):worker.tick()
                op=f.rows('cleaner_write_operations')[0]
                self.assertEqual(f.count('cleaner_target_holds'),1)
                f.clock.advance(400)
                if replaced:
                    with f.store.transaction() as c:
                        c.execute("UPDATE cleaner_target_holds SET created_at=?",(f.clock(),))
                f.fake.targets[11]['minus']=json.loads(op['expected_json'])
                result=CleanerReadback(f.app,f.source,generation='g1').tick(operation_id=op['operation_id'])
                self.assertEqual(result['state'],'confirmed')
                self.assertEqual(f.count('cleaner_target_holds'),int(replaced))
                self.assertEqual(len(f.fake.writes),1)

    def test_legacy_drift_needs_fresh_full_set_and_exact_provenance(self):
        from packages.contracts.search_cluster_cleaner import Target
        with fixture() as f:
            f.fake.mode='extra';f.start()
            original=f.app._event
            def old_event(c,kind,facts,**kwargs):
                if kind!='readback_drift_hold_created':return original(c,kind,facts,**kwargs)
            with patch.object(f.app,'_event',side_effect=old_event),f.worker() as (worker,_,__):worker.tick()
            op=f.rows('cleaner_write_operations')[0];created=f.rows('cleaner_target_holds')[0]['created_at']
            rb=CleanerReadback(f.app,f.source,generation='g1')
            args=(Target(11,101),op['operation_id'],created)
            self.assertFalse(rb.reconcile_legacy_drift(*args,apply=True))
            f.clock.advance(400);f.fake.targets[11]['minus']=json.loads(op['expected_json'])
            self.assertEqual(rb.tick(operation_id=op['operation_id'])['state'],'confirmed')
            self.assertTrue(rb.reconcile_legacy_drift(*args));self.assertEqual(f.count('cleaner_target_holds'),1)
            f.fake.targets[11]['minus'].append('another phrase')
            self.assertFalse(rb.reconcile_legacy_drift(*args,apply=True))
            f.fake.targets[11]['minus'].pop()
            from packages.application.search_cluster_cleaner_receipt_repair import execute as repair
            from packages.contracts.search_cluster_cleaner import digest
            request=dict(mode='reconcile_drift_hold',targets=[dict(advert_id=11,nm_id=101)],
                         write_operation_id=op['operation_id'],hold_created_at=created)
            envelope=dict(operation_id='cleaner-repair-'+digest([f.app.key,'g1',request]),action='preview')
            with patch.object(CleanerWbSource,'from_env',return_value=f.source):
                preview=repair(f.app,'g1',request,envelope,target=args[0])
                self.assertEqual(repair(f.app,'g1',request,dict(envelope,action='readback'),target=args[0])['state'],'not_submitted')
                submit=dict(envelope,action='apply',expected_prestate=preview['prestate_sha256'],expected_candidate=preview['candidate_sha256'])
                self.assertEqual(repair(f.app,'g1',request,submit,target=args[0])['disposition'],'submitted')
                self.assertEqual(repair(f.app,'g1',request,dict(envelope,action='readback'),target=args[0])['state'],'applied')
            self.assertFalse(rb.reconcile_legacy_drift(*args,apply=True))
            self.assertEqual(len(f.fake.writes),1)

    def test_http_errors_no_write_retry_redirect(self):
        for mode in ['429','500','401','403','302']:
            with self.subTest(mode=mode),fixture() as f:
                f.fake.mode=mode;f.start()
                with f.worker() as (worker,_,__):worker.tick()
                f.clock.advance(400);f.start()
                with f.worker() as (worker,_,__):worker.tick()
                self.assertEqual(len(f.fake.writes),1);self.assertEqual(f.count('change_registry_facts'),0)
                self.assertEqual(f.rows('cleaner_write_operations')[0]['dispatch_count'],1)

    def test_validation_400_keeps_receipt_readback_and_holds_only_target(self):
        with fixture() as f:
            f.fake.targets[12]=copy.deepcopy(f.fake.targets[11]);f.fake.targets[12]['minus']=[]
            f.fake.write_modes[11]='400_validation';f.start()
            with f.worker() as (worker,_,__):result=worker.tick()
            operations={r['target']:r for r in f.rows('cleaner_write_operations')}
            rejected=operations['11:101'];confirmed=operations['12:101']
            receipt=json.loads(rejected['evidence'])
            self.assertEqual(rejected['state'],'rejected');self.assertEqual(confirmed['state'],'confirmed')
            self.assertEqual(rejected['dispatch_count'],1);self.assertEqual(receipt['receipt']['request_id'],'synthetic-json-receipt')
            self.assertEqual(receipt['receipt']['error'],'validation_rejected');self.assertEqual(receipt['readback']['status'],'read')
            self.assertEqual(f.rows('cleaner_readback_jobs')[0]['state'],'done');self.assertEqual(f.app.summary(OWNER)['rejected_item_count'],2)
            self.assertEqual(result['state'],'partial');self.assertEqual(f.count('change_registry_facts'),2)
            with f.store.registry.session('operational',mode='ro',operation='validation_reject_check') as c:
                terminal=[r[0] for r in c.execute("""SELECT e.state FROM change_registry_attempt_events e
                    JOIN change_registry_items i ON i.change_item_id=e.change_item_id
                    WHERE e.sequence_no=3 AND i.operation_id=? ORDER BY e.change_item_id""",(rejected['operation_id'],))]
            self.assertEqual(terminal,['rejected','rejected'])
            self.assertEqual(len(f.fake.writes),2);f.clock.advance(400);f.start()
            with f.worker() as (worker,_,__):worker.tick()
            self.assertEqual(len(f.fake.writes),2)

    def test_archived_400_and_legacy_receipt_settle_without_resubmission(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy),fixture() as f:
                f.fake.write_modes[11]='400_archived'
                before=list(f.fake.targets[11]['minus'])
                def hook(stage,operation):
                    if legacy and stage=='after_receipt':
                        with f.store.transaction() as c:
                            row=c.execute('SELECT evidence FROM cleaner_write_operations WHERE operation_id=?',(operation,)).fetchone()
                            evidence=json.loads(row['evidence']);evidence['receipt']['error']='http_error'
                            c.execute("UPDATE cleaner_write_operations SET state='http_error',evidence=? WHERE operation_id=?",(json.dumps(evidence),operation))
                f.start()
                with f.worker(hook=hook) as (worker,_,readback):worker.tick()
                operation=f.rows('cleaner_write_operations')[0]
                self.assertEqual(operation['state'],'rejected')
                self.assertEqual(f.fake.targets[11]['minus'],before)
                self.assertEqual(operation['dispatch_count'],1)
                self.assertEqual(f.count('change_registry_facts'),0)
                self.assertEqual(f.rows('cleaner_readback_jobs')[0]['state'],'done')
                self.assertEqual(f.count('cleaner_target_holds'),1)
                self.assertEqual(json.loads(operation['evidence'])['receipt']['error'],'http_error' if legacy else 'validation_rejected')
                f.clock.advance(400);f.start()
                with f.worker() as (worker,_,__):worker.tick()
                self.assertEqual(len(f.fake.writes),1)

    def test_archived_rejection_requires_complete_exact_structured_receipt(self):
        from packages.adapters.search_cluster_cleaner_wb import archived_minus_rejection
        body=dict(detail="cannot exclude archived presets: 'old phrase'",status=400,title='failed to set norm query minus',origin='camp-api-public-cache')
        self.assertTrue(archived_minus_rejection(400,json.dumps(body)))
        for status,value,extra in [(500,body,{}),(400,body,{'truncated':True}),(400,body,{'capture_error':'failed'}),(400,dict(body,detail='unknown failure'),{}),(400,dict(body,origin='other'),{}),(400,dict(body,title='other'),{}),(400,dict(body,status=500),{})]:
            self.assertFalse(archived_minus_rejection(status,json.dumps(value),**extra))
        self.assertFalse(archived_minus_rejection(400,'cannot exclude archived presets: old'))
        self.assertFalse(archived_minus_rejection(400,json.dumps(body)[:-2]))

    def test_validation_400_readback_remains_source_of_truth_for_expected_and_partial(self):
        for mode,expected_state,facts,hold in [('normal','confirmed',2,0),('partial','validation_rejected',1,1)]:
            with self.subTest(mode=mode),fixture() as f:
                original=f.fake.response;f.fake.mode=mode
                def response(method,path,body):
                    status,value=original(method,path,body)
                    if path.endswith('/set-minus'):
                        return 400,{'error':"norm_query 'legacy invalid phrase' is not valid for nm 101"}
                    return status,value
                f.fake.response=response;f.start()
                with f.worker() as (worker,_,__):worker.tick()
                self.assertEqual(f.rows('cleaner_write_operations')[0]['state'],expected_state)
                self.assertEqual(f.count('change_registry_facts'),facts)
                self.assertEqual(f.count('cleaner_target_holds'),hold)

    def test_validation_400_partial_then_before_preserves_fact_and_requires_review(self):
        with fixture() as f:
            before=list(f.fake.targets[11]['minus']);original=f.fake.response;f.fake.mode='partial'
            def response(method,path,body):
                status,value=original(method,path,body)
                if path.endswith('/set-minus'):
                    return 400,{'error':"norm_query 'legacy invalid phrase' is not valid for nm 101"}
                return status,value
            f.fake.response=response;f.start()
            with f.worker() as (worker,_,readback):
                worker.tick()
                self.assertEqual(f.count('change_registry_facts'),1)
                self.assertEqual(f.rows('cleaner_write_operations')[0]['state'],'validation_rejected')
                f.fake.targets[11]['minus']=before
                f.clock.advance(30)
                result=readback.tick()
            operation=f.rows('cleaner_write_operations')[0]
            self.assertEqual(result['state'],'requires_review')
            self.assertEqual(operation['state'],'requires_review')
            self.assertEqual(f.rows('cleaner_readback_jobs')[0]['state'],'done')
            self.assertEqual(f.count('change_registry_facts'),1)
            self.assertEqual(len(f.fake.writes),1)
            self.assertTrue(f.count('cleaner_target_holds'))
            with f.store.registry.session('operational',mode='ro',operation='validation_partial_before_check') as c:
                terminal=[r[0] for r in c.execute("""SELECT e.state FROM change_registry_attempt_events e
                    JOIN change_registry_items i ON i.change_item_id=e.change_item_id
                    WHERE e.sequence_no=3 AND i.operation_id=? ORDER BY e.change_item_id""",(operation['operation_id'],))]
            self.assertEqual(terminal,['confirmed'])

    def test_typed_outcomes_and_bounded_redacted_error_receipt(self):
        expected={'429':'rate_limited','500':'transport_ambiguous','401':'unauthorized','403':'forbidden','302':'http_error'}
        for mode,state in expected.items():
            with self.subTest(mode=mode),fixture() as f:
                f.fake.mode=mode;f.start()
                with f.worker() as (worker,_,__):worker.tick()
                operation=f.rows('cleaner_write_operations')[0]
                self.assertEqual(operation['state'],state);self.assertEqual(operation['dispatch_count'],1)
                self.assertEqual(len(f.fake.writes),1)
        with fixture() as f:
            f.fake.mode='malformed_large';f.start()
            with f.worker() as (worker,_,__):worker.tick()
            receipt=json.loads(f.rows('cleaner_write_operations')[0]['evidence'])['receipt']
            self.assertEqual(receipt['status'],400);self.assertTrue(receipt['body_truncated'])
            self.assertTrue(receipt['body_prefix_sha256']);self.assertNotIn('synthetic-secret-token',receipt['body_excerpt'])
            self.assertLessEqual(len(receipt['body_excerpt']),2048)

    def test_list_only_exclusion_is_not_reported_as_cleared(self):
        with fixture() as f:
            f.fake.targets[11]['active']=[Q1];f.fake.targets[11]['stats']=[];f.start()
            with f.worker() as (worker,_,__):result=worker.tick()
            self.assertEqual(len(f.fake.writes),0);self.assertEqual(result['summary']['confirmed_automatic'],0)
            self.assertEqual(result['summary']['excluded_not_executed'],1)
            candidates=f.app.pending_candidates(result['run_id'])
            self.assertEqual(candidates[0]['execution_eligibility'],'list_only')
            summary=f.app.summary(OWNER)
            self.assertEqual(summary['execution_blocked_count'],1);self.assertEqual(summary['rejected_item_count'],0)

    def test_list_only_defers_only_unproven_action_and_preserves_full_set(self):
        with fixture() as f:
            before=list(f.fake.targets[11]['minus'])
            f.fake.targets[11]['active']=[Q1];f.fake.targets[11]['stats']=[Q2];f.start()
            with f.worker() as (worker,_,__):result=worker.tick()
            self.assertEqual(len(f.fake.writes),1)
            self.assertEqual(f.fake.writes[0]['norm_queries'],sorted(before+[Q2]))
            self.assertEqual(result['summary']['confirmed_automatic'],1)
            self.assertEqual(result['summary']['excluded_not_executed'],1)
            self.assertEqual(result['state'],'complete')
            self.assertEqual(f.count('change_registry_facts'),1)
            self.assertEqual(f.app.summary(OWNER)['execution_blocked_count'],1)

    def test_statistics_window_is_seven_calendar_days(self):
        with fixture() as f:
            target=f.source.catalog()[0][0];f.source.snapshot(target)
            stats=next(body for _,path,body in f.fake.calls if path.endswith('/normquery/stats'))
            self.assertEqual(stats['from'],'2026-09-05');self.assertEqual(stats['to'],'2026-09-11')

    def test_validation_readback_stops_after_three_unavailable_attempts(self):
        with fixture() as f:
            def hook(stage,operation):
                if stage=='after_receipt':f.fake.codes['/adv/v0/normquery/get-minus']=500
            f.fake.mode='400_validation'
            f.start()
            with f.worker(hook=hook) as (worker,_,readback):worker.tick()
            result=None
            for _ in range(3):
                f.clock.advance(30);result=readback.tick()
                if result and result.get('state')=='requires_review':break
            operation=f.rows('cleaner_write_operations')[0]
            self.assertEqual(result['state'],'requires_review');self.assertEqual(operation['state'],'requires_review')
            self.assertEqual(f.rows('cleaner_readback_jobs')[0]['state'],'done');self.assertEqual(len(f.fake.writes),1)
            self.assertEqual(f.app.summary(OWNER)['requires_review_count'],1)

    def test_stale_guard_zero_dispatch(self):
        for mutation in ['disable','settings','profile','rules','override','lease','generation','preflight_age','candidate','maintenance']:
            with self.subTest(mutation=mutation),fixture() as f:
                def hook(stage,op):
                    if stage!='before_admission':return
                    if mutation in {'disable','settings'}:
                        revision=f.app.summary(OWNER)['settings']['revision']
                        f.app.update_settings(dict(request_id='race-settings-001',expected_revision=revision,enabled=mutation!='disable',schedule_time='08:00'),OWNER)
                    elif mutation=='preflight_age':f.clock.advance(35)
                    elif mutation=='profile':
                        f.app.create_profile(101,dict(request_id='race-profile-001',expected_revision=1,profile={k:v for k,v in PROFILE.items() if k not in {'nm_id','version'}}),OWNER)
                        f.app.activate_profile(101,dict(request_id='race-activate-001',expected_revision=2,version=2),OWNER)
                    elif mutation=='maintenance':
                        acquire_barrier(f.store.registry.runtime_dir,window_kind='snapshot',actor='fixture',plan_fingerprint='sha256:'+'a'*64,reason='synthetic writer guard',window_id='fixture-window',approval_reference='fixture-approval')
                    else:
                        with f.store.transaction() as c:
                            if mutation=='rules':c.execute("UPDATE cleaner_settings SET rules_version='stale' WHERE account=?",(f.app.key,))
                            if mutation=='lease':c.execute("UPDATE cleaner_runs SET worker_token='new-owner' WHERE state='running'")
                            if mutation=='generation':c.execute("UPDATE cleaner_settings SET generation='g2' WHERE account=?",(f.app.key,))
                            if mutation=='candidate':c.execute("UPDATE cleaner_write_operations SET expected_json='[]' WHERE operation_id=?",(op,))
                            if mutation=='override':
                                fp=f.app._profile(c,101).semantic_fingerprint
                                c.execute('INSERT INTO cleaner_manual_overrides VALUES(?,?,?,?,?,?,?,?,?)',(f.app.key,101,query_hash(Q1),Q1,1,'allow',fp,'owner',f.clock()))
                                c.execute('INSERT INTO cleaner_override_heads VALUES(?,?,?,?,0)',(f.app.key,101,query_hash(Q1),1))
                f.start()
                with f.worker(hook=hook) as (worker,_,__):worker.tick()
                self.assertEqual(len(f.fake.writes),0);self.assertEqual(f.count('change_registry_operations'),0)

    def test_fresh_target_statistics_and_minus_drift(self):
        for mutation in ['membership','stats_missing','archived','minus','unsupported','renamed_target']:
            with self.subTest(mutation=mutation),fixture() as f:
                def hook(stage,op):
                    if stage!='after_prepare':return
                    v=f.fake.targets[11]
                    if mutation=='membership':v['members'].append(102)
                    if mutation=='stats_missing':v['stats'].remove(Q1)
                    if mutation=='archived':v['archived']=[Q1]
                    if mutation=='minus':v['minus'].append('Внешнее новое исключение')
                    if mutation=='unsupported':v['bid']='unified'
                    if mutation=='renamed_target':v['members']=[102]
                f.start()
                with f.worker(hook=hook) as (worker,_,__):worker.tick()
                self.assertEqual(len(f.fake.writes),0);self.assertEqual(f.count('change_registry_operations'),0)

    def test_registry_and_operational_failure_zero_post(self):
        for point in ['registry','before_seal','before_commit']:
            with self.subTest(point=point),fixture() as f:
                def fail(*args,**kwargs):raise sqlite3.OperationalError('synthetic storage failure')
                def hook(stage,op):
                    if stage==point:fail()
                f.start()
                with f.worker(hook=hook) as (worker,writer,__):
                    if point=='registry':writer.registry.prepare_search_cluster_operation_in_transaction=fail
                    with self.assertRaises(sqlite3.OperationalError):worker.tick()
                self.assertEqual(len(f.fake.writes),0);self.assertEqual(f.count('change_registry_operations'),0)
                self.assertEqual(f.count('change_registry_items'),0)

    def test_crash_boundaries_are_readback_only(self):
        for point,count in [('after_prepare',0),('before_commit',0),('after_commit',0),('before_network',0),('after_network',1),('after_receipt',1)]:
            with self.subTest(point=point),fixture() as f:
                def hook(stage,op):
                    if stage==point:raise Crash(point)
                f.start()
                with self.assertRaises(Crash),f.worker(hook=hook) as (worker,_,__):worker.tick()
                self.assertEqual(len(f.fake.writes),count)
                f.clock.advance(400)
                if point=='before_commit':
                    result=product_tick(f.app,f.source,f.guard,generation='g1');self.assertEqual(result['reason'],'restore_journal_gap')
                else:
                    with f.worker() as (worker,_,__):worker.tick()
                    self.assertEqual(len(f.fake.writes),1 if point=='after_prepare' else count)
                if count:self.assertEqual(f.count('change_registry_facts'),2)

    def test_restored_queued_backup_lost_postbackup_journal(self):
        with fixture() as f:
            f.start();backup=sqlite3.connect(str(f.root/'queued-backup.db'))
            with f.store.read() as c:c.backup(backup)
            with f.worker() as (worker,_,__):worker.tick()
            self.assertEqual(len(f.fake.writes),1)
            # Actual loss of the operational interval; all post-backup op rows
            # disappear, not merely a restore_hold flag toggled in the same DB.
            with f.store.registry.session('operational',mode='rw',operation='synthetic-restore') as c:backup.backup(c)
            backup.close();self.assertEqual(f.count('cleaner_write_operations'),0)
            self.assertEqual(f.rows('cleaner_runs')[0]['state'],'queued')
            result=product_tick(f.app,f.source,f.guard,generation='g1')
            self.assertEqual(result['reason'],'restore_journal_gap');self.assertEqual(len(f.fake.writes),1)
            with self.assertRaisesRegex(CleanerError,'Восстановленная'):
                f.guard.activate(account=f.account,generation='g1',evidence='cannot replace missing journal with a flag')

    def test_live_process_and_default_hold(self):
        with fixture() as f:
            with f.guard.session(account=f.account,generation='g1'):
                with self.assertRaises(CleanerError):
                    f.guard.activate(account=f.account,generation='g2',evidence='fixture')
            state=f.guard._load();state['owner']=process_identity();f.guard._save(state)
            with self.assertRaises(CleanerError):
                f.guard.activate(account=f.account,generation='g1',evidence='fixture')
            closed=AdmissionGuard(f.root/'unconfigured-server',f.store)
            with self.assertRaises(CleanerError):
                with closed.session(account=f.account,generation='g1'):pass

    def test_late_readback_disabled_finished_immutable(self):
        with fixture() as f:
            f.fake.mode='partial';rid=f.start()
            with f.worker() as (worker,_,readback):result=worker.tick()
            original=f.app.run_detail(rid,OWNER)['summary'];event=next(r for r in f.rows('cleaner_events') if r['kind']=='run_finished')
            f.app.update_settings(dict(request_id='disable-after-001',expected_revision=2,enabled=False),OWNER)
            f.clock.advance(25)
            readback.tick() # same partial query adds evidence, no second fact
            self.assertEqual(f.count('change_registry_facts'),1);self.assertEqual(f.count('change_registry_search_cluster_readbacks'),2)
            f.fake.targets[11]['minus']=f.fake.writes[0]['norm_queries'];f.clock.advance(25)
            final=readback.tick();self.assertTrue(final['late']);self.assertEqual(f.count('change_registry_facts'),2)
            detail=f.app.run_detail(rid,OWNER);self.assertEqual(detail['summary'],original);self.assertEqual(detail['settlement']['confirmed_automatic'],1)
            self.assertEqual(next(r for r in f.rows('cleaner_events') if r['kind']=='run_finished'),event)
            self.assertEqual(f.app.summary(OWNER)['confirmed']['late_automatic'],1)
            self.assertEqual(f.app.summary(OWNER)['unresolved_count'],0);self.assertEqual(len(f.fake.writes),1)

    def test_late_return_settlement_keeps_immutable_summary(self):
        with fixture() as f:
            f.fake.targets[11]['stats']=[]
            f.fake.targets[11]['minus']=['стекло iphone 16 pro max']
            f.fake.mode='noop'
            rid=f.start()
            with f.worker() as (worker,_,readback):
                first=worker.tick()
                self.assertEqual(first['state'],'partial')
                original=f.app.run_detail(rid,OWNER)['summary']
                self.assertEqual(original['returned'],0)
                self.assertEqual(len(f.fake.writes),1)
                # The first WB response showed the old exclusion. A later
                # read-only observation confirms its removal, without POST.
                f.fake.targets[11]['minus']=[]
                f.clock.advance(25)
                result=readback.tick()
            self.assertTrue(result['late'])
            detail=f.app.run_detail(rid,OWNER)
            self.assertEqual(detail['summary'],original)
            self.assertEqual(detail['settlement']['returned'],1)
            self.assertEqual(detail['settlement']['confirmed_pilot'],0)
            self.assertEqual(detail['settlement']['confirmed_automatic'],0)
            self.assertEqual(f.app.summary(OWNER)['confirmed']['late_returned'],1)
            self.assertEqual(f.count('change_registry_facts'),1)
            self.assertEqual(len(f.fake.writes),1)

    def test_unresolved_a_does_not_hold_b(self):
        with fixture() as f:
            f.fake.mode='noop';f.start()
            with f.worker() as (worker,_,__):worker.tick()
            f.fake.targets[12]=copy.deepcopy(f.fake.targets[11]);f.fake.targets[12]['minus']=[];f.fake.mode='normal';f.clock.advance(400);f.start()
            with f.worker() as (worker,_,__):result=worker.tick()
            self.assertEqual([w['advert_id'] for w in f.fake.writes],[11,12]);self.assertEqual(f.app.summary(OWNER)['unresolved_count'],1)
            self.assertIsNone(f.app.summary(OWNER)['current_work'])

    def test_manual_after_scan_and_continuation(self):
        with fixture() as f:
            f.fake.targets[11]['stats']=['стекло iphone 16 pro max без салфетки'];f.fake.targets[12]=copy.deepcopy(f.fake.targets[11]);f.start()
            # Completed scan with an unresolved semantic question, no writer yet.
            result=CleanerWorker(f.app,f.source,generation='g1',monotonic=f.clock.monotonic).tick()
            seed_legacy_review(f,'стекло iphone 16 pro max без салфетки')
            review=f.app.reviews(OWNER)['items'][0]
            command=dict(request_id='manual-exclude-001',expected_revision=review['revision'],decision='exclude')
            accepted=f.app.decide(review['review_id'],command,OWNER)
            self.assertEqual(accepted,f.app.decide(review['review_id'],command,OWNER))
            with f.worker(max_targets=1) as (worker,_,__):first=worker.tick()
            self.assertEqual(first['summary']['confirmed_manual'],1);self.assertIn('continuation_run_id',first['summary'])
            with f.worker() as (worker,_,__):second=worker.tick()
            self.assertEqual(second['summary']['confirmed_manual'],1);self.assertEqual(len(f.fake.writes),2)
            self.assertEqual(f.app.summary(OWNER)['confirmed']['manual'],2)
            self.assertEqual(f.app.summary(OWNER)['last_scan']['run_id'],result['run_id'])
            self.assertEqual(f.app.summary(OWNER)['last_scan']['summary']['confirmed_automatic'],0)

    def test_manual_disable_requeues_only_undispatched(self):
        with fixture() as f:
            f.fake.targets[11]['stats']=['стекло iphone 16 pro max без салфетки'];f.fake.targets[12]=copy.deepcopy(f.fake.targets[11]);f.start()
            CleanerWorker(f.app,f.source,generation='g1',monotonic=f.clock.monotonic).tick()
            seed_legacy_review(f,'стекло iphone 16 pro max без салфетки')
            review=f.app.reviews(OWNER)['items'][0]
            f.app.decide(review['review_id'],dict(request_id='manual-disable-001',expected_revision=review['revision'],decision='exclude'),OWNER)
            fired=[]
            def hook(stage,op):
                if stage=='after_receipt' and not fired:
                    fired.append(True);f.app.update_settings(dict(request_id='disable-live-001',expected_revision=2,enabled=False),OWNER)
            with f.worker(hook=hook) as (worker,_,__):result=worker.tick()
            self.assertEqual(len(f.fake.writes),1);self.assertIn('continuation_run_id',result['summary'])
            child=next(r for r in f.rows('cleaner_runs') if r['run_id']==result['summary']['continuation_run_id'])
            self.assertEqual(len(json.loads(child['targets'])),1)

    def test_readback_crash_recovers_same_operation(self):
        with fixture() as f:
            f.fake.mode='partial';f.start()
            with f.worker() as (worker,_,__):worker.tick()
            f.fake.targets[11]['minus']=f.fake.writes[0]['norm_queries'];f.clock.advance(25)
            def crash(*args):raise Crash()
            rb=CleanerReadback(f.app,f.source,generation='g1',hook=crash)
            with self.assertRaises(Crash):rb.tick()
            f.clock.advance(100);CleanerReadback(f.app,f.source,generation='g1').tick()
            self.assertEqual(len(f.fake.writes),1);self.assertEqual(f.count('change_registry_facts'),2)

    def test_slow_response_body_deadline(self):
        with fixture() as f:
            target=f.source.catalog()[0][0]
            f.fake.slow=True
            source=CleanerWbSource(account=f.account,runtime=OfficialApiRuntimeConfig('fixture',f.source.runtime.base_url,.15),fixture=True,limiter=AccountLimiter(interval=0))
            started=time.monotonic()
            with self.assertRaises(WbReadError):source.read_minus(target)
            self.assertLess(time.monotonic()-started,.6)

    def test_catalog_validation_missing_null_and_unsupported(self):
        for variant in ['null_bid','cpc','unified','missing_pair','null_minus','malformed_count','duplicate_count']:
            with self.subTest(variant=variant),fixture() as f:
                original=f.fake.response
                def response(method,path,body):
                    status,value=original(method,path,body)
                    if variant=='null_bid':f.fake.targets[11]['bid']=None
                    if variant=='cpc':f.fake.targets[11]['payment']='cpc'
                    if variant=='unified':f.fake.targets[11]['bid']='unified'
                    if variant=='missing_pair' and path.endswith('/list'):value={'items':[]}
                    if variant=='null_minus' and path.endswith('/get-minus'):value['items'][0]['norm_queries']=None
                    if variant=='malformed_count' and path.endswith('/count'):value['all']=0
                    if variant=='duplicate_count' and path.endswith('/count'):
                        value['adverts'][0]['advert_list']*=2;value['adverts'][0]['count']=2;value['all']=2
                    return status,value
                f.fake.response=response;f.start()
                with f.worker() as (worker,_,__):worker.tick()
                self.assertEqual(len(f.fake.writes),0)

    def test_catalog_partial_keeps_valid_target(self):
        with fixture() as f:
            original=f.fake.response
            def response(method,path,body):
                code,value=original(method,path,body)
                if path.endswith('/count'):
                    value['all']=2;value['adverts'][0]['count']=2;value['adverts'][0]['advert_list'].append(dict(advertId=12))
                return code,value
            f.fake.response=response;f.start()
            with f.worker() as (worker,_,__):result=worker.tick()
            self.assertEqual(len(f.fake.writes),1);self.assertEqual(result['state'],'partial')
            self.assertEqual(result['summary']['confirmed_automatic'],2)

    def test_total_target_budget_includes_initial_reads_and_rate_wait(self):
        with fixture() as f:
            def hook(stage,op):
                if stage=='after_prepare':f.clock.advance(112)
                if stage=='before_admission':f.clock.advance(8)
            f.start()
            with f.worker(hook=hook) as (worker,_,__):worker.tick()
            self.assertEqual(len(f.fake.writes),0);self.assertEqual(f.count('change_registry_operations'),0)

    def test_account_readback_auth_stops_new_scan(self):
        with fixture() as f:
            f.fake.mode='noop';f.start()
            with f.worker() as (worker,_,__):worker.tick()
            f.clock.advance(400);f.fake.codes['/adv/v0/normquery/get-minus']=401
            f.fake.targets[12]=copy.deepcopy(f.fake.targets[11]);f.start();before=len(f.fake.calls)
            with f.worker() as (worker,_,__):result=worker.tick()
            self.assertEqual(result['reason'],'unauthorized');self.assertEqual(len(f.fake.writes),1)
            self.assertTrue(all(not path.endswith('/count') for _,path,_ in f.fake.calls[before:]))

    def test_manual_account_error_retains_undispatched_tail(self):
        with fixture() as f:
            f.fake.targets[11]['stats']=['стекло iphone 16 pro max без салфетки'];f.fake.targets[12]=copy.deepcopy(f.fake.targets[11]);f.start()
            CleanerWorker(f.app,f.source,generation='g1',monotonic=f.clock.monotonic).tick()
            seed_legacy_review(f,'стекло iphone 16 pro max без салфетки')
            review=f.app.reviews(OWNER)['items'][0]
            f.app.decide(review['review_id'],dict(request_id='manual-auth-001',expected_revision=review['revision'],decision='exclude'),OWNER)
            f.fake.mode='401'
            with f.worker() as (worker,_,__):result=worker.tick()
            self.assertEqual(len(f.fake.writes),1);self.assertIn('continuation_run_id',result['summary'])
            child=next(r for r in f.rows('cleaner_runs') if r['run_id']==result['summary']['continuation_run_id'])
            self.assertEqual(len(json.loads(child['targets'])),1)
            self.assertEqual(json.loads(child['targets'])[0]['target'],'12:101')

    def test_statistics_limiter_and_retry_after(self):
        with fixture() as f:
            target=f.source.catalog()[0][0];f.source.snapshot(target);first=f.clock.seconds;f.source.snapshot(target)
            self.assertGreaterEqual(f.clock.seconds-first,6.1)
            f.fake.codes['/adv/v0/normquery/get-minus']=429
            with self.assertRaises(WbReadError) as caught:f.source.read_minus(target)
            self.assertEqual(caught.exception.retry_after,7)
            previous=f.clock.seconds;f.fake.codes.clear();f.source.read_minus(target)
            self.assertGreaterEqual(f.clock.seconds-previous,7)


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path);args,rest=parser.parse_known_args()
    suite=unittest.defaultTestLoader.loadTestsFromTestCase(WriteTests)
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    if args.output:
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(json.dumps(dict(tests=result.testsRun,success=result.wasSuccessful(),failures=[str(t) for t,_ in result.failures],errors=[str(t) for t,_ in result.errors]),indent=2))
    sys.exit(not result.wasSuccessful())
