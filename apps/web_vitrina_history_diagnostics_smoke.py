#!/usr/bin/env python3
"""Real history HTTP mode and Settings diagnostics; local fixture only."""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import json
import sys
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.sheet_vitrina_v1_web_vitrina_browser_smoke import LocalWebVitrinaFixtureServer
from apps.web_vitrina_snapshot_pilot_smoke import _build
from packages.application.web_vitrina_history_store import HistoryStore, import_finished_table
from packages.adapters.registry_upload_http_entrypoint import DEFAULT_SHEET_WEB_VITRINA_READ_PATH


def forbidden(*args, **kwargs):
    raise AssertionError('diagnostics called a legacy evaluator')


def main():
    from playwright.sync_api import sync_playwright
    server = LocalWebVitrinaFixtureServer(with_ready_snapshot=True, ready_days=1, history_snapshot=True)
    with server as base:
        original = _build(server, '2026-04-20', '2026-04-20', compact=True)
        store = HistoryStore(server.history_snapshot_store)
        # Repeat one synthetic day across the default 14-day UI window; this
        # checks transport/diagnostics, not historical calculation correctness.
        table = original['table_surface']
        old_columns = table['columns']
        static = [c for c in old_columns if not c['id'].startswith('date:')]
        prototype = next(c for c in old_columns if c['id'].startswith('date:'))
        dates = [(date(2026, 4, 20) - timedelta(days=i)).isoformat() for i in reversed(range(14))]
        table['columns'] = static + [{**prototype, 'id': 'date:' + day, 'accessor_key': 'date:' + day, 'header': day} for day in dates]
        for row in table['rows']:
            values = {old_columns[v[0]]['id']: v[1:] for v in row['values']}
            cell = values[prototype['id']]
            row['values'] = [[i, *values[c['id']]] for i, c in enumerate(static)] + [[len(static) + i, *cell] for i in range(14)]
        edition = import_finished_table(store, original['table_surface'], accepted_ready={day: True for day in dates})['edition_id']
        before = {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in store.root.rglob('*') if p.is_file()}
        server.entrypoint.handle_sheet_web_vitrina_page_composition_request = forbidden
        server.entrypoint.handle_sheet_web_vitrina_shell_metadata_request = forbidden
        # The legacy guard and strict public query validation stay intact.
        for query, expected in [('surface=page_composition&include_source_status=1', 409),
                                ('surface=page_composition&history_snapshot=1&include_source_status=1', 422)]:
            try:
                urlopen(base + DEFAULT_SHEET_WEB_VITRINA_READ_PATH + '?' + query)
            except HTTPError as error:
                assert error.code == expected
            else:
                raise AssertionError('unexpected accepted query')
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.clock.set_fixed_time(datetime(2026, 4, 20, 14, tzinfo=timezone.utc))
                reads, errors = [], []
                page.on('request', lambda request: reads.append(request.url) if urlsplit(request.url).path == DEFAULT_SHEET_WEB_VITRINA_READ_PATH else None)
                page.on('pageerror', lambda error: errors.append(str(error)))
                def loaded():
                    page.wait_for_function('state.sourceStatus.loaded && !state.sourceStatus.loading')
                    assert page.locator('[data-activity-block]').is_visible()
                    assert 'не сохранены' in page.locator('[data-loading-table-subtitle]').inner_text()
                    assert page.locator('[data-loading-table-body] tr').count() == 2
                    assert page.locator('[data-check-source-group]').count() == 0
                page.goto(base + '/sheet-vitrina-v1/vitrina?tab=vitrina&diagnostics=1')
                loaded()
                assert len(reads) == 3, reads  # initial catalog, TOTAL, deferred diagnostic catalog
                diagnostic = parse_qs(urlsplit(reads[-1]).query)
                assert diagnostic['scope'] == ['catalog'] and diagnostic['edition_id'] == [edition]
                before_reload = len(reads)
                page.locator('[data-source-status-load]').click()
                page.wait_for_function('!state.sourceStatus.loading')
                assert len(reads) == before_reload + 1
                loaded()
                # Normal Vitrina stays quiet and hidden; Settings opens the same diagnostics.
                page.goto(base + '/sheet-vitrina-v1/vitrina?tab=vitrina')
                page.wait_for_selector('[data-history-summary-load-ms]')
                assert page.locator('[data-activity-block]').is_hidden()
                baseline = len(reads)
                page.locator('[data-unified-tab-button="settings"]').click()
                settings = page.frame_locator('[data-settings-embed-frame]')
                settings.locator('[data-system-group]').click()
                settings.locator('[data-settings-group-button="diagnostics"]').click()
                settings.locator('[data-settings-jump="wbc_diagnostics"]').click()
                loaded()
                assert len(reads) == baseline + 1, reads[baseline:]
                assert all(parse_qs(urlsplit(url).query).get('history_snapshot') == ['1'] for url in reads)
                assert not errors, errors
            finally:
                browser.close()
        after = {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in store.root.rglob('*') if p.is_file()}
        assert before == after
        print(json.dumps({'status': 'pass', 'cold_history_diagnostics': True, 'reload_catalog_only': True,
            'settings_link': True, 'ordinary_panel_hidden': True, 'legacy_guard_preserved': True, 'read_only': True}))


if __name__ == '__main__':
    main()
