"""Boundary, source-of-truth and consumer tests for the dated management tax."""
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timezone
import json
from decimal import Decimal
from io import BytesIO
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps import partner_report_smoke as partner, wb_finance_daily_smoke as daily
from apps.warehouse_fbs_material_rematerialization_smoke import _seed
from packages.application import management_tax as tax, operator_policy as policy
from packages.application.calculation_parameters import CalculationParametersBlock
from packages.application.calculation_parameters_v4 import load_proxy_v4_parameters_for_date
from packages.application.web_vitrina_management_history import dated_parameters


def _accept(runtime, day, percent, rev, *, now="2026-12-15", op="a"):
    stamp = datetime.fromisoformat(now).replace(hour=12, tzinfo=timezone.utc)
    entry = SimpleNamespace(runtime=runtime, now_factory=lambda: stamp,
                            activated_at_factory=lambda: stamp.isoformat())
    return policy.accept(entry, tax.KIND, {
        "effective_from": day, "rate_pct": percent, "base_revision": rev,
    }, actor="fixture", operation_id="oppolicy_" + op * 32)["acceptance"]


class ManagementTax(unittest.TestCase):
    def test_schedule_and_consumers(self):
        with TemporaryDirectory() as tmp:
            runtime = _seed(Path(tmp), mixed=False)
            tax.initialize(runtime)
            tax.initialize(runtime)
            for day, pct in (("2026-12-15", "7"), ("2026-01-01", "8"), ("2027-02-29", "7"),
                             ("2027-01-01", "9.123"), ("2027-01-01", "100"), ("2027-01-01", "-1"),
                             ("2027-01-01", "8"), ("2027-01-01", "NaN")):
                with self.assertRaises(ValueError):
                    _accept(runtime, day, pct, 2)
            receipt = _accept(runtime, "2027-01-01", "9.25", 2)
            self.assertEqual(receipt["state"], "completed")
            self.assertEqual(_accept(runtime, "2027-01-01", "9.25", 2), receipt)
            with self.assertRaises(ValueError):
                _accept(runtime, "2027-02-01", "10", 2, op="b")
            _accept(runtime, "2027-01-01", "9.5", 3, op="b")
            _accept(runtime, "2027-03-01", "0", 4, op="c")
            self.assertEqual(_accept(runtime, "2027-01-01", "9.25", 2), receipt)
            with closing(sqlite3.connect(runtime.db_path)) as conn:
                conn.row_factory = sqlite3.Row
                schedule = tax.require_calendar(conn)
                self.assertEqual((schedule.revision, len(schedule.rates)), (5, 4))
                self.assertEqual(schedule.at("2025-12-29").percent, 6)
                self.assertIsNone(schedule.at("2025-12-28"))
                for day, expected in (("2026-11-30", "0.06"), ("2026-12-01", "0.08"),
                                      ("2026-12-31", "0.08"), ("2027-01-01", "0.095"), ("2027-03-01", "0")):
                    v3 = CalculationParametersBlock(runtime=runtime).parameters_for_date(day)
                    v4 = load_proxy_v4_parameters_for_date(runtime=runtime, effective_date=day)
                    for params in (v3, v4, *dated_parameters(conn, day)):
                        self.assertEqual(params.tax_rate, Decimal(expected))
                for sql in (f"DELETE FROM {tax.TABLE}", f"UPDATE {tax.TABLE} SET rate_pct='20'"):
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute(sql)

    def test_overlapping_future_expenses(self):
        from packages.application.calculation_parameters import DEFAULT_PROXY_PARAMETERS, PROXY_BLOCK_KEY
        risky = replace(DEFAULT_PROXY_PARAMETERS, effective_date="2027-02-01",
                        tax_rate=Decimal(".08"), wb_agent_and_other_rate=Decimal(".90"))
        with TemporaryDirectory() as tmp:
            runtime = _seed(Path(tmp), mixed=False)
            tax.initialize(runtime)
            with closing(sqlite3.connect(runtime.db_path)) as conn, conn:
                conn.execute(f"""INSERT INTO {policy.NATIVE['legacy_proxy']}
                    (version_id,block_key,revision,effective_date,rates_json,fingerprint,source,created_by,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?)""", ("fixture2", PROXY_BLOCK_KEY, 2, risky.effective_date,
                    json.dumps(risky.public()), "fixture", "operator_version", "fixture", "2026-12-15"))
            with self.assertRaisesRegex(ValueError, "100%"):
                _accept(runtime, "2027-01-01", "12", 2)
            # The higher rate is safe if it expires before the new costs begin.
            _accept(runtime, "2027-02-01", "7", 2)
            _accept(runtime, "2027-01-01", "12", 3, op="b")
            with closing(sqlite3.connect(runtime.db_path)) as conn:
                tax.validate_new_parameters(conn, "legacy_proxy", replace(
                    risky, tax_rate=Decimal(".07")), PROXY_BLOCK_KEY)
                with self.assertRaisesRegex(ValueError, "Ставка изменилась"):
                    tax.validate_new_parameters(conn, "legacy_proxy", risky, PROXY_BLOCK_KEY)
                with self.assertRaisesRegex(ValueError, "100%"):
                    tax.validate_new_parameters(conn, "legacy_proxy", replace(
                        risky, effective_date="2026-12-20"), PROXY_BLOCK_KEY)

    def test_first_covered_operation(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            tax.ensure_schema(conn)
            params = tax.require_calendar(conn).partner({})
        row = {"operation_date": "2025-12-28", "covered_sales_revenue_rub": "100",
               "covered_returns_revenue_rub": "0", "covered_net_revenue_rub": "100"}
        with self.assertRaises(partner.TaxCoverageError):
            partner.week_tax(params, {"net_revenue": 100}, {**row, "daily_rows": [row]}, date(2026, 1, 4))

    def test_zero_quantity_monetary_adjustment(self):
        with TemporaryDirectory() as tmp:
            block = daily.WbFinanceWeeklyBlock(Path(tmp), seller_id="seller-1")
            block.ensure_schema()
            daily._seed_canonical_cost(block.db_path)
            sale, refund = daily._fixture_rows()[:2]
            rows = [dict(sale, quantity=0, retailPriceWithDisc="100", rrDate="2026-11-30"),
                    dict(refund, quantity=0, retailPriceWithDisc="100", rrDate="2026-12-01"),
                    dict(sale, rrdId=3, quantity=1, retailPriceWithDisc="100", rrDate="2026-12-01")]
            with closing(sqlite3.connect(block.db_path)) as conn:
                conn.row_factory = sqlite3.Row
                tax.ensure_schema(conn)
                schedule = tax.require_calendar(conn)
                metrics, cover, _ = block._aggregate_rows(conn, rows, date(2026, 11, 30))
            report = {"metrics": metrics, "cost_coverage": cover}
            tax.enrich_period(report, schedule, "2026-11-30", "2026-12-06")
            self.assertEqual(metrics["management_tax"], "6.0000")
            del cover["tax_daily_rows"]
            tax.enrich_period(report, schedule, "2026-11-30", "2026-12-06")
            self.assertIsNone(metrics["management_tax"])
            self.assertEqual(report["tax_status"], "tax_base_unconfirmed")

    def test_signed_revenue_and_missing_data(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            self.assertIsNone(tax.calendar(conn))
            tax.ensure_schema(conn)
            schedule = tax.require_calendar(conn)
        def calc(rows, base="50", profit="15", start="2026-11-30", end="2026-12-06", gross="100"):
            original = {"profit_after_cogs": profit, "net_revenue": base, "final_margin_pct": "30",
                        "revenue_before_returns": gross, "returns_amount": str(Decimal(gross) - Decimal(base)),
                        "profit_method_version": "wb_finance_profit_attributed_capitalization_v3_signed_deductions"}
            report = {"metrics": original.copy(), "cost_coverage": {"daily_rows": rows}}
            tax.enrich_period(report, schedule, start, end)
            self.assertTrue(original.items() <= report["metrics"].items())
            return report["metrics"]

        sale = dict(operation_date="2026-11-30", sales_revenue_rub="100", returns_revenue_rub="0", net_revenue_rub="100")
        refund = dict(operation_date="2026-12-01", sales_revenue_rub="0", returns_revenue_rub="50", net_revenue_rub="-50")
        # A missing sale and return can net to zero across a rate boundary.
        self.assertIsNone(calc([sale], "100", gross="200")["management_tax"])
        result = calc([sale, refund])
        self.assertEqual((result["management_tax"], result["profit_after_tax"], result["margin_after_tax_pct"]),
                         ("2.0000", "13.0000", "26.0000"))
        for rows in (None, [], [refund], [sale, sale], [None], [{**sale, "operation_date": ""}, refund],
                     [sale, {**refund, "net_revenue_rub": "-40"}], [sale, {**refund, "returns_revenue_rub": None}]):
            self.assertIsNone(calc(rows)["management_tax"])
        self.assertEqual(calc([], start="2025-12-29", end="2026-01-04")["management_tax"], "3.0000")
        self.assertEqual(calc([refund], "-50", gross="0")["management_tax"], "-4.0000")
        self.assertIsNone(calc([refund], "-50", gross="0")["margin_after_tax_pct"])
        self.assertIsNone(calc([sale, refund], profit=None)["profit_after_tax"])
        self.assertEqual(calc([sale, refund], profit=None)["management_tax"], "2.0000")
        self.assertIsNone(calc([], "0", start="2026-12-01")["margin_after_tax_pct"])

    def test_daily_projection(self):
        with TemporaryDirectory() as tmp:
            block = daily.WbFinanceDailyBlock(Path(tmp), seller_id="seller-1", now_factory=lambda: daily.NOW)
            block.ensure_schema()
            daily._seed_canonical_cost(block.db_path)
            with closing(sqlite3.connect(block.db_path)) as conn, conn:
                tax.ensure_schema(conn)
            day = date(2026, 9, 28)
            block._store_complete_raw(day, daily._rows(day), "sha256:fixture")
            block.project_pointer(day)
            from packages.application.sheet_vitrina_v1_cycle import daily_report_proof
            source = block.build_daily_payload()
            self.assertNotIn("management_tax", source["days"][-1]["metrics"])
            daily_report_proof(block, payload=source)
            report = block.build_daily_payload(report_read=True)["days"][-1]
            self.assertEqual(report["tax_status"], "calculated")
            metrics = report["metrics"]
            amount = Decimal(metrics["net_revenue"]) * Decimal(".06")
            self.assertEqual(Decimal(metrics["management_tax"]), amount)
            self.assertEqual(Decimal(metrics["profit_after_tax"]), Decimal(metrics["profit_after_cogs"]) - amount)

    def test_partner_workbook(self):
        with TemporaryDirectory() as tmp:
            block = partner.PartnerReportBlock(Path(tmp), seller_id="seller-1")
            block.ensure_schema()
            partner._seed_sources(block.db_path)
            partner._seed_finance(block)
            partner._seed_ads(block.db_path)
            block.save_settings(partner._settings(), actor="operator")
            with closing(sqlite3.connect(block.db_path)) as conn, conn:
                tax.ensure_schema(conn)
            selection = {"nm_id": str(partner.TARGET_NM), "selected_weeks": ["2026-07-06", "2026-07-13"]}
            before = block.preview(selection)
            _accept(block, "2026-07-13", "8", 2, now="2026-07-01")
            weeks = block.finance.build_payload()["weeks"]
            self.assertEqual([w["tax_breakdown"][0]["rate_pct"] for w in weeks], ["6.00", "8.00"])
            self.assertEqual(weeks[0]["metrics"]["management_tax"], "28562.0400")
            with self.assertRaises(partner.PartnerReportError):
                block.save_settings({**partner._settings(), "tax_rate_pct": "7"}, actor="operator")
            after = block.preview(selection)
            self.assertNotEqual(before["source_digest"], after["source_digest"])
            self.assertEqual(after["weeks"][1]["values"]["dividends"], "3200.0000")
            data, _, _ = block.build_preview_workbook(selection, expected_source_digest=after["source_digest"])
            book = partner.load_workbook(BytesIO(data))
            row = next(row for row in book.worksheets[0].values if row[1] == "Налог")
            self.assertEqual(row[:4], (None, "Налог", 28562.04, 16000))


if __name__ == "__main__":
    unittest.main()
