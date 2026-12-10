"""Campaign API cutover contract, bid preflight and Cleaner on disposable sources."""

from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.ads_historical_recovery import AdsHistoricalRecoveryError, OfficialAdsHistoricalSource
from apps.search_cluster_cleaner_write_fixture import fixture
from packages.adapters.wb_campaign_details import (
    V2, V3, CampaignDetailsError, campaign_details_version, count_statuses, read_campaign_batch, read_campaign_list,
)
from packages.adapters.wb_promotion import HttpBackedWbPromotionSource
from packages.application.sheet_vitrina_v1_ads import SheetVitrinaV1AdsBlock, SheetVitrinaV1AdsError


def campaign(key=11, *, price=1500, placement="search", status=9):
    return {
        "advertId": key, "status": status, "currency": "RUB",
        "settings": {"name": "test", "paymentType": "cpm", "placements": [placement]},
        "nms": [{"nmId": 101, "bids": [{"type": placement, "value": price}]}],
        "timestamps": {"created": "2026-01-01T00:00:00Z"},
        "restrictions": {"canChangeNms": False},
    }


def count(*ids):
    return {"all": len(ids), "adverts": [{"type": 9, "status": 9, "count": len(ids),
                                         "advert_list": [{"advertId": k} for k in ids]}]}


class CampaignTests(unittest.TestCase):
    def test_legacy_and_exact_filters(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(campaign_details_version(), "v2")
        with self.assertRaises(ValueError):
            campaign_details_version("vv3")
        get = Mock(return_value={"adverts": []})
        read_campaign_batch(get, "v2", [11], statuses=[9], payment_type="cpc")
        get.assert_called_once_with(V2 + "?ids=11&statuses=9&payment_type=cpc")
        get = Mock(return_value={"adverts": [campaign(11), campaign(12, status=7)]})
        response = read_campaign_batch(get, "v3", [11, 12, 13], statuses=[9], payment_type="cpm")
        get.assert_called_once_with(V3 + "?advertIds=11%2C12%2C13")
        self.assertEqual([a["id"] for a in response["adverts"]], [11])
        self.assertEqual(response["missing_ids"], [13])
        self.assertEqual(response["invalid_ids"], [])

    def test_fifty_id_batches_and_separate_payment_filter(self):
        source = HttpBackedWbPromotionSource(campaign_version="v3", batch_sleep_seconds=0)
        requests = []
        def get(path):
            query = parse_qs(urlsplit(path).query)
            self.assertEqual(set(query), {"advertIds"})
            ids = list(map(int, query["advertIds"][0].split(",")))
            requests.append(ids)
            return {"adverts": [campaign(key) for key in ids]}
        with patch.object(source, "_detail_get", return_value=get):
            rows = source.fetch_adverts(list(range(1, 53)), payment_type="cpc")
        self.assertEqual(list(map(len, requests)), [50, 2])
        self.assertEqual(rows, {"adverts": [], "invalid_ids": [], "missing_ids": []})

    def test_kopecks_zero_dormant_and_combined(self):
        two = campaign(12, placement="combined", price=23001)
        one = campaign(price=0)
        one["nms"][0]["bids"].append({"type": "recommendations", "value": 92001})
        rows = read_campaign_batch(lambda _: {"adverts": [one, two]}, "v3", [11, 12])["adverts"]
        self.assertEqual(rows[0]["nm_settings"][0]["bids_kopecks"], {"search": 0})
        self.assertFalse(rows[0]["settings"]["placements"]["recommendations"])
        self.assertEqual(rows[1]["bid_type"], "unified")
        self.assertEqual(rows[1]["nm_settings"][0]["bids_kopecks"], {"combined": 23001})
        for bad in [[], [{"type": "search", "value": 23001}], [{"type": "combined", "value": True}],
                    [{"type": "combined", "value": 3}, {"type": "combined", "value": 3}]]:
            malformed = deepcopy(two)
            malformed["nms"][0]["bids"] = bad
            result = read_campaign_batch(lambda _: {"adverts": [one, malformed]}, "v3", [11, 12])
            self.assertEqual(result["invalid_ids"], [12])
            self.assertEqual([a["id"] for a in result["adverts"]], [11])

    def test_paging_completeness_and_manifest(self):
        expected = count_statuses(count(11, 12))
        pages = [{"adverts": [campaign()], "next": "x+y"}, {"adverts": [campaign(12)], "next": ""}]
        get = Mock(side_effect=pages)
        result = read_campaign_list(get, expected, [9], wait=lambda: None)
        self.assertEqual(len(result), 2)
        self.assertEqual(get.call_args_list[1].args[0], V3 + "?statuses=9&limit=50&next=x%2By")
        for bad_pages in [
            [pages[0], pages[0]], [pages[0], {"adverts": [], "next": "x+y"}],
            [{"adverts": [campaign()], "next": ""}], [{"adverts": []}],
            [{"adverts": [campaign(13)], "next": ""}], [{"adverts": [campaign(status=7)], "next": ""}],
        ]:
            with self.subTest(bad_pages=bad_pages), self.assertRaises(CampaignDetailsError):
                read_campaign_list(Mock(side_effect=bad_pages), expected, [9], wait=lambda: None)
        for body in [count(11, 11), {**count(11), "all": 2}, {}, count(True)]:
            with self.assertRaises(CampaignDetailsError):
                count_statuses(body)

    def test_ambiguous_list_bid_requires_two_matching_exact_reads(self):
        ambiguous = campaign(placement="combined")
        ambiguous["nms"][0]["bids"][0]["type"] = "search"
        exact = campaign(placement="combined", price=23001)
        for detail in (exact, ambiguous):
            get = Mock(side_effect=[{"adverts": [ambiguous], "next": ""},
                                    {"adverts": [exact]}, {"adverts": [detail]}])
            if detail is exact:
                rows = read_campaign_list(get, {11: 9}, [9], wait=lambda: None)
                self.assertEqual(rows[0]["nm_settings"][0]["bids_kopecks"], {"combined": 23001})
            else:
                with self.assertRaises(CampaignDetailsError):
                    read_campaign_list(get, {11: 9}, [9], wait=lambda: None)
            self.assertEqual([call.args[0] for call in get.call_args_list[1:]], [V3 + "?advertIds=11"] * 2)

    def test_bid_preflight_missing_or_changed_and_catalog_cache(self):
        source = HttpBackedWbPromotionSource(campaign_version="v3", batch_sleep_seconds=0)
        with TemporaryDirectory() as tmp:
            block = SheetVitrinaV1AdsBlock(runtime=None, runtime_dir=Path(tmp), source=source)
            with patch.object(source, "fetch_campaign_count", return_value=count(11)), patch.object(
                source, "_detail_get", return_value=lambda _: {"adverts": [], "next": ""}
            ), self.assertRaises(SheetVitrinaV1AdsError):
                block._load_campaigns()
            self.assertIsNone(block._campaign_cache)
            for second in ([], [campaign(price=1600)]):
                get = Mock(side_effect=[{"adverts": [campaign()]}, {"adverts": second}])
                with patch.object(source, "_detail_get", return_value=get), patch.object(source, "patch_bids") as write:
                    rows = block.preflight_bid_targets([dict(target_key="t", advert_id=11, nm_id=101,
                        placement="search", current_bid_minor=1500, requested_bid_minor=1501)])
                    self.assertFalse(rows[0]["ok"])
                    self.assertEqual(rows[0]["error_code"], "campaign_unconfirmed")
                    write.assert_not_called()

    def test_historical_dates_require_complete_active_or_paused_details(self):
        with patch.dict(os.environ, WB_CAMPAIGN_DETAILS_VERSION="v3"):
            source = OfficialAdsHistoricalSource(token="fixture")
        with patch.object(source, "_get_json", return_value={"adverts": [campaign(status=11)]}) as get:
            self.assertEqual(source.fetch_creation_times(campaign_ids=[11]), {11: "2026-01-01T00:00:00Z"})
            self.assertTrue(get.call_args.args[0].endswith(V3 + "?advertIds=11"))
        for data in [[], [campaign(status=7)]]:
            with patch.object(source, "_get_json", return_value={"adverts": data}), self.assertRaises(AdsHistoricalRecoveryError):
                source.fetch_creation_times(campaign_ids=[11])

    def test_cleaner_real_preflight_blocks_missing_or_changed_bid(self):
        for fault, writes in [("none", 1), ("missing", 0), ("price_changed", 0)]:
            with self.subTest(fault=fault), patch.dict(os.environ, WB_CAMPAIGN_DETAILS_VERSION="v3"), fixture() as f:
                price, omit = 1500, False
                original = f.fake.response
                def respond(method, path, body):
                    if urlsplit(path).path == V3:
                        self.assertEqual((method, parse_qs(urlsplit(path).query)), ("GET", {"advertIds": ["11"]}))
                        return 200, {"adverts": [] if omit else [campaign(price=price)]}
                    return original(method, path, body)
                def change(stage, _operation):
                    nonlocal price, omit
                    if stage == "after_prepare":
                        omit = fault == "missing"
                        price = 1700 if fault == "price_changed" else 1500
                f.fake.response = respond
                f.start()
                with f.worker(hook=change) as (worker, _, __):
                    worker.tick()
                self.assertEqual(len(f.fake.writes), writes)
                if not writes:
                    self.assertEqual(f.count("change_registry_operations"), 0)

    def test_cleaner_partial_catalog_cannot_rescan_old_queue_entry(self):
        with patch.dict(os.environ, WB_CAMPAIGN_DETAILS_VERSION="v3"), fixture() as f:
            original = f.fake.response
            omit = False
            def respond(method, path, body):
                if urlsplit(path).path == V3:
                    return 200, {"adverts": [] if omit else [campaign()]}
                return original(method, path, body)
            f.fake.response = respond
            f.start()
            with f.worker() as (worker, _, __):
                worker.tick()
            self.assertEqual(len(f.fake.writes), 1)
            calls = len(f.fake.calls)
            omit = True
            f.clock.advance(30)
            f.start()
            with f.worker() as (worker, _, __):
                worker.tick()
            self.assertEqual([c[1] for c in f.fake.calls[calls:]], ["/adv/v1/promotion/count"])
            self.assertEqual(len(f.fake.writes), 1)


if __name__ == "__main__":
    unittest.main()
