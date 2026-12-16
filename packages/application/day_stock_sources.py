"""Read-only WB/FBS source observations, independent of accounting quantities."""
from collections import defaultdict

from packages.application.day_sources import stamp
from packages.application.official_wb_physical_read import read_official_wb_day_observations
from packages.application.ready_publication import canonical, digest
from packages.application.wb_fbs_warehouse_registry import (
    _complete_source_generation, dated_stock_observations,
)
from packages.business_time import business_date_iso


def evening(day, observed):
    at = stamp(observed)
    return bool(at and at.date().isoformat() == day and 20 <= at.hour < 23)


def pair_fact(row, *, mapping_id, observed, warehouse_empty, absence=None):
    """An omission can prove inactivity only with independent, continuous evidence.

    'checked_through' covers orders, movements and positive stock. The immutable
    dense row alone, even when repeated, cannot establish those facts.
    """
    identity = (row["seller_warehouse_id"], row["nm_id"], row["chrt_id"], mapping_id)
    value, provenance = row["amount"], row["provenance"]
    if type(value) is int and value >= 0 and provenance == "explicit_wb_row":
        return {"value": value, "origin": provenance, "activity_absent": value == 0}
    proof = absence or {}
    prior = stamp(proof.get("observed_at"))
    checked = stamp(proof.get("checked_through"))
    at = stamp(observed)
    basis = proof.get("basis")
    if (provenance == "omitted_requested_zero" and value == 0 and mapping_id
            and tuple(proof.get("identity", ())) == identity and proof.get("version")
            and prior and at and checked and prior < at <= checked
            and proof.get("continuous_mapping") is True and proof.get("contradiction") is False
            and (basis == "withdrawn" or (not warehouse_empty and basis in ("explicit_zero", "verified_absence")))):
        return {"value": None, "origin": "verified_absence", "activity_absent": True,
                "basis": basis, "version": proof["version"]}
    return {"value": None, "origin": "unknown", "activity_absent": False}


def _sum(values):
    return sum(values) if values and None not in values else None


def fbs_snapshot(day, requested, generation, runs, *, absences=None):
    """All warehouses and sizes must be from a single, verified generation."""
    warehouses = {w["seller_warehouse_id"]: w for w in generation["warehouses"]}
    if (not generation["complete"] or not generation["warehouse_scope"]["complete"]
            or len(warehouses) != generation["warehouse_scope"]["warehouse_count"]
            or not generation["catalog_scope"].get("complete")
            or len(runs) != len(warehouses) or set(warehouses) != {r["seller_warehouse_id"] for r, _ in runs}
            or set(requested) - set(generation["catalog_scope"]["requested_nm_ids"])):
        return None
    facilities = {}
    for run, rows in runs:
        warehouse = warehouses[run["seller_warehouse_id"]]
        facility = warehouse["facility_id"]
        if (not facility or facility in facilities or not warehouse["mapping_id"]
                or run["registry_run_id"] != generation["generation_id"]
                or run["source_digest"] != warehouse["source_digest"]
                or not evening(day, run["snapshot_at"]) or not run["complete"]
                or len(rows) != generation["catalog_scope"]["requested_chrt_count"]
                or len(rows) != len({row["chrt_id"] for row in rows})):
            return None
        by_nm = defaultdict(dict)
        empty = not any(row["provenance"] == "explicit_wb_row" for row in rows)
        for row in rows:
            if row["seller_warehouse_id"] != run["seller_warehouse_id"]:
                return None
            nm = str(row["nm_id"])
            identity = (row["seller_warehouse_id"], row["nm_id"], row["chrt_id"], warehouse["mapping_id"])
            by_nm[nm][str(row["chrt_id"])] = pair_fact(
                row, mapping_id=warehouse["mapping_id"], observed=run["snapshot_at"],
                warehouse_empty=empty, absence=(absences or {}).get(identity))
        if any(str(nm) not in by_nm for nm in requested):
            return None
        facilities[facility] = {
            "mapping_id": warehouse["mapping_id"], "seller_warehouse_id": run["seller_warehouse_id"],
            "stock_run_id": run["run_id"], "source_observed_at": run["snapshot_at"],
            "source_digest": run["source_digest"], "pairs": dict(by_nm),
            "skus": {nm: _sum([f["value"] for f in pairs.values()]) for nm, pairs in by_nm.items()},
            "unknown_nm_ids": sorted(int(nm) for nm, pairs in by_nm.items()
                                     if any(f["origin"] == "unknown" for f in pairs.values()))}
    return {"generation_id": generation["generation_id"], "generation_digest": generation["generation_digest"],
            "facilities": facilities, "skus": {str(nm): _sum([f["skus"][str(nm)] for f in facilities.values()])
                                             for nm in requested}}


def evening_stock(conn, *, day, nm_ids, now, absences=None):
    """Read retained facts only. Morning stock cannot stand in for an evening."""
    requested = sorted(set(nm_ids))
    wb_runs, fbs_runs = [], []
    wb_day = read_official_wb_day_observations(conn, day=day, nm_ids=requested, now=now, verified_runs=wb_runs)
    fbs_day = dated_stock_observations(conn, business_date=day, nm_ids=requested, verified_runs=fbs_runs)
    wb = max((row for row in wb_runs if evening(day, row["observed_at"])
              and set(requested) <= set(row["requested_nm_ids"])),
             key=lambda row: stamp(row["observed_at"]), default=None)
    absences = dict(absences or {})
    generations = defaultdict(list)
    for run, rows in fbs_runs:
        at = stamp(run["snapshot_at"])
        if absences and at and at <= now:
            for row in rows:
                if row["amount"] > 0 and row["provenance"] == "explicit_wb_row":
                    key = (row["seller_warehouse_id"], row["nm_id"], row["chrt_id"])
                    for identity in list(absences):
                        prior = stamp(absences[identity].get("observed_at"))
                        if identity[:3] == key and prior and prior <= at:
                            del absences[identity]
        if at and at <= now and evening(day, run["snapshot_at"]):
            generations[run["registry_run_id"]].append((run, rows))
    fbs = None
    for key, runs in sorted(generations.items(),
                            key=lambda pair: max(stamp(r["snapshot_at"]) for r, _ in pair[1]), reverse=True):
        generation = _complete_source_generation(conn, generation_id=key)
        if not generation.get("complete"):
            continue
        fbs = fbs_snapshot(day, requested, generation, runs, absences=absences)
        if fbs:
            break
    return stock_receipts(day, requested, wb, fbs, wb_day, fbs_day, now)


def stock_receipts(day, requested, wb, fbs, wb_day, fbs_day, now):
    from packages.application.official_fbs_stock_read import OFFICIAL_STOCK_SOURCE
    from packages.application.sheet_vitrina_v1_inventory_planning import (
        INVENTORY_WB_TOTAL_KEY, INVENTORY_FBS_TOTAL_KEY, INVENTORY_FBS_FACILITY_PREFIX)

    def receipt(key, source, observations, clock, values):
        seen = {nm: [r for r in rows if stamp(r["observed_at"]) and stamp(r["observed_at"]) <= now
                     and business_date_iso(stamp(r["observed_at"])) == day] for nm, rows in observations.items()}
        last = max((r["observed_at"] for rows in seen.values() for r in rows), key=stamp, default=None)
        return dict(source_key=key, column_date=day, source_as_of_date=day if source else None,
                    source_observed_at=clock, last_observed_at=last, requested_nm_ids=requested,
                    received_nm_ids=sorted(int(n) for n in values), response_complete=bool(source),
                    fresh=bool(source), version=digest(canonical(source)) if source else None,
                    positive_nm_ids=sorted(n for n, rows in seen.items() if any(r["value"] > 0 for r in rows)),
                    missing_nm_ids=[n for n in requested if values.get(str(n)) is None])

    physical = {str(n): wb["skus"][str(n)] for n in requested if n in wb["explicit_nm_ids"]} if wb else {}
    warehouses = fbs["facilities"] if fbs else {}
    available = fbs["skus"] if fbs else {}
    wb_key = "stocks"
    left = receipt(wb_key, wb, wb_day, wb["observed_at"] if wb else None, physical)
    right = receipt(OFFICIAL_STOCK_SOURCE, fbs, fbs_day,
                    min((f["source_observed_at"] for f in warehouses.values()), key=stamp, default=None), available)
    left.update(snapshot_id=wb["snapshot_id"] if wb else None, metrics={INVENTORY_WB_TOTAL_KEY: physical})
    # Even when a second size has no quantity, an explicit positive row
    # proves activity. Never add a numeric amount for the missing size.
    observed_positive = {int(nm) for facility in warehouses.values() for nm, pairs in facility["pairs"].items()
                         if any(pair["value"] is not None and pair["value"] > 0 for pair in pairs.values())}
    right["positive_nm_ids"] = sorted(set(right["positive_nm_ids"]) | observed_positive.intersection(requested))
    right.update(facilities=warehouses, generation_id=fbs["generation_id"] if fbs else None,
                 metrics={INVENTORY_FBS_TOTAL_KEY: available, **{
                     INVENTORY_FBS_FACILITY_PREFIX + k: v["skus"] for k, v in warehouses.items()}})
    combined = {str(n): _sum([physical.get(str(n)), available.get(str(n))]) for n in requested}
    left["metrics"]["stock_total"] = combined
    left["fbs_version"] = right["version"]
    return {wb_key: left, OFFICIAL_STOCK_SOURCE: right}
