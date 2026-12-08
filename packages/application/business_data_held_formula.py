"""Read-only exact formula-delta proof while the original pause remains HELD.

A premerge claim retains the prior completed owner proof before replacing that
owner. Only the same PREPARED operation may consume it, before runtime mutation.
Once deployment completes, prove original baseline -> current canonical epoch
fresh again. Neither path writes a pause, baseline, timer, barrier or resume.
"""
from pathlib import Path
from packages.application import business_data_deploy_protection as deploy
from packages.application import business_data_maintenance_pause as pause
from packages.application import business_data_formula_resume as formula
from packages.application import business_data_write_barrier as barrier
from packages.application import business_data_schedule_profile as schedule

FILENAME = '.business-data-held-formula-deploy-claim.json'
SCHEMA = 'business_data_held_formula_deploy_claim_v1'


def operation_file(runtime, operation, *, cancellation=False):
    barrier._validate_identifier(operation, label='held deploy operation')
    record = 'cancel' if cancellation else 'claim'
    return Path(runtime) / ('.business-data-held-' + record + '-' + operation + '.json')


def read_claim(runtime, operation):
    # The singleton is the transport format of the installed 0249/0252 runner.
    # New readers resolve the immutable operation record even if a following
    # premerge claim has already advanced the singleton.
    archived = schedule.read_private(operation_file(runtime, operation), optional=True)
    current = schedule.read_private(Path(runtime) / FILENAME, optional=True)
    if current and current.get('operation_id') == operation:
        if archived is not None and current != archived:
            raise RuntimeError('held deploy claim copies differ')
        return current
    return archived


def _retain_exact(path, record):
    existing = schedule.read_private(path, optional=True)
    if existing is None:
        barrier._atomic_write_private_json(path, record)
    elif existing != record:
        raise RuntimeError('held deploy immutable operation proof differs')


def retain_legacy_cancellation(runtime, owner):
    # Older runners stored only the terminal owner and no prepared fingerprint.
    # Before it is superseded, preserve its exact terminal identity as a fence.
    path = operation_file(runtime, owner['operation_id'], cancellation=True)
    if schedule.read_private(path, optional=True) is None:
        record = dict(schema_version='held_deploy_legacy_cancellation_v1', owner=owner)
        record['fingerprint'] = pause.fingerprint(record)
        barrier._atomic_write_private_json(path, record)


def _bound_plan(runtime, owner, app_dir, unit_directory):
    raw = read_claim(runtime, owner['operation_id'])
    if raw is None:
        raise RuntimeError('formula resume preceding deploy claim is absent')
    proof = schedule.signed(raw, SCHEMA)
    plan = schedule.signed(proof['plan'], formula.PLAN_SCHEMA)
    previous = plan['authority']['owner']
    if (set(proof) != {'schema_version', 'operation_id', 'plan', 'fingerprint'}
            or proof['operation_id'] != owner['operation_id']
            or plan['runtime_dir'] != str(runtime) or plan['app_dir'] != str(Path(app_dir).absolute())
            or plan['unit_directory'] != str(Path(unit_directory).absolute())
            or plan['window_id'] != owner['window_id']
            or plan['baseline_fingerprint'] != owner['baseline_fingerprint']
            or pause.fingerprint(plan['baseline']) != owner['baseline_fingerprint']
            or previous.get('schema') != deploy.SCHEMA or previous.get('phase') != 'complete'
            or previous.get('fingerprint') != deploy._fingerprint(previous)
            or previous.get('operation_id') != plan['operation_id']
            or previous.get('operation_id') == owner['operation_id']
            or previous.get('window_id') != owner['window_id']
            or previous.get('baseline_fingerprint') != owner['baseline_fingerprint']
            or previous.get('expected_sha') != plan['expected_sha']):
        raise RuntimeError('held formula prepared claim binding differs')
    return plan


def completed_owner(runtime, owner, app_dir, unit_directory):
    # A cancelled PREPARED release never owned a runtime mutation. Its bound
    # pre-sync proof names the installed owner. Later preview independently
    # revalidates that owner's deployment markers, files, systemd and barrier.
    if owner and owner['phase'] == 'cancelled' and not owner['expected_sha']:
        if read_claim(runtime, owner['operation_id']) is not None:
            return _bound_plan(runtime, owner, app_dir, unit_directory)['authority']['owner']
    return owner


def verify_cancelled_preview(runtime, plan, app_dir, unit_directory):
    owner = deploy.load(runtime)
    if owner and owner['phase'] == 'cancelled':
        if _bound_plan(runtime, owner, app_dir, unit_directory) != plan:
            raise RuntimeError('formula resume cancelled predecessor live proof differs')


def unchanged(runtime, state, current, *, app_dir, systemd, activity_reader,
              unit_directory=Path('/etc/systemd/system'), proc_root=Path('/proc'), deploy_claim=False):
    """Return an exact plan only for canonical formula drift; never resume."""
    runtime = Path(runtime).resolve()
    owner = deploy.load(runtime) if deploy_claim else None
    if owner and owner['phase'] in {'complete', 'cancelled'}:
        if owner['window_id'] != state['window_id']:
            # This independent held window has its own timer/config snapshot.
            # The completed deployment from another window grants no delta.
            pause._unchanged(state, current)
            return None
        if owner['baseline_fingerprint'] != state['baseline_fingerprint']:
            raise RuntimeError('held deploy reused window has a different baseline')
    retained = (read_claim(runtime, owner['operation_id'])
                if deploy_claim and owner and owner['phase'] in {'prepared', 'cancelled'} else None)
    if not retained or retained.get('operation_id') != owner['operation_id']:
        try:
            pause._unchanged(state, current)
            return None
        except RuntimeError:
            pass
    if current.get('quiet') is not True:
        raise RuntimeError('held formula requires complete quiet proof')
    if not deploy_claim:
        owner = deploy.load(runtime)
    if not owner or deploy._binding(runtime, owner) != state:
        raise RuntimeError('held formula pause binding changed')
    schedule.assert_no_partial_transition(runtime)
    formula.assert_no_partial_transition(runtime)
    owner = completed_owner(runtime, owner, app_dir, unit_directory)
    if owner['phase'] == 'complete':
        target = formula.FORMULA_TARGET
        if deploy_claim and complaints_changed(state, current):
            target = formula.COMPLAINTS_TARGET
        return formula.preview(runtime, operation_id=owner['operation_id'], target_kind=target,
            window_id=state['window_id'], expected_sha=owner['expected_sha'],
            app_dir=app_dir, unit_directory=unit_directory, systemd=systemd,
            activity_reader=activity_reader, proc_root=proc_root)
    if owner['phase'] != 'prepared' or owner['expected_sha']:
        raise RuntimeError('held formula prepared claim binding differs')
    plan = _bound_plan(runtime, owner, app_dir, unit_directory)
    if plan.get('target_kind') == formula.COMPLAINTS_TARGET and not deploy_claim:
        raise RuntimeError('held complaints proof requires a deployment claim')
    # Only this private, operation-bound retained proof can supply the prior
    # completed owner. All installed files/configuration/idle evidence is fresh.
    old, fresh = formula._observe(runtime, plan, systemd, activity_reader, proc_root,
        _completed_owner=plan['authority']['owner'])
    if old != state or fresh.get('quiet') is not True:
        raise RuntimeError('held formula retained claim quiet proof changed')
    return plan


def preceding_formula(runtime, authority, app_dir, unit_directory, delta):
    """The combined release preserves the formula attested before its sync."""
    owner = authority['owner']
    if owner['phase'] != 'complete':
        raise RuntimeError('formula resume preceding formula requires completed deploy')
    prior = _bound_plan(runtime, owner, app_dir, unit_directory)
    prior_delta = prior['delta']
    if prior.get('target_kind') == formula.COMPLAINTS_TARGET:
        prior_delta = prior_delta['formula_delta']
    if (prior_delta != delta or
            any(prior['authority'][key] != authority[key]
                for key in ('contract_sha256', 'formula_code_hashes', 'new_epoch'))):
        raise RuntimeError('formula resume preceding deployed formula differs')
    return dict(operation_id=prior['operation_id'], expected_sha=prior['expected_sha'],
                plan_fingerprint=prior['fingerprint'])


def complaints_changed(state, current):
    unit = formula.COMPLAINTS_UNIT
    return (pause._unit_fingerprint(state['baseline']['units'][unit])
            != pause._unit_fingerprint(current['units'][unit]))


def retire_prior_window_claim(runtime, owner, window_id):
    if not owner or owner['window_id'] == window_id or owner['phase'] not in {'complete', 'cancelled'}:
        return
    path = Path(runtime) / FILENAME
    previous = schedule.read_private(path, optional=True)
    if previous is None:
        return
    # A lost write may also have staged a successor without creating its
    # owner. Only the exact archived release of that predecessor closes it.
    schedule.signed(previous, SCHEMA)
    plan = previous['plan']
    if previous.get('operation_id') == owner['operation_id']:
        _bound_plan(runtime, owner, plan['app_dir'], plan['unit_directory'])
    else:
        released = formula.load(runtime, plan['operation_id'])
        if (not released or released['phase'] != 'released' or released['plan'] != plan
                or plan['window_id'] != owner['window_id']
                or plan['baseline_fingerprint'] != owner['baseline_fingerprint']
                or completed_owner(runtime, owner, plan['app_dir'], plan['unit_directory']) != plan['authority']['owner']):
            raise RuntimeError('unconsumed held formula claim proof exists')
    _retain_exact(operation_file(runtime, previous['operation_id']), previous)
    path.unlink()
    # The succeeding owner save fsyncs this same directory. Before that save
    # the prior owner still resolves its immutable copy on a retry.


def retain_claim(runtime, operation, owner, plan):
    """Inside native owner locks, before PREPARED replaces a completed owner."""
    if owner['phase'] not in {'complete', 'cancelled'}:
        raise RuntimeError('held deploy requires a completed or cancelled predecessor')
    proof = dict(schema_version=SCHEMA, operation_id=operation, plan=plan)
    proof['fingerprint'] = pause.fingerprint(proof)
    path = Path(runtime) / FILENAME
    previous = schedule.read_private(path, optional=True)
    if previous and previous != proof and previous.get('operation_id') != owner['operation_id']:
        raise RuntimeError('unconsumed held formula claim proof exists')
    if previous and previous != proof:
        # Preserve the only legacy copy before the singleton changes.
        schedule.signed(previous, SCHEMA)
        _retain_exact(operation_file(runtime, previous['operation_id']), previous)
    if previous != proof:
        barrier._atomic_write_private_json(path, proof)
    _retain_exact(operation_file(runtime, operation), proof)
