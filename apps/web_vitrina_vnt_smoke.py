"""VNT on an isolated finished edition with synthetic WB responses and a real local UI."""
from copy import deepcopy
from datetime import datetime
from pathlib import Path
import sys
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.web_vitrina_history_http_smoke import (
    LocalWebVitrinaFixtureServer, _build, _dense, _read, _store_state,
)
from packages.adapters.wb_campaign_details import CampaignDetailsError
from packages.adapters.web_vitrina_vnt_ads import COUNT, V3, FULLSTATS, campaign_window, observe, windows
from packages.application.business_data_procedure_admission import initialize_admission, MaintenanceAdmissionBlocked
from packages.application.metric_directory_catalog import catalog
from packages.application.web_vitrina_history_store import HistoryStore, import_finished_table
from packages.application.web_vitrina_vnt import ADS, SEARCH, VntProjection, _cell, manifest, read_day
from packages.application.web_vitrina_vnt_worker import VntWorker, advertising_rates, search_rates

DAY = "2026-04-20"
SKU = "210183919"
WORKER = "packages.application.web_vitrina_vnt_worker."


def rejects(call, expected=ValueError):
    try:
        call()
    except expected:
        return
    raise AssertionError("accepted invalid observation")


class Reader:
    def __init__(self):
        self.calls = []
        self.rows = [dict(date=DAY, advertId=11, nmId=int(SKU), placement="search",
                          conversionType="direct", orders=138, views=3119)]
        for change in (dict(placement="recommendations", views=2), dict(conversionType="multicard"),
                       dict(conversionType="associated")):
            self.rows.append({**self.rows[0], **change})

    def get(self, path, **args):
        self.calls.append(path)
        if path == COUNT:
            return {"all": 2, "adverts": [{"type": 9, "status": 9, "count": 2,
                    "advert_list": [{"advertId": 11}, {"advertId": 12}]}]}
        if path == V3:
            assert args["advertIds"] == "11,12"
            return {"adverts": [{"advertId": key, "status": 9, "settings": {"paymentType": model},
                                 "timestamps": {"created": "2026-02-01T23:00:00Z"}}
                                for key, model in ((11, "cpm"), (12, "cpc"))]}
        assert path == FULLSTATS and args["advertIds"] == "11"
        return {"rows": deepcopy(self.rows)}


def sources():
    reader = Reader()
    roster = campaign_window(reader.get)
    assert roster[11] == ("cpm", "2026-02-02", None)
    assert observe(reader.get, roster, DAY, DAY) == {DAY: {SKU: {"11": [138, 3119]}}}
    rejects(lambda: campaign_window(lambda path, **kw: {"all": 1, "adverts": []}), CampaignDetailsError)
    for change in ({}, {"advertId": 12}, {"date": "2026-04-21"}, {"orders": -1}, {"views": True}):
        reader.rows.append({**reader.rows[0], **change})
        rejects(lambda: observe(reader.get, roster, DAY, DAY))
        reader.rows.pop()
    rejects(lambda: observe(reader.get, {11: (None, "", None)}, DAY, DAY))
    rejects(lambda: observe(reader.get, roster, "2026-03-01", DAY))
    assert list(windows(["2026-03-01", "2026-03-02", DAY])) == [(DAY, DAY), ("2026-03-01", "2026-03-02")]
    groups = {"1": "group:a", "2": "group:a"}
    stats = {"1": {"10": [1, 10], "11": [2, 20]}, "2": {"9": [0, 70]}, "3": {"9": [999, 1000]}}
    rates = advertising_rates(stats, groups)
    assert rates["GROUP:a"] == rates["TOTAL"] == [3, 100, 30, True]
    assert rates["SKU:2"][2] == 0 and "SKU:3" not in rates
    record = {"groups": groups}
    VntWorker.attach(record, stats, 1, "a")
    VntWorker.attach(record, {"1": {"10": [1, 9], "11": [4, 40]}}, 2, "b")
    assert record[ADS]["TOTAL"][:2] == [5, 120] and "GROUP:a" in record["retained"]
    cells = {}
    for scope, pair in (("SKU:1", (3, 30)), ("SKU:2", (0, 70)), ("TOTAL", (3, 100)), ("GROUP:a", (3, 100))):
        for key, value in zip(("orders_current", "views_current"), pair):
            name = scope + ("|" if scope.startswith("SKU") else "|total_") + key
            cells[name] = [value] + [""] * 11
    assert search_rates(cells, {}, groups)["TOTAL"] == [3, 100, 30, False]
    assert "TOTAL" not in search_rates(cells, {"SKU:1|orders_current": "stale"}, groups)
    cells["SKU:2|views_current"][0] = 0
    zero = search_rates(cells, {}, groups)
    assert zero["SKU:2"][2] is None and "TOTAL" not in zero
    cell = _cell({SEARCH: zero}, SEARCH, "SKU:2")
    assert (cell[0], cell[8], cell[11]) == (None, "undefined", "complete")
    del cells["SKU:1|orders_current"]
    assert "SKU:1" not in search_rates(cells, {}, groups)


def fixture(server):
    table = _build(server, DAY, DAY, compact=True)["table_surface"]
    rows = []
    for kind in ("total", "group", "sku"):
        for key, number in (("views_current", 200), ("orders_current", 10), ("ads_orders", 777)):
            seed = "total" if kind == "total" else "sku"
            row = deepcopy(next(r for r in table["rows"] if r["row_kind"] == seed))
            cells = {table["columns"][v[0]]["id"]: v for v in row["values"]}
            scope = {"total": "TOTAL", "group": "GROUP:Clean", "sku": "SKU:" + SKU}[kind]
            if kind != "sku":
                key = "total_" + key
            row.update(row_kind=kind, row_id=scope + "|" + key)
            row["filter_tokens"].update(row_kind=[kind], metric_key=[key], scope_kind=[kind.upper()])
            if kind == "group":
                for name, value in (("scope_kind", "GROUP"), ("scope_key", scope), ("scope_label", "Clean")):
                    cells[name][1:3] = [value, value]
                cells["nm_id"][1:3] = [None, "—"]
                row["filter_tokens"]["nm_id"] = []
            order = len(rows) + 1
            cells["row_order"][1:3] = [order, str(order)]
            cells["metric_key"][1:3] = [key, key]
            cells["metric_label"][1:3] = [key, key]
            cells["date:" + DAY][1:] = [number, str(number), "number", "number_default", "renderer:number:number_default"]
            rows.append(row)
    return {**table, "rows": rows}


def browser_check(base, revision):
    from playwright.sync_api import sync_playwright
    from apps.sheet_vitrina_v1_settings_sources_sessions_browser_smoke import _launch_chromium
    with sync_playwright() as pw:
        # The first PR still uses the check map from its base, before our
        # explicit browser prerequisite is available to the selector.
        browser = _launch_chromium(pw)
        page = browser.new_page()
        errors, requests = [], []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("request", lambda req: requests.append(parse_qs(urlsplit(req.url).query))
                if "history_snapshot=1" in req.url else None)
        page.goto(base + "/sheet-vitrina-v1/vitrina?history_mode=explicit&date_from=" + DAY + "&date_to=" + DAY)
        page.wait_for_selector("[data-history-summary-load-ms]")
        total = page.locator('[data-table-body] tr[data-row-kind="total"]')
        keys = total.evaluate_all("rows => rows.map(r => r.querySelector('[data-metric-key]').dataset.metricKey)")
        for anchor, key in (("total_orders_current", SEARCH), ("total_ads_orders", ADS)):
            assert keys[keys.index(anchor)+1] == "total_" + key, keys
        page.locator("[data-filters-toggle]").click()
        for block in ("totals", "skus"):
            page.locator('[data-block-kind="' + block + '"][data-block-group="group:Clean"]').check()
        page.locator("[data-filters-apply]").click()
        for kind in ("total", "group", "sku"):
            rows = page.locator('[data-table-body] tr[data-row-kind="' + kind + '"]')
            for label, number in (("ВНТ общий", "50,0"), ("ВНТ рекламный", "44,2")):
                cell = rows.filter(has_text=label)
                cell.first.wait_for()
                assert cell.count() == 1 and number in cell.inner_text(), cell.all_inner_texts()
        assert all(q.get("vnt_revision") == [revision] for q in requests if q["scope"] != ["catalog"])
        assert not errors, errors
        browser.close()


def main():
    sources()
    server = LocalWebVitrinaFixtureServer(with_ready_snapshot=True, ready_days=3, history_snapshot=True)
    with server as base:
        store = HistoryStore(server.history_snapshot_store)
        edition = import_finished_table(store, fixture(server), accepted_ready={DAY: True})["edition_id"]
        before = _store_state(store)
        init = dict(date_from=DAY, date_to=DAY, edition_id=edition)
        worker = VntWorker(store.root, store.root.parent)
        initialize_admission(worker.runtime)
        worker.reader = Reader()
        with patch(WORKER + "business_write_is_blocked", return_value=True):
            rejects(worker.tick, MaintenanceAdmissionBlocked)
        assert not worker.root.exists() and not worker.reader.calls
        with patch(WORKER + "datetime") as clock:
            clock.now.return_value = datetime(2026, 4, 21)
            worker.tick()
            worker.tick()
        assert worker.reader.calls == [COUNT, V3, FULLSTATS]
        revision, keys = manifest(worker.root)
        record = read_day(worker.root, keys[DAY])
        assert record[SEARCH]["TOTAL"][2] == 50 and round(record[ADS]["TOTAL"][2], 1) == 44.2
        rid = "TOTAL|total_search_vnt"
        assert VntProjection(store.root).cells(DAY, "wrong", record["catalog"], [rid])[rid][0] is None
        assert _read(base, scope="total", vnt_revision="../bad", **init)[0] != 200
        for kind in ("total", "group", "sku"):
            for offset in (2, 4):
                status, data = _read(base, scope=kind, limit=1, offset=offset, vnt_revision=revision, **init)
                assert status == 200 and data["history_snapshot"]["total_rows"] == 5, data
                table = data["table_surface"]
                row, = _dense(table["rows"], table["columns"])
                assert row["row_id"].partition("|")[2].removeprefix("total_") == (SEARCH if offset == 2 else ADS)
                assert row["values"]["date:" + DAY]["display_text"] == ("50,0" if offset == 2 else "44,2")
        directory = [r for r in catalog(server.entrypoint.runtime, store.root) if "_vnt" in r["id"]]
        assert {r["name"] for r in directory} == {"ВНТ общий", "ВНТ рекламный"}
        assert all(r["policy"]["role"] == "reference" for r in directory)
        browser_check(base, revision)
        worker.reader.rows = []
        with patch(WORKER + "datetime") as clock, patch(WORKER + "REFRESH", 0):
            clock.now.return_value = datetime(2026, 4, 21)
            worker.tick()
        latest, current = manifest(worker.root)
        assert latest != revision and manifest(worker.root, revision)[1] == keys
        retained = read_day(worker.root, current[DAY])
        assert retained[ADS] == record[ADS] and "TOTAL" in retained["retained"]
        with patch(WORKER + "DAY_LIMIT", 4), patch(WORKER + "REFRESH", 0), patch(WORKER + "datetime") as clock:
            clock.now.return_value = datetime(2026, 4, 21)
            rejects(worker.tick)
        assert manifest(worker.root)[0] == latest
        assert _store_state(store) == before
    print("VNT filters, weighted totals, roster, immutable history, pages, settings and browser OK")


if __name__ == "__main__":
    main()
