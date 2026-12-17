"""Offline cancellation and full storage-inventory checks for the PR 1696 successor."""
from __future__ import annotations

import base64
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps import cleaner_storage_presync_transition as transition
from apps import hosted_runtime_deploy_barrier_protection_smoke as native_fixture
from apps import github_release_runner as runner
from packages.application import business_data_deploy_protection as deploy
from packages.application import business_data_held_formula as held
from packages.application import business_data_maintenance_pause as pause
from packages.application import root_storage_policy as storage

# PR 1697 authenticated these exact bytes. The live backup registry evolves
# independently and must never become the input to this historical transition.
REVIEWED_POLICY = ROOT / "ci/fixtures/pr1697/root_storage_policy_v1.json"


def storage_status(files, *, old):
    placement = storage.load_policy(REVIEWED_POLICY)["warehouse_recovery_placement_state"]
    with patch.object(storage, "placement_state", return_value={**placement, "activated": True, "nested_mount": True}):
        policy = storage.load_policy(REVIEWED_POLICY)
    # Synthetic mount/Finance readings. The common storage report, role reserves,
    # inventory reconciliation and alert generation run through the real collector.
    contracts = policy["storage_registry"]["filesystems"]
    observed = {}
    for device, (role, contract) in enumerate(contracts.items(), start=1):
        if not contract.get("active", True):
            continue
        observed[contract["path"]] = {
            **contract, "device": device, "mount_options": ",".join(contract["required_mount_options"]),
            "available_bytes": 80 * storage.GIB,
        }
    if old:
        policy["producers"] = [
            producer for producer in policy["producers"]
            if producer["owner"] != "search_cluster_cleaner_active_store"
        ]
    floor = {"finance_next_replacement_required_bytes": 28 * storage.GIB,
             "emergency_reserve_bytes": 4 * storage.GIB, "required_reserve_bytes": 32 * storage.GIB}
    with patch.object(storage, "_filesystem_status", side_effect=lambda path: observed[str(path)]), \
            patch.object(storage, "_scan_large_files", return_value=files), \
            patch.object(storage, "_scan_unregistered_large_destinations", return_value=[]), \
            patch.object(storage, "_finance_backup_floor", return_value=floor):
        return storage.collect_root_storage_status(policy=policy)


def change(source, keys, value):
    """Change a single observation without modifying the control."""
    changed = deepcopy(source)
    target = changed
    for key in keys[:-1]:
        target = target[key]
    target[keys[-1]] = value
    return changed


class StorageTransitionTests(unittest.TestCase):
    def setUp(self):
        path = "/opt/wb-core-runtime/state/cleaner-shadow-3d4fce612d89478187d4a4f80d5fbe12.sqlite3"
        file = dict(path=path, device=1, inode=13579, size_bytes=960126976, mtime_ns=1796801000000000000)
        unknown = dict(file, registered=False, owner=None, classification=None)
        known = dict(file, registered=True, owner="search_cluster_cleaner_active_store",
                     classification=storage.CLASS_ESSENTIAL)
        self.old = storage_status([unknown], old=True)
        self.new = storage_status([known], old=False)

    def test_only_the_selected_file_changes_owner(self):
        decision = transition.validate_storage_transition(self.old, self.new)
        self.assertEqual(decision["inode"], self.old["unregistered_large_root_files"][0]["inode"])
        self.assertEqual(decision["owner"], "search_cluster_cleaner_active_store")
        other_path = "/opt/wb-core-runtime/state/cleaner-shadow-" + "a" * 32 + ".sqlite3"
        old = deepcopy(self.old)
        old["large_root_files"][0]["path"] = other_path
        old["unregistered_large_root_files"][0]["path"] = other_path
        new = change(self.new, ("large_root_files", 0, "path"), other_path)
        with self.assertRaises(RuntimeError):
            transition.validate_storage_transition(old, new)

    def test_old_refusal_requires_the_single_measured_file(self):
        sibling = dict(self.old["unregistered_large_root_files"][0],
                       path="/opt/wb-core-runtime/state/cleaner-shadow-aabb.sqlite3")
        for keys, value in (
            (("alerts",), []),
            (("large_root_files",), []),
            (("alerts",), self.old["alerts"] + [{"code": "storage_reserve_breach"}]),
            (("unregistered_large_root_files",), [sibling]),
            (("policy_sha256",), "sha256:" + "f" * 64),
            (("unregistered_large_root_files",), [*self.old["unregistered_large_root_files"], sibling]),
            (("storage_registry", "ok"), False),
        ):
            with self.subTest(field=keys, value=value), self.assertRaises(RuntimeError):
                transition.validate_storage_transition(change(self.old, keys, value), self.new)

    def test_new_report_checks_identity_inventory_thresholds_and_reserves(self):
        for keys, value in (
            (("large_root_files", 0, "owner"), "other-store"),
            (("policy_sha256",), self.old["policy_sha256"]),
            (("large_root_files", 0, "inode"), 13580),
            (("large_root_files", 0, "device"), 2),
            (("large_root_files",), []),
            (("unregistered_large_root_files",), self.old["unregistered_large_root_files"]),
            (("alerts",), [{"code": "unexpected"}]),
            (("safe_for_discretionary_root_writes",), False),
            (("thresholds_bytes", "hard_deny_below"), 1),
            (("storage_registry", "roles", "backup", "required_reserve_bytes"), 1),
            (("storage_registry", "roles", "root", "reserve_breached"), True),
            (("storage_registry", "roles", "generation", "identity_ok"), False),
            (("storage_registry", "roles"), {}),
        ):
            with self.subTest(field=keys), self.assertRaises(RuntimeError):
                transition.validate_storage_transition(self.old, change(self.new, keys, value))

def native_cancellation(test, *, old_operation, new_operation, window):
    server = native_fixture.ProtectionTests("test_prepared_cancel_wins_and_then_sync_start_is_refused")
    server.setUp()
    test.addCleanup(server.doCleanups)
    server.options["window_id"] = window
    original = server.held()
    prepared = deploy.claim(server.runtime, old_operation, quiet_reader=server.quiet)
    cancelled = deploy.cancel_prepared(server.runtime, old_operation, prepared["fingerprint"])
    with test.assertRaises(RuntimeError):
        deploy.start(server.runtime, old_operation, "9" * 40)
    successor = deploy.claim(server.runtime, new_operation, quiet_reader=server.quiet)
    test.assertEqual(original, pause.load_state(server.runtime))
    test.assertEqual(deploy.load(server.runtime), successor)
    cancellation = json.loads(held.operation_file(server.runtime, old_operation, cancellation=True).read_text())
    test.assertEqual(cancellation["owner"], cancelled)
    audit = [json.loads(row) for row in (server.runtime / pause.AUDIT_FILENAME).read_text().splitlines()]
    return prepared, cancellation, successor, [row for row in audit if row.get("operation_id") == old_operation]


class ReleaseEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.operation = runner.operation_id(12345, 6789, "b" * 40, self.sha, "c" * 64)
        prepared, cancellation, owner, audit = native_cancellation(
            self, old_operation=transition.OLD_OPERATION, new_operation=self.operation, window=transition.WINDOW
        )
        # The native fixture signs its actual capture times and computed timer baseline.
        # Only production-specific constants are replaced, scoped to this test.
        self.enterContext(patch.object(transition, "OLD_PREPARED", prepared["fingerprint"]))
        self.enterContext(patch.object(transition, "BASELINE", prepared["baseline_fingerprint"]))
        self.evidence = dict(runtime_sha=transition.OLD_SHA, policy_bytes_sha256=transition.OLD_POLICY_BYTES,
                             metadata={"commit": transition.OLD_SHA, "deployment_complete": True}, owner=owner,
                             cancellation=cancellation, old_audit=audit, binding=dict(phase="held",
                             window_id=prepared["window_id"], baseline_fingerprint=prepared["baseline_fingerprint"]))

    def verify(self, evidence):
        transition.validate_transition_evidence(evidence, operation_id=self.operation, source_sha=self.sha)

    def test_native_cancel_and_new_prepare(self):
        self.verify(self.evidence)

    def test_reject_old_release_or_pause_drift(self):
        for keys, value in (
            (("runtime_sha",), self.sha),
            (("metadata", "commit"), self.sha),
            (("metadata", "deployment_complete"), False),
            (("policy_bytes_sha256",), "f" * 64),
            (("binding", "window_id"), "another-maintenance-window"),
            (("binding", "baseline_fingerprint"), "sha256:" + "f" * 64),
            (("binding", "phase"), "restored"),
            (("old_audit", 0, "fingerprint"), "sha256:" + "f" * 64),
            (("old_audit", 1, "operation_id"), self.operation),
            (("old_audit",), [*self.evidence["old_audit"], dict(event="deploy_mutation_started")]),
            (("cancellation", "fingerprint"), "sha256:" + "e" * 64),
        ):
            with self.subTest(field=keys), self.assertRaises(RuntimeError):
                self.verify(change(self.evidence, keys, value))

    def test_signed_but_foreign_or_started_owner_is_rejected(self):
        for role in ("owner", "cancellation"):
            for field, value in (("phase", "mutation_started"), ("operation_id", "release-v3-" + "e" * 32),
                                 ("window_id", "foreign-window"), ("expected_sha", "a" * 40)):
                evidence = deepcopy(self.evidence)
                record = evidence["owner"] if role == "owner" else evidence["cancellation"]["owner"]
                record[field] = value
                record["fingerprint"] = deploy._fingerprint(record)
                if role == "cancellation":
                    outer = evidence["cancellation"]
                    outer["fingerprint"] = pause.fingerprint({key: value for key, value in outer.items() if key != "fingerprint"})
                    evidence["old_audit"][-1]["fingerprint"] = record["fingerprint"]
                with self.subTest(role=role, field=field), self.assertRaises(RuntimeError):
                    self.verify(evidence)


class ReviewedPackageTests(unittest.TestCase):
    def setUp(self):
        self.source_sha = "a" * 40
        self.operation = runner.operation_id(23456, 6789, "b" * 40, self.source_sha, "c" * 64)
        raw = {name: (REVIEWED_POLICY if name == transition.POLICY else ROOT / name).read_bytes()
               for name in transition.PACKAGE_PATHS}
        self.payload = {
            "source_sha": self.source_sha, "operation_id": self.operation,
            "files": {name: base64.b64encode(blob).decode() for name, blob in raw.items()},
            "hashes": {name: transition.sha(blob) for name, blob in raw.items()},
            "native_hashes": {name: "d" * 64 for name in transition.NATIVE_PATHS},
        }
        self.pins = deepcopy({k: self.payload[k] for k in ("operation_id", "source_sha", "hashes", "native_hashes")})

    def test_release_run_gate_plan_and_merged_commit_must_match(self):
        head = "b" * 40
        repo = {"full_name": runner.REPOSITORY}
        evidence = dict(gate_run_id=123, release_run_id=456, pr_number=789, head=head, jobs_ok=True,
            gate=dict(id=123, name=runner.WORKFLOW_NAME, path=runner.WORKFLOW_PATH, event="pull_request",
                      run_attempt=1, status="completed", conclusion="success", head_sha=head, repository=repo,
                      pull_requests=[{"number": 789}]),
            plan=dict(base_sha=transition.SUCCESSOR_BASE, head_sha=head, pull_request=789,
                      release_kind="live_runtime", plan_sha256="c" * 64),
            pr=dict(number=789, merged=True, merge_commit_sha=self.source_sha,
                    head=dict(sha=head, repo=repo), base=dict(ref="main", repo=repo)),
            reviewed_tree="f" * 40, commit=dict(sha=self.source_sha, tree={"sha": "f" * 40},
                parents=[{"sha": transition.SUCCESSOR_BASE}]), current_main=self.source_sha,
            release=dict(id=456, name="Release Runner", path=".github/workflows/release-runner.yml",
                         event="workflow_dispatch", run_attempt=1, head_sha=transition.SUCCESSOR_BASE,
                         head_branch="main", status="in_progress",
                         conclusion=None, repository=repo))
        expected = runner.operation_id(123, 789, transition.SUCCESSOR_BASE, head, "c" * 64)
        self.assertEqual(transition.validate_release_evidence(evidence, source_sha=self.source_sha), expected)
        for keys, value in (
            (("current_main",), head), (("commit", "parents"), []), (("jobs_ok",), False),
            (("commit", "tree", "sha"), head), (("release", "head_sha"), head),
            (("gate", "id"), 455), (("release", "id"), 123), (("release", "run_attempt"), 2),
            (("plan", "base_sha"), head), (("plan", "head_sha"), self.source_sha),
            (("pr", "merge_commit_sha"), head), (("gate", "pull_requests"), [{"number": 23}]),
        ):
            with self.subTest(field=keys), self.assertRaises(RuntimeError):
                transition.validate_release_evidence(change(evidence, keys, value), source_sha=self.source_sha)

    def test_another_policy_is_rejected_even_with_matching_manifest(self):
        name = transition.POLICY
        changed = REVIEWED_POLICY.read_bytes() + b"\n"
        self.payload["files"][name] = base64.b64encode(changed).decode()
        self.payload["hashes"][name] = self.pins["hashes"][name] = transition.sha(changed)
        with self.assertRaisesRegex(RuntimeError, "cleaner-storage-presync-candidate-policy"):
            transition.validate_package(self.payload, expected=self.pins)

    def test_checksums_are_bound_to_the_separate_checkout_manifest(self):
        transition.validate_package(self.payload, expected=self.pins)
        name = "packages/application/root_storage_policy.py"
        altered = base64.b64decode(self.payload["files"][name]) + b"\n# fixture\n"
        for refresh_checksum in (False, True):
            payload = deepcopy(self.payload)
            payload["files"][name] = base64.b64encode(altered).decode()
            if refresh_checksum:
                payload["hashes"][name] = transition.sha(altered)
            with self.subTest(refresh_checksum=refresh_checksum), self.assertRaises(RuntimeError):
                transition.validate_package(payload, expected=self.pins)
        for keys, value in (
            (("source_sha",), "e" * 40), (("operation_id",), transition.OLD_OPERATION),
            (("native_hashes", transition.NATIVE_PATHS[0]), "e" * 64),
            (("files",), {}), (("files", "unknown.py"), ""),
        ):
            with self.subTest(keys=keys), self.assertRaises(RuntimeError):
                transition.validate_package(change(self.payload, keys, value), expected=self.pins)

    def test_canonical_fallback_passes_independent_pins_to_the_readonly_checker(self):
        import apps
        adapter = SimpleNamespace(ROOT=ROOT, _run_command=None, _remote_shell_command=None)
        self.enterContext(patch.object(apps, "registry_upload_http_entrypoint_hosted_runtime", adapter, create=True))
        target = SimpleNamespace(target_id="wb_core_eu_hosted_runtime_active", target_dir=str(transition.APP),
                                 runtime_env={"REGISTRY_UPLOAD_RUNTIME_DIR": str(transition.RUNTIME)})
        with patch.dict(os.environ, {"WB_CORE_RELEASE_OPERATION_ID": self.operation}), \
                patch.object(transition, "build_package", return_value=self.payload) as build, \
                patch.object(transition, "canonical_successor_operation", return_value="unrelated") as gate, \
                patch.object(adapter, "_remote_shell_command", side_effect=lambda _, command: shlex.split(command)), \
                patch.object(subprocess, "run") as invoke:
            with self.assertRaises(RuntimeError):
                transition.run_transition(target)
            invoke.assert_not_called()
            gate.return_value = self.operation
            transition.run_transition(target)
            gate.assert_called_with(self.source_sha)
            build.assert_called_with(adapter.ROOT, operation_id=self.operation)
            invoke.assert_called_once()
        argv = invoke.call_args.args[0]
        self.assertEqual(argv[:4], ["python3", "-I", "-B", "-c"])
        namespace = {"__name__": "fixture_checker"}
        exec(compile(argv[4], "<checkout-bound checker>", "exec"), namespace)
        namespace["validate_package"](json.loads(invoke.call_args.kwargs["input"]))
        self.assertEqual(namespace["PINNED_MANIFEST"], self.pins)

        def interrupt_first_read(command, **kwargs):
            self.assertEqual(command[1:4], ["-I", "-B", "-c"])
            self.assertEqual(command[5], "legacy")
            stage = Path(command[6])
            self.assertEqual(json.loads((stage / "package.json").read_bytes()), self.payload)
            child = {"__name__": "fixture_child"}
            exec(compile(command[4], "<staged checker>", "exec"), child)
            self.assertEqual(child["PINNED_MANIFEST"], self.pins)
            child["validate_package"](self.payload)
            raise subprocess.CalledProcessError(3, ["fixture-legacy-read"])

        with patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(self.payload).encode()))), \
                patch.object(tempfile, "tempdir", str(Path(tempfile.gettempdir()).resolve())), \
                patch.object(subprocess, "run", side_effect=interrupt_first_read) as child_process:
            with self.assertRaises(subprocess.CalledProcessError):
                namespace["remote_main"]()
            child_process.assert_called_once()


if __name__ == "__main__":
    unittest.main()
