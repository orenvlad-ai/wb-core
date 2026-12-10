"""Local, read-only v2 archive of completed Promotion campaigns.

The archive is evidence of a dated read, never a source of current bids. Files
are content addressed, atomically published without replacement, and read back.
No token or token hash is persisted; ordinary token rotation remains supported.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Callable, Mapping

from packages.application.change_registry import canonical_digest, canonical_json

CONTRACT_NAME = "wb_terminal_campaign_archive"
CONTRACT_VERSION = 1
HISTORICAL_SUPPORT = "historical_terminal_v2_archive"


class TerminalArchiveError(ValueError):
    """Archive is incomplete, corrupt, unstable, or bound to another account."""


def terminal_entries(entries: Mapping[int, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Fingerprint exactly ID + type + status + normalized count changeTime."""
    result = []
    for advert_id, entry in sorted(entries.items()):
        if entry["campaign_status"] != 7:
            continue
        change = entry["change_time"]
        if change.get("status") != "exact" or (change.get("value") or {}).get("kind") != "text":
            raise TerminalArchiveError("terminal count changeTime is not exact")
        result.append({"advert_id": int(advert_id), "campaign_type": entry["campaign_type"],
                       "campaign_status": 7, "change_time": change})
    return result


def _v2_membership(detail: Mapping[str, Any]) -> list[int]:
    """Validate every membership row; never salvage an apparently exact subset."""
    rows = detail.get("nm_settings")
    if not isinstance(rows, list) or not rows:
        raise TerminalArchiveError("v2 detail membership is missing or empty")
    ids: list[int] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise TerminalArchiveError("v2 detail membership row is not an object")
        aliases = [key for key in ("nm_id", "nmId") if key in row]
        if len(aliases) != 1:
            raise TerminalArchiveError("v2 detail membership identity is absent or ambiguous")
        nm_id = row[aliases[0]]
        if type(nm_id) is not int or not 0 < nm_id < 2**63 or nm_id in ids:
            raise TerminalArchiveError("v2 detail membership identity is invalid or duplicated")
        ids.append(nm_id)
    return sorted(ids)


def _bound_source(source: Any, seller_id: str, account_scope: str) -> None:
    """Same canonical seller/sid boundary as Cleaner; JWT is not reauthenticated here."""
    try:
        runtime = source._runtime()
        body = runtime.token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if (claims.get("sid") != seller_id
                or os.environ.get("SELLER_PORTAL_CANONICAL_SUPPLIER_ID") != seller_id
                or os.environ.get("CHANGE_REGISTRY_ACCOUNT_SCOPE", "seller-portal-primary") != account_scope
                or runtime.base_url != "https://advert-api.wildberries.ru"):
            raise ValueError()
    except (AttributeError, ValueError, IndexError, TypeError):
        raise TerminalArchiveError("canonical seller/account/token binding differs") from None


def export_terminal_archive(*, source: Any, seller_id: str, account_scope: str,
                            directory: Path, now_fn: Callable[[], Any] | None = None,
                            sleep_fn: Callable[[float], None] = time.sleep) -> Path:
    """Only count GET and v2 detail GET; reject any uncertainty before file publication."""
    from packages.application.change_registry_source_acquisition import (
        _parse_ads_count_manifest, canonical_utc_timestamp, canonicalize_acquisition_timestamps,
    )
    if getattr(source, "campaign_version", "v2") != "v2":
        raise TerminalArchiveError("export requires the v2 source")
    clock = now_fn or (lambda: datetime.now(timezone.utc))
    started = canonical_utc_timestamp(clock(), allow_naive=False)
    _bound_source(source, seller_id, account_scope)
    count_before = source.fetch_campaign_count()
    if not isinstance(count_before, Mapping):
        raise TerminalArchiveError("count response is not an object")
    parsed = _parse_ads_count_manifest(count_before)
    if parsed["issues"]:
        raise TerminalArchiveError("count manifest is partial")
    terminal = terminal_entries(parsed["entries"])
    details: dict[int, Mapping[str, Any]] = {}
    ids = [row["advert_id"] for row in terminal if row["campaign_type"] != 6]
    batch_evidence = []
    for offset in range(0, len(ids), 50):
        if offset:
            sleep_fn(3.0)
        _bound_source(source, seller_id, account_scope)
        batch = ids[offset:offset + 50]
        payload = source.fetch_adverts(batch, statuses=None, payment_type="")
        adverts = payload.get("adverts") if isinstance(payload, Mapping) else None
        if not isinstance(adverts, list):
            raise TerminalArchiveError("v2 detail response is not an array")
        observed = []
        for row in adverts:
            if not isinstance(row, Mapping):
                raise TerminalArchiveError("v2 detail row is not an object")
            advert_id = row.get("id", row.get("advertId"))
            if (type(advert_id) is not int or advert_id not in batch or advert_id in details
                    or type(row.get("status")) is not int or row["status"] != 7):
                raise TerminalArchiveError("v2 detail identity/status differs")
            if "type" in row and row["type"] != parsed["entries"][advert_id]["campaign_type"]:
                raise TerminalArchiveError("v2 detail campaign type differs")
            _v2_membership(row)
            details[advert_id] = dict(row)
            observed.append(advert_id)
        if sorted(observed) != batch:
            raise TerminalArchiveError("v2 terminal details are incomplete")
        batch_evidence.append({"requested_ids": batch, "response_digest": canonical_digest(
            canonicalize_acquisition_timestamps(payload))})
    _bound_source(source, seller_id, account_scope)
    sleep_fn(1.0)
    count_after = source.fetch_campaign_count()
    if not isinstance(count_after, Mapping):
        raise TerminalArchiveError("second count response is not an object")
    after = _parse_ads_count_manifest(count_after)
    if after["issues"] or terminal_entries(after["entries"]) != terminal:
        raise TerminalArchiveError("terminal roster changed during export")
    records = [{**row, "observed_at": started,
                "trust": "v2_detail_verified" if row["advert_id"] in details else "legacy_count_only",
                "v2_detail": details.get(row["advert_id"]),
                "v2_detail_digest": canonical_digest(canonicalize_acquisition_timestamps(details[row["advert_id"]]))
                if row["advert_id"] in details else None} for row in terminal]
    payload = canonicalize_acquisition_timestamps({
        "contract_name": CONTRACT_NAME, "contract_version": CONTRACT_VERSION,
        "seller_id": seller_id, "account_scope": account_scope,
        "interval": {"started_at": started, "completed_at": canonical_utc_timestamp(clock())},
        "binding": {"mode": "canonical_config_and_token_sid", "seller_claim_matches": True},
        "source": {"count": "/adv/v1/promotion/count", "detail": "/api/advert/v2/adverts"},
        "terminal_entries": terminal, "terminal_count_fingerprint": canonical_digest(terminal),
        "count_before_digest": canonical_digest(canonicalize_acquisition_timestamps(count_before)),
        "count_after_digest": canonical_digest(canonicalize_acquisition_timestamps(count_after)),
        "detail_batches": batch_evidence, "records": records,
        "wb_mutation_calls": {"post": 0, "patch": 0, "delete": 0},
        "usage": "historical_only_never_current_bid_or_write_source",
    })
    payload["archive_digest"] = canonical_digest(payload)
    directory = Path(directory).expanduser().resolve()
    if any((parent / ".git").exists() for parent in (directory, *directory.parents)):
        raise TerminalArchiveError("campaign exports must remain outside Git checkouts")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = directory / (payload["archive_digest"].split(":", 1)[1] + ".json")
    fd, temporary = tempfile.mkstemp(prefix=".terminal-archive-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(canonical_json(payload) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), 0o400)
        try:
            os.link(temporary, destination)  # atomic create-if-absent; never replace
        except FileExistsError:
            if destination.read_text(encoding="utf-8") != canonical_json(payload) + "\n":
                raise TerminalArchiveError("existing archive bytes differ") from None
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        os.unlink(temporary)
    load_terminal_archive(destination, seller_id=seller_id, account_scope=account_scope)
    return destination


def load_terminal_archive(path: Path, *, seller_id: str, account_scope: str) -> dict[str, Any]:
    """Read and validate the sealed file; compare live count only for real omissions."""
    from packages.application.change_registry_source_acquisition import canonicalize_acquisition_timestamps
    try:
        path = Path(path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        unsigned = dict(payload)
        digest = unsigned.pop("archive_digest")
        if (payload.get("contract_name") != CONTRACT_NAME or payload.get("contract_version") != 1
                or payload.get("seller_id") != seller_id or payload.get("account_scope") != account_scope
                or canonicalize_acquisition_timestamps(payload) != payload
                or canonical_digest(unsigned) != digest or path.name != digest.split(":", 1)[1] + ".json"
                or payload.get("binding") != {"mode": "canonical_config_and_token_sid", "seller_claim_matches": True}
                or payload.get("source") != {"count": "/adv/v1/promotion/count", "detail": "/api/advert/v2/adverts"}
                or payload.get("usage") != "historical_only_never_current_bid_or_write_source"
                or payload.get("wb_mutation_calls") != {"post": 0, "patch": 0, "delete": 0}):
            raise ValueError()
        terminal = payload["terminal_entries"]
        if (not isinstance(terminal, list) or canonical_digest(terminal) != payload["terminal_count_fingerprint"]
                or len({row["advert_id"] for row in terminal}) != len(terminal)):
            raise ValueError()
        records = payload["records"]
        if not isinstance(records, list) or len(records) != len(terminal):
            raise ValueError()
        for record, row in zip(records, terminal):
            if any(record.get(key) != value for key, value in row.items()):
                raise ValueError()
            detail = record.get("v2_detail")
            if row["campaign_type"] == 6 and detail is None and record.get("trust") == "legacy_count_only":
                continue
            if (record.get("trust") != "v2_detail_verified" or not isinstance(detail, Mapping)
                    or detail.get("id", detail.get("advertId")) != row["advert_id"]
                    or detail.get("status") != 7 or row["campaign_status"] != 7
                    or canonical_digest(detail) != record.get("v2_detail_digest")):
                raise ValueError()
            _v2_membership(detail)
        return payload
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise TerminalArchiveError("terminal archive scope, fingerprint or integrity differs") from None


def archive_omission_matches(entry: Mapping[str, Any], archive: Mapping[str, Any]) -> bool:
    """Exact dated tuple parity for this missing ID, independent of roster growth."""
    try:
        current = terminal_entries({int(entry["advert_id"]): entry})
        archived = [row for row in archive["terminal_entries"] if row["advert_id"] == entry["advert_id"]]
        return bool(current) and canonical_digest(current) == canonical_digest(archived)
    except (TerminalArchiveError, KeyError, TypeError, ValueError):
        return False


def historical_campaign(entry: Mapping[str, Any], archive: Mapping[str, Any]) -> dict[str, Any]:
    """Metadata only: deliberately no current mapping, state, payment model or bids."""
    if not archive_omission_matches(entry, archive):
        raise TerminalArchiveError("missing ID terminal count fingerprint differs")
    record = next(row for row in archive["records"] if row["advert_id"] == entry["advert_id"])
    if record["trust"] != "v2_detail_verified":
        raise TerminalArchiveError("missing campaign lacks verified v2 detail")
    historical_nm_ids = _v2_membership(record["v2_detail"])
    result = {"historical_nm_ids": historical_nm_ids, "advert_id": entry["advert_id"], "campaign_type": entry["campaign_type"],
              "manifest_status": 7, "source_support": HISTORICAL_SUPPORT,
              "historical_only": True, "campaign_target_actionable": False, "bids": [],
              "archived_observed_at": record["observed_at"],
              "discovered_change_at": entry["change_time"],
              "archive_digest": archive["archive_digest"],
              "terminal_count_fingerprint": archive["terminal_count_fingerprint"],
              "source_evidence_digest": record["v2_detail_digest"]}
    result["record_digest"] = canonical_digest(result)
    return result
