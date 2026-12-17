"""Offline read of a previous Ready. Golden digests come from git archive 2656505c."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import day_buyer_table_smoke as table
from apps.day_buyer_table_smoke import DAY, DISCOUNT, LEFT, RIGHT, TOTAL, output, read_plan, sources
from packages.application.sheet_vitrina_v1_authenticated_buyer import discount_windows


# Receipt, presentations, raw rows and dated roster read back from the old
# SQLite. Keep the test independent of checkout history and local databases.
PRIOR = {
    "idle": "f52e12187223bf72628b8f9d60714103529b6192084769ace94c901fba10fbb3",
    "unknown": "32de82deedca9671c2a9107d4803c113a8baf850a29f4854356eed224ec0f58a",
    "observed_idle": "475d1aa89d451dec986e2bf1dc2435164a4db4dc6b7237c5e6675bccd7adabdd",
}


def fingerprint(ready):
    parts = [output(ready)[sources.BUYER], ready.metadata["server_cell_presentation"],
             ready.sheets[0].rows, ready.metadata["sku_catalog_scopes"]["day_scopes"][DAY]]
    return sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def scope(ready):
    data = ready.metadata
    row = table.SimpleNamespace(row_id=TOTAL, presentation_by_date=data["server_cell_presentation"].get(TOTAL, {}))
    return discount_windows([row], [DAY], data["sku_catalog_scopes"], data["day_sources_v1"])[DAY]


class PriorReady(TestCase):
    @classmethod
    def setUpClass(cls):
        table.DiscountTable.setUpClass()
        cls.addClassCleanup(table.DiscountTable.doClassCleanups)
        cls.reader = table.DiscountTable()

    def prior(self, activity="idle"):
        plan = self.reader.materialize(activity, previous=True)
        buyer = output(plan)[sources.BUYER]
        del buyer["projection_binding"]
        for row in buyer["facts"].values():
            del row[DISCOUNT]["fresh_in_slot"]
        sources._seal(buyer)
        with patch.object(sources, "buyer_selection", sources.seller_selection):
            ready = read_plan(plan)
        self.assertEqual(fingerprint(ready), PRIOR[activity])
        return ready

    def test_previous_store_and_group_means_are_read_without_requalification(self):
        for case in PRIOR:
            with self.subTest(case=case):
                current, fresh = self.reader.delivery(self.reader.materialize(case))
                previous = self.prior(case)
                self.assertEqual(len(scope(current).members), {"idle": 66, "unknown": 72, "observed_idle": 65}[case])
                with patch.object(self.reader.runtime, "load_sheet_vitrina_ready_snapshot", return_value=previous), \
                        patch.object(sources, "buyer_selection", side_effect=AssertionError("requalified")):
                    _, rows = self.reader.read_stored()
                self.assertEqual(fingerprint(previous), PRIOR[case])
                expected = ([(TOTAL, .145757, 66, 0), (LEFT, .145757, 66, 0)] if case == "observed_idle" else
                            [(TOTAL, .145757, 72, 6), (LEFT, .14357112121212123, 36, 3), (RIGHT, .1479428787878788, 36, 3)])
                for rid, number, count, missing in expected:
                    packed, by_day = self.reader.wire[rid]
                    self.assertEqual(rows[rid].values_by_date[DAY], number)
                    self.assertEqual((packed["value"], packed["missing_sku_count"]), (number, missing))
                    self.assertEqual(packed["completeness_state"], "partial" if missing else "complete")
                    self.assertEqual(by_day[DAY]["requested_count"], count)
                    self.assertEqual(by_day[DAY]["daily_covered_count"], count - missing)
                if case == "observed_idle":
                    self.assertNotEqual(fresh[TOTAL].values_by_date[DAY], .145757)  # Published zero still counts.

    def test_previous_context_and_calculation_must_agree_with_sealed_facts(self):
        self.reader.delivery(self.reader.materialize())
        original = self.prior("observed_idle")
        for field in ("profile_reference", "auth_run_reference", "observation_version", "input_versions"):
            with self.subTest(field=field):
                ready = deepcopy(original)
                buyer = output(ready)[sources.BUYER]
                if field in ("profile_reference", "auth_run_reference"):
                    for by_date in ready.metadata["server_cell_presentation"].values():
                        if "source_provenance" in by_date.get(DAY, {}):
                            by_date[DAY]["source_provenance"][field] = "changed"
                elif field == "observation_version":
                    buyer[field] = "sha256:" + "a" * 64
                else:
                    buyer["calculations"][LEFT][field]["scope_version"] = "other"
                sources._seal(buyer)
                with patch.object(self.reader.runtime, "load_sheet_vitrina_ready_snapshot", return_value=ready):
                    self.reader.read_stored()
                for key in (TOTAL, LEFT):
                    packed = self.reader.wire[key][0]
                    self.assertEqual((packed["value"], packed["completeness_state"]), ("", "unknown_scope"))

    def test_incomplete_or_mixed_proofs_do_not_select_the_previous_contract(self):
        for activity in ("idle", "unknown"):
            previous = self.prior(activity)
            current = read_plan(self.reader.materialize(activity))
            # Unknown activity has identical membership under both contracts.
            for before, other in ((previous, current), (current, previous)):
                for change in ("signature", "scope", "missing_total", "mixed", "lost_fact", "version",
                               "observation", "wrong_members", "missing_key", "empty_key", "clock"):
                    with self.subTest(activity=activity, previous=before is previous, change=change):
                        plan = deepcopy(before)
                        buyer = output(plan)[sources.BUYER]
                        cells = plan.metadata["server_cell_presentation"]
                        cell = cells[TOTAL][DAY]
                        if change == "signature":
                            buyer["version"] = "broken"
                        elif change == "scope":
                            del cell["metric_scope_evidence" if before is previous else "scope_version"]
                        elif change == "missing_total":
                            del cells[TOTAL]
                        elif change == "mixed":
                            cells[TOTAL] = other.metadata["server_cell_presentation"][TOTAL]
                        elif change == "lost_fact":
                            del buyer["facts"]["1"]
                        elif change == "version":
                            buyer["catalog_version"] = "other"
                        elif change == "observation":
                            cell["source_provenance"]["metric_observations"][0]["observation_reference"] = "other:1"
                        elif change == "wrong_members":
                            buyer["buyer_applicable_nm_ids"].pop()
                        elif change == "missing_key":
                            if before is previous:
                                del cell["metric_scope_evidence"]["missing_scope"]
                            else:
                                del buyer["projection_binding"]
                        elif change == "empty_key":
                            buyer["projection_binding"] = {}
                        else:
                            cell["source_provenance"]["publication_cutoff_at"] = "another slot"
                        if change != "signature":
                            sources._seal(buyer)
                        self.assertIsNone(scope(plan))


if __name__ == "__main__":
    main()
