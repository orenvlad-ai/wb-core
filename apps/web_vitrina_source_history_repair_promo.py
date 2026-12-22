"""Bounded repair of legacy aggregate offer prices from accepted closed reports.

No portal replay, source mutation, READY rewrite or alternate publication path.
The existing history adapter owns admission, journal, publication and readback.
"""
from dataclasses import asdict
from datetime import date, datetime, timezone
import hashlib
import json
import math
from types import SimpleNamespace

from apps.promo_archive_publication import accepted_price_truth, checked_offers, SKU_METRICS
from apps.web_vitrina_web_source_publication import WebSourcePublicationAdapter, digest as request_digest, readonly
from packages.application import promo_campaign_archive as archive, promo_observations as offers
from packages.application.web_vitrina_compact_table import CELL_FIELDS
from packages.application.web_vitrina_gravity_table_adapter import _renderer_id
from packages.application.web_vitrina_history_compiler import digest
from packages.application.web_vitrina_history_group_repair import _catalog, _deadline, _unit
from packages.application.web_vitrina_source_history_repair import CONTRACT, roster, verify_retained
from packages.application.web_vitrina_view_model import _build_cell
from packages.business_time import current_business_date_iso

MODE = 'accepted_promo_offer_averages_v1'
ROLE = 'accepted_closed_day_snapshot'


def _verify_replay(runtime, day, report, index, prices):
    if any(not math.isfinite(prices.price_by_nm_id.get(n, math.nan)) for n in index):
        raise ValueError('promo-history-prices-missing')
    # Explicit prices + empty sync summary keep this a read-only local replay.
    replay = archive.materialize_promo_result_from_archive(
        runtime_dir=runtime, snapshot_date=day, requested_nm_ids=sorted(index),
        sync_summary=archive.PromoCampaignArchiveSyncSummary(), price_truth=prices, diagnostics={})
    failures = replay.diagnostics.get('fatal_missing_artifacts')
    summary = replay.diagnostics.get('artifact_validation_summary', {})
    if (replay.snapshot_date != day or not isinstance(failures, list)
            or summary.get('fatal_missing_artifact_count') != len(failures)):
        raise ValueError('promo-history-archive-proof-invalid')
    if replay.kind == 'success':
        if failures or offers.index_report(replay) != index:
            raise ValueError('promo-history-archive-conflict')
    elif (replay.kind != 'incomplete' or not failures
          or archive.proven_archive_replay_omissions(SimpleNamespace(**report), replay, day)):
        raise ValueError('promo-history-archive-omission')
    return dict(kind=replay.kind, failed_artifacts_sha256=request_digest(failures),
                prices_sha256=prices.fingerprint, prices_captured_at=prices.captured_at)


def accepted_reports(request):
    from packages.application.sheet_vitrina_v1_live_plan import _closed_day_capture_is_fresh
    expected = request['accepted_report_sha256_by_date']
    days = request['dates']
    if (not isinstance(days, list) or not 1 <= len(days) <= 7 or days != sorted(set(days))
            or not isinstance(expected, dict) or set(days) != set(expected)
            or set(days) != set(request['audited_nm_ids_by_date'])
            or set(days) != set(request['expected_row_ids_by_date'])
            or not request.get('approval_reference') or not request.get('maintenance_window_id')
            or any(date.fromisoformat(day).isoformat() != day or day >= current_business_date_iso() for day in days)):
        raise ValueError('promo-history-scope-invalid')
    runtime, db = WebSourcePublicationAdapter().target(request)
    reports, stamps, inputs = {}, {}, {}
    with readonly(db) as conn:
        conn.execute('BEGIN')
        for day in days:
            records = conn.execute(
                "SELECT captured_at,payload_json FROM temporal_source_slot_snapshots "
                "WHERE source_key='promo_by_price' AND snapshot_date=? AND snapshot_role=?", (day, ROLE)
            ).fetchall()
            if len(records) != 1 or not records[0][0]:
                raise ValueError('promo-history-closed-report-missing')
            stamps[day], encoded = records[0]
            if not _closed_day_capture_is_fresh(captured_at=stamps[day], snapshot_date=day):
                raise ValueError('promo-history-closed-time-invalid')
            observed = datetime.fromisoformat(stamps[day].replace('Z', '+00:00'))
            if observed.tzinfo is None or observed > datetime.now(timezone.utc):
                raise ValueError('promo-history-closed-time-invalid')
            report = json.loads(encoded)
            if (request_digest(report) != expected[day] or report.get('date_from') != day
                    or report.get('date_to') != day or report.get('observation_quality') != 'complete_observation'
                    or report.get('diagnostics', {}).get('historical_reconstruction')
                    or report.get('diagnostics', {}).get('display_only')):
                raise ValueError('promo-history-closed-report-unproven')
            reports[day] = checked_offers(report, day)
            prices = conn.execute(
                "SELECT captured_at,payload_json FROM temporal_source_slot_snapshots "
                "WHERE source_key='prices_snapshot' AND snapshot_date=? AND snapshot_role='accepted_current_snapshot'",
                (day,)).fetchall()
            if len(prices) != 1:
                raise ValueError('promo-history-prices-missing')
            inputs[day] = (report, accepted_price_truth(day, *prices[0])[0])
    # Release the SQLite read transaction before inspecting the archive files.
    proof = {d: _verify_replay(runtime, d, report, reports[d], prices)
             for d, (report, prices) in inputs.items()}
    authority = {k: request[k] for k in ('runtime_sha', 'storage_manifest_sha256', 'runtime_contract_sha256',
                                         'supplier_identity_sha256', 'accepted_report_sha256_by_date')}
    authority.update(kind=MODE, role=ROLE, captured_at=stamps, archive_validation=proof,
                     request_sha256=request_digest(request))
    return authority, reports


def _price_cell(day, value):
    note = 'Одна лучшая цена на товар с предложением WB по принятому отчёту за день.'
    presentation = dict(state='available', tone='neutral', quality_state='exact', reason=note,
                        quality_reason=note, completeness_state='complete', missing_sku_count=0)
    cell = asdict(_build_cell(SimpleNamespace(id='date:'+day, value_type='decimal'),
        dict(format='rub', values_by_date={day: value}, presentation_by_date={day: presentation})))
    cell['renderer_id'] = _renderer_id(cell_kind=cell['cell_kind'], formatter_id=cell['formatter_id'])
    return [cell[k] for k in CELL_FIELDS]


def project_averages(day, unit, catalog, ids, index):
    if (not ids or any(type(n) is not int or n <= 0 for n in ids)
            or roster(unit) != ids or sorted(index) != ids):
        raise ValueError('promo-history-roster-drift')
    members = set(unit['members'])
    cells = unit['cells']
    groups = {}
    for n in ids:
        for metric in SKU_METRICS:
            rid = f'SKU:{n}|{metric}'
            structure = catalog['rows'][rid]
            cell = cells[rid]
            if (rid not in members or structure['row_kind'] != 'sku' or type(cell[0]) not in (int, float)
                    or cell[0] != index[n][metric] or cell[5] not in ('', 'available')
                    or cell[8] not in ('', 'exact') or cell[11] not in ('', 'complete')
                    or cell[12] not in (None, 0)):
                raise ValueError('promo-history-sku-drift')
        group = catalog['rows'][f'SKU:{n}|{offers.PRICE}']['group_id']
        if not group.startswith('group:') or not group[6:]:
            raise ValueError('promo-history-group-missing')
        groups.setdefault('GROUP:'+group[6:], []).append(n)
    patch = {}
    for scope, subset in [('TOTAL', ids), *groups.items()]:
        rid = scope+'|'+offers.AVERAGE
        structure = catalog['rows'][rid]
        if (rid not in members or structure['row_kind'] != ('total' if scope == 'TOTAL' else 'group')
                or (scope != 'TOTAL' and structure['group_id'] != 'group:'+scope[6:])):
            raise ValueError('promo-history-target-missing')
        value, proof = offers.aggregate(offers.AVERAGE, subset, index)
        old = cells[rid][0]
        if proof['missing_nm_ids']:
            raise ValueError('promo-history-incomplete-offers')
        if value is None:
            if old not in ('', None) or not proof['zero_denominator']:
                raise ValueError('promo-history-no-offers-conflict')
            continue
        if scope == 'TOTAL':
            value = round(value, 6)
        if old not in ('', None):
            if type(old) not in (float, int) or not math.isfinite(old):
                raise ValueError('promo-history-invalid-average')
            if abs(old-value) <= 1e-6:
                continue
            legacy = sum(index[n][offers.PRICE] for n in subset)/len(subset)
            if abs(old-legacy) > 1e-6:
                raise ValueError('promo-history-unexpected-average')
        patch[rid] = _price_cell(day, value)
    return patch


def verify_prior_sources(source, runtime, base, patches, deadline):
    # The new publication supersedes the prior whole-object claim. Check that
    # claim on the pinned base, then let verify_candidate enforce BLOB equality
    # for every prior cell and all other cells outside the new average rows.
    from apps.production_apply_launcher import validate_operation
    verified = {}
    for day, patch in patches.items():
        previous = base.get('source_repair', {}).get(day)
        if previous is None:
            continue
        operation = previous['operation_id']
        if validate_operation(operation) != operation:
            raise ValueError('promo-history-prior-operation-invalid')
        if operation not in verified:
            journal = runtime/'evidence'/(operation+'.source-history-before.json')
            prior = json.loads(journal.read_bytes())['plan']
            if (prior['claim']['operation_id'] != operation
                    or digest(prior['claim']) != previous['claim_sha256']):
                raise ValueError('promo-history-prior-proof-invalid')
            verify_retained(source, prior, base, deadline=deadline)
            verified[operation] = prior
        if set(patch).intersection(verified[operation]['patches'][day]):
            raise ValueError('promo-history-prior-target-overlap')


def plan_averages(source, runtime, request, operation_id, deadline):
    return plan_projections(source, runtime, request, operation_id, deadline,
                            accepted_reports(request), project_averages, {"money_rub"})


def plan_projections(source, runtime, request, operation_id, deadline, accepted, project, formats):
    """Keep one copy-on-write publication contract for dated, audited inputs."""
    authority, reports = accepted
    base = request['expected_base_edition']
    pointer = (source.root/'CURRENT.json').read_bytes()
    if source._current()['current'] != base:
        raise ValueError('promo-history-superseded')
    old = source.edition(base)
    cache, patches, refs = {}, {}, {}
    renderers = {r['renderer_id']: r.get('formatter_id')
                 for r in _catalog(source, old['catalog'], deadline, cache)['presentation']['renderers']}
    rosters = request['audited_nm_ids_by_date']
    for day, index in reports.items():
        _deadline(deadline)
        if day in old.get('rating_repair', {}):
            raise ValueError('promo-history-rating-proof-overlap')
        refs[day] = ref = old['days'][day]
        catalog = _catalog(source, source.day_catalogs(old)[day], deadline, cache)
        unit, _, _ = _unit(source, source.root/'objects'/(ref+'.sqlite3'), ref, day, catalog, deadline)
        patch = project(day, unit, catalog, rosters[day], index)
        if not patch or sorted(patch) != request['expected_row_ids_by_date'][day]:
            raise ValueError('promo-history-target-drift')
        if any(c[3] not in formats or renderers.get(c[4]) != c[3] for c in patch.values()):
            raise ValueError('source-history-renderer-missing')
        patches[day] = patch
    verify_prior_sources(source, runtime, old, patches, deadline)
    if (source.root/'CURRENT.json').read_bytes() != pointer:
        raise ValueError('promo-history-superseded')
    # The pinned base preserves all prior receipts for these immutable days.
    claim = dict(contract=CONTRACT, operation_id=operation_id, base_edition_id=base,
                 base_pointer_sha256=hashlib.sha256(pointer).hexdigest(), base_objects=refs,
                 source_observations_sha256=digest(authority['accepted_report_sha256_by_date']),
                 audited_nm_ids_by_date=rosters, authority=authority, patches_sha256=digest(patches),
                 presentation_catalog_id=old['catalog'], allowlisted_row_ids={d: sorted(p) for d, p in patches.items()},
                 native_proofs_retained=True, fresh_native_watermark_claimed=False)
    return dict(claim=claim, patches=patches, changed_cells=sum(map(len, patches.values())))
