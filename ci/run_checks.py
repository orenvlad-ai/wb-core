#!/usr/bin/env python3
"""Run one trusted check plan against an exact candidate checkout."""

from __future__ import annotations

import argparse
import json
import os
import signal
import re
import subprocess
import sys
import time
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_execution import layout, proof  # noqa: E402
from select_checks import PlanError, load_map, verify_plan  # noqa: E402

# This suite contains six independently bounded native-history completions.
# Keep its normal unittest discovery intact and grant only this exact argv a
# larger aggregate budget. Candidate plan fields cannot change these limits.
COMMAND_TIMEOUT_SECONDS = {
    ("python3", "apps/operator_supplier_history_smoke.py"): 1800,
}


def local_markdown_links(root: Path, changed: list[str]) -> list[str]:
    failures: list[str] = []
    pattern = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
    for relative in changed:
        path = root / relative
        if path.suffix.lower() != ".md" or not path.is_file():
            continue
        for target in pattern.findall(path.read_text(encoding="utf-8")):
            target = target.split("#", 1)[0]
            if not target or "://" in target or target.startswith(("#", "mailto:")):
                continue
            resolved = (path.parent / target).resolve()
            if root.resolve() not in resolved.parents and resolved != root.resolve():
                failures.append(f"{relative}: link escapes repository: {target}")
            elif not resolved.exists():
                failures.append(f"{relative}: missing link target: {target}")
    return failures


def validate_formats(root: Path, changed: list[str]) -> None:
    errors = local_markdown_links(root, changed)
    for relative in changed:
        path = root / relative
        if not path.is_file():
            continue
        if path.suffix.lower() == ".json":
            try:
                json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:
                errors.append(f"{relative}: invalid JSON: {exc}")
    if errors:
        raise SystemExit("\n".join(errors))


def stop_group(process):
    """Stop children too, including children left after the leader exits."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            process.poll()
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                pass  # Darwin can report EPERM while a dying group is reaped.
            time.sleep(0.05)
    process.wait(timeout=2)
    try:
        os.killpg(process.pid, 0)
    except ProcessLookupError:
        return True
    return False


def execute(root, command, timeout):
    # Candidate checks write ordinary logs; workflow outputs belong to the harness.
    env = {k: v for k, v in os.environ.items() if k not in {
        "GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT", "GITHUB_STATE", "GITHUB_STEP_SUMMARY"}}
    process = subprocess.Popen(command, cwd=root, env=env, start_new_session=True)
    try:
        if process.wait(timeout=timeout) == 0:
            return "passed"
        if not stop_group(process):
            raise RuntimeError("could not confirm failed check cleanup")
        return "failed"
    except subprocess.TimeoutExpired:
        if not stop_group(process):
            raise RuntimeError("could not confirm timeout cleanup")
        return "timed_out"
    except BaseException:
        stop_group(process)
        raise


def run_commands(root, commands, indices, prerequisites):
    outcomes = {}
    timings = []
    problems = []
    timed_out = None
    for i in indices:
        command = commands[i]
        blockers = sorted(j for j in prerequisites.get(i, ()) if outcomes.get(j) != "passed")
        if timed_out is not None:
            # A native fixture may have started a detached session. A terminated
            # process group alone cannot establish that the worker is clean.
            blockers = [timed_out]
        started = time.monotonic()
        if blockers:
            outcome = "blocked"
        else:
            print("check:", " ".join(command), flush=True)
            outcome = execute(root, command, COMMAND_TIMEOUT_SECONDS.get(tuple(command), 900))
        if outcome == "timed_out":
            timed_out = i
        elapsed = round(time.monotonic() - started, 3)
        outcomes[i] = outcome
        event = {"check_seconds": elapsed, "command": command, "outcome": outcome}
        if blockers:
            event["blocked_by"] = [j + 1 for j in blockers]
        print(json.dumps(event), flush=True)
        if outcome != "passed":
            problems.append({"index": i + 1, "outcome": outcome, "command": command,
                             "blocked_by": event.get("blocked_by", [])})
        timings.append((elapsed, i))
    if timings:
        elapsed, slowest = max(timings)
        print(json.dumps({"slowest_check_seconds": elapsed, "command": commands[slowest],
                          "outcome": outcomes[slowest], "completed_commands": len(timings)}))
    return [i for i, outcome in outcomes.items() if outcome == "passed"], problems


def write_outputs(path, fields):
    if path:
        with path.open("a", encoding="utf-8") as handle:
            for key, value in fields.items():
                print(f"{key}={value}", file=handle)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--describe", action="store_true")
    parser.add_argument("--lane", choices=("checks", "core"))
    parser.add_argument("--expected-proof")
    parser.add_argument("--mode", choices=("serial", "parallel"))
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args()
    plan = json.loads(args.plan.read_bytes())
    verify_plan(plan)
    mapping, map_hash = load_map()
    if plan.get("check_map_sha256") != map_hash:
        raise PlanError("trusted check map differs from the plan")
    roles, prerequisites = layout(plan, mapping)
    mode = "parallel" if roles["core"] else "serial"
    if args.describe:
        fields = {role: proof(plan, role, indices) for role, indices in roles.items()}
        fields["mode"] = mode
        write_outputs(args.github_output, fields)
        return 0
    if args.root is None:
        parser.error("--root is required for execution")
    root = args.root.resolve()
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    if actual != plan["head_sha"]:
        raise PlanError(f"candidate SHA mismatch: expected {plan['head_sha']}, got {actual}")
    validate_formats(root, plan["changed_paths"])
    indices = list(range(len(plan["commands"]))) if args.lane is None else roles[args.lane]
    if args.lane and (args.mode != mode or proof(plan, args.lane, indices) != args.expected_proof):
        raise PlanError("worker assignment does not match the trusted plan")
    passed, problems = run_commands(root, plan["commands"], indices, prerequisites)
    fields = {"report": json.dumps({"assigned": len(indices), "passed": len(passed),
                                    "problems": problems}, ensure_ascii=True)}
    if args.lane and passed == indices and not problems:
        fields["proof"] = proof(plan, args.lane, passed)
    write_outputs(args.github_output, fields)
    if problems:
        print("Unsuccessful checks:", fields["report"], flush=True)
    return int(bool(problems))


def terminate(signum, frame):
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    raise SystemExit(main())
