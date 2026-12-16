#!/usr/bin/env python3
"""Local process boundary / revocation checks; no external WB endpoints."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import json
import threading
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from apps.search_cluster_cleaner_write_fixture import fixture, hold_fixture_rollback_window
from packages.application.search_cluster_cleaner_authority import (
    CleanerAuthority,
    SNAPSHOT_MAX_AGE,
    _atomic,
)
from packages.contracts.search_cluster_cleaner import CleanerError, digest
from apps import registry_upload_http_entrypoint_live as live


def authorize(f):
    authority = CleanerAuthority(f.guard.directory, f.store)
    with f.store.registry.session(
        "operational", mode="rw", operation="fixture_catalog"
    ) as c:
        c.execute(
            "CREATE TABLE IF NOT EXISTS sheet_vitrina_v1_nomenclature_items(item_id TEXT,nm_id INTEGER,is_active INTEGER,catalog_settings_json TEXT)"
        )
        c.execute("DELETE FROM sheet_vitrina_v1_nomenclature_items")
        c.execute(
            "INSERT INTO sheet_vitrina_v1_nomenclature_items VALUES('sku-101',101,1,'{}')"
        )
        c.commit()
    authority.publish_catalog(f.app.account)
    with f.store.read() as c:
        rules = c.execute("SELECT rules_version FROM cleaner_settings").fetchone()[0]
    authority.replace_permissions(
        account=f.app.account,
        generation="g1",
        grants=[
            dict(target="11:101", rules_version=rules, expires_at=time.time() + 3600)
        ],
        actor="fixture-owner",
        expected_revision=0,
    )
    return authority


class ServiceChecks(unittest.TestCase):
    def test_quiesce_releases_legacy_listener_child_and_supervisor_without_primary_stop(
        self,
    ):
        import subprocess
        from apps.search_cluster_cleaner_web_fixture import running_fixture
        from packages.application.search_cluster_cleaner_lifecycle import (
            request_quiesce,
            parent_released,
        )
        from packages.application.search_cluster_cleaner_admission import (
            process_identity,
        )

        def fixture_child(supervisor):
            supervisor.process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"]
            )
            supervisor.last_start_at = time.time()

        with (
            running_fixture() as f,
            patch.object(live, "_cleaner_contour_configured", return_value=True),
            patch.object(live.CleanerWorkerSupervisor, "_spawn", fixture_child),
        ):
            server, thread, worker = live.start_cleaner_contour(
                f.server, f.entrypoint, f.runtime_dir, port=0
            )
            try:
                receipt = request_quiesce(
                    f.runtime_dir, evidence="fixture module switch"
                )
                self.assertTrue(receipt["listener_released"])
                self.assertIsNotNone(worker.process.poll())
                worker.thread.join(2)
                self.assertFalse(worker.thread.is_alive())
                self.assertTrue(parent_released(f.runtime_dir, process_identity()))
                self.assertIsNotNone(
                    f.login()
                )  # Primary HTTP auth still serves requests.
            finally:
                worker.close()
                server.shutdown()
                server.server_close()
                thread.join()

    def test_held_rollback_returns_to_one_real_legacy_listener_and_worker(self):
        import os
        import shutil
        import subprocess
        import tempfile
        from contextlib import ExitStack
        from urllib.request import Request
        from apps.search_cluster_cleaner_stage_e_recovery_smoke import Sandbox
        from apps.search_cluster_cleaner_web_fixture import running_fixture, PREFIX
        from packages.application.business_data_write_barrier import barrier_status
        from packages.application.change_registry import ChangeRegistryRepository
        from packages.application.search_cluster_cleaner_admission import AdmissionGuard, process_identity
        from packages.application.search_cluster_cleaner_lifecycle import (
            REQUEST, RECEIPT, dedicated_service_lease, prepare_legacy_return, request_quiesce,
        )
        from packages.application.search_cluster_cleaner_migration import shadow_import, cutover, rollback
        from packages.application.search_cluster_cleaner_web import CleanerWeb

        with running_fixture() as f, Sandbox() as box, ExitStack() as cleanup:
            store = f.cleaner.store
            guard = AdmissionGuard(box.admission, store)
            guard.initialize_held(account=f.cleaner.account, generation=f.web.generation, evidence="drill")
            ChangeRegistryRepository(store.registry.runtime_dir).initialize_schema()
            box.package.update(seller_id=f.cleaner.account.seller_id, account_scope=f.cleaner.account.account_scope,
                               generation=f.web.generation)
            box.write_package()
            _atomic(box.admission / "stage-e-config.json", dict(
                seller_id=f.cleaner.account.seller_id, account_scope=f.cleaner.account.account_scope,
                generation=f.web.generation, owner_username="owner", approved_package_path=str(box.package_path)))
            # Install the stock entry files beside private release markers. All other imports
            # come from the checkout. The real child uses its normal PID flock and maintenance loop.
            (box.app / "apps").mkdir()
            for script in ("search_cluster_cleaner_self_service_worker.py", "search_cluster_cleaner_stage_e.py",
                           "search_cluster_cleaner_service.py", "registry_upload_http_entrypoint_live.py"):
                shutil.copy2(ROOT / "apps" / script, box.app / "apps" / script)
            box.env.write_text("")
            cleanup.enter_context(patch.object(live, "ROOT", box.app))
            cleanup.enter_context(patch.dict(os.environ, {"PYTHONPATH": str(ROOT)}))
            hold_fixture_rollback_window(f.runtime_dir)

            def start(port):
                return live.start_cleaner_contour(f.server, f.entrypoint, f.runtime_dir, port=port,
                                                  env_file=box.env, admission_dir=box.admission)

            def close(contour):
                server, thread, worker = contour
                worker.close()
                server.shutdown()
                server.server_close()
                thread.join(5)

            def assert_worker(worker):
                deadline = time.monotonic() + 12
                while worker.status() != "maintenance" and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(worker.status(), "maintenance")
                health = json.loads((box.admission / "self-service-worker-health.json").read_text())
                self.assertIs(health["service_owner"], False)
                self.assertEqual(health["identity"], process_identity(worker.process.pid))
                self.assertEqual(health["supervisor_identity"], process_identity())
                return worker.process.pid

            first = start(0)
            cleanup.callback(close, first)
            port = first[0].server_port
            old_pid = assert_worker(first[2])
            receipt = request_quiesce(f.runtime_dir, evidence="quiesce before cutover")
            first[1].join(5)
            self.assertIsNotNone(first[2].process.poll())
            self.assertFalse(first[1].is_alive())
            self.assertFalse(first[2].thread.is_alive())
            self.assertIsNone(process_identity(old_pid))
            shadow = shadow_import(store, guard, evidence="isolated shadow")
            cutover(store, guard, evidence="isolated cutover", expected_shadow_digest=shadow["digest"])
            log = cleanup.enter_context(tempfile.TemporaryFile(mode="w+"))
            dedicated = subprocess.Popen([
                sys.executable, str(box.app / "apps/search_cluster_cleaner_service.py"),
                "--runtime-dir", str(f.runtime_dir), "--admission-dir", str(box.admission),
                "--port", str(port), "--env-file", str(box.env),
            ], stdout=log, stderr=log)

            def stop_dedicated():
                if dedicated.poll() is None:
                    dedicated.terminate()
                    dedicated.wait(timeout=12)
            cleanup.callback(stop_dedicated)
            health_path = box.admission / "self-service-worker-health.json"
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline and dedicated.poll() is None:
                health = json.loads(health_path.read_text())
                if health["service_owner"] and health["state"] == "maintenance":
                    break
                time.sleep(0.05)
            else:
                log.seek(0)
                self.fail("dedicated worker did not enter maintenance: " + log.read())
            self.assertEqual(health["supervisor_identity"], process_identity(dedicated.pid))
            dedicated_child = health["identity"]
            result = rollback(store, guard, evidence="isolated rollback")
            keys = dict(transition_id=result["transition_id"], request_id=receipt["request_id"], evidence="held return")
            with self.assertRaises(CleanerError) as occupied:
                prepare_legacy_return(store, guard, **keys)
            self.assertEqual(occupied.exception.code, "cleaner_owner_busy")
            self.assertTrue((f.runtime_dir / REQUEST).exists())
            stop_dedicated()
            self.assertEqual(dedicated.returncode, 0)
            self.assertNotEqual(process_identity(dedicated_child["pid"]), dedicated_child)
            marker = f.runtime_dir / REQUEST
            guard_before = guard.path.read_bytes()
            self.assertTrue(marker.exists())
            self.assertEqual(start(port), (None, None, None))
            self.assertIsNotNone(f.login())
            for replacement in (dict(transition_id="0" * 64), dict(request_id="0" * 32)):
                with self.assertRaises(CleanerError):
                    prepare_legacy_return(store, guard, **(keys | replacement))
                self.assertTrue(marker.exists())
            with dedicated_service_lease(box.admission), self.assertRaisesRegex(CleanerError, "служба"):
                prepare_legacy_return(store, guard, **keys)

            # Crash boundaries release locks; only the last removal permits startup.
            for stage in ("archived", "receipt_removed", "gate_removed"):
                def crash(at):
                    if at == stage:
                        raise RuntimeError(at)
                with self.assertRaisesRegex(RuntimeError, stage):
                    prepare_legacy_return(store, guard, **keys, hook=crash)
                self.assertEqual(marker.exists(), stage != "gate_removed")
            prepared = prepare_legacy_return(store, guard, **keys)
            self.assertEqual(prepared["status"], "prepared")
            self.assertFalse((f.runtime_dir / RECEIPT).exists())
            archive = json.loads((box.admission / ("cleaner-legacy-return-" + keys["transition_id"] + ".json")).read_text())
            self.assertEqual(archive["request"]["request_id"], keys["request_id"])
            self.assertEqual(archive["receipt"]["request_id"], keys["request_id"])
            self.assertTrue(archive["receipt"]["listener_released"])
            self.assertEqual(guard.path.read_bytes(), guard_before)
            # An explicit primary startup supplies a fresh web entrypoint exactly as a service restart does.
            f.entrypoint.cleaner_web = CleanerWeb(f.cleaner, generation=f.web.generation, approved_targets=[])
            restarted = start(port)
            cleanup.callback(close, restarted)
            pid = assert_worker(restarted[2])
            with self.assertRaises(OSError):
                start(port)
            duplicate = subprocess.run(restarted[2].process.args, timeout=10, capture_output=True)
            self.assertEqual(duplicate.returncode, 0, duplicate.stderr)
            self.assertEqual(assert_worker(restarted[2]), pid)
            self.assertEqual(prepare_legacy_return(store, guard, **keys), prepared)
            cli = subprocess.run([sys.executable, str(ROOT / "apps/search_cluster_cleaner_authority.py"),
                                  "--runtime-dir", str(f.runtime_dir), "--admission-dir", str(box.admission),
                                  "prepare-legacy-return", "--transition-id", keys["transition_id"],
                                  "--quiesce-request-id", keys["request_id"], "--evidence", keys["evidence"]],
                                 timeout=15, check=True, capture_output=True, text=True)
            self.assertEqual(json.loads(cli.stdout), prepared)
            with f.owner.open(Request("http://127.0.0.1:" + str(port) + PREFIX + "/summary"), timeout=5) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(json.load(response)["manual_worker_state"], "maintenance")
            self.assertTrue(barrier_status(f.runtime_dir)["hold_confirmed"])
            self.assertEqual(guard.path.read_bytes(), guard_before)

    def test_legacy_return_requires_owner_complete_seals_and_stopped_dedicated_service(self):
        import fcntl
        from packages.application.search_cluster_cleaner_lifecycle import (
            REQUEST, RECEIPT, acknowledge, prepare_legacy_return,
        )
        from packages.application.search_cluster_cleaner_migration import shadow_import, cutover, rollback
        from packages.application.search_cluster_cleaner_admission import process_identity
        from packages.application import search_cluster_cleaner_web as web_module
        from packages.application import search_cluster_cleaner_audit_transport as transport

        with fixture() as f:
            f.start()
            with f.worker() as (worker, _, __):
                worker.tick()
            self.assertTrue(f.guard._load()["seals"])
            runtime = f.store.registry.runtime_dir
            req = "1" * 32
            _atomic(runtime / REQUEST, dict(version=1, request_id=req, evidence="fixture", requested_at=time.time()))
            ack = acknowledge(runtime)
            shadow = shadow_import(f.store, f.guard, evidence="fixture")
            cutover(f.store, f.guard, evidence="fixture", expected_shadow_digest=shadow["digest"])
            hold_fixture_rollback_window(f.store.registry.runtime_dir)
            # This case checks owner, seals and service liveness. Isolate only the
            # audit SQL clock from runner stalls. RollbackConcurrencyTests drives
            # the actual SQLite deadline on both sides of its 200 ms boundary.
            with patch.object(transport, "time", f.clock):
                result = rollback(f.store, f.guard, evidence="fixture")
            self.assertEqual(result["state"], "rollback")
            keys = dict(transition_id=result["transition_id"], request_id=req, evidence="fixture")

            def rejected(code=None):
                with self.assertRaises(CleanerError) as raised:
                    prepare_legacy_return(f.store, f.guard, **keys)
                if code:
                    self.assertEqual(raised.exception.code, code)
                self.assertTrue((runtime / REQUEST).exists())

            state = f.guard._load()
            self.assertTrue(state["seals"])
            for changes, code in (
                (dict(hold=False), "external_hold"), (dict(owner=process_identity()), "external_hold"),
                (dict(storage_path="wrong"), None), (dict(seals={}), "restore_journal_gap"),
                (dict(seals=state["seals"] | {"missing": {"target": "11:101", "digest": "missing"}}), "restore_journal_gap"),
            ):
                f.guard._save(state | changes)
                rejected(code)
                f.guard._save(state)
            marker = runtime / "cleaner_storage_transition.json"
            original = json.loads(marker.read_text())
            _atomic(marker, original | dict(pending=True, kind="rollback"))
            rejected()
            _atomic(marker, original)
            _atomic(runtime / RECEIPT, ack | dict(request_id="0" * 32))
            rejected("quiesce_not_confirmed")
            _atomic(runtime / RECEIPT, ack)
            with (f.guard.directory / "self-service-worker.lock").open("a+b") as worker_lock:
                fcntl.flock(worker_lock, fcntl.LOCK_EX)
                rejected("cleaner_owner_busy")
            health = f.guard.directory / "self-service-worker-health.json"
            _atomic(health, dict(service_owner=True, identity=process_identity(), supervisor_identity=process_identity()))
            rejected("dedicated_service_alive")
            health.unlink()
            with patch.object(web_module, "STAGE_E_CONFIG_PATH", f.guard.directory / "stage-e-config.json"), \
                 patch("apps.secondary_worker_deploy.unit_state", return_value={"ActiveState": "active"}):
                rejected("dedicated_service_alive")
            self.assertEqual(prepare_legacy_return(f.store, f.guard, **keys)["status"], "prepared")

    def test_cutover_rejects_live_legacy_parent_during_child_backoff(self):
        from packages.application.search_cluster_cleaner_admission import (
            process_identity,
        )
        from packages.application.search_cluster_cleaner_migration import (
            shadow_import,
            cutover,
        )

        with fixture() as f:
            shadow = shadow_import(f.store, f.guard, evidence="fixture")
            _atomic(
                f.guard.directory / "self-service-worker-health.json",
                dict(pid=99999999, supervisor_identity=process_identity()),
            )
            with self.assertRaises(CleanerError) as raised:
                cutover(
                    f.store,
                    f.guard,
                    evidence="fixture",
                    expected_shadow_digest=shadow["digest"],
                )
            self.assertEqual(raised.exception.code, "legacy_supervisor_alive")
            self.assertFalse(f.store.separated)

    def test_real_user_editor_revokes_queued_authority_before_acknowledgement(self):
        from apps.search_cluster_cleaner_web_fixture import running_fixture
        from packages.application.search_cluster_cleaner_admission import AdmissionGuard
        from packages.application.search_cluster_cleaner_migration import (
            shadow_import,
            cutover,
        )

        with running_fixture() as f:
            store = f.cleaner.store
            guard = AdmissionGuard(f.runtime_dir.parent / "authority", store)
            guard.initialize_held(
                account=f.cleaner.account,
                generation=f.web.generation,
                evidence="fixture",
            )
            shadow = shadow_import(store, guard, evidence="fixture")
            cutover(
                store,
                guard,
                evidence="fixture",
                expected_shadow_digest=shadow["digest"],
            )
            authority = CleanerAuthority(guard.directory, store)
            authority.replace_permissions(
                account=f.cleaner.account,
                generation=f.web.generation,
                grants=[
                    dict(
                        target="11:101",
                        rules_version=f.cleaner.rules_version,
                        expires_at=time.time() + 3600,
                    )
                ],
                actor="owner",
                expected_revision=0,
            )
            result = f.entrypoint.handle_sheet_vitrina_user_patch_request(
                "fixture-reader",
                {"allowed_sections": ["vitrina"]},
                updated_at="2026-12-07T15:00:00Z",
            )
            self.assertEqual(result["user"]["allowed_sections"], ["vitrina"])
            self.assertIn(
                "reader", json.loads(authority.path.read_text())["revoked_actors"]
            )

    def test_authenticated_http_proxy_to_separate_queue_and_loopback_wb(self):
        from packages.application.secondary_service_entrypoints import (
            cleaner_service_entrypoint,
        )
        from dataclasses import replace
        from apps.search_cluster_cleaner_web_fixture import running_fixture
        from apps.search_cluster_cleaner_separation_smoke import split
        from packages.application.search_cluster_cleaner_web import CleanerWeb
        from packages.adapters.registry_upload_http_entrypoint import (
            build_registry_upload_http_server,
            load_registry_upload_http_entrypoint_config,
        )

        with running_fixture() as httpf, fixture() as f:
            split(f)
            service_entrypoint = cleaner_service_entrypoint(httpf.runtime_dir)
            service_entrypoint.cleaner_web = CleanerWeb(
                f.app, generation="g1", origin=httpf.base_url
            )
            config = replace(
                load_registry_upload_http_entrypoint_config(),
                host="127.0.0.1",
                port=0,
                runtime_dir=httpf.runtime_dir,
            )
            factory = build_registry_upload_http_server(
                config, entrypoint=service_entrypoint
            )
            factory.RequestHandlerClass.log_message = lambda *args: None
            with (
                patch.object(live, "_cleaner_contour_configured", return_value=True),
                patch.object(live, "CleanerWorkerSupervisor") as supervisor,
            ):
                supervisor.return_value.status.return_value = "idle"
                supervisor.return_value.alive.return_value = True
                server, thread, _ = live.start_cleaner_contour(
                    factory,
                    service_entrypoint,
                    httpf.runtime_dir,
                    service_owner=True,
                    port=0,
                )
            httpf.entrypoint.cleaner_web = SimpleNamespace(
                service_address=server.server_address
            )
            try:
                payload = dict(request_id="proxy-original-run")
                status, first, _ = httpf.request("/runs", payload)
                self.assertEqual(status, 202, first)
                with patch.dict("os.environ", {"CLEANER_SERVICE_PROCESS": "1"}):
                    with f.worker() as (worker, _, __):
                        worker.tick()
                self.assertEqual(len(f.fake.writes), 1)
                status, replayed, _ = httpf.request("/runs", payload)
                self.assertEqual(status, 202, replayed)
                self.assertEqual(first["run_id"], replayed["run_id"])
                self.assertEqual(httpf.request("/requests/proxy-original-run")[0], 200)
                self.assertEqual(
                    httpf.request(
                        "/runs",
                        dict(request_id="reader-no-send"),
                        opener=httpf.login("reader"),
                    )[0],
                    403,
                )
                self.assertEqual(len(f.fake.writes), 1)
                reader_result = httpf.request("/summary", opener=httpf.login("reader"))
                self.assertEqual(reader_result[0], 200, reader_result)
                self.assertEqual(
                    httpf.request("/summary", opener=httpf.login("noads"))[0], 403
                )
                self.assertEqual(
                    httpf.request(
                        "/runs",
                        dict(request_id="bad-csrf"),
                        headers={"X-WB-Keyword-Cleaner-CSRF": None},
                    )[0],
                    403,
                )
                # Every verb is bounded at the dedicated listener, before
                # inherited primary handlers can access foreign subsystems.
                import urllib.request
                import urllib.error

                for method in ("GET", "POST", "PATCH", "DELETE"):
                    request = urllib.request.Request(
                        "http://127.0.0.1:"
                        + str(server.server_port)
                        + "/v1/settings/users/foreign",
                        data=b"{}" if method != "GET" else None,
                        method=method,
                    )
                    with self.assertRaises(urllib.error.HTTPError) as denied:
                        httpf.owner.open(request)
                    self.assertEqual(denied.exception.code, 404)
                server.service_actions()
                self.assertIsNone(getattr(server, "_maintenance_cycle_wakeup", None))
                self.assertEqual(len(f.fake.writes), 1)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                factory.server_close()

    def test_http_proxy_preserves_command_and_never_retries_lost_response(self):
        from http.server import HTTPServer, BaseHTTPRequestHandler
        import http.client
        from packages.adapters.search_cluster_cleaner_http import proxy

        accepted = []

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                accepted.append(
                    (
                        self.path,
                        self.rfile.read(int(self.headers["Content-Length"])),
                        self.headers.get("Cookie"),
                    )
                )
                if self.path.endswith("/lost"):
                    self.close_connection = True
                    return
                self.send_response(202)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        receiver = HTTPServer(("127.0.0.1", 0), Receiver)

        class Proxy(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                def write(handler, status, payload, **kwargs):
                    data = json.dumps(payload).encode()
                    handler.send_response(status)
                    handler.send_header("Content-Length", str(len(data)))
                    handler.end_headers()
                    handler.wfile.write(data)

                proxy(self, receiver.server_address, write)

        forwarding = HTTPServer(("127.0.0.1", 0), Proxy)
        threads = [
            threading.Thread(target=s.serve_forever, daemon=True)
            for s in (receiver, forwarding)
        ]
        for t in threads:
            t.start()
        try:
            for path, status in (("/saved", 202), ("/lost", 503)):
                client = http.client.HTTPConnection(
                    *forwarding.server_address, timeout=5
                )
                client.request(
                    "POST",
                    path,
                    body=b'{"request_id":"original-123"}',
                    headers={"Cookie": "owner=signed"},
                )
                response = client.getresponse()
                self.assertEqual(response.status, status)
                data = response.read()
                if status == 503:
                    self.assertNotIn(b"definitively_not_accepted", data)
                client.close()
            self.assertEqual(len(accepted), 2)
            self.assertTrue(
                all(
                    row[1:] == (b'{"request_id":"original-123"}', "owner=signed")
                    for row in accepted
                )
            )
        finally:
            for s in (forwarding, receiver):
                s.shutdown()
                s.server_close()
            for t in threads:
                t.join()

    def test_nonfinite_permission_rejected_and_role_revoke_blocks_regrant(self):
        from apps.search_cluster_cleaner_separation_smoke import split
        from packages.application.search_cluster_cleaner_authority import (
            revoke_actor_before_role_change,
        )

        with fixture() as f:
            split(f)
            authority = CleanerAuthority(f.guard.directory, f.store)
            for expiry in (float("nan"), float("inf"), -float("inf")):
                with self.assertRaises(ValueError):
                    authority.replace_permissions(
                        account=f.app.account,
                        generation="g1",
                        grants=[
                            dict(
                                target="11:101",
                                rules_version=f.app.rules_version,
                                expires_at=expiry,
                            )
                        ],
                        actor="owner",
                        expected_revision=1,
                    )
            revoke_actor_before_role_change(f.store.registry.runtime_dir, "owner")
            with self.assertRaises(CleanerError):
                with authority.permit(f.guard._load(), "11:101", actor="owner"):
                    pass
            authority.replace_permissions(
                account=f.app.account,
                generation="g1",
                grants=[
                    dict(
                        target="11:101",
                        rules_version=f.app.rules_version,
                        expires_at=time.time() + 3600,
                    )
                ],
                actor="owner",
                expected_revision=2,
            )
            with self.assertRaises(CleanerError):
                with authority.permit(f.guard._load(), "11:101", actor="owner"):
                    pass

    def test_restored_runtime_cannot_bypass_external_transition(self):
        from apps.search_cluster_cleaner_separation_smoke import Crash
        from packages.application.search_cluster_cleaner_migration import (
            cutover,
            shadow_import,
        )

        with fixture() as f:
            shadow = shadow_import(f.store, f.guard, evidence="fixture transition")

            def stop_after_intent(stage, _transition):
                if stage == "after_intent":
                    raise Crash()

            with self.assertRaises(Crash):
                cutover(
                    f.store,
                    f.guard,
                    evidence="fixture transition",
                    expected_shadow_digest=shadow["digest"],
                    hook=stop_after_intent,
                )
            # Restore the runtime to before the freeze while retaining the
            # separately durable admission directory, as in a business restore.
            (f.store.registry.runtime_dir / "cleaner_storage_transition.json").unlink()
            with self.assertRaises(CleanerError) as caught:
                f.guard.activate(
                    account=f.account, generation="g1", evidence="fixture restore"
                )
            self.assertEqual(caught.exception.code, "storage_transition_pending")
            cutover(
                f.store,
                f.guard,
                evidence="fixture transition",
                expected_shadow_digest=shadow["digest"],
            )
            f.guard.activate(
                account=f.account, generation="g1", evidence="fixture reconciled"
            )
            self.assertFalse(f.fake.writes)

    def test_separated_receipts_read_new_owner_not_frozen_copy(self):
        from apps.search_cluster_cleaner_separation_smoke import split
        from apps.search_cluster_cleaner_write_fixture import OWNER
        from packages.application import (
            operator_cleaner_operations as receipts,
            operator_operations,
        )
        from packages.application.search_cluster_cleaner_web import CleanerWeb

        with fixture() as f:
            split(f)
            with f.store.read() as c:
                revision = f.app._settings(c)["revision"]
            f.app.update_settings(
                dict(
                    request_id="new-owner-settings",
                    expected_revision=revision,
                    enabled=False,
                    schedule_time="08:00",
                ),
                OWNER,
            )
            web = CleanerWeb(f.app, generation="g1")
            receipt = receipts.receipt(web, OWNER, "new-owner-settings")
            self.assertTrue(receipt["durable_saved"])
            scope = receipts.CleanerScope(
                f.store.registry.runtime_dir,
                f.app.key,
                f.app.account.seller_id,
                f.app.account.account_scope,
                "g1",
                OWNER.username,
            )
            result = operator_operations.read_acceptance(
                f.store.registry.resolve("operational"),
                receipt["operation_id"],
                allowed_domains={receipts.DOMAIN},
                cleaner_scope=scope,
            )
            self.assertEqual(result["source_ref"], receipt["source_ref"])
            self.assertEqual(
                len(receipts.separated_items(selected=set(), scope=scope)), 0
            )

    def test_revoked_manual_job_waits_with_same_identity(self):
        from apps.search_cluster_cleaner_separation_smoke import split
        from apps.search_cluster_cleaner_write_fixture import OWNER
        from packages.application.search_cluster_cleaner_self_service import (
            ManualCleanerCoordinator,
        )

        with fixture() as f:
            split(f)
            with f.store.transaction() as c:
                c.execute("UPDATE cleaner_settings SET enabled=0")
            job = f.app.start_manual_clean(
                dict(request_id="same-waiting-job", advert_id=11, nm_id=101), OWNER
            )
            authority = CleanerAuthority(f.guard.directory, f.store)
            authority.revoke("11:101", actor="owner", expected_revision=1)
            coordinator = ManualCleanerCoordinator(
                f.app, SimpleNamespace(admission_dir=f.guard.directory)
            )
            for _ in range(2):
                coordinator.tick()
            saved = f.app.manual_job(job["job_id"], OWNER)
            self.assertEqual(saved["state"], "waiting")
            self.assertEqual(saved["stage"], "fetching")
            self.assertEqual(saved["scan_run_id"], job["run_id"])
            self.assertEqual(len(f.fake.writes), 0)

    def test_revoke_waits_for_accepted_transaction_and_stale_snapshot_cannot_regrant(
        self,
    ):
        with fixture() as f:
            authority = authorize(f)
            state = f.guard._load()
            done = threading.Event()
            with authority.permit(state, "11:101"):
                t = threading.Thread(
                    target=lambda: (
                        authority.revoke("11:101", actor="owner", expected_revision=1),
                        done.set(),
                    )
                )
                t.start()
                self.assertFalse(done.wait(0.1))
            self.assertTrue(done.wait(2))
            t.join()
            authority.publish_catalog(f.app.account)
            with self.assertRaises(CleanerError):
                with authority.permit(state, "11:101"):
                    pass

    def test_snapshot_expiry_archive_foreign_account_rule_and_missing_authority(self):
        for variant in ("expired", "archived", "account", "rule", "missing"):
            with self.subTest(variant=variant), fixture() as f:
                a = authorize(f)
                state = f.guard._load()
                if variant == "missing":
                    a.path.unlink()
                elif variant == "rule":
                    rights = json.loads(a.path.read_text())
                    rights["grants"]["11:101"]["rules_version"] = "other"
                    _atomic(a.path, rights)
                else:
                    s = json.loads(a.snapshot_path.read_text())
                    if variant == "expired":
                        s["published_at"] -= SNAPSHOT_MAX_AGE + 1
                    if variant == "archived":
                        s["items"][0]["archived"] = True
                    if variant == "account":
                        s["account"] = "foreign"
                    s["sha256"] = digest({k: v for k, v in s.items() if k != "sha256"})
                    _atomic(a.snapshot_path, s)
                with self.assertRaises(CleanerError):
                    with a.permit(state, "11:101"):
                        pass

    def test_cutover_http_does_not_bind_listener_or_spawn_executor(self):
        web = SimpleNamespace(
            cleaner=SimpleNamespace(store=SimpleNamespace(separated=True))
        )
        with (
            patch.object(
                live,
                "CleanerWorkerSupervisor",
                side_effect=AssertionError("HTTP spawned executor"),
            ),
            patch.object(
                live,
                "RegistryUploadHttpServer",
                side_effect=AssertionError("HTTP bound cleaner listener"),
            ),
        ):
            self.assertEqual(
                live.start_cleaner_contour(
                    None, SimpleNamespace(cleaner_web=web), Path("/unused")
                ),
                (None, None, None),
            )
            self.assertEqual(web.service_address, ("127.0.0.1", 8776))

    def test_separate_owner_required_before_manual_capability_saved(self):
        with fixture() as f:
            with (
                patch.object(
                    type(f.store),
                    "separated",
                    new_callable=__import__(
                        "unittest.mock", fromlist=["PropertyMock"]
                    ).PropertyMock,
                    return_value=True,
                ),
                patch.dict("os.environ", {"CLEANER_SERVICE_PROCESS": "0"}),
            ):
                before = f.guard.path.read_bytes()
                with self.assertRaises(CleanerError):
                    with f.guard.manual_session(
                        account=f.app.account,
                        generation="g1",
                        capability=dict(run_id="r", scope_digest="s"),
                    ):
                        pass
                self.assertEqual(before, f.guard.path.read_bytes())


if __name__ == "__main__":
    unittest.main()
