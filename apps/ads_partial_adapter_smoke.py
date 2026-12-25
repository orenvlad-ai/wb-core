"""Offline exact source pins, atomic Ads publication, CAS and same-operation readback."""
import json
import socket
import sqlite3
import sys
from dataclasses import dataclass
from decimal import Decimal
from datetime import datetime,timezone
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from apps.ads_partial_publication import AdsPartialPublicationAdapter,CONTROL_FILES
from apps.ads_partial_publication_smoke import DAY,OBS
from apps.ads_daily_report_contract_smoke import campaign
from packages.contracts.source_attempt_diagnostics import source_digest
from packages.application.web_vitrina_management_history import digest
from packages.application.ads_partial_publication import HISTORICAL_ADS10
from packages.application.vitrina_economics import METRICS,TOTALS
from packages.contracts.registry_upload_bundle_v1 import MetricV2Item,ConfigV2Item
@dataclass
class Parameters:
 buyout_rate:Decimal=Decimal('.8')
 retained_share:Decimal=Decimal('.7')
 included_expense_rate:Decimal=Decimal('.3')
 version_id:str='fixture-dated'

def source():
 def observation(path,payload):return dict(path=path,payload=payload,payload_digest=source_digest(payload),status=200,started_at='2026-09-11T18:10:00Z',finished_at=OBS)
 catalog={'all':2,'adverts':[{'status':9,'count':2,'advert_list':[{'advertId':5},{'advertId':6}]}]}
 return {'date':DAY,'catalog':observation('/adv/v1/promotion/count',catalog),'observations':[observation('/adv/v3/fullstats?ids=6&beginDate='+DAY+'&endDate='+DAY,None),observation('/adv/v3/fullstats?ids=5&beginDate='+DAY+'&endDate='+DAY,[campaign(day=DAY)])]}

class Tests(unittest.TestCase):
 def setUp(self):
  self.temp=TemporaryDirectory();self.addCleanup(self.temp.cleanup);root=Path(self.temp.name);self.runtime=root/'state';db=self.runtime/'generations/g/db.sqlite';db.parent.mkdir(parents=True);(root/'app').mkdir();(root/'app/.wb-core-runtime-sha').write_text('a'*40)
  (self.runtime/'storage_generation_manifest.json').write_text(json.dumps({'canonical_source':'split','manifest_sha256':'m','operational':{'relative_path':'generations/g/db.sqlite'}}))
  controls={name:{'active':False,'revision':72} for name in CONTROL_FILES}
  for name,value in controls.items():(self.runtime/name).write_text(json.dumps(value))
  self.db=db;self.adapter=AdsPartialPublicationAdapter(now_factory=lambda:datetime(2026,9,11,19,30,tzinfo=timezone.utc));src=source()
  self.request={'runtime_dir':str(self.runtime),'storage_manifest_sha256':'m','runtime_sha':'a'*40,'hostname':socket.gethostname(),'control_digests':{n:digest(v) for n,v in controls.items()},'source':src,'source_sha256':digest(src),'prepared_at':'2026-09-11T19:20:00Z','bundle_version':'fixture','ready_as_of_date':'2026-09-10'}
  keys=['orderSum','orderCount','our_wb_unit_cost_rub','ads_sum',*METRICS];metrics=[MetricV2Item(k,True,'SKU',k,'metric',k,True,'number',i,'fixture') for i,k in enumerate(keys)];metrics.append(MetricV2Item('total_ads_sum',True,'TOTAL','total','metric','ads_sum',True,'number',99,'ads'))
  metrics.extend(MetricV2Item(k,True,'TOTAL',k,'metric',k,True,'number',100+i,'proxy') for i,k in enumerate(TOTALS))
  self.adapter_metrics=metrics
  rows=[['total','TOTAL|'+k,123,''] for k in ['total_ads_sum',*TOTALS]]
  for n in (101,102):
   data={'orderSum':100,'orderCount':2,'our_wb_unit_cost_rub':10,'ads_sum':''}
   rows.extend([[str(n),f'SKU:{n}|'+k,123,data.get(k,'')] for k in keys])
  plan={'sheets':[{'sheet_name':'DATA_VITRINA','header':['label','key','2026-09-10',DAY],'rows':rows},{'sheet_name':'STATUS','header':['source_key','kind','snapshot_date','note'],'rows':[['ads_compact[yesterday_closed]','error','','old10'],['ads_compact[today_current]','error','','old11'],['fin_report_daily[today_current]','error','','finance']]}],'metadata':{},'date_columns':['2026-09-10',DAY],'temporal_slots':[{'slot_key':'yesterday_closed','column_date':'2026-09-10'},{'slot_key':'today_current','column_date':DAY}]}
  with closing(sqlite3.connect(db)) as c, c:
   c.executescript('CREATE TABLE registry_upload_current_state(slot,bundle_version,activated_at);CREATE TABLE sheet_vitrina_v1_ready_snapshots(bundle_version,as_of_date,plan_json,refreshed_at,activated_at,snapshot_id,plan_version,PRIMARY KEY(bundle_version,as_of_date));CREATE TABLE temporal_source_slot_snapshots(source_key,snapshot_date,snapshot_role,captured_at,payload_json,PRIMARY KEY(source_key,snapshot_date,snapshot_role));CREATE TABLE temporal_source_closure_state(source_key,target_date,slot_kind,state,attempt_count,next_retry_at,last_reason,last_attempt_at,last_success_at,accepted_at,PRIMARY KEY(source_key,target_date,slot_kind));')
   c.execute('INSERT INTO registry_upload_current_state VALUES(1,?,?)',('fixture',OBS));c.execute('INSERT INTO sheet_vitrina_v1_ready_snapshots VALUES(?,?,?,?,?,?,?)',('fixture','2026-09-10',json.dumps(plan),OBS,OBS,'snapshot','v1'))
  for name,value in [('_load_metric_items',metrics),('_load_formula_items',[]),('_load_config_items',[ConfigV2Item(n,True,str(n),'g',n) for n in (101,102)]),('dated_parameters',(Parameters(),Parameters()))]:
   self.addCleanup(patch.stopall);patch('apps.ads_partial_publication.'+name,return_value=value).start()
 def snapshot(self):
  with closing(sqlite3.connect(self.db)) as c, c:return [c.execute('SELECT * FROM '+t).fetchall() for t in ('sheet_vitrina_v1_ready_snapshots','temporal_source_slot_snapshots','temporal_source_closure_state')]
 def test_atomic_apply_and_no_resubmit(self):
  before=self.snapshot();p=self.adapter.preview(self.request,'fixture-applied');self.assertEqual(before,self.snapshot())
  self.adapter.apply(self.request,'fixture-applied',p);r=self.adapter.readback(self.request,'fixture-applied');self.assertEqual(r['state'],'applied')
  after=self.snapshot();payload=json.loads(after[1][0][4]);self.assertEqual(payload['kind'],'incomplete');self.assertEqual(payload['diagnostics']['source_observed_at'],OBS)
  self.assertEqual(after[2][0][3],'closure_retrying');self.assertIsNone(after[2][0][8])
  status=json.loads(after[0][0][2])['sheets'][1]['rows'];self.assertEqual(status[0],['ads_compact[yesterday_closed]','error','','old10']);self.assertEqual(status[1][1],'incomplete');self.assertEqual(status[2],['fin_report_daily[today_current]','error','','finance'])
  with self.assertRaises(ValueError):self.adapter.apply(self.request,'fixture-applied',p)
  self.assertEqual(after,self.snapshot())
 def test_source_drift_and_ready_cas(self):
  p=self.adapter.preview(self.request,'fixture-cas');self.request['source']['observations'][1]['payload'][0]['sum']=99
  with self.assertRaisesRegex(ValueError,'source-drift'):self.adapter.apply(self.request,'fixture-cas',p)
  self.request['source']=source()
  with closing(sqlite3.connect(self.db)) as c, c:c.execute("UPDATE sheet_vitrina_v1_ready_snapshots SET refreshed_at='drift'")
  before=self.snapshot()
  with self.assertRaisesRegex(ValueError,'cas-drift'):self.adapter.apply(self.request,'fixture-cas',p)
  self.assertEqual(before,self.snapshot())
 def test_atomic_rollback_preserves_before_image(self):
  p=self.adapter.preview(self.request,'fixture-rollback');before=self.snapshot()
  with patch('apps.ads_partial_publication.replace_ready',side_effect=RuntimeError('synthetic before ready write')):
   with self.assertRaises(RuntimeError):self.adapter.apply(self.request,'fixture-rollback',p)
  self.assertEqual(before,self.snapshot());self.assertTrue(Path(p['recovery']['path']).is_file())
  self.assertEqual(self.adapter.readback(self.request,'fixture-rollback')['state'],'not_submitted')
 def test_committed_recovery_and_later_cycle_guard(self):
  before=self.snapshot();p=self.adapter.preview(self.request,'fixture-recover');self.adapter.apply(self.request,'fixture-recover',p)
  self.assertEqual(self.adapter.rollback(self.request,'fixture-recover')['state'],'restored');self.assertEqual(before,self.snapshot())
  p=self.adapter.preview(self.request,'fixture-newer');self.adapter.apply(self.request,'fixture-newer',p)
  with closing(sqlite3.connect(self.db)) as c, c:c.execute("UPDATE temporal_source_closure_state SET attempt_count=1")
  newer=self.snapshot()
  with self.assertRaisesRegex(ValueError,'after-image-drift'):self.adapter.rollback(self.request,'fixture-newer')
  self.assertEqual(newer,self.snapshot())
 def retained_fixture(self):
  from dataclasses import asdict
  from packages.application.ads_partial_publication import assemble,RETAINED_ACCEPTED_CLOSED
  payload=asdict(assemble(source(),[101,102]))
  slot={'source_key':'ads_compact','snapshot_date':DAY,'snapshot_role':'accepted_closed_day_snapshot','captured_at':OBS,'payload_json':json.dumps(payload)}
  with closing(sqlite3.connect(self.db)) as c,c:
   c.execute('INSERT INTO temporal_source_slot_snapshots VALUES(?,?,?,?,?)',tuple(slot.values()))
   c.execute('INSERT INTO temporal_source_closure_state VALUES(?,?,?,?,?,?,?,?,?,?)',('ads_compact',DAY,'yesterday_closed','closure_retrying',2,'2026-09-12T01:00:00Z','partial',OBS,None,OBS))
   plan=json.loads(c.execute('SELECT plan_json FROM sheet_vitrina_v1_ready_snapshots').fetchone()[0])
   plan['sheets'][0]['header']=['label','key',DAY,'2026-09-12'];plan['date_columns']=[DAY,'2026-09-12']
   for row in plan['sheets'][0]['rows']:row[2],row[3]=row[3],row[2]
   plan['temporal_slots']=[{'slot_key':'yesterday_closed','column_date':DAY},{'slot_key':'today_current','column_date':'2026-09-12'}]
   plan['sheets'][1]['rows']=[plan['sheets'][1]['rows'][-1]]
   c.execute('UPDATE sheet_vitrina_v1_ready_snapshots SET as_of_date=?,plan_json=?',(DAY,json.dumps(plan)))
  self.request.update(publication_mode=RETAINED_ACCEPTED_CLOSED,date=DAY,ready_as_of_date=DAY,source_sha256=digest(slot))
 def test_retained_source_only_publishes_ready_and_preserves_clocks(self):
  self.retained_fixture();before=self.snapshot()
  p=self.adapter.preview(self.request,'fixture-retained');self.assertEqual(self.snapshot(),before)
  self.assertEqual(p['scope']['source_slots'],0);self.assertEqual(p['scope']['closure_rows'],0)
  self.adapter.apply(self.request,'fixture-retained',p);after=self.snapshot()
  self.assertEqual(after[1:],before[1:]);self.assertEqual(self.adapter.readback(self.request,'fixture-retained')['state'],'applied')
  a,b=json.loads(after[0][0][2]),json.loads(before[0][0][2]);self.assertEqual([r[3] for r in a['sheets'][0]['rows']],[r[3] for r in b['sheets'][0]['rows']])
  self.assertEqual(a['sheets'][1]['rows'][0],b['sheets'][1]['rows'][0]);self.assertEqual(a['sheets'][1]['rows'][1][1],'incomplete')
  self.assertEqual(self.adapter.rollback(self.request,'fixture-retained')['state'],'restored');self.assertEqual(self.snapshot(),before)
 def test_scoped_publication_through_archive_guards(self):
  from copy import deepcopy
  from types import SimpleNamespace as NS
  from packages.application import ready_publication as pub,day_publication_retention as guard
  from packages.application.day_sources import AD_VALUES
  self.retained_fixture()
  before=self.snapshot()
  plan=json.loads(before[0][0][2])
  data=plan['sheets'][0]
  values={field:{'101':1} for field in AD_VALUES}
  values['ads_sum']['101']=188.76000000000002
  plan['metadata']['day_sources_v1']={DAY:{'ads_compact':dict(source_key='ads_compact',
    column_date=DAY,source_as_of_date=DAY,source_observed_at=OBS,fresh=False,response_complete=False,
    kind='incomplete',zero_fill_applied=False,sku_values=values)}}
  next(r for r in data['rows'] if r[1]=='SKU:101|ads_sum')[2]=188.76
  for field in set(AD_VALUES)-{'ads_sum'}:
   data['rows'].append(['101','SKU:101|'+field,1,123])
   self.adapter_metrics.append(MetricV2Item(field,True,'SKU',field,'metric',field,True,'number',88,'ads'))
  raw=json.dumps(plan)
  closed='2026-09-12T08:30:00Z'
  payload=json.loads(before[1][0][4]);payload['diagnostics']['source_observed_at']=closed
  with closing(sqlite3.connect(self.db)) as c,c:
   pub.ensure_publication_schema(c)
   c.execute('UPDATE sheet_vitrina_v1_ready_snapshots SET plan_json=?',(raw,))
   c.execute('UPDATE temporal_source_slot_snapshots SET captured_at=?,payload_json=?',(closed,json.dumps(payload)))
   pub.record_intent(c,operation_id='owner',attempt_id='1',kind='ready',expected=pub.ExpectedReady('fixture',DAY,None),
    inputs={},expected_book='book',book_required=False,ready_required=True,created_at=OBS)
   pub.complete_publication(c,operation_id='owner',attempt_id='1',book_version='book',after_digest=pub.digest(raw),finished_at=OBS)
   c.row_factory=sqlite3.Row
   slot=dict(c.execute('SELECT * FROM temporal_source_slot_snapshots').fetchone())
  self.adapter.now_factory=lambda:datetime(2026,9,13,12,tzinfo=timezone.utc)
  ref='a'*64
  self.request.update(source_sha256=digest(slot),prepared_at='2026-09-13T11:00:00Z',archive_object=ref,
    ready_parent=dict(operation_id='owner',attempt_id='1'),approval_reference='fixture')
  op='scoped-ads'
  with self.assertRaisesRegex(ValueError,'parent-unproven'):
   self.adapter.preview(dict(self.request,ready_parent=dict(operation_id='other',attempt_id='1')),op)
  preview=self.adapter.preview(self.request,op)
  altered=deepcopy(plan)
  altered['metadata']['day_sources_v1'][DAY]['ads_compact']['sku_values']['ads_sum']['101']=188.760001
  from apps.ads_partial_publication import reviewed_ads_inputs
  from packages.application.ads_partial_publication import retained_result
  clock=datetime.fromisoformat(closed)
  with self.assertRaisesRegex(ValueError,'operand-drift'):
   reviewed_ads_inputs(self.request,altered,data,json.loads(preview['candidate']['ready_after_json'])['sheets'][0],
                       retained_result(payload,[101,102],DAY),clock,clock,self.adapter.now_factory())
  self.adapter.apply(self.request,op,preview)
  self.assertEqual(self.adapter.readback(self.request,op)['state'],'applied')
  runtime=NS(db_path=self.db)
  def evidence():return guard.ready_evidence(runtime,DAY,('fixture',DAY))[1]
  reports=evidence()
  self.assertEqual(reports[guard._SCOPED_ADS],preview['candidate']['scoped_inputs'])
  def unit(snapshot):
   cells={r[1]:[r[2]] for r in snapshot['sheets'][0]['rows']}
   return dict(date=DAY,cells=cells,members=list(cells),accepted_ready_available=True)
  previous=unit(plan)
  current=unit(json.loads(self.snapshot()[0][0][2]))
  spend='SKU:101|ads_sum'
  self.assertNotEqual(current['cells'][spend],[188.76])
  def publish(ref=ref,source=reports):
   store=NS(day_catalogs=lambda old:{DAY:{}})
   with patch('packages.application.owned_history_native_ack._object',return_value=previous):
    return guard.protect_rolling(store,{'days':{DAY:ref}},deepcopy(current),
      business_day='2026-09-13',deadline=None,issues={},reports=source)
  result=publish()
  self.assertEqual(result['cells'][spend],current['cells'][spend])
  self.assertNotIn('ads_compact',result.get('publication_reports',{}))
  self.assertEqual(publish('b'*64)['cells'][spend],[188.76])
  changed='SKU:101|orderSum'
  current['cells'][changed][0]+=1
  self.assertEqual(publish()['cells'][spend],[188.76])
  current['cells'][changed][0]-=1
  previous['publication_reports']={'ads_compact':dict(version='complete')}
  self.assertEqual(publish()['cells'][spend],[188.76])
  previous.pop('publication_reports')
  with closing(sqlite3.connect(self.db)) as c,c:
   c.execute("UPDATE temporal_source_slot_snapshots SET captured_at='new'")
  self.assertEqual(publish(source=evidence())['cells'][spend],[188.76])
  with closing(sqlite3.connect(self.db)) as c,c:
   c.execute('UPDATE temporal_source_slot_snapshots SET captured_at=?',(closed,))
  self.adapter.rollback(self.request,op)
  self.assertNotIn(guard._SCOPED_ADS,evidence())
  self.assertEqual(self.snapshot()[0][0][2],raw)

 def test_retained_drift_and_unqualified_source_fail_closed(self):
  self.retained_fixture();p=self.adapter.preview(self.request,'fixture-retained-drift')
  with closing(sqlite3.connect(self.db)) as c,c:c.execute("UPDATE temporal_source_slot_snapshots SET captured_at='2026-09-11T18:11:00Z'")
  before=self.snapshot()
  with self.assertRaisesRegex(ValueError,'retained-source-drift'):self.adapter.apply(self.request,'fixture-retained-drift',p)
  self.assertEqual(self.snapshot(),before)
  from packages.application.ads_partial_publication import retained_result
  payload=json.loads(before[1][0][4])
  for key,value in [('kind','success'),('snapshot_date','2026-09-10'),('missing_nm_ids',[]),('diagnostics',{})]:
   bad={**payload,key:value}
   with self.subTest(key=key),self.assertRaises(ValueError):retained_result(bad,[101,102],DAY)
 def test_actual_clock_and_stale_operands(self):
  self.adapter.now_factory=lambda:datetime(2026,9,11,18,30,tzinfo=timezone.utc)
  with self.assertRaisesRegex(ValueError,'closed-date'):self.adapter.preview(self.request,'fixture-future')
  self.adapter.now_factory=lambda:datetime(2026,9,11,19,30,tzinfo=timezone.utc)
  with closing(sqlite3.connect(self.db)) as c, c:
   plan=json.loads(c.execute('SELECT plan_json FROM sheet_vitrina_v1_ready_snapshots').fetchone()[0]);plan['metadata']['server_cell_presentation']={'SKU:101|orderSum':{DAY:{'state':'unavailable','source_as_of_date':DAY}}}
   c.execute('UPDATE sheet_vitrina_v1_ready_snapshots SET plan_json=?',(json.dumps(plan),))
  p=self.adapter.preview(self.request,'fixture-stale');plan=json.loads(p['candidate']['ready_after_json']);rows={r[1]:r for r in plan['sheets'][0]['rows']}
  self.assertEqual(rows['SKU:101|proxy_profit_4_rub'][3],'')
 def test_retry_is_seen_by_ordinary_selector(self):
  p=self.adapter.preview(self.request,'fixture-due');self.adapter.apply(self.request,'fixture-due',p)
  from packages.application.sheet_vitrina_v1_live_plan import SheetVitrinaV1LivePlanBlock,CLOSURE_PENDING_STATES
  from types import SimpleNamespace as NS
  def states(**kwargs):
   with closing(sqlite3.connect(self.db)) as c:
    c.row_factory=sqlite3.Row;return [NS(**dict(r)) for r in c.execute('SELECT * FROM temporal_source_closure_state') if r['state'] in kwargs['states']]
  harness=NS(now_factory=lambda:datetime(2026,9,11,20,tzinfo=timezone.utc),runtime=NS(list_temporal_source_closure_states=states))
  due=SheetVitrinaV1LivePlanBlock.list_due_closed_day_retries(harness)
  self.assertEqual([x.target_date for x in due],[DAY])
 def test_controls_and_complete_preservation(self):
  (self.runtime/CONTROL_FILES[0]).write_text(json.dumps({'active':True}))
  with self.assertRaisesRegex(ValueError,'control-drift'):self.adapter.preview(self.request,'fixture-guard')
  (self.runtime/CONTROL_FILES[0]).write_text(json.dumps({'active':False,'revision':72}))
  with closing(sqlite3.connect(self.db)) as c, c:c.execute('INSERT INTO temporal_source_slot_snapshots VALUES(?,?,?,?,?)',('ads_compact',DAY,'accepted_closed_day_snapshot',OBS,json.dumps({'result':{'kind':'success','items':[]}})))
  with self.assertRaisesRegex(ValueError,'complete-snapshot-preserved'):self.adapter.preview(self.request,'fixture-full')
 def historical_fixture(self):
  self.request['publication_mode']=HISTORICAL_ADS10
  src=json.loads(json.dumps(source()).replace(DAY,'2026-09-10'))
  for item in src['observations']:item['payload_digest']=source_digest(item['payload'])
  self.request.update(source=src,source_sha256=digest(src))
  with closing(sqlite3.connect(self.db)) as c, c:
   plan=json.loads(c.execute('SELECT plan_json FROM sheet_vitrina_v1_ready_snapshots').fetchone()[0])
   plan['sheets'][0]['rows'].append(['Finance','TOTAL|finance_fixture',818161.44,1000865.05])
   plan['metadata']['server_cell_presentation']={'TOTAL|finance_fixture':{'2026-09-10':{'state':'confirmed'},DAY:{'state':'confirmed'}}}
   c.execute('UPDATE sheet_vitrina_v1_ready_snapshots SET plan_json=?',(json.dumps(plan),))
   c.execute('INSERT INTO sheet_vitrina_v1_ready_snapshots SELECT bundle_version,?,plan_json,refreshed_at,activated_at,snapshot_id,plan_version FROM sheet_vitrina_v1_ready_snapshots',(DAY,))
   c.execute('INSERT INTO temporal_source_slot_snapshots VALUES(?,?,?,?,?)',('fin_report_daily','2026-09-10','accepted_closed_day_snapshot',OBS,'{"kind":"success","finance":"preserve"}'))
   c.execute('INSERT INTO temporal_source_closure_state VALUES(?,?,?,?,?,?,?,?,?,?)',('ads_compact','2026-09-10','yesterday_closed','closure_retrying',3,OBS,'old partial',OBS,None,None))
 def test_historical10_exact_target_preserves_finance_and_does_not_enqueue_whole_date(self):
  self.historical_fixture();before=self.snapshot()
  p=self.adapter.preview(self.request,'fixture-history10');self.adapter.apply(self.request,'fixture-history10',p)
  self.assertEqual(self.adapter.readback(self.request,'fixture-history10')['state'],'applied')
  after=self.snapshot();old=json.loads(before[0][0][2]);new=json.loads(after[0][0][2])
  self.assertEqual(before[0][1],after[0][1])
  self.assertEqual(old['sheets'][0]['rows'][-1],new['sheets'][0]['rows'][-1])
  self.assertEqual(old['metadata']['server_cell_presentation']['TOTAL|finance_fixture'],new['metadata']['server_cell_presentation']['TOTAL|finance_fixture'])
  self.assertIn(before[1][0],after[1])
  self.assertTrue(p['candidate']['changes']);self.assertTrue(all(x['date']=='2026-09-10' for x in p['candidate']['changes']))
  self.assertEqual(new['sheets'][1]['rows'][0][1],'incomplete')
  self.assertEqual(old['sheets'][1]['rows'][1:],new['sheets'][1]['rows'][1:])
  closure=p['candidate']['closure_after']
  self.assertEqual(closure['state'],'closure_exhausted');self.assertIsNone(closure['next_retry_at'])
  self.assertEqual(closure['attempt_count'],3);self.assertEqual(closure['last_attempt_at'],OBS);self.assertIsNone(closure['last_success_at'])
  payload=json.loads(p['candidate']['slot_after']['payload_json'])
  self.assertEqual(payload['kind'],'incomplete');self.assertIsNone(payload['diagnostics']['missing_sku_count'])
  self.assertFalse(payload['diagnostics']['zero_fill_applied'])
  from packages.application.sheet_vitrina_v1_live_plan import SheetVitrinaV1LivePlanBlock
  from types import SimpleNamespace as NS
  def states(**kwargs):
   with closing(sqlite3.connect(self.db)) as c:
    c.row_factory=sqlite3.Row;return [NS(**dict(r)) for r in c.execute('SELECT * FROM temporal_source_closure_state') if r['state'] in kwargs['states']]
  harness=NS(now_factory=lambda:datetime(2026,9,12,20,tzinfo=timezone.utc),runtime=NS(list_temporal_source_closure_states=states))
  self.assertEqual(SheetVitrinaV1LivePlanBlock.list_due_closed_day_retries(harness),[])
 def test_historical10_rejects_other_target_before_effects(self):
  self.historical_fixture();self.request['ready_as_of_date']=DAY;before=self.snapshot()
  with self.assertRaisesRegex(ValueError,'historical-ready-target-mismatch'):self.adapter.preview(self.request,'fixture-history-target')
  self.assertEqual(before,self.snapshot());self.assertFalse((self.runtime/'evidence').exists())
 def test_historical10_source_binding_and_default_cutover_stay_strict(self):
  from packages.application.ads_partial_publication import assemble
  self.historical_fixture();src=self.request['source']
  with self.assertRaisesRegex(ValueError,'date-outside-contract'):assemble(src,[101,102])
  for other in ('2026-09-09',DAY,'2026-09-12'):
   changed=json.loads(json.dumps(src).replace('2026-09-10',other))
   with self.subTest(date=other),self.assertRaisesRegex(ValueError,'date-outside-contract'):
    assemble(changed,[101,102],publication_mode=HISTORICAL_ADS10)
  changed=json.loads(json.dumps(src));changed['observations'][0]['path']=changed['observations'][0]['path'].replace('2026-09-10',DAY)
  with self.assertRaisesRegex(ValueError,'request-binding-invalid'):assemble(changed,[101,102],publication_mode=HISTORICAL_ADS10)
  changed=json.loads(json.dumps(src));changed['observations'][1]['payload'][0]['days'][0]['date']=DAY+'T00:00:00Z'
  changed['observations'][1]['payload_digest']=source_digest(changed['observations'][1]['payload'])
  with self.assertRaises(ValueError):assemble(changed,[101,102],publication_mode=HISTORICAL_ADS10)
if __name__=='__main__':
 socket.create_connection=lambda *a,**k:(_ for _ in ()).throw(AssertionError('network forbidden'))
 unittest.main(verbosity=2)
