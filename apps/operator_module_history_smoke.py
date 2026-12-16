#!/usr/bin/env python3
"""Verify a federated journal while the cleaner changes owners or loses a source."""
from contextlib import contextmanager
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.search_cluster_cleaner_write_fixture import fixture, hold_fixture_rollback_window
from apps.search_cluster_cleaner_separation_smoke import split
from packages.application import operator_operations as journal
from packages.application import operator_cleaner_operations as requests
from packages.application import change_registry_search_cluster as cluster
from packages.application.change_registry import ChangeRegistryRepository
from packages.application.change_registry_observer import ChangeRegistryReadSurface
from packages.application.change_registry_writer import InternalWriterRegistry
from packages.application.operator_external_operations import read_native
from packages.application.search_cluster_cleaner_migration import localize, rollback
from packages.contracts.search_cluster_cleaner import Account, Target

STAMP = '2026-09-11T00:00:00Z'
SELLER = 'journal-seller'
BEFORE = dict(original_price_minor=10000, discount_bps=1000, seller_price_minor=9000)
AFTER = dict(original_price_minor=12000, discount_bps=1000, seller_price_minor=10800)


@contextmanager
def hidden(path):
    backup = path.with_name(path.name + '.offline')
    path.rename(backup)
    try:
        yield
    finally:
        backup.rename(path)


def add_cluster(conn, identity, seller=SELLER):
    cluster.prepare_in_transaction(
        conn, operation_id=identity, account=Account(seller, 'seller-portal-primary'),
        target=Target(11, 101), queries=['new'], returns=['old'],
        created_at=STAMP, before_at=STAMP, provenance={'fixture': True},
    )
    cluster.confirm_in_transaction(
        conn, operation_id=identity, present_queries=['new'], observed_at=STAMP,
        before_at=STAMP, evidence={'minus': ['new'], 'receipt': identity},
    )


class ModuleHistoryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'CLEANER_SERVICE_PROCESS': '1'}))
        self.f = self.enterContext(fixture())
        runtime = self.f.store.registry.runtime_dir
        self.db = self.f.store.registry.resolve('operational')
        self.scope = ChangeRegistryReadSurface(runtime, seller_id=SELLER)
        self.repo = ChangeRegistryRepository(runtime)
        self.args = dict(allowed_domains={'keyword_cleaner', 'wb_prices'}, external_scope=self.scope)
        self.writer = InternalWriterRegistry(runtime_dir=runtime, seller_id=SELLER,
                                             account_scope=self.scope.account_scope, timestamp_factory=lambda: STAMP)
        self.price = self.writer.prepare_price(
            source_surface='prices_upload', native_operation_id='price-wire', actor='manager',
            nm_id=101, before=BEFORE, requested=AFTER, explicit_fields=('original_price_minor',), requested_at=STAMP,
        )
        self.writer.submitted(self.price, receipt_reference='native-price:one', receipt_basis={'id': 1})
        self.writer.confirm_price(self.price, confirmed=AFTER, readback_basis=AFTER, receipt_reference='native-price:one')
        with self.f.store.transaction() as conn:
            add_cluster(conn, 'old-cleaner-id')
            add_cluster(conn, 'private-id', seller='different-seller')
        self.original = self.detail('old-cleaner-id')
        split(self.f)
        localize(self.f.store, self.f.guard, evidence='existing transport fixture')
        with self.f.store.transaction() as conn:
            add_cluster(conn, 'new-cleaner-id')

    def detail(self, identity, **kwargs):
        return journal.read_acceptance(self.db, identity, **self.args, **kwargs)

    def page(self, **kwargs):
        return journal.journal(self.db, **self.args, **kwargs)

    @staticmethod
    def fact_id(conn, identity):
        return conn.execute(
            "SELECT l.fact_id FROM change_registry_fact_links l JOIN change_registry_items i USING(change_item_id) "
            "WHERE i.operation_id=? LIMIT 1", (identity,),
        ).fetchone()[0]

    def test_native_ids_confirmations_pages_and_rollback(self):
        page = self.page()
        ids = [row['operation_id'] for row in page['items']]
        self.assertEqual((page['status'], page['total']), ('ready', 3))
        self.assertEqual(ids, sorted([self.price.operation_id, 'new-cleaner-id', 'old-cleaner-id'], reverse=True))
        self.assertEqual([self.page(page=i, limit=1)['items'][0]['operation_id'] for i in (1, 2, 3)], ids)
        self.assertEqual(self.page(search='private-id')['total'], 0)
        self.assertEqual(self.page(search='new-cleaner-id')['total'], 1)
        self.assertEqual(self.original['confirmed_count'], 2)
        self.assertEqual(self.detail('old-cleaner-id'), self.original)
        for identity in ('old-cleaner-id', 'new-cleaner-id'):
            read = read_native(self.db, domain='keyword_cleaner', native_id=identity,
                               scope=self.scope, allowed_domains=self.args['allowed_domains'])
            self.assertEqual((read['operation_id'], read['confirmed_count']), (identity, 2))
        self.assertEqual(len(self.repo.read_search_cluster_evidence('new-cleaner-id')), 2)
        with self.f.store.audit_source() as conn:
            fact = self.fact_id(conn, 'new-cleaner-id')
        note = self.scope.annotate(dict(subject_kind='fact', subject_id=fact, comment='verified'), actor='manager', now=STAMP)
        self.assertEqual(note['subject_id'], fact)
        hold_fixture_rollback_window(self.f.store.registry.runtime_dir)
        rollback(self.f.store, self.f.guard, evidence='return journal fixture')
        self.assertEqual(self.page()['items'], page['items'])
        self.assertTrue(self.scope._owns_subject('fact', fact))

    def test_independent_availability_and_price_annotation(self):
        with hidden(self.f.store.path):
            page = self.page()
            self.assertEqual((page['status'], page['unavailable_domains'], page['total']), ('partial', ['keyword_cleaner'], 1))
            self.assertEqual(self.detail(self.price.operation_id)['domain'], 'wb_prices')
            self.assertEqual(self.writer.find_by_receipt('native-price:one').operation_id, self.price.operation_id)
            with self.f.store.registry.session('operational', mode='ro', operation='fixture_find_price_fact') as conn:
                fact = self.fact_id(conn, self.price.operation_id)
            note = self.scope.annotate(dict(subject_kind='fact', subject_id=fact, comment='verified'), actor='manager', now=STAMP)
            self.assertEqual(note['subject_id'], fact)
            with self.assertRaises(journal.HistoryUnavailable):
                self.detail('old-cleaner-id')
            self.assertEqual(journal.journal(self.db, allowed_domains={'wb_prices'}, external_scope=self.scope)['status'], 'ready')
            self.assertIsNone(read_native(self.db, domain='keyword_cleaner', native_id='old-cleaner-id',
                                          allowed_domains={'wb_prices'}, scope=self.scope))
        with hidden(self.db):
            page = self.page()
            self.assertEqual((page['unavailable_domains'], page['total']), (['wb_prices'], 2))
            self.assertEqual(self.detail('new-cleaner-id')['confirmed_count'], 2)

    def test_missing_runtime_markers_do_not_expose_frozen_requests(self):
        from packages.contracts.search_cluster_cleaner import CleanerError
        store = self.f.store
        account = self.f.account
        scope = requests.CleanerScope(store.registry.runtime_dir, account.key, account.seller_id,
                                      account.account_scope, 'g1', 'owner')
        args = dict(allowed_domains={requests.DOMAIN}, cleaner_scope=scope)
        self.assertEqual(journal.journal(self.db, **args)['status'], 'ready')
        config = self.f.guard.directory / 'stage-e-config.json'
        marker = store.registry.runtime_dir / 'cleaner_storage_transition.json'
        with patch.dict(os.environ, {'CLEANER_STAGE_E_CONFIG_PATH': str(config)}), hidden(store.manifest_path), hidden(marker):
            page = journal.journal(self.db, **args)
            self.assertEqual((page['status'], page['unavailable_domains']), ('partial', [requests.DOMAIN]))
            with self.assertRaises(journal.HistoryUnavailable):
                journal.read_acceptance(self.db, 'cleaner-request:previous', **args)
            with self.assertRaises(CleanerError):
                requests.separated_items(selected={requests.DOMAIN}, scope=scope)
            with store.registry.session('operational', mode='ro', operation='restored_request_fixture') as old:
                with self.assertRaises(CleanerError):
                    requests.source(old, selected={requests.DOMAIN}, scope=scope, db_path=self.db)

    def test_same_identity_in_different_sources_requires_domain(self):
        with self.f.store.transaction() as conn:
            add_cluster(conn, self.price.operation_id)
        self.assertEqual(self.page()['total'], 4)
        with self.assertRaisesRegex(ValueError, 'requires_domain'):
            self.detail(self.price.operation_id)
        for domain in self.args['allowed_domains']:
            self.assertEqual(self.detail(self.price.operation_id, domain=domain)['domain'], domain)


if __name__ == '__main__':
    unittest.main()
