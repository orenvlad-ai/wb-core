"""Reporting identities come from nomenclature, not the manual Balance list."""
from dataclasses import replace

from packages.application.sku_catalog import catalog_read_mode
from packages.application.stock_catalog_scope import require_stock_catalog_scope
from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item


def legacy_reporting_config(db_path, configured, *, canonical_groups=False):
    from packages.application.web_vitrina_window_read_context import borrowed_operational_connection
    from packages.application.stock_catalog_scope import read_stock_catalog_scope
    conn = borrowed_operational_connection(db_path)
    candidates = catalog_read_mode() != 'legacy'
    scope = (read_stock_catalog_scope(conn, include_candidates=candidates) if conn is not None
             else require_stock_catalog_scope(db_path, include_candidates=candidates))
    if not scope['complete']:
        raise ValueError('reporting_nomenclature_identity_incomplete')
    existing = {item.nm_id: item for item in configured}
    result = []
    for index, item in enumerate(scope['items'], 1):
        nm = item['nm_id']
        if nm in existing:
            result.append(replace(existing[nm], enabled=True, **({"group": item.get("product_type") or "other"} if canonical_groups else {})))
        else:
            result.append(ConfigV2Item(nm, True, item.get('nomenclature_name') or str(nm),
                                      item.get('product_type') or ('other' if canonical_groups else 'Каталог'),
                                      max((x.display_order for x in configured), default=0) + index))
    # A catalog inconsistency must not silently retire an already reported SKU.
    known = set(scope['nm_ids'])
    result.extend(item for item in configured if item.enabled and item.nm_id not in known)
    return sorted(result, key=lambda x: (x.display_order, x.nm_id)), scope


def reporting_config(db_path, configured, *, canonical_groups=False, purpose='full', business_date=None):
    if catalog_read_mode() != 'unified':
        return legacy_reporting_config(db_path, configured, canonical_groups=canonical_groups)
    from packages.application.sku_catalog import read_catalog_snapshot
    from packages.application.ready_publication import readonly
    with readonly(db_path) as conn:
        snapshot = read_catalog_snapshot(conn)
    rows = [row for row in snapshot.select(purpose, business_date=business_date) if row.get('nm_id') is not None]
    nm_ids = [row.get('nm_id') for row in rows]
    if any(type(nm) is not int or nm <= 0 for nm in nm_ids) or len(nm_ids) != len(set(nm_ids)):
        raise ValueError('reporting_nomenclature_identity_incomplete')
    config = [ConfigV2Item(row['nm_id'], True, row.get('nomenclature_name') or str(row['nm_id']),
                          row.get('product_type') or 'other', index)
              for index, row in enumerate(rows, 1)]
    return config, {'scope_digest': snapshot.version, 'catalog_version': snapshot.version,
                    'nm_ids': nm_ids, 'items': list(rows), 'complete': True,
                    'policy': 'unified_nomenclature_' + purpose}


def filter_visible_rows(db_path, rows):
    """Apply visibility after all totals/groups have consumed full operands."""
    if catalog_read_mode() != 'unified':
        return rows
    from packages.application.sku_catalog import read_catalog_snapshot
    from packages.application.ready_publication import readonly
    with readonly(db_path) as conn:
        snapshot = read_catalog_snapshot(conn)
    ids = {row['nm_id'] for row in snapshot.select('visible')}
    hidden_groups = {group['group_key'] for group in snapshot.groups
                     if not group.get('visible_on_site', 1) or group.get('is_deleted', 0)}
    return [row for row in rows if not (
        (row.scope_kind == 'SKU' and row.nm_id not in ids)
        or (row.scope_kind == 'GROUP' and row.group in hidden_groups))]


def reporting_groups(conn):
    """Current registry identity/order; never create schema on a read path."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='sheet_vitrina_v1_sku_groups'").fetchone():
        return []
    columns = {r[1] for r in conn.execute("PRAGMA table_info(sheet_vitrina_v1_sku_groups)")}
    order = "display_order" if "display_order" in columns else "0"
    visible = "visible_on_site" if "visible_on_site" in columns else "1"
    where = " WHERE is_deleted=0" if "is_deleted" in columns else ""
    return [{"group_key": row[0], "label": row[1], "display_order": row[2], "is_active": bool(row[3]),
             "visible_on_site": bool(row[4])}
            for row in conn.execute("SELECT group_key,label," + order + ",is_active," + visible
                + " FROM sheet_vitrina_v1_sku_groups" + where + " ORDER BY "
                + ("display_order," if "display_order" in columns else "") + "group_key")]
