"""Dated delivery evidence. No colour, scheduler, domain rules or WB client.

Inputs are supplied by the owners of dated scopes, facts and metric rules.
They must be read from the supplied transaction, including on the final CAS.
An incomplete result never authorizes replay of either publication.
"""
from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from packages.application.cycle_catalog_scopes import CycleCatalogScopes
from packages.application.owned_history_worker_capability import fingerprint
from packages.application.ready_publication import canonical, readonly
from packages.business_time import default_business_as_of_date

TABLE = 'sheet_vitrina_v1_day_publication'
PARTS = ('main', 'finance')
FINANCE_CRITICAL = ('finance_amount_mismatch', 'finance_critical_failure')
READY_FIELDS = ('as_of_date', 'bundle_version', 'snapshot_id', 'publication_operation_id',
                'publication_attempt_id', 'refreshed_at')
DELIVERY_FIELDS = (*READY_FIELDS, 'history_edition_id', 'history_day_binding', 'history_day_catalog_revisions')
_READY_OPERATION = ContextVar('day_ready_operation', default=None)
_HISTORY_OPERATION = ContextVar('day_history_operation', default=None)


@contextmanager
def reserve_history(receipt, recovery=None):
    """Pass only exact pending identities through the admitted worker's capture."""
    if recovery:
        claims = {recovery['part']: fingerprint(recovery)}
    else:
        claims = {part: row['history_intent'] for part, row in receipt.get('day_publication', {}).items()
                  if part in PARTS and row.get('history_intent')}
    value = dict(cycle_id=receipt['cycle_id'], business_date=receipt['business_date'], claims=claims)
    token = _HISTORY_OPERATION.set((receipt.get('job_id'), value) if claims else None)
    try:
        yield
    finally:
        _HISTORY_OPERATION.reset(token)


def history_operation(owner):
    bound = _HISTORY_OPERATION.get()
    if bound and owner and owner.get('job_id') and owner['job_id'] == bound[0]:
        return bound[1]


@contextmanager
def reserve_ready(day, operation_id, entrypoint=None, receipt=None, history_config=None):
    token = _READY_OPERATION.set((day, operation_id, entrypoint, receipt, history_config))
    try:
        yield
    finally:
        _READY_OPERATION.reset(token)


def ready_operation(day):
    bound = _READY_OPERATION.get()
    return bound[1] if bound and bound[0] == day else None


def closing_cycle(day):
    """Use the date admitted for this writer throughout preparation and CAS."""
    bound = _READY_OPERATION.get()
    if bound and bound[0] == day and bound[3]:
        receipt = bound[3]
        yesterday = datetime.fromisoformat(receipt['business_date']).date() - timedelta(days=1)
        if yesterday.isoformat() == day:
            return receipt['cycle_id']


def finish_candidate(plan, current_state, refreshed_at):
    """Only the reserved cycle can accept a fully materialized, unpublished plan."""
    bound = _READY_OPERATION.get()
    if not bound or bound[0] != plan.as_of_date:
        return plan
    day, operation_id, entrypoint, receipt, history_config = bound
    reader = getattr(entrypoint, 'day_publication_inputs', None)
    if not hasattr(reader, 'prepare'):
        return plan
    try:
        prepared = reader.prepare(plan, current_state, refreshed_at)
    except Exception as exc:
        # Failure to prove inputs must not replace the normal cycle outcome.
        receipt['day_publication'] = {part: dict(day=day, reason='day_inputs_unavailable',
            error=type(exc).__name__[:80]) for part in PARTS}
        return plan
    receipt['day_publication'] = cycle_evidence(entrypoint, receipt, history_config,
        ready_id=operation_id, prepared=prepared)
    return bind_day_inputs(plan, receipt)


def _same_writer(operation, versions):
    if not isinstance(versions, dict) or versions.get('as_of_date') != operation['day']:
        return False
    if operation['target'] == 'ready':
        return versions.get('publication_operation_id') == operation['operation_id']
    return bool(operation.get('ready')) and all(
        versions.get(k) == operation['ready'].get(k) and versions.get(k) for k in READY_FIELDS)


class DayChanged(ValueError):
    """Read the current operation and current day again before doing more work."""


def legacy_date_filter(conn, column):
    """Never move a supervised yesterday into the legacy old-date writer."""
    if column not in {'target_date', 'as_of_date'}:
        raise ValueError('unexpected_date_column')
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
        return ''
    return f' AND NOT EXISTS (SELECT 1 FROM {TABLE} d WHERE d.day={column})'


def unmanaged(runtime, dates):
    if not dates or not hasattr(runtime, 'db_path') or not Path(runtime.db_path).is_file():
        return dates
    with readonly(runtime.db_path) as conn:
        if not legacy_date_filter(conn, 'target_date'):
            return dates
        managed = {r[0] for r in conn.execute(f'SELECT DISTINCT day FROM {TABLE} WHERE day BETWEEN ? AND ?',
                                              (min(dates), max(dates)))}
    return [day for day in dates if day not in managed]


@dataclass(frozen=True)
class Source:
    snapshot_date: str
    version: str
    observed_at: str
    requested: tuple[str, ...]
    received: tuple[str, ...]
    complete: bool
    fresh: bool
    reason: str = ''
    attempts: int = 0
    exhausted: bool = False
    recoverable: bool = True


@dataclass(frozen=True)
class Cell:
    """Independent calculated result at the existing row_id and compact wire format."""
    metric_key: str
    row_kind: str
    group_id: str
    nm_id: int | None
    fields: list
    provenance: dict | None = None


@dataclass(frozen=True)
class DayInputs:
    day: str
    part: str
    scopes: CycleCatalogScopes
    rules_version: str
    # From the independent manifest, never inferred from returned cells.
    required: dict[str, tuple[str, ...]]  # row_id -> input source keys
    coverage: dict[str, tuple[str, ...]]  # source -> qualified required identities
    sources: dict[str, Source]
    cells: dict[str, Cell]
    # A qualified dash is different from an omitted result.
    allowed_blanks: dict[str, str]
    incomplete_reason: str = ''
    # 0307 scope.public(facts_by_day)['day_scopes'], from this same read.
    # The legacy catalogue alone cannot prove activity or auto obligations.
    day_scopes: dict[str, dict] | None = None
    # Source fingerprints and the dated metric decision, including omissions.
    evidence: dict | None = None


def _catalog(scopes, day):
    # rows, visible and facts are current/all-date projections. In particular
    # they may already contain tomorrow's SKU or tomorrow's product group.
    settings = scopes.settings_by_date.get(day, {})
    return dict(facts=sorted(settings), working=sorted(scopes.working_by_date.get(day, ())),
        groups={str(nm): row.get('product_type') for nm, row in settings.items()},
        assortment={str(nm): row.get('in_assortment') for nm, row in settings.items()})


def _bind_scope(inputs, catalog):
    """Bind the independent, dated 0307 result, never derive rules from deliveries."""
    day, scopes = inputs.day, inputs.scopes
    dated = (inputs.day_scopes or {}).get(day)
    if (not scopes.version or scopes.error or day not in scopes.working_by_date
            or day not in scopes.settings_by_date or not isinstance(dated, dict)
            or dated.get('business_date') != day or not isinstance(dated.get('scope_version'), str)
            or not dated['scope_version'].strip()):
        return False
    # Keep the evaluated evidence as well as the producer's opaque version.
    # A changed assignment must invalidate a pin even if a version is reused.
    scope = dict(business_date=day, scope_version=dated['scope_version'])
    for key in ('candidate_nm_ids', 'working_nm_ids', 'pending_nm_ids', 'unknown_assortment_nm_ids',
                'unmapped_nm_ids', 'ordered_nm_ids', 'applicable_nm_ids', 'auto_required_nm_ids',
                'auto_reconciliation_nm_ids'):
        ids = dated.get(key)
        if (not isinstance(ids, (list, tuple)) or any(type(n) is not int or n <= 0 for n in ids)
                or len(ids) != len(set(ids))):
            return False
        scope[key] = sorted(ids)
    if (scope['candidate_nm_ids'] != catalog['facts'] or scope['working_nm_ids'] != catalog['working']
            or scope['unknown_assortment_nm_ids'] or scope['unmapped_nm_ids']):
        return False
    candidates = {str(n) for n in catalog['facts']}
    for key in ('item_ids', 'group_membership', 'assortment_state', 'auto_obligation'):
        values = dated.get(key)
        if not isinstance(values, dict) or len(values) != len(candidates):
            return False
        scope[key] = {str(n): value for n, value in values.items()}
        if set(scope[key]) != candidates:
            return False
    if (scope['group_membership'] != catalog['groups']
            or not all(isinstance(s, str) and s for s in (*catalog['groups'].values(), *scope['item_ids'].values()))
            or len(set(scope['item_ids'].values())) != len(candidates)):
        return False
    states = {'included': True, 'excluded': False, 'pending': None}
    for nm, setting in scopes.settings_by_date[day].items():
        state = scope['assortment_state'][str(nm)]
        obligation = scope['auto_obligation'][str(nm)]
        if (state not in states or setting.get('assortment_state', state) != state
                or 'in_assortment' not in setting or setting['in_assortment'] is not states[state]
                or not isinstance(obligation, dict) or not obligation.get('reason')
                or obligation.get('state') not in ('required', 'not_required', 'requires_reconciliation')):
            return False
    for key, mapping, state in (
            ('working_nm_ids', 'assortment_state', 'included'),
            ('pending_nm_ids', 'assortment_state', 'pending'),
            ('auto_required_nm_ids', 'auto_obligation', 'required'),
            ('auto_reconciliation_nm_ids', 'auto_obligation', 'requires_reconciliation')):
        expected = [n for n in catalog['facts'] if (scope[mapping][str(n)] if mapping == 'assortment_state'
                    else scope[mapping][str(n)]['state']) == state]
        if scope[key] != expected:
            return False
    if (not set(scope['ordered_nm_ids']) <= set(catalog['facts'])
            or set(scope['applicable_nm_ids']) != set(scope['working_nm_ids'] + scope['auto_required_nm_ids'])
            or not set(scope['auto_required_nm_ids'] + scope['auto_reconciliation_nm_ids'])
            <= set(scope['working_nm_ids'] + scope['pending_nm_ids'])):
        return False
    catalog['day_scope'] = scope
    return True


def _timestamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError('day_aware_time_required')
    return parsed.astimezone(timezone.utc)


def _date_matches(day, part, at):
    if part not in PARTS or day != default_business_as_of_date(at):
        raise DayChanged('outside_yesterday')
    local = at.astimezone(ZoneInfo('Asia/Tbilisi'))
    if part == 'main' and (local.date().isoformat() == day or local.hour < 5):
        raise DayChanged('day_control_slot_not_reached')


def _excused_orders(inputs, catalog, source, expected, retained):
    """Keep physical request/response and retry scope intact. Excuse only the
    exact two blank rows with proof from this main observation and roster.
    """
    from packages.application.day_sources import FUNNEL
    scope = catalog.get('day_scope')
    proofs = (inputs.evidence or {}).get('order_omissions')
    if (inputs.part != 'main' or not scope or not isinstance(proofs, dict)
            or set(source.requested) != set(expected) or len(source.requested) != len(expected)
            or not set(source.received) <= set(expected) or len(source.received) != len(set(source.received))
            or 'report:' + inputs.day not in source.received or not source.version or not source.observed_at
            or set(expected) != {'report:' + inputs.day, *(f'sku:{n}' for n in catalog['facts'])}
            or source.snapshot_date != inputs.day or source.complete is not True or source.fresh is not True):
        return {}, set()
    result, conflicts = {}, set()
    for nm in scope['candidate_nm_ids']:
        item = proofs.get(str(nm))
        if not item or nm in scope['ordered_nm_ids'] or nm in scope['auto_required_nm_ids']:
            continue
        reason = 'outside_assortment' if scope['assortment_state'][str(nm)] == 'excluded' else 'inactive'
        if item != dict(day=inputs.day, source=FUNNEL, version=source.version,
                        scope_version=scope['scope_version'], reason=reason):
            continue
        pair = (f'SKU:{nm}|orderCount', f'SKU:{nm}|orderSum')
        if all(inputs.required.get(rid) == (FUNNEL,) and inputs.allowed_blanks.get(rid)
               and rid in inputs.cells and inputs.cells[rid].fields and inputs.cells[rid].fields[0] in (None, '')
               for rid in pair):
            # A previous observation can precede the first Ready write. Its
            # accepted numbers still preclude qualifying a later blank pair.
            if any(rid in retained and retained[rid]['cell']['fields'][0] not in (None, '') for rid in pair):
                conflicts.add(f'sku:{nm}')
            else:
                result[str(nm)] = item
    return result, conflicts


def _assessment(inputs, retained=None):
    from packages.application.day_sources import FUNNEL
    from packages.application.web_vitrina_compact_table import CELL_FIELDS
    from packages.application.web_vitrina_history_compiler import digest as content_digest
    from packages.application.web_vitrina_view_model import _group_id
    day, scopes = inputs.day, inputs.scopes
    catalog = _catalog(scopes, day)
    reason = inputs.incomplete_reason
    if not _bind_scope(inputs, catalog):
        reason = reason or 'day_catalog_unproven'
    dependencies = {key for keys in inputs.required.values() for key in keys}
    if (not inputs.rules_version or not inputs.required or not dependencies or not all(inputs.required.values())
            or dependencies != set(inputs.coverage) or not set(inputs.allowed_blanks) <= set(inputs.required)):
        reason = reason or 'day_requirements_unproven'
    scope_proven = not reason
    gaps = {}
    omissions = {}
    for key, expected in inputs.coverage.items():
        source = inputs.sources.get(key)
        if not expected or not all(expected) or len(set(expected)) != len(expected):
            gaps[key] = dict(reason='expected_scope_unknown', attempts=0, state='unknown', missing=[])
            continue
        if not source:
            gaps[key] = dict(reason='source_missing', attempts=0, state='missing', missing=sorted(expected))
            continue
        missing = set(expected) - (set(source.requested) & set(source.received))
        source_reason = source.reason
        if key == FUNNEL:
            if scope_proven and (inputs.evidence or {}).get('order_omissions'):
                omissions, conflicts = _excused_orders(inputs, catalog, source, expected, retained or {})
                missing.difference_update('sku:' + n for n in omissions)
                if conflicts:
                    missing.update(conflicts)
                    source_reason = 'accepted_value_missing'
                    reason = reason or source_reason
            fields = (inputs.evidence or {}).get('missing_funnel_fields')
            if fields and source.complete:
                missing.update('sku:' + n for n in fields)
                source_reason = 'fact_missing'
        if (not source.version or source.snapshot_date != day or not source.observed_at
                or source.complete is not True or source.fresh is not True or missing
                or len(source.received) != len(set(source.received))):
            state = ('unrecoverable' if not source.recoverable else
                     'exhausted' if source.exhausted else 'missing')
            gaps[key] = dict(reason=source_reason or 'source_coverage_unproven',
                attempts=source.attempts, state=state, missing=sorted(missing))
        else:
            _timestamp(source.observed_at)
    accepted = {}
    for row_id, required in inputs.required.items():
        cell = inputs.cells.get(row_id)
        if not scope_proven or not cell or not required or any(key in gaps or key not in inputs.coverage for key in required):
            continue
        if (not row_id or not cell.metric_key or cell.row_kind not in {'sku', 'group', 'total'}
                or (cell.row_kind == 'sku' and (type(cell.nm_id) is not int or str(cell.nm_id) not in catalog['groups']
                    or cell.group_id != _group_id(catalog['groups'][str(cell.nm_id)])
                    or row_id != f'SKU:{cell.nm_id}|{cell.metric_key}'))
                or len(cell.fields) != len(CELL_FIELDS)
                or (cell.fields[0] in (None, '') and not inputs.allowed_blanks.get(row_id))):
            continue
        if (cell.fields[0] in (None, '') and retained and row_id in retained
                and retained[row_id]['cell']['fields'][0] not in (None, '')):
            reason = reason or 'accepted_value_missing'
            continue
        accepted[row_id] = asdict(cell)
    if gaps:
        reason = reason or 'sources_incomplete'
    if inputs.evidence:
        reason = reason or inputs.evidence.get('reason', '')
    if set(accepted) != set(inputs.required):
        reason = reason or 'calculation_incomplete'
    # Keep the exact input, including observed times and evidence for allowed
    # omissions. digest rejects NaN and Infinity. Conversion freezes mutable input.
    data = dict(day=day, part=inputs.part, rules_version=inputs.rules_version,
        catalog=catalog, required=inputs.required, coverage=inputs.coverage,
        sources={k: asdict(v) for k, v in inputs.sources.items() if k in inputs.coverage},
        allowed_blanks=inputs.allowed_blanks, cells=accepted, gaps=gaps, reason=reason)
    if inputs.evidence:
        data['evidence'] = dict(inputs.evidence)
        data['evidence'].pop('order_omissions', None)
        if omissions:
            data['evidence']['order_omissions'] = omissions
    revision = content_digest(data)
    return json.loads(canonical(dict(data, revision=revision, catalog_version=scopes.version)))


def _read(conn, day, part):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'", (TABLE,)).fetchone():
        return None
    row = conn.execute(f'SELECT body FROM {TABLE} WHERE day=? AND part=?', (day, part)).fetchone()
    if not row:
        return None
    body = json.loads(row[0])
    if (body['day'], body['part']) != (day, part):
        raise DayChanged('day_receipt_identity_changed')
    return body


def status(runtime, day, part):
    """No DDL, scheduling, recovery or mutation on an indicator read."""
    with readonly(runtime.db_path) as conn:
        return _read(conn, day, part)


def committed_result(runtime, day, part, *, timeout=5):
    """Read the last committed receipt on a fresh connection, including after a crash.

    The consumer can deduplicate by (day, part, sequence) and ignore older
    sequences. No in-transaction notification or second status store.
    """
    from packages.application.fbs_current_snapshot_policy import open_current_snapshot_readonly
    with closing(open_current_snapshot_readonly(runtime.db_path, timeout=timeout)) as conn:
        conn.execute('BEGIN')
        body = _read(conn, day, part)
        if body and body.get('confirmed_at'):
            seal = conn.execute(f'SELECT seal FROM {TABLE} WHERE day=? AND part=?', (day, part)).fetchone()[0]
            if not seal or seal != _seal(body):
                raise DayChanged('day_receipt_unsealed')
    if body is None:
        return None
    accepted = body['accepted']
    if (accepted['day'], accepted['part']) != (day, part):
        raise DayChanged('day_receipt_identity_changed')
    delivery = body.get('delivery') or {}
    versions = body.get('versions') or {}
    proof = None
    diagnostics = {}
    if body.get('confirmed_at'):
        from packages.application.web_vitrina_history_compiler import digest as content_digest
        material = {k: v for k, v in accepted.items() if k not in ('revision', 'catalog_version')}
        if (delivery.get('revision') != accepted['revision'] or delivery.get('day') != day
                or delivery.get('part') != part or delivery['ready']['matches'] is not True
                or delivery['history']['matches'] is not True or body['reason']
                or accepted['reason'] or accepted['gaps'] or body.get('pending')
                or content_digest(material) != accepted['revision']
                or content_digest(accepted['cells']) != delivery['history']['content']):
            raise DayChanged('day_receipt_unproven')
        proof = dict(confirmed_at=body['confirmed_at'], ready=delivery['ready'], history=delivery['history'])
    elif not body.get('finance_failure'):
        # Only dated omissions proved by the evaluator. An unavailable whole
        # report does not make every requested SKU a known individual gap.
        evidence = accepted.get('evidence') or {}
        missing = evidence.get('missing_nm_ids', [])
        diagnostics = dict(
            missing_nm_ids=missing[:256], missing_count=len(missing),
            unknown_scope=evidence.get('unknown_scope') is True,
            reasons=[{k: item.get(k) for k in ('source', 'code', 'nm_id')}
                     for item in evidence.get('reasons', [])[:128]],
            reason_count=evidence.get('reason_count', 0),
            gaps=[dict(source=key, code=gap.get('reason'), state=gap.get('state'),
                       attempts=gap.get('attempts')) for key, gap in list(accepted['gaps'].items())[:16]])
    return dict(day=day, part=part, operation_id=body['operation_id'], sequence=body.get('sequence', 0),
        generation=body['generation'], planned_at=body['planned_at'], started_at=body['started_at'],
        accepted_at=body['accepted_at'], recovery_origin=body.get('recovery_origin'),
        finance_failure=None if proof else body.get('finance_failure'),
        reason=body['reason'], revision=accepted['revision'], rules_version=accepted['rules_version'],
        scope_version=accepted['catalog'].get('day_scope', {}).get('scope_version'),
        source_versions={k: v['version'] for k, v in accepted['sources'].items()},
        versions=versions, confirmation=proof, diagnostics=diagnostics)


@contextmanager
def _write(runtime):
    from packages.application.registry_upload_db_backed_runtime import _connect
    with closing(_connect(runtime.db_path)) as conn, conn:
        if conn.in_transaction:
            raise DayChanged('day_owner_transaction_required')
        conn.execute('PRAGMA busy_timeout=1000')
        conn.execute('BEGIN IMMEDIATE')
        conn.execute(f'''CREATE TABLE IF NOT EXISTS {TABLE}(
            day TEXT NOT NULL, part TEXT NOT NULL, body TEXT NOT NULL, seal TEXT, PRIMARY KEY(day,part))''')
        yield conn


def _seal(body):
    return canonical(dict(rows=sorted(body['accepted']['cells']), sources=sorted(body['accepted']['sources']),
        raw=body['delivery']['raw'], content=body['delivery']['history']['content']))


def _save(conn, body):
    body['sequence'] = body.get('sequence', 0) + 1
    raw = canonical(body)
    if len(raw.encode()) > 16 * 1024**2:
        raise DayChanged('day_receipt_limit')
    seal = _seal(body) if body.get('confirmed_at') else None
    changed = conn.execute(f'''INSERT INTO {TABLE}(day,part,body,seal) VALUES(?,?,?,?)
        ON CONFLICT(day,part) DO UPDATE SET body=excluded.body,seal=excluded.seal WHERE seal IS NULL''',
        (body['day'], body['part'], raw, seal))
    if changed.rowcount != 1:
        raise DayChanged('day_closed')


class DayPublication:
    """Single writer under the cycle owner. Work is always confined to one part.

    read_inputs(conn, day, part) reads the dated manifest and current evidence
    without network or writes. Consumers pull committed_result after commit.
    """
    def __init__(self, runtime, history_root, *, now, read_inputs):
        self.runtime = runtime
        self.root = Path(history_root)
        self.now = now
        self.read_inputs = read_inputs

    def _today(self, day, part):
        now = self.now()
        _date_matches(day, part, now)
        return now

    def _current(self, conn, day, part, retained=None):
        inputs = self.read_inputs(conn, day, part)
        if not isinstance(inputs, DayInputs) or (inputs.day, inputs.part) != (day, part):
            raise DayChanged('day_inputs_unavailable')
        return _assessment(inputs, retained)

    def observe(self, day, part, *, operation_id, planned_at, started_at, recovery_of=None, prepared=None):
        """Capture acceptance *before* looking at delivery. No blind reuse."""
        self._today(day, part)
        _date_matches(day, part, _timestamp(planned_at))
        _date_matches(day, part, _timestamp(started_at))
        if not operation_id:
            raise ValueError('day_operation_required')
        with _write(self.runtime) as conn:
            old = _read(conn, day, part)
            if old and old.get('confirmed_at'):
                return old
            if recovery_of is not None and (not old or old['generation'] != recovery_of):
                raise DayChanged('day_recovery_superseded')
            started = _timestamp(started_at)
            if old:
                if old['operation_id'] == operation_id:
                    return old  # idempotent readback, never reapply this observation
                if started <= _timestamp(old['started_at']):
                    raise DayChanged('day_late_observation')
                if old.get('pending'):
                    raise DayChanged('day_readback_required')
            if prepared is not None:
                self.read_inputs.stage(conn, day, part, operation_id, prepared)
            retained = dict(old['retained'] if old else {})
            current = self._current(conn, day, part, retained)
            from packages.application.day_publication_projection import ctr_day_scopes
            from packages.application.day_publication_retention import ctr_aggregate
            scopes = ctr_day_scopes(current['catalog'].get('day_scope', {}), day)
            for rid, cell in current['cells'].items():
                inputs = {k: current['sources'][k] for k in current['required'][rid]}
                prior = retained.get(rid, {})
                if any(k in prior.get('inputs', {}) and _timestamp(s['observed_at']) <
                       _timestamp(prior['inputs'][k]['observed_at']) for k, s in inputs.items()):
                    raise DayChanged('day_source_clock_regressed')
                retained[rid] = dict(cell=cell, revision=current['revision'],
                    inputs={k: dict(version=v['version'], observed_at=v['observed_at']) for k, v in inputs.items()})
                if ctr_aggregate(rid):
                    # An opening count may be accepted while views and CTR
                    # still belong to a different, earlier observation.
                    retained[rid]['ctr_scope'] = scopes.get(rid.partition('|')[0])
            body = dict(day=day, part=part, operation_id=operation_id, planned_at=planned_at,
                sequence=old.get('sequence', 0) if old else 0,
                started_at=started_at, accepted_at=self._today(day, part).isoformat(),
                accepted=current, retained=retained, reason=current['reason'] or 'delivery_unverified',
                attempts=old['attempts'] if old and old['accepted']['revision'] == current['revision'] else {},
                generation=uuid4().hex)
            if recovery_of is not None:
                # A retry gets its own operation, never a fabricated full-cycle
                # receipt. Carry the original admission through successive retries.
                body['recovery_origin'] = old.get('recovery_origin') or dict(
                    operation_id=old['operation_id'], planned_at=old['planned_at'],
                    started_at=old['started_at'], revision=old['accepted']['revision'])
            # An ordinary wait cannot resolve a critical finance finding.
            # Keep its original time even if the projection missed both events.
            if part == 'finance' and old and body['reason'] not in FINANCE_CRITICAL:
                if old['reason'] in FINANCE_CRITICAL:
                    body['finance_failure'] = {k: old[k] for k in ('operation_id', 'accepted_at', 'reason')}
                elif old.get('finance_failure'):
                    body['finance_failure'] = old['finance_failure']
            _save(conn, body)
            return body

    def _guard(self, conn, body):
        day, part = body['day'], body['part']
        self._today(day, part)
        current = _read(conn, day, part)
        if not current or current['generation'] != body['generation'] or current != body:
            raise DayChanged('day_superseded')
        if (current.get('confirmed_at') or
                self._current(conn, day, part, current['retained'])['revision'] != body['accepted']['revision']):
            raise DayChanged('day_inputs_changed')
        return current

    def intent(self, body, target, *, operation_id, ready=None):
        """Before the original cycle writer runs, bind its identity and destination."""
        from packages.application.day_publication_readback import destination, _ready
        day, part = body['day'], body['part']
        with _write(self.runtime) as conn:
            current = self._guard(conn, body)
            if target == 'history':
                previous = current['pending']
                if (previous['target'] != 'ready' or not previous.get('initial') or ready['as_of_date'] != day
                        or previous['operation_id'] != ready['publication_operation_id']):
                    raise DayChanged('day_ready_intent_changed')
                _ready(conn, day, ready['publication_operation_id'], ready['publication_attempt_id'],
                       accepted=body['accepted'])
            elif target != 'ready' or current.get('pending'):
                raise DayChanged('day_readback_required')
            before = destination(conn, self.runtime, self.root, day)
            pending = dict(initial=True, target=target, day=day, part=part, count=0,
                operation_id=operation_id, revision=current['accepted']['revision'],
                issued_at=self._today(day, part).isoformat(), before=before, ready=ready)
            current.update(pending=pending, generation=uuid4().hex, reason='delivery_outcome_unknown')
            _save(conn, current)
            return current

    def verify(self, day, part, *, operation_id, versions, resolved=None):
        """Read both visible projections, then validate their identities while committing."""
        from packages.application.day_publication_readback import compare, VisibleCatalogChanged, PointerMetadataChanged
        body = status(self.runtime, day, part)
        if body and body.get('confirmed_at'):
            return body
        if not body or body['operation_id'] != operation_id:
            raise DayChanged('day_superseded')
        self._today(day, part)
        pending = body.get('pending')
        if resolved and (resolved != pending or not _same_writer(resolved, versions)):
            raise DayChanged('day_readback_superseded')
        if pending and not resolved and not (pending.get('initial') and pending['target'] == 'history'
                and all(versions.get(k) == v for k, v in pending['ready'].items())):
            raise DayChanged('day_readback_required')
        if body['accepted']['reason']:
            return body
        for attempt in range(2):
            evidence = compare(self.runtime, self.root, body['accepted'], versions, self.now())
            try:
                return self._commit_comparison(body, versions, resolved, evidence)
            except (VisibleCatalogChanged, PointerMetadataChanged):
                if attempt:
                    raise
                # A current-only edit during the read can still change what
                # the user sees. Repeat both reads, never the publications.

    def _commit_comparison(self, body, versions, resolved, evidence):
        from packages.application.day_publication_readback import hold, revalidate
        day, part = body['day'], body['part']
        guard = getattr(self.read_inputs, 'hold_rules', nullcontext)
        with guard(), hold(self.runtime, self.root), _write(self.runtime) as conn:
            current = self._guard(conn, body)
            revalidate(conn, self.runtime, self.root, day, evidence)
            current.pop('pending', None)
            current.pop('absent', None)
            current['versions'] = {k: versions[k] for k in DELIVERY_FIELDS if k in versions}
            current.update(delivery=evidence, generation=uuid4().hex)
            missing = [key for key in ('ready', 'history') if not evidence[key]['matches']]
            current['reason'] = 'delivery_mismatch' if missing else ''
            if resolved:
                target = resolved['target']
                exhausted = target in missing and not resolved.get('initial') and resolved['count'] >= resolved['limit']
                current['attempts'][target] = dict(count=resolved['count'], outcome='applied',
                    operation_id=resolved['operation_id'], exhausted=exhausted,
                    reason='delivery_exhausted' if exhausted else current['reason'])
            if not missing:
                current['confirmed_at'] = self._today(day, part).isoformat()
            _save(conn, current)
            # Last checks after staging the proof and before releasing either
            # publication lock. Nothing here is observable as a confirmation
            # outside SQLite until the owner transaction actually commits.
            if self._current(conn, day, part, body['retained'])['revision'] != body['accepted']['revision']:
                raise DayChanged('day_inputs_changed')
            revalidate(conn, self.runtime, self.root, day, evidence)
            self._today(day, part)
        return current

    def due(self, day, part):
        """One work item per unavailable source and exact qualified scope.

        Existing temporal attempts/backoff remain authoritative. A verified
        source is never requested merely because a publication is missing.
        """
        from packages.application import sheet_vitrina_v1_live_plan as live
        now = self._today(day, part)
        body = status(self.runtime, day, part)
        if not body or body.get('confirmed_at'):
            return []
        if body.get('pending'):
            return [dict(action='readback', operation=body['pending'])]
        with readonly(self.runtime.db_path) as conn:
            self._guard(conn, body)
        result = []
        accepted = body['accepted']
        for key, gap in accepted['gaps'].items():
            if gap['state'] != 'missing':
                continue
            state = self.runtime.load_temporal_source_closure_state(source_key=key, target_date=day,
                slot_kind=live.TEMPORAL_SLOT_YESTERDAY_CLOSED)
            if state and state.state != live.CLOSURE_STATE_SUCCESS and (
                    state.state == live.CLOSURE_STATE_EXHAUSTED or not live._closure_attempt_is_due(state, now)):
                continue
            result.append(dict(action='collect', day=day, part=part, source_key=key,
                revision=accepted['revision'], missing=gap['missing'], coverage=accepted['coverage'][key]))
        if not accepted['reason']:
            if body.get('absent'):
                target = body['absent']['target']
                if body['attempts'][target]['exhausted']:
                    return []
                return [dict(action='deliver', day=day, part=part, target=target, revision=accepted['revision'])]
            if not body.get('delivery'):
                return [dict(action='verify', day=day, part=part)]
            for target in ('ready', 'history'):
                if not body['delivery'][target]['matches'] and not body['attempts'].get(target, {}).get('exhausted'):
                    result.append(dict(action='deliver', day=day, part=part, target=target,
                                       revision=accepted['revision']))
        return result

    def recover(self, day, part, *, versions, readback, deliver, limit, cycle_owner=None):
        """One delivery, then read the exact operation even on a normal return.

        The domain port owns its publication CAS. It receives only the accepted
        part and exact before-images. It must reject superseded inputs/targets.
        No producer is called while the previous attempt remains uncertain.
        """
        from packages.application.day_publication_readback import destination, hold, revalidate
        if type(limit) is not int or limit < 1:
            raise ValueError('day_delivery_budget_required')
        self._today(day, part)
        body = status(self.runtime, day, part)
        if not body or body.get('confirmed_at') or body['accepted']['reason']:
            return body
        if body.get('pending'):
            return self._resolve(body, readback)
        # Even after a confirmed absence, re-read both channels before a send.
        if not body.get('absent'):
            body = self.verify(day, part, operation_id=body['operation_id'], versions=versions)
        actions = self.due(day, part)
        if not actions or actions[0]['action'] != 'deliver':
            return body
        action = actions[0]
        target = action['target']
        with hold(self.runtime, self.root, create=True), _write(self.runtime) as conn:
            body = self._guard(conn, body)
            if body.get('absent'):
                before = body['absent']['before']
                if before != destination(conn, self.runtime, self.root, day):
                    raise DayChanged('day_destination_changed')
            else:
                if body['delivery'][target]['matches']:
                    raise DayChanged('day_already_delivered')
                revalidate(conn, self.runtime, self.root, day, body['delivery'])
                before = destination(conn, self.runtime, self.root, day)
            count = body['attempts'].get(target, {}).get('count', 0) + 1
            operation = dict(action, operation_id=uuid4().hex, count=count, limit=limit,
                issued_at=self._today(day, part).isoformat(), before=before)
            if cycle_owner is not None:
                operation['cycle_owner'] = cycle_owner
            if target == 'history':
                ready = body.get('absent', {}).get('ready') or body['versions']
                operation['ready'] = {k: ready[k] for k in READY_FIELDS}
            body.update(pending=operation, reason='delivery_outcome_unknown', generation=uuid4().hex)
            _save(conn, body)
        try:
            deliver(json.loads(canonical(operation)), json.loads(canonical(body['accepted'])))
        except Exception:
            pass  # Delivery responses are not evidence, including exceptions.
        return self._resolve(body, readback)

    def _resolve(self, body, readback):
        operation = body['pending']
        # A read-only probe must bind the exact operation, target and revision.
        # "absent" requires positive proof the original writer is terminal.
        result = readback(json.loads(canonical(operation)))
        if (not result or result.get('operation') != operation or result.get('terminal') is not True
                or result.get('outcome') not in {'absent', 'applied'}):
            return body
        day, part, target = body['day'], body['part'], operation['target']
        if result['outcome'] == 'applied':
            versions = result.get('versions')
            if not _same_writer(operation, versions) or not all(versions.get(k) for k in READY_FIELDS):
                return body
            if target == 'history' or versions.get('history_day_binding'):
                if not versions.get('history_edition_id') or not versions.get('history_day_binding'):
                    return body
                try:
                    return self.verify(day, part, operation_id=body['operation_id'], versions=versions,
                                       resolved=operation)
                except Exception:
                    # The writer is terminal even if its evidence is now stale.
                    # Record only that outcome under a generation CAS. Never
                    # confirm it or resend its effect on this observation.
                    return self._recheck(body, versions)
            # A Ready response can be read after either side of the handoff.
            # An omitted binding is not proof that History never started.
            if result.get('history_not_started') is not True:
                return self._recheck(body, versions)
            try:
                return self._record_readback(body, result)
            except DayChanged:
                return self._recheck(body, versions)
        return self._record_readback(body, result)

    def _recheck(self, body, versions):
        operation = body['pending']
        with _write(self.runtime) as conn:
            current = _read(conn, body['day'], body['part'])
            self._today(body['day'], body['part'])
            if current != body:
                raise DayChanged('day_readback_superseded')
            current.pop('pending')
            current.pop('absent', None)
            current.pop('delivery', None)
            current['attempts'][operation['target']] = dict(count=operation['count'],
                operation_id=operation['operation_id'], outcome='applied', exhausted=False,
                reason='delivery_needs_recheck')
            current.update(reason='delivery_needs_recheck', generation=uuid4().hex,
                versions={k: versions[k] for k in DELIVERY_FIELDS if k in versions})
            _save(conn, current)
            return current

    def _record_readback(self, body, result):
        operation = body['pending']
        day, part, target = body['day'], body['part'], operation['target']
        from packages.application.day_publication_readback import destination, hold
        prepared = result.get('prepared_ready') is True
        with hold(self.runtime, self.root) if prepared else nullcontext(), _write(self.runtime) as conn:
            current = _read(conn, day, part)
            self._today(day, part)
            if current != body:
                raise DayChanged('day_readback_superseded')
            if prepared:
                from packages.application.day_publication_readback import prepared_ready_absent
                if (target != 'ready' or result['outcome'] != 'absent'
                        or destination(conn, self.runtime, self.root, day) != operation['before']
                        or not prepared_ready_absent(conn, self.runtime, operation)):
                    raise DayChanged('day_prepared_ready_changed')
            current.pop('pending')
            failed = result['outcome'] == 'absent'
            exhausted = failed and not operation.get('initial') and operation['count'] >= operation['limit']
            current['attempts'][target] = dict(count=operation['count'], outcome=result['outcome'],
                operation_id=operation['operation_id'], exhausted=exhausted,
                reason='delivery_exhausted' if exhausted else 'delivery_absent' if failed else '')
            current.update(reason=current['attempts'][target]['reason'] or 'delivery_unverified',
                           generation=uuid4().hex)
            if failed:
                current['absent'] = operation
            else:
                current.pop('absent', None)
                current.pop('delivery', None)
                if target == 'ready' and not result['versions'].get('history_day_binding'):
                    ready = {k: result['versions'][k] for k in READY_FIELDS}
                    from packages.application.day_publication_readback import _ready
                    pin, _ = _ready(conn, day, ready['publication_operation_id'], ready['publication_attempt_id'],
                                    accepted=current['accepted'])
                    if any(pin[k] != ready[k] for k in ('bundle_version', 'snapshot_id', 'refreshed_at')):
                        raise DayChanged('day_ready_changed')
                    # The original sequence stopped before starting History.
                    # Ready is now proved. Queue only its missing successor.
                    before = destination(conn, self.runtime, self.root, day)
                    if before['current'] != operation['before']['current']:
                        raise DayChanged('day_history_changed')
                    current['absent'] = dict(day=day, part=part, target='history', ready=ready, before=before)
                    current['attempts']['history'] = dict(count=0, exhausted=False)
                    current['reason'] = 'history_not_started'
                    _save(conn, current)
                    return current
            _save(conn, current)
        return current


def bind_day_inputs(plan, receipt):
    """Carry the accepted material hash through the real Ready writer.

    The renderer may still reject or preserve a cell. Verification compares
    actual results in addition to this binding, never this marker alone.
    """
    parts = {part: proof['revision'] for part, proof in receipt['day_publication'].items()
             if proof.get('revision') and proof['day'] == plan.as_of_date
             and (proof.get('confirmed_at') or proof['operation_id'] == receipt['cycle_id'])}
    if not parts:
        return plan
    return replace(plan, metadata={**plan.metadata, 'day_publication':
        dict(day=plan.as_of_date, parts=parts)})


def cycle_evidence(entrypoint, receipt, history_config, *, ready_id=None, history=False, prepared=None):
    """Journal each target before its own writer, verify after durable completion."""
    day = (datetime.fromisoformat(receipt['business_date']).date() - timedelta(days=1)).isoformat()
    reader = getattr(entrypoint, 'day_publication_inputs', None)
    result = {}
    if not reader:
        return {part: {'day': day, 'reason': 'day_inputs_unavailable'} for part in PARTS}
    if ready_id and prepared is None and hasattr(reader, 'prepare'):
        # Inventory bindings and the final closed-day economics are attached
        # by the Ready owner. An early live-plan freeze cannot attest them.
        return {part: {'day': day, 'reason': 'day_inputs_pending'} for part in PARTS}
    service = DayPublication(entrypoint.runtime, history_config.candidate_root / 'history',
        now=entrypoint.now_factory, read_inputs=reader)
    for part in PARTS:
        try:
            if ready_id:
                body = service.observe(day, part, operation_id=receipt['cycle_id'],
                    started_at=receipt['started_at'], planned_at=receipt['slot_utc'], prepared=prepared)
                if not body.get('confirmed_at') and not body['accepted']['reason']:
                    body = service.intent(body, 'ready', operation_id=ready_id)
            elif history:
                body = status(entrypoint.runtime, day, part)
                if not body.get('confirmed_at') and not body['accepted']['reason']:
                    if body['operation_id'] != receipt['cycle_id']:
                        raise DayChanged('day_superseded')
                    versions = receipt['final_versions']
                    body = service.intent(body, 'history', operation_id=receipt['cycle_id'],
                        ready={key: versions[key] for key in READY_FIELDS})
            else:
                body = service.verify(day, part, operation_id=receipt['cycle_id'], versions=receipt['final_versions'])
            saved = committed_result(entrypoint.runtime, day, part)
            if saved is None or saved['generation'] != body['generation']:
                raise DayChanged('day_superseded')
            result[part] = dict(day=day, operation_id=saved['operation_id'], revision=saved['revision'],
                sequence=saved['sequence'], reason=saved['reason'],
                confirmed_at=(saved['confirmation'] or {}).get('confirmed_at'))
            if history and body.get('pending', {}).get('target') == 'history':
                result[part]['history_intent'] = fingerprint(body['pending'])
        except Exception as exc:
            # Preserve the cycle's own terminal state and the other part. No
            # provider payload, exception text or raw cells in the cycle log.
            result[part] = dict(day=day, reason='day_evidence_unproven', error=type(exc).__name__[:80])
    return result


def resume_day(entrypoint, day, *, before_cycle=False):
    """Use the existing owner and retry path. Never start a full-date refresh.

    The source owner implements collect(task) with its own persisted attempt
    and scope. The delivery owner supplies readback, deliver, limit and the
    same history_root as its worker. A terminal Ready readback needs explicit
    history_not_started from the owner of the handoff to authorize a first
    History delivery. No WB client is passed to a delivery.
    """
    port = getattr(entrypoint, 'day_publication_recovery', None)
    reader = getattr(entrypoint, 'day_publication_inputs', None)
    result = {}
    for part in PARTS:
        body = status(entrypoint.runtime, day, part)
        if not body or body.get('confirmed_at'):
            continue
        if not reader or not port:
            result[part] = 'day_recovery_unavailable'
            continue
        service = DayPublication(entrypoint.runtime, port.history_root,
            now=entrypoint.now_factory, read_inputs=reader)
        try:
            actions = service.due(day, part)
            if actions and actions[0]['action'] in ('readback', 'deliver'):
                body = service.recover(day, part, versions=body.get('versions', {}),
                    readback=port.readback, deliver=port.deliver, limit=port.limit)
                if before_cycle and actions[0]['action'] == 'readback' and body.get('absent'):
                    body = service.recover(day, part, versions=body.get('versions', {}),
                        readback=port.readback, deliver=port.deliver, limit=port.limit)
            elif actions and actions[0]['action'] == 'verify' and body.get('versions', {}).get('history_day_binding'):
                body = service.verify(day, part, operation_id=body['operation_id'], versions=body['versions'])
            elif actions and actions[0]['action'] == 'collect' and not before_cycle:
                for action in actions:
                    service._today(day, part)
                    try:
                        port.collect(action)
                    except Exception:
                        # Its canonical attempt/backoff is authoritative.
                        # Still process other independent missing sources.
                        continue
                now = service._today(day, part).isoformat()
                body = service.observe(day, part, operation_id=uuid4().hex,
                    planned_at=now, started_at=now, recovery_of=body['generation'])
                if not body['accepted']['reason']:
                    # This revision was first calculated here, before either
                    # writer was started. Reserve only the first destination.
                    from packages.application.day_publication_readback import destination
                    with _write(service.runtime) as conn:
                        body = service._guard(conn, body)
                        body.update(absent=dict(day=day, part=part, target='ready',
                            before=destination(conn, service.runtime, service.root, day)),
                            generation=uuid4().hex, reason='ready_not_started')
                        body['attempts']['ready'] = dict(count=0, exhausted=False)
                        _save(conn, body)
            result[part] = 'confirmed' if body.get('confirmed_at') else body['reason']
        except Exception as exc:
            result[part] = type(exc).__name__[:80]
    if result:
        from packages.application.day_indicator_delivery import after_publication
        after_publication(entrypoint)
    return result


def unresolved(runtime, day):
    """A new shared writer cannot overtake an unknown outcome."""
    return any((status(runtime, day, part) or {}).get('pending') for part in PARTS)
