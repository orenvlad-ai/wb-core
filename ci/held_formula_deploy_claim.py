"""Trusted premerge owner claim after a completed formula-only deploy.

Release Runner loads this premerge control from trusted main before checking out
the merge. A controller update must land as repo_only before the first protected
live rollout. A lost SSH response permits one readback of the same PREPARED ID.
On the 0249 protocol the installed claim rechecks the original formula singleton.
After native cancel-prepared, the next operation retains the cancellation and
both immutable proofs before rotating the singleton under native owner locks.
Newer runtimes provide read_claim and own this lifecycle directly.
"""
from pathlib import Path
import json
import shlex

FILENAME = '.business-data-held-formula-deploy-claim.json'
SCHEMA = 'business_data_held_formula_deploy_claim_v1'


def _record_path(runtime, kind, operation):
    from packages.application import business_data_write_barrier as barrier
    if barrier._validate_identifier(operation, label='deploy operation') != operation:
        raise RuntimeError('deploy operation differs from its canonical identifier')
    return runtime / ('.business-data-held-' + kind + '-' + operation + '.json')


def _keep(path, value):
    """Called under the native restore and barrier locks; never replace evidence."""
    from packages.application import business_data_schedule_profile as schedule
    from packages.application import business_data_write_barrier as barrier
    existing = schedule.read_private(path, optional=True)
    if existing is None:
        barrier._atomic_write_private_json(path, value)
    elif existing != value:
        raise RuntimeError('held deploy immutable evidence differs')


def _bound_plan(runtime, owner, proof, app_dir, unit_directory):
    from packages.application import business_data_deploy_protection as deploy
    from packages.application import business_data_maintenance_pause as pause
    from packages.application import business_data_formula_resume as formula
    from packages.application import business_data_schedule_profile as schedule
    schedule.signed(proof, SCHEMA)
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
        raise RuntimeError('held formula predecessor proof differs')
    deploy._sha(plan['expected_sha'])
    return plan


def _fresh(runtime, state, plan, systemd, activity_reader, proc_root):
    from packages.application import business_data_formula_resume as formula
    from packages.application import business_data_schedule_profile as schedule
    schedule.assert_no_partial_transition(runtime)
    formula.assert_no_partial_transition(runtime)
    observed, current = formula._observe(runtime, plan, systemd, activity_reader, proc_root,
                                         _completed_owner=plan['authority']['owner'])
    if observed != state or current.get('quiet') is not True:
        raise RuntimeError('held formula predecessor quiet proof changed')


def claim(runtime, operation, *, app_dir, systemd, activity_reader, readback_only=False,
          unit_directory=Path('/etc/systemd/system'), proc_root=Path('/proc')):
    from packages.application import business_data_deploy_protection as deploy
    from packages.application import business_data_maintenance_pause as pause
    from packages.application import business_data_formula_resume as formula
    from packages.application import business_data_held_formula as held
    from packages.application import business_data_write_barrier as barrier
    from packages.application import business_data_schedule_profile as schedule
    runtime = Path(runtime).resolve()
    cancel_path = _record_path(runtime, 'cancel', operation)
    old = deploy.load(runtime)
    context = dict(app_dir=app_dir, unit_directory=unit_directory, systemd=systemd,
                   activity_reader=activity_reader, proc_root=proc_root)
    def unchanged_owner():
        if deploy.load(runtime) != old:
            raise RuntimeError('premerge owner changed before claim')
        if schedule.read_private(cancel_path, optional=True) is not None:
            raise RuntimeError('cancelled deploy operation cannot be restarted')

    def quiet():
        unchanged_owner()
        return pause.readback(runtime, systemd=systemd, activity_reader=activity_reader, proc_root=proc_root)

    unchanged_owner()
    if old and old['phase'] in deploy.ACTIVE and (old['operation_id'] != operation or old['phase'] != 'prepared'):
        raise RuntimeError('another deploy owns the pause or runtime mutation already started')
    prepared = old and old['phase'] == 'prepared' and old['operation_id'] == operation
    if readback_only and not prepared:
        if old is None and not deploy._selected(runtime):
            return {'status': 'legacy_profile'}
        raise RuntimeError('same prepared premerge claim not found')

    if hasattr(held, 'read_claim') or not old:
        # Updated native code owns all new formats/lifecycle. On readback quiet()
        # rechecks the same PREPARED inside native locks before any possible save.
        return deploy.claim(runtime, operation, quiet_reader=quiet, formula_context=context)

    def retained(owner, singleton):
        archived = schedule.read_private(_record_path(runtime, 'claim', owner['operation_id']), optional=True)
        if singleton and singleton.get('operation_id') == owner['operation_id']:
            if archived is not None and singleton != archived:
                raise RuntimeError('held formula claim copies differ')
            return singleton
        return archived

    if prepared:
        def prepared_quiet():
            current = quiet()
            singleton = schedule.read_private(runtime / FILENAME, optional=True)
            saved = retained(old, singleton)
            if saved is not None:
                if singleton != saved or old['expected_sha']:
                    raise RuntimeError('original prepared singleton unavailable')
                plan = _bound_plan(runtime, old, saved, app_dir, unit_directory)
                _fresh(runtime, deploy._binding(runtime, old), plan, systemd, activity_reader, proc_root)
            return current
        # Old native claim revalidates its own singleton with formula_context.
        # The callback under its lock only admits this existing owner.
        return deploy.claim(runtime, operation, quiet_reader=prepared_quiet, formula_context=context)

    with deploy._locked(runtime):
        unchanged_owner()
        if old['operation_id'] == operation:
            raise RuntimeError('terminal deploy operation cannot be restarted')
        state = deploy._binding(runtime)
        current = quiet()
        if current.get('quiet') is not True:
            raise RuntimeError('deploy requires fresh held/quiet proof')
        singleton = schedule.read_private(runtime / FILENAME, optional=True)
        prior = retained(old, singleton)
        plan = None
        if old['phase'] == 'cancelled':
            if old['expected_sha']:
                raise RuntimeError('cancelled deploy had already started')
            same_window = old['window_id'] == state['window_id']
            if same_window and old['baseline_fingerprint'] != state['baseline_fingerprint']:
                raise RuntimeError('cancelled deploy baseline changed in the same window')
            if same_window and prior is not None:
                plan = _bound_plan(runtime, old, prior, app_dir, unit_directory)
                _fresh(runtime, state, plan, systemd, activity_reader, proc_root)
            else:
                pause._unchanged(state, current)
            cancelled = dict(schema_version='held_deploy_legacy_cancellation_v1', owner=old)
            cancelled['fingerprint'] = pause.fingerprint(cancelled)
            _keep(_record_path(runtime, 'cancel', old['operation_id']), cancelled)
        elif old['phase'] == 'complete':
            try:
                pause._unchanged(state, current)
            except RuntimeError:
                plan = formula.preview(runtime, operation_id=old['operation_id'],
                    window_id=state['window_id'], expected_sha=old['expected_sha'], **context)
        else:
            raise RuntimeError('premerge claim requires a completed or cancelled predecessor')

        if old['window_id'] != state['window_id'] and singleton is not None:
            # A new unchanged window needs no inherited proof. Preserve the old
            # receipt before removing the singleton, or future native claims in
            # this window could mistake the old operation for a live claimant.
            schedule.signed(singleton, SCHEMA)
            if singleton.get('operation_id') == old['operation_id']:
                _bound_plan(runtime, old, singleton, app_dir, unit_directory)
            else:
                orphan = singleton['plan']
                released = formula.load(runtime, orphan['operation_id'])
                previous = old
                if old['phase'] == 'cancelled' and prior is not None:
                    previous = _bound_plan(runtime, old, prior, app_dir, unit_directory)['authority']['owner']
                if (not released or released['phase'] != 'released' or released['plan'] != orphan
                        or orphan['window_id'] != old['window_id']
                        or orphan['baseline_fingerprint'] != old['baseline_fingerprint']
                        or orphan['authority']['owner'] != previous):
                    raise RuntimeError('unconsumed held formula claim proof exists')
            _keep(_record_path(runtime, 'claim', singleton['operation_id']), singleton)
            (runtime / FILENAME).unlink()
            # The successful native owner save fsyncs the same directory.
            singleton = None
        if plan is None and retained({'operation_id': operation}, singleton) is not None:
            raise RuntimeError('unconsumed operation proof does not match the unchanged baseline')
        if plan is not None:
            proof = dict(schema_version=SCHEMA, operation_id=operation, plan=plan)
            proof['fingerprint'] = pause.fingerprint(proof)
            if singleton is not None and singleton != proof and singleton.get('operation_id') != old['operation_id']:
                raise RuntimeError('unconsumed held formula claim proof exists')
            if prior is not None:
                _bound_plan(runtime, old, prior, app_dir, unit_directory)
                _keep(_record_path(runtime, 'claim', old['operation_id']), prior)
            _keep(_record_path(runtime, 'claim', operation), proof)
            if singleton != proof:
                barrier._atomic_write_private_json(runtime / FILENAME, proof)
        return deploy._save(runtime, dict(schema=deploy.SCHEMA, phase='prepared', operation_id=operation,
            window_id=state['window_id'], baseline_fingerprint=state['baseline_fingerprint'],
            expected_sha='', updated_at='', fingerprint=''))


def remote_shell(*, app_dir, runtime_dir, env_file, operation, readback_only=False):
    source = Path(__file__).read_text()
    script = (
        "import sys,json; from pathlib import Path; "
        f"sys.path.insert(0, {str(app_dir)!r}); "
        "from apps.business_data_maintenance import SystemdClient,RuntimeScheduleClient,_read_env_file,_build_web_auth_cookie; "
        f"env=_read_env_file(Path({str(env_file)!r})); "
        "client=RuntimeScheduleClient(base_url=env.get('BUSINESS_DATA_MAINTENANCE_BASE_URL') or "
        "'http://'+env.get('REGISTRY_UPLOAD_HTTP_HOST','127.0.0.1')+':'+env.get('REGISTRY_UPLOAD_HTTP_PORT','8765'),cookie=_build_web_auth_cookie(env)); "
        "from packages.application.business_data_maintenance_pause import ACTIVITY_PATH; "
        "namespace={'__name__':'trusted_held_formula_claim'}; "
        f"exec(compile({source!r}, 'trusted_held_formula_claim', 'exec'),namespace); "
        f"result=namespace['claim'](Path({str(runtime_dir)!r}),{operation!r},readback_only={bool(readback_only)!r},app_dir=Path({str(app_dir)!r}),"
        "systemd=SystemdClient(),activity_reader=lambda:client._request(ACTIVITY_PATH)); "
        "print(json.dumps(result,sort_keys=True))")
    # Suppress exception bodies: HTTP/provider exceptions can contain credentials.
    script = "try:\n " + script + "\nexcept Exception as exc:\n print(json.dumps({'status':'deploy_protection_blocked','error_code':type(exc).__name__,'pause_released':False})); sys.exit(1)\n"
    return 'python3 -c ' + shlex.quote(script)
