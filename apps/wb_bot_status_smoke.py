"""Offline evidence, coverage, notifications and legacy settings contract for both WB bots."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.application import wb_bot_status as bot
from packages.application.sku_management import _sanitize_table_preferences
from packages.application.sheet_vitrina_v1_authenticated_buyer import (
    WALLET_PRICE_METRIC_KEY as PRICE, EFFECTIVE_DISCOUNT_METRIC_KEY as SPP, published_buyer_rows,
)

DAY = "2026-12-07"


def at(hour):
    return DAY + f"T{hour:02}:00:00+00:00"


def stage(hour, profile="fixture", *, discount=True, ids=(11, 22)):
    return dict(eligible_roster_known=True, business_date=DAY, expected_nm_ids=[11, 22], priority_nm_ids=[11],
                observed_nm_ids=list(ids), auth_run_reference="run" + str(hour), profile_reference=profile,
                session_checked_at=at(hour), finished_at=at(hour),
                item_states=[dict(nm_id=nm, state="observed", run_id=f"r{hour}", last_observation_at=at(hour),
                                  discount_reason="" if discount else "missing_seller") for nm in ids])


def snapshot(hour, *, price=375, discount=0.1569, profile="fixture", ids=(11, 22)):
    cells, rows = {}, []
    for nm in ids:
        for key, value in ((PRICE, price), (SPP, discount)):
            name = f"SKU:{nm}|{key}"
            rows.append(["", name, value])
            cells[name] = {DAY: dict(source="wb_buyer_authenticated", source_as_of_date=DAY, source_observed_at=at(hour),
                                     source_provenance={"profile_reference": profile, "metric_key": key},
                                     metric_observations=[dict(measured_at=at(hour), observation_reference=f"r{hour}:{nm}")])}
    return SimpleNamespace(date_columns=[DAY], metadata={"server_cell_presentation": cells}, snapshot_id=f"pub{hour}",
                           sheets=[SimpleNamespace(sheet_name="DATA_VITRINA", rows=rows)])


def event(hour, *, access=None, success=None, key="buyer", publication="confirmed", checked=None):
    row = dict(access=access, checked_at=checked or at(hour), last_success=success)
    return dict(slot=at(hour), cycle=str(hour), day=DAY, publication=publication, execution="complete",
                bots={key: row} if access or success else {})


def seller_attempt(hour, source, role, kind):
    ok = kind == "success"
    slot = dict(source_key=source, temporal_slot=role, date=DAY, latest_attempt_kind=kind, kind=kind,
                policy="accepted_complete" if ok else "unavailable", origin="upstream_fetch", read_at=at(hour),
                requested_count=2, covered_count=2 if ok else 0, error_code="ignore_private_response",
                **bot.retry_metadata(f"attempt_count=2; last_attempt_at={at(hour)}; last_reason=private_response"))
    return dict(event(hour), bots={"seller": dict(bot.seller_results([slot]), access="valid", checked_at=at(hour))})


def buyer_code_prompt(hour, *, with_error):
    result = dict(stage(hour, ids=()), session_checked_at="", reason="two_factor_required", status="partial")
    result["item_states"] = [
        dict(nm_id=11, state="pending", attempted_at=at(hour - 1) if with_error else "",
             reason="authenticated_price_probe_failed" if with_error else "buyer_two_factor_required"),
        dict(nm_id=22, state="pending", attempted_at="", reason="buyer_two_factor_required"),
    ]
    return dict(event(hour), bots={"buyer": bot.buyer_evidence(result)})


class BotTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.runtime = SimpleNamespace(runtime_dir=Path(temp.name))
        self.folder = self.runtime.runtime_dir / "sheet-vitrina-cycles"
        self.folder.mkdir()

    def record(self, hour, buyer, ready=None):
        receipt = dict(trigger_kind="scheduled", slot_utc=at(hour), business_date=DAY,
                       wb_bots={"buyer": bot.buyer_evidence(buyer)}, status="complete" if ready else "failed",
                       stages=[dict(stage="final_ready", status="complete" if ready else "pending")])
        bot.record_received(self.runtime, receipt, buyer)
        if ready:
            bot.record_published(self.runtime, receipt, ready, buyer,
                                 dict(snapshot_id=ready.snapshot_id, ready_fingerprint=f"fp{hour}",
                                      publication_operation_id=f"op{hour}"))
        (self.folder / f"{hour:032x}.json").write_text(json.dumps(receipt))
        return receipt

    def view(self):
        return bot.project(bot.recent(self.runtime))

    def test_daily_count_is_separate_from_current_values_and_publication(self):
        self.record(1, stage(1, ids=(11,)), snapshot(1, ids=(11,)))
        self.record(4, stage(4))
        view = self.view()
        for key in ("wallet", "discount"):
            self.assertEqual(view["received"][key]["covered"], 2)
            self.assertEqual(view["coverage"][key], dict(covered=1, missing=[22]))
        self.assertEqual(view["publication"], "unconfirmed")
        second = snapshot(7, price=377, discount=None)
        self.record(7, stage(7, discount=False), second)
        self.assertEqual(self.view()["coverage"]["wallet"]["covered"], 2)
        self.assertEqual(self.view()["coverage"]["discount"]["covered"], 1)
        self.assertEqual(self.view()["received"]["discount"]["covered"], 2)
        row = published_buyer_rows(second, [11])[11]
        self.assertEqual(row[PRICE], 377)
        self.assertNotIn(SPP, row)
        self.record(10, stage(10), snapshot(10))
        self.assertEqual(self.view()["coverage"]["discount"]["covered"], 2)
        self.assertEqual(self.view()["alerts"], [])
        self.record(13, stage(13, "other", ids=(22,)))
        self.assertEqual(self.view()["received"]["wallet"]["covered"], 1)
        self.assertEqual(self.view()["coverage"], {})

    def test_proofs_are_bound_to_sku_day_version_and_digest(self):
        ready = snapshot(1)
        self.assertFalse(bot.published_proof(ready, stage(1), day=DAY, version="prior"))
        cell = ready.metadata["server_cell_presentation"][f"SKU:11|{PRICE}"][DAY]
        cell["metric_observations"][0]["observation_reference"] = "r1:22"
        self.assertNotIn(PRICE, published_buyer_rows(ready, [11])[11])
        receipt = self.record(1, stage(1), ready)
        self.assertEqual(self.view()["coverage"]["wallet"]["missing"], [11])
        path = bot._folder(self.runtime) / ("proof-" + receipt["wb_day"]["proof"] + ".json")
        path.write_text("{}")
        self.assertFalse(self.view()["coverage"])

    def test_explicit_login_only_resolves_after_new_data(self):
        history = [event(1, access="login_required")]
        alert = bot.project(history)["alerts"][0]
        history.append(event(4, access="two_factor_required"))
        changed = bot.project(history)["alerts"][0]
        self.assertEqual(alert["id"], changed["id"])
        self.assertEqual(alert, changed)
        history.append(event(7, access="valid", success=at(3)))
        self.assertTrue(bot.project(history)["buyer"]["awaiting_read"])
        history.append(event(10, access="valid", success=at(10)))
        self.assertFalse(bot.project(history)["alerts"])

    def test_new_prompt_after_valid_probe_has_new_read_marker_before_next_collection(self):
        for key in ("seller", "buyer"):
            history = [event(1, key=key, access="login_required")]
            before = bot.project(history)["alerts"][0]
            history.append(dict(event(2, key=key, access="valid"), manual=True))
            self.assertFalse(bot.project(history)["alerts"])
            self.assertTrue(bot.project(history)[key]["awaiting_read"])
            history.append(event(3, key=key, access="two_factor_required"))
            current = bot.project(history)
            self.assertNotEqual(before["id"], current["alerts"][0]["id"])
            self.assertNotIn("awaiting_read", current[key])
            self.assertFalse(current[key]["last_success"])

    def test_phone_code_and_technical_error_can_coexist(self):
        for with_error in (False, True):
            view = bot.project([event(1, access="valid", success=at(1)),
                                buyer_code_prompt(4, with_error=with_error)])
            self.assertTrue(view["buyer"]["needs_login"])
            self.assertEqual(view["buyer"]["last_success"], at(1))
            self.assertEqual(view["buyer"]["collection_failed"], with_error)
            self.assertEqual(len(view["alerts"]), 1)
            task = view["buyer"]["tasks"][0]
            self.assertEqual(task["failed_count"], int(with_error))
            if with_error:
                self.assertEqual(task["failure_reason"], "authenticated_price_probe_failed")
                self.assertEqual(task["attempted_at"], at(3))

    def test_exception_before_buyer_roster_is_a_collection_failure_only(self):
        from packages.application import sheet_vitrina_v1_cycle as cycle
        from packages.application import wb_buyer_cycle_stage as buyer
        entry = SimpleNamespace(runtime=self.runtime, now_factory=lambda: bot.datetime.fromisoformat(at(7)))
        receipt = dict(trigger_kind="scheduled", slot_utc=at(7), business_date=DAY, cycle_id="test")
        with patch("packages.application.business_data_heavy_admission.require_heavy_owner",
                   return_value=SimpleNamespace(operation="cycle")), \
             patch.object(buyer, "load_policy", return_value={"mode": "cycle"}), \
             patch.object(buyer, "collect_cycle_stage", side_effect=RuntimeError("private failure")):
            _, result = cycle._buyer_source_input(entry, receipt)
        self.assertEqual(result["reason"], "buyer_source_RuntimeError")
        evidence = bot.buyer_evidence(result)
        history = [event(4, access="valid", success=at(4)), dict(event(7), bots={"buyer": evidence})]
        view = bot.project(history)
        self.assertFalse(view["alerts"])
        self.assertEqual(view["buyer"]["last_success"], at(4))
        self.assertEqual(view["buyer"]["access"], "unknown")
        self.assertTrue(view["buyer"]["collection_failed"])
        self.assertEqual(evidence["tasks"][0]["attempted_at"], at(7))
        self.assertNotIn("private failure", json.dumps(evidence))
        self.assertEqual(bot.buyer_evidence({"status": "partial", "reason": "eligible_roster_unknown"})["result"], "unknown")

    def test_manual_events_are_durable_and_sorted_by_evidence_time(self):
        bot.save_access(self.runtime, "seller", "login_required", at(3))
        bot.save_access(self.runtime, "seller", "valid", at(5))
        self.assertTrue(self.view()["seller"]["awaiting_read"])
        history = bot.recent(self.runtime) + [event(1, key="seller", access="valid", checked=at(6), success=at(6))]
        self.assertFalse(bot.project(history)["alerts"])
        self.assertEqual(bot.project(history)["seller"]["checked_at"], at(6))
        self.assertEqual(bot.project(history, now=at(10))["seller"]["access"], "unknown")

    def test_publication_gap_survives_pending_attempt_and_pause(self):
        history = [event(1, publication="unconfirmed"), event(4, publication="pending")]
        state = bot.project(history, schedule={"paused": True})
        self.assertFalse(state["alerts"])
        self.assertEqual(state["publication_gap_since"], at(1))
        history.append(event(7))
        self.assertFalse(bot.project(history)["alerts"])

    def test_missed_slot_has_no_auth_conclusion(self):
        with patch("packages.application.business_data_schedule_profile.load_selector", return_value={"ok": True}), \
             patch("packages.application.business_data_schedule_profile.effective_core") as core, \
             patch("packages.application.business_data_maintenance_pause.load_state") as pause:
            from packages.application.business_data_schedule_profile import WAREHOUSE_TIMER
            core.return_value = {WAREHOUSE_TIMER: ("enabled", "active")}
            pause.return_value = {"phase": "held"}
            self.assertFalse(bot.schedule_state(self.runtime, [], at(8))["missed"])
            pause.return_value = None
            state = bot.schedule_state(self.runtime, [], at(8))
            self.assertTrue(state["missed"])
            self.assertFalse(bot.schedule_state(self.runtime, [], at(7))["missed"])
            view = bot.project([], schedule=state)
            self.assertFalse(view["alerts"])
            self.assertEqual(view["buyer"]["access"], "unknown")
            again = bot.schedule_state(self.runtime, [], at(11))
            self.assertEqual(bot.project([], schedule=again)["alerts"], view["alerts"])
            self.assertFalse(bot.schedule_state(self.runtime, [event(10)], at(11))["missed"])
            core.return_value = {WAREHOUSE_TIMER: ("disabled", "inactive")}
            self.assertFalse(bot.schedule_state(self.runtime, [], at(11))["missed"])

    def test_partial_data_or_tech_failure_never_implies_logout(self):
        result = stage(4, ids=(11,))
        evidence = bot.buyer_evidence(result)
        self.assertEqual((evidence["access"], evidence["result"]), ("valid", "partial"))
        failure = bot.buyer_evidence(dict(stage(7, ids=()), session_checked_at="", reason="session_unavailable"))
        self.assertEqual(failure["access"], "unknown")
        history = [dict(event(4), bots={"buyer": evidence}), dict(event(7), bots={"buyer": failure})]
        view = bot.project(history)
        self.assertFalse(view["alerts"])
        self.assertEqual(view["buyer"]["last_success"], at(4))
        self.assertTrue(view["buyer"]["collection_failed"])

    def test_seller_retries_and_final_failure_are_diagnostic_only(self):
        for source, role, waiting in (("web_source_snapshot", "yesterday_closed", "closure_retrying"),
                                      ("promo_by_price", "today_current", "closure_rate_limited")):
            history = []
            for hour, kind in ((1, "success"), (4, waiting), (7, "success"), (10, "closure_exhausted")):
                history.append(seller_attempt(hour, source, role, kind))
                view = bot.project(history)
                self.assertFalse(view["alerts"])
                card = view["seller"]
                self.assertEqual(card["access"], "valid")
                self.assertEqual(card["last_success"], at(1 if hour <= 4 else 7))
                self.assertEqual(card["collection_failed"], kind != "success")
                self.assertEqual(card["tasks"][0]["reason"], kind)
                self.assertEqual(card["tasks"][0]["attempt_count"], 2)
                self.assertNotIn("private_response", json.dumps(card))

    def test_login_incidents_require_evidence_and_only_new_work_advances_success(self):
        for key in ("buyer", "seller"):
            history = [event(1, key=key, access="valid", success=at(1))]
            self.assertFalse(bot.project(history, **{key: {"running": True}})["alerts"])
            history.append(event(4, key=key, access="login_required"))
            alert = bot.project(history)["alerts"][0]
            for hour, state in ((5, "unknown"), (6, "two_factor_required"), (7, "security_challenge")):
                history.append(event(hour, key=key, access=state))
                view = bot.project(history)
                self.assertTrue(view[key]["needs_login"])
                self.assertEqual(view[key]["last_success"], at(1))
                self.assertEqual(view["alerts"], [alert])
            history.append(event(8, key=key, access="valid"))
            view = bot.project(history)
            self.assertFalse(view["alerts"])
            self.assertTrue(view[key]["awaiting_read"])
            self.assertEqual(view[key]["last_success"], at(1))
            history.append(event(10, key=key, access="valid", success=at(10)))
            self.assertNotIn("incident_since", bot.project(history)[key])
            history.append(event(13, key=key, access="login_required"))
            self.assertNotEqual(alert["id"], bot.project(history)["alerts"][0]["id"])

    def test_unproven_or_stale_observations_do_not_establish_login(self):
        row = bot.buyer_evidence(dict(stage(4, ids=(11,)), session_checked_at=""))
        self.assertEqual((row["last_success"], row["access"]), (at(4), "unknown"))
        request = dict(stage(4), reason="two_factor_required", finished_at=at(6), session_requested_at=at(5))
        self.assertEqual(bot.buyer_evidence(request)["checked_at"], at(5))
        for update in ({"state": "pending"}, {"run_id": ""}, {"last_observation_at": "2026-12-01T05:00:00Z"}):
            buyer = dict(stage(4, ids=(11,)), session_checked_at="")
            buyer["item_states"][0].update(update)
            row = bot.buyer_evidence(buyer)
            self.assertEqual((row["last_success"], row["access"]), ("", "unknown"))
        same_day = dict(stage(4), started_at=at(5), finished_at=at(6))
        self.assertEqual(bot.buyer_evidence(same_day)["last_success"], "")
        self.assertEqual(bot.buyer_evidence(same_day)["access"], "unknown")
        receipt = {}
        with bot.capture_seller(receipt, lambda: bot.datetime.fromisoformat(at(1))):
            bot.seller_evidence("unknown", retry=True)
            bot.seller_evidence("valid")
        self.assertEqual([x["result"] for x in receipt["wb_bots"]["seller"]["checks"]], ["unknown", "valid"])

    def test_seller_cached_read_does_not_refresh_success(self):
        slot = dict(source_key="seller_funnel_snapshot", policy="accepted_complete", origin="cache",
                    date=DAY, read_at=at(4), temporal_slot="today_current")
        self.assertEqual(bot.seller_results([slot])["last_success"], "")
        self.assertEqual(bot.seller_results([dict(slot, origin="upstream_fetch")])["last_success"], at(4))
        fresh = dict(slot, origin="upstream_fetch", latest_attempt_kind="success")
        mixed = bot.seller_results([slot, fresh])
        self.assertEqual(mixed["result"], "success")
        self.assertEqual(bot.seller_results([dict(fresh, covered_count=0)])["last_success"], "")
        self.assertEqual(bot.seller_results([dict(slot, policy="accepted_retained",
                                                  latest_attempt_kind="closure_rate_limited")])["result"], "failed")
        for status, expected in (("session_probe_error", "unknown"), ("session_valid_wrong_org", "wrong_org"),
                                 ("session_valid_canonical", "unknown"), ("session_missing", "unknown")):
            self.assertEqual(bot.manual_evidence("seller", dict(session_status=status, checked_at=at(4)))[0], expected)

    def test_publication_gap_is_by_day_even_during_another_missed_slot(self):
        from packages.application.web_vitrina_snapshot_admission import _atomic

        events = [event(1, publication="unconfirmed"), dict(event(7), day="2026-12-08")]
        result = bot.project(events, schedule=dict(missed=True, slot=at(10)))
        self.assertFalse(result["alerts"])
        self.assertEqual(result["publication_gap_days"], [DAY])
        self.assertEqual(result["publication"], "confirmed")
        # A manual repair on a later calendar day is independent of the scheduled bot job.
        refreshed = "2026-12-08T10:12:00Z"
        proof = dict(as_of_date=DAY, publication_operation_id="recover", publication_attempt_id="one",
                     ready_fingerprint="sha256:" + "a" * 64, bundle_version="test", snapshot_id="new",
                     refreshed_at=refreshed)
        manual = dict(trigger_kind="manual", recovery_as_of_date=DAY, slot_utc=refreshed, business_date="2026-12-08",
                      status="complete", wb_bots={"buyer": {"access": "login_required", "checked_at": refreshed}},
                      stages=[dict(stage="final_ready", status="complete", versions=proof)])
        path = self.folder / ("a" * 32 + ".json")
        _atomic(path, manual)
        stamp = path.stat().st_mtime_ns
        updated = bot.project(events + bot.recent(self.runtime))
        self.assertNotIn("publication_gap_days", updated)
        self.assertFalse(updated["alerts"])
        self.assertEqual(updated["buyer"]["access"], "unknown")
        for invalid in (dict(as_of_date="2026-12-06"), dict(publication_attempt_id=""), dict(refreshed_at=at(0))):
            manual["stages"][0]["versions"] = dict(proof, **invalid)
            # An atomic replacement can have the same length and timestamp
            # on a filesystem with a coarse clock. The old proof must expire.
            _atomic(path, manual)
            os.utime(path, ns=(stamp, stamp))
            self.assertEqual(bot.project(events + bot.recent(self.runtime))["publication_gap_days"], [DAY])

    def test_unwritable_evidence_directory_does_not_revoke_publication(self):
        self.record(1, stage(1), snapshot(1))
        folder = bot._folder(self.runtime)
        folder.rename(folder.with_suffix(".moved"))
        folder.touch()
        receipt = self.record(4, stage(4), snapshot(4))
        self.assertFalse(bot.save_access(self.runtime, "buyer", "valid", at(4)))
        self.assertIn("error", receipt["wb_received"])
        self.assertIn("error", receipt["wb_day"])
        view = self.view()
        self.assertEqual(view["publication"], "confirmed")
        self.assertFalse(view["coverage"])
        self.assertFalse(view["received"])
        self.assertEqual(view["evidence_errors"], ["received", "coverage"])

    def test_required_denominator_is_dated_and_independent_of_priority(self):
        from packages.application.cycle_catalog_scopes import obligation
        policy = {11: obligation(dict(in_assortment=True, completeness_rule="never"),
                                 dict(orders=dict(known=True, row_present=True, value=1))),
                  22: obligation(dict(in_assortment=False, completeness_rule="always"), {}),
                  33: obligation({}, {})}
        result = dict(stage(1, ids=(11,)), expected_nm_ids=[11, 22, 33], priority_nm_ids=[22],
                      priority_evidence=dict(shadow_obligation=policy, business_date=DAY))
        self.record(1, result, snapshot(1, ids=(11,)))
        for key in ("coverage", "received"):
            summary = self.view()[key]
            self.assertEqual(summary["population"], 3)
            required = summary["required"]
            self.assertEqual(required["population"], 1)
            self.assertEqual(required["wallet"]["covered"], 1)
            self.assertEqual(required["unresolved_ids"], [33])
            self.assertIsNone(required["complete"])
        result["priority_evidence"]["business_date"] = "2026-12-08"
        self.record(4, result, snapshot(4, ids=(11,)))
        self.assertEqual(self.view()["coverage"]["required"]["unresolved"], 3)
        policy[33] = {"state": "not_required"}
        result["priority_evidence"]["business_date"] = DAY
        self.record(7, result, snapshot(7, ids=(11,)))
        self.assertTrue(self.view()["coverage"]["required"]["complete"])
        self.assertFalse(bot.project(bot.recent(self.runtime), now="2026-12-08T01:00:00Z")["coverage"])

    def test_custom_sku_columns_migrate_in_place(self):
        old = "spp_proxy"
        value = _sanitize_table_preferences(dict(visible_columns=[old, "buyer_price"], column_order=["buyer_price", old],
                                                  sort=[dict(key=old, direction="desc")], column_widths={old: 110}))
        self.assertEqual(value["column_order"][-2:], ["buyer_price", SPP])
        self.assertIn(SPP, value["visible_columns"])
        self.assertEqual(value["column_widths"][SPP], 110)
        self.assertEqual(value["sort"][0]["key"], SPP)
        self.assertNotIn(old, json.dumps(value))


if __name__ == "__main__":
    unittest.main()
