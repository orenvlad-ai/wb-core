"""Offline exercise of the actual seller subprocess program, with a virtual WB page."""
import contextlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.application import wb_login as login
from packages.adapters.web_source_current_sync import _SELLER_PORTAL_SESSION_PROBE_SCRIPT


def seller_page(body, supplier=lambda t: "correct", *, redirect=False, validate=None, conflict=False):
    t = 0
    def advance(milliseconds):
        nonlocal t
        t += milliseconds / 1000

    browser = MagicMock()
    page = browser.new_context.return_value.new_page.return_value
    page.url = ("https://seller-auth.wildberries.ru/" if redirect else
                "https://seller.wildberries.ru/search-analytics/my-search-queries")
    page.title.return_value = "Поисковые запросы"
    page.wait_for_timeout.side_effect = advance
    def simulated_dom(*args, **kwargs):
        content = body(t)
        return dict(report=content.startswith(REPORT), code=content == "Введите код",
                    phone=content == "Введите номер телефона", denied=content == "Доступ запрещён",
                    challenge=content == "Подтвердите, что вы не робот")
    page.locator.return_value.evaluate.side_effect = simulated_dom
    page.evaluate.return_value = ""
    if validate:
        page.on.side_effect = lambda _, cb: cb(MagicMock(
            url="https://seller.wildberries.ru/ns/passport-portal/validate", status=validate))
    browser.new_context.return_value.cookies.side_effect = lambda _: [
        {"name": "x-supplier-id", "value": "other" if conflict else supplier(t)},
        {"name": "x-supplier-id", "value": supplier(t)}]
    output = io.StringIO()
    with patch("playwright.sync_api.sync_playwright") as fake, patch("time.monotonic", lambda: t), \
            patch.object(sys, "argv", ["probe", __file__, "correct"]), contextlib.redirect_stdout(output):
        fake.return_value.__enter__.return_value.chromium.launch.return_value = browser
        exec(_SELLER_PORTAL_SESSION_PROBE_SCRIPT, {})
    page.goto.assert_called_once()
    return json.loads(output.getvalue())["reason"], t


REPORT = "Мои поисковые запросы Период Выгрузить отчёт Артикул Переходы в карточку"


class SellerPage(unittest.TestCase):
    def test_december_16(self):
        for shell in ("." * 16, "Меню".ljust(123, ".")):
            self.assertEqual(seller_page(lambda t: shell if t < 7 else REPORT.ljust(4265, ".")), ("valid", 7))

    def test_boundaries(self):
        self.assertEqual(seller_page(lambda t: REPORT, lambda t: "" if t < 9 else "correct"), ("valid", 9))
        self.assertEqual(seller_page(lambda t: REPORT, lambda t: "wrong" if t < 4 else "correct"), ("valid", 4))
        for content, result in (("Введите код", "two_factor_required"), ("Введите номер телефона", "login_page"),
                                ("Подтвердите, что вы не робот", "security_challenge"),
                                ("Доступ запрещён", "access_denied")):
            self.assertEqual(seller_page(lambda t: content)[0], result)
        self.assertEqual(seller_page(lambda t: REPORT, conflict=True), ("unverified_page", 18))
        for shell in ("", "Меню Аналитика продавца Поисковые запросы", "checking your browser", "Поисковые запросы Артикул"):
            self.assertEqual(seller_page(lambda t: shell, validate=200), ("unverified_page", 18))
        self.assertEqual(seller_page(lambda t: REPORT, validate=401)[0], "validate_401")



class LoginEvidence(unittest.TestCase):
    def setUp(self):
        from tempfile import TemporaryDirectory
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def at(self, second):
        return f"2026-12-16T17:15:{second:02d}+00:00"

    def save(self, key, state, second, generation="profile"):
        login.record(self.root, key, state, self.at(second), generation, "test")

    def test_last_working_read_survives_stale_login_and_failed_collection(self):
        from datetime import datetime, timedelta
        from types import SimpleNamespace
        from packages.application import wb_bot_status

        now = datetime.fromisoformat(self.at(10))
        entry = SimpleNamespace(runtime=SimpleNamespace(runtime_dir=self.root), now_factory=lambda: now)
        directory = self.root / "sheet-vitrina-cycles"
        directory.mkdir()

        def receipt(index, slot, seller, buyer, trigger="scheduled"):
            rows = {key: {"last_success": stamp, "result": "partial" if stamp else "failed"}
                    for key, stamp in (("seller", seller), ("buyer", buyer))}
            path = directory / f"{index:032x}.json"
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(dict(trigger_kind=trigger, slot_utc=self.at(slot), wb_bots=rows,
                                           status="degraded", stages=[])))
            tmp.replace(path)

        with patch.object(login, "profile", return_value="profile"):
            for key in login.LABELS:
                self.save(key, "valid", 10)
                self.assertFalse(login.cards(entry)["bots"][key]["last_success"])
            receipt(1, 1, self.at(2), self.at(3))
            receipt(2, 4, "", "")
            receipt(3, 6, self.at(5), self.at(5))  # retained data predating the slot
            receipt(4, 7, self.at(8), self.at(9), "manual")
            future = (now + timedelta(hours=1)).isoformat()
            receipt(5, 9, future, future)
            now += timedelta(seconds=299)
            cards = login.cards(entry)["bots"]
            self.assertEqual(set(cards), {"buyer", "seller", "guest"})
            self.assertFalse(cards["guest"]["needs_login"])
            self.assertNotIn("access", cards["guest"])
            for key in login.LABELS:
                row = cards[key]
                self.assertEqual((row["access"], row["valid_for_ms"]), ("valid", 1000))
            now += timedelta(seconds=1)
            for key, second in (("seller", 2), ("buyer", 3)):
                row = login.cards(entry)["bots"][key]
                self.assertEqual((row["access"], row["fresh"], row["needs_login"]), ("unknown", False, False))
                self.assertEqual((row["last_success"], row["confirmed_at"]), (self.at(second), self.at(10)))
                self.save(key, "unknown", 11)
            self.assertFalse(login.alerts(self.root)["notifications"])
            receipt(2, 4, self.at(5), "")
            with patch.object(wb_bot_status, "_load_proof", side_effect=AssertionError("no SKU proofs")):
                rows = login.cards(entry)["bots"]
            self.assertEqual(rows["seller"]["last_success"], self.at(5))
            self.assertEqual(rows["buyer"]["last_success"], self.at(3))
            self.assertEqual(rows["buyer"]["confirmed_at"], self.at(10))
            with patch.object(login, "last_session_times", side_effect=AssertionError("hot path")):
                self.assertEqual(len(login.alerts(self.root)["decisions"]), 2)

    def test_permutations(self):
        from itertools import permutations
        for facts in permutations([(2, "login_required"), (3, "unknown"), (4, "valid"),
                                   (6, "two_factor_required"), (7, "unknown")]):
            state = {}
            for second, access in facts:
                state = login.fold(state, access, self.at(second), "same", "source")
            self.assertTrue(state["incident"])
            self.assertEqual(state["requested_at"], self.at(6))
            self.assertEqual(state["access"], "unknown")
            self.assertEqual(state["checked_at"], self.at(7))
            resolved = login.fold(state, "valid", self.at(8), "same", "test")
            self.assertFalse(login.fold(resolved, "login_required", self.at(6), "same", "late").get("incident"))

    def test_explicit_decisions_survive_reordering_and_incomplete_reads(self):
        from datetime import datetime
        from itertools import permutations
        from types import SimpleNamespace

        entry = SimpleNamespace(runtime=SimpleNamespace(runtime_dir=self.root),
                                now_factory=lambda: datetime.fromisoformat(self.at(10)))

        def card(key):
            with patch.object(login, "profile", return_value="different"):
                return login.cards(entry)["bots"][key]

        for bot in ("seller", "buyer"):
            for latest in ("valid", "login_required"):
                other = "valid" if latest == "login_required" else "login_required"
                for events in permutations([(other, 1), (latest, 2), ("unknown", 3)]):
                    state = {}
                    for status, order in events:
                        state = login.fold(state, status, self.at(5), bot, "source", order=str(order).zfill(20))
                    self.assertEqual(bool(state.get("incident")), latest == "login_required")
            self.save(bot, "login_required", 5, bot)
            self.save(bot, "valid", 5, bot)
            self.save(bot, "valid", 6, "unrelated")
            self.save(bot, "unknown", 7, bot)
            self.assertEqual(login.alerts(self.root)["decisions"][bot]["status"], "required")
            self.assertFalse(card(bot)["login_resolved"])
            self.save(bot, "valid", 8, bot)
            self.save(bot, "login_required", 6, bot)
            self.save(bot, "unknown", 9, bot)
            data = login.alerts(self.root)
            self.assertEqual(data["decisions"][bot]["status"], "confirmed")
            row = card(bot)
            self.assertTrue(row["login_resolved"])
            self.assertFalse(row["needs_login"] or row["confirmed_at"] or row["fresh"])
            self.assertNotIn("profile", json.dumps(data))
            login._path(self.root, bot).unlink()
            self.assertNotIn(bot, login.alerts(self.root)["decisions"])
            self.assertFalse(card(bot)["login_resolved"])

    def test_same_stage_and_distinct_bots(self):
        from packages.application import wb_bot_status as status
        from datetime import datetime
        receipt = {}
        checks = iter([1, 3, 2])
        with status.capture_seller(receipt, lambda: datetime.fromisoformat(self.at(next(checks))), self.root):
            status.seller_evidence("login_required")
            status.seller_evidence("unknown")
            status.seller_evidence("two_factor_required")
        history = [dict(cycle="one", day="2026-12-16", slot=self.at(0),
                        publication="unconfirmed", bots=receipt["wb_bots"])]
        self.assertEqual(status.project(history)["alerts"], login.alerts(self.root)["notifications"])
        first = login.alerts(self.root)["notifications"][0]
        self.save("buyer", "security_challenge", 1)
        self.save("seller", "valid", 2)
        self.save("seller", "two_factor_required", 4)
        self.assertEqual(login.alerts(self.root)["notifications"][0], first)
        self.save("seller", "valid", 5)
        self.save("seller", "unknown", 3)
        self.assertEqual([i["bot"] for i in login.alerts(self.root)["notifications"]], ["buyer"])
        self.save("seller", "login_required", 6)
        self.assertNotEqual(login.alerts(self.root)["notifications"][0], first)

    def test_another_generation_and_corrupt_file(self):
        from apps import wb_buyer_chrome_price as chrome
        self.save("buyer", "login_required", 1)
        original = {"auth_run_reference":"A","profile_reference":"A"}
        with patch.object(chrome, "_generation_without_probe", return_value=dict(original, auth_run_reference="B")):
            with login.chrome_scope(self.root, original):
                login.chrome_observation("valid", self.at(2), "reader")
        self.assertTrue(login.read(self.root, "buyer")["incident"])
        login._path(self.root,"seller").write_text("{")
        self.assertEqual(login.alerts(self.root)["unavailable"], ["seller"])
        self.assertEqual(len(login.alerts(self.root)["notifications"]), 1)
        self.save("seller", "valid", 3)
        state = login.read(self.root, "seller")
        self.assertTrue(login.fresh(state, "profile", self.at(4)))
        self.assertFalse(login.fresh(state, "replacement", self.at(4)))
        self.assertFalse(login.fresh(state, "profile", "2026-12-16T17:20:03Z"))

    def test_buyer_66_of_97(self):
        from packages.application.wb_bot_status import buyer_evidence
        rows = [dict(nm_id=i, state="observed" if i <= 66 else "unavailable",
                     last_observation_at=self.at(3), attempted_at=self.at(2), run_id="synthetic",
                     reason="" if i <= 66 else "authenticated_price_unavailable") for i in range(1,98)]
        data = buyer_evidence(dict(item_states=rows, started_at=self.at(1), finished_at=self.at(6),
                              session_checked_at=self.at(5), business_date="2026-12-16",
                              expected_nm_ids=list(range(1,98)), observed_nm_ids=list(range(1,67))))
        self.assertEqual((data["access"], data["result"], data["tasks"][0]["failed_count"]),
                         ("valid", "partial", 31))

    def test_both_collectors_receive_cycle_runtime(self):
        from packages.application.wb_bot_status import capture_seller
        from packages.adapters.web_source_current_sync import ShellBackedWebSourceCurrentSync
        from types import SimpleNamespace
        sync = ShellBackedWebSourceCurrentSync(SimpleNamespace(wb_web_bot_dir=self.root, wb_ai_dir=self.root))
        with capture_seller({}, login.utc, self.root):
            for source in ("web_source_snapshot", "seller_funnel_snapshot"):
                cmd = sync._collector_command(source, "2026-12-15")
                self.assertEqual(cmd[cmd.index("--runtime-dir") + 1], str(self.root))

    def test_current_collector_recognizes_real_request(self):
        from packages.adapters.seller_portal_web_source_collector import CollectorError, _report_template
        page = MagicMock()
        page.url = "https://seller-auth.wildberries.ru/"
        page.locator.return_value.evaluate.return_value = {"code": True}
        observed = []
        with self.assertRaisesRegex(CollectorError, "two_factor_required"):
            _report_template(page, "/report", "/api", observed.append)
        self.assertEqual(observed, ["two_factor_required"])
        page.goto.assert_called_once()

    def test_seller_busy_does_not_reserve(self):
        from apps.seller_portal_automation_guard import seller_portal_automation_lock, SellerPortalAutomationBusy
        def acquire(owner):
            return seller_portal_automation_lock(runtime_dir=self.root, owner=owner, purpose="settings", run_id=owner)
        with acquire("cycle"):
            with self.assertRaises(SellerPortalAutomationBusy), acquire("wb_login"):
                self.fail()
        with acquire("other"):
            pass

    def test_slow_buyer_releases_lease_before_seller(self):
        from packages.application.business_data_heavy_admission import heavy_admitted
        from datetime import datetime, timedelta
        from types import SimpleNamespace
        from concurrent.futures import ThreadPoolExecutor
        now = datetime.fromisoformat(self.at(1))
        entry = SimpleNamespace(runtime=SimpleNamespace(runtime_dir=self.root), now_factory=lambda: now,
                                seller_portal_recovery=MagicMock())
        entry.seller_portal_recovery.read_status.return_value = {"running": False}
        calls = []
        def probe(entry, key, generation, source):
            nonlocal now
            calls.append(key)
            if key == "buyer":
                with heavy_admitted(self.root, operation="buyer-authenticated-collect"):
                    now += timedelta(seconds=32)
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        pool.submit(login._refresh_settings, entry, ["seller", "buyer"]).result(timeout=2)
                    now += timedelta(seconds=8)
            return "valid", now.isoformat()
        with patch.object(login, "profile", return_value="demo"), patch.object(login, "_probe", side_effect=probe):
            login._refresh_settings(entry, ["buyer", "seller"])
            self.assertEqual(calls, ["buyer", "seller"])
            cards = login.cards(entry)["bots"]
            self.assertTrue(all(cards[key]["access"] == "valid" for key in login.LABELS))
            self.assertNotIn("guest", calls)

    def test_background_and_cycle_exclusion(self):
        from packages.application.business_data_heavy_admission import heavy_admitted
        from concurrent.futures import ThreadPoolExecutor
        from types import SimpleNamespace
        from datetime import datetime
        entry = SimpleNamespace(runtime=SimpleNamespace(runtime_dir=self.root),
                                seller_portal_recovery=MagicMock(),
                                now_factory=lambda: datetime.fromisoformat(self.at(4)))
        entry.seller_portal_recovery.read_status.return_value = {"running": False}
        with patch.object(login, "profile", return_value="demo"), patch.object(login, "_probe") as probe:
            with heavy_admitted(self.root, operation="cycle"), ThreadPoolExecutor(max_workers=2) as pool:
                for key in ("seller", "buyer"):
                    pool.submit(login.refresh_one,entry,key,"settings").result(timeout=2)
                probe.assert_not_called()
            self.save("seller", "login_required", 1)
            self.save("buyer", "valid", 1, "demo")
            login.request_refresh(entry, opening="seller")
            probe.assert_not_called()
            probe.return_value = ("valid", self.at(4))
            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(lambda _: login.refresh_one(entry,"seller","settings"), range(10)))
            probe.assert_called_once()
            self.assertFalse(login.alerts(self.root)["notifications"])

    def test_buyer_auto_verify_after_manual_input(self):
        from apps import wb_buyer_chrome_auth as buyer, wb_buyer_chrome_price as price
        from datetime import timedelta
        from types import SimpleNamespace
        import threading
        for final in ("account", "timeout", "cancel", "wrong_generation"):
            state = self.root / final
            state.mkdir()
            profile = state / "profile"
            profile.mkdir()
            process = SimpleNamespace(poll=lambda: None)
            manual, cold = MagicMock(), MagicMock()
            manual.visible_surface.side_effect = ["phone", "sms", "account"]
            def verify():
                if final == "cancel":
                    stop.set()
                if final == "wrong_generation":
                    profile.rename(state / "previous")
                    profile.mkdir()
                return "account"
            cold.visible_surface.side_effect = verify
            run = buyer.RUN_PREFIX + "test"
            stop = threading.Event()
            stop.wait = lambda _: stop.is_set()
            with contextlib.ExitStack() as stack:
                def replace(obj, name, **kwargs):
                    return stack.enter_context(patch.object(obj, name, **kwargs))
                for name, value in (("STATE", state), ("PROFILE", profile)):
                    stack.enter_context(patch.object(buyer.runtime, name, value))
                stack.enter_context(patch.object(price, "HOSTED_RUNTIME", self.root))
                replace(buyer.os, "geteuid", return_value=1000)
                replace(buyer.signal, "signal")
                replace(buyer.runtime, "profile_operation_lock", return_value=contextlib.nullcontext())
                replace(buyer.runtime, "_available", return_value=10**13)
                replace(buyer.subprocess, "run")
                replace(buyer, "_spawn", return_value=process)
                replace(buyer, "_wait_display")
                replace(buyer, "_launch_manual_chrome", return_value=(process, manual))
                restart = replace(buyer, "_launch_chrome", return_value=(process, cold))
                replace(buyer, "_start_viewer", return_value=(process, process))
                replace(buyer, "_stop_chrome")
                replace(buyer, "_stop_process")
                deadline = buyer._now() + timedelta(seconds=-1 if final == "timeout" else 60)
                buyer._write(dict(run_id=run,status="starting",deadline_at=deadline.isoformat()))
                login.record(self.root,"buyer","login_required",self.at(1),"previous","test")
                stack.enter_context(patch.object(buyer, "threading", SimpleNamespace(Event=lambda: stop)))
                buyer.supervise(run, buyer.runtime.CHROME)
                self.assertEqual(restart.call_count, int(final != "timeout"))
                self.assertEqual(bool(buyer._read().get("login_confirmed")), final == "account")
                self.assertEqual(bool(login.alerts(self.root)["notifications"]), final != "account")


if __name__ == "__main__":
    unittest.main()
