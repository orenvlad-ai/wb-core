"""Promotion observations for display. A zero is only meaningful with offer evidence."""
from __future__ import annotations

from math import isfinite

PRICE = "promo_entry_price_best"
COUNT = "promo_count_by_price"
MATCH = "promo_participation"
AVERAGE = "avg_" + PRICE
TOTALS = {AVERAGE: PRICE, "total_" + COUNT: COUNT, "total_" + MATCH: MATCH}
MATCH_LABEL = "Подходят по цене, SKU"


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and value >= 0


def _count(value):
    return _number(value) and int(value) == value


def complete_files(payload):
    """Only the archive validator can positively exclude ended or superseded files."""
    total = getattr(payload, "current_promos", None)
    downloaded = getattr(payload, "current_promos_downloaded", None)
    if not _count(total) or not _count(downloaded) or getattr(payload, "current_promos_blocked", 0):
        return False
    if total == downloaded:
        return True
    diagnostics = getattr(payload, "diagnostics", None) or {}
    summary = diagnostics.get("artifact_validation_summary") or {}
    counters = diagnostics.get("counters") or {}
    excluded = [counters.get(k, 0) for k in ("announcement_placeholders_excluded_by_discovery",
                                             "superseded_metadata_only_artifact_count")]
    if not all(_count(n) for n in excluded):
        return False
    validated = total - sum(excluded)
    return (total > downloaded and summary.get("snapshot_date") == payload.snapshot_date
            and summary.get("covering_campaign_count") == validated
            and summary.get("fatal_missing_artifact_count") == 0
            and summary.get("materializable_campaigns") == downloaded
            and summary.get("excluded_non_materializable_campaigns") == validated - downloaded >= 0)


def index_report(payload):
    """Validate accepted observations before turning them into temporal operands."""
    items = getattr(payload, "items", None)
    # A complete campaign file can lack the seller-side price for a subset.
    # Its offers are still real, but eligibility is unknown for that subset.
    missing = getattr(payload, "missing_nm_ids", []) or []
    if not isinstance(missing, (list, tuple)) or any(type(nm) is not int for nm in missing):
        return {}
    missing_prices = set(missing)
    seller_gap = (getattr(payload, "kind", None) == "incomplete" and missing_prices
                  and "missing_daily_price_truth_nm_ids=" in getattr(payload, "detail", ""))
    # Recovery has already validated every file and joined every seller price.
    # Its "incomplete" means display-only freshness. The warning overlay stays mandatory.
    diagnostics = getattr(payload, "diagnostics", None) or {}
    reconstructed = (getattr(payload, "kind", None) == "incomplete" and not missing_prices
                     and getattr(payload, "observation_quality", "") == "historical_composite_observation_only"
                     and diagnostics.get("display_only") is True
                     and bool(diagnostics.get("historical_reconstruction")))
    if (not isinstance(items, list) or not getattr(payload, "snapshot_date", None)
            or len(missing_prices) != len(missing)
            or (not seller_gap and not reconstructed and (missing_prices or getattr(payload, "kind", None) != "success"))
            or getattr(payload, "requested_count", None) != len(items)
            or getattr(payload, "covered_count", None) != len(items) - len(missing_prices)
            or not complete_files(payload)):
        return {}
    result = {}
    for item in items:
        nm = getattr(item, "nm_id", None)
        if type(nm) is not int or nm in result or getattr(item, "snapshot_date", None) != payload.snapshot_date:
            return {}
        price, pairs, matched = (getattr(item, k, None) for k in (PRICE, COUNT, MATCH))
        offers = getattr(item, "promo_candidate_count", None)
        result[nm] = {}
        if not (_count(pairs) and _number(price) and _count(matched) and matched == int(pairs > 0)):
            continue
        if offers is None:
            # Older accepted snapshots lack the denominator proof. Keep their
            # source counts, but never infer offers from a nonzero number.
            if nm not in missing_prices:
                result[nm] = {COUNT: pairs, MATCH: matched}
        elif _count(offers) and pairs <= offers and bool(offers) == bool(price):
            result[nm] = {PRICE: price, "promo_candidate_count": offers}
            if nm not in missing_prices:
                result[nm].update({COUNT: pairs, MATCH: matched})
    return result if missing_prices.issubset(result) else {}


def aggregate(metric, members, observations):
    """Use a unique SKU once, including offers that the seller cannot yet enter."""
    operand = TOTALS[metric]
    eligible, missing = {}, []
    for nm in sorted(set(members)):
        row = observations.get(nm, {})
        value = row.get(operand)
        if metric == AVERAGE:
            count = row.get("promo_candidate_count")
            if not _count(count) or not _number(value) or bool(count) != bool(value):
                missing.append(nm)
                continue
            if not count:
                continue
        elif not _count(value) or (operand == MATCH and value > 1):
            missing.append(nm)
            continue
        eligible[nm] = value
    value = None
    if not missing and eligible:
        value = sum(eligible.values())
        if metric == AVERAGE:
            value /= len(eligible)
    return value, {"eligible_nm_ids": list(eligible), "missing_nm_ids": missing,
                   "zero_denominator": metric == AVERAGE and not eligible and not missing}


def offer_evidence(rows, slots, evaluator):
    result = {}
    for row in rows:
        scope, metric = row[1].split("|", 1)
        if metric != PRICE and metric not in TOTALS:
            continue
        for slot in slots:
            lookup = evaluator.live_sources.slot_lookups[slot.slot_key].promo_lookup
            if scope.startswith("SKU:"):
                count = lookup.get(int(scope[4:]), {}).get("promo_candidate_count")
                if count is None:
                    continue
                cell = {"promo_candidate_count": count}
            elif metric in TOTALS:
                ids = [x.nm_id for x in evaluator.enabled_config if scope == "TOTAL" or x.group == scope[6:]]
                _, proof = aggregate(metric, ids, lookup)
                cell = {"aggregation_evidence": proof}
                if proof["zero_denominator"]:
                    cell.update(quality_state="undefined", completeness_state="complete",
                                missing_sku_count=0, reason="По полной выгрузке WB предложений нет.")
                elif proof["missing_nm_ids"]:
                    cell.update(quality_state="partial", completeness_state="partial",
                                missing_sku_count=len(proof["missing_nm_ids"]),
                                reason="Не подтверждены все предложения WB или цены.")
            else:
                continue
            result.setdefault(row[1], {})[slot.column_date] = cell
    return result
