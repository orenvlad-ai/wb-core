"""Browser smoke for separate V3/V4 calculation-parameters Settings blocks."""

from __future__ import annotations

from contextlib import AbstractContextManager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import threading
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.adapters.registry_upload_http_entrypoint import (  # noqa: E402
    DEFAULT_CALCULATION_PARAMETERS_PATH,
    DEFAULT_MANAGEMENT_TAX_PATH,
    DEFAULT_PROXY_V4_PARAMETERS_PATH,
    DEFAULT_SETTINGS_UI_PATH,
    _render_sheet_vitrina_settings_ui,
)


class _Server(AbstractContextManager):
    def __init__(self) -> None:
        self.bodies: list[tuple[str, dict[str, object]]] = []
        self.saved = False
        self.hold_calendar = threading.Event()
        self.hold_calendar.set()
        self.server = ThreadingHTTPServer(("127.0.0.1", _free_port()), self._handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address
        return f"http://{host}:{port}"

    def _handler(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                owner._respond(self, "GET", {})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                owner._respond(self, "POST", payload)

            def log_message(self, *_args: object) -> None:
                return

        return Handler

    def _respond(self, handler: BaseHTTPRequestHandler, method: str, body: dict[str, object]) -> None:
        path = urlparse(handler.path).path
        if path == DEFAULT_SETTINGS_UI_PATH:
            raw = _render_sheet_vitrina_settings_ui().encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Content-Length", str(len(raw)))
            handler.end_headers()
            handler.wfile.write(raw)
            return
        if method == "POST":
            self.bodies.append((path, body))
        if path == DEFAULT_CALCULATION_PARAMETERS_PATH:
            payload = _v3_payload()
        elif path == DEFAULT_MANAGEMENT_TAX_PATH:
            self.hold_calendar.wait(timeout=12)
            current = {"effective_from": "2026-01-01", "rate_pct": "6.00"}
            future = {"effective_from": "2027-01-01", "rate_pct": "7.25"}
            if method == "POST":
                self.saved = True
                payload = {"status": "ok", "acceptance": {"operation_id": body["_operator_request_id"],
                    "domain": "management_tax", "document_kind": "management_tax",
                    "accepted_at": "2026-08-09T08:00:00Z", "durable_saved": True, "state": "completed",
                    "physical_applied": False, "primary_effect": "source_saved"}}
            else:
                payload = {"business_date": "2026-08-09", "next_date": "2026-08-10",
                           "revision": 2 if self.saved else 1, "current": current,
                           "rates": [current, future] if self.saved else [current]}
        elif path == DEFAULT_PROXY_V4_PARAMETERS_PATH:
            payload = _v4_payload(saved=False)
        else:
            payload = {
                "items": [],
                "groups": [],
                "documents": [],
                "rows": [],
                "available_sections": [],
                "status": "ready",
            }
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    def __enter__(self) -> "_Server":
        self.thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _v3_payload() -> dict[str, object]:
    parameters = {
        "buyout_rate": "0.91",
        "tax_rate": "0.06",
        "wb_agent_and_other_rate": "0.38",
        "acquiring_rate": "0",
        "wb_logistics_rate": "0",
        "wb_storage_rate": "0",
        "penalties_adjustments_rate": "0",
        "other_expense_rate": "0",
        "included_expense_rate_pct": "44",
        "retained_share_pct": "56",
        "buyout_rate_pct": "91",
    }
    return {
        "status": "ready",
        "business_date": "2026-08-09",
        "current": {
            "version_id": "calculation_parameters_proxy_v1_20260701",
            "effective_date": "2026-07-01",
            "parameters": parameters,
            "created_by": "fixture",
            "created_at": "2026-07-01T00:00:00Z",
        },
        "history": [],
        "reference": {
            "status": "partial",
            "status_message": "Расчёт по 2 из 3 подтверждённых недель: 2026-07-20 — 2026-07-26; 2026-07-27 — 2026-08-02. Недоступная неделя остаётся «—».",
            "weeks": [
                {"week_start": "2026-07-20", "week_end": "2026-07-26", "status": "ready"},
                {"week_start": "2026-07-27", "week_end": "2026-08-02", "status": "ready"},
                {"week_start": "2026-08-03", "week_end": "2026-08-09", "status": "missing"},
            ],
            "missing_weeks": [
                {"week_start": "2026-08-03", "week_end": "2026-08-09"}
            ],
            "rows": [
                {
                    "key": "agent_remuneration",
                    "label": "Агентское вознаграждение WB",
                    "group": "Удержания WB",
                    "source_fields": ["agent_remuneration", "commission"],
                    "source_mode": "first_available",
                    "sign_rule": "canonical signed expense",
                    "denominator": "net_revenue",
                    "aggregation_rule": "SUM(amount) / SUM(net_revenue)",
                    "weekly_rate_pct": ["10", "20", None],
                    "weekly_amount_rub": ["100", "200", None],
                    "weighted_average_pct": "15",
                    "coverage_text": "расчёт по 2 из 3 подтверждённых недель",
                    "contributing_week_ranges": [
                        ["2026-07-20", "2026-07-26"],
                        ["2026-07-27", "2026-08-02"],
                    ],
                    "proxy_treatment": "V4 automatic source",
                    "note": "Missing is excluded, never zero.",
                }
            ],
            "buyout_percent": {
                "label": "Расчётный выкуп (подтверждённый)",
                "status": "partial",
                "status_message": "Расчёт по 2 из 3 подтверждённых недель; последняя неделя остаётся «—».",
                "weighted_average_pct": "92.5",
                "date_from": "2026-07-20",
                "date_to": "2026-08-09",
                "trusted_cutoff": "2026-08-04",
                "business_timezone": "Asia/Yekaterinburg",
                "aggregation_rule": "SUM(buyoutPercent * orderCount) / SUM(orderCount)",
                "weeks": [
                    {"week_start": "2026-07-20", "week_end": "2026-07-26", "status": "ready", "weighted_average_pct": "90"},
                    {"week_start": "2026-07-27", "week_end": "2026-08-02", "status": "ready", "weighted_average_pct": "95"},
                    {"week_start": "2026-08-03", "week_end": "2026-08-09", "status": "immature", "weighted_average_pct": None},
                ],
            },
        },
    }


def _v4_payload(*, saved: bool) -> dict[str, object]:
    tax = "0.07" if saved else "0.06"
    version = "proxy_v4_v5_20260809" if saved else "proxy_v4_v4_20260809"
    parameters = {
        "buyout_rate": "0.9622",
        "tax_rate": tax,
        "agent_remuneration_rate": "0.121",
        "acquiring_rate": "0.018",
        "wb_logistics_rate": "0.031",
        "wb_storage_rate": "0.006",
        "penalties_adjustments_rate": "0.004",
        "other_expense_rate": "0.011",
        "included_expense_rate_pct": "25.1" if saved else "24.1",
        "retained_share_pct": "74.9" if saved else "75.9",
        "buyout_rate_pct": "96.22",
        "tax_rate_pct": "7" if saved else "6",
        "source_window_from": "2026-07-27",
        "source_window_to": "2026-08-02",
        "source_week_ranges": [
            ["2026-07-27", "2026-08-02"],
        ],
        "source_slot_from": "2026-07-13",
        "source_slot_to": "2026-08-02",
        "buyout_order_count_weight": "21000",
        "finance_net_revenue_weight": "1000000",
        "coverage_text": "последняя подтверждённая неделя: 2026-07-27 — 2026-08-02",
        "source_selection_mode": "latest_confirmed_week",
        "source_window_fingerprint": "sha256:latest-week",
    }
    current = {
        "version_id": version,
        "effective_date": "2026-08-09" if saved else "2026-08-08",
        "version_kind": "operator_tax" if saved else "automatic_latest_week",
        "created_at": "2026-08-09T08:00:00Z" if saved else "2026-08-08T00:00:00Z",
        "parameters": parameters,
    }
    return {
        "status": "ready",
        "status_message": "Действует последняя подтверждённая immutable V4 version.",
        "fixed_boundary": "2026-08-01",
        "current": current,
        "history": [current],
        "formula_input_policy": "latest_confirmed_common_week",
        "latest_confirmed_week": {
            "source_window_from": "2026-07-27",
            "source_window_to": "2026-08-02",
            "source_week_ranges": [
                ["2026-07-27", "2026-08-02"],
            ],
            "common_ready_week_ranges": [
                ["2026-07-20", "2026-07-26"],
                ["2026-07-27", "2026-08-02"],
            ],
            "coverage_text": "последняя подтверждённая неделя: 2026-07-27 — 2026-08-02; общих READY COMPLETE недель: 2 из 3",
            "source_window_fingerprint": "sha256:latest-week",
            "blockers": [
                "2026-08-03..2026-08-09 excluded (Buyout=immature, Finance=missing)."
            ],
            "status": "ready",
        },
    }


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def main() -> None:
    with _Server() as server, TemporaryDirectory(prefix="proxy-v4-settings-browser-") as temp_dir:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 1200})
            page_errors: list[str] = []
            console_errors: list[str] = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on(
                "console",
                lambda message: console_errors.append(message.text)
                if message.type == "error"
                else None,
            )
            server.hold_calendar.clear()
            response = page.goto(
                server.base_url + DEFAULT_SETTINGS_UI_PATH + "#user-directory",
                wait_until="domcontentloaded",
            )
            if response is None or response.status != 200:
                raise AssertionError("Settings V4 page did not return HTTP 200")
            page.wait_for_function("() => document.querySelector('#calculationEffectiveDate').value !== ''", timeout=8000)
            assert page.locator("#calculationEffectiveDate").input_value() == "2026-08-09"
            server.hold_calendar.set()
            page.wait_for_function("() => document.documentElement.dataset.settingsReady === 'true'")
            page.wait_for_function("() => document.querySelector('#proxyV4TaxRate')?.value === '6'")
            panel = page.locator('[data-settings-group-panel="user-directory"]')
            assert panel.locator('[data-formula-panel="v3"]').is_hidden()
            panel.locator('[data-formula="v3"]').click()
            assert 'Прибыль и маржинальность · V3' in panel.inner_text()
            panel.locator('[data-formula="v4"]').click()
            panel.locator('[data-wb-reference] summary').click()
            panel.locator('[data-formula-panel="v4"] summary').click()
            text = panel.inner_text()
            for token in (
                "Прибыль и маржинальность · V4",
                "Агентское вознаграждение WB",
                "2026-07-20 — 2026-07-26",
                "Действует последняя подтверждённая immutable V4 version.",
                "Данные за 1–3 недели в таблице выше даны для справки.",
                "Ставка налога задаётся на вкладке «Налоги».",
                "последняя подтверждённая неделя: 2026-07-27 — 2026-08-02",
                "source mode: latest_confirmed_week",
                "latest candidate: последняя подтверждённая неделя: 2026-07-27 — 2026-08-02",
                "candidate fingerprint: sha256:latest-week",
                "2026-08-03..2026-08-09 excluded",
            ):
                if token not in text:
                    raise AssertionError(f"Settings V4 visible token missing: {token}")
            if page.locator("#proxyV4ParametersForm input[type=date]").count():
                raise AssertionError("V4 UI must not expose a manual effective date")
            if not page.locator('[data-proxy-v4-rate="buyout_rate"]').is_disabled() and page.locator('[data-proxy-v4-rate="buyout_rate"]').get_attribute("readonly") is None:
                raise AssertionError("V4 automatic fields must be read-only")
            if page.locator("#calculationEffectiveDate").count() != 1:
                raise AssertionError("V3 manual effective-date/history behavior must remain present")
            buyout_cells = page.locator(
                '[data-calculation-reference-key="buyout_percent_confirmed"] td'
            ).all_inner_texts()
            finance_cells = page.locator(
                '[data-calculation-reference-key="agent_remuneration"] td'
            ).all_inner_texts()
            if buyout_cells[-2:] != ["—", "92,5%"]:
                raise AssertionError(f"missing latest Buyout cell/combined fallback drifted: {buyout_cells}")
            if finance_cells[-2:] != ["—", "15%"]:
                raise AssertionError(f"missing latest Finance cell/combined fallback drifted: {finance_cells}")

            assert page.locator("#calculationEffectiveDate").input_value() == "2026-08-09"
            assert not page.locator("#proxyV4TaxRate").is_editable()
            assert page.locator('[data-calculation-rate="tax_rate"]').get_attribute("readonly") is not None
            page.locator('[data-formula="tax"]').click()
            page.locator("#taxAdd").click()
            assert page.locator("#taxStart").input_value() == "2027-01-01"
            page.locator("#taxPercent").fill("7,25")
            page.locator("#taxSave").click()
            page.wait_for_selector('#policyAcceptance .ff-operation-check')
            page.wait_for_selector('#taxHistory .is-upcoming')
            assert "7,25%" in page.locator("#taxHistory .is-upcoming").inner_text()
            assert "6%" in page.locator("#taxHistory .is-current").inner_text()
            assert len(server.bodies) == 1
            path, body = server.bodies[0]
            assert path == DEFAULT_MANAGEMENT_TAX_PATH
            assert body.pop("_operator_request_id").startswith("oppolicy_")
            assert body == {"rate_pct": "7.25", "effective_from": "2027-01-01", "base_revision": 1}
            page.screenshot(path=str(Path(temp_dir) / "proxy-v4-settings.png"), full_page=True)
            if page_errors or console_errors:
                raise AssertionError(f"browser errors: page={page_errors} console={console_errors}")
            browser.close()
    print("proxy_v4_settings_v3_v4_blocks: ok")
    print("shared_management_tax_future_effective_date: ok")
    print("proxy_v4_settings_rates_source_status_no_errors: ok")


if __name__ == "__main__":
    main()
