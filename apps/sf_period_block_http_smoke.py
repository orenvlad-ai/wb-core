"""Exercise the official sf_period HTTP adapter on loopback, without WB credentials."""

from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sys
from threading import Thread
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.adapters.sf_period_block import HttpBackedSfPeriodSource
from packages.application.sf_period_block import SfPeriodBlock
from packages.contracts.sf_period_block import SfPeriodRequest


def main() -> None:
    request = SfPeriodRequest(snapshot_type="sf_period", snapshot_date="2026-04-05",
                              nm_ids=[210183919, 210184534])
    calls = []

    class Funnel(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append((self.path, self.headers.get("Authorization"),
                          json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            payload = {"data": {"products": [
                {"product": {"nmId": 210183919, "feedbackRating": 4.8}},
                {"product": {"nmId": 210184534, "feedbackRating": 0},
                 "statistic": {"selected": {"localizationPercent": ["invalid"]}}},
            ]}}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

    with HTTPServer(("127.0.0.1", 0), Funnel) as server, patch.dict(
        os.environ, {"SF_PERIOD_FIXTURE_TOKEN": "local-only", "no_proxy": "127.0.0.1"}
    ):
        source = HttpBackedSfPeriodSource(base_url=f"http://127.0.0.1:{server.server_port}",
                                          token_env_var="SF_PERIOD_FIXTURE_TOKEN", base_url_env_var="")
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = asdict(SfPeriodBlock(source).execute(request))["result"]
        finally:
            server.shutdown()
            thread.join()

    assert calls == [("/api/analytics/v3/sales-funnel/products", "local-only", {
        "selectedPeriod": {"start": request.snapshot_date, "end": request.snapshot_date},
        "nmIds": request.nm_ids, "limit": 2, "offset": 0,
    })]
    assert result["kind"] == "success" and result["snapshot_date"] == request.snapshot_date
    assert result["count"] == 2 and result["items"] == [
        {"nm_id": 210183919, "feedback_rating": 4.8},
        {"nm_id": 210184534, "feedback_rating": 0},
    ]
    print("sf_period HTTP smoke passed (loopback only, no WB request)")


if __name__ == "__main__":
    main()
