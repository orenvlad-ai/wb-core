"""Read the additional FBS request evidence for day checks in the caller's transaction.

The official generation, quantities and inventory rows keep their original
scope. Only these reporting readers join candidates back to the same capture.
"""
from collections import defaultdict
import json

from packages.application.wb_fbs_warehouse_registry import (
    CANDIDATE_OBSERVATIONS, COMPLETE_CATALOG_OMISSION_ZERO_POLICY, REGISTRY_RUNS_TABLE,
    STOCK_RUNS_TABLE, _fingerprint,
)


def _expand(conn, raw, owned):
    key, at, data, version, original, complete, catalog_json, warehouse_json, mapping_digest = raw
    evidence = json.loads(data)
    catalog, warehouse = json.loads(catalog_json), json.loads(warehouse_json)
    request, amounts = evidence["request"], evidence["amounts"]
    scope, extra = request["scope"], request["mapping"]
    warehouses = {w["seller_warehouse_id"]: w for w in warehouse["warehouses"]}
    if (not original or _fingerprint(evidence) != version or evidence["registry_run_id"] != key
            or evidence["snapshot_at"] != at or evidence["generation_digest"] != original
            or evidence["confirmation_digest"] != _fingerprint([request, amounts])
            or not extra or scope["complete"] is not True or not scope["scope_digest"]
            or scope["query_scope_policy"] != "nomenclature_reporting_candidates_v1"
            or any(type(i) is not int or i <= 0 for pair in extra for i in pair)
            or set(catalog["requested_nm_ids"]) & {nm for _, nm in extra}
            or not warehouses or warehouse["complete"] is not True
            or len(warehouses) != warehouse["warehouse_count"] or len(warehouses) != len(warehouse["warehouses"])
            or warehouse["scope_digest"] != mapping_digest
            or _fingerprint({k: warehouse[k] for k in ("warehouses", "policy_version")}) != mapping_digest
            or set(amounts) != {str(w) for w in warehouses}):
        return None
    # No owned SKU means the accounting generation is deliberately incomplete.
    # Otherwise require every original immutable run verified by its own reader.
    if catalog["requested_nm_ids"]:
        if not complete or set(owned) != set(warehouses):
            return None
    else:
        if complete or catalog["requested_chrt_count"] or owned:
            return None
        owned = {w: (dict(run_id=run_id, seller_warehouse_id=w, snapshot_at=at, registry_run_id=key,
                          source_digest=source), [])
                 for run_id, w, source in conn.execute(
                     f"""SELECT run_id,seller_warehouse_id,source_digest FROM {STOCK_RUNS_TABLE}
                         WHERE registry_run_id=? AND snapshot_at=? AND requested_chrt_count=0
                           AND dense_row_count=0 AND complete=0 AND policy_version=?""",
                     (key, at, COMPLETE_CATALOG_OMISSION_ZERO_POLICY))}
        if set(owned) != set(warehouses):
            return None
    summary = {k: warehouse[k] for k in ("status", "complete", "warehouse_count", "scope_digest")}
    generation = dict(complete=True, generation_id=key, generation_digest=version,
                      catalog_scope=scope, warehouse_scope=summary, warehouses=[])
    expanded = []
    for w, identity in warehouses.items():
        run, rows = owned[w]
        values = amounts[str(w)]
        if (run["snapshot_at"] != at or len(values) != len(extra)
                or any(v is not None and (type(v) is not int or v < 0) for v in values)):
            return None
        pairs = rows + [dict(seller_warehouse_id=w, chrt_id=chrt, nm_id=nm, amount=value,
                             provenance="explicit_wb_row" if value is not None else "omitted_requested")
                        for (chrt, nm), value in zip(extra, values, strict=True)]
        mapping = sorted((dict(chrt_id=p["chrt_id"], nm_id=p["nm_id"]) for p in pairs), key=lambda p: p["chrt_id"])
        if (len(pairs) != scope["requested_chrt_count"] or len({p["chrt_id"] for p in pairs}) != len(pairs)
                or sorted({p["nm_id"] for p in pairs}) != scope["requested_nm_ids"]
                or _fingerprint(mapping) != scope["mapping_digest"]):
            return None
        source = _fingerprint([run["run_id"], run["source_digest"], version])
        generation["warehouses"].append(dict(seller_warehouse_id=w, mapping_id=identity["mapping_id"],
                                              facility_id=identity["facility_id"], source_digest=source))
        expanded.append((dict(run_id=run["run_id"], registry_run_id=key, snapshot_at=at, seller_warehouse_id=w,
                              complete=True, source_digest=source, generation_digest=version,
                              observation_generation=generation), pairs))
    return expanded, {nm for _, nm in extra}


def extend_observations(conn, *, start, end, observations, runs, all_skus):
    originals = defaultdict(dict)
    for run, rows in runs:
        originals[run["registry_run_id"]][run["seller_warehouse_id"]] = (run, rows)
    replacements = {}
    for row in conn.execute(f"""
            SELECT o.registry_run_id,o.snapshot_at,o.evidence_json,o.evidence_digest,
                   g.generation_digest,g.complete,g.catalog_scope_json,g.warehouse_scope_json,g.mapping_digest
              FROM {CANDIDATE_OBSERVATIONS} o JOIN {REGISTRY_RUNS_TABLE} g ON g.run_id=o.registry_run_id
             WHERE julianday(o.snapshot_at)>=julianday(?) AND julianday(o.snapshot_at)<julianday(?)
               AND g.generation_digest=g.source_digest AND g.policy_version=?
               AND ((g.status='success' AND g.complete=1) OR (g.status='partial' AND g.complete=0))
             ORDER BY o.snapshot_at,o.registry_run_id""", (start, end, COMPLETE_CATALOG_OMISSION_ZERO_POLICY)):
        try:
            result = _expand(conn, row, originals[row[0]])
        except (KeyError, TypeError, ValueError, IndexError, RecursionError):
            continue
        if result is None:
            continue
        expanded, candidates = result
        if not all_skus and candidates.isdisjoint(observations):
            continue
        replacements[row[0]] = expanded
        for run, pairs in expanded:
            by_nm = defaultdict(list)
            for pair in pairs:
                nm = pair["nm_id"]
                if nm in candidates and (all_skus or nm in observations):
                    by_nm[nm].append(pair["amount"])
            for nm, values in by_nm.items():
                # Even a single positive size proves activity. An omitted
                # size never certifies an all-zero observation.
                total = sum(v for v in values if v is not None)
                if not total and None in values:
                    continue
                observations.setdefault(nm, []).append(dict(value=total, observed_at=run["snapshot_at"],
                    run_id=run["run_id"], generation_id=run["registry_run_id"], generation_digest=row[3],
                    seller_warehouse_id=run["seller_warehouse_id"], source_digest=run["source_digest"],
                    scope="candidate_warehouse_observation", day_coverage="observations_only"))
    if replacements:
        runs[:] = [(r, rows) for r, rows in runs if r["registry_run_id"] not in replacements]
        for expanded in replacements.values():
            runs.extend(expanded)
