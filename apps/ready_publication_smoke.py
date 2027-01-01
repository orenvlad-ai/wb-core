#!/usr/bin/env python3
"""Real CAS, source drift, two-commit crash and bound management readers.

Only disposable databases are used. Child processes stop at explicit barriers,
not timing guesses; no production API, refresh or business document is sent.
"""
from contextlib import ExitStack, closing, contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ci.fixture_process import checkpoint, fixture_process
from apps.fbs_snapshot_cost_smoke import capture, document
from apps.fbs_inventory_presentation_smoke import retained, row as contract_row
from apps.shared_sku_cost_smoke import wb
from packages.application import fbs_accounting_runtime as book
from packages.application import registry_upload_db_backed_runtime as dbmod
from packages.application import ready_publication as publication
# Native rollover selection imports date consumers; initialize before fixture clock mocks.
from packages.application import web_vitrina_window_v3 as _rollover_window
from packages.application.fbs_snapshot_cost import fingerprint
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.business_time import current_business_date_iso
from packages.contracts.sheet_vitrina_v1 import SheetVitrinaV1Envelope, SheetVitrinaV1TemporalSlot, SheetVitrinaWriteTarget

DAY = "2026-09-08"
OUTER = "2026-09-07"
NOW = datetime(2026, 9, 8, 14, tzinfo=timezone.utc)
STAMP = NOW.isoformat().replace("+00:00", "Z")


@contextmanager
def clock(now=NOW):
    business_date = current_business_date_iso(now)
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz else now.replace(tzinfo=None)

    with patch.object(dbmod, "datetime", FixedDateTime), patch.object(book, "datetime", FixedDateTime), \
         patch("packages.business_time.current_business_date_iso", return_value=business_date):
        yield


def make_book(root, *, quantity="1000", opening=False, now=NOW, typed=False):
    day = current_business_date_iso(now)
    stamp = now.isoformat().replace("+00:00", "Z")
    image = capture(day, quantity=quantity, docs=[] if opening else [document(day=day)], timestamp=stamp)
    image["captured_at"] = stamp
    component = wb(day)
    if typed:
        image["quantity_snapshot"].update(source="official_fbs_stock_snapshot_v1", facility_evidence={
            "ff-1": {"facility_name": "Fixture", "stock_run_id": "run-" + day,
                "stock_digest": "digest-" + day, "mapping_id": "mapping-1", "captured_at": stamp}})
        component.update(source={"snapshot_date": day, "fetched_at": stamp},
            authority_complete=True, requested_nm_ids=[1])
        component["rows"][0]["components"] = {"physical": "500"}
        component["source_digest"] = fingerprint({key: value for key, value in component.items() if key != "source_digest"})
    image["source_digest"] = fingerprint({key: value for key, value in image.items() if key != "source_digest"})
    with patch.object(book, "capture_current", return_value=image), \
         patch.object(book, "capture_wb_component", return_value=component), \
         patch.object(book, "capture_retained_stages", return_value=retained(component)):
        return book.prepare(root, now=now, opening=opening)


def make_management_book(root, *, now=NOW, opening=False, with_correction=True):
    from apps.fbs_document_cost_smoke import capture as cost_capture, management_correction
    day = current_business_date_iso(now)
    stamp = now.isoformat().replace('+00:00', 'Z')
    basis = [('A', nm, 100, '100') for nm in range(1, 5)]
    correction = management_correction(DAY)
    image = cost_capture(day, docs=[] if opening or not with_correction else [correction], rows=basis, fbo=basis)
    image['captured_at'] = image['quantity_snapshot']['captured_at'] = stamp
    image['source_digest'] = fingerprint({k: v for k, v in image.items() if k != 'source_digest'})
    component = wb(day)
    component['rows'] = [{**component['rows'][0], 'nm_id': nm} for nm in range(1, 5)]
    component['source_digest'] = fingerprint({k: v for k, v in component.items() if k != 'source_digest'})
    with patch.object(book, 'capture_current', return_value=image), \
         patch.object(book, 'capture_wb_component', return_value=component), \
         patch.object(book, 'capture_retained_stages', return_value=retained(component)):
        return book.prepare(root, now=now, opening=opening)


def make_plan(as_of_date=OUTER, day=DAY):
    rows = [["cost", "SKU:1|our_wb_unit_cost_rub", 91, 92],
            ["capital", "SKU:1|own_capital_FF_capital_rub", 888, 999],
            ["orders", "SKU:1|ordersCount", 11, 12],
            ["unrelated", "SKU:1|foreign_metric", 314, 159]]
    return SheetVitrinaV1Envelope("test-v1", "same-snapshot-id", as_of_date, [as_of_date, day],
        [SheetVitrinaV1TemporalSlot("previous", "previous", as_of_date), SheetVitrinaV1TemporalSlot("current", "current", day)],
        {}, [SheetVitrinaWriteTarget("DATA_VITRINA", "A1", "A1:D5", "A:D", "replace", False,
            ["label", "key", as_of_date, day], rows, len(rows), 4),
            SheetVitrinaWriteTarget("STATUS", "A1", "A1:B1", "A:B", "replace", False,
                ["key", "value"], [], 0, 2)])


def seed(root):
    runtime = RegistryUploadDbBackedRuntime(runtime_dir=root)
    bundle = json.loads((ROOT / "artifacts/registry_upload_http_entrypoint/input/registry_upload_bundle__fixture.json").read_text())
    result = runtime.ingest_bundle(bundle, activated_at=STAMP)
    assert result.status == "accepted", result
    return runtime


def save(runtime, plan, *, expected=None, prepared=None, now=NOW):
    current = runtime.load_current_state()
    if expected is None:
        expected = runtime.prepare_sheet_vitrina_ready_publication(bundle_version=current.bundle_version, as_of_date=plan.as_of_date)
    with clock(now):
        return runtime.save_sheet_vitrina_ready_snapshot(current_state=current, plan=plan,
            refreshed_at=now.isoformat().replace("+00:00", "Z"), expected=expected, _prepared_book=prepared)


def book_ready_child(channel, root):
    runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(root))
    prepared = make_book(Path(root), quantity="1900")
    with patch.object(book, "_after_book_commit", side_effect=lambda: checkpoint(channel, "book_committed")):
        save(runtime, runtime.load_sheet_vitrina_ready_snapshot(), prepared=prepared)
    checkpoint(channel, "ready_committed")


def cas_child(channel, db_path, expected):
    checkpoint(channel, "prepared")
    with sqlite3.connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            publication.replace_ready(conn, expected=expected, plan_json="child",
                activated_at="a", snapshot_id="s", plan_version="v", refreshed_at="r")
        except publication.ReadyPublicationConflict:
            checkpoint(channel, "conflict")
        else:
            raise AssertionError("stale candidate was accepted")


def committed_child(channel, root):
    runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(root))
    save(runtime, make_plan(), prepared=make_book(Path(root), quantity="1900"))
    checkpoint(channel, "ready_committed_before_ack")


class SupplierQueryIndexTests(unittest.TestCase):
    def test_existing_and_late_warehouse_sources_keep_their_ordered_pins(self):
        table = "sheet_vitrina_v1_warehouse_unmatched_doprinato"
        query = f"SELECT * FROM {table} WHERE version_id=? ORDER BY unmatched_id"
        requests = [(query, (version,)) for version in ("one", "two", "empty")]
        with closing(sqlite3.connect(":memory:")) as conn:
            publication.ensure_material_revisions(conn)
            conn.execute(f"CREATE TABLE {table}(unmatched_id TEXT PRIMARY KEY,version_id TEXT,value INTEGER)")
            conn.executemany(f"INSERT INTO {table} VALUES(?,?,?)",
                             [("c", "two", 3), ("b", "one", 2), ("a", "two", 1)])
            conn.commit()
            expected = publication.pin_queries(conn, requests)
            conn.execute("BEGIN")
            publication.ensure_material_revisions(conn)
            conn.rollback()
            self.assertFalse(conn.execute("SELECT 1 FROM sqlite_master WHERE name='warehouse_unmatched_by_version'").fetchone())
            publication.ensure_material_revisions(conn)
            publication.ensure_material_revisions(conn)
            self.assertEqual([row[2] for row in conn.execute("PRAGMA index_info(warehouse_unmatched_by_version)")],
                             ["version_id", "unmatched_id"])
            self.assertIn("SEARCH", conn.execute("EXPLAIN QUERY PLAN " + query, ("one",)).fetchone()[3])
            publication.check_queries(conn, expected)
            for sql in (f"UPDATE {table} SET value=4 WHERE unmatched_id='a'",
                        f"DELETE FROM {table} WHERE unmatched_id='b'",
                        f"INSERT INTO {table} VALUES('d','empty',5)"):
                conn.execute(sql)
                with self.assertRaises(publication.ReadyPublicationConflict):
                    publication.check_queries(conn, expected)
                conn.rollback()
            publication.check_queries(conn, expected)


class IntakeEvidenceIndexTests(unittest.TestCase):
    def test_dated_absence_checks_keep_exact_cutoffs_and_use_indexed_lookups(self):
        prefix = "sheet_vitrina_v1_"
        unmatched = prefix + "warehouse_unmatched_doprinato"
        rows = prefix + "wb_fbs_stock_snapshot_rows"
        runs = prefix + "wb_fbs_stock_snapshot_runs"
        queries = {
            "warehouse_unmatched_by_nm_created":
                f"SELECT 1 FROM {unmatched} WHERE nm_id=? AND created_at<=? LIMIT 1",
            "wb_fbs_nonzero_by_nm_run":
                f"SELECT 1 FROM {rows} b JOIN {runs} r USING(run_id) "
                "WHERE b.nm_id=? AND r.snapshot_at<=? AND b.amount<>0 LIMIT 1",
        }
        with closing(sqlite3.connect(":memory:")) as conn:
            publication.ensure_material_revisions(conn)
            conn.executescript(f"""
                CREATE TABLE {unmatched}(unmatched_id TEXT PRIMARY KEY, version_id TEXT,
                                         nm_id INTEGER, created_at TEXT);
                CREATE TABLE {runs}(run_id TEXT PRIMARY KEY, snapshot_at TEXT);
                CREATE TABLE {rows}(run_id TEXT, seller_warehouse_id INTEGER, nm_id INTEGER, amount INTEGER);
                CREATE INDEX by_warehouse ON {rows}(seller_warehouse_id,nm_id,run_id);
                INSERT INTO {unmatched} VALUES ('x','v1',1,'2026-12-01'), ('y','v2',2,'2026-12-03');
                INSERT INTO {runs} VALUES ('a','2026-12-01'), ('b','2026-12-03');
                INSERT INTO {rows} VALUES ('a',10,1,1), ('a',10,2,0), ('b',20,2,5), ('b',20,3,0);
            """)

            def check_results():
                for sql in queries.values():
                    for nm, day, found in ((1, 1, True), (2, 2, False), (2, 3, True),
                                           (3, 4, False), (4, 4, False)):
                        result = conn.execute(sql, (nm, f"2026-12-{day:02d}")).fetchone()
                        self.assertEqual(bool(result), found)

            check_results()
            conn.execute("BEGIN")
            publication.ensure_material_revisions(conn)
            conn.rollback()
            for index in queries:
                self.assertFalse(conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (index,)).fetchone())
            publication.ensure_material_revisions(conn)
            publication.ensure_material_revisions(conn)
            check_results()
            for index, sql in queries.items():
                plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, (2, "2026-12-02"))]
                self.assertTrue(any("SEARCH" in step and index in step for step in plan), plan)
            conn.execute(f"INSERT INTO {rows} VALUES ('a',30,3,2)")
            conn.execute(f"INSERT INTO {unmatched} VALUES ('z','v3',3,'2026-12-02')")
            for sql in queries.values():
                self.assertTrue(conn.execute(sql, (3, "2026-12-02")).fetchone())


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runtime = seed(self.root)
        self.current = self.runtime.load_current_state()

    def expected(self):
        return self.runtime.prepare_sheet_vitrina_ready_publication(bundle_version=self.current.bundle_version, as_of_date=OUTER)

    def test_management_acceptance_actual_ready_preserves_frozen_history_and_next_day(self):
        from packages.application import web_vitrina_management_history as economics
        initial, expected = make_management_book(self.root, opening=True, now=datetime(2026, 9, 7, 14, tzinfo=timezone.utc))
        book.save(self.root, initial, expected=expected, operation_id='management-opening')
        ordinary, expected = make_management_book(self.root, with_correction=False)
        book.save(self.root, ordinary, expected=expected, operation_id='management-before-correction')
        save(self.runtime, make_plan())
        previous = self.runtime.load_sheet_vitrina_ready_snapshot(OUTER)
        accepted, expected = make_management_book(self.root)
        book.save(self.root, accepted, expected=expected, operation_id='management-correction')
        self.assertEqual(book.management_cost_history_cutoff(accepted, business_date=DAY), DAY)
        with patch.object(economics, 'recalculate_yesterday_envelope', side_effect=AssertionError('frozen economics invoked')):
            save(self.runtime, make_plan())
        current = self.runtime.load_sheet_vitrina_ready_snapshot(OUTER)
        def dated(plan, day):
            sheet = next(s for s in plan.sheets if s.sheet_name == 'DATA_VITRINA')
            return {r[1]: r[sheet.header.index(day)] for r in sheet.rows}
        prior_values = dated(previous, OUTER)
        self.assertEqual({k: dated(current, OUTER)[k] for k in prior_values}, prior_values)
        self.assertTrue(all(value == '' for key, value in dated(current, OUTER).items() if key not in prior_values))
        prior_cells = previous.metadata.get('server_cell_presentation', {})
        current_cells = current.metadata['server_cell_presentation']
        self.assertEqual({k: v[OUTER] for k, v in current_cells.items() if OUTER in v},
                         {k: v[OUTER] for k, v in prior_cells.items() if OUTER in v})
        self.assertEqual(current.metadata['fbs_accounting_bindings'][OUTER], previous.metadata['fbs_accounting_bindings'][OUTER])
        cell = current_cells['SKU:1|own_capital_FF_capital_rub'][DAY]
        self.assertFalse(cell['candidate_only'])
        self.assertEqual(cell['quality_label'], 'Стоимость принята для управленческого учёта с ' + DAY)
        self.assertEqual(cell['quality_state'], 'preliminary')
        active = book.load_inventory(self.root, now=NOW)
        active_row = replace(contract_row('own_capital_FF_capital_rub'), values_by_date={DAY: 999})
        self.assertEqual(active.apply_rows([active_row], business_date=DAY)[0].presentation_by_date[DAY]['quality_label'], cell['quality_label'])
        stale = book.load_inventory(self.root, now=NOW.replace(hour=20))
        self.assertEqual(stale.payload()['quality'], 'unavailable')
        self.assertNotIn('management_cost_acceptance', stale.warehouse_detail()['balances'][0])

        tomorrow = datetime(2026, 9, 9, 14, tzinfo=timezone.utc)
        following, expected = make_management_book(self.root, now=tomorrow)
        book.save(self.root, following, expected=expected, operation_id='management-next-day')
        # New target has no Ready row: the donor is pinned from the same bundle.
        next_plan = make_plan(DAY, '2026-09-09')
        next_plan = replace(next_plan, date_columns=[OUTER, DAY, '2026-09-09'], metadata=deepcopy(current.metadata),
            temporal_slots=[SheetVitrinaV1TemporalSlot('frozen', 'frozen', OUTER), *next_plan.temporal_slots], sheets=[
            replace(s, header=[*s.header[:2], OUTER, *s.header[2:]], column_count=5, write_rect='A1:E5', clear_range='A:E',
                rows=[[*r[:2], 999, *r[2:]] for r in s.rows]) if s.sheet_name == 'DATA_VITRINA' else s for s in next_plan.sheets])
        with patch.object(economics, 'recalculate_yesterday_envelope', wraps=economics.recalculate_yesterday_envelope) as recalc:
            save(self.runtime, next_plan, now=tomorrow)
        self.assertEqual(recalc.call_count, 1)  # The accepted day itself remains ordinary economics.
        saved = self.runtime.load_sheet_vitrina_ready_snapshot(DAY)
        self.assertEqual({k: dated(saved, OUTER)[k] for k in prior_values}, prior_values)
        self.assertEqual(saved.metadata['fbs_accounting_bindings'][OUTER], previous.metadata['fbs_accounting_bindings'][OUTER])
        self.assertIn('management_cost_acceptance', saved.metadata['server_cell_presentation']['SKU:1|own_capital_FF_capital_rub']['2026-09-09'])
        self.assertEqual(self.runtime.load_sheet_vitrina_ready_snapshot(OUTER), current)

    def test_historical_touch_keeps_latest_date_and_current_book_publication(self):
        self._check_historical_touch(datetime(2026, 9, 12, 14, tzinfo=timezone.utc))

    def test_historical_touch_at_utc_previous_day_keeps_current_business_day(self):
        self._check_historical_touch(datetime(2026, 9, 11, 23, 37, tzinfo=timezone.utc))

    def _check_historical_touch(self, now):
        earlier = now.replace(hour=now.hour - 1)
        save(self.runtime, make_plan("2026-09-11", "2026-09-12"), now=earlier)
        for day in ("2026-09-08", "2026-09-09"):
            next_day = "2026-09-09" if day.endswith("08") else "2026-09-10"
            save(self.runtime, make_plan(day, next_day), now=now)
        historical = {day: self.runtime.load_sheet_vitrina_ready_snapshot(day)
                      for day in ("2026-09-08", "2026-09-09")}
        self.assertEqual(self.runtime.load_sheet_vitrina_ready_snapshot().as_of_date, "2026-09-11")
        status = self.runtime.load_sheet_vitrina_refresh_status()
        self.assertEqual((status.as_of_date, status.refreshed_at),
                         ("2026-09-11", earlier.isoformat().replace("+00:00", "Z")))
        for day, plan in historical.items():
            self.assertEqual(plan.as_of_date, day)
            self.assertEqual(self.runtime.load_sheet_vitrina_refresh_status(day).as_of_date, day)

        initial, expected = make_book(self.root, opening=True, now=now)
        book.save(self.root, initial, expected=expected, operation_id="opening")
        prepared = make_book(self.root, quantity="1900", now=now)
        with clock(now), patch.object(book, "prepare", return_value=prepared):
            result = book.refresh(self.root, ready_runtime=self.runtime)
        receipt = book.current_publication_receipt(self.runtime, now=now)
        self.assertEqual(receipt["operation_id"], result["operation_id"])
        self.assertEqual(receipt["business_date"], "2026-09-12")
        self.assertGreater(receipt["checked_cell_count"], 0)
        current = self.runtime.load_sheet_vitrina_ready_snapshot()
        binding = current.metadata["fbs_accounting_bindings"]["2026-09-12"]
        self.assertEqual(binding["book_version"], book.load(self.root)[1])
        self.assertEqual(binding["ready_target"]["as_of_date"], "2026-09-11")
        for day, plan in historical.items():
            self.assertEqual(self.runtime.load_sheet_vitrina_ready_snapshot(day), plan)

    def test_refresh_does_not_reuse_plan_time_for_source_capture(self):
        save(self.runtime, make_plan(), now=NOW)
        initial, expected = make_book(self.root, opening=True, now=NOW)
        book.save(self.root, initial, expected=expected, operation_id="opening")
        prepared = make_book(self.root, quantity="1900", now=NOW)
        captured = {}

        def prepare(*args, **kwargs):
            captured.update(kwargs)
            return prepared

        with clock(NOW), patch.object(book, "prepare", side_effect=prepare):
            result = book.refresh(self.root, ready_runtime=self.runtime)

        self.assertEqual(result["status"], "published")
        self.assertNotIn("now", captured)

    def test_long_ready_build_uses_fresh_source_capture_time(self):
        from packages.application.sheet_vitrina_v1_live_plan import (
            SheetVitrinaV1LivePlanBlock, _registry_state_fingerprint,
        )
        plan_time = datetime(2026, 9, 8, 14, tzinfo=timezone.utc)
        source_time = datetime(2026, 9, 8, 14, 10, tzinfo=timezone.utc)
        stock_time = "2026-09-08T14:05:00Z"
        save(self.runtime, make_plan("2026-09-06", "2026-09-07"), now=plan_time)
        initial, expected = make_book(self.root, opening=True, now=plan_time)
        book.save(self.root, initial, expected=expected, operation_id="opening")
        phase = {"built": False}

        class RefreshClock(datetime):
            @classmethod
            def now(cls, tz=None):
                value = source_time if phase["built"] else plan_time
                return value if tz else value.replace(tzinfo=None)

        class CommitClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return source_time if tz else source_time.replace(tzinfo=None)

        def build_plan(*args, **kwargs):
            current = self.runtime.load_current_state()
            kwargs["_collection"].scope = (current.bundle_version, kwargs["as_of_date"])
            phase["built"] = True
            return replace(make_plan(), metadata={
                "local_derive_registry_fingerprint": _registry_state_fingerprint(current),
            })

        def source_capture(*args, now, **kwargs):
            image = capture(DAY, quantity="1900", docs=[document(day=DAY)], timestamp=stock_time)
            image["captured_at"] = now.isoformat().replace("+00:00", "Z")
            image["source_digest"] = fingerprint({key: value for key, value in image.items() if key != "source_digest"})
            return image

        def business_date(now=None):
            return current_business_date_iso(source_time if now is None else now)

        with patch.object(book, "datetime", RefreshClock), patch.object(dbmod, "datetime", CommitClock), \
             patch("packages.business_time.current_business_date_iso", side_effect=business_date), \
             patch.object(SheetVitrinaV1LivePlanBlock, "_build_plan", side_effect=build_plan), \
             patch.object(book, "capture_current", side_effect=source_capture), \
             patch.object(book, "capture_wb_component", return_value=wb(DAY)), \
             patch.object(book, "capture_retained_stages", return_value=retained(wb(DAY))):
            result = book.refresh(self.root, ready_runtime=self.runtime)

        self.assertTrue(phase["built"])
        self.assertEqual(result["status"], "published")
        current = self.runtime.load_sheet_vitrina_ready_snapshot()
        self.assertEqual(current.metadata["fbs_accounting_bindings"][DAY]["ready_target"]["as_of_date"], OUTER)

    def test_rollover_after_plan_build_leaves_book_and_ready_unchanged(self):
        plan_time = datetime(2026, 9, 8, 18, 59, tzinfo=timezone.utc)
        capture_time = datetime(2026, 9, 8, 19, tzinfo=timezone.utc)
        save(self.runtime, make_plan(), now=plan_time)
        initial, expected = make_book(self.root, opening=True, now=plan_time)
        book.save(self.root, initial, expected=expected, operation_id="opening")
        prepared = make_book(self.root, quantity="1900", now=capture_time)

        def state():
            with publication.readonly(self.runtime.db_path) as conn, publication.readonly(book.path(self.root)) as books:
                return list(conn.iterdump()), list(books.iterdump())

        before = state()
        class PlanClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return plan_time if tz else plan_time.replace(tzinfo=None)

        class CommitClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return capture_time if tz else capture_time.replace(tzinfo=None)

        with patch.object(book, "datetime", PlanClock), patch.object(dbmod, "datetime", CommitClock), \
             patch.object(book, "prepare", return_value=prepared):
            with self.assertRaisesRegex(publication.ReadyPublicationConflict, "current_book_target_missing_date"):
                book.refresh(self.root, ready_runtime=self.runtime)
        self.assertEqual(state(), before)

    def test_current_book_rejects_incompatible_target_before_any_write(self):
        self._check_incompatible_target(datetime(2026, 9, 12, 14, tzinfo=timezone.utc))

    def test_current_book_rejects_incompatible_target_at_utc_previous_day(self):
        self._check_incompatible_target(datetime(2026, 9, 11, 23, 37, tzinfo=timezone.utc))

    def _check_incompatible_target(self, now):
        historical = make_plan("2026-09-09", "2026-09-10")
        save(self.runtime, historical, now=now)
        initial, expected = make_book(self.root, opening=True, now=now)
        book.save(self.root, initial, expected=expected, operation_id="opening")
        prepared = make_book(self.root, quantity="1900", now=now)

        def state():
            with publication.readonly(self.runtime.db_path) as conn, publication.readonly(book.path(self.root)) as books:
                return list(conn.iterdump()), list(books.iterdump())

        before = state()
        with self.assertRaisesRegex(publication.ReadyPublicationConflict, "current_book_target_missing_date"):
            save(self.runtime, historical, prepared=prepared, now=now)
        self.assertEqual(state(), before)

    def _seed_rollover(self):
        from packages.application.sheet_vitrina_v1_live_plan import SheetVitrinaV1LivePlanBlock
        SheetVitrinaV1LivePlanBlock(self.runtime)  # Seed ordinary parameter defaults.
        initial_now = datetime(2026, 9, 12, 14, tzinfo=timezone.utc)
        with sqlite3.connect(self.runtime.db_path) as conn:
            conn.execute("""INSERT INTO sheet_vitrina_v1_nomenclature_items(
                item_id,nm_id,nomenclature_name,product_type,match_key,aliases_json,is_active,is_hidden,created_at,updated_at)
                VALUES('item-1',1,'Fixture','Fixture','fixture','[]',1,0,?,?)""", (STAMP, STAMP))
        prior = make_plan("2026-09-11", "2026-09-12")
        prior = replace(prior, metadata={"server_cell_presentation": {
            "SKU:1|foreign_metric": {"2026-09-12": {
                "source": "accepted_fixture", "source_as_of_date": "2026-09-12", "value": 159}}}})
        save(self.runtime, prior, now=initial_now)
        initial, expected = make_book(self.root, opening=True, now=initial_now, typed=True)
        book.save(self.root, initial, expected=expected, operation_id="opening")
        return prior

    def test_warehouse_rollover_builds_current_target_without_external_sources(self):
        from packages.application.sheet_vitrina_v1_live_plan import SheetVitrinaV1LivePlanBlock
        from packages.application.calculation_parameters_v4 import ProxyV4ParametersBlock
        prior = self._seed_rollover()
        protected = self.runtime.load_sheet_vitrina_ready_snapshot("2026-09-11")
        for current_day, previous_day in ((13, 12), (14, 13)):
            # UTC is still the previous date: the target follows business time.
            now = datetime(2026, 9, current_day - 1, 23, 37, tzinfo=timezone.utc)
            prepared = make_book(self.root, quantity="900", now=now, typed=True)
            with clock(now), patch.object(book, "prepare", return_value=prepared), \
                 patch.object(SheetVitrinaV1LivePlanBlock, "_capture_slot_source", side_effect=AssertionError("external source")), \
                 patch.object(SheetVitrinaV1LivePlanBlock, "_sync_current_web_source_snapshot", side_effect=AssertionError("web sync")), \
                 patch.object(ProxyV4ParametersBlock, "materialize_latest_confirmed_window", side_effect=AssertionError("rollover")):
                result = book.refresh(self.root, ready_runtime=self.runtime)
            day, outer = f"2026-09-{current_day}", f"2026-09-{previous_day}"
            plan = self.runtime.load_sheet_vitrina_ready_snapshot(outer)
            self.assertEqual(plan.date_columns, [outer, day])
            receipt = book.current_publication_receipt(self.runtime, now=now)
            self.assertEqual((receipt["operation_id"], receipt["business_date"]), (result["operation_id"], day))
            self.assertEqual(plan.metadata["fbs_accounting_bindings"][day]["book_version"], book.load(self.root)[1])
            self.assertEqual(plan.metadata["fbs_accounting_bindings"][day]["ready_target"]["as_of_date"], outer)
            row = next(r for s in plan.sheets if s.sheet_name == "DATA_VITRINA" for r in s.rows if r[1] == "SKU:1|foreign_metric")
            self.assertEqual(row[-1], "")  # No yesterday-to-today copy.
            if current_day == 13:
                self.assertEqual(row[-2], 159)
                self.assertEqual(plan.metadata["server_cell_presentation"][row[1]][outer], prior.metadata["server_cell_presentation"][row[1]][outer])
            self.assertEqual(self.runtime.load_sheet_vitrina_ready_snapshot("2026-09-11"), protected)

    def test_current_target_with_wrong_columns_still_fails_before_book_commit(self):
        self._seed_rollover()
        now = datetime(2026, 9, 13, 1, tzinfo=timezone.utc)
        malformed = replace(make_plan("2026-09-11", "2026-09-12"), as_of_date="2026-09-12")
        with sqlite3.connect(self.runtime.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            publication.replace_ready(conn, expected=publication.ExpectedReady(self.current.bundle_version, "2026-09-12", None),
                plan_json=dbmod._serialize_sheet_vitrina_plan(malformed), activated_at=STAMP,
                snapshot_id=malformed.snapshot_id, plan_version=malformed.plan_version, refreshed_at=STAMP)
        prepared = make_book(self.root, quantity="900", now=now)
        before = book.load(self.root)[1]
        with clock(now), patch.object(book, "prepare", return_value=prepared):
            with self.assertRaisesRegex(publication.ReadyPublicationConflict, "current_book_target_missing_date"):
                book.refresh(self.root, ready_runtime=self.runtime)
        self.assertEqual(book.load(self.root)[1], before)

    def test_rollover_rejects_changed_predecessor_and_new_target(self):
        for changed_target in (False, True):
            with self.subTest(changed_target=changed_target), TemporaryDirectory() as temporary:
                original_root, original_runtime, original_current = self.root, self.runtime, self.current
                self.root = Path(temporary); self.runtime = seed(self.root); self.current = self.runtime.load_current_state()
                try:
                    self._seed_rollover()
                    now = datetime(2026, 9, 13, 1, tzinfo=timezone.utc)
                    prepared = make_book(self.root, quantity="900", now=now)
                    before = book.load(self.root)[1]
                    def changed(*args, **kwargs):
                        target = "2026-09-12" if changed_target else "2026-09-11"
                        expected = self.runtime.prepare_sheet_vitrina_ready_publication(bundle_version=self.current.bundle_version, as_of_date=target)
                        with sqlite3.connect(self.runtime.db_path) as conn:
                            conn.execute("BEGIN IMMEDIATE")
                            publication.replace_ready(conn, expected=expected,
                                plan_json=dbmod._serialize_sheet_vitrina_plan(make_plan(target, "2026-09-13")),
                                activated_at=STAMP, snapshot_id="changed", plan_version="changed", refreshed_at=STAMP)
                        return prepared
                    with clock(now), patch.object(book, "prepare", side_effect=changed):
                        with self.assertRaisesRegex(publication.ReadyPublicationConflict, "ready_(target_changed|history_changed_during_build)"):
                            book.refresh(self.root, ready_runtime=self.runtime)
                    self.assertEqual(book.load(self.root)[1], before)
                finally:
                    self.root, self.runtime, self.current = original_root, original_runtime, original_current

    def test_exact_raw_cas_and_first_insert_real_processes(self):
        for first in (True, False):
            if not first:
                save(self.runtime, make_plan())
            expected = self.expected()
            with fixture_process(cas_child, str(self.runtime.db_path), expected) as child:
                child.wait("prepared")
                save(self.runtime, replace(make_plan(), metadata={"winner": str(first)}), expected=expected)
                winner = self.expected()
                child.release("prepared")
                child.wait("conflict")
                child.release("conflict")
                child.finish()
            self.assertEqual(self.expected(), winner)

    def test_finalize_updates_only_original_receipt(self):
        first = save(self.runtime, make_plan())
        save(self.runtime, replace(make_plan(), metadata={"later": True}))
        before = self.expected()
        self.runtime.finalize_sheet_vitrina_publication(operation_id=first.publication_operation_id,
            attempt_id=first.publication_attempt_id, diagnostics={"done": True})
        self.assertEqual(before, self.expected())

    def test_source_pins_distinguish_own_acceptance_consumed_drift_and_unrelated_commit(self):
        db = self.runtime.db_path
        def write(value):
            self.runtime.save_temporal_source_slot_snapshot(source_key="spp", snapshot_date=DAY,
                snapshot_role="accepted_current_snapshot", captured_at=STAMP, payload={"kind": "success", "value": value})
        with publication.capture_build_inputs(db) as inputs:
            write(1)
            publication.consume_source(source_key="spp", snapshot_date=DAY)
            with publication.readonly(db) as conn:
                publication.check_build_inputs(conn, inputs)
            write(2)
            with publication.readonly(db) as conn:
                with self.assertRaisesRegex(publication.ReadyPublicationConflict, "during_build"):
                    publication.check_build_inputs(conn, inputs)
        with publication.readonly(db) as conn:
            material = publication.capture_material(conn)
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE unrelated_job_log(message TEXT)")
            conn.execute("INSERT INTO unrelated_job_log VALUES('done')")
        with publication.readonly(db) as conn:
            publication.check_material(conn, material)

    def test_lazy_parameter_source_installs_revision_before_first_write(self):
        from packages.application.calculation_parameters_v4 import ensure_proxy_v4_schema
        db = self.root / "lazy.sqlite3"
        with sqlite3.connect(db) as conn:
            publication.ensure_publication_schema(conn)
        with publication.readonly(db) as conn:
            before = publication.capture_material(conn)
        with sqlite3.connect(db) as conn:
            ensure_proxy_v4_schema(conn)
        with publication.readonly(db) as conn:
            with self.assertRaisesRegex(publication.ReadyPublicationConflict, "parameter_versions"):
                publication.check_material(conn, before)
            publication.capture_material(conn)

    def test_actual_nested_prices_sku_events_and_cross_bundle_donor_drift(self):
        from packages.application.promo_campaign_archive import _load_daily_price_truth
        with publication.capture_build_inputs(self.runtime.db_path) as inputs:
            # Even absence is an operand: no exact price produces a missing cell.
            _load_daily_price_truth(runtime_dir=self.root, snapshot_date=DAY, requested_nm_ids=[1])
        self.assertTrue(inputs["consumed"])
        self.runtime.save_temporal_source_slot_snapshot(source_key="prices_snapshot", snapshot_date=DAY,
            snapshot_role="accepted_current_snapshot", captured_at=STAMP, payload={"items": []})
        with publication.readonly(self.runtime.db_path) as conn:
            with self.assertRaisesRegex(publication.ReadyPublicationConflict, "ready_source_changed"):
                publication.check_build_inputs(conn, inputs)
        with publication.capture_build_inputs(self.runtime.db_path) as inputs:
            self.runtime.load_sku_action_daily_metric_lookup(as_of_date=DAY)
        with sqlite3.connect(self.runtime.db_path) as conn:
            conn.execute("INSERT INTO sheet_vitrina_v1_sku_action_events(event_id,nm_id,parameter,requested_at,confirmed_at,commit_status,readback_status) VALUES('confirmed',1,'price',?,?, 'confirmed','matched')", (STAMP, STAMP))
        with publication.readonly(self.runtime.db_path) as conn:
            with self.assertRaisesRegex(publication.ReadyPublicationConflict, "sku_action_events"):
                publication.check_build_inputs(conn, inputs)
        save(self.runtime, make_plan())
        with sqlite3.connect(self.runtime.db_path) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("UPDATE sheet_vitrina_v1_ready_snapshots SET bundle_version='donor'")
        absent = self.expected()
        self.assertFalse(absent.exists)
        with publication.capture_build_inputs(self.runtime.db_path) as inputs:
            self.runtime.load_sheet_vitrina_ready_snapshot_any_bundle(as_of_date=OUTER)
        with sqlite3.connect(self.runtime.db_path) as conn:
            conn.execute("UPDATE sheet_vitrina_v1_ready_snapshots SET plan_json=json_set(plan_json,'$.donor_changed',1)")
        with publication.readonly(self.runtime.db_path) as conn:
            publication.check_expected(conn, absent)
            with self.assertRaisesRegex(publication.ReadyPublicationConflict, "ready_history"):
                publication.check_build_inputs(conn, inputs)

    def test_prepared_reconciliation_outside_writer_matches_committed_candidate(self):
        from packages.application import warehouse_business_projection as projection
        from packages.application import sheet_vitrina_v1_inventory_history as history
        original, original_history = projection.reconcile_warehouse_business_projection, history.prepare_inventory_history_from_ready_plan
        observed = []
        def prepare(conn, **kwargs):
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
            value = original(conn, **kwargs)
            observed.append(value)
            return value
        def inventory(conn, **kwargs):
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
            return original_history(conn, **kwargs)
        with patch.object(projection, "reconcile_warehouse_business_projection", side_effect=prepare), \
             patch.object(history, "prepare_inventory_history_from_ready_plan", side_effect=inventory):
            save(self.runtime, make_plan())
        self.assertEqual(len(observed), 1)
        with publication.readonly(self.runtime.db_path) as conn:
            self.assertEqual(original(conn), observed[0])

    def test_crash_after_ready_commit_reads_same_exact_complete_receipt(self):
        initial, expected = make_book(self.root, opening=True)
        book.save(self.root, initial, expected=expected, operation_id="opening")
        with fixture_process(committed_child, str(self.root)) as child:
            child.wait("ready_committed_before_ack")
            accepted = self.expected()
            child.crash()
        with publication.readonly(self.runtime.db_path) as conn:
            operation = conn.execute("SELECT operation_id FROM sheet_vitrina_v1_ready_publications WHERE kind='book_ready'").fetchone()[0]
        status = book.publication_status(self.root, operation_id=operation)
        self.assertEqual(status["state"], "complete")
        self.assertEqual(status["after_digest"], publication.digest(accepted.plan_json))
        self.assertEqual(book.publication_status(self.root, operation_id=operation), status)
        self.assertEqual(self.expected(), accepted)

    def test_book_ahead_crash_and_restart_keep_accepted_pair_and_strict_consumer(self):
        initial, expected = make_book(self.root, opening=True)
        first_version = book.save(self.root, initial, expected=expected, operation_id="opening")
        save(self.runtime, make_plan())
        first_ready = self.expected()
        original = self.runtime.load_sheet_vitrina_ready_snapshot()
        first_cost = book.load_management_inventory(self.root, original, now=NOW).metrics(1)["our_wb_unit_cost_rub"]
        with fixture_process(book_ready_child, str(self.root)) as child:
            child.wait("book_committed")
            # Reader does not wait for the operational writer; book B2 is
            # independently accepted but must not become R1's inventory.
            self.assertEqual(self.expected(), first_ready)
            self.assertNotEqual(book.load(self.root)[1], first_version)
            self.assertEqual(book.load_management_inventory(self.root, original, now=NOW).metrics(1)["our_wb_unit_cost_rub"], first_cost)
            self.assertNotEqual(book.load_inventory(self.root, now=NOW).metrics(1)["our_wb_unit_cost_rub"], first_cost)
            child.crash()
        restarted = RegistryUploadDbBackedRuntime(runtime_dir=self.root)
        self.assertEqual(self.expected(), first_ready)
        with publication.readonly(self.runtime.db_path) as conn:
            intent = conn.execute("SELECT operation_id FROM sheet_vitrina_v1_ready_publications WHERE kind='book_ready'").fetchone()[0]
        status = book.publication_status(self.root, operation_id=intent)
        self.assertEqual(status["state"], "book_committed_ready_pending")
        self.assertEqual(book.load_management_inventory(self.root, restarted.load_sheet_vitrina_ready_snapshot(), now=NOW).metrics(1)["our_wb_unit_cost_rub"], first_cost)
        self.assertEqual(book.publication_status(self.root, operation_id=intent), status)

    def test_bound_period_and_legacy_never_guess_latest(self):
        initial, expected = make_book(self.root, opening=True)
        book.save(self.root, initial, expected=expected, operation_id="opening")
        save(self.runtime, make_plan())
        plan = self.runtime.load_sheet_vitrina_ready_snapshot()
        from packages.application.sheet_vitrina_v1_web_vitrina import _build_period_snapshot
        period, _ = _build_period_snapshot(runtime=self.runtime, date_from=OUTER, date_to=DAY, default_visible_snapshot=plan)
        self.assertEqual(book.load_management_inventory(self.root, period, now=NOW).payload(),
                         book.load_management_inventory(self.root, plan, now=NOW).payload())
        legacy = replace(plan, metadata={})
        self.assertIsNone(book.load_management_inventory(self.root, legacy, now=NOW))
        invalid = deepcopy(plan.metadata)
        invalid["fbs_accounting_bindings"][DAY]["ready_target"]["bundle_version"] = "other"
        with self.assertRaisesRegex(ValueError, "binding_target"):
            book.load_management_inventory(self.root, replace(plan, metadata=invalid), now=NOW)
        paused = {**initial, "active": False}
        book.save(self.root, paused, expected=book.load(self.root)[1], operation_id="pause")
        self.assertIsNone(book.load_management_inventory(self.root, plan, now=NOW))

    def test_prepare_failure_preserves_display_but_rejects_open_operands(self):
        initial, expected = make_book(self.root, opening=True)
        book.save(self.root, initial, expected=expected, operation_id="opening")
        save(self.runtime, make_plan())
        before = self.expected()
        with patch.object(book, "prepare", side_effect=ValueError("source_corrupt")):
            with self.assertRaisesRegex(ValueError, "source_corrupt"):
                book.refresh(self.root)
        self.assertEqual(before, self.expected())
        self.assertIsNone(book.load_management_inventory(self.root, self.runtime.load_sheet_vitrina_ready_snapshot(), now=NOW))
        self.assertEqual(book.load_inventory(self.root, now=NOW).payload()["quality"], "unavailable")
        self.assertIsNone(book.load_shared(self.root).resolve(nm_id="1", operation_date=NOW.date()).get("unit_cost_rub"))
        with self.assertRaisesRegex(publication.ReadyPublicationConflict, "book_operand_unavailable"):
            save(self.runtime, make_plan())
        self.assertEqual(before, self.expected())

    def test_old_failed_prepare_does_not_mark_newer_book_or_paused_book(self):
        initial, expected = make_book(self.root, opening=True)
        old = book.save(self.root, initial, expected=expected, operation_id="opening")
        newer, expected = make_book(self.root, quantity="1900")
        version = book.save(self.root, newer, expected=expected, operation_id="newer")
        book._record_prepare_failure(self.root, expected=old, error="old_failure")
        self.assertEqual(book.load(self.root)[1], version)
        self.assertFalse(book.load(self.root)[0].get("publication_error"))
        paused = book.save(self.root, {**newer, "active": False}, expected=version, operation_id="pause")
        book._record_prepare_failure(self.root, expected=paused, error="paused_failure")
        self.assertEqual(book.load(self.root)[1], paused)

    def test_generation_switch_with_equal_counters_rejects_prepared_ready_and_book(self):
        from packages.application.storage_registry import StoreRegistry, atomic_write_manifest, manifest_payload, _sha256, MANIFEST_FILENAME
        initial, book_expected = make_book(self.root, opening=True)
        book_version = book.save(self.root, initial, expected=book_expected, operation_id="opening")
        ready_expected = self.expected()
        prepared = make_book(self.root, quantity="1900")
        destination = self.root / "generation-b.sqlite3"
        with sqlite3.connect(self.runtime.db_path) as source, sqlite3.connect(destination) as target:
            source.backup(target)
        old = StoreRegistry(self.root).load()
        other = replace(old, implicit=False,
            raw=replace(old.raw, generation_id="B", relative_path=destination.name),
            operational=replace(old.operational, generation_id="B", relative_path=destination.name),
            manifest_sha256="")
        other = replace(other, manifest_sha256=_sha256(manifest_payload(other, include_digest=False)))
        atomic_write_manifest(self.root / MANIFEST_FILENAME, other)
        with self.assertRaisesRegex(publication.ReadyPublicationConflict, "authority_changed"):
            save(self.runtime, make_plan(), expected=ready_expected)
        with self.assertRaisesRegex(publication.ReadyPublicationConflict, "authority_changed"):
            book.save(self.root, prepared[0], expected=prepared[1], operation_id="stale-generation")
        self.assertEqual(book.load(self.root)[1], book_version)
        for path in (self.runtime.db_path, destination):
            with publication.readonly(path) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sheet_vitrina_v1_ready_snapshots").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
