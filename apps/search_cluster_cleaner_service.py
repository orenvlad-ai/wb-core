#!/usr/bin/env python3
"""Independent cleaner HTTP/worker lifecycle. No worker belongs to Registry HTTP."""

from dataclasses import replace
import argparse
import os
import signal
from pathlib import Path
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.registry_upload_http_entrypoint_live import start_cleaner_contour
from packages.adapters.registry_upload_http_entrypoint import (
    build_registry_upload_http_server,
    load_registry_upload_http_entrypoint_config,
)
from packages.application.secondary_worker_release import CLEANER, startup_identity, publish_startup, release_complete
from packages.application.secondary_service_entrypoints import cleaner_service_entrypoint
from packages.application.business_data_procedure_admission import (
    initialize_admission,
    business_write_is_blocked,
    admitted_write,
)
from packages.application.search_cluster_cleaner_web import STAGE_E_CONFIG_PATH
from packages.application.search_cluster_cleaner_lifecycle import dedicated_service_lease


def maintain_inputs(cleaner, stop, admission_dir=None, identity=None):
    """Refresh the read-only common SKU snapshot; audit is already local."""
    from packages.application.search_cluster_cleaner_authority import (
        CleanerAuthority,
        SNAPSHOT_REFRESH_SECONDS,
    )

    authority = CleanerAuthority(
        admission_dir or STAGE_E_CONFIG_PATH.parent, cleaner.store
    )
    next_catalog = 0
    while not stop.is_set():
        if release_complete(identity) and not business_write_is_blocked(cleaner.store.registry.runtime_dir):
            if time.monotonic() >= next_catalog:
                try:
                    with admitted_write(cleaner.store.registry.runtime_dir):
                        authority.publish_catalog(cleaner.account)
                except Exception as exc:
                    print(
                        "cleaner catalog unavailable:", type(exc).__name__, flush=True
                    )
                next_catalog = time.monotonic() + SNAPSHOT_REFRESH_SECONDS
        stop.wait(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--systemd-service", action="store_true")
    parser.add_argument("--runtime-dir", type=Path)
    parser.add_argument(
        "--admission-dir", type=Path, default=STAGE_E_CONFIG_PATH.parent
    )
    parser.add_argument("--env-file", type=Path, default=Path("/opt/wb-ai/.env"))
    parser.add_argument("--port", type=int, default=8776)
    args = parser.parse_args()
    from apps.wb_fbs_warehouse_registry import _load_env_file

    identity = startup_identity() if args.systemd_service else None
    _load_env_file(args.env_file.resolve())
    os.environ["CLEANER_STAGE_E_CONFIG_PATH"] = str(
        args.admission_dir.resolve() / "stage-e-config.json"
    )
    config = load_registry_upload_http_entrypoint_config()
    if args.runtime_dir:
        config = replace(config, runtime_dir=args.runtime_dir.resolve())
    with dedicated_service_lease(args.admission_dir.resolve()):
        serve(args, config, identity)


def serve(args, config, identity):
    initialize_admission(config.runtime_dir)
    entrypoint = cleaner_service_entrypoint(config.runtime_dir)
    entrypoint.cleaner_web.service_owner = True
    cleaner = entrypoint.cleaner_web.require_service()
    if cleaner.store.audit_source_descriptor()['mode'] != 'local':
        raise RuntimeError("cleaner service requires explicit local-authority migration")
    # Reuse the established auth/session/CSRF contract. The temporary factory
    # server never accepts requests; the narrow listener exposes cleaner only.
    factory = build_registry_upload_http_server(
        replace(config, host="127.0.0.1", port=0), entrypoint=entrypoint
    )
    server = thread = worker = None
    stop = threading.Event()
    maintenance = None
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        server, thread, worker = start_cleaner_contour(
            factory,
            entrypoint,
            config.runtime_dir,
            service_owner=True,
            port=args.port,
            env_file=args.env_file,
            admission_dir=args.admission_dir,
        )
        if server is None:
            raise RuntimeError("cleaner configuration not ready")
        maintenance = threading.Thread(
            target=maintain_inputs,
            args=(cleaner, stop, args.admission_dir, identity),
            daemon=True,
        )
        maintenance.start()
        publish_startup(config.runtime_dir, CLEANER, identity)
        print(
            "cleaner service listening on 127.0.0.1:" + str(server.server_port),
            flush=True,
        )
        while thread.is_alive() and not stop.wait(1):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        if maintenance:
            maintenance.join(5)
        if worker:
            worker.close()
        if server:
            server.shutdown()
            server.server_close()
            thread.join(5)
        factory.server_close()


if __name__ == "__main__":
    main()
