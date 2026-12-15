"""Dry-run promo campaign archive artifact integrity smoke."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.application.promo_campaign_archive import (  # noqa: E402
    ARTIFACT_STATE_AMBIGUOUS_DATE,
    ARTIFACT_STATE_COMPLETE,
    ARTIFACT_STATE_CORRUPTED,
    ARTIFACT_STATE_ENDED_WITHOUT_DOWNLOAD,
    ARTIFACT_STATE_METADATA_ONLY,
    ARTIFACT_STATE_WORKBOOK_WITHOUT_METADATA,
    audit_promo_campaign_archive,
    materialize_promo_result_from_archive,
    promo_campaign_rows_archive_path,
    promo_campaign_rows_manifest_path,
    promo_campaign_archive_root,
    sync_promo_campaign_archive,
)
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime  # noqa: E402
from packages.contracts.prices_snapshot_block import PricesSnapshotItem, PricesSnapshotSuccess  # noqa: E402
from packages.contracts.promo_xlsx_collector_block import PromoMetadata  # noqa: E402


def main() -> None:
    _assert_known_missing_campaign_survives_bad_later_capture()
    _assert_new_workbook_cannot_certify_earlier_dates()
    _assert_revised_workbook_cannot_reuse_old_observation_date()
    with TemporaryDirectory(prefix="promo-campaign-archive-integrity-") as tmp:
        runtime_dir = Path(tmp) / "runtime"
        _write_promo_fixture(
            runtime_dir=runtime_dir,
            run_name="2026-04-26__complete",
            promo_folder="1001__2001__complete",
            promo_id=1001,
            period_id=2001,
            title="Complete artifact",
            confidence="high",
            workbook_kind="valid",
        )
        _write_promo_fixture(
            runtime_dir=runtime_dir,
            run_name="2026-04-26__metadata-only",
            promo_folder="1002__2002__metadata-only",
            promo_id=1002,
            period_id=2002,
            title="Metadata only artifact",
            confidence="high",
            workbook_kind="missing",
        )
        _write_promo_fixture(
            runtime_dir=runtime_dir,
            run_name="2026-04-26__ambiguous",
            promo_folder="1003__2003__ambiguous",
            promo_id=1003,
            period_id=2003,
            title="Ambiguous artifact",
            confidence="low",
            workbook_kind="valid",
        )
        _write_promo_fixture(
            runtime_dir=runtime_dir,
            run_name="2026-04-26__corrupted",
            promo_folder="1004__2004__corrupted",
            promo_id=1004,
            period_id=2004,
            title="Corrupted artifact",
            confidence="high",
            workbook_kind="corrupted",
        )
        _write_promo_fixture(
            runtime_dir=runtime_dir,
            run_name="2026-04-26__ended-no-download",
            promo_folder="1005__pending__ended-no-download",
            promo_id=1005,
            period_id=None,
            title="Ended without download artifact",
            confidence="high",
            workbook_kind="missing",
            ui_status="ended",
            download_action_state="absent",
        )
        sync_summary = sync_promo_campaign_archive(runtime_dir)
        orphan_dir = promo_campaign_archive_root(runtime_dir) / "orphan-workbook"
        orphan_dir.mkdir(parents=True, exist_ok=True)
        _write_valid_workbook(orphan_dir / "workbook.xlsx")

        audit = audit_promo_campaign_archive(runtime_dir, deep_workbook_check=True)
        counts = audit.get("artifact_state_counts") or {}
        expected = {
            ARTIFACT_STATE_COMPLETE: 1,
            ARTIFACT_STATE_METADATA_ONLY: 1,
            ARTIFACT_STATE_AMBIGUOUS_DATE: 1,
            ARTIFACT_STATE_CORRUPTED: 1,
            ARTIFACT_STATE_ENDED_WITHOUT_DOWNLOAD: 1,
            ARTIFACT_STATE_WORKBOOK_WITHOUT_METADATA: 1,
        }
        for state, expected_count in expected.items():
            actual = int(counts.get(state, 0) or 0)
            if actual != expected_count:
                raise AssertionError(f"{state}: expected {expected_count}, got {actual}: {audit}")
        if int(audit.get("validation_failed_count") or 0) != 5:
            raise AssertionError(f"expected 5 validation failures, got {audit}")
        if int(audit.get("non_materializable_expected_count") or 0) != 1:
            raise AssertionError(f"expected one expected non-materializable artifact, got {audit}")
        if len(audit.get("failure_examples") or []) != 5:
            raise AssertionError(f"expected compact failure examples, got {audit}")
        _assert_mixed_invalid_archive_stays_incomplete(
            runtime_dir=runtime_dir,
            sync_summary=sync_summary,
        )
        _assert_expected_non_materializable_is_not_fatal(Path(tmp) / "case-a")
        _assert_true_artifact_loss_remains_fatal(Path(tmp) / "case-b")
        _assert_only_expected_non_materializable_stays_incomplete(Path(tmp) / "case-c")
        _assert_normalized_rows_replay_without_workbook(Path(tmp) / "case-d")
        _assert_pending_metadata_duplicate_does_not_block_replay(Path(tmp) / "case-e")
        _assert_announcement_is_date_scoped(Path(tmp) / "case-f")
        print(
            "promo campaign archive integrity smoke passed: "
            f"states={counts}; validation_failed_count={audit.get('validation_failed_count')}"
        )


def _assert_mixed_invalid_archive_stays_incomplete(
    *,
    runtime_dir: Path,
    sync_summary,
) -> None:
    result = materialize_promo_result_from_archive(
        runtime_dir=runtime_dir,
        snapshot_date="2026-04-26",
        requested_nm_ids=[123456],
        sync_summary=sync_summary,
        diagnostics={},
    )
    if result.kind != "incomplete":
        raise AssertionError(f"invalid campaign artifacts must keep materialization incomplete, got {result}")
    result_diagnostics = result.diagnostics
    summary = result_diagnostics.get("artifact_validation_summary") or {}
    if int(summary.get("validation_failed_count") or 0) != 4:
        raise AssertionError(f"expected 4 covering validation failures, got {result_diagnostics}")
    if int(summary.get("fatal_missing_artifact_count") or 0) != 3:
        raise AssertionError(f"expected 3 fatal covering validation failures, got {result_diagnostics}")
    if int(summary.get("non_materializable_expected_count") or 0) != 1:
        raise AssertionError(f"expected one expected non-materializable covering campaign, got {result_diagnostics}")
    missing_campaigns = result_diagnostics.get("missing_campaign_artifacts") or []
    if len(missing_campaigns) != 4:
        raise AssertionError(f"expected campaign-level missing artifacts, got {result_diagnostics}")
    fatal_campaigns = result_diagnostics.get("fatal_missing_artifacts") or []
    if len(fatal_campaigns) != 3:
        raise AssertionError(f"expected only true failures in fatal diagnostics, got {result_diagnostics}")
    ended = [
        item
        for item in (result_diagnostics.get("expected_non_materializable_artifacts") or [])
        if item.get("artifact_state") == ARTIFACT_STATE_ENDED_WITHOUT_DOWNLOAD
    ]
    if not ended or ended[0].get("workbook_required") is not False:
        raise AssertionError(f"ended no-download campaign must not require workbook, got {result_diagnostics}")


def _assert_expected_non_materializable_is_not_fatal(runtime_dir: Path) -> None:
    for idx, promo_id in enumerate((2101, 2102, 2103), start=1):
        _write_promo_fixture(
            runtime_dir=runtime_dir,
            run_name=f"2026-04-26__complete-{idx}",
            promo_folder=f"{promo_id}__{3100 + idx}__complete",
            promo_id=promo_id,
            period_id=3100 + idx,
            title=f"Complete artifact {idx}",
            confidence="high",
            workbook_kind="valid",
        )
    _write_promo_fixture(
        runtime_dir=runtime_dir,
        run_name="2026-04-26__ended-no-download-2242",
        promo_folder="2242__pending__повышаем-заказы-автоматические-скидки",
        promo_id=2242,
        period_id=None,
        title="Повышаем заказы: автоматические скидки",
        confidence="high",
        workbook_kind="missing",
        ui_status="ended",
        download_action_state="absent",
    )
    _write_price_truth(runtime_dir=runtime_dir, snapshot_date="2026-04-26", nm_id=123456, discounted_price=900)
    result = materialize_promo_result_from_archive(
        runtime_dir=runtime_dir,
        snapshot_date="2026-04-26",
        requested_nm_ids=[123456],
        sync_summary=sync_promo_campaign_archive(runtime_dir),
        diagnostics={},
    )
    if result.kind != "success":
        raise AssertionError(f"expected non-materializable campaign must not make payload incomplete, got {result}")
    if result.covered_count != 1 or len(result.items) != 1:
        raise AssertionError(f"usable campaigns must materialize requested rows, got {result}")
    item = result.items[0]
    if item.promo_count_by_price != 3.0 or item.promo_participation != 1.0 or item.promo_entry_price_best != 999.0:
        raise AssertionError(f"expected values from three usable campaigns only, got {item}")
    from packages.application import promo_observations as promo
    accepted = promo.index_report(result)
    for metric, expected_value in ((promo.AVERAGE, 999), ("total_" + promo.COUNT, 3), ("total_" + promo.MATCH, 1)):
        value, proof = promo.aggregate(metric, [123456], accepted)
        assert value == expected_value and not proof["missing_nm_ids"], (metric, proof)
    diagnostics = result.diagnostics
    summary = diagnostics.get("artifact_validation_summary") or {}
    if int(summary.get("fatal_missing_artifact_count") or 0) != 0:
        raise AssertionError(f"ended/no-download must not be fatal, got {diagnostics}")
    if int(summary.get("non_materializable_expected_count") or 0) != 1:
        raise AssertionError(f"expected ended/no-download diagnostic count, got {diagnostics}")
    if int(summary.get("materializable_campaigns") or 0) != 3:
        raise AssertionError(f"expected three usable campaigns, got {diagnostics}")
    expected = diagnostics.get("expected_non_materializable_artifacts") or []
    if not expected or expected[0].get("workbook_required") is not False:
        raise AssertionError(f"campaign 2242 must stay visible as workbook_required=false, got {diagnostics}")
    if "2242__pending__повышаем-заказы-автоматические-скидки" not in (result.detail or ""):
        raise AssertionError(f"detail must keep excluded campaign evidence, got {result.detail}")


def _assert_true_artifact_loss_remains_fatal(runtime_dir: Path) -> None:
    _write_promo_fixture(
        runtime_dir=runtime_dir,
        run_name="2026-04-26__active-missing",
        promo_folder="2201__3201__active-missing",
        promo_id=2201,
        period_id=3201,
        title="Active missing workbook artifact",
        confidence="high",
        workbook_kind="missing",
        ui_status="active",
        download_action_state="available",
    )
    result = materialize_promo_result_from_archive(
        runtime_dir=runtime_dir,
        snapshot_date="2026-04-26",
        requested_nm_ids=[123456],
        sync_summary=sync_promo_campaign_archive(runtime_dir),
        diagnostics={},
    )
    if result.kind != "incomplete" or result.covered_count != 0 or result.items:
        raise AssertionError(f"true artifact loss must remain safe incomplete, got {result}")
    diagnostics = result.diagnostics
    summary = diagnostics.get("artifact_validation_summary") or {}
    if int(summary.get("fatal_missing_artifact_count") or 0) != 1:
        raise AssertionError(f"active missing workbook must remain fatal, got {diagnostics}")
    if int(summary.get("non_materializable_expected_count") or 0) != 0:
        raise AssertionError(f"active missing workbook must not be expected non-materializable, got {diagnostics}")


def _assert_only_expected_non_materializable_stays_incomplete(runtime_dir: Path) -> None:
    for idx, promo_id in enumerate((2301, 2302), start=1):
        _write_promo_fixture(
            runtime_dir=runtime_dir,
            run_name=f"2026-04-26__ended-only-{idx}",
            promo_folder=f"{promo_id}__pending__ended-only-{idx}",
            promo_id=promo_id,
            period_id=None,
            title=f"Ended only artifact {idx}",
            confidence="high",
            workbook_kind="missing",
            ui_status="ended",
            download_action_state="absent",
        )
    result = materialize_promo_result_from_archive(
        runtime_dir=runtime_dir,
        snapshot_date="2026-04-26",
        requested_nm_ids=[123456],
        sync_summary=sync_promo_campaign_archive(runtime_dir),
        diagnostics={},
    )
    if result.kind != "incomplete" or result.covered_count != 0 or result.items:
        raise AssertionError(f"only expected non-materializable campaigns must not fake zero-success, got {result}")
    diagnostics = result.diagnostics
    summary = diagnostics.get("artifact_validation_summary") or {}
    if int(summary.get("fatal_missing_artifact_count") or 0) != 0:
        raise AssertionError(f"ended-only case must not have fatal artifacts, got {diagnostics}")
    if int(summary.get("non_materializable_expected_count") or 0) != 2:
        raise AssertionError(f"ended-only case must expose expected non-materializable artifacts, got {diagnostics}")
    if "no_materializable_campaign_artifacts=true" not in (result.detail or ""):
        raise AssertionError(f"ended-only incomplete detail missing explicit reason, got {result.detail}")


def _assert_normalized_rows_replay_without_workbook(runtime_dir: Path) -> None:
    _write_promo_fixture(
        runtime_dir=runtime_dir,
        run_name="2026-04-26__complete-normalized",
        promo_folder="2401__3401__complete-normalized",
        promo_id=2401,
        period_id=3401,
        title="Complete normalized replay artifact",
        confidence="high",
        workbook_kind="valid",
    )
    _write_price_truth(runtime_dir=runtime_dir, snapshot_date="2026-04-26", nm_id=123456, discounted_price=900)
    sync_summary = sync_promo_campaign_archive(runtime_dir)
    archive_dir = promo_campaign_archive_root(runtime_dir) / "2401__3401__complete-normalized-replay-artifact"
    if not promo_campaign_rows_archive_path(archive_dir).exists():
        raise AssertionError("sync must persist normalized campaign rows")
    if not promo_campaign_rows_manifest_path(archive_dir).exists():
        raise AssertionError("sync must persist normalized campaign row manifest")

    before = materialize_promo_result_from_archive(
        runtime_dir=runtime_dir,
        snapshot_date="2026-04-26",
        requested_nm_ids=[123456],
        sync_summary=sync_summary,
        diagnostics={},
    )
    if before.kind != "success" or before.covered_count != 1 or not before.items:
        raise AssertionError(f"workbook-backed replay fixture must succeed before hiding workbook, got {before}")

    hidden_paths: list[Path] = []
    for workbook_path in sorted(runtime_dir.glob("**/workbook.xlsx")):
        hidden_path = workbook_path.with_name("workbook.hidden-by-smoke.xlsx")
        workbook_path.rename(hidden_path)
        hidden_paths.append(hidden_path)
    try:
        audit = audit_promo_campaign_archive(runtime_dir, deep_workbook_check=True)
        counts = audit.get("artifact_state_counts") or {}
        if int(counts.get(ARTIFACT_STATE_COMPLETE, 0) or 0) != 1:
            raise AssertionError(f"normalized row archive must keep artifact complete without workbook, got {audit}")
        if int(audit.get("normalized_row_archive_count") or 0) != 1:
            raise AssertionError(f"expected one normalized row archive, got {audit}")
        after = materialize_promo_result_from_archive(
            runtime_dir=runtime_dir,
            snapshot_date="2026-04-26",
            requested_nm_ids=[123456],
            sync_summary=sync_summary,
            diagnostics={},
        )
    finally:
        for hidden_path in hidden_paths:
            hidden_path.rename(hidden_path.with_name("workbook.xlsx"))

    if after.kind != before.kind or after.covered_count != before.covered_count:
        raise AssertionError(f"normalized replay changed result envelope: before={before}, after={after}")
    before_item = before.items[0]
    after_item = after.items[0]
    comparable_fields = (
        "promo_count_by_price",
        "promo_entry_price_best",
        "promo_participation",
    )
    for field in comparable_fields:
        if getattr(before_item, field) != getattr(after_item, field):
            raise AssertionError(f"normalized replay mismatch for {field}: before={before_item}, after={after_item}")
    for counter in ("candidate_row_count", "eligible_row_count", "accepted_row_count"):
        before_value = (before.diagnostics.get("counters") or {}).get(counter)
        after_value = (after.diagnostics.get("counters") or {}).get(counter)
        if before_value != after_value:
            raise AssertionError(f"normalized replay counter mismatch for {counter}: before={before.diagnostics}, after={after.diagnostics}")


def _assert_pending_metadata_duplicate_does_not_block_replay(runtime_dir: Path) -> None:
    _write_promo_fixture(
        runtime_dir=runtime_dir,
        run_name="2026-04-26__complete-with-period",
        promo_folder="2501__3501__pending-duplicate",
        promo_id=2501,
        period_id=3501,
        title="Pending duplicate campaign",
        confidence="high",
        workbook_kind="valid",
    )
    _write_promo_fixture(
        runtime_dir=runtime_dir,
        run_name="2026-04-26__metadata-only-pending-duplicate",
        promo_folder="2501__pending__pending-duplicate",
        promo_id=2501,
        period_id=None,
        title="Pending duplicate campaign",
        confidence="high",
        workbook_kind="missing",
        ui_status="active",
        download_action_state="available",
    )
    _write_price_truth(runtime_dir=runtime_dir, snapshot_date="2026-04-26", nm_id=123456, discounted_price=900)
    result = materialize_promo_result_from_archive(
        runtime_dir=runtime_dir,
        snapshot_date="2026-04-26",
        requested_nm_ids=[123456],
        sync_summary=sync_promo_campaign_archive(runtime_dir),
        diagnostics={},
    )
    if result.kind != "success" or result.covered_count != 1 or not result.items:
        raise AssertionError(f"complete period artifact must supersede metadata-only pending duplicate, got {result}")
    item = result.items[0]
    if item.promo_count_by_price != 1.0 or item.promo_participation != 1.0 or item.promo_entry_price_best != 999.0:
        raise AssertionError(f"expected values from complete period artifact, got {item}")
    counters = result.diagnostics.get("counters") or {}
    if int(counters.get("superseded_metadata_only_artifact_count") or 0) != 1:
        raise AssertionError(f"pending metadata-only duplicate must be reported as superseded, got {result.diagnostics}")
    summary = result.diagnostics.get("artifact_validation_summary") or {}
    if int(summary.get("fatal_missing_artifact_count") or 0) != 0:
        raise AssertionError(f"superseded pending duplicate must not remain fatal, got {result.diagnostics}")
    if "superseded_metadata_only_artifacts_ignored=2501__pending__pending-duplicate" not in (result.detail or ""):
        raise AssertionError(f"result detail must preserve superseded duplicate evidence, got {result.detail}")


def _assert_announcement_is_date_scoped(runtime_dir: Path) -> None:
    interval = {"coverage_start": "2026-04-26T02:00", "coverage_end": "2026-04-27T23:59"}
    _write_promo_fixture(
        runtime_dir=runtime_dir,
        run_name="2026-04-26__080000",
        promo_folder="2901__pending__announcement",
        promo_id=2901,
        period_id=None,
        title="Announcement",
        confidence="high",
        workbook_kind="missing",
        ui_status="future",
        download_action_state="absent",
        promo_status="Акция запланирована. Список товаров появится ближе к старту акции.",
        **interval,
    )
    _write_promo_fixture(
        runtime_dir=runtime_dir,
        run_name="2026-04-26__active",
        promo_folder="3001__4001__active",
        promo_id=3001,
        period_id=4001,
        title="Usable active campaign",
        confidence="high",
        workbook_kind="valid",
        **interval,
    )
    sync = sync_promo_campaign_archive(runtime_dir)
    for day in ("2026-04-26", "2026-04-27"):
        _write_price_truth(runtime_dir=runtime_dir, snapshot_date=day, nm_id=123456, discounted_price=900)

    def replay(day: str):
        return materialize_promo_result_from_archive(
            runtime_dir=runtime_dir,
            snapshot_date=day,
            requested_nm_ids=[123456],
            sync_summary=sync,
            diagnostics={},
        )

    same_day = replay("2026-04-26")
    assert same_day.kind == "success", same_day
    assert same_day.diagnostics["artifact_validation_summary"]["fatal_missing_artifact_count"] == 0
    assert same_day.diagnostics["artifact_validation_summary"]["non_materializable_expected_count"] == 1
    assert replay("2026-04-27").kind == "incomplete", "old announcement must not prove a later day"

    _write_identity_summary(runtime_dir, "2026-04-27__080000", [3001, 3001], blocked_before=0)
    assert replay("2026-04-27").kind == "incomplete", "duplicate identities cannot prove absence"
    _write_identity_summary(runtime_dir, "2026-04-27__090000", [3001], blocked_before=1)
    assert replay("2026-04-27").kind == "incomplete", "blocked card cannot prove absence"
    _write_identity_summary(runtime_dir, "2026-04-27__100000", [3001], blocked_before=0)
    absent = replay("2026-04-27")
    assert absent.kind == "success", absent
    from packages.application import promo_observations as promo
    assert promo.index_report(absent)[123456][promo.PRICE] == 999
    assert absent.diagnostics["counters"]["announcement_placeholders_excluded_by_discovery"] == 1
    _write_identity_summary(runtime_dir, "2026-04-27__103000", [None], blocked_before=1)
    assert replay("2026-04-27").kind == "incomplete", "later unknown without period cannot inherit earlier absence"
    historical = materialize_promo_result_from_archive(
        runtime_dir=runtime_dir, snapshot_date="2026-04-27", requested_nm_ids=[123456],
        sync_summary=sync, diagnostics={},
        identity_run_summary=runtime_dir / "promo_xlsx_collector_runs/2026-04-27__100000/run_summary.json",
    )
    assert historical.kind == "success", "explicit earlier capture is distinct from later unknown"
    _write_identity_summary(runtime_dir, "2026-04-27__110000", [2901], blocked_before=1)
    assert replay("2026-04-27").kind == "incomplete", "later observed presence must revoke absence proof"

    only = runtime_dir.parent / "announcement-only"
    _write_promo_fixture(
        runtime_dir=only,
        run_name="2026-04-26__080000",
        promo_folder="2901__pending__announcement",
        promo_id=2901,
        period_id=None,
        title="Announcement",
        confidence="high",
        workbook_kind="missing",
        ui_status="future",
        download_action_state="absent",
        promo_status="Акция запланирована. Список товаров появится ближе к старту акции.",
    )
    only_result = materialize_promo_result_from_archive(
        runtime_dir=only,
        snapshot_date="2026-04-26",
        requested_nm_ids=[123456],
        sync_summary=sync_promo_campaign_archive(only),
        diagnostics={},
    )
    assert only_result.kind == "incomplete" and not only_result.items, only_result


def _write_identity_summary(runtime_dir: Path, run_name: str, ids: list[int], *, blocked_before: int) -> None:
    run_dir = runtime_dir / "promo_xlsx_collector_runs" / run_name
    run_dir.mkdir(parents=True, exist_ok=True)
    day = run_name[:10]
    stamp = run_name.split("__", 1)[1]
    started_at = f"{day}T{stamp[:2]}:{stamp[2:4]}:{stamp[4:6]}+05:00"
    payload = {
        "run_dir": str(run_dir),
        "status": "partial",
        "started_at": started_at,
        "timeline_candidates_found": len(ids),
        "card_confirmed_count": len(ids),
        "blocked_before_card_count": blocked_before,
        "hydration_attempts": [{"hydrated_success": True, "timeline_count": len(ids)}],
        "promos": [{"promo_id": promo_id, "metadata": {"campaign_identity_match": True, "ui_loaded_success": True}} for promo_id in ids],
    }
    (run_dir / "run_summary.json").write_text(json.dumps(payload), encoding="utf-8")


def _assert_known_missing_campaign_survives_bad_later_capture() -> None:
    from packages.application.promo_campaign_archive import load_promo_campaign_archive
    with TemporaryDirectory(prefix="promo-null-period-regression-") as tmp:
        runtime = Path(tmp)
        common = dict(runtime_dir=runtime, promo_folder="3225__pending__missing", promo_id=3225,
            period_id=None, title="Known missing workbook", confidence="high", workbook_kind="missing",
            coverage_start="2026-11-24T02:00", coverage_end="2026-12-01T01:59")
        _write_promo_fixture(run_name="2026-11-26__known", **common)
        sync_promo_campaign_archive(runtime)
        record = load_promo_campaign_archive(runtime)[0]
        _write_promo_fixture(run_name="2026-11-27__bad", **common)
        bad = runtime / "promo_xlsx_collector_runs/2026-11-27__bad/promos/3225__pending__missing/metadata.json"
        payload = json.loads(bad.read_text())
        payload.update(promo_start_at=None, promo_end_at=None, period_parse_confidence="low")
        bad.write_text(json.dumps(payload))
        for damaged in (False, True):
            if damaged:
                # Reproduce the already-installed corrupt archive; retain all
                # original runs and repair by the ordinary sync, never reset.
                archive_path = Path(record.archive_dir) / "archive_record.json"
                current = json.loads(archive_path.read_text())
                current["metadata"].update(promo_start_at=None, promo_end_at=None, period_parse_confidence="low")
                archive_path.write_text(json.dumps(current))
                (Path(record.archive_dir) / "metadata.json").write_text(json.dumps(current["metadata"]))
            sync_promo_campaign_archive(runtime)
            restored = load_promo_campaign_archive(runtime)[0]
            assert restored.metadata.promo_start_at == "2026-11-24T02:00"
            assert restored.metadata.promo_end_at == "2026-12-01T01:59"
            for day in ("2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"):
                result = materialize_promo_result_from_archive(runtime_dir=runtime, snapshot_date=day,
                    requested_nm_ids=[123456])
                assert result.kind == "incomplete" and not result.items
                assert "missing_campaign_artifacts=" in result.detail
            assert json.loads(bad.read_text())["promo_start_at"] is None
        # A later genuine observation with qualified bounds still supersedes.
        payload.update(promo_start_at="2026-11-25T02:00", promo_end_at="2026-12-02T01:59", period_parse_confidence="high")
        bad.write_text(json.dumps(payload))
        sync_promo_campaign_archive(runtime)
        assert load_promo_campaign_archive(runtime)[0].metadata.promo_start_at == "2026-11-25T02:00"


def _assert_new_workbook_cannot_certify_earlier_dates() -> None:
    from packages.application.promo_campaign_archive import load_promo_campaign_archive, PromoCampaignArchiveSyncSummary
    with TemporaryDirectory(prefix="promo-workbook-observation-cutoff-") as tmp:
        runtime = Path(tmp)
        _write_promo_fixture(runtime_dir=runtime, run_name="2026-11-27__new", promo_folder="3225__2869__new",
            promo_id=3225, period_id=2869, title="Newly downloaded workbook", confidence="high", workbook_kind="valid",
            coverage_start="2026-11-24T02:00", coverage_end="2026-12-01T01:59")
        _write_price_truth(runtime_dir=runtime, snapshot_date="2026-11-27", nm_id=123456, discounted_price=900)
        sync_promo_campaign_archive(runtime)
        record = load_promo_campaign_archive(runtime)[0]
        for normalized_only in (False, True):
            if normalized_only:
                Path(record.workbook_path).unlink()
            for day in ("2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"):
                result = materialize_promo_result_from_archive(runtime_dir=runtime, snapshot_date=day,
                    requested_nm_ids=[123456], sync_summary=PromoCampaignArchiveSyncSummary())
                if day == "2026-11-27":
                    assert result.kind == "success" and result.items[0].promo_participation == 1
                else:
                    assert result.kind == "incomplete" and not result.items
                    assert "workbook_observed_after_requested_slot" in result.detail


def _assert_revised_workbook_cannot_reuse_old_observation_date() -> None:
    from packages.application.promo_campaign_archive import (
        load_promo_campaign_archive, PromoCampaignArchiveSyncSummary, validate_promo_campaign_artifact,
    )
    from datetime import date
    import shutil
    with TemporaryDirectory(prefix="promo-revised-plan-price-") as tmp:
        runtime = Path(tmp)
        common = dict(runtime_dir=runtime, promo_folder="3225__2869__versioned", promo_id=3225,
            period_id=2869, title="Versioned workbook", confidence="high", workbook_kind="valid",
            coverage_start="2026-11-24T02:00", coverage_end="2026-12-01T01:59")
        _write_promo_fixture(run_name="2026-11-24__old", **common)
        _write_price_truth(runtime_dir=runtime, snapshot_date="2026-11-26", nm_id=123456, discounted_price=900)
        sync_promo_campaign_archive(runtime)
        old = load_promo_campaign_archive(runtime)[0]
        result = materialize_promo_result_from_archive(runtime_dir=runtime, snapshot_date="2026-11-26",
            requested_nm_ids=[123456], sync_summary=PromoCampaignArchiveSyncSummary())
        assert result.kind == "success" and result.items[0].promo_entry_price_best == 999
        _write_promo_fixture(run_name="2026-11-27__new", **common)
        new_path = runtime / "promo_xlsx_collector_runs/2026-11-27__new/promos/3225__2869__versioned/workbook.xlsx"
        workbook = Workbook(); workbook.active.append(["Артикул WB", "Плановая цена для акции"])
        workbook.active.append([123456, 888]); workbook.save(new_path); workbook.close()
        # New bytes under the old metadata/fingerprint never inherit old truth.
        shutil.copy2(new_path, old.workbook_path)
        validation = validate_promo_campaign_artifact(old, requested_slot_date=date(2026, 11, 26), deep_workbook_check=True)
        assert validation.validation_failure_reason == "workbook_fingerprint_mismatch"
        sync_promo_campaign_archive(runtime)
        current = load_promo_campaign_archive(runtime)[0]
        assert current.downloaded_at.startswith("2026-11-27")
        assert current.workbook_fingerprint != old.workbook_fingerprint
        result = materialize_promo_result_from_archive(runtime_dir=runtime, snapshot_date="2026-11-26",
            requested_nm_ids=[123456], sync_summary=PromoCampaignArchiveSyncSummary())
        assert result.kind == "incomplete" and "workbook_observed_after_requested_slot" in result.detail
        _write_price_truth(runtime_dir=runtime, snapshot_date="2026-11-27", nm_id=123456, discounted_price=900)
        result = materialize_promo_result_from_archive(runtime_dir=runtime, snapshot_date="2026-11-27",
            requested_nm_ids=[123456], sync_summary=PromoCampaignArchiveSyncSummary())
        assert result.kind == "success" and result.items[0].promo_entry_price_best == 888
        assert result.items[0].promo_participation == 0
        assert (runtime / "promo_xlsx_collector_runs/2026-11-24__old/promos/3225__2869__versioned/workbook.xlsx").is_file()


def _write_promo_fixture(
    *,
    runtime_dir: Path,
    run_name: str,
    promo_folder: str,
    promo_id: int,
    period_id: int | None,
    title: str,
    confidence: str,
    workbook_kind: str,
    ui_status: str = "active",
    download_action_state: str = "available",
    promo_status: str | None = None,
    coverage_start: str = "2026-04-26T02:00",
    coverage_end: str = "2026-04-26T23:59",
) -> None:
    promo_dir = runtime_dir / "promo_xlsx_collector_runs" / run_name / "promos" / promo_folder
    promo_dir.mkdir(parents=True, exist_ok=True)
    workbook_path = promo_dir / "workbook.xlsx"
    if workbook_kind == "valid":
        _write_valid_workbook(workbook_path)
    elif workbook_kind == "corrupted":
        workbook_path.write_bytes(b"not an xlsx workbook")
    elif workbook_kind != "missing":
        raise AssertionError(f"unknown workbook_kind={workbook_kind}")
    metadata = PromoMetadata(
        collected_at=f"{run_name[:10]}T08:00:00+05:00",
        trace_run_dir=str(runtime_dir / "promo_xlsx_collector_runs" / run_name),
        source_tab="Доступные",
        source_filter_code="AVAILABLE",
        calendar_url=f"https://seller.wildberries.ru/dp-promo-calendar?action={promo_id}",
        promo_id=promo_id,
        period_id=period_id,
        promo_title=title,
        promo_period_text="26 апреля 02:00 -> 26 апреля 23:59",
        promo_start_at=coverage_start,
        promo_end_at=coverage_end,
        period_parse_confidence=confidence,
        temporal_classification="past" if ui_status == "ended" else "current",
        promo_status=promo_status or ("Акция завершилась" if ui_status == "ended" else "Акция идёт"),
        promo_status_text="fixture",
        eligible_count=1,
        participating_count=1,
        excluded_count=0,
        export_kind="eligible_items_report" if workbook_kind != "missing" else None,
        original_suggested_filename=f"{promo_folder}.xlsx",
        saved_filename="workbook.xlsx" if workbook_kind != "missing" else None,
        saved_path=str(workbook_path) if workbook_kind != "missing" else None,
        workbook_sheet_names=["Promo"] if workbook_kind == "valid" else [],
        workbook_row_count=2 if workbook_kind == "valid" else 0,
        workbook_col_count=2 if workbook_kind == "valid" else 0,
        workbook_header_summary=["Артикул WB", "Плановая цена для акции"] if workbook_kind == "valid" else [],
        workbook_has_date_fields=False,
        workbook_item_status_distinct_values=[],
        ui_status=ui_status,
        ui_status_confidence="high",
        ui_status_raw_labels=["Акция завершилась"] if ui_status == "ended" else ["Акция идёт"],
        download_action_state=download_action_state,
        download_action_evidence=(
            "configure_generate_download_buttons_absent"
            if download_action_state == "absent"
            else "configure_button_visible"
        ),
        status_evidence_sources=(
            ["download_button_absent", "drawer_loaded", "footer_label", "title_match"]
            if download_action_state == "absent"
            else ["drawer_loaded", "footer_label", "title_match"]
        ),
        ui_loaded_success=True,
        campaign_identity_match=True,
        collector_ui_schema_version="promo_collector_ui_status_v1",
    )
    (promo_dir / "metadata.json").write_text(
        json.dumps(metadata.__dict__, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _write_valid_workbook(path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Promo"
    sheet.append(["Артикул WB", "Плановая цена для акции"])
    sheet.append([123456, 999.0])
    workbook.save(path)


def _write_price_truth(
    *,
    runtime_dir: Path,
    snapshot_date: str,
    nm_id: int,
    discounted_price: int,
) -> None:
    runtime = RegistryUploadDbBackedRuntime(runtime_dir=runtime_dir)
    runtime.save_temporal_source_slot_snapshot(
        source_key="prices_snapshot",
        snapshot_date=snapshot_date,
        snapshot_role="accepted_current_snapshot",
        captured_at=f"{snapshot_date}T08:00:00Z",
        payload=PricesSnapshotSuccess(
            kind="success",
            snapshot_date=snapshot_date,
            count=1,
            items=[
                PricesSnapshotItem(
                    nm_id=nm_id,
                    price_seller=discounted_price + 100,
                    price_seller_discounted=discounted_price,
                )
            ],
        ),
    )


if __name__ == "__main__":
    main()
