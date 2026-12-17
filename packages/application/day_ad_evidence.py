"""Independent campaign observations in the caller's SQLite read transaction.

The registry sees the account at discrete instants. Even every scheduled scan
cannot rule out a campaign created and deleted between scans. A dated roster
needs whole-account coverage including deleted campaigns. An omission also
needs a day-wide activity and billing ledger for every excluded campaign.
Neither a paused state nor a verified amount for one SKU proves their absence.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from itertools import groupby
import sqlite3
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from packages.application import ads_spend_verification as spend
from packages.application.change_registry import (
    CHECKPOINTS_TABLE, CHECKPOINT_SOURCE_MANIFESTS_TABLE, FACTS_TABLE, MAPPING_VERSION, OBSERVATION_VALUES_TABLE,
)
from packages.application.change_registry_baseline_engine import SOURCE_SURFACE
from packages.application.day_sources import source_receipt
from packages.application.ready_publication import canonical, digest
from packages.contracts.ads_daily_report import AdsDatedRoster, validate_dated_roster


def _bounds(local):
    # fullstats and promotion/count use the Moscow reporting date. Registry
    # timestamps are UTC strings ending in Z, with optional fractional seconds.
    return tuple(datetime.combine(d, time.min, ZoneInfo("Europe/Moscow"))
                   .astimezone(timezone.utc).replace(tzinfo=None).isoformat()
                   for d in (local, local + timedelta(days=1)))


def _observations(conn, seller, account, start, stop):
    sql = f"""
        SELECT c.checkpoint_id, c.completed_at, c.evidence_digest, m.evidence_digest,
               m.expected_count, v.advert_id, v.nm_id, v.value_text, v.evidence_digest
          FROM main.{CHECKPOINTS_TABLE} c
          JOIN main.{CHECKPOINT_SOURCE_MANIFESTS_TABLE} m ON m.checkpoint_id=c.checkpoint_id
          JOIN main.{OBSERVATION_VALUES_TABLE} v ON v.checkpoint_id=c.checkpoint_id
         WHERE c.seller_id=? AND c.account_scope=? AND c.source_surface=?
           AND c.completed_at>=? AND c.completed_at<? AND c.started_at>=?
           AND c.mapping_version=? AND c.scan_kind='observer' AND c.completeness_status='complete'
           AND c.expected_target_count=c.observed_target_count
           AND m.source_name='ads' AND m.completeness_status='complete'
           AND m.expected_count=m.observed_count AND m.expected_count>0
           AND v.mapping_version=c.mapping_version AND v.target_kind='campaign'
           AND v.parameter_field='campaign_state' AND v.observed_at=c.completed_at
           AND v.observation_status='exact' AND v.value_kind='text' AND v.health_code='ok'
           AND v.advert_id>0 AND v.nm_id>0
         ORDER BY c.completed_at, c.checkpoint_id, v.advert_id, v.nm_id"""
    return conn.execute(sql, (seller, account, SOURCE_SURFACE, start, stop, start, MAPPING_VERSION))


def _campaign_states(conn, seller, account, start, stop):
    # A state recorded by the writer between scans can contradict the
    # checkpoint set. Only a measured endpoint belongs to its reporting day.
    sql = f"""
        SELECT fact_id, advert_id, nm_id, observed_from, observed_to,
               before_value_text, after_value_text, evidence_digest
          FROM main.{FACTS_TABLE}
         WHERE seller_id=? AND account_scope=? AND target_kind='campaign'
           AND mapping_version=? AND parameter_field='campaign_state'
           AND proven_at>=? AND observed_to>=? AND observed_from<?
         ORDER BY proven_at, fact_id"""
    return conn.execute(sql, (seller, account, MAPPING_VERSION, start, start, stop))


def _retained_roster(conn, seller, day, members):
    """Only a previously accepted caller-qualified whole-account roster.

    The observed-only adapter explicitly declares its roster unqualified.
    Its arbitrary diagnostic fields and its current catalog cannot confer
    this qualification. Require the strict contract and independent matches
    for every campaign and SKU in the registry, with no inferred rows.
    """
    try:
        snapshot, result = spend.accepted(conn, day)
        diagnostics = result.get("diagnostics")
        if (result.get("kind") != "success" or not isinstance(diagnostics, dict)
                or diagnostics.get("dated_roster_state") != "caller_qualified_dated_roster"
                or diagnostics.get("partial_observation_contract") or diagnostics.get("zero_fill_applied")
                or diagnostics.get("unobserved_nm_ids") != []):
            return None
        binding = diagnostics.get("dated_roster")
        if not isinstance(binding, dict) or binding.get("account_ref") != seller:
            return None
        roster = AdsDatedRoster(day, seller, tuple(binding["campaign_ids"]),
                                binding["evidence_ref"], binding["evidence_digest"])
        if (validate_dated_roster(roster, campaign_ids=sorted(map(int, members)), snapshot_date=day) != binding
                or roster.evidence_digest in (diagnostics.get("source_digest"), diagnostics.get("campaign_list_digest"))):
            return None
        expected = sorted(set().union(*members.values()))
        receipt = source_receipt("ads_compact", day, expected, SimpleNamespace(kind="success"), result)
        if (receipt["valid_response"] and receipt["fresh"] and receipt["response_complete"]
                and receipt["received_nm_ids"] == expected and not receipt["omitted_campaign_ids"]):
            return snapshot, binding
    except sqlite3.OperationalError as error:
        if not str(error).startswith(("no such table:", "no such column:")):
            raise
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        pass
    return None


def read_campaign_evidence(conn, seller, account, local):
    """Return observed membership and positive witnesses, never synthetic zeros."""

    day = local.isoformat()
    members, activity = defaultdict(set), defaultdict(list)
    scans, states = [], []
    start, stop = _bounds(local)
    consistent = True
    try:
        rows = _observations(conn, seller, account, start, stop)
        for _, group in groupby(rows, key=lambda row: row[0]):
            records = [tuple(row) for row in group]
            # A complete source manifest can still contain a historical
            # count-only campaign or an unresolved SKU mapping.
            if len(records) != records[0][4] or len({r[5] for r in records}) != len(records):
                # Count-only or archived campaigns block an absence proof,
                # never throw away a positive observation of another campaign.
                consistent = False
            scans.append(digest(canonical(records)))
            for checkpoint, _, _, _, _, campaign, nm, state, evidence in records:
                members[str(campaign)].add(nm)
                if state == "active":
                    activity[str(campaign)].append((checkpoint, evidence))
        if scans:
            for row in _campaign_states(conn, seller, account, start, stop):
                fact, campaign, nm, left, right, before, after, evidence = row
                if not (start <= left < stop or start <= right < stop):
                    continue
                states.append(tuple(row))
                if nm not in members.get(str(campaign), set()):
                    consistent = False
                if ((start <= left < stop and before == "active")
                        or (start <= right < stop and after == "active")):
                    activity[str(campaign)].append((fact, evidence))
    except sqlite3.OperationalError as error:
        if not str(error).startswith(("no such table:", "no such column:")):
            raise
        consistent = False
    if not scans:
        return {}, {}

    retained = _retained_roster(conn, seller, day, members) if consistent else None
    version = digest(canonical([day, seller, account, MAPPING_VERSION, scans, states, retained]))
    roster = dict(date=day, account_ref=seller, version=version, complete=bool(retained),
                  observation_count=len(scans),
                  members={k: sorted(v) for k, v in members.items()})
    if retained:
        roster["evidence_digest"] = retained[1]["evidence_digest"]
    else:
        roster["reason"] = "campaign_day_roster_unproven"
    # Existing exports can be filtered to a single SKU on import. Reuse only
    # receipts bound to the accepted version and retain positive charges as a
    # veto. The export does not define the set of campaigns for the date.
    charges = defaultdict(list)
    try:
        decisions = spend.verified_days(conn, seller, [day]).get(day, {})
        for nm, result in sorted(decisions.items()):
            if result.status == "verified_sku_spend":
                for campaign, amount in result.campaigns:
                    if spend.amount(amount) > 0:
                        charges[campaign].append((nm, amount, result.receipts))
    except sqlite3.OperationalError as error:
        if not str(error).startswith(("no such table:", "no such column:")):
            raise
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        roster.update(complete=False, reason="campaign_charge_evidence_invalid")
    facts = {}
    for key in sorted(activity.keys() | charges.keys()):
        facts[key] = dict(date=day, campaign_roster_version=version,
            version=digest(canonical([version, key, activity[key], charges[key]])),
            active=True if activity[key] else None, has_charges=True if charges[key] else None, charges=None)
    return roster, facts
