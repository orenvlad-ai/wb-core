"""Disk admission budgets cover both journals, retained recovery and new work."""

from __future__ import annotations
from pathlib import Path
import shutil
from packages.contracts.search_cluster_cleaner import CleanerError

SAFETY_BYTES = 64 * 1024 * 1024


def file_bytes(path):
    path = Path(path)
    total = 0
    for p in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        try:
            total += p.stat().st_size
        except FileNotFoundError:
            pass
    return total


def storage_budget(store, *, incoming_bytes=0, item_count=0, migration=False):
    authoritative = False
    if store.separated:
        with store.read() as c:
            from packages.application.search_cluster_cleaner_audit_transport import local_authority
            authoritative = bool(local_authority(c))
    paths = {store.path} if authoritative and not migration else {store.path, store.registry.resolve("operational")}
    journals = sum(file_bytes(p) for p in paths)
    staging = store.registry.runtime_dir / "cleaner-audit-staging"
    stage_bytes = (
        sum(file_bytes(p) for p in staging.glob("*.sqlite3*") if p.is_file())
        if staging.exists()
        else 0
    )
    backlog = 0
    reservations = 0
    if store.separated:
        with store.read() as c:
            authority = local_authority(c)
            backlog = c.execute(
                "SELECT coalesce(sum(length(CAST(payload AS BLOB))),0) FROM cleaner_audit_outbox WHERE sequence>?",
                (authority['committed_sequence'] if authority else c.execute('SELECT acknowledged FROM cleaner_audit_source').fetchone()[0],)
            ).fetchone()[0]
            if c.execute(
                "SELECT 1 FROM sqlite_master WHERE name='cleaner_audit_reservations'"
            ).fetchone():
                reservations = c.execute(
                    "SELECT coalesce(sum(reserved_bytes),0) FROM cleaner_audit_reservations WHERE released=0"
                ).fetchone()[0]
    # New immutable evidence is normalized, not multiplied by the item count.
    # Six copies cover source+receiver growth, staging, WAL and both backups.
    incoming = max(0, int(incoming_bytes)) * 6 + max(0, int(item_count)) * 16384
    backup = journals * 2
    migration_copy = journals if migration else 0
    required = (
        backup
        + migration_copy
        + stage_bytes
        + backlog * 3
        + reservations
        + incoming
        + SAFETY_BYTES
    )
    free = shutil.disk_usage(store.registry.runtime_dir).free
    return dict(
        free_bytes=free,
        required_bytes=required,
        journal_bytes=journals,
        backup_bytes=backup,
        migration_copy_bytes=migration_copy,
        stage_bytes=stage_bytes,
        pending_event_bytes=backlog,
        reserved_operation_bytes=reservations,
        incoming_growth_bytes=incoming,
        safety_bytes=SAFETY_BYTES,
        sufficient=free >= required,
    )


def require_headroom(store, **kwargs):
    result = storage_budget(store, **kwargs)
    if not result["sufficient"]:
        raise CleanerError(
            "audit_storage_budget",
            "Новая работа ожидает места для журналов, резервных копий и восстановления",
            423,
        )
    return result
