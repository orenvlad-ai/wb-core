#!/usr/bin/env python3
"""LOCAL native posted receipt + persisted six-stage historical editions.

All data are synthetic. Posting, WB source reader, native compact read models
and business projection publisher are real; no runtime or production opens.
"""
from contextlib import closing
from copy import deepcopy
from datetime import datetime
from decimal import Decimal, localcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import sqlite3
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from apps.fbs_accounting_historical_revision_smoke import native_writer_fixture, END
from apps.fbs_accounting_historical_cohort_smoke import posted_requests
from packages.application import fbs_accounting_historical_stages as stages
from packages.application import fbs_accounting_historical_revision as revision
from packages.application import ready_publication as ready
from packages.application.fbs_snapshot_cost import canonical,fingerprint
from packages.application.shared_sku_cost_sources import capture_wb_component, _digest
from packages.application.shared_sku_cost import build_shared_cost_day
from packages.application.fbs_inventory_presentation import FbsInventorySnapshot,RETAINED_STAGES,capture_retained_stages
from packages.application.sheet_vitrina_v1_own_product_capital import own_stage_metric_key
from packages.application.warehouse_functional import ensure_warehouse_functional_schema, _materialize_compact_warehouse_read_models
from packages.application.warehouse_business_projection import ensure_warehouse_business_projection_schema,ensure_functional_version_business_time_schema,_metric_rows
from packages.application.ff_pool_documents import DOCUMENTS_TABLE
from packages.application.fbs_snapshot_cost_sources import capture_current
from packages.application.fbs_accounting_historical_sources import augment_native_requests


def seed_native_version(conn, *, day, version, stamp, live_shipment=None,
                        supplier_fractional_money=False, long_wb_money=False):
    """Persist the complete official WB snapshot and sparse stage projection for one synthetic edition."""
    captured_at = stamp if live_shipment else day + "T11:00:00Z"
    snapshot_key = version if live_shipment else day
    raw=[dict(nmId=1,warehouseId=2,stockCount=500,inWayToClient=0,inWayFromClient=0)]
    items=[dict(nm_id=1,quantity="500",in_way_to_client="0",in_way_from_client="0",wb_contour_quantity="500"),
           dict(nm_id=2,quantity="0",in_way_to_client="0",in_way_from_client="0",wb_contour_quantity="0")]
    watermark=dict(snapshot_id="source:"+snapshot_key,digest=_digest(raw),fetched_at=stamp,pagination_complete=True,raw_row_count=1,requested_count=2)
    conn.execute("INSERT INTO sheet_vitrina_v1_warehouse_functional_versions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 (version,"warehouse_functional_cutover_v1","hourly_wb_sync",stamp,"good",fingerprint(version),fingerprint(raw),canonical(dict(wb_snapshot=watermark,captured_at=captured_at)),stamp,day,stamp))
    conn.execute("INSERT INTO sheet_vitrina_v1_warehouse_wb_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 ("snapshot:"+snapshot_key,version,stamp,day,"[1,2]",1,1,"[0]",1,_digest(raw),canonical(raw),canonical(items),stamp))
    lines=[]
    def add(stage,q,c,sources,wb="0",nm=1):
        from decimal import Decimal
        row=dict(warehouse_key=stage,nm_id=nm,quantity=q,capital_rub=c,wac_rub=str(Decimal(c)/Decimal(q)) if Decimal(q) else None,cost_covered_quantity=q,
                 quality="saved_native_exact",certified=0,wb_quantity=wb,wb_in_way_to_client="0",wb_in_way_from_client="0",provenance=dict(source_records=sources))
        lines.append(row)
        conn.execute("INSERT INTO sheet_vitrina_v1_warehouse_functional_balances VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (version,stage,nm,q,row["wac_rub"],c,q,row["quality"],0,wb,"0","0",canonical(row["provenance"])))
    add("wb","500","100000.1234567890123456789012345" if long_wb_money else "100000",[dict(source="official_wb_snapshot",snapshot_id=watermark["snapshot_id"],snapshot_date=day,fetched_at=stamp)],wb="500")
    accepted = False
    if live_shipment:
        from packages.application.ff_pool_foundation import BALANCES_TABLE
        # Count the real inventory surplus and any posted guided movement.
        # SKU 2 stays absent here. Only the official WB snapshot proves its zero.
        pools = [dict(row) for row in conn.execute(
            f'''SELECT facility_id,pool,nm_id,quantity,capital_rub FROM {BALANCES_TABLE}
                WHERE nm_id=1 ORDER BY facility_id,pool''')]
        receipt = conn.execute('''SELECT actual_ff_acceptance_date FROM sheet_vitrina_v1_supplier_shipments
                                  WHERE shipment_id=?''', (live_shipment,)).fetchone()[0]
        accepted = bool(receipt and receipt <= day)
    else:
        pools = [dict(facility_id="A", pool="FBS", nm_id=1, quantity="1000", capital_rub="100000"),
                 dict(facility_id="B", pool="FBS", nm_id=1, quantity="1000", capital_rub="200000")]
    add("ff", str(sum(int(row["quantity"]) for row in pools)),
        str(sum(Decimal(row["capital_rub"]) for row in pools)),
        [dict(source="current_facility_pool_exact_projection", business_date=day, locations=pools)])
    selected_money="200000.00000000000000000000002" if supplier_fractional_money else "200000"
    foreign_money="500.00000000000000000000001" if supplier_fractional_money else "500"
    total_money="200500.00000000000000000000003" if supplier_fractional_money else "200500"
    foreign = dict(shipment_id="foreign-shipment", supplier_flow_id="foreign-flow",
                   source_fingerprint="sha256:local-foreign", flow_quantity="10", flow_capital_rub=foreign_money)
    if accepted:
        add("china_to_ff", "10", foreign_money, [foreign])
    else:
        selected = dict(shipment_id=live_shipment or "selected-shipment", supplier_flow_id="selected-flow",
                        source_fingerprint="sha256:local-selected", flow_quantity="1000", flow_capital_rub=selected_money)
        add("china_to_ff", "1010", total_money, [selected, foreign])
    _materialize_compact_warehouse_read_models(conn,version_id=version,plan=dict(lines=lines),created_at=stamp,effective_at=stamp,business_effective_date=day)
    from packages.application.warehouse_business_projection import publish_functional_version_business_projection
    publish_functional_version_business_projection(conn,published_version_id=version,business_effective_date=day,published_at=stamp,source_revision=fingerprint(['LOCAL original native edition',day]))


def native_stages_fixture(db, *, end=END,service_receipt=False,advancing_receipt_clock=False,confirmation_actor=None,supplier_fractional_money=False,saved_last=None,quantity_overrides_by_day=None,long_wb_money=False):
    book,cap,receipt,_=native_writer_fixture(db,end=end,receipt_source_type=None if service_receipt else "china_acceptance_form",receipt_source_id="selected-shipment",service_receipt=service_receipt,
        advancing_receipt_clock=advancing_receipt_clock,confirmation_actor=confirmation_actor)
    saved_dates=sorted(book["state"]["periods"])
    days=[*saved_dates,end]
    with closing(sqlite3.connect(db)) as conn,conn:
        conn.row_factory=sqlite3.Row
        # Guided posting already upgraded the minimal stock tables. Retain its
        # real version, WB snapshot and read models alongside the archived ones.
        if not service_receipt:
            for name in ("functional_versions","functional_balances","functional_active","business_projection_current_rows"):
                conn.execute("DROP TABLE IF EXISTS sheet_vitrina_v1_warehouse_"+name)
        ensure_warehouse_functional_schema(conn);ensure_warehouse_business_projection_schema(conn);ensure_functional_version_business_time_schema(conn)
        posted_requests(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS registry_upload_current_state(slot,bundle_version,activated_at)")
        identity_columns={r[1] for r in conn.execute("PRAGMA table_info(sheet_vitrina_v1_nomenclature_items)")}
        for column in ("our_sku","vendor_code","nomenclature_name","wb_title","barcode"):
            if column not in identity_columns:
                conn.execute("ALTER TABLE sheet_vitrina_v1_nomenclature_items ADD COLUMN "+column+" TEXT DEFAULT ''")
        for day in days:
            # The following full hourly synchronization observes the receipt
            # already posted at noon. Its source frontier must include it.
            synced = service_receipt and day == end
            stamp = day + ("T13:00:00Z" if synced else "T12:00:00Z")
            seed_native_version(conn, day=day, version="native-saved:"+day, stamp=stamp,
                                live_shipment="selected-shipment" if synced else None,
                                supplier_fractional_money=supplier_fractional_money, long_wb_money=long_wb_money)
        current_version = "native-saved:" + end
        if service_receipt:
            conn.execute("""UPDATE sheet_vitrina_v1_warehouse_functional_active
                            SET version_id=?,updated_at=? WHERE slot=1""", (current_version, stamp))
            conn.execute("""UPDATE sheet_vitrina_v1_warehouse_wb_sync_status
                            SET active_version_id=?,last_attempt_at=?,last_success_at=?,updated_at=? WHERE slot=1""",
                         (current_version, stamp, stamp, stamp))
        else:
            conn.execute("INSERT INTO sheet_vitrina_v1_warehouse_functional_active VALUES(1,?,?)", (current_version, stamp))
    # Explicit LOCAL archived complete official generations. The real stock
    # reader constructs each dated quantity operand; no missing source becomes
    # zero and the pure planner fixture's simplified snapshots are not reused.
    quantities={}
    with closing(sqlite3.connect(db)) as stock_conn:
        stock_conn.row_factory=sqlite3.Row
        generation=dict(stock_conn.execute('SELECT * FROM sheet_vitrina_v1_wb_fbs_warehouse_registry_runs LIMIT 1').fetchone())
        runs=[dict(r) for r in stock_conn.execute('SELECT * FROM sheet_vitrina_v1_wb_fbs_stock_snapshot_runs')]
        stock_rows=[dict(r) for r in stock_conn.execute('SELECT * FROM sheet_vitrina_v1_wb_fbs_stock_snapshot_rows')]
        for sequence,day in enumerate(days,2):
            g={**generation,'run_id':'history-generation:'+day,'run_sequence':sequence,'started_at':day+'T13:55:00Z','completed_at':day+'T13:56:00Z'}
            prepared=[]
            catalog=json.loads(g['catalog_scope_json'])
            warehouses={w['seller_warehouse_id']:w['facility_id'] for w in json.loads(g['warehouse_scope_json'])['warehouses']}
            for old in runs:
                row={**old,'run_id':'history-stock:'+day+':'+old['run_id'],'registry_run_id':g['run_id'],'snapshot_at':day+'T13:55:00Z'}
                lines=[];returned=[]
                for item in stock_rows:
                    if item['run_id']!=old['run_id']:continue
                    line={**item,'run_id':row['run_id']}
                    quantity=(quantity_overrides_by_day or {}).get(day,{}).get((warehouses[old['seller_warehouse_id']],line['nm_id']))
                    if quantity is not None:
                        assert type(quantity) is int and quantity>=0
                        line.update(amount=quantity,provenance='explicit_wb_row')
                    evidence={key:line[key] for key in ('chrt_id','nm_id','amount','provenance')}
                    evidence['seller_warehouse_id']=row['seller_warehouse_id']
                    evidence['evidence_digest']=fingerprint(evidence)
                    if 'evidence_digest' in line:line['evidence_digest']=evidence['evidence_digest']
                    lines.append(line);returned.append(evidence)
                returned.sort(key=lambda r:r['chrt_id'])
                row['source_digest']=fingerprint(dict(requested=[r['chrt_id'] for r in returned],returned=returned,identity_scope=catalog))
                row['explicit_chrt_count']=sum(r['provenance']=='explicit_wb_row' for r in returned)
                row['omitted_zero_count']=sum(r['provenance']=='omitted_requested_zero' for r in returned)
                if 'identity_scope_json' in row:row['identity_scope_json']=canonical(catalog)
                if 'returned_chrt_count' in row:row['returned_chrt_count']=row['explicit_chrt_count']
                prepared.append((row,lines))
            # Synthetic generation identity binds the actual native-format
            # stock digests, including each day's deliberately distinct rows.
            g['generation_digest']=fingerprint([day,generation,[row['source_digest'] for row,_ in prepared]])
            stock_conn.execute('INSERT INTO sheet_vitrina_v1_wb_fbs_warehouse_registry_runs('+','.join(g)+') VALUES('+','.join('?' for _ in g)+')',tuple(g.values()))
            for row,lines in prepared:
                stock_conn.execute('INSERT INTO sheet_vitrina_v1_wb_fbs_stock_snapshot_runs('+','.join(row)+') VALUES('+','.join('?' for _ in row)+')',tuple(row.values()))
                for line in lines:
                    stock_conn.execute('INSERT INTO sheet_vitrina_v1_wb_fbs_stock_snapshot_rows('+','.join(line)+') VALUES('+','.join('?' for _ in line)+')',tuple(line.values()))
            stock_conn.commit();stock_conn.execute('PRAGMA query_only=ON');stock_conn.execute('BEGIN')
            quantities[day]=capture_current(db,now=datetime.fromisoformat(day+'T14:00:00+00:00'),include_baseline=False,connection=stock_conn)['quantity_snapshot']
            stock_conn.rollback();stock_conn.execute('PRAGMA query_only=OFF')
            assert quantities[day]['complete']
    if saved_last is not None:
        book['state']['periods']={d:p for d,p in book['state']['periods'].items() if d<=saved_last}
        book['state']['periods'][saved_last]['status']='open'
        book['state']['periods'][saved_last]['quality']='preliminary'
        for field in revision.BOOK_DAY_FIELDS:
            book[field]={d:v for d,v in book[field].items() if d<=saved_last}
        saved_dates=sorted(book['state']['periods'])
    for day in saved_dates:book['state']['periods'][day]['snapshot']=quantities[day]
    with ready.readonly(db) as conn:
        for day in days:
            wb=capture_wb_component(db,day=day,nm_ids=[1,2],version_id="native-saved:"+day,connection=conn)
            assert wb["complete"],wb
            # Catalog-only SKU2 is absent from sparse native balances and
            # business projection. The real reader retains WB nulls; only the
            # exact complete official snapshot can prove this SKU's zero.
            retained=capture_retained_stages(db,day=day,wb_version_id=wb["version_id"],nm_ids=[1,2],connection=conn)
            assert retained["rows"]["2"]["reason"] == "stage_projection_missing"
            assert retained["rows"]["2"]["stages"]["WB"]["quantity"] is None
            assert retained["rows"]["2"]["stages"]["WB"]["capital_rub"] is None
            if day==end:cap["current_dated_inputs"]=dict(wb_capture=wb,retained_capture=retained)
            elif day in saved_dates:
                book["wb_days"][day]=wb;book["retained_days"][day]=retained
                book["shared_days"][day]=build_shared_cost_day(book["state"],wb,day)
                book["presentations"][day]=FbsInventorySnapshot(fbs_state=book["state"],wb_capture=wb,retained=retained,day=day).payload()
        fresh=capture_current(db,now=datetime.fromisoformat(end+"T14:00:00+00:00"),include_baseline=False,connection=conn)
        fresh["posted_manifest_json_by_id"]={r[0]:r[1] for r in conn.execute(f"SELECT document_id,posted_manifest_json FROM {DOCUMENTS_TABLE}")}
        fresh["current_dated_inputs"]=cap["current_dated_inputs"]
        fresh=augment_native_requests(conn,fresh,document_ids=[receipt])
        if saved_last is not None:
            from packages.application.fbs_accounting_historical_sources import capture_missing_dated_inputs
            capture_missing_dated_inputs(conn,db_path=db,book=book,capture=fresh)
    plan=revision.build_historical_revision_plan(book,fresh,receipt_document_ids=[receipt])
    assert plan["status"]=="ready",plan
    with ready.readonly(db) as conn:
        dated=stages.capture_dated_stages(conn,db_path=db,book=plan["candidate_book"],dates=plan["scope"]["dates"])
    return book,fresh,plan,dated


class NativeHistoricalStages(unittest.TestCase):
    def fixture(self,**kwargs):
        temp=TemporaryDirectory(prefix="historical-native-stages-");self.addCleanup(temp.cleanup)
        self.db=Path(temp.name)/"local.sqlite3"
        return native_stages_fixture(self.db,**kwargs)

    def test_missing_tail_days_rebuilt_from_distinct_archived_official_generations(self):
        book,cap,plan,dated=self.fixture(end='2026-09-12',saved_last='2026-09-09')
        result=stages.build_dated_stage_revision(plan,capture=cap,dated=dated)
        self.assertEqual(sorted(cap['archived_dated_inputs']),['2026-09-10','2026-09-11'])
        for day,extra in cap['archived_dated_inputs'].items():
            self.assertEqual(plan['dated_inputs'][day]['source_role'],'exact_archived_capture')
            self.assertEqual(extra['quantity_snapshot']['id'],'history-generation:'+day)
            self.assertNotEqual(extra['quantity_snapshot']['id'],cap['quantity_snapshot']['id'])
            period=result['candidate_book']['state']['periods'][day]
            self.assertEqual(period['status'],'closed')
            self.assertEqual(period['rows']['A:1']['wac_rub'],'150.00')
            self.assertEqual(period['snapshot'],extra['quantity_snapshot'])
        self.assertEqual(result['candidate_book']['state']['periods']['2026-09-12']['status'],'open')
        self.assertEqual(result['candidate_book']['state']['pending_documents'],[])
        self.assertNotIn('2026-09-10',book['state']['periods'])

    def test_archived_quantities_change_daily_capital_instead_of_reusing_current_stock(self):
        expected={'2026-09-10':(1100,Decimal('365000')),
                  '2026-09-11':(1200,Decimal('380000')),
                  '2026-09-12':(1000,Decimal('350000'))}
        book,cap,plan,dated=self.fixture(end='2026-09-12',saved_last='2026-09-09',
            quantity_overrides_by_day={day:{('A',1):q} for day,(q,_) in expected.items()})
        result=stages.build_dated_stage_revision(plan,capture=cap,dated=dated)
        candidate=result['candidate_book'];digests=set()
        for day,(quantity,capital) in expected.items():
            period=candidate['state']['periods'][day]
            self.assertEqual(Decimal(period['rows']['A:1']['quantity']),quantity)
            self.assertEqual(Decimal(period['rows']['A:1']['wac_rub']),150)
            self.assertEqual(Decimal(candidate['presentations'][day]['rows']['1']['stages']['FF']['capital_rub']),capital)
            self.assertEqual(Decimal(candidate['presentations'][day]['totals']['stages']['FF']['capital_rub']),capital)
            digests.add(period['snapshot']['facility_evidence']['A']['stock_digest'])
        self.assertEqual(len(digests),3)
        self.assertEqual(candidate['state']['pending_documents'],[])

    def test_archived_missing_day_refuses_current_generation_substitution(self):
        from packages.application import fbs_accounting_historical_sources as sources
        book,cap,plan,_=self.fixture(end='2026-09-12',saved_last='2026-09-09')
        with closing(sqlite3.connect(self.db)) as conn,conn:
            conn.execute("UPDATE sheet_vitrina_v1_wb_fbs_warehouse_registry_runs SET complete=0 WHERE run_id='history-generation:2026-09-10'")
        with ready.readonly(self.db) as conn:
            with self.assertRaisesRegex(ValueError,'historical_archived_quantity_missing'):
                sources.capture_missing_dated_inputs(conn,db_path=self.db,book=book,capture=deepcopy(cap))
            with self.assertRaisesRegex(ValueError,'historical_archived_quantity_generation_invalid'):
                sources.capture_missing_dated_inputs(conn,db_path=self.db,book=book,capture=deepcopy(cap),plan=plan)

    def test_archived_stock_run_metadata_bytes_bounded_before_loading_selected_rows(self):
        from unittest.mock import patch
        from packages.application import fbs_accounting_historical_sources as sources
        _,cap,_,_=self.fixture(end='2026-09-12',saved_last='2026-09-09')
        # A valid Unicode payload is below the character limit but above the
        # byte limit. An unrelated current generation must not consume the
        # selected historical generation's budget.
        payload=canonical({'local_test':'я'*5000})
        self.assertLess(len(payload),8192);self.assertGreater(len(payload.encode()),8192)
        with closing(sqlite3.connect(self.db)) as conn,conn:
            conn.execute("ALTER TABLE sheet_vitrina_v1_wb_fbs_stock_snapshot_runs ADD COLUMN identity_scope_json TEXT NOT NULL DEFAULT '{}'")
            conn.execute("UPDATE sheet_vitrina_v1_wb_fbs_stock_snapshot_runs SET identity_scope_json=? WHERE run_id='history-stock:2026-09-12:A'",(payload,))
        with patch.object(sources,'MAX_CAPTURE_BYTES',8192),ready.readonly(self.db) as conn:
            self.assertEqual(sources.archived_quantity_snapshot(conn,day='2026-09-10',observed_at=cap['captured_at']),
                             cap['archived_dated_inputs']['2026-09-10']['quantity_snapshot'])
        with closing(sqlite3.connect(self.db)) as conn,conn:
            conn.execute("UPDATE sheet_vitrina_v1_wb_fbs_stock_snapshot_runs SET identity_scope_json=? WHERE run_id='history-stock:2026-09-10:A'",(payload,))
        statements=[]
        with patch.object(sources,'MAX_CAPTURE_BYTES',8192),ready.readonly(self.db) as conn:
            conn.set_trace_callback(statements.append)
            with self.assertRaisesRegex(ValueError,'historical_archived_quantity_size_limit'):
                sources.archived_quantity_snapshot(conn,day='2026-09-10',observed_at=cap['captured_at'])
        self.assertFalse(any('SELECT * FROM sheet_vitrina_v1_wb_fbs_stock_snapshot_runs' in sql for sql in statements))

    def test_archived_wrong_date_or_missing_wb_never_replaced_with_current_values(self):
        from packages.application import fbs_accounting_historical_sources as sources
        book,cap,plan,_=self.fixture(end='2026-09-12',saved_last='2026-09-09')
        with closing(sqlite3.connect(self.db)) as conn,conn:
            conn.execute("UPDATE sheet_vitrina_v1_wb_fbs_stock_snapshot_runs SET snapshot_at='2026-09-12T13:55:00Z' WHERE registry_run_id='history-generation:2026-09-10'")
        with ready.readonly(self.db) as conn:
            with self.assertRaisesRegex(ValueError,'historical_archived_quantity_date_or_completeness_invalid'):
                sources.capture_missing_dated_inputs(conn,db_path=self.db,book=book,capture=deepcopy(cap),plan=plan)
        with closing(sqlite3.connect(self.db)) as conn,conn:
            conn.execute("UPDATE sheet_vitrina_v1_wb_fbs_stock_snapshot_runs SET snapshot_at='2026-09-10T13:55:00Z' WHERE registry_run_id='history-generation:2026-09-10'")
            conn.execute("UPDATE sheet_vitrina_v1_warehouse_functional_versions SET status='failed' WHERE business_effective_date='2026-09-10'")
        with ready.readonly(self.db) as conn:
            with self.assertRaisesRegex(ValueError,'historical_archived_wb_missing'):
                sources.capture_missing_dated_inputs(conn,db_path=self.db,book=book,capture=deepcopy(cap))

    def test_staging_rereads_archive_operands_and_fences_every_generation(self):
        from packages.application import fbs_accounting_historical_sources as sources
        from packages.application import fbs_accounting_historical_revision_writer as writer
        book,cap,plan,_=self.fixture(end='2026-09-12',saved_last='2026-09-09')
        with ready.readonly(self.db) as conn:
            fresh=writer._capture(conn,self.db,plan,datetime.fromisoformat('2026-09-12T14:00:00+00:00'),book)
            fresh=sources.augment_native_requests(conn,fresh,document_ids=plan['receipt_document_ids'])
            self.assertEqual(revision.validate_historical_revision_plan(plan,book=book,capture=fresh),plan)
        queries=sources.original_source_queries(cap)
        for day in cap['archived_dated_inputs']:
            self.assertEqual(sum(args==('history-generation:'+day,) for _,args in queries),3)
        with closing(sqlite3.connect(self.db)) as conn,conn:
            conn.execute("UPDATE sheet_vitrina_v1_wb_fbs_stock_snapshot_rows SET amount=900 WHERE run_id='history-stock:2026-09-10:A' AND nm_id=1")
        with ready.readonly(self.db) as conn:
            fresh=writer._capture(conn,self.db,plan,datetime.fromisoformat('2026-09-12T14:00:00+00:00'),book)
            fresh=sources.augment_native_requests(conn,fresh,document_ids=plan['receipt_document_ids'])
            with self.assertRaisesRegex(ValueError,'revision_candidate_changed'):
                revision.validate_historical_revision_plan(plan,book=book,capture=fresh)

    def test_guided_receipt_crosses_the_full_sync_frontier_once(self):
        _, cap, plan, dated = self.fixture(service_receipt=True, advancing_receipt_clock=True)
        receipt_id, = plan["receipt_document_ids"]
        result = stages.build_dated_stage_revision(plan, capture=cap, dated=dated)
        before, after = result["editions"][plan["scope"]["date_from"]], result["editions"][END]
        for edition, included, expected in ((before, False, (3000, 500000)), (after, True, (3050, 505000))):
            proof, = edition["full_physical_ff_proof"]
            self.assertEqual((proof["document_id"], proof["already_in_native_frontier"]), (receipt_id, included))
            physical, = [r for r in edition["balances"] if r["warehouse_key"] == "ff"]
            self.assertEqual((int(physical["quantity"]), Decimal(physical["capital_rub"])), expected)
            self.assertEqual(edition["supplier_revision"][0]["removed_quantity"], "0" if included else "1000")
        with ready.readonly(self.db) as conn:
            # The service's intermediate edition is retained alongside both full syncs.
            versions = conn.execute("""SELECT v.version_kind, b.quantity, b.capital_rub
                FROM sheet_vitrina_v1_warehouse_functional_versions v
                JOIN sheet_vitrina_v1_warehouse_functional_balances b USING(version_id)
                WHERE v.business_effective_date=? AND b.warehouse_key='ff' AND b.nm_id=1
                ORDER BY v.published_at""", (END,)).fetchall()
            self.assertEqual([(r[0], int(r[1]), Decimal(r[2])) for r in versions],
                             [("hourly_wb_sync", 2050, 305000), ("fbs_material_revision", 3050, 505000),
                              ("hourly_wb_sync", 3050, 505000)])
        # A conflicting saved location is still fatal, even after a complete sync.
        inconsistent = deepcopy(after["saved"])
        row, = [r for r in inconsistent["balances"] if r["warehouse_key"] == "ff"]
        row["provenance"]["source_records"][0]["locations"][0]["quantity"] = "1"
        with self.assertRaisesRegex(ValueError, "historical_physical_ff_location_conservation_failed"):
            stages._physical_ff_revision(inconsistent, day=END, documents=[])

    def test_recovery_rereads_pinned_archive_after_active_generation_advances(self):
        from packages.application import fbs_accounting_historical_sources as sources
        book,cap,plan,_=self.fixture(end='2026-09-12',saved_last='2026-09-09',service_receipt=True)
        with closing(sqlite3.connect(self.db)) as conn,conn:
            conn.row_factory=sqlite3.Row
            run=dict(conn.execute("SELECT * FROM sheet_vitrina_v1_wb_fbs_warehouse_registry_runs ORDER BY run_sequence DESC LIMIT 1").fetchone())
            run.update(run_id='later-active',run_sequence=1000,started_at='2026-09-13T12:00:00Z',completed_at='2026-09-13T12:01:00Z')
            conn.execute('INSERT INTO sheet_vitrina_v1_wb_fbs_warehouse_registry_runs('+','.join(run)+') VALUES('+','.join('?' for _ in run)+')',tuple(run.values()))
        with ready.readonly(self.db) as conn:
            archived=sources.capture_archived_cohort(conn,plan=plan,original_capture=cap)
            self.assertEqual(revision.validate_historical_revision_plan(plan,book=book,capture=archived),plan)
        with closing(sqlite3.connect(self.db)) as conn,conn:
            # Simulate corruption in this TEMP database beyond native immutable
            # guards; recovery still independently checks the original operand.
            conn.execute('DROP TRIGGER wb_fbs_stock_rows_no_update')
            conn.execute("UPDATE sheet_vitrina_v1_wb_fbs_stock_snapshot_rows SET amount=900 WHERE run_id='history-stock:2026-09-11:A' AND nm_id=1")
        with ready.readonly(self.db) as conn:
            with self.assertRaisesRegex(ValueError,'historical_original_archived_quantity_changed'):
                sources.capture_archived_cohort(conn,plan=plan,original_capture=cap)

    def test_exact_shipment_removed_foreign_source_and_old_versions_unchanged(self):
        book,cap,plan,dated=self.fixture()
        before=deepcopy((book,cap,plan,dated))
        result=stages.build_dated_stage_revision(plan,capture=cap,dated=dated)
        day=plan["scope"]["date_from"]
        transit=result["candidate_book"]["presentations"][day]["rows"]["1"]["stages"]["PRODUCTION_TO_FF"]
        self.assertEqual(Decimal(transit["quantity"]),10);self.assertEqual(Decimal(transit["capital_rub"]),500)
        proof=result["editions"][day]["supplier_revision"][0]
        self.assertEqual(proof["removed_quantity"],"1000");self.assertEqual(proof["removed_capital_rub"],"200000")
        self.assertEqual((book,cap,plan,dated),before)
        with closing(sqlite3.connect(self.db)) as conn,conn:
            conn.row_factory=sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            original=list(conn.execute("SELECT * FROM sheet_vitrina_v1_warehouse_functional_balances ORDER BY version_id,warehouse_key,nm_id"))
            active=conn.execute("SELECT * FROM sheet_vitrina_v1_warehouse_functional_active").fetchall()
            published=stages.publish_dated_stages(conn,manifest=result)
            self.assertEqual(set(published),set(plan["scope"]["dates"]))
            self.assertEqual(conn.execute("SELECT * FROM sheet_vitrina_v1_warehouse_functional_active").fetchall(),active)
            for row in original:self.assertEqual(conn.execute("SELECT * FROM sheet_vitrina_v1_warehouse_functional_balances WHERE version_id=? AND warehouse_key=? AND nm_id=?",tuple(row[:3])).fetchone(),row)
        with ready.readonly(self.db) as conn:
            for day in plan["scope"]["dates"]:
                wb=capture_wb_component(self.db,day=day,nm_ids=[1,2],version_id=result["editions"][day]["version_id"],connection=conn)
                self.assertEqual(wb,result["candidate_book"]["wb_days"][day])

    def test_missing_saved_payload_fail_closed(self):
        book,cap,plan,dated=self.fixture()
        with closing(sqlite3.connect(self.db)) as conn,conn:conn.execute("DELETE FROM sheet_vitrina_v1_warehouse_functional_read_models WHERE warehouse_key='production'")
        with ready.readonly(self.db) as conn:
            with self.assertRaisesRegex(ValueError,"historical_complete_stage_models_missing"):
                stages.capture_dated_stages(conn,db_path=self.db,book=plan["candidate_book"],dates=plan["scope"]["dates"])

    def test_validated_model_proofs_preserve_money_and_exact_source_fence(self):
        from packages.application.operator_supplier_history_candidate import business_image
        _,cap,plan,legacy=self.fixture()
        with ready.readonly(self.db) as conn:
            compact=stages.capture_dated_stages(conn,db_path=self.db,book=plan['candidate_book'],
                dates=plan['scope']['dates'],read_model_mode=stages.READ_MODEL_PROOFS)
        self.assertEqual(compact['query_fence'],legacy['query_fence'])
        for day,saved in compact['dates'].items():
            self.assertEqual(stages.read_model_capture_mode(saved),stages.READ_MODEL_PROOFS)
            self.assertEqual(stages.read_model_capture_mode(legacy['dates'][day]),'payloads')
            for proof,model in zip(saved['read_model_proofs']['rows'],legacy['dates'][day]['read_models']):
                self.assertEqual(proof,{**{k:v for k,v in model.items() if k!='payload_json'},
                    'payload_digest':ready.digest(model['payload_json'])})
            self.assertEqual({k:v for k,v in saved.items() if k!='read_model_proofs'},
                {k:v for k,v in legacy['dates'][day].items() if k!='read_models'})
        before=stages.build_dated_stage_revision(plan,capture=cap,dated=legacy)
        after=stages.build_dated_stage_revision(plan,capture=cap,dated=compact)
        for day in plan['scope']['dates']:
            self.assertEqual(business_image(before['editions'][day]['balances']),
                business_image(after['editions'][day]['balances']))
        # Whitespace changes no parsed model quantity or money. Exact payload
        # authority still changes and must refuse publication/recovery.
        with closing(sqlite3.connect(self.db)) as conn,conn:
            conn.execute("UPDATE sheet_vitrina_v1_warehouse_functional_read_models SET payload_json=payload_json||' ' WHERE warehouse_key='production'")
        with ready.readonly(self.db) as conn:
            with self.assertRaisesRegex(ready.ReadyPublicationConflict,'ready_repair_source_changed'):
                stages.check_query_fence(conn,compact['query_fence'])
            fresh=stages.capture_dated_stages(conn,db_path=self.db,book=plan['candidate_book'],
                dates=plan['scope']['dates'],read_model_mode=stages.READ_MODEL_PROOFS)
        self.assertNotEqual(fresh['source_digest'],compact['source_digest'])

    def test_model_proofs_cross_real_cumulative_limit_without_dropping_operands(self):
        _,_,plan,_=self.fixture(end='2026-09-20')
        padding='x'*(6*1024**2)
        with closing(sqlite3.connect(self.db)) as conn,conn:
            for version,payload in conn.execute("SELECT version_id,payload_json FROM sheet_vitrina_v1_warehouse_functional_read_models WHERE warehouse_key='production'").fetchall():
                value=json.loads(payload);value['local_extra_presentation']=padding
                body=canonical(value)
                conn.execute("UPDATE sheet_vitrina_v1_warehouse_functional_read_models SET payload_json=?,payload_bytes=? WHERE version_id=? AND warehouse_key='production'",(body,len(body.encode()),version))
        with ready.readonly(self.db) as conn:
            with self.assertRaisesRegex(ValueError,'historical_dated_stage_byte_limit'):
                stages.capture_dated_stages(conn,db_path=self.db,book=plan['candidate_book'],dates=plan['scope']['dates'])
            compact=stages.capture_dated_stages(conn,db_path=self.db,book=plan['candidate_book'],
                dates=plan['scope']['dates'],read_model_mode=stages.READ_MODEL_PROOFS)
            stages.check_query_fence(conn,compact['query_fence'])
        self.assertEqual(set(compact['dates']),set(plan['scope']['dates']))
        self.assertLess(len(canonical(compact['dates']).encode()),stages.MAX_BYTES)
        self.assertTrue(all(len(v['read_model_proofs']['rows'])==6 for v in compact['dates'].values()))

    def test_model_capture_mode_refuses_ambiguous_and_unknown_saved_shapes(self):
        for saved in ({},{'read_models':[],'read_model_proofs':{}},
                      {'read_model_proofs':{'contract':'unknown','rows':[]}}):
            with self.assertRaisesRegex(ValueError,'historical_read_model_capture_shape_invalid'):
                stages.read_model_capture_mode(saved)

    def test_model_proofs_keep_full_source_utf8_bound_before_parsing(self):
        _,_,plan,_=self.fixture();day=plan['scope']['date_from'];version='native-saved:'+day
        with closing(sqlite3.connect(self.db)) as conn,conn:
            model=json.loads(conn.execute("SELECT payload_json FROM sheet_vitrina_v1_warehouse_functional_read_models WHERE version_id=? AND warehouse_key='production'",(version,)).fetchone()[0])
            model['local_unicode_presentation']='я'*(33*1024**2);body=canonical(model)
            self.assertLess(len(body),stages.MAX_BYTES)
            self.assertGreater(len(body.encode()),stages.MAX_BYTES)
            conn.execute("UPDATE sheet_vitrina_v1_warehouse_functional_read_models SET payload_json=? WHERE version_id=? AND warehouse_key='production'",(body,version))
        with ready.readonly(self.db) as conn:
            model_reads=[]
            conn.set_trace_callback(lambda sql:model_reads.append(sql) if sql.startswith('SELECT * FROM '+stages.P+'functional_read_models') else None)
            with self.assertRaisesRegex(ValueError,'historical_complete_stage_models_missing'):
                stages.capture_dated_stages(conn,db_path=self.db,book=plan['candidate_book'],
                    dates=plan['scope']['dates'],read_model_mode=stages.READ_MODEL_PROOFS)
            self.assertEqual(model_reads,[])

    def test_saved_sparse_zero_is_resolved_without_mutating_original_operands(self):
        book,cap,plan,dated=self.fixture()
        candidate=plan['candidate_book'];before=deepcopy(candidate)
        with ready.readonly(self.db) as conn:
            captured=stages.capture_dated_stages(conn,db_path=self.db,book=candidate,dates=plan['scope']['dates'])
        self.assertEqual(captured,dated)
        self.assertEqual(candidate,before)
        for day in plan['scope']['dates']:
            self.assertIsNone(candidate['retained_days'][day]['rows']['2']['stages']['WB']['quantity'])
            wb=next(r for r in candidate['wb_days'][day]['rows'] if r['nm_id']==2)
            self.assertEqual(wb['source']['basis'],'explicit_dense_zero_in_linked_complete_wb_snapshot')
            self.assertEqual(candidate['presentations'][day]['rows']['2']['stages']['WB']['quantity'],'0')

    def test_native_fractional_money_preserved_independently_of_caller_precision(self):
        _,cap,plan,dated=self.fixture(supplier_fractional_money=True)
        before=deepcopy((plan,cap,dated));results=[]
        for precision in (12,28,160):
            with localcontext() as context:
                context.prec=precision
                results.append(stages.build_dated_stage_revision(plan,capture=cap,dated=dated))
                self.assertEqual(context.prec,precision)
        self.assertEqual(results[0],results[1]);self.assertEqual(results[1],results[2])
        self.assertEqual((plan,cap,dated),before)
        for edition in results[0]['editions'].values():
            row=next(r for r in edition['balances'] if r['warehouse_key']=='china_to_ff')
            self.assertEqual(Decimal(row['capital_rub']),Decimal('500.00000000000000000000001'))
            self.assertEqual(Decimal(edition['supplier_revision'][0]['removed_capital_rub']),Decimal('200000.00000000000000000000002'))

    def test_fractional_public_projection_roundtrips_without_changing_native_money(self):
        _,cap,plan,dated=self.fixture(supplier_fractional_money=True,long_wb_money=True)
        result=stages.build_dated_stage_revision(plan,capture=cap,dated=dated)
        with closing(sqlite3.connect(self.db)) as conn,conn:
            conn.row_factory=sqlite3.Row;conn.execute('BEGIN IMMEDIATE');stages.publish_dated_stages(conn,manifest=result)
        with ready.readonly(self.db) as conn:
            captured=stages.capture_dated_stages(conn,db_path=self.db,book=result['candidate_book'],dates=plan['scope']['dates'])
            for day,edition in result['editions'].items():
                self.assertEqual(captured['dates'][day]['balances'],edition['balances'])
                wb=next(r for r in edition['balances'] if r['warehouse_key']=='wb')
                self.assertEqual(wb['capital_rub'],'100000.1234567890123456789012345')
                self.assertEqual(Decimal(result['candidate_book']['presentations'][day]['rows']['1']['stages']['WB']['capital_rub']),Decimal(wb['capital_rub']))

    def test_missing_partial_foreign_or_unproven_operands_still_refuse(self):
        _,_,plan,_=self.fixture();day=plan['scope']['date_from']
        cases=[('reason','stage_projection_binding_mismatch'),('partial_quantity','0'),
               ('partial_capital','0'),('positive_quantity','1'),('missing_internal',None),
               ('date','2026-09-07'),('version','foreign'),('digest','foreign'),
               ('wb_authority',False),('wb_complete',False),('wb_quantity',1),('wb_capital',None)]
        for case,value in cases:
            with self.subTest(case=case):
                candidate=deepcopy(plan['candidate_book']);retained=candidate['retained_days'][day]
                row=retained['rows']['2'];wb=candidate['wb_days'][day]
                if case=='reason':row['reason']=value
                elif case in {'partial_quantity','positive_quantity'}:row['stages']['WB']['quantity']=value
                elif case=='partial_capital':row['stages']['WB']['capital_rub']=value
                elif case=='missing_internal':row['stages']['PRODUCTION']['quantity']=value
                elif case=='date':retained['date']=value
                elif case=='version':retained['wb_version_id']=value
                elif case=='wb_authority':wb['authority_complete']=value
                elif case=='wb_complete':wb['complete']=value
                elif case in {'wb_quantity','wb_capital'}:
                    next(r for r in wb['rows'] if r['nm_id']==2)['quantity' if case=='wb_quantity' else 'capital_rub']=value
                retained['source_digest']=value if case=='digest' else fingerprint({k:v for k,v in retained.items() if k!='source_digest'})
                before=deepcopy(candidate)
                with ready.readonly(self.db) as conn:
                    with self.assertRaises(ValueError):
                        stages.capture_dated_stages(conn,db_path=self.db,book=candidate,dates=plan['scope']['dates'])
                self.assertEqual(candidate,before)

    def test_precise_source_conservation_block(self):
        book,cap,plan,dated=self.fixture()
        forged=deepcopy(dated)
        forged["dates"][plan["scope"]["date_from"]]["balances"][0]["capital_rub"]="200501"
        forged["source_digest"]=fingerprint(forged["dates"])
        with self.assertRaisesRegex(ValueError,"historical_supplier_source_conservation_failed"):
            stages.build_dated_stage_revision(plan,capture=cap,dated=forged)

    def test_thirty_one_native_editions_not_closed_backlog(self):
        book,cap,plan,dated=self.fixture(end="2026-10-08")
        result=stages.build_dated_stage_revision(plan,capture=cap,dated=dated)
        self.assertEqual(len(result["editions"]),31)
        self.assertEqual(Decimal(result["candidate_book"]["presentations"]["2026-09-08"]["rows"]["1"]["stages"]["PRODUCTION_TO_FF"]["capital_rub"]),500)

    def test_actual_native_frozen_dispatch_and_wb_acceptance_applicability(self):
        book,cap,plan,dated=self.fixture()
        # LOCAL real native append API: monetary snapshot is serialized on its
        # immutable debit line, not borrowed from today's book WAC.
        from apps.fbs_accounting_historical_history_smoke import complete_local_metadata
        from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
        complete_local_metadata(self.db)
        runtime=RegistryUploadDbBackedRuntime(self.db.parent)
        # StoreRegistry's native default filename is used by its append API.
        native_path=runtime.db_path
        if native_path!=self.db:
            self.db.rename(native_path);self.db=native_path
        runtime.create_ff_stock_operation(operation_id='LOCAL frozen dispatch',operation_type='writeoff',source_type='wb_supply',source_key='LOCAL immutable debit',source_object_id='LOCAL supply',
            created_at='2026-09-09T10:00:00Z',business_effective_date='2026-09-09',lines=[dict(nm_id=1,quantity_delta=-5,
                raw=dict(cost_snapshot=dict(unit_cost_rub='100',capital_delta_rub='-500',quality='native exact',provenance={'fixture':'explicit frozen native money'})))])
        record=dict(supply_id='LOCAL supply',wb_supply_id='',ff_wac_at_ledger_debit_rub='100',flow_quantity='5',flow_capital_rub='550',downstream_pre_acceptance_addon_rub='10')
        with closing(sqlite3.connect(self.db)) as conn,conn:
            conn.row_factory=sqlite3.Row
            for day in ('2026-09-09','2026-09-10'):
                v='native-saved:'+day
                conn.execute("INSERT INTO sheet_vitrina_v1_warehouse_functional_balances(version_id,warehouse_key,nm_id,quantity,wac_rub,capital_rub,cost_covered_quantity,quality,certified,wb_quantity,wb_in_way_to_client,wb_in_way_from_client,provenance_json) VALUES(?,'ff_to_wb',1,'5','110','550','5','native exact',0,'0','0','0',?)",(v,canonical(dict(source_records=[record]))))
                balances=stages._version_balances(conn,version_id=v)
                _materialize_compact_warehouse_read_models(conn,version_id=v,plan=dict(lines=balances),created_at=day+'T12:00:00Z',effective_at=day+'T12:00:00Z',business_effective_date=day)
            conn.execute("INSERT INTO sheet_vitrina_v1_warehouse_functional_events VALUES('LOCAL acceptance','native-saved:2026-09-10','wb_final_acceptance','LOCAL supply:1','sha256:LOCAL event','2026-09-10',1,'1','110',?,'2026-09-10T10:00:00Z')",(canonical(record),))
        with ready.readonly(self.db) as conn:
            for day in plan['scope']['dates']:
                wb=capture_wb_component(self.db,day=day,nm_ids=[1,2],version_id='native-saved:'+day,connection=conn)
                retained=deepcopy(book['retained_days'].get(day,cap['current_dated_inputs']['retained_capture']))
                if day>='2026-09-09':retained['rows']['1']['stages']['FF_TO_WB'].update(quantity='5',capital_rub='550',wac_rub='110')
                retained['source_digest']=fingerprint({k:v for k,v in retained.items() if k!='source_digest'})
                if day==plan['scope']['date_to']:cap['current_dated_inputs']=dict(wb_capture=wb,retained_capture=retained)
                else:
                    book['wb_days'][day]=wb;book['retained_days'][day]=retained
                    book['shared_days'][day]=build_shared_cost_day(book['state'],wb,day)
                    book['presentations'][day]=FbsInventorySnapshot(fbs_state=book['state'],wb_capture=wb,retained=retained,day=day).payload()
            plan=revision.build_historical_revision_plan(book,cap,receipt_document_ids=plan['receipt_document_ids'])
            self.assertEqual(plan['status'],'ready')
            dated=stages.capture_dated_stages(conn,db_path=self.db,book=plan['candidate_book'],dates=plan['scope']['dates'])
        result=stages.build_dated_stage_revision(plan,capture=cap,dated=dated)
        self.assertEqual(result['editions']['2026-09-09']['dispatch_applicability'][0]['applicability'],'exact_frozen_native_money')
        self.assertEqual(result['editions']['2026-09-10']['wb_acceptance_applicability'][0]['applicability'],'exact_frozen_native_money')
        self.assertEqual(Decimal(str(result['candidate_book']['retained_days']['2026-09-09']['rows']['1']['stages']['FF_TO_WB']['capital_rub'])),550)
        forged=deepcopy(dated);proof=next(iter(forged['dates']['2026-09-09']['debit_proofs'].values()));proof.update(kind='proportional_native_aggregate',frozen={});forged['source_digest']=fingerprint(forged['dates'])
        with self.assertRaisesRegex(ValueError,'historical_dispatch_exact_debit_basis_required'):
            stages.build_dated_stage_revision(plan,capture=cap,dated=forged)
        # A later saved date retains acceptances from the ORIGINAL capture
        # window, including dates omitted from an effect-only recovery subset.
        with closing(sqlite3.connect(self.db)) as conn,conn:
            conn.execute("UPDATE sheet_vitrina_v1_warehouse_functional_events SET business_date='2026-09-09',created_at='2026-09-09T11:00:00Z' WHERE event_id='LOCAL acceptance'")
        with ready.readonly(self.db) as conn:
            options=dict(db_path=self.db,book=plan['candidate_book'])
            full=stages.capture_dated_stages(conn,**options,dates=plan['scope']['dates'])
            single=stages.capture_dated_stages(conn,**options,dates=['2026-09-10'])
            restored=stages.capture_dated_stages(conn,**options,dates=['2026-09-10'],source_date_from=min(plan['scope']['dates']))
            self.assertTrue(full['dates']['2026-09-10']['wb_acceptance_proofs'])
            self.assertEqual(single['dates']['2026-09-10']['wb_acceptance_proofs'],[])
            self.assertEqual(restored['dates']['2026-09-10'],full['dates']['2026-09-10'])
            with self.assertRaisesRegex(ValueError,'historical_stage_source_window_invalid'):
                stages.capture_dated_stages(conn,**options,dates=['2026-09-10'],source_date_from='2026-09-11')


class HistoricalDispatchValuationTests(unittest.TestCase):
    """Real append-only dispatch with different compatibility/canonical money."""
    def setUp(self):
        from apps.fbo_dispatch_valuation_smoke import ValuationTests, DAY
        self.case=ValuationTests();self.case.setUp();self.addCleanup(self.case.doCleanups)
        self.day=DAY
        self.dispatch=self.case.dispatch()
        self.db=self.case.fixture.runtime.db_path

    def capture(self,cost='20',*,day=None):
        queries=[]
        with ready.readonly(self.db) as conn:
            proof=stages._native_debit(conn,record=dict(supply_id='1',ff_wac_at_ledger_debit_rub=cost),
                nm_id=101,day=day or self.day,queries=queries)
            return proof,ready.pin_queries(conn,queries)

    def change_valuation(self,change):
        from packages.application import fbo_dispatch_valuation as valuation
        with self.case.fixture.conn() as conn:
            conn.execute(f'DROP TRIGGER {valuation.TABLE}_no_update')
            row=conn.execute(f'SELECT valuation_json FROM {valuation.TABLE}').fetchone()
            value=json.loads(row[0]);change(value)
            conn.execute(f'UPDATE {valuation.TABLE} SET valuation_json=?,valuation_digest=?',(canonical(value),fingerprint(value)))

    def test_exact_saved_canonical_and_original_editions_preserve_immutable_debit(self):
        from packages.application import fbo_supply_lifecycle as lifecycle
        with self.case.fixture.conn() as conn:
            before=[tuple(r) for r in conn.execute(f'SELECT * FROM {lifecycle.AGGREGATE_LINES}')]
        proof,fence=self.capture()
        self.assertEqual(proof['frozen']['capital_delta_rub'],'-120')
        self.assertEqual(proof['frozen']['unit_cost_rub'],'20')
        self.assertEqual(json.loads(proof['line']['raw_json'])['cost_snapshot']['unit_cost_rub'],'10')
        self.assertEqual(proof['frozen']['provenance']['book_version'],self.case.version)
        self.assertEqual(self.capture('10')[0]['frozen']['capital_delta_rub'],'-60')
        with self.case.fixture.conn() as conn:
            stages.check_query_fence(conn,fence)
            self.assertEqual([tuple(r) for r in conn.execute(f'SELECT * FROM {lifecycle.AGGREGATE_LINES}')],before)
        with self.assertRaisesRegex(ValueError,'historical_dispatch_frozen_basis_mismatch'):self.capture('21')

    def test_used_valuation_digest_quantity_and_date_cannot_fallback(self):
        from packages.application import fbo_dispatch_valuation as valuation
        self.change_valuation(lambda value:value.update(business_date='2026-11-08'))
        with self.assertRaisesRegex(ValueError,'historical_dispatch_valuation_date_mismatch'):self.capture()
        with self.case.fixture.conn() as conn:
            value=json.loads(conn.execute(f'SELECT valuation_json FROM {valuation.TABLE}').fetchone()[0])
            value['business_date']=self.day;value['lines'][0]['quantity_delta']=-5
            conn.execute(f'UPDATE {valuation.TABLE} SET valuation_json=?,valuation_digest=?',(canonical(value),fingerprint(value)))
        with self.assertRaisesRegex(ValueError,'fbo_dispatch_valuation_quantity_changed'):self.capture()
        with self.case.fixture.conn() as conn:conn.execute(f'UPDATE {valuation.TABLE} SET valuation_digest=?',('corrupt',))
        with self.assertRaisesRegex(ValueError,'fbo_dispatch_valuation_proof_changed'):self.capture()

    def test_date_bound_and_query_fence_cover_canonical_append_and_native_proof(self):
        from packages.application import fbo_dispatch_valuation as valuation, fbo_supply_lifecycle as lifecycle
        with self.assertRaisesRegex(ValueError,'historical_dispatch_valuation_date_mismatch'):self.capture(day='2026-11-08')
        _,fence=self.capture()
        with self.case.fixture.conn() as conn:
            # Synthetic storage corruption after capture must fail the writer fence.
            trigger=next(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=? AND sql LIKE '%BEFORE UPDATE%'",(lifecycle.LINES_TABLE,)))
            conn.execute('DROP TRIGGER '+trigger)
            conn.execute(f'UPDATE {lifecycle.LINES_TABLE} SET metadata_json=?',('{}',))
            with self.assertRaisesRegex(ready.ReadyPublicationConflict,'ready_repair_source_changed'):stages.check_query_fence(conn,fence)
        # Legacy acceptance also pins the absence of a canonical valuation.
        with self.case.fixture.conn() as conn:
            saved=tuple(conn.execute(f'SELECT * FROM {valuation.TABLE}').fetchone())
            conn.execute(f'DROP TRIGGER {valuation.TABLE}_no_delete');conn.execute(f'DELETE FROM {valuation.TABLE}')
        _,legacy_fence=self.capture('10')
        with self.case.fixture.conn() as conn:
            conn.execute(f'INSERT INTO {valuation.TABLE} VALUES(?,?,?)',saved)
            with self.assertRaisesRegex(ready.ReadyPublicationConflict,'ready_repair_source_changed'):stages.check_query_fence(conn,legacy_fence)


if __name__=="__main__":unittest.main()
