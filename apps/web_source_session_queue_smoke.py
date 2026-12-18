"""Offline cycle session checks with the real local Seller Portal queue."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps import seller_portal_automation_guard as guard
from packages.adapters.web_source_current_sync import ShellBackedWebSourceCurrentSync, WebSourceCurrentSyncConfig
from packages.application import wb_login
from packages.application.wb_bot_status import capture_seller

NOW = datetime.fromisoformat("2026-12-16T17:15:00+00:00")
DAY = "2026-12-15"


class CycleSessionQueue(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.clock = self.enterContext(patch.object(guard, "time"))
        self.clock.time.return_value = NOW.timestamp()
        self.clock.monotonic.return_value = 0
        # Acquire directly so the cycle cannot inherit the complaint's operation.
        self.complaint = guard.acquire_seller_portal_automation_lock(
            runtime_dir=self.root, owner="complaints", purpose="submit", run_id="one")
        self.addCleanup(self.complaint.release)
        self.waiters = self.complaint.path.with_suffix(".waiters.json")
        self.receipt = {}
        self.collect = Mock()
        self.probe = Mock()

    def sync(self, timeout):
        def now():
            active = guard.current_lock_status(self.root)
            self.assertEqual((active.get("owner"), active.get("purpose")), ("wb_login", "source"))
            return NOW

        sync = ShellBackedWebSourceCurrentSync(
            WebSourceCurrentSyncConfig("force", self.root, self.root, "", timeout, "demo", ""))
        sync._probe_seller_portal = self.probe
        sync._materialize_search_analytics = self.collect
        sync._ensure_closed_day_source_freshness = Mock()
        with capture_seller(self.receipt, now, self.root):
            sync.ensure_closed_day_snapshot(source_key="web_source_snapshot", snapshot_date=DAY)

    def test_cycle_uses_profile_confirmed_while_waiting(self):
        profile = self.root / "storage_state.json"
        profile.write_text("{}")
        checked = (NOW - timedelta(seconds=1)).isoformat()

        def release(_):
            self.assertEqual(guard.current_lock_status(self.root)["owner"], "complaints")
            tickets = json.loads(self.waiters.read_text()).values()
            self.assertEqual([(t["owner"], t["priority"]) for t in tickets], [("wb_login", 0)])
            self.assertFalse(self.receipt)
            self.collect.assert_not_called()
            profile.write_text('{"cookies":[]}')
            wb_login.record(self.root, "seller", "valid", checked, wb_login.seller_profile(profile, "demo"), "test")
            self.complaint.release()

        self.clock.sleep.side_effect = release
        self.sync(600)
        self.clock.sleep.assert_called_once()
        self.probe.assert_not_called()
        self.collect.assert_called_once_with(DAY)
        seller = self.receipt["wb_bots"]["seller"]
        self.assertEqual((seller["access"], seller["checked_at"]), ("valid", checked))
        self.assertFalse(guard.current_lock_status(self.root)["busy"])
        self.assertEqual(json.loads(self.waiters.read_text()), {})

    def test_timeout_removes_ticket_without_login_request_or_collection(self):
        for timeout, limit in ((3, 3), (600, 120)):
            with self.subTest(timeout=timeout):
                ticks = iter((limit - 0.01, limit))

                def advance(_):
                    self.clock.monotonic.return_value = next(ticks)

                self.clock.monotonic.return_value = 0
                self.clock.sleep.reset_mock()
                self.clock.sleep.side_effect = advance
                with self.assertRaises(guard.SellerPortalAutomationBusy):
                    self.sync(timeout)
                self.assertEqual(self.clock.sleep.call_count, 2)
                self.assertEqual(guard.current_lock_status(self.root)["owner"], "complaints")
                self.assertEqual(json.loads(self.waiters.read_text()), {})
                self.assertFalse(self.receipt)
                self.assertFalse(wb_login.read(self.root, "seller"))
                self.probe.assert_not_called()
                self.collect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
