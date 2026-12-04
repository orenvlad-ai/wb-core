"""Publish the daily Bidder card catalogue from the stock monitor and validated WB reads."""
from collections import Counter
from datetime import date, timedelta
import fcntl
import json
import os
from pathlib import Path
import tempfile
import time

from packages.adapters import bidder_weights as weights

CLEAN = 210183919
LEGACY_CARD = {"nm": CLEAN, "name": "iPhone 14", "category": "Clean", "campaigns": [28158169]}


def stock_cards(snapshot, day):
    if snapshot.get("contract_name") != "stock_monitor" or snapshot.get("period_days") != 14:
        raise weights.WeightsError("stock_catalog_invalid")
    if date.fromisoformat(snapshot["report_date"]) not in (day, day + timedelta(days=1)):
        raise weights.WeightsError("stock_catalog_stale")
    cards = []
    seen = set()
    source_rows = snapshot["rows"]
    if all(isinstance(row.get("group_order"), int) for row in source_rows):
        # A monitor table may be ranked by urgency. The selection catalogue
        # keeps the canonical group order captured in the same source version.
        source_rows = sorted(source_rows, key=lambda row: (
            row["group_order"], str(row.get("group_key") or ""),
            str(row.get("name") or "").casefold(), int(row["nm_id"])))
    for row in source_rows:
        nm = int(row["nm_id"])
        if nm in seen or nm <= 0 or not row.get("name"):
            raise weights.WeightsError("stock_card_invalid")
        seen.add(nm)
        metric = row.get("market", {}).get("cpm_bid", {})
        campaigns = set()
        if metric.get("status") in ("ready", "ambiguous"):
            for part in metric.get("details", []):
                if part["placement"] in ("search", "combined") and int(part["advert_id"]) > 0:
                    campaigns.add(int(part["advert_id"]))
        campaign_status = "confirmed" if campaigns else (
            "no_search_cpm" if metric.get("status") == "ready" and metric.get("details") else "search_cpm_unconfirmed")
        cards.append({"campaign_status": campaign_status, "nm": nm, "name": row["name"], "category": row.get("category") or "Другое",
                      "campaigns": sorted(campaigns)})
    if not cards:
        raise weights.WeightsError("stock_catalog_empty")
    return cards


def snapshot_path(root, day):
    return Path(root) / "catalog" / f"cards-{day.isoformat()}.json"


def daily(root, day):
    path = snapshot_path(root, day)
    if not path.exists():
        return None
    data = weights._bounded_json(path)
    digest = data.pop("sha256")
    if (data.get("schema") != "bidder_cards_v2" or data.get("day") != day.isoformat()
            or weights._digest(data) != digest or not data.get("rows")):
        raise weights.WeightsError("bidder_card_snapshot_invalid")
    return data


def prepare(root, day, snapshot, token, *, fetch=weights._fetch_observations, pause=time.sleep):
    weights._days(day)
    cards = stock_cards(snapshot, day)
    path = snapshot_path(root, day)
    path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    # Only the published projection is shared with the WebCore queue reader.
    # The producer's umask and private raw weights remain unchanged.
    path.parent.chmod(0o750)
    with (path.parent / f".{path.name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = daily(root, day)
        def identity(row):
            return {k: row[k] for k in ("nm", "name", "category", "campaigns", "campaign_status")}
        if (previous and previous.get("catalog_version") == snapshot.get("catalog_version")
                and [identity(r) for r in previous["rows"]] == cards
                and all(not row.get("error") and not row.get("warning") for row in previous["rows"] if row["campaigns"])):
            return previous
        targets = [{"nm": c["nm"], "name": c["name"], "campaign": i} for c in cards for i in c["campaigns"]]
        pairs = {}
        batches = []
        for offset in range(0, len(targets), 50):
            if offset:
                pause(6.1)
            batch = targets[offset:offset + 50]
            observations = fetch(day, token, batch)
            batches.append({"at": observations[0]["at"], "digest": weights._digest(observations)})
            for row in weights.build_weights(observations, day, targets=batch):
                if row.get("error", {}).get("code") == "totals_days_missing":
                    # The cluster response was validated before reading the denominator.
                    days = weights._days(day)
                    clusters, _ = weights._clusters(weights._observation(observations, weights.CLUSTERS_PATH, days),
                                                   row, days)
                    if any(clusters.values()):
                        row["clusters"] = clusters
                pairs[row["nm"], row["campaign"]] = row
            if any(o.get("status") in (401, 403, 429) for o in observations):
                break
        rows = []
        previous_rows = {r["nm"]: r for r in (previous or {}).get("rows", [])}
        for card in cards:
            components = [pairs.get((card["nm"], i), {}) for i in card["campaigns"]]
            row = dict(card, total=None, clusters={}, total_basis=weights.TOTAL_BASES["positions"])
            if not components:
                row["error"] = {"code": card["campaign_status"]}
            elif any(x.get("total") is None and not x.get("clusters") for x in components):
                old = previous_rows.get(card["nm"], {})
                if old.get("total") is not None and identity(old) == card:
                    row = old
                else:
                    row["error"] = next((x["error"] for x in components if x.get("error")),
                                        {"code": "weights_batch_unavailable"})
            else:
                counts = Counter()
                for component in components:
                    counts.update(component["clusters"])
                row["clusters"] = dict(counts)
                if any(x.get("total") is None for x in components):
                    row.update(warning="Нет полного числа показов. Отобраны все известные кластеры.",
                               total_basis="incomplete_denominator")
                else:
                    row["total"] = sum(x["total"] for x in components)
            rows.append(row)
        data = {"schema": "bidder_cards_v2", "day": day.isoformat(),
                "stock_at": snapshot["generated_at"], "batches": batches, "rows": rows}
        if snapshot.get("catalog_version"):
            data["catalog_version"] = snapshot["catalog_version"]
        data["sha256"] = weights._digest(data)
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".cards-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o640)
                json.dump(data, stream, ensure_ascii=False, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            Path(temp).unlink(missing_ok=True)
        return data


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--day", type=date.fromisoformat, default=weights.latest_closed_day())
    parser.add_argument("--stock", type=Path)
    args = parser.parse_args()
    source = args.stock or Path(os.environ["CREDENTIALS_DIRECTORY"]) / "stock-monitor.json"
    data = prepare(args.root, args.day, weights._bounded_json(source), os.environ["WB_API_TOKEN"])
    return int(any(r["campaigns"] for r in data["rows"]) and not any(r.get("clusters") for r in data["rows"]))


if __name__ == "__main__":
    raise SystemExit(main())
