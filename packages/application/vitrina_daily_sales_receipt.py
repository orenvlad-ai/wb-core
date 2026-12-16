"""One bounded, read-only SQLite fence for installing an already prepared receipt.

Run the final link in a separate process. Closing *any* extra descriptor for a
database in the history process could drop that process's SQLite record locks.
No source connection, SQL, journal creation, recovery or lock upgrade here.
"""
from contextlib import ExitStack
import fcntl
from hashlib import sha256
import json
import os
import stat
import sys


def file_versions(manifest, databases, book):
    versions = {}
    paths = [manifest, *(db + suffix for db in [*databases, book]
                         for suffix in ("", "-wal", "-journal"))]
    for path in paths:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            versions[path] = None
        else:
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("invalid daily source")
            versions[path] = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    return versions


def staging_name(key):
    # Unreferenced objects are collected by the ordinary history writer on restart.
    return sha256(("pending:" + key).encode()).hexdigest() + ".json"


def _pin(stack, path, *, domain=False):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("invalid daily source")
    # Whole-file shared record locks conflict with SQLite's exclusive locks
    # without depending on private byte offsets or a specific SQLite build.
    lock = fcntl.flock if domain else fcntl.lockf
    lock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    if not os.path.samestat(info, os.lstat(path)):
        raise ValueError("daily source replaced")
    return fd


def _pin_database(stack, path):
    fd = _pin(stack, path)
    header = os.pread(fd, 20, 0)
    if header[:16] != b"SQLite format 3\x00":
        raise ValueError("invalid daily database")
    if header[18:20] == b"\x02\x02":
        # WAL writers serialize on the shared-memory file, not the main db.
        _pin(stack, path + "-shm")
        if not stat.S_ISREG(os.lstat(path + "-wal").st_mode):
            raise ValueError("invalid daily WAL")
    elif header[18:20] != b"\x01\x01":
        raise ValueError("unknown daily journal mode")


def _writer_held(writer, folder):
    probe = os.open("../writer.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    try:
        if not os.path.samestat(os.fstat(writer), os.fstat(probe)):
            return False
        try:
            fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            # An unrelated EX would also block the independent probe. Only
            # the inherited description can reaffirm that EX without waiting.
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        return False
    finally:
        os.close(probe)


def _pin_generation(locks, root, implicit):
    generation = os.path.join(root, ".storage-generation.lock")
    if not implicit or os.path.lexists(generation):
        _pin(locks, generation, domain=True)
        return
    # A fresh monolith may predate the generation lock. Its first canonical
    # cutover requires a held write barrier and a quiet warehouse. Recheck
    # under both SH locks. Never create missing infrastructure from History.
    _pin(locks, os.path.join(root, ".business-data-procedure-admission.lock"), domain=True)
    try:
        fd = os.open(os.path.join(root, ".business-data-write-barrier.json"),
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    with os.fdopen(fd, "rb") as state:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 65536:
            raise ValueError("invalid write barrier")
        barrier = json.load(state)
        if (not isinstance(barrier, dict) or barrier.get("schema_version") != "business_data_write_barrier_v1"
                or barrier.get("phase") != "released"):
            raise ValueError("cutover not excluded")


def _install(parent, writer, folder, key, sources, expected):
    if sys.platform == "linux":
        import ctypes
        import signal
        if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
            return False
    # Keep the history writer's EX open file description until after link,
    # even on abrupt parent loss. No other ownership descriptors are passed.
    if os.getppid() != parent or not _writer_held(writer, folder):
        return False
    pending = staging_name(key)
    with os.fdopen(os.open(pending, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=folder), "rb") as receipt:
        if sha256(receipt.read()).hexdigest() != key:
            return False
    manifest, databases, book = sources
    root = os.path.dirname(manifest)
    with ExitStack() as locks:
        _pin(locks, os.path.join(root, ".warehouse-functional-sync.lock"), domain=True)
        _pin_generation(locks, root, expected[manifest] is None)
        # First book creation takes the warehouse write lock above.
        book_lock = os.path.join(root, ".fbs-snapshot-accounting.lock")
        if os.path.lexists(book_lock):
            _pin(locks, book_lock, domain=True)
        for path in databases:
            _pin_database(locks, path)
        if expected[book] is not None:
            _pin_database(locks, book)
        if file_versions(*sources) != expected or os.getppid() != parent:
            return False
        os.link(pending, key + ".json", src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
    return True


if __name__ == "__main__":
    try:
        ok = _install(*json.load(sys.stdin))
    except (OSError, ValueError):
        ok = False
    sys.exit(0 if ok else 1)
