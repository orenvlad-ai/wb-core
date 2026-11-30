"""Exact, local receipt repairs through the cleaner Production Apply adapter."""
from __future__ import annotations

import json

from packages.adapters.search_cluster_cleaner_wb import CleanerWbSource
from packages.application.business_data_procedure_admission import admitted_write
from packages.application.search_cluster_cleaner_daily import repair_campaign_counts
from packages.application.search_cluster_cleaner_writer import CleanerReadback
from packages.contracts.search_cluster_cleaner import CleanerError, digest


def execute(cleaner,generation,request,envelope,*,target):
    action=envelope['action']
    operation_id=envelope['operation_id']
    identity=digest([cleaner.key,generation,request])
    # Each immutable scope owns exactly one command identity across restarts.
    if operation_id!='cleaner-repair-'+identity:
        raise CleanerError('repair_identity_mismatch','Идентификатор сверки изменился',409)
    kind='readback_drift_hold_reconciled' if target else 'daily_campaign_counts_reconciled'
    if action=='readback':
        with cleaner.store.read() as c:
            saved=c.execute("SELECT 1 FROM cleaner_events WHERE account=? AND kind=? AND json_extract(facts,'$.repair_id')=? LIMIT 1",
                            (cleaner.key,kind,operation_id)).fetchone()
        return dict(operation_id=operation_id,state='applied' if saved else 'not_submitted')
    if target:
        reader=CleanerReadback(cleaner,CleanerWbSource.from_env(cleaner.account),generation=generation)
        args=(target,request['write_operation_id'],request['hold_created_at'])
        with cleaner.store.read() as c:
            op=c.execute('SELECT expected_json FROM cleaner_write_operations WHERE account=? AND operation_id=? AND target=?',
                         (cleaner.key,request['write_operation_id'],target.key)).fetchone()
        expected_digest=digest(sorted(json.loads(op['expected_json']))) if op else None
        if not expected_digest or not reader.reconcile_legacy_drift(*args,expected_digest=expected_digest):
            raise CleanerError('drift_not_proven','Блокировка не прошла сверку с WB и журналом',409)
        prestate=digest([identity,expected_digest])
        scope=dict(target=target.key,created_at=request['hold_created_at'],write_operation_id=request['write_operation_id'])
    else:
        plan=repair_campaign_counts(cleaner,request['batch_id'])
        if plan['state']!='preview':raise CleanerError('coverage_already_current','Квитанция уже пересчитана',409)
        prestate=plan['fingerprint']
        scope=dict(batch_id=request['batch_id'],checked=plan['checked'],completed=plan['completed'])
    preview=dict(operation_id=operation_id,target=target.key if target else request['batch_id'],
                 scope=scope,prestate_sha256='sha256:'+prestate,candidate_sha256='sha256:'+digest([identity,scope]),
                 recovery=dict(kind=kind,operation_id=operation_id))
    if action=='preview':return preview
    if (envelope.get('expected_prestate')!=preview['prestate_sha256']
            or envelope.get('expected_candidate')!=preview['candidate_sha256']):
        raise CleanerError('repair_prestate_changed','Исходное состояние изменилось',409)
    with admitted_write(cleaner.store.registry.runtime_dir):
        if target:
            if not reader.reconcile_legacy_drift(*args,apply=True,repair_id=operation_id,expected_digest=expected_digest):
                raise CleanerError('drift_not_proven','Блокировка изменилась во время сверки',409)
        else:repair_campaign_counts(cleaner,request['batch_id'],expected_digest=prestate,repair_id=operation_id)
    return dict(operation_id=operation_id,disposition='submitted')
