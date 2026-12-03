"""Select the effective composition independently of the date of warehouse replay."""
from decimal import Decimal
import json

VERSIONS = "sheet_vitrina_v1_supplier_invoice_correction_versions"
ALLOCATIONS = "sheet_vitrina_v1_supplier_invoice_credit_allocations"
TOTALS = ("product_qty_total", "product_amount_total", "extras_amount_total", "invoice_amount_total", "declared_invoice_total")


def exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def effective_version(conn, shipment_id, day=None):
    if not exists(conn, VERSIONS):
        return None
    if day:
        row = conn.execute(f"SELECT operation_id,effective_date,after_json FROM {VERSIONS} WHERE shipment_id=? AND effective_date<=? ORDER BY effective_date DESC,rowid DESC LIMIT 1",
                           (shipment_id, day)).fetchone()
    else:
        row = conn.execute(f"SELECT operation_id,effective_date,after_json FROM {VERSIONS} WHERE shipment_id=? ORDER BY rowid DESC LIMIT 1", (shipment_id,)).fetchone()
    if row:
        after = json.loads(row["after_json"])
        return {"id": row["operation_id"], "date": row["effective_date"], "totals": {k:after[k] for k in TOTALS},
                "lines": after["lines"], "settlement": after["settlement"], "credits": after["credits"]}
    if day:
        first = conn.execute(f"SELECT before_json FROM {VERSIONS} WHERE shipment_id=? ORDER BY rowid LIMIT 1", (shipment_id,)).fetchone()
        if first:
            before = json.loads(first[0])
            return {"id": "", "date": "", "totals": {k:before["header"][k] for k in TOTALS}, "lines": before["lines"]}
    return None


def annotate_header(header, version):
    if version and version.get("settlement"):
        header["invoice_correction_id"] = version["id"]
        header["invoice_correction_date"] = version["date"]
        header["invoice_settlement"] = version["settlement"]
        header["invoice_credits"] = version["credits"]
    return header


def select_sources(conn, sources, day=None):
    if not exists(conn, VERSIONS):
        return
    corrected = {r[0] for r in conn.execute(f"SELECT DISTINCT shipment_id FROM {VERSIONS}")}
    if not corrected:
        return
    replacements = {}
    for header in sources.get("shipments", []):
        sid = header["shipment_id"]
        if sid not in corrected:
            continue
        version = effective_version(conn, sid, day)
        header.update(version["totals"])
        annotate_header(header, version)
        replacements[sid] = [{**line, "shipment_id": sid} for line in version["lines"]]
    if replacements:
        rows = [row for row in sources["shipment_lines"] if row["shipment_id"] not in replacements]
        rows.extend(row for lines in replacements.values() for row in lines)
        sources["shipment_lines"] = sorted(rows, key=lambda r:(r["shipment_id"],r["sort_order"],r["line_id"]))


def advance_balances(conn, advances):
    if not advances or not exists(conn, ALLOCATIONS):
        return advances
    for item in advances:
        allocated = conn.execute(f"SELECT amount_cny,amount_rub FROM {ALLOCATIONS} WHERE source_key=? ORDER BY shipment_id",
                                 ("advance/" + item["operation_id"],)).fetchall()
        if not allocated:
            continue
        used_cny = sum(Decimal(row[0]) for row in allocated)
        used_rub = sum(Decimal(row[1]) for row in allocated)
        left = Decimal(item["amount_cny"]) - used_cny
        left_rub = Decimal(item["rub_carrying_value"]) - used_rub
        if left < 0 or left_rub < 0:
            raise ValueError("Распределённая сумма аванса превышает источник")
        item.update(original_amount_cny=item["amount_cny"], original_rub_carrying_value=item["rub_carrying_value"],
                    applied_cny=str(used_cny), applied_rub=str(used_rub), amount_cny=str(left),
                    rub_carrying_value=str(left_rub), status="unapplied" if left else "applied")
    return advances


def guard_ordinary_save(conn, shipment_id, header, lines):
    if not exists(conn, VERSIONS) or not conn.execute(
        f"SELECT 1 FROM {VERSIONS} WHERE shipment_id=? LIMIT 1", (shipment_id,)
    ).fetchone():
        return
    current = conn.execute("SELECT * FROM sheet_vitrina_v1_supplier_shipments WHERE shipment_id=?", (shipment_id,)).fetchone()
    fields = ("line_id", "line_type", "sort_order", "barcode", "internal_nm_id", "qty", "unit_price", "amount")
    stored = conn.execute("SELECT * FROM sheet_vitrina_v1_supplier_shipment_lines WHERE shipment_id=?", (shipment_id,))
    previous = {tuple(row[key] for key in fields) for row in stored}
    incoming = {tuple(row.get(key) for key in fields) for row in lines}
    header_fields = (*TOTALS, "source_file_sha256", "source_file_path", "invoice_no", "invoice_date",
                     "invoice_document_id", "supplier_name", "contract_no", "contract_date", "currency")
    if previous != incoming or len(incoming) != len(lines) or any(header.get(k) != current[k] for k in header_fields):
        raise ValueError("Состав или документ изменился. Обновите заказ и откройте корректировку инвойса.")


def guarded_advance_sources(conn):
    if not exists(conn, ALLOCATIONS):
        return {}
    return {row["operation_id"]:dict(row) for row in conn.execute(f"""
        SELECT DISTINCT op.* FROM sheet_vitrina_v1_cny_ledger_operations op
        JOIN {ALLOCATIONS} a ON a.source_key='advance/'||op.operation_id
        WHERE op.operation_type='supplier_advance_out'""")}


def guard_advance_documents(conn, before, after):
    sources = guarded_advance_sources(conn)
    for op in sources.values():
        key = op["source_document_id"]
        if before.get(key) != after.get(key):
            raise ValueError("Аванс из этого документа уже зачтён в инвойсе. Сначала освободите зачёт.")

    if not sources:
        return
    last_day = max(op["operation_date"] for op in sources.values())
    changed = [key for key in before.keys() | after.keys() if before.get(key) != after.get(key)]
    if not any(doc["operation_date"] <= last_day for key in changed for doc in (before.get(key), after.get(key)) if doc):
        return
    from packages.application.cny_ledger import CnyLedgerBlock
    from packages.application.registry_upload_db_backed_runtime import _cny_document_to_dict
    documents = [_cny_document_to_dict(row) for row in conn.execute(
        "SELECT * FROM sheet_vitrina_v1_cny_documents WHERE status<>'excluded' AND operation_date<=?", (last_day,))]
    proposed, _, _, _, _ = CnyLedgerBlock.calculate_operations(documents, {}, now=last_day + "T23:59:59Z")
    guard_advance_replay(conn, proposed)


def guard_advance_replay(conn, operations):
    old = guarded_advance_sources(conn)
    if not old:
        return
    from packages.application.warehouse_functional import _counted_cny_operation
    proposed = {op["operation_id"]:op for op in operations if op["operation_id"] in old}
    for key, previous in old.items():
        current = proposed.get(key)
        document = conn.execute("SELECT status FROM sheet_vitrina_v1_cny_documents WHERE document_id=?",
                                (previous["source_document_id"],)).fetchone()
        if (not current or not document or not _counted_cny_operation(current, document=dict(document))
                or any(current.get(k) != previous[k] for k in ("source_order_id", "source_document_id", "operation_type", "operation_date"))
                or any(Decimal(str(previous[k])) != Decimal(str(current[k])) for k in ("cny_delta", "rub_value_delta"))):
            raise ValueError("Пересчёт меняет сумму или источник уже зачтённого аванса. Требуется сверка зачёта.")
