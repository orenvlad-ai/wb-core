import copy
import importlib.util
import inspect
import json
import os
from pathlib import Path
from contextlib import nullcontext
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('activation_candidate',ROOT/'ci/pr1711_activation_recovery.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

class TailTests(unittest.TestCase):
    def setup_tail(self, fail=None, same_pid=False, context_fail=None):
        target=SimpleNamespace(target_id='wb_core_eu_hosted_runtime_active', target_dir='/opt/wb-core-runtime/app',
            environment_file='/opt/wb-ai/.env',runtime_env={'REGISTRY_UPLOAD_RUNTIME_DIR':'/opt/wb-core-runtime/state'},
            service_name='wb-core-registry-http.service',restart_command='systemctl restart wb-core-registry-http.service',
            ssh_destination='host',loopback_base_url='http://127.0.0.1:1',public_base_url='https://example.invalid')
        source=dict(pull_request=1711,gate_run_id=m.TAIL_GATE,merge_sha=m.TAIL_MERGE,operation_id=m.TAIL_OWNER)
        owner=dict(operation_id=m.TAIL_OWNER,expected_sha=m.TAIL_MERGE,phase='mutation_started')
        before=dict(metadata={'commit':m.TAIL_MERGE,'deployment_complete':False,'deployed_at':'unchanged'},
                    metadata_sha256='a'*64,main_pid=100,pilot_pid=200,finance_pilot={'write_mode':'isolated'})
        restarted=dict(before,main_pid=100 if same_pid else 101)
        final=copy.deepcopy(restarted);final['metadata']['deployment_complete']=True;final['metadata_sha256']='b'*64
        states=[before,restarted,restarted,final]
        self.events=[];self.pids=[];self.claims=[]
        def command(phase): return ['ssh','host',phase]
        def builder(target,merge,metadata,pid,**kw):
            self.pids.append(pid)
            return dict(auth=command('auth'),status=command('status'),activation=command('activation'),
                activation_readback=command('activation-readback'),completion=command('completion'),completion_input='cas')
        def run(argv,**kw):
            phase=argv[-1];self.events.append(phase)
            return SimpleNamespace(returncode=255 if fail and fail in phase else 0,stdout='{}')
        def must(name,argv,**kw):self.events.append(name);return {'stage':name}
        def once(phase,action):
            if phase in self.claims:raise RuntimeError('duplicate')
            self.claims.append(phase);return action()
        def verify(phase):
            if context_fail==phase:raise RuntimeError('context drift')
        def shell(target,text):
            return command('registry-http-restart' if 'systemctl restart' in text else text)
        patches=[patch.object(m.r,'collect_existing_started_owner',return_value={'owner':owner,'quiet':True}),
            patch.object(m.r,'collect_prestate',side_effect=states),patch.object(m.r,'build_stage_commands',side_effect=builder),
            patch.object(m.r,'_protect_deploy_command',side_effect=lambda t,s,c:c),
            patch.object(m.r,'_run_stage',side_effect=run),patch.object(m.r,'_must_succeed',side_effect=must),
            patch.object(m.r,'_bounded_status_readback',side_effect=lambda x:must('status',x)),
            patch.object(m.r,'collect_completed_activation',return_value={'status':'skipped_maintenance','reason':'skipped_maintenance'}),
            patch.object(m.r,'_finish_deploy_protection',side_effect=lambda *a:must('owner-finish',[])),
            patch.object(m,'external_runtime_readback',side_effect=lambda *a:must('external-readback',[])),
            patch.object(m,'_tail_secondary_pristine',return_value={}),
            patch.object(m,'wait_registry_after_restart',side_effect=lambda *a:must('registry-ready-readback',[])),
            patch.object(m.hosted,'_remote_shell_command',side_effect=shell),
            patch.object(m.hosted,'_build_managed_systemd_commands',return_value={k:command(k) for k in ('install','daemon_reload','reconcile','preflight')}),
            patch.object(m.hosted,'_build_root_storage_policy_commands',return_value={k:command(k) for k in ('status','status_artifact_readback')}),
            patch.object(m.hosted,'_build_nginx_public_routes_command',return_value=command('nginx'))]
        for item in patches:item.start();self.addCleanup(item.stop)
        return lambda:m.pr1711_tail_after_prepare(target=target,target_document=vars(target),source=source,
            original_owner=owner,secondary_baseline_sha256='x',once=once,verify_context=verify)
    def test_full_tail_pid_and_order(self):
        result=self.setup_tail()()
        self.assertEqual(result['state'],'complete');self.assertEqual(self.pids,[100,101])
        self.assertEqual(self.claims,list(m.PHASES))
        self.assertLess(self.events.index('registry-http-restart'),self.events.index('registry-ready-readback'))
        self.assertLess(self.events.index('registry-ready-readback'),self.events.index('reconcile'))
        self.assertLess(self.events.index('cleaner-before-complete'),self.events.index('completion'))
        self.assertLess(self.events.index('completion'),self.events.index('cleaner-after-complete'))
        self.assertLess(self.events.index('secondary-after-complete'),self.events.index('external-readback'))
        self.assertLess(self.events.index('external-readback'),self.events.index('owner-finish'))
        self.assertFalse(result['maintenance_resumed'])
    def test_restart_unknown_stops_before_secondary_and_cas(self):
        execute=self.setup_tail(fail='registry-http-restart')
        with self.assertRaises(m.r.RecoveryError):execute()
        self.assertNotIn('secondary-worker-update',self.claims)
        self.assertNotIn('completion',self.events)
        self.assertNotIn('owner-finish',self.events)
    def test_pid_unchanged_blocks_cas(self):
        execute=self.setup_tail(same_pid=True)
        with self.assertRaises(m.r.RecoveryError):execute()
        self.assertNotIn('metadata-completion',self.claims)
    def test_context_drift_never_claims_restart(self):
        execute=self.setup_tail(context_fail='registry-http-restart')
        with self.assertRaises(RuntimeError):execute()
        self.assertNotIn('registry-http-restart',self.claims)
    def test_cas_unknown_is_readback_only(self):
        result=self.setup_tail(fail='completion')()
        self.assertEqual(result['state'],'complete')
        self.assertEqual(self.events.count('completion'),1)

class JournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.runtime=Path(self.tmp.name)
        self.owner=dict(operation_id=m.TAIL_OWNER,expected_sha=m.TAIL_MERGE,phase='mutation_started')
        self.profile={'same':'prestate'}
        original=m._server_dispatch
        self.addCleanup(setattr,m,'_server_dispatch',original)
        source=inspect.getsource(original).replace("Path('/opt/wb-core-runtime/state')",repr(self.runtime))
        source=source.replace(repr(self.runtime),'Path('+repr(str(self.runtime))+')')
        exec(source,m.__dict__)
        from packages.application import business_data_deploy_protection as deploy
        patches=[patch.object(deploy,'_locked',side_effect=lambda p:nullcontext()),
            patch.object(deploy,'load',side_effect=lambda p:self.owner),patch.object(deploy,'_binding',return_value={}),
            patch.object(m,'_server_profile',return_value=self.profile),patch('os.getuid',return_value=0)]
        # Real durable writes on local Mac belong to current UID; substitute only
        # the private-reader permission check in this isolated fixture.
        private=m._server_private
        self.addCleanup(setattr,m,'_server_private',private)
        code=inspect.getsource(private).replace('st.st_uid != 0','st.st_uid != os.getuid()')
        exec(code,m.__dict__)
        code=inspect.getsource(original).replace("Path('/opt/wb-core-runtime/state')",'Path('+repr(str(self.runtime))+')').replace('st.st_uid != 0','st.st_uid != os.getuid()')
        exec(code,m.__dict__)
        for p in patches[:-1]:p.start();self.addCleanup(p.stop)
    def call(self,action,**payload):return m._server_dispatch(action,{},payload)
    def test_claim_and_exclusive_phases(self):
        self.assertFalse(self.call('journal')['claimed_directory'])
        self.assertEqual(list(self.runtime.iterdir()),[])
        self.call('claim',profile=self.profile,fingerprint='f')
        with self.assertRaises(RuntimeError):self.call('claim',profile=self.profile,fingerprint='f')
        with self.assertRaises(RuntimeError):self.call('before',fingerprint='f',phase=m.PHASES[1])
        for phase in m.PHASES:
            self.call('before',fingerprint='f',phase=phase)
            with self.assertRaises(FileExistsError):self.call('before',fingerprint='f',phase=phase)
            if phase=='owner-finish':self.owner['phase']='complete'
            self.call('after',fingerprint='f',phase=phase,outcome={'ok':True})
        self.call('result',fingerprint='f',state='complete')
        journal=self.call('journal');self.assertEqual(len(journal['phases']),2*len(m.PHASES))
        self.assertEqual(journal['result']['state'],'complete')
    def test_wrong_fingerprint_and_private_permissions(self):
        self.call('claim',profile=self.profile,fingerprint='f')
        with self.assertRaises(RuntimeError):self.call('before',fingerprint='wrong',phase=m.PHASES[0])
        claim=self.runtime/'.pr1711-activation-recovery/claim.json'
        claim.chmod(0o644)
        with self.assertRaises(RuntimeError):self.call('journal')

class ArchiveTest(unittest.TestCase):
    def test_placement_once(self):
        from packages.application import business_data_deploy_protection as deploy
        from packages.application import root_storage_policy as storage
        from packages.application import wb_autoanswers_runtime as aa
        with tempfile.TemporaryDirectory() as folder:
            base=Path(folder).resolve()
            source=base/'backups'/'wb_autoanswers_schema_v12'
            parent=source.with_name("wb_autoanswers_schema_v11")
            source.mkdir(parents=True)
            parent.mkdir()
            (source/'archive').write_bytes(b'saved')
            inode=(source/'archive').stat().st_ino
            ctx=dict(vars(m))
            code=inspect.getsource(m._archive).replace('/opt/wb-core-runtime/state',str(base))
            exec(code,ctx)
            fn=ctx['_archive']
            ctx['_archive_identity']=lambda runtime,root:[source.parent.stat().st_dev,11,inode,1]
            ctx['_server_private']=lambda p,optional: json.loads(p.read_text()) if p.exists() else None
            backup={'latest_filename':'archive','snapshot_sha256':m.SNAPSHOT}
            ctx['_server_profile']=lambda *args,**kwargs:dict(secondary_entries=['before.json'],
                prepared={'pre_migration':{'versions':list(range(1,12))}},backup=backup)
            violation=dict(role='backup',path=str(source/'archive'),size_bytes=272695014,
                           device=source.stat().st_dev,reason='no_registered_destination_root')
            roles=dict(unregistered_destination_violations=[violation],roles={'backup':dict(reserve_breached=False)},
                       alerts=[dict(code='unregistered_large_storage_destination',severity='critical',count=1)])
            with patch.object(storage,'collect_root_storage_status',return_value=dict(
                    unregistered_large_root_files=[],storage_registry=roles)), patch.object(
                    storage,'admit_root_write'), patch.object(deploy,'_locked',side_effect=lambda path:nullcontext()), \
                    patch.object(deploy,'require_owner'),patch.object(
                    aa,'_verified_compressed_schema_backup_status',return_value=backup):
                proposal=fn('archive-preview',{}, {})
                self.assertTrue(source.is_dir())
                with self.assertRaises(RuntimeError):
                    fn('archive-apply',{},dict(fingerprint='unmatched'))
                roles['roles']['backup']['reserve_breached']=True
                with self.assertRaises(RuntimeError):
                    fn('archive-apply',{},proposal)
                roles['roles']['backup']['reserve_breached']=False
                self.assertEqual(fn('archive-apply',{},proposal)['state'],'archived')
                self.assertEqual(fn('archive-apply',{},proposal)['outcome'],'confirmed')
                (base/'.pr1711-snapshot-location.json').unlink()
                self.assertEqual(fn('archive-readback',{}, {})['outcome'],'moved-receipt-missing')
                self.assertEqual((Path(proposal['plan']['destination'])/'archive').stat().st_ino,inode)
                self.assertFalse(source.exists())


if __name__=='__main__':unittest.main()
