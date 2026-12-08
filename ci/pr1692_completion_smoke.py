"""Regression coverage for the one release that requires both worker readbacks."""
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ci import post_merge_release_recovery as r
from ci import pr1692_completion as p


class Completion(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.client = object()
        self.target = SimpleNamespace(target_id='wb_core_eu_hosted_runtime_active', target_dir='/fixture/app',
            ssh_destination='fixture', environment_file='/fixture/env', runtime_env={'REGISTRY_UPLOAD_RUNTIME_DIR': '/fixture/state'})
        self.complete = False
        self.owner = 'mutation_started'
        self.cas_effect = self.finish_effect = True
        self.lose_cas = self.lose_finish = False
        self.worker_failure = ''
        self.events = []
        self.comments = {}
        self.before = dict(runtime_sha=p.MERGE, metadata=dict(commit=p.MERGE, deployment_complete=False),
                           metadata_sha256='a'*64, main_pid=28, finance_pilot={'write_mode': 'fixture'})
        self.source = {**p.PROFILE, 'original_receipt_sha256':p.ORIGINAL_RECEIPT, 'gate_plan_sha256':p.GATE_PLAN}
        self.evidence = dict(original_receipt=p.PROFILE, original_receipt_sha256=p.ORIGINAL_RECEIPT,
                             gate_plan={'plan_sha256':p.GATE_PLAN}, failure={'job_log_sha256':p.JOB_LOG})
        self.op = r.recovery_operation_id(p.RUN, p.PROFILE)
        self.preview = dict(schema=r.RECOVERY_SCHEMA, release_run_id=p.RUN, operation_id=self.op,
            source=self.source, runner=dict(trusted_main_sha='trusted'), target={key:getattr(self.target,key)
            for key in ('target_id','target_dir','ssh_destination')}, prestate=self.before,
            failure=self.evidence['failure'], stages=['original-tail'], forbidden_stages=['restart'], worker_readbacks=[])
        self.fp=self.preview['preview_fingerprint']=r.preview_fingerprint(self.preview)
        self.replace(r, 'collect_evidence', return_value=self.evidence)
        self.replace(r, 'prove_repo_only_descendant', return_value=self.preview['runner'])
        self.replace(r, '_matching_comments', side_effect=lambda client,pr,key: deepcopy(self.comments.get(key,[])))
        self.replace(r, '_publish_once', side_effect=lambda client,pr,key,payload: self.comments.setdefault(key,[]).append(deepcopy(payload)))
        self.replace(r, 'build_preview', side_effect=self.build_preview)
        self.replace(r, 'build_stage_commands', return_value={key:key for key in
            ('root_storage_readback','status','auth','completion','completion_input')})
        self.replace(r, '_must_succeed', side_effect=lambda name, cmd:self.events.append(name))
        self.replace(r, '_protect_deploy_command', side_effect=lambda target, source, command: command)
        self.replace(r, '_run_stage', side_effect=self.stage)
        self.replace(r, '_finish_deploy_protection', side_effect=self.finish)
        self.replace(r, 'collect_prestate', side_effect=self.state)
        self.replace(p, 'check_owner', side_effect=self.check_owner)
        self.replace(r.release, 'runtime_readback', side_effect=lambda target,merge:self.events.append('runtime-readback'))

    def replace(self, obj, name, **kwargs):
        return self.stack.enter_context(patch.object(obj,name,**kwargs))

    def build_preview(self,*args):
        if self.complete: raise AssertionError('incomplete preview constructed after CAS')
        self.check_owner(self.target,['mutation_started'])
        p.probes(self.target,'before_complete',guard=True)
        return self.preview

    def check_owner(self,target,phases):
        self.assertIn(self.owner,phases)
        return self.owner

    def stage(self,command,**kwargs):
        if command == 'completion':
            self.events.append('CAS')
            self.assertIn('execution_mode(runtime)',kwargs['input_text'])
            self.assertEqual(self.comments[r._claim_marker(self.op)],[p.claim_record(self.preview)])
            self.complete = self.cas_effect
            if self.lose_cas: raise subprocess.TimeoutExpired('fixture',3)
            return SimpleNamespace(returncode=0)
        shell=command[-1]
        phase='after_complete' if 'after_complete' in shell else 'before_complete'
        self.assertEqual(self.complete,phase=='after_complete')
        self.assertIn(p.MERGE,shell)
        if 'apps/secondary_worker_deploy.py' in shell:
            self.assertIn(p.OWNER,shell)
            self.events.append('secondary-'+phase)
            value=dict.fromkeys(('wb-core-feedbacks-complaints-worker.service','wb-core-search-cluster-cleaner.service'),'inactive')
        else:
            self.events.append('cleaner-'+phase)
            value=dict(ok=True,sha=p.MERGE,phase=phase,listener='auth_protected',settings_source='operational',
                       worker='maintenance' if self.complete else 'armed')
        if self.events[-1]==self.worker_failure:value={}
        return SimpleNamespace(returncode=0,stdout=json.dumps(value))

    def finish(self,target,profile):
        self.events.append('finish')
        self.assertTrue(self.complete)
        self.assertIn('runtime-readback',self.events)
        self.assertIn(r._phase_marker(self.op,'original-owner-finish'),self.comments)
        if self.finish_effect:self.owner='complete'
        if self.lose_finish:raise r.RecoveryError('fixture-response-lost')

    def state(self,target,merge,require_incomplete):
        self.assertFalse(require_incomplete)
        if not self.complete:raise r.RecoveryError('target-marker-not-complete')
        meta=dict(self.before['metadata'], deployment_complete=True)
        sha=r.digest((json.dumps(meta,sort_keys=True,separators=(',',':'))+'\n').encode())
        return dict(self.before,metadata=meta,metadata_sha256=sha)

    def apply(self):
        return r.apply_recovery(self.client,self.preview,self.fp,self.target)

    def reread(self):
        return r.existing_recovery_readback(self.client,p.RUN,self.fp,self.target)

    def test_ambiguous_writes_confirmed_once_and_terminal_readback_checks_both_workers(self):
        self.lose_cas=self.lose_finish=True
        self.assertEqual(self.apply()['state'],'complete')
        order=['cleaner-before_complete','secondary-before_complete','CAS','cleaner-after_complete',
               'secondary-after_complete','runtime-readback','finish']
        self.assertEqual(self.events[-7:],order)
        self.assertEqual(self.reread()['state'],'complete')
        self.assertEqual(self.events[-3:],order[3:6])
        self.worker_failure='secondary-after_complete'
        self.assertEqual(self.reread()['state'],'ambiguous')
        self.assertEqual((self.events.count('CAS'),self.events.count('finish')),(1,1))

    def test_claim_with_incomplete_marker_never_resends(self):
        self.lose_cas=True
        self.cas_effect=False
        self.assertEqual(self.apply()['state'],'ambiguous')
        self.assertEqual(self.reread()['state'],'ambiguous')
        self.assertEqual((self.events.count('CAS'),self.events.count('finish')),(1,0))

    def test_finish_intent_never_resends(self):
        self.lose_finish=True
        self.finish_effect=False
        self.assertEqual(self.apply()['state'],'ambiguous')
        self.assertEqual(self.reread()['state'],'ambiguous')
        self.assertEqual((self.events.count('CAS'),self.events.count('finish')),(1,1))

    def test_bad_postcomplete_proof_blocks_finish_then_fresh_read_can_finish(self):
        self.worker_failure='cleaner-after_complete'
        self.assertEqual(self.apply()['state'],'ambiguous')
        self.assertNotIn('finish',self.events)
        self.worker_failure=''
        self.assertEqual(self.reread()['state'],'complete')
        self.assertEqual((self.events.count('CAS'),self.events.count('finish')),(1,1))

    def test_secondary_before_complete_refuses_without_claim_or_cas(self):
        self.worker_failure='secondary-before_complete'
        with self.assertRaises(r.RecoveryError):self.apply()
        self.assertFalse(self.comments)
        self.assertNotIn('CAS',self.events)

    def test_real_legacy_owner_registry_refuses_a_partial_complaints_or_cleaner_switch(self):
        from apps.search_cluster_cleaner_write_fixture import fixture
        from packages.application.feedback_complaints_dispatch import MODE_FILENAME
        from packages.application.search_cluster_cleaner_store import CleanerStore
        with fixture() as f, TemporaryDirectory() as directory:
            runtime = f.store.registry.runtime_dir
            target = SimpleNamespace(target_dir=str(r.ROOT),runtime_env={'REGISTRY_UPLOAD_RUNTIME_DIR':str(runtime)})
            original = p.legacy_owners_source(target)
            with patch('packages.application.search_cluster_cleaner_web.stage_e_config_path',
                       return_value=Path(directory)/'stage-e-config.json'):
                exec(original,{})
                complaints = runtime/MODE_FILENAME
                for mode in ('shadow','paused','draining','isolated'):
                    complaints.write_text(json.dumps(dict(mode=mode)))
                    with self.assertRaises(SystemExit):exec(original,{})
                complaints.write_text(json.dumps(dict(mode='legacy')))
                manifest=CleanerStore(f.store.registry).manifest_path
                manifest.write_text(json.dumps(dict(version=1,state='cutover',path='dedicated.sqlite3')))
                with self.assertRaises(SystemExit):exec(original,{})

    def test_complete_metadata_and_process_are_bound_to_reviewed_prestate(self):
        self.assertEqual(self.apply()['state'],'complete')
        current=self.state(self.target,p.MERGE,False)
        for change in [dict(metadata_sha256='different'),dict(main_pid=99),
                       dict(metadata=dict(current['metadata'],deployed_at='different'))]:
            with patch.object(r,'collect_prestate',return_value=dict(current,**change)):
                self.assertEqual(self.reread()['state'],'ambiguous')
        self.assertEqual((self.events.count('CAS'),self.events.count('finish')),(1,1))

    def test_claim_fingerprint_and_job_drift_fail_closed(self):
        with self.assertRaises(r.RecoveryError):r.apply_recovery(self.client,self.preview,'different',self.target)
        with self.assertRaises(r.RecoveryError):p.prove_job(b'different-job',p.PROFILE['gate_run_id'],'One-shot deployed release')
        self.assertFalse(self.comments)
        self.assertFalse(self.events)


def run_tests():
    result=unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromTestCase(Completion))
    if not result.wasSuccessful():raise AssertionError('PR1692 completion regressions failed')


if __name__=='__main__':
    unittest.main()
