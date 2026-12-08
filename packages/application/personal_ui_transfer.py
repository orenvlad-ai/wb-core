"""Offline transfer of personal views under the lifecycle and generation locks."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from packages.application import personal_ui_store as ui

# Use the legacy table contract even when a stand has never initialized other domains.
LEGACY_DDL = f"""CREATE TABLE IF NOT EXISTS {ui.TABLE} (
    user_key TEXT NOT NULL, config_key TEXT NOT NULL, schema_version INTEGER NOT NULL,
    payload_json TEXT NOT NULL, updated_at TEXT NOT NULL, revision INTEGER NOT NULL,
    PRIMARY KEY(user_key,config_key))"""


def _checksum(path):
    ui.safe_file(path)
    with path.open("rb") as src:
        checksum = hashlib.sha256()
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            checksum.update(chunk)
        return checksum.hexdigest()


def _backup_db(source, path):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(path)) as dst:
        source.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
        if dst.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ui.StoreError("backup verification failed")
    with path.open("rb") as data:
        os.fsync(data.fileno())


def _ro(path):
    ui.safe_file(path)
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _backup_settings_rows(source, path):
    # Copy the original six column values, including the unmodified JSON text.
    with closing(sqlite3.connect(":memory:")) as projection:
        with projection:
            projection.execute(LEGACY_DDL)
            projection.executemany(f"INSERT INTO {ui.TABLE}({ui.COLUMNS}) VALUES(?,?,?,?,?,?)",
                                   ui.record_rows(source))
        _backup_db(projection, path)


def _source_filename(manifest):
    scope = manifest.get("source_scope", "full_operational")
    if scope == "full_operational":
        return "operational.sqlite3"
    if scope == "personal_settings":
        return "legacy_settings.sqlite3"
    raise ui.StoreError("unknown personal UI backup scope")


def backup(runtime, directory, *, settings_only=False):
    """Snapshot the original source and the active module, publishing the manifest last."""
    with ui.lifecycle(runtime, True):
        state = ui.marker(runtime)
        if state != ui.marker(runtime, ui.WITNESS) or (
            state is None and any(runtime.runtime_dir.glob("personal_ui.*.sqlite3"))
        ):
            raise ui.StoreError("personal UI backup authority is unconfirmed")
        if state and state["phase"] not in {"active", "rolled_back"}:
            raise ui.StoreError("complete the pending transfer before taking a backup")
        directory = Path(directory)
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        manifest = dict(format=ui.FORMAT, generation=ui.generation(runtime), state=state, files={})
        if settings_only:
            manifest["source_scope"] = "personal_settings"
        with ui.source_reader(runtime) as source:
            rows = ui.records(source)
            manifest["source_digest"] = ui.digest(rows)
            if settings_only or source is not None:
                path = directory / _source_filename(manifest)
                if settings_only:
                    _backup_settings_rows(source, path)
                else:
                    _backup_db(source, path)
                with closing(_ro(path)) as copy:
                    if ui.records(copy) != rows:
                        raise ui.StoreError("operational backup source mismatch")
                manifest["files"][path.name] = _checksum(path)
            if state and state["phase"] == "active":
                with ui.open_module(runtime, state) as module:
                    values = ui.current_records(module, rows)
                    path = directory / "personal_ui.sqlite3"
                    _backup_db(module, path)
                    with closing(_ro(path)) as copy:
                        if ui.current_records(copy, rows) != values:
                            raise ui.StoreError("personal UI backup readback mismatch")
                    manifest["files"][path.name] = _checksum(path)
                    manifest["views_digest"] = ui.digest(values)
        ui.atomic_json(directory / "backup.json", manifest)
        ui.fsync_directory(directory.parent)
        return dict(backup=str(directory), files=list(manifest["files"]),
                    scope="personal_settings" if settings_only else "local_backup")


def verify_cutover(runtime, directory):
    """Compare the pre-cutover backup, current legacy rows and active views while writes are held."""
    directory = Path(directory)
    manifest_path = directory / "backup.json"
    ui.safe_file(manifest_path)
    saved = json.loads(manifest_path.read_text())
    if saved["format"] != ui.FORMAT or (saved["state"] and saved["state"]["phase"] != "rolled_back"):
        raise ui.StoreError("cutover verification requires a backup from before migration")
    source_name = _source_filename(saved)
    exact_rows = None
    if set(saved["files"]) == {source_name}:
        path = directory / source_name
        scoped = saved.get("source_scope") == "personal_settings"
        if scoped and _checksum(path) != saved["files"][source_name]:
            raise ui.StoreError("backup checksum mismatch")
        with closing(_ro(path)) as archived:
            expected = ui.records(archived)
            if scoped:
                exact_rows = [tuple(row) for row in ui.record_rows(archived)]
    elif not saved["files"] and source_name == "operational.sqlite3":
        expected = []
    else:
        raise ui.StoreError("unexpected files in pre-cutover backup")
    expected_digest = ui.digest(expected)
    if saved["source_digest"] != expected_digest:
        raise ui.StoreError("archived settings differ from their backup manifest")

    with ui.lifecycle(runtime, True):
        state = ui.marker(runtime)
        if not state or state["phase"] != "active" or ui.marker(runtime, ui.WITNESS) != state:
            raise ui.StoreError("active personal UI cutover is unconfirmed")
        if state["generation"] != saved["generation"] or state["source"] != expected_digest:
            raise ui.StoreError("migration source differs from the pre-cutover backup")
        with ui.source_reader(runtime) as source, ui.open_module(runtime, state) as module:
            module.execute("PRAGMA query_only=ON")
            live = ui.records(source)
            if exact_rows is not None and [tuple(row) for row in ui.record_rows(source)] != exact_rows:
                raise ui.StoreError("legacy settings changed since the pre-cutover backup")
            if live != expected or ui.current_records(module, live) != expected:
                raise ui.StoreError("settings changed since the pre-cutover backup")
    return dict(status="verified", generation=state["generation"], module_id=state["id"],
                records=len(expected), source_digest=expected_digest)


def restore(runtime, directory):
    """Recover only preferences; never replace live business data or a newer healthy view."""
    directory = Path(directory)
    ui.safe_file(directory / "backup.json")
    saved = json.loads((directory / "backup.json").read_text())
    state = saved["state"]
    if not state or state["phase"] != "active" or saved["format"] != ui.FORMAT:
        raise ui.StoreError("restore requires a verified post-cutover backup")
    source_name = _source_filename(saved)
    if set(saved["files"]) - {"personal_ui.sqlite3", source_name}:
        raise ui.StoreError("unexpected backup file")
    if saved.get("source_scope") == "personal_settings" and source_name not in saved["files"]:
        raise ui.StoreError("missing archived personal settings")
    for filename, checksum in saved["files"].items():
        if _checksum(directory / filename) != checksum:
            raise ui.StoreError("backup checksum mismatch")
    with ui.lifecycle(runtime, True):
        witness_path = runtime.runtime_dir / ui.WITNESS
        ui.safe_file(witness_path)
        if json.loads(witness_path.read_text()) != state:
            raise ui.StoreError("active recovery witness differs from the backup")
        pointer = runtime.runtime_dir / ui.MARKER
        if os.path.lexists(pointer):
            ui.safe_file(pointer)
        try:
            current_state = ui.marker(runtime)
        except (KeyError, ValueError, TypeError, AttributeError, ui.StoreError):
            # A corrupt pointer may be repaired only from a separately confirmed
            # active witness, matching generation and verified SQLite readback.
            current_state = None
        repair_marker = current_state is None
        if (not repair_marker and current_state != state) or ui.generation(runtime) != saved["generation"]:
            raise ui.StoreError("backup does not match this active generation")
        with ui.source_reader(runtime) as conn:
            rows = ui.records(conn)
        backup_rows = []
        if source_name in saved["files"]:
            with closing(_ro(directory / source_name)) as old_source:
                backup_rows = ui.records(old_source)
        if ui.digest(backup_rows) != saved["source_digest"]:
            raise ui.StoreError("backup operational settings mismatch")
        source_path = directory / "personal_ui.sqlite3"
        if "personal_ui.sqlite3" not in saved["files"]:
            raise ui.StoreError("missing module backup")
        with closing(_ro(source_path)) as src:
            if ([tuple(row) for row in src.execute("SELECT id,format FROM identity")] != [(state["id"], ui.FORMAT)]
                    or ui.digest(ui.current_records(src, backup_rows)) != saved["views_digest"]):
                raise ui.StoreError("backup identity or content mismatch")
            target = ui.db_path(runtime, state)
            if os.path.lexists(target):
                ui.safe_file(target)
                # Replacing an opened SQLite file with live journals can replay old pages.
                if any(os.path.lexists(Path(str(target) + suffix)) for suffix in ("-wal", "-shm", "-journal")):
                    raise ui.StoreError("recover or quarantine the module journal set before restore")
                try:
                    with ui.open_module(runtime, state) as live:
                        healthy = live.execute("PRAGMA quick_check").fetchone()[0] == "ok"
                        if healthy:
                            live_values = ui.current_records(live, rows)
                            if repair_marker:
                                ui.publish_state(runtime, state)
                                return dict(status="marker_restored", digest=ui.digest(live_values))
                            if ui.digest(live_values) != saved["views_digest"]:
                                raise ui.StoreError("healthy personal UI contains different revisions")
                            return dict(status="already_restored")
                except sqlite3.DatabaseError:
                    pass
            elif any(os.path.lexists(Path(str(target) + suffix)) for suffix in ("-wal", "-shm", "-journal")):
                raise ui.StoreError("orphan module journals require offline recovery")
            if ui.digest(rows) != saved["source_digest"]:
                raise ui.StoreError("operational settings advanced since backup")
            with tempfile.TemporaryDirectory(dir=target.parent) as temp:
                prepared = Path(temp) / "recovered.sqlite3"
                _backup_db(src, prepared)
                os.replace(prepared, target)
                ui.fsync_directory(target.parent)
        with ui.open_module(runtime, state) as restored:
            if ui.digest(ui.current_records(restored, rows)) != saved["views_digest"]:
                raise ui.StoreError("restored personal UI readback failed")
        if repair_marker:
            ui.publish_state(runtime, state)
        return dict(status="restored")


def rollback(runtime):
    """Compare the whole source and publish all latest reachable rows in one legacy commit."""
    with ui.lifecycle(runtime, True):
        state = ui.marker(runtime)
        if not state or state["phase"] not in {"active", "rolling_back", "rolled_back"}:
            raise ui.StoreError("no active personal UI transfer to roll back")
        if state["phase"] == "rolled_back":
            return dict(status="already_rolled_back")
        with ui.open_module(runtime, state) as db:
            with ui.source_reader(runtime) as conn:
                before = ui.records(conn)
            committed = state["phase"] == "rolling_back" and ui.digest(before) == state["target"]
            if not committed:
                target = ui.current_records(db, before)
                source_digest = ui.digest(before)
                target_digest = ui.digest(target)
                if state["phase"] == "rolling_back":
                    if source_digest != state["before"] or target_digest != state["target"]:
                        raise ui.StoreError("legacy source changed during interrupted rollback")
                else:
                    state = dict(state, phase="rolling_back", before=source_digest, target=target_digest)
                    ui.publish_state(runtime, state)
                if before != target:
                    with closing(runtime.store_registry.connect("operational", mode="rw", operation="personal_ui_rollback")) as conn, conn:
                        conn.execute("BEGIN IMMEDIATE")
                        if ui.digest(ui.records(conn)) != source_digest:
                            raise ui.StoreError("legacy source changed before rollback commit")
                        conn.execute(LEGACY_DDL)
                        conn.executemany(f"""INSERT INTO {ui.TABLE}({ui.COLUMNS}) VALUES(?,?,?,?,?,?)
                            ON CONFLICT(user_key,config_key) DO UPDATE SET schema_version=excluded.schema_version,
                            payload_json=excluded.payload_json,updated_at=excluded.updated_at,revision=excluded.revision""",
                            [(row["user_key"], row["config_key"], row["schema_version"], ui.canonical(row["config"]),
                              row["updated_at"], row["revision"]) for row in target])
                        if ui.records(conn) != target:
                            raise ui.StoreError("legacy rollback verification failed")
            with ui.source_reader(runtime) as conn:
                if ui.digest(ui.records(conn)) != state["target"]:
                    raise ui.StoreError("legacy readback after rollback does not match")
            ui.publish_state(runtime, dict(state, phase="rolled_back"))
            return dict(status="rolled_back", digest=state["target"])
