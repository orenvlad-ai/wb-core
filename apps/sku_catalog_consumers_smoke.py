"""Offline proofs for canonical non-cycle consumers and unknown primary facts."""
from datetime import date,datetime,timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import finance_daily_historical_recovery_smoke as recovery
from apps.ready_publication_fixture import save_ready_fixture
from apps.nomenclature_activation_intents_smoke import fixture
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.stock_catalog_scope import read_stock_catalog_scope
from packages.application.partner_report import PartnerReportBlock
from packages.application.wb_finance_weekly import _nomenclature_identity_index,_resolve_finance_nm_id,WbFinanceWeeklyBlock
from packages.application.sheet_vitrina_v1_feedbacks import SheetVitrinaV1FeedbacksBlock

class Tests(unittest.TestCase):
    def test_published_finance_foreign_SKU_is_recovered_and_repeated_without_CONFIG(self):
        bundle=json.loads(recovery.BUNDLE_FIXTURE.read_text())
        with TemporaryDirectory() as tmp:
            runtime=RegistryUploadDbBackedRuntime(runtime_dir=Path(tmp))
            runtime.ingest_bundle(bundle,activated_at='2026-08-27T08:00:00Z')
            current=runtime.load_current_state();configured={int(row.nm_id) for row in current.config_v2 if row.enabled}
            foreign=999999991;self.assertNotIn(foreign,configured)
            published=sorted([*sorted(configured)[:-1],foreign])
            save_ready_fixture(runtime,current_state=current,refreshed_at='2026-08-27T08:10:00Z',plan=recovery._ready_plan(published))
            plan,_,_=recovery.build_finance_daily_recovery_plan(runtime,target_date=recovery.TARGET_DATE,deployed_sha=recovery.DEPLOYED_SHA,block=recovery.FixtureBlock(recovery._source(published)),generated_at='2026-08-28T09:00:00Z')
            self.assertIn('SKU:'+str(foreign)+'|fin_buyout_rub',plan['after_manifest']['cells'])
            applied=recovery.apply_finance_daily_recovery(runtime,reviewed_plan=plan,fingerprint=plan['fingerprint'],approval_reference='isolated fixture exact manifest',actor='tester',deployed_sha=recovery.DEPLOYED_SHA,applied_at='2026-08-28T09:01:00Z')
            self.assertEqual(applied['readback']['accepted_cells'],'171/171')
            repeat=recovery.apply_finance_daily_recovery(runtime,reviewed_plan=plan,fingerprint=plan['fingerprint'],approval_reference='isolated fixture exact manifest',actor='tester',deployed_sha=recovery.DEPLOYED_SHA,applied_at='2026-08-28T09:02:00Z')
            self.assertEqual(repeat['status'],'no_op')

    def test_stock_activity_and_partner_full_catalog_order_include_history(self):
        with TemporaryDirectory() as tmp:
            runtime=fixture(Path(tmp),facilities=0)
            with sqlite3.connect(runtime.db_path) as c:
                c.row_factory=sqlite3.Row
                c.executemany('INSERT INTO sheet_vitrina_v1_sku_groups(group_key,label,display_order,created_at,updated_at) VALUES(?,?,?,?,?)',[('late','Late',9,'t','t'),('first','First',1,'t','t')])
                rows=[('a',101,1,0,'late','A active'),('b',202,0,1,'first','Z archived'),('c',303,0,0,'first','A inactive'),('d',None,0,0,'first','Local only')]
                c.executemany("INSERT INTO sheet_vitrina_v1_nomenclature_items(item_id,nm_id,is_active,is_hidden,product_type,nomenclature_name,match_key,aliases_json,created_at,updated_at) VALUES(?,?,?,?,?,?,'','[]','t','t')",rows)
                scope=read_stock_catalog_scope(c)
                self.assertEqual(scope['nm_ids'],[101,202])
                block=PartnerReportBlock(Path(tmp),seller_id='seller')
                options=block._nomenclature_items(c)
                self.assertEqual([r['nm_id'] for r in options],['303','202','101'])
                self.assertFalse(options[1]['is_active']);self.assertTrue(options[1]['is_hidden'])
                aliases,ambiguous,groups,_=_nomenclature_identity_index(c)
                self.assertEqual(_resolve_finance_nm_id({'nmId':999999992},alias_to_nm=aliases,ambiguous_aliases=ambiguous),('999999992','direct_nm_id',''))
                self.assertEqual(groups['202'],'First')

    def test_unknown_finance_rows_keep_raw_ID_and_matching_diagnostics(self):
        from apps.wb_finance_weekly_smoke import _fixture_rows
        with TemporaryDirectory() as tmp:
            block=WbFinanceWeeklyBlock(Path(tmp),seller_id='seller',now_factory=lambda:datetime(2026,7,7,tzinfo=timezone.utc));block.ensure_schema()
            raw=dict(_fixture_rows()[0],nmId=999999992,vendorCode='UNLISTED-VC',sku='UNLISTED-BAR')
            alias_only=dict(raw,rrdId=2,nmId='0',vendorCode='ONLY-ALIAS',sku='ONLY-BAR')
            saved=block.ingest_week(date(2026,6,22),date(2026,6,28),[raw,alias_only])
            self.assertEqual(saved['aggregate']['sales_qty'],6)
            self.assertEqual(saved['aggregate']['net_revenue'],'720.0000')
            self.assertIsNone(saved['aggregate']['cogs'])
            payload=block.build_payload()
            encoded=json.dumps(payload,ensure_ascii=False)
            self.assertIn('999999992',encoded)
            self.assertTrue(any(row['nm_id']=='999999992' for row in payload['weeks'][0]['cost_coverage']['problem_skus']))
            self.assertIn('ONLY-ALIAS',encoded)
            with sqlite3.connect(block.db_path) as c:
                table=next(row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%raw%' AND sql LIKE '%nm_id%'"))
                rows=list(c.execute('SELECT * FROM '+table))
                self.assertTrue(any('999999992' in str(row) for row in rows))
            repeat=block.ingest_week(date(2026,6,22),date(2026,6,28),[raw,alias_only])
            self.assertEqual(repeat['aggregate']['sales_qty'],6)

    def test_unknown_feedback_retains_exact_nm_and_review_ID_in_both_streams(self):
        class Source:
            def fetch_feedbacks(self,*,is_answered,**kwargs):
                return [dict(id='unknown-answered' if is_answered else 'unknown-new',createdDate='2026-12-03T10:00:00Z',productValuation=1,text='Retained review',answer={'text':'Previous answer'} if is_answered else None,productDetails=dict(nmId=999999993,supplierArticle='UNPUBLISHED-SKU',productName='Unpublished card'))]
        block=SheetVitrinaV1FeedbacksBlock(source=Source(),now_factory=lambda:datetime(2026,12,4,tzinfo=timezone.utc))
        result=block.build(date_from='2026-12-03',date_to='2026-12-03',is_answered='all')
        self.assertEqual({row['feedback_id'] for row in result['rows']},{'unknown-new','unknown-answered'})
        self.assertTrue(all(row['nm_id']==999999993 and row['supplier_article']=='UNPUBLISHED-SKU' for row in result['rows']))
        self.assertEqual(result['summary']['total'],2)

    def test_cleaner_unknown_and_archived_pairs_stay_visible_without_admission(self):
        from apps.search_cluster_cleaner_stage_e_recovery_smoke import Sandbox
        from apps.search_cluster_cleaner_batch_smoke import ready_service
        from packages.application.search_cluster_cleaner_batch_eligibility import eligibility_rows
        from packages.contracts.search_cluster_cleaner import Target
        with Sandbox() as box:
            preview=box.execute('preview');box.execute('apply',expected_prestate=preview['prestate_sha256'],expected_candidate=preview['candidate_sha256'])
            cleaner=ready_service(box)
            targets=[Target(11,101,contract_verified=True),Target(12,999999994,contract_verified=True),Target(13,101,status=-1,contract_verified=True),Target(14,101,contract_verified=True),Target(15,101,contract_verified=False)]
            admitted=[dict(advert_id=11,nm_id=101,state='verified'),dict(advert_id=12,nm_id=999999994,state='verified'),dict(advert_id=15,nm_id=101,state='verified')]
            rows=eligibility_rows(cleaner,'monolith',targets,fixture_admission=admitted)
            indexed={row['advert_id']:row for row in rows}
            self.assertTrue(indexed[11]['eligible'])
            self.assertEqual(indexed[12]['nm_id'],999999994);self.assertFalse(indexed[12]['eligible']);self.assertEqual(indexed[12]['reason'],'profile_required')
            self.assertEqual(indexed[13]['status'],'archive');self.assertFalse(indexed[13]['eligible'])
            self.assertEqual(indexed[14]['reason'],'sku_not_approved');self.assertFalse(indexed[14]['eligible'])
            self.assertEqual(indexed[15]['reason'],'contract_not_verified');self.assertFalse(indexed[15]['eligible'])
if __name__=='__main__':unittest.main()
