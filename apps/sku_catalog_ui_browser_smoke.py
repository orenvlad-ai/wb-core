"""Compact catalog UI on native local HTTP and synthetic identities only."""
import json,os,threading
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlparse
from playwright.sync_api import expect,sync_playwright
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.ff_pool_surfaces_browser_smoke import _reserve_free_port
from apps.sheet_vitrina_v1_settings_sources_sessions_browser_smoke import _launch_chromium
from apps.nomenclature_activation_intents_smoke import fixture
from packages.adapters.registry_upload_http_entrypoint import DEFAULT_SETTINGS_UI_PATH,DEFAULT_NOMENCLATURE_PATH,DEFAULT_SKU_GROUPS_PATH,DEFAULT_UPLOAD_PATH,DEFAULT_SHEET_PLAN_PATH,DEFAULT_SHEET_STATUS_PATH,DEFAULT_SHEET_OPERATOR_UI_PATH,build_registry_upload_http_server
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
from packages.contracts.registry_upload_http_entrypoint import RegistryUploadHttpEntrypointConfig

NOW='2026-12-04T09:00:00Z'
def run():
    with TemporaryDirectory(prefix='sku-catalog-ui-') as tmp:
        runtime=fixture(Path(tmp),facilities=0)
        entry=RegistryUploadHttpEntrypoint(runtime_dir=runtime.runtime_dir,runtime=runtime,activated_at_factory=lambda:NOW)
        entry.supplier_shipments_block._ensure_sku_groups_ready()
        runtime.save_nomenclature_items_atomic([dict(item_id=f'layout-{i:03}',nm_id=10000+i,barcode=f'46000000{i:05}',product_type='clean',nomenclature_name=f'Clean iPhone {i:03}',match_key=f'clean|test{i}',aliases=[],is_active=False,is_hidden=i==64,created_at=NOW,updated_at=NOW) for i in range(65)])
        config=RegistryUploadHttpEntrypointConfig(host='127.0.0.1',port=_reserve_free_port(),upload_path=DEFAULT_UPLOAD_PATH,sheet_plan_path=DEFAULT_SHEET_PLAN_PATH,sheet_refresh_path='/v1/sheet-vitrina-v1/refresh',sheet_status_path=DEFAULT_SHEET_STATUS_PATH,sheet_operator_ui_path=DEFAULT_SHEET_OPERATOR_UI_PATH,runtime_dir=runtime.runtime_dir)
        server=build_registry_upload_http_server(config,entrypoint=entry);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with sync_playwright() as pw:
                browser=_launch_chromium(pw)
                context=browser.new_context(viewport={'width':1280,'height':800});page=context.new_page();errors=[]
                page.on('pageerror',lambda e:errors.append(str(e)))
                def route(r):
                    if urlparse(r.request.url).hostname != '127.0.0.1':
                        r.abort()
                        return
                    path=urlparse(r.request.url).path
                    if path==DEFAULT_NOMENCLATURE_PATH and r.request.method=='GET':
                        response=r.fetch();data=response.json()
                        for item in data['items']:
                            item.update(tags=['ручная метка'],visible_in_table=True,assortment_history=[{'effective_date':'2026-12-01','in_assortment':True,'completeness_rule':'stock_or_order'},{'effective_date':'2026-12-03','in_assortment':False}])
                        r.fulfill(response=response,json=data);return
                    if path.startswith(DEFAULT_NOMENCLATURE_PATH) or path.startswith(DEFAULT_SKU_GROUPS_PATH):r.continue_();return
                    if path.startswith('/v1/'):
                        r.fulfill(status=200,content_type='application/json',body=json.dumps({'status':'ok','documents':[],'facilities':[],'jobs':[]}));return
                    r.continue_()
                page.route('**/*',route)
                page.goto(f'http://127.0.0.1:{config.port}'+DEFAULT_SETTINGS_UI_PATH+'?embedded=1')
                page.wait_for_function("document.documentElement.dataset.settingsReady==='true'")
                expect(page.locator('#nomenclatureRows [data-card-item]')).to_have_count(25)
                expect(page.locator('#skuPageCount')).to_have_text('1–25 из 65 SKU')
                expect(page.locator('#nomenclaturePanel thead th:visible')).to_have_count(7)
                expect(page.locator('#nomenclaturePanel [data-column="completeness_rule"]')).to_have_count(0)
                expect(page.locator('#nomenclatureColumnOptions')).not_to_contain_text("Когда данные обязательны")
                page.locator('#nomenclatureDate').fill('2026-12-02');page.locator('#nomenclatureDate').dispatch_event('change')
                expect(page.locator('#nomenclatureRows [data-inline-field="in_assortment"]').first).to_have_value('true')
                page.locator('#nomenclatureDate').fill('2026-12-03');page.locator('#nomenclatureDate').dispatch_event('change')
                expect(page.locator('#nomenclatureRows [data-inline-field="in_assortment"]').first).to_have_value('false')
                page.locator('#skuNextPage').click();expect(page.locator('#skuPageCount')).to_have_text('26–50 из 65 SKU')
                button=page.locator('#nomenclatureRows [data-card-item]').nth(20);identity=button.get_attribute('data-card-item')
                button.scroll_into_view_if_needed();before=page.evaluate('window.scrollY');button.click()
                expect(page.locator('#skuCardDialog')).to_be_visible()
                expect(page.locator('#skuCardBody [data-field="tags_text"]')).to_have_value('ручная метка')
                expect(page.locator('#skuCardBody [data-field="barcode"]')).to_have_value('4600000000045')
                page.keyboard.press('Escape')
                expect(page.locator('#skuCardDialog')).not_to_be_visible()
                assert page.evaluate('document.activeElement.dataset.cardItem')==identity
                assert abs(page.evaluate('window.scrollY')-before)<=1
                expect(page.locator('#skuPageCount')).to_have_text('26–50 из 65 SKU')
                page.locator('#skuChildGroups').click();expect(page.locator('#skuGroupsPanel')).to_be_visible()
                assert page.locator('#skuGroupRows [data-summary-group-field="visible_on_site"]').count()>0
                page.locator('#addSkuGroupButton').click()
                editor=page.locator('#skuGroupEditorRows')
                editor.locator('[data-group-field="group_key"]').fill('ui_synthetic')
                editor.locator('[data-group-field="label"]').fill('UI synthetic')
                editor.locator('[data-save-sku-group]').click()
                expect(page.locator('#skuGroupsMessage')).to_have_text('Группа сохранена.')
                assert page.locator('dialog.ff-operation-popup[open]').count() == 0
                page.locator('#nomenclatureAcceptance').get_by_role('button',name='Закрыть',exact=True).click()
                summary=page.locator('#skuGroupRows tr[data-group-key="ui_synthetic"]')
                summary.locator('[data-edit-group]').click()
                editor.locator('[data-group-field="visible_on_site"]').uncheck()
                editor.locator('[data-save-sku-group]').click()
                expect(summary).to_contain_text('Скрыта')
                expect(summary).to_contain_text('Доступна')
                assert page.locator('dialog.ff-operation-popup[open]').count() == 0
                page.locator('#nomenclatureAcceptance').get_by_role('button',name='Закрыть',exact=True).click()
                summary.locator('[data-edit-group]').click()
                page.once('dialog',lambda dialog:dialog.accept())
                editor.locator('[data-disable-sku-group]').click()
                expect(summary).to_have_count(0)
                assert runtime.load_sku_group('ui_synthetic')['is_deleted']
                assert page.locator('dialog.ff-operation-popup[open]').count() == 0
                page.locator('#nomenclatureAcceptance').get_by_role('button',name='Закрыть',exact=True).click()
                page.locator('#skuChildGroups').press('ArrowLeft');expect(page.locator('#nomenclaturePanel')).to_be_visible()
                page.evaluate("document.dispatchEvent(new CustomEvent('wbc:nomenclature-receipt',{detail:{kind:'wb_sync',state:'completed',processing_receipt:{external:{native_result:{sources:{cards:{status:'ok',observed_at:'2026-12-04T10:00:00Z'},wb:{status:'unavailable',observed_at:'2026-12-03T08:00:00Z',error:'Источники временно недоступны'},fbs:{status:'ok',observed_at:'2026-12-04T10:01:00Z'}}}}}}}))")
                expect(page.locator('[data-sync-source="wb"]')).to_contain_text('недоступны · 2026-12-03T08:00:00Z')
                expect(page.locator('[data-sync-source="cards"]')).to_contain_text('прочитаны · 2026-12-04T10:00:00Z')
                page.set_viewport_size({'width':390,'height':330})
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                assert page.locator('#nomenclaturePanel .table-wrap').evaluate('e=>e.scrollWidth>e.clientWidth')
                page.locator('#nomenclatureRows [data-card-item]').first.click()
                rect=page.locator('#skuCardClose').bounding_box();assert rect and rect['y']>=0 and rect['y']+rect['height']<=330
                page.locator('#skuCardBody').evaluate('e=>e.parentNode.scrollTop=1000')
                rect=page.locator('#skuCardClose').bounding_box();assert rect and rect['y']>=0 and rect['y']+rect['height']<=330
                if os.environ.get('WBC_UI_EVIDENCE'):
                    evidence=Path(os.environ['WBC_UI_EVIDENCE']);evidence.mkdir(parents=True,exist_ok=True)
                    page.screenshot(path=str(evidence/'sku-card-narrow.png'))
                    page.locator('#skuCardClose').click();page.set_viewport_size({'width':1280,'height':800});page.screenshot(path=str(evidence/'sku-catalog-compact.png'),full_page=True)
                assert not errors,errors
                context.close();browser.close()
        finally:server.shutdown();server.server_close();thread.join(5)
    print('sku_catalog_ui_browser_smoke: OK (native HTTP, date preview, 65 IDs, pagination, modal focus/scroll, seven columns, group CRUD/hide, partial source display, narrow and low viewport)')
if __name__=='__main__':
    run()
    from apps.sku_catalog_iframe_browser_checks import run as run_iframe
    run_iframe()
