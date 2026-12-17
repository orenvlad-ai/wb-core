"""Offline, one real collected handle through Ready and durable alert publication."""
from contextlib import closing
from datetime import timedelta
import json
import os
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import wb_campaign_cycle_stand_smoke as stand
from apps import wb_fbs_complete_snapshot_smoke as fbs
from packages.adapters.sales_funnel_history_block import HttpBackedSalesFunnelHistorySource
from packages.application.sales_funnel_history_block import SalesFunnelHistoryBlock
from packages.application.search_campaign_alerts import SearchCampaignAlerts
from packages.application.sheet_vitrina_v1_cycle import StageProof
from packages.application.warehouse_functional import ensure_warehouse_functional_schema, _hash, _stable_id

DAY = "2026-04-20"
TOKEN = "fixture.eyJzaWQiOiJzdGFuZCJ9.fixture"  # synthetic sid=stand


def seed(case):
    ids = case.nm_ids
    mappings = case.root / "mappings.sqlite"
    fbs._seed(mappings)
    stamp = stand.fixture.NOW.isoformat()
    with closing(sqlite3.connect(case.runtime.db_path)) as db, db:
        fbs.ensure_wb_fbs_orders_schema(db)
        ensure_warehouse_functional_schema(db)
        db.execute("ATTACH DATABASE ? AS seed", (str(mappings),))
        for table in (fbs.FACILITIES_TABLE, fbs.FACILITY_PROFILES_TABLE, fbs.WAREHOUSE_MAPPINGS_TABLE):
            db.execute(f"INSERT INTO {table} SELECT * FROM seed.{table}")
        for i, nm in enumerate(ids):
            history = [dict(effective_date=DAY, in_assortment=i != 4)]
            settings = dict(assortment_history=history, visible_in_table=i != 1)
            db.execute("UPDATE sheet_vitrina_v1_nomenclature_items SET catalog_settings_json=?,nomenclature_name=? WHERE nm_id=?",
                       (json.dumps(settings), f"Товар {i+1}", nm))
        raw = [dict(nmId=ids[1], quantity=7, inWayToClient=0, inWayFromClient=0)]
        items = [dict(nm_id=nm, quantity=q, in_way_to_client=0, in_way_from_client=0, wb_contour_quantity=q)
                 for i, nm in enumerate(ids) for q in [7 if i == 1 else 0]]
        digest = "sha256:" + _hash(raw)
        snapshot = _stable_id("wbsnapv", {"source_snapshot_id": "input", "version_id": "version"})
        watermark = dict(snapshot_id="input", fetched_at=stamp, requested_count=len(ids), raw_row_count=1,
                         digest=digest, pagination_complete=True)
        db.execute("""INSERT INTO sheet_vitrina_v1_warehouse_functional_versions
            (version_id,cutover_id,version_kind,effective_at,status,plan_fingerprint,local_source_digest,
             source_watermarks_json,created_at,business_effective_date)
             VALUES('version','fixture','fixture',?,'good','plan','scope',?,?,?)""",
                   (stamp, json.dumps(dict(wb_snapshot=watermark)), stamp, DAY))
        db.execute("INSERT INTO sheet_vitrina_v1_warehouse_wb_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (snapshot, "version", stamp, DAY, json.dumps(ids), 1, 1, "[0]", 1, digest,
                    json.dumps(raw), json.dumps(items), stamp))

    class Catalog:
        def fetch_catalog_snapshot(self):
            cards = [fbs.WbContentCard(nm_id=nm, vendor_code=str(nm), title="Fixture", subject_name="Fixture",
                                       updated_at=stamp, barcodes=[str(nm)], chrt_ids=[nm+1]) for nm in ids]
            return fbs.WbContentCatalogSnapshot.from_cards(cards, pages_fetched=1, terminal_short_page=True,
                                                          cursor_chain_digest="sha256:fixture")

    class Source(fbs.OfficialSource):
        def list_stocks(self, *, warehouse_id, chrt_ids):
            return [fbs.WbFbsStock(chrt_id=n, amount=2 if n == ids[2]+1 else 0) for n in chrt_ids]

    registry = fbs.WbFbsWarehouseRegistry(db_path=case.runtime.db_path, runtime_dir=case.runtime.runtime_dir,
        timestamp_factory=lambda: stamp, source=Source(), catalog_source=Catalog())
    with closing(sqlite3.connect(case.runtime.db_path)) as db, db:
        from packages.application.wb_fbs_warehouse_registry import ensure_wb_fbs_warehouse_registry_schema
        ensure_wb_fbs_warehouse_registry_schema(db)
    return registry, dict(functional_version="version", fbo_snapshot=snapshot, fbo_digest=digest)


def configure(t):
    ids = t.case.nm_ids
    t.http.nm_ids = ids[5:]
    t.case.block.ads_bids_block = stand.AdsBidsBlock(stand.HttpBackedAdsBidsSource(batch_sleep_seconds=0))
    sales = HttpBackedSalesFunnelHistorySource(rate_limit_window_seconds=0)
    def orders(*, date_from, nm_ids, **kwargs):
        # Both shapes mean no dated order row. Neither can discard the other products.
        return [dict(product=dict(nmId=nm),
                     history=[] if nm == ids[3] else [dict(date=date_from, orderCount=int(nm in (ids[0], ids[4])))])
                for nm in nm_ids if nm != ids[1]]
    sales._post_history_once = orders
    t.case.block.sales_funnel_history_block = SalesFunnelHistoryBlock(sales)
    t.entry.wb_fbs_warehouse_registry, wb = seed(t.case)
    t.entry._cycle_fbs_generation = lambda: stand.Entry._cycle_fbs_generation(t.entry)
    t.entry._cycle_warehouse = lambda *_: StageProof(wb)
    t.entry._cycle_validate_predecessors = lambda *_: None


class SearchStand(unittest.TestCase):
    def test_publication(self):
        from packages import procedure_journal as journal
        events = []
        self.enterContext(patch.object(journal, "_send", events.append))
        t = stand.CampaignCycleStand()
        self.addCleanup(t.doCleanups)
        t.setUp()
        with patch.dict(os.environ, WBC_PROCEDURE_LOG="1", WB_CAMPAIGN_DETAILS_VERSION="v2", SELLER_PORTAL_CANONICAL_SUPPLIER_ID="stand",
                        WB_API_TOKEN=TOKEN):
            configure(t)
            from packages.application import search_campaign_alerts as alerts
            with patch.object(alerts, "publish", wraps=alerts.publish) as hook:
                receipt = t.run_slot("search-stand")
            self.assertEqual(hook.call_count, 1)
            self.assertEqual(len(t.http.calls), 2)
            self.assertEqual(len(t.entry.history_store.edition()["days"]), 16)
            feed = SearchCampaignAlerts("stand", t.runtime.runtime_dir)
            self.assertTrue(feed.notifications(), receipt["status"])
            card, = feed.notifications()
            self.assertEqual({row["nm_id"]: (row["stock"], row["orders"]) for row in card["rows"]},
                             dict(zip(t.case.nm_ids, [(0, 1), (7, None), (4, 0)])))


            runtime, observation, version, proof, summary, now = hook.call_args.args
            original = feed.snapshot()
            recorded = [event for event in events if event["kind"] == "search_campaign_alerts"]
            self.assertTrue(all(e["cycle_id"] == receipt["cycle_id"] for e in recorded))
            self.assertEqual([e["count"] for e in recorded if e["name"] == "snapshot"], [3])
            from packages.adapters import search_campaign_observation as obs
            with obs.observe(DAY, lambda: now) as broken:
                count = dict(all=1, adverts=[dict(type=9, status=9, count=1, advert_list=[dict(advertId=1)])])
                ad = dict(id=1, status=9, settings=dict(placements=dict(search=False, recommendations=True,
                                                                         combined=True)),
                          nm_settings=[dict(nm_id=t.case.nm_ids[0])])
                obs.campaigns(TOKEN, DAY, "v2", count, [ad], now)
                self.assertTrue(broken.invalid)
                self.assertFalse(alerts.publish(runtime, broken, version, proof, summary, now))
                self.assertEqual(feed.snapshot(), original)

            def replay(delay):
                at = now + timedelta(minutes=delay)
                observation.campaigns.update(started=at, checked=at)
                return alerts.publish(runtime, observation, version, proof, summary, at)

            # If the previous order-only candidate loses its order row, the
            # incomplete evidence cannot clear or acknowledge that signal.
            previous = t.case.nm_ids[0]
            order = observation.orders.pop(previous)
            self.assertFalse(replay(1))
            self.assertEqual(feed.snapshot(), original)
            observation.orders[previous] = order
            observation.campaigns["members"].update(t.case.nm_ids)
            observation.invalid = True
            self.assertFalse(replay(1))
            observation.invalid = False
            with patch.dict(os.environ, SELLER_PORTAL_CANONICAL_SUPPLIER_ID="other"):
                self.assertFalse(replay(2))
            with patch.dict(proof, business_date="2026-04-19"):
                self.assertFalse(replay(3))
            with patch.dict(proof["final_versions"], fbs_digest="old"):
                with self.assertRaises(ValueError):
                    replay(4)
            self.assertFalse(alerts.publish(runtime, observation, version, proof, summary, now+timedelta(hours=4)))
            self.assertEqual(feed.snapshot(), original)
            with patch("packages.application.web_vitrina_snapshot_admission._atomic",
                       side_effect=OSError("fixture private error")), self.assertRaises(OSError):
                replay(5)
            self.assertEqual(feed.snapshot(), original)
            self.assertEqual(events[-1]["state"], "raised")
            self.assertEqual(events[-1]["error_kind"], "os")
            self.assertNotIn("fixture private error", str(events[-1]))
            feed._path.write_bytes(b"corrupt")
            self.assertEqual(feed.snapshot(), original)
            self.assertFalse(replay(0))
            self.assertTrue(replay(5))
            self.assertEqual(json.loads(feed._path.read_bytes())["state"]["rows"], [])
            self.assertEqual(feed.notifications(), [])
            self.assertEqual(feed.snapshot()[0], (now + timedelta(minutes=5)).isoformat())
            self.assertEqual([e["count"] for e in events
                              if e["kind"] == "search_campaign_alerts" and e["name"] == "snapshot"], [3, 0])
            observation.campaigns["members"].clear()
            self.assertFalse(replay(3))
            self.assertTrue(replay(6))
            self.assertEqual(len(feed.notifications()[0]["rows"]), 3)
            from packages.application.sku_catalog import read_catalog_snapshot
            with closing(sqlite3.connect(runtime.db_path)) as db, db:
                settings = dict(assortment_history=[dict(effective_date=DAY, in_assortment=False)])
                db.execute("UPDATE sheet_vitrina_v1_nomenclature_items SET catalog_settings_json=?",
                           (json.dumps(settings),))
                next_version = read_catalog_snapshot(db).version
            self.assertFalse(replay(7))
            version = next_version
            self.assertTrue(replay(8))
            self.assertEqual(feed.notifications(), [])



class Evidence(unittest.TestCase):
    def test_mixed_order_history_keeps_unknown_distinct_from_zero(self):
        from packages.adapters import search_campaign_observation as obs

        def product(nm, history):
            return dict(product=dict(nmId=nm), history=history)

        zero = product(1, [dict(date=DAY, orderCount=0)])
        gap = product(2, [])
        order = product(3, [dict(date=DAY, orderCount=1)])
        with patch.dict(os.environ, SELLER_PORTAL_CANONICAL_SUPPLIER_ID="stand"):
            with obs.observe(DAY, lambda: stand.fixture.NOW) as value:
                obs.order_batch(TOKEN, DAY, DAY, [1, 2, 3, 4], [zero, gap, order])
                self.assertFalse(value.invalid)
                self.assertEqual(value.requested, {1, 2, 3, 4})
                self.assertEqual(value.orders, {1: 0, 3: 1})
            for batch in ([gap], [zero, gap, gap], [zero, gap, product(2, order["history"])],
                          [order, product(4, [])], [order, product(2, None)],
                          [order, product(2, [dict(date=DAY)])],
                          [order, product(2, [dict(date="2026-04-19", orderCount=0)])],
                          [order, product(2, zero["history"] * 2)]):
                with self.subTest(batch=batch), obs.observe(DAY, lambda: stand.fixture.NOW) as value:
                    obs.order_batch(TOKEN, DAY, DAY, [1, 2, 3], batch)
                    self.assertTrue(value.invalid)

    def test_membership_without_bids_overlap_pause_resume(self):
        from packages.adapters.search_campaign_observation import search_members
        def ad(identity, nm, **places):
            return dict(id=identity, status=9, settings=dict(placements=places), nm_settings=[dict(nm_id=nm)])
        def count(active, paused=()):
            return dict(all=len(active)+len(paused), adverts=[
                dict(type=9, status=status, count=len(ids), advert_list=[dict(advertId=i) for i in ids])
                for status, ids in [(9, active), (11, paused)]])
        a = ad(1, 10, search=True)
        b = ad(2, 10, search=False, combined=True)
        c = ad(3, 11, search=False, recommendations=True)
        self.assertEqual(search_members(count([1, 2, 3]), [a, b, c]), {10})
        self.assertEqual(search_members(count([2], [1]), [b]), {10})
        self.assertEqual(search_members(count([], [1, 2]), []), set())
        self.assertEqual(search_members(count([1], [2]), [a]), {10})
        for invalid in ([], [a, a], [dict(a, status=11)], [dict(a, nm_settings=[])],
                        [dict(a, settings={})], [dict(a, nm_settings=[{}, {}])]):
            with self.assertRaises((ValueError, KeyError)):
                search_members(count([1]), invalid)

    def test_mixed_campaign_projects_only_requested_products(self):
        from packages.contracts.ads_bids_block import AdsBidsRequest
        with patch.dict(os.environ, WB_CAMPAIGN_DETAILS_VERSION="v2",
                        SELLER_PORTAL_CANONICAL_SUPPLIER_ID="stand", WB_API_TOKEN=TOKEN):
            source = stand.HttpBackedAdsBidsSource()
            count = dict(all=1, adverts=[dict(status=9, type=9, count=1, advert_list=[dict(advertId=1)])])
            ad = dict(id=1, status=9, settings=dict(placements=dict(search=True, recommendations=False)),
                      nm_settings=[dict(nm_id=n, bids_kopecks=dict(search=1500)) for n in (101, 202)])
            with patch.object(source, "_get_json", side_effect=[count, dict(adverts=[ad])]):
                payload = source.fetch(AdsBidsRequest("ads_bids", DAY, [101]))
            proof = payload["observation"]
            self.assertIs(proof["campaign_roster_complete"], True)
            self.assertEqual(proof["active_search_nm_ids"], [101])
            self.assertEqual(proof["search_pairs"], [[1, 101]])
            self.assertEqual([row["nmId"] for row in payload["data"]["rows"]], [101])

    def test_bad_count_does_not_break_bids(self):
        from packages.adapters.search_campaign_observation import observe
        from packages.contracts.ads_bids_block import AdsBidsRequest
        with patch.dict(os.environ, WB_CAMPAIGN_DETAILS_VERSION="v2", SELLER_PORTAL_CANONICAL_SUPPLIER_ID="stand",
                        WB_API_TOKEN=TOKEN), observe(DAY, lambda: stand.fixture.NOW) as value:
            source = stand.HttpBackedAdsBidsSource()
            count = dict(all=2, adverts=[dict(status=9, type=9, count=1, advert_list=[dict(advertId=1)])])
            ad = dict(id=1, status=9, settings=dict(placements=dict(search=True)),
                      nm_settings=[dict(nm_id=10, bids_kopecks=dict(search=1500))])
            with patch.object(source, "_get_json", side_effect=[count, dict(adverts=[ad])]) as get:
                result = stand.AdsBidsBlock(source).execute(AdsBidsRequest("ads_bids", DAY, [10]))
            self.assertEqual(result.result.items[0].ads_bid_search, 15)
            self.assertEqual(get.call_count, 2)
            self.assertTrue(value.invalid)

    def test_reject_wrong_shop_day_page_and_broken_order_batch(self):
        from packages.adapters import search_campaign_observation as obs
        with patch.dict(os.environ, SELLER_PORTAL_CANONICAL_SUPPLIER_ID="stand"):
            for fail in [
                lambda: obs.campaigns("bad", DAY, "v2", dict(all=0, adverts=[]), [], stand.fixture.NOW),
                lambda: obs.campaigns(TOKEN, "2026-04-21", "v2", dict(all=0, adverts=[]), [], stand.fixture.NOW),
                lambda: obs.check_page(dict(adverts=[], next="more"), [1]),
                lambda: obs.order_batch(TOKEN, DAY, DAY, [1], None),
                lambda: obs.order_batch(TOKEN, DAY, DAY, [1], [dict(product=dict(nmId=1), history=[])]),
            ]:
                with obs.observe(DAY, lambda: stand.fixture.NOW) as value:
                    fail()
                    self.assertTrue(value.invalid)

    def test_same_size_removal_empty_and_late_result(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as tmp:
            def current():
                return SearchCampaignAlerts("stand", tmp).snapshot()
            def accept(i, ids):
                return SearchCampaignAlerts("stand", tmp).accept(checked_at=f"{DAY}T08:0{i}:00+00:00",
                    expected_ids=ids, complete=True, rows=[
                        dict(nm_id=n, active_search=False, in_assortment=True, wb=0, fbs=0, orders=1)
                        for n in ids])
            self.assertEqual(current(), (None, []))
            self.assertTrue(accept(1, [1, 2]))
            first = current()[1][0]["reason_revision"]
            self.assertTrue(accept(2, [2, 1]))
            self.assertEqual(current()[1][0]["reason_revision"], first)
            self.assertTrue(accept(3, [1, 3]))
            changed = current()[1][0]["reason_revision"]
            self.assertNotEqual(changed, first)
            self.assertTrue(accept(4, [3]))
            self.assertEqual(current()[1][0]["reason_revision"], changed)
            self.assertFalse(accept(2, [1]))
            self.assertEqual(current()[1][0]["rows"][0]["nm_id"], 3)
            self.assertEqual(SearchCampaignAlerts("other", tmp).snapshot(), (None, []))
            self.assertTrue(accept(5, []))
            self.assertIsNotNone(current()[0])
            self.assertEqual(current()[1], [])


if __name__ == "__main__":
    unittest.main()
