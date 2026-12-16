#!/usr/bin/env python3
"""Independent daily metrics, slot boundaries and frozen publication regression."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import json
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.application.sheet_vitrina_v1_authenticated_buyer import authenticated_buyer_presentation, projection_payload
from packages.application.sheet_vitrina_v1_live_plan import _capture_live_source, _is_valid_temporal_candidate
from packages.application.wb_buyer_authenticated_observations import (
    append_observation, begin_run, buyer_projection_scope, classify_observation,
    current_buyer_projection_scope, finish_run, freeze_daily_projection, load_daily_projection, _same_price_variant,
)
from packages.application.wb_buyer_cycle_priority import load_priority
from packages.application.wb_buyer_projection_history import KEYS

DAY = "2026-12-06"


def record(runtime, run, at, *, nm=1, seller_at=None, auth="a", profile="p", status="observed", size=1, roster=(1, 2)):
    buyer = {"measured_at": at, "status": status, "session_status": "authenticated_surface",
             "authenticated_session_proof": status == "observed", "wallet_price": 399,
             "normal_price": 412, "auth_run_reference": auth, "profile_reference": profile,
             "reason": "buyer_login_required" if status != "observed" else ""}
    seller = {"currency": "RUB", "measured_at": seller_at or at,
              "sizes": [{"sizeID": item_size, "price": 509, "discountedPrice": 509}
                        for item_size in (size if isinstance(size, list) else [size])]}
    observation = classify_observation(nm_id=nm, buyer=buyer, seller=seller)
    begin_run(runtime, run_id=run, started_at=at, requested_nm_ids=list(roster))
    append_observation(runtime, run_id=run, observation=observation)
    finish_run(runtime, run_id=run, finished_at=at, status="completed" if status == "observed" else "auth_unavailable")
    return observation


def check_published_priority_history(directory):
    db = Path(directory) / "published.sqlite"
    runtime = SimpleNamespace(db_path=db, runtime_dir=db.parent)
    stamp = DAY + "T12:00:00Z"
    roster = [9, 10, 10001, 987654321]
    sqlite3.connect(db).close()
    for nm in roster:
        record(runtime, str(nm), stamp, nm=nm, roster=roster)
    priority = load_priority(runtime, DAY, datetime.fromisoformat(stamp.replace("Z", "+00:00")), roster)

    def freeze(version, evidence):
        return freeze_daily_projection(runtime, publication_key=version, business_date=DAY, requested_nm_ids=roster,
            cutoff_at=stamp, slot_started_at=stamp, stage_result={"priority_evidence": evidence})

    def plan_for(projection):
        binding = projection["diagnostics"]["frozen_input_digest"]
        rows = [[key, f"SKU:{item['nm_id']}|{key}", item[key]] for item in projection["items"] for key in KEYS]
        return {"date_columns": [DAY], "sheets": [{"sheet_name": "DATA_VITRINA", "rows": rows}],
                "metadata": {"server_cell_presentation": {row[1]: {DAY: {"frozen_input_digest": binding,
                    "source_provenance": {"frozen_input_digest": binding}}} for row in rows}}}

    def read():
        return load_daily_projection(SimpleNamespace(db_path=db), DAY, roster, preserve_historical=True)

    textual = freeze("textual", json.loads(json.dumps(priority)))
    numeric = freeze("numeric", priority)
    numeric_plan = plan_for(numeric)
    table = "wb_buyer_authenticated_projection_inputs"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sheet_vitrina_v1_ready_snapshots (plan_json,refreshed_at,activated_at,as_of_date,bundle_version)")
        def publish(plan, activated, refreshed, version):
            conn.execute("INSERT INTO sheet_vitrina_v1_ready_snapshots VALUES(?,?,?,?,?)",
                         (json.dumps(plan), refreshed, activated, DAY, version))
            conn.commit()

        # A previous ready version can be re-encoded without changing its string-key digest.
        unordered = json.dumps(dict(reversed(list(textual.items()))))
        conn.execute(f"UPDATE {table} SET payload_json=? WHERE publication_key='textual'", (unordered,))
        publish(plan_for(textual), "1", "9", "old")
        assert read()["diagnostics"]["publication_key"] == "textual"
        publish(numeric_plan, "2", "2", "current")
        publish({"date_columns": ["2026-12-07"]}, "3", "3", "other-day")
        raw, digest = conn.execute(f"SELECT payload_json,payload_digest FROM {table} WHERE publication_key='numeric'").fetchone()
        for _ in range(2):
            result = read()
            assert result["items"] == numeric["items"]
            assert result["diagnostics"] == {**numeric["diagnostics"], "historical_policy": "preserve_exact_published_frozen_input"}
        assert json.loads(raw) == numeric
        assert conn.execute(f"SELECT payload_json,payload_digest FROM {table} WHERE publication_key='numeric'").fetchone() == (raw, digest)

        def replace_input(value):
            conn.execute(f"UPDATE {table} SET payload_json=? WHERE publication_key='numeric'", (value,))
            conn.commit()

        check = TestCase()
        for original, replacement, message in (
            ('"by_nm_id":{', '"by_nm_id":{"9":"duplicate",', "duplicate JSON keys"),
            ('"by_nm_id":{"9":', '"by_nm_id":{"8":', "corrupt"),
            ('"frozen_input_digest":"' + digest, '"frozen_input_digest":"0', "corrupt"),
            ('"snapshot_date":"' + DAY, '"snapshot_date":"2026-12-05', "identity mismatch"),
            ('"publication_key":"numeric"', '"publication_key":"textual"', "identity mismatch"),
            ('"projection_policy":"authenticated_daily_independent_v2"', '"projection_policy":"unknown"', "identity mismatch"),
        ):
            assert original in raw
            replace_input(raw.replace(original, replacement, 1))
            with check.assertRaisesRegex(ValueError, message):
                read()
        replace_input(raw)
        conn.execute(f"INSERT INTO {table} SELECT 'duplicate',business_date,cutoff_at,slot_started_at,requested_nm_ids_json,"
                     f"payload_json,payload_digest FROM {table} WHERE publication_key='numeric'")
        conn.commit()
        with check.assertRaisesRegex(ValueError, "conflicting frozen inputs"):
            read()
        conn.execute(f"DELETE FROM {table} WHERE publication_key='duplicate'")
        conn.execute(f"UPDATE {table} SET business_date='2026-12-05' WHERE publication_key='numeric'")
        conn.commit()
        with check.assertRaisesRegex(ValueError, "frozen input missing"):
            read()
        conn.execute(f"UPDATE {table} SET business_date=? WHERE publication_key='numeric'", (DAY,))
        bad_plan = plan_for(numeric)
        bad_plan["sheets"][0]["rows"][0][2] += 1
        publish(bad_plan, "4", "4", "damaged-cell")
        with check.assertRaisesRegex(ValueError, "value mismatch"):
            read()
        cell = next(iter(numeric_plan["metadata"]["server_cell_presentation"].values()))[DAY]
        cell["source_provenance"]["frozen_input_digest"] = textual["diagnostics"]["frozen_input_digest"]
        publish(numeric_plan, "5", "5", "conflicting-cell")
        with check.assertRaisesRegex(ValueError, "conflicting frozen inputs"):
            read()


def main():
    with TemporaryDirectory(prefix="buyer-projection-") as directory:
        check_published_priority_history(directory)
        db = Path(directory) / "local.sqlite"
        sqlite3.connect(db).close()
        runtime = SimpleNamespace(db_path=db)
        record(runtime, "good", "2026-12-06T12:00:00Z")
        exactly = record(runtime, "exactly", "2026-12-06T15:00:00Z", seller_at="2026-12-06T14:55:00Z")
        assert exactly["effective_nonwallet_discount"] == 0.19057
        over = record(runtime, "over", "2026-12-06T15:10:00Z", seller_at="2026-12-06T15:04:59.999999Z")
        assert over["effective_nonwallet_discount"] is None
        projection = load_daily_projection(runtime, DAY, [1, 2], cutoff_at="2026-12-06T15:10:00Z", slot_started_at="2026-12-06T15:05:00Z")
        item = projection["items"][0]
        assert item["price_measured_at"] == "2026-12-06T15:10:00Z"
        assert item["discount_measured_at"] == "2026-12-06T15:00:00Z"
        assert item["effective_nonwallet_discount"] == 0.19057
        assert item["metric_observations"]["buyer_wallet_price_rub"]["fresh_in_slot"] is True
        assert item["metric_observations"]["effective_nonwallet_discount"]["fresh_in_slot"] is False
        assert item["metric_observations"]["effective_nonwallet_discount"]["age_seconds"] == 600
        assert projection["diagnostics"]["metric_coverage"]["effective_nonwallet_discount"] == {"covered_count": 1, "fresh_count": 0, "requested_count": 2}
        # A late worker publishes its new daily price, but its original calendar
        # slot ends at 15:10 even if the worker is still running.
        late = load_daily_projection(runtime, DAY, [1], cutoff_at="2026-12-06T15:11:00Z", slot_started_at="2026-12-06T12:10:00Z")
        metrics = late["items"][0]["metric_observations"]
        assert metrics["buyer_wallet_price_rub"]["state"] == "daily_preserved"
        assert metrics["effective_nonwallet_discount"]["fresh_in_slot"] is True
        with buyer_projection_scope(publication_key="slot-15", business_date=DAY,
                                    cutoff_at="2026-12-06T15:10:00Z", slot_started_at="2026-12-06T15:05:00Z",
                                    stage_result={"reason": "budget_exhausted", "pending_nm_ids": [2], "next_retry": "next_calendar_slot"}):
            frozen = load_daily_projection(runtime, DAY, [1, 2])
            assert frozen["diagnostics"]["frozen_input_digest"]
            with ThreadPoolExecutor(max_workers=1) as executor:
                assert executor.submit(current_buyer_projection_scope).result() is None
            record(runtime, "at-cutoff-late-insert", "2026-12-06T15:10:00Z", nm=2)
            record(runtime, "after-cutoff", "2026-12-06T15:10:00.000001Z", nm=2)
            assert load_daily_projection(runtime, DAY, [1, 2]) == frozen
            assert load_daily_projection(runtime, "2026-12-05", [1, 2])["diagnostics"]["slot_started_at"] == ""
        def source_for(payload):
            source = SimpleNamespace(authenticated_buyer_lookup={item.nm_id: item for item in payload.items})
            return SimpleNamespace(statuses=[SimpleNamespace(source_key="wb_buyer_authenticated", temporal_slot="today_current", diagnostics=payload.diagnostics)],
                slot_lookups={"today_current": source})
        payload = projection_payload(frozen, business_date=DAY)
        live_sources = source_for(payload)
        source = live_sources.slot_lookups["today_current"]
        slots = [SimpleNamespace(slot_key="today_current", column_date=DAY)]
        evaluator = SimpleNamespace(config_for_metric=lambda *_: [SimpleNamespace(nm_id=1), SimpleNamespace(nm_id=2)])
        late_key = "SKU:1|buyer_wallet_price_rub"
        late_cell = authenticated_buyer_presentation(rows=[["wallet", late_key, 399]], slots=slots,
            live_sources=source_for(projection_payload(late, business_date=DAY)), evaluator=evaluator)[late_key][DAY]
        assert "Для 1 из 1 SKU в дневное значение вошёл замер вне исходного трёхчасового окна" in late_cell["reason"]
        assert late_cell["source_observed_at"] == "2026-12-06T15:10:00Z"
        presentations = authenticated_buyer_presentation(rows=[["visited", "SKU:1|buyer_wallet_price_rub", 399],
            ["waiting", "SKU:2|buyer_wallet_price_rub", ""]], slots=slots, live_sources=live_sources, evaluator=evaluator)
        waiting = presentations["SKU:2|buyer_wallet_price_rub"][DAY]
        assert "budget_exhausted" in waiting["reason"] and "следующем плановом" in waiting["reason"]
        assert waiting["source_provenance"]["unvisited_nm_ids"] == [2]
        assert "Не проверено в этом окне" not in presentations["SKU:1|buyer_wallet_price_rub"][DAY]["reason"]
        source.authenticated_buyer_lookup[1].metric_observations = SimpleNamespace(**{
            key: SimpleNamespace(**value) for key, value in vars(source.authenticated_buyer_lookup[1])["metric_observations"].items()})
        hydrated = authenticated_buyer_presentation(rows=[["cached", "SKU:1|buyer_wallet_price_rub", 399]],
            slots=slots, live_sources=live_sources, evaluator=evaluator)
        assert hydrated["SKU:1|buyer_wallet_price_rub"][DAY]["source_observed_at"] == "2026-12-06T15:10:00Z"
        partial_status, partial_payload = _capture_live_source(source_key="wb_buyer_authenticated", temporal_slot="yesterday_closed",
            temporal_policy="dual_day", column_date=DAY, requested_nm_ids=[1, 2], loader=lambda: payload)
        candidate = dict(source_key="wb_buyer_authenticated", status=partial_status, payload=partial_payload,
                         column_date=DAY, temporal_slot="yesterday_closed")
        assert _is_valid_temporal_candidate(**candidate)
        partial_payload.items.append(partial_payload.items[0])
        assert not _is_valid_temporal_candidate(**candidate)
        partial_payload.items.pop()
        assert current_buyer_projection_scope() is None
        assert load_daily_projection(runtime, DAY, [1, 2], cutoff_at="2026-12-06T15:10:00Z")["covered_count"] == 2
        before = load_daily_projection(runtime, DAY, [1, 2], cutoff_at="2026-12-06T15:09:59.999999Z")
        assert before["items"][0]["price_measured_at"] == "2026-12-06T15:00:00Z"
        assert before["covered_count"] == 1
        try:
            freeze_daily_projection(runtime, publication_key="slot-15", business_date=DAY,
                                    requested_nm_ids=[1], cutoff_at="2026-12-06T15:10:00Z", slot_started_at="2026-12-06T15:05:00Z")
        except ValueError as error:
            assert "identity changed" in str(error)
        else:
            raise AssertionError("frozen denominator silently changed")
        published_rows = [[key, f"SKU:{nm}|{key}", next((item.get(key) for item in frozen["items"] if item["nm_id"] == nm), "")]
                          for nm in (1, 2) for key in ("buyer_wallet_price_rub", "buyer_nonwallet_price_rub", "effective_nonwallet_discount")]
        published_plan = {"date_columns": [DAY], "sheets": [{"sheet_name": "DATA_VITRINA", "rows": published_rows}],
            "metadata": {"server_cell_presentation": {row[1]: {DAY: {"frozen_input_digest": frozen["diagnostics"]["frozen_input_digest"]}}
                                                       for row in published_rows}}}
        with sqlite3.connect(db) as connection:
            connection.execute("CREATE TABLE sheet_vitrina_v1_ready_snapshots(plan_json TEXT,refreshed_at TEXT)")
            connection.execute("INSERT INTO sheet_vitrina_v1_ready_snapshots VALUES(?,?)", (json.dumps(published_plan), "2026-12-06T15:11:00Z"))
        sms = freeze_daily_projection(runtime, publication_key="sms-with-daily-values", business_date=DAY,
                requested_nm_ids=[1, 2], cutoff_at="2026-12-06T15:20:00Z", slot_started_at="2026-12-06T15:15:00Z",
                stage_result={"status": "partial", "reason": "two_factor_required", "pending_nm_ids": [1, 2], "item_states": [
                    {"nm_id": 1, "state": "pending", "reason": "two_factor_required", "attempted_at": "2026-12-06T15:15:01Z",
                     "last_observation_at": "2026-12-06T15:10:00Z", "origin_slot": "slot-sms", "run_id": "sms-reader"},
                    {"nm_id": 2, "state": "pending", "reason": "session_pause_tail", "attempted_at": "",
                     "last_observation_at": "2026-12-06T15:10:00.000001Z", "origin_slot": "slot-sms", "run_id": ""}]})
        assert sms["covered_count"] == 2 and sms["kind"] == "incomplete"
        assert sms["diagnostics"]["latest_attempt_reason_by_nm_id"]["1"] == "two_factor_required"
        assert sms["diagnostics"]["latest_attempt_measured_at_by_nm_id"]["2"] != "2026-12-06T15:15:01Z"
        assert sms["diagnostics"]["current_slot_item_states_by_nm_id"]["2"]["attempted_in_slot"] is False
        assert "stage_reason=two_factor_required" in projection_payload(sms, business_date=DAY).detail
        assert _same_price_variant({"currency": "RUB", "seller_size_ids": [2, 1]}, {"currency": "RUB", "seller_size_ids": [1, 2]})
        assert not _same_price_variant({"currency": "RUB", "seller_size_ids": [2, 1]}, {"currency": "RUB"})
        reorder_db = Path(directory) / "reordered.sqlite"
        sqlite3.connect(reorder_db).close()
        reorder_runtime = SimpleNamespace(db_path=reorder_db)
        record(reorder_runtime, "sizes-first", "2026-12-06T13:00:00Z", size=[1, 2])
        record(reorder_runtime, "sizes-reordered", "2026-12-06T13:10:00Z", seller_at="2026-12-06T13:00:00Z", size=[2, 1])
        assert load_daily_projection(reorder_runtime, DAY, [1])["items"][0]["effective_nonwallet_discount"] == 0.19057
        record(runtime, "variant", "2026-12-06T15:30:00Z", seller_at="2026-12-06T15:00:00Z", size=2)
        assert next(i for i in load_daily_projection(runtime, DAY, [1, 2])["items"] if i["nm_id"] == 1)["effective_nonwallet_discount"] is None
        # An unsuccessful first observation of a new profile invalidates the
        # entire previous generation, including untouched SKUs.
        with buyer_projection_scope(publication_key="zero-new-context", business_date=DAY,
                cutoff_at="2026-12-06T15:40:00Z", slot_started_at="2026-12-06T15:35:00Z",
                stage_result={"auth_run_reference": "new-auth", "profile_reference": "new-profile"}):
            zero_context_frozen = load_daily_projection(runtime, DAY, [1, 2])
            assert zero_context_frozen["covered_count"] == 0
        record(runtime, "new-profile", "2026-12-06T16:00:00Z", profile="p2", status="unavailable")
        assert load_daily_projection(runtime, DAY, [1, 2])["covered_count"] == 0
        record(runtime, "new-profile-good", "2026-12-06T16:10:00Z", profile="p2", nm=2)
        assert load_daily_projection(runtime, DAY, [1, 2])["covered_count"] == 1
        record(runtime, "new-auth-failed", "2026-12-06T16:20:00Z", auth="a2", profile="p2", status="unavailable")
        assert load_daily_projection(runtime, DAY, [1, 2])["covered_count"] == 0
        record(runtime, "new-auth-good", "2026-12-06T16:30:00Z", auth="a2", profile="p2", nm=2)
        record(runtime, "unbound-failed", "2026-12-06T16:40:00Z", auth="", profile="", status="unavailable")
        assert load_daily_projection(runtime, DAY, [1, 2])["covered_count"] == 0
        # Exact Yekaterinburg midnight is the next business day.
        record(runtime, "next-day", "2026-12-06T19:00:00Z", auth="a2", profile="p2", nm=1)
        assert load_daily_projection(runtime, DAY, [1, 2])["covered_count"] == 0
        with buyer_projection_scope(publication_key="next-day-current", business_date="2026-12-07",
                cutoff_at="2026-12-06T19:10:00Z", slot_started_at="2026-12-06T19:00:00Z"):
            preserved = load_daily_projection(runtime, DAY, [1, 2])
            assert preserved["items"] == frozen["items"]
            assert preserved["diagnostics"]["historical_policy"] == "preserve_exact_published_frozen_input"
        next_day = load_daily_projection(runtime, "2026-12-07", [1, 2])
        assert next_day["covered_count"] == 1 and next_day["items"][0]["account_identity"] == "unverified"
        # A pre-cutover published blank must stay blank until an explicit
        # restatement, even when v2 could recover an older usable discount.
        legacy_db = Path(directory) / "legacy.sqlite"
        sqlite3.connect(legacy_db).close()
        legacy_runtime = SimpleNamespace(db_path=legacy_db)
        record(legacy_runtime, "legacy-good", "2026-12-06T12:00:00Z")
        record(legacy_runtime, "legacy-skew", "2026-12-06T15:10:00Z", seller_at="2026-12-06T15:00:00Z")
        assert load_daily_projection(legacy_runtime, DAY, [1])["items"][0]["effective_nonwallet_discount"] == 0.19057
        plan = {"date_columns": [DAY], "sheets": [{"sheet_name": "DATA_VITRINA", "rows": [
            ["Wallet", "SKU:1|buyer_wallet_price_rub", 399],
            ["Nonwallet", "SKU:1|buyer_nonwallet_price_rub", 412],
            ["Discount", "SKU:1|effective_nonwallet_discount", ""]]}]}
        with sqlite3.connect(legacy_db) as connection:
            connection.execute("CREATE TABLE sheet_vitrina_v1_ready_snapshots(plan_json TEXT,refreshed_at TEXT)")
            connection.execute("INSERT INTO sheet_vitrina_v1_ready_snapshots VALUES(?,?)", (json.dumps(plan), "2026-12-06T18:00:00Z"))
        preserved = load_daily_projection(legacy_runtime, DAY, [1], preserve_historical=True)
        assert preserved["items"][0]["effective_nonwallet_discount"] is None
        assert preserved["items"][0]["price_measured_at"] == ""
        assert preserved["diagnostics"]["historical_policy"] == "preserve_published_day_explicit_restatement_required"
    print("wb_buyer_projection_smoke: OK")


if __name__ == "__main__":
    main()
