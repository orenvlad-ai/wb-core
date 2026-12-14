"""One fresh attempt after a lost scheduled owner, only before functional publication."""
from contextlib import closing
from datetime import timedelta
import logging
from pathlib import Path

from packages.application import business_data_cycle_dispatch as dispatch
from packages.application import business_data_cycle_wakeup as wakeup
from packages.application.business_data_write_barrier import barrier_status
from packages.application.sheet_vitrina_v1_cycle import CycleReceiptStore
from packages.application.storage_registry import StoreRegistry
from packages.business_time import current_business_date_iso

LOG = logging.getLogger(__name__)


def _memory_available():
    for line in Path('/proc/meminfo').read_text().splitlines():
        if line.startswith('MemAvailable:'):
            return int(line.split()[1]) >= 2 * 1024 * 1024  # KiB
    return False


def eligible(runtime, cycle_id, now):
    """Re-read the exact pre-write boundary. Never infer it from a dead PID alone."""
    store = CycleReceiptStore(runtime, None)
    if wakeup._private_json(store.root / 'latest.json', 1024) != {'cycle_id': cycle_id}:
        return False
    prior = store.read(cycle_id)
    if (not prior or prior.get('trigger_kind') != 'scheduled'
            or prior.get('error_code') != 'cycle_owner_lost' or prior['status'] != 'interrupted'
            or prior['current_stage'] != 'warehouse' or prior.get('finished_at')
            or prior['business_date'] != current_business_date_iso(now)):
        return False
    signed = dispatch._decode(prior['dispatch_id'])
    if (signed['schema'] != 1 or signed['cycle_id'] != cycle_id or prior['cycle_id'] != cycle_id
            or signed['request_key'] != prior['request_key']
            or signed['deployed_sha'] != dispatch._identity(runtime)
            or signed['history'] != dispatch.history_config().fingerprint()
            or signed['slot'] != prior['slot_utc'] or signed['request_fingerprint'] != prior['request_fingerprint']
            or barrier_status(runtime)['active'] or wakeup.policy(runtime, now) is not None):
        return False
    stage = next(s for s in prior['stages'] if s['stage'] == 'warehouse')
    if stage['status'] != 'interrupted' or not stage.get('durable_ref'):
        return False
    slot = dispatch.latest_slot(now)
    if slot != signed['slot']:
        # A long cycle can have crossed midnight. The scheduler must already
        # have skipped this tick specifically because this owner occupied it.
        timer = dispatch.prepare(runtime, now)
        if (timer.get('reason') != 'previous_cycle_occupied_tick'
                or timer.get('blocking_cycle_id') != cycle_id or timer.get('slot_utc') != slot):
            return False

    # The stock capture pins this run to one plan. 'writing' precedes both the
    # verified backup and begin_mutation for this publication. Earlier documents
    # retain their own durable request IDs across a fresh collection.
    with closing(StoreRegistry(runtime).connect('operational', mode='ro',
                 operation='checkpoint_recovery', timeout_ms=500)) as db:
        rows = db.execute("""
            SELECT op.created_at FROM sheet_vitrina_v1_warehouse_update_runs r
            JOIN sheet_vitrina_v1_warehouse_update_phases s ON s.run_id=r.run_id
            JOIN sheet_vitrina_v1_warehouse_update_phases p ON p.run_id=r.run_id
            JOIN sheet_vitrina_v1_recovery_operations op
              ON op.plan_fingerprint=json_extract(s.details_json,'$.plan_fingerprint')
            JOIN sheet_vitrina_v1_warehouse_functional_active a ON a.slot=1
            WHERE r.run_id=? AND r.trigger_source='cycle' AND r.scheduled_for=?
              AND r.status='running' AND r.finished_at IS NULL AND r.active_phase='functional_publication'
              AND p.phase_key=r.active_phase AND p.status='running' AND p.finished_at IS NULL
              AND julianday(op.created_at)>=julianday(p.started_at)
              AND r.functional_version_id='' AND s.phase_key='official_complete_wb_stocks'
              AND s.status='success' AND json_extract(s.details_json,'$.effective_date')=?
              AND json_extract(s.details_json,'$.kind')='hourly_wb_sync'
              AND a.version_id=json_extract(s.details_json,'$.base_active_version_id')
              AND a.version_id=json_extract(op.target_scope_json,'$.base_active_version_id')
              AND json_extract(op.target_scope_json,'$.effective_date')=json_extract(s.details_json,'$.effective_date')
              AND op.plan_fingerprint<>'' AND op.source_digest<>''
              AND op.source_digest=json_extract(s.details_json,'$.local_source_digest')
              AND op.operation_kind='hourly_warehouse_sync' AND op.tier='T2'
              AND op.lifecycle_state='writing' AND op.writer_state='idle'
              AND op.state_version=3 AND op.next_action='verify_domain_checkpoint'
              AND op.checkpoint_digest='' AND op.after_digest=''
              AND NOT EXISTS (SELECT 1 FROM sheet_vitrina_v1_warehouse_functional_versions v
                              WHERE v.plan_fingerprint=op.plan_fingerprint)
              AND NOT EXISTS (SELECT 1 FROM sheet_vitrina_v1_recovery_artifacts x
                              WHERE x.operation_id=op.operation_id)
            LIMIT 2
        """, (stage['durable_ref'], signed['slot'], prior['business_date'])).fetchall()
    if len(rows) != 1:
        return False
    created = wakeup.instant(rows[0][0])
    return (dispatch.latest_slot(created) == slot
            and timedelta(0) <= now - created <= timedelta(minutes=30) and _memory_available())


def recover(runtime, now):
    if not dispatch.selected(runtime):
        return
    record = dispatch._read_record(runtime)
    if not record or record['phase'] == 'uncertain':
        return
    signed = dispatch._decode(record['dispatch_id'])
    if signed['schema'] != 1:
        return  # Includes a previous recovery attempt, even if it too died.
    parent = signed['cycle_id']
    if eligible(runtime, parent, now):
        # A source handle died with its owner. Recollect via the existing
        # serialized full-cycle launcher, with a stable distinct request ID.
        result = dispatch.launch(runtime, manual_request_id='auto-t2-' + parent,
                                 expected_slot=dispatch.latest_slot(now))
        LOG.warning('checkpoint recovery for %s: %s', parent, result['status'])
