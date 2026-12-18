"""Independent dated facts from the caller's operational SQLite snapshot."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import json
import os
import sqlite3

from packages.application.change_registry import FACTS_TABLE, MAPPING_VERSION
from packages.application.change_registry_external import BATCHES, EVIDENCE
from packages.application.change_registry_writer import SUPPORTED_ACCOUNT_SCOPE
from packages.application.day_ad_evidence import read_campaign_evidence
from packages.application.day_sources import DatedEvidence, stamp
from packages.application.ready_publication import canonical, digest
from packages.business_time import CANONICAL_BUSINESS_TIMEZONE, business_date_iso


def _transitions(conn, seller, start, stop, *, with_portal):
    # The writer stores ISO UTC ending in Z, with or without fractional seconds.
    # Prefix bounds at whole seconds include midnight even for .000001Z.
    # proven_at is indexed and may be later than the actual observation.
    fields, joins = "NULL, NULL, NULL", ""
    if with_portal:
        fields = "e.revision, e.payload_digest, CASE WHEN b.operation_id IS NOT NULL THEN e.payload_json END"
        joins = f"""
            LEFT JOIN main.{EVIDENCE} e ON f.target_kind='bid' AND e.fact_id=f.fact_id AND
                e.revision=(SELECT MAX(revision) FROM main.{EVIDENCE} WHERE fact_id=f.fact_id)
            LEFT JOIN main.{BATCHES} b ON b.operation_id=e.operation_id
                AND b.seller_id=f.seller_id AND b.account_scope=f.account_scope"""
    sql = f"""
        SELECT f.nm_id, f.observed_from, f.observed_to, f.proven_at, f.fact_id,
               f.before_value_integer, f.after_value_integer, f.advert_id, f.placement,
               f.parameter_field, f.before_value_text, f.after_value_text, f.proof_kind, f.evidence_digest,
               {fields}
          FROM main.{FACTS_TABLE} f {joins}
         WHERE f.seller_id=? AND f.account_scope=? AND f.mapping_version=?
           AND f.proven_at>=? AND f.observed_to>=? AND f.observed_from<?
           AND (f.target_kind='campaign' OR
                (f.target_kind='bid' AND f.placement IN ('search','combined')))
         ORDER BY f.proven_at, f.fact_id"""
    try:
        return conn.execute(sql, (seller, SUPPORTED_ACCOUNT_SCOPE, MAPPING_VERSION, start, start, stop))
    except sqlite3.OperationalError as error:
        # Older snapshots can predate one of the schemas. A missing optional
        # column must not hide an otherwise intact registry transition.
        if not str(error).startswith("no such column:"):
            raise
        if with_portal:
            return _transitions(conn, seller, start, stop, with_portal=False)
        return ()


def _registered_times(raw, expected_digest, fact_id, start, stop, before, after):
    """Read the immutable, already validated portal chain without opening its attachments."""
    if not isinstance(raw, str) or digest(raw) != expected_digest:
        return ()
    try:
        record = json.loads(raw)
    except (ValueError, RecursionError):
        return ()
    if (not isinstance(record, dict) or record.get("source") != "wb_portal"
            or record.get("fact_id") != fact_id or not isinstance(record.get("steps"), list)
            or not 1 <= len(record["steps"]) <= 16):
        return ()
    times = []
    for step in record["steps"]:
        if not isinstance(step, dict):
            return ()
        left, right = stamp(step.get("observed_from")), stamp(step.get("observed_to"))
        value = step.get("after_value_integer")
        if (not left or not right or not start <= left <= right <= stop
                or type(step.get("before_value_integer")) is not int or step["before_value_integer"] != before
                or type(value) is not int or value < 0 or value == before
                or (step.get("proof_kind"), step.get("time_precision"), left == right) not in (
                    ("native_audit", "exact_second", True), ("wb_readback", "bounded_interval", False))):
            return ()
        times.append(right)
        start, before = right, value
    return times if before == after else ()


def ready_evidence_reader(reader, *, day, business_day, sources):
    """Choose the dependencies of this Ready column once, before materialization.

    On rollover the open column may have no usable ad report and no stock
    request. Its only independent input is then the bid/campaign change log.
    A new registry scan alone cannot supply that missing report. Closed dates,
    usable ads, stock and custom providers retain their entire evidence pin.
    """
    from packages.application.official_fbs_stock_read import OFFICIAL_STOCK_SOURCE

    if (reader is not read_day_evidence or day != business_day
            or "stocks" in sources or OFFICIAL_STOCK_SOURCE in sources):
        return reader
    if "ads_compact" in sources:
        ad = sources["ads_compact"]
        if not isinstance(ad, dict) or ad.get("valid_response") is not False:
            return reader
    return _read_changes


def _read_changes(conn, *, day):
    return _read(conn, day=day, campaign_scans=False)


def read_day_evidence(conn: sqlite3.Connection, *, day: str) -> DatedEvidence:
    return _read(conn, day=day, campaign_scans=True)


def _read(conn: sqlite3.Connection, *, day: str, campaign_scans: bool) -> DatedEvidence:
    """Only proven changes can invalidate a search bid. Empty means unknown.

    Checkpoints capture campaign membership only at the instant of each scan.
    A SKU spend export cannot prove campaign inactivity. original_order_scope
    already consumes D+1 orders independently of the D+6 overlay.
    The current FBS order observer is a separate store. Neither a dense stock
    row nor the previous explicit zero certifies a contradiction-free interval.
    Leave these exceptions unqualified and never attach another database.
    """
    empty = DatedEvidence(day, "")
    seller = os.environ.get("SELLER_PORTAL_CANONICAL_SUPPLIER_ID", "").strip()
    scope = os.environ.get("CHANGE_REGISTRY_ACCOUNT_SCOPE", SUPPORTED_ACCOUNT_SCOPE).strip()
    if not seller or scope != SUPPORTED_ACCOUNT_SCOPE:
        return empty
    try:
        local = date.fromisoformat(day)
        if local.isoformat() != day:
            return empty
        start, stop = (datetime.combine(d, time.min, CANONICAL_BUSINESS_TIMEZONE)
                       .astimezone(timezone.utc).replace(tzinfo=None).isoformat()
                       for d in (local, local + timedelta(days=1)))
    except (ValueError, TypeError, OverflowError):
        return empty

    tables = {r[0] for r in conn.execute(
        "SELECT name FROM main.sqlite_master WHERE type='table' AND name IN (?,?,?)",
        (FACTS_TABLE, EVIDENCE, BATCHES))}
    roster, activity = read_campaign_evidence(conn, seller, scope, local) if campaign_scans else ({}, {})
    changes, witnesses = {}, []
    transitions = (_transitions(conn, seller, start, stop, with_portal={EVIDENCE, BATCHES} <= tables)
                   if FACTS_TABLE in tables else ())
    for row in transitions:
        nm, first, last, proven, fact_id, before, after = row[:7]
        lower, upper, verified = stamp(first), stamp(last), stamp(proven)
        if not lower or not upper or not verified or not lower <= upper <= verified:
            continue
        revision, payload_digest, raw = row[-3:]
        refined = _registered_times(raw, payload_digest, fact_id, lower, upper, before, after)
        # A checkpoint diff only bounds the time of a change. Require a new
        # measurement after its upper bound. Registered steps replace the net
        # transition, and may belong to different business dates.
        at = max((t for t in refined or (upper,) if business_date_iso(t) == day), default=None)
        if at:
            changes[nm] = max(changes.get(nm, at), at)
            witnesses.append([row[:-3], (revision, payload_digest) if refined else None])
    if campaign_scans and not changes and not roster:
        return empty
    if roster:
        witnesses.append([roster["version"], roster["complete"], activity])
    if not campaign_scans:
        # Preserve each fact and portal revision, even if the latest observed
        # time per SKU is unchanged. Also distinguish empty from unavailable.
        witnesses.append(["changes_only", sorted(tables)])
    version = digest(canonical([day, seller, scope, MAPPING_VERSION, witnesses]))
    return DatedEvidence(day, version, campaign_roster=roster, campaign_activity=activity,
                         campaign_changes={nm: at.isoformat() for nm, at in changes.items()})
