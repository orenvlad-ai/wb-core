#!/usr/bin/env python3
"""Small offline checks for the root-storage command surface."""

from __future__ import annotations

import sys
from contextlib import ExitStack
from copy import deepcopy
import fcntl
import json
import os
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps import root_storage_policy as app  # noqa: E402
from packages.application import root_storage_policy as policy  # noqa: E402
from packages.application.warehouse_recovery_policy import (  # noqa: E402
    RecoveryPolicyError,
    WarehouseRecoveryRegistry,
)


def _backup_reserve_boundary(loaded: dict) -> None:
    # Finance supplies the complete next-copy requirement, including its own
    # 8 GiB hard reserve. The outer policy must add only another 4 GiB.
    next_copy = 28 * policy.GIB + 64 * policy.MIB + 8 * policy.GIB
    health = {
        "status": "healthy", "next_replacement_capacity": True,
        "next_replacement_required_bytes": next_copy, "blockers": [],
    }
    contract = loaded["storage_registry"]["filesystems"]["backup"]
    observed = {**contract, "device": 0, "mount_options": "rw"}
    with patch(
        "packages.application.finance_storage_backup_rotation.backup_rotation_health",
        return_value=health,
    ) as health_read, patch.object(policy, "_scan_unregistered_large_destinations", return_value=[]):
        floor = policy._finance_backup_floor(loaded)
        assert floor["required_reserve_bytes"] == next_copy + 4 * policy.GIB
        for difference, breached in ((-1, True), (0, False), (1, False)):
            observed["available_bytes"] = floor["required_reserve_bytes"] + difference
            result = policy._collect_storage_registry_status(
                loaded, observed_filesystems={"backup": observed}
            )
            assert result["roles"]["backup"]["reserve_breached"] is breached
        for unhealthy in (
            {**health, "status": "degraded"},
            {**health, "next_replacement_capacity": False},
            {**health, "blockers": ["current backup is not verified"]},
        ):
            health_read.return_value = unhealthy
            result = policy._collect_storage_registry_status(
                loaded, observed_filesystems={"backup": observed}
            )
            assert result["roles"]["backup"]["reserve_breached"] is True
            assert result["roles"]["backup"]["required_reserve_bytes"] == -1
    # A missing reserve or a stale policy must still fail closed.
    for invalid in (0, 8 * policy.GIB):
        changed = deepcopy(loaded)
        changed["storage_registry"]["filesystems"]["backup"]["emergency_reserve_bytes"] = invalid
        try:
            policy._validate_storage_registry(changed)
        except policy.RootStoragePolicyError:
            pass
        else:
            raise AssertionError("invalid backup reserve was accepted")


def _autoanswers_current_schema_backup_admission(loaded: dict) -> None:
    # Only the author of the isolated database backup needs the new destination.
    assert policy.storage_destination_root(
        "autoanswers_activation_candidate", policy=loaded,
    ).name == "autoanswers-activation-candidates"

    from packages.application.wb_autoanswers_runtime import SCHEMA_VERSION

    owner = "autoanswers_first_schema"

    relative = f"wb_autoanswers_schema_v{SCHEMA_VERSION}"
    contract = loaded["storage_registry"]["filesystems"]["backup"]
    assert policy.storage_destination_root(owner, relative_root=relative, policy=loaded) == (
        Path(contract["path"]) / relative
    ).resolve()
    try:
        policy.storage_destination_root(
            owner, relative_root=f"wb_autoanswers_schema_v{SCHEMA_VERSION + 1}", policy=loaded,
        )
    except policy.RootStoragePolicyError as exc:
        assert "destination root is not registered" in str(exc)
    else:
        raise AssertionError("an unregistered future autoanswers schema was accepted")
    # Offline filesystem/Finance facts; the native owner, destination, quota and
    # full reserve admission remain real, without an admission override.
    with TemporaryDirectory() as directory:
        backup = Path(directory) / "backups"
        backup.mkdir()
        offline = deepcopy(loaded)
        offline["storage_registry"]["filesystems"]["backup"]["path"] = str(backup)
        destination = policy.storage_destination_root(owner, relative_root=relative, policy=offline) / "fresh.sqlite3"
        next_copy = 28 * policy.GIB + 8 * policy.GIB
        floor = next_copy + int(contract["emergency_reserve_bytes"])
        peak = 4 * policy.MIB
        observed = {**contract, "mount_options": ",".join(contract["required_mount_options"])}
        health = {"status": "healthy", "next_replacement_capacity": True,
                  "next_replacement_required_bytes": next_copy, "blockers": []}
        with patch.object(policy, "_hosted_runtime_marker_present", return_value=True), patch.object(
            policy, "_filesystem_status", return_value=observed,
        ), patch("packages.application.finance_storage_backup_rotation.backup_rotation_health", return_value=health):
            for difference, allowed in ((0, True), (-1, False)):
                available = floor + peak + difference
                with patch.object(policy.os, "statvfs", return_value=SimpleNamespace(f_bavail=available, f_frsize=1)):
                    try:
                        receipt = policy.admit_root_write(
                            owner=owner, destination=destination, predicted_output_bytes=policy.MIB,
                            predicted_temporary_bytes=policy.MIB, predicted_readback_bytes=policy.MIB,
                            control_reserve_bytes=policy.MIB, policy=offline,
                        )
                    except policy.RootStoragePolicyError as exc:
                        assert not allowed and "backup_predicted_free_after_below_reserve" in str(exc)
                    else:
                        assert allowed and receipt["allowed"]
                        assert receipt["predicted_peak_bytes"] == peak
                        assert receipt["required_reserve_bytes"] == floor
                        assert receipt["predicted_free_after_bytes"] == floor
                        assert receipt["destination_role"] == "backup"
            try:
                policy.admit_root_write(
                    owner=owner, destination=Path(directory) / "foreign.sqlite3",
                    predicted_output_bytes=1, policy=offline,
                )
            except policy.RootStoragePolicyError as exc:
                assert "bypasses canonical storage registry" in str(exc)
            else:
                raise AssertionError("autoanswers backup accepted a foreign destination")


def _warehouse_placement_transition(loaded: dict) -> None:
    with TemporaryDirectory() as directory:
        base = Path(directory)
        changed = deepcopy(loaded)
        changed.pop("warehouse_recovery_placement_state", None)
        recovery = base / "backups" / "warehouse-recovery"
        recovery.mkdir(parents=True)
        config = changed["warehouse_recovery_placement"]
        config["artifact_root"] = str(recovery)
        config["outside_marker_path"] = str(recovery.parent / ".warehouse-recovery-extra100-active.json")
        changed["storage_registry"]["filesystems"]["warehouse_backup"]["path"] = str(recovery)
        policy_path = base / "policy.json"
        policy_path.write_text(json.dumps(changed), encoding="utf-8")
        legacy = policy.load_policy(policy_path)
        assert legacy["warehouse_recovery_placement_state"]["activated"] is False
        marker = {
            "contract_version": config["contract_version"],
            "artifact_root": str(recovery),
            "filesystem_uuid": config["filesystem_uuid"],
            "role": "warehouse_backup",
        }
        inside = recovery / config["inside_marker_name"]
        outside = Path(config["outside_marker_path"])
        inside.write_text(json.dumps(marker), encoding="utf-8")
        try:
            policy.load_policy(policy_path)
        except policy.RootStoragePolicyError:
            pass
        else:
            raise AssertionError("one placement marker was accepted")
        outside.write_text(json.dumps(marker), encoding="utf-8")
        active = policy.load_policy(policy_path)
        assert active["warehouse_recovery_placement_state"]["activated"] is True
        assert active["storage_registry"]["filesystems"]["warehouse_backup"]["active"] is True
        assert policy.storage_producer_policy(
            "warehouse_recovery_policy", policy=active
        )["destination_role"] == "warehouse_backup"
        assert policy.storage_producer_policy(
            "warehouse_functional_sync_artifacts", policy=active
        )["destination_role"] == "backup"
        assert policy.storage_destination_root("warehouse_recovery_policy", policy=active) == recovery.resolve()
        role_contract = active["storage_registry"]["filesystems"]["warehouse_backup"]
        block = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=2096)
        with patch.object(policy.os, "stat", return_value=block):
            assert policy._storage_source_matches("/dev/sdd", role_contract["source"])
            assert policy._storage_source_matches("/dev/sde", role_contract["source"])
            assert not policy._storage_source_matches("/dev/sdc1", "/dev/sdb1")
        with patch.object(policy.os, "stat", side_effect=[block, SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=2097)]):
            assert not policy._storage_source_matches("/dev/sdd", role_contract["source"])
        with patch.object(policy.os, "stat", return_value=SimpleNamespace(st_mode=stat.S_IFREG, st_rdev=2096)):
            assert not policy._storage_source_matches("/dev/sdd", role_contract["source"])
        observed = {
            **role_contract,
            "path": str(recovery),
            "device": 77,
            "mount_options": "rw,noatime,nodev,nosuid,noexec",
            "available_bytes": 20 * policy.GIB,
        }
        with patch.object(policy, "_finance_backup_floor", return_value={
            "required_reserve_bytes": 10 * policy.GIB,
        }), patch.object(policy, "_scan_unregistered_large_destinations", return_value=[]):
            status = policy._collect_storage_registry_status(
                active, observed_filesystems={"warehouse_backup": observed}
            )
            assert status["roles"]["warehouse_backup"]["identity_ok"] is True
            wrong = {**observed, "filesystem_uuid": "wrong"}
            status = policy._collect_storage_registry_status(
                active, observed_filesystems={"warehouse_backup": wrong}
            )
            assert status["roles"]["warehouse_backup"]["identity_ok"] is False
            assert any(alert["code"] == "storage_filesystem_identity_violation" for alert in status["alerts"])
        outside.unlink()
        try:
            policy.load_policy(policy_path)
        except policy.RootStoragePolicyError:
            pass
        else:
            raise AssertionError("lost outside marker fell back to legacy")


def _warehouse_native_writer_mount_guard(loaded: dict) -> None:
    runtime = Path("/opt/wb-core-runtime/state")
    registry = WarehouseRecoveryRegistry(
        runtime_dir=runtime,
        db_path=runtime / "operational.sqlite3",
    )
    active = deepcopy(loaded)
    active["warehouse_recovery_placement_state"]["activated"] = True
    active["storage_registry"]["filesystems"]["warehouse_backup"]["active"] = True
    with patch.object(policy, "load_policy", return_value=active), patch.object(
        policy, "_assert_filesystem_identity",
        return_value={"mount_point": "/opt/wb-core-runtime/state/backups"},
    ), patch.object(Path, "is_dir", return_value=True):
        try:
            registry._assert_recovery_placement()
        except RecoveryPolicyError:
            pass
        else:
            raise AssertionError("writer accepted a missing warehouse bind")
    with patch.object(policy, "load_policy", return_value=active), patch.object(
        policy, "_assert_filesystem_identity",
        return_value={"mount_point": str(registry.recovery_root)},
    ), patch.object(Path, "is_dir", return_value=True):
        registry._assert_recovery_placement()


def _operation_bound_rollback_images(loaded: dict) -> None:
    from packages.application import web_source_rollback_registration as rollback
    from apps.production_apply_launcher import make_receipt
    from apps import web_source_rollback_registration as registration_app

    with TemporaryDirectory() as directory:
        runtime = Path(directory).resolve()
        evidence = runtime / "evidence"
        evidence.mkdir()
        operation = "wbc0208-n27-16-21-publication"
        image = evidence / (operation + ".before.json")
        observations = [{"fixture": "source"}]
        request = {"runtime_dir": str(runtime), "phase": "publication", "observations": observations,
                   "source_sha256": rollback._digest(observations)}
        before = {"ready": [], "slots": [], "closure": []}
        candidate = {"operation_id": operation, "phase": "publication", "before_images": before,
                     "source_sha256": request["source_sha256"], "prestate_sha256": rollback._digest(before)}
        image.write_text(json.dumps({"operation_id": operation, "request": request, "candidate": candidate}))
        preview = {"operation_id": operation, "prestate_sha256": candidate["prestate_sha256"],
                   "candidate_sha256": rollback._digest(candidate),
                   "recovery": {"kind": "exact-source-and-ready-before-images", "path": str(image)}}
        changed = deepcopy(loaded)
        changed["scan_roots"] = [str(evidence)]
        changed["thresholds_bytes"]["large_output"] = 1
        producer = next(item for item in changed["producers"] if item["owner"] == rollback.OWNER)
        assert producer["path_patterns"] == []
        producer["operation_bound_artifact"]["runtime_dir"] = str(runtime)
        assert policy.registered_producer_for_path(changed, image) is None
        for invalid in ({**preview, "operation_id": "other-operation"},
                        {**preview, "candidate_sha256": "sha256:" + "0" * 64},
                        {**preview, "prestate_sha256": "sha256:" + "0" * 64}):
            try:
                rollback.prepare_registration(image=image, runtime=runtime, preview=invalid)
            except rollback.RollbackRegistrationError:
                pass
            else:
                raise AssertionError("unbound operation image was accepted")
        try:
            rollback.prepare_registration(image=image, runtime=runtime, preview=preview,
                                          expected_image_sha256="0" * 64)
        except rollback.RollbackRegistrationError:
            pass
        else:
            raise AssertionError("wrong image SHA was accepted")
        registration = rollback.prepare_registration(image=image, runtime=runtime, preview=preview)
        sidecar = evidence / rollback.DIRECTORY / (operation + ".json")
        # A crash before atomic publication never leaves a partial final claim.
        with patch.object(rollback.os, "link", side_effect=OSError("interrupted publication")):
            try:
                rollback.write_registration(image=image, runtime=runtime, registration=registration)
            except OSError:
                pass
            else:
                raise AssertionError("simulated crash was ignored")
        assert not sidecar.exists() and not list(sidecar.parent.iterdir())
        assert not rollback.registered_image(image, runtime=runtime)
        # An interruption after atomic link exposes only a complete valid claim.
        with patch.object(rollback.os, "fsync", side_effect=[None, OSError("directory fsync interrupted")]):
            try:
                rollback.write_registration(image=image, runtime=runtime, registration=registration)
            except OSError:
                pass
            else:
                raise AssertionError("post-publication interruption was ignored")
        assert rollback.registered_image(image, runtime=runtime)
        assert not list(sidecar.parent.glob(".claim-*"))
        sidecar.unlink()
        receipt = runtime / "receipt.json"
        receipt.write_text(json.dumps(make_receipt(action="apply", adapter="web_source_publication_v1",
                                                 operation_id=operation, state="applied", preview=preview)))
        command = ["registration", "--runtime-dir", str(runtime), "--image", str(image),
                   "--receipt", str(receipt), "--expected-image-sha256", registration["image_sha256"]]
        with patch.object(sys, "argv", command):
            assert registration_app.main() == 0
        assert not sidecar.exists()  # CLI defaults to read-only validation.
        with patch.object(sys, "argv", command + ["--register"]):
            assert registration_app.main() == 0
        rollback.write_registration(image=image, runtime=runtime, registration=registration)  # idempotent
        assert sidecar.stat().st_mode & 0o777 == 0o600
        assert sidecar.parent.stat().st_mode & 0o777 == 0o700
        # The periodic status must not read/hash/parse the large rollback body.
        with patch.object(Path, "read_bytes", side_effect=AssertionError("large body read")):
            assert policy.registered_producer_for_path(changed, image)["owner"] == rollback.OWNER
            scan = policy._scan_large_files(changed, root_device=image.stat().st_dev)
            assert next(item for item in scan if item["path"] == str(image))["registered"] is True
        foreign = evidence / "arbitrary-file.before.json"
        foreign.write_text(image.read_text())
        assert policy.registered_producer_for_path(changed, foreign) is None
        nested = evidence / "nested"
        nested.mkdir()
        (nested / image.name).write_text(image.read_text())
        assert policy.registered_producer_for_path(changed, nested / image.name) is None
        sidecar.chmod(0o644)
        assert not rollback.registered_image(image, runtime=runtime)
        sidecar.chmod(0o600)
        sidecar.parent.chmod(0o755)
        assert not rollback.registered_image(image, runtime=runtime)
        sidecar.parent.chmod(0o700)
        original_claim = sidecar.read_bytes()
        conflicting = {**registration, "candidate_sha256": "sha256:" + "0" * 64}
        sidecar.write_text(json.dumps(conflicting))
        try:
            rollback.write_registration(image=image, runtime=runtime, registration=registration)
        except rollback.RollbackRegistrationError:
            pass
        else:
            raise AssertionError("conflicting operation claim was overwritten")
        assert json.loads(sidecar.read_text()) == conflicting
        for malformed in (b"[]", b"{", b"x" * (rollback.MAX_REGISTRATION_BYTES + 1)):
            sidecar.write_bytes(malformed)
            assert policy.registered_producer_for_path(changed, image) is None
        sidecar.write_bytes(original_claim)
        original_body = image.read_bytes()
        original_stat = image.stat()
        image.write_bytes(original_body.replace(b"source", b"SOURCE", 1))
        # Same size and restored mtime still cannot conceal changed ctime.
        os.utime(image, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        assert not rollback.registered_image(image, runtime=runtime)
        image.unlink()
        image.symlink_to(foreign)
        assert not rollback.registered_image(image, runtime=runtime)


def _cleaner_selected_store(loaded: dict) -> None:
    from apps.search_cluster_cleaner_write_fixture import FakeWB, Fixture
    from packages.application import search_cluster_cleaner_storage_registration as registration
    from packages.application.search_cluster_cleaner_migration import cutover, shadow_import

    owner = "search_cluster_cleaner_active_store"
    with TemporaryDirectory() as directory:
        base = Path(directory).resolve()
        f = Fixture(base, "http://127.0.0.1:1", FakeWB())
        runtime = f.store.registry.runtime_dir
        admission = f.guard.directory
        changed = deepcopy(loaded)
        producer = next(item for item in changed["producers"] if item["owner"] == owner)
        assert producer["path_patterns"] == []
        producer["selector_bound_store"].update(runtime_dir=str(runtime), admission_dir=str(admission))

        def registered(path):
            return policy.registered_producer_for_path(changed, path)

        def snapshot():
            return {p: (p.stat().st_ino, p.stat().st_size, p.stat().st_mtime_ns)
                    for p in base.rglob("*") if p.is_file()}

        f.guard.hold(reason="offline storage check")
        shadow = shadow_import(f.store, f.guard, evidence="storage policy smoke")
        active = runtime / shadow["path"]
        before = snapshot()
        assert registered(active) is None
        assert snapshot() == before
        cutover(f.store, f.guard, evidence="storage policy smoke", expected_shadow_digest=shadow["digest"])
        assert f.store.path == active
        sibling = runtime / "cleaner-shadow-00000000000000000000000000000001.sqlite3"
        shutil.copyfile(active, sibling)
        changed["scan_roots"] = [str(runtime)]
        changed["filesystems"] = {"root": str(base)}
        changed["thresholds_bytes"]["large_output"] = active.stat().st_size
        observed = {**changed["storage_registry"]["filesystems"]["root"], "device": base.stat().st_dev,
                    "mount_options": "rw", "available_bytes": 11 * policy.GIB}
        before = snapshot()
        # Root status is a metadata read. It may not open SQLite or create its WAL/SHM.
        with patch("sqlite3.connect", side_effect=AssertionError("storage scan opened SQLite")), patch.object(
            policy, "_filesystem_status", return_value=observed
        ):
            status = policy.collect_root_storage_status(policy=changed)
            assert registered(active)["owner"] == owner
            assert registered(sibling) is None
        assert snapshot() == before
        owners = {row["path"]: row["owner"] for row in status["large_root_files"]}
        assert owners[str(active)] == owner
        unregistered = {row["path"] for row in status["unregistered_large_root_files"]}
        assert str(sibling) in unregistered and str(active) not in unregistered
        assert {"unregistered_large_root_producer", "root_storage_hard", "storage_reserve_breach"} <= {
            alert["code"] for alert in status["alerts"]}
        assert not status["safe_for_discretionary_root_writes"]

        # A scan captures size and inode before it classifies the path. If
        # those bytes belonged to a different file, the row must stay unknown.
        actual_stat = Path.stat
        replacement = sibling.stat()
        seen = False
        def first_stat_from_other_file(path, *args, **kwargs):
            nonlocal seen
            if path == active and kwargs.get("follow_symlinks") is False and not seen:
                seen = True
                return replacement
            return actual_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", first_stat_from_other_file):
            scanned = policy._scan_large_files(changed, root_device=base.stat().st_dev)
        row = next(item for item in scanned if item["path"] == str(active))
        assert seen and row["inode"] == replacement.st_ino and row["registered"] is False
        assert row["owner"] is None

        for destination in (active, sibling):
            try:
                policy.admit_root_write(owner=owner, destination=destination, predicted_output_bytes=1, policy=changed)
            except policy.RootStoragePolicyError as exc:
                assert "no write admission" in str(exc)
            else:
                raise AssertionError("cleaner file registration admitted a write")

        for control, changes in (
            (f.store.manifest_path, {"audit_generation": "different"}),
            (f.guard.path, {"storage_path": str(sibling)}),
            (f.guard.path, {"storage_owner": {}}),
            (runtime / "cleaner_storage_transition.json", {"pending": True}),
            (admission / "cleaner-storage-transition.json", {"phase": "intent"}),
            (admission / "cleaner-shadow-build.json", {"stage_inode": [active.stat().st_dev, sibling.stat().st_ino]}),
        ):
            original = control.read_bytes()
            control.write_text(json.dumps({**json.loads(original), **changes}))
            assert registered(active) is None, str(control)
            control.write_bytes(original)

        lock = runtime / "cleaner-storage.lock"
        with lock.open("rb") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert registered(active) is None
        saved = lock.rename(base / "saved.lock")
        assert registered(active) is None and not lock.exists()
        saved.rename(lock)

        writer_lock = admission / "writer.lock"
        saved = writer_lock.rename(base / "saved.lock")
        assert registered(active)["owner"] == owner and not writer_lock.exists()
        saved.rename(writer_lock)
        f.guard.activate(account=f.account, generation="g1", evidence="offline writer test")
        with patch.dict(os.environ, {"CLEANER_SERVICE_PROCESS": "1"}):
            with f.guard.session(account=f.account, generation="g1"):
                assert registered(active)["owner"] == owner

            # Start a real writer after the scan has observed the old PID.
            # The scan keeps its storage lock across this change of business owner.
            read_json = registration._json
            with ExitStack() as writer:
                def start_writer_during_scan(path):
                    value = read_json(path)
                    if path == f.guard.path:
                        writer.enter_context(f.guard.session(account=f.account, generation="g1"))
                    return value

                with patch.object(registration, "_json", side_effect=start_writer_during_scan):
                    assert registered(active)["owner"] == owner
                assert f.guard._load()["owner"]["pid"] == os.getpid()
            assert f.guard._load()["owner"] is None

        retained = base / "original.sqlite3"
        active.rename(retained)
        shutil.copyfile(retained, active)
        assert registered(active) is None  # byte-identical replacement, new inode
        active.unlink()
        active.symlink_to(retained)
        assert registered(active) is None
        active.unlink()
        retained.rename(active)
        alias = runtime / "alias.sqlite3"
        os.link(active, alias)
        assert registered(active) is None and registered(alias) is None
        alias.unlink()
        assert registered(active)["owner"] == owner
        assert f.fake.calls == []


def main() -> int:
    loaded = policy.load_policy()
    assert set(loaded["storage_registry"]["filesystems"]) == {
        "root", "backup", "generation", "warehouse_backup"
    }
    assert loaded["storage_registry"]["filesystems"]["warehouse_backup"]["active"] is False
    assert loaded["warehouse_recovery_placement_state"]["activated"] is False
    parser = app.build_parser()
    assert parser.parse_args(["status"]).command == "status"
    assert parser.parse_args(["status-readback"]).command == "status-readback"
    assert policy.storage_level(11 * policy.GIB) == "hard"
    assert policy.storage_level(30 * policy.GIB) == "normal"
    _backup_reserve_boundary(loaded)
    _autoanswers_current_schema_backup_admission(loaded)
    _warehouse_placement_transition(loaded)
    _warehouse_native_writer_mount_guard(loaded)
    _operation_bound_rollback_images(loaded)
    _cleaner_selected_store(loaded)
    print("root_storage_policy_smoke: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
