"""Read open WB delivery appointments for the calendar, independently of stock."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import json
import sqlite3

from packages.application.wb_goods_identity import _number as goods_nm_id, resolved_goods
from packages.application.wb_supply_overlay import ELIGIBLE_WB_SUPPLY_STATUS_IDS, _record_is_doprinato, _status_label


def _units(value):
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is float and value.is_integer():
        value = int(value)
    if type(value) is not int or value < 0:
        raise ValueError('неполные количества по артикулам')
    return value


def _header_count(headers, *fields):
    for header in headers:
        for field in fields:
            if header.get(field) is not None:
                return _units(header[field])
    return None


def _supply_events(row, number, nm_ids, absent):
    from packages.application.ff_stock_ledger import _record_is_confirmed_cancelled
    from packages.application.wb_supplies import ACTIVE_RECONCILE_STATUS_IDS, _detail_is_fresh_for_list, _parse_iso_datetime

    info = json.loads(row['normalized_row_json'])
    if not isinstance(info, dict):
        raise ValueError('нет карточки поставки')
    record = dict(row, normalized=info)
    for key in ('raw_list', 'raw_detail'):
        record[key] = json.loads(row[key + '_json'] or '{}') or {}
        if not isinstance(record[key], dict):
            raise ValueError('нет карточки поставки')
    lifecycle_id = str(info.get('supply_id') or info.get('wb_supply_id') or row['supply_id'] or number).strip()
    state = absent.get(lifecycle_id) if row['status_id'] in ACTIVE_RECONCILE_STATUS_IDS else None
    if _record_is_doprinato(record, info) or _record_is_confirmed_cancelled(record) or state in ('cancelled_confirmed', 'returned'):
        return [], ''
    forecast_note = 'Поставка отсутствует в подтверждённом списке WB. Приход исключён из прогноза.' if state == 'missing_confirmed' else ''
    if row['enrichment_status'] in ('failed', 'partial'):
        raise ValueError('не удалось обновить состав поставки')
    try:
        planned = datetime.fromisoformat(row['supply_date'] or info.get('supply_date') or '').date()
    except (TypeError, ValueError) as exc:
        raise ValueError('нет плановой даты поставки') from exc
    goods = json.loads(row['raw_goods_json'] or 'null')
    if not isinstance(goods, list) or not goods:
        raise ValueError('нет состава поставки')
    listing, detail = record['raw_list'], record['raw_detail']
    headers = [listing]
    if _detail_is_fresh_for_list(raw_detail=detail, raw_list=listing):
        headers.append(detail)
    declared = _header_count(headers, 'quantity', 'plannedQuantity', 'planned_quantity', 'addedQuantity', 'added_quantity')
    declared_accepted = _header_count(headers, 'acceptedQuantity', 'accepted_quantity')
    sent, accepted = defaultdict(int), defaultdict(int)
    missing_accepted = set()
    for good in resolved_goods(record, goods, strict=True):
        nm = goods_nm_id(good)
        if not nm:
            raise ValueError('не определён артикул в составе')
        packed = _units(good.get('quantity', good.get('qty')))
        received = good.get('acceptedQuantity', good.get('accepted_quantity'))
        sent[nm] += packed
        if received is None:
            missing_accepted.add(nm)
        else:
            accepted[nm] += _units(received)
    total_received = sum(accepted.values())
    # Only an independent explicit zero covers missing lines. The registry's
    # normalized goods.*_total may have silently skipped those very lines.
    if declared_accepted == 0 and total_received == 0:
        missing_accepted.clear()
    packed_total = sum(sent.values())
    if declared is not None and declared != packed_total:
        return [], 'Количество в карточке WB расходится с составом поставки.'
    # The registry fetches a single page of up to 1000 rows. At its limit,
    # both independent totals are needed to establish a complete composition.
    if len(goods) >= 1000 and (declared != packed_total or declared_accepted != total_received or missing_accepted):
        return [], 'Полнота состава на границе страницы WB не подтверждена.'
    note = ''
    if declared_accepted is not None and (total_received > declared_accepted or
            (not missing_accepted and total_received != declared_accepted)):
        note = f'Приёмка уточняется. По карточке WB принято {declared_accepted} шт., по строкам — {total_received} шт.'
    observed = _parse_iso_datetime(row['last_enriched_at'])
    updated = _parse_iso_datetime(listing.get('updatedDate') or listing.get('updated_at') or listing.get('updated_date'))
    if not note and updated and (not observed or updated > observed):
        note = 'Приёмка уточняется. Карточка WB обновилась после последней загрузки состава.'
    missing_note = 'Приёмка уточняется. WB указал принятое количество не по всем строкам артикула.'
    events = []
    for nm, quantity in sorted(sent.items()):
        item_note = note or (missing_note if nm in missing_accepted else '')
        if nm not in nm_ids or quantity == 0 or (not item_note and quantity <= accepted[nm]):
            continue
        remaining = None if item_note else quantity - accepted[nm]
        events.append({
            'nm_id': nm, 'supply_id': number, 'planned_date': planned.isoformat(),
            'warehouse': info.get('planned_warehouse_name') or info.get('warehouse_name') or '',
            'status_id': row['status_id'], 'status_label': _status_label(row['status_id']), 'planned_quantity': quantity,
            'accepted_quantity': None if nm in missing_accepted else accepted[nm],
            'remaining_quantity': remaining, 'acceptance_note': item_note,
            'forecast_quantity': None if forecast_note else remaining, 'forecast_note': forecast_note,
            'observed_at': row['last_enriched_at'] or row['synced_at']})
    return events, forecast_note or note or (missing_note if missing_accepted else '')


def read_wb_arrivals(conn, nm_ids):
    """Only active real supplies, using the registry's status index and saved goods."""
    by_number, warnings = {}, []
    statuses = sorted(ELIGIBLE_WB_SUPPLY_STATUS_IDS)
    params = ','.join('?' for _ in statuses)
    try:
        absent = {}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='sheet_vitrina_v1_ff_stock_wb_supply_lifecycle'").fetchone():
            absent = dict(conn.execute('''SELECT supply_id, lifecycle_state FROM sheet_vitrina_v1_ff_stock_wb_supply_lifecycle
                WHERE lifecycle_state IN ('missing_confirmed','cancelled_confirmed','returned')'''))
        rows = conn.execute(f'''SELECT supply_id, wb_supply_id, cache_key, preorder_id, status_id,
                    supply_date, raw_list_json, raw_detail_json, raw_goods_json, normalized_row_json,
                    enrichment_status, last_enriched_at, synced_at FROM sheet_vitrina_v1_wb_supplies
                WHERE status_id IN ({params}) ORDER BY supply_id''', statuses)
        for row in rows:
            number = str(row['wb_supply_id'] or str(row['supply_id'] or '').removeprefix('supply:'))
            if not number.isascii() or not number.isdecimal() or not number.strip('0'):
                continue  # Preorders do not identify a confirmed WB supply.
            if number in by_number:
                by_number[number] = []
                warnings.append(f'Поставка WB № {number}: неоднозначная запись в реестре.')
                continue
            by_number[number] = []
            try:
                by_number[number], note = _supply_events(row, number, nm_ids, absent)
                if note:
                    warnings.append(f'Поставка WB № {number}. {note}')
            except (TypeError, ValueError, KeyError):
                warnings.append(f'Поставка WB № {number}: нет подтверждённой даты или полного состава для метки.')
    except sqlite3.Error:
        return [], ['Реестр поставок WB недоступен для мониторинга.']
    return [event for events in by_number.values() for event in events], list(dict.fromkeys(warnings))
