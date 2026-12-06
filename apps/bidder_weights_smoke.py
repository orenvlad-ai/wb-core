"""Offline contract checks for isolated bidder weights (no WB traffic)."""
from copy import deepcopy
from datetime import date, timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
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
        self.assertEqual([r['total'] for r in rows],[70])
        self.assertEqual(rows[0]['clusters'],{'glass':42})
        self.assertEqual(rows[0]['period_start'],DAYS[0])
        self.assertEqual(build_weights(values,DAY,total_source='flat')[0]['total'],84)

    def test_stock_catalog_uses_canonical_group_order_without_admitting_unconfirmed_campaigns(self):
        from packages.adapters.bidder_catalog import stock_cards
        snapshot=dict(contract_name="stock_monitor",period_days=14,report_date=DAY.isoformat(),rows=[
            dict(nm_id=999,name='Unknown incoming',category='Late',group_key='late',group_order=9,market={}),
            dict(nm_id=111,name='Active',category='First',group_key='first',group_order=1,market={})])
        cards=stock_cards(snapshot,DAY)
        self.assertEqual([row['nm'] for row in cards],[111,999])
        self.assertTrue(all(not row['campaigns'] and row['campaign_status']=='search_cpm_unconfirmed' for row in cards))

    def test_published_catalog_recovery_and_group_reader(self):
        from packages.adapters.bidder_catalog import daily, prepare, snapshot_path
        t = TARGETS[0]
        detail = {"advert_id":t["campaign"], "placement":"search"}
        stock = dict(contract_name="stock_monitor", period_days=14, report_date=DAY.isoformat(),
                     generated_at=DAYS[-1]+"T12:00:00Z", rows=[
                         dict(nm_id=t["nm"], name="iPhone 14", category="Clean",
                              market={"cpm_bid":{"status":"ready","details":[detail,detail]}}),
                         dict(nm_id=222, name="iPhone", category="Matte",
                              market={"cpm_bid":{"status":"stale","details":[detail]}})])
        calls=[]
        def fetch(day, token, targets):
            calls.append(targets)
            rows=observations()[:2]
            if len(calls)==1: rows[1]["body"]["rows"].pop(0)
            return rows
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            first=prepare(root, DAY, stock, "test", fetch=fetch)
            self.assertEqual(len(calls[0]),1)
            self.assertEqual(first["rows"][0]["clusters"],{"glass":42})
            self.assertIsNone(first["rows"][0]["total"])
            self.assertEqual(first["rows"][1]["error"]["code"],"search_cpm_unconfirmed")
            second=prepare(root,DAY,stock,"test",fetch=fetch)
            self.assertEqual(second["rows"][0]["total"],70)
            prepare(root,DAY,stock,"test",fetch=fetch)
            self.assertEqual(len(calls),2)
            self.assertEqual(daily(root,DAY)["rows"],second["rows"])
            path=snapshot_path(root,DAY)
            self.assertEqual(path.stat().st_mode & 0o777,0o640)
            self.assertEqual(path.parent.stat().st_mode & 0o777,0o750)

    def test_catalog_batches_unique_pairs_and_folds_campaigns(self):
        from packages.adapters.bidder_catalog import prepare
        stock=dict(contract_name="stock_monitor",period_days=14,report_date=DAY.isoformat(),
                   generated_at=DAYS[-1]+"T12:00:00Z",rows=[])
        for nm in range(50):
            campaigns=[dict(advert_id=100+nm,placement="search")]
            if nm==0: campaigns+=[dict(advert_id=200,placement="combined"),campaigns[0]]
            stock["rows"].append(dict(nm_id=1000+nm,name="card",category="Clean",
                                 market={"cpm_bid":{"status":"ready","details":campaigns}}))
        batches=[]
        def fetch(day,token,targets):
            batches.append(len(targets))
            with patch.dict(observations.__globals__, TARGETS=targets):
                return observations()[:2]
        with tempfile.TemporaryDirectory() as tmp:
            data=prepare(Path(tmp),DAY,stock,"test",fetch=fetch,pause=lambda _:None)
        self.assertEqual(batches,[50,1])
        self.assertEqual((data["rows"][0]["total"],data["rows"][0]["clusters"]),(140,{"glass":84}))
        self.assertEqual(len(data["rows"]),50)

    def test_legacy_snapshot_ignores_unmonitored_card(self):
        values=observations()
        values[0]['body']['items'].append({'advertId':40748140, 'nmId':1235346302, 'dailyStats':None})
        rows=build_weights(values,DAY)
        self.assertEqual([(r['nm'],r['total']) for r in rows],[(210183919,70)])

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
        self.assertIsNone(rows[0]['total'])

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
