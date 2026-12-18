"""Offline checks for independent sources using the normal SQLite writers."""
import base64
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps import wb_fbs_complete_snapshot_smoke as fbs
from apps.ads_partial_publication_smoke import partial
from apps.ads_verify_daily_spend_smoke import workbook
from apps.day_sources_smoke import DAY, CLOSED, ad_catalog, api, receipt
from apps.sheet_vitrina_v1_order_price_cutover_smoke import plan
from packages.application import ads_spend_verification as spend
from packages.application import change_registry_external as portal
from packages.application.change_registry import FACTS_TABLE, ChangeRegistryRepository, canonical_digest, target_identity
from packages.application.change_registry_writer import SUPPORTED_ACCOUNT_SCOPE
from packages.application.day_source_reader import read_day_evidence
from packages.application.day_sources import DatedEvidence, FUNNEL, bind_material_inputs
from packages.application.official_fbs_stock_read import OFFICIAL_STOCK_SOURCE
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.sheet_vitrina_v1_buyout_percent import (
    BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY, original_order_scope,
)

SELLER = "fixture-shop"
AT = DAY + "T16:00:00Z"  # 20:00 Tbilisi


class ReaderTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, SELLER_PORTAL_CANONICAL_SUPPLIER_ID=SELLER,
                                     CHANGE_REGISTRY_ACCOUNT_SCOPE=SUPPORTED_ACCOUNT_SCOPE))
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("offline only")))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.runtime = RegistryUploadDbBackedRuntime(self.root, day_source_reader=read_day_evidence)
        self.repo = ChangeRegistryRepository(self.root)
        self.repo.initialize_schema()

    def reader(self):
        conn = self.enterContext(closing(sqlite3.connect(self.runtime.db_path.as_uri() + "?mode=ro", uri=True)))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        return conn

    def fact(self, key, *, at=AT, start=None, proven=None, nm=101, advert=5,
             seller=SELLER, scope=SUPPORTED_ACCOUNT_SCOPE, kind="bid", placement="search"):
        field, before, after = {"bid": ("bid_minor", 500, 700),
                                "campaign": ("campaign_state", "active", "paused"),
                                "price": ("seller_price_minor", 50000, 70000)}[kind]
        return self.repo.append_fact(fact_id=key, seller_id=seller, account_scope=scope,
            target=target_identity(kind, nm_id=nm, advert_id=0 if kind == "price" else advert,
                                   placement=placement if kind == "bid" else ""),
            parameter_field=field, before_value=before, after_value=after,
            observed_from=start or at, observed_to=at, proven_at=proven or at,
            proof_kind="checkpoint_diff" if start else "wb_readback", evidence_digest=canonical_digest(key))

    def test_empty_and_unbound(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("PRAGMA query_only=ON")
            self.assertEqual(read_day_evidence(conn, day=DAY), DatedEvidence(DAY, ""))
            self.assertFalse(conn.in_transaction)
        self.fact("other-shop", seller="someone-else")
        self.fact("other-scope", scope="other")
        self.fact("recommendations", placement="recommendations")
        self.fact("price", kind="price")
        self.fact("early", at="2026-12-13T18:59:59.999999Z")
        self.fact("late", at=DAY+"T19:00:00Z")
        conn = self.reader()
        self.assertEqual(read_day_evidence(conn, day=DAY), DatedEvidence(DAY, ""))
        for day in ("bad", "20261214", "2026-12-14T00:00:00"):
            self.assertEqual(read_day_evidence(conn, day=day), DatedEvidence(day, ""))
        with patch.dict(os.environ, SELLER_PORTAL_CANONICAL_SUPPLIER_ID=" "):
            self.assertFalse(read_day_evidence(conn, day="2026-12-15").version)
        with patch.dict(os.environ, CHANGE_REGISTRY_ACCOUNT_SCOPE="other"):
            self.assertFalse(read_day_evidence(conn, day=DAY).version)

    def test_missing_columns_in_an_older_snapshot(self):
        self.fact("search")
        with closing(sqlite3.connect(self.runtime.db_path)) as db, db:
            portal.migrate(db)
            db.execute(f"ALTER TABLE {portal.EVIDENCE} RENAME COLUMN payload_digest TO previous_digest")
            self.assertEqual(read_day_evidence(db, day=DAY).campaign_changes, {101: DAY+"T20:00:00+04:00"})
            db.execute(f"ALTER TABLE {FACTS_TABLE} RENAME COLUMN mapping_version TO previous_version")
            self.assertEqual(read_day_evidence(db, day=DAY), DatedEvidence(DAY, ""))

    def test_confirmation_boundaries_and_read_pin(self):
        with closing(sqlite3.connect(self.runtime.db_path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        self.fact("start", at="2026-12-13T19:00:00.000001Z", nm=201)
        self.fact("previous", at=DAY+"T15:00:00Z")
        self.fact("search")
        self.fact("combined", at=DAY+"T16:00:00.000001Z", placement="combined")
        self.fact("state", at=DAY+"T18:59:59.999999Z", proven=DAY+"T19:05:00Z", nm=202, kind="campaign")
        db = self.reader()
        before = read_day_evidence(db, day=DAY)
        self.assertEqual(before.campaign_changes, {201: "2026-12-13T23:00:00.000001+04:00",
            101: DAY+"T20:00:00.000001+04:00", 202: DAY+"T22:59:59.999999+04:00"})
        self.assertFalse(read_day_evidence(db, day="2026-12-15").campaign_changes)
        self.fact("another-campaign", advert=7)
        self.assertEqual(read_day_evidence(db, day=DAY), before)
        self.assertTrue(db.in_transaction)
        self.assertEqual(db.total_changes, 0)
        after = read_day_evidence(self.reader(), day=DAY)
        self.assertEqual(after.campaign_changes, before.campaign_changes)
        self.assertNotEqual(after.version, before.version)
        self.fact("foreign", seller="other-shop")
        self.assertEqual(read_day_evidence(self.reader(), day=DAY), after)

    def test_portal_steps_across_dates_and_invalid_revision(self):
        self.fact("window", start=DAY+"T17:00:00Z", at=DAY+"T22:00:00Z")
        steps = []
        for hour, before, after in ((18, 500, 600), (21, 600, 700)):
            left, right = (f"{DAY}T{hour}:{minute}:00Z" for minute in ("00", "01"))
            change = dict(nm_id=101, advert_id=5, placement="search", parameter_field="bid_minor",
                          submitted_from=left, verified_at=right, before_value_integer=before, after_value_integer=after)
            raw = json.dumps({"receipts": [change]}).encode()
            steps.append(dict(observed_from=left, observed_to=right, before_value_integer=before,
                after_value_integer=after, evidence=dict(kind="portal_submit_readback", reference="offline",
                    receipt=change, artifact_digest="sha256:"+sha256(raw).hexdigest(),
                    artifact_base64=base64.b64encode(raw).decode())))
        request = dict(runtime_dir=str(self.root), hostname=socket.gethostname(), seller_id=SELLER,
            account_scope=SUPPORTED_ACCOUNT_SCOPE, actor="fixture",
            records=[dict(fact_id="window", source="wb_portal", reason="fixture", steps=steps)])
        adapter = portal.ExternalRegistryAdapter()
        adapter.apply(request, "offline", adapter.preview(request, "offline"))
        db = self.reader()
        self.assertEqual(read_day_evidence(db, day=DAY).campaign_changes, {101: DAY+"T22:01:00+04:00"})
        self.assertEqual(read_day_evidence(db, day="2026-12-15").campaign_changes,
                         {101: "2026-12-15T01:01:00+04:00"})
        db.close()
        with closing(sqlite3.connect(self.runtime.db_path)) as writer, writer:
            writer.execute(f"""INSERT INTO {portal.EVIDENCE}
                SELECT 'broken','window',2,'wrong_hash',payload_json,actor,registered_at,operation_id
                FROM {portal.EVIDENCE} WHERE fact_id='window'""")
        db = self.reader()
        self.assertFalse(read_day_evidence(db, day=DAY).campaign_changes)
        self.assertEqual(read_day_evidence(db, day="2026-12-15").campaign_changes,
                         {101: "2026-12-15T02:00:00+04:00"})

    def test_ads_omission_and_search_bid_are_independent(self):
        self.fact("state", nm=104, advert=6, kind="campaign")
        self.fact("search")
        catalog = ad_catalog()
        ids = catalog["fact_nm_ids"]
        payload = asdict(partial(day=DAY, nms=ids))
        diagnostics = payload["diagnostics"]
        diagnostics["source_observed_at"] = diagnostics["batches"][0]["source_observed_at"] = CLOSED
        # Self-reported hints and a single SKU amount cannot certify a campaign.
        diagnostics.update(campaign_activity={"6": dict(active=False, charges=0)}, outside_nm_ids=[104])
        self.runtime.save_temporal_source_slot_snapshot(source_key="ads_compact", snapshot_date=DAY,
            snapshot_role=spend.ROLE, captured_at="2026-12-15T01:00:00Z", payload=payload)
        with closing(sqlite3.connect(self.runtime.db_path)) as writer, writer:
            spend.ensure_schema(writer)
            raw = workbook([(101, 5, payload["items"][0]["ads_sum"]), (101, 6, 0)])
            info = dict(date_from=DAY, date_to=DAY, currency="RUB", seller_id=SELLER,
                        scope="all_products_all_campaigns", source="wb_promotion_product_statistics",
                        export_id="fixture", received_at=CLOSED, sha256=spend.digest(raw))
            preview, inserts = spend.preview(writer, raw, info, SELLER, datetime.fromisoformat(CLOSED))
            self.assertEqual(preview["decisions"]["101"], "verified_sku_spend")
            writer.executemany(f"INSERT INTO {spend.TABLE} VALUES(?,?,?,?,?,?,?)", inserts)
        db = self.reader()
        evidence = read_day_evidence(db, day=DAY)
        self.assertFalse(evidence.campaign_activity or evidence.campaign_roster)
        ads = receipt("ads_compact", payload, ids)
        def bind(at):
            bids = dict(requested_nm_ids=[101, 102], response_complete=True, fresh=True,
                        source_observed_at=at, version="sample")
            original = replace(plan([0, 0, 0]), metadata=dict(sku_catalog_scopes=catalog, day_sources_v1={
                DAY: dict(ads_compact=ads, ads_bids=bids)}))
            result = bind_material_inputs(original, db, now=datetime.fromisoformat(CLOSED), business_day=DAY,
                                          book={}, evidence_reader=read_day_evidence)
            return result.metadata["day_sources_v1"][DAY]
        sources = bind(AT)
        self.assertEqual(sources["ads_compact"]["omitted_campaign_ids"], [6])
        self.assertFalse(sources["ads_compact"]["response_complete"])
        self.assertEqual(sources["ads_bids"]["stale_nm_ids"], [101])
        self.assertEqual(bind(DAY+"T16:00:00.000001Z")["ads_bids"]["stale_nm_ids"], [])

    def test_buyout_overlay_cannot_repair_missing_original_orders(self):
        self.fact("state", kind="campaign")
        original = api(ids=(101,))
        original["diagnostics"]["requested_nm_ids"] = [101, 202]
        self.runtime.save_temporal_source_slot_snapshot(source_key=FUNNEL, snapshot_date=DAY,
            snapshot_role=spend.ROLE, captured_at="2026-12-15T01:00:00Z", payload=original)
        self.runtime.save_temporal_source_snapshot(source_key=BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY,
            snapshot_date=DAY, captured_at="2026-12-20T01:00:00Z", payload=api(ids=(101, 202)))
        self.assertFalse(read_day_evidence(self.reader(), day=DAY).order_scope)
        result = original_order_scope(self.runtime, DAY)
        self.assertEqual(result["ordered_nm_ids"], [101])
        self.assertEqual(result["missing_nm_ids"], [202])
        self.assertFalse(result["complete"])

    def test_repeated_omission_after_explicit_zero_is_not_a_quantity(self):
        fbs._seed(self.runtime.db_path)
        clock = fbs.Clock()
        clock.value = datetime.fromisoformat(AT)
        class WithExplicitZero(fbs.OfficialSource):
            def list_stocks(self, **request):
                rows = super().list_stocks(**request)
                if request["warehouse_id"] == fbs.MOSCOW_WAREHOUSE_ID:
                    rows.append(fbs.WbFbsStock(chrt_id=9002, amount=0))
                return rows
        for source in (WithExplicitZero(), fbs.OfficialSource(), fbs.OfficialSource()):
            result = fbs.WbFbsWarehouseRegistry(db_path=self.runtime.db_path, runtime_dir=self.root,
                timestamp_factory=clock, source=source, catalog_source=fbs.CatalogSource()).collect()
            self.assertTrue(result["source_generation"]["complete"])
        self.fact("search")
        db = self.reader()
        self.assertFalse(read_day_evidence(db, day=DAY).absences)
        original = replace(plan([0, 0, 0]), metadata=dict(day_sources_v1={
            DAY: dict(stocks=dict(requested_nm_ids=[101, 202, 303]))}))
        result = bind_material_inputs(original, db, now=datetime.fromisoformat(CLOSED), business_day=DAY,
                                      book={}, evidence_reader=read_day_evidence)
        stock = result.metadata["day_sources_v1"][DAY][OFFICIAL_STOCK_SOURCE]
        moscow = stock["facilities"]["fac_moscow"]["pairs"]["101"]["9002"]
        orenburg = stock["facilities"]["fac_orenburg"]["pairs"]["101"]["9002"]
        self.assertEqual((moscow["value"], moscow["origin"]), (None, "unknown"))
        self.assertEqual((orenburg["value"], orenburg["origin"]), (0, "explicit_wb_row"))
        self.assertIn(101, stock["missing_nm_ids"])
        self.assertIn(101, stock["positive_nm_ids"])


if __name__ == "__main__":
    main()
