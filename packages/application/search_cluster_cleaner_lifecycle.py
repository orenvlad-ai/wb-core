"""Module-only quiesce handshake: primary HTTP and the cycle remain alive."""

from contextlib import contextmanager
from pathlib import Path
import fcntl
import json
import os
import re
import time
import uuid
from packages.application.search_cluster_cleaner_authority import _atomic
from packages.application.search_cluster_cleaner_admission import process_identity, verify_dispatch_seals
from packages.contracts.search_cluster_cleaner import CleanerError

REQUEST = "cleaner-legacy-quiesce.json"
RECEIPT = "cleaner-legacy-quiesced.json"


@contextmanager
def _file_lock(path, *, busy=None):
    with path.open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if busy else 0))
        except BlockingIOError:
            raise CleanerError("cleaner_owner_busy", busy, 409) from None
        yield


def dedicated_service_lease(admission_dir):
    """Pin the dedicated parent from its ownership check through child/listener shutdown."""
    return _file_lock(Path(admission_dir) / "dedicated-service.lock",
                      busy="Отдельная служба чистки ещё владеет контуром")


def _quiesce_lock(runtime):
    return _file_lock(Path(runtime) / "cleaner-legacy-quiesce.lock")


def requested(runtime):
    path = Path(runtime) / REQUEST
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if value.get("version") != 1 or not value.get("request_id"):
        raise ValueError("invalid cleaner quiesce request")
    return value


def acknowledge(runtime):
    with _quiesce_lock(runtime):
        request = requested(runtime)
        if not request:
            return None  # The acknowledged request may already have been archived.
        value = dict(
            version=1,
            request_id=request["request_id"],
            owner=process_identity(),
            listener_released=True,
            acknowledged_at=time.time(),
        )
        _atomic(Path(runtime) / RECEIPT, value)
        return value


def request_quiesce(runtime, *, evidence, timeout=15):
    if not evidence:
        raise ValueError("quiesce evidence required")
    with _quiesce_lock(runtime):
        value = requested(runtime)
        if not value:
            value = dict(
                version=1,
                request_id=uuid.uuid4().hex,
                evidence=evidence,
                requested_at=time.time(),
            )
            _atomic(Path(runtime) / REQUEST, value)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        receipt = Path(runtime) / RECEIPT
        with _quiesce_lock(runtime):
            result = json.loads(receipt.read_text()) if receipt.exists() else {}
            if result.get("request_id") == value["request_id"] and result.get(
                "listener_released"
            ):
                return result
        time.sleep(0.1)
    raise TimeoutError("legacy cleaner has not acknowledged quiesce")


def parent_released(runtime, identity):
    try:
        request = requested(runtime)
        receipt = json.loads((Path(runtime) / RECEIPT).read_text())
        return bool(
            request
            and receipt.get("request_id") == request["request_id"]
            and receipt.get("owner") == identity
            and receipt.get("listener_released") is True
        )
    except (OSError, ValueError, TypeError):
        return False


def _verify_return_owner(store, guard, transition_id):
    from packages.application.search_cluster_cleaner_migration import _transition, _transition_paths

    marker_path, _ = _transition_paths(store, guard)
    journal = _transition(store, guard)
    manifest = store._verified_owner_manifest()
    marker = json.loads(marker_path.read_text()) if marker_path.exists() else {}
    state = guard._load()
    operational = str(store.registry.resolve("operational"))
    if (not journal or journal.get("kind") != "rollback" or journal.get("phase") != "done"
            or journal.get("id") != transition_id or journal.get("destination") != operational
            or not manifest or manifest.get("transition_id") != transition_id
            or manifest.get("state") != "rollback" or manifest != journal.get("result")
            or marker.get("pending") is not False or marker.get("transition_id") != transition_id
            or marker.get("admission_dir") != str(guard.directory)
            or manifest.get("admission_dir") != str(guard.directory)
            or state.get("storage_owner") != manifest or state.get("storage_path") != operational
            or str(store.path) != operational):
        raise CleanerError("rollback_not_confirmed", "Нужна завершённая квитанция отката в operational", 409)
    if not state["hold"] or state.get("manual_capability") or state.get("owner"):
        raise CleanerError("external_hold", "Нужен закрытый внешний допуск без владельца", 409)
    with store.read() as conn:
        conn.execute("BEGIN")
        settings = conn.execute("SELECT generation FROM cleaner_settings WHERE account=?", (state["account"],)).fetchone()
        if not settings or settings[0] != state["generation"]:
            raise CleanerError("generation_mismatch", "Не подтверждено поколение operational", 409)
        verify_dispatch_seals(state, conn)
        dispatched = conn.execute("SELECT count(*) FROM cleaner_write_operations WHERE account=? AND dispatch_count=1",
                                  (state["account"],)).fetchone()[0]
        if dispatched != len(state["seals"]):
            raise CleanerError("restore_journal_gap", "Внешние допуски не покрывают все отправки operational", 409)


def _verify_dedicated_stopped(guard):
    from packages.application.search_cluster_cleaner_web import STAGE_E_CONFIG_PATH

    if Path("/run/systemd/system").is_dir() or guard.directory == STAGE_E_CONFIG_PATH.parent:
        from apps.secondary_worker_deploy import unit_state
        from packages.application.secondary_worker_release import CLEANER
        if unit_state(CLEANER)["ActiveState"] != "inactive":
            raise CleanerError("dedicated_service_alive", "Сначала остановите отдельную службу чистки", 409)
    health = guard.directory / "self-service-worker-health.json"
    if health.exists():
        worker = json.loads(health.read_text())
        if worker.get("service_owner") is True:
            for owner in (worker["identity"], worker["supervisor_identity"]):
                if process_identity(owner["pid"]) == owner:
                    raise CleanerError("dedicated_service_alive", "Отдельный исполнитель или его supervisor ещё работает", 409)


def _verify_handshake(request, receipt, request_id):
    owner = receipt.get("owner", {})
    if (request.get("version") != 1 or request.get("request_id") != request_id
            or not request.get("evidence") or not request.get("requested_at")
            or receipt.get("version") != 1 or receipt.get("request_id") != request_id
            or receipt.get("listener_released") is not True or not receipt.get("acknowledged_at")
            or not isinstance(owner, dict) or type(owner.get("pid")) is not int or owner["pid"] <= 0
            or not isinstance(owner.get("start"), str) or not owner["start"]):
        raise CleanerError("quiesce_not_confirmed", "Нет подтверждения освобождения прежнего listener", 409)


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prepare_legacy_return(store, guard, *, transition_id, request_id, evidence, hook=None):
    """Archive this quiesce handshake under its completed held rollback. Never starts a process."""
    from packages.application.search_cluster_cleaner_migration import _exclusive

    if (not re.fullmatch("[a-f0-9]{64}", transition_id) or not re.fullmatch("[a-f0-9]{32}", request_id)
            or not evidence.strip()):
        raise ValueError("rollback transition ID, quiesce request ID and evidence are required")
    runtime = store.registry.runtime_dir
    archive = guard.directory / ("cleaner-legacy-return-" + transition_id + ".json")
    # The parent lease and worker lease are nonblocking. No worker waits for
    # admission/storage while we wait for it to yield its process lease.
    with dedicated_service_lease(guard.directory), guard._lock(), _exclusive(store), _quiesce_lock(runtime):
        _verify_return_owner(store, guard, transition_id)
        _verify_dedicated_stopped(guard)
        prior = json.loads(archive.read_text()) if archive.exists() else None
        binding = dict(version=1, transition_id=transition_id, request_id=request_id, evidence=evidence)
        if prior is not None:
            if any(prior.get(k) != v for k, v in binding.items()):
                raise CleanerError("quiesce_identity_conflict", "Для этого отката архивирован другой запрос", 409)
            _verify_handshake(prior.get("request", {}), prior.get("receipt", {}), request_id)
        request = requested(runtime)
        if request is None and prior is not None:
            # The gate removal could have survived a process crash just before directory fsync.
            _sync_directory(runtime)
            return dict(status="prepared", **binding)
        if not request or request["request_id"] != request_id or (prior and prior["request"] != request):
            raise CleanerError("quiesce_identity_conflict", "Активный запрос quiesce не совпадает", 409)
        with _file_lock(guard.directory / "self-service-worker.lock", busy="Исполнитель чистки ещё работает"):
            receipt_path = runtime / RECEIPT
            receipt = json.loads(receipt_path.read_text()) if receipt_path.exists() else (prior or {}).get("receipt", {})
            _verify_handshake(request, receipt, request_id)
            # The external copy survives even a crash between the two removals.
            # REQUEST is the actual startup gate, so it is always removed last.
            _atomic(archive, dict(**binding, request=request, receipt=receipt))
            if hook: hook("archived")
            receipt_path.unlink(missing_ok=True)
            if hook: hook("receipt_removed")
            (runtime / REQUEST).unlink()
            _sync_directory(runtime)
            if hook: hook("gate_removed")
    return dict(status="prepared", **binding)
