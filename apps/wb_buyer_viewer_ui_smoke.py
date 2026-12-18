"""Browser fixture for the in-site buyer login dialog, without WB traffic."""

from __future__ import annotations

from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import threading
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.sheet_vitrina_v1_settings_sources_sessions_browser_smoke import _launch_chromium, _sources_payload  # noqa: E402
from packages.adapters.registry_upload_http_entrypoint import (  # noqa: E402
    DEFAULT_SETTINGS_UI_PATH, DEFAULT_SOURCES_SESSIONS_PATH,
    DEFAULT_WB_BUYER_RECOVERY_START_PATH, DEFAULT_WB_BUYER_RECOVERY_STATUS_PATH,
    DEFAULT_WB_BUYER_RECOVERY_STOP_PATH, DEFAULT_WB_BUYER_VIEWER_PREFIX,
    DEFAULT_WB_BUYER_RECOVERY_FINISH_PATH, DEFAULT_WB_BUYER_SESSION_CHECK_PATH,
    _render_sheet_vitrina_settings_ui,
)


class Fixture:
    def __init__(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.status = "idle"
        self.price_ok = False
        self.price_checked = False
        self.fail_price_once = False
        self.viewer_reads = 0
        self.run_number = 0
        self.start_requests = 0
        self.finish_requests = 0
        self.fail_start_response_once = False
        self.run_id = "buyer-recovery-20260927T120000Z-00000000"
        self.last_stop_run_id = ""
        self.hold_sources_once = False
        self.sources_entered = threading.Event()
        self.sources_release = threading.Event()
        self.hold_start_once = False
        self.start_entered = threading.Event()
        self.start_release = threading.Event()
        self.server = ThreadingHTTPServer(("127.0.0.1", port), self.handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def handler(self):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                fixture.respond(self, "GET")

            def do_POST(self):  # noqa: N802
                size = int(self.headers.get("Content-Length") or 0)
                self.body = self.rfile.read(size) if size else b""
                fixture.respond(self, "POST")

            def log_message(self, *_args):
                return

        return Handler

    def respond(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        parsed = urlsplit(handler.path)
        now = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        content_type = "application/json; charset=utf-8"
        if parsed.path == DEFAULT_SETTINGS_UI_PATH:
            body = _render_sheet_vitrina_settings_ui().encode()
            content_type = "text/html; charset=utf-8"
        elif parsed.path == DEFAULT_WB_BUYER_VIEWER_PREFIX + "vnc.html":
            self.viewer_reads += 1
            body = b'<html><body style="font:24px sans-serif;background:#fff;color:#222;padding:50px">Local viewer fixture: real WB page appears here on the server.</body></html>'
            content_type = "text/html; charset=utf-8"
        else:
            if method == "POST" and parsed.path == DEFAULT_WB_BUYER_RECOVERY_START_PATH:
                self.start_requests += 1
                if handler.headers.get("X-WB-Buyer-Viewer-CSRF") != "1":
                    raise AssertionError("buyer start missed CSRF marker")
                if self.hold_start_once:
                    self.hold_start_once = False
                    self.start_entered.set()
                    self.start_release.wait(timeout=5)
                if self.status not in {"awaiting_human", "validating_session"}:
                    self.run_number += 1
                    self.run_id = f"buyer-recovery-20260927T120000Z-{self.run_number:08x}"
                    self.status = "awaiting_human"
            elif method == "POST" and parsed.path == DEFAULT_WB_BUYER_RECOVERY_STOP_PATH:
                self.last_stop_run_id = str(json.loads(handler.body.decode()).get("run_id") or "") if getattr(handler, "body", None) else ""
                if self.last_stop_run_id and self.last_stop_run_id != self.run_id:
                    raise AssertionError("UI cancelled a stale buyer run")
                self.status = "stopped"
            elif method == "POST" and parsed.path == DEFAULT_WB_BUYER_RECOVERY_FINISH_PATH:
                assert handler.headers.get("X-WB-Buyer-Viewer-CSRF") == "1"
                assert json.loads(handler.body.decode()).get("run_id") == self.run_id
                self.finish_requests += 1
                self.status = "validating_session"
                threading.Timer(0.5, lambda: setattr(self, "status", "completed")).start()
            if parsed.path == DEFAULT_SOURCES_SESSIONS_PATH:
                payload = _sources_payload(now)
                confirmed = self.status in {"completed", "not_needed"}
                payload["bots"]["buyer"].update(access="valid" if confirmed else "login_required",
                                                needs_login=not confirmed, login_resolved=confirmed)
                payload["wb_buyer"]["authorization"] = self.recovery(now)
                payload["wb_buyer"]["capability"] = {
                    "status": "observed" if self.price_ok else "price_unavailable" if self.price_checked else "not_checked",
                    "valid": False,
                    "session_valid": False,
                    "account_confirmed": False,
                    "authenticated_buyer_price": 999 if self.status == "awaiting_human" else 386 if self.price_ok else None,
                    "wallet_price": 139 if self.price_ok else None,
                    "nonwallet_price": 144 if self.price_ok else None,
                    "checked_at": now,
                }
                if self.hold_sources_once:
                    self.hold_sources_once = False
                    self.sources_entered.set()
                    self.sources_release.wait(timeout=15)
            elif parsed.path in {DEFAULT_WB_BUYER_RECOVERY_START_PATH, DEFAULT_WB_BUYER_RECOVERY_STATUS_PATH, DEFAULT_WB_BUYER_RECOVERY_STOP_PATH}:
                payload = self.recovery(now)
            elif parsed.path == DEFAULT_WB_BUYER_RECOVERY_FINISH_PATH:
                payload = self.recovery(now)
            elif parsed.path == DEFAULT_WB_BUYER_SESSION_CHECK_PATH:
                self.price_checked = True
                self.price_ok = not self.fail_price_once
                self.fail_price_once = False
                payload = {"status": "authenticated_surface", "capability_status": "observed" if self.price_ok else "price_unavailable", "capability_valid": False,
                           "price": {"wallet_price": 139 if self.price_ok else None, "nonwallet_price": 144 if self.price_ok else None, "authenticated_buyer_price": None}}
            else:
                payload = {"items": [], "groups": [], "documents": [], "rows": [], "available_sections": [], "status": "ready"}
            body = json.dumps(payload, ensure_ascii=False).encode()
        response_status = 200
        if method == "POST" and parsed.path == DEFAULT_WB_BUYER_RECOVERY_START_PATH and self.fail_start_response_once:
            self.fail_start_response_once = False
            response_status = 504
            content_type = "text/html; charset=utf-8"
            body = b"<html>gateway timeout upstream details</html>"
        handler.send_response(response_status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def recovery(self, now: str) -> dict[str, object]:
        running = self.status in {"awaiting_human", "validating_session"}
        return {
            "run_id": self.run_id,
            "status": self.status, "running": running, "run_is_final": self.status in {"completed", "stopped"},
            "viewer_available": running,
            "human_action": "Войдите в Wildberries и нажмите «Я вошёл»." if self.status == "awaiting_human" else "",
            "login_confirmed": self.status == "completed",
            "session": {"status": "authenticated_surface" if self.status == "completed" else "missing", "valid": False, "account_confirmed": False, "login_confirmed": self.status == "completed", "checked_at": now},
            "price": {"status": "not_checked"},
        }

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def main() -> None:
    output = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/wbc0081-buyer-ui")
    output.mkdir(parents=True, exist_ok=True)
    with Fixture() as fixture, sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(8000)
        page.goto(fixture.base + DEFAULT_SETTINGS_UI_PATH + "#sources-sessions")
        action = page.locator("#buyerAction")
        badge = page.locator("#buyerSourceBadge")
        frame = page.locator("#buyerViewerFrame")
        dialog = page.locator("#buyerViewerDialog")
        action.click()
        frame.wait_for()
        run_id = fixture.run_id
        page.reload()
        action.click()
        frame.wait_for()
        assert fixture.run_id == run_id and run_id in frame.get_attribute("src")
        page.keyboard.press("Escape")
        dialog.wait_for(state="hidden")
        assert fixture.status == "stopped" and not badge.is_visible()
        action.click()
        frame.wait_for()
        assert run_id != fixture.run_id
        fixture.status = "validating_session"
        frame.wait_for(state="hidden")
        assert dialog.is_visible() and not badge.is_visible()
        fixture.status = "completed"
        badge.wait_for()
        assert not dialog.is_visible()
        fixture.status = "idle"
        page.reload()
        action.wait_for()
        action.click()
        frame.wait_for()
        fixture.status = "timeout"
        dialog.wait_for(state="hidden")
        action.wait_for()
        assert not badge.is_visible()
        fixture.hold_start_once = True
        action.click()
        assert fixture.start_entered.wait(timeout=3)
        page.locator("#buyerViewerCancel").click()
        fixture.start_release.set()
        dialog.wait_for(state="hidden")
        assert fixture.last_stop_run_id == fixture.run_id
        fixture.fail_start_response_once = True
        starts = fixture.start_requests
        action.click()
        frame.wait_for()
        assert fixture.start_requests == starts + 1
        page.keyboard.press("Escape")
        dialog.wait_for(state="hidden")
        assert not fixture.price_checked and not fixture.finish_requests
        fixture.hold_sources_once = True
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        assert fixture.sources_entered.wait(timeout=3)
        action.click()
        frame.wait_for()
        fixture.sources_release.set()
        assert dialog.is_visible() and fixture.run_id in frame.get_attribute("src")
        page.locator("#buyerViewerCancel").click()
        dialog.wait_for(state="hidden")
        assert not errors, errors
        browser.close()
    print("Automatic login, same-run rejoin, cancel and timeout: OK")


if __name__ == "__main__":
    main()
