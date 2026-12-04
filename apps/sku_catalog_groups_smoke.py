"""Catalog group contracts against disposable native storage; no external writes."""
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import unittest
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.nomenclature_activation_intents_smoke import fixture
from packages.application.supplier_shipments import SupplierShipmentsBlock
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint as Entry

NOW='2026-12-04T09:00:00Z'
class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.runtime=fixture(Path(self.tmp.name),facilities=0)
        self.block=SupplierShipmentsBlock(runtime=self.runtime,timestamp_factory=lambda:NOW)
        self.entry=Entry.__new__(Entry);self.entry.runtime=self.runtime;self.entry.supplier_shipments_block=self.block
        self.counter=0
    def req(self,**kw):
        self.counter+=1
        return {'_operator_request_id':'opsku_'+format(self.counter,'032x'),**kw}
    def group(self,key,order=0):
        return self.entry.handle_sku_groups_create_request(self.req(group_key=key,label=key,display_order=order),actor='tester')['group']
    def test_read_empty_and_established_does_not_recreate_defaults(self):
        self.assertEqual(self.block.list_sku_groups()['groups'],[])
        with sqlite3.connect(self.runtime.db_path) as conn:
            conn.execute("INSERT INTO sheet_vitrina_v1_sku_groups(group_key,label,created_at,updated_at) VALUES('custom','custom',?,?)",(NOW,NOW))
        self.assertEqual([g['group_key'] for g in self.block.list_sku_groups()['groups']],['custom'])
        self.block._ensure_sku_groups_ready()
        self.assertEqual([g['group_key'] for g in self.block.list_sku_groups()['groups']],['custom'])
    def test_stable_order_visibility_and_cas(self):
        self.group('zeta',2);alpha=self.group('alpha',2)
        ordered=[g['group_key'] for g in self.block.list_sku_groups()['groups'] if g['display_order']==2]
        self.assertEqual(ordered,['alpha','zeta'])
        self.entry.handle_sku_groups_patch_request('alpha',self.req(visible_on_site=False,_operator_expected_revision=alpha['operator_source_revision']),actor='tester')
        current=self.runtime.load_sku_group('alpha')
        self.assertTrue(current['is_active']);self.assertFalse(current['visible_on_site'])
        with self.assertRaisesRegex(ValueError,'version_changed'):
            self.entry.handle_sku_groups_patch_request('alpha',self.req(label='stale',_operator_expected_revision=alpha['operator_source_revision']),actor='tester')
    def test_assignment_flag_independent_of_display_and_preserves_old_binding(self):
        self.group('retired')
        item=self.entry.handle_nomenclature_create_request(self.req(is_active=False,product_type='retired',nm_id=102,barcode='1234567890124',nomenclature_name='Retired group SKU'),actor='tester')['item']
        self.entry.handle_sku_groups_patch_request('retired',self.req(is_active=False),actor='tester')
        self.entry.handle_nomenclature_patch_request(item['item_id'],self.req(comment='history'),actor='tester')
        with self.assertRaisesRegex(ValueError,'inactive'):
            self.entry.handle_nomenclature_create_request(self.req(is_active=False,product_type='retired',nm_id=103,nomenclature_name='New SKU'),actor='tester')
        self.assertEqual(self.runtime.load_nomenclature_item(item['item_id'])['product_type'],'retired')
    def test_primary_document_reference_blocks_delete_and_hide_preserves_fact(self):
        self.group('document_only')
        with sqlite3.connect(self.runtime.db_path) as conn:
            conn.execute("INSERT INTO sheet_vitrina_v1_supplier_shipment_lines(line_id,shipment_id,line_type,sort_order,product_type,qty,amount,manual_override,raw_json) VALUES('line1','fixture','product',0,'document_only',7,33,0,'{}')")
            before=conn.execute("SELECT * FROM sheet_vitrina_v1_supplier_shipment_lines WHERE line_id='line1'").fetchone()
        with self.assertRaisesRegex(ValueError,'document references'):
            self.entry.handle_sku_groups_delete_request('document_only',actor='tester',request_id=self.req()['_operator_request_id'])
        self.entry.handle_sku_groups_patch_request('document_only',self.req(visible_on_site=False),actor='tester')
        with sqlite3.connect(self.runtime.db_path) as conn:
            self.assertEqual(conn.execute("SELECT * FROM sheet_vitrina_v1_supplier_shipment_lines WHERE line_id='line1'").fetchone(),before)
    def test_tombstone_and_current_and_historic_references(self):
        free=self.group('free');self.group('occupied');self.group('destination')
        self.entry.handle_sku_groups_delete_request('free',actor='tester',request_id=self.req()['_operator_request_id'],expected_revision=free['operator_source_revision'])
        self.assertTrue(self.runtime.load_sku_group('free')['is_deleted'])
        self.assertNotIn('free',[g['group_key'] for g in self.block.list_sku_groups()['groups']])
        with self.assertRaisesRegex(ValueError,'already exists'):
            self.group('free')
        item=self.entry.handle_nomenclature_create_request(self.req(is_active=False,product_type='occupied',nm_id=101,barcode='1234567890123',nomenclature_name='Historical SKU'),actor='tester')['item']
        with self.assertRaisesRegex(ValueError,'used'):
            self.entry.handle_sku_groups_delete_request('occupied',actor='tester',request_id=self.req()['_operator_request_id'])
        self.entry.handle_nomenclature_patch_request(item['item_id'],self.req(product_type='destination'),actor='tester')
        with self.assertRaisesRegex(ValueError,'historical'):
            self.entry.handle_sku_groups_delete_request('occupied',actor='tester',request_id=self.req()['_operator_request_id'])
        saved=self.runtime.load_nomenclature_item(item['item_id'])
        self.assertEqual(saved['nm_id'],101);self.assertEqual(saved['product_type'],'destination')
        self.entry.handle_sku_groups_patch_request('occupied',self.req(visible_on_site=False),actor='tester')
        self.assertFalse(self.runtime.load_sku_group('occupied')['visible_on_site'])
if __name__=='__main__':unittest.main()
