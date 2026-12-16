"""Check same-day sales weights across full, bounded, grouped and repaired views."""
from dataclasses import replace
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.sheet_vitrina_v1_web_vitrina_browser_smoke import LocalWebVitrinaFixtureServer, _build_plan
from apps.web_vitrina_source_history_repair_smoke import fixture, observations, DAYS
from packages.application.web_vitrina_history_compiler import NativeDatedCompiler
from packages.application.web_vitrina_source_history_repair import project_day
from packages.application.web_vitrina_weighted_position import WEIGHTED, MEAN, position_for_day, include_weighted_positions
from packages.application.web_vitrina_window_read_context import window_read_context
from packages.application.sheet_vitrina_v1_web_vitrina import SheetVitrinaV1WebVitrinaBlock
from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item
from packages.contracts.web_vitrina_contract import WebVitrinaContractRow

DAY = "2026-04-20"
PREV = "2026-04-19"


def search_plan(**kwargs):
    plan = _build_plan(**kwargs)
    sheet = plan.sheets[0]
    a, b = kwargs["first_nm_id"], kwargs["second_nm_id"]
    rows = sheet.rows + [
        ["Итого", "TOTAL|avg_position_avg", 13],
        ["А", f"SKU:{a}|position_avg", 8], ["Б", f"SKU:{b}|position_avg", 18],
        ["А", f"SKU:{a}|orders_current", 1], ["Б", f"SKU:{b}|orders_current", 90],
    ]
    return replace(plan, sheets=[replace(sheet, rows=rows, row_count=len(rows),
                                          write_rect=f"A1:C{len(rows)+1}"), *plan.sheets[1:]])


def check_membership():
    config = [ConfigV2Item(n, True, str(n), "a" if n < 3 else "b", n) for n in (1, 2, 3)]
    def row(scope, metric, value, nm=None):
        return WebVitrinaContractRow(scope+"|"+metric, 1, scope.split(":")[0], scope, scope, metric, metric,
                                      "", "Поиск", scope[6:] if scope.startswith("GROUP:") else None,
                                      nm, "number", {DAY: value, PREV: value})
    rows = [row(s, MEAN, 17) for s in ("TOTAL", "GROUP:a", "GROUP:b")]
    for n, pos, weight in ((1, 10, 3), (2, 30, 1), (3, 20, 6)):
        rows.extend((row(f"SKU:{n}", "position_avg", pos, n), row(f"SKU:{n}", "orderCount", weight, n)))
    scopes = {"mode": "unified", "group_membership_by_date": {
        DAY: {"1": "a", "2": "a", "3": "b"}, PREV: {"1": "a", "2": "b"}}}
    def project():
        return {r.scope_key: r for r in include_weighted_positions(
            rows, dates=[DAY, PREV], config=config, catalog_scopes=scopes) if r.metric_key == WEIGHTED}
    observed = project()
    assert set(observed) == {"TOTAL", "GROUP:a", "GROUP:b"}
    assert observed["TOTAL"].values_by_date == {DAY: 18, PREV: 15}
    assert observed["GROUP:a"].values_by_date == {DAY: 15, PREV: 10}
    assert observed["GROUP:b"].values_by_date == {DAY: 20, PREV: 30}
    assert rows[0].values_by_date[DAY] == 17
    rows[0].presentation_by_date[DAY] = {"metric_scope_evidence": {
        "operand_date": DAY, "applicable_scope": ["SKU:1", "SKU:3"]}}
    narrowed = project()
    assert narrowed["TOTAL"].values_by_date[DAY] == 16.666667
    assert narrowed["GROUP:a"].values_by_date[DAY] == 10
    assert narrowed["GROUP:b"].values_by_date[DAY] == 20
    assert narrowed["GROUP:a"].values_by_date[PREV] == 10
    del scopes["group_membership_by_date"][PREV]
    unknown = project()["GROUP:b"]
    assert unknown.values_by_date[PREV] == "" and unknown.presentation_by_date[PREV]["missing_sku_count"] is None


def check_pairs():
    def calculate(pairs):
        return position_for_day(DAY, range(len(pairs)),
            lambda n, key: (pairs[n][int(key == "position_avg")], {}))
    value, info = calculate([(2, 0), (1, 9), (0, None), (10, None), (None, 50), (None, None)])
    assert value == 9 and info["missing_sku_count"] == 4 and info["quality_state"] == "partial"
    assert calculate([(0, None), (0, 20)])[0] == ""
    assert calculate([(0, None), (0, 20)])[1]["quality_state"] == "undefined"
    assert calculate([(float("nan"), 3), (True, 5), (-1, 4), (1.5, 3), (1, -1)])[0] == ""
    assert position_for_day(DAY, [1], lambda n,k: (8, {"state": "unavailable"}))[0] == ""
    assert calculate([(1, 0)])[0] == "" and calculate([(1, 0)])[1]["missing_sku_count"] == 1


def check_native():
    server = LocalWebVitrinaFixtureServer(with_ready_snapshot=True, ready_days=1)
    with patch("apps.sheet_vitrina_v1_web_vitrina_browser_smoke._build_plan", search_plan), server:
        runtime = server.entrypoint.runtime
        server.entrypoint.supplier_shipments_block.bootstrap_nomenclature_from_config()
        from packages.application.nomenclature_activation_intents import drain_nomenclature_activation_intents
        drain_nomenclature_activation_intents(runtime, raise_errors=True)
        with window_read_context(runtime.db_path, runtime_dir=runtime.runtime_dir):
            block = SheetVitrinaV1WebVitrinaBlock(runtime=runtime, now_factory=lambda: server.now, group_blocks=True)
            args = dict(page_route="/", read_route="/read", date_from=DAY, date_to=DAY)
            full = {r.row_id: r for r in block.build(**args).rows}
            rid = "TOTAL|" + WEIGHTED
            assert full["TOTAL|" + MEAN].values_by_date[DAY] == 13
            assert full[rid].values_by_date[DAY] == 12.166667  # 7 and 5 orders, not search orders 1 and 90
            wanted = frozenset(k for k in full if k.endswith("|" + WEIGHTED))
            assert len(wanted) > 1 and not any(k.startswith("SKU:") for k in wanted)
            subset = block.build(**args, output_row_ids=wanted).rows
            assert {r.row_id: r.values_by_date for r in subset} == {k: full[k].values_by_date for k in wanted}
            compiler = NativeDatedCompiler(runtime, server.now, DAY, DAY, group_blocks=True)
            unit = compiler.compile(DAY)
            assert wanted <= set(unit["members"])
            for key in wanted:
                assert unit["cells"][key][0] == full[key].values_by_date[DAY]
                assert unit["cells"][key][12] == full[key].presentation_by_date[DAY]["missing_sku_count"]


def check_repair():
    with TemporaryDirectory() as folder:
        source, _, catalog, units, _ = fixture(Path(folder))
        day = DAYS[0]
        unit = units[day]
        for scope in ("TOTAL", "GROUP:clean"):
            unit["cells"][scope + "|" + WEIGHTED] = unit["cells"][scope + "|" + MEAN]
        for n in (100, 101):
            unit["cells"][f"SKU:{n}|orderCount"] = [2, "2", *unit["cells"][f"SKU:{n}|position_avg"][2:]]
        result = project_day(day, catalog, unit, observations(day), [100, 101], "fixture")
        for scope in ("TOTAL", "GROUP:clean"):
            cell = result[scope + "|" + WEIGHTED]
            assert cell[0] == 31 and cell[12] == 1

        from types import SimpleNamespace
        from apps.web_vitrina_dated_source_quality_smoke import payloads
        from packages.application.web_vitrina_dated_source_quality import retained_scope_reader, verified_source_quality
        report = observations(day)
        report[1]["items"].append(dict(report[1]["items"][0], nm_id=101, position_avg=9))
        accepted = payloads(day, report)
        runtime = SimpleNamespace(load_temporal_source_slot_snapshot=lambda **kw: (
            accepted[kw["source_key"]], "2026-11-12T08:01:00+00:00"))
        reference = retained_scope_reader(source, source.edition())(day)
        accepted_cells = {**unit["cells"], **project_day(day, catalog, unit, report, [100, 101], "fixture")}
        exact, _ = verified_source_quality(runtime, day, accepted_cells, reference)
        assert exact["TOTAL|" + WEIGHTED][11:13] == ["complete", 0]
        # Opposite errors leave the same numeric mean and must still invalidate coverage.
        accepted_cells["SKU:100|position_avg"][0] = 30
        accepted_cells["SKU:101|position_avg"][0] = 10
        revised, _ = verified_source_quality(runtime, day, accepted_cells, reference)
        for scope in ("TOTAL", "GROUP:clean"):
            cell = revised[scope + "|" + WEIGHTED]
            assert cell[0] == 20 and cell[8] == "partial" and cell[11:13] == ["unknown_scope", None]


if __name__ == "__main__":
    check_pairs()
    check_membership()
    check_repair()
    check_native()
    print("weighted search position: PASS")
