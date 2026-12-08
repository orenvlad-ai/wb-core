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
from apps.search_cluster_cleaner_write_fixture import fixture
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
