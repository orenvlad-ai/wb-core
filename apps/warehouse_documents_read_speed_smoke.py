"""Exact document-list payloads with bounded historical line work; local only."""

from contextlib import ExitStack, contextmanager
import hashlib
from pathlib import Path
import sqlite3
import statistics
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.ff_warehouse_documents_smoke import _seed_business_documents
from packages.application import ff_warehouse_documents as ff
from packages.application import warehouse_functional as functional
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime


DOCUMENTS = "sheet_vitrina_v1_warehouse_functional_documents"
LINES = "sheet_vitrina_v1_warehouse_functional_document_lines"
LEGACY_QUERY = f"""
    SELECT document.document_id,document.version_id,document.warehouse_key,
           document.document_type,document.occurred_at,document.source_id,
           document.source_fingerprint,document.quantity,document.capital_rub,
           document.created_at,COUNT(line.line_id) AS sku_count
    FROM {DOCUMENTS} document
    LEFT JOIN {LINES} line
      ON line.document_id=document.document_id AND line.version_id=document.version_id
    WHERE document.warehouse_key=?
    GROUP BY document.document_id,document.version_id,document.warehouse_key,
             document.document_type,document.occurred_at,document.source_id,
             document.source_fingerprint,document.quantity,document.capital_rub,
             document.created_at
    ORDER BY document.occurred_at DESC,document.created_at DESC,document.document_id
    LIMIT ? OFFSET ?
"""
ORIGINAL_PROJECT = ff._project_documents
ORIGINAL_FUNCTIONAL_CONNECT = functional._connect_readonly
ORIGINAL_FF_CONNECT = ff._connect


class QueryConnection:
    def __init__(self, conn, *, legacy=False):
        self.conn = conn
        self.legacy = legacy

    def execute(self, sql, parameters=()):
        if self.legacy and "SELECT document.*," in sql and "AS sku_count" in sql:
            return self.conn.execute(LEGACY_QUERY, parameters)
        return self.conn.execute(sql, parameters)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.conn.close()


@contextmanager
def observed_reads(*, legacy=False):
    """Legacy executes the pre-change join/full hidden-document projection."""
    stats = {"steps": 0, "sql": []}

    def connect(factory, path):
        conn = factory(path)
        conn.set_progress_handler(lambda: stats.__setitem__("steps", stats["steps"] + 1000) or 0, 1000)
        conn.set_trace_callback(stats["sql"].append)
        return conn

    with ExitStack() as stack:
        stack.enter_context(patch.object(functional, "_connect_readonly", lambda path: QueryConnection(
            connect(ORIGINAL_FUNCTIONAL_CONNECT, path), legacy=legacy)))
        # FF needs an actual sqlite connection for the unchanged valuation owner.
        connections = []

        def connect_ff(path):
            conn = connect(ORIGINAL_FF_CONNECT, path)
            connections.append(conn)
            return conn

        stack.enter_context(patch.object(ff, "_connect", connect_ff))
        if legacy:
            stack.enter_context(patch.object(ff, "_project_documents", lambda conn, **kwargs: ORIGINAL_PROJECT(conn)))
            stack.enter_context(patch.object(ff, "_hidden_functional_documents_count", return_value=0))
        try:
            yield stats
        finally:
            for conn in connections:
                conn.close()


class DocumentReadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory(prefix="warehouse-documents-speed-")
        cls.runtime = RegistryUploadDbBackedRuntime(runtime_dir=Path(cls.temp.name) / "runtime")
        _seed_business_documents(cls.runtime)
        cls.path = cls.runtime.db_path
        with sqlite3.connect(cls.path) as conn:
            functional.ensure_warehouse_functional_schema(conn)
            for stage in functional.STAGES:
                for index in range(350):
                    identity = f"{stage}-{index:04d}"
                    version = f"v-{index % 7}"
                    # Ties, empty documents, zero quantities, and unknown types.
                    conn.execute(f"INSERT INTO {DOCUMENTS} VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
                        identity, version, stage,
                        ["warehouse_sync", "wb_doprinato", "custom"][index % 3],
                        f"2026-08-{index % 28 + 1:02d}", identity, identity,
                        "0" if index % 13 == 0 else "64.25", "1234.567", "{}", "2026-08-31T12:00:00Z",
                    ))
                    conn.executemany(f"INSERT INTO {LINES} VALUES(?,?,?,?,?,?,?,?,?)", (
                        (f"{identity}-{line}", identity, version, line + 1, "1", "20", "20", "{}", "2026-08-31")
                        for line in range(0 if index % 37 == 0 else 64)
                    ))
                    conn.execute(f"INSERT INTO {LINES} VALUES(?,?,?,?,?,?,?,?,?)", (
                        identity + "-wrong-version", identity, "other-version", 999, "1", "20", "20", "{}", "2026-08-31",
                    ))
        cls.block = functional.WarehouseFunctionalBlock.__new__(functional.WarehouseFunctionalBlock)
        cls.block.runtime = SimpleNamespace(db_path=cls.path)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def compare(self, stage, **kwargs):
        with observed_reads(legacy=True):
            expected = self.block.warehouse_documents_page(stage, **kwargs)
        with observed_reads() as stats:
            actual = self.block.warehouse_documents_page(stage, **kwargs)
        self.assertEqual(expected, actual)  # Includes rows/order/counts/etag/bytes.
        return actual, stats

    def test_all_stages_pages_and_boundaries(self):
        for stage in functional.STAGES:
            for page, limit in [(1, 25), (2, 17), (4, 100), (99, 100), (0, 0), (-1, 300)]:
                with self.subTest(stage=stage, page=page, limit=limit):
                    self.compare(stage, page=page, limit=limit)

    def test_ff_filters_and_technical_archive_are_exact(self):
        cases = [
            {}, {"include_technical": True},
            *({"effect": value} for value in sorted(ff.ALLOWED_EFFECTS)),
            *({"reason": value} for value in sorted(ff.ALLOWED_REASONS)),
            {"business_date_from": "2026-08-01", "business_date_to": "2026-08-02"},
            *({"search": value} for value in ["101", "INV-CN-42", "  Ручной   документ  ", "missing", "Склад FF"]),
            {"include_technical": True, "search": "ff-", "page": 2, "limit": 10},
            {"effect": "incoming", "reason": "supplier_receipt", "search": "101"},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                self.compare("ff", **kwargs)
        page, stats = self.compare("ff")
        self.assertEqual(page["hidden_technical_count"], 350)
        self.assertFalse(any(LINES in sql for sql in stats["sql"]))
        archive, stats = self.compare("ff", include_technical=True)
        self.assertTrue(any(LINES in sql for sql in stats["sql"]))
        self.assertGreater(archive["page"]["total_count"], page["page"]["total_count"])

    def test_fresh_reads_after_document_changes(self):
        before = self.block.warehouse_documents_page("ff")["hidden_technical_count"]
        with sqlite3.connect(self.path) as conn:
            conn.execute(f"INSERT INTO {DOCUMENTS} VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
                "fresh", "fresh-v", "ff", "warehouse_sync", "2099-01-01", "new", "new", "0", "0", "{}", "2099-01-01"))
        try:
            fresh, _ = self.compare("ff")
            self.assertEqual(fresh["hidden_technical_count"], before + 1)
            self.compare("ff", include_technical=True)
        finally:
            with sqlite3.connect(self.path) as conn:
                conn.execute(f"DELETE FROM {DOCUMENTS} WHERE document_id='fresh'")
        self.assertEqual(self.compare("ff")[0]["hidden_technical_count"], before)

    def test_incomplete_optional_schema_and_missing_source(self):
        for table_set in [(), (DOCUMENTS,), (LINES,)]:
            with self.subTest(tables=table_set), TemporaryDirectory() as tmp:
                path = Path(tmp) / "partial.sqlite3"
                with sqlite3.connect(path) as conn:
                    for table in table_set:
                        if table == DOCUMENTS:
                            conn.execute(f"CREATE TABLE {DOCUMENTS}(warehouse_key TEXT)")
                        else:
                            conn.execute(f"CREATE TABLE {LINES}(line_id TEXT)")
                view = ff.FfWarehouseDocumentView(db_path=path)
                with observed_reads(legacy=True):
                    expected = view.page()
                self.assertEqual(expected, view.page())
        with TemporaryDirectory() as tmp:
            view = ff.FfWarehouseDocumentView(db_path=Path(tmp) / "absent.sqlite3")
            with self.assertRaises(sqlite3.OperationalError):
                view.page()
        for kwargs in [{"effect": "bad"}, {"reason": "bad"}, {"business_date_from": "bad"},
                       {"business_date_from": "2026-08-02", "business_date_to": "2026-08-01"},
                       {"search": "x" * 121}]:
            with self.assertRaises(ff.FfWarehouseDocumentsError):
                self.block.warehouse_documents_page("ff", **kwargs)

    def test_speed_and_read_only_contract(self):
        before_digest = hashlib.sha256(self.path.read_bytes()).hexdigest()
        for stage in ("production", "china_to_ff", "wb", "ff"):
            measurements = {}
            work = {}
            for legacy in (True, False):
                times = []
                for _ in range(3):
                    with observed_reads(legacy=legacy) as stats:
                        start = perf_counter()
                        result = self.block.warehouse_documents_page(stage)
                        times.append((perf_counter() - start) * 1000)
                    self.assertTrue(result["documents"])
                    self.assertFalse(any(sql.lstrip().split()[0].upper() in
                        {"INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER", "REPLACE"} for sql in stats["sql"]))
                measurements[legacy] = statistics.median(times)
                work[legacy] = stats["steps"]
            # Deterministic SQLite work, rather than a machine-dependent timer gate.
            self.assertLess(work[False], work[True] * 0.35)
            print(f"{stage}: median {measurements[True]:.2f} → {measurements[False]:.2f} ms; SQLite steps {work[True]} → {work[False]}")
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before_digest)


if __name__ == "__main__":
    unittest.main()
