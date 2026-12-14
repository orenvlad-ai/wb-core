"""Explicit, durable batch orchestration over the guarded one-target worker."""
from __future__ import annotations

from contextlib import nullcontext
import json
import time
from datetime import datetime,timezone

from packages.application.search_cluster_cleaner import BATCH_TERMINAL_STATES, batch_child_id
from packages.application.search_cluster_cleaner_batch_eligibility import eligibility_rows
from packages.application.search_cluster_cleaner_store import is_proven_local_contention
from packages.application.storage_registry import StorageRegistryError
from packages.contracts.search_cluster_cleaner import (
    CARD_LOOKUP_ERRORS, CleanerError, Principal, RETRYABLE_PREVIEW_CODES, RETRYABLE_READ_CODES,
)

CARD_EVIDENCE_CODES={'current_card_drift','current_card_semantics_unavailable','approved_card_source_mismatch'}
GLOBAL_STOP_CODES={'unauthorized','forbidden','account_mismatch','generation_conflict',
                   'manual_job_authority_mismatch','batch_authority_mismatch','manual_not_ready','manual_run_not_ready'}
READ_RETRY_DELAYS=(5*60,15*60,30*60,60*60,120*60)
READ_RETRY_POLL_GRACE=2*60


def _rejected_write_only(c, cleaner, job, frozen):
    """Allow unrelated pairs past a proven rejection, preserving this hold."""
    if (job.get('state')!='partial' or job.get('stage')!='finished' or job.get('can_recheck')
            or job.get('advert_id')!=frozen['advert_id'] or job.get('nm_id')!=frozen['nm_id']):return False
    run_id=job.get('write_run_id');target=f"{frozen['advert_id']}:{frozen['nm_id']}"
    run=c.execute('SELECT * FROM cleaner_runs WHERE account=? AND run_id=?',(cleaner.key,run_id)).fetchone()
    if (not run or run['kind']!='manual_apply' or run['trigger']!='manual_exact_candidates'
            or run['state']!='partial' or run['phase']!='finished' or not run['scan_finished_at']):return False
    refs=json.loads(run['targets'])
    if not refs or any(r.get('target')!=target or not r.get('decision_id') or not r.get('query_hash') for r in refs):return False
    hold=c.execute('SELECT reason FROM cleaner_target_holds WHERE account=? AND target=?',(cleaner.key,target)).fetchone()
    if not hold or hold['reason']!='known_validation_rejected':return False
    ops=c.execute('SELECT * FROM cleaner_write_operations WHERE account=? AND run_id=?',(cleaner.key,run_id)).fetchall()
    if not ops:return False
    proven=set()
    for op in ops:
        if op['target']!=target or op['state']!='rejected' or op['dispatch_count']!=1:return False
        readback=json.loads(op['evidence']).get('readback',{})
        if (readback.get('status')!='read' or readback.get('minus')!=sorted(json.loads(op['before_json']))
                or readback.get('missing_old')!=[] or readback.get('extra')!=sorted(set(json.loads(op['before_json']))-set(json.loads(op['expected_json'])))):return False
        items=c.execute('SELECT state,confirmed_at,decision_id,query_hash FROM cleaner_write_items WHERE operation_id=?',(op['operation_id'],)).fetchall()
        if not items or any(i['state']!='rejected' or i['confirmed_at'] is not None for i in items):return False
        proven.update((i['decision_id'],i['query_hash']) for i in items)
        rb=c.execute('SELECT state FROM cleaner_readback_jobs WHERE operation_id=?',(op['operation_id'],)).fetchone()
        event=c.execute("SELECT 1 FROM cleaner_events WHERE account=? AND run_id=? AND operation_id=? AND kind='write_rejected' AND json_extract(facts,'$.target')=? AND json_extract(facts,'$.reason')='known_validation_rejected'",(cleaner.key,run_id,op['operation_id'],target)).fetchone()
        if not rb or rb['state']!='done' or not event:return False
    return proven=={(r['decision_id'],r['query_hash']) for r in refs}


def _drift_only_scan(c, cleaner, job:dict, frozen:dict,*,_events=None) -> dict|None:
    """Prove that this child only observed external drift and never wrote WB.

    A complete scan can still be partial because a previously excluded phrase
    disappeared from WB minus. Its target hold remains in place. This proof is
    for advancing an unrelated batch pair, never for clearing that hold.
    """
    if (job.get('state')!='failed' or job.get('stage')!='finished' or job.get('can_recheck')
            or job.get('write_run_id') or job.get('advert_id')!=frozen['advert_id']
            or job.get('nm_id')!=frozen['nm_id']):return None
    run_id=job.get('scan_run_id')
    if not run_id:return None
    target=f"{frozen['advert_id']}:{frozen['nm_id']}"
    run=c.execute('SELECT * FROM cleaner_runs WHERE account=? AND run_id=?',(cleaner.key,run_id)).fetchone()
    if (not run or run['kind']!='scan' or run['trigger']!='manual_exact' or run['state']!='partial'
            or run['phase']!='finished' or not run['scan_finished_at'] or run['reason']
            or json.loads(run['targets'])!=[dict(target=target,advert_id=frozen['advert_id'],nm_id=frozen['nm_id'])]):return None
    rows=c.execute('SELECT target,state,complete,reason FROM cleaner_run_targets WHERE run_id=?',(run_id,)).fetchall()
    if (len(rows)!=1 or rows[0]['target']!=target or rows[0]['state']!='partial'
            or rows[0]['complete']!=1 or rows[0]['reason']!='external_state_drift'):return None
    summary=json.loads(run['summary'])
    if (summary.get('pairs')!=1 or not summary.get('dry_run')
            or any(summary.get(field)!=0 for field in ('profile_required','excluded_not_executed',
                'unresolved_operations','requires_review_operations','rejected_not_executed'))):return None
    hold=c.execute('SELECT reason FROM cleaner_target_holds WHERE account=? AND target=?',(cleaner.key,target)).fetchone()
    if not hold or hold['reason']!='external_state_drift':return None
    prepared=(c.execute("SELECT 1 FROM cleaner_events WHERE account=? AND kind='manual_apply_prepared' AND json_extract(facts,'$.scan_run_id')=?",(cleaner.key,run_id)).fetchone()
              if _events is None else run_id in _events['prepared_scans'])
    if (c.execute('SELECT 1 FROM cleaner_write_operations WHERE account=? AND run_id=?',(cleaner.key,run_id)).fetchone() or prepared):return None
    events=(c.execute("SELECT facts FROM cleaner_events WHERE account=? AND run_id=? AND kind='external_state_drift' ORDER BY sequence",
                     (cleaner.key,run_id)).fetchall() if _events is None else
            [e for e in _events['runs'].get(run_id,[]) if e['kind']=='external_state_drift'])
    if not events:return None
    phrases=[];seen=set()
    for event in events:
        facts=json.loads(event['facts']);query_identity=facts.get('query_hash')
        if facts.get('target')!=target or not isinstance(query_identity,str):return None
        if query_identity in seen:continue  # Both drift detectors may report one exact phrase.
        seen.add(query_identity)
        observed=c.execute('''SELECT o.query,o.state,o.query_hash,d.verdict,d.rule_id,d.reason,d.source
            FROM cleaner_observations o LEFT JOIN cleaner_auto_decisions d ON d.decision_id=o.decision_id
            WHERE o.account=? AND o.target=? AND o.query_hash=?''',(cleaner.key,target,query_identity)).fetchone()
        if not observed or observed['state']!='external_state_drift':return None
        phrases.append(dict(observed))
    return dict(target=target,queries=phrases,scan_run_id=run_id)


def _drift_item_update(job:dict,proof:dict) -> dict:
    return dict(state='skipped',stage='finished',job_id=job['job_id'],
                error_code='external_state_drift',
                error='Список исключений WB изменился; эта пара оставлена на разборе без новой отправки',
                review_required=True,drift_queries=proof['queries'])


def _terminal_drift_resume_plan(c,cleaner,batch_id:str,actor:str,actor_authority:str|None=None,*,_events=None) -> dict|None:
    """Read-only CAS precondition for resuming one exact terminal batch tail."""
    request=c.execute("SELECT actor FROM cleaner_requests WHERE account=? AND request_id=? AND route='manual-batches'",
                      (cleaner.key,batch_id)).fetchone()
    if not request or request['actor']!=actor:return None
    rows=c.execute("SELECT facts FROM cleaner_events WHERE account=? AND kind LIKE 'self_service_batch_%' AND json_extract(facts,'$.batch_id')=? ORDER BY sequence",
                   (cleaner.key,batch_id)).fetchall()
    if not rows:return None
    original=json.loads(rows[0]['facts']);latest=json.loads(rows[-1]['facts'])
    items=original.get('items');updates=latest.get('item_updates')
    if (not isinstance(items,list) or not items or not isinstance(updates,dict)
            or latest.get('state') not in {'partial','failed'} or latest.get('stage')!='finished'
            or latest.get('current_index')!=len(items)):return None
    newest=c.execute("SELECT facts FROM cleaner_events WHERE account=? AND kind='self_service_batch_requested' ORDER BY sequence DESC LIMIT 1",
                     (cleaner.key,)).fetchone()
    settings=cleaner._settings(c)
    if (not newest or json.loads(newest['facts']).get('batch_id')!=batch_id
            or original.get('actor')!=actor or original.get('account_key')!=cleaner.key
            or (actor_authority is not None and original.get('actor_authority','configured_owner')!=actor_authority)
            or original.get('generation')!=settings['generation'] or settings['enabled'] or not settings['baseline_ready']
            or c.execute("SELECT 1 FROM cleaner_runs WHERE account=? AND state IN('queued','accepted','running')",(cleaner.key,)).fetchone()):return None
    failed=[index for index in range(len(items)) if updates.get(str(index),{}).get('state')=='failed']
    if len(failed)!=1:return None
    index=failed[0]
    if (any(updates.get(str(i),{}).get('state') not in {'complete','no_change','skipped'}
            or updates[str(i)].get('error_code')=='not_started_after_failure' for i in range(index))
            or any(updates.get(str(i),{})!={'state':'skipped','stage':'not_started',
                     'error_code':'not_started_after_failure','error':'Предыдущая пара не завершилась'}
                   for i in range(index+1,len(items)))):return None
    latest_job=c.execute("SELECT facts FROM cleaner_events WHERE account=? AND kind='self_service_requested' ORDER BY sequence DESC LIMIT 1",
                         (cleaner.key,)).fetchone()
    if not latest_job or json.loads(latest_job['facts']).get('job_id')!=batch_child_id(batch_id,index):return None
    for earlier in range(index):
        earlier_id=batch_child_id(batch_id,earlier)
        prior=c.execute("SELECT outcome FROM cleaner_requests WHERE account=? AND actor=? AND request_id=? AND route='manual-clean'",
                        (cleaner.key,actor,earlier_id)).fetchone()
        update=updates[str(earlier)]
        if update['state']=='skipped':
            if prior:return None
            continue
        if not prior:return None
        outcome=json.loads(prior['outcome'])
        if (outcome.get('batch_id')!=batch_id or outcome.get('batch_index')!=earlier
                or outcome.get('advert_id')!=items[earlier]['advert_id']
                or outcome.get('nm_id')!=items[earlier]['nm_id']):return None
        prior_event=(c.execute("SELECT facts FROM cleaner_events WHERE account=? AND kind LIKE 'self_service_%' AND json_extract(facts,'$.job_id')=? ORDER BY sequence DESC LIMIT 1",
                              (cleaner.key,earlier_id)).fetchone() if _events is None else
                     next(iter(reversed(_events['jobs'].get(earlier_id,[]))),None))
        if not prior_event:return None
        prior_facts=json.loads(prior_event['facts'])
        if prior_facts.get('state')!=update['state'] or prior_facts.get('can_recheck'):return None
    job_id=batch_child_id(batch_id,index)
    child_request=c.execute("SELECT outcome FROM cleaner_requests WHERE account=? AND actor=? AND request_id=? AND route='manual-clean'",
                            (cleaner.key,actor,job_id)).fetchone()
    if not child_request:return None
    outcome=json.loads(child_request['outcome'])
    if (outcome.get('batch_id')!=batch_id or outcome.get('batch_index')!=index
            or outcome.get('advert_id')!=items[index]['advert_id'] or outcome.get('nm_id')!=items[index]['nm_id']):return None
    child_event=(c.execute("SELECT facts FROM cleaner_events WHERE account=? AND kind LIKE 'self_service_%' AND json_extract(facts,'$.job_id')=? ORDER BY sequence DESC LIMIT 1",
                          (cleaner.key,job_id)).fetchone() if _events is None else
                 next(iter(reversed(_events['jobs'].get(job_id,[]))),None))
    if not child_event:return None
    job=dict(outcome,**json.loads(child_event['facts']))
    if job.get('job_id')!=job_id or job.get('batch_id')!=batch_id or job.get('batch_index')!=index:return None
    proof=_drift_only_scan(c,cleaner,job,items[index],_events=_events)
    if not proof:return None
    for later in range(index+1,len(items)):
        child_id=batch_child_id(batch_id,later)
        if c.execute("SELECT 1 FROM cleaner_requests WHERE account=? AND request_id=? AND route='manual-clean'",
                     (cleaner.key,child_id)).fetchone():return None
    return dict(index=index,job=job,proof=proof,previous=latest)


def _child(cleaner, owner, batch_id: str, index: int, frozen:dict,*,_conn=None,_events=None):
    job_id=batch_child_id(batch_id,index)
    with nullcontext(_conn) if _conn is not None else cleaner.store.read() as c:
        request=c.execute("SELECT outcome FROM cleaner_requests WHERE account=? AND actor=? AND request_id=? AND route='manual-clean'",
                         (cleaner.key,owner.username.strip().casefold(),job_id)).fetchone()
    if not request:return None
    outcome=json.loads(request['outcome'])
    if (outcome.get('batch_id')!=batch_id or outcome.get('batch_index')!=index
            or outcome.get('advert_id')!=frozen['advert_id'] or outcome.get('nm_id')!=frozen['nm_id']):
        raise CleanerError('batch_child_collision','Сохранённое задание не принадлежит этой группе',409)
    job=cleaner.manual_job(job_id,owner,_conn=_conn,_events=_events)
    if (job.get('batch_id')!=batch_id or job.get('batch_index')!=index
            or job.get('advert_id')!=frozen['advert_id'] or job.get('nm_id')!=frozen['nm_id']):
        raise CleanerError('batch_child_collision','Журнал задания не соответствует группе',409)
    return job


def _batch_events(conn,account,batch_id,count):
    """Bounded event prefetch for one public batch projection, never a cache."""
    result=dict(account=account,jobs={},runs={},prepared_scans=set())
    job_ids=[batch_child_id(batch_id,i) for i in range(count)]
    if not job_ids:return result
    run_ids=set()
    for row in conn.execute("""SELECT outcome FROM cleaner_requests WHERE account=? AND route='manual-clean'
            AND request_id IN (SELECT value FROM json_each(?))""",(account,json.dumps(job_ids))):
        initial=json.loads(row['outcome'])
        run_ids.update(v for v in (initial.get('run_id'),initial.get('scan_run_id'),initial.get('write_run_id')) if v)
    for row in conn.execute("""SELECT run_id,kind,created_at,facts FROM cleaner_events
            WHERE account=? AND kind LIKE 'self_service_%'
            AND json_extract(facts,'$.job_id') IN (SELECT value FROM json_each(?))
            ORDER BY json_extract(facts,'$.job_id') DESC,sequence""",
            (account,json.dumps(job_ids))):
        event=dict(row);facts=json.loads(event['facts'])
        result['jobs'].setdefault(facts['job_id'],[]).append(event)
        run_ids.update(v for v in (event['run_id'],facts.get('scan_run_id'),facts.get('write_run_id')) if v)
    if run_ids:
        ids=json.dumps(sorted(run_ids))
        # The former OR plus global ORDER BY forced a walk of every event
        # for this account. Only relative ordering within a run is observable.
        for row in conn.execute("""SELECT run_id,kind,created_at,facts FROM cleaner_events
                WHERE account=? AND run_id IN (SELECT value FROM json_each(?))
                AND kind IN ('late_confirmation','initial_empty_basis','partial_snapshot_preview','external_state_drift')
                ORDER BY run_id,sequence""",(account,ids)):
            result['runs'].setdefault(row['run_id'],[]).append(dict(row))
        for row in conn.execute("""SELECT json_extract(facts,'$.scan_run_id') FROM cleaner_events
                WHERE account=? AND kind='manual_apply_prepared'
                AND json_extract(facts,'$.scan_run_id') IN (SELECT value FROM json_each(?))""",(account,ids)):
            result['prepared_scans'].add(row[0])
    return result


def batch_status(cleaner,batch_id:str,principal:Principal,*,_prefetch=True) -> dict:
    # One read snapshot keeps the prefetched events and current item proofs
    # consistent. No network or mutation occurs while it is held.
    with cleaner.store.read() as conn:
        conn.execute('BEGIN')
        try:return _batch_status(cleaner,batch_id,principal,conn,prefetch=_prefetch)
        finally:conn.rollback()


def _batch_status(cleaner,batch_id,principal,conn,*,prefetch=True):
    saved=cleaner.manual_batch_snapshot(batch_id,principal,_conn=conn)
    event_facts=_batch_events(conn,cleaner.key,batch_id,len(saved['items'])) if prefetch else None
    items=[]
    for index,frozen in enumerate(saved['items']):
        update=saved['item_updates'].get(str(index),{})
        try:job=_child(cleaner,principal,batch_id,index,frozen,_conn=conn,_events=event_facts)
        except CleanerError as exc:
            if exc.code!='batch_child_collision':raise
            job=None
            update=dict(update,state='failed',stage='finished',error_code=exc.code,error=str(exc))
        proof=None
        if job and job['state']=='failed':
            with nullcontext(conn) as c:proof=_drift_only_scan(c,cleaner,job,frozen,_events=event_facts)
        state=update.get('state') or (job['state'] if job else 'queued')
        error_code=update.get('error_code') or (job.get('error_code') if job else None)
        if error_code=='scan_incomplete' and update.get('error') in CARD_EVIDENCE_CODES:
            # Old immutable events retain their code, while readback shows the cause.
            error_code=update['error']
        row=dict(index=index,**frozen,selected_status=frozen['status'],state=state,
                 stage=update.get('stage') or (job.get('stage') if job else 'queued'),
                 job_id=job.get('job_id') if job else None,
                 write_run_id=job.get('write_run_id') if job else None,
                 error=(_drift_item_update(job,proof)['error'] if proof else update.get('error') or (job.get('error') if job else None)),
                 error_code=('external_state_drift' if proof else error_code),
                 next_retry_at=(datetime.fromtimestamp(update['next_retry_at'],timezone.utc).isoformat()
                                if update.get('state')=='retry_wait' and update.get('next_retry_at') else None),
                 retry_attempt=update.get('attempt') if update.get('state')=='retry_wait' else None,
                 result=update.get('result') or (job.get('result') if job else None),
                 can_recheck=bool(job and job.get('can_recheck')),
                 review_required=bool(update.get('review_required') or proof),
                 drift_queries=update.get('drift_queries') or (proof['queries'] if proof else []),
                 new_checked=None,checked_total=None,confirmed_excluded=None,returned=None,allowed=None,
                 controversial=None,unchanged=None,review_count=None,deferred_count=None,
                 pending_count=None,not_sent_count=None,delivery_state='unknown',already_excluded=None)
        lookup_code = (job.get('retry_cause') or job.get('error_code')) if job else None
        lookup_message = CARD_LOOKUP_ERRORS.get(lookup_code)
        if lookup_message and error_code in {'read_retry_exhausted', 'write_retry_exhausted'}:
            row['error'] = f'{lookup_message}. Время повторной проверки истекло. Проверьте эту пару.'
        elif state == 'retry_wait' and error_code in CARD_LOOKUP_ERRORS:
            row['error'] = CARD_LOOKUP_ERRORS[error_code] + '. Ожидаем повторной проверки.'
        if job and job.get('scan_minus_known') is False:
            row.update(minus_known=False,observed_only=job.get('observed_only'),
                       preliminary_allow=sum(item.get('verdict')=='allow' for item in job.get('scan_decisions',[])),
                       preliminary_exclude=sum(item.get('verdict')=='exclude' for item in job.get('scan_decisions',[])),
                       preliminary_review=sum(item.get('verdict')=='review' for item in job.get('scan_decisions',[])),
                       blocked_write_reason='minus_pair_omitted')
        if job:
            with nullcontext(conn) as c:
                scan=c.execute("SELECT state,summary FROM cleaner_runs WHERE account=? AND run_id=?",(cleaner.key,job['scan_run_id'])).fetchone()
            if scan and (scan['state']=='complete' or proof):
                counts=json.loads(scan['summary'])
                if scan['state']=='complete' and counts.get('recovered_manual') and counts.get('checked_total') is None:
                    target=conn.execute("SELECT counters FROM cleaner_run_targets WHERE run_id=? AND target=? AND state='done' AND complete=1 AND reason=''",
                                        (job['scan_run_id'],f"{frozen['advert_id']}:{frozen['nm_id']}")).fetchone()
                    if target:
                        target_counters=json.loads(target['counters'])
                        for key in ('checked_total','would_return','controversial'):
                            if counts.get(key) is None and type(target_counters.get(key)) is int:counts[key]=target_counters[key]
                row['new_checked']=counts.get('new_checked')
                row['checked_total']=counts.get('checked_total')
                row['allowed']=counts.get('allow')
                row['controversial']=counts.get('controversial')
                row['review_count']=counts.get('review')
                row['deferred_count']=counts.get('excluded_not_executed')
                decisions=job.get('scan_decisions',[])
                row['already_excluded']=sum(1 for d in decisions if d['state'] in {'already_excluded','observed_excluded'})
            if job.get('write_run_id'):
                run=cleaner.run_detail(job['write_run_id'],principal,_conn=conn,_events=event_facts)
                phrases=run['phrases']
                active=[op for op in run['write_operations'] if op['state']!='cancelled_before_send']
                written_queries={p['query'] for p in phrases}
                if row['already_excluded'] is not None:
                    row['already_excluded']=sum(1 for d in job.get('scan_decisions',[])
                                                if d['state'] in {'already_excluded','observed_excluded'} and d['query'] not in written_queries)
                row['confirmed_excluded']=sum(1 for p in phrases if p['state']=='confirmed' and p['confirmed_at'] and p.get('action')!='return')
                row['returned']=sum(1 for p in phrases if p['state']=='confirmed' and p['confirmed_at'] and p.get('action')=='return')
                unresolved=sum(1 for p in phrases if p['state'] not in {'confirmed','rejected'} or
                               (p['state']=='confirmed' and not p['confirmed_at']))
                if any(op['state'] in {'dispatching','submitted','unresolved','validation_rejected','rate_limited',
                                      'unauthorized','forbidden','transport_ambiguous','http_error','requires_review'} for op in active):
                    row['delivery_state']='wb_pending';row['pending_count']=unresolved;row['not_sent_count']=0
                elif active and all(op['state']=='confirmed' for op in active) and not unresolved:
                    row['delivery_state']='confirmed';row['pending_count']=0;row['not_sent_count']=0
                elif active and all(op['state']=='prepared' for op in active):
                    # SQLite has no committed dispatch right. An external seal
                    # still needs recovery proof before claiming no WB send.
                    row['delivery_state']='local_prepared';row['pending_count']=0;row['not_sent_count']=unresolved
                elif not active and unresolved and any(op['state']=='cancelled_before_send' for op in run['write_operations']):
                    row['delivery_state']='not_sent';row['pending_count']=0;row['not_sent_count']=unresolved
                elif (not active and unresolved and run['state']=='stopped'
                        and run.get('reason')=='batch_write_wait'):
                    # Parking required the exact no-dispatch + closed-guard
                    # proof in the same transaction as the stopped run.
                    row['delivery_state']='not_sent';row['pending_count']=0;row['not_sent_count']=unresolved
            elif job['state'] in {'no_change','complete'}:
                row['confirmed_excluded']=0
                row['returned']=0
                row['pending_count']=0
                row['not_sent_count']=0
            if row['checked_total'] is not None:
                written_queries={p['query'] for p in phrases} if job.get('write_run_id') else set()
                row['unchanged']=sum(1 for d in job.get('scan_decisions',[])
                                     if d.get('desired') in {'excluded','allowed'}
                                     and d.get('before')==d['desired'] and not d.get('controversial')
                                     and not d.get('technical_reason') and d['query'] not in written_queries)
        items.append(row)
    done={'complete','no_change','partial','failed','skipped'}
    not_started=lambda item:item['stage']=='not_started' or item['error_code']=='not_started_after_failure'
    counts={name:sum(item['state']==name and not not_started(item) and not item['review_required'] for item in items)
            for name in done}
    not_started_count=sum(not_started(item) for item in items)
    waiting=[item for item in items if item['state']=='retry_wait']
    try:
        principal.require_owner(cleaner.owner_username)
        with nullcontext(conn) as c:resume=_terminal_drift_resume_plan(c,cleaner,batch_id,principal.username.strip().casefold(),
            'bootstrap_operator' if principal.site_owner else 'configured_owner',_events=event_facts)
    except CleanerError:resume=None
    current_index=saved['current_index']
    current=items[current_index] if type(current_index) is int and 0<=current_index<len(items) and saved['state'] not in BATCH_TERMINAL_STATES else None
    return dict(batch_id=batch_id,state=saved['state'],stage=saved['stage'],onboarding=saved['onboarding'],
                preparing_count=len((saved['preparation'] or {}).get('targets',[])) if saved['stage']=='preparing' else 0,
                selected_categories=saved['selected_categories'],selected_count=len(items),
                done_count=sum(item['state'] in done and not item['can_recheck'] and not not_started(item) for item in items),confirmed_count=counts['complete'],
                completed_count=counts['complete']+counts['no_change'],
                no_change_count=counts['no_change'],partial_count=counts['partial'],failed_count=counts['failed'],
                skipped_count=counts['skipped'],not_started_count=not_started_count,
                waiting_count=len(waiting),next_retry_at=min((item['next_retry_at'] for item in waiting),default=None),
                held_count=sum(item['review_required'] for item in items),
                can_resume=bool(resume),resume_index=resume['index'] if resume else None,current_index=current_index,
                current_target={k:current[k] for k in ('advert_id','nm_id','campaign_name','product_title')} if current else None,
                created_at=saved['created_at'],updated_at=saved['updated_at'],
                error=saved['error'],error_code=saved['error_code'],items=items)


def batch_item_detail(cleaner,batch_id:str,index:int,principal:Principal) -> dict:
    status=batch_status(cleaner,batch_id,principal)
    if index<0 or index>=len(status['items']):raise CleanerError('not_found','Пара не найдена',404)
    item=status['items'][index]
    try:job=_child(cleaner,principal,batch_id,index,status['items'][index])
    except CleanerError as exc:
        if exc.code!='batch_child_collision':raise
        job=None
    run=cleaner.run_detail(job['write_run_id'],principal) if job and job.get('write_run_id') else None
    return dict(item=item,job=job,run=run)


class BatchCleanerCoordinator:
    def __init__(self,cleaner,*,generation:str,source_factory=None,fixture_admission=None,bootstrap_owner_username:str='',now=time.time,project_result:bool=True,preparation=None):
        self.cleaner=cleaner
        self.generation=generation
        self.source_factory=source_factory
        self.fixture_admission=fixture_admission
        self.bootstrap_owner_username=bootstrap_owner_username.strip().casefold()
        self.now=now
        self.project_result=project_result
        self.preparation=preparation
        self.owner=Principal(cleaner.owner_username,True,True,True)

    def _result(self,batch_id):
        # The background worker ignores the public projection. Its state
        # transitions and exact current-child checks have already completed.
        return batch_status(self.cleaner,batch_id,self.owner) if self.project_result else None

    def _actor_for_batch(self,batch_id:str) -> Principal:
        with self.cleaner.store.read() as c:
            request=c.execute("SELECT actor FROM cleaner_requests WHERE account=? AND request_id=? AND route='manual-batches'",
                              (self.cleaner.key,batch_id)).fetchone()
            initial=c.execute("SELECT facts FROM cleaner_events WHERE account=? AND kind='self_service_batch_requested' AND json_extract(facts,'$.batch_id')=? ORDER BY sequence LIMIT 1",
                              (self.cleaner.key,batch_id)).fetchone()
        if not request or not initial:raise CleanerError('batch_authority_missing','Владелец группы не подтверждён',409)
        facts=json.loads(initial['facts']);actor=request['actor']
        if (facts.get('actor')!=actor or facts.get('account_key',self.cleaner.key)!=self.cleaner.key
                or facts.get('generation',self.generation)!=self.generation):
            raise CleanerError('batch_authority_mismatch','Владелец группы изменился',409)
        authority=facts.get('actor_authority','configured_owner')
        if authority=='bootstrap_operator':
            if not self.bootstrap_owner_username or actor!=self.bootstrap_owner_username:
                raise CleanerError('batch_authority_mismatch','Владелец группы изменился',409)
            return Principal(actor,True,True,True,site_owner=True)
        if authority!='configured_owner' or actor!=self.cleaner.owner_username.strip().casefold():
            raise CleanerError('batch_authority_mismatch','Владелец группы изменился',409)
        return Principal(actor,True,True,True)

    def pending_batches(self) -> list[str]:
        with self.cleaner.store.read() as c:
            from packages.application.change_registry_search_cluster import bidirectional_ready
            if not bidirectional_ready(c):return []
            from packages.application.search_cluster_cleaner_indexes import pending_commands
            return pending_commands(c, self.cleaner.key, batches=True)

    def waiting_only(self) -> bool:
        ids=self.pending_batches()
        if not ids:return False
        for batch_id in ids:
            actor=self._actor_for_batch(batch_id)
            batch=self.cleaner.manual_batch_snapshot(batch_id,actor)
            if batch['state']!='retry_wait' or any(
                    update.get('state')=='retry_wait' and update.get('next_retry_at',0)<=self.now()
                    for update in batch['item_updates'].values()):return False
        return True

    def _exact_eligibility(self,item:dict,*,managed=False) -> dict:
        if self.source_factory is None:
            from packages.adapters.search_cluster_cleaner_wb import CleanerWbSource
            source=CleanerWbSource.from_env(self.cleaner.account)
        else:source=self.source_factory()
        targets,missing=source._adverts([item['advert_id']],source.monotonic()+120,strict=False)
        if missing and missing!=['adverts_missing:'+str(item['advert_id'])]:
            raise CleanerError('campaign_catalog_incomplete','WB вернул неполную кампанию',409)
        if managed and (len(targets)!=1 or targets[0].status!=9 or not source.search_only(targets[0])):
            raise CleanerError('target_changed','У кампании изменились товар, статус или зона показов',409)
        rows=eligibility_rows(self.cleaner,self.generation,targets,fixture_admission=self.fixture_admission)
        row=next((r for r in rows if r['advert_id']==item['advert_id'] and r['nm_id']==item['nm_id']),None)
        if row is None:raise CleanerError('campaign_sku_missing','Пара больше не найдена в кампании WB',409)
        return row

    def _stop(self,batch:dict,index:int,*,code:str,message:str,item_state:str='failed',job_id:str|None=None) -> None:
        updates=dict(batch['item_updates'])
        updates[str(index)]=dict(state=item_state,stage='finished',error_code=code,error=message,
                                 **({'job_id':job_id} if job_id else {}))
        for key,prior in list(updates.items()):
            if prior.get('state')=='retry_wait':
                updates[key]=dict(state='partial',stage='finished',job_id=prior.get('job_id'),
                                  error_code='batch_stopped_after_'+code,
                                  error='Повторное чтение отменено: '+message)
        for later in range(index+1,len(batch['items'])):
            if str(later) not in updates:
                updates[str(later)]=dict(state='skipped',stage='not_started',error_code='not_started_after_failure',error='Предыдущая пара не завершилась')
        earlier=any(v.get('state') in {'complete','no_change','partial'} or
                    v.get('state')=='skipped' and v.get('stage')=='finished' for v in updates.values())
        self.cleaner.record_manual_batch(batch['batch_id'],state='partial' if earlier else 'failed',stage='finished',
                                         current_index=len(batch['items']),item_updates=updates,error_code=code,error=message)

    def _deferred_count(self,child:dict) -> int:
        with self.cleaner.store.read() as c:
            scan=c.execute("SELECT state,summary FROM cleaner_runs WHERE account=? AND run_id=?",
                           (self.cleaner.key,child['scan_run_id'])).fetchone()
        if not scan or scan['state']!='complete':return 0
        return int(json.loads(scan['summary']).get('excluded_not_executed') or 0)

    def _failed_scan_without_write(self,child:dict,item:dict) -> str|None:
        """Only a terminal exact scan with no write run can be isolated."""
        if (child.get('stage')!='finished' or child.get('write_run_id') or
                not child.get('scan_run_id') or child.get('can_recheck')):return None
        with self.cleaner.store.read() as c:
            run=c.execute('SELECT * FROM cleaner_runs WHERE account=? AND run_id=?',
                          (self.cleaner.key,child['scan_run_id'])).fetchone()
            if not run or run['state'] not in {'stopped','partial','failed'}:return None
            if c.execute('SELECT 1 FROM cleaner_write_operations WHERE account=? AND run_id=? LIMIT 1',
                         (self.cleaner.key,child['scan_run_id'])).fetchone():return None
            target_key=f"{item['advert_id']}:{item['nm_id']}"
            target=c.execute('SELECT * FROM cleaner_run_targets WHERE run_id=? AND target=?',
                             (child['scan_run_id'],target_key)).fetchone()
            if child.get('state')=='partial':
                # Only this read-only omission may advance as a terminal partial.
                # Other partial/ambiguous writes retain the existing batch stop.
                if (child.get('error_code')!='minus_pair_omitted' or child.get('advert_id')!=item['advert_id']
                        or child.get('nm_id')!=item['nm_id'] or run['kind']!='scan' or run['trigger']!='manual_exact'
                        or run['state']!='partial' or run['phase']!='finished' or not run['scan_finished_at']
                        or run['reason'] or json.loads(run['targets'])!=[dict(target=target_key,advert_id=item['advert_id'],nm_id=item['nm_id'])]
                        or not target or target['complete']!=0 or target['state']!='partial'
                        or target['reason']!='minus_pair_omitted'
                        or c.execute('SELECT count(*) FROM cleaner_run_targets WHERE run_id=?',(child['scan_run_id'],)).fetchone()[0]!=1
                        or c.execute("SELECT 1 FROM cleaner_events WHERE account=? AND kind='manual_apply_prepared' AND json_extract(facts,'$.scan_run_id')=?",
                                     (self.cleaner.key,child['scan_run_id'])).fetchone()):return None

            return str(target['reason'] or child.get('error_code') or 'scan_incomplete') if target else str(child.get('error_code') or 'scan_incomplete')

    def _advance_unavailable(self,batch:dict,index:int,*,code:str,message:str,job_id:str|None=None) -> dict:
        self.cleaner.record_manual_batch(batch['batch_id'],state='running',stage='next_target',current_index=index+1,
            error=None,error_code=None,item_update=(index,dict(state='partial',stage='finished',job_id=job_id,
                error_code=code,error=message,review_required=False)))
        return self._result(batch['batch_id'])

    def _defer_read(self,batch:dict,index:int,*,code:str,message:str,job_id:str|None=None) -> dict:
        attempts=dict(batch.get('read_retry_attempts') or {})
        started=dict(batch.get('read_retry_started_at') or {})
        prior=int(attempts.get(str(index),0))
        now=self.now()
        first=float(started.setdefault(str(index),now))
        if now>first+READ_RETRY_DELAYS[-1]+READ_RETRY_POLL_GRACE:
            return self._advance_unavailable(batch,index,code='read_retry_exhausted',
                message=('Срок повтора локального запуска истёк; чтение не было запущено' if code=='local_not_submitted_retry'
                         else f'Время повторного чтения WB истекло ({code})'),job_id=job_id)
        next_window=next((number for number in range(prior+1,len(READ_RETRY_DELAYS)+1)
                          if first+READ_RETRY_DELAYS[number-1]>now),None)
        if next_window is None and prior==0:
            next_window=len(READ_RETRY_DELAYS)  # Long sibling processing: one final due retry.
        if next_window is None:
            return self._advance_unavailable(batch,index,code='read_retry_exhausted',
                message=('Локальный запуск не восстановился; попытки исчерпаны' if code=='local_not_submitted_retry'
                         else f'Чтение WB не восстановилось ({code}); попытки исчерпаны'),job_id=job_id)
        attempts[str(index)]=next_window
        update=dict(state='retry_wait',stage='retry_wait',job_id=job_id,
                    error_code=code,error=message,attempt=next_window,
                    next_retry_at=first+READ_RETRY_DELAYS[next_window-1])
        self.cleaner.record_manual_batch(batch['batch_id'],state='running',stage='next_target',
            current_index=index+1,error=None,error_code=None,read_retry_attempts=attempts,
            read_retry_started_at=started,
            item_update=(index,update))
        return self._result(batch['batch_id'])

    def _defer_write(self,batch:dict,index:int,child:dict) -> dict:
        """Park the same proven-unsent write run while siblings proceed."""
        attempts=batch.get('write_retry_attempts') or {}
        started=batch.get('write_retry_started_at') or {}
        prior=int(attempts.get(str(index),0));now=self.now()
        first=float(started.get(str(index),now))
        deadline=first+READ_RETRY_DELAYS[-1]+READ_RETRY_POLL_GRACE
        next_window=next((number for number in range(prior+1,len(READ_RETRY_DELAYS)+1)
                          if first+READ_RETRY_DELAYS[number-1]>now),None)
        terminal=now>deadline or next_window is None
        self.cleaner.batch_write_retry(batch['batch_id'],index,child['job_id'],
            attempt=next_window or prior,next_retry_at=first+READ_RETRY_DELAYS[next_window-1] if not terminal else 0,
            first_failed_at=first,terminal=terminal)
        return self._result(batch['batch_id'])

    def _prepare(self,batch):
        # This transition must finish before any child (including a pre-existing
        # campaign) can enter the writer. Replays reuse exact published grants.
        pending=set(batch['preparation']['targets'])
        try:
            if self.preparation is None:
                raise CleanerError('manual_grant_required','Проверка новых кампаний недоступна',409)
            report=self.preparation(batch,self.owner)
            issues=report['issues']
            managed=set(report['managed'])
            if managed.intersection(issues) or managed.union(issues)!=pending:
                raise CleanerError('preparation_incomplete','Неполный результат проверки кампаний',409)
        except Exception as exc:
            if isinstance(exc,StorageRegistryError) or is_proven_local_contention(exc):
                raise
            code=exc.code if isinstance(exc,CleanerError) else 'preparation_failed'
            message='Не удалось проверить кампании до запуска. Чистка не началась.'
            self._stop(batch,0,code=code,message=message)
            return self._result(batch['batch_id'])
        updates={}
        reasons={'waiting_activity':'Пока нет показов и расхода',
                 'statistics_unavailable':'WB не подтвердил статистику товара',
                 'target_changed':'Изменились товар, статус или зона показов',
                 'duplicate_sku':'Несколько активных CPM для одного товара',
                 'not_single_search':'Нужна поисковая CPM с одним товаром',
                 'dispatch_authority_revoked':'Отозвано разрешение на чистку'}
        for index,item in enumerate(batch['items']):
            code=issues.get(f"{item['advert_id']}:{item['nm_id']}")
            if code:
                updates[str(index)]=dict(state='skipped',stage='finished',error_code=code,
                                         error=reasons.get(code,'Кампания не прошла проверку допуска'))
        self.cleaner.record_manual_batch(batch['batch_id'],state='running',stage='next_target',current_index=0,
                                         onboarding=report,item_updates=updates)
        return self._result(batch['batch_id'])

    def tick(self) -> dict|None:
        ids=self.pending_batches()
        if not ids:return None
        self.owner=self._actor_for_batch(ids[0])
        batch=self.cleaner.manual_batch_snapshot(ids[0],self.owner)
        if batch['stage']=='preparing':
            return self._prepare(batch)
        index=batch['current_index'] if type(batch['current_index']) is int else 0
        # Between children, service an overdue parked pair before dispatching
        # another fresh sibling. Never preempt a child in scan/write/readback.
        at_end=index>=len(batch['items'])
        if at_end or batch['stage']=='next_target':
            waiting=[(i,batch['item_updates'].get(str(i),{})) for i in range(len(batch['items']))
                     if batch['item_updates'].get(str(i),{}).get('state')=='retry_wait']
            if waiting:
                now=self.now()
                read_started=batch.get('read_retry_started_at') or {}
                write_started=batch.get('write_retry_started_at') or {}
                expired=[(i,update) for i,update in waiting if now>float((write_started if update.get('retry_kind')=='write_unsent'
                         else read_started).get(str(i),0))+
                         READ_RETRY_DELAYS[-1]+READ_RETRY_POLL_GRACE]
                if expired:
                    updates=dict(batch['item_updates'])
                    for expired_index,update in expired:
                        updates[str(expired_index)]=dict(state='partial',stage='finished',
                            job_id=update.get('job_id'),
                            error_code='write_retry_exhausted' if update.get('retry_kind')=='write_unsent' else 'read_retry_exhausted',
                            error=('Срок повтора локальной записи истёк; отправки в WB не было' if update.get('retry_kind')=='write_unsent'
                                   else 'Срок повтора локального запуска истёк; чтение не было запущено' if update.get('error_code')=='local_not_submitted_retry'
                                   else 'Время повторного чтения WB истекло'))
                    remaining=len(waiting)-len(expired)
                    self.cleaner.record_manual_batch(batch['batch_id'],
                        state='running' if remaining or not at_end else 'partial',
                        stage='next_target' if remaining or not at_end else 'finished',
                        current_index=index,item_updates=updates,error=None,error_code=None)
                    return self._result(batch['batch_id'])
                due=sorted(((i,update) for i,update in waiting if update['next_retry_at']<=now),
                           key=lambda pair:(pair[1]['next_retry_at'],pair[0]))
                if due:
                    retry_index,update=due[0]
                    if update.get('job_id'):
                        try:
                            if update.get('retry_kind')=='write_unsent':
                                self.cleaner.batch_write_retry(batch['batch_id'],retry_index,update['job_id'],attempt=update['attempt'])
                            else:self.cleaner.retry_batch_scan(batch['batch_id'],retry_index,update['job_id'],update['attempt'])
                        except CleanerError as exc:
                            if is_proven_local_contention(exc):raise
                            if exc.code!='manual_queue_blocked':
                                if exc.code in GLOBAL_STOP_CODES:
                                    self._stop(batch,retry_index,code=exc.code,message=str(exc))
                                else:
                                    updates=dict(batch['item_updates'])
                                    updates[str(retry_index)]=dict(state='partial',stage='finished',
                                        job_id=update['job_id'],error_code=exc.code,error=str(exc))
                                    self.cleaner.record_manual_batch(batch['batch_id'],state='running',stage='next_target',
                                        current_index=index,item_updates=updates)
                    else:
                        updates=dict(batch['item_updates']);updates.pop(str(retry_index))
                        self.cleaner.record_manual_batch(batch['batch_id'],state='running',stage='retrying',
                            current_index=retry_index,item_updates=updates,error=None,error_code=None)
                elif at_end and batch['state']!='retry_wait':
                    self.cleaner.record_manual_batch(batch['batch_id'],state='retry_wait',stage='retry_wait',
                        current_index=index,error=None,error_code=None)
                if due or at_end:return self._result(batch['batch_id'])
        if at_end:
            states=[batch['item_updates'].get(str(i),{}).get('state') for i in range(len(batch['items']))]
            if all(s in {'complete','no_change'} for s in states):
                state='complete'
            elif states and all(s=='partial' for s in states) and all(
                    update.get('error_code') in CARD_EVIDENCE_CODES for update in batch['item_updates'].values()):
                state='failed'
            else:
                state='partial'
            reasons={update['error_code'] for update in batch['item_updates'].values()} if state=='failed' else set()
            error_code=next(iter(reasons)) if len(reasons)==1 else 'card_evidence_unavailable' if reasons else None
            error=('Все карточки изменились после утверждения исходной базы' if error_code=='current_card_drift' else
                   'Ни одна карточка не прошла обязательную проверку товара' if error_code else None)
            self.cleaner.record_manual_batch(batch['batch_id'],state=state,stage='finished',current_index=index,error=error,error_code=error_code)
            return self._result(batch['batch_id'])
        item=batch['items'][index]
        if batch['item_updates'].get(str(index),{}).get('state') in {
                'retry_wait','complete','no_change','partial','failed','skipped'}:
            self.cleaner.record_manual_batch(batch['batch_id'],state='running',stage='next_target',current_index=index+1)
            return self._result(batch['batch_id'])
        try:child=_child(self.cleaner,self.owner,batch['batch_id'],index,item)
        except CleanerError as exc:
            if is_proven_local_contention(exc):raise
            self._stop(batch,index,code=exc.code,message=str(exc))
            return self._result(batch['batch_id'])
        if child:
            if child['state']=='partial' and child.get('can_recheck'):
                if (child.get('batch_id')==batch['batch_id'] and child.get('stage')=='write_apply_claimed'
                        and child.get('error_code')=='readback_unresolved'):
                    self._stop(batch,index,code='readback_unresolved',
                        message='Срок автоматического readback истёк; возможная запись остаётся под защитой',
                        item_state='partial',job_id=child['job_id'])
                    return self._result(batch['batch_id'])
                if batch['state']!='attention_required':
                    self.cleaner.record_manual_batch(batch['batch_id'],state='attention_required',stage='readback',current_index=index,
                                                     error_code='readback_unresolved',error='Уточните состояние текущей пары и продолжите группу')
                return self._result(batch['batch_id'])
            if child['state'] in {'complete','no_change'}:
                deferred=self._deferred_count(child)
                update=(dict(state='partial',stage='finished',job_id=child['job_id'],
                             error_code='statistics_missing',error=f'{deferred} ключей без точной статистики WB отложено',
                             deferred_count=deferred) if deferred else
                        dict(state=child['state'],stage='finished',job_id=child['job_id']))
                self.cleaner.record_manual_batch(batch['batch_id'],state='running',stage='next_target',current_index=index+1,error=None,error_code=None,
                                                 item_update=(index,update))
                return self._result(batch['batch_id'])
            if child['state'] in {'failed','partial'}:
                with self.cleaner.store.read() as c:rejected=_rejected_write_only(c,self.cleaner,child,item)
                if rejected:
                    self.cleaner.record_manual_batch(batch['batch_id'],state='running',stage='next_target',current_index=index+1,
                        error=None,error_code=None,item_update=(index,dict(state='partial',stage='finished',job_id=child['job_id'],
                            error_code='known_validation_rejected',error='WB отклонил запись; прежние исключения сохранены, пара требует разбора',review_required=True)))
                    return self._result(batch['batch_id'])
                if (child['state']=='failed' and child.get('error_code')=='local_not_submitted_retry'
                        and child.get('local_retry_phase')=='write' and child.get('write_run_id')):
                    try:return self._defer_write(batch,index,child)
                    except CleanerError as exc:
                        if is_proven_local_contention(exc):raise
                        self._stop(batch,index,code=exc.code,message=str(exc))
                        return self._result(batch['batch_id'])
                if (child['state']=='failed' and child.get('local_retry_phase')=='prepare'
                        and child.get('error_code') in RETRYABLE_PREVIEW_CODES and not child.get('write_run_id')):
                    return self._defer_read(batch,index,code=child['error_code'],message=child['error'],job_id=child['job_id'])
                if child['state']=='failed' and child.get('error_code')=='local_not_submitted_retry':
                    from packages.application.search_cluster_cleaner_self_service import ManualCleanerCoordinator
                    from packages.contracts.search_cluster_cleaner import Target
                    operation=ManualCleanerCoordinator.operation_id(child['job_id'],'scan',int(child.get('scan_attempt') or 0))
                    if self.cleaner.exact_manual_run_unclaimed(child['scan_run_id'],operation,
                            Target(item['advert_id'],item['nm_id'])):
                        self.cleaner.stop_unsubmitted_manual_run(child['scan_run_id'],operation_id=operation,
                            target=Target(item['advert_id'],item['nm_id']),source_job_id=child['job_id'])
                with self.cleaner.store.read() as c:drift=_drift_only_scan(c,self.cleaner,child,item)
                if drift:
                    self.cleaner.record_manual_batch(batch['batch_id'],state='running',stage='next_target',current_index=index+1,
                        error=None,error_code=None,item_update=(index,_drift_item_update(child,drift)))
                    return self._result(batch['batch_id'])
                if (child['state']=='failed' and child.get('error_code')=='manual_candidate_incomplete'
                        and not child.get('write_run_id') and self._deferred_count(child)):
                    deferred=self._deferred_count(child)
                    self.cleaner.record_manual_batch(batch['batch_id'],state='running',stage='next_target',current_index=index+1,
                        error=None,error_code=None,item_update=(index,dict(state='partial',stage='finished',job_id=child['job_id'],
                            error_code='statistics_missing',error=f'{deferred} ключей без точной статистики WB отложено',
                            deferred_count=deferred)))
                    return self._result(batch['batch_id'])
                if child['state']=='failed' or (child['state']=='partial' and child.get('error_code')=='minus_pair_omitted'):
                    reason=self._failed_scan_without_write(child,item)
                    if reason:
                        if reason in RETRYABLE_PREVIEW_CODES:
                            return self._defer_read(batch,index,code=reason,
                                message=('Локальная операция чтения не запущена; ожидаем повтор' if reason=='local_not_submitted_retry'
                                         else 'Чтение WB временно недоступно'),job_id=child['job_id'])
                        if reason in GLOBAL_STOP_CODES:
                            self._stop(batch,index,code=reason,message='Общая проверка WB остановлена')
                            return self._result(batch['batch_id'])
                        card_reason=reason in CARD_EVIDENCE_CODES
                        omitted_minus=reason=='minus_pair_omitted'
                        message=(child.get('error') if (card_reason or omitted_minus) and any('\u0400'<=ch<='\u04ff'
                                for ch in str(child.get('error') or '')) else reason)
                        return self._advance_unavailable(batch,index,code=reason if card_reason or omitted_minus else 'scan_incomplete',message=message,job_id=child['job_id'])
                self._stop(batch,index,code=child.get('error_code') or 'child_failed',message=child.get('error') or 'Проверка пары не завершилась')
                return self._result(batch['batch_id'])
            if batch['state']!='running' or batch['stage']!=child['stage']:
                self.cleaner.record_manual_batch(batch['batch_id'],state='running',stage=child['stage'],current_index=index,error=None,error_code=None)
            return self._result(batch['batch_id'])
        try:
            key=f"{item['advert_id']}:{item['nm_id']}"
            if key in (batch.get('onboarding') or {}).get('managed',[]):
                row=self._exact_eligibility(item,managed=True)
            else:
                row=self._exact_eligibility(item)
        except CleanerError as exc:
            if is_proven_local_contention(exc):raise
            if exc.code in RETRYABLE_READ_CODES:
                return self._defer_read(batch,index,code=exc.code,message=str(exc))
            if exc.code in GLOBAL_STOP_CODES:
                self._stop(batch,index,code=exc.code,message=str(exc))
                return self._result(batch['batch_id'])
            return self._advance_unavailable(batch,index,code=exc.code,message=str(exc))
        except Exception as exc:
            if isinstance(exc,StorageRegistryError) or is_proven_local_contention(exc):raise
            self._stop(batch,index,code='campaign_catalog_unavailable',message='Не удалось проверить текущую кампанию WB')
            return self._result(batch['batch_id'])
        if not row['eligible'] or row['status'] not in batch['selected_categories'] or row['status']!=item['status']:
            reason=row['reason'] or 'selected_status_changed'
            self.cleaner.record_manual_batch(batch['batch_id'],state='running',stage='next_target',current_index=index+1,error=None,error_code=None,
                                             item_update=(index,dict(state='skipped',stage='finished',error_code=reason,
                                                                     error='Пара больше не соответствует выбранным статусам или допуску')))
            return self._result(batch['batch_id'])
        self.cleaner.record_manual_batch(batch['batch_id'],state='running',stage='dispatching',current_index=index,error=None,error_code=None)
        try:
            self.cleaner.start_manual_clean(dict(request_id=batch_child_id(batch['batch_id'],index),advert_id=item['advert_id'],nm_id=item['nm_id']),
                                            self.owner,batch_id=batch['batch_id'],batch_index=index)
        except CleanerError as exc:
            if is_proven_local_contention(exc):raise
            self._stop(batch,index,code=exc.code,message=str(exc))
        return self._result(batch['batch_id'])
