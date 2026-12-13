"""Native catalog UI integration on a synthetic catalog or a supplied frozen snapshot.
Run: python -m apps.sku_catalog_snapshot_ui_smoke --snapshot /path/slice.json --evidence /path/evidence
The supplied export and all readback artifacts remain outside Git. No WB requests.
"""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import os
from unittest.mock import patch
import sqlite3
import subprocess
import threading
import time
from tempfile import TemporaryDirectory
from urllib.parse import urlparse
from uuid import uuid4
from playwright.sync_api import expect,sync_playwright
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.ff_pool_surfaces_browser_smoke import _reserve_free_port
from apps.sheet_vitrina_v1_settings_sources_sessions_browser_smoke import _launch_chromium
from apps.nomenclature_activation_intents_smoke import fixture
from packages.adapters.registry_upload_http_entrypoint import DEFAULT_SETTINGS_UI_PATH,DEFAULT_NOMENCLATURE_PATH,DEFAULT_SKU_GROUPS_PATH,DEFAULT_UPLOAD_PATH,DEFAULT_SHEET_PLAN_PATH,DEFAULT_SHEET_STATUS_PATH,DEFAULT_SHEET_OPERATOR_UI_PATH,build_registry_upload_http_server
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
from packages.contracts.registry_upload_http_entrypoint import RegistryUploadHttpEntrypointConfig

NOW='2026-12-04T14:00:00Z'
def insert_rows(conn,table,rows):
    for row in rows:
        names=list(row)
        conn.execute('INSERT INTO '+table+' ('+','.join(names)+') VALUES ('+','.join('?' for _ in names)+')',[row[k] for k in names])

def run(snapshot_path,evidence):
    snapshot=json.loads(snapshot_path.read_text());tables=snapshot['tables']
    original=tables['sheet_vitrina_v1_nomenclature_items'];original_groups=tables['sheet_vitrina_v1_sku_groups']
    ids={row['item_id'] for row in original};counts=Counter(row['product_type'] for row in original)
    target=next(row for row in original if row['nm_id']==497415593);item_id=target['item_id']
    evidence.mkdir(parents=True,exist_ok=True)
    report={'sha':subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),'fixture_sha256':hashlib.sha256(snapshot_path.read_bytes()).hexdigest(),'fixture_observed_at':snapshot['observed_at'],'sku_ids':sorted(ids),'groups':dict(counts),'checks':{},'writes':[]}
    with TemporaryDirectory(prefix='sku-97-ui-') as tmp:
        runtime=fixture(Path(tmp),facilities=0)
        with sqlite3.connect(runtime.db_path) as conn:
            from packages.application.nomenclature_activation_intents import ensure_schema
            ensure_schema(conn)
            for table in ('sheet_vitrina_v1_nomenclature_items','sheet_vitrina_v1_sku_groups','sheet_vitrina_v1_nomenclature_activation_intents'):
                insert_rows(conn,table,tables[table])
        entry=RegistryUploadHttpEntrypoint(runtime_dir=runtime.runtime_dir,runtime=runtime,activated_at_factory=lambda:NOW)
        config=RegistryUploadHttpEntrypointConfig(host='127.0.0.1',port=_reserve_free_port(),upload_path=DEFAULT_UPLOAD_PATH,sheet_plan_path=DEFAULT_SHEET_PLAN_PATH,sheet_refresh_path='/v1/sheet-vitrina-v1/refresh',sheet_status_path=DEFAULT_SHEET_STATUS_PATH,sheet_operator_ui_path=DEFAULT_SHEET_OPERATOR_UI_PATH,runtime_dir=runtime.runtime_dir)
        server=build_registry_upload_http_server(config,entrypoint=entry);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        base=f'http://127.0.0.1:{config.port}';url=base+DEFAULT_SETTINGS_UI_PATH+'?embedded=1'
        try:
            with sync_playwright() as pw:
                browser=_launch_chromium(pw);context=browser.new_context(viewport={'width':1280,'height':800});page=context.new_page();errors=[];external=[]
                page.on('pageerror',lambda e:errors.append(str(e)))
                delayed_readback = {'enabled': False, 'request': None}
                older_read = {'capture': False, 'request': None, 'response': None}
                def route(r):
                    parsed=urlparse(r.request.url);path=parsed.path
                    if parsed.hostname not in ('127.0.0.1','localhost'):external.append(r.request.url);r.abort();return
                    if older_read['capture'] and path == DEFAULT_NOMENCLATURE_PATH and r.request.method == 'GET':
                        older_read.update(capture=False, request=r, response=r.fetch())
                        return
                    if delayed_readback['enabled'] and path == DEFAULT_NOMENCLATURE_PATH and r.request.method == 'GET':
                        delayed_readback['request'] = r
                        delayed_readback['enabled'] = False
                        return
                    if path.startswith(DEFAULT_NOMENCLATURE_PATH) or path.startswith(DEFAULT_SKU_GROUPS_PATH):
                        if r.request.method in ('POST','PATCH','DELETE'):
                            report['writes'].append({'path':path,'method':r.request.method,'expected_header':r.request.headers.get('x-operator-expected-revision'),'body':r.request.post_data_json if r.request.post_data else None})
                        r.continue_();return
                    if path.startswith('/v1/'):
                        r.fulfill(status=200,content_type='application/json',body=json.dumps({'status':'ok','documents':[],'facilities':[],'jobs':[]}));return
                    r.continue_()
                page.route('**/*',route)
                def read():
                    response=page.request.get(base+DEFAULT_NOMENCLATURE_PATH+'?visibility=all');assert response.ok,response.text();return response.json()
                def item():return next(row for row in read()['items'] if row['item_id']==item_id)
                def close_receipt():
                    assert page.locator('dialog.ff-operation-popup[open]').count() == 0
                    popup=page.locator('#nomenclatureAcceptance');expect(popup).to_be_visible()
                    popup.get_by_role('button',name='Закрыть',exact=True).click()
                def set_date(day):page.locator('#nomenclatureDate').fill(day);page.locator('#nomenclatureDate').dispatch_event('change')
                def filtered_target():page.locator('#nomenclatureVisibility').select_option('all');page.locator('#nomenclatureFilter').fill(str(target['nm_id']))
                def change(field,value, *, verify_pending=False):
                    if verify_pending:
                        older_read['capture'] = True
                        page.locator('[data-settings-group-button="directories"]').click()
                        deadline = time.monotonic() + 5
                        while older_read['response'] is None and time.monotonic() < deadline:
                            page.wait_for_timeout(20)
                        assert older_read['response'] is not None
                    delayed_readback['enabled'] = verify_pending
                    control=page.locator('#nomenclatureRows [data-inline-field="'+field+'"]')
                    if isinstance(value,bool):control.set_checked(value)
                    else:control.select_option(value)
                    if verify_pending:
                        close_receipt()
                        expect(control).to_be_disabled()
                        expect(page.locator('#nomenclatureDate')).to_be_disabled()
                        deadline = time.monotonic() + 5
                        while delayed_readback['request'] is None and time.monotonic() < deadline:
                            page.wait_for_timeout(20)
                        assert delayed_readback['request'] is not None
                        patch_count = len(report['writes'])
                        delayed_readback['request'].fulfill(status=503, content_type='application/json',
                                                            body=json.dumps({'error':'test read temporarily unavailable'}))
                        retry = page.get_by_role('button', name='Перечитать справочник')
                        expect(retry).to_be_visible()
                        expect(control).to_be_disabled()
                        expect(page.locator('#nomenclatureMessage')).to_contain_text('Изменение сохранено')
                        retry.click()
                        expect(control).to_be_enabled()
                        expect(control).to_have_value(value)
                        older_read['request'].fulfill(response=older_read['response'])
                        page.wait_for_load_state('networkidle')
                        expect(control).to_have_value(value)
                        report['checks']['out_of_order_catalog_read'] = 'older GET cannot replace accepted revision'
                        assert len(report['writes']) == patch_count, 'retry must only read'
                        report['checks']['receipt_before_readback'] = '503 keeps stale edits locked until successful GET'
                    else:
                        expect(page.locator('#nomenclatureMessage')).to_have_class('message success')
                        close_receipt()
                page.goto(url);page.wait_for_function("document.documentElement.dataset.settingsReady==='true'")
                expect(page.locator('#skuPageCount')).to_have_text('1–25 из 97 SKU')
                initial=read();assert {row['item_id'] for row in initial['items']}==ids
                assert all(row.get('operator_source_revision','').startswith('sha256:') for row in initial['items'])
                assert all(row.get('operator_source_revision','').startswith('sha256:') for row in initial['sku_groups'])
                missing_usage=[row['group_key'] for row in initial['sku_groups'] if 'usage_count' not in row]
                assert not missing_usage and all(g['usage_count'] == counts[g['group_key']] for g in initial['sku_groups'])
                report['checks']['initial_get']={'count':len(initial['items']),'same_97_ids':True,'catalog_version':initial['catalog_version'],'item_CAS':True,'group_CAS':True,'missing_usage_count':missing_usage}
                report['initial_groups']=initial['sku_groups']
                for scope,number in [('visible',sum(not row['is_hidden'] for row in original)),('hidden',sum(bool(row['is_hidden']) for row in original)),('pending',sum(not row['product_type'] or row['product_type']=='other' for row in original))]:
                    page.locator('#nomenclatureVisibility').select_option(scope)
                    expect(page.locator('#skuPageCount')).to_have_text(f'1–{min(25,number)} из {number} SKU' if number else '0 SKU')
                page.locator('#nomenclatureVisibility').select_option('all')
                report['checks']['initial_scope_counts']={'visible':sum(not row['is_hidden'] for row in original),'hidden':sum(bool(row['is_hidden']) for row in original),'pending':sum(not row['product_type'] or row['product_type']=='other' for row in original)}
                page.screenshot(path=str(evidence/'01-97-sku-desktop.png'),full_page=True)
                page.locator('#skuChildGroups').click()
                for group in initial['sku_groups']:
                    row=page.locator('#skuGroupRows tr[data-group-key="'+group['group_key']+'"]')
                    expect(row.locator('td').nth(2)).to_have_text(str(counts[group['group_key']]))
                report['checks']['displayed_group_counts']=dict(counts)
                group_before=next(g for g in initial['sku_groups'] if g['group_key']=='anti_spy')
                page.locator('#skuGroupRows tr[data-group-key="anti_spy"] [data-summary-group-field="display_order"]').fill('30')
                page.locator('#skuGroupRows tr[data-group-key="anti_spy"] [data-summary-group-field="display_order"]').dispatch_event('change')
                expect(page.locator('#skuGroupsMessage')).to_have_text('Группа сохранена.');close_receipt()
                group_write=report['writes'][-1]
                assert json.loads(group_write['expected_header'])==group_before['operator_source_revision']
                rejected=page.request.patch(base+DEFAULT_SKU_GROUPS_PATH+'/anti_spy',data={'display_order':31,'_operator_request_id':'opsku_'+uuid4().hex,'_operator_expected_revision':group_before['operator_source_revision']})
                assert rejected.status==400 and 'source_version_changed' in rejected.text(),rejected.text()
                assert runtime.load_sku_group('anti_spy')['display_order']==30
                report['checks']['native_group_CAS']={'UI_expected_matches_initial':True,'stale_status':rejected.status,'stale_not_applied':True}
                page.screenshot(path=str(evidence/'02-groups-counts.png'),full_page=True)
                page.locator('#skuChildItems').click();filtered_target();set_date('2026-12-01')
                expect(page.locator('#nomenclatureRows [data-inline-field="in_assortment"]')).to_have_value('')
                change('in_assortment','true',verify_pending=True);change('completeness_rule','stock_or_order')
                set_date('2026-12-02');change('completeness_rule','always')
                set_date('2026-12-03');change('in_assortment','false');change('completeness_rule','never')
                set_date('2026-12-04');change('in_assortment','');change('completeness_rule','')
                set_date('2026-12-06');change('in_assortment','true')
                expected=[{'effective_date':'2026-12-01','in_assortment':True,'completeness_rule':'stock_or_order'},{'effective_date':'2026-12-02','completeness_rule':'always'},{'effective_date':'2026-12-03','in_assortment':False,'completeness_rule':'never'},{'effective_date':'2026-12-04','in_assortment':None,'completeness_rule':None},{'effective_date':'2026-12-06','in_assortment':True}]
                assert item()['assortment_history']==expected,item()['assortment_history']
                for day,membership,rule in [('2026-11-30','',''),('2026-12-01','true','stock_or_order'),('2026-12-02','true','always'),('2026-12-03','false','never'),('2026-12-04','',''),('2026-12-05','',''),('2026-12-06','true','')]:
                    set_date(day)
                    expect(page.locator('#nomenclatureRows [data-inline-field="in_assortment"]')).to_have_value(membership)
                    expect(page.locator('#nomenclatureRows [data-inline-field="completeness_rule"]')).to_have_value(rule)
                report['checks']['dated_native_readback']={'item_id':item_id,'nm_id':target['nm_id'],'history':expected,'all_three_rules':True,'past_unknown':True,'future_not_applied_early':True}
                for day,scope,count in [('2026-12-01','in',1),('2026-12-01','out',0),('2026-12-03','out',1),('2026-12-03','in',0),('2026-12-04','in',0),('2026-12-04','out',0)]:
                    page.locator('#nomenclatureVisibility').select_option('all');set_date(day);page.locator('#nomenclatureVisibility').select_option(scope)
                    expect(page.locator('#nomenclatureRows [data-card-item]')).to_have_count(count)
                filtered_target();change('visible_in_table',False)
                hidden_read=item();assert hidden_read['visible_in_table'] is False and hidden_read['assortment_history']==expected
                change('visible_in_table',True)
                report['checks']['scopes_and_visibility_independent']=True
                # Native modal source revision is pinned at opening, even if another writer changes it.
                page.locator('#nomenclatureRows [data-card-item]').click();before=item()
                concurrent=page.request.patch(base+DEFAULT_NOMENCLATURE_PATH+'/'+item_id,data={'tags':['правка второго редактора'],'_operator_request_id':'opsku_'+uuid4().hex,'_operator_expected_revision':before['operator_source_revision']})
                assert concurrent.ok,concurrent.text()
                page.locator('#skuCardBody [data-field="tags_text"]').fill('ручная, с запятой\nвторая метка')
                page.locator('#skuCardBody [data-save-item]').click()
                expect(page.locator('#nomenclatureMessage')).to_contain_text('source_version_changed')
                assert item()['tags']==['правка второго редактора']
                # Refresh the native source, then save the intended tags and re-read actual storage.
                page.reload();page.wait_for_function("document.documentElement.dataset.settingsReady==='true'");page.wait_for_load_state("networkidle")
                expect(page.locator('#nomenclatureAcceptance')).to_be_hidden()
                expect(page.locator('dialog.ff-operation-popup[open]')).to_have_count(0)
                filtered_target()
                page.locator('#nomenclatureRows [data-card-item]').click()
                page.locator('#skuCardBody [data-field="tags_text"]').fill('ручная, с запятой\nвторая метка')
                page.locator('#skuCardBody [data-save-item]').click();expect(page.locator('#nomenclatureMessage')).to_have_text('Справочник сохранён.');close_receipt()
                assert item()['tags']==['ручная, с запятой','вторая метка']
                report['checks']['native_modal_CAS_and_tags']={'stale_not_applied':True,'tags':item()['tags']}
                # Restore the unchanged page/filter/scroll/focus when dismissing a card.
                page.locator('#nomenclatureFilter').fill('');page.locator('#nomenclatureVisibility').select_option('all')
                page.locator('#skuNextPage').click();page.locator('#skuNextPage').click();page.locator('#skuNextPage').click()
                expect(page.locator('#skuPageCount')).to_have_text('76–97 из 97 SKU')
                button=page.locator('#nomenclatureRows [data-card-item]').nth(15);return_id=button.get_attribute('data-card-item');button.scroll_into_view_if_needed()
                wrap=page.locator('#nomenclaturePanel .table-wrap');wrap.evaluate('e=>e.scrollLeft=90')
                saved=page.evaluate("({y:scrollY,x:scrollX,h:document.querySelector('#nomenclaturePanel .table-wrap').scrollLeft})")
                button.click();page.keyboard.press('Escape')
                assert page.evaluate('document.activeElement.dataset.cardItem')==return_id
                assert page.evaluate('scrollY')==saved['y'] and wrap.evaluate('e=>e.scrollLeft')==saved['h']
                expect(page.locator('#skuPageCount')).to_have_text('76–97 из 97 SKU')
                report['checks']['return_position']={'same_page':True,'same_scroll':True,'same_focus_id':return_id}
                page.set_viewport_size({'width':390,'height':330})
                help_button=page.get_by_role('button',name='О показе в таблице',exact=True);help_button.focus();help_button.press('Enter')
                expect(page.locator('#nomenclatureMessage')).to_contain_text('Сбор, суммы и проверка полноты независимы')
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                button.click();rect=page.locator('#skuCardClose').bounding_box();assert rect and rect['y']>=0 and rect['y']+rect['height']<=330
                page.locator('#skuCardDialog').evaluate('e=>e.scrollTop=10000');rect=page.locator('#skuCardClose').bounding_box();assert rect and rect['y']>=0 and rect['y']+rect['height']<=330
                page.screenshot(path=str(evidence/'03-real-card-low-narrow.png'));page.locator('#skuCardClose').click()
                touch=browser.new_context(viewport={'width':390,'height':844},is_mobile=True,has_touch=True);touch_page=touch.new_page();touch_page.route('**/*',route);touch_page.goto(url)
                touch_page.wait_for_function("document.documentElement.dataset.settingsReady==='true'")
                touch_page.get_by_role('button',name='О рабочем ассортименте',exact=True).tap()
                expect(touch_page.locator('#nomenclatureMessage')).to_contain_text('Состав действует с бизнес-даты')
                touch_page.screenshot(path=str(evidence/'04-touch-help.png'));touch.close()
                report['checks']['narrow_help']={'keyboard_Enter':True,'touch_tap':True,'horizontal_table_only':True,'close_visible_at_390x330':True}
                for mode in ('legacy','shadow','unified'):
                    with patch.dict(os.environ, {"WBC_SKU_CATALOG_CYCLE_MODE": mode}):
                        mode_context=browser.new_context(viewport={'width':1280,'height':800});mode_page=mode_context.new_page();mode_page.route('**/*',route);mode_page.goto(url)
                        expect(mode_page.locator('#nomenclatureModeHint')).to_contain_text('после включения unified' if mode in ('legacy','shadow') else 'применяются к строкам витрины')
                        if mode in ('legacy','shadow'):assert 'после включения unified' in mode_page.get_by_role('button',name='О показе в таблице',exact=True).get_attribute('title')
                        mode_context.close()
                report['checks']['cycle_mode_hint']={'legacy':True,'shadow':True,'unified':True,'method':'native API using the selected reader mode'}
                final=read();assert {row['item_id'] for row in final['items']}==ids
                invariants=('nm_id','nomenclature_name','product_type','barcode','barcodes_json','is_active','is_hidden','purchase_price_yuan','factory_box_size','vendor_code')
                with sqlite3.connect(runtime.db_path) as conn:
                    conn.row_factory=sqlite3.Row;actual={row['item_id']:dict(row) for row in conn.execute('SELECT * FROM sheet_vitrina_v1_nomenclature_items')}
                differences=[{'item_id':row['item_id'],'field':key,'before':row.get(key),'after':actual[row['item_id']].get(key)} for row in original for key in invariants if row.get(key)!=actual[row['item_id']].get(key)]
                assert not differences,differences
                assert not errors,errors;assert not external,external
                report['checks']['identity_and_commercial_fields_97_unchanged']=True;report['checks']['external_requests']=external;report['checks']['page_errors']=errors
                report['final_target']=item();report['status']='passed_with_missing_usage_count' if missing_usage else 'passed'
                (evidence/'readback.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
                context.close();browser.close()
        finally:server.shutdown();server.server_close();thread.join(5)
    print(json.dumps({'status':report['status'],'sku_count':len(ids),'checks':list(report['checks']),'missing_usage_count':missing_usage,'evidence':str(evidence)},ensure_ascii=False))

def synthetic_snapshot(directory):
    from packages.application.supplier_shipments import SupplierShipmentsBlock
    source_dir = directory / 'seed'
    source_dir.mkdir()
    runtime = fixture(source_dir, facilities=0)
    block = SupplierShipmentsBlock(runtime=runtime)
    block._ensure_sku_groups_ready()
    with sqlite3.connect(runtime.db_path) as conn:
        conn.row_factory = sqlite3.Row
        for index in range(97):
            nm = 497415593 if index == 0 else 900001000 + index
            group = 'other' if 1 <= index <= 7 else ('clean' if index % 2 else 'anti_spy')
            barcode = str(4600000000000 + index)
            conn.execute("""INSERT INTO sheet_vitrina_v1_nomenclature_items
                (item_id,nm_id,nomenclature_name,is_active,is_hidden,product_type,barcode,barcodes_json,match_key,aliases_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", (f'test-{index}', nm, f'Test SKU {index}', 0,
                int(index >= 76), group, barcode, json.dumps([barcode]), f'{group}|test {index}', '[]', NOW, NOW))
        tables = {name: [dict(row) for row in conn.execute('SELECT * FROM '+name)]
                  for name in ('sheet_vitrina_v1_nomenclature_items','sheet_vitrina_v1_sku_groups')}
        tables['sheet_vitrina_v1_nomenclature_activation_intents'] = []
    source = directory / 'test-catalog.json'
    source.write_text(json.dumps({'observed_at': NOW, 'tables': tables}))
    return source


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--snapshot', type=Path)
    parser.add_argument('--evidence', type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix='sku-ui-input-') as tmp:
        directory = Path(tmp)
        run(args.snapshot or synthetic_snapshot(directory), args.evidence or directory / 'evidence')
