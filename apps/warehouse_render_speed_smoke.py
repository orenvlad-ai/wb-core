#!/usr/bin/env python3
"""Local synthetic warehouse rendering: closed evidence stays out of the DOM."""
from pathlib import Path
import json
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / 'packages/adapters/templates/sheet_vitrina_v1_web_vitrina.html').read_text()


def main():
    helpers = SOURCE[SOURCE.index('    const warehouseNumberFormatter'):SOURCE.index('    function stopWarehouseCurrentSyncPolling()')]
    setup = r'''
const state={warehouses:{balanceDetails:{}}};
const warehouseDocumentFilters=null,ffInventoryDate=null,ffOverheadDate=null;
const warehouseTitleNode=null,warehouseMetaNode=null,warehouseStatusNode=null,warehouseStatusDetailNode=null;
const warehouseSummaryNode=document.getElementById('summary'),warehouseBalancesNode=document.getElementById('balances');
const warehouseDocumentsNode=null,warehouseUnmatchedCard=document.getElementById('unmatched-card'),warehouseUnmatchedNode=document.getElementById('unmatched');
function escapeHtml(value){return String(value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function recoverFfWorkflows(){} function warehouseBusinessDateToday(){return '2026-12-13';}
'''
    fixture = r'''
[warehouseBalancesNode,warehouseUnmatchedNode].forEach(node=>node.addEventListener('toggle',revealWarehouseInlineEvidence,true));
const evidence={items:Array.from({length:20},(_,i)=>({document:'Документ '+i,quantity_source:'<снимок>',quantity_contribution:'12'}))};
const payload={status:'ready',warehouse:{warehouse_key:'wb_acceptance_discrepancy',total_quantity:5000},
 balances:Array.from({length:120},(_,i)=>({nm_id:i+1,line_id:String(i),warehouse_key:'wb',quantity:1.5,average_unit_cost_rub:150.2,capital_rub:225.3})),
 unmatched_doprinato:Array.from({length:1500},(_,i)=>({source_id:'источник '+i,nm_id:i+1,business_date:'2026-12-13',quantity:7,matched_quantity:2,human_evidence:evidence,provenance:{fixture:i}}))};
window.fixturePayload=payload;
window.renderFixture=()=>{const start=performance.now();renderWarehousePayload(payload);return {ms:performance.now()-start,nodes:document.querySelectorAll('*').length};};
'''
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content('<div id="summary"></div><table><tbody id="balances"></tbody></table><div id="unmatched-card"><table><tbody id="unmatched"></tbody></table></div>')
            page.add_script_tag(content=setup + helpers + fixture)
            fast = page.evaluate('renderFixture()')
            assert page.locator('#balances > tr').count() == 120
            assert page.locator('#unmatched > tr').count() == 1500
            assert page.locator('.warehouse-evidence-item').count() == 0
            first = page.locator('[data-warehouse-inline-evidence]').first
            first.evaluate('(node)=>node.open=true')
            page.wait_for_function("document.querySelectorAll('.warehouse-evidence-item').length===20")
            assert first.inner_html() == page.evaluate("(()=>{const node=document.createElement('div');node.innerHTML=warehouseEvidenceDetails(fixturePayload.unmatched_doprinato[0].human_evidence,'Основание',fixturePayload.unmatched_doprinato[0].provenance);return node.firstElementChild.innerHTML;})()")
            first.evaluate('(node)=>{node.open=false;node.open=true;}')
            assert page.locator('.warehouse-evidence-item').count() == 20
            assert page.locator('.warehouse-evidence-item').first.inner_text().find('<снимок>') >= 0
            # Same warehouse formatting values as the former per-call formatters.
            assert page.evaluate("warehouseNumber(1234.5678)===new Intl.NumberFormat('ru-RU',{maximumFractionDigits:3}).format(1234.5678)")
            assert page.evaluate("warehouseMoney(1234.5678)===new Intl.NumberFormat('ru-RU',{style:'currency',currency:'RUB',maximumFractionDigits:2}).format(1234.5678)")
            # Comparative fixture only; do not impose machine-specific timing gates.
            eager = page.evaluate("(()=>{warehouseInlineEvidence=warehouseEvidenceDetails;return renderFixture();})()")
            assert page.locator('.warehouse-evidence-item').count() == 30000
            print(json.dumps({'status':'pass','rows':1500,'evidence_items':30000,'lazy':fast,'eager':eager},ensure_ascii=False))
        finally:
            browser.close()


if __name__ == '__main__':
    main()
