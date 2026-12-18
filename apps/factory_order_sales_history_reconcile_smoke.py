"""Offline checks using temporary settings and simulated Google responses."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps import factory_order_sales_history_reconcile as source
from packages.adapters.official_api_runtime import OfficialApiRuntimeConfig


class IntegrationPrivacy(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = Path(folder.name)
        self.profile = dict(client_id="client-example", client_secret="sample+&=",
                            refresh_token="refresh-example")
        settings = {"tokens": {"default": self.profile}}
        (home / ".clasprc.json").write_text(json.dumps(settings), encoding="utf-8")
        self.enterContext(patch.object(Path, "home", return_value=home))
        self.run_curl = self.enterContext(patch.object(source.subprocess, "run"))

    def test_private_inputs_and_sheet_contract(self):
        token = "synthetic-example"
        self.run_curl.side_effect = [
            subprocess.CompletedProcess([], 0, b'{"access_token":"synthetic-example"}\n200'),
            subprocess.CompletedProcess([], 0, b'{"values":[[1,2]]}\n200'),
        ]
        access = source._refresh_access_token()
        self.assertEqual(access, token)
        rows = source._fetch_sheet_values(access_token=access, spreadsheet_id="book", sheet_name="DATA")
        self.assertEqual(rows, [[1, 2]])
        refresh, read = self.run_curl.call_args_list
        for call in (refresh, read):
            args = call.args[0]
            self.assertEqual(args[:2], ["curl", "-q"])
            for private in [token, *self.profile.values()]:
                self.assertNotIn(private, repr(args))
        self.assertEqual(refresh.args[0][-1], "https://oauth2.googleapis.com/token")
        self.assertEqual(refresh.args[0][4:6], ["--data-binary", "@-"])
        self.assertEqual(parse_qs(refresh.kwargs["input"].decode()),
                         {k: [v] for k, v in dict(self.profile, grant_type="refresh_token").items()})
        self.assertEqual(read.args[0][4:6], ["--header", "@-"])
        self.assertEqual(read.kwargs["input"], f"Authorization: Bearer {token}\n".encode())
        url = urlsplit(read.args[0][-1])
        self.assertEqual((url.scheme, url.netloc), ("https", "sheets.googleapis.com"))
        self.assertEqual(url.path, "/v4/spreadsheets/book/values/DATA!A1:ZZZ")
        self.assertEqual(parse_qs(url.query), {"majorDimension": ["ROWS"],
                         "valueRenderOption": ["UNFORMATTED_VALUE"], "dateTimeRenderOption": ["SERIAL_NUMBER"]})

    def test_errors_do_not_echo_private_fields_or_body(self):
        for status, output in [(0, b'{"error":"sample"}\n401'), (0, b'{"error":"sample"}\n200'),
                               (0, b'sample\n200'), (7, b'sample'), (0, b'sample\n302')]:
            with self.subTest(status=status, output=output):
                self.run_curl.return_value = subprocess.CompletedProcess([], status, output, b'sample')
                with self.assertRaises((ValueError, RuntimeError)) as error:
                    source._refresh_access_token()
                self.assertNotIn("sample", str(error.exception))
                self.assertNotIn("refresh-example", str(error.exception))
        self.run_curl.return_value = subprocess.CompletedProcess([], 0, b'sample\n403')
        with self.assertRaisesRegex(RuntimeError, r"^Google request failed \(HTTP 403\)$"):
            source._fetch_sheet_values(access_token="sample", spreadsheet_id="book", sheet_name="DATA")

    def test_runtime_config_keeps_token_out_of_diagnostics(self):
        config = OfficialApiRuntimeConfig("synthetic-example", "https://example.invalid", 10)
        self.assertEqual(config.token, "synthetic-example")
        self.assertNotIn(config.token, repr(config))
        self.assertIn(config.base_url, repr(config))


if __name__ == "__main__":
    unittest.main()
