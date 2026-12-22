"""Forward-only, account-scoped WB buyer price observations.

This source never substitutes anonymous card prices.  Its calculated
non-wallet difference is not the separately identifiable WB discount (SPP).
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
from typing import Any, Iterator, Mapping

from zoneinfo import ZoneInfo

from packages.application.stock_catalog_scope import StockCatalogScopeError
from packages.application.vitrina_catalog import reporting_config
from packages.business_time import business_date_from_timestamp, current_business_date_iso


SOURCE_KEY = "wb_buyer_authenticated"
MAX_REQUESTED = 1000  # Denominator is never silently clipped to the Chrome batch limit.
MAX_SELLER_SKEW_SECONDS = 300
BUSINESS_ZONE = ZoneInfo("Asia/Yekaterinburg")


@contextmanager
def _connect(runtime: Any, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    path = runtime.db_path
    connection = sqlite3.connect(f"file:{path}?mode={'rw' if write else 'ro'}", uri=True, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=15000")
    if not write:
        connection.execute("PRAGMA query_only=ON")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def load_active_requested_nm_ids(runtime: Any) -> list[int]:
    """Read the same nomenclature and enabled extras as the reporting table."""
    configured = runtime.load_current_state(read_only=True).config_v2
    items, _ = reporting_config(runtime.db_path, configured)
    return sorted({item.nm_id for item in items})


def load_source_requested_nm_ids(runtime: Any, business_date: str) -> tuple[list[int], str]:
    """Use a frozen collection roster, or the immutable bundle active that day.

    An imported single-card diagnostic is not a 1-SKU operational roster.
    When the historical eligible roster cannot be proved, return no claimed
    denominator. The caller reports not_available/eligible_roster_unknown;
    an absence of rows can never become a 0/0 success.
    """
    day_start = datetime.fromisoformat(business_date).replace(tzinfo=BUSINESS_ZONE)
    day_end = day_start + timedelta(days=1)
    with _connect(runtime) as connection:
        try:
            runs = connection.execute("""
                SELECT run_id,started_at,requested_nm_ids_json FROM wb_buyer_authenticated_runs
                WHERE business_date=? ORDER BY started_at DESC,run_id DESC
            """, (business_date,)).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" not in str(error).lower():
                raise
            runs = []
        for run in runs:
            if str(run["run_id"]).startswith("buyer-auth-evidence-"):
                continue
            scope = [int(item) for item in json.loads(run["requested_nm_ids_json"])]
            return sorted(set(scope)), "frozen_collection_run"
        has_batches = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_buyer_authenticated_catalog_batches'"
        ).fetchone()
        if has_batches:
            # The browser can finish individual cards after the business midnight.
            carried = connection.execute("""
                SELECT r.requested_nm_ids_json FROM wb_buyer_authenticated_runs r
                JOIN wb_buyer_authenticated_catalog_batches b USING(run_id)
                WHERE r.business_date=? AND EXISTS (
                    SELECT 1 FROM wb_buyer_authenticated_observations o
                    WHERE o.run_id=r.run_id AND o.business_date=?
                ) ORDER BY r.started_at DESC,r.run_id DESC LIMIT 1
            """, ((day_start.date() - timedelta(days=1)).isoformat(), business_date)).fetchone()
            if carried:
                return sorted(json.loads(carried[0])), "frozen_collection_run"
        if not runs and business_date == current_business_date_iso():
            try:
                return load_active_requested_nm_ids(runtime), "current_reporting_catalog"
            except StockCatalogScopeError:
                return [], "unknown_historical_roster"
        if has_batches and connection.execute("""
            SELECT 1 FROM wb_buyer_authenticated_runs r JOIN wb_buyer_authenticated_catalog_batches b
            ON b.run_id=r.run_id WHERE r.business_date<=? LIMIT 1
        """, (business_date,)).fetchone():
            # No frozen roster for this historical day after catalog collection began.
            return [], "unknown_historical_roster"
        # Single-card imports retain their original observation timestamp.
        # A bundle activated later that day cannot retroactively define their
        # eligible denominator. For an empty day, only describe the roster at
        # the end of that day; no measurement claim is made.
        observed_at = _timestamp(str(runs[0]["started_at"])) if runs else None
        cutoff = observed_at or day_end.astimezone(timezone.utc)
        versions = connection.execute("SELECT bundle_version,activated_at FROM registry_upload_versions").fetchall()
        eligible_versions = []
        for version in versions:
            try:
                activated = _timestamp(str(version["activated_at"]))
            except ValueError:
                continue
            within_cutoff = activated <= cutoff if observed_at else activated < cutoff
            if within_cutoff:
                eligible_versions.append((activated, str(version["bundle_version"])))
        if eligible_versions:
            _, bundle_version = max(eligible_versions)
            rows = connection.execute("""
                SELECT nm_id FROM registry_upload_config_v2
                WHERE bundle_version=? AND enabled=1 ORDER BY nm_id
            """, (bundle_version,)).fetchall()
            scope = sorted({int(row[0]) for row in rows})
            if scope:
                return scope, "versioned_at_observation" if observed_at else "versioned_day_bundle"
    return [], "unknown_historical_roster"


def ensure_schema(runtime: Any) -> None:
    """Create the source-owned observation, progress and publication tables."""
    with _connect(runtime, write=True) as connection:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS wb_buyer_authenticated_runs (
                run_id TEXT PRIMARY KEY,
                business_date TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                requested_nm_ids_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS wb_buyer_authenticated_runs_date
            ON wb_buyer_authenticated_runs(business_date, started_at);
            CREATE TABLE IF NOT EXISTS wb_buyer_authenticated_observations (
                run_id TEXT NOT NULL REFERENCES wb_buyer_authenticated_runs(run_id),
                nm_id INTEGER NOT NULL,
                business_date TEXT NOT NULL,
                measured_at TEXT NOT NULL,
                status TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY(run_id, nm_id)
            );
            CREATE INDEX IF NOT EXISTS wb_buyer_authenticated_observations_nm_time
            ON wb_buyer_authenticated_observations(nm_id, measured_at);
            CREATE INDEX IF NOT EXISTS wb_buyer_authenticated_observations_date_time
            ON wb_buyer_authenticated_observations(business_date, measured_at, run_id);
            CREATE TABLE IF NOT EXISTS wb_buyer_authenticated_catalog_batches (
                slot_id TEXT NOT NULL,
                tick INTEGER NOT NULL,
                run_id TEXT NOT NULL UNIQUE REFERENCES wb_buyer_authenticated_runs(run_id),
                remaining_nm_ids_json TEXT,
                PRIMARY KEY(slot_id,tick)
            );
            CREATE TABLE IF NOT EXISTS wb_buyer_authenticated_publications (
                run_id TEXT NOT NULL,
                business_date TEXT NOT NULL,
                requested_at TEXT NOT NULL,
                status TEXT NOT NULL,
                job_id TEXT NOT NULL DEFAULT '',
                completed_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY(run_id,business_date)
            );
        """)


def plan_catalog_batch(
    runtime: Any, slot_id: str, roster: list[int], started_at: str,
) -> tuple[str, list[int], list[int] | None]:
    """One bounded reader per timer tick. The first admitted batch freezes the roster."""
    tick = int(_timestamp(started_at).timestamp()) // 600
    with _connect(runtime) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('wb_buyer_authenticated_catalog_batches','wb_buyer_authenticated_runs')"
        )}
        if "wb_buyer_authenticated_runs" not in tables:
            return slot_id, roster, sorted(roster)
        prior = conn.execute("""
            SELECT b.tick,b.remaining_nm_ids_json,b.run_id,r.requested_nm_ids_json
            FROM wb_buyer_authenticated_catalog_batches b JOIN wb_buyer_authenticated_runs r USING(run_id)
            WHERE b.slot_id=? ORDER BY b.tick DESC LIMIT 1
        """, (slot_id,)).fetchone() if "wb_buyer_authenticated_catalog_batches" in tables else None
        if prior:
            frozen = json.loads(prior["requested_nm_ids_json"])
            # A crashed/in-flight or deliberately stopped batch cannot authorize a retry.
            if prior["remaining_nm_ids_json"] is None:
                return prior["run_id"], frozen, None
            remaining = json.loads(prior["remaining_nm_ids_json"])
            if tick <= prior["tick"] or not remaining:
                return prior["run_id"], frozen, []
            return f"{slot_id}-part-{tick}", frozen, remaining
        if conn.execute("SELECT 1 FROM wb_buyer_authenticated_runs WHERE run_id=?", (slot_id,)).fetchone():
            return slot_id, roster, []  # Already consumed by the previous collector.

        # Start the next slot with the least recently inspected cards. This also
        # advances the tail when a busy cycle only leaves room for one batch.
        day = _timestamp(started_at).astimezone(BUSINESS_ZONE).date()
        seen = conn.execute("""
            SELECT o.nm_id, max(julianday(o.measured_at)) AS last_seen
            FROM wb_buyer_authenticated_runs r JOIN wb_buyer_authenticated_observations o USING(run_id)
            WHERE r.business_date BETWEEN ? AND ? AND (
                o.status='observed' OR json_extract(o.payload_json,'$.reason') IN
                    ('authenticated_price_unavailable','authenticated_price_probe_failed')
            )
            GROUP BY o.nm_id
        """, ((day - timedelta(days=1)).isoformat(), day.isoformat()))
        last_seen = dict(seen)
    return slot_id, roster, sorted(roster, key=lambda nm: (last_seen.get(nm, 0), nm))


def begin_run(runtime: Any, *, run_id: str, started_at: str, requested_nm_ids: list[int],
              catalog_slot_id: str | None = None) -> str:
    if not run_id or not 1 <= len(requested_nm_ids) <= MAX_REQUESTED or len(set(requested_nm_ids)) != len(requested_nm_ids):
        raise ValueError("invalid buyer observation run scope")
    if any(not isinstance(nm_id, int) or not 0 < nm_id < 1_000_000_000_000 for nm_id in requested_nm_ids):
        raise ValueError("invalid buyer observation nm_id")
    business_date = business_date_from_timestamp(started_at)
    ensure_schema(runtime)
    with _connect(runtime, write=True) as connection:
        connection.execute(
            "INSERT INTO wb_buyer_authenticated_runs(run_id,business_date,started_at,status,requested_nm_ids_json) VALUES(?,?,?,?,?)",
            (run_id, business_date, started_at, "running", json.dumps(requested_nm_ids, separators=(",", ":"))),
        )
        if catalog_slot_id is not None:
            connection.execute(
                "INSERT INTO wb_buyer_authenticated_catalog_batches(slot_id,tick,run_id) VALUES(?,?,?)",
                (catalog_slot_id, int(_timestamp(started_at).timestamp()) // 600, run_id),
            )
    return business_date


def finish_run(runtime: Any, *, run_id: str, finished_at: str, status: str,
               remaining_nm_ids: list[int] | None = None) -> None:
    if status not in {"completed", "partial", "error", "auth_unavailable", "busy", "batch_completed"}:
        raise ValueError("invalid buyer observation run status")
    with _connect(runtime, write=True) as connection:
        result = connection.execute(
            "UPDATE wb_buyer_authenticated_runs SET finished_at=?,status=? WHERE run_id=? AND status='running'",
            (finished_at, status, run_id),
        )
        if result.rowcount != 1:
            raise ValueError("buyer observation run is not current")
        if remaining_nm_ids is not None:
            connection.execute(
                "UPDATE wb_buyer_authenticated_catalog_batches SET remaining_nm_ids_json=? WHERE run_id=?",
                (json.dumps(remaining_nm_ids, separators=(",", ":")), run_id),
            )


def begin_publication(runtime: Any, *, run_id: str, business_date: str, requested_at: str) -> tuple[bool, str]:
    """Reserve exactly one HTTP publication attempt; ambiguous POST is never retried."""
    with _connect(runtime, write=True) as connection:
        result = connection.execute(
            "INSERT OR IGNORE INTO wb_buyer_authenticated_publications(run_id,business_date,requested_at,status) VALUES(?,?,?,'launching')",
            (run_id, business_date, requested_at),
        )
        if result.rowcount == 1:
            return True, "launching"
        existing = connection.execute(
            "SELECT status FROM wb_buyer_authenticated_publications WHERE run_id=? AND business_date=?",
            (run_id, business_date),
        ).fetchone()
        return False, str(existing["status"] if existing is not None else "ambiguous")


def finish_publication(runtime: Any, *, run_id: str, business_date: str,
                       status: str, job_id: str = "", completed_at: str = "") -> None:
    if status not in {"completed", "error", "ambiguous", "blocked"}:
        raise ValueError("invalid buyer publication status")
    with _connect(runtime, write=True) as connection:
        connection.execute(
            "UPDATE wb_buyer_authenticated_publications SET status=?,job_id=?,completed_at=? WHERE run_id=? AND business_date=? AND status='launching'",
            (status, job_id[:100], completed_at, run_id, business_date),
        )


def _timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include timezone")
    return parsed.astimezone(timezone.utc)


def _positive(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if 0 < number < 10_000_000 else None


def _nonnegative_int(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value < 1_000_000_000 else None


def _seller_sizes(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > 40:
        return []
    rows = []
    for size in value:
        if not isinstance(size, Mapping) or not isinstance(size.get("sizeID"), int):
            return []
        rows.append({
            "size_id": size["sizeID"],
            "price_rub": _positive(size.get("price")),
            "discounted_price_rub": _positive(size.get("discountedPrice")),
            "club_discounted_price_rub": _positive(size.get("clubDiscountedPrice")),
        })
    return rows


def classify_observation(
    *, nm_id: int, buyer: Mapping[str, Any], seller: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Keep raw labelled prices; calculate only an explicitly qualified delta."""
    measured_at = str(buyer.get("measured_at") or "")
    _timestamp(measured_at)
    wallet = _positive(buyer.get("wallet_price"))
    nonwallet = _positive(buyer.get("normal_price"))
    authenticated = buyer.get("authenticated_session_proof") is True and str(buyer.get("session_status")) == "authenticated_surface"
    observed = str(buyer.get("status")) == "observed" and authenticated and wallet is not None and nonwallet is not None
    # The browser parser only accepts the ruble price label. External data with
    # an explicit different currency cannot populate either RUB price.
    buyer_currency_valid = buyer.get("currency", "RUB") == "RUB"
    observed = observed and buyer_currency_valid
    seller_currency = (seller or {}).get("currency")
    if not isinstance(seller_currency, str) or len(seller_currency) != 3 or not seller_currency.isascii() or not seller_currency.isalpha():
        seller_currency = None
    seller_sizes = _seller_sizes((seller or {}).get("sizes")) if seller_currency == "RUB" else []
    session_checked_at = str(buyer.get("session_checked_at") or "")
    if session_checked_at:
        _timestamp(session_checked_at)
    profile_reference = str(buyer.get("profile_reference") or "")
    auth_run_reference = str(buyer.get("auth_run_reference") or "")
    if len(profile_reference) > 100 or len(auth_run_reference) > 100:
        raise ValueError("invalid buyer proof reference")
    lifecycle = str(buyer.get("reader_lifecycle_status") or "clean")
    if lifecycle not in {"clean", "interrupted", "cleanup_failed", "resource_busy"}:
        raise ValueError("invalid buyer reader lifecycle")
    destination = buyer.get("destination_context")
    destination_id = _nonnegative_int(destination.get("dest_id")) if isinstance(destination, Mapping) else None
    result: dict[str, Any] = {
        "nm_id": nm_id, "measured_at": measured_at,
        "status": "observed" if observed else "unavailable",
        "reason": ("" if observed else "buyer_currency_unconfirmed" if not buyer_currency_valid
                   else str(buyer.get("reason") or "authenticated_price_unavailable")[:80]),
        "buyer_wallet_price_rub": wallet if observed else None,
        "buyer_nonwallet_price_rub": nonwallet if observed else None,
        "effective_nonwallet_discount": None,
        "effective_discount_reason": "seller_context_unavailable",
        "authenticated_spp": None,
        "spp_evidence": "components_unknown",
        "account_identity": "unverified",
        "destination_context": {"status": "identified", "dest_id": destination_id} if destination_id is not None else {"status": "unknown"},
        "variant_context": "unknown",
        "currency": "RUB",
        "seller_currency": seller_currency,
        "session_checked_at": session_checked_at,
        "profile_reference": profile_reference,
        "auth_run_reference": auth_run_reference,
        "reader_lifecycle_status": lifecycle,
        "buyer_source": "durable_chrome_visible_price_detail",
        "seller_source": "official_goods_filter" if seller else "unavailable",
        "seller_measured_at": str((seller or {}).get("measured_at") or ""),
        "seller_discount_pct": _nonnegative_int((seller or {}).get("discount")),
        "seller_club_discount_pct": _nonnegative_int((seller or {}).get("clubDiscount")),
        "seller_sizes": seller_sizes,
        "seller_discounted_price_rub": None,
        "seller_size_ids": [row["size_id"] for row in seller_sizes],
    }
    zone = buyer.get("zone")
    if isinstance(zone, str) and zone.removeprefix("-").isdigit() and len(zone) <= 15:
        result["zone"] = zone
    if not observed or not seller:
        return result
    if seller_currency != "RUB":
        result["effective_discount_reason"] = "seller_currency_unconfirmed"
        return result
    if not seller_sizes:
        return result
    normalized = []
    for size in seller_sizes:
        value = size["discounted_price_rub"]
        size_id = size["size_id"]
        if value is None:
            return result
        normalized.append((size_id, value))
    if len({item[1] for item in normalized}) != 1:
        result["effective_discount_reason"] = "seller_variants_have_different_prices"
        return result
    result["variant_context"] = "single_size" if len(normalized) == 1 else "uniform_seller_sizes"
    baseline = normalized[0][1]
    result["seller_discounted_price_rub"] = baseline
    try:
        skew = abs((_timestamp(str(seller.get("measured_at") or "")) - _timestamp(measured_at)).total_seconds())
    except ValueError:
        result["effective_discount_reason"] = "seller_timestamp_missing"
        return result
    if business_date_from_timestamp(seller["measured_at"]) != business_date_from_timestamp(measured_at):
        result["effective_discount_reason"] = "seller_buyer_business_date_mismatch"
        return result
    if skew > MAX_SELLER_SKEW_SECONDS:
        result["effective_discount_reason"] = "seller_buyer_timestamp_skew"
        return result
    if nonwallet > baseline:
        result["effective_discount_reason"] = "buyer_price_exceeds_seller_discounted"
        return result
    result["effective_nonwallet_discount"] = round((baseline - nonwallet) / baseline, 6)
    result["effective_discount_reason"] = "calculated_current_profile_nonwallet"
    return result


def import_verified_prior_evidence(runtime: Any, evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Import one actual earlier diagnostic with its original timestamps.

    The caller must independently verify the private file's SHA256 before this
    single DB mutation.  No measurement time or account identity is invented.
    """
    evidence_id = str(evidence.get("evidence_id") or "")
    nm_id = evidence.get("nm_id")
    buyer_raw = evidence.get("buyer")
    seller_raw = evidence.get("seller")
    if not evidence_id.startswith("wbc0081-") or type(nm_id) is not int or not isinstance(buyer_raw, Mapping) or not isinstance(seller_raw, Mapping):
        raise ValueError("invalid prior buyer evidence")
    if buyer_raw.get("authenticated_surface") is not True:
        raise ValueError("prior buyer evidence lacks authenticated surface")
    measured_at = str(buyer_raw.get("measured_at") or "")
    if business_date_from_timestamp(measured_at) != str(evidence.get("business_date") or ""):
        raise ValueError("prior buyer evidence date mismatch")
    sizes = seller_raw.get("sizes")
    if not isinstance(sizes, list):
        raise ValueError("prior seller size evidence missing")
    buyer = {
        "status": "observed", "session_status": "authenticated_surface",
        "authenticated_session_proof": True, "measured_at": measured_at,
        "wallet_price": buyer_raw.get("wallet_price_rub"),
        "normal_price": buyer_raw.get("nonwallet_price_rub"),
    }
    prior_destination = buyer_raw.get("destination")
    if isinstance(prior_destination, Mapping):
        buyer["destination_context"] = {"dest_id": prior_destination.get("dest_id")}
    seller = {
        "currency": "RUB",  # Verified import fields explicitly use *_rub.
        "measured_at": str(seller_raw.get("measured_at") or ""),
        "discount": seller_raw.get("discount"), "clubDiscount": seller_raw.get("club_discount"),
        "sizes": [{"sizeID": size.get("size_id"), "price": size.get("price_rub"),
                   "discountedPrice": size.get("discounted_price_rub"),
                   "clubDiscountedPrice": size.get("club_discounted_price_rub")}
                  for size in sizes if isinstance(size, Mapping)],
    }
    observation = classify_observation(nm_id=nm_id, buyer=buyer, seller=seller)
    if observation["status"] != "observed":
        raise ValueError("prior buyer evidence has no observed price")
    observation["buyer_source"] = "verified_prior_live_diagnostic_evidence"
    observation["evidence_id"] = evidence_id
    run_id = "buyer-auth-evidence-" + hashlib.sha256(evidence_id.encode()).hexdigest()[:24]
    begin_run(runtime, run_id=run_id, started_at=measured_at, requested_nm_ids=[nm_id])
    append_observation(runtime, run_id=run_id, observation=observation)
    finish_run(runtime, run_id=run_id, finished_at=measured_at, status="completed")
    return {"run_id": run_id, "business_date": business_date_from_timestamp(measured_at), "nm_id": nm_id}


def append_observation(runtime: Any, *, run_id: str, observation: Mapping[str, Any]) -> None:
    nm_id = observation.get("nm_id")
    measured_at = str(observation.get("measured_at") or "")
    if not isinstance(nm_id, int) or nm_id <= 0 or not measured_at:
        raise ValueError("invalid buyer observation")
    business_date = business_date_from_timestamp(measured_at)
    serialized = json.dumps(dict(observation), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(serialized) > 16384:
        raise ValueError("buyer observation too large")
    with _connect(runtime, write=True) as connection:
        run = connection.execute("SELECT business_date,requested_nm_ids_json,status FROM wb_buyer_authenticated_runs WHERE run_id=?", (run_id,)).fetchone()
        if run is None or run["status"] != "running" or nm_id not in json.loads(run["requested_nm_ids_json"]):
            raise ValueError("buyer observation does not belong to active run/date")
        existing = connection.execute("SELECT payload_json FROM wb_buyer_authenticated_observations WHERE run_id=? AND nm_id=?", (run_id, nm_id)).fetchone()
        if existing is not None:
            if existing["payload_json"] == serialized:
                return
            raise ValueError("buyer observation already exists with different content")
        connection.execute("INSERT INTO wb_buyer_authenticated_observations(run_id,nm_id,business_date,measured_at,status,payload_json) VALUES(?,?,?,?,?,?)",
                           (run_id, nm_id, business_date, measured_at, str(observation.get("status") or "unavailable"), serialized))


PROJECTION_POLICY = "authenticated_daily_independent_v2"
_BUYER_PROJECTION_SCOPE: ContextVar[dict[str, Any] | None] = ContextVar("buyer_projection_scope", default=None)


@contextmanager
def buyer_projection_scope(*, publication_key: str, cutoff_at: str, slot_started_at: str,
                           business_date: str, stage_result: Mapping[str, Any] | None = None):
    """Bind the admitted cycle's immutable input to its source-collection thread.

    A scope is not a browser permit. Yesterday and recovery dates do not acquire
    the current slot's freshness boundary. The caller keeps its normal cycle
    permit through both publications.
    """
    if not publication_key or len(publication_key) > 200:
        raise ValueError("invalid buyer projection publication key")
    cutoff = _timestamp(cutoff_at)
    if slot_started_at and _timestamp(slot_started_at) > cutoff:
        raise ValueError("buyer projection slot starts after cutoff")
    if slot_started_at and business_date_from_timestamp(slot_started_at) != business_date:
        raise ValueError("buyer projection slot date mismatch")
    datetime.fromisoformat(business_date)
    token = _BUYER_PROJECTION_SCOPE.set({
        "publication_key": publication_key, "cutoff_at": cutoff_at,
        "slot_started_at": slot_started_at, "business_date": business_date,
        "stage_result": deepcopy(dict(stage_result or {})),
    })
    try:
        yield
    finally:
        _BUYER_PROJECTION_SCOPE.reset(token)


def current_buyer_projection_scope() -> dict[str, Any] | None:
    return deepcopy(_BUYER_PROJECTION_SCOPE.get())


def _projection_context(payload: Mapping[str, Any]) -> tuple[str, str]:
    return (str(payload.get("auth_run_reference") or ""), str(payload.get("profile_reference") or ""))


def _same_price_variant(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    if str(left.get("currency") or "RUB") != str(right.get("currency") or "RUB"):
        return False
    if (left.get("variant_reference") or right.get("variant_reference")) and left.get("variant_reference") != right.get("variant_reference"):
        return False
    left_sizes, right_sizes = left.get("seller_size_ids"), right.get("seller_size_ids")
    if left_sizes or right_sizes:
        # Seller transport order is not variant identity. Missing proof on one
        # side still fails closed; only the same set of IDs can carry a metric.
        if not isinstance(left_sizes, list) or not isinstance(right_sizes, list):
            return False
        if set(left_sizes) != set(right_sizes):
            return False
    return True


def _read_daily_projection(runtime: Any, business_date: str, wanted: list[int], *,
                           cutoff_at: str = "", slot_started_at: str = "",
                           active_context: tuple[str, str] | None = None) -> dict[str, Any]:
    cutoff = _timestamp(cutoff_at) if cutoff_at else None
    slot_start = _timestamp(slot_started_at) if slot_started_at else None
    rows = []
    first_run = first_observed = ""
    try:
        with _connect(runtime) as connection:
            first_run = connection.execute("SELECT MIN(business_date) FROM wb_buyer_authenticated_runs").fetchone()[0] or ""
            first_observed = connection.execute("SELECT MIN(business_date) FROM wb_buyer_authenticated_observations WHERE status='observed'").fetchone()[0] or ""
            raw_rows = connection.execute("""SELECT o.nm_id,o.payload_json,o.status,o.measured_at,o.run_id,r.status AS run_status
                FROM wb_buyer_authenticated_observations o JOIN wb_buyer_authenticated_runs r ON r.run_id=o.run_id
                WHERE o.business_date=?""", (business_date,)).fetchall()
            rows = [row for row in raw_rows if cutoff is None or _timestamp(row["measured_at"]) <= cutoff]
    except sqlite3.OperationalError as error:
        if "no such table" not in str(error).lower():
            raise
    rows.sort(key=lambda row: (_timestamp(row["measured_at"]), row["run_id"]), reverse=True)
    parsed = [(row, json.loads(row["payload_json"])) for row in rows]
    # Either reference changing invalidates the entire old generation, including
    # when the first attempt in the new generation failed. Partial proof cannot
    # compose a value from an older context.
    latest_context = active_context if active_context is not None else _projection_context(parsed[0][1]) if parsed else None
    attempts: dict[int, dict[str, Any]] = {}
    prices: dict[int, tuple[Any, dict[str, Any]]] = {}
    discounts: dict[int, tuple[Any, dict[str, Any]]] = {}
    wanted_set = set(wanted)
    for row, payload in parsed:
        nm_id = int(row["nm_id"])
        if nm_id not in wanted_set:
            continue
        attempts.setdefault(nm_id, payload)
        context = _projection_context(payload)
        if not latest_context or not all(latest_context) or context != latest_context:
            continue
        if row["status"] != "observed" or _positive(payload.get("buyer_nonwallet_price_rub")) is None or _positive(payload.get("buyer_wallet_price_rub")) is None:
            continue
        prices.setdefault(nm_id, (row, payload))
        if (payload.get("effective_nonwallet_discount") is not None
                and _same_price_variant(prices[nm_id][1], payload)
                and (all(latest_context or ()) or row["run_id"] == prices[nm_id][0]["run_id"])):
            discounts.setdefault(nm_id, (row, payload))
    items = []
    metric_coverage = {key: {"covered_count": 0, "fresh_count": 0, "requested_count": len(wanted)}
                       for key in ("buyer_wallet_price_rub", "buyer_nonwallet_price_rub", "effective_nonwallet_discount")}
    for nm_id in wanted:
        if nm_id not in prices:
            continue
        price_row, price = prices[nm_id]
        item = dict(price)
        discount_row, discount = discounts.get(nm_id, (None, {}))
        item["effective_nonwallet_discount"] = discount.get("effective_nonwallet_discount")
        item["effective_discount_reason"] = discount.get("effective_discount_reason", price.get("effective_discount_reason", "seller_context_unavailable"))
        item["authenticated_spp"] = None
        item["account_identity"] = "unverified"
        item["price_measured_at"] = str(price["measured_at"])
        item["discount_measured_at"] = str(discount.get("measured_at") or "")
        item["discount_nonwallet_price_rub"] = discount.get("buyer_nonwallet_price_rub")
        item["discount_seller_measured_at"] = str(discount.get("seller_measured_at") or "")
        item["discount_seller_discounted_price_rub"] = discount.get("seller_discounted_price_rub")
        item["price_observation_reference"] = f"{price_row['run_id']}:{nm_id}"
        item["discount_observation_reference"] = f"{discount_row['run_id']}:{nm_id}" if discount_row else ""
        item["last_attempt_at"] = str(attempts[nm_id].get("measured_at") or "")
        item["last_attempt_reason"] = str(attempts[nm_id].get("reason") or "")
        item["last_discount_attempt_at"] = item["last_attempt_at"]
        item["last_discount_attempt_reason"] = str(attempts[nm_id].get("reason") or attempts[nm_id].get("effective_discount_reason") or "")
        item["metric_observations"] = {}
        for key in metric_coverage:
            is_discount = key == "effective_nonwallet_discount"
            measured = item["discount_measured_at" if is_discount else "price_measured_at"]
            present = item.get(key) is not None
            fresh = bool(present and slot_start is not None
                         and slot_start <= _timestamp(measured) < slot_start + timedelta(hours=3))
            metric_coverage[key]["covered_count"] += int(present)
            metric_coverage[key]["fresh_count"] += int(fresh)
            item["metric_observations"][key] = {
                "measured_at": measured, "observation_reference": item["discount_observation_reference" if is_discount else "price_observation_reference"],
                "fresh_in_slot": fresh if slot_start is not None else None,
                "age_seconds": max(0, (cutoff - _timestamp(measured)).total_seconds()) if measured and cutoff else None,
                "state": "missing" if not present else "fresh" if fresh else "daily_preserved" if slot_start is not None else "daily",
            }
        items.append(item)
    missing = [nm_id for nm_id in wanted if nm_id not in prices]
    latest_run_status = str(rows[0]["run_status"] or "") if rows else ""
    healthy = latest_run_status in {"completed", "batch_completed"}
    all_metrics = all(coverage["covered_count"] == len(wanted) for coverage in metric_coverage.values())
    diagnostics = {
        "projection_policy": PROJECTION_POLICY,
        "first_observed_business_date": first_observed, "first_run_business_date": first_run,
        "latest_run_status": latest_run_status, "cutoff_at": cutoff_at, "slot_started_at": slot_started_at,
        "account_identity": "unverified", "business_completeness_mode": "shadow",
        "current_auth_run_reference": latest_context[0] if latest_context else "",
        "current_profile_reference": latest_context[1] if latest_context else "",
        "metric_coverage": metric_coverage,
        "latest_attempt_reason_by_nm_id": {str(nm): str(p.get("reason") or "") for nm, p in attempts.items()},
        "latest_metric_attempt_reason_by_nm_id": {key: {
            str(nm): str(p.get("reason") or (p.get("effective_discount_reason") if key == "effective_nonwallet_discount" else "") or "")
            for nm, p in attempts.items()} for key in metric_coverage},
        "latest_attempt_measured_at_by_nm_id": {str(nm): str(p.get("measured_at") or "") for nm, p in attempts.items()},
    }
    return {"snapshot_date": business_date, "kind": "success" if items and not missing and healthy and all_metrics else "incomplete" if items else "empty",
            "requested_count": len(wanted), "covered_count": len(items), "missing_nm_ids": missing,
            "items": items, "diagnostics": diagnostics}


def _apply_stage_projection(projection: dict[str, Any], stage: Mapping[str, Any], *,
                            cutoff_at: str, slot_started_at: str) -> None:
    """Add this slot's queue/attempt outcomes without restamping daily facts."""
    diagnostics = projection["diagnostics"]
    item_states = {}
    cutoff = _timestamp(cutoff_at)
    slot_start = _timestamp(slot_started_at) if slot_started_at else None
    for raw in stage.get("item_states", []) or []:
        if not isinstance(raw, Mapping) or type(raw.get("nm_id")) is not int:
            raise ValueError("invalid buyer stage item state")
        nm_id = raw["nm_id"]
        attempted_at = str(raw.get("attempted_at") or "")
        if attempted_at and _timestamp(attempted_at) > cutoff:
            raise ValueError("buyer stage attempt after projection cutoff")
        attempted_in_slot = bool(attempted_at and (slot_start is None
                                 or slot_start <= _timestamp(attempted_at) < slot_start + timedelta(hours=3)))
        state = {key: str(raw.get(key) or "") for key in
                 ("state", "reason", "discount_reason", "attempted_at", "last_observation_at", "origin_slot", "run_id")}
        state.update({"nm_id": nm_id, "attempted_in_slot": attempted_in_slot})
        state["metric_states"] = {key: {
            "state": "unavailable" if key == "effective_nonwallet_discount" and state["discount_reason"] else state["state"],
            "reason": state["discount_reason"] if key == "effective_nonwallet_discount" and state["discount_reason"] else state["reason"],
            "attempted_at": attempted_at, "attempted_in_slot": attempted_in_slot,
        } for key in diagnostics["metric_coverage"]}
        if nm_id in item_states:
            raise ValueError("duplicate buyer stage item state")
        item_states[nm_id] = state
        if attempted_in_slot:
            diagnostics["latest_attempt_reason_by_nm_id"][str(nm_id)] = state["reason"]
            diagnostics["latest_attempt_measured_at_by_nm_id"][str(nm_id)] = attempted_at
            for key, metric_state in state["metric_states"].items():
                diagnostics["latest_metric_attempt_reason_by_nm_id"][key][str(nm_id)] = metric_state["reason"]
    diagnostics["current_slot_item_states_by_nm_id"] = {str(nm): state for nm, state in sorted(item_states.items())}
    diagnostics["stage_status"] = str(stage.get("status") or "")
    diagnostics["stage_reason"] = str(stage.get("reason") or "")
    for item in projection["items"]:
        state = item_states.get(item["nm_id"])
        if state is not None:
            item["current_slot_state"] = state
            if state["attempted_in_slot"]:
                item["last_attempt_at"] = state["attempted_at"]
                item["last_attempt_reason"] = state["reason"]
                item["last_discount_attempt_at"] = state["attempted_at"]
                item["last_discount_attempt_reason"] = state["metric_states"]["effective_nonwallet_discount"]["reason"]
    interrupted = (bool(stage.get("status")) and stage["status"] not in {"complete", "completed", "success"}) or bool(stage.get("pending_nm_ids"))
    interrupted = interrupted or any(state["state"] != "observed" or state["discount_reason"] for state in item_states.values())
    if interrupted and projection["kind"] == "success":
        projection["kind"] = "incomplete"


def load_daily_projection(runtime: Any, business_date: str, requested_nm_ids: list[int], *,
                          cutoff_at: str = "", slot_started_at: str = "", preserve_historical: bool = False) -> dict[str, Any]:
    """Independent same-day metrics, actual times and separate slot freshness.

    An admitted cycle binds a single immutable input. Late observations and
    source retries cannot change that input between Ready and History.
    """
    wanted = list(dict.fromkeys(int(item) for item in requested_nm_ids))
    scope = _BUYER_PROJECTION_SCOPE.get()
    if scope is not None and scope["business_date"] == business_date:
        return freeze_daily_projection(runtime, requested_nm_ids=wanted, **scope)
    if preserve_historical or (scope is not None and business_date < scope["business_date"]):
        from packages.application.wb_buyer_projection_history import preserved_historical_projection
        preserved = preserved_historical_projection(runtime, business_date, wanted)
        if preserved is not None:
            return preserved
    return _read_daily_projection(runtime, business_date, wanted,
                                  cutoff_at=cutoff_at, slot_started_at=slot_started_at)


def freeze_daily_projection(runtime: Any, *, publication_key: str, business_date: str,
                            requested_nm_ids: list[int], cutoff_at: str, slot_started_at: str = "",
                            stage_result: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Freeze once by admitted publication key; never overwrite completed input."""
    wanted = list(dict.fromkeys(int(item) for item in requested_nm_ids))
    _timestamp(cutoff_at)
    roster = json.dumps(wanted, separators=(",", ":"))
    with _connect(runtime, write=True) as connection:
        connection.execute("""CREATE TABLE IF NOT EXISTS wb_buyer_authenticated_projection_inputs (
            publication_key TEXT NOT NULL, business_date TEXT NOT NULL, cutoff_at TEXT NOT NULL,
            slot_started_at TEXT NOT NULL, requested_nm_ids_json TEXT NOT NULL,
            payload_json TEXT NOT NULL, payload_digest TEXT NOT NULL,
            PRIMARY KEY(publication_key,business_date))""")
        prior = connection.execute("SELECT * FROM wb_buyer_authenticated_projection_inputs WHERE publication_key=? AND business_date=?",
                                   (publication_key, business_date)).fetchone()
    if prior is not None:
        if prior["requested_nm_ids_json"] != roster or prior["cutoff_at"] != cutoff_at or prior["slot_started_at"] != slot_started_at:
            raise ValueError("buyer projection frozen input identity changed")
        return json.loads(prior["payload_json"])
    stage = dict(stage_result or {})
    active_context = ((str(stage.get("auth_run_reference") or ""), str(stage.get("profile_reference") or ""))
                      if "auth_run_reference" in stage or "profile_reference" in stage else None)
    projection = _read_daily_projection(runtime, business_date, wanted, cutoff_at=cutoff_at,
                                        slot_started_at=slot_started_at, active_context=active_context)
    _apply_stage_projection(projection, stage, cutoff_at=cutoff_at, slot_started_at=slot_started_at)
    projection["diagnostics"].update({"publication_key": publication_key, "stage_result": deepcopy(dict(stage_result or {}))})
    serialized = json.dumps(projection, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(serialized.encode()).hexdigest()
    projection["diagnostics"]["frozen_input_digest"] = digest
    serialized = json.dumps(projection, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    with _connect(runtime, write=True) as connection:
        connection.execute("INSERT OR IGNORE INTO wb_buyer_authenticated_projection_inputs VALUES(?,?,?,?,?,?,?)",
                           (publication_key, business_date, cutoff_at, slot_started_at, roster, serialized, digest))
        saved = connection.execute("SELECT * FROM wb_buyer_authenticated_projection_inputs WHERE publication_key=? AND business_date=?",
                                   (publication_key, business_date)).fetchone()
        if saved["requested_nm_ids_json"] != roster or saved["cutoff_at"] != cutoff_at or saved["slot_started_at"] != slot_started_at:
            raise ValueError("buyer projection frozen input identity changed")
        return json.loads(saved["payload_json"])
