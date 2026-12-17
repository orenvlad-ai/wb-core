"""Dated funnel CTR from the same SKU operands as both displayed group sums."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, main

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.sheet_vitrina_v1_web_vitrina_funnel_metrics_smoke import BUNDLE_FIXTURE, RegistryUploadDbBackedRuntime
from apps.web_vitrina_group_blocks_smoke import ConfigV2Item, include_group_rows, row, window_read_context
from packages.application.sheet_vitrina_v1_web_vitrina import _effective_web_vitrina_metrics


DAY, NEXT = "2026-12-16", "2026-12-17"
OPEN, VIEW = "open_card_count", "view_count"
KEYS = ("total_" + OPEN, "total_" + VIEW, "ctr")


class GroupCTR(TestCase):
    @classmethod
    def setUpClass(cls):
        directory = cls.enterClassContext(TemporaryDirectory())
        cls.runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(directory))
        cls.runtime.ingest_bundle(json.loads(BUNDLE_FIXTURE.read_text()), activated_at="2026-04-21T08:00:00Z")
        state = cls.runtime.load_current_state()
        cls.metrics = {m.metric_key: m for m in _effective_web_vitrina_metrics(state.metrics_v2)}
        cls.formulas = {f.formula_id: f for f in state.formulas_v2}

    def project(self, inputs, group_by_day, cohort, *, proof=None, mode="unified"):
        days = list(inputs)
        groups = sorted({g for dated in group_by_day.values() for g in dated.values()})
        ids = sorted({n for dated in group_by_day.values() for n in dated})
        config = [ConfigV2Item(n, True, str(n), "current", n) for n in ids]
        scopes = dict(mode=mode, working_metrics_by_date={d: True for d in days},
            group_membership_by_date={d: {str(n): g for n, g in mapping.items()} for d, mapping in group_by_day.items()},
            day_scopes={d: dict(business_date=d, applicable_nm_ids=cohort[d]) for d in days})
        rows = [row("TOTAL", k, values={d: 111 for d in days}) for k in KEYS]
        for n in ids:
            for i, k in enumerate((OPEN, VIEW)):
                data = {d: inputs[d][n][i] for d in days}
                info = {d: dict(source_as_of_date=d) for d in days}
                if proof and n == 2 and k == OPEN:
                    info[DAY].update(proof)
                rows.append(row("SKU", k, n, data, info))
        with window_read_context(self.runtime.db_path, runtime_dir=self.runtime.runtime_dir):
            result = include_group_rows(rows, groups=[dict(group_key=k, label=k) for k in groups],
                config=config, metrics=self.metrics, formulas=self.formulas, dates=days, runtime=self.runtime,
                today=NEXT, parameters3=lambda _: None, parameters4=lambda _: None, catalog_scopes=scopes)
        self.assertEqual(result[:len(rows)], rows)
        return {r.row_id: r for r in result[len(rows):]}

    def test_displayed_group_inputs_and_no_pair(self):
        # Audit group aggregates plus synthetic out-of-scope rows reproducing the old ratios.
        examples = {"anti_spy": ((5081, 97971), (26, 122)), "clean": ((6443, 133587), (8, 51)),
                    "matte": ((4165, 49393), (27, 121)), "other": ((None, None), (32, 323)),
                    "no_frame_anti_spy": ((1026, 15648), (0, 0)), "no_frame_clean": ((1560, 34278), (0, 0)),
                    "no_frame_matte": ((959, 10501), (0, 0))}
        data, mapping, active = {}, {}, []
        for i, (name, (pair, extra)) in enumerate(examples.items(), 1):
            data[i], data[i+10] = pair, extra
            mapping[i] = mapping[i+10] = name
            if pair[0] is not None:
                active.append(i)
        self.assertEqual(tuple(sum(data[n][i] for n in active) for i in range(2)), (19234, 341378))
        for mode in ("unified", "shadow"):
            rows = self.project({DAY: data}, {DAY: mapping}, {DAY: active}, mode=mode)
            for name, (pair, _) in examples.items():
                with self.subTest(name=name, mode=mode):
                    parts = [rows["GROUP:"+name+"|"+k] for k in KEYS]
                    a, b, ratio = [r.values_by_date[DAY] for r in parts]
                    self.assertEqual((a, b), pair if pair[0] is not None else ("", ""))
                    self.assertEqual(ratio, a / b if b else "")
                    self.assertEqual(len({tuple(r.presentation_by_date[DAY]["calculation_scope"]) for r in parts}), 1)

    def test_membership_switch_period_and_denominator(self):
        inputs = {DAY: {1: (1, 2), 2: (0, 8), 3: (90, 100)},
                  NEXT: {1: (2, 5), 2: (70, 80), 3: (30, 120)}}
        membership = {DAY: {1: "a", 2: "a", 3: "b"}, NEXT: {1: "b", 2: "a", 3: "a"}}
        cohort = {DAY: [1, 2], NEXT: [1, 3]}
        period = self.project(inputs, membership, cohort)
        for date, expected in ((DAY, (1, 10)), (NEXT, (30, 120))):
            single = self.project({date: inputs[date]}, {date: membership[date]}, {date: cohort[date]})
            keys = ["GROUP:a|"+k for k in KEYS]
            values = tuple(period[k].values_by_date[date] for k in keys)
            self.assertEqual(values, (*expected, expected[0]/expected[1]))
            self.assertEqual(values, tuple(single[k].values_by_date[date] for k in keys))
        def total(k):
            return sum(period["GROUP:a|"+k].values_by_date.values())
        self.assertEqual(total(KEYS[0])/total(KEYS[1]), 31/130)

    def test_incompatible_inputs_cannot_shrink_the_ratio_silently(self):
        def project(pair, proof=None, cohort=(1, 2)):
            return self.project({DAY: {1: (10, 80), 2: pair}}, {DAY: {1: "a", 2: "a"}},
                                {DAY: cohort}, proof=proof)["GROUP:a|ctr"]
        for pair in ((10, None), (None, 20), (-1, 20), (1, -1)):
            with self.subTest(pair=pair):
                self.assertEqual(project(pair).values_by_date[DAY], "")
        for mismatch in (dict(source_as_of_date=NEXT), dict(funnel_pair={"display": False}),
                         dict(funnel_pair={"display": True, "views": 999})):
            with self.subTest(mismatch=mismatch):
                self.assertEqual(project((1, 5), mismatch).values_by_date[DAY], "")
        self.assertEqual(project((1, 5), cohort=None).values_by_date[DAY], "")
        absent = project((None, None))
        self.assertEqual(absent.values_by_date[DAY], 10/80)
        self.assertEqual(absent.presentation_by_date[DAY]["missing_sku_count"], 1)
        zero = project((12, 0), cohort=[2])
        self.assertEqual(zero.values_by_date[DAY], "")
        self.assertEqual(zero.presentation_by_date[DAY]["quality_state"], "undefined")
        self.assertEqual(project((0, 5), cohort=[2]).values_by_date[DAY], 0)
        self.assertEqual(project((12, 5), cohort=[2]).values_by_date[DAY], 12/5)


if __name__ == "__main__":
    main()
