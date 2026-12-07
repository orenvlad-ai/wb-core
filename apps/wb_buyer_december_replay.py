#!/usr/bin/env python3
"""Private December 6 replay through actual old/new projection and publications.

Pass the verified gzip outside Git. Classified rows retain original time and
an opaque combined context token. No browser facts or historical times are
fabricated; a separately reconstructed disputed pair checks classification.
"""
from __future__ import annotations

import argparse
import csv
from decimal import Decimal
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import types

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps import sheet_vitrina_v1_spp_proxy_integration_smoke as fixture
from apps.ff_stock_ledger_smoke import _seed_nomenclature
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.wb_buyer_authenticated_observations import (
    append_observation, begin_run, buyer_projection_scope, classify_observation,
    finish_run, load_daily_projection,
)
from packages.application.web_vitrina_history_compiler import NativeDatedCompiler, digest
from packages.application.web_vitrina_history_store import HistoryStore
from packages.application.web_vitrina_history_http_read import read_history_page
from packages.application.web_vitrina_compact_table import CELL_FIELDS
from packages.application.web_vitrina_window_read_context import window_read_context

ARCHIVE_SHA = "423fb4f22c7a147f24ec48b1db5cd45df0183efe0f5af2afa657d8cb4c6bae86"
CONTROL_SHA = "430769556b2a43b2b822e9985af4e2cc6cfabc6f48171f6367800da1fe4a62f2"
KEYS = ("buyer_wallet_price_rub", "buyer_nonwallet_price_rub", "effective_nonwallet_discount")


def verify_control(path, inputs):
    assert hashlib.sha256(path.read_bytes()).hexdigest() == CONTROL_SHA, "control TSV checksum mismatch"
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream, delimiter="\t"))
    ids = [row["Артикул WB"] for row in rows]
    assert len(ids) == len(set(ids)) == 97 and set(ids) == set(inputs["sku_scope"])
    columns = ("Цена с кошельком, ₽", "Цена без кошелька, ₽", "Скидка без кошелька в витрине, %")
    for nm, row in zip(ids, rows):
        for metric, column in zip(KEYS, columns):
            raw = inputs["published_cells"][f"SKU:{nm}|{metric}"]
            expected = Decimal(row[column]) if row[column] else None
            actual = Decimal(str(raw)) if raw != "" else None
            if metric == KEYS[2] and actual is not None:
                actual *= 100
            assert actual == expected, (nm, column, expected, actual)
        scope = inputs["sku_scope"][nm]
        assert (row["Заказы за день, шт."] != "") == scope["orders_row_present"]
        if scope["orders_row_present"]:
            assert int(row["Заказы за день, шт."]) == scope["orders"]


def run(path: Path, baseline_ref: str, control_path: Path | None = None):
    data = path.read_bytes()
    assert hashlib.sha256(data).hexdigest() == ARCHIVE_SHA, "private fixture checksum mismatch"
    inputs = json.loads(gzip.decompress(data))
    if control_path is not None:
        verify_control(control_path, inputs)
    assert inputs["format"] == "wbc-spp-20261206-local-replay-v1"
    roster = sorted(int(nm) for nm in inputs["sku_scope"])
    active = sorted(int(nm) for nm, item in inputs["sku_scope"].items() if item["hypothetical_activity"]["state"] == "positive")
    zero = [item for item in inputs["sku_scope"].values() if item["orders_row_present"] and item["orders"] == 0 and item["wb_max_observed"] == item["fbs_single_warehouse_max_observed"] == 0]
    unknown = [item for item in inputs["sku_scope"].values() if not item["orders_row_present"]]
    assert (len(roster), len(active), len(zero), len(unknown)) == (97, 60, 34, 3)
    # Execute the unchanged baseline's actual function against the same imported
    # observations. This intentionally does not stand in for browser replay.
    baseline_sha = subprocess.check_output(["git", "rev-parse", baseline_ref], cwd=ROOT, text=True).strip()
    baseline_source = subprocess.check_output(["git", "show", baseline_sha + ":packages/application/wb_buyer_authenticated_observations.py"], cwd=ROOT, text=True)
    baseline = types.ModuleType("december_baseline")
    exec(compile(baseline_source, "baseline:" + baseline_sha, "exec"), baseline.__dict__)
    day = inputs["day"]
    cutoff, slot_start = day + "T18:59:59.999999Z", day + "T17:00:00Z"
    context = "verified-combined-context-" + inputs["observations"][0]["context_id"]
    with TemporaryDirectory(prefix="wb-buyer-december-replay-") as directory:
        runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(directory) / "runtime")
        bundle = fixture._bundle()
        bundle["bundle_version"] = "private_december_replay_v1"
        bundle["config_v2"] = [{"nm_id": nm, "enabled": True,
            "display_name": inputs["sku_scope"][str(nm)]["name"],
            "group": inputs["sku_scope"][str(nm)]["group"], "display_order": i}
            for i, nm in enumerate(roster, 1)]
        assert runtime.ingest_bundle(bundle, activated_at=fixture.ACTIVATED_AT).status == "accepted"
        _seed_nomenclature(runtime, roster)
        by_run = {}
        for observation in inputs["observations"]:
            by_run.setdefault(observation["run_id"], []).append(observation)
        for row in inputs["runs"]:
            begin_run(runtime, run_id=row["run_id"], started_at=row["started_at"], requested_nm_ids=row["roster"])
            for observation in by_run.get(row["run_id"], []):
                payload = {k: v for k, v in observation.items() if k not in {"run_id", "business_date", "has_auth_ref", "context_id"}}
                # The fixture redacts auth/profile to one combination hash.
                # Both labels below identify that exact combination; they make
                # no claim to recover either original reference or buyer ID.
                payload.update({"auth_run_reference": context, "profile_reference": context,
                                "currency": "RUB", "account_identity": "unverified"})
                append_observation(runtime, run_id=row["run_id"], observation=payload)
            finish_run(runtime, run_id=row["run_id"], finished_at=row["finished_at"], status=row["status"])
        old = baseline.load_daily_projection(runtime, day, roster)
        old_counts = {key: sum(item.get(key) is not None for item in old["items"]) for key in KEYS}
        assert list(old_counts.values()) == [60, 60, 59], old_counts
        for row_id, value in inputs["published_cells"].items():
            scope, metric = row_id.split("|")
            nm_id = int(scope[4:])
            actual = next((item.get(metric) for item in old["items"] if item["nm_id"] == nm_id), None)
            assert actual == (None if value == "" else value), (row_id, actual, value)
        boundary = inputs["seller_buyer_boundary"]
        disputed = classify_observation(nm_id=boundary["nm_id"], buyer={
            "status": "observed", "session_status": "authenticated_surface", "authenticated_session_proof": True,
            "measured_at": boundary["measured_at"], "wallet_price": boundary["buyer_wallet_price_rub"],
            "normal_price": boundary["buyer_nonwallet_price_rub"], "profile_reference": context,
            "auth_run_reference": context}, seller={"currency": "RUB", "measured_at": boundary["seller_measured_at"],
            "sizes": [{"sizeID": 1, "price": boundary["seller_discounted_price_rub"],
                       "discountedPrice": boundary["seller_discounted_price_rub"]}]})
        assert disputed["effective_nonwallet_discount"] is None and disputed["effective_discount_reason"] == boundary["reason"]
        with buyer_projection_scope(publication_key="december-explicit-local-v2", business_date=day,
                cutoff_at=cutoff, slot_started_at=slot_start,
                stage_result={"auth_run_reference": context, "profile_reference": context, "fixture_sha256": ARCHIVE_SHA}):
            new = load_daily_projection(runtime, day, roster)
            assert [sum(item.get(key) is not None for item in new["items"]) for key in KEYS] == [60, 60, 60]
            assert [new["diagnostics"]["metric_coverage"][key]["fresh_count"] for key in KEYS] == [36, 36, 35]
            item = next(item for item in new["items"] if item["nm_id"] == boundary["nm_id"])
            assert [item[key] for key in KEYS] == [399, 412, 0.19057]
            assert item["price_measured_at"] == boundary["measured_at"]
            assert item["discount_measured_at"] != item["price_measured_at"]
            assert load_daily_projection(runtime, day, roster) == new
            entrypoint = fixture._build_entrypoint(runtime=runtime,
                now_factory=fixture._MutableNowFactory(day + "T18:30:00Z"), scenario=fixture._SppProxyScenario(mode="valid"))
            result = entrypoint._run_sheet_refresh(as_of_date="2026-12-05", log=None,
                                                    execution_mode=fixture.EXECUTION_MODE_AUTO_DAILY)
            assert result["status"] == "success", result
        ready = runtime.load_sheet_vitrina_ready_snapshot(as_of_date="2026-12-05")
        cells = fixture._data_rows(ready)
        index = 2 + ready.date_columns.index(day)
        for nm in roster:
            expected = next((item for item in new["items"] if item["nm_id"] == nm), {})
            for key in KEYS:
                assert cells[f"SKU:{nm}|{key}"][index] == expected.get(key, ""), (nm, key)
        with window_read_context(runtime.db_path, runtime_dir=runtime.runtime_dir):
            compiler = NativeDatedCompiler(runtime, datetime.fromisoformat(day + "T18:30:00+00:00"), day, day,
                                            dependency_epoch="december-replay-v2")
            unit = compiler.compile(day)
            store = HistoryStore(Path(directory) / "history", max_rows=10000, max_reply_bytes=32 * 1024**2)
            vector = {"coverage": "complete_frozen_native_v1", "epoch": "december-replay-v2", "dates": {day: digest(unit)}}
            published = store.update(vector=vector, catalog=compiler.catalog, compile_day=lambda _: unit, revalidate=lambda: vector)
            assert published["status"] == "published", published
        by_nm = {row["nm_id"]: row for row in new["items"]}
        requested = [f"SKU:{nm}|{metric}" for nm in roster for metric in KEYS]
        history = store.read(date_from=day, date_to=day, scope="sku", row_ids=requested, limit=len(requested))
        assert {row["row_id"] for row in history["rows"]} == set(requested)
        for row in history["rows"]:
            scope, key = row["row_id"].split("|")
            expected = by_nm.get(int(scope[4:]), {})
            facts = dict(zip(CELL_FIELDS, row["cells"][day]))
            value = None if facts["value"] == "" else facts["value"]
            assert value == expected.get(key), (row["row_id"], facts["value"], expected.get(key))
            if expected.get(key) is None:
                continue
            stamp = expected["discount_measured_at" if key == KEYS[2] else "price_measured_at"]
            reference = expected["discount_observation_reference" if key == KEYS[2] else "price_observation_reference"]
            assert facts["quantity_source_observed_at"] == stamp
            proof = row["source_provenance_by_date"][day]
            assert proof["source_key"] == "wb_buyer_authenticated"
            assert proof["metric_observations"][0]["observation_reference"] == reference
            assert proof["frozen_input_digest"] == new["diagnostics"]["frozen_input_digest"]
        # Existing compact width and day digest remain unchanged without the
        # optional sidecar. No null field is appended to historical cells.
        assert all(len(cell) == 16 for cell in unit["cells"].values())
        response = read_history_page(store, date_from=day, date_to=day, scope="sku", limit=10000)
        # Same source metadata reaches the published HTTP representation.
        encoded = json.dumps(response)
        assert "source_provenance_by_date" in encoded and item["discount_observation_reference"] in encoded
        report = {"fixture_sha256": ARCHIVE_SHA, "baseline_sha": baseline_sha,
                  "candidate_sha": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                  "candidate_worktree_dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip()),
                  "candidate_diff_sha256": hashlib.sha256(subprocess.check_output(["git", "diff", "HEAD"], cwd=ROOT)).hexdigest(),
                  "fixture_limits": inputs["limits"], "catalog_sku": 97, "active_sku": 60,
                  "known_zero_orders_and_observed_stocks": len(zero), "missing_orders_rows": len(unknown),
                  "baseline_daily_counts": old_counts, "new_daily_counts": {key: 60 for key in KEYS},
                  "latest_slot_counts": {key: new["diagnostics"]["metric_coverage"][key]["fresh_count"] for key in KEYS},
                  "disputed_sku": {"nm_id": item["nm_id"], **{key: item[key] for key in KEYS},
                      "price_measured_at": item["price_measured_at"], "discount_measured_at": item["discount_measured_at"]},
                  "baseline_published_cells_verified": len(inputs["published_cells"]),
                  "tsv_sha256": CONTROL_SHA if control_path is not None else None,
                  "tsv_published_cells_verified": len(requested) if control_path is not None else 0,
                  "ready_cells_verified": len(requested), "history_cells_verified": len(history["rows"]),
                  "ready_and_history_cells_verified": True, "history_provenance_readback": True,
                  "frozen_input_digest": new["diagnostics"]["frozen_input_digest"], "history_day_digest": digest(unit)}
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--baseline-ref", default="origin/main")
    parser.add_argument("--control-tsv", type=Path, help="verified private 97-SKU control outside Git")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    result = run(args.fixture, args.baseline_ref, args.control_tsv)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    from packages.procedure_journal import cli_scope

    with cli_scope("wb_buyer_december_replay"):
        main()
