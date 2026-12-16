"""Finish the open day's coverage after late Ready inputs have been attached."""
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

from packages.application.metric_day_evidence import finalize_day_coverage


# Keep the original transport verdict, including evidence against advertising
# exceptions. Never copy arbitrary WB diagnostics, payloads or session fields.
_AD_KEYS = frozenset(('source_observed_at', 'source_date', 'expected_campaign_ids',
    'returned_campaign_ids', 'observed_campaign_ids', 'attempted_campaign_ids',
    'missing_campaign_ids', 'missing_from_received_batches_campaign_ids',
    'unresolved_campaign_ids', 'batch_count', 'batches', 'response_error_campaign_ids',
    'not_attempted_campaign_ids', 'duplicate_campaign_ids', 'zero_fill_applied',
    'source_digest', 'campaign_list_digest', 'no_statistics_campaign_ids',
    'unclassified_platform_campaign_ids', 'partial_observation_contract'))


def keep_source_outcomes(plan, statuses, day, today):
    if not day or date.fromisoformat(day) + timedelta(days=1) != date.fromisoformat(today):
        return plan
    verdicts = []
    for s in statuses:
        if s.column_date != day or s.temporal_slot != 'yesterday_closed' or s.kind == 'success':
            continue
        row = {k: getattr(s, k) for k in ('column_date', 'temporal_slot', 'source_key', 'kind',
                'requested_count', 'covered_count', 'missing_nm_ids') if hasattr(s,k)}
        row['diagnostics'] = {k:v for k,v in (s.diagnostics or {}).items()
                              if s.source_key == 'ads_compact' and k in _AD_KEYS}
        verdicts.append(row)
    return replace(plan, metadata={**plan.metadata, 'day_transport': {day: verdicts}})


def attach_final_coverage(plan, *, runtime, state, business_day, connection=None):
    # An old, partial or replayed plan is not a new complete observation.
    day = plan.as_of_date
    meta = plan.metadata or {}
    if (day not in (meta.get('day_transport') or {})
            or day not in (meta.get('metric_completeness_by_date') or {})
            or day != (date.fromisoformat(business_day) - timedelta(days=1)).isoformat()):
        return plan
    public = meta.get('sku_catalog_scopes') or {}
    scopes = SimpleNamespace(mode=public.get('mode'), version=public.get('catalog_version'),
                             error=public.get('error'), settings_by_date={})
    verdicts = [SimpleNamespace(**row) for row in meta['day_transport'][day]]
    return finalize_day_coverage(plan, runtime=runtime, state=state, scopes=scopes,
                                 day=day, current_date=business_day, statuses=verdicts, connection=connection)
