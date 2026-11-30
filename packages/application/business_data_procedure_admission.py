"""Shared admission leases for business writers; reads never provision files."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
from functools import wraps
import json
import os
import stat
from pathlib import Path
import sys
from typing import Callable, Iterator

from packages.application.business_data_write_barrier import barrier_status


LOCK_FILENAME = ".business-data-procedure-admission.lock"
_ADMITTED: ContextVar[tuple[int, str] | None] = ContextVar("business_write_admission", default=None)


class MaintenanceAdmissionBlocked(RuntimeError):
    pass


def initialize_admission(runtime_dir: Path) -> None:
    """Explicit infrastructure startup only, never a status/read operation."""
    path = Path(runtime_dir) / LOCK_FILENAME
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_mode & 0o077:
            raise RuntimeError("procedure admission lock must be private")
    finally:
        os.close(fd)


def already_admitted(runtime_dir: Path) -> bool:
    return _ADMITTED.get() == (os.getpid(), str(Path(runtime_dir).resolve()))


def business_write_is_blocked(runtime_dir: Path) -> bool:
    return not already_admitted(runtime_dir) and bool(barrier_status(runtime_dir)["active"])


class AdmissionLease:
    """One independent open-file description; transferable to a worker thread."""

    def __init__(self, runtime_dir: Path, *, independent: bool = False, _held_history_completion: bool = False, _held_fbs_recovery: bool = False, _held_fbo_close: bool = False, _held_fbo_activation: bool = False, _held_web_source_recovery: bool = False, _held_rating_history: bool = False) -> None:
        self.runtime_dir = Path(runtime_dir).resolve()
        self.pid = os.getpid()
        self.fd: int | None = None
        held_binding = None
        held_validator = None
        if _held_fbo_activation:
            from packages.application.fbo_lifecycle_activation import require_held_activation
            held_validator = require_held_activation
            held_binding = held_validator(self.runtime_dir)
        elif _held_history_completion:
            from packages.application.historical_receipt_completion import require_held_completion
            held_validator = require_held_completion
            held_binding = require_held_completion(self.runtime_dir)
        elif _held_fbo_close:
            from packages.application.current_fbo_supply_close_apply import require_held_current_fbo
            held_validator = require_held_current_fbo
            held_binding = held_validator(self.runtime_dir)
        elif _held_fbs_recovery:
            from packages.application.fbs_scoped_lifecycle_production import require_held_scoped_recovery
            held_validator = require_held_scoped_recovery
            held_binding = require_held_scoped_recovery(self.runtime_dir)
        elif _held_rating_history:
            from apps.rating_star_history_apply import require_held_rating_history
            held_validator = require_held_rating_history
            held_binding = held_validator(self.runtime_dir)
        elif _held_web_source_recovery:
            from apps.web_vitrina_web_source_publication import require_held_source_recovery
            held_validator = require_held_source_recovery
            held_binding = held_validator(self.runtime_dir)
        elif business_write_is_blocked(self.runtime_dir):
            raise MaintenanceAdmissionBlocked("skipped_maintenance")
        inherited_authority = already_admitted(self.runtime_dir)
        if inherited_authority and not independent:
            return
        path = self.runtime_dir / LOCK_FILENAME
        # Preserve pre-infrastructure compatibility. A pause preflight requires
        # the explicitly initialized lock and the new HTTP readiness contract.
        if not path.exists():
            return
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_mode & 0o077:
                raise MaintenanceAdmissionBlocked("admission_lock_not_private")
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | (fcntl.LOCK_NB if (_held_web_source_recovery or _held_rating_history) else 0))
            except BlockingIOError:
                raise MaintenanceAdmissionBlocked('source-recovery-admission-busy') from None
            if held_binding is not None:
                if held_validator(self.runtime_dir) != held_binding:
                    raise MaintenanceAdmissionBlocked("history_completion_hold_changed")
            elif not inherited_authority and bool(barrier_status(self.runtime_dir)["active"]):
                raise MaintenanceAdmissionBlocked("skipped_maintenance")
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd

    @classmethod
    def held_historical_receipt_completion(cls, runtime_dir: Path):
        """Only the registered exact held-tail scope can obtain this real SH."""
        return cls(runtime_dir, independent=True, _held_history_completion=True)

    @classmethod
    def held_scoped_fbs_recovery(cls, runtime_dir: Path):
        """Only the registered held FBS owner may enter this independent lease."""
        return cls(runtime_dir, independent=True, _held_fbs_recovery=True)

    @classmethod
    def held_current_fbo_close(cls, runtime_dir: Path):
        """Independent lease for the registered current FBO supply owner only."""
        return cls(runtime_dir, independent=True, _held_fbo_close=True)

    @classmethod
    def held_fbo_activation(cls, runtime_dir: Path):
        """Only the bounded activation owner can initialize the new policy."""
        return cls(runtime_dir, independent=True, _held_fbo_activation=True)

    @classmethod
    def held_web_source_recovery(cls, runtime_dir: Path):
        """Independent lease for the registered held web-source recovery."""
        return cls(runtime_dir, independent=True, _held_web_source_recovery=True)

    @classmethod
    def held_rating_history(cls, runtime_dir: Path):
        """Independent lease for the registered exact rating-history owner."""
        return cls(runtime_dir, independent=True, _held_rating_history=True)

    def close(self) -> None:
        if self.fd is not None:
            # No explicit LOCK_UN: forked copies must not unlock the parent's
            # shared open-file description. Closing drops only this reference.
            os.close(self.fd)
            self.fd = None

    @contextmanager
    def entered(self) -> Iterator[None]:
        if os.getpid() != self.pid:
            raise MaintenanceAdmissionBlocked("admission_lease_belongs_to_parent_process")
        token = _ADMITTED.set((self.pid, str(self.runtime_dir)))
        try:
            yield
        finally:
            _ADMITTED.reset(token)


@contextmanager
def admitted_write(runtime_dir: Path) -> Iterator[None]:
    lease = AdmissionLease(runtime_dir)
    try:
        with lease.entered():
            yield
    finally:
        lease.close()


def admission_idle(runtime_dir: Path) -> dict:
    """Read-only nonblocking drain proof; never creates an absent lock."""
    path = Path(runtime_dir) / LOCK_FILENAME
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        return {"ready": False, "idle": False, "reason": type(exc).__name__}
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_mode & 0o077:
            return {"ready": False, "idle": False, "reason": "lock_not_private"}
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ready": True, "idle": False, "reason": "admitted_writer_running"}
        return {"ready": True, "idle": True, "reason": ""}
    finally:
        os.close(fd)


def guarded_cli(main: Callable, *, default_runtime: str = ".runtime/registry_upload", argv=None, journal_name=None):
    """Guard a supported writer CLI before parsing constructs any writer."""
    args = sys.argv[1:] if argv is None else list(argv)
    if "--help" in args or "-h" in args:
        return main()
    runtime = os.environ.get("REGISTRY_UPLOAD_RUNTIME_DIR", default_runtime)
    for index, arg in enumerate(args):
        if arg == "--runtime-dir" and index + 1 < len(args):
            runtime = args[index + 1]
        elif arg.startswith("--runtime-dir="):
            runtime = arg.split("=", 1)[1]
    try:
        with admitted_write(Path(runtime)):
            if journal_name is None:
                return main()
            # A denied timer must emit only the native maintenance skip.
            from packages.procedure_journal import cli_scope
            with cli_scope(journal_name) as terminal:
                result = main()
                if result is not None:
                    terminal["returncode"] = int(result) if isinstance(result, int) else 1
                return result
    except MaintenanceAdmissionBlocked as exc:
        print(json.dumps({"status": "skipped_maintenance", "reason": str(exc)}))
        return 0


def guard_cli(*, default_runtime: str = ".runtime/registry_upload"):
    def decorate(function):
        journal_name = None
        if function.__module__ == "__main__" and function.__name__ == "main":
            source = Path(function.__code__.co_filename).resolve()
            if source.parent == Path(__file__).resolve().parents[2] / "apps" and source.stem.isidentifier():
                journal_name = source.stem

        @wraps(function)
        def guarded(*args, **kwargs):
            argv = kwargs.get("argv")
            if args and isinstance(args[0], (list, tuple)):
                argv = args[0]
            return guarded_cli(lambda: function(*args, **kwargs), default_runtime=default_runtime, argv=argv, journal_name=journal_name)
        return guarded
    return decorate


def thread_start_is_proven_absent(thread) -> bool:
    """CPython no-child proof; missing lifecycle evidence is conservative."""
    import threading
    limbo_lock = getattr(threading, "_active_limbo_lock", None)
    limbo = getattr(threading, "_limbo", None)
    started = getattr(thread, "_started", None)
    if limbo_lock is None or limbo is None or started is None:
        return False
    with limbo_lock:
        return not started.is_set() and thread not in limbo


def admitted_thread(runtime_dir: Path, **options):
    """Retain an independently admitted async operation through target finally."""
    import threading
    target = options.pop("target")
    args = options.pop("args", ())
    kwargs = options.pop("kwargs", {})
    lease = AdmissionLease(runtime_dir, independent=True)
    class AdmittedThread(threading.Thread):
        def abort_if_unstarted(self):
            # CPython registers a possible native child in _limbo before
            # spawning it. _started alone cannot prove no-start: start() can
            # be interrupted while waiting for that child to bootstrap.
            if not thread_start_is_proven_absent(self):
                return False
            lease.close()
            return True

        def start(self):
            try:
                return super().start()
            except BaseException:
                # Keep started/uncertain children drain-visible. Callers may
                # terminalize only when abort_if_unstarted proves no child.
                self.abort_if_unstarted()
                raise
    def run():
        try:
            with lease.entered():
                target(*args, **kwargs)
        finally:
            lease.close()
    try:
        from packages.procedure_journal import worker
        target = worker(target)
        return AdmittedThread(target=run, **options)
    except BaseException:
        lease.close()
        raise


def admitted_status(runtime_dir: Path, *, live_reader: Callable, cached_reader: Callable):
    """Status remains readable; optional reconciliation owns a complete lease."""
    try:
        lease = AdmissionLease(runtime_dir)
    except (MaintenanceAdmissionBlocked, OSError):
        return cached_reader()
    try:
        with lease.entered():
            return live_reader()
    finally:
        lease.close()
