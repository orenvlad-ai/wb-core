"""Catalog growth, dated coverage, zero activity and consistent partial totals."""
import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from packages.application.vitrina_economics import project_catalog_economics, METRICS, TOTALS
from packages.application.web_vitrina_management_history import recalculate_current
from packages.application.vitrina_catalog import reporting_config
from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item
from packages.adapters.ads_compact_block import HttpBackedAdsCompactSource

DAY = '2026-09-08'
P = SimpleNamespace(buyout_rate=Decimal('.8'), retained_share=Decimal('.7'), included_expense_rate=Decimal('.3'), version_id='v1')


def fixture():
    rows = [['total', 'TOTAL|' + m, 123, ''] for m in TOTALS]
    for n in range(1, 94):
        data = {'orderSum': 100 if n <= 33 else 0, 'orderCount': 2 if n <= 33 else 0,
                'ads_sum': 4 if n <= 33 else 0, 'our_wb_unit_cost_rub': 10 if n <= 33 else ''}
        rows.extend([[str(n), f'SKU:{n}|' + k, 999, v] for k, v in data.items()])
        rows.extend([[str(n), f'SKU:{n}|' + m, 888, ''] for m in METRICS])
    return {'date_columns': ['2026-09-07', DAY], 'metadata': {},
            'sheets': [{'sheet_name': 'DATA_VITRINA', 'header': ['label', 'key', '2026-09-07', DAY], 'rows': rows}]}


def values(plan):
    return {r[1]: r[3] for r in plan['sheets'][0]['rows']}


def set_value(plan, key, value):
    next(r for r in plan['sheets'][0]['rows'] if r[1] == key)[3] = value


def previous_closed_cost():
    from dataclasses import replace
    from apps.vitrina_last_known_cost_smoke import shared_day
    from apps.fbs_inventory_presentation_smoke import row
    from packages.application.day_sources import bind_material_inputs
    from packages.application.fbs_snapshot_cost import fingerprint
    from packages.application.vitrina_last_known_cost import COST, display_closed_costs, proxy_quote
    from packages.application.web_vitrina_management_history import INVENTORY_SOURCE, recalculate_yesterday_envelope

    from packages.contracts.sheet_vitrina_v1 import SheetVitrinaV1Envelope, SheetVitrinaWriteTarget
    from packages.application.sheet_vitrina_v1_web_vitrina import _build_period_snapshot, _window_source_row_ids

    prior, day, today = '2026-12-23', '2026-12-25', '2026-12-26'
    cost_key, proxy = 'SKU:1|' + COST, 'SKU:1|proxy_profit_4_rub'
    template = fixture()['sheets'][0]
    template['header'][-1] = day
    sheet = SheetVitrinaWriteTarget('DATA_VITRINA', 'A1', 'A1:D999', 'A:D', 'replace', False,
                                   template['header'], template['rows'], len(template['rows']), 4)
    price = next(r for r in sheet.rows if r[1] == cost_key)
    price[-1] = ''
    binding = dict(book_version='b', presentation_version='p', date=day, source=INVENTORY_SOURCE)
    cost_cell = dict(source=INVENTORY_SOURCE, candidate_only=False, state='unavailable',
                     source_as_of_date=day, source_version_id='p', management_value='')
    meta = dict(fbs_accounting_bindings={day: binding}, server_cell_presentation={cost_key: {day: cost_cell}})
    plan = SheetVitrinaV1Envelope('v1', 'test', day, sheet.header[2:], [], {}, [sheet], metadata=meta)
    base = shared_day(prior, {'1': ('resolved', '10')})
    missing = shared_day(day, {'1': ('missing', '')})
    sku = missing['rows']['1']
    sku['reason'] = 'wb_cost_coverage_incomplete'
    sku['source_digest'] = fingerprint({k: v for k, v in sku.items() if k != 'source_digest'})
    missing['version_id'] = fingerprint({k: v for k, v in missing.items() if k != 'version_id'})
    display = dict(date=day, quality='preliminary', version_id='p', shared_cost_version=missing['version_id'])
    book = dict(active=True, effective_date=DAY, shared_days={prior: base, day: missing}, presentations={day: display})

    def publish(original=plan, current=book):
        bound = bind_material_inputs(original, None, now=None, business_day=today, book=current)
        return recalculate_yesterday_envelope(bound, business_date=today, parameters=(P, P))

    def cell(result, key=proxy):
        return result.metadata['server_cell_presentation'][key][day]

    before = deepcopy((plan, book))
    result = publish()
    assert before == (plan, book)
    assert cell(result)['evidence']['closed_cost']['source_as_of_date'] == prior
    assert cell(result)['quality_state'] == 'management_estimate' and prior in cell(result)['reason']
    total = cell(result, 'TOTAL|total_proxy_profit_4_rub')
    assert Decimal(total['management_value']) == 1188 and prior in total['reason']
    assert cell(result, cost_key) == cost_cell and price[-1] == ''
    raw = replace(row(COST), values_by_date={day: ''}, presentation_by_date={day: cost_cell})
    visible, = display_closed_costs([raw], result.metadata, [day])
    assert visible.values_by_date[day] == 10 and prior in visible.presentation_by_date[day]['reason']
    warning = dict(cost_cell, reason='Приёмка не сверена.', completeness_state='partial',
                   quality_reason='Расхождение в 1 шт.', missing_sku_count=1)
    flagged = replace(raw, presentation_by_date={day: warning})
    preserved, = display_closed_costs([flagged], result.metadata, [day])
    shown = preserved.presentation_by_date[day]
    assert prior in shown['reason'] and warning['reason'] in shown['reason']
    assert all(shown[k] == warning[k] for k in ('quality_reason', 'completeness_state', 'missing_sku_count'))
    assert 'source_version_id' not in shown and 'candidate_only' not in shown
    empty_price = dict(cost_cell, reason='Оценка недоступна: нет согласованных данных.')
    labeled, = display_closed_costs([replace(raw, presentation_by_date={day: empty_price})], result.metadata, [day])
    assert 'Оценка недоступна' not in labeled.presentation_by_date[day]['reason']
    assert 'Точная цена' in labeled.presentation_by_date[day]['reason']
    runtime = SimpleNamespace(list_sheet_vitrina_ready_snapshot_dates_any_bundle=lambda **kw: [day],
                              load_sheet_vitrina_ready_snapshot_any_bundle=lambda **kw: result)
    for requested in (None, frozenset([cost_key])):
        source = _window_source_row_ids(requested, []) if requested else None
        period, _ = _build_period_snapshot(runtime=runtime, date_from=day, date_to=day,
            default_visible_snapshot=None, output_row_ids=requested, source_row_ids=source)
        view, = display_closed_costs([raw], period.metadata, [day])
        assert view == visible
        period.metadata['server_cell_presentation'].pop(proxy)
        assert display_closed_costs([raw], period.metadata, [day]) == [raw]
    assert not proxy_quote(result.metadata, day, 'SKU:2', cost_cell)
    assert not proxy_quote(result.metadata, day, 'SKU:1', dict(cost_cell, source_version_id='stale'))
    effect = dict(effect_id='forward', nm_id=1, posted_at=day + 'T11:00:00Z')
    assert not proxy_quote(dict(result.metadata, fbo_forward_cost_epochs=[effect]), day, 'SKU:1', cost_cell)
    for other in (None, dict(book, active=False), dict(book, publication_error={'invalid_from_date': day}),
                  dict(book, presentations={day: dict(display, pending_documents=['a'])}),
                  dict(book, shared_days={day: missing, today: shared_day(today, {'1': ('resolved', '37')})})):
        assert cell(publish(result, other))['state'] == 'unavailable'
    empty = dict(book, shared_days={prior: base}, presentations={})
    assert cell(publish(replace(plan, metadata={}), empty))['evidence']['closed_cost']['source_as_of_date'] == prior
    partial = deepcopy(plan)
    partial.metadata['server_cell_presentation']['SKU:1|ads_sum'] = {day: dict(quality_state='partial', reason='ads gap')}
    info = cell(publish(partial))
    assert info['quality_state'] == 'partial' and 'ads gap' in info['reason'] and prior in info['reason']
    retained_cost(publish(partial, None), partial, book, day, today)
    # A later exact cost supersedes the pinned estimate even on a repeated build.
    book['shared_days'][day] = exact = shared_day(day, {'1': ('resolved', '15')})
    display['shared_cost_version'] = exact['version_id']
    cell(result, cost_key).update(management_value='15', state='unconfirmed')
    repaired = publish(result)
    assert Decimal(cell(repaired)['management_value']) == 28
    assert 'closed_cost' not in cell(repaired)['evidence'] and not repaired.metadata['daily_closed_costs']


def retained_cost(old, candidate, book, day, today):
    """A missing retry restores real orders. Only their cost projection may change."""
    from contextlib import closing
    from dataclasses import asdict
    import sqlite3
    from unittest.mock import patch
    from packages.application import day_publication_retention as retention
    from packages.application.day_publication_protection import preserve_ready
    from packages.application.ready_publication import ExpectedReady, TABLE
    from packages.application.web_vitrina_management_history import recalculate_dated_proxy
    from packages.application.vitrina_last_known_cost import bind_closed_costs
    old.metadata['day_sources_v1'] = {day: {retention.FUNNEL: dict(
        source_key=retention.FUNNEL, column_date=day, source_as_of_date=day, version='original',
        source_observed_at=today + 'T11:00:00Z', fresh=True, response_complete=True)}}
    prior = json.dumps(asdict(old))
    expected = ExpectedReady('bundle', day, prior)
    failed = deepcopy(candidate)
    order, profit = 'SKU:1|orderCount', 'SKU:1|proxy_profit_4_rub'
    total = 'TOTAL|total_proxy_profit_4_rub'
    next(r for r in failed.sheets[0].rows if r[1] == order)[3] = ''
    with closing(sqlite3.connect(':memory:')) as conn, \
            patch('packages.application.day_capital_sources.bound_capital', return_value={'fresh': True}), \
            patch('packages.application.web_vitrina_management_history.dated_parameters', return_value=(P, P)):
        saved = preserve_ready(conn, expected, failed, sealed_only=True)
        assert values(asdict(saved))[order] == 2 and values(asdict(saved))[profit] == ''
        reprice = lambda plan: retention.reprice_retained(plan, conn, book, prior)
        revised = reprice(saved)
        assert revised == reprice(revised)
        assert reprice(failed) == failed
        moved = deepcopy(saved)
        next(r for r in moved.sheets[0].rows if r[1] == 'SKU:1|ads_sum')[3] += 1
        assert reprice(moved) == moved
        assert retention.reprice_retained(saved, conn, None, prior) is saved
        assert values(asdict(revised))[total] == 1188 and values(asdict(revised))[profit] == 36
        detail = revised.metadata['server_cell_presentation'][profit][day]
        assert 'ads gap' in detail['reason'] and '2026-12-23' in detail['reason']
        assert 'day_sources_v1' not in revised.metadata
        with patch('packages.application.day_publication_retention.readonly', return_value=conn):
            conn.execute(f'CREATE TABLE {TABLE}(bundle_version,as_of_date,plan_json)')
            conn.execute(f'INSERT INTO {TABLE} VALUES(?,?,?)', ('bundle', day, json.dumps(asdict(revised))))
            issues, reports = retention.ready_evidence(SimpleNamespace(db_path=''), day, ('bundle', day))

    group = 'GROUP:clean|total_proxy_profit_4_rub'
    def unit(payload):
        data = values(payload)
        data[group] = data[profit] if data[profit] != '' else ''
        data['GROUP:clean|proxy_margin_4_pct_total'] = data['SKU:1|proxy_margin_4_pct']
        data['GROUP:clean|proxy_margin_per_unit_rub_total'] = data['SKU:1|proxy_margin_per_unit_rub']
        return dict(date=day, accepted_ready_available=True, members=list(data), dated_group_ids={'1': 'group:clean'},
                    cells={key: [value] for key, value in data.items()})

    previous = unit(asdict(old))
    previous['publication_reports'] = {retention.FUNNEL: issues[retention.FUNNEL]['report']}
    def protect(current, proof=reports):
        with patch('packages.application.owned_history_native_ack._object', return_value=previous):
            result = retention.protect_rolling(SimpleNamespace(day_catalogs=lambda _: {day: None}),
                {'days': {day: 'old'}}, current, business_day=today, deadline=None, issues=issues, reports=proof)
        return result['cells'][total][0]

    assert protect(unit(asdict(revised))) == 1188
    assert protect(unit(asdict(revised)), {}) == 1152
    for key in (order, 'SKU:2|ads_sum', profit, total, group,
                'GROUP:clean|proxy_margin_4_pct_total', 'GROUP:clean|proxy_margin_per_unit_rub_total'):
        damaged = unit(asdict(revised))
        damaged['cells'][key][0] += 1
        assert protect(damaged) == 1152
    for value in ('', 9999):
        damaged = unit(asdict(revised))
        damaged['cells'][group][0] = value
        assert protect(damaged) == 1152
    changed = unit(asdict(revised))
    changed['dated_group_ids']['1'] = 'group:other'
    assert protect(changed) == 1152
    # Exact replacement with no remaining estimate refreshes the signature.
    exact = bind_closed_costs(revised, None, {day})
    price = 'SKU:1|our_wb_unit_cost_rub'
    exact.metadata['server_cell_presentation'][price][day].update(state='unconfirmed', management_value='15')
    fresh = recalculate_dated_proxy(asdict(exact), day=day, parameters=(P, P), operation_id='exact')['plan']
    witness = fresh['metadata'][retention._REPRICED][day]
    assert protect(unit(fresh), {retention._REPRICED: witness}) == 1180


def revised_intake_cost():
    """A new binding for the same intake must not select an older closed price."""
    from contextlib import closing
    import sqlite3
    from unittest.mock import patch
    from apps import day_totals_link_smoke as link, fbs_accounting_historical_revision_smoke as inventory
    from packages.application import day_capital_sources, fbs_accounting_runtime as accounting
    from packages.application import fbs_accounting_historical_publication as publication
    from packages.application import web_vitrina_management_history as history
    from packages.application.fbs_snapshot_cost import fingerprint
    from packages.application.vitrina_last_known_cost import bind_closed_costs, COST
    from packages.contracts.sheet_vitrina_v1 import (SheetVitrinaV1Envelope, SheetVitrinaWriteTarget,
                                                     SheetVitrinaV1TemporalSlot)
    day, today = '2026-12-25', '2026-12-26'
    with closing(sqlite3.connect(':memory:')) as conn, patch.object(inventory, 'BASE', '2026-12-24'), \
            patch.object(link, 'DAY', day), patch.object(history, 'dated_parameters', return_value=(P, P)):
        conn.row_factory = sqlite3.Row
        book, _ = inventory.saved_book(end=today, basis=[
            ('A', 101, 1000, '100'), ('B', 101, 1000, '200'), ('A', 102, 1000, '200'), ('B', 102, 1000, '200')])
        exact = deepcopy(book)
        link.intake_balance(conn, book)
        conn.execute('PRAGMA query_only=ON')
        wb = book['wb_days'][day]
        wb['rows'][0].update(status='missing')
        wb['source_digest'] = fingerprint({k: v for k, v in wb.items() if k != 'source_digest'})
        book['shared_days'][day] = inventory.build_shared_cost_day(book['state'], wb, day)
        book['presentations'][day] = inventory.FbsInventorySnapshot(fbs_state=book['state'], wb_capture=wb,
            retained=book['retained_days'][day], day=day).payload()
        dates = [day, today]
        rows = [['SKU', f'SKU:{n}|{k}', v, v] for n in (101, 102) for k, v in
                (('orderSum', 1000), ('orderCount', 2), ('ads_sum', 5), (COST, ''))]
        rows.append(['TOTAL', 'TOTAL|total_proxy_profit_4_rub', '', ''])
        data = SheetVitrinaWriteTarget('DATA_VITRINA', 'A1', 'A1:D10', 'A:D', 'replace', False,
                                     ['label', 'key', *dates], rows, len(rows), 4)
        status = SheetVitrinaWriteTarget('STATUS', 'A1', 'A1:A2', 'A:A', 'replace', False, ['test'], [['ok']], 1, 1)
        plan = SheetVitrinaV1Envelope('v1', 'test', day, dates,
            [SheetVitrinaV1TemporalSlot(d, d, d) for d in dates], {}, [data, status], metadata={})
        target = {'bundle_version': 'b', 'as_of_date': day}
        now = datetime.fromisoformat(today + 'T19:01:00+00:00')
        plan = accounting.materialize(plan, runtime_dir=None, now=now, book=book,
                                      book_version=fingerprint(book), ready_target=target)
        receipt = day_capital_sources.bound_capital(conn, day, {'requested_nm_ids': [101, 102]},
            plan.metadata['fbs_accounting_bindings'][day], book)
        plan.metadata['day_sources_v1'] = {day: {'own_product_capital': receipt}}
        plan = history.recalculate_yesterday_envelope(bind_closed_costs(plan, book, {day}),
                                                     business_date=today, parameters=(P, P))
        new = dict(book, revision_note='new book')
        fresh = publication.materialize_exact_dates(plan, book=new, version=fingerprint(new), runtime_dir=None,
            target=target, dates=[day], now=now, connection=conn)
        manual = deepcopy(fresh)
        manual.metadata.pop('day_sources_v1')
        archived = publication.materialize_exact_dates(manual, book=new, version=fingerprint(new), runtime_dir=None,
            target=target, dates=[day], now=now, connection=conn)
        assert 'day_sources_v1' not in archived.metadata
        for saved in (plan, fresh, archived):
            info = saved.metadata['server_cell_presentation']['SKU:101|proxy_profit_4_rub'][day]
            assert 'intake_cost' in info['evidence'] and Decimal(info['management_value']) == 331, info
        # A failed funnel retry must upgrade an intake quote to exact, but
        # cannot use a preliminary quote to displace an accepted exact price.
        from dataclasses import asdict
        from packages.application.day_publication_retention import FUNNEL, reprice_retained
        from packages.application.day_publication_protection import preserve_ready
        from packages.application.ready_publication import ExpectedReady
        resolved = publication.materialize_exact_dates(manual, book=exact, version=fingerprint(exact),
            runtime_dir=None, target=target, dates=[day], now=now, connection=conn)
        for old, incoming, selected in ((archived, resolved, exact), (resolved, archived, new)):
            previous = asdict(old)
            previous['metadata']['day_sources_v1'] = {day: {FUNNEL: dict(
                source_key=FUNNEL, column_date=day, source_as_of_date=day, version='baseline',
                source_observed_at=today + 'T11:00:00Z', fresh=True, response_complete=True)}}
            encoded = json.dumps(previous)
            retry = deepcopy(incoming)
            next(r for r in retry.sheets[0].rows if r[1] == 'SKU:101|orderCount')[2] = ''
            saved = preserve_ready(conn, ExpectedReady('b', day, encoded), retry, sealed_only=True)
            result = reprice_retained(saved, conn, selected, encoded)
            info = result.metadata['server_cell_presentation']['SKU:101|proxy_profit_4_rub'][day]
            assert 'intake_cost' not in info['evidence'] and Decimal(info['management_value']) == 299, info
            assert Decimal(info['evidence']['operands']['cost']) == 160


def main():
    previous_closed_cost()
    revised_intake_cost()
    original = fixture()
    plan = recalculate_current(original, business_date=DAY, parameters=(P, P))
    v = values(plan)
    assert v['TOTAL|total_proxy_profit_4_rub'] == 33 * 36
    assert v['TOTAL|proxy_margin_4_pct_total'] == .45
    assert v['TOTAL|proxy_margin_per_unit_rub_total'] == 22.5
    assert v['SKU:93|proxy_profit_4_rub'] == 0 and v['SKU:93|proxy_margin_4_pct'] == ''
    assert all(r[2] == original['sheets'][0]['rows'][i][2] for i, r in enumerate(plan['sheets'][0]['rows']))
    assert values(original)['TOTAL|total_proxy_profit_4_rub'] == ''
    # A new SKU becomes active without any reporting activation or fixed roster.
    set_value(original, 'SKU:93|orderSum', 100)
    set_value(original, 'SKU:93|orderCount', 2)
    plan = project_catalog_economics(original, day=DAY, parameters=(P, P))
    total = plan['metadata']['server_cell_presentation']['TOTAL|total_proxy_profit_4_rub'][DAY]
    assert total['quality_label'] == '' and total['missing_sku_count'] == 1 and '93 — Нет данных: себестоимость' in total['reason']
    assert values(plan)['TOTAL|total_proxy_profit_4_rub'] == 1188
    set_value(original, 'SKU:93|our_wb_unit_cost_rub', 10)
    plan = project_catalog_economics(original, day=DAY, parameters=(P, P))
    assert values(plan)['TOTAL|total_proxy_profit_4_rub'] == 1228
    # Advertising-only losses are included in profit and in unit-margin numerator.
    set_value(original, 'SKU:92|ads_sum', 8)
    plan = project_catalog_economics(original, day=DAY, parameters=(P, P))
    assert values(plan)['SKU:92|proxy_profit_4_rub'] == -8
    assert abs(values(plan)['TOTAL|proxy_margin_per_unit_rub_total'] - 1220 / (34 * 1.6)) < 1e-9
    set_value(original, 'SKU:91|orderSum', '')
    plan = project_catalog_economics(original, day=DAY, parameters=(P, P))
    assert values(plan)['SKU:91|proxy_profit_4_rub'] == ''
    assert plan['metadata']['catalog_economics_coverage'][DAY]['4']['missing_scope']['SKU:91']
    assert project_catalog_economics(plan, day=DAY, parameters=(P, P)) == plan
    for row in original['sheets'][0]['rows']:
        if row[1].endswith('|orderSum'): row[3] = ''
    assert values(project_catalog_economics(original, day=DAY, parameters=(P, P)))['TOTAL|total_proxy_profit_4_rub'] == ''
    from apps.sheet_vitrina_v1_stock_catalog_scope_smoke import seed
    from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
    with TemporaryDirectory() as tmp:
        runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(tmp))
        seed(runtime, [(101, 1, 0), (202, 1, 0)])
        config = [ConfigV2Item(101, True, 'old', 'manual', 1)]
        assert {r.nm_id for r in reporting_config(runtime.db_path, config)[0]} == {101, 202}
        seed(runtime, [(303, 0, 1)])
        assert {r.nm_id for r in reporting_config(runtime.db_path, config)[0]} == {101, 202, 303}
        assert len(config) == 1
        # Exercise the real refresh entry point: its collector requests and
        # materialized economic rows must use the same automatic catalog.
        from apps.sheet_vitrina_v1_business_time_smoke import _build_live_plan, INPUT_BUNDLE_FIXTURE
        runtime.ingest_bundle(json.loads(INPUT_BUNDLE_FIXTURE.read_text()), activated_at='2026-09-08T00:00:00Z')
        block = _build_live_plan(runtime)
        block.now_factory = lambda: datetime(2026, 9, 8, 10, tzinfo=timezone.utc)
        requested = []
        original_execute = block.sales_funnel_history_block.execute
        def record(request):
            requested.append(request.nm_ids)
            return original_execute(request)
        block.sales_funnel_history_block.execute = record
        materialized = block.build_plan(source_keys=['sales_funnel_history'], metric_keys=['orderSum'])
        assert requested and all({101, 202, 303}.issubset(ids) for ids in requested)
        data = next(s for s in materialized.sheets if s.sheet_name == 'DATA_VITRINA')
        assert {f'SKU:{n}|orderSum' for n in (101, 202, 303)}.issubset({r[1] for r in data.rows})
    ads = HttpBackedAdsCompactSource(complete_catalog=True, batch_sleep_seconds=0)
    assert ads._extract_non_archived_advert_ids({'all': 1, 'adverts': [{'status': 7, 'count': 1, 'advert_list': [{'advertId': 5}]}]}) == [5]
    ads._get_json = lambda **kw: [{'advertId': 5, 'days': []}]
    kwargs = dict(base_url='unused', token='unused', advert_ids=[5], snapshot_date=DAY, nm_ids=[101, 202], timeout_seconds=1)
    try:
        ads._fetch_compact_rows(**kwargs)
    except ValueError as exc:
        assert str(exc) == 'ads_catalog_no_statistics_unconfirmed'
    else:
        raise AssertionError('no statistics became zero')
    ads._get_json = lambda **kw: []
    try:
        ads._fetch_compact_rows(**kwargs)
    except ValueError as exc:
        assert str(exc) == 'ads_catalog_statistics_incomplete'
    else:
        raise AssertionError('partial response became zero')
    print('catalog_economics: growth, 93/33, no activity, ad-only loss, partial coverage, recovery, dated history: ok')


if __name__ == '__main__':
    main()
