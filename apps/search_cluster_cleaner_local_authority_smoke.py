#!/usr/bin/env python3
"""Loopback WB, disposable DBs: authoritative history and zero operational writers."""
from contextlib import contextmanager, closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.search_cluster_cleaner_write_fixture import fixture
from apps.search_cluster_cleaner_separation_smoke import split, common_count
from packages.application.search_cluster_cleaner_migration import localize, rollback, shadow_import, cutover
from packages.application.search_cluster_cleaner_audit_transport import audit_status, deliver_audit, require_dispatch_capacity
from packages.application.search_cluster_cleaner_store import CleanerStore
from packages.application.search_cluster_cleaner_writer import CleanerReadback
from packages.application.change_registry import ChangeRegistryRepository
from packages.contracts.search_cluster_cleaner import CleanerError, Target


class LocalRepository(ChangeRegistryRepository):
    def __init__(self, store):
        super().__init__(store.registry.runtime_dir)
        self.store = store

    @contextmanager
    def _transaction(self, operation):
        with self.store.audit_source_transaction() as c:
            assert c is not None
            yield c


class AuthorityChecks(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {'CLEANER_SERVICE_PROCESS': '1'})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def activate(self, f):
        split(f)
        result = localize(f.store, f.guard, evidence='synthetic local authority')
        f.guard.activate(account=f.account, generation='g1', evidence='synthetic activate')
        return result

    def run_once(self, f):
        f.start()
        with f.worker() as (w, _, __):
            return w.tick()

    def test_warehouse_writer_lost_response_restart_zero_common_writes(self):
        with fixture() as f:
            self.activate(f)
            f.fake.mode = 'timeout'
            calls = []
            original = f.store.registry.session
            @contextmanager
            def observed(role, **kwargs):
                calls.append((role, kwargs.get('mode'), kwargs.get('operation')))
                if role == 'operational' and kwargs.get('mode') == 'rw':
                    raise AssertionError('operational write attempted')
                with original(role, **kwargs) as c:
                    yield c
            # A real SQLite RESERVED write lock stays held through worker/readback.
            with original('operational', mode='rw', operation='fixture_warehouse') as warehouse:
                warehouse.execute('BEGIN IMMEDIATE')
                warehouse.execute('UPDATE cleaner_settings SET cursor=cursor+1')
                with patch.object(f.store.registry, 'session', observed):
                    self.run_once(f)
                    f.clock.advance(100)
                    CleanerReadback(f.app, f.source, generation='g1').tick()
                    restarted = CleanerStore(f.store.registry)
                    self.assertEqual(restarted.audit_source_descriptor()['mode'], 'local')
                    self.assertEqual(deliver_audit(restarted)['mode'], 'local')
                    self.assertEqual(audit_status(restarted)['pending'], 0)
                    with restarted.audit_source() as c:
                        self.assertEqual(c.execute('SELECT count(*) FROM change_registry_facts').fetchone()[0], 2)
                warehouse.commit()
            self.assertEqual(len(f.fake.writes), 1)
            self.assertEqual(f.rows('cleaner_write_operations')[0]['dispatch_count'], 1)
            self.assertEqual(f.rows('cleaner_write_operations')[0]['state'], 'confirmed')
            self.assertEqual(common_count(f, 'change_registry_facts'), 0)
            self.assertFalse(any(mode == 'rw' for _, mode, _ in calls))

    def test_no_receiver_dependency_or_accumulating_transport_backpressure(self):
        with fixture() as f:
            self.activate(f)
            with f.store.registry.session('operational', mode='rw', operation='fixture_receiver_restore') as c:
                c.execute("UPDATE cleaner_audit_receiver SET generation='restored-common'")
                c.commit()
            with patch('packages.application.search_cluster_cleaner_audit_transport.MAX_PENDING', 1):
                self.run_once(f)
                require_dispatch_capacity(f.store)
            self.assertEqual(audit_status(f.store)['pending'], 0)
            self.assertEqual(f.count('cleaner_audit_outbox'), 2)
            self.assertEqual(f.rows('cleaner_audit_reservations')[0]['released'], 1)
            self.assertEqual(len(f.fake.writes), 1)

    def test_generation_path_and_account_fail_closed(self):
        for field, value in [('generation','wrong'), ('storage_path','/wrong'), ('accounts','[]'), ('stream_id','wrong')]:
            with self.subTest(field=field), fixture() as f:
                self.activate(f)
                # Raw synthetic corruption, not a permitted application write.
                with closing(sqlite3.connect(f.store.path)) as c:
                    c.execute(f'UPDATE cleaner_audit_authority SET {field}=?', (value,))
                    c.commit()
                with self.assertRaises(CleanerError):
                    require_dispatch_capacity(f.store)
                with self.assertRaises(CleanerError):
                    f.store.audit_source_descriptor()
                self.assertEqual(len(f.fake.writes), 0)

    def test_nested_read_is_query_only_and_annotation_routes_locally(self):
        with fixture() as f:
            self.activate(f)
            self.run_once(f)
            operation = f.rows('cleaner_write_operations')[0]['operation_id']
            with f.store.audit_source() as outer:
                with f.store.audit_source() as inner:
                    self.assertIs(outer, inner)
                    with self.assertRaises(sqlite3.OperationalError):
                        inner.execute('UPDATE cleaner_settings SET cursor=99')
                with self.assertRaises(RuntimeError):
                    with f.store.audit_source_transaction():
                        pass
            LocalRepository(f.store).append_annotation_revision(
                annotation_revision_id='fixture-local-note', subject_kind='operation', subject_id=operation,
                actor_principal='owner', created_at='2026-09-11T01:00:00Z', comment='retained local note')
            self.assertEqual(f.count('change_registry_annotation_revisions'), 1)
            self.assertEqual(common_count(f, 'change_registry_annotation_revisions'), 0)

    def test_import_legacy_only_other_scope_history_and_lossless_rollback(self):
        from packages.application.change_registry_search_cluster import prepare_in_transaction
        from packages.contracts.search_cluster_cleaner import Account
        with fixture() as f:
            split(f)
            # An old surface operation which has no cleaner_write_operations row.
            with f.store.registry.session('operational', mode='rw', operation='fixture_legacy_history') as c:
                c.execute('BEGIN IMMEDIATE')
                prepare_in_transaction(c, operation_id='legacy-only-operation', account=Account('other-seller','other-scope'),
                    target=Target(22,202), queries=['historical query'], created_at='2026-09-11T00:00:00Z',
                    before_at='2026-09-11T00:00:00Z', provenance={'historical':True}, actor='owner', source='automatic')
                c.commit()
            ChangeRegistryRepository(f.store.registry.runtime_dir).append_annotation_revision(
                annotation_revision_id='fixture-old-note', subject_kind='operation', subject_id='legacy-only-operation',
                actor_principal='owner', created_at='2026-09-11T00:01:00Z', comment='old note')
            localize(f.store, f.guard, evidence='import all scopes')
            f.guard.activate(account=f.account, generation='g1', evidence='synthetic activate')
            self.run_once(f)
            LocalRepository(f.store).append_annotation_revision(
                annotation_revision_id='fixture-new-note', subject_kind='operation', subject_id='legacy-only-operation',
                parent_revision_id='fixture-old-note', actor_principal='owner', created_at='2026-09-11T00:02:00Z', comment='new note')
            self.assertEqual(f.count('change_registry_operations'), 2)
            result = rollback(f.store, f.guard, evidence='synthetic rollback')
            self.assertEqual(result['state'], 'rollback')
            self.assertTrue(f.guard._load()['hold'])
            self.assertEqual(common_count(f, 'change_registry_operations'), 2)
            self.assertEqual(common_count(f, 'change_registry_annotation_revisions'), 2)
            self.assertEqual(common_count(f, 'change_registry_facts'), 2)
            self.assertEqual(len(f.fake.writes), 1)
            self.assertEqual(f.rows('cleaner_write_operations')[0]['dispatch_count'], 1)

    def test_interrupted_upgrade_retries_same_generation_and_is_held(self):
        class Crash(BaseException):
            pass
        for stage in ['after_freeze', 'after_intent', 'after_local_copy', 'after_guard', 'after_manifest', 'after_done']:
            with self.subTest(stage=stage), fixture() as f:
                split(f)
                def hook(actual, transition):
                    if actual == stage:
                        raise Crash()
                with self.assertRaises(Crash):
                    localize(f.store, f.guard, evidence='synthetic crash', hook=hook)
                with self.assertRaises(CleanerError):
                    with f.store.transaction():
                        pass
                result = localize(f.store, f.guard, evidence='synthetic resume')
                self.assertEqual(f.store.audit_source_descriptor()['generation'], result['audit_generation'])
                self.assertTrue(f.guard._load()['hold'])
                self.assertEqual(localize(f.store, f.guard, evidence='idempotent'), result)
                self.assertEqual(len(f.fake.writes), 0)

    def test_divergent_annotation_branch_blocks_upgrade_without_losing_local_history(self):
        from apps.search_cluster_cleaner_separation_smoke import drain_audit
        with fixture() as f:
            split(f)
            self.run_once(f)
            drain_audit(f.store)
            operation = f.rows('cleaner_write_operations')[0]['operation_id']
            ChangeRegistryRepository(f.store.registry.runtime_dir).append_annotation_revision(
                annotation_revision_id='fixture-common-root', subject_kind='operation', subject_id=operation,
                actor_principal='owner', created_at='2026-09-11T01:00:00Z', comment='common')
            with f.store.transaction() as c:
                c.execute("INSERT INTO change_registry_annotation_revisions VALUES(?, 'operation', ?, 1, NULL, 'owner', '', 'local', '2026-09-11T01:00:00Z')",
                          ('fixture-local-root', operation))
            with self.assertRaises(CleanerError) as raised:
                localize(f.store, f.guard, evidence='conflict rehearsal')
            self.assertEqual(raised.exception.code, 'migration_history_conflict')
            self.assertTrue(f.guard._load()['hold'])
            self.assertEqual(f.rows('change_registry_annotation_revisions')[0]['annotation_revision_id'], 'fixture-local-root')
            self.assertEqual(len(f.fake.writes), 1)

    def test_old_local_backup_cannot_regain_dispatch_right(self):
        with fixture() as f:
            self.activate(f)
            backup_path = f.root / 'old-local.sqlite3'
            with f.store.read() as source, closing(sqlite3.connect(backup_path)) as backup:
                source.backup(backup)
            self.run_once(f)
            # Simulate restore of local DB while server-owned dispatch seals survive.
            with closing(sqlite3.connect(backup_path)) as source, closing(sqlite3.connect(f.store.path)) as target:
                source.backup(target)
            with self.assertRaises(CleanerError):
                with f.worker():
                    pass
            self.assertEqual(len(f.fake.writes), 1)

    def test_default_cutover_resumes_published_legacy_owner_before_localization(self):
        class Crash(BaseException):
            pass
        with fixture() as f:
            shadow = shadow_import(f.store, f.guard, evidence='synthetic')
            def hook(stage, transition):
                if stage == 'after_manifest' and transition['kind'] == 'cutover':
                    raise Crash()
            with self.assertRaises(Crash):
                cutover(f.store, f.guard, evidence='synthetic', expected_shadow_digest=shadow['digest'], hook=hook)
            result = cutover(f.store, f.guard, evidence='resume', expected_shadow_digest=shadow['digest'])
            self.assertEqual(result['audit_mode'], 'local')

    def test_manual_stage_entry_uses_local_business_generation(self):
        from apps.search_cluster_cleaner_stage_e import _config
        with fixture() as f:
            self.activate(f)
            package = f.root / 'synthetic-approved-package.json'
            package.write_text('{}')
            (f.guard.directory / 'stage-e-config.json').write_text(json.dumps(dict(
                seller_id=f.account.seller_id, account_scope=f.account.account_scope, generation='g1',
                owner_username='owner', approved_package_path=str(package))))
            # Fixture operational generation is 'monolith'; cleaner business
            # admission is 'g1'. The validated local owner is the correct source.
            with patch.dict(os.environ, {key:'' for key in ('SELLER_PORTAL_CANONICAL_SUPPLIER_ID',
                    'CLEANER_ACCOUNT_SCOPE', 'CLEANER_OPERATIONAL_GENERATION', 'CLEANER_OWNER_USERNAME',
                    'CLEANER_APPROVED_PACKAGE_PATH')}):
                config = _config(f.store.registry.runtime_dir, bootstrap=False, admission_dir=f.guard.directory)
                self.assertEqual(config[2], 'g1')
                self.assertEqual(config[1], f.account)

    def test_default_cutover_is_authoritative(self):
        with fixture() as f:
            shadow = shadow_import(f.store, f.guard, evidence='synthetic')
            result = cutover(f.store, f.guard, evidence='synthetic', expected_shadow_digest=shadow['digest'])
            self.assertEqual(result['audit_mode'], 'local')
            self.assertEqual(f.store.audit_source_descriptor()['mode'], 'local')


if __name__ == '__main__':
    unittest.main(verbosity=2)
