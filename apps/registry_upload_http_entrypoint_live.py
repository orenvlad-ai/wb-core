"""Локальный live runner для HTTP entrypoint registry upload."""

import os
from pathlib import Path
import json
import sqlite3
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.adapters.registry_upload_http_entrypoint import (
    DEFAULT_WEB_AUTH_LOGIN_PATH,
    DEFAULT_SHEET_JOB_PATH,
    DEFAULT_SHEET_LOAD_PATH,
    DEFAULT_WB_BUYER_RECOVERY_START_PATH,
    DEFAULT_WB_BUYER_RECOVERY_FINISH_PATH,
    DEFAULT_WB_BUYER_RECOVERY_STATUS_PATH,
    DEFAULT_WB_BUYER_RECOVERY_STOP_PATH,
    DEFAULT_WB_BUYER_VIEWER_AUTH_PATH,
    DEFAULT_SELLER_PORTAL_RECOVERY_START_PATH,
    DEFAULT_SELLER_PORTAL_RECOVERY_STOP_PATH,
    DEFAULT_SELLER_PORTAL_RECOVERY_FINISH_PATH,
    DEFAULT_SELLER_PORTAL_RECOVERY_STATUS_PATH,
    DEFAULT_SELLER_PORTAL_VIEWER_AUTH_PATH,
    build_registry_upload_http_server,
    load_registry_upload_http_entrypoint_config,
    RegistryUploadHttpServer,
)
from packages.adapters.search_cluster_cleaner_http import handles as cleaner_handles
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
from packages.adapters.stock_monitor_http import start_stock_monitor_contour
from packages.adapters.max_webhook_http import start_max_webhook_contour
from packages.application.storage_registry import StoreRegistry
from packages.application.search_cluster_cleaner_web import STAGE_E_CONFIG_PATH


BUYER_LOGIN_HTTP_PORT = 8777
BUYER_LOGIN_GET_PATHS = frozenset({DEFAULT_WEB_AUTH_LOGIN_PATH, DEFAULT_WB_BUYER_RECOVERY_STATUS_PATH, DEFAULT_WB_BUYER_VIEWER_AUTH_PATH})
BUYER_LOGIN_POST_PATHS = frozenset({DEFAULT_WEB_AUTH_LOGIN_PATH, DEFAULT_WB_BUYER_RECOVERY_START_PATH, DEFAULT_WB_BUYER_RECOVERY_STOP_PATH, DEFAULT_WB_BUYER_RECOVERY_FINISH_PATH})
SELLER_LOGIN_HTTP_PORT = 8778
SELLER_START_HTTP_PORT = 8779
SELLER_LOGIN_GET_PATHS = frozenset({DEFAULT_SELLER_PORTAL_RECOVERY_STATUS_PATH, DEFAULT_SELLER_PORTAL_VIEWER_AUTH_PATH})
SELLER_LOGIN_POST_PATHS = frozenset({DEFAULT_SELLER_PORTAL_RECOVERY_STOP_PATH, DEFAULT_SELLER_PORTAL_RECOVERY_FINISH_PATH})


def start_seller_login_contours(server, *, control_port: int = SELLER_LOGIN_HTTP_PORT, start_port: int = SELLER_START_HTTP_PORT):
    """Keep slow login preflight off the serial status and viewer-auth listener."""
    primary_handler = server.RequestHandlerClass

    class SellerControlHandler(primary_handler):
        def do_DELETE(self):  # noqa: N802
            self.send_error(404)

        def do_GET(self):  # noqa: N802
            if urlsplit(self.path).path not in SELLER_LOGIN_GET_PATHS:
                self.send_error(404)
                return
            super().do_GET()

        def do_POST(self):  # noqa: N802
            if urlsplit(self.path).path not in SELLER_LOGIN_POST_PATHS:
                self.send_error(404)
                return
            super().do_POST()

    class SellerStartHandler(primary_handler):
        def do_DELETE(self):  # noqa: N802
            self.send_error(404)

        def do_GET(self):  # noqa: N802
            self.send_error(404)

        def do_POST(self):  # noqa: N802
            if urlsplit(self.path).path != DEFAULT_SELLER_PORTAL_RECOVERY_START_PATH:
                self.send_error(404)
                return
            super().do_POST()

    control_server = RegistryUploadHttpServer(('127.0.0.1', control_port), SellerControlHandler)
    start_server = RegistryUploadHttpServer(('127.0.0.1', start_port), SellerStartHandler)
    control_thread = threading.Thread(target=control_server.serve_forever, name='seller-login-control-http', daemon=True)
    start_thread = threading.Thread(target=start_server.serve_forever, name='seller-login-start-http', daemon=True)
    control_thread.start()
    start_thread.start()
    return (control_server, control_thread), (start_server, start_thread)


def start_buyer_login_contour(server, *, port: int = BUYER_LOGIN_HTTP_PORT):
    """Serve only buyer login control/auth while the legacy listener runs long reads.

    The existing request handler and WebCore account checks remain authoritative.
    This second loopback listener is serial, so no shared entrypoint write/cache
    state is exposed to general concurrent HTTP requests.
    """
    primary_handler = server.RequestHandlerClass

    class BuyerLoginOnlyHandler(primary_handler):
        def do_DELETE(self):  # noqa: N802
            self.send_error(404)

        def do_GET(self):  # noqa: N802
            if urlsplit(self.path).path not in BUYER_LOGIN_GET_PATHS:
                self.send_error(404)
                return
            super().do_GET()

        def do_POST(self):  # noqa: N802
            if urlsplit(self.path).path not in BUYER_LOGIN_POST_PATHS:
                self.send_error(404)
                return
            super().do_POST()

    buyer_server = RegistryUploadHttpServer(('127.0.0.1', port), BuyerLoginOnlyHandler)
    buyer_thread = threading.Thread(target=buyer_server.serve_forever, name='buyer-login-http', daemon=True)
    buyer_thread.start()
    return buyer_server, buyer_thread


class CleanerWorkerSupervisor:
    """Keep the readback-only recovery worker alive with bounded restarts."""
    def __init__(self,runtime_dir:Path,*,service_owner=False,env_file=None,admission_dir=None):
        self.runtime_dir=runtime_dir
        self.process=None
        self.stopping=threading.Event()
        self.thread=threading.Thread(target=self._run,name='cleaner-worker-supervisor',daemon=True)
        self.last_exit=None
        self.last_start_at=None
        self.service_owner=service_owner
        self.env_file=Path(env_file or '/opt/wb-ai/.env')
        self.admission_dir=Path(admission_dir or '/var/lib/wb-core/search-cluster-cleaner-admission')
        self.on_quiesce=None

    def start(self):
        self._spawn()
        self.thread.start()

    def _spawn(self):
        self.process=subprocess.Popen([sys.executable,str(ROOT/'apps/search_cluster_cleaner_self_service_worker.py'),
            '--runtime-dir',str(self.runtime_dir),'--env-file',str(self.env_file),'--admission-dir',str(self.admission_dir)],stdin=subprocess.DEVNULL,close_fds=True,
            env=dict(os.environ,CLEANER_SERVICE_PROCESS='1' if self.service_owner else '0',CLEANER_STAGE_E_CONFIG_PATH=str(self.admission_dir/'stage-e-config.json')))
        self.last_start_at=time.time()

    def _run(self):
        backoff=1.0
        while not self.stopping.wait(2):
            if not self.service_owner:
                from packages.application.search_cluster_cleaner_lifecycle import requested,acknowledge
                if requested(self.runtime_dir):
                    self._stop_child()
                    if self.on_quiesce:self.on_quiesce()
                    acknowledge(self.runtime_dir)
                    return
            process=self.process
            if process is None:continue
            result=process.poll()
            if result is None:
                if time.time()-(self.last_start_at or 0)>30:backoff=1.0
                continue
            self.last_exit=result
            if self.stopping.wait(backoff):break
            try:self._spawn()
            except OSError:pass
            backoff=min(30.0,backoff*2)

    def alive(self) -> bool:
        return bool(self.process and self.process.poll() is None)

    def status(self) -> str:
        process=self.process
        if not process or process.poll() is not None:return 'down'
        try:
            value=json.loads((self.admission_dir/'self-service-worker-health.json').read_text(encoding='utf-8'))
            if value.get('pid')==process.pid:
                state=str(value.get('state') or 'down')
                # The worker refreshes busy every two seconds even during a
                # long WB call. A stale busy file proves no current admission
                # health merely because the child PID still exists.
                if time.time()-float(value.get('updated_at') or 0)<10:return state
        except (OSError,ValueError,TypeError):pass
        return 'starting'

    def close(self):
        self.stopping.set()
        self._stop_child()
        self.thread.join(timeout=5)

    def _stop_child(self):
        process=self.process
        if process and process.poll() is None:
            process.terminate()
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)


def _cleaner_contour_configured(entrypoint, runtime_dir:Path,*,config_path=None) -> bool:
    """Opt in only for the private, package-bound current manual account."""
    web=getattr(entrypoint,'cleaner_web',None)
    cleaner=getattr(web,'cleaner',None)
    if cleaner is None:return False
    try:
        from apps.search_cluster_cleaner_stage_e import _package
        config=json.loads(Path(config_path or STAGE_E_CONFIG_PATH).read_text(encoding='utf-8'))
        if set(config)!={'seller_id','account_scope','generation','owner_username','approved_package_path'}:
            return False
        if (config['seller_id']!=cleaner.account.seller_id or config['account_scope']!=cleaner.account.account_scope
                or config['generation']!=web.generation or config['owner_username']!=cleaner.owner_username):
            return False
        package_path=Path(config['approved_package_path'])
        if not package_path.is_absolute():return False
        _package(package_path,cleaner.account,web.generation)
        with cleaner.store.read() as c:
            settings=cleaner._settings(c)
            return settings['generation']==web.generation and bool(settings['baseline_ready'])
    except (OSError,ValueError,KeyError,TypeError):return False
    except Exception as exc:
        from packages.contracts.search_cluster_cleaner import CleanerError
        if isinstance(exc,CleanerError):return False
        raise


def start_cleaner_contour(server,entrypoint,runtime_dir:Path,*,service_owner=False,port=8776,env_file=None,admission_dir=None):
    """Return no listener/worker on unrelated or unconfigured registry hosts."""
    cleaner=getattr(getattr(entrypoint,'cleaner_web',None),'cleaner',None)
    if not service_owner:
        from packages.application.search_cluster_cleaner_lifecycle import requested,acknowledge
        if requested(runtime_dir):
            entrypoint.cleaner_web.service_address=('127.0.0.1',port)
            acknowledge(runtime_dir)
            return None,None,None
    if not service_owner and cleaner is not None and getattr(getattr(cleaner,'store',None),'separated',False):
        # Main HTTP owns neither the queue transactions nor a WB executor.
        entrypoint.cleaner_web.service_address=('127.0.0.1',port)
        return None,None,None
    config_path=Path(admission_dir)/'stage-e-config.json' if admission_dir else None
    if not _cleaner_contour_configured(entrypoint,runtime_dir,config_path=config_path):return None,None,None
    primary_handler=server.RequestHandlerClass
    class CleanerOnlyHandler(primary_handler):
        def do_GET(self):  # noqa: N802
            if not cleaner_handles(urlsplit(self.path).path):self.send_error(404);return
            super().do_GET()
        def do_POST(self):  # noqa: N802
            if not cleaner_handles(urlsplit(self.path).path):self.send_error(404);return
            super().do_POST()
        def do_PATCH(self):  # noqa: N802
            if not cleaner_handles(urlsplit(self.path).path):self.send_error(404);return
            super().do_PATCH()
        def do_DELETE(self):  # noqa: N802
            if not cleaner_handles(urlsplit(self.path).path):self.send_error(404);return
            super().do_DELETE()
    class CleanerOnlyServer(RegistryUploadHttpServer):
        def service_actions(self):
            # The primary server alone owns cycle wakeups. Cleaner HTTP must
            # never dispatch a pending cycle simply because it is serving.
            pass
    cleaner_server=CleanerOnlyServer(('127.0.0.1',port),CleanerOnlyHandler)
    cleaner_thread=threading.Thread(target=cleaner_server.serve_forever,name='cleaner-http',daemon=True)
    cleaner_thread.start()
    try:
        cleaner_worker=CleanerWorkerSupervisor(runtime_dir,service_owner=service_owner,env_file=env_file,admission_dir=admission_dir)
        def release_listener():
            cleaner_server.shutdown();cleaner_server.server_close();cleaner_thread.join(timeout=5)
            entrypoint.cleaner_web.service_address=('127.0.0.1',port)
        cleaner_worker.on_quiesce=release_listener
        cleaner_worker.start()
    except BaseException:
        cleaner_server.shutdown();cleaner_server.server_close();cleaner_thread.join(timeout=5)
        raise
    entrypoint.cleaner_web.worker_alive=cleaner_worker.alive
    entrypoint.cleaner_web.worker_status=cleaner_worker.status
    return cleaner_server,cleaner_thread,cleaner_worker


class FinanceCanonicalStoreBindings:
    """Keep process-visible query-only handles on both canonical stores."""

    def __init__(self, runtime_dir: Path) -> None:
        registry = StoreRegistry(Path(runtime_dir))
        manifest = registry.load(require_files=True)
        paths = tuple(
            dict.fromkeys(
                (
                    registry.resolve("finance_raw", manifest=manifest),
                    registry.resolve("operational", manifest=manifest),
                )
            )
        )
        connections: list[sqlite3.Connection] = []
        try:
            for path in paths:
                connection = sqlite3.connect(
                    f"file:{path.resolve()}?mode=ro",
                    uri=True,
                    isolation_level=None,
                    check_same_thread=False,
                )
                connection.execute("PRAGMA query_only=ON")
                if int(connection.execute("PRAGMA query_only").fetchone()[0]) != 1:
                    raise RuntimeError(
                        "canonical Finance store binding is not query-only"
                    )
                connection.execute(
                    "SELECT COUNT(*) FROM sqlite_master"
                ).fetchone()
                connections.append(connection)
        except Exception:
            for connection in reversed(connections):
                connection.close()
            raise
        self.paths = tuple(path.resolve() for path in paths)
        self._connections = connections

    def close(self) -> None:
        for connection in reversed(self._connections):
            connection.close()
        self._connections.clear()


def main() -> None:
    config = load_registry_upload_http_entrypoint_config()
    from packages.application.business_data_procedure_admission import initialize_admission
    initialize_admission(config.runtime_dir)
    activated_at_override = os.environ.get("REGISTRY_UPLOAD_ACTIVATED_AT_OVERRIDE", "").strip()
    bindings: FinanceCanonicalStoreBindings | None = None
    server = None
    cleaner_server = None
    cleaner_thread = None
    cleaner_worker = None
    buyer_server = None
    buyer_thread = None
    seller_control = None
    seller_start = None
    stock_monitor = None
    vnt_worker = None
    max_webhook = None
    try:
        entrypoint = RegistryUploadHttpEntrypoint(
            runtime_dir=config.runtime_dir,
            activated_at_factory=(
                (lambda: activated_at_override)
                if activated_at_override
                else None
            ),
        )
        bindings = FinanceCanonicalStoreBindings(config.runtime_dir)
        finished_store_value = os.environ.get("WEB_VITRINA_FINISHED_SNAPSHOT_STORE", "").strip()
        finished_store = Path(finished_store_value) if finished_store_value else None
        if finished_store is not None:
            if not finished_store.is_absolute():
                raise ValueError("finished snapshot store must be an absolute configured path")
            entrypoint.operator_jobs.enable_snapshot_admission(config.runtime_dir)
        history_store_value = os.environ.get("WEB_VITRINA_HISTORY_STORE", "").strip()
        history_store = Path(history_store_value) if history_store_value else None
        if history_store is not None and not history_store.is_absolute():
            raise ValueError("history snapshot store must be an absolute configured path")
        server = build_registry_upload_http_server(
            config,
            entrypoint=entrypoint,
            snapshot_pilot_store=finished_store,
            history_snapshot_store=history_store,
            isolate_web_reads=True,
            finished_snapshots_default=os.environ.get("WEB_VITRINA_FINISHED_SNAPSHOT_DEFAULT", "0") == "1",
        )
        stock_monitor = start_stock_monitor_contour(server)
        max_webhook = start_max_webhook_contour(config.runtime_dir)
        buyer_server, buyer_thread = start_buyer_login_contour(server)
        seller_control, seller_start = start_seller_login_contours(server)
        # The legacy 8765 listener remains independent of this opt-in contour.
        cleaner_server,cleaner_thread,cleaner_worker=start_cleaner_contour(server,entrypoint,config.runtime_dir)
        host, port = server.server_address
        print(f"registry upload http entrypoint: http://{host}:{port}{config.upload_path}")
        print(f"cost price upload endpoint: http://{host}:{port}{config.cost_price_upload_path}")
        print(f"sheet vitrina plan endpoint: http://{host}:{port}{config.sheet_plan_path}")
        print(f"sheet vitrina refresh endpoint: http://{host}:{port}{config.sheet_refresh_path}")
        print(f"sheet vitrina load endpoint: http://{host}:{port}{DEFAULT_SHEET_LOAD_PATH}")
        print(f"sheet vitrina status endpoint: http://{host}:{port}{config.sheet_status_path}")
        print(f"sheet vitrina job endpoint: http://{host}:{port}{DEFAULT_SHEET_JOB_PATH}")
        print(f"sheet vitrina operator page: http://{host}:{port}{config.sheet_operator_ui_path}")
        print(f"runtime dir: {config.runtime_dir}")
        print(
            "finance canonical store bindings: "
            + ", ".join(str(path) for path in bindings.paths)
        )
        if history_store is not None:
            from packages.application.web_vitrina_vnt_worker import VntWorker
            vnt_worker = VntWorker(history_store, config.runtime_dir)
            vnt_worker.start()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if vnt_worker is not None:
            vnt_worker.close()
        for contour in (max_webhook, stock_monitor, seller_start, seller_control):
            if contour is not None:
                contour[0].shutdown()
                contour[0].server_close()
                contour[1].join(timeout=5)
        if buyer_server is not None:
            buyer_server.shutdown()
            buyer_server.server_close()
        if buyer_thread is not None:
            buyer_thread.join(timeout=5)
        if cleaner_worker is not None:
            cleaner_worker.close()
        if cleaner_server is not None:
            cleaner_server.shutdown()
            cleaner_server.server_close()
        if cleaner_thread is not None:cleaner_thread.join(timeout=5)
        if server is not None:
            server.server_close()
        if bindings is not None:
            bindings.close()


if __name__ == "__main__":
    from packages.procedure_journal import cli_scope

    with cli_scope("registry_upload_http_entrypoint_live"):
        main()
