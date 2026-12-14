"""Durable, explicit manual cleaner orchestration through Production Apply.

Only a saved self_service_requested event is eligible. Legacy queued runs are
never discovered or consumed by this worker.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
import time
from typing import Any

from apps import search_cluster_cleaner_stage_e as stage_e
from apps.production_apply_contract import AmbiguousSubmit
from apps.production_apply_launcher import execute as production_apply
from packages.application.search_cluster_cleaner import KeywordCleaner
from packages.application.search_cluster_cleaner_store import CleanerTransactionRolledBack,is_proven_local_contention
from packages.application.storage_registry import StorageRegistryError
from packages.contracts.search_cluster_cleaner import CleanerError, Principal, RETRYABLE_PREVIEW_CODES, RESOURCE_WAIT_CODES


ADAPTER_NAME='search_cluster_cleaner_manual_v1'


class LocalStageEAdapter:
    """The same Stage E contract as the SSH adapter, on the trusted host."""
    def __init__(self, *, runtime_dir:Path, env_file:Path, admission_dir:Path):
        self.runtime_dir=runtime_dir
        self.env_file=env_file
        self.admission_dir=admission_dir
        self.runtime_sha=(stage_e.ROOT/'.wb-core-runtime-sha').read_text(encoding='utf-8').strip()

    def _call(self,action:str,request:dict,operation_id:str,**expected) -> dict:
        envelope=dict(action=action,request=request,operation_id=operation_id,
                      expected_runtime_sha=self.runtime_sha,actor='owner-web-self-service',**expected)
        return stage_e.execute(envelope,runtime_dir=self.runtime_dir,env_file=self.env_file,admission_dir=self.admission_dir)

    def preview(self,request:dict,operation_id:str) -> dict:
        return self._call('preview',request,operation_id)

    def apply(self,request:dict,operation_id:str,preview:dict,*,admission_guard=None) -> dict:
        try:
            if admission_guard is not None:
                if request['mode'] != 'admit_profiles':
                    raise ValueError('guard only for local SKU admission')
                return stage_e.execute(dict(action='apply',request=request,operation_id=operation_id,
                    expected_runtime_sha=self.runtime_sha, actor='daily-onboarding',
                    expected_prestate=preview['prestate_sha256'],expected_candidate=preview['candidate_sha256']),
                    runtime_dir=self.runtime_dir,env_file=self.env_file,admission_dir=self.admission_dir,
                    admission_guard=admission_guard)
            return self._call('apply',request,operation_id,expected_prestate=preview['prestate_sha256'],expected_candidate=preview['candidate_sha256'])
        except Exception as exc:
            # An exception after entering Stage E cannot prove that a submit
            # did not happen. Production Apply will read this exact identity.
            raise AmbiguousSubmit('cleaner-local-submit-ambiguous') from exc

    def readback(self,request:dict,operation_id:str) -> dict:
        return self._call('readback',request,operation_id)


class ManualCleanerCoordinator:
    LOCAL_RETRY_LIMIT=8
    BATCH_WRITE_DEADLINE_SECONDS=122*60
    def __init__(self, cleaner:KeywordCleaner, adapter:LocalStageEAdapter, *, bootstrap_owner_username:str=''):
        self.cleaner=cleaner
        self.adapter=adapter
        self.bootstrap_owner_username=bootstrap_owner_username.strip().casefold()
        self.owner=Principal(cleaner.owner_username,True,True,True)

    def _actor_for_job(self,job_id:str) -> Principal:
        with self.cleaner.store.read() as c:
            request=c.execute("SELECT actor FROM cleaner_requests WHERE account=? AND request_id=? AND route='manual-clean'",
                              (self.cleaner.key,job_id)).fetchone()
            initial=c.execute("SELECT facts FROM cleaner_events WHERE account=? AND kind='self_service_requested' AND json_extract(facts,'$.job_id')=? ORDER BY sequence LIMIT 1",
                              (self.cleaner.key,job_id)).fetchone()
            settings=self.cleaner._settings(c)
        if not request or not initial:raise CleanerError('manual_job_authority_missing','Владелец ручной команды не подтверждён',409)
        facts=json.loads(initial['facts']);actor=request['actor']
        if (facts.get('actor')!=actor or facts.get('account_key',self.cleaner.key)!=self.cleaner.key
                or facts.get('generation',settings['generation'])!=settings['generation']):
            raise CleanerError('manual_job_authority_mismatch','Владелец ручной команды изменился',409)
        authority=facts.get('actor_authority','configured_owner')
        if authority=='bootstrap_operator':
            if not self.bootstrap_owner_username or actor!=self.bootstrap_owner_username:
                raise CleanerError('manual_job_authority_mismatch','Владелец ручной команды изменился',409)
            return Principal(actor,True,True,True,site_owner=True)
        if authority!='configured_owner' or actor!=self.cleaner.owner_username.strip().casefold():
            raise CleanerError('manual_job_authority_mismatch','Владелец ручной команды изменился',409)
        return Principal(actor,True,True,True)

    @staticmethod
    def operation_id(job_id:str,phase:str,attempt:int=0) -> str:
        # UUID-shaped browser request IDs are durable and unique. The suffix
        # keeps scan, prepare and write identities disjoint.
        return 'ui-'+job_id.lower().replace(':','-')+'-'+phase+(f'-read-{attempt}' if phase=='scan' and attempt else '')

    def _launch(self,action:str,operation_id:str,request:dict,**expected) -> dict:
        return production_apply(action=action,adapter_name=ADAPTER_NAME,operation_id=operation_id,
                                request=request,adapters={ADAPTER_NAME:self.adapter},**expected)

    def _save(self,job_id:str,**facts) -> None:
        self.cleaner.record_manual_job(job_id,**facts)

    def _job(self,job_id:str) -> dict:
        self.owner=self._actor_for_job(job_id)
        return self.cleaner.manual_job(job_id,self.owner)

    def release_terminal_unsent_scans(self) -> int:
        """Release recovered scans stranded by an already terminal batch child.

        No child is retried here. The ordinary worker's admission and flock
        own this bookkeeping, including recovery after a process restart.
        """
        with self.cleaner.store.read() as c:
            rows=c.execute("""SELECT run_id,request_id FROM cleaner_runs
                WHERE account=? AND kind='scan' AND trigger='manual_exact'
                AND state='queued' ORDER BY created_at LIMIT 16""",(self.cleaner.key,)).fetchall()
        released=0
        for row in rows:
            try:job=self._job(row['request_id'])
            except CleanerError as exc:
                if exc.code in {'manual_job_authority_missing','manual_job_authority_mismatch','not_found'}:continue
                raise
            if (job.get('scan_run_id')!=row['run_id'] or not job.get('batch_id')
                    or job.get('state')!='failed' or job.get('stage')!='finished'
                    or job.get('error_code')!='local_not_submitted_retry'
                    or job.get('write_run_id') or job.get('can_recheck')):continue
            target=stage_e.Target(job['advert_id'],job['nm_id'])
            operation=self.operation_id(job['job_id'],'scan',int(job.get('scan_attempt') or 0))
            if self.cleaner.exact_manual_run_unclaimed(row['run_id'],operation,target):
                released+=self.cleaner.stop_unsubmitted_manual_run(row['run_id'],operation_id=operation,target=target,source_job_id=job['job_id'])
        return released

    def pending_jobs(self) -> list[str]:
        with self.cleaner.store.read() as c:
            from packages.application.change_registry_search_cluster import bidirectional_ready
            if not bidirectional_ready(c):return []
            from packages.application.search_cluster_cleaner_indexes import pending_commands
            return pending_commands(c, self.cleaner.key, batches=False)

    def tick(self) -> dict|None:
        jobs=self.pending_jobs()
        if not jobs:return None
        job_id=jobs[0]
        try:self._advance(job_id)
        except CleanerError as exc:
            if is_proven_local_contention(exc):raise
            job=self._job(job_id)
            if job.get('stage','').endswith('_apply_claimed'):
                self._settle(job_id,job['stage'].split('_')[0],'ambiguous',{})
            elif exc.code in RETRYABLE_PREVIEW_CODES and job.get('stage') in {'write_previewing','prepare_ready'}:
                phase='write' if job['stage']=='write_previewing' else 'prepare'
                if not self._retry_unclaimed(job_id,phase,{'state':'not_submitted','read_error':exc.code}):
                    self._settle(job_id,phase,'ambiguous',{})
            else:
                self._release_unsubmitted(job)
                self._save(job_id,state='failed',stage='finished',error_code=exc.code,error=str(exc))
        except (CleanerTransactionRolledBack,OSError,ValueError,RuntimeError) as exc:
            # Preserve an apply claim for readback-only recovery. Other stages
            # can be retried by a later worker tick with the same identity.
            # A proved local rollback or blocked registry read cannot be a
            # terminal failure: the durable intent still owns this queue slot.
            storage_interruption=isinstance(exc,StorageRegistryError) or is_proven_local_contention(exc)
            if storage_interruption and not isinstance(exc,CleanerTransactionRolledBack):
                raise
            job=self._job(job_id)
            if job.get('stage','').endswith('_apply_claimed'):
                if job.get('batch_id') and isinstance(exc,CleanerTransactionRolledBack):
                    # A rolled-back local readback did not observe WB. Keep the
                    # exact apply claim, without spending an unknown-WB attempt.
                    try:self._save(job_id,state='ambiguous',next_readback_at=time.time()+30)
                    except CleanerTransactionRolledBack:pass
                else:self._settle(job_id,job['stage'].split('_')[0],'ambiguous',{})
            else:
                if isinstance(exc,CleanerTransactionRolledBack):raise
                self._release_unsubmitted(job)
                self._save(job_id,state='failed',stage='finished',error_code=type(exc).__name__,error='Не удалось завершить ручную чистку')
        return self._job(job_id)

    def _release_unsubmitted(self,job:dict) -> None:
        stage=job.get('stage','')
        if stage.startswith('scan') or stage=='fetching':
            if not job.get('adopted'):self.cleaner.stop_unsubmitted_manual_run(job['scan_run_id'])
        elif stage.startswith('write') and job.get('write_run_id'):
            self.cleaner.stop_unsubmitted_manual_run(job['write_run_id'])

    def _advance(self,job_id:str) -> None:
        job=self._job(job_id)
        target=dict(advert_id=job['advert_id'],nm_id=job['nm_id'])
        targets=[target]
        scan=dict(mode='manual',run_id=job['scan_run_id'],targets=targets)
        scan_op=self.operation_id(job_id,'scan',int(job.get('scan_attempt') or 0))
        stage=job['stage']
        if self.cleaner.store.separated and not stage.endswith('_apply_claimed'):
            # Expired/revoked authority leaves the original job and its exact
            # stage queued. Accepted effects always continue readback by ID.
            from packages.application.search_cluster_cleaner_authority import CleanerAuthority,is_daily_job,manual_batch_policy
            from packages.application.search_cluster_cleaner_admission import AdmissionGuard
            directory=self.adapter.admission_dir
            guard=AdmissionGuard(directory,self.cleaner.store)
            with self.cleaner.store.read() as conn:
                actor=None if is_daily_job(conn,self.cleaner.key,job) else self.owner.username
                manual_policy_id=manual_batch_policy(conn,self.cleaner.key,job) if actor else None
            try:
                with CleanerAuthority(directory,self.cleaner.store).permit(
                        guard._load(),f"{target['advert_id']}:{target['nm_id']}",actor=actor,daily=actor is None,
                        manual_policy_id=manual_policy_id):
                    pass
            except CleanerError as exc:
                if (actor is None or manual_policy_id) and exc.code == 'dispatch_authority_revoked':
                    from packages.application.search_cluster_cleaner_daily_auto import skip_unsubmitted_daily
                    if skip_unsubmitted_daily(self, job):
                        return
                if job.get('authority_wait_reason')!=exc.code:
                    self._save(job_id,state='waiting',authority_wait_reason=exc.code,error_code=exc.code,error=str(exc))
                return
            # Both checks must pass before a waiting job becomes runnable.
            # A temporary loss of permission must not reset a storage wait.
            from packages.application.search_cluster_cleaner_audit_transport import require_dispatch_capacity
            try:require_dispatch_capacity(self.cleaner.store)
            except CleanerError as exc:
                if exc.code not in RESOURCE_WAIT_CODES:raise
                if job.get('authority_wait_reason') or job.get('resource_wait_reason')!=exc.code or job['state']!='waiting':
                    self._save(job_id,state='waiting',authority_wait_reason=None,resource_wait_reason=exc.code,
                               resource_wait_at=job.get('resource_wait_at') or time.time(),error_code=exc.code,error=str(exc))
                return
            if job.get('resource_wait_reason') or job.get('authority_wait_reason'):
                update=dict(state='running',authority_wait_reason=None,resource_wait_reason=None,
                            resource_wait_at=None,error_code=None,error=None)
                if job.get('resource_wait_at') and job.get('batch_write_deadline_at'):
                    paused=max(0,time.time()-float(job['resource_wait_at']))
                    update['batch_write_deadline_at']=float(job['batch_write_deadline_at'])+paused
                self._save(job_id,**update)
                job=self._job(job_id)
        if stage=='fetching':
            if float(job.get('next_readback_at') or 0)>time.time():return
            preview=self._launch('preview',scan_op,scan)
            self._save(job_id,state='running',stage='scan_ready',scan_prestate=preview['prestate_sha256'],scan_candidate=preview['candidate_sha256'])
            return
        if stage=='scan_ready':
            if float(job.get('next_readback_at') or 0)>time.time():return
            self._save(job_id,state='running',stage='scan_apply_claimed',next_readback_at=0,error_code=None,error=None)
            self._apply_claimed(job_id,scan_op,scan,'scan')
            return
        if stage=='scan_apply_claimed':
            self._readback_claimed(job_id,scan_op,scan,'scan')
            return
        if stage=='classifying':
            try:preview=self.cleaner.manual_apply_preview(job['scan_run_id'],stage_e.Target(**target))
            except CleanerError as exc:
                if exc.code=='manual_candidates_empty':
                    self._save(job_id,state='no_change',stage='finished',result='Нет новых допустимых фраз для исключения')
                    return
                raise
            self._save(job_id,state='running',stage='prepare_ready',candidate_count=len(preview['candidates']))
            return
        prepare=dict(mode='manual_prepare',scan_run_id=job['scan_run_id'],targets=targets)
        prepare_op=self.operation_id(job_id,'prepare')
        if stage=='prepare_ready':
            if float(job.get('next_readback_at') or 0)>time.time():return
            preview=self._launch('preview',prepare_op,prepare)
            self._save(job_id,state='running',stage='prepare_previewed',prepare_prestate=preview['prestate_sha256'],prepare_candidate=preview['candidate_sha256'])
            return
        if stage=='prepare_previewed':
            if float(job.get('next_readback_at') or 0)>time.time():return
            self._save(job_id,state='running',stage='prepare_apply_claimed',next_readback_at=0,error_code=None,error=None)
            self._apply_claimed(job_id,prepare_op,prepare,'prepare')
            return
        if stage=='prepare_apply_claimed':
            self._readback_claimed(job_id,prepare_op,prepare,'prepare')
            return
        if stage=='write_previewing':
            if job.get('batch_id') and job.get('batch_write_deadline_at') and time.time()>float(job['batch_write_deadline_at']):
                if not self._retry_unclaimed(job_id,'write',{'state':'not_submitted'}):
                    self._save(job_id,state='partial',stage='write_apply_claimed',can_recheck=True,
                               error_code='readback_unresolved',error='Срок уточнения записи истёк; возможная отправка требует только чтения.')
                return
            if float(job.get('next_readback_at') or 0)>time.time():return
            write=dict(mode='manual',run_id=job['write_run_id'],targets=targets)
            preview=self._launch('preview',self.operation_id(job_id,'write'),write)
            self._save(job_id,state='running',stage='write_ready',write_prestate=preview['prestate_sha256'],write_candidate=preview['candidate_sha256'])
            return
        if stage=='write_ready':
            if job.get('batch_id') and job.get('batch_write_deadline_at') and time.time()>float(job['batch_write_deadline_at']):
                if not self._retry_unclaimed(job_id,'write',{'state':'not_submitted'}):
                    self._save(job_id,state='partial',stage='write_apply_claimed',can_recheck=True,
                               error_code='readback_unresolved',error='Срок уточнения записи истёк; возможная отправка требует только чтения.')
                return
            if float(job.get('next_readback_at') or 0)>time.time():return
            self._save(job_id,state='running',stage='write_apply_claimed',next_readback_at=0,error_code=None,error=None,
                       batch_write_started_at=job.get('batch_write_started_at') or time.time())
            write=dict(mode='manual',run_id=job['write_run_id'],targets=targets)
            self._apply_claimed(job_id,self.operation_id(job_id,'write'),write,'write')
            return
        if stage=='write_apply_claimed':
            write=dict(mode='manual',run_id=job['write_run_id'],targets=targets)
            self._readback_claimed(job_id,self.operation_id(job_id,'write'),write,'write')

    def _apply_claimed(self,job_id:str,operation_id:str,request:dict,phase:str) -> None:
        job=self._job(job_id)
        try:
            receipt=self._launch('apply',operation_id,request,expected_prestate=job[phase+'_prestate'],expected_candidate=job[phase+'_candidate'])
        except Exception:
            self._readback_claimed(job_id,operation_id,request,phase)
            return
        self._settle(job_id,phase,receipt['state'],receipt)

    def _readback_claimed(self,job_id:str,operation_id:str,request:dict,phase:str) -> None:
        job=self._job(job_id)
        if float(job.get('next_readback_at') or 0)>time.time():return
        write_deadline=0.0
        if phase=='write' and job.get('batch_id'):
            started=float(job.get('batch_write_started_at') or 0)
            if not started and not job.get('batch_write_deadline_at'):
                # Pre-upgrade claimed jobs lack the new timestamp. The first
                # immutable claim event supplies a stable recovery deadline.
                with self.cleaner.store.read() as c:
                    first=c.execute("SELECT created_at FROM cleaner_events WHERE account=? AND kind='self_service_stage' AND json_extract(facts,'$.job_id')=? AND json_extract(facts,'$.stage')='write_apply_claimed' AND json_extract(facts,'$.write_run_id')=? ORDER BY sequence LIMIT 1",
                                    (self.cleaner.key,job_id,job['write_run_id'])).fetchone()
                if not first:raise CleanerError('manual_job_journal_missing','Точная запись не имеет времени запуска',503)
                started=datetime.fromisoformat(first['created_at']).timestamp()
            write_deadline=float(job.get('batch_write_deadline_at') or 0) or started+self.BATCH_WRITE_DEADLINE_SECONDS
        if phase=='write' and job.get('batch_id') and write_deadline and time.time()>write_deadline:
            if job.get('expired_write_readback'):
                # Explicit owner recheck after the automatic window. Only a
                # read of the original claim is allowed, including after restart.
                receipt=self._launch('readback',operation_id,request)
                if receipt['state'] in {'applied','failed','no_change'}:
                    self._settle(job_id,phase,receipt['state'],receipt)
                    return
                if receipt['state']=='not_submitted' and self.cleaner.stop_unsubmitted_manual_run(
                        job['write_run_id'],operation_id=operation_id,target=stage_e.Target(job['advert_id'],job['nm_id'])):
                    self._save(job_id,state='partial',stage='finished',can_recheck=False,expired_write_readback=False,
                               error_code='write_retry_exhausted',error='Сверка подтвердила отсутствие отправки')
                    return
            self._save(job_id,state='partial',stage=phase+'_apply_claimed',can_recheck=True,expired_write_readback=False,
                       error_code='readback_unresolved',error='Срок автоматического уточнения операции истёк; возможную отправку можно проверять только чтением.')
            return
        if int(job.get('readback_attempts') or 0)>=20 and not (phase=='write' and job.get('batch_id')):
            self._save(job_id,state='partial',stage=phase+'_apply_claimed',can_recheck=True,
                       error_code='readback_unresolved',error='Состояние точной операции не подтверждено. Доступна повторная проверка той же операции.')
            return
        receipt=self._launch('readback',operation_id,request)
        self._settle(job_id,phase,receipt['state'],receipt)

    def _settle(self,job_id:str,phase:str,state:str,receipt:dict) -> None:
        if state=='ambiguous':
            attempts=int(self._job(job_id).get('readback_attempts') or 0)+1
            self._save(job_id,state='ambiguous',stage=phase+'_apply_claimed',result='Уточняем состояние точной операции',
                       readback_attempts=attempts,next_readback_at=time.time()+min(30,2**min(attempts,5)))
            return
        if state=='not_submitted':
            if self._retry_unclaimed(job_id,phase,receipt):return
            self._release_unsubmitted(self._job(job_id))
            self._save(job_id,state='failed',stage='finished',error_code=phase+'_not_submitted',error='Запуск не подтверждён; повторная отправка заблокирована')
            return
        if phase=='scan':
            if state=='failed':
                detail=self.cleaner.run_detail(self._job(job_id)['scan_run_id'],self.owner)
                if any(target['reason']=='minus_pair_omitted' for target in detail['targets']):
                    self._save(job_id,state='partial',stage='finished',can_recheck=False,
                        error_code='minus_pair_omitted',error='WB не вернул полный список исключений. Доступные ключи показаны предварительно; запись заблокирована.',
                        scan_result='partial')
                    return
                self._save(job_id,state='failed',stage='finished',error_code=detail['reason'] or 'scan_partial',
                           error='Ручная проверка не завершилась полностью')
                return
            if state not in {'no_change','applied'}:raise CleanerError('scan_failed','Не удалось проверить ключи',409)
            self._save(job_id,state='running',stage='classifying',scan_result=state)
            return
        if phase=='prepare':
            if state!='applied':
                self._save(job_id,state='failed',stage='finished',error_code='prepare_failed',
                           error='Не удалось подготовить точные фразы')
                return
            run_id=(receipt.get('submit') or {}).get('run_id') or (receipt.get('readback') or {}).get('run_id')
            if not run_id:raise CleanerError('prepare_run_missing','Не найдено подготовленное применение',409)
            self._save(job_id,state='running',stage='write_previewing',write_run_id=run_id)
            return
        if phase=='write':
            detail=self.cleaner.run_detail(self._job(job_id)['write_run_id'],self.owner)
            final='complete' if state=='applied' and detail['effective_state']=='complete' else 'partial'
            self._save(job_id,state=final,stage='finished',result=state,write_run_id=detail['run_id'],expired_write_readback=False,can_recheck=False)

    def _retry_unclaimed(self,job_id:str,phase:str,receipt:dict) -> bool:
        """Resume only an exact operation whose local claim never committed."""
        if receipt.get('state')!='not_submitted':return False
        job=self._job(job_id)
        if phase=='prepare':
            # manual_prepare only creates a local exact run. Its Stage E
            # readback searches the immutable prepared event by operation ID;
            # no WB write is possible in this phase.
            preview_stage='prepare_ready'
        elif phase in {'scan','write'}:
            run_id=job['scan_run_id'] if phase=='scan' else job.get('write_run_id')
            if not run_id or not self.cleaner.exact_manual_run_unclaimed(
                    run_id,self.operation_id(job_id,phase,int(job.get('scan_attempt') or 0)),stage_e.Target(job['advert_id'],job['nm_id'])):
                return False
            preview_stage='fetching' if phase=='scan' else 'write_previewing'
        else:return False
        if receipt.get('read_error') in RESOURCE_WAIT_CODES:
            self._save(job_id,state='waiting',stage=preview_stage,can_recheck=False,readback_attempts=0,
                       resource_wait_reason=receipt['read_error'],resource_wait_at=time.time(),
                       next_readback_at=0,error_code=receipt['read_error'],error='Та же работа ожидает ресурс или действующее право')
            return True
        if phase=='prepare' and job.get('batch_id'):
            self._save(job_id,state='failed',stage='finished',can_recheck=False,local_retry_phase='prepare',
                       error_code=receipt.get('read_error') or 'local_not_submitted_retry',
                       error='Подготовка временно недоступна; проверка ключей сохранена')
            return True
        if phase=='scan' and job.get('batch_id'):
            # The parent owns the long retry window. Release this proven
            # unclaimed scan on its next tick. Save the terminal child first:
            # a crash here leaves a queued run that the parent can still prove.
            self._save(job_id,state='failed',stage='finished',can_recheck=False,
                       error_code='local_not_submitted_retry',
                       error='Локальный запуск чтения не подтверждён; пара отложена')
            return True
        if phase=='write' and job.get('batch_id'):
            # The parent parks the same write run and owns the long retry
            # window. Only the exact unclaimed proof permits a fresh preview.
            self._save(job_id,state='failed',stage='finished',can_recheck=False,
                       local_retry_phase='write',retry_cause=receipt.get('read_error') or 'local_not_submitted_retry',
                       error_code='local_not_submitted_retry',
                       error='Локальная запись не отправлена; пара отложена')
            return True
        attempts=(int(job.get('local_retry_attempts') or 0) if job.get('local_retry_phase')==phase else 0)+1
        if attempts>=self.LOCAL_RETRY_LIMIT:
            self._save(job_id,state='partial',stage=phase+'_apply_claimed',can_recheck=True,
                       local_retry_phase=phase,local_retry_attempts=attempts,
                       error_code='local_retry_exhausted',
                       error='Локальный запуск не подтверждён. Уточните ту же операцию для продолжения.')
            return True
        self._save(job_id,state='running',stage=preview_stage,can_recheck=False,readback_attempts=0,
                   local_retry_phase=phase,local_retry_attempts=attempts,
                   next_readback_at=time.time()+min(15,2**(attempts-1)),
                   error_code='local_not_submitted_retry',
                   error='Повторяем свежую проверку той же операции; отправки в WB не было')
        return True
