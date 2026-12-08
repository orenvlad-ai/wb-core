"""Stage one original bank order, then confirm versioned invoice amounts under a single SQLite write lock."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import closing
from datetime import date
from pathlib import Path
from uuid import uuid4

from packages.application import supplier_payment_parts as parts
from packages.application.cny_ledger import (
    CnyLedgerBlock,
    supplier_payment_allocation,
    _document_natural_key,
    _operation_time_fields,
)
from packages.application.registry_upload_db_backed_runtime import (
    _connect,
    _ensure_schema,
    _cny_document_to_dict,
    _save_cny_document_in_connection,
)
from packages.application.operator_supplier_shipments import readonly
from packages.application.supplier_financial_documents import _party_key, _bank_fee_category_label
from packages.application.supplier_invoice_versions import effective_version, exists, VERSIONS

DRAFTS = parts.PREFIX + "supplier_payment_distribution_drafts"
REQUESTS = parts.PREFIX + "supplier_payment_distribution_requests"
DOCS = parts.PREFIX + "cny_documents"
OPS = parts.PREFIX + "cny_ledger_operations"


def encode(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def schema(conn):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {DRAFTS}(
        document_id TEXT PRIMARY KEY, sha TEXT NOT NULL UNIQUE, source_json TEXT NOT NULL,
        lines_json TEXT NOT NULL, revision INTEGER NOT NULL, status TEXT NOT NULL,
        comment TEXT NOT NULL, execution_date TEXT NOT NULL, actor TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {REQUESTS}(
        actor TEXT NOT NULL, request_id TEXT NOT NULL, document_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL, revision INTEGER NOT NULL, PRIMARY KEY(actor,request_id))""")


def same_file(conn, sha):
    rows = list(
        conn.execute(f"SELECT * FROM {DOCS} WHERE file_sha256=? AND document_type=?", (sha, parts.PAYMENT))
    )
    if len(rows) > 1:
        raise ValueError("У этого PDF несколько банковских записей. Сверьте исходные документы.")
    return _cny_document_to_dict(rows[0]) if rows else {}


def _candidate(conn, doc, current_id, header, operations, by_id, day):
    sid = header["shipment_id"]
    normalized = parts.obj(doc, "parsed_payload")
    contract = _party_key(normalized.get("contract_number"))
    vendor = _party_key(normalized.get("beneficiary_customer"))
    supplier = _party_key(header.get("supplier_name"))
    if (
        header.get("archived_at")
        or not header.get("invoice_date")
        or header["invoice_date"] > day
        or header.get("currency", "").upper() not in ("CNY", "RMB")
        or not contract
        or contract != _party_key(header.get("contract_no"))
        or not normalized.get("contract_date")
        or normalized["contract_date"] != header.get("contract_date")
        or not supplier
        or not vendor
    ):
        return None
    # A factory's commercial name may differ from the legal payee on its contract.
    # Prove the alias with an earlier settled transfer for this named supplier,
    # the identical dated contract, legal beneficiary and beneficiary account.
    if supplier != vendor:
        account = _party_key(normalized.get("beneficiary_account"))
        proven = False
        for previous in by_id.values():
            previous_op = operations.get(previous["document_id"])
            if (
                previous["document_id"] == current_id
                or previous["status"] != "posted"
                or not previous_op
                or previous_op["status"] != "posted"
                or not previous_op.get("operation_date")
                or previous_op["operation_date"] > day
                or parts.minor(previous_op.get("cny_delta") or 0) >= 0
                or parts.minor(previous_op.get("rub_value_delta") or 0) >= 0
            ):
                continue
            prior = parts.obj(previous, "parsed_payload")
            if (
                not account
                or _party_key(prior.get("beneficiary_account")) != account
                or _party_key(prior.get("beneficiary_customer")) != vendor
                or _party_key(prior.get("contract_number")) != contract
                or prior.get("contract_date") != normalized.get("contract_date")
            ):
                continue
            owner = conn.execute(
                f"SELECT supplier_name, contract_no, contract_date FROM {parts.PREFIX}supplier_shipments WHERE shipment_id=?",
                (previous["source_order_id"],),
            ).fetchone()
            if (
                owner
                and _party_key(owner["supplier_name"]) == supplier
                and _party_key(owner["contract_no"]) == contract
                and owner["contract_date"] == normalized["contract_date"]
            ):
                proven = True
                break
        if not proven:
            return None
    history = []
    for item in by_id.values():
        if (
            item["document_id"] == current_id
            or item["document_type"] != parts.PAYMENT
            or item["status"] == "excluded"
        ):
            continue
        rows = parts.lines(item)
        if rows:
            row = next((r for r in rows if r["shipment_id"] == sid), None)
            if not row:
                continue
            amount = row["amount_cny"]
        elif item["source_order_id"] == sid:
            legacy = supplier_payment_allocation(item)
            amount = legacy["settlement_cny"] if legacy else item["cny_amount"]
        else:
            continue
        op = operations.get(item["document_id"])
        counted = (
            parts.valued(item, op)
            if rows
            else (
                op
                and item["status"] == "posted"
                and op["status"] in ("posted", "needs_review")
                and (op["status"] == "posted" or op["error_reason"] == "date_only_deterministic_sequence")
                and parts.minor(op["cny_delta"] or 0) == -parts.minor(item["cny_amount"])
                and parts.minor(op["rub_value_delta"] or 0) < 0
            )
        )
        if not counted:
            return {
                "shipment_id": sid,
                "invoice_no": header["invoice_no"],
                "blocked": "Предыдущий платёж ожидает расчёта.",
            }
        history.append(
            (op["operation_date"], parts.minor(amount), item["document_number"] or item["document_id"])
        )
    days = {day, *(d for d, _, _ in history if d >= day)}
    if exists(conn, VERSIONS):
        days.update(
            r[0]
            for r in conn.execute(
                f"SELECT effective_date FROM {VERSIONS} WHERE shipment_id=? AND effective_date>=?", (sid, day)
            )
        )
    remaining = {}
    revisions = {}
    for target in days:
        version = effective_version(conn, sid, target) or {}
        net = (version.get("settlement") or {}).get(
            "net_before_payments_cny",
            (version.get("totals") or {}).get("invoice_amount_total", header.get("invoice_amount_total")),
        )
        if net is None:
            return {"shipment_id": sid, "invoice_no": header["invoice_no"], "blocked": "Нет суммы инвойса."}
        remaining[target] = parts.minor(net) - sum(value for d, value, _ in history if d <= target)
        if version.get("id") and version.get("date") == target:
            revisions[target] = version["id"]
    limiting_day = min(remaining, key=lambda d: (remaining[d], d))
    limit = ""
    if limiting_day > day:
        documents = sorted({"ПП № " + number for d, _, number in history if d == limiting_day})
        if limiting_day in revisions:
            documents.append("редакция инвойса " + revisions[limiting_day])
        limit = (
            f"На {limiting_day} доступно {parts.money(max(0, remaining[limiting_day]))} CNY. "
            + ", ".join(documents)
        )
    return {
        "shipment_id": sid,
        "invoice_no": header["invoice_no"],
        "invoice_sha": header.get("source_file_sha256"),
        "supplier": header["supplier_name"],
        "remaining_cny": parts.money(remaining[day]),
        "dated_limit": limit,
        "available_cny": parts.money(max(0, min(remaining.values()))),
    }


def evidence(conn, draft):
    doc = json.loads(draft["source_json"])
    current = same_file(conn, draft["sha"])
    parsed = parts.obj(doc, "parsed_payload")
    day = draft["execution_date"] or doc.get("operation_date") or parsed.get("document_date")
    if not day:
        return [], "", current
    by_id = {
        r["document_id"]: _cny_document_to_dict(r)
        for r in conn.execute(f"SELECT * FROM {DOCS} WHERE document_type=?", (parts.PAYMENT,))
    }
    ops = {
        r["source_document_id"]: dict(r)
        for r in conn.execute(f"SELECT * FROM {OPS} WHERE operation_type='supplier_payment_out'")
    }
    candidates = []
    for h in conn.execute(
        f"SELECT * FROM {parts.PREFIX}supplier_shipments WHERE archived_at IS NULL OR archived_at='' ORDER BY invoice_date,invoice_no,shipment_id"
    ):
        row = _candidate(conn, doc, current.get("document_id"), dict(h), ops, by_id, day)
        if row:
            candidates.append(row)
    signature = hashlib.sha256(
        encode(
            [
                draft["sha"],
                day,
                current.get("status"),
                parts.distribution(current).get("revision"),
                candidates,
            ]
        ).encode()
    ).hexdigest()
    return candidates, signature, current


def card(conn, draft):
    candidates, signature, current = evidence(conn, draft)
    doc = json.loads(draft["source_json"])
    dist = parts.distribution(current)
    op = conn.execute(
        f"SELECT * FROM {OPS} WHERE source_document_id=? AND operation_type='supplier_payment_out'",
        (current.get("document_id", ""),),
    ).fetchone()
    fees = []
    statement_sources = []
    applied = False
    processing = []
    zero_confirmation = None
    all_costs_complete = False
    if dist:
        from packages.application import operator_supplier_financial as journal

        proof = journal.read_account_core(conn)
        applied = bool(proof and parts.valued(current, dict(op) if op else {}))
        source_ids = {current["document_id"]}
        from packages.application.supplier_financial_documents import supplier_payment_fee_fingerprint

        zero = conn.execute(
            f"SELECT status,reason,actor,payment_fingerprint,updated_at FROM {parts.PREFIX}supplier_payment_fee_confirmations WHERE payment_document_id=?",
            (current["document_id"],),
        ).fetchone()
        if zero:
            zero_confirmation = dict(zero)
            zero_confirmation["current"] = zero["status"] == "active" and zero[
                "payment_fingerprint"
            ] == supplier_payment_fee_fingerprint(current)
        sources = conn.execute(
            f"SELECT DISTINCT source_sha256,original_filename FROM {parts.PREFIX}supplier_financial_sources ORDER BY created_at DESC"
        )
        statement_sources = [{"sha": r[0], "name": r[1]} for r in sources]
        ids = {doc["document_id"], current.get("linked_financial_document_id")} - {None, ""}
        for assignment in conn.execute(f"""SELECT a.*,d.parse_status FROM {parts.PREFIX}supplier_bank_operation_assignments a
                JOIN {parts.PREFIX}supplier_financial_documents d ON a.financial_document_id=d.document_id
                WHERE d.parse_status='confirmed' ORDER BY a.semantic_operation_id"""):
            raw = parts.obj(dict(assignment), "raw")
            if raw.get("matched_anchor_document_id") not in ids:
                continue
            row = raw.get("row") or raw
            source_ids.add(assignment["financial_document_id"])
            fees.append(
                {
                    "id": assignment["semantic_operation_id"],
                    "number": row.get("bank_document_number"),
                    "category": row.get("fee_category_label")
                    or _bank_fee_category_label(row.get("fee_category", "")),
                    "currency": row.get("currency"),
                    "amount": row.get("amount"),
                    "parts": parts.portions(row["amount"], dist["lines"]),
                    "file_path": f"/v1/sheet-vitrina-v1/supply/supplier-shipments/{assignment['supplier_order_id']}/financial-documents/{assignment['financial_document_id']}/file",
                }
            )
        if exists(conn, journal.CHILDREN):
            for identity in sorted(source_ids):
                receipt = conn.execute(
                    f"SELECT * FROM {journal.CHILDREN} WHERE subject_id=? ORDER BY revision DESC LIMIT 1",
                    (identity,),
                ).fetchone()
                if receipt is not None:
                    status = journal.public_child(conn, receipt, account_proof=proof)
                    processing.append(
                        {
                            "source_id": identity,
                            "state": status["state"],
                            "complete": status["processing"]["complete"],
                            "detail_path": status["detail_path"],
                        }
                    )
        all_costs_complete = len(processing) == len(source_ids) and all(
            item["complete"] for item in processing
        )
    return {
        "fees": fees,
        "zero_fee": zero_confirmation,
        "archived": current.get("status") == "excluded",
        "statements": statement_sources,
        "document_id": draft["document_id"],
        "file_sha256": draft["sha"],
        "number": doc["document_number"],
        "bank_amount_cny": doc["cny_amount"],
        "document_date": parts.obj(doc, "parsed_payload").get("document_date") or doc.get("operation_date"),
        "execution_date": draft["execution_date"],
        "execution_source": dist.get("execution_source") or ("bank" if executed_date(doc) else ""),
        "filename": doc["original_filename"],
        "revision": draft["revision"],
        "status": draft["status"],
        "lines": json.loads(draft["lines_json"]),
        "comment": draft["comment"],
        "actor": draft["actor"],
        "candidates": candidates,
        "evidence": signature,
        "confirmed_distribution": dist,
        "payment_applied": applied,
        "costs_complete": bool(dist and all_costs_complete),
        "processing": processing,
        "bank_order_id": current.get("source_order_id", ""),
        "file_path": "/v1/sheet-vitrina-v1/supply/cny-account/distributions/"
        + draft["document_id"]
        + "/file",
    }


def executed_date(doc):
    parsed = parts.obj(doc, "parsed_payload")
    if str(parsed.get("execution_status", "")).lower().startswith(("исполнен", "executed")):
        stamp, _ = _operation_time_fields(parsed)
        if stamp:
            return stamp[:10]
        value = parsed.get("execution_date")
        if value:
            from packages.application.cny_ledger import _optional_iso_date

            return _optional_iso_date(value)
    return ""


class PaymentDistributions:
    def __init__(self, ledger):
        self.ledger = ledger
        self.runtime = ledger.runtime

    def stage(self, body, filename, actor, sid="", *, only_if_payment=False):
        if not body or Path(filename or "").suffix.lower() != ".pdf":
            raise ValueError("Выберите платёжное поручение в PDF.")
        preview = self.ledger.parse_document_preview(body, uploaded_filename=filename)
        parsed = preview.get("normalized_parse") or {}
        if only_if_payment and parsed.get("document_type") != parts.PAYMENT:
            return {"handled": False}
        if (
            parsed.get("document_type") != parts.PAYMENT
            or parsed.get("currency") != "CNY"
            or parts.minor(parsed.get("cny_amount") or 0) <= 0
        ):
            raise ValueError("В PDF не распознано платёжное поручение в CNY с положительной суммой.")
        sha = hashlib.sha256(body).hexdigest()
        now = self.ledger.timestamp_factory()
        with _connect(self.runtime.db_path) as conn:
            _ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            schema(conn)
            existing = conn.execute(f"SELECT * FROM {DRAFTS} WHERE sha=?", (sha,)).fetchone()
            if existing:
                conn.commit()
                return self.read(existing["document_id"])
            doc = same_file(conn, sha)
            if doc and (doc["status"] == "excluded" or supplier_payment_allocation(doc)):
                raise ValueError("Сначала проверьте архив или ранее проведённый свободный аванс по этому ПП.")
            if not doc:
                number = parsed.get("document_number") or ""
                stamp, day = _operation_time_fields(parsed)
                if parts.other_bank_payment(conn, {**parsed, "operation_date": day}):
                    raise ValueError(
                        "Уже есть другой PDF с теми же реквизитами платежа. Откройте сохранённый оригинал."
                    )
                doc_id = "cnydoc_" + uuid4().hex
                original = Path(filename).name
                path = self.ledger._write_document_file(document_id=doc_id, filename=original, body=body)
                doc = {
                    "document_id": doc_id,
                    "document_type": parts.PAYMENT,
                    "source": "cny_account",
                    "natural_key": _document_natural_key(
                        document_type=parts.PAYMENT, file_sha256=sha, normalized=parsed
                    ),
                    "file_sha256": sha,
                    "document_number": number,
                    "operation_datetime": stamp,
                    "operation_date": day,
                    "original_filename": original,
                    "stored_file_path": path,
                    "currency": "CNY",
                    "file_content_type": "application/pdf",
                    "cny_amount": parts.money(parts.minor(parsed["cny_amount"])),
                    "parsed_payload": parsed,
                    "raw_parse": preview.get("raw_parse") or {},
                    "parser_version": preview.get("parser_version"),
                    "uploaded_at": now,
                    "created_at": now,
                    "status": "posted",
                }
            current = parts.distribution(doc)
            seed = current.get("lines") or (
                [
                    {
                        "shipment_id": sid or doc.get("source_order_id"),
                        "purpose": "settlement",
                        "amount_cny": "",
                    }
                ]
                if sid or doc.get("source_order_id")
                else []
            )
            conn.execute(
                f"INSERT INTO {DRAFTS} VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    doc["document_id"],
                    sha,
                    encode(doc),
                    encode(seed),
                    1,
                    "confirmed" if current else "draft",
                    current.get("comment", ""),
                    current.get("execution_date") or executed_date(doc),
                    actor,
                    now,
                ),
            )
            conn.commit()
            return self.read(doc["document_id"])

    def read(self, doc_id="", file=False):
        with closing(readonly(self.runtime.db_path)) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            if not exists(conn, DRAFTS):
                if doc_id:
                    raise ValueError("Карточка распределения не найдена.")
                return {"payments": []}
            if not doc_id:
                return {
                    "payments": [
                        {
                            "document_id": r["document_id"],
                            "number": d["document_number"],
                            "amount_cny": d["cny_amount"],
                            "date": parts.obj(d, "parsed_payload").get("document_date")
                            or d["operation_date"],
                            "status": "correction_draft"
                            if r["status"] == "draft" and r["applied"]
                            else r["status"],
                        }
                        for r in conn.execute(
                            f"""SELECT q.*,json_type(d.parsed_payload_json,'$.invoice_distribution')='object' AS applied
                            FROM {DRAFTS} q LEFT JOIN {DOCS} d ON d.document_id=q.document_id
                            ORDER BY q.updated_at DESC,q.document_id"""
                        )
                        for d in (json.loads(r["source_json"]),)
                    ]
                }
            draft = conn.execute(f"SELECT * FROM {DRAFTS} WHERE document_id=?", (doc_id,)).fetchone()
            if not draft:
                raise ValueError("Карточка распределения не найдена.")
            if file:
                doc = json.loads(draft["source_json"])
                data = self.ledger._resolve_runtime_file(doc["stored_file_path"]).read_bytes()
                if hashlib.sha256(data).hexdigest() != draft["sha"]:
                    raise ValueError("Исходный PDF не прошёл сверку.")
                return data, doc["original_filename"], "application/pdf"
            return card(conn, draft)

    def statement(self, doc_id, block, *, body=None, filename="", sha="", choices=None):
        payment = self.read(doc_id)
        if not payment["payment_applied"]:
            raise ValueError("Для подтверждения комиссии сначала проведите платёж.")
        if body is None:
            if not re.fullmatch("[a-f0-9]{64}", sha):
                raise ValueError("Выберите сохранённую выписку.")
            path, _ = block._bank_fee_source_paths(sha)
            if not path.is_file():
                source = self.runtime.load_supplier_financial_source(sha) or {}
                if not source.get("stored_file_path"):
                    raise ValueError("Оригинал сохранённой выписки не найден. Загрузите банковский PDF.")
                path = block._resolve_runtime_file(source["stored_file_path"])
            body = path.read_bytes()
            if hashlib.sha256(body).hexdigest() != sha:
                raise ValueError("Изменился оригинал выписки.")
            filename = next((s["name"] for s in payment["statements"] if s["sha"] == sha), "statement.pdf")
        recipients = [r["shipment_id"] for r in payment["confirmed_distribution"]["lines"]]
        owner = payment["bank_order_id"] if payment["bank_order_id"] in recipients else recipients[0]
        preview = block.upload_bank_fee_statement_preview(
            owner, file_bytes=body, uploaded_filename=filename, refresh=True, anchor_choices=choices
        )
        belongs = {
            doc_id,
            (self.runtime.load_cny_document(doc_id) or {}).get("linked_financial_document_id"),
        } - {None, ""}
        imp = preview["import_preview"]
        groups = [
            group
            for group in imp["logical_fee_groups"]
            if group.get("matched_anchor_document_id") in belongs
            or any(
                c["document_id"] in belongs
                for row in group["atomic_rows"]
                for c in row.get("ambiguous_anchors", [])
            )
        ]
        return {
            "groups": groups,
            "document_id": preview["document_id"],
            "source_sha256": preview["file_sha256"],
            "target_revision": imp["target_revision"],
            "bank_order_id": owner,
        }

    def save(self, doc_id, payload, actor, *, request_scope=None):
        from packages.application import operator_supplier_financial as journal

        if payload.get("action") != "confirm":
            self._write(doc_id, payload, actor)
            return self.read(doc_id)
        prior = self.read(doc_id)
        rows = payload.get("lines")
        if not isinstance(rows, list) or not rows or any(not isinstance(row, dict) for row in rows):
            raise ValueError("Заполните строки распределения.")
        owners = {str(row.get("shipment_id") or "") for row in rows}
        owners.update(prior["confirmed_distribution"].get("source_owners", []))
        owner = prior["bank_order_id"] or str(rows[0].get("shipment_id") or "")
        if not actor or not payload.get("request_id") or not owner:
            raise ValueError("Выберите инвойс и укажите идентификатор подтверждения.")

        def replay(child, result):
            self.ledger.replay_ledger(reason="supplier_invoice_distribution")

        result = journal.execute(
            self.runtime,
            action="distribute_payment",
            payload=payload,
            shipment_id=owner,
            actor=actor,
            request_scope=request_scope or actor,
            manifest=[{"child_key": doc_id, "kind": "cny", "subject_id": doc_id}],
            validate=lambda: owners,
            write_child=lambda child: self._write(doc_id, payload, actor),
            after_source=replay,
        )
        if not result.get("readback_confirmed"):
            raise ValueError(
                result.get("error") or "Подтверждение обрабатывается. Откройте карточку платежа."
            )
        return {**self.read(doc_id), "acceptance": result["acceptance"]}

    def _write(self, doc_id, payload, actor):
        from packages.application import operator_supplier_financial as journal

        mode = payload.get("action")
        request = str(payload.get("request_id") or "").strip()
        if not actor or not request or mode not in ("draft", "confirm"):
            raise ValueError("Укажите действие и идентификатор подтверждения.")
        fingerprint = hashlib.sha256(encode([doc_id, payload]).encode()).hexdigest()
        now = self.ledger.timestamp_factory()
        with _connect(self.runtime.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            draft = conn.execute(f"SELECT * FROM {DRAFTS} WHERE document_id=?", (doc_id,)).fetchone()
            if not draft:
                raise ValueError("Откройте оригинал ПП перед распределением.")
            previous = conn.execute(
                f"SELECT * FROM {REQUESTS} WHERE actor=? AND request_id=?", (actor, request)
            ).fetchone()
            if previous:
                if previous["fingerprint"] != fingerprint:
                    raise ValueError("Это подтверждение уже использовано с другими данными.")
            else:
                if payload.get("revision") != draft["revision"]:
                    raise ValueError("Распределение изменилось. Откройте карточку заново.")
                candidates, signature, existing = evidence(conn, draft)
                if mode == "confirm" and payload.get("evidence") != signature:
                    raise ValueError("Остатки или инвойсы изменились. Обновите карточку.")
                doc = existing or json.loads(draft["source_json"])
                if existing and (existing["status"] == "excluded" or supplier_payment_allocation(existing)):
                    raise ValueError("Изменилось состояние исходного платежа.")
                if existing and existing["document_id"] != doc_id:
                    raise ValueError("Этот PDF уже сохранён из другого экрана. Откройте исходный платёж.")
                rows = payload.get("lines")
                if mode == "confirm" and not existing:
                    if parts.other_bank_payment(conn, doc):
                        raise ValueError(
                            "Другой оригинал с такими банковскими реквизитами уже учтён. Сверьте платёж."
                        )
                if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                    raise ValueError("Заполните строки распределения.")
                selected = {r["shipment_id"]: r for r in candidates}
                lines = []
                for row in rows:
                    sid = str(row.get("shipment_id") or "")
                    amount = row.get("amount_cny", "")
                    purpose = row.get("purpose")
                    if (
                        sid not in selected
                        or purpose not in ("advance", "settlement")
                        or any(line["shipment_id"] == sid for line in lines)
                    ):
                        raise ValueError(
                            "Выберите разные инвойсы этого поставщика и договора и назначение оплаты."
                        )
                    value = parts.minor(amount) if amount not in ("", None) else 0
                    if (
                        value < 0
                        or mode == "confirm"
                        and (
                            value == 0
                            or selected[sid].get("blocked")
                            or value > parts.minor(selected[sid]["available_cny"])
                        )
                    ):
                        raise ValueError(
                            "Сумма по инвойсу должна быть положительной и помещаться в подтверждённый остаток. "
                            + (selected[sid].get("dated_limit") or "")
                        )
                    lines.append(
                        {
                            "shipment_id": sid,
                            "amount_cny": parts.money(value),
                            "purpose": purpose,
                            "invoice_no": selected[sid]["invoice_no"],
                        }
                    )
                execution = str(payload.get("execution_date") or draft["execution_date"] or "")
                bank_date = executed_date(doc)
                if (
                    execution
                    and date.fromisoformat(execution).isoformat() != execution
                    or bank_date
                    and execution != bank_date
                ):
                    raise ValueError("Дата исполнения должна соответствовать банковскому документу.")
                why = str(payload.get("comment") or "").strip()
                version = draft["revision"] + 1
                if mode == "confirm":
                    if not lines or sum(parts.minor(r["amount_cny"]) for r in lines) != parts.minor(
                        doc["cny_amount"]
                    ):
                        raise ValueError("Сумма строк должна точно совпадать с суммой платёжки.")
                    if not execution or (not bank_date or parts.distribution(doc)) and not why:
                        raise ValueError(
                            "Укажите дату исполнения и основание ручного подтверждения или исправления."
                        )
                    if execution != draft["execution_date"]:
                        raise ValueError(
                            "Сохраните дату исполнения в черновике и пересмотрите остатки на эту дату."
                        )
                    data = self.ledger._resolve_runtime_file(doc["stored_file_path"]).read_bytes()
                    if hashlib.sha256(data).hexdigest() != draft["sha"]:
                        raise ValueError("Исходный PDF не прошёл сверку.")
                    before = parts.distribution(doc)
                    source_owners = (
                        parts.owners(doc)
                        | {r["shipment_id"] for r in lines}
                        | set(before.get("source_owners", []))
                    )
                    if doc.get("source_order_id"):
                        source_owners.add(doc["source_order_id"])
                    dist = {
                        "revision": version,
                        "actor": actor,
                        "confirmed_at": now,
                        "comment": why,
                        "execution_date": execution,
                        "execution_source": "bank" if bank_date else "operator",
                        "source_owners": sorted(source_owners),
                        "lines": lines,
                    }
                    if before:
                        dist["history"] = [
                            *before.get("history", []),
                            {k: v for k, v in before.items() if k != "history"},
                        ]
                    doc = {
                        **doc,
                        "source_order_id": doc.get("source_order_id") or lines[0]["shipment_id"],
                        "operation_datetime": doc.get("operation_datetime") if bank_date else "",
                        "operation_date": execution,
                        "updated_at": now,
                        "parsed_payload": {**parts.obj(doc, "parsed_payload"), parts.KEY: dist},
                        "status": "posted",
                    }
                    confirm_cash(conn, doc, now)
                    guard = journal.before_write(
                        conn, kind="cny", subject_id=doc_id, owners=sorted(source_owners)
                    )
                    from packages.application import supplier_preparation_intents as supply

                    old_expenses = supply.begin_source_change(conn, source_owners)
                    _save_cny_document_in_connection(conn, doc)
                    supply.finish_source_change(conn, old_expenses, reset_expenses=True)
                    journal.record_saved(conn, kind="cny", subject_id=doc_id, guard=guard)
                conn.execute(
                    f"UPDATE {DRAFTS} SET lines_json=?,revision=?,status=?,execution_date=?,comment=?,actor=?,updated_at=? WHERE document_id=?",
                    (
                        encode(lines),
                        version,
                        "confirmed" if mode == "confirm" else "draft",
                        execution,
                        why,
                        actor,
                        now,
                        doc_id,
                    ),
                )
                conn.execute(
                    f"INSERT INTO {REQUESTS} VALUES(?,?,?,?,?)",
                    (actor, request, doc_id, fingerprint, version),
                )
            conn.commit()
        return {"document_id": doc_id}


def validate_restoration(conn, doc):
    draft = dict(
        conn.execute(f"SELECT * FROM {DRAFTS} WHERE document_id=?", (doc["document_id"],)).fetchone()
    )
    candidates, _, _ = evidence(conn, {**draft, "execution_date": doc["operation_date"]})
    available = {
        row["shipment_id"]: parts.minor(row["available_cny"]) for row in candidates if not row.get("blocked")
    }
    if any(parts.minor(row["amount_cny"]) > available.get(row["shipment_id"], 0) for row in parts.lines(doc)):
        raise ValueError("За время хранения в архиве остаток по инвойсу изменился. Сверьте распределение.")
    confirm_cash(conn, doc, doc["updated_at"])


def confirm_cash(conn, doc, now):
    from packages.application.warehouse_functional import _counted_cny_operation

    saved = [
        _cny_document_to_dict(r)
        for r in conn.execute(
            f"SELECT * FROM {DOCS} WHERE status<>'excluded' AND document_id<>?", (doc["document_id"],)
        )
    ]
    old = {r["operation_id"]: dict(r) for r in conn.execute(f"SELECT * FROM {OPS}")}
    proposed, _, _, _, _ = CnyLedgerBlock.calculate_operations([*saved, doc], old, now=now)
    target = next(
        (
            r
            for r in proposed
            if r["source_document_id"] == doc["document_id"] and r["operation_type"] == "supplier_payment_out"
        ),
        {},
    )
    if not parts.valued(doc, target):
        raise ValueError(
            "Списание не подтверждено счётом CNY. Проверьте покупку валюты, остаток и исполнение платежа."
        )
    for row in proposed:
        before = old.get(row["operation_id"])
        if before and _counted_cny_operation(before) and not _counted_cny_operation(row):
            raise ValueError("Задняя дата лишает покрытия ранее проведённую операцию CNY.")
