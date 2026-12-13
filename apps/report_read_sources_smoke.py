#!/usr/bin/env python3
"""Report figures, commit freshness and avoided expensive reads on real books."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.partner_report_smoke import (
    FOUR_WEEKS, TARGET_NM, _seed_active_shared_book, _seed_sources,
    _seed_finance, _seed_ads, _settings,
)
from apps.wb_finance_daily_smoke import NOW, _Client, _rows
from apps.wb_finance_weekly_smoke import _seed_canonical_cost
from packages.application import fbs_accounting_runtime as accounting
from packages.application import report_read_sources as reads
from packages.application.partner_report import PartnerReportBlock
from packages.application.wb_finance_daily import WbFinanceDailyBlock
from packages.application.wb_finance_weekly import WbFinanceWeeklyBlock


def _equal_cost(left, right):
    assert left.metadata() == right.metadata()
    assert left.invalid_from_date == right.invalid_from_date
    for week in FOUR_WEEKS:
        assert left.resolve(nm_id=str(TARGET_NM), operation_date=week) == right.resolve(
            nm_id=str(TARGET_NM), operation_date=week)


def _stable_weekly(payload):
    from copy import deepcopy
    payload = deepcopy(payload)
    health = payload["storage_health"]
    health.pop("open_observations", None)
    health.pop("open_observation_count", None)
    health.get("filesystem", {}).pop("free_bytes", None)
    return payload


def _cache_contract(runtime):
    path = accounting.path(runtime)
    baseline = accounting.load_shared(runtime)
    cache = reads.ReportCostBookCache(max_books=2)
    original = accounting.load_shared
    try:
        with patch.object(accounting, "load_shared", wraps=original) as loader:
            cold_started = time.perf_counter()
            _equal_cost(baseline, cache.load(runtime))
            cold = time.perf_counter() - cold_started
            hot_started = time.perf_counter()
            for _ in range(8):
                _equal_cost(baseline, cache.load(runtime))
            hot = (time.perf_counter() - hot_started) / 8
            assert loader.call_count == 1, loader.call_count
            # WAL-only commits must invalidate even if main DB stat is unchanged.
            with sqlite3.connect(path) as writer:
                writer.execute("PRAGMA journal_mode=WAL")
                cache.load(runtime)
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("INSERT INTO accounting_blobs VALUES(?,?)", ("unused-fixture-blob", b"unused"))
                writer.commit()
                before = loader.call_count
                _equal_cost(baseline, cache.load(runtime))
                assert loader.call_count == before + 1
                # Corruption of an immutable blob must fail verification, rather
                # than returning the previously verified object for its version.
                writer.execute("UPDATE accounting_blobs SET payload=? WHERE digest=(SELECT digest FROM accounting_blobs WHERE digest<>'unused-fixture-blob' LIMIT 1)", (b"corrupt",))
                writer.commit()
                try:
                    cache.load(runtime)
                except Exception:
                    pass
                else:
                    raise AssertionError("a committed corrupt book reused cached figures")
    finally:
        cache.close()
    print(f"report-cost-cache cold={cold:.6f}s hot={hot:.6f}s loads=1/9; WAL and corruption invalidation passed")


def _replacement_and_absence(runtime):
    # Independent valid publication for replacement/absence/account isolation.
    runtime.mkdir(parents=True)
    _seed_active_shared_book(runtime)
    cache = reads.ReportCostBookCache(max_books=1)
    original = accounting.load_shared
    try:
        with patch.object(accounting, "load_shared", wraps=original) as loader:
            first = cache.load(runtime)
            path = accounting.path(runtime)
            replacement = path.with_suffix(".replacement")
            with sqlite3.connect(path) as source, sqlite3.connect(replacement) as destination:
                source.backup(destination)
            replacement.replace(path)
            _equal_cost(first, cache.load(runtime))
            assert loader.call_count == 2
            path.unlink()
            assert cache.load(runtime) is None
            assert loader.call_count == 3
            _seed_active_shared_book(runtime)
            _equal_cost(first, cache.load(runtime))
            assert loader.call_count == 4
            other = runtime / "another-account"
            other.mkdir()
            assert cache.load(other) is None
            assert loader.call_count == 5
            book, version = accounting.load(runtime)
            book["active"] = False
            version = accounting._save_book(runtime, book, expected=version,
                                            operation_id="test-report-deactivate")
            assert cache.load(runtime) is None
            book["active"] = True
            book["test_reactivation_revision"] = 2
            accounting._save_book(runtime, book, expected=version,
                                  operation_id="test-report-reactivate")
            _equal_cost(first, cache.load(runtime))
            assert loader.call_count == 7
    finally:
        cache.close()


def _reports_contract(runtime):
    now = lambda: datetime(2026, 8, 20, tzinfo=timezone.utc)
    block = PartnerReportBlock(runtime, seller_id="seller-1", now_factory=now)
    block.ensure_schema()
    _seed_sources(block.db_path)
    _seed_active_shared_book(runtime)
    _seed_finance(block, weeks=FOUR_WEEKS)
    _seed_ads(block.db_path, weeks=FOUR_WEEKS)
    block.save_settings(_settings(), actor="test")
    # Reproduce the previous options/weekly open sequence, retaining exactly the
    # same serializer and calculation. Only connection strategy is substituted.
    @contextmanager
    def old_options_connection(*args, **kwargs):
        block.ensure_schema()
        with block._connect() as conn:
            yield conn
    with patch.object(reads, "report_connection", old_options_connection):
        old_options = block.options()
    original = accounting.load_shared
    traces = []
    original_connect = block.store_registry.connect
    def tracked_connect(store, **kwargs):
        assert store == "operational" and kwargs["mode"] == "ro", kwargs
        conn = original_connect(store, **kwargs)
        conn.set_trace_callback(traces.append)
        return conn
    before = hashlib.sha256(block.db_path.read_bytes()).hexdigest()
    with patch.object(accounting, "load_shared", wraps=original) as loader, patch.object(
            block.store_registry, "connect", side_effect=tracked_connect):
        assert block.options() == old_options
        assert loader.call_count == 0, loader.call_count
    assert not any(sql.lstrip().upper().startswith(("CREATE", "INSERT", "UPDATE", "DELETE", "ATTACH")) for sql in traces)
    assert hashlib.sha256(block.db_path.read_bytes()).hexdigest() == before
    finance = block.finance
    @contextmanager
    def old_weekly_connection(*args, **kwargs):
        finance.ensure_schema()
        with finance._connect() as conn:
            yield conn
    with patch.object(reads, "report_connection", old_weekly_connection), patch.object(
            reads, "load_report_cost_book", side_effect=original):
        baseline = finance.build_payload()
    reads._cost_books.close()
    with patch.object(accounting, "load_shared", wraps=original) as loader:
        first_weekly = finance.build_payload()
        assert _stable_weekly(first_weekly) == _stable_weekly(baseline)
        assert _stable_weekly(finance.build_payload()) == _stable_weekly(baseline)
        assert loader.call_count == 1, loader.call_count
        payload = {"nm_id": str(TARGET_NM), "selected_weeks": [week.isoformat() for week in FOUR_WEEKS]}
        first = block.preview(payload)
        second = block.preview(payload)
        assert first["status"] == "ready"
        assert {k:v for k,v in first.items() if k != "performance"} == {k:v for k,v in second.items() if k != "performance"}
        assert loader.call_count == 1, loader.call_count
    # A newly committed book must be visible to the very next request.
    book, version = accounting.load(runtime)
    book["publication_error"] = {"invalid_from_date": FOUR_WEEKS[0].isoformat()}
    accounting._save_book(runtime, book, expected=version, operation_id="test-report-fresh-book")
    current = block.preview(payload)
    assert current["source_digest"] != first["source_digest"]
    assert reads.load_report_cost_book(runtime).invalid_from_date == FOUR_WEEKS[0].isoformat()
    # No default daily/cycle path is opted into the report cache.
    daily = WbFinanceDailyBlock(runtime, seller_id="seller-1", now_factory=now)
    with patch.object(reads, "load_report_cost_book", side_effect=AssertionError("cycle used report cache")):
        with daily._connect_daily_read() as conn:
            assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
    reads._cost_books.close()


def _daily_contract(runtime):
    from datetime import date
    daily = WbFinanceDailyBlock(runtime, seller_id="seller-1", now_factory=lambda: NOW)
    daily.ensure_schema()
    _seed_canonical_cost(daily.db_path)
    _seed_active_shared_book(runtime)
    day = date(2026, 9, 28)
    daily.sync_day(day, _Client(_rows(day)))
    baseline = daily.build_daily_payload()
    assert baseline["days"], baseline
    reads._cost_books.close()
    with patch.object(accounting, "load_shared", wraps=accounting.load_shared) as loader:
        assert daily.build_daily_payload(report_read=True) == baseline
        assert daily.build_daily_payload(report_read=True) == baseline
        assert loader.call_count == 1, loader.call_count
        # Operational commits must be read even when the isolated cost book did
        # not change. Corrupting aggregate provenance must hide its metrics now.
        with sqlite3.connect(daily.db_path) as writer:
            writer.execute("UPDATE wb_finance_daily_aggregates SET content_hash='wrong'")
        stale = daily.build_daily_payload(report_read=True)
        assert stale["days"][-1]["status"] == "stale_projection", stale
        assert stale["days"][-1]["metrics"] == {}
        assert loader.call_count == 1
    with patch.object(reads, "load_report_cost_book", side_effect=AssertionError("cycle used report cache")):
        assert daily.build_daily_payload() == stale
    from types import SimpleNamespace
    from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
    calls = []
    def report_stub(*, report_read=False):
        calls.append(report_read)
        return stale
    endpoint = SimpleNamespace(wb_finance_daily_block=SimpleNamespace(build_daily_payload=report_stub))
    assert RegistryUploadHttpEntrypoint.handle_wb_finance_daily_request(endpoint) == stale
    assert calls == [True]
    reads._cost_books.close()


def _bootstrap_contract(runtime):
    weekly = WbFinanceWeeklyBlock(runtime)
    assert weekly.build_payload()["weeks"] == []
    # Existing pre-coverage-migration databases still receive the old schema
    # admission rather than failing the first read after an upgrade.
    with sqlite3.connect(weekly.db_path) as writer:
        writer.execute("ALTER TABLE wb_finance_weekly_cost_coverage DROP COLUMN coverage_json")
    assert weekly.build_payload()["weeks"] == []
    with sqlite3.connect(weekly.db_path) as reader:
        assert "coverage_json" in {row[1] for row in reader.execute("PRAGMA table_info(wb_finance_weekly_cost_coverage)")}
    _seed_sources(weekly.db_path)
    partner = PartnerReportBlock(runtime)
    assert partner.options()["cards"]


def main():
    with TemporaryDirectory(prefix="report-read-sources-") as tmp:
        root = Path(tmp)
        book_dir = root / "cache"
        book_dir.mkdir()
        _seed_active_shared_book(book_dir)
        _cache_contract(book_dir)
        _replacement_and_absence(root / "replacement")
        _reports_contract(root / "reports")
        _daily_contract(root / "daily")
        _bootstrap_contract(root / "bootstrap")
    print("report_read_sources_smoke: ok; equal payloads/figures, fresh commits, no schema/raw reads, unchanged cycle reader")


if __name__ == "__main__":
    main()
