"""Offline acceptance of the ordinary reader, cycle writer and two readbacks."""
from datetime import datetime
from pathlib import Path
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import business_data_cycle_owned_integration_smoke as owned
from apps import day_publication_smoke as flow
from apps import day_source_reader_smoke as registry
from apps.day_publication_inputs_smoke import CalculationParametersBlock, ProxyV4ParametersBlock
from packages.business_time import business_date_iso
from packages.application import day_publication, day_source_reader, registry_upload_db_backed_runtime as db
from packages.application.day_publication_inputs import DayPublicationInputs
from packages.application.vitrina_day_indicator import read_indicator

DAY = "2026-04-19"


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return owned.fixture.NOW.astimezone(tz)


def connect(entry):
    # Preserve the isolated source adapters and the real Ready/History writer.
    # Build the very same publication dependencies as the HTTP service.
    runtime = entry.runtime
    if not getattr(entry.case, "dated_impressions", False):
        flow.dated_impressions(entry.case)
    CalculationParametersBlock(runtime=runtime)
    ProxyV4ParametersBlock(runtime=runtime)
    repo = registry.ChangeRegistryRepository(runtime.runtime_dir)
    repo.initialize_schema()
    nm = entry.case.nm_ids[0]
    registry.ReaderTests.fact(type("Facts", (), {"repo": repo})(), "cycle-change",
                              at=DAY + "T17:05:00Z", nm=nm)
    actual = owned.Entry(runtime_dir=runtime.runtime_dir, runtime=runtime, now_factory=entry.now_factory)
    entry.day_publication_inputs = actual.day_publication_inputs
    entry.day_publication_recovery = actual.day_publication_recovery
    return nm


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, SELLER_PORTAL_CANONICAL_SUPPLIER_ID=registry.SELLER,
            CHANGE_REGISTRY_ACCOUNT_SCOPE=registry.SUPPORTED_ACCOUNT_SCOPE))
        self.enterContext(patch.object(db, "datetime", Clock))
        self.enterContext(patch("packages.business_time.current_business_date_iso",
            side_effect=lambda now=None: business_date_iso(now or owned.fixture.NOW)))
        # Observe SQL calls without substituting the reader or its facts.
        self.reads = self.enterContext(patch.object(day_source_reader, "_transitions",
            wraps=day_source_reader._transitions))

    def check(self, entry, nm, receipt):
        rt = entry.runtime
        self.assertIs(rt.day_source_reader, day_source_reader.read_day_evidence)
        self.assertIsInstance(entry.day_publication_inputs, DayPublicationInputs)
        self.assertIsNone(entry.day_publication_recovery)
        self.assertEqual(tuple(s['stage'] for s in receipt['stages']), owned.STAGES)
        self.assertTrue(all(s['status'] in ('complete', 'degraded') for s in receipt['stages']),
                        [(s['stage'], s['status']) for s in receipt['stages']])
        plan = rt.load_sheet_vitrina_ready_snapshot(as_of_date=DAY)
        data = plan.metadata["day_sources_v1"][DAY]
        proof = plan.metadata["metric_completeness_by_date"][DAY]
        print('ACCEPTANCE', receipt['status'], [(s['stage'], s['status']) for s in receipt['stages']],
              'reader', self.reads.call_count, 'sources', sorted(data),
              'publication', str(receipt.get('day_publication'))[:510], flush=True)
        self.assertGreaterEqual(self.reads.call_count, 2)
        self.assertEqual(datetime.fromisoformat(data["ads_bids"]["changed_at"][str(nm)]),
                         datetime.fromisoformat(DAY + "T17:05:00+00:00"))
        self.assertEqual(proof["catalog_version"], plan.metadata["sku_catalog_scopes"]["catalog_version"])
        self.assertTrue(receipt['final_versions']['history_day_binding'])
        for part in day_publication.PARTS:
            row = day_publication.committed_result(rt, DAY, part)
            self.assertIsNotNone(row, receipt['day_publication'])
            self.assertEqual(plan.metadata["day_publication"]["parts"][part], row['revision'])
            self.assertEqual(receipt["day_publication"][part]["revision"], row["revision"])
            # This source fixture intentionally lacks multiple required reports.
            self.assertIsNone(row['confirmation'])
        self.assertNotEqual(read_indicator(rt.runtime_dir)["main"]["color"], "green")

    def test_live_sql_receipt_and_incomplete_day(self):
        case = flow.wiring.WiringTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        entry = flow.DeliveryEntry(case.case)
        nm = connect(entry)
        result = case.execute(entry)
        self.check(entry, nm, result)

    @unittest.skipUnless(sys.platform == 'linux', 'native child requires /proc')
    def test_owned_child_publication_with_default_reader(self):
        case = owned.OwnedCycleIntegration()
        self.addCleanup(case.doCleanups)
        captured = []

        class WithDefaults(owned.OwnedEntry):
            def __init__(self, fixture):
                super().__init__(fixture)
                captured.append((self, connect(self)))

        receipt = case.manual_dispatch(WithDefaults)
        self.check(*captured[0], receipt)


if __name__ == '__main__':
    unittest.main()
