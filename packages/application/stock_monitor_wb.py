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


def _supply_events(row, number, nm_ids):
    info = json.loads(row['normalized_row_json'])
    if not isinstance(info, dict):
        raise ValueError('нет карточки поставки')
    record = dict(row, normalized=info)
    for key in ('raw_list', 'raw_detail'):
        record[key] = json.loads(row[key + '_json'] or 'null')
    if _record_is_doprinato(record, info):
        return []
    if row['enrichment_status'] in ('failed', 'partial'):
        raise ValueError('не удалось обновить состав поставки')
    try:
        planned = datetime.fromisoformat(row['supply_date'] or info.get('supply_date') or '').date()
    except (TypeError, ValueError) as exc:
        raise ValueError('нет плановой даты поставки') from exc
    goods = json.loads(row['raw_goods_json'] or 'null')
    if not isinstance(goods, list) or not goods:
        raise ValueError('нет состава поставки')
    sent, accepted = defaultdict(int), defaultdict(int)
    # An explicit supply-wide zero certifies zero for every line. A missing
    # line count at partial acceptance cannot be inferred from a nonzero total.
    zero_accepted = info.get('accepted_quantity') in (0, '0') and not isinstance(info.get('accepted_quantity'), bool)
    for good in resolved_goods(record, goods, strict=True):
        nm = goods_nm_id(good)
        if not nm:
            raise ValueError('не определён артикул в составе')
        if nm not in nm_ids:
            continue
        packed = _units(good.get('quantity', good.get('qty')))
        received = good.get('acceptedQuantity', good.get('accepted_quantity'))
        sent[nm] += packed
        accepted[nm] += 0 if received is None and zero_accepted else _units(received)
    return [
        {'nm_id': nm, 'supply_id': number, 'planned_date': planned.isoformat(),
         'warehouse': info.get('planned_warehouse_name') or info.get('warehouse_name') or '',
         'status_id': row['status_id'], 'status_label': _status_label(row['status_id']), 'planned_quantity': quantity,
         'accepted_quantity': accepted[nm], 'remaining_quantity': quantity - accepted[nm],
         'observed_at': row['last_enriched_at'] or row['synced_at']}
        for nm, quantity in sorted(sent.items()) if quantity > accepted[nm]
    ]


def read_wb_arrivals(conn, nm_ids):
    """Only active real supplies, using the registry's status index and saved goods."""
    by_number, warnings = {}, []
    statuses = sorted(ELIGIBLE_WB_SUPPLY_STATUS_IDS)
    params = ','.join('?' for _ in statuses)
    try:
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
                by_number[number] = _supply_events(row, number, nm_ids)
            except (TypeError, ValueError, KeyError):
                warnings.append(f'Поставка WB № {number}: нет подтверждённой даты или полного состава для метки.')
    except sqlite3.Error:
        return [], ['Реестр поставок WB недоступен для мониторинга.']
    return [event for events in by_number.values() for event in events], list(dict.fromkeys(warnings))
