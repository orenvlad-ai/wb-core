#!/usr/bin/env python3
"""Focused daily Finance source, freshness, allocation and SPP regressions."""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.wb_finance_weekly_smoke import _fixture_rows, _seed_canonical_cost
from packages.application.wb_finance_weekly import WbFinanceWeeklyBlock
from packages.adapters.wb_finance_api import FinanceFetchResult, FinanceRateLimited
from packages.application.wb_finance_daily import WbFinanceDailyBlock, closed_daily_dates
from packages.application.wb_finance_spp import project_spp
from packages.application.finance_storage_migration import (
    FinanceStorageMigrationError, _assert_no_daily_raw_monolith, _table_owner,
)
from packages.application.finance_raw_storage import (
    bind_generation_identity, ensure_operational_schema, ensure_raw_schema,
)
from packages.application.storage_registry import atomic_write_manifest, build_manifest
from apps import wb_finance_daily as daily_cli


NOW = datetime(2026, 9, 29, 9, tzinfo=timezone.utc)


def _rows(day: date) -> list[dict]:
    rows = _fixture_rows()
    for row in rows:
        row.update(dateFrom=day.isoformat(), dateTo=day.isoformat(),
                   country="Россия", officeName="Склад WB", spp=11.5)
        row["reportId"] = str(131887220260928 + int(row["reportId"]))
        row["rrdId"] = str(9007199254740993 + int(row["rrdId"]))
    return rows


class _Client:
    def __init__(self, rows: list[dict] | None = None, *, rate_limited: bool = False):
        self.rows = rows or []
        self.rate_limited = rate_limited
        self.calls: list[tuple[str, str, str]] = []

    def fetch_report(self, *, date_from: str, date_to: str, period: str):
        self.calls.append((date_from, date_to, period))
        if self.rate_limited:
            raise FinanceRateLimited("rate_limited", date_from=date_from,
                date_to=date_to, period=period, cursor=0, pages=0, http_status=429)
        return FinanceFetchResult(self.rows, 1, 0, 204, "sha256:fixture")


def _spp_contract() -> None:
    base = dict(docTypeName="Продажа", sellerOperName="Продажа",
                country="Россия", quantity=1, officeName="Склад WB", spp=10)
    rows = [
        dict(base, quantity=2, spp=0),
        dict(base, quantity=1, spp=30),
        dict(base, quantity=4, spp=None),
        dict(base, quantity=5, officeName="Склад поставщика - везу на склад WB", spp=20),
        dict(base, quantity=7, officeName="Коледино", spp=50),
        dict(base, quantity=3, deliveryMethod="FBS", spp=40),  # conflict
        dict(base, quantity=2, deliveryMethod="DBS", spp=50),
        dict(base, quantity=2, country="Казахстан", spp=50),
        dict(base, quantity=2, docTypeName="Возврат", spp=50),
        dict(base, quantity=2, sellerOperName="Логистика", spp=50),
    ]
    result = project_spp(rows)
    assert result["spp_fbo_pct"] == "10.0000", result
    assert result["spp_fbs_pct"] == "20.0000", result
    assert result["coverage"]["valid_quantity"] == 8, result
    assert result["coverage"]["missing_spp_quantity"] == 4, result
    assert result["coverage"]["unknown_channel_quantity"] == 12, result
    assert result["coverage"]["non_russian_sale_rows"] == 1, result


def _daily_contract() -> None:
    day = date(2026, 9, 28)
    assert len(closed_daily_dates(NOW)) == 14
    assert closed_daily_dates(NOW)[0] == date(2026, 9, 15)
    with TemporaryDirectory(prefix="wb-finance-daily-") as tmp:
        block = WbFinanceDailyBlock(Path(tmp), seller_id="seller-1", now_factory=lambda: NOW)
        block.ensure_schema()
        _seed_canonical_cost(block.db_path)
        rows = _rows(day)
        assert block.due_days(max_days=2) == [date(2026, 9, 15), date(2026, 9, 16)]
        assert block.sync_day(day, _Client())['status'] == "waiting"
        assert block.sync_day(day, _Client(rate_limited=True))['status'] == "rate_limited"
        assert block.build_daily_payload()["days"][-1]["metrics"] == {}
        raw = block._store_complete_raw(day, rows, "sha256:fixture")
        assert raw["changed"]
        # A process may die after raw commit. The pointer is recoverable but not published.
        assert block.build_daily_payload()["days"][-1]["status"] == "stale_projection"
        projected = block.project_pointer(day)
        assert projected["report_types"] == [1, 2]
        assert projected["report_ids"][0].startswith("131887")
        current = block.build_daily_payload()["days"][-1]
        assert current["status"] == "loaded_preliminary", current
        assert current["metrics"]["spp_fbo_pct"] == "11.5000", current
        assert current["metrics"]["revenue_before_returns"] == "360.0000", current
        assert current["metrics"]["cogs"] == "200.0000", current
        assert len(current["report_ids"]) == 2
        with sqlite3.connect(block.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM wb_finance_weekly_raw_rows").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM wb_finance_daily_raw_rows").fetchone()[0] == len(rows)
            conn.execute("UPDATE wb_finance_daily_aggregates SET content_hash='wrong'")
            conn.commit()
        assert block.build_daily_payload()["days"][-1]["status"] == "stale_projection"
        block.project_pointer(day)
        with sqlite3.connect(block.db_path) as conn:
            conn.execute("""UPDATE sheet_vitrina_v1_warehouse_wb_daily_cost
                           SET wac_rub='222', fingerprint='changed' WHERE nm_id=101""")
            conn.commit()
        assert block.build_daily_payload()["days"][-1]["status"] == "stale_projection"
        block.project_pointer(day)
        changed = block.build_daily_payload()["days"][-1]
        assert changed["status"] == "loaded_preliminary", changed
        assert changed["metrics"]["cogs"] != current["metrics"]["cogs"], changed

        # A later report can carry an earlier operation and alter prior capped addbacks.
        late = day - timedelta(days=1)
        late_rows = [dict(rows[0], dateFrom=late.isoformat(), dateTo=late.isoformat(),
                          reportId="131887220260927", rrdId="9007199254741993")]
        block._store_complete_raw(late, late_rows, "sha256:retro")
        assert block.build_daily_payload()["days"][-1]["status"] == "stale_projection"
        block.project_pointer(late)
        block.project_pointer(day)
        assert block.build_daily_payload()["days"][-1]["status"] == "loaded_preliminary"

        # Frozen lower bound survives passage of time; old incomplete days stay due.
        block.now_factory = lambda: NOW + timedelta(days=15)
        assert block.due_days(max_days=1) == [date(2026, 9, 15)]
        assert block.sync_day(date(2026, 9, 15), _Client())['status'] == "waiting"
        assert len(block.build_daily_payload()["days"]) <= 14

        assert _table_owner("wb_finance_daily_raw_rows")["owner"] == "finance_raw"
        with sqlite3.connect(block.db_path) as conn:
            try:
                _assert_no_daily_raw_monolith(conn)
            except FinanceStorageMigrationError:
                pass
            else:
                raise AssertionError("legacy monolith migration accepted nonempty daily raw")


def _split_backup_contract() -> None:
    with TemporaryDirectory(prefix="wb-finance-daily-split-") as tmp:
        runtime = Path(tmp)
        bootstrap = WbFinanceDailyBlock(runtime, seller_id="seller-1", now_factory=lambda: NOW)
        bootstrap.ensure_schema()
        _seed_canonical_cost(bootstrap.db_path)
        generation = runtime / "generations" / "daily-smoke"
        generation.mkdir(parents=True)
        raw_path = generation / "finance_raw.sqlite3"
        op_path = generation / "operational.sqlite3"
        with sqlite3.connect(bootstrap.db_path) as source, sqlite3.connect(op_path) as op:
            source.backup(op)
            for name in ("wb_finance_daily_current_rows",):
                op.execute(f"DROP VIEW IF EXISTS {name}")
            for name in ("wb_finance_daily_pointers", "wb_finance_daily_raw_rows",
                         "wb_finance_daily_batches"):
                op.execute(f"DROP TABLE IF EXISTS {name}")
            op.execute("DROP INDEX IF EXISTS wb_finance_raw_by_week")
            op.execute("DROP INDEX IF EXISTS wb_finance_raw_by_sku_week")
            op.execute("DROP TABLE wb_finance_weekly_raw_rows")
            op.row_factory = sqlite3.Row
            ensure_operational_schema(op)
            bind_generation_identity(op, logical_store="operational",
                generation_id="op-daily-smoke", generation_epoch="daily-smoke",
                source_fingerprint="sha256:" + "a" * 64)
            op.commit()
        with sqlite3.connect(raw_path) as raw:
            raw.row_factory = sqlite3.Row
            ensure_raw_schema(raw)
            bind_generation_identity(raw, logical_store="finance_raw",
                generation_id="raw-daily-smoke", generation_epoch="daily-smoke",
                source_fingerprint="sha256:" + "a" * 64)
            raw.commit()
        manifest = build_manifest(state="cutover", canonical_source="split",
            generation_epoch="daily-smoke", raw_generation_id="raw-daily-smoke",
            raw_relative_path=str(raw_path.relative_to(runtime)), raw_watermark="0",
            operational_generation_id="op-daily-smoke",
            operational_relative_path=str(op_path.relative_to(runtime)),
            operational_watermark="fixture", rollback_generation_id="monolith",
            source_fingerprint="sha256:" + "a" * 64)
        atomic_write_manifest(runtime / "storage_generation_manifest.json", manifest)
        block = WbFinanceDailyBlock(runtime, seller_id="seller-1", now_factory=lambda: NOW)
        block.ensure_schema()
        day = date(2026, 9, 28)
        block._store_complete_raw(day, _rows(day), "sha256:split")
        assert block.project_pointer(day)["status"] == "loaded_preliminary"
        assert block.build_daily_payload()["days"][-1]["metrics"]["cogs"] == "200.0000"
        with sqlite3.connect(op_path) as op:
            assert "wb_finance_daily_raw_rows" not in {
                row[0] for row in op.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        backup_path = runtime / "raw-backup.sqlite3"
        with sqlite3.connect(raw_path) as raw, sqlite3.connect(backup_path) as backup:
            raw.backup(backup)
        with sqlite3.connect(backup_path) as backup:
            assert backup.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert backup.execute("SELECT COUNT(*) FROM wb_finance_daily_current_rows").fetchone()[0] == len(_rows(day))

        # The optional recheck must follow the split pointer and never require
        # access to source rows through the operational writer.
        from packages.application import vitrina_daily_sales as sales
        rows = _rows(day)
        rows.append(dict(rows[0], rrdId=99, quantity=0, retailPriceWithDisc=0,
                         sellerOperName="Корректировка эквайринга", forPay=0, acquiringFee=1))
        batch = block._store_complete_raw(day, rows, "sha256:split")["batch_id"]
        with patch.object(sales.SalesBreakdown, "finish", return_value={"invalid": True}):
            block.project_pointer(day)
        before = block.build_daily_payload()
        assert sales.load_days(block, [str(day)])[str(day)]["status"] == "stale"
        assert block.repair_visible_projections()["days"] == before["days"]
        fact = sales.load_days(block, [str(day)])[str(day)]
        assert (fact["batch"], fact["units"], fact["amount"]) == (batch, 0, "0.0000")
        assert fact["items"] == [["101", "VC101", "covered", 3, "360"]]


def _retro_cap_repair_contract() -> None:
    with TemporaryDirectory(prefix="wb-finance-daily-cap-") as tmp:
        block = WbFinanceDailyBlock(Path(tmp), seller_id="seller-1", now_factory=lambda: NOW)
        block.ensure_schema()
        _seed_canonical_cost(block.db_path)
        with sqlite3.connect(block.db_path) as conn:
            conn.executescript("""
                CREATE TABLE sheet_vitrina_v1_wb_supply_cost_layers(
                    wb_supply_cost_layer_id TEXT,wb_supply_id TEXT,nm_id TEXT,
                    transit_cost_status TEXT,transit_amount_total TEXT,
                    wb_acceptance_amount_total TEXT,inputs_hash TEXT,
                    version INTEGER,is_current INTEGER
                );
                INSERT INTO sheet_vitrina_v1_wb_supply_cost_layers VALUES(
                    'layer-77','77','101','confirmed','0','10','sha256:layer-77',1,1
                );
            """)
            conn.commit()
        old_day, later_day = date(2026, 9, 27), date(2026, 9, 28)
        old = dict(_rows(old_day)[0], paidAcceptance="10", giId="77",
                   saleDt="2026-06-24", rrdId="9007199254743001")
        later = dict(_rows(later_day)[0], paidAcceptance="10", giId="77",
                     nmId=0, vendorCode="VC101", sku="",
                     saleDt="2026-06-23", reportId="1318872202609289",
                     rrdId="9007199254743002")
        block._store_complete_raw(old_day, [old], "sha256:old")
        block.project_pointer(old_day)
        before = next(item for item in block.build_daily_payload()["days"] if item["day"] == str(old_day))
        assert before["metrics"]["capitalized_acceptance"] == "10.0000", before
        block._store_complete_raw(later_day, [later], "sha256:later")
        block.project_pointer(later_day)  # same Python instance, pointer ahead of sync
        stale = next(item for item in block.build_daily_payload()["days"] if item["day"] == str(old_day))
        assert stale["status"] == "stale_projection", stale
        block.tick(_Client(), max_days=1)
        payload = block.build_daily_payload()["days"]
        old_after = next(item for item in payload if item["day"] == str(old_day))
        later_after = next(item for item in payload if item["day"] == str(later_day))
        assert old_after["status"] != "stale_projection", old_after
        assert old_after["metrics"]["capitalized_acceptance"] == "0.0000", old_after
        assert later_after["metrics"]["capitalized_acceptance"] == "10.0000", later_after
        # An alias on the other day's earlier operation changes which row
        # consumes the shared cap; the old day's own raw/cost hash is unchanged.
        with sqlite3.connect(block.db_path) as conn:
            conn.execute("UPDATE sheet_vitrina_v1_nomenclature_items SET vendor_code='VC999'")
            conn.commit()
        old_stale = next(item for item in block.build_daily_payload()["days"]
                         if item["day"] == str(old_day))
        assert old_stale["status"] == "stale_projection", old_stale
        block.project_pointer(old_day)
        old_repaired = next(item for item in block.build_daily_payload()["days"]
                            if item["day"] == str(old_day))
        assert old_repaired["metrics"]["capitalized_acceptance"] == "10.0000", old_repaired


def _weekly_spp_bound_contract() -> None:
    with TemporaryDirectory(prefix="wb-finance-spp-bound-") as tmp:
        block = WbFinanceWeeklyBlock(Path(tmp), seller_id="seller-1", now_factory=lambda: NOW)
        block.ensure_schema()
        _seed_canonical_cost(block.db_path)
        first = date(2026, 7, 6)
        for offset in range(11):
            start = first + timedelta(days=7 * offset)
            end = start + timedelta(days=6)
            row = dict(_fixture_rows()[0], dateFrom=start.isoformat(),
                       dateTo=end.isoformat(), reportId=5000+offset,
                       rrdId=7000+offset, country="Россия",
                       officeName="Склад WB", spp="7", quantity=1,
                       retailPriceWithDisc="120", saleDt="2026-06-23")
            block.ingest_week(start, end, [row])
        refreshed = block.refresh_recent_spp()
        assert len(refreshed["weeks"]) == 10, refreshed
        weeks = block.build_payload()["weeks"]
        assert weeks[0]["metrics"]["spp_fbo_pct"] is None, weeks[0]
        assert all(week["metrics"]["spp_fbo_pct"] == "7.0000" for week in weeks[1:])


def _benchmark_admission() -> None:
    """Synthetic read bound: 14 official-like days, 10k rows/day, one SKU."""
    with TemporaryDirectory(prefix="wb-finance-daily-benchmark-") as tmp:
        block = WbFinanceDailyBlock(Path(tmp), seller_id="seller-1", now_factory=lambda: NOW)
        block.ensure_schema()
        _seed_canonical_cost(block.db_path)
        for offset, day in enumerate(closed_daily_dates(NOW)):
            rows = [dict(dateFrom=day.isoformat(), dateTo=day.isoformat(),
                         reportId=str(131887220260900+offset),
                         rrdId=str(9007199254740993+offset*10000+index),
                         reportType=1, nmId=101, vendorCode="VC101",
                         sku="4600000000101", saleDt="2026-06-23",
                         docTypeName="Продажа", sellerOperName="Продажа",
                         quantity=1, retailPriceWithDisc="120", forPay="90",
                         country="Россия", officeName="Склад WB", spp="10")
                    for index in range(10_000)]
            block._store_complete_raw(day, rows, "sha256:benchmark")
        with sqlite3.connect(block.db_path) as conn:
            conn.executemany(
                """INSERT INTO wb_finance_daily_sync
                   (seller_id,report_day,week_start,week_end,status)
                   VALUES('seller-1',?,?,?,'waiting')""",
                [(day.isoformat(),)*3 for day in closed_daily_dates(NOW)],
            )
            conn.commit()
        started = time.monotonic()
        payload = block.build_daily_payload()
        seconds = time.monotonic() - started
        assert len(payload["days"]) == 14
        print(f"daily admission benchmark: 140000 rows / 14 days / 1 SKU -> {seconds:.3f}s")


def _weekly_refresh_wiring_contract() -> None:
    calls: list[tuple[str, int | None]] = []

    class Daily:
        def tick(self, _client, *, max_days):
            calls.append(("daily_tick", max_days))
            return {"status": "ok", "days": []}

        def sync_day(self, _day, _client):
            calls.append(("daily_sync", None))
            return {"status": "waiting"}

    class Weekly:
        def refresh_recent_spp(self):
            calls.append(("weekly_spp", None))
            return {"status": "ok", "weeks": []}

    with TemporaryDirectory(prefix="wb-finance-daily-cli-") as tmp:
        with (patch.object(daily_cli, "daily_block_from_env", return_value=Daily()),
              patch.object(daily_cli, "weekly_block_from_env", return_value=Weekly()),
              patch.object(daily_cli, "WbFinanceApiClient", return_value=object())):
            for command, expected in (("tick", 2), ("bootstrap", 14)):
                with redirect_stdout(io.StringIO()) as output:
                    assert daily_cli.main([command, "--runtime-dir", tmp,
                                           "--env-file", str(Path(tmp)/"absent")]) == 0
                assert json.loads(output.getvalue())["weekly_spp_refresh"]["status"] == "ok"
                assert calls[-2:] == [("daily_tick", expected), ("weekly_spp", None)], calls
            with redirect_stdout(io.StringIO()):
                daily_cli.main(["sync-day", "--day", "2026-09-28",
                                "--runtime-dir", tmp,
                                "--env-file", str(Path(tmp)/"absent")])
            assert calls[-1] == ("daily_sync", None), calls
            with daily_cli._worker_lock(Path(tmp)) as acquired:
                assert acquired
                with redirect_stdout(io.StringIO()) as output:
                    daily_cli.main(["tick", "--runtime-dir", tmp,
                                    "--env-file", str(Path(tmp)/"absent")])
                assert json.loads(output.getvalue())["status"] == "busy"
                assert calls[-1] == ("daily_sync", None), calls
            with patch.object(Daily, "tick", return_value={
                "status": "completed_with_errors", "days": []}):
                with redirect_stdout(io.StringIO()) as output:
                    exit_code = daily_cli.main(["tick", "--runtime-dir", tmp,
                        "--env-file", str(Path(tmp)/"absent")])
                assert exit_code == 1
                assert json.loads(output.getvalue())["status"] == "completed_with_errors"


def _scoped_cost_freshness_contract() -> None:
    class Shared:
        effective_date = "2026-09-08"
        formula_version = "shared_fixture_v1"
        version_id = "global-day-set-v1"
        row_digest = "exact-day-sku-v1"
        unit_cost = "100"

        def applies_to(self, operation_date):
            return operation_date.isoformat() >= self.effective_date

        def metadata(self):
            return {"effective_date": self.effective_date,
                    "cost_method_version": self.formula_version,
                    "candidate_only": False, "version_id": self.version_id}

        def resolve(self, *, nm_id, operation_date):
            return {"status": "resolved", "reason": "", "nm_id": nm_id,
                    "operation_date": operation_date.isoformat(),
                    "canonical_source_date": operation_date.isoformat(),
                    "canonical_source_identity": "shared:" + self.row_digest,
                    "canonical_source_version": self.row_digest,
                    "source_digest": self.row_digest,
                    "quality": "shared_daily_cost_closed",
                    "projection_quality": "shared_daily_cost_closed",
                    "selection_method": "exact_day_sku", "formula_version": self.formula_version,
                    "channel": "COMMON", "pool": "WB+FBS+FBO", "facility_id": "",
                    "unit_cost_rub": self.unit_cost}

    shared = Shared()
    with TemporaryDirectory(prefix="wb-finance-daily-scoped-") as tmp:
        block = WbFinanceDailyBlock(Path(tmp), seller_id="seller-1", now_factory=lambda: NOW)
        block.ensure_schema()
        _seed_canonical_cost(block.db_path)
        day = date(2026, 9, 28)
        sale = dict(_rows(day)[0], nmId=0, vendorCode="VC101", sku="",
                    saleDt="2026-09-20", quantity=1,
                    retailPriceWithDisc="120", rrdId="9007199254744001")
        with patch("packages.application.fbs_accounting_runtime.load_shared", return_value=shared):
            block._store_complete_raw(day, [sale], "sha256:scoped")
            block.project_pointer(day)
            original = block.build_daily_payload()["days"][-1]
            assert original["metrics"]["cogs"] == "100.0000", original
            with sqlite3.connect(block.db_path) as conn:
                conn.execute("ALTER TABLE sheet_vitrina_v1_nomenclature_items ADD COLUMN updated_at TEXT")
                conn.execute("UPDATE sheet_vitrina_v1_nomenclature_items SET updated_at='t1'")
                conn.commit()
            # Only metadata/timestamp changed; effective alias and cost did not.
            assert block.build_daily_payload()["days"][-1]["status"] != "stale_projection"
            shared.version_id = "global-day-set-v2"  # a different unrelated shared day
            assert block.build_daily_payload()["days"][-1]["status"] != "stale_projection"
            with sqlite3.connect(block.db_path) as conn:
                conn.execute("UPDATE sheet_vitrina_v1_warehouse_wb_daily_cost SET wac_rub='250'")
                conn.commit()
            # Active shared exact-day cost makes this old WB source irrelevant.
            assert block.build_daily_payload()["days"][-1]["status"] != "stale_projection"
            with sqlite3.connect(block.db_path) as conn:
                conn.execute("""UPDATE sheet_vitrina_v1_warehouse_functional_cutovers
                                SET updated_at='2026-09-29T14:27:13Z'""")
                conn.commit()
            assert block.build_daily_payload()["days"][-1]["status"] != "stale_projection"
            shared.unit_cost, shared.row_digest = "130", "exact-day-sku-v2"
            assert block.build_daily_payload()["days"][-1]["status"] == "stale_projection"
            block.project_pointer(day)
            assert block.build_daily_payload()["days"][-1]["metrics"]["cogs"] == "130.0000"
            with sqlite3.connect(block.db_path) as conn:
                conn.execute("UPDATE sheet_vitrina_v1_nomenclature_items SET vendor_code='VC999'")
                conn.commit()
            assert block.build_daily_payload()["days"][-1]["status"] == "stale_projection"

    # Service expenses also resolve aliases for canonical supply addbacks.
    with TemporaryDirectory(prefix="wb-finance-daily-service-alias-") as tmp:
        block = WbFinanceDailyBlock(Path(tmp), seller_id="seller-1", now_factory=lambda: NOW)
        block.ensure_schema()
        _seed_canonical_cost(block.db_path)
        day = date(2026, 9, 28)
        service = dict(_rows(day)[2], nmId=0, vendorCode="VC101", sku="",
                       paidAcceptance="10", giId="77", rrdId="9007199254745001")
        block._store_complete_raw(day, [service], "sha256:service")
        block.project_pointer(day)
        assert block.build_daily_payload()["days"][-1]["status"] != "stale_projection"
        with sqlite3.connect(block.db_path) as conn:
            conn.execute("UPDATE sheet_vitrina_v1_nomenclature_items SET vendor_code='VC999'")
            conn.commit()
        assert block.build_daily_payload()["days"][-1]["status"] == "stale_projection"


def _reviewed_daily_cost_contract() -> None:
    from contextlib import closing
    from packages.application.wb_finance_daily import _ReviewedCosts
    from packages.application.fbo_intake_sales import movement_key
    from packages.application.ready_publication import digest
    from packages.application.vitrina_daily_sales import fingerprint

    class Shared:
        formula_version = version_id = "test"
        effective_date = "2026-09-08"
        _days = {}
        intake = {}

        def applies_to(self, operation_date):
            return True

        def metadata(self):
            return dict(effective_date="2026-09-08", cost_method_version="test", candidate_only=False)

        def resolve(self, *, nm_id, operation_date):
            return dict(status="missing", reason=("wb_cost_coverage_incomplete" if operation_date == sale_day
                        else "shared_cost_exact_date_missing"), nm_id=nm_id, operation_date=operation_date.isoformat(),
                        source_digest=fingerprint(self.intake), formula_version="test", channel="COMMON",
                        pool="WB+FBS+FBO", facility_id="")

    sale_day, price_day = date(2026, 12, 23), date(2026, 12, 24)
    first, second = sale_day.isoformat(), price_day.isoformat()
    sale = dict(_rows(sale_day)[0], rrDate=first, saleDt=first, giId=17, officeName="", quantity=1, srid="only")
    quotes = [dict(row, rrDate=second, saleDt=second) for row in _rows(price_day)[:2]]
    offer = dict(version="test-v1", unit_cost_rub="12.34", sales=[movement_key(sale)])
    Shared.intake = {first: {"101": {"17": offer}}}
    key = "SKU:101|our_wb_unit_cost_rub"
    plan = json.dumps({"sheets": [{"sheet_name": "DATA_VITRINA", "header": ["", "", second],
                                    "rows": [["", key, 21.123456]]}],
                       "metadata": {"server_cell_presentation": {key: {second: {
                           "state": "unconfirmed", "source": "WebCore · WB+FF"}}}}})
    with TemporaryDirectory(prefix="wb-daily-review-") as tmp, patch(
            "packages.application.fbs_accounting_runtime.load_shared", return_value=Shared()):
        block = WbFinanceDailyBlock(Path(tmp), seller_id="seller", now_factory=lambda: NOW.replace(month=12, day=25))
        with patch("packages.application.fbs_accounting_runtime.load_shared", return_value=None):
            block.ensure_schema()
        _seed_canonical_cost(block.db_path)
        block._store_complete_raw(sale_day, [sale], "sha256:test")
        block._store_complete_raw(price_day, quotes, "sha256:test")
        with sqlite3.connect(block.db_path) as c:
            c.executescript("UPDATE registry_upload_current_state SET bundle_version='v1' WHERE slot=1;"
                            "CREATE TABLE sheet_vitrina_v1_ready_snapshots(as_of_date,bundle_version,plan_json);")
            c.execute("INSERT INTO sheet_vitrina_v1_ready_snapshots VALUES(?,'v1',?)", (second, plan))
            scopes = {day: ["seller", day, batch] for day, batch in c.execute(
                "SELECT report_day,batch_id FROM wb_finance_daily_pointers")}
        block.project_pointer(sale_day)
        block.project_pointer(price_day)
        payload = lambda: block.build_daily_payload()["days"][-2:]
        assert [d["cost_coverage"]["unmatched_units"] for d in payload()] == [1, 4]
        with patch.multiple(_ReviewedCosts, SALE_SCOPE=fingerprint(scopes[first]),
                SALE=fingerprint([*scopes[first], sale, "Склад WB", "test-v1", "12.34"]),
                PRICE_SCOPE=fingerprint(scopes[second]), BUNDLE=fingerprint("v1"), READY=digest(plan),
                QUOTES=fingerprint([*scopes[second], "v1", {"101": "21.123456"}])):
            assert all(d["status"] == "stale_projection" for d in payload())
            for day in (sale_day, price_day):
                block.project_pointer(day)
            a, b = payload()
            assert [d["metrics"]["cogs"] for d in (a, b)] == ["12.3400", "42.2469"], (a, b)
            assert [d["cost_coverage"]["estimated_units"] for d in (a, b)] == [1, 4]
            assert b["cost_coverage"]["reviewed_wb_ff_estimates"]["items"]["101"]["returns"] == 1
            with patch.object(Shared, "invalid_from_date", second, create=True):
                assert payload()[-1]["status"] == "stale_projection"
                with closing(block._connect_daily_read()) as reader:
                    assert block._prepare_projection(reader, price_day)["coverage"]["unmatched_units"] == 4
            effect = {"nm_id": 101, "posted_at": second + "T08:00:00Z", "effect_id": "forward"}
            with patch("packages.application.fbo_forward_cost_consumers.load_effects", return_value=[effect]):
                previous, changed = payload()
                assert previous["metrics"]["cogs"] == "12.3400" and changed["status"] == "stale_projection"
                with closing(block._connect_daily_read()) as reader:
                    assert block._prepare_projection(reader, price_day)["coverage"]["unmatched_units"] == 4
            with closing(block._connect_daily_read()) as reader:
                # Shared weekly path without a daily collector remains uncovered.
                for day, rows, count in ((sale_day, [sale], 1), (price_day, quotes, 4)):
                    assert block._calculate_cogs(reader, rows, day)["unmatched_units"] == count
                    result = block._prepare_projection(reader, day)
                    assert result["sales_breakdown"]["items"][0][2] == "estimated"
                    assert result["coverage"]["unmatched_units"] == 0
                review = _ReviewedCosts.load(block, reader, first)
                assert not review.wb_sale(dict(sale, srid="second"), offer)
                assert not review.wb_sale(sale, dict(offer, unit_cost_rub="1"))
            # A warehouse publication refreshes the accounting binding on
            # the same dated plan. Neither that nor an unrelated SKU reprices it.
            updated = json.loads(plan)
            updated["metadata"]["fbs_accounting_bindings"] = {"2026-12-25": {"book_version": "next"}}
            updated["sheets"][0]["rows"].append(["", key.replace("101", "999"), 9])
            with sqlite3.connect(block.db_path) as c:
                c.execute("UPDATE sheet_vitrina_v1_ready_snapshots SET plan_json=?", (json.dumps(updated),))
            assert payload()[-1]["metrics"]["cogs"] == "42.2469"
            with closing(block._connect_daily_read()) as reader:
                prepared = block._prepare_projection(reader, price_day)
                assert prepared["metrics"] == result["metrics"]
                assert prepared["cost_source_hash"] == result["cost_source_hash"]
                assert prepared["sales_breakdown"] == result["sales_breakdown"]
            updated["sheets"][0]["rows"].append(["", key, 21.123456])
            for invalid in (json.dumps(updated), plan.replace("unconfirmed", "invalid"),
                            plan.replace("WebCore", "Other"), plan.replace("21.123456", "null")):
                with sqlite3.connect(block.db_path) as c:
                    c.execute("UPDATE sheet_vitrina_v1_ready_snapshots SET plan_json=?", (invalid,))
                assert payload()[-1]["status"] == "stale_projection"
            with sqlite3.connect(block.db_path) as c:
                c.execute("UPDATE sheet_vitrina_v1_ready_snapshots SET plan_json=?", (plan.replace("21.12", "32.12"),))
            assert payload()[-1]["status"] == "stale_projection"
            block._store_complete_raw(sale_day, [dict(sale, officeName="Склад поставщика")], "sha256:other")
            block.project_pointer(sale_day)
            block.project_pointer(price_day)
            assert [d["cost_coverage"]["unmatched_units"] for d in payload()] == [1, 4]


def _full_visible_repair_before_fetch_contract() -> None:
    class BrokenClient:
        def fetch_report(self, **_kwargs):
            raise RuntimeError("one new due day failed")

    with TemporaryDirectory(prefix="wb-finance-daily-repair-") as tmp:
        block = WbFinanceDailyBlock(Path(tmp), seller_id="seller-1", now_factory=lambda: NOW)
        block.ensure_schema()
        _seed_canonical_cost(block.db_path)
        days = closed_daily_dates(NOW)
        for day in days:
            block._store_complete_raw(day, _rows(day), "sha256:repair")
        for day in days:
            block.project_pointer(day)
        with sqlite3.connect(block.db_path) as conn:
            conn.execute("UPDATE wb_finance_daily_aggregates SET formula_version='old'")
            conn.commit()
        assert sum(item["status"] == "stale_projection"
                   for item in block.build_daily_payload()["days"]) == 14
        try:
            block.tick(BrokenClient(), max_days=1)
        except RuntimeError:
            pass
        else:
            raise AssertionError("unexpected WB fetch error was hidden")
        assert all(item["status"] != "stale_projection"
                   for item in block.build_daily_payload()["days"])
        with sqlite3.connect(block.db_path) as conn:
            conn.execute("""UPDATE wb_finance_daily_aggregates SET formula_version='old'
                            WHERE report_day IN (?,?)""",
                         (days[0].isoformat(), days[1].isoformat()))
            conn.commit()
        original_prepare = block._prepare_projection

        def one_bad_projection(reader, day, **kwargs):
            if day == days[0]:
                raise ValueError("corrupt stored day")
            return original_prepare(reader, day, **kwargs)

        with patch.object(block, "_prepare_projection", side_effect=one_bad_projection):
            result = block.tick(_Client(), max_days=1)
        assert result["status"] == "completed_with_errors", result
        assert any(item["status"] == "projection_error" for item in result["recovered"])
        by_day = {item["day"]: item for item in block.build_daily_payload()["days"]}
        assert by_day[days[0].isoformat()]["status"] == "stale_projection"
        assert by_day[days[1].isoformat()]["status"] != "stale_projection"


def _previous_closed_cost_contract() -> None:
    from contextlib import closing
    from apps.vitrina_last_known_cost_smoke import shared_day, save_book
    from packages.application.fbs_snapshot_cost import fingerprint
    from packages.application.fbs_accounting_runtime import load_shared

    day = date(2027, 1, 5)
    target = day.isoformat()
    before, prior, future = "2027-01-02", "2027-01-04", "2027-01-06"
    rows = [dict(r, rrDate=target, saleDt=target) for r in _rows(day)[:2]]
    periods = {before: shared_day(before, {"101": ("resolved", "12.34")}),
               prior: shared_day(prior, {"102": ("resolved", "88")}),
               future: shared_day(future, {"101": ("resolved", "99")})}
    with TemporaryDirectory(prefix="wb-closed-pricing-") as tmp:
        root = Path(tmp)
        block = WbFinanceDailyBlock(root, seller_id="seller",
            now_factory=lambda: NOW.replace(year=2027, month=1, day=6))
        block.ensure_schema()
        _seed_canonical_cost(block.db_path)
        block._store_complete_raw(day, rows, "sha256:test")

        def latest():
            return block.build_daily_payload()["days"][-1]

        def reprice():
            block.project_pointer(day)
            return latest()

        save_book(root, periods)
        first = reprice()
        assert first["metrics"]["cogs"] == "24.6800", first
        usage = first["cost_coverage"]["previous_closed_wb_ff_estimates"][target]["101"]
        assert (usage["sales"], usage["returns"], usage["source_as_of_date"]) == (3, 1, before)
        assert first["cost_coverage"]["estimated_units"] == 4
        with closing(block._connect_daily_read()) as reader:
            assert block._calculate_cogs(reader, rows, day)["unmatched_units"] == 4
            assert block._prepare_projection(reader, day)["sales_breakdown"]["items"][0][2] == "estimated"

        periods[target] = shared_day(target, {"101": ("missing", "")})
        item = periods[target]["rows"]["101"]
        item["reason"] = "wb_cost_coverage_incomplete"
        item["source_digest"] = fingerprint({k: v for k, v in item.items() if k != "source_digest"})
        periods[target]["version_id"] = fingerprint({k: v for k, v in periods[target].items() if k != "version_id"})
        save_book(root, periods)
        assert latest()["status"] == "stale_projection"
        assert reprice()["metrics"]["cogs"] == "24.6800"
        periods[prior] = shared_day(prior, {"101": ("resolved", "15.67891")})
        save_book(root, periods)
        assert latest()["status"] == "stale_projection"
        assert reprice()["metrics"]["cogs"] == "31.3578"
        effects = [{"effect_id": "forward", "nm_id": 101, "posted_at": target + "T10:00:00Z"}]
        with patch("packages.application.fbo_forward_cost_consumers.load_effects", return_value=effects):
            assert latest()["status"] == "stale_projection"
            with closing(block._connect_daily_read()) as reader:
                assert block._prepare_projection(reader, day)["coverage"]["unmatched_units"] == 4
        save_book(root, periods, publication_error={"invalid_from_date": target})
        assert latest()["status"] == "stale_projection"
        assert reprice()["cost_coverage"]["unmatched_units"] == 4
        save_book(root, {d: periods[d] for d in (target, future)})
        assert reprice()["cost_coverage"]["unmatched_units"] == 4
        save_book(root, periods)
        assert reprice()["cost_coverage"]["estimated_units"] == 4
        periods[target] = shared_day(target, {"101": ("resolved", "19.87")})
        save_book(root, periods)
        assert latest()["status"] == "stale_projection"
        block.repair_visible_projections()
        actual = latest()
        assert actual["metrics"]["cogs"] == "39.7400"
        assert actual["cost_coverage"]["estimated_units"] == 0
        assert "previous_closed_wb_ff_estimates" not in actual["cost_coverage"]
        assert load_shared(root).resolve(nm_id="101", operation_date=day)["unit_cost_rub"] == "19.87"


def main() -> None:
    _spp_contract()
    _daily_contract()
    _split_backup_contract()
    _retro_cap_repair_contract()
    _weekly_spp_bound_contract()
    _weekly_refresh_wiring_contract()
    _scoped_cost_freshness_contract()
    _reviewed_daily_cost_contract()
    _previous_closed_cost_contract()
    _full_visible_repair_before_fetch_contract()
    print("wb_finance_daily: ok -> SPP, 204/429, replay, parity, cost freshness, allocation, due policy")


if __name__ == "__main__":
    if "--benchmark" in sys.argv[1:]:
        _benchmark_admission()
    else:
        main()
