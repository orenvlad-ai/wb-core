"""Display late fulfillment charges for the visible WB supplies. SELECTs only."""

from collections import defaultdict
import sqlite3

from packages.application import fbo_forward_costs as forward
from packages.application import fulfillment_payment_proof as payment
from packages.application.storage_registry import StorageRegistryError


def annotate_operator_page(runtime, payload):
    """Only the operator's list and manual refresh responses carry these fields."""
    rows = [row for row in payload.get("rows", []) if row.get("wb_supply_id")]
    if not rows:
        return payload
    try:
        with runtime.store_registry.session("operational", mode="ro", operation="wb_supply_late_fees") as conn:
            fees = by_supply(conn, {str(row["wb_supply_id"]) for row in rows})
    except (sqlite3.OperationalError, StorageRegistryError):
        fees = None
    for row in rows:
        row["late_fulfillment_fees"] = fees.get(str(row["wb_supply_id"]), []) if fees is not None else None
    return payload


def by_supply(conn, supply_ids):
    if not supply_ids or not all(forward.exists(conn, table) for table in
                                (forward.EFFECTS, payment.LINES, payment.UPLOADS)):
        return {}
    marks = ",".join("?" for _ in supply_ids)
    proof_join = ""
    proof_columns = "NULL AS invoice, NULL AS payment_number, NULL AS payment_date"
    if forward.exists(conn, payment.CONFIRMATIONS) and forward.exists(conn, payment.PREVIEWS):
        # Confirmed metadata only. Never select the PDF blob or account details.
        proof_join = f"""LEFT JOIN {payment.CONFIRMATIONS} c ON c.upload_id=d.upload_id
                        LEFT JOIN {payment.PREVIEWS} p ON p.operation_id=c.operation_id AND p.upload_id=c.upload_id"""
        proof_columns = """json_extract(p.parser_json, '$.invoice_reference.number') AS invoice,
                           json_extract(p.parser_json, '$.payment_order_number') AS payment_number,
                           json_extract(p.parser_json, '$.execution_date') AS payment_date"""
    # Aggregate source lines first: a document can cover several supplies and
    # several lines can belong to one supply. Each effect must be counted once.
    rows = conn.execute(f"""
        WITH documents AS (
            SELECT line.matched_wb_supply_id AS supply_id, u.upload_id, u.file_sha256,
                   u.original_filename, u.uploaded_at,
                   ROUND(SUM(COALESCE(line.service_amount_with_storage,
                       COALESCE(line.service_amount_with_vat_without_storage, line.amount_with_vat)
                       + COALESCE(line.storage_allocated_amount_with_vat, 0))), 2) AS amount
            FROM {payment.LINES} line JOIN {payment.UPLOADS} u USING(upload_id)
            WHERE line.matched_wb_supply_id IN ({marks}) AND line.match_status='ok'
              AND line.is_storage_line=0 AND u.validation_status='ok' AND u.deleted_at IS NULL
            GROUP BY line.matched_wb_supply_id, u.upload_id
        )
        SELECT d.supply_id, d.upload_id, d.original_filename, d.amount, {proof_columns},
               ROUND(SUM(CASE WHEN e.status='posted' THEN CAST(e.amount_rub AS REAL) ELSE 0 END), 2) AS posted,
               COUNT(DISTINCT CASE WHEN e.status='posted' THEN e.nm_id END) AS posted_skus,
               MAX(CASE WHEN e.status='posted' THEN e.posted_at END) AS posted_at,
               COUNT(*) AS effects, SUM(e.status='posted') AS posted_count,
               SUM(e.status='unallocated') AS unallocated_count,
               MAX(e.reason IN ('negative_revision_requires_review', 'semantic_invoice_duplicate_requires_review')) AS review
        FROM documents d JOIN {forward.EFFECTS} e
          ON e.upload_id=d.upload_id AND e.source_revision=d.file_sha256 AND e.supply_id=d.supply_id
        {proof_join}
        WHERE e.status IN ('posted','pending','unallocated')
        GROUP BY d.supply_id, d.upload_id ORDER BY d.uploaded_at, d.upload_id
    """, tuple(supply_ids)).fetchall()
    documents = defaultdict(list)
    for row in rows:
        if row["review"] or row["amount"] is None or row["posted"] > row["amount"]:
            status = "review"
        elif row["effects"] == row["posted_count"]:
            status = "posted" if row["posted"] == row["amount"] else "review"
        elif row["posted_count"]:
            status = "partial"
        elif row["unallocated_count"] == row["effects"]:
            status = "unallocated"
        elif row["unallocated_count"]:
            status = "partial"
        else:
            status = "pending"
        documents[row["supply_id"]].append({
            "upload_id": row["upload_id"], "filename": row["original_filename"],
            "amount": row["amount"], "posted": row["posted"], "status": status,
            "posted_skus": row["posted_skus"], "posted_at": row["posted_at"],
            "invoice": row["invoice"], "payment_number": row["payment_number"], "payment_date": row["payment_date"],
        })
    return documents
