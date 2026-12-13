#!/usr/bin/env python3
"""Chromium: update status stays live; full recovery is explicit and single-flight."""

import json
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from playwright.sync_api import sync_playwright, expect
from packages.adapters.registry_upload_http_entrypoint import _render_sheet_vitrina_web_vitrina_ui

BASE = 'http://127.0.0.1:8217'
WAREHOUSES = '/v1/sheet-vitrina-v1/warehouses'


def main():
    html = _render_sheet_vitrina_web_vitrina_ui(read_path='/read', operator_path='/operator',
        refresh_path='/refresh', job_path='/job', user_config_key='warehouse-browser',
        allowed_sections=['supply'], active_tab='warehouses')
    sync_reads, recovery_reads, posts, errors = [], [], [], []
    mode = {'status':'never', 'run_id':'', 'version':'v0', 'fail_recovery':False,
            'fail_status':False, 'lose_post':False}
    recovery = {'contract_name':'warehouse_recovery_policy_v1', 'status':'ready',
        'capacity':{'available_after_reservations_bytes':2048},
        'retention':{'retained_t2_count':1, 'retained_t2_bytes':1024,
            'policy':{'t2_max_count':5, 't2_max_bytes':4096},
            'projection':{'thirty_day_headroom_bytes':8192}},
        'writer':{'state':'idle'}, 'timer':{'state':'active'},
        'orphan_scanner':{'orphan_count':0},
        'operations':[{'operation_id':'verified-operation','operation_kind':'fixture',
            'tier':'T2','lifecycle':'completed','next_action':'none',
            'artifacts':[{'sha256':'sha256:full-read-proof'}],
            'rollback':{'available':True,'expires_at':'2026-12-14T12:00:00Z'}}]}

    def status():
        running = mode['status'] in {'running','queued'}
        return {'status':mode['status'], 'run_id':mode['run_id'] or None,
            'functional_version_id':mode['version'], 'can_start_new':not running,
            'request_accepted':True if mode['run_id'] else None,
            'user_status':'Пересчёт идёт' if running else 'Проверенный статус: ' + mode['status'],
            'durable_journal':{'automatic_updates':{'status':'success'},
                'active_version':{'version_id':mode['version'],'business_effective_date':'2026-12-13'},
                'manual_updates':{'functional_version_id':mode['version']},
                'phases':[{'phase_key':'warehouse','status':mode['status']}],
                'last_good_retained':True}}

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(viewport={'width':1440,'height':1000})
        page = context.new_page()
        page.on('pageerror',lambda error: errors.append(str(error)))
        # Hold responses in the real browser promise queue, while unrelated
        # requests/navigation continue. No external request is ever continued.
        context.add_init_script("""
            window.__warehouseReads={syncActive:0,syncMax:0,recoveryActive:0,recoveryMax:0,
                syncDelay:160,recoveryDelay:350};
            const originalFetch=window.fetch.bind(window), originalTimeout=window.setTimeout.bind(window);
            window.setTimeout=(fn,ms,...args)=>originalTimeout(fn,ms===5000?60:ms,...args);
            window.fetch=function(input,options){
                const path=new URL(String(input),location.href).pathname;
                const key=path.endsWith('/warehouses/sync/status')?'sync':path.endsWith('/warehouses/recovery')?'recovery':null;
                if(!key)return originalFetch(input,options);
                const stats=window.__warehouseReads;
                stats[key+'Active']++;stats[key+'Max']=Math.max(stats[key+'Max'],stats[key+'Active']);
                return originalFetch(input,options).then(response=>new Promise(resolve=>
                    originalTimeout(()=>resolve(response),stats[key+'Delay']))).finally(()=>stats[key+'Active']--);
            };
        """)

        def route(r):
            req=r.request; url=urlsplit(req.url); path=url.path
            if path=='/page':
                r.fulfill(content_type='text/html',body=html);return
            if path==WAREHOUSES+'/sync/status':
                sync_reads.append(parse_qs(url.query))
                r.fulfill(status=500 if mode['fail_status'] else 200,content_type='application/json',
                          body=json.dumps({'error':'status unavailable'} if mode['fail_status'] else status()));return
            if path==WAREHOUSES+'/recovery':
                recovery_reads.append(req.url)
                if 'invalid' in mode:
                    r.fulfill(status=200, content_type='application/json', body=mode['invalid'])
                    return
                r.fulfill(status=500 if mode['fail_recovery'] else 200,content_type='application/json',
                          body=json.dumps({'error':'full check unavailable'} if mode['fail_recovery'] else recovery));return
            if path==WAREHOUSES+'/sync' and req.method=='POST':
                posts.append(req.post_data_json)
                mode.update(status='running',run_id='run-'+str(len(posts)),version='v'+str(len(posts)))
                if mode['lose_post']:r.abort('failed')
                else:r.fulfill(content_type='application/json',body=json.dumps({**status(),'request_accepted':None}))
                return
            if path.startswith(WAREHOUSES+'/'):
                key=path.rsplit('/',1)[-1]
                payload={'warehouse':{'warehouse_key':key,'warehouse_name':'Расхождения'},
                         'summary':{},'balances':[],'documents':[],'unmatched_rows':[]}
            else:payload={'status':'ready','items':[],'rows':[],'groups':[],'available_sections':[]}
            r.fulfill(content_type='application/json',body=json.dumps(payload))

        context.route('**/*',route)
        try:
            page.goto(BASE+'/page?tab=warehouses&warehouse=wb_acceptance_discrepancy')
            update=page.locator('[data-warehouse-key="update"]')
            expect(update).to_be_visible()
            expect(page.locator('[data-warehouse-detail-view]')).to_be_visible()
            update.evaluate('(button)=>{button.click();button.click();button.click();}')
            expect(page.locator('[data-warehouse-update-status]')).to_contain_text('Проверенный статус: never')
            assert len(sync_reads)==1, sync_reads
            assert not recovery_reads and not posts
            expect(page.locator('[data-warehouse-recovery-status]')).to_have_text('Не загружено')
            refresh=page.locator('[data-warehouse-recovery-refresh]')
            expect(refresh).to_be_visible()
            refresh.click()
            expect(refresh).to_be_disabled()
            refresh.evaluate('(button)=>{button.dispatchEvent(new Event("click"));button.dispatchEvent(new Event("click"));}')
            update.click()  # Another sync read cannot implicitly restart recovery.
            expect(page.locator('[data-warehouse-recovery-status]')).to_have_text('Policy ready')
            assert len(recovery_reads)==1, recovery_reads
            expect(page.locator('[data-warehouse-recovery-capacity]')).to_contain_text('2.0 KiB')
            expect(page.locator('[data-warehouse-recovery-operations]')).to_contain_text('verified-operation')
            assert json.loads(page.locator('[data-warehouse-recovery-technical]').text_content())==recovery

            # The mutation still submits exactly once. Its changed status
            # invalidates a prior green recovery indication without a new GET.
            start=page.locator('[data-warehouse-update-start]')
            expect(start).to_be_enabled()
            # A previous latest-status read may finish after a new accepted
            # submission. It must neither erase its receipt nor replace it.
            update.click()
            page.wait_for_function('window.__warehouseReads.syncActive>0')
            start.evaluate('(button)=>{button.click();button.click();}')
            expect(start).to_be_disabled()
            expect(page.locator('[data-warehouse-update-status]')).to_contain_text('Пересчёт идёт')
            expect(page.locator('[data-warehouse-recovery-status]')).to_have_text('Нужно проверить заново')
            assert len(posts)==1 and len(recovery_reads)==1
            page.wait_for_function("JSON.parse(localStorage.getItem('warehouse-current-sync-v1:warehouse-browser')||'{}').run_id==='run-1'")
            assert page.evaluate("JSON.parse(localStorage.getItem('warehouse-current-sync-v1:warehouse-browser')).request_key")==posts[0]['request_key']
            reads_before=len(sync_reads)
            page.wait_for_function('window.__warehouseReads.syncActive>0')
            page.evaluate('window.__warehouseReads.recoveryDelay=650')
            refresh.click()
            mode.update(status='success',version='v-complete')
            page.wait_for_function("document.querySelector('[data-warehouse-update-status]').textContent.includes('success')")
            expect(page.locator('[data-warehouse-recovery-status]')).to_have_text('Нужно проверить заново')
            assert len(sync_reads)>reads_before and len(recovery_reads)==2
            assert page.evaluate('window.__warehouseReads.syncMax')==1
            assert page.evaluate('window.__warehouseReads.recoveryMax')==1
            expect(start).to_be_enabled()
            expect(page.locator('[data-warehouse-recovery-freshness]')).to_contain_text('Статус пересчёта изменился')

            page.evaluate('window.__warehouseReads.recoveryDelay=40')
            refresh.click()
            expect(page.locator('[data-warehouse-recovery-status]')).to_have_text('Policy ready')
            for invalid in ('{"status":', '{}', json.dumps(dict(recovery, contract_name='other')),
                            json.dumps(dict(recovery, status='unknown')), json.dumps(dict(recovery, capacity={})),
                            json.dumps(dict(recovery, retention=dict(recovery['retention'], policy=None))),
                            json.dumps(dict(recovery, retention=dict(recovery['retention'], projection=None)))):
                mode['invalid']=invalid
                refresh.click()
                expect(page.locator('[data-warehouse-recovery-status]')).to_have_text('Status недоступен')
                expect(refresh).to_be_enabled()
                expect(page.locator('[data-warehouse-recovery-operations]')).to_contain_text('verified-operation')
                expect(page.locator('[data-warehouse-recovery-capacity]')).to_contain_text('2.0 KiB')
                del mode['invalid']
                refresh.click()
                expect(page.locator('[data-warehouse-recovery-status]')).to_have_text('Policy ready')
            mode['fail_recovery']=True
            refresh.click()
            expect(page.locator('[data-warehouse-recovery-status]')).to_have_text('Status недоступен')
            expect(refresh).to_be_enabled()
            expect(page.locator('[data-warehouse-recovery-operations]')).to_contain_text('verified-operation')
            mode['fail_recovery']=False
            refresh.click()
            expect(page.locator('[data-warehouse-recovery-status]')).to_have_text('Policy ready')
            mode['fail_status']=True
            recovery_before=len(recovery_reads)
            update.click()
            expect(page.locator('[data-warehouse-update-status]')).to_contain_text('Состояние не подтверждено')
            expect(start).to_be_disabled()
            expect(page.locator('[data-warehouse-recovery-status]')).to_have_text('Нужно проверить заново')
            mode['fail_status']=False
            update.click()
            expect(start).to_be_enabled()
            assert len(recovery_reads)==recovery_before
            refresh.click()
            expect(page.locator('[data-warehouse-recovery-status]')).to_have_text('Policy ready')

            # Ambiguous submission remains exact-ID GET-only on re-entry and
            # reload, with no automatic expensive recovery request.
            mode['lose_post']=True
            start.click()
            expect(page.locator('[data-warehouse-update-status]')).to_contain_text('Пересчёт идёт')
            assert len(posts)==2
            owner=posts[-1]['request_key']
            assert any(query.get('request_key')==[owner] for query in sync_reads), sync_reads
            recovery_before=len(recovery_reads)
            page.reload()
            expect(page.locator('[data-warehouse-update-status]')).to_contain_text('Пересчёт идёт')
            assert len(posts)==2 and len(recovery_reads)==recovery_before
            assert sync_reads[-1].get('run_id')==['run-2'],sync_reads[-1]
            expect(start).to_be_disabled()
            expect(page.locator('[data-warehouse-recovery-status]')).to_have_text('Не загружено')
            assert all(url==BASE+WAREHOUSES+'/recovery' for url in recovery_reads),recovery_reads
            page.set_viewport_size({'width':560,'height':900})
            expect(refresh).to_be_visible()
            assert refresh.evaluate('button=>button.getBoundingClientRect().width<=document.documentElement.clientWidth')
            assert not errors, errors
        finally:
            context.close();browser.close()
    print('warehouse_update_lazy_recovery_browser: OK; entry/polls recovery=0, explicit full read single-flight, stale green blocked, exact request recovery, no duplicate POST')


if __name__=='__main__':main()
