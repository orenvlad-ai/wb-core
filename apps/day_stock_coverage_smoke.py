"""Offline coverage of retained evening stock. No inventory writes during evaluation."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import sys
from unittest import TestCase, main

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.day_sources_smoke import (DAY, EVENING, FBS, FBS_PREFIX, FBS_QTY, NM, PIN, WB_QTY,
                                    physical_read, stock_inputs)
from packages.application import day_sources, day_stock_sources as stock, metric_day_evidence as evidence
from packages.application.warehouse_functional import _hash, _stable_id

IDS = list(range(1, 98))
AT = DAY + "T21:05:42+04:00"


def wb_connection():
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE sheet_vitrina_v1_warehouse_wb_snapshots(
          snapshot_id,version_id,snapshot_date,fetched_at,pagination_complete,requested_nm_ids_json,
          items_json,raw_rows_json,page_offsets_json,page_count,raw_row_count,raw_rows_digest);
        CREATE TABLE sheet_vitrina_v1_warehouse_functional_versions(
          version_id,status,business_effective_date,source_watermarks_json);
    """)
    return db


def store_wb(db, count, at=AT, *, requested=IDS, pages=1, version="good"):
    # The retained dense representation also contains zeros for absent rows.
    # Only raw nmId membership distinguishes an explicit zero.
    raw = [dict(nmId=n, chrtId=n+100, warehouseId=5, quantity=int(n == 1)*12,
                inWayToClient=0, inWayFromClient=0) for n in requested[:count]]
    items = [dict(nm_id=n, quantity=int(n == 1)*12, in_way_to_client=0, in_way_from_client=0,
                  wb_contour_quantity=int(n == 1)*12) for n in requested]
    digest = "sha256:" + _hash(sorted(raw, key=lambda r: json.dumps(r, sort_keys=True, separators=(",", ":"))))
    identity = _stable_id("wbsnapv", dict(source_snapshot_id=at, version_id=at))
    watermark = dict(snapshot_id=at, requested_count=len(requested), fetched_at=at, pagination_complete=True,
                     raw_row_count=count, digest=digest)
    db.execute("INSERT INTO sheet_vitrina_v1_warehouse_functional_versions VALUES(?,?,?,?)",
               (at, version, DAY, json.dumps(dict(wb_snapshot=watermark))))
    db.execute("INSERT INTO sheet_vitrina_v1_warehouse_wb_snapshots VALUES(?,?,?,?,?,?,?,?,'[0]',1,?,?)",
               (identity, at, DAY, at, pages, json.dumps(requested), json.dumps(items), json.dumps(raw), count, digest))
    return identity


def read_wb(db):
    db.execute("PRAGMA query_only=ON")
    return stock.evening_stock(db, day=DAY, nm_ids=IDS, now=PIN)["stocks"]


class EveningStock(TestCase):
    def test_partial_verified_request_preserves_date_version_and_explicit_zero(self):
        with closing(wb_connection()) as db:
            snapshot_id = store_wb(db, 75)
            before = db.total_changes
            r = read_wb(db)
            self.assertEqual(db.total_changes, before)
            self.assertEqual(read_wb(db), r)
        self.assertEqual((r["snapshot_id"], r["source_as_of_date"], r["source_observed_at"]), (snapshot_id, DAY, AT))
        self.assertTrue(r["fresh"] and day_sources._intact(r, "stocks", DAY))
        self.assertEqual(r["version_id"], AT)
        self.assertEqual(r["received_nm_ids"], IDS[:75])
        self.assertEqual(r["missing_nm_ids"], IDS[75:])
        self.assertFalse(r["response_complete"] or r["calculations"])
        self.assertEqual(r["facts"]["1"][WB_QTY]["source_value"], 12)
        self.assertEqual(r["facts"]["75"][WB_QTY]["source_value"], 0)
        self.assertIsNone(r["facts"]["76"][WB_QTY]["source_value"])
        self.assertIsNone(r["facts"]["76"][WB_QTY]["day_max"])
        self.assertEqual(r["reason"], "coverage_unknown")
        self.assertEqual(evidence._receipt_issue("stocks", r, DAY, set(IDS)), "coverage_unknown")
        self.assertEqual(evidence._receipt_issue("stocks", r, "2026-12-15", set(IDS)), "wrong_date")
        r["version_id"] = "tampered"
        self.assertEqual(evidence._receipt_issue("stocks", r, DAY, set(IDS)), "version_conflict")

    def test_full_snapshot_priority_and_no_unverified_fallback(self):
        with closing(wb_connection()) as db:
            store_wb(db, 97, EVENING)
            store_wb(db, 75)
            result = read_wb(db)
            self.assertEqual(result["source_observed_at"], EVENING)
            self.assertTrue(result["response_complete"])
        for changes in (None, dict(at=DAY+"T23:00:00+04:00"), dict(pages=0), dict(version="bad"),
                        dict(requested=IDS[:-1])):
            with self.subTest(changes=changes), closing(wb_connection()) as db:
                if changes:
                    store_wb(db, 75, **changes)
                r = read_wb(db)
                self.assertFalse(r["fresh"] or r["response_complete"] or r["received_nm_ids"])
                self.assertIsNone(r["source_as_of_date"])
                self.assertIsNone(r["observation_version"])
                self.assertEqual(r["reason"], "coverage_unknown" if changes and "requested" in changes
                                 else "source_missing")

    def test_two_warehouses_resets_and_disappearing_positive(self):
        inputs, proof = stock_inputs(mixed=True, both=True)
        _, _, runs = inputs
        with physical_read(inputs):
            def read(absences=None):
                return stock.evening_stock(None, day=DAY, nm_ids=[NM], now=PIN, absences=absences)[FBS]
            unknown = read()
            self.assertEqual(unknown["reason"], "stock_unconfirmed")
            self.assertEqual(unknown["facts"][str(NM)][FBS_PREFIX+"orenburg"]["value"], 0)
            self.assertIsNone(unknown["facts"][str(NM)][FBS_QTY]["value"])
            checked = read(proof.absences)
            self.assertTrue(checked["response_complete"])
            self.assertIsNone(checked["facts"][str(NM)][FBS_QTY]["value"])
            prior = deepcopy(runs[0])
            prior[0].update(snapshot_at=DAY+"T19:00:00+04:00", run_id="prior")
            prior[1][1].update(provenance="explicit_wb_row", amount=2)
            runs.append(prior)
            self.assertFalse(read(proof.absences)["response_complete"])
            for row in runs[0][1]:
                row.update(amount=0, provenance="explicit_wb_row")
            reset = read()
            self.assertTrue(reset["response_complete"])
            self.assertEqual(reset["facts"][str(NM)][FBS_QTY]["value"], 0)
            self.assertEqual(reset["positive_nm_ids"], [NM])
            runs[0][0]["generation_digest"] = "different"
            self.assertEqual(read()["reason"], "version_conflict")
            runs[0][0].pop("generation_digest")
            runs[0][1].pop()
            self.assertEqual(read()["reason"], "stock_unconfirmed")


if __name__ == "__main__":
    main()
