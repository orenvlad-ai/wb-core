"""Read-only WB/FBS source observations, independent of accounting quantities."""
from collections import defaultdict

from packages.application.day_sources import _calculation, _fact, _ids, _scoped_calculations, _version, stamp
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
    proof = absence if isinstance(absence, dict) else {}
    prior = stamp(proof.get("observed_at"))
    checked = stamp(proof.get("checked_through"))
    at = stamp(observed)
    basis = proof.get("basis")
    omitted = (provenance == "omitted_requested_zero" and type(value) is int and value == 0
               or provenance == "omitted_requested" and value is None)
    if (omitted and mapping_id
            and isinstance(proof.get("identity"), (list, tuple)) and tuple(proof["identity"]) == identity
            and _version(proof.get("version"))
            and prior and at and checked and prior < at <= checked
            and proof.get("continuous_mapping") is True and proof.get("contradiction") is False
            and (basis == "withdrawn" or (not warehouse_empty and basis in ("explicit_zero", "verified_absence")))):
        return {"value": None, "origin": "verified_absence", "activity_absent": True,
                "basis": basis, "version": proof["version"], "previous": basis,
                "binding_unchanged": True, "no_contradiction": True, "previous_at": proof["observed_at"],
                "checked_through": proof["checked_through"]}
    return {"value": None, "origin": "unknown", "activity_absent": False}


def _sum(values):
    return sum(values) if values and None not in values else None


def fbs_snapshot(day, requested, generation, runs, *, absences=None):
    """All warehouses and sizes must be from a single, verified generation."""
    warehouses = {w["seller_warehouse_id"]: w for w in generation["warehouses"]}
    scope = generation["catalog_scope"]
    selected = set(requested)
    if (generation.get("complete") is not True or generation["warehouse_scope"].get("complete") is not True
            or not warehouses or len(warehouses) != len(generation["warehouses"])
            or len(warehouses) != generation["warehouse_scope"]["warehouse_count"]
            or not _version(generation.get("generation_digest")) or not _version(generation.get("generation_id"))
            or scope.get("complete") is not True or not _ids(scope.get("requested_nm_ids"))
            or len(runs) != len(warehouses) or set(warehouses) != {r["seller_warehouse_id"] for r, _ in runs}
            or selected - set(scope["requested_nm_ids"])):
        return None
    facilities = {}
    for run, rows in runs:
        warehouse = warehouses[run["seller_warehouse_id"]]
        facility = warehouse["facility_id"]
        # The registry stores this digest BEFORE any stock request. Counts
        # alone cannot detect a substituted size or a different SKU owner.
        if not _ids([r.get("chrt_id") for r in rows]):
            return None
        mapping = sorted((dict(chrt_id=r["chrt_id"], nm_id=r["nm_id"]) for r in rows), key=lambda r: r["chrt_id"])
        if (not facility or facility in facilities or not warehouse["mapping_id"]
                or not _version(warehouse.get("source_digest")) or not _version(run.get("run_id"))
                or run.get("generation_digest", generation["generation_digest"]) != generation["generation_digest"]
                or digest(canonical(mapping)) != scope.get("mapping_digest")
                or {r["nm_id"] for r in rows} != set(scope["requested_nm_ids"])
                or run["registry_run_id"] != generation["generation_id"]
                or run["source_digest"] != warehouse["source_digest"]
                or not evening(day, run["snapshot_at"]) or not run["complete"]
                or len(rows) != scope["requested_chrt_count"]):
            return None
        by_nm = defaultdict(dict)
        empty = not any(row["provenance"] == "explicit_wb_row" for row in rows)
        for row in rows:
            if row["seller_warehouse_id"] != run["seller_warehouse_id"]:
                return None
            if row["nm_id"] not in selected:
                continue
            nm = str(row["nm_id"])
            identity = (row["seller_warehouse_id"], row["nm_id"], row["chrt_id"], warehouse["mapping_id"])
            fact = pair_fact(row, mapping_id=warehouse["mapping_id"], observed=run["snapshot_at"],
                             warehouse_empty=empty, absence=(absences or {}).get(identity))
            by_nm[nm][str(row["chrt_id"])] = dict(fact, requested=True, complete=fact["origin"] != "unknown",
                observed_at=run["snapshot_at"], seller_warehouse_id=run["seller_warehouse_id"],
                facility_id=facility, mapping_id=warehouse["mapping_id"], chrt_id=row["chrt_id"])
        if any(str(nm) not in by_nm for nm in requested):
            return None
        facilities[facility] = {
            "mapping_id": warehouse["mapping_id"], "seller_warehouse_id": run["seller_warehouse_id"],
            "stock_run_id": run["run_id"], "source_observed_at": run["snapshot_at"],
            "source_digest": run["source_digest"], "pairs": dict(by_nm),
            "skus": {nm: _sum([f["value"] for f in pairs.values()]) for nm, pairs in by_nm.items()},
            "unknown_nm_ids": sorted(int(nm) for nm, pairs in by_nm.items()
                                     if any(f["origin"] == "unknown" for f in pairs.values()))}
    # The mapping was checked independently against the registry digest from
    # before *each* request. Never derive a plan from WB's returned quantities.
    plan = {"requested_nm_ids": sorted(requested), "column_date": day,
            "facility_ids": sorted(facilities),
            "facilities": {k: {f: v[f] for f in ("seller_warehouse_id","mapping_id")}
                           for k,v in facilities.items()},
            "sizes_by_nm_id": {str(n): sorted(x["chrt_id"] for x in mapping if x["nm_id"] == n)
                               for n in requested}, "mapping_digest": scope["mapping_digest"]}
    if selected != set(scope["requested_nm_ids"]):
        # The registry digest covers every size, including SKUs outside this
        # dated request. Pin its verified subset before joining the results.
        plan["selected_mapping_digest"] = digest(canonical([r for r in mapping if r["nm_id"] in selected]))
    return {"request": plan, "generation_id": generation["generation_id"], "generation_digest": generation["generation_digest"],
            "mapping_digest": scope["mapping_digest"], "requested_chrt_count": scope["requested_chrt_count"],
            "warehouse_scope": generation["warehouse_scope"], "facilities": facilities, "skus": {str(nm): _sum([f["skus"][str(nm)] for f in facilities.values()])
                                             for nm in requested}}


def evening_stock(conn, *, day, nm_ids, now, absences=None, catalog=None, verification_version=None):
    """Read retained facts only. Morning stock cannot stand in for an evening."""
    requested = sorted(set(nm_ids))
    wb_runs, fbs_runs = [], []
    wb_day = read_official_wb_day_observations(conn, day=day, nm_ids=requested, now=now, verified_runs=wb_runs)
    fbs_day = dated_stock_observations(conn, business_date=day, nm_ids=requested, verified_runs=fbs_runs,
                                        include_candidates=True)
    # The reader already verified the date, pagination, version and raw
    # digest. Prefer the last full snapshot. With none, retain a single
    # verified partial observation, never combine snapshots or use dense zeros.
    selected = set(requested)
    evening_wb = [r for r in wb_runs if evening(day, r["observed_at"]) and stamp(r["observed_at"]) <= now]
    wb = max((r for r in evening_wb if selected <= set(r["requested_nm_ids"])),
             key=lambda r: (selected <= set(r["explicit_nm_ids"]), stamp(r["observed_at"])), default=None)
    absences = {key: proof for key, proof in (absences or {}).items()
                if isinstance(proof, dict) and (checked := stamp(proof.get("checked_through"))) and checked <= now}
    generations = defaultdict(list)
    for run, rows in fbs_runs:
        at = stamp(run["snapshot_at"])
        if absences and at and at <= now:
            for row in rows:
                if row["provenance"] == "explicit_wb_row" and row["amount"] > 0:
                    key = (row["seller_warehouse_id"], row["nm_id"], row["chrt_id"])
                    for identity in list(absences):
                        prior = stamp(absences[identity].get("observed_at"))
                        if identity[:3] == key and prior and prior <= at:
                            del absences[identity]
        if at and at <= now and evening(day, run["snapshot_at"]):
            generations[run["registry_run_id"]].append((run, rows))
    fbs = None
    fbs_issue = "stock_unconfirmed" if generations else "source_missing"
    for key, runs in sorted(generations.items(),
                            key=lambda pair: max(stamp(r["snapshot_at"]) for r, _ in pair[1]), reverse=True):
        generation = runs[0][0].get("observation_generation") or _complete_source_generation(conn, generation_id=key)
        if not generation.get("complete"):
            continue
        if any(_version(run.get("generation_digest")) and _version(generation.get("generation_digest"))
               and run["generation_digest"] != generation["generation_digest"] for run, _ in runs):
            fbs_issue = "version_conflict"
            continue
        fbs = fbs_snapshot(day, requested, generation, runs, absences=absences)
        if fbs:
            break
    if fbs and verification_version and any(
            p["origin"] == "verified_absence" for w in fbs["facilities"].values()
            for sizes in w["pairs"].values() for p in sizes.values()):
        fbs["verification_version"] = verification_version
    return stock_receipts(day, requested, wb, fbs, wb_day, fbs_day, now, catalog=catalog,
                          wb_issue="coverage_unknown" if evening_wb else "source_missing", fbs_issue=fbs_issue)


def stock_receipts(day, requested, wb, fbs, wb_day, fbs_day, now, *, catalog=None,
                   wb_issue="source_missing", fbs_issue="source_missing"):
    from packages.application.official_fbs_stock_read import OFFICIAL_STOCK_SOURCE
    from packages.application.sheet_vitrina_v1_inventory_planning import (
        INVENTORY_WB_TOTAL_KEY, INVENTORY_FBS_TOTAL_KEY, INVENTORY_FBS_FACILITY_PREFIX)

    def receipt(key, source, observations, clock, values):
        seen = {nm: [r for r in rows if stamp(r["observed_at"]) and stamp(r["observed_at"]) <= now
                     and business_date_iso(stamp(r["observed_at"])) == day] for nm, rows in observations.items()}
        times = [r["observed_at"] for rows in seen.values() for r in rows]
        if clock:
            times.append(clock)
        last = max(times, key=stamp, default=None)
        fresh = bool(source and evening(day, clock) and stamp(clock) <= now)
        complete = fresh and all(str(n) in values for n in requested)
        return dict(source_key=key, column_date=day, source_as_of_date=day if source else None,
                    source_observed_at=clock, last_observed_at=last, requested_nm_ids=requested,
                    received_nm_ids=sorted(int(n) for n in values), response_complete=complete,
                    fresh=fresh, observation_version=digest(canonical(source)) if source else None,
                    positive_nm_ids=sorted(n for n, rows in seen.items() if any(r["value"] > 0 for r in rows)),
                    missing_nm_ids=[n for n in requested if values.get(str(n)) is None],
                    facts={}, calculations={}), seen

    def record(source, key, nm, value, at, seen, pairs, *, warehouse=None, versions=None, latest=None):
        # A day maximum is a witness of activity only. A dense, inferred zero
        # must not become either a measurement or proof of all-day inactivity.
        amounts = [r["value"] for r in seen if r["value"] > 0 and
                   (warehouse is None or r.get("seller_warehouse_id") == warehouse)]
        amounts.extend(p["value"] for p in pairs.values() if p["value"] is not None)
        if value is not None:
            amounts.append(value)
        if latest is None:
            latest = source["response_complete"] and all(p["complete"] for p in pairs.values())
        facts = source["facts"].setdefault(str(nm), {})
        facts[key] = _fact(value, at, latest_complete=latest, quantity_complete=value is not None,
            pairs=pairs, day_coverage="observations_only" if seen or amounts or pairs else "unknown",
            day_max=max(amounts, default=None), input_versions=versions or {
                source["source_key"]: source["observation_version"]})
        if versions is None and amounts and max(amounts) > 0 and nm not in source["positive_nm_ids"]:
            source["positive_nm_ids"].append(nm)

    def totals(source):
        source["positive_nm_ids"].sort()
        for key, values in source["metrics"].items():
            amount = _sum([values.get(str(n)) for n in requested])
            inputs = [source["facts"][str(n)][key] for n in requested]
            if amount is not None and all(f["latest_complete"] for f in inputs):
                source["calculations"]["TOTAL|total_" + key] = _calculation(
                    source, amount, requested, versions=inputs[0]["input_versions"], observed_at=inputs[0]["observed_at"])
        _scoped_calculations(source, catalog, day)
        return source

    physical = {str(n): wb["skus"][str(n)] for n in requested if n in wb["explicit_nm_ids"]
                and type(wb["skus"].get(str(n))) is int and wb["skus"][str(n)] >= 0} if wb else {}
    warehouses = fbs["facilities"] if fbs else {}
    available = fbs["skus"] if fbs else {}
    left, wb_seen = receipt("stocks", wb, wb_day, wb["observed_at"] if wb else None, physical)
    right, fbs_seen = receipt(OFFICIAL_STOCK_SOURCE, fbs, fbs_day,
        min((f["source_observed_at"] for f in warehouses.values()), key=stamp, default=None), available)
    left.update(snapshot_id=wb["snapshot_id"] if wb else None, metrics={INVENTORY_WB_TOTAL_KEY: physical},
                source_digest=wb.get("source_digest") if wb else None, version_id=wb.get("version_id") if wb else None)
    right.update(facilities=warehouses, metrics={INVENTORY_FBS_TOTAL_KEY: available, **{
        INVENTORY_FBS_FACILITY_PREFIX + k: v["skus"] for k, v in warehouses.items()}})
    for name in ("generation_id", "generation_digest", "warehouse_scope", "mapping_digest", "requested_chrt_count",
                 "verification_version"):
        right[name] = fbs.get(name) if fbs else None
    for n in requested:
        nm = str(n)
        record(left, INVENTORY_WB_TOTAL_KEY, n, physical.get(nm), left["source_observed_at"], wb_seen.get(n, []), {},
               latest=left["fresh"] and nm in physical)
        all_pairs = {}
        for name, facility in warehouses.items():
            pairs = facility["pairs"][nm]
            wh = facility["seller_warehouse_id"]
            all_pairs.update({f"{wh}:{size}": p for size, p in pairs.items()})
            record(right, INVENTORY_FBS_FACILITY_PREFIX + name, n, facility["skus"][nm],
                   facility["source_observed_at"], fbs_seen.get(n, []), pairs, warehouse=wh)
        record(right, INVENTORY_FBS_TOTAL_KEY, n, available.get(nm),
               right["source_observed_at"], fbs_seen.get(n, []), all_pairs)
    right["response_complete"] &= all(
        facts[INVENTORY_FBS_TOTAL_KEY]["latest_complete"] for facts in right["facts"].values())
    if not left["response_complete"]:
        left["reason"] = "coverage_unknown" if wb else wb_issue
    if not right["response_complete"]:
        right["reason"] = "stock_unconfirmed" if fbs else fbs_issue
    if fbs and fbs.get("request") and catalog:
        public = (catalog.get("day_scopes") or {}).get(day, {})
        if catalog.get("catalog_version") and public.get("scope_version"):
            right["request"] = dict(fbs["request"], catalog_version=catalog["catalog_version"],
                                    scope_version=public["scope_version"])
    totals(right)
    combined = {str(n): _sum([physical.get(str(n)), available.get(str(n))]) for n in requested}
    left["metrics"]["stock_total"] = combined
    left["fbs_version"] = right["version"]
    for n in requested:
        nm = str(n)
        record(left, "stock_total", n, combined[nm], left["source_observed_at"], [], {},
               latest=left["response_complete"] and right["facts"][nm][INVENTORY_FBS_TOTAL_KEY]["latest_complete"],
               versions={"stocks": left["observation_version"], OFFICIAL_STOCK_SOURCE: right["version"]})
    return {"stocks": totals(left), OFFICIAL_STOCK_SOURCE: right}
