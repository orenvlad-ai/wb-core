"""Durable complaint execution queue. Native job IDs remain the public receipts.

The queue owns execution, never catalog/cycle transactions. A process flock is
held during a job; its death releases ownership, retaining the exact request.
External writes additionally require the durable per-feedback intent below.
"""

from __future__ import annotations
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import fcntl
import hashlib
import json
import os
import sqlite3
import time

from packages.application.business_data_write_barrier import barrier_status

MAX_PENDING = 128
DEFAULT_WAIT_SECONDS = 120


class ComplaintDeferred(RuntimeError):
    pass


@contextmanager
def _owner_gate(runtime, *, exclusive=False):
    runtime = Path(runtime)
    runtime.mkdir(parents=True, exist_ok=True)
    with (runtime / ".feedbacks-complaints-owner.lock").open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield


class ComplaintDispatch:
    def __init__(self, runtime_dir):
        self.runtime_dir = Path(runtime_dir)
        self.path = self.runtime_dir / "feedbacks_complaints_dispatch.sqlite3"

    @contextmanager
    def connect(self):
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs (
              sequence INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT UNIQUE NOT NULL,
              kind TEXT NOT NULL, payload TEXT NOT NULL, digest TEXT NOT NULL,
              state TEXT NOT NULL DEFAULT 'queued', reason TEXT NOT NULL DEFAULT '',
              created REAL NOT NULL, updated REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, ready_after REAL NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS selections (operation_id TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS effects (
              feedback_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL, state TEXT NOT NULL,
              evidence TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL);
            """)
            if "ready_after" not in {
                row[1] for row in db.execute("PRAGMA table_info(jobs)")
            }:
                db.execute(
                    "ALTER TABLE jobs ADD COLUMN ready_after REAL NOT NULL DEFAULT 0"
                )
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def enqueue(self, operation_id, kind, payload):
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha256((kind + "\n" + encoded).encode()).hexdigest()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute(
                "SELECT * FROM jobs WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if prior:
                if prior["digest"] != digest:
                    raise ValueError("complaint_operation_identity_conflict")
                return dict(prior)
            if barrier_status(self.runtime_dir)["active"]:
                raise ComplaintDeferred("skipped_maintenance")
            if (
                db.execute(
                    "SELECT count(*) FROM jobs WHERE state != 'completed'"
                ).fetchone()[0]
                >= MAX_PENDING
            ):
                raise ValueError("complaint_queue_capacity_exceeded")
            now = time.time()
            db.execute(
                "INSERT INTO jobs(operation_id,kind,payload,digest,created,updated) VALUES (?,?,?,?,?,?)",
                (operation_id, kind, encoded, digest, now, now),
            )
            return dict(
                db.execute(
                    "SELECT * FROM jobs WHERE operation_id=?", (operation_id,)
                ).fetchone()
            )

    def accept_native(self, operation_id, kind, payload, persist):
        """Reserve before native write; repair a lost cross-file commit by ID.

        No rejected admission can first consume a native receipt. The native
        receipt is durable authority if either local acknowledgment is lost.
        """
        from packages.application.business_data_procedure_admission import (
            admitted_write,
        )

        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha256((kind + "\n" + encoded).encode()).hexdigest()
        with (
            admitted_write(self.runtime_dir),
            _owner_gate(self.runtime_dir),
            self.connect() as db,
        ):
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM jobs WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if existing:
                if existing["digest"] != digest:
                    raise ValueError("complaint_operation_identity_conflict")
                return persist()
            require_send_owner(self.runtime_dir)
            if not isolated(self.runtime_dir):
                raise ComplaintDeferred("complaint_owner_not_isolated")
            if (
                db.execute(
                    "SELECT count(*) FROM jobs WHERE state!='completed'"
                ).fetchone()[0]
                >= MAX_PENDING
            ):
                raise ValueError("complaint_queue_capacity_exceeded")
            now = time.time()
            db.execute(
                "INSERT INTO jobs(operation_id,kind,payload,digest,created,updated) VALUES (?,?,?,?,?,?)",
                (operation_id, kind, encoded, digest, now, now),
            )
            return persist()

    def import_accepted(self, operation_id, kind, payload, *, created_at=None):
        """Repair an accepted native ID only while this owner may write."""
        from packages.application.business_data_procedure_admission import (
            MaintenanceAdmissionBlocked,
            admitted_write,
        )

        try:
            with admitted_write(self.runtime_dir), _owner_gate(self.runtime_dir):
                if isolated(self.runtime_dir):
                    self._import_accepted(
                        operation_id, kind, payload, created_at=created_at
                    )
        except MaintenanceAdmissionBlocked:
            # HTTP duplicates still return their native receipt. The worker
            # repairs the same missing queue row after this window resumes.
            return

    def _import_accepted(self, operation_id, kind, payload, *, created_at=None):
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha256((kind + "\n" + encoded).encode()).hexdigest()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT digest FROM jobs WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if existing:
                if existing["digest"] != digest:
                    raise ValueError("complaint_operation_identity_conflict")
                return
            now = time.time()
            try:
                original = datetime.fromisoformat(created_at)
                created = min(original.timestamp(), now) if original.tzinfo else now
            except (TypeError, ValueError, OSError, OverflowError):
                created = now
            db.execute(
                "INSERT INTO jobs(operation_id,kind,payload,digest,created,updated) VALUES (?,?,?,?,?,?)",
                (operation_id, kind, encoded, digest, created, now),
            )

    def status(self):
        if not self.path.exists():
            return {"pending": 0, "oldest_age_seconds": 0, "jobs": []}
        db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA query_only=ON")
            rows = [
                dict(row)
                for row in db.execute(
                    "SELECT operation_id,kind,state,reason,created,updated,attempts FROM jobs WHERE state != 'completed' ORDER BY created, sequence"
                )
            ]
        finally:
            db.close()
        return {
            "pending": len(rows),
            "oldest_age_seconds": max(0, time.time() - rows[0]["created"])
            if rows
            else 0,
            "wait_budget_seconds": DEFAULT_WAIT_SECONDS,
            "overdue": any(
                time.time() - row["created"] > DEFAULT_WAIT_SECONDS for row in rows
            ),
            "jobs": rows,
        }

    def retained_job_ids(self, native_ids):
        """Pure read for maintenance. The worker flock fences in-flight activity."""
        if execution_mode(self.runtime_dir) not in {"isolated", "draining", "paused"}:
            return set()
        ids = {key for key in native_ids if key}
        retained = set()
        if ids and self.path.exists():
            db = sqlite3.connect(
                self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1
            )
            try:
                db.execute("PRAGMA query_only=ON")
                retained.update(
                    key
                    for key in ids
                    if db.execute(
                        "SELECT 1 FROM jobs WHERE operation_id=? AND state!='completed'",
                        (key,),
                    ).fetchone()
                )
            finally:
                db.close()
        missing = ids - retained
        if missing:
            # A crash between the native JSON commit and queue commit leaves a
            # valid parked receipt. Recovery of queued requests happens on resume.
            for relative in NATIVE_SOURCES[:3]:
                path = self.runtime_dir / relative
                if path.exists():
                    native = json.loads(path.read_text())
                    for job in native.get("jobs", native.get("runs", [])):
                        if (
                            job.get("status") == "queued"
                            and job.get("run_id") in missing
                        ):
                            retained.add(job["run_id"])
        return retained

    def run_one(self, handlers):
        from packages.application.business_data_procedure_admission import (
            MaintenanceAdmissionBlocked,
            admitted_write,
        )

        try:
            with admitted_write(self.runtime_dir):
                return self._run_admitted(handlers)
        except MaintenanceAdmissionBlocked:
            return {"status": "waiting", "reason": "skipped_maintenance"}

    def _run_admitted(self, handlers):
        if not isolated(self.runtime_dir):
            return {"status": "waiting", "reason": "complaint_owner_not_isolated"}
        if barrier_status(self.runtime_dir)["active"]:
            return {"status": "waiting", "reason": "skipped_maintenance"}
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(
            self.runtime_dir / ".feedbacks-complaints-worker.lock",
            os.O_CREAT | os.O_RDWR,
            0o600,
        )
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"status": "waiting", "reason": "complaint_worker_busy"}
            # switch_owner uses this same flock. The pre-lock check is only
            # a fast path: owner authority must be decided while holding it.
            if not isolated(self.runtime_dir):
                return {"status": "waiting", "reason": "complaint_owner_not_isolated"}
            if barrier_status(self.runtime_dir)["active"]:
                return {"status": "waiting", "reason": "skipped_maintenance"}
            with self.connect() as db:
                row = db.execute(
                    "SELECT * FROM jobs WHERE state IN ('queued','waiting','running') AND ready_after<=? ORDER BY created, sequence LIMIT 1",
                    (time.time(),),
                ).fetchone()
                if not row:
                    return {"status": "idle"}
                job = dict(row)
                if job["kind"] not in handlers:
                    return {"status": "waiting", "reason": "handler_unavailable"}
                db.execute(
                    "UPDATE jobs SET state='running',reason='',attempts=attempts+1,updated=? WHERE operation_id=?",
                    (time.time(), job["operation_id"]),
                )
            context = {
                "operation_id": job["operation_id"],
                "kind": job["kind"],
                "payload": json.loads(job["payload"]),
            }
            token = _EXECUTION.set(context)
            try:
                require_authority(self.runtime_dir)
                handlers[job["kind"]](job["operation_id"], context["payload"])
            except ComplaintDeferred as exc:
                state, reason = "waiting", str(exc)
            except Exception as exc:
                # Retain requests, including failures and unknown responses.
                state, reason = "waiting", type(exc).__name__ + ": " + str(exc)[:240]
            else:
                state, reason = "completed", ""
            _EXECUTION.reset(token)
            with self.connect() as db:
                db.execute(
                    "UPDATE jobs SET state=?,reason=?,updated=?,ready_after=? WHERE operation_id=?",
                    (
                        state,
                        reason,
                        time.time(),
                        # Preserve the same operation and immutable selection. A busy
                        # portal must not repeatedly compete with three-hour sources.
                        time.time() + min(1800, 30 * 2 ** min(job["attempts"], 6)) if state == "waiting" else 0,
                        job["operation_id"],
                    ),
                )
            return {
                "status": state,
                "reason": reason,
                "operation_id": job["operation_id"],
            }
        finally:
            os.close(fd)

    def prepare_effect(self, feedback_id, operation_id, evidence):
        """Commit before clicking. A lost acknowledgment never permits a click."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM effects WHERE feedback_id=?", (feedback_id,)
            ).fetchone():
                return False
            now = time.time()
            db.execute(
                "INSERT INTO effects VALUES (?,?,?,?,?,?)",
                (
                    feedback_id,
                    operation_id,
                    "unconfirmed",
                    json.dumps(evidence, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return True

    def effect(self, feedback_id):
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM effects WHERE feedback_id=?", (feedback_id,)
            ).fetchone()
            return dict(row) if row else None

    def selection(self, operation_id):
        with self.connect() as db:
            row = db.execute(
                "SELECT payload,digest FROM selections WHERE operation_id=?",
                (operation_id,),
            ).fetchone()
            if not row:
                return None
            if hashlib.sha256(row["payload"].encode()).hexdigest() != row["digest"]:
                raise ComplaintDeferred("complaint_selection_corrupt")
            return json.loads(row["payload"])

    def freeze_selection(self, operation_id, selection):
        encoded = json.dumps(
            selection, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        # This internal snapshot contains per-review evidence and audit records.
        # Bound its size by the accepted window, independent of the manual job cap.
        rows = min(100_000, max(0, int(selection.get("loaded_count", 0))))
        if len(encoded.encode()) > 256 * 1024 + rows * 8192:
            raise ValueError("complaint_selection_capacity_exceeded")
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT digest FROM selections WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if existing and existing["digest"] != digest:
                raise ValueError("complaint_selection_immutable")
            db.execute(
                "INSERT OR IGNORE INTO selections VALUES(?,?,?)",
                (operation_id, encoded, digest),
            )
        return selection

    def confirm_effect(self, feedback_id, evidence):
        with self.connect() as db:
            db.execute(
                "UPDATE effects SET state='confirmed',evidence=?,updated=? WHERE feedback_id=?",
                (json.dumps(evidence, ensure_ascii=False), time.time(), feedback_id),
            )


_HANDLERS = {}


def register(runtime_dir, kind, handler):
    _HANDLERS.setdefault(str(Path(runtime_dir).resolve()), {})[kind] = handler


def drain(runtime_dir):
    queue = ComplaintDispatch(runtime_dir)
    handlers = _HANDLERS.get(str(Path(runtime_dir).resolve()), {})
    result = {"status": "idle"}
    for _ in range(MAX_PENDING):
        result = queue.run_one(handlers)
        if result["status"] != "completed":
            break
    return result


# Native journals remain at their existing paths for UI/rollback compatibility.
# Serialize their read-modify-write across the HTTP and dedicated worker process.
import threading

_NATIVE_LOCKS = {}
_NATIVE_LOCKS_MUTEX = threading.Lock()


class NativeFileLock:
    def __init__(self, path):
        self.path = Path(path)
        with _NATIVE_LOCKS_MUTEX:
            self.shared = _NATIVE_LOCKS.setdefault(
                str(self.path.resolve()), [threading.RLock(), threading.local()]
            )
        self.thread = self.shared[0]

    def __enter__(self):
        self.thread.acquire()
        local = self.shared[1]
        try:
            if not getattr(local, "depth", 0):
                self.path.parent.mkdir(parents=True, exist_ok=True)
                local.fd = os.open(
                    str(self.path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600
                )
                fcntl.flock(local.fd, fcntl.LOCK_EX)
            local.depth = getattr(local, "depth", 0) + 1
            return self
        except BaseException:
            self.thread.release()
            raise

    def __exit__(self, *args):
        local = self.shared[1]
        local.depth -= 1
        if local.depth == 0:
            os.close(local.fd)
        self.thread.release()


MODE_FILENAME = "feedbacks_complaints_owner.json"


def execution_mode(runtime_dir):
    path = Path(runtime_dir) / MODE_FILENAME
    if not path.exists():
        return "legacy"
    value = json.loads(path.read_text())
    mode = value.get("mode")
    if mode not in {"legacy", "shadow", "isolated", "paused", "draining"}:
        raise ValueError("complaint_owner_mode_invalid")
    return mode


def isolated(runtime_dir):
    return execution_mode(runtime_dir) in {"isolated", "draining"}


def require_send_owner(runtime_dir):
    if execution_mode(runtime_dir) == "draining" and _EXECUTION.get() is None:
        raise ComplaintDeferred("complaint_rollback_draining; new admissions paused")
    if execution_mode(runtime_dir) in {"shadow", "paused"}:
        raise ComplaintDeferred("complaint_owner_paused")
    if barrier_status(Path(runtime_dir))["active"]:
        raise ComplaintDeferred("skipped_maintenance")


def switch_owner(runtime_dir, mode):
    """Administrative local transition; never calls WB or deletes a receipt.

    Legacy rollback is refused while accepted requests/effects need the new
    worker. Safe rollback is paused execution plus all readable native history.
    """
    with _owner_gate(runtime_dir, exclusive=True):
        return _switch_owner(runtime_dir, mode)


def _switch_owner(runtime_dir, mode):
    if mode not in {"legacy", "shadow", "isolated", "paused", "draining"}:
        raise ValueError("complaint_owner_mode_invalid")
    runtime = Path(runtime_dir)
    runtime.mkdir(parents=True, exist_ok=True)
    fd = os.open(
        runtime / ".feedbacks-complaints-worker.lock", os.O_CREAT | os.O_RDWR, 0o600
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        from apps.seller_portal_automation_guard import current_lock_status

        cabinet = current_lock_status(runtime)
        if (
            cabinet.get("busy")
            and "complaint"
            in (
                str(cabinet.get("owner", "")) + " " + str(cabinet.get("purpose", ""))
            ).lower()
        ):
            raise ValueError("complaint_owner_transition_requires_browser_drain")
        queue = ComplaintDispatch(runtime)
        if mode == "legacy" and queue.path.exists():
            with queue.connect() as db:
                if (
                    db.execute(
                        "SELECT count(*) FROM jobs WHERE state!='completed'"
                    ).fetchone()[0]
                    or db.execute(
                        "SELECT count(*) FROM effects WHERE state!='confirmed'"
                    ).fetchone()[0]
                ):
                    raise ValueError(
                        "complaint_rollback_requires_reconciliation; use paused"
                    )
        if mode in {"isolated", "draining", "legacy"}:
            # A legacy active native record cannot bypass the shadow importer.
            for relative in NATIVE_SOURCES[:3]:
                source = runtime / relative
                if not source.exists():
                    continue
                native = json.loads(source.read_text())
                for item in native.get("jobs", native.get("runs", [])):
                    if item.get("status") not in {"queued", "running"}:
                        continue
                    with queue.connect() as db:
                        known = db.execute(
                            "SELECT 1 FROM jobs WHERE operation_id=?", (item["run_id"],)
                        ).fetchone()
                    if not known:
                        raise ValueError("complaint_shadow_import_required")
        target = runtime / MODE_FILENAME
        atomic_write_text(target, json.dumps({"mode": mode, "updated": time.time()}))
    finally:
        os.close(fd)


from contextvars import ContextVar

_EXECUTION = ContextVar("complaint_execution", default=None)
_AUTHORIZERS = {}


def bind_entrypoint(app):
    runtime = str(Path(app.runtime.runtime_dir).resolve())

    def authorize(context):
        from packages.adapters.registry_upload_http_entrypoint import (
            _web_auth_config,
            _normalize_public_allowed_sections,
        )

        expected = str(
            os.environ.get("SELLER_PORTAL_CANONICAL_SUPPLIER_ID") or ""
        ).strip()
        if not expected:
            raise ComplaintDeferred("complaint_seller_profile_unconfirmed")
        data = context["payload"]
        if context["kind"] == "status":
            return expected
        actor, account = data.get("requested_by", ""), data.get("account_id", "")
        if context["kind"] == "automatic":
            from packages.application import operator_complaint_runs

            run = app.feedbacks_auto_complaints_block.store.get_run(
                context["operation_id"]
            )
            command = (run.get(operator_complaint_runs.META) or {}).get("command") or {}
            actor, account = command.get("actor", ""), command.get("account", "")
            if not actor:
                current = app.feedbacks_auto_complaints_block.store.read()
                schedule = next(
                    (
                        item
                        for item in current["schedules"]
                        if item["id"] == data.get("id")
                    ),
                    None,
                )
                if not schedule or not schedule.get("enabled"):
                    raise ComplaintDeferred("complaint_schedule_revoked")
        if account and account != expected:
            raise ComplaintDeferred("complaint_seller_mismatch")
        if actor:
            config = _web_auth_config()
            owner = config.get("operator") or {}
            if actor == owner.get("username") and config.get("enabled"):
                return expected
            user = app.load_sheet_vitrina_runtime_user_by_username(actor)
            if not user or not user.get("is_active"):
                raise ComplaintDeferred("complaint_actor_revoked")
            role = str(user.get("role") or "")
            sections = _normalize_public_allowed_sections(
                user.get("allowed_sections"), role=role
            )
            if role not in {"admin", "operator"} or "feedbacks" not in sections:
                raise ComplaintDeferred("complaint_actor_permission_revoked")
        return expected

    _AUTHORIZERS[runtime] = authorize


def require_authority(runtime_dir, session=None):
    context = _EXECUTION.get()
    if not isolated(runtime_dir):
        if context is not None:
            raise ComplaintDeferred("complaint_execution_owner_changed")
        return
    authorize = _AUTHORIZERS.get(str(Path(runtime_dir).resolve()))
    if not context or not authorize:
        raise ComplaintDeferred("complaint_execution_authority_required")
    expected = authorize(context)
    if session is not None:
        supplier = session.get("supplier_context") or {}
        observed = {
            str(supplier.get(key) or "").strip()
            for key in (
                "current_supplier_id",
                "current_supplier_external_id",
                "analytics_supplier_id",
            )
        } - {""}
        if not session.get("ok") or observed != {expected}:
            raise ComplaintDeferred("complaint_seller_session_unconfirmed")
    return expected


NATIVE_SOURCES = (
    "feedbacks_complaints_submit_jobs/jobs.json",
    "feedbacks_complaints_status_sync_jobs/jobs.json",
    "sheet_vitrina_v1_feedbacks_auto_complaints.json",
    "sheet_vitrina_v1_feedbacks_complaints_journal.json",
)


def shadow_import(runtime_dir):
    """Import without sends; ambiguous legacy work is retained for readback.

    Auto runs without a durable selected-row manifest cannot safely reconstruct
    the original send set. Keep those IDs explicitly fenced instead of rerunning
    today's candidate selection under yesterday's acceptance.
    """
    with _owner_gate(runtime_dir, exclusive=True):
        return _shadow_import(Path(runtime_dir))


def _shadow_import(runtime):
    if execution_mode(runtime) not in {"shadow", "paused"}:
        raise ValueError("complaint_migration_requires_frozen_owner")
    queue = ComplaintDispatch(runtime)
    hashes = {}
    imported = []
    fenced = []
    for relative in NATIVE_SOURCES:
        path = runtime / relative
        if not path.exists():
            continue
        raw = path.read_bytes()
        hashes[relative] = hashlib.sha256(raw).hexdigest()
        payload = json.loads(raw)
        if "journal" in relative:
            for record in payload.get("records", []):
                identity = record.get("feedback_id")
                if not identity:
                    continue
                imported_new_history = queue.prepare_effect(
                    identity, record.get("submit_run_id") or "legacy-import", record
                )
                # Existing uncertain sends require fresh exact readback; a
                # historical import cannot promote them from local status.
                if imported_new_history and record.get("complaint_status") in {
                    "waiting_response",
                    "satisfied",
                    "rejected",
                }:
                    queue.confirm_effect(identity, record)
            continue
        automatic = "auto_complaints" in relative
        kind = (
            "automatic"
            if automatic
            else "status"
            if "status_sync" in relative
            else "manual"
        )
        for item in payload.get("runs" if automatic else "jobs", []):
            if item.get("status") not in {"queued", "running"}:
                continue
            identity = item["run_id"]
            if automatic:
                from packages.application import operator_complaint_runs

                request = item.get("dispatch_schedule") or (
                    item.get(operator_complaint_runs.META) or {}
                ).get("schedule")
                if not request:
                    request = next(
                        (
                            row
                            for row in payload.get("schedules", [])
                            if row.get("id") == item.get("schedule_id")
                        ),
                        {},
                    )
            elif kind == "manual":
                request = {
                    **(item.get("request_payload") or {}),
                    "requested_by": item.get("requested_by", ""),
                }
            else:
                request = item.get("dispatch_payload") or {}
            queue._import_accepted(
                identity, kind, request, created_at=item.get("created_at")
            )
            imported.append(identity)
            # A legacy executing run has no durable pre-click proof. Require
            # explicit migration reconciliation before granting it execution.
            if (
                item.get("status") == "running"
                or (kind == "manual" and not request.get("feedback_ids"))
                or (automatic and not request)
            ):
                with queue.connect() as db:
                    db.execute(
                        "UPDATE jobs SET state='migration_hold',reason='legacy_outcome_requires_exact_reconciliation' WHERE operation_id=?",
                        (identity,),
                    )
                fenced.append(identity)
    result = {
        "version": 1,
        "source_sha256": hashes,
        "imported_ids": imported,
        "fenced_ids": fenced,
        "created": time.time(),
        "mode": execution_mode(runtime),
    }
    atomic_write_text(
        runtime / "feedbacks_complaints_migration.json",
        json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
    )
    return result


def atomic_write_text(path, text):
    from uuid import uuid4

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temporary.exists():
            temporary.unlink()
