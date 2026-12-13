"""Report-only reads; immutable cost images are reused only across unchanged books.

No response, financial projection, operational snapshot or freshness decision is
cached. Writers, finalization and the warehouse cycle keep their own readers.
"""

from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import sqlite3
from threading import RLock


_writer = ContextVar("report_http_writer", default=None)


@contextmanager
def isolated_financial_read(handler):
    # No parallel bootstrap. The main HTTP listener owns the only mutation
    # lane. Fixtures and other listeners retain their ordinary serial behavior.
    token = _writer.set(getattr(handler.server, "_serial", None))
    try:
        yield
    finally:
        _writer.reset(token)


def _bootstrap_serially(bootstrap):
    with _writer.get() or nullcontext():
        bootstrap()


def request_reader(block):
    """Private projections and mutable lookup caches, never the cycle's."""
    from packages.application.wb_finance_daily import WbFinanceDailyBlock
    from packages.application.wb_finance_weekly import WbFinanceWeeklyBlock
    from packages.application.partner_report import PartnerReportBlock

    if type(block) not in (WbFinanceDailyBlock, WbFinanceWeeklyBlock, PartnerReportBlock):
        # Injected test doubles and custom implementations own their interface.
        return block
    source = block.finance if isinstance(block, PartnerReportBlock) else block
    return type(block)(block.runtime_dir, seller_id=block.seller_id, now_factory=block.now_factory,
                       shared_cost_snapshot=source.shared_cost_snapshot if source.shared_cost_is_candidate else None)


class ReportCostBookCache:
    """Bounded verified-image cache with same-connection SQLite commit observers."""

    def __init__(self, *, max_books=4):
        self.max_books = max_books
        self._books = OrderedDict()
        self._lock = RLock()

    @staticmethod
    def _file_token(path):
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns

    def close(self):
        with self._lock:
            for entry in self._books.values():
                entry["connection"].close()
            self._books.clear()

    def load(self, runtime_dir):
        from packages.application import fbs_accounting_runtime as accounting
        from packages.application.web_vitrina_window_read_context import active_window_read_context

        if active_window_read_context() is not None:
            return accounting.load_shared(runtime_dir)

        path = accounting.path(runtime_dir)
        with self._lock:
            try:
                token = self._file_token(path)
            except FileNotFoundError:
                previous = self._books.pop(path, None)
                if previous is not None:
                    previous["connection"].close()
                # Preserve the canonical reader's absence/admission semantics.
                return accounting.load_shared(runtime_dir)
            entry = self._books.pop(path, None)
            if entry is not None and entry["file_identity"] != token[:2]:
                entry["connection"].close()
                entry = None
            if entry is None:
                conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True,
                                       check_same_thread=False)
                conn.execute("PRAGMA query_only=ON")
                entry = {"connection": conn, "file_identity": token[:2]}
            conn = entry["connection"]
            try:
                before = (self._file_token(path), conn.execute("PRAGMA data_version").fetchone()[0])
                hit = entry.get("signature") == before
                if hit:
                    value = entry["snapshot"]
                else:
                    # All hashes and admission checks remain in the owning
                    # reader. A failed verification never retains an old image.
                    value = accounting.load_shared(runtime_dir)
                after = (self._file_token(path), conn.execute("PRAGMA data_version").fetchone()[0])
                if before == after and after[0][:2] == entry["file_identity"]:
                    entry.update(signature=after, snapshot=value)
                    self._books[path] = entry
                    while len(self._books) > self.max_books:
                        self._books.popitem(last=False)[1]["connection"].close()
                else:
                    conn.close()
                    if hit:
                        return accounting.load_shared(runtime_dir)
                return value
            except BaseException:
                conn.close()
                raise


_cost_books = ReportCostBookCache()


def load_report_cost_book(runtime_dir):
    return _cost_books.load(runtime_dir)


class _BoundReportConnection:
    """A report-owned RO handle whose file generation was checked at open."""

    def __init__(self, physical, generation):
        self._physical = physical
        self._generation = generation

    def __getattr__(self, name):
        return getattr(self._physical, name)

    def __enter__(self):
        self._physical.__enter__()
        return self

    def __exit__(self, *args):
        return self._physical.__exit__(*args)


def connect_report_operational(registry, *, operation, manifest=None):
    """Retain StoreRegistry admission and bind the actual newly opened handle.

    This is the same before-open/after-first-read inode boundary used by the
    existing current-snapshot reader. A later path stat cannot identify an
    already opened SQLite handle after os.replace.
    """
    manifest = manifest or registry.load()
    path = registry.resolve("operational", manifest=manifest).resolve()
    before = path.stat()
    conn = registry.connect("operational", mode="ro", operation=operation, manifest=manifest)
    try:
        conn.execute("SELECT 1 FROM main.sqlite_master LIMIT 1").fetchone()
        after = path.stat()
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise ValueError("report_operational_file_changed_during_open")
        return _BoundReportConnection(conn, (str(path), before.st_dev,
                                            before.st_ino, manifest.manifest_sha256))
    except BaseException:
        conn.close()
        raise


def report_connection_generation(conn):
    return conn._generation if type(conn) is _BoundReportConnection else None


@contextmanager
def report_connection(registry, *, required_tables, bootstrap, operation,
                      required_columns=None):
    """Read existing reports without schema DDL, cost loads or raw attachments.

    An uninitialized installation retains its existing bootstrap contract.
    Generation validation still belongs to StoreRegistry on every request.
    """

    manifest = registry.load()
    if not registry.resolve("operational", manifest=manifest).is_file():
        _bootstrap_serially(bootstrap)
        manifest = registry.load()
    conn = connect_report_operational(registry, operation=operation, manifest=manifest)
    try:
        present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        columns_ready = all(
            set(columns) <= {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for table, columns in (required_columns or {}).items()
        )
        if not set(required_tables) <= present or not columns_ready:
            conn.close()
            _bootstrap_serially(bootstrap)
            manifest = registry.load()
            conn = connect_report_operational(registry, operation=operation, manifest=manifest)
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()
