"""Daily search position weighted by all ordered units from the same SKU and day."""
from dataclasses import replace

MEAN = "avg_position_avg"
WEIGHTED = "weighted_search_position"
LABEL = "Средневзвешенная позиция в поиске"
OPERANDS = ("orderCount", "position_avg")
ANCHOR = "TOTAL|" + MEAN
RETAINED_POSITION = "retained_weighted_position"


def _selected(day, info, fallback):
    proof = info.get("metric_scope_evidence") or info.get("evidence") or {}
    if proof.get("operand_date") == day and isinstance(proof.get("applicable_scope"), list):
        selected = set(proof["applicable_scope"])
        selected.difference_update(proof.get("inactive_scope", []), proof.get("inapplicable_scope", []))
        return {int(s[4:]) for s in selected
                if isinstance(s, str) and s.startswith("SKU:") and s[4:].isdigit()}
    return fallback


def frozen_positions(day, previous):
    """Both inputs come from one published Ready, even across repeated failures."""
    from packages.application.day_publication_retention import FUNNEL, SEARCH, RETAINED, _number, _witness

    meta = previous.get("metadata", {})
    presentation = meta.get("server_cell_presentation", {})
    anchor = presentation.get(ANCHOR, {}).get(day, {})
    if RETAINED_POSITION in anchor and not {FUNNEL, SEARCH}.isdisjoint(meta.get(RETAINED, {}).get(day, {})):
        return anchor[RETAINED_POSITION]
    raw = meta.get("day_sources_v1", {}).get(day, {})
    reports = {key: _witness(day, key, raw.get(key, {})) for key in (FUNNEL, SEARCH)}
    catalog = meta.get("sku_catalog_scopes", {})
    roster = catalog.get("group_membership_by_date", {}).get(day)
    if (not roster or not all(reports.values()) or catalog.get("day_scopes", {}).get(day, {}).get("unmapped_nm_ids")
            or not reports.keys().isdisjoint(meta.get(RETAINED, {}).get(day, {}))):
        return {}
    sheet = next(s for s in previous["sheets"] if s["sheet_name"] == "DATA_VITRINA")
    index = sheet["header"].index(day)
    values = {row[1]: row[index] for row in sheet["rows"]}
    pairs = {}
    for nm in _selected(day, anchor, {int(n) for n in roster}):
        pair = []
        for source, key in zip((FUNNEL, SEARCH), OPERANDS):
            rid = f"SKU:{nm}|{key}"
            value = values.get(rid)
            expected = (raw[source].get("sku_values") or {}).get(key, {}).get(str(nm))
            if value not in ("", None) and (not _number(value) or not _number(expected) or value != expected):
                return {}
            info = presentation.get(rid, {}).get(day, {})
            pair.append(None if info.get("state") == "unavailable" else value)
        pairs[str(nm)] = [roster.get(str(nm)), *pair]
    return dict(day=day, reports=reports, pairs=pairs)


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
        applicable[day] = _selected(day, info, None if roster[day] is None else {x.nm_id for x in roster[day]})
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

            saved = anchor.presentation_by_date.get(day, {}).get(RETAINED_POSITION)
            if saved is not None:
                pairs = saved.get("pairs", {}) if saved.get("day") == day else {}
                previous = {int(n) for n, pair in pairs.items() if row.scope_kind == "TOTAL" or pair[0] == row.group}
                value, info = position_for_day(day, members if members == previous else None,
                    lambda nm, key: (pairs[str(nm)][1 if key == "orderCount" else 2], {}))
                reason = ("Сохранена позиция по прежним заказам и поиску за " + day + "."
                          if value != "" else "Нет согласованных заказов и позиций за " + day + ".")
                values[day] = value
                # The last coverage pass can independently verify all SKU
                # fields. A retained result is still waiting on a new report,
                # even if a rejected older report happens to have equal values.
                presentation[day] = dict(info, state="unconfirmed" if value != "" else "unavailable",
                    quality_state="stale" if value != "" else "missing", tone="warning",
                    completeness_state="waiting", missing_sku_count=None, reason=reason, quality_reason=reason)
                continue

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
