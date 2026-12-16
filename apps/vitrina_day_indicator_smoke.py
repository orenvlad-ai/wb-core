"""Offline observer tests with the real receipt store and isolated HTTP clock."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.adapters import registry_upload_http_entrypoint as http
from packages.application import business_data_cycle_dispatch as dispatch
from packages.application import vitrina_day_indicator as indicator
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
from packages.application.sheet_vitrina_v1_cycle import CycleHistoryConfig, CycleReceiptStore
from packages.application.vitrina_day_indicator import (
    DayCheck, PublicationConfirmation, TBILISI, observe, read_indicator, record_check,
)
from packages.contracts.registry_upload_http_entrypoint import RegistryUploadHttpEntrypointConfig

# Only this publisher fixture represents the unmerged branch. No network.


def at(clock, day=14):
    return datetime.fromisoformat(f"2026-12-{day:02}T{clock}").replace(tzinfo=TBILISI)


def cycle(root, slot, *, first=None, accepted=None, manual=False, key="fixture"):
    accepted = accepted or slot
    contract = root / "offline.json"
    contract.write_text("{}")
    store = CycleReceiptStore(root, lambda: accepted.isoformat())
    config = CycleHistoryConfig(root / "history", contract, "fixture")
    record, lock = store.accept(request_key=("manual-cycle:" if manual else "selected-cycle:") + key + slot.isoformat(),
                                slot_utc=slot.astimezone(timezone.utc).isoformat(), config=config, now=accepted)
    try:
        if first:
            record.update(status="running", current_stage="closed_sources")
            record["stages"][0].update(status="running", started_at=first.isoformat())
            store.write(record)
        return record
    finally:
        lock.close()


def finish(root, record, now, status="complete"):
    store = CycleReceiptStore(root, lambda: now.isoformat())
    record.update(status=status, finished_at=now.isoformat())
    if status in {"complete", "degraded"}:
        record.update(current_stage="")
        for stage in record["stages"]:
            stage.setdefault("started_at", now.isoformat())
            stage.update(status="complete", finished_at=now.isoformat(), versions={"fixture": "1"})
    elif record["stages"][0]["status"] == "running":
        record["stages"][0].update(status=status, finished_at=now.isoformat())
    store.write(record)


def verified(now, part="finance", run=None, revision=1):
    day = indicator.default_business_as_of_date(now)
    cycle_id = run["cycle_id"] if run else "finance-1"
    proof = PublicationConfirmation(f"joint-{part}-{day}-{revision}", part, day, cycle_id,
                                    revision, "ready-3", "history-9", True)
    return DayCheck(part, day, cycle_id, now.isoformat(), revision, "verified",
                    "inputs-2", "catalog-97", "rules-4", publication=proof)


class DayTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.journal = self.root / "sheet-vitrina-cycles"
        self.journal.mkdir(mode=0o700)
        identity = patch("packages.application.sheet_vitrina_v1_cycle.process_identity", return_value="offline")
        identity.start()
        self.addCleanup(identity.stop)

    def state(self, clock, day=14):
        result = observe(self.root, at(clock, day))
        self.assertEqual(set(result), {"main", "finance"})
        self.assertEqual(result, read_indicator(self.root))
        return result

    def test_first_show_boundaries_and_complete_is_not_a_check(self):
        self.assertIn("ждём первую", self.state("04:59")["main"]["tooltip"])
        run = cycle(self.root, at("05:00"), first=at("05:15:00"))
        for when in ("05:15", "07:00", "08:38"):
            left = self.state(when)["main"]
            self.assertEqual((left["color"], left["start"]), ("gray", "on_time"))
            self.assertEqual(left["tooltip"], "Основные · 13 декабря — идёт первая проверка")
        with self.assertRaises(ValueError):
            record_check(self.root, verified(at("08:38"), "main", run), now=at("08:38"))
        finish(self.root, run, at("08:39"))
        self.assertEqual(self.state("08:39")["main"]["color"], "yellow")
        check = verified(at("08:39"), "main", run)
        joint = check.publication
        for proof in (None, replace(joint, history_edition=""), replace(joint, snapshot_id=""),
                      replace(joint, cycle_id="other"), replace(joint, part="finance"),
                      replace(joint, as_of_date="2026-12-12"), replace(joint, revision=2),
                      replace(joint, current_at_commit=False)):
            with self.assertRaises(ValueError):
                record_check(self.root, replace(check, publication=proof), now=at("08:39"))
        for field in ("source_version", "scope_version", "rules_version"):
            with self.assertRaises(ValueError):
                record_check(self.root, replace(check, **{field: ""}), now=at("08:39"))
        self.assertEqual(record_check(self.root, check, now=at("08:39"))["color"], "green")

    def test_terminal_green_survives_correction_rollover_and_next_long_cycle(self):
        run = cycle(self.root, at("05:00", 13), first=at("05:00", 13))
        finish(self.root, run, at("06:01", 13))
        check = verified(at("06:01", 13), "main", run)
        record_check(self.root, check, now=at("06:01", 13))
        correction = replace(check, status="partial", revision=2, publication=None, reason="ошибка расчёта")
        self.assertEqual(record_check(self.root, correction, now=at("12:00", 13))["color"], "green")
        afternoon = cycle(self.root, at("14:00", 13), first=at("14:01", 13))
        finish(self.root, afternoon, at("14:45", 13), "failed")
        self.assertEqual(self.state("23:00", 13)["main"]["displayed_date"], "2026-12-12")
        today = cycle(self.root, at("05:00"), first=at("05:01"))
        state = self.state("08:00")
        self.assertEqual(state["main"]["as_of_date"], "2026-12-13")
        self.assertEqual(state["main"]["tooltip"], "Основные · 12 декабря — данные полные")
        self.assertEqual(state["finance"]["tooltip"], "Финансы WB · 13 декабря — ожидаем до 18:00")
        finish(self.root, today, at("08:39"), "failed")
        self.assertEqual(self.state("08:39")["main"]["color"], "red")
        self.assertEqual(record_check(self.root, check, now=at("09:00"))["color"], "red")

    def test_request_at_0514_and_stage_at_0517(self):
        run = cycle(self.root, at("05:00"), accepted=at("05:14"))
        self.assertEqual(self.state("05:14:59")["main"]["color"], "gray")
        self.assertEqual(self.state("05:15")["main"]["color"], "red")
        run.update(status="running", current_stage="closed_sources")
        run["stages"][0].update(status="running", started_at=at("05:17").isoformat())
        CycleReceiptStore(self.root, lambda: "").write(run)
        self.assertEqual(self.state("05:17")["main"]["start"], "late")
        finish(self.root, run, at("07:00"))
        self.assertEqual(self.state("07:00")["main"]["color"], "red")
        self.assertEqual(record_check(self.root, verified(at("07:00"), "main", run), now=at("07:00"))["color"], "green")

    def test_even_one_microsecond_late_is_late(self):
        cycle(self.root, at("05:00"), first=at("05:15:00.000001"))
        self.assertEqual(self.state("05:16")["main"]["color"], "red")

    def test_maintenance_miss_failure_then_recovery_and_restart(self):
        self.assertEqual(self.state("05:15", 16)["main"]["color"], "red")
        self.assertEqual(self.state("17:03", 16)["main"]["displayed_date"], "2026-12-15")
        failed = cycle(self.root, at("17:00", 16), first=at("17:03", 16))
        finish(self.root, failed, at("19:58", 16), "failed")
        later = cycle(self.root, at("20:00", 16), first=at("20:01", 16))
        self.assertEqual(self.state("20:30", 16)["main"]["color"], "red")
        finish(self.root, later, at("21:00", 16))
        checked = verified(at("21:00", 16), "main", later, 2)
        partial = replace(checked, revision=1, status="partial", reason="не хватает данных поиска",
                          missing_nm_ids=(2180551818, 2180606822), details="2 из 72 SKU", publication=None)
        self.assertEqual(record_check(self.root, partial, now=at("21:00", 16))["color"], "yellow")
        self.assertEqual(self.state("21:01", 16)["main"]["check"]["missing_nm_ids"], [2180551818, 2180606822])
        record_check(self.root, checked, now=at("21:02", 16))
        self.assertEqual(self.state("21:03", 16)["main"]["color"], "green")
        self.assertEqual(self.state("21:04", 16)["finance"]["color"], "yellow")

    def test_previous_and_manual_cycles_do_not_count(self):
        cycle(self.root, at("02:00"), first=at("02:00"))
        self.assertEqual(self.state("05:15")["main"]["start"], "missed")
        manual = cycle(self.root, at("05:00"), manual=True, first=at("05:01"))
        finish(self.root, manual, at("05:11"))
        self.assertEqual(self.state("05:16")["main"]["start"], "missed")
        with self.assertRaises(ValueError):
            record_check(self.root, verified(at("06:00"), "main", manual), now=at("06:01"))

    def test_missing_incomplete_and_late_journal_preserve_previous_then_correct(self):
        self.journal.rmdir()
        self.assertIn("старт уточняется", self.state("05:15", 13)["main"]["tooltip"])
        self.journal.mkdir()
        self.assertEqual(self.state("05:16", 13)["main"]["color"], "red")
        self.journal.rmdir()
        self.assertIn("новый старт уточняется", self.state("05:15")["main"]["tooltip"])
        self.journal.mkdir()
        self.assertEqual(self.state("05:18")["main"]["displayed_date"], "2026-12-13")
        run = cycle(self.root, at("05:00"), first=at("05:01"))
        self.assertEqual(self.state("05:20")["main"]["displayed_date"], "2026-12-12")
        run["business_date"] = "2026-12-13"
        CycleReceiptStore(self.root, lambda: "").write(run)
        self.assertTrue(self.state("05:21")["main"]["journal_unknown"])
        path = self.journal / (run["cycle_id"] + ".json")
        path.write_text("{")
        self.assertTrue(self.state("05:22")["main"]["journal_unknown"])

    def test_owner_lost_before_first_stage_is_red_immediately(self):
        cycle(self.root, at("05:00"))
        with patch("packages.application.sheet_vitrina_v1_cycle.process_identity", return_value=None):
            left = self.state("05:02")["main"]
        self.assertEqual((left["color"], left["execution"]), ("red", "interrupted"))

    def test_signed_refusal_and_uncertain_post(self):
        with patch.dict(os.environ, {"WB_CORE_WEB_AUTH_SESSION_SECRET": "offline-only"}), \
                patch.object(dispatch, "_identity", return_value="d"*40), \
                patch.object(dispatch, "_readiness", return_value=None), \
                patch.object(dispatch, "history_config") as config:
            config.return_value.fingerprint.return_value = "fixture"
            identity = dispatch.prepare(self.root, at("05:00"))["dispatch_id"]
            record = dict(schema=1, dispatch_id=identity, phase="uncertain", last_status="unknown")
            dispatch._write_record(self.root, record)
            self.assertEqual(self.state("05:01")["main"]["start"], "unknown")
            dispatch._write_record(self.root, dict(record, phase="terminal", last_status="not_accepted"))
            left = self.state("05:02")["main"]
            self.assertEqual((left["start"], left["color"]), ("refused", "red"))
            self.assertNotIn(identity, json.dumps(left))

    def test_early_and_late_finance_independent_and_stale_delivery(self):
        early = verified(at("04:16", 13))
        record_check(self.root, early, now=at("04:16", 13))
        self.assertEqual(self.state("05:00", 13)["finance"]["color"], "green")
        self.assertEqual(self.state("23:00", 13)["finance"]["displayed_date"], "2026-12-12")
        pending = DayCheck("finance", "2026-12-13", "fin", at("03:22").isoformat(), 1, "waiting", reason="ждём историю")
        self.assertEqual(record_check(self.root, pending, now=at("03:22"))["displayed_date"], "2026-12-12")
        self.assertEqual(self.state("05:30")["finance"]["color"], "gray")
        self.assertEqual(self.state("17:59:59")["finance"]["color"], "gray")
        state = self.state("18:00")
        self.assertEqual(state["finance"]["color"], "yellow")
        self.assertIn("ждём историю", state["finance"]["tooltip"])
        later = verified(at("22:44"), revision=2)
        record_check(self.root, later, now=at("22:44"))
        self.assertEqual(read_indicator(self.root)["main"], state["main"])
        for stale in (pending, early, replace(pending, revision=3), replace(pending, revision=4, checked_at=at("22:45").isoformat())):
            self.assertEqual(record_check(self.root, stale, now=at("22:46"))["color"], "green")

    def test_finance_failure_survives_wait_until_explicit_resolution(self):
        critical = DayCheck("finance", "2026-12-13", "fin", at("03:00").isoformat(), 1,
                            "critical", reason="расхождение сумм", details="не объяснена комиссия")
        self.assertEqual(record_check(self.root, critical, now=at("03:00"))["color"], "red")
        waiting = replace(critical, status="waiting", reason="ждём отчёт", revision=2)
        record_check(self.root, waiting, now=at("04:00"))
        self.assertEqual(self.state("05:00")["finance"]["color"], "red")
        self.assertEqual(self.state("18:00")["finance"]["color"], "red")
        resolved = replace(waiting, revision=3, checked_at=at("18:05").isoformat(), status="resolved")
        self.assertEqual(record_check(self.root, resolved, now=at("18:05"))["color"], "yellow")
        record_check(self.root, verified(at("18:10"), revision=4), now=at("18:10"))
        self.assertEqual(self.state("18:11")["finance"]["color"], "green")
        new = replace(critical, checked_at=at("18:12").isoformat(), revision=5)
        self.assertEqual(record_check(self.root, new, now=at("18:12"))["color"], "red")

    def test_downtime_across_calendar_boundary_does_not_lose_deadlines(self):
        self.state("04:59", 13)
        state = self.state("04:00")
        self.assertEqual([(r["color"], r["displayed_date"]) for r in state.values()],
                         [("red", "2026-12-12"), ("yellow", "2026-12-12")])

    def test_multiple_days_offline_keep_the_last_known_result_if_journal_unavailable(self):
        self.assertEqual(self.state("05:15", 13)["main"]["color"], "red")
        self.journal.rmdir()
        left = self.state("06:00", 15)["main"]
        self.assertEqual((left["color"], left["displayed_date"], left["as_of_date"]),
                         ("red", "2026-12-12", "2026-12-14"))
        self.assertIn("новый старт уточняется", left["tooltip"])

    def test_early_resolution_and_waiting_have_the_same_previous_date(self):
        self.assertEqual(self.state("18:00", 13)["finance"]["color"], "yellow")
        error = DayCheck("finance", "2026-12-13", "fin", at("03:00").isoformat(), 1,
                         "critical", reason="расхождение сумм")
        self.assertEqual(record_check(self.root, error, now=at("03:00"))["color"], "red")
        for revision, (status, clock) in enumerate((("resolved", "03:20"), ("waiting", "03:25")), 2):
            event = replace(error, status=status, revision=revision, checked_at=at(clock).isoformat(),
                            reason="ждём историю")
            right = record_check(self.root, event, now=at(clock))
            self.assertEqual((right["displayed_date"], right["color"]), ("2026-12-12", "yellow"))
        right = self.state("05:00")["finance"]
        self.assertEqual((right["displayed_date"], right["color"]), ("2026-12-13", "gray"))
        self.assertEqual(record_check(self.root, verified(at("06:34"), revision=4), now=at("06:34"))["color"], "green")

    def test_day_recovery_survives_unknown_morning_until_same_evidence_read_after_restart(self):
        self.state("05:15", 13)
        morning = cycle(self.root, at("05:00"), first=at("05:01"))
        finish(self.root, morning, at("07:00"), "failed")
        index = next(self.journal.glob("slot-*.json"))
        original = index.read_bytes()
        index.write_text("{")
        later = cycle(self.root, at("08:00"), first=at("08:01"))
        finish(self.root, later, at("09:40"))
        proof = verified(at("09:41"), "main", later)
        state = record_check(self.root, proof, now=at("09:41"))
        self.assertTrue(state["journal_unknown"])
        self.assertEqual(state["displayed_date"], "2026-12-12")
        self.assertEqual(self.state("09:45")["main"]["color"], "red")
        index.write_bytes(original)
        # Only the observer runs after restart. No second call from the publisher.
        left = self.state("09:46")["main"]
        self.assertEqual((left["start"], left["color"]), ("on_time", "green"))
        self.assertEqual(left["check"]["cycle_id"], later["cycle_id"])
        self.assertEqual(left["confirmed_at"], proof.checked_at)

    def deferred_daily(self, stages):
        morning = cycle(self.root, at("05:00"), first=at("05:01"))
        finish(self.root, morning, at("06:00"), "failed")
        index = next(self.journal.glob("slot-*.json"))
        original = index.read_bytes()
        index.write_text("{")
        later = cycle(self.root, at("08:00"), first=at("08:01"))
        finish(self.root, later, at("09:30"))
        record_check(self.root, verified(at("09:31"), "main", later), now=at("09:31"))
        store = CycleReceiptStore(self.root, lambda: "")
        store.write(dict(later, stages=later["stages"][:stages]))
        index.write_bytes(original)
        return store, later

    def test_deferred_daily_incomplete_then_empty_then_repaired(self):
        store, later = self.deferred_daily(8)
        self.assertEqual(self.state("09:32")["main"]["color"], "red")
        store.write(dict(later, stages=[]))
        self.assertEqual(self.state("09:33")["main"]["color"], "red")
        store.write(later)
        self.assertEqual(self.state("09:34")["main"]["color"], "green")

    def test_deferred_daily_missing_one_stage_until_repaired(self):
        store, later = self.deferred_daily(8)
        self.assertEqual(self.state("09:32")["main"]["color"], "red")
        store.write(later)
        self.assertEqual(self.state("09:33")["main"]["color"], "green")

    def test_deferred_empty_daily_cannot_block_new_date(self):
        self.deferred_daily(0)
        left = self.state("05:16", 15)["main"]
        self.assertEqual((left["start"], left["displayed_date"]), ("missed", "2026-12-14"))

    def test_deferred_wrong_day_is_rejected(self):
        store, later = self.deferred_daily(9)
        store.write(dict(later, business_date="2026-12-13"))
        self.assertEqual(self.state("09:32")["main"]["color"], "red")
        store.write(later)
        self.assertEqual(self.state("09:33")["main"]["color"], "red")

    def test_late_timely_receipt_completes_deferred_first_check(self):
        run = cycle(self.root, at("05:00"), first=at("05:15"))
        finish(self.root, run, at("08:39"))
        index = next(self.journal.glob("slot-*.json"))
        moved = index.rename(index.with_suffix(".offline"))
        left = record_check(self.root, verified(at("08:39"), "main", run), now=at("08:40"))
        self.assertEqual((left["start"], left["color"]), ("unknown", "gray"))
        moved.rename(index)
        left = self.state("08:41")["main"]
        self.assertEqual((left["start"], left["color"]), ("on_time", "green"))

    def test_locked_left_projection_cannot_hold_financial_deadline(self):
        self.state("17:37")
        with (self.root / ".vitrina-day-main.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.state("18:00")["finance"]["color"], "yellow")

    def test_malformed_full_receipt_is_unknown_until_repaired(self):
        run = cycle(self.root, at("05:00"), first=at("05:01"))
        finish(self.root, run, at("07:00"))
        store = CycleReceiptStore(self.root, lambda: "")
        store.write(dict(run, stages=run["stages"][:-1]))
        left = record_check(self.root, verified(at("07:01"), "main", run), now=at("07:01"))
        self.assertTrue(left["journal_unknown"])
        self.assertEqual(left["color"], "gray")
        store.write(run)
        self.assertEqual(self.state("07:02")["main"]["color"], "green")

    def test_main_listener_without_browser_and_read_only_get(self):
        now = [at("05:14:59.900")]
        entry = RegistryUploadHttpEntrypoint(runtime_dir=self.root, now_factory=lambda: now[0])
        config = RegistryUploadHttpEntrypointConfig(
            host="127.0.0.1", port=0, runtime_dir=self.root, upload_path=http.DEFAULT_UPLOAD_PATH,
            sheet_plan_path=http.DEFAULT_SHEET_PLAN_PATH, sheet_refresh_path=http.DEFAULT_SHEET_REFRESH_PATH,
            sheet_status_path=http.DEFAULT_SHEET_STATUS_PATH, sheet_operator_ui_path=http.DEFAULT_SHEET_OPERATOR_UI_PATH)
        path = http.DEFAULT_VITRINA_DAY_INDICATOR_PATH
        self.assertEqual(http._required_section_for_path(path), http.WEB_AUTH_SECTION_VITRINA)
        self.assertTrue(http._user_can_access_path({"role": "operator", "allowed_sections": ["vitrina"]}, path))
        self.assertFalse(http._user_can_access_path({"role": "supplier", "allowed_sections": ["vitrina"]}, path))
        self.assertFalse(http._user_can_access_path({"role": "operator", "allowed_sections": ["settings"]}, path))

        def wait_colors(left, right):
            deadline = time.monotonic()+5
            while time.monotonic() < deadline:
                data = read_indicator(self.root)
                if tuple((data[key] or {}).get("color") for key in ("main", "finance")) == (left, right):
                    return
                time.sleep(.02)
            self.fail(data)
        for restart in (False, True):
            server = http.build_registry_upload_http_server(config, entrypoint=entry, isolate_web_reads=True)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                if not restart:
                    wait_colors("gray", "gray")
                    now[0] = at("05:15")
                    wait_colors("red", "gray")
                    now[0] = at("18:00")
                    wait_colors("red", "yellow")
                    run = cycle(self.root, at("20:00"), first=at("20:01"))
                    now[0] = at("21:00")
                    finish(self.root, run, now[0])
                    record_check(self.root, verified(now[0], "main", run), now=now[0])
                else:
                    wait_colors("green", "yellow")
                    before = {p:p.stat().st_mtime_ns for p in self.root.glob(".vitrina-day-*.json")}
                    with urlopen(f"http://127.0.0.1:{server.server_port}{path}", timeout=5) as response:
                        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
                        self.assertEqual(json.load(response), read_indicator(self.root))
                    self.assertEqual(before, {p:p.stat().st_mtime_ns for p in before})
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)
                self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
