#!/usr/bin/env python3
"""Offline admission and workflow checks for releasing an unchanged Draft Gate."""

import json
import os
import re
import subprocess
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apps import github_release_runner as runner
from apps.github_release_runner_smoke import plan


def admission_checks() -> None:
    """A previously passed Draft Gate may release only unchanged, ready code."""
    checked = plan()
    gate = dict(id=10, name=runner.WORKFLOW_NAME, path=runner.WORKFLOW_PATH,
                event="pull_request", run_attempt=1, status="completed", conclusion="success",
                head_sha=checked["head_sha"], pull_requests=[{"number": 7}])
    ready = dict(state="open", draft=False, mergeable=True,
                 head={"sha": checked["head_sha"], "repo": {"full_name": runner.REPOSITORY}},
                 base={"sha": checked["base_sha"], "ref": "main",
                       "repo": {"full_name": runner.REPOSITORY}})
    jobs = {"jobs": [dict(name=name, status="completed", conclusion="success")
                     for name in ("Core", "Plan", "Checks", "pr-gate")]}

    class Client:
        repository = runner.REPOSITORY

        def get(self, path):
            if path == "/pulls/7":
                return self.pr
            if path == "/actions/runs/10/jobs?filter=latest&per_page=100":
                return self.jobs
            raise AssertionError("Unexpected request: " + path)

    client = Client()
    client.pr, client.jobs = deepcopy(ready), deepcopy(jobs)
    with patch.object(runner, "collect_plan", return_value=(gate, checked)), \
            patch.object(runner, "trusted_main_sha", return_value=checked["base_sha"]), \
            patch.object(runner, "recompute_plan", return_value=checked):
        client.pr["draft"] = True
        try:
            runner.admit(client, 10)
        except runner.RunnerError as exc:
            assert "pr-not-ready" in exc.reason
        else:
            raise AssertionError("Draft PR admitted")
        with tempfile.TemporaryDirectory() as directory:
            for event in ("workflow_run", "workflow_dispatch"):
                output = Path(directory) / event
                with patch.object(runner, "GitHub", return_value=client), \
                        patch.dict(os.environ, {"GITHUB_TOKEN": "offline-token", "GITHUB_EVENT_NAME": event}), \
                        patch.object(runner, "run") as release, \
                        patch.object(sys, "argv", ["runner", "route", "--workflow-run-id", "10",
                                                  "--github-output", str(output)]):
                    try:
                        assert runner.main() == 0
                    except runner.RunnerError as exc:
                        assert event == "workflow_dispatch" and "pr-not-ready" in exc.reason
                        assert not output.exists()
                    else:
                        assert event == "workflow_run"
                        assert dict(line.split("=", 1) for line in output.read_text().splitlines()) == {
                            "release_kind": "skipped", "deploy_required": "skipped"}
                    release.assert_not_called()
        client.pr["draft"] = False
        assert runner.admit(client, 10)[2:] == (7, checked["base_sha"], checked["head_sha"])
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "outputs"
            with patch.object(runner, "GitHub", return_value=client), \
                    patch.dict(os.environ, {"GITHUB_TOKEN": "offline-token"}), \
                    patch.object(sys, "argv", ["runner", "route", "--workflow-run-id", "10",
                                              "--github-output", str(output)]):
                assert runner.main() == 0
            assert dict(line.split("=", 1) for line in output.read_text().splitlines()) == {
                "release_kind": "repo_only", "deploy_required": "false"}

    # Exercise run() and the real deploy_exact() under a dispatch event. Only
    # GitHub writes, checkout and remote transports are replaced with fixtures.
    from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
    runtime_plan = deepcopy(checked)
    runtime_plan["release_kind"] = "live_runtime"
    runtime_plan.pop("plan_sha256")
    runtime_plan["plan_sha256"] = runner.sha256(runner.canonical_bytes(runtime_plan))
    merge_sha = "4" * 40
    operation = runner.operation_id(10, 7, checked["base_sha"], checked["head_sha"],
                                    runtime_plan["plan_sha256"])
    client.pr, client.jobs = deepcopy(ready), deepcopy(jobs)
    transports = []

    def fake_transport(command, **kwargs):
        transports.append(command)
        if command[1:] == ["apps/registry_upload_http_entrypoint_hosted_runtime.py", "deploy"]:
            env = kwargs["env"]
            assert env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
            assert env["WB_CORE_RELEASE_OPERATION_ID"] == operation
            assert env["WB_CORE_RELEASE_PR"] == "7"
            assert env["WB_CORE_RELEASE_HEAD"] == checked["head_sha"]
            # The adapter receives explicit identity; it must never need the
            # legacy bootstrap's native workflow_run event JSON.
            with patch.dict(os.environ, env):
                assert hosted.resolve_deploy_operation(merge_sha) == operation
        return subprocess.CompletedProcess(command, 0)

    with tempfile.TemporaryDirectory() as directory, \
            patch.dict(os.environ, {"GITHUB_EVENT_NAME": "workflow_dispatch",
                                    "GITHUB_EVENT_PATH": str(Path(directory) / "missing-event.json")}), \
            patch.object(runner, "collect_plan", return_value=(gate, runtime_plan)), \
            patch.object(runner, "recompute_plan", return_value=runtime_plan), \
            patch.object(runner, "trusted_main_sha", side_effect=[checked["base_sha"], merge_sha]), \
            patch.object(runner, "merge_exact", return_value=merge_sha) as merge, \
            patch.object(runner, "checkout_merge") as checkout, \
            patch.object(runner, "prepare_deploy_ownership") as ownership, \
            patch.object(runner, "configure_ssh"), \
            patch.object(runner, "runtime_readback") as readback, \
            patch.object(runner.subprocess, "run", side_effect=fake_transport), \
            patch.object(runner, "bootstrap_deploy_operation", side_effect=AssertionError("legacy bootstrap used")), \
            patch.object(runner, "publish") as publish:
        output = Path(directory) / "receipt.json"
        result = runner.run(client, 10, output)
        assert result["state"] == "done", result
        assert result["merge_sha"] == result["deployed_sha"] == merge_sha
        assert result["operation_id"] == operation
        assert json.loads(output.read_text()) == result
        merge.assert_called_once_with(client, 7, checked["base_sha"], checked["head_sha"])
        checkout.assert_called_once_with(merge_sha)
        ownership.assert_called_once_with(operation)
        assert readback.call_count == 1 and readback.call_args.args[1] == merge_sha
        publish.assert_called_once_with(client, result)
        assert len(transports) == 2  # adapter deploy, then owner finish

    for case, reason in (("failed", "workflow-not-successful"),
                         ("head", "workflow-head-mismatch"),
                         ("base", "base-main-drift"),
                         ("plan", "plan-binding-invalid"),
                         ("jobs", "gate-jobs-invalid"),
                         ("closed", "pr-not-ready"),
                         ("recompute", "plan-recomputation-mismatch")):
        current_gate, current_plan = deepcopy(gate), deepcopy(checked)
        client.pr, client.jobs = deepcopy(ready), deepcopy(jobs)
        recomputed = deepcopy(checked)
        if case == "failed":
            current_gate["conclusion"] = "failure"
        elif case == "head":
            client.pr["head"]["sha"] = "5" * 40
        elif case == "base":
            client.pr["base"]["sha"] = "6" * 40
        elif case == "plan":
            current_plan["pull_request"] = 8
        elif case == "jobs":
            client.jobs["jobs"][0]["conclusion"] = "failure"
        elif case == "closed":
            client.pr["state"] = "closed"
        elif case == "recompute":
            recomputed["commands"] = [["python3", "other-check.py"]]
        with patch.object(runner, "collect_plan", return_value=(current_gate, current_plan)), \
                patch.object(runner, "trusted_main_sha", return_value=checked["base_sha"]), \
                patch.object(runner, "recompute_plan", return_value=recomputed), \
                patch.object(runner, "merge_exact") as merge, \
                patch.object(runner, "prepare_deploy_ownership") as ownership, \
                patch.object(runner, "deploy_exact") as deploy, \
                patch.object(runner, "publish") as publish:
            try:
                runner.run(client, 10, Path("unused-receipt.json"))
            except runner.RunnerError as exc:
                assert reason in exc.reason, (case, exc.reason)
            else:
                raise AssertionError(case + " evidence admitted")
            for action in (merge, ownership, deploy, publish):
                action.assert_not_called()


def request_1811_checks(workflow, manual):
    """Only the owner creating a precise ref at this single main may request the existing job."""
    branches = ['codex/wbc0332-1811-main-preview', 'codex/wbc0332-1811-main-apply-*']
    assert manual['true'] == {'push': {'branches': branches}} and manual['permissions'] == {}
    assert workflow['true']['workflow_run'] == dict(workflows=[manual['name']], types=['completed'], branches=branches)
    assert set(workflow['true']) == {'workflow_run', 'workflow_dispatch'}
    assert set(manual['jobs']) == {'request'} and set(manual['jobs']['request']) == {'runs-on', 'timeout-minutes', 'steps'}
    step, = manual['jobs']['request']['steps']
    assert set(step) == {'name', 'env', 'run'} and step['run'] == 'test "$ALLOWED" = true'
    condition = step['env']['ALLOWED'][3:-2].strip()
    req, recover = (workflow['jobs'][k] for k in ('request_1811', 'recover'))
    assert 'environment' not in req and req['permissions'] == {'contents': 'read'}
    assert recover['environment'] == 'production' and recover['needs'] == 'request_1811'
    assert recover['concurrency'] == {'group': 'wb-core-production-release', 'cancel-in-progress': False}
    assert workflow['permissions'] == {'actions': 'read', 'contents': 'read', 'issues': 'write', 'pull-requests': 'write'}
    for job in (req, recover):
        checkout = job['steps'][0]['with']
        assert checkout['ref'] == 'main' and checkout['persist-credentials'] is False
    def allowed(predicate, **ctx):
        condition = predicate.replace('&&', ' and ').replace('||', ' or ').replace('!cancelled()', 'not cancelled')
        return eval('(' + condition + ')', {'__builtins__': {}}, {'true': True, 'false': False, **ctx})
    event = dict(created=True, deleted=False, forced=False)
    actor = dict(repository='orenvlad-ai/wb-core', repository_id='1201929580', actor='orenvlad-ai',
                 triggering_actor='orenvlad-ai', actor_id='237411244', event_name='push', run_attempt='1',
                 event=SimpleNamespace(**event))
    assert allowed(condition, github=SimpleNamespace(**actor))
    for key in actor.keys() - {'event'}:
        assert not allowed(condition, github=SimpleNamespace(**dict(actor, **{key: 'other'})))
    for key in event:
        other = SimpleNamespace(**dict(event, **{key: not event[key]}))
        assert not allowed(condition, github=SimpleNamespace(**dict(actor, event=other)))
    run = dict(event='push', conclusion='success', path='.github/workflows/request-1811.yml', run_attempt=1,
               actor=SimpleNamespace(id=237411244), head_repository=SimpleNamespace(id=1201929580), head_sha='main')
    actor.update(event_name='workflow_run', ref='refs/heads/main', sha='main',
                 event=SimpleNamespace(workflow_run=SimpleNamespace(**run)))
    assert allowed(req['if'], github=SimpleNamespace(**actor))
    for key in actor.keys() - {'event'}:
        assert not allowed(req['if'], github=SimpleNamespace(**dict(actor, **{key: 'other'})))
    for key in run:
        v = SimpleNamespace(id=0) if key in {'actor', 'head_repository'} else 'other'
        other = SimpleNamespace(workflow_run=SimpleNamespace(**dict(run, **{key: v})))
        assert not allowed(req['if'], github=SimpleNamespace(**dict(actor, event=other)))
    assert req['steps'][1]['env'] == {'REQUEST_BRANCH': '${{ github.event.workflow_run.head_branch }}'}
    for name in ('workflow_dispatch', 'workflow_run', 'push', 'pull_request'):
        for result in ('skipped', 'success', 'failure', 'cancelled'):
            for cancelled in (True, False):
                needs = SimpleNamespace(request_1811=SimpleNamespace(result=result))
                gh = dict(actor, event_name=name)
                ok = allowed(recover['if'], github=SimpleNamespace(**gh), needs=needs, cancelled=cancelled)
                assert ok == (not cancelled and (name, result) in {('workflow_dispatch', 'skipped'), ('workflow_run', 'success')})
                for variant in (dict(gh, run_attempt='2'), dict(gh, triggering_actor='other'), dict(gh, ref='other')):
                    retry = allowed(recover['if'], github=SimpleNamespace(**variant), needs=needs, cancelled=cancelled)
                    assert retry == (ok and name == 'workflow_dispatch')
    check = recover['steps'][1]
    assert check['if'] == "github.event_name == 'workflow_run'" and check['run'] == 'test "$GITHUB_SHA" = "$(git rev-parse HEAD)"'
    binding = next(s['env'] for s in recover['steps'] if 'RECOVERY_MODE' in s.get('env', {}))
    assert binding['RELEASE_RUN_ID'] == "${{ github.event_name == 'workflow_run' && '53211290872' || inputs.release_run_id }}"
    assert binding['RECOVERY_MODE'] == '${{ needs.request_1811.outputs.mode || inputs.mode }}'
    assert binding['PREVIEW_FINGERPRINT'] == '${{ needs.request_1811.outputs.fingerprint || inputs.preview_fingerprint }}'
    fp = '1c' * 32
    stub = 'git() { if [ "$1" = rev-parse ]; then echo main; else echo "$PARENT"; fi; }\n'
    parent = '8d773b1b046a5a18af7a2a6b19b7b45f9340fe20'
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / 'outputs'
        for suffix, sha, base, want in [
            ('preview', 'main', parent, 'mode=preview\n'),
            ('apply-' + fp, 'main', parent, 'mode=apply\nfingerprint=' + fp + '\n'),
            ('preview', 'old', parent, ''), ('apply-' + fp, 'main', 'other', ''),
            *[(s, 'main', parent, '') for s in ('apply-', 'apply-' + fp[1:], 'apply-' + fp + '0',
                'apply-' + fp.upper(), 'apply-' + fp + '\nmode=preview', 'apply-$(echo 1)', 'preview-more')],
        ]:
            output.write_text('')
            r = subprocess.run(['bash', '-c', stub + req['steps'][1]['run']], env=dict(os.environ,
                REQUEST_BRANCH='codex/wbc0332-1811-main-' + suffix, GITHUB_OUTPUT=str(output),
                PARENT=base, GITHUB_SHA=sha), capture_output=True)
            assert (r.returncode == 0) == bool(want) and output.read_text() == want, suffix


def workflow_checks() -> None:
    # Ruby is already required by PR Gate's workflow syntax check.
    paths = [".github/workflows/pr-gate.yml", ".github/workflows/release-runner.yml"]
    source = 'require "yaml"; require "json"; puts JSON.generate(ARGV.map { |p| YAML.safe_load(File.read(p), aliases: true) })'
    paths += [".github/workflows/production-apply.yml", ".github/workflows/release-recovery.yml"]
    paths.append(".github/workflows/request-1811.yml")
    workflows = json.loads(subprocess.check_output(["ruby", "-e", source, *paths], cwd=ROOT, text=True))
    for path, workflow in zip(paths, workflows):
        for job in workflow["jobs"].values():
            for step in job.get("steps", []):
                action = step.get("uses")
                if action and not action.startswith("./"):
                    assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", action), (path, action)
    gate, release = workflows[:2]
    request_1811_checks(workflows[3], workflows[4])
    assert release["jobs"]["route"]["permissions"] == {
        "actions": "read", "contents": "read", "pull-requests": "read"}
    jobs = gate["jobs"]
    assert set(jobs) == {"plan", "core", "checks", "gate"}
    assert [jobs[k]["name"] for k in ("plan","core","checks","gate")] == ["Plan","Core","Checks","pr-gate"]
    assert gate["concurrency"]["cancel-in-progress"] is True
    assert "github.workflow" in gate["concurrency"]["group"]
    assert "github.event.pull_request.number" in gate["concurrency"]["group"]
    assert jobs["gate"]["if"] == "always()" and set(jobs["gate"]["needs"]) == {"plan", "core", "checks"}
    for role in ("core", "checks"):
        worker = jobs[role]
        assert worker["needs"] == "plan" and worker["runs-on"] == "ubuntu-24.04"
        assert worker["timeout-minutes"] == 150 and worker["env"]["LANE"] == role
        assert "needs.plan.outputs." + role in worker["env"]["EXPECTED"]
        step = next(s for s in worker["steps"] if s.get("id") == "worker")
        assert "if" not in step and "--expected-proof" in step["run"]
        assert "--lane" in step["run"] and "--mode" in step["run"]
        assert "steps.worker.outputs.proof" in worker["outputs"]["proof"]
        assert worker["steps"][0]["with"]["ref"] == "${{ needs.plan.outputs.base }}"
    final = jobs["gate"]["steps"][-1]
    assert "trusted-base/ci/check_gate.py" in final["run"]
    for role in ("core","checks"):
        assert final["env"][role.upper()+"_STATUS"] == "${{ needs." + role + ".result }}"
        assert final["env"][role.upper()+"_PROOF"] == "${{ needs." + role + ".outputs.proof }}"
        assert final["env"][role.upper()+"_EXPECTED"] == "${{ needs.plan.outputs." + role + " }}"
    assert "ready_for_review" not in gate["true"]["pull_request"]["types"]
    assert release["true"]["workflow_run"]["types"] == ["completed"]
    assert release["true"]["workflow_dispatch"]["inputs"]["workflow_run_id"]["required"] is True
    condition = release["jobs"]["route"]["if"].replace("&&", " and ").replace("||", " or ")
    for event, ref, conclusion, origin, expected in (
        ("workflow_dispatch", "refs/heads/main", "", "", True),
        ("workflow_dispatch", "refs/heads/candidate", "", "", False),
        ("workflow_run", "refs/heads/main", "success", "pull_request", True),
        ("workflow_run", "refs/heads/main", "failure", "pull_request", False),
        ("workflow_run", "refs/heads/main", "success", "push", False),
        ("push", "refs/heads/main", "success", "pull_request", False),
    ):
        github = SimpleNamespace(event_name=event, ref=ref, event=SimpleNamespace(
            workflow_run=SimpleNamespace(conclusion=conclusion, event=origin)))
        assert eval(condition, {"__builtins__": {}}, {"github": github}) is expected

    route_steps = release["jobs"]["route"]["steps"]
    route = next(step for step in route_steps if step.get("id") == "route")
    assert route_steps[0]["with"]["ref"] == "main"
    assert "${{ inputs." not in route["run"]
    # Exercise the actual shell guard with an offline substitute for the router.
    shell = 'python3() { echo "router_called=true" >> "$GITHUB_OUTPUT"; };\n' + route["run"]
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / "outputs"
        for run_id in ("10", "", "0", "-1", "+10", "01", " 10", "10\n", "１０",
                       "1; echo bad", "$(echo 10)"):
            output.write_text("")
            result = subprocess.run(["bash", "-c", shell], env={**os.environ,
                "GATE_RUN_ID": run_id, "GITHUB_OUTPUT": str(output)}, capture_output=True, text=True)
            if run_id == "10":
                assert result.returncode == 0, result.stderr
                assert output.read_text() == "router_called=true\ngate_run_id=10\n"
            else:
                assert result.returncode != 0, repr(run_id)
                assert output.read_text() == "", repr(run_id)
        # No run ID may propagate after failed admission.
        rejected = 'python3() { return 1; };\n' + route["run"]
        result = subprocess.run(["bash", "-c", rejected], env={**os.environ,
            "GATE_RUN_ID": "10", "GITHUB_OUTPUT": str(output)}, capture_output=True, text=True)
        assert result.returncode != 0 and output.read_text() == ""
    for name in ("repo_release", "deployed_release"):
        steps = release["jobs"][name]["steps"]
        step = next(s for s in steps if "github_release_runner.py run" in s.get("run", ""))
        expected_entry = "ci/" if name == "deployed_release" else "apps/"
        assert "python3 " + expected_entry + "github_release_runner.py run" in step["run"]
        assert step["env"]["GATE_RUN_ID"] == "${{ needs.route.outputs.gate_run_id }}"
        assert '--workflow-run-id "$GATE_RUN_ID"' in step["run"]
        assert "${{ inputs." not in step["run"]
        assert steps[0]["with"]["ref"] == "main"
    assert release["concurrency"] == {
        "group": "wb-core-release-${{ inputs.workflow_run_id || github.event.workflow_run.id }}",
        "cancel-in-progress": False}


if __name__ == "__main__":
    admission_checks()
    workflow_checks()
    from ci.held_formula_deploy_claim_smoke import run as held_claim_checks
    held_claim_checks()
    subprocess.run([sys.executable, str(ROOT / "ci/runtime_readiness_smoke.py")], cwd=ROOT, check=True)
    print("release_dispatch_smoke: ok")
