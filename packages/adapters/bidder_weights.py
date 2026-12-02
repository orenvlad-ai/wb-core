"""Isolated 14-day bidder weights; no WebCore database or cycle API calls.

``load_weights(root, day)`` only reads ``root/weights/<day>.json``. ``day`` is
the inclusive, completed Moscow reporting day. The CLI can collect official
read-only normquery/positions responses over SSH without copying a WB token to
the Mac, or import an existing audit JSONL (the scale.py observation format).

Examples (keep root outside Git)::

  python3 -m packages.adapters.bidder_weights collect --root /tmp/bidder \
      --day 2026-12-01 --ssh-host wb-core-eu-root
  python3 -m packages.adapters.bidder_weights import --root /tmp/bidder \
      --day 2026-12-01 --input /private/audit.jsonl --total-source flat

The default denominator is positions.ranges.views, i.e. search impressions
with a known position, NOT v4 fullstats search impressions. Imported ``flat``
uses search/direct rows only. These bases are not interchangeable. No live
fullstats, campaign inventory, seller analytics, retries, or production writes
are performed. Quotas are per seller account, not per token; different paths
do not constitute proof of independently guaranteed upstream quota buckets.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib import error, parse, request
from zoneinfo import ZoneInfo

TARGETS = (
    {"nm": 210183919, "campaign": 28158169, "name": "Clean"},
    {"nm": 1235346302, "campaign": 40748140, "name": "No Frame"},
    {"nm": 428854502, "campaign": 28241461, "name": "Matte"},
)
SCHEMA = "bidder_weights_v1"
CLUSTERS_PATH = "/adv/v1/normquery/stats"
POSITIONS_PATH = "/api/advert/v0/positions"
FLAT_PATH = "/api/advert/v4/fullstats"
TOTAL_BASES = {"positions": "search_impressions_with_known_position",
               "flat": "fullstats_search_direct_impressions"}
MAX_BYTES = 32 * 1024 * 1024


class WeightsError(ValueError):
    """A safe diagnostic code, never an upstream payload or credential."""


def latest_closed_day() -> date:
    return datetime.now(ZoneInfo("Europe/Moscow")).date() - timedelta(days=1)


def _days(day: date) -> list[str]:
    if type(day) is not date or day > latest_closed_day():
        raise WeightsError("day_must_be_completed_moscow_date")
    return [(day - timedelta(days=i)).isoformat() for i in reversed(range(14))]


def _count(value) -> int:
    if type(value) is not int or value < 0:
        raise WeightsError("invalid_impressions")
    return value


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":")).encode()).hexdigest()


def _failure(target, code, *, dates=None, basis=None):
    # Unknown remains None: callers must not coerce it into a zero denominator.
    row = dict(target, total=None, clusters={}, error={"code": code})
    if dates:
        row["error"]["dates"] = dates
    if basis:
        row["total_basis"] = basis
    return row


def _bounded_json(path: Path):
    if path.stat().st_size > MAX_BYTES:
        raise WeightsError("snapshot_too_large")
    return json.loads(path.read_text(encoding="utf-8"))


def load_weights(root: Path, day: date) -> list[dict]:
    """Return three independent cards; failed cards carry ``total=None,error``.

    Complete rows have nm/campaign/name/total/clusters plus total_basis and
    period_start/period_end. A missing, corrupt, wrong-period, or identity-
    mismatched snapshot never silently falls back to older weights.
    """
    days = _days(day)
    try:
        snapshot = _bounded_json(Path(root) / "weights" / f"{day.isoformat()}.json")
        unsigned = {k: v for k, v in snapshot.items() if k != "sha256"}
        if snapshot.get("sha256") != _digest(unsigned):
            raise WeightsError("snapshot_digest_mismatch")
        if (snapshot.get("schema_version") != SCHEMA or
                snapshot.get("period") != {"from": days[0], "to": days[-1]}):
            raise WeightsError("snapshot_period_or_schema_mismatch")
        observations = snapshot.get("observations")
        if not isinstance(observations, list):
            raise WeightsError("snapshot_observations_invalid")
        return build_weights(observations, day, total_source=snapshot["total_source"])
    except FileNotFoundError:
        code = "weights_snapshot_missing"
    except WeightsError as exc:
        code = str(exc)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        code = "weights_snapshot_invalid"
    return [_failure(t, code) for t in TARGETS]


def _observation(observations, path, days):
    matches = [o for o in observations if isinstance(o, dict)
               and parse.urlsplit(str(o.get("path", ""))).path == path]
    if len(matches) != 1:
        raise WeightsError("source_missing_or_duplicate")
    observation = matches[0]
    if observation.get("host") != "advert-api.wildberries.ru":
        raise WeightsError("source_host_mismatch")
    if observation.get("status") != 200:
        raise WeightsError("source_http_error")
    try:
        at = datetime.fromisoformat(observation["at"].replace("Z", "+00:00"))
        if at.tzinfo is None or at.astimezone(ZoneInfo("Europe/Moscow")).date() <= date.fromisoformat(days[-1]):
            raise WeightsError("source_observed_before_day_closed")
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise WeightsError("source_observation_time_invalid") from exc
    if path == CLUSTERS_PATH:
        req = observation.get("req")
        if not isinstance(req, dict) or req.get("from") != days[0] or req.get("to") != days[-1]:
            raise WeightsError("source_period_mismatch")
        pairs = req.get("items")
        if not isinstance(pairs, list):
            raise WeightsError("source_request_pairs_invalid")
    else:
        query = parse.parse_qs(parse.urlsplit(observation["path"]).query)
        if query.get("beginDate") != [days[0]] or query.get("endDate") != [days[-1]]:
            raise WeightsError("source_period_mismatch")
    return observation


def _requested(observation, target):
    if parse.urlsplit(observation["path"]).path == CLUSTERS_PATH:
        if not any(isinstance(p, dict) and p.get("advertId") == target["campaign"]
                   and p.get("nmId") == target["nm"] for p in observation["req"]["items"]):
            raise WeightsError("pair_not_requested")
    else:
        query = parse.parse_qs(parse.urlsplit(observation["path"]).query)
        if str(target["campaign"]) not in query.get("advertIds", [""])[0].split(","):
            raise WeightsError("pair_not_requested")
        if query.get("nmIds") and str(target["nm"]) not in query["nmIds"][0].split(","):
            raise WeightsError("pair_not_requested")


def _clusters(observation, target, days):
    _requested(observation, target)
    body = observation.get("body")
    if not isinstance(body, dict) or not isinstance(body.get("items"), list):
        raise WeightsError("clusters_response_invalid")
    pairs = [p for p in body["items"] if isinstance(p, dict)
             and p.get("advertId") == target["campaign"] and p.get("nmId") == target["nm"]]
    if len(pairs) != 1 or not isinstance(pairs[0].get("dailyStats"), list):
        raise WeightsError("clusters_pair_missing_or_duplicate")
    clusters, seen, found_days = Counter(), set(), set()
    for row in pairs[0]["dailyStats"]:
        if not isinstance(row, dict) or row.get("date") not in days:
            raise WeightsError("clusters_date_invalid")
        stat = row.get("stat")
        if not isinstance(stat, dict) or not isinstance(stat.get("normQuery"), str) or not stat["normQuery"].strip():
            raise WeightsError("clusters_phrase_invalid")
        phrase, reporting_day = stat["normQuery"], row["date"]
        if (reporting_day, phrase) in seen:
            raise WeightsError("clusters_duplicate_day_phrase")
        seen.add((reporting_day, phrase))
        found_days.add(reporting_day)
        clusters[phrase] += _count(stat.get("views"))
    return dict(sorted(clusters.items(), key=lambda item: (-item[1], item[0]))), found_days


def _totals(observation, target, days, source):
    _requested(observation, target)
    body = observation.get("body")
    if not isinstance(body, dict) or not isinstance(body.get("rows"), list):
        raise WeightsError("totals_response_invalid")
    totals = {}
    for row in body["rows"]:
        if not isinstance(row, dict):
            raise WeightsError("totals_row_invalid")
        if row.get("advertId") != target["campaign"] or row.get("nmId") != target["nm"]:
            continue
        if source == "flat" and (row.get("placement") != "search" or row.get("conversionType") != "direct"):
            continue
        reporting_day = row.get("date")
        if reporting_day not in days or reporting_day in totals:
            raise WeightsError("totals_date_missing_invalid_or_duplicate")
        if source == "positions":
            ranges = row.get("ranges")
            if not isinstance(ranges, list) or not ranges:
                raise WeightsError("position_ranges_missing")
            seen = set()
            value = 0
            for item in ranges:
                if not isinstance(item, dict) or not isinstance(item.get("range"), str) or item["range"] in seen:
                    raise WeightsError("position_ranges_invalid_or_duplicate")
                seen.add(item["range"])
                value += _count(item.get("views"))
            totals[reporting_day] = value
        else:
            totals[reporting_day] = _count(row.get("views"))
    missing = sorted(set(days) - totals.keys())
    if missing:
        raise WeightsError("totals_days_missing:" + ",".join(missing))
    return totals


def build_weights(observations: list[dict], day: date, *, total_source="positions") -> list[dict]:
    """Validate real observation envelopes; isolate malformed/omitted SKU rows."""
    days = _days(day)
    if total_source not in TOTAL_BASES:
        raise WeightsError("total_source_invalid")
    basis = TOTAL_BASES[total_source]
    try:
        clusters_observation = _observation(observations, CLUSTERS_PATH, days)
        totals_observation = _observation(observations, POSITIONS_PATH if total_source == "positions" else FLAT_PATH, days)
    except WeightsError as exc:
        return [_failure(t, str(exc), basis=basis) for t in TARGETS]
    result = []
    for target in TARGETS:
        try:
            clusters, found_days = _clusters(clusters_observation, target, days)
            totals = _totals(totals_observation, target, days, total_source)
            missing = sorted(d for d in days if totals[d] > 0 and d not in found_days)
            if missing:
                raise WeightsError("clusters_days_missing:" + ",".join(missing))
            total = sum(totals.values())
            if sum(clusters.values()) > total:
                raise WeightsError("cluster_impressions_exceed_denominator")
            result.append(dict(target, total=total, clusters=clusters, total_basis=basis,
                               period_start=days[0], period_end=days[-1]))
        except WeightsError as exc:
            code, _, dates = str(exc).partition(":")
            result.append(_failure(target, code, dates=dates.split(",") if dates else None, basis=basis))
    return result


def save_observations(root: Path, day: date, observations: list[dict], *, total_source="positions") -> Path:
    """Atomic, private local snapshot; never overwrite an already complete day."""
    days = _days(day)
    rows = build_weights(observations, day, total_source=total_source)
    directory = Path(root) / "weights"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / f"{day.isoformat()}.json"
    if path.exists() and all("error" not in r for r in load_weights(root, day)):
        raise WeightsError("complete_snapshot_already_exists")
    value = {"schema_version": SCHEMA, "period": {"from": days[0], "to": days[-1]},
             "created_at": datetime.now(timezone.utc).isoformat(),
             "total_source": total_source, "observations": observations, "rows": rows}
    value["sha256"] = _digest(value)
    fd, temporary = tempfile.mkstemp(prefix=".weights-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return path


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _fetch_observations(day: date, token: str) -> list[dict]:
    days = _days(day)
    items = [{"advertId": t["campaign"], "nmId": t["nm"]} for t in TARGETS]
    query = parse.urlencode({"advertIds": ",".join(str(t["campaign"]) for t in TARGETS),
                             "nmIds": ",".join(str(t["nm"]) for t in TARGETS),
                             "beginDate": days[0], "endDate": days[-1]})
    calls = [(CLUSTERS_PATH, {"from": days[0], "to": days[-1], "items": items}),
             (POSITIONS_PATH + "?" + query, None)]
    observations = []
    opener = request.build_opener(_NoRedirect)
    for index, (path, payload) in enumerate(calls):
        if index:
            time.sleep(6.1)
        observation = {"at": datetime.now(timezone.utc).isoformat(), "host": "advert-api.wildberries.ru",
                       "path": path, "req": payload}
        req = request.Request("https://advert-api.wildberries.ru" + path,
                              data=json.dumps(payload).encode() if payload is not None else None,
                              headers={"Authorization": token, "Content-Type": "application/json"})
        try:
            with opener.open(req, timeout=30) as response:
                raw = response.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    raise WeightsError("response_too_large")
                observation.update(status=response.status, body=json.loads(raw))
        except error.HTTPError as exc:
            observation.update(status=exc.code, body=None, error="source_http_error")
        except (OSError, ValueError, WeightsError):
            observation.update(status=None, body=None, error="source_transport_or_json_error")
        observations.append(observation)
    return observations


def _ssh_collect(host: str, day: date, env_file: str) -> list[dict]:
    # Execute this adapter's vetted source from stdin: no install, secret export,
    # bytecode, file creation, or environment mutation on the production host.
    if not host or host.startswith("-") or any(c.isspace() for c in host):
        raise WeightsError("ssh_host_invalid")
    source = Path(__file__).read_text(encoding="utf-8")
    wrapper = ("import sys; sys.dont_write_bytecode=True\n"
               "scope={'__name__':'bidder_weights_remote'}\n"
               f"exec({source!r},scope)\n"
               "import os, json, shlex\n"
               f"env_path={env_file!r}\n"
               "token=os.environ.get('WB_API_TOKEN','')\n"
               "if not token:\n"
               " for raw in open(env_path,encoding='utf-8'):\n"
               "  key,sep,value=raw.strip().partition('=')\n"
               "  if sep and key.strip()=='WB_API_TOKEN':\n"
               "   parts=shlex.split(value);token=parts[0] if parts else '';break\n"
               "if not token: raise SystemExit('WB token unavailable on remote host')\n"
               f"rows=scope['_fetch_observations'](scope['date'].fromisoformat({day.isoformat()!r}),token)\n"
               "print(json.dumps(rows,ensure_ascii=False))\n")
    completed = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host,
                                "python3 -B -"], input=wrapper, text=True, capture_output=True, timeout=100)
    if completed.returncode:
        # Remote stderr may contain operational details: never propagate it.
        raise WeightsError("remote_collection_failed")
    if len(completed.stdout.encode()) > MAX_BYTES:
        raise WeightsError("remote_response_too_large")
    try:
        value = json.loads(completed.stdout)
    except ValueError as exc:
        raise WeightsError("remote_response_invalid") from exc
    if not isinstance(value, list):
        raise WeightsError("remote_response_invalid")
    return value


def collect(root: Path, day: date, *, ssh_host: str | None = None,
            remote_env: str = "/opt/wb-ai/.env") -> list[dict]:
    """Explicit producer entrypoint, separate from the network-free loader.

    One local producer per day; a complete cache hit performs no WB request.
    Sidecars use their existing WB_API_TOKEN environment. A partial/error day
    may be explicitly recollected; 429 is never retried within an invocation.
    """
    _days(day)
    directory = Path(root) / "weights"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(directory / f".{day.isoformat()}.collect.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WeightsError("collection_in_progress") from exc
        cached = load_weights(root, day)
        if all("error" not in row for row in cached):
            return cached
        if ssh_host:
            observations = _ssh_collect(ssh_host, day, remote_env)
        else:
            token = os.environ.get("WB_API_TOKEN")
            if not token:
                raise WeightsError("use_ssh_host_or_existing_environment_token")
            observations = _fetch_observations(day, token)
        save_observations(root, day, observations)
        return load_weights(root, day)
    finally:
        os.close(fd)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("collect", "import", "show"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--day", type=date.fromisoformat, default=latest_closed_day())
    parser.add_argument("--input", type=Path)
    parser.add_argument("--total-source", choices=tuple(TOTAL_BASES), default="positions")
    parser.add_argument("--ssh-host")
    parser.add_argument("--remote-env", default="/opt/wb-ai/.env")
    args = parser.parse_args(argv)
    try:
        _days(args.day)
        if args.action == "collect":
            if args.total_source != "positions":
                raise WeightsError("live_fullstats_collection_forbidden")
            collect(args.root, args.day, ssh_host=args.ssh_host, remote_env=args.remote_env)
        elif args.action == "import":
            if args.input is None or args.input.stat().st_size > MAX_BYTES:
                raise WeightsError("bounded_import_file_required")
            observations = [json.loads(line) for line in args.input.read_text(encoding="utf-8").splitlines() if line.strip()]
            save_observations(args.root, args.day, observations, total_source=args.total_source)
        rows = load_weights(args.root, args.day)
        print(json.dumps(rows, ensure_ascii=False))
        return 1 if any("error" in row for row in rows) else 0
    except (WeightsError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": str(exc) if isinstance(exc, WeightsError) else "weights_operation_failed"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
