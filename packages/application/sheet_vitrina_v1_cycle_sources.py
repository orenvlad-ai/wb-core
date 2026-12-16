"""Dormant owned collect/derive seam; canonical evaluator remains hash-pinned.

The short fresh-pin orchestration mirrors the original block.build_plan. No
formula, source execution or material calculation is implemented here.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
import re
from weakref import WeakKeyDictionary
from packages.application.sheet_vitrina_v1_live_plan import (
    SheetVitrinaV1LivePlanBlock, SheetVitrinaV1Envelope, _CollectedBuildSources,
    _is_valid_temporal_candidate, _plain_jsonable, ARCHIVED_ONLY_SOURCE_KEYS,
)


class DayProtectedLivePlan(SheetVitrinaV1LivePlanBlock):
    """For sealed inputs, consume only their existing exact dated slot."""

    def collect_due_current(self, day, states):
        """A current-only legacy retry must not refresh its managed neighbour."""
        from packages.application import sheet_vitrina_v1_live_plan as live
        from packages.application.cycle_catalog_scopes import load_cycle_scopes
        from packages.application.vitrina_economics import EFFECTIVE_DATE
        now = self.now_factory()
        keys = {s.source_key for s in states if s.target_date == day and
                s.slot_kind == live.TEMPORAL_SLOT_TODAY_CURRENT and
                s.source_key in live.CURRENT_SNAPSHOT_ONLY_SOURCE_KEYS and
                s.state in live.CLOSURE_PENDING_STATES and live._closure_attempt_is_due(s, now)}
        if not keys or day != live.current_business_date_iso(now):
            return []
        config = self.runtime.load_current_state().config_v2
        enabled = (live.reporting_config(self.runtime.db_path, config)[0] if day >= EFFECTIVE_DATE
                   else sorted((row for row in config if row.enabled), key=lambda row: row.display_order))
        scopes = load_cycle_scopes(self.runtime.db_path, legacy_config=enabled, registry_config=config, dates=[day])
        slot = live.TEMPORAL_SLOT_TODAY_CURRENT
        self._load_live_sources(scopes.config('full') if scopes.mode == 'unified' else enabled,
            [live.SheetVitrinaV1TemporalSlot(slot, slot, day)], None, closure_config=enabled,
            execution_mode=live.EXECUTION_MODE_PERSISTED_RETRY, source_keys=keys)
        return sorted(keys)

    def list_due_closed_day_retries(self):
        from packages.application.day_publication import unmanaged
        from packages.application.sheet_vitrina_v1_live_plan import CLOSURE_STATE_EXHAUSTED
        due = super().list_due_closed_day_retries()
        legacy = unmanaged(self.runtime, {item.target_date for item in due})
        return [item for item in due if item.target_date in legacy and item.state != CLOSURE_STATE_EXHAUSTED]

    def _capture_temporal_source_with_acceptance(self, **kwargs):
        from packages.application import sheet_vitrina_v1_live_plan as live
        if kwargs['temporal_slot'] == live.TEMPORAL_SLOT_YESTERDAY_CLOSED:
            from packages.application.day_publication_protection import preserve_source
            from packages.application.ready_publication import readonly
            day, key = kwargs['column_date'], kwargs['source_key']
            with readonly(self.runtime.db_path) as conn:
                frozen = preserve_source(conn, day, key)
            if frozen:
                cached = self._load_slot_snapshot_status(source_key=key, temporal_slot=kwargs['temporal_slot'],
                    temporal_policy=kwargs['temporal_policy'], column_date=day, requested_nm_ids=kwargs['requested_nm_ids'],
                    snapshot_role=kwargs['accepted_role'], require_closed_day_fresh=True)
                if cached is None:
                    missing = live._build_closure_retry_status(closure_state=None, **{
                        name: kwargs[name] for name in ('source_key', 'temporal_slot', 'temporal_policy',
                                                        'column_date', 'requested_nm_ids')})
                    return live._append_status_note(missing, 'day_closed_snapshot_unavailable'), None
                status, payload, observed = cached
                return live._append_status_note(status,
                    f'resolution_rule=accepted_closed_snapshot_preserved; accepted_at={observed}'), payload
        return super()._capture_temporal_source_with_acceptance(**kwargs)


class CollectedLivePlanSources:
    """Opaque invocation lifetime, never a persistence or raw-outcome API."""
    __slots__ = ('__weakref__',)


@dataclass
class _Invocation:
    sources: _CollectedBuildSources
    args: tuple
    kwargs: dict
    runtime_context: tuple


class SheetVitrinaCycleSources:
    def __init__(self, block: SheetVitrinaV1LivePlanBlock, *, expected_business_date=None):
        self.block = block
        self.expected_business_date = expected_business_date
        self._source_collections: WeakKeyDictionary = WeakKeyDictionary()

    def collect_sources(self, *args, **kwargs) -> CollectedLivePlanSources:
        """Capture the existing source effects once; do not derive/publish a plan.

        Uses the same invocation arguments as build_plan, including one-shot
        selectors. Collection is not read-only: existing capture/cache effects,
        mature buyout, rollover and web sync retain their original behavior.
        """
        from packages.application.ready_publication import capture_build_inputs
        args = list(args)
        for index in (3, 4):
            if len(args) > index and args[index] is not None:
                args[index] = tuple(args[index])
        for key in ("source_keys", "metric_keys"):
            if kwargs.get(key) is not None:
                kwargs[key] = tuple(kwargs[key])
        collected = _CollectedBuildSources()
        invocation = _Invocation(collected, tuple(args), dict(kwargs),
            (self.block, self.block.runtime, Path(self.block.runtime.runtime_dir).resolve(),
             Path(self.block.runtime.db_path).resolve()))
        with capture_build_inputs(self.block.runtime.db_path, runtime_dir=self.block.runtime.runtime_dir) as source_inputs:
            self.block._build_plan(*args, **kwargs, _collection=collected, _collect_only=True)
        # Material pins from before external collection are deliberately not
        # reused. Every local operand is read again below with fresh pins.
        collected.inputs = deepcopy({key: source_inputs[key] for key in (
            "sources", "consumed", "conflicts", "authority")})
        handle = CollectedLivePlanSources()
        self._source_collections[handle] = invocation
        return handle

    def collected_catalog_version(self, handle):
        return self._owned_collection(handle).sources.effects["sku_catalog_version"][1]

    def derive_collected(self, handle: CollectedLivePlanSources) -> SheetVitrinaV1Envelope:
        """Derive from an owned capture with fresh local pins and no source fetch.

        A handle binds its original request and runtime. Reuse retains source
        outcomes but reopens material/ready operands; all existing source,
        authority, scope and publication guards still apply.
        """
        from packages.application.ready_publication import (
            ReadyPublicationConflict, capture_build_inputs, capture_expected,
            check_build_inputs, check_expected, readonly,
        )
        invocation = self._owned_collection(handle)
        collected = invocation.sources
        from packages.application.sheet_vitrina_v1_cycle import require_cycle_business_date
        if self.expected_business_date is not None:
            require_cycle_business_date(self.expected_business_date, self.block.now_factory())
        args, kwargs = invocation.args, invocation.kwargs
        for attempt in range(1, 4):
            with capture_build_inputs(self.block.runtime.db_path, runtime_dir=self.block.runtime.runtime_dir) as inputs:
                if inputs["authority"] != collected.inputs["authority"]:
                    raise ReadyPublicationConflict("ready_collection_authority_changed")
                inputs.update(deepcopy({key: collected.inputs[key] for key in (
                    "sources", "consumed", "conflicts")}))
                try:
                    # Fail before doing local work if a consumed source already
                    # changed. Reusing older source values is not a rebase.
                    with readonly(self.block.runtime.db_path) as conn:
                        check_build_inputs(conn, inputs)
                        expected = capture_expected(conn, bundle_version=collected.scope[0],
                            as_of_date=collected.scope[1], authority=inputs["authority"])
                    if self.expected_business_date is not None:
                        require_cycle_business_date(self.expected_business_date, self.block.now_factory())
                    collected.coverage_inputs = None
                    plan = self.block._build_plan(*args, **kwargs, _collection=collected,
                        **({'_cycle_business_date': self.expected_business_date}
                           if self.expected_business_date is not None else {}))
                    plan = collected.finalize_coverage(plan)
                    with readonly(self.block.runtime.db_path) as conn:
                        check_build_inputs(conn, inputs)
                        check_expected(conn, expected)
                except ReadyPublicationConflict as exc:
                    if attempt == 3 or not str(exc).startswith((
                        "ready_material_input_changed:", "ready_history_changed_during_build", "ready_target_changed:",
                    )):
                        raise
                    continue
                return replace(plan, metadata={**dict(plan.metadata or {}),
                    "publication_inputs": inputs, "local_derive_attempt": attempt,
                    "local_derive_expected_ready_fingerprint": expected.fingerprint})
        raise AssertionError("bounded local derive did not terminate")

    def _owned_collection(self, handle):
        from packages.application.ready_publication import ReadyPublicationConflict
        if not isinstance(handle, CollectedLivePlanSources) or handle not in self._source_collections:
            raise ReadyPublicationConflict("ready_collection_context_changed")
        invocation = self._source_collections[handle]
        block, runtime, runtime_dir, db_path = invocation.runtime_context
        if (block is not self.block or runtime is not self.block.runtime or runtime_dir != Path(self.block.runtime.runtime_dir).resolve()
                or db_path != Path(self.block.runtime.db_path).resolve()):
            raise ReadyPublicationConflict("ready_collection_context_changed")
        return invocation

    def _compose_closed(self, handle, day, accepted, *, retained_only=False):
        """Owned old-date local invocation; never collect or mutate the main handle.

        Every supported old slot is hydrated from its exact canonical cache.
        Missing non-due operands are a refusal, not an invitation to fetch.
        """
        from packages.application import sheet_vitrina_v1_live_plan as live
        from packages.application.ready_publication import capture_build_inputs, canonical, consume_source, digest, readonly
        from packages.application.sheet_vitrina_v1_closed_backlog import ClosedBacklogConflict, require_cycle_owner, accepted_cached_slot
        require_cycle_owner(self.block.runtime)
        invocation = self._owned_collection(handle)
        main = invocation.sources
        from packages.application.sheet_vitrina_v1_cycle import require_cycle_business_date
        observed_now = self.block.now_factory()
        require_cycle_business_date(main.scope[2], observed_now)
        mode = invocation.kwargs.get('execution_mode', invocation.args[2] if len(invocation.args) > 2 else 'auto_daily')
        if (main.scope[4:] != ([], []) or mode != 'auto_daily'
                or main.scope[1] != live.default_business_as_of_date(observed_now)
                or main.scope[2] != live.current_business_date_iso(observed_now)):
            raise ClosedBacklogConflict('closed_main_full_current_scope_required')
        if day >= main.scope[1]:
            raise ClosedBacklogConflict('closed_date_must_precede_main')
        composed = _CollectedBuildSources(scope=(main.scope[0], day, *deepcopy(main.scope[2:])),
            effects=deepcopy(main.effects), capital_reader=main.capital_reader)
        selected, metrics = [], []
        if retained_only:
            selected = sorted(accepted)
            if not selected or not set(selected) <= {'sales_funnel_history', 'fin_report_daily'}:
                raise ClosedBacklogConflict('closed_retained_source_scope_invalid')
            from packages.application.sheet_vitrina_v1_closed_ready_repair import retained_metric_keys
            metrics = retained_metric_keys(selected, day)
            composed.scope = (*composed.scope[:4], selected, metrics)
        with capture_build_inputs(self.block.runtime.db_path, runtime_dir=self.block.runtime.runtime_dir) as inputs:
            for identity, outcome in main.slots.items():
                key, slot, _, nm_ids, scope_error = identity
                if selected and key not in selected:
                    continue
                if slot == live.TEMPORAL_SLOT_TODAY_CURRENT:
                    composed.slots[identity] = deepcopy(outcome)
                    continue
                policy = live.SOURCE_TEMPORAL_POLICIES[key]
                if key == live.AUTHENTICATED_BUYER_SOURCE_KEY:
                    nm_ids, scope_source = live.load_authenticated_buyer_source_scope(self.block.runtime, day)
                if key == 'stocks':
                    try:
                        nm_ids = live.require_stock_catalog_scope(self.block.runtime.db_path)['nm_ids']
                        scope_error = False
                    except Exception as exc:
                        raise ClosedBacklogConflict('closed_stock_scope_unavailable') from exc
                role = (live.TEMPORAL_ROLE_ACCEPTED_CURRENT if key in live.CURRENT_SNAPSHOT_ONLY_ROLLOVER_SOURCE_KEYS
                        else live.TEMPORAL_ROLE_ACCEPTED_CLOSED)
                cached = self.block._load_slot_snapshot_status(source_key=key, temporal_slot=slot,
                    temporal_policy=policy, column_date=day, requested_nm_ids=list(nm_ids),
                    snapshot_role=role, require_closed_day_fresh=role == live.TEMPORAL_ROLE_ACCEPTED_CLOSED)
                if cached is None:
                    # The persisted authenticated projection has canonical
                    # pre-cutover/unknown-roster unavailability semantics.
                    if key in ARCHIVED_ONLY_SOURCE_KEYS:
                        status, payload = live._capture_live_source(source_key=key, temporal_slot=slot,
                            temporal_policy=policy, column_date=day, requested_nm_ids=list(nm_ids), loader=lambda: None)
                    elif key != live.AUTHENTICATED_BUYER_SOURCE_KEY:
                        raise ClosedBacklogConflict(f'closed_operand_unavailable:{key}:{day}:{role}')
                    else:
                        projection = live.load_authenticated_buyer_daily_projection(self.block.runtime,
                            business_date=day, requested_nm_ids=list(nm_ids))
                        projection['diagnostics'] = {**dict(projection.get('diagnostics') or {}),
                                                     'eligible_scope_source': scope_source}
                        payload = live.authenticated_buyer_projection_payload(projection, business_date=day)
                        if (payload.kind != 'not_available' or payload.diagnostics.get('reason') not in {'pre_cutover', 'eligible_roster_unknown'}):
                            raise ClosedBacklogConflict(f'closed_operand_unavailable:{key}:{day}:{role}')
                        status, payload = live._capture_live_source(source_key=key, temporal_slot=slot,
                            temporal_policy=policy, column_date=day, requested_nm_ids=list(nm_ids), loader=lambda: payload)
                else:
                    status, payload, _ = cached
                    if key not in ARCHIVED_ONLY_SOURCE_KEYS and not accepted_cached_slot(key, status, payload, day):
                        raise ClosedBacklogConflict(f'closed_operand_invalid:{key}:{day}:{role}')
                consume_source(source_key=key, snapshot_date=day)
                composed.slots[(key, slot, day, tuple(nm_ids), scope_error)] = deepcopy((status, payload))
            for item in accepted.values():
                with readonly(self.block.runtime.db_path) as conn:
                    row = conn.execute('SELECT captured_at,payload_json FROM temporal_source_slot_snapshots '
                        'WHERE source_key=? AND snapshot_date=? AND snapshot_role=?',
                        (item['source_key'], day, item['snapshot_role'])).fetchone()
                if row is None or digest(canonical(list(row))) != item['digest']:
                    raise ClosedBacklogConflict('closed_accepted_source_changed:' + item['source_key'])
                proof = inputs['consumed'].get(canonical([item['source_key'], day, item['snapshot_role']]))
                if proof != item:
                    raise ClosedBacklogConflict('closed_accepted_source_not_consumed:' + item['source_key'])
        # Main yesterday is not an operand of this old invocation. Preserve
        # actual today and mature-capture pins, not unused yesterday operands.
        inherited = {name: {key: deepcopy(value) for key, value in main.inputs[name].items()
                            if value['snapshot_date'] != main.scope[1]} for name in ('sources', 'consumed')}
        for name in ('sources', 'consumed'):
            inherited[name].update(deepcopy(inputs[name]))
        composed.inputs = dict(**inherited, conflicts=deepcopy(main.inputs['conflicts']) + inputs['conflicts'],
                               authority=deepcopy(main.inputs['authority']))
        if composed.inputs['authority'] != inputs['authority']:
            raise ClosedBacklogConflict('closed_collection_authority_changed')
        diagnostics = composed.effects['collection_diagnostics']
        diagnostics['as_of_date'] = day
        diagnostics['source_slots'] = [deepcopy(item) for item in diagnostics['source_slots']
            if item['slot_kind'] == live.TEMPORAL_SLOT_TODAY_CURRENT
                and (not selected or item['source_key'] in selected)]
        for identity, (status, payload) in composed.slots.items():
            if identity[1] == live.TEMPORAL_SLOT_YESTERDAY_CLOSED:
                started = live._start_source_slot_diagnostic(source_key=identity[0], temporal_slot=identity[1],
                    requested_date=day, started_at=self.block._diagnostic_timestamp())
                live._append_source_slot_diagnostic(diagnostics, source_started=started,
                    finished_at=self.block._diagnostic_timestamp(), status=status, payload=payload, origin='closed_retained_cache')
        # Canonical derive generates its own unsupported gaps; retain their
        # diagnostic identities without inventing a captured cache operand.
        for item in main.effects['collection_diagnostics']['source_slots']:
            if (item['slot_kind'] == live.TEMPORAL_SLOT_YESTERDAY_CLOSED and item.get('origin') == 'not_supported'
                    and (not selected or item['source_key'] in selected)):
                copied = deepcopy(item); copied['requested_date'] = day
                diagnostics['source_slots'].append(copied)
        new_handle = CollectedLivePlanSources()
        self._source_collections[new_handle] = _Invocation(composed, (),
            dict(as_of_date=day, execution_mode='auto_daily', source_keys=selected, metric_keys=metrics), invocation.runtime_context)
        return new_handle

    def collected_source_summary(self, handle: CollectedLivePlanSources, *, allow_manual_full_scope=False) -> dict:
        """Owned copied proofs only; never expose retained payloads or attempt notes."""
        from packages.application import sheet_vitrina_v1_live_plan as live
        from packages.application.ready_publication import canonical, digest
        from packages.application.sheet_vitrina_v1_cycle import CycleStageFailure, CAPTURE_UNAVAILABLE_KINDS
        invocation = self._owned_collection(handle)
        collected = invocation.sources
        diagnostics = collected.effects['collection_diagnostics']
        captured = {(status.source_key, status.temporal_slot, status.column_date)
                    for status, _ in collected.slots.values()}
        local_keys = {'cost_price', live.OWN_PRODUCT_CAPITAL_SOURCE_KEY, live.SKU_ACTION_SOURCE_KEY}
        recorded = {(item['source_key'], item['slot_kind'], item['requested_date'])
                    for item in diagnostics['source_slots'] if item['source_key'] not in local_keys}
        unsupported = {(item['source_key'], item['slot_kind'], item['requested_date'])
                       for item in diagnostics['source_slots'] if item.get('origin') == 'not_supported'}
        if (not diagnostics.get('finished_at') or not captured <= recorded or not recorded - captured <= unsupported
                or len(captured) != len(collected.slots)):
            raise CycleStageFailure('collection_capture_incomplete')
        mode = invocation.kwargs.get('execution_mode', invocation.args[2] if len(invocation.args) > 2 else 'auto_daily')
        full_scope = (mode == 'auto_daily' or (allow_manual_full_scope and mode == 'manual_operator')) and collected.scope[4:] == ([], [])
        if full_scope:
            # The remaining classification entries are derive-local operands,
            # not external captures. Keep every original source group/slot.
            external = set(live.SOURCE_CLASSIFICATION_GROUPS) - local_keys
            expected = {(key, slot.slot_key, slot.column_date) for key in external
                        for slot in live._build_temporal_slots(as_of_date=collected.scope[1], current_date=collected.scope[2])}
            if recorded != expected or len(recorded) != sum(item['source_key'] not in local_keys for item in diagnostics['source_slots']):
                raise CycleStageFailure('collection_full_scope_incomplete')
        details = {(d["source_key"], d["slot_kind"], d["requested_date"]): d
                   for d in diagnostics["source_slots"]}
        slots = []
        for status, payload in collected.slots.values():
            accepted = _is_valid_temporal_candidate(source_key=status.source_key,
                status=status, payload=payload, column_date=status.column_date,
                temporal_slot=status.temporal_slot)
            # Cycle acceptance never uses the injected synthetic-Finance exception.
            if status.source_key == 'fin_report_daily':
                pagination = (status.diagnostics or {}).get('pagination', {})
                accepted = accepted and pagination.get('complete') is True and pagination.get('terminal_status') == 204
            latest = (status.diagnostics or {}).get('latest_attempt', {}).get('kind')
            if not latest:
                match = re.search(r'(?:^|;)\s*latest_attempt_kind=([^;]+)', status.note)
                latest = match.group(1).strip() if match else status.kind
            kinds = CAPTURE_UNAVAILABLE_KINDS | {'success'}
            if latest not in kinds:
                latest = 'unknown'
            policy = ('archive_only' if status.source_key in ARCHIVED_ONLY_SOURCE_KEYS
                else 'accepted_partial' if accepted and status.kind == 'incomplete'
                else 'accepted_retained' if accepted and latest != status.kind
                else 'accepted_complete' if accepted and status.kind == 'success' else 'unavailable')
            payload_kind = str(getattr(payload, 'kind', '')) if payload is not None else ''
            invalid = ''
            if payload is not None and status.source_key not in ARCHIVED_ONLY_SOURCE_KEYS:
                data = live._payload_diagnostics(payload)
                if payload_kind not in kinds:
                    payload_kind = 'unknown'
                    invalid = 'payload_kind_unknown'
                elif data.get('zero_fill_applied') is True:
                    invalid = 'fabricated_zero_fill'
                elif payload_kind in {'success', 'incomplete'} and live._resolve_freshness(payload) != status.column_date:
                    invalid = 'payload_date_mismatch'
                elif status.kind == 'success' and not accepted:
                    invalid = 'unproved_success_payload'
                elif status.source_key in {'ads_compact', 'fin_report_daily'} and payload_kind == 'incomplete' and not accepted:
                    invalid = 'unproved_partial_payload'
                elif payload_kind not in {'success', 'incomplete'} and getattr(payload, 'items', None):
                    invalid = 'failed_payload_has_items'
            error_code = str((status.diagnostics or {}).get('error_code') or '')
            if not re.fullmatch(r'[A-Za-z0-9_:-]{1,128}', error_code):
                error_code = ''
            slots.append(dict(source_key=status.source_key, temporal_slot=status.temporal_slot,
                date=status.column_date, kind=status.kind, latest_attempt_kind=latest,
                accepted=bool(accepted), accepted_digest=digest(canonical(_plain_jsonable(payload))) if accepted else '',
                requested_count=status.requested_count, covered_count=status.covered_count,
                missing_count=len(status.missing_nm_ids), policy=policy,
                payload_present=payload is not None, payload_kind=payload_kind, invalid_payload_reason=invalid,
                outcome_digest=digest(canonical(_plain_jsonable(payload))), error_code=error_code))
            if status.source_key in {"seller_funnel_snapshot", "web_source_snapshot", "promo_by_price"}:
                from packages.application.wb_bot_status import retry_metadata
                detail = details.get((status.source_key, status.temporal_slot, status.column_date), {})
                slots[-1].update(**retry_metadata(status.note), origin=detail.get("origin"), read_at=detail.get("finished_at"),
                                 missing_ids=list(status.missing_nm_ids)[:25])
        for item in collected.effects['collection_diagnostics']['source_slots']:
            if item.get('origin') == 'not_supported' and (item['source_key'], item['slot_kind'], item['requested_date']) not in captured:
                slots.append(dict(source_key=item['source_key'], temporal_slot=item['slot_kind'],
                    date=item['requested_date'], kind='not_available', latest_attempt_kind='not_available',
                    accepted=False, accepted_digest='', policy='temporal_role_unavailable'))
        return dict(scope_fingerprint=digest(canonical(collected.scope)),
            provenance_fingerprint=digest(canonical(collected.inputs)),
            bundle_version=collected.scope[0], as_of_date=collected.scope[1],
            business_date=collected.scope[2], collection_complete=True, full_scope=full_scope, slots=slots)
