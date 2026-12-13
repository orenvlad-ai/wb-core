"""Reuse only unchanged Ready presentation inputs on proven report RO handles.

Every cost approval is still revalidated against the current exact book. No
financial result, approved overlay, source absence or time-based freshness rule
is cached independently of its complete source revision proof.
"""

from collections import OrderedDict
import json
import sqlite3
from threading import Lock

from packages.application.dependency_proof import check_deadline
from packages.application.report_read_sources import report_connection_generation


class ReportCostPresentations:
    def __init__(self, *, max_retained_bytes=8 * 1024 * 1024):
        self.max_retained_bytes = max_retained_bytes
        self._entries = OrderedDict()
        self._lock = Lock()
        self.retained_bytes = 0

    def clear(self):
        with self._lock:
            self._entries.clear()
            self.retained_bytes = 0

    @staticmethod
    def _key(conn, bundle_version):
        # No path lookup here: only the handle-bound proof captured at opening
        # can distinguish a retired open database from its replacement.
        generation = report_connection_generation(conn)
        if generation is None or conn.execute("PRAGMA query_only").fetchone()[0] != 1:
            return None
        shadow = conn.execute("SELECT 1 FROM sqlite_temp_master WHERE type IN ('table','view') "
            "AND name IN ('sheet_vitrina_v1_ready_snapshots','sheet_vitrina_v1_ready_revisions') LIMIT 1").fetchone()
        if shadow is not None:
            return None
        from packages.application.warehouse_business_projection import _ready_revision_authority
        from packages.application.ready_publication import capture_history
        if not _ready_revision_authority(conn):
            return None
        try:
            # Include tombstones as well as surviving rows. An insert+delete
            # between detached reads must not recreate the previous cache key.
            revisions = tuple(sorted(capture_history(conn, bundle_version).items()))
            rows = tuple(tuple(row) for row in conn.execute(
                "SELECT as_of_date,snapshot_id,refreshed_at,plan_version,activated_at "
                "FROM main.sheet_vitrina_v1_ready_snapshots WHERE bundle_version=? "
                "ORDER BY refreshed_at,as_of_date,snapshot_id", (bundle_version,)))
        except sqlite3.OperationalError:
            return None
        revision_by_date = dict(revisions)
        if any(type(revision) is not int or revision < 0 for _, revision in revisions) or any(
                row[0] not in revision_by_date for row in rows):
            return None
        like_policy = tuple(conn.execute(
            "SELECT 'sku:1|OUR_WB_UNIT_COST_RUB' LIKE 'SKU:%|our_wb_unit_cost_rub', "
            "'LAST-KNOWN-COST:x' LIKE 'last-known-cost:%'").fetchone())
        return (generation, conn.execute("PRAGMA schema_version").fetchone()[0],
                bundle_version, like_policy, revisions, rows)

    def _capture_key(self, conn, bundle_version):
        """Own only a short proof transaction when the caller is in autocommit."""
        if conn.in_transaction:
            return self._key(conn, bundle_version)
        conn.execute("BEGIN")
        try:
            return self._key(conn, bundle_version)
        finally:
            conn.rollback()

    def load(self, conn, *, bundle_version):
        from packages.application.web_vitrina_management_history import load_presentations
        check_deadline()
        if report_connection_generation(conn) is None or conn.execute("PRAGMA query_only").fetchone()[0] != 1:
            return load_presentations(conn, bundle_version=bundle_version,
                                      dates=None, cost_only=True)
        before = self._capture_key(conn, bundle_version)
        if before is not None:
            with self._lock:
                entry = self._entries.get(before)
                if entry is not None:
                    self._entries.move_to_end(before)
            if entry is not None:
                # JSON storage both bounds retained heap and prevents one
                # caller's mutable approval checks from changing later reads.
                result = json.loads(entry[0])
                check_deadline()
                return result
        result = load_presentations(conn, bundle_version=bundle_version,
                                    dates=None, cost_only=True)
        if before is None:
            return result
        after = self._capture_key(conn, bundle_version)
        if before != after:
            # Preserve the ordinary reader's result, but never publish a
            # detached mixed/new revision as the previously observed source.
            return result
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        from packages.application.web_vitrina_ready_header_cache import _retained_size
        retained = int(_retained_size((before, encoded), set()) * 1.25) + 1024
        if retained <= self.max_retained_bytes:
            with self._lock:
                previous = self._entries.pop(before, None)
                if previous is not None:
                    self.retained_bytes -= previous[1]
                self._entries[before] = (encoded, retained)
                self.retained_bytes += retained
                while self.retained_bytes > self.max_retained_bytes:
                    self.retained_bytes -= self._entries.popitem(last=False)[1][1]
        check_deadline()
        return result


_presentations = ReportCostPresentations()


def load_report_cost_presentations(conn, *, bundle_version):
    return _presentations.load(conn, bundle_version=bundle_version)


def approved_snapshot_for_report(exact, conn):
    """HTTP equivalent of approved_reporting_snapshot, with cached raw inputs only.

    The formula owner retains the approval predicate and overlay semantics.
    Its code and the history worker's pinned formula epoch stay unchanged.
    """
    from packages.application.vitrina_last_known_cost import (
        ApprovedEstimateCostSnapshot, COST, _approved_cost_cell,
    )
    if exact is None:
        return None
    check_deadline()
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'registry_upload_current_state', 'sheet_vitrina_v1_ready_snapshots'} <= tables:
        return exact
    state = conn.execute('SELECT bundle_version FROM registry_upload_current_state WHERE slot=1').fetchone()
    if state is None or not exact._days:
        return exact
    cells = load_report_cost_presentations(conn, bundle_version=state[0])
    approved = {}
    for key, by_date in cells.items():
        check_deadline()
        if not key.startswith('SKU:') or not key.endswith('|' + COST):
            continue
        nm = key[4:].split('|')[0]
        for day, cell in by_date.items():
            check_deadline()
            if _approved_cost_cell(exact._days, nm=nm, day=day, cell=cell,
                                   invalid_from=getattr(exact, 'invalid_from_date', None)):
                approved.setdefault(nm, {})[day] = cell
    return ApprovedEstimateCostSnapshot(exact, approved) if approved else exact
