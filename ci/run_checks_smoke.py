"""Check complete diagnostic results, worker coverage, budgets and process cleanup."""
import contextlib
import io
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_gate
import run_checks as runner
from check_execution import layout, proof
from select_checks import PlanError, PLAN_SCHEMA, canonical_bytes, digest, load_map

SETUP = ["python3", "-m", "playwright", "install", "--with-deps", "chromium"]
MAP = {"command_dependencies": {"browser": {"scripts": ["a.py", "b.py"], "commands": [SETUP]}}}


def plan_for(commands):
    plan = {"schema": PLAN_SCHEMA, "base_sha": "b" * 40, "head_sha": "a" * 40,
            "release_kind": "repo_only", "changed_paths": [], "commands": commands,
            "check_map_sha256": load_map()[1]}
    return {**plan, "plan_sha256": digest(canonical_bytes(plan))}


class WorkerTests(unittest.TestCase):
    def test_assignments(self):
        for n in (0, 1, 24, 25, 26, 165):
            commands = [["node", f"{i}.js"] for i in range(n)]
            if n >= 3:
                commands[:3] = [SETUP, ["python3", "a.py"], ["python3", "b.py"]]
            plan = plan_for(commands)
            roles, deps = layout(plan, MAP)
            a, b = map(set, roles.values())
            self.assertEqual(a | b, set(range(n)))
            self.assertEqual(a & b, {0} if n >= 25 else set())
            self.assertEqual(bool(b), n >= 25)
            for indices in roles.values():
                self.assertEqual(indices, sorted(indices))
                self.assertTrue(all(j in indices and j < i for i in indices for j in deps.get(i, ())))
            self.assertNotEqual(proof(plan, "core", roles["core"]), proof(plan, "checks", roles["checks"]))

    def test_invalid_plan_stops_before_any_command(self):
        for commands in ([["node", "first"], ["shell", "bad"]], [SETUP, SETUP],
                         [["python3", "a.py"]], [["python3", "a.py"], SETUP]):
            with self.assertRaises(PlanError):
                layout(plan_for(commands), MAP)

    def test_collect_errors_and_block_only_consumers(self):
        commands = [SETUP, ["python3","a.py"], ["python3","b.py"], ["node","other"], ["node","last"]]
        roles, deps = layout(plan_for(commands), MAP)
        with patch.object(runner,"execute",side_effect=["failed","failed","passed"]) as execute, \
                contextlib.redirect_stdout(io.StringIO()):
            passed, problems = runner.run_commands(Path("."), commands, roles["checks"], deps)
        self.assertEqual(execute.call_count,3)
        self.assertEqual(passed,[4])
        self.assertEqual([p["outcome"] for p in problems],["failed","blocked","blocked","failed"])
        self.assertEqual(problems[2]["blocked_by"],[1])

    def test_budgets_and_uncertain_timeout_stops_worker(self):
        native = ["python3","apps/operator_supplier_history_smoke.py"]
        commands = [native, native + ["Tests"], ["python3","./" + native[1]], ["node","fixture.js"]]
        with patch.object(runner,"execute",side_effect=["passed","passed","passed","passed"]) as execute, \
                contextlib.redirect_stdout(io.StringIO()):
            passed, problems = runner.run_commands(Path("."), commands, range(4), {})
        self.assertEqual([call.args[2] for call in execute.call_args_list],[1800,900,900,900])
        self.assertEqual(passed, [0, 1, 2, 3])
        self.assertEqual(problems, [])
        with patch.object(runner, "execute", return_value="timed_out") as execute, contextlib.redirect_stdout(io.StringIO()):
            passed, problems = runner.run_commands(Path("."), commands, range(4), {})
        self.assertEqual(execute.call_count, 1)
        self.assertEqual([p["outcome"] for p in problems], ["timed_out", "blocked", "blocked", "blocked"])
        self.assertEqual(problems[-1]["blocked_by"], [1])

    def test_cli_ownership_and_receipts(self):
        plan = plan_for([["node",f"{i}.js"] for i in range(25)])
        roles, _ = layout(plan, {})
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path, output = root/"plan.json", root/"output"
            path.write_text(json.dumps(plan))
            base = ["harness","--plan",str(path),"--github-output",str(output)]
            def invoke(args):
                with patch.object(sys,"argv",base+args), contextlib.redirect_stdout(io.StringIO()):
                    return runner.main()
            self.assertEqual(invoke(["--describe"]),0)
            fields = dict(l.split("=",1) for l in output.read_text().splitlines())
            self.assertEqual(fields["mode"],"parallel")
            with patch.object(runner.subprocess,"check_output",return_value=plan["head_sha"]), \
                    patch.object(runner,"execute",return_value="passed") as execute:
                for role in roles:
                    output.write_text("")
                    args = ["--root",d,"--lane",role,"--mode","parallel","--expected-proof",fields[role]]
                    self.assertEqual(invoke(args),0)
                    self.assertIn("proof="+fields[role],output.read_text())
                    self.assertEqual(execute.call_count,len(roles[role]))
                    execute.reset_mock()
                    for wrong in (fields["checks" if role=="core" else "core"], proof(plan,role,roles[role][:-1]),""):
                        with self.assertRaises(PlanError):
                            invoke(args[:-1]+[wrong])
                    execute.assert_not_called()
                execute.return_value="failed"
                output.write_text("")
                self.assertEqual(invoke(args),1)
                self.assertNotIn("proof=",output.read_text())
                execute.reset_mock()
                with patch.object(runner.subprocess,"check_output",return_value="f"*40), self.assertRaises(PlanError):
                    invoke(args)
                execute.assert_not_called()

    def test_gate_requires_both_bound_receipts(self):
        env = {"PLAN_STATUS": "success"}
        for role, marker, count in (("CORE", "a", 0), ("CHECKS", "b", 12)):
            env.update({role + "_STATUS": "success", role + "_EXPECTED": marker * 64,
                        role + "_PROOF": marker * 64,
                        role + "_REPORT": json.dumps({"assigned": count, "passed": count, "problems": []})})
        self.assertTrue(check_gate.finish(env, io.StringIO()))
        for key, value in (("PLAN_STATUS", "cancelled"), ("CORE_STATUS", "skipped"),
                           ("CORE_PROOF", ""), ("CORE_PROOF", "b" * 64),
                           ("CHECKS_EXPECTED", ""), ("CHECKS_REPORT", "{}"),
                           ("CORE_REPORT", '{"passed":0,"assigned":1,"problems":[]}')):
            self.assertFalse(check_gate.finish({**env, key: value}, io.StringIO()), key)

    def test_detached_session_stops_worker_on_timeout(self):
        # The detached sleeper is intentionally short-lived and uses no shared state.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = ("import sys,subprocess,time; "
                      "subprocess.Popen([sys.executable,'-c','import time; time.sleep(.8)'],start_new_session=True); "
                      "time.sleep(30)")
            cmd = ["python3", "-c", source]
            commands = [cmd, ["python3", "-c", "from pathlib import Path; Path('next').touch()"]]
            with patch.dict(runner.COMMAND_TIMEOUT_SECONDS, {tuple(cmd): .3}), contextlib.redirect_stdout(io.StringIO()):
                _, problems = runner.run_commands(root, commands, [0, 1], {})
            self.assertEqual([p["outcome"] for p in problems], ["timed_out", "blocked"])
            self.assertFalse((root / "next").exists())

    def test_real_timeout_and_termination(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            # The child must never reach the marker after cancellation or timeout.
            child = "import time; from pathlib import Path; time.sleep(1.2); Path('leak').touch()"
            work = ("import subprocess,sys,time; from pathlib import Path; "
                    f"p=subprocess.Popen([sys.executable,'-c',{child!r}]); "
                    "Path('ready').touch(); time.sleep(30)")
            cmd = ["python3","-c",work]
            self.assertEqual(runner.execute(root, cmd, 0.4),"timed_out")
            (root/"ready").unlink()
            code = ("import sys,signal; from pathlib import Path;"
                    f"sys.path.insert(0,{str(Path(__file__).resolve().parent)!r});"
                    "import run_checks as r; signal.signal(signal.SIGTERM,r.terminate);"
                    f"r.execute(Path('.'),{cmd!r},30); Path('next').touch()")
            proc = subprocess.Popen([sys.executable,"-c",code],cwd=root)
            try:
                deadline = time.monotonic()+5
                while not (root/"ready").exists() and time.monotonic()<deadline:
                    time.sleep(.02)
                self.assertTrue((root/"ready").exists())
                proc.terminate()
                self.assertNotEqual(proc.wait(timeout=5),0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            time.sleep(1.3)
            self.assertFalse((root/"leak").exists())
            self.assertFalse((root/"next").exists())


if __name__ == "__main__":
    unittest.main()
