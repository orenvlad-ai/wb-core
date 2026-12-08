#!/usr/bin/env python3
"""Bounded, forward-only authenticated buyer price collection.

The configured Web Vitrina slots control cadence, independent of refresh
outcomes for other sources. This worker fetches its own official seller quote,
never edits seller prices, launches the SPP tester or uses an anonymous card.
"""

from __future__ import annotations

import argparse
from datetime import datetime, time as clock_time, timedelta, timezone
import hashlib
import json
import os
import sqlite3
from pathlib import Path
import sys
from typing import Any, Mapping
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps import wb_buyer_chrome_price, wb_buyer_chrome_runtime  # noqa: E402
from apps.sheet_vitrina_v1_auto_refresh_tick import (  # noqa: E402
    _build_web_auth_cookie, _poll_job, _post_json, _read_env_file,
)
from packages.application.wb_buyer_cycle_stage import legacy_refusal as buyer_legacy_refusal
from packages.application.business_data_cycle_dispatch import selected  # noqa: E402
from packages.application.business_data_heavy_admission import HeavyAdmissionBusy, heavy_admitted  # noqa: E402
from packages.adapters.prices_snapshot_block import HttpBackedPricesSnapshotSource  # noqa: E402
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime  # noqa: E402
from packages.application.sheet_vitrina_v1_auto_refresh import SheetVitrinaV1AutoRefreshSchedulesBlock  # noqa: E402
from packages.application.wb_buyer_authenticated_observations import (  # noqa: E402
    append_observation, begin_publication, begin_run, classify_observation,
    finish_publication, finish_run, load_active_requested_nm_ids, plan_catalog_batch,
)
from packages.business_time import business_date_from_timestamp  # noqa: E402
from packages.contracts.prices_snapshot_block import PricesSnapshotRequest  # noqa: E402


HOSTED_RUNTIME = Path("/opt/wb-core-runtime/state")
MAX_CHROME_ROWS = 40
MIN_AFTER_SLOT_SECONDS = 5 * 60
MAX_AFTER_SLOT_SECONDS = 45 * 60


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_seller_goods(payload: Mapping[str, Any], wanted: list[int], measured_at: str) -> dict[int, dict[str, Any]]:
    data = payload.get("data")
    goods = data.get("listGoods") if isinstance(data, Mapping) else None
    if not isinstance(goods, list):
        return {}
    result: dict[int, dict[str, Any]] = {}
    wanted_set = set(wanted)
    for good in goods:
        if not isinstance(good, Mapping) or type(good.get("nmID")) is not int or good["nmID"] not in wanted_set:
            continue
        sizes = good.get("sizes")
        if not isinstance(sizes, list) or len(sizes) > 40:
            continue
        safe_sizes = []
        for size in sizes:
            if not isinstance(size, Mapping):
                safe_sizes = []
                break
            safe_sizes.append({key: size.get(key) for key in ("sizeID", "price", "discountedPrice", "clubDiscountedPrice")})
        result[good["nmID"]] = {
            "measured_at": measured_at, "currency": good.get("currencyIsoCode4217"), "discount": good.get("discount"),
            "clubDiscount": good.get("clubDiscount"), "sizes": safe_sizes,
        }
    return result


def _requested_ids(runtime: RegistryUploadDbBackedRuntime) -> list[int]:
    return load_active_requested_nm_ids(runtime)


def _recent_configured_slot(runtime_dir: Path, now: datetime) -> tuple[str, str] | None:
    """Follow configured cadence without depending on unrelated refresh success."""
    schedules = SheetVitrinaV1AutoRefreshSchedulesBlock(runtime_dir=runtime_dir).build_payload().get("schedules") or []
    candidates = []
    next_slots = []
    cycle_managed = selected(runtime_dir)
    for schedule in schedules:
        if not isinstance(schedule, Mapping) or not schedule.get("enabled", True):
            continue
        schedule_id = str(schedule.get("id") or "")
        try:
            hour, minute = (int(part) for part in str(schedule.get("local_time_hhmm") or "").split(":"))
            zone = ZoneInfo(str(schedule.get("timezone") or "Asia/Yekaterinburg"))
            local_now = now.astimezone(zone)
            due_local = datetime.combine(local_now.date(), clock_time(hour, minute), tzinfo=zone)
            if due_local > local_now:
                due_local -= timedelta(days=1)
            due = due_local.astimezone(timezone.utc)
        except (ValueError, TypeError, KeyError):
            continue
        next_slots.append((due_local + timedelta(days=1)).astimezone(timezone.utc))
        age = (now - due).total_seconds()
        if schedule_id and (age >= 0 if cycle_managed else MIN_AFTER_SLOT_SECONDS <= age <= MAX_AFTER_SLOT_SECONDS):
            candidates.append((due, schedule_id, due.isoformat()))
    # Reserve a full ten-minute tick before the next configured cycle. The
    # browser parent already bounds its read plus forced cleanup to 485s.
    if not candidates or (cycle_managed and (min(next_slots) - now).total_seconds() < 600):
        return None
    due, schedule_id, due_at = max(candidates)
    age = (now - due).total_seconds()
    # Selected cycles can own heavy work for ~90 minutes. Keep this exact
    # slot eligible until the next configured slot, never queue old slots.
    # Selecting latest before the minimum delay also retires the old slot
    # immediately when its successor arrives.
    if MIN_AFTER_SLOT_SECONDS <= age and (cycle_managed or age <= MAX_AFTER_SLOT_SECONDS):
        return schedule_id, due_at
    return None


def _run_id(schedule_id: str, due_at: str) -> str:
    digest = hashlib.sha256(f"{schedule_id}|{due_at}".encode()).hexdigest()[:24]
    return f"buyer-auth-obs-{digest}"


def collect_once(
    runtime: RegistryUploadDbBackedRuntime, *, run_id: str, requested_nm_ids: list[int],
    seller_source: Any = None, buyer_read: Any = None, now: Any = _utc_now,
) -> dict[str, Any]:
    """Admit before consuming the run identity or starting any real reader."""
    runtime_dir = Path(getattr(runtime, "runtime_dir", Path(runtime.db_path).parent))
    try:
        with heavy_admitted(runtime_dir, operation="buyer-authenticated-collect"):
            refusal = buyer_legacy_refusal(runtime_dir)
            if refusal:
                return refusal
            return _collect_once(runtime, run_id=run_id, requested_nm_ids=requested_nm_ids,
                                 seller_source=seller_source, buyer_read=buyer_read, now=now)
    except HeavyAdmissionBusy:
        return {"status": "skipped_heavy_busy"}


def _collect_once(
    runtime: RegistryUploadDbBackedRuntime, *, run_id: str, requested_nm_ids: list[int],
    seller_source: Any = None, buyer_read: Any = None, now: Any = _utc_now,
) -> dict[str, Any]:
    """Record this batch and save its unvisited tail for the next timer tick."""
    refusal = buyer_legacy_refusal(Path(getattr(runtime, "runtime_dir", Path(runtime.db_path).parent)))
    if refusal:
        return refusal
    from packages.application.wb_buyer_cycle_stage import managed_slot_already_accepted
    if managed_slot_already_accepted(runtime, now()):
        return {'status': 'managed_slot_already_accepted'}
    if not requested_nm_ids:
        return {"status": "no_active_skus", "requested_count": 0}
    if getattr(runtime, "runtime_dir", None) == HOSTED_RUNTIME:
        # This append-only source is small, but must preserve the same root
        # reserve as the durable Chrome profile even before the browser starts.
        estimated_peak = 65_536 * len(requested_nm_ids)
        if wb_buyer_chrome_runtime._available(Path("/")) - estimated_peak < wb_buyer_chrome_runtime._root_reserve():
            return {"status": "storage_reserve", "requested_count": len(requested_nm_ids)}
    started_at = now()
    slot_id = run_id
    run_id, requested_nm_ids, pending = plan_catalog_batch(runtime, slot_id, requested_nm_ids, started_at)
    if pending is None:
        return {"status": "previous_batch_unfinished", "run_id": run_id}
    if not pending:
        return {"status": "already_collected", "run_id": run_id}
    batch_ids = pending[:MAX_CHROME_ROWS]
    business_date = begin_run(runtime, run_id=run_id, started_at=started_at,
                              requested_nm_ids=requested_nm_ids, catalog_slot_id=slot_id)
    source = seller_source or HttpBackedPricesSnapshotSource()
    reader = buyer_read or (lambda ids: wb_buyer_chrome_price.read_prices(ids, runtime_dir=runtime.runtime_dir))
    seller: dict[int, dict[str, Any]] = {}
    seller_status = "unavailable"
    try:
        raw = source.fetch(PricesSnapshotRequest(snapshot_type="current", snapshot_date=business_date,
                                                 nm_ids=batch_ids))
        seller = _sanitize_seller_goods(raw, batch_ids, now())
        seller_status = "observed" if seller else "unavailable"
    except Exception:
        # Official adapter exceptions can include raw HTTP response bodies.
        # Never log or persist them; buyer observations remain useful alone.
        seller_status = "unavailable"
    buyer_rows: dict[int, dict[str, Any]] = {}
    try:
        for row in reader(batch_ids):
            if isinstance(row, dict) and type(row.get("nm_id")) is int and row["nm_id"] in batch_ids:
                buyer_rows.setdefault(row["nm_id"], row)
    except Exception:
        pass  # Missing requested rows are explicitly persisted below.
    observed_count = 0
    effective_count = 0
    attempted_dates: set[str] = set()
    reader_lifecycle = "clean"
    status = "partial"
    deferred = []
    stop_slot = False
    try:
        # A reader can reject before launching Chrome (busy, reserve, orphan).
        # Still record the current opaque login generation on its unavailable
        # rows, so a failed first read after relogin invalidates older prices.
        fallback_references = wb_buyer_chrome_price.current_context_references()
        for nm_id in batch_ids:
            row = buyer_rows.get(nm_id)
            if row is None:
                row = {"nm_id": nm_id, "measured_at": now(), "status": "price_unavailable", "reason": "buyer_reader_failed",
                       "session_status": "probe_error", "authenticated_session_proof": False}
            row = {**fallback_references, **row}
            observation = classify_observation(nm_id=nm_id, buyer=row, seller=seller.get(nm_id))
            append_observation(runtime, run_id=run_id, observation=observation)
            # A new login context with zero measured prices must still clear
            # previously published prices from the prior context.
            attempted_dates.add(business_date_from_timestamp(observation["measured_at"]))
            if observation["reader_lifecycle_status"] != "clean":
                reader_lifecycle = observation["reader_lifecycle_status"]
            reason = observation["reason"]
            if reason in {"authenticated_price_batch_budget_exhausted", "authenticated_price_batch_probe_failures",
                          "authenticated_price_batch_incomplete", "buyer_reader_failed"}:
                deferred.append(nm_id)
            elif reason and reason not in {"authenticated_price_unavailable", "authenticated_price_probe_failed"}:
                # A session, profile or storage failure is shared by every card.
                stop_slot = True
            observed_count += observation["status"] == "observed"
            effective_count += observation["effective_nonwallet_discount"] is not None
        if effective_count == len(batch_ids) and reader_lifecycle == "clean":
            status = "completed" if len(batch_ids) == len(requested_nm_ids) else "batch_completed"
        remaining = pending[len(batch_ids):] + deferred
        if (stop_slot or reader_lifecycle != "clean" or len(deferred) == len(batch_ids)
                or all(row.get("reason") == "authenticated_price_probe_failed" for row in buyer_rows.values())):
            remaining = []
    except BaseException:
        finish_run(runtime, run_id=run_id, finished_at=now(), status="error")
        raise
    finish_run(runtime, run_id=run_id, finished_at=now(), status=status, remaining_nm_ids=remaining)
    return {"status": status, "run_id": run_id, "business_date": business_date, "batch_count": len(batch_ids),
            "requested_count": len(requested_nm_ids), "buyer_covered_count": observed_count,
            "effective_discount_covered_count": effective_count, "seller_status": seller_status,
            "reader_lifecycle_status": reader_lifecycle, "publication_business_dates": sorted(attempted_dates)}


def publish_once(runtime: RegistryUploadDbBackedRuntime, *, run_id: str, business_date: str,
                 base_url: str = "http://127.0.0.1:8765", cookie: str,
                 post_json: Any = _post_json, poll_job: Any = _poll_job,
                 now: Any = _utc_now) -> dict[str, str]:
    """Use the existing Web Vitrina group job and its CAS merge, once per run/date."""
    if selected(Path(getattr(runtime, "runtime_dir", Path(runtime.db_path).parent))):
        return {"status": "cycle_managed"}
    fresh, previous_status = begin_publication(runtime, run_id=run_id, business_date=business_date, requested_at=now())
    if not fresh:
        return {"status": "already_completed" if previous_status == "completed" else "ambiguous_previous_attempt"}
    status, job_id = "ambiguous", ""
    try:
        launched = post_json(
            base_url + "/v1/sheet-vitrina-v1/web-vitrina/group-refresh",
            {"source_group_id": "wb_buyer_authenticated", "as_of_date": business_date},
            cookie=cookie, timeout=60,
        )
        job_id = str(launched.get("job_id") or "")[:100]
        if launched.get("single_flight") and not job_id:
            status = "blocked"
        elif job_id:
            terminal = poll_job(base_url=base_url, job_path="/v1/sheet-vitrina-v1/job",
                                job_id=job_id, cookie=cookie, timeout_seconds=900, poll_seconds=5)
            status = "completed" if str(terminal.get("status") or "").lower() in {"success", "completed"} else "error"
        else:
            status = "completed" if str(launched.get("status") or "").lower() in {"success", "completed"} else "ambiguous"
    except Exception:
        # The POST may have reached the server. No automatic repeat.
        status = "ambiguous"
    finally:
        finish_publication(runtime, run_id=run_id, business_date=business_date,
                           status=status, job_id=job_id, completed_at=now())
    return {"status": status, "job_id": job_id}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-dir", default=str(HOSTED_RUNTIME))
    parser.add_argument("--tick", action="store_true")
    parser.add_argument("--run-now", action="store_true")
    args = parser.parse_args()
    if args.tick == args.run_now:
        parser.error("choose exactly one of --tick and --run-now")
    os.environ.update({key: value for key, value in _read_env_file(Path("/opt/wb-ai/.env")).items() if key not in os.environ})
    runtime_dir = Path(args.runtime_dir)
    refusal = buyer_legacy_refusal(runtime_dir)
    if refusal:
        print(json.dumps(refusal))
        return 0
    due = None
    if args.tick:
        due = _recent_configured_slot(runtime_dir, datetime.now(timezone.utc))
        if due is None:
            print(json.dumps({"status": "no_recent_configured_slot"}))
            return 0
        run_id = _run_id(*due)
    else:
        run_id = "buyer-auth-obs-manual-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    try:
        # Constructor/store provisioning and roster access belong to the same
        # lease as Chrome and all observation writes. Never hold this lease
        # while launching or polling the independent legacy publication job.
        with heavy_admitted(runtime_dir, operation="buyer-authenticated-collect"):
            refusal = buyer_legacy_refusal(runtime_dir)
            if refusal:
                print(json.dumps(refusal))
                return 0
            runtime = RegistryUploadDbBackedRuntime(runtime_dir)
            roster = _requested_ids(runtime)
            if due is not None and _recent_configured_slot(runtime_dir, datetime.now(timezone.utc)) != due:
                print(json.dumps({"status": "no_recent_configured_slot"}))
                return 0
            result = collect_once(runtime, run_id=run_id, requested_nm_ids=roster)
    except HeavyAdmissionBusy:
        print(json.dumps({"status": "skipped_heavy_busy"}))
        return 0
    except Exception as error:
        # SQLite details, WB payloads and exception strings are never emitted.
        if isinstance(error, sqlite3.IntegrityError) and "wb_buyer_authenticated_runs.run_id" in str(error):
            print(json.dumps({"status": "already_collected", "run_id": run_id}))
            return 0
        print(json.dumps({"status": "collector_failed", "stage": "persist_or_read", "error_class": type(error).__name__}))
        return 1
    print(json.dumps(result, separators=(",", ":")))
    if result["status"] == "storage_reserve":
        return 1
    if result.get("publication_business_dates") and selected(runtime_dir):
        print(json.dumps({"publication_status": "cycle_managed", "run_id": result["run_id"]}))
        return 0
    if result.get("publication_business_dates"):
        cookie = _build_web_auth_cookie(os.environ, required=True)
        all_ok = True
        for publication_date in result["publication_business_dates"]:
            published = publish_once(runtime, run_id=result["run_id"], business_date=publication_date, cookie=cookie)
            print(json.dumps({"publication_status": published["status"], "run_id": result["run_id"],
                              "business_date": publication_date, "job_id": published.get("job_id", "")}, separators=(",", ":")))
            all_ok &= published["status"] in {"completed", "already_completed"}
        return 0 if all_ok else 1
    return 0


from packages.application.business_data_procedure_admission import guard_cli

main = guard_cli(default_runtime='.runtime/registry_upload')(main)


if __name__ == "__main__":
    raise SystemExit(main())
