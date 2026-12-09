"""Passive ownership of the exact cleaner file, without opening SQLite.

The external shadow-build inode witness survives runtime restoration. Together
with the completed local-authority transfer it identifies the active producer;
it does not validate business rows or replace CleanerStore's read/write guards.
No schema, sidecar, lockfile or admission is created by this status check.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import uuid

from packages.contracts.search_cluster_cleaner import CleanerError

OWNER = "search_cluster_cleaner_active_store"
CONTRACT = "wb_core_cleaner_storage_registration_v1"
MAX_METADATA_BYTES = 16 * 1024 * 1024


def _resolved(path: Path) -> Path:
    try:
        return path.resolve(strict=True)
    except RuntimeError as exc:
        # pathlib before Python 3.13 reports symlink loops as RuntimeError.
        raise ValueError("cyclic cleaner registration path") from exc


def _regular(path: Path):
    if not path.is_absolute() or _resolved(path) != path:
        raise ValueError("non-canonical cleaner registration path")
    value = path.lstat()
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise ValueError("cleaner registration requires a single-link regular file")
    return value


def _json(path: Path):
    _regular(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if os.fstat(stream.fileno()).st_size > MAX_METADATA_BYTES:
            raise ValueError("oversized cleaner registration metadata")
        raw = stream.read(MAX_METADATA_BYTES + 1)
    if len(raw) > MAX_METADATA_BYTES:
        raise ValueError("oversized cleaner registration metadata")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("invalid cleaner registration metadata")
    return value


@contextmanager
def _existing_lock(path: Path):
    before = _regular(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        opened = os.fstat(descriptor)
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError("cleaner lock changed")
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield
        after = _regular(path)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise ValueError("cleaner lock replaced")
    finally:
        os.close(descriptor)


def registered_cleaner_store(
    path: Path, *, runtime: Path, admission_dir: Path,
    scanned_stat: os.stat_result | None = None,
) -> bool:
    """Recognize only a completed local cutover and its externally sealed inode.

    Missing/busy storage locks, pending transfers and uncertainty remain
    unregistered. The existing storage lock is shared; the dispatch writer lock
    is never acquired. This observation grants no write or integrity admission.
    """
    try:
        path, runtime, admission_dir = Path(path), Path(runtime), Path(admission_dir)
        # This is only a cheap candidate filter, never a registration pattern.
        if (re.fullmatch(r"cleaner-shadow-[0-9a-f]{32}\.sqlite3", path.name) is None
                or path.parent != runtime
                or _resolved(runtime) != runtime
                or _resolved(admission_dir) != admission_dir):
            return False
        before = _regular(path)
        if scanned_stat is not None and (
            not stat.S_ISREG(scanned_stat.st_mode) or scanned_stat.st_nlink != 1
            or (scanned_stat.st_dev, scanned_stat.st_ino) != (before.st_dev, before.st_ino)
        ):
            return False
        from packages.application.search_cluster_cleaner_admission import AdmissionGuard
        from packages.application.search_cluster_cleaner_store import CleanerStore
        from packages.application.storage_registry import StoreRegistry

        store = CleanerStore(StoreRegistry(runtime), admission_dir=admission_dir)
        guard = AdmissionGuard(admission_dir, store)
        # Ownership transfers take this lock exclusively. Ordinary cleaner
        # reads/writes share it; do not take writer.lock, whose nonblocking
        # dispatch guard must never contend with a passive storage scan.
        with _existing_lock(runtime / "cleaner-storage.lock"):
            manifest = _json(store.manifest_path)
            marker = _json(runtime / "cleaner_storage_transition.json")
            journal = _json(admission_dir / "cleaner-storage-transition.json")
            external = _json(guard.path)
            build = _json(admission_dir / "cleaner-shadow-build.json")
            receipt = _json(runtime / "cleaner_shadow_receipt.json")
            token = uuid.UUID(hex=build["id"]).hex
            if (path.name != "cleaner-shadow-" + token + ".sqlite3"
                    or manifest.get("version") != 1
                    or manifest.get("state") != "cutover"
                    or manifest.get("audit_mode") != "local"
                    or not manifest.get("audit_generation")
                    or not manifest.get("audit_accounts")
                    or manifest.get("path") != path.name
                    or manifest.get("admission_dir") != str(admission_dir)
                    or marker.get("pending") is not False
                    or marker.get("transition_id") != manifest.get("transition_id")
                    or marker.get("admission_dir") != str(admission_dir)
                    or journal.get("phase") != "done"
                    or journal.get("kind") != "localize"
                    or journal.get("source") != str(path)
                    or journal.get("destination") != str(path)
                    or journal.get("generation") != manifest["audit_generation"]
                    or external.get("storage_owner") != manifest
                    or external.get("storage_path") != str(path)
                    or build.get("stage_inode") != [before.st_dev, before.st_ino]
                    or build.get("binding", {}).get("admission") != str(admission_dir)
                    or build.get("ready_receipt") != receipt
                    or receipt.get("path") != path.name
                    or receipt.get("digest") != manifest.get("digest")):
                return False
            # Reuse the domain's authority/transition contracts, without its
            # session helper (which opens lockfiles for creation and SQLite).
            guard._load()
            guard._verify_storage_transition()
            verified, sealed = store._verified_owner()
            if (verified != manifest or store.path != path
                    or sealed.get("storage_owner") != external.get("storage_owner")
                    or sealed.get("storage_path") != external.get("storage_path")):
                return False
            after = _regular(path)
            # Keep the scanner's measured row bound to the same externally
            # witnessed inode, even if the path was replaced during lookup.
            return (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, CleanerError):
        return False
