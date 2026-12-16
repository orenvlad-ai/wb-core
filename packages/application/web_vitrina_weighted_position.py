"""Daily search position weighted by all ordered units from the same SKU and day."""
from dataclasses import replace

MEAN = "avg_position_avg"
WEIGHTED = "weighted_search_position"
LABEL = "Средневзвешенная позиция в поиске"
OPERANDS = ("orderCount", "position_avg")


def position_for_day(day, members, operand):
    """An observed zero order count needs no position. An absent weight is unknown."""
    from packages.application.web_vitrina_group_blocks import numeric, input_incomplete

    numerator = denominator = used = 0
    missing = set()
    preliminary = False
    unknown = members is None
    for nm in members or ():
        count, order_info = operand(nm, "orderCount")
        count = numeric(count)
        inputs = [order_info]
        if count is None or count < 0 or not count.is_integer() or order_info.get("state") == "unavailable":
            missing.add(nm)
        elif count > 0:
            position, position_info = operand(nm, "position_avg")
            position = numeric(position)
            inputs.append(position_info)
            if position is None or position <= 0 or position_info.get("state") == "unavailable":
                missing.add(nm)
            else:
                numerator += position * count
                denominator += int(count)
                used += 1
        for info in inputs:
            if input_incomplete(info):
                missing.add(nm)
            unknown |= info.get("completeness_state") == "unknown_scope"
            preliminary |= info.get("state") == "unconfirmed" or info.get("quality_state") == "preliminary"

    value = round(numerator / denominator, 6) if denominator else ""
    partial = unknown or bool(missing)
    reason = "Вес карточки равен количеству всех заказанных за день единиц."
    if members is None:
        reason += " Состав карточек за день не подтверждён."
    else:
        reason += f" В расчёте {used} SKU и {denominator} шт."
        if unknown:
            reason += " Полнота исходных данных не подтверждена."
        elif missing:
            reason += f" Неполные данные по {len(missing)} SKU."
        if not denominator:
            reason += " Нет положительного веса с известной позицией."
    return value, {
        "state": "unavailable" if not denominator else "unconfirmed" if partial or preliminary else "available",
        "tone": "warning" if denominator and (partial or preliminary) else "neutral",
        "quality_state": ("missing" if partial else "undefined") if not denominator else
                         "partial" if partial else "preliminary" if preliminary else "exact",
        "completeness_state": "unknown_scope" if unknown else "partial" if missing else "complete",
        "missing_sku_count": None if unknown else len(missing),
        "source_as_of_date": day, "reason": reason, "quality_reason": reason,
    }


def include_weighted_positions(rows, *, dates, config, catalog_scopes=None, compact=None):
    """Derive before visibility filters, next to each native mean, including old READY snapshots."""
    from packages.application.web_vitrina_group_blocks import published_group_membership

    anchor = next((r for r in rows if r.scope_kind == "TOTAL" and r.metric_key == MEAN), None)
    if anchor is None:
        return rows
    _, roster = published_group_membership(
        catalog_scopes=catalog_scopes, groups=[], config=config, dates=dates)
    sources = {(r.nm_id, r.metric_key): r for r in rows if r.scope_kind == "SKU" and r.metric_key in OPERANDS}
    # A scoped WB publication may leave old numbers on rows outside the report.
    # Restrict every total to the same dated universe before splitting by group.
    applicable = {}
    for day in dates:
        info = anchor.presentation_by_date.get(day, {})
        proof = info.get("metric_scope_evidence") or info.get("evidence") or {}
        if proof.get("operand_date") == day and isinstance(proof.get("applicable_scope"), list):
            selected = set(proof["applicable_scope"])
            selected.difference_update(proof.get("inactive_scope", []), proof.get("inapplicable_scope", []))
            applicable[day] = {int(s[4:]) for s in selected
                               if isinstance(s, str) and s.startswith("SKU:") and s[4:].isdigit()}
        else:
            applicable[day] = None if roster[day] is None else {x.nm_id for x in roster[day]}
    result = []
    for row in rows:
        if row.metric_key == WEIGHTED:
            continue
        result.append(row)
        if row.metric_key != MEAN or row.scope_kind not in ("TOTAL", "GROUP"):
            continue
        values, presentation = {}, {}
        for day in dates:
            members = applicable[day]
            if row.scope_kind == "GROUP" and members is not None:
                members = None if roster[day] is None else members.intersection(
                    item.nm_id for item in roster[day] if item.group == row.group)

            def operand(nm, key):
                source = sources.get((nm, key))
                if source is not None:
                    return source.values_by_date.get(day), source.presentation_by_date.get(day, {})
                item = (compact or {}).get(f"SKU:{nm}|{key}", {})
                return item.get("values_by_date", {}).get(day), item.get("presentation_by_date", {}).get(day, {})

            values[day], presentation[day] = position_for_day(day, members, operand)
        result.append(replace(row, row_id=f"{row.scope_key}|{WEIGHTED}", metric_key=WEIGHTED,
                              metric_label=LABEL, values_by_date=values, presentation_by_date=presentation))
    return [replace(row, row_order=i) if row.row_order != i else row for i, row in enumerate(result, 1)]
