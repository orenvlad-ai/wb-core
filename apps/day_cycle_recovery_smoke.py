"""Real SQLite/History receipts and a new cycle owner after an interruption."""
from contextlib import closing
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from apps import day_publication_smoke as fixture
from packages.application.day_cycle_recovery import CycleRecovery
from packages.application.day_publication import READY_FIELDS, status
from packages.application.sheet_vitrina_v1_cycle import CycleReceiptStore

DAY = fixture.DAY
ID = 'a' * 32


class RestartTests(unittest.TestCase):
    def setUp(self):
        f = self.f = fixture.PublicationTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.store = CycleReceiptStore(f.runtime.runtime_dir, lambda: fixture.STAMP)
        self.store.root.mkdir(parents=True, exist_ok=True)
        self.config = SimpleNamespace(candidate_root=f.root, fingerprint=lambda: 'bound')
        self.entry = SimpleNamespace(runtime=f.runtime, now_factory=lambda:f.now,
            day_publication_inputs=lambda c, d, part:f.data[part])
        self.ready = {k:f.versions[k] for k in READY_FIELDS}
        self.previous = dict(cycle_id=ID, history_config_fingerprint='bound',
            business_date='2026-12-14', status='complete', final_versions=f.versions,
            stages=[dict(stage='final_ready',status='complete'), dict(stage='rolling14',status='complete')])
        self.owner = dict(cycle_id='b' * 32, history_config_fingerprint='bound',
            business_date='2026-12-14', status='running', owner_pid=0,
            process_identity='unused', stages=[])

    def restart(self):
        return CycleRecovery(self.entry, self.store, self.owner, self.config)

    def intent(self, part='main', ready='publish-A', history=True):
        service = self.f.service
        body = service.observe(DAY, part, operation_id=ID, planned_at=fixture.STAMP, started_at=fixture.STAMP)
        body = service.intent(body, 'ready', operation_id=ready)
        if history:
            body = service.intent(body, 'history', operation_id=ID, ready=self.ready)
        return body['pending']

    def test_terminal_after_both_publications_before_receipt_projection(self):
        self.intent()
        self.intent(part='finance')
        self.store.write(self.previous)
        with patch.object(CycleRecovery,'deliver',side_effect=AssertionError('duplicate')):
            self.assertEqual(self.restart().run(DAY), dict(main='confirmed', finance='confirmed'))
            result=status(self.entry.runtime, DAY, 'main')
            self.assertTrue(result['confirmed_at'])
            self.assertEqual(self.restart().run(DAY),{})
            self.assertEqual(status(self.entry.runtime, DAY, 'main'),result)

    def test_lost_owner_proof_or_different_version_cannot_retry(self):
        op=self.intent()
        self.assertIsNone(self.restart().readback(op))
        for override in (dict(history_config_fingerprint='other'), dict(business_date='2026-12-15'),
                         dict(final_versions=dict(self.f.versions,publication_operation_id='other'))):
            self.store.write({**self.previous, **override})
            self.assertIsNone(self.restart().readback(op))
            self.assertIn('pending',status(self.entry.runtime,DAY,'main'))

    def test_ready_crash_after_commit_requests_only_history(self):
        op=self.intent(history=False)
        self.previous.update(status='failed',final_versions={})
        self.previous['stages'][1]['status']='pending'
        self.store.write(self.previous)
        run=self.restart()
        probe=run.readback(op)
        self.assertTrue(probe['history_not_started'])
        self.assertEqual(probe['versions'],self.ready)
        previous=status(self.entry.runtime,DAY,'main')
        body=run.service._resolve(previous,run.readback)
        self.assertEqual(body['reason'],'history_not_started')
        self.assertEqual(body['absent']['target'],'history')
        self.assertIsNone(self.restart().readback(op))

    def test_superseded_result_never_confirms(self):
        self.intent()
        self.store.write(self.previous)
        self.f.publish(fixture.sample(),'different')
        with patch.object(CycleRecovery,'deliver',side_effect=AssertionError('duplicate')):
            self.restart().run(DAY)
        self.assertNotIn('confirmed_at',status(self.entry.runtime,DAY,'main'))

    def test_inflight_is_not_a_negative_ack(self):
        op=self.intent(history=False)
        self.previous.update(status='failed',final_versions={})
        self.store.write(self.previous)
        with closing(sqlite3.connect(self.f.runtime.db_path)) as c, c:
            c.execute("UPDATE sheet_vitrina_v1_ready_publications SET state='prepared' WHERE operation_id='publish-A'")
        self.assertIsNone(self.restart().readback(op))

    def test_no_effect_requires_terminal_same_destination(self):
        op=self.intent(ready='not-written',history=False)
        self.previous.update(status='failed',final_versions={})
        self.store.write(self.previous)
        self.assertEqual(self.restart().readback(op)['outcome'],'absent')
        self.f.publish(fixture.sample(),'advanced')
        self.assertIsNone(self.restart().readback(op))


if __name__ == '__main__':
    unittest.main()
