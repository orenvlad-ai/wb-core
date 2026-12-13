#!/usr/bin/env python3
"""Current HTTP projection parity, invalidation and reader isolation."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from contextlib import closing
from datetime import timedelta
from pathlib import Path
import os
import sqlite3
import sys
from types import SimpleNamespace
import unittest
import zlib
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import fbs_accounting_runtime_smoke as fixture
from packages.application import fbs_accounting_runtime as accounting
from packages.application import fbs_current_snapshot_policy as policy
from packages.application.fbs_inventory_http_read import InventoryHttpReadCache
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint


class HttpReadTests(unittest.TestCase):
    setUp = fixture.RuntimeTests.setUp
    opening = fixture.RuntimeTests.opening

    def cache(self, **kwargs):
        cache = InventoryHttpReadCache(**kwargs)
        self.addCleanup(cache.close)
        return cache

    def test_parity_and_one_decode_with_response_isolation(self):
        self.opening()
        expected = accounting.load_inventory(self.root, now=self.now)
        cache = self.cache()
        with patch.object(accounting, 'unpack', wraps=accounting.unpack) as unpack:
            with ThreadPoolExecutor(max_workers=4) as executor:
                results = list(executor.map(lambda _: cache.load(self.root, now=self.now), range(8)))
            self.assertEqual(unpack.call_count, 1)
        for result in results:
            self.assertEqual(result.payload(), expected.payload())
            self.assertEqual(result.planning_payload(), expected.planning_payload())
            self.assertEqual(result.warehouse_detail(), expected.warehouse_detail())
        changed = results[0].payload()
        changed['quality'] = 'corrupt response'
        self.assertEqual(cache.load(self.root, now=self.now).payload(), expected.payload())
        self.assertFalse(cache._connection.in_transaction)
        self.assertEqual(cache._connection.execute('PRAGMA query_only').fetchone()[0], 1)

    def test_freshness_policy_time_and_day_are_live(self):
        self.opening()
        cache = self.cache()
        self.assertEqual(cache.load(self.root, now=self.now).payload()['quality'], 'preliminary')
        for now in (self.now, self.now + timedelta(seconds=1), self.now + timedelta(days=1)):
            with patch.object(policy, 'resolve_current_snapshot_policy', return_value=SimpleNamespace(book_max_age_seconds=0)):
                result = cache.load(self.root, now=now).payload()
                self.assertEqual(result, accounting.load_inventory(self.root, now=now).payload())
                self.assertEqual(result['quality'], 'preliminary' if now == self.now else 'unavailable')
        with patch.object(policy, 'resolve_current_snapshot_policy', side_effect=policy.FbsSnapshotPolicyError('invalid')):
            self.assertEqual(cache.load(self.root, now=self.now).payload(), accounting.load_inventory(self.root, now=self.now).payload())

    def test_committed_revision_in_delete_and_wal_is_live(self):
        book, version = self.opening()
        cache = self.cache()
        for journal in ('DELETE', 'WAL'):
            cache.close()
            with closing(sqlite3.connect(accounting.path(self.root))) as conn, conn:
                conn.execute('PRAGMA journal_mode=' + journal)
            self.assertIsNotNone(cache.load(self.root, now=self.now))
            inactive = deepcopy(book)
            inactive['active'] = False
            version = accounting.save(self.root, inactive, expected=version, operation_id='off-' + journal)
            self.assertIsNone(cache.load(self.root, now=self.now))
            book['http_fixture_revision'] = journal
            version = accounting.save(self.root, book, expected=version, operation_id='on-' + journal)
            self.assertEqual(cache.load(self.root, now=self.now).payload(), accounting.load_inventory(self.root, now=self.now).payload())
            self.assertEqual(cache.load_allocation_inputs(self.root, now=self.now)[1], version)

    def test_same_revision_blob_tampering_fails_closed(self):
        self.opening()
        cache = self.cache()
        cache.load(self.root, now=self.now)
        with closing(sqlite3.connect(accounting.path(self.root))) as conn, conn:
            conn.execute("UPDATE accounting_blobs SET payload=x'0000' WHERE digest=(SELECT digest FROM accounting_blobs LIMIT 1)")
        with self.assertRaises((ValueError, zlib.error)):
            cache.load(self.root, now=self.now)
        self.assertIsNone(cache._key)

    def test_replacement_and_absence_do_not_return_cached_book(self):
        self.opening()
        cache = self.cache()
        cache.load(self.root, now=self.now)
        file = accounting.path(self.root)
        replacement = file.with_suffix('.replacement')
        with closing(sqlite3.connect(file)) as source, closing(sqlite3.connect(replacement)) as target, target:
            source.backup(target)
            target.execute('DELETE FROM accounting_current')
        os.replace(replacement, file)
        self.assertIsNone(cache.load(self.root, now=self.now))
        file.unlink()
        self.assertIsNone(cache.load(self.root, now=self.now))
        self.assertFalse(file.exists())

    def test_budget_overflow_keeps_no_projection(self):
        self.opening()
        cache = self.cache(max_bytes=1)
        with patch.object(accounting, 'unpack', wraps=accounting.unpack) as unpack:
            for _ in range(2):
                self.assertIsNotNone(cache.load(self.root, now=self.now))
            self.assertEqual(unpack.call_count, 2)
        self.assertIsNone(cache._book)

    def test_cold_read_holds_no_transaction_and_detects_concurrent_commit(self):
        self.opening()
        cache = self.cache()
        original = accounting.unpack
        def changing_unpack(conn, text):
            self.assertFalse(conn.in_transaction)
            full = original(conn, text)
            if unpack.call_count == 1:
                with closing(sqlite3.connect(accounting.path(self.root))) as writer, writer:
                    writer.execute("INSERT INTO accounting_blobs VALUES(?,?)", ("unreferenced-fixture", b"fixture"))
            return full
        with patch.object(accounting, 'unpack', side_effect=changing_unpack) as unpack:
            value = cache.load(self.root, now=self.now)
            self.assertEqual(unpack.call_count, 2)
        self.assertEqual(value.payload(), accounting.load_inventory(self.root, now=self.now).payload())
        self.assertIsNotNone(cache._key)
        self.assertEqual(cache.load(self.root, now=self.now).payload(), accounting.load_inventory(self.root, now=self.now).payload())

    def test_allocation_projection_budget_and_revision_identity(self):
        book, version = self.opening()
        cache = self.cache()
        with patch.object(accounting, 'unpack', wraps=accounting.unpack) as unpack:
            cache.load(self.root, now=self.now)
            inputs = cache.load_allocation_inputs(self.root, now=self.now)
            self.assertEqual(unpack.call_count, 1)
        self.assertEqual(inputs[1], version)
        self.assertNotIn('presentations', inputs[0])
        self.assertNotIn('observed_documents', inputs[0]['state'])
        inputs[0]['active'] = False
        self.assertTrue(cache.load_allocation_inputs(self.root, now=self.now)[0]['active'])
        tiny = self.cache(allocation_max_bytes=1)
        with patch.object(accounting, 'unpack', wraps=accounting.unpack) as unpack:
            fallback = tiny.load_allocation_inputs(self.root, now=self.now)
            self.assertEqual(unpack.call_count, 1)
        self.assertEqual(fallback, (book, version))
        self.assertIsNone(tiny.load_allocation_inputs(self.root, now=self.now))
        self.assertIsNone(tiny._allocation_inputs)
        self.assertIsNotNone(tiny._book)
        book['publication_error'] = {'reason': 'changed'}
        version = accounting.save(self.root, book, expected=version, operation_id='allocation-error')
        inputs = cache.load_allocation_inputs(self.root, now=self.now)
        self.assertEqual(inputs[1], version)
        self.assertEqual(inputs[0]['publication_error'], book['publication_error'])
        book['state']['periods'][self.day]['document_valuation'] = None
        version = accounting.save(self.root, book, expected=version, operation_id='allocation-unknown-shape')
        with patch.object(accounting, 'unpack', wraps=accounting.unpack) as unpack:
            self.assertEqual(cache.load_allocation_inputs(self.root, now=self.now), (book, version))
            self.assertEqual(unpack.call_count, 1)
        self.assertIsNone(cache._allocation_inputs)
        with closing(sqlite3.connect(accounting.path(self.root))) as conn, conn:
            conn.execute("UPDATE accounting_blobs SET payload=x'0000' WHERE digest=(SELECT digest FROM accounting_blobs LIMIT 1)")
        with self.assertRaises((ValueError, zlib.error)):
            cache.load_allocation_inputs(self.root, now=self.now)
        self.assertIsNone(cache._allocation_inputs)

    def test_allocation_projection_respects_pinned_window(self):
        cache = self.cache()
        with patch('packages.application.web_vitrina_window_read_context.active_window_read_context', return_value=object()), \
             patch.object(accounting, 'load_detached', side_effect=AssertionError('escaped pinned window')):
            self.assertIsNone(cache.load_allocation_inputs(self.root, now=self.now))

    def test_http_uses_native_cache_only_without_explicit_pin(self):
        from packages.application.sheet_vitrina_v1_web_vitrina import SheetVitrinaV1WebVitrinaBlock
        from packages.application.fbs_inventory_http_read import HTTP_INVENTORY_READ_CACHE
        api = RegistryUploadHttpEntrypoint.__new__(RegistryUploadHttpEntrypoint)
        block = api.web_vitrina_block = SheetVitrinaV1WebVitrinaBlock.__new__(SheetVitrinaV1WebVitrinaBlock)
        block.runtime = SimpleNamespace(runtime_dir=self.root)
        block.now_factory = lambda: self.now
        block.fbs_inventory_snapshot = None
        pin = object()
        with patch.object(HTTP_INVENTORY_READ_CACHE, "load", return_value="cached") as load:
            self.assertEqual(api._http_fbs_inventory_snapshot(), "cached")
            block.fbs_inventory_snapshot = pin
            self.assertIs(api._http_fbs_inventory_snapshot(), pin)
            api.web_vitrina_block = SimpleNamespace(fbs_inventory_snapshot=pin)
            self.assertIs(api._http_fbs_inventory_snapshot(), pin)
            load.assert_called_once_with(self.root, now=self.now)

    def test_other_warehouses_do_not_load_fbs_book(self):
        class NoFbs:
            @property
            def fbs_inventory_snapshot(self):
                raise AssertionError('unrelated FBS history loaded')
        api = RegistryUploadHttpEntrypoint.__new__(RegistryUploadHttpEntrypoint)
        api.web_vitrina_block = NoFbs()
        api.warehouse_functional_block = SimpleNamespace(warehouse_detail=lambda key: {'status': 'ready', 'key': key})
        for key in ('production', 'wb', 'wb_acceptance_discrepancy'):
            self.assertEqual(api.handle_warehouse_detail_request(key), {'status': 'ready', 'key': key})


if __name__ == '__main__':
    unittest.main()
