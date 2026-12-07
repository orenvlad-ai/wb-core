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
from packages.application.registry_upload_http_entrypoint import (
    RegistryUploadHttpEntrypoint,
)
from packages.application.business_data_procedure_admission import (
    initialize_admission,
    business_write_is_blocked,
    admitted_write,
)
from packages.application.search_cluster_cleaner_web import STAGE_E_CONFIG_PATH


def maintain_inputs_and_audit(cleaner, stop, admission_dir=None):
    """Bounded best-effort receiver traffic is independent of WB execution."""
    from packages.application.search_cluster_cleaner_authority import (
        CleanerAuthority,
        SNAPSHOT_REFRESH_SECONDS,
    )
    from packages.application.search_cluster_cleaner_audit_transport import (
        deliver_audit,
    )

    authority = CleanerAuthority(
        admission_dir or STAGE_E_CONFIG_PATH.parent, cleaner.store
    )
    next_catalog = 0
    while not stop.is_set():
        if not business_write_is_blocked(cleaner.store.registry.runtime_dir):
            if time.monotonic() >= next_catalog:
                try:
                    with admitted_write(cleaner.store.registry.runtime_dir):
                        authority.publish_catalog(cleaner.account)
                except Exception as exc:
                    print(
                        "cleaner catalog unavailable:", type(exc).__name__, flush=True
                    )
                next_catalog = time.monotonic() + SNAPSHOT_REFRESH_SECONDS
            try:
                with admitted_write(cleaner.store.registry.runtime_dir):
                    deliver_audit(cleaner.store, limit=16, budget_ms=50)
            except Exception as exc:
                print("cleaner audit pending:", type(exc).__name__, flush=True)
        stop.wait(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-dir", type=Path)
    parser.add_argument(
        "--admission-dir", type=Path, default=STAGE_E_CONFIG_PATH.parent
    )
    parser.add_argument("--env-file", type=Path, default=Path("/opt/wb-ai/.env"))
    parser.add_argument("--port", type=int, default=8776)
    args = parser.parse_args()
    from apps.wb_fbs_warehouse_registry import _load_env_file

    _load_env_file(args.env_file.resolve())
    os.environ["CLEANER_STAGE_E_CONFIG_PATH"] = str(
        args.admission_dir.resolve() / "stage-e-config.json"
    )
    config = load_registry_upload_http_entrypoint_config()
    if args.runtime_dir:
        config = replace(config, runtime_dir=args.runtime_dir.resolve())
    initialize_admission(config.runtime_dir)
    entrypoint = RegistryUploadHttpEntrypoint(runtime_dir=config.runtime_dir)
    entrypoint.cleaner_web.service_owner = True
    cleaner = entrypoint.cleaner_web.require_service()
    if not cleaner.store.separated and not cleaner.store.manifest_path.exists():
        raise RuntimeError("cleaner service requires verified separate-store cutover")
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
            target=maintain_inputs_and_audit,
            args=(cleaner, stop, args.admission_dir),
            daemon=True,
        )
        maintenance.start()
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
