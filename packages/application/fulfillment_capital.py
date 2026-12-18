"""Dated management FF. Physical balances, shared cost and orderable stock are separate."""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, localcontext

from packages.application.fbs_inventory_presentation import (
    RETAINED_STAGES, SOURCE, number, operands, presented_fulfillments, text, total,
)
from packages.application.fbs_snapshot_cost import fingerprint
from packages.application.inventory_quantity import CONTRACT, KNOWN_BAD_CAPTURES
from packages.application.sheet_vitrina_v1_own_product_capital import own_stage_metric_key

METHOD = "dated_fbs_fbo_capital_v1"
MISSING_BREAKDOWN = "incomplete_fulfillment_breakdown"
SKU_KEYS = ("own_capital_FF_qty", "own_capital_FF_capital_rub", "own_capital_FF_unit_cost_rub",
            "own_total_product_qty", "own_total_product_capital_rub", "own_avg_product_cost_rub")
TOTAL_KEYS = tuple(("avg_" if k.endswith("FF_unit_cost_rub") else "total_") + k for k in SKU_KEYS)
KEYS = frozenset((*SKU_KEYS, *TOTAL_KEYS))
OTHER = tuple((own_stage_metric_key(stage, "qty"), own_stage_metric_key(stage, "capital_rub"))
              for stage in RETAINED_STAGES)


def warehouse_overview(overview, snapshot):
    """Replace only the public summary. Keep document/reservation APIs physical."""
    if snapshot is None:
        return overview
    detail = snapshot.warehouse_detail()
    warehouse = detail["warehouse"]
    qty, cost = warehouse["total_quantity"], warehouse["total_capital_rub"]
    valued = [r for r in detail["balances"] if r["capital_rub"] is not None]
    known = total(number(r["capital_rub"]) for r in valued) if qty is not None else None
    covered = total(number(r["quantity"]) for r in valued) if qty is not None else None
    ff = {**warehouse, "version_id": detail["version_id"], "source": detail["read_model"],
          "business_date": snapshot.date, "status": "preliminary" if qty is not None else "unavailable",
          "certified": False, "quantity": qty, "capital_rub": cost, "wac_rub": warehouse["average_unit_cost_rub"],
          "known_capital_rub": text(known), "valuation_complete": cost is not None,
          "cost_covered_quantity": text(covered), "coverage_share": text(covered / number(qty)) if number(qty) else None}
    # Preserve the independent physical reservation record for reconciliation.
    rows = [{**ff, "ff_reservations": row.get("ff_reservations"), "quality": [ff["status"]]}
            if row["warehouse_key"] == "ff" else row for row in overview["warehouses"]]
    result = {**overview, "warehouses": rows}
    if "total" in overview:
        amounts = operands(rows)
        result["total"] = {**amounts, "valuation_complete": amounts["capital_rub"] is not None,
            "known_capital_rub": text(total(number(r.get("known_capital_rub", r["capital_rub"])) for r in rows))}
    return result


def _coverage(db_path, snapshot):
    """Report omissions without changing the certified dense quantity policy."""
    from packages.application.ready_publication import readonly
    from packages.application.wb_fbs_warehouse_registry import STOCK_RUNS_TABLE
    with readonly(db_path) as conn:
        columns = {r[1] for r in conn.execute(f"PRAGMA table_info({STOCK_RUNS_TABLE})")}
        if not {"omitted_zero_count", "explicit_chrt_count", "dense_row_count"} <= columns:
            return None
        omitted = 0
        for evidence in snapshot["facility_evidence"].values():
            row = conn.execute(f"""SELECT omitted_zero_count,explicit_chrt_count,dense_row_count
                FROM {STOCK_RUNS_TABLE} WHERE run_id=? AND registry_run_id=? AND source_digest=?
                AND complete=1 AND status='success' AND requested_chrt_count=dense_row_count""",
                (evidence["stock_run_id"], snapshot["id"], evidence["stock_digest"])).fetchone()
            if (not row or any(type(v) is not int or v < 0 for v in row)
                    or not row[2] or row[0] + row[1] != row[2]):
                return None
            omitted += row[0]
        return omitted


@dataclass(frozen=True)
class Basis:
    data: dict | None
    evidence: dict

    @classmethod
    def missing(cls, day, reason="missing_binding"):
        return cls(None, {"method": METHOD, "date": day, "state": "missing", "reason": reason})


def dated_basis(*, db_path, day, binding, data, dated, closed, special=False):
    """The same presentation may be carried by more than one immutable book."""
    snap = data["quantity_snapshot"]
    if (data.get("date") != day or data.get("source") != SOURCE or data.get("quality") == "unavailable"
            or data["version_id"] != binding["presentation_version"] or snap.get("date") != day
            or snap.get("complete") is not True or not snap.get("facility_evidence")):
        return Basis.missing(day, "invalid_snapshot")
    if not dated or not (dated.get("finalization_id") or dated.get("accepted_publication")):
        return Basis.missing(day, "missing_capture")
    if (dated.get("formula_version") != CONTRACT or
            (day, dated["capture_id"], dated["source_digest"]) in KNOWN_BAD_CAPTURES):
        return Basis.missing(day, "unproven_capture")
    # The capture covers the original immutable payload, before UI labels.
    digest = fingerprint(data)
    scopes = dated["scopes"]
    quantities = {(str(r["nm_id"]), r["facility_id"]): number(r["quantity"])
                  for r in snap.get("rows", [])}
    if len(quantities) != len(data["rows"]) * len(snap["facility_evidence"]):
        return Basis.missing(day, "incomplete_facilities")
    for nm, item in data["rows"].items():
        scope = scopes.get("SKU:" + nm, {})
        facilities = scope.get("facilities", {})
        if not scope.get("typed_quantity") or set(facilities) != set(snap["facility_evidence"]):
            return Basis.missing(day, "incomplete_facilities")
        for fid, cell in facilities.items():
            refs = cell.get("provenance", {}).get("source_refs", {})
            if (cell["state"] not in ("exact", "exact_zero") or cell.get("value") is None
                    or quantities.get((nm, fid)) != cell["value"]
                    or cell["source_revision"] != snap["id"] or cell["source_digest"] != snap["digest"]
                    or refs.get("presentation_digest") != digest):
                return Basis.missing(day, "capture_version_mismatch")
        pool = item.get("fbs")
        amount = number(pool.get("quantity")) if isinstance(pool, dict) else None
        if amount is not None and sum(c["value"] for c in facilities.values()) != amount:
            return Basis.missing(day, "capture_quantity_mismatch")
    omitted = _coverage(db_path, snap)
    reasons = []
    if not closed:
        reasons.append("open_period")
    elif not dated.get("finalization_id"):
        reasons.append("awaiting_finalization")
    if omitted is None or omitted:
        reasons.append("origin_unknown" if omitted is None else "omitted_requested_zero")
    return Basis(data, {"method": METHOD, "date": day, "source": SOURCE, "quality": data["quality"],
        "book_version": binding["book_version"], "presentation_version": data["version_id"],
        "presentation_digest": digest, "generation": snap["id"], "captured_at": snap["captured_at"],
        "capture": dated["capture_id"], "finalization": dated.get("finalization_digest", ""),
        "ready_target": binding["ready_target"], "omitted_zero_count": omitted, "special": special,
        "state": "partial" if reasons else "preliminary",
        "reason": reasons[0] if reasons else "", "reasons": reasons})


def seal(proof, expected):
    """Bind the expectation to both the admitted input and its dated results."""
    return {**proof, "values_digest": fingerprint([proof, expected])}


def _values(ff, overall):
    return tuple(float(row[k]) if row[k] is not None else ""
                 for row in (ff, overall) for k in ("quantity", "capital_rub", "wac_rub"))


def _aggregate(items):
    if not items or any(item is None for item in items):
        return ("",) * 6
    return _values(*(operands(rows) for rows in zip(*items)))


def _dated_values(day, basis, indexed, groups):
    sku = {}
    amounts = presented_fulfillments(basis.data) if basis.data else {}
    for nm, ff in amounts.items():
        scope = "SKU:" + nm
        # The projection still owns all five retained stages on ordinary days.
        def component(key):
            row = indexed.get(scope + "|" + key)
            return row.values_by_date.get(day) if row else None
        other = [{"quantity": component(q), "capital_rub": component(c)} for q, c in OTHER]
        sku[scope] = ff, operands([ff, *other])
    result = {key: _values(*pair) for key, pair in sku.items()}
    result["TOTAL"] = _aggregate(list(sku.values()))
    for group, members in groups.items():
        result[group] = _aggregate([sku.get(s) for s in members])
    return result


def apply_capital(rows, *, bases, group_members):
    """Compute all six dependent metrics before UI filtering, including hidden property."""
    from packages.application.fbs_accounting_runtime import ActiveInventorySnapshot, published
    if not bases:
        return rows, {}
    indexed = {r.row_id: r for r in rows}
    targets = [r for r in rows if r.metric_key in KEYS]
    updates, proofs = {}, {}
    for day, basis in bases.items():
        groups = {}
        for item in group_members.get(day) or ():
            groups.setdefault("GROUP:" + item.group, []).append("SKU:" + str(item.nm_id))
        with localcontext() as ctx:
            ctx.prec = 50
            values = _dated_values(day, basis, indexed, groups)
        proof = dict(basis.evidence)
        reasons = list(proof.get("reasons", []))
        observations = [v for key, v in values.items() if key.startswith("SKU:")]
        missing = [v for v in observations if v[0] == ""]
        unpriced = any(v[0] != "" and v[1] == "" for v in observations)
        if basis.data:
            members = [s for group in groups.values() for s in group]
            book_skus = {"SKU:" + nm for nm in basis.data["rows"]}
            if day in group_members and (len(members) != len(set(members)) or set(members) != book_skus):
                # The same dated population is required for store and group.
                # Keep individual observations. Never advertise a subtotal as TOTAL.
                values["TOTAL"] = ("",) * 6
                reasons.append("incomplete_roster")
        expected = {}
        for row in targets:
            if day not in row.values_by_date:
                continue
            keys = SKU_KEYS if row.scope_kind == "SKU" else TOTAL_KEYS
            if row.metric_key not in keys:
                continue
            amounts = values.get(row.scope_key, ("",) * 6)
            index = keys.index(row.metric_key)
            value = amounts[index]
            expected[row.row_id] = value
            if basis.data:
                details = published(ActiveInventorySnapshot.cell_presentation(
                    None if value == "" else value, data=basis.data, nm=row.nm_id, metric_key=row.metric_key))
            else:
                details = {"source": SOURCE, "source_as_of_date": day, "tone": "warning",
                           "state": "unavailable", "reason": "Нет согласованного снимка ФФ на эту дату."}
            absent = value == "" and not (index in (2, 5) and amounts[index - 2] == 0)
            partial = absent or bool(reasons) or proof.get("state") in {"partial", "missing"}
            details.update(completeness_state="partial" if partial else "complete",
                           quality_state="missing" if absent else "undefined" if value == "" else "preliminary")
            if missing and amounts[0] == "":
                details.update(reason_code=MISSING_BREAKDOWN,
                    reason="Нет подтверждённой разбивки ФФ по площадкам, пулам FBS и FBO и этапу ФФ.")
            elif unpriced and amounts[0] != "" and amounts[1] == "" and absent:
                details.update(reason_code="incomplete_valuation",
                    reason="Количество ФФ подтверждено. Стоимость части остатка неизвестна.")
            elif partial:
                details["reason_code"] = reasons[-1] if reasons else proof.get("reason") or "incomplete_valuation"
            if row.scope_kind == "GROUP":
                details.update(group_key=row.group, calculation_scope=groups.get(row.scope_key, []))
            current = updates.get(row.row_id, row)
            updates[row.row_id] = replace(current,
                values_by_date={**current.values_by_date, day: value},
                presentation_by_date={**current.presentation_by_date, day: details})
        if basis.data:
            required = {scope + "|" + key for scope in values
                        for key in (SKU_KEYS if scope.startswith("SKU:") else TOTAL_KEYS)}
            if not required <= expected.keys() and "incomplete_roster" not in reasons:
                reasons.append("incomplete_roster")
            if unpriced:
                reasons.append("incomplete_valuation")
            if values["TOTAL"][4] == "" and "incomplete_roster" not in reasons:
                reasons.append("incomplete_product_capital")
            if missing:
                reasons.append(MISSING_BREAKDOWN)
            if reasons:
                state = "missing" if missing and len(missing) == len(observations) else "partial"
                proof.update(state=state, reason=reasons[-1], reasons=reasons)
        proofs[day] = {**proof, "expected": expected}
    return [updates.get(row.row_id, row) for row in rows], proofs
