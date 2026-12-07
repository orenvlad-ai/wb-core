#!/usr/bin/env python3
"""Mixed UI/domain ownership, real SQLite publication boundaries and keyed CAS."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from pathlib import Path
import json
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from packages.application import personal_ui_store as ui, personal_ui_mixed as mixed
from packages.application import registry_upload_db_backed_runtime as native
from packages.application import operator_business_settings as business

STAMP = '2026-12-07T12:00:00Z'
KEY = 'sku_management'


class CommitProbe:
    def __init__(self, real, failure):
        self.real, self.failure, self.closed, self.armed = real, failure, False, False
    def __getattr__(self, name):
        return getattr(self.real, name)
    def __enter__(self):
        self.real.__enter__()
        return self
    def __exit__(self, *args):
        return self.real.__exit__(*args)
    def close(self):
        self.closed = True
        return self.real.close()
    def execute(self, sql, *args):
        if sql.startswith('INSERT INTO sheet_vitrina_v1_user_configs '):
            self.armed = True
        return self.real.execute(sql, *args)
    def commit(self):
        if self.armed and self.failure == 'before':
            raise RuntimeError('boundary-before-domain-commit')
        result = self.real.commit()
        if self.armed and self.failure == 'after':
            raise RuntimeError('boundary-after-domain-commit')
        return result


class MixedTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runtime = native.RegistryUploadDbBackedRuntime(Path(self.temp.name))
    def payload(self, key=KEY, **changes):
        value = {business.FIELDS[key]: mixed._default(key), 'table': {'visible_columns': ['product']}}
        value.update(changes)
        return value
    def save(self, payload, base=0, identity=None, user='alice', key=KEY):
        return self.runtime.save_sheet_vitrina_user_config(user_key=user, config_key=key,
            schema_version=1, payload=payload, updated_at=STAMP, expected_revision=base,
            operator_command=None if identity is None else dict(
                operation_id=identity, actor='actor', seller_id='seller'))
    def load(self, user='alice', key=KEY):
        return self.runtime.load_sheet_vitrina_user_config(user_key=user, config_key=key)
    def seed(self, payload, user='alice', key=KEY):
        with closing(native._connect(self.runtime.db_path)) as conn, conn:
            native._ensure_schema(conn)
            conn.execute('INSERT INTO '+ui.TABLE+' VALUES(?,?,?,?,?,?)',
                (user, key, 1, json.dumps(payload), STAMP, 1))
    def activate(self):
        with ui.lifecycle(self.runtime, True):
            ui.activate(self.runtime, explicit=True)
    def raw(self):
        with ui.source_reader(self.runtime) as conn:
            return ui.records(conn)
    def module(self):
        return ui.open_module(self.runtime, ui.marker(self.runtime))

    def test_first_default_view_never_opens_operational_writer_and_export_has_defaults(self):
        for key in business.FIELDS:
            with patch.object(native, '_connect', side_effect=AssertionError('operational writer')):
                result = self.save(self.payload(key), key=key)
                self.assertEqual(result['revision'], 1)
                self.assertEqual(result['config'][business.FIELDS[key]], mixed._default(key))
                self.assertEqual(self.load(key=key), result)
            self.assertFalse(self.runtime.db_path.exists())
            with self.module() as db:
                self.assertEqual(mixed.compose(db, ui.missing('alice', key)), result)

    def test_migration_exact_absent_table_and_partial_business_then_table_save_only(self):
        for i, key in enumerate(business.FIELDS):
            field = business.FIELDS[key]
            partial = {'sales_avg_period_days': 14} if key == KEY else {'safety_stock_days': 10}
            self.seed({field: partial}, user=str(i), key=key)
        self.seed({}, user='empty')
        before = self.raw()
        self.activate()
        with self.module() as db:
            self.assertEqual(ui.current_records(db, before), before)
        disk = self.runtime.db_path.read_bytes()
        with patch.object(native, '_connect', side_effect=AssertionError('operational writer')):
            for i, key in enumerate(business.FIELDS):
                saved = self.save(self.payload(key), base=1, user=str(i), key=key)
                self.assertEqual(saved['revision'], 2)
                self.assertEqual(saved['config'][business.FIELDS[key]], before[i]['config'][business.FIELDS[key]])
            empty = self.save(self.payload(), base=1, user='empty')
            self.assertNotIn('forecast', empty['config'])
        self.assertEqual(self.runtime.db_path.read_bytes(), disk)

    def test_explicit_business_receipt_atomic_personal_excluded_and_old_full_digest_replay(self):
        first_body = self.payload()
        first = self.save(first_body, identity='business-settings:first0001')
        second_body = self.payload(forecast=dict(mixed._default(KEY), safety_stock_days=24),
                                   table={'private_search': 'second'})
        second = self.save(second_body, base=1, identity='business-settings:second0001')
        self.assertEqual(second['revision'], 2)
        with patch.object(native, '_connect', side_effect=AssertionError('replay writer')):
            replay = self.save(first_body, identity='business-settings:first0001')
            self.assertEqual(replay['acceptance'], first['acceptance'])
            self.assertEqual(replay['config'], first_body)
            with self.assertRaisesRegex(ValueError, 'identity_conflict'):
                self.save(dict(first_body, table={'changed': True}), identity='business-settings:first0001')
        self.assertEqual(self.load(), {k: v for k, v in second.items() if k != 'acceptance'})
        rows = self.raw()
        self.assertNotIn('table', rows[0]['config'])
        with ui.source_reader(self.runtime) as conn:
            receipts = conn.execute('SELECT before_json,after_json FROM '+business.TABLE+' ORDER BY revision').fetchall()
            self.assertEqual(receipts[0]['before_json'], 'null')
            self.assertNotIn('private_search', str([tuple(row) for row in receipts]))
            self.assertEqual(json.loads(receipts[1]['before_json']), first_body['forecast'])

    def test_first_ui_default_is_receipt_before_on_subsequent_business_command(self):
        self.save(self.payload())
        result = self.save(self.payload(forecast=dict(mixed._default(KEY), safety_stock_days=25)),
                           base=1, identity='business-settings:default0001')
        self.assertEqual(result['revision'], 2)
        with ui.source_reader(self.runtime) as conn:
            self.assertEqual(json.loads(conn.execute('SELECT before_json FROM '+business.TABLE).fetchone()[0]),
                             mixed._default(KEY))

    def test_native_failure_after_stage_keeps_old_pair_and_orphan_does_not_list(self):
        first = self.save(self.payload(), identity='business-settings:stagebase001')
        changed = self.payload(forecast=dict(mixed._default(KEY), safety_stock_days=30), table={'private': 2})
        with patch.object(business, 'save', side_effect=RuntimeError('after-stage-before-commit')):
            with self.assertRaisesRegex(RuntimeError, 'after-stage-before-commit'):
                self.save(changed, base=1, identity='business-settings:stagefail001')
        self.assertEqual(self.load(), {k: v for k, v in first.items() if k != 'acceptance'})
        with self.module() as db:
            self.assertIsNotNone(ui.view(db, 'alice', KEY, 2))
            orphan = mixed._record('orphan', KEY, 1, {'table': {}}, STAMP, 1)
            ui.put_view(db, orphan, 1, 'unreachable')
            db.commit()
        self.assertEqual([r['user_key'] for r in self.runtime.list_sheet_vitrina_user_configs(config_key=KEY)], ['alice'])
        retry = self.save(changed, base=1, identity='business-settings:stagefail001')
        self.assertEqual(retry['revision'], 2)
        self.assertEqual(self.load()['config'], changed)

    def test_real_commit_boundaries_and_connections_close_on_both_sides(self):
        first = self.save(self.payload(), identity='business-settings:commitbase01')
        changed = self.payload(forecast=dict(mixed._default(KEY), safety_stock_days=31))
        real_connect = native._connect
        for failure in ('before', 'after'):
            probes = []
            def connect(path):
                probe = CommitProbe(real_connect(path), failure)
                probes.append(probe)
                return probe
            with patch.object(native, '_connect', side_effect=connect):
                with self.assertRaisesRegex(RuntimeError, 'boundary-'+failure):
                    self.save(changed, base=1, identity='business-settings:commitnext01')
            self.assertTrue(probes)
            self.assertTrue(all(probe.closed for probe in probes))
            self.assertEqual(self.load()['revision'], 1 if failure == 'before' else 2)
        replay = self.save(changed, base=1, identity='business-settings:commitnext01')
        self.assertEqual(replay['revision'], 2)
        with ui.source_reader(self.runtime) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM '+business.TABLE).fetchone()[0], 2)

    def test_ui_CAS_parallel_same_key_one_wins_and_users_are_isolated(self):
        self.save(self.payload())
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda i: self.save(self.payload(table={'private': i}), base=1), [1, 2]))
        self.assertEqual(sorted(r['status'] for r in results), ['conflict', 'ok'])
        self.assertEqual(self.load()['revision'], 2)
        other = self.save(self.payload(table={'private': 'bob'}), user='bob')
        self.assertNotEqual(other['config']['table'], self.load()['config']['table'])
        self.assertEqual(self.load('foreign')['status'], 'missing')

    def test_concurrent_global_identity_conflict_cross_key_never_publishes_loser(self):
        self.save(self.payload(), user='alice')
        self.save(self.payload(), user='bob')
        def submit(user):
            try:
                return self.save(self.payload(), base=1, user=user, identity='business-settings:global0001')
            except ValueError as error:
                return str(error)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, ['alice', 'bob']))
        self.assertEqual(sum(isinstance(r, dict) for r in results), 1)
        self.assertTrue(any('identity_conflict' in str(r) for r in results))
        self.assertEqual(sorted(self.load(user)['revision'] for user in ('alice', 'bob')), [1, 2])

    def test_legacy_pending_receipt_replays_before_CAS_after_migration(self):
        body = self.payload(table={'private': 'legacy'})
        self.seed(body)
        command = business.command('alice', KEY, body, 0,
            'business-settings:legacypending1', 'actor', 'seller', 1)
        with closing(native._connect(self.runtime.db_path)) as conn, conn:
            business.ensure(conn)
            acceptance = business.save(conn, command, revision=1, before={}, after=body,
                                       accepted_at=STAMP, schema_version=1)
        self.activate()
        self.save(self.payload(table={'private': 'newer'}), base=1)
        with patch.object(native, '_connect', side_effect=AssertionError('legacy replay writer')):
            repeated = self.save(body, identity=command['operation_id'])
        self.assertEqual(repeated['config'], body)
        self.assertEqual(repeated['acceptance'], acceptance)
        self.assertEqual(self.load()['revision'], 2)

    def test_module_prepare_failure_cannot_open_domain_writer(self):
        original = self.save(self.payload(), identity='business-settings:preparebase01')
        changed = self.payload(forecast=dict(mixed._default(KEY), safety_stock_days=35))
        real_put = ui.put_view
        def fail(*args):
            real_put(*args)
            raise RuntimeError('module-stage-before-commit')
        with patch.object(ui, 'put_view', side_effect=fail), patch.object(
            native, '_connect', side_effect=AssertionError('writer before module stage')):
            with self.assertRaisesRegex(RuntimeError, 'module-stage-before-commit'):
                self.save(changed, base=1, identity='business-settings:preparefail01')
        self.assertEqual(self.load(), {k: v for k, v in original.items() if k != 'acceptance'})
        with self.module() as db:
            self.assertIsNone(ui.view(db, 'alice', KEY, 2))

    def test_ui_only_save_succeeds_while_operational_writer_holds_transaction(self):
        self.save(self.payload(), identity='business-settings:writerbase001')
        before = self.runtime.db_path.read_bytes()
        with closing(native._connect(self.runtime.db_path)) as warehouse:
            warehouse.execute('BEGIN IMMEDIATE')
            with patch.object(native, '_connect', side_effect=AssertionError('UI operational writer')):
                saved = self.save(self.payload(table={'visible_columns': ['product', 'stock_wb']}), base=1)
                self.assertEqual(saved['revision'], 2)
            warehouse.rollback()
        self.assertEqual(self.runtime.db_path.read_bytes(), before)
        self.assertEqual(self.raw()[0]['revision'], 1)

    def test_source_drift_fails_closed_and_no_business_write_on_stale_CAS(self):
        self.save(self.payload(), identity='business-settings:driftbase001')
        with patch.object(native, '_connect', side_effect=AssertionError('stale writer')):
            conflict = self.save(self.payload(forecast=dict(mixed._default(KEY), safety_stock_days=30)), base=0)
        self.assertEqual(conflict['status'], 'conflict')
        with closing(native._connect(self.runtime.db_path)) as conn, conn:
            conn.execute('UPDATE '+ui.TABLE+' SET updated_at=?', ('2026-12-07T13:00:00Z',))
        with self.assertRaisesRegex(ValueError, 'source_changed'):
            self.load()


if __name__ == '__main__':
    unittest.main()
