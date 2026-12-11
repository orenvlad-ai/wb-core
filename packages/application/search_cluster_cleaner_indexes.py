"""Secondary indexes for the dedicated cleaner. Explicit offline install only."""
from __future__ import annotations

import sqlite3

from packages.contracts.search_cluster_cleaner import CleanerError

# The SQLite expression (including its literal JSON path) must match the query.
# Keep the old page index for chronological history. No shadow counters, copied
# event payloads or caches that could outlive a restore or an authority change.
INDEXES = {
    "cleaner_event_job": "cleaner_events(account,json_extract(facts,'$.job_id'),sequence DESC,kind,json_extract(facts,'$.state')) WHERE json_extract(facts,'$.job_id') IS NOT NULL",
    "cleaner_event_batch": "cleaner_events(account,json_extract(facts,'$.batch_id'),sequence DESC,kind,json_extract(facts,'$.state')) WHERE json_extract(facts,'$.batch_id') IS NOT NULL",
    "cleaner_event_kind": "cleaner_events(account,kind,sequence DESC)",
    "cleaner_event_run": "cleaner_events(account,run_id,kind,sequence DESC)",
    "cleaner_observation_run": "cleaner_observations(account,last_run_id,target)",
    "cleaner_request_recent": "cleaner_requests(account,actor,route,created_at)",
    "cleaner_request_identity": "cleaner_requests(account,request_id,route)",
}


def missing_indexes(conn: sqlite3.Connection) -> list[str]:
    existing = dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='index'"))
    for name, definition in INDEXES.items():
        if name in existing and existing[name] != f"CREATE INDEX {name} ON {definition}":
            raise CleanerError("index_conflict", "Определение индекса чистки изменилось", 409)
    return [name for name in INDEXES if name not in existing]


def _index_budget(conn: sqlite3.Connection) -> int:
    # Four event keys, two request keys and one observation key. Allocate
    # 256 bytes per entry and two root/split pages per index. This is a hard
    # page-growth limit for this connection, not an assumption about future IDs.
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    entries = conn.execute("""SELECT 4 * (SELECT count(*) FROM cleaner_events)
        + 2 * (SELECT count(*) FROM cleaner_requests)
        + (SELECT count(*) FROM cleaner_observations)""").fetchone()[0]
    return (2 * len(INDEXES) + (entries * 256 + page_size - 1) // page_size) * page_size


def prepare_indexes(store, *, apply_window: str = "") -> dict:
    """Preview by default. Only the verified local owner may change its own DB."""
    def check(conn):
        if not store.separated or not store._audit_manifest():
            raise CleanerError("local_store_required", "Нужна отдельная база чистки", 409)
        return missing_indexes(conn)

    from packages.application.search_cluster_cleaner_storage_budget import require_headroom, storage_budget

    with store.read() as conn:
        before = check(conn)
        estimate = _index_budget(conn) if before else 0
        budget = storage_budget(store, incoming_bytes=estimate)
    if apply_window and before:
        from packages.application import business_data_maintenance_pause as pause
        from packages.application.business_data_write_barrier import _BarrierLock, barrier_status

        runtime = store.registry.runtime_dir
        # Use the same lock order as resume. A held snapshot or a concurrent
        # deployment does not authorize schema changes.
        with pause._ExclusiveRestoreLock(runtime), _BarrierLock(runtime):
            state = pause.load_state(runtime) or {}
            barrier = barrier_status(runtime)
            if not (state.get("phase") == "held" and (state.get("hold_readback") or {}).get("quiet")
                    and state.get("window_id") == apply_window == barrier.get("window_id")
                    and barrier.get("window_kind") == "maintenance_pause" and barrier.get("active")
                    and barrier.get("phase") == "held" and barrier.get("hold_confirmed")
                    and state.get("baseline_fingerprint") == barrier.get("plan_fingerprint")):
                raise CleanerError("maintenance_required", "Сервисное окно не подтверждено", 409)
            with store.local_schema_transaction() as conn:
                estimate = _index_budget(conn)
                budget = require_headroom(store, incoming_bytes=estimate)
                page_size = conn.execute("PRAGMA page_size").fetchone()[0]
                pages = conn.execute("PRAGMA page_count").fetchone()[0]
                conn.execute(f"PRAGMA max_page_count={pages + estimate // page_size}")
                for name in check(conn):
                    conn.execute(f"CREATE INDEX {name} ON {INDEXES[name]}")
                if missing_indexes(conn):
                    raise RuntimeError("cleaner index verification failed")
                growth = (conn.execute("PRAGMA page_count").fetchone()[0] - pages) * page_size
                require_headroom(store, incoming_bytes=max(growth, 0))
    with store.read() as conn:
        remaining = check(conn)
    return dict(missing=remaining, ready=not remaining, requested=before, index_budget_bytes=estimate,
                **{key: budget[key] for key in ("free_bytes", "required_bytes", "sufficient")})


def pending_commands(conn: sqlite3.Connection, account: str, *, batches: bool) -> list[str]:
    """FIFO by first request. Only the latest event determines liveness, even on resume."""
    if batches:
        field, prefix, index = "batch_id", "self_service_batch_", "cleaner_event_batch"
        terminal = ("complete", "partial", "failed")
    else:
        field, prefix, index = "job_id", "self_service_", "cleaner_event_job"
        terminal = ("complete", "partial", "failed", "no_change")
    done = ",".join("?" for _ in terminal)
    # The old layout needs one linear pass. A correlated probe there would be
    # quadratic. Both shapes use the same request and terminal predicates.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (index,)).fetchone():
        query = f"""WITH requested AS (
            SELECT json_extract(facts,'$.{field}') AS id, min(sequence) AS requested_at
            FROM cleaner_events WHERE account=? AND kind=?
            GROUP BY json_extract(facts,'$.{field}')
        ) SELECT id FROM requested WHERE id IS NOT NULL AND coalesce((
            SELECT json_extract(facts,'$.state') FROM cleaner_events
            WHERE account=? AND json_extract(facts,'$.{field}')=requested.id AND kind LIKE ?
            ORDER BY sequence DESC LIMIT 1
        ),'queued') NOT IN ({done}) ORDER BY requested_at"""
        args = (account, prefix+"requested", account, prefix+"%", *terminal)
    else:
        query = f"""WITH ranked AS (
            SELECT json_extract(facts,'$.{field}') AS id, json_extract(facts,'$.state') AS state,
                ROW_NUMBER() OVER (PARTITION BY json_extract(facts,'$.{field}') ORDER BY sequence DESC) AS newest,
                MIN(CASE WHEN kind=? THEN sequence END)
                    OVER (PARTITION BY json_extract(facts,'$.{field}')) AS requested_at
            FROM cleaner_events WHERE account=? AND kind LIKE ? AND json_extract(facts,'$.{field}') IS NOT NULL
        ) SELECT id FROM ranked WHERE newest=1 AND requested_at IS NOT NULL
            AND coalesce(state,'queued') NOT IN ({done}) ORDER BY requested_at"""
        args = (prefix+"requested", account, prefix+"%", *terminal)
    return [row[0] for row in conn.execute(query, args)]
