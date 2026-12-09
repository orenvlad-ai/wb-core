"""Server-local production launcher adapter for one exact HELD buyer transfer.

The installed canonical target supplies all filesystem/service endpoints. The
request contains reviewed identities only. Preview never provisions a schema;
apply delegates once to the native transaction, which rechecks its source CAS
under real locks. Interrupted submission is readback-only through this adapter.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

from apps.production_apply_contract import AdapterError, AmbiguousSubmit
from packages.application import business_data_maintenance_pause as pause
from packages.application import business_data_schedule_profile as schedule
from packages.application import business_data_write_barrier as barrier
from packages.application.business_data_deploy_protection import _clients
from packages.application.business_data_formula_resume import _bytes, assert_no_partial_transition
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application import wb_buyer_cycle_stage as stage
from packages.application import wb_buyer_held_transfer as core

ROOT = Path(__file__).resolve().parents[1]
TARGET_RELATIVE = 'artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json'
CONTRACT = 'wb_buyer_held_transfer_v1'
FIELDS = {'window_id', 'baseline_fingerprint', 'expected_owner', 'owner',
          'expected_policy_fingerprint', 'expected_sha', 'actor', 'budget_seconds', 'reserve_seconds'}


def _require(condition, reason):
    if not condition:
        raise AdapterError(reason)


def _validate(request, operation_id):
    _require(isinstance(request, dict) and set(request) == FIELDS, 'buyer-transfer-request-fields')
    barrier._validate_identifier(operation_id, label='operation_id')
    _require(barrier._validate_identifier(request['window_id'], label='window_id') == request['window_id'],
             'buyer-transfer-window-invalid')
    _require(barrier._validate_actor(request['actor']) == request['actor'], 'buyer-transfer-actor-invalid')
    for field in ('baseline_fingerprint', 'expected_policy_fingerprint'):
        _require(barrier._validate_fingerprint(request[field]) == request[field], 'buyer-transfer-fingerprint-invalid')
    _require(request['expected_owner'] in {'legacy', 'cycle'} and request['owner'] in {'legacy', 'cycle'}
             and request['expected_owner'] != request['owner'], 'buyer-transfer-explicit-owner-required')
    _require(isinstance(request['expected_sha'], str) and re.fullmatch('[0-9a-f]{40}', request['expected_sha']),
             'buyer-transfer-installed-sha-invalid')
    for key, value in (('budget_seconds', 2400), ('reserve_seconds', 9600)):
        _require(type(request[key]) in (int, float) and request[key] == value, 'buyer-transfer-reviewed-budget-required')


def _target():
    # No target/runtime/env override or remote command is accepted from a request.
    target = json.loads(_bytes(ROOT / TARGET_RELATIVE))
    _require(all(target.get(key) == value for key, value in (
        ('target_id', 'wb_core_eu_hosted_runtime_active'), ('target_status', 'active'),
        ('target_role', 'primary_live'), ('target_lifecycle', 'current_live'))), 'buyer-transfer-canonical-target-required')
    _require(target.get('target_dir') == str(ROOT), 'buyer-transfer-run-on-installed-target')
    runtime_raw = (target.get('runtime_env') or {}).get('REGISTRY_UPLOAD_RUNTIME_DIR')
    env_raw = target.get('environment_file')
    _require(isinstance(runtime_raw, str) and isinstance(env_raw, str), 'buyer-transfer-target-paths-absent')
    runtime_dir, env_file = Path(runtime_raw), Path(env_raw)
    _require(runtime_dir.is_absolute() and env_file.is_absolute()
             and runtime_dir == runtime_dir.resolve() and env_file == env_file.resolve(),
             'buyer-transfer-target-paths-not-canonical')
    runtime = RegistryUploadDbBackedRuntime(runtime_dir)
    _require(runtime.db_path.is_file(), 'buyer-transfer-operational-source-absent')
    return runtime, env_file, schedule.fingerprint(target)


def _matches(receipt, request, operation_id, runtime):
    saved = receipt['request']
    _require(all(saved.get(key) == value for key, value in request.items())
             and saved.get('operation_id') == operation_id and saved.get('app_dir') == str(ROOT)
             and saved.get('runtime_dir') == str(runtime.runtime_dir.resolve())
             and saved.get('db_path') == str(runtime.db_path.resolve()), 'buyer-transfer-existing-request-conflict')


class WbBuyerHeldTransferAdapter:
    def preview(self, request, operation_id):
        _validate(request, operation_id)
        runtime, env_file, target_fingerprint = _target()
        observed = core.transfer_status(runtime, operation_id)
        _require(observed['receipt'] is None, 'buyer-transfer-prior-submit-readback-only')
        _require(observed['current_owner'] == request['expected_owner']
                 and observed['current_policy_fingerprint'] == request['expected_policy_fingerprint'],
                 'buyer-transfer-policy-prestate-changed')
        state, held = core._binding(runtime.runtime_dir, request)
        schedule.assert_no_partial_transition(runtime.runtime_dir)
        assert_no_partial_transition(runtime.runtime_dir)
        selector = schedule.load_selector(runtime.runtime_dir)
        _require(selector is not None, 'buyer-transfer-selected-calendar-required')
        deployment = core._deployment(ROOT, request['expected_sha'])
        systemd, _, activity = _clients(runtime.runtime_dir, env_file, include_activity_reader=True)
        quiet = pause.readback(runtime.runtime_dir, systemd=systemd, activity_reader=activity)
        _require(quiet.get('quiet') is True, 'buyer-transfer-quiet-required')
        pause._unchanged(state, quiet)
        with stage.connect(runtime) as con:
            con.execute('BEGIN')
            source = core._source(con)
        material = dict(request=dict(request), operation_id=operation_id, target_fingerprint=target_fingerprint,
            runtime_dir=str(runtime.runtime_dir), db_path=str(runtime.db_path), deployment_fingerprint=deployment,
            pause_fingerprint=schedule.fingerprint(state), barrier_fingerprint=schedule.fingerprint(held),
            selector_fingerprint=schedule.fingerprint(selector), source_fingerprint=source,
            policy_fingerprint=observed['current_policy_fingerprint'])
        return dict(operation_id=operation_id, target=str(runtime.db_path),
            scope=dict(action=CONTRACT, **request), prestate_sha256=schedule.fingerprint(material),
            candidate_sha256=schedule.fingerprint(dict(action=CONTRACT, operation_id=operation_id, **request)),
            recovery=dict(kind='native_held_transfer_receipt', operation_id=operation_id,
                source_facts='immutable buyer observations retained; progress derived from those facts',
                policy_before='SQLite receipt policy_before', next_action='readback only; exact native recovery separately'),
            prepared=material)

    def apply(self, request, operation_id, preview):
        fresh = self.preview(request, operation_id)
        _require(all(fresh[key] == preview.get(key) for key in ('prestate_sha256', 'candidate_sha256')),
                 'buyer-transfer-preview-compare-and-swap')
        runtime, env_file, _ = _target()
        systemd, _, activity = _clients(runtime.runtime_dir, env_file, include_activity_reader=True)
        try:
            # One call only. No adapter resume or automatic retry after ambiguity.
            core.transfer(runtime, operation_id=operation_id, app_dir=ROOT,
                systemd=systemd, activity_reader=activity,
                expected_source_fingerprint=fresh['prepared']['source_fingerprint'], **request)
        except Exception as exc:
            raise AmbiguousSubmit('buyer-transfer-submit-readback-only') from exc
        return dict(operation_id=operation_id, disposition='submitted')

    def readback(self, request, operation_id):
        _validate(request, operation_id)
        runtime, _, _ = _target()
        try:
            observed = core.transfer_status(runtime, operation_id)
        except Exception:
            return dict(operation_id=operation_id, state='ambiguous', reason='buyer-transfer-native-readback-unproven')
        if observed['receipt'] is not None:
            _matches(observed['receipt'], request, operation_id, runtime)
        state = {'not_found': 'not_submitted', 'committed': 'applied', 'superseded': 'failed'}.get(
            observed['status'], 'ambiguous')
        return dict(operation_id=operation_id, state=state, native_status=observed['status'],
            current_owner=observed['current_owner'], current_policy_fingerprint=observed['current_policy_fingerprint'],
            receipt=observed['receipt'])
