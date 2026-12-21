"""Local warehouse -> native dated compiler -> SQLite daystore -> browser."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.sheet_vitrina_v1_web_vitrina_browser_smoke import LocalWebVitrinaFixtureServer
from packages.application import sheet_vitrina_v1_inventory_history as history
from packages.application.fbs_snapshot_cost import fingerprint
from packages.application.inventory_planning_read_model import FORMULA_VERSION
from packages.application.inventory_quantity import CONTRACT, WB_KIND
from packages.application.official_wb_physical_read import read_official_wb_physical_snapshot
from packages.application.warehouse_functional import _hash, _json, _stable_id
from packages.application.web_vitrina_history_compiler import NativeDatedCompiler, digest
from packages.application.web_vitrina_history_http_read import read_history_page
from packages.application.web_vitrina_history_store import HistoryStore
from packages.application.web_vitrina_official_fbs import WB_TOTAL, add_official_wb_quantities, apply_current_official_fbs_estimate
from packages.application.web_vitrina_wb_districts import CONTRACT as DISTRICTS, add_wb_districts
from packages.application.web_vitrina_window_read_context import window_read_context
from packages.contracts.stocks_block import WB_DISTRICT_NAMES

OLD, DAY = "2026-04-19", "2026-04-20"
NOW = datetime(2026, 4, 21, 12, tzinfo=timezone.utc)
TOTAL = "TOTAL|total_" + WB_TOTAL
AGG = "GROUP:a|total_" + WB_TOTAL


def snapshot(conn, ids, raw, *, day, version, at):
    """Store canonical physical and transit quantities with independent raw evidence."""
    items = []
    for nm in ids:
        matching = [r for r in raw if r["nmId"] == nm]
        physical, outbound, inbound = (sum(r[k] for r in matching)
            for k in ("quantity", "inWayToClient", "inWayFromClient"))
        items.append(dict(nm_id=nm, quantity=physical, in_way_to_client=outbound,
                          in_way_from_client=inbound, wb_contour_quantity=physical + outbound + inbound))
    checksum = "sha256:" + _hash(sorted(raw, key=_json))
    mark = dict(snapshot_id="source-" + version, digest=checksum, fetched_at=at, raw_row_count=len(raw),
                requested_count=len(ids), pagination_complete=True)
    stored = _stable_id("wbsnapv", dict(version_id=version, source_snapshot_id=mark["snapshot_id"]))
    conn.execute("""INSERT INTO sheet_vitrina_v1_warehouse_functional_versions
        (version_id,cutover_id,version_kind,effective_at,status,plan_fingerprint,local_source_digest,
         source_watermarks_json,created_at,business_effective_date)
        VALUES (?, 'fixture', 'sync', ?, 'good', ?, ?, ?, ?, ?)""",
        (version, at, version, checksum, _json({"wb_snapshot": mark}), at, day))
    conn.execute("""INSERT INTO sheet_vitrina_v1_warehouse_wb_snapshots
        VALUES (?,?,?,?,?,1,1,'[0]',?,?,?,?,?)""",
        (stored, version, at, day, _json(ids), len(raw), checksum, _json(raw), _json(items), at))
    return stored


def seed(conn, ids):
    def item(nm, number, label, qty):
        return dict(nmId=nm, chrtId=nm + 1, warehouseId=number, warehouseName="Склад WB",
                    regionName=label, quantity=qty, inWayToClient=3, inWayFromClient=2)
    raw = [item(ids[0], -1000070 - index, label, qty) for index, (label, qty) in
           enumerate(zip(WB_DISTRICT_NAMES.values(), [1201, 2, 3, 4, 0, 6, 7, 8]))]
    raw += [item(ids[1], -1000070, "Центральный", 10),
            dict(item(ids[1], 777, "", 7), warehouseName="Минск", countryName="Беларусь")]
    for day, data, counts in ((OLD, [item(ids[0], -999999, "Россия", 4)], [4, 0]),
                              (DAY, raw, [1231, 17])):
        stamp = day + "T11:50:00Z"
        version = "bound-" + day
        snapshot(conn, ids, data, day=day, version=version, at=stamp)
        components = []
        for nm, count in [(None, sum(counts)), *zip(ids, counts)]:
            components.append(dict(scope_kind="SKU" if nm else "TOTAL", scope_key=f"SKU:{nm}" if nm else "TOTAL",
                nm_id=nm, component_kind="WB", component_id="WB", state="exact" if count else "exact_zero",
                quantity=count, source_revision=version, source_watermark=stamp,
                provenance=dict(contract=CONTRACT, semantic_kind=WB_KIND, business_date=day,
                                physical=count, source_refs=dict(roster_digest=fingerprint(sorted(ids))))))
        capture = history.append_inventory_history_capture(conn, business_date=day, capture_kind="historical_backfill",
            formula_version=CONTRACT, facility_roster=[], source_manifest={"contract": CONTRACT},
            components=components, captured_at=stamp)
        history.append_inventory_history_finalization(conn, business_date=day, capture_id=capture["capture_id"],
            finalization_identity=version, finalized_at=stamp, provenance={})
    # Same date/total, different distribution. Selecting the latest would be wrong.
    return snapshot(conn, ids, [item(ids[0], -1000071, "Приволжский", 1231),
        item(ids[1], -1000073, "Южный", 17)], day=DAY, version="later", at=DAY + "T14:00:00Z")


def check_official(conn, ids, stored, parent):
    wb = read_official_wb_physical_snapshot(conn, universe=ids, day=DAY, now=NOW, snapshot_id=stored)
    model = add_official_wb_quantities(dict(date=DAY, skus={nm: {} for nm in ids}, total={}, facilities=[]), wb)
    row, = apply_current_official_fbs_estimate([parent], estimate=model)
    def project(r):
        result, = add_wb_districts([r], conn=conn, planning={}, now=NOW)
        return result.presentation_by_date[DAY].get("source_provenance")
    assert project(row)[DISTRICTS]["districts"] == {"volga": 1231, "south": 17}
    assert not project(replace(row, values_by_date={DAY: 1249}))
    cell = row.presentation_by_date[DAY]
    preserved = dict(cell, source_provenance={"contract": "prior", "version": 5})
    assert project(replace(row, presentation_by_date={DAY: preserved})) == {
        "contract": "prior", "version": 5, DISTRICTS: project(row)[DISTRICTS]}
    for diff in (dict(date=OLD), dict(snapshot_id="other"), dict(source_digest="wrong"),
                 dict(version_id="wrong"), dict(observed_at=OLD + "T14:00:00Z")):
        changed = dict(cell, wb_source={**cell["wb_source"], **diff})
        assert not project(replace(row, presentation_by_date={DAY: changed}))
    planning = dict(snapshot_date=DAY, snapshot_id=stored, snapshot_digest=wb["source_digest"],
                    fetched_at=wb["observed_at"])
    for quality in (FORMULA_VERSION, "inventory_history_full"):
        current = replace(row, presentation_by_date={DAY: dict(source=FORMULA_VERSION, quality_state=quality)})
        result, = add_wb_districts([current], conn=conn, planning=planning, now=NOW)
        assert result.presentation_by_date[DAY].get("source_provenance") == (
            project(row) if quality == FORMULA_VERSION else None)


def build(server):
    runtime = server.entrypoint.runtime
    config = [replace(item, group="a") for item in runtime.load_current_state().config_v2 if item.enabled][:2]
    ids = [item.nm_id for item in config]
    with closing(sqlite3.connect(runtime.db_path)) as conn, conn:
        conn.row_factory = sqlite3.Row
        later = seed(conn, ids)
    groups = [dict(group_key="a", label="Тест", display_order=1, is_active=True)]
    with window_read_context(runtime.db_path, runtime_dir=runtime.runtime_dir) as context, \
            patch("packages.application.vitrina_catalog.reporting_groups", return_value=groups), \
            patch("packages.application.vitrina_catalog.reporting_config", return_value=(config, {"items": []})):
        compiler = NativeDatedCompiler(runtime, NOW, OLD, DAY, group_blocks=True)
        rows = compiler.block.build(page_route="/", read_route="/read", date_from=DAY, date_to=DAY).rows
        check_official(context.borrow(runtime.db_path), ids, later, next(r for r in rows if r.row_id == TOTAL))
        unit = compiler.compile(DAY)
        first = f"SKU:{ids[0]}|{WB_TOTAL}"
        second = f"SKU:{ids[1]}|{WB_TOTAL}"
        assert all(len(cell) == 16 for cell in unit["cells"].values())
        proof = unit["source_metric_provenance"]
        assert {rid for rid, item in proof.items() if DISTRICTS in item} == {TOTAL, AGG, first, second}
        total = proof[TOTAL][DISTRICTS]
        assert total == proof[AGG][DISTRICTS]
        assert total["total"] == unit["cells"][TOTAL][0] == 1248
        assert total["districts"] == {**dict(zip(WB_DISTRICT_NAMES, [1211, 2, 3, 4, 0, 6, 7, 8])), "other": 7}
        assert proof[second][DISTRICTS]["districts"] == {"central": 10, "other": 7}
        store = HistoryStore(server.history_snapshot_store)
        vector = dict(coverage="complete_frozen_native_v1", epoch="fixture", dates={d:digest(d) for d in (OLD, DAY)})
        stored = store.update(vector=vector, catalog=compiler.catalog, compile_day=compiler.compile, revalidate=lambda:vector)
        assert stored["status"] == "published"
    for kind, rid in (("total", TOTAL), ("group", AGG), ("sku", second)):
        payload = read_history_page(store, date_from=OLD, date_to=DAY, scope=kind, limit=512)
        row = next(r for r in payload["table_surface"]["rows"] if r["row_id"] == rid)
        assert row["source_provenance_by_date"] == {DAY: proof[rid]}
    return second


def browser_check(base, sku):
    from playwright.sync_api import sync_playwright
    from apps.sheet_vitrina_v1_settings_sources_sessions_browser_smoke import _launch_chromium
    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        page = browser.new_page(timezone_id="Asia/Tbilisi")
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(base + f"/sheet-vitrina-v1/vitrina?history_mode=explicit&date_from={OLD}&date_to={DAY}")
        button = lambda row: page.locator(f'[data-wb-district-toggle="{row}"]')
        def value(row, code, day=DAY):
            identity = row.replace("_total_qty_v1", "_district_qty_v1:") + code
            return page.locator(f'td[data-row-id="{identity}"][data-cell-date="{day}"]').inner_text()
        button(TOTAL).wait_for()
        assert button(TOTAL).get_attribute("aria-expanded") == "false"
        assert not page.locator('td[data-metric-key*="district_qty_v1:"]').count()
        button(TOTAL).click()
        assert button(TOTAL).get_attribute("aria-expanded") == "true"
        assert value(TOTAL, "central").replace("\xa0", "") == "1211"
        assert value(TOTAL, "north_caucasus") == "0" and value(TOTAL, "other") == "7"
        assert all(value(TOTAL, key, OLD) == "—" for key in WB_DISTRICT_NAMES)
        button(TOTAL).click()
        assert not page.locator('td[data-metric-key*="district_qty_v1:"]').count()
        button(TOTAL).click()
        page.locator("[data-filters-toggle]").click()
        for kind in ("totals", "skus"):
            page.locator(f'[data-block-kind="{kind}"][data-block-group="group:a"]').check()
        page.locator("[data-filters-apply]").click()
        button(AGG).click()
        assert value(AGG, "central").replace("\xa0", "") == "1211"
        assert value(TOTAL, "other") == "7"
        button(TOTAL).click()
        button(sku).click()
        assert value(sku, "central") == "10" and value(sku, "other") == "7" and value(sku, "volga") == "—"
        scroll = page.locator("[data-table-scroll]")
        scroll.evaluate("el => {el.style.width = '420px'; el.scrollLeft = 0;}")
        label = page.locator('td[data-metric-key$="district_qty_v1:central"][data-col-id="metric_label"]').last
        assert label.inner_text() == "Центральный ФО"
        assert label.evaluate("el => getComputedStyle(el).position") == "sticky"
        left = label.bounding_box()["x"]
        rows = page.locator("tr.metric-data-row")
        count = rows.count()
        assert page.locator("tr.wb-district-row").count() == 18
        for destination in ("el.scrollHeight", "0"):
            scroll.evaluate("el => {el.scrollLeft = el.scrollWidth; el.scrollTop = " + destination + ";}")
            page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
            assert scroll.evaluate("el => el.scrollLeft") > 0
            assert abs(left - label.bounding_box()["x"]) < 1 and rows.count() == count
            assert value(sku, "central") == "10" and value(AGG, "other") == "7"
        assert button(TOTAL).get_attribute("aria-expanded") == "false" and not errors
        browser.close()


if __name__ == "__main__":
    server = LocalWebVitrinaFixtureServer(with_ready_snapshot=True, ready_days=2, history_snapshot=True)
    with server as base_url:
        browser_check(base_url, build(server))
    print("web_vitrina_wb_districts_smoke: OK")
