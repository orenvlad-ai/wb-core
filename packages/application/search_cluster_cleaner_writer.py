"""Full-set one-submit cleaner transaction and independent, durable readback.

The single operational commit is the dispatch boundary. Network and rate waits
are outside SQLite. A crash after that commit grants successors readback only.
"""
from __future__ import annotations
from dataclasses import asdict
import json
import re
from packages.application.search_cluster_cleaner import new_id, timestamp, plus_seconds
from packages.application.change_registry import ChangeRegistryRepository
from packages.application.business_data_procedure_admission import business_write_is_blocked
from packages.contracts.search_cluster_cleaner import CleanerError, Target, canonical, digest, query_hash
from packages.adapters.search_cluster_cleaner_wb import WriteResponse, archived_minus_rejection
from packages.application.search_cluster_cleaner_archived import POLICY as ARCHIVE_POLICY

READBACK_PENDING_STATES=frozenset({'dispatching','submitted','unresolved','validation_rejected','rate_limited','unauthorized','forbidden','transport_ambiguous','http_error'})
TYPED_OUTCOME_STATES=frozenset({'validation_rejected','rate_limited','unauthorized','forbidden','transport_ambiguous','http_error'})
# A known validation rejection is already terminal for writing; bound only its
# forensic readback.  Ambiguous/200-partial outcomes retain the established
# durable late-readback behaviour and never receive a new POST.
MAX_VALIDATION_READBACK_ATTEMPTS=3


def _known_validation_rejection(op):
    if op['state'] == 'validation_rejected':
        return True
    # Old versions saved this specific 400 as http_error. Reinterpret only its
    # durable receipt; fresh readback still decides the outcome, never a POST.
    if op['state'] != 'http_error':
        return False
    receipt = json.loads(op['evidence']).get('receipt', {})
    return archived_minus_rejection(receipt.get('status'), receipt.get('body_excerpt'),
                                    truncated=receipt.get('body_truncated', True),
                                    capture_error=receipt.get('body_capture_error', ''))


class CleanerWriter:
    def __init__(self,cleaner,source,session,*,generation,preflight_max_age=30,hook=None,registry=None,manual_only=False):
        self.app,self.source,self.session,self.generation=cleaner,source,session,generation
        if source.account!=cleaner.account:raise CleanerError('account_mismatch','Источник другого аккаунта')
        from packages.application.search_cluster_cleaner_audit_transport import CleanerRegistryRouter
        self.registry=registry or CleanerRegistryRouter(cleaner.store)
        self.preflight_max_age=preflight_max_age;self.hook=hook or (lambda stage,op:None);self.manual_only=manual_only

    def _guard(self,c,run_id,token):
        run=self.app._lease(c,run_id,token,self.generation,require_enabled=not self.manual_only)
        s=self.app._settings(c)
        if self.manual_only and s['enabled']:raise CleanerError('manual_mode_changed','Авточистка включена',409)
        if s['restore_hold'] or not s['baseline_ready']:raise CleanerError('restore_hold','Исходная база не допущена',409)
        if s['rules_version']!=self.app.rules_version:raise CleanerError('rules_changed','Версия правил изменилась',409)
        captured=json.loads(run['captured_versions'])
        if captured.get('rules_hash')!=self.app.rules_digest:
            self._revalidate_recovered_rules(c,run,captured)
        if run['kind']=='manual_apply' and run['trigger']=='manual_exact_candidates':
            binding=c.execute("SELECT json_extract(facts,'$.scan_run_id') AS scan_run_id FROM cleaner_events WHERE account=? AND run_id=? AND kind='manual_apply_prepared' LIMIT 1",
                              (self.app.key,run_id)).fetchone()
            if binding:
                scan=c.execute('SELECT request_id FROM cleaner_runs WHERE account=? AND run_id=?',
                               (self.app.key,binding['scan_run_id'])).fetchone()
                if scan and scan['request_id']:
                    job=c.execute("SELECT json_extract(facts,'$.batch_id') AS batch_id FROM cleaner_events WHERE account=? AND kind='self_service_requested' AND json_extract(facts,'$.job_id')=? ORDER BY sequence DESC LIMIT 1",
                                  (self.app.key,scan['request_id'])).fetchone()
                    daily_table=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cleaner_daily_occurrences'").fetchone()
                    if daily_table and job and job['batch_id'] and c.execute('SELECT 1 FROM cleaner_daily_occurrences WHERE account=? AND batch_id=?',(self.app.key,job['batch_id'])).fetchone():
                        from packages.application.search_cluster_cleaner_daily import policy_ready
                        permitted,reason=policy_ready(self.app.store.registry.runtime_dir)
                        if not permitted:raise CleanerError('schedule_paused',reason,423)
        if business_write_is_blocked(self.app.store.registry.runtime_dir):raise CleanerError('maintenance','Обслуживание блокирует новые записи',423)
        self.session.check(c,self.app.account,self.generation)
        return s,run

    def _revalidate_recovered_rules(self,c,run,captured):
        """Admit only a proven-unsent old manual run under current exact rules.

        A former marshal hash can differ across source/.pyc imports despite an
        unchanged classifier file.  This never rewrites captured_versions and
        never accepts a generic hash mismatch: the same run must have an
        immutable unsent-recovery event, and every exact decision is checked
        again against the loaded classifier, profile and owner override.
        """
        app=self.app
        if (run['kind']!='manual_apply' or run['trigger']!='manual_exact_candidates'
                or not captured.get('rules_hash')
                or captured.get('classifier_source_sha256')!=app.rules_source_digest
                or captured.get('rules')!=app.rules_version):
            raise CleanerError('rules_changed','Исполняемые правила изменились',409)
        recovered=[json.loads(row[0]) for row in c.execute(
            "SELECT facts FROM cleaner_events WHERE account=? AND run_id=? AND kind='stage_e_unsent_recovered'",
            (app.key,run['run_id']))]
        bindings=[json.loads(row[0]) for row in c.execute(
            "SELECT facts FROM cleaner_events WHERE account=? AND run_id=? AND kind='stage_e_manual_binding'",
            (app.key,run['run_id']))]
        bound={item['operation_id'] for item in bindings if item.get('operation_id')}
        if not recovered or not bound or not any(event.get('production_operation_id') in bound for event in recovered):
            raise CleanerError('rules_changed','Нет доказанного восстановления старого задания',409)
        operations=c.execute(
            'SELECT operation_id,state,dispatch_count FROM cleaner_write_operations WHERE account=? AND run_id=?',
            (app.key,run['run_id'])).fetchall()
        cancelled={op for event in recovered if event.get('production_operation_id') in bound
                   for op in event.get('cancelled_operations',[])}
        if (not cancelled or not any(op['operation_id'] in cancelled for op in operations)
                or any(op['dispatch_count']!=0 or (op['state']=='cancelled_before_send' and op['operation_id'] not in cancelled)
                       or op['state'] not in {'cancelled_before_send','prepared'} for op in operations)):
            raise CleanerError('rules_changed','Нельзя доказать отсутствие отправки старого задания',409)
        targets=json.loads(run['targets'])
        identities=[(item.get('target'),item.get('query_hash'),item.get('decision_id')) for item in targets]
        if not identities or len(set(identities))!=len(identities):
            raise CleanerError('rules_changed','Состав старого задания изменился',409)
        decision_hashes=[]
        for target,query_identity,decision_id in identities:
            observation=c.execute(
                'SELECT * FROM cleaner_observations WHERE account=? AND target=? AND query_hash=? AND decision_id=?',
                (app.key,target,query_identity,decision_id)).fetchone()
            decision=c.execute('SELECT * FROM cleaner_auto_decisions WHERE account=? AND decision_id=?',
                               (app.key,decision_id)).fetchone()
            if (not observation or not decision or decision['target']!=target or decision['query_hash']!=query_identity
                    or decision['verdict']!='exclude' or decision['query']!=observation['query']):
                raise CleanerError('rules_changed','Точное решение старого задания изменилось',409)
            current=self._current(c,dict(observation))
            if (current['decision_id']!=decision_id or current['query_hash']!=query_identity
                    or current['target']!=target):
                raise CleanerError('rules_changed','Точное решение старого задания изменилось',409)
            stored=json.loads(decision['facts'])
            # Older source/.pyc imports could give the run and its decisions
            # different marshal hashes. Keep both immutable identities, but
            # require the same source plus a full fresh decision comparison.
            legacy_hash=stored.pop('rules_hash',None)
            if (not isinstance(legacy_hash,str) or not re.fullmatch(r'[0-9a-f]{64}',legacy_hash)
                    or stored.pop('classifier_source_sha256',None)!=captured['classifier_source_sha256']):
                raise CleanerError('rules_changed','Происхождение решения не совпало',409)
            decision_hashes.append(dict(decision_id=decision_id,rules_hash=legacy_hash))
            if decision['source']=='rules':
                profile=app._profile(c,observation['nm_id'])
                result=app.classifier(observation['query'],profile)
                if (canonical(result)!=canonical(stored) or result.get('verdict')!='exclude'
                        or result.get('rule')!=decision['rule_id'] or result.get('reason')!=decision['reason']):
                    raise CleanerError('rules_changed','Классификация точной фразы изменилась',409)
            elif decision['source']=='owner_decision':
                if (stored.get('verdict')!='exclude' or stored.get('rule')!='OWNER_EXACT'
                        or decision['rule_id']!='OWNER_EXACT' or stored.get('reason')!=decision['reason']):
                    raise CleanerError('rules_changed','Решение владельца изменилось',409)
            else:
                raise CleanerError('rules_changed','Источник старого решения не поддержан',409)
        if not c.execute("SELECT 1 FROM cleaner_events WHERE account=? AND run_id=? AND kind='rules_semantic_revalidated' AND json_extract(facts,'$.current_rules_digest')=?",
                         (app.key,run['run_id'],app.rules_digest)).fetchone():
            app._event(c,'rules_semantic_revalidated',dict(previous_rules_hash=captured['rules_hash'],
                current_rules_digest=app.rules_digest,classifier_source_sha256=app.rules_source_digest,
                decisions=len(identities),decision_rules_hashes=sorted(decision_hashes,key=lambda item:item['decision_id'])),run_id=run['run_id'])

    def _current(self,c,row):
        app=self.app
        obs=c.execute('SELECT * FROM cleaner_observations WHERE account=? AND target=? AND query_hash=?',(app.key,row['target'],row['query_hash'])).fetchone()
        if not obs or obs['query']!=row['query'] or obs['decision_id']!=row['decision_id'] or obs['state'] not in {'pending_exclude','pending_return'}:
            raise CleanerError('decision_changed','Кандидат уже изменился',409)
        d=c.execute('SELECT * FROM cleaner_auto_decisions WHERE decision_id=?',(obs['decision_id'],)).fetchone()
        p=app._profile(c,obs['nm_id'])
        action='exclude' if obs['state']=='pending_exclude' else 'return'
        retirement=bool(d and d['source']=='archive_retirement')
        if (not d or d['verdict']!=('exclude' if action=='exclude' else 'allow') or not p or p.version!=d['profile_version'] or p.semantic_fingerprint!=d['fingerprint']
                or d['rules_version']!=app._settings(c)['rules_version']):raise CleanerError('profile_changed','Версия решения устарела',409)
        if retirement and (action!='return' or d['rule_id']!='WB_ARCHIVED_RETIREMENT' or json.loads(d['facts']).get('archived') is not True or json.loads(d['facts']).get('archive_policy')!=ARCHIVE_POLICY):
            raise CleanerError('archive_decision_invalid','Нет точного решения об архивной фразе',409)
        override=c.execute('''SELECT h.revision,h.needs_revalidation,o.verdict,o.fingerprint FROM cleaner_override_heads h
            JOIN cleaner_manual_overrides o ON o.account=h.account AND o.nm_id=h.nm_id AND o.query_hash=h.query_hash AND o.revision=h.revision
            WHERE h.account=? AND h.nm_id=? AND h.query_hash=?''',(app.key,obs['nm_id'],obs['query_hash'])).fetchone()
        if override:
            if (override['revision']!=d['override_revision'] or override['needs_revalidation'] or (not retirement and override['verdict']!=d['verdict'])
                    or override['fingerprint']!=p.semantic_fingerprint):raise CleanerError('override_changed','Решение владельца изменилось',409)
        elif d['override_revision'] is not None:raise CleanerError('override_changed','Нет исходной версии решения',409)
        return dict(target=obs['target'],query=obs['query'],query_hash=obs['query_hash'],decision_id=d['decision_id'],
                    profile_version=p.version,fingerprint=p.semantic_fingerprint,rules_version=d['rules_version'],
                    override_revision=d['override_revision'],source=d['source'],action=action)

    def prepare(self,run_id,token,snapshot,candidates,membership):
        app=self.app;t=snapshot.target
        if not snapshot.complete or t.unsupported_reason:raise CleanerError('incomplete_snapshot','Нет полного поддержанного состояния')
        with app.store.transaction() as c:
            s,run=self._guard(c,run_id,token)
            if c.execute('SELECT 1 FROM cleaner_target_holds WHERE account=? AND target=?',(app.key,t.key)).fetchone():raise CleanerError('target_hold','Цель приостановлена',409)
            previous=c.execute("SELECT * FROM cleaner_write_operations WHERE account=? AND target=? AND state IN('prepared','dispatching','submitted','unresolved','validation_rejected','rate_limited','unauthorized','forbidden','transport_ambiguous','http_error','requires_review')",(app.key,t.key)).fetchone()
            if previous:
                if previous['state']!='prepared':raise CleanerError('target_unresolved','Предыдущая операция не разрешена',409)
                c.execute("UPDATE cleaner_write_operations SET state='cancelled_before_send',updated_at=? WHERE operation_id=?",(app.clock(),previous['operation_id']))
                c.execute("UPDATE cleaner_write_items SET state='cancelled_before_send' WHERE operation_id=? AND state='prepared'",(previous['operation_id'],))
                app._event(c,'candidate_cancelled',dict(reason='fresh_preparation'),run_id=previous['run_id'],operation_id=previous['operation_id'])
            exact=[];scope={(r['target'],r['query_hash'],r['decision_id']) for r in json.loads(run['targets'])} if run['kind']=='manual_apply' else None
            for row in candidates:
                if row['target']!=t.key:raise CleanerError('wrong_target','Смешение целей запрещено')
                if scope is not None and (row['target'],row['query_hash'],row['decision_id']) not in scope:raise CleanerError('wrong_target','Вхождение не было в ручном задании')
                current=self._current(c,row)
                if current['source']=='archive_retirement' and row['query'] not in snapshot.archived:
                    raise CleanerError('archive_not_confirmed','WB больше не подтверждает архивный статус',409)
                if current['action']=='exclude' and (row['query'] in snapshot.minus or snapshot.queries.get(row['query']) not in {'active','statistics'} or 'statistics' not in snapshot.sources.get(row['query'],())):
                    raise CleanerError('candidate_not_observed','Нет свежей точной статистики кандидата')
                if current['action']=='return' and row['query'] not in snapshot.minus:
                    raise CleanerError('candidate_not_observed','Возврат не подтверждён полным текущим списком WB')
                exact.append(current)
            if not exact:
                app._event(c,'full_set_aligned',dict(target=t.key),run_id=run_id);return None
            before=sorted(snapshot.minus)
            additions=sorted({r['query'] for r in exact if r['action']=='exclude'})
            removals=sorted({r['query'] for r in exact if r['action']=='return'})
            expected=sorted((set(before)|set(additions))-set(removals))
            if len(before)!=len(set(before)) or len(additions)+len(removals)!=len(exact) or set(additions)&set(removals):raise CleanerError('invalid_full_set','Повторная идентичность')
            if len(expected)>1000:raise CleanerError('minus_limit','Полный список превышает 1000 строк')
            item_sources={row['source'] for row in exact}
            source=('owner_decision' if item_sources=={'owner_decision'} else
                    'manual_rules_pilot' if run['trigger']=='manual_exact_candidates' else 'automatic')
            versions=dict(settings_revision=s['revision'],rules_digest=app.rules_digest,items=sorted(exact,key=lambda r:r['query_hash']),removals=removals,
                          target=asdict(t),membership=list(membership),before_at=snapshot.observed_at,source=source,
                          initial_empty_evidence=snapshot.initial_empty_evidence)
            retired=sorted(r['query'] for r in exact if r['source']=='archive_retirement')
            if retired:versions['archive_retirement']=dict(policy=ARCHIVE_POLICY,queries=retired,archived=list(snapshot.archived),source_times=dict(snapshot.source_times))
            basis=dict(account=app.key,target=t.key,run_id=run_id,before=before,expected=expected,additions=additions,versions=versions)
            op=new_id();now=app.clock()
            c.execute('''INSERT INTO cleaner_write_operations(operation_id,account,target,run_id,state,before_json,expected_json,additions,candidate_digest,versions,worker_token,worker_generation,created_at,updated_at)
                VALUES(?,?,?,?,'prepared',?,?,?,?,?,?,?,?,?)''',(op,app.key,t.key,run_id,canonical(before),canonical(expected),canonical(additions),digest(basis),canonical(versions),token,self.generation,now,now))
            if snapshot.initial_empty_evidence:
                policy=getattr(self.source,'initial_empty_policy',None)
                if not self.manual_only or not self.session.manual or policy is None:
                    raise CleanerError('initial_empty_manual_only','Начальный допуск действует только в ручном запуске',409)
                policy.claim(c,op,run_id,token,snapshot)
            for row in exact:
                c.execute("INSERT INTO cleaner_write_items(operation_id,query_hash,query,decision_id,override_revision,state) VALUES(?,?,?,?,?,'prepared')",(op,row['query_hash'],row['query'],row['decision_id'],row['override_revision']))
            app._event(c,'candidate_prepared',dict(target=t.key,additions=len(additions),returns=len(removals)),run_id=run_id,operation_id=op)
            return op

    def _cancel(self,operation,reason):
        with self.app.store.transaction() as c:
            row=c.execute('SELECT * FROM cleaner_write_operations WHERE operation_id=?',(operation,)).fetchone()
            if row and row['state']=='prepared':
                c.execute("UPDATE cleaner_write_operations SET state='cancelled_before_send',updated_at=? WHERE operation_id=?",(self.app.clock(),operation))
                c.execute("UPDATE cleaner_write_items SET state='cancelled_before_send' WHERE operation_id=? AND state='prepared'",(operation,))
                self.app._event(c,'candidate_cancelled',dict(reason=reason),run_id=row['run_id'],operation_id=operation)

    def admit(self,operation,run_id,token,fresh,membership):
        app=self.app
        self.source.require_target_budget()
        from packages.application.search_cluster_cleaner_first_fill import dispatch_guard
        with app.store.transaction() as c, dispatch_guard(c, self.source, operation, fresh):
            s,run=self._guard(c,run_id,token)
            row=c.execute('SELECT * FROM cleaner_write_operations WHERE account=? AND operation_id=?',(app.key,operation)).fetchone()
            if not row or row['state']!='prepared' or row['run_id']!=run_id or row['worker_token']!=token or row['worker_generation']!=self.generation:
                raise CleanerError('cas_lost','Кандидат не принадлежит исполнителю',409)
            versions=json.loads(row['versions']);before=json.loads(row['before_json']);expected=json.loads(row['expected_json']);additions=json.loads(row['additions']);removals=versions.get('removals',[])
            basis=dict(account=app.key,target=row['target'],run_id=run_id,before=before,expected=expected,additions=additions,versions=versions)
            if digest(basis)!=row['candidate_digest'] or expected!=sorted((set(before)|set(additions))-set(removals)) or not (additions or removals) or set(additions)&set(removals) or len(expected)>1000:
                raise CleanerError('candidate_changed','Кандидат изменён',409)
            if s['revision']!=versions['settings_revision'] or versions['rules_digest']!=app.rules_digest:raise CleanerError('settings_changed','Настройки изменились',409)
            if c.execute('SELECT 1 FROM cleaner_target_holds WHERE account=? AND target=?',(app.key,row['target'])).fetchone():raise CleanerError('target_hold','Цель приостановлена',409)
            if not fresh.complete or fresh.target.unsupported_reason or fresh.target!=Target(**versions['target']) or list(membership)!=versions['membership'] or sorted(fresh.minus)!=before:
                raise CleanerError('preflight_drift','Свежая цель изменилась',409)
            if versions.get('initial_empty_evidence')!=fresh.initial_empty_evidence:
                raise CleanerError('initial_empty_preflight_drift','Начальный допуск изменился',409)
            times=list(fresh.source_times.values())+[fresh.observed_at]
            if len(times)<4 or any(not 0<=(timestamp(app.clock())-timestamp(t)).total_seconds()<=self.preflight_max_age for t in times):raise CleanerError('preflight_stale','Предварительное чтение устарело',409)
            for item in versions['items']:
                if self._current(c,item)!=item:raise CleanerError('decision_changed','Версия решения изменилась',409)
                if item['source']=='archive_retirement' and item['query'] not in fresh.archived:
                    raise CleanerError('archive_not_confirmed','WB больше не подтверждает архивный статус',409)
                if item['action']=='exclude' and (fresh.queries.get(item['query']) not in {'active','statistics'} or 'statistics' not in fresh.sources.get(item['query'],())):raise CleanerError('candidate_not_observed','Исключение больше не подтверждено свежей статистикой',409)
                if item['action']=='return' and item['query'] not in fresh.minus:raise CleanerError('candidate_not_observed','Возврат больше не подтверждён WB',409)
            retired=sorted(r['query'] for r in versions['items'] if r['source']=='archive_retirement')
            archive=versions.get('archive_retirement',{})
            if retired and (archive.get('policy')!=ARCHIVE_POLICY or archive.get('queries')!=retired or not set(retired)<=set(archive.get('archived',[]))):
                raise CleanerError('archive_decision_invalid','Архивное основание кандидата изменилось',409)
            ids=self.registry.prepare_search_cluster_operation_in_transaction(c,operation_id=operation,account=app.account,target=fresh.target,
                queries=additions,returns=removals,created_at=app.clock(),before_at=fresh.observed_at,provenance=basis,
                actor=app.owner_username if versions['source'] in {'owner_decision','manual_rules_pilot'} else 'cleaner',source=versions['source'])
            for item in versions['items']:
                c.execute("UPDATE cleaner_write_items SET registry_item_id=?,state='dispatching' WHERE operation_id=? AND query_hash=?",(ids.get(item['query_hash']),operation,item['query_hash']))
            changed=c.execute("UPDATE cleaner_write_operations SET state='dispatching',dispatch_count=1,preflight_at=?,updated_at=? WHERE operation_id=? AND state='prepared' AND dispatch_count=0 AND worker_token=?",(fresh.observed_at,app.clock(),operation,token)).rowcount
            if changed!=1:raise CleanerError('cas_lost','Условный допуск потерян',409)
            c.execute('INSERT INTO cleaner_readback_jobs(operation_id,account) VALUES(?,?)',(operation,app.key))
            app._event(c,'dispatch_admitted',dict(target=row['target'],additions=len(additions),returns=len(removals),source=versions['source']),run_id=run_id,operation_id=operation)
            self.hook('before_seal',operation)
            self.session.seal(operation,row['target'],row['candidate_digest'],run_id=run_id)
            self.hook('before_commit',operation)
        self.session.committed(operation)
        self.hook('after_commit',operation)
        return expected

    def apply_target(self,run_id,token,snapshot,candidates):
        # Never silently drop a desired change from the one full-set plan.
        if not candidates:return None
        app=self.app;app.renew_lease(run_id,token,self.generation,phase='preparing',manual_only=self.manual_only)
        initial,membership=self.source.refresh_target(snapshot.target)
        if initial!=snapshot.target:raise CleanerError('target_changed','Состав цели изменился')
        op=self.prepare(run_id,token,snapshot,candidates,membership)
        if op is None:return None
        self.hook('after_prepare',op)
        try:
            app.renew_lease(run_id,token,self.generation,phase='preflight',manual_only=self.manual_only)
            target,members=self.source.refresh_target(snapshot.target)
            fresh=self.source.snapshot(target)
            app.renew_lease(run_id,token,self.generation,phase='waiting_rate_limit',manual_only=self.manual_only)
            slot=self.source.reserve_write() # all waits occur BEFORE the final CAS
            self.hook('before_admission',op)
            expected=self.admit(op,run_id,token,fresh,members)
        except CleanerError as exc:
            self._cancel(op,exc.code);raise
        self.hook('before_network',op)
        try:response=self.session.submit_once(op,lambda:self.source.set_minus_once(target,expected,slot))
        except (TimeoutError,ConnectionError,OSError):response=WriteResponse(None,0,'transport_ambiguous')
        self.hook('after_network',op)
        with app.store.transaction() as c:
            if response.status==200: state='submitted'
            elif response.status==400 and response.error=='validation_rejected': state='validation_rejected'
            elif response.status==401: state='unauthorized'
            elif response.status==403: state='forbidden'
            elif response.status==429: state='rate_limited'
            elif response.status is None or response.status>=500: state='transport_ambiguous'
            else: state='http_error'
            # Keep the write receipt distinct from all later get-minus evidence.
            # Raw error body is bounded and redacted by the adapter; events carry
            # only its safe classification, never its contents.
            evidence=dict(receipt=asdict(response))
            c.execute("UPDATE cleaner_write_operations SET state=?,evidence=?,updated_at=? WHERE operation_id=? AND state='dispatching'",(state,canonical(evidence),app.clock(),op))
            if response.retry_after:c.execute('UPDATE cleaner_readback_jobs SET retry_not_before=? WHERE operation_id=?',(plus_seconds(app.clock(),int(response.retry_after)+1),op))
            app._event(c,'write_response',dict(status=response.status,outcome=state),run_id=run_id,operation_id=op)
        self.hook('after_receipt',op)
        if response.status in {401,403}:raise CleanerError('unauthorized' if response.status==401 else 'forbidden','WB отказал всему аккаунту',403)
        return op


class CleanerReadback:
    def __init__(self,cleaner,source,*,generation,registry=None,hook=None):
        self.app,self.source,self.generation=cleaner,source,generation
        if source.account!=cleaner.account:raise CleanerError('account_mismatch','Источник другого аккаунта')
        from packages.application.search_cluster_cleaner_audit_transport import CleanerRegistryRouter
        self.registry=registry or CleanerRegistryRouter(cleaner.store)
        self.hook=hook or (lambda stage,op:None)

    def tick(self, *, operation_id=None):
        app=self.app;job=app.claim_readback(generation=self.generation,operation_id=operation_id)
        if not job:return None
        with app.store.read() as c:op=dict(c.execute('SELECT * FROM cleaner_write_operations WHERE operation_id=?',(job['operation_id'],)).fetchone())
        target=Target(**json.loads(op['versions'])['target'])
        try:
            minus,observed=self.source.read_minus(target)
            self.hook('after_readback',op['operation_id'])
            return self.record(job,minus,observed)
        except CleanerError as exc:
            delay=max(20,getattr(exc,'retry_after',0))
            return self.defer(job,exc.code,delay)
        except (TimeoutError,ConnectionError,OSError):
            return self.defer(job,'readback_unavailable',20)

    def _job(self,c,job):
        row=c.execute('SELECT * FROM cleaner_readback_jobs WHERE account=? AND operation_id=?',(self.app.key,job['operation_id'])).fetchone()
        if (not row or row['state']!='running' or row['worker_token']!=job['worker_token'] or not row['lease_expires_at']
                or timestamp(row['lease_expires_at'])<=timestamp(self.app.clock()) or self.app._settings(c)['generation']!=self.generation):raise CleanerError('lease_lost','Право сверки потеряно',409)
        return row

    def _retry(self,attempt):return 20 if attempt%3 else 300

    @staticmethod
    def _evidence(op,readback):
        previous=json.loads(op['evidence'])
        # Compatibility with the first D receipt shape: retain any old evidence
        # as the receipt instead of silently replacing it during migration.
        receipt=previous.get('receipt',previous)
        return dict(receipt=receipt,readback=readback)

    def _require_review(self,c,op,job,reason,readback):
        evidence=self._evidence(op,readback)
        c.execute("UPDATE cleaner_write_operations SET state='requires_review',evidence=?,updated_at=? WHERE operation_id=?",(canonical(evidence),self.app.clock(),op['operation_id']))
        c.execute("UPDATE cleaner_readback_jobs SET state='done',worker_token=NULL,lease_expires_at=NULL,retry_not_before=NULL WHERE operation_id=?",(op['operation_id'],))
        c.execute('INSERT OR IGNORE INTO cleaner_target_holds VALUES(?,?,?,?)',(self.app.key,op['target'],'readback_inconclusive',self.app.clock()))
        c.execute("UPDATE cleaner_run_targets SET state='partial',reason='readback_inconclusive' WHERE run_id=? AND target=?",(op['run_id'],op['target']))
        self.app._event(c,'readback_requires_review',dict(target=op['target'],reason=reason,attempt=job['attempts']),run_id=op['run_id'],operation_id=op['operation_id'])
        return dict(operation_id=op['operation_id'],state='requires_review',reason=reason)

    def defer(self,job,reason,delay):
        with self.app.store.transaction() as c:
            row=self._job(c,job)
            op=c.execute('SELECT * FROM cleaner_write_operations WHERE operation_id=?',(job['operation_id'],)).fetchone()
            readback=dict(status='unavailable',reason=reason,attempt=row['attempts'],observed_at=self.app.clock())
            if _known_validation_rejection(op) and row['attempts']>=MAX_VALIDATION_READBACK_ATTEMPTS:
                return self._require_review(c,op,row,reason,readback)
            c.execute("UPDATE cleaner_readback_jobs SET state='queued',worker_token=NULL,lease_expires_at=NULL,retry_not_before=? WHERE operation_id=?",(plus_seconds(self.app.clock(),int(max(delay,self._retry(row['attempts'])))+1),job['operation_id']))
            state=op['state'] if op['state'] in TYPED_OUTCOME_STATES else 'unresolved'
            c.execute("UPDATE cleaner_write_operations SET state=?,evidence=?,updated_at=? WHERE operation_id=? AND state IN('dispatching','submitted','unresolved','validation_rejected','rate_limited','unauthorized','forbidden','transport_ambiguous','http_error')",(state,canonical(self._evidence(op,readback)),self.app.clock(),job['operation_id']))
            self.app._event(c,'readback_deferred',dict(reason=reason,attempt=row['attempts']),run_id=op['run_id'],operation_id=job['operation_id'])
            return dict(operation_id=op['operation_id'],state=state,reason=reason)

    def record(self,job,minus,observed):
        app=self.app
        if len(minus)!=len(set(minus)):raise CleanerError('minus_duplicate_query','Неполный ответ')
        for q in minus:query_hash(q)
        if timestamp(observed)>timestamp(app.clock()):raise CleanerError('readback_clock','Время чтения в будущем')
        with app.store.transaction() as c:
            row=self._job(c,job)
            op=c.execute('SELECT * FROM cleaner_write_operations WHERE account=? AND operation_id=?',(app.key,job['operation_id'])).fetchone()
            if op['state'] not in READBACK_PENDING_STATES:raise CleanerError('readback_not_applicable','Операция уже завершена')
            if timestamp(observed)<timestamp(op['preflight_at']):raise CleanerError('readback_stale','Чтение старше допуска')
            versions=json.loads(op['versions']);before=set(json.loads(op['before_json']));expected=set(json.loads(op['expected_json']))
            added=set(json.loads(op['additions']));removed=set(versions.get('removals',[]));actual=set(minus)
            missing_old=sorted((before-removed)-actual);extra=sorted(actual-expected)
            present=sorted(added&actual);returned=sorted(removed-actual)
            missing=sorted(added-actual);still_excluded=sorted(removed&actual)
            readback_evidence=dict(status='read',minus=sorted(actual),missing_old=missing_old,extra=extra,
                present=present,returned=returned,missing=missing,still_excluded=still_excluded,observed_at=observed,attempt=row['attempts'])
            validation_rejected=_known_validation_rejection(op)
            if validation_rejected and actual==before:
                previously_confirmed=c.execute("SELECT count(*) FROM cleaner_write_items WHERE operation_id=? AND confirmed_at IS NOT NULL",(op['operation_id'],)).fetchone()[0]
                if previously_confirmed:
                    # A previous partial readback already made immutable registry
                    # facts.  A later return to `before` cannot rewrite those
                    # terminal confirmations into rejections.  Preserve them and
                    # close this inconsistent observation for manual resolution.
                    readback_evidence['previously_confirmed']=previously_confirmed
                    return self._require_review(c,op,row,'validation_readback_reverted_after_partial',readback_evidence)
                # WB explicitly rejected the full set.  Never credit additions
                # from a later read as this operation's success or try a subset.
                self.registry.reject_search_cluster_operation_in_transaction(c,operation_id=op['operation_id'],observed_at=observed,evidence=readback_evidence)
                c.execute("UPDATE cleaner_write_items SET state='rejected' WHERE operation_id=?",(op['operation_id'],))
                c.execute('INSERT OR IGNORE INTO cleaner_target_holds VALUES(?,?,?,?)',(app.key,op['target'],'known_validation_rejected',app.clock()))
                c.execute("UPDATE cleaner_run_targets SET state='partial',reason='known_validation_rejected' WHERE run_id=? AND target=?",(op['run_id'],op['target']))
                c.execute("UPDATE cleaner_write_operations SET state='rejected',updated_at=?,evidence=? WHERE operation_id=?",(app.clock(),canonical(self._evidence(op,readback_evidence)),op['operation_id']))
                c.execute("UPDATE cleaner_readback_jobs SET state='done',worker_token=NULL,lease_expires_at=NULL,retry_not_before=NULL WHERE operation_id=?",(op['operation_id'],))
                app._event(c,'write_rejected',dict(target=op['target'],reason='known_validation_rejected'),run_id=op['run_id'],operation_id=op['operation_id'])
                return dict(operation_id=op['operation_id'],state='rejected',confirmed=0,newly_confirmed=0,late=False,missing_old=missing_old,extra=extra)
            run=c.execute('SELECT * FROM cleaner_runs WHERE run_id=?',(op['run_id'],)).fetchone();late=bool(run['scan_finished_at'])
            previous={r[0] for r in c.execute("SELECT query_hash FROM cleaner_write_items WHERE operation_id=? AND confirmed_at IS NOT NULL",(op['operation_id'],))}
            facts=self.registry.confirm_search_cluster_items_in_transaction(c,operation_id=op['operation_id'],present_queries=actual,observed_at=observed,before_at=op['preflight_at'],evidence=readback_evidence)
            returned_hashes={query_hash(q) for q in returned}
            confirmed_hashes=set(facts)
            newly=confirmed_hashes-previous
            for qh in confirmed_hashes:
                c.execute("UPDATE cleaner_write_items SET state='confirmed',confirmed_at=coalesce(confirmed_at,?) WHERE operation_id=? AND query_hash=?",(observed,op['operation_id'],qh))
                c.execute("UPDATE cleaner_observations SET state=?,observed_state=? WHERE account=? AND target=? AND query_hash=?",
                          ('returned' if qh in returned_hashes else 'confirmed','not_excluded' if qh in returned_hashes else 'excluded',app.key,op['target'],qh))
            if missing_old or extra:
                created=app.clock()
                inserted=c.execute('INSERT OR IGNORE INTO cleaner_target_holds VALUES(?,?,?,?)',
                                   (app.key,op['target'],'readback_drift',created))
                if inserted.rowcount:
                    app._event(c,'readback_drift_hold_created',dict(target=op['target'],hold_created_at=created),
                               run_id=op['run_id'],operation_id=op['operation_id'])
            complete=actual==expected and not (missing_old or extra)
            if validation_rejected and not complete:
                # A 400 remains diagnostic evidence, but a readback that differs
                # from before has real state to reconcile and must retain the
                # normal facts/late-confirmation path.
                c.execute('INSERT OR IGNORE INTO cleaner_target_holds VALUES(?,?,?,?)',(app.key,op['target'],'validation_readback_partial',app.clock()))
                c.execute("UPDATE cleaner_run_targets SET state='partial',reason='validation_readback_partial' WHERE run_id=? AND target=?",(op['run_id'],op['target']))
            state='confirmed' if complete else (op['state'] if op['state'] in TYPED_OUTCOME_STATES else 'unresolved')
            c.execute('UPDATE cleaner_write_operations SET state=?,updated_at=?,evidence=? WHERE operation_id=?',(state,app.clock(),canonical(self._evidence(op,readback_evidence)),op['operation_id']))
            c.execute("UPDATE cleaner_readback_jobs SET state=?,worker_token=NULL,lease_expires_at=NULL,retry_not_before=? WHERE operation_id=?",('done' if complete else 'queued',None if complete else plus_seconds(app.clock(),self._retry(row['attempts'])),op['operation_id']))
            source=versions['source'];new_additions=len(newly-returned_hashes);new_returns=len(newly&returned_hashes)
            counts=dict(confirmed_automatic=new_additions if source=='automatic' else 0,confirmed_manual=new_additions if source=='owner_decision' else 0,
                        confirmed_pilot=new_additions if source=='manual_rules_pilot' else 0,returned=new_returns)
            app._event(c,'late_confirmation' if late else 'readback_result',dict(target=op['target'],state=state,late=late,**counts,missing=len(missing),still_excluded=len(still_excluded),missing_old=len(missing_old),extra=len(extra)),run_id=op['run_id'],operation_id=op['operation_id'])
            if complete:
                self._release_matching_drift(c,op,observed)
                unsettled=c.execute("SELECT 1 FROM cleaner_write_operations WHERE run_id=? AND state IN('prepared','dispatching','submitted','unresolved','validation_rejected','rate_limited','unauthorized','forbidden','transport_ambiguous','http_error','requires_review')",(op['run_id'],)).fetchone()
                if not unsettled and late:c.execute('UPDATE cleaner_runs SET settled_at=coalesce(settled_at,?) WHERE run_id=?',(app.clock(),op['run_id']))
            return dict(operation_id=op['operation_id'],state=state,confirmed=len(present),returned=len(returned),newly_confirmed=len(newly),late=late,missing_old=missing_old,extra=extra)


    def _release_matching_drift(self,c,op,observed,*,legacy_created_at=None,apply=True,repair_id=None):
        app=self.app
        hold=c.execute("SELECT created_at FROM cleaner_target_holds WHERE account=? AND target=? AND reason='readback_drift'",
                       (app.key,op['target'])).fetchone()
        if not hold:return False
        created=hold['created_at']
        if legacy_created_at is not None and legacy_created_at!=created:return False
        if (op['worker_generation']!=self.generation or op['dispatch_count']!=1 or not op['preflight_at']
                or not timestamp(op['preflight_at'])<=timestamp(created)<=timestamp(observed)):return False
        if c.execute("""SELECT 1 FROM cleaner_write_operations WHERE account=? AND target=? AND operation_id<>?
                        AND (created_at>=? OR updated_at>=?) LIMIT 1""",
                     (app.key,op['target'],op['operation_id'],op['created_at'],op['preflight_at'])).fetchone():return False
        if not c.execute("""SELECT 1 FROM cleaner_write_operations o JOIN cleaner_readback_jobs j USING(operation_id)
                            WHERE o.operation_id=? AND o.state='confirmed' AND j.account=o.account AND j.state='done'""",
                         (op['operation_id'],)).fetchone():return False
        items=c.execute('SELECT query,state,confirmed_at FROM cleaner_write_items WHERE operation_id=?',(op['operation_id'],)).fetchall()
        changed=set(json.loads(op['additions']))|set(json.loads(op['versions']).get('removals',[]))
        if not changed or changed!={i['query'] for i in items if i['state']=='confirmed' and i['confirmed_at']} or len(changed)!=len(items):return False
        events=c.execute("""SELECT kind,facts,created_at FROM cleaner_events WHERE account=? AND run_id=? AND operation_id=?
                            AND kind IN ('readback_drift_hold_created','readback_result','late_confirmation')
                            ORDER BY sequence""",(app.key,op['run_id'],op['operation_id'])).fetchall()
        owners=[json.loads(e['facts']) for e in events if e['kind']=='readback_drift_hold_created']
        if owners:
            if owners!=[dict(target=op['target'],hold_created_at=created)]:return False
        elif legacy_created_at is not None:
            # Old versions inserted the hold immediately before the first drift
            # receipt in one SQLite transaction. An ambiguous lineage stays held.
            drift=[e for e in events if e['kind'] in {'readback_result','late_confirmation'}
                   and (json.loads(e['facts']).get('extra') or json.loads(e['facts']).get('missing_old'))]
            if not drift or not 0<=(timestamp(drift[0]['created_at'])-timestamp(created)).total_seconds()<=1:return False
            if json.loads(drift[0]['facts']).get('target')!=op['target']:return False
            last=json.loads(events[-1]['facts'])
            if (events[-1]['kind']!='late_confirmation' or last.get('target')!=op['target'] or last.get('state')!='confirmed'
                    or any(last.get(k)!=0 for k in ('extra','missing','missing_old','still_excluded'))):return False
        else:return False
        if apply:
            cleared=c.execute("DELETE FROM cleaner_target_holds WHERE account=? AND target=? AND reason='readback_drift' AND created_at=?",
                              (app.key,op['target'],created))
            if cleared.rowcount!=1:return False
            app._event(c,'readback_drift_hold_reconciled',dict(target=op['target'],hold_created_at=created,observed_at=observed,
                       expected_sha256=digest(sorted(json.loads(op['expected_json']))),legacy=not owners,repair_id=repair_id),
                       run_id=op['run_id'],operation_id=op['operation_id'])
        return True

    def reconcile_legacy_drift(self,target,operation_id,hold_created_at,*,apply=False,repair_id=None,expected_digest=None):
        """Reconcile one exact hold using a fresh read of the full official minus list."""
        minus,observed=self.source.read_minus(target)
        app=self.app
        with (app.store.transaction() if apply else app.store.read()) as c:
            op=c.execute('SELECT * FROM cleaner_write_operations WHERE account=? AND target=? AND operation_id=?',
                         (app.key,target.key,operation_id)).fetchone()
            age=(timestamp(app.clock())-timestamp(observed)).total_seconds()
            if (not op or not 0<=age<=60 or app._settings(c)['generation']!=self.generation
                    or len(minus)!=len(set(minus)) or set(minus)!=set(json.loads(op['expected_json']))):return False
            expected=sorted(minus)
            recorded=json.loads(op['evidence']).get('readback') or {}
            if (recorded.get('status')!='read' or recorded.get('minus')!=expected
                    or expected_digest is not None and digest(expected)!=expected_digest):return False
            return self._release_matching_drift(c,op,observed,legacy_created_at=hold_created_at,apply=apply,repair_id=repair_id)
