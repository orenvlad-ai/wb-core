"""Main WebCore listener: independent reads, one writer, unchanged response."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch
from urllib.request import Request, urlopen
import gzip
import json
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.adapters import registry_upload_http_entrypoint as http
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
from packages.contracts.registry_upload_http_entrypoint import RegistryUploadHttpEntrypointConfig


def main():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        config = RegistryUploadHttpEntrypointConfig(
            host="127.0.0.1", port=0, runtime_dir=root, upload_path=http.DEFAULT_UPLOAD_PATH,
            sheet_plan_path=http.DEFAULT_SHEET_PLAN_PATH, sheet_refresh_path=http.DEFAULT_SHEET_REFRESH_PATH,
            sheet_status_path=http.DEFAULT_SHEET_STATUS_PATH, sheet_operator_ui_path=http.DEFAULT_SHEET_OPERATOR_UI_PATH)
        entry = RegistryUploadHttpEntrypoint(runtime_dir=root)
        server = http.build_registry_upload_http_server(config, entrypoint=entry, isolate_web_reads=True)
        base = "http://127.0.0.1:" + str(server.server_port)
        journal = "/v1/sheet-vitrina-v1/operations"
        notices = http.DEFAULT_FBO_NOTIFICATIONS_PATH
        weekly = http.DEFAULT_SHEET_WB_FINANCE_REPORT_PATH
        lock = server.request_lock
        serial = lock("POST", journal)
        recovery = http.DEFAULT_WAREHOUSES_RECOVERY_PATH
        for target in [journal, notices, weekly, recovery, http.DEFAULT_SHEET_WEB_VITRINA_READ_PATH+"?history_snapshot=1",
                       "/v1/business-data-cycle/dispatch", "/unknown"]:
            for method in ["POST", "DELETE", "PUT", "PATCH"]:
                assert lock(method, target) is serial
        assert lock("GET", "/v1/business-data-cycle/dispatch") is serial
        assert lock("GET", journal+"/detail") is serial
        assert lock("GET", journal+"?page=2") is lock("GET", journal)
        assert lock("GET", recovery) is lock("GET", recovery + "?view=full")
        assert lock("GET", recovery + "/other") is serial
        assert lock("GET", weekly) is lock("GET", http.DEFAULT_SHEET_WB_FINANCE_DAILY_PATH)
        assert len({serial, lock("GET", recovery), lock("GET", journal), lock("GET", notices), lock("GET", weekly),
                    lock("GET", http.DEFAULT_SHEET_WEB_VITRINA_READ_PATH+"?history_snapshot=1")}) == 6
        start, release, duplicated = Event(), Event(), Event()
        values = {"rows": ["проверка"] * 4000}

        def slow_report():
            if start.is_set():
                duplicated.set()
            start.set()
            assert release.wait(10)
            return values

        def query(path, accept="identity"):
            req = Request(base+path, headers={"Accept-Encoding": accept})
            with urlopen(req, timeout=12) as reply:
                raw = reply.read()
                assert int(reply.headers["Content-Length"]) == len(raw)
                if reply.headers["Content-Encoding"] == "gzip":
                    assert reply.headers["Vary"] == "Accept-Encoding" and len(raw) < 1000
                    raw = gzip.decompress(raw)
                return reply.headers.get("Content-Encoding"), json.loads(raw)

        actual_weekly = entry.handle_wb_finance_weekly_request
        entry.handle_wb_finance_weekly_request = slow_report
        entry.handle_fbo_notifications_request = lambda: {"items": []}
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(http, "_web_auth_config", return_value={"configured": True, "enabled": False}), ThreadPoolExecutor(5) as pool:
                first = pool.submit(query, weekly, "gzip")
                assert start.wait(5)
                try:
                    second = pool.submit(query, weekly, "gzip;q=0, *")
                    assert pool.submit(query, notices).result(3) == (None, {"items": []})
                    assert not duplicated.is_set() and not first.done()
                    with urlopen(base+"/sheet-vitrina-v1/operations", timeout=3) as response:
                        assert response.status == 200 and "Журнал операций" in response.read().decode()
                finally:
                    release.set()
                assert first.result() == ("gzip", values)
                assert second.result() == (None, values)
                assert duplicated.is_set()
            # Full checksum scans can take a minute on production backups.
            # Ordinary page loads must still run, and scans must not overlap.
            start.clear()
            release.clear()
            duplicated.clear()
            entry.handle_warehouse_recovery_status_request = slow_report
            with patch.object(http, "_web_auth_config", return_value={"configured": True, "enabled": False}), ThreadPoolExecutor(3) as pool:
                first = pool.submit(query, recovery)
                try:
                    assert start.wait(5)
                    second = pool.submit(query, recovery)
                    with urlopen(base+"/sheet-vitrina-v1/operations", timeout=3) as response:
                        assert response.status == 200 and "Журнал операций" in response.read().decode()
                    assert not duplicated.is_set() and not first.done()
                finally:
                    release.set()
                assert first.result()[1] == second.result()[1] == values
                assert duplicated.is_set()
            entry.handle_warehouse_detail_request = lambda key: {**values, "warehouse": key}
            with patch.object(http, "_web_auth_config", return_value={"configured": True, "enabled": False}):
                for key in ("china_to_ff", "ff_to_wb", "wb_acceptance_discrepancy"):
                    assert query(http.DEFAULT_WAREHOUSES_PREFIX + key, "gzip") == ("gzip", {**values, "warehouse": key})
            # Keep a cycle's in-flight cost pin untouched, even during schema
            # repair. A ready report can proceed while the serial lane is busy.
            from packages.application.report_read_sources import request_reader
            from packages.application.wb_finance_weekly import WbFinanceWeeklyBlock
            import sqlite3
            entry.handle_wb_finance_weekly_request = actual_weekly
            main = entry.wb_finance_weekly_block
            for block in [main, entry.wb_finance_daily_block, entry.partner_report_block]:
                assert request_reader(block) is not block
            marker = object()
            main._shared_cost_snapshot = main._shared_cost_base = marker
            repairing = Event()
            bootstrap = WbFinanceWeeklyBlock.ensure_schema
            def observed_repair(reader):
                assert reader is not main and serial.locked()
                repairing.set()
                return bootstrap(reader)
            with patch.object(http, "_web_auth_config", return_value={"configured": True, "enabled": False}), ThreadPoolExecutor(2) as pool:
                with serial:
                    assert pool.submit(query, weekly).result(5)[1]["weeks"] == []
                assert main._shared_cost_snapshot is main._shared_cost_base is marker
                with sqlite3.connect(main.db_path) as writer:
                    writer.execute("ALTER TABLE wb_finance_weekly_cost_coverage DROP COLUMN coverage_json")
                with patch.object(WbFinanceWeeklyBlock, "ensure_schema", observed_repair):
                    with serial:
                        repair = pool.submit(query, weekly)
                        assert not repairing.wait(0.25)
                    assert repair.result(6)[1]["weeks"] == [] and repairing.is_set()
                    assert main._shared_cost_snapshot is main._shared_cost_base is marker
            with patch.object(http, "_web_auth_config", return_value={"configured": True, "enabled": True}):
                from urllib.error import HTTPError
                try:
                    query(weekly)
                except HTTPError as error:
                    assert error.code == 401
                else:
                    raise AssertionError("authorization was not enforced")
        finally:
            release.set()
            server.shutdown()
            server.server_close()
            thread.join(3)
        print("OK: independent reads, sequential reports, serial mutation routes, auth, gzip parity, drain")


if __name__ == "__main__":
    main()
