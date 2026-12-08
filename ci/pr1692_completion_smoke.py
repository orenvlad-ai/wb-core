"""Read-only completion of a terminal release, including its sole receipt write."""
from contextlib import ExitStack
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ci import post_merge_release_recovery as r
from ci import pr1692_completion as p


class Completion(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.target = SimpleNamespace(target_id='wb_core_eu_hosted_runtime_active', target_dir='/fixture/app',
            ssh_destination='fixture', environment_file='/fixture/env', systemd_unit_directory='/fixture/units',
            runtime_env={'REGISTRY_UPLOAD_RUNTIME_DIR':'/fixture/state'})
        self.operation = r.recovery_operation_id(p.RUN,p.PROFILE)
        self.before = dict(metadata=dict(commit=p.MERGE,deployment_complete=False),metadata_sha256='old',
                           main_pid=42,finance_pilot=dict(write_mode='write_enabled'))
        after = dict(self.before['metadata'],deployment_complete=True)
        self.final = dict(self.before,metadata=after,metadata_sha256=r.digest((json.dumps(
            after,sort_keys=True,separators=(',',':'))+'\n').encode()))
        self.prior = dict(trusted_main_sha=p.PRIOR_RUNNER, target_merge_sha=p.MERGE, intervening_release_kind='repo_only',
            intervening_commits=[dict(commit=p.PRIOR_RUNNER,parent=p.MERGE)])
        self.current=dict(self.prior,trusted_main_sha='new-main',intervening_commits=[*self.prior['intervening_commits'],dict(commit='new-main')])
        source=dict(original_receipt_sha256=p.ORIGINAL_RECEIPT,gate_plan_sha256=p.GATE_PLAN)
        self.preview = dict(schema=r.RECOVERY_SCHEMA,mode='preview',state='reviewable',release_run_id=p.RUN,
            operation_id=self.operation,source=source,prestate=self.before,failure=dict(job_log_sha256=p.JOB_LOG),
            runner=self.prior,stages=['original-tail'],forbidden_stages=['restart'],worker_readbacks=[],
            target={key:getattr(self.target,key) for key in ('target_id','target_dir','ssh_destination')})
        fp=r.preview_fingerprint(self.preview)
        self.preview['preview_fingerprint']=fp
        self.replace(p,'FINGERPRINT',new=fp)
        self.failed=dict(schema=r.RECOVERY_SCHEMA,state='ambiguous',operation_id=self.operation,source=source,
                         preview_fingerprint=fp,reason='remote-readback-failed-1')
        self.replace(r,'collect_evidence',return_value=dict(original_receipt=p.PROFILE, original_receipt_sha256=p.ORIGINAL_RECEIPT,
            gate_plan=dict(plan_sha256=p.GATE_PLAN),failure=self.preview['failure']))
        self.replace(p,'artifact',side_effect=lambda client,profile:self.preview if profile==p.PREVIEW_RUN else self.failed)
        self.replace(r,'prove_repo_only_descendant',side_effect=lambda *args:self.current)
        self.replace(r,'_git',return_value=SimpleNamespace(returncode=0))
        self.replace(r,'collect_prestate',side_effect=lambda *a,**kw:self.final)
        self.held=self.replace(p,'terminal_owner',return_value=dict(fingerprint=p.HELD_PLAN))
        self.workers=self.replace(p,'post_workers',return_value=[{'stage':'two-workers'}])
        self.login=self.replace(r.release,'runtime_readback',return_value=None)
        self.comments=[]
        self.posts=[]
        self.add_comment(7532317942,f'<!-- {r.release.RECEIPT_MARKER} operation={p.OWNER} -->',p.PROFILE)
        self.add_comment(7532797249,r._claim_marker(self.operation),p.claim_record(self.preview))
        self.add_comment(7532811649,r._phase_marker(self.operation,'original-owner-finish'),
            dict(state='before',operation_id=self.operation,preview_fingerprint=fp,owner=p.OWNER,metadata_sha256=self.final['metadata_sha256']))
        self.client=SimpleNamespace(get=self.get,post=self.post)
        self.lose_post=False

    def replace(self,obj,name,**kwargs):
        return self.stack.enter_context(patch.object(obj,name,**kwargs))

    def add_comment(self,ident,marker,value):
        self.comments.append(dict(id=ident,body=marker+'\n```json\n'+json.dumps(value)+'\n```',
            user=dict(id=41898282,login='github-actions[bot]'),performed_via_github_app=dict(slug='github-actions'),
            issue_url=f'https://api.github.com/repos/{r.REPOSITORY}/issues/{p.PR}'))

    def get(self,path):
        if path.startswith('/issues/comments/'):
            return next((x for x in self.comments if x['id']==int(path.split('/')[-1])),{})
        self.assertEqual(path,f'/issues/{p.PR}/comments?per_page=100&page=1')
        return deepcopy(self.comments)

    def post(self,path,value):
        self.assertEqual(path,f'/issues/{p.PR}/comments')
        marker=r._receipt_marker(self.operation)
        self.assertTrue(value['body'].startswith(marker+'\n'))
        self.posts.append(path)
        self.add_comment(1001,marker,r._comment_payload(value['body'],marker))
        if self.lose_post:raise OSError('simulated lost publication response')

    def apply(self):
        return r.existing_recovery_readback(self.client,p.RUN,p.FINGERPRINT,self.target)

    def test_public_preview_apply_and_lost_post_publish_once(self):
        self.assertEqual(r.build_preview(self.client,p.RUN,self.target)['state'],'reviewable')
        self.assertFalse(self.posts)
        self.lose_post=True
        result=self.apply()
        self.assertEqual(result['state'],'complete')
        self.assertEqual(self.apply(),result)
        self.assertEqual(len(self.posts),1)
        self.assertEqual(self.login.call_count,3)
        self.assertEqual(self.held.call_count,6)
        self.assertEqual(self.workers.call_count,3)

    def test_missing_or_duplicate_or_foreign_claim_fails_before_any_publication(self):
        for ordinal in (0,1,2):
            with self.subTest(ordinal=ordinal),patch.object(self,'comments',[x for i,x in enumerate(self.comments) if i!=ordinal]):
                with self.assertRaises(r.RecoveryError):self.apply()
        with patch.object(self,'comments',self.comments+[self.comments[1]]):
            with self.assertRaises(r.RecoveryError):self.apply()
        self.comments[1]['user']['id']=1
        with self.assertRaises(r.RecoveryError):self.apply()
        self.assertFalse(self.posts)

    def test_unproven_terminal_preconditions_and_wrong_fingerprint_do_not_publish(self):
        with self.assertRaises(r.RecoveryError):r.apply_recovery(self.client,self.preview,'wrong',self.target)
        with patch.dict(self.final,main_pid=999):
            with self.assertRaises(r.RecoveryError):self.apply()
        with patch.dict(self.final,metadata=self.before['metadata']):
            with self.assertRaises(r.RecoveryError):self.apply()
        for target,name in ((p,'terminal_owner'),(p,'post_workers'),(r.release,'runtime_readback')):
            with patch.object(target,name,side_effect=r.RecoveryError('failed')):
                with self.assertRaises(r.RecoveryError):self.apply()
        with patch.dict(self.current,intervening_commits=[]):
            with self.assertRaises(r.RecoveryError):self.apply()
        with patch.dict(self.failed,reason='some-other-failure'):
            with self.assertRaises(r.RecoveryError):self.apply()
        self.assertFalse(self.posts)


class NativeProof(unittest.TestCase):
    def test_complaints_only_preview_is_read_only_and_refuses_foreign_delta(self):
        from apps.business_data_formula_resume_smoke import ComplaintsResumeTests
        from packages.application import business_data_deploy_protection as deploy
        from packages.application import business_data_formula_resume as formula
        from packages.application import business_data_maintenance_pause as pause
        fixture=ComplaintsResumeTests('test_new_window_restore_and_retry')
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.install_complaints()
        plan=fixture.prepare()
        reader=lambda:pause.readback(fixture.runtime,**fixture.options)
        units={unit:dict(configuration=pause._unit_fingerprint(value),enabled=value['is_enabled'],active=value['is_active'])
               for unit,value in reader()['units'].items()}
        real=formula.preview
        before=pause.load_state(fixture.runtime)
        calls=list(fixture.systemd.calls)
        with patch.multiple(p,MERGE=plan['expected_sha'],OWNER=plan['operation_id'],BASELINE=plan['baseline_fingerprint'],
                            HELD_PLAN=plan['fingerprint'],WINDOW=plan['window_id']), \
                patch.object(deploy,'_clients',return_value=(fixture.systemd,reader,fixture.options['activity_reader'])), \
                patch.object(formula,'preview',wraps=lambda *a,**kw:real(*a,**kw,proc_root=fixture.options['proc_root'])):
            proof=p.read_held_plan(fixture.runtime,fixture.app,Path('/fixture/env'),fixture.units,pause.fingerprint(units))
            self.assertEqual(proof['delta']['formula_delta'],None)
            self.assertEqual(proof['fingerprint'],plan['fingerprint'])
            with self.assertRaises(RuntimeError):
                p.read_held_plan(fixture.runtime,fixture.app,Path('/fixture/env'),fixture.units,'wrong-units')
            with patch.object(deploy,'load',return_value=dict(plan['authority']['owner'],phase='mutation_started')):
                with self.assertRaises(RuntimeError):
                    p.read_held_plan(fixture.runtime,fixture.app,Path('/fixture/env'),fixture.units,pause.fingerprint(units))
        self.assertEqual(pause.load_state(fixture.runtime),before)
        self.assertEqual(fixture.systemd.calls,calls)

    def test_worker_contract_rejects_other_owner_and_active_unit(self):
        target=SimpleNamespace(target_dir='/test/app',ssh_destination='fixture',runtime_env={'REGISTRY_UPLOAD_RUNTIME_DIR':'/test/state'})
        cleaner=dict(ok=True,sha=p.MERGE,phase='after_complete',listener='auth_protected',settings_source='operational',worker='maintenance')
        units=dict.fromkeys(('wb-core-feedbacks-complaints-worker.service','wb-core-search-cluster-cleaner.service'),'inactive')
        for rows,valid in (([cleaner,units],True),([dict(cleaner,worker='ready'),units],False),
                           ([dict(cleaner,settings_source='dedicated'),units],False),([cleaner,{}],False)):
            with patch.object(r,'_run_stage',side_effect=[SimpleNamespace(returncode=0,stdout=json.dumps(v)) for v in rows]) as run:
                if valid:
                    self.assertEqual(len(p.post_workers(target)),2)
                    self.assertIn('--operation '+p.OWNER,run.call_args_list[1].args[0][-1])
                else:
                    with self.assertRaises(r.RecoveryError):p.post_workers(target)

    def test_archive_exact_run_zip_and_content(self):
        run,conclusion,ident,_=p.PREVIEW_RUN
        buffer=io.BytesIO()
        with zipfile.ZipFile(buffer,'w') as z:z.writestr('recovery-receipt.json','{"state":"reviewable"}')
        blob=buffer.getvalue(); sha=r.digest(blob)
        values={f'/actions/runs/{run}':dict(id=run,head_sha=p.PRIOR_RUNNER,head_branch='main',event='workflow_dispatch',
            run_attempt=1,path='.github/workflows/release-recovery.yml',status='completed',conclusion=conclusion,
            repository=dict(full_name=r.REPOSITORY),head_repository=dict(full_name=r.REPOSITORY)),
            f'/actions/runs/{run}/artifacts?per_page=100':dict(artifacts=[dict(id=ident,
            name=f'release-recovery-{p.RUN}-{run}',workflow_run=dict(id=run),expired=False,digest='sha256:'+sha)])}
        client=SimpleNamespace(get=values.__getitem__,request=lambda *a,**kw:blob)
        profile=(run,conclusion,ident,sha)
        self.assertEqual(p.artifact(client,profile),{'state':'reviewable'})
        with patch.object(client,'request',return_value=b'different'):
            with self.assertRaises(r.RecoveryError):p.artifact(client,profile)
        values[f'/actions/runs/{run}']['run_attempt']=2
        with self.assertRaises(r.RecoveryError):p.artifact(client,profile)


def run_tests():
    suite=unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(cls) for cls in (Completion,NativeProof))
    if not unittest.TextTestRunner().run(suite).wasSuccessful():raise AssertionError('PR1692 terminal receipt regressions failed')


if __name__=='__main__':
    unittest.main()
