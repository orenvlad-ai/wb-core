"""Native wire, narrow source scope, immutable-byte and one-submit regressions."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict
import json
import hashlib
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from unittest.mock import patch
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.web_vitrina_history_store_smoke import setup_units, vector_for, DAYS, expect_error
from apps.web_vitrina_history_group_repair_smoke import object_rows
from apps.web_vitrina_source_history_repair import WebSourceHistoryRepairAdapter, request_digest, CONTRACT_PATH
from apps.production_apply_contract import AmbiguousSubmit
from packages.application.web_vitrina_history_compiler import digest
from packages.application.web_vitrina_history_store import HistoryStore, HistoryUnavailable, _atomic
from packages.application.web_vitrina_view_model import _FORMATTER_LIBRARY
from packages.application.web_vitrina_source_history_repair import (
    SKU, TOTAL, plan_repair, publish_repair, verify_candidate, project_day,
    repaired_edition,
    verify_retained,
)


def fixture(root):
    catalog, units = setup_units()
    for scope in ('SKU:100','SKU:101','TOTAL','GROUP:clean'):
        metrics = {k for keys in (SKU if scope.startswith('SKU:') else TOTAL).values() for k in keys}
        for key in sorted(metrics):
            rid = scope+'|'+key
            structural = deepcopy(catalog['rows']['TOTAL|stock'])
            structural.update(row_id=rid, row_kind='sku' if scope.startswith('SKU:') else 'group' if scope.startswith('GROUP:') else 'total',
                group_id='group:clean' if scope != 'TOTAL' else 'all')
            structural['values'].update(metric_key=[key], nm_id=[int(scope[4:]) if scope.startswith('SKU:') else None])
            catalog['rows'][rid] = structural; catalog['order'].append(rid)
            for unit in units.values():
                unit['cells'][rid] = [999,'999','number','number_default','renderer:number:number_default','','','','','','','',None,'','','']
                unit['members'].append(rid)
    catalog['presentation'] = {'formatters': [asdict(_FORMATTER_LIBRARY[k]) for k in ('number_default','percent_default','empty_default')],
        'renderers': [{'renderer_id': f'renderer:{kind}:{key}', 'formatter_id': key}
                      for kind,key in [('number','number_default'),('percent','percent_default'),('empty','empty_default')]]}
    source = HistoryStore(root/'source', max_store_bytes=64*1024**2)
    vector = vector_for(units)
    result = source.update(vector=vector, catalog=catalog, compile_day=lambda d:deepcopy(units[d]), revalidate=lambda:vector)
    # Deliberately non-default compression must survive byte-identically.
    for ref in source.edition()['days'].values():
        with sqlite3.connect(source.root/'objects'/(ref+'.sqlite3')) as conn:
            blob = conn.execute("SELECT payload FROM cells WHERE row_id='TOTAL|stock'").fetchone()[0]
            conn.execute("UPDATE cells SET payload=? WHERE row_id='TOTAL|stock'", (zlib.compress(zlib.decompress(blob),9),))
    return source, result['edition_id'], catalog, units, vector


def observations(day):
    return [dict(source_key='seller_funnel_snapshot', snapshot_date=day, source_fetched_at='2026-11-12T08:00:00+00:00', completeness='complete',
        items=[dict(nm_id=100,view_count=3,open_card_count=1,ctr=33), dict(nm_id=101,view_count=0,open_card_count=0,ctr=0)]),
        dict(source_key='web_source_snapshot',snapshot_date=day,source_fetched_at='2026-11-12T08:00:00+00:00',completeness='complete',
        items=[dict(nm_id=100,views_current=100,ctr_current=7,orders_current=8,position_avg=31)])]


def plan(source, base, day=DAYS[0], op='source-repair-test'):
    return plan_repair(source, expected_base=base, observations=observations(day), rosters={day:[100,101]}, operation_id=op,
        authority={'publication_request_sha256':'sha256:'+digest(day)})


def main():
    with tempfile.TemporaryDirectory(prefix='source-history-repair-') as raw:
        root=Path(raw);source,base,catalog,units,vector=fixture(root)
        pointer=(source.root/'CURRENT.json').read_bytes();before=deepcopy(source.edition())
        old={d:object_rows(source,r) for d,r in before['days'].items()}
        files={str(p):p.read_bytes() for p in source.root.rglob('*') if p.is_file()}
        preview=plan(source,base); patch0=preview['patches'][DAYS[0]]
        assert files=={str(p):p.read_bytes() for p in source.root.rglob('*') if p.is_file()}
        assert patch0['SKU:100|ctr'][:5]==[.333333,'0.333333','percent','percent_default','renderer:percent:percent_default']
        assert patch0['TOTAL|ctr'][0]==patch0['GROUP:clean|ctr'][0]==.333333
        assert patch0['SKU:101|ctr'][0]=='' and patch0['SKU:101|ctr'][8]=='undefined'
        assert patch0['SKU:100|ctr_current'][0]==.07
        assert patch0['SKU:101|orders_current'][0]=='' and patch0['SKU:101|orders_current'][12]==1
        assert patch0['TOTAL|total_orders_current'][0]==8 and patch0['TOTAL|total_orders_current'][11:13]==['partial',1]
        assert patch0['TOTAL|avg_position_avg'][0]==31
        # Production archived catalogs retain only the rating formatter. The
        # ordinary history reader supplies built-ins for declared renderers.
        archived_catalog=deepcopy(catalog)
        archived_catalog['presentation']['formatters']=[asdict(_FORMATTER_LIBRARY['rating'])]
        original_catalog=deepcopy(archived_catalog)
        assert project_day(DAYS[0],archived_catalog,units[DAYS[0]],observations(DAYS[0]),[100,101],'archived-assets')==patch0
        assert archived_catalog==original_catalog
        absent_renderer=deepcopy(archived_catalog)
        absent_renderer['presentation']['renderers']=[r for r in absent_renderer['presentation']['renderers'] if r['formatter_id']!='percent_default']
        expect_error(lambda:project_day(DAYS[0],absent_renderer,units[DAYS[0]],observations(DAYS[0]),[100,101],'missing-renderer'),HistoryUnavailable,'presentation_asset_missing')
        # September 23's dated catalog has no percent renderer, while the
        # unchanged edition serving catalog does. The actual HTTP reader uses
        # that serving union; rows/membership still come from the dated one.
        unchanged_dated=deepcopy(absent_renderer)
        assert project_day(DAYS[0],absent_renderer,units[DAYS[0]],observations(DAYS[0]),[100,101],'serving-assets',
                           presentation_catalog=archived_catalog)==patch0
        assert absent_renderer==unchanged_dated and archived_catalog==original_catalog
        expect_error(lambda:project_day(DAYS[0],archived_catalog,units[DAYS[0]],observations(DAYS[0]),[100,101],'missing-serving-assets',
                                        presentation_catalog=absent_renderer),HistoryUnavailable,'presentation_asset_missing')
        wrong_binding=deepcopy(archived_catalog)
        next(r for r in wrong_binding['presentation']['renderers'] if r['formatter_id']=='percent_default')['formatter_id']='number_default'
        expect_error(lambda:project_day(DAYS[0],wrong_binding,units[DAYS[0]],observations(DAYS[0]),[100,101],'wrong-renderer'),HistoryUnavailable,'presentation_asset_missing')
        zeros=observations(DAYS[0])
        zeros[1]['items'][0].update(views_current=0,ctr_current=0)
        zero_patch=project_day(DAYS[0],catalog,units[DAYS[0]],zeros,[100,101],'source-zero-ctr')
        for rid in ('TOTAL|avg_ctr_current','GROUP:clean|avg_ctr_current'):
            assert zero_patch[rid][0]==0 and zero_patch[rid][8]!='undefined'
        zeros[1]['items'][0]['ctr_current']=1
        unknown_patch=project_day(DAYS[0],catalog,units[DAYS[0]],zeros,[100,101],'source-unknown-ctr')
        for rid in ('TOTAL|avg_ctr_current','GROUP:clean|avg_ctr_current'):
            assert unknown_patch[rid][0]=='' and unknown_patch[rid][8]=='undefined'
        assert not any('operation_id' in c[7] or 'source_digest' in c[7] for c in patch0.values())
        candidate=HistoryStore(root/'candidate',max_store_bytes=64*1024**2)
        new=publish_repair(source,candidate,preview,revalidate=lambda:True)
        current=source.edition();verify_candidate(source,source,preview,current)
        group_base=deepcopy(before)
        group_base['group_repair']={'base_objects':{d:digest('older-'+d) for d in DAYS}}
        retained=repaired_edition(group_base,current['days'],preview['claim'])
        assert retained['group_repair']==group_base['group_repair']
        assert retained['group_repair_retained_days']=={d:before['days'][d] for d in DAYS[1:]}
        # Subsequent narrow repairs retain only still-identical old refs;
        # replacing the last one drops the obsolete whole-object claim.
        changed_refs={d:digest('replacement-'+d) for d in DAYS}
        exhausted=repaired_edition(retained,changed_refs,preview['claim'])
        assert 'group_repair' not in exhausted and 'group_repair_retained_days' not in exhausted
        assert source._current()=={'current':new,'previous':base}
        assert {k:v for k,v in current.items() if k not in ('days','source_repair')}=={k:v for k,v in before.items() if k not in ('days','source_repair')}
        assert current['days'][DAYS[1]]==before['days'][DAYS[1]]
        for d,r in current['days'].items():
            blobs,metadata=object_rows(source,r)
            assert metadata==old[d][1]
            assert blobs['TOTAL|stock']==old[d][0]['TOTAL|stock']
        expect_error(lambda:publish_repair(source,candidate,preview,revalidate=lambda:True),HistoryUnavailable,'superseded')
        second=plan(source,new,DAYS[1],op='source-repair-next')
        second_id=publish_repair(source,HistoryStore(root/'candidate2'),second,revalidate=lambda:True)
        assert set(source.edition()['source_repair'])==set(DAYS[:2])
        # Exact unchanged source cells reuse the object; a new receipt need not
        # rewrite its immutable cells or invent a new native proof.
        noop=plan(source,second_id,DAYS[1],op='source-repair-same')
        assert noop['changed_cells']==0
        same=publish_repair(source,HistoryStore(root/'candidate3'),noop,revalidate=lambda:True)
        assert source.edition()['days'][DAYS[1]]==source.edition(second_id)['days'][DAYS[1]]
        # A still proves after disjoint B and after ordinary retention expires.
        for edition_path in (source.root/'editions').glob('*.json'):
            os.utime(edition_path,(1,1))
        with source._writer():source._collect(pin_ttl_seconds=0)
        verify_retained(source,preview,source.edition())
        assert source.edition(base)['days']==before['days']
        aborted=plan(source,same,DAYS[2],op='source-repair-abort');calls=[]
        def late_abort():
            calls.append(1);return len(calls)==1
        expect_error(lambda:publish_repair(source,HistoryStore(root/'late'),aborted,revalidate=late_abort),HistoryUnavailable,'superseded')
        assert source._current()['current']==same
        expect_error(lambda:publish_repair(source,HistoryStore(root/'expired'),aborted,revalidate=lambda:True,deadline=time.monotonic()-1),HistoryUnavailable,'deadline')
        broken=deepcopy(aborted);broken['patches'][DAYS[2]]['SKU:100|ctr'][0]=123
        expect_error(lambda:publish_repair(source,HistoryStore(root/'corrupt'),broken,revalidate=lambda:True),HistoryUnavailable,'patch_proof')
        assert source._current()['current']==same
        expect_error(lambda:plan_repair(source,expected_base=same,observations=observations(DAYS[0]),rosters={DAYS[0]:[100]},operation_id='bad-roster',authority={}),HistoryUnavailable,'roster_drift')
        # A rolling native recompilation invalidates claims only for replaced
        # objects. The untouched archive retains its prior source provenance.
        rolled=source.update(vector=vector,catalog=catalog,compile_day=lambda d:deepcopy(units[d]),revalidate=lambda:vector,
            business_date='2026-05-20',backfill_dates=[DAYS[1]],expected_base=same)
        # Native proof was already equal, so no recompilation is invented.
        assert source.edition()['days'][DAYS[1]]==source.edition(same)['days'][DAYS[1]]
        changed_vector=deepcopy(vector);changed_vector['dates'][DAYS[1]]=digest('new-native-day')
        source.update(vector=changed_vector,catalog=catalog,compile_day=lambda d:deepcopy(units[d]),revalidate=lambda:changed_vector,
            business_date='2026-05-20',backfill_dates=[DAYS[1]],expected_base=source._current()['current'])
        assert set(source.edition()['source_repair'])=={DAYS[0]}
        pins=source.root/'SOURCE_REPAIR_PINS.json';saved_pins=pins.read_bytes()
        pins.write_text('[]')
        expect_error(lambda:source._collect(pin_ttl_seconds=0),HistoryUnavailable,'pins_invalid')
        pins.write_bytes(saved_pins)
    check_adapter_one_submit()
    check_native_authority()
    check_real_targets()
    check_promo_averages()
    check_buyout_recovery()
    print('web_vitrina_source_history_repair_smoke: OK')


def check_adapter_one_submit():
    with tempfile.TemporaryDirectory() as raw:
        root=Path(raw);source,base,_,_,_=fixture(root)
        request={'expected_base_edition':base,'observations':observations(DAYS[0]),'audited_nm_ids_by_date':{DAYS[0]:[100,101]}}
        class Adapter(WebSourceHistoryRepairAdapter):
            def targets(self,request,operation):
                return root,source,HistoryStore(root/'candidate'),root/'evidence'/(operation+'.json'),root/'contract',{'formula_epoch':'fixture'}
            def authority(self,request,runtime,*,retained=False):return {'native':'verified'}
            @contextmanager
            def admission(self,request,runtime):yield
            def check_window(self,request,runtime):pass
        adapter=Adapter();op='test-source-history'
        with patch('apps.web_vitrina_source_history_repair.runtime_storage_admission'):
            preview=adapter.preview(request,op)
            assert adapter.readback(request,op)['state']=='not_submitted'
            adapter.apply(request,op,preview)
            assert adapter.readback(request,op)['state']=='applied'
            assert adapter.preview(request,op)['candidate_sha256']==preview['candidate_sha256']
            pointer=(source.root/'CURRENT.json').read_bytes()
            expect_error(lambda:adapter.apply(request,op,preview),AmbiguousSubmit)
            assert (source.root/'CURRENT.json').read_bytes()==pointer
            assert adapter.readback(request,op)['state']=='applied'
            next_request={'expected_base_edition':source._current()['current'],'observations':observations(DAYS[1]),
                'audited_nm_ids_by_date':{DAYS[1]:[100,101]}}
            next_op='test-next-source-history'
            adapter.apply(next_request,next_op,adapter.preview(next_request,next_op))
            for path in (source.root/'editions').glob('*.json'):os.utime(path,(1,1))
            with source._writer():source._collect(pin_ttl_seconds=0)
            assert adapter.readback(request,op)['state']=='applied'
            assert adapter.readback(next_request,next_op)['state']=='applied'


def check_native_authority():
    with tempfile.TemporaryDirectory() as raw:
        root=Path(raw);backup=root/'native.json'
        published={'phase':'publication','observations':observations(DAYS[0]),'source_sha256':'sha256:'+digest('source'),
            'dates':[DAYS[0]],'nm_ids':[100,101],'supplier_identity_sha256':digest('supplier'),
            'runtime_dir':str(root),'runtime_sha':'a'*40,'storage_manifest_sha256':'sha256:'+digest('manifest'),
            'history_roster':{'edition_id':digest('base'),'dates':{DAYS[0]:{'nm_ids':[100,101]}}}}
        backup.write_text(json.dumps({'request':published,'candidate':{'after_images':{}}}))
        request={**published,'phase':'history','publication_operation_id':'native-source-publication',
            'publication_request_sha256':request_digest(published),'expected_base_edition':digest('base'),
            'audited_nm_ids_by_date':{DAYS[0]:[100,101]},'runtime_contract_sha256':'sha256:'+digest('contract')}
        with patch('apps.web_vitrina_source_history_repair.validate_observations'), \
             patch('apps.web_vitrina_source_history_repair.WebSourcePublicationAdapter') as native:
            native.return_value._backup.return_value=backup
            native.return_value.readback.return_value={'state':'applied'}
            adapter=WebSourceHistoryRepairAdapter()
            assert adapter.authority(request,root)['publication_operation_id']=='native-source-publication'
            native.return_value.readback.return_value={'state':'ambiguous'}
            expect_error(lambda:adapter.authority(request,root),ValueError,'publication-unproven')
            native.return_value.readback.return_value={'state':'applied'}
            changed=deepcopy(request);changed['audited_nm_ids_by_date'][DAYS[0]]=[100]
            expect_error(lambda:adapter.authority(changed,root),ValueError,'roster-unbound')
            changed=deepcopy(request);changed['observations'][0]['items'][0]['view_count']=999
            expect_error(lambda:adapter.authority(changed,root),ValueError,'request-unbound')
            adapter.authority(request,root,retained=True)
            native.return_value.readback.assert_called_with(published,'native-source-publication',target_only=True)


def check_real_targets():
    with tempfile.TemporaryDirectory() as raw:
        root=Path(raw).resolve();runtime=root/'state';runtime.mkdir()
        contract=root/'app'/CONTRACT_PATH;contract.parent.mkdir(parents=True)
        content=json.dumps({'candidate_root':str(root/'extra'/'web-vitrina-history')}).encode()
        contract.write_bytes(content)
        request={'runtime_contract':str(contract),'runtime_contract_sha256':'sha256:'+hashlib.sha256(content).hexdigest()}
        with patch('apps.web_vitrina_source_history_repair.WebSourcePublicationAdapter') as native:
            native.return_value.target.return_value=(runtime,runtime/'native.sqlite3')
            actual=WebSourceHistoryRepairAdapter().targets(request,'valid-source-history')
            assert actual[4]==contract and actual[1].root==root/'extra/web-vitrina-history/history'
            wrong={**request,'runtime_contract':str(runtime/CONTRACT_PATH)}
            expect_error(lambda:WebSourceHistoryRepairAdapter().targets(wrong,'valid-source-history'),ValueError,'contract-path-invalid')



def check_promo_averages():
    from types import SimpleNamespace
    from apps import web_vitrina_source_history_repair_promo as promo
    from apps.production_apply_contract import AdapterError
    from apps.production_apply_launcher import execute
    from apps.promo_archive_publication import _offer_totals
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        day = DAYS[0]
        catalog, units = setup_units()
        items = []
        for n, count, best, pairs in [(100, 2, 500, 1), (101, 1, 400, 0), (102, 0, 0, 0)]:
            items.append(dict(nm_id=n, snapshot_date=day, promo_candidate_count=count,
                              promo_entry_price_best=best, promo_participation=int(pairs>0), promo_count_by_price=pairs))
        report = dict(kind='success', snapshot_date=day, date_from=day, date_to=day, items=items,
                      covered_count=3, requested_count=3, current_promos=2, current_promos_downloaded=2,
                      current_promos_blocked=0, observation_quality='complete_observation',
                      detail='archive_mode=interval_replay; usable_campaigns=2; archive_keys=10__2__one,11__3__two')
        failure = dict(promo_id=10, date_confidence='high', validation_failure_reason='workbook_observed_after_requested_slot',
                       coverage_dates=dict(promo_start_at=day, promo_end_at=day))
        replay = SimpleNamespace(kind='incomplete', snapshot_date=day, diagnostics={
            'fatal_missing_artifacts':[failure], 'artifact_validation_summary':{'fatal_missing_artifact_count':1}})
        prices = dict(kind='success', snapshot_date=day,
                      items=[dict(nm_id=i['nm_id'],price_seller_discounted=450) for i in items])
        db = root/'native.sqlite3'
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE temporal_source_slot_snapshots(source_key,snapshot_date,snapshot_role,captured_at,payload_json)")
            conn.execute("INSERT INTO temporal_source_slot_snapshots VALUES('promo_by_price',?,?,?,?)",
                         (day, promo.ROLE, day+'T22:00:00Z', json.dumps(report)))
            conn.execute("INSERT INTO temporal_source_slot_snapshots VALUES('prices_snapshot',?,'accepted_current_snapshot',?,?)",
                         (day, day+'T15:00:00Z', json.dumps(prices)))
        def add(rid, kind, group, value):
            row = deepcopy(catalog['rows']['TOTAL|stock'])
            row.update(row_id=rid, row_kind=kind, group_id='group:'+group)
            catalog['rows'][rid] = row
            catalog['order'].append(rid)
            for unit in units.values():
                cell = list(unit['cells']['TOTAL|stock'])
                cell[0] = value
                unit['cells'][rid] = cell
                unit['members'].append(rid)
        for item in items:
            for metric in promo.SKU_METRICS:
                add(f"SKU:{item['nm_id']}|{metric}", 'sku', 'empty' if item['nm_id']==102 else 'valid', item[metric])
        name = promo.offers.AVERAGE
        group, empty, total = ('GROUP:valid|'+name, 'GROUP:empty|'+name, 'TOTAL|'+name)
        add(group,'group','valid','')
        add(empty,'group','empty','')
        add(total,'total','overview',300.0)
        catalog['presentation'] = {'renderers':[{'renderer_id':'renderer:money:money_rub','formatter_id':'money_rub'}]}
        source = HistoryStore(root/'store', max_store_bytes=64*1024**2)
        vector = vector_for(units)
        base = source.update(vector=vector, catalog=catalog, compile_day=lambda d:deepcopy(units[d]), revalidate=lambda:vector)['edition_id']
        # A source overlay already certified different cells on this date.
        prior = dict(patches={day:{'TOTAL|stock':[401,*units[day]['cells']['TOTAL|stock'][1:]]}}, changed_cells=1)
        prior['claim'] = dict(contract=promo.CONTRACT, operation_id='test-previous-source', base_edition_id=base,
            base_pointer_sha256=hashlib.sha256((source.root/'CURRENT.json').read_bytes()).hexdigest(),
            base_objects={day:source.edition()['days'][day]}, source_observations_sha256=digest(items),
            audited_nm_ids_by_date={day:[100,101,102]}, authority={}, patches_sha256=digest(prior['patches']),
            presentation_catalog_id=source.edition()['catalog'], allowlisted_row_ids={day:['TOTAL|stock']},
            native_proofs_retained=True, fresh_native_watermark_claimed=False)
        (root/'evidence').mkdir()
        journal = root/'evidence'/'test-previous-source.source-history-before.json'
        journal.write_text(json.dumps({'plan':prior}))
        base = publish_repair(source,HistoryStore(root/'prior'),prior,revalidate=lambda:True)
        request = dict(mode=promo.MODE, dates=[day], expected_base_edition=base, maintenance_window_id='test-window',
                       approval_reference='test', audited_nm_ids_by_date={day:[100,101,102]},
                       expected_row_ids_by_date={day:[group,total]}, accepted_report_sha256_by_date={day:request_digest(report)},
                       runtime_sha='a'*40, storage_manifest_sha256='b'*64, runtime_contract_sha256='c'*64, supplier_identity_sha256='d'*64)
        class Adapter(WebSourceHistoryRepairAdapter):
            def targets(self,request,operation):
                return root,source,HistoryStore(root/'out'),root/'evidence'/(operation+'.json'),root/'contract',{'formula_epoch':'fixture'}
            @contextmanager
            def admission(self,request,runtime):yield
            def check_window(self,request,runtime):pass
        adapter = Adapter()
        op = 'test-promo-history'
        pointer = source.root/'CURRENT.json'
        with patch.object(promo.WebSourcePublicationAdapter,'target',return_value=(root,db)), \
                patch.object(promo.archive,'materialize_promo_result_from_archive',return_value=replay) as materialize, \
                patch('apps.web_vitrina_source_history_repair.runtime_storage_admission'):
            before = pointer.read_bytes()
            def set_time(stamp):
                with sqlite3.connect(db) as conn:
                    conn.execute("UPDATE temporal_source_slot_snapshots SET captured_at=? WHERE source_key='promo_by_price'",(stamp,))
            for stamp in ('invalid', day+'T01:00:00Z', day+'T23:59:00', '2999-06-01T00:00:00Z'):
                set_time(stamp)
                expect_error(lambda:adapter.preview(request,op),ValueError,'closed-time-invalid')
            set_time(day+'T22:00:00Z')
            failure['promo_id'] = 12
            expect_error(lambda:adapter.preview(request,op), ValueError, 'archive-omission')
            failure['promo_id'] = 10
            assert materialize.call_args.kwargs['sync_summary'] is not None
            assert materialize.call_args.kwargs['price_truth'].price_by_nm_id[100] == 450
            expect_error(lambda:promo.verify_prior_sources(source,root,source.edition(),prior['patches'],None),
                         ValueError,'prior-target-overlap')
            idx = promo.checked_offers(report,day)
            assert _offer_totals(idx)[total] == 450
            assert _offer_totals({102:idx[102]})[total] == ''
            # An explicit zero offer count, an ineligible offer and two
            # campaigns for one SKU contribute zero, one and one prices.
            for field, value in [('promo_candidate_count', None), ('promo_candidate_count', 0),
                                 ('promo_entry_price_best', float('inf')), ('promo_participation', 0)]:
                invalid = deepcopy(report)
                invalid['items'][0][field] = value
                expect_error(lambda:promo.checked_offers(invalid,day),AdapterError,'unproven')
            bad = {**request, 'expected_row_ids_by_date':{day:[total]}}
            expect_error(lambda:adapter.preview(bad,op),ValueError,'target-drift')
            bad = {**request, 'accepted_report_sha256_by_date':{day:'wrong'}}
            expect_error(lambda:adapter.preview(bad,op),ValueError,'report-unproven')
            bad = {**request, 'audited_nm_ids_by_date':{day:[100,101]}}
            expect_error(lambda:adapter.preview(bad,op),ValueError,'roster-drift')
            bad = deepcopy(units[day])
            bad['cells']['SKU:101|promo_entry_price_best'][0] = 40
            expect_error(lambda:promo.project_averages(day,bad,catalog,[100,101,102],idx),ValueError,'sku-drift')
            bad = deepcopy(units[day])
            bad['cells'][total][0] = 325
            expect_error(lambda:promo.project_averages(day,bad,catalog,[100,101,102],idx),ValueError,'unexpected-average')
            def run(action, **kwargs):
                return execute(action=action,adapter_name='test',adapters={'test':adapter},request=request,operation_id=op,**kwargs)
            preview = run('preview')
            assert preview['scope']['changed_cells']==2 and before==pointer.read_bytes()
            assert run('readback')['state']=='not_submitted'
            submit = dict(expected_prestate=preview['prestate_sha256'],expected_candidate=preview['candidate_sha256'])
            set_time(day+'T22:01:00Z')
            expect_error(lambda:adapter.apply(request,op,preview), ValueError, 'cas-drift')
            assert before==pointer.read_bytes() and run('readback')['state']=='not_submitted'
            set_time(day+'T22:00:00Z')
            assert run('apply',**submit)['state']=='applied'
            new = source.edition()
            new_ref = new['days'][day]
            actual, new_metadata = object_rows(source,new_ref)
            original, old_metadata = object_rows(source,source.edition(base)['days'][day])
            assert new_metadata == old_metadata
            assert {r for r in actual if original[r]!=actual[r]}=={total,group} and actual[empty]==original[empty]
            for key in (total,group):
                cell=json.loads(zlib.decompress(actual[key]))
                assert cell[0]==450 and cell[2:5]==['money','money_rub','renderer:money:money_rub']
            assert run('readback')['state']=='applied'
            assert adapter.preview(request,op)['candidate_sha256']==preview['candidate_sha256']
            assert actual['TOTAL|stock']==original['TOTAL|stock']
            verify_retained(source,prior,source.edition(base))
            damaged = deepcopy(prior)
            damaged['patches'][day]['TOTAL|stock'][0] = 999
            journal.write_text(json.dumps({'plan':damaged}))
            assert run('readback')['state']=='ambiguous'
            journal.write_text(json.dumps({'plan':prior}))
            assert run('readback')['state']=='applied'
            with sqlite3.connect(db) as conn:
                conn.execute("UPDATE temporal_source_slot_snapshots SET snapshot_role='accepted_current_snapshot'")
            assert run('readback')['state']=='ambiguous'
            assert source.edition()['days'][day]==new_ref


def check_buyout_recovery():
    from datetime import datetime
    from types import SimpleNamespace
    from apps import web_vitrina_source_history_repair_buyout as recovery
    from apps.production_apply_launcher import execute
    from apps.sheet_vitrina_v1_proxy_v4_smoke import _install_historical_versions, _unit_margin_parameters
    from packages.application import web_vitrina_source_history_repair as repair
    from packages.application import vitrina_daily_sales_history as sales_history
    from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat("2026-12-22T04:00:00Z")

    with tempfile.TemporaryDirectory() as tmp, patch.object(recovery, "datetime", FixedTime):
        root = Path(tmp)
        rt = RegistryUploadDbBackedRuntime(root)
        day, proxy, ids = "2026-12-10", "2026-12-19", [100, 101]
        _install_historical_versions(rt.db_path, [_unit_margin_parameters()])
        for n in range(7, 11):
            d = f"2026-12-{n:02d}"
            items = [dict(date=d, nm_id=nm, metric="orderCount", value=qty) for nm, qty in zip(ids, [100, 0])]
            report = dict(kind="success", date_from=d, date_to=d, count=len(items), items=items)
            rt.save_temporal_source_slot_snapshot(source_key="sales_funnel_history", snapshot_date=d,
                snapshot_role="accepted_closed_day_snapshot", captured_at=f"2026-12-{n+1:02d}T12:00:00Z", payload=report)
            if d != day:
                rows = items + [dict(date=d, nm_id=100, metric="buyoutPercent", value=0.8)]
                rt.save_temporal_source_snapshot(source_key="sales_funnel_history", snapshot_date=d,
                    captured_at="2026-12-16T12:00:00Z", payload=dict(report, items=rows, count=len(rows)))
        raw = dict(snapshot_date=day, requested_nm_ids=ids, observation=dict(
            batch_count=1, requested_nm_ids=ids, source_observed_at="2026-12-22T03:00:00Z"),
            data=dict(products=[dict(product=dict(nmId=100), statistic=dict(selected=dict(
                period=dict(start=day, end=day), orderCount=95, conversions=dict(buyoutPercent=80))))]))
        reports = recovery.collect_reports({day: ids}, source=SimpleNamespace(fetch=lambda _: raw))
        req = dict(dates=[day], reports=reports, audited_nm_ids_by_date={day: ids},
                   source_sha256=request_digest(reports))
        op = "recover-buyout-test"
        recover = recovery.BuyoutObservationRecovery()
        with patch.object(recovery.WebSourcePublicationAdapter, "target", return_value=(root, rt.db_path)), \
                patch.object(WebSourceHistoryRepairAdapter, "admission", lambda *a: _unlocked()):
            for key, value in (("error", True), ("additionalErrors", {"errors": ["partial"]})):
                failed = {day: dict(raw, **{key: value})}
                bad = dict(req, reports=failed, source_sha256=request_digest(failed))
                expect_error(lambda: recover.preview(bad, op), ValueError, "error-envelope")
            preview = recover.preview(req, op)
            assert preview["scope"]["agreement"][day] == "0.95"
            assert recover.readback(req, op)["state"] == "not_submitted"
            expect_error(lambda: recover.apply(req, op, dict(preview, candidate_sha256="stale")), ValueError, "cas-drift")
            result = execute(action="apply", adapter_name="wb_buyout_observation_recovery_v1",
                             operation_id=op, request=req, expected_prestate=preview["prestate_sha256"],
                             expected_candidate=preview["candidate_sha256"])
            assert result["state"] == "applied" and recover.readback(req, op)["state"] == "applied"
            journal = recover.target(req, op)[2]
            recorded = journal.read_text()
            journal.write_text(json.dumps(dict(json.loads(recorded), rows={})))
            assert recover.readback(req, op)["state"] == "ambiguous"
            journal.write_text(recorded)
            expect_error(lambda: recover.preview(req, op+"2"), ValueError, "already-covered")
            request = dict(mode=recovery.MODE, dates=[day, proxy], buyout_dates=[day], proxy_dates=[proxy],
                           audited_nm_ids_by_date={day: ids, proxy: ids}, runtime_sha="a"*40,
                           storage_manifest_sha256="b"*64, runtime_contract_sha256="c"*64,
                           supplier_identity_sha256="d"*64)
            _buyout_history(root, rt, day, proxy, request, recovery, repair, sales_history)


@contextmanager
def _unlocked():
    yield


def _buyout_history(root, rt, day, proxy, request, recovery, repair, sales_history):
    catalog, originals = setup_units()
    rows = catalog["rows"]
    units = {d: dict(deepcopy(originals[DAYS[0]]), date=d, dated_group_ids={"100": "group:old", "101": "group:old"})
             for d in (day, proxy)}
    renderers = {}
    def add(scope, metric, value, fmt="rub"):
        rid = scope + "|" + metric
        row = deepcopy(rows["TOTAL|stock"])
        row.update(row_id=rid, group_id="group:old" if scope.startswith("GROUP") else "group:current",
                   row_kind=scope.split(":")[0].lower())
        row["values"]["metric_key"] = [metric]
        rows[rid] = row
        catalog["order"].append(rid)
        for d, unit in units.items():
            cell = repair._estimate_cell(d, value or 0, fmt, "Исходное предупреждение")
            renderers[cell[4]] = cell[3]
            if value is None:
                cell[:2] = ["", "—"]
            unit["cells"][rid] = cell
            unit["members"].append(rid)
    for scope in ("SKU:100", "SKU:101", "GROUP:old", "TOTAL"):
        add(scope, "buyoutPercent", None, "percent")
        if scope.startswith("SKU"):
            values = (100, 1, 0, 0, 91, 1, 100) if scope == "SKU:100" else (0, 0, None, 9.5, -9.5, None, None)
            for key, value in zip(("orderSum", "orderCount", "our_wb_unit_cost_rub", "ads_sum",
                                   "proxy_profit_4_rub", "proxy_margin_4_pct", "proxy_margin_per_unit_rub"), values):
                add(scope, key, value, "percent" if "pct" in key else "rub_per_unit" if "per_unit" in key else "rub")
        else:
            add(scope, "total_proxy_profit_4_rub", 81.5)
            add(scope, "proxy_margin_4_pct_total", 81.5/91, "percent")
            add(scope, "proxy_margin_per_unit_rub_total", 81.5/0.91, "rub_per_unit")
    catalog["presentation"] = {"renderers": [dict(renderer_id=r, formatter_id=f) for r, f in renderers.items()]}
    source = HistoryStore(root/"history")
    vector = vector_for(units)
    def write(compile_day):
        return source.update(vector=vector, catalog=catalog, compile_day=compile_day, revalidate=lambda:vector,
                             business_date="2026-12-22")
    sale = "TOTAL|" + sales_history.sales.TOTAL
    entry = dict(contract=sales_history.sales.CONTRACT, day=day, cells={sale: [[120]+[""]*15, {"status":"ready"}]})
    identity = sales_history.sales.fingerprint(entry)
    (source.root/"daily-sales").mkdir(parents=True)
    def sales_writer(store, refs, catalogs, md):
        _atomic(source.root/"daily-sales"/(identity+".json"), entry)
        return {day: dict(day=refs[day], ref=identity)}, None
    source.daily_sales_writer = sales_writer
    request["expected_base_edition"] = write(lambda d: deepcopy(units[d]))["edition_id"]
    authority, inputs = recovery.accepted_reports(request)
    def project(d, obj):
        return recovery.project_estimates(d, obj, catalog, [100, 101], inputs[d])
    damaged = deepcopy(units[proxy])
    damaged["cells"]["TOTAL|total_proxy_profit_4_rub"][0] += 1
    expect_error(lambda: project(proxy, damaged), ValueError, "baseline-drift")
    missing = deepcopy(units[day])
    del missing["dated_group_ids"]["101"]
    expect_error(lambda: project(day, missing), ValueError, "dated-groups-incomplete")
    patches = {d: project(d, unit) for d, unit in units.items()}
    assert sorted(patches[day]) == ["GROUP:old|buyoutPercent", "SKU:100|buyoutPercent", "TOTAL|buyoutPercent"]
    assert patches[day]["TOTAL|buyoutPercent"][0] == 0.8
    assert patches[proxy]["TOTAL|total_proxy_profit_4_rub"][0] == 70.5
    assert patches[proxy]["GROUP:old|proxy_margin_per_unit_rub_total"][0] == 70.5/0.8
    request["expected_row_ids_by_date"] = {d: sorted(values) for d, values in patches.items()}
    class Adapter(WebSourceHistoryRepairAdapter):
        def targets(self, request, operation_id):
            return root, source, HistoryStore(root/"out"), root/"journal.json", root/"contract", {"formula_epoch":"test"}
        def check_window(self, request, runtime):
            pass
    adapter = Adapter()
    op = "publish-buyout-test"
    before = adapter.preview(request, op)
    with patch("apps.web_vitrina_source_history_repair.runtime_storage_admission"):
        adapter.apply(request, op, before)
    assert adapter.readback(request, op)["state"] == "applied"
    rendered = {sale: {"values": {"metric_key": [sales_history.sales.TOTAL]}, "cells": {day: [""]*16}}}
    sales_history.overlay(source, source.edition(), rendered, day)
    assert rendered[sale]["cells"][day][0] == 120
    for index in range(2):
        vector["dates"][proxy] = digest(["new-native", index])
        def compile_day(d):
            unit = deepcopy(units[d])
            repair.reapply_buyout_week(rt, unit, catalog, source.edition()["buyout_proxy_weeks"][d])
            return unit
        assert write(compile_day)["recomputes"] == 1
        blob = object_rows(source, source.edition()["days"][proxy])[0]["TOTAL|total_proxy_profit_4_rub"]
        assert json.loads(zlib.decompress(blob))[0] == 70.5


if __name__=='__main__':main()
