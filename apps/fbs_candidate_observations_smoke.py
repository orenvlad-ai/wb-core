"""Native nomenclature and FBS observer with synthetic WB responses only."""
from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import sqlite3
import sys
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import sku_catalog_day_scope_smoke as native, wb_fbs_complete_snapshot_smoke as fbs
from packages.application import metric_day_evidence as metrics, wb_fbs_warehouse_registry as registry
from packages.application.day_stock_sources import evening_stock
from packages.application.fbs_accounting_historical_sources import archived_quantity_snapshot
from packages.application.fbs_snapshot_cost_sources import capture_current
from packages.application.official_fbs_stock_read import OFFICIAL_STOCK_SOURCE, read_complete_official_fbs_stock
from packages.application.stock_catalog_scope import load_stock_catalog_scope

DAY, NEW = native.DAY, native.NEW
AT = datetime.fromisoformat(DAY+"T16:00:00Z")


class Transport(fbs.OfficialSource):
    def __init__(self, *, omit=(), drift=None, fail=None, positive=NEW[0]):
        self.calls = []
        self.omit, self.drift, self.fail = omit, drift, fail
        self.positive = positive

    def list_stocks(self, *, warehouse_id, chrt_ids):
        self.calls.append((warehouse_id, list(chrt_ids)))
        if self.fail in chrt_ids:
            raise RuntimeError("offline fixture")
        observed_before = sum(1 for _, ids in self.calls if self.drift in ids)
        return [fbs.WbFbsStock(chrt_id=c, amount=(1 if self.drift == c and observed_before > 2
            else 8 if c == self.positive * 10 and warehouse_id == fbs.MOSCOW_WAREHOUSE_ID else 0))
            for c in chrt_ids if c not in self.omit]


class Catalog:
    def __init__(self, ids, *, exclude=None):
        self.ids = ids
        self.exclude = exclude

    def fetch_catalog_snapshot(self):
        return fbs.WbContentCatalogSnapshot.from_cards([
            fbs.WbContentCard(nm_id=nm, vendor_code=str(nm), title=str(nm), subject_name="fixture",
                updated_at=AT.isoformat(), barcodes=[str(nm)], chrt_ids=[nm*10, nm*10+1])
            for nm in self.ids if nm != self.exclude
        ], pages_fetched=1, terminal_short_page=True, cursor_chain_digest="sha256:fixture")


class Candidates(TestCase):
    def setUp(self):
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("offline only")))
        self.case = native.NativeScopeTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.path = self.case.runtime.db_path
        self.clock = fbs.Clock()
        self.clock.value = AT
        # Use the exact two mapped facilities from the official FBS fixture.
        fixture_path = self.path.parent / "warehouse-fixture.sqlite3"
        fbs._seed(fixture_path)
        with closing(sqlite3.connect(fixture_path)) as source, closing(sqlite3.connect(self.path)) as db, db:
            for name in (fbs.FACILITIES_TABLE, fbs.FACILITY_PROFILES_TABLE, fbs.WAREHOUSE_MAPPINGS_TABLE):
                rows = source.execute(f"SELECT * FROM {name}").fetchall()
                db.executemany(f"INSERT INTO {name} VALUES({','.join('?' for _ in rows[0])})", rows)

    def read(self):
        db = self.enterContext(closing(sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True)))
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return db

    def collect(self, transport, *, exclude=None):
        return registry.WbFbsWarehouseRegistry(db_path=self.path, runtime_dir=self.path.parent,
            timestamp_factory=self.clock, source=transport, catalog_source=Catalog(self.ids, exclude=exclude)).collect()

    def evening(self, db):
        return evening_stock(db, day=DAY, nm_ids=self.ids, now=native.NOW)[OFFICIAL_STOCK_SOURCE]

    def pending(self):
        self.case.supplier.sync_nomenclature_with_wb()
        self.ids = NEW

    def mixed(self):
        self.pending()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(f"UPDATE {native.catalog.ITEMS} SET is_active=1 WHERE nm_id=?", (NEW[0],))
            db.execute(f"UPDATE {native.catalog.ITEMS} SET is_hidden=1 WHERE nm_id=?", (NEW[1],))

    def candidates_only(self):
        before = load_stock_catalog_scope(self.path, include_candidates=True)
        self.assertCountEqual(before["nm_ids"], self.ids)
        self.assertFalse(load_stock_catalog_scope(self.path)["nm_ids"])
        source = Transport()
        model = self.collect(source)
        self.assertFalse(model["source_generation"]["complete"])
        self.assertEqual(len(source.calls), 4)
        for _, sizes in source.calls:
            self.assertCountEqual(sizes, [n*10+i for n in self.ids for i in (0, 1)])
        db = self.read()
        self.assertEqual(db.execute(f"SELECT count(*) FROM {registry.STOCK_ROWS_TABLE}").fetchone()[0], 0)
        self.assertEqual(registry.dated_stock_observations(db, business_date=DAY, nm_ids=None), {})
        self.assertEqual(load_stock_catalog_scope(self.path, include_candidates=True), before)
        self.assertFalse(load_stock_catalog_scope(self.path)["nm_ids"])
        proof = self.evening(db)
        self.assertTrue(proof["response_complete"])
        self.assertEqual(proof["positive_nm_ids"], [NEW[0]])
        self.assertCountEqual(proof["received_nm_ids"], self.ids)
        self.assertEqual(proof["requested_chrt_count"], len(self.ids)*2)
        self.assertEqual(len(proof["facilities"]), 2)
        self.assertEqual(db.total_changes, 0)
        scopes = self.case.scopes()
        self.assertIn(NEW[0], scopes.day_scope(DAY)["auto_required_nm_ids"])
        # Supply the independent WB leg. The FBS leg is the actual retained
        # SQLite capture all the way through final cell validation.
        def wb(*args, verified_runs, **kw):
            verified_runs.append(dict(requested_nm_ids=self.ids, explicit_nm_ids=self.ids,
                observed_at=AT.isoformat(), snapshot_id="wb", skus={str(n): 0 for n in self.ids}))
            return {}
        with patch("packages.application.day_stock_sources.read_official_wb_day_observations", side_effect=wb):
            public = scopes.public()
            sources = evening_stock(db, day=DAY, nm_ids=self.ids, now=native.NOW, catalog=public)
            ctx = metrics.freeze_day(runtime=None, state=None, scopes=scopes, day=DAY, statuses=[],
                    metadata={"sku_catalog_scopes": public, "day_sources_v1": {DAY: sources}})
            self.assertEqual(metrics.Evidence(ctx).issue(OFFICIAL_STOCK_SOURCE), "")

    def test_ten_pending_in_shadow(self):
        self.pending()
        self.candidates_only()

    def test_unified_107_without_inventory_activation(self):
        self.case.seed()
        self.ids = self.case.ids
        self.assertEqual(len(self.ids), 107)
        with patch.dict(os.environ, WBC_SKU_CATALOG_CYCLE_MODE="unified"):
            self.candidates_only()

    def test_mixed_retains_exact_accounting_generation_and_exports(self):
        self.mixed()
        with patch.dict(os.environ, WBC_SKU_CATALOG_CYCLE_MODE="legacy"):
            baseline = self.collect(Transport(positive=NEW[2]))
        candidate = self.collect(Transport(positive=NEW[2]))
        self.assertTrue(candidate["source_generation"]["complete"])
        for field in ("catalog_scope", "generation_digest", "cardinality", "warehouses"):
            self.assertEqual(candidate["source_generation"][field], baseline["source_generation"][field])
        for model in (candidate, baseline):
            for warehouse in model["warehouses"]:
                warehouse["stock_readback"].pop("snapshot_at")
        self.assertEqual(candidate["warehouses"], baseline["warehouses"])
        db = self.read()
        self.assertEqual({r[0] for r in db.execute(f"SELECT DISTINCT nm_id FROM {registry.STOCK_ROWS_TABLE}")},
                         set(NEW[:2]))
        official = read_complete_official_fbs_stock(db, day=DAY, now=self.clock.value, universe=None)
        self.assertEqual(set(official["skus"]), set(NEW[:2]))
        current = capture_current(self.path, now=self.clock.value, include_baseline=False, connection=db)
        archived = archived_quantity_snapshot(db, day=DAY, observed_at=self.clock.value.isoformat())
        prior = archived_quantity_snapshot(db, day=DAY, observed_at=self.clock.value.isoformat(),
                                           generation_id=baseline["source_generation"]["generation_id"])
        self.assertTrue(current["quantity_snapshot"]["complete"])
        self.assertEqual(archived["rows"], prior["rows"])
        self.assertEqual(current["quantity_snapshot"]["rows"], prior["rows"])
        with self.assertRaisesRegex(ValueError, "outside_complete_catalog"):
            read_complete_official_fbs_stock(db, day=DAY, now=self.clock.value, universe=NEW)
        self.assertEqual(set(registry.dated_stock_observations(db, business_date=DAY, nm_ids=None)), set(NEW[:2]))
        proof = self.evening(db)
        self.assertTrue(proof["response_complete"])
        self.assertEqual(proof["received_nm_ids"], NEW)
        self.assertEqual(proof["positive_nm_ids"], [NEW[2]])
        subset = evening_stock(db, day=DAY, nm_ids=[NEW[2]], now=native.NOW)[OFFICIAL_STOCK_SOURCE]
        self.assertEqual(subset["received_nm_ids"], [NEW[2]])
        for warehouse in subset["facilities"].values():
            self.assertEqual(set(warehouse["pairs"]), {str(NEW[2])})

    def test_observation_is_immutable_and_corrupt_copy_fails_closed(self):
        self.mixed()
        self.collect(Transport(positive=NEW[2]))
        table = registry.CANDIDATE_OBSERVATIONS
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                db.execute(f"UPDATE {table} SET evidence_digest='changed'")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "new capture"):
                db.execute(f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}")
            # Isolate a damaged evidence record in this temporary transaction.
            db.execute("DROP TRIGGER wb_fbs_candidates_no_update")
            db.execute(f"UPDATE {table} SET evidence_digest='changed'")
            self.assertFalse(self.evening(db)["response_complete"])
            self.assertTrue(registry._complete_source_generation(db)["complete"])
            db.rollback()

    def test_candidate_omission_is_unknown_and_cannot_hide_positive_size(self):
        self.pending()
        self.collect(Transport(omit=[NEW[0]*10+1, NEW[1]*10]))
        result = self.evening(self.read())
        self.assertFalse(result["response_complete"])
        self.assertEqual(result["positive_nm_ids"], [NEW[0]])
        self.assertEqual(result["missing_nm_ids"], NEW[:2])
        pair = result["facilities"]["fac_moscow"]["pairs"][str(NEW[0])][str(NEW[0]*10+1)]
        self.assertEqual((pair["origin"], pair["value"]), ("unknown", None))

    def test_malformed_size_cannot_shrink_the_expected_card(self):
        from packages.adapters.wb_content import _normalize_card
        from dataclasses import replace
        self.mixed()
        nm = NEW[3]
        key = nm*10
        raw = {"nmID": nm, "sizes": [{"chrtID": str(key)}, {"chrtId": key + 1}]}
        self.assertEqual(_normalize_card(raw).chrt_ids, [key, key + 1])
        self.assertIsNone(_normalize_card(dict(raw, nmID=nm+.5)).nm_id)
        snapshot = Catalog(self.ids).fetch_catalog_snapshot()
        for malformed in (key+.5, False, True, None, str(key)+".1", key+1):
            raw["sizes"][0]["chrtID"] = malformed
            bad = _normalize_card(raw)
            self.assertEqual(bad.chrt_ids, [])
            cards = [bad if c.nm_id == nm else c for c in snapshot.cards]
            with patch.object(Catalog, "fetch_catalog_snapshot", return_value=replace(snapshot, cards=cards)):
                model = self.collect(Transport())
            self.assertTrue(model["source_generation"]["complete"])
        self.assertFalse(self.evening(self.read())["response_complete"])

    def test_invalid_stock_values_cannot_prove_a_zero(self):
        import json
        key = NEW[3]*10
        source = registry.HttpBackedWbFbsOrdersSource(max_retries=0)
        with patch.dict(os.environ, WB_API_TOKEN="offline"):
            for size, amount in ((key + .5, 0), (key, False), (key, .9), (True, 0), (key, -1)):
                raw = json.dumps({"stocks": [{"chrtId": size, "amount": amount}]}).encode()
                with self.subTest(size=size, amount=amount), patch.object(
                        source, "_open_with_retry", return_value=(200, "application/json", raw)):
                    with self.assertRaises(ValueError):
                        source.list_stocks(warehouse_id=1, chrt_ids=[key])
            raw = json.dumps({"stocks": [{"chrtId": str(key), "amount": 0}]}).encode()
            with patch.object(source, "_open_with_retry", return_value=(200, "application/json", raw)):
                self.assertEqual(source.list_stocks(warehouse_id=1, chrt_ids=[key])[0].amount, 0)
        self.mixed()

        class Invalid(Transport):
            def list_stocks(self, **kwargs):
                rows = super().list_stocks(**kwargs)
                return [fbs.WbFbsStock(row.chrt_id, False) if row.chrt_id == key else row for row in rows]

        self.assertTrue(self.collect(Invalid())["source_generation"]["complete"])
        self.assertFalse(self.evening(self.read())["response_complete"])

    def test_failed_candidate_does_not_fail_normal_accounting_chunk(self):
        self.mixed()
        transport = Transport(fail=NEW[3]*10)
        model = self.collect(transport)
        self.assertTrue(model["source_generation"]["complete"])
        self.assertEqual(model["source_generation"]["catalog_scope"]["requested_nm_ids"], NEW[:2])
        owned = {n*10+i for n in NEW[:2] for i in (0, 1)}
        self.assertEqual([set(ids) for _, ids in transport.calls[:4]], [owned] * 4)
        self.assertTrue(all(not set(ids) & owned for _, ids in transport.calls[4:]))
        self.assertFalse(self.evening(self.read())["response_complete"])

    def test_candidate_drift_missing_card_and_failed_additional_batch_do_not_change_inventory(self):
        self.mixed()
        with patch.object(registry, "MAX_STOCK_CHUNK", 4):
            for source, missing in ((Transport(drift=NEW[2]*10), None),
                                    (Transport(), NEW[2]), (Transport(fail=NEW[3]*10), None)):
                model = self.collect(source, exclude=missing)
                self.assertTrue(model["source_generation"]["complete"])
                self.assertEqual(model["source_generation"]["catalog_scope"]["requested_nm_ids"], NEW[:2])
        db = self.read()
        self.assertEqual(db.execute(f"SELECT count(*) FROM {registry.CANDIDATE_OBSERVATIONS}").fetchone()[0], 0)
        self.assertFalse(self.evening(db)["response_complete"])


if __name__ == "__main__":
    main()
