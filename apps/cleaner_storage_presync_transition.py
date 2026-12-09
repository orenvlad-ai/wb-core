"""One closed, read-only storage checker transition in the canonical deploy.

The old report is retained unchanged. A complete candidate checker, pinned to
the clean release checkout, must independently pass against the same inode.
Nothing is installed here; only the usual deploy may subsequently sync code.
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

OLD_SHA = "bc8e625010b9669863e0b0abe6d37b209f0673df"
SUCCESSOR_BASE = "c53771dd546cc3e161028817da900f8783fec6be"
OLD_OPERATION = "release-v3-39d9a6972b8f62bdcc790546abf95743"
OLD_PREPARED = "sha256:be3bee8a202154a561c37c18d68f90407fa971f7c61de62db478a6f19f1d5a3f"
WINDOW = "wbc0242-module-review-20261209-0947"
BASELINE = "sha256:c501b719718cdf0b94644f326c02534a66e09d205e3a4eff7bf28c5c9fbfd714"
OLD_POLICY_BYTES = "43d8f8b2b1a4dc6a4de6875cc027f53aa7daa36e616aa5b01bc655c8f88127d1"
OLD_POLICY_EFFECTIVE = "sha256:01ace3fcfb711ecc18a463fd630ffcf42afb6b0b5c73683165c3d0ff1aaf9ad9"
NEW_POLICY_BYTES = "e17d2ef770daef2cc9b733e24ff897450e7e9f2683379a0e968e2f2395ed2bce"
NEW_POLICY_EFFECTIVE = "sha256:3bf98ced418bf7432c148b42c099dbfd3bedacce6247a463330e177e16ccd937"
# Replaced once in the trusted SSH command from the validated Git object list,
# never obtained from the stdin package. The child receives that same source.
PINNED_MANIFEST = None
APP = Path("/opt/wb-core-runtime/app")
RUNTIME = Path("/opt/wb-core-runtime/state")
ACTIVE_FILENAME = "cleaner-shadow-3d4fce612d89478187d4a4f80d5fbe12.sqlite3"
POLICY = "artifacts/registry_upload_http_entrypoint/root_storage_policy_v1.json"
SELF = "apps/cleaner_storage_presync_transition.py"
CHECKER_MODULES = (
    "business_data_heavy_admission", "business_data_procedure_admission",
    "business_data_write_barrier", "finance_backup_admission", "finance_backup_compression",
    "finance_generation_filesystem", "finance_raw_storage", "finance_storage_backup_rotation",
    "finance_storage_migration", "finance_storage_snapshot_retention", "root_storage_policy",
    "search_cluster_cleaner_admission", "search_cluster_cleaner_storage_registration",
    "search_cluster_cleaner_store", "sqlite_contention", "sqlite_schema", "storage_registry",
    "warehouse_recovery_placement", "web_source_rollback_registration",
)
PACKAGE_PATHS = tuple("packages/application/" + name + ".py" for name in CHECKER_MODULES) + (
    "packages/contracts/search_cluster_cleaner.py", POLICY, SELF,
)
NATIVE_PATHS = tuple(sorted(set(tuple("packages/application/" + name + ".py" for name in (
    "business_data_deploy_protection", "business_data_maintenance_pause",
    "business_data_schedule_profile", "business_data_procedure_admission",
    "business_data_write_barrier", "business_data_heavy_admission",
)) + tuple(name for name in PACKAGE_PATHS if name.startswith("packages/") and
           not name.endswith("search_cluster_cleaner_storage_registration.py")) +
    ("apps/business_data_maintenance.py", "apps/seller_portal_automation_guard.py",
     "apps/sheet_vitrina_v1_auto_refresh_tick.py", "packages/application/sheet_vitrina_v1_auto_refresh.py",
     "packages/application/sheet_vitrina_v1_control_refresh_canary.py",
     "packages/application/sheet_vitrina_v1_night_refresh_experiment.py", "packages/business_time.py"))))
MAX_PACKAGE = 4 * 1024 * 1024


def require(condition, reason):
    if not condition:
        raise RuntimeError("cleaner-storage-presync-" + reason)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def signed(value):
    return "sha256:" + sha(json.dumps({k: v for k, v in value.items() if k != "fingerprint"},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())


def validate_transition_evidence(evidence, *, operation_id, source_sha):
    require(re.fullmatch(r"[0-9a-f]{40}", source_sha or "") is not None and source_sha != OLD_SHA, "source-sha")
    require(re.fullmatch(r"release-v3-[0-9a-f]{32}", operation_id or "") is not None
            and operation_id != OLD_OPERATION, "successor-operation")
    require(evidence["runtime_sha"] == OLD_SHA
            and evidence["metadata"].get("commit") == OLD_SHA
            and evidence["metadata"].get("deployment_complete") is True, "old-runtime")
    require(evidence["policy_bytes_sha256"] == OLD_POLICY_BYTES, "old-policy")
    owner = evidence["owner"]
    require(owner.get("schema") == "business_data_deploy_owner_v1"
            and owner.get("phase") == "prepared" and owner.get("expected_sha") == ""
            and owner.get("operation_id") == operation_id
            and owner.get("window_id") == WINDOW and owner.get("baseline_fingerprint") == BASELINE
            and owner.get("fingerprint") == signed(owner), "new-prepared-owner")
    cancellation = evidence["cancellation"]
    require(cancellation.get("schema_version") == "held_deploy_legacy_cancellation_v1"
            and cancellation.get("fingerprint") == signed(cancellation), "cancellation-receipt")
    old = cancellation["owner"]
    require(old.get("schema") == "business_data_deploy_owner_v1"
            and old.get("phase") == "cancelled" and old.get("expected_sha") == ""
            and old.get("operation_id") == OLD_OPERATION and old.get("window_id") == WINDOW
            and old.get("baseline_fingerprint") == BASELINE
            and old.get("fingerprint") == signed(old), "cancelled-owner")
    events = evidence["old_audit"]
    require(len(events) == 2 and [row.get("event") for row in events] == ["deploy_prepared", "deploy_cancelled"]
            and events[0].get("fingerprint") == OLD_PREPARED
            and events[1].get("fingerprint") == old["fingerprint"]
            and all(row.get("operation_id") == OLD_OPERATION and row.get("window_id") == WINDOW
                    and row.get("expected_sha") == "" for row in events), "old-audit")
    require(evidence["binding"].get("window_id") == WINDOW
            and evidence["binding"].get("baseline_fingerprint") == BASELINE
            and evidence["binding"].get("phase") == "held", "held-binding")


def validate_storage_transition(old_status, new_status):
    require(old_status.get("policy_sha256") == OLD_POLICY_EFFECTIVE, "old-effective-policy")
    require(new_status.get("policy_sha256") == NEW_POLICY_EFFECTIVE, "new-effective-policy")
    require(old_status.get("thresholds_bytes") == new_status.get("thresholds_bytes")
            and isinstance(old_status.get("thresholds_bytes"), dict), "storage-threshold-drift")
    for report in (old_status, new_status):
        registry = report.get("storage_registry", {})
        require(report.get("contract_version") == "wb_core_root_storage_policy_v1"
                and registry.get("contract_version") == "wb_core_storage_registry_v1"
                and registry.get("current_root_producer_violations") == []
                and registry.get("unregistered_destination_violations") == []
                and registry.get("alerts") == [], "incomplete-storage-report")
        require(set(registry.get("roles", {})) == {"root", "backup", "generation", "warehouse_backup"}, "storage-roles")
        for role, value in registry["roles"].items():
            require(value.get("identity_ok") is True and value.get("identity_error_fields") == []
                    and value.get("reserve_breached") is False
                    and isinstance(value.get("required_reserve_bytes"), int) and value["required_reserve_bytes"] >= 0
                    and value.get("available_bytes", -1) >= value["required_reserve_bytes"]
                    and value.get("available_after_reserve_bytes") == value["available_bytes"] - value["required_reserve_bytes"],
                    "storage-role-not-healthy")
            prior = old_status["storage_registry"]["roles"][role]
            require(all(value.get(key) == prior.get(key) for key in ("reserve_mode", "required_reserve_bytes")), "reserve-drift")
    unknown = old_status.get("unregistered_large_root_files")
    require(isinstance(unknown, list) and len(unknown) == 1
            and old_status.get("storage_registry", {}).get("ok") is True
            and old_status.get("alerts") == [{"code": "unregistered_large_root_producer", "severity": "critical", "count": 1}],
            "old-refusal-not-exact")
    require(new_status.get("unregistered_large_root_files") == []
            and new_status.get("storage_registry", {}).get("ok") is True
            and new_status.get("alerts") == []
            and new_status.get("safe_for_discretionary_root_writes") is True, "new-storage-not-healthy")
    before = unknown[0]
    require(before.get("path") == str(RUNTIME / ACTIVE_FILENAME),
            "selected-path")
    require([row for row in old_status.get("large_root_files", []) if row.get("registered") is not True] == unknown,
            "old-inventory-mismatch")
    require([row for row in old_status.get("large_root_files", []) if row.get("path") != before["path"]]
            == [row for row in new_status.get("large_root_files", []) if row.get("path") != before["path"]],
            "non-target-inventory-drift")
    after = [row for row in new_status.get("large_root_files", []) if row.get("path") == before.get("path")]
    require(len(after) == 1 and after[0].get("registered") is True
            and after[0].get("owner") == "search_cluster_cleaner_active_store"
            and after[0].get("classification") == "essential_bounded_business_writer"
            and all(before.get(key) == after[0].get(key) for key in ("path", "device", "inode", "size_bytes", "mtime_ns")),
            "selected-inode-drift")
    return {key: after[0][key] for key in ("path", "device", "inode", "size_bytes", "mtime_ns", "owner")}


def _regular_bytes(path, maximum=MAX_PACKAGE):
    require(path.is_absolute() and path.resolve(strict=True) == path, "noncanonical-path")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= maximum, "unsafe-file")
        value = stream.read(maximum + 1)
    require(len(value) <= maximum, "oversized-file")
    return value


def build_package(root, *, operation_id):
    root = Path(root).resolve()
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root)
    require(not git("status", "--porcelain").strip(), "dirty-checkout")
    source_sha = git("rev-parse", "HEAD").decode().strip()
    require(git("show", "-s", "--format=%P", source_sha).decode().split() == [SUCCESSOR_BASE], "successor-parent")
    files = {}
    for name in PACKAGE_PATHS:
        raw = _regular_bytes(root / name)
        require(raw == git("show", source_sha + ":" + name), "source-tree-drift")
        files[name] = base64.b64encode(raw).decode()
    result = {"source_sha": source_sha, "operation_id": operation_id, "files": files,
        "hashes": {name: sha(base64.b64decode(raw)) for name, raw in files.items()},
        "native_hashes": {name: sha(git("show", OLD_SHA + ":" + name)) for name in NATIVE_PATHS}}
    validate_package(result, expected={key: result[key] for key in ("source_sha", "operation_id", "hashes", "native_hashes")})
    return result


def validate_package(payload, *, expected=None):
    expected = PINNED_MANIFEST if expected is None else expected
    require(isinstance(expected, dict) and set(expected) == {"source_sha", "operation_id", "hashes", "native_hashes"}, "missing-trusted-manifest")
    require(set(payload) == {"source_sha", "operation_id", "files", "hashes", "native_hashes"}, "package-schema")
    require(re.fullmatch(r"[0-9a-f]{40}", payload["source_sha"] or "") is not None, "package-sha")
    require(set(payload["files"]) == set(PACKAGE_PATHS) and set(payload["hashes"]) == set(PACKAGE_PATHS)
            and set(payload["native_hashes"]) == set(NATIVE_PATHS), "package-paths")
    require(all(payload.get(key) == value for key, value in expected.items()), "trusted-package-binding")
    for name in PACKAGE_PATHS:
        raw = base64.b64decode(payload["files"][name], validate=True)
        require(sha(raw) == payload["hashes"][name], "package-digest")
    require(payload["hashes"][POLICY] == NEW_POLICY_BYTES, "candidate-policy")


def _landlock_read_only():
    """Kernel-enforced denial of filesystem writes/TCP without mount changes."""
    require(sys.platform == "linux" and os.uname().machine in {"x86_64", "aarch64"}, "landlock-platform")
    libc = ctypes.CDLL(None, use_errno=True)
    abi = libc.syscall(444, 0, 0, 1)
    require(abi >= 4, "landlock-abi")
    class Ruleset(ctypes.Structure):
        _fields_ = [("handled_access_fs", ctypes.c_uint64), ("handled_access_net", ctypes.c_uint64)]
    # WRITE_FILE, REMOVE_*, MAKE_*, REFER, TRUNCATE. Reads/exec retain existing
    # permissions; an empty ruleset grants no write or TCP bind/connect rights.
    rights = (1 << 1) | sum(1 << bit for bit in range(4, 15))
    rules = Ruleset(rights, 3)
    descriptor = libc.syscall(444, ctypes.byref(rules), ctypes.sizeof(rules), 0)
    require(descriptor >= 0, "landlock-create")
    try:
        require(libc.prctl(38, 1, 0, 0, 0) == 0 and libc.syscall(446, descriptor, 0) == 0, "landlock-enforce")
    finally:
        os.close(descriptor)


def _legacy_evidence(payload):
    for name, digest in payload["native_hashes"].items():
        require(sha(_regular_bytes(APP / name)) == digest, "installed-guard-source")
    sys.path.insert(0, str(APP))
    from packages.application import business_data_deploy_protection as deploy
    from packages.application import business_data_schedule_profile as schedule
    owner = deploy.load(RUNTIME)
    binding = deploy._binding(RUNTIME, owner)
    cancellation = schedule.read_private(RUNTIME / (".business-data-held-cancel-" + OLD_OPERATION + ".json"))
    rows = [json.loads(line) for line in _regular_bytes(RUNTIME / ".business-data-maintenance-pause-audit.jsonl").splitlines() if line.strip()]
    result = {"runtime_sha": _regular_bytes(APP / ".wb-core-runtime-sha").decode().strip(),
        "metadata": json.loads(_regular_bytes(APP / ".wb-core-deploy.json")),
        "policy_bytes_sha256": sha(_regular_bytes(APP / POLICY)),
        "owner": owner, "binding": {key: binding[key] for key in ("window_id", "baseline_fingerprint", "phase")},
        "cancellation": cancellation, "old_audit": [row for row in rows if row.get("operation_id") == OLD_OPERATION]}
    validate_transition_evidence(result, operation_id=payload["operation_id"], source_sha=payload["source_sha"])
    return result


def _child(mode, directory):
    directory = Path(directory).resolve(strict=True)
    payload = json.loads(_regular_bytes(directory / "package.json"))
    validate_package(payload)
    for name, digest in payload["hashes"].items():
        require(sha(_regular_bytes(directory / name)) == digest, "staged-package-drift")
    _landlock_read_only()
    if mode == "legacy":
        evidence = _legacy_evidence(payload)
        # The native old checker is genuine and its entire report is retained.
        from packages.application.root_storage_policy import load_policy, collect_root_storage_status
        result = {"evidence": evidence, "status": collect_root_storage_status(policy=load_policy(APP / POLICY))}
    else:
        require(mode == "candidate", "child-mode")
        sys.path.insert(0, str(directory))
        from packages.application.root_storage_policy import load_policy, collect_root_storage_status
        result = collect_root_storage_status(policy=load_policy(directory / POLICY))
    print(json.dumps(result, sort_keys=True))


def remote_main():
    raw = sys.stdin.buffer.read(MAX_PACKAGE + 1)
    require(len(raw) <= MAX_PACKAGE, "package-size")
    payload = json.loads(raw)
    validate_package(payload)
    # The invoking source is the exact helper from the same reviewed checkout.
    require(sha(base64.b64decode(payload["files"][SELF])) == payload["hashes"][SELF], "helper-source")
    with tempfile.TemporaryDirectory(prefix="wb-core-cleaner-storage-check-") as temporary:
        directory = Path(temporary)
        os.chmod(directory, 0o700)
        for name, encoded in payload["files"].items():
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(base64.b64decode(encoded, validate=True))
            path.chmod(0o400)
        (directory / "package.json").write_bytes(raw)
        (directory / "package.json").chmod(0o400)
        def child(mode):
            source = render_bootstrap(_regular_bytes(directory / SELF).decode(), PINNED_MANIFEST)
            completed = subprocess.run([sys.executable, "-I", "-B", "-c", source, mode, str(directory)],
                check=True, capture_output=True, text=True, timeout=180)
            return json.loads(completed.stdout)
        before = child("legacy")
        candidate = child("candidate")
        identity = validate_storage_transition(before["status"], candidate)
        after = child("legacy")
        require(after["evidence"] == before["evidence"], "legacy-evidence-drift")
        validate_storage_transition(after["status"], candidate)
        print(json.dumps({"stage": "root-storage-preflight", "ok": True,
            "transition": "exact-active-cleaner-storage-registration", "source_sha": payload["source_sha"],
            "operation_id": payload["operation_id"], "package_hashes": payload["hashes"],
            "original_release_run_id": 48282719392, "original_gate_run_id": 48282159814,
            "original_operation_id": OLD_OPERATION, "old_runtime_sha": OLD_SHA,
            "cancellation_fingerprint": before["evidence"]["cancellation"]["fingerprint"],
            "prepared_fingerprint": before["evidence"]["owner"]["fingerprint"],
            "window_id": WINDOW, "baseline_fingerprint": BASELINE,
            "selected_file": {key: value for key, value in identity.items() if key != "path"},
            "old_status_sha256": sha(json.dumps(before["status"], sort_keys=True).encode()),
            "candidate_status_sha256": sha(json.dumps(candidate, sort_keys=True).encode()),
            "candidate_policy_sha256": candidate["policy_sha256"],
            "roles": {role: {key: value[key] for key in
                ("identity_ok", "reserve_breached", "required_reserve_bytes", "available_bytes")}
                for role, value in candidate["storage_registry"]["roles"].items()}}, sort_keys=True))


def render_bootstrap(source, manifest):
    sentinel = "\n" + "PINNED_MANIFEST" + " = None\n"
    require(source.count(sentinel) == 1, "bootstrap-source")
    return source.replace(sentinel, "\nPINNED_MANIFEST = " + repr(manifest) + "\n", 1)


def validate_release_evidence(evidence, *, source_sha):
    from apps import github_release_runner as release
    gate, plan, pr, commit, current = (evidence[key] for key in ("gate", "plan", "pr", "commit", "release"))
    head, number, gate_id = evidence["head"], evidence["pr_number"], evidence["gate_run_id"]
    require(evidence["current_main"] == source_sha
            and commit.get("sha") == source_sha
            and [row.get("sha") for row in commit.get("parents", [])] == [SUCCESSOR_BASE], "release-merge-parent")
    require(re.fullmatch(r"[0-9a-f]{40}", evidence["reviewed_tree"] or "") is not None
            and commit.get("tree", {}).get("sha") == evidence["reviewed_tree"], "release-reviewed-tree")
    require(current.get("id") == evidence["release_run_id"]
            and current.get("name") == "Release Runner"
            and current.get("path") == ".github/workflows/release-runner.yml"
            and current.get("event") == "workflow_dispatch" and current.get("run_attempt") == 1
            and current.get("head_sha") == SUCCESSOR_BASE
            and current.get("head_branch") == "main" and current.get("status") == "in_progress"
            and current.get("conclusion") is None
            and current.get("repository", {}).get("full_name") == release.REPOSITORY, "release-workflow")
    require(gate.get("id") == gate_id and gate.get("name") == release.WORKFLOW_NAME
            and gate.get("path") == release.WORKFLOW_PATH and gate.get("event") == "pull_request"
            and gate.get("run_attempt") == 1 and gate.get("status") == "completed"
            and gate.get("conclusion") == "success" and gate.get("head_sha") == head
            and gate.get("repository", {}).get("full_name") == release.REPOSITORY
            and evidence["jobs_ok"] is True, "release-gate")
    require(plan.get("base_sha") == SUCCESSOR_BASE and plan.get("head_sha") == head
            and plan.get("pull_request") == number and plan.get("release_kind") == "live_runtime"
            and re.fullmatch(r"[0-9a-f]{64}", plan.get("plan_sha256", "")) is not None
            and pr.get("number") == number and pr.get("merged") is True
            and pr.get("merge_commit_sha") == source_sha and pr.get("head", {}).get("sha") == head
            and pr.get("head", {}).get("repo", {}).get("full_name") == release.REPOSITORY
            and pr.get("base", {}).get("ref") == "main"
            and pr.get("base", {}).get("repo", {}).get("full_name") == release.REPOSITORY, "release-plan-pr")
    links = gate.get("pull_requests")
    require(isinstance(links, list) and (not links or release.workflow_pr(gate) == number), "release-gate-pr-links")
    return release.operation_id(gate_id, number, SUCCESSOR_BASE, head, plan["plan_sha256"])


def canonical_successor_operation(source_sha):
    """Exact dispatch/Gate proof; shared Runner admission rules stay untouched."""
    from apps import github_release_runner as release
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.environ.get("GITHUB_WORKFLOW") == "Release Runner"
            and os.environ.get("GITHUB_REPOSITORY") == release.REPOSITORY
            and os.environ.get("GITHUB_REF") == "refs/heads/main"
            and bool(os.environ.get("GITHUB_TOKEN")), "release-context")
    identifiers = {}
    for key in ("WB_CORE_RELEASE_PR", "GATE_RUN_ID", "GITHUB_RUN_ID"):
        raw = os.environ.get(key, "")
        require(re.fullmatch(r"[1-9][0-9]*", raw) is not None, "release-context-id")
        identifiers[key] = int(raw)
    head = os.environ.get("WB_CORE_RELEASE_HEAD", "")
    require(re.fullmatch(r"[0-9a-f]{40}", head) is not None, "release-context-head")
    client = release.GitHub(release.REPOSITORY, os.environ["GITHUB_TOKEN"])
    try:
        gate, plan = release.collect_plan(client, identifiers["GATE_RUN_ID"])
        evidence = dict(gate=gate, plan=plan, head=head, pr_number=identifiers["WB_CORE_RELEASE_PR"],
            reviewed_tree=subprocess.check_output(["git", "rev-parse", "--verify", head + "^{tree}"],
                cwd=release.ROOT, text=True).strip(),
            gate_run_id=identifiers["GATE_RUN_ID"], release_run_id=identifiers["GITHUB_RUN_ID"],
            jobs_ok=release.successful_jobs(client, identifiers["GATE_RUN_ID"]),
            pr=client.get("/pulls/" + str(identifiers["WB_CORE_RELEASE_PR"])),
            commit=client.get("/git/commits/" + source_sha),
            release=client.get("/actions/runs/" + str(identifiers["GITHUB_RUN_ID"])),
            current_main=client.get("/git/ref/heads/main").get("object", {}).get("sha"))
    except Exception:
        raise RuntimeError("cleaner-storage-presync-release-evidence-unavailable") from None
    return validate_release_evidence(evidence, source_sha=source_sha)


def eligible(target):
    """Cheap routing only; all acceptance proofs still run inside transition."""
    if (getattr(target, "target_id", None) != "wb_core_eu_hosted_runtime_active"
            or getattr(target, "target_dir", None) != str(APP)
            or getattr(target, "runtime_env", {}).get("REGISTRY_UPLOAD_RUNTIME_DIR") != str(RUNTIME)
            or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or os.environ.get("GITHUB_WORKFLOW") != "Release Runner"
            or os.environ.get("GITHUB_REPOSITORY") != "orenvlad-ai/wb-core"
            or os.environ.get("GITHUB_REF") != "refs/heads/main"
            or not os.environ.get("WB_CORE_RELEASE_OPERATION_ID")):
        return False
    try:
        parents = subprocess.check_output(["git", "show", "-s", "--format=%P", "HEAD"],
            cwd=Path(__file__).resolve().parents[1]).decode().split()
    except (OSError, subprocess.CalledProcessError):
        return False
    return parents == [SUCCESSOR_BASE]


def run_transition(target):
    """Called only by canonical deploy; no alternate deploy or target argument."""
    from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
    require(getattr(target, "target_id", None) == "wb_core_eu_hosted_runtime_active"
            and Path(getattr(target, "target_dir", "")) == APP
            and Path(getattr(target, "runtime_env", {}).get("REGISTRY_UPLOAD_RUNTIME_DIR", "")) == RUNTIME, "target")
    operation = os.environ.get("WB_CORE_RELEASE_OPERATION_ID", "")
    payload = build_package(hosted.ROOT, operation_id=operation)
    require(canonical_successor_operation(payload["source_sha"]) == operation, "canonical-release-context")
    import shlex
    source = base64.b64decode(payload["files"][SELF]).decode()
    manifest = {key: payload[key] for key in ("source_sha", "operation_id", "hashes", "native_hashes")}
    source = render_bootstrap(source, manifest)
    command = hosted._remote_shell_command(target, "python3 -I -B -c " + shlex.quote(source))
    subprocess.run(command, input=json.dumps(payload).encode(), check=True, timeout=600)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] in {"legacy", "candidate"}:
        _child(sys.argv[1], sys.argv[2])
    else:
        require(len(sys.argv) == 1, "arguments")
        remote_main()
