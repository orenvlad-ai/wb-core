#!/usr/bin/env python3
"""Administrative rollback rejects unproved physical sources; loopback WB only."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.search_cluster_cleaner_write_fixture import fixture, hold_fixture_rollback_window
from apps.search_cluster_cleaner_separation_smoke import split, common_count
from packages.application import search_cluster_cleaner_migration as migration
from packages.contracts.search_cluster_cleaner import CleanerError


class Crash(BaseException):
    pass


def copy_db(source, destination):
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)


def localize(f):
    migration.localize(f.store, f.guard, evidence='synthetic rollback source')
    f.guard.activate(account=f.account, generation='g1', evidence='synthetic activation')


def run_once(f):
    f.start()
    with f.worker() as (worker, _, __):
        worker.tick()


class RollbackSourceChecks(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {'CLEANER_SERVICE_PROCESS': '1'})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def reject_without_export(self, f, expected):
        attempts = []
        original = migration._connect
        operational = f.store.registry.resolve('operational').resolve()
        def connect(path, *, ro=False):
            if Path(path).resolve() == operational and not ro:
                attempts.append('operational_rw')
            return original(path, ro=ro)
        with patch.object(migration, '_connect', connect), \
             patch.object(migration, '_deliver_audit', side_effect=AssertionError('unproved source reached export')):
            with self.assertRaises(CleanerError) as raised:
                migration.rollback(f.store, f.guard, evidence='reject unproved rollback source')
        self.assertEqual(raised.exception.code, expected)
        self.assertEqual(attempts, [])

    def test_prelocal_source_without_new_seals_cannot_revert_owner(self):
        with fixture() as f:
            split(f)
            source = f.store.path
            old = f.root / 'pre-local.sqlite3'
            copy_db(source, old)
            localize(f)
            manifest = f.store.manifest_path.read_text()
            self.assertEqual(f.guard._load()['seals'], {})
            copy_db(old, source)
            hold_fixture_rollback_window(f.store.registry.runtime_dir)
            self.reject_without_export(f, 'audit_generation_mismatch')
            self.assertEqual(f.store.manifest_path.read_text(), manifest)
            self.assertEqual(f.guard._load()['storage_path'], str(source))
            self.assertEqual(common_count(f, 'cleaner_audit_inbox'), 0)
            self.assertEqual(len(f.fake.writes), 0)

    def test_same_generation_source_missing_accepted_seal_cannot_export(self):
        with fixture() as f:
            split(f)
            localize(f)
            source = f.store.path
            old = f.root / 'same-generation-before-send.sqlite3'
            copy_db(source, old)
            run_once(f)
            self.assertEqual(len(f.guard._load()['seals']), 1)
            manifest = f.store.manifest_path.read_text()
            copy_db(old, source)
            hold_fixture_rollback_window(f.store.registry.runtime_dir)
            self.reject_without_export(f, 'restore_journal_gap')
            self.assertEqual(f.store.manifest_path.read_text(), manifest)
            self.assertEqual(common_count(f, 'cleaner_audit_inbox'), 0)
            self.assertEqual(len(f.fake.writes), 1)

    def test_resume_after_guard_and_manifest_checks_retained_prior_owner(self):
        for boundary in ['after_guard', 'after_manifest']:
            with self.subTest(boundary=boundary), fixture() as f:
                split(f)
                source = f.store.path
                old = f.root / 'pre-local.sqlite3'
                valid = f.root / 'valid-local.sqlite3'
                copy_db(source, old)
                localize(f)
                copy_db(source, valid)
                def crash(stage, transition):
                    if stage == boundary:
                        raise Crash()
                hold_fixture_rollback_window(f.store.registry.runtime_dir)
                with self.assertRaises(Crash):
                    migration.rollback(f.store, f.guard, evidence='interrupt owner transfer', hook=crash)
                copy_db(old, source)
                self.reject_without_export(f, 'audit_generation_mismatch')
                self.assertTrue(f.guard._load()['hold'])
                with self.assertRaises(CleanerError):
                    f.guard.activate(account=f.account, generation='g1', evidence='must remain held')
                copy_db(valid, source)
                result = migration.rollback(f.store, f.guard, evidence='resume exact valid source')
                self.assertEqual(result['state'], 'rollback')
                self.assertTrue(f.guard._load()['hold'])
                self.assertEqual(len(f.fake.writes), 0)

    def test_valid_local_and_legacy_transport_rollback_preserve_effects(self):
        for authoritative in [False, True]:
            with self.subTest(authoritative=authoritative), fixture() as f:
                split(f)
                if authoritative:
                    localize(f)
                run_once(f)
                operation = f.rows('cleaner_write_operations')[0]['operation_id']
                hold_fixture_rollback_window(f.store.registry.runtime_dir)
                result = migration.rollback(f.store, f.guard, evidence='valid synthetic rollback')
                self.assertEqual(result['state'], 'rollback')
                self.assertEqual(common_count(f, 'change_registry_facts'), 2)
                self.assertEqual(common_count(f, 'cleaner_audit_inbox'), 2)
                self.assertEqual(f.rows('cleaner_write_operations')[0]['operation_id'], operation)
                self.assertEqual(f.rows('cleaner_write_operations')[0]['dispatch_count'], 1)
                self.assertEqual(len(f.fake.writes), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
