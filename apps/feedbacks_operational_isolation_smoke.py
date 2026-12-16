#!/usr/bin/env python3
"""Real CLI/HTTP/native workers against loopback WB with operational SQL denied.

Bootstrap/user administration and fixture preparation precede observation.
No provider adapter may connect to a non-loopback address in this acceptance.
"""
from contextlib import closing, contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.cookiejar
import io
import json
import os
from pathlib import Path
import runpy
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib import parse, request, error

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
WRITE_ACTIONS = {getattr(sqlite3, name) for name in (
    'SQLITE_INSERT', 'SQLITE_UPDATE', 'SQLITE_DELETE', 'SQLITE_CREATE_INDEX',
    'SQLITE_CREATE_TABLE', 'SQLITE_CREATE_TRIGGER', 'SQLITE_CREATE_VIEW',
    'SQLITE_DROP_INDEX', 'SQLITE_DROP_TABLE', 'SQLITE_DROP_TRIGGER',
    'SQLITE_DROP_VIEW', 'SQLITE_ALTER_TABLE', 'SQLITE_REINDEX', 'SQLITE_ANALYZE')}


@contextmanager
def observed(runtime):
    """Authorizer sees attempted DML/DDL even when SQLite changes zero rows."""
    from packages.application.storage_registry import StoreRegistry
    target = StoreRegistry(runtime).resolve('operational').resolve()
    original = sqlite3.connect
    attempts, opens = [], []
    def connect(*args, **kwargs):
        conn = original(*args, **kwargs)
        path = sqlite3.Connection.execute(conn, 'PRAGMA database_list').fetchone()[2]
        if path and Path(path).resolve() == target:
            opens.append(str(args[0]))
            def authorize(action, one, two, db, trigger):
                if action in WRITE_ACTIONS or (action == sqlite3.SQLITE_PRAGMA and one.lower() in {'journal_mode','wal_checkpoint'} and two is not None):
                    attempts.append(dict(action=action, table=one, column=two, db=db))
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            conn.set_authorizer(authorize)
            def trace(sql):
                if sql.lstrip().upper().startswith(('BEGIN IMMEDIATE', 'BEGIN EXCLUSIVE')):
                    attempts.append(dict(transaction=sql))
            conn.set_trace_callback(trace)
        return conn
    with patch.object(sqlite3, 'connect', side_effect=connect):
        yield dict(write_attempts=attempts, opens=opens)
    assert not attempts, attempts


@contextmanager
def loopback_only():
    original = socket.socket.connect
    def connect(sock, address):
        if isinstance(address, tuple) and address[0] not in {'127.0.0.1', '::1', 'localhost'}:
            raise AssertionError('non-loopback network forbidden: '+str(address[0]))
        return original(sock, address)
    with patch.object(socket.socket, 'connect', connect):
        yield


def child_probe():
    runtime = Path(sys.argv[2]); script = sys.argv[3]; args = sys.argv[4:]
    try:
        with observed(runtime) as evidence, loopback_only(), patch.object(sys, 'argv', [script, *args]):
            try:
                runpy.run_path(str(ROOT / 'apps' / script), run_name='__main__')
            except SystemExit as exc:
                if exc.code not in {0, None}:raise
    finally:
        Path(os.environ['WBC_ISOLATION_EVIDENCE']).write_text(json.dumps(evidence))


def run_cli(runtime, script, *args, **environment):
    evidence = runtime / ('probe-'+script+'.json')
    env = dict(os.environ, WBC_ISOLATION_EVIDENCE=str(evidence), **environment)
    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--probe-cli', str(runtime), script,
        '--runtime-dir', str(runtime), *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, (script, result.returncode, result.stdout, result.stderr)
    proof = json.loads(evidence.read_text())
    assert proof['write_attempts'] == [], proof
    return json.loads(result.stdout), proof


def user(runtime, name='operator', sections=None):
    from apps.registry_upload_http_entrypoint_auth_smoke import _password_hash
    from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
    owner = RegistryUploadDbBackedRuntime(runtime)
    owner.save_sheet_vitrina_user(dict(user_id=name, username=name, display_name=name, role='operator',
        allowed_sections=sections or ['feedbacks','feedbacks.ai_review','feedbacks.autoanswers_admin'],
        manage_users=False, password_hash=_password_hash('synthetic-password'), is_active=True,
        created_at='2026-01-01T00:00:00Z', updated_at='2026-01-01T00:00:00Z'))
    return owner


@contextmanager
def wb():
    from apps.wb_autoanswers_runtime_test import feedback
    now = datetime.now(timezone.utc)
    row = feedback('isolation-review')
    row.update(createdDate=(now-timedelta(hours=1)).isoformat(), photoLinks=[])
    effects, gets = [], []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):pass
        def do_GET(self):
            parsed = parse.urlparse(self.path); params = parse.parse_qs(parsed.query)
            gets.append(parsed.path)
            if parsed.path == '/api/v1/feedback':data={'feedback':row}
            elif parsed.path == '/api/v1/feedbacks/count-unanswered':data={'countUnanswered':int(not effects)}
            elif parsed.path == '/api/v1/feedbacks/archive':data={'feedbacks':[]}
            else:
                answered = params.get('isAnswered',['false'])[0] == 'true'
                data={'feedbacks':[row] if answered == bool(effects) and params.get('skip',['0'])[0]=='0' else []}
            raw=json.dumps({'data':data,'error':False}).encode()
            self.send_response(200); self.send_header('Content-Length',str(len(raw))); self.end_headers(); self.wfile.write(raw)
        def do_POST(self):
            assert self.path == '/api/v1/feedbacks/answer', self.path
            value=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            effects.append(value); row['answer']={'text':value['text'],'state':'wbRu'}
            # The simulator durably applies the effect, then loses the reply.
            self.connection.shutdown(socket.SHUT_RDWR); self.connection.close()
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever); thread.start()
    try:yield 'http://127.0.0.1:'+str(server.server_port), row, effects, gets
    finally:server.shutdown(); server.server_close(); thread.join(5)


@contextmanager
def http_app(runtime):
    from packages.adapters import registry_upload_http_entrypoint as web
    from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
    from packages.application.change_registry_observer import ChangeRegistryReadSurface
    from packages.contracts.registry_upload_http_entrypoint import RegistryUploadHttpEntrypointConfig
    from apps.wb_autoanswers_http_ui_test import FakeAutoanswersLifecycle
    app=RegistryUploadHttpEntrypoint(runtime, autoanswers_node_bridge=SimpleNamespace(
        guard_final=lambda **kw:dict(reply=kw['reply'],passed=True,errors=[])),
        change_registry_read_surface=ChangeRegistryReadSurface(runtime,seller_id='fixture'))
    app.autoanswers_lifecycle=FakeAutoanswersLifecycle(app.autoanswers_repository)
    cfg=RegistryUploadHttpEntrypointConfig('127.0.0.1',0,web.DEFAULT_UPLOAD_PATH,web.DEFAULT_SHEET_PLAN_PATH,
        '/v1/sheet-vitrina-v1/refresh',web.DEFAULT_SHEET_STATUS_PATH,web.DEFAULT_SHEET_OPERATOR_UI_PATH,runtime)
    server=web.build_registry_upload_http_server(cfg,entrypoint=app)
    thread=threading.Thread(target=server.serve_forever);thread.start()
    try:yield 'http://127.0.0.1:'+str(server.server_port),app
    finally:server.shutdown();server.server_close();thread.join(5)


def login(base, name):
    opener=request.build_opener(request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    body=parse.urlencode(dict(username=name,password='synthetic-password',next='/v1/sheet-vitrina-v1/feedbacks/local')).encode()
    try:response=opener.open(request.Request(base+'/login',data=body,headers={'Content-Type':'application/x-www-form-urlencoded'}))
    except error.HTTPError as exc:
        if exc.code != 403:raise
        response=exc  # Login succeeded; its redirect can be forbidden by ACL.
    with response:response.read()
    return opener


def http_call(opener, base, path, body=None, expected=200):
    req=request.Request(base+path, data=json.dumps(body).encode() if body is not None else None,
        headers={'Content-Type':'application/json','X-WB-Autoanswers-CSRF':'1','Origin':base})
    try:response=opener.open(req,timeout=5)
    except error.HTTPError as exc:response=exc
    with response:
        raw=response.read(); assert response.status==expected,(path,response.status,raw)
        return json.loads(raw)


class Isolation(unittest.TestCase):
    def test_autoanswers_grant_comes_from_live_authority_not_local_copy(self):
        from packages.application.wb_autoanswers_runtime import AutoanswersRepository
        from packages.application.storage_registry import build_manifest, atomic_write_manifest
        with TemporaryDirectory() as tmp:
            runtime=Path(tmp);owner=user(runtime)
            repo=AutoanswersRepository(runtime_dir=runtime,env={})
            # A legacy/spurious copy in this module cannot grant a revoked right.
            with repo.transaction() as own:
                own.execute('CREATE TABLE sheet_vitrina_v1_users(username,is_active,allowed_sections_json)')
                own.execute("INSERT INTO sheet_vitrina_v1_users VALUES('operator',1,'[\"feedbacks.ai_review\"]')")
            with observed(runtime):
                with repo.transaction() as own:self.assertTrue(repo._actor_has_ai_review_permission(own,'operator'))
            with closing(sqlite3.connect(owner.db_path)) as admin:
                admin.execute("UPDATE sheet_vitrina_v1_users SET allowed_sections_json='[\"feedbacks\"]'")
                admin.commit()
            with observed(runtime):
                with repo.transaction() as own:self.assertFalse(repo._actor_has_ai_review_permission(own,'operator'))
            with closing(sqlite3.connect(owner.db_path)) as admin:
                admin.execute("UPDATE sheet_vitrina_v1_users SET allowed_sections_json='[\"feedbacks.ai_review\"]'")
                admin.commit()
            with observed(runtime):
                with repo.transaction() as own:self.assertTrue(repo._actor_has_ai_review_permission(own,'operator'))
            # Already running HTTP and autoanswers objects must follow a newly
            # selected operational generation rather than a cached path/grant.
            manifest=build_manifest(state='cutover',canonical_source='split',generation_epoch='grant-epoch',
                raw_generation_id='raw-next',raw_relative_path='raw.sqlite3',raw_watermark='0',
                operational_generation_id='op-next',operational_relative_path='op.sqlite3',operational_watermark='0',
                rollback_generation_id='op-old',source_fingerprint='a'*64)
            with closing(sqlite3.connect(runtime/'op.sqlite3')) as current:
                current.execute('CREATE TABLE finance_operational_schema_meta(singleton INTEGER PRIMARY KEY,schema_revision,logical_store,generation_id,generation_epoch,source_fingerprint)')
                current.execute('INSERT INTO finance_operational_schema_meta VALUES(1,?,?,?,?,?)',
                    (manifest.operational.schema_revision,'operational',manifest.operational.generation_id,manifest.generation_epoch,manifest.source_fingerprint))
                current.execute('ATTACH DATABASE ? AS previous',(str(owner.db_path),))
                current.execute('CREATE TABLE sheet_vitrina_v1_users AS SELECT * FROM previous.sheet_vitrina_v1_users')
                current.execute("UPDATE sheet_vitrina_v1_users SET is_active=0,allowed_sections_json='[\"feedbacks.ai_review\"]'")
                current.commit()
            atomic_write_manifest(owner.store_registry.manifest_path,manifest)
            with observed(runtime):
                self.assertFalse(owner.load_sheet_vitrina_user('operator')['is_active'])
                with repo.transaction() as own:self.assertFalse(repo._actor_has_ai_review_permission(own,'operator'))
            with closing(sqlite3.connect(runtime/'op.sqlite3')) as current:
                current.execute("UPDATE finance_operational_schema_meta SET generation_id='wrong'")
                current.commit()
            with observed(runtime):
                with self.assertRaisesRegex(ValueError,'identity'):
                    owner.load_sheet_vitrina_user_by_username('operator')
                with repo.transaction() as own:self.assertFalse(repo._actor_has_ai_review_permission(own,'operator'))

    def test_acl_cold_missing_and_shared_writer(self):
        from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime, _SCHEMA_READY_KEYS
        with TemporaryDirectory() as tmp:
            runtime=Path(tmp)
            owner=user(runtime)
            _SCHEMA_READY_KEYS.clear()
            with closing(sqlite3.connect(owner.db_path)) as writer:
                writer.execute('BEGIN IMMEDIATE')
                with observed(runtime) as proof:
                    self.assertEqual(owner.load_sheet_vitrina_user('operator')['username'],'operator')
                    self.assertTrue(owner.load_sheet_vitrina_user_by_username('operator')['is_active'])
                    self.assertIsNone(owner.load_sheet_vitrina_user_by_username('missing'))
                writer.rollback()
            self.assertEqual(len(proof['opens']),3)
        with TemporaryDirectory() as tmp:
            owner=RegistryUploadDbBackedRuntime(Path(tmp))
            self.assertIsNone(owner.load_sheet_vitrina_user_by_username('missing'))
            self.assertFalse(owner.db_path.exists())

    def test_actual_complaint_timer_empty_due_restart_legacy(self):
        from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import JsonFileFeedbacksAutoComplaintsStore
        from packages.application.feedback_complaints_dispatch import ComplaintDispatch
        with TemporaryDirectory() as tmp:
            runtime=Path(tmp);owner=user(runtime)
            (runtime/'feedbacks_complaints_owner.json').write_text('{"mode":"isolated"}')
            with closing(sqlite3.connect(owner.db_path)) as writer:
                writer.execute('BEGIN IMMEDIATE')
                empty,_=run_cli(runtime,'sheet_vitrina_v1_feedbacks_auto_complaints_tick.py')
                self.assertEqual(empty['status'],'no_due_schedules')
                store=JsonFileFeedbacksAutoComplaintsStore(runtime,now_factory=lambda:datetime.now(timezone.utc)-timedelta(days=2))
                store.save_schedules([dict(id='due',enabled=True,local_time_hhmm='00:00')])
                active,_=run_cli(runtime,'sheet_vitrina_v1_feedbacks_auto_complaints_tick.py')
                self.assertEqual(active['status'],'started');self.assertEqual(len(active['started_runs']),1)
                identity=active['started_runs'][0]['run_id']
                again,_=run_cli(runtime,'sheet_vitrina_v1_feedbacks_auto_complaints_tick.py')
                self.assertEqual(again['status'],'no_due_schedules')
                self.assertEqual(ComplaintDispatch(runtime).status()['pending'],1)
                self.assertEqual(store.read()['runs'][0]['run_id'],identity)
                writer.rollback()
            from packages.application import business_data_write_barrier as barrier
            window='isolation-timer-window';plan='sha256:'+'1'*64
            barrier.acquire_barrier(runtime,window_id=window,window_kind='maintenance_pause',
                plan_fingerprint=plan,approval_reference='fixture-approval',actor='stand',reason='local test')
            barrier.confirm_barrier_hold(runtime,window_id=window,plan_fingerprint=plan,
                maintenance_state=dict(schema_version='business_data_maintenance_v1',phase='held',hold_readback={'quiet':True}))
            before=store.path.read_bytes()
            held,_=run_cli(runtime,'sheet_vitrina_v1_feedbacks_auto_complaints_tick.py')
            self.assertEqual(held['status'],'skipped_maintenance')
            self.assertEqual(store.path.read_bytes(),before)
            barrier.release_barrier(runtime,window_id=window,plan_fingerprint=plan,actor='stand',reason='local resume',
                restore_readback=dict(status='restored',exact_prior_state_restored=True))
            resumed,_=run_cli(runtime,'sheet_vitrina_v1_feedbacks_auto_complaints_tick.py')
            self.assertEqual(resumed['status'],'no_due_schedules')
            self.assertEqual(store.read()['runs'][0]['run_id'],identity)
            # Empty legacy tick remains available before cutover, without HTTP boot.
            with TemporaryDirectory() as old:
                result,_=run_cli(Path(old),'sheet_vitrina_v1_feedbacks_auto_complaints_tick.py')
                self.assertEqual(result['status'],'no_due_schedules')
                self.assertFalse((Path(old)/'registry_upload_runtime.sqlite3').exists())
                legacy=JsonFileFeedbacksAutoComplaintsStore(Path(old),now_factory=lambda:datetime.now(timezone.utc)-timedelta(days=2))
                legacy.save_schedules([dict(id='legacy-due',enabled=True,local_time_hhmm='00:00')])
                with wb() as (upstream,rows,effects,gets):
                    due,_=run_cli(Path(old),'sheet_vitrina_v1_feedbacks_auto_complaints_tick.py',
                        WB_API_TOKEN='synthetic-loopback',WB_FEEDBACKS_API_BASE_URL=upstream)
                    self.assertEqual(due['status'],'started')
                    self.assertEqual(legacy.get_run(due['started_runs'][0]['run_id'])['status'],'no_new_feedbacks')
                    self.assertTrue(gets);self.assertFalse(effects)
            unit=(ROOT/'artifacts/registry_upload_http_entrypoint/systemd/wb-core-feedbacks-auto-complaints-tick.service').read_text()
            self.assertNotIn('wb-core-registry-http.service',unit)

    def test_actual_complaints_worker_manual_scheduled_lost_reply(self):
        from apps import feedbacks_complaints_isolation_smoke as fixture
        from apps.sheet_vitrina_v1_feedbacks_auto_complaints_smoke import FakeFeedbacksBlock,FakeAiBlock,_row
        from packages.application import feedback_complaints_dispatch as dispatch
        from packages.application import secondary_service_entrypoints as factories
        from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import JsonFileFeedbacksAutoComplaintsStore
        real_factory=factories.complaints_service_entrypoint
        with TemporaryDirectory() as tmp,fixture.simulator() as (upstream,effects),loopback_only(),patch.dict(os.environ,{'SELLER_PORTAL_CANONICAL_SUPPLIER_ID':'fixture'}):
            runtime=Path(tmp);owner=user(runtime);source=fixture.fixture(runtime,upstream)
            manual=source.submit_selected(fixture.body('manual-cli','manual-cli-key'))
            store=JsonFileFeedbacksAutoComplaintsStore(runtime,now_factory=lambda:datetime.now(timezone.utc)-timedelta(days=2))
            store.save_schedules([dict(id='scheduled',enabled=True,local_time_hhmm='00:00')])
            def factory(path):
                app=real_factory(path)
                app.feedbacks_complaints_block.status_sync_runner=source.status_sync_runner
                fixture.block_holder[:]=[app.feedbacks_complaints_block]
                when=(datetime.fromisoformat(store.get_run(scheduled)['due_at'].replace('Z','+00:00'))-timedelta(hours=2)).isoformat()
                app.feedbacks_auto_complaints_block.feedbacks_block=FakeFeedbacksBlock([_row('automatic-cli',when,1)])
                app.feedbacks_auto_complaints_block.feedbacks_ai_block=FakeAiBlock({'automatic-cli':'yes'})
                return app
            def worker():
                with patch.object(factories,'complaints_service_entrypoint',side_effect=factory),patch.object(sys,'argv',['worker','--runtime-dir',str(runtime),'--once']),redirect_stdout(io.StringIO()):
                    runpy.run_path(str(ROOT/'apps/feedbacks_complaints_worker.py'),run_name='__main__')
            queue=dispatch.ComplaintDispatch(runtime)
            with closing(sqlite3.connect(owner.db_path)) as writer:
                writer.execute('BEGIN IMMEDIATE')
                tick,_=run_cli(runtime,'sheet_vitrina_v1_feedbacks_auto_complaints_tick.py')
                scheduled=tick['started_runs'][0]['run_id']
                with observed(runtime) as proof:
                    with fixture.dom_transport(upstream,runtime,lose=True):worker()
                    self.assertEqual(effects,['manual-cli'])
                    with queue.connect() as local:local.execute('UPDATE jobs SET ready_after=0')
                    with fixture.dom_transport(upstream,runtime):worker()
                    self.assertEqual(effects,['manual-cli','automatic-cli'],(queue.status(),store.get_run(scheduled)))
                    self.assertEqual(queue.status()['pending'],0)
                    self.assertEqual(source.get_submit_job(manual['run_id'])['status'],'success')
                    self.assertEqual(store.get_run(scheduled)['status'],'completed')
                    with fixture.dom_transport(upstream,runtime):worker()
                    self.assertEqual(effects,['manual-cli','automatic-cli'])
                writer.rollback()
            print(json.dumps(dict(case='complaints_worker_cli',operational_write_attempts=len(proof['write_attempts']),wb_effects=effects,pending=queue.status()['pending'])))

    def test_actual_automatic_reply_worker_idle_active_restart(self):
        from apps.wb_autoanswers_runtime_test import successful_result
        from packages.application.wb_autoanswers_runtime import AutoanswersRepository
        with TemporaryDirectory() as tmp,wb() as (upstream,row,effects,gets),patch.dict(os.environ,dict(
            WB_AUTOANSWERS_FORCE_OFF='false',WB_AUTOANSWERS_EXTERNAL_IO_ENABLED='true',WB_API_TOKEN='synthetic-loopback',
            WB_FEEDBACKS_API_BASE_URL=upstream)),loopback_only():
            runtime=Path(tmp);owner=user(runtime);repo=AutoanswersRepository(runtime_dir=runtime)
            # OFF still permits GET-only discovery, but creates no publication.
            with closing(sqlite3.connect(owner.db_path)) as writer:
                writer.execute('BEGIN IMMEDIATE')
                with observed(runtime) as proof:
                    idle,_=run_cli(runtime,'wb_autoanswers_worker.py','--run-once')
                    self.assertFalse(effects)
                    repo.update_settings(master_enabled=True,mode='auto_all',actor_id='stand')
                    row['id']='automatic-isolation-review'
                    repo.upsert_feedback(row,source_stream='unanswered',run_kind='steady')
                    job=repo.enqueue_processing(row['id'],trigger_source='steady_sync',actor_id='sync')
                    repo.claim_processing_job(worker_id='synthetic-ai')
                    repo.complete_generation(job['processing_key'],result=successful_result(),worker_id='synthetic-ai')
                    active,_=run_cli(runtime,'wb_autoanswers_worker.py','--run-once')
                    self.assertEqual(len(effects),1)
                    resumed,_=run_cli(runtime,'wb_autoanswers_worker.py','--run-once')
                    self.assertEqual(repo.get_feedback(row['id'])['publications'][0]['state'],'published')
                    self.assertEqual(len(effects),1)
                writer.rollback()
            print(json.dumps(dict(case='automatic_reply_cli',operational_write_attempts=len(proof['write_attempts']),wb_post_count=len(effects),state='published')))

    def test_due_timer_manual_and_actual_cycle_sources_both_orders(self):
        """A true due CLI admission crosses real search/funnel entrypoints."""
        import argparse
        import time
        from apps import feedbacks_complaints_isolation_smoke as fixture
        from apps import feedbacks_complaints_worker as worker_entry
        from apps.sheet_vitrina_v1_feedbacks_auto_complaints_smoke import FakeFeedbacksBlock,FakeAiBlock,_row
        from packages.application import feedback_complaints_dispatch as dispatch
        from packages.application.secondary_service_entrypoints import complaints_service_entrypoint
        from packages.application.sheet_vitrina_v1_feedbacks_auto_complaints import JsonFileFeedbacksAutoComplaintsStore

        for kind in ('search','funnel'):
            for source_first in (True,False):
                with self.subTest(source=kind,source_first=source_first),TemporaryDirectory() as tmp,fixture.simulator() as (upstream,effects),loopback_only(),patch.dict(os.environ,{'SELLER_PORTAL_CANONICAL_SUPPLIER_ID':'fixture'}):
                    runtime=Path(tmp);owner=user(runtime);manual=fixture.fixture(runtime,upstream)
                    receipt=manual.submit_selected(fixture.body('manual','exact-manual'))
                    store=JsonFileFeedbacksAutoComplaintsStore(runtime,now_factory=lambda:datetime.now(timezone.utc)-timedelta(days=2))
                    store.save_schedules([dict(id='due-crossing',enabled=True,local_time_hhmm='00:00')])
                    queue=dispatch.ComplaintDispatch(runtime)
                    scheduled=None
                    def due_tick():
                        nonlocal scheduled
                        tick,_=run_cli(runtime,'sheet_vitrina_v1_feedbacks_auto_complaints_tick.py')
                        self.assertEqual(tick['status'],'started')
                        scheduled=tick['started_runs'][0]['run_id']
                    def factory(path):
                        app=complaints_service_entrypoint(path)
                        app.feedbacks_complaints_block.status_sync_runner=manual.status_sync_runner
                        fixture.block_holder[:]=[app.feedbacks_complaints_block]
                        due=datetime.fromisoformat(store.get_run(scheduled)['due_at'].replace('Z','+00:00'))
                        app.feedbacks_auto_complaints_block.feedbacks_block=FakeFeedbacksBlock([_row('automatic',(due-timedelta(hours=2)).isoformat(),1)])
                        app.feedbacks_auto_complaints_block.feedbacks_ai_block=FakeAiBlock({'automatic':'yes'})
                        return app
                    class WorkerParser(argparse.ArgumentParser):
                        def parse_args(self,args=None,namespace=None):
                            # Bind only this CLI's arguments, leaving the real
                            # source collector's argv untouched in its thread.
                            return super().parse_args(['--runtime-dir',str(runtime),'--once'],namespace)
                    def worker():
                        with patch.object(worker_entry,'argparse',SimpleNamespace(ArgumentParser=WorkerParser)),patch.object(worker_entry,'complaints_service_entrypoint',side_effect=factory):
                            worker_entry.main()
                    entered=threading.Event();release=threading.Event()
                    sent=threading.Event();finish=threading.Event()
                    seen=[];errors=[];threads=[]
                    def launch(fn):
                        def checked():
                            try:fn()
                            except BaseException as exc:errors.append(exc)
                        thread=threading.Thread(target=checked);thread.start();threads.append(thread);return thread
                    def after_post(identity):
                        if identity=='manual':
                            sent.set()
                            if not source_first:self.assertTrue(finish.wait(3))
                    started=time.monotonic()
                    with closing(sqlite3.connect(owner.db_path)) as writer:
                        writer.execute('BEGIN IMMEDIATE')
                        with observed(runtime) as proof:
                            try:
                                with fixture.actual_source(kind,runtime,entered,release,seen) as source:
                                    if source_first:
                                        source_thread=launch(source);self.assertTrue(entered.wait(2))
                                        # The actual timer runs while the real
                                        # cycle source owns the seller cabinet.
                                        due_tick()
                                        with fixture.dom_transport(upstream,runtime):worker()
                                        self.assertEqual(effects,[])
                                        self.assertEqual(queue.status()['pending'],2)
                                        release.set();source_thread.join(3)
                                        with queue.connect() as local:local.execute('UPDATE jobs SET ready_after=0')
                                        with fixture.dom_transport(upstream,runtime,lose=True):worker()
                                        self.assertEqual(effects,['manual'])
                                    else:
                                        due_tick()
                                        with fixture.dom_transport(upstream,runtime,after_post=after_post):
                                            complaint_thread=launch(worker);self.assertTrue(sent.wait(2))
                                            source_thread=launch(source)
                                            ticket_path=fixture.guard.seller_portal_automation_lock_path(runtime).with_suffix('.waiters.json')
                                            deadline=time.monotonic()+1.5
                                            while time.monotonic()<deadline:
                                                tickets=json.loads(ticket_path.read_text()) if ticket_path.exists() else {}
                                                if any(item.get('priority')==0 for item in tickets.values()):break
                                                time.sleep(0.01)
                                            self.assertTrue(any(item.get('priority')==0 for item in tickets.values()),tickets)
                                            self.assertFalse(entered.is_set())
                                            finish.set();self.assertTrue(entered.wait(2))
                                            self.assertEqual(effects,['manual'])
                                            complaint_thread.join(2)
                                            self.assertFalse(complaint_thread.is_alive())
                                            release.set();source_thread.join(3)
                                self.assertFalse(errors,errors)
                                self.assertEqual(seen,[kind])
                                # Fresh worker reconstructs exact accepted IDs;
                                # source-first includes a lost manual POST reply.
                                with queue.connect() as local:local.execute('UPDATE jobs SET ready_after=0')
                                with fixture.dom_transport(upstream,runtime):worker()
                                self.assertEqual(effects,['manual','automatic'])
                                self.assertEqual(queue.status()['pending'],0)
                                self.assertEqual(manual.get_submit_job(receipt['run_id'])['status'],'success')
                                self.assertEqual(store.get_run(scheduled)['status'],'completed')
                                repeat,_=run_cli(runtime,'sheet_vitrina_v1_feedbacks_auto_complaints_tick.py')
                                self.assertEqual(repeat['status'],'no_due_schedules')
                                with fixture.dom_transport(upstream,runtime):worker()
                                self.assertEqual(effects,['manual','automatic'])
                            finally:
                                finish.set();release.set()
                                for thread in threads:thread.join(4)
                                self.assertTrue(all(not thread.is_alive() for thread in threads))
                        writer.rollback()
                    print(json.dumps(dict(case='due_timer_cycle_source',source=kind,source_first=source_first,
                        elapsed_seconds=round(time.monotonic()-started,3),operational_write_attempts=len(proof['write_attempts']),
                        wb_effects=effects,pending=queue.status()['pending'],scheduled_id=scheduled,manual_id=receipt['run_id'])))

    def test_real_review_sync_HTTP_manual_reply_worker_lost_response(self):
        from apps.registry_upload_http_entrypoint_auth_smoke import _password_hash
        from apps.wb_autoanswers_runtime_test import successful_result
        from packages.business_time import business_date_iso
        from packages.application.registry_upload_db_backed_runtime import _SCHEMA_READY_KEYS
        from packages.application.wb_autoanswers_runtime import AutoanswersRepository
        auth=dict(WB_CORE_WEB_AUTH_REQUIRED='1',WB_CORE_WEB_AUTH_USERNAME='bootstrap',
            WB_CORE_WEB_AUTH_PASSWORD_HASH=_password_hash('synthetic-bootstrap'),WB_CORE_WEB_AUTH_SESSION_SECRET='synthetic-isolation',
            WB_AUTOANSWERS_FORCE_OFF='false',WB_AUTOANSWERS_EXTERNAL_IO_ENABLED='true',WB_API_TOKEN='synthetic-loopback',
            SELLER_PORTAL_CANONICAL_SUPPLIER_ID='fixture')
        with TemporaryDirectory() as tmp,wb() as (upstream,row,effects,gets),patch.dict(os.environ,dict(auth,WB_FEEDBACKS_API_BASE_URL=upstream)),loopback_only():
            runtime=Path(tmp);owner=user(runtime);user(runtime,'denied',['prices'])
            with http_app(runtime) as (base,app):
                repo=app.autoanswers_repository
                repo.update_settings(master_enabled=True,mode='manual',actor_id='bootstrap')
                _SCHEMA_READY_KEYS.clear()
                with closing(sqlite3.connect(owner.db_path)) as writer:
                    writer.execute('BEGIN IMMEDIATE')
                    with observed(runtime) as proof:
                        # This is the deployed GET-only CLI, in a fresh process.
                        (runtime/'synthetic.env').write_text('WB_API_TOKEN=synthetic-loopback\nWB_FEEDBACKS_API_BASE_URL='+upstream+'\n')
                        sync,_=run_cli(runtime,'wb_autoanswers_readonly.py','--env-file',str(runtime/'synthetic.env'),'--operation','steady','--page-size','100','--max-pages','1','--min-request-interval-seconds','0',WB_AUTOANSWERS_FORCE_OFF='true')
                        self.assertEqual(repo.get_feedback(row['id'])['id'],row['id'])
                        actor=login(base,'operator')
                        denied=login(base,'denied')
                        http_call(denied,base,'/v1/sheet-vitrina-v1/feedbacks/local',expected=403)
                        http_call(denied,base,'/v1/sheet-vitrina-v1/feedbacks/autoanswers/manual/generate',
                            dict(feedback_id=row['id'],content_version=1),expected=403)
                        review_date = business_date_iso(datetime.fromisoformat(row['createdDate']))
                        listing = http_call(actor, base, f'/v1/sheet-vitrina-v1/feedbacks?date_from={review_date}&date_to={review_date}&is_answered=all')
                        self.assertEqual([item['feedback_id'] for item in listing['rows']], [row['id']])
                        http_call(actor,base,'/v1/sheet-vitrina-v1/feedbacks/local')
                        generated=http_call(actor,base,'/v1/sheet-vitrina-v1/feedbacks/autoanswers/manual/generate',dict(feedback_id=row['id'],content_version=1),expected=202)
                        job=generated['job'];key=job['processing_key']
                        repo.claim_processing_job(worker_id='synthetic-ai')
                        repo.complete_generation(key,result=successful_result(),worker_id='synthetic-ai')
                        def edit_and_approve(text, expected):
                            edited = http_call(actor, base, '/v1/sheet-vitrina-v1/feedbacks/autoanswers/manual/edit',
                                dict(processing_key=key, reply=text), expected=202)
                            return http_call(actor, base, '/v1/sheet-vitrina-v1/feedbacks/autoanswers/review/approve',
                                dict(processing_key=key, confirmed=True, reply_sha256=edited['job']['manual_reply_sha256']),
                                expected=expected)

                        rejected = edit_and_approve('Спасибо за отзыв!', expected=409)
                        self.assertEqual(rejected['code'], 'owner_final_validation_invalid')
                        self.assertEqual(effects, [])
                        reply = 'Здравствуйте. Спасибо, что отметили удобство товара.'
                        edit_and_approve(reply, expected=202)
                        # The true worker CLI uses native official API adapters and
                        # a native queue. Only AI generation above was substituted.
                        first,_=run_cli(runtime,'wb_autoanswers_worker.py','--run-once')
                        self.assertEqual(len(effects),1,(first,repo.get_feedback(row['id'])))
                        second,_=run_cli(runtime,'wb_autoanswers_worker.py','--run-once')
                        fresh=AutoanswersRepository(runtime_dir=runtime)
                        self.assertEqual(fresh.get_feedback(row['id'])['publications'][0]['state'],'published')
                        self.assertEqual(effects, [dict(id=row['id'], text=reply)])
                        receipt=http_call(actor,base,'/v1/sheet-vitrina-v1/operations/feedback?domain=feedback_reply&native_id='+parse.quote(key))
                        self.assertTrue(receipt['operation']['external_confirmed'],receipt)
                    writer.rollback()
                self.assertGreater(len(proof['opens']),0)
                print(json.dumps(dict(case='reviews_http_cli',operational_write_attempts=len(proof['write_attempts']),wb_post_count=len(effects),wb_get_count=len(gets))))


if __name__=='__main__':
    if len(sys.argv)>1 and sys.argv[1]=='--probe-cli':child_probe()
    else:unittest.main()
