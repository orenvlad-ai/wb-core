"""Invoice-level readings of bank facts. Only the unmodified facts belong in the cash journal."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json

D = Decimal
CENT = D("0.01")
KEY = "invoice_distribution"
PAYMENT = "supplier_cny_payment"
FEE = "bank_fee"


def minor(value):
    try:
        number = D(str(value))
        if not number.is_finite() or number != number.quantize(CENT):
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ValueError("Введите денежную сумму с точностью до двух знаков.") from None
    return int(number * 100)


def money(cents):
    return format(D(cents) / 100, ".2f")


def obj(row, field):
    value = row.get(field, row.get(field + "_json"))
    if isinstance(value, str):
        return json.loads(value or "{}")
    return value or {}


def other_bank_payment(conn, doc, *, distributed_only=False):
    """Find another source with the same bank coordinates, including an unposted original."""
    number, day, currency, amount = (
        doc.get(key) for key in ("document_number", "operation_date", "currency", "cny_amount")
    )
    if not all((number, day, currency, amount)):
        return False
    identity = (str(doc.get("document_id") or ""), number, day, currency, str(amount))
    clause = (
        " AND json_type(parsed_payload_json,'$.invoice_distribution')='object'" if distributed_only else ""
    )
    if conn.execute(
        f"""SELECT 1 FROM {PREFIX}cny_documents WHERE document_type='supplier_cny_payment'
        AND document_id<>? AND document_number=? AND operation_date=? AND currency=?
        AND CAST(cny_amount AS NUMERIC)=CAST(? AS NUMERIC) {clause} LIMIT 1""",
        identity,
    ).fetchone():
        return True
    drafts = PREFIX + "supplier_payment_distribution_drafts"
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (drafts,)).fetchone():
        return False
    return bool(
        conn.execute(
            f"""SELECT 1 FROM {drafts} WHERE document_id<>? AND json_extract(source_json,'$.document_number')=?
        AND json_extract(source_json,'$.operation_date')=? AND json_extract(source_json,'$.currency')=?
        AND CAST(json_extract(source_json,'$.cny_amount') AS NUMERIC)=CAST(? AS NUMERIC) LIMIT 1""",
            identity,
        ).fetchone()
    )


def distribution(doc):
    return obj(doc, "parsed_payload").get(KEY) or {}


def lines(doc):
    return distribution(doc).get("lines") or []


def owners(doc):
    return {r["shipment_id"] for r in lines(doc)}


def portions(value, rows):
    """Preserve the exact total, with deterministic largest-remainder rounding."""
    cents = minor(value)
    weights = {r["shipment_id"]: minor(r["amount_cny"]) for r in rows}
    total = sum(weights.values())
    if not weights or min(weights.values()) <= 0:
        raise ValueError("Распределение содержит пустую или отрицательную сумму.")
    parts = {k: divmod(abs(cents) * w, total) for k, w in weights.items()}
    remainder = abs(cents) - sum(q for q, _ in parts.values())
    extra = set(sorted(parts, key=lambda k: (-parts[k][1], k))[:remainder])
    sign = -1 if cents < 0 else 1
    return {k: money(sign * (q + int(k in extra))) for k, (q, _) in parts.items()}


def anchors(documents):
    result = {}
    for doc in documents:
        if lines(doc):
            for key in ("document_id", "linked_financial_document_id"):
                if doc.get(key):
                    result[doc[key]] = doc
    return result


def parent_for(doc, index):
    if doc.get("document_type") == PAYMENT and lines(doc):
        return doc
    if doc.get("document_type") == FEE:
        return index.get(obj(doc, "parsed_payload").get("matched_anchor_document_id"))
    return None


def valued(doc, operation):
    from packages.application.warehouse_functional import _counted_cny_operation

    if not operation or not _counted_cny_operation(operation, document=doc):
        return False
    dist = distribution(doc)
    return (
        doc.get("status") == "posted"
        and operation.get("operation_type") == "supplier_payment_out"
        and operation.get("operation_date") == doc.get("operation_date")
        and operation.get("allocation_revision") == dist.get("revision")
        and minor(operation.get("cny_delta") or 0) == -minor(doc["cny_amount"])
        and minor(operation.get("rub_value_delta") or 0) < 0
    )


def comment(doc, row):
    other = [
        r["invoice_no"] + " — " + r["amount_cny"] + " CNY"
        for r in lines(doc)
        if r["shipment_id"] != row["shipment_id"]
    ]
    return (
        f"Часть платежа · распределено в WebCore. ПП № {doc.get('document_number', '')} "
        f"от {obj(doc, 'parsed_payload').get('document_date') or doc['operation_date']} на {money(minor(doc['cny_amount']))} CNY. "
        f"По инвойсу {row['invoice_no']} — {row['amount_cny']} CNY "
        f"({'аванс' if row['purpose'] == 'advance' else 'расчёт'})."
        + (" По остальным инвойсам: " + ", ".join(other) + "." if other else "")
    )


def operation_parts(op, doc, index):
    from packages.application.warehouse_functional import _counted_cny_operation

    parent = parent_for(doc, index)
    if not parent:
        return [op]
    rows = lines(parent)
    amounts = {
        k: portions(op[k], rows) for k in ("cny_delta", "rub_value_delta") if op.get(k) not in ("", None)
    }
    return [
        {
            **op,
            **{k: v[row["shipment_id"]] for k, v in amounts.items()},
            "source_order_id": row["shipment_id"],
            "bank_payment_id": parent["document_id"],
            "invoice_zero_fee_rub": bool(
                op.get("operation_type") == "transfer_fee"
                and _counted_cny_operation(op, document=doc)
                and minor(op.get("rub_value_delta") or 0) < 0
                and amounts["rub_value_delta"][row["shipment_id"]] == "0.00"
            ),
            "allocation_revision": distribution(parent)["revision"],
        }
        for row in rows
    ]


def fee_layer_id(op):
    key = f"{op['source_document_id']}:transfer_fee:{op['operation_id']}"
    return key + ":invoice:" + op["source_order_id"] if op.get("bank_payment_id") else key


def capital_operations(capital, documents, operations):
    """Drop superseded per-invoice layers before applying a revised payment to any recipient."""
    index = anchors(documents.values())
    if not index:
        return operations
    from packages.application.registry_upload_db_backed_runtime import _connect
    from packages.application.warehouse_functional import _counted_cny_operation
    from packages.application.own_product_capital import _ensure_own_capital_schema
    from packages.application.cny_ledger import _stable_cny_operation_id

    projected = []
    active_ids = {op["source_document_id"] for op in operations}
    for op in operations:
        doc = documents.get(op["source_document_id"], {})
        parent = parent_for(doc, index)
        if not parent or parent["status"] != "excluded":
            projected.extend(
                part
                for part in operation_parts(op, doc, index)
                if not (
                    parent and doc["document_type"] == FEE and minor(part.get("rub_value_delta") or 0) == 0
                )
            )
    kept = {
        (op["source_document_id"], op["source_order_id"])
        for op in projected
        if op.get("bank_payment_id")
        and _counted_cny_operation(op, document=documents.get(op["source_document_id"]))
    }
    obsolete = []
    with _connect(capital.runtime.db_path) as conn:
        _ensure_own_capital_schema(conn)
        for doc in documents.values():
            parent = parent_for(doc, index)
            doc_id = doc["document_id"]
            if not parent or (doc_id not in active_ids and doc.get("status") != "excluded"):
                continue
            if doc["document_type"] == PAYMENT:
                prefix = doc_id + ":invoice:"
                layers = conn.execute(
                    "SELECT payment_id,shipment_id,paid_cny FROM sheet_vitrina_v1_own_capital_payment_layers WHERE payment_id=? OR substr(payment_id,1,?)=?",
                    (doc_id, len(prefix), prefix),
                )
                current = {row["shipment_id"]: D(row["amount_cny"]) for row in lines(parent)}
                for layer in layers:
                    sid = layer["shipment_id"]
                    if (
                        layer["payment_id"] == doc_id
                        or (doc_id, sid) not in kept
                        or D(layer["paid_cny"]) != current[sid]
                    ):
                        obsolete.append(layer["payment_id"])
            else:
                prefix = f"cost_payment:{doc_id}:transfer_fee:{_stable_cny_operation_id(doc_id, 'primary')}:"
                stored = list(
                    conn.execute(
                        "SELECT DISTINCT shipment_id FROM sheet_vitrina_v1_own_capital_events WHERE event_type='cost_payment' AND substr(event_id,1,?)=?",
                        (len(prefix), prefix),
                    )
                )
                for row in stored:
                    sid = row["shipment_id"]
                    qualified = prefix + "invoice:" + sid + ":"
                    conn.execute(
                        "DELETE FROM sheet_vitrina_v1_own_capital_events WHERE event_type='cost_payment' AND shipment_id=? AND substr(event_id,1,?)=? AND (?=0 OR substr(event_id,1,?)<>?)",
                        (sid, len(prefix), prefix, int((doc_id, sid) in kept), len(qualified), qualified),
                    )
    for payment_id in obsolete:
        capital.remove_supplier_payment(payment_id, recalculate=False)
    return projected


def invoice_sources(sources, sid, *, shared_statement_ids=None):
    """Project a single order, preserving bank identities and that order's source evidence."""
    docs = sources.get("cny_documents", [])
    index = anchors(docs)
    operations = {
        op["source_document_id"]: op
        for op in sources.get("cny_operations", [])
        if op["operation_type"] == "supplier_payment_out"
    }
    native = {doc["document_id"]: doc for doc in docs}
    result = {
        key: []
        for key in (
            "cny_documents",
            "cny_operations",
            "financial_documents",
            "financial_expense_lines",
            "bank_operation_assignments",
            "payment_fee_confirmations",
        )
    }
    for doc in docs:
        parent = parent_for(doc, index)
        if not parent:
            if doc.get("source_order_id") == sid:
                result["cny_documents"].append(doc)
            continue
        row = next((r for r in lines(parent) if r["shipment_id"] == sid), None)
        if not row:
            continue
        own_amount = (
            row["amount_cny"]
            if doc["document_type"] == PAYMENT
            else portions(doc["cny_amount"], lines(parent))[sid]
        )
        result["cny_documents"].append(
            {
                **doc,
                "source_order_id": sid,
                "bank_order_id": doc["source_order_id"],
                "bank_amount_cny": doc["cny_amount"],
                "cny_amount": own_amount,
                "invoice_payment_line": row,
                "payment_counted": valued(parent, operations.get(parent["document_id"])),
                "allocation_comment": comment(parent, row),
            }
        )
    for op in sources.get("cny_operations", []):
        parent_doc = native.get(op["source_document_id"], {})
        parent = parent_for(parent_doc, index)
        for part in operation_parts(op, parent_doc, index):
            if part["source_order_id"] != sid:
                continue
            if parent and (
                not valued(parent, operations.get(parent["document_id"]))
                or op.get("allocation_revision") != distribution(parent)["revision"]
            ):
                part = {**part, "status": "blocked", "error_reason": "invoice_allocation_pending"}
            result["cny_operations"].append(part)
    statements = set()
    for key in ("financial_expense_lines", "bank_operation_assignments"):
        for item in sources.get(key, []):
            raw = obj(item, "raw")
            parent = index.get(raw.get("matched_anchor_document_id"))
            if parent:
                if shared_statement_ids is not None and item.get("financial_document_id"):
                    # Former recipients still need to retire their own share on revision.
                    shared_statement_ids.add(item["financial_document_id"])
                if parent.get("status") == "excluded" or sid not in owners(parent):
                    continue
                rows = lines(parent)
                row = raw.get("row") or raw
                amount = item.get("amount") if item.get("amount") is not None else row.get("amount")
                if amount is None:
                    raise ValueError("Нет суммы исходного списания комиссии.")
                share = portions(amount, rows)[sid]
                rubric = {
                    key: portions(item[key], rows)[sid]
                    for key in ("amount_rub", "vat_amount_rub")
                    if item.get(key) not in (None, "")
                }
                new_raw = {
                    **raw,
                    "bank_amount": str(amount),
                    "amount": share,
                    "payment_line_id": [parent["document_id"], sid],
                    "allocation_revision": distribution(parent)["revision"],
                }
                if "row" in raw:
                    new_raw["row"] = {**row, "bank_amount": str(amount), "amount": share}
                item = {
                    **item,
                    **rubric,
                    "supplier_order_id": sid,
                    "amount": share,
                    "bank_order_id": item.get("supplier_order_id"),
                    "invoice_zero_fee_rub": bool(
                        item.get("currency") == "RUB"
                        and minor(item.get("amount_rub") or 0) > 0
                        and rubric.get("amount_rub") == "0.00"
                    ),
                    "raw": new_raw,
                    "raw_json": json.dumps(new_raw, ensure_ascii=False),
                }
            elif item.get("supplier_order_id") != sid:
                continue
            result[key].append(item)
            statements.add(item.get("financial_document_id"))
    for item in sources.get("financial_documents", []):
        if item.get("supplier_order_id") == sid or item["document_id"] in statements:
            result["financial_documents"].append(
                {**item, "bank_order_id": item["supplier_order_id"], "supplier_order_id": sid}
            )
    for item in sources.get("payment_fee_confirmations", []):
        parent = index.get(item.get("payment_document_id"))
        belongs = sid in owners(parent) if parent else item["supplier_order_id"] == sid
        if belongs:
            result["payment_fee_confirmations"].append({**item, "supplier_order_id": sid})
    return result


TABLES = {
    "cny_documents": ("cny_documents", "source_order_id"),
    "cny_operations": ("cny_ledger_operations", "source_order_id"),
    "financial_documents": ("supplier_financial_documents", "supplier_order_id"),
    "financial_expense_lines": ("supplier_financial_expense_lines", "supplier_order_id"),
    "bank_operation_assignments": ("supplier_bank_operation_assignments", "supplier_order_id"),
    "payment_fee_confirmations": ("supplier_payment_fee_confirmations", "supplier_order_id"),
}
PREFIX = "sheet_vitrina_v1_"


def owner_groups(conn):
    # Only the indexed population of split payments contributes additional owners.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (PREFIX + "cny_documents",)).fetchone():
        return {}
    rows = conn.execute(f"""SELECT source_order_id, parsed_payload_json FROM {PREFIX}cny_documents
        WHERE json_type(parsed_payload_json,'$.invoice_distribution')='object'""")
    groups = {}
    for item in rows:
        doc = dict(item)
        group = owners(doc) | {doc["source_order_id"]} | set(distribution(doc).get("source_owners", []))
        for sid in group:
            groups.setdefault(sid, set()).update(group)
    return groups


def related_owners(conn, sid):
    return owner_groups(conn).get(sid, set())


def scoped_sources(conn, sid, *, related=None, shared_statement_ids=None):
    """Use the caller's snapshot. Old databases and unaffected orders retain native reads."""
    if related is None:
        related = related_owners(conn, sid)
    if not related:
        return None
    args = sorted(related)
    placeholders = ",".join("?" for _ in args)
    facts = {}
    for key, (table, owner) in TABLES.items():
        facts[key] = [
            dict(row)
            for row in conn.execute(
                f"SELECT * FROM {PREFIX}{table} WHERE {owner} IN ({placeholders}) ORDER BY rowid", args
            )
        ]
    return invoice_sources(facts, sid, shared_statement_ids=shared_statement_ids)


def dto_sources(sources):
    from packages.application import registry_upload_db_backed_runtime as db

    converters = {
        "cny_documents": db._cny_document_to_dict,
        "cny_operations": db._cny_ledger_operation_to_dict,
        "financial_documents": db._supplier_financial_document_to_dict,
        "financial_expense_lines": db._supplier_financial_expense_line_to_dict,
    }
    return {
        key: [{**row, **converters[key](row)} if key in converters else row for row in values]
        for key, values in sources.items()
    }


def runtime_sources(runtime, sid, *, shared_statement_ids=None):
    from contextlib import closing
    from packages.application.web_vitrina_window_read_context import borrowed_operational_connection
    from packages.application.operator_supplier_shipments import readonly

    if not hasattr(runtime, "db_path") or not runtime.db_path.is_file():
        return None
    borrowed = borrowed_operational_connection(runtime.db_path)
    if borrowed is not None:
        return scoped_sources(borrowed, sid, shared_statement_ids=shared_statement_ids)
    with closing(readonly(runtime.db_path)) as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        return scoped_sources(conn, sid, shared_statement_ids=shared_statement_ids)
