"""Offline contracts for source observations. Never load a production profile."""
from contextlib import closing
from dataclasses import asdict, fields, MISSING, replace
from unittest.mock import patch
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import TestCase, main

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from packages.application import day_sources as sources, day_stock_sources as stocks
from packages.application import sheet_vitrina_v1_buyout_percent as deferred
from packages.application import promo_observations as promo
from packages.application.ads_bids_block import transform_legacy_payload
from packages.application.card_rating import seller_rating, rating_from_stars
from packages.application.sheet_vitrina_v1_live_plan import (
    _MetricEvaluator, SlotLookups, TemporalLiveSources, _is_valid_temporal_candidate,
    TEMPORAL_SLOT_TODAY_CURRENT,
)
from packages.application.web_vitrina_weighted_position import position_for_day
from packages.application.vitrina_economics import project_catalog_economics
from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item, MetricV2Item

DAY = "2026-12-14"
CLOSED = "2026-12-15T05:00:00+04:00"
EVENING = DAY + "T20:00:00+04:00"
NM = 1235419785


def receipt(key, data, ids=(NM,)):
    return sources.source_receipt(key, DAY, ids, NS(kind=data.get("kind", "success")), data)


def api(*, ids=(NM,), at=CLOSED):
    items = [{"date": DAY, "nm_id": n, "metric": k, "value": v}
             for n in ids for k, v in (("orderCount", 2), ("orderSum", 800), ("openCount", 12))]
    return dict(kind="success", date_from=DAY, date_to=DAY, items=items, count=len(items),
                diagnostics=dict(source_observed_at=at, requested_nm_ids=list(ids), batch_count=1))


def metrics_for(lookup, keys, config):
    catalog = {key: MetricV2Item(key, True, scope, key, "metric", ref, True, "number", i, "WB")
               for i, (key, scope, ref) in enumerate(keys)}
    return _MetricEvaluator(enabled_config=config, metrics_by_key=catalog, formulas_by_id={},
                            live_sources=TemporalLiveSources([], [], {DAY: lookup}, {}))


class DayTests(TestCase):
    def test_material_inputs_in_publication(self):
        from apps.ads_partial_publication_smoke import partial
        from apps.sheet_vitrina_v1_order_price_cutover_smoke import plan
        payload = asdict(partial(day=DAY))
        payload["diagnostics"]["source_observed_at"] = CLOSED
        ads = receipt("ads_compact", payload, (101, 102))
        self.assertFalse(ads["response_complete"])
        bids = dict(requested_nm_ids=[101], response_complete=True, fresh=True,
                    source_observed_at=DAY+"T17:00:00+04:00", version="sample")
        catalog = dict(catalog_version="x", fact_nm_ids=[101, 102], working_nm_ids_by_date={DAY: [101]},
                       unknown_assortment_nm_ids_by_date={DAY: []})
        initial = replace(plan([0, 0, 0]), metadata=dict(sku_catalog_scopes=catalog, day_sources_v1={
            DAY: dict(ads_compact=ads, ads_bids=bids, stocks=dict(requested_nm_ids=[NM]))}))
        evidence = sources.DatedEvidence(DAY, "v", campaign_roster=dict(date=DAY, version="catalog", complete=True,
            members={"5": [101], "6": [102]}),
            campaign_activity={"6": dict(date=DAY, version="events", active=False, charges=0)},
            campaign_changes={101: EVENING})
        key = (1, NM, 3, "m")
        evidence.absences[key] = dict(identity=key, version="w", basis="withdrawn", continuous_mapping=True,
            contradiction=False, observed_at=DAY+"T15:00:00+04:00", checked_through=EVENING)
        wh = dict(seller_warehouse_id=1, mapping_id="m", facility_id="f", source_digest="d")
        generation = dict(complete=True, warehouse_scope=dict(complete=True, warehouse_count=1),
            catalog_scope=dict(complete=True, requested_nm_ids=[NM], requested_chrt_count=1),
            generation_id="g", generation_digest="complete", warehouses=[wh])
        row = dict(seller_warehouse_id=1, nm_id=NM, chrt_id=3, amount=0, provenance="omitted_requested_zero")
        run = dict(registry_run_id="g", run_id="r", snapshot_at=EVENING, complete=True, **wh)
        runs = [(run, [row])]
        def harvest(*args, verified_runs, **kw):
            verified_runs.extend(runs)
            return {}
        def bind(old, proof):
            return sources.bind_material_inputs(old, conn, now=datetime.fromisoformat(CLOSED), book={},
                business_day=DAY, evidence_reader=lambda conn, day: proof)
        def facts(plan):
            return plan.metadata["day_sources_v1"][DAY]
        def pair(plan):
            return facts(plan)["official_fbs_stock_snapshot_v1"]["facilities"]["f"]["pairs"][str(NM)]["3"]
        with (closing(sqlite3.connect(":memory:")) as conn,
              patch.object(stocks, "read_official_wb_day_observations", return_value={}),
              patch.object(stocks, "dated_stock_observations", side_effect=harvest),
              patch.object(stocks, "_complete_source_generation", return_value=generation)):
            verified = bind(initial, evidence)
            self.assertTrue(facts(verified)["ads_compact"]["response_complete"])
            self.assertEqual(pair(verified)["origin"], "verified_absence")
            self.assertEqual(facts(verified)["ads_bids"]["stale_nm_ids"], [101])
            self.assertEqual(facts(verified), facts(bind(verified, evidence)))
            lost = bind(verified, None)
            self.assertFalse(facts(lost)["ads_compact"]["response_complete"])
            self.assertEqual(pair(lost)["origin"], "unknown")
            self.assertEqual(facts(lost)["ads_bids"]["stale_nm_ids"], [101])
            self.assertEqual(facts(verified)["ads_bids"]["version"], facts(lost)["ads_bids"]["version"])
            evidence.campaign_activity["6"]["charges"] = .01
            self.assertFalse(facts(bind(verified, evidence))["ads_compact"]["response_complete"])
            runs.append((dict(run, snapshot_at=DAY+"T18:00:00+04:00"),
                         [dict(row, amount=1, provenance="explicit_wb_row")]))
            self.assertEqual(pair(bind(verified, evidence))["origin"], "unknown")
            published = sources.metric_fact(verified.metadata, DAY, f"SKU:{NM}|stock_total", 0,
                                             source_key="stocks", expected_nm_ids=[NM])
            self.assertIsNone(published["value"])
            self.assertEqual(published["published_value"], 0)

    def test_partial_ready_uses_only_applied_versions(self):
        from apps.sheet_vitrina_v1_order_price_cutover_smoke import plan
        from packages.application.registry_upload_http_entrypoint import (
            _merge_source_group_ready_snapshot, WEB_VITRINA_SOURCE_METRIC_KEYS)
        def sample(api_opens, bot_opens, views, orders, key, kind="success"):
            p = plan([0, 0, 0], source=key, kind=kind)
            data = api()
            data["items"][0]["value"] = orders
            data["items"][2]["value"] = api_opens
            bot = dict(date=DAY, source_fetched_at=CLOSED,
                       items=[dict(nm_id=NM, open_card_count=bot_opens, view_count=views)])
            metadata = {"day_sources_v1": {DAY: {sources.FUNNEL: receipt(sources.FUNNEL, data),
                        sources.IMPRESSIONS: receipt(sources.IMPRESSIONS, bot)}}}
            rows = [[k, f"SKU:{NM}|"+k, v] for k, v in (("open_card_count", api_opens),
                    ("view_count", views), ("ctr", .12), ("orderCount", orders))]
            status = list(p.sheets[1].rows[0])
            status[0] = key + "[" + DAY + "]"
            status[3:7] = [DAY]*4
            return replace(p, date_columns=[DAY], metadata=metadata, temporal_slots=[
                type(p.temporal_slots[0])(DAY, DAY, DAY)], sheets=[
                replace(p.sheets[0], header=["label", "key", DAY], rows=rows, column_count=3, row_count=len(rows)),
                replace(p.sheets[1], rows=[status], row_count=1)])
        def merge(before, after, key):
            return _merge_source_group_ready_snapshot(previous_plan=before, partial_plan=after,
                source_group_id="wb_api" if key == sources.FUNNEL else "seller_portal_bot",
                source_keys=[key], metric_keys=WEB_VITRINA_SOURCE_METRIC_KEYS[key], refreshed_at=CLOSED,
                previous_refreshed_at=EVENING, selected_as_of_date=DAY, business_date="2026-12-15")[0]
        def pair(p):
            return p.metadata["server_cell_presentation"][f"SKU:{NM}|open_card_count"][DAY]["funnel_pair"]
        original = sample(12, 12, 100, 2, sources.FUNNEL)
        changed = merge(original, sample(16, 14, 200, 3, sources.IMPRESSIONS), sources.IMPRESSIONS)
        self.assertEqual([r[2] for r in changed.sheets[0].rows], [12, 200, "", 2])
        self.assertEqual(changed.metadata["day_sources_v1"][DAY][sources.FUNNEL]["sku_values"]["orderCount"][str(NM)], 2)
        self.assertFalse(pair(changed)["comparable"])
        recovered = merge(changed, sample(14, 99, 10, 3, sources.FUNNEL), sources.FUNNEL)
        self.assertTrue(pair(recovered)["comparable"])
        self.assertEqual([r[2] for r in recovered.sheets[0].rows], [14, 200, .07, 3])
        failed = merge(recovered, sample(18, 18, 1, 4, sources.IMPRESSIONS, "error"), sources.IMPRESSIONS)
        self.assertEqual(pair(failed), pair(recovered))
        self.assertEqual(failed.sheets[0].rows, recovered.sheets[0].rows)

    def test_preview_and_missing_new_card(self):
        bot = dict(date=DAY, source_fetched_at=EVENING, items=[dict(nm_id=NM, open_card_count=12, view_count=100)])
        lookup = NS(day_sources={key: sources.source_receipt(key, DAY, [NM], NS(kind="success"), payload, current=True)
                    for key, payload in [(sources.FUNNEL, api(at=EVENING)), (sources.IMPRESSIONS, bot)]},
                    history_lookup={NM: {"openCount": 12}}, seller_funnel_lookup={NM: NS(**bot["items"][0])})
        proof = sources.funnel_pair(lookup, NM)
        self.assertFalse(proof["comparable"])
        self.assertTrue(proof["display"])
        self.assertEqual(proof["api_opens"] / proof["views"], .12)
        ids = list(range(1, 12))
        data = api(ids=ids)
        for item in data["items"]:
            if item["metric"] == "orderCount":
                item["value"] = 52 if item["nm_id"] == 1 else 10
        self.assertEqual(sum(receipt(sources.FUNNEL, data, ids)["sku_values"]["orderCount"].values()), 152)
        data["items"] = data["items"][:-3]
        data["count"] -= 3
        missing = receipt(sources.FUNNEL, data, ids)
        self.assertEqual(sum(missing["sku_values"]["orderCount"].values()), 142)
        self.assertEqual(missing["missing_nm_ids"], [11])

    def test_separate_clocks_and_12_opens(self):
        bot = dict(date=DAY, source_fetched_at=CLOSED, items=[dict(nm_id=NM, open_card_count=12, view_count=0)])
        lookup = NS(day_sources={sources.FUNNEL: receipt(sources.FUNNEL, api()),
                                 sources.IMPRESSIONS: receipt(sources.IMPRESSIONS, bot)},
                    history_lookup={NM: {"openCount": 12}},
                    seller_funnel_lookup={NM: NS(**bot["items"][0])})
        pair = sources.funnel_pair(lookup, NM)
        self.assertTrue(pair["comparable"])
        self.assertEqual((pair["reason"], pair["api_opens"], pair["views"]), ("opens_without_impressions", 12, 0))
        lookup.day_sources[sources.IMPRESSIONS]["fresh"] = False
        self.assertEqual(sources.funnel_pair(lookup, NM)["reason"], "unverified_report")
        lookup.day_sources[sources.IMPRESSIONS]["fresh"] = True
        lookup.seller_funnel_lookup[NM].open_card_count = 10
        self.assertFalse(sources.funnel_pair(lookup, NM)["comparable"])
        lookup.seller_funnel_lookup[NM].view_count = None
        self.assertEqual(sources.funnel_pair(lookup, NM)["reason"], "missing_input")
        self.assertFalse(receipt(sources.FUNNEL, api(at="2026-12-15T04:59:59+04:00"))["fresh"])
        self.assertFalse(receipt(sources.FUNNEL, api(), (NM, NM+1))["response_complete"])
        bad = api()
        bad["items"][0]["date"] = "2026-12-13"
        self.assertFalse(receipt(sources.FUNNEL, bad)["response_complete"])
        self.assertFalse(receipt(sources.FUNNEL, dict(api(), items=[{}]))["response_complete"])

    def test_weighted_search_and_ratios(self):
        lookup = SlotLookups(**{f.name: {} for f in fields(SlotLookups)
                               if f.default is MISSING and f.default_factory is MISSING})
        lookup.column_date, lookup.day_sources = DAY, {}
        lookup.history_lookup = {1: dict(openCount=100, cartCount=1, orderCount=0),
                                 2: dict(openCount=20979, cartCount=3669, orderCount=2445)}
        lookup.web_lookup = {1: NS(position_avg=0), 2: NS(position_avg=11, views_current=0)}
        lookup.ads_compact_lookup = {1: NS(ads_sum=100, ads_clicks=0), 2: NS(ads_sum=114284.41, ads_clicks=5225)}
        lookup.sf_period_lookup = {1: NS(feedback_rating=4.7)}
        lookup.day_sources["card_rating"] = {"seller_rating": 4.8, "seller_rating_reason": ""}
        raw = ["open_card_count", "cartCount", "orderCount", "position_avg", "ads_sum", "ads_clicks", "card_rating"]
        keys = [(k, "SKU", k) for k in raw] + [(k, "TOTAL", k[4:]) for k in
                [*sources.RATIOS, "avg_position_avg", "avg_card_rating"]]
        evaluator = metrics_for(lookup, keys, [ConfigV2Item(n, True, str(n), "g", n) for n in (1, 2)])
        for key, expected in (("avg_addToCartConversion", 3670/21079), ("avg_cartToOrderConversion", 2445/3670),
                              ("avg_ads_cpc", 114384.41/5225), ("avg_position_avg", 11), ("avg_card_rating", 4.8)):
            self.assertAlmostEqual(evaluator.resolve_total(key, DAY), expected)
        self.assertEqual(evaluator.resolve_sku("card_rating", 1, DAY), 4.7)
        value, proof = position_for_day(DAY, [1, 2], lambda n, k: (evaluator.resolve_sku(k, n, DAY), {}))
        self.assertEqual((value, proof["missing_sku_count"]), (11, 0))
        self.assertIsNone(seller_rating([4.8, 4.9])[0])
        self.assertEqual(seller_rating([4.8, 4.8]), (4.8, ""))
        self.assertEqual(rating_from_stars([0, 0, 0, 1, 3]), 4.75)

    def test_campaign_roster_and_independent_charges(self):
        batch = dict(source_date=DAY, digest="b", expected_campaign_ids=[5, 6],
                     returned_campaign_ids=[5], status="returned")
        stats = dict(batch, batch_count=1, batches=[batch], observed_campaign_ids=[5])
        self.assertFalse(sources.campaign_coverage(stats, DAY)[0])
        roster = dict(date=DAY, version="a", complete=True, members={"5": [NM], "6": [11, 12]})
        fact = dict(date=DAY, version="b", charges=0, active=False)
        def check(outside, **change):
            return sources.campaign_coverage(stats, DAY, roster=roster, outside=outside,
                                             activity={"6": dict(fact, **change)})[0]
        self.assertTrue(check([11, 12]))
        self.assertFalse(check([11]))
        self.assertFalse(check([11, 12], charges=0.01))
        self.assertFalse(check([11, 12], active=True))
        stats["batches"] = [dict(batch, status="error")]
        self.assertFalse(check([11, 12]))

    def test_bid_before_evening_and_change(self):
        early = DAY + "T16:30:00+04:00"
        data = transform_legacy_payload(dict(snapshot_date=DAY, data=dict(rows=[]), observation=dict(
            campaign_roster_complete=True, active_search_nm_ids=[], search_pairs=[],
            source_observed_at=early, requested_nm_ids=[NM]))).result
        self.assertTrue(_is_valid_temporal_candidate(source_key="ads_bids", status=NS(kind="success", requested_count=1),
                        payload=data, column_date=DAY, temporal_slot=TEMPORAL_SLOT_TODAY_CURRENT))
        proof = receipt("ads_bids", asdict(data))
        self.assertTrue(sources.bid_current(proof, None))
        self.assertFalse(sources.bid_current(proof, EVENING))
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("create table sheet_vitrina_v1_sku_action_events(nm_id,confirmed_at,commit_status,readback_status,parameter)")
            conn.execute("insert into sheet_vitrina_v1_sku_action_events values(?,?,'confirmed','matching','bid')", (NM, EVENING))
            sources._bid_changes(conn, DAY, proof)
        self.assertEqual(proof["stale_nm_ids"], [NM])

    def test_independent_prices(self):
        item = dict(nm_id=NM, price_measured_at=EVENING, buyer_wallet_price_rub=360, buyer_nonwallet_price_rub=370,
                    discount_measured_at=DAY+"T09:00:00+04:00", discount_nonwallet_price_rub=400,
                    discount_seller_measured_at=DAY+"T09:05:00+04:00", discount_seller_discounted_price_rub=500,
                    effective_nonwallet_discount=.2, price_observation_reference="one", discount_observation_reference="two",
                    auth_run_reference="current", profile_reference="current")
        self.assertEqual(len(sources.buyer_times(item, DAY)), 2)
        item["discount_seller_measured_at"] = DAY+"T09:05:00.270+04:00"
        self.assertEqual(list(sources.buyer_times(item, DAY)), ["buyer_wallet_price_rub"])
        item["price_measured_at"] = CLOSED
        self.assertEqual(sources.buyer_times(item, DAY), {})
        proof = receipt("prices_snapshot", dict(snapshot_date=DAY, items=[dict(nm_id=NM, price_seller_discounted=500)],
                        diagnostics=dict(requested_nm_ids=[NM], source_observed_at=EVENING, batch_count=1)))
        fact = sources.metric_fact({"day_sources_v1": {DAY: {"prices_snapshot": proof}}}, DAY,
                                   f"SKU:{NM}|price_seller_discounted", "", source_key="prices_snapshot", expected_nm_ids=[NM])
        self.assertEqual((fact["origin"], fact["source_value"], fact["value"]), ("missing", 500, None))

    def test_promo(self):
        rows = {n: {promo.PRICE: 487 if n < 65 else 489 if n == 65 else 0,
                    "promo_candidate_count": int(n <= 65)} for n in range(1, 98)}
        value, basis = promo.aggregate(promo.AVERAGE, [*rows, 1], rows)
        self.assertAlmostEqual(value, 31657/65)
        self.assertEqual(len(basis["eligible_nm_ids"]), 65)

    def test_buyout_97_requested_94_rows_66_positive(self):
        from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
        ids, present, ordered = list(range(1, 98)), list(range(1, 95)), list(range(1, 67))
        data = api(ids=present)
        data["diagnostics"]["requested_nm_ids"] = ids
        for item in data["items"]:
            if item["nm_id"] > 66:
                item["value"] = 0
        def reader(conn, *, day):
            return sources.DatedEvidence(day, "v", order_scope=dict(date=day, complete=True, version="e",
                expected_nm_ids=ids, no_order_nm_ids=ids[94:] if day == DAY else ids))
        with TemporaryDirectory() as tmp:
            runtime = RegistryUploadDbBackedRuntime(Path(tmp))
            runtime.save_temporal_source_slot_snapshot(source_key=sources.FUNNEL, snapshot_date=DAY,
                snapshot_role="accepted_closed_day_snapshot", captured_at="2026-12-15T01:00:00Z", payload=data)
            self.assertFalse(deferred.original_order_scope(runtime, DAY)["complete"])
            runtime.day_source_reader = reader
            self.assertTrue(deferred.original_order_scope(runtime, DAY)["complete"])
            self.assertEqual(deferred.original_order_scope(runtime, DAY)["ordered_nm_ids"], ordered)
            returned = ordered[:-1]
            def execute(request):
                self.assertIn(66, request.nm_ids)
                items = [dict(date=DAY, nm_id=n, metric=k, value=v) for n in returned
                         for k, v in (("orderCount", 2), ("buyoutPercent", 0))]
                return NS(result=NS(kind="success", items=items))
            def run():
                return deferred.capture_mature_buyout_percent_snapshots(runtime=runtime,
                    enabled_nm_ids=[1], now=datetime.fromisoformat("2026-12-20T06:00:00+04:00"),
                    sales_funnel_history_block=NS(execute=execute), independent_orders=True)
            first = run()
            self.assertEqual(first.dated_orders[DAY]["missing_buyout_nm_ids"], [66])
            self.assertEqual(first.failed_dates, (DAY,))
            returned.append(66)
            second = run()
            self.assertEqual(second.saved_dates, (DAY,))
            third = run()
            self.assertEqual(third.requested_dates, ())
            self.assertEqual(second.dated_orders[DAY], third.dated_orders[DAY])
            proof = sources.metric_fact({"refresh_diagnostics": {"mature_buyout_capture": third.public()}},
                DAY, "SKU:66|buyoutPercent", 0, source_key=deferred.BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY,
                expected_nm_ids=ordered)
            self.assertTrue(proof["response_complete"])
            self.assertEqual(proof["origin"], "zero")
            def read():
                return deferred.load_buyout_percent_snapshot_metrics(runtime=runtime, snapshot_dates=[DAY],
                                                                      nm_ids=[1], require_mature_capture=True)
            runtime.load_current_state = lambda: NS(config_v2=[NS(nm_id=1, enabled=True)])
            self.assertEqual(set(read()), set(ordered))
            digest = deferred.buyout_source_payload_digest(runtime, date_from=DAY, date_to=DAY)
            with closing(sqlite3.connect(runtime.db_path)) as conn, conn:
                conn.execute("DELETE FROM temporal_source_slot_snapshots WHERE snapshot_date=?", (DAY,))
            runtime.day_source_reader = None
            self.assertEqual(read(), {})
            self.assertNotEqual(digest, deferred.buyout_source_payload_digest(runtime, date_from=DAY, date_to=DAY))
            self.assertEqual(deferred.original_order_scope(runtime, DAY)["state"], "lost_original")

    def test_deferred_original_orders_survive_membership_change(self):
        ids = (1, 2, 3)
        with TemporaryDirectory() as tmp:
            runtime = NS(db_path=Path(tmp)/"isolated.db")
            with closing(sqlite3.connect(runtime.db_path)) as conn, conn:
                conn.execute("CREATE TABLE temporal_source_slot_snapshots(source_key,snapshot_date,snapshot_role,captured_at,payload_json)")
                conn.execute("INSERT INTO temporal_source_slot_snapshots VALUES (?,?,?,?,?)",
                             (sources.FUNNEL, DAY, "accepted_closed_day_snapshot", CLOSED, json.dumps(api(ids=ids))))
            scope = deferred.original_order_scope(runtime, DAY)
            self.assertTrue(scope["complete"])
            self.assertEqual(scope["ordered_nm_ids"], list(ids))
            def overlay(included):
                return dict(kind="success", items=[dict(date=DAY, nm_id=n, metric=k, value=v)
                     for n in included for k, v in (("orderCount", n), ("buyoutPercent", 0 if n == 1 else .5))])
            for included in ((1, 2), (1, 3), ()):
                self.assertFalse(deferred.buyout_snapshot_has_enabled_sku_coverage(
                    overlay(included), snapshot_date=DAY, enabled_nm_ids=set(ids), require_positive_orders=True))
            runtime.load_temporal_source_snapshot = lambda **kw: (overlay(ids), "2026-12-20T08:00:00+04:00")
            selected = deferred.load_buyout_percent_snapshot_metrics(runtime=runtime, snapshot_dates=[DAY],
                                                                    nm_ids=[1], require_mature_capture=True)
            self.assertEqual(set(selected), set(ids))
            self.assertEqual(selected[1][DAY].buyout_percent, Decimal(0))
            weighted = deferred.aggregate_buyout_percent((v[DAY].buyout_percent, v[DAY].order_count) for v in selected.values())
            self.assertEqual(weighted.value, Decimal("2.5") / 6)
            self.assertFalse(deferred.buyout_snapshot_is_mature(snapshot_date=DAY, today=datetime.fromisoformat("2026-12-19").date()))

    def test_inventory_and_absence_are_different(self):
        row = dict(seller_warehouse_id=1, nm_id=2180551818, chrt_id=7, amount=0, provenance="omitted_requested_zero")
        proof = dict(identity=[1, 2180551818, 7, "a"], observed_at=DAY+"T15:00:00+04:00",
                     checked_through=EVENING, basis="explicit_zero", version="v", continuous_mapping=True, contradiction=False)
        def pair(*, record=row, empty=False, evidence=proof):
            return stocks.pair_fact(record, mapping_id="a", observed=EVENING, warehouse_empty=empty, absence=evidence)
        self.assertEqual(pair(record=dict(row, provenance="explicit_wb_row"))["value"], 0)
        self.assertTrue(pair()["activity_absent"])
        self.assertIsNone(pair()["value"])
        self.assertFalse(pair(record=dict(row, seller_warehouse_id=2))["activity_absent"])
        self.assertFalse(pair(record=dict(row, chrt_id=8))["activity_absent"])
        self.assertFalse(pair(evidence=dict(proof, contradiction=True))["activity_absent"])
        self.assertFalse(pair(evidence=None)["activity_absent"])
        self.assertFalse(pair(empty=True)["activity_absent"])
        self.assertTrue(pair(empty=True, evidence=dict(proof, basis="withdrawn"))["activity_absent"])
        self.assertTrue(stocks.evening(DAY, EVENING))
        for wrong in (CLOSED, DAY+"T19:59:59+04:00", DAY+"T23:00:00+04:00"):
            self.assertFalse(stocks.evening(DAY, wrong))

    def test_both_warehouses_and_sizes(self):
        warehouses = [dict(seller_warehouse_id=w, facility_id=str(w), mapping_id="m"+str(w), source_digest=str(w))
                      for w in [1, 2]]
        generation = dict(complete=True, warehouse_scope=dict(complete=True, warehouse_count=2),
                          catalog_scope=dict(complete=True, requested_nm_ids=[NM], requested_chrt_count=2),
                          generation_id="g", generation_digest="d", warehouses=warehouses)
        runs = [(dict(registry_run_id="g", run_id=str(w), seller_warehouse_id=w, snapshot_at=EVENING,
                     source_digest=str(w), complete=True),
                 [dict(seller_warehouse_id=w, nm_id=NM, chrt_id=i, amount=w*i, provenance="explicit_wb_row")
                  for i in (0, 1)]) for w in (1, 2)]
        snapshot = stocks.fbs_snapshot(DAY, [NM], generation, runs)
        self.assertEqual(snapshot["skus"][str(NM)], 3)
        self.assertIsNone(stocks.fbs_snapshot(DAY, [NM], generation, runs[:1]))
        wb = dict(observed_at=EVENING, snapshot_id="one", explicit_nm_ids=[NM], skus={str(NM): 4})
        proofs = stocks.stock_receipts(DAY, [NM], wb, snapshot, {}, {}, datetime.fromisoformat(CLOSED))
        self.assertEqual(proofs["stocks"]["metrics"]["stock_total"][str(NM)], 7)
        runs[1][1][1].update(amount=0, provenance="omitted_requested_zero")
        self.assertIsNone(stocks.fbs_snapshot(DAY, [NM], generation, runs)["skus"][str(NM)])
        runs[1][1].pop()
        self.assertIsNone(stocks.fbs_snapshot(DAY, [NM], generation, runs))

    def test_finance_differences_and_identity(self):
        from apps.finance_daily_report_contract_smoke import Fixtures, row
        from packages.domain.finance_daily_report import reconciled_day_totals, _digest
        with TemporaryDirectory() as tmp:
            run = Fixtures(Path(tmp))
            for date, count in (("2026-11-21", 2), ("2026-11-22", 6), ("2026-11-27", 6)):
                data = [row(1, NM, rrDate=date)] + [
                    row(i+2, 99866376, rrDate=date, retailPriceWithDisc="255") for i in range(count)]
                result = run.run(data, snapshot_date=date, roster=[NM])
                proof = sources.source_receipt("fin_report_daily", date, [NM], result, result)
                self.assertTrue(proof["response_complete"])
                self.assertEqual(Decimal(proof["day_reconciliation"]["outside"]["99866376"]["amounts"]["fin_buyout_rub"]),
                                 255 * count)
                altered = asdict(result)
                explanation = altered["diagnostics"]["day_reconciliation"]
                explanation["all"]["fin_buyout_rub"] = str(100 + 255 * count + .01)
                explanation.pop("digest")
                explanation["digest"] = _digest(explanation)
                self.assertFalse(reconciled_day_totals(altered, altered["diagnostics"]["finance_report"]))
                altered["diagnostics"]["source_digest"] = "different"
                self.assertFalse(sources.source_receipt("fin_report_daily", date, [NM], result, altered)["response_complete"])
            self.assertEqual(len(run.requests), 6)

    def test_dated_capital_in_period_and_single_cell(self):
        from apps.sheet_vitrina_v1_order_price_cutover_smoke import plan, DATES
        from packages.application import sheet_vitrina_v1_web_vitrina as web
        from packages.application.day_capital_sources import with_wb_quantities
        qty = "TOTAL|total_own_capital_WB_qty"
        for row in ("TOTAL|total_own_capital_WB_capital_rub", "TOTAL|avg_own_capital_WB_unit_cost_rub",
                    "SKU:1|own_capital_WB_unit_cost_rub", "GROUP:g|total_own_capital_WB_capital_rub"):
            expected = ("SKU:1|own_capital_WB_qty" if row.startswith("SKU:") else
                        qty.replace("TOTAL|", "GROUP:g|") if row.startswith("GROUP:") else qty)
            expanded = with_wb_quantities({row})
            self.assertEqual(expanded, {row, expected})
            self.assertIn(expected, web._window_source_row_ids(expanded, []))
            self.assertIn(expected, web._window_normalized_row_ids(expanded))
        base = plan([0, 1, 2])
        def binding(day, column, tag):
            version = {d: {"own_product_capital": {"version": tag}} for d in DATES}
            snapshot = replace(base, snapshot_id=tag, metadata={"day_sources_v1": version})
            return web._PeriodDateBinding(day, DATES[1], column, covering_snapshot=snapshot)
        first = binding(DATES[0], DATES[0], "one")
        second = binding(DATES[1], DATES[1], "two")
        alias = binding(DATES[2], DATES[0], "wrong_column")
        for bindings in ([first], [first, second, alias]):
            with patch.object(web, "_resolve_period_date_bindings", return_value=bindings):
                period, _ = web._build_period_snapshot(runtime=NS(), date_from=DATES[0],
                    date_to=bindings[-1].requested_date, default_visible_snapshot=base)
            proof = period.metadata["day_sources_v1"]
            self.assertEqual(proof[DATES[0]]["own_product_capital"]["version"], "one")
            if len(bindings) > 1:
                self.assertEqual(proof[DATES[1]]["own_product_capital"]["version"], "two")
            self.assertNotIn(DATES[2], proof)

    def test_earned_cost_is_bound_before_economics(self):
        from apps.sheet_vitrina_v1_proxy_v4_smoke import _unit_margin_parameters
        from packages.application.day_capital_sources import SOURCE, PROOF, COST
        self.assertTrue(sources.covered_cost(0, 0, None))
        self.assertFalse(sources.covered_cost(None, 0, 0))
        self.assertFalse(sources.covered_cost(4, 0, 0))
        binding = dict(presentation_version="p", book_version="b")
        proof = dict(date=DAY, basis=PROOF, supply_revisions={"12": "v"}, quantity="4490",
                     capital_rub="449000", wb_quantity="4490", wb_unit_cost="100", management_value="100",
                     unconfirmed_intake={"unmatched_quantity": 4}, **binding)
        source = dict(preliminary={"1": proof}, fresh=True, binding=binding)
        cell = dict(source=SOURCE, state="unavailable", source_as_of_date=DAY, source_version_id="p")
        data = dict(orderSum=8262, orderCount=18, ads_sum=415, stock_total=0, our_wb_unit_cost_rub="")
        totals = ("total_proxy_profit_4_rub", "proxy_margin_per_unit_rub_total")
        plan = {"metadata": {"fbs_accounting_bindings": {DAY: binding}, "day_sources_v1": {DAY: {"own_product_capital": source}},
                "server_cell_presentation": {"SKU:1|" + COST: {DAY: cell}}},
                "sheets": [{"sheet_name": "DATA_VITRINA", "header": ["label", "key", DAY],
                            "rows": [["", "SKU:1|"+k, v] for k, v in data.items()] + [["", "TOTAL|"+k, ""] for k in totals]}]}
        def evaluate():
            result = project_catalog_economics(plan, day=DAY, parameters=(None, _unit_margin_parameters()))
            return ({k: value for _, k, value in result["sheets"][0]["rows"]},
                    result["metadata"]["server_cell_presentation"]["TOTAL|"+totals[0]][DAY])
        values, info = evaluate()
        profit = (8262 - 1800) * .91 - 415
        self.assertAlmostEqual(values["TOTAL|"+totals[0]], profit)
        self.assertAlmostEqual(values["TOTAL|"+totals[1]], profit/(18*.91))
        self.assertEqual((info["quality_label"], info["completeness_state"]), ("Предварительно", "partial"))
        self.assertNotIn("SKU:1|proxy_profit_3_rub", values)
        proof["unconfirmed_intake"] = None
        self.assertEqual(evaluate()[1]["completeness_state"], "complete")
        proof["presentation_version"] = "changed"
        self.assertEqual(evaluate()[0]["TOTAL|"+totals[0]], "")


if __name__ == "__main__":
    main(verbosity=2)
