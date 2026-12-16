"""Personal screen state. Only an offline rollback writes legacy presentation rows."""
from __future__ import annotations

from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import uuid

from packages.application.operator_business_settings import FIELDS

METRICS = "metric_presentation"
KEYS = (METRICS, *FIELDS)
TABLE = "sheet_vitrina_v1_user_configs"
COLUMNS = "user_key,config_key,schema_version,payload_json,updated_at,revision"
MARKER = "personal_ui_state.json"
WITNESS = "personal_ui_authority.json"
FORMAT = 1
DDL = """
CREATE TABLE identity (id TEXT PRIMARY KEY, format INTEGER NOT NULL);
CREATE TABLE views (
    user_key TEXT NOT NULL, config_key TEXT NOT NULL, anchor INTEGER NOT NULL,
    schema_version INTEGER NOT NULL, payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL, revision INTEGER NOT NULL, source_digest TEXT NOT NULL,
    PRIMARY KEY(user_key, config_key, anchor)
);
CREATE TABLE domain_heads (
    user_key TEXT NOT NULL, config_key TEXT NOT NULL, revision INTEGER NOT NULL,
    source_digest TEXT NOT NULL, PRIMARY KEY(user_key,config_key)
);
CREATE TABLE metric_origins (user_key TEXT PRIMARY KEY, digest TEXT NOT NULL);
"""


class StoreError(RuntimeError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def missing(user, key):
    return dict(status="missing", user_key=user, config_key=key, schema_version=0,
                updated_at="", revision=0, config=None)


def domain_digest(record):
    return digest(record)


def _record(row):
    payload = json.loads(row["payload_json"])
    if not isinstance(payload, dict) or row["revision"] < 1 or row["schema_version"] < 1:
        raise StoreError("invalid personal settings source row")
    return dict(status="ok", user_key=row["user_key"], config_key=row["config_key"],
                schema_version=row["schema_version"], config=payload, updated_at=row["updated_at"],
                revision=row["revision"])


def generation(runtime):
    registry = runtime.store_registry
    manifest = registry.load()
    store = registry.generation("operational", manifest=manifest)
    if registry.resolve("operational", manifest=manifest) != runtime.db_path.resolve():
        raise StoreError("operational path changed; reopen the runtime")
    return [store.generation_id, store.relative_path]


@contextmanager
def source_reader(runtime):
    current = generation(runtime)
    if not os.path.lexists(runtime.db_path):
        if not runtime.store_registry.load().implicit:
            raise StoreError("missing declared operational generation")
        yield None
    else:
        with closing(runtime.store_registry.connect("operational", mode="ro", operation="personal_ui_source_read")) as conn:
            conn.execute("BEGIN")
            yield conn
    if generation(runtime) != current:
        raise StoreError("operational generation changed during read")


def record_rows(conn, key=None, user=None):
    if conn is None or not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)
    ).fetchone():
        return []
    keys = (key,) if key is not None else KEYS
    sql = f"SELECT {COLUMNS} FROM {TABLE} WHERE config_key IN ({','.join('?' for _ in keys)})"
    args = keys
    if user is not None:
        sql += " AND user_key=?"
        args = (*args, user)
    return conn.execute(sql + " ORDER BY user_key,config_key", args)


def records(conn, key=None, user=None):
    return [_record(row) for row in record_rows(conn, key, user)]


def domain_record(runtime, user, key):
    with source_reader(runtime) as conn:
        found = records(conn, key, user)
        return found[0] if found else missing(user, key)


def domain_records(runtime, key):
    with source_reader(runtime) as conn:
        return records(conn, key)


def put_view(db, record, anchor, source_digest):
    db.execute("""INSERT INTO views(user_key,config_key,anchor,schema_version,payload_json,updated_at,revision,source_digest)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(user_key,config_key,anchor) DO UPDATE SET
        schema_version=excluded.schema_version, payload_json=excluded.payload_json,
        updated_at=excluded.updated_at, revision=excluded.revision, source_digest=excluded.source_digest""",
        (record["user_key"], record["config_key"], anchor, record["schema_version"], canonical(record["config"]),
         record["updated_at"], record["revision"], source_digest))


def view(db, user, key, anchor):
    row = db.execute("SELECT * FROM views WHERE user_key=? AND config_key=? AND anchor=?", (user, key, anchor)).fetchone()
    return dict(_record(row), source_digest=row["source_digest"]) if row is not None else None


def _metric(db, user):
    record = view(db, user, METRICS, 0)
    if record is None:
        if db.execute("SELECT 1 FROM metric_origins WHERE user_key=?", (user,)).fetchone():
            raise StoreError("missing migrated metric row")
        return missing(user, METRICS)
    record.pop("source_digest")
    return record


def fsync_directory(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_json(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix="." + path.name)
    try:
        with os.fdopen(fd, "w") as out:
            out.write(canonical(data))
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        fsync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def publish_state(runtime, state):
    # The recovery witness is published first. A stopped rollback cannot be
    # mistaken for an active module by restoring an older pointer from backup.
    atomic_json(runtime.runtime_dir / WITNESS, state)
    atomic_json(runtime.runtime_dir / MARKER, state)


def safe_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise StoreError("unsafe personal UI file: " + path.name)


@contextmanager
def file_lock(path, exclusive):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        safe_file(path)
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


@contextmanager
def lifecycle(runtime, exclusive):
    from packages.application.storage_registry import generation_pin
    with file_lock(runtime.runtime_dir / ".personal_ui.lock", exclusive), generation_pin(runtime.runtime_dir):
        yield


def key_lock(runtime, user, key, exclusive):
    # Fixed stripes bound lock-file growth. Metrics use only their own SQLite CAS.
    return file_lock(runtime.runtime_dir / (".personal_ui.key-" + digest([user, key])[:2]), exclusive)


def marker(runtime, filename=MARKER):
    path = runtime.runtime_dir / filename
    if not os.path.lexists(path):
        return None
    safe_file(path)
    data = json.loads(path.read_text())
    if (not isinstance(data, dict) or data.get("format") != FORMAT
            or uuid.UUID(hex=data["id"]).hex != data["id"] or data.get("generation") != generation(runtime)):
        raise StoreError("personal UI identity or operational generation mismatch")
    return data


def db_path(runtime, state):
    return runtime.runtime_dir / ("personal_ui." + state["id"] + ".sqlite3")


@contextmanager
def open_module(runtime, state):
    path = db_path(runtime, state)
    safe_file(path)
    if runtime.db_path.exists() and path.samefile(runtime.db_path):
        raise StoreError("personal UI points to the operational file")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        identity = db.execute("SELECT id,format FROM identity").fetchall()
        if [tuple(row) for row in identity] != [(state["id"], FORMAT)]:
            raise StoreError("personal UI store identity mismatch")
        db.execute("PRAGMA synchronous=FULL")
        yield db


def _seed(runtime, state, initial):
    path = db_path(runtime, state)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".personal_ui.seed-")
    os.close(fd)
    tmp = Path(name)
    try:
        with closing(sqlite3.connect(tmp)) as db, db:
            db.executescript(DDL)
            db.execute("INSERT INTO identity VALUES(?,?)", (state["id"], FORMAT))
            for row in initial:
                key, config = row["config_key"], row["config"]
                anchor = 0
                projection = config
                if key in FIELDS:
                    anchor = row["revision"]
                    db.execute("INSERT INTO domain_heads VALUES(?,?,?,?)",
                               (row["user_key"], key, anchor, domain_digest(row)))
                    projection = {"table": config["table"]} if "table" in config else {}
                else:
                    db.execute("INSERT INTO metric_origins VALUES(?,?)", (row["user_key"], domain_digest(row)))
                put_view(db, dict(row, config=projection), anchor, domain_digest(row))
        os.replace(tmp, path)
        fsync_directory(path.parent)
        with open_module(runtime, state) as db:
            check = current_records(db, initial)
            if check != initial:
                raise StoreError("personal UI import verification failed")
    finally:
        tmp.unlink(missing_ok=True)


def current_records(db, domain):
    from packages.application.personal_ui_mixed import compose

    by_key = {(row["user_key"], row["config_key"]): row for row in domain}
    users = set(by_key)
    users.update(tuple(row) for row in db.execute("SELECT user_key,config_key FROM domain_heads"))
    users.update(tuple(row) for row in db.execute("SELECT DISTINCT user_key,config_key FROM views"))
    origins = dict(db.execute("SELECT user_key,digest FROM metric_origins"))
    observed = {row["user_key"]: domain_digest(row) for row in domain if row["config_key"] == METRICS}
    if observed != origins:
        raise StoreError("legacy metric rows changed outside the active store")
    result = []
    for user, key in sorted(users):
        if key == METRICS:
            row = _metric(db, user)
            if row["status"] == "missing":
                raise StoreError("missing migrated metric row")
        else:
            row = compose(db, by_key.get((user, key), missing(user, key)))
        if row["status"] == "ok":
            result.append(row)
    return result


def activate(runtime, *, explicit):
    """Exclusive lifecycle lock held. Legacy writers must be quiesced for explicit migration."""
    state = marker(runtime)
    if state is None:
        witness = marker(runtime, WITNESS)
        # The first witness can outlive a crash before the very first pointer
        # publication. No request was admitted while this phase was pending.
        if witness and witness["phase"] == "initializing":
            state = witness
    if state and state["phase"] == "active":
        with open_module(runtime, state) as db:
            if explicit:
                with source_reader(runtime) as conn:
                    current_records(db, records(conn))
            return state
    if state and state["phase"] not in {"initializing", "rolled_back"}:
        raise StoreError("personal UI transfer in progress; resume it offline")
    if state and state["phase"] == "rolled_back" and not explicit:
        raise StoreError("personal UI rolled back; explicit migration required")
    if state is None and (os.path.lexists(runtime.runtime_dir / WITNESS) or any(runtime.runtime_dir.glob("personal_ui.*.sqlite3"))):
        raise StoreError("missing personal UI marker; restore verified identity")
    with source_reader(runtime) as conn:
        initial = records(conn)
    from packages.application.sku_management import SKU_MANAGEMENT_CONFIG_SCHEMA_VERSION
    from packages.application.sku_inventory_balance import CONFIG_SCHEMA_VERSION
    supported = {"sku_management": SKU_MANAGEMENT_CONFIG_SCHEMA_VERSION, "sku_inventory_balance": CONFIG_SCHEMA_VERSION}
    for row in initial:
        key = row["config_key"]
        if key in supported and row["schema_version"] > supported[key]:
            raise StoreError(f"unsupported {key} schema version {row['schema_version']} for user {row['user_key']}")
        if key in FIELDS and set(row["config"]) - {FIELDS[key], "table"}:
            raise StoreError("unsupported mixed document fields; inspect before migration")
    initial_hash = digest(initial)
    if initial and not explicit:
        raise StoreError("legacy preferences require offline migration")
    if state and state["phase"] == "initializing":
        if initial_hash != state["source"]:
            raise StoreError("legacy settings changed during migration")
    else:
        state = dict(phase="initializing", format=FORMAT, id=uuid.uuid4().hex,
                     generation=generation(runtime), source=initial_hash)
        publish_state(runtime, state)
    _seed(runtime, state, initial)
    with source_reader(runtime) as conn:
        if digest(records(conn)) != initial_hash:
            raise StoreError("legacy settings changed during migration")
    state = dict(state, phase="active")
    publish_state(runtime, state)
    return state


@contextmanager
def session(runtime):
    while True:
        with lifecycle(runtime, False):
            state = marker(runtime)
            if state and state["phase"] == "active":
                with open_module(runtime, state) as db:
                    yield db
                return
        with lifecycle(runtime, True):
            activate(runtime, explicit=False)


def load(runtime, user, key):
    from packages.application import personal_ui_mixed
    with session(runtime) as db:
        if key == METRICS:
            return _metric(db, user)
        return personal_ui_mixed.load(runtime, db, user, key)


def save(runtime, user, key, schema_version, payload, updated_at, expected_revision, operator_command):
    from packages.application import personal_ui_mixed
    with session(runtime) as db:
        if key != METRICS:
            return personal_ui_mixed.save(runtime, db, user, key, schema_version, payload, updated_at,
                                          expected_revision, operator_command)
        if operator_command is not None:
            raise ValueError("business_settings_identity_invalid")
        with db:
            db.execute("BEGIN IMMEDIATE")
            return save_metric_view(db, user, schema_version, payload, updated_at, expected_revision)


def save_metric_view(db, user, schema_version, payload, updated_at, expected_revision):
    return edit_metric_view(db, user, schema_version, lambda current: payload, updated_at, expected_revision)


def edit_metric_view(db, user, schema_version, edit, updated_at, expected_revision):
    """Apply the edit to the CAS-checked document inside the caller's write transaction."""
    current = _metric(db, user)
    if expected_revision is not None and int(expected_revision) != current["revision"]:
        return dict(status="conflict", expected_revision=int(expected_revision), current=current)
    saved = dict(current, status="ok", revision=current["revision"] + 1, schema_version=schema_version,
                 updated_at=updated_at, config=dict(edit(current.get("config") or {})))
    put_view(db, saved, 0, "")
    return saved


def list_records(runtime, key):
    from packages.application import personal_ui_mixed
    with session(runtime) as db:
        if key == METRICS:
            return [_record(row) for row in db.execute("SELECT * FROM views WHERE config_key=? ORDER BY user_key", (key,))]
        return personal_ui_mixed.list_records(runtime, db, key)
