#!/usr/bin/env python3
"""Create or restore a verified, module-only recovery image in the held transfer window."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.application import root_storage_policy as policy
from packages.application.change_registry_search_cluster import resolve_evidence
from packages.application.search_cluster_cleaner_admission import AdmissionGuard, verify_dispatch_seals
from packages.application.search_cluster_cleaner_migration import (
    _connect, _exclusive, _history_queries, _inventory, merge_cleaner_history,
)
from packages.application.search_cluster_cleaner_migration_size import ObjectSizes
from packages.application.search_cluster_cleaner_store import CleanerStore
from packages.application.storage_registry import StoreRegistry, generation_pin
from packages.contracts.search_cluster_cleaner import digest


OWNER = "cleaner_storage_recovery"
HOSTED = Path("/opt/wb-core-runtime/state")
GUARD_BYTES = 64 * 1024**2
MANIFEST = "recovery.json"
MEMBER = "cleaner.sqlite3.gz"
CHUNK = 1024 * 1024


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def work_directory(parent, label, members):
    """Recover only this operation's private scratch after process death."""
    directory = parent / (".cleaner-work-" + label)
    directory.mkdir(mode=0o700, exist_ok=True)
    st = directory.lstat()
    if directory.is_symlink() or not directory.is_dir() or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise ValueError("unexpected cleaner staging directory")
    lock = os.open(directory, os.O_RDONLY)
    def clear():
        children = list(directory.iterdir())
        if any(p.name not in members or p.is_symlink() or not p.is_file() for p in children):
            raise ValueError("unexpected contents in cleaner staging directory")
        for path in children:
            path.unlink()
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.fstat(lock).st_ino != directory.stat().st_ino:
            raise ValueError("cleaner staging directory changed")
        clear()
        try:
            yield directory
        finally:
            if directory.exists():
                clear()
                directory.rmdir()
                sync_dir(parent)
    finally:
        os.close(lock)


class StreamDigest:
    def __init__(self):
        self.hash = hashlib.sha256()
        self.size = 0

    def write(self, data):
        self.hash.update(data)
        self.size += len(data)
        return len(data)

    def result(self):
        return dict(bytes=self.size, sha256=self.hash.hexdigest())


def compress(source, destination):
    with source.open("rb") as src, gzip.GzipFile(filename="", fileobj=destination, mode="wb",
                                                  mtime=0, compresslevel=1) as archive:
        shutil.copyfileobj(src, archive, CHUNK)


def verify(archive_dir, target=None):
    if archive_dir.is_symlink() or (archive_dir / MANIFEST).is_symlink():
        raise ValueError("unexpected cleaner archive path")
    info = json.loads((archive_dir / MANIFEST).read_text())
    if info.get("version") != 1 or info.get("phase") not in {"before", "after"}:
        raise ValueError("unknown cleaner recovery image")
    stored = archive_dir / MEMBER
    if stored.is_symlink() or not stored.is_file():
        raise ValueError("missing cleaner archive member")
    with stored.open("rb") as src:
        if (stored.stat().st_size != info["archive"]["bytes"]
                or hashlib.file_digest(src, "sha256").hexdigest() != info["archive"]["sha256"]):
            raise ValueError("cleaner archive fingerprint differs")
    data = StreamDigest()
    with gzip.open(stored, "rb") as src:
        while piece := src.read(CHUNK):
            if data.size + len(piece) > info["image"]["bytes"]:
                raise ValueError("cleaner image too large")
            data.write(piece)
            if target is not None:
                target.write(piece)
    if data.result() != info["image"]:
        raise ValueError("restored cleaner image fingerprint differs")
    return info


def room(directory, needed, *, floor):
    if shutil.disk_usage(directory).free < floor + needed + GUARD_BYTES:
        raise ValueError("insufficient space for cleaner recovery image")


def verify_all_seals(state, db):
    verify_dispatch_seals(state, db)
    count = db.execute("SELECT count(*) FROM cleaner_write_operations WHERE account=? AND dispatch_count=1",
                       (state["account"],)).fetchone()[0]
    if count != len(state["seals"]):
        raise ValueError("the external cleaner fence is missing dispatched operations")


def history_digest(db):
    """Hash public history by row identity, independent of the physical evidence encoding."""
    checks = {}
    for table, query in _history_queries().items():
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone():
            continue
        keys = sorted((r["pk"],r["name"]) for r in db.execute(f'PRAGMA table_info("{table}")') if r["pk"])
        order = ",".join('"'+column+'"' for _,column in keys)
        rows = hashlib.sha256()
        count = 0
        for row in db.execute(f"SELECT * FROM ({query}) ORDER BY {order}"):
            value = dict(row)
            if table == "change_registry_search_cluster_readbacks":
                value["evidence_json"] = resolve_evidence(db,value["evidence_json"],value["evidence_digest"])
            for column, cell in value.items():
                if isinstance(cell, bytes):
                    value[column] = {"blob_sha256": hashlib.sha256(cell).hexdigest()}
            rows.update(digest(value).encode())
            count += 1
        if count:
            checks[table] = [count, rows.hexdigest()]
    return digest(checks)


def destination(runtime, root):
    hosted = policy._hosted_runtime_marker_present() or runtime == HOSTED
    if hosted:
        if runtime != HOSTED:
            raise ValueError("expected canonical hosted runtime")
        canonical = policy.storage_destination_root(OWNER)
        if root and root.resolve() != canonical:
            raise ValueError("expected registered cleaner backup destination")
        return canonical, True
    return (root or (runtime / "backups" / "cleaner-storage-recovery")).resolve(), False


def snapshot(runtime, admission, phase, expected_id, root=None):
    runtime = runtime.resolve()
    if not re.fullmatch("[0-9a-f]{64}", expected_id):
        raise ValueError("expected full migration identity")
    root, hosted = destination(runtime, root)
    store = CleanerStore(StoreRegistry(runtime), admission_dir=admission)
    guard = AdmissionGuard(admission, store)
    with guard._lock(), _exclusive(store), generation_pin(runtime):
        status = guard._load()
        if status["hold"] is not True or status.get("owner") is not None or status.get("manual_capability"):
            raise ValueError("external cleaner hold required")
        owner = store._verified_owner_manifest()
        marker = runtime / "cleaner_storage_transition.json"
        if marker.exists() and json.loads(marker.read_text()).get("pending") is not False:
            raise ValueError("cleaner transition still pending")
        if phase == "before":
            receipt = json.loads((runtime / "cleaner_shadow_receipt.json").read_text())
            source = (runtime / receipt["path"]).resolve()
            if (store.separated or source.parent != runtime or not source.name.startswith("cleaner-shadow-")
                    or receipt["digest"] != expected_id or receipt["source"] != str(store.path)):
                raise ValueError("expected exact shadow and legacy owner")
        else:
            if (not store.separated or not owner or owner.get("audit_mode") != "local"
                    or owner["transition_id"] != expected_id):
                raise ValueError("expected exact local-authority transition")
            source = store.path
        archive_dir = root / (phase + "-" + expected_id)
        legacy = store.registry.resolve("operational")
        with closing(_connect(source, ro=True)) as current:
            current.execute("BEGIN")
            verify_all_seals(status, current)
            inventory = _inventory(current)
            size = current.execute("PRAGMA page_count").fetchone()[0] * current.execute("PRAGMA page_size").fetchone()[0]
            with closing(_connect(legacy, ro=True)) as common:
                common.execute("BEGIN")
                history_allowance = 0
                if phase == "before":
                    if (_inventory(common) != inventory or inventory["digest"] != expected_id or
                            current.execute("SELECT receiver_generation FROM cleaner_audit_source").fetchone()[0] != receipt["receiver_generation"]):
                        raise ValueError("shadow differs from current cleaner data")
                    sizes = ObjectSizes(common)
                    history_allowance = sum(sizes.tree_bytes(t) for t in _history_queries() if t in sizes.objects)
                else:
                    store._validate_audit_source(current,owner)
                generation = store.registry.generation("operational")
                identity = dict(version=1, phase=phase, transition=expected_id, source=str(source),
                                generation=generation.generation_id, generation_epoch=generation.generation_epoch,
                                domain_digest=inventory["digest"], history_digest=history_digest(common if phase=="before" else current),
                                external_seals_digest=digest(status["seals"]), seals=len(status["seals"]))
                label = phase + "-" + expected_id
                members = {"cleaner.sqlite3" + suffix for suffix in ("", "-wal", "-shm", "-journal")}
                if archive_dir.exists():
                    old = verify(archive_dir)
                    if any(old.get(k) != v for k,v in identity.items()):
                        raise ValueError("the existing archive belongs to different cleaner data")
                    # Publication can survive a crash before its private staging inode is released.
                    if (runtime / (".cleaner-work-" + label)).exists():
                        with work_directory(runtime, label, members):
                            pass
                    return old
                with work_directory(runtime, label, members) as work:
                    room(runtime, size + history_allowance, floor=policy.NORMAL_AVAILABLE_BYTES if hosted else 0)
                    raw = work / "cleaner.sqlite3"
                    with closing(sqlite3.connect(raw)) as stage:
                        stage.row_factory = sqlite3.Row
                        current.backup(stage)
                        stage.execute("PRAGMA journal_mode=DELETE")
                        if phase == "before":
                            stage.execute("PRAGMA journal_mode=MEMORY")
                            page = stage.execute("PRAGMA page_size").fetchone()[0]
                            stage.execute(f"PRAGMA max_page_count={(size + history_allowance + GUARD_BYTES//2)//page}")
                            stage.execute("BEGIN")
                            merge_cleaner_history(common, stage)
                            stage.commit()
                        if stage.execute("PRAGMA integrity_check").fetchall()[0][0] != "ok":
                            raise ValueError("SQLite integrity check failed")
                        if _inventory(stage) != inventory or history_digest(stage) != identity["history_digest"]:
                            raise ValueError("snapshot differs from the cleaner inventory")
                        verify_all_seals(status, stage)
                    with raw.open("rb") as data:
                        image = dict(bytes=raw.stat().st_size, sha256=hashlib.file_digest(data,"sha256").hexdigest())
                    estimate = StreamDigest()
                    compress(raw, estimate)
                    if hosted:
                        backup_contract = policy.load_policy()["storage_registry"]["filesystems"]["backup"]
                        policy._assert_filesystem_identity(root.parent,role="backup",contract=backup_contract)
                    root.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with work_directory(root, label + "-archive", {MEMBER, MANIFEST}) as package:
                        if hosted:
                            policy.admit_root_write(owner=OWNER,destination=archive_dir / MEMBER,
                                                   predicted_output_bytes=estimate.size + 65536)
                        room(root, estimate.size, floor=0)
                        with (package / MEMBER).open("xb") as out:
                            os.chmod(out.name,0o600)
                            compress(raw,out)
                            out.flush()
                            os.fsync(out.fileno())
                        info = {**identity,"image":image,"archive":estimate.result()}
                        with (package / MANIFEST).open("x") as out:
                            os.chmod(out.name,0o600)
                            json.dump(info,out,sort_keys=True)
                            out.flush()
                            os.fsync(out.fileno())
                        verify(package)
                        sync_dir(package)
                        os.rename(package,archive_dir)
                        sync_dir(root)
                    return info


def restore(archive_dir, output):
    if any(os.path.lexists(str(output)+suffix) for suffix in ("","-wal","-shm","-journal")):
        raise ValueError("restore requires a new, unused destination")
    info = verify(archive_dir)
    # A restore candidate never grants ownership and never replaces an existing SQLite.
    parent = output.resolve().parent
    if policy._hosted_runtime_marker_present():
        if parent != HOSTED or not re.fullmatch(r"cleaner-recovered-[0-9a-f]{32,64}\.sqlite3", output.name):
            raise ValueError("restore candidates must use the canonical runtime filesystem")
        floor = policy.NORMAL_AVAILABLE_BYTES
    else:
        floor = 0
    label = "restore-" + hashlib.sha256(str(output.resolve()).encode()).hexdigest()
    members = {"candidate.sqlite3" + suffix for suffix in ("", "-wal", "-shm", "-journal")}
    with work_directory(parent,label,members) as temp:
        room(parent,info["image"]["bytes"],floor=floor)
        candidate = temp/"candidate.sqlite3"
        with candidate.open("xb") as restored:
            os.chmod(candidate,0o600)
            verify(archive_dir,restored)
            restored.flush()
            os.fsync(restored.fileno())
        with closing(_connect(candidate,ro=True)) as c:
            if (c.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or _inventory(c)["digest"] != info["domain_digest"]
                    or history_digest(c) != info["history_digest"]):
                raise ValueError("restored cleaner rows differ")
        os.link(candidate,output)
        sync_dir(parent)
    return info


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    actions=parser.add_subparsers(dest="action",required=True)
    shot=actions.add_parser("snapshot")
    shot.add_argument("--runtime-dir",type=Path,required=True)
    shot.add_argument("--admission-dir",type=Path,required=True)
    shot.add_argument("--phase",choices=["before","after"],required=True)
    shot.add_argument("--expected-id",required=True)
    shot.add_argument("--archive-root",type=Path)
    recovery=actions.add_parser("restore")
    recovery.add_argument("--archive-dir",type=Path,required=True)
    recovery.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    info=(restore(args.archive_dir,args.output) if args.action=="restore" else
          snapshot(args.runtime_dir,args.admission_dir,args.phase,args.expected_id,args.archive_root))
    print(json.dumps(info,sort_keys=True))


if __name__=="__main__":
    main()
