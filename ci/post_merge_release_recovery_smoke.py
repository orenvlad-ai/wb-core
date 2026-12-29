#!/usr/bin/env python3
"""Offline regression checks for the bounded post-merge recovery lane."""

from __future__ import annotations

import ast
from copy import deepcopy
import io
import json
import os
import shlex
import sqlite3
import subprocess
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ci import post_merge_release_recovery as recovery


M = "a" * 40
C1 = "b" * 40
C2 = "c" * 40
FINGERPRINT = "d" * 64


class CommentsClient:
    repository = recovery.REPOSITORY

    def __init__(self, values: list[str] | None = None, *, ambiguous_post: bool = False) -> None:
        self.values = list(values or [])
        self.ambiguous_post = ambiguous_post

    def get(self, path: str):
        if path.startswith("/issues/"):
            return [{"body": body} for body in self.values]
        if path == "/git/ref/heads/main":
            return {"object": {"sha": C2}}
        raise AssertionError(path)

    def post(self, path: str, body: dict):
        assert path.startswith("/issues/")
        self.values.append(body["body"])
        if self.ambiguous_post:
            raise recovery.release.RunnerError("github-transport:lost")
        return {"id": len(self.values)}


def expect_reason(reason: str, call) -> None:
    try:
        call()
    except recovery.RecoveryError as exc:
        assert exc.reason == reason, (exc.reason, reason)
    else:
        raise AssertionError(f"expected {reason}")


def failure_log(exit_status: int = 3, *, exact_stage: bool = True) -> bytes:
    stage = (
        'run_stage("readback", root_storage_commands["status_artifact_readback"])'
        if exact_stage
        else 'run_stage("restart", restart_command)'
    )
    return f"""
python3 apps/github_release_runner.py run --workflow-run-id "77" --output receipt.json
deploy_current_checkout
{stage}
apps/root_storage_policy.py --policy-file /runtime/root_storage_policy_v1.json status-readback
subprocess.CalledProcessError: Command ['ssh'] returned non-zero exit status {exit_status}.
""".encode()


def registry_precheck_log(
    gate_run_id: int = 35840710978, *, exit_status: int = 1, exact_stage: bool = True
) -> bytes:
    registry_line = (
        "registry_state_before = unit_state(registry_service)\n"
        "RuntimeError: systemd quiesce service state is invalid: wb-core-registry-http.service\n"
        if exact_stage
        else "RuntimeError: systemd quiesce service state is invalid: wb-core-autoanswers-worker.service\n"
    )
    return f'''python3 apps/github_release_runner.py run --workflow-run-id "{gate_run_id}" --output receipt.json
deploy_current_checkout
wb_autoanswers_activation.py prepare-deploy
{registry_line}subprocess.CalledProcessError: canonical wb_autoanswers_activation.py prepare-deploy
returned non-zero exit status {exit_status}.
'''.encode()


def worker_health_precheck_log(
    gate_run_id: int = 36274008618, *, exit_status: int = 1, exact_stage: bool = True
) -> bytes:
    worker_line = (
        "service_states_before = [unit_state(unit) for unit in services]\n"
        "RuntimeError: systemd quiesce unit is unhealthy: wb-core-autoanswers-worker.service\n"
        if exact_stage else
        "RuntimeError: systemd quiesce unit is unhealthy: wb-core-autoanswers-worker.service\n"
    )
    return f'''python3 apps/github_release_runner.py run --workflow-run-id "{gate_run_id}" --output receipt.json
deploy_current_checkout
wb_autoanswers_activation.py prepare-deploy
{worker_line}subprocess.CalledProcessError: Command ['ssh', 'wb_autoanswers_activation.py prepare-deploy'] returned non-zero exit status {exit_status}.
'''.encode()


def test_failure_evidence() -> None:
    proof = recovery._prove_failed_stage(failure_log(), 77, "One-shot deployed release")
    assert proof["stage"] == "root-storage-status-artifact-readback"
    assert proof["exit_status"] == 3
    command = ('python3 apps/github_release_runner.py run --workflow-run-id '
               '"$GATE_RUN_ID" --output "$RUNNER_TEMP/release-receipt.json"')
    step = (f'##[group]Run {command}\n\x1b[36;1m{command}\x1b[0m\n'
            'shell: /usr/bin/bash -e {0}\nenv:\n  GITHUB_TOKEN: ***\n'
            '  GATE_RUN_ID: 77\n##[endgroup]\n')
    tail = failure_log().decode().split('\n', 2)[2]
    variable_log = (step + tail).encode()
    assert recovery._prove_failed_stage(variable_log, 77, "One-shot deployed release")["exit_status"] == 3
    timestamped = ''.join('2026-10-15T02:08:14.5338243Z ' + line + '\n'
                          for line in variable_log.decode().splitlines()).encode()
    assert recovery._prove_failed_stage(timestamped, 77, "One-shot deployed release")["job_log_sha256"] == recovery.digest(timestamped)
    current_log = timestamped.replace(b'apps/github_release_runner.py', b'ci/github_release_runner.py')
    assert recovery._prove_failed_stage(current_log, 77, "One-shot deployed release")["job_log_sha256"] == recovery.digest(current_log)
    expect_reason('failed-stage-not-root-storage-readback-exit3', lambda:
                  recovery._prove_failed_stage(current_log.replace(b'ci/github_release_runner.py', b'other/github_release_runner.py'),
                                               77, "One-shot deployed release"))
    for bad in (
        variable_log.replace(b'  GATE_RUN_ID: 77', b'  GATE_RUN_ID: 78'),
        variable_log.replace(b'  GATE_RUN_ID: 77\n', b''),
        variable_log.replace(b'  GATE_RUN_ID: 77', b'  GATE_RUN_ID: 77\n  GATE_RUN_ID: 77'),
        variable_log.replace(b'  GATE_RUN_ID: 77', b'  GATE_RUN_ID: 077'),
        variable_log.replace(b'  GATE_RUN_ID: 77\n', b'') + b'  GATE_RUN_ID: 77\n',
        step.encode() + variable_log,
        variable_log.replace(b'"$GATE_RUN_ID"', b'"$OTHER_RUN_ID"'),
        variable_log.replace(b'--output "$RUNNER_TEMP/release-receipt.json"', b'--output wrong.json'),
        variable_log.replace(b'env:\n', b'env:\n##[group]nested\n'),
        variable_log.replace(b'##[endgroup]', b''),
    ):
        for variant in (bad, bad.replace(b'apps/github_release_runner.py', b'ci/github_release_runner.py')):
            expect_reason('failed-stage-not-root-storage-readback-exit3',
                          lambda variant=variant: recovery._prove_failed_stage(variant, 77, "One-shot deployed release"))
    for status in (1, 2, 255):
        expect_reason('failed-stage-not-root-storage-readback-exit3', lambda status=status:
                      recovery._prove_failed_stage(current_log.replace(b'exit status 3', f'exit status {status}'.encode()),
                                                   77, "One-shot deployed release"))
    expect_reason('failed-stage-not-definite-single-exit3', lambda:
                  recovery._prove_failed_stage(current_log + b'\nsubprocess.CalledProcessError: Command [] returned non-zero exit status 3.',
                                               77, "One-shot deployed release"))
    expect_reason(
        "failed-stage-not-root-storage-readback-exit3",
        lambda: recovery._prove_failed_stage(failure_log(255), 77, "One-shot deployed release"),
    )

    bad_receipt = {
        "schema": recovery.release.RECEIPT_SCHEMA,
        "state": "done",
        "reason": None,
        "release_kind": "live_runtime",
        "deployed_sha": None,
    }
    expect_reason(
        "original-receipt-not-eligible",
        lambda: recovery._validate_original_receipt(bad_receipt),
    )
    expect_reason(
        "failed-stage-not-root-storage-readback-exit3",
        lambda: recovery._prove_failed_stage(
            failure_log(exact_stage=False), 77, "One-shot deployed release"
        ),
    )


class ReleaseEvidenceClient:
    """Serve immutable GitHub evidence; any non-GET action is a test failure."""
    repository = recovery.REPOSITORY

    def __init__(self, event="workflow_dispatch"):
        self.plan = {"schema": "wb-core.check-plan/v1", "pull_request": 7,
            "base_sha": "1" * 40, "head_sha": "2" * 40, "changed_paths": ["apps/runtime.py"],
            "commands": [], "release_kind": "live_runtime"}
        self.seal_plan()
        self.receipt = {"schema": recovery.release.RECEIPT_SCHEMA, "state": "blocked",
            "reason": "CalledProcessError", "release_kind": "live_runtime", "deployed_sha": None,
            "pull_request": 7, "gate_run_id": 77, "base_sha": "1" * 40, "head_sha": "2" * 40,
            "merge_sha": M, "operation_id": recovery.release.operation_id(77, 7, "1" * 40,
                "2" * 40, self.plan["plan_sha256"])}
        self.run = {"id": 9, "name": recovery.RELEASE_WORKFLOW, "path": recovery.RELEASE_WORKFLOW_PATH,
            "event": event, "run_attempt": 1, "status": "completed", "conclusion": "failure",
            "head_branch": "main", "head_sha": "1" * 40,
            "repository": {"full_name": self.repository}, "head_repository": {"full_name": self.repository}}
        self.gate = {"name": recovery.release.WORKFLOW_NAME, "path": recovery.release.WORKFLOW_PATH,
            "event": "pull_request", "run_attempt": 1, "status": "completed", "conclusion": "success",
            "head_sha": "2" * 40}
        self.pr = {"state": "closed", "merged": True, "base": {"ref": "main", "repo": {"full_name": self.repository}},
            "head": {"sha": "2" * 40, "repo": {"full_name": self.repository}}, "merge_commit_sha": M}
        self.parents = [{"sha": "1" * 40}]
        self.artifacts = [{"id": 91, "name": "release-receipt-77", "expired": False}]
        self.jobs = [{"id": 93, "name": "Route successful exact PR Gate plan", "status": "completed", "conclusion": "success"},
            {"id": 94, "name": "One-shot deployed release", "status": "completed", "conclusion": "failure",
             "steps": [{"name": "Admit once, merge expected head once, deploy exact merge once, emit one receipt", "conclusion": "failure"}]}]
        self.gate_jobs = [{"name": n, "status": "completed", "conclusion": "success"}
            for n in ("Core", "Plan", "Checks", "pr-gate")]
        self.comment = None
        self.log = failure_log()
        self.calls = []

    def seal_plan(self):
        self.plan.pop("plan_sha256", None)
        self.plan["plan_sha256"] = recovery.digest(recovery.canonical_bytes(self.plan))

    def get(self, path):
        return self.request("GET", path)

    def request(self, method, path, *_args, raw=False):
        assert method == "GET", (method, path)
        self.calls.append((method, path))
        if path == "/actions/jobs/94/logs":
            return self.log
        if path in ("/actions/artifacts/91/zip", "/actions/artifacts/92/zip"):
            assert raw
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as archive:
                archive.writestr("release-receipt.json" if path.endswith("91/zip") else "check-plan.json",
                    json.dumps(self.receipt if path.endswith("91/zip") else self.plan))
            return stream.getvalue()
        if path.startswith("/issues/7/comments?"):
            marker = f"<!-- {recovery.release.RECEIPT_MARKER} operation={self.receipt['operation_id']} -->"
            return [{"body": marker + "\n```json\n" + json.dumps(self.comment or self.receipt) + "\n```"}]
        values = {"/actions/runs/9": self.run, "/actions/runs/77": self.gate,
            "/actions/runs/9/artifacts?per_page=100": {"artifacts": self.artifacts},
            "/actions/runs/77/artifacts?per_page=100": {"artifacts": [{"id": 92, "name": "check-plan-77", "expired": False}]},
            "/actions/runs/9/jobs?filter=latest&per_page=100": {"jobs": self.jobs},
            "/actions/runs/77/jobs?filter=latest&per_page=100": {"jobs": self.gate_jobs},
            "/pulls/7": self.pr, f"/git/commits/{M}": {"parents": self.parents}}
        assert path in values, path
        return deepcopy(values[path])


def test_manual_release_full_evidence_chain() -> None:
    for event in ("workflow_dispatch", "workflow_run"):
        client = ReleaseEvidenceClient(event)
        proof = recovery.collect_evidence(client, 9)
        assert proof["original_receipt"] == client.receipt
        assert proof["failure"]["stage"] == "root-storage-status-artifact-readback"
        assert all(method == "GET" for method, _path in client.calls)

    cases = [
        ("release-provenance-invalid", lambda c: c.run.update(event="push")),
        ("release-provenance-invalid", lambda c: c.run.update(event="pull_request_target")),
        ("release-provenance-invalid", lambda c: c.run.update(event="repository_dispatch")),
        ("release-provenance-invalid", lambda c: c.run.update(run_attempt=2)),
        ("release-provenance-invalid", lambda c: c.run.update(run_attempt=True)),
        ("release-provenance-invalid", lambda c: c.run.update(id=10)),
        ("release-provenance-invalid", lambda c: c.run.update(id="9")),
        ("release-provenance-invalid", lambda c: c.run.update(id=True)),
        ("release-provenance-invalid", lambda c: c.run.update(head_branch="feature")),
        ("release-provenance-invalid", lambda c: c.run.update(repository={"full_name": "fork/wb-core"})),
        ("release-provenance-invalid", lambda c: c.run.update(repository=[])),
        ("release-provenance-invalid", lambda c: c.run.update(head_repository=None)),
        ("release-provenance-invalid", lambda c: c.run.update(head_repository={"full_name": "fork/wb-core"})),
        ("release-workflow-mismatch", lambda c: c.run.update(path=".github/workflows/foreign.yml")),
        ("release-not-failed", lambda c: c.run.update(conclusion="success")),
        ("manual-release-route-invalid", lambda c: c.jobs.pop(0)),
        ("manual-release-route-invalid", lambda c: c.jobs.append(deepcopy(c.jobs[0]))),
        ("manual-release-route-invalid", lambda c: c.jobs[0].update(conclusion="failure")),
        ("original-receipt-artifact-count-invalid", lambda c: c.artifacts[0].update(expired=True)),
        ("original-receipt-artifact-binding-invalid", lambda c: c.artifacts[0].update(name="release-receipt-78")),
        ("release-run-trusted-source-mismatch", lambda c: c.run.update(head_sha=C1)),
        ("release-run-trusted-source-mismatch", lambda c: c.receipt.update(base_sha=C1)),
        ("original-receipt-artifact-binding-invalid", lambda c: c.receipt.update(gate_run_id=78)),
        ("original-gate-invalid", lambda c: c.gate.update(event="workflow_dispatch")),
        ("original-gate-invalid", lambda c: c.gate.update(run_attempt=2)),
        ("original-gate-invalid", lambda c: c.gate_jobs[0].update(conclusion="failure")),
        ("original-gate-binding-invalid", lambda c: c.gate.update(head_sha=C1)),
        ("original-gate-binding-invalid", lambda c: c.receipt.update(head_sha=C1)),
        ("original-gate-binding-invalid", lambda c: (c.plan.update(pull_request=8), c.seal_plan())),
        ("original-gate-binding-invalid", lambda c: (c.plan.update(base_sha=C1), c.seal_plan())),
        ("original-gate-binding-invalid", lambda c: (c.plan.update(release_kind="repo_only"), c.seal_plan())),
        ("original-operation-binding-invalid", lambda c: c.receipt.update(operation_id="release-v3-foreign")),
        ("merged-pr-binding-invalid", lambda c: c.pr.update(merged=False)),
        ("merged-pr-binding-invalid", lambda c: c.pr["head"]["repo"].update(full_name="fork/wb-core")),
        ("merged-pr-binding-invalid", lambda c: c.pr.update(merge_commit_sha=C1)),
        ("merge-parent-binding-invalid", lambda c: c.parents.append({"sha": C1})),
        ("original-blocked-receipt-comment-invalid", lambda c: setattr(c, "comment", {**c.receipt, "merge_sha": C1})),
        ("failed-stage-not-root-storage-readback-exit3", lambda c: setattr(c, "log", failure_log(255))),
    ]
    for reason, mutate in cases:
        client = ReleaseEvidenceClient()
        mutate(client)
        expect_reason(reason, lambda: recovery.collect_evidence(client, 9))
    print(f"manual_release_full_evidence_chain: 2 positive, {len(cases)} negative cases; GET only")


def _completed(args: list[str], *, stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")


def test_every_intervening_commit_is_repo_only() -> None:
    original_git = recovery._git
    original_plan = recovery.build_plan_from_paths

    def fake_git(args: list[str], *, check: bool = True):
        if args == ["rev-parse", "HEAD"]:
            return _completed(args, stdout=C2 + "\n")
        if args[:2] == ["merge-base", "--is-ancestor"]:
            return _completed(args)
        if args[:3] == ["rev-list", "--reverse", "--ancestry-path"]:
            return _completed(args, stdout=C1 + "\n" + C2 + "\n")
        if args[:3] == ["show", "-s", "--format=%P"]:
            return _completed(args, stdout=(M if args[3] == C1 else C1) + "\n")
        if args[:2] == ["diff", "--name-only"] and "--" in args:
            return _completed(args, stdout="")
        if args[:2] == ["diff", "--name-only"]:
            span = args[2]
            if span == f"{M}..{C1}":
                return _completed(args, stdout="apps/runtime.py\n")
            if span == f"{C1}..{C2}":
                return _completed(args, stdout="apps/runtime.py\n")
            return _completed(args, stdout="ci/recovery.py\n")
        raise AssertionError(args)

    def fake_plan(**kwargs):
        paths = kwargs["paths"]
        return {
            "release_kind": "repo_only" if all(p.startswith("ci/") for p in paths) else "live_runtime",
            "plan_sha256": "e" * 64,
        }

    recovery._git = fake_git
    recovery.build_plan_from_paths = fake_plan
    try:
        expect_reason(
            "intervening-commit-not-repo-only",
            lambda: recovery.prove_repo_only_descendant(
                CommentsClient(), {"merge_sha": M, "pull_request": 7}
            ),
        )
    finally:
        recovery._git = original_git
        recovery.build_plan_from_paths = original_plan



def test_empty_intervening_commit_is_rejected() -> None:
    original_git = recovery._git
    original_plan = recovery.build_plan_from_paths

    class DescendantClient:
        repository = recovery.REPOSITORY

        def get(self, path: str):
            assert path == "/git/ref/heads/main"
            return {"object": {"sha": C1}}

    def fake_git(args: list[str], *, check: bool = True):
        if args == ["rev-parse", "HEAD"]:
            return _completed(args, stdout=C1 + "\n")
        if args[:2] == ["merge-base", "--is-ancestor"]:
            return _completed(args)
        if args[:3] == ["rev-list", "--reverse", "--ancestry-path"]:
            return _completed(args, stdout=C1 + "\n")
        if args[:3] == ["show", "-s", "--format=%P"]:
            return _completed(args, stdout=M + "\n")
        if args[:2] == ["diff", "--name-only"]:
            return _completed(args, stdout="")
        raise AssertionError(args)

    recovery._git = fake_git
    recovery.build_plan_from_paths = lambda **_kwargs: {"release_kind": "repo_only", "plan_sha256": "e" * 64}
    try:
        expect_reason(
            "intervening-commit-not-repo-only",
            lambda: recovery.prove_repo_only_descendant(
                DescendantClient(), {"merge_sha": M, "pull_request": 7}
            ),
        )
    finally:
        recovery._git = original_git
        recovery.build_plan_from_paths = original_plan


def test_exact_target_requires_no_intervening_diff() -> None:
    original_git = recovery._git
    original_plan = recovery.build_plan_from_paths

    class ExactClient:
        repository = recovery.REPOSITORY

        def get(self, path: str):
            assert path == "/git/ref/heads/main"
            return {"object": {"sha": M}}

    def fake_git(args: list[str], *, check: bool = True):
        if args == ["rev-parse", "HEAD"]:
            return _completed(args, stdout=M + "\n")
        if args[:2] == ["merge-base", "--is-ancestor"]:
            return _completed(args)
        raise AssertionError(args)

    recovery._git = fake_git
    recovery.build_plan_from_paths = lambda **_kwargs: (_ for _ in ()).throw(
        AssertionError("exact target must not manufacture an intervening plan")
    )
    try:
        proof = recovery.prove_repo_only_descendant(
            ExactClient(), {"merge_sha": M, "pull_request": 7}
        )
    finally:
        recovery._git = original_git
        recovery.build_plan_from_paths = original_plan
    assert proof == {
        "trusted_main_sha": M,
        "target_merge_sha": M,
        "intervening_proof": "exact-target-no-intervening-commit",
        "intervening_paths": [],
        "intervening_plan_sha256": None,
        "intervening_release_kind": "exact_target",
        "intervening_commits": [],
    }

def preview() -> dict:
    value = {
        "schema": recovery.RECOVERY_SCHEMA,
        "mode": "preview",
        "state": "reviewable",
        "release_run_id": 9,
        "operation_id": "release-recovery-v1-" + "1" * 32,
        "source": {
            "pull_request": 7,
            "gate_run_id": 8,
            "base_sha": "1" * 40,
            "head_sha": "2" * 40,
            "merge_sha": M,
            "original_operation_id": "release-v3-old",
            "original_receipt_sha256": "3" * 64,
            "gate_plan_sha256": "4" * 64,
        },
        "runner": {"trusted_main_sha": C2},
        "target": {"target_id": "target", "ssh_destination": "host", "target_dir": "/runtime"},
        "failure": {"stage": "root-storage-status-artifact-readback", "exit_status": 3},
        "prestate": {
            "runtime_sha": M,
            "metadata": {"commit": M, "deployment_complete": False, "deployed_at": "old"},
            "metadata_sha256": "5" * 64,
            "main_pid": 42,
            "services": ["main.service"],
            "health": {"https://example/login": 200},
            "finance_pilot": {
                "flags": {},
                "write_mode": "write_enabled",
                "readonly_guard": None,
                "unit_active": True,
                "environment_bound": True,
                "store_present": True,
                "routes_bound": True,
                "loopback_listener": True,
                "legacy_unisolated_absent": True,
            },
        },
        "stages": [
            "root-storage-status-artifact-readback",
            "managed-service-status",
            "auth-preflight",
            "change-registry-activation-exact-target",
            "deployment-metadata-cas-complete",
            "final-runtime-services-health-finance-pilot-readback",
        ],
        "forbidden_stages": ["merge", "rsync", "dependencies", "systemd-install", "restart", "nginx"],
        "finance_acceptance": "write_enabled",
    }
    value["preview_fingerprint"] = FINGERPRINT
    return value


def commands() -> dict:
    return {
        "root_storage_readback": ["root-readback"],
        "status": ["status"],
        "auth": ["auth"],
        "activation": ["activation"],
        "activation_readback": ["activation-readback"],
        "cleaner_precomplete_probe": ["cleaner-probe"],
        "completion": ["completion"],
        "completion_input": "cas",
    }


def patch_apply(
    *,
    activation_status: int = 0,
    activation_readback_status: int = 0,
    cleaner_status: int = 0,
    drift_after_claim: bool = False,
    value: dict | None = None,
):
    originals = (
        recovery.build_stage_commands,
        recovery._run_stage,
        recovery.collect_prestate,
        recovery.prove_repo_only_descendant,
    )
    calls: list[str] = []
    selected = value or preview()
    incomplete = selected["prestate"]
    complete = {
        **incomplete,
        "metadata": {**incomplete["metadata"], "deployment_complete": True},
        "metadata_sha256": "6" * 64,
    }
    first = {**incomplete, "main_pid": 43} if drift_after_claim else incomplete
    states = [first, incomplete, complete]

    def run(command: list[str], *, input_text: str | None = None, timeout: int = 90):
        name = command[0]
        calls.append(name)
        status = activation_status if name == "activation" else activation_readback_status if name == "activation-readback" else cleaner_status if name == "cleaner-probe" else 0
        return subprocess.CompletedProcess(command, status, stdout=name, stderr="")

    def state(_target, _merge, *, require_incomplete: bool, **_kwargs):
        value = states.pop(0)
        assert value["metadata"]["deployment_complete"] is (not require_incomplete)
        return value

    recovery.build_stage_commands = lambda *_args, **_kwargs: commands()
    recovery._run_stage = run
    recovery.collect_prestate = state
    recovery.prove_repo_only_descendant = lambda *_args, **_kwargs: selected["runner"]
    return calls, originals


def restore_apply(originals) -> None:
    (
        recovery.build_stage_commands,
        recovery._run_stage,
        recovery.collect_prestate,
        recovery.prove_repo_only_descendant,
    ) = originals


def test_exact_tail_and_completion() -> None:
    client = CommentsClient(ambiguous_post=True)
    calls, originals = patch_apply()
    try:
        result = recovery.apply_recovery(client, preview(), FINGERPRINT, object())
    finally:
        restore_apply(originals)
    assert result["state"] == "complete"
    assert calls == ["root-readback", "status", "auth", "activation", "completion"]
    assert not set(calls) & {"merge", "rsync", "dependencies", "restart", "nginx"}
    assert sum(recovery.CLAIM_MARKER in body for body in client.values) == 1
    assert sum(recovery.RECEIPT_MARKER in body for body in client.values) == 1


def test_activation_failure_never_completes() -> None:
    client = CommentsClient()
    calls, originals = patch_apply(activation_status=255, activation_readback_status=1)
    try:
        result = recovery.apply_recovery(client, preview(), FINGERPRINT, object())
    finally:
        restore_apply(originals)
    assert result["state"] == "ambiguous"
    assert calls == ["root-readback", "status", "auth", "activation", "activation-readback"]
    assert "completion" not in calls
    assert sum(recovery.CLAIM_MARKER in body for body in client.values) == 1
    assert not any(recovery.RECEIPT_MARKER in body for body in client.values)


def test_target_drift_halts_before_mutation() -> None:
    client = CommentsClient()
    calls, originals = patch_apply(drift_after_claim=True)
    try:
        result = recovery.apply_recovery(client, preview(), FINGERPRINT, object())
    finally:
        restore_apply(originals)
    assert result["state"] == "ambiguous"
    assert result["reason"] == "target-prestate-drift-after-claim"
    assert calls == ["root-readback", "status", "auth"]
    assert "activation" not in calls and "completion" not in calls


def test_existing_claim_is_readback_only() -> None:
    value = preview()
    original_receipt = {
        **value["source"],
        "operation_id": value["source"]["original_operation_id"],
    }
    value["operation_id"] = recovery.recovery_operation_id(9, original_receipt)
    claim = {
        "schema": recovery.RECOVERY_SCHEMA,
        "state": "claimed",
        "operation_id": value["operation_id"],
        "source": value["source"],
        "preview_fingerprint": FINGERPRINT,
        "target": value["target"],
    }
    marker = recovery._claim_marker(value["operation_id"])
    body = marker + "\n```json\n" + recovery.json.dumps(claim, sort_keys=True) + "\n```"
    client = CommentsClient([body])
    original_collect = recovery.collect_evidence
    original_prove = recovery.prove_repo_only_descendant
    original_state = recovery.collect_prestate
    recovery.collect_evidence = lambda *_args: {
        "original_receipt": original_receipt,
        "recovery_case": recovery.RecoveryCase.STORAGE_TAIL.value,
    }
    recovery.prove_repo_only_descendant = lambda *_args: value["runner"]
    recovery.collect_prestate = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        recovery.RecoveryError("target-marker-not-complete")
    )
    try:
        result = recovery.existing_recovery_readback(client, 9, FINGERPRINT, object())
    finally:
        recovery.collect_evidence = original_collect
        recovery.prove_repo_only_descendant = original_prove
        recovery.collect_prestate = original_state
    assert result["state"] == "ambiguous"
    assert len(client.values) == 1


def test_registry_precheck_existing_claim_and_receipt_are_readback_only() -> None:
    value = preview()
    original_receipt = {
        **value["source"],
        "operation_id": value["source"]["original_operation_id"],
    }
    value["operation_id"] = recovery.recovery_operation_id(9, original_receipt)
    claim = {
        "schema": recovery.RECOVERY_SCHEMA,
        "state": "claimed",
        "operation_id": value["operation_id"],
        "source": value["source"],
        "preview_fingerprint": FINGERPRINT,
        "target": value["target"],
    }
    def body(marker: str, payload: dict) -> str:
        return marker + "\n```json\n" + recovery.json.dumps(payload, sort_keys=True) + "\n```"
    evidence = {
        "original_receipt": original_receipt,
        "recovery_case": recovery.RecoveryCase.REGISTRY_PRECHECK_ACTIVATION.value,
    }
    original_collect = recovery.collect_evidence
    original_prove = recovery.prove_repo_only_descendant
    original_state = recovery.collect_prestate
    recovery.collect_evidence = lambda *_args: evidence
    recovery.prove_repo_only_descendant = lambda *_args: value["runner"]
    calls = []
    try:
        incomplete = CommentsClient([body(recovery._claim_marker(value["operation_id"]), claim)])
        recovery.collect_prestate = lambda *_args, **kwargs: (
            calls.append(kwargs) or (_ for _ in ()).throw(recovery.RecoveryError("target-marker-not-complete"))
        )
        blocked = recovery.existing_recovery_readback(incomplete, 9, FINGERPRINT, object())
        assert blocked["state"] == "blocked"
        assert blocked["reason"] == "normal-claim-incomplete-readback-only"
        assert calls == [{"require_incomplete": False, "case": recovery.RecoveryCase.REGISTRY_PRECHECK_ACTIVATION}]
        assert len(incomplete.values) == 1

        receipt = {
            "schema": recovery.RECOVERY_SCHEMA,
            "state": "complete",
            "operation_id": value["operation_id"],
            "source": value["source"],
            "preview_fingerprint": FINGERPRINT,
        }
        complete = CommentsClient([
            body(recovery._claim_marker(value["operation_id"]), claim),
            body(recovery._receipt_marker(value["operation_id"]), receipt),
        ])
        calls.clear()
        recovery.collect_prestate = lambda *_args, **kwargs: (
            calls.append(kwargs) or {"metadata": {"deployment_complete": True}}
        )
        result = recovery.existing_recovery_readback(complete, 9, FINGERPRINT, object())
        assert result["state"] == "complete"
        assert calls == [{"require_incomplete": False, "case": recovery.RecoveryCase.REGISTRY_PRECHECK_ACTIVATION}]
        assert len(complete.values) == 2
    finally:
        recovery.collect_evidence = original_collect
        recovery.prove_repo_only_descendant = original_prove
        recovery.collect_prestate = original_state


def test_finance_pilot_prestate_contract() -> None:
    target = SimpleNamespace(
        managed_systemd_units=(
            SimpleNamespace(name="main.service", enable=True),
            SimpleNamespace(name="wb-core-finance-liquidity-pilot.service", enable=True),
        ),
        target_dir="/runtime",
        service_name="main.service",
        environment_file="/env",
        loopback_base_url="http://127.0.0.1:1",
        login_health_loopback_base_url="http://127.0.0.1:2",
        public_base_url="https://example.invalid",
    )
    script = recovery._prestate_script(target, M)
    compile(script, "prestate-fixture", "exec")
    assert "http://127.0.0.1:2/login" in script
    assert "owned_loopback_listener(int(pid), main_port)" in script
    assert "'main_loopback': 'http://127.0.0.1:1'" in script
    for required in (
        "wb-core-finance-liquidity-pilot.service",
        "finance-liquidity-pilot.sqlite3",
        "finance-liquidity-pilot.env",
        "wb-core-finance-liquidity.service",
        "/v1/finance/",
        "FINANCE_LIQUIDITY_WRITE_ENABLED",
        "FINANCE_LIQUIDITY_ORIGIN",
        "finance-liquidity-pilot-access.json",
        "8767",
        "EnvironmentFile=",
        "metadata_sha256",
        "MainPID",
    ):
        assert required in script
    assert "finance_pilot" in script
    assert "pilot_source != e['pilot_env_values']" in script
    assert "pilot_proc_env = finance_process_env(pilot_pid)" in script
    assert "unit_environment_files(unit).count(e['pilot_env']) != 1" in script
    assert "require_finance_off" not in script
    ast.parse(script)
    namespace: dict = {}
    validator_source = recovery._finance_pilot_validator_source()
    exec(validator_source, namespace)
    validate = namespace["require_finance_pilot"]
    bind_process = namespace["require_readonly_process_binding"]
    expected_cmdline = [
        "/usr/bin/python3", "/runtime/apps/finance_liquidity_http.py", "--db",
        "/opt/wb-core-runtime/state/finance-liquidity-pilot/finance-liquidity-pilot.sqlite3",
        "--host", "127.0.0.1", "--port", "8767", "--runtime-dir", "/opt/wb-core-runtime/state",
    ]
    expected_env = {
        "FINANCE_LIQUIDITY_ORIGIN": "https://api.selleros.pro",
        "FINANCE_LIQUIDITY_ACCESS_CONFIG": "/runtime/artifacts/finance_liquidity_cash/pilot/finance-liquidity-pilot-access.json",
    }
    bind_process(expected_cmdline, expected_cmdline, "/runtime", "/runtime", expected_env, expected_env)
    for bad_cmdline, bad_cwd, bad_env in (
        (expected_cmdline[:3] + ["/tmp/other.sqlite3"] + expected_cmdline[4:], "/runtime", expected_env),
        (expected_cmdline[:-1] + ["/tmp/other-runtime"], "/runtime", expected_env),
        (expected_cmdline, "/tmp/other-app", expected_env),
        (expected_cmdline, "/runtime", {**expected_env, "FINANCE_LIQUIDITY_ACCESS_CONFIG": "/tmp/other-access.json"}),
        (expected_cmdline, "/runtime", {**expected_env, "FINANCE_LIQUIDITY_ORIGIN": "https://other.invalid"}),
    ):
        try:
            bind_process(bad_cmdline, expected_cmdline, bad_cwd, "/runtime", bad_env, expected_env)
        except SystemExit as exc:
            assert exc.code == 32
        else:
            raise AssertionError("Alternate TEST process binding accepted")
    pilot_active = "LoadState=loaded\nUnitFileState=enabled\nActiveState=active\nSubState=running\n"
    legacy_absent = "LoadState=not-found\nActiveState=inactive\nSubState=dead\n"
    exact_flags = {
        name: {"main_process": "1", "pilot_process": "1", "pilot_source": "1"}
        for name in recovery.FINANCE_FLAGS
    }
    assert validate(exact_flags, 0, pilot_active, 0, legacy_absent) == "write_enabled"
    readonly_flags = {name: dict(values) for name, values in exact_flags.items()}
    readonly_flags["FINANCE_LIQUIDITY_WRITE_ENABLED"]["pilot_process"] = "0"
    guard = {"verified": True, "env_sha256": recovery.FINANCE_READONLY_ENV_SHA256,
             "dropin_sha256": recovery.FINANCE_READONLY_DROPIN_SHA256,
             "schema_version": 3, "store_mode": "isolated_test"}
    assert validate(readonly_flags, 0, pilot_active, 0, legacy_absent, guard) == "readonly_intermediate"
    for bad_flags, bad_guard in (
        (readonly_flags, None),
        (readonly_flags, {**guard, "verified": False}),
        (exact_flags, guard),
        ({**readonly_flags, "FINANCE_LIQUIDITY_READ_ENABLED": {"main_process": "1", "pilot_process": "0", "pilot_source": "1"}}, guard),
        ({**readonly_flags, "FINANCE_LIQUIDITY_WRITE_ENABLED": {"main_process": "0", "pilot_process": "0", "pilot_source": "1"}}, guard),
    ):
        try:
            validate(bad_flags, 0, pilot_active, 0, legacy_absent, bad_guard)
        except SystemExit as exc:
            assert exc.code == 23
        else:
            raise AssertionError("Unproven Finance readonly state accepted")
    for bad_flags in (
        {name: {"main_process": "0", "pilot_process": "1", "pilot_source": "1"} for name in recovery.FINANCE_FLAGS},
        {name: {"main_process": "1", "pilot_process": "0", "pilot_source": "1"} for name in recovery.FINANCE_FLAGS},
        {name: {"main_process": "1", "pilot_process": "1", "pilot_source": None} for name in recovery.FINANCE_FLAGS},
    ):
        try:
            validate(bad_flags, 0, pilot_active, 0, legacy_absent)
        except SystemExit as exc:
            assert exc.code == 23
        else:
            raise AssertionError("Finance pilot flag mismatch accepted")
    for pilot_returncode, pilot_properties in (
        (1, pilot_active),
        (0, "LoadState=loaded\nUnitFileState=enabled\nActiveState=inactive\nSubState=dead\n"),
        (0, "LoadState=loaded\nUnitFileState=disabled\nActiveState=active\nSubState=running\n"),
    ):
        try:
            validate(exact_flags, pilot_returncode, pilot_properties, 0, legacy_absent)
        except SystemExit as exc:
            assert exc.code == 24
        else:
            raise AssertionError("Finance pilot unit mismatch accepted")
    try:
        validate(
            exact_flags,
            0,
            pilot_active,
            0,
            "LoadState=loaded\nActiveState=inactive\nSubState=dead\n",
        )
    except SystemExit as exc:
        assert exc.code == 30
    else:
        raise AssertionError("Legacy Finance unit accepted")
    assert validator_source.strip() in script
    for guard_contract in (
        recovery.FINANCE_READONLY_ENV, recovery.FINANCE_READONLY_DROPIN,
        recovery.FINANCE_READONLY_ENV_SHA256, recovery.FINANCE_READONLY_DROPIN_SHA256,
        "DropInPaths", "EnvironmentFiles", "sqlite3.connect", "mode=ro",
        "PRAGMA query_only=ON", "isolated_test", "readonly_intermediate",
    ):
        assert guard_contract in script
    finance_unit_line = next(
        line
        for line in script.splitlines()
        if "--property=LoadState" in line and "e['pilot_unit']" in line
    )
    assert "--property=LoadState" in finance_unit_line
    assert "--property=UnitFileState" in finance_unit_line
    assert "--property=ActiveState" in finance_unit_line
    assert "--property=SubState" in finance_unit_line
    assert "--value" not in finance_unit_line
    byte_literals = [
        node.value
        for node in ast.walk(ast.parse(script))
        if isinstance(node, ast.Constant) and isinstance(node.value, bytes)
    ]
    assert b"\x00" in byte_literals
    sample_environ = b"FIRST=value\x00FINANCE_LIQUIDITY_ENABLED=1\x00LAST=value\x00"
    entries = sample_environ.split(next(value for value in byte_literals if value == b"\x00"))
    parsed = dict(entry.split(b"=", 1) for entry in entries if b"=" in entry)
    assert parsed[b"FINANCE_LIQUIDITY_ENABLED"] == b"1"
    original_remote = recovery._run_remote_json
    recovery._run_remote_json = lambda *_args: {
        "metadata": {"commit": M, "deployment_complete": True}
    }
    try:
        expect_reason(
            "target-marker-not-incomplete",
            lambda: recovery.collect_prestate(target, M, require_incomplete=True),
        )
    finally:
        recovery._run_remote_json = original_remote

def test_safe_remote_failure_diagnostics() -> None:
    secret = "SECRET-token-path-command-output-stderr"

    def target(directory: str) -> SimpleNamespace:
        return SimpleNamespace(
            managed_systemd_units=(SimpleNamespace(name="main.service", enable=True),),
            target_dir=directory,
            service_name="main.service",
            environment_file="/env",
            loopback_base_url="http://127.0.0.1:1",
            public_base_url="https://example.invalid",
        )

    def execute(script: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-"],
            input=script,
            text=True,
            capture_output=True,
            check=False,
        )

    missing = execute(recovery._prestate_script(target(f"/missing-{secret}"), M))
    assert missing.returncode == 1
    assert missing.stdout == ""
    assert secret not in missing.stdout + missing.stderr
    missing_diagnostic = json.loads(missing.stderr)
    assert missing_diagnostic == {
        "errno": 2,
        "exception_category": "file-not-found",
        "schema": recovery.REMOTE_DIAGNOSTIC_SCHEMA,
        "stage": "metadata",
    }
    assert recovery._remote_failure_reason(1, missing.stderr) == (
        "remote-readback-failed-1-stage-metadata-file-not-found-errno-2"
    )

    base = recovery._prestate_script(target("/unused"), M)
    injection_point = "    root = Path(e['target_dir'])"
    injected_exceptions = (
        (
            "subprocess",
            "subprocess_returncode",
            9,
            "    raise subprocess.CalledProcessError(9, ['cmd', %r], output=%r, stderr=%r)"
            % (secret, secret, secret),
        ),
        ("timeout", "errno", 110, "    raise TimeoutError(110, %r)" % secret),
        ("generic", None, None, "    raise RuntimeError(%r)" % secret),
    )
    for category, numeric_name, numeric_value, replacement in injected_exceptions:
        script = base.replace(injection_point, replacement, 1)
        assert script != base
        failed = execute(script)
        assert failed.returncode == 1
        assert failed.stdout == ""
        assert secret not in failed.stdout + failed.stderr
        diagnostic = json.loads(failed.stderr)
        assert diagnostic["stage"] == "metadata"
        assert diagnostic["exception_category"] == category
        if numeric_name is not None:
            assert diagnostic[numeric_name] == numeric_value
        assert secret not in recovery._remote_failure_reason(1, failed.stderr)

    with tempfile.TemporaryDirectory(prefix="recovery-diagnostic-") as directory:
        root = Path(directory)
        (root / ".wb-core-runtime-sha").write_text("wrong\n", encoding="utf-8")
        (root / ".wb-core-deploy.json").write_text(
            json.dumps({"commit": M, "deployment_complete": False}), encoding="utf-8"
        )
        guard = execute(recovery._prestate_script(target(directory), M))
    assert guard.returncode == 20
    assert json.loads(guard.stderr) == {
        "exception_category": "system-exit",
        "guard_status": 20,
        "schema": recovery.REMOTE_DIAGNOSTIC_SCHEMA,
        "stage": "metadata",
    }

    generic = "remote-readback-failed-1"
    malformed = (
        "",
        secret,
        "{bad-json",
        json.dumps(
            {
                "schema": recovery.REMOTE_DIAGNOSTIC_SCHEMA,
                "stage": [],
                "exception_category": "generic",
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        json.dumps(
            {
                "schema": recovery.REMOTE_DIAGNOSTIC_SCHEMA,
                "stage": "metadata",
                "exception_category": [],
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        json.dumps(
            {
                "schema": recovery.REMOTE_DIAGNOSTIC_SCHEMA,
                "stage": "unknown-stage",
                "exception_category": "generic",
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        json.dumps(
            {
                "schema": recovery.REMOTE_DIAGNOSTIC_SCHEMA,
                "stage": "metadata",
                "exception_category": "SecretCustomError",
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        json.dumps(
            {
                "schema": recovery.REMOTE_DIAGNOSTIC_SCHEMA,
                "stage": "metadata",
                "exception_category": "file-not-found",
                "errno": "2",
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        json.dumps(
            {
                "schema": recovery.REMOTE_DIAGNOSTIC_SCHEMA,
                "stage": "metadata",
                "exception_category": "generic",
                "extra": secret,
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        missing.stderr + "untrusted trailing output",
    )
    for stderr in malformed:
        reason = recovery._remote_failure_reason(1, stderr)
        assert reason == generic
        assert secret not in reason
    pilot_environment_failure = json.dumps(
        {
            "schema": recovery.REMOTE_DIAGNOSTIC_SCHEMA,
            "stage": "pilot-env",
            "exception_category": "system-exit",
            "guard_status": 29,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    assert recovery._remote_failure_reason(1, pilot_environment_failure) == (
        "remote-readback-failed-1-stage-pilot-env-system-exit-guard_status-29"
    )
    assert recovery._remote_failure_reason(255, "") == "remote-readback-failed-255"

    original_command = recovery._remote_python_command
    original_run = recovery.subprocess.run
    recovery._remote_python_command = lambda _target: ["remote"]
    try:
        recovery.subprocess.run = lambda *_args, **_kwargs: SimpleNamespace(
            returncode=1, stdout="", stderr=secret
        )
        expect_reason(generic, lambda: recovery._run_remote_json(None, "unused"))
        recovery.subprocess.run = lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout='{"ok":true}', stderr=secret
        )
        assert recovery._run_remote_json(None, "unused") == {"ok": True}
    finally:
        recovery.subprocess.run = original_run
        recovery._remote_python_command = original_command




def test_selective_b9_contract() -> None:
    assert recovery.recovery_case(recovery.EXPECTED_SELECTIVE_RUN_ID) is recovery.RecoveryCase.SELECTIVE_B9_ACTIVATION
    assert recovery.recovery_case(77) is recovery.RecoveryCase.STORAGE_TAIL
    log = b'''deploy_current_checkout
wb_autoanswers_activation.py prepare-deploy
systemd quiesce unit unhealthy wb-core-autoanswers-worker.service
--workflow-run-id "77"
subprocess.CalledProcessError: Command ["ssh"] returned non-zero exit status 1.
'''
    proof = recovery._prove_failed_stage(log, 77, "One-shot deployed release", case=recovery.RecoveryCase.SELECTIVE_B9_ACTIVATION)
    assert proof["stage"] == "autoanswers-prepare-deploy-drain"
    assert proof["unit"] == "wb-core-autoanswers-worker.service"
    original_git = recovery._git
    allowed_paths = [
        "apps/sheet_vitrina_v1_buyout_confirmation_recovery.py", "apps/sheet_vitrina_v1_buyout_confirmation_recovery_smoke.py",
        "apps/sheet_vitrina_v1_buyout_percent_smoke.py", "ci/checks.json", "ci/post_merge_release_recovery.py",
        "ci/post_merge_release_recovery_smoke.py", "docs/modules/08_MODULE__SALES_FUNNEL_HISTORY_BLOCK.md",
        "packages/application/calculation_parameters_v4.py", "packages/application/sheet_vitrina_v1_buyout_percent.py",
    ]
    def fixture_git(paths):
        def run(args, *, check=True):
            assert args == ["diff", "--name-only", f"{recovery.EXPECTED_SELECTIVE_PREVIOUS_DEPLOYED_SHA}..{recovery.EXPECTED_SELECTIVE_MERGE_SHA}"]
            return _completed(args, stdout="\n".join(paths) + "\n")
        return run
    try:
        recovery._git = fixture_git(allowed_paths)
        assert recovery._selective_b9_diff_proof()["immutable_paths_changed"] == []
        recovery._git = fixture_git([*allowed_paths, "apps/wb_autoanswers_worker.py"])
        expect_reason("selective-b9-diff-not-exact", recovery._selective_b9_diff_proof)
    finally:
        recovery._git = original_git
    source = Path(recovery.__file__).read_text(encoding="utf-8")
    route = source[source.index("def build_stage_commands"):source.index("def _run_stage")]
    for required in ("_build_autoanswers_prepare_deploy_command", "_build_managed_systemd_commands", "_build_nginx_public_routes_command", "normal_activation_tail"):
        assert required in route
    tail = source[source.index("if normal_activation_tail_case(case):", source.index("def apply_recovery")):source.index("activation = _run_stage", source.index("def apply_recovery"))]
    for phase in ("autoanswers-prepare-deploy", "systemd-install", "daemon-reload", "nginx", "registry-http-restart", "systemd-reconcile", "root-storage-readback"):
        assert phase in tail
    assert "normal-tail-phase-already-recorded" in tail


def test_registry_precheck_contract_is_log_bound() -> None:
    assert recovery.recovery_case(35841112474) is recovery.RecoveryCase.STORAGE_TAIL
    proof = recovery._prove_failed_stage(
        registry_precheck_log(),
        35840710978,
        "One-shot deployed release",
        case=recovery.RecoveryCase.REGISTRY_PRECHECK_ACTIVATION,
    )
    assert proof["stage"] == "autoanswers-prepare-deploy-registry-precheck"
    assert proof["unit"] == "wb-core-registry-http.service"
    for bad_log, reason in (
        (registry_precheck_log(exact_stage=False), "failed-stage-not-registry-precheck-exit1"),
        (registry_precheck_log(exit_status=2), "failed-stage-not-registry-precheck-exit1"),
        (registry_precheck_log(gate_run_id=1), "failed-stage-not-registry-precheck-exit1"),
        (registry_precheck_log() + b"subprocess.CalledProcessError: Command ['ssh'] returned non-zero exit status 255.", "failed-stage-not-definite-single-exit1"),
    ):
        expect_reason(
            reason,
            lambda bad_log=bad_log: recovery._prove_failed_stage(
                bad_log,
                35840710978,
                "One-shot deployed release",
                case=recovery.RecoveryCase.REGISTRY_PRECHECK_ACTIVATION,
            ),
        )
    receipt = {
        "schema": recovery.release.RECEIPT_SCHEMA,
        "state": "blocked",
        "reason": "CalledProcessError",
        "release_kind": "live_runtime",
        "deployed_sha": None,
    }
    expect_reason(
        "original-receipt-identity-invalid",
        lambda: recovery._validate_original_receipt(
            receipt, case=recovery.RecoveryCase.REGISTRY_PRECHECK_ACTIVATION
        ),
    )
    source = Path(recovery.__file__).read_text(encoding="utf-8")
    assert "EXPECTED_REGISTRY_PRECHECK_RUN_ID" not in source


def test_worker_health_precheck_is_log_bound_and_normal_tail() -> None:
    log = worker_health_precheck_log()
    assert recovery.recovery_case(36274218397) is recovery.RecoveryCase.STORAGE_TAIL
    case = recovery._activation_case_from_log(log, 36274008618)
    assert case is recovery.RecoveryCase.WORKER_HEALTH_PRECHECK_ACTIVATION
    assert recovery.normal_activation_tail_case(case)
    proof = recovery._prove_failed_stage(log, 36274008618, "One-shot deployed release", case=case)
    assert proof["stage"] == "autoanswers-prepare-deploy-worker-health-precheck"
    assert proof["unit"] == "wb-core-autoanswers-worker.service"
    assert proof["exit_status"] == 1 and proof["job_log_sha256"] == recovery.digest(log)
    command = ('python3 apps/github_release_runner.py run --workflow-run-id '
               '"$GATE_RUN_ID" --output "$RUNNER_TEMP/release-receipt.json"')
    step = (f'##[group]Run {command}\n{command}\nshell: /usr/bin/bash -e {{0}}\nenv:\n'
            '  GATE_RUN_ID: 36274008618\n##[endgroup]\n').encode()
    variable_log = step + log.split(b'\n', 1)[1]
    assert recovery._activation_case_from_log(variable_log, 36274008618) is case
    assert recovery._prove_failed_stage(variable_log, 36274008618,
        "One-shot deployed release", case=case)["stage"] == proof["stage"]
    timestamped = b'\n'.join(b'2026-10-21T07:47:58.1234567Z ' + line
        for line in variable_log.splitlines())
    assert recovery._activation_case_from_log(timestamped, 36274008618) is case
    for bad_binding in (
        variable_log.replace(b'GATE_RUN_ID: 36274008618', b'GATE_RUN_ID: 1'),
        variable_log.replace(b'  GATE_RUN_ID: 36274008618\n', b''),
        variable_log + b'  GATE_RUN_ID: 36274008618\n',
        variable_log.replace(b'  GATE_RUN_ID: 36274008618\n', b'') + b'  GATE_RUN_ID: 36274008618\n',
        variable_log.replace(b'"$GATE_RUN_ID"', b'"$OTHER_RUN_ID"'),
    ):
        assert recovery._activation_case_from_log(bad_binding, 36274008618) is recovery.RecoveryCase.STORAGE_TAIL
        expect_reason("failed-stage-not-worker-health-precheck-exit1", lambda bad_binding=bad_binding:
            recovery._prove_failed_stage(bad_binding, 36274008618, "One-shot deployed release", case=case))
    for bad_log, reason in (
        (worker_health_precheck_log(exact_stage=False), "failed-stage-not-worker-health-precheck-exit1"),
        (worker_health_precheck_log(exit_status=2), "failed-stage-not-worker-health-precheck-exit1"),
        (worker_health_precheck_log(gate_run_id=1), "failed-stage-not-worker-health-precheck-exit1"),
        (log + b"subprocess.CalledProcessError: Command ['ssh'] returned non-zero exit status 255.", "failed-stage-not-definite-single-exit1"),
        (log + b"subprocess.CalledProcessError: Command ['ssh'] returned non-zero exit status 1.", "failed-stage-not-definite-single-exit1"),
    ):
        expect_reason(
            reason,
            lambda bad_log=bad_log: recovery._prove_failed_stage(
                bad_log, 36274008618, "One-shot deployed release",
                case=recovery.RecoveryCase.WORKER_HEALTH_PRECHECK_ACTIVATION,
            ),
        )
    expect_reason(
        "failed-stage-ambiguous-activation-precheck",
        lambda: recovery._activation_case_from_log(log + registry_precheck_log(36274008618), 36274008618),
    )
    expect_reason(
        "failed-stage-ambiguous-activation-precheck",
        lambda: recovery._activation_case_from_log(
            log + b'run_stage("readback", root_storage_commands["status_artifact_readback"])',
            36274008618,
        ),
    )
    assert recovery._activation_case_from_log(worker_health_precheck_log(gate_run_id=1), 36274008618) is recovery.RecoveryCase.STORAGE_TAIL
    source = Path(recovery.__file__).read_text(encoding="utf-8")
    assert "EXPECTED_WORKER_HEALTH_PRECHECK_RUN_ID" not in source


def test_bounded_status_readback_retries_only_read() -> None:
    original = recovery._run_stage
    calls, sleeps = [], []
    results = [subprocess.CompletedProcess(["status"], 1, stdout="", stderr=""), subprocess.CompletedProcess(["status"], 0, stdout="ready", stderr="")]
    recovery._run_stage = lambda command, **_kwargs: (calls.append(command[0]) or results.pop(0))
    try:
        result = recovery._bounded_status_readback(["status"], sleep=lambda seconds: sleeps.append(seconds))
        assert result["attempt"] == 2 and calls == ["status", "status"] and sleeps == [5.0]
    finally:
        recovery._run_stage = original
    calls, sleeps = [], []
    recovery._run_stage = lambda command, **_kwargs: (calls.append(command[0]) or subprocess.CompletedProcess(command, 255, stdout="", stderr=""))
    try:
        expect_reason("managed-service-status-transport-ambiguous", lambda: recovery._bounded_status_readback(["status"], sleep=lambda seconds: sleeps.append(seconds)))
        assert calls == ["status"] and sleeps == []
    finally:
        recovery._run_stage = original


def test_normal_tail_apply_and_claim_replay() -> None:
    value = preview()
    value["recovery_case"] = recovery.RecoveryCase.REGISTRY_PRECHECK_ACTIVATION.value
    commands_value = commands()
    commands_value["normal_activation_tail"] = {name: [name] for name in ("prepare", "install", "daemon_reload", "nginx", "restart", "reconcile", "barrier", "storage", "storage_readback", "status", "auth")}
    calls = []
    original = (recovery.build_stage_commands, recovery._run_stage, recovery.collect_prestate, recovery.prove_repo_only_descendant)
    incomplete = value["prestate"]
    restarted = {**incomplete, "main_pid": 43}
    complete = {**restarted, "metadata": {**restarted["metadata"], "deployment_complete": True}, "metadata_sha256": "7" * 64}
    states = [incomplete, restarted, restarted, complete]
    recovery.build_stage_commands = lambda *_args, **_kwargs: commands_value
    recovery._run_stage = lambda command, **_kwargs: (calls.append(command[0]) or _completed(command, stdout=command[0]))
    recovery.collect_prestate = lambda *_args, **_kwargs: states.pop(0)
    recovery.prove_repo_only_descendant = lambda *_args, **_kwargs: value["runner"]
    client = CommentsClient()
    try:
        result = recovery.apply_recovery(client, value, FINGERPRINT, object())
        assert result["state"] == "complete"
        assert calls == ["root-readback", "status", "auth", "auth", "storage", "barrier", "prepare", "install", "daemon_reload", "nginx", "restart", "reconcile", "storage", "storage_readback", "status", "auth", "activation", "completion"]
        before_replay = list(calls)
        expect_reason("recovery-identity-already-claimed", lambda: recovery.apply_recovery(client, value, FINGERPRINT, object()))
        assert calls == before_replay
    except recovery.RecoveryError as exc:
        raise AssertionError(exc.reason) from exc
    finally:
        (recovery.build_stage_commands, recovery._run_stage, recovery.collect_prestate, recovery.prove_repo_only_descendant) = original

def sqlite_activation_log(*, gate: int = recovery.EXPECTED_ACTIVATION_GATE_RUN_ID,
                          merge: str = recovery.EXPECTED_ACTIVATION_MERGE_SHA,
                          exit_status: int = 1, extra_failure: bool = False) -> bytes:
    unit = f"wb-core-change-registry-activation@{merge}.service"
    extra = "subprocess.CalledProcessError: Command ['ssh'] returned non-zero exit status 1.\n" if extra_failure else ""
    return f'''Run python3 apps/github_release_runner.py run --workflow-run-id "{gate}" --output receipt.json
File "apps/registry_upload_http_entrypoint_hosted_runtime.py", line 1251, in deploy_current_checkout
    run_stage(
File "apps/registry_upload_http_entrypoint_hosted_runtime.py", line 1178, in run_stage
    _run_command(command)
Job for {unit} failed because the control process exited with error code.
{extra}subprocess.CalledProcessError: Command ['ssh', 'wb-core-eu-root', 'set -eu; systemctl start {unit}; cd /opt/wb-core-runtime/app; python3 apps/change_registry_observer.py --runtime-dir /opt/wb-core-runtime/state --env-file /opt/wb-ai/.env activation-status --deployed-sha {merge}'] returned non-zero exit status {exit_status}.
'''.encode()


def test_sqlite_activation_exact_log_and_receipt() -> None:
    case = recovery.RecoveryCase.SQLITE_ACTIVATION
    for run_id, profile in recovery.SQLITE_ACTIVATION_PROFILES.items():
        gate, merge = profile['gate_run_id'], profile['merge_sha']
        assert recovery.recovery_case(run_id) is case
        proof = recovery._prove_failed_stage(sqlite_activation_log(gate=gate, merge=merge), gate,
                                             'One-shot deployed release', case=case, release_run_id=run_id)
        assert proof['stage'] == 'change-registry-activation' and proof['exit_status'] == 1
        for raw in (sqlite_activation_log(gate=gate, merge='a' * 40),
                    sqlite_activation_log(gate=1, merge=merge),
                    sqlite_activation_log(gate=gate, merge=merge, exit_status=255)):
            try:
                recovery._prove_failed_stage(raw, gate, 'One-shot deployed release',
                                             case=case, release_run_id=run_id)
            except recovery.RecoveryError:
                pass
            else:
                raise AssertionError('mismatched release log was admitted')
        expect_reason('failed-stage-not-definite-single-exit1', lambda: recovery._prove_failed_stage(
            sqlite_activation_log(gate=gate, merge=merge, extra_failure=True), gate,
            'One-shot deployed release', case=case, release_run_id=run_id))
        receipt = {'schema': recovery.release.RECEIPT_SCHEMA, 'state': 'blocked', 'reason': 'CalledProcessError',
                   'release_kind': 'live_runtime', 'deployed_sha': None,
                   'pull_request': profile['pull_request'], 'gate_run_id': gate,
                   'base_sha': profile.get('base_sha', '1' * 40),
                   'head_sha': profile.get('head_sha', '2' * 40), 'merge_sha': merge,
                   'operation_id': 'release-v3-exact'}
        assert recovery._validate_original_receipt(receipt, case=case, release_run_id=run_id)['merge_sha'] == merge
        for key in ('pull_request', 'gate_run_id', 'base_sha', 'head_sha', 'merge_sha'):
            if key in profile:
                wrong = 1 if isinstance(profile[key], int) else 'a' * 40
                expect_reason('original-receipt-not-exact-sqlite-activation', lambda key=key, wrong=wrong:
                    recovery._validate_original_receipt({**receipt, key: wrong}, case=case, release_run_id=run_id))
        other = next(key for key in recovery.SQLITE_ACTIVATION_PROFILES if key != run_id)
        expect_reason('original-receipt-not-exact-sqlite-activation', lambda:
            recovery._validate_original_receipt(receipt, case=case, release_run_id=other))
    assert recovery.recovery_case(37356285296) is recovery.RecoveryCase.STORAGE_TAIL
    expect_reason('sqlite-activation-release-not-supported', lambda: recovery._sqlite_activation_profile(37356285296))


def test_sqlite_activation_remote_rollback_proof(run_id: int) -> None:
    profile = recovery.SQLITE_ACTIVATION_PROFILES[run_id]
    unit = f"wb-core-change-registry-activation@{profile['merge_sha']}.service"
    job = f"crjob_activation_{profile['merge_sha']}"
    invocation = profile.get('invocation_id', 'a' * 32)
    stamp = 1790606411873478
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / 'operational.sqlite3'
        conn = sqlite3.connect(db)
        conn.executescript('CREATE TABLE change_registry_observer_jobs(job_id TEXT);'
                           'CREATE TABLE change_registry_observer_job_events(job_id TEXT);'
                           'CREATE TABLE change_registry_observer_leases(owner_job_id TEXT);')
        conn.commit()
        (root / 'storage_generation_manifest.json').write_text(json.dumps({'operational': {'relative_path': db.name}}))
        systemctl = root / 'systemctl.txt'
        systemctl.write_text(f'Result=exit-code\nExecMainCode=1\nExecMainStatus=1\nActiveState=failed\nSubState=failed\nInvocationID={invocation}\n')
        journal = root / 'journal.txt'
        bin_dir = root / 'bin'; bin_dir.mkdir()
        for name, fixture in (('systemctl', systemctl), ('journalctl', journal)):
            command = bin_dir / name
            command.write_text(f'#!/bin/sh\n/bin/cat {fixture}\n')
            command.chmod(0o755)
        expected = {'unit': unit, 'job_id': job, 'runtime_dir': str(root),
                    'invocation_id': profile.get('invocation_id'),
                    'started_at': '2026-09-28T14:37:33Z', 'completed_at': '2026-09-28T14:40:16Z'}
        script = recovery._sqlite_activation_failure_script(expected)
        env = {**os.environ, 'PATH': str(bin_dir) + os.pathsep + os.environ.get('PATH', '')}

        def record(message: dict, *, record_invocation: str = invocation) -> str:
            return json.dumps({'_SYSTEMD_UNIT': unit, '_SYSTEMD_INVOCATION_ID': record_invocation,
                               '_PID': '460573', '__REALTIME_TIMESTAMP': str(stamp),
                               'MESSAGE': json.dumps(message)}, sort_keys=True)

        exhausted = record({'event': 'sqlite_contention_exhausted', 'phase': 'commit', 'exhausted': True,
                            'owner': 'change_registry_observer.py'})
        failed = record({'status': 'failed', 'error_code': 'SQLiteContentionExhausted'})

        def run(records: list[str]) -> subprocess.CompletedProcess[str]:
            journal.write_text('\n'.join(records) + '\n')
            return subprocess.run([sys.executable, '-c', script], cwd=root, env=env, text=True, capture_output=True)

        success = run([exhausted, failed])
        assert success.returncode == 0, success.stderr
        assert json.loads(success.stdout)['job_rows'] == 0
        first_manifest = json.loads(success.stdout)['manifest_sha256']
        (root / 'storage_generation_manifest.json').write_text(json.dumps({'operational': {'relative_path': db.name}, 'revision': 2}))
        changed = run([exhausted, failed])
        assert changed.returncode == 0 and json.loads(changed.stdout)['manifest_sha256'] != first_manifest
        assert run([record({'event': 'sqlite_contention_exhausted', 'phase': 'commit', 'exhausted': True,
                            'owner': 'change_registry_observer.py'}, record_invocation='b' * 32), failed]).returncode == 41
        assert run([record({'event': 'sqlite_contention_exhausted', 'phase': 'read_statement', 'exhausted': True,
                            'owner': 'change_registry_observer.py'}), failed]).returncode == 44
        if profile.get('invocation_id'):
            systemctl.write_text(systemctl.read_text().replace(invocation, 'b' * 32))
            assert run([exhausted, failed]).returncode == 40
            systemctl.write_text(systemctl.read_text().replace('b' * 32, invocation))
        for table, column in (('change_registry_observer_jobs', 'job_id'),
                              ('change_registry_observer_job_events', 'job_id'),
                              ('change_registry_observer_leases', 'owner_job_id')):
            conn.execute(f'INSERT INTO {table} ({column}) VALUES (?)', (job,)); conn.commit()
            assert run([exhausted, failed]).returncode == 47
            conn.execute(f'DELETE FROM {table}'); conn.commit()
        conn.close()


def test_sqlite_activation_preview_requires_fresh_absence_proof() -> None:
    from apps.registry_upload_http_entrypoint_hosted_runtime import load_hosted_runtime_target

    target = load_hosted_runtime_target(recovery.TARGET_FILE)
    originals = (recovery.collect_evidence, recovery.prove_repo_only_descendant,
                 recovery.collect_prestate, recovery._run_remote_json)
    try:
        for run_id, profile in recovery.SQLITE_ACTIVATION_PROFILES.items():
            merge = profile['merge_sha']
            unit = f'wb-core-change-registry-activation@{merge}.service'
            original = {**preview()['source'], **{key: profile[key] for key in
                        ('pull_request', 'gate_run_id', 'base_sha', 'head_sha', 'merge_sha') if key in profile},
                        'operation_id': 'release-v3-exact'}
            failure = {'stage': 'change-registry-activation', 'unit': unit,
                       'job_started_at': '2026-10-05T18:30:00Z', 'job_completed_at': '2026-10-05T18:33:00Z'}
            evidence = {'original_receipt': original, 'recovery_case': recovery.RecoveryCase.SQLITE_ACTIVATION.value,
                        'failure': failure, 'original_receipt_sha256': 'a' * 64,
                        'gate_plan': {'plan_sha256': 'b' * 64}}
            recovery.collect_evidence = lambda *_args: evidence
            recovery.prove_repo_only_descendant = lambda *_args: preview()['runner']
            recovery.collect_prestate = lambda *_args, **_kwargs: preview()['prestate']
            proof = {'unit': unit, 'job_id': f'crjob_activation_{merge}',
                     'invocation_id': profile.get('invocation_id', 'a' * 32),
                     'job_rows': 0, 'event_rows': 0, 'owned_leases': 0,
                     'commit_failure_at_us': 1, 'manifest_sha256': 'a' * 64,
                     'operational_relative_path': 'operational.sqlite3',
                     'operational_device': 1, 'operational_inode': 2}
            reads = []
            def remote(_target, script):
                reads.append(script)
                assert unit in script and f'crjob_activation_{merge}' in script
                assert "?mode=ro" in script and 'PRAGMA query_only=ON' in script
                if profile.get('invocation_id'):
                    assert profile['invocation_id'] in script
                return proof
            recovery._run_remote_json = remote
            client = CommentsClient()
            result = recovery.build_preview(client, run_id, target)
            assert result['activation_failure_proof'] == proof and len(reads) == 1
            assert client.values == []  # Preview has not claimed or submitted anything.
            for key in ('job_rows', 'event_rows', 'owned_leases'):
                proof[key] = 1
                expect_reason('sqlite-activation-remote-proof-invalid', lambda:
                    recovery.build_preview(client, run_id, target))
                proof[key] = 0
                assert client.values == []
    finally:
        (recovery.collect_evidence, recovery.prove_repo_only_descendant,
         recovery.collect_prestate, recovery._run_remote_json) = originals


def test_sqlite_activation_probe_blocks_metadata_cas_and_replay() -> None:
    value = preview()
    value['recovery_case'] = recovery.RecoveryCase.SQLITE_ACTIVATION.value
    value['failure'] = {'stage': 'change-registry-activation', 'unit': 'exact-unit'}
    value['activation_failure_proof'] = {'job_rows': 0}
    client = CommentsClient()
    calls, originals = patch_apply(cleaner_status=1)
    original_proof = recovery.collect_sqlite_activation_failure
    recovery.collect_sqlite_activation_failure = lambda *_args: value['activation_failure_proof']
    try:
        result = recovery.apply_recovery(client, value, FINGERPRINT, object())
        expect_reason('recovery-identity-already-claimed', lambda: recovery.apply_recovery(client, value, FINGERPRINT, object()))
    finally:
        recovery.collect_sqlite_activation_failure = original_proof
        restore_apply(originals)
    assert result['state'] == 'ambiguous' and result['reason'] == 'cleaner-before-complete-probe-failed-1'
    assert calls == ['root-readback', 'status', 'auth', 'activation', 'cleaner-probe']
    assert 'completion' not in calls
    assert sum(recovery.CLAIM_MARKER in body for body in client.values) == 1
    assert not any(recovery.RECEIPT_MARKER in body for body in client.values)


def test_sqlite_activation_exact_tail_success_and_ssh_ambiguity(run_id: int) -> None:
    from apps.registry_upload_http_entrypoint_hosted_runtime import load_hosted_runtime_target

    target = load_hosted_runtime_target(recovery.TARGET_FILE)
    profile = recovery.SQLITE_ACTIVATION_PROFILES[run_id]
    merge = profile['merge_sha']
    built = recovery.build_stage_commands(target, merge, 'a' * 64, 123,
                                          case=recovery.RecoveryCase.SQLITE_ACTIVATION, release_run_id=run_id)
    assert '--expected-sha ' + merge in built['cleaner_precomplete_probe'][-1]
    assert 'systemctl start wb-core-change-registry-activation@' + merge in built['activation'][-1]
    expect_reason('sqlite-activation-target-contract-invalid', lambda: recovery.build_stage_commands(
        target, 'a' * 40, 'a' * 64, 123, case=recovery.RecoveryCase.SQLITE_ACTIVATION, release_run_id=run_id))
    assert '--phase before_complete' in built['cleaner_precomplete_probe'][-1]
    assert 'normal_activation_tail' not in built
    for activation_status, readback_status, expected_state, expected_calls in (
        (0, 0, 'complete', ['root-readback', 'status', 'auth', 'activation', 'cleaner-probe', 'completion']),
        (255, 1, 'ambiguous', ['root-readback', 'status', 'auth', 'activation', 'activation-readback']),
    ):
        value = preview()
        value['release_run_id'] = run_id
        value['recovery_case'] = recovery.RecoveryCase.SQLITE_ACTIVATION.value
        value['failure'] = {'stage': 'change-registry-activation', 'unit': 'exact-unit'}
        value['activation_failure_proof'] = {'job_rows': 0}
        client = CommentsClient()
        calls, originals = patch_apply(activation_status=activation_status,
                                       activation_readback_status=readback_status)
        original_proof = recovery.collect_sqlite_activation_failure
        proof_calls = []
        def selected_proof(_target, _failure, selected_run):
            proof_calls.append(selected_run)
            return value['activation_failure_proof']
        recovery.collect_sqlite_activation_failure = selected_proof
        try:
            result = recovery.apply_recovery(client, value, FINGERPRINT, object())
        finally:
            recovery.collect_sqlite_activation_failure = original_proof
            restore_apply(originals)
        assert proof_calls == [run_id]
        assert result['state'] == expected_state and calls == expected_calls, (result, calls)
        assert 'restart' not in calls and 'dependencies' not in calls
        assert sum(recovery.CLAIM_MARKER in body for body in client.values) == 1


def test_sqlite_activation_proof_drift_and_existing_claim_are_readback_only() -> None:
    value = preview()
    value['recovery_case'] = recovery.RecoveryCase.SQLITE_ACTIVATION.value
    value['failure'] = {'stage': 'change-registry-activation', 'unit': 'exact-unit'}
    value['activation_failure_proof'] = {'manifest_sha256': 'a' * 64, 'job_rows': 0}
    client = CommentsClient()
    calls, originals = patch_apply()
    original_proof = recovery.collect_sqlite_activation_failure
    recovery.collect_sqlite_activation_failure = lambda *_args: {'manifest_sha256': 'b' * 64, 'job_rows': 0}
    try:
        result = recovery.apply_recovery(client, value, FINGERPRINT, object())
    finally:
        recovery.collect_sqlite_activation_failure = original_proof
        restore_apply(originals)
    assert result['state'] == 'ambiguous' and result['reason'] == 'sqlite-activation-failure-proof-drift-after-claim'
    assert calls == ['root-readback', 'status', 'auth']

    original_receipt = {**value['source'], 'operation_id': value['source']['original_operation_id']}
    value['operation_id'] = recovery.recovery_operation_id(9, original_receipt)
    claim = {'schema': recovery.RECOVERY_SCHEMA, 'state': 'claimed', 'operation_id': value['operation_id'],
             'source': value['source'], 'preview_fingerprint': FINGERPRINT, 'target': value['target']}
    body = recovery._claim_marker(value['operation_id']) + '\n```json\n' + json.dumps(claim, sort_keys=True) + '\n```'
    client = CommentsClient([body])
    originals = recovery.collect_evidence, recovery.prove_repo_only_descendant, recovery.collect_prestate,
    recovery.collect_evidence = lambda *_args: {'original_receipt': original_receipt,
                                                  'recovery_case': recovery.RecoveryCase.SQLITE_ACTIVATION.value}
    recovery.prove_repo_only_descendant = lambda *_args: value['runner']
    recovery.collect_prestate = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        recovery.RecoveryError('target-marker-not-complete'))
    try:
        readback = recovery.existing_recovery_readback(client, 9, FINGERPRINT, object())
    finally:
        recovery.collect_evidence, recovery.prove_repo_only_descendant, recovery.collect_prestate = originals
    assert readback['state'] == 'ambiguous' and len(client.values) == 1


def predependency_log(*, line: int = 1206, exit_status: int = 2, gate: int = recovery.PREDEPENDENCY_PROFILE['gate_run_id']) -> bytes:
    return f'''python3 apps/github_release_runner.py run --workflow-run-id "{gate}"
File "apps/registry_upload_http_entrypoint_hosted_runtime.py", line {line}, in deploy_current_checkout
    run_stage("root-storage-status", root_storage_commands["status"])
subprocess.CalledProcessError: Command ['ssh', 'apps/root_storage_policy.py status --output /var/lib/status.json --fail-on-unregistered'] returned non-zero exit status {exit_status}.
'''.encode()


def test_predependency_exact_source_and_dependency_proofs() -> None:
    run = recovery.PREDEPENDENCY_RELEASE_RUN_ID
    case = recovery.RecoveryCase.PREDEPENDENCY_STORAGE
    profile = recovery.PREDEPENDENCY_PROFILE
    assert recovery.recovery_case(run) is case
    raw = predependency_log()
    assert recovery._prove_failed_stage(raw, profile['gate_run_id'], 'One-shot deployed release', case=case, release_run_id=run)['stage'] == 'first-root-storage-status-before-dependencies'
    for bad in (predependency_log(line=1238), predependency_log(exit_status=3), predependency_log(exit_status=255), predependency_log(gate=1)):
        expect_reason('failed-stage-not-exact-predependency-storage-exit2', lambda bad=bad: recovery._prove_failed_stage(bad, profile['gate_run_id'], 'One-shot deployed release', case=case, release_run_id=run))
    expect_reason('failed-stage-not-definite-single-exit2', lambda: recovery._prove_failed_stage(raw + raw, profile['gate_run_id'], 'One-shot deployed release', case=case, release_run_id=run))
    expect_reason('failed-stage-not-definite-single-exit2', lambda: recovery._prove_failed_stage(raw + b'line 1238, in deploy_current_checkout', profile['gate_run_id'], 'One-shot deployed release', case=case, release_run_id=run))
    receipt = {**profile, 'schema': recovery.release.RECEIPT_SCHEMA, 'state': 'blocked', 'reason': 'CalledProcessError', 'release_kind': 'live_runtime', 'deployed_sha': None}
    assert recovery._validate_original_receipt(receipt, case=case, release_run_id=run)['merge_sha'] == profile['merge_sha']
    for key in profile:
        wrong = 1 if isinstance(profile[key], int) else 'release-v3-wrong' if key == 'operation_id' else 'a' * 40
        expect_reason('original-receipt-not-exact-predependency-storage', lambda key=key, wrong=wrong: recovery._validate_original_receipt({**receipt, key: wrong}, case=case, release_run_id=run))
    original = recovery._git
    # Gate checks run in a shallow candidate checkout. Synthetic Git responses
    # exercise exact source/closure guards without historical objects/network.
    source_lines = ['# immutable source fixture'] * 1238
    source_lines[1205] = 'run_stage("root-storage-status", root_storage_commands["status"])'
    source_lines[1206] = 'run_stage("dependencies", seller_recovery_os_dependencies_command)'
    source_lines[1237] = source_lines[1205]
    source_fixture = '\n'.join(source_lines) + '\n'
    def fixture_git(args):
        if args[0] == 'diff':
            assert args[-1] == f"{profile['base_sha']}..{profile['merge_sha']}"
            return _completed(args, stdout='apps/wb_autoanswers_worker.py\n')
        if args[0] == 'show':
            assert args[-1] == f"{profile['merge_sha']}:apps/registry_upload_http_entrypoint_hosted_runtime.py"
            return _completed(args, stdout=source_fixture)
        if args[0] == 'ls-tree':
            assert profile['merge_sha'] in args
            return _completed(args)
        if args[0] == 'rev-parse':
            assert args[-1].startswith(profile['merge_sha'] + ':')
            return _completed(args, stdout='1' * 40)
        raise AssertionError(args)
    recovery._git = fixture_git
    try:
        proof = recovery._predependency_diff_proof()
        assert proof['previous_deployed_sha'] == profile['base_sha'] and proof['failed_source_line'] == 1206
        try:
            for path in ('requirements.txt', 'packages/node/x/runner.mjs', 'apps/registry_upload_http_entrypoint_hosted_runtime.py', 'apps/wb_buyer_chrome_runtime.py', 'artifacts/registry_upload_http_entrypoint/systemd/x.service'):
                recovery._git = lambda args, path=path: _completed(args, stdout=path + '\n') if args[0] == 'diff' else fixture_git(args)
                expect_reason('predependency-dependency-or-deploy-contract-changed', recovery._predependency_diff_proof)
            source = fixture_git(['show', f"{profile['merge_sha']}:apps/registry_upload_http_entrypoint_hosted_runtime.py"]).stdout
            recovery._git = lambda args: _completed(args, stdout=source.replace('run_stage("dependencies", seller_recovery_os_dependencies_command)', 'pass')) if args[0] == 'show' else fixture_git(args)
            expect_reason('predependency-exact-source-phase-invalid', recovery._predependency_diff_proof)
        finally:
            recovery._git = fixture_git
        from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
        target = hosted.load_hosted_runtime_target(recovery.TARGET_FILE)
        script = recovery._predependency_live_contract_script(target)
        ast.parse(script)
        assert "modules = None" in script and "(package / 'node_modules').exists()" in script
        assert "'ldd'" in script and 'not found' in script and '66c0645f' in script
        assert 'npm ci' not in script and 'pip install' not in script and 'apt-get' not in script
        remote = recovery._run_remote_json
        try:
            recovery._run_remote_json = lambda _target, code: {'metadata': {'deployment_complete': True}} if 'predependency' not in code and 'versions=' not in code else {'dependency_versions': {'npm_modules': {'installed': False, 'versions': None}}}
            expect_reason('predependency-complete-npm-closure-missing', lambda: recovery.collect_prestate(target, profile['merge_sha'], require_incomplete=False, case=case))
        finally:
            recovery._run_remote_json = remote
        commands_value = recovery.build_stage_commands(target, profile['merge_sha'], 'f' * 64, 42, case=case, release_run_id=run)
        assert commands_value['npm_dependencies'] == hosted._build_autoanswers_node_dependencies_command(target)
        assert 'npm ci --omit=dev --ignore-scripts --no-audit --no-fund' in commands_value['npm_dependencies'][-1]
        assert 'rsync' not in str(commands_value) and 'apt-get' not in str(commands_value) and 'pip install' not in str(commands_value)
    finally:
        recovery._git = original


def test_pr1512_real_step_variable_gate_binding() -> None:
    # Reduced immutable run 41205730174/job 124550354289 log: preserve actual
    # timestamps, ANSI shell echo and same-step env binding; omit private paths.
    raw = b'''2026-10-31T13:29:09.4091517Z ##[group]Run python3 apps/github_release_runner.py run --workflow-run-id "$GATE_RUN_ID" --output "$RUNNER_TEMP/release-receipt.json"
2026-10-31T13:29:09.4092552Z \x1b[36;1mpython3 apps/github_release_runner.py run --workflow-run-id "$GATE_RUN_ID" --output "$RUNNER_TEMP/release-receipt.json"\x1b[0m
2026-10-31T13:29:09.4114093Z shell: /usr/bin/bash -e {0}
2026-10-31T13:29:09.4114400Z env:
2026-10-31T13:29:09.4117477Z   GATE_RUN_ID: 41203878113
2026-10-31T13:29:09.4123617Z ##[endgroup]
2026-10-31T13:29:55.7799101Z   File "apps/registry_upload_http_entrypoint_hosted_runtime.py", line 1231, in deploy_current_checkout
2026-10-31T13:29:55.7799201Z     run_stage("root-storage-status", root_storage_commands["status"])
2026-10-31T13:29:55.7831996Z subprocess.CalledProcessError: Command ['ssh', 'python3 apps/root_storage_policy.py status --output status.json --fail-on-unregistered'] returned non-zero exit status 2.
'''
    prove=lambda log: recovery._prove_failed_stage(log,41203878113,'One-shot deployed release',case=recovery.RecoveryCase.PREDEPENDENCY_STORAGE,release_run_id=41205730174)
    assert prove(raw)['stage']=='first-root-storage-status-before-dependencies'
    for bad in (raw.replace(b'GATE_RUN_ID: 41203878113',b'GATE_RUN_ID: 1'),
                raw+b'  GATE_RUN_ID: 41203878113\n',
                raw.replace(b'line 1231,',b'line 1263,'),
                raw.replace(b'env:\n',b'env:\n##[endgroup]\n')):
        expect_reason('failed-stage-not-exact-predependency-storage-exit2',lambda bad=bad:prove(bad))


def test_pr1512_predependency_profile_and_unit_transition() -> None:
    run = 41205730174
    profile = recovery._predependency_profile(run)
    receipt = profile['receipt']
    case = recovery.RecoveryCase.PREDEPENDENCY_STORAGE
    assert recovery.recovery_case(run) is case
    assert profile['previous_receipt']['deployed_sha'] == '167916cc38ec11a95a303493a324977579a806b1'
    assert profile['previous_receipt']['deployed_sha'] != receipt['base_sha']
    raw = predependency_log(line=1231,gate=receipt['gate_run_id'])
    assert recovery._prove_failed_stage(raw,receipt['gate_run_id'],'release',case=case,release_run_id=run)['exit_status'] == 2
    for line in (1206,1238,1263):
        expect_reason('failed-stage-not-exact-predependency-storage-exit2',lambda line=line: recovery._prove_failed_stage(predependency_log(line=line,gate=receipt['gate_run_id']),receipt['gate_run_id'],'release',case=case,release_run_id=run))
    expect_reason('failed-stage-not-definite-single-exit2',lambda: recovery._prove_failed_stage(raw+b'line 1263, in deploy_current_checkout',receipt['gate_run_id'],'release',case=case,release_run_id=run))
    assert recovery._validate_original_receipt({**receipt,'schema':recovery.release.RECEIPT_SCHEMA,'state':'blocked','reason':'CalledProcessError','release_kind':'live_runtime','deployed_sha':None},case=case,release_run_id=run)['merge_sha']==receipt['merge_sha']
    original = recovery._git
    lines=['# immutable fixture']*1263
    lines[1230]='run_stage("root-storage-status", root_storage_commands["status"])'
    lines[1231]='run_stage("dependencies", seller_recovery_os_dependencies_command)'
    lines[1262]=lines[1230]
    path,transition=next(iter(profile['unit_transitions'].items()))
    def git(args):
        if args[0]=='diff':
            assert args[-1] == profile['previous_receipt']['deployed_sha']+'..'+receipt['merge_sha']
            return _completed(args,stdout=path+'\npackages/application/example.py\n')
        if args[0]=='show':return _completed(args,stdout='\n'.join(lines))
        if args[0]=='ls-tree':return _completed(args,stdout=path+'\n')
        if args[0]=='rev-parse':return _completed(args,stdout=transition['before'] if args[-1].startswith(profile['previous_receipt']['deployed_sha']+':') else transition['after'])
        raise AssertionError(args)
    recovery._git=git
    try:
        proof=recovery._predependency_diff_proof(run)
        assert proof['failed_source_line']==1231 and proof['reviewed_unit_transitions']==profile['unit_transitions']
        recovery._git=lambda args: _completed(args,stdout='0'*40) if args[0]=='rev-parse' else git(args)
        expect_reason('predependency-unit-transition-not-exact',lambda:recovery._predependency_diff_proof(run))
        recovery._git=lambda args: _completed(args,stdout=path+'\nrequirements.txt\n') if args[0]=='diff' else git(args)
        expect_reason('predependency-dependency-or-deploy-contract-changed',lambda:recovery._predependency_diff_proof(run))
        recovery._git=git
        from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
        target=hosted.load_hosted_runtime_target(recovery.TARGET_FILE)
        before=recovery._predependency_live_contract_script(target,merge=receipt['merge_sha'])
        after=recovery._predependency_live_contract_script(target,merge=receipt['merge_sha'],require_complete=True)
        ast.parse(before);ast.parse(after)
        assert transition['before'] in before and transition['before'] not in after
        assert transition['after'] in before and transition['after'] in after
        assert "\"wb-core-autoanswers-worker.timer\":'disabled'" in before
        assert "\"wb-core-autoanswers-readonly-sync.timer\":'disabled'" in after
        assert 'pip install' not in before and 'apt-get' not in before
    finally:recovery._git=original


def test_predependency_previous_success_receipt(run=recovery.PREDEPENDENCY_RELEASE_RUN_ID) -> None:
    case_profile = recovery._predependency_profile(run)
    profile = case_profile["previous_receipt"]
    class Client:
        bad_run = False
        expired = False
        receipt = {**profile, 'schema': recovery.release.RECEIPT_SCHEMA, 'state': 'done', 'reason': None, 'release_kind': 'live_runtime'}
        def get(self, path):
            if '/artifacts?' in path:
                return {'artifacts': [{'name': f"release-receipt-{profile['gate_run_id']}", 'expired': self.expired, 'id': 1}]}
            return {'name': recovery.RELEASE_WORKFLOW, 'path': recovery.RELEASE_WORKFLOW_PATH, 'event': case_profile['previous_event'], 'run_attempt': 1, 'status': 'completed', 'conclusion': 'failure' if self.bad_run else 'success', 'head_sha': case_profile['previous_run_head']}
        def request(self, *_args, **_kwargs):
            result = recovery.io.BytesIO()
            with recovery.zipfile.ZipFile(result, 'w') as archive:
                archive.writestr('release-receipt.json', json.dumps(self.receipt))
            return result.getvalue()
    client = Client()
    assert recovery._predependency_previous_release_proof(client,run)['previous_deployed_sha'] == profile['deployed_sha']
    client.bad_run = True
    expect_reason('predependency-previous-release-run-invalid', lambda: recovery._predependency_previous_release_proof(client,run))
    client.bad_run = False; client.expired = True
    expect_reason('predependency-previous-release-artifact-invalid', lambda: recovery._predependency_previous_release_proof(client,run))
    client.expired = False
    for key, wrong in [('state', 'blocked'), ('deployed_sha', M), ('operation_id', 'release-v3-wrong')]:
        client.receipt = {**Client.receipt, key: wrong}
        expect_reason('predependency-previous-release-receipt-invalid', lambda: recovery._predependency_previous_release_proof(client,run))


def test_predependency_npm_once_then_tail(*, fail: bool = False, drift: bool = False, already_installed: bool = False, unit_transition=False, wrong_unit=False, buyer=False, reserve_fail=False, foreign_owner=False) -> None:
    value = preview()
    value['recovery_case'] = recovery.RecoveryCase.PREDEPENDENCY_STORAGE.value
    value['release_run_id'] = 41205730174 if unit_transition else recovery.PREDEPENDENCY_RELEASE_RUN_ID
    value['predependency_diff'] = {'exact': True}
    if buyer:
        value['recovery_case'] = recovery.RecoveryCase.BUYER_CHROME_RESERVE.value
        value['release_run_id'] = recovery.BUYER_CHROME_RELEASE_RUN_ID
        value['existing_started_owner'] = {'owner': 'exact'}
    missing = {'installed': False, 'versions': None}
    present = {'installed': True, 'versions': '8.17.1 3.0.1'}
    value['prestate']['predependency_live_contract'] = {'dependency_versions': {'npm_modules': present if already_installed else missing, 'system': 'pinned'}}
    commands_value = commands()
    commands_value['root_storage_status'] = ['storage-refresh']
    if buyer:
        commands_value['buyer_root_reserve'] = ['native-reserve']
    commands_value['npm_dependencies'] = ['npm-locked']
    commands_value['cleaner_precomplete_probe'] = ['cleaner-probe']
    commands_value['normal_activation_tail'] = {name: [name] for name in ('prepare', 'install', 'daemon_reload', 'nginx', 'restart', 'reconcile', 'barrier', 'storage', 'storage_readback', 'status', 'auth')}
    initial = value['prestate']
    if unit_transition:
        unit_path, change = next(iter(recovery._predependency_profile(41205730174)['unit_transitions'].items()))
        initial['predependency_live_contract']['installed_unit_blob_hashes'] = {Path(unit_path).name:change['before'], 'other.service':'unchanged'}
    installed = json.loads(json.dumps(initial))
    installed['predependency_live_contract']['dependency_versions']['npm_modules'] = present
    if drift:
        installed['predependency_live_contract']['dependency_versions']['system'] = 'changed'
    restarted = json.loads(json.dumps(installed)); restarted['main_pid'] = 43
    if unit_transition:
        restarted['predependency_live_contract']['installed_unit_blob_hashes'][Path(unit_path).name] = 'wrong' if wrong_unit else change['after']
    complete = {**restarted, 'metadata': {**restarted['metadata'], 'deployment_complete': True}, 'metadata_sha256': '7' * 64}
    states = [initial, restarted, restarted, complete] if already_installed else [initial, installed, restarted, restarted, complete]
    calls = []
    originals = recovery.build_stage_commands, recovery._run_stage, recovery.collect_prestate, recovery.prove_repo_only_descendant, recovery._predependency_diff_proof
    recovery.build_stage_commands = lambda *_args, **_kwargs: commands_value
    recovery._run_stage = lambda command, **_kwargs: (calls.append(command[0]) or subprocess.CompletedProcess(command, 255 if fail and command[0] == 'npm-locked' else 55 if reserve_fail and command[0] == 'native-reserve' else 0, stdout=command[0], stderr=''))
    recovery.collect_prestate = lambda *_args, **_kwargs: states.pop(0)
    recovery.prove_repo_only_descendant = lambda *_args, **_kwargs: value['runner']
    recovery._predependency_diff_proof = lambda *_args: value['predependency_diff']
    client = CommentsClient()
    try:
        with patch.object(recovery, 'collect_existing_started_owner', return_value={'owner': 'foreign'} if foreign_owner else value.get('existing_started_owner')), \
                patch.object(recovery, '_resume_started_deploy_protection', return_value=[]) as resume:
            if reserve_fail or foreign_owner:
                reason = 'buyer-chrome-normal-root-reserve-failed-55' if reserve_fail else 'existing-started-owner-drift-before-stages'
                expect_reason(reason, lambda: recovery.apply_recovery(client, value, FINGERPRINT, object()))
                assert calls == (['native-reserve'] if reserve_fail or foreign_owner else [])
                assert not client.values and not resume.called
                return
            result = recovery.apply_recovery(client, value, FINGERPRINT, object())
        assert result['state'] == ('ambiguous' if fail or drift or wrong_unit else 'complete'), result
        assert calls.count('npm-locked') == (0 if already_installed else 1)
        if fail or drift:
            assert 'restart' not in calls and 'completion' not in calls
        elif wrong_unit:
            assert 'restart' in calls and 'completion' not in calls
            assert result['reason']=='normal-tail-unit-transition-not-exact'
        else:
            assert calls.index('prepare') < calls.index('restart') < calls.index('cleaner-probe') < calls.index('completion')
            if buyer:
                assert calls.count('native-reserve') >= 17
            if not already_installed:
                assert calls.index('barrier') < calls.index('npm-locked') < calls.index('prepare')
        previous_calls = list(calls)
        expect_reason('recovery-identity-already-claimed', lambda: recovery.apply_recovery(client, value, FINGERPRINT, object()))
        assert calls == previous_calls
        assert sum('before-00-locked-npm-dependencies' in body for body in client.values) == (0 if already_installed else 1)
    finally:
        recovery.build_stage_commands, recovery._run_stage, recovery.collect_prestate, recovery.prove_repo_only_descendant, recovery._predependency_diff_proof = originals


def test_existing_started_owner_real_state() -> None:
    from apps.business_data_maintenance_pause_smoke import fixture
    from packages.application import business_data_deploy_protection as deploy
    from packages.application import business_data_maintenance_pause as pause

    namespace = {}
    exec(recovery._existing_started_owner_proof_source(), namespace)
    read = namespace['existing_started_owner_proof']
    with tempfile.TemporaryDirectory() as directory, \
            patch.object(pause, '_cron_entries', return_value=[]), \
            patch.object(deploy, '_selected', return_value=True):
        runtime = Path(directory)
        systemd, activity = fixture(runtime)
        proc = runtime / 'proc'; proc.mkdir()
        unit = 'wb-core-web-vitrina-finished-snapshot.service'
        before_command = 'python3 build.py --formula-epoch wbc0069k16-reviewed-native-v1:' + '1' * 64
        systemd.states[unit]['properties']['ExecStart'] = before_command
        pause.pause(runtime, window_id='existing-owner-test', actor='test', reason='recovery test',
                    systemd=systemd, activity_reader=activity, proc_root=proc)
        quiet = lambda: pause.readback(runtime, systemd=systemd, activity_reader=activity, proc_root=proc)
        operation = 'release-v3-existing'
        deploy.claim(runtime, operation, quiet_reader=quiet)
        deploy.start(runtime, operation, M)
        owner_file = runtime / deploy.FILENAME
        owner_raw = owner_file.read_bytes()
        baseline_raw = (runtime / pause.STATE_FILENAME).read_bytes()
        systemd.states[unit]['properties']['ExecStart'] = before_command.replace('1' * 64, '2' * 64)
        with patch.object(deploy, '_clients', return_value=(systemd, quiet)):
            proof = read(runtime, operation, M, runtime / 'unused.env')
            assert read(runtime, operation, M, runtime / 'unused.env') == proof
            assert proof['quiet'] and proof['owner']['phase'] == 'mutation_started'
            assert set(proof['baseline_unit_changes']) == {unit}
            assert proof['units'][unit]['configuration'] != pause._unit_fingerprint(
                pause.load_state(runtime)['baseline']['units'][unit])
            try:
                deploy.claim(runtime, operation, quiet_reader=quiet)
            except RuntimeError as exc:
                assert 'unit configuration changed' in str(exc)
            else:
                raise AssertionError('regression must reproduce the original reclaim refusal')

            def rejected(call):
                try:
                    call()
                except RuntimeError:
                    return
                raise AssertionError('existing owner proof accepted invalid state')

            rejected(lambda: read(runtime, 'release-v3-foreign', M, runtime / 'unused.env'))
            rejected(lambda: read(runtime, operation, C1, runtime / 'unused.env'))
            with patch.object(deploy, 'admission_idle', return_value={'ready': True, 'idle': False}):
                rejected(lambda: read(runtime, operation, M, runtime / 'unused.env'))
            systemd.states[unit]['properties']['MainPID'] = '123'
            rejected(lambda: read(runtime, operation, M, runtime / 'unused.env'))
            systemd.states[unit]['properties']['MainPID'] = '0'
            policy = runtime / pause.POLICY_FILENAME
            policy_raw = policy.read_bytes()
            policy.write_text(json.dumps({'master_desired': False, 'revision': 8}))
            rejected(lambda: read(runtime, operation, M, runtime / 'unused.env'))
            policy.write_bytes(policy_raw)
            original_owner = deploy.load(runtime)
            deploy._save(runtime, {**original_owner, 'baseline_fingerprint': 'sha256:' + '9' * 64})
            rejected(lambda: read(runtime, operation, M, runtime / 'unused.env'))
            owner_file.write_bytes(owner_raw)
            deploy._save(runtime, {**original_owner, 'window_id': 'foreign-window'})
            rejected(lambda: read(runtime, operation, M, runtime / 'unused.env'))
            owner_file.write_bytes(owner_raw)
            deploy._save(runtime, {**original_owner, 'phase': 'prepared', 'expected_sha': ''})
            assert read(runtime, operation, M, runtime / 'unused.env') is None
            owner_file.unlink()
            assert read(runtime, operation, M, runtime / 'unused.env') is None
            owner_file.write_bytes(owner_raw)
            owner_file.chmod(0o600)

            # Execute the generated native commands against the same private
            # state. Both guards must retain owner/baseline bytes after deploy.
            calls = []
            def run(command, **_kwargs):
                words = shlex.split(command[-1])
                action = words[words.index('packages.application.business_data_deploy_protection') + 1]
                calls.append(action)
                value = (deploy.require_owner(runtime, operation, M) if action == 'check'
                         else deploy.start(runtime, operation, M, recovery=True))
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps(value), stderr='')
            target = SimpleNamespace(target_dir=str(ROOT), ssh_destination='offline',
                runtime_env={'REGISTRY_UPLOAD_RUNTIME_DIR': str(runtime)}, environment_file=str(runtime / 'unused.env'))
            with patch.object(recovery, '_run_stage', side_effect=run):
                recovery._resume_started_deploy_protection(target,
                    {'original_operation_id': operation, 'merge_sha': M})
            assert calls == ['check', 'recovery-start']
        assert owner_file.read_bytes() == owner_raw
        assert (runtime / pause.STATE_FILENAME).read_bytes() == baseline_raw
        value = preview()
        without = recovery.preview_fingerprint(value)
        value['existing_started_owner'] = proof
        bound = recovery.preview_fingerprint(value)
        assert bound != without
        proof['units'][unit]['configuration'] = 'changed'
        assert recovery.preview_fingerprint(value) != bound


def test_existing_started_owner_full_native_tail(*, cleaner=False) -> None:
    from apps.hosted_runtime_deploy_barrier_protection_smoke import ProtectionTests, OP, SHA
    from packages.application import business_data_deploy_protection as deploy
    from packages.application import business_data_maintenance_pause as pause
    from packages.application import business_data_write_barrier as barrier

    fixture = ProtectionTests()
    fixture.setUp()
    try:
        unit = 'wb-core-web-vitrina-finished-snapshot.service'
        before_command = 'python3 build.py --formula-epoch wbc0069k16-reviewed-native-v1:' + '1' * 64
        fixture.systemd.states[unit]['properties']['ExecStart'] = before_command
        _recovery, value, client, target, effects, calls, flags, original, fp, stack = fixture.recovery_fixture(
            recovery.RecoveryCase.STORAGE_TAIL)
        if cleaner:
            value['release_run_id'] = recovery.CLEANER_RELEASE_RUN_ID
            value['activation_completion_proof'] = {'status': 'skipped_maintenance', 'reason': 'skipped_maintenance'}
            stack.enter_context(patch.object(recovery, 'collect_completed_activation', return_value=value['activation_completion_proof']))
        deploy.claim(fixture.runtime, OP, quiet_reader=fixture.quiet)
        deploy.start(fixture.runtime, OP, SHA)
        owner_before = deploy.load(fixture.runtime)
        baseline_raw = (fixture.runtime / pause.STATE_FILENAME).read_bytes()
        fixture.systemd.states[unit]['properties']['ExecStart'] = before_command.replace('1' * 64, '2' * 64)
        namespace = {}
        exec(recovery._existing_started_owner_proof_source(), namespace)
        def read(_target, source):
            return namespace['existing_started_owner_proof'](fixture.runtime,
                source['original_operation_id'], source['merge_sha'], fixture.runtime / 'unused.env')
        with patch.object(deploy, '_clients', return_value=(fixture.systemd, fixture.quiet)), \
                patch.object(recovery, 'collect_existing_started_owner', side_effect=read):
            value['existing_started_owner'] = read(target, value['source'])
            result = recovery.apply_recovery(client, value, fp, target)
        assert result['state'] == 'complete', result
        assert 'claim' not in calls
        applied = effects.read_text().splitlines()
        assert applied == (['completion'] if cleaner else ['activation', 'completion']), applied
        assert deploy.load(fixture.runtime)['phase'] == 'complete'
        assert deploy.load(fixture.runtime)['operation_id'] == owner_before['operation_id']
        assert barrier.barrier_status(fixture.runtime)['active']
        assert (fixture.runtime / pause.STATE_FILENAME).read_bytes() == baseline_raw
        assert sum(recovery.CLAIM_MARKER in body for body in client.values) == 1
        assert sum(recovery.RECEIPT_MARKER in body for body in client.values) == 1
    finally:
        fixture.doCleanups()


def test_existing_started_owner_apply_binding() -> None:
    proof = {'owner': {'phase': 'mutation_started', 'operation_id': 'release-v3-old'},
             'quiet': True, 'controls': {}, 'units': {'snapshot.service': {'configuration': 'deployed'}}}
    value = preview()
    original = {**value['source'], 'operation_id': value['source']['original_operation_id']}
    evidence = {'original_receipt': original, 'recovery_case': 'storage-tail',
                'failure': value['failure'], 'original_receipt_sha256': '3' * 64,
                'gate_plan': {'plan_sha256': '4' * 64}}
    target = SimpleNamespace(target_id='target', ssh_destination='host', target_dir='/runtime')
    with patch.object(recovery, 'collect_evidence', return_value=evidence), \
            patch.object(recovery, 'prove_repo_only_descendant', return_value=value['runner']), \
            patch.object(recovery, 'collect_prestate', return_value=value['prestate']), \
            patch.object(recovery, 'collect_existing_started_owner', return_value=proof) as collect:
        bound = recovery.build_preview(CommentsClient(), 9, target)
        assert bound['existing_started_owner'] == proof
        assert bound['preview_fingerprint'] == recovery.preview_fingerprint(bound)
        collect.assert_called_once_with(target, bound['source'])
    for drift in ('none', 'before', 'after'):
        calls, originals = patch_apply()
        client = CommentsClient()
        value = preview(); value['existing_started_owner'] = proof
        reads = [None] if drift == 'before' else [proof, None] if drift == 'after' else [proof, proof]
        try:
            with patch.object(recovery, 'collect_existing_started_owner', side_effect=reads), \
                    patch.object(recovery, '_resume_started_deploy_protection', return_value=[]) as resume, \
                    patch.object(recovery, '_protect_deploy_command', side_effect=lambda _t, _s, command: command), \
                    patch.object(recovery, '_finish_deploy_protection', return_value={}), \
                    patch.object(recovery, '_claim_deploy_protection', side_effect=AssertionError('must not reclaim')):
                if drift == 'before':
                    expect_reason('existing-started-owner-drift-before-stages',
                        lambda: recovery.apply_recovery(client, value, FINGERPRINT, object()))
                    assert not client.values and not calls and not resume.called
                else:
                    result = recovery.apply_recovery(client, value, FINGERPRINT, object())
                    resume.assert_called_once()
                    if drift == 'after':
                        assert result['state'] == 'ambiguous'
                        assert result['reason'] == 'existing-started-owner-drift-after-claim'
                        assert 'activation' not in calls and 'completion' not in calls
                    else:
                        assert result['state'] == 'complete', result
                        assert calls.count('activation') == calls.count('completion') == 1
        finally:
            restore_apply(originals)
    # Old previews/fresh-owner cases keep the same existing claim entrypoint.
    calls, originals = patch_apply()
    try:
        with patch.object(recovery, '_claim_deploy_protection', return_value=[]) as claim, \
                patch.object(recovery, '_protect_deploy_command', side_effect=lambda _t, _s, command: command), \
                patch.object(recovery, '_finish_deploy_protection', return_value={}), \
                patch.object(recovery, '_resume_started_deploy_protection', side_effect=AssertionError('no reviewed owner')):
            assert recovery.apply_recovery(CommentsClient(), preview(), FINGERPRINT, object())['state'] == 'complete'
            claim.assert_called_once()
    finally:
        restore_apply(originals)


def test_cleaner_completion_exact_evidence_and_no_replay(run_id=recovery.CLEANER_RELEASE_RUN_ID) -> None:
    case = recovery.RecoveryCase.STORAGE_TAIL
    profile = recovery.CLEANER_PROFILES[run_id]
    bounded_listener = run_id in {
        recovery.CLEANER_BOUNDED_LISTENER_RUN_ID, recovery.PR1628_CLEANER_RELEASE_RUN_ID,
        recovery.PR1639_CLEANER_RELEASE_RUN_ID, recovery.PR1651_CLEANER_RELEASE_RUN_ID,
        recovery.PR1660_CLEANER_RELEASE_RUN_ID, recovery.PR1662_CLEANER_RELEASE_RUN_ID,
        recovery.PR1681_CLEANER_RELEASE_RUN_ID,
        recovery.PR1684_CLEANER_RELEASE_RUN_ID, recovery.PR1688_CLEANER_RELEASE_RUN_ID,
        recovery.PR1687_CLEANER_RELEASE_RUN_ID,
    }
    assert recovery.recovery_case(run_id) is case
    assert recovery.recovery_case(run_id + 1) is recovery.RecoveryCase.STORAGE_TAIL
    raw = f'''python3 apps/github_release_runner.py run --workflow-run-id "{profile['gate_run_id']}" --output receipt.json
line 1282, in deploy_current_checkout
run_stage("readback",cleaner_precomplete_probe_command,allow_transport_reconciliation=False)
{{"status": "skipped_maintenance", "reason": "skipped_maintenance"}}
ConnectionRefusedError
subprocess.CalledProcessError: Command ['ssh', '{profile['operation_id']}', 'apps/search_cluster_cleaner_release_probe.py --phase before_complete --expected-sha {profile['merge_sha']}'] returned non-zero exit status 1.
'''.encode()
    deploy_line = b'1282'
    if bounded_listener:
        deploy_line = b'1286' if run_id in {46451169205, 46675851230, 46820628028, 47629450094, 47638073254, 48058501933, 48067919716} else b'1285'
        expected = {45429927905: {
            'pull_request': 1621, 'gate_run_id': 45425668063,
            'base_sha': '62ef453c55f2faddc86c0661960d350084b9fbfd',
            'head_sha': '7cca15e72938a5c98a12c7089f86c0984a432173',
            'merge_sha': '336345e6c9b08f6c2741523aa066f93c485a2f6e',
            'operation_id': 'release-v3-ef96969c1f11e80a3b8c784cbb1cc0e2',
        }, 45604611131: {
            'pull_request': 1628, 'gate_run_id': 45602270422,
            'base_sha': '31d1e0e45baff14083e55e7385d4911e024e3541',
            'head_sha': '3582976572c418919926946001628d008f359765',
            'merge_sha': 'c46787a111c5b26a4f6428695eed9eb03afe1222',
            'operation_id': 'release-v3-305323744b7ecac2ba7f77b192c06194',
        }, 45890843119: {
            'pull_request': 1639, 'gate_run_id': 45883256251,
            'base_sha': 'dfd82e9c7403df947857c1ce18910ad058afe0f2',
            'head_sha': '7547039024d7155be47857e835093577e6de204b',
            'merge_sha': 'fea41398877c6d9d0bf963c13c2a8b8482acc0ae',
            'operation_id': 'release-v3-2b2f73f250d0f7d85617893111ce9c19',
        }, 46451169205: {
            'pull_request': 1651, 'gate_run_id': 46428474303,
            'base_sha': '0bd977044e3283710aaeb404c54b9c9e6c17687b',
            'head_sha': '553cd90521a9727b5ff64fe914aa0ee6a5caa7fe',
            'merge_sha': 'ac0739edb953c82c9df244e2d44e97ca49cd5f81',
            'operation_id': 'release-v3-a8e6bf48873f9ba255cae8b0f09c0eca',
        }, 46675851230: {
            'pull_request': 1660, 'gate_run_id': 46671851291,
            'base_sha': 'e4d37dd5a2073fa315f009e3c82a4da73376438d',
            'head_sha': 'c9db6d07266e5f8de0ecd43a33d839560cee6a53',
            'merge_sha': '0670450e9db15b26c6902214905c47a9df8bced4',
            'operation_id': 'release-v3-0670d75d6026b9f2a5a0f03072bcb904',
        }, 46820628028: {
            'pull_request': 1662, 'gate_run_id': 46815111969,
            'base_sha': 'd50e11852bb7a638910ebb841e664c8ea8db564b',
            'head_sha': 'c3d9abed278062a400fdfe8180c5ae05ec8cf81b',
            'merge_sha': 'd5d0a4ad7d29aeef0a7e7591e261302fd3d0d6db',
            'operation_id': 'release-v3-0a7ba1ba642ade35595865412bad267e',
        }, 47629450094: {
            'pull_request': 1681, 'gate_run_id': 47346718307,
            'base_sha': 'e72e497e03b3c2186ccc1781531baf56b313d040',
            'head_sha': '53e10db4f7c75cb694c68529d0c6d0eca8844ac1',
            'merge_sha': 'dd285aae4b726afe89b26f82675230c9711a1b19',
            'operation_id': 'release-v3-3654850cde6de7b62156f85eb323c686',
        }, 47638073254: {
            'pull_request': 1684, 'gate_run_id': 47637108819,
            'base_sha': '42fff6ae967043a6f02fc8f5ebfa4dc550a2b816',
            'head_sha': '42605c8f63c2bf4643e458d4fa2a391dfd13fd84',
            'merge_sha': '0171cd278ac2cd11c13fd7aa05fe8a003b8d5cc2',
            'operation_id': 'release-v3-72a35521d040a53e88c1065f7b0ed18c',
        }, 48058501933: {
            'pull_request': 1688, 'gate_run_id': 48055727667,
            'base_sha': '79fad9f608793c35531f1885c42e6e74600bad48',
            'head_sha': '322ba53829c039e939bbfaad69ffb80787e0f6ea',
            'merge_sha': 'de7fcf3bfaabb3f0e4f1f7a41142805199b5c32b',
            'operation_id': 'release-v3-d50dd4ed81820052bc8174be66d4760e',
        }, 48067919716: {
            'pull_request': 1687, 'gate_run_id': 48060050288,
            'base_sha': 'daa8a8d6a3a152718c626766c974284bdc679203',
            'head_sha': '56c0a82eccc2bf5a7efebe86fd575a9ea395065a',
            'merge_sha': '0ed8b34fcfac09b071de1820cd9e01257cdc6e15',
            'operation_id': 'release-v3-792d9f8edfb35521a342cf8edb462f4c',
        }}
        assert profile == expected[run_id]
        command = 'python3 ci/github_release_runner.py run --workflow-run-id "$GATE_RUN_ID" --output "$RUNNER_TEMP/release-receipt.json"'
        group = f'##[group]Run {command}\n{command}\nshell: /usr/bin/bash -e {{0}}\nenv:\n  GATE_RUN_ID: {profile["gate_run_id"]}\n##[endgroup]\n'
        raw = group.encode() + raw.split(b'\n', 1)[1].replace(b'line 1282,', b'line ' + deploy_line + b',').replace(
            b'ConnectionRefusedError', b'line 30, in _listener_ready\nRuntimeError: cleaner listener not ready for before_complete')
    prove = lambda log, selected=run_id: recovery._prove_failed_stage(log, profile['gate_run_id'], 'One-shot deployed release', case=case, release_run_id=selected)
    assert prove(raw)['stage'] == 'cleaner-before-complete'
    for bad in (raw.replace(deploy_line, b'1281'), raw.replace(b'before_complete', b'after_complete'),
                raw.replace(b'skipped_maintenance', b'unknown'), raw.replace(b'exit status 1', b'exit status 255'),
                raw + b'subprocess.CalledProcessError: Command X returned non-zero exit status 1.',
                raw.replace(profile['merge_sha'].encode(), b'a' * 40),
                raw.replace(str(profile['gate_run_id']).encode(), b'1')):
        expect_reason('failed-stage-not-exact-cleaner-completion', lambda bad=bad: prove(bad))
    if bounded_listener:
        for bad in (raw.replace(b'line ' + deploy_line + b',', b'line 1282,'),
                    raw.replace(b'line 30, in _listener_ready', b'line 31, in _listener_ready'),
                    raw.replace(b'RuntimeError: cleaner listener not ready for before_complete', b'ConnectionRefusedError'),
                    raw.replace(b'ci/github_release_runner.py', b'apps/github_release_runner.py'),
                    raw.replace(b'##[endgroup]', f'  GATE_RUN_ID: {profile["gate_run_id"]}\n##[endgroup]'.encode()),
                    raw.replace(f'  GATE_RUN_ID: {profile["gate_run_id"]}'.encode(),
                                f'  GATE_RUN_ID: {profile["gate_run_id"] + 1}'.encode())):
            expect_reason('failed-stage-not-exact-cleaner-completion', lambda bad=bad: prove(bad))
    if deploy_line == b'1286':
        expect_reason('failed-stage-not-exact-cleaner-completion', lambda: prove(raw.replace(b'line 1286,', b'line 1285,')))
    expect_reason('failed-stage-not-root-storage-readback-exit3', lambda: prove(raw, run_id + 1))
    if run_id == recovery.PR1684_CLEANER_RELEASE_RUN_ID:
        assert 47638091640 not in recovery.CLEANER_PROFILES
        expect_reason('failed-stage-not-root-storage-readback-exit3', lambda: prove(raw, 47638091640))
    if run_id == recovery.PR1688_CLEANER_RELEASE_RUN_ID:
        # The earlier run for this same PR stopped before merge.
        assert 48054708868 not in recovery.CLEANER_PROFILES
        expect_reason('failed-stage-not-root-storage-readback-exit3', lambda: prove(raw, 48054708868))
    if run_id == recovery.PR1687_CLEANER_RELEASE_RUN_ID:
        expect_reason('failed-stage-not-exact-cleaner-completion', lambda: prove(raw, recovery.PR1688_CLEANER_RELEASE_RUN_ID))
    receipt = {'schema': recovery.release.RECEIPT_SCHEMA, 'state': 'blocked', 'reason': 'CalledProcessError',
               'release_kind': 'live_runtime', 'deployed_sha': None, **profile}
    recovery._validate_original_receipt(receipt, case=case, release_run_id=run_id)
    for key in profile:
        changed = {**receipt, key: (receipt[key] + 1 if isinstance(receipt[key], int) else 'a' * 40 if key.endswith('sha') else 'release-v3-other')}
        expect_reason('original-receipt-not-exact-cleaner-completion', lambda: recovery._validate_original_receipt(changed, case=case, release_run_id=run_id))
    from apps.registry_upload_http_entrypoint_hosted_runtime import load_hosted_runtime_target
    target = load_hosted_runtime_target(recovery.TARGET_FILE)
    built = recovery.build_stage_commands(target, profile['merge_sha'], 'a' * 64, 123, case=case, release_run_id=run_id)
    assert 'activation' not in built and 'normal_activation_tail' not in built
    assert '--phase before_complete' in built['cleaner_precomplete_probe'][-1]
    proof = {'status': 'skipped_maintenance', 'reason': 'skipped_maintenance'}
    for status, output, reason in ((1, '', 'existing-activation-readback-failed'),
            (0, '{}', 'existing-activation-not-skipped-maintenance'), (0, 'bad', 'existing-activation-readback-invalid')):
        with patch.object(recovery, '_run_stage', return_value=subprocess.CompletedProcess([], status, stdout=output)):
            expect_reason(reason, lambda: recovery.collect_completed_activation(['readback']))
    for cleaner_status in (0, 1):
        value = preview(); value['recovery_case'] = case.value; value['release_run_id'] = run_id
        value['existing_started_owner'] = {'owner': {'phase': 'mutation_started'}}
        value['activation_completion_proof'] = proof
        calls, originals = patch_apply(cleaner_status=cleaner_status)
        client = CommentsClient()
        try:
            with patch.object(recovery, 'collect_existing_started_owner', return_value=value['existing_started_owner']), \
                    patch.object(recovery, '_resume_started_deploy_protection', return_value=[]), \
                    patch.object(recovery, 'collect_completed_activation', return_value=proof) as readback:
                result = recovery.apply_recovery(client, value, FINGERPRINT, object())
                expect_reason('recovery-identity-already-claimed', lambda: recovery.apply_recovery(client, value, FINGERPRINT, object()))
            readback.assert_called_once_with(['activation-readback'])
        finally:
            restore_apply(originals)
        assert calls == ['root-readback', 'status', 'auth', 'cleaner-probe'] + ([] if cleaner_status else ['completion'])
        assert result['state'] == ('ambiguous' if cleaner_status else 'complete'), result
        assert 'activation' not in calls and 'restart' not in calls
    value = preview(); value['recovery_case'] = case.value; value['release_run_id'] = run_id
    with patch.object(recovery, 'build_stage_commands', return_value=commands()):
        expect_reason('cleaner-completion-started-owner-required', lambda: recovery.apply_recovery(CommentsClient(), value, FINGERPRINT, object()))


def test_storage_tail_precomplete_preserves_activation_and_blocks_completion() -> None:
    run_id = recovery.STORAGE_TAIL_PRECOMPLETE_RUN_ID
    profile = recovery.STORAGE_TAIL_PRECOMPLETE_PROFILE
    case = recovery.RecoveryCase.STORAGE_TAIL
    assert recovery.recovery_case(run_id) is case
    assert not recovery.cleaner_completion_case(case, run_id)
    assert not recovery.storage_tail_precomplete_case(case, run_id + 1)
    assert not recovery.storage_tail_precomplete_case(recovery.RecoveryCase.SQLITE_ACTIVATION, run_id)
    receipt = {'schema': recovery.release.RECEIPT_SCHEMA, 'state': 'blocked', 'reason': 'CalledProcessError',
               'release_kind': 'live_runtime', 'deployed_sha': None, **profile}
    recovery._validate_original_receipt(receipt, case=case, release_run_id=run_id)
    for key in profile:
        changed = {**receipt, key: (receipt[key] + 1 if isinstance(receipt[key], int)
                                  else 'a' * 40 if key.endswith('sha') else 'release-v3-other')}
        expect_reason('original-receipt-not-exact-storage-precomplete', lambda:
            recovery._validate_original_receipt(changed, case=case, release_run_id=run_id))
    raw = failure_log().replace(b'"77"', ('"' + str(profile['gate_run_id']) + '"').encode())
    prove = lambda log: recovery._prove_failed_stage(log, profile['gate_run_id'],
        'One-shot deployed release', case=case, release_run_id=run_id)
    assert prove(raw)['stage'] == 'root-storage-status-artifact-readback'
    expect_reason('failed-stage-not-root-storage-readback-exit3', lambda: prove(raw.replace(b'exit status 3', b'exit status 1')))
    expect_reason('failed-stage-not-definite-single-exit3', lambda:
        prove(raw + b'\nsubprocess.CalledProcessError: Command X returned non-zero exit status 255.'))

    from apps.registry_upload_http_entrypoint_hosted_runtime import load_hosted_runtime_target
    target = load_hosted_runtime_target(recovery.TARGET_FILE)
    built = recovery.build_stage_commands(target, profile['merge_sha'], 'a' * 64, 123, case=case, release_run_id=run_id)
    assert 'activation' in built and 'normal_activation_tail' not in built
    assert 'systemctl start wb-core-change-registry-activation@' + profile['merge_sha'] in built['activation'][-1]
    probe = built['cleaner_precomplete_probe'][-1]
    assert '--phase before_complete --expected-sha ' + profile['merge_sha'] in probe
    assert '--runtime-dir /opt/wb-core-runtime/state' in probe
    expect_reason('sqlite-activation-target-contract-invalid', lambda:
        recovery.build_stage_commands(target, M, 'a' * 64, 123, case=case, release_run_id=run_id))
    neighbor = recovery.build_stage_commands(target, M, 'a' * 64, 123, case=case, release_run_id=run_id + 1)
    assert 'cleaner_precomplete_probe' not in neighbor and 'activation' in neighbor

    value = preview()
    value.update(release_run_id=run_id, recovery_case=case.value)
    value['source'].update({k: v for k, v in profile.items() if k != 'operation_id'},
                           original_operation_id=profile['operation_id'])
    value['prestate']['runtime_sha'] = profile['merge_sha']
    value['prestate']['metadata']['commit'] = profile['merge_sha']
    owner = {'owner': {'phase': 'mutation_started', 'operation_id': profile['operation_id']},
             'quiet': True, 'controls': {}, 'units': {}}
    value['existing_started_owner'] = owner
    evidence = {'original_receipt': receipt, 'recovery_case': case.value,
                'failure': prove(raw), 'original_receipt_sha256': '3' * 64,
                'gate_plan': {'plan_sha256': '4' * 64}}
    with patch.object(recovery, 'collect_evidence', return_value=evidence), \
            patch.object(recovery, 'prove_repo_only_descendant', return_value=value['runner']), \
            patch.object(recovery, 'collect_prestate', return_value=value['prestate']), \
            patch.object(recovery, 'collect_existing_started_owner', return_value=owner):
        actual = recovery.build_preview(CommentsClient(), run_id, target)
    stages = actual['stages']
    assert stages[stages.index('change-registry-activation-exact-target') + 1:
                  stages.index('deployment-metadata-cas-complete') + 1] == [
                      'cleaner-before-complete-probe', 'deployment-metadata-cas-complete']
    assert actual['preview_fingerprint'] == recovery.preview_fingerprint(actual)
    changed = deepcopy(actual); changed['stages'].remove('cleaner-before-complete-probe')
    assert recovery.preview_fingerprint(changed) != actual['preview_fingerprint']
    assert 'restart' in actual['forbidden_stages']

    for cleaner_status in (0, 1):
        calls, originals = patch_apply(cleaner_status=cleaner_status, value=value)
        client = CommentsClient()
        try:
            with patch.object(recovery, 'collect_existing_started_owner', return_value=owner), \
                    patch.object(recovery, '_resume_started_deploy_protection', return_value=[]) as resume:
                result = recovery.apply_recovery(client, value, FINGERPRINT, object())
                resume.assert_called_once()
                expect_reason('recovery-identity-already-claimed', lambda:
                    recovery.apply_recovery(client, value, FINGERPRINT, object()))
        finally:
            restore_apply(originals)
        assert calls == ['root-readback', 'status', 'auth', 'activation', 'cleaner-probe'] + ([] if cleaner_status else ['completion'])
        assert result['state'] == ('ambiguous' if cleaner_status else 'complete'), result
        assert not any('restart' in call or 'install' in call or 'sync' in call for call in calls)
        if cleaner_status:
            assert result['reason'] == 'cleaner-before-complete-probe-failed-1'
            assert not any(recovery.RECEIPT_MARKER in body for body in client.values)


def backup_capacity_fixture():
    gib = 1024**3
    available = 60 * gib
    role = {'identity_ok': True, 'identity_error_fields': [], 'reserve_breached': False,
            'required_reserve_bytes': gib, 'available_bytes': available}
    roles = {name: deepcopy(role) for name in ('root', 'backup', 'generation', 'warehouse_backup')}
    roles['backup'].update(reserve_breached=True, required_reserve_bytes=-1,
                           reserve_mode='finance_next_replacement_plus_emergency')
    alert = {'code': 'storage_reserve_breach', 'severity': 'critical', 'role': 'backup',
             'available_bytes': available, 'required_reserve_bytes': -1,
             'reserve_error': "Finance backup reserve evidence is not healthy: status=degraded, blockers=['last scheduled backup attempt failed']"}
    payload = {
        'health': {'last_failure': deepcopy(recovery.BACKUP_CAPACITY_FAILURE), 'status': 'degraded',
                   'blockers': ['last scheduled backup attempt failed'], 'next_replacement_capacity': True,
                   'retained_backup_id': 'finance-backup-8d7d8182cf84e0178e34', 'retained_count': 1,
                   'age_seconds': 593000, 'rpo_seconds': 604800, 'canonical_source_bytes': 36*gib,
                   'next_replacement_required_bytes': 44*gib + 65*1024**2, 'available_bytes': available,
                   'canonical_source_manifest_sha256': 'sha256:'+'a'*64},
        'storage': {'status': 'normal', 'safe_for_discretionary_root_writes': True,
                    'unregistered_large_root_files': [], 'policy_sha256': 'sha256:'+'b'*64,
                    'alerts': [alert], 'storage_registry': {'roles': roles, 'alerts': [deepcopy(alert)],
                    'ok': False, 'current_root_producer_violations': [], 'unregistered_destination_violations': []}},
        'pending_transactions': [], 'emergency_reserve_bytes': 4*gib,
    }
    identities = {}
    for name in ('policy', 'selector', 'intent'):
        unsigned = {'fixture': name}
        fingerprint = 'sha256:' + recovery.digest(recovery.canonical_bytes(unsigned))
        payload[name] = dict(unsigned, fingerprint=fingerprint)
        identities[name] = fingerprint
    return payload, identities


def test_exact_backup_capacity_guards():
    payload, identities = backup_capacity_fixture()
    with patch.object(recovery, 'BACKUP_CAPACITY_IDENTITIES', identities):
        proof = recovery.validate_backup_capacity_proof(payload)
        assert proof['health_status'] == 'degraded' and proof['margin_bytes'] > 0
        mutations = [
            ('failure-not-exact', lambda p: p['health']['last_failure'].update(error='different failure')),
            ('health-blockers', lambda p: p['health']['blockers'].append('bad restore')),
            ('identity-drift', lambda p: p['policy'].update(fixture='tampered')),
            ('insufficient-reserve', lambda p: p['health'].update(available_bytes=proof['required_reserve_bytes']-1)),
            ('rpo-expired', lambda p: p['health'].update(age_seconds=604800)),
            ('pending-transaction', lambda p: p.update(pending_transactions=['copying.json'])),
            ('other-alerts', lambda p: p['storage']['alerts'].append({'code': 'foreign'})),
            ('filesystem-identity', lambda p: p['storage']['storage_registry']['roles']['backup'].update(identity_ok=False)),
            ('other-reserve', lambda p: p['storage']['storage_registry']['roles']['generation'].update(reserve_breached=True)),
            ('capacity-basis', lambda p: p['health'].update(next_replacement_required_bytes=1)),
        ]
        for reason, mutate in mutations:
            bad = deepcopy(payload); mutate(bad)
            expect_reason('backup-capacity-'+reason, lambda: recovery.validate_backup_capacity_proof(bad))
    source = dict(pull_request=1527, merge_sha=recovery.BACKUP_CAPACITY_MERGE_SHA,
                  original_operation_id=recovery.BACKUP_CAPACITY_OWNER)
    target = SimpleNamespace(target_id='wb_core_eu_hosted_runtime_active', target_dir='/opt/wb-core-runtime/app')
    with patch.object(recovery, '_run_remote_json', side_effect=AssertionError('must not connect')):
        expect_reason('backup-capacity-release-not-exact', lambda: recovery.collect_backup_capacity_proof(target, source, 1))
        bad = dict(source, merge_sha=M)
        expect_reason('backup-capacity-release-not-exact', lambda: recovery.collect_backup_capacity_proof(target, bad, recovery.BACKUP_CAPACITY_RELEASE_RUN_ID))
    value = preview(); value['backup_capacity_proof'] = proof
    with patch.object(recovery, 'collect_backup_capacity_proof', return_value=dict(proof, source_manifest_sha256='drift')):
        expect_reason('backup-capacity-proof-drift', lambda: recovery.recheck_backup_capacity_proof(target, value))
    assert not recovery.backup_capacity_case(recovery.RecoveryCase.STORAGE_TAIL, 1)
    assert not recovery.backup_capacity_case(recovery.RecoveryCase.PREDEPENDENCY_STORAGE, recovery.BACKUP_CAPACITY_RELEASE_RUN_ID)


def test_backup_capacity_tail_rechecks(*, fail_at=0):
    value = preview(); value['release_run_id'] = recovery.BACKUP_CAPACITY_RELEASE_RUN_ID
    value['existing_started_owner'] = {'owner': 'exact'}
    calls, originals = patch_apply()
    checks = []
    def recheck(*args):
        checks.append(len(checks)+1)
        if fail_at == checks[-1]:
            raise recovery.RecoveryError('backup-capacity-insufficient-reserve')
        return {'stage': 'exact-historical-backup-capacity-readback'}
    try:
        with patch.object(recovery, 'collect_existing_started_owner', return_value=value['existing_started_owner']), \
                patch.object(recovery, '_resume_started_deploy_protection', return_value=[]), \
                patch.object(recovery, 'recheck_backup_capacity_proof', side_effect=recheck):
            result = recovery.apply_recovery(CommentsClient(), value, FINGERPRINT, object())
    finally:
        restore_apply(originals)
    assert 'root-readback' not in calls and 'restart' not in calls
    if fail_at:
        assert result['state'] == 'ambiguous' and 'completion' not in calls
        if fail_at == 2:
            assert 'activation' not in calls
    else:
        assert result['state'] == 'complete' and len(checks) == 3
        assert calls == ['status', 'auth', 'activation', 'cleaner-probe', 'completion']


def buyer_chrome_log() -> bytes:
    return b'''##[group]Run python3 ci/github_release_runner.py run --workflow-run-id "$GATE_RUN_ID" --output "$RUNNER_TEMP/release-receipt.json"
python3 ci/github_release_runner.py run --workflow-run-id "$GATE_RUN_ID" --output "$RUNNER_TEMP/release-receipt.json"
shell: /usr/bin/bash -e {0}
env:
  GATE_RUN_ID: 41814633119
##[endgroup]
line 1239, in deploy_current_checkout
run_stage("dependencies", buyer_chrome_install_command)
line 149, in install
raise RuntimeError("root storage reserve would be breached")
RuntimeError: root storage reserve would be breached
subprocess.CalledProcessError: Command ['ssh', 'python3 apps/wb_buyer_chrome_runtime.py'] returned non-zero exit status 1.
'''


def test_buyer_chrome_exact_initial_reserve() -> None:
    run = recovery.BUYER_CHROME_RELEASE_RUN_ID
    case = recovery.RecoveryCase.BUYER_CHROME_RESERVE
    profile = recovery.BUYER_CHROME_PROFILE['receipt']
    assert recovery.recovery_case(run) is case
    prove = lambda raw, run_id=run: recovery._prove_failed_stage(raw, profile['gate_run_id'], 'release', case=case, release_run_id=run_id)
    raw = buyer_chrome_log()
    assert prove(raw)['stage'] == 'buyer-chrome-initial-reserve-before-mutation'
    for bad in (
        raw.replace(b'1239', b'1240'), raw.replace(b'149', b'175'),
        raw.replace(b'initial-reserve', b'other'),
        raw.replace(b'41814633119', b'1'),
        raw.replace(b'exit status 1.', b'exit status 255.'),
        raw.replace(b'root storage reserve would be breached', b'root storage reserve changed before copy'),
        raw + raw, raw + b'run_stage("restart", restart_command)',
    ):
        if bad != raw:
            expect_reason('failed-stage-not-exact-buyer-chrome-initial-reserve', lambda bad=bad: prove(bad))
    expect_reason('buyer-chrome-release-not-reviewed', lambda: prove(raw, run + 1))
    expect_reason('failed-stage-not-root-storage-readback-exit3', lambda: recovery._prove_failed_stage(raw, profile['gate_run_id'], 'release'))
    receipt = {**profile, 'schema': recovery.release.RECEIPT_SCHEMA, 'state': 'blocked', 'reason': 'CalledProcessError', 'release_kind': 'live_runtime', 'deployed_sha': None}
    assert recovery._validate_original_receipt(receipt, case=case, release_run_id=run)['operation_id'] == profile['operation_id']
    for key, value in profile.items():
        wrong = value + 1 if isinstance(value, int) else 'release-v3-wrong' if key == 'operation_id' else M
        expect_reason('original-receipt-not-exact-predependency-storage', lambda key=key, wrong=wrong: recovery._validate_original_receipt({**receipt, key: wrong}, case=case, release_run_id=run))
    expect_reason('buyer-chrome-receipt-case-mismatch', lambda: recovery._validate_original_receipt(receipt, case=recovery.RecoveryCase.PREDEPENDENCY_STORAGE, release_run_id=run))


def test_buyer_chrome_native_reserve_and_unchanged_closure() -> None:
    namespace = {}
    source = recovery._buyer_chrome_native_validator_source()
    exec(source, namespace)
    reserve = namespace['require_buyer_chrome_reserve']
    policy = {'thresholds_bytes': {'normal_available': 25 * 1024**3}}
    assert reserve(policy, SimpleNamespace(f_bavail=25 * 1024**3, f_frsize=1)) == 25 * 1024**3
    for available, threshold in ((25 * 1024**3 - 1, 25 * 1024**3), (30 * 1024**3, 16 * 1024**3)):
        try:
            reserve({'thresholds_bytes': {'normal_available': threshold}}, SimpleNamespace(f_bavail=available, f_frsize=1))
        except RuntimeError as exc:
            assert str(exc) == 'buyer-chrome-normal-root-reserve-unavailable'
        else:
            raise AssertionError('native root reserve was bypassed')
    assert all(forbidden not in source for forbidden in ('mkdir(', 'chmod(', 'chown(', '.unlink(', '.replace(', "'--extract'", 'ensure_runtime(', 'install()'))
    assert "archive.extractfile(member)" in source and "runtime-file-checksum-invalid" in source
    assert "private-runner-active" in source and "private-directory-invalid" in source
    profile = recovery.BUYER_CHROME_PROFILE
    merge = profile['receipt']['merge_sha']
    deploy = ['# source'] * 1263
    deploy[1230] = 'run_stage("root-storage-status", root_storage_commands["status"])'
    deploy[1231] = 'run_stage("dependencies", seller_recovery_os_dependencies_command)'
    deploy[1238] = 'run_stage("dependencies", buyer_chrome_install_command)'
    deploy[1262] = deploy[1230]
    chrome = (ROOT / 'apps/wb_buyer_chrome_runtime.py').read_text()
    changed = ['packages/application/change_registry.py']
    def git(args, **kwargs):
        if args[0] == 'diff': return _completed(args, stdout='\n'.join(changed))
        if args[0] == 'show': return _completed(args, stdout=chrome if args[-1].endswith('apps/wb_buyer_chrome_runtime.py') else '\n'.join(deploy))
        if args[0] == 'ls-tree': return _completed(args)
        if args[0] == 'rev-parse': return _completed(args, stdout='1' * 40)
        raise AssertionError(args)
    with patch.object(recovery, '_git', side_effect=git):
        result = recovery._predependency_diff_proof(recovery.BUYER_CHROME_RELEASE_RUN_ID)
        assert result['previous_deployed_sha'] == profile['previous_receipt']['deployed_sha']
        changed[:] = ['apps/wb_buyer_chrome_runtime.py']
        expect_reason('predependency-dependency-or-deploy-contract-changed', lambda: recovery._predependency_diff_proof(recovery.BUYER_CHROME_RELEASE_RUN_ID))
        changed[:] = ['packages/application/change_registry.py']
        from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
        target = hosted.load_hosted_runtime_target(recovery.TARGET_FILE)
        script = recovery._predependency_live_contract_script(target, merge=merge)
        ast.parse(script)
        assert 'verify_installed_buyer_chrome' in script
        commands = recovery.build_stage_commands(target, merge, 'f' * 64, 42, case=recovery.RecoveryCase.BUYER_CHROME_RESERVE, release_run_id=recovery.BUYER_CHROME_RELEASE_RUN_ID)
        assert 'buyer_root_reserve' in commands
        assert 'npm ci --omit=dev --ignore-scripts --no-audit --no-fund' in commands['npm_dependencies'][-1]
        forbidden = ('wb_buyer_chrome_runtime.py', 'apt-get', 'pip install', 'rsync', 'chown')
        assert all(item not in str(commands) for item in forbidden)
        deploy[1238] = 'pass'
        expect_reason('buyer-chrome-exact-source-phase-invalid', lambda: recovery._predependency_diff_proof(recovery.BUYER_CHROME_RELEASE_RUN_ID))


def legacy_tail_regressions() -> None:
    test_storage_tail_precomplete_preserves_activation_and_blocks_completion()
    test_buyer_chrome_exact_initial_reserve()
    test_buyer_chrome_native_reserve_and_unchanged_closure()
    test_predependency_previous_success_receipt(recovery.BUYER_CHROME_RELEASE_RUN_ID)
    test_predependency_npm_once_then_tail(buyer=True)
    test_predependency_npm_once_then_tail(buyer=True, already_installed=True)
    test_predependency_npm_once_then_tail(buyer=True, fail=True)
    test_predependency_npm_once_then_tail(buyer=True, drift=True)
    test_predependency_npm_once_then_tail(buyer=True, reserve_fail=True)
    test_predependency_npm_once_then_tail(buyer=True, foreign_owner=True)
    test_exact_backup_capacity_guards()
    test_backup_capacity_tail_rechecks()
    test_backup_capacity_tail_rechecks(fail_at=2)
    test_backup_capacity_tail_rechecks(fail_at=3)
    for run_id in recovery.CLEANER_PROFILES:
        if run_id == recovery.PR1692_RUN:
            from ci.pr1692_completion_smoke import run_tests
            run_tests()
        else:
            test_cleaner_completion_exact_evidence_and_no_replay(run_id)
    test_manual_release_full_evidence_chain()
    test_predependency_exact_source_and_dependency_proofs()
    test_pr1512_predependency_profile_and_unit_transition()
    test_pr1512_real_step_variable_gate_binding()
    test_predependency_previous_success_receipt()
    test_predependency_previous_success_receipt(41205730174)
    test_predependency_npm_once_then_tail()
    test_predependency_npm_once_then_tail(already_installed=True)
    test_predependency_npm_once_then_tail(fail=True)
    test_predependency_npm_once_then_tail(drift=True)
    test_predependency_npm_once_then_tail(unit_transition=True)
    test_predependency_npm_once_then_tail(unit_transition=True,wrong_unit=True)
    test_failure_evidence()
    test_every_intervening_commit_is_repo_only()
    test_empty_intervening_commit_is_rejected()
    test_exact_target_requires_no_intervening_diff()
    test_exact_tail_and_completion()
    test_activation_failure_never_completes()
    test_target_drift_halts_before_mutation()
    test_existing_claim_is_readback_only()
    test_registry_precheck_existing_claim_and_receipt_are_readback_only()
    test_finance_pilot_prestate_contract()
    test_selective_b9_contract()
    test_registry_precheck_contract_is_log_bound()
    test_worker_health_precheck_is_log_bound_and_normal_tail()
    test_normal_tail_apply_and_claim_replay()
    test_bounded_status_readback_retries_only_read()
    test_safe_remote_failure_diagnostics()
    test_sqlite_activation_exact_log_and_receipt()
    for run_id in recovery.SQLITE_ACTIVATION_PROFILES:
        test_sqlite_activation_remote_rollback_proof(run_id)
    test_sqlite_activation_preview_requires_fresh_absence_proof()
    test_sqlite_activation_probe_blocks_metadata_cas_and_replay()
    for run_id in recovery.SQLITE_ACTIVATION_PROFILES:
        test_sqlite_activation_exact_tail_success_and_ssh_ambiguity(run_id)
    test_sqlite_activation_proof_drift_and_existing_claim_are_readback_only()
    print("post_merge_release_recovery_smoke: ok")


def main() -> None:
    subprocess.run([sys.executable, str(ROOT / "ci/pr1697_completion_smoke.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1699_completion_smoke.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1716_completion_smoke.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1719_completion_smoke.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1722_completion_smoke.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1724_completion_smoke.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1725_completion_smoke.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1730_completion_smoke.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1726_completion_smoke.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1733_completion_smoke.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1746_completion_smoke.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1748_completion_smoke.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1751_completion_smoke.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1779_completion_smoke.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1779_completion_smoke.py"), "--pr1804"], cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "ci/pr1701_secondary_recovery_smoke.py")], cwd=ROOT, check=True)
    test_existing_started_owner_real_state()
    test_existing_started_owner_apply_binding()
    test_existing_started_owner_full_native_tail()
    test_existing_started_owner_full_native_tail(cleaner=True)
    # These existing fixtures represent pre-protection runtimes and intentionally
    # use opaque object() targets/one-word stage commands. Owner phase, guarded
    # command and completion failures have separate real-state coverage in the
    # base-owned hosted_runtime_deploy_barrier_protection_smoke.
    with patch.object(recovery, '_claim_deploy_protection', return_value=[]), \
            patch.object(recovery, '_protect_deploy_command', side_effect=lambda _target, _source, command: command), \
            patch.object(recovery, '_finish_deploy_protection', return_value={'status': 'legacy_profile'}):
        legacy_tail_regressions()


if __name__ == "__main__":
    main()
