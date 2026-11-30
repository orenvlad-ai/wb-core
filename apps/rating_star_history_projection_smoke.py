"""Exercise archive precedence, dated rosters, SQL window metadata and stale partials."""
from dataclasses import replace
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from packages.application.rating_star_history import (
    FIRST_DAY, TOTAL_ROW, apply_rating_total, dated_rating_results, history_days, rating_star_history_path,
)
from packages.application.sheet_vitrina_v1_web_vitrina import _window_source_row_ids, _window_normalized_row_ids
from packages.contracts.web_vitrina_contract import WebVitrinaContractRow


def check():
    with TemporaryDirectory() as td:
        root = Path(td)
        archive = {'contract': 'rating_star_history_v1', 'days': {FIRST_DAY: {
            'report_end': '2026-10-04', 'observed_at': '2026-11-28T14:00:00Z',
            'groups': {'alpha': {'nm_ids': [1, 2], 'stars': [1, 0, 0, 0, 9]},
                       'beta': {'nm_ids': [3], 'stars': [0, 0, 0, 0, 0]}},
            'account_stars': [1, 0, 0, 0, 9]}}}
        path = rating_star_history_path(root)
        path.write_text(json.dumps(archive))
        new = '2026-10-06'
        dates = ['2026-10-04', FIRST_DAY, new, '2026-10-07']
        obs = {'rating_report_end':'2026-10-05','rating_requested_groups': {'alpha':[1], 'beta':[2,3]},
               'rating_star_groups': {'alpha':{'nm_ids':[1],'stars':[0,0,0,0,3]}},
               'rating_stale': True, 'quality_state': 'missing', 'source_observed_at': '2026-10-06T12:00:00Z'}
        live = {FIRST_DAY:obs, new:obs}
        results = dated_rating_results(root, dates, live)
        assert '2026-10-04' not in results and results[FIRST_DAY][None][0] == 4.6
        assert results[FIRST_DAY]['beta'][0] is None and results[FIRST_DAY]['beta'][1]['quality_state'] == 'undefined'
        assert results[new][None][0] is None and results[new]['alpha'][1]['quality_state'] == 'stale'
        assert results['2026-10-07'][None][1]['quality_state'] == 'missing'
        row = WebVitrinaContractRow(row_id=TOTAL_ROW,row_order=1,scope_kind='TOTAL',scope_key='TOTAL',
            scope_label='Итого',metric_key='avg_card_rating',metric_label='Рейтинг карточки',
            row_last_updated_at='',section='Общие',group=None,nm_id=None,format='rating',
            values_by_date={d:3.5 for d in dates},presentation_by_date={})
        sku = replace(row, row_id='SKU:1|card_rating')
        total, same_sku = apply_rating_total([row,sku],dates,results)
        assert same_sku is sku and total.values_by_date == {dates[0]:3.5,FIRST_DAY:4.6,new:'',dates[-1]:''}
        selected=frozenset(['GROUP:alpha|avg_card_rating'])
        assert TOTAL_ROW in _window_source_row_ids(selected, []) and TOTAL_ROW in _window_normalized_row_ids(selected)
        for bad in ([0,0,0,0,9], [True,0,0,0,9]):
            archive['days'][FIRST_DAY]['account_stars']=bad
            path.write_text(json.dumps(archive))
            try:history_days(root,dates)
            except ValueError:pass
            else:raise AssertionError('corrupt archive accepted')
    print('rating_star_history_projection_smoke: ok')


if __name__ == '__main__':
    check()
