#!/usr/bin/env python3
"""Focused collector cadence, coverage, source isolation and publication tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps import sheet_vitrina_v1_spp_proxy_integration_smoke as vitrina  # noqa: E402
from apps.ff_stock_ledger_smoke import _seed_nomenclature  # noqa: E402
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime  # noqa: E402
from packages.application.stock_catalog_scope import StockCatalogScopeError  # noqa: E402
from apps.wb_buyer_authenticated_collect import (  # noqa: E402
    _recent_configured_slot, _requested_ids, _sanitize_seller_goods, collect_once, publish_once,
)
from packages.application.wb_buyer_authenticated_observations import (  # noqa: E402
    begin_run, finish_run, load_daily_projection, load_source_requested_nm_ids,
)


class Seller:
    def fetch(self, request):
        return {"data": {"listGoods": [{"nmID": request.nm_ids[0], "currencyIsoCode4217": "RUB", "vendorCode": "SECRET",
                 "discount": 87, "clubDiscount": 0, "sizes": [{"sizeID": 691548293,
                 "price": 1500, "discountedPrice": 195, "clubDiscountedPrice": 195,
                 "techSizeName": "private"}]}]}}


def _check_catalog_sweep(root: Path, *, mapped=False) -> None:
    runtime = RegistryUploadDbBackedRuntime(runtime_dir=root / "catalog")
    roster = list(range(1, 98))
    bundle = vitrina._bundle()
    template = bundle["config_v2"][0]
    bundle["config_v2"] = [{**template, "nm_id": nm, "display_name": f"Glass {nm}", "display_order": nm}
                           for nm in roster[:33]]
    assert runtime.ingest_bundle(bundle, activated_at=vitrina.ACTIVATED_AT).status == "accepted"
    try:
        _requested_ids(runtime)
    except StockCatalogScopeError:
        pass
    else:
        raise AssertionError("incomplete nomenclature silently limited collection to 33")
    # ID 1 exists only in the enabled registry. Include 37 No Frame and 21
    # retained hidden entries, exactly as the reporting catalog does.
    if mapped:
        runtime.save_nomenclature_items_atomic([
            dict(item_id=f"nom_{nm}", nm_id=nm, nomenclature_name=f"Glass {nm}", product_type="clear",
                 is_hidden=False, is_active=True, barcode=f"460{nm}", barcodes=[f"460{nm}"],
                 created_at="2026-11-30T04:00:00Z", updated_at="2026-11-30T04:00:00Z",
                 _catalog_patch=dict(assortment_change=dict(effective_date="2026-11-30", in_assortment=True)))
            for nm in roster])
    else:
        _seed_nomenclature(runtime, roster[1:])
    with sqlite3.connect(runtime.db_path) as conn:
        conn.execute("UPDATE sheet_vitrina_v1_nomenclature_items SET product_type='no_frame_clean' WHERE nm_id BETWEEN 40 AND 76")
        conn.execute("UPDATE sheet_vitrina_v1_nomenclature_items SET is_hidden=1 WHERE nm_id>=77")
    assert _requested_ids(runtime) == roster
    with patch("packages.application.wb_buyer_authenticated_observations.current_business_date_iso",
               return_value="2026-12-01"):
        assert load_source_requested_nm_ids(runtime, "2026-12-01") == (roster, "current_reporting_catalog")
    start = datetime(2026, 12, 1, 7, tzinfo=timezone.utc)
    now = start
    quotes = []
    batches = []

    class CatalogSeller:
        def fetch(self, request):
            quotes.append(list(request.nm_ids))
            return {"data": {"listGoods": [
                {"nmID": nm, "currencyIsoCode4217": "RUB", "sizes": [{"sizeID": nm, "price": 1000, "discountedPrice": 200}]}
                for nm in request.nm_ids
            ]}}

    def read(ids):
        batches.append(list(ids))
        return [{"nm_id": nm, "measured_at": now.isoformat(), "session_checked_at": now.isoformat(),
                 "status": "observed", "session_status": "authenticated_surface",
                 "authenticated_session_proof": True, "wallet_price": 140, "normal_price": 150,
                 "auth_run_reference": "fixture", "profile_reference": "fixture-profile"} for nm in ids]

    def tick(ids=roster, reader=read, slot="slot-one"):
        return collect_once(runtime, run_id=slot, requested_nm_ids=ids, buyer_read=reader,
                            seller_source=CatalogSeller(), now=lambda: now.isoformat())

    # Rows recorded before the new collector keep their exact dated denominator.
    begin_run(runtime, run_id="legacy", started_at="2026-11-30T10:00:00Z", requested_nm_ids=roster[:33])
    finish_run(runtime, run_id="legacy", finished_at="2026-11-30T10:01:00Z", status="completed")
    for index in range(3):
        now = start + timedelta(minutes=10 * index)
        result = tick(roster if index == 0 else [*roster, 98])
        assert result["requested_count"] == 97 and result["batch_count"] == [40, 40, 17][index]
        assert tick()["status"] == "already_collected"  # Same tick cannot start another browser.
    now += timedelta(minutes=10)
    assert tick()["status"] == "already_collected"
    assert quotes == batches and sum(batches, []) == roster
    frozen, source = load_source_requested_nm_ids(runtime, "2026-12-01")
    assert (frozen, source) == (roster, "frozen_collection_run")
    assert load_source_requested_nm_ids(runtime, "2026-11-30")[0] == roster[:33]
    projection = load_daily_projection(runtime, "2026-12-01", frozen)
    assert (projection["kind"], projection["covered_count"]) == ("success", 97)
    for item in projection["items"]:
        assert (item["buyer_wallet_price_rub"], item["buyer_nonwallet_price_rub"],
                item["effective_nonwallet_discount"]) == (140, 150, 0.25)

    entry = vitrina._build_entrypoint(runtime=runtime, now_factory=vitrina._MutableNowFactory(now.isoformat()),
                                      scenario=vitrina._SppProxyScenario(mode="valid"))
    result = entry._run_sheet_refresh(as_of_date="2026-11-30", log=None, execution_mode=vitrina.EXECUTION_MODE_AUTO_DAILY)
    assert result["status"] == "success", result
    ready = runtime.load_sheet_vitrina_ready_snapshot(as_of_date="2026-11-30")
    data = vitrina._data_rows(ready)
    for nm in roster:
        for metric, value in (("buyer_wallet_price_rub", 140), ("buyer_nonwallet_price_rub", 150),
                              ("effective_nonwallet_discount", 0.25), ("authenticated_spp", "")):
            assert vitrina._today_value(data[f"SKU:{nm}|{metric}"]) == value
    scope = ready.metadata["sku_catalog_scopes"]["day_scopes"]["2026-12-01"]
    if mapped:
        assert scope["working_nm_ids"] == roster
        assert vitrina._today_value(data["TOTAL|avg_effective_nonwallet_discount"]) == 0.25
    else:
        # This fixture also returns orders for two other IDs during collection.
        # Keep the original 97-price request, expose all new facts, and withhold
        # the assortment average until membership can be established.
        prior = ready.metadata["refresh_diagnostics"]["sku_catalog_scope_at_request"]["2026-12-01"]
        assert prior["candidate_nm_ids"] == roster
        assert scope["candidate_nm_ids"] == sorted(roster + vitrina.REQUESTED_NM_IDS)
        assert scope["unmapped_nm_ids"] == [1, *vitrina.REQUESTED_NM_IDS]
        assert scope["ordered_nm_ids"] == vitrina.REQUESTED_NM_IDS
        assert vitrina._today_value(data["TOTAL|avg_effective_nonwallet_discount"]) == ""
    status = next(sheet for sheet in ready.sheets if sheet.sheet_name == "STATUS")
    assert next(row for row in status.rows if row[0] == "wb_buyer_authenticated[today_current]")[7:9] == [97, 97]

    # New slots adopt catalog additions. An interrupted browser budget defers
    # untouched items; a real no-price result is terminal for this sweep.
    def cutoff(ids):
        observed = read(ids[:5])
        unavailable = [{**row, "status": "price_unavailable", "reason": "authenticated_price_unavailable"}
                       for row in read(ids[5:6])]
        return observed + unavailable + [
            {"nm_id": nm, "measured_at": now.isoformat(), "reason": "authenticated_price_batch_budget_exhausted"}
            for nm in ids[6:]
        ]

    next_roster = [*roster, 98]
    now = start + timedelta(hours=3)
    assert tick(next_roster, cutoff, "slot-two")["buyer_covered_count"] == 5
    first = quotes[-1]
    attempts = list(first[:6])
    for _ in range(3):
        now += timedelta(minutes=10)
        tick(next_roster, read, "slot-two")
        attempts.extend(batches[-1])
    assert sorted(attempts) == next_roster
    assert tick(next_roster, slot="slot-two")["status"] == "already_collected"
    assert load_source_requested_nm_ids(runtime, "2026-12-01")[0] == next_roster

    now = start + timedelta(hours=6)
    def login_required(ids):
        return [{"nm_id": nm, "measured_at": now.isoformat(), "reason": "buyer_login_required",
                 "auth_run_reference": "new-login", "profile_reference": "fixture-profile"} for nm in ids]
    assert tick(next_roster, login_required, "slot-three")["buyer_covered_count"] == 0
    now += timedelta(minutes=10)
    assert tick(next_roster, slot="slot-three")["status"] == "already_collected"
    assert load_daily_projection(runtime, "2026-12-01", next_roster)["covered_count"] == 0

    # An uncertain interruption after admission cannot issue another reader.
    begin_run(runtime, run_id="crashed", catalog_slot_id="crashed", started_at=now.isoformat(),
              requested_nm_ids=next_roster)
    now += timedelta(minutes=10)
    assert tick(next_roster, slot="crashed")["status"] == "previous_batch_unfinished"


def _check_midnight_and_failed_head(root: Path) -> None:
    db = root / "midnight.sqlite"
    sqlite3.connect(db).close()
    runtime = SimpleNamespace(db_path=db)
    roster = list(range(1, 66))
    started = "2026-11-27T18:59:55Z"
    measured = "2026-11-27T19:00:02Z"  # Midnight in the business timezone.
    def failures(ids):
        return [{"nm_id": nm, "measured_at": measured, "reason": (
            "authenticated_price_probe_failed" if index < 3 else "authenticated_price_batch_probe_failures"
        )} for index, nm in enumerate(ids)]
    result = collect_once(runtime, run_id="before-midnight", requested_nm_ids=roster, seller_source=Seller(),
                          buyer_read=failures, now=lambda: started)
    assert result["publication_business_dates"] == ["2026-11-28"]
    assert load_source_requested_nm_ids(runtime, "2026-11-28") == (roster, "frozen_collection_run")
    assert load_source_requested_nm_ids(runtime, "2026-11-29") == ([], "unknown_historical_roster")
    # A busy slot left just one batch; card-level failures have already used
    # their turn and cannot indefinitely starve the untouched tail.
    seen = []
    collect_once(runtime, run_id="after-midnight", requested_nm_ids=roster, seller_source=Seller(),
                 buyer_read=lambda ids: seen.extend(ids) or [], now=lambda: "2026-11-27T21:10:00Z")
    assert seen == list(range(4, 44))


def main() -> None:
    now = "2026-09-28T18:29:02+00:00"
    with TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / "operational.sqlite"
        sqlite3.connect(db).close()
        runtime = SimpleNamespace(db_path=db)
        sanitized = _sanitize_seller_goods(Seller().fetch(SimpleNamespace(nm_ids=[497416931])),
                                           [497416931], now)
        assert sanitized[497416931]["sizes"][0]["sizeID"] == 691548293
        assert "SECRET" not in str(sanitized) and "private" not in str(sanitized)
        buyer = {"nm_id": 497416931, "measured_at": now, "session_checked_at": now,
                 "status": "observed", "session_status": "authenticated_surface",
                 "authenticated_session_proof": True, "wallet_price": 139, "normal_price": 144,
                 "profile_reference": "opaque-profile", "auth_run_reference": "auth-one"}
        result = collect_once(runtime, run_id="collector-run-1", requested_nm_ids=[497416931, 497416932],
                              seller_source=Seller(), buyer_read=lambda ids: [buyer], now=lambda: now)
        assert result["status"] == "partial" and result["buyer_covered_count"] == 1
        assert result["effective_discount_covered_count"] == 1
        projection = load_daily_projection(runtime, "2026-09-28", [497416931, 497416932])
        assert projection["covered_count"] == 1 and projection["requested_count"] == 2
        assert projection["items"][0]["effective_nonwallet_discount"] == 0.261538
        assert projection["items"][0]["authenticated_spp"] is None
        assert projection["diagnostics"]["latest_attempt_reason_by_nm_id"]["497416932"] == "buyer_reader_failed"
        calls = []
        def post(url, payload, *, cookie, timeout):
            calls.append((url, payload, cookie, timeout))
            return {"job_id": "job-1", "status": "queued"}
        def poll(**kwargs):
            return {"status": "success"}
        receipt = publish_once(runtime, run_id="collector-run-1", business_date="2026-09-28",
                               cookie="fixture-cookie", post_json=post, poll_job=poll, now=lambda: now)
        assert receipt == {"status": "completed", "job_id": "job-1"}
        assert calls[0][1] == {"source_group_id": "wb_buyer_authenticated", "as_of_date": "2026-09-28"}
        assert publish_once(runtime, run_id="collector-run-1", business_date="2026-09-28",
                            cookie="fixture-cookie", post_json=post, poll_job=poll, now=lambda: now)["status"] == "already_completed"
        assert len(calls) == 1
        # Both prices reached the parent before child cleanup failed. They
        # remain facts, while the run and daily projection cannot claim a
        # completed healthy traversal.
        later = "2026-09-28T18:30:02+00:00"
        failed_cleanup_rows = [
            {**buyer, "nm_id": nm_id, "measured_at": later, "reader_lifecycle_status": "cleanup_failed"}
            for nm_id in (497416931, 497416932)
        ]
        failed_cleanup = collect_once(runtime, run_id="collector-run-cleanup-failed",
                                      requested_nm_ids=[497416931, 497416932],
                                      seller_source=Seller(), buyer_read=lambda _ids: failed_cleanup_rows,
                                      now=lambda: later)
        assert failed_cleanup["buyer_covered_count"] == 2
        assert failed_cleanup["status"] == "partial"
        assert failed_cleanup["reader_lifecycle_status"] == "cleanup_failed"
        assert load_daily_projection(runtime, "2026-09-28", [497416931, 497416932])["kind"] == "incomplete"
        # A later login context with zero observed prices must still request
        # a group publication so the old account's ready cells can be cleared.
        newest = "2026-09-28T18:31:02+00:00"
        new_context_rows = [{"nm_id": nm_id, "measured_at": newest,
                             "status": "price_unavailable", "reason": "buyer_reader_failed",
                             "session_status": "probe_error", "authenticated_session_proof": False,
                             }
                            for nm_id in (497416931, 497416932)]
        with patch("apps.wb_buyer_authenticated_collect.wb_buyer_chrome_price.current_context_references",
                   return_value={"profile_reference": "opaque-profile", "auth_run_reference": "auth-two"}):
            new_context = collect_once(runtime, run_id="collector-run-new-context-failed",
                                       requested_nm_ids=[497416931, 497416932],
                                       seller_source=Seller(), buyer_read=lambda _ids: new_context_rows,
                                       now=lambda: newest)
        assert new_context["buyer_covered_count"] == 0
        assert new_context["publication_business_dates"] == ["2026-09-28"]
        cleared = load_daily_projection(runtime, "2026-09-28", [497416931, 497416932])
        assert cleared["covered_count"] == 0 and cleared["diagnostics"]["current_auth_run_reference"] == "auth-two"
        assert publish_once(runtime, run_id="collector-run-new-context-failed", business_date="2026-09-28",
                            cookie="fixture-cookie", post_json=post, poll_job=poll, now=lambda: newest)["status"] == "completed"
        assert len(calls) == 2
        def lost_response(*_args, **_kwargs):
            raise TimeoutError("response may have been accepted")
        ambiguous = publish_once(runtime, run_id="ambiguous-run", business_date="2026-09-28",
                                 cookie="fixture-cookie", post_json=lost_response, poll_job=poll, now=lambda: now)
        assert ambiguous["status"] == "ambiguous"
        assert publish_once(runtime, run_id="ambiguous-run", business_date="2026-09-28",
                            cookie="fixture-cookie", post_json=post, poll_job=poll, now=lambda: now)["status"] == "ambiguous_previous_attempt"
        assert len(calls) == 2
        schedule = {"schedules": [{"id": "slot-one", "enabled": True, "local_time_hhmm": "23:00",
                   "timezone": "Asia/Yekaterinburg", "last_status": "error",
                   "last_due_at": "2026-09-28T18:00:00+00:00",
                   "last_finished_at": "2026-09-28T18:20:00+00:00"}]}
        (root / "sheet_vitrina_v1_auto_refresh_schedules.json").write_text(json.dumps(schedule))
        assert _recent_configured_slot(root, datetime(2026, 9, 28, 18, 29, tzinfo=timezone.utc)) == (
            "slot-one", "2026-09-28T18:00:00+00:00")
        assert _recent_configured_slot(root, datetime(2026, 9, 28, 19, 0, tzinfo=timezone.utc)) is None

        _check_catalog_sweep(root)
        with patch.object(vitrina, "REQUESTED_NM_IDS", [1, 2]):
            _check_catalog_sweep(root / "mapped", mapped=True)
        _check_midnight_and_failed_head(root)

        rotation_db = root / "rotation.sqlite"
        sqlite3.connect(rotation_db).close()
        rotation_runtime = SimpleNamespace(db_path=rotation_db)
        roster = list(range(1, 34))
        selections = []
        for index, timestamp in enumerate(("2026-09-28T18:00:00+00:00", "2026-09-28T18:10:00+00:00")):
            def budget_cutoff_reader(ids, at=timestamp):
                selections.append(list(ids))
                return [{**buyer, "nm_id": nm_id, "measured_at": at} for nm_id in ids[:9]]
            rotated = collect_once(rotation_runtime, run_id=f"due-slot-{index}",
                                   requested_nm_ids=roster, seller_source=Seller(),
                                   buyer_read=budget_cutoff_reader, now=lambda at=timestamp: at)
            assert rotated["requested_count"] == 33 and rotated["buyer_covered_count"] == 9
            assert rotated["status"] == "partial"
        assert selections[0][:9] == list(range(1, 10))
        assert selections[1][:9] == list(range(10, 19))
        assert load_daily_projection(rotation_runtime, "2026-09-28", roster)["covered_count"] == 18
    print("wb_buyer_authenticated_collect_smoke: OK")


if __name__ == "__main__":
    main()
