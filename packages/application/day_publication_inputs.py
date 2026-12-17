"""Accept a cycle's final dated calculation before either delivery.

The cycle owns collection and the Ready transformations. This reader never
collects a source, reads a delivered value as the expected one, or derives a
roster from a response. The two parts share the immutable recovery plan.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import asdict, replace
import hashlib
import json
import sqlite3
from types import SimpleNamespace
import zlib

from packages.application.day_publication import (
    Cell, DayChanged, DayInputs, PARTS, Source, _date_matches, _read,
)
from packages.application.ready_publication import (
    MATERIAL_TABLES, canonical, capture_authority, capture_material, check_build_inputs, check_pinned_authority,
)
from packages.application.web_vitrina_compact_table import CELL_FIELDS
from packages.application.web_vitrina_history_compiler import digest
from packages.business_time import current_business_date_iso, default_business_as_of_date


_INPUTS = 'sheet_vitrina_v1_day_publication_inputs'
_PLANS = 'sheet_vitrina_v1_day_publication_plans'
_COMPLETENESS = CELL_FIELDS.index('completeness_state')
_MISSING = CELL_FIELDS.index('missing_sku_count')
# The catalog is checked by dated identities, not counters for unrelated dates.
# Ready itself writes the derived inventory history and the projection.
_MATERIAL = tuple(k for k in MATERIAL_TABLES if k not in {
    'sheet_vitrina_v1_nomenclature_items', 'sheet_vitrina_v1_sku_groups',
    'sheet_vitrina_v1_warehouse_business_projection_current_rows',
} and not k.startswith('sheet_vitrina_v1_inventory_history_'))


class _CandidateRuntime:
    """Use the very same period renderer, with only its Ready input substituted."""

    def __init__(self, runtime, plan, state, refreshed):
        self.runtime = runtime
        self.plan = replace(plan, metadata={**plan.metadata, 'ready_publication_target': {
            'bundle_version': state.bundle_version, 'as_of_date': plan.as_of_date}})
        self.state = state
        self.status = SimpleNamespace(refreshed_at=refreshed, as_of_date=plan.as_of_date,
                                     temporal_slots=plan.temporal_slots)

    def __getattr__(self, name):
        return getattr(self.runtime, name)

    def load_current_state(self, **kwargs):
        return self.state

    def list_sheet_vitrina_ready_snapshot_dates_any_bundle(self, *, date_from, date_to):
        if date_from != self.plan.as_of_date or date_to != date_from:
            raise DayChanged('day_candidate_window_changed')
        return [date_from]

    def load_sheet_vitrina_ready_snapshot(self, *, as_of_date):
        if as_of_date != self.plan.as_of_date:
            raise DayChanged('day_candidate_date_changed')
        return self.plan

    load_sheet_vitrina_ready_snapshot_any_bundle = load_sheet_vitrina_ready_snapshot

    def load_sheet_vitrina_refresh_status(self, *, as_of_date):
        self.load_sheet_vitrina_ready_snapshot(as_of_date=as_of_date)
        return self.status

    load_sheet_vitrina_refresh_status_any_bundle = load_sheet_vitrina_refresh_status


def _project(runtime, plan, state, refreshed, now):
    from packages.application.calculation_parameters import _calculation_parameters_schema_ready
    from packages.application.calculation_parameters_v4 import _proxy_v4_schema_ready
    from packages.application.day_publication_readback import read_visible
    from packages.application.web_vitrina_window_read_context import borrowed_operational_connection
    conn = borrowed_operational_connection(runtime.db_path)
    # The renderer's parameter constructors otherwise attempt schema bootstrap.
    if not conn or not _calculation_parameters_schema_ready(conn) or not _proxy_v4_schema_ready(conn):
        raise DayChanged('day_parameters_unavailable')
    return read_visible(_CandidateRuntime(runtime, plan, state, refreshed), plan.as_of_date, now)


def _roster(conn, runtime, day, now, proof):
    from packages.application.cycle_catalog_scopes import build_scopes, _retained_facts
    from packages.application.sku_catalog import read_catalog_snapshot, catalog_read_mode
    mode = catalog_read_mode()
    if mode == 'legacy' or mode != proof['mode']:
        raise DayChanged('day_catalog_mode_changed')
    scopes = build_scopes(read_catalog_snapshot(conn), dates=[day], mode=mode, registry_config=(),
        legacy_config=[SimpleNamespace(nm_id=n) for n in proof['legacy']])
    scopes = replace(scopes, retained_by_date=_retained_facts(conn, [day], now, runtime.runtime_dir))
    observations = {int(n): facts for n, facts in proof['observations'].items()}
    return scopes, scopes.day_scope(day, observations)


def _rules(conn, runtime, part, proof):
    from packages.application.metric_directory import day_rules
    from packages.application.registry_upload_db_backed_runtime import _load_metric_items
    row = conn.execute('SELECT bundle_version FROM registry_upload_current_state WHERE slot=1').fetchone()
    if not row or row[0] != proof['bundle']:
        raise DayChanged('day_registry_changed')
    state = SimpleNamespace(metrics_v2=_load_metric_items(conn, row[0]))
    rules = day_rules(runtime, state=state, facilities=proof['facilities'], fbs_source=proof['fbs_source'])
    return _policies(rules, part)


def _policies(rules, part):
    return {key: p for key, p in rules['policies'].items() if p['role'] == part}


def _pins(conn, runtime, day, part, keys):
    """The operational transaction owns all SQL reads, including the last CAS."""
    from packages.application.day_publication_readback import _auxiliary
    from packages.application.owned_history_native_ack import source_stamp
    pin = capture_authority(runtime.runtime_dir, db_path=runtime.db_path)
    check_pinned_authority(conn, pin)
    material = _MATERIAL if part == 'main' else tuple(k for k in _MATERIAL if k.startswith('registry_upload_'))
    temporal = [list(row) for row in conn.execute("""
        SELECT source_key,snapshot_role,revision FROM sheet_vitrina_v1_ready_temporal_revisions
        WHERE snapshot_date=? ORDER BY source_key,snapshot_role""", (day,)) if row[0] in keys]
    result = dict(authority=pin, material=capture_material(conn, tables=material), temporal=temporal)
    if part == 'finance':
        from packages.application.sheet_vitrina_v1_live_plan import TEMPORAL_SLOT_YESTERDAY_CLOSED
        result['closure'] = [list(r) for r in conn.execute('''
            SELECT source_key,state,attempt_count,next_retry_at,last_attempt_at FROM temporal_source_closure_state
            WHERE target_date=? AND slot_kind=? ORDER BY source_key''',
            (day, TEMPORAL_SLOT_YESTERDAY_CLOSED)) if r[0] in keys]
    if part == 'main':
        from packages.application.ads_spend_verification import verified_days
        from packages.application.day_source_reader import read_day_evidence
        from packages.application.wb_incident_policy import canonical_seller_id
        result['campaigns'] = read_day_evidence(conn, day=day).version
        charges = verified_days(conn, canonical_seller_id(), [day]).get(day, {})
        result['charges'] = digest(canonical({n: asdict(verdict) for n, verdict in charges.items()}))
        result['auxiliary'] = _auxiliary(source_stamp(runtime.runtime_dir, runtime.db_path), runtime.db_path)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name="
                        "'wb_buyer_authenticated_observations'").fetchone():
            result['buyer'] = digest([list(row) for row in conn.execute("""
                SELECT o.run_id,o.nm_id,o.status,o.measured_at,o.payload_json,r.status
                FROM wb_buyer_authenticated_observations o
                JOIN wb_buyer_authenticated_runs r USING(run_id) WHERE o.business_date=?
                ORDER BY o.run_id,o.nm_id""", (day,))])
    return digest(result)


def _manifest(policies, scope):
    """Build row identities independently of the calculated or delivered rows."""
    levels = {'TOTAL': ['TOTAL'], 'GROUP': ['GROUP:' + name for name in
              sorted(set(scope['group_membership'].values()))],
              'SKU': ['SKU:' + str(n) for n in scope['candidate_nm_ids']]}
    required = {}
    for rule in policies.values():
        for level, spec in rule['levels'].items():
            for prefix in levels[level]:
                rid = prefix + '|' + spec['key']
                if rid in required or not spec['sources']:
                    raise DayChanged('day_requirements_ambiguous')
                required[rid] = tuple(spec['sources'])
    return required


def _bound_receipt(raw, receipt):
    """A failure may downgrade a known observation. Other changes require a new version."""
    from packages.application import metric_day_evidence as ev
    normalized = ev._source_receipt(raw)
    if receipt.get('status_kind') and receipt.get('complete') is False:
        normalized['complete'] = False
    return bool(normalized) and all(normalized.get(k) == receipt.get(k)
        for k in normalized.keys() | receipt.keys() if k != 'status_kind')


def _source(conn, key, day, expected, raw, proof, now, missing_fields):
    from packages.application import metric_day_evidence as ev
    from packages.application.sheet_vitrina_v1_live_plan import (
        CLOSURE_STATE_EXHAUSTED, HISTORICAL_CLOSED_DAY_SOURCE_KEYS, TEMPORAL_SLOT_YESTERDAY_CLOSED,
    )
    receipt = proof.sources.get(key, {})
    requested = ev.ids(receipt.get('requested_nm_ids')) or set()
    received = ev.ids(receipt.get('received_nm_ids')) or set()
    issue = proof.issue(key)
    if not issue and not _bound_receipt(raw, receipt):
        issue = 'version_conflict'
    at = ev.instant(receipt.get('source_observed_at'))
    if not at or at > now:
        issue = issue or 'stale'
    if key == ev.ADS and not issue:
        received |= proof.ad_exclusions
    if missing_fields and not issue:
        received -= missing_fields
        issue = 'fact_missing'
    # Receipt completeness authenticates the report itself even when every SKU
    # is optional. Requested identities never come from the returned table.
    def ids(items, report=True):
        return (('report:' + day,) if report else ()) + tuple(f'sku:{n}' for n in sorted(items))
    state = conn.execute("""SELECT state,attempt_count,last_reason,last_attempt_at FROM temporal_source_closure_state
        WHERE source_key=? AND target_date=? AND slot_kind=?""",
        (key, day, TEMPORAL_SLOT_YESTERDAY_CLOSED)).fetchone()
    if state and key == ev.FINANCE and state[0] == CLOSURE_STATE_EXHAUSTED:
        # The daily finance retry budget may reopen on the next business date.
        from types import SimpleNamespace
        from packages.application.sheet_vitrina_v1_live_plan import _finance_exhausted_retry_window_reopened
        if _finance_exhausted_retry_window_reopened(SimpleNamespace(
                state=state[0], source_key=key, last_attempt_at=state[3]), now):
            state = None
    reason = issue if issue == 'version_conflict' else receipt.get('reason') or issue or (state[2] if state else '')
    recoverable = key in HISTORICAL_CLOSED_DAY_SOURCE_KEYS and key != ev.STOCK
    fresh = bool(at and at <= now and receipt.get('fresh') is True and issue not in (
        'wrong_date', 'stale', 'version_conflict'))
    return ids(expected), asdict(Source(receipt.get('source_as_of_date') or day,
        receipt.get('version') or '', receipt.get('source_observed_at') or '',
        ids(requested, bool(receipt)), ids(received, not issue), not issue, fresh,
        str(reason or '')[:160], state[1] if state else 0,
        bool(state and state[0] == CLOSURE_STATE_EXHAUSTED), recoverable))


def _reason(part, result, raw, proof, now):
    from packages.application import metric_day_evidence as ev
    codes = {item['code'] for item in result['reasons']}
    if part == 'finance':
        from packages.application.day_sources import _intact
        report = raw.get(ev.FINANCE, {})
        code = report.get('reason')
        if code in ('finance_amount_mismatch', 'finance_critical_failure'):
            receipt = proof.sources.get(ev.FINANCE, {})
            at = ev.instant(report.get('source_observed_at'))
            ledger = report.get('day_reconciliation') or {}
            if (_intact(report, ev.FINANCE, proof.day) and at and at <= now and report.get('fresh') is True
                    and ev.ids(report.get('requested_nm_ids')) == proof.catalog
                    and _bound_receipt(report, receipt)
                    and (code == 'finance_critical_failure' or report.get('source_digest')
                         and ledger.get('source_digest') == report['source_digest'] and ledger.get('contract_digest')
                         and ev.ids(report.get('received_nm_ids')) == proof.catalog
                         and report.get('pagination', {}).get('complete') is True)):
                return code
            return 'finance_unreconciled'
        if 'finance_unreconciled' in codes:
            return 'finance_unreconciled'
    if result['coverage_complete'] is True:
        return ''
    return 'directory_incomplete' if 'directory_incomplete' in codes else 'metric_coverage_incomplete'


def _order_omissions(proof, source, receipt, decision, blanks):
    """Bind only missing order pairs qualified by the same dated evaluator.

    A 0309 decision is not a blanket exemption for other funnel fields, a
    failed report or an unavailable projected cell. Older readers have none.
    """
    from packages.application import metric_day_evidence as ev
    candidates = getattr(proof, 'order_omissions', None)
    if (not candidates or not source['complete'] or not source['fresh']
            or not proof.order_roster_known or not proof.scope_version
            or receipt.get('response_complete') is not True or receipt.get('preview')
            or ev.ids(receipt.get('requested_nm_ids')) != proof.catalog
            or ev.ids(receipt.get('received_nm_ids')) != proof.covered[ev.ORDERS]):
        return {}
    absent = proof.catalog - proof.covered[ev.ORDERS]
    if ev.ids(receipt.get('missing_nm_ids')) != absent:
        return {}
    blocked = {issue['nm_id'] for cell in decision['cells'].values() if cell['role'] == 'main'
               for issue in cell['reasons'] if issue['source'] == ev.ORDERS}
    qualified = {}
    # A SKU may also be returned for a different funnel metric without
    # either order field. The omission concerns only the order pair.
    for nm in sorted((candidates & proof.catalog) - blocked):
        if (nm in proof.ordered or proof.original_orders.get(str(nm), 0)
                or any(f'SKU:{nm}|{field}' not in blanks or str(nm) in receipt['sku_values'][field]
                       for field in ('orderCount', 'orderSum'))):
            continue
        member = proof.members[str(nm)]
        if member != 'out' and proof.activity[nm] != 'inactive':
            continue
        qualified[str(nm)] = dict(day=proof.day, source=ev.ORDERS, version=source['version'],
            scope_version=proof.scope_version, reason='outside_assortment' if member == 'out' else 'inactive')
    return qualified


def _part(conn, runtime, context, proof, raw, decision, rows, part, now, common):
    from packages.application import metric_day_evidence as ev
    day = context['day']
    policies = _policies(context['rules'], part)
    required = _manifest(policies, context['day_scope'])
    keys = {k for dependencies in required.values() for k in dependencies}
    expected = {key: set() for key in keys}
    missing_fields = {key: set() for key in keys}
    missing_funnel_fields = {}
    originals = {p['levels']['SKU']['key'] for p in policies.values()
                 if 'SKU' in p['levels'] and not p['levels']['SKU']['inputs']}
    cells, blanks = {}, {}
    for rid, deps in required.items():
        check = decision['cells'].get(rid)
        if not check or check['role'] != part or tuple(check['sources']) != deps:
            raise DayChanged('day_metric_manifest_changed')
        for source in deps:
            expected[source].update(check['required_nm_ids'])
        prefix, metric = rid.split('|', 1)
        kind, _, identity = prefix.partition(':')
        # A returned SKU may omit a field. Never re-request a good source
        # simply because the calculation or presentation dropped its value.
        if kind == 'SKU' and metric in originals and check['required'] and check['reasons']:
            nm, source = int(identity), deps[0]
            issue = proof.issue(source, nm)
            if source == ev.PRICE and issue == 'price_stale':
                missing_fields[source].add(nm)
            elif (not issue and any(i['code'] in (
                    'order_pair', 'fact_missing', 'not_published') for i in check['reasons'])
                    and not ev.number(proof.fact(source, nm, metric).get('value'))):
                if source == ev.ORDERS:
                    # A returned order row may lack another funnel field.
                    # Keep its physical identity and queue that gap separately.
                    missing_funnel_fields.setdefault(str(nm), []).append(metric)
                else:
                    missing_fields[source].add(nm)
        row = rows.get(rid)
        if (not row or check['completeness_state'] != 'complete' or check['reasons']
                or check['missing_sku_count'] != 0 or check['received_nm_ids'] != check['required_nm_ids']
                or row['fields'][_COMPLETENESS] != 'complete' or row['fields'][_MISSING] != 0):
            continue
        if (row['metric_key'] != metric or row['row_kind'] != kind.lower()
                or kind == 'GROUP' and row['group_id'] != 'group:' + identity):
            continue
        if row['fields'][0] in (None, ''):
            # A verified absence at one FBS facility can make the precise
            # aggregate optional while other members are still mandatory.
            if not check['quality_reason'] or (kind == 'SKU' and check['required']):
                continue
            blanks[rid] = check['quality_reason']
        cells[rid] = row
    sources, coverage = {}, {}
    for key in sorted(keys):
        if key in (ev.FINANCE, ev.ORDERS, ev.STOCK, ev.FBS):
            expected[key].update(context['fact_nm_ids'])
        coverage[key], sources[key] = _source(conn, key, day, expected[key], raw.get(key, {}),
                                                proof, now, missing_fields[key])
    if part == 'main' and common.get('fbs_observer_unavailable') and ev.FBS in sources:
        sources[ev.FBS].update(complete=False, reason='fbs_observer_unavailable')
    verdict = decision['parts'][part]
    reasons = verdict['reasons']
    problem = _reason(part, verdict, raw, proof, now)
    retained = {k: item['reason'] for k, item in common.get('retained_sources', {}).items() if k in keys}
    omissions = {}
    if (part == 'main' and ev.ORDERS in sources
            and retained.get(ev.ORDERS) in (None, 'observation_missing', 'operands_mismatch')):
        omissions = _order_omissions(proof, sources[ev.ORDERS], raw.get(ev.ORDERS, {}), decision, blanks)
    if retained:
        # Keep just the evaluated blank pairs for _excused_orders to check
        # against previously accepted numbers. A retained cart or any other
        # displayed number remains ineligible for a new confirmation.
        problem = problem or 'publication_retained'
        pairs = {f'SKU:{n}|{key}' for n in omissions for key in ('orderCount', 'orderSum')}
        for rid, deps in required.items():
            if rid not in pairs and not retained.keys().isdisjoint(deps):
                cells.pop(rid, None)
                blanks.pop(rid, None)
    if part == 'finance' and problem != 'finance_amount_mismatch':
        source = sources.get(ev.FINANCE)
        # Only the collector's terminal decision for this exact slot can
        # escalate a missing report. A stale exhausted flag cannot veto success.
        if (source and source['exhausted'] and source['attempts'] > 0
                and not (source['complete'] and source['fresh']
                         and set(coverage[ev.FINANCE]) <= set(source['received']))):
            problem = 'finance_critical_failure'
    rules = digest(policies)
    if _rules(conn, runtime, part, common) != policies:
        raise DayChanged('day_rules_changed')
    evidence = dict(reason=problem, reasons=reasons[:128], reason_count=len(reasons),
        missing_nm_ids=verdict['missing_nm_ids'], unknown_scope=verdict['unknown_scope'],
        rules=rules, inputs=_pins(conn, runtime, day, part, keys),
        receipts=digest({key: raw.get(key) for key in sorted(keys)}))
    if retained:
        evidence['retained_sources'] = retained
    if missing_funnel_fields:
        evidence['missing_funnel_fields'] = {n: sorted(fields) for n, fields in missing_funnel_fields.items()}
    if omissions:
        evidence['order_omissions'] = omissions
    excluded = {k: sorted(proof.projected_zeros[k]) for k in keys if proof.projected_zeros.get(k)}
    if excluded:
        evidence['later_creation_zero_rows'] = excluded
        # Bind only individual zero-valued inputs supplied by the matching
        # checked source. Do not exempt an entire future SKU or a derived row.
        evidence['later_creation_zero_cells'] = {
            f"SKU:{nm}|{spec['key']}": key for rule in policies.values()
            for spec in [rule['levels'].get('SKU')] if spec
            for key, candidates in excluded.items() if tuple(spec['sources']) == (key,) and not proof.issue(key)
            # CTR is observed for individual SKUs. Only its aggregates use views as a weight.
            if not spec['inputs'] or (key == ev.SEARCH and spec['key'] == 'ctr_current'
                                      and tuple(spec['inputs']) == ('views_current',))
            for nm in candidates
            for value in [proof.sources[key].get('facts', {}).get(str(nm), {}).get(spec['key'], {}).get('value')]
            if type(value) in (int, float) and value == 0}
    return dict(day=day, part=part, rules_version=context['rules']['version'], required=required,
        sources=sources, coverage=coverage, cells=cells, allowed_blanks=blanks,
        incomplete_reason=(problem if problem.startswith('finance_') else ''),
        day_scopes={day: context['day_scope']}, evidence=evidence)


def _pack(value):
    data = zlib.compress(value.encode(), level=3)
    return hashlib.sha256(data).hexdigest(), data


def _unpack(key, data):
    if hashlib.sha256(data).hexdigest() != key:
        raise DayChanged('day_input_bytes_changed')
    return zlib.decompress(data).decode()


class DayPublicationInputs:
    def __init__(self, runtime, now):
        self.runtime = runtime
        self.now = now

    def prepare(self, plan, state, refreshed_at):
        """Do expensive rendering and rule evaluation once, before the SQLite writer."""
        from packages.application import metric_day_evidence as ev
        from packages.application.metric_completeness import evaluate_day
        from packages.application.personal_ui_store import digest as rules_digest
        from packages.application.registry_upload_db_backed_runtime import _serialize_sheet_vitrina_plan
        from packages.application.web_vitrina_window_read_context import window_read_context
        day, meta, now = plan.as_of_date, plan.metadata, self.now()
        if day != default_business_as_of_date(now) or day not in plan.date_columns:
            raise DayChanged('outside_yesterday')
        public = meta['sku_catalog_scopes']
        scope = public['day_scopes'][day]
        context = meta['metric_completeness_by_date'][day]
        raw = meta['day_sources_v1'][day]
        from packages.application.day_publication_retention import RETAINED
        if context['rules']['version'] != rules_digest(context['rules']['policies']):
            raise DayChanged('day_rules_changed')
        shadow = meta.get('refresh_diagnostics', {}).get('sku_catalog_completeness_shadow', {})
        observations = {n: item['observations'] for n, item in shadow.get('by_date', {}).get(day, {}).items()}
        common = dict(mode=public['mode'], legacy=public.get('legacy_closure_nm_ids', []),
            retained_sources=meta.get(RETAINED, {}).get(day, {}),
            observations=observations, bundle=state.bundle_version, facilities=context['facilities'],
            fbs_source=ev.FBS if ev.FBS in raw or 'fbs_version' in raw.get(ev.STOCK, {}) else None)
        if (context['day'] != day or context['catalog_version'] != public['catalog_version']
                or not context['catalog_version'] or not context['rules']['version']
                or public.get('error') or context.get('catalog_error') or context['day_scope'] != scope
                or context['scope_version'] != scope['scope_version'] or context['mode'] != public['mode']
                or context['groups'] != scope['group_membership'] or context['fact_nm_ids'] != scope['candidate_nm_ids']):
            raise DayChanged('day_catalog_unproven')
        parts = {}
        with window_read_context(self.runtime.db_path, runtime_dir=self.runtime.runtime_dir) as window:
            conn = window.borrow(self.runtime.db_path)
            check_build_inputs(conn, meta.get('publication_inputs'))
            scopes, current = _roster(conn, self.runtime, day, now, common)
            if current != scope or context['members'] != ev._roster(public, scopes, day)['members']:
                raise DayChanged('day_catalog_changed')
            common['fbs_observer_unavailable'] = bool(public.get('fbs_observer_unavailable') or
                getattr(scopes.retained_by_date, 'observer_unavailable', False))
            if context.get('later_creations') and context['later_creations'] != scopes.later_creations(day):
                context = dict(context, later_creations=[])
            rows = _project(self.runtime, plan, state, refreshed_at, now)
            from packages.application.metric_day_proxy import recheck_proxy
            context = recheck_proxy(conn, context, meta)
            decision = evaluate_day(context, values={rid: row['fields'][0] for rid, row in rows.items()},
                                    today=current_business_date_iso(now),
                                    presentations=meta.get('server_cell_presentation'))
            proof = ev.Evidence(context)
            packed_plan = _pack(_serialize_sheet_vitrina_plan(plan))
            common['plan_id'] = packed_plan[0]
            for part in PARTS:
                if (_read(conn, day, part) or {}).get('confirmed_at'):
                    continue
                try:
                    inputs = _part(conn, self.runtime, context, proof, raw, decision, rows, part, now, common)
                    parts[part] = _pack(canonical(dict(common=common, inputs=inputs)))
                except DayChanged as exc:
                    parts[part] = exc
        return dict(day=day, parts=parts, plan=packed_plan)

    def stage(self, conn, day, part, operation_id, prepared):
        """Publish input and receipt in the same transaction, never overwrite a seal."""
        if not conn.in_transaction or prepared['day'] != day or part not in prepared['parts']:
            raise DayChanged('day_preparation_changed')
        packed = prepared['parts'][part]
        if isinstance(packed, DayChanged):
            raise packed
        plan_key, plan = prepared['plan']
        conn.execute(f'''CREATE TABLE IF NOT EXISTS {_PLANS}(
            day TEXT NOT NULL, id TEXT NOT NULL, plan BLOB NOT NULL, PRIMARY KEY(day,id))''')
        conn.execute(f'''CREATE TABLE IF NOT EXISTS {_INPUTS}(
            day TEXT NOT NULL, part TEXT NOT NULL, operation_id TEXT NOT NULL,
            plan_id TEXT NOT NULL, digest TEXT NOT NULL, data BLOB NOT NULL, PRIMARY KEY(day,part))''')
        conn.execute(f'INSERT OR IGNORE INTO {_PLANS} VALUES (?,?,?)', (day, plan_key, plan))
        conn.execute(f'''INSERT INTO {_INPUTS} VALUES (?,?,?,?,?,?)
            ON CONFLICT(day,part) DO UPDATE SET operation_id=excluded.operation_id,
            plan_id=excluded.plan_id,digest=excluded.digest,data=excluded.data''',
            (day, part, operation_id, plan_key, *packed))
        conn.execute(f'''DELETE FROM {_PLANS} WHERE day=?
            AND id NOT IN (SELECT plan_id FROM {_INPUTS} WHERE day=?)''', (day, day))

    def __call__(self, conn, day, part):
        if not conn.in_transaction:
            raise DayChanged('day_owner_transaction_required')
        now = self.now()
        _date_matches(day, part, now)
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_INPUTS,)).fetchone():
            raise DayChanged('day_inputs_unavailable')
        row = conn.execute(f'SELECT digest,data,plan_id FROM {_INPUTS} WHERE day=? AND part=?', (day, part)).fetchone()
        if row is None:
            raise DayChanged('day_inputs_unavailable')
        stored = json.loads(_unpack(*row[:2]))
        common, inputs = stored['common'], stored['inputs']
        if row[2] != common['plan_id'] or (inputs['day'], inputs['part']) != (day, part):
            raise DayChanged('day_plan_changed')
        scopes, scope = _roster(conn, self.runtime, day, now, common)
        if (part == 'main' and getattr(scopes.retained_by_date, 'observer_unavailable', False)
                and not common.get('fbs_observer_unavailable')):
            raise DayChanged('day_observer_unavailable')
        if scope != inputs['day_scopes'][day]:
            raise DayChanged('day_catalog_changed')
        evidence = inputs['evidence']
        if digest(_rules(conn, self.runtime, part, common)) != evidence['rules']:
            raise DayChanged('day_rules_changed')
        if _pins(conn, self.runtime, day, part, inputs['coverage']) != evidence['inputs']:
            raise DayChanged('day_sources_changed')
        inputs['sources'] = {k: Source(**{**s, 'requested': tuple(s['requested']), 'received': tuple(s['received'])})
                             for k, s in inputs['sources'].items()}
        inputs['required'] = {k: tuple(v) for k, v in inputs['required'].items()}
        inputs['coverage'] = {k: tuple(v) for k, v in inputs['coverage'].items()}
        inputs['cells'] = {rid: Cell(**cell) for rid, cell in inputs['cells'].items()}
        return DayInputs(scopes=scopes, **inputs)

    def candidate(self, conn, day, part):
        """Recover only this observation's pre-delivery plan, never another date or cycle."""
        from packages.application.registry_upload_db_backed_runtime import _deserialize_sheet_vitrina_plan
        from packages.application.day_publication import _assessment
        if not conn.in_transaction:
            raise DayChanged('day_owner_transaction_required')
        body = _read(conn, day, part)
        if not body or body.get('confirmed_at'):
            return None
        inputs = self(conn, day, part)
        if _assessment(inputs, body['retained'])['revision'] != body['accepted']['revision']:
            raise DayChanged('day_inputs_changed')
        row = conn.execute(f'''SELECT p.id,p.plan FROM {_PLANS} p JOIN {_INPUTS} i
            ON p.day=i.day AND p.id=i.plan_id WHERE i.day=? AND i.part=? AND i.operation_id=?''',
            (day, part, body['operation_id'])).fetchone()
        if not row:
            raise DayChanged('day_plan_unavailable')
        plan = _deserialize_sheet_vitrina_plan(_unpack(*row))
        if plan.as_of_date != day:
            raise DayChanged('day_plan_changed')
        parts = {}
        for name, in conn.execute(f'SELECT part FROM {_INPUTS} WHERE day=? AND plan_id=?', (day, row[0])):
            other = _read(conn, day, name)
            if other and other['operation_id'] == body['operation_id']:
                parts[name] = other['accepted']['revision']
        return replace(plan, metadata={**plan.metadata, 'day_publication': dict(day=day, parts=parts)})

    @contextmanager
    def hold_rules(self):
        """Global directory assignments are owned by a separate SQLite store.

        Exclude activation or a concurrent edit across the final operational
        COMMIT. No schema creation, migration, preference change or commit here.
        """
        from packages.application import personal_ui_store as personal
        absent = not (self.runtime.runtime_dir / personal.MARKER).exists()
        with personal.lifecycle(self.runtime, absent):
            state = personal.marker(self.runtime)
            if not state:
                if not absent:
                    raise DayChanged('day_directory_changed')
                yield
                return
            if absent or state['phase'] != 'active':
                raise DayChanged('day_directory_changed')
            path = personal.db_path(self.runtime, state)
            personal.safe_file(path)
            with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, timeout=1)) as directory:
                directory.execute('BEGIN IMMEDIATE')
                yield
