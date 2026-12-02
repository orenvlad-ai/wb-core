"""Offline contract checks for isolated bidder weights (no WB traffic)."""
from copy import deepcopy
from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from packages.adapters.bidder_weights import (
    CLUSTERS_PATH, POSITIONS_PATH, FLAT_PATH, TARGETS, WeightsError,
    build_weights, collect, load_weights, save_observations,
)

DAY = date(2026, 11, 29)
DAYS = [(DAY - timedelta(days=i)).isoformat() for i in reversed(range(14))]


def observations():
    pairs = [{"advertId": t["campaign"], "nmId": t["nm"]} for t in TARGETS]
    query = urlencode(dict(advertIds=','.join(str(t['campaign']) for t in TARGETS),
                           nmIds=','.join(str(t['nm']) for t in TARGETS),
                           beginDate=DAYS[0], endDate=DAYS[-1]))
    common = dict(at="2026-11-30T01:00:00+00:00", status=200, host="advert-api.wildberries.ru")
    return [dict(common, path=CLUSTERS_PATH, req=dict(items=pairs, **{'from': DAYS[0], 'to': DAYS[-1]}),
                 body={'items': [dict(p, dailyStats=[dict(date=d,stat={'normQuery':'glass','views':3}) for d in DAYS]) for p in pairs]}),
            dict(common,path=POSITIONS_PATH+'?'+query,body={'rows':[
                dict(p,date=d,ranges=[{'range':'1-2','views':4},{'range':'3-10','views':1}]) for p in pairs for d in DAYS]}),
            dict(common,path=FLAT_PATH+'?'+query,body={'rows':[
                dict(p,date=d,placement='search',conversionType='direct',views=6) for p in pairs for d in DAYS]})]


class WeightsSmoke(unittest.TestCase):
    def test_exact_window_and_bases(self):
        values=observations()
        rows=build_weights(values,DAY)
        self.assertEqual([r['total'] for r in rows],[70]*3)
        self.assertEqual(rows[0]['clusters'],{'glass':42})
        self.assertEqual(rows[0]['period_start'],DAYS[0])
        self.assertEqual(build_weights(values,DAY,total_source='flat')[0]['total'],84)

    def test_bad_card_does_not_hide_good_cards(self):
        values=observations()
        values[0]['body']['items'][1]['dailyStats'][0]['stat']['views']=None
        rows=build_weights(values,DAY)
        self.assertEqual(rows[0]['total'],70)
        self.assertEqual(rows[1]['error']['code'],'invalid_impressions')
        self.assertIsNone(rows[1]['total'])
        self.assertEqual(rows[2]['total'],70)

    def test_missing_day_is_unknown(self):
        values=observations()
        values[1]['body']['rows'].pop(0)
        rows=build_weights(values,DAY)
        self.assertEqual(rows[0]['error']['dates'],[DAYS[0]])
        self.assertIsNone(rows[0]['total'])

    def test_cluster_overflow_blocks_only_card(self):
        values=observations()
        values[0]['body']['items'][0]['dailyStats'][0]['stat']['views']=100
        rows=build_weights(values,DAY)
        self.assertEqual(rows[0]['error']['code'],'cluster_impressions_exceed_denominator')
        self.assertEqual(rows[1]['total'],70)

    def test_duplicate_cluster_rejected(self):
        values=observations()
        values[0]['body']['items'][0]['dailyStats'].append(deepcopy(values[0]['body']['items'][0]['dailyStats'][0]))
        self.assertEqual(build_weights(values,DAY)[0]['error']['code'],'clusters_duplicate_day_phrase')

    def test_period_and_closed_day_enforced(self):
        values=observations()
        values[0]['req']['from']=DAYS[1]
        self.assertTrue(all('error' in row for row in build_weights(values,DAY)))
        values=observations()
        values[0]['at']='2026-11-29T20:59:59+00:00'
        self.assertTrue(all('error' in row for row in build_weights(values,DAY)))

    def test_private_cache_integrity_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            self.assertIsNone(load_weights(root,DAY)[0]['total'])
            path=save_observations(root,DAY,observations())
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            self.assertEqual(load_weights(root,DAY)[0]['total'],70)
            with self.assertRaises(WeightsError):save_observations(root,DAY,observations())
            value=json.loads(path.read_text());value['observations'][0]['status']=500
            path.write_text(json.dumps(value))
            self.assertEqual(load_weights(root,DAY)[0]['error']['code'],'snapshot_digest_mismatch')

    def test_complete_cache_does_not_call_producer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            save_observations(root,DAY,observations())
            with patch('packages.adapters.bidder_weights._fetch_observations') as fetch:
                self.assertEqual(collect(root,DAY)[0]['total'],70)
                fetch.assert_not_called()

    def test_explicit_producer_and_http_error_remain_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            values=observations();values[1]['status']=429;values[1]['body']=None
            with patch.dict('os.environ',{'WB_API_TOKEN':'test-only'}), patch(
                    'packages.adapters.bidder_weights._fetch_observations',return_value=values) as fetch:
                rows=collect(Path(tmp),DAY)
                fetch.assert_called_once_with(DAY,'test-only')
                self.assertTrue(all(row['total'] is None and row['error']['code']=='source_http_error' for row in rows))


if __name__=='__main__':unittest.main()
