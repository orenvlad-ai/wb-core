"""Regression cases from the independent SKU cycle review; disposable data only."""
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import os
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.application import sheet_vitrina_v1_live_plan as live
from packages.application.cycle_catalog_scopes import build_scopes, load_cycle_scopes, shadow_completeness
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item, MetricV2Item
from packages.contracts.sheet_vitrina_v1 import SheetVitrinaV1TemporalSlot


class ReviewTests(unittest.TestCase):
    def test_full_finance_validation_legacy_closure_and_retained_projection(self):
        from apps.finance_daily_report_contract_smoke import Fixtures, ROSTER, DAY, row
        with TemporaryDirectory() as directory:
            runtime = RegistryUploadDbBackedRuntime(Path(directory) / 'runtime')
            fixture = Fixtures(Path(directory) / 'reports')
            operations = [row(index+1, nm) for index, nm in enumerate(ROSTER[:33])]
            result = fixture.run(operations)
            requests = []
            def execute(request):
                requests.append(request)
                self.assertEqual(request.nm_ids, ROSTER)
                return SimpleNamespace(result=result)
            block = live.SheetVitrinaV1LivePlanBlock(runtime,
                fin_report_daily_block=SimpleNamespace(execute=execute),
                now_factory=lambda: datetime(2026,9,8,12,tzinfo=timezone.utc))
            full = [ConfigV2Item(nm, True, str(nm), 'clean', n) for n,nm in enumerate(ROSTER)]
            sources = block._load_live_sources(full,
                [SheetVitrinaV1TemporalSlot(live.TEMPORAL_SLOT_TODAY_CURRENT, 'Current', DAY)], None,
                closure_config=full[:33], source_keys={'fin_report_daily'}, execution_mode=live.EXECUTION_MODE_MANUAL_OPERATOR)
            status = sources.statuses[0]
            self.assertEqual((status.kind, status.requested_count, status.covered_count), ('success',33,33))
            self.assertEqual(status.missing_nm_ids, [])
            self.assertEqual(len(requests),1)
            lookup = sources.slot_lookups[live.TEMPORAL_SLOT_TODAY_CURRENT]
            self.assertEqual(len(lookup.fin_lookup),92)
            self.assertEqual(lookup.fin_storage_fee_total,66)
            self.assertEqual(sum(item.fin_buyout_rub for item in lookup.fin_lookup.values()),3300)
            accepted, _ = runtime.load_temporal_source_slot_snapshot(source_key='fin_report_daily', snapshot_date=DAY,
                snapshot_role=live.TEMPORAL_ROLE_ACCEPTED_CURRENT)
            self.assertEqual(accepted.count,92)
            # Backlog admission validates the immutable 92-SKU proof, then the
            # separate legacy 33-SKU closing requirement. No trimming or reload.
            retained = block._load_slot_snapshot_status(source_key='fin_report_daily',
                temporal_slot=live.TEMPORAL_SLOT_YESTERDAY_CLOSED,
                temporal_policy=live.SOURCE_TEMPORAL_POLICIES['fin_report_daily'], column_date=DAY,
                requested_nm_ids=ROSTER[:33], snapshot_role=live.TEMPORAL_ROLE_ACCEPTED_CURRENT)
            self.assertIsNotNone(retained)
            self.assertEqual(retained[0].covered_count,33)
            self.assertEqual(retained[1].count,92)
            damaged = replace(result, items=[replace(item, fin_buyout_rub=999) if item.nm_id==ROSTER[-1] else item for item in result.items])
            rejected, dropped = live._capture_live_source(source_key='fin_report_daily',
                temporal_slot=live.TEMPORAL_SLOT_TODAY_CURRENT, temporal_policy=live.SOURCE_TEMPORAL_POLICIES['fin_report_daily'],
                column_date=DAY, requested_nm_ids=ROSTER[:33], validation_nm_ids=ROSTER, loader=lambda:damaged)
            self.assertEqual(rejected.kind,'error')
            self.assertIsNone(dropped)
            # An existing narrow accepted report is still admitted for its old
            # closing scope; catalogue expansion does not rewrite the receipt.
            small = fixture.run(operations,roster=ROSTER[:33])
            runtime.save_temporal_source_slot_snapshot(source_key='fin_report_daily',snapshot_date=DAY,
                snapshot_role=live.TEMPORAL_ROLE_ACCEPTED_CLOSED,captured_at='2026-09-09T01:00:00Z',payload=small)
            retained_small = block._load_slot_snapshot_status(source_key='fin_report_daily',
                temporal_slot=live.TEMPORAL_SLOT_YESTERDAY_CLOSED,
                temporal_policy=live.SOURCE_TEMPORAL_POLICIES['fin_report_daily'],column_date=DAY,
                requested_nm_ids=ROSTER[:33],snapshot_role=live.TEMPORAL_ROLE_ACCEPTED_CLOSED)
            self.assertEqual(retained_small[0].kind,'success')
            self.assertEqual(retained_small[1].count,33)
            # Dense zeros represent proven absence of operations, not 59
            # original transaction rows. Their numeric zeros remain present.
            snapshot = SimpleNamespace(version='proof', items=tuple({'nm_id':nm} for nm in ROSTER), groups=(),
                select=lambda purpose,business_date=None: tuple({'nm_id':nm} for nm in ROSTER),
                settings_on=lambda item,day: {'in_assortment':True,'completeness_rule':'always'})
            scopes = build_scopes(snapshot,legacy_config=full[:33],registry_config=full[:33],dates=[DAY])
            proof = shadow_completeness(scopes,sources)['by_date'][DAY]
            dense = proof[str(ROSTER[-1])]['families']['fin_report_daily']
            active = proof[str(ROSTER[0])]['families']['fin_report_daily']
            self.assertEqual((dense['row_present'],dense['metric_present'],dense['value']), (True,True,0))
            self.assertEqual((dense['primary_row_present'],dense['row_kind'],dense['no_activity_proven']),
                (False,'proven_no_activity_projection',True))
            self.assertTrue(active['primary_row_present'])
            self.assertEqual(active['value'],100)
            # Native SQLite deserialization returns namespaces for the retained
            # report and its diagnostics. Their proof must survive every replay.
            with patch.object(lookup, 'fin_report_daily_result', retained[1]):
                replay = shadow_completeness(scopes, sources)['by_date'][DAY]
            for nm in ROSTER:
                self.assertEqual(replay[str(nm)]['families']['fin_report_daily'],
                                 proof[str(nm)]['families']['fin_report_daily'])

    def test_closed_promo_fetches_full_catalog_without_changing_closure_scope(self):
        with TemporaryDirectory() as directory:
            runtime = RegistryUploadDbBackedRuntime(Path(directory))
            requests = []
            def execute(request):
                requests.append(request)
                return SimpleNamespace(result=SimpleNamespace(kind='success',snapshot_date=request.snapshot_date,
                    items=[SimpleNamespace(nm_id=nm,promo_count_by_price=1,promo_participation=1,promo_entry_price_best=10) for nm in request.nm_ids]))
            block = live.SheetVitrinaV1LivePlanBlock(runtime,promo_live_source_block=SimpleNamespace(execute=execute),
                now_factory=lambda: datetime(2026,12,4,12,tzinfo=timezone.utc))
            status,payload = block._capture_slot_source(source_key='promo_by_price',
                temporal_slot=live.TEMPORAL_SLOT_YESTERDAY_CLOSED,
                temporal_policy=live.SOURCE_TEMPORAL_POLICIES['promo_by_price'],column_date='2026-12-03',
                requested_nm_ids=[101],validation_nm_ids=[101,202],loader=lambda:None,
                execution_mode=live.EXECUTION_MODE_MANUAL_OPERATOR,current_web_source_sync_note=None)
            self.assertEqual(requests[0].nm_ids,[101,202])
            self.assertEqual((status.requested_count,status.covered_count),(1,1))
            self.assertEqual([item.nm_id for item in payload.items],[101,202])

    def test_outside_only_incomplete_rating_keeps_source_contract(self):
        from dataclasses import asdict
        from packages.contracts.card_rating import CardRatingItem, CardRatingSnapshot
        payload = CardRatingSnapshot(kind='incomplete',snapshot_date='2026-12-03',
            items=[CardRatingItem(101,4.9,'4.9')],requested_count=2,covered_count=1,
            missing_nm_ids=[202],observed_at='2026-12-03T12:00:00Z')
        arguments = dict(source_key='card_rating',temporal_slot=live.TEMPORAL_SLOT_TODAY_CURRENT,
            temporal_policy=live.SOURCE_TEMPORAL_POLICIES['card_rating'],column_date='2026-12-03',
            requested_nm_ids=[101],loader=lambda:payload)
        old,old_payload = live._capture_live_source(**arguments)
        split,split_payload = live._capture_live_source(**arguments,validation_nm_ids=[101,202])
        old_fields,split_fields = asdict(old),asdict(split)
        old_fields.pop('diagnostics'); split_fields.pop('diagnostics')
        self.assertEqual(old_fields,split_fields)
        self.assertEqual((split.kind,split.requested_count,split.covered_count,split.missing_nm_ids),
            ('incomplete',2,1,[202]))
        self.assertIs(old_payload,split_payload)

    def test_exact_history_date_and_shadow_zero_missing_and_values(self):
        day='2026-12-03'; slot='today_current'
        payload=SimpleNamespace(items=[SimpleNamespace(nm_id=101,metric='orderCount',date='2026-12-02',value=1),
            SimpleNamespace(nm_id=101,metric='openCount',date=day,value=0)])
        history=live._index_history_items(payload,column_date=day)
        self.assertNotIn('orderCount',history[101])
        self.assertEqual(history[101]['openCount'],0)
        config=[ConfigV2Item(nm,True,str(nm),'clean',index) for index,nm in enumerate([101,202,303])]
        snapshot=SimpleNamespace(version='dated',items=tuple({'nm_id':item.nm_id} for item in config),groups=(),
            select=lambda purpose,business_date=None: tuple({'nm_id':item.nm_id} for item in config),
            settings_on=lambda item,date: {'in_assortment':True,'completeness_rule':'stock_or_order'})
        scopes=build_scopes(snapshot,legacy_config=config,registry_config=config,dates=[day])
        status=lambda key:SimpleNamespace(source_key=key,temporal_slot=slot,kind='success',column_date=day,
            snapshot_date=day,date='',date_from='',temporal_policy='exact_date')
        lookups=SimpleNamespace(history_lookup=history,web_lookup={101:{'views_current':0},202:{'views_current':7,'ctr_current':0.2}},
            seller_funnel_lookup={101:SimpleNamespace(view_count=0)},fin_lookup={},stocks_lookup={},ads_compact_lookup={})
        sources=SimpleNamespace(temporal_slots=[SheetVitrinaV1TemporalSlot(slot,'Current',day)],slot_lookups={slot:lookups},
            statuses=[status(key) for key in ['sales_funnel_history','web_source_snapshot','seller_funnel_snapshot']])
        proof=shadow_completeness(scopes,sources)['by_date'][day]
        self.assertEqual(proof['101']['state'],'requires_reconciliation')
        zero=proof['101']['families']['web_source_snapshot']
        self.assertEqual((zero['row_present'],zero['metric_present'],zero['value']),(True,True,0))
        self.assertFalse(zero['metrics']['ctr_current']['present'])
        self.assertEqual(proof['202']['families']['web_source_snapshot']['value'],7)
        self.assertEqual(proof['202']['families']['web_source_snapshot']['metrics']['ctr_current']['value'],0.2)
        self.assertEqual(proof['303']['families']['web_source_snapshot']['row_present'],False)
        self.assertEqual(proof['101']['families']['seller_funnel_snapshot']['value'],0)

    def test_historical_group_roster_survives_current_move(self):
        from apps.web_vitrina_group_blocks_smoke import row
        from packages.application.web_vitrina_group_blocks import include_group_rows
        day='2026-12-03'
        config=[ConfigV2Item(101,True,'First','b',1),ConfigV2Item(202,True,'Second','b',2)]
        groups=[{'group_key':key,'label':key,'display_order':index} for index,key in enumerate(['a','b'])]
        metrics={key:MetricV2Item(key,True,scope,key,'metric',ref,True,'rub',index,'Заказы')
            for index,(key,scope,ref) in enumerate([('orderSum','SKU','orderSum'),('total_orderSum','TOTAL','orderSum')])}
        rows=[row('TOTAL','total_orderSum',values={day:300}),row('SKU','orderSum',101,{day:100}),row('SKU','orderSum',202,{day:200})]
        proof={'mode':'unified','catalog_version':'accepted-old','group_membership_by_date':{day:{'101':'a','202':'b'}},
            'groups_by_date':{day:groups}}
        with patch('packages.application.web_vitrina_group_blocks.borrowed_operational_connection',return_value=object()), \
             patch('packages.application.web_vitrina_group_blocks.load_buyout_percent_snapshot_metrics',return_value={}):
            result=include_group_rows(rows,groups=groups,config=config,metrics=metrics,formulas={},dates=[day],
                runtime=SimpleNamespace(db_path='unused'),today=day,parameters3=lambda day:None,parameters4=lambda day:None,catalog_scopes=proof)
            indexed={item.row_id:item for item in result}
            self.assertEqual(indexed['GROUP:a|total_orderSum'].values_by_date[day],100)
            self.assertEqual(indexed['GROUP:b|total_orderSum'].values_by_date[day],200)
            self.assertEqual(indexed['TOTAL|total_orderSum'].values_by_date[day],300)
            missing=include_group_rows(rows,groups=groups,config=config,metrics=metrics,formulas={},dates=[day],
                runtime=SimpleNamespace(db_path='unused'),today=day,parameters3=lambda day:None,parameters4=lambda day:None,
                catalog_scopes={'mode':'unified'})
            for item in missing:
                if item.scope_kind=='GROUP':
                    self.assertEqual(item.values_by_date[day],'')
                    self.assertEqual(item.presentation_by_date[day]['completeness_state'],'unknown_scope')
            with patch.dict(os.environ,{'WBC_SKU_CATALOG_CYCLE_MODE':'unified'}):
                missing_old=include_group_rows(rows,groups=groups,config=config,metrics=metrics,formulas={},dates=[day],
                    runtime=SimpleNamespace(db_path='unused'),today=day,parameters3=lambda day:None,parameters4=lambda day:None)
                self.assertTrue(all(item.values_by_date[day]=='' for item in missing_old if item.scope_kind=='GROUP'))

    def test_local_identity_is_retained_but_not_a_wb_request(self):
        rows=({'nm_id':101,'product_type':'clean'}, {'nm_id':None,'item_id':'local-item','product_type':'clean'})
        snapshot=SimpleNamespace(version='local-and-wb',items=rows,groups=(),select=lambda purpose,business_date=None:rows,
            settings_on=lambda row,day: {'in_assortment':True,'completeness_rule':'always'})
        config=[ConfigV2Item(101,True,'First','clean',1)]
        with TemporaryDirectory() as directory, patch.dict(os.environ,{'WBC_SKU_CATALOG_CYCLE_MODE':'unified'}), \
             patch('packages.application.sku_catalog.read_catalog_snapshot',return_value=snapshot):
            path=Path(directory)/'test.sqlite3'
            sqlite3.connect(path).close()
            scopes=load_cycle_scopes(path,legacy_config=config,registry_config=config,dates=['2026-12-03'])
        self.assertEqual(scopes.facts,(101,))
        self.assertEqual(len(scopes.rows),2)
        self.assertEqual([item.nm_id for item in scopes.config('full')],[101])


if __name__=='__main__':
    unittest.main()
