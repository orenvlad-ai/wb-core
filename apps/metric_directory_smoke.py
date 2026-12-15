"""Offline directory, promo denominator, buyer price and campaign notification contracts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.sheet_vitrina_v1_closed_backlog_smoke import FIXTURE_BUNDLE
from packages.application import metric_directory as directory, personal_ui_store as personal
from packages.application import promo_observations as promo
from packages.application.promo_metric_truth import InvalidOfferPrice, PromoCandidateRow, evaluate_candidate_rows
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.registry_upload_http_entrypoint import WEB_VITRINA_USER_CONFIG_SCHEMA_VERSION
from packages.application.search_campaign_alerts import SearchCampaignAlerts
from packages.application.wb_buyer_authenticated_observations import classify_observation
from packages.contracts.promo_live_source import PromoLiveSourceItem, PromoLiveSourceSuccess

DAY = "2026-12-13"
USER = "fixture_operator"


def signature(runtime):
    with closing(sqlite3.connect(runtime.db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        return {name: hashlib.sha256(repr(db.execute('SELECT * FROM "' + name + '"').fetchall()).encode()).hexdigest()
                for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")}


class Directory(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rt = RegistryUploadDbBackedRuntime(runtime_dir=Path(tmp.name) / "runtime")
        self.assertEqual(self.rt.ingest_bundle(FIXTURE_BUNDLE, activated_at="2026-12-13T14:00:00Z").status, "accepted")
        self.before = signature(self.rt)
        self.keys = {row["sku"]: row["id"] for row in self.get()["rows"] if row["sku"]}
        self.ids = [self.keys["views_current"], self.keys["open_card_count"]]

    def tearDown(self):
        self.assertEqual(self.before, signature(self.rt), "a UI command modified the operational database")

    def get(self, user=USER, admin=True, payload=None):
        return directory.directory(self.rt, user, admin, payload=payload)

    def send(self, admin=True, **payload):
        cmd = dict(payload, token=self.get(admin=admin)["token"])
        preview = self.get(admin=admin, payload=cmd)
        result = self.get(admin=admin, payload=dict(cmd, confirm=preview["confirm"]))
        return preview, result

    def test_projects_archive_conflict(self):
        before = self.get()
        rows = before["rows"]
        self.assertEqual(len(rows), len({r["id"] for r in rows}))
        self.assertFalse(any(r["group"] == "other" or not r["source"] for r in rows))
        self.assertFalse({"buyer_price_rub", "buyer_nonwallet_price_rub", "spp_proxy", "spp",
                          "advertising_bid_change_rub", "seller_price_change_rub"} & self.keys.keys())
        for k in ("ads_bid_search", "price_seller_discounted", "buyer_wallet_price_rub", "effective_nonwallet_discount"):
            self.assertIn(k, self.keys)
        self.assertEqual(next(r["name"] for r in rows if r["sku"] == promo.MATCH), promo.MATCH_LABEL)
        with self.assertRaises(PermissionError):
            self.send(admin=False, action="archive", ids=self.ids)
        for cmd in [dict(action="activate"), dict(action="create", name="x", enabled=True),
                    dict(action="restore", ids=self.ids), dict(action="delete", key="stock"),
                    dict(action="archive", ids=self.ids + ["sku::advertising_bid_change_rub"]),
                    dict(action="rule", ids=self.ids + [self.keys["stock_total"]], value="stock"),
                    dict(action="display", ids=self.ids * 2, value="hidden")]:
            with self.assertRaises(ValueError):
                self.send(**cmd)
        self.assertEqual(before, self.get())
        _, state = self.send(action="copy", name="Копия", key="stock")
        key, = set(state["rules"]) - {"stock"}
        stale = dict(token=before["token"], action="group", ids=self.ids, value="search")
        with self.assertRaises(directory.Conflict):
            self.get(payload=stale)
        self.send(action="rule", ids=self.ids, value=key)
        edit, saved = self.send(action="edit", key=key, name="Новое имя", condition="stock")
        self.assertEqual(len(edit["affected"]), 2)
        with self.assertRaises(ValueError):
            self.send(action="delete", key=key)
        preview, result = self.send(action="group", ids=self.ids, value="funnel")
        self.assertEqual((preview["selected"], preview["changed"]), (2, 1))
        self.assertEqual([r["rule"] for r in result["rows"] if r["id"] in self.ids], [key, key])
        self.assertEqual(self.send(action="group", ids=self.ids, value="funnel")[1]["version"], result["version"])
        self.send(action="rule", ids=self.ids, value="")
        self.send(action="delete", key=key)
        self.assertEqual(self.get()["rules"], before["rules"])
        self.send(action="archive", ids=self.ids)
        self.assertTrue(all(r["archived"] for r in self.get("another")["rows"] if r["id"] in self.ids))
        with self.assertRaises(ValueError):
            self.send(admin=False, action="display", ids=self.ids, value="shown")
        self.send(action="restore", ids=self.ids)
        self.assertFalse(directory.archived_keys(self.rt))

    def test_legacy_and_race(self):
        logical = "pair::avg_price_seller_discounted::price_seller_discounted"
        old = {"version": 4, "presentation": {"manual": True, "order": [logical], "display": {logical: "hidden"}},
               "expanded_anchors": [logical], "sku_presets": [{"name": "1", "metric_keys": ["views_current"]}],
               "row_metric_allowlists": {"SKU:1": ["orderCount"]}}
        personal.save(self.rt, USER, personal.METRICS, WEB_VITRINA_USER_CONFIG_SCHEMA_VERSION, old, directory.now(), 0, None)
        self.assertEqual(next(r["display"] for r in self.get()["rows"] if r["sku"] == "price_seller_discounted"), "hidden")
        cmd = dict(action="display", token=self.get()["token"], ids=self.ids, value="collapsed")
        confirm = self.get(admin=False, payload=cmd)["confirm"]
        with self.assertRaises(directory.Conflict):
            self.get(payload=dict(cmd, value="hidden", confirm=confirm))
        def save(_):
            try:
                return self.get(admin=False, payload=dict(cmd, confirm=confirm))["revision"]
            except directory.Conflict:
                return "stale"
        with ThreadPoolExecutor(2) as executor:
            self.assertCountEqual(executor.map(save, range(2)), [2, "stale"])
        expected = json.loads(json.dumps(old))
        expected["presentation"]["display"].update({key: "collapsed" for key in self.ids})
        actual = personal.load(self.rt, USER, personal.METRICS)
        self.assertEqual(actual["config"], expected)
        self.assertEqual(self.get("another")["revision"], 0)
        preview, _ = self.send(action="archive", ids=self.ids)
        self.assertIn("наборов — 1", preview["effect"])
        self.send(action="restore", ids=self.ids)
        self.assertEqual(personal.load(self.rt, USER, personal.METRICS), actual)
        self.assertEqual(self.send(action="display", ids=self.ids, value="collapsed")[1]["revision"], 2)

    def test_channels(self):
        def change(user=USER, **kwargs):
            return directory.notifications(self.rt, user, {"ads": False, "fbo": True}, kwargs or None)
        for channel in ("ads", "bots"):
            with self.assertRaises(PermissionError):
                change(channel=channel, enabled=False, revision=0)
        self.assertEqual(change(channel="fbo", enabled=False, revision=0)["revision"], 1)
        with self.assertRaises(directory.Conflict):
            change(channel="fbo", enabled=True, revision=0)
        self.assertEqual(change("another")["values"], {})
        self.assertEqual(change()["values"], {"fbo": False})


class Numbers(unittest.TestCase):
    def test_campaign_signal(self):
        feed = SearchCampaignAlerts("shop")
        def accept(index, rows, complete=True):
            return feed.accept(checked_at=f"{DAY}T15:0{index}:00+03:00", complete=complete, expected_ids=[1, 2], rows=rows)
        a = dict(nm_id=1, wb=0, fbs=3, orders=0, active_search=False, in_assortment=True)
        b = dict(a, nm_id=2, fbs=0, orders=1)
        self.assertTrue(accept(1, [a, b]))
        old, = feed.notifications()
        self.assertEqual(len(old["rows"]), 2)
        for args in [(2, [a]), (2, [a, a]), (2, [a, b], False), (2, [a, dict(b, active_search=None)]), (0, [a, b])]:
            self.assertFalse(accept(*args))
            self.assertEqual(feed.notifications(), [old])
        self.assertTrue(accept(3, [a, dict(b, active_search=True)]))
        self.assertEqual(feed.notifications()[0]["reason_revision"], old["reason_revision"])
        self.assertTrue(accept(4, [a, b]))
        self.assertNotEqual(feed.notifications()[0]["reason_revision"], old["reason_revision"])
        self.assertTrue(accept(5, [dict(a, in_assortment=False), dict(b, orders=0)]))
        self.assertEqual(feed.notifications(), [])

    def test_prices(self):
        at = DAY + "T09:15:00Z"
        row = classify_observation(nm_id=210183919,
            buyer=dict(status="observed", wallet_price=373, normal_price=385, session_status="authenticated_surface",
                       authenticated_session_proof=True, measured_at=at),
            seller=dict(currency="RUB", sizes=[dict(sizeID=1, discountedPrice=459)], measured_at=at))
        self.assertEqual(row["buyer_wallet_price_rub"], 373)
        self.assertEqual(round(row["effective_nonwallet_discount"] * 100, 2), 16.12)

    def test_campaign_identity(self):
        a = PromoCandidateRow(11, "sample", 385)
        b = PromoCandidateRow(11, "other", 403)
        result = evaluate_candidate_rows(candidate_rows=[a, a, b], price_seller_discounted=370)
        self.assertEqual((result.promo_entry_price_best, result.promo_count_by_price, result.promo_participation), (403, 2, 1))
        for price in [390, 0, float("nan"), -5]:
            with self.assertRaises(InvalidOfferPrice):
                evaluate_candidate_rows(candidate_rows=[a, replace(a, plan_price=price)], price_seller_discounted=370)

    def test_legacy_seller_gap(self):
        for count in (None, 1):
            report = SimpleNamespace(kind="incomplete", snapshot_date=DAY, current_promos=1,
                current_promos_downloaded=1, missing_nm_ids=[123], requested_count=2, covered_count=1,
                detail="missing_daily_price_truth_nm_ids=123",
                items=[PromoLiveSourceItem(DAY, 123, 0, 400, 0, count), PromoLiveSourceItem(DAY, 124, 1, 410, 1, count)])
            lookup = promo.index_report(report)
            for metric in ("total_" + promo.COUNT, "total_" + promo.MATCH):
                result, proof = promo.aggregate(metric, [123, 124], lookup)
                self.assertIsNone(result)
                self.assertEqual(proof["missing_nm_ids"], [123])
            self.assertEqual(promo.aggregate(promo.AVERAGE, [123, 124], lookup)[0], 405 if count else None)
            report.missing_nm_ids = [125]
            self.assertEqual(promo.index_report(report), {})

    def test_denominator(self):
        ids = list(range(1, 98))
        items = [PromoLiveSourceItem(DAY, n, 4 if n <= 13 else 3 if n <= 34 else 0,
                     489 if n == 1 else 487 if n <= 65 else 0, int(n <= 34), 4 if n <= 65 else 0) for n in ids]
        report = PromoLiveSourceSuccess("success", DAY, DAY, DAY, 97, 97, items, "", "", 4, 4, 0, 0, 0, 0)
        lookup = promo.index_report(report)
        price, proof = promo.aggregate(promo.AVERAGE, ids + ids, lookup)
        self.assertEqual(len(proof["eligible_nm_ids"]), 65)
        self.assertEqual(price, 31657 / 65)
        self.assertEqual(promo.aggregate("total_" + promo.COUNT, ids, lookup)[0], 115)
        self.assertEqual(promo.aggregate("total_" + promo.MATCH, ids, lookup)[0], 34)
        self.assertEqual(promo.aggregate(promo.AVERAGE, [55, 67], lookup)[0], 487)
        empty, evidence = promo.aggregate(promo.AVERAGE, [68, 69], lookup)
        self.assertTrue(empty is None and evidence["zero_denominator"] and not evidence["missing_nm_ids"])
        self.assertEqual(promo.aggregate("total_" + promo.COUNT, [68], lookup)[0], 0)
        for bad in (None, SimpleNamespace(snapshot_date="2026-12-01", kind="missing"),
                    replace(report, covered_count=91), replace(report, current_promos_downloaded=2),
                    replace(report, items=items[:-1] + [items[0]]),
                    replace(report, items=[replace(items[0], promo_entry_price_best=float("nan"))] + items[1:]),
                    replace(report, items=[replace(items[0], promo_candidate_count=None)] + items[1:])):
            value, proof = promo.aggregate(promo.AVERAGE, ids, promo.index_report(bad))
            self.assertIsNone(value)
            self.assertTrue(proof["missing_nm_ids"] and not proof["zero_denominator"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
