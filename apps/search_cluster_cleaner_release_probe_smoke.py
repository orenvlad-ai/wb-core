#!/usr/bin/env python3
"""Synthetic release readback checks with no WB or production access."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler,HTTPServer
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from apps import search_cluster_cleaner_release_probe as probe
from apps.search_cluster_cleaner_stage_e_recovery_smoke import Sandbox,RUNTIME_SHA


class Handler(BaseHTTPRequestHandler):
    allow_auth=False
    def do_GET(self):  # noqa: N802
        code=200 if self.allow_auth else 401
        if self.path!=probe.SUMMARY_PATH:code=404
        self.send_response(code);self.end_headers()
    def log_message(self,*args):pass


def main():
    with Sandbox() as box:
        preview=box.execute('preview')
        box.execute('apply',expected_prestate=preview['prestate_sha256'],expected_candidate=preview['candidate_sha256'])
        server=HTTPServer(('127.0.0.1',0),Handler)
        original=probe.LISTENER_BASE
        probe.LISTENER_BASE=f'http://127.0.0.1:{server.server_port}'
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            health=box.admission/'self-service-worker-health.json'
            def write_health(state):health.write_text(json.dumps(dict(pid=os.getpid(),state=state,updated_at=time.time())))
            write_health('armed')
            (box.app/'.wb-core-deploy.json').write_text(json.dumps(dict(commit=RUNTIME_SHA,deployment_complete=False)))
            assert probe.check(phase='before_complete',expected_sha=RUNTIME_SHA,runtime_dir=box.runtime,admission_dir=box.admission,app_dir=box.app,timeout_seconds=1)['worker']=='armed'
            write_health('busy')
            try:probe.check(phase='before_complete',expected_sha=RUNTIME_SHA,runtime_dir=box.runtime,admission_dir=box.admission,app_dir=box.app,timeout_seconds=0)
            except RuntimeError as exc:assert 'not ready' in str(exc)
            else:raise AssertionError('busy worker was admitted before deployment completed')
            write_health('armed')
            # A staged release may load new code while the explicit daily
            # schema upgrade has not run. The manual contour stays healthy.
            with box.service().store.transaction() as c:
                c.execute('DROP TABLE cleaner_daily_occurrences')
                c.execute('DROP TABLE cleaner_daily_schedules')
                c.execute('UPDATE cleaner_schema SET version=2 WHERE singleton=1')
            assert probe.check(phase='before_complete',expected_sha=RUNTIME_SHA,runtime_dir=box.runtime,admission_dir=box.admission,app_dir=box.app,timeout_seconds=1)['schedule']=='off'
            Handler.allow_auth=True
            try:probe.check(phase='before_complete',expected_sha=RUNTIME_SHA,runtime_dir=box.runtime,admission_dir=box.admission,app_dir=box.app,timeout_seconds=1)
            except RuntimeError as exc:assert 'auth boundary' in str(exc)
            else:raise AssertionError('unauthenticated access was admitted')
            Handler.allow_auth=False
            write_health('ready')
            completed=dict(commit=RUNTIME_SHA,deployment_complete=True,deployed_at='synthetic',schema_version='wb_core_deploy_metadata_v2')
            (box.app/'.wb-core-deploy.json').write_text(json.dumps(completed))
            assert probe.check(phase='after_complete',expected_sha=RUNTIME_SHA,runtime_dir=box.runtime,admission_dir=box.admission,app_dir=box.app,timeout_seconds=1)['worker']=='ready'
            write_health('busy')
            assert probe.check(phase='after_complete',expected_sha=RUNTIME_SHA,runtime_dir=box.runtime,admission_dir=box.admission,app_dir=box.app,timeout_seconds=1)['worker']=='busy'
            with box.service().store.transaction() as c:c.execute('UPDATE cleaner_settings SET enabled=1 WHERE account=?',(box.service().key,))
            try:probe.check(phase='after_complete',expected_sha=RUNTIME_SHA,runtime_dir=box.runtime,admission_dir=box.admission,app_dir=box.app,timeout_seconds=1)
            except RuntimeError as exc:assert 'setting mismatch' in str(exc)
            else:raise AssertionError('enabled schedule was admitted')
            assert json.loads((box.app/'.wb-core-deploy.json').read_text())==completed
            with box.service().store.transaction() as c:
                c.execute('UPDATE cleaner_settings SET enabled=0')
            with patch.object(probe, 'barrier_status', return_value=dict(active=True, phase='held', hold_confirmed=True)):
                write_health('maintenance')
                assert probe.check(phase='after_complete',expected_sha=RUNTIME_SHA,runtime_dir=box.runtime,
                                   admission_dir=box.admission,app_dir=box.app,timeout_seconds=1)['worker']=='maintenance'

            # After a real authority migration, poison the retained common copy.
            # Only the owner's settings may admit or reject a release.
            from packages.application.search_cluster_cleaner_admission import AdmissionGuard
            from packages.application.search_cluster_cleaner_migration import shadow_import, cutover
            store = box.service().store
            health.unlink()  # End the synthetic legacy worker.
            store.initialize()
            guard = AdmissionGuard(box.admission, store)
            from packages.application.change_registry import ensure_change_registry_schema
            from packages.application.search_cluster_cleaner_audit_transport import initialize_audit_receiver
            from packages.contracts.search_cluster_cleaner import CleanerError
            schema = "SELECT type,name,sql FROM sqlite_schema WHERE name GLOB 'change_registry_*' ORDER BY name"
            with store.transaction() as c:
                assert not list(c.execute(schema))
                # One surviving registry object rules out the lazy empty-monolith bootstrap.
                c.execute('CREATE TABLE change_registry_incomplete_fixture(k INTEGER)')
            try:
                initialize_audit_receiver(store.registry, journal_observer=lambda c: None)
            except CleanerError as exc:
                assert exc.code == 'migration_dependency_schema'
            else:
                raise AssertionError('partially installed registry admitted as new')
            with store.transaction() as c:
                assert [r[1] for r in c.execute(schema)] == ['change_registry_incomplete_fixture']
                assert not c.execute("SELECT 1 FROM sqlite_schema WHERE name='cleaner_audit_receiver'").fetchone()
                c.execute('DROP TABLE change_registry_incomplete_fixture')
            shadow = shadow_import(store, guard, evidence='offline release')
            assert shadow['storage_budget']['scoped_source']['receiver_schema_bytes'] > 0
            with closing(sqlite3.connect(':memory:')) as template, store.read() as c:
                ensure_change_registry_schema(template)
                assert [tuple(r) for r in c.execute(schema)] == list(template.execute(schema))
            cutover(store, guard, evidence='offline release', expected_shadow_digest=shadow['digest'])
            with store.registry.session('operational', mode='rw', operation='fixture_stale_settings') as c:
                c.execute('UPDATE cleaner_settings SET enabled=1')
                c.commit()
            disabled = dict(ActiveState='inactive')
            with patch('apps.secondary_worker_deploy.unit_state', return_value=disabled):
                options = dict(phase='after_complete', expected_sha=RUNTIME_SHA, runtime_dir=box.runtime,
                               admission_dir=box.admission, app_dir=box.app)
                assert probe.check(**options)['worker'] == 'inactive'
                with store.transaction() as c:
                    c.execute('UPDATE cleaner_settings SET enabled=1')
                try: probe.check(**options)
                except RuntimeError as exc: assert 'setting mismatch' in str(exc)
                else: raise AssertionError('dedicated owner settings were ignored')
        finally:
            probe.LISTENER_BASE=original
            server.shutdown();server.server_close();thread.join(2)
    print('search cluster cleaner release probe smoke: ok')


if __name__=='__main__':main()
