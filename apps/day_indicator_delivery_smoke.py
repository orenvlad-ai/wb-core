"""Offline 0310 -> 0311 integration against real SQLite, receipts and HistoryStore."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import fcntl
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import day_publication_smoke as fixture
from apps.vitrina_day_indicator_smoke import at, cycle, finish
from packages.application import day_indicator_delivery as delivery
from packages.application import day_publication as publication
from packages.application import vitrina_day_indicator as indicator
from packages.application.sheet_vitrina_v1_cycle import CycleReceiptStore

DAY = fixture.DAY


def restart(runtime, now):
    """One startup tick of the dashboard observer, no browser, worker or socket."""
    observer = indicator.DayObserver(runtime.runtime_dir, lambda: now, publisher=runtime)
    with patch.object(observer.stop, "wait", side_effect=lambda _: observer.stop.set()), \
            patch.object(publication, "_write", side_effect=AssertionError("replay")) as writes:
        observer.run()
        writes.assert_not_called()
    return indicator.read_indicator(runtime.runtime_dir)


def remove_projection(runtime):
    for path in runtime.runtime_dir.glob(".vitrina-day-*.json"):
        path.unlink()


class CycleDeliveryTests(unittest.TestCase):
    def test_real_nine_stages_and_bots_then_lost_projection(self):
        case = fixture.wiring.WiringTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        entry = fixture.DeliveryEntry(case.case)
        result = case.execute(entry)
        runtime, now = entry.runtime, entry.now_factory()
        state = indicator.read_indicator(runtime.runtime_dir)
        self.assertEqual([step["stage"] for step in result["stages"]], list(fixture.wiring.STAGES))
        self.assertEqual(result["wb_bots"]["seller"]["result"], "success")
        self.assertEqual(state["main"]["color"], "green", state)
        self.assertEqual(state["finance"]["color"], "gray")
        self.assertEqual(state["finance"]["check"]["status"], "waiting")
        self.assertEqual(state["main"]["check"]["cycle_id"], result["cycle_id"])
        proof = state["main"]["check"]["publication"]
        row = publication.committed_result(runtime, "2026-04-19", "main")
        self.assertEqual((proof["confirmation_id"], proof["revision"]), (row["generation"], row["sequence"]))
        self.assertEqual(proof["snapshot_id"], result["final_versions"]["snapshot_id"])
        self.assertEqual(proof["history_edition"], result["final_versions"]["history_edition_id"])
        before = {key: list(counter.request_dates) for key, counter in case.case.counters.items()}
        remove_projection(runtime)
        self.assertEqual(restart(runtime, now), state)
        self.assertEqual(case.store.read(result["cycle_id"])["wb_bots"], result["wb_bots"])
        self.assertEqual({key: counter.request_dates for key, counter in case.case.counters.items()}, before)
        self.assertEqual(publication.committed_result(runtime, "2026-04-19", "main"), row)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.PublicationTests()
        self.addCleanup(self.case.doCleanups)
        with patch.object(fixture, "STAMP", "2026-12-13T23:05:00Z"):  # Before the early finance check.
            self.case.setUp()
        self.runtime = self.case.runtime
        self.root = self.runtime.runtime_dir
        self.store = CycleReceiptStore(self.root, lambda: "")
        self.store.root.mkdir(mode=0o700)
        identity = patch("packages.application.sheet_vitrina_v1_cycle.process_identity", return_value="offline")
        identity.start()
        self.addCleanup(identity.stop)
        self.entry = SimpleNamespace(runtime=self.runtime, now_factory=lambda: self.case.now,
                                     day_publication_inputs=self.case.service.read_inputs)

    def start(self, when="05:00", *, first=None, accepted=None):
        run = cycle(self.root, at(when), first=at(first or when), accepted=at(accepted or when))
        self.case.now = at(first or when)
        self.case.service.observe(DAY, "main", operation_id=run["cycle_id"],
                                  planned_at=run["slot_utc"], started_at=run["started_at"])
        return run

    def finance(self, when, reason=""):
        self.case.now = at(when)
        self.case.data["finance"] = replace(self.case.data["finance"], incomplete_reason=reason)
        self.case.service.observe(DAY, "finance", operation_id="finance-" + when,
            planned_at=self.case.now.isoformat(), started_at=self.case.now.isoformat())

    def verify(self, part, clock):
        self.case.now = at(clock)
        row = publication.committed_result(self.runtime, DAY, part)
        return self.case.service.verify(DAY, part, operation_id=row["operation_id"],
                                        versions=self.case.versions.copy())

    def deliver(self, when):
        self.case.now = at(when)
        delivery.after_publication(self.entry, terminal=True)
        return indicator.read_indicator(self.root)

    def test_miss_then_wrong_rows_repair_duplicates_later_failure_and_rollover(self):
        self.assertEqual(self.deliver("05:15")["main"]["color"], "red")
        run = self.start("08:00")
        self.assertEqual(self.deliver("08:01")["main"]["color"], "red")
        finish(self.root, run, at("08:30"))
        wrong = fixture.sample()
        fixture.switch_values(wrong)
        self.case.publish(wrong, "swap")
        row = self.verify("main", "08:31")
        self.assertEqual(row["delivery"]["history"]["rows"], [fixture.A, fixture.B])
        partial = delivery.load_check(self.runtime, "main", self.case.now)
        self.assertEqual(self.deliver("08:32")["main"]["color"], "yellow")
        self.case.publish(fixture.sample(), "fixed")
        self.verify("main", "08:35")
        state = self.deliver("08:36")["main"]
        self.assertEqual((state["start"], state["color"]), ("missed", "green"))
        self.assertEqual(state["result_run"]["cycle_id"], run["cycle_id"])
        self.assertGreater(state["check"]["revision"], partial.revision)
        path = self.root / ".vitrina-day-main.json"
        written = path.stat().st_mtime_ns
        self.assertEqual(indicator.record_check(self.root, partial, now=at("09:00")), state)
        self.assertEqual(self.deliver("09:10")["main"], state)
        later = cycle(self.root, at("11:00"), first=at("11:00"))
        finish(self.root, later, at("11:05"), "failed")
        self.assertEqual(self.deliver("11:06")["main"], state)
        self.assertEqual(path.stat().st_mtime_ns, written)
        remove_projection(self.runtime)
        after = restart(self.runtime, at("23:01"))["main"]
        self.assertEqual((after["displayed_date"], after["color"]), (DAY, "green"))
        tomorrow = restart(self.runtime, at("05:15", 15))["main"]
        self.assertEqual((tomorrow["displayed_date"], tomorrow["color"]), ("2026-12-14", "red"))
        self.assertEqual(indicator.record_check(self.root, partial, now=at("05:16", 15)), tomorrow)

    def test_new_attempt_and_ordinary_success_are_not_a_verification(self):
        started = self.start(accepted="05:14", first="05:17")
        self.assertEqual(self.deliver("05:18")["main"]["color"], "red")
        finish(self.root, started, at("06:15"), "interrupted")
        self.assertEqual(self.deliver("06:16")["main"]["color"], "red")
        later = self.start("08:00")
        self.assertEqual(self.deliver("08:05")["main"]["color"], "red")
        finish(self.root, later, at("08:20"))
        self.assertEqual(self.deliver("08:21")["main"]["color"], "yellow")
        self.verify("main", "08:40")
        self.assertEqual(restart(self.runtime, at("08:45"))["main"]["color"], "green")

    def test_verification_before_terminal_receipt_or_from_crashed_run_is_ineligible(self):
        run = self.start()
        self.verify("main", "05:30")
        self.assertEqual(self.deliver("08:00")["main"]["color"], "gray")
        finish(self.root, run, at("08:39"))
        self.assertEqual(self.deliver("08:40")["main"]["color"], "yellow")
        remove_projection(self.runtime)
        finish(self.root, run, at("08:39"), "failed")
        self.assertEqual(restart(self.runtime, at("08:40"))["main"]["color"], "red")

    def test_failed_owner_needs_completed_successor_with_exact_existing_proof(self):
        failed = self.start()
        finish(self.root, failed, at("05:40"), "failed")
        self.assertEqual(self.deliver("05:41")["main"]["color"], "red")
        later = cycle(self.root, at("08:00"), first=at("08:01"))
        self.verify("main", "08:02")
        later["day_resolution"] = {"main": "confirmed"}
        self.store.write(later)
        self.assertEqual(self.deliver("08:03")["main"]["color"], "red")
        finish(self.root, later, at("08:40"))
        self.assertEqual(self.deliver("08:41")["main"]["color"], "red")
        config = SimpleNamespace(candidate_root=self.case.root)
        later["day_publication"] = publication.cycle_evidence(self.entry, later, config)
        marker = later["day_publication"]["main"]
        self.assertEqual(marker["operation_id"], failed["cycle_id"])
        for key in ("operation_id", "revision", "sequence", "confirmed_at", "day"):
            with self.subTest(key=key):
                altered = deepcopy(later)
                altered["day_publication"]["main"][key] = "foreign"
                self.store.write(altered)
                self.assertEqual(self.deliver("08:42")["main"]["color"], "red")
        self.store.write(later)
        side = self.deliver("08:43")["main"]
        self.assertEqual((side["color"], side["check"]["cycle_id"]), ("green", later["cycle_id"]))
        following = cycle(self.root, at("11:00"), first=at("11:01"))
        finish(self.root, following, at("11:15"), "failed")
        remove_projection(self.runtime)
        self.assertEqual(restart(self.runtime, at("12:00"))["main"], side)

    def test_recovery_after_source_retry_keeps_original_admission(self):
        data = self.case.data["main"]
        self.case.data["main"] = replace(data, sources={})
        run = self.start()
        finish(self.root, run, at("06:20"), "degraded")
        self.assertEqual(self.deliver("06:21")["main"]["color"], "yellow")
        calls = []
        def collect(task):
            calls.append(task["source_key"])
            self.case.data["main"] = data
        self.entry.day_publication_recovery = SimpleNamespace(history_root=self.case.history.root, collect=collect)
        self.case.now = at("07:00")
        self.assertEqual(publication.resume_day(self.entry, DAY)["main"], "ready_not_started")
        self.assertEqual(calls, [fixture.SOURCE])
        saved = publication.committed_result(self.runtime, DAY, "main")
        self.assertNotEqual(saved["operation_id"], run["cycle_id"])
        self.assertEqual(saved["recovery_origin"]["operation_id"], run["cycle_id"])
        current = indicator.read_indicator(self.root)["main"]["check"]
        self.assertEqual((current["revision"], current["status"]), (saved["sequence"], "partial"))
        self.verify("main", "07:10")
        remove_projection(self.runtime)
        result = restart(self.runtime, at("07:20"))["main"]
        self.assertEqual((result["color"], result["check"]["cycle_id"]), ("green", run["cycle_id"]))
        self.assertEqual(calls, [fixture.SOURCE])

    def test_lost_terminal_summary_and_conflicting_journal_sequence(self):
        run = self.start()
        saved = publication.committed_result(self.runtime, DAY, "main")
        early = {key: saved[key] for key in ("day", "operation_id", "revision", "sequence", "reason")}
        early["confirmed_at"] = None
        run["day_publication"] = {"main": early}
        finish(self.root, run, at("06:00"))
        self.verify("main", "06:01")
        latest = publication.committed_result(self.runtime, DAY, "main")
        for sequence in (latest["sequence"] + 1, latest["sequence"]):
            run["day_publication"]["main"] = dict(early, sequence=sequence)
            self.store.write(run)
            self.assertEqual(self.deliver("06:02")["main"]["color"], "yellow")
        run["day_publication"]["main"] = early
        self.store.write(run)
        self.assertEqual(restart(self.runtime, at("06:03"))["main"]["color"], "green")

    def test_early_finance_needs_no_morning_run_or_main_write(self):
        self.finance("04:00")
        self.verify("finance", "04:16")
        delivery.deliver_committed(self.runtime, at("04:16"))
        state = indicator.read_indicator(self.root)
        self.assertIsNone(state["main"])
        self.assertEqual(state["finance"]["color"], "green")
        self.assertEqual(restart(self.runtime, at("05:00"))["finance"], state["finance"])
        self.assertEqual(self.deliver("05:15")["main"]["color"], "red")
        self.assertEqual(self.deliver("18:00")["finance"], state["finance"])

    def test_invalid_prior_manual_check_does_not_block_next_morning_miss(self):
        manual = cycle(self.root, at("05:00"), first=at("05:01"), manual=True)
        self.case.now = at("05:10")
        self.case.service.observe(DAY, "main", operation_id=manual["cycle_id"],
                                  planned_at=manual["slot_utc"], started_at=manual["started_at"])
        finish(self.root, manual, at("05:20"))
        self.verify("main", "05:21")
        side = restart(self.runtime, at("05:15", 15))["main"]
        self.assertEqual((side["color"], side["displayed_date"]), ("red", "2026-12-14"))

    def test_early_manual_seal_needs_later_full_run_with_same_confirmation(self):
        manual = cycle(self.root, at("05:00"), first=at("05:01"), manual=True)
        self.case.now = at("05:10")
        self.case.service.observe(DAY, "main", operation_id=manual["cycle_id"],
                                  planned_at=manual["slot_utc"], started_at=manual["started_at"])
        finish(self.root, manual, at("05:20"))
        self.verify("main", "05:21")
        sealed = publication.committed_result(self.runtime, DAY, "main")
        self.assertEqual(self.deliver("05:22")["main"]["color"], "red")
        later = cycle(self.root, at("08:00"), first=at("08:01"))
        later["day_publication"] = publication.cycle_evidence(
            self.entry, later, SimpleNamespace(candidate_root=self.case.root))
        self.store.write(later)
        self.assertEqual(self.deliver("08:02")["main"]["color"], "red")
        finish(self.root, later, at("08:30"))
        for key in ("operation_id", "revision", "sequence", "confirmed_at", "day", "reason"):
            with self.subTest(key=key):
                altered = deepcopy(later)
                altered["day_publication"]["main"][key] = "foreign"
                self.store.write(altered)
                self.assertEqual(self.deliver("08:31")["main"]["color"], "red")
        self.store.write(later)
        side = self.deliver("08:32")["main"]
        self.assertEqual((side["start"], side["color"]), ("missed", "green"))
        self.assertEqual(side["result_run"]["cycle_id"], later["cycle_id"])
        self.assertEqual(side["check"]["publication"]["confirmation_id"], sealed["generation"])
        self.assertEqual(side["confirmed_at"], at("08:30").isoformat())
        self.assertEqual(publication.committed_result(self.runtime, DAY, "main"), sealed)
        remove_projection(self.runtime)
        self.assertEqual(restart(self.runtime, at("09:00"))["main"], side)

    def test_prior_seal_retried_after_unavailable_first_rollover_read(self):
        run = self.start()
        finish(self.root, run, at("05:30"))
        self.verify("main", "05:31")
        self.finance("06:00")
        self.verify("finance", "06:01")
        remove_projection(self.runtime)
        with patch.object(publication, "committed_result", side_effect=OSError):
            self.assertEqual(restart(self.runtime, at("23:01"))["main"]["color"], "gray")
        recovered = restart(self.runtime, at("23:02"))
        for side in recovered.values():
            self.assertEqual((side["displayed_date"], side["color"]), (DAY, "green"))
        before = {p: p.stat().st_mtime_ns for p in self.root.glob(".vitrina-day-*.json")}
        late = restart(self.runtime, at("04:59", 15))
        self.assertEqual(late, recovered)
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in before})
        remove_projection(self.runtime)
        self.assertEqual(restart(self.runtime, at("04:59", 15)), late)
        self.assertEqual(restart(self.runtime, at("05:15", 15))["main"]["color"], "red")

    def test_temporary_prior_journal_failure_is_retried_until_morning(self):
        self._prior_unreadable("green")

    def test_partial_and_temporary_missing_receipt_restores_yellow(self):
        self.case.data["main"] = replace(self.case.data["main"], incomplete_reason="metric_coverage_incomplete")
        self._prior_unreadable("yellow")

    def _prior_unreadable(self, color):
        run = self.start()
        finish(self.root, run, at("05:50"), "complete" if color == "green" else "degraded")
        if color == "green":
            self.verify("main", "05:55")
        for fault in (patch("packages.application.vitrina_day_journal.slot_receipt", side_effect=OSError),
                      patch.object(CycleReceiptStore, "read", return_value=None)):
            with self.subTest(fault=fault):
                remove_projection(self.runtime)
                with fault:
                    restart(self.runtime, at("23:01"))
                recovered = restart(self.runtime, at("23:02"))["main"]
                self.assertEqual((recovered["displayed_date"], recovered["color"]), (DAY, color))
                self.assertEqual(restart(self.runtime, at("04:59", 15))["main"], recovered)
                self.assertEqual(restart(self.runtime, at("05:15", 15))["main"]["color"], "red")

    def test_manual_successor_must_start_strictly_after_missed_slot(self):
        manual = cycle(self.root, at("05:00"), first=at("05:01"), manual=True)
        self.case.now = at("05:05")
        self.case.service.observe(DAY, "main", operation_id=manual["cycle_id"],
                                  planned_at=manual["slot_utc"], started_at=manual["started_at"])
        finish(self.root, manual, at("05:10"))
        self.verify("main", "05:11")
        for first, expected in (("05:15", "red"), ("05:17", "green")):
            later = cycle(self.root, at("05:00"), first=at(first), accepted=at(first), manual=True, key=first)
            later["day_publication"] = publication.cycle_evidence(
                self.entry, later, SimpleNamespace(candidate_root=self.case.root))
            finish(self.root, later, at(first))
            self.assertEqual(self.deliver(first)["main"]["color"], expected)

    def _dead_owner_after_manual(self, first):
        owner = cycle(self.root, at("05:00"), first=at("05:01"), manual=True)
        self.case.now = at("05:05")
        self.case.service.observe(DAY, "main", operation_id=owner["cycle_id"],
                                  planned_at=owner["slot_utc"], started_at=owner["started_at"])
        finish(self.root, owner, at("05:10"))
        self.verify("main", "05:11")
        scheduled = cycle(self.root, at("05:00"), accepted=at("05:12"), first=first)
        with patch("packages.application.sheet_vitrina_v1_cycle.process_identity", return_value=None):
            self.assertEqual(self.store.read(scheduled["cycle_id"])["status"], "interrupted")
            for when in ("05:13", "05:15", "05:35"):
                self.assertEqual(self.deliver(when)["main"]["color"], "red")
            remove_projection(self.runtime)
            self.assertEqual(restart(self.runtime, at("05:36"))["main"]["color"], "red")

    def test_dead_owner_after_early_manual_admitted(self):
        self._dead_owner_after_manual(None)

    def test_dead_owner_after_early_manual_started(self):
        self._dead_owner_after_manual(at("05:12"))

    def test_lost_delivery_and_later_failure_keep_manual_successor_after_restart(self):
        owner = cycle(self.root, at("05:00"), first=at("05:01"), manual=True)
        self.case.now = at("05:05")
        self.case.service.observe(DAY, "main", operation_id=owner["cycle_id"],
                                  planned_at=owner["slot_utc"], started_at=owner["started_at"])
        finish(self.root, owner, at("05:10"))
        self.verify("main", "05:11")
        self.assertEqual(self.deliver("05:15")["main"]["color"], "red")
        recovery = cycle(self.root, at("05:00"), first=at("05:17"), accepted=at("05:17"),
                         manual=True, key="recovery")
        recovery["day_publication"] = publication.cycle_evidence(
            self.entry, recovery, SimpleNamespace(candidate_root=self.case.root))
        finish(self.root, recovery, at("05:47"))
        # No callback, no observer in between. latest.json now points to a failure.
        later = cycle(self.root, at("08:00"), first=at("08:01"))
        finish(self.root, later, at("08:05"), "failed")
        self.assertEqual(restart(self.runtime, at("08:07"))["main"]["color"], "green")
        remove_projection(self.runtime)
        self.assertEqual(restart(self.runtime, at("08:08"))["main"]["color"], "green")
        # The index is never accepted as proof by itself.
        remove_projection(self.runtime)
        (self.store.root / (recovery["cycle_id"] + ".json")).unlink()
        self.assertEqual(restart(self.runtime, at("08:09"))["main"]["color"], "red")

    def test_partial_delivery_bounds_identifiers_and_never_copies_raw_errors(self):
        self.case.data["main"] = replace(self.case.data["main"], evidence=dict(
            missing_nm_ids=list(range(1, 301)), unknown_scope=True, reason="metric_coverage_incomplete",
            reason_count=130, reasons=[dict(code="not_published", source=f"metric_{n}", nm_id=n,
                                           reason="private exception") for n in range(1, 131)]))
        run = self.start()
        finish(self.root, run, at("05:30"))
        check = self.deliver("05:31")["main"]["check"]
        self.assertEqual(check["missing_nm_ids"], list(range(1, 257)))
        self.assertIn("256 из 300", check["details"])
        self.assertIn("128 из 130", check["details"])
        self.assertLessEqual(len(check["details"]), 4096)
        self.assertNotIn("private exception", json.dumps(check))

    def test_finance_wait_and_unexplained_difference_survive_lost_callback(self):
        self.finance("05:00", "finance_unreconciled")
        self.assertEqual(self.deliver("17:59")["finance"]["color"], "gray")
        self.assertEqual(self.deliver("18:00")["finance"]["color"], "yellow")
        self.finance("18:01", "finance_amount_mismatch")
        self.finance("18:02", "finance_unreconciled")
        remove_projection(self.runtime)
        right = restart(self.runtime, at("18:20"))["finance"]
        self.assertEqual(right["color"], "red")
        self.assertIn("расхождение", right["reason"])
        self.assertEqual(right["confirmed_at"], at("18:01").isoformat())
        self.finance("18:30", "finance_critical_failure")
        self.assertIn("остановлен", self.deliver("18:31")["finance"]["reason"])
        self.finance("18:42")
        self.assertEqual(self.deliver("18:43")["finance"]["color"], "red")
        self.verify("finance", "18:44")
        self.assertEqual(self.deliver("18:45")["finance"]["color"], "green")

    def test_locked_main_projection_cannot_stall_finance(self):
        run = self.start()
        finish(self.root, run, at("05:45"))
        self.verify("main", "05:50")
        self.finance("06:00")
        self.verify("finance", "06:01")
        with (self.root / ".vitrina-day-main.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self.deliver("06:02")
            self.assertIsNone(state["main"])
            self.assertEqual(state["finance"]["color"], "green")
        self.assertEqual(restart(self.runtime, at("06:03"))["main"]["color"], "green")

    def test_corrupted_identity_and_unpaired_proof_cannot_turn_green(self):
        run = self.start()
        finish(self.root, run, at("05:40"))
        self.verify("main", "05:41")
        self.finance("05:45")
        self.verify("finance", "05:50")
        original = publication.status(self.runtime, DAY, "main")
        def mutate(path, value):
            data = deepcopy(original)
            target = data
            *keys, last = path.split(".")
            for key in keys:
                target = target[key]
            target[last] = value
            return data
        def write(body):
            with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
                conn.execute(f"UPDATE {publication.TABLE} SET body=? WHERE day=? AND part='main'",
                             (json.dumps(body), DAY))
        for path, value in (("day", "2026-12-12"), ("part", "finance"),
                ("operation_id", "a" * 32), ("planned_at", at("05:01").isoformat()),
                ("started_at", at("05:02").isoformat()), ("generation", ""), ("sequence", 0),
                ("confirmed_at", at("08:00").isoformat()), ("delivery.revision", "c" * 64),
                ("delivery.ready.matches", False), ("delivery.history.matches", False),
                ("delivery.history.binding", "foreign"), ("delivery.ready.pin.snapshot_id", "foreign"),
                ("delivery.history.pin.pointer.current", "foreign"), ("delivery.ready.content", "foreign"),
                ("accepted.rules_version", ""), ("accepted.catalog.day_scope.scope_version", ""),
                ("accepted.sources." + fixture.SOURCE + ".version", "other")):
            with self.subTest(path=path):
                write(mutate(path, value))
                result = self.deliver("06:00")
                self.assertNotEqual(result["main"]["color"], "green")
                self.assertEqual(result["finance"]["color"], "green")
        write(original)
        self.assertEqual(restart(self.runtime, at("06:01"))["main"]["color"], "green")


class PartialDeliveryTests(unittest.TestCase):
    @patch("packages.application.sheet_vitrina_v1_cycle.process_identity", return_value="offline")
    def test_missing_view_count_crosses_the_real_receipt_and_publisher(self, _):
        from apps import day_publication_inputs_smoke as inputs
        case = inputs.BridgeTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        root = case.runtime.runtime_dir
        run = cycle(root, at("05:00", 15), first=at("05:01", 15))
        del case.receipts[inputs.ev.SELLER]["facts"]["101"]["view_count"]
        del case.receipts[inputs.ev.SELLER]["sku_values"]["view_count"]["101"]
        case.values["SKU:101|view_count"] = None
        body = case.service.observe(inputs.DAY, "main", operation_id=run["cycle_id"],
            planned_at=run["slot_utc"], started_at=run["started_at"], prepared=case.prepared())
        finish(root, run, at("05:30", 15), "degraded")
        result = delivery.deliver_committed(case.runtime, at("05:31", 15))["main"]
        self.assertEqual(result["color"], "yellow")
        check = result["check"]
        self.assertEqual(check["missing_nm_ids"], [101])
        for name in ("view_count", "not_published", inputs.ev.SELLER, "fact_missing"):
            self.assertIn(name, check["details"])
            self.assertNotIn(name, result["tooltip"])
        self.assertEqual(check["rules_version"], body["accepted"]["rules_version"])
        self.assertEqual(check["scope_version"], body["accepted"]["catalog"]["day_scope"]["scope_version"])
        self.assertEqual(check["source_version"], delivery.digest(delivery.canonical({
            name: source["version"] for name, source in body["accepted"]["sources"].items()})))
        self.assertIsNone(check["publication"])
        remove_projection(case.runtime)
        self.assertEqual(restart(case.runtime, at("06:00", 15))["main"], result)


if __name__ == "__main__":
    unittest.main(verbosity=2)
