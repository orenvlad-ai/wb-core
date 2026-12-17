"""Browser fixture for the Seller Portal login dialog, without WB traffic."""

from __future__ import annotations

from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import threading
from urllib.parse import parse_qs, urlsplit
from urllib import request as urllib_request

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.sheet_vitrina_v1_settings_sources_sessions_browser_smoke import _sources_payload  # noqa: E402
from packages.adapters.registry_upload_http_entrypoint import (  # noqa: E402
    DEFAULT_SETTINGS_UI_PATH, DEFAULT_SOURCES_SESSIONS_PATH,
    DEFAULT_SELLER_PORTAL_RECOVERY_START_PATH, DEFAULT_SELLER_PORTAL_RECOVERY_STATUS_PATH,
    DEFAULT_SELLER_PORTAL_RECOVERY_STOP_PATH, DEFAULT_SELLER_PORTAL_RECOVERY_FINISH_PATH,
    DEFAULT_SELLER_PORTAL_VIEWER_PREFIX, _render_sheet_vitrina_settings_ui,
)


class Fixture:
    def __init__(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.status = "idle"
        self.run_number = 0
        self.run_id = ""
        self.request_id = ""
        self.cancel_intents: set[str] = set()
        self.starts = 0
        self.finishes = 0
        self.stops: list[str] = []
        self.viewer_reads = 0
        self.fail_verification_once = False
        self.not_needed_next = False
        self.block_start_response = False
        self.start_published = threading.Event()
        self.stop_received = threading.Event()
        self.release_start = threading.Event()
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

    def recovery(self) -> dict:
        return {
            "run_id": self.run_id, "status": self.status, "run_status": self.status,
            "request_id": self.request_id,
            "running": self.status in {"starting", "awaiting_login", "validating_session"},
            "run_is_final": self.status in {"completed", "not_needed", "stopped", "error"},
            "organization_confirmed": self.status in {"not_needed", "completed"},
            "viewer_owned": self.status in {"starting", "awaiting_login", "validating_session"},
            "viewer_available": self.status == "awaiting_login",
            "summary": "Вход проверяется" if self.status == "validating_session" else "",
        }

    def respond(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        path = urlsplit(handler.path).path
        content_type = "application/json; charset=utf-8"
        if path == DEFAULT_SETTINGS_UI_PATH:
            body = _render_sheet_vitrina_settings_ui().encode()
            content_type = "text/html; charset=utf-8"
        elif path == DEFAULT_SELLER_PORTAL_VIEWER_PREFIX + "vnc.html":
            self.viewer_reads += 1
            body = b'<html><body style="font:24px sans-serif;background:#fff;color:#222;padding:50px">Local Seller Portal viewer fixture. No Wildberries account is connected.</body></html>'
            content_type = "text/html; charset=utf-8"
        else:
            if method == "POST" and path == DEFAULT_SELLER_PORTAL_RECOVERY_START_PATH:
                assert handler.headers.get("X-Seller-Viewer-CSRF") == "1"
                request_id = str(json.loads(handler.body.decode()).get("request_id") or "")
                assert len(request_id) == 32
                self.starts += 1
                if request_id in self.cancel_intents:
                    self.cancel_intents.remove(request_id)
                    self.status = "stopped"
                elif self.status not in {"starting", "awaiting_login", "validating_session"}:
                    self.run_number += 1
                    self.run_id = f"seller-recovery-20261003T090000Z-{self.run_number:08x}"
                    self.request_id = request_id
                    if self.not_needed_next:
                        self.status = "not_needed"
                        self.not_needed_next = False
                    else:
                        self.status = "starting"
                        if not self.block_start_response:
                            threading.Timer(0.35, lambda: setattr(self, "status", "awaiting_login") if self.status == "starting" else None).start()
                if self.block_start_response:
                    self.start_published.set()
                    assert self.release_start.wait(timeout=5), "fixture start was never released"
                    if self.status == "starting":
                        self.status = "awaiting_login"
            elif method == "POST" and path == DEFAULT_SELLER_PORTAL_RECOVERY_FINISH_PATH:
                assert handler.headers.get("X-Seller-Viewer-CSRF") == "1"
                assert json.loads(handler.body.decode()).get("run_id") == self.run_id
                self.finishes += 1
                self.status = "validating_session"
                if self.fail_verification_once:
                    self.fail_verification_once = False
                    threading.Timer(0.5, lambda: setattr(self, "status", "awaiting_login")).start()
                else:
                    threading.Timer(0.5, lambda: setattr(self, "status", "completed")).start()
            elif method == "POST" and path == DEFAULT_SELLER_PORTAL_RECOVERY_STOP_PATH:
                assert handler.headers.get("X-Seller-Viewer-CSRF") == "1"
                stop_payload = json.loads(handler.body.decode())
                requested = str(stop_payload.get("run_id") or "")
                requested_id = str(stop_payload.get("request_id") or "")
                if requested_id and requested_id != self.request_id:
                    self.cancel_intents.add(requested_id)
                    payload = {"run_id": "", "run_status": "stopped", "status": "stopped", "running": False,
                               "run_failure_code": "cancel_pending_start"}
                    body = json.dumps(payload, ensure_ascii=False).encode()
                    handler.send_response(200)
                    handler.send_header("Content-Type", content_type)
                    handler.send_header("Content-Length", str(len(body)))
                    handler.end_headers()
                    handler.wfile.write(body)
                    return
                assert requested == self.run_id or requested_id == self.request_id, "UI cancelled a stale run"
                if self.block_start_response:
                    self.stop_received.set()
                    assert self.release_start.wait(timeout=5), "fixture stop was never released"
                self.stops.append(requested)
                self.status = "stopped"

            if path == DEFAULT_SOURCES_SESSIONS_PATH:
                now = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                payload = _sources_payload(now)
                confirmed = self.status in {"completed", "not_needed"}
                payload["bots"]["seller"].update(access="valid" if confirmed else "login_required",
                                                 needs_login=not confirmed, login_resolved=confirmed)
                payload["seller_portal"]["authorization"] = {
                    **payload["seller_portal"]["authorization"], **self.recovery(),
                    "session_status": "session_valid_canonical" if self.status in {"idle", "not_needed", "completed"} else "session_invalid",
                    "organization_confirmed": self.status in {"idle", "not_needed", "completed"},
                }
            elif path in {
                DEFAULT_SELLER_PORTAL_RECOVERY_START_PATH, DEFAULT_SELLER_PORTAL_RECOVERY_STATUS_PATH,
                DEFAULT_SELLER_PORTAL_RECOVERY_STOP_PATH, DEFAULT_SELLER_PORTAL_RECOVERY_FINISH_PATH,
            }:
                payload = self.recovery()
            else:
                payload = {"status": "ready", "items": [], "groups": [], "rows": []}
            body = json.dumps(payload, ensure_ascii=False).encode()
        handler.send_response(200)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def main() -> None:
    if "--serve" in sys.argv[1:]:
        with Fixture() as fixture:
            print(f"Seller fixture preview: {fixture.base}{DEFAULT_SETTINGS_UI_PATH}#sources-sessions", flush=True)
            try:
                threading.Event().wait()
            except KeyboardInterrupt:
                pass
        return
    output = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/wbc0126-seller-ui")
    output.mkdir(parents=True, exist_ok=True)
    with Fixture() as fixture, sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(8000)
        page.goto(fixture.base + DEFAULT_SETTINGS_UI_PATH + "#sources-sessions")
        action = page.locator("#sellerAction")
        badge = page.locator("#sellerSourceBadge")
        frame = page.locator("#sellerViewerFrame")
        dialog = page.locator("#sellerViewerDialog")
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
        fixture.block_start_response = True
        action.click()
        assert fixture.start_published.wait(timeout=3)
        page.locator("#sellerViewerCancel").click()
        assert fixture.stop_received.wait(timeout=3)
        fixture.release_start.set()
        dialog.wait_for(state="hidden")
        fixture.block_start_response = False
        assert fixture.status == "stopped"
        fixture.not_needed_next = True
        action.click()
        badge.wait_for()
        assert fixture.status == "not_needed" and fixture.finishes == 0
        assert not errors, errors
        browser.close()
    print("Automatic login, same-run rejoin, cancel and timeout: OK")


if __name__ == "__main__":
    main()
