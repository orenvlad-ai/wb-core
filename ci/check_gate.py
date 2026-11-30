"""Publish one diagnostic summary, then require both workers' successful receipts."""
import html
import json
import os
from pathlib import Path
import re
import sys


def finish(env, output):
    valid = env.get("PLAN_STATUS") == "success"
    print("## PR checks", file=output)
    for role in ("CORE", "CHECKS"):
        expected = env.get(role + "_EXPECTED", "")
        proof = env.get(role + "_PROOF", "")
        status = env.get(role + "_STATUS", "missing")
        print(f"\n### {role.title()} · {html.escape(status)}", file=output)
        try:
            report = json.loads(env.get(role + "_REPORT", ""))
            passed, assigned, problems = report["passed"], report["assigned"], report["problems"]
            if type(passed) is not int or type(assigned) is not int or not isinstance(problems, list):
                raise ValueError("invalid counts")
            if not 0 <= passed <= assigned or passed + len(problems) != assigned:
                raise ValueError("incomplete counts")
            print(f"{passed}/{assigned} passed.", file=output)
            for issue in problems:
                command = html.escape(" ".join(issue["command"]))
                reason = html.escape(issue["outcome"])
                blocked = ", ".join(str(int(i)) for i in issue["blocked_by"])
                suffix = f" (requires #{blocked})" if blocked else ""
                print(f"- #{int(issue['index'])} {reason} <code>{command}</code>{suffix}", file=output)
        except (ValueError, TypeError, KeyError):
            print("No complete worker report. See the job log.", file=output)
            valid = False
            continue
        valid = valid and status == "success" and not problems and bool(re.fullmatch("[0-9a-f]{64}", expected)) and proof == expected
    return valid


if __name__ == "__main__":
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        sys.exit(0 if finish(os.environ, summary) else 1)
