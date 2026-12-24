#!/usr/bin/env python3
"""Addressed FBO atomic reservation, cutover, dispatch and retry contracts."""
from pathlib import Path
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
import sqlite3
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from apps.ff_wb_supply_origins_smoke import _enable_fixture_writer, Clock
from apps.ff_stock_ledger_smoke import _seed_nomenclature
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.ff_wb_supply_origins import FfWbSupplyOriginAssignments, FfWbSupplyOriginError
from packages.application.ff_stock_ledger import FfStockLedgerBlock
from packages.application import fbo_supply_lifecycle as core

NOW='2026-11-09T12:00:00Z'

class LifecycleTests(unittest.TestCase):
    def setUp(self):
        # These pre-accounting fixtures isolate physical reservation/CAS rules.
        # The valuation smoke exercises real mandatory accounting admission.
        self.legacy_cost_capture=patch('packages.application.fbo_dispatch_valuation.capture',return_value=None)
        self.legacy_cost_capture.start();self.addCleanup(self.legacy_cost_capture.stop)
        self.temp=TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.runtime=RegistryUploadDbBackedRuntime(runtime_dir=Path(self.temp.name))
        self.runtime.list_wb_supplies();_seed_nomenclature(self.runtime,[101,102])
        _enable_fixture_writer(self.runtime.db_path,Clock())
        self.service=core.FboSupplyLifecycle(db_path=self.runtime.db_path,timestamp_factory=lambda:NOW,runtime=self.runtime)
        self.origins=FfWbSupplyOriginAssignments(db_path=self.runtime.db_path,timestamp_factory=lambda:NOW)
        self.ledger=FfStockLedgerBlock(runtime=self.runtime,timestamp_factory=lambda:NOW)
        self.runtime.create_ff_stock_operation(operation_id='opening',operation_type='receipt',source_type='fixture',source_key='opening',created_at='2026-11-01T00:00:00Z',lines=[dict(nm_id=101,quantity_delta=200),dict(nm_id=102,quantity_delta=100)])
        self.ledger.ensure_wb_supply_auto_writeoff_checkpoint([],reason='fixture',created_by='fixture')
        with self.conn() as conn:
            for facility,pool,nm,qty,capital in [('facility-a','FBO',101,10,'100'),('facility-a','FBO',102,5,'100'),('facility-b','FBO',101,20,'1000'),('facility-b','FBO',102,0,'0'),('facility-a','FBS',102,100,'500')]:
                conn.execute(f'INSERT INTO {core.BALANCES_TABLE} VALUES(?,?,?,?,?,?,?,?,?)',(facility,pool,nm,1,qty,capital,str(Decimal(capital)/qty) if qty else None,'fixture',NOW))
        self.seed('1',[(101,6),(102,3)]);self.seed('2',[(101,5),(102,1)])
        self.counter=0

    def conn(self):
        conn=sqlite3.connect(self.runtime.db_path);conn.row_factory=sqlite3.Row;return conn

    def seed(self,sid,goods,status=3,**extra):
        normalized=dict(supply_id=sid,wb_supply_id=sid,cache_key='supply:'+sid,status_id=status,source_created_at='2026-11-08T00:00:00Z',**extra)
        with self.conn() as conn:
            conn.execute('''INSERT INTO sheet_vitrina_v1_wb_supplies(supply_id,cache_key,wb_supply_id,status_id,normalized_row_json,raw_goods_json,synced_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(supply_id) DO UPDATE SET status_id=excluded.status_id,normalized_row_json=excluded.normalized_row_json,raw_goods_json=excluded.raw_goods_json''',(sid,'supply:'+sid,sid,status,json.dumps(normalized),json.dumps([dict(nmID=n,quantity=q) for n,q in goods]),NOW))

    def cutover(self,ids=('1','2')):
        plan=self.service.migration_preview(supply_ids=ids,cutoff_at=NOW)
        result=self.service.migration_apply(plan,actor='fixture')
        self.assertEqual(result['status'],'applied');return plan

    def assign(self,sid,facility='facility-a',request=None):
        self.counter+=1
        current=self.origins.assignment_detail(sid)['current_assignment']
        return self.origins.assign_origin(sid,dict(request_id=request or 'request-%08d'%self.counter,facility_id=facility,expected_assignment_id=current['assignment_id'] if current else ''),actor='fixture')

    def balance(self,facility='facility-a',nm=101,pool='FBO'):
        with self.conn() as conn:
            row=conn.execute(f'SELECT quantity,capital_rub FROM {core.BALANCES_TABLE} WHERE facility_id=? AND pool=? AND nm_id=?',(facility,pool,nm)).fetchone()
            return row[0],Decimal(row[1])

    def test_cutover_legacy_preservation_and_no_get_writes(self):
        self.runtime.create_ff_stock_reservation_operation(operation_id='legacy',source_key='legacy',supply_id='1',supply_revision='legacy',operation_type='reserve',created_at=NOW,diagnostics={},lines=[dict(nm_id=101,quantity_delta=6),dict(nm_id=102,quantity_delta=3)],expected_current={})
        self.assertEqual(self.service.detail('1')['status'],'out_of_scope')
        self.assertEqual(self.ledger.record_wb_supply_debit(self.runtime.load_wb_supply_record('1'))['fbo_lifecycle']['status'],'out_of_scope')
        plan=self.cutover();self.assertTrue(self.service.migration_apply(plan,actor='fixture')['idempotent'])
        self.assertEqual(self.service.detail('1')['legacy_reserved_qty'],9)
        self.assertEqual(len(self.service.notifications()['items']),2)
        with self.conn() as conn: count=conn.execute(f'SELECT COUNT(*) FROM {core.EVENTS}').fetchone()[0]
        self.service.notifications();self.service.detail('1')
        with self.conn() as conn: self.assertEqual(count,conn.execute(f'SELECT COUNT(*) FROM {core.EVENTS}').fetchone()[0])
        result=self.assign('1');self.assertEqual(result['fbo_lifecycle']['reserved_qty'],9)
        self.assertEqual(sum(r['quantity'] for r in self.runtime.list_ff_stock_reservations(supply_id='1')),9)
        with self.conn() as conn:
            summary=core.reservation_summary(conn,'facility-a')
            self.assertEqual(summary['by_nm_id'],{101:6,102:3});self.assertEqual(summary['quantity'],9)
            self.assertTrue(summary['updated_at'])
        self.assertEqual(self.balance(),(10,Decimal(100)))

    def test_warehouse_separates_permission_from_dispatch(self):
        from packages.application.warehouse_functional import _awaits_fbo_dispatch, _guarded_local_sources, _hash
        from packages.application.warehouse_stocks import _normalized_wb_record, _validated_wb_goods

        with self.conn() as conn:
            self.assertEqual(core.pending_warehouse_dispatches(conn), {})
        self.cutover(ids=('1',))
        with self.conn() as conn:
            writes = conn.total_changes
            pending = core.pending_warehouse_dispatches(conn)
            self.assertEqual(conn.total_changes, writes)
            self.assertEqual(set(pending), {'1'})
            self.assertEqual((pending['1']['status'], pending['1']['reservation']), ('missing_source', {}))
            record = _normalized_wb_record(core._record(conn, '1'))
            goods = [dict(row, accepted_quantity=0) for row in _validated_wb_goods(record)]
            self.assertTrue(_awaits_fbo_dispatch(record, goods, pending['1']))
            for status in (4, 5, 6):
                self.assertFalse(_awaits_fbo_dispatch(dict(record, status_id=status), goods, pending['1']))
            for changes in ({'accepted_quantity': 1}, {'fact_date': '2026-11-09'}, {'cache_key': 'supply:2'}):
                self.assertFalse(_awaits_fbo_dispatch(dict(record, **changes), goods, pending['1']))
            for changes in ({'accepted_quantity': 1}, {'accepted_quantity': None}, {'quantity': 9}):
                self.assertFalse(_awaits_fbo_dispatch(record, [dict(goods[0], **changes), *goods[1:]], pending['1']))
            before = _hash(_guarded_local_sources({'pending_fbo_dispatches': pending}))
        self.assertEqual(self.runtime.list_ff_stock_reservations(supply_id='1'), [])
        self.assign('1')
        with self.conn() as conn:
            pending = core.pending_warehouse_dispatches(conn)
            self.assertEqual(pending['1']['status'], 'reserved')
            self.assertNotEqual(before, _hash(_guarded_local_sources({'pending_fbo_dispatches': pending})))
        self.seed('1', [(101,6), (102,3)], 4)
        with self.conn() as conn:
            self.assertNotIn('1', core.pending_warehouse_dispatches(conn))
        self.assertEqual(self.service.reconcile('1')['status'], 'debited')
        self.seed('1', [(101,6), (102,3)], 3)
        with self.conn() as conn:
            self.assertNotIn('1', core.pending_warehouse_dispatches(conn))

    def test_warehouse_keeps_contradictory_dispatch_evidence(self):
        from packages.application.warehouse_functional import _awaits_fbo_dispatch
        from packages.application.warehouse_stocks import _normalized_wb_record, _validated_wb_goods

        self.cutover(ids=('1',))
        with self.conn() as conn:
            original = conn.execute(f'SELECT * FROM {core.SUPPLIES} WHERE supply_id=?', ('1',)).fetchone()
            goods = [dict(g, acceptedQuantity=0) for g in json.loads(original['raw_goods_json'])]
            conn.execute(f'UPDATE {core.SUPPLIES} SET raw_goods_json=? WHERE supply_id=?', (json.dumps(goods), '1'))
            def awaits_dispatch():
                row = conn.execute(f'SELECT * FROM {core.SUPPLIES} WHERE supply_id=?', ('1',)).fetchone()
                record = _normalized_wb_record(dict(row))
                return _awaits_fbo_dispatch(record, _validated_wb_goods(record), core.pending_warehouse_dispatches(conn).get('1'))
            self.assertTrue(awaits_dispatch())
            conflicts = [('fact_date', '2026-11-09'), ('status_id', 5)]
            for field in ('raw_list_json', 'raw_detail_json', 'normalized_row_json'):
                for change in ({'factDate': '2026-11-09'}, {'acceptedQuantity': 1}, {'statusID': 6}):
                    header = json.loads(original[field] or '{}')
                    conflicts.append((field, json.dumps({**header, **change})))
            conflicts.append(('raw_goods_json', json.dumps([dict(goods[0], accepted_quantity=1), *goods[1:]])))
            for field, value in conflicts:
                with self.subTest(field=field, value=value):
                    conn.execute('SAVEPOINT observation')
                    conn.execute(f'UPDATE {core.SUPPLIES} SET {field}=? WHERE supply_id=?', (value, '1'))
                    self.assertFalse(awaits_dispatch())
                    conn.execute('ROLLBACK TO observation')
                    conn.execute('RELEASE observation')

    def test_both_legacy_reserves_first_source_shortage_releases_unscoped_only(self):
        for sid,goods in [('1',[(101,6),(102,3)]),('2',[(101,5),(102,1)])]:
            self.runtime.create_ff_stock_reservation_operation(operation_id='legacy'+sid,source_key='legacy'+sid,supply_id=sid,supply_revision='legacy',operation_type='reserve',created_at=NOW,diagnostics={},lines=[dict(nm_id=nm,quantity_delta=q) for nm,q in goods],expected_current={})
        self.cutover()
        self.assertEqual(sum(r['quantity'] for r in self.runtime.list_ff_stock_reservations()),15)
        self.assign('1');result=self.assign('2')['fbo_lifecycle']
        self.assertEqual((result['status'],result['reserved_qty'],result['legacy_reserved_qty']),('shortage',0,0))
        self.assertEqual(self.runtime.list_ff_stock_reservations(supply_id='2'),[])
        self.assertEqual(self.service.detail('2')['origin']['facility_id'],'facility-a')
        with self.conn() as conn:self.assertEqual(core.reservation_summary(conn,'facility-a')['quantity'],9)
        self.assertEqual(self.balance(),(10,Decimal(100)))
        self.assertEqual(len(self.service.notifications()['items']),1)

    def test_competing_reservation_and_failed_source_change(self):
        self.cutover();self.assign('1')
        second=self.assign('2')['fbo_lifecycle']
        self.assertEqual(second['status'],'shortage');self.assertEqual(second['reserved_qty'],0)
        self.assertEqual(second['shortages'],[dict(nm_id=101,required=5,available=4,missing=1)])
        with self.assertRaises(FfWbSupplyOriginError):self.assign('1','facility-b')
        state=self.service.detail('1');self.assertEqual(state['origin']['facility_id'],'facility-a');self.assertEqual(state['reserved_qty'],9)
        # FBS availability never covers a deficient selected FBO SKU.
        self.seed('2',[(102,6)]);self.assertEqual(self.service.reconcile('2')['status'],'shortage')
        self.assertEqual(self.balance(nm=102,pool='FBS'),(100,Decimal(500)))

    def test_dispatch_single_exact_source_cost_and_old_status(self):
        self.seed('1',[(101,6)]);self.cutover();self.assign('1','facility-b')
        self.seed('1',[(101,6)],6)
        result=self.service.reconcile('1');self.assertEqual(result['status'],'debited')
        self.assertEqual(self.balance('facility-b'),(14,Decimal(700)))
        self.assertEqual(self.balance(),(10,Decimal(100)))
        self.assertEqual(result['frozen_costs'][0]['wac_rub'],'50')
        self.assertEqual(self.runtime.list_ff_stock_reservations(supply_id='1'),[])
        self.service.reconcile('1');self.seed('1',[(101,6)],3);self.service.reconcile('1')
        with self.conn() as conn:
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {core.AGGREGATE} WHERE source_key='wb_supply_debit:supply:1'").fetchone()[0],1)
            self.assertEqual(conn.execute(f'SELECT COUNT(*) FROM {core.OPERATIONS_TABLE} WHERE operation_id=?',(result['operation_id'],)).fetchone()[0],1)
        self.assertEqual(self.service.detail('1')['reserved_qty'],0)
        with self.assertRaises(FfWbSupplyOriginError):self.assign('1')
        self.seed('1',[(101,7)],5);self.assertEqual(self.service.reconcile('1')['status'],'needs_correction')
        self.assertEqual(self.balance('facility-b'),(14,Decimal(700)))

    def test_missed_gate_and_cancellation(self):
        self.seed('1',[(101,6)],4);self.cutover()
        self.assertEqual(self.service.reconcile('1')['status'],'missing_source')
        self.assertTrue(self.origins.assignment_detail('1')['policy']['creates_pool_movement'])
        self.assertEqual(self.assign('1')['fbo_lifecycle']['status'],'debited')
        self.seed('1',[(101,6)],5,is_cancelled=True)
        self.assertEqual(self.service.reconcile('1')['reason'],'cancelled_after_debit')
        self.seed('2',[(101,2)],3);self.assign('2')
        self.seed('2',[(101,2)],2,is_cancelled=True)
        self.assertEqual(self.service.reconcile('2')['status'],'cancelled')
        self.assertEqual(self.runtime.list_ff_stock_reservations(supply_id='2'),[])

    def test_atomic_fault_rolls_back_both_ledgers_and_reservation(self):
        self.cutover();self.assign('1');self.seed('1',[(101,6),(102,3)],6)
        original=core._replace_reservation
        def fail(conn,state,desired,now):
            if not desired:raise RuntimeError('fault after physical insert')
            return original(conn,state,desired,now)
        with patch.object(core,'_replace_reservation',side_effect=fail):
            with self.assertRaises(RuntimeError):self.service.reconcile('1')
        self.assertEqual(self.balance(),(10,Decimal(100)))
        self.assertIsNone(self.runtime.load_ff_stock_operation_by_source_key('wb_supply_debit:supply:1'))
        self.assertEqual(sum(r['quantity'] for r in self.runtime.list_ff_stock_reservations(supply_id='1')),9)
        self.assertEqual(self.service.reconcile('1')['status'],'debited')

    def test_concurrent_duplicate_dispatch(self):
        self.cutover();self.assign('1');self.seed('1',[(101,6),(102,3)],6)
        with ThreadPoolExecutor(max_workers=2) as workers:results=list(workers.map(lambda _:self.service.reconcile('1'),range(2)))
        self.assertEqual({r['status'] for r in results},{'debited'})
        self.assertEqual(self.balance(),(4,Decimal(40)))

    def test_existing_debit_adopted_and_cutover_drift_rejected(self):
        self.runtime.create_ff_stock_operation(operation_id='old',operation_type='auto_writeoff',source_type='wb_supply',source_key='wb_supply_debit:1',source_object_id='1',created_at=NOW,lines=[dict(nm_id=101,quantity_delta=-6)])
        plan=self.service.migration_preview(supply_ids=['1','2'],cutoff_at=NOW)
        self.seed('2',[(101,4)])
        with self.assertRaisesRegex(ValueError,'migration_source_changed'):self.service.migration_apply(plan,actor='fixture')
        self.cutover();self.assertEqual(self.service.detail('1')['status'],'debited')
        self.service.reconcile('1');self.assertEqual(self.balance(),(10,Decimal(100)))

    def test_changed_composition_and_successful_source_swap(self):
        self.seed('1',[(101,6)]);self.cutover();self.assign('1')
        self.seed('1',[(101,4)]);self.assertEqual(self.service.reconcile('1')['reserved_qty'],4)
        swapped=self.assign('1','facility-b')['fbo_lifecycle']
        self.assertEqual(swapped['reservation_origin']['facility_id'],'facility-b')
        self.assertEqual(swapped['reserved_qty'],4)
        self.assertEqual(self.balance(),(10,Decimal(100)))
        self.assertEqual(sum(r['quantity'] for r in self.runtime.list_ff_stock_reservations(supply_id='1')),4)

    def test_new_source_cutoff_and_historical_exclusion(self):
        self.cutover();self.seed('3',[(101,1)],5)
        self.assertEqual(self.service.reconcile('3')['status'],'out_of_scope')
        with self.conn() as conn:
            row=conn.execute('SELECT normalized_row_json FROM sheet_vitrina_v1_wb_supplies WHERE supply_id=\'3\'').fetchone()
            record=json.loads(row[0]);record['source_created_at']='2026-11-10T00:00:00Z'
            conn.execute('UPDATE sheet_vitrina_v1_wb_supplies SET normalized_row_json=? WHERE supply_id=\'3\'',(json.dumps(record),))
        self.assertEqual(self.service.reconcile('3')['status'],'missing_source')
        self.assertEqual(self.assign('3')['fbo_lifecycle']['status'],'debited')
        from packages.application.fbo_dispatch_cost_source import capture_documents
        with self.conn() as conn:
            docs=capture_documents(conn)
        self.assertEqual(len(docs),1);self.assertEqual(docs[0]['cost_document']['lines'][0]['capital_delta_rub'],'-10')

    def test_get_keeps_replenished_and_changed_composition_pending(self):
        self.cutover();self.assign('1');self.assign('2')
        self.seed('1',[(101,6),(102,3)],2,is_cancelled=True);self.service.reconcile('1')
        state=self.service.detail('2')
        self.assertEqual((state['status'],state['reserved_qty']),('reservation_pending',0))
        self.assertEqual(self.runtime.list_ff_stock_reservations(supply_id='2'),[])
        with self.conn() as conn:
            self.assertEqual(core.reservation_summary(conn,'facility-a')['quantity'],0)
        self.assertIn('2',[item['supply_id'] for item in self.service.notifications()['items']])
        self.assertEqual(self.assign('2')['fbo_lifecycle']['status'],'reserved')
        self.seed('2',[(101,4),(102,1)])
        state=self.service.detail('2')
        self.assertEqual((state['status'],state['reserved_qty']),('reservation_pending',6))
        self.assertEqual(self.service.reconcile('2')['reserved_qty'],5)

    def test_durable_baseline_and_dateless_new_shipping_source(self):
        self.seed('3',[(101,1)],3)
        plan=self.cutover()
        self.assertEqual(len(plan['cache_baseline']),3)
        self.assertEqual(self.service.detail('3')['status'],'out_of_scope')
        for sid,status in [('4',3),('5',4),('6',5)]:
            self.seed(sid,[(101,1)],status)
            with self.conn() as conn:
                row=conn.execute('SELECT normalized_row_json FROM sheet_vitrina_v1_wb_supplies WHERE supply_id=?',(sid,)).fetchone()
                normalized=json.loads(row[0]);normalized.pop('source_created_at');normalized['supply_date']='2026-11-08'
                conn.execute('UPDATE sheet_vitrina_v1_wb_supplies SET normalized_row_json=? WHERE supply_id=?',(json.dumps(normalized),sid))
        self.assertEqual(self.service.reconcile('4')['status'],'missing_source')
        self.assertEqual(self.service.detail('5')['status'],'out_of_scope')
        self.assertEqual(self.service.detail('6')['status'],'out_of_scope')
        # A later accepted observation of an admitted source remains scoped.
        with self.conn() as conn:conn.execute('UPDATE sheet_vitrina_v1_wb_supplies SET status_id=5 WHERE supply_id=\'4\'')
        self.assertEqual(self.service.detail('4')['status'],'missing_source')

    def test_raw_creation_precedes_planned_date_and_baseline_drift(self):
        plan=self.service.migration_preview(supply_ids=['1','2'],cutoff_at=NOW)
        self.seed('9',[(101,1)],3)
        with self.assertRaisesRegex(ValueError,'migration_cache_baseline_changed'):
            self.service.migration_apply(plan,actor='fixture')
        self.cutover();self.seed('4',[(101,1)],3)
        with self.conn() as conn:
            normalized=json.loads(conn.execute('SELECT normalized_row_json FROM sheet_vitrina_v1_wb_supplies WHERE supply_id=\'4\'').fetchone()[0])
            normalized.pop('source_created_at');normalized['supply_date']='2026-11-08'
            conn.execute('UPDATE sheet_vitrina_v1_wb_supplies SET normalized_row_json=?,raw_list_json=? WHERE supply_id=\'4\'',(json.dumps(normalized),json.dumps(dict(createDate='2026-11-10T00:00:00Z'))))
        self.assertEqual(self.service.reconcile('4')['status'],'missing_source')

    def test_notification_scope_matches_full_walk_without_evaluating_baseline(self):
        for key in range(30, 50):
            self.seed(str(key), [(101, 1)], 5)
        self.cutover()
        self.seed("51", [(101, 1)], 3)
        with self.service._connect(readonly=True) as conn:
            before = [r[0] for r in conn.execute(f"SELECT cache_key FROM {core.CURRENT} ORDER BY cache_key")]
            before.extend(r[0] for r in conn.execute(f"SELECT cache_key FROM {core.SUPPLIES} WHERE status_id IN (3,4,5,6)") if r[0] not in before)
        with patch.object(core, "_notification_refs", return_value=before):
            expected = self.service.notifications()
        with patch.object(core, "evaluate_owned", wraps=core.evaluate_owned) as evaluate:
            self.assertEqual(self.service.notifications(), expected)
            self.assertEqual(evaluate.call_count, 3)
        self.assertEqual(set(r['supply_id'] for r in expected['items']), {"1", "2", "51"})

    def test_first_import_after_cutover_does_not_hide_shipping_permitted_work(self):
        self.cutover()
        # Source existed before activation but was not in the last imported
        # cache. The first observation must request a source without debiting.
        self.seed('11', [(101, 1)], 3)
        self.assertEqual(self.service.reconcile('11')['status'], 'missing_source')
        self.assertEqual(self.balance(), (10, Decimal(100)))
        self.assertIn('11', [row['supply_id'] for row in self.service.notifications()['items']])
        self.assertEqual(self.assign('11')['fbo_lifecycle']['status'], 'reserved')
        self.seed('11', [(101, 1)], 6)
        self.assertEqual(self.service.reconcile('11')['status'], 'debited')
        self.assertEqual(self.balance(), (9, Decimal(90)))
        self.seed('12', [(101, 1)], 5)
        self.assertEqual(self.service.reconcile('12')['status'], 'out_of_scope')

    def test_same_source_retry_has_durable_request_identity(self):
        self.cutover();self.assign('1');self.assign('2')
        self.seed('1',[(101,6),(102,3)],2,is_cancelled=True);self.service.reconcile('1')
        result=self.assign('2',request='retry-durable-0001')
        self.assertEqual(result['fbo_lifecycle']['status'],'reserved')
        detail=self.origins.assignment_detail('2')
        self.assertEqual(detail['current_assignment']['request_id'],'retry-durable-0001')

class UnpostedWarehouseTests(unittest.TestCase):
    """Exercise actual assignment, warehouse plan, guarded apply and readback."""

    def fixture(self, status):
        from apps.warehouse_wb_initial_valuation_smoke import seed, DAY, NOW as stamp
        from packages.application import fbo_forward_costs, warehouse_functional as wh
        from packages.application.wb_supplies import _normalize_supply_row
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(root.name))
        block = wh.WarehouseFunctionalBlock(runtime=runtime, timestamp_factory=lambda: DAY+'T09:00:00Z')
        seed(block)
        block.timestamp_factory = lambda: stamp
        _seed_nomenclature(runtime, [104, 200, 201])
        _enable_fixture_writer(runtime.db_path, Clock())
        fact = DAY + 'T09:30:00Z'
        head = dict(statusID=status, factDate=fact, supplyID=11, updatedDate=stamp)
        goods = [dict(nmID=n, quantity=q, acceptedQuantity=0) for n, q in [(104, 5), (200, 10)]]
        row = _normalize_supply_row(raw_list=head,
            raw_detail=dict(head, quantity=15, acceptedQuantity=0, unloadingQuantity=0),
            raw_goods=goods, raw_package=None, warehouse_by_id={}, synced_at=stamp, warnings=[])
        row.update(cache_key='supply:11', last_list_synced_at=stamp, last_enriched_at=stamp, enrichment_status='ok')
        runtime.save_wb_supply_rows(rows=[row], warehouses=[], synced_at=stamp)
        with sqlite3.connect(runtime.db_path) as conn:
            conn.row_factory = sqlite3.Row
            core.ensure_schema(conn)
            fbo_forward_costs.ensure_schema(conn)
            conn.execute(f'INSERT INTO {fbo_forward_costs.CONFIG} VALUES(1,?)', (stamp,))
            conn.execute(f"INSERT INTO {core.CONFIG} VALUES(1,?,'fixture','fixture',?)", (stamp, stamp))
            normalized = core._record(conn, '11')['normalized']
            core._save(conn, dict(cache_key='supply:11', supply_id='11', supply=normalized,
                                  status='missing_source', operation_id=''), stamp)
            self.assertEqual(core.unposted_warehouse_shortages(conn), {})
        origins = FfWbSupplyOriginAssignments(db_path=runtime.db_path, timestamp_factory=lambda: stamp)
        assignment = origins.assign_origin('11', dict(request_id='fixture-shipped-supply',
            facility_id='facility-b', expected_assignment_id=''), actor='fixture')
        self.assertEqual(assignment['fbo_lifecycle']['status'], 'shortage')
        return block

    def test_addressed_shortage_stays_visible_without_transit_or_debit(self):
        from apps.warehouse_wb_initial_valuation_smoke import payload
        for status in (6, 4):
            with self.subTest(status=status):
                block = self.fixture(status)
                service = core.FboSupplyLifecycle(db_path=block.runtime.db_path)
                before = service.notifications()['items']
                self.assertEqual([(s['supply_id'], s['status']) for s in before], [('11', 'shortage')])
                plan = block._build_plan(kind='hourly_wb_sync', wb_payload=payload())
                pending, = plan['source_watermarks']['wb_valuation']['pending_ff_dispatches']
                self.assertEqual((pending['quantity'], pending['composition'], pending['facility_id']),
                                 (15, {'104': 5, '200': 10}, 'facility-b'))
                self.assertEqual((plan['new_events'], plan['movement_documents']), ([], []))
                result = block.apply_plan(plan, confirm_fingerprint=plan['plan_fingerprint'])
                self.assertEqual(result['wb_valuation']['pending_ff_dispatches'], [pending])
                self.assertEqual({(b['warehouse_key'], b['nm_id']): int(b['quantity']) for b in result['balances']},
                                 {('wb', 104): 1, ('wb', 200): 2, ('wb', 201): 1})
                self.assertEqual(service.notifications()['items'], before)
                self.assertEqual((before[0]['reserved_qty'], before[0]['operation_id']), (0, ''))
                self.assertEqual(block.runtime.list_ff_stock_reservations(supply_id='11'), [])
                self.assertEqual(block.runtime.delete_wb_supply_records(['11']), 1)
                with self.assertRaisesRegex(ValueError, 'missing WB supply with an open FBO shortage'):
                    block._build_plan(kind='hourly_wb_sync', wb_payload=payload())

    def final_shortage(self, block=None, *, contradictory=False, updated=None):
        from apps.warehouse_wb_initial_valuation_smoke import DAY, NOW
        from packages.application.wb_supplies import _normalize_supply_row
        block = block or self.fixture(4)
        stamp = updated or NOW
        head = dict(statusID=5, factDate=DAY+'T09:30:00Z', supplyID=11, updatedDate=stamp)
        goods = [dict(nmID=n, quantity=q, acceptedQuantity=a, readyForSaleQuantity=a, unloadingQuantity=0)
                 for n, q, a in [(104, 5, 5), (200, 10, 9)]]
        if contradictory:
            goods[1]['acceptedQuantity'] = 10
        row = _normalize_supply_row(raw_list=head, raw_goods=goods, raw_package=None,
            raw_detail=dict(head, quantity=15, acceptedQuantity=14, readyForSaleQuantity=14, unloadingQuantity=0),
            warehouse_by_id={}, synced_at=stamp, warnings=[])
        row.update(cache_key='supply:11', last_list_synced_at=stamp, last_enriched_at=stamp, enrichment_status='ok')
        block.runtime.save_wb_supply_rows(rows=[row], warehouses=[], synced_at=stamp)
        service = core.FboSupplyLifecycle(db_path=block.runtime.db_path, timestamp_factory=lambda: stamp)
        self.assertEqual(service.reconcile('11')['status'], 'shortage')
        return block

    def test_final_shortage_records_only_the_unpriced_difference_and_replays(self):
        from apps.warehouse_wb_initial_valuation_smoke import payload, DAY, WarehouseFunctionalError
        from packages.application import warehouse_functional as wh
        block = self.final_shortage()
        for replay in range(2):
            if replay:
                self.final_shortage(block, updated=DAY+'T10:01:00Z')
            plan = block._build_plan(kind='hourly_wb_sync', wb_payload=payload())
            self.assertFalse(plan['new_events'])
            pending, = plan['source_watermarks']['wb_valuation']['pending_ff_dispatches']
            self.assertEqual(pending['accepted_by_nm'], {'104': 5, '200': 9})
            result = block.apply_plan(plan, confirm_fingerprint=plan['plan_fingerprint'])
            balances = {(r['warehouse_key'], r['nm_id']): r for r in result['balances']}
            self.assertEqual(int(balances[wh.STAGE_WB, 200]['quantity']), 2)
            self.assertFalse(any(stage == wh.STAGE_FF_TO_WB for stage, _ in balances))
            line = balances[wh.STAGE_DISCREPANCY, 200]
            self.assertEqual((line['quantity'], line['wac_rub'], line['capital_rub']), ('1', None, None))
            summary = plan['summaries'][wh.STAGE_DISCREPANCY]
            self.assertFalse(summary['valuation_complete'])
            self.assertIsNone(summary['capital_rub'])
            with sqlite3.connect(block.runtime.db_path) as conn:
                conn.row_factory = sqlite3.Row
                doc, = conn.execute("SELECT * FROM sheet_vitrina_v1_warehouse_functional_documents "
                                    "WHERE document_type='wb_final_acceptance_discrepancy'")
                self.assertIsNone(wh._document_public(doc)['capital_rub'])
                self.assertFalse(core.evaluate_owned(conn, core._record(conn, '11'))['operation_id'])
            documents = block.warehouse_documents_page(wh.STAGE_DISCREPANCY)['documents']
            current = [item for item in documents if int(item['quantity']) > 0]
            self.assertEqual(sum(item['document_type']=='wb_final_acceptance_discrepancy' for item in current), 1)
            self.assertTrue(any(item['document_type']=='warehouse_sync' for item in current))
            for item in current:
                for key in ('capital_rub', 'total_capital_rub', 'total_cost_rub'):
                    self.assertIsNone(item[key])
                self.assertEqual(item['status_label'], 'Стоимость не подтверждена')
                detail = block.warehouse_document_detail(wh.STAGE_DISCREPANCY, item['document_id'])['document']
                self.assertIsNone(detail['capital_rub'])
                self.assertEqual(detail['known_capital_rub'], '0')
                line, = detail['lines']
                self.assertIsNone(line['capital_rub'])
                self.assertIsNone(line['average_unit_cost_rub'])
        self.final_shortage(block, updated=DAY+'T10:02:00Z', contradictory=True)
        with self.assertRaisesRegex(WarehouseFunctionalError, 'unconfirmed change to pending FF discrepancy'):
            block._build_plan(kind='hourly_wb_sync', wb_payload=payload())
        with sqlite3.connect(block.runtime.db_path) as conn:
            active, = conn.execute('SELECT version_id FROM sheet_vitrina_v1_warehouse_functional_active').fetchone()
            self.assertEqual(active, result['active_version']['version_id'])

    def test_only_exact_final_deficit_can_be_unpriced(self):
        from apps.warehouse_wb_initial_valuation_smoke import payload, WarehouseFunctionalError, WarehouseLine
        from packages.application import warehouse_functional as wh
        block = self.final_shortage()
        plan = block._build_plan(kind='hourly_wb_sync', wb_payload=payload())
        pending = plan['source_watermarks']['wb_valuation']['pending_ff_dispatches']
        mixed = WarehouseLine(wh.STAGE_DISCREPANCY, 200, Decimal(8), Decimal(70), Decimal(7),
                              'pooled_discrepancy_cost_unavailable', {})
        self.assertTrue(wh._verified_pending_discrepancy(mixed, pending))
        self.assertFalse(wh._verified_pending_discrepancy(mixed, []))
        self.assertFalse(wh._verified_pending_discrepancy(mixed, pending * 2))
        self.assertEqual(wh._summaries([mixed])[wh.STAGE_DISCREPANCY]['known_capital_rub'], '70')
        with sqlite3.connect(block.runtime.db_path) as conn:
            conn.row_factory = sqlite3.Row
            for path, value in [('$.acceptedQuantity', 13), ('$.readyForSaleQuantity', 12),
                                ('$.depersonalizedQuantity', 1), ('$.unloadingQuantity', 1)]:
                conn.execute(f"UPDATE {core.SUPPLIES} SET raw_detail_json=json_set(raw_detail_json,?,?)", (path, value))
                self.assertEqual(core.unposted_warehouse_shortages(conn), {})
                conn.rollback()
            for path, value in [('$[1].acceptedQuantity', None), ('$[1].acceptedQuantity', 10),
                                ('$[0].quantity', 4), ('$[0].acceptedQuantity', 6)]:
                conn.execute(f"UPDATE {core.SUPPLIES} SET raw_goods_json=json_set(raw_goods_json,?,?)", (path, value))
                self.assertEqual(core.unposted_warehouse_shortages(conn), {})
                conn.rollback()
            conn.execute(f"UPDATE {core.SUPPLIES} SET raw_detail_json=json_set(raw_detail_json,'$.readyForSaleQuantity',0)")
        with self.assertRaisesRegex(WarehouseFunctionalError, 'local sources drifted'):
            block.apply_plan(plan, confirm_fingerprint=plan['plan_fingerprint'])
        with self.assertRaisesRegex(WarehouseFunctionalError, 'positive cost coverage'):
            block._build_plan(kind='hourly_wb_sync', wb_payload=payload())

    def test_prior_transit_or_pricing_cannot_disappear(self):
        from apps.warehouse_wb_initial_valuation_smoke import payload, WarehouseFunctionalError, WarehouseLine
        from packages.application import warehouse_functional as wh
        block = self.fixture(4)
        for prior in (
                patch.object(block, '_active_lines', return_value={
                    ('ff_to_wb', 104): WarehouseLine('ff_to_wb', 104, Decimal(5), Decimal(50), Decimal(5),
                                                   'fixture', {'source_records': [{'supply_id': '11'}]})}),
                patch.object(block, '_accepted_event_totals', return_value={('11:999', 999): {'quantity': 1}}),
                patch.object(wh, 'replay_ff_cost_pools', return_value=({}, {('11', 104): Decimal(10)}))):
            with prior, self.assertRaisesRegex(WarehouseFunctionalError, 'conflicting FF shortage'):
                block._build_plan(kind='hourly_wb_sync', wb_payload=payload())
        from packages.application import warehouse_wb_receipt_cost as costs
        for nm, accepted, weight in [('104', 5, '0'), ('999', 1, '0.25'), ('999', 0, '1')]:
            register = {nm: {'lots': {'11': {'accepted': accepted, 'weight': weight}}}}
            with patch.object(costs, '_base', return_value=('active', register)), \
                    self.assertRaisesRegex(WarehouseFunctionalError, 'prior WB receipt'):
                block._build_plan(kind='hourly_wb_sync', wb_payload=payload())

    def test_missing_acceptance_or_changed_evidence_cannot_use_the_plan(self):
        from apps.warehouse_wb_initial_valuation_smoke import payload, WarehouseFunctionalError
        block = self.fixture(4)
        plan = block._build_plan(kind='hourly_wb_sync', wb_payload=payload())
        with sqlite3.connect(block.runtime.db_path) as conn:
            conn.row_factory = sqlite3.Row
            for column, path, value in [('raw_list_json', '$.statusID', 5),
                    ('raw_list_json', '$.quantity', 999), ('raw_list_json', '$.packedQuantity', 99),
                    ('raw_detail_json', '$.updatedDate', '2026-10-08T09:59:59Z'),
                    ('raw_detail_json', '$.acceptedQuantity', None), ('raw_detail_json', '$.quantity', 99),
                    ('raw_goods_json', '$[1].acceptedQuantity', None), ('raw_goods_json', '$[0].acceptedQuantity', 1)]:
                with self.subTest(column=column, path=path):
                    conn.execute(f'UPDATE {core.SUPPLIES} SET {column}=json_set({column},?,?)', (path, value))
                    self.assertEqual(core.unposted_warehouse_shortages(conn), {})
                    conn.rollback()
            conn.execute(f"""UPDATE {core.SUPPLIES} SET raw_detail_json=
                         json_set(raw_detail_json,'$.acceptedQuantity',json('false'))""")
            self.assertEqual(core.unposted_warehouse_shortages(conn), {})
            conn.rollback()
            conn.execute(f"UPDATE {core.SUPPLIES} SET raw_detail_json=json_set(raw_detail_json,'$.acceptedQuantity',1)")
        with self.assertRaisesRegex(WarehouseFunctionalError, 'local sources drifted'):
            block.apply_plan(plan, confirm_fingerprint=plan['plan_fingerprint'])
        with self.assertRaisesRegex(WarehouseFunctionalError, 'positive cost coverage'):
            block._build_plan(kind='hourly_wb_sync', wb_payload=payload())


if __name__=='__main__':unittest.main()
