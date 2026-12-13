#!/usr/bin/env python3
"""The settings GET keeps all owner checks while reading heavy status once."""

from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.wb_autoanswers_runtime_test import MutableClock, feedback
from apps.wb_autoanswers_lifecycle_test import FakeSystemd
from apps.wb_autoanswers_http_ui_test import FakeAutoanswersLifecycle
from packages.application import registry_upload_http_entrypoint as entrypoint
from packages.application.wb_autoanswers_lifecycle import AutoanswersLifecycle
from packages.application.wb_autoanswers_runtime import AutoanswersRepository, autoanswers_settings_revision


class SettingsReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.clock = MutableClock()
        self.repo = AutoanswersRepository(runtime_dir=self.root, now_factory=self.clock,
                                          env={'WB_AUTOANSWERS_FORCE_OFF':'false'})
        self.repo.update_settings(master_enabled=True, mode='manual', actor_id='fixture')
        self.repo.upsert_feedback(feedback('paid'), source_stream='backfill', run_kind='backfill')
        self.job = self.repo.enqueue_manual_processing('paid', content_version=1, actor_id='fixture')
        self.repo.claim_processing_job(worker_id='fixture')
        self.repo.settle_budget(self.job['processing_key'], actual_cost_usd='0.04')
        self.app = entrypoint.RegistryUploadHttpEntrypoint(
            self.root, autoanswers_repository=self.repo, now_factory=self.clock)
        (self.root/'.auto-updates-policy.json').write_text(json.dumps({'master_desired':True,'revision':1}))
        self.systemd = FakeSystemd()
        self.lifecycle = AutoanswersLifecycle(runtime_dir=self.root, repository=self.repo,
                                             systemd=self.systemd, now_factory=self.clock)
        self.lifecycle.reconcile(suspended_by_master=False, actor='fixture', reason='local test')
        self.repo.record_scheduler_tick(errors=[])
        self.app.autoanswers_lifecycle = self.lifecycle

    def old_get(self):
        # Previous GET shape: the lifecycle independently repeats all three
        # complete owner reads after the same values were included in the UI.
        settings = self.repo.settings()
        return {
            'contract_name':'sheet_vitrina_v1_feedback_autoanswers_settings',
            'contract_version':entrypoint.AUTOANSWERS_CONTRACT_VERSION,
            'settings':asdict(settings),
            'settings_revision':autoanswers_settings_revision(settings),
            'limits_contract':entrypoint.autoanswers_operator_limits_contract(),
            'budget':self.repo.budget_status(),
            'selector_state':settings.mode if settings.master_enabled else 'off',
            'runtime':self.repo.operational_status(),
            'reconciliation':self.repo.reconciliation_status(),
            'lifecycle':self.app._autoanswers_lifecycle_readback(),
        }

    def test_complete_payload_equal_heavy_reads_halved_and_no_writes(self):
        before = hashlib.sha256(self.repo.db_path.read_bytes()).hexdigest()
        original = {name:getattr(self.repo,name) for name in ('operational_status','budget_status','reconciliation_status')}
        with patch.object(self.repo,'operational_status',wraps=original['operational_status']) as operational, \
             patch.object(self.repo,'budget_status',wraps=original['budget_status']) as budget, \
             patch.object(self.repo,'reconciliation_status',wraps=original['reconciliation_status']) as reconciliation, \
             patch.object(self.systemd,'unit_state',wraps=self.systemd.unit_state) as components:
            started=time.perf_counter(); expected=self.old_get(); old_seconds=time.perf_counter()-started
            self.assertEqual([operational.call_count,budget.call_count,reconciliation.call_count,components.call_count],[2,4,2,4])
            operational.reset_mock();budget.reset_mock();reconciliation.reset_mock();components.reset_mock()
            started=time.perf_counter(); actual=self.app.handle_sheet_feedbacks_autoanswers_settings_request(); new_seconds=time.perf_counter()-started
            self.assertEqual([operational.call_count,budget.call_count,reconciliation.call_count,components.call_count],[1,2,1,4])
        self.assertEqual(actual,expected)
        self.assertGreater(actual['budget']['daily_actual_usd'],0)
        self.assertEqual(actual['budget'],actual['lifecycle']['budget'])
        self.assertEqual(before,hashlib.sha256(self.repo.db_path.read_bytes()).hexdigest())
        print(f'autoanswers-settings operational reads 2→1, budget reads 4→2; local old={old_seconds:.4f}s new={new_seconds:.4f}s')

    def test_budget_unknown_hold_and_caps_are_not_bypassed(self):
        base=self.repo.budget_status()
        for state in ('confirmed','unknown','conservative_unverified'):
            with self.subTest(state=state):
                observed={**base,'budget_state':state,'hard_cap_reached':True,
                          'hourly_uncertainty_hold_usd':0.3,'available_hourly_usd':0,
                          'unresolved_uncertainty_count':int(state=='unknown')}
                with patch.object(self.repo,'budget_status',return_value=observed):
                    expected=self.old_get()
                    actual=self.app.handle_sheet_feedbacks_autoanswers_settings_request()
                self.assertEqual(actual,expected)
                self.assertEqual(actual['lifecycle']['budget'],observed)
                if state=='unknown':
                    self.assertEqual(actual['lifecycle']['stop_reason'],'budget_state_unknown')
                    self.assertFalse(actual['lifecycle']['actual'])

    def test_fresh_writes_and_master_policy_are_visible_on_next_get(self):
        first=self.app.handle_sheet_feedbacks_autoanswers_settings_request()
        self.clock.advance(1)
        self.repo.update_settings(daily_cap_usd=8,actor_id='fixture')
        (self.root/'.auto-updates-policy.json').write_text(json.dumps({'master_desired':False,'revision':2}))
        second=self.app.handle_sheet_feedbacks_autoanswers_settings_request()
        self.assertNotEqual(first['settings_revision'],second['settings_revision'])
        self.assertEqual(second,self.old_get())
        self.assertEqual(second['budget']['daily_cap_usd'],8)
        self.assertTrue(second['lifecycle']['suspended_by_master'])
        self.assertEqual(second['lifecycle']['master_policy']['revision'],2)

    def test_non_get_lifecycle_status_retains_fresh_owner_checks(self):
        with patch.object(self.repo,'operational_status',wraps=self.repo.operational_status) as operational, \
             patch.object(self.repo,'budget_status',wraps=self.repo.budget_status) as budget, \
             patch.object(self.repo,'reconciliation_status',wraps=self.repo.reconciliation_status) as reconciliation:
            self.app._autoanswers_lifecycle_readback()
            self.assertEqual([operational.call_count,budget.call_count,reconciliation.call_count],[1,2,1])

    def test_injected_or_foreign_controller_keeps_its_original_api_and_owner(self):
        self.app.autoanswers_lifecycle=FakeAutoanswersLifecycle(self.repo)
        self.assertEqual(self.app.handle_sheet_feedbacks_autoanswers_settings_request(),self.old_get())
        foreign=AutoanswersRepository(runtime_dir=self.root/'other-owner',now_factory=self.clock,env={})
        self.app.autoanswers_lifecycle=AutoanswersLifecycle(runtime_dir=self.root/'other-owner',repository=foreign,
                                                          systemd=FakeSystemd(),now_factory=self.clock)
        actual=self.app.handle_sheet_feedbacks_autoanswers_settings_request()
        self.assertEqual(actual,self.old_get())
        self.assertEqual(actual['lifecycle']['business_mode'],'off')


if __name__=='__main__':
    unittest.main()
